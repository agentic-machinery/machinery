"""Read-only placement through the dispatch command and its supervisor."""

import contextlib
import io
import ipaddress
import json
import os
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery import host_context
from lu_machinery.agent_runtime import codex_accounts
from lu_machinery.common.task_scratch import TaskScratchError
from lu_machinery.config_layer.loader import CONFIG_DIR_ENV, clear_runtime_cache
from lu_machinery.dispatcher import admission as dispatcher_admission
from lu_machinery.dispatcher import cli, environment, git, hands_serve, placement, queue, store, worker, write_boundary
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.dispatcher.write_boundary import github_networks
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.ops import verify_run
from lu_machinery.orchestration import dispatch_admission, dispatch_isolation
from lu_machinery.review import review_lineage
from lu_machinery.telemetry import reader
from tests.dispatcher.conftest import CURRENT_SOL, run_git, write_non_spend_down_codex_a_config
from tests.dispatcher.test_agy_accounts import account_b as account_b
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.host_context.conftest import build_host_layout

PEER = "review-peer"
TASK = "placed-review"
MODEL = CURRENT_SOL
REPO = "sample-org/public-repo"
ORIGIN = f"git@github.com:{REPO}.git"
WHEEL = "a" * 64
# Paths granted while a placed run works. Main's worktree of the task leaves the second one out; the peer's does not.
GRANTED = ("granted.txt", "data/lexicon/granted.json")
pytestmark = pytest.mark.usefixtures("configured_roots")


@pytest.fixture
def protocol_server(monkeypatch):
    """A stateless Sources origin. Health is always green, even when the real request fails."""
    state = SimpleNamespace(calls=[], faults=[], health=0, release=threading.Event())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            state.health += 1
            self.send_response(200 if self.path == "/health" else 404)
            self.end_headers()

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.calls.append((self.path, request))
            fault = state.faults.pop(0) if state.faults else None
            if fault == "reset":
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                return
            if fault == "partial":
                self.wfile.write(b"HTTP/1.1 40")
                return
            if fault == "stall":
                self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                state.release.wait(timeout=5)
                return
            if fault == "eof":
                return
            method = request["method"]
            if method == "initialize":
                result = {"protocolVersion": "bad" if fault == "version" else "2025-06-18",
                          "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": ""}}
            elif method == "tools/list":
                tools = [{"name": "query_wikipedia", "inputSchema": {"type": "object"}}]
                if fault != "writers":
                    tools.append({"name": "verify_word", "inputSchema": {"type": "object"}})
                if fault not in ("writers", "no-search"):
                    tools.append({"name": "search_text", "inputSchema": {"type": "object"}})
                result = {"tools": tools}
            else:
                result = {"content": [{"type": "text", "text": "matches in VESUM"}], "isError": fault == "tool-error"}
            response = {"jsonrpc": "2.0", "id": request.get("id"), "result": result}
            if fault == "id":
                response["id"] = True
            if fault == "rpc":
                del response["result"]
                response["error"] = {"code": -32000, "message": "PRIVATE-DIAGNOSTIC"}
            data = json.dumps(response).encode() if "id" in request else b""
            if fault == "invalid":
                data = b"PRIVATE-DIAGNOSTIC"
            if isinstance(fault, int):
                data = b"PRIVATE-DIAGNOSTIC"
            self.send_response(fault if isinstance(fault, int) else 200 if "id" in request else 202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data) + int(fault == "short")))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(verify_run, "DEFAULT_SOURCES", f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield state
        finally:
            state.release.set()
            server.shutdown()
            thread.join(timeout=5)


def _refused_only(out: Path, line: str) -> bool:
    """A refused exec leaves only its reason in the launch's sealed stderr, for main to record (#2325). This
    fixture execs one launch directory again; a real unit execs once, so the file is removed for the next pass."""
    names = sorted(path.name for path in out.iterdir())
    stderr = out / "stderr"
    refused = names == ["stderr"] and stderr.read_text(encoding="utf-8").splitlines() == [line]
    stderr.unlink(missing_ok=True)
    return refused


# What a fully provisioned peer reports: every model main's catalog admits and every account label.
RUNS_EVERYTHING = {
    "models": hands_serve.runnable_models(),
    "accounts": ["agy:a", "agy:b", "claude:a", "claude:b", "claude:kk", "claude:szb",
                 "codex:api", "codex:b-api", "codex:b-sub", "codex:sub"],
}


class Hands(placement.InProcessHands):
    def __init__(self, scratch):
        super().__init__(PEER, provider=self.outputs)
        self.scratch = scratch
        self.ready = threading.Event()
        self.last_unit = None
        self.linger = False
        self.fail_prepare = False
        self.hello_calls = 0
        self.capabilities = {}
        self.expect_sources = False
        self.clone_declares_sources = False
        self.exec_refusal = None
        self.source_evidence = {"completed": 3, "initialized": 1}
        self.client_error = b""
        self.artifacts = {}
        self.final_text = "Placed review complete."
        self.origin = ORIGIN
        self.cannot_run = None
        self.asked = []
        self.write = None  # a placed write run's provider: commits in the peer checkout (``write_outputs``)
        self.commits = True  # whether that write run ends with commits of its own to bundle
        self.exit_status = 0
        self.hangs = False  # the write run's provider wrote its files and keeps running until it is stopped
        self.peer = None
        self.deletes = False  # whether a release also runs the peer's own, which deletes its run directory

    def hello(self):
        self.hello_calls += 1
        return {
            "protocol_version": 1, "wheel_sha256": WHEEL, "boot_id": "test-boot",
            "available_memory_bytes": 12 * 1024**3,
            "available_cpu": 4, "ops_slice_memory_bytes": 0, "runner_slice_memory_bytes": 8,
            "memory_psi_some_avg10": 0.0, "memory_psi_some_avg60": 0.0, "memory_psi_some_avg300": 0.0,
            "memory_psi_some_total": 0, "memory_psi_age_s": 0.0, "load_per_cpu": 0.25, **RUNS_EVERYTHING,
            "repositories": [self.origin],
            **self.capabilities,
        }

    def can_run(self, origin_url, head, mode, push_gate=None, branch=None):
        self.asked.append((origin_url, head, mode))
        self.push_gate, self.branch = push_gate, branch
        if isinstance(self.cannot_run, Exception):
            raise self.cannot_run
        return self.cannot_run

    def prepare(self, h, task_id, nonce, spec):
        assert spec["origin_url"] == self.origin
        self.prepared = spec
        if self.fail_prepare:
            self.reachable = False
        return super().prepare(h, task_id, nonce, spec)

    def start(self, h, n, digest):
        _, _, spec_blob = self.runs[h].puts["spec"]
        assert json.loads(spec_blob)["options"]["placement_github_networks"] == "192.0.2.0/24"
        result = super().start(h, n, digest)
        self.last_unit = placement.unit_name(h, n)
        self.ready.set()
        return result

    def get(self, h, n, name, offset, limit, *, timeout):
        """Artifact and recovery files come from the peer's own code and run directory, as every real copy reads them."""
        try:
            return super().get(h, n, name, offset, limit, timeout=timeout)
        except placement.HandsRefused as exc:
            delegated = name.startswith("artifact-") or name in {
                placement.RECOVERY_META_BLOB, placement.RECOVERY_BUNDLE_BLOB,
            }
            if exc.code != "not_listed" or not delegated or self.peer is None:
                raise
        try:
            return self.peer.get(h, n, name, offset, limit)[1]
        except hands_serve.Refusal as exc:
            raise placement.HandsRefused(exc.code) from None

    def release(self, h, *, keep=False):
        super().release(h, keep=keep)
        if self.deletes and self.peer is not None:
            self.peer.release(h, keep=keep)

    def outputs(self, h, n):
        run = self.runs[h]
        task, nonce = run.task_id, run.nonce
        if self.linger:
            return placement.FakeProvider({}, linger=True)
        peer_state = self.scratch / "peer-state"
        peer = hands_serve.Host(
            hands_serve.ServeSettings(PEER, peer_state, WHEEL, repositories={self.origin: self.scratch / "repo"}),
            self.scratch / "peer.json",
        )
        self.peer = peer
        peer._launch_busy = lambda *_: False  # systemd's part: ``InProcessHands`` answers it
        peer_run, launch = peer.run_dir(h), peer.launch_dir(h, n)
        worktree, out = peer_run / "checkout", launch / "out"
        if self.write is None:
            worktree.mkdir(parents=True, exist_ok=True)  # a real Hands prepare may have checked out the tree
        else:  # hands_serve.prepare's checkout: a linked worktree of the peer's clone at the start head
            run_git(self.scratch / "repo", "worktree", "add", "--detach", str(worktree), self.prepared["head"])
        out.mkdir(parents=True)
        blobs = {name: bytes(item[2]) for name, item in run.puts.items()}
        placement._write_json(peer_run / "run.json", {"task_id": task, "nonce": nonce, "origin_url": self.origin},
                              root=peer_state)
        for name, body in blobs.items():
            assert peer.put(h, name, store.digest(body), len(body), 0, body) == {"committed": len(body)}
        digest = placement.launch_digest(task, nonce, PEER, n, placement.inputs_digest(blobs))
        placement._write_json(launch / "launch.json", {"launch_digest": digest}, root=peer_state)

        def fake_boundary(argv, *, stdin, stdout, stderr, cwd, env, start_new_session):
            assert cwd == worktree and start_new_session
            assert argv[argv.index("--placement-state") + 1] == str(peer_state)
            assert argv[argv.index("--placement-launch") + 1] == str(n)
            assert argv[argv.index("--placement-github-network") + 1] == "192.0.2.0/24"
            assert "--task-artifacts" in argv
            assert f"{peer_relay.RELAY_ENV}=main-fleet" in argv and peer_relay.RELAY_ENV not in env
            assert ("--sources-mcp" in argv) is self.expect_sources
            self.boundary_argv = argv
            assert stdin.read() == blobs["prompt"]
            receipt = Path(argv[argv.index("--receipt") + 1])
            self.worker_tasks = Path(env["LU_TASKS_DIR"])
            assert self.worker_tasks == receipt.parent
            record = json.loads(receipt.with_name("task.json").read_bytes())
            assert (record["task_id"], record["run_nonce"], record["parent_task_id"]) == (task, nonce, "claude-cto")
            directory = self.worker_tasks / f"{task}.artifacts"
            directory.mkdir(mode=0o700)
            for name, body in self.artifacts.items():
                target = directory / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
            self.write_outputs(receipt, record, n)
            stderr.write(self.client_error)
            stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}\n')
            return SimpleNamespace(returncode=0)

        with pytest.MonkeyPatch.context() as monkeypatch:
            if self.expect_sources:
                from tests.conftest import HOST_BINDING_ENV_VARS

                binding = build_host_layout(self.scratch / "bound-product")
                product = Path(binding.data["repos"]["public"])
                shutil.copytree(Path(os.environ["LU_PRODUCT_ROOT"]) / ".mcp", product / ".mcp")
                # The peer clone identifies the Sources consumer. Only the bound product supplies policy.
                if self.clone_declares_sources:
                    from lu_machinery.agent_runtime.sources_read_only import SERVER_RELATIVE_PATH

                    declaration = self.scratch / "repo" / SERVER_RELATIVE_PATH
                    declaration.parent.mkdir(parents=True)
                    declaration.write_text("# The relay must not read annotations from this clone.")
                (product / ".mcp.json").write_text(json.dumps({
                    "mcpServers": {"sources": {"url": verify_run.DEFAULT_SOURCES + "/mcp"}},
                }))
                for name in HOST_BINDING_ENV_VARS:
                    monkeypatch.delenv(name, raising=False)
                monkeypatch.setenv(host_context.CONTEXT_ENV, str(binding.file))
                monkeypatch.setenv("LU_PYTHON", str(binding.python))
                assert isinstance(host_context.load_host_context(role="state"), host_context.HostContext)
            monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, "")
            monkeypatch.setenv(hands_serve.MONITOR_HOST_ID_ENV, "")
            monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(out))
            monkeypatch.setenv(worker.ownership.TASK_ID_ENV, task)
            monkeypatch.setattr(worker.os, "umask", lambda _: 0o077)
            shims = self.scratch / "runtime" / "agent_runtime" / "shims"  # the agent git shim a write run requires
            shims.mkdir(parents=True, exist_ok=True)
            (shims / "git").write_text("#!/bin/sh\n")
            (shims / "git").chmod(0o755)
            monkeypatch.setenv(peer_relay.RELAY_ENV, "main-fleet")
            monkeypatch.setattr(worker, "_build_invocation", lambda spec, *, placed_tasks, placed_boundary_key=None: Invocation(
                [sys.executable, *([] if self.write is None else [str(spec.final_file)])],
                spec.prompt_file.read_bytes(), {"PATH": str(shims)}, spec.final_file))
            monkeypatch.setattr(worker.providers, "read_only_refusal", lambda *_: None)
            real_popen = subprocess.Popen

            def popen(argv, *args, **kwargs):
                if "--placement-launch" in argv:
                    return fake_boundary(argv, *args, **kwargs)
                return real_popen(argv, *args, **kwargs)

            monkeypatch.setattr(worker.subprocess, "Popen", popen if self.write is None else self.write)
            monkeypatch.setattr(worker, "communicate", lambda *_a, **_kw: False)
            monkeypatch.setattr(hands_serve, "_own_cgroup", lambda: "/fixture-unit")
            if not self.expect_sources:
                monkeypatch.setattr(hands_serve, "sources_available", lambda: self.capabilities.get("sources_available", False))
            monkeypatch.setenv("INVOCATION_ID", "a" * 32)
            assert peer.gate(h, n) == 0
            monkeypatch.setenv("INVOCATION_ID", "b" * 32)
            assert peer.exec(h, n) == 2 and _refused_only(out, "hands_serve: exec_gate_mismatch")
            monkeypatch.setenv("INVOCATION_ID", "a" * 32)
            peer_prompt = peer_run / "inputs" / "data" / "prompt"
            prompt = blobs["prompt"]
            peer_prompt.write_bytes(bytes([prompt[0] ^ 1]) + prompt[1:])
            assert peer.exec(h, n) == 2 and _refused_only(out, "hands_serve: exec_input_digest_mismatch")
            peer_prompt.write_bytes(prompt)
            exit_status = peer.exec(h, n)
            assert exit_status == (2 if self.exec_refusal else self.exit_status)
            if self.expect_sources and self.exec_refusal != "placement_sources_unavailable":
                assert os.environ["LU_PRODUCT_ROOT"] == binding.data["repos"]["public"]
                assert (os.environ[host_context.CONTEXT_ENV] != str(binding.file)) is (self.write is None)
            monkeypatch.delenv("MAINPID", raising=False)
            monkeypatch.setenv("SERVICE_RESULT", "exit-code" if exit_status else "success")
            monkeypatch.setenv("EXIT_CODE", "exited")
            monkeypatch.setenv("EXIT_STATUS", str(exit_status))
            assert peer.seal(h, n) == 0
        files = {path.name: path.read_bytes() for path in out.iterdir() if path.is_file()}
        if self.exec_refusal:
            assert files.keys() == {"stderr", placement.AUDIT_BLOB} and self.exec_refusal in files["stderr"].decode()
        else:
            expected = ({*placement.PARSER_INPUTS, placement.RECEIPT_BLOB, placement.DELIVERY_BLOB}
                        if self.write is None else {*placement.PARSER_INPUTS, placement.COMMITS_BLOB})
            if self.artifacts:
                expected.add(placement.ARTIFACT_MANIFEST)
                expected.update(f"artifact-{i}" for i in range(len(self.artifacts)))
            if not self.commits:
                expected.remove(placement.COMMITS_BLOB)
            assert files.keys() == expected | {placement.AUDIT_BLOB}
        seal = json.loads((launch / "seal").read_bytes())
        assert (seal["launch_digest"], seal["invocation_id"], seal["exit_status"]) == (digest, "a" * 32, exit_status)
        assert seal["files"] == {name: {"size": len(body), "sha256": store.digest(body)} for name, body in files.items()}
        return placement.FakeProvider(files, exit_status, linger=self.hangs)

    def write_outputs(self, receipt, record, n):
        task, nonce = record["task_id"], record["run_nonce"]
        broker = write_boundary._Broker.__new__(write_boundary._Broker)
        broker.boundary = SimpleNamespace(args=SimpleNamespace(task_id=task))
        broker.final_delivery = write_boundary._final_delivery(record, task, nonce)
        broker.final_publish_attempted = False
        broker.deferred_delivery = receipt.with_name(placement.DELIVERY_BLOB)
        reply = broker._fleet_publish({"channel": "cto", "sender": task, "recipient": "claude-cto",
                                       "body": "Placed review complete."})
        assert json.loads(reply["stdout"]) == {"status": "deferred"}
        Path(record["result_file"]).write_text(
            json.dumps({"payload": json.loads(self.final_text), "changes": "none"}) if self.final_text.startswith("{")
            else self.final_text + '\nchanges: "none"')
        receipt.write_text(json.dumps({
            "schema": 1, "task_id": task, "mode": "read-only", "status": "ran", "canary": {"passed": True},
            "import": {"status": "unchanged"}, "launch_id": f"{task}:{nonce}:{n}",
            "sources": self.source_evidence if "--sources-mcp" in self.boundary_argv else {"status": "disabled"},
        }))


class SupervisorInput(io.BytesIO):
    def close(self):
        pass  # The test runs the detached supervisor entry point in this process.


@pytest.fixture
def world(tmp_path, monkeypatch, capsys, hermetic_monitor):
    state = tmp_path / "state"
    tasks = state / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    state.chmod(0o700)
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-b", "main")
    run_git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "Initial")
    run_git(repo, "remote", "add", "origin", ORIGIN)
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.delenv(worker.ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.delenv("LU_PLACEMENT_SETTINGS", raising=False)
    metadata = {"key": "machinery", "github": REPO, "role": "public-code"}
    monkeypatch.setattr(git, "resolve_repo", lambda _key=None: (repo, metadata))
    monkeypatch.setattr(git, "registry_path", lambda *_: None)
    monkeypatch.setattr(worker.agy_sandbox, "public_repository", lambda slug: slug == REPO)
    monkeypatch.setattr(worker.agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(write_boundary, "github_networks", lambda: (ipaddress.ip_network("192.0.2.0/24"),))
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *a, **k: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *a, **k: None)
    monkeypatch.setattr(cli.host_admission, "check_credit", lambda *a: None)
    monkeypatch.setattr(worker, "_trace_refusal", lambda *a: None)
    monkeypatch.setattr(worker, "_allowance", lambda *a: {})
    reap = worker._reap_settled
    monkeypatch.setattr(worker, "_reap_settled", lambda *a, **k: None)
    build = worker.runtime_context.build
    monkeypatch.setattr(worker.runtime_context, "build", lambda *a, **k: Invocation(["local-provider"], b"", {}, None))
    hands = Hands(tmp_path)
    supervisor = SupervisorInput()
    monkeypatch.setattr(worker.admission, "spawn_supervisor", lambda *a, **k: (SimpleNamespace(pid=os.getpid(), stdin=supervisor), {}))
    messages = []

    class Publisher:
        def publish(self, key, channel, sender, recipient, body):
            messages.append((key, channel, sender, recipient, body))
            return f"message-{len(messages)}"

    monkeypatch.setattr(placement, "FleetPublisher", Publisher)
    monkeypatch.setattr(placement.PlacementConfiguration, "hands", lambda self, server: hands)
    index = placement.ChargeIndex(placement.state_directory(tasks))
    default_config = state / "placement.json"
    override_config = tmp_path / "override.json"

    def enable(classes=("codex:read-only",), *, use_default=False, weight="manual_only"):
        config = default_config if use_default else override_config
        config.write_text(json.dumps({
            "settings": {"enabled": True, "import_free_floor_bytes": 1, "retry_interval_s": 0.02},
            "protocol_version": 1, "wheel_sha256": WHEEL,
            "bind_address": "10.20.30.1", "private_network_subnet_cidr": "10.20.30.0/24",
            "servers": {PEER: {"address": "10.20.30.2", "host_key_alias": "fixture", "identity_file": str(tmp_path / "key"),
                               "known_hosts_file": str(tmp_path / "known_hosts"), "weight": weight, "worker_limit": 1,
                               "classes": list(classes), "runner_reserve_bytes": 1024**3}},
            "classes": {name: {"memory_bytes": 2 * 1024**3, "cpu": 1} for name in classes},
        }))
        if not use_default:
            monkeypatch.setenv(placement.SETTINGS_ENV, str(config))
        return config

    def bind_state():
        binding = tmp_path / "state-binding.json"
        binding.write_text(json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(state)}))
        for name in host_context._state_assertions(state):
            if name != "LU_TASKS_DIR":
                monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(host_context.CONTEXT_ENV, str(binding))

    def dispatch(*args, task=TASK, initialize_process=False):
        code = cli.main(["dispatch", "--agent", "codex", "--model", MODEL, "--mode", "read-only", "--repo", "machinery",
                         "--base", "HEAD", "--prompt", "Review this public checkout.", "--task-id", task,
                         "--initiator", "claude-cto", *args], initialize_process=initialize_process)
        return code, capsys.readouterr()

    def supervise(task=TASK):
        worker.supervise(tasks / f"{task}.json", **json.loads(supervisor.getvalue()))
        return worker.wait(task, timeout=1)[0]

    return SimpleNamespace(tasks=tasks, hands=hands, reap=reap, enable=enable, dispatch=dispatch, supervise=supervise,
                           index=index, messages=messages, metadata=metadata, repo=repo,
                           default_config=default_config, bind_state=bind_state, build=build)


@pytest.fixture
def local_origin(world, tmp_path, monkeypatch):
    from lu_machinery.fleet_comms.authority import AuthorityService

    # Landing checks this fixture's inbox, even when pytest itself runs on a placed worker.
    monkeypatch.delenv(peer_relay.RELAY_ENV, raising=False)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "plane"))
    with AuthorityService(root=tmp_path / "plane"):
        pass
    remote = tmp_path / "remote.git"
    run_git(tmp_path, "clone", "-q", "--bare", str(world.repo), str(remote))
    run_git(world.repo, "remote", "set-url", "origin", str(remote))
    run_git(world.repo, "fetch", "-q", "origin")
    world.metadata.update(github=str(remote), transport="file")
    world.hands.origin = str(remote)
    monkeypatch.setattr(worker.agy_sandbox, "public_repository", lambda slug: slug == str(remote))
    return remote


@pytest.mark.parametrize("caller", ["cto", "coordinator", "worker-review", "ready-queue"])
def test_automatic_dispatch_does_not_lose_host_override(world, monkeypatch, caller):
    """Dropping the host override silently sends children to main when the default is absent."""
    override = world.enable(weight="normal")
    args = ["--dry-run"]
    if caller in {"coordinator", "worker-review"}:
        options = {}
        if caller == "coordinator":
            options = {"orchestrator_stream": "epic:9", "orchestrator_run_nonce": "abcdef12"}
            monkeypatch.setattr(environment, "orchestrator_identity",
                                lambda *_a, **_kw: SimpleNamespace(slot="test-slot", session_epic="test"))
        else:
            from lu_machinery.review import record_cf_verdict

            head = run_git(world.repo, "rev-parse", "HEAD")
            monkeypatch.setattr(record_cf_verdict, "_pr", lambda *_: {"headRefName": "topic", "headRefOid": head})
            monkeypatch.setattr(record_cf_verdict, "_pr_files_and_tier", lambda *_: ([], "high"))
            monkeypatch.setattr(git, "review_branch_start", lambda *_a, **_kw: head)
            monkeypatch.setattr(cli.checks, "check_branch_author_families", lambda *_: None)
            monkeypatch.setattr(cli.checks, "check_review_required_checks", lambda *_: None)
            args.extend(["--pr", "42", "--branch", "topic", "--pinned-head", head])
        parent = TaskSpec("parent", "codex", MODEL, "high", "workspace-write", world.repo,
                          world.tasks / "parent.prompt", world.tasks / "parent.result", options=options)
        env = worker._provider_env(parent)
        assert env.get(placement.SETTINGS_ENV) == str(override)
        monkeypatch.setattr(os, "environ", env)
    elif caller == "ready-queue":
        args.extend(["--initiator", "ready-queue", "--worktree"])
    code, output = world.dispatch(*args, initialize_process=caller == "ready-queue")
    assert code == 0, output.err
    assert json.loads(output.out)["server"] == PEER


def test_worker_empty_placement_override_cannot_enable_default(world, monkeypatch):
    """An explicitly disabled parent must not re-enable the configured default in a worker."""
    world.enable(weight="normal", use_default=True)
    monkeypatch.setenv(placement.SETTINGS_ENV, "")
    spec = TaskSpec("parent", "codex", MODEL, "high", "workspace-write", world.repo,
                    world.tasks / "parent.prompt", world.tasks / "parent.result")
    assert worker._provider_env(spec).get(placement.SETTINGS_ENV) == ""


@pytest.mark.parametrize("explicit", [False, True])
def test_busy_main_cannot_veto_idle_peer_write(world, local_origin, monkeypatch, explicit):
    """The local load and memory precheck must not veto an admitted peer at plan or reservation."""
    world.enable(("codex:workspace-write",), weight="normal")
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
        mem_available_bytes=1, load1=1000, cpu_count=1, proc_available=True))
    args = ("--mode", "workspace-write", "--base", "origin/main")
    code, output = world.dispatch(*args, "--server", "main", "--dry-run")
    assert code == 3 and "MemAvailable" in output.err and "1-minute load" in output.err, output.err
    target = ("--server", PEER) if explicit else ()
    code, output = world.dispatch(*args, *target, "--dry-run")
    assert code == 0, output.err
    assert json.loads(output.out)["server"] == PEER
    code, output = world.dispatch(*args, *target)
    assert code == 0, output.err
    assert store.read(TASK)["server"] == PEER and world.index.count(PEER) == 1


def test_dry_run_on_a_peer_refuses_a_task_branch_the_start_refuses(world):
    """Defect class (#3171): a dry run for a peer skips the local worktree that its start creates first."""
    world.enable()
    run_git(world.repo, "branch", f"codex/{TASK}")
    for extra in (["--dry-run"], []):
        code, output = world.dispatch("--server", PEER, *extra)
        assert code == 2, output.err
        assert not extra or (not output.out and f"branch already exists: codex/{TASK}" in output.err)


@pytest.mark.parametrize(
    ("resource", "value", "expected_reason"),
    [
        ("available_memory_bytes", 0, "below_memory_floor"),
        ("available_memory_bytes", 5 * 1024**3, "does_not_fit"),
    ],
)
def test_peer_shortfall_cannot_be_covered_by_idle_main(world, monkeypatch, resource, value, expected_reason):
    """A peer below the memory floor or its class reserve is never selected, even by an explicit request."""
    world.enable(weight="normal")
    hello = world.hands.hello()
    monkeypatch.setattr(world.hands, "hello", lambda: {**hello, resource: value})
    code, output = world.dispatch("--dry-run")
    assert code == 0, output.err
    assert json.loads(output.out)["placement"]["refused"] == {PEER: expected_reason}
    code, output = world.dispatch("--server", PEER, "--dry-run")
    assert code == 2 and expected_reason in output.err


@pytest.fixture
def queued_peer(world, monkeypatch):
    """Run a detached waiter's attempts on demand, using its original ticket and brief."""
    world.enable(weight="normal")
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker",
                        lambda *_a, **_k: (SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), None))

    monkeypatch.setenv("DISPATCH_MIN_METER_LAUNCH_INTERVAL_S", "0")
    monkeypatch.delenv("LU_DISPATCH_CLOSED_SERVER_FILE", raising=False)

    def attempt(task, *, retry=False, server=PEER):
        flags = ("--server", server) if server else ()
        with monkeypatch.context() as tr:
            if retry:
                ticket = next(t for t in queue.tickets() if t["task_id"] == task)
                tr.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
                tr.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(task.encode())))
            return world.dispatch(*flags, "--prompt", task, task=task, initialize_process=True)[0]

    return attempt


@pytest.fixture
def meta_reply(world, monkeypatch):
    """Drive the real boundary with typed results from the shared client, entirely offline."""
    from lu_machinery.common import github_client

    root = world.tasks / f"{TASK}.inputs"
    root.mkdir()
    (root / "input").write_bytes(b"data")
    monkeypatch.setattr(write_boundary, "github_networks", github_networks)
    complete = {name: ["192.0.2.0/24"] for name in ("web", "api", "git", "packages")}
    replies = []

    def run(args, **kwargs):
        assert args == ["gh", "api", "meta"]
        result = replies.pop(0) if replies else github_client.Result(complete)
        if isinstance(result, BaseException):
            raise result
        return github_client._result_process(args, result, {}, kwargs)

    monkeypatch.setattr(github_client, "_run_command", run)
    return replies


@pytest.mark.parametrize("already_waiting", [False, True])
def test_github_holds_keep_the_start_until_each_reset(world, queued_peer, meta_reply, monkeypatch, already_waiting):
    """Two rate limits must neither consume a name nor trigger a full attempt before either reset."""
    from lu_machinery.common import github_client

    now = int(time.time())
    elapsed = 0
    monkeypatch.setattr(queue, "time", SimpleNamespace(monotonic=lambda: elapsed, time=lambda: now + elapsed))
    if already_waiting:
        world.hands.capabilities["load_per_cpu"] = 100.0
        assert queued_peer(TASK) == 0
        world.hands.capabilities.clear()
        [original] = queue.tickets()
    meta_reply.extend(github_client.Result(status=429, error="github_rate_limited", reason="secondary_hold",
                                          reset_at=now + delay) for delay in (60, 170))
    assert queued_peer(TASK, retry=already_waiting) == (os.EX_TEMPFAIL if already_waiting else 0)
    if not already_waiting:
        [original] = queue.tickets()
    ticks = iter([59, 60, 169, 170])
    attempts = []

    def pause(ticket):
        nonlocal elapsed
        elapsed = next(ticks)
        assert not store.list_tasks()
        assert queue.view(ticket)["position"] == 1
        # The shared watcher should leave the payload parked until the same ticks as a legacy waiter.
        assert queue._ready({**ticket, "offset": 0}, [ticket], True, {}) == (elapsed in (60, 170))
        for key in ("run_nonce", "queued_at", "priority", "task_id"):
            assert ticket[key] == original[key]

    def attempt(*_):
        attempts.append(elapsed)
        return subprocess.CompletedProcess([], queued_peer(TASK, retry=True), b"", b"")

    monkeypatch.setattr(queue, "_pause", pause)
    monkeypatch.setattr(queue, "_attempt", attempt)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"brief": ""}'))
    assert queue.main([original["file"], original["run_nonce"]]) == 0
    assert attempts == [60, 170]
    assert not queue.tickets()
    record = world.supervise()
    assert record["status"] == "done" and record["run_nonce"] == original["run_nonce"]
    assert [r["status"] for r in store.list_tasks()] == ["done"]


def test_recovered_github_does_not_let_later_orders_pass_a_busy_peer_wait(world, queued_peer, meta_reply):
    """A stale GitHub failure loses queue priority and forces full retries while the peer is busy."""
    from lu_machinery.common import github_client

    meta_reply.append(github_client.Result(status=503, error="github_http_error"))
    assert queued_peer(TASK) == 0
    world.hands.capabilities["load_per_cpu"] = 100.0
    assert queued_peer(TASK, retry=True) == os.EX_TEMPFAIL
    [waiting] = queue.tickets()
    can_skip = queue._still_waiting(waiting, account_pinned=False)
    world.hands.capabilities.clear()
    assert queued_peer("later") == 0
    assert store.read("later", missing_ok=True) is None
    assert queue.find("later")["position"] == 2 and can_skip
    assert queued_peer(TASK, retry=True) == 0
    assert store.read(TASK)["run_nonce"] == waiting["run_nonce"]


@pytest.mark.parametrize("status", [503, 599, "timeout"])
def test_unreachable_github_spends_one_grace_from_first_order(world, queued_peer, meta_reply, monkeypatch, status):
    """A missing reset must neither drop the initial order nor renew its outage on each retry."""
    from lu_machinery.common import github_client

    elapsed = 0
    monkeypatch.setattr(queue, "time", SimpleNamespace(monotonic=lambda: elapsed))
    failure = (subprocess.TimeoutExpired("gh", 60) if status == "timeout"
               else github_client.Result(status=status, error="github_http_error"))
    meta_reply.extend([failure] * 3)
    assert queued_peer(TASK) == 0
    elapsed = 599
    assert queued_peer(TASK, retry=True) == os.EX_TEMPFAIL
    assert not store.list_tasks()
    elapsed = 600
    assert queued_peer(TASK, retry=True) == 2


def test_github_reset_beyond_grace_ends_without_an_early_attempt(world, queued_peer, meta_reply, monkeypatch):
    """The outage limit must still settle the ticket and notify when a hold forbids even a final probe."""
    from lu_machinery.common import github_client
    from lu_machinery.fleet_comms import authority

    now = int(time.time())
    elapsed = 0
    monkeypatch.setattr(queue, "time", SimpleNamespace(monotonic=lambda: elapsed, time=lambda: now + elapsed))
    meta_reply.append(github_client.Result(status=429, error="github_rate_limited", reason="retry_after",
                                          reset_at=now + 900))
    assert queued_peer(TASK) == 0
    [original] = queue.tickets()
    ticks = iter([599, 600])
    notices = []

    def pause(_):
        nonlocal elapsed
        elapsed = next(ticks)

    monkeypatch.setattr(queue, "_pause", pause)
    monkeypatch.setattr(queue, "_attempt", lambda *_: pytest.fail("retried before reset"))
    monkeypatch.setattr(authority, "open_authority_service", lambda: contextlib.nullcontext(
        SimpleNamespace(publish_message=lambda **kw: notices.append(kw["body"]) or SimpleNamespace(message_id="sent"))))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"brief": ""}'))
    assert queue.main([original["file"], original["run_nonce"]]) == 0
    [record] = store.list_tasks()
    assert elapsed == 600 and record["status"] == "failed" and record["run_nonce"] == original["run_nonce"]
    assert "placement_github_networks_unavailable" in record["error"]
    assert len(notices) == 1 and not queue.tickets()
    assert TASK in notices[0] and "GitHub" in notices[0] and "address ranges" in notices[0]


def test_missing_package_ranges_still_refuse_the_start(world, queued_peer, meta_reply):
    """An incomplete HTTP 200 must never wait, fall through to a peer launch or use previous ranges."""
    from lu_machinery.common import github_client

    meta_reply.append(github_client.Result({name: ["192.0.2.0/24"] for name in ("web", "api", "git")}))
    assert queued_peer(TASK) == 2
    assert not queue.tickets() and not world.hands.hello_calls
    assert not world.index.count(PEER)


def _close(world, server=PEER, *, expired=False):
    until = (datetime.now(UTC) + timedelta(hours=-1 if expired else 1)).isoformat()
    path = world.tasks.parent / "cto" / "closed-server.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"server": server, "until": until, "reason": "restart"}))
    return until


def test_placed_retry_outlives_the_turn_scratch(world, queued_peer, monkeypatch, tmp_path):
    """The peer's supervisor still needs the ordering turn's temporary files on main."""
    import tempfile

    scratch = tmp_path / "turn"
    scratch.mkdir()
    waiter = {}

    def park(*args, **kwargs):
        waiter.update(kwargs["env"])
        return SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), None

    with monkeypatch.context() as turn:
        turn.setattr(dispatch_isolation, "spawn_detached_worker", park)
        turn.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "claude-cto")
        turn.setenv("LU_CODEX_HOOK_CONTEXT", str(scratch / "hook"))
        for name in ("LU_TASK_SCRATCH", "TMPDIR", "TMP", "TEMP"):
            turn.setenv(name, str(scratch))
        turn.setitem(world.hands.capabilities, "available_memory_bytes", 1)
        assert queued_peer(TASK) == 0
    [ticket] = queue.tickets()
    scratch.rmdir()
    monkeypatch.setattr(os, "environ", waiter)
    spawn = dispatcher_admission.spawn_supervisor

    def probe(*args, **kwargs):
        with tempfile.TemporaryFile(dir=os.environ.get("TMPDIR")):
            return spawn(*args, **kwargs)

    monkeypatch.setattr(dispatcher_admission, "spawn_supervisor", probe)
    assert queued_peer(TASK, retry=True) == 0, store.read(TASK)["error"]
    record = store.read(TASK, ticket["run_nonce"])
    assert record["server"] == PEER and record["parent_task_id"] == "claude-cto"
    assert all(str(scratch) not in value for value in waiter.values())
    settled = world.supervise()
    assert settled["status"] == "done" and world.hands.provider_execs == 1, settled.get("error")


def test_queued_launch_refusal_is_the_owner_handover(world, queued_peer, monkeypatch, tmp_path):
    """A failed scope is only recorded, or the waiter and supervisor each send the owner a message."""
    from lu_machinery.dispatcher import item_owner
    from lu_machinery.fleet_comms import authority

    def refuse(*args, **kwargs):
        raise dispatcher_admission.LaunchRefused("scope refused", {
            "status": "failed", "error": "worker_memory_cap_unverified: private-path",
            "returncode_reason": "dispatch_fallback_refused",
        }, never_started=True)

    def mailbox():
        return authority.AuthorityService(root=tmp_path / "mail")

    monkeypatch.setattr(authority, "open_authority_service", mailbox)
    with monkeypatch.context() as busy:
        busy.setitem(world.hands.capabilities, "available_memory_bytes", 1)
        assert queued_peer(TASK) == 0
    monkeypatch.setattr(dispatcher_admission, "spawn_supervisor", refuse)
    assert queued_peer(TASK, retry=True) != 0
    queue._sweep()
    record = store.read(TASK)
    item_owner.hand_over([record])
    with mailbox() as service:
        [lease] = service.claim_deliveries("claude-cto", "reader", lease_seconds=60, max_attempts=3)
        message = service.read_message_body(lease.delivery.message_id)
        assert record["owner_handover"]["message_id"] == lease.delivery.message_id
        assert "worker_memory_cap_unverified" in message and "private-path" not in message


def test_closure_override_is_reread_and_rejects_non_utc_or_empty_reason(world, queued_peer, monkeypatch, caplog):
    """A worker caches a stale closure, or an invalid override silently changes placement."""
    path = world.repo.parent / "override-closure"
    monkeypatch.setenv("LU_DISPATCH_CLOSED_SERVER_FILE", str(path))
    until = datetime.now(UTC) + timedelta(hours=1)
    entry = {"server": PEER, "until": until.isoformat(), "reason": "restart"}
    path.write_text(json.dumps(entry))
    assert queued_peer("waiting") == 0 and queue.find("waiting")
    for bad in ({"reason": " "}, {"until": until.replace(tzinfo=None).isoformat()}):
        caplog.clear()
        path.write_text(json.dumps({**entry, **bad}))
        assert "server_closed" not in queue.find("waiting")["limits"]
        assert any(r.name == placement.__name__ and r.levelname == "WARNING" for r in caplog.records)
    path.unlink()
    assert queued_peer("waiting", retry=True) == 0
    assert store.read("waiting")["server"] == PEER


def test_closed_server_queues_new_pin_but_flexible_work_runs_elsewhere(world, queued_peer):
    """A closed peer is still probed and takes a new job, or stalls unrelated work."""
    _close(world)
    assert queued_peer("pinned") == 0
    assert queue.find("pinned") and store.read("pinned", missing_ok=True) is None
    assert queued_peer("flexible", server=None) == 0
    assert store.read("flexible")["server"] == "main"
    assert world.hands.hello_calls == world.index.count(PEER) == 0


@pytest.mark.parametrize("later_server", [None, PEER])
def test_closed_peer_keeps_flexible_waiter_first_when_main_is_full(world, queued_peer, monkeypatch, later_server):
    """A later job takes the reopened peer ahead of a flexible job that waited through the closure."""
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
        mem_available_bytes=1, load1=0, cpu_count=1, proc_available=True))
    _close(world)
    assert queued_peer("first", server=None) == 0
    assert queued_peer("first", server=None, retry=True) == os.EX_TEMPFAIL
    _close(world, expired=True)
    assert queued_peer("later", server=later_server) == 0
    assert queue.find("later") and store.read("later", missing_ok=True) is None
    assert queued_peer("first", server=None, retry=True) == 0
    assert store.read("first")["server"] == PEER


def test_closed_peer_never_gives_automatic_waiter_a_manual_only_slot(world, queued_peer, monkeypatch):
    """An automatic job claims a manual-only server during closure and blocks a pin on reopening."""
    world.enable(weight="manual_only")
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
        mem_available_bytes=1, load1=0, cpu_count=1, proc_available=True))
    _close(world)
    assert queued_peer("first", server=None) == 0 and queue.find("first")
    _close(world, expired=True)
    assert queued_peer("later") == 0 and store.read("later")["server"] == PEER


@pytest.mark.parametrize("later_server", [None, PEER])
def test_closed_main_never_takes_fallback_or_loses_peer_order(world, queued_peer, later_server):
    """A closed main takes a fallback or lets a later job take the peer the first is waiting for."""
    _close(world, "main")
    world.hands.capabilities["load_per_cpu"] = 100.0
    assert queued_peer("fallback", server=None) == 0
    assert queue.find("fallback") and queue.find("fallback")["limits"] == ["server_closed"]
    world.hands.capabilities.clear()
    assert queued_peer("later", server=later_server) == 0
    assert queue.find("later") and store.read("later", missing_ok=True) is None
    assert queued_peer("fallback", server=None, retry=True) == 0
    assert store.read("fallback")["server"] == PEER


@pytest.mark.parametrize("later_server", [None, PEER])
def test_closed_main_releases_peer_that_refused_the_waiting_commit(world, queued_peer, later_server):
    """A fallback waiting on closed main holds back work on a peer that cannot run the first job."""
    _close(world, "main")
    world.hands.cannot_run = "placed_site_deps_invalid"
    assert queued_peer("fallback", server=None) == 0
    assert queued_peer("fallback", server=None, retry=True) == os.EX_TEMPFAIL
    world.hands.cannot_run = None
    assert queued_peer("later", server=later_server) == 0
    assert queue.find("fallback") and store.read("later")["server"] == PEER


def test_unreadable_closure_warns_and_leaves_peer_open(world, queued_peer, caplog):
    """Bad operator data silently stops scheduling, or leaks private text into a warning."""
    _close(world)
    (world.tasks.parent / "cto" / "closed-server.json").write_text('{"private":')
    assert queued_peer("open") == 0 and store.read("open")["server"] == PEER
    assert any(r.name == placement.__name__ and r.levelname == "WARNING" for r in caplog.records)
    assert "private" not in caplog.text


@pytest.mark.parametrize("offline", [False, True])
def test_closed_peer_keeps_waiters_in_order_until_expiry(world, queued_peer, monkeypatch, capsys, offline):
    """A free peer starts queued jobs during closure, or a reboot drops them before it expires."""
    world.hands.capabilities["load_per_cpu"] = 100.0
    assert queued_peer("early") == queued_peer("later") == 0
    early, later = queue.tickets()
    world.hands.capabilities.clear()
    until = _close(world)
    with monkeypatch.context() as restart:
        if offline:
            restart.setattr(world.hands, "hello", Mock(side_effect=placement.HandsUnreachable("hello")))
        assert queued_peer("early", retry=True) == os.EX_TEMPFAIL
        assert queue._still_waiting(later, account_pinned=False)
        assert not world.index.quarantined(PEER)
        assert cli.main(["status", "early"]) == 0
        status = json.loads(capsys.readouterr().out)
        first, second = queue.rows(world.tasks)
        assert first == status and second["position"] == 2
        assert all("server_closed" in row["limits"] and row["closed_until"] == until for row in (first, second))
    _close(world, expired=True)
    assert queue._still_waiting(later, account_pinned=False)
    for ticket in (early, later):
        assert not queue._still_waiting(queue._held(ticket), account_pinned=False)
        task = ticket["task_id"]
        assert queued_peer(task, retry=True) == 0
        record = store.read(task)
        assert (record["server"], record["run_nonce"]) == (PEER, ticket["run_nonce"])
        assert Path(record["prompt_file"]).read_bytes() == task.encode()


@pytest.mark.parametrize("cancel", [True, False])
def test_closing_after_prepare_holds_first_launch_without_blocking_cancel(world, monkeypatch, cancel):
    """A closure during setup lets a worker start, blocks cancellation or spends its publication deadline."""
    world.enable()
    assert world.dispatch("--server", PEER, "--hard-timeout", "3600")[0] == 0
    start = placement.PlacementRun.start
    ticks = []

    def launch(run, n, digest):
        _close(world)

        def reopen(_seconds):
            assert not ticks and not world.hands.count("start")
            ticks.append(True)
            if cancel:
                run.cancel("client-1")
            else:
                _close(world, expired=True)

        # A long restart exceeds both the run and import allowances before the first launch.
        def elapsed():
            return len(ticks) * 10800

        run.clock = placement.Clock(now=lambda: time.monotonic() + elapsed(), wall=lambda: time.time() + elapsed(),
                                    sleep=reopen)
        return start(run, n, digest)

    monkeypatch.setattr(placement.PlacementRun, "start", launch)
    result = world.supervise()
    assert ticks and result["status"] == ("cancelled" if cancel else "done")
    assert world.hands.count("start") == int(not cancel)


@pytest.mark.parametrize("stage", ["hello", "can_run", "reservation"])
def test_close_between_plan_and_reservation_cannot_publish_a_peer_hold(world, queued_peer, monkeypatch, stage):
    """A restart during a live probe drops a new pin, or a stale plan spends a slot after closure."""
    confirm = world.hands.can_run

    def close(*args):
        _close(world)
        if stage != "reservation":
            raise placement.HandsUnreachable(stage)
        return confirm(*args)

    monkeypatch.setattr(world.hands, "hello" if stage == "hello" else "can_run", close)
    assert queued_peer("race") == 0
    assert queue.find("race") and world.index.count(PEER) == 0 and not world.index.quarantined(PEER)


@pytest.mark.parametrize("stage", ["hello", "can_run"])
def test_unreachable_open_peer_gets_one_bounded_grace_only_for_waiters(world, queued_peer, monkeypatch, stage):
    """A brief outage spends a waiting start's name, or a permanent outage renews its wait forever."""
    world.hands.capabilities["load_per_cpu"] = 100.0
    assert queued_peer("waiting") == 0
    [original] = queue.tickets()
    world.hands.capabilities.clear()

    def offline():
        raise placement.HandsUnreachable("hello")

    if stage == "hello":
        monkeypatch.setattr(world.hands, "hello", offline)
        assert queued_peer("new") == 2
    else:
        world.hands.cannot_run = placement.HandsReplyLost("can_run")
    clock = SimpleNamespace(monotonic=lambda: now)
    now = time.monotonic()
    monkeypatch.setattr(queue, "time", clock)
    assert queued_peer("waiting", retry=True) == os.EX_TEMPFAIL
    now += 590
    assert queued_peer("waiting", retry=True) == os.EX_TEMPFAIL
    assert queue.find("waiting")["run_nonce"] == original["run_nonce"]
    now += 11
    assert queued_peer("waiting", retry=True) == 2


def test_automatic_placement_leaves_a_peer_to_the_start_that_waits_for_it(world, monkeypatch):
    """Defect class: small jobs keep taking the peer a queued one waits for, so that one never fits (#2996)."""
    world.enable(weight="normal")
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker",
                        lambda *_a, **_k: (SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), None))
    hello = world.hands.hello()
    with monkeypatch.context() as full:
        full.setattr(world.hands, "hello", lambda: {**hello, "available_memory_bytes": 5 * 1024**3})
        code, output = world.dispatch("--server", PEER, task="big", initialize_process=True)
    assert code == 0 and "queued at position 1 (limit hit: does_not_fit)" in output.err, output.err
    code, output = world.dispatch("--no-queue", "--server", PEER, "--prompt", "Watch job.", task="watch", initialize_process=True)
    assert code == 3 and "queue_order" in output.err
    assert [ticket["task_id"] for ticket in queue.tickets()] == ["big"]
    code, output = world.dispatch("--prompt", "Another job.", task="small", initialize_process=True)
    assert code == 0, output.err
    assert (store.read("small")["server"], store.read("small")["placement"]["refused"]) == ("main", {PEER: "queue_order"})


@pytest.mark.parametrize(
    ("cause", "expected_reason"),
    [
        ("worker_memory_pool", "worker_memory_pool"),
        ("class_reserve_pool", "worker_memory_pool"),
        ("memory_pressure_unknown", "host_reading"),
        ("queue_order", "queue_order"),
    ],
)
def test_automatic_placement_moves_to_peer_when_main_is_unavailable(world, monkeypatch, cause, expected_reason):
    """Defect class (#3584 R1, R2): main with a full worker memory pool (default or agent-class reserve),
    unreadable memory PSI, or an earlier main-only queued ticket still beats a busier eligible peer and then
    fails or cuts ahead on main."""
    world.enable(weight="normal")
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker",
                        lambda *_a, **_k: (SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), None))
    hello = world.hands.hello()
    # Peer is busier than main's load (0.8 vs 0.1) so it would normally lose to main unless main is excluded.
    monkeypatch.setattr(world.hands, "hello", lambda: {**hello, "load1": 6.4, "cpu_count": 8})
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
        mem_available_bytes=64 * 1024**3, load1=0.8, cpu_count=8, proc_available=True))
    if cause == "worker_memory_pool":
        monkeypatch.setattr(
            dispatch_admission,
            "probe_pool",
            lambda reserve_gib: dispatch_admission.pool_headroom.PoolCheck(
                reserve_bytes=int(reserve_gib * 1024**3),
                memory=dispatch_admission.pool_headroom.SliceMemory(
                    current=int(3.95 * 1024**3), file_cache=0, high=4 * 1024**3, max=4 * 1024**3,
                ),
            ),
        )
    elif cause == "class_reserve_pool":
        # 2.6 GiB headroom fits the 2.5 GiB default reserve but overflows codex:read-only's 3.0 GiB class reserve.
        monkeypatch.setenv("DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB", json.dumps({"codex:read-only": 3.0}))
        monkeypatch.setattr(
            dispatch_admission,
            "probe_pool",
            lambda reserve_gib: dispatch_admission.pool_headroom.PoolCheck(
                reserve_bytes=int(reserve_gib * 1024**3),
                memory=dispatch_admission.pool_headroom.SliceMemory(
                    current=int(1.4 * 1024**3), file_cache=0, high=4 * 1024**3, max=4 * 1024**3,
                ),
            ),
        )
    elif cause == "memory_pressure_unknown":
        monkeypatch.setattr(
            dispatch_admission,
            "probe_memory_pressure",
            lambda: dispatch_admission.MemoryPressureSample(error="unreadable"),
        )
    else:
        with monkeypatch.context() as blocked:
            blocked.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
                mem_available_bytes=1, load1=0, cpu_count=1, proc_available=True))
            world.hands.cannot_run = "placed_site_deps_invalid"
            q_code, q_out = world.dispatch(task="waits-main", initialize_process=True)
            assert q_code == 0 and "queued at position 1" in q_out.err, q_out.err
        world.hands.cannot_run = None
    code, output = world.dispatch("--prompt", "Route to peer.", task="placed-peer", initialize_process=True)
    assert code == 0, output.err
    rec = store.read("placed-peer")
    assert rec["server"] == PEER
    assert rec["placement"]["refused"]["main"] == expected_reason


def test_a_waiting_start_does_not_hold_a_peer_that_refused_its_commit(world, monkeypatch):
    """Defect class (F19): a start waiting for main keeps others off an idle peer that cannot run it (#2996)."""
    world.enable(weight="normal")
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker",
                        lambda *_a, **_k: (SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), None))
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
        mem_available_bytes=1, load1=0, cpu_count=1, proc_available=True))
    world.hands.cannot_run = "placed_site_deps_invalid"
    code, output = world.dispatch(task="waits", initialize_process=True)
    assert code == 0 and "queued at position 1 (limit hit: host_memory)" in output.err, output.err
    [ticket] = queue.tickets()
    assert ticket["servers"] == ["main"]
    with monkeypatch.context() as again:  # its next try finds the peer full, so nobody asks it again
        hello = world.hands.hello()
        again.setattr(world.hands, "hello", lambda: {**hello, "available_memory_bytes": 5 * 1024**3})
        again.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
        again.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(b"Review this public checkout.")))
        assert world.dispatch(task="waits", initialize_process=True)[0] == os.EX_TEMPFAIL
    [ticket] = queue.tickets()
    assert (ticket["servers"], ticket["tries"]) == (["main"], 1)
    world.hands.cannot_run = None
    code, output = world.dispatch("--server", PEER, "--prompt", "Another job.", task="on-peer", initialize_process=True)
    assert code == 0 and store.read("on-peer")["server"] == PEER, output.err


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_a_waiting_start_claims_the_peer_again_once_its_commit_moved(world, local_origin, monkeypatch, mode):
    """Defect class (F19): each try ends at the full host before it reads the new commit, so an old refusal stays (#2996)."""
    world.enable(("codex:read-only", "codex:workspace-write"), weight="normal")
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker",
                        lambda *_a, **_k: (SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), None))
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
        mem_available_bytes=1, load1=0, cpu_count=1, proc_available=True))
    flags = ("--mode", mode, "--base", "origin/main", *(("--worktree",) if mode == "workspace-write" else ()))
    world.hands.cannot_run = "placed_site_deps_invalid"
    code, output = world.dispatch(*flags, task="waits", initialize_process=True)
    assert code == 0 and "queued at position 1" in output.err, output.err
    hello = world.hands.hello()
    monkeypatch.setattr(world.hands, "hello", lambda: {**hello, "available_memory_bytes": 5 * 1024**3})  # now it is full

    def servers_after_a_try():
        [ticket] = queue.tickets()
        with monkeypatch.context() as again:
            again.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
            again.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(b"Review this public checkout.")))
            code, output = world.dispatch(*flags, task="waits", initialize_process=True)
        assert code == os.EX_TEMPFAIL, output.err
        return queue.tickets()[0]["servers"]

    assert servers_after_a_try() == ["main"]
    run_git(world.repo, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-m", "Moved")
    run_git(local_origin, "fetch", "-q", str(world.repo), "+main:main")
    assert servers_after_a_try() == ["main", PEER]


@pytest.mark.parametrize("reader", ["queue", "admission", "launch"])
def test_a_try_that_a_malformed_limits_file_ended_goes_on_waiting(world, local_origin, tmp_path, monkeypatch, reader):
    """Defect class: a file broken during a try and mended before anyone looks again ends the waiting start as failed."""
    config = write_non_spend_down_codex_a_config(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config))
    monkeypatch.setattr(dispatch_admission, "keep_last_good", lambda *_: None)  # no copy stands in for the file
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker",
                        lambda *_a, **_k: (SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), {}))
    room = dispatch_admission.probe_host
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
        mem_available_bytes=1, load1=0, cpu_count=1, proc_available=True))
    flags = ("--server", "main", "--mode", "workspace-write", "--worktree", "--base", "origin/main")
    code, output = world.dispatch(*flags, task="waits", initialize_process=True)
    assert code == 0 and "queued at position 1" in output.err, output.err
    [ticket] = queue.tickets()
    (config / "admission_limits.json").write_text("{")
    clear_runtime_cache("admission_limits.json")  # each try is a new process
    if reader == "admission":  # the file breaks after the queue read its own setting
        monkeypatch.setattr(queue, "enabled", lambda: True)
    if reader == "launch":  # there is room again, and the file breaks after admission read it
        (config / "admission_limits.json").unlink()
        monkeypatch.setattr(dispatch_admission, "probe_host", room)
        read_caps = dispatcher_admission.load_worker_memory_caps_gib

        def broken(*args):
            (config / "admission_limits.json").write_text("{")
            return read_caps(*args)

        monkeypatch.setattr(dispatcher_admission, "load_worker_memory_caps_gib", broken)
    monkeypatch.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(b"Review this public checkout.")))
    code, output = world.dispatch(*flags, task="waits", initialize_process=True)
    assert code == os.EX_TEMPFAIL, output.err
    [still] = queue.tickets()
    assert still["holds_back"] and still["waits_for"] == ticket["waits_for"] and store.read("waits", missing_ok=True) is None
    if reader == "launch":  # once the start is reserved nothing reads the file again, so a new typo cannot end it
        (config / "admission_limits.json").unlink()
        monkeypatch.setattr(dispatcher_admission, "load_worker_memory_caps_gib", read_caps)
        create = git.create_worktree

        def create_and_break(*args, **kwargs):
            (config / "admission_limits.json").write_text("{")
            return create(*args, **kwargs)

        monkeypatch.setattr(git, "create_worktree", create_and_break)
        monkeypatch.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
        monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(b"Review this public checkout.")))
        code, output = world.dispatch(*flags, task="waits", initialize_process=True)
        assert code == 0 and store.read("waits", ticket["run_nonce"])["status"] == "spawning", output.err


@pytest.mark.parametrize("case", ["branch", "pr", "fifo", "write-inputs", "symlink", "not-directory", "link", "hardlink", "unreadable",
                                "traversal", "count", "budget", "control"])
def test_main_only_dependencies_never_reach_a_peer(world, local_origin, case):
    """Automatic placement keeps takeovers on main. Only a branch-bound takeover can opt into a peer."""
    world.enable(("codex:read-only", "codex:workspace-write"), weight="normal")
    args = ["--dry-run"]
    if case in {"branch", "pr", "write-inputs"}:
        args.extend(["--mode", "workspace-write", "--base", "origin/main"])
    if case in {"branch", "pr"}:
        run_git(local_origin, "branch", "topic", "main")
        args.extend(["--branch", "topic"] if case == "branch" else ["--pr", "42"])
        reason = "ownership"
    else:
        inputs = world.tasks / f"{TASK}.inputs"
        if case == "symlink":
            inputs.symlink_to(world.tasks / "missing")
        elif case == "not-directory":
            inputs.touch()
        else:
            inputs.mkdir()
            leaf = inputs / "file"
            (inputs / ".hidden").write_text("staged")
            if case == "fifo":
                os.mkfifo(leaf)
            elif case == "link":
                leaf.symlink_to(inputs, target_is_directory=True)
            elif case == "hardlink":
                leaf.hardlink_to(inputs / ".hidden")
            elif case == "unreadable":
                leaf.touch(mode=0)
            elif case == "traversal":
                (inputs / ".git").mkdir()
            elif case == "count":
                for index in range(placement.MAX_STAGED_FILES):
                    (inputs / str(index)).touch()
            elif case == "budget":
                config = Path(os.environ[placement.SETTINGS_ENV])
                settings = json.loads(config.read_bytes())
                settings["settings"]["upload_budget_bytes"] = 2048
                config.write_text(json.dumps(settings))
                leaf.write_bytes(b"a" * 1900)  # Files alone fit. The prompt, spec and manifest do not.
            elif case == "control":
                (inputs / "bad\u202e").touch()
            else:
                leaf.symlink_to(inputs / ".hidden")
        reason = ".inputs"
    code, output = world.dispatch(*args)
    assert code == 0, output.err
    assert json.loads(output.out)["server"] == "main"
    code, output = world.dispatch(*args, "--server", PEER)
    if case == "branch":
        assert code == 0, output.err
        assert json.loads(output.out)["server"] == PEER
        # A caller-supplied commit would skip remote branch discovery and invalidate the publication lease.
        code, output = world.dispatch(*args, "--server", PEER, "--pinned-head", run_git(local_origin, "rev-parse", "main"))
        assert code == 2 and "placement_requires_main" in output.err and "ownership" in output.err
        assert store.read(TASK, missing_ok=True) is None
        return
    assert code == 2 and "placement_requires_main" in output.err and reason in output.err, output.err
    assert not world.hands.hello_calls and store.read(TASK, missing_ok=True) is None


@pytest.mark.parametrize("explicit", [True, False])
def test_peer_dispatch_preserves_nested_staging_without_other_task_files(world, explicit):
    world.enable(weight="normal")
    root = world.tasks / f"{TASK}.inputs"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / ".hidden").write_bytes(b"\x00packet")
    (root / "empty").touch()
    (world.tasks / "other.inputs").mkdir()
    (world.tasks / "other.inputs" / "secret").write_bytes(b"other")
    prompt = f"Read $LU_TASKS_DIR/{root.name}/empty and {root.name}/nested/.hidden"
    args = ("--server", PEER) if explicit else ()
    code, output = world.dispatch("--prompt", prompt, *args)
    assert code == 0, output.err
    assert store.read(TASK)["server"] == PEER
    record = world.supervise()
    assert record["status"] == "done", record.get("error")
    state = world.hands.worker_tasks
    assert "--sources-mcp" not in world.hands.boundary_argv and "sources_mcp_call_count" not in record
    assert state != world.tasks and state.name == ".task"
    spec = worker._spec(json.loads((state / "task.json").read_bytes()), {})
    body = worker.runtime_context.prompt(spec, placed_tasks=state).decode()
    context = json.loads(body.split("<dispatch-context>")[1].split("</dispatch-context>")[0])
    assert Path(context["tasks_dir"]) == state and "task_record" not in context
    assert prompt in body and str(world.tasks) not in body
    # Only a writer is told where its files go. A reader's brief names no place it cannot write to.
    place = f"$LU_TASKS_DIR/{TASK}.artifacts/"
    written = worker.runtime_context.prompt(replace(spec, mode="workspace-write"), placed_tasks=state).decode()
    assert place in written and place not in body
    assert worker.runtime_context.task_reads(TASK, root=state) == [state / root.name]
    assert not (state / "other.inputs").exists()
    assert (state / root.name / "empty").read_bytes() == b""
    nested = state / root.name / "nested"
    assert (nested / ".hidden").read_bytes() == b"\x00packet"
    assert [(p.stat().st_mode & 0o777) for p in (nested.parent, nested, nested / ".hidden")] == [0o700, 0o700, 0o400]


def test_changed_staging_cannot_replace_admitted_files_before_upload(world):
    world.enable(weight="normal")
    root = world.tasks / f"{TASK}.inputs"
    root.mkdir()
    (root / "file").write_bytes(b"ok")
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    (root / "file").write_bytes(b"no")
    record = world.supervise()
    assert (record["status"], record["error"]) == ("failed", "placement_request_invalid")
    assert not world.hands.provider_execs


def test_empty_input_directory_does_not_strand_eligible_work(world):
    """Creating the staging directory without staging files must not disable placement."""
    world.enable(weight="normal")
    (world.tasks / f"{TASK}.inputs").mkdir()
    code, output = world.dispatch("--dry-run")
    assert code == 0 and json.loads(output.out)["server"] == PEER, output.err


def test_input_scan_failure_cannot_mean_empty(world, monkeypatch):
    """A directory may open successfully but fail when its contents are enumerated."""
    inputs = world.tasks / f"{TASK}.inputs"
    inputs.mkdir()
    scan = os.scandir

    def fail_inputs(path):
        if isinstance(path, int) and os.path.samefile(path, inputs):
            raise PermissionError
        return scan(path)

    monkeypatch.setattr(os, "scandir", fail_inputs)
    assert "cannot verify" in placement.main_only_reason(store.record_path(TASK), takeover=False)


@pytest.mark.parametrize("source", ["binding", "state-root", "override"])
def test_peer_dry_run_resolves_settings_from_the_selected_source(world, source):
    """Defect class: explicit peer dry runs ignore the bound default or ignore an explicit override."""
    world.enable(use_default=True)
    if source == "binding":
        world.bind_state()
    if source == "override":
        world.default_config.write_text("{}")
        world.enable()

    code, output = world.dispatch("--server", PEER, "--dry-run")

    assert code == 0, output.err
    assert json.loads(output.out)["placement"]["server"] == PEER
    assert world.hands.hello_calls == 1 and not world.hands.audit
    assert store.read(TASK, missing_ok=True) is None


@pytest.mark.parametrize("server", [PEER, "main"])
def test_a_supervisor_starts_no_worker_for_a_start_cancelled_while_queued(world, monkeypatch, server):
    """Defect class (#2996): every queue process dies after a cancel, and the supervisor runs the cancelled job."""
    world.enable()
    assert world.dispatch("--server", server)[0] == 0
    ticket = {"file": "a.json", "task_id": TASK, "run_nonce": store.read(TASK)["run_nonce"], "queued_at": "", "cancelling": True,
              "review": False}
    queue.directory().mkdir(exist_ok=True)
    (queue.directory() / "a.json").write_text(json.dumps(ticket))
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *a, **k: pytest.fail("prepared a cancelled run"))
    assert world.supervise()["status"] == "cancelled"


def test_a_cancel_during_the_supervisors_look_at_the_queue_is_kept(world, monkeypatch):
    """Defect class (#2996): the look's own answer overwrites the flag the signal handler just set, and the worker runs."""
    assert world.dispatch()[0] == 0
    monkeypatch.setattr(worker.queue, "cancelled", lambda *_a: os.kill(os.getpid(), signal.SIGTERM) or False)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *a, **k: pytest.fail("prepared a cancelled run"))
    assert world.supervise()["status"] == "cancelled"


def test_a_dispatch_settles_the_queue_before_it_frees_the_id(world):
    """Defect class (#2996): dispatch moves an ended run's record aside first, and its ticket then waits for ever."""
    ended = {"schema_version": 2, "task_id": TASK, "requested_task_id": TASK, "run_nonce": "a" * 32, "pid": None,
             "agent": "codex", "status": "failed", "never_started_reason": "setup", "started_at": store.now(),
             "finished_at": store.now()}
    store._write(store.record_path(TASK), ended, exclusive=True)
    queue.directory().mkdir()
    ticket = queue.directory() / "a.json"
    ticket.write_text(json.dumps({"file": ticket.name, "task_id": TASK, "run_nonce": ended["run_nonce"], "queued_at": "",
                                  "cancelling": False, "review": False}))
    code, output = world.dispatch()
    assert code == 0, output.err
    assert not ticket.exists() and store.read(TASK)["run_nonce"] != ended["run_nonce"]
    assert store.read_for_wait(TASK, ended["run_nonce"])["status"] == "failed"


@pytest.mark.parametrize("server", [PEER, "main"])
def test_dispatched_task_record_names_its_server(world, server):
    """Defect class: a task record leaves ``server`` null, so no view can say which server the task runs on."""
    world.enable()
    code, output = world.dispatch("--server", server)
    assert code == 0, output.err
    assert store.read(TASK)["server"] == server


def test_placed_product_projection_cannot_report_false_protected_drift(world, monkeypatch, tmp_path):
    from lu_machinery.dispatcher import change_capture

    world.enable()
    original = os.environ["LU_PRODUCT_ROOT"]
    (tmp_path / "store").touch()

    def resources():
        return {"product.data": tmp_path / ("store" if os.environ["LU_PRODUCT_ROOT"] == original else "other")}

    monkeypatch.setattr(change_capture, "resources", resources)
    seal = hands_serve.Host.seal

    def stop_post(host, h, n):
        # ExecStopPost is a new process with the original service environment.
        with monkeypatch.context() as unit:
            unit.setenv("LU_PRODUCT_ROOT", str(original))
            return seal(host, h, n)

    monkeypatch.setattr(hands_serve.Host, "seal", stop_post)
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    audit = world.supervise()["change_audit"]
    a, b = audit["fingerprints"]["product.data"]
    assert a == b and a != "absent"
    assert not audit["actual"]["protected"]


def test_placed_settlement_event_names_the_placement_server(world):
    """Defect class: a placed run's settlement, written on main, names main's emitter or unknown, not its server."""
    world.enable()
    world.hands.fail_prepare = True
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    assert world.supervise()["server"] == PEER
    events = [event for scope in ("public", "private") for event in reader.settlements(world.tasks.parent, scope)
              if event["task_id"] == TASK]
    assert [event["host_id"] for event in events] == [PEER]


def test_peer_refusal_names_missing_default_settings_file(world):
    """Defect class: explicit peer refusal hides the missing default settings path."""
    code, output = world.dispatch("--server", PEER, "--dry-run")

    assert code == 2 and "placement_disabled" in output.err
    assert str(world.default_config) in output.err
    assert not world.hands.hello_calls and store.read(TASK, missing_ok=True) is None


@pytest.mark.parametrize("missing_override", [False, True])
def test_peer_refuses_invalid_settings_without_fallback(world, monkeypatch, missing_override):
    """Defect class: dispatch treats an unsafe default or a missing explicit override as optional."""
    if missing_override:
        world.enable(use_default=True)
        monkeypatch.setenv(placement.SETTINGS_ENV, str(world.default_config.with_suffix(".missing")))
    else:
        world.default_config.symlink_to(world.enable())
        monkeypatch.delenv(placement.SETTINGS_ENV)

    code, output = world.dispatch("--server", PEER, "--dry-run")

    assert code == 2 and "placement_settings_invalid" in output.err
    assert not world.hands.hello_calls and store.read(TASK, missing_ok=True) is None


def test_unreachable_placed_run_never_falls_back_to_main(world, monkeypatch):
    from lu_machinery.fleet import account_watch

    world.enable()
    world.hands.fail_prepare = True
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    monkeypatch.setattr(worker, "_build_invocation", lambda *_: pytest.fail("a local provider was built"))
    record = world.supervise()
    assert (record["status"], record["error"], record["placement"]["server"]) == ("failed", "placement_unreachable", PEER)
    assert record["provider_pgid"] is None and world.hands.provider_execs == 0 and not world.messages
    assert world.index.quarantine_reason(PEER) == "placement_unreachable"
    assert world.index.count(PEER) == 1
    assert account_watch._launch_result({"task_id": TASK, "run_nonce": record["run_nonce"]}, None, []) == "refused"


@pytest.mark.parametrize("stage, expected", [("prepare", "refused"), ("start", "refused"), ("lost", "pending")])
def test_watch_distinguishes_peer_refusal_from_a_lost_start_reply(world, monkeypatch, stage, expected):
    """Only proven pre-launch failures may release a writer, even after a quiet stop."""
    from lu_machinery.fleet import account_watch

    world.enable()
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err

    def refuse(*_args):
        raise placement.HandsRefused("busy")

    if stage == "lost":
        world.hands.lose_start_reply = True
    else:
        monkeypatch.setattr(world.hands, stage, refuse)
    record = world.supervise()
    assert record["status"] == "failed" and record.get("provider_started_at") is None
    attempt = {"task_id": TASK, "run_nonce": record["run_nonce"]}
    assert account_watch._launch_result(attempt, None, []) == expected
    sidecar = placement.PlacementRun.record_path(placement.state_directory(world.tasks), TASK, record["run_nonce"])
    data = json.loads(sidecar.read_text())
    sidecar.write_text(json.dumps({**data, "nonce": "0" * 32, "launches": {}}))
    assert account_watch._launch_result(attempt, None, []) == "pending"


@pytest.mark.parametrize("verification_brief", [False, True])
def test_placed_generic_task_gets_sources_without_mandatory_call(world, protocol_server, verification_brief):
    """Unlabelled peer work lost the relay, but provisioning it must not make an unused tool fail a job."""
    world.enable(weight="normal")
    world.hands.capabilities["sources_available"] = True
    world.hands.expect_sources = True
    world.hands.source_evidence = {"completed": 0, "initialized": 1}
    world.hands.clone_declares_sources = not verification_brief
    prompt = "Check the public checkout."
    if verification_brief:
        # A skill request also needs the host product when the target itself declares no Sources server.
        prompt = "Load verify-ukrainian for the review."
    code, output = world.dispatch("--research-task-family", "curriculum", "--prompt", prompt, "--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert record["status"] == "done", record["error"]
    assert record["sources_mcp_call_count"] == 0
    assert [request["method"] for _, request in protocol_server.calls] == [
        "initialize", "notifications/initialized", "tools/list", "tools/call"]


@pytest.mark.parametrize("flag,value", [
    ("--language-lane", "ukrainian"), ("--review-profile", "ukrainian"),
    ("--research-track", "l2-uk-a1"), ("--research-task-family", "ukrainian-review"),
])
def test_ukrainian_peer_preserves_sources_requirement_and_verified_count(world, protocol_server, flag, value):
    """Dropping the marker in transit disables the relay. Provider stdout alone cannot prove a call."""
    world.enable(weight="normal")
    world.hands.capabilities["sources_available"] = True
    world.hands.expect_sources = True
    code, output = world.dispatch(flag, value, "--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert record["status"] == "done", record["error"]
    assert record["server"] == PEER
    options = json.loads((world.hands.worker_tasks / "task.json").read_bytes())["options"]
    assert options[flag[2:].replace("-", "_")] == value
    argv = world.hands.boundary_argv
    assert argv[argv.index("--sources-mcp") + 1] == "codex"
    assert record["sources_mcp_call_count"] == record["write_boundary"]["sources"]["completed"] == 3
    assert protocol_server.health == 1
    assert [(path, req["method"]) for path, req in protocol_server.calls] == [
        ("/mcp", "initialize"), ("/mcp", "notifications/initialized"), ("/mcp", "tools/list"), ("/mcp", "tools/call")]
    assert protocol_server.calls[0][1]["params"]["protocolVersion"] == "2025-06-18"


@pytest.mark.parametrize("faults,reason", [
    ([403], "initialize_http_403"), (["reset"], "initialize_transport"),
    (["invalid"], "initialize_protocol"), (["version"], "initialize_protocol"),
    ([None, "reset"], "initialized_transport"), ([None, None, "eof"], "list_transport"),
    (["id"], "initialize_protocol"), (["rpc"], "initialize_rpc"),
    ([None, 403], "initialized_http_403"), ([None, None, "writers"], "list_protocol"),
    ([None, None, "no-search"], "list_protocol"),
    (["stall"], "initialize_timeout"),
    ([None, None, None, "stall"], "read_timeout"), ([None, None, None, "tool-error"], "read_failed"),
])
def test_healthy_get_does_not_authorize_unusable_sources(world, protocol_server, faults, reason, monkeypatch):
    """A real exec refusal must survive the seal and leave no fallback, review or delivery."""
    world.enable(weight="normal")
    world.hands.capabilities["sources_available"] = True
    world.hands.expect_sources = True
    world.hands.exec_refusal = "placement_sources_" + reason
    protocol_server.faults = list(faults)
    if "stall" in faults:
        monkeypatch.setattr(verify_run, "TOOL_TIMEOUT_S", 0.5)
    start = time.monotonic()
    code, output = world.dispatch("--language-lane", "ukrainian", "--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert time.monotonic() - start < 60
    assert protocol_server.health == 1 and len(protocol_server.calls) == len(faults)
    assert record["status"] == "failed" and world.hands.exec_refusal in record["error"]
    assert "PRIVATE-DIAGNOSTIC" not in json.dumps(record)
    assert not hasattr(world.hands, "boundary_argv") and not world.messages and not record.get("result_sha256")
    assert not Path(record["result_file"]).exists()


def test_listener_lost_after_dispatch_yields_only_a_typed_refusal(world, monkeypatch):
    """A stale hello cannot admit a queued launch whose socket is no longer listening."""
    world.enable()
    world.hands.capabilities["sources_available"] = True
    world.hands.expect_sources = True
    world.hands.exec_refusal = "placement_sources_unavailable"
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        monkeypatch.setattr(verify_run, "DEFAULT_SOURCES", f"http://127.0.0.1:{unavailable.getsockname()[1]}")
        start = time.monotonic()
        code, output = world.dispatch("--language-lane", "ukrainian", "--server", PEER)
        assert code == 0, output.err
        record = world.supervise()
    assert time.monotonic() - start < 60
    assert record["status"] == "failed" and world.hands.exec_refusal in record["error"]
    assert not hasattr(world.hands, "boundary_argv") and not world.messages and not Path(record["result_file"]).exists()


@pytest.mark.parametrize("evidence,reason", [
    ({"completed": 2}, "protocol_unproven"),
    ({"initialized": True, "completed": 1}, "protocol_unproven"),
    ({"initialized": 1, "completed": 1, "failure": "read_transport"}, "protocol_unproven"),
    ({"initialized": 1, "completed": 0}, "read_unproven"),
])
def test_placed_result_needs_a_client_handshake_and_read_after_preflight(world, protocol_server, evidence, reason):
    """Even plausible output and a deferred delivery cannot replace the actual client's evidence."""
    world.enable()
    world.hands.capabilities["sources_available"] = True
    world.hands.expect_sources = True
    world.hands.source_evidence = evidence
    code, output = world.dispatch("--research-track", "l2-uk-a1", "--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert (record["status"], record["error"]) == ("failed", "placement_sources_" + reason)
    assert len(protocol_server.calls) == 4 and not world.messages and not Path(record["result_file"]).exists()


def test_placed_writer_cannot_publish_after_denied_initialization(world, local_origin, protocol_server, sources_product):
    """The unbounded writer must also fail before provider work, with no result or commit bundle."""
    world.enable(("codex:workspace-write",))
    world.hands.capabilities["sources_available"] = True
    world.hands.expect_sources = True
    world.hands.exec_refusal = "placement_sources_initialize_http_403"
    protocol_server.faults = [403]
    original = subprocess.Popen

    def no_provider(argv, *args, **kwargs):
        assert argv[0] != sys.executable
        return original(argv, *args, **kwargs)

    world.hands.write = no_provider
    start = time.monotonic()
    code, output = world.dispatch("--mode", "workspace-write", "--research-task-family", "ukrainian-authoring",
                                  "--base", "origin/main", "--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert time.monotonic() - start < 60
    assert record["status"] == "failed" and world.hands.exec_refusal in record["error"]
    assert len(protocol_server.calls) == 1 and not world.messages and not Path(record["result_file"]).exists()


@pytest.mark.parametrize("completed", [2, 0])
@pytest.mark.parametrize("family", ["ukrainian-authoring", "curriculum"])
def test_placed_writer_settles_with_the_client_count_used_for_admission(
    world, local_origin, protocol_server, sources_product, tmp_path, monkeypatch, completed, family,
):
    """A placed writer lost its verified count at settlement. A successful probe alone counts for zero."""
    world.enable(("codex:workspace-write",))
    world.hands.clone_declares_sources = True
    world.hands.capabilities["sources_available"] = True
    world.hands.expect_sources = True
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", scratch)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    monkeypatch.setattr(git, "_require_public_push", lambda *_: None)  # disposable local origin
    original = subprocess.Popen

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return original(argv, **kwargs)
        cwd = kwargs["cwd"]
        (cwd / "placed.txt").write_text("placed change")
        run_git(cwd, "add", "placed.txt")
        run_git(cwd, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid", "commit", "-q", "-m",
                f"Placed change\n\nX-Agent: codex/{TASK}")
        Path(argv[1]).write_text('Placed write complete.\nchanges: {"files":["placed.txt"],"outside":[]}')
        for i in range(completed):
            item = {"type": "mcp_tool_call", "id": str(i), "server": "sources", "tool": "verify_word", "status": "completed"}
            kwargs["stdout"].write((json.dumps({"type": "item.completed", "item": item}) + "\n").encode())
        kwargs["stdout"].write(b'{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}\n')
        return SimpleNamespace(returncode=0)

    world.hands.write = provider
    code, output = world.dispatch("--mode", "workspace-write", "--research-task-family", family,
                                  "--base", "origin/main", "--server", PEER, "--owned-path", "placed.txt")
    assert code == 0, output.err
    record = world.supervise()
    assert [request["method"] for _, request in protocol_server.calls] == [
        "initialize", "notifications/initialized", "tools/list", "tools/call"]
    if completed or family == "curriculum":
        assert record["status"] == "done", record["error"]
    else:
        assert (record["status"], record["error"]) == ("failed", "placement_sources_read_unproven")
        assert not Path(record["result_file"]).exists()
    assert record["sources_mcp_call_count"] == completed


def test_placed_client_startup_failure_overrides_apparent_tool_success(world, protocol_server):
    """Success on another connection cannot clear the provider's recorded startup failure."""
    world.enable()
    world.hands.capabilities["sources_available"] = True
    world.hands.expect_sources = True
    world.hands.client_error = b'WARN codex_mcp_startup: MCP server unavailable server_name="sources"\n'
    code, output = world.dispatch("--review-profile", "ukrainian", "--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert (record["status"], record["error"]) == ("failed", "placement_sources_client_failed")
    assert not world.messages and not Path(record["result_file"]).exists()


@pytest.mark.parametrize("agent", ["codex", "claude", "agy"])
def test_placed_probe_never_covers_a_different_writer_transport(
    protocol_server, sources_product, tmp_path, monkeypatch, agent,
):
    """Checking a fixed URL must not authorize a different server, command or injected headers."""
    home = tmp_path / "home"
    monkeypatch.setattr(worker, "_provider_env", lambda _: {"HOME": str(home)})
    spec = TaskSpec(TASK, agent, MODEL, "high", "workspace-write", tmp_path, tmp_path / "prompt", tmp_path / "final")
    config = home / ".gemini/config/mcp_config.json" if agent == "agy" else sources_product / ".mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    url = verify_run.DEFAULT_SOURCES + "/mcp"
    key = "serverUrl" if agent == "agy" else "url"
    for bad in ({key: "https://example.invalid"}, {"command": "ignored"}, {key: url, "headers": {"X": "fixture"}}):
        config.write_text(json.dumps({"mcpServers": {"sources": bad}}))
        with pytest.raises(placement.PlacementError, match="placement_sources_binding_invalid"):
            worker._require_placed_sources(spec)
    assert not protocol_server.calls
    config.write_text(json.dumps({"mcpServers": {"sources": {key: url}}}))
    worker._require_placed_sources(spec)
    assert len(protocol_server.calls) == 4


@pytest.fixture
def sources_product(tmp_path, configured_roots, monkeypatch):  # noqa: F811
    from lu_machinery.ops.verify_run import DEFAULT_SOURCES

    product = tmp_path / "sources-product"
    shutil.copytree(configured_roots.product, product)
    (product / ".mcp.json").write_text(json.dumps({"mcpServers": {"sources": {"url": DEFAULT_SOURCES + "/mcp"}}}))
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(product))
    return product


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_placed_author_cannot_silently_drop_sources_or_enable_writers(world, sources_product, monkeypatch, agent):
    """A healthy tunnel cannot stand in for the write provider's trusted MCP configuration or reader policy."""
    from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
    from lu_machinery.ops.verify_run import DEFAULT_SOURCES

    monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, "fixture")
    prompt = world.tasks / "prompt"
    prompt.write_text("Author a lesson.")
    spec = TaskSpec(TASK, agent, MODEL if agent == "codex" else "claude-opus-5-5", "high", "workspace-write",
                    world.repo, prompt, world.tasks / "final", options={"research_track": "l2-uk-a1"})
    (world.repo / ".mcp.json").write_text('{"mcpServers":{"sources":{"command":"untrusted"}}}')
    provider = worker.providers.load(agent)
    argv = provider.build(spec, {}).argv
    assert "untrusted" not in " ".join(argv)
    readers, writers = sources_tool_sets()
    if agent == "codex":
        assert f'mcp_servers.sources.url="{DEFAULT_SOURCES}/mcp"' in argv
        flag = next(arg for arg in argv if arg.startswith("mcp_servers.sources.enabled_tools="))
        assert json.loads(flag.split("=", 1)[1]) == list(readers)
    else:
        config = json.loads(argv[argv.index("--mcp-config") + 1])
        assert config["mcpServers"]["sources"] == {"url": DEFAULT_SOURCES + "/mcp"}
        assert "--strict-mcp-config" in argv
        denied = argv[argv.index("--disallowedTools") + 1].split(",")
        assert writers and all(f"mcp__sources__{name}" in denied for name in writers)
    (sources_product / ".mcp.json").write_text("{}")
    with pytest.raises(ValueError, match="sources_mcp_unavailable"):
        provider.build(spec, {})


@pytest.mark.parametrize("capabilities", [{}, {"sources_available": False}])
@pytest.mark.parametrize("args", [
    ("--language-lane", "ukrainian"), ("--review-profile", "ukrainian"),
    ("--research-track", "l2-uk-a1"), ("--mode", "workspace-write", "--research-task-family", "ukrainian-authoring"),
    ("--prompt", "Load verify-ukrainian for this review."), ("--research-task-family", "curriculum"),
])
def test_sources_automatic_fallback_and_explicit_refusal_on_old_or_offline_peer(
    world, local_origin, sources_product, capabilities, args,
):
    """An absent tunnel must neither start a peer nor misdiagnose a supported class."""
    if "curriculum" in args:
        world.metadata["sources_server"] = ".mcp/servers/sources/server.py"
    world.enable(("codex:read-only", "codex:workspace-write"), weight="normal")
    world.hands.capabilities = capabilities
    args = (*args, "--base", "origin/main")
    code, output = world.dispatch(*args, "--dry-run")
    assert code == 0, output.err
    plan = json.loads(output.out)
    assert plan["server"] == placement.MAIN and plan["placement"]["refused"] == {PEER: "sources_unavailable"}
    code, output = world.dispatch(*args, "--server", PEER, "--dry-run")
    assert code == 2 and "placement_sources_unavailable" in output.err
    code, output = world.dispatch(*args, "--server", PEER)
    assert code == 2 and "placement_sources_unavailable" in output.err
    assert world.hands.audit == [("list", "*", None)] and store.read(TASK, missing_ok=True) is None
    world.hands.capabilities = {"sources_available": True}
    code, output = world.dispatch(*args, "--dry-run")
    assert code == 0 and json.loads(output.out)["server"] == PEER, output.err


@pytest.mark.parametrize("advertised", [{"protocol_version": 2}, {"wheel_sha256": "b" * 64},
                                        {"sources_available": 1}, {"sources_available": "true"}, {"sources_available": None}])
def test_incompatible_peer_never_starts_or_falls_back_to_main(world, monkeypatch, advertised):
    world.enable()
    hello = world.hands.hello() | advertised
    monkeypatch.setattr(world.hands, "hello", lambda: hello)
    monkeypatch.setattr(worker, "_build_invocation", lambda *_: pytest.fail("a local provider was built"))
    code, output = world.dispatch("--server", PEER)
    assert code == 2 and "hello_mismatch" in output.err
    assert not world.hands.audit and not world.messages
    assert store.read(TASK, missing_ok=True) is None


@pytest.mark.parametrize(("answer", "reason"), [
    ("review_test_environment_unavailable: primary .venv required",) * 2,
    (placement.HandsReplyLost("can_run"), "can_run_unknown"),
    (placement.HandsUnreachable("can_run"), "can_run_unknown"),
    (placement.HandsRefused("verb_unknown"), "verb_unknown"),
])
def test_a_review_the_peer_would_refuse_runs_on_main(world, monkeypatch, answer, reason):
    """Defect class: placement picks a peer that refuses the review at import, so the review never runs (#3162)."""
    world.enable(weight="normal")
    head = run_git(world.repo, "rev-parse", "HEAD").strip()
    code, output = world.dispatch("--dry-run")
    assert code == 0 and json.loads(output.out)["server"] == PEER, output.err
    assert world.hands.asked == [(ORIGIN, head, "read-only")]
    world.hands.cannot_run = answer
    code, output = world.dispatch("--dry-run")
    assert code == 0, output.err
    plan = json.loads(output.out)
    assert plan["server"] == plan["placement"]["server"] == placement.MAIN
    assert plan["placement"]["reason"] == "main fallback" and plan["placement"]["refused"] == {PEER: reason}
    assert PEER not in plan["placement"]["scores"] and plan["argv"] == ["local-provider"]
    code, output = world.dispatch("--server", PEER)
    assert code == 2 and f"placement_server_ineligible: {PEER}: {reason}" in output.err
    assert store.read(TASK, missing_ok=True) is None and world.index.count(PEER) == 0
    code, output = world.dispatch()
    assert code == 0, output.err
    record = store.read(TASK)
    assert record["server"] == placement.MAIN and record["placement"]["refused"] == {PEER: reason}
    assert "placement_prepare" not in record and world.index.count(PEER) == 0


def test_a_fallback_to_main_still_needs_room_on_main(world, monkeypatch):
    """Defect class: a run planned for a peer skips main's load check and then overloads main (#3162)."""
    world.enable(weight="normal")
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: dispatch_admission.HostProbe(
        mem_available_bytes=1, load1=1000, cpu_count=1, proc_available=True))
    assert world.dispatch("--dry-run")[0] == 0
    world.hands.cannot_run = "placed_site_deps_invalid"
    code, output = world.dispatch("--dry-run")
    assert code == 3 and "MemAvailable" in output.err, output.err


def make_private(world, monkeypatch):
    """The dispatched repository as the registry describes a private one."""
    slug = world.metadata["github"]
    world.metadata.update(role="private-code", visibility="private")
    monkeypatch.setattr(worker.agy_sandbox, "public_repository", lambda _: False)
    monkeypatch.setattr(worker.agy_sandbox, "private_repository", lambda name: name == slug)


@pytest.mark.parametrize("server", [(), ("--server", PEER)])
def test_a_private_repository_runs_on_a_peer_like_a_public_one(world, monkeypatch, server):
    """Defect class: a private repository is refused placement, so its work can only run on main (#3162)."""
    world.enable(weight="normal")
    make_private(world, monkeypatch)
    code, output = world.dispatch(*server)
    assert code == 0, output.err
    record = world.supervise()
    assert (record["placement"]["server"], record["status"]) == (PEER, "done"), record.get("error")
    assert world.hands.provider_execs == 1


@pytest.mark.parametrize("server", [(), ("--server", PEER)])
def test_a_private_repository_write_places_on_a_peer(world, local_origin, monkeypatch, server):
    """Defect class: only the read-only half of private work may leave main (#3162)."""
    world.enable(("codex:workspace-write",), weight="normal")
    make_private(world, monkeypatch)
    code, output = world.dispatch("--mode", "workspace-write", "--base", "origin/main", *server, "--dry-run")
    assert code == 0 and json.loads(output.out)["server"] == PEER, output.err


HOOK = b"#!/bin/sh\nexit 0\n"
GATE = {"pre-push": store.digest(HOOK)}


def declare_push_gate(world, gates):
    config = world.enable(("codex:read-only", "codex:workspace-write"), weight="normal")
    config.write_text(json.dumps({**json.loads(config.read_text()), "push_gates": gates}))


def install_hook(directory, body=HOOK, mode=0o755):
    directory.mkdir(exist_ok=True)
    (directory / "pre-push").write_bytes(body)
    (directory / "pre-push").chmod(mode)


@pytest.mark.parametrize(("state", "reason"), [
    ("installed", None), ("missing", "push_gate_missing: pre-push"), ("changed", "push_gate_differs: pre-push"),
    ("not-executable", "push_gate_not_executable: pre-push"), ("directory", "push_gate_unreadable: pre-push"),
    ("redirected", "push_gate_missing: pre-push"), ("undeclared", "push_gate_undeclared"),
])
def test_a_write_starts_on_main_only_with_its_declared_push_gate(world, local_origin, state, reason):
    """Defect class: a write worker starts where its pushes would skip the repository's secret scan (#2883)."""
    declare_push_gate(world, {} if state == "undeclared" else {"machinery": GATE})
    hooks = world.repo / ".git/hooks"
    if state == "directory":
        (hooks / "pre-push").mkdir(parents=True)
    elif state != "missing":
        install_hook(hooks, b"#!/bin/sh\n" if state == "changed" else HOOK, 0o644 if state == "not-executable" else 0o755)
    if state == "redirected":
        run_git(world.repo, "config", "core.hooksPath", str(world.repo / "elsewhere"))
    write = ("--mode", "workspace-write", "--base", "origin/main", "--server", "main")
    code, output = world.dispatch(*write, "--dry-run")
    assert (code, reason or "") == (2 if reason else 0, reason or "") and (reason or "") in output.err, output.err
    if reason:
        assert world.dispatch(*write)[0] == 2
        [record] = [json.loads(path.read_text()) for path in store.record_path(TASK).parent.glob("*.json")]
        assert (record["requested_task_id"], record["refusal_reason"], record["never_started_reason"]) == (
            TASK, "push_gate", "boundary_refusal")
    assert world.dispatch("--server", "main", "--dry-run", task="reader")[0] == 0  # a read-only task never pushes


def test_a_write_skips_a_peer_without_the_push_gate(world, local_origin):
    """Defect class: a write is placed on a server whose clone lacks the gate, or an explicit choice of that server
    silently runs elsewhere (#2883)."""
    declare_push_gate(world, {"machinery": GATE})
    write = ("--mode", "workspace-write", "--base", "origin/main", "--dry-run")
    code, output = world.dispatch(*write)  # main has no gate either, and is not asked
    plan = json.loads(output.out)
    assert code == 0 and plan["server"] == PEER and world.hands.push_gate == GATE, output.err
    assert world.hands.branch == f"codex/{TASK}"
    world.hands.cannot_run = missing = "push_gate_missing: pre-push"
    code, output = world.dispatch(*write, "--server", PEER)
    assert code == 2 and f"placement_server_ineligible: {PEER}: {missing}" in output.err
    code, output = world.dispatch(*write)
    assert code == 2 and missing in output.err  # no server qualifies
    install_hook(world.repo / ".git/hooks")
    code, output = world.dispatch(*write)
    plan = json.loads(output.out)
    assert plan["server"] == placement.MAIN and plan["placement"]["refused"] == {PEER: missing}
    world.hands.cannot_run = None
    code, output = world.dispatch("--dry-run")  # a read-only task asks for no gate
    assert code == 0 and json.loads(output.out)["server"] == PEER and world.hands.push_gate is None, output.err


@pytest.mark.parametrize("server", ["main", PEER])
def test_a_write_is_judged_by_its_own_repositorys_gate(world, local_origin, server):
    """Defect class: a repository is held to the gate that the settings declare for another one (#2883)."""
    other = {"pre-push": "0" * 64}
    declare_push_gate(world, {"machinery": GATE, "other": other})
    install_hook(world.repo / ".git/hooks")
    write = ("--mode", "workspace-write", "--base", "origin/main", "--server", server, "--dry-run")
    assert world.dispatch(*write)[0] == 0
    world.metadata["key"] = "other"
    code, output = world.dispatch(*write)
    if server == PEER:
        assert code == 0 and world.hands.push_gate == other, output.err
    else:
        assert code == 2 and "push_gate_differs: pre-push" in output.err


@pytest.mark.parametrize(("hooks_path", "installed", "reason"), [
    (None, ".git/hooks", None), (".githooks", "commit", None), ("ABSOLUTE", ".githooks", None),
    (".githooks", ".githooks", "push_gate_missing: pre-push"), (".git/hooks", ".git/hooks", "push_gate_missing: pre-push"),
    ("./.git/hooks", ".git/hooks", "push_gate_missing: pre-push"), ("", ".git/hooks", "push_gate_missing: hooks path"),
    ("onbranch:topic", ".git/hooks", "push_gate_missing: pre-push"),
    ("gitdir:**/.git/worktrees/**", ".git/hooks", "push_gate_missing: pre-push"),
    ("gitdir:**/.git", ".git/hooks", None), ("worktree", ".git/hooks", "push_gate_missing: pre-push"),
    ("CONVERTED", "commit", "push_gate_differs: pre-push"),
])
def test_the_push_gate_check_agrees_with_what_git_runs(world, tmp_path, hooks_path, installed, reason):
    """Defect class: the check looks at a hook that a push from the new worktree does not run, or blocks a repository
    whose correct gate is not the usual one (#2883). A real push from a real worktree decides."""
    repo, tracked = world.repo, installed == "commit"
    body = f"#!/bin/sh\n# $Id$\ntouch {tmp_path}/ran\n".encode()
    gate = {"pre-push": store.digest(body)}
    directory = repo / (".githooks" if tracked else installed)
    install_hook(directory, body)
    if tracked:
        if hooks_path == "CONVERTED":  # the checkout's file is not the committed one
            (repo / ".gitattributes").write_text("pre-push ident\n")
            run_git(repo, "add", ".gitattributes")
        run_git(repo, "add", ".githooks")
        run_git(repo, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qnm", "Add hook")
        install_hook(directory, b"changed after the commit")
    if hooks_path and ":" in hooks_path:  # a condition that differs between the primary checkout and the worktree
        (tmp_path / "off").write_text("[core]\n\thooksPath = /dev/null\n")
        run_git(repo, "config", f"includeIf.{hooks_path}.path", str(tmp_path / "off"))
    elif hooks_path == "worktree":  # a value of the primary checkout alone, which Git copies to a new worktree
        run_git(repo, "config", "extensions.worktreeConfig", "true")
        run_git(repo, "config", "--worktree", "core.hooksPath", "/dev/null")
    elif hooks_path is not None:
        run_git(repo, "config", "core.hooksPath", {"ABSOLUTE": str(directory), "CONVERTED": ".githooks"}.get(hooks_path, hooks_path))
    start = run_git(repo, "rev-parse", "HEAD").strip()

    def traces():  # nothing of the check's own worktree may stay behind
        return run_git(repo, "worktree", "list"), run_git(repo, "for-each-ref"), list((repo / ".git").glob("worktrees/*"))

    before = traces()
    assert git.push_gate_refusal(repo, gate, start, "topic") == reason
    assert traces() == before

    worktree, remote = tmp_path / "worktree", tmp_path / "remote.git"
    run_git(tmp_path, "init", "-q", "--bare", str(remote))
    run_git(repo, "worktree", "add", "-q", "-b", "topic", str(worktree), start)
    subprocess.run([git.GIT_BINARY, "-C", str(worktree), "push", "-q", str(remote), "HEAD:refs/heads/x"], check=True)
    assert (tmp_path / "ran").exists() is (reason is None or "differs" in reason)
    assert (git.push_gate_refusal(worktree, gate) or "").partition(":")[0] == (reason or "").partition(":")[0]


@pytest.mark.parametrize("server", ["main", PEER])
@pytest.mark.parametrize("lost", [False, True])
def test_a_write_ends_before_its_provider_without_the_gate_in_its_own_checkout(
        world, local_origin, tmp_path, monkeypatch, server, lost):
    """Defect class: admission cannot know what only the real checkout shows, here a configuration for its exact Git
    directory, and the provider starts where a push runs no hook (#2883)."""
    declare_push_gate(world, {"machinery": GATE})
    install_hook(world.repo / ".git/hooks")
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)

    reached, real_popen, real_start = [], subprocess.Popen, worker.scratch.start

    def start(*args):  # the next step of a provider start, on main and on the peer
        reached.append(args)
        return real_start(*args)

    if lost:
        (tmp_path / "off").write_text("[core]\n\thooksPath = /dev/null\n")
        run_git(world.repo, "config", f"includeIf.gitdir:**/worktrees/{TASK if server == 'main' else 'checkout'}.path",
                str(tmp_path / "off"))
    code, output = world.dispatch("--mode", "workspace-write", "--base", "origin/main", "--server", server)
    assert code == 0, output.err  # admission sees the gate either way
    missing = "push_gate_missing: pre-push"
    monkeypatch.setattr(worker.scratch, "start", start)
    world.hands.exec_refusal = missing if lost else None

    def write(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        Path(argv[1]).write_text('Done.\nchanges: "none"')
        return SimpleNamespace(returncode=0)

    world.hands.write, world.hands.commits = write, False
    record = world.supervise()
    assert bool(reached) is not lost and (missing in str(record["error"])) is lost, record["error"]
    if lost and server == "main":
        assert (record["refusal_reason"], record["never_started_reason"]) == ("push_gate", "boundary_refusal")


@pytest.mark.parametrize("attribute", ["filter=host", "filter", "-filter"])
def test_the_push_gate_check_runs_no_filter_an_unreviewed_commit_names(world, tmp_path, attribute):
    """Defect class: choosing a server runs a host program that an unreviewed commit picks for its hook (#2883)."""
    repo = world.repo
    install_hook(repo / ".githooks")
    (repo / ".gitattributes").write_text(f"pre-push {attribute}\n")
    run_git(repo, "add", ".githooks", ".gitattributes")
    run_git(repo, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qnm", "Add hook")
    run_git(repo, "config", "core.hooksPath", ".githooks")
    for name in ("host", "true"):
        run_git(repo, "config", f"filter.{name}.smudge", f"touch {tmp_path}/ran; cat")
    refusal = git.push_gate_refusal(repo, GATE, run_git(repo, "rev-parse", "HEAD").strip(), "topic")
    assert refusal == (None if attribute == "-filter" else "push_gate_unreadable: pre-push")
    assert not (tmp_path / "ran").exists()


def test_a_repository_that_declares_no_hook_starts_without_one(world):
    """Defect class: a repository with a genuinely different gate is held to the usual one (#2883)."""
    assert git.push_gate_refusal(world.repo, {}, "HEAD") is None
    assert git.push_gate_refusal(world.repo / "gone", GATE, "HEAD") == "push_gate_unreadable: hooks path"


@pytest.mark.parametrize("gates", [None, [], {"machinery": None}, {"machinery": {"pre-push": "short"}},
                                   {"machinery": {"../pre-push": "0" * 64}}, {"machinery": {"post-commit": "0" * 64}}])
def test_a_malformed_push_gate_setting_refuses_instead_of_checking_nothing(world, gates):
    """Defect class: a typing error in the settings switches the push gate check off (#2883)."""
    declare_push_gate(world, gates)
    code, output = world.dispatch("--dry-run")
    assert code == 2 and "placement_settings_invalid" in output.err


@pytest.mark.parametrize(("repositories", "missing"), [([], "repository_missing"), (None, "repositories_unreported"),
                                                       (["https://example.invalid/other.git"], "repository_missing")])
def test_a_peer_without_a_checkout_of_the_repository_is_never_chosen(world, monkeypatch, repositories, missing):
    """Defect class: work placed on a peer with no checkout of its repository dies there (``origin_unknown``) (#3162)."""
    world.enable(weight="prefer")
    make_private(world, monkeypatch)
    world.hands.capabilities["repositories"] = repositories
    code, output = world.dispatch("--dry-run")
    assert code == 0, output.err
    plan = json.loads(output.out)
    assert plan["server"] == placement.MAIN and plan["placement"]["refused"] == {PEER: missing}
    code, output = world.dispatch("--server", PEER)
    assert code == 2 and f"placement_server_ineligible: {PEER}: {missing}" in output.err
    assert store.read(TASK, missing_ok=True) is None


@pytest.mark.parametrize(("remote", "config", "pushed"), [
    ("https://github.com/sample-org/private-repo.git", None, True),
    ("https://github.com/sample-org/public-repo.git", None, False),
    ("https://github.com/sample-org/unknown-repo.git", None, False),
    ("https://github.com/sample-org/private-repo.git", ("http.sslVerify", "false"), False),
])
def test_only_a_trusted_private_landing_skips_the_public_leak_scan(tmp_path, monkeypatch, remote, config, pushed):
    """Defect class: a private repository's placed commits are refused by the scan for public text, or a public,
    unknown or redirectable destination skips it (#3162)."""
    from lu_machinery.opsec import git_push, prepublish

    tree = tmp_path / "tree"
    tree.mkdir()
    run_git(tree, "init", "-b", "main")
    run_git(tree, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-m", "Start")
    run_git(tree, "update-ref", "refs/remotes/origin/main", "HEAD")
    if config:
        run_git(tree, "config", *config)
    product = tmp_path / "product"
    linter = product / "scripts/audit/lint_opsec_leaks.py"
    linter.parent.mkdir(parents=True)
    linter.write_text("raise SystemExit(1)")  # the leak scan finds something in this range
    monkeypatch.setattr(git, "product_root", lambda: product)
    monkeypatch.setattr(prepublish, "is_private", lambda dest: dest == "github.com/sample-org/private-repo")
    monkeypatch.setattr(git_push, "scan_push", lambda *_a, **_k: None)
    real_git = git._verification_git
    monkeypatch.setattr(git, "_verification_git", lambda path, *args, **kwargs: (
        "" if args[0] == "fetch" else real_git(path, *args, **kwargs)))
    commit = run_git(tree, "rev-parse", "HEAD")
    if pushed:
        git._require_public_push(tree, remote, "refs/heads/work", commit)
    else:
        with pytest.raises(git._Kept):
            git._require_public_push(tree, remote, "refs/heads/work", commit)


def test_an_unregistered_repository_never_starts_on_a_peer(world, monkeypatch):
    """Defect class: lifting the private refusal also places a repository the registry does not know (#3162)."""
    world.enable()
    monkeypatch.setattr(worker.agy_sandbox, "public_repository", lambda _: False)
    monkeypatch.setattr(worker.agy_sandbox, "private_repository", lambda _: False)
    code, output = world.dispatch("--server", PEER)
    assert code == 2 and "placement_repo_unregistered" in output.err
    assert not world.hands.count("prepare") and store.read(TASK, missing_ok=True) is None


def test_an_unverifiable_origin_keeps_automatic_work_on_main(world):
    """Defect class: a checkout whose origin cannot be verified fails a dispatch that main could run (#3162)."""
    world.enable(weight="prefer")
    run_git(world.repo, "config", "alias.x", "status")
    code, output = world.dispatch("--dry-run")
    assert code == 0 and json.loads(output.out)["server"] == placement.MAIN, output.err
    code, output = world.dispatch("--server", PEER)
    assert code == 2 and "URL rewrites cannot be verified" in output.err
    assert not world.hands.hello_calls and store.read(TASK, missing_ok=True) is None


@pytest.mark.parametrize("fault", [None, "corrupt", "refused_after_import"])
def test_unpublished_reader_head_reaches_a_separate_clone_before_admission(world, tmp_path, monkeypatch, fault):
    """Origin lacks this object. Only an intact transfer and a second successful probe can admit this reader."""
    from lu_machinery.dispatcher import hands_ssh

    world.enable(weight="normal")
    peer = tmp_path / "separate"
    run_git(tmp_path, "clone", "--no-local", str(world.repo), str(peer))
    run_git(peer, "remote", "set-url", "origin", ORIGIN)
    base = run_git(world.repo, "rev-parse", "HEAD")
    run_git(world.repo, "update-ref", "refs/remotes/origin/main", base)
    (world.repo / "readme").write_text("only on main")
    run_git(world.repo, "add", "readme")
    run_git(world.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "Unpublished")
    head = run_git(world.repo, "rev-parse", "HEAD")
    run_git(world.repo, "reset", "--soft", base)  # No ref names the requested commit.
    (tmp_path / "peer-state").mkdir(mode=0o700)
    host = hands_serve.Host(hands_serve.ServeSettings(PEER, tmp_path / "peer-state", WHEEL, repositories={ORIGIN: peer}),
                            tmp_path / "unused.json")
    probes = []

    def probe(origin, target, mode, *_args):
        probes.append(target)
        assert origin == ORIGIN and mode == "read-only"
        if not hands_serve._has_commit(peer, target, 10):
            return {"reason": "commit_missing"}
        return {"reason": "review_test_environment_unavailable" if fault == "refused_after_import" else None}

    run = hands_ssh._run

    def ssh(argv, stdin, _timeout, _limit):
        if argv[0] == git.EXECUTION_SAFE_GIT:
            return run(argv, stdin, _timeout, _limit)
        if fault == "corrupt" and stdin:
            stdin = stdin[:-1] + bytes([stdin[-1] ^ 1])
        out = io.BytesIO()
        return hands_serve.serve(host, argv[-1], io.BytesIO(stdin), out), out.getvalue(), True

    client = hands_ssh.SshHands(PEER, address="127.0.0.1", host_key_alias="fixture", identity_file="/k",
                                known_hosts_file="/h", bind_address="127.0.0.1", private_network_subnet_cidr="127.0.0.0/8")
    monkeypatch.setattr(host, "can_run", probe)
    monkeypatch.setattr(hands_ssh, "_run", ssh)
    monkeypatch.setattr(world.hands, "can_run", client.can_run)
    monkeypatch.setattr(world.hands, "import_head", client.import_head, raising=False)
    code, output = world.dispatch("--pinned-head", head)
    assert code == 0, output.err
    record = store.read(TASK)
    if fault:
        reason = "commit_import_failed" if fault == "corrupt" else "review_test_environment_unavailable"
        assert record["server"] == "main" and record["placement"]["refused"][PEER] == reason
        assert run_git(Path(record["worktree_path"]), "rev-parse", "HEAD") == head
        return
    assert record["server"] == PEER and probes == [head, head]
    assert not (world.repo / ".worktrees").exists()
    nonce = record["run_nonce"]
    h = placement.run_hash(TASK, nonce)
    prepare = world.hands.prepare

    def real_checkout(*args):
        prepare(*args)  # initialize the in-process launch transport
        return client.prepare(*args)

    monkeypatch.setattr(world.hands, "prepare", real_checkout)
    settled = world.supervise()
    assert settled["status"] == "done" and settled["head_sha"] == head, settled.get("error")
    assert run_git(peer, "rev-parse", "HEAD") == base
    assert (host.run_dir(h) / "checkout" / "readme").read_text() == "only on main"


@pytest.mark.parametrize("when", ["before_prepare", "after_prepare"])
def test_a_stale_placement_head_never_proves_a_reader_ran_at_the_pin(world, monkeypatch, when):
    """Refuse a changed launch request or a stale durable prepare receipt before crediting a review."""
    world.enable()
    head = run_git(world.repo, "rev-parse", "HEAD")
    code, output = world.dispatch("--server", PEER, "--pinned-head", head, "--branch", "topic")
    assert code == 0, output.err
    if when == "before_prepare":
        record = store.read(TASK)
        record["placement_prepare"]["head"] = "b" * 40
        store.replace(record, store.record_path(TASK))
    else:
        project = worker._project_placement

        def stale(record, outcome):
            outcome["prepared"]["head"] = "b" * 40
            project(record, outcome)

        monkeypatch.setattr(worker, "_project_placement", stale)
    settled = world.supervise()
    assert settled["status"] == "failed" and settled["head_sha"] is None
    if when == "before_prepare":
        assert world.hands.provider_execs == 0


def test_only_fallback_materializes_the_planned_reader_checkout(world):
    """The initial peer plan must leave no tree, but a subsequent main reservation needs the pinned files."""
    world.enable(weight="normal")
    head = run_git(world.repo, "rev-parse", "HEAD")
    args = ("--pinned-head", head)
    code, output = world.dispatch(*args, "--dry-run")
    assert code == 0, output.err
    plan = json.loads(output.out)
    assert plan["server"] == PEER and plan["worktree"] is None
    world.hands.cannot_run = "commit_unreadable"
    code, output = world.dispatch(*args)
    assert code == 0, output.err
    record = store.read(TASK)
    assert record["server"] == placement.MAIN and record["placement"]["refused"] == {PEER: "commit_unreadable"}
    tree = Path(record["worktree_path"])
    assert (tree / ".git").is_file() and run_git(tree, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("legacy", [False, True])
def test_placed_reader_settles_only_the_checkout_its_launcher_created(world, monkeypatch, legacy):
    """A release change must neither strand an old reader's tree nor inspect the primary in place of a new one."""
    world.enable()
    monkeypatch.setattr(worker, "_reap_settled", world.reap)
    monkeypatch.setattr(worker, "_provider_alive", lambda _: False)
    monkeypatch.setattr(worker, "_end_own_scope", lambda _: None)
    head = run_git(world.repo, "rev-parse", "HEAD")
    code, output = world.dispatch("--server", PEER, "--pinned-head", head, "--branch", "topic")
    assert code == 0, output.err
    record = store.read(TASK)
    tree = world.repo / ".worktrees" / "dispatch" / "codex" / TASK
    branch = f"codex/{TASK}"
    assert not tree.exists() and not run_git(world.repo, "branch", "--list", branch)
    assert "worktree_path" not in record and "cwd" not in record and record.get("worktree_reserved_at") is None
    if legacy:
        # Reconstruct the previous launcher's durable v2 record and real linked checkout before supervision.
        git.create_worktree(world.repo, tree, branch, head)
        record.update(worktree_path=str(tree), cwd=str(tree), worktree_reserved_at=store.now())
        store.replace(record, store.record_path(TASK))
    run_git(world.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "Unrelated change")
    current = run_git(world.repo, "rev-parse", "HEAD")
    settled = world.supervise()
    assert settled["status"] == "done", settled.get("error")
    assert settled["head_sha"] == settled["worktree_start_sha"] == settled["worktree_base_sha"] == head
    assert settled["pinned_head"] == world.hands.prepared["head"] == head
    assert settled["worktree_disposition"] == ("removed" if legacy else "absent")
    assert not tree.exists() and not run_git(world.repo, "branch", "--list", branch)
    assert run_git(world.repo, "rev-parse", "HEAD") == current != head


def test_placed_read_only_artifacts_survive_peer_release(world, monkeypatch):
    """Placement-dependent artifact loss. Nested binary output must reach main even with a protocol name."""
    world.enable()
    world.hands.artifacts = {"nested/plan.md": b"plan", "final": b"\x00\xff"}
    get = world.hands.get
    verdict = Mock()
    monkeypatch.setattr(worker.verdict_record, "settle", verdict)
    observed = []

    def observe(h, n, name, *args, **kwargs):
        if name == "artifact-0":
            current = store.read(TASK)
            observed.append((current["status"], Path(current["result_file"]).exists(), verdict.called))
        return get(h, n, name, *args, **kwargs)

    monkeypatch.setattr(world.hands, "get", observe)
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert record["status"] == "done", record.get("error")
    assert world.hands.count("release") == 1
    root = store.record_path(TASK).with_suffix(".artifacts")
    assert observed == [("done", True, True)]
    summary = record["placement"]["artifacts"]
    assert (summary["state"], summary["count"], summary["bytes"]) == ("promoted", 2, 6)
    assert {name: (root / name).read_bytes() for name in world.hands.artifacts} == world.hands.artifacts
    assert Path(record["result_file"]).read_text() == "Placed review complete."


@pytest.mark.parametrize("ending", ["done", "provider_failed", "reply_missing", "timeout", "cancelled",
                                    "supervisor_killed", "copy_failed"])
def test_a_placed_write_runs_artifacts_reach_main_however_it_ends(world, local_origin, tmp_path, monkeypatch, ending):
    """Defect class (#3362): only a read-only run that exited 0 exported its artifact files, so the release of the run
    directory deleted the hand-off of every write run and of every run that failed. The terminal record must precede
    the file copy, and a copy that fails must leave them on the peer and say so once."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV
    from lu_machinery.dispatcher import change_audit

    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):  # the peer's write launch rebinds both
        monkeypatch.setenv(name, os.environ.get(name, ""))
        if not os.environ[name]:
            monkeypatch.delenv(name)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir()
    monkeypatch.setattr(git, "_require_public_push", lambda *_: None)
    alerts = []
    monkeypatch.setattr(change_audit, "_alert", lambda key, message: (
        alerts.append((key, message)) if "could not be copied" in message else None))
    files = {"handoff.md": b"resume here", "nested/unit-08.patch": b"\x00patch", "empty": b""}
    real_popen = subprocess.Popen

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        directory = Path(kwargs["env"]["LU_TASKS_DIR"]) / f"{TASK}.artifacts"
        for name, body in files.items():
            (directory / name).parent.mkdir(parents=True, exist_ok=True)
            (directory / name).write_bytes(body)
        if ending == "done":
            env = directory / "nested/checks"
            env.mkdir()
            (env / "pyvenv.cfg").write_bytes(b"fixture")
            (env / "python").symlink_to(tmp_path)
        if ending == "copy_failed":
            (directory / "private-link").symlink_to(directory / "handoff.md")
            (directory / "private:note").write_bytes(b"unsafe")
        (kwargs["cwd"] / "placed.txt").write_text("written on the peer\n")
        run_git(kwargs["cwd"], "add", "placed.txt")
        run_git(kwargs["cwd"], "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid", "commit", "-qm",
                f"Placed change\n\nX-Agent: codex/{TASK}")
        Path(argv[1]).write_text("" if ending == "reply_missing" else 'Placed.\nchanges: {"files":["placed.txt"],"outside":[]}')
        kwargs["stdout"].write(b'{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}\n')
        return SimpleNamespace(returncode=world.hands.exit_status)

    world.hands.write, world.hands.deletes = provider, True
    world.hands.exit_status = 1 if ending == "provider_failed" else 0
    world.hands.hangs = ending in {"timeout", "cancelled"}
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "placed.txt")
    assert code == 0, output.err

    class SupervisorDied(BaseException):
        pass

    real_communicate = worker.communicate
    get = world.hands.get
    observed = []

    def observe(h, n, name, *args, **kwargs):
        if name == "artifact-0":
            observed.append(store.read(TASK)["status"])
        return get(h, n, name, *args, **kwargs)

    monkeypatch.setattr(world.hands, "get", observe)

    def running(*args, **kwargs):  # main waits on the running unit
        if ending == "timeout":
            raise worker.DeadlineExpired(["unit"], "hard_timeout", 1.0, diagnostic="hard timeout")
        if ending == "cancelled":
            worker._open_placed_run(store.record_path(TASK), store.read(TASK)).cancel("c" * 32)
        return real_communicate(*args, **kwargs)

    monkeypatch.setattr(worker, "communicate", running)
    if ending == "supervisor_killed":  # the next reader of the task settles it, and copies before it releases
        from lu_machinery.orchestration import dead_worker_state

        with monkeypatch.context() as dying:
            dying.setattr(worker.verdict_record, "mark", Mock(side_effect=SupervisorDied))
            with pytest.raises(SupervisorDied):
                world.supervise()
        assert store.read(TASK)["status"] == "running"
        monkeypatch.setattr(worker, "_identity", lambda _pid: None)
        monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda *_a, **_kw: False)
        reads = world.hands.count("get")
        worker.reconcile_placement(world.tasks, world.hands, placement.PlacementConfiguration.load().settings)
        assert store.read(TASK)["status"] == "running" and world.index.count(PEER) == 1
        assert world.hands.count("get") == reads
        # Another settlement used to block in _observe before it even reached the charge's collector.
        run = worker._open_placed_run(store.record_path(TASK), store.read(TASK))
        staged = run.path.with_name(run.path.name.removesuffix(".placement.json") + ".collect")
        with ThreadPoolExecutor(max_workers=1) as pool, store.task_state_lock(staged):
            pool.submit(worker.reconcile_placement, world.tasks, world.hands, run.settings,
                        settled_run=("next", "b" * 32)).result(timeout=2)
            assert store.read(TASK)["status"] == "done" and world.index.count(PEER) == 1
        worker.reconcile_placement(world.tasks, world.hands, run.settings, settled_run=("next", "b" * 32))
        worker.settle_left_worktrees()
        record = store.read(TASK)
    else:
        record = world.supervise()
    expected = {"done": "done", "copy_failed": "done", "timeout": "timeout", "cancelled": "cancelled",
                "supervisor_killed": "done"}.get(ending, "failed")
    assert record["status"] == expected, record.get("error")
    [h] = world.hands.tombstones
    peer_state = world.hands.peer.root
    summary = worker._open_placed_run(store.record_path(TASK), record).read()["artifacts"]
    assert world.index.count(PEER) == 0 and not world.hands.peer.run_dir(h).exists()
    assert observed == [expected]
    assert record["placement"]["artifacts"] == summary
    root = world.tasks / f"{TASK}.artifacts"
    if ending == "copy_failed":
        assert summary["state"] == "kept" and summary["count"] == len(files)
        assert summary["omitted"] == {"symlink": [store.digest(b"private-link")],
                                      "unsafe_name": [store.digest(b"private:note")]}
        copied = world.tasks / summary["path"]
        assert {str(p.relative_to(copied)): p.read_bytes() for p in copied.rglob("*") if p.is_file()} == files
        kept = peer_state / "trash" / h / "launches/1/out/.task" / f"{TASK}.artifacts"
        assert {name: (kept / name).read_bytes() for name in files} == files
        assert len(dict(alerts)) == 1 and TASK in alerts[0][1] and h in alerts[0][1]
        assert summary["error"] in alerts[0][1] and "private" not in alerts[0][1]
        assert "symlink" in summary["error"] and "unsafe_name" in summary["error"]
        return
    assert summary["state"] == "promoted" and summary["count"] == len(files) and not alerts
    if ending == "done":
        assert record["test_artifacts"] == {"folders": 1, "bytes": 7 + len(os.fsencode(tmp_path))}
    copied = world.tasks / summary["path"]
    assert copied.parent == root
    assert {str(path.relative_to(copied)): path.read_bytes() for path in copied.rglob("*") if path.is_file()} == files
    assert not (peer_state / "trash" / h).exists() and world.hands.count("retain") == 0


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("use_default", [False, True])
def test_success_and_recovery_cannot_publish_a_second_message(world, monkeypatch, restart, use_default):
    """Defect class: recovery loses the admitted settings path or republishes the placed result."""
    config = world.enable(use_default=use_default)
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    assert store.read(TASK)["placement_settings_file"] == str(config)
    if restart:
        from lu_machinery.orchestration import dead_worker_state

        class SupervisorDied(BaseException):
            pass

        def lose_supervisor(_record):
            raise SupervisorDied

        monkeypatch.setattr(store, "begin_settlement", lose_supervisor)
        with pytest.raises(SupervisorDied):
            world.supervise()
        active = store.read(TASK)
        assert active["status"] == "running" and len(world.messages) == 1
        monkeypatch.setattr(worker, "_identity", lambda _pid: None)
        monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda *_a, **_kw: False)
        assert not dead_worker_state.mark_dead_worker_terminal(
            store.record_path(TASK), active, source="legacy-sweep", terminal_status="crashed",
            allowed_statuses=("running",), pid_alive=lambda _: False, resolve_head=lambda _: None,
        )[1]
        backup = config.with_suffix(".offline")
        config.rename(backup)
        monkeypatch.delenv(placement.SETTINGS_ENV, raising=False)
        assert cli._observe_listed(active)["status"] == "running"
        assert len(world.messages) == 1
        backup.rename(config)
        record, code = worker.wait(TASK, timeout=1)
        assert code == 0
    else:
        record = world.supervise()
    assert (record["status"], record["returncode"]) == ("done", 0), record.get("error")
    assert Path(record["result_file"]).read_text() == "Placed review complete."
    assert record["write_boundary"]["canary_passed"] is True
    assert record["placement"]["final_delivery"]["message_id"] == "message-1"
    assert world.index.count(PEER) == 0 and world.hands.count("release") == 1
    run = worker._open_placed_run(store.record_path(TASK), record)
    run.recover_after_supervisor_death()
    assert run.read()["status"] == "done"
    assert len(world.messages) == 1 and world.hands.provider_execs == 1


@pytest.mark.parametrize("case", ["write", "read", "before-boundary"])
def test_placed_start_failure_keeps_only_redacted_stderr_tail_in_record_and_log(world, local_origin, case):
    """A provider can exit without stdout, or exec can fail before the read-only receipt exists."""
    write = case == "write"
    agent, model, mode = ("claude", "claude-opus-5-5", "workspace-write") if write else ("codex", MODEL, "read-only")
    world.enable((f"{agent}:{mode}",))
    secret = "private-fixture-" * 100

    def launch(h, n):
        # Redact the assignment before truncation, even when its key would be outside the tail.
        warning = "" if case == "read" else "old warning\n" + "x" * 1400 + "\n\x1b[31m"
        files = {"stderr": (warning + "startup refused /private/fixture API_KEY=" + secret + "\n").encode()}
        if case == "read":
            files["receipt"] = json.dumps({
                "schema": 1, "task_id": TASK, "mode": mode, "status": "ran", "canary": {"passed": True},
                "import": {"status": "unchanged"}, "launch_id": f"{TASK}:{world.hands.runs[h].nonce}:{n}",
            }).encode()
        return placement.FakeProvider(files, exit_status=2)

    world.hands.provider = launch
    code, output = world.dispatch("--agent", agent, "--model", model, "--mode", mode, "--base", "origin/main",
                                  "--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert record["status"] == "failed"
    if case == "before-boundary":
        assert record["error"].startswith("placement_import_refused:seal_invalid: no receipt")
    else:
        assert record["returncode"] == 2
    log = Path(record["log_paths"]["stderr"]).read_text().strip()
    for text in (log, record["error"]):
        assert "startup refused <path>" in text
        assert "private-fixture" not in text and "old warning" not in text and "\x1b" not in text
        assert "/private/" not in text
        assert "[REDACTED_SECRET]" in text
    assert len(log) <= placement._RECORD_TEXT_MAX and log in record["error"]
    assert not world.messages and not Path(record["result_file"]).exists()


def _settle_stderr_only(tmp_path, agent, diagnostic, code=2):
    spec = TaskSpec(TASK, agent, "fixture", "high", "read-only", tmp_path, tmp_path / "prompt", tmp_path / "final")
    settled = {}
    run = SimpleNamespace(imported_output=lambda n, name: diagnostic if name == "stderr" else None,
                          abandon=lambda status, error: settled.update(status=status, error=error))
    log = tmp_path / "stderr"
    worker._settle_placed_provider(run, spec, {}, SimpleNamespace(n=1, returncode=code), tmp_path / "stdout", log, None)
    assert settled["status"] == ("timeout" if code == 124 else "failed")
    assert "fixture-private-value" not in settled["error"] and "fixture-private-value" not in log.read_text()
    return settled, log.read_text()


@pytest.mark.parametrize("agent", sorted(placement.PLACED_AGENTS))
def test_placed_empty_stdout_does_not_hide_provider_stderr(tmp_path, agent):
    """Every placed parser must retain the final diagnostic without publishing a secret."""
    settled, log = _settle_stderr_only(tmp_path, agent, b"configuration rejected API_KEY=fixture-private-value\n")
    assert log in settled["error"]
    assert log == "configuration rejected API_KEY=[REDACTED_SECRET]"


@pytest.mark.parametrize(("agent", "diagnostic", "expected"), [
    ("claude", b"PASS\xe2\x80\x8bWORD=fixture-private-value", "withheld"),
    ("codex", b"PASS\xe2\x80\x8bWORD=fixture-private-value", "withheld"),
    ("codex", br'CreateProcess { message: "Rejected(\"Failed to create unified exec process: fixture-private-value (os error 7)\")" }',
     "stderr_cause=exec_launch_failed_os_error_7"),
])
def test_placed_stderr_tail_cannot_restore_withheld_commands_or_split_secrets(tmp_path, agent, diagnostic, expected):
    settled, log = _settle_stderr_only(tmp_path, agent, diagnostic)
    assert expected in log and log in settled["error"]


@pytest.mark.parametrize("agent", sorted(placement.PLACED_AGENTS))
@pytest.mark.parametrize("signal", ["credit balance is too low", "insufficient_quota", "billing error 429"])
def test_placed_stderr_alone_cannot_exhaust_api_credit(tmp_path, monkeypatch, agent, signal):
    from lu_machinery.api import lane_health
    from lu_machinery.dispatcher import pool_selector

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    settled, log = _settle_stderr_only(tmp_path, agent, signal.encode())
    settled.update(agent=agent, task_id=TASK, claude_account="kk")
    assert signal in log
    assert not pool_selector._provider_exhausted(settled)
    assert not lane_health._credit_failure(settled, store.record_path(TASK))
    refused = placement.PlacementImportRefused("seal_invalid", stderr_tail=signal)
    assert refused.stderr_tail == signal and not pool_selector.pool_exhausted(refused.code)


@pytest.mark.parametrize(("agent", "code", "text", "expected"), [
    ("claude", 124, "deadline reached", "placed_provider_deadline_timeout"),
    ("grok", 1, "The model did not answer within 45s, the headless retry deadline.", "provider_retry_deadline_timeout"),
])
def test_placed_stderr_does_not_change_typed_timeout(tmp_path, agent, code, text, expected):
    from lu_machinery.telemetry import emit

    settled, log = _settle_stderr_only(tmp_path, agent, text.encode(), code)
    assert text in log
    assert emit._settlement_timeout_code(dict(settled, agent=agent)) == expected


@pytest.mark.parametrize("case", ["invalid", "valid", "review-schema", "review-receipt"])
def test_placed_result_never_publishes_invalid_structured_output(world, tmp_path, case):
    world.enable()
    review_replies = {
        "review-schema": ({"schema_version": "code-review-findings.v1"},
                          "structured output does not match schema (required)"),
        "review-receipt": ({
            "schema_version": "code-review-findings.v1",
            "overall": {"correctness": "correct", "confidence": 0.9, "explanation": "Approve.", "review_complete": False},
            "findings": [],
        }, "review_completion_not_attested"),
    }
    review = review_replies.get(case)
    if review is not None:
        reply, refusal = review
        world.hands.final_text = json.dumps(reply)
        args = ("--require-review-verdict", "--review-profile", "infra")
    else:
        schema = tmp_path / "schema.json"
        schema.write_text(json.dumps({"type": "object", "properties": {"verdict": {"type": "string"}},
                                      "required": ["verdict"]}))
        if case == "valid":
            world.hands.final_text = '{ "verdict": "accept" }'
        args = ("--output-schema", str(schema))
    code, output = world.dispatch("--server", PEER, *args)
    assert code == 0, output.err
    record = world.supervise()
    if case == "valid":
        assert record["status"] == "done", record.get("error")
        assert Path(record["result_file"]).read_text() == '{"verdict": "accept"}'
        assert len(world.messages) == 1
    else:
        assert record["status"] == "failed"
        assert not world.messages and not Path(record["result_file"]).exists()
        if review is not None:
            assert record["error"] == "review_structured_reply_invalid"
            assert record["schema_rejection_detail"] == refusal
            round_usage = review_lineage.dispatched_rounds(
                runs=[review_lineage.ReviewRun(TASK, record, None)], comments=[], login="fixture",
            )
            assert round_usage == {record["worktree_base_sha"]: [TASK]}
        else:
            assert record["error"].startswith("structured_output_invalid:")


def test_cancelled_placed_run_stops_the_unit_and_cannot_publish(world):
    world.enable()
    world.hands.linger = True
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    cancelled = []

    def cancel_running_unit():
        if world.hands.ready.wait(3):
            cancelled.append(worker.cancel(TASK)["status"])

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(worker, "_build_invocation", lambda *_: pytest.fail("a local provider was built"))
        client = threading.Thread(target=cancel_running_unit, daemon=True)
        client.start()
        record = world.supervise()
        client.join(3)
    assert not client.is_alive() and cancelled == ["cancelled"]
    assert record["status"] == "cancelled" and not world.messages and not Path(record["result_file"]).exists()
    [(h, n)] = [(h, n) for verb, h, n in world.hands.audit if verb == "start"]
    assert world.hands.last_unit == placement.unit_name(h, n)
    assert ("stop", h, None) in world.hands.audit
    assert world.index.count(PEER) == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_implicit_dispatch_preserves_main_and_never_chooses_manual_only_peer(world, enabled):
    if enabled:
        world.enable()
    code, output = world.dispatch("--dry-run")
    assert code == 0, output.err
    plan = json.loads(output.out)
    assert plan["argv"] == ["local-provider"] and not world.hands.hello_calls and not world.hands.audit
    assert plan["server"] == "main"
    if enabled:
        assert plan["placement"]["server"] == "main"
        assert plan["placement"]["refused"] == {PEER: "manual_only"}
    else:
        assert "placement" not in plan
    assert store.read(TASK, missing_ok=True) is None


def open_charge(world, task):
    world.index.durable_root.mkdir(parents=True, exist_ok=True)
    world.index.open(placement.Charge(PEER, task, "a" * 32, placement.run_hash(task, "a" * 32), 1, "x"))


def test_main_memory_refusal_does_not_replace_the_peers_own_admission(world, monkeypatch):
    """Defect classes: main's full pool refuses a peer run; or a peer with memory headroom and healthy pressure is
    refused for its load average (no free CPU) or a fixed worker count (``worker_limit`` is 1) (#2960)."""
    world.enable()
    world.hands.capabilities = {"available_cpu": 0}
    monkeypatch.setattr(worker, "reconcile_placement", lambda *_: None)
    for number in range(3):
        open_charge(world, f"earlier-{number}")
    monkeypatch.setattr(dispatch_admission, "_pool_check",
                        lambda *a, **k: dispatch_admission.PoolOutcome(None, None, "codex:read-only", 1, failure="main pool full"))
    code, output = world.dispatch("--dry-run")
    assert code == 3 and "main pool full" in output.err
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    assert store.read(TASK)["placement"]["refused"] == {}
    assert world.index.count(PEER) == 4 and not world.hands.provider_execs


def test_a_peer_above_the_load_aim_gets_only_a_start_with_a_recorded_reason(world, monkeypatch, tmp_path):
    """Defect class: a busy peer still gets every new start, or a peer that does not say its load counts as idle (#2798)."""
    world.enable(weight="normal")
    monkeypatch.setattr(worker, "reconcile_placement", lambda *_: None)
    monkeypatch.setenv(dispatch_admission.ENV_MAX_LOAD_PER_CPU, "1.0")
    for load, refused in ((1.01, "load_above_aim"), (None, "load_unknown")):
        world.hands.capabilities = {"load_per_cpu": load}
        code, output = world.dispatch("--dry-run")
        plan = json.loads(output.out)["placement"]
        assert (code, plan["server"], plan["refused"]) == (0, placement.MAIN, {PEER: refused})
        code, output = world.dispatch("--server", PEER, "--no-queue")
        assert code == 2 and f"{PEER}: {refused}" in output.err
    world.hands.capabilities = {"load_per_cpu": 1.0}  # at the aim, not above it
    # With main idle (0.0) and peer at 1.0, automatic placement chooses main; when main is also at 1.0, peer is chosen.
    assert json.loads(world.dispatch("--dry-run")[1].out)["server"] == placement.MAIN
    busy_main = dispatch_admission.HostProbe(mem_available_bytes=64 * 1024**3, load1=64.0, cpu_count=64, proc_available=True)
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: busy_main)
    assert json.loads(world.dispatch("--dry-run")[1].out)["server"] == PEER
    plan = json.loads(world.dispatch("--dry-run", "--force-admission", "not needed")[1].out)["placement"]
    assert (plan["server"], plan["overridden"]) == (PEER, None)
    assert (plan["load_per_cpu"], plan["max_load_per_cpu"]) == (1.0, 1.0)
    # A force reason must not turn a closed current gate into an open answer in the comparison.
    from lu_machinery.orchestration import admission_shadow

    monkeypatch.setenv(admission_shadow.DIRECTORY_ENV, str(tmp_path))
    world.hands.capabilities = {"load_per_cpu": 3.0, "cpu_avg10": 0, "cpu_avg60": 0, "io_full_avg60": 0, "sample_age_s": 0}
    code, output = world.dispatch("--server", PEER, "--force-admission", "urgent repair", task="urgent")
    assert code == 0, output.err
    rows = (tmp_path / "server-full" / "decisions.jsonl").read_text().splitlines()
    peer = next(row for row in map(json.loads, rows) if row["server"] == "peer")
    assert (peer["current"], peer["trial"]) == ("load_above_aim", "load_per_cpu")
    record = store.read("urgent")
    assert (record["server"], record["admission"]["force_reason"]) == (PEER, "urgent repair")
    assert (record["placement"]["load_per_cpu"], record["placement"]["max_load_per_cpu"]) == (3.0, 1.0)
    assert (record["placement"]["overridden"], record["admission"]["forced"]) == ("load_above_aim", True)
    from lu_machinery.api import runtime_router

    assert runtime_router._routing_admission(record, write=False, refusal=None)["state"] == "forced"


def test_dispatches_that_read_the_same_free_memory_cannot_all_take_it(world, monkeypatch):
    """Defect class: without a worker count, every dispatch that planned on one memory reading is admitted (#2960)."""
    world.enable()
    # 1 GiB runner reserve, 4 GiB floor and one 2 GiB class reserve: room for one more worker, not two.
    world.hands.capabilities = {"available_memory_bytes": 7 * 1024**3}
    read = world.hands.hello

    def racing_hello():
        reply = read()
        open_charge(world, "racing-task")
        return reply

    monkeypatch.setattr(worker, "reconcile_placement", lambda *_: None)
    with monkeypatch.context() as racing:
        racing.setattr(world.hands, "hello", racing_hello)
        code, output = world.dispatch("--server", PEER)
    assert code == 2 and f"{PEER}: does_not_fit" in output.err
    assert world.index.count(PEER) == 1 and store.read(TASK, missing_ok=True) is None
    # A reading taken with that charge already open covers it, so its room is the next worker's.
    code, output = world.dispatch("--server", PEER, task="later-task")
    assert code == 0, output.err
    assert world.index.count(PEER) == 2


@pytest.mark.parametrize(("lacks", "args", "missing"), [
    ("models", (), f"model_missing:{MODEL}"),
    ("accounts", (), "account_binding_missing:codex:sub"),
    ("accounts", ("--codex-account", "b"), "account_binding_missing:codex:b-sub"),
])
def test_dispatch_never_places_a_task_on_a_peer_without_its_model_or_account(
    world, tmp_path, monkeypatch, lacks, args, missing,
):
    """Defect class: dispatch plans without the task's resolved model or account label, so the peer run dies (#3162)."""
    world.enable(weight="prefer")
    # Main's own binding of the named account; the test never reads this host's.
    login = tmp_path / "codex-b"
    login.mkdir(mode=0o700)
    accounts = tmp_path / "codex_accounts.json"
    accounts.write_text(json.dumps({"schema_version": 1, "accounts": {
        "b-sub": {"codex_home": str(login), "budget_usd": 200}}}))
    accounts.chmod(0o600)
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(accounts))
    monkeypatch.setattr(codex_accounts, "_require_login", lambda *_: None)
    monkeypatch.setattr(cli.admission, "codex_account", lambda agent, label: {
        "codex_account": codex_accounts.resolve_codex_account_label(label)})
    code, output = world.dispatch(*args, "--dry-run")
    assert code == 0 and json.loads(output.out)["server"] == PEER, output.err
    item = missing.partition(":")[2]
    world.hands.capabilities = {lacks: [name for name in RUNS_EVERYTHING[lacks] if name != item]}
    code, output = world.dispatch(*args, "--dry-run")
    assert code == 0, output.err
    plan = json.loads(output.out)
    assert plan["server"] == placement.MAIN and plan["placement"]["refused"] == {PEER: missing}
    code, output = world.dispatch(*args, "--server", PEER)
    assert code == 2 and f"placement_server_ineligible: {PEER}: {missing}" in output.err
    assert store.read(TASK, missing_ok=True) is None


@pytest.mark.parametrize(("path", "inbox", "allowed"), [
    ("owned.txt", {"unread_stop": False}, True),
    ("outside.txt", {"unread_stop": False}, False),
    ("owned.txt", {}, False),  # An older authority cannot confirm that the worker may push.
    ("owned.txt", {"unread_stop": True}, False),
])
def test_placed_push_hook_uses_runtime_when_checkout_contains_an_old_checker(tmp_path, path, inbox, allowed):
    """Defect class: the Hands checkout shadows the installed checker with one that cannot read placed scope."""
    layout = build_host_layout(tmp_path / "host")
    primary = Path(layout.data["repos"]["machinery"])
    run_git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-q", "--allow-empty", "-m", "base")
    base = run_git(primary, "rev-parse", "HEAD")
    checkout = tmp_path / "hands" / "runs" / placement.run_hash(TASK, "a" * 32) / "checkout"
    run_git(primary, "worktree", "add", "--detach", str(checkout), base)
    shutil.copytree(Path(__file__).resolve().parents[2] / ".githooks", checkout / ".githooks")
    for name in ("lu_machinery", "lu_machinery/dispatcher"):
        package = checkout / name
        package.mkdir()
        (package / "__init__.py").touch()
    (checkout / "lu_machinery/dispatcher/ownership.py").write_text(
        'raise SystemExit("fixture: task not found in peer store")\n'
    )
    (checkout / "lu_machinery/lib").mkdir()
    (checkout / "lu_machinery/lib/project_interpreter.sh").touch()
    (checkout / ".pre-commit-config.yaml").write_text("repos: []\n")

    scope = dict.fromkeys(peer_relay.SCOPE_FIELDS)
    scope.update(task_id=TASK, mode="workspace-write", owned_paths=["owned.txt"], owned_path_grants=[],
                 worktree_base_sha=base, worktree_start_sha=base, worktree_base_ref="origin/main")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    response = shlex.quote(json.dumps({"scope": scope, **inbox}))
    ssh.write_text(f"#!/bin/sh\nprintf '%s\\n' {response}\n")
    ssh.chmod(0o700)

    (checkout / path).write_text("placed change\n")
    run_git(checkout, "add", path)
    run_git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-q", "-m", "placed change")
    head = run_git(checkout, "rev-parse", "HEAD")
    result = subprocess.run(
        ["bash", str(checkout / ".githooks/pre-push")], cwd=checkout,
        env={**layout.env, "PATH": f"{bin_dir}:{os.defpath}", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
             "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "LU_PYTHON": str(layout.python),
             worker.ownership.TASK_ID_ENV: TASK, worker.ownership.PLACED_WORKTREE_ENV: str(checkout),
             peer_relay.RELAY_ENV: PEER},
        input=f"refs/heads/topic {head} refs/heads/topic {'0' * 40}\n",
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == (0 if allowed else 1), result.stderr
    if not inbox:
        assert "STOP_STATUS_UNKNOWN" in result.stderr
    elif inbox["unread_stop"]:
        assert "STOP_UNREAD" in result.stderr
    elif not allowed:
        assert "owned-path check refused this push" in result.stderr and path in result.stderr


@pytest.mark.parametrize("case", ["lands", "stopped", "granted_during_run", "cancel_during_landing", "remote_moved",
                                  "branch_deleted", "takeover_pushed", "outside_owned_paths", "reverted_outside_owned_paths",
                                  "pushed_then_deleted", "supervisor_dies_landing", "worker_pushed", "worker_merged",
                                  "advanced_unpublished", "advanced_live", "advanced_squash", "advanced_merge",
                                  "advanced_outside", "advanced_merged_outside", "advanced_wrong_head",
                                  "advanced_wrong_base", "advanced_missing_main", "advanced_lfs", "advanced_inherited_lfs",
                                  "advanced_missing_pr", "advanced_lookup_error", "advanced_stale_pr",
                                  "advanced_ambiguous", "advanced_merge_edit", "advanced_wrong_default",
                                  "advanced_unregistered", "advanced_wrong_merge", "advanced_live_merge",
                                  "stacked_unpublished", "stacked_live", "stacked_retargeted", "fast_forward_outside",
                                  "opsec_refused", "artifact_directory_refused", "report_missing",
                                  "merged_then_new_main", "unmerged_on_new_main", "merged_then_start",
                                  "advanced_scratch_lost", "moved_pr", "moved_pr_outside", "moved_pr_merged",
                                  "moved_pr_unchanged", "moved_pr_differs", "moved_pr_updated",
                                  "own_work_after_given_pr", "moved_pr_old_base", "moved_pr_old_base_open",
                                  "moved_pr_old_base_ahead", "moved_pr_stacked"])
def test_placed_write_run_lands_its_peer_commits_only_on_its_own_branch(world, local_origin, tmp_path, monkeypatch, case):
    """Defect class: a placed workspace-write run had no path to deliver; its commits on the peer must reach the
    task branch through main's landing (one fast-forward and one gated push, inside the run's commit claim, under
    the run's current grants), and never overwrite or recreate other work. A worker that published its tip itself
    (its branch, or its merged pull request after the branch was deleted) gets no second push from main.
    Main advancing after dispatch must neither count as outside work nor hide edits already merged into main.
    A reply without its changes line lands like any other: refusing it threw the run's finished commits away.
    A worker whose pull request merged and who then moved to new main, or back to its start, has nothing left to land: it is done with the
    merge SHA, while the same tip without a merged pull request of the task stays refused.
    A worker that got another task's pull request (#3414) publishes on that branch, not on a second one; the history it
    took over is not its own work, and what it adds outside its paths still is. That holds after the merge deleted that
    branch, and a run that only checked out the history it got delivered nothing. Its own later
    work, on a main that has that pull request, goes to its own branch."""
    remote = local_origin
    merged = case in {"worker_merged", "advanced_squash", "advanced_merge", "advanced_merged_outside",
                      "advanced_wrong_head", "advanced_wrong_base", "advanced_missing_pr", "advanced_lookup_error",
                      "advanced_stale_pr", "advanced_wrong_merge", "advanced_live_merge",
                      "stacked_retargeted", "fast_forward_outside", "merged_then_new_main", "unmerged_on_new_main",
                      "merged_then_start", "moved_pr_merged", "moved_pr_updated",
                      "moved_pr_old_base", "moved_pr_old_base_ahead"}
    identity = ("-c", "user.name=Other", "-c", "user.email=other@example.invalid")
    # The peer's write launch rebinds the host context and product (``worker._placed_write_start``): pin both, so
    # this test reads no host binding and restores whatever the process had.
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)  # the test base is longer
    (tmp_path / "var-tmp").mkdir()
    gated, too_late, pushes, given = [], [], [], []

    class SupervisorDied(BaseException):
        pass

    def gate(*args):
        gated.append(args[2:])
        if case in {"opsec_refused", "artifact_directory_refused"}:
            raise git._Kept("opsec_refused")
        if case == "cancel_during_landing":  # the claim is durable before the push: a cancel now is too late
            too_late.append(worker._open_placed_run(store.record_path(TASK), store.read(TASK)).cancel("c" * 32))
        if case == "supervisor_dies_landing":
            raise SupervisorDied

    monkeypatch.setattr(git, "_require_public_push", gate)
    real_git = git._verification_git

    def remote_git(path, *args, **kwargs):  # the remote takes the push, the acknowledgment is lost, the branch goes
        if args[:1] == ("push",):
            pushes.append(args[-1])
        out = real_git(path, *args, **kwargs)
        if case == "pushed_then_deleted" and args[:1] == ("push",):
            run_git(remote, "update-ref", "-d", args[-1].partition(":")[2])
            raise subprocess.TimeoutExpired(["git", "push"], 1)
        return out

    monkeypatch.setattr(git, "_verification_git", remote_git)

    real_popen = subprocess.Popen  # the fake replaces Popen for every caller: Git keeps the real one

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        stdin, stdout, cwd = kwargs["stdin"], kwargs["stdout"], kwargs["cwd"]
        assert "--receipt" not in argv and stdin.read()  # an ordinary write launch, not the read-only boundary
        state = Path(kwargs["env"]["LU_TASKS_DIR"])
        assert json.loads((state / "task.json").read_bytes())["owned_paths"] == [owned]
        if case.startswith("advanced_"):
            # Main advances after reservation. The peer builds on that commit, while the dispatcher's
            # origin/main tracking ref is still at the original start.
            for index in range(5):
                (world.repo / f"upstream-{index}").write_text("upstream only\n")
            if case in {"advanced_lfs", "advanced_inherited_lfs"}:
                target = "placed.txt" if case == "advanced_lfs" else "upstream-0"
                (world.repo / ".gitattributes").write_text(f"{target} filter=lfs\n")
                run_git(world.repo, "add", ".gitattributes")
            run_git(world.repo, "add", "upstream-*")
            run_git(world.repo, *identity, "commit", "-qm", "Independent upstream work")
            run_git(remote, "fetch", "-q", str(world.repo), "HEAD:refs/heads/main")
            if case in {"advanced_merge_edit", "advanced_ambiguous"}:
                # The worker merges main into a topic commit. Two independent merges of those
                # same parents leave two equally good merge bases, neither safe to choose.
                run_git(cwd, *identity, "commit", "--allow-empty", "-qm", "Topic")
                if case == "advanced_ambiguous":
                    other = run_git(cwd, *identity, "commit-tree", "main^{tree}", "-p", "main", "-p", "HEAD",
                                    "-m", "Other merge")
                    run_git(remote, "fetch", "-q", str(cwd), f"{other}:refs/heads/main")
                run_git(cwd, *identity, "merge", "--no-commit", "main")
                if case == "advanced_merge_edit":
                    (cwd / "unowned.txt").write_text("merge-only edit\n")
                    run_git(cwd, "add", "unowned.txt")
                run_git(cwd, *identity, "commit", "-qm", "Merge upstream")
            else:
                run_git(cwd, "merge", "--ff-only", "main")
            if case == "advanced_scratch_lost":  # nothing was pushed: the refusal stays typed, never unknown
                monkeypatch.setattr(git, "remote_default", Mock(side_effect=TaskScratchError("no scratch")))
            if case == "advanced_missing_main":
                run_git(remote, "update-ref", "-d", "refs/heads/main")
            if case == "advanced_wrong_default":
                run_git(remote, "branch", "other", "main")
                run_git(remote, "symbolic-ref", "HEAD", "refs/heads/other")
            if case == "advanced_unregistered":
                world.metadata["github"] = str(tmp_path / "different.git")
        if case in {"advanced_outside", "advanced_merged_outside"}:
            (cwd / "unowned.txt").write_text("authored after the advance\n")
            run_git(cwd, "add", "unowned.txt")
        if case.startswith("moved_pr") or case == "own_work_after_given_pr":  # the ended holder's head: an edit outside our paths, reverted, so no PR file
            if "old_base" in case:  # it was opened before main reached the commit this task starts from
                run_git(cwd, "checkout", "-q", "--detach", start + "^")
            if case == "moved_pr_stacked":  # the PR is built on earlier work of this run
                (cwd / "own.txt").write_text("ours, outside our paths\n")
                run_git(cwd, "add", "own.txt")
                run_git(cwd, *identity, "commit", "-qm", f"Own parent\n\nX-Agent: codex/{TASK}")
            (cwd / "unowned.txt").write_text("the holder's\n")
            run_git(cwd, "add", "unowned.txt")
            run_git(cwd, *identity, "commit", "-qm", "Holder edit")
            run_git(cwd, "rm", "-q", "unowned.txt")
            run_git(cwd, *identity, "commit", "-qm", "Holder revert")
            given.append({"number": 8, "branch": "moved", "head": run_git(cwd, "rev-parse", "HEAD")})
            if case == "own_work_after_given_pr":  # that PR is on main; what follows belongs on the task's own branch
                real_git(cwd, "push", "--quiet", "--", str(remote), "HEAD:refs/heads/main")
            if case == "moved_pr_outside":
                (cwd / "unowned.txt").write_text("ours\n")
                run_git(cwd, "add", "unowned.txt")
        if case in {"reverted_outside_owned_paths", "fast_forward_outside"}:  # an earlier edit still counts
            (cwd / "unowned.txt").write_text("outside the owned paths\n")
            run_git(cwd, "add", "unowned.txt")
            run_git(cwd, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid", "commit", "-q", "-m",
                    f"Unowned change\n\nX-Agent: codex/{TASK}")
            run_git(cwd, "rm", "-q", "unowned.txt")
            if case == "fast_forward_outside":  # Neither the last commit nor the final tree shows it.
                run_git(cwd, *identity, "commit", "-qm", "Revert outside edit")
        if case == "granted_during_run":  # committed now; the coordinator grants its path while the run works
            for name in GRANTED:
                (cwd / name).parent.mkdir(parents=True, exist_ok=True)
                (cwd / name).write_text("granted while the run worked\n")
            run_git(cwd, "add", *GRANTED)
        if case != "moved_pr_unchanged":
            (cwd / "placed.txt").write_text("written on the peer\n")
            run_git(cwd, "add", "placed.txt")
            run_git(cwd, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid", "commit", "-q", "-m",
                    f"Placed change\n\nX-Agent: codex/{TASK}")
        if merged or case in {"worker_pushed", "takeover_pushed", "advanced_live", "stacked_live", "moved_pr",
                              "moved_pr_outside", "moved_pr_unchanged", "moved_pr_old_base_open",
                              "moved_pr_stacked"}:
            branch = "pr-head" if case == "takeover_pushed" else "moved" if case.startswith("moved_pr") else store.read(TASK)["worktree_branch"]
            real_git(cwd, "push", "--quiet", "--", str(remote), f"HEAD:refs/heads/{branch}")
            published.append((branch, run_git(cwd, "rev-parse", "HEAD")))
            if merged:  # GitHub keeps the PR head even when closeout deletes the branch.
                tip = published[0][1]
                if case == "moved_pr_updated":  # GitHub updates the branch after the push; that head merges
                    tip = run_git(remote, *identity, "commit-tree", tip + "^{tree}", "-p", tip, "-m", "Update branch")
                if case == "moved_pr_old_base_ahead":  # it merged before the run pushed more to its branch
                    tip = given[0]["head"]
                parents = [] if case in {"moved_pr_updated", "moved_pr_old_base", "moved_pr_old_base_ahead", "worker_merged", "advanced_squash", "stacked_retargeted", "merged_then_new_main",
                                         "unmerged_on_new_main"} else ["-p", tip]
                commit = run_git(remote, *identity, "commit-tree", tip + "^{tree}", "-p", "main", *parents, "-m", "Land")
                run_git(remote, "update-ref", "refs/heads/main", tip if case == "fast_forward_outside" else commit)
                if case == "stacked_retargeted":
                    run_git(remote, "update-ref", "-d", "refs/heads/parent")
                run_git(remote, "update-ref", "refs/pull/8/head", tip)
                if case not in {"advanced_live_merge", "moved_pr_old_base_ahead"}:
                    run_git(remote, "update-ref", "-d", f"refs/heads/{branch}")
                if case.endswith("_new_main"):
                    run_git(cwd, "fetch", "-q", str(remote), "main")
                    run_git(cwd, "reset", "-q", "--hard", "FETCH_HEAD")
                if case == "merged_then_start":
                    run_git(cwd, "reset", "-q", "--hard", start)
        Path(argv[1]).write_text('Placed write complete.' + (
            "" if case == "report_missing" else '\nchanges: {"files":["placed.txt"],"outside":[]}'))
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}\n')
        return SimpleNamespace(returncode=0)

    world.hands.write = provider
    world.hands.commits = case != "merged_then_start"
    published = []
    if merged:
        slug = "agentic-machinery/machinery"
        monkeypatch.setattr(git, "_repo_and_base", lambda record: (slug, record["worktree_base_ref"].split("/", 1)[1]))
        # A move writes the ledger's acceptance together with the grant.
        monkeypatch.setattr(git, "_accepted_prs", lambda *_: [8] if case.startswith("moved_pr") else [])

        def github(*args, missing_commit=False):  # the branch's own pull requests, every state
            (branch, tip), = published
            if case == "advanced_lookup_error":
                raise ValueError("unavailable")
            if case == "advanced_missing_pr":
                return "[[]]"
            if case == "unmerged_on_new_main" and args[:3] == ("pr", "view", "8"):
                return json.dumps(dict(state="CLOSED", baseRefName="main", headRefOid=tip, headRefName=branch,
                                       mergedAt=None, mergeCommit=None, isCrossRepository=False))
            base = "other" if case == "advanced_wrong_base" else "main"
            head = start if case == "advanced_wrong_head" else tip
            if case in {"moved_pr_updated", "moved_pr_old_base_ahead"}:
                head = run_git(remote, "rev-parse", "refs/pull/8/head")
            commit = "f" * 40 if case == "advanced_wrong_merge" else run_git(remote, "rev-parse", "main")
            when = "2001-01-01T00:00:00Z" if case == "advanced_stale_pr" else store.read(TASK)["started_at"]
            if missing_commit:
                assert args[-1] == f"repos/{slug}/commits/{tip}/pulls"
                return "[[]]"
            if args[-1].startswith(f"repos/{slug}/pulls/8/commits"):
                return json.dumps([[{"commit": {"message": run_git(remote, "log", "-1", "--format=%B", head)}}]])
            if args[:3] == ("pr", "view", "8"):
                return json.dumps(dict(state="MERGED", baseRefName=base, headRefOid=head, headRefName=branch,
                                       mergedAt=when, mergeCommit={"oid": commit}, isCrossRepository=False))
            assert args[-1].startswith(f"repos/{slug}/pulls?") and "state=all" in args[-1] and not missing_commit
            if case == "moved_pr_updated" and "moved" not in args[-1]:
                return "[[]]"  # the dispatch branch has no pull request
            side, fork = {"repo": {"full_name": slug}}, {"repo": {"full_name": "someone/machinery"}}
            return json.dumps([[{"number": 7, "head": {"ref": branch, "sha": tip, **fork}, "base": side},
                                {"number": 8, "head": {"ref": branch, "sha": head, **side}, "base": {"ref": base, **side},
                                 "merged_at": when, "merge_commit_sha": commit, "state": "closed"}]])

        monkeypatch.setattr(git, "_gh", github)
    real_communicate = worker.communicate

    def running(*args, **kwargs):  # main waits on the running unit: the run is live, so grants are admitted
        if (case == "granted_during_run" or given) and not store.read(TASK).get("owned_path_grants"):
            with pytest.MonkeyPatch.context() as coordinator:
                coordinator.delenv(worker.ownership.TASK_ID_ENV, raising=False)
                store.grant_paths(TASK, store.read(TASK)["run_nonce"], ["placed.txt"] if given else list(GRANTED),
                                  "test grant", "test-ref", *given)
        return real_communicate(*args, **kwargs)

    monkeypatch.setattr(worker, "communicate", running)
    world.enable(("codex:workspace-write",))
    owned = "docs/" if case == "outside_owned_paths" else "placed.txt"
    if "old_base" in case:
        run_git(world.repo, *identity, "commit", "--allow-empty", "-qm", "Main moves on")
        run_git(remote, "fetch", "-q", str(world.repo), "HEAD:refs/heads/main")
        run_git(world.repo, "fetch", "-q", "origin")
    takeover = case in {"branch_deleted", "takeover_pushed"}
    if takeover:
        run_git(world.repo, *identity, "commit", "--allow-empty", "-qm", "Previous PR author")
        run_git(remote, "fetch", "-q", str(world.repo), "HEAD:refs/heads/pr-head")
    stacked = case.startswith("stacked_")
    if stacked:  # The reserved parent commit is not yet on main.
        run_git(world.repo, *identity, "commit", "--allow-empty", "-qm", "Stack parent")
        run_git(remote, "fetch", "-q", str(world.repo), "HEAD:refs/heads/parent")
        run_git(world.repo, "fetch", "-q", "origin")
        # The start asks GitHub whether the parent heads an open pull request, which needs --branch instead.
        monkeypatch.setattr("lu_machinery.review.record_cf_verdict._open_pr_number", lambda *_: None)
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base",
                                  "origin/parent" if stacked else "origin/main",
                                  "--owned-path", owned, *(["--branch", "pr-head"] if takeover else []))
    assert code == 0, output.err
    dispatched = store.read(TASK)
    if takeover:
        assert dispatched["publish_branch"] == "pr-head"
        assert dispatched["worktree_start_sha"] == run_git(remote, "rev-parse", "pr-head")
    branch, start = dispatched.get("publish_branch") or dispatched["worktree_branch"], dispatched["worktree_start_sha"]
    if case == "branch_deleted":  # cleanup deleted the PR branch meanwhile: main never recreates it
        run_git(remote, "branch", "-D", "pr-head")
    if case == "remote_moved":  # another writer pushed the task branch meanwhile: main never overwrites it
        run_git(world.repo, "-c", "user.name=Other", "-c", "user.email=other@example.invalid", "commit", "-q",
                "--allow-empty", "-m", "other work")
        run_git(remote, "fetch", "-q", str(world.repo), f"HEAD:refs/heads/{branch}")
    if case == "supervisor_dies_landing":  # recovery never promotes a result whose landing is unknown
        with pytest.raises(SupervisorDied):
            world.supervise()
        run = worker._open_placed_run(store.record_path(TASK), store.read(TASK))
        run.recover_after_supervisor_death()
        outcome = run.read()
        assert (outcome["status"], outcome["error"], outcome["landing"]["state"]) == (
            "crashed", "placement_landing_unknown", "unknown")
        assert outcome["result"]["state"] == "promoting" and not Path(store.read(TASK)["result_file"]).exists()
        assert run_git(world.repo, "ls-remote", str(remote), f"refs/heads/{branch}") == ""
        return
    if case == "artifact_directory_refused":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (world.tasks / f"{TASK}.artifacts").symlink_to(elsewhere, target_is_directory=True)
    if case == "stopped":
        # The authority must not push on behalf of a worker with an unread order.
        from lu_machinery.fleet_comms import authority

        monkeypatch.setattr(authority, "_load_roster", lambda: (frozenset({TASK}), True))
        with authority.AuthorityService(root=tmp_path / "plane") as service:
            service.publish_message(sender="owner", recipients=(TASK,), kind="stop", body="Stop landing")
    record = world.supervise()
    if case == "stopped":
        assert record["status"] == "failed" and "STOP_UNREAD" in record["error"]
        assert not pushes and not run_git(world.repo, "ls-remote", str(remote), f"refs/heads/{branch}")
        return
    if case.startswith("moved_pr"):
        assert run_git(world.repo, "ls-remote", str(remote), f"refs/heads/{branch}") == ""
        branch = "moved"
    advertised = run_git(world.repo, "ls-remote", str(remote), f"refs/heads/{branch}").split()
    if case == "moved_pr_outside":
        assert record["placement_landing_refusal"] == "outside_owned_paths: unowned.txt" and record["status"] == "failed"
        return
    if case == "moved_pr_differs":  # its tip is not the PR's head: no second branch, the bundle stays recoverable
        assert record["error"] == "placement_landing_refused:given_pr_differs" and not pushes and not advertised
        return
    if case == "moved_pr_old_base":  # the merged PR is the delivery; the tree stays at the start
        assert (record["status"], record["error"]) == ("done", None) and not pushes
        assert record["delivery_merge_sha"] == run_git(remote, "rev-parse", "main") and record["head_sha"] == start
        return
    if case == "moved_pr_stacked":
        assert record["placement_landing_refusal"] == "outside_owned_paths: own.txt" and record["status"] == "failed"
        return
    if case in {"moved_pr_old_base_open", "moved_pr_old_base_ahead"}:  # nothing proves that work delivered: the worker merges the base first
        assert record["error"] == "placement_landing_refused:not_descendant" and not pushes
        return
    if case == "moved_pr_unchanged":
        assert (record["status"], record["commits_ahead"]) == ("no_deliverable", 0) and not pushes
        return
    if case in {"opsec_refused", "artifact_directory_refused"}:
        assert (record["status"], record["error"]) == ("failed", "placement_landing_refused:opsec")
        assert not advertised and world.index.count(PEER) == 0
        # Defect class: settlement erased the only recoverable copy of a refused bundle on main.
        recovery = record["placement"]["recovery_bundle"]
        bundle = world.tasks / recovery["path"]
        if case == "artifact_directory_refused":
            assert recovery["error"] == "placement_artifact_store_unavailable"
            assert not list(elsewhere.iterdir())
        else:
            assert bundle.parent == world.tasks / f"{TASK}.artifacts"
            assert not worker._open_placed_run(store.record_path(TASK), store.read(TASK)).import_root.exists()
        assert store.digest(bundle.read_bytes()) == recovery["sha256"]
        recovery_repo = tmp_path / "recovery"
        run_git(tmp_path, "clone", "-q", str(world.repo), str(recovery_repo))
        run_git(recovery_repo, "fetch", "-q", str(bundle), "HEAD")
        assert run_git(recovery_repo, "log", "-1", "--format=%P %s", "FETCH_HEAD") == f"{start} Placed change"
        return
    if case == "pushed_then_deleted":  # the remote took the tip: never a refusal, and the attempt is named
        assert (record["status"], record["error"]) == ("failed", "placement_landing_unknown:remote_differs")
        attempted = record["placement_landing_unconfirmed"]
        assert attempted["ref"] == f"refs/heads/{branch}" and advertised == []
        assert run_git(remote, "log", "-1", "--format=%P %s", attempted["tip"]) == f"{start} Placed change"
        return
    if case in {"worker_pushed", "takeover_pushed", "worker_merged", "advanced_live", "advanced_squash", "advanced_merge",
                "advanced_live_merge", "stacked_live", "stacked_retargeted", "moved_pr", "moved_pr_merged",
                "moved_pr_updated"}:
        assert (record["status"], record["error"]) == ("done", None), record.get("placement_landing_refusal")
        assert not gated and not pushes
        (branch, tip), = published
        assert record["placement_landed_commit"] == record["head_sha"] == tip
        if case in {"advanced_live", "advanced_merge", "moved_pr", "moved_pr_merged", "moved_pr_updated"}:
            assert record["change_audit"]["actual"]["files"] == ["placed.txt"]
            assert not record["change_audit"]["unreported"]
        assert record["result_sha256"] == store.digest(Path(record["result_file"]).read_bytes())
        assert run_git(Path(record["worktree_path"]), "rev-parse", "HEAD") == tip
        if not merged:
            assert advertised == [tip, f"refs/heads/{branch}"] and record["push_state"] == "pushed"
        else:  # never recreated; the merged pull request is the delivery
            assert advertised == ([tip, f"refs/heads/{branch}"] if case == "advanced_live_merge" else [])
            assert record["delivery_pr"] == "agentic-machinery/machinery#8"
            assert record["delivery_merge_sha"] == run_git(remote, "rev-parse", "main")
            assert run_git(remote, "rev-parse", "main^{tree}") == run_git(remote, "rev-parse", tip + "^{tree}")
        return
    if case.endswith("_new_main") or case == "merged_then_start":
        assert not gated and not pushes and not advertised
        assert run_git(Path(record["worktree_path"]), "rev-parse", "HEAD") == start
        if case == "unmerged_on_new_main":
            assert (record["status"], record["error"]) == ("failed", "placement_landing_refused:publication_unverifiable")
            assert "delivery_merge_sha" not in record
            return
        assert (record["status"], record["error"]) == ("done", None)
        assert record["delivery_merge_sha"] == run_git(remote, "rev-parse", "main")
        assert Path(record["result_file"]).read_text() == "Placed write complete."
        assert record["change_audit"]["actual"]["files"] == ["placed.txt"] and not record["change_audit"]["unreported"]
        return
    landed = case in {"lands", "granted_during_run", "cancel_during_landing", "advanced_unpublished", "stacked_unpublished",
                      "report_missing", "own_work_after_given_pr"}
    if not landed:  # every refusal leaves nothing pushed and the task tree clean at its start head
        assert run_git(Path(record["worktree_path"]), "rev-parse", "HEAD") == start
        assert not run_git(Path(record["worktree_path"]), "status", "--porcelain") and not gated
        assert not pushes and not record["result_sha256"]
    if case.startswith("advanced_") and not landed and case not in {
        "advanced_outside", "advanced_merged_outside", "advanced_merge_edit",
    }:
        expected = {
            "advanced_lfs": "lfs_paths", "advanced_inherited_lfs": "lfs_paths", "advanced_unregistered": "origin",
            "advanced_wrong_head": "publication_unverifiable", "advanced_wrong_base": "publication_unverifiable",
            "advanced_lookup_error": "publication_unverifiable",
        }.get(case, "paths_unverifiable")
        assert (record["status"], record["error"]) == ("failed", f"placement_landing_refused:{expected}")
        assert not advertised
        return
    if case in {"remote_moved", "branch_deleted"}:
        assert (record["status"], record["error"]) == ("failed", "placement_landing_refused:remote_moved")
        assert advertised[:1] == ([] if case == "branch_deleted" else [run_git(world.repo, "rev-parse", "HEAD")])
        return
    if not landed:  # the pre-push owned-path check a worker's own push runs, before anything leaves
        assert (record["status"], record["error"]) == ("failed", "placement_landing_refused:outside_owned_paths")
        unowned = "placed.txt" if case == "outside_owned_paths" else "unowned.txt"
        assert record["placement_landing_refusal"] == f"outside_owned_paths: {unowned}"
        assert advertised == []
        return
    assert (record["status"], record["returncode"]) == ("done", 0), record.get("error")
    assert "recovery_bundle" not in record["placement"]
    if case in {"lands", "advanced_unpublished"}:
        assert record["change_audit"]["actual"]["files"] == ["placed.txt"]
    tip = record["placement_landed_commit"]
    assert advertised == [tip, f"refs/heads/{branch}"] and gated == [(f"refs/heads/{branch}", tip)]
    parent = run_git(remote, "rev-parse", "main") if case in {"advanced_unpublished", "own_work_after_given_pr"} else start
    assert run_git(world.repo, "log", "-1", "--format=%P", tip) == parent
    assert record["push_state"] == "pushed" and record["commits_ahead"] == (2 if case == "advanced_unpublished" else 1)
    assert too_late == (["cancel_too_late"] if case == "cancel_during_landing" else [])
    if case == "granted_during_run":
        assert [grant["owned_paths"] for grant in record["owned_path_grants"]] == [sorted(GRANTED)]
        assert run_git(remote, "diff", "--name-only", start, tip).split() == sorted([*GRANTED, "placed.txt"])
        assert not run_git(Path(record["worktree_path"]), "status", "--porcelain")
    assert Path(record["result_file"]).read_text() == "Placed write complete."
    assert record.get("changes_report_warning") == ("changes_report_missing_or_invalid" if case == "report_missing" else None)
    assert world.hands.provider_execs == 1 and world.index.count(PEER) == 0


def test_an_open_pr_next_to_a_merged_one_counts_without_its_earlier_holder(tmp_path, monkeypatch):
    """Defect class: a task that merged one PR and ends on a second is charged with what that one's holder reverted."""
    run_git(tmp_path, "init", "-q")
    who = ("-c", "user.name=Other", "-c", "user.email=other@example.invalid")

    def commit(name, message, *flags):
        (tmp_path / name).write_text(message)
        run_git(tmp_path, "add", name)
        run_git(tmp_path, *who, "commit", "-qm", message, *flags)
        return run_git(tmp_path, "rev-parse", "HEAD")

    start = commit("base.txt", "Base")
    commit("reverted.txt", "Holder edit")
    run_git(tmp_path, "rm", "-q", "reverted.txt")
    run_git(tmp_path, *who, "commit", "-qm", "Holder revert")
    taken = run_git(tmp_path, "rev-parse", "HEAD")
    tip = commit("fix.txt", f"Fix\n\nX-Agent: codex/{TASK}")

    @contextlib.contextmanager
    def remote(*_args):
        yield (lambda *args, strip=True, **_kwargs: git._verification_git(tmp_path, *args, strip=strip)), None

    monkeypatch.setattr(git, "_private_remote_git", remote)
    monkeypatch.setattr(git, "_advertised_default", lambda run: ("main", start))
    monkeypatch.setattr(git, "_ownership_fetch", lambda *args, **kwargs: None)
    record = {"task_id": TASK, "worktree_remote_url": "unused",
              "owned_path_grants": [{"pull_request": {"number": 9, "branch": "second", "head": taken}}]}
    assert set(git._supplemental_paths(record, tip, start, set())) - {""} == {"fix.txt"}


def test_a_brief_names_the_prs_a_write_task_may_take(world, local_origin, monkeypatch):
    """Defect class (#3414): the PR scope of a brief is lost at dispatch, or a worker gives one to its own child."""
    world.enable(("codex:workspace-write",))
    flags = ("--server", PEER, "--base", "origin/main", "--owned-path", "docs/")
    for refused, reason in (
        (("--mode", "read-only", "--pr-scope", "all"), "pr_scope_refused"),
        (("--mode", "workspace-write", "--pr-scope", "0"), "pr_scope_invalid"),
        (("--mode", "workspace-write", "--pr-scope", "All"), "pr_scope_invalid"),
    ):
        code, output = world.dispatch(*flags, *refused)
        assert code != 0 and reason in output.err
    with monkeypatch.context() as worker_env:
        worker_env.setenv(worker.ownership.TASK_ID_ENV, "some-worker")
        read = store.read
        for caller, value, reason in (
            (None, "all", "pr_scope_refused"), ({}, "all", "pr_scope_refused"),
            ({"orchestrator": {}}, "0", "pr_scope_invalid"),  # a coordinator's turn may give one, but only a valid one
        ):
            worker_env.setattr(store, "read", lambda task, *a, _row=caller, **k: _row if task == "some-worker" else read(task, *a, **k))
            code, output = world.dispatch(*flags, "--mode", "workspace-write", "--pr-scope", value)
            assert code != 0 and reason in output.err
    code, output = world.dispatch(*flags, "--mode", "workspace-write", "--pr-scope", "12", "--pr-scope", "12", "--pr-scope", "7")
    assert code == 0, output.err
    record = store.read(TASK)
    assert record["pr_scope"] == ["12", "7"] and "pr_scope" not in record["options"]


def test_placed_write_launch_runs_under_the_full_host_binding(tmp_path, monkeypatch):
    """Defect class: a placed write run inherited the read-only boundary's state-only binding and the task clone as
    its product, or no product at all, so the agent deployment, every hook and the provider's Sources lookup (read
    from the product) refused or crashed before the provider started."""
    from lu_machinery import host_context
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV, product_root
    from lu_machinery.dispatcher import providers
    from tests.conftest import HOST_BINDING_ENV_VARS
    from tests.host_context.conftest import build_host_layout

    binding = build_host_layout(tmp_path / "host")
    product = Path(binding.data["repos"]["public"])
    checkout = tmp_path / "checkout"
    run_git(tmp_path, "init", "-q", "-b", "main", str(checkout))
    run_git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q",
            "--allow-empty", "-m", "start")
    for name in HOST_BINDING_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LU_PYTHON", str(binding.python))
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(tmp_path / "launch" / ".host-state-projected.json"))
    monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, str(binding.file))
    monkeypatch.setenv(PRODUCT_ROOT_ENV, str(tmp_path / "task-clone"))
    deployed = []
    monkeypatch.setattr(git, "deploy_agent_extensions", lambda path, commit: deployed.append(
        (path, commit, os.environ.get(host_context.CONTEXT_ENV), os.environ.get(PRODUCT_ROOT_ENV))))
    start = worker._placed_write_start(checkout)
    assert start == run_git(checkout, "rev-parse", "HEAD")
    assert deployed == [(checkout, start, str(binding.file), str(product))]
    # The provider's own product lookups resolve the binding's product (the installed runtime has no implicit one).
    assert product_root() == product
    assert providers.load_product_sources_server("codex") is None  # this product declares no Sources server


@pytest.mark.parametrize("case", ["ready", "plain_git", "no_relay"])
def test_placed_write_launch_requires_the_push_scanner_and_the_relay(tmp_path, monkeypatch, case):
    """Defect class: a placed write worker started where its pushes skip the pre-push privacy scan (no agent git
    shim first on its PATH), or where its Fleet Comms messages and owned-path hook stay on the peer (no relay)."""
    shims = tmp_path / "runtime" / "agent_runtime" / "shims"
    plain = tmp_path / "bin"
    for directory in (shims, plain):
        directory.mkdir(parents=True)
        (directory / "git").write_text("#!/bin/sh\n")
        (directory / "git").chmod(0o755)
    path = os.pathsep.join(map(str, (plain, shims) if case == "plain_git" else (shims, plain)))
    if case == "no_relay":
        monkeypatch.delenv(peer_relay.RELAY_ENV, raising=False)
    else:
        monkeypatch.setenv(peer_relay.RELAY_ENV, "main-fleet")
    invocation = Invocation(["provider"], None, {"PATH": path}, None)
    checkout = tmp_path / "checkout"
    if case != "ready":
        code = "placement_write_push_guard_missing" if case == "plain_git" else "placement_write_relay_missing"
        with pytest.raises(placement.PlacementError, match=code):
            worker._placed_write_invocation(invocation, checkout)
        return
    env = worker._placed_write_invocation(invocation, checkout).env
    assert (env["PATH"], env[peer_relay.RELAY_ENV], env[worker.ownership.PLACED_WORKTREE_ENV]) == (
        path, "main-fleet", str(checkout))


def test_codex_turn_is_never_placed_on_a_peer(world, monkeypatch):
    """Normalizing a non-AGY turn to workspace-write must not enable peer placement."""
    world.enable(("codex:workspace-write",))
    monkeypatch.setattr(cli, "_orchestrator_entry", lambda *_a, **_k: {"stream": "epic:9"})
    code, output = world.dispatch("--server", PEER, "--mode", "orchestrator", "--base", "origin/main", "--dry-run",
                                  task="turn-placed")
    assert code == 2 and "placement_class_unsupported" in output.err, output.err
    assert not world.hands.hello_calls and not world.hands.audit


@pytest.mark.parametrize(("mode", "account"), [
    ("read-only", "a"), ("read-only", "b"), ("workspace-write", "a"), ("workspace-write", "b"), ("orchestrator", "b"),
])
def test_agy_peer_preserves_account_and_delivers(
    world, local_origin, account_b, tmp_path, monkeypatch, mode, account, dispatch_slice_probe,
):
    """Defect class: placement loses the ordered AGY deadline, account, inputs or artifacts."""
    from lu_machinery.agent_runtime import agy_accounts
    from lu_machinery.orchestration import dispatch_isolation
    from lu_machinery.orchestration.issue_stream_audit import load_registry

    turn = mode == "orchestrator"
    task = "turn-placed" if turn else TASK
    stream = f"epic:{load_registry()['curriculum-upgrade'][0]}"
    releases = []
    if turn:
        # Simulate the external Monitor and scope. Admission, wire, peer launcher and settlement run for real.
        dispatch_slice_probe["ready"] = True
        monkeypatch.setattr(cli, "_orchestrator_entry", lambda *_a, **_k: {"stream": stream})
        monkeypatch.setattr(cli.host_admission, "claim_turn", lambda *_a, **_k: {"lease": {"stream_id": stream}})
        monkeypatch.setattr(cli.host_admission, "turn_launch_refusal", lambda *_: None)
        monkeypatch.setattr(cli.host_admission, "turn_start_deadline", lambda *_: 1e15)
        monkeypatch.setattr(cli.host_admission, "release_turn", lambda _, **kw: releases.append(kw))
        monkeypatch.setattr(store, "verify_handoff_note", lambda *_: None)
        monkeypatch.setattr(worker, "_turn_tree_unproven", lambda _: False)
        monkeypatch.setattr(worker, "_provider_alive", lambda _: False)
        (tmp_path / "memory.max").write_text(str(worker.admission.worker_memory_cap_bytes("orchestrator")))
        (tmp_path / "memory.swap.max").write_text("0")
        monkeypatch.setattr(dispatch_isolation, "own_cgroup_path", lambda: tmp_path)
        spawn = worker.admission.spawn_supervisor
        monkeypatch.setattr(worker.admission, "spawn_supervisor", lambda *a, **kw: (
            spawn(*a, **kw)[0], {"launch_mode": "scope"}))

    remote = local_origin
    monkeypatch.setattr(git, "_require_public_push", lambda *_: None)  # disposable local bare repository
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir()
    login = account_b.parent.joinpath(*agy_accounts.LOGIN_PARTS)
    login.parent.mkdir(parents=True)
    login.write_bytes(b"fixture-login-a")
    login.chmod(0o600)
    tools = tmp_path / "agent_runtime" / "shims"
    tools.mkdir(parents=True)
    (tools / "git").write_text(f'#!/bin/sh\nexec {shlex.quote(shutil.which("git"))} "$@"\n')
    (tools / "git").chmod(0o700)
    # The fake CLI runs under the real launchers and checks the account and workspace it sees.
    provider = tools / "agy"
    provider.write_text(f"""#!/bin/sh
set -eu
case " $* " in
    *" --print-timeout {"660s" if turn else "21660s"} "*) ;;
    *) echo "wrong AGY deadline: $*" >&2; exit 1 ;;
esac
test "$(cat "$HOME/.gemini/antigravity-cli/antigravity-oauth-token")" = fixture-login-{account}
request=$(cat)
echo "$request" | grep -q 'Review this public checkout'
echo "$request" | grep -Fq "$LU_TASKS_DIR"
test "$(cat "$LU_TASKS_DIR/{task}.inputs/nested/file")" = staged
test ! -e "$LU_TASKS_DIR/other.inputs"
if [ "{mode}" = read-only ]; then
    test ! -e "$LU_TASKS_DIR/task.json"
    test -z "${{LU_FLEET_COMMS_RELAY:-}}"
    echo "proof-{account}" > "$LU_TASKS_DIR/{task}.artifacts/report"
    if touch "$LU_TASKS_DIR/{task}.inputs/new"; then exit 1; fi
    if echo changed > "$LU_TASKS_DIR/{task}.inputs/nested/file"; then exit 1; fi
    test "$(cat /agy-inputs/0)" = first
    test "$(cat /agy-inputs/1)" = second
    if echo changed > /agy-inputs/0; then exit 1; fi
    if touch forbidden; then exit 1; fi
elif [ "{mode}" = orchestrator ]; then
    test "$LU_INBOX_WORKER" = "{task}-$(cat "{tmp_path}/nonce")"
    test "$SESSION_EPIC" = curriculum-upgrade
    test -n "$LU_PLACED_WORKTREE"
    test "$LU_FLEET_COMMS_RELAY" = fixture
    case "${{LU_AGY_REVIEW_BROKER:-}}" in ""|*/agy-slots-*/broker.sock) ;; *) exit 1 ;; esac
else
    grep -q 'example.py' "$LU_TASKS_DIR/task.json"
    echo committed > example.py
    git add example.py
    git -c user.name=Peer -c user.email=peer@example.invalid commit -qm "Fixture

X-Agent: agy/{task}"
fi
echo '{{"event":"init","model":"gemini-4-neon-high"}}'
printf '%s\\n' '{{"event":"result","result":{{"status":"SUCCESS","response":"Placed response.\\nchanges: \\"none\\""}}}}'
""")
    provider.chmod(0o700)

    def launch(h, n):
        run = world.hands.runs[h]
        blobs = {name: bytes(item[2]) for name, item in run.puts.items()}
        assert str(tmp_path).encode() not in blobs["spec"]
        assert all(b"fixture-login-" not in data for data in blobs.values())
        peer = world.tasks.parent.parent / "hands"
        run_root = peer / "runs" / h
        checkout, out = run_root / "checkout", run_root / "launches" / str(n) / "out"
        out.mkdir(parents=True)
        run_git(world.repo, "worktree", "add", "-b", "peer", str(checkout), "HEAD")
        if turn:
            (tmp_path / "nonce").write_text(run.nonce)
            spec_doc = json.loads(blobs["spec"])
            assert spec_doc["orchestrator"] == {"stream": stream}
            assert "orchestrator_run_nonce" not in spec_doc["options"]
            assert worker._placement_released(store.read(task)) is False
            for change in ({"agy_account": "a"}, {"mode": "read-only"}, {"model": "other"},
                           {"orchestrator": {"stream": "bad"}}, {"orchestrator": {"stream": stream, "extra": 1}},
                           {"owned_paths": ["example.py"]}, {"hard_timeout": 0},
                           {"options": {**spec_doc["options"], "orchestrator_run_nonce": "a" * 32}}):
                with pytest.raises(placement.PlacementError, match="placement_request_invalid"):
                    placement.validate_request({**blobs, "spec": json.dumps({**spec_doc, **change}).encode()},
                                               task, run.nonce)

        def provider_ended():  # the peer hands no input to such a run, also while it still saves the outputs (#3472 F1)
            assert json.loads((out / ".task" / "task.json").read_text())["settling_at"]

        export = placement.export_artifacts
        with monkeypatch.context() as unit:
            if host_context.CONTEXT_ENV in os.environ:
                unit.setenv(host_context.CONTEXT_ENV, os.environ[host_context.CONTEXT_ENV])
            unit.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
            unit.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))
            unit.setenv(peer_relay.RELAY_ENV, "fixture")
            unit.setenv(worker.ownership.TASK_ID_ENV, task)
            unit.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(peer))
            unit.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, "")
            unit.setattr(worker.runtime_context, "build", world.build)
            unit.setattr(worker.os, "umask", lambda _: 0o077)
            unit.setattr(placement, "export_artifacts", lambda *args: (provider_ended(), export(*args))[1])
            code = worker.run_placed_provider(task_id=task, run_nonce=run.nonce, launch_number=n,
                                              worktree=checkout, run_dir=out, peer_state=peer, blobs=blobs)
        if code != 0:
            pytest.fail((out / "stderr").read_text())
        provider_ended()
        if turn:
            assert not (out / placement.COMMITS_BLOB).exists()
            with monkeypatch.context() as caller:
                caller.setenv(worker.ownership.TASK_ID_ENV, task)
                store.record_handoff_receipt(task, run.nonce, stream, "C-123")
        return placement.FakeProvider({p.name: p.read_bytes() for p in out.iterdir() if p.is_file()})

    world.hands.provider = launch
    staged = world.tasks / f"{task}.inputs" / "nested"
    staged.mkdir(parents=True)
    (staged / "file").write_text("staged")
    (world.tasks / "other.inputs").mkdir()
    if mode == "read-only":
        world.bind_state()
    world.enable(("agy:workspace-write" if turn else f"agy:{mode}",))
    extra = ["--hard-timeout", "600" if turn else "21600"]
    if mode == "workspace-write":
        extra.extend(("--owned-path", "example.py"))
    if mode == "read-only":
        for name in ("first", "second"):
            (tmp_path / name).write_text(name)
            extra.extend(("--input", str(tmp_path / name)))
    code, output = world.dispatch("--agent", "agy", "--model", "gemini-4-neon-high", "--agy-account", account,
                                  "--server", PEER, "--mode", mode, "--base", "origin/main", *extra, task=task)
    assert code == 0, output.err
    record = world.supervise(task)
    assert (record["server"], record["status"], record["agy_account"]) == (PEER, "done", account), record["error"]
    assert Path(record["result_file"]).read_text() == "Placed response."
    if mode == "read-only":
        assert (world.tasks / f"{task}.artifacts/report").read_text() == f"proof-{account}\n"
        assert record["write_boundary"]["agy_account"] == account
        assert record["write_boundary"]["canary_passed"] is True
        print("placed test_slots", record["write_boundary"]["test_slots"])
        assert [item["mount"] for item in record["write_boundary"]["inputs"]] == ["/agy-inputs/0", "/agy-inputs/1"]
    elif turn:
        assert record[store.HANDOFF_RECEIPT_KEY]["handoff_ref"] == "C-123"
        assert world.index.count(PEER) == 0
        assert releases == [{"task_id": task, "run_nonce": record["run_nonce"], "stream": stream}]
    else:
        assert run_git(remote, "show", f'{record["worktree_branch"]}:example.py') == "committed"


def test_agy_placement_rejects_changed_or_misaddressed_inputs(world, tmp_path, account_b):
    """Defect class: modified files, foreign mounts or account selectors survive transfer."""
    world.enable(("agy:read-only",))
    source = tmp_path / "packet"
    source.write_bytes(b"fixture")
    code, output = world.dispatch("--agent", "agy", "--model", "gemini-4-neon-high", "--agy-account", "b",
                                  "--server", PEER, "--input", str(source))
    assert code == 0, output.err
    record = store.read(TASK)
    spec = worker._spec(record, {})
    blobs = placement.launch_blobs(spec, record)
    request = json.loads(blobs["spec"])
    (proof,) = request["agy_inputs"]
    for change in ({"agy_account": None}, {"agy_account": "unknown"}, {"agent": "codex"},
                   {"mode": "workspace-write"}, {"agy_inputs": [{**proof, "mount": "/tmp/elsewhere"}]},
                   {"agy_inputs": [proof] * (worker.agy_sandbox.MAX_INPUTS + 1)},
                   {"options": {**request["options"], "inputs": spec.options["inputs"]}},
                   {"options": {**request["options"], "data_class": "private-code"}}):
        with pytest.raises(placement.PlacementError, match="placement_request_invalid"):
            placement.validate_request({**blobs, "spec": json.dumps({**request, **change}).encode()},
                                       TASK, record["run_nonce"])
    for changed in ({**blobs, "agy-input-0": b"changed"}, {**blobs, "extra": b"x"},
                    {name: data for name, data in blobs.items() if name != "agy-input-0"}):
        with pytest.raises(placement.PlacementError, match="placement_request_invalid"):
            placement.validate_request(changed, TASK, record["run_nonce"])
    source.write_bytes(b"changed")
    settled = world.supervise()
    assert (settled["status"], settled["error"]) == ("failed", "placement_agy_inputs_invalid")
    assert not world.hands.provider_execs


@pytest.mark.parametrize("case", ["wrong-account", "wrong-inputs", "wrong-model", "schema", "schema-oom", "valid",
                                  "report-missing", "report-malformed"])
def test_agy_placement_requires_matching_receipt_model_and_structured_result(world, account_b, case):
    """Defect class: the peer reply bypasses AGY account, input, model or structured review checks (or OOM relabels a schema rejection).
    The strict report half of the envelope once failed a valid review before its payload was read."""
    def launch(h, n):
        run = world.hands.runs[h]
        receipt = {"schema": 1, "task_id": TASK, "mode": "read-only", "status": "ran", "canary": {"passed": True},
                   "import": {"status": "unchanged"}, "launch_id": f"{TASK}:{run.nonce}:{n}",
                   "agy_account": "a" if case == "wrong-account" else "b", "inputs": [{}] if case == "wrong-inputs" else []}
        model = "claude-opus-5-5-high" if case == "wrong-model" else "gemini-4-neon-high"
        payload = {"schema_version": "code-review-findings.v1"}
        if case not in {"schema", "schema-oom"}:
            payload.update(overall={"correctness": "correct", "confidence": 0.9, "explanation": "Approved.",
                                    "review_complete": True}, findings=[])
        result = {"status": "SUCCESS", "response": "ignore this text", "structured_output": {"payload": payload, "changes": "none"}}
        if case == "report-missing":
            del result["structured_output"]["changes"]
        elif case == "report-malformed":
            result["structured_output"]["changes"] = {"files": ["a"]}
        stream = json.dumps({"event": "init", "model": model}) + "\n" + json.dumps({"event": "result", "result": result})
        memory = (
            {"oom_kill": 1, "memory_peak_bytes": 7_500_000_000, "memory_max_bytes": 8 * 1024**3}
            if case == "schema-oom"
            else None
        )
        return placement.FakeProvider(
            {"stdout": stream.encode(), "stderr": b"", "receipt": json.dumps(receipt).encode()},
            memory=memory,
        )

    world.hands.provider = launch
    world.enable(("agy:read-only",))
    code, output = world.dispatch("--agent", "agy", "--model", "gemini-4-neon-high", "--agy-account", "b",
                                  "--server", PEER, "--require-review-verdict", "--review-profile", "infra")
    assert code == 0, output.err
    record = world.supervise()
    if case in {"valid", "report-missing", "report-malformed"}:
        assert record["status"] == "done", record["error"]
        assert json.loads(Path(record["result_file"]).read_text())["overall"]["review_complete"] is True
        assert ("changes_report_warning" in record) is (case != "valid")
    else:
        assert record["status"] == "failed"
        assert not Path(record["result_file"]).exists()
        if case in {"wrong-account", "wrong-inputs"}:
            assert record["error"] == "placement_import_refused:receipt"
        else:
            assert record["error"] == "review_structured_reply_invalid"
            expected = "agy_model_identity_unverified" if case == "wrong-model" else "does not match schema"
            assert expected in record["schema_rejection_detail"]
            if case == "schema-oom":
                assert "kill_reason" not in record
                assert record["worker_memory_oom"]["oom_kill_count"] == 1
                assert record["worker_memory_warning"].startswith("worker_memory_cap_oom:")


def test_agy_peer_refuses_unavailable_login_and_does_not_substitute_the_default(account_b, tmp_path):
    """Defect class: a missing peer binding falls back to another login or a writable host credential."""
    from lu_machinery.agent_runtime import agy_accounts

    boundary = write_boundary._Boundary(SimpleNamespace(worktree=tmp_path, scratch=tmp_path, mode="read-only",
                                                       credential=[]), {})
    account_b.joinpath(*agy_accounts.LOGIN_PARTS).unlink()
    login = account_b.parent.joinpath(*agy_accounts.LOGIN_PARTS)
    login.parent.mkdir(parents=True)
    login.write_bytes(b"fixture-login-a")
    with pytest.raises(write_boundary.Refused, match="placement_agy_login_unavailable"):
        boundary._placed_agy({"agy_account": "b"}, tmp_path / "private", [])
    with pytest.raises(write_boundary.Refused, match="placement_agy_account_invalid"):
        boundary._placed_agy({}, tmp_path / "private", [])
    assert not (tmp_path / "private").exists()


@pytest.mark.parametrize(("mode", "ceiling", "expected_gib"), [
    ("read-only", None, 4),
    ("workspace-write", None, 6),
    ("workspace-write", "2.5", 2.5),
    (None, None, 4),
])
def test_peer_hands_serve_emits_memory_cap_properties_and_seals_cgroup_memory(
    tmp_path, monkeypatch, mode, ceiling, expected_gib
):
    """Defect class: peer systemd-run launch omits per-worker memory cap properties or seal drops OOM/peak evidence."""
    from lu_machinery.dispatcher import hands_serve as hs
    from tests.dispatcher.test_hands_ssh import PeerHost

    peer = PeerHost(tmp_path / f"peer-{mode}", monkeypatch)
    spec_doc = {"version": 1, "task_id": "cto-test-run", "mode": mode}
    if ceiling is not None:
        monkeypatch.setenv("DISPATCH_WORKER_MEM_CAP_WORKSPACE_WRITE_GIB", ceiling)
    spec = json.dumps(spec_doc).encode() if mode is not None else b"{"
    started = peer.launch(1, inputs={"spec": spec})
    assert started["ok"], started

    expected_bytes = int(expected_gib * 1024**3)
    systemd_run_calls = [call for call in peer.calls() if call[0] == "systemd-run"]
    assert len(systemd_run_calls) == 1
    argv = systemd_run_calls[0]
    assert f"--property=MemoryHigh={expected_bytes}" in argv
    assert f"--property=MemoryMax={expected_bytes}" in argv
    assert "--property=MemorySwapMax=0" in argv
    assert "--property=OOMPolicy=continue" in argv

    # Seed the fake cgroup directory with memory.events and memory.peak before main exits and seals.
    h = placement.run_hash("cto-test-run", "0123456789abcdef0123456789abcdef")
    gate = json.loads((peer.host.launch_dir(h, 1) / "gate.json").read_text(encoding="utf-8"))
    cg_dir = peer.cgroups / gate["cgroup"].lstrip("/")
    cg_dir.mkdir(parents=True, exist_ok=True)
    (cg_dir / "memory.max").write_text(f"{expected_bytes}\n", encoding="ascii")
    (cg_dir / "memory.swap.max").write_text("0\n", encoding="ascii")
    (cg_dir / "memory.peak").write_text("734003200\n", encoding="ascii")
    (cg_dir / "memory.events").write_text("low 0\nhigh 1\nmax 1\noom 1\noom_kill 2\n", encoding="ascii")

    # Prevent fake systemd from deleting the populated cgroup before seal runs (and seal reads it before rmdir).
    (peer.systemd / "hold-cgroup").touch()
    peer.main_exits(1, 0)
    seal = json.loads((peer.host.launch_dir(h, 1) / "seal").read_text(encoding="utf-8"))
    assert seal["memory"] == {
        "oom_kill": 2,
        "memory_peak_bytes": 734003200,
        "memory_max_bytes": expected_bytes,
    }
    assert isinstance(hs._UNIT_SELF, str)


@pytest.mark.parametrize("provider_succeeded", [False, True], ids=["peer-oom-failed", "peer-oom-succeeded"])
def test_placed_settlement_attributes_peer_oom_on_failure_and_warns_on_success(world, provider_succeeded):
    """Defect class: placed peer seal OOM kill is dropped on failure or breaks status on provider success."""
    cap_bytes = 8 * 1024**3
    peak_bytes = 8_500_000_000

    def launch(h, n):
        run = world.hands.runs[h]
        receipt = {
            "schema": 1, "task_id": TASK, "mode": "read-only", "status": "ran",
            "canary": {"passed": True}, "import": {"status": "unchanged"},
            "launch_id": f"{TASK}:{run.nonce}:{n}",
        }
        mem = {"oom_kill": 1, "memory_peak_bytes": peak_bytes, "memory_max_bytes": cap_bytes}
        if provider_succeeded:
            return placement.FakeProvider(
                {
                    "stdout": b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":2}}\n',
                    "stderr": b"",
                    "final": b'Completed despite child OOM.\nchanges: "none"',
                    "receipt": json.dumps(receipt).encode(),
                },
                exit_status=0,
                memory=mem,
            )
        return placement.FakeProvider(
            {"stdout": b"", "stderr": b"killed\n", "receipt": json.dumps(receipt).encode()},
            exit_status=-9,
            memory=mem,
        )

    world.hands.provider = launch
    world.enable(("codex:read-only",))
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    record = world.supervise()
    assert record["placement"]["memory"] == {
        "oom_kill": 1,
        "memory_peak_bytes": peak_bytes,
        "memory_max_bytes": cap_bytes,
    }
    assert record["worker_memory_peak_bytes"] == peak_bytes
    assert record["worker_memory_oom"] == {
        "oom_kill_count": 1,
        "cap_bytes": cap_bytes,
        "peak_bytes": peak_bytes,
    }
    if provider_succeeded:
        assert record["status"] == "done"
        assert record["error"] is None
        assert record["worker_memory_warning"].startswith("worker_memory_cap_oom:")
    else:
        assert record["status"] == "failed"
        assert record["kill_reason"] == "worker_memory_cap_oom"
        assert record["error"].startswith("worker_memory_cap_oom:")
        assert str(cap_bytes) in record["error"]
        assert str(peak_bytes) in record["error"]


def test_peer_hello_without_pressure_marks_peer_ineligible_while_main_stays_usable(
    world, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: peer hello omitting pressure fields or reporting high pressure either places on peer or blocks main (#2960)."""
    world.enable(("codex:read-only",), weight="prefer")
    # Legacy peer hello without pressure fields -> peer marked pressure_unknown, auto-placement falls back cleanly to main.
    legacy_hello = {
        "protocol_version": 1, "wheel_sha256": WHEEL, "boot_id": "test-boot",
        "available_memory_bytes": 12 * 1024**3, "available_cpu": 4,
        "ops_slice_memory_bytes": 0, "runner_slice_memory_bytes": 8, **RUNS_EVERYTHING, "repositories": [ORIGIN],
    }
    monkeypatch.setattr(world.hands, "hello", lambda: legacy_hello)
    code, output = world.dispatch()
    assert code == 0, output.err
    rec = store.read(TASK)
    assert rec is not None
    assert rec["placement"]["server"] == placement.MAIN
    assert rec["placement"]["refused"][PEER] == "pressure_unknown"

    # Explicit --server peer must refuse with pressure_unknown.
    code_explicit, out_explicit = world.dispatch("--task-id", "explicit-peer", "--server", PEER)
    assert code_explicit == 2 and "pressure_unknown" in out_explicit.err

    # Peer above memory PSI threshold refuses explicit --server with memory_pressure_high.
    hot_hello = {
        **legacy_hello,
        "memory_psi_some_avg10": 20.01, "memory_psi_some_avg60": 5.0,
        "memory_psi_some_avg300": 1.0, "memory_psi_some_total": 100, "memory_psi_age_s": 0.0,
    }
    monkeypatch.setattr(world.hands, "hello", lambda: hot_hello)
    code_hot, out_hot = world.dispatch("--task-id", "hot-peer", "--server", PEER)
    assert code_hot == 2 and "memory_pressure_high" in out_hot.err


def test_fill_server2_first_default_placement_and_main_pinning(
    world, local_origin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: eligible public work with no --server picks main over an eligible peer, or fails to pin main-only work (#2960)."""
    world.enable(("codex:read-only", "codex:workspace-write"), weight="normal")

    # 1) Eligible public read-only and workspace-write work with no --server flag selects PEER first.
    code_ro, out_ro = world.dispatch("--task-id", "pub-ro", "--dry-run")
    assert code_ro == 0, out_ro.err
    plan_ro = json.loads(out_ro.out)
    assert plan_ro["server"] == PEER and plan_ro["placement"]["reason"] == "peer preferred"

    code_rw, out_rw = world.dispatch("--task-id", "pub-rw", "--mode", "workspace-write", "--base", "origin/main", "--dry-run")
    assert code_rw == 0, out_rw.err
    plan_rw = json.loads(out_rw.out)
    assert plan_rw["server"] == PEER and plan_rw["placement"]["reason"] == "peer preferred"

    # 2) When PEER has no memory headroom, automatic placement falls back cleanly to main.
    world.hands.capabilities = {"available_memory_bytes": 6 * 1024**3}
    code_full, out_full = world.dispatch("--task-id", "peer-full", "--dry-run")
    assert code_full == 0, out_full.err
    plan_full = json.loads(out_full.out)
    assert plan_full["server"] == placement.MAIN and plan_full["placement"]["refused"] == {PEER: "does_not_fit"}
    world.hands.capabilities = {}

    # 3) When PEER is unreachable, automatic placement falls back cleanly to main.
    with monkeypatch.context() as down:
        down.setattr(world.hands, "hello", lambda: (_ for _ in ()).throw(placement.HandsUnreachable("down")))
        code_down, out_down = world.dispatch("--task-id", "peer-down", "--dry-run")
        assert code_down == 0, out_down.err
        plan_down = json.loads(out_down.out)
        assert plan_down["server"] == placement.MAIN and plan_down["placement"]["refused"] == {PEER: "snapshot_missing"}

    # 4) Main-only pinning stays intact: --branch/--pr write takeovers and Ukrainian-without-Sources.
    run_git(local_origin, "branch", "topic-pin", "main")
    for task_name, extra in (
        ("pin-branch", ("--mode", "workspace-write", "--base", "origin/main", "--branch", "topic-pin")),
        ("pin-pr", ("--mode", "workspace-write", "--base", "origin/main", "--pr", "99")),
    ):
        code_pin, out_pin = world.dispatch("--task-id", task_name, *extra, "--dry-run")
        assert code_pin == 0, out_pin.err
        assert json.loads(out_pin.out)["server"] == placement.MAIN

    # Ukrainian work when PEER has sources_available=False stays pinned to main.
    no_sources_hello = {**world.hands.hello(), "sources_available": False}
    with monkeypatch.context() as no_src:
        no_src.setattr(world.hands, "hello", lambda: no_sources_hello)
        code_uk, out_uk = world.dispatch("--task-id", "pin-uk", "--review-profile", "ukrainian", "--dry-run")
        assert code_uk == 0, out_uk.err
        plan_uk = json.loads(out_uk.out)
        assert plan_uk["server"] == placement.MAIN and plan_uk["placement"]["refused"] == {PEER: "sources_unavailable"}

    # A private repository is not pinned to main (#3162).
    world.metadata["visibility"] = "private"
    world.metadata["private"] = True
    code_priv, out_priv = world.dispatch("--task-id", "private-fill", "--dry-run")
    assert code_priv == 0, out_priv.err
    assert json.loads(out_priv.out)["server"] == PEER


def test_peer_memory_floor_admits_until_floor_and_falls_back_to_main(
    world, local_origin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: peer placement ignores min_mem_available_gib floor and over-admits peer RAM (#2960)."""
    gib = 1024**3
    world.enable(("codex:workspace-write",), weight="normal")
    base_hello = world.hands.hello()

    # Peer has runner_reserve_bytes=1 GiB, min_mem_available_gib=4.0 GiB, and class memory=2 GiB.
    # Admits onto PEER as available memory steps down to exact reserve + floor + class (1 + 4 + 2 = 7.0 GiB).
    for avail_gib in (12.0, 10.0, 8.0, 7.0):
        monkeypatch.setattr(world.hands, "hello", lambda g=avail_gib: {**base_hello, "available_memory_bytes": int(g * gib)})
        code, output = world.dispatch("--task-id", f"load-{int(avail_gib)}", "--mode", "workspace-write", "--base", "origin/main", "--dry-run")
        assert code == 0, output.err
        plan = json.loads(output.out)
        assert plan["server"] == PEER, (avail_gib, plan)

    # Above 4.0 GiB floor (free_memory = 6.5 - 1.0 = 5.5 GiB) but headroom below 2.0 GiB class reserve -> does_not_fit.
    monkeypatch.setattr(world.hands, "hello", lambda: {**base_hello, "available_memory_bytes": int(6.5 * gib)})
    code_tight, out_tight = world.dispatch("--task-id", "load-tight", "--mode", "workspace-write", "--base", "origin/main", "--dry-run")
    assert code_tight == 0, out_tight.err
    plan_tight = json.loads(out_tight.out)
    assert plan_tight["server"] == placement.MAIN
    assert plan_tight["placement"]["refused"] == {PEER: "does_not_fit"}

    # Below the 4.0 GiB real-free-memory floor (free_memory = 4.9 - 1.0 = 3.9 GiB) -> below_memory_floor.
    monkeypatch.setattr(world.hands, "hello", lambda: {**base_hello, "available_memory_bytes": int(4.9 * gib)})
    code_floor, out_floor = world.dispatch("--task-id", "load-floor", "--mode", "workspace-write", "--base", "origin/main", "--dry-run")
    assert code_floor == 0, out_floor.err
    plan_floor = json.loads(out_floor.out)
    assert plan_floor["server"] == placement.MAIN
    assert plan_floor["placement"]["refused"] == {PEER: "below_memory_floor"}

    code_exp, out_exp = world.dispatch("--task-id", "load-floor-exp", "--server", PEER, "--mode", "workspace-write", "--base", "origin/main", "--dry-run")
    assert code_exp == 2 and "below_memory_floor" in out_exp.err




@pytest.mark.parametrize("explicit", [True, False])
def test_neon_b_public_turn_can_use_peer_without_moving_other_turns(
    world, account_b, local_origin, monkeypatch, dispatch_slice_probe, explicit,
):
    """Normalizing a turn to a writer must neither veto b's peer nor enable unapproved accounts."""
    from lu_machinery.orchestration.issue_stream_audit import load_registry

    stream = f"epic:{load_registry()['curriculum-upgrade'][0]}"
    world.enable(("agy:workspace-write",), weight="normal")
    dispatch_slice_probe["ready"] = True
    monkeypatch.setattr(cli, "_orchestrator_entry", lambda *_a, **_k: {"stream": stream})
    monkeypatch.setattr(cli.host_admission, "turn_lease_probe", lambda *_: None)
    args = ("--agent", "agy", "--model", "gemini-4-neon-high", "--mode", "orchestrator",
            "--base", "origin/main", "--hard-timeout", "600", "--dry-run")
    target = ("--server", PEER) if explicit else ()
    code, output = world.dispatch(*args, "--agy-account", "a", *target, task="turn-placed")
    if explicit:
        assert code == 2 and "placement_class_unsupported" in output.err, output.err
    else:
        assert code == 0 and json.loads(output.out)["server"] == "main", output.err
    code, output = world.dispatch(*args, "--agy-account", "b", *target, task="turn-placed")
    assert code == 0, output.err
    plan = json.loads(output.out)
    assert (plan["server"], plan["agy_account"], plan["orchestrator"]) == (PEER, "b", {"stream": stream})
    assert not store.record_path("turn-placed").exists()


@pytest.mark.parametrize("committed", [True, False])
def test_peer_turn_cannot_export_commits_or_hide_dirty_work(world, tmp_path, committed):
    """A clean main checkout alone cannot prove a coordinator left the peer worktree unchanged."""
    start = run_git(world.repo, "rev-parse", "HEAD")
    (world.repo / "changed").write_text("product")
    if committed:
        run_git(world.repo, "add", "changed")
        run_git(world.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "change")
    with pytest.raises(placement.PlacementError, match="orchestrator_product_write"):
        worker._finish_placed_write({"orchestrator": {"stream": "epic:9"}}, world.repo, start, tmp_path)
    assert not (tmp_path / placement.COMMITS_BLOB).exists()


def test_main_refuses_bundle_even_with_valid_turn_response(tmp_path):
    """An injected commit bundle must never reach the writer landing path for a coordinator."""
    failure = []
    output = (b'{"event":"init","model":"gemini-4-neon-high"}\n'
              b'{"event":"result","result":{"status":"SUCCESS","response":"OK"}}\n')
    files = {"stdout": output, placement.COMMITS_BLOB: b"bundle"}
    run = SimpleNamespace(imported_output=lambda n, name: files.get(name), fail=failure.append)
    spec = TaskSpec("turn-test", "agy", "gemini-4-neon-high", "high", "workspace-write", tmp_path,
                    tmp_path / "prompt", tmp_path / "final", agy_account="b")
    worker._settle_placed_provider(run, spec, {"orchestrator": {"stream": "epic:9"}},
                                   SimpleNamespace(n=1, returncode=0), tmp_path / "stdout", tmp_path / "stderr", None)
    assert failure == ["orchestrator_product_write"]


def test_placed_no_deliverable_settlements_always_record_settle_cause(tmp_path, monkeypatch):
    """Defect class: placed no_deliverable settlements (missing commits bundle, empty provider response, or crash
    recovery projection) omit no_deliverable_reason, causing settlement_cause_not_recorded unknowns in telemetry."""
    from lu_machinery.api import telemetry_router
    from lu_machinery.telemetry import emit as telemetry_emit
    from lu_machinery.telemetry import query as telemetry_query
    from tests.telemetry import heldout_fixtures as telemetry_fixtures

    # 1. Placed workspace-write run with no commits bundle abandons with placement_commits_missing.
    abandoned: list[tuple[str, str | None]] = []
    output = (b'{"event":"init","model":"gemini-4-neon-high"}\n'
              b'{"event":"result","result":{"status":"SUCCESS","response":"Done.\\nchanges: \\"none\\""}}\n')
    run_missing_commits = SimpleNamespace(
        imported_output=lambda n, name: output if name == "stdout" else None,
        abandon=lambda status, error: abandoned.append((status, error)),
        fail=lambda error: abandoned.append(("failed", error)),
        read=lambda: {"launches": {"1": {}}},
    )
    spec = TaskSpec("placed-no-commits", "agy", "gemini-4-neon-high", "high", "workspace-write", tmp_path,
                    tmp_path / "prompt", tmp_path / "final", agy_account="b")
    monkeypatch.setattr(store, "replace", lambda *_a, **_kw: None)
    rec_commits = {"task_id": "placed-no-commits", "run_nonce": "a" * 32, "repo": "pub", "mode": "workspace-write",
                   "placement": {"server": PEER}}
    worker._settle_placed_provider(run_missing_commits, spec, rec_commits,
                                   SimpleNamespace(n=1, returncode=0), tmp_path / "s1.out", tmp_path / "s1.err", None)
    assert abandoned == [("no_deliverable", "placement_commits_missing")]
    worker._project_placement(rec_commits, {"status": abandoned[0][0], "error": abandoned[0][1]})
    assert rec_commits["no_deliverable_reason"] == "placement_commits_missing"
    ev_commits = telemetry_emit.settlement_event(rec_commits, repos=telemetry_fixtures.REPOS)
    assert ev_commits["settle_cause"] == "placement_commits_missing"
    assert telemetry_query._outcome(ev_commits) == "failed"
    assert telemetry_query._unknown_reason(ev_commits) is None

    # 2. Placed run whose stripped final response is empty records missing_final_message.
    abandoned.clear()
    empty_output = (b'{"event":"init","model":"gemini-4-neon-high"}\n'
                    b'{"event":"result","result":{"status":"SUCCESS","response":" \\nchanges: \\"none\\""}}\n')
    run_empty = SimpleNamespace(
        imported_output=lambda n, name: empty_output if name == "stdout" else None,
        abandon=lambda status, error: abandoned.append((status, error)),
        fail=lambda error: abandoned.append(("failed", error)),
        read=lambda: {"launches": {"1": {}}},
    )
    rec_empty = {"task_id": "placed-empty", "run_nonce": "b" * 32, "repo": "pub", "mode": "workspace-write",
                 "placement": {"server": PEER}}
    worker._settle_placed_provider(run_empty, spec, rec_empty,
                                   SimpleNamespace(n=1, returncode=0), tmp_path / "s2.out", tmp_path / "s2.err", None)
    assert len(abandoned) == 1
    assert abandoned[0][0] == "no_deliverable"
    assert (abandoned[0][1] or "").partition(":")[0] == "missing_final_message"
    worker._project_placement(rec_empty, {"status": abandoned[0][0], "error": abandoned[0][1]})
    ev_empty = telemetry_emit.settlement_event(rec_empty, repos=telemetry_fixtures.REPOS)
    assert ev_empty["settle_cause"] == "missing_final_message"
    assert telemetry_query._outcome(ev_empty) == "failed"
    assert telemetry_query._unknown_reason(ev_empty) is None

    # 3. Crash-recovery projection handles legacy prose errors and missing errors without leaving cause null.
    for raw_error, expected_cause in (
        ("provider returned no successful final response", "missing_final_message"),
        ("Unstructured Legacy Error!", "placement_no_deliverable"),
        (None, "placement_no_deliverable"),
    ):
        rec = {"task_id": "placed-recover", "run_nonce": "c" * 32, "repo": "pub", "mode": "workspace-write",
               "placement": {"server": PEER}}
        worker._project_placement(rec, {"status": "no_deliverable", "error": raw_error})
        ev = telemetry_emit.settlement_event(rec, repos=telemetry_fixtures.REPOS)
        assert ev["settle_cause"] == expected_cause
        assert telemetry_query._outcome(ev) == "failed"
        assert telemetry_query._unknown_reason(ev) is None
        _symptom, _cause, known, _next = telemetry_router._describe_item(
            {"stage": "run", "status": "no_deliverable", "settle_cause": expected_cause},
            is_refused=False, is_cancelled=False, is_unknown=False,
        )
        assert known is True

    # 4. Non-no_deliverable projection clears any stale no_deliverable_reason.
    stale = {"placement": {"server": PEER}, "no_deliverable_reason": "placement_commits_missing"}
    worker._project_placement(stale, {"status": "done", "error": None})
    assert "no_deliverable_reason" not in stale


@pytest.mark.parametrize("case", ["untracked_file", "changed_file_with_ignored", "changed_file_with_private_exclusions"])
def test_failed_placed_write_keeps_uncommitted_files_in_never_landing_recovery_bundle(
    world, local_origin, tmp_path, monkeypatch, case,
):
    """Defect class (#3492 AC-01..AC-05): a failed placed write run drops uncommitted untracked or modified files
    and reports the tree as clean, or leaks ignored/private/credential files, or silently deletes skipped files,
    or allows landing unfinished commits."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    remote = local_origin
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir()
    (world.repo / "tracked.txt").write_text("original\n")
    (world.repo / ".gitignore").write_text("*.ignored\n")
    run_git(world.repo, "add", "tracked.txt", ".gitignore")
    run_git(world.repo, *identity, "commit", "-qm", "Seed tracked file and gitignore")
    run_git(remote, "fetch", "-q", str(world.repo), "HEAD:refs/heads/main")
    run_git(world.repo, "fetch", "-q", "origin")
    run_git(world.hands.scratch / "repo", "fetch", "-q", "origin")
    run_git(world.hands.scratch / "repo", "reset", "--hard", "-q", "origin/main")

    real_popen = subprocess.Popen

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        cwd, stderr = kwargs["cwd"], kwargs["stderr"]
        if case == "untracked_file":
            (cwd / "draft.md").write_text("uncommitted draft work\n")
        elif case == "changed_file_with_ignored":
            (cwd / "tracked.txt").write_text("updated tracked work\n")
            (cwd / "scratch.ignored").write_text("ignored build cache\n")
        else:
            (cwd / "tracked.txt").write_text("updated tracked work\n")
            (cwd / "scratch.ignored").write_text("ignored build cache\n")
            (cwd / ".env.local").write_text("PRIVATE_KEY=do-not-copy\n")
            (cwd / "token.txt").write_text("prefix ghp_" + "A" * 36 + " suffix\n")
        Path(argv[1]).write_text("")
        stderr.write(b"provider stopped early\n")
        return SimpleNamespace(returncode=1)

    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(worker.change_audit, "_alert", lambda key, text: alerts.append((key, text)))
    world.hands.write = provider
    world.hands.exit_status = 1
    world.hands.commits = False
    world.hands.deletes = True
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "draft.md", "--owned-path", "tracked.txt")
    assert code == 0, output.err
    record = world.supervise()
    assert record["status"] == "failed"
    assert record["worktree_dirty_on_exit"] is True
    # world fixture stubs _reap_settled; exercise the real placed disposition adjustment directly.
    record.update(worktree_disposition="removed", worktree_disposition_reason="clean")
    worker._apply_placed_worktree_disposition(record)

    recovery = record["placement"]["recovery_bundle"]
    bundle = world.tasks / recovery["path"]
    assert bundle.parent == world.tasks / f"{TASK}.artifacts"
    assert store.digest(bundle.read_bytes()) == recovery["sha256"]
    peer_state = world.hands.scratch / "peer-state"
    assert world.index.count(PEER) == 0

    if case == "changed_file_with_private_exclusions":
        assert record["worktree_disposition_reason"] == "placed_dirty_kept"
        assert recovery["state"] == "kept" and recovery["error"] == "placement_recovery_unbundled_files"
        assert recovery["unbundled_count"] == 2
        kept_dir = peer_state / "trash" / recovery["run"]
        assert (kept_dir / "checkout" / "token.txt").is_file()
        assert any(f"trash/{recovery['run']}" in msg and "placement_recovery_unbundled_files" in msg for _, msg in alerts)
    else:
        assert record["worktree_disposition_reason"] == "placed_dirty_recovered"
        assert recovery["state"] == "promoted"
        # Peer run directory was removed only after main obtained the verified bundle (not left in trash/).
        assert not (peer_state / "trash").exists() or not list((peer_state / "trash").iterdir())
        assert not alerts

    # Verify the recovery bundle carries the exact unfinished files on refs/placed/unfinished with marker trailer.
    check_repo = tmp_path / "check-recovery"
    run_git(tmp_path, "clone", "-q", str(remote), str(check_repo))
    heads = run_git(check_repo, "bundle", "list-heads", str(bundle))
    assert git.PLACED_UNFINISHED_REF in heads and "HEAD" not in heads.split()
    run_git(check_repo, "fetch", "-q", str(bundle), git.PLACED_UNFINISHED_REF)
    commit_msg = run_git(check_repo, "log", "-1", "--format=%B", "FETCH_HEAD")
    assert git.PLACED_UNFINISHED_TRAILER in commit_msg
    tree_files = set(run_git(check_repo, "ls-tree", "-r", "--name-only", "FETCH_HEAD").splitlines())
    if case == "untracked_file":
        assert "draft.md" in tree_files
        assert run_git(check_repo, "show", "FETCH_HEAD:draft.md") == "uncommitted draft work"
    else:
        assert run_git(check_repo, "show", "FETCH_HEAD:tracked.txt") == "updated tracked work"
        assert "scratch.ignored" not in tree_files
        assert ".env.local" not in tree_files
        assert "token.txt" not in tree_files

    # Belt and suspenders: git.land_placed_commits must refuse to land an unfinished-only bundle.
    with pytest.raises(git.PlacedLandingRefused, match="bundle_heads"):
        git.land_placed_commits(record, check_repo, bundle, lambda _paths: None)


def test_land_placed_commits_refuses_unfinished_trailer_even_on_head(tmp_path, monkeypatch):
    """Defect class (#3492): an unfinished recovery commit re-tagged as HEAD could be landed or pushed."""
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    run_git(tmp_path, "init", "--bare", "-q", str(remote))
    run_git(tmp_path, "init", "-q", str(repo))
    (repo / "base.txt").write_text("base\n")
    run_git(repo, "add", "base.txt")
    run_git(repo, *identity, "commit", "-qm", "base")
    start = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "remote", "add", "origin", str(remote))
    run_git(remote, "fetch", "-q", str(repo), "HEAD:refs/heads/main")
    (repo / "wip.txt").write_text("wip\n")
    run_git(repo, "add", "wip.txt")
    run_git(repo, *identity, "commit", "-qm", f"WIP\n\n{git.PLACED_UNFINISHED_TRAILER}")
    bundle = tmp_path / "wip.bundle"
    run_git(repo, "bundle", "create", "-q", str(bundle), "HEAD", f"^{start}")
    run_git(repo, "reset", "--hard", "-q", start)

    monkeypatch.setattr(git, "canonical_origins", lambda _info: {str(remote)})
    monkeypatch.setattr(git, "resolve_repo", lambda _key: (repo, {"github": "sample/repo"}))
    record = {
        "repo": "pub",
        "worktree_branch": "codex/test-wip",
        "worktree_start_sha": start,
        "worktree_remote_url": str(remote),
    }
    with pytest.raises(git.PlacedLandingRefused, match="unfinished_commit"):
        git.land_placed_commits(record, repo, bundle, lambda _paths: None)


@pytest.mark.parametrize("fault", ["size_limit_exceeded", "copy_refused"])
def test_placed_recovery_failure_or_oversize_keeps_peer_folder_and_alerts(
    world, local_origin, tmp_path, monkeypatch, fault,
):
    """Defect class (#3492 AC-03..AC-05): when copying unfinished files fails or exceeds the size limit,
    the peer run folder is deleted instead of kept in trash/<run> with an alert and non-clean disposition."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir()

    if fault == "size_limit_exceeded":
        monkeypatch.setattr(placement.PlacementSettings, "import_budget_bytes", 128)
    else:
        monkeypatch.setattr(git, "bundle_placed_work",
                            lambda *_a, **_kw: (_ for _ in ()).throw(git.PlacedRecoveryError("placement_recovery_failed")))

    real_popen = subprocess.Popen

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        (kwargs["cwd"] / "big.txt").write_text("x" * 1024)
        Path(argv[1]).write_text("")
        return SimpleNamespace(returncode=1)

    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(worker.change_audit, "_alert", lambda key, text: alerts.append((key, text)))
    world.hands.write = provider
    world.hands.exit_status = 1
    world.hands.commits = False
    world.hands.deletes = True
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "big.txt")
    assert code == 0, output.err
    record = world.supervise()
    assert record["status"] == "failed"
    assert record["worktree_dirty_on_exit"] is True
    record.update(worktree_disposition="removed", worktree_disposition_reason="clean")
    worker._apply_placed_worktree_disposition(record)
    assert record["worktree_disposition_reason"] == "placed_dirty_kept"

    recovery = record["placement"]["recovery_bundle"]
    assert recovery["state"] == "kept"
    expected_err = "placement_recovery_too_large" if fault == "size_limit_exceeded" else "placement_recovery_failed"
    assert expected_err in recovery["error"]
    kept_dir = world.hands.scratch / "peer-state" / "trash" / recovery["run"]
    assert (kept_dir / "checkout" / "big.txt").read_text() == "x" * 1024
    assert any(f"trash/{recovery['run']}" in msg and expected_err in msg for _, msg in alerts)


def test_cancelled_placed_write_recovers_uncommitted_files_on_demand(tmp_path):
    """Defect class (#3492 AC-01..AC-03, AC-06): a cancelled placed write run killed before _finish_placed_write
    loses its uncommitted files because recovery was only built inside run_placed_provider's finally block."""
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    primary = tmp_path / "primary"
    run_git(tmp_path, "init", "-q", str(primary))
    (primary / "base.txt").write_text("base\n")
    run_git(primary, "add", "base.txt")
    run_git(primary, *identity, "commit", "-qm", "base")
    start = run_git(primary, "rev-parse", "HEAD")

    peer_state = tmp_path / "peer-state"
    peer = hands_serve.Host(
        hands_serve.ServeSettings(PEER, peer_state, WHEEL, repositories={ORIGIN: primary}),
        tmp_path / "peer.json",
    )
    peer._launch_busy = lambda *_: False
    task_id, nonce = "cancelled-write", "c" * 32
    h = placement.run_hash(task_id, nonce)
    run_dir = peer.run_dir(h)
    launch = peer.launch_dir(h, 1)
    checkout = run_dir / "checkout"
    run_git(primary, "worktree", "add", "--detach", str(checkout), start)
    (launch / "out").mkdir(parents=True)
    placement._write_json(run_dir / "run.json", {"task_id": task_id, "nonce": nonce, "origin_url": ORIGIN}, root=peer_state)
    placement._write_json(launch / "audit-before", {"head": start, "dirty": {}, "gaps": []}, root=peer_state)
    # Simulate worker writing a file then getting SIGTERM/cancelled without creating out/commits.
    (checkout / "unfinished.md").write_text("work before cancel\n")

    class DirectPeerHands:
        server = PEER

        def get(self, rh, rn, name, offset, limit, *, timeout):
            try:
                return peer.get(rh, rn, name, offset, limit)[1]
            except hands_serve.Refusal as exc:
                raise placement.HandsRefused(exc.code) from None

    state_root = tmp_path / "main-state"
    state_root.mkdir()
    tasks_root = tmp_path / "main-tasks"
    tasks_root.mkdir()
    run = placement.PlacementRun.create(
        state_root,
        task_record={"task_id": task_id, "run_nonce": nonce},
        task_id=task_id, nonce=nonce, server=PEER, mode="workspace-write",
        hard_deadline=None, hands=DirectPeerHands(), settings=placement.PlacementSettings(enabled=True),
        result_root=tasks_root,
    )
    with run._locked() as rec:
        rec["current_launch"] = 1
        rec["status"] = "cancelled"

    outcome = run.collect_recovery()
    assert outcome["state"] == "promoted" and outcome["has_unfinished"] is True
    bundle = tasks_root / outcome["path"]
    assert bundle.is_file() and store.digest(bundle.read_bytes()) == outcome["sha256"]
    check_repo = tmp_path / "check"
    run_git(tmp_path, "clone", "-q", str(primary), str(check_repo))
    run_git(check_repo, "fetch", "-q", str(bundle), git.PLACED_UNFINISHED_REF)
    assert run_git(check_repo, "show", "FETCH_HEAD:unfinished.md") == "work before cancel"

    # Peer tree state reflects dirty checkout, never clean.
    task_rec = {"placement": {"server": PEER, "recovery_bundle": outcome}, "worktree_disposition_reason": "clean"}
    worker._apply_placed_tree_state(task_rec, run.read())
    worker._apply_placed_worktree_disposition(task_rec)
    assert task_rec["worktree_dirty_on_exit"] is True
    assert task_rec["worktree_disposition_reason"] == "placed_dirty_recovered"


def test_placed_tree_state_reports_unknown_when_peer_checkout_unreadable():
    """Defect class (#3492 AC-02): a placed run whose peer tree could not be read is falsely marked clean."""
    # Case 1: audit_peer missing and no recovery_tree (e.g. peer unreachable before seal).
    rec_missing = {"placement": {"server": PEER}, "worktree_disposition_reason": "clean"}
    worker._apply_placed_tree_state(rec_missing, {})
    worker._apply_placed_worktree_disposition(rec_missing)
    assert rec_missing["worktree_dirty_on_exit"] is None
    assert rec_missing["worktree_disposition_reason"] == "unknown"

    # Case 2: audit_peer present with checkout_status gap.
    rec_gap = {
        "placement": {"server": PEER},
        "audit_peer": {"dirty": [], "gaps": ["checkout_status"]},
        "worktree_disposition_reason": "clean",
    }
    worker._apply_placed_tree_state(rec_gap, {})
    worker._apply_placed_worktree_disposition(rec_gap)
    assert rec_gap["worktree_dirty_on_exit"] is None
    assert rec_gap["worktree_disposition_reason"] == "unknown"


def test_run_placed_provider_passes_agy_activity_observer_to_communicate(tmp_path, monkeypatch):
    """Defect class (#3492 / cto-neon-keepfiles 80-minute timeout): run_placed_provider omitted
    activity=activity_observer(spec, invocation), so placed AGY runs hit silence_timeout (3600s)
    while actively issuing model RPCs logged to --log-file."""
    worktree = tmp_path / "checkout"
    peer_state = tmp_path / "peer-state"
    run_dir = peer_state / "out"
    worktree.mkdir()
    run_dir.mkdir(parents=True)
    log_file = run_dir / ".task" / "final.log"

    seen: dict[str, object] = {}

    def fake_communicate(child, invocation, stdout_path, hard_timeout, silence_timeout, initial_response_timeout,
                         activity=None, **kwargs):
        seen["activity"] = activity
        seen["hard_timeout"] = hard_timeout
        seen["silence_timeout"] = silence_timeout
        if callable(activity):
            seen["before"] = activity()
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text("streamGenerateContent\n", encoding="utf-8")
            seen["after"] = activity()
        kwargs["on_output"]("2026-12-28T02:10:00+00:00")
        kwargs["checkpoint"]()
        seen["live"] = json.loads((run_dir / ".task/task.json").read_text())["last_output_at"]
        kwargs["on_output"]("2026-12-28T02:10:01+00:00")
        child.returncode = 0
        return False

    monkeypatch.setattr(worker, "_placed_write_start", lambda *_a, **_kw: "a" * 40)
    monkeypatch.setattr(worker, "_push_gate_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker, "_admit_invocation", lambda _spec, inv, _rec: inv)
    monkeypatch.setattr(worker, "_placed_write_invocation", lambda inv, _wt: inv)
    monkeypatch.setattr(worker, "_build_invocation", lambda spec, *, placed_tasks, placed_boundary_key=None: Invocation(
        ["agy", "--log-file", str(log_file)], b"prompt", {}, spec.final_file,
    ))
    from lu_machinery.dispatcher import checks as dispatcher_checks

    monkeypatch.setattr(worker.providers, "load", lambda _agent: SimpleNamespace(terminal_result_observer=None))
    monkeypatch.setattr(dispatcher_checks, "check_model_admission", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.scratch, "start", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker, "_finish_placed_write", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker, "communicate", fake_communicate)
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *_a, **_kw: SimpleNamespace(pid=12345, returncode=0))
    monkeypatch.setattr(worker, "_raise_child_oom_score_adj", lambda *_a, **_kw: None)

    spec_doc = {
        "task_id": "placed-agy-timeout",
        "run_nonce": "d" * 32,
        "agent": "agy",
        "model": "gemini-4-neon-high",
        "effort": "high",
        "mode": "workspace-write",
        "provider": None,
        "claude_account": None,
        "codex_account": None,
        "agy_account": "a",
        "agy_inputs": [],
        "recipient": "claude-cto",
        "hard_timeout": 21600.0,
        "silence_timeout": 3600.0,
        "initial_response_timeout": 600.0,
        "options": {"placement_github_networks": ""},
    }
    from lu_machinery.agent_runtime import agy_accounts as runtime_agy_accounts

    blobs = {"spec": json.dumps(spec_doc).encode(), "prompt": b"hello"}
    monkeypatch.setattr(placement, "validate_request", lambda *_a, **_kw: spec_doc)
    monkeypatch.setattr(runtime_agy_accounts, "default_state_projected", lambda: False)

    rc = worker.run_placed_provider(
        task_id="placed-agy-timeout", run_nonce="d" * 32, launch_number=1,
        worktree=worktree, run_dir=run_dir, peer_state=peer_state, blobs=blobs, put_quota_bytes=1024 * 1024,
    )
    assert seen["live"] == "2026-12-28T02:10:00+00:00"
    assert json.loads((run_dir / ".task/task.json").read_text())["last_output_at"] == "2026-12-28T02:10:01+00:00"
    assert rc == 0
    assert callable(seen.get("activity"))
    assert seen["before"] is False and seen["after"] is True
    assert seen["hard_timeout"] == 21600.0 and seen["silence_timeout"] == 3600.0


def test_successful_placed_write_lands_despite_unbundleable_leftover(world, local_origin, tmp_path, monkeypatch):
    """Defect class (#3492 R1-F1): an oversized or unreadable leftover file on the peer causes _bundle_placed_commits
    to discard a successful run's HEAD commits bundle and settle no_deliverable: placement_commits_missing."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    remote = local_origin
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir()
    monkeypatch.setattr(git, "_require_public_push", lambda *_a: None)
    monkeypatch.setattr(placement.PlacementSettings, "import_budget_bytes", 4096)

    real_popen = subprocess.Popen

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        cwd, stdout = kwargs["cwd"], kwargs["stdout"]
        (cwd / "placed.txt").write_text("good deliverable\n")
        run_git(cwd, "add", "placed.txt")
        run_git(cwd, *identity, "commit", "-qm", "Good commit")
        # Oversized leftover file (> import_budget_bytes) must never spoil the HEAD commits bundle.
        (cwd / "huge_leftover.bin").write_bytes(b"z" * 16384)
        Path(argv[1]).write_text('Done.\nchanges: {"files":["placed.txt"],"outside":[]}')
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n')
        return SimpleNamespace(returncode=0)

    world.hands.write = provider
    world.hands.exit_status = 0
    world.hands.commits = True
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "placed.txt")
    assert code == 0, output.err
    record = world.supervise()
    assert (record["status"], record["error"]) == ("done", None)
    assert record["placement_landed_commit"] == record["head_sha"]
    assert run_git(world.repo, "ls-remote", str(remote), f"refs/heads/{record['worktree_branch']}").split()[0] == record["head_sha"]


def test_failed_placed_write_with_only_secret_like_draft_keeps_peer_folder(world, local_origin, tmp_path, monkeypatch):
    """Defect class (#3492 R1-F2): a failed placed write whose only uncommitted file matches a token pattern is
    silently deleted from the peer with no copy on main, no kept folder, and no alert."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir()

    real_popen = subprocess.Popen

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        (kwargs["cwd"] / "draft.md").write_text("quoted key: AIza" + "B" * 35 + "\nimportant notes\n")
        Path(argv[1]).write_text("")
        return SimpleNamespace(returncode=1)

    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(worker.change_audit, "_alert", lambda key, text: alerts.append((key, text)))
    world.hands.write = provider
    world.hands.exit_status = 1
    world.hands.commits = False
    world.hands.deletes = True
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "draft.md")
    assert code == 0, output.err
    record = world.supervise()
    assert record["status"] == "failed"
    assert record["worktree_dirty_on_exit"] is True
    record.update(worktree_disposition="removed", worktree_disposition_reason="clean")
    worker._apply_placed_worktree_disposition(record)
    assert record["worktree_disposition_reason"] == "placed_dirty_kept"

    recovery = record["placement"]["recovery_bundle"]
    assert recovery["state"] == "kept" and recovery["error"] == "placement_recovery_unbundled_files"
    assert "path" not in recovery  # secret-like file was never copied to main
    kept_dir = world.hands.scratch / "peer-state" / "trash" / recovery["run"]
    assert "important notes" in (kept_dir / "checkout" / "draft.md").read_text()
    assert any(f"trash/{recovery['run']}" in msg and "placement_recovery_unbundled_files" in msg for _, msg in alerts)


def test_bundle_placed_work_does_not_execute_clean_filter_or_fsmonitor(tmp_path):
    """Defect class (#3492 R1-F3): recovery bundling executes checkout-configured filter.*.clean or core.fsmonitor
    commands inside hands_serve after the launch was proven quiet."""
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    repo = tmp_path / "repo"
    run_git(tmp_path, "init", "-q", str(repo))
    (repo / "base.txt").write_text("base\n")
    run_git(repo, "add", "base.txt")
    run_git(repo, *identity, "commit", "-qm", "base")
    start = run_git(repo, "rev-parse", "HEAD")

    marker = tmp_path / "executed.marker"
    run_git(repo, "config", "filter.evil.clean", f"touch {shlex.quote(str(marker))} && cat")
    run_git(repo, "config", "core.fsmonitor", f"touch {shlex.quote(str(marker))}")
    (repo / ".gitattributes").write_text("*.txt filter=evil\n")
    (repo / "note.txt").write_text("safe note\n")

    bundle = tmp_path / "out.bundle"
    summary = git.bundle_placed_work(repo, start, bundle, max_bytes=1024 * 1024)
    assert summary["bundled"] is True and summary["has_unfinished"] is True
    assert not marker.exists()


@pytest.mark.parametrize("case", [
    "single", "parent_tip", "child_recorded", "child_granted", "child_tip",
    "foreign_branch", "foreign_parent", "foreign_middle", "mixed_child", "detached_child",
    "wrong_base", "fork", "no_parent", "no_child", "ambiguous", "offline", "missing_parent_ref",
    "missing_child_ref", "outside_parent", "outside_child", "rival", "unknown_owner", "on_main",
    "late_parent", "late_child", "late_replacement", "late_rival", "late_scope", "late_main", "late_handoff",
    "recover", "late_recover",
])
def test_placed_open_stack_settles_without_republishing(world, local_origin, tmp_path, monkeypatch, case):
    """Refuse an unproven stack at either check, but settle its exact published child without pushing."""
    from lu_machinery.orchestration import pr_ownership
    from lu_machinery.review import record_cf_verdict

    parent = f"codex/{TASK}"
    child = "codex/another" if case == "foreign_branch" else parent + "-gate"
    tree = world.repo
    start = run_git(tree, "rev-parse", "HEAD")
    recorded = child if case == "child_recorded" else parent
    run_git(tree, "checkout", "-qb", recorded)
    peer = tmp_path / "peer"
    run_git(tmp_path, "clone", "-q", str(local_origin), str(peer))
    identity = ("-c", "user.name=Peer", "-c", "user.email=peer@example.invalid")
    pulls, commits = {}, {}

    def publish(number, branch, base, path):
        (peer / path).write_text(branch)
        run_git(peer, "add", path)
        author = "other" if case == "foreign_parent" and number == 8 else TASK
        message = f"Deliver {path}\n\nX-Agent: codex/{author}"
        if case == "mixed_child" and number == 9:
            message += "\nX-Agent: codex/another"
        run_git(peer, *identity, "commit", "-qm", message)
        head = run_git(peer, "rev-parse", "HEAD")
        run_git(local_origin, "fetch", "-q", str(peer), f"HEAD:refs/heads/{branch}")
        commits[number] = [{"sha": head, "commit": {"message": message}}]
        pulls[branch] = dict(number=number, state="open", merged_at=None,
                             head=dict(ref=branch, sha=head, repo={"full_name": REPO}),
                             base=dict(ref=base, sha=run_git(local_origin, "rev-parse", base), repo={"full_name": REPO}))
        return head

    first = publish(8, parent, "main", "first.txt")
    if case == "foreign_middle":  # The forge's list omits a commit visible in the actual bundle.
        run_git(peer, *identity, "commit", "--allow-empty", "-qm", "Other work\n\nX-Agent: codex/another")
    if case == "detached_child":
        run_git(peer, "checkout", "-q", "--detach", start)
    if case != "single":
        publish(9, child, parent, "second.txt")
    if case == "parent_tip":
        run_git(peer, "checkout", "-q", "--detach", first)
    tip = run_git(peer, "rev-parse", "HEAD")
    bundle = tmp_path / "worker.bundle"
    run_git(peer, "bundle", "create", str(bundle), "HEAD", "^" + start)
    owned = ["first.txt", "second.txt"]
    record = dict(task_id=TASK, agent="codex", mode="workspace-write", status="done", error=None,
                  repo="machinery", repository=REPO, worktree_path=str(tree), worktree_remote_url=str(local_origin),
                  worktree_branch=recorded, worktree_base_ref="origin/main", worktree_base_sha=start,
                  worktree_start_sha=start, started_at=store.now(), owned_paths=owned, audit_before={})
    if case == "child_granted":
        record["owned_path_grants"] = [dict(task_id=TASK, run_nonce=None, grant_id="grant", owned_paths=owned,
                                            pull_request=dict(number=9, branch=child, head=first))]
    if case == "wrong_base":
        pulls[child]["base"]["ref"] = "main"
    if case == "fork":
        pulls[child]["head"]["repo"]["full_name"] = "fork/repo"
    if case == "no_parent":
        pulls.pop(parent)
    if case == "on_main":
        run_git(local_origin, "update-ref", "refs/heads/main", tip)
    if case in {"missing_parent_ref", "missing_child_ref"}:
        run_git(local_origin, "update-ref", "-d", "refs/heads/" + (parent if case == "missing_parent_ref" else child))
    if case in {"outside_parent", "outside_child"}:
        owned.remove("first.txt" if case == "outside_parent" else "second.txt")

    def rival():
        other = dict(task_id=TASK + "-gate", mode="workspace-write", repository=REPO, worktree_branch=child)
        (world.tasks / f"{TASK}-gate.json").write_text(json.dumps(other))

    if case == "rival":
        rival()
    if case == "unknown_owner":
        monkeypatch.setattr(pr_ownership, "load", Mock(side_effect=pr_ownership.OwnershipError("unavailable")))
    spec = TaskSpec(TASK, "codex", MODEL, None, record["mode"], tree, tmp_path / "prompt", tmp_path / "result")
    monkeypatch.setattr(git, "_repo_and_base", lambda _: (REPO, "main"))
    monkeypatch.setattr(git, "_branch_pulls", lambda repo, branch: [pulls[branch]] if branch in pulls else [])
    monkeypatch.setattr(record_cf_verdict, "_pages", lambda request: commits[request.fields["number"]])
    monkeypatch.setattr(git, "_require_public_push", lambda *_: pytest.fail("unexpected push"))

    def github(*args, missing_commit=False):
        if missing_commit:
            assert args[-1] == f"repos/{REPO}/commits/{tip}/pulls"
            if case == "offline":
                raise ValueError("unavailable")
            rows = [] if case == "no_child" else [pulls[child]]
            if case == "ambiguous":
                rows.append(dict(pulls[child], number=10))
            return json.dumps([rows])
        if args[:2] == ("pr", "view"):
            return json.dumps({"state": "OPEN"})
        raise AssertionError(args)

    monkeypatch.setattr(git, "_gh", github)

    def land():
        return git.land_placed_commits(record, tree, bundle, lambda paths: worker._outside_cause(paths, owned),
                                       allow_push=False)

    if case in {"recover", "late_recover"}:
        # The sidecar commits, but the supervisor dies before its final task record write.
        record.update(schema_version=2, run_nonce="a" * 32, status="running", pid=123, process_start="gone",
                      model=MODEL, effort=None, claude_account=None, provider=None, placement={"server": "peer"},
                      prompt_file=str(tmp_path / "prompt"), result_file=str(tmp_path / "result"))
        store.replace(record)
        run = Mock()
        run.imported_output.return_value = bundle.read_bytes()
        run.read.return_value = dict(status="done", error=None, landing={"state": "landed"})
        monkeypatch.setattr(worker, "_open_placed_run", lambda *_: run)
        monkeypatch.setattr(worker, "_identity", lambda _: None)
        monkeypatch.setattr("lu_machinery.orchestration.dead_worker_state.worker_liveness", lambda _: False)
        assert worker._land_placed_commits(run, 1, spec, record, allow_push=False) is None
        record = store.read(TASK)
    elif case in {"single", "parent_tip", "child_recorded", "child_granted", "child_tip"} or case.startswith("late_"):
        record["placement_landed_commit"] = land()
    else:
        with pytest.raises(git.PlacedLandingRefused) as refused:
            land()
        if case.startswith("outside_"):
            assert refused.value.code == "placement_landing_refused:outside_owned_paths"
        assert run_git(tree, "rev-parse", "HEAD") == start
        return

    assert run_git(tree, "rev-parse", "HEAD") == tip
    if case in {"late_parent", "late_child", "late_recover"}:
        run_git(local_origin, "update-ref", "refs/heads/" + (parent if case == "late_parent" else child), start)
    if case == "late_replacement":
        pulls[child]["number"] = 10
        commits[10] = commits[9]
    if case == "late_rival":
        rival()
    if case == "late_handoff":
        handoffs = {pr_ownership.pr_key(REPO, 8): {"successor": "another"}}
        monkeypatch.setattr(pr_ownership, "load", lambda _: {"handoffs": handoffs, "history": []})
    if case == "late_main":
        run_git(local_origin, "update-ref", "refs/heads/main", tip)
    if case == "late_scope":
        owned.remove("first.txt")
    if case in {"recover", "late_recover"}:
        worker._observe(record, placement_reconcile=False)
        record = store.read(TASK)
    else:
        record.update(git.snapshot_delivery(spec, record))
        worker._enforce_delivery(record)
    if case.startswith("late_"):
        assert record["status"] == "no_deliverable"
        if case == "late_scope":
            assert record["error"] == "outside_owned_paths: first.txt"
        elif case != "late_main":
            assert record["push_state"] != "pushed"
        return
    assert (record["status"], record["error"]) == ("done", None)
    assert record["head_sha"] == record["remote_head_sha"] == tip
    assert record["push_state"] == "pushed" and "delivery_merge_sha" not in record
    assert record["remote_ref"] == "refs/heads/" + (parent if tip == first else child)
    audited = record["change_audit"]["actual"]["files"] if case == "recover" else record["audit_committed"]
    assert sorted(audited) == (["first.txt"] if tip == first else owned)
    assert run_git(local_origin, "rev-parse", parent) == first


def _placed_after_merge(world, local_origin, tmp_path, monkeypatch, case, *, answer=""):
    """Build a real peer and remote, with the forge reporting the generated squash merge."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    remote = local_origin
    identity = ("-c", "user.name=Peer", "-c", "user.email=peer@example.invalid")
    slug = "agentic-machinery/machinery"
    monkeypatch.setattr(git, "_repo_and_base", lambda record: (slug, record["worktree_base_ref"].split("/", 1)[1]))
    monkeypatch.setattr(git, "_accepted_prs", lambda *_: [])
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir(exist_ok=True)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)

    real_popen = subprocess.Popen
    real_git = git._verification_git
    pr_info: dict[int, dict] = {}

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        cwd, stdout = kwargs["cwd"], kwargs["stdout"]
        if case == "no_change":
            Path(argv[1]).write_text(answer + '\nchanges: "none"')
            stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n')
            return SimpleNamespace(returncode=0)
        # First PR (#8) on the recorded worktree branch, squash-merged and branch deleted.
        branch1 = store.read(TASK)["worktree_branch"]
        author = "other" if case == "foreign_pr" else TASK
        (cwd / "placed.txt").write_text("first pr\n")
        run_git(cwd, "add", "placed.txt")
        run_git(cwd, *identity, "commit", "-qm", f"First PR\n\nX-Agent: codex/{author}")
        tip1 = run_git(cwd, "rev-parse", "HEAD")
        real_git(cwd, "push", "--quiet", "--", str(remote), f"HEAD:refs/heads/{branch1}")
        merge1 = run_git(remote, *identity, "commit-tree", tip1 + "^{tree}", "-p", "main", "-m", "Squash #8")
        run_git(remote, "update-ref", "refs/heads/main", merge1)
        run_git(remote, "update-ref", "refs/pull/8/head", tip1)
        run_git(remote, "update-ref", "-d", f"refs/heads/{branch1}")
        pr_info[8] = {"branch": branch1, "tip": tip1, "merge": merge1, "msg": f"First PR\n\nX-Agent: codex/{author}"}

        if case in {"merged", "merged_unowned"}:
            second_merge(cwd, branch1)
        else:
            suffix = "-watch" if case == "intake" else "-b"
            branch = branch1 + suffix
            if case != "intake":
                run_git(cwd, "fetch", "-q", str(remote), "main")
                run_git(cwd, "checkout", "-q", "-b", branch, "FETCH_HEAD")
            author = "other" if case == "foreign_commit" else TASK
            name = "unowned.txt" if case == "outside" else "placed.txt"
            (cwd / name).write_text("follow-up\n")
            run_git(cwd, "add", name)
            run_git(cwd, *identity, "commit", "-qm", f"Follow up\n\nX-Agent: codex/{author}")
            run_git(cwd, *identity, "commit", "--allow-empty", "-qm", f"Last\n\nX-Agent: codex/{TASK}")
            tip = run_git(cwd, "rev-parse", "HEAD")
            if case in {"salvage", "occupied"}:
                # The object exists and a stale tracking ref names a task branch. Only an unrelated
                # branch still has it on the remote. Neither is proof of a live task branch.
                real_git(cwd, "push", "--quiet", "--", str(remote), "HEAD:refs/heads/unrelated")
                run_git(world.repo, "fetch", "-q", str(remote), f"unrelated:refs/remotes/origin/{branch}")
                if case == "occupied":
                    run_git(remote, "update-ref", f"refs/heads/salvage/{TASK}", merge1)
            else:
                real_git(cwd, "push", "--quiet", "--", str(remote), f"HEAD:refs/heads/{branch}")
            follow.update(branch=branch, tip=tip)
        Path(argv[1]).write_text('Done.\nchanges: {"files":["placed.txt"],"outside":[]}')
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n')
        return SimpleNamespace(returncode=0)

    def second_merge(cwd, branch1):
        # Second PR (#9) on a new branch, squash-merged and branch deleted (reviewpace / geminireview shape).
        branch2 = f"{branch1}-second"
        run_git(cwd, "fetch", "-q", str(remote), "main")
        run_git(cwd, "checkout", "-q", "-b", branch2, "FETCH_HEAD")
        (cwd / "placed.txt").write_text("second pr\n")
        run_git(cwd, "add", "placed.txt")
        if case == "merged_unowned":
            (cwd / "unowned.txt").write_text("sneaky\n")
            run_git(cwd, "add", "unowned.txt")
        run_git(cwd, *identity, "commit", "-qm", f"Second PR\n\nX-Agent: codex/{TASK}")
        tip2 = run_git(cwd, "rev-parse", "HEAD")
        real_git(cwd, "push", "--quiet", "--", str(remote), f"HEAD:refs/heads/{branch2}")
        merge2 = run_git(remote, *identity, "commit-tree", tip2 + "^{tree}", "-p", "main", "-m", "Squash #9")
        run_git(remote, "update-ref", "refs/heads/main", merge2)
        run_git(remote, "update-ref", "refs/pull/9/head", tip2)
        run_git(remote, "update-ref", "-d", f"refs/heads/{branch2}")
        pr_info[9] = {"branch": branch2, "tip": tip2, "merge": merge2, "msg": f"Second PR\n\nX-Agent: codex/{TASK}"}

    def github(*args, missing_commit=False):
        started = store.read(TASK)["started_at"]
        if case == "stale":
            started = "2001-01-01T00:00:00Z"
        if missing_commit:
            for num, info in pr_info.items():
                if args[-1] == f"repos/{slug}/commits/{info['tip']}/pulls":
                    return json.dumps([[{
                        "number": num,
                        "head": {"repo": {"full_name": slug}, "ref": info["branch"], "sha": info["tip"]},
                        "base": {"repo": {"full_name": slug}, "ref": "main"},
                    }]])
            return "[[]]"
        if args[:2] == ("pr", "view"):
            num = int(args[2])
            info = pr_info[num]
            return json.dumps({
                "state": "MERGED", "baseRefName": "main", "mergedAt": started,
                "headRefOid": info["tip"], "headRefName": info["branch"],
                "mergeCommit": {"oid": info["merge"]}, "isCrossRepository": False,
            })
        if args[-1].startswith(f"repos/{slug}/pulls?") or args[-1].startswith(f"repos/{slug}/pulls&"):
            from urllib.parse import parse_qs, urlsplit
            head_q = (parse_qs(urlsplit(args[-1]).query).get("head") or [""])[0]
            branch_q = head_q.split(":", 1)[1] if ":" in head_q else head_q
            rows = [
                {
                    "number": num, "state": "closed", "merged_at": started, "merge_commit_sha": info["merge"],
                    "head": {"ref": info["branch"], "sha": info["tip"], "repo": {"full_name": slug}},
                    "base": {"ref": "main", "repo": {"full_name": slug}},
                }
                for num, info in pr_info.items() if info["branch"] == branch_q
            ]
            if case == "conflict" and rows:
                rows.append(dict(rows[0], number=10, merge_commit_sha="b" * 40))
            return json.dumps([rows])
        for num, info in pr_info.items():
            if args[-1] == f"repos/{slug}/pulls/{num}/commits?per_page=100":
                return json.dumps([[{"commit": {"message": info["msg"]}}]])
        raise AssertionError(f"unexpected gh call: {args}")

    follow, pushes = {}, []

    def observe(path, *args, **kwargs):
        if args[0] == "push":
            pushes.append(args[-1])
        if case == "offline" and args[:2] == ("ls-remote", "--heads") and follow:
            raise subprocess.TimeoutExpired(["git", "ls-remote"], 1)
        return real_git(path, *args, **kwargs)

    monkeypatch.setattr(git, "_verification_git", observe)
    monkeypatch.setattr(git, "_require_public_push", lambda *_: None)
    monkeypatch.setattr(git, "_gh", github)
    world.hands.write = provider
    world.hands.commits = case != "no_change"
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "placed.txt")
    assert code == 0, output.err
    record = world.supervise()
    return record, pr_info, follow, pushes


@pytest.mark.parametrize("second_pr_unowned", [False, True])
def test_placed_write_second_branch_squash_merge_settles_done_and_checks_owned_paths(
    world, local_origin, tmp_path, monkeypatch, second_pr_unowned,
):
    """Defect class (#3494 / #3167, cto-opus56-reviewpace & cto-opus56-geminireview): a placed write run that
    squash-merges a second PR on another branch settles as failed (publication_unverifiable) instead of done, or
    skips owned-path verification on that second PR."""
    slug = "agentic-machinery/machinery"
    record, pr_info, _, pushes = _placed_after_merge(
        world, local_origin, tmp_path, monkeypatch, "merged_unowned" if second_pr_unowned else "merged")
    assert not pushes
    if second_pr_unowned:
        assert record["status"] == "no_deliverable"
        assert record["error"] == "outside_owned_paths: unowned.txt"
    else:
        assert (record["status"], record["error"]) == ("done", None)
        assert record["delivery_merge_sha"] == pr_info[9]["merge"]
        assert set(record["delivery_prs"]) == {f"{slug}#8", f"{slug}#9"}


@pytest.mark.parametrize("case", ["docs", "intake", "salvage", "occupied", "foreign_commit", "foreign_pr",
                                  "stale", "conflict", "offline", "outside"])
def test_placed_merge_requires_proof_for_every_followup_commit(world, local_origin, tmp_path, monkeypatch, case):
    """#3494: follow-ups on the squash (docs) or PR head (intake) were lost to publication_unverifiable.
    A foreign intermediate commit, ambiguous merge or failed read must never authorize publication or cleanup.
    """
    record, prs, follow, pushes = _placed_after_merge(world, local_origin, tmp_path, monkeypatch, case)
    first = prs[8]
    assert not run_git(local_origin, "branch", "--list", first["branch"])
    salvage = f"refs/heads/salvage/{TASK}"
    if case not in {"docs", "intake", "salvage"}:
        assert record["status"] == "failed" and record["error"].startswith("placement_landing_")
        assert not pushes and "placement_followup" not in record
        if case == "occupied":
            assert run_git(local_origin, "rev-parse", salvage) == first["merge"]
        return
    assert (record["status"], record["error"]) == ("done", None)
    assert record["delivery_pr"] == "agentic-machinery/machinery#8"
    assert record["delivery_merge_sha"] == first["merge"]
    ref = salvage if case == "salvage" else "refs/heads/" + follow["branch"]
    assert pushes == ([follow["tip"] + ":" + salvage] if case == "salvage" else [])
    assert record["placement_followup"] == {"ref": ref, "tip": follow["tip"]}
    assert run_git(local_origin, "rev-parse", ref) == follow["tip"]


def test_clean_placed_writer_keeps_answer_without_claiming_delivery(world, local_origin, tmp_path, monkeypatch):
    """#3494: abandoning a clean exit at the start head destroyed the only copy of the parsed answer."""
    from lu_machinery.dispatcher import task_inputs
    from tests.dispatcher.test_task_inputs import _write_task

    answer = "No edits needed.\n" + "x" * 329_000
    record, _, _, pushes = _placed_after_merge(world, local_origin, tmp_path, monkeypatch, "no_change", answer=answer)
    assert (record["status"], record["error"]) == ("no_deliverable", "placement_commits_missing")
    assert record["commits_ahead"] == 0 and record["worktree_dirty_on_exit"] is False
    assert not pushes and not world.messages
    assert record["result_sha256"] == store.digest(answer.encode())
    assert Path(record["result_file"]).read_text() == answer
    _write_task(world.tasks, "recipient", run_nonce="b" * 32, status="running", mode="workspace-write",
                result_bytes=None)
    receipt = task_inputs.stage_result(TASK, record["run_nonce"], "recipient", env={"SESSION_SEAT": "cto"},
                                       tasks_root=world.tasks)
    assert Path(receipt["path"]).read_text() == answer
    with pytest.raises(ValueError, match="source_task_"):
        task_inputs.verify_source(TASK, record["run_nonce"], caller=task_inputs.CallerIdentity(kind="cto"),
                                  tasks_root=world.tasks)
    Path(record["result_file"]).write_text("changed after settlement")
    with pytest.raises(ValueError, match="result_digest_mismatch"):
        task_inputs.stage_result(TASK, record["run_nonce"], "recipient", env={"SESSION_SEAT": "cto"},
                                 tasks_root=world.tasks)


def test_placed_write_rebased_other_branch_squash_merge_settles_done(world, local_origin, tmp_path, monkeypatch):
    """Defect class (#3494, cto-opus56-life-semen-palii): a placed write run whose tip started from an older main
    and squash-merged on another branch fails with placement_landing_refused:not_descendant because _tip_merged
    passed commits_ahead=0 and never queried commits/{tip}/pulls."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    remote = local_origin
    identity = ("-c", "user.name=Peer", "-c", "user.email=peer@example.invalid")
    slug = "agentic-machinery/machinery"
    # Advance main by one commit so start^ exists.
    (world.repo / "extra.txt").write_text("extra\n")
    run_git(world.repo, "add", "extra.txt")
    run_git(world.repo, *identity, "commit", "-qm", "Extra base")
    run_git(remote, "fetch", "-q", str(world.repo), "HEAD:refs/heads/main")
    run_git(world.repo, "fetch", "-q", "origin", "main")
    monkeypatch.setattr(git, "_repo_and_base", lambda record: (slug, record["worktree_base_ref"].split("/", 1)[1]))
    monkeypatch.setattr(git, "_accepted_prs", lambda *_: [])
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir(exist_ok=True)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)

    real_popen = subprocess.Popen
    real_git = git._verification_git
    pr_info: dict[str, str] = {}

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        cwd, stdout = kwargs["cwd"], kwargs["stdout"]
        run_git(cwd, "checkout", "-q", "-b", "other-merged-branch", "HEAD^")
        (cwd / "placed.txt").write_text("rebased work\n")
        run_git(cwd, "add", "placed.txt")
        run_git(cwd, *identity, "commit", "-qm", f"Rebased PR\n\nX-Agent: codex/{TASK}")
        tip = run_git(cwd, "rev-parse", "HEAD")
        real_git(cwd, "push", "--quiet", "--", str(remote), "HEAD:refs/heads/other-merged-branch")
        merge = run_git(remote, *identity, "commit-tree", tip + "^{tree}", "-p", "main", "-m", "Squash #11")
        run_git(remote, "update-ref", "refs/heads/main", merge)
        run_git(remote, "update-ref", "refs/pull/11/head", tip)
        run_git(remote, "update-ref", "-d", "refs/heads/other-merged-branch")
        pr_info.update(branch="other-merged-branch", tip=tip, merge=merge)
        Path(argv[1]).write_text('Done.\nchanges: {"files":["placed.txt"],"outside":[]}')
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n')
        return SimpleNamespace(returncode=0)

    def github(*args, missing_commit=False):
        started = store.read(TASK)["started_at"]
        if missing_commit:
            if args[-1] == f"repos/{slug}/commits/{pr_info['tip']}/pulls":
                return json.dumps([[{
                    "number": 11,
                    "head": {"repo": {"full_name": slug}, "ref": pr_info["branch"], "sha": pr_info["tip"]},
                    "base": {"repo": {"full_name": slug}, "ref": "main"},
                }]])
            return "[[]]"
        if args[:3] == ("pr", "view", "11"):
            return json.dumps({
                "state": "MERGED", "baseRefName": "main", "mergedAt": started,
                "headRefOid": pr_info["tip"], "headRefName": pr_info["branch"],
                "mergeCommit": {"oid": pr_info["merge"]}, "isCrossRepository": False,
            })
        if args[-1].startswith(f"repos/{slug}/pulls?"):
            return "[[]]"
        if args[-1] == f"repos/{slug}/pulls/11/commits?per_page=100":
            return json.dumps([[{"commit": {"message": f"Rebased PR\n\nX-Agent: codex/{TASK}"}}]])
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(git, "_gh", github)
    world.hands.write = provider
    world.hands.commits = True
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "placed.txt")
    assert code == 0, output.err
    record = world.supervise()
    assert (record["status"], record["error"]) == ("done", None)
    assert record["delivery_pr"] == f"{slug}#11"
    assert record["delivery_merge_sha"] == pr_info["merge"]


def test_placed_read_only_invalid_artifacts_keeps_finished_answer_and_reports_kept(world, local_origin, tmp_path, monkeypatch):
    """Defect class (#3494, cto-seatpin-rev1): an invalid artifact entry on a placed read-only run crashes
    run_placed_provider with placement_artifacts_invalid and discards the finished answer."""
    from lu_machinery.dispatcher import hands_serve

    world.bind_state()
    saved_ctx = os.environ.get(host_context.CONTEXT_ENV)
    real_exec = hands_serve.Host.exec

    def preserve_ctx(self, *args, **kwargs):
        try:
            return real_exec(self, *args, **kwargs)
        finally:
            if saved_ctx is not None:
                os.environ[host_context.CONTEXT_ENV] = saved_ctx

    monkeypatch.setattr(hands_serve.Host, "exec", preserve_ctx)
    real_export = placement.export_artifacts

    def export_with_symlink(root: Path, out: Path, **kwargs) -> None:
        root.mkdir(parents=True, exist_ok=True)
        bad = root / "bad-link"
        if not bad.is_symlink():
            bad.symlink_to(tmp_path / "nowhere")
        real_export(root, out, **kwargs)

    monkeypatch.setattr(placement, "export_artifacts", export_with_symlink)
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(worker.change_audit, "_alert", lambda key, text: alerts.append((key, text)))
    world.hands.deletes = True
    world.enable(("codex:read-only",))
    code, output = world.dispatch("--server", PEER, "--mode", "read-only", "--base", "origin/main")
    assert code == 0, output.err
    record = world.supervise()
    assert (record["status"], record["error"]) == ("done", None)
    assert record["result_sha256"] is not None
    assert Path(record["result_file"]).read_text().strip() != ""
    art = record["placement"]["artifacts"]
    assert art["state"] == "kept" and "placement_artifacts_invalid" in art["error"]
    assert art["count"] == 0 and "path" not in art
    assert art["omitted"] == {"symlink": [store.digest(b"bad-link")]}
    assert "symlink" in art["error"] and "bad-link" not in json.dumps(alerts)
    assert any(f"trash/{art['run']}" in msg and "placement_artifacts_invalid" in msg for _, msg in alerts)


def test_collect_recovery_failure_preserves_existing_commits_bundle_pointer(world, local_origin, tmp_path, monkeypatch):
    """Defect class (#3492 R2-F4): when collect_recovery fails on a run that already retained a commits-only bundle
    on main, overwriting recovery_bundle drops the retained bundle's path/sha256/size."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir(exist_ok=True)
    world.hands.exit_status = 1
    world.hands.commits = False
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "placed.txt")
    assert code == 0, output.err
    record = world.supervise()
    run = worker._open_placed_run(store.record_path(TASK), record)
    existing = {"path": f"{TASK}.artifacts/placed-{record['run_nonce']}.bundle", "sha256": "a" * 64, "size": 1234}
    with run._locked() as doc:
        doc["recovery_checked"] = False
        doc["recovery_bundle"] = dict(existing)
    monkeypatch.setattr(run, "_collect_recovery", Mock(side_effect=placement.PlacementError("placement_recovery_failed")))
    outcome = run.collect_recovery()
    assert outcome["state"] == "kept" and outcome["error"] == "placement_recovery_failed"
    assert outcome["path"] == existing["path"]
    assert outcome["sha256"] == existing["sha256"]
    assert outcome["size"] == existing["size"]


def test_exported_recovery_before_audit_before_returns_clean_manifest(tmp_path):
    """Defect class (#3492 R2-F5): a write launch refused before audit-before/provider start raises
    placement_recovery_failed and triggers a spurious kept state and alert."""
    from lu_machinery.dispatcher.hands_serve import Host, Refusal, ServeSettings

    settings = ServeSettings(
        state_root=tmp_path / "peer", server=PEER, repositories={}, wheel_sha256="0" * 64,
    )
    host = Host(settings, tmp_path / "settings.json")
    h = "a" * 64
    launch = host.launch_dir(h, 1)
    (host.run_dir(h) / "checkout").mkdir(parents=True)
    launch.mkdir(parents=True)

    # Pre-provider refusal (neither audit-before nor task.json exists): clean empty manifest.
    exported = host._exported_recovery(h, launch)
    manifest = json.loads((exported / placement.RECOVERY_META_BLOB).read_text(encoding="utf-8"))
    assert manifest == {
        "dirty": False, "untracked_only": False, "has_commits": False,
        "has_unfinished": False, "unbundled_count": 0, "bundle": None,
    }

    # If task.json exists (provider started) without valid audit-before, still fail closed.
    launch2 = host.launch_dir(h, 2)
    (launch2 / "out" / ".task").mkdir(parents=True)
    (launch2 / "out" / ".task" / "task.json").write_text("{}", encoding="utf-8")
    with pytest.raises(Refusal, match="placement_recovery_failed"):
        host._exported_recovery(h, launch2)


@pytest.mark.parametrize("later_main", [False, True], ids=["at_squash", "later_main"])
def test_placed_takeover_squash_merged_then_moved_to_new_main_settles_done(
    world, local_origin, tmp_path, monkeypatch, later_main,
):
    """Defect class (#3505 R1-F1, R2-F8): a placed --branch takeover whose PR was squash-merged and which then
    reset to main (either at the squash commit or at a later main commit) settles failed (not_descendant)."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    remote = local_origin
    identity = ("-c", "user.name=Peer", "-c", "user.email=peer@example.invalid")
    slug = "agentic-machinery/machinery"
    # Create an existing PR branch ahead of main for --branch takeover.
    run_git(world.repo, "checkout", "-q", "-b", "takeover-pr", "origin/main")
    (world.repo / "placed.txt").write_text("initial pr\n")
    run_git(world.repo, "add", "placed.txt")
    run_git(world.repo, *identity, "commit", "-qm", "Initial takeover PR")
    real_git = git._verification_git
    real_git(world.repo, "push", "--quiet", "--", str(remote), "HEAD:refs/heads/takeover-pr")
    run_git(world.repo, "checkout", "-q", "main")
    run_git(world.repo, "fetch", "-q", "origin")

    monkeypatch.setattr(git, "_repo_and_base", lambda record: (slug, record["worktree_base_ref"].split("/", 1)[1]))
    monkeypatch.setattr(git, "_accepted_prs", lambda *_: [12])
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir(exist_ok=True)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)

    real_popen = subprocess.Popen
    pr_info: dict[str, str] = {}

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        cwd, stdout = kwargs["cwd"], kwargs["stdout"]
        (cwd / "placed.txt").write_text("updated takeover\n")
        run_git(cwd, "add", "placed.txt")
        run_git(cwd, *identity, "commit", "-qm", f"Finish takeover\n\nX-Agent: codex/{TASK}")
        tip = run_git(cwd, "rev-parse", "HEAD")
        real_git(cwd, "push", "--quiet", "--", str(remote), "HEAD:refs/heads/takeover-pr")
        merge = run_git(remote, *identity, "commit-tree", tip + "^{tree}", "-p", "main", "-m", "Squash #12")
        run_git(remote, "update-ref", "refs/heads/main", merge)
        if later_main:
            later = run_git(remote, *identity, "commit-tree", tip + "^{tree}", "-p", merge, "-m", "Unrelated PR #13")
            run_git(remote, "update-ref", "refs/heads/main", later)
        run_git(remote, "update-ref", "refs/pull/12/head", tip)
        run_git(remote, "update-ref", "-d", "refs/heads/takeover-pr")
        # Worker moves its worktree onto the squash-merged main commit (not a descendant of start on PR branch).
        run_git(cwd, "fetch", "-q", str(remote), "main")
        run_git(cwd, "reset", "-q", "--hard", "FETCH_HEAD")
        pr_info.update(tip=tip, merge=merge)
        Path(argv[1]).write_text('Done.\nchanges: {"files":["placed.txt"],"outside":[]}')
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n')
        return SimpleNamespace(returncode=0)

    def github(*args, missing_commit=False):
        started = store.read(TASK)["started_at"]
        if missing_commit:
            raise AssertionError(f"must not query commits/pulls for upstream commit: {args}")
        if args[:3] == ("pr", "view", "12"):
            return json.dumps({
                "state": "MERGED", "baseRefName": "main", "mergedAt": started,
                "headRefOid": pr_info["tip"], "headRefName": "takeover-pr",
                "mergeCommit": {"oid": pr_info["merge"]}, "isCrossRepository": False,
            })
        if args[-1].startswith(f"repos/{slug}/pulls?"):
            return json.dumps([[{
                "number": 12, "state": "closed", "merged_at": started, "merge_commit_sha": pr_info["merge"],
                "head": {"ref": "takeover-pr", "sha": pr_info["tip"], "repo": {"full_name": slug}},
                "base": {"ref": "main", "repo": {"full_name": slug}},
            }]])
        if args[-1] == f"repos/{slug}/pulls/12/commits?per_page=100":
            return json.dumps([[{"commit": {"message": f"Finish takeover\n\nX-Agent: codex/{TASK}"}}]])
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(git, "_gh", github)
    world.hands.write = provider
    world.hands.commits = True
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--branch", "takeover-pr", "--owned-path", "placed.txt")
    assert code == 0, output.err
    record = world.supervise()
    assert (record["status"], record["error"]) == ("done", None)
    assert record["delivery_pr"] == f"{slug}#12"
    assert record["delivery_merge_sha"] == pr_info["merge"]


@pytest.mark.parametrize(
    ("brief", "peer_action", "expected_status", "expected_error"),
    [
        ("Card: #3494\nDelivery: report\n\nInspect the code.", "clean", "done", None),
        ("Card: #3494\nDelivery: report-only\n\nInspect the code.", "clean", "done", None),
        ("Card: #3494\nDelivery: full-send\n\nChange the code.", "clean", "no_deliverable", "placement_commits_missing"),
        ("Card: #3494\nDelivery: report\n\nInspect the code.", "dirty", "no_deliverable", "placement_commits_missing"),
        ("Card: #3494\nDelivery: report\n\nInspect the code.", "unpushed_commit", "failed", "placement_landing_refused:unpublished_commit"),
    ],
)
def test_placed_report_only_delivery_follows_same_settlement_rule(
    world, local_origin, tmp_path, monkeypatch, brief, peer_action, expected_status, expected_error,
):
    """Defect class (#3494 AC-04): placed report-only runs settle no_deliverable on clean exit, or accept dirty/unpublished peer state."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

    remote = local_origin
    identity = ("-c", "user.name=Peer", "-c", "user.email=peer@example.invalid")
    monkeypatch.setattr(git, "_repo_and_base", lambda record: ("agentic-machinery/machinery", "main"))
    monkeypatch.setattr(git, "_accepted_prs", lambda *_: [])
    monkeypatch.setattr(git, "merged_delivery", lambda *_a, **_kw: None)
    monkeypatch.setattr(git, "open_scoped_pr_delivery", lambda *_a, **_kw: None)
    monkeypatch.setattr(git, "_require_public_push", lambda *_: None)
    monkeypatch.setattr(git, "_gh", lambda *_a, **_kw: "[[]]")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_BASE", tmp_path / "var-tmp")
    monkeypatch.setattr(worker.scratch.environment, "TASK_SCRATCH_PATH_MAX", 4096)
    (tmp_path / "var-tmp").mkdir(exist_ok=True)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "no-host-binding.json")
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)
    monkeypatch.delenv("LU_PLACED_LAUNCH", raising=False)
    for name in (host_context.CONTEXT_ENV, PRODUCT_ROOT_ENV):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)

    real_popen = subprocess.Popen
    answer = "Placed report findings."

    def provider(argv, **kwargs):
        if argv[:1] != [sys.executable]:
            return real_popen(argv, **kwargs)
        cwd, stdout = kwargs["cwd"], kwargs["stdout"]
        if peer_action == "dirty":
            (cwd / "placed.txt").write_text("uncommitted edit\n")
        elif peer_action == "unpushed_commit":
            (cwd / "placed.txt").write_text("local commit\n")
            run_git(cwd, "add", "placed.txt")
            run_git(cwd, *identity, "commit", "-qm", f"Unpublished\n\nX-Agent: codex/{TASK}")
        Path(argv[1]).write_text(answer + '\nchanges: "none"')
        stdout.write(b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n')
        return SimpleNamespace(returncode=0)

    world.hands.write = provider
    world.hands.commits = peer_action == "unpushed_commit"
    world.enable(("codex:workspace-write",))
    code, output = world.dispatch("--server", PEER, "--mode", "workspace-write", "--base", "origin/main",
                                  "--owned-path", "placed.txt", "--prompt", brief)
    assert code == 0, output.err
    record = world.supervise()
    assert (record["status"], record["error"]) == (expected_status, expected_error)
    if expected_status == "done":
        assert record.get("no_deliverable_reason") is None
        assert Path(record["result_file"]).read_text(encoding="utf-8") == answer
        assert record["worktree_dirty_on_exit"] is False
        assert record["commits_ahead"] == 0
    if peer_action == "unpushed_commit":
        # Main must never auto-push an unpublished commit from a report-only run.
        assert not run_git(remote, "branch", "--list", record["worktree_branch"])


def test_main_records_peer_silence_once_then_resumption_on_last_check(world, monkeypatch):
    """A placed provider is invisible to the main watchdog until check forwards its own samples."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery.fleet_comms.notify import DeliveryReceipt, FleetCommsNotifier

    world.enable()
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    now = datetime.now(UTC)
    first = (now - timedelta(minutes=18)).isoformat()
    recent = now.isoformat()
    original = world.hands.check
    samples = iter(enumerate([(first, first), (first, recent), (first, recent)]))
    sent = Mock(return_value=DeliveryReceipt(True, "fleet-comms", "orderer", "receipt"))
    monkeypatch.setattr(FleetCommsNotifier, "send", sent)

    def check(h):
        if item := next(samples, None):
            index, sample = item
            if index == 1:
                sent.assert_not_called()
                assert store.read(TASK)["last_output_at"] == first
            return placement.CheckReply(False, {1: placement.LaunchState(True, True, "passed", False)}, {1: sample})
        reply = original(h)
        return placement.CheckReply(reply.fence, reply.launches, {1: (recent, recent)})

    monkeypatch.setattr(world.hands, "check", check)
    record = world.supervise()
    sent.assert_called_once()
    assert first in sent.call_args.kwargs["body"] and "/launches/1/out/stdout" in sent.call_args.kwargs["body"]
    assert record["last_output_at"] == recent
    assert record["silence_alert"]["outcome"] == "resumed"


def test_a_waiting_job_shows_the_reading_and_its_limit(world, queued_peer, monkeypatch, capsys):
    """The status and the queue's line hide the disk that holds a job back, or keep showing it after the cause changed."""
    thresholds = dispatch_admission.load_thresholds

    def enforced(*args, **kwargs):
        limits = thresholds(*args, **kwargs)
        return replace(limits, server_full=replace(limits.server_full, enforce=True))

    monkeypatch.setattr(dispatch_admission, "load_thresholds", enforced)
    idle = {"load_per_cpu": 0.1, "cpu_avg10": 0, "cpu_avg60": 0, "io_full_avg60": 0, "sample_age_s": 0}
    for key, value in {**idle, "io_full_avg60": 28}.items():
        monkeypatch.setitem(world.hands.capabilities, key, value)
    assert queued_peer("first") == 0
    shown = queue.find("first")
    assert (shown["limits"], shown["limits_text"]) == (["disk_busy"], "disk_busy (28 % of 7 %)")
    [ticket] = queue.tickets()
    capsys.readouterr()
    queue.Queued(ticket).report()
    assert "(limit hit: disk_busy (28 % of 7 %))" in capsys.readouterr().err
    assert queue._still_waiting(ticket, account_pinned=False)

    monkeypatch.setitem(world.hands.capabilities, "io_full_avg60", 0)
    monkeypatch.setitem(world.hands.capabilities, "cpu_avg60", 45)
    assert not queue._still_waiting(ticket, account_pinned=False)  # a full try renews the reason
    assert queued_peer("first", retry=True) == os.EX_TEMPFAIL
    assert queue.find("first")["limits_text"] == "cpu_busy (45 % of 30 %)"
    monkeypatch.setitem(world.hands.capabilities, "available_memory_bytes", 1)
    assert queued_peer("first", retry=True) == os.EX_TEMPFAIL
    assert "limits_text" not in queue.find("first")


@pytest.mark.parametrize(("reason", "closed"), [
    ("snapshot_stale", True), ("snapshot_stale", False), ("repositories_unreported", False),
    ("hello_mismatch", False), ("load_above_aim", False),
])
def test_a_pinned_start_keeps_its_turn_until_a_fresh_hello_allows_placement(world, queued_peer, monkeypatch, reason, closed):
    """The head retries an unchanged reading or loses its place after load or a planned closure."""

    snapshot = placement.PlacementConfiguration.snapshot
    if closed:
        until = _close(world)
        assert queued_peer("first") == 0
        assert queue.find("first")["closed_until"] == until
        _close(world, expired=True)
    else:
        with monkeypatch.context() as busy:
            busy.setitem(world.hands.capabilities, "available_memory_bytes", 1)
            assert queued_peer("first") == 0
    [original] = queue.tickets()

    with monkeypatch.context() as refused:
        if reason == "snapshot_stale":
            refused.setattr(placement.PlacementConfiguration, "snapshot",
                            lambda *args: replace(snapshot(*args), taken_at=time.monotonic() - 3600))
        else:
            refused.setattr(world.hands, "capabilities", {
                "repositories_unreported": {"repositories": None},
                "hello_mismatch": {"protocol_version": 2},
                "load_above_aim": {"load_per_cpu": 10.0},
            }[reason])
        assert queued_peer("first", retry=True) == os.EX_TEMPFAIL
        [waiting] = queue.tickets()
        assert waiting["limits"] == [reason] and waiting["queued_at"] == original["queued_at"]
        assert queue.find("first")["limits_since"] == waiting["limits_since"] >= original["queued_at"]
        assert queue._still_waiting(waiting, account_pinned=False)
        assert not world.hands.asked and not world.index.count(PEER)
        assert store.read("first", missing_ok=True) is None
        assert queued_peer("next") == 0
        assert queue.find("next")["position"] == 2
    assert not queue._still_waiting(waiting, account_pinned=False)
    assert queued_peer("first", retry=True) == 0
    assert store.read("first", original["run_nonce"])["server"] == PEER and len(world.hands.asked) == 1

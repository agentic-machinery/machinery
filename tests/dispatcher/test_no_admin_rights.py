"""Lesson workers must lose setuid privileges on both sides of placement."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery.dispatcher import placement, store, worker
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.orchestration import dispatch_isolation as isolation
from tests.dispatcher.conftest import run_git

TASK = "cto-test-run"
NONCE = "0123456789abcdef0123456789abcdef"

LESSONS = {"kube-dojo": "kube-dojo/kube-dojo.github.io", "kubedojo-labs": "kube-dojo/kubedojo-labs"}
AGENTS = ("claude", "codex", "agy", "cursor", "opencode", "grok")
PROBE = """
import json, os, pathlib, subprocess, sys
assert not {"DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK", "TMUX", "TMUX_PANE"} & os.environ.keys()
status = subprocess.check_output(["cat", "/proc/self/status"], text=True, timeout=5)
bit = next(line.split()[1] for line in status.splitlines() if line.startswith("NoNewPrivs:"))
pathlib.Path("started").write_text(json.dumps([bit, sys.argv[1:], os.environ.get("TMUX_TMPDIR")]))
"""


def _supervisor(root, agent, repo, fault):
    """Run in a disposable process. The kernel flag is irreversible even after the test ends."""
    from lu_machinery import host_context

    host_context.DEFAULT_PATH = root / "absent-host-binding"
    tasks = root / "tasks"
    (tasks / "logs").mkdir(parents=True)
    os.environ["LU_TASKS_DIR"] = str(tasks)
    os.environ.pop("TRACEPARENT", None)
    run_git(root, "init", "-b", "main")
    run_git(root, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-m", "base")
    spec = TaskSpec(TASK, agent, "fixture", None, "workspace-write", root, root / "input", tasks / "result")
    spec.prompt_file.write_bytes(b"Test the lesson.")
    record = store.new_record(spec, {"key": repo, "github": LESSONS.get(repo, "example/other")}, "main",
                              run_git(root, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(tasks / f"{TASK}.prompt")
    path = store.create(record, spec.prompt_file.read_bytes())
    worker.headroom.check_plan = worker.headroom.check_runtime = lambda *a, **k: None
    worker._reap_settled = lambda *a, **k: None
    worker._allowance = lambda *a: {}
    worker.scratch.start = lambda *a: None
    worker._push_gate_refusal = lambda *_: None
    worker.admission.claude_launch = lambda spec, invocation, **kw: invocation
    env = {"PATH": os.defpath, "TMPDIR": str(root)}
    if repo in LESSONS:
        env.update(DBUS_SESSION_BUS_ADDRESS="bus", XDG_RUNTIME_DIR="run", SSH_AUTH_SOCK="ssh", TMUX="old", TMUX_PANE="1")
    worker._provider_env = lambda spec: env
    worker.runtime_context.build = lambda spec, env: Invocation(
        [sys.executable, "-c", PROBE, agent, "$LITERAL", "two words"], None, env, None)
    if fault == "kernel":
        isolation._set_no_new_privs = lambda: False
    if fault == "config":
        isolation._NO_ADMIN_REPOSITORIES = "missing.json"
    worker.supervise(path, hard_timeout=15)


def _run(tmp_path, agent, repo, fault="none"):
    subprocess.run([sys.executable, "-E", "-m", "tests.dispatcher.test_no_admin_rights", str(tmp_path), agent, repo, fault],
                   check=True, timeout=30)
    return json.loads((tmp_path / "tasks" / f"{TASK}.json").read_bytes())


@pytest.mark.parametrize("agent", AGENTS)
def test_provider_and_grandchild_cannot_gain_privileges(tmp_path, agent):
    record = _run(tmp_path, agent, "kube-dojo")
    assert (tmp_path / "started").exists(), record["error"]
    bit, argv, tmux = json.loads((tmp_path / "started").read_bytes())
    assert bit == "1"
    assert ("--no-server" in argv) == (agent == "agy")
    assert tmux == str(tmp_path)


@pytest.mark.parametrize("repo", ["machinery", "machinery-infra", "learn-ukrainian"])
def test_other_workers_keep_provider_arguments_and_privileges(tmp_path, repo):
    record = _run(tmp_path, "agy", repo)
    assert (tmp_path / "started").exists(), record["error"]
    inherited = next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                     if line.startswith("NoNewPrivs:"))
    assert json.loads((tmp_path / "started").read_bytes()) == [inherited, ["agy", "$LITERAL", "two words"], None]


@pytest.mark.parametrize("fault", ["kernel", "config"])
def test_refusal_precedes_provider_start(tmp_path, fault):
    record = _run(tmp_path, "codex", "kubedojo-labs", fault)
    assert not (tmp_path / "started").exists()
    assert record["status"] == "failed" and record["never_started_reason"]
    assert "sudo" in record["error"]


def _upload(tmp_path, monkeypatch, repo):
    monkeypatch.setattr(placement.write_boundary, "github_networks", lambda: ("192.0.2.0/24",))
    spec = TaskSpec(TASK, "codex", "fixture", "high", "read-only", tmp_path, tmp_path / "prompt", tmp_path / "final")
    spec.prompt_file.write_bytes(b"Review the lesson.")
    record = dict(repo=repo, run_nonce=NONCE, hard_timeout=60, silence_timeout=30, initial_response_timeout=15)
    return placement.launch_blobs(spec, record)


def test_protected_upload_requires_a_peer_that_recognizes_the_restriction(tmp_path, monkeypatch):
    blobs = _upload(tmp_path, monkeypatch, "kube-dojo")
    assert placement.validate_request(blobs, TASK, NONCE)["no_admin"] is True
    assert "no_admin" not in json.loads(_upload(tmp_path, monkeypatch, "machinery")["spec"])


@pytest.mark.parametrize("legacy", [True, False])
def test_peer_refuses_before_provider_even_for_older_upload(tmp_path, monkeypatch, legacy):
    from tests.dispatcher.test_hands_ssh import H, PeerHost

    origin = "https://github.com/kube-dojo/kubedojo-labs.git" if legacy else "https://example.invalid/org/repo.git"
    peer = PeerHost(tmp_path / "peer", monkeypatch, origin=origin)
    blobs = _upload(tmp_path, monkeypatch, "machinery" if legacy else "kube-dojo")
    launched = peer.launch(1, inputs=blobs)
    monkeypatch.setenv("INVOCATION_ID", launched["invocation_id"])
    monkeypatch.setattr(isolation, "_set_no_new_privs", lambda: False, raising=False)
    monkeypatch.setattr(worker, "run_placed_provider", lambda **kw: pytest.fail("unprotected peer launch"))
    assert peer.host.exec(H, 1) == 2
    assert "sudo" in (peer.host.launch_dir(H, 1) / "out/stderr").read_text()


if __name__ == "__main__":
    _supervisor(Path(sys.argv[1]), *sys.argv[2:])

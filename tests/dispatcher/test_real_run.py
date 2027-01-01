"""One task from order to settled result through the real dispatcher, and one bad order refused.

Defect class: the parts of the dispatcher pass their own tests but do not work together. Nothing of the dispatcher is
replaced: the command line, the detached supervisor, the Claude adapter, Git and settlement run as shipped. Only the
``claude`` program is a stand-in, and every command runs in a sandbox without network, host binding or login, in which
only this test's directory is writable. ``docs/runbooks/dispatcher-real-run.md`` says when to run it and what it omits.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lu_machinery.common.repo_root import machinery_root
from tests.dispatcher.conftest import DOCTOR_NOT_FETCHED
from tests.dispatcher.worker_reap import pids_under
from tests.wait_helpers import wait_until

MODEL = "claude-opus-5-6"
PRODUCT_TREE = Path(__file__).resolve().parents[1] / "fixtures/product_tree"

# Delivers like a write worker, then replies as real runs have: over two messages (#2015), with an issue reference among
# the outside resources (#3167).
CLAUDE = f"""#!{sys.executable}
import json, pathlib, subprocess, sys
if sys.argv[1:] == ["doctor"]:
    sys.exit(print({DOCTOR_NOT_FETCHED!r}))
sys.stdin.read()
pathlib.Path("delivered.txt").write_text("delivered\\n")
for args in (["add", "delivered.txt"], ["commit", "-qm", "deliver"], ["push", "-q", "origin", "HEAD"]):
    subprocess.run(["git", *args], check=True)
last = 'second part\\nchanges: {{"files":["delivered.txt"],"outside":["issue #3167"]}}'
for number, text in enumerate(("first part, ", last)):
    print(json.dumps({{"type": "assistant", "parent_tool_use_id": None, "message": {{
        "id": str(number), "model": "{MODEL}", "content": [{{"type": "text", "text": text}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": last,
                  "modelUsage": {{"{MODEL}": {{"inputTokens": 1, "outputTokens": 1}}}}}}))
"""


class World:
    """A throwaway host: state, home, one repository with its origin, and the stand-in provider."""

    def __init__(self, root: Path) -> None:
        self.root, self.repo, self.origin = root, root / "repos/demo", root / "origin.git"
        self.tasks = root / "state/batch_state/tasks"
        home, var_tmp, tools = root / "home", root / "var-tmp", root / "bin"
        for path in (self.tasks, home / ".claude", var_tmp, tools):
            path.mkdir(parents=True)
        (home / "config").mkdir(mode=0o700)
        (tools / "claude").write_text(CLAUDE)
        (tools / "claude").chmod(0o755)
        # Without the Node pin: the machine that runs this check need not have that version.
        shutil.copytree(PRODUCT_TREE, self.repo, ignore=shutil.ignore_patterns(".nvmrc"))
        self.git(self.repo, "init", "-qb", "main")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "start")
        self.git(root, "clone", "-q", "--bare", str(self.repo), str(self.origin))
        self.git(self.repo, "remote", "add", "origin", str(self.origin))
        self.git(self.repo, "fetch", "-q", "origin")
        # Someone lands a change that this clone has not fetched yet.
        tree = self.git(self.origin, "rev-parse", "main^{tree}")
        self.main = self.git(self.origin, "commit-tree", tree, "-p", "main", "-m", "landed since")
        self.git(self.origin, "update-ref", "refs/heads/main", self.main)
        row = {"local_name": "demo", "github": str(self.origin), "transport": "file", "role": "public-demo",
               "worktree_registry": ".worktrees/registry.json"}
        default = {"default": True, "local_name": "product", "github": "example/product", "role": "public-monorepo"}
        (home / "fleet_repos.yaml").write_text(yaml.safe_dump({"repos": {"product": default, "demo": row}}))
        (home / "profile.json").write_text(json.dumps({
            "schema": "lu-machinery.profile", "version": 1, "profile_id": "demo", "github_slug": "example/product",
            "config": {"fleet_repos": "fleet_repos.yaml"}}))
        nowhere = "http://127.0.0.1:1"
        env = {
            "PATH": f"{tools}:/usr/bin:/bin", "HOME": home, "LANG": "C.UTF-8", "LU_CONFIG_DIR": home / "config",
            "LU_PROFILE_PATH": home / "profile.json", "LU_STATE_ROOT": root / "state", "LU_TASKS_DIR": self.tasks,
            "FLEET_COMMS_ROOT": root / "state/comms", "LU_REPOS_ROOT": root / "repos", "LU_PRODUCT_ROOT": self.repo,
            "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": self.repo, "LEARN_UKRAINIAN_PYTHON": sys.executable,
            "LU_MONITOR_LOOPBACK": nowhere, "DELEGATE_MONITOR_API": nowhere, "TOOL_TIMING_API_URL": nowhere,
            # No host slice in here; and the load of the host must not decide whether the check passes.
            "LU_DISPATCH_ISOLATION": "fallback", "LU_TEST_DISPATCH_HEALTHY_HOST": "1", "PYTEST_CURRENT_TEST": "real run",
        }
        code = [str(path) for path in (sys.base_prefix, sys.prefix, machinery_root().parent)]
        self.sandbox = [
            "bwrap", "--die-with-parent", "--unshare-net", "--ro-bind", "/", "/", "--dev", "/dev",
            "--dev-bind", "/proc", "/proc", "--tmpfs", "/tmp", "--bind", str(var_tmp), "/var/tmp",
            *(["--tmpfs", "/etc/machinery"] if Path("/etc/machinery").is_dir() else []),
            *(word for path in code for word in ("--ro-bind", path, path)), "--bind", str(root), str(root),
            "--chdir", str(self.repo), "--clearenv", *(word for item in env.items() for word in ("--setenv", *map(str, item))),
            sys.executable, "-I",
        ]

    @staticmethod
    def git(cwd: Path, *args: str) -> str:
        identity = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
                    for key, value in (("NAME", "someone"), ("EMAIL", "someone@example.invalid"))}
        return subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **identity}, check=True, capture_output=True,
                              text=True, timeout=30).stdout.strip()

    def python(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*self.sandbox, *args], capture_output=True, text=True, timeout=60, check=False)

    def dispatch(self, task_id: str, *args: str) -> subprocess.CompletedProcess[str]:
        return self.python("-m", "lu_machinery.dispatch", "dispatch", "--agent", "claude", "--model", MODEL, "--repo", "demo",
                           "--task-id", task_id, "--prompt", "Write delivered.txt.", "--owned-path", "delivered.txt",
                           "--worktree", "--hard-timeout", "60", *args)


@pytest.fixture
def world(tmp_path: Path) -> World:
    world = World(tmp_path)
    ran = world.python("-c", "from lu_machinery.common.repo_root import machinery_root; print(machinery_root())")
    assert ran.stdout.strip() == str(machinery_root()), f"this interpreter runs another checkout's dispatcher: {ran}"
    return world


def test_an_order_becomes_a_settled_delivery(world):
    """Defect class: a repaired part breaks the way from order to settled result."""
    ordered = world.dispatch("real-run", "--mode", "workspace-write")
    assert ordered.returncode == 0, ordered.stderr
    task_id, nonce = ordered.stdout.splitlines()
    waited = world.python("-m", "lu_machinery.dispatch", "wait", task_id, "--run-nonce", nonce, "--timeout", "45",
                          "--poll-interval", "0.1")
    assert waited.returncode == 0, waited.stdout + waited.stderr
    # The supervisor cleans up after it publishes the result, then ends.
    wait_until(lambda: not pids_under(str(world.root)), timeout=20, message="end of every process of the task")

    record = json.loads((world.tasks / "real-run.json").read_text())
    pushed = world.git(world.origin, "rev-parse", "claude/real-run")
    assert (record["status"], record["push_state"], record["head_sha"]) == ("done", "pushed", pushed)
    assert world.git(world.origin, "rev-parse", f"{pushed}^") == world.main, "the task started from an old main"
    assert world.git(world.origin, "log", "-1", "--format=%an <%ae>", pushed) == "Claude <claude@local.invalid>"
    assert record["resolved_model"] == MODEL
    assert (world.tasks / "real-run.result").read_text() == "first part, second part"
    audit = record["change_audit"]
    assert audit["reported"], "the worker's change report was lost"
    assert audit["reported"]["files"] == audit["actual"]["files"] == ["delivered.txt"]
    assert record["worktree_disposition"] == "removed" and not Path(record["worktree_path"]).exists()


def test_a_bad_order_is_refused_and_leaves_nothing(world):
    """Defect class: a bad order starts anyway, or its refusal leaves a task, branch, worktree or Git maintenance."""
    # Force automatic maintenance to run synchronously if _verification_git's fetch fails to disable it,
    # turning the detached background-process race into a deterministic failure.
    for key, value in (
        ("maintenance.auto", "true"),
        ("maintenance.autoDetach", "false"),
        ("maintenance.gc.enabled", "false"),
        ("maintenance.commit-graph.enabled", "true"),
        ("maintenance.commit-graph.auto", "1"),
    ):
        world.git(world.repo, "config", "--local", key, value)
    refused = world.dispatch("bad-order", "--mode", "read-only")  # it names a file to write, but may not write
    assert refused.returncode == 2 and "needs --mode workspace-write" in refused.stderr, refused
    assert not refused.stdout and not list(world.tasks.glob("bad-order*"))
    assert world.git(world.repo, "branch", "--format=%(refname:short)") == "main"
    assert not (world.repo / ".git/objects/info/commit-graphs").exists()
    assert not (world.repo / ".worktrees/dispatch").exists() and not pids_under(str(world.root))


def test_continued_writer_answers_in_its_session_and_keeps_both_results(world):
    """An ordinary start in place of a resume loses the conversation and the earlier answer."""
    world.sandbox[-2:-2] = ["--setenv", "SESSION_SEAT", "cto", "--setenv", "DISPATCH_MIN_METER_LAUNCH_INTERVAL_S", "0"]
    app = world.root / "home/.gemini/antigravity-cli"
    (app / "conversations").mkdir(parents=True)
    (app / "antigravity-oauth-token").write_text("fixture")
    provider = world.root / "bin/agy"
    provider.write_text(f"""#!{sys.executable}
import json, pathlib, subprocess, sys, uuid
app = pathlib.Path.home() / ".gemini/antigravity-cli/conversations"
message = sys.stdin.read()
previous = next((arg.split("=")[1] for arg in sys.argv if arg.startswith("--conversation=")), None)
sid = previous or str(uuid.uuid4())
file = app / (sid + ".db")
if previous:
    assert "What was the color?" in message
    answer = file.read_text()
    pathlib.Path("delivered.txt").write_text(answer)
    for args in (["add", "delivered.txt"], ["commit", "-qm", "deliver"], ["push", "-q", "origin", "HEAD"]):
        subprocess.run(["git", *args], check=True, timeout=10)
else:
    file.write_text("violet")
    answer = "recorded"
changes = json.dumps(dict(files=["delivered.txt"], outside=[])) if previous else '"none"'
print(json.dumps({{"event":"init", "conversation_id":sid, "init":{{"model":"gemini-4-neon-high"}}}}))
print(json.dumps({{"event":"step_update","step_update":{{"usage":{{"input_tokens":98,"cache_read_tokens":2}}}}}}))
print(json.dumps({{"event":"result","result":{{"status":"SUCCESS","conversation_id":sid,
    "response":answer + '\\nchanges: ' + changes, "usage":{{"input_tokens":98,"output_tokens":3}}}}}}))
""")
    provider.chmod(0o755)
    message = world.root / "question"
    message.write_text("What was the color?")

    def order(*args):
        issued = world.python("-m", "lu_machinery.dispatch", *args)
        assert issued.returncode == 0, issued.stderr
        task, nonce = issued.stdout.splitlines()
        waited = world.python("-m", "lu_machinery.dispatch", "wait", task, "--run-nonce", nonce,
                              "--timeout", "45", "--poll-interval", "0.1")
        assert waited.returncode == (1 if task == "writer" else 0), waited.stderr + waited.stdout
        wait_until(lambda: not pids_under(str(world.root)), timeout=20, message="end of dispatcher run")
        return json.loads((world.tasks / f"{task}.json").read_text())

    original = order("dispatch", "--agent", "agy", "--model", "gemini-4-neon-high", "--repo", "demo",
                     "--mode", "workspace-write", "--task-id", "writer", "--owned-path", "delivered.txt",
                     "--worktree", "--prompt", "Choose a color.", "--hard-timeout", "60")
    assert original["status"] == "no_deliverable"
    new = order("continue", "writer", "--message", str(message))
    assert new["session"]["id"] == original["session"]["id"]
    assert new["owned_paths"] == original["owned_paths"] == ["delivered.txt"]
    assert new["continued_from"]["run_nonce"] == original["run_nonce"]
    assert Path(original["result_file"]).read_text() == "recorded"
    assert Path(new["result_file"]).read_text() == "violet"

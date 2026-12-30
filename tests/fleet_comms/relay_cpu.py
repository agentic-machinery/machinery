"""Measure fresh authority processes on scratch state. Run from the checkout being measured.

See docs/runbooks/placement.md. The forge and the dispatcher launch are offline
fixtures as in test_placement_review_dispatch. No SSH, network or worker start.
"""

import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_SAMPLES = 20
_HEAD = "b" * 40
_WRITER = {"task": "scratch", "nonce": "a" * 32}
_REQUESTS = {
    "receive": {"verb": "receive", **_WRITER},
    "review-wait": {"verb": "review-wait", **_WRITER, "review_task": "child", "review_nonce": "e" * 32, "timeout": 1},
    "review-dispatch": {"verb": "review-dispatch", **_WRITER, "pr": 17, "head": _HEAD, "repo": "machinery",
                        "branch": "test", "agent": "agy", "model": "gemini-4-neon-high", "effort": "high",
                        "profile": "infra", "risk": "critical", "dry_run": True},
    "scope": {"verb": "scope", "task": "scratch"},
}

# The child starts with an empty environment except for fixture paths. As in
# tests/conftest.py, make the default host binding absent even on a bound host.
_ENTRY = """
import json, os, resource, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, os.getcwd())
from lu_machinery import host_context
host_context.DEFAULT_PATH = Path(os.environ["HOME"]) / "absent"
from lu_machinery.fleet_comms import peer_relay
verb = json.loads(os.environ["SSH_ORIGINAL_COMMAND"])["verb"]
if verb.startswith("review-"):
    from lu_machinery.orchestration import fleet_repos, pr_ownership
    pr_ownership._gh_pr = lambda *a, **kw: dict(number=17, headRefOid="b"*40, headRefName="test",
                                               state="OPEN", isCrossRepository=False)
    fleet_repos.resolve_active_fleet_repo = lambda key: SimpleNamespace(active_github="example/test")
if verb == "review-dispatch":
    from lu_machinery.dispatcher import cli, git
    peer_relay._configure_authority_host_context = lambda code: None
    git.resolve_repo = lambda key: (Path(os.environ["HOME"]), {})
    cli._initialize_process_roots = lambda: None
    def plan(args, submission=None):
        assert args.dry_run and args.pr == 17 and args.require_review_verdict
        print(json.dumps({"start_sha": args.pinned_head}))
        return 0
    cli._dispatch = plan
status = peer_relay.main(["--server", "review-peer"])
children = resource.getrusage(resource.RUSAGE_CHILDREN)
print(children.ru_utime + children.ru_stime, file=sys.stderr)
sys.exit(status)
"""


def _cpu() -> float:
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    return used.ru_utime + used.ru_stime


def _measure(root: Path) -> None:
    tasks = root / "tasks"
    tasks.mkdir()
    writer = dict(schema_version=2, task_id="scratch", run_nonce=_WRITER["nonce"], status="running",
                  mode="workspace-write", placement={"server": "review-peer"}, repo="machinery",
                  repository="example/test", worktree_branch="test", model="gpt-6.2-sol")
    child = dict(schema_version=2, task_id="child", run_nonce="e" * 32, status="running", mode="read-only",
                 parent_task_id="scratch", parent_run_nonce=writer["run_nonce"], repository="example/test",
                 review_branch="test", require_review_verdict=True, pinned_head=_HEAD, pr=17)
    for record in (writer, child):
        (tasks / f"{record['task_id']}.json").write_text(json.dumps(record))
    env = {"HOME": str(root), "LU_STATE_ROOT": str(root), "LU_TASKS_DIR": str(tasks),
           "FLEET_COMMS_ROOT": str(root / "plane"), "PATH": os.defpath}
    samples: dict[str, list[tuple[float, float, float, float]]] = {verb: [] for verb in _REQUESTS}
    expected = {"receive": ("delivery", None), "review-wait": ("status", "running"),
                "review-dispatch": ("start_sha", _HEAD), "scope": ("status", "running")}
    # One untimed round creates the database and warms bytecode caches.
    for index in range(_SAMPLES + 1):
        for verb, request in _REQUESTS.items():
            start, cpu = time.monotonic(), _cpu()
            result = subprocess.run(
                [sys.executable, "-I", "-c", _ENTRY], env={**env, "SSH_ORIGINAL_COMMAND": json.dumps(request)},
                input="Offline review", capture_output=True, text=True, timeout=30, check=False,
            )
            total, wall = _cpu() - cpu, time.monotonic() - start
            if result.returncode != (124 if verb == "review-wait" else 0):
                raise RuntimeError(f"{verb} exited {result.returncode}: {result.stderr} {result.stdout}")
            reply = json.loads(result.stdout)
            key, value = expected[verb]
            if reply[key] != value:
                raise RuntimeError(f"unexpected {verb} response")
            if index:
                children = float(result.stderr.splitlines()[-1])
                samples[verb].append((total - children, children, total, wall))
    print("verb n self_s waited_children_s total_cpu_s wall_s")
    means = {}
    for verb, rows in samples.items():
        values = [sum(column) / len(rows) for column in zip(*rows, strict=True)]
        print(verb, len(rows), *(f"{value:.6f}" for value in values))
        means[verb] = values[2]
    known = 42 * means["receive"] + 13 * means["review-wait"] + 4 * means["review-dispatch"]
    print(f"known_59_cpu_s={known:.3f} with_11_scope_cpu_s={known + 11 * means['scope']:.3f}")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.environ["LU_TASK_SCRATCH"]) as scratch:
        _measure(Path(scratch))

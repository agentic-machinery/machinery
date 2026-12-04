"""The installed dispatcher runs from a linked product worktree without a product re-exec (machinery #100).

``exec_primary`` replaces an in-tree dispatcher with its primary checkout's entry point;
installed code stays in its own process (``lu_machinery/dispatcher/primary.py``). This
runs the release wheel, installed alone into a fresh virtual environment, with the drill's
read-only dry-run command from a linked worktree of a product checkout. That checkout holds
a decoy ``lu_machinery`` package whose ``dispatch.py`` entry would mark and exit if anything
executed or imported it. Import tracing (``PYTHONVERBOSE``) names every module file loaded.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import get_args

from tests.helpers import current_sol
from tests.helpers.wheel import install_release, release_wheel

CURRENT_SOL = current_sol()

REPO_ROOT = Path(__file__).resolve().parents[2]
_PRODUCT_TREE = REPO_ROOT / "tests" / "fixtures" / "product_tree"
_DECOY = 'import pathlib, sys\npathlib.Path(__file__).with_suffix(".ran").touch()\nsys.exit(97)\n'
_CODE_OBJECT = re.compile(r"^# code object from '(?P<path>[^']+)'$", re.MULTILINE)
# The entry, the re-exec decision, the command line, repository resolution and the root rule.
_EXECUTED = ("dispatch", "dispatcher/primary", "dispatcher/cli", "dispatcher/git", "common/repo_root")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["/usr/bin/git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()


def test_installed_dispatch_from_linked_product_worktree_stays_installed(tmp_path):
    python = install_release(release_wheel(REPO_ROOT, tmp_path), tmp_path / "venv", dependencies=True)
    site = (
        Path(
            subprocess.run(
                [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )
        / "lu_machinery"
    )

    primary = tmp_path / "product"
    shutil.copytree(_PRODUCT_TREE, primary)
    decoy = primary / "lu_machinery"
    decoy.mkdir()
    (decoy / "__init__.py").write_text(_DECOY, encoding="utf-8")
    (decoy / "dispatch.py").write_text(_DECOY, encoding="utf-8")
    _git(primary, "init", "-q", "-b", "main")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "product")
    origin = tmp_path / "origin.git"
    _git(primary, "clone", "--bare", "-q", ".", str(origin))
    _git(primary, "remote", "add", "origin", str(origin))
    head = _git(primary, "rev-parse", "HEAD")
    linked = tmp_path / "product-linked"
    _git(primary, "worktree", "add", "-q", "-b", "feature", str(linked))
    assert (linked / ".git").is_file()
    assert (linked / "lu_machinery" / "dispatch.py").is_file()

    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "TMPDIR": str(tmp_path),
        "LANG": "C.UTF-8",
        "PYTHONVERBOSE": "1",
        "LEARN_UKRAINIAN_PYTHON": str(python),
        "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": str(primary),
        "LU_STATE_ROOT": str(tmp_path),
        "LU_PRODUCT_ROOT": str(linked),
    }
    result = subprocess.run(
        [
            str(python),
            "-P",
            "-m",
            "lu_machinery.dispatch",
            "dispatch",
            "--agent",
            "sol",
            "--model",
            CURRENT_SOL,
            "--effort",
            "high",
            "--mode",
            "read-only",
            "--repo",
            "public",
            "--worktree",
            "--prompt",
            "Report repository identity and resolved machinery version; change nothing.",
            "--dry-run",
        ],
        cwd=linked,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    errors = [line for line in result.stderr.splitlines() if line.startswith("dispatcher: ")]
    assert result.returncode == 0, "\n".join(errors) or result.stderr[-4000:]
    plan = json.loads(result.stdout)
    # The linked worktree's product resolves to its primary checkout, at the planned start.
    assert Path(plan["worktree"]).parents[1] == primary / ".worktrees" / "dispatch"
    assert Path(plan["record_path"]).parent == tmp_path / "batch_state" / "tasks"
    assert plan["start_sha"] == head
    # The dry-run creates nothing.
    assert not (primary / ".worktrees").exists()
    assert not (primary / "batch_state").exists()
    assert not (tmp_path / "batch_state").exists()
    assert not any(home.iterdir())
    assert _git(primary, "status", "--porcelain") == ""
    assert _git(linked, "status", "--porcelain") == ""
    # No checkout copy ran: not by re-exec, not by import.
    assert not list(decoy.glob("*.ran")) and not list((linked / "lu_machinery").glob("*.ran"))
    sources = {_source(Path(match["path"])) for match in _CODE_OBJECT.finditer(result.stderr)}
    machinery = {path for path in sources if "lu_machinery" in path.parts}
    outside = sorted(str(path) for path in machinery if not path.is_relative_to(site))
    assert outside == [], outside
    expected = {site / f"{module}.py" for module in _EXECUTED}
    assert expected <= machinery, sorted(map(str, expected - machinery))
    checkouts = (primary, linked, REPO_ROOT)
    assert not [str(path) for path in sources if any(path.is_relative_to(root) for root in checkouts)]


# What help may load: the entry, the re-exec decision with the root rule it reads (which installs the redacted environment), the command line.
_HELP_MODULES = {
    "lu_machinery", "lu_machinery.common", "lu_machinery.common.repo_root", "lu_machinery.dispatch",
    "lu_machinery.dispatcher", "lu_machinery.dispatcher.cli", "lu_machinery.dispatcher.primary", "lu_machinery.lib.redacted_environ",
}
_HELP_PROBE = """
import contextlib, io, json, runpy, sys
sys.path.insert(0, sys.argv[1])
commands = json.loads(sys.argv[2])


def run(call):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            call()
            code = 0
        except SystemExit as exit_:
            code = exit_.code
    return {"code": code, "stdout": out.getvalue(), "stderr": err.getvalue()}


def entry(*argv):
    sys.argv = ["dispatch.py", *argv]
    runpy.run_module("lu_machinery.dispatch", run_name="__main__")


def usage_error():
    from lu_machinery.dispatcher import cli
    cli.main(["dispatch"])


helps = {name: run(lambda name=name: entry(*name.split(), "--help")) for name in ["", *commands]}
usage = run(usage_error)
loaded = sorted(name for name in sys.modules if name == "lu_machinery" or name.startswith("lu_machinery."))
print(json.dumps({"helps": helps, "usage": usage, "loaded": loaded}))
"""


def test_help_and_usage_errors_load_no_execution_module():
    """Help path pays for execution imports (#2045): help and a usage error of every command load only the entry.

    The values the help text prints from the modules that own them are spelled out in ``cli``;
    each must equal its owner, or the help would silently differ from what the command uses.
    """
    from lu_machinery.dispatcher import cli, git, store, watchdog
    from lu_machinery.dispatcher.types import ReviewAccess

    parser = cli.build_parser()
    commands = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction)).choices
    assert {"dispatch", "grant-paths", "handoff-receipt", "wait", "status", "cancel", "list"} <= set(commands)

    probe = subprocess.run(
        [sys.executable, "-c", _HELP_PROBE, str(REPO_ROOT), json.dumps(sorted(commands))],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert probe.returncode == 0, probe.stderr[-4000:]
    report = json.loads(probe.stdout)

    for name, outcome in report["helps"].items():
        assert outcome["code"] == 0, (name, outcome)
        assert outcome["stdout"].startswith("usage: dispatch.py"), (name, outcome)
        assert outcome["stderr"] == "", (name, outcome)
    assert report["usage"]["code"] == 2 and "usage:" in report["usage"]["stderr"], report["usage"]
    assert set(report["loaded"]) <= _HELP_MODULES, sorted(set(report["loaded"]) - _HELP_MODULES)

    assert tuple(sorted(git.SPARSE_EXCLUDE_DEFAULT)) == cli._SPARSE_EXCLUDE_DEFAULT
    assert store.HANDOFF_RECEIPT_SCHEMA == cli._HANDOFF_RECEIPT_SCHEMA
    assert get_args(ReviewAccess) == cli._REVIEW_ACCESS
    assert watchdog.DEFAULT_SILENCE_TIMEOUT_S == cli._SILENCE_TIMEOUT_S
    assert watchdog.DEFAULT_INITIAL_RESPONSE_TIMEOUT_S == cli._INITIAL_RESPONSE_TIMEOUT_S


def _source(code: Path) -> Path:
    """The module file behind a traced code object: ``pkg/__pycache__/x.cpython-312.pyc`` is ``pkg/x.py``."""
    if code.parent.name == "__pycache__":
        return code.parent.parent / f"{code.name.split('.', 1)[0]}.py"
    return code


_CHILD_DISPATCH_SUPERVISOR_PROBE = """
import contextlib, io, json, os, sys, threading
from pathlib import Path
from types import ModuleType
from lu_machinery import host_context
from lu_machinery.common import repo_root
from lu_machinery.dispatcher import cli, environment, store, worker, write_boundary
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.ops import product_entry
from lu_machinery.ops.product_entry import load_configured_module

worktree = Path(sys.argv[1])
public_primary = Path(sys.argv[2])
wrong_primary = Path(sys.argv[3])
unregistered_product = Path(sys.argv[4])
sol_model = sys.argv[5]
initial_product = os.environ.get("LU_PRODUCT_ROOT")

# 1. Importing product hooks (as worker.supervise does via load_post_start_code) must not
# poison os.environ with LEARN_UKRAINIAN_PRIMARY_REPO_ROOT or clobber LU_PRODUCT_ROOT.
worker.load_post_start_code(False)
after_hooks = {
    "legacy_primary": os.environ.get("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"),
    "product_root": os.environ.get("LU_PRODUCT_ROOT"),
    "state_root": str(repo_root.state_root()),
}
# Create a task record and run store.begin_settlement (the exact crash site on main).
task_id = "child-probe-1"
record = {"task_id": task_id, "run_nonce": "nonce-1", "status": "running", "schema_version": 2}
task_path = store.record_path(task_id)
task_path.parent.mkdir(parents=True, exist_ok=True)
task_path.write_text(json.dumps(record), encoding="utf-8")
store.begin_settlement(record)
after_hooks["settling_at"] = bool(record.get("settling_at"))

# Even if a product submodule raises after scripts/__init__.py mutates os.environ, root env is restored.
raising_exc = None
try:
    load_configured_module("scripts.curriculum.broken_hook")
except RuntimeError as exc:
    raising_exc = str(exc)
after_hooks["raising_exc"] = raising_exc
after_hooks["legacy_primary_after_raise"] = os.environ.get("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT")
after_hooks["product_root_after_raise"] = os.environ.get("LU_PRODUCT_ROOT")

# 1b. Nested configured imports restore the enclosing scope without erasing outer bindings,
# and overlapping threads stay isolated from each other and from non-importing threads (#2067).
nested_mod = load_configured_module("scripts.curriculum.nested_outer")
nested_report = {
    "inner_seen": nested_mod.INNER_SEEN,
    "outer_resumed_product": nested_mod.OUTER_RESUMED_PRODUCT,
    "outer_resumed_legacy": nested_mod.OUTER_RESUMED_LEGACY,
    "caller_product_after": os.environ.get("LU_PRODUCT_ROOT"),
    "caller_legacy_after": os.environ.get("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"),
}

coord = ModuleType("_lu_probe_overlap")
coord.a_set = threading.Event()
coord.b_done = threading.Event()
coord.seen = {}
sys.modules["_lu_probe_overlap"] = coord

def _run_a():
    mod = load_configured_module("scripts.curriculum.thread_a")
    coord.seen["a_after_b_exit"] = mod.AFTER_B_EXIT

def _run_b():
    assert coord.a_set.wait(10)
    coord.seen["main_thread_or_b_before"] = os.environ.get("LU_PRODUCT_ROOT")
    mod = load_configured_module("scripts.curriculum.thread_b")
    coord.seen["b_entry"] = mod.ENTRY_PRODUCT
    coord.b_done.set()

t_a = threading.Thread(target=_run_a, daemon=True)
t_b = threading.Thread(target=_run_b, daemon=True)
t_a.start()
assert coord.a_set.wait(10)
coord.seen["outside_thread_while_a_active"] = os.environ.get("LU_PRODUCT_ROOT")
t_b.start()
t_a.join(10)
t_b.join(10)
assert not t_a.is_alive() and not t_b.is_alive()
overlap_report = {
    **coord.seen,
    "after_both_product": os.environ.get("LU_PRODUCT_ROOT"),
    "after_both_legacy": os.environ.get("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"),
}

# 1b2. Non-importing thread writes and restores during an active _preserve_root_env() window
# must survive the importer's outermost exit (PR #2072 R2 F3).
outside_write_ready = threading.Event()
outside_write_release = threading.Event()
def _hold_import_scope(ready, release):
    with product_entry._preserve_root_env():
        os.environ["LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"] = "/importer/poison"
        ready.set()
        assert release.wait(10)

# Case (a): non-importing thread writes a protected var during the window; survives importer exit.
t_hold_a = threading.Thread(target=_hold_import_scope, args=(outside_write_ready, outside_write_release), daemon=True)
t_hold_a.start()
assert outside_write_ready.wait(10)
os.environ["LU_PRODUCT_ROOT"] = str(public_primary)
outside_write_release.set()
t_hold_a.join(10)
assert not t_hold_a.is_alive()
outside_write_survived = os.environ.get("LU_PRODUCT_ROOT")

# Case (b): non-importing thread set a value before the window and restored it during the window;
# importer exit must not re-apply the stale pre-window value.
outside_restore_ready = threading.Event()
outside_restore_release = threading.Event()
t_hold_b = threading.Thread(target=_hold_import_scope, args=(outside_restore_ready, outside_restore_release), daemon=True)
t_hold_b.start()
assert outside_restore_ready.wait(10)
os.environ["LU_PRODUCT_ROOT"] = initial_product
outside_restore_release.set()
t_hold_b.join(10)
assert not t_hold_b.is_alive()
outside_restore_preserved = os.environ.get("LU_PRODUCT_ROOT")
outside_mutations = {
    "write_survived": outside_write_survived,
    "restore_preserved": outside_restore_preserved,
    "importer_poison_cleared": os.environ.get("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"),
}

# 1c. In-process CLI calls preserve the caller's LU_PRODUCT_ROOT (both state commands and dispatch).
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    list_code = cli.main(["list"])
after_list_product = os.environ.get("LU_PRODUCT_ROOT")
after_list_resolved = str(repo_root.product_root())
dry_out = io.StringIO()
with contextlib.redirect_stdout(dry_out), contextlib.redirect_stderr(io.StringIO()):
    dry_code = cli.main([
        "dispatch", "--agent", "sol", "--model", sol_model, "--effort", "high",
        "--mode", "read-only", "--repo", "public", "--worktree",
        "--prompt", "Report repository identity; change nothing.", "--dry-run",
    ])
in_process_cli = {
    "list_code": list_code,
    "after_list_product": after_list_product,
    "after_list_resolved": after_list_resolved,
    "dry_code": dry_code,
    "after_dry_product": os.environ.get("LU_PRODUCT_ROOT"),
    "after_dry_resolved": str(repo_root.product_root()),
    "unchanged": (
        after_list_product == initial_product
        and os.environ.get("LU_PRODUCT_ROOT") == initial_product
    ),
}

# 2. Dispatcher supervisor, child provider, and write-boundary env builders canonicalize
# an inherited dispatch-worktree LU_PRODUCT_ROOT back to the bound product primary.
sup_env = worker._supervisor_trace_env({})
spec = TaskSpec(
    task_id="child-probe-2",
    agent="codex",
    model="gpt-6.2-sol",
    effort="high",
    mode="read-only",
    worktree=worktree,
    prompt_file=task_path.with_suffix(".prompt"),
    final_file=task_path.with_suffix(".result"),
)
prov_env = environment.child_env(spec)
write_boundary.credential_files = lambda *_: []
minimal_inv = Invocation(["/bin/sh"], None, {"PATH": os.environ["PATH"]}, None)
wb_argv = write_boundary.launcher(spec, minimal_inv, task_path)
wb_host_envs = [wb_argv[i + 1] for i in range(len(wb_argv) - 1) if wb_argv[i] == "--host-env"]
wb_product = [item.split("=", 1)[1] for item in wb_host_envs if item.startswith("LU_PRODUCT_ROOT=")]

# 3. Genuine conflicts still fail closed with HostContextError naming the variable.
conflicts = {}
for label, var, bad_val in (
    ("supervisor_bad_legacy", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(wrong_primary)),
    ("child_bad_legacy", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(wrong_primary)),
    ("boundary_bad_product", "LU_PRODUCT_ROOT", str(unregistered_product)),
):
    saved = os.environ.get(var)
    os.environ[var] = bad_val
    try:
        try:
            if label.startswith("supervisor"):
                worker._supervisor_trace_env({})
            elif label.startswith("child"):
                environment.child_env(spec)
            else:
                write_boundary.launcher(spec, minimal_inv, task_path)
            conflicts[label] = "UNEXPECTED_OK"
        except host_context.HostContextError as exc:
            conflicts[label] = f"{exc.code}: {exc}"
    finally:
        if saved is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = saved

print(json.dumps({
    "after_hooks": after_hooks,
    "nested": nested_report,
    "overlap": overlap_report,
    "outside_mutations": outside_mutations,
    "in_process_cli": in_process_cli,
    "supervisor_product": sup_env.get("LU_PRODUCT_ROOT"),
    "provider_product": prov_env.get("LU_PRODUCT_ROOT"),
    "boundary_product": wb_product,
    "conflicts": conflicts,
}))
"""


def test_child_dispatch_inherits_worktree_root_variables_and_crashes_supervisor(tmp_path):
    """Defect class: child dispatch inherits worktree root variables and crashes its supervisor (#2067).

    On a bound host with distinct machinery and product checkouts, a child dispatch started from
    a dispatch worktree with canonical host roots (LEARN_UKRAINIAN_PRIMARY_REPO_ROOT unset) or an
    inherited dispatch-worktree LU_PRODUCT_ROOT must not let product hook imports poison
    os.environ and crash store.begin_settlement, nor leak the parent worktree into child
    supervisors, providers, or boundary launchers. Genuine root conflicts still refuse typed.
    """
    from tests.host_context.conftest import build_host_layout

    layout = build_host_layout(tmp_path)
    public = Path(layout.data["repos"]["public"])
    _git(public, "checkout", "-q", "-B", "main")
    shutil.copytree(_PRODUCT_TREE, public, dirs_exist_ok=True)
    # Remove admission_policy.v1.json before creating the detached worktree so it exists only
    # in the bound primary checkout (mirroring a sparse dispatch worktree).
    (public / "scripts" / "curriculum" / "admission_policy.v1.json").unlink()
    # Product scripts/__init__.py mirrors learn-ukrainian's import-time env binding.
    (public / "scripts" / "curriculum").mkdir(parents=True, exist_ok=True)
    (public / "scripts" / "__init__.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "from lu_machinery.common.repo_root import PRIMARY_ROOT_ENV, PRODUCT_ROOT_ENV, main_checkout_root\n"
        "_CHECKOUT = Path(os.path.abspath(__file__)).parents[1]\n"
        "_INHERITED = os.environ.get(PRODUCT_ROOT_ENV)\n"
        "if not _INHERITED or main_checkout_root(Path(_INHERITED)) == main_checkout_root(_CHECKOUT):\n"
        "    os.environ[PRODUCT_ROOT_ENV] = str(_CHECKOUT)\n"
        "os.environ.setdefault(PRIMARY_ROOT_ENV, str(main_checkout_root(_CHECKOUT)))\n",
        encoding="utf-8",
    )
    (public / "scripts" / "curriculum" / "review_hooks.v1.json").write_text(
        json.dumps({
            "schema": "learn-ukrainian.review-hooks",
            "schema_version": 1,
            "origin": "scripts/curriculum/review_hooks.v1.json",
            "attempt_hooks": "scripts.curriculum.hooks",
        }),
        encoding="utf-8",
    )
    (public / "scripts" / "curriculum" / "hooks.py").write_text(
        "def bind_evidence_modules():\n    return None\n"
        "def bind_receipt_modules():\n    return None\n",
        encoding="utf-8",
    )
    (public / "scripts" / "curriculum" / "broken_hook.py").write_text(
        "import os\n"
        "os.environ['LEARN_UKRAINIAN_PRIMARY_REPO_ROOT'] = '/tmp/poison-on-raise'\n"
        "raise RuntimeError('boom-after-env-mutation')\n",
        encoding="utf-8",
    )
    (public / "scripts" / "curriculum" / "nested_inner.py").write_text(
        "import os\n"
        "SEEN_ON_ENTRY = os.environ.get('LU_PRODUCT_ROOT')\n"
        "os.environ['LU_PRODUCT_ROOT'] = '/nested/inner'\n"
        "os.environ['LEARN_UKRAINIAN_PRIMARY_REPO_ROOT'] = '/nested/poison'\n",
        encoding="utf-8",
    )
    (public / "scripts" / "curriculum" / "nested_outer.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "from lu_machinery.ops.product_entry import load_configured_module\n"
        "_ROOT = Path(os.path.abspath(__file__)).parents[2]\n"
        "os.environ['LU_PRODUCT_ROOT'] = '/nested/outer'\n"
        "inner = load_configured_module('scripts.curriculum.nested_inner', product_root=_ROOT)\n"
        "INNER_SEEN = inner.SEEN_ON_ENTRY\n"
        "OUTER_RESUMED_PRODUCT = os.environ.get('LU_PRODUCT_ROOT')\n"
        "OUTER_RESUMED_LEGACY = os.environ.get('LEARN_UKRAINIAN_PRIMARY_REPO_ROOT')\n",
        encoding="utf-8",
    )
    (public / "scripts" / "curriculum" / "thread_a.py").write_text(
        "import os, sys\n"
        "coord = sys.modules['_lu_probe_overlap']\n"
        "os.environ['LU_PRODUCT_ROOT'] = '/thread/a'\n"
        "coord.a_set.set()\n"
        "assert coord.b_done.wait(10)\n"
        "AFTER_B_EXIT = os.environ.get('LU_PRODUCT_ROOT')\n",
        encoding="utf-8",
    )
    (public / "scripts" / "curriculum" / "thread_b.py").write_text(
        "import os\n"
        "ENTRY_PRODUCT = os.environ.get('LU_PRODUCT_ROOT')\n"
        "os.environ['LU_PRODUCT_ROOT'] = '/thread/b'\n"
        "os.environ['LEARN_UKRAINIAN_PRIMARY_REPO_ROOT'] = '/thread/poison'\n",
        encoding="utf-8",
    )
    _git(public, "add", "-A")
    _git(public, "commit", "-qm", "add product hooks")
    public_wt = public / ".worktrees" / "dispatch" / "codex" / "parent-task"
    _git(public, "worktree", "add", "-q", "--detach", str(public_wt))
    # Place admission_policy.v1.json only in the bound primary checkout (absent from the
    # detached dispatch worktree, mirroring a sparse worktree) so CLI canonicalization is
    # directly exercised when --dry-run runs with LU_PRODUCT_ROOT=public_wt.
    shutil.copy2(
        _PRODUCT_TREE / "scripts" / "curriculum" / "admission_policy.v1.json",
        public / "scripts" / "curriculum" / "admission_policy.v1.json",
    )
    _git(public, "add", "scripts/curriculum/admission_policy.v1.json")
    _git(public, "commit", "-qm", "add admission policy")
    public_origin = tmp_path / "public-origin.git"
    _git(public, "clone", "--bare", "-q", ".", str(public_origin))
    _git(public, "remote", "set-url", "origin", str(public_origin))
    _git(public, "update-ref", "refs/remotes/origin/main", "HEAD")

    kube = tmp_path / "checkouts" / "kube-dojo"
    kube.mkdir(parents=True)
    _git(kube, "init", "-q", "-b", "main")
    _git(kube, "commit", "--allow-empty", "-qm", "init kube-dojo")
    kube_wt = kube / ".worktrees" / "dispatch" / "codex" / "kd-task"
    _git(kube, "worktree", "add", "-q", "--detach", str(kube_wt))

    unregistered = tmp_path / "unregistered-product"
    unregistered.mkdir()

    base_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path),
        "LANG": "C.UTF-8",
        "LU_HOST_CONTEXT": str(layout.file),
        "LU_STATE_ROOT": layout.data["state_root"],
        "LU_PYTHON": str(layout.python),
        "LU_PRODUCT_ROOT": str(public_wt),
        # LEARN_UKRAINIAN_PRIMARY_REPO_ROOT deliberately unset (canonical bound-host env).
    }
    Path(base_env["HOME"]).mkdir()

    probe = subprocess.run(
        [
            str(layout.python),
            "-I",
            "-c",
            _CHILD_DISPATCH_SUPERVISOR_PROBE,
            str(kube_wt),
            str(public),
            str(kube),
            str(unregistered),
            CURRENT_SOL,
        ],
        cwd=kube_wt,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr[-4000:]
    report = json.loads(probe.stdout)
    assert report["after_hooks"] == {
        "legacy_primary": None,
        "product_root": str(public_wt),
        "state_root": layout.data["state_root"],
        "settling_at": True,
        "raising_exc": "boom-after-env-mutation",
        "legacy_primary_after_raise": None,
        "product_root_after_raise": str(public_wt),
    }
    assert report["nested"] == {
        "inner_seen": "/nested/outer",
        "outer_resumed_product": "/nested/outer",
        "outer_resumed_legacy": None,
        "caller_product_after": str(public_wt),
        "caller_legacy_after": None,
    }
    assert report["overlap"] == {
        "outside_thread_while_a_active": str(public_wt),
        "main_thread_or_b_before": str(public_wt),
        "b_entry": str(public_wt),
        "a_after_b_exit": "/thread/a",
        "after_both_product": str(public_wt),
        "after_both_legacy": None,
    }
    assert report["outside_mutations"] == {
        "write_survived": str(public),
        "restore_preserved": str(public_wt),
        "importer_poison_cleared": None,
    }
    assert report["in_process_cli"] == {
        "list_code": 0,
        "after_list_product": str(public_wt),
        "after_list_resolved": str(public_wt),
        "dry_code": 0,
        "after_dry_product": str(public_wt),
        "after_dry_resolved": str(public_wt),
        "unchanged": True,
    }
    assert report["supervisor_product"] == str(public)
    assert report["provider_product"] == str(public)
    assert report["boundary_product"] == [str(public)]
    assert report["conflicts"] == {
        "supervisor_bad_legacy": "legacy_conflict: LEARN_UKRAINIAN_PRIMARY_REPO_ROOT disagrees with host context",
        "child_bad_legacy": "legacy_conflict: LEARN_UKRAINIAN_PRIMARY_REPO_ROOT disagrees with host context",
        "boundary_bad_product": "legacy_conflict: LU_PRODUCT_ROOT disagrees with host context",
    }

    # CLI entry succeeds for a child dispatch started from a worktree with canonical host roots
    # (LEARN_UKRAINIAN_PRIMARY_REPO_ROOT unset, LU_PRODUCT_ROOT pointing at a dispatch worktree).
    dry_run = subprocess.run(
        [
            str(layout.python),
            "-I",
            "-m",
            "lu_machinery.dispatch",
            "dispatch",
            "--agent",
            "sol",
            "--model",
            CURRENT_SOL,
            "--effort",
            "high",
            "--mode",
            "read-only",
            "--repo",
            "public",
            "--worktree",
            "--prompt",
            "Report repository identity; change nothing.",
            "--dry-run",
        ],
        cwd=kube_wt,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert dry_run.returncode == 0, (dry_run.stdout, dry_run.stderr)
    plan = json.loads(dry_run.stdout)
    assert Path(plan["worktree"]).parents[1] == public / ".worktrees" / "dispatch"
    assert Path(plan["record_path"]).parent == Path(layout.data["state_root"]) / "batch_state" / "tasks"

    # CLI entry still refuses a genuine root conflict with exit 2 and names the variable.
    refused = subprocess.run(
        [
            str(layout.python),
            "-I",
            "-m",
            "lu_machinery.dispatch",
            "dispatch",
            "--agent",
            "sol",
            "--model",
            CURRENT_SOL,
            "--mode",
            "read-only",
            "--prompt",
            "probe",
            "--dry-run",
        ],
        cwd=kube_wt,
        env={**base_env, "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": str(kube)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert refused.returncode == 2, (refused.stdout, refused.stderr)
    assert "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT disagrees with host context" in refused.stderr

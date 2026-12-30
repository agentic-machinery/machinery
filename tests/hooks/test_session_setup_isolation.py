"""SessionStart hook run from its own tree: code location and child import isolation (machinery #100 R44, R45).

The hook is run by file path from a machinery tree, the layout the wheel keeps in site-packages: this checkout
against a scratch project that holds no machinery code, or a copy of the tree that is also the cwd and the
project. Each spawned interpreter is the one running pytest.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_root
from tests.host_context.conftest import HostLayout
from tests.host_context.conftest import git as fixture_git
from tests.host_context.conftest import host_layout as host_layout

_REPO_ROOT = machinery_root().parent
_HOOK = _REPO_ROOT / "agents_extensions" / "shared" / "hooks" / "session-setup.sh"
_STDIN = json.dumps({"session_id": "isolation-probe", "source": "startup", "model": "claude-opus-5-5"})

# A stdlib-named module that logs the importing process, then hands the import to the real module so the
# hook's flow is unchanged. ``sitecustomize`` only logs. It logs with ``os.write``: a planted ``encodings`` loads
# while the interpreter initializes, before ``open`` exists, and that child must still leave a line.
_PLANT = """\
import os as _os, sys as _sys
_fd = _os.open(_os.environ["PLANT_LOG"], _os.O_WRONLY | _os.O_APPEND | _os.O_CREAT, 0o600)
_os.write(_fd, ("%s %s\\n" % (__name__, _sys.argv[0] if getattr(_sys, "argv", None) else "<none>")).encode())
_os.close(_fd)
if __name__ != "sitecustomize":
    import importlib as _il
    _here = _os.path.dirname(_os.path.abspath(__file__))
    _saved = _sys.path[:]
    _sys.path[:] = [p for p in _sys.path if _os.path.abspath(p or ".") != _here]
    del _sys.modules[__name__]
    try:
        _real = _il.import_module(__name__)
    finally:
        _sys.path[:] = _saved
    _sys.modules[__name__] = _real
"""
# Every stdlib name, so an import made late in a child (after code there changed sys.path) is caught too.
_PLANTED = [*sorted(set(sys.stdlib_module_names) - {"__future__"}), "sitecustomize"]


def _scratch_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    return project


def _tree_copy(tmp_path: Path) -> Path:
    """A machinery tree (``lu_machinery/`` beside the hook) that is also a Git checkout."""
    tree = tmp_path / "tree"
    shutil.copytree(_REPO_ROOT / "lu_machinery", tree / "lu_machinery", ignore=shutil.ignore_patterns("__pycache__"))
    hooks = tree / "agents_extensions" / "shared" / "hooks"
    hooks.mkdir(parents=True)
    shutil.copy2(_HOOK, hooks / _HOOK.name)
    lib = _HOOK.parent / "context-rollover-lib.sh"
    shutil.copy2(lib, hooks / lib.name)
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    return tree


def _bind_product(layout: HostLayout, product: Path) -> None:
    fixture_git(product, "remote", "add", "origin", "https://github.com/learn-ukrainian/learn-ukrainian.github.io.git")
    layout.data["repos"]["public"] = str(product)
    layout.write()


def _invoke_session_setup(
    hook: Path, *, cwd: Path, env: dict[str, str], payload: str = _STDIN
) -> subprocess.CompletedProcess[str]:
    # Make stdin readable before launch so the hook's read deadline does not depend on pytest being scheduled.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=env["HOME"]) as stdin:
        stdin.write(payload)
        stdin.seek(0)
        return subprocess.run(
            ["bash", str(hook)], cwd=cwd, env=env, stdin=stdin, capture_output=True, text=True, timeout=120, check=False
        )


def _run_hook(
    *,
    cwd: Path,
    home: Path,
    project: Path | None,
    pythonpath: str | None,
    plant_log: Path,
    hook: Path = _HOOK,
    binding: HostLayout,
    product_assertion: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "PLANT_LOG": str(plant_log),
        "SESSION_START_BUDGET_SECONDS": "60",
        **binding.env,
        "LU_PYTHON": str(binding.python),
        "LEARN_UKRAINIAN_CLAUDEX_RUN_ID": "isolation-probe-run",
        "LEARN_UKRAINIAN_CLAUDEX_LAUNCH_GENERATION": "1",
        "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS": "1",
    }
    if project is not None:
        env["CLAUDE_PROJECT_DIR"] = str(project)
    if product_assertion is not None:
        env["LU_PRODUCT_ROOT"] = str(product_assertion)
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath
    return _invoke_session_setup(hook, cwd=cwd, env=env)


@pytest.mark.parametrize("project_dir_set", [True, False], ids=["CLAUDE_PROJECT_DIR", "no-CLAUDE_PROJECT_DIR"])
def test_hook_tree_supplies_its_code_to_a_project_without_machinery(tmp_path: Path, project_dir_set: bool, host_layout) -> None:
    """Defect class: code paths taken from the project, so the installed hook found no resolver (R44)."""
    project = _scratch_project(tmp_path)
    _bind_product(host_layout, project)
    home = tmp_path / "home"
    home.mkdir()
    result = _run_hook(
        cwd=project,
        home=home,
        project=project if project_dir_set else None,
        pythonpath=None,
        plant_log=tmp_path / "log",
        binding=host_layout,
    )
    assert result.returncode == 0, result.stderr
    assert "resolver not found" not in result.stderr.lower(), result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    # The bind ran and the supervisor refused it; an unreachable bind reports "runtime helper is unavailable".
    assert "CLAUDEX SUPERVISOR BIND FAILED: SessionStart did not match the owned child generation." in context
    state = Path(host_layout.data["state_root"])
    assert (state / ".agent" / "sessions" / "isolation-probe.json").is_file()
    assert not (project / ".agent" / "sessions" / "isolation-probe.json").exists()
    assert not (_REPO_ROOT / ".agent" / "sessions" / "isolation-probe.json").exists()


def _deploy_lines(project: Path, tmp_path: Path, binding: HostLayout, cwd: Path | None = None) -> list[str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    result = _run_hook(
        cwd=cwd or project, home=home, project=project, pythonpath=None, plant_log=tmp_path / "log", binding=binding
    )
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    return [line.strip() for line in context.splitlines() if "DEPLOY DRIFT" in line]


def test_session_start_drift_check_matches_the_installed_deployer(tmp_path: Path, host_layout) -> None:
    """Defect class: the SessionStart drift check gives false drift on a clean release deployment or hides real drift.

    A consumer deployed by the installed release keeps only its own sources, so only the deployer's check can
    tell. A clean deployment with runtime state beside it, reached through a symlinked root, and an undeployed
    linked worktree report nothing; one edited deployed file is drift.
    """
    # The child deployer and drift checker use the installed release. Its
    # mandatory-hook inventory must also own the fixture, even when this
    # checkout is newer or older than that installed release.
    inventory_probe = subprocess.run(
        [sys.executable, "-I", "-c",
         "import json; from lu_machinery.agent_deploy.plan import release_inputs; "
         "print(json.dumps(release_inputs()[1]))"],
        capture_output=True, text=True, check=True,
    )
    inventory = json.loads(inventory_probe.stdout)
    project = _scratch_project(tmp_path)
    _bind_product(host_layout, project)
    # No preserve entry: the session state and lease this hook writes, and a driver's state directory, are
    # runtime siblings the deployer leaves out of its check.
    descriptor = {"providers": ["claude", "codex", "agy"], "sources": {}, "preserve": []}
    for provider, configs in inventory["required_hooks"].items():
        source = project / ("product-" + provider)
        source.mkdir()
        descriptor["sources"][provider] = {"path": source.name, "required": True}
        for destination, requirements in configs.items():
            config: dict = {}
            for requirement in requirements:
                current = config
                for key in requirement["path"][:-1]:
                    current = current.setdefault(key, {})
                current.setdefault(requirement["path"][-1], []).append({**requirement["group"], "hooks": requirement["hooks"]})
            (source / destination.split("/", 1)[1]).write_text(json.dumps(config), encoding="utf-8")
    # The product's own shared source holds only product files, never the release's fleet files.
    (project / "agents_extensions/shared/rules").mkdir(parents=True)
    (project / "agents_extensions/shared/rules/core-curriculum.md").write_text("# Product addendum\n", encoding="utf-8")
    descriptor["sources"]["shared"] = {"path": "agents_extensions/shared", "required": True}
    (project / "agents_extensions/deployment.v1.json").write_text(json.dumps(descriptor), encoding="utf-8")
    deploy = [str(host_layout.python), "-I", "-m", "lu_machinery.agent_deploy", "--project-root", str(project)]
    applied = subprocess.run(deploy, env=host_layout.env, capture_output=True, text=True, check=False)
    assert applied.returncode == 0, applied.stderr
    (project / ".claude/atlas-epic").mkdir()
    (project / ".claude/atlas-epic/DRIVER-STATE.md").write_text("runtime\n", encoding="utf-8")

    # The second start also sees the session state and lease the first one wrote.
    assert _deploy_lines(project, tmp_path, host_layout) == []
    assert _deploy_lines(project, tmp_path, host_layout) == []
    link = tmp_path / "project-link"
    link.symlink_to(project)
    assert _deploy_lines(Path(str(link) + "/"), tmp_path, host_layout, cwd=project) == []
    # A root whose name ends in a newline is unsafe input, so its clean namesake (the valid project
    # beside it) is never checked in its place: as the anchor it refuses before any interpreter
    # starts, and as the configured product it refuses at the hook bootstrap, even from a clean cwd.
    unsafe = tmp_path / "project\n"
    shutil.copytree(project, unsafe, symlinks=True)
    for cwd, assertion, refusal in ((unsafe, None, "invalid_invocation_git"), (project, unsafe, "legacy_conflict")):
        refused = _run_hook(
            cwd=cwd, home=tmp_path / "home", project=unsafe, pythonpath=None, plant_log=tmp_path / "log",
            binding=host_layout, product_assertion=assertion,
        )
        assert refused.returncode != 0 and refusal in refused.stderr, (cwd, refused.stderr)


    for path in ("agents_extensions", "product-claude", "product-codex"):
        subprocess.run(["git", "-C", str(project), "add", path], check=True)
    subprocess.run(
        ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "c"],
        check=True,
    )
    worktree = tmp_path / "worktree"
    subprocess.run(["git", "-C", str(project), "worktree", "add", "-q", str(worktree)], check=True)
    assert (worktree / "agents_extensions/deployment.v1.json").is_file()
    assert _deploy_lines(worktree, tmp_path, host_layout) == []

    deployed = next(path for path in sorted((project / ".claude/rules").iterdir()) if path.is_file())
    deployed.write_bytes(deployed.read_bytes() + b"edited\n")
    assert _deploy_lines(project, tmp_path, host_layout) == [
        "- DEPLOY DRIFT: 1 file(s) differ between agents_extensions/shared/ and .claude/. Run: npm run agents:deploy"
    ]


@pytest.mark.parametrize("pythonpath", [None, ".", ":"], ids=["unset", "dot", "colon"])
def test_hook_python_children_never_import_from_the_cwd(
    tmp_path: Path, pythonpath: str | None, fake_cursor_bin: Path, host_layout
) -> None:
    """Defect class: a hook child resolves an import from the cwd (R45).

    The cwd is the machinery tree and the project, the checkout layout. A child is exposed when it starts with
    the cwd or a cwd ``PYTHONPATH`` entry on ``sys.path``, or when code it imports puts the tree there later.
    The suite's fake ``cursor-agent`` (``fake_cursor_bin``, a ``#!python`` script the hook may probe) stands in
    for the provider binary, which is not a Python child of the hook, so its lines are not counted.
    """
    tree = _tree_copy(tmp_path)
    _bind_product(host_layout, tree)
    for name in _PLANTED:
        (tree / f"{name}.py").write_text(_PLANT, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    plant_log = tmp_path / "plant.log"
    plant_log.write_text("", encoding="utf-8")
    hook = tree / "agents_extensions" / "shared" / "hooks" / _HOOK.name
    result = _run_hook(cwd=tree, home=home, project=tree, pythonpath=pythonpath, plant_log=plant_log, hook=hook, binding=host_layout)
    assert result.returncode == 0, result.stderr
    receipt = Path(host_layout.data["state_root"]) / ".agent/sessions/isolation-probe.json"
    assert receipt.is_file(), (result.stdout, result.stderr)
    planted = [
        line
        for line in plant_log.read_text(encoding="utf-8").splitlines()
        if Path(line.partition(" ")[2]).parent != fake_cursor_bin
    ]
    assert planted == []


# The module bootstrap the hook and the launcher libraries use (#142), here in a child that drives rules_core.
_RULES_CORE_PROBE = """\
import importlib.util, sys
root = sys.argv[1]
pkg = root + "/lu_machinery"
spec = importlib.util.spec_from_file_location("lu_machinery", pkg + "/__init__.py", submodule_search_locations=[pkg])
sys.modules["lu_machinery"] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sys.modules["lu_machinery"])
from lu_machinery.lib import rules_core
rules_core.resolve_seat(lane="infra", provider="claude", env={})
import os
on_path = [p for p in sys.path if os.path.abspath(p or ".") == root]
print("root_on_sys_path", bool(on_path))
"""


# One bash program per launcher-library site that starts a Python child (#100 R63-R65, R68). Each sources the
# library from the tree copy ($1); $1/.venv/bin/python is the interpreter. The Monitor and the plane point at a
# closed loopback port, so a site that talks to them fails without reaching a live service.
_LIB = "$1/lu_machinery/lib"
_PY = "$1/.venv/bin/python"
_LAUNCHER = (
    f"source {_LIB}/launcher_core.sh && source {_LIB}/handoff_identity.sh && "
    'LC_DURABLE_HELPER_ROOT="$1" LC_ROOT="$1" LC_SESSION_ROOT="$1" && '
)
_LIB_SITES = {
    "thread_rollover_link": f'source {_LIB}/thread_rollover_link.sh && resolve_codex_pending_rollover "$1" codex-infra infra',
    "handoff_identity": f'source {_LIB}/handoff_identity.sh && LC_DURABLE_HELPER_ROOT="$1" _handoff_slot_registry --slot claude-infra',
    "rules_core_sh": f"source {_LIB}/rules_core.sh && rules_core_load {_PY} infra claude && rules_core_toml {_PY} >/dev/null",
    "session_supervisor_claim": (
        f"source {_LIB}/session_supervisor.sh && "
        'claim_session_supervisor_env epic:1 claude claude-code probe-task claude-probe "$1" start-probe.sh infra'
    ),
    "session_supervisor_publish": (
        f'source {_LIB}/session_supervisor.sh && LC_DURABLE_HELPER_ROOT="$1" SESSION_HANDOFF_AGENT=claude-infra && '
        "session_supervisor_publish_start_failure epic:1 1 watcher-failed"
    ),
    "fleet_comms_plane_mode": f'source {_LIB}/fleet_comms_cold_start.sh && PROJECT_DIR="$1" fleet_comms_resolve_plane_mode',
    "fleet_comms_plane_probe": (
        f'source {_LIB}/fleet_comms_cold_start.sh && PROJECT_DIR="$1" fleet_comms_warn_if_plane_unreachable'
    ),
    "deploy_extensions": (
        f'source {_LIB}/deploy_extensions.sh && printf \'{{"scripts": {{"probe": "x"}}}}\' > "$1/package.json" && '
        'deploy_agent_extensions "$1" probe'
    ),
    "launcher_env_sanitize": (
        f"{_LAUNCHER}LC_PROVIDER=claude LC_MODE=worker && launcher_drop_unneeded_secrets && "
        'case "${LC_CHILD_ENV_COMMAND[*]}" in *PYTHONPATH=*) exit 9 ;; esac'
    ),
    "launcher_git_identity": f"{_LAUNCHER}LC_PROVIDER=claude LC_MODEL=claude-opus-5-5 && launcher_export_git_identity",
    "launcher_model_catalog": f"{_LAUNCHER}LC_PROVIDER=claude LC_MODEL=claude-opus-5-5 && launcher_check_model",
    "launcher_driver_state": (
        f"{_LAUNCHER}LC_MODE=driver LC_DRY_RUN=0 LC_EPIC=infra LU_DRIVER_STATE_PYTHON={_PY} "
        'LU_DRIVER_STATE_FILE="$1/.claude/infra-epic/DRIVER-STATE.md" && launcher_seed_driver_state'
    ),
    "launcher_close_lease": f"{_LAUNCHER}LC_DRIVER_CLOSE_RETRY_SECONDS=0 && launcher_close_driver_lease",
    "launcher_driver_agent": f"{_LAUNCHER}LC_PROVIDER=claude LC_EPIC=infra && launcher_inject_driver_agent",
}


def _launcher_lib_child(site: str, tree: Path) -> list[str]:
    if site == "rules_core":
        return [sys.executable, "-I", "-c", _RULES_CORE_PROBE, str(tree)]
    return ["bash", "-c", _LIB_SITES[site], "probe", str(tree)]


@pytest.mark.parametrize("site", ["rules_core", *_LIB_SITES])
def test_launcher_library_python_children_never_import_from_the_cwd(tmp_path: Path, site: str, host_layout) -> None:
    """Defect class: a launcher library's Python child resolves an import from the checkout (#100 R63-R65, R68).

    The cwd is the machinery tree and the project, and ``PYTHONPATH`` names it. Each launcher-library site that
    starts a Python child runs (``rules_core.resolve_seat`` with a lane runs in-process), and no planted stdlib
    name may load from the tree. A site whose child starts without ``-I``, runs package code by file path, or puts
    the tree on ``sys.path`` loads a plant.
    """
    tree = _tree_copy(tmp_path)
    for name in _PLANTED:
        (tree / f"{name}.py").write_text(_PLANT, encoding="utf-8")
    venv_bin = tree / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    # The project interpreter records the first argument of every child it starts.
    (venv_bin / "python").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$1" >> "$CHILD_LOG"\nexec "{sys.executable}" "$@"\n', encoding="utf-8"
    )
    (venv_bin / "python").chmod(0o755)
    child_log = tmp_path / "children.log"
    child_log.write_text("", encoding="utf-8")
    npm = tmp_path / "bin" / "npm"
    npm.parent.mkdir()
    npm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    npm.chmod(0o755)
    plant_log = tmp_path / "plant.log"
    plant_log.write_text("", encoding="utf-8")
    closed = "http://127.0.0.1:9"
    env = {
        "PATH": f"{npm.parent}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PLANT_LOG": str(plant_log),
        "CHILD_LOG": str(child_log),
        "PYTHONPATH": ".",
        "LU_MONITOR_LOOPBACK": closed,
        "AB_MONITOR_URL": closed,
        "THREAD_ROLLOVER_COMMAND_RUNNER": str(tree / "lu_machinery" / "agent_runtime" / "bounded_command.py"),
        "THREAD_ROLLOVER_COMMAND_TIMEOUT_SECONDS": "60",
    }
    argv = _launcher_lib_child(site, tree)
    env["LU_PYTHON"] = str(venv_bin / "python")
    if site == "session_supervisor_claim":
        env.update(host_layout.env)
        env["LU_PYTHON"] = str(host_layout.python)
        host_layout.data["monitor_url"] = closed
        host_layout.write()
        argv.insert(1, "-x")
    result = subprocess.run(argv, cwd=tree, env=env, capture_output=True, text=True, timeout=120, check=False)
    if site == "thread_rollover_link":
        assert result.returncode == 0, result.stdout + result.stderr
        assert "no pending packet for codex-infra" in result.stdout, result.stdout + result.stderr
    elif site == "handoff_identity":
        assert result.returncode in (0, 3), result.stdout + result.stderr
    elif site == "rules_core":
        assert result.returncode == 0, result.stderr
        assert "root_on_sys_path False" in result.stdout, result.stdout + result.stderr
    assert not any(line.startswith("module bootstrap:") for line in result.stderr.splitlines()), result.stderr
    assert plant_log.read_text(encoding="utf-8") == ""
    if site == "session_supervisor_claim":
        assert f"{host_layout.python} -I -B -m lu_machinery.host_context shell" in result.stderr
        assert "session_supervisor open" in result.stderr
    elif site != "rules_core":
        children = child_log.read_text(encoding="utf-8").splitlines()
        assert children, f"the site started no Python child: {result.stdout}{result.stderr}"
        assert set(children) == {"-I"}, children


def test_workspace_session_reads_its_account_memory_and_writes_state_to_the_state_root(tmp_path: Path, host_layout) -> None:
    """Defect class: hooks reading another account's or another root's memory or state. From a
    non-Git project directory (the CTO workspace) the memory check reads the workspace's directory
    under CLAUDE_CONFIG_DIR, and session state goes to the configured state root, never the workspace.
    Also: a workspace hint naming the checkout deploy, which cannot fix a workspace; every workspace
    deployment hint names the workspace check and its explicit apply (#1675)."""
    primary = Path(host_layout.data["repos"]["machinery"])
    fixture_git(primary, "symbolic-ref", "HEAD", "refs/heads/main")
    (primary / ".python-version").write_text(platform.python_version() + "\n")
    workspace = Path(host_layout.data["cto"]["workspace"])
    state = Path(host_layout.data["state_root"])
    home, account = tmp_path / "home", tmp_path / "account-b"
    home.mkdir()
    key = re.sub(r"[^A-Za-z0-9-]", "-", str(workspace))
    memory = account / "projects" / key / "memory" / "MEMORY.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("note\n" * 160)
    stray = home / ".claude" / "projects" / key / "memory" / "MEMORY.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("note\n")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "CLAUDE_CONFIG_DIR": str(account),
        **host_layout.env, "SESSION_START_BUDGET_SECONDS": "60", "LU_PYTHON": str(host_layout.python),
        "LEARN_UKRAINIAN_CLAUDEX_RUN_ID": "isolation-probe-run", "LEARN_UKRAINIAN_CLAUDEX_LAUNCH_GENERATION": "1",
        "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS": "1", "CLAUDE_PROJECT_DIR": str(workspace),
        "LU_STATE_ROOT": str(state),
    }
    result = _invoke_session_setup(_HOOK, cwd=workspace, env=env)
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "MEMORY.md is 160 lines" in context, context
    assert "PYTHON VERSION PIN MISSING" not in context
    assert "VENV WRONG PYTHON" not in context
    assert "PRIMARY-ON-MAIN CHECK CRASHED" not in context
    assert (state / ".agent" / "sessions" / "isolation-probe.json").is_file()
    assert not (workspace / ".agent").exists() and not (primary / ".agent").exists()

    # The drift check verifies the workspace's own deployment, in workspace mode, also with a
    # product root configured and an inherited Codex canonical root.
    inventory = json.loads(machinery_root().joinpath("agent_deploy", "release.v1.json").read_text())
    settings: dict = {}
    for requirement in inventory["required_hooks"]["claude"][".claude/settings.json"]:
        node = settings
        for key in requirement["path"][:-1]:
            node = node.setdefault(key, {})
        node.setdefault(requirement["path"][-1], []).append({**requirement["group"], "hooks": requirement["hooks"]})
    source = workspace / "agents_extensions"
    (source / "claude").mkdir(parents=True)
    (source / "claude" / "settings.json").write_text(json.dumps(settings))
    (source / "deployment.v1.json").write_text(json.dumps(
        {"providers": ["claude"], "sources": {"claude": {"path": "agents_extensions/claude", "required": True}},
         "preserve": []}))
    subprocess.run([str(host_layout.python), "-I", "-m", "lu_machinery.agent_deploy", "--workspace", "--project-root",
                    str(workspace)], env=env, check=True, capture_output=True, timeout=120)
    drift_env = {**env, "LU_PRODUCT_ROOT": host_layout.data["repos"]["public"], "CODEX_CANONICAL_REPO_ROOT": str(primary)}
    drift_payload = json.dumps({"session_id": "workspace-with-product", "source": "startup"})

    def deploy_issues() -> list[str]:
        ran = _invoke_session_setup(_HOOK, cwd=workspace, env=drift_env, payload=drift_payload)
        assert ran.returncode == 0, ran.stderr
        lines = json.loads(ran.stdout)["hookSpecificOutput"]["additionalContext"].splitlines()
        assert not any("PYTHON VERSION PIN MISSING" in line or "VENV WRONG PYTHON" in line for line in lines)
        return [line.strip() for line in lines if "DEPLOY" in line]

    assert deploy_issues() == []
    workspace_hint = (
        'Check: "$LU_PYTHON" -I -m lu_machinery.agent_deploy --workspace --project-root <workspace> --check. '
        "Apply explicitly after a trusted source or release change: "
        '"$LU_PYTHON" -I -m lu_machinery.agent_deploy --workspace --project-root <workspace>'
    )
    no_env = {k: v for k, v in drift_env.items() if k != "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS"}
    ran = _invoke_session_setup(_HOOK, cwd=workspace, env=no_env, payload=drift_payload)
    assert ran.returncode == 0, ran.stderr
    env_lines = [line.strip() for line in json.loads(ran.stdout)["hookSpecificOutput"]["additionalContext"].splitlines()
                 if "ENV MISSING" in line]
    assert env_lines == [
        "- ENV MISSING: CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS not set. In this workspace it comes from the env "
        "block of the Claude settings source named by agents_extensions/deployment.v1.json, deployed to "
        ".claude/settings.json; add it there. " + workspace_hint
    ], env_lines
    record = state / ".agent" / "sessions" / "workspace-with-product.json"
    assert record.is_file()
    assert not (primary / ".agent" / "sessions" / record.name).exists()
    record_reader = subprocess.run(
        ["bash", "-c", 'source "$1"; context_machinery_bootstrap "$LU_PRODUCT_ROOT" && '
         'context_session_record_file "$PROJECT_DIR" workspace-with-product',
         "record-reader", str(_HOOK.with_name("context-rollover-lib.sh"))],
        cwd=workspace, env=drift_env, capture_output=True, text=True, timeout=30, check=True,
    )
    assert record_reader.stdout.strip() == str(record)
    detect = tmp_path / "detect-root.py"
    detect.write_text('import sys\nprint(sys.argv[sys.argv.index("--repo-root") + 1])\n')
    compact = subprocess.run(
        ["bash", str(_HOOK.with_name("post-compact.sh"))], cwd=workspace,
        env={**drift_env, "THREAD_ROLLOVER_SCRIPT": str(detect)}, input=drift_payload, capture_output=True,
        text=True, timeout=30, check=True,
    )
    assert f"Thread rollover health (read-only): {state}" in json.loads(compact.stdout)["additionalContext"]
    rules = workspace / ".claude" / "rules"
    rules.chmod(0o755)
    (rules / "stray.md").write_text("stray\n")
    rules.chmod(0o555)
    # An inherited Git context naming another checkout cannot redirect the workspace check.
    drift_env["GIT_DIR"] = str(primary / ".git")
    assert deploy_issues() == [
        "- DEPLOY DRIFT: 1 file(s) differ in this workspace's deployment. " + workspace_hint
    ]


def _hook_functions(*names: str) -> str:
    source = _HOOK.read_text()
    blocks = []
    for name in names:
        match = re.search(rf"^{re.escape(name)}\(\) \{{\n.*?^\}}\n", source, re.M | re.S)
        assert match, name
        blocks.append(match[0])
    return "\n".join(blocks)


def _emit(tmp_path: Path, *, jq: str | None, python: str | None, msg: str) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run the hook's emitter alone with fake serializers; return the run and its wall time."""
    fakes = tmp_path / f"fakes-{jq is None}-{python is None}-{len(list(tmp_path.iterdir()))}"
    fakes.mkdir()
    if jq is not None:
        (fakes / "jq").write_text("#!/bin/bash\n" + jq)
        (fakes / "jq").chmod(0o755)
    py = fakes / "python"
    py.write_text("#!/bin/bash\n" + (python or "exit 1\n"))
    py.chmod(0o755)
    program = "\n".join([
        _hook_functions("_ss_now_ms", "_ss_clamp", "_hook_deadline", "_json_escape_bash", "_emit_session_start_json"),
        "_ss_now_ms; _SS_END_MS=$(( _SS_NOW_MS + 9500 )); _SS_CMD_DEADLINE_MS=$_SS_END_MS",
        "_HOOK_TIMEOUT_BIN=$(command -v timeout)", f"BOUNDED_PYTHON={py}", "_SESSION_START_EMITTED=0",
        '_emit_session_start_json "$MSG"; echo "emitted=$_SESSION_START_EMITTED" >&2',
    ])
    path = f"{fakes}:/usr/bin:/bin" if jq is not None else "/nonexistent-bin-dir:/usr/bin:/bin"
    started = time.monotonic()
    done = subprocess.run(["bash", "-c", program], capture_output=True, text=True, timeout=30, check=False,
                          env={"PATH": path, "MSG": msg, "LC_ALL": "C.UTF-8"})
    return done, time.monotonic() - started


def test_session_setup_exit_trap_realtime_deadline_and_gate_stop_preservation(tmp_path: Path, host_layout) -> None:
    """Defect class: an inherited Codex marker or a silent exit suppressing the Claude lease-unknown stop,
    $SECONDS quantization or a jq-then-Python emit overrunning Claude's 10 s hook limit, partial serializer output
    in front of the fallback, or a fallback that drops the HANDOFF_CONTEXT lease-unknown stop text."""
    home = tmp_path / "home"
    home.mkdir()
    base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LU_PYTHON": str(tmp_path / "missing"),
            "SESSION_EPIC": "cto", "SESSION_SEAT": "cto"}
    claude = {**base, "SESSION_HANDOFF_AGENT": "claude", "SESSION_STREAM_HARNESS": "claude-code", "CODEX_SESSION": "1"}
    for source in ("startup", "compact"):
        payload = json.dumps({"session_id": "trap-probe", "source": source, "model": "claude-opus-5-5"})
        early = _invoke_session_setup(_HOOK, cwd=tmp_path, env=claude, payload=payload)
        assert early.returncode == 1
        assert early.stdout.count("\n") == 1, early.stdout  # exactly one JSON object
        context = json.loads(early.stdout)["hookSpecificOutput"]["additionalContext"]
        assert context.splitlines() == [
            "ERROR: SESSION GATE DID NOT RUN (reason=machinery_bootstrap_failed, rc=1) — stop; lease state UNKNOWN;"
            " do NOT force-release.",
            "MONITOR SNAPSHOT: unknown(reason=machinery_bootstrap_failed)",
        ]
    # Workers, unassigned sessions and Codex keep their old silence on the same failure.
    for extra in ({"LEARN_UKRAINIAN_DISPATCH_TASK_ID": "t"}, {"SESSION_EPIC": ""}, {"CODEX_THREAD_ID": "c"}):
        quiet = _invoke_session_setup(_HOOK, cwd=tmp_path, env={**base, **extra})
        assert quiet.returncode == 1 and quiet.stdout == "", extra
        markers = [json.loads(line) for line in quiet.stderr.splitlines() if line.startswith("{")]
        if "CODEX_THREAD_ID" in extra:
            assert markers == [{"event": "codex_session_start_gate_failure", "reason": "unavailable", "returncode": 1}]
        else:
            assert markers == []

    # The real-time clock parser takes either decimal separator.
    for stamp in ("1700000000.250000", "1700000000,250000"):
        parsed = subprocess.run(
            ["bash", "-c", _hook_functions("_ss_now_ms") + f"\nunset EPOCHREALTIME; EPOCHREALTIME={stamp}; _ss_now_ms;"
             ' echo "$_SS_NOW_MS"'], capture_output=True, text=True, timeout=30, check=True)
        assert parsed.stdout.strip() == "1700000000250"

    # The emitter writes stdout once: hung or half-written serializers never precede the fallback, the whole
    # message (stop text included) survives, and the emit ends inside its one-second reserve.
    msg = 'ERROR: SESSION GATE COULD NOT RUN — stop; lease state UNKNOWN; do NOT force-release.\nOutput: "x"\t\\'
    # A hung serializer is one process (jq and Python do not fork), so the fakes exec their sleep.
    for jq, python in (('printf \'{"partial\'; exec sleep 5\n', 'printf \'{"half\'; exec sleep 5\n'),
                       ('printf \'{"partial\'; exit 1\n', 'printf \'{"half\'; exit 1\n'),
                       (None, None)):
        done, elapsed = _emit(tmp_path, jq=jq, python=python, msg=msg)
        assert elapsed < 1.6, elapsed
        assert done.stdout.count("\n") == 1, done.stdout
        assert json.loads(done.stdout) == {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                                  "additionalContext": msg}}
        assert "emitted=1" in done.stderr

    # A whole hook whose every bounded command hangs still answers inside Claude's 10 s limit, with the stop text.
    runner = tmp_path / "hanging_runner.py"
    runner.write_text("import sys, time\ntime.sleep(float(sys.argv[sys.argv.index('--timeout') + 1]))\nsys.exit(124)\n")
    project = _scratch_project(tmp_path)
    _bind_product(host_layout, project)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), **host_layout.env,
           "LU_PYTHON": str(host_layout.python), "SESSION_START_BUDGET_SECONDS": "60",
           "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS": "1", "CLAUDE_PROJECT_DIR": str(project),
           "SESSION_BOUNDED_RUNNER": str(runner), "SESSION_EPIC": "cto", "SESSION_SEAT": "cto"}
    started = time.monotonic()
    slow = _invoke_session_setup(_HOOK, cwd=project, env=env)
    elapsed = time.monotonic() - started
    assert slow.returncode == 0, slow.stderr
    assert elapsed < 9.8, elapsed  # the budget cannot be raised past 8.5 s + the 1 s emit reserve
    context = json.loads(slow.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "SESSION GATE COULD NOT RUN" in context and "lease state UNKNOWN" in context


def test_codex_worker_startup_gate_survives_slow_advisory_probes(tmp_path: Path, host_layout: HostLayout) -> None:
    """Defect class: slow advisory probes under load leave the required gate too little time to run."""
    project = _scratch_project(tmp_path)
    _bind_product(host_layout, project)
    (project / ".python-version").write_text(platform.python_version() + "\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    runner = tmp_path / "runner.py"
    runner.write_text(
        """\
import sys

from lu_machinery.agent_runtime.bounded_command import run

_, _, seconds, _, *command = sys.argv
timeout = float(seconds)
if any(module in command for module in (
    "lu_machinery.agent_runtime.lane_probe", "lu_machinery.hygiene.root_entry_guard",
)):
    # Model a blocked CLI and directory read, without load on the test host.
    command = [sys.executable, "-I", "-c", "import signal; signal.pause()"]
elif "lu_machinery.hooks.session_start_gate" in command and timeout < 7:
    # A slow gate completes only when it gets its share of the startup deadline.
    sys.exit(124)
sys.exit(run(command, timeout))
""",
        encoding="utf-8",
    )
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "TMPDIR": str(tmp_path),
        **host_layout.env,
        "LU_PYTHON": str(host_layout.python),
        "SESSION_BOUNDED_RUNNER": str(runner),
        "LEARN_UKRAINIAN_DISPATCH_AGENT": "codex",
        "LEARN_UKRAINIAN_DISPATCH_TASK_ID": "slow-start",
        "CODEX_THREAD_ID": "isolation-probe",
    }
    payload = json.dumps({"session_id": "isolation-probe", "source": "startup", "model": "gpt-6.2-sol"})
    result = _invoke_session_setup(_HOOK, cwd=project, env=env, payload=payload)

    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "SESSION GATE COULD NOT RUN" not in context, context
    state = Path(host_layout.data["state_root"])
    assert (state / ".agent" / "sessions" / "isolation-probe.json").is_file()
    assert not (home / ".local" / "state" / "learn-ukrainian" / "stack-drift" / "report.json").exists()
    assert "DISPATCH LANE SELF-TEST FAILED for codex: probe timed out" in context
    assert "root-hygiene canary could not run (rc=124)" in result.stderr


@pytest.mark.parametrize(("seat", "epic"), [("cto", "epics"), ("driver", "infra")])
def test_claude_compact_cannot_rearm_retired_gate_or_claim_a_session(tmp_path, host_layout, seat, epic):
    """Missing launch proof must never turn compaction into a recall test or a new startup."""
    project = Path(host_layout.data["repos"]["public"])
    env = {
        **host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "LU_PYTHON": str(host_layout.python),
        "CLAUDE_PROJECT_DIR": str(project), "SESSION_EPIC": epic, "SESSION_SEAT": seat,
        "SESSION_HANDOFF_AGENT": f"claude-{epic}", "SESSION_STREAM_HARNESS": "claude-code",
    }
    payload = json.dumps({"hook_event_name": "SessionStart", "session_id": "foreign", "source": "compact"})
    result = _invoke_session_setup(_HOOK, cwd=project, env=env, payload=payload)
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert not any(word in context.lower() for word in ("recall", "score", "mint", "stop", "snapshot", "monitor"))
    assert "lu-driver-state render" in context and "lu-driver-state check" in context
    if seat == "cto":
        assert "render --lane cto" in context and "check --lane cto" in context and "200K" in context
    assert "handoff_note" in context and "lease" in context and "live workers" in context
    assert not (Path(host_layout.data["state_root"]) / ".agent/sessions/foreign.json").exists()
    worker = _invoke_session_setup(
        _HOOK, cwd=project, env={**env, "CLAUDE_NON_INTERACTIVE": "1", "LEARN_UKRAINIAN_DISPATCH_TASK_ID": "review"},
        payload=payload,
    )
    assert worker.returncode == 0 and not worker.stdout


def test_only_the_cto_outside_git_starts_without_asking_for_a_lease(tmp_path, host_layout):
    """Its launcher already holds the stream, in the terminal and in T3 Code. A second claim would be refused there,
    and every other seat still needs the one that this hook asks for."""
    runner = tmp_path / "runner.py"
    runner.write_text(
        "import os, sys\n"
        "if 'lu_machinery.hooks.session_start_gate' in sys.argv:\n"
        "    open(os.environ['SEEN'], 'w').write('\\n'.join(sys.argv))\n"
        "sys.exit(124)\n"
    )
    outside, checkout = Path(host_layout.data["cto"]["workspace"]), Path(host_layout.data["repos"]["public"])

    def claims(case: tuple[str, str, Path]) -> bool:
        harness, seat, project = case
        asked = tmp_path / f"{harness}-{seat}-{project.name}"
        env = {
            **host_layout.env, "HOME": str(tmp_path), "PATH": os.environ["PATH"], "LU_PYTHON": str(host_layout.python),
            "CLAUDE_PROJECT_DIR": str(project), "SESSION_EPIC": "epics", "SESSION_SEAT": seat,
            "SESSION_HANDOFF_AGENT": "claude-epics", "SESSION_STREAM_HARNESS": harness,
            "SESSION_BOUNDED_RUNNER": str(runner), "SEEN": str(asked),
        }
        _invoke_session_setup(_HOOK, cwd=project, env=env)
        return "--claim-lease" in asked.read_text().splitlines()

    cases = [(harness, seat, project) for harness in ("claude-code", "t3-code", "not-t3-code", "")
             for seat in ("cto", "driver") for project in (outside, checkout)]
    with ThreadPoolExecutor(4) as pool:
        silent = {case for case, claimed in zip(cases, pool.map(claims, cases), strict=True) if not claimed}
    assert silent == {("claude-code", "cto", outside), ("t3-code", "cto", outside)}


@pytest.mark.parametrize(("seat", "epic"), [("cto", "epics"), ("driver", "infra")])
def test_native_warning_keeps_save_state_hint_without_rearming_recall(tmp_path, host_layout, seat, epic):
    """The warning can independently send the seat to the retired mint command."""
    project = Path(host_layout.data["repos"]["public"])
    env = {
        **host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "LU_PYTHON": str(host_layout.python),
        "CLAUDE_PROJECT_DIR": str(project), "SESSION_EPIC": epic, "SESSION_SEAT": seat,
        "SESSION_HANDOFF_AGENT": f"claude-{epic}", "SESSION_STREAM_HARNESS": "claude-code",
    }
    record = Path(host_layout.data["state_root"]) / ".agent/sessions/session.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({
        "session_id": "session", "effective_profile_id": "native_claude",
        "actual_context_window_tokens": 1_000_000, "actual_context_window_provenance": "declared-profile",
        "rollover_warning_percentages": [25, 30, 35],
    }))
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 310_000}}}) + "\n")
    payload = json.dumps({"hook_event_name": "PostToolUse", "session_id": "session", "transcript_path": str(transcript)})
    result = _invoke_session_setup(_HOOK.with_name("context-monitor.sh"), cwd=project, env=env, payload=payload)
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Save current decisions" in context and "Keep working in small steps." in context
    assert "mint" not in context and "recall" not in context

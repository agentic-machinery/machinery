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
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import get_args

import pytest

from tests.dispatcher.conftest import await_file
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401 - the sandbox fixture's roots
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


@pytest.mark.parametrize("reader", [False, True])
def test_lesson_checkout_keeps_the_page_and_its_versions_without_another_course(sandbox, reader):
    """A page order used to bring every course and archived blob. A reader needs just the named page."""
    page = "site/src/data/bio/entries/anna/entry.json"
    other = "site/src/data/bio/entries/ivan/entry.json"
    history = "site/src/data/history/lessons/kyiv/lesson.json"
    blobs = "site/page-versions/blobs"
    saved, unrelated, owned = "a" * 64, "b" * 64, "e" * 64
    version = f"site/page-versions/bio/anna/{'c' * 64}/manifest.json"
    for name in (page, other, history, "site/src/data/history/retired.mjs", "docs/runbooks/new-page.md",
                 "plans/history-drafts/kyiv/text.md", f"{blobs}/{saved}", f"{blobs}/{unrelated}", f"{blobs}/{owned}", version):
        path = sandbox.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"files": {page: saved}}) if name == version else name)
    _git(sandbox.repo, "add", ".")
    _git(sandbox.repo, "commit", "-qm", "page and archived copies")
    _git(sandbox.repo, "push", "origin", "main")
    flags = (["--page", "bio/anna"] if reader else
             ["--mode", "workspace-write", "--owned-path", page, "--owned-path", f"{blobs}/{owned}"])
    task = sandbox.dispatch("blocked", *flags)
    tree = Path(json.loads((sandbox.tasks / f"{task[0]}.json").read_text())["cwd"])
    await_file(sandbox.tasks / f"{task[0]}.started")
    try:
        assert (tree / page).is_file()
        assert not (tree / history).exists()
        assert (tree / other).is_file() == (not reader)
        assert (tree / version).is_file() and (tree / blobs / saved).is_file()
        assert not (tree / blobs / unrelated).exists()
        assert (tree / blobs / owned).is_file() == (not reader)
        assert (tree / "docs/runbooks/new-page.md").is_file()
        if reader:
            assert not (tree / "plans/history-drafts/kyiv/text.md").exists()
        else:
            assert (tree / "site/src/data/history/retired.mjs").is_file()
            for name in (f"{blobs}/{'d' * 64}", "site/src/data/history/new.json"):
                (tree / name).parent.mkdir(parents=True, exist_ok=True)
                (tree / name).write_text("new")
                _git(tree, "add", name)
                assert _git(tree, "show", f":{name}") == "new"
            _git(tree, "restore", "--staged", "--worktree", "--", blobs, "site/src/data/history/new.json")
            _git(tree, "sparse-checkout", "add", "--", "/site/src/data/**", "/site/page-versions/blobs/**")
            assert (tree / history).is_file() and (tree / blobs / unrelated).is_file()
        assert _git(tree, "status", "--porcelain") == ""
    finally:
        (sandbox.tasks / f"{task[0]}.release").touch()
        sandbox.settle(task, expected=0 if reader else 1)


def test_course_writer_can_expand_for_site_checks_despite_non_utf8_filenames(sandbox):
    """A raw Git name broke pattern encoding, and course orders without a slug lacked the expansion command."""
    unusual = sandbox.repo / "docs" / os.fsdecode(b"old-\xe9.md")
    history = Path("site/src/data/history/lessons/kyiv/lesson.json")
    for path in (unusual, sandbox.repo / history):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture")
    _git(sandbox.repo, "add", ".")
    _git(sandbox.repo, "commit", "-qm", "course and legacy filename")
    _git(sandbox.repo, "push", "origin", "main")
    task = sandbox.dispatch("blocked", "--mode", "workspace-write", "--owned-path", "site/src/data/bio/**")
    await_file(sandbox.tasks / f"{task[0]}.started")
    try:
        tree = Path(json.loads((sandbox.tasks / f"{task[0]}.json").read_text())["cwd"])
        assert not (tree / history).exists()
        brief = (sandbox.tasks / f"{task[0]}.prompt").read_text()
        command = re.search(r"git sparse-checkout add .*", brief)
        assert command
        _git(tree, *shlex.split(command[0])[1:])
        assert (tree / history).is_file()
    finally:
        (sandbox.tasks / f"{task[0]}.release").touch()
        sandbox.settle(task, expected=1)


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
        "PYTEST_CURRENT_TEST": os.environ["PYTEST_CURRENT_TEST"],
        "LU_TEST_DISPATCH_HEALTHY_HOST": os.environ["LU_TEST_DISPATCH_HEALTHY_HOST"],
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


# The entry point, re-exec decision and the validated catalog/defaults readers.
# Keep the import list exact so a provider or execution module cannot slip into help.
_HELP_MODULES = {
    "lu_machinery", "lu_machinery.common", "lu_machinery.common.repo_root", "lu_machinery.dispatch",
    "lu_machinery.dispatcher", "lu_machinery.dispatcher.cli", "lu_machinery.dispatcher.primary", "lu_machinery.lib.redacted_environ",
    "lu_machinery.config_layer", "lu_machinery.config_layer.agent_defaults", "lu_machinery.config_layer.loader",
    "lu_machinery.config_layer.schemas", "lu_machinery.review", "lu_machinery.review.model_catalog",
    "lu_machinery.review.family_exclusions", "lu_machinery.review.role_resolution", "lu_machinery.review.ukrainian_seats",
    "lu_machinery.agent_runtime", "lu_machinery.agent_runtime.agy_accounts", "lu_machinery.agent_runtime.attempt_boundary",
    "lu_machinery.agent_runtime.attempt_safe_read", "lu_machinery.agent_runtime.env_sanitize",
    "lu_machinery.api", "lu_machinery.api.occupancy_sanitize", "lu_machinery.common.json_depth",
    "lu_machinery.common.user_config", "lu_machinery.host_context", "lu_machinery.state_paths",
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


usage = run(usage_error)
usage_loaded = sorted(name for name in sys.modules if name.startswith("lu_machinery."))
helps = {name: run(lambda name=name: entry(*name.split(), "--help")) for name in ["", *commands]}
loaded = sorted(name for name in sys.modules if name == "lu_machinery" or name.startswith("lu_machinery."))
print(json.dumps({"helps": helps, "usage": usage, "usage_loaded": usage_loaded, "loaded": loaded}))
"""


def test_help_and_usage_errors_load_no_execution_module(tmp_path, monkeypatch):
    """Help path pays for execution imports (#2045): help and usage errors must keep dispatcher execution modules unloaded.

    The values the help text prints from the modules that own them are spelled out in ``cli``;
    each must equal its owner, or the help would silently differ from what the command uses.
    """
    from lu_machinery.dispatcher import cli, git, store, watchdog
    from lu_machinery.dispatcher.types import ReviewAccess

    directory = tmp_path / "overrides"
    directory.mkdir()
    (directory / "agent_defaults.yaml").write_text("agents:\n  codex: {default_model: vendor-coder-9}\n")
    monkeypatch.setenv("LU_CONFIG_DIR", str(directory))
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
    for command in ("", "dispatch"):
        examples = [shlex.split(line) for line in report["helps"][command]["stdout"].splitlines()
                    if line.lstrip().startswith(".venv/bin/python ") and " --model " in line]
        [example] = [words for words in examples if words[words.index("--agent") + 1] in ("sol", "codex")]
        assert example[example.index("--model") + 1] == "vendor-coder-9"
    assert report["usage"]["code"] == 2 and "usage:" in report["usage"]["stderr"], report["usage"]
    assert "lu_machinery.review.model_catalog" not in report["usage_loaded"]
    assert "lu_machinery.config_layer.agent_defaults" not in report["usage_loaded"]
    assert set(report["loaded"]) <= _HELP_MODULES, sorted(set(report["loaded"]) - _HELP_MODULES)

    assert tuple(sorted(git.SPARSE_EXCLUDE_DEFAULT)) == cli._SPARSE_EXCLUDE_DEFAULT
    assert store.HANDOFF_RECEIPT_SCHEMA == cli._HANDOFF_RECEIPT_SCHEMA
    assert get_args(ReviewAccess) == cli._REVIEW_ACCESS
    assert watchdog.DEFAULT_SILENCE_TIMEOUT_S == cli._SILENCE_TIMEOUT_S
    assert watchdog.DEFAULT_INITIAL_RESPONSE_TIMEOUT_S == cli._INITIAL_RESPONSE_TIMEOUT_S


def test_invalid_help_configuration_does_not_break_task_status(sandbox, tmp_path):
    directory = tmp_path / "overrides"
    directory.mkdir()
    (directory / "model_catalog.yaml").write_text("execution_routing: {lexical_review: {effort: invalid}}\n")
    sandbox.env["LU_CONFIG_DIR"] = str(directory)
    result = sandbox.cli("status", "missing-one", "missing-two", expected=2)
    assert [json.loads(line)["error"] for line in result.stdout.splitlines()] == ["task_not_found"] * 2


def _source(code: Path) -> Path:
    """The module file behind a traced code object: ``pkg/__pycache__/x.cpython-312.pyc`` is ``pkg/x.py``."""
    if code.parent.name == "__pycache__":
        return code.parent.parent / f"{code.name.split('.', 1)[0]}.py"
    return code


# What the parent worker's product initializer does on import, as learn-ukrainian releases before #1778 do: it picks
# its own checkout as the product and fills an unset legacy primary alias with the product primary. It also logs
# what it saw and left, one JSON line per process, so the test observes the supervisor's environment independently.
_OLDER_PRODUCT_INIT = """import json, os
from pathlib import Path
from lu_machinery.common.repo_root import PRIMARY_ROOT_ENV, PRODUCT_ROOT_ENV, main_checkout_root
_CHECKOUT = Path(os.path.abspath(__file__)).parents[1]
_INHERITED = os.environ.get(PRODUCT_ROOT_ENV)
if not _INHERITED or main_checkout_root(Path(_INHERITED)) == main_checkout_root(_CHECKOUT):
    os.environ[PRODUCT_ROOT_ENV] = str(_CHECKOUT)
os.environ.setdefault(PRIMARY_ROOT_ENV, str(main_checkout_root(_CHECKOUT)))
with open(_CHECKOUT.parent / "product-init.jsonl", "a", encoding="utf-8") as _log:
    _log.write(json.dumps({"pid": os.getpid(), "product": os.environ.get(PRODUCT_ROOT_ENV),
                           "legacy_primary": os.environ.get(PRIMARY_ROOT_ENV)}) + "\\n")
"""
_ATTEMPT_HOOKS = "def bind_evidence_modules():\n    return None\n\n\ndef bind_receipt_modules():\n    return None\n"
# Every variable the host binding asserts: the bound test environment sets its own values or none.
_ASSERTED = (
    "LU_STATE_ROOT", "LEARN_UKRAINIAN_STATE_ROOT", "LU_TASKS_DIR", "LEARN_UKRAINIAN_BATCH_STATE_DIR", "FLEET_COMMS_ROOT",
    "LEARN_UKRAINIAN_OWNERSHIP_LEDGER", "LU_GITHUB_CACHE_DIR", "LU_GITHUB_SLUG", "LEARN_UKRAINIAN_GITHUB_SLUG",
    "LU_PRIMARY_REPO_ROOT", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", "LEARN_UK_REPO_ROOT", "LU_PYTHON",
    "LEARN_UKRAINIAN_PYTHON", "LEARN_UKRAINIAN_INFRA_PRIVATE_ROOT", "LU_FLEET_REPO_SELECTOR_FILE",
    "MONITOR_PROJECT_STATE_URL", "LU_PROFILE_PATH", "MONITOR_API_BASE_URL", "MONITOR_API_URL", "AB_MONITOR_URL",
    "MONITOR_API_URLS", "AB_MONITOR_URLS", "MONITOR_BASE_URLS", "LU_REPOS_ROOT", "LU_PRODUCT_ROOT", "LU_HOST_CONTEXT",
)
_LAUNCH_MAP_PROBE = """
import contextlib, io, json, os, sys
from pathlib import Path
from lu_machinery import host_context
from lu_machinery.dispatcher import cli, environment, store, worker, write_boundary
from lu_machinery.dispatcher.types import Invocation, TaskSpec

worktree, task_file = Path(sys.argv[1]), Path(sys.argv[2])
before = dict(os.environ)
spec = TaskSpec("launch-map-probe", "codex", "gpt-6.2-sol", "high", "read-only", worktree,
                task_file.with_suffix(".prompt"), task_file.with_suffix(".result"))
write_boundary.credential_files = lambda *_: []
invocation = Invocation(["/bin/sh"], None, {"PATH": os.environ["PATH"]}, None)


def launch_maps():
    argv = write_boundary.launcher(spec, invocation, task_file)
    host = dict(argv[i + 1].split("=", 1) for i in range(len(argv) - 1) if argv[i] == "--host-env")
    supervisor, provider = worker._supervisor_trace_env({}), environment.child_env(spec)
    return {name: [env.get(name) for env in (supervisor, provider, host)]
            for name in ("LU_PRODUCT_ROOT", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT")}


report = {"maps": launch_maps()}
# A provider's own root values never select the launcher's host roots.
invocation = Invocation(["/bin/sh"], None, {"PATH": os.environ["PATH"], "LU_PRODUCT_ROOT": str(worktree),
                                            "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": str(worktree)}, None)
report["provider_supplied"] = launch_maps()
# A provider value that already matches is not repeated as a host setting.
invocation = Invocation(["/bin/sh"], None, {"PATH": os.environ["PATH"], **{
    name: environment.child_env(spec)[name] for name in ("LU_PRODUCT_ROOT", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT")}}, None)
report["provider_matching"] = launch_maps()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    report["list"] = cli.main(["list"])
report["reusable_main_kept_env"] = dict(os.environ) == before
conflicts = {}
for label, name, value in json.loads(sys.argv[3]):
    os.environ[name] = value
    try:
        for build in (lambda: worker._supervisor_trace_env({}), lambda: environment.child_env(spec),
                      lambda: write_boundary.launcher(spec, invocation, task_file)):
            try:
                build()
                conflicts.setdefault(label, []).append("UNEXPECTED_OK")
            except host_context.HostContextError as exc:
                conflicts.setdefault(label, []).append(f"{exc.code}: {exc}")
    finally:
        os.environ.clear()
        os.environ.update(before)
report["conflicts"] = conflicts
# The executable entry's initialization, then a bound review supervisor's preload (product hooks with the older
# initializer) and the settlement step that crashed (#2067).
cli._initialize_process_roots()
worker.load_post_start_code(True)
record = {"task_id": "bound-review-probe", "run_nonce": "nonce", "status": "running", "schema_version": 2}
store.record_path(record["task_id"]).write_text(json.dumps(record), encoding="utf-8")
store.begin_settlement(record)
report["bound_review"] = {"settling": bool(record.get("settling_at")), "product": os.environ["LU_PRODUCT_ROOT"],
                          "legacy_primary": os.environ["LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"],
                          "hooks": "scripts.curriculum.review_attempt_hooks" in sys.modules}
print(json.dumps(report))
"""


def test_child_dispatch_inherits_worktree_root_variables_and_crashes_supervisor(sandbox, tmp_path):
    """Defect class: child dispatch inherits worktree root variables and crashes its supervisor (#2067).

    A worker in another registered repository's dispatch worktree starts a child dispatch on a bound host with split
    machinery, product and state roots. It inherits a dispatch-worktree ``LU_PRODUCT_ROOT`` of a sparse product
    checkout (no admission policy) and no legacy primary alias, and the product's older initializer fills that alias
    with the product primary when the supervisor imports its hooks. The child must start and settle (ordinary,
    review and cancelled runs) with its record in the bound store; every launch map must carry the bound product
    primary and machinery primary; a genuine conflict must refuse, typed and named, before any provider runs.
    """
    from tests.helpers.monitor import UNREACHABLE_MONITOR_URL
    from tests.host_context.conftest import build_host_layout

    product = sandbox.repo
    (product / "scripts" / "__init__.py").write_text(_OLDER_PRODUCT_INIT, encoding="utf-8")
    (product / "scripts" / "curriculum" / "review_attempt_hooks.py").write_text(_ATTEMPT_HOOKS, encoding="utf-8")
    _git(product, "add", "-A")
    _git(product, "commit", "-qm", "older product initializer")
    _git(product, "push", "-q", "origin", "main")
    inherited = product / ".worktrees" / "dispatch" / "codex" / "parent-task"
    _git(product, "worktree", "add", "-q", "--detach", str(inherited))
    (inherited / "scripts" / "curriculum" / "admission_policy.v1.json").unlink()  # a sparse parent worktree

    layout = build_host_layout(tmp_path / "host")
    machinery = Path(layout.data["repos"]["machinery"])
    _git(machinery, "commit", "--allow-empty", "-qm", "machinery")
    caller = machinery / ".worktrees" / "dispatch" / "claude" / "parent-task"
    _git(machinery, "worktree", "add", "-q", "--detach", str(caller))
    layout.data["repos"]["public"] = str(product)
    layout.data["runtime"]["python"] = layout.data["products"]["public"]["python"] = sandbox.python
    layout.data["monitor_url"] = UNREACHABLE_MONITOR_URL
    layout.write()
    state = Path(layout.data["state_root"])
    tasks = state / "batch_state" / "tasks"
    env = {name: value for name, value in sandbox.env.items() if name not in _ASSERTED}
    env.update(LU_HOST_CONTEXT=str(layout.file), LU_STATE_ROOT=str(state), LU_TASKS_DIR=str(tasks),
               LEARN_UKRAINIAN_PYTHON=sandbox.python, LU_PRODUCT_ROOT=str(inherited))
    entry = str(product / "lu_machinery" / "dispatch.py")

    def cli(*args, expected=0, overrides=None):
        result = subprocess.run([sandbox.python, entry, *args], cwd=caller, env={**env, **(overrides or {})},
                                text=True, capture_output=True, timeout=60)
        assert result.returncode == expected, (result.stdout, result.stderr[-4000:])
        return result

    def settle(task, expected=0):
        return json.loads(cli("wait", *task[:1], "--run-nonce", task[1], "--timeout", "30",
                              "--poll-interval", "0.05", expected=expected).stdout)

    plan = json.loads(cli("dispatch", "--agent", "sol", "--model", "echo", "--prompt", "plan", "--dry-run").stdout)
    assert Path(plan["record_path"]).parent == tasks
    assert Path(plan["worktree"]).parents[1] == product / ".worktrees" / "dispatch"

    ordinary = cli("dispatch", "--agent", "sol", "--model", "echo", "--prompt", "literal final response")
    record = settle(ordinary.stdout.splitlines())
    assert (record["status"], record["returncode"], record["error"]) == ("done", 0, None)
    assert Path(record["result_file"]).read_text() == "literal final response"
    assert (tasks / f"{record['task_id']}.json").is_file() and not sandbox.tasks.exists()
    assert not Path(record["worktree_path"]).exists()  # cleanup removed the child's own worktree

    receipt = ('{"schema_version":"code-review-findings.v1","overall":{"correctness":"correct",'
               '"explanation":"No defects.","confidence":0.9,"review_complete":true},"findings":[]}')
    reviewed = cli("dispatch", "--agent", "sol", "--model", "echo", "--prompt", receipt,
                   "--require-review-verdict", *sandbox.review_target("echo"))
    review = settle(reviewed.stdout.splitlines())
    assert (review["status"], review["error"]) == ("done", None)

    blocked = cli("dispatch", "--agent", "sol", "--model", "blocked", "--prompt", "wait").stdout.splitlines()
    await_file(tasks / f"{blocked[0]}.started")
    cancelled = json.loads(cli("cancel", blocked[0], "--run-nonce", blocked[1]).stdout)
    assert (cancelled["status"], cancelled["error"]) == ("cancelled", "cancelled by client")

    # Every supervisor, and the foreground review admission, imported the product initializer with bound roots.
    seen = [json.loads(line) for line in (product.parent / "product-init.jsonl").read_text().splitlines()]
    assert {record["pid"], review["pid"], cancelled["pid"]} <= {row["pid"] for row in seen}
    assert {(row["product"], row["legacy_primary"]) for row in seen} == {(str(product), str(machinery))}

    conflicts = [
        ("legacy_primary", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(product)),
        ("linked_legacy_primary", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(caller)),
        ("modern_primary", "LU_PRIMARY_REPO_ROOT", str(product)),
        ("unregistered_product", "LU_PRODUCT_ROOT", str(tmp_path)),
    ]
    for _label, name, value in conflicts:
        refused = cli("dispatch", "--agent", "sol", "--model", "echo", "--prompt", "refuse",
                      expected=2, overrides={name: value})
        assert refused.stderr.startswith("dispatcher: ") and name in refused.stderr, refused.stderr
    assert sorted(path.name for path in tasks.glob("*.json")) == sorted(
        f"{item['task_id']}.json" for item in (record, review, cancelled))
    missing = cli("dispatch", "--agent", "sol", "--model", "echo", "--prompt", "refuse", "--dry-run",
                  expected=2, overrides={"LU_HOST_CONTEXT": str(tmp_path / "absent.json")})
    assert "dispatcher: " in missing.stderr

    probe = subprocess.run(
        [str(layout.python), "-I", "-c", _LAUNCH_MAP_PROBE, str(inherited), str(tasks / "launch-map-probe.json"),
         json.dumps(conflicts)],
        cwd=caller, env={**env, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60,
    )
    assert probe.returncode == 0, probe.stderr[-4000:]
    report = json.loads(probe.stdout)
    bound = {"LU_PRODUCT_ROOT": [str(product)] * 3, "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": [str(machinery)] * 3}
    assert report["maps"] == report["provider_supplied"] == bound
    assert report["provider_matching"] == {name: [*values[:2], None] for name, values in bound.items()}
    assert report["list"] == 0 and report["reusable_main_kept_env"] is True
    assert report["bound_review"] == {"settling": True, "product": str(product), "legacy_primary": str(machinery),
                                      "hooks": True}
    assert report["conflicts"] == {
        label: [f"legacy_conflict: {name} disagrees with host context"] * 3 for label, name, _value in conflicts
    }

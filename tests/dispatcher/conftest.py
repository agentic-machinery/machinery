"""Shared dispatcher fixtures."""

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import time
import venv
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from lu_machinery.common.repo_root import machinery_root
from lu_machinery.dispatcher import environment, git, ownership, providers, worker
from tests.dispatcher.worker_reap import Reaper, reap_root
from tests.helpers import current_sol
from tests.helpers.monitor import UNREACHABLE_MONITOR_URL, UNREACHABLE_TOOL_TIMING_URL

# AGY copies ``providers.read_only_refusal`` at import. Imported first inside a test that replaces it, AGY kept the
# replacement for every later test of the process.
providers.load("agy")

CURRENT_SOL = current_sol()





DOCTOR_NOT_FETCHED = "Managed settings (remote): not fetched — requires an Enterprise or Team subscription"


def write_non_spend_down_codex_a_config(base_dir: Path) -> Path:
    """Write a private LU_CONFIG_DIR disabling codex:a spend_down when no Monitor runs (#3009)."""
    pace_dir = base_dir / "pace-config"
    pace_dir.mkdir(mode=0o700, exist_ok=True)
    pace_dir.chmod(0o700)
    pace_file = pace_dir / "pool_pace.yaml"
    pace_file.write_text('subscription_pools:\n  "codex:a":\n    spend_down: false\n', encoding="utf-8")
    pace_file.chmod(0o600)
    return pace_dir.resolve()


@pytest.fixture
def hermetic_monitor(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dispatcher tests running without a live Monitor also disable codex:a spend_down (#3009).

    Extends ``tests/conftest.py::hermetic_monitor`` with a private, non-Git
    ``LU_CONFIG_DIR`` setting ``codex:a`` ``spend_down: false``. Production
    ``pool_pace.yaml`` sets ``codex:a`` ``spend_down: true`` so real dispatches
    fail closed with ``CREDITS_UNREADABLE`` when Monitor is unreachable; tests
    requesting ``hermetic_monitor`` intentionally run with no Monitor server.
    """
    monkeypatch.setenv("LU_MONITOR_LOOPBACK", UNREACHABLE_MONITOR_URL)
    monkeypatch.setenv("TOOL_TIMING_API_URL", UNREACHABLE_TOOL_TIMING_URL)
    monkeypatch.setenv("DELEGATE_MONITOR_API", UNREACHABLE_MONITOR_URL)
    pace_dir = write_non_spend_down_codex_a_config(tmp_path_factory.mktemp("hermetic-pace-config"))
    monkeypatch.setenv("LU_CONFIG_DIR", str(pace_dir))


@pytest.fixture
def grok_open(hermetic_monitor) -> None:
    """Reopen the closed ``grok-4.7`` row (``modes: []``) through a host override.

    For tests of the Cursor and Grok transports and of old Grok records, which must keep working while the
    fleet keeps Grok closed.
    """
    override = Path(os.environ["LU_CONFIG_DIR"]) / "model_catalog.yaml"
    override.write_text("models:\n  grok-4.7:\n    modes: [danger, read-only, workspace-write]\n", encoding="utf-8")
    override.chmod(0o600)


@pytest.fixture
def grok5_open(hermetic_monitor) -> None:
    """Grok 5 as it is once its name is entered: the made-up names here stand for the ones its CLI will show."""
    override = Path(os.environ["LU_CONFIG_DIR"]) / "model_catalog.yaml"
    override.write_text("models:\n  xai-grok5:\n    observed_name: {selector: made-up-selector, reported: made-up-report}\n",
                        encoding="utf-8")
    override.chmod(0o600)


@pytest.fixture
def sources_product_root(configured_roots, tmp_path_factory, monkeypatch):
    """Keep Sources MCP data local to these dispatcher cases, away from other tranches."""
    from lu_machinery.review import product_hooks

    product = tmp_path_factory.getbasetemp() / "t5-sources-product"
    if not product.exists():
        shutil.copytree(configured_roots.product, product)
        source = Path(__file__).parent / "fixtures" / "product.mcp.json"
        (product / ".mcp.json").write_bytes(source.read_bytes())
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(product))
    before_modules = {
        name: module
        for name, module in sys.modules.items()
        if name == "scripts" or name.startswith("scripts.")
    }
    before_path = list(sys.path)
    for name in before_modules:
        del sys.modules[name]
    product_hooks._attempt_hooks_from.cache_clear()
    try:
        yield product
    finally:
        product_hooks._attempt_hooks_from.cache_clear()
        for name in [n for n in sys.modules if n == "scripts" or n.startswith("scripts.")]:
            del sys.modules[name]
        sys.modules.update(before_modules)
        sys.path[:] = before_path


@pytest.fixture(scope="session", autouse=True)
def dispatcher_worker_reaper() -> Iterator[Reaper]:
    """Fail the session if a dispatcher test left a detached worker alive.

    Defect class: a test leaks a detached worker process. The failure names that
    test and the pid. Per-test teardown kills the worker's group; this check is
    what remains at session end.
    """
    reaper = Reaper.start()
    try:
        yield reaper
    finally:
        reaper.finish()


@pytest.fixture(autouse=True)
def end_detached_dispatcher_workers(request: pytest.FixtureRequest, tmp_path: Path, dispatcher_worker_reaper: Reaper):
    """End workers this test detached, including when pytest-timeout uses ``os._exit``.

    The reaper is armed before the test body. Fixture teardown kills the groups.
    ``os._exit`` skips that teardown; the reaper's parent-death pipe does not.
    """
    dispatcher_worker_reaper.activate(tmp_path, request.node.nodeid)
    try:
        yield
    finally:
        dispatcher_worker_reaper.reap(tmp_path)


@pytest.fixture(autouse=True)
def claude_doctor(tmp_path_factory, monkeypatch):
    """A read-only Claude dispatch asks ``claude doctor`` for server-managed settings; answer as a consumer login.

    CI has no Claude Code, and a developer host's own login must not decide a test. Tests that start a
    provider ``claude`` put their own stub first on ``PATH``.
    """
    return install_claude_doctor_stub(tmp_path_factory.mktemp("claude-doctor"), monkeypatch)


def install_claude_doctor_stub(bin_dir, monkeypatch):
    """Put a ``claude`` that answers only ``claude doctor``, as a consumer login, first on ``PATH``."""
    stub = bin_dir / "claude"
    stub.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"if sys.argv[1:] != ['doctor']:\n    sys.exit('claude doctor stub: ' + ' '.join(sys.argv[1:]))\n"
        f"print({DOCTOR_NOT_FETCHED!r})\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}")
    return stub



SOURCE = machinery_root().parent

# The stub provider switches behavior on the model string. These names are not
# catalog ids. The sandbox copy aliases them to the sol seat so the unknown-pin
# guard admits the fixture and the provider still receives the original string.
# The production catalog does not gain them.
STUB_MODELS = (
    "echo", "blocked", "tree", "governed", "escape", "pushed", "unpushed", "dirty",
    "pushed-dirty", "pushed-nested", "capacity", "capacity-dirty", "file", "crash",
    "error", "empty", "fail", "cancel", "vendor/model",
    "requested-model-is-not-proof", "explicit-model", "stub", "approved-model",
    "unknown-model",
)


@pytest.fixture(autouse=True)
def admit_stub_models(monkeypatch):
    """Fixture model strings are not catalog ids. Waive only the unknown-pin guard."""
    from lu_machinery.dispatcher import checks

    real_admission = checks.check_model_admission

    def admission(agent, model, mode, options, prompt):
        if str(model or "").strip().split("[", 1)[0] in STUB_MODELS:
            return None
        return real_admission(agent, model, mode, options, prompt)

    monkeypatch.setattr(checks, "check_model_admission", admission)


def run_git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], text=True, capture_output=True, check=True, timeout=30
    ).stdout.strip()


# A test double for the native read-only review boundary (#423). The sandbox's stub providers mark their progress beside
# their prompt in the task store and some run in the primary itself, both of which the real boundary
# refuses; these tests' subject is delivery, scope and supervision, not containment, which
# tests/dispatcher/test_write_boundary.py covers with real bubblewrap.
WRITE_BOUNDARY_DOUBLE = """import sys

RECEIPT_SUFFIX = ".write-boundary.json"
BROKER_ENV = "LU_WRITE_BOUNDARY_BROKER"
_BROKER_INSIDE = "/run/lu-write-boundary/broker.sock"
PLACEMENT_HOST_CONTEXT_ENV = "LU_PLACEMENT_HOST_CONTEXT_SOURCE"


def sources_command():
    return [sys.executable, "-I", "/run/lu-write-boundary/sources-stdio.py", "/run/lu-write-boundary/sources.sock"]


def launcher(spec, invocation, task_file):
    return list(invocation.argv)


def verify(task_file, task_id, mode="read-only"):
    return {"status": "test-double", "mode": mode}, None


def discard(task_id):
    return None
"""


@pytest.fixture
def sandbox(tmp_path, hermetic_monitor, configured_roots, sources_product_root, monkeypatch):
    repo, tasks = tmp_path / "public", tmp_path / "tasks"
    remote = tmp_path / "remote.git"
    repo.mkdir()
    run_git(repo, "init", "-b", "main")
    run_git(repo, "config", "user.email", "stub@example.invalid")
    run_git(repo, "config", "user.name", "Stub")
    # Test doubles are overlaid on bytes from the installed wheel, never checkout code.
    for package in ("dispatcher", "common", "review", "storage", "lib", "fleet", "config", "schemas", "sql"):
        shutil.copytree(SOURCE / "lu_machinery" / package, repo / "lu_machinery" / package,
                        ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(SOURCE / "lu_machinery/dispatch.py", repo / "lu_machinery/dispatch.py")
    (repo / "lu_machinery/__init__.py").write_text(
        f"__path__.append({str(SOURCE / 'lu_machinery')!r})\n"
    )
    # Overlay api.subscriptions so PACE_CONFIG_PATH resolves into the sandbox's config/
    # (matching machinery_path("config") inside sandbox subprocesses for both packaged
    # defaults and LU_CONFIG_DIR overrides, #3009).
    (repo / "lu_machinery/api").mkdir()
    (repo / "lu_machinery/api/__init__.py").write_text(
        f"__path__.append({str(SOURCE / 'lu_machinery/api')!r})\n"
    )
    shutil.copy2(SOURCE / "lu_machinery/api/subscriptions.py", repo / "lu_machinery/api/subscriptions.py")
    shutil.copytree(SOURCE / "agents_extensions", repo / "agents_extensions", ignore=shutil.ignore_patterns("__pycache__"))
    config = repo / "lu_machinery/config"
    (config / "fleet_repos.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "public": {
                        "default": True,
                        "local_name": "public",
                        "github": str(remote),
                        "transport": "file",
                        "role": "public-monorepo",
                    },
                    "private": {"local_name": "private", "github": "example/private", "role": "private-product"},
                }
            }
        )
    )
    shutil.copy(SOURCE / "lu_machinery/config/model_catalog.yaml", config / "model_catalog.yaml")
    catalog_copy = yaml.safe_load((config / "model_catalog.yaml").read_text())
    astra = catalog_copy["models"]["gpt-6.3-astra"]
    astra["aliases"] = [*(astra.get("aliases") or []), *STUB_MODELS]
    (config / "model_catalog.yaml").write_text(yaml.safe_dump(catalog_copy, sort_keys=False))
    shutil.copy(SOURCE / "lu_machinery/config/credit_lanes.yaml", config / "credit_lanes.yaml")
    # Sandbox runs against hermetic_monitor (unreachable Monitor, no routing-budget snapshot).
    # Disable codex:a spend_down in the sandbox copy of pool_pace.yaml so non-spend-down
    # dispatcher/delivery/worktree tests are not refused with CREDITS_UNREADABLE (#3009);
    # production pool_pace.yaml and fail-closed dispatch_admission stay untouched.
    pace_copy = yaml.safe_load((config / "pool_pace.yaml").read_text(encoding="utf-8"))
    if isinstance(pace_copy, dict) and isinstance(pace_copy.get("subscription_pools"), dict):
        codex_a = pace_copy["subscription_pools"].get("codex:a")
        if isinstance(codex_a, dict):
            codex_a["spend_down"] = False
    (config / "pool_pace.yaml").write_text(yaml.safe_dump(pace_copy, sort_keys=False), encoding="utf-8")
    # This checkout is the product checkout of the copied machinery (product_root, C-4746): it
    # carries the product marker, and the product files the dispatcher reads come from it, with
    # the review hooks module the hooks file names.
    marker = repo / "curriculum/l2-uk-en/curriculum.yaml"
    marker.parent.mkdir(parents=True)
    marker.write_text("levels: {}\n")
    (repo / "scripts/curriculum").mkdir(parents=True)
    for name in ("review_hooks.v1.json", "admission_policy.v1.json"):
        shutil.copy(configured_roots.product / "scripts/curriculum" / name, repo / "scripts/curriculum")
    shutil.copytree(sources_product_root, repo, dirs_exist_ok=True)
    schema_dir = repo / "schemas"
    schema_dir.mkdir()
    shutil.copy(SOURCE / "lu_machinery/schemas/code-review-findings.v1.schema.json", schema_dir)
    shutil.copy(Path(__file__).with_name("stub_provider.py"), repo / "lu_machinery/dispatcher/providers/codex.py")
    (repo / "lu_machinery/dispatcher/write_boundary.py").write_text(WRITE_BOUNDARY_DOUBLE)
    # A write worker's TMPDIR is its task scratch: the subprocess dispatcher and an in-process supervise both get a
    # private base, never /var/tmp.
    scratch_base = tmp_path / "var-tmp"
    scratch_base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", scratch_base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)  # the test base is longer than a real one
    environment_py = repo / "lu_machinery/dispatcher/environment.py"
    pinned = 'TASK_SCRATCH_BASE = Path("/var/tmp")'
    assert pinned in environment_py.read_text()
    budget = "TASK_SCRATCH_PATH_MAX = 72"
    assert budget in environment_py.read_text()
    source = environment_py.read_text().replace(pinned, f"TASK_SCRATCH_BASE = Path({str(scratch_base)!r})")
    environment_py.write_text(source.replace(budget, "TASK_SCRATCH_PATH_MAX = 4096"))
    monkeypatch.setattr(worker.write_boundary, "launcher", lambda _spec, invocation, _task: list(invocation.argv))
    monkeypatch.setattr(worker.write_boundary, "verify", lambda _task, _id, mode="workspace-write": (
        {"status": "test-double", "mode": mode}, None))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-m", "fixture")
    # Origin advertises main as its default branch: review authorship is read from it (C-2902).
    run_git(repo, "init", "--bare", "--initial-branch=main", str(remote))
    run_git(repo, "remote", "add", "origin", str(remote))
    run_git(repo, "push", "-u", "origin", "main")
    # The dispatcher runs as a subprocess here, out of reach of the in-process probe stub
    # (conftest ``dispatch_slice_probe``); without the forced fallback it asks the host user
    # manager and starts every stub worker in a real ``lu-worker-*`` scope.
    env = {**os.environ, "LU_TASKS_DIR": str(tasks), "LU_DISPATCH_ISOLATION": "fallback",
           "LU_STATE_ROOT": str(repo), "LU_PRODUCT_ROOT": str(repo), "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": str(repo)}
    env.pop("PYTHONPATH", None)
    if "LU_NODE_TOOLCHAIN_DIRS" not in env:
        from lu_machinery.dispatcher import site_deps

        try:
            toolchain_dir = site_deps.resolve_toolchain_dir(repo, env=env)
        except site_deps.NodeToolchainError:
            toolchain_dir = None
        if toolchain_dir is not None:
            env["LU_NODE_TOOLCHAIN_DIRS"] = str(toolchain_dir)
    # The dispatcher launches its supervisor and hooks as `sys.executable -I -m lu_machinery...`, so neither
    # the working directory nor PYTHONPATH reaches them. This interpreter's site imports the overlay first,
    # then the installed wheel, so those children run the same test doubles as the dispatcher itself.
    interpreter = tmp_path / "interpreter"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(interpreter)
    site = Path(subprocess.run(
        [str(interpreter / "bin/python"), "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        text=True, capture_output=True, check=True, timeout=30,
    ).stdout.strip())
    (site / "dispatcher-overlay.pth").write_text(f"{repo}\n{sysconfig.get_paths()['purelib']}\n")
    python = str(interpreter / "bin/python")

    def cli(*args, expected=0, stdin=None):
        result = subprocess.run(
            [python, "lu_machinery/dispatch.py", *args],
            cwd=repo,
            env=env,
            input=stdin,
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == expected, (result.stdout, result.stderr)
        return result

    def dispatch(model="echo", *args):
        result = cli("dispatch", "--agent", "sol", "--model", model, "--prompt", "literal final response", *args)
        task_id, nonce = result.stdout.splitlines()
        return task_id, nonce

    def settle(task, expected=0):
        record = json.loads(
            cli(
                "wait", task[0], "--run-nonce", task[1], "--timeout", "15", "--poll-interval", "0.02", expected=expected
            ).stdout
        )
        # A terminal record precedes supervisor exit; recovery must see its claim released (#12121).
        # The exit has its own limit: a slow wait must not use it up.
        deadline = time.monotonic() + 15
        while worker._identity(record["pid"]) == record["process_start"]:
            assert time.monotonic() < deadline, "supervisor still alive after settlement"
            time.sleep(0.02)
        return record

    def sweep():
        result = subprocess.run(
            [sys.executable, "-c", "from lu_machinery.dispatcher.worker import settle_left_worktrees; settle_left_worktrees()"],
            cwd=repo, env=env, text=True, capture_output=True, timeout=30,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)

    def review_models(*models):
        """File the stub reviewer ``models`` under OpenAI in the sandbox catalog copy only."""
        catalog = yaml.safe_load((config / "model_catalog.yaml").read_text())
        extra = [m for m in models if m not in catalog["models"]]
        if extra:
            catalog["models"]["gpt-6.3-astra"].setdefault("runtime_model_ids", []).extend(extra)
            (config / "model_catalog.yaml").write_text(yaml.safe_dump(catalog, sort_keys=False))

    def review_target(*models):
        """Arguments for a read-only review of one Anthropic-authored commit by the stub ``models``.

        A review needs a reviewed range and a reviewer family outside its authors (C-2902).
        """
        review_models(*models)
        head = run_git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m",
                       "authored change\n\nX-Agent: claude/claude-opus-5-5")
        return "--effort", "medium", "--base", "main", "--pinned-head", head

    box = SimpleNamespace(repo=repo, tasks=tasks, remote=remote, env=env, python=python, cli=cli, dispatch=dispatch,
                          settle=settle, sweep=sweep, review_models=review_models, review_target=review_target,
                          scratch_base=scratch_base)
    try:
        yield box
    finally:
        # cancel() only signals a supervisor that is still the recorded process. The provider
        # is its own session, and pytest-timeout's os._exit never reaches this fixture.
        reap_root(tmp_path)
        shutil.rmtree(repo / "lu_machinery")
        shutil.rmtree(repo / "agents_extensions")


def await_file(path, *, ready=lambda content: True):
    deadline = time.monotonic() + 10
    while not path.exists() or not (content := path.read_text()) or not ready(content):
        assert time.monotonic() < deadline, f"stub did not populate {path.name}"
        time.sleep(0.02)
    return content


def prior_worktree(sandbox, name="prior-round", start="origin/main"):
    """An earlier round's worktree; a task's own clean worktree is removed when it settles."""
    tree = sandbox.repo / ".worktrees/dispatch/codex" / name
    git.create_worktree(sandbox.repo, tree, f"codex/{name}", run_git(sandbox.repo, "rev-parse", start))
    return tree


def local_branches(repo):
    return run_git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


def in_process_repo(sandbox, monkeypatch):
    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setenv("LU_STATE_ROOT", str(sandbox.repo))
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(sandbox.repo))
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(sandbox.repo))
    monkeypatch.setattr(git, "machinery_path", lambda _rel: sandbox.repo / "lu_machinery/config/fleet_repos.yaml")


@pytest.fixture
def delivery_settle(sandbox):
    run_git(sandbox.repo, "push", "origin", "main:release")
    # The probes reuse one worktree; a borrowed (--cwd) worktree survives each settlement.
    tree = prior_worktree(sandbox, "delivery-probe", "origin/release")
    record = sandbox.settle(sandbox.dispatch("echo", "--cwd", str(tree), "--base", "origin/release"))
    # Synthetic write records need the trusted remote omitted from read-only dispatches.
    record["worktree_remote_url"] = str(sandbox.remote)
    # Existing settle probes also cover records created before the start-SHA field.
    record.pop("worktree_start_sha", None)
    def settle(model="echo", owned=("delivered.txt",)):
        record.update(mode="workspace-write", model=model, status="running", owned_paths=list(owned or []))
        if owned is None:
            record.pop("owned_paths")
        path = sandbox.tasks / f"{record['task_id']}.json"
        # Each probe supervises this one record again, which production never does (a task id is dispatched once).
        # The previous probe ran as a fallback launch, whose scratch settlement keeps for tmp_sweep's settled-task
        # rule; it is cleared here as that sweep would, so the exclusive scratch creation sees a fresh name.
        if (kept := sandbox.scratch_base / record["task_id"]).exists():
            shutil.rmtree(kept)
        path.write_text(json.dumps(record))
        subprocess.run([
            sys.executable, "-c", "import sys; from pathlib import Path; "
            "from lu_machinery.dispatcher.worker import supervise; "
            "supervise(Path(sys.argv[1]), {}, 0.2 if sys.argv[2] == 'blocked' else 10)", str(path), model,
        ], cwd=sandbox.repo, env=sandbox.env, check=True, timeout=30)
        return json.loads(path.read_text())
    return record, settle


@pytest.fixture
def merged_delivery_world(tmp_path, monkeypatch):
    """A write task whose branch cannot show its delivery, with a scripted GitHub and ownership ledger."""
    from lu_machinery.common import github_client
    from lu_machinery.orchestration import pr_ownership

    world = SimpleNamespace(
        prs={}, files={}, messages={}, listed=[], search_listed=None, branch_pages=None, published=(None, True), lookup_error=None,
        record={
            "task_id": "merge-probe", "agent": "claude", "mode": "workspace-write", "status": "done", "error": None,
            "owned_paths": ["docs/owned.md"], "worktree_remote_url": "https://github.com/org/repo.git",
            "worktree_base_ref": "origin/main", "worktree_branch": "claude/merge-probe", "publish_branch": None,
            "started_at": "2026-10-29T08:00:00+00:00", "worktree_base_sha": "c" * 40, "head_sha": "a" * 40,
            "commits_ahead": 0,
            "push_state": "unpushed", "worktree_dirty_on_exit": False,
        },
    )

    current_pr = None

    def gh(args, **_):
        nonlocal current_pr
        if world.lookup_error:
            raise world.lookup_error
        words = args[1:]
        endpoint = words[-1] if words and words[0] == "api" else ""
        repo_name = "/".join(endpoint.split("/")[1:3]) if endpoint.startswith("repos/") else "org/repo"
        if words[0] == "api" and "/pulls?" in endpoint:
            assert "--slurp" in words and "pulls?state=closed" not in endpoint, words
            if world.branch_pages is not None:
                out = json.dumps(world.branch_pages)
            else:
                rows = [
                    {
                        "number": pr["number"],
                        "state": "open" if world.prs.get(pr["number"], {}).get("state") == "OPEN" else "closed",
                        "merged_at": (
                            None if world.prs.get(pr["number"], {}).get("state") == "OPEN"
                            else world.prs.get(pr["number"], {}).get("mergedAt", "2026-10-29T09:00:00Z")
                        ),
                        "head": {
                            "ref": pr["headRefName"],
                            "sha": pr.get("headRefOid", world.prs.get(pr["number"], {}).get("headRefOid")),
                            "repo": {"full_name": "other/repo" if pr.get("isCrossRepository") else repo_name},
                        },
                        "base": {"repo": {"full_name": repo_name}},
                    }
                    for pr in world.listed
                ]
                out = json.dumps([rows])
        elif words[:2] == ["pr", "view"]:
            number = int(words[2])
            current_pr = number
            branch = next((pr["headRefName"] for pr in world.listed if pr["number"] == number),
                          world.record["worktree_branch"])
            out = json.dumps({"headRefName": branch, **world.prs[number]})
        elif words[0] == "api" and endpoint.endswith("/pulls"):
            assert "--slurp" in words, words
            out = json.dumps([[
                {
                    "number": pr["number"],
                    "head": {"sha": pr["headRefOid"], "repo": {"full_name": repo_name}},
                    "base": {"repo": {"full_name": "other/repo" if pr.get("isCrossRepository") else repo_name}},
                }
                for pr in world.listed if "headRefOid" in pr
            ]])
        elif words[0] == "api" and "/commits?" in endpoint:
            assert "--slurp" in words, words
            number = int(endpoint.split("/")[4])
            msg = world.messages.get(number, "deliver\n\nX-Agent: claude/merge-probe")
            out = json.dumps([[{"commit": {"message": msg}}]])
        else:
            raise AssertionError(words)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    state = tmp_path / "state.json"
    monkeypatch.setattr(pr_ownership, "state_path", lambda: state)
    monkeypatch.setattr(github_client, "run", gh)
    monkeypatch.setattr(git, "_canonical_publication", lambda *_: world.published)
    @contextmanager
    def ownership_git(_record, head=None):
        if head is None:
            raise subprocess.CalledProcessError(128, ["git", "fetch"], stderr="branch gone")
        yield Mock(side_effect=lambda command, *args, **kwargs: "b" * 40 if command != "rev-list" else "")

    monkeypatch.setattr(git, "ownership_git", ownership_git)
    monkeypatch.setattr(ownership, "delivered_paths", lambda *args, **kwargs: world.files[current_pr])

    def accept(*numbers):
        history = [{"event": "accepted", "pr": f"org/repo#{n}", "successor": "merge-probe"} for n in numbers]
        state.write_text(json.dumps({"schema": 1, "last_tick": None, "episodes": {}, "handoffs": {},
                                     "history": history, "outbox": []}))

    world.accept = accept
    return world


MERGED = {"state": "MERGED", "baseRefName": "main", "mergedAt": "2026-10-29T09:00:00Z", "headRefOid": "d" * 40,
          "mergeCommit": {"oid": "c" * 40}, "isCrossRepository": False}


@pytest.fixture
def review_test_environment():
    """A primary-only dependency distinguishes the test interpreter from the launcher."""

    def install(primary, worktree):
        root = primary / ".venv"
        venv.EnvBuilder(symlinks=True).create(root)
        site = next(root.glob("lib/python*/site-packages"))
        (site / "review_dependency.py").write_text("value = 3045\n")
        # Use the suite's real pytest and plugins without network access or package installs.
        (site / "pytest.pth").write_text(sysconfig.get_path("purelib") + "\n")
        (worktree / "test_review_environment.py").write_text("""
import os
import tempfile
from pathlib import Path

import pytest
import review_dependency


def test_review_environment():
    assert pytest.__version__ and review_dependency.value == 3045
    assert os.statvfs(".venv").f_flag & os.ST_RDONLY
    assert os.statvfs(review_dependency.__file__).f_flag & os.ST_RDONLY
    with tempfile.NamedTemporaryFile(dir=os.environ["TMPDIR"]) as scratch:
        assert Path(scratch.name).parent == Path(os.environ["TMPDIR"])
        scratch.write(b"ok")
""")
        return ".venv/bin/python -m pytest -q -p no:cacheprovider test_review_environment.py"

    return install

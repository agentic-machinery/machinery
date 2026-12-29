import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery import host_context, release_switch_check
from lu_machinery.agent_runtime.agy_hook_config import native_hook_command
from lu_machinery.dispatcher import agy_sandbox, runtime_context
from lu_machinery.dispatcher import worker as dispatcher_worker
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.fleet_comms import peer_relay
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import git


def assert_refused(result, code):
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert result.stderr == ""
    receipt = json.loads(result.stdout)
    assert (receipt["schema"], receipt["ok"], receipt["code"]) == ("machinery.host.v1", False, code)
    assert receipt["message"]


def test_valid_context_passes_check(host_layout, tmp_path, monkeypatch):
    """The isolated CLI succeeds in a clean layout and supports state-only mounts."""
    result = host_layout.check()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout) == {"schema": "machinery.host.v1", "ok": True}
    assert result.stderr == ""
    state = Path(host_layout.data["state_root"])
    asserted = host_layout.check(env={
        **host_layout.env,
        "LU_STATE_ROOT": str(state),
        "LU_TASKS_DIR": str(state / "batch_state" / "tasks"),
        "FLEET_COMMS_ROOT": str(state / "batch_state" / "fleet-comms" / "v1"),
        "LU_REPOS_ROOT": str(Path(host_layout.data["repos"]["machinery"]).parent),
    })
    assert asserted.returncode == 0, (asserted.stdout, asserted.stderr)
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(host_layout.file))
    assert host_context.load_host_id() is None

    host_layout.data.update(host="private label", host_id="host-alpha")
    host_layout.data["repos"]["public"] = str(tmp_path / "unmounted-checkout")
    host_layout.data["products"]["public"]["python"] = str(tmp_path / "unmounted-python")
    host_layout.data["private_tools"]["example"]["path"] = str(tmp_path / "unmounted-tool")
    host_layout.write()
    result = host_layout.check("--role", "state")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout) == {"schema": "machinery.host.v1", "ok": True}
    assert host_context.load_host_id() == "host-alpha"

    projected = host_context.project_sandbox_state(tmp_path, env=host_layout.env)
    assert projected is not None
    assert projected.state_root == state
    assert json.loads(projected.path.read_text()) == {
        "schema": "machinery.sandbox-state.v1", "state_root": str(state), "host_id": "host-alpha",
    }
    env = {host_context.CONTEXT_ENV: str(projected.path)}
    result = host_layout.check("--role", "state", env=env)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert_refused(host_layout.check(env=env), "invalid_role")
    assert_refused(host_layout.check("--role", "state", env={**env, "LU_STATE_ROOT": str(tmp_path)}),
                   "legacy_conflict")
    monkeypatch.setattr(os, "environ", env)
    assert host_context.load_host_id() == "host-alpha"
    with pytest.raises(host_context.HostContextError, match="requires a full host binding"):
        host_context.hook_interpreter()
    nested = host_context.project_sandbox_state(tmp_path, env=env)
    assert nested is not None
    assert json.loads(nested.path.read_text()) == json.loads(projected.path.read_text())


def test_placed_worker_view_cannot_redirect_host_state_or_another_launch(host_layout, tmp_path, monkeypatch):
    from lu_machinery.common.task_store_paths import tasks_dir

    state = Path(host_layout.data["state_root"])
    run = state / "hands" / "runs" / ("a" * 24)
    view = run / "launches" / "1" / "out" / ".task"
    view.mkdir(parents=True)
    (view / "placed.inputs").mkdir()
    (view / "other.inputs").mkdir()
    env = dict(host_layout.env, LU_TASKS_DIR=str(view), LU_PLACED_LAUNCH=f"placed:{run.name}:1",
               LEARN_UKRAINIAN_DISPATCH_TASK_ID="placed", LU_PLACED_WORKTREE=str(run / "checkout"))
    projection = host_context.project_sandbox_state(tmp_path, env=host_layout.env)
    for source in (host_layout.file, projection.path):
        monkeypatch.setattr(os, "environ", {**env, host_context.CONTEXT_ENV: str(source)})
        assert host_context.load_host_context(role="state").state_root == state
        assert tasks_dir() == state / "batch_state" / "tasks"
        assert runtime_context.task_reads("placed") == [view / "placed.inputs"]
        assert not runtime_context.task_reads("other")
        for change in ({"LU_PLACED_LAUNCH": ""}, {"LU_PLACED_LAUNCH": f"placed:{run.name}:2"},
                       {"LEARN_UKRAINIAN_DISPATCH_TASK_ID": "other"}, {"LU_PLACED_WORKTREE": str(tmp_path)},
                       {"LU_TASKS_DIR": str(tmp_path)}, {"LU_STATE_ROOT": str(tmp_path)}):
            with pytest.raises(host_context.HostContextError, match="disagrees") as error:
                host_context.load_host_context(role="state", env={**os.environ, **change})
            assert error.value.code == "legacy_conflict"
    view.rename(view.with_name("elsewhere"))
    view.symlink_to("elsewhere")
    with pytest.raises(host_context.HostContextError, match="LU_TASKS_DIR disagrees"):
        host_context.load_host_context(role="state")


def test_invalid_host_id_is_refused(host_layout, monkeypatch):
    """An invalid identity could leak a hostname or be reported as a different launch's host."""
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(host_layout.file))
    for value in (None, "unknown", "local", "Host-alpha", "worker.example.test", "a" * 64):
        host_layout.data["host_id"] = value
        host_layout.write()
        for load in (host_context.load_host_id, lambda: host_context.load_host_context(env=host_layout.env)):
            with pytest.raises(host_context.HostContextError, match="host_id must be an opaque server ID") as error:
                load()
            assert error.value.code == "invalid_schema"


def test_missing_context_fails_closed_before_state_io(host_layout, monkeypatch):
    """An absent binding cannot trigger a fallback lookup or a Git probe."""
    def unexpected(*args, **kwargs):
        pytest.fail("resource validation ran without a host binding")

    host_layout.file.unlink()
    monkeypatch.setattr(host_context, "_check_state", unexpected)
    monkeypatch.setattr(host_context.subprocess, "run", unexpected)
    with pytest.raises(host_context.HostContextError) as error:
        host_context.load_host_context(env=host_layout.env)
    assert error.value.code == "missing_context"
    assert not (Path(host_layout.data["state_root"]) / "batch_state").exists()


def test_product_root_accepts_only_registered_dispatch_worktree(host_layout):
    """Catch the defect class where worktrees are rejected or arbitrary paths are accepted."""
    primary = Path(host_layout.data["repos"]["public"])
    git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "Fixture")
    linked = primary / ".worktrees" / "dispatch" / "fixture" / "linked"
    git(primary, "worktree", "add", "--detach", str(linked))
    unregistered = linked.with_name("unregistered")
    unregistered.mkdir()
    (unregistered / ".git").write_bytes((linked / ".git").read_bytes())

    env = {**host_layout.env, "LU_PRODUCT_ROOT": str(linked), "LEARN_UK_REPO_ROOT": str(primary)}
    result = host_layout.check("--role", "state", env=env)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout) == {"schema": "machinery.host.v1", "ok": True}
    result = host_layout.check("--role", "state", env={**env, "LU_PRODUCT_ROOT": str(unregistered)})
    assert_refused(result, "legacy_conflict")
    assert json.loads(result.stdout)["message"] == "LU_PRODUCT_ROOT disagrees with host context"


def test_state_root_inside_git_tree_refused(host_layout):
    checkout = Path(host_layout.data["repos"]["machinery"])
    state = checkout / "state"
    state.mkdir(mode=0o700)
    host_layout.data["state_root"] = str(state)
    host_layout.write()
    assert_refused(host_layout.check("--role", "state"), "state_root_in_git")


def test_repo_not_primary_checkout_refused(host_layout, tmp_path):
    checkout = Path(host_layout.data["repos"]["public"])
    git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "Fixture")
    linked = tmp_path / "linked"
    git(checkout, "worktree", "add", "--detach", str(linked))
    host_layout.data["repos"]["public"] = str(linked)
    host_layout.write()
    assert_refused(host_layout.check(), "repo_not_primary")


def test_comparison_bases_written_by_t3_code_do_not_refuse_the_checkout(host_layout):
    """T3 Code records where a branch started in the shared config; one such record refused every hook."""
    checkout = Path(host_layout.data["repos"]["public"])
    for branch in ("t3code/fix-1.2", "plain"):
        git(checkout, "config", f"branch.{branch}.t3-merge-base", "main")
        git(checkout, "config", f"branch.{branch}.t3-merge-base-ref", "refs/remotes/origin/main")
        git(checkout, "config", f"branch.{branch}.gh-merge-base", "main")
    result = host_layout.check()
    assert result.returncode == 0, (result.stdout, result.stderr)


@pytest.mark.parametrize(("key", "value"), [
    ("branch.x.t3-other", "main"),
    ("branch.x.gh-other", "main"),
    ("branch.x.t3-merge-base-other", "main"),
    ("branch.x.description", "!touch /tmp/ran"),
    ("core.hooksPath", "/tmp/hooks"),
    ("core.sshCommand", "/tmp/ssh"),
    ("remote.origin.pushurl", "https://example.invalid/other.git"),
    ("url.https://example.invalid/.insteadOf", "https://github.com/"),
    ("credential.helper", "/tmp/helper"),
    ("remote.fork.url", "https://github.com/fork/machinery.git"),
])
def test_neighbours_of_the_comparison_bases_are_still_refused(tmp_path, key, value):
    """Allowing the three comparison bases must not let in a program, an address or an unknown name."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    origin = "https://github.com/agentic-machinery/machinery.git"
    git(checkout, "init", "--template=")
    git(checkout, "remote", "add", "origin", origin)
    host_context._check_repo(checkout, (origin,))
    git(checkout, "config", key, value)
    with pytest.raises(host_context.HostContextError, match="unsupported Git config") as refused:
        host_context._check_repo(checkout, (origin,))
    assert refused.value.code == "repo_origin_mismatch"


def test_interpreter_version_mismatch_refused(host_layout):
    host_layout.data["runtime"]["lu_machinery"] = "99.2.0"
    host_layout.write()
    assert_refused(host_layout.check(), "interpreter_version_mismatch")


@pytest.mark.parametrize("damage", [None, "version", "metadata", "package"])
def test_an_isolated_entry_checks_its_own_interpreter_like_the_probe(host_layout, tmp_path, damage):
    """Defect class: an entry on the bound interpreter that trusts itself where the separate probe refuses."""
    site = next((host_layout.python.parents[1] / "lib").glob("python3*")) / "site-packages"
    metadata = next(site.glob("lu_machinery-*.dist-info"))
    if damage == "version":
        (metadata / "METADATA").write_text("Name: lu-machinery\nVersion: 99.2.0\n")
    elif damage == "metadata":
        metadata.rename(tmp_path / "metadata")
    elif damage == "package":
        (tmp_path / "other").mkdir()
        (site / "lu_machinery").rename(tmp_path / "other/lu_machinery")
        (site / "0-other.pth").write_text(f"{tmp_path / 'other'}\n")
    version = host_layout.data["runtime"]["lu_machinery"]
    script = ("import subprocess, sys\nfrom pathlib import Path\nfrom lu_machinery import host_context\n"
              "if sys.flags.isolated:\n    subprocess.run = lambda *a, **k: sys.exit('started a probe')\n"
              "try:\n    host_context._check_python(Path(sys.executable), sys.argv[1])\n"
              "except host_context.HostContextError as exc:\n    print(exc.code)\n")
    codes = []
    for flags in (["-I"], []):
        done = subprocess.run([host_layout.python, *flags, "-c", script, version], capture_output=True, text=True,
                              check=False, cwd="/", env={}, timeout=60)
        assert done.returncode == 0, done.stderr
        codes.append(done.stdout.strip())
    assert codes[0] == codes[1] and bool(codes[0]) == bool(damage), codes


def test_a_process_that_only_names_the_bound_interpreter_starts_the_probe(host_layout):
    """Defect class: an isolated process on another interpreter vouching for the bound one."""
    script = ("import subprocess, sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
              "from lu_machinery import host_context\n"
              "subprocess.run = lambda *a, **k: sys.exit('started a probe')\n"
              "sys.executable = sys.argv[2]\nhost_context._check_python(Path(sys.executable), 'any')\n")
    done = subprocess.run([sys.executable, "-I", "-c", script, str(Path(host_context.__file__).parents[1]), host_layout.python],
                          capture_output=True, text=True, check=False, cwd="/", env={}, timeout=60)
    assert (done.returncode, done.stderr.strip()) == (1, "started a probe")


def _check_delegators(consumer, worker, python, release, *, legacy):
    """Cover shared installation, old shell exports and pre-commit's nested post-checkout."""
    hooks = consumer / ".githooks"
    shutil.copytree(Path(__file__).resolve().parents[2] / ".githooks", hooks)
    # The scratch consumer runs the real shared library and pre-commit, with its own local policy.
    for name in ("pre-commit", "post-checkout", "commit-msg", "post-commit"):
        body = '#!/bin/bash\nset -eu\nsource "$(dirname "$0")/_lib.sh"\n'
        if name == "pre-commit":
            body += 'run_pre_commit pre-commit "$@"\n'
        if name == "post-checkout":
            body += 'printf "%s\\n" "$LU_PYTHON" > "$HOME/nested"\n'
        (hooks / name).write_text(body)
    (consumer / ".pre-commit-config.yaml").write_text(
        "repos:\n- repo: local\n  hooks:\n  - id: local-check\n    name: local-check\n"
        "    entry: git diff --cached --check\n    language: system\n    pass_filenames: false\n"
        "    stages: [pre-commit]\n"
    )
    tracked = consumer / "tracked"
    tracked.write_text("base\n")
    git(consumer, "add", ".pre-commit-config.yaml", "tracked")
    identity = ["-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]
    git(consumer, *identity, "commit", "-m", "base")
    tracked.write_text("staged\n")
    git(consumer, "add", "tracked")
    tracked.write_text("unstaged\n")

    def run(argv, env):
        return subprocess.run(argv, env=env, cwd=consumer, capture_output=True, text=True, timeout=60, check=False)

    installer = ["bash", str(Path(host_context.__file__).parent / "install_git_hooks.sh")]
    plain = {k: worker[k] for k in ("PATH", "HOME", "LU_HOST_CONTEXT", "LU_PYTHON", "LEARN_UKRAINIAN_PYTHON")}
    installed = run(installer, plain)
    assert installed.returncode == 0, installed.stderr
    wrapper = consumer / ".git/hooks/pre-commit"
    stable = wrapper.read_bytes()
    assert str(python).encode() in stable
    for args in (["--check"], []):
        result = run([*installer, *args], worker)
        assert result.returncode == 0, result.stderr
        assert wrapper.read_bytes() == stable
    assert run([*installer, "--check"], plain).returncode == 0

    child = {**worker, "LU_HOST_CONTEXT": worker["LU_CODEX_HOOK_CONTEXT"],
             "LU_PYTHON": str(release / "bin/python"), "LEARN_UKRAINIAN_PYTHON": str(release / "bin/python"),
             "LU_WORKER_HOOK_ORIGINAL_CONTEXT": worker["LU_HOST_CONTEXT"]}
    for args in ([], ["--check"]):
        refused = run([*installer, *args], child)
        assert refused.returncode == 2 and "original host binding" in refused.stderr
        assert wrapper.read_bytes() == stable
    if legacy:
        # The previous Codex shell prints LU_PYTHON but no binding. An entry must supply
        # the matching binding itself before handing control to the tracked _lib.sh.
        exports = run([child["LU_PYTHON"], "-I", "-B", "-m", "lu_machinery.host_context",
                       "shell", "--require-checkout"], child)
        assert exports.returncode == 0 and "export LU_HOST_CONTEXT=" not in exports.stdout
    result = run(["git", *identity, "commit", "-m", "partial"], worker)
    assert result.returncode == 0, (result.stderr, result.stdout)
    assert tracked.read_text() == "unstaged\n"
    assert git(consumer, "show", "HEAD:tracked").stdout == b"staged\n"
    marker = Path(worker["HOME"]) / "nested"
    assert marker.read_text().strip() == str(release / "bin/python")
    marker.unlink()
    nested = [str(consumer / ".git/hooks/post-checkout")]
    changed = Path(worker["HOME"]) / "changed.json"
    # Another state root holds no record of this admission.
    changed.write_text(json.dumps({**json.loads(Path(worker["LU_HOST_CONTEXT"]).read_bytes()),
                                   "state_root": worker["HOME"]}))
    for override, reason in [
        ({"LU_CODEX_HOOK_CONTEXT_SHA256": "0" * 64}, "untrusted_context"),
        ({"LU_WORKER_HOOK_ORIGINAL_CONTEXT": child["LU_HOST_CONTEXT"]}, "untrusted_context"),
        ({"LU_WORKER_HOOK_ORIGINAL_CONTEXT": str(changed)}, "interpreter_binding_mismatch"),
        ({"LU_PYTHON": "python"}, "legacy_conflict"),
    ]:
        refused = run(nested, {**child, **override})
        assert refused.returncode == 2 and f"[{reason}]" in refused.stderr, refused.stderr
        assert not marker.exists()


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize("pointer_first", [False, True], ids=["binding-first", "pointer-first"])
@pytest.mark.parametrize(("agent", "projected"), [("agy", True), ("agy", False), ("claude", False), ("codex", False)])
def test_worker_hooks_do_not_mix_releases_during_pointer_switch(
    host_layout, tmp_path, monkeypatch, agent, projected, pointer_first,
):
    """Catch both a transient split and a permanently frozen AGY binding after a pointer switch."""
    releases = tmp_path / "releases"
    releases.mkdir()
    suffix = "-py123456abcdef" if pointer_first else "-123456789"
    old = releases / ("99.1.0-aaaaaaaaaaaa" + suffix)
    host_layout.python.parent.parent.rename(old)
    new = releases / "99.2.0-bbbbbbbbbbbb"
    shutil.copytree(old, new, symlinks=True)
    (metadata,) = new.glob("lib/*/site-packages/lu_machinery-*.dist-info")
    metadata.joinpath("METADATA").write_text("Name: lu-machinery\nVersion: 99.2.0\n")
    metadata.rename(metadata.with_name("lu_machinery-99.2.0.dist-info"))
    trace = tmp_path / "interpreters"
    for release in (old, new):
        # Observe which interpreter actually reaches the native hook after re-entry.
        (site,) = release.glob("lib/*/site-packages")
        (site / "observe.pth").write_text(
            f"import sys; '--run-hook' in sys.orig_argv and print(sys.executable, file=open({str(trace)!r}, 'a'))\n"
        )
    pointer = tmp_path / ".venv"
    pointer.symlink_to(old)
    python = pointer / "bin/python"
    host_layout.data["runtime"]["python"] = str(python)
    host_layout.data["products"]["public"]["python"] = str(python)
    # The projected account mounts only the binding's own directory.
    config = tmp_path / "host-config"
    config.mkdir()
    host_layout.file = config / "host.json"
    host_layout.env["LU_HOST_CONTEXT"] = str(host_layout.file)
    host_layout.write()
    shims = tmp_path / "agent_runtime/shims"
    shims.mkdir(parents=True)
    (shims / "git").write_text("#!/bin/sh\nexit 1\n")
    (shims / "git").chmod(0o700)
    monkeypatch.setenv(peer_relay.RELAY_ENV, "fixture")
    consumer = Path(host_layout.data["repos"]["public"])
    mode = {"agy": "agy-secret-print", "claude": "claude-guard-secret-print", "codex": "codex-pre-tool-use"}[agent]

    def admit(name):
        scratch = tmp_path / name
        scratch.mkdir(mode=0o700)
        prompt = scratch / "prompt"
        prompt.write_text("Test the worker hook.")
        model = {"agy": "gemini-4-neon-high", "claude": "claude-opus-5-5", "codex": current_sol()}[agent]
        spec = TaskSpec(name, agent, model, "high", "workspace-write", consumer, prompt, scratch / "final",
                        agy_account="b" if projected else None)
        env = {
            **host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "TMPDIR": str(scratch),
            "LU_TASK_SCRATCH": str(scratch), "LU_PYTHON": str(python), "LEARN_UKRAINIAN_PYTHON": str(python),
            "LEARN_UKRAINIAN_DISPATCH_TASK_ID": name, "LEARN_UKRAINIAN_DISPATCH_AGENT": agent,
        }
        invocation = runtime_context.build(spec, env)
        if pointer_first:
            # Exercise the placed write hand-off with the peer's own admitted release.
            invocation.env["PATH"] = str(shims) + os.pathsep + os.defpath
            invocation = dispatcher_worker._placed_write_invocation(invocation, consumer)
        worker = invocation.env
        assert worker["LU_PYTHON"] == str(python) and worker["LU_HOST_CONTEXT"] == str(host_layout.file)
        if projected:
            # Account launch mounts the admitted bytes read-only, while the venv link remains live.
            assert "--agy-account" in invocation.argv
            frozen = scratch / "frozen-host"
            mounts, descriptors = agy_sandbox._host_projections(worker)
            try:
                index = mounts.index(str(host_layout.file))
                assert mounts[index - 2] == "--ro-bind-data"
                frozen.write_bytes(os.pread(int(mounts[index - 1]), 65536, 0))
            finally:
                for descriptor in descriptors:
                    os.close(descriptor)
            worker["LU_HOST_CONTEXT"] = str(frozen)
        return worker

    def hook(worker, shell, event=mode):
        payload = {"tool_name": "Bash", "tool_input": {"command": shell}, "cwd": str(consumer),
                   "hook_event_name": "PreToolUse", "session_id": "roll"}
        if agent == "agy":
            payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": shell}}}
        return subprocess.run(
            ["/bin/sh", "-c", native_hook_command(event, python=python)], input=json.dumps(payload),
            env=worker, cwd=consumer, capture_output=True, text=True, timeout=30, check=False,
        )

    def allowed(worker, release):
        shell = "printf hook-ready"
        result = hook(worker, shell)
        assert result.returncode == 0 and not result.stderr, result.stderr
        if agent == "agy":
            assert json.loads(result.stdout) == {"decision": "allow"}
        else:
            assert not result.stdout
        assert trace.read_text().splitlines()[-1] == str(release / "bin/python")
        assert subprocess.check_output(["/bin/sh", "-c", shell], cwd=consumer, env=worker, timeout=30) == b"hook-ready"

    def switch_pointer():
        replacement = tmp_path / "replacement"
        replacement.symlink_to(new)
        replacement.replace(pointer)

    def switch_binding():
        host_layout.data["runtime"].update(lu_machinery="99.2.0", wheel_sha256="b" * 64)
        host_layout.write()

    before = admit("before")
    first, second = (switch_pointer, switch_binding) if pointer_first else (switch_binding, switch_pointer)
    first()
    allowed(before, old)
    with pytest.raises(host_context.HostContextError) as error:
        admit("during")
    assert error.value.code == "interpreter_version_mismatch"
    second()
    after = admit("after")
    for worker, release in ((before, old), (after, new)):
        allowed(worker, release)
        with monkeypatch.context() as patch:
            patch.setattr(os, "environ", worker)
            patch.setattr(sys, "executable", str(python))
            child = host_context.worker_hook_environment()
            patch.setattr(os, "environ", child)
            patch.setattr(sys, "executable", child["LU_PYTHON"])
            assert native_hook_command(mode) == native_hook_command(mode, python=python)
        # Git's bootstrap has no preceding native re-entry and must keep the same checks.
        git_hook = subprocess.run(
            [python, "-I", "-B", "-m", "lu_machinery.host_context", "shell", "--require-checkout"],
            cwd=consumer, env=worker, capture_output=True, text=True, timeout=30, check=False,
        )
        assert git_hook.returncode == 0, git_hook.stderr
        for key in ("LU_PYTHON", "LEARN_UKRAINIAN_PYTHON"):
            assert f"export {key}={release}/bin/python\n" in git_hook.stdout
        assert f'export LU_HOST_CONTEXT={worker["LU_CODEX_HOOK_CONTEXT"]}\n' in git_hook.stdout
        if agent == "codex":
            denied = hook(worker, "python3 -c 1")
            assert denied.returncode == 2 and f"{release}/bin/python -c 1" in denied.stderr, denied.stderr
        if agent == "agy":
            for event in ("agy-hook", "agy-pending-orders"):
                result = hook(worker, "", event)
                assert result.returncode == 0 and not result.stderr, result.stderr
                assert "HOOK-BOOTSTRAP-FAILED" not in result.stdout and "decision" not in json.loads(result.stdout)
                assert trace.read_text().splitlines()[-1] == str(release / "bin/python")

    if not pointer_first and not projected:
        _check_delegators(consumer, before, python, old, legacy=agent == "codex")

    def refused(worker, code):
        result = hook(worker, "printf safe")
        assert f"[{code}]" in result.stderr, result.stderr
        if agent == "agy":
            assert result.returncode == 0 and json.loads(result.stdout)["decision"] == "deny"
        else:
            assert result.returncode == 2 and not result.stdout

    # Host settings may change while the worker runs, also ones its environment names (#3370).
    source = Path(before["LU_HOST_CONTEXT"])
    original = source.read_bytes()
    settings = json.loads(original)
    tools = {"example": {"path": "/renamed-by-an-install", "sha256": "d" * 64}}
    running = {**before, "MONITOR_API_URL": settings["monitor_url"]}
    source.write_text(json.dumps({**settings, "private_tools": tools, "monitor_url": "http://127.0.0.1:9"}))
    allowed(running, old)
    # Without its admission record only the live binding can vouch for a worker, except for the tools.
    record = host_context._admission_record(Path(settings["state_root"]), before["LU_CODEX_HOOK_CONTEXT_SHA256"])
    recorded = record.read_bytes()
    record.unlink()
    refused(before, "interpreter_binding_mismatch")
    source.write_text(json.dumps({**settings, "private_tools": tools}))
    allowed(before, old)
    source.write_text(json.dumps({**settings, "monitor_url": "http://127.0.0.1:9"}))
    record.write_bytes(recorded + b" ")
    refused(before, "interpreter_binding_mismatch")
    record.write_bytes(recorded)
    allowed(before, old)
    source.write_bytes(original)
    refused({**before, "LU_PYTHON": "python"}, "legacy_conflict")
    refused({**before, "LU_TASK_SCRATCH": str(tmp_path)}, "untrusted_context")
    refused({**before, "LEARN_UKRAINIAN_DISPATCH_TASK_ID": ""}, "untrusted_context")
    refused({**before, "LU_HOST_CONTEXT": before["LU_CODEX_HOOK_CONTEXT"]}, "untrusted_context")
    # A replacement after initial verification must also be refused by later readers.
    with monkeypatch.context() as patch:
        patch.setattr(os, "environ", before)
        patch.setattr(sys, "executable", str(python))
        child = host_context.worker_hook_environment()
    projection = Path(child["LU_HOST_CONTEXT"])
    admitted = projection.read_bytes()
    projection.write_text(json.dumps({**json.loads(admitted), "monitor_url": "http://127.0.0.1:9"}))
    refused(before, "untrusted_context")
    digest = hashlib.sha256(projection.read_bytes()).hexdigest()
    refused({**before, "LU_CODEX_HOOK_CONTEXT_SHA256": digest}, "interpreter_binding_mismatch")
    shell = subprocess.run(
        [child["LU_PYTHON"], "-I", "-B", "-m", "lu_machinery.host_context", "shell"],
        cwd=consumer, env=child, capture_output=True, text=True, timeout=30, check=False,
    )
    assert shell.returncode == 2 and "[untrusted_context]" in shell.stderr and not shell.stdout
    with pytest.raises(host_context.HostContextError, match="changed since admission"):
        host_context.load_config_dir(env=child)
    # A rewritten digest is not authority to execute a checkout or unpublished interpreter.
    for fake in (consumer / ".venv", releases / ".staging-next"):
        planted = fake / "bin/python"
        planted.parent.mkdir(parents=True)
        planted.write_text("#!/bin/sh\ntouch unexpected-run\n")
        planted.chmod(0o700)
        forged = json.loads(admitted)
        forged["runtime"]["python"] = str(planted)
        projection.write_text(json.dumps(forged))
        digest = hashlib.sha256(projection.read_bytes()).hexdigest()
        refused({**before, "LU_CODEX_HOOK_CONTEXT_SHA256": digest}, "untrusted_context")
        assert not (consumer / "unexpected-run").exists()
    projection.write_bytes(admitted)
    (old / "bin/python").unlink()
    refused(before, "hook_exec_failed")
    old.rename(tmp_path / "removed")
    refused(before, "invalid_interpreter")


def test_registration_cannot_be_redirected_by_a_rehashed_projection(host_layout, tmp_path, monkeypatch):
    """Only the deployed entry can authorize the path used to compare hook commands."""
    pointer = tmp_path / "current"
    pointer.symlink_to(host_layout.python.parent.parent)
    entry = pointer / "bin/python"
    host_layout.data["runtime"]["python"] = str(entry)
    host_layout.write()
    worker = {**host_layout.env, "LEARN_UKRAINIAN_DISPATCH_AGENT": "agy",
              "LEARN_UKRAINIAN_DISPATCH_TASK_ID": "registration", "LU_TASK_SCRATCH": str(tmp_path)}
    host_context.project_worker_hook_context(worker)
    monkeypatch.setattr(os, "environ", worker)
    monkeypatch.setattr(sys, "executable", str(entry))
    child = host_context.worker_hook_environment()
    projection = Path(child["LU_HOST_CONTEXT"])
    data = json.loads(projection.read_bytes())
    alias = tmp_path / "other"
    alias.symlink_to(pointer)
    data["runtime"]["registration_python"] = str(alias / "bin/python")
    projection.write_text(json.dumps(data))
    digest = hashlib.sha256(projection.read_bytes()).hexdigest()
    monkeypatch.setattr(os, "environ", {**worker, "LU_CODEX_HOOK_CONTEXT_SHA256": digest})
    with pytest.raises(host_context.HostContextError, match="host binding changed since admission"):
        host_context.worker_hook_environment()
    monkeypatch.setattr(os, "environ", child)
    with pytest.raises(host_context.HostContextError, match="hook binding changed since admission"):
        host_context.hook_interpreter()
    child["LU_CODEX_HOOK_CONTEXT_SHA256"] = digest
    with pytest.raises(host_context.HostContextError, match="host binding changed since admission"):
        host_context.hook_interpreter()
    monkeypatch.setattr(os, "environ", {"LU_HOST_CONTEXT": str(projection)})
    with pytest.raises(host_context.HostContextError, match="only a worker hook projection"):
        host_context.hook_interpreter()

    # A previous release may still execute through the new bootstrap. Its
    # projection cannot serve as authority for rendering new registrations.
    del data["runtime"]["registration_python"]
    projection.write_text(json.dumps(data))
    worker["LU_CODEX_HOOK_CONTEXT_SHA256"] = hashlib.sha256(projection.read_bytes()).hexdigest()
    monkeypatch.setattr(os, "environ", worker)
    legacy = host_context.worker_hook_environment()
    assert legacy["LU_PYTHON"] == str(host_layout.python)
    monkeypatch.setattr(os, "environ", legacy)
    with pytest.raises(host_context.HostContextError, match="registration entry is missing"):
        host_context.hook_interpreter()


def test_legacy_env_disagreeing_with_file_refused(host_layout, tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("resource validation ran with a conflicting binding")

    monkeypatch.setattr(host_context, "_check_state", unexpected)
    monkeypatch.setattr(host_context.subprocess, "run", unexpected)
    with pytest.raises(host_context.HostContextError) as error:
        host_context.load_host_context(env={
            **host_layout.env,
            "LU_STATE_ROOT": host_layout.data["state_root"],
            "LEARN_UKRAINIAN_STATE_ROOT": str(tmp_path / "different"),
        })
    assert error.value.code == "legacy_conflict"
    assert "LEARN_UKRAINIAN_STATE_ROOT" in str(error.value)


def test_private_tool_digest_mismatch_refused(host_layout):
    tool = Path(host_layout.data["private_tools"]["example"]["path"])
    tool.write_bytes(b"replacement\n")
    assert_refused(host_layout.check(), "private_tool_digest_mismatch")


def test_optional_config_dir_validation_and_sandbox_projection(host_layout, tmp_path):
    """Defect class: host_context drops config_dir, allows git-resident config_dir, or ignores LU_CONFIG_DIR mismatch."""
    cfg_dir = tmp_path / "host_cfg"
    cfg_dir.mkdir(mode=0o755)
    host_layout.data["config_dir"] = str(cfg_dir)
    host_layout.write()

    ctx = host_context.load_host_context(role="state", env=host_layout.env)
    assert isinstance(ctx, host_context.HostContext)
    assert ctx.config_dir == cfg_dir

    # Sandbox projection preserves config_dir.
    projected = host_context.project_sandbox_state(tmp_path, env=host_layout.env)
    assert projected is not None
    assert projected.config_dir == cfg_dir
    proj_env = {host_context.CONTEXT_ENV: str(projected.path)}
    reloaded = host_context.load_host_context(role="state", env=proj_env)
    assert isinstance(reloaded, host_context.SandboxStateContext)
    assert reloaded.config_dir == cfg_dir

    # Mismatched LU_CONFIG_DIR is refused.
    other = tmp_path / "other_cfg"
    other.mkdir(mode=0o755)
    with pytest.raises(host_context.HostContextError) as conflict:
        host_context.load_host_context(role="state", env={**host_layout.env, "LU_CONFIG_DIR": str(other)})
    assert conflict.value.code == "legacy_conflict"

    # config_dir inside a Git checkout is refused.
    in_git = Path(host_layout.data["repos"]["machinery"]) / "bad-cfg"
    in_git.mkdir(mode=0o755)
    host_layout.data["config_dir"] = str(in_git)
    host_layout.write()
    assert_refused(host_layout.check("--role", "state"), "config_dir_in_git")


def test_pause_file_validation_survives_obsolete_host_fields(host_layout, tmp_path):
    original = host_context.load_host_context
    env = host_layout.env.copy()
    original_cto = original(env=env).cto
    host_layout.data["cto"]["handoff_protocol"] = "unused"
    host_layout.write()
    assert original(env=env).cto == original_cto
    assert original(env=env).cto.lane_pause_file is None
    for value in (True, 1, None, {}, "", "relative", "/a/../b", "/a//b", "/a\nb"):
        host_layout.data["cto"]["lane_pause_file"] = value
        host_layout.write()
        with pytest.raises(host_context.HostContextError) as err:
            original(env=env)
        assert err.value.code == "invalid_schema"
    missing = tmp_path / "unpaused"
    host_layout.data["cto"]["lane_pause_file"] = str(missing)
    host_layout.write()
    assert not missing.exists()
    assert original(env=env).cto.lane_pause_file == missing


def test_additive_host_fields_do_not_break_old_readers_or_enable_capabilities(host_layout):
    """New v1 settings must leave every previously validated binding unchanged."""
    load = host_context.load_host_context
    before = load(env=host_layout.env)
    data = host_layout.data
    for row in (data, data["runtime"], data["products"]["public"], data["private_tools"]["example"], data["cto"]):
        row["future_option"] = {"enabled": True}
    host_layout.write()
    assert load(env=host_layout.env) == before
    assert load(role="state", env=host_layout.env) == before
    with pytest.raises(host_context.HostContextError, match="disagrees"):
        load(role="state", env={**host_layout.env, "LU_STATE_ROOT": str(host_layout.file.parent)})


@pytest.mark.parametrize("defect", ["version", "required", "malformed", "duplicate", "projection"])
def test_forward_compatibility_does_not_authorize_invalid_bindings(host_layout, defect):
    """Only additive fields on full v1 objects are safe to ignore."""
    data = host_layout.data
    data["future_setting"] = True
    if defect == "version":
        data["schema"] = "machinery.host.v2"
    elif defect == "required":
        del data["cto"]["starter"]
    elif defect == "malformed":
        data["runtime"]["wheel_sha256"] = "bad"
    elif defect == "projection":
        data.clear()
        data.update(schema="machinery.sandbox-state.v1", state_root=str(host_layout.file.parent), extra=True)
    host_layout.write()
    if defect == "duplicate":
        host_layout.file.write_text('{"future_setting":false,' + host_layout.file.read_text()[1:])
    with pytest.raises(host_context.HostContextError) as error:
        host_context.load_host_context(role="state", env=host_layout.env)
    assert error.value.code == "invalid_schema"


@pytest.mark.timeout(300)
def test_a_release_switch_stops_no_running_worker(tmp_path):
    """Defect class (#3370): an install takes the tools of a running machinery, product or KubeDojo worker.

    The path with a space and the umask are the ones of a host on which the check itself once failed.
    """
    root = tmp_path / "with space"
    root.mkdir()
    umask = os.umask(0o002)
    try:
        passed = release_switch_check.check(root)
    finally:
        os.umask(umask)
    for order in ("pointer first", "binding first"):
        for when in ("during the switch", "after the switch"):
            for record in ("", "without a record "):
                assert {line for line in passed if line.endswith(f" {record}{when}, {order}")} >= {
                    f"{key}: {tool} {record}{when}, {order}" for key, tools in release_switch_check.WORKERS.items() for tool in tools
                }


@pytest.mark.parametrize(("defect", "message"), [
    ("no record", "worker lost its"),
    ("other release", "left the admitted release before the switch"),
    ("no hook ran", "left the admitted release before the switch"),
    ("forged accepted", "did not refuse a changed projection"),
    ("refused for another reason", "did not refuse a changed projection"),
])
def test_the_release_switch_check_fails_on_a_release_with_the_defect(monkeypatch, capsys, defect, message):
    """Defect class: a check that certifies a wheel which stops workers or accepts a changed projection."""
    answers = {
        "other release": (0, "", "/other/bin/python"), "no hook ran": (0, "", ""), "forged accepted": (0, "", ""),
        # A stale environment alias is refused too, after the changed projection was accepted.
        "refused for another reason": (2, "HOOK-BOOTSTRAP-FAILED: [legacy_conflict] MONITOR_API_URL", ""),
    }
    if defect == "no record":
        monkeypatch.setattr(host_context, "_record_admission", lambda *_: None)
    else:
        code, stderr, ran = answers[defect]
        done = subprocess.CompletedProcess([], code, "", stderr)
        monkeypatch.setattr(release_switch_check._Host, "use", lambda *_: (done, ran))
    if message.startswith("did not refuse"):
        monkeypatch.setattr(release_switch_check, "_expect_kept", lambda *_: [])
    assert release_switch_check.main([]) == 1
    captured = capsys.readouterr()
    assert "RELEASE_SWITCH_OK" not in captured.out
    assert message in captured.err


def test_a_failed_admission_record_leaves_nothing_behind(tmp_path, monkeypatch):
    """Defect class: a full disk leaves half-written admission records in the state root."""
    def full(*_):
        raise OSError(errno.ENOSPC, "no space left")

    monkeypatch.setattr(Path, "write_bytes", full)
    with pytest.raises(host_context.HostContextError) as error:
        host_context._record_admission(tmp_path, "a" * 64, b"{}")
    assert error.value.code == "admission_unrecorded"
    assert not list((tmp_path / "batch_state/worker-hook-bindings").iterdir())

"""Fail-closed AGY sandbox host-config projection survives host atomic replacement (#2518).

Defect classes these tests fail on:
- A host binding (``host_context.DEFAULT_PATH``) bound directly onto a host directory dentry instead of a
  private read-only tmpfs, so a host-side atomic replace (``os.replace`` / ``rename``) detaches the mount via
  Linux VFS ``detach_mounts()`` and exposes the replacement host file (overflow uid / ``untrusted_context``).
- Any host sibling bind (``--dev-bind``, ``--dev-bind-try``, ``--bind``, ``--ro-bind``, ``--symlink``) emitted
  at or below the effective config directory (implicit default OR explicit ``LU_CONFIG_DIR``), the host-binding
  directory, or the Fleet selector directory, exposing unvalidated/staged host files or leaving separate
  sibling mounts writable across ``--remount-ro``.
- Explicit ``LU_CONFIG_DIR`` bypassing launcher validation and private read-only tmpfs projection (or leaking
  host siblings when combined with a co-located or hidden-subdir Fleet selector).
- Supported layouts (separate, shared selector/binding, selector co-located in ``config_dir``, selector in a
  hidden or ordinary subdirectory of explicit ``config_dir`` — direct or deeply nested — and explicit
  ``LU_HOST_CONTEXT`` beside the selector, under an overlay, or separate) rejected as collisions/overlaps or
  mis-ordered around ``--remount-ro``.
- Unsafe overlaps (system roots, ``binding == selector``, ``config_dir`` containing ``DEFAULT_PATH``,
  explicit ``LU_CONFIG_DIR`` conflicting with ``host.v1.json``, explicit ``LU_HOST_CONTEXT`` traversing a
  symlink ancestor into an overlay, ``state_root`` / ``account_home`` / AGY state / runtime overlap,
  unrelated non-hidden subdir under ``config_dir``, ordinary selector subdir under implicit default
  ``config_dir``, file-vs-descendant-directory collision) projected partially instead of refused fail-closed,
  or memfds leaked when projection fails mid-way.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lu_machinery import config_layer, host_context
from lu_machinery.common import git_credentials
from lu_machinery.dispatcher import agy_sandbox, placement
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.review.isolation import _resolve_fixed_system_executable
from tests.dispatcher.test_providers_b import _bind_agy_test_host
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.host_context.conftest import build_host_layout
from tests.storage_callers.test_agy_store_layout import _launch, _linked_worktree


@pytest.mark.parametrize(("server", "owned_paths"), [
    (placement.MAIN, []), (placement.MAIN, ["src/example.py"]), (None, ["src/example.py"]),
])
def test_account_writer_binds_review_broker_to_the_launched_process(tmp_path, monkeypatch, capfd, server, owned_paths):
    """A local placement decision must not block the bound author's broker, with or without owned paths."""
    from lu_machinery.dispatcher import ownership, store, write_boundary
    from lu_machinery.telemetry import emit

    task, nonce = "account-writer", "a" * 32
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    scratch = tmp_path / "long-private-directory-for-host-broker" / "account-writer-scratch"
    scratch.mkdir(parents=True)
    decision = placement.place(
        placement.PlacementSettings(enabled=True), task_class=placement.ClassReserve("agy:workspace-write", 1),
        snapshots=dict, quarantined=lambda _: False, now=0, server=server,
    )
    record = {"task_id": task, "run_nonce": nonce, "agent": "agy", "mode": "workspace-write", "status": "running",
              "agy_account": "b", "worktree_path": str(worktree), "trace_id": "b" * 32, "span_id": "c" * 16,
              "server": decision.server, "placement": decision.to_record(), "owned_paths": owned_paths}
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LU_TASK_SCRATCH", str(scratch))
    monkeypatch.setenv(ownership.TASK_ID_ENV, task)
    monkeypatch.setenv(emit.TRACEPARENT_ENV, emit.traceparent(record))
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.setenv(write_boundary.AGY_REVIEW_BROKER_ENV, "/inherited-untrusted.sock")
    store.record_path(task).write_text(json.dumps(record), encoding="utf-8")

    def account_argv(_label, command, _env, **_):
        return ["fake-bwrap", "--", *command], []

    popen = subprocess.Popen

    def bubblewrap(argv, *, env, pass_fds):
        path = Path(env[write_boundary.AGY_REVIEW_BROKER_ENV])
        assert path.parent.parent == scratch and path.is_socket()
        assert argv[:5] == ["fake-bwrap", "--ro-bind", str(path.parent), str(path.parent), "--"]
        return popen(argv[5:], env=env, pass_fds=pass_fds)

    def host_step(_self, module, argv, verb, *, stdin, entry):
        assert (module, argv, verb, entry) == (
            "fleet_comms.peer_relay", [task, nonce, "review-wait"], "review-wait", "local_review_main",
        )
        assert json.loads(stdin) == {"review_task": "my-review", "review_nonce": "d" * 32}
        return {"returncode": 0, "stdout": "host-broker-replied", "stderr": ""}

    monkeypatch.setattr(agy_sandbox, "_account_argv", account_argv)
    monkeypatch.setattr(subprocess, "Popen", bubblewrap)
    monkeypatch.setattr(write_boundary._Broker, "_module", host_step)
    script = (
        "import os; from lu_machinery.dispatcher import write_boundary as wb; "
        "payload = {'review_task': 'my-review', 'review_nonce': 'd' * 32}; "
        "path = os.environ[wb.AGY_REVIEW_BROKER_ENV]; "
        "assert wb.broker_call('github-read', {}, path=path)['returncode'] == 2; "
        "print(wb.broker_call('review-wait', payload, path=path)['stdout'])"
    )
    assert agy_sandbox.account_main([
        "--agy-account", "b", "--worktree", str(worktree), "--", sys.executable, "-c", script,
    ]) == 0
    assert capfd.readouterr().out == "host-broker-replied\n"
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("changes", [
    {"server": "peer", "placement": {"server": "peer"}},
    {"placement": {"server": "peer"}}, {"server": "peer"}, {"placement": {}}, {"placement": "main"},
    {"placement": None}, {"server": None},
    {"agy_account": "a"}, {"worktree_path": "different"}, {"settling_at": "now"},
])
def test_account_writer_refuses_nonlocal_or_unbound_owner(tmp_path, monkeypatch, changes):
    """A local broker must never start on a peer, inconsistent placement or mismatched author binding."""
    from lu_machinery.dispatcher import store

    task = "account-writer"
    record = {"task_id": task, "run_nonce": "a" * 32, "agent": "agy", "mode": "workspace-write", "status": "running",
              "agy_account": "b", "worktree_path": str(tmp_path), "server": placement.MAIN,
              "placement": placement.Decision(placement.MAIN, "--server").to_record()}
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    store.record_path(task).write_text(json.dumps(record | changes), encoding="utf-8")
    with pytest.raises(agy_sandbox.Refused, match="agy_review_owner_unbound"):
        agy_sandbox._account_with_review_broker(task, "b", tmp_path, [], [], {})


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_account_writer_cancellation_removes_socket_and_reaps_host_step(tmp_path, monkeypatch, signum):
    """Defect class: cancel signals leave the account writer's review socket or host step alive."""
    from lu_machinery.dispatcher import ownership, store
    from lu_machinery.telemetry import emit

    task = "account-writer"
    worktree, tasks, scratch = (tmp_path / name for name in ("worktree", "tasks", "scratch"))
    for path in (worktree, tasks, scratch):
        path.mkdir()
    record = {"task_id": task, "run_nonce": "a" * 32, "agent": "agy", "mode": "workspace-write", "status": "running",
              "agy_account": "b", "worktree_path": str(worktree), "trace_id": "b" * 32, "span_id": "c" * 16}
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LU_TASK_SCRATCH", str(scratch))
    monkeypatch.setenv(ownership.TASK_ID_ENV, task)
    monkeypatch.setenv(emit.TRACEPARENT_ENV, emit.traceparent(record))
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    store.record_path(task).write_text(json.dumps(record), encoding="utf-8")

    script = """
import json
import os
import sys
from pathlib import Path
from lu_machinery import host_context
from lu_machinery.dispatcher import agy_sandbox, write_boundary

os.environ.pop(host_context.CONTEXT_ENV, None)
host_context.DEFAULT_PATH = Path(sys.argv[1]).with_name('absent-host-binding')

def fake_account_argv(_label, command, _env, **_):
    bwrap = "import os, sys; argv = sys.argv[sys.argv.index('--') + 1:]; os.execv(argv[0], argv)"
    return [sys.executable, '-c', bwrap, '--', *command], []

def host_step(self, _module, _argv, verb, *, stdin, **_):
    host = (
        "import os, signal, sys; "
        "open(sys.argv[1], 'w').write(f'{os.getpid()} {sys.argv[2]}'); signal.pause()"
    )
    provider_pid = str(json.loads(stdin)['provider_pid'])
    return self._run([sys.executable, '-c', host, sys.argv[1], provider_pid], verb)

agy_sandbox._account_argv = fake_account_argv
write_boundary._Broker._module = host_step
provider = (
    "import os; from lu_machinery.dispatcher import write_boundary as boundary; "
    "boundary.broker_call('review-wait', {'provider_pid': os.getpid()}, "
    "path=os.environ[boundary.AGY_REVIEW_BROKER_ENV])"
)
raise SystemExit(agy_sandbox.account_main([
    '--agy-account', 'b', '--worktree', sys.argv[2], '--', sys.executable, '-c', provider,
]))
"""
    ready = tmp_path / "host-ready"
    os.mkfifo(ready)
    descriptor = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
    try:
        with subprocess.Popen([sys.executable, "-c", script, str(ready), str(worktree)],
                              start_new_session=True) as launcher:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(descriptor, selectors.EVENT_READ)
                    assert selector.select(timeout=10), "host step never started"
                host_pid, provider_pid = map(int, os.read(descriptor, 64).split())
                assert any(scratch.glob("agy-review-*/broker.sock"))
                launcher.send_signal(signum)
                returncode = launcher.wait(timeout=10)
                assert list(scratch.iterdir()) == []
                for pid in (host_pid, provider_pid):
                    with pytest.raises(ProcessLookupError):
                        os.kill(pid, 0)
                assert returncode == 128 + signum
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(launcher.pid, signal.SIGKILL)
    finally:
        os.close(descriptor)

_HOST_SIBLING_FLAGS = frozenset({"--dev-bind", "--dev-bind-try", "--bind", "--bind-try", "--ro-bind", "--ro-bind-try", "--symlink"})

_LAUNCH_SELECTOR = (
    b"version: 1\n"
    b"active_slugs:\n"
    b"  machinery: agentic-machinery/machinery\n"
    b"  infra-private: agentic-machinery/machinery-infra\n"
)
_REPLACED_SELECTOR = (
    b"version: 1\n"
    b"active_slugs:\n"
    b"  machinery: learn-ukrainian/machinery\n"
    b"  infra-private: learn-ukrainian/learn-ukrainian-infra-private\n"
)
# Distinguishable override over packaged review_budget_policy.yaml (packaged: 3 rounds, 7 days).
_LAUNCH_CFG = b"default_review_rounds: 5\nrecent_review_window_days: 19\n"
_REPLACED_CFG = b"default_review_rounds: 1\nrecent_review_window_days: 1\n"


def _bwrap_usable() -> bool:
    if agy_sandbox.unavailable():
        return False
    probe = subprocess.run(
        ["bwrap", "--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc", "--", "/bin/true"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    return probe.returncode == 0


def _read_line_bounded(stream, *, timeout_s: float) -> str:
    """Read one newline-terminated line with a strict selector deadline."""
    fd = stream.fileno()
    buf = bytearray()
    deadline = time.monotonic() + timeout_s
    with selectors.PollSelector() as sel:
        sel.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for sandbox child handshake")
            if not sel.select(remaining):
                raise TimeoutError("timed out waiting for sandbox child handshake")
            chunk = os.read(fd, 1)
            if not chunk:
                break
            buf.extend(chunk)
            if chunk == b"\n":
                break
    return buf.decode("utf-8", errors="replace")


def _abort_and_collect_stderr(proc: subprocess.Popen[bytes], *, timeout_s: float = 10.0) -> str:
    """Terminate a child that failed handshake and collect stderr within a strict deadline (AC-03)."""
    if proc.poll() is None:
        proc.kill()
    try:
        _, err_bytes = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, err_bytes = proc.communicate(timeout=timeout_s)
    return err_bytes.decode("utf-8", errors="replace")


def _binding_payload(tmp_path: Path, state_root: Path, selector: Path, config_dir: Path | None = None) -> bytes:
    """Build a valid ``machinery.host.v1`` payload owned by ``tmp_path`` for state-role checks."""
    machinery_repo = tmp_path / "repos" / "machinery"
    public_repo = tmp_path / "repos" / "public"
    machinery_repo.mkdir(parents=True, exist_ok=True)
    public_repo.mkdir(parents=True, exist_ok=True)
    tool = tmp_path / "tool.py"
    if not tool.exists():
        tool.write_bytes(b"pass\n")
    cto_dir = tmp_path / "cto"
    cto_dir.mkdir(exist_ok=True)
    starter = cto_dir / "start"
    if not starter.exists():
        starter.touch(mode=0o700)
    data: dict[str, object] = {
        "schema": host_context.SCHEMA,
        "state_root": str(state_root),
        "runtime": {"python": sys.executable, "lu_machinery": "0.1.0", "wheel_sha256": "a" * 64},
        "repos": {"machinery": str(machinery_repo), "public": str(public_repo)},
        "products": {"public": {"repo": "public", "python": sys.executable}},
        "default_product": "public",
        "private_tools": {"example": {"path": str(tool), "sha256": hashlib.sha256(tool.read_bytes()).hexdigest()}},
        "cto": {"workspace": str(cto_dir), "starter": str(starter), "config_dir": str(cto_dir)},
        "selector_file": str(selector),
        "monitor_url": "http://127.0.0.1:8765",
    }
    if config_dir is not None:
        data["config_dir"] = str(config_dir)
    return json.dumps(data, sort_keys=True).encode("utf-8")


def _mount_ops(argv: list[str]) -> list[tuple[str, ...]]:
    """Parse bwrap mount/env flags from ``_host_projections`` argv into structured tuples."""
    ops: list[tuple[str, ...]] = []
    index = 0
    arities = {
        "--perms": 1,
        "--dir": 1,
        "--tmpfs": 1,
        "--remount-ro": 1,
        "--dev-bind": 2,
        "--dev-bind-try": 2,
        "--bind": 2,
        "--bind-try": 2,
        "--ro-bind": 2,
        "--ro-bind-try": 2,
        "--symlink": 2,
        "--ro-bind-data": 2,
        "--setenv": 2,
    }
    while index < len(argv):
        flag = argv[index]
        arity = arities[flag]
        ops.append((flag, *argv[index + 1 : index + 1 + arity]))
        index += 1 + arity
    return ops


def _assert_zero_host_sibling_binds(ops: list[tuple[str, ...]]) -> None:
    """Assert no host sibling bind or symlink op exists anywhere in the projection argv."""
    sibling_ops = [op for op in ops if op[0] in _HOST_SIBLING_FLAGS]
    assert sibling_ops == [], f"unexpected host sibling binds in projection: {sibling_ops}"


def test_default_binding_and_implicit_config_dir_project_only_validated_copies_with_zero_host_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: host binding mounted directly on host directory dentry, host siblings preserved under
    binding/selector/config dirs, or parent remounted read-only before child ``config_dir``."""
    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir()
    binding = machinery_dir / "host.v1.json"
    binding.write_bytes(b'{"schema":"machinery.host.v1","marker":"host-disk"}\n')
    (machinery_dir / "placement.v1.json").write_bytes(b'{"placement":1}\n')
    (machinery_dir / "placement.link").symlink_to("placement.v1.json")
    (machinery_dir / ".host.v1.json.staged").write_bytes(b"staged\n")

    config_dir = machinery_dir / "config"
    config_dir.mkdir()
    (config_dir / "review_budget_policy.yaml").write_bytes(_LAUNCH_CFG)
    (config_dir / ".unvalidated-sibling").write_bytes(b"staged\n")

    selector_dir = tmp_path / "etc-selector"
    selector_dir.mkdir()
    selector = selector_dir / "selector.yaml"
    selector.write_bytes(_LAUNCH_SELECTOR)
    (selector_dir / "unchecked.yaml").write_bytes(b"unchecked\n")
    (selector_dir / "unchecked.link").symlink_to("unchecked.yaml")

    launch_binding = b'{"schema":"machinery.host.v1","marker":"launch"}\n'

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: launch_binding)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, _LAUNCH_SELECTOR))
    monkeypatch.setattr(
        config_layer,
        "default_override_files",
        lambda: (config_dir, (("review_budget_policy.yaml", _LAUNCH_CFG),)),
    )

    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(selector)})
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)

        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        setenvs = {op[1]: op[2] for op in ops if op[0] == "--setenv"}

        # Every projected file's parent directory has its own private tmpfs; parent precedes child config_dir.
        assert set(tmpfs_targets) == {str(selector_dir), str(machinery_dir), str(config_dir)}
        assert tmpfs_targets.index(str(machinery_dir)) < tmpfs_targets.index(str(config_dir))

        # All --remount-ro operations happen after all --tmpfs and --ro-bind-data mounts, deepest first.
        last_mount_idx = max(i for i, op in enumerate(ops) if op[0] in ("--tmpfs", "--ro-bind-data"))
        first_remount_idx = min(i for i, op in enumerate(ops) if op[0] == "--remount-ro")
        assert last_mount_idx < first_remount_idx
        assert remount_targets.index(str(config_dir)) < remount_targets.index(str(machinery_dir))

        assert setenvs == {
            host_context.CONTEXT_ENV: str(binding),
            config_layer.CONFIG_DIR_ENV: str(config_dir),
        }
        assert set(bind_data) == {
            str(selector),
            str(binding),
            str(config_dir / "review_budget_policy.yaml"),
        }
        assert os.pread(bind_data[str(binding)], 4096, 0) == launch_binding
        assert os.pread(bind_data[str(selector)], 4096, 0) == _LAUNCH_SELECTOR
        assert os.pread(bind_data[str(config_dir / "review_budget_policy.yaml")], 4096, 0) == _LAUNCH_CFG
    finally:
        for fd in descriptors:
            os.close(fd)


def test_shared_selector_and_host_binding_dir_combines_without_host_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: shared selector/binding directory mounts two tmpfs or exposes unvalidated host siblings."""
    shared = tmp_path / "shared"
    shared.mkdir()
    selector = shared / "selector.yaml"
    binding = shared / "host.v1.json"
    (shared / "other").write_bytes(b"sibling")
    (shared / "link").symlink_to("other")
    selector.write_bytes(_LAUNCH_SELECTOR)
    binding.write_bytes(b'{"schema":"machinery.host.v1"}\n')

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: b'{"schema":"machinery.host.v1","v":1}')
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, _LAUNCH_SELECTOR))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: None)

    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(selector)})
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        assert [op[1] for op in ops if op[0] == "--tmpfs"] == [str(shared)]
        assert [op[1] for op in ops if op[0] == "--remount-ro"] == [str(shared)]
        assert {op[2] for op in ops if op[0] == "--ro-bind-data"} == {str(selector), str(binding)}
    finally:
        for fd in descriptors:
            os.close(fd)


@pytest.mark.parametrize("explicit_config", [False, True])
def test_selector_in_config_dir_and_hidden_subdir_for_implicit_and_explicit_config_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit_config: bool,
) -> None:
    """Defect class: co-located selector or hidden-subdir selector (direct or deeply nested) refused or
    leaking host siblings under implicit default config_dir OR explicit LU_CONFIG_DIR."""
    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir(mode=0o755)
    binding = machinery_dir / "host.v1.json"
    binding.write_bytes(b'{"schema":"machinery.host.v1"}\n')
    (machinery_dir / "placement.v1.json").write_bytes(b'{"placement":1}\n')

    config_dir = tmp_path / "explicit-config" if explicit_config else machinery_dir / "config"
    config_dir.mkdir(mode=0o755)
    cfg_file = config_dir / "review_budget_policy.yaml"
    cfg_file.write_bytes(_LAUNCH_CFG)
    cfg_file.chmod(0o644)
    (config_dir / ".unvalidated-sibling").write_bytes(b"staged-unchecked\n")
    (config_dir / ".unvalidated-sibling").chmod(0o664)

    binding_bytes = json.dumps({"schema": host_context.SCHEMA, "config_dir": str(config_dir)}).encode("utf-8")
    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: binding_bytes)

    def _proj_env(selector_path: Path) -> dict[str, str]:
        env = {git_credentials.SELECTOR_ENV: str(selector_path)}
        if explicit_config:
            env[config_layer.CONFIG_DIR_ENV] = str(config_dir)
        return env

    # 1. Selector co-located directly inside config_dir.
    colocated_selector = config_dir / "fleet-selector.yaml"
    colocated_selector.write_bytes(b"stale-disk-copy\n")
    colocated_selector.chmod(0o444)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (colocated_selector, _LAUNCH_SELECTOR))
    if not explicit_config:
        monkeypatch.setattr(
            config_layer,
            "default_override_files",
            lambda: (
                config_dir,
                (("fleet-selector.yaml", b"stale-config-copy\n"), ("review_budget_policy.yaml", _LAUNCH_CFG)),
            ),
        )
    argv, descriptors = agy_sandbox._host_projections(_proj_env(colocated_selector))
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert set(tmpfs_targets) == {str(machinery_dir), str(config_dir)}
        assert set(bind_data) == {str(binding), str(cfg_file), str(colocated_selector)}
        # Selector bytes come from trusted_selector_bytes(), never a stale config copy.
        assert os.pread(bind_data[str(colocated_selector)], 4096, 0) == _LAUNCH_SELECTOR
        assert os.pread(bind_data[str(cfg_file)], 4096, 0) == _LAUNCH_CFG
    finally:
        for fd in descriptors:
            os.close(fd)
    colocated_selector.unlink()

    # 2. Direct hidden subdirectory beneath config_dir.
    hidden_dir = config_dir / ".selector"
    hidden_dir.mkdir(mode=0o755)
    hidden_selector = hidden_dir / "selector.yaml"
    hidden_selector.write_bytes(_LAUNCH_SELECTOR)
    (hidden_dir / ".selector.yaml.staged").write_bytes(b"staged\n")
    (hidden_dir / "unchecked.yaml").write_bytes(b"unchecked\n")
    (hidden_dir / "unchecked.link").symlink_to("unchecked.yaml")
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (hidden_selector, _LAUNCH_SELECTOR))
    if not explicit_config:
        monkeypatch.setattr(
            config_layer,
            "default_override_files",
            lambda: (config_dir, (("review_budget_policy.yaml", _LAUNCH_CFG),)),
        )
    argv, descriptors = agy_sandbox._host_projections(_proj_env(hidden_selector))
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert tmpfs_targets.index(str(config_dir)) < tmpfs_targets.index(str(hidden_dir))
        assert remount_targets.index(str(hidden_dir)) < remount_targets.index(str(config_dir))
        assert set(bind_data) == {str(binding), str(cfg_file), str(hidden_selector)}
        assert os.pread(bind_data[str(hidden_selector)], 4096, 0) == _LAUNCH_SELECTOR
    finally:
        for fd in descriptors:
            os.close(fd)

    # 3. Deeply nested hidden subdirectory (2+ levels below config_dir).
    nested_dir = hidden_dir / "nested"
    nested_dir.mkdir(mode=0o755)
    nested_selector = nested_dir / "selector.yaml"
    nested_selector.write_bytes(_LAUNCH_SELECTOR)
    (nested_dir / ".selector.yaml.staged").write_bytes(b"deeply-nested-staged\n")
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (nested_selector, _LAUNCH_SELECTOR))
    argv, descriptors = agy_sandbox._host_projections(_proj_env(nested_selector))
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        dir_targets = [op[1] for op in ops if op[0] == "--dir"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert str(hidden_dir) in dir_targets
        assert tmpfs_targets.index(str(config_dir)) < tmpfs_targets.index(str(nested_dir))
        assert remount_targets.index(str(nested_dir)) < remount_targets.index(str(config_dir))
        assert set(bind_data) == {str(binding), str(cfg_file), str(nested_selector)}
    finally:
        for fd in descriptors:
            os.close(fd)

    # 4. Empty validated config_dir (only hidden staged sibling + hidden selector subdir).
    cfg_file.unlink()
    if not explicit_config:
        monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, ()))
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (hidden_selector, _LAUNCH_SELECTOR))
    argv, descriptors = agy_sandbox._host_projections(_proj_env(hidden_selector))
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        assert str(config_dir) in [op[1] for op in ops if op[0] == "--tmpfs"]
        assert {op[2] for op in ops if op[0] == "--ro-bind-data"} == {str(binding), str(hidden_selector)}
    finally:
        for fd in descriptors:
            os.close(fd)


def test_explicit_config_dir_with_ordinary_selector_subdir_projects_without_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F1): explicit LU_CONFIG_DIR refuses a trusted Fleet selector in an ordinary
    (non-hidden) subdirectory — direct or deeply nested — leaks host siblings inside that subtree,
    or silently accepts an unrelated non-hidden subdirectory."""
    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir(mode=0o755)
    binding = machinery_dir / "host.v1.json"
    binding.write_bytes(b'{"schema":"machinery.host.v1"}\n')

    config_dir = tmp_path / "explicit-config"
    config_dir.mkdir(mode=0o755)
    cfg_file = config_dir / "review_budget_policy.yaml"
    cfg_file.write_bytes(_LAUNCH_CFG)
    cfg_file.chmod(0o644)
    (config_dir / ".unvalidated-sibling").write_bytes(b"staged-unchecked\n")
    (config_dir / ".unvalidated-sibling").chmod(0o664)

    binding_bytes = json.dumps({"schema": host_context.SCHEMA, "config_dir": str(config_dir)}).encode("utf-8")
    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: binding_bytes)

    # 1. Direct ordinary subdirectory beneath explicit LU_CONFIG_DIR.
    ordinary_dir = config_dir / "selector_sub"
    ordinary_dir.mkdir(mode=0o755)
    ordinary_selector = ordinary_dir / "fleet-selector.yaml"
    ordinary_selector.write_bytes(_LAUNCH_SELECTOR)
    ordinary_selector.chmod(0o444)
    (ordinary_dir / ".fleet-selector.yaml.staged").write_bytes(b"staged\n")
    (ordinary_dir / "unchecked.yaml").write_bytes(b"unchecked\n")
    (ordinary_dir / "unchecked.link").symlink_to("unchecked.yaml")

    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (ordinary_selector, _LAUNCH_SELECTOR))
    env = {
        config_layer.CONFIG_DIR_ENV: str(config_dir),
        git_credentials.SELECTOR_ENV: str(ordinary_selector),
    }
    argv, descriptors = agy_sandbox._host_projections(env)
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert tmpfs_targets.index(str(config_dir)) < tmpfs_targets.index(str(ordinary_dir))
        assert remount_targets.index(str(ordinary_dir)) < remount_targets.index(str(config_dir))
        assert set(bind_data) == {str(binding), str(cfg_file), str(ordinary_selector)}
        assert os.pread(bind_data[str(ordinary_selector)], 4096, 0) == _LAUNCH_SELECTOR
        assert os.pread(bind_data[str(cfg_file)], 4096, 0) == _LAUNCH_CFG
    finally:
        for fd in descriptors:
            os.close(fd)

    # 2. Deeply nested ordinary subdirectory (2+ levels below explicit LU_CONFIG_DIR).
    nested_dir = ordinary_dir / "nested"
    nested_dir.mkdir(mode=0o755)
    nested_selector = nested_dir / "fleet-selector.yaml"
    nested_selector.write_bytes(_LAUNCH_SELECTOR)
    nested_selector.chmod(0o444)
    (nested_dir / "deep-unchecked.yaml").write_bytes(b"deep-unchecked\n")
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (nested_selector, _LAUNCH_SELECTOR))
    deep_env = {
        config_layer.CONFIG_DIR_ENV: str(config_dir),
        git_credentials.SELECTOR_ENV: str(nested_selector),
    }
    argv, descriptors = agy_sandbox._host_projections(deep_env)
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        dir_targets = [op[1] for op in ops if op[0] == "--dir"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert str(ordinary_dir) in dir_targets
        assert tmpfs_targets.index(str(config_dir)) < tmpfs_targets.index(str(nested_dir))
        assert remount_targets.index(str(nested_dir)) < remount_targets.index(str(config_dir))
        assert set(bind_data) == {str(binding), str(cfg_file), str(nested_selector)}
    finally:
        for fd in descriptors:
            os.close(fd)

    # 3. An unrelated non-hidden subdirectory alongside the selector subtree is still refused fail-closed.
    unrelated = config_dir / "unrelated_sub"
    unrelated.mkdir(mode=0o755)
    with pytest.raises(
        agy_sandbox.Refused,
        match=r"config_override_unprojectable: (?:non_regular_override_file|unreadable_override_file)",
    ):
        agy_sandbox._host_projections(deep_env)
    unrelated.rmdir()


def test_explicit_host_context_beside_selector_and_under_overlays_projects_without_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F2): valid caller-selected LU_HOST_CONTEXT sitting beside a trusted Fleet selector
    (or under a selector/config overlay) is refused as overlay_overlap instead of projected as a validated
    read-only copy without host siblings, or a separate user-owned LU_HOST_CONTEXT is overmounted."""
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent-default.json")
    monkeypatch.setattr(config_layer, "default_override_files", lambda: None)

    # 1. Explicit LU_HOST_CONTEXT sitting beside the selector (real unmocked host_context._read_bytes).
    shared = tmp_path / "shared-explicit"
    shared.mkdir(mode=0o755)
    explicit_ctx = shared / "explicit-host.v1.json"
    explicit_bytes = json.dumps({"schema": host_context.SCHEMA, "marker": "explicit-beside"}).encode("utf-8")
    explicit_ctx.write_bytes(explicit_bytes)
    explicit_ctx.chmod(0o644)
    selector = shared / "fleet-selector.yaml"
    selector.write_bytes(_LAUNCH_SELECTOR)
    selector.chmod(0o444)
    (shared / "unchecked.yaml").write_bytes(b"unchecked\n")
    (shared / "unchecked.link").symlink_to("unchecked.yaml")
    (shared / ".explicit-host.v1.json.staged").write_bytes(b"staged\n")

    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, _LAUNCH_SELECTOR))
    argv, descriptors = agy_sandbox._host_projections({
        host_context.CONTEXT_ENV: str(explicit_ctx),
        git_credentials.SELECTOR_ENV: str(selector),
    })
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        assert [op[1] for op in ops if op[0] == "--tmpfs"] == [str(shared)]
        assert [op[1] for op in ops if op[0] == "--remount-ro"] == [str(shared)]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert set(bind_data) == {str(explicit_ctx), str(selector)}
        assert os.pread(bind_data[str(explicit_ctx)], 4096, 0) == explicit_bytes
        assert os.pread(bind_data[str(selector)], 4096, 0) == _LAUNCH_SELECTOR
    finally:
        for fd in descriptors:
            os.close(fd)

    # 2. Explicit LU_HOST_CONTEXT in a subdirectory under selector's directory.
    nested_ctx_dir = shared / "ctx_sub"
    nested_ctx_dir.mkdir(mode=0o755)
    nested_ctx = nested_ctx_dir / "sandbox-state.v1.json"
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    sandbox_state_bytes = json.dumps({
        "schema": host_context._SANDBOX_STATE_SCHEMA,
        "state_root": str(state_root),
    }).encode("utf-8")
    nested_ctx.write_bytes(sandbox_state_bytes)
    nested_ctx.chmod(0o644)
    (nested_ctx_dir / "extra.json").write_bytes(b"{}\n")
    argv, descriptors = agy_sandbox._host_projections({
        host_context.CONTEXT_ENV: str(nested_ctx),
        git_credentials.SELECTOR_ENV: str(selector),
    })
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert tmpfs_targets.index(str(shared)) < tmpfs_targets.index(str(nested_ctx_dir))
        assert remount_targets.index(str(nested_ctx_dir)) < remount_targets.index(str(shared))
        assert set(bind_data) == {str(selector), str(nested_ctx)}
        assert os.pread(bind_data[str(nested_ctx)], 4096, 0) == sandbox_state_bytes
    finally:
        for fd in descriptors:
            os.close(fd)

    # 3. Explicit LU_HOST_CONTEXT co-located inside an explicit LU_CONFIG_DIR.
    explicit_cfg = tmp_path / "explicit-cfg-with-ctx"
    explicit_cfg.mkdir(mode=0o755)
    cfg_file = explicit_cfg / "review_budget_policy.yaml"
    cfg_file.write_bytes(_LAUNCH_CFG)
    cfg_file.chmod(0o644)
    ctx_in_cfg = explicit_cfg / "explicit-host.v1.json"
    ctx_in_cfg_bytes = json.dumps({"schema": host_context.SCHEMA, "config_dir": str(explicit_cfg)}).encode("utf-8")
    ctx_in_cfg.write_bytes(ctx_in_cfg_bytes)
    ctx_in_cfg.chmod(0o644)
    argv, descriptors = agy_sandbox._host_projections({
        host_context.CONTEXT_ENV: str(ctx_in_cfg),
        config_layer.CONFIG_DIR_ENV: str(explicit_cfg),
    })
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        assert [op[1] for op in ops if op[0] == "--tmpfs"] == [str(explicit_cfg)]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert set(bind_data) == {str(cfg_file), str(ctx_in_cfg)}
        assert os.pread(bind_data[str(ctx_in_cfg)], 4096, 0) == ctx_in_cfg_bytes
    finally:
        for fd in descriptors:
            os.close(fd)

    # 4. Separate user-owned explicit LU_HOST_CONTEXT is ALSO projected read-only onto a private tmpfs
    # with zero host siblings (R2 F2: never left writable on the base host mount).
    separate_ctx_dir = tmp_path / "separate-ctx"
    separate_ctx_dir.mkdir(mode=0o755)
    separate_ctx = separate_ctx_dir / "host.v1.json"
    separate_ctx_bytes = json.dumps({"schema": host_context.SCHEMA, "state_root": str(state_root)}).encode("utf-8")
    separate_ctx.write_bytes(separate_ctx_bytes)
    separate_ctx.chmod(0o644)
    (separate_ctx_dir / "sibling.json").write_bytes(b"{}\n")
    (separate_ctx_dir / ".host.v1.json.staged").write_bytes(b"staged\n")
    argv, descriptors = agy_sandbox._host_projections({
        host_context.CONTEXT_ENV: str(separate_ctx),
        git_credentials.SELECTOR_ENV: str(selector),
    })
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        assert set(op[1] for op in ops if op[0] == "--tmpfs") == {str(shared), str(separate_ctx_dir)}
        assert set(op[1] for op in ops if op[0] == "--remount-ro") == {str(shared), str(separate_ctx_dir)}
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert set(bind_data) == {str(selector), str(separate_ctx)}
        assert os.pread(bind_data[str(separate_ctx)], 4096, 0) == separate_ctx_bytes
    finally:
        for fd in descriptors:
            os.close(fd)


def test_fail_closed_refusals_for_untrusted_sources_unsafe_overlaps_and_fd_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: fail-open on untrusted sources, unsafe overlaps (system roots, colliding paths,
    config_dir conflicts, explicit LU_HOST_CONTEXT masking, non-hidden config subdir, state/account/runtime
    overlaps), or leaked memfds on error."""
    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir(mode=0o755)
    binding = machinery_dir / "host.v1.json"
    binding.write_text(json.dumps({"schema": host_context.SCHEMA}), encoding="utf-8")
    binding.chmod(0o664)  # group-writable and non-root: real reader must refuse

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(config_layer, "default_override_files", lambda: None)
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: untrusted_context"):
        agy_sandbox._host_projections({})

    # Unoverlayable system directories must never be overmounted with an empty tmpfs.
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: b'{"schema":"machinery.host.v1"}')
    for bad_binding in (Path("/host.v1.json"), Path("/etc/host.v1.json"), Path("/tmp/host.v1.json")):
        monkeypatch.setattr(host_context, "DEFAULT_PATH", bad_binding)
        with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: invalid_parent"):
            agy_sandbox._host_projections({})

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    for bad_selector in (Path("/selector.yaml"), Path("/etc/selector.yaml"), Path("/var/tmp/selector.yaml")):
        monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env, p=bad_selector: (p, _LAUNCH_SELECTOR))
        with pytest.raises(agy_sandbox.Refused, match="fleet_selector_unprojectable"):
            agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(bad_selector)})

    # Path collision between selector and host binding refuses.
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (binding, _LAUNCH_SELECTOR))
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: path_collision"):
        agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(binding)})

    # config_dir containing DEFAULT_PATH (directly or nested) refuses for both implicit and explicit LU_CONFIG_DIR.
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (machinery_dir, ()))
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: invalid_config_dir"):
        agy_sandbox._host_projections({})

    config_dir = machinery_dir / "config"
    config_dir.mkdir(mode=0o755)
    nested_binding = config_dir / ".binding" / "host.v1.json"
    monkeypatch.setattr(host_context, "DEFAULT_PATH", nested_binding)
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, ()))
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: invalid_config_dir"):
        agy_sandbox._host_projections({})

    # Explicit LU_CONFIG_DIR trust checks: missing, group-writable dir, group-writable file, symlink, non-hidden subdir.
    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: None)
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: missing_config_dir"):
        agy_sandbox._host_projections({config_layer.CONFIG_DIR_ENV: str(tmp_path / "does-not-exist")})

    bad_cfg_dir = tmp_path / "writable-cfg"
    bad_cfg_dir.mkdir(mode=0o775)
    bad_cfg_dir.chmod(0o775)
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: untrusted_config_dir"):
        agy_sandbox._host_projections({config_layer.CONFIG_DIR_ENV: str(bad_cfg_dir)})

    bad_cfg_dir.chmod(0o755)
    bad_file = bad_cfg_dir / "review_budget_policy.yaml"
    bad_file.write_bytes(_LAUNCH_CFG)
    bad_file.chmod(0o664)
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: untrusted_override_file"):
        agy_sandbox._host_projections({config_layer.CONFIG_DIR_ENV: str(bad_cfg_dir)})
    bad_file.unlink()

    (bad_cfg_dir / "non_hidden_sub").mkdir(mode=0o755)
    with pytest.raises(
        agy_sandbox.Refused,
        match=r"config_override_unprojectable: (?:non_regular_override_file|unreadable_override_file)",
    ):
        agy_sandbox._host_projections({config_layer.CONFIG_DIR_ENV: str(bad_cfg_dir)})
    (bad_cfg_dir / "non_hidden_sub").rmdir()

    link_cfg_dir = tmp_path / "link-cfg"
    link_cfg_dir.symlink_to(bad_cfg_dir)
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: symlink_config_dir"):
        agy_sandbox._host_projections({config_layer.CONFIG_DIR_ENV: str(link_cfg_dir)})

    # Explicit LU_CONFIG_DIR disagreeing with default binding's config_dir refuses fail-closed.
    monkeypatch.setattr(
        host_context,
        "default_binding_bytes",
        lambda: json.dumps({"schema": host_context.SCHEMA, "config_dir": str(config_dir)}).encode("utf-8"),
    )
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: config_dir_conflict"):
        agy_sandbox._host_projections({config_layer.CONFIG_DIR_ENV: str(bad_cfg_dir)})

    # Explicit LU_HOST_CONTEXT fail-closed refusals: path collision with selector, untrusted permissions,
    # symlink target, invalid schema, symlink ancestor crossing an overlay, and state_root overlap.
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent-default.json")
    selector_in_machinery = machinery_dir / "selector.yaml"
    selector_in_machinery.write_bytes(_LAUNCH_SELECTOR)
    selector_in_machinery.chmod(0o444)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector_in_machinery, _LAUNCH_SELECTOR))

    # Path collision: explicit LU_HOST_CONTEXT == selector refuses with path_collision.
    colliding = machinery_dir / "colliding-host.v1.json"
    colliding.write_text(json.dumps({"schema": host_context.SCHEMA}), encoding="utf-8")
    colliding.chmod(0o644)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (colliding, _LAUNCH_SELECTOR))
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: path_collision"):
        agy_sandbox._host_projections({
            host_context.CONTEXT_ENV: str(colliding),
            git_credentials.SELECTOR_ENV: str(colliding),
        })
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector_in_machinery, _LAUNCH_SELECTOR))

    # Group-writable explicit LU_HOST_CONTEXT beside selector refuses under host_context's own trust checks.
    untrusted_explicit = machinery_dir / "untrusted-explicit.v1.json"
    untrusted_explicit.write_text(json.dumps({"schema": host_context.SCHEMA}), encoding="utf-8")
    untrusted_explicit.chmod(0o664)
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: untrusted_context"):
        agy_sandbox._host_projections({
            host_context.CONTEXT_ENV: str(untrusted_explicit),
            git_credentials.SELECTOR_ENV: str(selector_in_machinery),
        })
    untrusted_explicit.unlink()

    # Symlink explicit LU_HOST_CONTEXT refuses (O_NOFOLLOW -> unreadable_context).
    explicit_ctx = machinery_dir / "explicit-host.v1.json"
    explicit_ctx.write_text(json.dumps({"schema": host_context.SCHEMA}), encoding="utf-8")
    explicit_ctx.chmod(0o644)
    explicit_link = machinery_dir / "explicit-link.v1.json"
    explicit_link.symlink_to(explicit_ctx)
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: unreadable_context"):
        agy_sandbox._host_projections({
            host_context.CONTEXT_ENV: str(explicit_link),
            git_credentials.SELECTOR_ENV: str(selector_in_machinery),
        })
    explicit_link.unlink()

    # Unrecognized schema refuses fail-closed.
    bad_schema_ctx = machinery_dir / "bad-schema.v1.json"
    bad_schema_ctx.write_text(json.dumps({"schema": "other.v1"}), encoding="utf-8")
    bad_schema_ctx.chmod(0o644)
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: invalid_schema"):
        agy_sandbox._host_projections({
            host_context.CONTEXT_ENV: str(bad_schema_ctx),
            git_credentials.SELECTOR_ENV: str(selector_in_machinery),
        })
    bad_schema_ctx.unlink()

    # Explicit LU_HOST_CONTEXT traversing a symlink ancestor refuses fail-closed with symlink_ancestor.
    dir_link = tmp_path / "machinery-link"
    dir_link.symlink_to(machinery_dir)
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: symlink_ancestor"):
        agy_sandbox._host_projections({
            host_context.CONTEXT_ENV: str(dir_link / "explicit-host.v1.json"),
            git_credentials.SELECTOR_ENV: str(selector_in_machinery),
        })
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: symlink_ancestor"):
        agy_sandbox._host_projections({
            host_context.CONTEXT_ENV: str(dir_link / "explicit-host.v1.json"),
        })
    dir_link.unlink()

    # Explicit LU_HOST_CONTEXT whose state_root overlaps selector overlay refuses fail-closed.
    overlapping_state_ctx = machinery_dir / "state-overlap-host.v1.json"
    overlapping_state_ctx.write_text(
        json.dumps({"schema": host_context.SCHEMA, "state_root": str(machinery_dir / "state")}),
        encoding="utf-8",
    )
    overlapping_state_ctx.chmod(0o644)
    with pytest.raises(agy_sandbox.Refused, match="host_projection_overlaps_state_root"):
        agy_sandbox._host_projections({
            host_context.CONTEXT_ENV: str(overlapping_state_ctx),
            git_credentials.SELECTOR_ENV: str(selector_in_machinery),
        })
    overlapping_state_ctx.unlink()
    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)

    # Overlay overlapping state_root refuses fail-closed.
    state_root = bad_cfg_dir / "state"
    monkeypatch.setattr(
        host_context,
        "default_binding_bytes",
        lambda: json.dumps({"schema": host_context.SCHEMA, "state_root": str(state_root)}).encode("utf-8"),
    )
    with pytest.raises(agy_sandbox.Refused, match="host_projection_overlaps_state_root"):
        agy_sandbox._host_projections({config_layer.CONFIG_DIR_ENV: str(bad_cfg_dir)})

    # Non-hidden selector subdir under mocked config_dir refuses fail-closed.
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: None)
    non_hidden_sel = config_dir / "sub" / "selector.yaml"
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (non_hidden_sel, _LAUNCH_SELECTOR))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, ()))
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: non_regular_override_file"):
        agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(non_hidden_sel)})

    # Multi-level file-vs-descendant-directory collision inside an overlay refuses fail-closed.
    deep_sel = config_dir / ".selector" / "nested" / "selector.yaml"
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (deep_sel, _LAUNCH_SELECTOR))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, ((".selector", b"conflict"),)))
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: overlay_conflict"):
        agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(deep_sel)})

    # Account-projection overlap guard refuses account_home, AGY state target, and runtime interpreter overlaps.
    fake_home = tmp_path / "acct-b"
    fake_target = tmp_path / "home-a" / ".gemini" / "antigravity-cli"
    fake_python = tmp_path / "venv" / "bin" / "python"
    with pytest.raises(agy_sandbox.Refused, match="host_projection_overlaps_account_home"):
        agy_sandbox._reject_account_projection_overlaps(
            (fake_home / "cfg",),
            account_home=fake_home,
            real_home=fake_home,
            target=fake_target,
            real_target=fake_target,
            interpreter=fake_python,
        )
    with pytest.raises(agy_sandbox.Refused, match="host_projection_overlaps_agy_state"):
        agy_sandbox._reject_account_projection_overlaps(
            (tmp_path / "home-a",),
            account_home=fake_home,
            real_home=fake_home,
            target=fake_target,
            real_target=fake_target,
            interpreter=fake_python,
        )
    with pytest.raises(agy_sandbox.Refused, match="host_projection_overlaps_runtime"):
        agy_sandbox._reject_account_projection_overlaps(
            (tmp_path / "venv",),
            account_home=fake_home,
            real_home=fake_home,
            target=fake_target,
            real_target=fake_target,
            interpreter=fake_python,
        )

    # Error mid-projection closes all already-created memfds (no FD leak).
    selector = machinery_dir / "selector.yaml"
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, _LAUNCH_SELECTOR))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: None)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: b'{"schema":"machinery.host.v1"}')
    created_fds: list[int] = []
    real_data_descriptor = agy_sandbox._data_descriptor

    def failing_second_fd(data: bytes) -> int:
        if created_fds:
            raise OSError("injected failure")
        fd = real_data_descriptor(data)
        created_fds.append(fd)
        return fd

    monkeypatch.setattr(agy_sandbox, "_data_descriptor", failing_second_fd)
    with pytest.raises(OSError, match="injected failure"):
        agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(selector)})
    assert len(created_fds) == 1
    with pytest.raises(OSError) as closed_err:
        os.fstat(created_fds[0])
    assert closed_err.value.errno == errno.EBADF


@pytest.mark.parametrize(
    "layout",
    [
        "separate",
        "shared_selector_binding",
        "selector_in_config_dir",
        "selector_in_hidden_config_subdir",
        "explicit_config_dir_separate",
        "explicit_config_dir_colocated_selector",
        "explicit_config_dir_hidden_selector_subdir",
        "explicit_config_dir_deep_hidden_selector_subdir",
        "explicit_config_dir_ordinary_selector_subdir",
        "explicit_config_dir_deep_ordinary_selector_subdir",
        "explicit_binding_beside_selector",
        "explicit_binding_separate",
        "explicit_binding_in_config_dir",
        "explicit_binding_in_config_subdir",
        "explicit_binding_in_selector_subdir",
    ],
)
def test_live_bwrap_all_layouts_survive_host_atomic_replace_and_hide_staged_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
) -> None:
    """AC-02 (#2518): across every supported implicit and explicit config_dir and host-binding layout
    (separate, shared binding/selector, co-located selector or binding, hidden and ordinary subdirs —
    direct or deeply nested — and explicit LU_HOST_CONTEXT separate, beside the selector, in/under
    config_dir, or under selector_dir), live bwrap workers keep working production readers
    (config_layer.load_config, git_credentials.load_selector, host_context, and Fleet Comms
    publish/claim/receive/ack) before and after distinguishable host os.replace, with EROFS on writes
    and zero host siblings exposed in EVERY projected directory.

    Defect classes this fails on (including on main, 83df15be, and df537c30):
    - Mount detachment on host os.replace of host.v1.json, selector.yaml, or config override file.
    - Host sibling leakage (staged temp files, unvalidated files, symlinks) under config_dir, selector_dir,
      or host-binding dir (including separate service-user-owned explicit LU_HOST_CONTEXT, R2 F2).
    - Separate service-user-owned explicit LU_HOST_CONTEXT left writable on the base mount instead of
      projected onto a private read-only tmpfs (R2 F2).
    - Explicit LU_CONFIG_DIR unprojected, leaking siblings, or refusing a trusted selector in an ordinary
      (non-hidden) subdirectory (R1 F1).
    - Valid explicit LU_HOST_CONTEXT sitting beside a trusted Fleet selector or inside/under config_dir
      or selector_dir refused instead of projected read-only without host siblings (R1 F2).
    """
    if not _bwrap_usable():
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail("unprivileged bubblewrap must be usable on CI to verify #2518")
        pytest.skip("needs a usable unprivileged bubblewrap")

    explicit_binding = layout.startswith("explicit_binding_")
    explicit_config = layout.startswith("explicit_config_dir_") or explicit_binding
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    live_fleet = state_root / "batch_state" / "fleet-comms" / "v1"
    with AuthorityService(root=live_fleet) as service:
        service.create_channel("cto")
    scratch_fleet = tmp_path / "scratch-fleet"
    with AuthorityService(root=scratch_fleet) as service:
        service.create_channel("cto")

    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir(mode=0o755)
    config_dir = tmp_path / "explicit-config" if explicit_config else machinery_dir / "config"
    config_dir.mkdir(mode=0o755)

    if layout in ("shared_selector_binding", "explicit_binding_beside_selector"):
        selector_dir = machinery_dir
    elif layout in ("selector_in_config_dir", "explicit_config_dir_colocated_selector"):
        selector_dir = config_dir
    elif layout in ("selector_in_hidden_config_subdir", "explicit_config_dir_hidden_selector_subdir"):
        selector_dir = config_dir / ".selector"
        selector_dir.mkdir(mode=0o755)
    elif layout == "explicit_config_dir_deep_hidden_selector_subdir":
        (config_dir / ".selector").mkdir(mode=0o755)
        selector_dir = config_dir / ".selector" / "nested"
        selector_dir.mkdir(mode=0o755)
    elif layout == "explicit_config_dir_ordinary_selector_subdir":
        selector_dir = config_dir / "selector_sub"
        selector_dir.mkdir(mode=0o755)
    elif layout == "explicit_config_dir_deep_ordinary_selector_subdir":
        (config_dir / "selector_sub").mkdir(mode=0o755)
        selector_dir = config_dir / "selector_sub" / "nested"
        selector_dir.mkdir(mode=0o755)
    else:
        selector_dir = tmp_path / "etc-selector"
        selector_dir.mkdir(mode=0o755)

    if layout == "explicit_binding_in_config_dir":
        binding_dir = config_dir
    elif layout == "explicit_binding_in_config_subdir":
        binding_dir = config_dir / "ctx_sub"
        binding_dir.mkdir(mode=0o755)
    elif layout == "explicit_binding_in_selector_subdir":
        binding_dir = selector_dir / "ctx_sub"
        binding_dir.mkdir(mode=0o755)
    else:
        binding_dir = machinery_dir

    binding = binding_dir / ("explicit-host.v1.json" if explicit_binding else "host.v1.json")
    selector = selector_dir / "fleet-selector.yaml"
    cfg_file = config_dir / "review_budget_policy.yaml"

    # Unvalidated host siblings that MUST all be absent inside the sandbox (for EVERY projected directory).
    absent_paths: list[Path] = []
    if binding_dir != config_dir:
        binding_sibling = binding_dir / "placement.v1.json"
        binding_sibling.write_bytes(b'{"placement":1}\n')
        binding_link = binding_dir / "placement.link"
        binding_link.symlink_to("placement.v1.json")
        absent_paths.extend([binding_sibling, binding_link])
    binding_staged = binding_dir / f".{binding.name}.staged"
    binding_staged.write_bytes(b"staged-binding\n")
    absent_paths.append(binding_staged)

    cfg_staged = config_dir / ".review_budget_policy.yaml.staged"
    cfg_staged.write_bytes(b"default_review_rounds: 2\n")
    cfg_staged.chmod(0o664)
    cfg_hidden = config_dir / ".unvalidated-sibling"
    cfg_hidden.write_bytes(b"unchecked-in-config\n")
    absent_paths.extend([cfg_staged, cfg_hidden])

    sel_staged = selector_dir / ".fleet-selector.yaml.staged"
    sel_staged.write_bytes(b"staged-selector\n")
    absent_paths.append(sel_staged)
    if selector_dir != config_dir:
        sel_unchecked = selector_dir / "unchecked-sibling.yaml"
        sel_unchecked.write_bytes(b"unchecked-selector-sibling\n")
        sel_link = selector_dir / "unchecked.link"
        sel_link.symlink_to("unchecked-sibling.yaml")
        absent_paths.extend([sel_unchecked, sel_link])
    if layout == "explicit_config_dir_deep_hidden_selector_subdir":
        mid_sibling = config_dir / ".selector" / "mid-unchecked.yaml"
        mid_sibling.write_bytes(b"mid-unchecked\n")
        absent_paths.append(mid_sibling)
    if layout == "explicit_config_dir_deep_ordinary_selector_subdir":
        mid_sibling = config_dir / "selector_sub" / "mid-unchecked.yaml"
        mid_sibling.write_bytes(b"mid-unchecked\n")
        absent_paths.append(mid_sibling)

    # Also assert post-replace staged artifacts stay absent in EVERY projected directory.
    post_replace_staged = [
        binding_dir / f".{binding.name}.post-replace-staged",
        config_dir / ".review_budget_policy.yaml.post-replace-staged",
        selector_dir / ".fleet-selector.yaml.post-replace-staged",
    ]
    absent_paths.extend(post_replace_staged)

    launch_binding = _binding_payload(tmp_path, state_root, selector, config_dir=config_dir)
    binding.write_bytes(launch_binding)
    binding.chmod(0o644)
    selector.write_bytes(_LAUNCH_SELECTOR)
    selector.chmod(0o444)
    cfg_file.write_bytes(_LAUNCH_CFG)
    cfg_file.chmod(0o444)

    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, _LAUNCH_SELECTOR))
    if explicit_binding:
        # Exercise the real unmocked host_context._read_bytes(override=True) path on disk.
        monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent-default.json")
    else:
        monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
        monkeypatch.setattr(host_context, "default_binding_bytes", lambda: launch_binding)

    proj_env: dict[str, str] = {git_credentials.SELECTOR_ENV: str(selector)}
    if explicit_binding:
        proj_env[host_context.CONTEXT_ENV] = str(binding)
    if explicit_config:
        # Exercise the real unmocked config_layer.loader resolution/trust/read path on disk.
        proj_env[config_layer.CONFIG_DIR_ENV] = str(config_dir)
    else:
        cfg_entries: tuple[tuple[str, bytes], ...] = (("review_budget_policy.yaml", _LAUNCH_CFG),)
        if layout == "selector_in_config_dir":
            cfg_entries = (("fleet-selector.yaml", _LAUNCH_SELECTOR), ("review_budget_policy.yaml", _LAUNCH_CFG))
        monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, cfg_entries))

    argv, descriptors = agy_sandbox._host_projections(proj_env)
    _assert_zero_host_sibling_binds(_mount_ops(argv))

    bwrap = _resolve_fixed_system_executable("bwrap", reject_roots=())
    repo_root = str(Path(agy_sandbox.__file__).resolve().parents[2])
    expected_selector_sha = hashlib.sha256(_LAUNCH_SELECTOR).hexdigest()

    erofs_targets = [
        binding,
        binding.with_name("new-binding"),
        selector,
        selector.with_name("new-selector"),
        cfg_file,
        cfg_file.with_name("new-cfg"),
    ]
    if layout == "explicit_config_dir_deep_ordinary_selector_subdir":
        erofs_targets.append(config_dir / "selector_sub" / "new")

    probe = """\
import errno, json, os, signal, subprocess, sys
from pathlib import Path
signal.alarm(90)
sys.path.insert(0, sys.argv[1])
from lu_machinery import config_layer, host_context
from lu_machinery.common import git_credentials

binding = Path(sys.argv[2])
selector = Path(sys.argv[3])
cfg_file = Path(sys.argv[4])
scratch_fleet = sys.argv[5]
raw_absent = json.loads(sys.argv[6])
assert isinstance(raw_absent, list) and all(isinstance(item, str) for item in raw_absent)
must_be_absent = [Path(item) for item in raw_absent]
raw_erofs = json.loads(sys.argv[7])
assert isinstance(raw_erofs, list) and all(isinstance(item, str) for item in raw_erofs)
erofs_targets = [Path(item) for item in raw_erofs]
if sys.argv[8] == "default":
    host_context.DEFAULT_PATH = binding
else:
    host_context.DEFAULT_PATH = Path(sys.argv[8])

def run_fc(*args, stdin_text=None):
    return subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "from lu_machinery.fleet_comms.cli import main; "
         "raise SystemExit(main(sys.argv[2:]))",
         sys.argv[1], *args],
        input=stdin_text, capture_output=True, text=True, timeout=30, check=False,
    )

def parse_json_object(raw_text):
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}

def snapshot(phase):
    st = os.lstat(binding)
    rdonly = bool(os.statvfs(binding).f_flag & os.ST_RDONLY)
    raw = host_context._read_bytes(binding, override=True).decode()
    ctx = host_context.load_host_context(role="state")
    sel_state = git_credentials.load_selector()
    cfg_res = config_layer.load_config("review_budget_policy.yaml")
    # Default-root pending resolves state_root directly from LU_HOST_CONTEXT.
    pend_default = run_fc("deliveries", "pending", "--recipient", "claude-cto")
    # Full publish -> pending -> claim -> receive -> ack against scratch store.
    pub = run_fc(
        "channel", "publish", "cto", "-", "--root", scratch_fleet,
        "--sender", "claude-cto", "--source", "cto", "--recipient", "claude-cto",
        "--idempotency-key", f"msg-{phase}",
        stdin_text=f"body-{phase}\\n",
    )
    pend_scratch = run_fc("deliveries", "pending", "--root", scratch_fleet, "--recipient", "claude-cto")
    claim = run_fc("deliveries", "claim", "--root", scratch_fleet, "--recipient", "claude-cto", "--worker-id", "claude-cto")
    claim_data = parse_json_object(claim.stdout) if claim.returncode == 0 else {}
    recv = run_fc("deliveries", "receive", "--root", scratch_fleet, "--recipient", "claude-cto", "--worker-id", "claude-cto")
    recv_data = parse_json_object(recv.stdout) if recv.returncode == 0 else {}
    raw_delivery = recv_data.get("delivery")
    delivery = raw_delivery if isinstance(raw_delivery, dict) else {}
    ack = run_fc(
        "deliveries", "ack", str(delivery.get("delivery_id", "")),
        "--root", scratch_fleet, "--worker-id", "claude-cto",
        "--fence-token", str(delivery.get("fence_token", "")),
    ) if delivery else None
    present = [str(p) for p in must_be_absent if p.exists() or p.is_symlink()]
    return {
        "dev_ino": [st.st_dev, st.st_ino],
        "uid_ok": st.st_uid == os.geteuid(),
        "rdonly": rdonly,
        "agy_projected": host_context.agy_projected_host_binding(os.environ),
        "raw": raw,
        "state_root": str(ctx.state_root),
        "sel_machinery": sel_state.value_for("machinery"),
        "sel_infra": sel_state.value_for("infra-private"),
        "sel_digest": sel_state.digest,
        "cfg_rounds": cfg_res.data["default_review_rounds"],
        "cfg_window": cfg_res.data["recent_review_window_days"],
        "cfg_source": cfg_res.sources.get("default_review_rounds"),
        "cfg_override_path": str(cfg_res.override_path),
        "pend_default_rc": pend_default.returncode,
        "pend_default_out": pend_default.stdout.strip(),
        "pub_rc": pub.returncode,
        "pub_err": pub.stderr.strip(),
        "pend_scratch_rc": pend_scratch.returncode,
        "pend_scratch_out": pend_scratch.stdout.strip(),
        "claim_rc": claim.returncode,
        "claim_id": claim_data.get("delivery_id"),
        "claim_fence": claim_data.get("fence_token"),
        "recv_rc": recv.returncode,
        "recv_id": delivery.get("delivery_id"),
        "recv_fence": delivery.get("fence_token"),
        "recv_body": delivery.get("body", "").strip() if isinstance(delivery.get("body"), str) else "",
        "ack_rc": ack.returncode if ack is not None else -1,
        "ack_out": ack.stdout.strip() if ack is not None else "",
        "unexpected_present": present,
    }

before = snapshot("before")
print("READY", flush=True)
if sys.stdin.readline().strip() != "GO":
    raise SystemExit(9)
after = snapshot("after")
erofs = []
for target in erofs_targets:
    try:
        open(target, "w")
    except OSError as exc:
        erofs.append(errno.errorcode[exc.errno])
    else:
        erofs.append("OPENED")
print(json.dumps({"before": before, "after": after, "erofs": erofs}))
"""

    child_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        git_credentials.SELECTOR_ENV: str(selector),
    }
    if explicit_binding:
        child_env[host_context.CONTEXT_ENV] = str(binding)
    if explicit_config:
        child_env[config_layer.CONFIG_DIR_ENV] = str(config_dir)

    default_path_arg = str(tmp_path / "absent-default.json") if explicit_binding else "default"
    proc = subprocess.Popen(
        [
            str(bwrap), "--dev-bind", "/", "/", *argv,
            "--unshare-pid", "--proc", "/proc", "--die-with-parent",
            "--", sys.executable, "-I", "-c", probe, repo_root,
            str(binding), str(selector), str(cfg_file), str(scratch_fleet),
            json.dumps([str(p) for p in absent_paths]),
            json.dumps([str(p) for p in erofs_targets]),
            default_path_arg,
        ],
        env=child_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=descriptors,
    )
    try:
        for fd in descriptors:
            os.close(fd)
        descriptors.clear()
        assert proc.stdout is not None and proc.stdin is not None
        ready = _read_line_bounded(proc.stdout, timeout_s=30).strip()
        if ready != "READY":
            stderr_text = _abort_and_collect_stderr(proc, timeout_s=10)
            pytest.fail(f"unexpected sandbox handshake {ready!r}: {stderr_text}")

        # Atomically replace EVERY projected host file — including separate explicit LU_HOST_CONTEXT —
        # with distinguishable, group-writable (0664) different content, and leave unvalidated staged
        # siblings behind on the host. Inside the sandbox, exact launch bytes and dev/ino must persist.
        replacement_binding = b'{"schema":"machinery.host.v1","marker":"replaced-on-host"}\n'
        for target, replacement_bytes, leftover_staged in (
            (binding, replacement_binding, post_replace_staged[0]),
            (cfg_file, _REPLACED_CFG, post_replace_staged[1]),
            (selector, _REPLACED_SELECTOR, post_replace_staged[2]),
        ):
            staged = target.with_name(f".{target.name}.next")
            staged.write_bytes(replacement_bytes)
            staged.chmod(0o664)
            os.replace(staged, target)
            leftover_staged.write_bytes(b"post-replace-unvalidated-sibling\n")
            leftover_staged.chmod(0o664)

        proc.stdin.write(b"GO\n")
        proc.stdin.flush()
        proc.stdin.close()
        out_bytes, err_bytes = proc.communicate(timeout=60)
    finally:
        for fd in descriptors:
            os.close(fd)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    assert proc.returncode == 0, err_bytes.decode("utf-8", errors="replace")
    result = json.loads(out_bytes.decode("utf-8"))
    assert isinstance(result, dict)
    for phase in ("before", "after"):
        snap = result[phase]
        assert isinstance(snap, dict)
        assert snap["uid_ok"] is True
        assert snap["rdonly"] is True
        assert snap["agy_projected"] is (not explicit_binding)
        assert snap["raw"] == launch_binding.decode("utf-8")
        assert snap["state_root"] == str(state_root)
        assert snap["sel_machinery"] == "agentic-machinery/machinery"
        assert snap["sel_infra"] == "agentic-machinery/machinery-infra"
        assert snap["sel_digest"] == expected_selector_sha
        assert snap["cfg_rounds"] == 5
        assert snap["cfg_window"] == 19
        assert snap["cfg_source"] == "override:review_budget_policy.yaml"
        assert snap["cfg_override_path"] == str(cfg_file)
        assert snap["pend_default_rc"] == 0, snap["pend_default_out"]
        pend_default_data = json.loads(snap["pend_default_out"])
        assert isinstance(pend_default_data, dict) and pend_default_data["count"] == 0
        assert snap["pub_rc"] == 0, snap["pub_err"]
        assert snap["pend_scratch_rc"] == 0, snap["pend_scratch_out"]
        pend_scratch_data = json.loads(snap["pend_scratch_out"])
        assert isinstance(pend_scratch_data, dict) and pend_scratch_data["count"] == 1
        assert snap["claim_rc"] == 0
        assert snap["claim_id"]
        assert snap["claim_fence"] == 1
        assert snap["recv_rc"] == 0
        assert snap["recv_id"] == snap["claim_id"]
        assert snap["recv_fence"] == snap["claim_fence"]
        assert snap["recv_body"] == f"body-{phase}"
        assert snap["ack_rc"] == 0, snap["ack_out"]
        ack_data = json.loads(snap["ack_out"])
        assert isinstance(ack_data, dict) and ack_data["state"] == "acknowledged"
        assert snap["unexpected_present"] == []
    assert result["before"]["dev_ino"] == result["after"]["dev_ino"]
    assert result["erofs"] == ["EROFS"] * len(erofs_targets)


def _stat_with(st: os.stat_result, *, uid: int | None = None, mode: int | None = None) -> os.stat_result:
    """Clone ``os.stat_result`` with overridden ``st_uid`` and/or ``st_mode``."""
    return os.stat_result((
        st.st_mode if mode is None else mode,
        st.st_ino,
        st.st_dev,
        st.st_nlink,
        st.st_uid if uid is None else uid,
        st.st_gid,
        st.st_size,
        st.st_atime,
        st.st_mtime,
        st.st_ctime,
    ))


def _install_stat_simulator(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[tuple[int, int], tuple[int | None, int | None]],
) -> None:
    """Simulate kernel ``st_uid`` / ``st_mode`` per ``(st_dev, st_ino)`` across real readers.

    Exercises real ``host_context._read_bytes``, ``config_layer.loader``, and
    ``git_credentials.trusted_selector_bytes`` without stubbing their validation logic.
    """
    real_lstat = os.lstat
    real_fstat = os.fstat
    real_stat = os.stat
    real_access = os.access

    def _rewrite(st: os.stat_result) -> os.stat_result:
        spec = overrides.get((st.st_dev, st.st_ino))
        if spec is None:
            return st
        return _stat_with(st, uid=spec[0], mode=spec[1])

    def sim_lstat(path, *, dir_fd=None):
        st = real_lstat(path) if dir_fd is None else real_lstat(path, dir_fd=dir_fd)
        return _rewrite(st)

    def sim_fstat(fd):
        return _rewrite(real_fstat(fd))

    def sim_stat(path, *, dir_fd=None, follow_symlinks=True):
        if dir_fd is None:
            st = real_stat(path, follow_symlinks=follow_symlinks)
        else:
            st = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        return _rewrite(st)

    def sim_access(path, mode, *, dir_fd=None, effective_ids=False, follow_symlinks=True):
        if mode == os.W_OK:
            try:
                st = real_stat(path, follow_symlinks=follow_symlinks) if dir_fd is None else real_stat(
                    path, dir_fd=dir_fd, follow_symlinks=follow_symlinks
                )
            except OSError:
                return False
            spec = overrides.get((st.st_dev, st.st_ino))
            if spec is not None and spec[0] is not None and spec[0] != os.geteuid():
                eff_mode = st.st_mode if spec[1] is None else spec[1]
                return bool(eff_mode & 0o002)
        return real_access(path, mode, dir_fd=dir_fd, effective_ids=effective_ids, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "lstat", sim_lstat)
    monkeypatch.setattr(os, "fstat", sim_fstat)
    monkeypatch.setattr(os, "stat", sim_stat)
    monkeypatch.setattr(os, "access", sim_access)


def _root_ancestor_overrides(path: Path) -> dict[tuple[int, int], tuple[int | None, int | None]]:
    """Mark every ancestor directory of ``path`` as simulated root-owned and non-group/world-writable."""
    overrides: dict[tuple[int, int], tuple[int | None, int | None]] = {}
    for ancestor in path.parents:
        try:
            st = os.lstat(ancestor)
        except OSError:
            continue
        overrides[(st.st_dev, st.st_ino)] = (0, st.st_mode & ~0o022)
    return overrides


def _owner_uid(ownership: str) -> int:
    if ownership == "root":
        return 0
    if ownership == "service_user":
        return os.geteuid()
    if ownership == "other":
        return 65534 if os.geteuid() != 65534 else 65533
    raise AssertionError(f"unknown ownership {ownership!r}")


_SOURCE_OWNERSHIP_TYPE_CASES: list[tuple[str, str, str, str, str | None]] = [
    # Default host binding (host_context.DEFAULT_PATH, LU_HOST_CONTEXT unset)
    ("default_binding", "root", "regular", "projected", None),
    ("default_binding", "service_user", "regular", "refused", "host_binding_unprojectable: untrusted_context"),
    ("default_binding", "other", "regular", "refused", "host_binding_unprojectable: untrusted_context"),
    ("default_binding", "root", "regular_writable", "refused", "host_binding_unprojectable: untrusted_context"),
    ("default_binding", "root", "untrusted_ancestor", "refused", "host_binding_unprojectable: untrusted_context"),
    ("default_binding", "root", "directory", "refused", "host_binding_unprojectable: (?:unreadable_context|untrusted_context)"),
    ("default_binding", "root", "symlink", "refused", "host_binding_unprojectable: unreadable_context"),
    ("default_binding", "root", "fifo", "refused", "host_binding_unprojectable: untrusted_context"),
    ("default_binding", "root", "missing", "noop", None),
    # Explicit host binding (LU_HOST_CONTEXT set) — BOTH root and service_user project read-only (R2 F2)
    ("explicit_binding", "root", "regular", "projected", None),
    ("explicit_binding", "service_user", "regular", "projected", None),
    ("explicit_binding", "service_user", "sandbox_state", "projected", None),
    ("explicit_binding", "root", "sandbox_state", "projected", None),
    ("explicit_binding", "other", "regular", "refused", "host_binding_unprojectable: untrusted_context"),
    ("explicit_binding", "service_user", "regular_writable", "refused", "host_binding_unprojectable: untrusted_context"),
    ("explicit_binding", "root", "regular_writable", "refused", "host_binding_unprojectable: untrusted_context"),
    ("explicit_binding", "service_user", "invalid_schema", "refused", "host_binding_unprojectable: invalid_schema"),
    ("explicit_binding", "service_user", "directory", "refused", "host_binding_unprojectable: (?:unreadable_context|untrusted_context)"),
    ("explicit_binding", "service_user", "symlink", "refused", "host_binding_unprojectable: unreadable_context"),
    ("explicit_binding", "service_user", "symlink_ancestor", "refused", "host_binding_unprojectable: symlink_ancestor"),
    ("explicit_binding", "root", "symlink_ancestor", "refused", "host_binding_unprojectable: symlink_ancestor"),
    ("explicit_binding", "service_user", "fifo", "refused", "host_binding_unprojectable: untrusted_context"),
    ("explicit_binding", "service_user", "missing", "refused", "host_binding_unprojectable: missing_context"),
    # Fleet selector (LU_FLEET_REPO_SELECTOR_FILE)
    ("selector", "root", "regular", "projected", None),
    ("selector", "service_user", "regular", "refused", "fleet_selector_unprojectable"),
    ("selector", "service_user", "ro_mount", "projected", None),
    ("selector", "other", "regular", "refused", "fleet_selector_unprojectable"),
    ("selector", "root", "regular_writable", "refused", "fleet_selector_unprojectable"),
    ("selector", "root", "directory", "refused", "fleet_selector_unprojectable"),
    ("selector", "root", "symlink", "refused", "fleet_selector_unprojectable"),
    ("selector", "root", "symlink_ancestor", "refused", "fleet_selector_unprojectable"),
    ("selector", "root", "fifo", "refused", "fleet_selector_unprojectable"),
    ("selector", "root", "missing", "refused", "fleet_selector_unprojectable"),
    # Default config override dir (implicit DEFAULT_CONFIG_DIR)
    ("default_config", "root", "directory", "projected", None),
    ("default_config", "root", "empty_directory", "projected", None),
    ("default_config", "service_user", "directory", "refused", "config_override_unprojectable: untrusted_config_dir"),
    ("default_config", "other", "directory", "refused", "config_override_unprojectable: untrusted_config_dir"),
    ("default_config", "root", "file_owned_by_user", "refused", "config_override_unprojectable: untrusted_override_file"),
    ("default_config", "root", "file_owned_by_other", "refused", "config_override_unprojectable: untrusted_override_file"),
    ("default_config", "root", "file_instead_of_dir", "refused", "config_override_unprojectable: (?:unreadable_config_dir|symlink_config_dir)"),
    ("default_config", "root", "symlink_dir", "refused", "config_override_unprojectable: symlink_config_dir"),
    ("default_config", "root", "symlink_entry", "refused", "config_override_unprojectable: symlink_override_file"),
    ("default_config", "root", "unrelated_subdir", "refused", "config_override_unprojectable: (?:non_regular_override_file|unreadable_override_file)"),
    ("default_config", "root", "fifo_entry", "refused", "config_override_unprojectable: non_regular_override_file"),
    ("default_config", "root", "missing", "noop", None),
    # Explicit config override dir (LU_CONFIG_DIR)
    ("explicit_config", "root", "directory", "projected", None),
    ("explicit_config", "service_user", "directory", "projected", None),
    ("explicit_config", "service_user", "empty_directory", "projected", None),
    ("explicit_config", "other", "directory", "refused", "config_override_unprojectable: untrusted_config_dir"),
    ("explicit_config", "service_user", "file_owned_by_other", "refused", "config_override_unprojectable: untrusted_override_file"),
    ("explicit_config", "service_user", "dir_writable", "refused", "config_override_unprojectable: untrusted_config_dir"),
    ("explicit_config", "service_user", "file_writable", "refused", "config_override_unprojectable: untrusted_override_file"),
    ("explicit_config", "service_user", "file_instead_of_dir", "refused", "config_override_unprojectable: (?:unreadable_config_dir|symlink_config_dir)"),
    ("explicit_config", "service_user", "symlink_dir", "refused", "config_override_unprojectable: symlink_config_dir"),
    ("explicit_config", "service_user", "symlink_ancestor", "refused", "config_override_unprojectable: symlink_config_dir"),
    ("explicit_config", "service_user", "symlink_entry", "refused", "config_override_unprojectable: symlink_override_file"),
    ("explicit_config", "service_user", "unrelated_subdir", "refused", "config_override_unprojectable: (?:non_regular_override_file|unreadable_override_file)"),
    ("explicit_config", "service_user", "fifo_entry", "refused", "config_override_unprojectable: non_regular_override_file"),
    ("explicit_config", "service_user", "missing", "refused", "config_override_unprojectable: missing_config_dir"),
]


@pytest.mark.parametrize(
    ("source", "ownership", "entry_kind", "expected_outcome", "expected_error"),
    _SOURCE_OWNERSHIP_TYPE_CASES,
    ids=[f"{s}-{o}-{k}" for s, o, k, _, _ in _SOURCE_OWNERSHIP_TYPE_CASES],
)
def test_projection_source_ownership_and_type_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    ownership: str,
    entry_kind: str,
    expected_outcome: str,
    expected_error: str | None,
) -> None:
    """Defect class (CLASS-FIRST input space): any cell in (source x ownership x entry type) either
    fails open on an untrusted owner/mode/file-type/symlink, or fails to project a valid cell onto a
    private read-only tmpfs without host siblings (e.g. separate service-user-owned LU_HOST_CONTEXT, R2 F2)."""
    if os.geteuid() == 0 and ownership == "service_user":
        pytest.skip("service_user ownership differs from root only under non-root euid")

    uid = _owner_uid(ownership)
    absent_default = tmp_path / "absent" / "host.v1.json"
    monkeypatch.setattr(host_context, "DEFAULT_PATH", absent_default)
    env: dict[str, str] = {}
    overrides: dict[tuple[int, int], tuple[int | None, int | None]] = {}
    expected_tmpfs_dir: Path | None = None
    expected_bound_files: dict[Path, bytes] = {}
    chmod_restore: list[Path] = []

    if source in ("default_binding", "explicit_binding"):
        base_dir = tmp_path / "binding-dir"
        base_dir.mkdir(mode=0o755)
        (base_dir / "host-sibling.json").write_bytes(b"sibling\n")
        (base_dir / ".host.v1.json.staged").write_bytes(b"staged\n")
        target = base_dir / "host.v1.json"
        if entry_kind == "sandbox_state":
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            payload = json.dumps({
                "schema": host_context._SANDBOX_STATE_SCHEMA,
                "state_root": str(state_dir),
            }).encode("utf-8")
        elif entry_kind == "invalid_schema":
            payload = b'{"schema":"unknown.v1"}\n'
        else:
            payload = b'{"schema":"machinery.host.v1","marker":"matrix"}\n'

        if entry_kind == "directory":
            target.mkdir(mode=0o755)
        elif entry_kind == "symlink":
            real_f = base_dir / "real.json"
            real_f.write_bytes(payload)
            real_f.chmod(0o644)
            target.symlink_to(real_f)
        elif entry_kind == "symlink_ancestor":
            target.write_bytes(payload)
            target.chmod(0o644)
            link_dir = tmp_path / "binding-link"
            link_dir.symlink_to(base_dir)
            target = link_dir / "host.v1.json"
        elif entry_kind == "fifo":
            os.mkfifo(target, 0o644)
        elif entry_kind != "missing":
            target.write_bytes(payload)
            target.chmod(0o664 if entry_kind == "regular_writable" else 0o644)

        if source == "default_binding":
            monkeypatch.setattr(host_context, "DEFAULT_PATH", target)
            if entry_kind != "untrusted_ancestor":
                overrides.update(_root_ancestor_overrides(target))
        else:
            env[host_context.CONTEXT_ENV] = str(target)

        if target.exists() or target.is_symlink():
            st = os.lstat(target)
            overrides[(st.st_dev, st.st_ino)] = (uid, None)
            if entry_kind == "symlink_ancestor":
                real_st = os.lstat(base_dir / "host.v1.json")
                overrides[(real_st.st_dev, real_st.st_ino)] = (uid, None)

        expected_tmpfs_dir = base_dir
        expected_bound_files = {target: payload}

    elif source == "selector":
        sel_dir = tmp_path / "selector-dir"
        sel_dir.mkdir(mode=0o755)
        (sel_dir / "sibling.yaml").write_bytes(b"sibling\n")
        sel = sel_dir / "selector.yaml"
        if entry_kind == "directory":
            sel.mkdir(mode=0o755)
        elif entry_kind == "symlink":
            real_s = sel_dir / "real.yaml"
            real_s.write_bytes(_LAUNCH_SELECTOR)
            real_s.chmod(0o444)
            sel.symlink_to(real_s)
        elif entry_kind == "symlink_ancestor":
            sel.write_bytes(_LAUNCH_SELECTOR)
            sel.chmod(0o444)
            link_dir = tmp_path / "selector-link"
            link_dir.symlink_to(sel_dir)
            sel = link_dir / "selector.yaml"
        elif entry_kind == "fifo":
            os.mkfifo(sel, 0o444)
        elif entry_kind != "missing":
            sel.write_bytes(_LAUNCH_SELECTOR)
            sel.chmod(0o664 if entry_kind == "regular_writable" else 0o444)

        env[git_credentials.SELECTOR_ENV] = str(sel)
        overrides.update(_root_ancestor_overrides(sel_dir / "selector.yaml"))
        if ownership == "service_user":
            sel_dir.chmod(0o555)
            chmod_restore.append(sel_dir)
            dir_st = os.lstat(sel_dir)
            overrides[(dir_st.st_dev, dir_st.st_ino)] = (uid, 0o040555)
            if entry_kind == "ro_mount":
                monkeypatch.setattr(git_credentials, "_is_readonly_mount", lambda _fd: True)
        if sel.exists() or sel.is_symlink():
            st = os.lstat(sel)
            overrides[(st.st_dev, st.st_ino)] = (uid, None)

        expected_tmpfs_dir = sel_dir
        expected_bound_files = {sel: _LAUNCH_SELECTOR}

    elif source in ("default_config", "explicit_config"):
        parent_dir = tmp_path / "etc-parent"
        parent_dir.mkdir(mode=0o755)
        cfg_dir = parent_dir / "config"
        if source == "default_config":
            monkeypatch.setattr(host_context, "DEFAULT_PATH", parent_dir / "host.v1.json")

        cfg_file = cfg_dir / "review_budget_policy.yaml"
        if entry_kind == "file_instead_of_dir":
            cfg_dir.write_bytes(b"not-a-dir\n")
            cfg_dir.chmod(0o644)
        elif entry_kind == "symlink_dir":
            real_cfg = tmp_path / "real-cfg"
            real_cfg.mkdir(mode=0o755)
            cfg_dir.symlink_to(real_cfg)
        elif entry_kind == "symlink_ancestor":
            real_parent = tmp_path / "real-parent"
            (real_parent / "config").mkdir(parents=True, mode=0o755)
            link_parent = tmp_path / "link-parent"
            link_parent.symlink_to(real_parent)
            cfg_dir = link_parent / "config"
        elif entry_kind != "missing":
            cfg_dir.mkdir(mode=0o775 if entry_kind == "dir_writable" else 0o755)
            if entry_kind == "dir_writable":
                cfg_dir.chmod(0o775)
            (cfg_dir / ".staged-sibling").write_bytes(b"staged\n")
            if entry_kind != "empty_directory":
                cfg_file.write_bytes(_LAUNCH_CFG)
                cfg_file.chmod(0o664 if entry_kind == "file_writable" else 0o644)
            if entry_kind == "symlink_entry":
                (cfg_dir / "bad-link.yaml").symlink_to(cfg_file)
            elif entry_kind == "unrelated_subdir":
                (cfg_dir / "extra_sub").mkdir(mode=0o755)
            elif entry_kind == "fifo_entry":
                os.mkfifo(cfg_dir / "pipe.yaml", 0o644)

        if source == "explicit_config":
            env[config_layer.CONFIG_DIR_ENV] = str(cfg_dir)
        else:
            overrides.update(_root_ancestor_overrides(cfg_dir))

        if cfg_dir.exists() or cfg_dir.is_symlink():
            dir_st = os.lstat(cfg_dir)
            overrides[(dir_st.st_dev, dir_st.st_ino)] = (uid, None)
        if cfg_file.exists():
            file_uid = uid
            if entry_kind == "file_owned_by_user":
                file_uid = os.geteuid()
            elif entry_kind == "file_owned_by_other":
                file_uid = _owner_uid("other")
            f_st = os.lstat(cfg_file)
            overrides[(f_st.st_dev, f_st.st_ino)] = (file_uid, None)

        expected_tmpfs_dir = cfg_dir
        expected_bound_files = {} if entry_kind == "empty_directory" else {cfg_file: _LAUNCH_CFG}

    _install_stat_simulator(monkeypatch, overrides)

    try:
        if expected_outcome == "refused":
            assert expected_error is not None
            with pytest.raises(agy_sandbox.Refused, match=expected_error):
                agy_sandbox._host_projections(env)
            return

        argv, descriptors = agy_sandbox._host_projections(env)
        try:
            if expected_outcome == "noop":
                assert argv == []
                assert descriptors == []
                return
            assert expected_outcome == "projected"
            assert expected_tmpfs_dir is not None
            ops = _mount_ops(argv)
            _assert_zero_host_sibling_binds(ops)
            assert [op[1] for op in ops if op[0] == "--tmpfs"] == [str(expected_tmpfs_dir)]
            assert [op[1] for op in ops if op[0] == "--remount-ro"] == [str(expected_tmpfs_dir)]
            bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
            assert set(bind_data) == {str(path) for path in expected_bound_files}
            for path, expected_bytes in expected_bound_files.items():
                assert os.pread(bind_data[str(path)], 65536, 0) == expected_bytes
        finally:
            for fd in descriptors:
                os.close(fd)
    finally:
        for path in chmod_restore:
            if path.exists():
                path.chmod(0o755)


_LOCATION_CASES: list[tuple[str, str, str | None]] = [
    ("separate_default", "projected", None),
    ("separate_explicit_binding_user", "projected", None),
    ("separate_explicit_binding_root", "projected", None),
    ("separate_explicit_config", "projected", None),
    ("selector_beside_default_binding", "projected", None),
    ("selector_beside_explicit_binding", "projected", None),
    ("selector_in_default_config", "projected", None),
    ("selector_in_explicit_config", "projected", None),
    ("explicit_binding_in_explicit_config", "projected", None),
    ("all_three_colocated_in_explicit_config", "projected", None),
    ("default_binding_in_default_config", "refused", "config_override_unprojectable: invalid_config_dir"),
    ("default_binding_in_explicit_config", "refused", "config_override_unprojectable: invalid_config_dir"),
    ("default_binding_nested_in_config", "refused", "config_override_unprojectable: invalid_config_dir"),
    ("config_below_default_binding_1level", "projected", None),
    ("config_below_default_binding_2levels", "projected", None),
    ("config_below_explicit_binding_2levels", "projected", None),
    ("selector_hidden_subdir_default_config", "projected", None),
    ("selector_deep_hidden_subdir_default_config", "projected", None),
    ("selector_hidden_subdir_explicit_config", "projected", None),
    ("selector_ordinary_subdir_explicit_config", "projected", None),
    ("selector_deep_ordinary_subdir_explicit_config", "projected", None),
    ("selector_ordinary_subdir_default_config", "refused", "config_override_unprojectable: non_regular_override_file"),
    ("explicit_binding_hidden_subdir_explicit_config", "projected", None),
    ("explicit_binding_ordinary_subdir_explicit_config", "projected", None),
    ("explicit_binding_deep_subdir_explicit_config", "projected", None),
    ("selector_below_binding_dir", "projected", None),
    ("explicit_binding_below_selector_dir", "projected", None),
    ("config_below_selector_dir", "projected", None),
    ("collision_default_binding_eq_selector", "refused", "host_binding_unprojectable: path_collision"),
    ("collision_explicit_binding_eq_selector", "refused", "host_binding_unprojectable: path_collision"),
    ("conflict_explicit_config_vs_default_binding", "refused", "config_override_unprojectable: config_dir_conflict"),
    ("conflict_explicit_config_vs_explicit_binding", "refused", "config_override_unprojectable: config_dir_conflict"),
    ("collision_file_vs_descendant_dir", "refused", "config_override_unprojectable: overlay_conflict"),
    ("unoverlayable_system_root_binding", "refused", "host_binding_unprojectable: invalid_parent"),
    ("unoverlayable_system_root_selector", "refused", "fleet_selector_unprojectable"),
    ("unoverlayable_system_root_config", "refused", "config_override_unprojectable: invalid_config_dir"),
    ("unoverlayable_proc_subtree", "refused", "fleet_selector_unprojectable"),
]


@pytest.mark.parametrize(
    ("case_id", "expected_outcome", "expected_error"),
    _LOCATION_CASES,
    ids=[case_id for case_id, _, _ in _LOCATION_CASES],
)
def test_projection_location_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    expected_outcome: str,
    expected_error: str | None,
) -> None:
    """Defect class (CLASS-FIRST location matrix): supported co-located/nested/separate layouts refused
    or mis-ordered around ``--dir`` / ``--remount-ro``, or colliding/conflicting/system-root layouts
    accepted instead of refused fail-closed."""
    binding_dir = tmp_path / "etc-machinery"
    binding_dir.mkdir(mode=0o755)
    selector_dir = tmp_path / "etc-selector"
    selector_dir.mkdir(mode=0o755)
    config_dir: Path | None = tmp_path / "explicit-config"
    assert config_dir is not None
    config_dir.mkdir(mode=0o755)

    explicit_binding = False
    explicit_config = True
    root_explicit_binding = False
    binding_name = "host.v1.json"
    selector_name = "fleet-selector.yaml"
    binding_declared_cfg: Path | None = None
    extra_config_entries: tuple[tuple[str, bytes], ...] = (("review_budget_policy.yaml", _LAUNCH_CFG),)

    if case_id == "separate_default":
        explicit_config = False
        config_dir = tmp_path / "implicit-config"
        config_dir.mkdir(mode=0o755)
    elif case_id == "separate_explicit_binding_user":
        explicit_binding = True
    elif case_id == "separate_explicit_binding_root":
        explicit_binding = True
        root_explicit_binding = True
    elif case_id == "separate_explicit_config":
        explicit_config = True
    elif case_id == "selector_beside_default_binding":
        selector_dir = binding_dir
        explicit_config = False
        config_dir = None
    elif case_id == "selector_beside_explicit_binding":
        explicit_binding = True
        selector_dir = binding_dir
        config_dir = None
    elif case_id == "selector_in_default_config":
        explicit_config = False
        config_dir = binding_dir / "config"
        config_dir.mkdir(mode=0o755)
        selector_dir = config_dir
    elif case_id == "selector_in_explicit_config":
        selector_dir = config_dir
    elif case_id == "explicit_binding_in_explicit_config":
        explicit_binding = True
        binding_dir = config_dir
        binding_name = "explicit-host.v1.json"
    elif case_id == "all_three_colocated_in_explicit_config":
        explicit_binding = True
        binding_dir = config_dir
        selector_dir = config_dir
        binding_name = "explicit-host.v1.json"
    elif case_id == "default_binding_in_default_config":
        explicit_config = False
        config_dir = binding_dir
    elif case_id == "default_binding_in_explicit_config":
        config_dir = binding_dir
    elif case_id == "default_binding_nested_in_config":
        explicit_config = False
        binding_dir = config_dir / ".nested"
        binding_dir.mkdir(mode=0o755)
    elif case_id == "config_below_default_binding_1level":
        explicit_config = False
        config_dir = binding_dir / "config"
        config_dir.mkdir(mode=0o755)
    elif case_id == "config_below_default_binding_2levels":
        explicit_config = False
        config_dir = binding_dir / "sub" / "config"
        config_dir.mkdir(parents=True, mode=0o755)
    elif case_id == "config_below_explicit_binding_2levels":
        explicit_binding = True
        config_dir = binding_dir / "sub" / "config"
        config_dir.mkdir(parents=True, mode=0o755)
    elif case_id == "selector_hidden_subdir_default_config":
        explicit_config = False
        config_dir = binding_dir / "config"
        config_dir.mkdir(mode=0o755)
        selector_dir = config_dir / ".selector"
        selector_dir.mkdir(mode=0o755)
    elif case_id == "selector_deep_hidden_subdir_default_config":
        explicit_config = False
        config_dir = binding_dir / "config"
        config_dir.mkdir(mode=0o755)
        selector_dir = config_dir / ".selector" / "nested"
        selector_dir.mkdir(parents=True, mode=0o755)
    elif case_id == "selector_hidden_subdir_explicit_config":
        selector_dir = config_dir / ".selector"
        selector_dir.mkdir(mode=0o755)
    elif case_id == "selector_ordinary_subdir_explicit_config":
        selector_dir = config_dir / "selector_sub"
        selector_dir.mkdir(mode=0o755)
    elif case_id == "selector_deep_ordinary_subdir_explicit_config":
        selector_dir = config_dir / "selector_sub" / "nested"
        selector_dir.mkdir(parents=True, mode=0o755)
    elif case_id == "selector_ordinary_subdir_default_config":
        explicit_config = False
        config_dir = binding_dir / "config"
        config_dir.mkdir(mode=0o755)
        selector_dir = config_dir / "selector_sub"
        selector_dir.mkdir(mode=0o755)
    elif case_id == "explicit_binding_hidden_subdir_explicit_config":
        explicit_binding = True
        binding_dir = config_dir / ".ctx"
        binding_dir.mkdir(mode=0o755)
        binding_name = "explicit-host.v1.json"
    elif case_id == "explicit_binding_ordinary_subdir_explicit_config":
        explicit_binding = True
        binding_dir = config_dir / "ctx_sub"
        binding_dir.mkdir(mode=0o755)
        binding_name = "explicit-host.v1.json"
    elif case_id == "explicit_binding_deep_subdir_explicit_config":
        explicit_binding = True
        binding_dir = config_dir / "ctx_sub" / "deep"
        binding_dir.mkdir(parents=True, mode=0o755)
        binding_name = "explicit-host.v1.json"
    elif case_id == "selector_below_binding_dir":
        selector_dir = binding_dir / "sel_sub" / "nested"
        selector_dir.mkdir(parents=True, mode=0o755)
    elif case_id == "explicit_binding_below_selector_dir":
        explicit_binding = True
        binding_dir = selector_dir / "ctx_sub" / "nested"
        binding_dir.mkdir(parents=True, mode=0o755)
    elif case_id == "config_below_selector_dir":
        config_dir = selector_dir / "sub" / "config"
        config_dir.mkdir(parents=True, mode=0o755)
    elif case_id == "collision_default_binding_eq_selector":
        selector_dir = binding_dir
        selector_name = binding_name
        config_dir = None
    elif case_id == "collision_explicit_binding_eq_selector":
        explicit_binding = True
        selector_dir = binding_dir
        selector_name = binding_name
        config_dir = None
    elif case_id == "conflict_explicit_config_vs_default_binding":
        binding_declared_cfg = tmp_path / "other-config"
    elif case_id == "conflict_explicit_config_vs_explicit_binding":
        explicit_binding = True
        binding_declared_cfg = tmp_path / "other-config"
    elif case_id == "collision_file_vs_descendant_dir":
        explicit_config = False
        config_dir = binding_dir / "config"
        config_dir.mkdir(mode=0o755)
        selector_dir = config_dir / ".selector" / "nested"
        selector_dir.mkdir(parents=True, mode=0o755)
        extra_config_entries = ((".selector", b"file-collides-with-subdir"),)
    elif case_id == "unoverlayable_system_root_binding":
        monkeypatch.setattr(host_context, "DEFAULT_PATH", Path("/etc/host.v1.json"))
        monkeypatch.setattr(host_context, "default_binding_bytes", lambda: b'{"schema":"machinery.host.v1"}')
        monkeypatch.setattr(config_layer, "default_override_files", lambda: None)
        with pytest.raises(agy_sandbox.Refused, match=expected_error):
            agy_sandbox._host_projections({})
        return
    elif case_id == "unoverlayable_system_root_selector":
        monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent.json")
        monkeypatch.setattr(config_layer, "default_override_files", lambda: None)
        monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _e: (Path("/tmp/s.yaml"), _LAUNCH_SELECTOR))
        with pytest.raises(agy_sandbox.Refused, match=expected_error):
            agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: "/tmp/s.yaml"})
        return
    elif case_id == "unoverlayable_system_root_config":
        monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent.json")
        monkeypatch.setattr(config_layer, "default_override_files", lambda: (Path("/var/lib"), ()))
        with pytest.raises(agy_sandbox.Refused, match=expected_error):
            agy_sandbox._host_projections({})
        return
    elif case_id == "unoverlayable_proc_subtree":
        monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent.json")
        monkeypatch.setattr(config_layer, "default_override_files", lambda: None)
        monkeypatch.setattr(
            git_credentials,
            "trusted_selector_bytes",
            lambda _e: (Path("/proc/self/selector.yaml"), _LAUNCH_SELECTOR),
        )
        with pytest.raises(agy_sandbox.Refused, match=expected_error):
            agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: "/proc/self/selector.yaml"})
        return

    binding_path = binding_dir / binding_name
    selector_path = selector_dir / selector_name
    payload_dict: dict[str, object] = {"schema": host_context.SCHEMA, "case": case_id}
    if binding_declared_cfg is not None:
        payload_dict["config_dir"] = str(binding_declared_cfg)
    elif config_dir is not None and not case_id.startswith("default_binding_"):
        payload_dict["config_dir"] = str(config_dir)
    binding_bytes = json.dumps(payload_dict, sort_keys=True).encode("utf-8")

    binding_path.write_bytes(binding_bytes)
    binding_path.chmod(0o644)
    if selector_path != binding_path:
        selector_path.write_bytes(_LAUNCH_SELECTOR)
        selector_path.chmod(0o444)
    if config_dir is not None and explicit_config:
        for name, data in extra_config_entries:
            entry_path = config_dir / name
            entry_path.write_bytes(data)
            entry_path.chmod(0o644)

    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _e: (selector_path, _LAUNCH_SELECTOR))
    env: dict[str, str] = {git_credentials.SELECTOR_ENV: str(selector_path)}
    if explicit_binding:
        monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent-default.json")
        env[host_context.CONTEXT_ENV] = str(binding_path)
        if root_explicit_binding:
            st = os.lstat(binding_path)
            _install_stat_simulator(monkeypatch, {(st.st_dev, st.st_ino): (0, None)})
    else:
        monkeypatch.setattr(host_context, "DEFAULT_PATH", binding_path)
        monkeypatch.setattr(host_context, "default_binding_bytes", lambda: binding_bytes)

    if config_dir is not None and explicit_config:
        env[config_layer.CONFIG_DIR_ENV] = str(config_dir)
    elif config_dir is not None:
        monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, extra_config_entries))
    else:
        monkeypatch.setattr(config_layer, "default_override_files", lambda: None)

    if expected_outcome == "refused":
        assert expected_error is not None
        with pytest.raises(agy_sandbox.Refused, match=expected_error):
            agy_sandbox._host_projections(env)
        return

    argv, descriptors = agy_sandbox._host_projections(env)
    try:
        ops = _mount_ops(argv)
        _assert_zero_host_sibling_binds(ops)
        tmpfs_targets = [Path(op[1]) for op in ops if op[0] == "--tmpfs"]
        remount_targets = [Path(op[1]) for op in ops if op[0] == "--remount-ro"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}

        expected_dirs = {binding_dir, selector_dir}
        if config_dir is not None:
            expected_dirs.add(config_dir)
        if case_id.startswith("separate_"):
            assert config_dir is not None
            roots = (binding_dir, selector_dir, config_dir)
            assert len(set(roots)) == 3
            assert all(
                not right.is_relative_to(left)
                for i, left in enumerate(roots)
                for j, right in enumerate(roots)
                if i != j
            )
            assert len(tmpfs_targets) == 3
            assert all(op[0] != "--dir" for op in ops)
        assert set(tmpfs_targets) == expected_dirs
        assert set(remount_targets) == expected_dirs

        # Invariant: every ancestor tmpfs precedes its descendant tmpfs, and every descendant remount-ro
        # precedes its ancestor remount-ro; all mounts precede all remount-ro operations.
        last_mount = max(i for i, op in enumerate(ops) if op[0] in ("--tmpfs", "--dir", "--ro-bind-data"))
        first_remount = min(i for i, op in enumerate(ops) if op[0] == "--remount-ro")
        assert last_mount < first_remount
        for anc in tmpfs_targets:
            for desc in tmpfs_targets:
                if anc != desc and desc.is_relative_to(anc):
                    assert tmpfs_targets.index(anc) < tmpfs_targets.index(desc)
                    assert remount_targets.index(desc) < remount_targets.index(anc)

        assert os.pread(bind_data[str(binding_path)], 65536, 0) == binding_bytes
        assert os.pread(bind_data[str(selector_path)], 65536, 0) == _LAUNCH_SELECTOR
        if config_dir is not None:
            assert os.pread(bind_data[str(config_dir / "review_budget_policy.yaml")], 65536, 0) == _LAUNCH_CFG
    finally:
        for fd in descriptors:
            os.close(fd)


_ACCOUNT_OVERLAP_CASES: list[tuple[str, str | None]] = [
    # Worktree & Git directory overlaps (R2 F4 + full worktree/git class)
    ("separate_root_binding_parent_contains_worktree", "host_projection_overlaps_worktree"),
    ("separate_user_binding_parent_contains_worktree", "host_projection_overlaps_worktree"),
    ("binding_parent_equals_worktree", "host_projection_overlaps_worktree"),
    ("binding_inside_worktree", "host_projection_overlaps_worktree"),
    ("worktree_via_symlink_under_binding_parent", "host_projection_overlaps_worktree"),
    ("binding_parent_contains_cwd_without_worktree_arg", "host_projection_overlaps_worktree"),
    ("binding_parent_contains_add_dir_flag", "host_projection_overlaps_worktree"),
    ("binding_parent_contains_placed_worktree_env", "host_projection_overlaps_worktree"),
    ("binding_parent_contains_linked_worktree_commondir", "host_projection_overlaps_git_dir"),
    ("binding_parent_equals_linked_worktree_gitdir", "host_projection_overlaps_git_dir"),
    ("binding_parent_inside_git_dir", "host_projection_overlaps_git_dir"),
    ("binding_parent_contains_product_root_env", "host_projection_overlaps_worktree"),
    ("binding_parent_contains_binding_repo_root", "host_projection_overlaps_worktree"),
    # State root overlaps
    ("binding_parent_contains_state_root", "host_projection_overlaps_state_root"),
    ("binding_parent_inside_state_root", "host_projection_overlaps_state_root"),
    # Account-home & AGY state target overlaps (mount-order collision with --tmpfs account_home / --bind-fd target)
    ("binding_parent_contains_account_home", "host_projection_overlaps_account_home"),
    ("binding_parent_inside_account_home", "host_projection_overlaps_account_home"),
    ("binding_parent_equals_user_home_masking_agy_target", "host_projection_overlaps_agy_state"),
    ("binding_parent_inside_agy_state_target", "host_projection_overlaps_agy_state"),
    # Runtime paths (canary interpreter, command binary, --log-file, TMPDIR, LU_TASK_SCRATCH)
    ("binding_parent_contains_canary_interpreter", "host_projection_overlaps_runtime"),
    ("binding_parent_contains_command_binary", "host_projection_overlaps_runtime"),
    ("binding_parent_contains_log_file", "host_projection_overlaps_runtime"),
    ("binding_parent_contains_tmpdir", "host_projection_overlaps_runtime"),
    ("binding_parent_contains_task_scratch", "host_projection_overlaps_runtime"),
    # Positive control: disjoint layout succeeds with safe mount order in _account_argv
    ("disjoint_valid_layout_launches_with_safe_mount_order", None),
]


@pytest.mark.parametrize(
    ("case_id", "expected_error"),
    _ACCOUNT_OVERLAP_CASES,
    ids=[case_id for case_id, _ in _ACCOUNT_OVERLAP_CASES],
)
def test_account_projection_overlap_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    expected_error: str | None,
) -> None:
    """Defect class (R2 F4 + invariant (b)): a host-projection tmpfs in ``_account_argv`` masks the
    dispatched worktree, its linked/shared Git dirs, repo roots, state root, account home, AGY state
    target, canary interpreter, command binary, log file, or scratch dirs, or leaks descriptors on
    refusal, or emits unsafe mount order relative to ``--bind-fd`` / ``--tmpfs account_home``."""
    from types import SimpleNamespace

    # Set up a real bound account b home + login so real _account_argv runs end-to-end.
    home_a = tmp_path / "home-a"
    (home_a / ".gemini" / "antigravity-cli").mkdir(parents=True)
    acct_b = home_a / "agy-b"
    acct_b_state = acct_b / ".gemini" / "antigravity-cli"
    acct_b_state.mkdir(parents=True)
    acct_b.chmod(0o700)
    login = acct_b_state / "antigravity-oauth-token"
    login.write_bytes(b"fixture-login-b")
    login.chmod(0o600)
    accounts_file = tmp_path / "agy_accounts.json"
    accounts_file.write_text(
        json.dumps({"schema_version": 1, "accounts": {"b": {"agy_home": str(acct_b)}}}),
        encoding="utf-8",
    )
    accounts_file.chmod(0o600)

    # Set up a real primary repo + linked git worktree structure (no subprocess needed).
    primary_repo = tmp_path / "primary-repo"
    common_git = primary_repo / ".git"
    linked_gitdir = common_git / "worktrees" / "wt1"
    linked_gitdir.mkdir(parents=True)
    (linked_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (linked_gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    deploy_dir = tmp_path / "deploy"
    deploy_dir.mkdir(mode=0o755)
    worktree: Path | None = deploy_dir / "worktree"
    assert worktree is not None
    worktree.mkdir(mode=0o755)
    (worktree / ".git").write_text(f"gitdir: {linked_gitdir}\n", encoding="utf-8")

    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    safe_cwd = tmp_path / "safe-cwd"
    safe_cwd.mkdir(mode=0o755)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(mode=0o755)
    fake_bin_dir = tmp_path / "bin-root"
    fake_bin_dir.mkdir(mode=0o755)
    fake_bin = fake_bin_dir / "agy"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent-default.json")
    monkeypatch.setattr(agy_sandbox, "account_unavailable", lambda: None)

    env: dict[str, str] = {
        "HOME": str(home_a),
        "LU_AGY_ACCOUNTS_FILE": str(accounts_file),
        "PATH": os.environ.get("PATH", os.defpath),
    }
    command: list[str] = [str(fake_bin), "--log-file", str(log_dir / "task.log")]
    cwd: Path = safe_cwd
    binding_dir = tmp_path / "separate-binding"
    binding_dir.mkdir(mode=0o755)
    binding_payload: dict[str, object] = {"schema": host_context.SCHEMA, "state_root": str(state_root)}
    simulate_root_binding = False

    if case_id == "separate_root_binding_parent_contains_worktree":
        binding_dir = deploy_dir
        simulate_root_binding = True
    elif case_id == "separate_user_binding_parent_contains_worktree":
        binding_dir = deploy_dir
    elif case_id == "binding_parent_equals_worktree":
        binding_dir = worktree
    elif case_id == "binding_inside_worktree":
        binding_dir = worktree / "nested-cfg"
        binding_dir.mkdir(mode=0o755)
    elif case_id == "worktree_via_symlink_under_binding_parent":
        binding_dir = deploy_dir
        wt_link = tmp_path / "wt-link"
        wt_link.symlink_to(worktree)
        worktree = wt_link
    elif case_id == "binding_parent_contains_cwd_without_worktree_arg":
        binding_dir = deploy_dir
        cwd = worktree
        worktree = None
    elif case_id == "binding_parent_contains_add_dir_flag":
        binding_dir = deploy_dir
        command = [str(fake_bin), "--add-dir", str(worktree)]
        worktree = None
    elif case_id == "binding_parent_contains_placed_worktree_env":
        binding_dir = deploy_dir
        env["LU_PLACED_WORKTREE"] = str(worktree)
        worktree = None
    elif case_id == "binding_parent_contains_linked_worktree_commondir":
        binding_dir = primary_repo
    elif case_id == "binding_parent_equals_linked_worktree_gitdir":
        binding_dir = linked_gitdir
    elif case_id == "binding_parent_inside_git_dir":
        binding_dir = common_git / "custom-sub"
        binding_dir.mkdir(mode=0o755)
    elif case_id == "binding_parent_contains_product_root_env":
        prod_parent = tmp_path / "prod-parent"
        prod_dir = prod_parent / "product"
        prod_dir.mkdir(parents=True, mode=0o755)
        env["LU_PRODUCT_ROOT"] = str(prod_dir)
        binding_dir = prod_parent
    elif case_id == "binding_parent_contains_binding_repo_root":
        repo_parent = tmp_path / "repo-parent"
        repo_dir = repo_parent / "machinery"
        repo_dir.mkdir(parents=True, mode=0o755)
        binding_payload["repos"] = {"machinery": str(repo_dir)}
        binding_dir = repo_parent
    elif case_id == "binding_parent_contains_state_root":
        state_parent = tmp_path / "state-parent"
        nested_state = state_parent / "state"
        nested_state.mkdir(parents=True, mode=0o755)
        binding_payload["state_root"] = str(nested_state)
        binding_dir = state_parent
    elif case_id == "binding_parent_inside_state_root":
        binding_dir = state_root / "sub"
        binding_dir.mkdir(mode=0o755)
    elif case_id == "binding_parent_contains_account_home":
        binding_dir = home_a
    elif case_id == "binding_parent_inside_account_home":
        binding_dir = acct_b / "sub"
        binding_dir.mkdir(mode=0o755)
    elif case_id == "binding_parent_equals_user_home_masking_agy_target":
        binding_dir = home_a / ".gemini"
    elif case_id == "binding_parent_inside_agy_state_target":
        binding_dir = home_a / ".gemini" / "antigravity-cli" / "sub"
        binding_dir.mkdir(mode=0o755)
    elif case_id == "binding_parent_contains_canary_interpreter":
        fake_venv_parent = tmp_path / "venv-parent"
        fake_py = fake_venv_parent / "venv" / "bin" / "python"
        fake_py.parent.mkdir(parents=True, mode=0o755)
        fake_py.write_text("", encoding="utf-8")
        monkeypatch.setattr(sys, "executable", str(fake_py))
        binding_dir = fake_venv_parent
    elif case_id == "binding_parent_contains_command_binary":
        binding_dir = fake_bin_dir
    elif case_id == "binding_parent_contains_log_file":
        binding_dir = log_dir
    elif case_id == "binding_parent_contains_tmpdir":
        scratch_parent = tmp_path / "tmp-parent"
        scratch_dir = scratch_parent / "tmpdir"
        scratch_dir.mkdir(parents=True, mode=0o755)
        env["TMPDIR"] = str(scratch_dir)
        binding_dir = scratch_parent
    elif case_id == "binding_parent_contains_task_scratch":
        scratch_parent = tmp_path / "task-scratch-parent"
        scratch_dir = scratch_parent / "scratch"
        scratch_dir.mkdir(parents=True, mode=0o755)
        env["LU_TASK_SCRATCH"] = str(scratch_dir)
        binding_dir = scratch_parent

    binding = binding_dir / "host.v1.json"
    binding.write_bytes(json.dumps(binding_payload, sort_keys=True).encode("utf-8"))
    binding.chmod(0o644)
    env[host_context.CONTEXT_ENV] = str(binding)

    if simulate_root_binding:
        st = os.lstat(binding)
        _install_stat_simulator(monkeypatch, {(st.st_dev, st.st_ino): (0, None)})

    # Track every descriptor opened during _account_argv to prove zero leaks on refusal.
    created_fds: list[int] = []
    real_data_descriptor = agy_sandbox._data_descriptor

    def tracking_data_descriptor(data: bytes) -> int:
        fd = real_data_descriptor(data)
        created_fds.append(fd)
        return fd

    monkeypatch.setattr(agy_sandbox, "_data_descriptor", tracking_data_descriptor)

    if expected_error is not None:
        with pytest.raises(agy_sandbox.Refused, match=expected_error):
            agy_sandbox._account_argv("b", command, env, worktree=worktree, cwd=cwd)
        for fd in created_fds:
            with pytest.raises(OSError) as closed_err:
                os.fstat(fd)
            assert closed_err.value.errno == errno.EBADF
        return

    # Positive control: verify account_write_launcher passes --worktree and _account_argv mount order is safe.
    launcher_argv = agy_sandbox.account_write_launcher(
        SimpleNamespace(agy_account="b", worktree=worktree),
        command,
    )
    assert "--worktree" in launcher_argv
    assert launcher_argv[launcher_argv.index("--worktree") + 1] == str(worktree)

    bwrap_argv, descriptors = agy_sandbox._account_argv("b", command, env, worktree=worktree, cwd=cwd)
    try:
        dev_bind_idx = bwrap_argv.index("--dev-bind")
        proj_tmpfs_idx = bwrap_argv.index("--tmpfs")
        proj_remount_idx = bwrap_argv.index("--remount-ro")
        bind_fd_idx = bwrap_argv.index("--bind-fd")
        acct_tmpfs_idx = bwrap_argv.index("--tmpfs", bind_fd_idx)
        proc_idx = bwrap_argv.index("--proc")
        assert dev_bind_idx < proj_tmpfs_idx < proj_remount_idx < bind_fd_idx < acct_tmpfs_idx < proc_idx
        assert bwrap_argv[proj_tmpfs_idx + 1] == str(binding_dir)
        assert bwrap_argv[acct_tmpfs_idx + 1] == str(acct_b)
        assert bwrap_argv[bind_fd_idx + 2] == str(home_a / ".gemini" / "antigravity-cli")
    finally:
        for fd in descriptors:
            os.close(fd)


def _lesson_settings(path: Path) -> None:
    path.write_text(json.dumps({
        "settings": {"enabled": True}, "protocol_version": 1, "wheel_sha256": "a" * 64,
        "bind_address": "10.0.0.1", "private_network_subnet_cidr": "10.0.0.0/24", "servers": {}, "classes": {},
    }))
    path.chmod(0o600)


@pytest.mark.parametrize("defect", ["missing", "foreign", "writable", "malformed", "linked", "unreadable"])
def test_account_refuses_untrusted_placement_instead_of_laundering_its_owner(tmp_path, monkeypatch, defect):
    path = tmp_path / "placement.json"
    if defect != "missing":
        _lesson_settings(path)
    if defect == "foreign":
        st = path.stat()
        _install_stat_simulator(monkeypatch, {(st.st_dev, st.st_ino): (os.geteuid() + 1, None)})
    elif defect == "writable":
        path.chmod(0o620)
    elif defect == "malformed":
        path.write_text("{}")
    elif defect == "linked":
        path.symlink_to(path.rename(tmp_path / "target"))
    elif defect == "unreadable":
        original = os.open

        def denied(name, *args, **kwargs):
            if name == str(path):
                raise PermissionError
            return original(name, *args, **kwargs)

        monkeypatch.setattr(os, "open", denied)
    with pytest.raises(agy_sandbox.Refused, match=r"^placement_settings_invalid$"):
        agy_sandbox._host_projections({placement.SETTINGS_ENV: str(path)})


def test_account_lesson_sees_only_pinned_settings_and_takes_one_host_slot(tmp_path, monkeypatch):
    """The account namespace must neither hide placement nor split the pytest budget from host callers."""
    from lu_machinery.common import test_slots
    from lu_machinery.dispatcher.worker import _identity
    from lu_machinery.fleet.pr_identity import supervisor_liveness

    home = tmp_path / "home"
    account = home / "other"
    for root in (home, account):
        (root / ".gemini" / "antigravity-cli").mkdir(parents=True)
    account.chmod(0o700)
    login = account / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    login.write_bytes(b"fixture")
    login.chmod(0o600)
    accounts = tmp_path / "accounts.json"
    accounts.write_text(json.dumps({"schema_version": 1, "accounts": {"b": {"agy_home": str(account)}}}))
    accounts.chmod(0o600)
    config = tmp_path / "config"
    config.mkdir()
    binding = config / "host.json"
    binding.write_text(json.dumps({"schema": host_context.SCHEMA, "state_root": str(tmp_path / "state")}))
    settings = config / "settings.json"
    _lesson_settings(settings)
    (config / "staged").touch()
    (config / "other").touch()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    scratch = tmp_path / "scratch"
    monkeypatch.setattr(test_slots, "DEFAULT_SCRATCH_ROOT", scratch)
    env = {
        "HOME": str(home), "LU_AGY_ACCOUNTS_FILE": str(accounts), "PATH": os.defpath,
        "PYTHONPATH": str(Path(agy_sandbox.__file__).resolve().parents[2]),
        host_context.CONTEXT_ENV: str(binding), placement.SETTINGS_ENV: str(settings),
        test_slots.TASK_ENV: "lesson", test_slots.ENABLE_ENV: "on", test_slots.COUNT_ENV: "1",
        test_slots.WAIT_ENV: "0", "TMPDIR": str(tmp_path),
    }
    pool = test_slots.pool_dir(env)
    with test_slots.acquire(1, kind="pytest", environ=env):
        lock = (pool / "slot-000.lock").stat()
    authority = pool / test_slots.MEMORY_FILE
    authority.touch(mode=0o600)
    authority_inode = authority.stat()
    (pool / "unrelated").touch()
    supervisor = {"status": "running", "pid": os.getpid(), "process_start": _identity(os.getpid())}
    assert supervisor_liveness(supervisor) is True
    (worktree / "conftest.py").write_text(f"""
from pathlib import Path
from lu_machinery.common import test_slots
test_slots.DEFAULT_SCRATCH_ROOT = Path({str(scratch)!r})
pytest_plugins = ["lu_machinery.ci.pytest_dispatch_cap"]
""")
    (worktree / "test_lesson.py").write_text(f"""
import os
from pathlib import Path
from lu_machinery.common import test_slots
from lu_machinery.dispatcher import host_admission, placement
from lu_machinery.fleet.pr_identity import supervisor_liveness

def test_nested():
    assert supervisor_liveness({supervisor!r}) is None
    config = placement.PlacementConfiguration.load()
    decision, _ = host_admission.plan_placement(
        None, config=config, job_class="codex:read-only", eligible=True, dry_run=True,
        record_path=Path("fixture"), takeover=False, check_upload=lambda _: None,
    )
    assert decision.server == placement.MAIN
    path = Path(config.settings_file)
    assert os.statvfs(path).f_flag & os.ST_RDONLY and not path.with_name("other").exists()
    pool = test_slots.pool_dir()
    assert os.statvfs(pool).f_flag & os.ST_RDONLY and not (pool / "unrelated").exists()
    authority = pool / test_slots.MEMORY_FILE
    assert os.statvfs(authority).f_flag & os.ST_RDONLY
    assert (authority.stat().st_dev, authority.stat().st_ino) == ({authority_inode.st_dev}, {authority_inode.st_ino})
    lock = (pool / "slot-000.lock").stat()
    assert (lock.st_dev, lock.st_ino) == ({lock.st_dev}, {lock.st_ino})
    holders = test_slots.status()["holders"]
    assert [(h["task_id"], h["kind"], h["slots"]) for h in holders] == [("lesson", "pytest", 1)]
""")

    def launch(*, replace=False):
        command = [sys.executable, "-m", "pytest", "-q", "test_lesson.py::test_nested"]
        argv, fds = agy_sandbox._account_argv("b", command, env, cwd=worktree)
        try:
            if replace:
                staged = config / "staged"
                staged.replace(settings)
            return subprocess.run(argv, env=env, cwd=worktree, pass_fds=fds, capture_output=True, text=True, timeout=60)
        finally:
            for fd in fds:
                os.close(fd)

    with test_slots.acquire(1, kind="pytest", environ=env):
        busy = launch()
        assert busy.returncode == 4 and "test_slots_wait_timeout" in busy.stderr, busy.stdout + busy.stderr
    ran = launch(replace=True)
    assert ran.returncode == 0 and "1 passed" in ran.stdout, ran.stdout + ran.stderr
    assert test_slots.status(environ=env)["slots_free"] == 1


def test_bound_account_preserves_host_pool_limits_without_changing_default_account(tmp_path, monkeypatch):
    from lu_machinery.common import test_slots
    from lu_machinery.dispatcher.providers import agy
    from lu_machinery.dispatcher.types import TaskSpec

    prompt = tmp_path / "prompt"
    prompt.write_text("fixture")
    pool = tmp_path / "pool"
    pool.write_text("not a directory")
    monkeypatch.setenv(test_slots.DIR_ENV, str(pool))
    monkeypatch.setenv(test_slots.COUNT_ENV, "3")
    monkeypatch.setenv(test_slots.WAIT_ENV, "1")
    monkeypatch.setenv(test_slots.HOLDER_ENV, "outer")
    env = {"HOME": str(tmp_path), test_slots.TASK_ENV: "lesson"}
    for label in ("a", "b"):
        spec = TaskSpec("lesson", "agy", "gemini-4-neon-high", "high", "workspace-write",
                        tmp_path, prompt, tmp_path / "out", agy_account=label)
        invocation = agy.build(spec, env)
        if label == "a":
            assert invocation.argv[0] == "agy" and invocation.env == env
        else:
            assert invocation.env[test_slots.COUNT_ENV] == "3" and invocation.env[test_slots.WAIT_ENV] == "1"
            assert test_slots.HOLDER_ENV not in invocation.env
            with pytest.raises(agy_sandbox.Refused, match="test_slots_pool_unavailable"):
                agy_sandbox._account_slot_args(invocation.env, ())
            with pytest.raises(agy_sandbox.Refused, match="test_slots_pool_overlap"):
                agy_sandbox._account_slot_args(invocation.env, (tmp_path,))


_UV_PYTHON = ".local/share/uv/python"


def _base_python(base: Path) -> Path:
    """A Python installation with folders of its own that runs the interpreter of these tests."""
    real = Path(sys.executable).resolve()
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    (base / "bin").mkdir(parents=True)
    (base / "bin" / real.name).symlink_to(real)
    (base / "lib").mkdir()
    (base / "lib" / version).symlink_to(real.parents[1] / "lib" / version)
    return base


def _install_worker_python(home: Path, base: Path) -> Path:
    """The layout both servers have: ``~/.local/bin/python`` leads to a starter script inside the pinned folder."""
    root = home / ".local/lib/lu-worker-python-fixture"
    site = root / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    site.mkdir(parents=True)
    (site / "worker_only_package.py").write_text("ANSWER = 'worker package'\n")
    (root / "bin").mkdir()
    (root / "pyvenv.cfg").write_text(f"home = {base / 'bin'}\ninclude-system-site-packages = false\n")
    (root / "bin/python").symlink_to(base / "bin" / Path(sys.executable).resolve().name)
    starter = root / "bin/worker-python"
    starter.write_text(f'#!/bin/sh\nexec {root}/bin/python "$@"\n')
    starter.chmod(0o700)
    (home / ".local/bin").mkdir()
    (home / ".local/bin/python").symlink_to(starter)
    return root


@pytest.fixture
def run_reader(tmp_path, monkeypatch, configured_roots):  # noqa: F811
    """Run one shell script in the real sandbox with a fixture home folder; return the process and its receipt."""
    if not _bwrap_usable():
        pytest.skip("needs a usable unprivileged bubblewrap")
    _bind_agy_test_host(monkeypatch, build_host_layout(tmp_path / "host"), configured_roots.product)
    worktree, _head = _linked_worktree(tmp_path)
    home = tmp_path / "reader-home"
    home.mkdir()

    def run(script: str) -> tuple[subprocess.CompletedProcess[str], dict]:
        argv, env = _launch(tmp_path, worktree, "reader-tools", ["/bin/sh", "-c", script])
        ran = subprocess.run(argv, env={**env, "HOME": str(home)}, cwd=worktree, capture_output=True, text=True,
                             timeout=120, check=False)
        return ran, json.loads((tmp_path / "reader-tools.sandbox.json").read_text())

    run.worktree = worktree
    return home, run


def test_reader_starts_the_worker_python_and_sees_nothing_else_of_the_home_folder(run_reader):
    """Defect classes: ``python`` is missing or lacks its packages; its mount shows the reader more of the home folder."""
    home, run = run_reader
    root = _install_worker_python(home, _base_python(home / _UV_PYTHON / "cpython-fixture"))
    for other in ("private.txt", ".ssh/key", ".local/bin/tool", ".local/lib/other/file", ".local/share/state"):
        (home / other).parent.mkdir(parents=True, exist_ok=True)
        (home / other).write_text("private")
    ran, receipt = run(
        'python -c "import worker_only_package as w; print(w.ANSWER)" && '
        f"if touch {root}/written 2>/dev/null; then exit 3; fi; find {home} -mindepth 1 -maxdepth 3"
    )
    assert (ran.returncode, receipt["status"]) == (0, "ran"), (receipt.get("reason"), ran.stderr)
    first, *visible = ran.stdout.splitlines()
    assert first == "worker package"
    assert sorted(visible) == [str(home / path) for path in (
        ".local", ".local/lib", root.relative_to(home), ".local/share", ".local/share/uv")]
    assert receipt["canary"]["passed"] is True and receipt["worker_python"] == root.name


@pytest.mark.skipif(os.path.realpath("/usr/bin/awk") == "/usr/bin/awk" or not Path("/etc/alternatives/awk").is_symlink(),
                    reason="needs a system command that leads through /etc/alternatives")
def test_reader_without_a_worker_python_starts_and_runs_commands_behind_alternatives(run_reader):
    """Defect classes: a missing worker Python stops the reader or goes unnamed; linked commands are not found."""
    home, run = run_reader
    (home / "private.txt").write_text("private")
    ran, receipt = run(f"awk 'BEGIN {{ print \"linked command\" }}'; "
                       f"test ! -e \"${{PATH%%:*}}/python\" && test ! -e {home} && echo hidden")
    assert (ran.returncode, receipt["status"]) == (0, "ran"), (receipt.get("reason"), ran.stderr)
    assert ran.stdout.splitlines() == ["linked command", "hidden"]
    assert receipt["canary"]["passed"] is True and receipt["worker_python"].startswith("not installed")


def test_reader_is_refused_when_the_mounted_worker_python_does_not_start(run_reader):
    """Defect class: the probe passes a Python that is mounted but cannot run."""
    home, run = run_reader
    base = _base_python(home / _UV_PYTHON / "cpython-broken")
    broken = base / "bin" / Path(sys.executable).resolve().name
    broken.unlink()
    broken.write_text("#!/bin/sh\nexit 7\n")
    broken.chmod(0o700)
    _install_worker_python(home, base)
    ran, receipt = run("echo reader started")
    assert (ran.returncode, ran.stdout, receipt["status"]) == (agy_sandbox.REFUSED, "", "refused")
    assert receipt["reason"].startswith("worker_python_does_not_start: exit 7")


@pytest.mark.parametrize(("failure", "reason"), [
    (lambda argv: subprocess.TimeoutExpired(argv, 60), "no answer in 60 seconds"),
    (lambda argv: OSError(errno.EACCES, os.strerror(errno.EACCES), argv[0]), os.strerror(errno.EACCES)),
], ids=["timeout", "os_error"])
def test_start_probe_that_cannot_finish_refuses_briefly_and_leaves_no_pipe_open(
    tmp_path, monkeypatch, run_reader, failure, reason,
):
    """Defect classes: the refusal loses its name or carries the command line; the canary's pipes stay open."""
    home, start = run_reader
    _install_worker_python(home, _base_python(home / _UV_PYTHON / "cpython-fixture"))
    argv, env = _launch(tmp_path, start.worktree, "reader-tools", ["/bin/true"])
    monkeypatch.setenv("HOME", str(home))
    for name in ("AGY_APP_DATA_DIR", "PATH"):
        monkeypatch.setenv(name, env[name])
    real_run, real_pipe, pipes, probed = subprocess.run, os.pipe, [], []

    def run(command, *args, **kwargs):
        if any("exec python" in str(part) for part in command):
            probed.append(command)
            raise failure(command)
        return real_run(command, *args, **kwargs)

    def pipe():
        pair = real_pipe()
        pipes.extend((fd, os.fstat(fd).st_ino) for fd in pair)
        return pair

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "pipe", pipe)
    assert agy_sandbox.main(argv[argv.index("--task-id"):]) == agy_sandbox.REFUSED
    receipt = json.loads((tmp_path / "reader-tools.sandbox.json").read_text())
    assert probed and receipt["reason"] == f"worker_python_does_not_start: {reason}"

    def still_open(fd: int, inode: int) -> bool:
        try:
            return os.fstat(fd).st_ino == inode
        except OSError:
            return False

    assert [fd for fd, inode in pipes if still_open(fd, inode)] == []


@pytest.mark.parametrize("layout", [
    "other_program", "other_folder", "no_config", "linked_worker_bin", "linked_bin", "linked_lib", "aliased_base",
    "base_elsewhere_in_home", "base_in_another_home", "base_above_home",
])
def test_worker_python_of_another_layout_mounts_nothing(tmp_path, layout):
    """Defect class: a changed link or ``pyvenv.cfg`` opens another host directory to the reader."""
    home = tmp_path / "home"
    home.mkdir()
    base = _base_python({
        "base_elsewhere_in_home": home / "projects",
        "base_in_another_home": tmp_path / "other-home" / _UV_PYTHON / "cpython-fixture",
        "base_above_home": tmp_path,
    }.get(layout, home / _UV_PYTHON / "cpython-fixture"))
    if layout == "aliased_base":  # uv keeps such links beside its installations
        base = base.with_name("cpython-alias")
        base.symlink_to("cpython-fixture")
    root = _install_worker_python(home, base)
    link = home / ".local/bin/python"

    def move_behind_a_link(folder: Path) -> None:
        moved = folder.rename(tmp_path / f"moved-{folder.name}")
        folder.symlink_to(moved)

    if layout == "other_program":
        link.unlink()
        link.symlink_to(sys.executable)
    elif layout == "other_folder":
        root.rename(root.with_name("other"))
        link.unlink()
        link.symlink_to(root.with_name("other") / "bin/worker-python")
    elif layout == "no_config":
        (root / "pyvenv.cfg").unlink()
    elif layout == "linked_worker_bin":
        (root / "start").mkdir()
        (root / "bin/worker-python").rename(root / "start/worker-python")
        link.unlink()
        link.symlink_to(root / "start/worker-python")
        move_behind_a_link(root / "bin")
    elif layout in ("linked_bin", "linked_lib"):
        move_behind_a_link(base / layout.removeprefix("linked_"))
    python, reads, note = agy_sandbox._worker_python(home)
    assert (python, reads) == (None, []) and note


@pytest.mark.parametrize("system", [False, True])
def test_worker_python_mounts_its_folder_and_the_two_of_its_base(tmp_path, system):
    """Defect class: the check of the folders refuses uv's or the system's own Python."""
    home = tmp_path / "home"
    home.mkdir()
    program = Path(os.path.realpath("/usr/bin/python3"))
    if system and (program.parent != Path("/usr/bin") or not any(Path("/usr/lib").glob("python3.*/os.py"))):
        pytest.skip("needs a system Python")
    base = Path("/usr") if system else _base_python(home / _UV_PYTHON / "cpython-fixture")
    root = _install_worker_python(home, base)
    if system:
        (root / "bin/python").unlink()
        (root / "bin/python").symlink_to(program)
    assert agy_sandbox._worker_python(home) == (root, [root, base / "bin", base / "lib"], root.name)


@pytest.mark.parametrize("fault", [
    None, "parent_writable_for_others", "parent_writable_for_group", "parent_of_a_user", "lib_of_a_user", "linked_lib",
])
def test_worker_python_takes_a_system_base_only_when_root_alone_can_change_it(tmp_path, monkeypatch, fault):
    """Defect class: a base in the system folder is trusted although another user can replace it or a folder above it."""
    home, system = tmp_path / "home", tmp_path / "system"
    home.mkdir()
    base = _base_python(system / "release/python")
    root = _install_worker_python(home, base)
    if fault == "linked_lib":
        (base / "lib").rename(base / "other")
        (base / "lib").symlink_to("other")
    real_lstat = os.lstat

    def lstat(path, **kwargs):
        """These tests do not run as root, so every folder but the faulty one is reported as root's."""
        found = real_lstat(path, **kwargs)
        owner, mode = 0, found.st_mode & ~0o022
        if Path(path) == base.parent:
            owner = 1000 if fault == "parent_of_a_user" else 0
            mode |= {"parent_writable_for_others": 0o002, "parent_writable_for_group": 0o020}.get(fault, 0)
        elif Path(path) == base / "lib" and fault == "lib_of_a_user":
            owner = 1000
        return os.stat_result((mode, *found[1:4], owner, *found[5:]))

    monkeypatch.setattr(agy_sandbox, "_SYSTEM_PYTHONS", system)
    monkeypatch.setattr(os, "lstat", lstat)
    python, reads, _note = agy_sandbox._worker_python(home)
    expected = (root, [root, base / "bin", base / "lib"]) if fault is None else (None, [])
    assert (python, reads) == expected

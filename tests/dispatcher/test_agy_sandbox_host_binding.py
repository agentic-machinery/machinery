"""AGY sandbox host-binding projection survives host-side atomic replacement (#2518).

Defect classes these tests fail on:
- A host binding (``host_context.DEFAULT_PATH``) bound directly onto a host directory dentry instead of a
  private read-only tmpfs, so a host-side atomic replace (``os.replace`` / ``rename``) detaches the mount via
  Linux VFS mount detachment and exposes the replacement host file (overflow uid / untrusted_context).
- A shared selector/host-binding directory that ``--dev-bind``s the host binding underneath ``--ro-bind-data``
  or remounts a parent read-only before mounting a nested ``config_dir`` tmpfs.
- Fail-open host projections accepting untrusted/colliding sources, leaking memfds on refusal, or aborting
  launch when an unrelated temp file vanishes during sibling scanning.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import selectors
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lu_machinery import config_layer, host_context
from lu_machinery.common import git_credentials
from lu_machinery.dispatcher import agy_sandbox
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.review.isolation import _resolve_fixed_system_executable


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
    """Read one newline-terminated line with a bounded selector deadline."""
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
        "--tmpfs": 1,
        "--remount-ro": 1,
        "--dev-bind": 2,
        "--dev-bind-try": 2,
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


def test_host_binding_projects_onto_private_tmpfs_with_nested_config_and_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: host binding mounted directly on host directory dentry or parent remounted RO before child config_dir."""
    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir()
    binding = machinery_dir / "host.v1.json"
    binding.write_bytes(b'{"schema":"machinery.host.v1","marker":"host-disk"}\n')
    config_dir = machinery_dir / "config"
    config_dir.mkdir()
    (config_dir / "pool_pace.yaml").write_bytes(b"schema_version: pool-pace.v1\n")
    sibling = machinery_dir / "placement.v1.json"
    sibling.write_bytes(b'{"placement":1}\n')
    link = machinery_dir / "placement.link"
    link.symlink_to("placement.v1.json")

    selector_dir = tmp_path / "etc-selector"
    selector_dir.mkdir()
    selector = selector_dir / "selector.yaml"
    selector.write_bytes(b"version: 1\n")

    launch_binding = b'{"schema":"machinery.host.v1","marker":"launch"}\n'
    launch_selector = b"version: 1\nactive_slugs: {}\n"
    launch_cfg = b"schema_version: pool-pace.v1\n"

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: launch_binding)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, launch_selector))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, (("pool_pace.yaml", launch_cfg),)))

    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(selector)})
    try:
        ops = _mount_ops(argv)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        dev_binds = {op[1] for op in ops if op[0] in ("--dev-bind", "--dev-bind-try")}
        symlinks = {(op[1], op[2]) for op in ops if op[0] == "--symlink"}
        setenvs = {op[1]: op[2] for op in ops if op[0] == "--setenv"}

        # Every projected file's parent directory has a private tmpfs; parent precedes nested config_dir.
        assert set(tmpfs_targets) == {str(selector_dir), str(machinery_dir), str(config_dir)}
        assert tmpfs_targets.index(str(machinery_dir)) < tmpfs_targets.index(str(config_dir))

        # Projected targets and nested projected dirs are never dev-bound underneath --ro-bind-data / --tmpfs.
        assert str(binding) not in dev_binds
        assert str(config_dir) not in dev_binds
        assert str(selector) not in dev_binds
        assert str(sibling) in dev_binds
        assert ("placement.v1.json", str(link)) in symlinks

        # All --remount-ro operations happen after all --tmpfs and --ro-bind-data mounts, deepest first.
        last_mount_idx = max(i for i, op in enumerate(ops) if op[0] in ("--tmpfs", "--ro-bind-data"))
        first_remount_idx = min(i for i, op in enumerate(ops) if op[0] == "--remount-ro")
        assert last_mount_idx < first_remount_idx
        assert remount_targets.index(str(config_dir)) < remount_targets.index(str(machinery_dir))

        assert setenvs == {
            host_context.CONTEXT_ENV: str(binding),
            config_layer.CONFIG_DIR_ENV: str(config_dir),
        }
        assert set(bind_data) == {str(selector), str(binding), str(config_dir / "pool_pace.yaml")}
        assert os.pread(bind_data[str(binding)], 4096, 0) == launch_binding
        assert os.pread(bind_data[str(selector)], 4096, 0) == launch_selector
        assert os.pread(bind_data[str(config_dir / "pool_pace.yaml")], 4096, 0) == launch_cfg
    finally:
        for fd in descriptors:
            os.close(fd)


def test_shared_selector_and_host_binding_dir_uses_single_tmpfs_without_dev_bind_underneath(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: shared selector/binding directory dev-binds host.v1.json under --ro-bind-data or mounts two tmpfs."""
    shared = tmp_path / "shared"
    shared.mkdir()
    selector = shared / "selector.yaml"
    binding = shared / "host.v1.json"
    other = shared / "other"
    link = shared / "link"
    selector.write_bytes(b"version: 1\n")
    binding.write_bytes(b'{"schema":"machinery.host.v1"}\n')
    other.write_bytes(b"sibling")
    link.symlink_to("other")

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: b'{"schema":"machinery.host.v1","v":1}')
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, b"version: 1\n"))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: None)

    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(selector)})
    try:
        ops = _mount_ops(argv)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        dev_binds = {op[1] for op in ops if op[0] in ("--dev-bind", "--dev-bind-try")}
        bind_data_targets = {op[2] for op in ops if op[0] == "--ro-bind-data"}
        assert tmpfs_targets == [str(shared)]
        assert str(binding) not in dev_binds
        assert str(selector) not in dev_binds
        assert str(other) in dev_binds
        assert bind_data_targets == {str(selector), str(binding)}
    finally:
        for fd in descriptors:
            os.close(fd)


def test_host_projections_fail_closed_and_tolerate_vanished_temp_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: fail-open on untrusted/colliding paths, leaked memfds on error, or launch crash on vanished temp sibling."""
    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir()
    binding = machinery_dir / "host.v1.json"
    binding.write_text(json.dumps({"schema": host_context.SCHEMA}), encoding="utf-8")
    binding.chmod(0o664)  # group-writable and non-root: real reader must refuse (AC-03)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(config_layer, "default_override_files", lambda: None)
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: untrusted_context"):
        agy_sandbox._host_projections({})

    # Root-level parent cannot be overmounted with --tmpfs.
    monkeypatch.setattr(host_context, "DEFAULT_PATH", Path("/host.v1.json"))
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: b'{"schema":"machinery.host.v1"}')
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: invalid_parent"):
        agy_sandbox._host_projections({})

    # Path collision between selector and host binding refuses.
    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (binding, b"version: 1\n"))
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: path_collision"):
        agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(binding)})

    # config_dir colliding with selector.parent refuses instead of exposing unvalidated siblings.
    selector = machinery_dir / "selector.yaml"
    selector.write_bytes(b"version: 1\n")
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, b"version: 1\n"))
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: None)
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (machinery_dir, ()))
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: directory_collision"):
        agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(selector)})

    # Error mid-projection closes all already-created memfds (no FD leak).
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
    monkeypatch.setattr(agy_sandbox, "_data_descriptor", real_data_descriptor)

    # A sibling temp file unlinked mid-scandir is skipped cleanly instead of aborting launch.
    real_sibling = machinery_dir / "keep.txt"
    real_sibling.write_text("kept", encoding="utf-8")
    vanished = machinery_dir / ".host.v1.json.tmp"
    vanished.write_text("ephemeral", encoding="utf-8")
    real_readlink = os.readlink

    def vanish_once(path: str | os.PathLike[str]) -> str:
        if os.fspath(path) == str(vanished):
            vanished.unlink(missing_ok=True)
            raise FileNotFoundError(errno.ENOENT, "vanished", os.fspath(path))
        return real_readlink(path)

    monkeypatch.setattr(os, "readlink", vanish_once)
    argv, descriptors = agy_sandbox._host_projections({})
    try:
        ops = _mount_ops(argv)
        dev_binds = {op[1] for op in ops if op[0] == "--dev-bind-try"}
        assert str(real_sibling) in dev_binds
        assert str(vanished) not in dev_binds
    finally:
        for fd in descriptors:
            os.close(fd)


@pytest.mark.parametrize("shared_parent", [False, True])
def test_live_bwrap_host_binding_and_fleet_comms_survive_host_atomic_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared_parent: bool,
) -> None:
    """AC-02 (#2518): host-side atomic replace of host.v1.json, selector.yaml, or config overrides must not
    detach the sandbox's projected read-only mounts or break host_context / fleet_comms reads mid-run.
    """
    if not _bwrap_usable():
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail("unprivileged bubblewrap must be usable on CI to verify #2518")
        pytest.skip("needs a usable unprivileged bubblewrap")

    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    fleet_root = state_root / "batch_state" / "fleet-comms" / "v1"
    with AuthorityService(root=fleet_root):
        pass

    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir()
    selector_dir = machinery_dir if shared_parent else (tmp_path / "etc-selector")
    selector_dir.mkdir(exist_ok=True)

    binding = machinery_dir / "host.v1.json"
    selector = selector_dir / "selector.yaml"
    config_dir = machinery_dir / "config"
    config_dir.mkdir()
    cfg_file = config_dir / "pool_pace.yaml"
    sibling = machinery_dir / "placement.v1.json"
    link = machinery_dir / "placement.link"

    launch_binding = _binding_payload(tmp_path, state_root, selector, config_dir=config_dir)
    launch_selector = b"version: 1\nactive_slugs: {}\n"
    launch_cfg = b"schema_version: pool-pace.v1\n"

    binding.write_bytes(launch_binding)
    binding.chmod(0o644)
    selector.write_bytes(launch_selector)
    selector.chmod(0o444)
    cfg_file.write_bytes(launch_cfg)
    cfg_file.chmod(0o444)
    sibling.write_bytes(b'{"sibling":"ok"}\n')
    link.symlink_to("placement.v1.json")

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: launch_binding)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, launch_selector))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, (("pool_pace.yaml", launch_cfg),)))

    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(selector)})
    bwrap = _resolve_fixed_system_executable("bwrap", reject_roots=())
    repo_root = str(Path(agy_sandbox.__file__).resolve().parents[2])

    probe = """\
import errno, json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lu_machinery import host_context
from lu_machinery.common import git_credentials
from lu_machinery.dispatcher import write_boundary

binding = Path(sys.argv[2])
selector = Path(sys.argv[3])
cfg_file = Path(sys.argv[4])
sibling_link = Path(sys.argv[5])
host_context.DEFAULT_PATH = binding

def snapshot():
    st = os.lstat(binding)
    rdonly = bool(os.statvfs(binding).f_flag & os.ST_RDONLY)
    raw = host_context._read_bytes(binding, override=True).decode()
    ctx = host_context.load_host_context(role="state")
    sel = git_credentials._read_host_selector_bytes(selector).decode()
    cfg = cfg_file.read_text(encoding="utf-8")
    fc = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "from lu_machinery.fleet_comms.cli import main; "
         "raise SystemExit(main(sys.argv[2:]))",
         sys.argv[1], "deliveries", "pending", "--recipient", "claude-cto"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    return {
        "dev_ino": [st.st_dev, st.st_ino],
        "uid_ok": st.st_uid == os.geteuid(),
        "rdonly": rdonly,
        "agy_projected": write_boundary._agy_projected_host_binding(os.environ),
        "raw": raw,
        "state_root": str(ctx.state_root),
        "sel": sel,
        "cfg": cfg,
        "fc_rc": fc.returncode,
        "fc_out": fc.stdout.strip(),
        "fc_err": fc.stderr.strip(),
    }

before = snapshot()
print("READY", flush=True)
if sys.stdin.readline().strip() != "GO":
    raise SystemExit(9)
after = snapshot()
erofs = []
for target in (binding, binding.with_name("new"), selector, cfg_file.with_name("new")):
    try:
        open(target, "w")
    except OSError as exc:
        erofs.append(errno.errorcode[exc.errno])
    else:
        erofs.append("OPENED")
print(json.dumps({
    "before": before,
    "after": after,
    "sibling": sibling_link.read_text(encoding="utf-8").strip(),
    "erofs": erofs,
}))
"""

    child_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        git_credentials.SELECTOR_ENV: str(selector),
    }
    proc = subprocess.Popen(
        [
            str(bwrap), "--dev-bind", "/", "/", *argv,
            "--unshare-pid", "--proc", "/proc", "--die-with-parent",
            "--", sys.executable, "-I", "-c", probe, repo_root,
            str(binding), str(selector), str(cfg_file), str(link),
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
        assert ready == "READY", proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ready

        # Atomically replace host-side files with group-writable (0664) replacements:
        # without the private tmpfs mount, Linux VFS detach_mounts() detaches the file bind mount,
        # exposing the 0664 replacement and triggering HostContextError("untrusted_context").
        for target, replacement_bytes in (
            (binding, b'{"schema":"machinery.host.v1","marker":"replaced-on-host"}\n'),
            (selector, b"version: 1\nactive_slugs:\n  replaced: org/repo\n"),
            (cfg_file, b"schema_version: pool-pace.v1\n# replaced\n"),
        ):
            staged = target.with_name(f".{target.name}.next")
            staged.write_bytes(replacement_bytes)
            staged.chmod(0o664)
            os.replace(staged, target)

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
    for phase in ("before", "after"):
        snap = result[phase]
        assert snap["uid_ok"] is True
        assert snap["rdonly"] is True
        assert snap["agy_projected"] is True
        assert snap["raw"] == launch_binding.decode("utf-8")
        assert snap["state_root"] == str(state_root)
        assert snap["sel"] == launch_selector.decode("utf-8")
        assert snap["cfg"] == launch_cfg.decode("utf-8")
        assert snap["fc_rc"] == 0, snap["fc_err"]
        assert json.loads(snap["fc_out"])["count"] == 0
    assert result["before"]["dev_ino"] == result["after"]["dev_ino"]
    assert result["sibling"] == '{"sibling":"ok"}'
    assert result["erofs"] == ["EROFS", "EROFS", "EROFS", "EROFS"]

"""AGY sandbox host-binding projection survives host-side atomic replacement (#2518).

Defect classes these tests fail on:
- A host binding (``host_context.DEFAULT_PATH``) bound directly onto a host directory dentry instead of a
  private read-only tmpfs, so a host-side atomic replace (``os.replace`` / ``rename``) detaches the mount via
  Linux VFS mount detachment and exposes the replacement host file (overflow uid / untrusted_context).
- A shared selector/host-binding directory that ``--dev-bind``s the host binding underneath ``--ro-bind-data``
  or remounts a parent read-only before mounting a nested ``config_dir`` tmpfs.
- A supported selector/config-override co-location (selector inside ``config_dir`` or a hidden subdirectory of
  ``config_dir``) rejected as a directory collision instead of combined cleanly onto read-only tmpfs mounts.
- Any overlay at or beneath the validated ``LU_CONFIG_DIR`` (such as a Fleet selector in a hidden or deeply
  nested subdirectory of ``config_dir``) preserving host siblings via ``--dev-bind-try`` / ``--symlink``,
  exposing unchecked or staged files and leaving separate sibling mounts writable across ``--remount-ro``.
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


def test_selector_colocated_in_config_dir_or_hidden_subdir_combines_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F1): selector placed in runtime config_dir or a hidden subdir of config_dir is refused
    instead of projected cleanly without exposing unvalidated siblings in LU_CONFIG_DIR."""
    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir()
    binding = machinery_dir / "host.v1.json"
    binding.write_bytes(b'{"schema":"machinery.host.v1"}\n')
    config_dir = machinery_dir / "config"
    config_dir.mkdir()
    unvalidated = config_dir / ".unvalidated-sibling"
    unvalidated.write_bytes(b"ignored")

    selector = config_dir / "fleet-selector.yaml"
    selector_bytes = b"version: 1\nactive_slugs: {}\n"
    cfg_bytes = b"schema_version: pool-pace.v1\n"
    binding_bytes = b'{"schema":"machinery.host.v1","v":1}\n'

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: binding_bytes)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, selector_bytes))
    monkeypatch.setattr(
        config_layer,
        "default_override_files",
        lambda: (config_dir, (("fleet-selector.yaml", b"stale-config-copy\n"), ("pool_pace.yaml", cfg_bytes))),
    )

    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(selector)})
    try:
        ops = _mount_ops(argv)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        dev_binds = {op[1] for op in ops if op[0] in ("--dev-bind", "--dev-bind-try")}
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        # One tmpfs for machinery_dir and one combined tmpfs for config_dir; unvalidated sibling is not dev-bound.
        assert tmpfs_targets == [str(machinery_dir), str(config_dir)]
        assert str(unvalidated) not in dev_binds
        assert str(config_dir) not in dev_binds
        assert set(bind_data) == {
            str(binding),
            str(config_dir / "pool_pace.yaml"),
            str(selector),
        }
        # Selector bytes come from trusted_selector_bytes(), not a duplicate or stale config copy.
        assert os.pread(bind_data[str(selector)], 4096, 0) == selector_bytes
        assert os.pread(bind_data[str(config_dir / "pool_pace.yaml")], 4096, 0) == cfg_bytes
    finally:
        for fd in descriptors:
            os.close(fd)

    # Also accepted: selector inside a hidden subdirectory of config_dir (skipped by default_override_files).
    hidden_dir = config_dir / ".selector"
    hidden_dir.mkdir()
    hidden_selector = hidden_dir / "selector.yaml"
    hidden_selector.write_bytes(selector_bytes)
    hidden_staged = hidden_dir / ".selector.yaml.next"
    hidden_staged.write_bytes(b"staged-unchecked-sibling\n")
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (hidden_selector, selector_bytes))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, (("pool_pace.yaml", cfg_bytes),)))
    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(hidden_selector)})
    try:
        ops = _mount_ops(argv)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        dev_binds = {op[1] for op in ops if op[0] in ("--dev-bind", "--dev-bind-try")}
        symlinks = {op[2] for op in ops if op[0] == "--symlink"}
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        assert tmpfs_targets == [str(machinery_dir), str(config_dir), str(hidden_dir)]
        assert remount_targets == [str(hidden_dir), str(config_dir), str(machinery_dir)]
        assert set(bind_data) == {
            str(binding),
            str(config_dir / "pool_pace.yaml"),
            str(hidden_selector),
        }
        assert os.pread(bind_data[str(hidden_selector)], 4096, 0) == selector_bytes
        assert str(hidden_staged) not in dev_binds
        assert str(hidden_staged) not in symlinks
        assert str(unvalidated) not in dev_binds
    finally:
        for fd in descriptors:
            os.close(fd)


def test_overlays_beneath_config_dir_exclude_unchecked_host_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F2): overlays at or beneath the validated LU_CONFIG_DIR preserve host siblings via
    --dev-bind-try / --symlink, exposing unchecked or staged files (and leaving separate sibling mounts
    writable across --remount-ro) instead of projecting only reader-validated copies."""
    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir()
    binding = machinery_dir / "host.v1.json"
    binding.write_bytes(b'{"schema":"machinery.host.v1"}\n')
    outside_sibling = machinery_dir / "placement.v1.json"
    outside_sibling.write_bytes(b'{"placement":1}\n')
    config_dir = machinery_dir / "config"
    config_dir.mkdir()
    config_hidden = config_dir / ".config-staged.tmp"
    config_hidden.write_bytes(b"unchecked-config-sibling\n")

    hidden_dir = config_dir / ".selector"
    hidden_dir.mkdir()
    hidden_selector = hidden_dir / "selector.yaml"
    hidden_selector.write_bytes(b"version: 1\n")
    staged_sibling = hidden_dir / ".selector.yaml.next"
    staged_sibling.write_bytes(b"staged-atomic-update\n")
    extra_sibling = hidden_dir / "unchecked.yaml"
    extra_sibling.write_bytes(b"unchecked\n")
    link_sibling = hidden_dir / "unchecked.link"
    link_sibling.symlink_to("unchecked.yaml")
    subdir_sibling = hidden_dir / "unchecked-dir"
    subdir_sibling.mkdir()

    nested_dir = hidden_dir / "nested"
    nested_dir.mkdir()
    nested_selector = nested_dir / "selector.yaml"
    nested_selector.write_bytes(b"version: 1\n")
    nested_staged = nested_dir / ".selector.yaml.next"
    nested_staged.write_bytes(b"deeply-nested-staged\n")
    nested_link = nested_dir / "nested.link"
    nested_link.symlink_to("selector.yaml")

    binding_bytes = b'{"schema":"machinery.host.v1","v":1}\n'
    selector_bytes = b"version: 1\nactive_slugs: {}\n"
    cfg_bytes = b"schema_version: pool-pace.v1\n"

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: binding_bytes)

    def assert_no_config_siblings(argv: list[str], expected_selector: Path, expected_cfg_files: set[str]) -> None:
        ops = _mount_ops(argv)
        dev_binds = [Path(op[1]) for op in ops if op[0] in ("--dev-bind", "--dev-bind-try")]
        symlink_dests = [Path(op[2]) for op in ops if op[0] == "--symlink"]
        bind_data = {op[2]: int(op[1]) for op in ops if op[0] == "--ro-bind-data"}
        # Outside config_dir: machinery_dir sibling is still preserved.
        assert outside_sibling in dev_binds
        # At or beneath config_dir: zero host sibling mounts or symlinks.
        assert [p for p in dev_binds if p.is_relative_to(config_dir)] == []
        assert [p for p in symlink_dests if p.is_relative_to(config_dir)] == []
        assert set(bind_data) == {str(binding), str(expected_selector), *expected_cfg_files}
        assert os.pread(bind_data[str(expected_selector)], 4096, 0) == selector_bytes

    # 1. Direct hidden subdirectory beneath config_dir (with validated config entries).
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (hidden_selector, selector_bytes))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, (("pool_pace.yaml", cfg_bytes),)))
    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(hidden_selector)})
    try:
        assert_no_config_siblings(argv, hidden_selector, {str(config_dir / "pool_pace.yaml")})
    finally:
        for fd in descriptors:
            os.close(fd)

    # 2. Deeply nested hidden subdirectory beneath config_dir (2+ levels below LU_CONFIG_DIR).
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (nested_selector, selector_bytes))
    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(nested_selector)})
    try:
        ops = _mount_ops(argv)
        tmpfs_targets = [op[1] for op in ops if op[0] == "--tmpfs"]
        remount_targets = [op[1] for op in ops if op[0] == "--remount-ro"]
        assert tmpfs_targets == [str(machinery_dir), str(config_dir), str(nested_dir)]
        assert remount_targets == [str(nested_dir), str(config_dir), str(machinery_dir)]
        assert_no_config_siblings(argv, nested_selector, {str(config_dir / "pool_pace.yaml")})
    finally:
        for fd in descriptors:
            os.close(fd)

    # 3. Empty validated config_dir (no override files) with selector in hidden subdirectory.
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (hidden_selector, selector_bytes))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, ()))
    argv, descriptors = agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(hidden_selector)})
    try:
        assert_no_config_siblings(argv, hidden_selector, set())
    finally:
        for fd in descriptors:
            os.close(fd)

    # 4. Host binding nested in a hidden subdirectory beneath config_dir is refused fail-closed.
    nested_binding = config_dir / ".binding" / "host.v1.json"
    monkeypatch.setattr(host_context, "DEFAULT_PATH", nested_binding)
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: invalid_config_dir"):
        agy_sandbox._host_projections({})

    # 5. Multi-level file-vs-descendant-directory collision inside an overlay refuses fail-closed.
    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (nested_selector, selector_bytes))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, ((".selector", b"conflict"),)))
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: parent_unreadable"):
        agy_sandbox._host_projections({git_credentials.SELECTOR_ENV: str(nested_selector)})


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

    # config_dir containing host_context.DEFAULT_PATH refuses (matches host_context.py and config_layer/loader.py).
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (machinery_dir, ()))
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable: invalid_config_dir"):
        agy_sandbox._host_projections({})

    # Error mid-projection closes all already-created memfds (no FD leak).
    selector = machinery_dir / "selector.yaml"
    selector.write_bytes(b"version: 1\n")
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, b"version: 1\n"))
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


@pytest.mark.parametrize(
    "layout",
    ["separate", "shared_selector_binding", "selector_in_config_dir", "selector_in_hidden_config_subdir"],
)
def test_live_bwrap_host_binding_and_fleet_comms_survive_host_atomic_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
) -> None:
    """AC-02 (#2518) & F2: host-side atomic replace of host.v1.json, selector.yaml, or config overrides must not
    detach the sandbox's projected read-only mounts, expose unchecked siblings beneath LU_CONFIG_DIR, or break
    host_context / Fleet Comms (publish, pending, receive/claim, ack) mid-run across separate, shared-binding,
    selector-in-config_dir, and selector-in-hidden-config-subdir layouts.
    """
    if not _bwrap_usable():
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail("unprivileged bubblewrap must be usable on CI to verify #2518")
        pytest.skip("needs a usable unprivileged bubblewrap")

    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    live_fleet = state_root / "batch_state" / "fleet-comms" / "v1"
    with AuthorityService(root=live_fleet) as service:
        service.create_channel("cto")
    scratch_fleet = tmp_path / "scratch-fleet"
    with AuthorityService(root=scratch_fleet) as service:
        service.create_channel("cto")

    machinery_dir = tmp_path / "etc-machinery"
    machinery_dir.mkdir()
    config_dir = machinery_dir / "config"
    config_dir.mkdir()
    if layout == "shared_selector_binding":
        selector_dir = machinery_dir
    elif layout == "selector_in_config_dir":
        selector_dir = config_dir
    elif layout == "selector_in_hidden_config_subdir":
        selector_dir = config_dir / ".selector"
        selector_dir.mkdir()
    else:
        selector_dir = tmp_path / "etc-selector"
        selector_dir.mkdir()

    binding = machinery_dir / "host.v1.json"
    selector = selector_dir / "selector.yaml"
    cfg_file = config_dir / "pool_pace.yaml"
    sibling = machinery_dir / "placement.v1.json"
    link = machinery_dir / "placement.link"
    unchecked_config_sibling = config_dir / ".unvalidated-sibling"
    unchecked_config_sibling.write_bytes(b"unchecked-in-config\n")
    unchecked_selector_sibling: Path | None = None
    if layout == "selector_in_hidden_config_subdir":
        unchecked_selector_sibling = selector_dir / ".selector.yaml.staged"
        unchecked_selector_sibling.write_bytes(b"unchecked-staged-sibling\n")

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

    cfg_entries: tuple[tuple[str, bytes], ...] = (("pool_pace.yaml", launch_cfg),)
    if layout == "selector_in_config_dir":
        cfg_entries = (("pool_pace.yaml", launch_cfg), (selector.name, launch_selector))

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: launch_binding)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, launch_selector))
    monkeypatch.setattr(config_layer, "default_override_files", lambda: (config_dir, cfg_entries))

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
scratch_fleet = sys.argv[6]
hidden_absences = [Path(item) for item in sys.argv[7:] if item]
host_context.DEFAULT_PATH = binding

def run_fc(*args, stdin_text=None):
    return subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "from lu_machinery.fleet_comms.cli import main; "
         "raise SystemExit(main(sys.argv[2:]))",
         sys.argv[1], *args],
        input=stdin_text, capture_output=True, text=True, timeout=30, check=False,
    )

def snapshot(phase):
    st = os.lstat(binding)
    rdonly = bool(os.statvfs(binding).f_flag & os.ST_RDONLY)
    raw = host_context._read_bytes(binding, override=True).decode()
    ctx = host_context.load_host_context(role="state")
    sel = git_credentials._read_host_selector_bytes(selector).decode()
    cfg = cfg_file.read_text(encoding="utf-8")
    # Default-root pending resolves state_root directly from LU_HOST_CONTEXT.
    pend_default = run_fc("deliveries", "pending", "--recipient", "claude-cto")
    # Full publish -> pending -> receive (claim+read) -> ack cycle; write guard still validates LU_HOST_CONTEXT.
    pub = run_fc(
        "channel", "publish", "cto", "-", "--root", scratch_fleet,
        "--sender", "claude-cto", "--source", "cto", "--recipient", "claude-cto",
        "--idempotency-key", f"msg-{phase}",
        stdin_text=f"body-{phase}\\n",
    )
    pend_scratch = run_fc("deliveries", "pending", "--root", scratch_fleet, "--recipient", "claude-cto")
    recv = run_fc("deliveries", "receive", "--root", scratch_fleet, "--recipient", "claude-cto", "--worker-id", "claude-cto")
    recv_data = json.loads(recv.stdout) if recv.returncode == 0 else {}
    delivery = recv_data.get("delivery") or {}
    ack = run_fc(
        "deliveries", "ack", str(delivery.get("delivery_id", "")),
        "--root", scratch_fleet, "--worker-id", "claude-cto",
        "--fence-token", str(delivery.get("fence_token", "")),
    ) if delivery else None
    return {
        "dev_ino": [st.st_dev, st.st_ino],
        "uid_ok": st.st_uid == os.geteuid(),
        "rdonly": rdonly,
        "agy_projected": write_boundary._agy_projected_host_binding(os.environ),
        "raw": raw,
        "state_root": str(ctx.state_root),
        "sel": sel,
        "cfg": cfg,
        "pend_default_rc": pend_default.returncode,
        "pend_default_out": pend_default.stdout.strip(),
        "pub_rc": pub.returncode,
        "pub_err": pub.stderr.strip(),
        "pend_scratch_rc": pend_scratch.returncode,
        "pend_scratch_out": pend_scratch.stdout.strip(),
        "recv_rc": recv.returncode,
        "recv_body": delivery.get("body", "").strip(),
        "ack_rc": ack.returncode if ack is not None else -1,
        "ack_out": ack.stdout.strip() if ack is not None else "",
    }

before = snapshot("before")
print("READY", flush=True)
if sys.stdin.readline().strip() != "GO":
    raise SystemExit(9)
after = snapshot("after")
erofs = []
for target in (binding, binding.with_name("new"), selector, selector.with_name("new"), cfg_file.with_name("new")):
    try:
        open(target, "w")
    except OSError as exc:
        erofs.append(errno.errorcode[exc.errno])
    else:
        erofs.append("OPENED")
absent_ok = [not (p.exists() or p.is_symlink()) for p in hidden_absences]
print(json.dumps({
    "before": before,
    "after": after,
    "sibling": sibling_link.read_text(encoding="utf-8").strip(),
    "erofs": erofs,
    "absent_ok": absent_ok,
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
            str(binding), str(selector), str(cfg_file), str(link), str(scratch_fleet),
            str(unchecked_config_sibling),
            str(unchecked_selector_sibling) if unchecked_selector_sibling is not None else "",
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
        assert snap["pend_default_rc"] == 0, snap["pend_default_out"]
        assert json.loads(snap["pend_default_out"])["count"] == 0
        assert snap["pub_rc"] == 0, snap["pub_err"]
        assert snap["pend_scratch_rc"] == 0, snap["pend_scratch_out"]
        assert json.loads(snap["pend_scratch_out"])["count"] == 1
        assert snap["recv_rc"] == 0
        assert snap["recv_body"] == f"body-{phase}"
        assert snap["ack_rc"] == 0, snap["ack_out"]
        assert json.loads(snap["ack_out"])["state"] == "acknowledged"
    assert result["before"]["dev_ino"] == result["after"]["dev_ino"]
    assert result["sibling"] == '{"sibling":"ok"}'
    assert result["erofs"] == ["EROFS", "EROFS", "EROFS", "EROFS", "EROFS"]
    assert all(result["absent_ok"]), result["absent_ok"]

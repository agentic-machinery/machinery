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
  hidden or deeply nested subdirectory of ``config_dir``) rejected as collisions or mis-ordered around
  ``--remount-ro``.
- Unsafe overlaps (system roots, ``binding == selector``, ``config_dir`` containing ``DEFAULT_PATH``,
  explicit ``LU_CONFIG_DIR`` conflicting with ``host.v1.json``, explicit ``LU_HOST_CONTEXT`` masked by an
  overlay, ``state_root`` / ``account_home`` / AGY state / runtime overlap, non-hidden subdir under
  ``config_dir``, file-vs-descendant-directory collision) projected partially instead of refused fail-closed,
  or memfds leaked when projection fails mid-way.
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

    # Explicit LU_HOST_CONTEXT that would be hidden by an overlay tmpfs refuses fail-closed.
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent-default.json")
    explicit_ctx = machinery_dir / "explicit-host.v1.json"
    explicit_ctx.write_text(json.dumps({"schema": host_context.SCHEMA}), encoding="utf-8")
    explicit_ctx.chmod(0o644)
    selector_in_machinery = machinery_dir / "selector.yaml"
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector_in_machinery, _LAUNCH_SELECTOR))
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: overlay_overlap"):
        agy_sandbox._host_projections({
            host_context.CONTEXT_ENV: str(explicit_ctx),
            git_credentials.SELECTOR_ENV: str(selector_in_machinery),
        })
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
    ],
)
def test_live_bwrap_all_layouts_survive_host_atomic_replace_and_hide_staged_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
) -> None:
    """AC-02 (#2518): across implicit and explicit config_dir layouts (separate, shared binding/selector,
    co-located selector, hidden subdir, deeply nested hidden subdir), live bwrap workers keep working
    production readers (config_layer.load_config, git_credentials.load_selector, host_context, and Fleet
    Comms publish/claim/receive/ack) before and after host os.replace, with zero host siblings exposed.

    Defect classes this fails on (including on main):
    - Mount detachment on host os.replace of host.v1.json, selector.yaml, or config override file.
    - Host sibling leakage (staged temp files, unvalidated files, symlinks) under config_dir, selector_dir,
      or host-binding dir.
    - Explicit LU_CONFIG_DIR unprojected or leaking siblings in hidden selector subdirectories.
    """
    if not _bwrap_usable():
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail("unprivileged bubblewrap must be usable on CI to verify #2518")
        pytest.skip("needs a usable unprivileged bubblewrap")

    explicit_config = layout.startswith("explicit_config_dir_")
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

    if layout == "shared_selector_binding":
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
    else:
        selector_dir = tmp_path / "etc-selector"
        selector_dir.mkdir(mode=0o755)

    binding = machinery_dir / "host.v1.json"
    selector = selector_dir / "fleet-selector.yaml"
    cfg_file = config_dir / "review_budget_policy.yaml"

    # Unvalidated host siblings that MUST all be absent inside the sandbox.
    absent_paths: list[Path] = []
    binding_sibling = machinery_dir / "placement.v1.json"
    binding_sibling.write_bytes(b'{"placement":1}\n')
    binding_link = machinery_dir / "placement.link"
    binding_link.symlink_to("placement.v1.json")
    binding_staged = machinery_dir / ".host.v1.json.staged"
    binding_staged.write_bytes(b"staged-binding\n")
    absent_paths.extend([binding_sibling, binding_link, binding_staged])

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

    # Also assert post-replace staged artifacts stay absent.
    post_replace_staged = [
        machinery_dir / ".host.v1.json.post-replace-staged",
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

    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: launch_binding)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, _LAUNCH_SELECTOR))

    proj_env: dict[str, str] = {git_credentials.SELECTOR_ENV: str(selector)}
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

    probe = """\
import errno, json, os, signal, subprocess, sys
from pathlib import Path
signal.alarm(90)
sys.path.insert(0, sys.argv[1])
from lu_machinery import config_layer, host_context
from lu_machinery.common import git_credentials
from lu_machinery.dispatcher import write_boundary

binding = Path(sys.argv[2])
selector = Path(sys.argv[3])
cfg_file = Path(sys.argv[4])
scratch_fleet = sys.argv[5]
must_be_absent = [Path(item) for item in json.loads(sys.argv[6])]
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
    claim_data = json.loads(claim.stdout) if claim.returncode == 0 else {}
    recv = run_fc("deliveries", "receive", "--root", scratch_fleet, "--recipient", "claude-cto", "--worker-id", "claude-cto")
    recv_data = json.loads(recv.stdout) if recv.returncode == 0 else {}
    delivery = recv_data.get("delivery") or {}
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
        "agy_projected": write_boundary._agy_projected_host_binding(os.environ),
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
        "recv_body": delivery.get("body", "").strip(),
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
for target in (binding, binding.with_name("new"), selector, selector.with_name("new"), cfg_file, cfg_file.with_name("new")):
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
    if explicit_config:
        child_env[config_layer.CONFIG_DIR_ENV] = str(config_dir)

    proc = subprocess.Popen(
        [
            str(bwrap), "--dev-bind", "/", "/", *argv,
            "--unshare-pid", "--proc", "/proc", "--die-with-parent",
            "--", sys.executable, "-I", "-c", probe, repo_root,
            str(binding), str(selector), str(cfg_file), str(scratch_fleet),
            json.dumps([str(p) for p in absent_paths]),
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

        # Atomically replace every projected host file with group-writable (0664) different content,
        # and also leave unvalidated staged siblings behind on the host.
        for target, replacement_bytes, leftover_staged in (
            (binding, b'{"schema":"machinery.host.v1","marker":"replaced-on-host"}\n', post_replace_staged[0]),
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
    for phase in ("before", "after"):
        snap = result[phase]
        assert snap["uid_ok"] is True
        assert snap["rdonly"] is True
        assert snap["agy_projected"] is True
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
        assert json.loads(snap["pend_default_out"])["count"] == 0
        assert snap["pub_rc"] == 0, snap["pub_err"]
        assert snap["pend_scratch_rc"] == 0, snap["pend_scratch_out"]
        assert json.loads(snap["pend_scratch_out"])["count"] == 1
        assert snap["claim_rc"] == 0
        assert snap["claim_id"]
        assert snap["claim_fence"] == 1
        assert snap["recv_rc"] == 0
        assert snap["recv_id"] == snap["claim_id"]
        assert snap["recv_fence"] == snap["claim_fence"]
        assert snap["recv_body"] == f"body-{phase}"
        assert snap["ack_rc"] == 0, snap["ack_out"]
        assert json.loads(snap["ack_out"])["state"] == "acknowledged"
        assert snap["unexpected_present"] == []
    assert result["before"]["dev_ino"] == result["after"]["dev_ino"]
    assert result["erofs"] == ["EROFS", "EROFS", "EROFS", "EROFS", "EROFS", "EROFS"]

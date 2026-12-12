"""Explicit read-only AGY inputs are mounted at a fixed path or refused before spawn."""

import hashlib
import json
import os
import select
import shlex
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.common.repo_root import machinery_root
from lu_machinery.dispatcher import agy_sandbox, cli, git, store, worker
from lu_machinery.dispatcher.providers import agy as agy_provider
from tests.dispatcher.test_providers_b import _bind_agy_test_host, _github_meta_path
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.host_context.conftest import host_layout as host_layout


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()


def _linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("reviewed\n")
    _git(repo, "add", "README.md")
    _git(repo, "-c", "user.email=s@example.invalid", "-c", "user.name=S", "commit", "-q", "-m", "base")
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree), "main")
    return repo, worktree


def _bwrap_usable() -> bool:
    if agy_sandbox.unavailable():
        return False
    probe = subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--unshare-net", "--unshare-pid", "--dev", "/dev", "--proc", "/proc", "true"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    return probe.returncode == 0


def _launch(
    tmp_path: Path, worktree: Path, task_id: str, command: list[str], inputs: list[dict]
) -> tuple[list[str], dict]:
    final = tmp_path / f"{task_id}.result"
    argv = [
        sys.executable,
        "-I",
        "-c",
        agy_sandbox._BOOTSTRAP,
        str(machinery_root().parent),
        "--task-id",
        task_id,
        "--worktree",
        str(worktree),
        "--scratch",
        str(tmp_path / f"scratch-{task_id}"),
        "--receipt",
        str(agy_sandbox.receipt_file(final)),
    ]
    for item in inputs:
        argv += ["--input", item["path"], "--input-sha256", item["sha256"]]
    argv += ["--", *command]
    app = tmp_path / "agy-home"
    app.mkdir(exist_ok=True)
    (app / "antigravity-oauth-token").write_text("token")
    return argv, {**os.environ, "AGY_APP_DATA_DIR": str(app), "PATH": _github_meta_path(tmp_path)}


def test_refuses_unusable_input_before_spawn(tmp_path, monkeypatch, capsys):
    """Defect class: denied aliases or failed identity checks still start the task."""
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(
        git, "resolve_repo", lambda _key=None: (checkout, {"key": "public", "github": "example/public"})
    )
    monkeypatch.setattr(git, "worktree_plan", lambda *args, **kwargs: (tmp_path / "wt", "agy/input", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", Mock())
    monkeypatch.setattr(worker, "settle_left_worktrees", lambda: None)
    start = Mock()
    monkeypatch.setattr(worker, "start", start)
    packet = tmp_path / "packet.bin"
    packet.write_bytes(b"kept\n")
    inside = checkout / "tracked.txt"
    inside.write_text("inside\n")

    def refuse(extra: list[str], message: str, task_id: str) -> None:
        assert (
            cli.main(
                [
                    "dispatch",
                    "--agent",
                    "agy",
                    "--model",
                    "gemini-4-hydrogen-medium",
                    "--task-id",
                    task_id,
                    "--prompt",
                    "Read the input.",
                    "--mode",
                    "read-only",
                    *extra,
                ]
            )
            == 2
        )
        assert message in capsys.readouterr().err
        start.assert_not_called()
        git.create_worktree.assert_not_called()

    missing = tmp_path / "missing.bin"
    refuse(["--input", str(missing)], "agy_input_refused: not a readable regular file", "missing")
    directory = tmp_path / "dir"
    directory.mkdir()
    refuse(["--input", str(directory)], "agy_input_refused: not a regular file", "directory")
    link = tmp_path / "link.bin"
    link.symlink_to(packet)
    refuse(["--input", str(link)], "agy_input_refused: symlink", "symlink")
    huge = tmp_path / "huge.bin"
    huge.touch()
    os.truncate(huge, agy_sandbox.MAX_INPUT_BYTES + 1)
    refuse(["--input", str(huge)], f"agy_input_refused: larger than {agy_sandbox.MAX_INPUT_BYTES} bytes", "oversize")
    assert (
        cli.main(
            [
                "dispatch",
                "--agent",
                "sol",
                "--model",
                "gpt-6.1-sol",
                "--task-id",
                "other-agent",
                "--prompt",
                "Read the input.",
                "--mode",
                "read-only",
                "--input",
                str(packet),
            ]
        )
        == 2
    )
    assert "agy_input_refused: --input requires --agent agy and --mode read-only" in capsys.readouterr().err
    assert (
        cli.main(
            [
                "dispatch",
                "--agent",
                "agy",
                "--model",
                "gemini-4-hydrogen-medium",
                "--task-id",
                "write-mode",
                "--prompt",
                "Read the input.",
                "--mode",
                "workspace-write",
                "--input",
                str(packet),
            ]
        )
        == 2
    )
    assert "agy_input_refused: --input requires --agent agy and --mode read-only" in capsys.readouterr().err
    refuse(
        ["--input", str(packet), "--input", str(missing)],
        "agy_input_refused: not a readable regular file",
        "partial",
    )
    refuse(["--input", str(inside)], "agy_input_refused: path is inside the primary checkout", "inside")
    too_many = [flag for index in range(9) for flag in ("--input", str(tmp_path / f"{index}.bin"))]
    refuse(too_many, f"agy_input_refused: more than {agy_sandbox.MAX_INPUTS} inputs", "too-many")
    home = tmp_path / "home"
    secret = home / ".ssh" / "token"
    secret.parent.mkdir(parents=True)
    secret.write_text("x")
    monkeypatch.setattr(agy_sandbox.Path, "home", staticmethod(lambda: home))
    refuse(["--input", str(secret)], "agy_input_refused: path is under a credential directory", "credential")
    # Hard links must not let denied bytes enter through an allowed name.
    alias = tmp_path / "credential-alias.bin"
    alias.hardlink_to(secret)
    refuse(["--input", str(alias)], "agy_input_refused: hard link", "credential-hardlink")
    checkout_alias = tmp_path / "checkout-alias.bin"
    checkout_alias.hardlink_to(inside)
    refuse(["--input", str(checkout_alias)], "agy_input_refused: hard link", "checkout-hardlink")
    ordinary = tmp_path / "ordinary.bin"
    ordinary.write_bytes(b"ordinary\n")
    recorded = agy_sandbox.bind_inputs([str(ordinary)], repo_root=checkout)
    ordinary_alias = tmp_path / "ordinary-alias.bin"
    ordinary_alias.hardlink_to(ordinary)
    refuse(["--input", str(ordinary_alias)], "agy_input_refused: hard link", "ordinary-hardlink")
    with pytest.raises(agy_sandbox.Refused, match="agy_input_refused: hard link"):
        agy_sandbox.confirm_inputs(recorded, repo_root=checkout)

    late_packet = tmp_path / "late.bin"
    late_packet.write_bytes(b"late\n")
    original_read_exact = agy_sandbox._read_exact

    def linked_during_read(descriptor, size):
        data = original_read_exact(descriptor, size)
        (tmp_path / "late-alias.bin").hardlink_to(late_packet)
        return data

    with monkeypatch.context() as branch:
        branch.setattr(agy_sandbox, "_read_exact", linked_during_read)
        with pytest.raises(ValueError, match="agy_input_refused: hard link"):
            agy_sandbox.bind_inputs([str(late_packet)], repo_root=checkout)

    # F6: each identity lookup failure refuses before payload reads or spawn.
    original_read = os.read
    with monkeypatch.context() as branch:
        read = Mock(wraps=original_read)
        branch.setattr(os, "read", read)
        for target, message in (
            ("relative.bin", "path changed before read"),
            (str(packet) + " (deleted)", "path changed before read"),
            (str(secret), "path is under a credential directory"),
            (str(inside), "path is inside the primary checkout"),
        ):
            branch.setattr(os, "readlink", lambda _descriptor, target=target: target)
            with pytest.raises(ValueError, match="agy_input_refused: " + message):
                agy_sandbox.bind_inputs([str(packet)], repo_root=checkout)
        branch.setattr(os, "readlink", Mock(side_effect=OSError("unavailable")))
        with pytest.raises(ValueError, match="agy_input_refused: not a readable regular file"):
            agy_sandbox.bind_inputs([str(packet)], repo_root=checkout)
        read.assert_not_called()

    original_stat = os.stat
    stat_calls = 0

    def failed_identity_stat(path, *args, **kwargs):
        nonlocal stat_calls
        # Fail the bind's identity stat, the one that follows symlinks. A no-follow stat is an
        # lstat: Python 3.12's Path.is_symlink() makes one through os.stat, 3.13 and later through os.lstat.
        if path == packet and kwargs.get("follow_symlinks", True):
            stat_calls += 1
            raise OSError("unavailable")
        return original_stat(path, *args, **kwargs)

    with monkeypatch.context() as branch:
        read = Mock(wraps=original_read)
        branch.setattr(os, "read", read)
        branch.setattr(os, "stat", failed_identity_stat)
        with pytest.raises(ValueError, match="agy_input_refused: not a readable regular file"):
            agy_sandbox.bind_inputs([str(packet)], repo_root=checkout)
        assert stat_calls == 1
        read.assert_not_called()

    original_readlink = os.readlink
    monkeypatch.setattr(os, "readlink", lambda _descriptor: "/different/path")
    with pytest.raises(ValueError, match="agy_input_refused: path changed before read"):
        agy_sandbox.bind_inputs([str(packet)], repo_root=checkout)
    monkeypatch.setattr(os, "readlink", original_readlink)
    original = os.fstat

    def mismatched(fd):
        info = original(fd)

        class _Stat:
            st_mode = info.st_mode
            st_ino = info.st_ino + 1
            st_dev = info.st_dev
            st_size = info.st_size
            st_nlink = info.st_nlink

        return _Stat()

    monkeypatch.setattr(os, "fstat", mismatched)
    with pytest.raises(ValueError, match="agy_input_refused: path changed before read"):
        agy_sandbox.bind_inputs([str(packet)], repo_root=checkout)
    start.assert_not_called()
    assert not tasks.exists() or not list(tasks.glob("*.json"))


@pytest.mark.parametrize("directory", ["machinery", "learn-ukrainian"])
def test_custom_xdg_and_linked_home_config_dirs_cannot_bind_as_sandbox_inputs(tmp_path, monkeypatch, directory):
    """Defect class (#2405, F1): the AGY credential-directory refusal checks only the default home config root,
    letting a machinery user config file under a custom XDG_CONFIG_HOME or a linked home config target bind as an
    explicit read-only input, or wrongly blocking a sibling file under XDG_CONFIG_HOME."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    home, xdg, linked_target = tmp_path / "home", tmp_path / "xdg", tmp_path / "linked-home-config"
    home.mkdir()
    linked_target.mkdir()
    monkeypatch.setattr(agy_sandbox.Path, "home", staticmethod(lambda: home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    # Negative 1: file under custom XDG_CONFIG_HOME/{machinery,learn-ukrainian} is refused.
    xdg_secret = xdg / directory / "agy_accounts.json"
    xdg_secret.parent.mkdir(parents=True)
    xdg_secret.write_text("{}")
    with pytest.raises(ValueError, match="agy_input_refused: path is under a credential directory"):
        agy_sandbox.bind_inputs([str(xdg_secret)], repo_root=checkout)

    # Negative 2 (F1): linked HOME/.config/{machinery,learn-ukrainian} target outside HOME is still refused
    # even when XDG_CONFIG_HOME points to a separate root.
    (home / ".config").mkdir(exist_ok=True)
    (home / ".config" / directory).symlink_to(linked_target)
    linked_secret = linked_target / "model-pause.json"
    linked_secret.write_text("{}")
    with pytest.raises(ValueError, match="agy_input_refused: path is under a credential directory"):
        agy_sandbox.bind_inputs([str(linked_secret)], repo_root=checkout)

    # Positive control: sibling file directly under XDG_CONFIG_HOME outside the two config directories binds.
    sibling = xdg / "sibling-input.txt"
    sibling.write_text("public-input\n")
    bound = agy_sandbox.bind_inputs([str(sibling)], repo_root=checkout)
    assert [item["path"] for item in bound] == [str(sibling.resolve())]


def test_agy_directory_grants_mask_descendant_custom_xdg_and_linked_home_config(tmp_path, monkeypatch):
    """Defect class (#2405, F1/R2-agy-overlay-required): an AGY recursive directory grant covering a custom
    XDG_CONFIG_HOME or linked HOME/.config target fails without overlay support, writes into a read-only
    config root, exposes launch-time config or a host-side symlink target created and swapped during a live
    run, or admits a mount inside a user config directory."""
    if not _bwrap_usable():
        pytest.skip("needs a usable unprivileged bubblewrap")
    if os.geteuid() == 0:
        pytest.skip("root writes to 0555 directories")
    home = tmp_path / "home"
    home.mkdir()
    grant = tmp_path / "toolchain-grant"
    grant.mkdir()
    (grant / "node").write_text("node-binary\n")
    xdg = grant / "xdg"
    (xdg / "learn-ukrainian").mkdir(parents=True)
    (xdg / "learn-ukrainian" / "legacy.json").write_text('{"secret":"old"}')
    linked_home_cfg = grant / "linked-home-machinery"
    linked_home_cfg.mkdir()
    (linked_home_cfg / "model-pause.json").write_text('{"paused":true}')
    (home / ".config").mkdir()
    home_link = home / ".config" / "machinery"
    home_link.symlink_to(linked_home_cfg)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    # Read-only xdg root with absent machinery/ entry must project cleanly without --overlay-src or host writes.
    xdg.chmod(0o555)
    try:
        early_proj, late_proj, remount_ro, excluded, projected_parents = agy_sandbox._config_masks_for_mounts(
            [grant], home
        )
        mask_args = [*early_proj, *late_proj, *remount_ro]
        assert "--overlay-src" not in mask_args and "--ro-overlay" not in mask_args
        assert {xdg / "machinery", xdg / "learn-ukrainian", linked_home_cfg} <= set(excluded)
        assert {grant, xdg} <= set(projected_parents)
        assert not os.path.lexists(xdg / "machinery")

        # Live host-side symlink replacement during a running bwrap process must stay invisible inside.
        replacement = grant / "linked-home-machinery-v2"
        probe = (
            "printf 'READY\\n'; /bin/bash -c 'IFS= read -r -t 30 _go' || exit 9; "
            f"test \"$(cat {shlex.quote(str(grant / 'node'))})\" = node-binary && "
            f"! test -e {shlex.quote(str(xdg / 'learn-ukrainian' / 'legacy.json'))} && "
            f"! test -e {shlex.quote(str(xdg / 'machinery'))} && "
            f"! test -e {shlex.quote(str(linked_home_cfg / 'model-pause.json'))} && "
            f"! test -e {shlex.quote(str(replacement / 'rotated.json'))} && "
            f"! mkdir {shlex.quote(str(xdg / 'machinery'))} 2>/dev/null"
        )
        proc = subprocess.Popen(
            [
                "bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
                "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                "--ro-bind", str(grant), str(grant),
                *mask_args,
                "--", "/bin/sh", "-c", probe,
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            assert select.select([proc.stdout], [], [], 30.0)[0], "bwrap handshake timed out"
            ready = proc.stdout.readline()
            assert ready == "READY\n", (ready, proc.stderr.read() if proc.stderr else "")
            replacement.mkdir()
            (replacement / "rotated.json").write_text('{"rotated":true}')
            tmp_link = home / ".config" / ".machinery.next"
            tmp_link.symlink_to(replacement)
            os.replace(tmp_link, home_link)
            proc.stdin.write("GO\n")
            proc.stdin.flush()
            proc.stdin.close()
            _, stderr = proc.communicate(timeout=30)
            assert proc.returncode == 0, stderr
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
    finally:
        xdg.chmod(0o700)

    # Negative controls: a mount inside the active user config directory or an unprojectable root parent refuses fail-closed.
    inside = replacement / "sub"
    inside.mkdir()
    with pytest.raises(agy_sandbox.Refused, match="agy_user_config_would_be_visible_in_sandbox"):
        agy_sandbox._config_masks_for_mounts([inside], home)
    monkeypatch.setenv("XDG_CONFIG_HOME", "/usr")
    with pytest.raises(agy_sandbox.Refused, match="agy_user_config_cannot_be_masked_inside_mount"):
        agy_sandbox._config_masks_for_mounts([Path("/usr")], home)


def test_ro_bind_records_digest(tmp_path, monkeypatch, capsys, configured_roots, host_layout):  # noqa: F811
    """Defect class: the host directory is mounted, the mount is writable, or the digest is not the file bytes."""
    if not _bwrap_usable():
        pytest.skip("needs a usable unprivileged bubblewrap")
    data = b"packet-digest-proof\n"
    packet = tmp_path / "packet.bin"
    packet.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(
        git, "resolve_repo", lambda _key=None: (checkout, {"key": "public", "github": "example/public"})
    )
    monkeypatch.setattr(git, "worktree_plan", lambda *args, **kwargs: (tmp_path / "planned", "agy/input", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", Mock())
    monkeypatch.setattr(worker, "settle_left_worktrees", lambda: None)
    monkeypatch.setattr(agy_sandbox, "unavailable", lambda: None)
    start = Mock(side_effect=lambda spec, record, prompt, timeout: store.create(record, prompt))
    monkeypatch.setattr(worker, "start", start)
    assert (
        cli.main(
            [
                "dispatch",
                "--agent",
                "gemini",
                "--model",
                "gemini-4-hydrogen-medium",
                "--task-id",
                "agy-input",
                "--prompt",
                "Read /agy-inputs/0 and report its sha256.",
                "--mode",
                "read-only",
                "--research-task-family",
                "dispatcher",
                "--input",
                str(packet),
            ]
        )
        == 0
    ), capsys.readouterr().err
    spec = start.call_args.args[0]
    record = store.read("agy-input")
    saved = json.loads(record["options"]["inputs"])
    assert saved == [
        {
            "bytes": len(data),
            "index": 0,
            "mount": f"{agy_sandbox.INPUT_MOUNT}/0",
            "path": str(packet.resolve()),
            "sha256": digest,
        }
    ]
    assert "input" not in record["options"]
    invocation = agy_provider.build(spec, {})
    assert invocation.argv[invocation.argv.index("--input-sha256") + 1] == digest
    assert invocation.argv[invocation.argv.index("--input") + 1] == str(packet.resolve())
    added = [invocation.argv[index + 1] for index, arg in enumerate(invocation.argv) if arg == "--add-dir"]
    assert agy_sandbox.INPUT_MOUNT in added

    # The dispatch half replaced the bubblewrap check. Restore it before the real mount.
    monkeypatch.undo()
    _bind_agy_test_host(monkeypatch, host_layout, configured_roots.product)
    repo, worktree = _linked_worktree(tmp_path)
    bound = agy_sandbox.bind_inputs([str(packet)], repo_root=repo)
    mount = f"{agy_sandbox.INPUT_MOUNT}/0"
    script = (
        f"sleep 0.4; "
        f"test ! -e {shlex.quote(str(packet.resolve()))} || exit 3; "
        f"test ! -e {agy_sandbox.INPUT_MOUNT}/not-provided || exit 4; "
        f'test "$(ls -A {agy_sandbox.INPUT_MOUNT})" = 0 || exit 7; '
        f"cat {mount} || exit 5; "
        f"echo x >> {mount} && exit 6; "
        "exit 0"
    )
    task_id = "agy-ro-input"
    argv, env = _launch(tmp_path, worktree, task_id, ["/bin/sh", "-c", script], bound)
    run = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=worktree)
    copy = tmp_path / f"scratch-{task_id}" / "inputs" / "0"
    deadline = time.time() + 30
    while time.time() < deadline and not copy.is_file() and run.poll() is None:
        time.sleep(0.05)
    assert copy.is_file()
    assert copy.read_bytes() == data
    assert copy.stat().st_ino != packet.stat().st_ino
    packet.write_bytes(b"mutated-after-copy\n")
    stdout, stderr = run.communicate(timeout=90)
    receipt_path = agy_sandbox.receipt_file(tmp_path / f"{task_id}.result")
    receipt = json.loads(receipt_path.read_text())
    assert (run.returncode, receipt["status"]) == (0, "ran"), (receipt.get("reason"), stderr.decode()[-800:])
    assert stdout == data
    assert packet.read_bytes() == b"mutated-after-copy\n"
    assert receipt["canary"]["passed"] is True
    assert receipt["inputs"] == [{"bytes": len(data), "mount": mount, "sha256": digest}]
    head = receipt["input"]["start"]["head"]
    proof_record = {
        "worktree_base_sha": head,
        "options": {"inputs": json.dumps(bound, separators=(",", ":"), sort_keys=True)},
    }
    receipt["egress_overflow_count"] = 7
    receipt_path.write_text(json.dumps(receipt))
    summary, count, error = agy_sandbox.verify(tmp_path / f"{task_id}.result", task_id, proof_record)
    assert error is None and isinstance(count, int)
    assert summary["egress_overflow_count"] == 7
    proof_record["options"]["inputs"] = json.dumps([{**bound[0], "sha256": "0" * 64}])
    _summary, count, error = agy_sandbox.verify(tmp_path / f"{task_id}.result", task_id, proof_record)
    assert count is None and error == "agy_read_only_boundary: input digest mismatch"


def test_read_only_agy_cannot_read_sibling_task_records(tmp_path, monkeypatch, configured_roots, host_layout):  # noqa: F811
    """Defect class: the task store exposes sibling records, results, or artifacts."""
    if not _bwrap_usable():
        pytest.skip("needs a usable unprivileged bubblewrap")
    _, worktree = _linked_worktree(tmp_path)
    state = Path(host_layout.data["state_root"]).rename(tmp_path / "state with spaces")
    tasks = state / "batch_state/tasks"
    host_layout.data["state_root"] = str(state)
    _bind_agy_test_host(monkeypatch, host_layout, configured_roots.product)
    own = tasks / "agy-mask.inputs" / "packet.txt"
    own.parent.mkdir()
    own.write_text("own packet\n")
    for entry in ("agy-mask.json", "sibling.json", "sibling.result", "sibling.artifacts/notes.txt"):
        path = tasks / entry
        path.parent.mkdir(exist_ok=True)
        path.write_text("fixture\n")

    # Defect class: the read-only AGY guard loses its runtime inputs or treats a missing projection as approval.
    payload = shlex.quote(json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "printf safe"}}}))
    allow_decision = shlex.quote('"decision": "allow"')
    deny_decision = shlex.quote('"decision": "deny"')
    hook = '"$LU_PYTHON" -I -m lu_machinery.agent_runtime.agy_hook_config --run-hook agy-secret-print'
    script = (
        'set -eu; '
        'grep -q "machinery.sandbox-state.v1" "$LU_HOST_CONTEXT"; '
        f'test "$(stat -c %a {shlex.quote(str(state))})" = 700; '
        f'if touch {shlex.quote(str(state / "unexpected"))} 2>/dev/null; then exit 3; fi; '
        f'test ! -e {shlex.quote(str(host_layout.file))}; '
        'test "$(ls -A "$LU_TASKS_DIR")" = agy-mask.inputs; '
        f'test "$LU_PYTHON" = {shlex.quote(sys.executable)}; '
        'test "$LU_PYTHON" = "$LEARN_UKRAINIAN_PYTHON"; '
        f'test "$LU_PRODUCT_ROOT" = {shlex.quote(host_layout.data["repos"]["public"])}; '
        f'allowed=$(printf %s {payload} | {hook}); '
        f'printf "%s\\n" "$allowed" | grep -q {allow_decision}; '
        f'denied=$(printf %s {payload} | env -u LU_HOST_CONTEXT {hook}); '
        f'printf "%s\\n" "$denied" | grep -q {deny_decision}; '
        'cat "$LU_TASKS_DIR/agy-mask.inputs/packet.txt" README.md'
    )
    argv, env = _launch(tmp_path, worktree, "agy-mask", ["/bin/sh", "-c", script], [])
    run = subprocess.run(argv, env=env, cwd=worktree, capture_output=True, text=True, timeout=90, check=False)
    assert run.returncode == 0, run.stderr
    assert run.stdout == "own packet\nreviewed\n"


def test_read_only_agy_writes_only_its_own_task_artifacts(tmp_path, monkeypatch, configured_roots, host_layout):  # noqa: F811
    """Defect class: a read-only AGY report is lost with the scratch because its own ``.artifacts`` is read-only,
    or the grant reaches further: another task's artifacts, the task store or the checkout become writable."""
    if not _bwrap_usable():
        pytest.skip("needs a usable unprivileged bubblewrap")
    _, worktree = _linked_worktree(tmp_path)
    _bind_agy_test_host(monkeypatch, host_layout, configured_roots.product)
    tasks = Path(os.environ["LU_TASKS_DIR"])
    task_id = "agy-art"
    (tasks / f"{task_id}.json").write_text(json.dumps(
        {"task_id": task_id, "mode": "read-only", "status": "running", "run_nonce": "2" * 32}))
    other = tasks / "sibling.artifacts"
    other.mkdir()
    (other / "kept.txt").write_text("sibling\n")
    own = tasks / f"{task_id}.artifacts"
    script = (
        "set -u; "
        f'printf report > {shlex.quote(str(own / "report.md"))} || exit 3; '
        f'printf x > {shlex.quote(str(other / "kept.txt"))} && exit 4; '
        f'mkdir {shlex.quote(str(tasks / "sibling2.artifacts"))} && exit 5; '
        "printf x >> README.md && exit 6; "
        "exit 0"
    )
    argv, env = _launch(tmp_path, worktree, task_id, ["/bin/sh", "-c", script], [])
    argv.insert(argv.index("--"), "--task-artifacts")
    run = subprocess.run(argv, env=env, cwd=worktree, capture_output=True, text=True, timeout=90, check=False)
    receipt = json.loads(agy_sandbox.receipt_file(tmp_path / f"{task_id}.result").read_text())
    assert (run.returncode, receipt["status"]) == (0, "ran"), (receipt.get("reason"), run.stderr[-800:])
    assert receipt["canary"]["passed"] is True
    assert (own / "report.md").read_text() == "report"  # after the launcher removed its scratch
    assert not (tmp_path / f"scratch-{task_id}").exists()
    assert receipt["task_artifacts"]["inode"] == own.stat().st_ino and own.stat().st_mode & 0o777 == 0o700
    assert (other / "kept.txt").read_text() == "sibling\n" and not (tasks / "sibling2.artifacts").exists()
    assert (worktree / "README.md").read_text() == "reviewed\n"


def test_refuses_when_digest_changes_before_start(tmp_path, monkeypatch):
    """Defect class: a swapped file is still mounted."""
    repo, worktree = _linked_worktree(tmp_path)
    packet = tmp_path / "packet.bin"
    packet.write_bytes(b"before\n")
    bound = agy_sandbox.bind_inputs([str(packet)], repo_root=repo)
    packet.write_bytes(b"after\n")
    app = tmp_path / "agy-home"
    app.mkdir()
    (app / "antigravity-oauth-token").write_text("token")
    monkeypatch.setenv("AGY_APP_DATA_DIR", str(app))
    marker = tmp_path / "ran"
    task_id = "digest-change"
    argv, _env = _launch(tmp_path, worktree, task_id, ["/bin/sh", "-c", f"touch {marker}"], bound)
    assert agy_sandbox.main(argv[argv.index("--task-id") :]) == agy_sandbox.REFUSED
    receipt = json.loads(agy_sandbox.receipt_file(tmp_path / f"{task_id}.result").read_text())
    assert receipt["status"] == "refused"
    assert receipt["reason"] == "agy_input_refused: digest changed before start"
    assert not marker.exists()
    assert not (tmp_path / f"scratch-{task_id}").exists()


def test_tool_results_survive_scratch_delete(tmp_path: Path) -> None:
    """The export is written before scratch removal, and a missing file is marked file_removed."""
    conversation = "7cd3ba85-817f-4a03-8223-1ff39ca42419"
    scratch = tmp_path / "scratch"
    app = scratch / "runtime" / "home" / ".gemini" / "antigravity-cli"
    kept = app / "brain" / conversation / ".system_generated" / "steps" / "34" / "output.txt"
    kept.parent.mkdir(parents=True)
    kept.write_text("kept body", encoding="utf-8")
    # AGY saves a normal-sized step with its two-line metadata header (68 bytes); a large one
    # without it. The export drops exactly that header, so offsets match the transcript text.
    header = "Created At: 2026-12-01T18:58:12Z\nCompleted At: 2026-12-01T18:58:20Z\n"
    with_header = kept.parent.parent / "35" / "output.txt"
    with_header.parent.mkdir()
    with_header.write_text(header + "телефон — ok\n\nCreated At: kept", encoding="utf-8")
    (app / "brain" / conversation / ".system_generated" / "steps" / "44").mkdir()
    (app / "brain" / conversation / ".system_generated" / "steps" / "²").mkdir()
    final = tmp_path / "task.result"
    boundary = agy_sandbox._Boundary.__new__(agy_sandbox._Boundary)
    boundary.args = SimpleNamespace(receipt=str(agy_sandbox.receipt_file(final)), scratch=str(scratch))
    boundary.receipt = {}
    boundary.base = scratch
    boundary.created = True
    boundary.process = boundary.relay = boundary.egress = boundary.fixture = None
    boundary.cleanup()

    assert not scratch.exists()
    export = agy_sandbox.tool_results_file(final)
    payload = json.loads(export.read_text(encoding="utf-8"))
    by_step = {item["step_index"]: item for item in payload["calls"]}
    assert payload["schema"] == "agy-tool-results.v1"
    assert by_step[34]["output"] == "kept body"
    assert by_step[35]["output"] == "телефон — ok\n\nCreated At: kept"
    assert by_step[44]["output_missing"] == "file_removed"

    def event(step: int) -> dict:
        return {
            "event": "step_update",
            "step_update": {
                "conversation_id": conversation,
                "state": "DONE",
                "step_index": step,
                "tool_name": "call_mcp_tool",
                "tool_info": {
                    "parameters": {"ServerName": "sources", "ToolName": "search_text", "Arguments": "{}"},
                },
            },
        }

    stdout = tmp_path / "stdout.log"
    stdout.write_text(json.dumps(event(34)) + "\n" + json.dumps(event(44)) + "\n", encoding="utf-8")
    retained, missing = agy_sandbox.apply_tool_results(stdout, final, "i12339-tool-results")
    lines = [json.loads(line) for line in stdout.read_text(encoding="utf-8").splitlines()]
    assert (retained, missing) == (1, 1)
    assert lines[0]["step_update"]["tool_info"]["output"] == "kept body"
    assert lines[1]["step_update"]["tool_info"]["output_missing"] == "file_removed"
    assert not export.exists()


pytestmark = pytest.mark.usefixtures("configured_roots")

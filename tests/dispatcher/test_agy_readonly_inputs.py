"""Explicit read-only AGY inputs are mounted at a fixed path or refused before spawn."""

import hashlib
import json
import os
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
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from tests.dispatcher.test_providers_b import _bind_agy_test_host, _github_meta_path
from tests.dispatcher.test_write_boundary import _HIDDEN_SYSTEM, _PAGE_CHECK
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
    while time.time() < deadline and run.poll() is None and not (copy.is_file() and copy.read_bytes() == data):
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
        'test -d "$LU_TASK_SCRATCH"; '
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


def test_parent_wait_recovers_only_its_own_sealed_read_only_reply(tmp_path, monkeypatch):
    """A done non-review child loses its report, or leaks it to another run or repository."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "writer")
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)
    body = b"review notes\r\n"
    parent = dict(task_id="writer", run_nonce="p1", status="running", schema_version=2, repository_id="org/repo")
    child = dict(task_id="reader", run_nonce="c1", status="done", schema_version=2, repository_id="org/repo",
                 agent="agy", mode="read-only", parent_task_id="writer", parent_run_nonce="p1",
                 result_sha256=hashlib.sha256(body).hexdigest())
    (tmp_path / "reader.result").write_bytes(body)

    def wait(*, holder=parent, task=child, nonce="c1"):
        (tmp_path / "writer.json").write_text(json.dumps(holder))
        (tmp_path / "reader.json").write_text(json.dumps(task))
        return worker.wait("reader", nonce, reply=True)[0]

    assert wait()["result"].encode() == body
    assert "result" not in worker.wait("reader", "c1")[0]
    assert wait(nonce=None)["result_unavailable"] == "run_nonce_required"
    for changed in (dict(run_nonce="p2"), dict(status="done"), dict(settling_at="now"), dict(repository_id="org/other")):
        assert "result" not in wait(holder={**parent, **changed})
    for changed in (dict(parent_task_id="other"), dict(parent_run_nonce=None), dict(mode="workspace-write"),
                    dict(status="failed"), dict(review_attempt={}), dict(pr=1), dict(result_sha256=None)):
        assert "result" not in wait(task={**child, **changed})
    (tmp_path / "reader.result").write_bytes(b"other run")
    assert "digest_mismatch" in wait()["result_unavailable"]


def test_agy_unreachable_delivery_tool_in_sandbox(tmp_path, monkeypatch, configured_roots, host_layout):  # noqa: F811
    """A read-only AGY launch loses its Fleet command or cannot receive and ack its own reply."""

    if not _bwrap_usable():
        pytest.skip("needs a usable unprivileged bubblewrap")
    _, worktree = _linked_worktree(tmp_path)
    _bind_agy_test_host(monkeypatch, host_layout, configured_roots.product)
    tasks = Path(os.environ["LU_TASKS_DIR"])
    parent, child = "lesson-writer", "agy-reader"
    for task, mode in ((parent, "workspace-write"), (child, "read-only")):
        record = dict(task_id=task, mode=mode, status="running", run_nonce="2" * 32)
        if task == child:
            record.update(parent_task_id=parent, initiator="different-seat")
        (tasks / f"{task}.json").write_text(json.dumps(record))
    plane = Path(os.environ["FLEET_COMMS_ROOT"])

    # The host launches via a moving release pointer. Only the pinned venv is mounted.
    current = tmp_path / "current"
    current.symlink_to(Path(sys.executable).parents[1], target_is_directory=True)
    python = str(current / "bin" / Path(sys.executable).name)
    host_layout.data["runtime"]["python"] = python
    host_layout.data["products"]["public"]["python"] = python
    host_layout.write()
    monkeypatch.setenv("LU_PYTHON", python)
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", python)

    def fleet(*args):
        proc = subprocess.run([python, "-I", "-m", "lu_machinery.fleet_comms", *args],
                              capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    fleet("channel", "create", "cto")
    fleet("channel", "publish", "cto", "answer", "--sender", parent, "--recipient", child,
          "--idempotency-key", "answer")

    script = f"""
        set -eu
        test -x "$LU_PYTHON" || {{ echo "LU_PYTHON unreachable" >&2; exit 127; }}
        test ! -e {shlex.quote(str(plane))}
        "$LU_PYTHON" -I - <<'PY'
import json
from lu_machinery.dispatcher.write_boundary import broker_call
for verb in ("github-read", "test-slots-release-verify", "review-dispatch", "review-wait",
             "turn-dispatch", "turn-cancel", "supervisor-liveness"):
    refused = broker_call(verb, {{}})
    assert refused["returncode"] == 2 and "verb is not one of fleet-publish" in refused["stderr"]
assert broker_call("fleet-deliveries", {{}})["returncode"] == 2
assert broker_call("fleet-deliveries", {{"task": "{parent}", "verb": "receive"}})["returncode"] == 2
reply = broker_call("fleet-deliveries", {{"task": "{child}", "verb": "receive"}})
assert reply["returncode"] == 0, reply["stderr"]
delivery = json.loads(reply["stdout"])["delivery"]
assert delivery["body"] == "answer"
ack = {{"verb": "ack", "delivery_id": delivery["delivery_id"], "fence_token": delivery["fence_token"]}}
assert broker_call("fleet-deliveries", dict(ack, task="{parent}"))["returncode"] == 2
result = broker_call("fleet-deliveries", dict(ack, task="{child}"))
assert result["returncode"] == 0, result["stderr"]
assert json.loads(result["stdout"])["state"] == "acknowledged"
PY
        publish() {{
            printf %s 'lesson report' | "$LU_PYTHON" -I -m lu_machinery.fleet_comms channel publish cto - \
                --sender {child} --source cto --recipient "$1" --idempotency-key example
        }}
        if publish different-seat; then exit 3; fi
        publish {parent}
        if publish {parent}; then exit 4; fi
    """
    argv, env = _launch(tmp_path, worktree, child, ["/bin/sh", "-c", script], [])
    argv[0] = python
    argv.insert(argv.index("--"), "--task-artifacts")
    run = subprocess.run(argv, env=env, cwd=worktree, capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stderr
    assert "recipient must be its dispatcher" in run.stderr
    assert "already been attempted" in run.stderr
    received = fleet("deliveries", "receive", "--recipient", parent, "--worker-id", parent)
    assert received["delivery"]["body"] == "lesson report"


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


@pytest.fixture
def agy_not_found_stream():
    """Redacted AGY terminal failure after a completed command."""
    message = "NOT_FOUND (code 404): Requested entity was not found."
    events = [
        {"event": "step_update", "step_update": {
            "step_type": "tool", "step_index": 16, "state": "ACTIVE", "tool_name": "run_command",
        }},
        {"event": "step_update", "step_update": {
            "step_type": "tool", "step_index": 16, "state": "DONE", "tool_name": "run_command",
        }},
        {"event": "step_update", "step_update": {
            "step_type": "error_message", "step_index": 17, "state": "DONE",
        }},
        {"event": "result", "result": {"status": "ERROR", "error": message, "finished_reason": "error"}},
    ]
    diagnostic = {
        "status": "NOT_FOUND", "error_code": 404, "code_kind": "http", "retryable": False,
        "error_id": "redacted-id", "short_error": message,
    }
    return events, diagnostic


_AGY_MODEL_REQUEST = (
    "I0102 03:04:05.123456     123 http_helpers.go:824] URL: "
    "https://provider.example/v1internal:streamGenerateContent?alt=sse "
    "Trace: redacted-trace ResponseID: redacted-response\n"
)


@pytest.mark.parametrize(("provider_log", "error_detail", "operation"), [
    pytest.param(
        _AGY_MODEL_REQUEST, "", "model generation (streamGenerateContent)", id="recognized-provider-log",
    ),
    pytest.param("", "", "operation unknown", id="no-request"),
    pytest.param(
        _AGY_MODEL_REQUEST.replace("http_helpers.go", "errorreport.go"), "", "operation unknown", id="wrong-log-source",
    ),
    pytest.param(_AGY_MODEL_REQUEST.rstrip("\n"), "", "operation unknown", id="incomplete-log-record"),
    pytest.param("", _AGY_MODEL_REQUEST, "operation unknown", id="log-shaped-stderr"),
    pytest.param(
        "", "  POST /v1internal:streamGenerateContent\n", "operation unknown", id="multiline-error-payload",
    ),
    pytest.param(
        "", "Error: POST /v1internal:streamGenerateContent\n", "operation unknown", id="capitalized-error-payload",
    ),
])
def test_agy_terminal_not_found_reports_only_an_allowlisted_operation(
    tmp_path, agy_not_found_stream, provider_log, error_detail, operation,
):
    """Defect class: a missing resource loses its operation or leaks a provider identifier."""
    events, diagnostic = agy_not_found_stream
    stdout = "\n".join(map(json.dumps, events)) + "\n"
    stderr = f"error: {diagnostic['short_error']}\n{error_detail}AGY_ERROR: {json.dumps(diagnostic)}\n"
    log = tmp_path / "provider.log"
    observe = agy_provider.model_request_observer(["--log-file", str(log)], structured=True)
    if provider_log:
        log.write_text(provider_log)

    parsed = agy_provider.parse(stdout, stderr, 3, None, observe_model_request=observe)

    error = parsed.error or ""
    assert error.startswith("agy:")
    assert "NOT_FOUND" in error and "HTTP 404" in error
    assert "error_message" in error and operation in error
    assert "redacted-id" not in error and "redacted-trace" not in error and "redacted-response" not in error
    assert "POST" not in error and "provider.example" not in error
    assert not parsed.rate_limited
    assert parsed.start_refusal is None


@pytest.mark.parametrize("fresh_request", [True, False], ids=["current-launch", "previous-launch-only"])
def test_agy_worker_attributes_only_a_request_from_this_launch(
    tmp_path, monkeypatch, agy_not_found_stream, fresh_request,
):
    """Defect class: settlement loses the provider-log signal or attributes a stale request."""
    events, diagnostic = agy_not_found_stream
    repo, _ = _linked_worktree(tmp_path)
    tasks = tmp_path / "tasks"
    (tasks / "logs").mkdir(parents=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agy_sandbox, "verify", lambda *_args: ({}, None, None))
    monkeypatch.setattr(agy_sandbox, "unavailable", lambda: None)
    monkeypatch.setattr(agy_sandbox, "scratch", lambda _task_id: tmp_path / "provider-scratch")
    log = tmp_path / "provider.log"
    log.write_text(_AGY_MODEL_REQUEST)
    stream = "\n".join(map(json.dumps, events)) + "\n"
    diagnostic_line = f"AGY_ERROR: {json.dumps(diagnostic)}\n"
    request_line = _AGY_MODEL_REQUEST if fresh_request else "housekeeping\n"
    code = (
        "import sys\n"
        "with open(sys.argv[2], 'a') as log:\n"
        f"    log.write({request_line!r})\n"
        f"sys.stdout.write({stream!r})\n"
        f"sys.stderr.write({diagnostic_line!r})\n"
        "sys.exit(3)\n"
    )
    monkeypatch.setattr(worker.runtime_context, "build", lambda _spec, env: Invocation(
        [sys.executable, "-c", code, "--log-file", str(log)], None, env, None,
    ))
    spec = TaskSpec(
        "agy-missing-resource", "agy", "gemini-4-neon-high", None, "read-only", repo,
        tmp_path / "source.prompt", tasks / "agy-missing-resource.result",
    )
    spec.prompt_file.write_bytes(b"Replay the fixture.")
    record = store.new_record(spec, {"key": "public", "github": "example/fixture"}, "main",
                              _git(repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(tasks / "agy-missing-resource.prompt")
    path = store.create(record, b"Replay the fixture.")

    worker.supervise(path)

    settled = json.loads(path.read_text())
    assert settled["status"] == "failed"
    assert "NOT_FOUND (HTTP 404)" in settled["error"]
    operation = "model generation (streamGenerateContent)" if fresh_request else "operation unknown"
    assert operation in settled["error"]


@pytest.mark.parametrize(("section", "field", "value"), [
    pytest.param("result", "status", "FAILED", id="terminal-status"),
    pytest.param("diagnostic", "status", "OTHER", id="diagnostic-status"),
    pytest.param("diagnostic", "code_kind", "grpc", id="code-kind"),
    pytest.param("diagnostic", "error_code", 403, id="code-value"),
    pytest.param("diagnostic", "error_code", 404.0, id="code-type"),
    pytest.param("step", "step_type", "tool", id="last-step"),
    pytest.param("result", "error", "Different terminal failure", id="terminal-prefix"),
])
def test_agy_terminal_not_found_near_miss_stays_unclassified(agy_not_found_stream, section, field, value):
    """Defect class: a different terminal failure is labeled HTTP 404."""
    events, diagnostic = agy_not_found_stream
    sections = {"step": events[-2]["step_update"], "result": events[-1]["result"], "diagnostic": diagnostic}
    sections[section][field] = value
    stdout = "\n".join(map(json.dumps, events)) + "\n"
    parsed = agy_provider.parse(stdout, f"AGY_ERROR: {json.dumps(diagnostic)}\n", 3, None)

    assert "terminal result unsuccessful" in (parsed.error or "")
    assert "HTTP 404" not in (parsed.error or "")
    assert not parsed.rate_limited


def test_agy_terminal_not_found_does_not_override_capacity_code(agy_not_found_stream):
    """Defect class: a rate-limited run is reported as an ordinary terminal failure."""
    events, diagnostic = agy_not_found_stream
    diagnostic["error_code"] = 429
    stdout = "\n".join(map(json.dumps, events)) + "\n"
    parsed = agy_provider.parse(stdout, f"AGY_ERROR: {json.dumps(diagnostic)}\n", 3, None)

    assert parsed.rate_limited
    assert "quota or capacity limit (429)" in (parsed.error or "")


pytestmark = pytest.mark.usefixtures("configured_roots")


def test_read_only_agy_checks_a_built_page_in_the_sandboxed_browser(
    tmp_path, monkeypatch, configured_roots, host_layout):  # noqa: F811
    """Defect class: AGY's own boundary leaves a page review without a browser (#3154)."""
    if not _bwrap_usable():
        pytest.skip("needs a usable unprivileged bubblewrap")
    _, worktree = _linked_worktree(tmp_path)
    _bind_agy_test_host(monkeypatch, host_layout, configured_roots.product)
    tasks, task_id = Path(os.environ["LU_TASKS_DIR"]), "agy-page"
    (tasks / f"{task_id}.json").write_text(json.dumps(
        {"task_id": task_id, "mode": "read-only", "status": "running", "run_nonce": "2" * 32, "parent_task_id": "asker"}))
    site = worktree / "dist"
    site.mkdir()
    (site / "index.html").write_text("<script>document.title = 'built-' + innerWidth</script>")
    check = worktree / "check.py"
    check.write_text(_PAGE_CHECK)
    _git(worktree, "add", "-A")
    _git(worktree, "-c", "user.email=s@example.invalid", "-c", "user.name=S", "commit", "-q", "-m", "site")
    root = str(machinery_root().parent)
    start = f"import sys; sys.path.insert(0, {root!r}); from lu_machinery.ops.page_browser import main; raise SystemExit(main())"
    argv, env = _launch(tmp_path, worktree, task_id, [
        "/bin/bash", "-c", 'exec "$LU_PYTHON" -c "$0" --directory "$1" -- "$LU_PYTHON" "$2" "${@:3}"',
        start, str(site), str(check), root, str(tmp_path / "agy-home/antigravity-oauth-token"), *_HIDDEN_SYSTEM], [])
    argv.insert(argv.index("--"), "--task-artifacts")
    run = subprocess.run(argv, env=env, cwd=worktree, capture_output=True, text=True, timeout=90, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    pages = json.loads(next(line for line in run.stdout.splitlines() if line.startswith("PAGES")).removeprefix("PAGES "))
    assert pages["titles"] == ["built-390", "built-1440"]
    assert ["ERR_FILE_NOT_FOUND" in text for text in pages["private"]] == [True] * (1 + len(_HIDDEN_SYSTEM)), pages["private"]


def test_read_only_agy_sandbox_creates_and_exports_task_scratch(tmp_path, monkeypatch, configured_roots, host_layout):  # noqa: F811
    """Defect class (#3198): read-only AGY sandbox omits LU_TASK_SCRATCH, so reviewers trying to use
    $LU_TASK_SCRATCH inside the sandbox have no path."""
    _, worktree = _linked_worktree(tmp_path)
    _bind_agy_test_host(monkeypatch, host_layout, configured_roots.product)
    task_id = "agy-scratch-env"
    scratch_dir = tmp_path / f"scratch-{task_id}"
    captured: dict[str, object] = {}

    class _AbortAfterInspect(BaseException):
        pass

    real_popen = agy_sandbox.subprocess.Popen

    def fake_popen(argv, *args, **kwargs):
        if any("canary.py" in str(arg) for arg in argv):
            captured["env"] = dict(kwargs["env"])
            captured["task_dir_exists"] = (scratch_dir / "runtime" / "tmp" / "task").is_dir()
            raise _AbortAfterInspect("stop before bwrap exec")
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(agy_sandbox.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(agy_sandbox, "_GhBroker", lambda *_a, **_kw: None)
    monkeypatch.setattr(agy_sandbox, "MonitorReadEgress", lambda *_a, **_kw: None)
    monkeypatch.setattr(agy_sandbox, "SourcesRelay", lambda *_a, **_kw: None)
    monkeypatch.setattr("lu_machinery.agent_runtime.sources_read_only.sources_tool_sets", lambda: ((), ()))
    monkeypatch.setattr("lu_machinery.dispatcher.write_boundary.github_networks", lambda: ())
    monkeypatch.setattr("lu_machinery.agent_runtime.agy_accounts.default_state_projected", lambda: False)
    monkeypatch.setattr(
        "lu_machinery.review.isolation.prepare_host_sandbox",
        lambda **_kw: SimpleNamespace(state_context=None, read_roots=(), binary=Path("/usr/bin/bwrap")),
    )
    monkeypatch.setattr(
        "lu_machinery.review.isolation.wrap_argv_with_sandbox",
        lambda inner, _sandbox, **_kw: list(inner),
    )

    argv, env = _launch(tmp_path, worktree, task_id, ["/bin/sh", "-c", "true"], [])
    for k, v in env.items():
        if k in ("AGY_APP_DATA_DIR", "PATH"):
            monkeypatch.setenv(k, v)
    with pytest.raises(_AbortAfterInspect):
        agy_sandbox.main(argv[argv.index("--task-id"):])

    assert captured["task_dir_exists"] is True
    sandbox_env = captured["env"]
    assert isinstance(sandbox_env, dict)
    assert sandbox_env["TMPDIR"] == str(scratch_dir / "runtime" / "tmp")
    assert sandbox_env["LU_TASK_SCRATCH"] == str(scratch_dir / "runtime" / "tmp" / "task")
    # Scratch is removed even when the run breaks off.
    assert not scratch_dir.exists()

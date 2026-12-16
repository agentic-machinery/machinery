"""A write worker placed on a peer reaches main's Fleet Comms authority through the SSH relay."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.fleet_comms import peer_relay
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.fleet_comms.cli import EXIT_ERROR, EXIT_OK, main

PEER = "review-peer"
TASK = "cto-7923-placed"
ALIAS = "main-fleet"


@pytest.fixture
def plane(tmp_path, monkeypatch):
    root = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.setenv("AB_DB_PATH", str(tmp_path / "unused-legacy.db"))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    return root


@pytest.fixture
def tasks(tmp_path, monkeypatch):
    """Main's task store; ``tasks(task_id, status, server)`` writes one record."""
    root = tmp_path / "tasks"
    root.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(root))

    def write(task_id, status="running", server=PEER, **fields):
        record = {"schema_version": 2, "task_id": task_id, "run_nonce": "n", "status": status,
                  "initiator": "claude-cto", "mode": "workspace-write", "owned_paths": ["docs/"], **fields}
        if server is not None:
            record["placement"] = {"server": server, "reason": "--server"}
        (root / f"{task_id}.json").write_text(json.dumps(record))
        return task_id

    return write


def serve(raw, body=b""):
    """Main's half as sshd runs it: the request in SSH_ORIGINAL_COMMAND, the body on stdin."""
    out, err, stdin = io.StringIO(), io.StringIO(), sys.stdin
    real_out, real_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out, err
    try:
        code = peer_relay.serve(PEER, raw, io.BytesIO(body))
    finally:
        sys.stdout, sys.stderr, sys.stdin = real_out, real_err, stdin
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def ssh(monkeypatch, tmp_path):
    """The peer's ssh to main's forced command; records every argv it was given."""
    calls = []
    real = subprocess.run  # the module is shared: main's own git calls keep the real one
    config = tmp_path / "ssh_config"
    config.write_text(f"Host {ALIAS}\n  IdentitiesOnly yes\n  StrictHostKeyChecking yes\n", encoding="utf-8")
    config.chmod(0o600)

    def run(argv, **kwargs):
        if argv[:1] != ["ssh"]:
            return real(argv, **kwargs)
        input = kwargs["input"]
        calls.append(argv)
        assert argv[:6] == ["ssh", "-F", str(config), "-T", "-o", "BatchMode=yes"]
        assert argv[-3:-1] == ["--", ALIAS]
        code, out, err = serve(argv[-1], input or b"")
        monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)  # main's half drops it from this shared process
        return subprocess.CompletedProcess(argv, code, out.encode(), err.encode())

    monkeypatch.setattr(peer_relay.subprocess, "run", run)
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, str(config))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)  # a placed write worker runs outside a boundary
    return calls


def test_placed_worker_publishes_receives_and_acks_on_mains_authority(plane, tasks, ssh, capsys, monkeypatch):
    """Defect class: a placed worker's Fleet publish and receive reach the peer's own empty store
    (channel_not_found), so its messages never reach claude-cto and replies never reach it."""
    tasks(TASK)
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
    monkeypatch.setattr("sys.stdin", io.StringIO("final report"))
    assert main(["channel", "publish", "cto", "-", "--sender", TASK, "--source", "cto",
                 "--recipient", "claude-cto", "--idempotency-key", f"final-{TASK}"]) == EXIT_OK
    published = json.loads(capsys.readouterr().out)
    assert (published["sender"], published["recipient"]) == (TASK, "claude-cto")
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "cto-session")
        assert lease is not None and lease.delivery.message_id == published["message_id"]
        assert service.read_delivery_body(lease.delivery.delivery_id, worker_id="cto-session",
                                          fence_token=lease.fence_token) == "final report"
        service.publish_message(sender="claude-cto", body="grant: docs/", channel="cto", recipients=(TASK,),
                                idempotency_key="reply-1")

    assert main(["deliveries", "receive", "--recipient", TASK, "--worker-id", TASK]) == EXIT_OK
    delivery = json.loads(capsys.readouterr().out)["delivery"]
    assert (delivery["body"], delivery["sender"], delivery["lease_owner"]) == ("grant: docs/", "claude-cto", TASK)
    assert main(["deliveries", "ack", delivery["delivery_id"], "--worker-id", TASK,
                 "--fence-token", str(delivery["fence_token"])]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"
    assert len(ssh) == 3


def published_count(plane):
    with AuthorityService(root=plane) as service:
        return service.store.connection.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0]


_REFUSALS = {
    "other_server": "relay_task_not_placed_here", "settled": "relay_task_not_placed_here",
    "settling": "relay_task_not_placed_here", "unknown_task": "relay_task_not_placed_here",
    "not_placed": "relay_task_not_placed_here", "sender_field": "relay_request_invalid",
    "option_recipient": "relay_request_invalid", "body_too_large": "relay_body_too_large",
    "fence_bool": "relay_request_invalid", "verb_list": "relay_request_invalid",
    "supervisory_kind": "relay_request_invalid", "supervisory_inbox": "relay_recipient_refused",
    "other_seat": "relay_recipient_refused", "foreign_ack": "relay_delivery_not_owned",
}


@pytest.mark.parametrize("case", sorted(_REFUSALS))
def test_relay_acts_only_as_a_live_task_placed_on_its_server(plane, tasks, case):
    """Defect class: a peer's key lets it act beyond a placed worker's own mail on main's authority: publish as
    another identity (a forged sender, an option smuggled into the command line), raise supervisory events, mail
    another seat, acknowledge another recipient's delivery, act for a task it does not run (placed elsewhere,
    settled, settling, unknown), or crash on malformed input instead of a typed refusal."""
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
        foreign = service.publish_message(sender="claude-cto", body="b", channel="cto", recipients=("claude-cto",),
                                          idempotency_key="foreign").delivery_ids[0]
    task = {"other_server": lambda: tasks(TASK, server="other-peer"), "settled": lambda: tasks(TASK, status="done"),
            "settling": lambda: tasks(TASK, settling_at="2026-12-10T15:00:00Z"),
            "not_placed": lambda: tasks(TASK, server=None)}.get(case, lambda: tasks(TASK))()
    request = {"verb": "publish", "task": "cto-0-absent" if case == "unknown_task" else task, "channel": "cto",
               "recipients": ["claude-cto"], "idempotency_key": "k1"}
    body = b"report"
    if case == "sender_field":
        request["sender"] = "claude-cto"
    elif case == "option_recipient":
        request["recipients"] = ["--root=/tmp/elsewhere"]
    elif case == "body_too_large":
        body = b"x" * (peer_relay.BODY_MAX_BYTES + 1)
    elif case == "fence_bool":
        request = {"verb": "ack", "task": task, "delivery_id": "authority-delivery_" + "0" * 32, "fence_token": True}
    elif case == "verb_list":
        request["verb"] = ["publish"]
    elif case == "supervisory_kind":
        request["kind"] = "supervisory_request"
    elif case == "supervisory_inbox":
        request["recipients"] = ["supervisor:epic:9999"]
    elif case == "other_seat":
        request["recipients"] = ["claude-cto", "codex"]
    elif case == "foreign_ack":
        request = {"verb": "ack", "task": task, "delivery_id": foreign, "fence_token": 1}
    code, out, _ = serve(json.dumps(request), body)
    assert (code, json.loads(out)) == (EXIT_ERROR, {"error": _REFUSALS[case], "content_included": False})
    assert published_count(plane) == 1  # only the fixture's own message
    with AuthorityService(root=plane) as service:
        assert service.get_delivery(foreign).state == "queued"


def test_peer_push_hook_reads_the_placed_tasks_scope_from_main(plane, tasks, ssh, monkeypatch, tmp_path):
    """Defect class: a placed worker's pre-push owned-path check reads the peer's own task store, which holds no
    record of the task, so it refuses every push from the peer (a fresh task with no grants included) or misses
    the grants main recorded during the run."""
    from lu_machinery.dispatcher import ownership

    pinned = dict(worktree_base_sha="a" * 40, worktree_start_sha="b" * 40, worktree_base_ref="origin/main",
                  worktree_remote_url="https://github.com/agentic-machinery/machinery.git",
                  worktree_path="/main/side/worktree")
    tasks(TASK, **pinned)  # fresh: no owned_path_grants field until a coordinator grants a path
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path / "peer-checkout"))
    record = ownership._load_record(TASK)
    assert record["worktree_path"] == str(tmp_path / "peer-checkout")
    assert ownership.effective_scope(record) == ["docs/"]
    assert (record["worktree_base_sha"], record["worktree_start_sha"]) == ("a" * 40, "b" * 40)
    grant = {"grant_id": "g1", "task_id": TASK, "run_nonce": "n", "owned_paths": ["tests/x.py"],
             "reason": "coordinator reason", "approval_ref": "message_1"}
    tasks(TASK, owned_path_grants=[grant], **pinned)  # granted on main while the run works
    record = ownership._load_record(TASK)
    assert ownership.effective_scope(record) == ["docs/", "tests/x.py"]
    assert record["owned_path_grants"] == [{"grant_id": "g1", "task_id": TASK, "run_nonce": "n",
                                            "owned_paths": ["tests/x.py"]}]  # only what the hook reads
    tasks(TASK, status="done")
    with pytest.raises(ValueError, match="relay_scope_refused"):  # a settled task's scope is never served
        ownership._load_record(TASK)


def test_peer_review_tooling_attributes_the_placed_workers_commits(plane, tasks, ssh, monkeypatch, tmp_path):
    """Defect class: the placed worker's own commits carry an X-Agent task id whose record lives only on main, so
    resolve-reviewer and the verdict recorder on the peer fail closed with AUTHOR_UNRESOLVED for every placed PR;
    and the relay must never serve another task's record (a PR's earlier authors stay unresolved on the peer)."""
    from lu_machinery.dispatcher import ownership
    from lu_machinery.review import record_cf_verdict

    repository = "agentic-machinery/machinery"
    tasks(TASK, agent="claude", model="claude-opus-5-5", repository=repository)
    tasks("cto-7923-earlier", status="done", server=None, agent="codex", model="gpt-6.2-sol", repository=repository)
    peer_tasks = tmp_path / "peer-tasks"
    peer_tasks.mkdir()
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setattr(record_cf_verdict, "_PLACED_SCOPES", {})

    def attribute(trailer):
        return record_cf_verdict._attribute_trailer("c" * 40, trailer, repository=repository, task_root=peer_tasks)

    assert attribute(f"claude/{TASK}").family == record_cf_verdict.UNKNOWN_AUTHOR_FAMILY  # not placed
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path / "peer-checkout"))
    attributed = attribute(f"claude/{TASK}")
    assert (attributed.family, attributed.source) == ("anthropic", "task-record-relay")
    assert attributed.task_store_id is None  # never a lookup key into the peer's own store
    assert attribute(f"claude/{TASK}").family == "anthropic"
    assert len(ssh) == 1  # one relay call per process, not one per commit
    assert attribute("codex/cto-7923-earlier").family == record_cf_verdict.UNKNOWN_AUTHOR_FAMILY  # fails closed
    assert len(ssh) == 1  # another task's id never reaches the relay
    scope = peer_relay.task_scope(ALIAS, TASK)
    assert set(scope) == set(peer_relay.SCOPE_FIELDS) and "cto-7923-earlier" not in json.dumps(scope)


def test_relay_reply_is_sent_after_the_task_lock_is_released(plane, tasks, monkeypatch):
    """Defect class: main writes the relay reply to a peer that has stopped reading while it holds the task's
    state lock, so settlement of the task waits on the peer."""
    import fcntl

    from lu_machinery.dispatcher import store

    tasks(TASK)
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
        service.publish_message(sender="claude-cto", body="reply", channel="cto", recipients=(TASK,),
                                idempotency_key="r1")
    lock = store.record_path(TASK).with_suffix(".json.lock")
    seen = []

    class Peer(io.StringIO):
        def write(self, text):
            with open(lock, "a+") as handle:  # a second open file: flock conflicts with the relay's own hold
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    seen.append("held")
                else:
                    seen.append("free")
                    fcntl.flock(handle, fcntl.LOCK_UN)
            return super().write(text)

    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    peer = Peer()
    monkeypatch.setattr(sys, "stdout", peer)
    code = peer_relay.serve(PEER, json.dumps({"verb": "receive", "task": TASK}), io.BytesIO(b""))
    monkeypatch.undo()
    assert code == EXIT_OK and json.loads(peer.getvalue())["delivery"]["body"] == "reply"
    assert seen and set(seen) == {"free"}


def test_ssh_uses_per_user_config_via_dash_F_even_when_sandbox_changes_home(tmp_path, monkeypatch):
    """Defect class: peer_relay invokes ssh without -F, so ssh reads system-wide /etc/ssh/ssh_config
    (which fails under unprivileged user namespaces where root-owned files appear as nobody) or fails
    to locate the user's relay config when a sandbox overrides HOME."""
    real_home = tmp_path / "passwd-home"
    ssh_dir = real_home / ".ssh"
    ssh_dir.mkdir(parents=True, mode=0o700)
    config = ssh_dir / "config"
    config.write_text(f"Host {ALIAS}\n  IdentitiesOnly yes\n  StrictHostKeyChecking yes\n", encoding="utf-8")
    config.chmod(0o600)
    sandbox_home = tmp_path / "sandbox-home"
    sandbox_home.mkdir()

    monkeypatch.delenv(peer_relay.SSH_CONFIG_ENV, raising=False)
    monkeypatch.setenv("HOME", str(sandbox_home))
    monkeypatch.setattr(peer_relay.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(real_home)))
    recorded = []

    def fake_run(argv, **kwargs):
        recorded.append(argv)
        return subprocess.CompletedProcess(argv, 0, b'{"delivery": null}\n', b"")

    monkeypatch.setattr(peer_relay.subprocess, "run", fake_run)
    done = peer_relay._ssh(ALIAS, {"verb": "receive", "task": TASK}, None)
    assert done.returncode == 0
    assert recorded == [[
        "ssh", "-F", str(config), "-T", "-o", "BatchMode=yes", "-n", "--",
        ALIAS, json.dumps({"task": TASK, "verb": "receive"}, separators=(",", ":"), sort_keys=True),
    ]]


def test_missing_default_ssh_config_calls_ssh_without_dash_F(tmp_path, monkeypatch):
    """Defect class: when the user has no ~/.ssh/config (e.g. a clean machine or test harness with a
    fake ssh), refusing before invoking ssh breaks existing callers instead of passing ssh through."""
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.delenv(peer_relay.SSH_CONFIG_ENV, raising=False)
    monkeypatch.setattr(peer_relay.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(empty_home)))
    recorded = []

    def fake_run(argv, **kwargs):
        recorded.append(argv)
        return subprocess.CompletedProcess(argv, 0, b'{"delivery": null}\n', b"")

    monkeypatch.setattr(peer_relay.subprocess, "run", fake_run)
    done = peer_relay._ssh(ALIAS, {"verb": "receive", "task": TASK}, None)
    assert done.returncode == 0
    assert recorded == [[
        "ssh", "-T", "-o", "BatchMode=yes", "-n", "--",
        ALIAS, json.dumps({"task": TASK, "verb": "receive"}, separators=(",", ":"), sort_keys=True),
    ]]


@pytest.mark.parametrize(("value", "expected"), [
    ("", "relay_ssh_config_invalid"),
    ("none", "relay_ssh_config_invalid"),
    ("relative/config", "relay_ssh_config_invalid"),
    ("/nonexistent/peer-relay-ssh-config", "relay_ssh_config_missing"),
])
def test_explicit_invalid_or_missing_ssh_config_override_fails_closed(tmp_path, monkeypatch, capsys, value, expected):
    """Defect class: an explicit LU_FLEET_COMMS_SSH_CONFIG override that is empty, relative, 'none'
    or missing silently falls back to system config instead of refusing fail-closed."""
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setattr(peer_relay.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(empty_home)))
    monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, value)
    monkeypatch.setattr(peer_relay.subprocess, "run", lambda *a, **k: pytest.fail("ssh must not start"))

    code = peer_relay.forward(ALIAS, {"verb": "receive", "task": TASK})
    out = capsys.readouterr()
    assert code == EXIT_ERROR
    assert json.loads(out.out) == {"error": expected, "content_included": False}
    assert expected in out.err
    with pytest.raises(ValueError, match=expected):
        peer_relay.task_scope(ALIAS, TASK)
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", TASK)
    with pytest.raises(ValueError, match=expected):
        peer_relay.review_call("review-budget", {"repo": "example/machinery", "pr": 1, "head": "a" * 40})


def test_ssh_exit_255_preserves_ssh_stderr_message_across_relay_callers(tmp_path, monkeypatch, capsys):
    """Defect class: task_scope and review_call discard ssh's own stderr message on exit 255, hiding
    permission, key or host-key failures behind bare unreachable errors."""
    config = tmp_path / "ssh_config"
    config.write_text("", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, str(config))
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", TASK)
    ssh_err = b"Bad owner or permissions on /tmp/example-config\r\n"
    monkeypatch.setattr(
        peer_relay.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 255, b"", ssh_err),
    )

    assert peer_relay.forward(ALIAS, {"verb": "receive", "task": TASK}) == EXIT_ERROR
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"error": "relay_unreachable", "content_included": False}
    assert "Bad owner or permissions on /tmp/example-config" in captured.err

    with pytest.raises(ValueError, match=r"relay_unreachable: Bad owner or permissions on /tmp/example-config"):
        peer_relay.task_scope(ALIAS, TASK)

    monkeypatch.setattr(peer_relay, "task_scope", lambda *_: {"run_nonce": "a" * 32})
    with pytest.raises(ValueError, match=r"relay_review_unreachable: Bad owner or permissions on /tmp/example-config"):
        peer_relay.review_call("review-budget", {"repo": "example/machinery", "pr": 1, "head": "a" * 40})


def test_real_ssh_under_user_namespace_skips_nobody_system_config_and_keeps_user_mode_check(tmp_path, monkeypatch):
    """Defect class: under a user namespace where root-owned /etc/ssh/ssh_config.d/* files appear as
    nobody, ssh without -F fails with 'Bad owner or permissions' while peer_relay._ssh with -F skips
    the system config and still enforces strict permissions on the per-user config, without network."""
    ssh_bin = shutil.which("ssh")
    if ssh_bin is None:
        pytest.skip("ssh client not installed")
    system_conf_dir = Path("/etc/ssh/ssh_config.d")
    if not system_conf_dir.is_dir() or not any(system_conf_dir.glob("*.conf")):
        pytest.skip("no /etc/ssh/ssh_config.d/*.conf present to exercise root-owned include")

    config = tmp_path / "relay_ssh_config"
    config.write_text(
        f"Host {ALIAS}\n"
        "  HostName 127.0.0.1\n"
        "  IdentitiesOnly yes\n"
        "  StrictHostKeyChecking yes\n"
        "  ProxyCommand /bin/false\n",
        encoding="utf-8",
    )
    config.chmod(0o600)

    # Check if we are already inside a user namespace (root-owned files appear as nobody) or can launch bwrap.
    sample_conf = next(system_conf_dir.glob("*.conf"))
    already_unmapped_root = os.stat(sample_conf).st_uid not in (0, os.getuid())
    prefix: list[str] = []
    if not already_unmapped_root:
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            pytest.skip("neither in a user namespace nor is bubblewrap installed")
        probe = subprocess.run(
            [bwrap, "--dev-bind", "/", "/", "--unshare-user", "--", "/bin/true"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if probe.returncode != 0:
            pytest.skip(f"bubblewrap --unshare-user unavailable: {probe.stderr.strip()}")
        prefix = [bwrap, "--dev-bind", "/", "/", "--unshare-user", "--"]

    # Before (without -F): ssh reads /etc/ssh/ssh_config and rejects root-owned include shown as nobody.
    without_f = subprocess.run(
        [*prefix, ssh_bin, "-T", "-o", "BatchMode=yes", "-n", "--", ALIAS, "true"],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert without_f.returncode == 255
    assert "Bad owner or permissions on /etc/ssh/" in without_f.stderr

    # After (peer_relay._ssh with -F): skips system-wide config and executes our alias's ProxyCommand.
    if prefix:
        env = {**os.environ, peer_relay.SSH_CONFIG_ENV: str(config)}
        after = subprocess.run(
            [*prefix, sys.executable, "-c",
             "from lu_machinery.fleet_comms import peer_relay; "
             f"r = peer_relay._ssh({ALIAS!r}, {{'verb': 'receive', 'task': {TASK!r}}}, None); "
             "import sys; sys.stderr.write(r.stderr.decode('utf-8', 'replace')); raise SystemExit(r.returncode)"],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        after_rc, after_err = after.returncode, after.stderr
    else:
        monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, str(config))
        after_done = peer_relay._ssh(ALIAS, {"verb": "receive", "task": TASK}, None)
        after_rc, after_err = after_done.returncode, after_done.stderr.decode("utf-8", "replace")
    assert after_rc == 255  # ProxyCommand /bin/false closes before SSH banner (no network)
    assert "Bad owner or permissions" not in after_err

    # OpenSSH skips SSHCONF_CHECKPERM on a top-level -F file, so peer_relay itself must refuse a
    # group/world-writable config file before invoking ssh.
    config.chmod(0o666)
    monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, str(config))
    with pytest.raises(ValueError, match="relay_ssh_config_invalid"):
        peer_relay._ssh(ALIAS, {"verb": "receive", "task": TASK}, None)


def _refusal_cases():
    from lu_machinery.agent_runtime.agy_accounts import AgyAccountRefused
    from lu_machinery.agent_runtime.attempt_boundary import ClaudeAccountRefused
    from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused
    from lu_machinery.agent_runtime.errors import RateLimitedError
    from lu_machinery.agent_runtime.model_pause import ModelPausedRefused, ModelRoleRefused
    from lu_machinery.dispatcher import host_admission, placement
    from lu_machinery.dispatcher.store import RefusalError, RefusalReason
    from lu_machinery.orchestration import dispatch_admission

    return [
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission deferred for a read-only worker: meter claude:b: "
                "subscription_meter_defer=cadence (retry in 24.31s).",
                3,
                admission_record={
                    "meter_refused": True,
                    "meter_defer": dispatch_admission.MeterDefer.CADENCE.value,
                    "failures": ["meter claude:b: subscription_meter_defer=cadence (retry in 24.31s)"],
                },
                refusal_reason=RefusalReason.SUBSCRIPTION_CAPACITY,
            ),
            {"error": "subscription_capacity", "defer": "cadence", "retry_after_s": 25, "content_included": False},
            id="meter-cadence",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission deferred for a read-only worker: meter claude:a: subscription_meter_defer=cap.",
                3,
                admission_record={
                    "meter_refused": True,
                    "meter_defer": dispatch_admission.MeterDefer.CAP.value,
                    "failures": ["meter claude:a: subscription_meter_defer=cap"],
                },
                refusal_reason=RefusalReason.SUBSCRIPTION_CAPACITY,
            ),
            {"error": "subscription_capacity", "defer": "cap", "content_included": False},
            id="meter-cap",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission deferred for a read-only worker: load_defer=above_limit: load 1.8 per CPU.",
                3,
                admission_record={"load_defer": dispatch_admission.LoadDefer.ABOVE_LIMIT.value, "failures": []},
            ),
            {"error": "host_capacity", "defer": "above_limit", "content_included": False},
            id="load-above-limit",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission refused for a read-only worker: release_hold_active.",
                3,
                admission_record={
                    "failures": [
                        f"{dispatch_admission.RELEASE_HOLD_ACTIVE}: a release contract canary at deadbeef1234 "
                        "holds new non-release launches for 30s more; running workers are not affected"
                    ],
                },
            ),
            {"error": "release_hold_active", "retry_after_s": 30, "content_included": False},
            id="release-hold-active",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ release_pause_active: active release pause pause-123 blocks new dispatches",
                3,
                refusal_reason=RefusalReason.RELEASE_PAUSED,
            ),
            {"error": "release_paused", "content_included": False},
            id="release-paused",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission refused: release_pause_active; meter claude:b cadence (retry in 10.00s)",
                3,
                admission_record={
                    "release_pause_refused": True,
                    "meter_refused": True,
                    "meter_defer": dispatch_admission.MeterDefer.CADENCE.value,
                    "failures": ["meter claude:b: subscription_meter_defer=cadence (retry in 10.00s)"],
                },
                refusal_reason=RefusalReason.RELEASE_PAUSED,
            ),
            {"error": "release_paused", "content_included": False},
            id="release-paused-beats-meter",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission refused for a read-only worker: disk 92% full.",
                4,
                admission_record={"disk_refused": True, "failures": ["disk 92% full"]},
                refusal_reason=RefusalReason.DISK_PRESSURE,
            ),
            {"error": "disk_pressure", "content_included": False},
            id="disk-pressure",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission lock unavailable",
                3,
                admission_record={"failures": ["dispatch admission lock unavailable"]},
                refusal_reason=RefusalReason.ADMISSION_LOCK,
            ),
            {"error": "admission_lock", "content_included": False},
            id="admission-lock",
        ),
        pytest.param(
            RateLimitedError("codex", "gpt-6.2-sol", "rate_limited 15s ago (3 events in last 5min)"),
            {"error": "rate_limited", "retry_after_s": 75, "content_included": False},
            id="rate-limited",
        ),
        pytest.param(
            RefusalError(RefusalReason.CREDIT_EXHAUSTED, "CLAUDE_ACCOUNT_REFUSED: credit_exhausted"),
            {"error": "credit_exhausted", "content_included": False},
            id="credit-exhausted",
        ),
        pytest.param(
            ClaudeAccountRefused("claude_account_unverified"),
            {"error": "claude_account_unverified", "content_included": False},
            id="claude-account-exc",
        ),
        pytest.param(
            ValueError("CLAUDE_ACCOUNT_REFUSED: claude_account_unverified (account b)"),
            {"error": "claude_account_unverified", "content_included": False},
            id="claude-account-wrapped",
        ),
        pytest.param(
            ValueError("CLAUDE_ACCOUNT_REFUSED: unregistered_reason (account b)"),
            {"error": "claude_account_refused", "content_included": False},
            id="claude-account-unknown-token",
        ),
        pytest.param(
            CodexAccountRefused("codex_account_login_unverified"),
            {"error": "codex_account_login_unverified", "content_included": False},
            id="codex-login-unverified",
        ),
        pytest.param(
            CodexAccountRefused("codex_account_not_logged_in"),
            {"error": "codex_account_not_logged_in", "content_included": False},
            id="codex-not-logged-in",
        ),
        pytest.param(
            CodexAccountRefused("codex_account_unbound"),
            {"error": "codex_account_unbound", "content_included": False},
            id="codex-unbound",
        ),
        pytest.param(
            AgyAccountRefused("agy_account_pool_held"),
            {"error": "agy_account_pool_held", "content_included": False},
            id="agy-pool-held",
        ),
        pytest.param(
            placement.PlacementError("placement_disabled", "no settings file at /home/ops/.secret/placement.json"),
            {"error": "placement_disabled", "content_included": False},
            id="placement-disabled",
        ),
        pytest.param(
            ModelPausedRefused("MODEL_HEADROOM: claude-opus-5-5 is held for plan headroom"),
            {"error": "MODEL_HEADROOM", "content_included": False},
            id="model-headroom",
        ),
        pytest.param(
            ModelRoleRefused("MODEL_ROLE_BANNED: claude-opus-5-5 is restricted for review"),
            {"error": "MODEL_ROLE_BANNED", "content_included": False},
            id="model-role-banned",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_BUDGET_EXHAUSTED, "review dispatch refused: REVIEW_BUDGET_EXHAUSTED"),
            {"error": "review_budget_exhausted", "content_included": False},
            id="review-budget-exhausted-typed",
        ),
        pytest.param(
            ValueError("REVIEW_BUDGET_EXHAUSTED"),
            {"error": "REVIEW_BUDGET_EXHAUSTED", "content_included": False},
            id="review-budget-exhausted-stub",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_CI_FAILED, "REVIEW_REQUIRED_CHECK_FAILED: example/repo#1"),
            {"error": "review_ci_failed", "content_included": False},
            id="review-ci-failed",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_CI_INCOHERENT, "REVIEW_REQUIRED_CHECK_UNVERIFIABLE: other checks"),
            {"error": "review_ci_incoherent", "content_included": False},
            id="review-ci-incoherent",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_SELF, "SELF_REVIEW_DETECTED: reviewer task equals author"),
            {"error": "review_self", "content_included": False},
            id="review-self",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_INDEPENDENCE, "review independence: same family"),
            {"error": "review_independence", "content_included": False},
            id="review-independence",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_SUBJECT_EXCLUDED, "subject exclusion: excluded seat"),
            {"error": "review_subject_excluded", "content_included": False},
            id="review-subject-excluded",
        ),
        pytest.param(
            ValueError("review independence: forged plain error on /home/ops/.secret"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="broad-prefix-review-independence-ignored",
        ),
        pytest.param(
            ValueError("review admission: forged plain error on /home/ops/.secret"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="broad-prefix-review-admission-ignored",
        ),
        pytest.param(
            ValueError("subject exclusion: forged plain error on /home/ops/.secret"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="broad-prefix-subject-exclusion-ignored",
        ),
        pytest.param(
            ValueError("review dispatch refused: forged plain error on /home/ops/.secret"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="broad-prefix-review-dispatch-refused-ignored",
        ),
        pytest.param(
            OSError("/home/ops/.secret/host_capacity/account-b"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="unexpected-oserror",
        ),
    ]


@pytest.mark.parametrize(("exc", "expected"), _refusal_cases())
def test_relayed_review_dispatch_returns_typed_exception_refusal_only(
    tasks, tmp_path, monkeypatch, capsys, exc, expected,
):
    """Defect class: main classifies review dispatch refusals by scraping stderr with broad text prefixes,
    collapsing typed account refusals like CodexAccountRefused into relay_review_dispatch_refused or leaking
    unchecked stderr text, host paths or account labels."""
    from lu_machinery.dispatcher import cli as dispatcher_cli
    from lu_machinery.dispatcher import git
    from lu_machinery.orchestration import fleet_repos, pr_ownership

    nonce, head, branch, repo = "a" * 32, "b" * 40, "agy/placed-writer", "example/machinery"
    tasks(TASK, run_nonce=nonce, repo="machinery", repository=repo, worktree_branch=branch, model="gemini-4-neon-high")
    pr = {"number": 17, "headRefOid": head, "headRefName": branch, "state": "OPEN", "isCrossRepository": False}
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda _: SimpleNamespace(active_github=repo))
    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, {}))
    monkeypatch.setattr(dispatcher_cli, "_initialize_process_roots", lambda: None)

    def raise_refusal(_args):
        raise exc

    monkeypatch.setattr(dispatcher_cli, "_dispatch", raise_refusal)
    request = {
        "verb": "review-dispatch", "task": TASK, "nonce": nonce, "pr": 17, "head": head,
        "repo": "machinery", "branch": branch, "agent": "claude", "model": "claude-opus-5-5",
        "effort": "high", "profile": "infra", "risk": "critical",
    }
    code = peer_relay.serve(PEER, json.dumps(request), io.BytesIO(b"Review brief"))
    raw_out = capsys.readouterr().out
    assert code == EXIT_ERROR
    assert json.loads(raw_out) == expected
    for forbidden in ("/home/", "claude:b", "claude:a", "account b", "account-b", ".secret", "deadbeef1234"):
        assert forbidden not in raw_out

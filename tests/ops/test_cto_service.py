"""Run the CTO service against isolated terminals, user manager and Monitor."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from lu_machinery.host_context import CTO, HostContext, Product, Runtime
from lu_machinery.lib.session_record import update_session
from lu_machinery.ops import cto_service as svc
from lu_machinery.session_streams.db import SessionStreamDatabase
from lu_machinery.session_streams.model import LeaseHolder
from lu_machinery.session_streams.store import SessionStreamStore
from tests.epics_monitor_stub import epics_monitor_stub
from tests.epics_monitor_stub import isolated_monitor_state as isolated_monitor_state
from tests.wait_helpers import wait_until


@pytest.fixture
def seat(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "claude-account").write_text("a\n")
    cto = CTO(tmp_path / "seat", cfg / "starter", cfg, lane_pause_file=cfg / "pause")
    cto.workspace.mkdir()
    runtime = Runtime(tmp_path / "python", "1.2.3", "0" * 64)
    ctx = HostContext(tmp_path, runtime, {"machinery": tmp_path}, {"test": Product("machinery", runtime.python)},
                      "test", {}, cto, tmp_path / "selector", "http://127.0.0.1:1")
    monkeypatch.setattr(svc, "load_host_context", lambda **kw: ctx)
    monkeypatch.setattr(svc, "_in_unit", lambda: True)
    monkeypatch.setenv("INVOCATION_ID", "a" * 32)
    monkeypatch.setattr(svc, "_call", lambda *args: pytest.fail(f"unexpected call to {args[0]}"))
    return ctx


def executable(path, body):
    path.write_text("#!/bin/bash\nset -eu\n" + body)
    path.chmod(0o700)


def configure_launcher(seat, monkeypatch, tmp_path, provider, body):
    cfg = seat.cto.config_dir
    package = tmp_path / "package"
    (package / "lib").mkdir(parents=True)
    source = svc.PACKAGE / "lib/lu-start-cto.workspace.sh"
    shutil.copy(source, package / "lib" / source.name)
    monkeypatch.setattr(svc, "PACKAGE", package)
    launcher = package / f"start-{provider}-cto.sh"
    executable(launcher, body)
    executable(tmp_path / "pgrep", 'touch "$CFG/scanned"')
    executable(tmp_path / "logger", 'echo "$*" > "$CFG/journal"')
    executable(tmp_path / "claude", """echo '{"loggedIn": true}'""")
    (cfg / ".credentials.json").write_text("{}")
    (cfg / "CTO-ROLE-PROMPT.txt").write_text("fixture role")
    seat.selector_file.write_text("export LU_FLEET_REPO_SELECTOR_FILE=verified")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.defpath}")
    monkeypatch.setenv("SESSION_STREAM_ID", "old")
    settings = dict(REPO=seat.cto.workspace, CFG=cfg, LAUNCHER=launcher, CODEX_LAUNCHER=launcher, CODEX_ENABLED=1,
                    CODEX_ACCOUNT="sub", ACCOUNT_A=cfg, ACCOUNT_B=cfg, SELECTOR_PROFILE=seat.selector_file,
                    MODEL="model", EFFORT="high", KICK="start")
    template = source.read_text()
    for key, value in settings.items():
        template = template.replace(f"@{key}@", shlex.quote(str(value)))
    seat.cto.starter.write_text(template)
    (cfg / "cto-provider").write_text(provider)
    (cfg / "cto-status.json").write_text('{"state":"back"}')
    monkeypatch.setattr(svc, "_scopes", lambda: [])
    return cfg


@pytest.mark.parametrize("provider", svc.PROVIDERS)
def test_empty_server_gets_own_scope_and_no_trailing_shell(seat, monkeypatch, tmp_path, provider):
    """The detached server survives service stop. A stale packet, process or server env cannot veto the launch."""
    cfg = configure_launcher(seat, monkeypatch, tmp_path, provider, '''
[[ -z "${SESSION_STREAM_ID:-}" && "$PWD" = "$LC_WORKSPACE_ROOT" ]]
[[ "$LU_FLEET_REPO_SELECTOR_FILE" = verified && -n "$LU_CTO_INVOCATION" ]]
[[ "$TERM" = tmux-256color && "$COLORTERM" = truecolor ]]
printf '%s\\n' "$@" > "$CFG/args"
printf '%s' "${CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION:-unset}" > "$CFG/suggestion"
exit 7
''')
    calls, armed = [], []

    def manager(*args):
        calls.append(args[0])
        if args[0] == "tmux":
            assert args[1] == "list-panes"
            return subprocess.CompletedProcess(args, 1, "", "no server running")
        if args[0] == "systemctl":
            armed.append(args)
            return subprocess.CompletedProcess(args, 5, "", "Unit lu-cto-idle-wake.timer not found.")
        assert args[:3] == ("systemd-run", "--user", "--scope")
        assert args[args.index("--") + 1:][:2] == ("tmux", "new-session")
        pane = subprocess.run(args[args.index("env"):args.index(";")], capture_output=True, timeout=10)
        assert pane.returncode == 7, pane.stderr
        return subprocess.CompletedProcess(args, 0, "%1\n", "")

    monkeypatch.setattr(svc, "_call", manager)
    assert svc.main(["clear"]) == 0
    assert svc.main(["run"]) == 3
    assert calls[-2:] == ["systemd-run", "tmux"]
    # Every start arms the wake; a host without the timer still gets its seat (#3179).
    assert armed == [("systemctl", "--user", "start", "lu-cto-idle-wake.timer")]
    # A suggested prompt would read as a human draft and block every wake.
    assert (cfg / "suggestion").read_text() == ("false" if provider == "claude" else "unset")
    # A model rendered into the host start script overrides the configured seat model (#3160).
    assert "--model" not in (cfg / "args").read_text().splitlines()
    assert not (cfg / "scanned").exists()
    assert "exit=7" in (cfg / "journal").read_text()
    assert (cfg / "args").read_text().splitlines()[-1] == (
        "fixture role" if provider == "claude" else str(cfg / "CTO-ROLE-PROMPT.txt"))
    assert svc._status(seat)["reason"] == ("CTO_CLAUDE_USAGE_REFUSED" if provider == "claude" else "CTO_LAUNCHER_EXITED")


def test_two_restarts_keep_attached_client_window_pane_and_colour(seat, monkeypatch, tmp_path):
    """A session kill drops the client. Targeting the active pane destroys a user's other work."""
    cfg = configure_launcher(seat, monkeypatch, tmp_path, "codex", '''
cd "$CFG"
printf '%s %s %s %s\\n' "$PPID" "$$" "$TERM" "${COLORTERM:-}" > observed
tmux -S socket wait-for -S ready
exec sleep 60
''')
    # Relative socket names keep long pytest paths below the Unix socket limit.
    command = ["tmux", "-S", "socket", "-f", os.devnull]
    env = {"HOME": str(tmp_path), "PATH": os.defpath, "TERM": "xterm-256color"}

    def manager(*args):
        if args[0] == "systemd-run":
            assert args[1:3] == ("--user", "--scope")
            args = args[args.index("--") + 1:]
        assert args[0] == "tmux"
        return subprocess.run([*command, *args[1:]], cwd=cfg, env=env, text=True, capture_output=True, timeout=5)

    def tmux(*args):
        result = manager("tmux", *args)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    monkeypatch.setattr(svc, "_call", manager)
    master, slave = os.openpty()
    client = None
    try:
        identity = "#{session_id} #{window_id} #{pane_id}"
        pane = svc.launch(seat, "codex", "sub")
        tmux("wait-for", "ready")
        original = tmux("display-message", "-pt", pane, identity)
        with pytest.raises(svc.Refused, match="CTO_PREDECESSOR_ALIVE"):
            svc.launch(seat, "codex", "sub")
        client = subprocess.Popen([*command, "attach-session", "-t", "=cto", ";", "wait-for", "-S", "attached"],
                                  stdin=slave, stdout=slave, stderr=slave, cwd=cfg, env=env)
        tmux("wait-for", "attached")
        sibling = tmux("split-window", "-t", pane, "-P", "-F", "#{pane_id}", "sleep", "60")
        other = tmux("new-window", "-t", "cto", "-P", "-F", "#{pane_id}", "sleep", "60")
        lane = tmux("new-session", "-ds", "ctother", "-P", "-F", "#{pane_id}", "sleep", "60")
        for _ in range(2):
            parent, launcher = (cfg / "observed").read_text().split()[:2]
            svc.clear(seat)
            svc.clear(seat)
            assert svc._live_pane() is None
            # The old launcher can exit before tmux reads the replacement process's output.
            wait_until(
                lambda: "CTO restarting" in tmux("capture-pane", "-pt", pane),
                timeout=5,
                message=f"restart notice in pane {pane}",
            )
            assert tmux("list-clients", "-F", "#{client_pid} #{session_name}") == f"{client.pid} cto"
            for pid in (parent, launcher):
                with pytest.raises(ProcessLookupError):
                    os.kill(int(pid), 0)
            assert svc.launch(seat, "codex", "sub") == pane
            tmux("wait-for", "ready")
            assert tmux("display-message", "-pt", "=cto:", identity) == original
            observed = (cfg / "observed").read_text().split()
            assert observed[0] == tmux("display-message", "-pt", "=cto:", "#{pane_pid}")
            assert observed[2:] == ["tmux-256color", "truecolor"]
            assert tmux("list-clients", "-F", "#{client_pid} #{session_name}") == f"{client.pid} cto"
            for target in (sibling, other, lane):
                assert tmux("display-message", "-pt", target, "#{pane_dead} #{pane_current_command}") == "0 sleep"
            print(client.pid, original, observed)
        tmux("kill-pane", "-t", pane)
        svc.clear(seat)
        assert svc._live_pane() is None
        assert svc.launch(seat, "codex", "sub") not in (pane, sibling, other)
        tmux("wait-for", "ready")
        tmux("kill-session", "-t", "=cto")
        svc.clear(seat)
        assert tmux("list-panes", "-a", "-F", "#{pane_id}") == lane
    finally:
        manager("tmux", "kill-server")
        os.close(slave)
        os.close(master)
        if client:
            client.wait(timeout=5)


def test_parked_pane_cannot_hide_a_surviving_predecessor(seat, tmp_path, monkeypatch):
    """A successful respawn does not prove that the old program obeyed SIGHUP."""
    configure_launcher(seat, monkeypatch, tmp_path, "codex", "exit 1")
    parked = f"@0 %1 11 1 0 env -i LU_CTO_PREVIOUS={os.getpid()} printf restarting"
    monkeypatch.setattr(svc, "_call", lambda *args: subprocess.CompletedProcess(args, 0, parked, ""))
    monkeypatch.setattr(svc, "receipt", lambda _: pytest.fail("released before exit"))
    with pytest.raises(svc.Refused, match="CTO_PREDECESSOR_ALIVE"):
        svc.clear(seat)


@pytest.mark.parametrize(("layout", "reason"), [
    ("unknown", "CTO_TERMINAL_UNKNOWN"),
    ("@0 %1 10 0 1 -\n@1 %2 11 0 1 -", "CTO_TERMINAL_AMBIGUOUS"),
    ("@0 %1 10 0 1 -", "CTO_TERMINAL_STOP_FAILED"),
    ("@0 %1 10 1 1 -", "CTO_TERMINAL_START_FAILED"),
])
def test_uncertain_or_failed_replacement_never_takes_another_pane(seat, tmp_path, monkeypatch, layout, reason):
    configure_launcher(seat, monkeypatch, tmp_path, "codex", "exit 1")
    def manager(*args):
        assert args[0] == "tmux" and args[1] in ("list-panes", "set-option", "select-window")
        return subprocess.CompletedProcess(args, int(args[1] != "list-panes"), layout, "")
    monkeypatch.setattr(svc, "_call", manager)
    monkeypatch.setattr(svc, "receipt", lambda _: pytest.fail("uncertain predecessor"))
    with pytest.raises(svc.Refused, match=reason):
        if reason == "CTO_TERMINAL_START_FAILED":
            svc.launch(seat, "codex", "sub")
        else:
            svc.clear(seat)


def test_restart_is_nonblocking_and_invalid_choice_preserves_settings(seat, monkeypatch):
    cfg = seat.cto.config_dir
    calls = []
    monkeypatch.setattr(svc, "_call", lambda *a: calls.append(a) or subprocess.CompletedProcess(a, 0))
    assert svc.main(["restart", "--provider", "claude", "--account", "b"]) == 0
    assert calls == [("systemctl", "--user", "restart", "--no-block", svc.UNIT)]
    assert svc.main(["restart", "--provider", "codex", "--account", "a"]) == 3
    assert len(calls) == 1
    assert (cfg / "cto-provider").read_text() == "claude\n"
    assert (cfg / "claude-account").read_text() == "b\n"


@pytest.mark.parametrize("verb", ["run", "clear"])
def test_direct_unit_verbs_refuse_outside_manager(seat, monkeypatch, verb):
    monkeypatch.setattr(svc, "_in_unit", lambda: False)
    assert svc.main([verb]) == 3
    assert not (seat.cto.config_dir / "cto-status.json").exists()


def test_pause_waits_without_starting_or_restarting_then_missing_account_refuses(seat, monkeypatch, capsys):
    pause = seat.cto.lane_pause_file
    pause.write_text(json.dumps({"lanes": {"cto": {"until": (datetime.now(UTC) + timedelta(seconds=4)).isoformat()}}}))
    (seat.cto.config_dir / "claude-account").unlink()

    def resume(seconds):
        assert 0 < seconds <= 4 and svc._status(seat)["state"] == "paused"
        pause.unlink()

    monkeypatch.setattr(svc.time, "sleep", resume)
    assert svc.main(["run"]) == 3
    assert "CTO_PROVIDER_MISSING" in capsys.readouterr().err
    assert svc.main(["status"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"state", "since", "session", "provider", "release", "reason"}
    assert data["state"] == "down" and data["reason"] == "CTO_ACCOUNT_INVALID"


def test_no_usage_for_ten_minutes_forces_only_one_restart_then_recovers(seat, monkeypatch):
    armed = []
    monkeypatch.setattr(svc, "_call", lambda *args: armed.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(svc, "launch", lambda *_: "%1")
    monkeypatch.setattr(svc, "_scopes", lambda: [])
    live = (True, svc._Pane("@0", "%1", 1, True, None))
    empty = (False, None)
    panes = iter([live, live, empty, empty, live, live, empty])
    monkeypatch.setattr(svc, "_terminal", lambda: next(panes))
    clock = iter([0, 599, 600, 700])
    observed = []
    monkeypatch.setattr(svc, "time", SimpleNamespace(
        monotonic=lambda: next(clock), sleep=lambda delay: observed.append((svc._status(seat)["state"], delay))
    ))
    probes = iter([None, None, None, "new-native-id"])
    monkeypatch.setattr(svc, "back", lambda *_: next(probes))
    assert svc.main(["run"]) == 3 and svc._status(seat)["reason"] == "CTO_START_TIMEOUT"
    assert svc.main(["clear"]) == 0
    assert svc.main(["run"]) == 3
    assert observed == [("starting", 1), ("starting", svc.PROBE_SECONDS), ("back", svc.PROBE_SECONDS)]
    assert armed == [("systemctl", "--user", "start", svc.WAKE_TIMER)] * 2  # the first start and the restart
    assert svc._status(seat)["reason"] == "CTO_TERMINAL_EXITED"


@pytest.mark.parametrize("provider", svc.PROVIDERS)
def test_crashed_launcher_exact_claim_and_usage_with_monitor_recovery(
    seat, tmp_path, monkeypatch, isolated_monitor_state, provider
):
    """A different invocation, unrelated usage or a replaced lease must never prove recovery or permit release."""
    store = SessionStreamStore(SessionStreamDatabase(tmp_path / "streams.sqlite3"))
    monkeypatch.setattr(svc, "_scopes", lambda: [])
    monkeypatch.setattr(svc, "_terminal", lambda: (False, None))
    with epics_monitor_stub(store) as url:
        ctx = replace(seat, monitor_url=url)
        stream = f"epic:{svc.load_registry()['epics'][0]}"
        harness = "claude-code" if provider == "claude" else "codex-cli"
        holder = LeaseHolder(provider, harness, "fixture", os.getpid(), host_id="fixture-host")
        client = svc.RemoteEpicClient(base=url)
        lease, _ = client.claim(stream_id=stream, holder=holder, lineage_id="prior")
        path = ctx.cto.workspace / ".claude/epics-epic/session-lease.env"
        path.parent.mkdir(parents=True)
        capsule = tmp_path / ".agent/session-capsules" / stream.replace(":", "-") / "seat.json"
        capsule.parent.mkdir(parents=True)
        env = dict(ID=stream, SESSION_ID=lease.session_id, LEASE_ID=lease.lease_id, GENERATION=lease.generation,
                   FENCING_TOKEN=lease.fencing_token, AGENT=provider, HARNESS=harness, INSTANCE_ID="fixture",
                   PROCESS_ID=os.getpid())
        path.write_text("".join(f"export SESSION_STREAM_{k}={v}\n" for k, v in env.items())
                        + f"export SESSION_SUPERVISOR_CAPSULE_PATH={shlex.quote(str(capsule))}\n"
                        + f"export LU_MONITOR_HOST_ID=fixture-host\nexport LU_CTO_INVOCATION={'a' * 32}\n")
        session = "native-test-1234"
        capsule.write_text(json.dumps(dict(session_id=lease.session_id, lease_id=lease.lease_id,
                                           launcher=f"start-{provider}-cto.sh", process_id=os.getpid())))
        start = datetime.now(UTC)
        transcript = tmp_path / (("rollout-2026-01-01T00-00-00-" if provider == "codex" else "") + session + ".jsonl")
        if provider == "claude":
            from lu_machinery.hooks.session_start_gate import phase_session_record

            with monkeypatch.context() as patch:
                for key, value in svc.receipt(ctx)[1].items():
                    patch.setenv(key, value)
                patch.setenv("LU_STATE_ROOT", str(tmp_path))
                patch.setenv("SESSION_SEAT", "cto")
                patch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
                patch.setenv("CLAUDE_ENV_FILE", str(tmp_path / "claude.env"))
                result = phase_session_record(SimpleNamespace(
                    record_session_id=session, repo_root=str(tmp_path), transcript_path=str(transcript),
                    source="startup", observed_model=None, agent_type=None, profile_id=None,
                ))
                assert result["status"] == "ok", result
        else:
            from lu_machinery.agent_runtime import codex_hook_probe
            from lu_machinery.session_supervisor import bind_cto_capsule

            monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path))
            monkeypatch.setenv("SESSION_SUPERVISOR_CAPSULE_PATH", str(capsule))
            bind_cto_capsule(lease, session, "start-codex-cto.sh", bind=True)
            monkeypatch.setattr(svc, "cto_start_policy", lambda starter: {"CODEX_ACCOUNT": "a"})
            monkeypatch.setattr(codex_hook_probe, "cto_codex_home", lambda account, workspace: tmp_path)
            transcript = tmp_path / "sessions/2026/01/01" / transcript.name
            transcript.parent.mkdir(parents=True)
            update_session(session, source="startup", state_root=tmp_path)
        transcript.write_text('{}\n')
        assert svc.back(ctx, provider, start) is None
        transcript.write_text(json.dumps(
            {"type": "assistant", "message": {"usage": {"input_tokens": 40}}} if provider == "claude" else
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 40}}}}
        ) + "\n")
        assert svc.back(ctx, provider, start) == session
        svc._report(ctx, "back", provider=provider, session=session)
        with monkeypatch.context() as patch:
            patch.setattr(svc, "_call", lambda *args: subprocess.CompletedProcess(
                args, 0, "ActiveState=active\nInvocationID=" + "a" * 32))
            patch.setattr(svc, "_live_pane", lambda: "%1")
            assert svc.status(ctx)["session"] == session
            patch.setattr(svc, "_live_pane", lambda: None)
            assert svc.status(ctx)["reason"] == "CTO_SESSION_LOST"
        monkeypatch.setenv("INVOCATION_ID", "b" * 32)
        assert svc.back(ctx, provider, start) is None
        with monkeypatch.context() as patch:
            def unavailable(*a, **kw):
                raise svc.RemoteSupervisorError("offline")
            patch.setattr(svc.RemoteEpicClient, "stream", unavailable)
            with pytest.raises(svc.RemoteSupervisorError):
                svc.clear(ctx)
        assert store.lease_projection(stream) == (lease, "active")
        svc.clear(ctx)
        assert store.lease_projection(stream) == (replace(lease, version=lease.version + 1), "released")
        svc.clear(ctx)
        next_lease, _ = client.claim(stream_id=stream, holder=holder, lineage_id="next")
        svc.clear(ctx)
        assert store.lease_projection(stream) == (next_lease, "active")
        monkeypatch.setattr(svc, "_call", lambda *args: subprocess.CompletedProcess(
            args, 0, "ActiveState=active\nInvocationID=" + "a" * 32))
        monkeypatch.setattr(svc, "_live_pane", lambda: "%1")
        assert svc.status(ctx)["state"] == "down"


def test_scope_collection_stops_launcher_and_tool_but_leaves_separate_worker(seat, monkeypatch, tmp_path):
    """Run the actual Bash collector against disposable process groups. No host manager or tmux session."""
    scope = "lu-driver-claude-epics-deadbeef.scope"
    alive = tmp_path / "active"
    alive.touch()
    (tmp_path / "pane").touch()
    executable(tmp_path / "tmux", '''
case "$1" in
  list-panes) if [[ -f "$TEST_DIR/pane" ]]; then echo "@0 %1 $TEST_PID 0 1 -"; fi; echo "@1 %2 42 0 0 -" ;;
  set-option) [[ "$*" = *"respawn-pane -k -t =cto:@0.%1 "* ]]; unlink "$TEST_DIR/pane" ;;
  *) exit 44 ;;
esac
''')
    executable(tmp_path / "systemctl", '''
echo "$*" >> "$TEST_DIR/calls"
[[ "$1" = --user ]]
case "$2" in
  list-units)
    [[ "$*" = *'lu-driver-claude-epics-*.scope lu-driver-codex-epics-*.scope' ]]
    if [[ -f "$TEST_DIR/active" ]]; then echo "$TEST_UNIT loaded active running test"; fi ;;
  show) [[ "$3" = "$TEST_UNIT" ]]; if [[ -f "$TEST_DIR/active" ]]; then echo active; else echo inactive; fi ;;
  kill)
    [[ "$*" = "--user kill --kill-whom=all --signal=TERM $TEST_UNIT" ]]
    kill -TERM -- "-$TEST_PID"
    unlink "$TEST_DIR/active" ;;
  *) exit 40 ;;
esac
''')
    child = "import time; time.sleep(60)"
    driver = """
import signal, subprocess, sys
tool = subprocess.Popen([sys.executable, "-c", sys.argv[1]])
def close(*args):
    print(tool.wait(timeout=5), flush=True)
    sys.exit(0)
signal.signal(signal.SIGTERM, close)
print(tool.pid, flush=True)
signal.pause()
"""
    with subprocess.Popen([sys.executable, "-c", driver, child], stdout=subprocess.PIPE, text=True,
                          start_new_session=True) as agent, subprocess.Popen(
        [sys.executable, "-c", child], start_new_session=True
    ) as worker:
        try:
            assert int(agent.stdout.readline()) > 1
            monkeypatch.setenv("PATH", f"{tmp_path}:{os.defpath}")
            monkeypatch.setenv("TEST_DIR", str(tmp_path))
            monkeypatch.setenv("TEST_UNIT", scope)
            monkeypatch.setenv("TEST_PID", str(agent.pid))
            monkeypatch.setattr(svc, "_call", _REAL_CALL)
            svc.clear(seat)
            assert agent.wait(timeout=10) == 0
            assert int(agent.stdout.readline()) == -signal.SIGTERM
            assert not svc._live_pane() and not alive.exists()
            assert worker.poll() is None
            assert "--kill-whom=all --signal=TERM " + scope in (tmp_path / "calls").read_text()
        finally:
            if agent.poll() is None:
                os.killpg(agent.pid, signal.SIGKILL)
            worker.terminate()


_REAL_CALL = svc._call


def test_surviving_scope_blocks_release_and_start(seat, monkeypatch):
    commands = []
    def manager(*args):
        commands.append(args[0])
        output = "lu-driver-codex-epics-def.scope loaded active running driver" if args[0] == "systemctl" else ""
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(svc, "_call", manager)
    monkeypatch.setattr(svc, "receipt", lambda _: pytest.fail("still running"))
    assert svc.main(["clear"]) == 3
    assert "bash" in commands and svc._status(seat)["reason"] == "CTO_PREDECESSOR_ALIVE"


@pytest.mark.parametrize(("argv", "expected"), [
    (["--restart"], []), (["--recover", "--here"], []), (["--provider", "codex"], ["--provider", "codex"]),
    (["claude", "b"], ["--provider", "claude", "--account", "b"]),
])
def test_rendered_wrapper_only_asks_service_even_for_legacy_callers(tmp_path, argv, expected):
    stub = tmp_path / "runtime"
    executable(stub, '''printf '%s\\n' "$@"''')
    wrapper = svc.PACKAGE / "lib/lu-start-cto.workspace.sh"
    result = subprocess.run(["bash", wrapper, *argv], env={"LU_PYTHON": str(stub), "PATH": os.defpath},
                            text=True, capture_output=True, check=True, timeout=5)
    assert result.stdout.splitlines() == ["-I", "-m", "lu_machinery.ops.cto_service", "restart", *expected]


@pytest.mark.parametrize("kind", ["provider", "unreadable", "invalid", "link", "fifo"])
def test_bad_settings_never_fall_back_to_another_account(seat, kind):
    cfg = seat.cto.config_dir
    path = cfg / "claude-account"
    path.unlink()
    if kind == "provider":
        (cfg / "cto-provider").write_text("typo")
    elif kind == "unreadable":
        path.write_bytes(b"\xff")
    elif kind == "invalid":
        path.write_text("a\nb")
    elif kind == "link":
        (cfg / "other").write_text("a")
        path.symlink_to("other")
    else:
        os.mkfifo(path)
    assert svc.main(["run"]) == 3
    assert svc._status(seat)["reason"] == ("CTO_PROVIDER_INVALID" if kind == "provider" else "CTO_ACCOUNT_INVALID")


@pytest.mark.parametrize("tool", ["tmux", "systemctl"])
def test_unobservable_terminal_or_scope_does_not_authorize_release(seat, monkeypatch, tool):
    monkeypatch.setattr(svc, "_call", lambda *a: subprocess.CompletedProcess(a, int(a[0] == tool), "", "unavailable"))
    monkeypatch.setattr(svc, "receipt", lambda _: pytest.fail("uncertain predecessor"))
    assert svc.main(["clear"]) == 3
    assert svc._status(seat)["reason"] == ("CTO_TERMINAL_UNKNOWN" if tool == "tmux" else "CTO_SCOPES_UNKNOWN")


@pytest.mark.parametrize("state", ["inactive", "failed", "deactivating", "activating"])
def test_retained_invocation_does_not_make_an_inactive_unit_live(seat, monkeypatch, state):
    def show(*args):
        return subprocess.CompletedProcess(args, 0, f"InvocationID={'a' * 32}\nActiveState={state}\n"
                                           if "ActiveState" in args else "a" * 32)
    monkeypatch.setattr(svc, "_call", show)
    for cached in ("starting", "paused", "back"):
        svc._report(seat, cached)
        result = svc.status(seat)
        assert result["state"] == "down" and result["reason"] == "CTO_SERVICE_INACTIVE"


def test_reordered_panes_do_not_kill_the_live_launcher(seat, monkeypatch):
    live = "@0 %1 10 0 1 -"
    other = "@1 %3 11 0 0 -"
    parked = "@0 %1 12 0 0 env -i LU_CTO_PREVIOUS=10 printf restarting"
    layouts = iter([f"@0 %2 13 1 0 -\n{live}", f"{other}\n{live}", f"{other}\n{parked}"])
    monkeypatch.setattr(svc, "_call", lambda *args: subprocess.CompletedProcess(
        args, 0, next(layouts) if args[0] == "tmux" else ""))
    monkeypatch.setattr(svc, "launch", lambda *_: "%1")
    monkeypatch.setattr(svc, "back", lambda *_: "live-1234")
    observed = []
    monkeypatch.setattr(svc.time, "sleep", lambda _: observed.append(svc._status(seat)["state"]))
    assert svc.main(["run"]) == 3
    assert observed == ["back", "back"]
    assert svc._status(seat)["reason"] == "CTO_TERMINAL_EXITED"


def test_missing_tmux_executable_cannot_prove_quiescence(seat, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(svc, "_call", _REAL_CALL)
    monkeypatch.setattr(svc, "_scopes", lambda: [])
    monkeypatch.setattr(svc, "receipt", lambda _: pytest.fail("unknown terminal state"))
    assert svc.main(["clear"]) == 3
    assert svc._status(seat)["reason"] == "CTO_TERMINAL_UNKNOWN"

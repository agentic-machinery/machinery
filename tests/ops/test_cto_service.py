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
    claude_launcher = package / "start-claude-cto.sh"
    if not claude_launcher.exists():
        executable(claude_launcher, body)
    executable(tmp_path / "pgrep", 'touch "$CFG/scanned"')
    executable(tmp_path / "logger", 'echo "$*" > "$CFG/journal"')
    executable(tmp_path / "claude", """echo '{"loggedIn": true}'""")
    (cfg / ".credentials.json").write_text("{}")
    (cfg / "CTO-ROLE-PROMPT.txt").write_text("fixture role")
    seat.selector_file.write_text("export LU_FLEET_REPO_SELECTOR_FILE=verified")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.defpath}")
    monkeypatch.setenv("SESSION_STREAM_ID", "old")
    if provider == "grok":
        override_dir = tmp_path / "grok-catalog-override"
        override_dir.mkdir(exist_ok=True)
        (override_dir / "model_catalog.yaml").write_text(
            "models:\n  xai-grok5:\n    observed_name:\n      selector: grok-5\n      reported: grok-5-build\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("LU_CONFIG_DIR", str(override_dir))
    settings = dict(REPO=seat.cto.workspace, CFG=cfg, LAUNCHER=claude_launcher, CODEX_LAUNCHER=launcher,
                    CODEX_ENABLED=1, CODEX_ACCOUNT="sub", ACCOUNT_A=cfg, ACCOUNT_B=cfg,
                    SELECTOR_PROFILE=seat.selector_file, MODEL="model", EFFORT="high", KICK="start")
    template = source.read_text()
    for key, value in settings.items():
        template = template.replace(f"@{key}@", shlex.quote(str(value)))
    seat.cto.starter.write_text(template)
    (cfg / "cto-provider").write_text(provider)
    (cfg / "cto-status.json").write_text('{"state":"back"}')
    monkeypatch.setattr(svc, "_scopes", lambda: [])
    return cfg


@pytest.mark.parametrize("provider", svc.PROVIDERS)
def test_empty_server_gets_own_scope_and_no_trailing_shell(seat, monkeypatch, tmp_path, provider, capsys):
    """The detached server survives service stop. A stale packet, process or server env cannot veto the launch."""
    cfg = configure_launcher(seat, monkeypatch, tmp_path, provider, '''
[[ -z "${SESSION_STREAM_ID:-}" && "$PWD" = "$LC_WORKSPACE_ROOT" ]]
[[ "$LU_FLEET_REPO_SELECTOR_FILE" = verified && -n "$LU_CTO_INVOCATION" ]]
[[ "$TERM" = tmux-256color && "$COLORTERM" = truecolor ]]
printf '%s\\n' "$@" > "$CFG/args"
printf '%s' "${CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION:-unset}" > "$CFG/suggestion"
exit 7
''')
    calls = []

    def manager(*args):
        calls.append(args[0])
        if args[0] == "tmux":
            assert args[1] == "list-panes"
            return subprocess.CompletedProcess(args, 1, "", "no server running")
        if args[0] == "systemctl":
            return subprocess.CompletedProcess(args, 5, "", "Unit not found.")
        assert args[:3] == ("systemd-run", "--user", "--scope")
        assert args[args.index("--") + 1:][:2] == ("tmux", "new-session")
        pane = subprocess.run(args[args.index("env"):args.index(";")], capture_output=True, timeout=10)
        assert pane.returncode == 7, pane.stderr
        return subprocess.CompletedProcess(args, 0, "%1\n", "")

    monkeypatch.setattr(svc, "_call", manager)
    assert svc.main(["clear"]) == 0
    assert svc.main(["run"]) == 3
    assert calls[-2:] == ["systemd-run", "tmux"]
    assert "CTO_WAKE_TIMER_UNAVAILABLE" not in capsys.readouterr().err
    assert "systemctl" not in calls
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
        harness = {"claude": "claude-code", "codex": "codex-cli", "grok": "grok-cli"}[provider]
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
        elif provider == "codex":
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
        else:
            from lu_machinery.agent_runtime.adapters.grok_build import grok_session_dir
            from lu_machinery.session_supervisor import bind_cto_capsule

            monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path))
            monkeypatch.setenv("SESSION_SUPERVISOR_CAPSULE_PATH", str(capsule))
            bind_cto_capsule(lease, session, "start-grok-cto.sh", bind=True)
            grok_home = tmp_path / "grok-home"
            transcript = grok_session_dir(grok_home, ctx.cto.workspace, session) / "usage.json"
            transcript.parent.mkdir(parents=True)
            update_session(session, transcript_path=str(transcript), source="startup",
                           observed_model="grok-5", state_root=tmp_path)
        transcript.write_text('{}\n')
        assert svc.back(ctx, provider, start) is None
        if provider == "grok":
            # AC-03: any fast variant reported in Grok usage telemetry raises FastModelReported immediately.
            transcript.write_text(json.dumps({
                "session": {"inputTokens": 40, "outputTokens": 10, "totalTokens": 50, "modelCalls": 1},
                "turns": [{"turnNumber": 1, "endedAt": datetime.now(UTC).isoformat(), "primaryModelId": "grok-5-fast",
                           "inputTokens": 40, "outputTokens": 10, "totalTokens": 50, "modelCalls": 1}],
            }) + "\n")
            with pytest.raises(svc.FastModelReported, match="CTO_GROK_FAST_MODEL_REPORTED"):
                svc.back(ctx, provider, start)
            transcript.write_text(json.dumps({
                "session": {"inputTokens": 40, "outputTokens": 10, "totalTokens": 50, "modelCalls": 1},
                "turns": [{"turnNumber": 1, "endedAt": datetime.now(UTC).isoformat(), "primaryModelId": "grok-5-build",
                           "inputTokens": 40, "outputTokens": 10, "totalTokens": 50, "modelCalls": 1}],
            }) + "\n")
        else:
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
    [[ "$*" = *'lu-driver-claude-epics-*.scope lu-driver-codex-epics-*.scope lu-driver-grok-epics-*.scope' ]]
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
    (["grok"], ["--provider", "grok"]), (["--provider", "grok"], ["--provider", "grok"]),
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


def test_grok_unopened_refuses_without_changing_saved_provider_or_restarting(seat, monkeypatch, capsys):
    """Defect class: selecting unopened Grok 5 overwrites cto-provider or restarts the live seat without one clear refusal sentence (AC-01)."""
    cfg = seat.cto.config_dir
    (cfg / "cto-provider").write_text("claude\n")
    calls = []
    monkeypatch.setattr(svc, "_call", lambda *a: calls.append(a) or subprocess.CompletedProcess(a, 0))
    assert svc.main(["restart", "--provider", "grok"]) == 3
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert err_lines[0].startswith("CTO_GROK_UNOPENED:")
    assert "models.xai-grok5.observed_name" in err_lines[0]
    assert "docs/runbooks/grok-5.md" in err_lines[0]
    assert calls == []
    assert (cfg / "cto-provider").read_text() == "claude\n"
    assert (cfg / "claude-account").read_text() == "a\n"

    assert svc.main(["restart", "--provider", "grok", "--account", "a"]) == 3
    assert "CTO_GROK_CLAUDE_ACCOUNT_CONFLICT" in capsys.readouterr().err
    assert calls == []


def test_grok_cto_full_isolated_trial_and_handback_to_claude(tmp_path, monkeypatch, isolated_monitor_state):
    """Defect class: Grok 5 CTO seat breaks isolated startup, lease, mail, handoff, or switch-back to Claude (AC-04)."""
    from lu_machinery.common.repo_root import machinery_path, machinery_root
    from lu_machinery.hooks.session_start_gate import phase_session_record
    from tests.host_context.conftest import build_host_layout
    from tests.launcher_sandbox import launcher_environment

    layout_root = (tmp_path / "layout").resolve()
    layout = build_host_layout(layout_root)
    package_root = (tmp_path / "pkg-checkout").resolve()
    package_root.mkdir()
    shutil.copytree(machinery_root(), package_root / "lu_machinery",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(machinery_path("agents_extensions/shared"), package_root / "agents_extensions/shared",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # Bypass systemd scope entry and workspace extension deploy inside the isolated sandbox;
    # every other real gate (route, profile, role, GROK_HOME, cli_build, lease claim, capsule bind,
    # session record, env_sanitize, lease close) executes real code.
    (package_root / "lu_machinery/lib/driver_scope.sh").write_text("launcher_enter_driver_scope() { :; }\n")
    (package_root / "lu_machinery/lib/deploy_extensions.sh").write_text("verify_agent_workspace() { :; }\n")

    workspace = (tmp_path / "cto-workspace").resolve()
    workspace.mkdir()
    cfg = (tmp_path / "cto-cfg").resolve()
    cfg.mkdir()
    (cfg / "claude-account").write_text("a\n")
    (cfg / "cto-provider").write_text("claude\n")
    role_file = cfg / "CTO-ROLE-PROMPT.txt"
    role_file.write_text("Isolated CTO role for AC-04.\n")
    role_file.chmod(0o600)

    grok_home = (tmp_path / "grok-home").resolve()
    grok_home.mkdir()
    (grok_home / "auth.json").write_text('{"default": {"key": "stub-oauth-token"}}\n')
    (grok_home / "trusted_folders.toml").write_text(
        f'[folders.{json.dumps(str(workspace))}]\ntrusted = true\ndecided_at = 1798877069\n',
        encoding="utf-8",
    )

    override_cfg = (tmp_path / "override-cfg").resolve()
    override_cfg.mkdir()
    (override_cfg / "model_catalog.yaml").write_text(
        "models:\n  xai-grok5:\n    observed_name:\n      selector: grok-5\n      reported: grok-5-build\n",
        encoding="utf-8",
    )

    state_root = (tmp_path / "state").resolve()
    state_root.mkdir(mode=0o700)
    plane_root = (tmp_path / "fleet-plane").resolve()
    plane_root.mkdir()

    # Stand-in grok binary: reports native 1.x banner on --version, and on interactive start runs one turn:
    # records usage.json, verifies service back(), drains mail in, publishes mail out, records handoff note,
    # verifies driver_state whoami, and switches saved selection back to Claude account a.
    bin_dir = (tmp_path / "bin").resolve()
    bin_dir.mkdir()
    receipt_json = tmp_path / "trial-receipt.json"
    handoff_file = tmp_path / "handoff-note.md"
    standin = bin_dir / "grok"
    standin.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

if sys.argv[1:] == ["--version"]:
    print("grok 1.0.122 (6601fc1d2a9d) [stable]")
    raise SystemExit(0)

argv = sys.argv[1:]
sid = argv[argv.index("-s") + 1]
cwd = Path(argv[argv.index("--cwd") + 1]).resolve()
grok_home = Path(os.environ["GROK_HOME"])
usage_file = grok_home / "sessions" / quote(str(cwd), safe="") / sid / "usage.json"
usage_file.parent.mkdir(parents=True, exist_ok=True)
(usage_file.parent / "summary.json").write_text(json.dumps({{
    "session_id": sid, "cwd": str(cwd), "current_model_id": "grok-5-build",
    "created_at": 1798877000, "updated_at": 1798877001, "message_count": 1,
}}), encoding="utf-8")
usage_file.write_text(json.dumps({{
    "session": {{"inputTokens": 420, "outputTokens": 85, "totalTokens": 505, "modelCalls": 1}},
    "turns": [{{"turnNumber": 1, "endedAt": datetime.now(UTC).isoformat(), "primaryModelId": "grok-5-build",
               "inputTokens": 420, "outputTokens": 85, "totalTokens": 505, "modelCalls": 1}}],
}}), encoding="utf-8")

worker_id = os.environ["LU_INBOX_WORKER"]
assert worker_id == f"claude-cto-{{sid}}", worker_id
assert os.environ["LEARN_UK_HOOK_RECIPIENT"] == "claude-cto"
assert os.environ["SESSION_SEAT"] == "cto"
assert os.environ["GROK_SESSION"] == "1"
assert os.environ["GROK_DISABLE_AUTOUPDATER"] == "1"
assert "XAI_API_KEY" not in os.environ

def run_py(*args):
    proc = subprocess.run([sys.executable, "-I", *args], capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, f"args={{args}}\\nstdout={{proc.stdout}}\\nstderr={{proc.stderr}}"
    return proc.stdout

# Mail in: receive and ack the inbound order using the exported LU_INBOX_WORKER identity.
plane_root = {str(plane_root)!r}
received = json.loads(run_py(
    "-m", "lu_machinery.fleet_comms", "deliveries", "receive-all",
    "--recipient", "claude-cto", "--worker-id", worker_id, "--root", plane_root,
))
assert len(received["deliveries"]) == 1, received
delivery = received["deliveries"][0]
assert "AC-04 trial order" in delivery["body"]
run_py(
    "-m", "lu_machinery.fleet_comms", "deliveries", "ack",
    delivery["delivery_id"], "--worker-id", worker_id,
    "--fence-token", str(delivery["fence_token"]), "--root", plane_root,
)

# Mail out: publish a reply to a registered downstream slot (claude-devops).
outbound = json.loads(run_py(
    "-m", "lu_machinery.fleet_comms", "channel", "publish", "cto",
    "AC-04 Grok CTO turn complete; handing back to Claude.",
    "--sender", worker_id, "--recipient", "claude-devops",
    "--kind", "message", "--idempotency-key", "ac04-out-1", "--root", plane_root,
))

# Pinned-identity diagnostic + handoff note prepared for the Claude successor.
whoami = run_py("-m", "lu_machinery.driver_state", "whoami")
assert "epics" in whoami
Path({str(handoff_file)!r}).write_text(
    "1. Continue on Claude (AC-04)\\n\\nLive workers:\\n- none\\nOpen PRs:\\n- none\\nMode:\\n- CTO-only\\nParked:\\n- none\\n",
    encoding="utf-8",
)

# Verify cto_service.back() recognizes this live Grok session while lease is held.
from lu_machinery.host_context import load_host_context
from lu_machinery.ops import cto_service as _svc

ctx = load_host_context(role="state", env={{"LU_HOST_CONTEXT": os.environ["LU_HOST_CONTEXT"]}})
os.environ["INVOCATION_ID"] = os.environ["LU_CTO_INVOCATION"]
recovered = _svc.back(ctx, "grok", datetime.now(UTC) - timedelta(seconds=60))
assert recovered == sid, recovered

# Request handover back to Claude account a.
chosen, account = _svc.selection(ctx, "claude", "a")
assert (chosen, account) == ("claude", "a")

Path({str(receipt_json)!r}).write_text(json.dumps({{
    "argv": argv,
    "session_id": sid,
    "worker_id": worker_id,
    "outbound_message_id": outbound["message_id"],
    "recovered": recovered,
}}), encoding="utf-8")
""")
    standin.chmod(0o700)

    store = SessionStreamStore(SessionStreamDatabase(tmp_path / "streams.sqlite3"))
    stream = f"epic:{svc.load_registry()['epics'][0]}"
    with epics_monitor_stub(store) as monitor_url:
        host_data = json.loads(layout.file.read_text(encoding="utf-8"))
        host_data["state_root"] = str(state_root)
        host_data["monitor_url"] = monitor_url
        (cfg / "lu-start-cto").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (cfg / "lu-start-cto").chmod(0o700)
        host_data["cto"] = {
            "workspace": str(workspace),
            "starter": str(cfg / "lu-start-cto"),
            "config_dir": str(cfg),
        }
        host_file = tmp_path / "host.v1.json"
        host_file.write_text(json.dumps(host_data), encoding="utf-8")

        fleet_env = {
            "PATH": os.defpath,
            "HOME": str(tmp_path),
            "LANG": "C.UTF-8",
            "LU_HOST_CONTEXT": str(host_file),
        }

        def fleet_cli(*args: str) -> dict[str, object]:
            proc = subprocess.run(
                [sys.executable, "-I", "-m", "lu_machinery.fleet_comms", *args],
                env=fleet_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0, f"args={args}\nstdout={proc.stdout}\nstderr={proc.stderr}"
            return json.loads(proc.stdout)

        fleet_cli(
            "channel", "create", "cto",
            "--subscriber", "claude-cto", "--subscriber", "claude-devops",
            "--root", str(plane_root),
        )
        inbound = fleet_cli(
            "channel", "publish", "cto",
            "AC-04 trial order: drain mail, reply, hand off, return to Claude.",
            "--sender", "owner-trial", "--recipient", "claude-cto",
            "--kind", "order", "--idempotency-key", "ac04-in-1",
            "--root", str(plane_root),
        )

        monkeypatch.setenv("LU_CONFIG_DIR", str(override_cfg))
        monkeypatch.setenv("GROK_HOME", str(grok_home))
        ctx = svc.load_host_context(role="state", env={"LU_HOST_CONTEXT": str(host_file)})

        # 1. Switch seat selection to Grok 5.
        assert svc.selection(ctx, "grok") == ("grok", "default")
        assert (cfg / "cto-provider").read_text() == "grok\n"

        # 2. Run the real package start-grok-cto.sh in the isolated workspace.
        invocation = "c" * 32
        env = launcher_environment(
            tmp_path=tmp_path,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            LU_HOST_CONTEXT=str(host_file),
            LU_CONFIG_DIR=str(override_cfg),
            LU_PYTHON=str(layout.python),
            LU_STATE_ROOT=str(state_root),
            LU_MONITOR_LOOPBACK=monitor_url,
            GROK_HOME=str(grok_home),
            LC_WORKSPACE_ROOT=str(workspace),
            LU_CTO_INVOCATION=invocation,
            XAI_API_KEY="sk-must-be-dropped-by-sanitizer",
        )
        for conflict in ("LU_TASKS_DIR", "LU_GITHUB_CACHE_DIR", "FLEET_COMMS_ROOT", "DELEGATE_MONITOR_API"):
            env.pop(conflict, None)
        grok_launcher = package_root / "lu_machinery/start-grok-cto.sh"
        result = subprocess.run(
            [str(grok_launcher), "--role-file", str(role_file)],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
        receipt = json.loads(receipt_json.read_text(encoding="utf-8"))
        argv = receipt["argv"]
        assert argv[argv.index("-m") + 1] == "grok-5"
        assert argv[argv.index("--effort") + 1] == "high"
        assert "--no-subagents" in argv
        assert "--no-plan" in argv
        assert "--always-approve" in argv
        assert "references/grok.md" in argv[-1]
        assert "Ukrainian" in argv[-1]

        # 3. After Grok exits cleanly, lease is released, handoff note exists, outbound mail arrived, and provider is claude/a.
        assert store.lease_projection(stream)[1] == "released"
        assert handoff_file.is_file() and "Continue on Claude (AC-04)" in handoff_file.read_text(encoding="utf-8")
        assert (cfg / "cto-provider").read_text() == "claude\n"
        assert (cfg / "claude-account").read_text() == "a\n"
        worker_mail = fleet_cli(
            "deliveries", "receive-all",
            "--recipient", "claude-devops", "--worker-id", "claude-devops",
            "--root", str(plane_root),
        )
        assert len(worker_mail["deliveries"]) == 1
        assert "handing back to Claude" in worker_mail["deliveries"][0]["body"]
        assert inbound["message_id"]

        # 4. Restart back to Claude succeeds and proves recovery on the same stream.
        claude_invocation = "d" * 32
        monkeypatch.setenv("INVOCATION_ID", claude_invocation)
        client = svc.RemoteEpicClient(base=monitor_url)
        claude_holder = LeaseHolder("claude", "claude-code", "claude-cto", os.getpid(), host_id="trial-host")
        claude_lease, _ = client.claim(stream_id=stream, holder=claude_holder, lineage_id="ac04-handback")
        capsule = state_root / ".agent/session-capsules" / stream.replace(":", "-") / "claude-handback.json"
        capsule.parent.mkdir(parents=True, exist_ok=True)
        capsule.write_text(json.dumps(dict(
            session_id=claude_lease.session_id,
            lease_id=claude_lease.lease_id,
            launcher="start-claude-cto.sh",
            process_id=os.getpid(),
        )))
        lease_env = workspace / ".claude/epics-epic/session-lease.env"
        lease_env.parent.mkdir(parents=True, exist_ok=True)
        lease_env.write_text(
            f"export SESSION_STREAM_ID={stream}\n"
            f"export SESSION_STREAM_SESSION_ID={claude_lease.session_id}\n"
            f"export SESSION_STREAM_LEASE_ID={claude_lease.lease_id}\n"
            f"export SESSION_STREAM_GENERATION={claude_lease.generation}\n"
            f"export SESSION_STREAM_FENCING_TOKEN={claude_lease.fencing_token}\n"
            f"export SESSION_STREAM_AGENT=claude\n"
            f"export SESSION_STREAM_HARNESS=claude-code\n"
            f"export SESSION_STREAM_INSTANCE_ID=claude-cto\n"
            f"export SESSION_STREAM_PROCESS_ID={os.getpid()}\n"
            f"export SESSION_SUPERVISOR_CAPSULE_PATH={shlex.quote(str(capsule))}\n"
            f"export LU_MONITOR_HOST_ID=trial-host\n"
            f"export LU_CTO_INVOCATION={claude_invocation}\n"
        )
        claude_start = datetime.now(UTC) - timedelta(seconds=1)
        claude_session = "claude-handback-session-1"
        claude_transcript = tmp_path / f"{claude_session}.jsonl"
        with monkeypatch.context() as patch:
            for key, value in svc.receipt(ctx)[1].items():
                patch.setenv(key, value)
            patch.setenv("LU_STATE_ROOT", str(state_root))
            patch.setenv("SESSION_SEAT", "cto")
            patch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
            patch.setenv("CLAUDE_ENV_FILE", str(tmp_path / "claude.env"))
            gate = phase_session_record(SimpleNamespace(
                record_session_id=claude_session,
                repo_root=str(state_root),
                transcript_path=str(claude_transcript),
                source="startup",
                observed_model=None,
                agent_type=None,
                profile_id=None,
            ))
            assert gate["status"] == "ok", gate
        claude_transcript.write_text(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 50}}}) + "\n")
        assert svc.back(ctx, "claude", claude_start) == claude_session


def test_grok_usage_reads_documented_records_and_rejects_fast_in_every_file(tmp_path):
    """Defect class: Grok recovery misses mid-turn updates.jsonl or usage.json session totals, or ignores fast models in summary.json/updates.jsonl (F2)."""
    session = "11111111-1111-4111-8111-111111111111"
    start = datetime.now(UTC) - timedelta(seconds=5)

    # 1. Healthy mid-turn updates.jsonl envelope (params._meta.totalTokens on agent_message_chunk, no usage.json yet) -> recovers.
    d1 = tmp_path / "case1" / session
    d1.mkdir(parents=True)
    (d1 / "updates.jsonl").write_text(json.dumps({
        "timestamp": 1798877000,
        "method": "session/update",
        "params": {
            "_meta": {"totalTokens": 1245},
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Checking inbox."}},
        },
    }) + "\n", encoding="utf-8")
    assert svc._grok_usage(d1 / "usage.json", session, start) is True

    # 2. Healthy usage.json with session totals and no completed turn yet -> recovers.
    d2 = tmp_path / "case2" / session
    d2.mkdir(parents=True)
    (d2 / "usage.json").write_text(json.dumps({
        "session": {"inputTokens": 200, "outputTokens": 0, "totalTokens": 200, "modelCalls": 1},
        "turns": [],
    }), encoding="utf-8")
    assert svc._grok_usage(d2 / "usage.json", session, start) is True

    # 3. Clean usage.json + fast current_model_id in summary.json -> raises FastModelReported.
    d3 = tmp_path / "case3" / session
    d3.mkdir(parents=True)
    (d3 / "summary.json").write_text(json.dumps({"current_model_id": "grok-5-fast"}), encoding="utf-8")
    (d3 / "usage.json").write_text(json.dumps({
        "session": {"inputTokens": 200, "totalTokens": 200, "modelCalls": 1}, "turns": [],
    }), encoding="utf-8")
    with pytest.raises(svc.FastModelReported):
        svc._grok_usage(d3 / "usage.json", session, start)

    # 4. Clean usage.json + fast model inside updates.jsonl params.update -> raises FastModelReported.
    d4 = tmp_path / "case4" / session
    d4.mkdir(parents=True)
    (d4 / "usage.json").write_text(json.dumps({
        "session": {"inputTokens": 200, "totalTokens": 200, "modelCalls": 1}, "turns": [],
    }), encoding="utf-8")
    (d4 / "updates.jsonl").write_text(json.dumps({
        "timestamp": 1798877001,
        "method": "session/update",
        "params": {"update": {"sessionUpdate": "model_changed", "served_model": "grok-5-fast"}},
    }) + "\n", encoding="utf-8")
    with pytest.raises(svc.FastModelReported):
        svc._grok_usage(d4 / "usage.json", session, start)

    # 5. Fast primaryModelId in usage.json turns (including >16 KiB multi-turn files) -> raises FastModelReported.
    d5 = tmp_path / "case5" / session
    d5.mkdir(parents=True)
    ended = start.isoformat()
    turns = [
        {"turnNumber": idx, "endedAt": ended, "primaryModelId": "grok-5-build",
         "inputTokens": 200, "totalTokens": 200, "modelCalls": 1}
        for idx in range(1, 140)
    ]
    turns.append({"turnNumber": 140, "endedAt": ended, "primaryModelId": "grok-5-fast",
                  "inputTokens": 200, "totalTokens": 200, "modelCalls": 1})
    (d5 / "usage.json").write_text(json.dumps({
        "session": {"inputTokens": 28000, "totalTokens": 28000, "modelCalls": 140},
        "turns": turns,
    }), encoding="utf-8")
    assert (d5 / "usage.json").stat().st_size > 16384
    with pytest.raises(svc.FastModelReported):
        svc._grok_usage(d5 / "usage.json", session, start)

    # 6. Partial/corrupt summary.json and partial trailing line in updates.jsonl do not hide fast model.
    d6 = tmp_path / "case6" / session
    d6.mkdir(parents=True)
    (d6 / "summary.json").write_text("{truncated", encoding="utf-8")
    (d6 / "updates.jsonl").write_text(
        json.dumps({"params": {"update": {"served_model": "grok-5-fast"}}}) + "\n{partial",
        encoding="utf-8",
    )
    with pytest.raises(svc.FastModelReported):
        svc._grok_usage(d6 / "usage.json", session, start)


def test_grok_fast_model_stops_run_immediately_even_when_forced_or_after_recovery(seat, monkeypatch, tmp_path):
    """Defect class: fast_model_reported keeps a forced or already-recovered Grok CTO session running instead of stopping it immediately (F3)."""
    cfg = seat.cto.config_dir
    (cfg / "cto-provider").write_text("grok\n")
    override_dir = tmp_path / "override-cfg"
    override_dir.mkdir()
    (override_dir / "model_catalog.yaml").write_text(
        "models:\n  xai-grok5:\n    observed_name:\n      selector: grok-5\n      reported: grok-5-build\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LU_CONFIG_DIR", str(override_dir))
    monkeypatch.setattr(svc, "launch", lambda *_: "%1")
    monkeypatch.setattr(svc, "_scopes", lambda: [])
    live = [(True, svc._Pane("@0", "%1", 1, True, None))]
    monkeypatch.setattr(svc, "_terminal", lambda: live[0])
    sleeps = []

    def bounded_sleep(delay):
        sleeps.append(delay)
        if len(sleeps) >= 3:
            live[0] = (True, None)

    monkeypatch.setattr(svc, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=bounded_sleep))

    # Case A: Forced start (after CTO_START_TIMEOUT) sees FastModelReported on tick 1 -> aborts immediately.
    svc._report(seat, "down", provider="grok", reason="CTO_START_TIMEOUT")

    def raise_fast(*_args):
        raise svc.FastModelReported()

    monkeypatch.setattr(svc, "back", raise_fast)
    assert svc.main(["run"]) == 3
    assert svc._status(seat)["reason"] == "CTO_GROK_FAST_MODEL_REPORTED"
    assert sleeps == []

    # Case B: Session recovers cleanly, then switches to a fast model mid-session -> aborts on next poll.
    live[0] = (True, svc._Pane("@0", "%1", 1, True, None))
    session = "22222222-2222-4222-8222-222222222222"
    session_dir = tmp_path / "grok-home" / "sessions" / "ws" / session
    session_dir.mkdir(parents=True)
    usage_file = session_dir / "usage.json"
    usage_file.write_text(json.dumps({
        "session": {"inputTokens": 100, "totalTokens": 100, "modelCalls": 1}, "turns": [],
    }), encoding="utf-8")
    update_session(session, transcript_path=str(usage_file), source="startup",
                   observed_model="grok-5", state_root=seat.state_root)
    svc._report(seat, "down", provider="grok", reason=None)
    monkeypatch.setattr(svc, "back", lambda *_: session)

    def flip_to_fast(_delay):
        sleeps.append(_delay)
        if len(sleeps) == 1:
            (session_dir / "summary.json").write_text(json.dumps({"current_model_id": "grok-5-fast"}), encoding="utf-8")
        elif len(sleeps) >= 3:
            live[0] = (True, None)

    monkeypatch.setattr(svc, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=flip_to_fast))
    assert svc.main(["run"]) == 3
    assert svc._status(seat)["reason"] == "CTO_GROK_FAST_MODEL_REPORTED"
    assert len(sleeps) == 1

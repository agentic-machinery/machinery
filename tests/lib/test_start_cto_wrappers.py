"""CTO wrappers use registered driver identity and preserve every refusal gate."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.session_streams.db import SessionStreamDatabase
from lu_machinery.session_streams.model import LeaseHolder
from lu_machinery.session_streams.store import NotFoundError, SessionStreamStore
from tests.epics_monitor_stub import epics_monitor_stub as epics_monitor_stub
from tests.epics_monitor_stub import isolated_monitor_state as isolated_monitor_state
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import HostLayout, build_host_layout
from tests.host_context.conftest import git as fixture_git
from tests.launcher_sandbox import bind_launcher_environment, copy_launcher_sources, launcher_environment
from tests.lib.test_claude_cap_guard import launch_with_usage as _usage_fixture
from tests.lib.test_launcher_contract import REPO as REPO
from tests.lib.test_launcher_contract import _core_canary_failure_fixture as _core_canary_failure_fixture
from tests.lib.test_launcher_contract import run_launcher as run_launcher
from tests.lib.test_launcher_driver_scope import scope_sandbox as scope_sandbox
from tests.rules_core_view import _build_view as _build_view

CURRENT_SOL = current_sol()

WRAPPERS = ("start-claude-cto.sh", "start-codex-cto.sh")
launch_with_usage = _usage_fixture
# The epics stream id comes from the registry, so a re-rooted epic needs no test edit.
_STREAMS = yaml.safe_load((machinery_path('config/issue_streams.yaml')).read_text(encoding="utf-8"))["streams"]
EPICS_STREAM = f"epic:{_STREAMS['epics']['epics'][0]}"


@pytest.fixture(autouse=True)
def clean_selection(monkeypatch: pytest.MonkeyPatch, _launcher_parent_environment: dict[str, str]) -> None:
    for key in (
        "LAUNCHER_MODEL",
        "LAUNCHER_EFFORT",
        "LU_CLAUDE_CAP_OVERRIDE",
        "SESSION_SUPERVISOR_WAKE_DELIVERY",
        "SESSION_SUPERVISOR_WAKE_STREAM",
        "LC_DRIVER_LEASE_ENABLED",
    ):
        if key not in _launcher_parent_environment:
            monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("name", WRAPPERS)
@pytest.mark.parametrize("case", ("default", "model", "effort", "environment", "precedence"))
def test_cto_selection_and_dry_run(name: str, case: str, launch_with_usage) -> None:
    model = "claude-sonnet-5-5" if name == WRAPPERS[0] else CURRENT_SOL
    alternate = "claude-fable-5-1" if name == WRAPPERS[0] else model
    args: tuple[str, ...] = ()
    env: dict[str, str] = {}
    expected_model, effort = model, "high"
    if case == "model":
        args, expected_model = ("--model", alternate), alternate
    elif case == "effort":
        args, effort = ("--effort=medium",), "medium"
    elif case == "environment":
        env, expected_model, effort = {"LAUNCHER_MODEL": alternate, "LAUNCHER_EFFORT": "medium"}, alternate, "medium"
    elif case == "precedence":
        # The current Sol offers only medium and high (models.<id>.efforts), so its CLI effort is medium.
        cli_effort = "xhigh" if name == WRAPPERS[0] else "medium"
        env = {"LAUNCHER_MODEL": "not-certified", "LAUNCHER_EFFORT": "low"}
        args, effort = ("--model=" + model, "--effort", cli_effort), cli_effort
    result = launch_with_usage("0", *args, name=name, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    command = shlex.split(
        next(line.removeprefix("would exec ") for line in result.stdout.splitlines() if line.startswith("would exec "))
    )
    assert command[command.index("--model") + 1] == expected_model
    if name == WRAPPERS[0]:
        assert command[command.index("--effort") + 1] == effort
    else:
        assert f"model_reasoning_effort={effort}" in command
    provider = "claude" if name == WRAPPERS[0] else "codex"
    assert f"stream={EPICS_STREAM} agent={provider}" in result.stdout
    assert f"slot={provider}-epics" in result.stdout
    assert ".claude/epics-epic/DRIVER-STATE.md" in result.stdout
    # The Claude CTO seat binds lane cto and the cto skill (#12496); Codex keeps drive-epic.
    binding = "cto" if name == WRAPPERS[0] else "drive-epic"
    assert f"would bind {binding} after lease" in result.stdout
    assert "LAUNCHER_DRY_RUN=1" in result.stdout
    assert not (Path(result.args[0]).parent / ".claude/epics-epic/DRIVER-STATE.md").exists()


@pytest.mark.parametrize("name", (*WRAPPERS, "start-claude-driver.sh", "start-codex-driver.sh"))
def test_epics_selector_is_registered_for_both_driver_seats(name, launch_with_usage) -> None:
    result = launch_with_usage("0", "--epic", "epics", name=name)
    assert result.returncode == 0, result.stderr
    assert f"stream={EPICS_STREAM}" in result.stdout
    assert "session epic=epics" in result.stdout


@pytest.mark.parametrize("name", WRAPPERS)
@pytest.mark.parametrize("args", (("--force",), ("--epic", "infra", "--force"), ("--model", "opus", "--force")))
def test_cto_force_is_refused_before_any_driver_work(name, args, launch_with_usage) -> None:
    result = launch_with_usage("0", *args, name=name)
    assert result.returncode == 2
    assert "CTO launchers reject --force" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("name", WRAPPERS)
@pytest.mark.parametrize(
    "selector, message", (("no-such-stream", "unknown lane selector"), ("docs-knowledge", "not registered"))
)
def test_cto_unregistered_selectors_stay_refused(name, selector, message, launch_with_usage) -> None:
    result = launch_with_usage("0", "--epic", selector, name=name)
    assert result.returncode == 2, result.stderr
    assert message in result.stderr
    assert "would claim lease" not in result.stdout
    assert "would exec" not in result.stdout


def test_epics_stream_key_is_distinct_from_nested_epics_and_duplicate_keys(tmp_path: Path) -> None:
    registry = tmp_path / "issue_streams.yaml"
    valid = 'schema_version: 1\nstreams:\n  epics:\n    title: "Coordination"\n    epics: [10453]\n  infra:\n    epics: [6943]\n'
    script = 'source "$1"; _launcher_stream_anchor_epic epics'
    for suffix, code, expected in (
        ("", 0, "10453"),
        ("  epics:\n    epics: [99999]\n", 1, ""),
        ("  infra:\n    epics: [99999]\n", 1, ""),
    ):
        registry.write_text(valid + suffix)
        result = subprocess.run(
            ["bash", "-c", script, "fixture", str(machinery_path('lib/handoff_identity.sh'))],
            env={**launcher_environment(), "HANDOFF_ISSUE_STREAMS_YAML": str(registry)},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == code, result.stderr
        assert result.stdout == expected


def _runtime_checkout(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    launcher, _, _ = _core_canary_failure_fixture(tmp_path)
    root = launcher.parent
    env = scope_sandbox(root, tmp_path)
    # Only preparation and provider execution are fake. Slot validation, scope
    # re-entry, common supervisor and remote lease refusals execute real code.
    (root / "lu_machinery/lib/deploy_extensions.sh").write_text("deploy_agent_extensions() { :; }\n")
    for provider in ("claude", "codex"):
        (root / f"lu_machinery/launchers/{provider}.sh").write_text("""launcher_adapter_validate() { :; }
launcher_adapter_preflight() { :; }
launcher_adapter_canary() { printf 'CANARY_STARTED\\n'; return 1; }
launcher_adapter_exec() { printf 'PROVIDER_STARTED\\n'; }
""")
    # The fixture interpreter forwards the real remote supervisor against an
    # owned loopback service. No production stream or provider is contacted.
    runner = root / ".venv/bin/python"
    module = f"import sys; sys.path.insert(0, {str(REPO)!r}); from lu_machinery.session_supervisor import main; raise SystemExit(main(sys.argv[1:]))"
    runner.write_text(f"""#!/usr/bin/env bash
if [ "${{1:-}}" = -m ] && [ "${{2:-}}" = lu_machinery.session_supervisor ]; then
  shift 2
  exec {shlex.quote(sys.executable)} -c {shlex.quote(module)} "$@"
fi
exec {shlex.quote(sys.executable)} "$@"
""")
    runner.chmod(0o755)
    return root, env


@pytest.mark.parametrize(
    "name, model_args",
    ((WRAPPERS[0], ()), (WRAPPERS[1], ()), (WRAPPERS[0], ("--model", "opus"))),
)
@pytest.mark.parametrize("refusal", ("occupied", "duplicate", "identity", "slot"))
def test_cto_epics_refusal_gates_execute_without_dry_run(
    tmp_path: Path, name: str, refusal: str, model_args: tuple[str, ...]
) -> None:
    root, env = _runtime_checkout(tmp_path)
    provider = "claude" if name == WRAPPERS[0] else "codex"
    store = SessionStreamStore(SessionStreamDatabase(tmp_path / "streams.sqlite3"))
    if refusal in {"occupied", "duplicate"}:
        store.open_session(
            stream_id=EPICS_STREAM,
            holder=LeaseHolder(
                agent=provider if refusal == "duplicate" else "grok",
                harness="claude-code" if provider == "claude" else "codex-cli",
                instance_id="existing-supervisor",
                process_id=os.getpid(),
                task_id="fixture-holder",
            ),
            lineage_id="fixture-lineage",
            ttl_seconds=900,
        )
        before = store.dump_stream(EPICS_STREAM)
        env["SESSION_INSTANCE_ID"] = "existing-supervisor" if refusal == "duplicate" else "candidate-supervisor"
    elif refusal == "identity":
        env.update(SESSION_SUPERVISOR_WAKE_DELIVERY="fixture-event", SESSION_SUPERVISOR_WAKE_STREAM="epic:6943")
    else:
        # Remove only the candidate's actual roster slot in the copied registry.
        roster = root / "lu_machinery/config/area_assignments.yaml"
        roster.write_text(roster.read_text().replace(f"      - {provider}-epics\n", ""))
    with epics_monitor_stub(store) as monitor_url:
        result = run_launcher(
            name,
            "--epic",
            "epics",
            *model_args,
            root=root,
            dry_run=False,
            env={**env, "LU_MONITOR_LOOPBACK": monitor_url},
        )
    assert result.returncode == (2 if refusal == "slot" else 1), result.stdout + result.stderr
    if refusal in {"occupied", "duplicate"}:
        assert "already has live session" in result.stderr
        assert store.dump_stream(EPICS_STREAM) == before
    elif refusal == "identity":
        assert "supervisory event stream does not match this launcher" in result.stderr
        with pytest.raises(NotFoundError, match=f"stream not found: {EPICS_STREAM}"):
            store.dump_stream(EPICS_STREAM)
    else:
        assert f"'{provider}-epics'" in result.stderr
        assert "not registered" in result.stderr
    assert "CANARY_STARTED" not in result.stdout
    assert "PROVIDER_STARTED" not in result.stdout


@pytest.mark.parametrize(
    "name, model",
    ((WRAPPERS[0], "claude-sonnet-5-5"), (WRAPPERS[0], "claude-opus-5-5[1m]"), (WRAPPERS[1], CURRENT_SOL)),
)
def test_scope_reentry_preserves_cto_defaults_and_explicit_opus(tmp_path: Path, name: str, model: str) -> None:
    root, env = _runtime_checkout(tmp_path)
    core = root / "lu_machinery/lib/launcher_core.sh"
    core.write_text(
        core.read_text()
        + """
launcher_load_rules_core() { printf 'REENTRY:%s|%s|%s|%s\\n' "${0##*/}" "$LC_EPIC" "$LC_MODEL" "$LC_EFFORT"; exit 0; }
"""
    )
    args = ("--model", model) if "opus" in model else ()
    result = run_launcher(name, *args, root=root, dry_run=False, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"REENTRY:{name}|epics|{model}|high\n" in result.stdout
    assert Path(env["FAKE_STARTS"]).read_text().splitlines() == ["start"]


@pytest.mark.parametrize(
    "name, args, model",
    (
        (WRAPPERS[0], (), "claude-sonnet-5-5"),
        (WRAPPERS[0], ("--model", "opus"), "claude-opus-5-5[1m]"),
        (WRAPPERS[1], (), CURRENT_SOL),
    ),
)
def test_supervisor_successor_reenters_cto_wrapper(
    tmp_path: Path, name: str, args: tuple[str, ...], model: str
) -> None:
    core = (machinery_path('lib/launcher_core.sh')).read_text()
    core += """
launcher_load_rules_core() {
  [ "$SESSION_SUPERVISOR_WAKE_STREAM" = epic:10453 ] || exit 94
  [ "$SESSION_SUPERVISOR_WAKE_DELIVERY" = fixture-event ] || exit 95
  [ "$LC_SUPERVISORY_PREDECESSOR_GENERATION" = 1 ] || exit 96
  [ -z "${SESSION_STREAM_LEASE_ID:-}" ] || exit 97
  [ -z "${SESSION_STREAM_SESSION_ID:-}" ] || exit 98
  printf 'SUCCESSOR:%s|%s|%s|%s\\n' "${0##*/}" "$LC_EPIC" "$LC_MODEL" "$LC_EFFORT"
  printf 'CAPTURED:'
  printf '%s\\0' "${LC_DRIVER_ORIGINAL_ARGS[@]}"
  exit 0
}
"""
    root = _build_view(
        tmp_path / "checkout",
        {
            ("lu_machinery", "lib", "launcher_core.sh"): core,
            ("lu_machinery", "lib", "claude_weekly_used.py"): "print('0')\n",
            ("lu_machinery", "lib", "session_supervisor.sh"): (machinery_path('lib/session_supervisor.sh')).read_text(),
            ("lu_machinery", "ai_agent_bridge", "inbox_watch.sh"): "",
        },
    )
    home = tmp_path / "home"
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True)
    config = tmp_path / "source policy"
    config.mkdir()
    role = "fixture role with spaces\nsecond line\n" + "ї" * 30000
    assert len(role.encode()) < 131072 < len(json.dumps(role).encode())
    (config / "CTO-ROLE-PROMPT.txt").write_text(role + "\n\n")
    # This source-only template mirrors the admitted wrapper, with test-owned
    # policy inputs. Authentication and launch executables below are fakes.
    wrapper = bindir / "lu-start-cto"
    wrapper_source = r"""#!/usr/bin/env bash
set -euo pipefail
REPO=@REPO@
CFG=@CFG@
ROLE=$CFG/CTO-ROLE-PROMPT.txt
ACCT_FILE=$CFG/claude-account
MODEL=@MODEL@
EFFORT=@EFFORT@
KICK=@KICK@

HERE=0
ACCT=""
for arg in "$@"; do
  case "$arg" in
    --here) HERE=1 ;;
    a|b) ACCT=$arg ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $arg (usage: lu-start-cto [a|b] [--here])" >&2; exit 2 ;;
  esac
done
[ -r "$ROLE" ] || { echo "missing $ROLE" >&2; exit 4; }
pgrep -f "operator-appointed CTO AND cross-epic" >/dev/null && { echo "refused: a CTO process is still running" >&2; exit 3; }
if [ -z "$ACCT" ]; then
  ACCT=$(tr -d '[:space:]' < "$ACCT_FILE" 2>/dev/null || true)
  [ "$ACCT" = b ] || ACCT=a
fi
if [ "$ACCT" = b ]; then DIR=@ACCOUNT@; else DIR=@ACCOUNT@; fi
[ -s "$DIR/.credentials.json" ] || { echo "refused: account $ACCT ($DIR) is not logged in" >&2; exit 4; }
CLAUDE_CONFIG_DIR=$DIR claude auth status 2>/dev/null | grep -q '"loggedIn": true' \
  || { echo "refused: account $ACCT is not logged in; run: CLAUDE_CONFIG_DIR=$DIR claude, then /login" >&2; exit 4; }
printf '%s\n' "$ACCT" > "$ACCT_FILE"
export CLAUDE_CONFIG_DIR=$DIR
echo "CTO seat: Claude account $ACCT ($DIR)"

LAUNCH=(./start-claude-cto.sh --epic epics --model "$MODEL" --effort "$EFFORT" "$KICK" -- --dangerously-skip-permissions --append-system-prompt "$(cat "$ROLE")")
if [ "$HERE" = 1 ]; then
  cd "$REPO" && exec "${LAUNCH[@]}"
fi
tmux has-session -t =cto 2>/dev/null && { echo "refused: tmux session cto exists (use --here inside it)" >&2; exit 3; }
tmux new-session -d -s cto -c "$REPO" -e "CLAUDE_CONFIG_DIR=$DIR" "./start-claude-cto.sh --epic epics --model $MODEL --effort $EFFORT \"$KICK\" -- --dangerously-skip-permissions --append-system-prompt \"\$(cat '$ROLE')\"; exec bash"
echo "started; attach with: tmux attach -t cto"
"""
    for key, value in {
        "REPO": str(root),
        "CFG": str(config),
        "MODEL": "claude-opus-5-5",
        "EFFORT": "high",
        "KICK": "fixture kick with spaces",
        "ACCOUNT": str(tmp_path / "fake-account"),
    }.items():
        wrapper_source = wrapper_source.replace("@" + key + "@", shlex.quote(value))
    wrapper.write_text(wrapper_source)
    wrapper.chmod(0o755)
    account = tmp_path / "fake-account"
    account.mkdir()
    (account / ".credentials.json").write_text("fixture-only")
    (config / "claude-account").write_text("b\n")
    cli = bindir / "claude"
    cli.write_text("#!/bin/sh\nprintf '%s\\n' '{\"loggedIn\": true}'\n")
    cli.chmod(0o755)
    pgrep = bindir / "pgrep"
    pgrep.write_text("#!/bin/sh\nexit 1\n")
    pgrep.chmod(0o755)
    generated = (
        "--epic",
        "epics",
        "--model",
        "claude-opus-5-5",
        "--effort",
        "high",
        "fixture kick with spaces",
        "--",
        "--dangerously-skip-permissions",
        "--append-system-prompt",
        role,
    )
    supported = name == WRAPPERS[0] and bool(args)
    captured = generated if supported else args
    if name == WRAPPERS[0]:
        from lu_machinery.session_supervisor import (
            SupervisorError,
            cto_wrapper_signature,
        )

        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(root)
            if supported:
                assert len(cto_wrapper_signature(wrapper, root, root / name, list(captured))) == 64
                # A CR is shell data, not a line boundary before a comment.
                # Admission must not discard executable policy suffix bytes.
                wrapper.write_bytes(
                    wrapper_source.replace("MODEL=claude-opus-5-5", "MODEL=claude-opus-5-5\r#$(printf altered)").encode()
                )
                with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
                    cto_wrapper_signature(wrapper, root, root / name, list(captured))
                wrapper.write_bytes(wrapper_source.encode())
                assert len(cto_wrapper_signature(wrapper, root, root / name, list(captured))) == 64
            else:
                with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
                    cto_wrapper_signature(wrapper, root, root / name, list(captured))
    # Exercise the actual watcher preflight with the metadata transported by
    # start_inbox_watch, rather than copying the launcher's locals into a probe.
    probe = tmp_path / "watcher_probe.py"
    probe.write_text(f"""import fcntl, hashlib, os, stat, sys
from tempfile import TemporaryFile
from types import SimpleNamespace
from unittest.mock import Mock, patch
sys.path[:0] = [{str(REPO)!r}, {str(REPO / "lu_machinery")!r}]
from lu_machinery.ai_agent_bridge import _inbox_watch as watch
assert os.getppid() == int(os.environ['FIXTURE_WATCHER_PARENT'])
assert os.getpid() == int(os.environ['FIXTURE_WATCHER_PID'])
with open(f'/proc/self/task/{{os.getpid()}}/children') as children:
    assert not children.read().strip()
available = watch.preflight_supervisory_successor()
if not available:
    service = Mock()
    supervisor = Mock()
    lease = SimpleNamespace(session_id='fixture-predecessor', stream_id='epic:10453', generation=1)
    request = watch.SupervisoryRequest('fixture-event', lease.stream_id, 'restart', 1)
    delivery = SimpleNamespace(delivery_id='fixture-event', state='queued')
    with patch.object(watch, 'pending_supervisory_delivery', return_value=delivery), \\
         patch.object(watch, 'read_supervisory_request', return_value=request):
        assert watch.consume_supervisory_event(
            service, supervisor, lease, restart_preflight=watch.preflight_supervisory_successor,
        ) is None
    service.claim_next_delivery.assert_not_called()
    service.record_supervisory_consumption.assert_not_called()
    supervisor.handoff_driver.assert_not_called()
    print('WATCHER_REFUSED_NO_CLAIM_CONSUME_PREPARE', flush=True)
else:
    print('WATCHER_SUPPORTED', flush=True)
# Unknown or malformed CTO capture must never fall back to generic CLI success.
if os.path.basename(os.environ['LC_SUPERVISORY_ENTRYPOINT']) == 'start-claude-cto.sh':
    # Repeated preflight must reopen at offset zero, preserving F1 parity.
    assert watch.preflight_supervisory_successor() == available
    os.environ.pop('LC_SUPERVISORY_ORIGINAL_ARGS_FD', None)
    assert not watch.preflight_supervisory_successor()
    os.environ['LC_SUPERVISORY_ORIGINAL_ARGS_FD'] = '215'
    assert stat.S_ISREG(os.fstat(215).st_mode)
    assert os.fstat(215).st_nlink == 0
    assert fcntl.fcntl(215, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
    raw = os.pread(215, os.fstat(215).st_size, 0)
    assert hashlib.sha256(raw).hexdigest() == os.environ['FIXTURE_ARGV_SHA256']
    assert raw.count(b'\\0') == int(os.environ['FIXTURE_ARGV_COUNT'])
    saved = os.dup(215)
    with TemporaryFile() as malformed:
        malformed.write(b'\\xff\\0')
        malformed.flush()
        os.dup2(malformed.fileno(), 215)
        # Invalid bytes refuse inside preflight, keeping the watcher alive and
        # leaving the queued delivery untouched even for a supported launcher.
        assert not watch.preflight_supervisory_successor()
        service = Mock()
        supervisor = Mock()
        lease = SimpleNamespace(session_id='fixture-predecessor', stream_id='epic:10453', generation=1)
        request = watch.SupervisoryRequest('fixture-event', lease.stream_id, 'restart', 1)
        delivery = SimpleNamespace(delivery_id='fixture-event', state='queued')
        with patch.object(watch, 'pending_supervisory_delivery', return_value=delivery), \\
             patch.object(watch, 'read_supervisory_request', return_value=request):
            assert watch.consume_supervisory_event(
                service, supervisor, lease, restart_preflight=watch.preflight_supervisory_successor,
            ) is None
        service.claim_next_delivery.assert_not_called()
        service.record_supervisory_consumption.assert_not_called()
        supervisor.handoff_driver.assert_not_called()
        malformed.seek(0)
        malformed.truncate()
        malformed.write(b'unterminated')
        malformed.flush()
        assert not watch.preflight_supervisory_successor()
    os.close(215)
    assert not watch.preflight_supervisory_successor()
    os.dup2(saved, 215)
    os.close(saved)
    assert watch.preflight_supervisory_successor() == available
raise SystemExit(0 if available else 3)
""")
    watcher = root / "lu_machinery/ai_agent_bridge/inbox_watch.sh"
    watcher.parent.mkdir(parents=True, exist_ok=True)
    watcher.write_text(f"#!/usr/bin/env bash\nexec {shlex.quote(sys.executable)} {shlex.quote(str(probe))}\n")
    watcher.chmod(0o755)
    script = r"""set -euo pipefail
source "$1"
LC_ROOT="$2"
LC_PROVIDER="$3"
LC_MODE=driver
LC_DURABLE_HELPER_ROOT="$2"
source "$2/lu_machinery/lib/launcher_core.sh"
LC_DRIVER_PROVIDER_COMMAND=claude
LC_DRIVER_PROVIDER_EXECUTABLE="$HOME/.local/bin/claude"
LC_DRIVER_LEASE_CLOSED=0
LC_SUPERVISORY_DELIVERY=fixture-event
export SESSION_STREAM_ID=epic:10453 SESSION_STREAM_GENERATION=1
export SESSION_STREAM_LEASE_ID=fixture-lease SESSION_STREAM_SESSION_ID=fixture-predecessor
shift 3
LC_DRIVER_ORIGINAL_ARGS=("$@")
# A live fake predecessor must survive a refused preflight. Only a successful
# preflight permits the exact predecessor stop and existing release/exec edge.
sleep 30 & predecessor=$!
trap 'kill "$predecessor" 2>/dev/null || true; wait "$predecessor" 2>/dev/null || true' EXIT
export FIXTURE_WATCHER_PARENT=$BASHPID
# Reap the small producer before exec, reproducing Bash's pre-exec race
# deterministically. The large payload partition must drain in Python first.
set -T
trap 'if [[ $BASH_COMMAND == exec\ \"\$\{PROJECT_PYTHON_COMMAND\[\@\]\}\"* || $BASH_COMMAND == exec\ \"\$watcher\"* ]]; then
  export FIXTURE_WATCHER_PID=$BASHPID
  if [[ $BASH_COMMAND == exec\ \"\$\{PROJECT_PYTHON_COMMAND\[\@\]\}\"* && $FIXTURE_REAP_CAPTURE = 1 ]]; then
    wait "$!"
    printf "CAPTURE_PRODUCER_REAPED\\n" >&2
  fi
fi' DEBUG
session_supervisor_start_inbox_watch
trap - DEBUG
watcher_rc=0
wait "$LC_SUPERVISORY_WATCH_PID" || watcher_rc=$?
cat <&216
LC_SUPERVISORY_WATCH_PID=""
session_supervisor_stop_inbox_watch
LC_SUPERVISORY_DELIVERY=fixture-event
if ! session_supervisor_preflight_successor; then
  [ "$watcher_rc" = 3 ] || exit 90
  kill -0 "$predecessor" || exit 91
  [ "$LC_DRIVER_LEASE_CLOSED" = 0 ] || exit 92
  printf 'PREDECESSOR_RETAINED\n'
  exit 3
fi
[ "$watcher_rc" = 0 ] || exit 89
kill -0 "$predecessor" || exit 91
[ "$LC_DRIVER_LEASE_CLOSED" = 0 ] || exit 92
kill "$predecessor"
wait "$predecessor" 2>/dev/null || true
trap - EXIT
if session_supervisor_exec_successor; then exit 93; fi
LC_DRIVER_LEASE_CLOSED=1
session_supervisor_exec_successor
"""
    scratch_root = tmp_path / "runtime scratch"
    for capture_tmpdir in (None, tmp_path / "ambient temp"):
        launcher_env = bind_launcher_environment(root, launcher_environment())
        launcher_env["LU_SCRATCH_ROOT"] = str(scratch_root)
        if capture_tmpdir is None:
            launcher_env.pop("TMPDIR", None)
        else:
            capture_tmpdir.mkdir()
            launcher_env["TMPDIR"] = str(capture_tmpdir)
        if supported:
            # Keep the huge UTF-8 input with TMPDIR set; use a small supported
            # vector for the deterministic pre-exec reap with TMPDIR unset.
            partition_role = role if capture_tmpdir is not None else ""
            (config / "CTO-ROLE-PROMPT.txt").write_text(partition_role + "\n\n")
            captured = (*generated[:-1], partition_role)
        raw = b"".join(arg.encode() + b"\0" for arg in captured)
        launcher_env["FIXTURE_ARGV_SHA256"] = hashlib.sha256(raw).hexdigest()
        launcher_env["FIXTURE_ARGV_COUNT"] = str(len(captured))
        launcher_env["FIXTURE_REAP_CAPTURE"] = "1" if capture_tmpdir is None else "0"
        result = subprocess.run(
            [
                "bash",
                "-c",
                script,
                str(root / name),
                str(root / "lu_machinery/lib/session_supervisor.sh"),
                str(root),
                "claude" if name == WRAPPERS[0] else "codex",
                *captured,
            ],
            cwd=root,
            env={
                **launcher_env,
                "LAUNCHER_DRY_RUN": "1",
                "HOME": str(home),
                "PATH": f"{bindir}{os.pathsep}{os.defpath}",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        if name == WRAPPERS[0] and capture_tmpdir is None:
            assert "CAPTURE_PRODUCER_REAPED\n" in result.stderr
        if name == WRAPPERS[0] and not supported:
            assert result.returncode == 3, result.stdout + result.stderr
            assert "cto-wrapper-unsupported" in result.stderr
            assert result.stdout == "WATCHER_REFUSED_NO_CLAIM_CONSUME_PREPARE\nPREDECESSOR_RETAINED\n"
            assert "SUCCESSOR:" not in result.stdout
        else:
            assert result.returncode == 0, result.stdout + result.stderr
            selected_model = "claude-opus-5-5" if supported else model
            assert result.stdout.startswith("WATCHER_SUPPORTED\n")
            assert f"SUCCESSOR:{name}|epics|{selected_model}|high\n" in result.stdout
            assert result.stdout.endswith("CAPTURED:" + "\0".join(captured) + "\0")
            assert (config / "claude-account").read_text() == "b\n"
        assert not list((scratch_root / "task-scratch").glob("cto-argument-capture.*"))


_REPO_ROOT = Path(__file__).resolve().parents[2]


_HANDOFF_IDENTITY = machinery_path("lib/handoff_identity.sh")


_ISSUE_STREAMS = machinery_path("config/issue_streams.yaml")


_LAUNCH_PATH_MINTS = (
    _HANDOFF_IDENTITY,
    machinery_path("lib/launcher_core.sh"),
    machinery_path("session_canary/recall_core.py"),
    machinery_path("session_canary/handoff_select.py"),
)


def _infra_harness_stream_id() -> str:
    """Anchor on the live infra-harness epic so succession cannot stale this suite."""
    epics = yaml.safe_load(_ISSUE_STREAMS.read_text(encoding="utf-8"))["streams"]["infra-harness"]["epics"]
    assert epics, "infra-harness must list at least one epic in issue_streams.yaml"
    return f"epic:{int(epics[0])}"


INFRA_STREAM_ID = _infra_harness_stream_id()


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("resolver", "expected"),
    [
        ("handoff_identity_for_epic", "claude-devops"),
        ("handoff_identity_for_gemini_epic", "gemini-devops"),
        ("handoff_identity_for_codex_epic", "codex-devops"),
        ("handoff_identity_for_cursor_epic", "cursor-devops"),
    ],
)
def test_devops_resolves_to_dedicated_provider_slot(resolver: str, expected: str) -> None:
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; "$2" devops', "bash", str(_HANDOFF_IDENTITY), resolver],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("resolver", "expected"),
    [
        ("handoff_identity_for_epic", "claude-open-model-data"),
        ("handoff_identity_for_gemini_epic", "gemini-open-model-data"),
        ("handoff_identity_for_codex_epic", "codex-open-model-data"),
        ("handoff_identity_for_cursor_epic", "cursor-open-model-data"),
        ("handoff_identity_for_grok_epic", "grok-open-model-data"),
    ],
)
def test_open_model_data_resolves_to_dedicated_provider_slot(resolver: str, expected: str) -> None:
    """Empty-roster areas keep minting {provider}-{area} so concurrent lanes do
    not share handoff files or session locks (#7597, #7600)."""
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; "$2" open-model-data', "bash", str(_HANDOFF_IDENTITY), resolver],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        ("infra", f"infra\t{INFRA_STREAM_ID}\n"),
        ("harness", f"infra\t{INFRA_STREAM_ID}\n"),
        ("infra.fleet-comms", f"infra\t{INFRA_STREAM_ID}\n"),
        ("devops", "devops\tepic:5703\n"),
        ("infra.devops", "devops\tepic:5703\n"),
        ("atlas", "atlas\tepic:4387\n"),
        ("practice", "practice\tepic:11151\n"),
        ("practice-hub", "atlas\tepic:4387\n"),
        ("atlas.practice", "atlas\tepic:4387\n"),
        ("hramatka", "hramatka\tepic:4542\n"),
        ("hramatka.lessons", "hramatka\tepic:4542\n"),
        ("folk", "folk\tepic:2836\n"),
        ("seminars-folk", "folk\tepic:2836\n"),
        ("bio", "bio\tepic:4431\n"),
        ("seminars-bio", "bio\tepic:4431\n"),
        ("corpus", "corpus\tepic:4706\n"),
        ("corpus-channels", "corpus\tepic:4706\n"),
        ("monitor", "monitor\tepic:7919\n"),
        ("infra.monitor", "monitor\tepic:7919\n"),
        ("ops-api", "monitor\tepic:7919\n"),
        ("ops.api", "monitor\tepic:7919\n"),
    ],
)
def test_legacy_selector_outputs_remain_byte_identical(selector: str, expected: str) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; launcher_selector_resolve "$2"',
            "bash",
            str(_HANDOFF_IDENTITY),
            selector,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("selector", "lane", "stream", "claude_slot", "gemini_slot", "grok_slot", "codex_slot"),
    [
        ("infra.fleet-comms", "infra", INFRA_STREAM_ID, "claude-infra", "gemini-infra", "grok-infra", "codex-infra"),
        ("infra.devops", "devops", "epic:5703", "claude-devops", "gemini-devops", "grok-devops", "codex-devops"),
        ("devops", "devops", "epic:5703", "claude-devops", "gemini-devops", "grok-devops", "codex-devops"),
        ("infra.monitor", "monitor", "epic:7919", "claude-monitor", "gemini-monitor", "grok-monitor", "codex-monitor"),
        ("monitor", "monitor", "epic:7919", "claude-monitor", "gemini-monitor", "grok-monitor", "codex-monitor"),
        ("atlas.practice", "atlas", "epic:4387", "claude-atlas", "gemini-atlas", "grok-atlas", "codex-atlas"),
        ("practice-hub", "atlas", "epic:4387", "claude-atlas", "gemini-atlas", "grok-atlas", "codex-atlas"),
        (
            "hramatka.lessons",
            "hramatka",
            "epic:4542",
            "claude-hramatka",
            "gemini-hramatka",
            "grok-hramatka",
            "codex-hramatka",
        ),
        ("corpus", "corpus", "epic:4706", "claude-corpus", "gemini-corpus", "grok-corpus", "codex-corpus"),
        ("corpus-channels", "corpus", "epic:4706", "claude-corpus", "gemini-corpus", "grok-corpus", "codex-corpus"),
    ],
)
def test_dot_notation_selector_resolves_stream_and_provider_handoff(
    selector: str,
    lane: str,
    stream: str,
    claude_slot: str,
    gemini_slot: str,
    grok_slot: str,
    codex_slot: str,
) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; printf "%s|%s|%s|%s|%s|%s" "$(launcher_selector_lane "$2")" "$(launcher_selector_stream "$2")" "$(handoff_identity_for_epic "$2")" "$(handoff_identity_for_gemini_epic "$2")" "$(handoff_identity_for_grok_epic "$2")" "$(handoff_identity_for_codex_epic "$2")"',
            "bash",
            str(_HANDOFF_IDENTITY),
            selector,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{lane}|{stream}|{claude_slot}|{gemini_slot}|{grok_slot}|{codex_slot}"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize("arguments", [["--epic", "atlas.epic"], ["--epic=atlas.epic"]])
def test_legacy_epic_suffix_normalizes_before_selector_resolution(arguments: list[str]) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; epic="$(handoff_epic_from_argv "${@:2}")"; printf "%s|%s" "$epic" "$(launcher_selector_lane "$epic")"',
            "bash",
            str(_HANDOFF_IDENTITY),
            *arguments,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "atlas|atlas"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_unknown_selector_fails_closed() -> None:
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; launcher_selector_resolve unknown', "bash", str(_HANDOFF_IDENTITY)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 1
    assert result.stdout == ""


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_new_registry_stream_resolves_without_shell_edit(tmp_path: Path) -> None:
    """A new stream key and its infra.<key> form need only a registry row."""
    fresh_key = "future-ops"
    fresh_epic = 888001
    fixture = tmp_path / "issue_streams.yaml"
    fixture.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "streams": {
                    fresh_key: {
                        "title": "Future operations fixture",
                        "epics": [fresh_epic, 888003],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    env = launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable)
    env["HANDOFF_ISSUE_STREAMS_YAML"] = str(fixture)

    for selector in (fresh_key, f"infra.{fresh_key}"):
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; launcher_selector_resolve "$2"',
                "bash",
                str(_HANDOFF_IDENTITY),
                selector,
            ],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{fresh_key}\tepic:{fresh_epic}\n"

    help_result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; launcher_selector_help',
            "bash",
            str(_HANDOFF_IDENTITY),
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert help_result.returncode == 0, help_result.stderr
    # The selector table still resolves it, but the launcher refuses a key with no
    # roster slot (#8303), so help must not advertise it.
    assert f"{fresh_key} | infra.{fresh_key}" not in help_result.stdout


@pytest.mark.usefixtures('configured_roots')
def test_launch_path_does_not_literal_mint_infra_epic() -> None:
    """Reintroducing a literal epic:4707 mint on the launch path must fail."""
    for path in _LAUNCH_PATH_MINTS:
        text = path.read_text(encoding="utf-8")
        assert "epic:4707" not in text, f"{path} reminted epic:4707"
        assert "4707" not in text, f"{path} still hard-codes 4707"


@pytest.mark.usefixtures('configured_roots')
def test_fresh_infra_stream_capsule_is_registered(tmp_path: Path, monkeypatch) -> None:
    """A successor infra epic is registered and its capsule carries no handoff-file mirror."""
    from lu_machinery.session_streams.db import SessionStreamDatabase
    from lu_machinery.session_streams.model import LeaseHolder
    from lu_machinery.session_streams.receipts import register_manifest_inventory
    from lu_machinery.session_streams.store import SessionStreamStore
    from lu_machinery.session_supervisor import LaunchRole, SessionSupervisor

    fresh_epic = 888001
    stream_id = f"epic:{fresh_epic}"
    repo = tmp_path / "repo"
    cfg = repo / "scripts" / "config"
    cfg.mkdir(parents=True)
    (cfg / "issue_streams.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "streams": {
                    "infra-harness": {
                        "title": "Infra fixture",
                        "epics": [fresh_epic],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    store = SessionStreamStore(SessionStreamDatabase(tmp_path / "streams.sqlite3"))
    from lu_machinery.session_streams import inventory
    monkeypatch.setattr(inventory, "DEFAULT_STREAMS_YAML", cfg / "issue_streams.yaml")
    registration = register_manifest_inventory(store, repo, streams_yaml=cfg / "issue_streams.yaml")
    assert stream_id in registration.registered_stream_ids
    assert registration.modes[stream_id] == "inventory"

    supervisor = SessionSupervisor(store, repo_root=repo)
    lease = supervisor.open_driver(
        role=LaunchRole.DRIVER,
        stream_id=stream_id,
        holder=LeaseHolder(
            agent="probe",
            harness="probe",
            instance_id="fresh-infra-capsule",
            process_id=os.getpid(),
        ),
        lineage_id="lineage-fresh-infra",
        ttl_seconds=60,
    )
    capsule = supervisor.build_capsule(role=LaunchRole.DRIVER, stream_id=stream_id, lease=lease).as_dict()
    assert capsule["identity"]["stream_id"] == stream_id
    assert "dual_write" not in capsule
    supervisor.close_driver(role=LaunchRole.DRIVER, lease=lease)

pytestmark = [pytest.mark.usefixtures('configured_roots'), pytest.mark.usefixtures('hermetic_monitor'), pytest.mark.usefixtures('isolated_monitor_state')]


# --------------------------------------------------------------------------- DETACH step 4b: CTO workspace

# The released workspace lu-start-cto template: the host start's safeguards (selector profile,
# start.lock, bounded auth check) for a launch from the CTO workspace through the package wrapper.
_WORKSPACE_TEMPLATE = machinery_path("lib/lu-start-cto.workspace.sh").read_text()


def _render_workspace_template(path: Path, **values: str) -> Path:
    """Render the released template the way a host does: each @NAME@ becomes one quoted literal."""
    source = _WORKSPACE_TEMPLATE
    for key, value in {
        "CODEX_LAUNCHER": str(machinery_path("start-codex-cto.sh")),
        "CODEX_ENABLED": "0",
        "CODEX_ACCOUNT": "sub",
        **values,
    }.items():
        source = source.replace("@" + key + "@", shlex.quote(value))
    assert re.search(r"@[A-Z_]+@", source) is None, "every placeholder is rendered"
    path.write_text(source)
    path.chmod(0o755)
    return path


def _write_cto_designation_record(
    cfg: Path,
    *,
    provider: str = "claude",
    account: str | None = None,
    model: str | None = None,
    revision: int = 1,
    state: str = "confirmed",
    source_provider: str | None = None,
    source_account: str | None = None,
    source_model: str | None = None,
    source_generation: int = 1,
    confirmed_generation: int | None = 1,
    stream_id: str = EPICS_STREAM,
) -> dict[str, object]:
    from datetime import UTC, datetime

    from lu_machinery.session_supervisor import (
        CTO_DESIGNATION_FILENAME,
        CTO_DESIGNATION_SCHEMA_VERSION,
        cto_designation_digest,
        cto_tuple_digest,
    )

    acct = account or ("a" if provider == "claude" else "sub")
    mdl = model or ("claude-opus-5-5" if provider == "claude" else "gpt-6.3-astra")
    sp = source_provider or provider
    sa = source_account or acct
    sm = source_model or mdl
    record: dict[str, object] = {
        "schema_version": CTO_DESIGNATION_SCHEMA_VERSION,
        "revision": revision,
        "stream_id": stream_id,
        "provider": provider,
        "account": acct,
        "model": mdl,
        "effort": "high",
        "approval_ref": f"op-fixture-{revision}",
        "state": state,
        "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "confirmed_generation": confirmed_generation if state == "confirmed" else None,
        "rollback_of_revision": None,
        "source": {
            "provider": sp,
            "account": sa,
            "model": sm,
            "effort": "high",
            "tuple_digest": cto_tuple_digest(sp, sa, sm, "high"),
            "stream_generation": source_generation,
            "stream_lease_digest": "a" * 64,
        },
        "tuple_digest": cto_tuple_digest(provider, acct, mdl, "high"),
    }
    record["designation_digest"] = cto_designation_digest(record)
    dest = cfg / CTO_DESIGNATION_FILENAME
    dest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    dest.chmod(0o600)
    return record


def _install_host_cto_designation(
    *,
    home: Path,
    workspace: Path,
    cfg: Path,
    launcher: Path,
    account_a: Path,
    account_b: Path | None = None,
    codex_launcher: Path | None = None,
    codex_enabled: str = "0",
    provider: str = "claude",
    account: str | None = None,
    role_text: str = "fixture CTO role\n",
    revision: int = 1,
    state: str = "confirmed",
) -> tuple[Path, dict[str, object]]:
    cfg.mkdir(mode=0o700, parents=True, exist_ok=True)
    account_a.mkdir(mode=0o700, parents=True, exist_ok=True)
    acct_b = account_b or (cfg.parent / "absent-account-b")
    role_file = cfg / "CTO-ROLE-PROMPT.txt"
    role_file.write_text(role_text, encoding="utf-8")
    role_file.chmod(0o600)
    selector = cfg / "selector.sh"
    if not selector.exists():
        selector.write_text("LU_FLEET_REPO_SELECTOR_FILE=/configured/host/selector.yaml\n", encoding="utf-8")
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True, exist_ok=True)
    wrapper = _render_workspace_template(
        bindir / "lu-start-cto",
        REPO=str(workspace),
        CFG=str(cfg),
        LAUNCHER=str(launcher),
        CODEX_LAUNCHER=str(codex_launcher or machinery_path("start-codex-cto.sh")),
        CODEX_ENABLED=codex_enabled,
        CODEX_ACCOUNT="sub",
        SELECTOR_PROFILE=str(selector),
        MODEL="claude-opus-5-5",
        EFFORT="high",
        KICK="kick",
        ACCOUNT_A=str(account_a),
        ACCOUNT_B=str(acct_b),
    )
    record = _write_cto_designation_record(cfg, provider=provider, account=account, revision=revision, state=state)
    return wrapper, record


def _workspace_roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A non-Git workspace, a non-Git state root and a real primary checkout, all outside each other."""
    workspace, state, primary = tmp_path / "cto-workspace", tmp_path / "state", tmp_path / "primary"
    workspace.mkdir()
    state.mkdir(mode=0o700)
    subprocess.run(["git", "init", "-q", "-b", "main", str(primary)], check=True, timeout=30,
                   env={"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"})
    return workspace, state, primary


def _workspace_binding(tmp_path: Path, state: Path, primary: Path, env: dict[str, str]) -> HostLayout:
    fixture_git(primary, "remote", "add", "origin", "https://github.com/agentic-machinery/machinery.git")
    layout = build_host_layout(tmp_path / "host-binding")
    layout.data["state_root"] = str(state)
    layout.data["repos"]["machinery"] = str(primary)
    layout.data["monitor_url"] = env["LU_MONITOR_LOOPBACK"]
    layout.write()
    for key in ("FLEET_COMMS_ROOT", "LU_TASKS_DIR", "LU_GITHUB_CACHE_DIR"):
        env.pop(key, None)
    env.update(layout.env, LU_PYTHON=str(layout.python))
    return layout


def test_cto_workspace_launch_supervisor_and_driver_state_from_a_non_git_directory(tmp_path: Path) -> None:
    """Defect class: workspace mode widening the session root, interpreter or trust anchor, or
    silently falling back to a product root. From a non-Git workspace with LU_STATE_ROOT outside
    every checkout and LU_PRODUCT_ROOT unset, the package wrapper's dry run, the supervisor claim
    and the driver-state hook all run; every ambiguous root refuses before a side effect."""
    from tests.lib.test_session_supervisor_shell import _build_fake_project

    workspace, state, primary = _workspace_roots(tmp_path)
    wrapper = machinery_path("start-claude-cto.sh")
    argv_file = tmp_path / "argv"
    base = launcher_environment(tmp_path=tmp_path)
    for name in ("LU_PRODUCT_ROOT", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", "LEARN_UKRAINIAN_STATE_ROOT", "LU_PYTHON"):
        base.pop(name, None)
    layout = _workspace_binding(tmp_path, state, primary, base)
    account = tmp_path / "account-a"
    role_text = "fixture CTO role"
    _install_host_cto_designation(
        home=Path(base["HOME"]), workspace=workspace, cfg=tmp_path / "cto-cfg",
        launcher=wrapper, account_a=account, role_text=role_text + "\n",
    )
    env = {**base, "LC_WORKSPACE_ROOT": str(workspace), "LU_PRIMARY_REPO_ROOT": str(primary),
           "LU_STATE_ROOT": str(state), "LAUNCHER_DRY_RUN": "1",
           "LAUNCHER_DRY_RUN_ARGV_FILE": str(argv_file), "LU_CLAUDE_CAP_OVERRIDE": "1",
           "CLAUDE_CONFIG_DIR": str(account)}

    default_args = ("--epic", "epics", "--model", "claude-opus-5-5", "--effort", "high",
                    "kick", "--", "--append-system-prompt", role_text)

    def launch(entry: Path = wrapper, cwd: Path = workspace, args: tuple[str, ...] = default_args,
               **changes: str | None):
        run_env = {**env, **{k: v for k, v in changes.items() if v is not None}}
        for name in (k for k, v in changes.items() if v is None):
            run_env.pop(name, None)
        return subprocess.run([str(entry), *args], cwd=cwd, env=run_env,
                              capture_output=True, text=True, check=False, timeout=60)

    result = launch()
    assert result.returncode == 0, result.stdout + result.stderr
    argv = argv_file.read_bytes().split(b"\0")[:-1]
    assert argv[0] == b"claude" and argv[argv.index(b"--agent") + 1] == b"cto"
    assert f"would verify agent extensions (workspace {workspace})" in result.stdout
    assert f"workspace {workspace}" in result.stdout
    assert "would bind cto after lease" in result.stdout
    assert not list(workspace.iterdir()) and not list(state.iterdir())

    nested = primary / "workspace"
    nested.mkdir()
    unsafe_name = tmp_path / "workspace\u200b"
    unsafe_name.mkdir()
    primary_alias = tmp_path / "primary-alias"
    primary_alias.symlink_to(primary, target_is_directory=True)
    package_alias = tmp_path / "package-alias"
    package_alias.symlink_to(wrapper.parent, target_is_directory=True)
    stray, second = tmp_path / "stray-state", tmp_path / "second-checkout"
    (stray / ".git").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(second)], check=True, timeout=30,
                   env={"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"})
    second_nested = second / "nested-state"
    second_nested.mkdir()
    primary_nested = primary / "nested-state"
    primary_nested.mkdir()
    second_nested_link = tmp_path / "second-nested-link"
    second_nested_link.symlink_to(second_nested, target_is_directory=True)
    for state_root in (workspace, tmp_path / "absent-state", stray, second, second_nested, primary_nested, second_nested_link):
        refused = launch(LU_STATE_ROOT=str(state_root))
        assert refused.returncode == 3 and "[legacy_conflict] LU_STATE_ROOT" in refused.stderr, (state_root, refused.stderr)
    refused = launch(args=("--epic", "infra"))
    assert refused.returncode == 2 and "fixes the lane 'epics'" in refused.stderr, refused.stderr
    for changes, cwd, message in (
        ({"LU_PYTHON": None}, workspace, "[missing_interpreter_binding]"),
        ({}, state, "LC_WORKSPACE_ROOT_CWD"),
        ({"LC_WORKSPACE_ROOT": str(nested)}, nested, "outside every Git checkout"),
        ({"LC_WORKSPACE_ROOT": str(unsafe_name)}, unsafe_name, "[invalid_invocation_git]"),
        ({"LEARN_UKRAINIAN_STATE_ROOT": str(workspace)}, workspace, "[legacy_conflict] LEARN_UKRAINIAN_STATE_ROOT"),
        ({"LU_PRODUCT_ROOT": str(workspace)}, workspace, "[legacy_conflict] LU_PRODUCT_ROOT"),
        ({"LU_PRIMARY_REPO_ROOT": str(primary_alias)}, workspace, "[legacy_conflict] LU_PRIMARY_REPO_ROOT"),
        ({"LC_WORKSPACE_ROOT": None}, workspace, "LC_WORKSPACE_ROOT_REQUIRED"),
    ):
        refused = launch(cwd=cwd, **changes)
        assert refused.returncode == 3 and message in refused.stderr, (changes, refused.stderr)
        assert "would exec" not in refused.stdout
    refused = launch(entry=machinery_path("start-kube-dojo-driver.sh"), args=())
    assert refused.returncode == 3 and "LC_WORKSPACE_ROOT_UNSUPPORTED" in refused.stderr, refused.stderr
    refused = launch(entry=package_alias / wrapper.name)
    assert refused.returncode == 3 and "absolute physical path" in refused.stderr, refused.stderr

    # Supervisor start: the capsule lands under the state root, the lease receipt in the workspace.
    project, _capture = _build_fake_project(tmp_path, state=state)
    claim = subprocess.run(
        ["bash", "-c", 'set -euo pipefail; source "$1/lu_machinery/lib/session_supervisor.sh"; '
         'claim_session_supervisor_env epic:10453 claude claude-code cto-task claude-1 "$2" start-claude-cto.sh epics; '
         'printf "%s\\n" "$SESSION_SUPERVISOR_CAPSULE_PATH"', "claim", str(project), str(workspace)],
        cwd=workspace, capture_output=True, text=True, check=False, timeout=30,
        env={**base, "LU_PRIMARY_REPO_ROOT": str(project), "LU_STATE_ROOT": str(state),
             "LU_PYTHON": str(project / ".venv/bin/python")},
    )
    assert claim.returncode == 0, claim.stdout + claim.stderr
    assert Path(claim.stdout.splitlines()[-1]).is_relative_to(state / ".agent/session-capsules")
    assert (workspace / ".claude/epics-epic/session-lease.env").is_file()
    assert not (workspace / ".agent").exists() and not (project / ".agent").exists()

    # Driver state: the pinned pointer in the workspace is injected for this project directory.
    hook_env = {**base, "CLAUDE_PROJECT_DIR": str(workspace), "LU_STATE_ROOT": str(state),
                "SESSION_EPIC": "epics",
                "SESSION_HANDOFF_AGENT": "claude-epics",
                "LU_DRIVER_STATE_FILE": str(workspace / ".claude/epics-epic/DRIVER-STATE.md")}
    for command, stdin in ((["init", "--epic", "epics"], ""), (["claude-hook"], json.dumps(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(workspace)}))):
        ran = subprocess.run([str(layout.python), "-I", "-m", "lu_machinery.driver_state", *command], cwd=workspace,
                             input=stdin, env=hook_env, capture_output=True, text=True, check=False, timeout=60)
        assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "PINNED DRIVER STATE" in json.loads(ran.stdout)["hookSpecificOutput"]["additionalContext"]


def _installed_cto_launch(tmp_path: Path):
    """An installed-layout package CTO wrapper, a fake Claude, a Claude account directory and an
    undeployed CTO workspace whose deployment source requires the released Claude hooks."""
    workspace, state, primary = _workspace_roots(tmp_path)
    installed = tmp_path / "installed"
    copy_launcher_sources(installed)
    scope = scope_sandbox(installed, tmp_path)
    wrapper = installed / "lu_machinery/start-claude-cto.sh"
    fake_claude = tmp_path / "scope-bin/claude"
    fake_claude.write_text("#!/bin/sh\nprintf 'CLAUDE_STARTED\\n'\n")
    fake_claude.chmod(0o755)
    account = tmp_path / "account"
    account.mkdir(mode=0o700)
    role_text = "fixture CTO role"
    env = launcher_environment(scope, tmp_path=tmp_path, LC_WORKSPACE_ROOT=str(workspace),
                               LU_PRIMARY_REPO_ROOT=str(primary), LU_STATE_ROOT=str(state),
                               LU_CLAUDE_CAP_OVERRIDE="1", CLAUDE_CONFIG_DIR=str(account))
    _install_host_cto_designation(
        home=Path(env["HOME"]), workspace=workspace, cfg=tmp_path / "cto-cfg",
        launcher=wrapper, account_a=account, role_text=role_text + "\n",
    )
    store = SessionStreamStore(SessionStreamDatabase(state / "test-monitor.sqlite"))
    monitor_cm = epics_monitor_stub(store)
    monitor_url = monitor_cm.__enter__()
    env["LU_MONITOR_LOOPBACK"] = monitor_url
    env["DELEGATE_MONITOR_API"] = monitor_url
    layout = _workspace_binding(tmp_path, state, primary, env)
    # Point the isolated runtime's lu_machinery at our copied installed package so package entrypoint checks match.
    site = layout.python.parent.parent / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    (site / "lu_machinery").unlink()
    (site / "lu_machinery").symlink_to(installed / "lu_machinery", target_is_directory=True)
    with (installed / "lu_machinery/lib/session_supervisor.sh").open("a") as out:
        out.write("\nsession_supervisor_start_inbox_watch() { return 0; }\n")
    inventory = json.loads(machinery_path("agent_deploy/release.v1.json").read_text())
    hooks: dict = {}
    for requirement in inventory["required_hooks"]["claude"][".claude/settings.json"]:
        hooks.setdefault(requirement["path"][-1], []).append({**requirement["group"], "hooks": requirement["hooks"]})
    source = workspace / "agents_extensions"
    (source / "claude").mkdir(parents=True)
    (source / "claude/settings.json").write_text(json.dumps({"hooks": hooks}))
    (source / "deployment.v1.json").write_text(json.dumps({
        "providers": ["claude"], "sources": {"claude": {"path": "agents_extensions/claude", "required": True}},
        "preserve": [],
    }))

    def launch(*args):
        extra = list(args)
        if extra and extra[0] == "--":
            cmd = [str(wrapper), "--model", "claude-opus-5-5", "--effort", "high", "kick",
                   "--", "--append-system-prompt", role_text, *extra[1:]]
        else:
            cmd = [str(wrapper), "--model", "claude-opus-5-5", "--effort", "high", "kick",
                   *extra, "--", "--append-system-prompt", role_text]
        return subprocess.run(cmd, cwd=workspace, env=env,
                              capture_output=True, text=True, check=False, timeout=60)

    def deploy() -> None:
        subprocess.run([str(layout.python), "-I", "-m", "lu_machinery.agent_deploy", "--workspace",
                        "--project-root", str(workspace)], cwd=workspace, env=env, check=True,
                       capture_output=True, timeout=60)

    return launch, deploy, workspace, account, monitor_cm


def test_cto_launch_refuses_drift(tmp_path: Path) -> None:
    """The installed-layout CLI must reach Claude on a clean explicit deploy and refuse persistent drift."""
    launch, deploy, workspace, account, monitor_cm = _installed_cto_launch(tmp_path)
    try:
        (account / ".claude.json").write_text(json.dumps(
            {"hasCompletedOnboarding": True, "projects": {str(workspace): {"hasTrustDialogAccepted": True}}}))
        result = launch()
        assert result.returncode == 1 and "missing workspace digest record" in result.stderr, result.stderr
        assert not (workspace / ".claude").exists()
        deploy()
        result = launch()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "CLAUDE_STARTED" in result.stdout
        for flag in ("--settings", "--setting-sources", "--plugin-dir", "--plugin-url", "--mcp-config", "--add-dir"):
            result = launch("--", flag + "=alternate")
            assert result.returncode == 2, result.stdout + result.stderr
            assert "CLAUDE_STARTED" not in result.stdout

        deployed = workspace / ".claude/settings.json"
        deployed.chmod(0o644)
        result = launch()
        assert result.returncode == 1 and "output drift: .claude/settings.json" in result.stderr, result.stderr
        assert "CLAUDE_STARTED" not in result.stdout
        assert deployed.stat().st_mode & 0o777 == 0o644
    finally:
        monitor_cm.__exit__(None, None, None)


def test_cto_launch_never_starts_claude_into_its_folder_trust_prompt(tmp_path: Path) -> None:
    """Defect class: a seat start that blocks on an interactive prompt. Claude Code asks whether
    to trust a folder its config directory has no projects[<folder>].hasTrustDialogAccepted for,
    and an unattended CTO start never answers. The launcher starts Claude only once the workspace
    is trusted in the selected config: it keeps an existing record, writes the record the dialog
    would (every other field kept, never printed), or refuses with a typed reason first."""
    launch, deploy, workspace, account, monitor_cm = _installed_cto_launch(tmp_path)
    try:
        deploy()
        config = account / ".claude.json"
        other = {"hasCompletedOnboarding": True, "oauthAccount": {"emailAddress": "synthetic@example.invalid"},
                 "projects": {"/elsewhere": {"allowedTools": ["Read"], "hasTrustDialogAccepted": False}}}
        config.write_text(json.dumps(other))
        config.chmod(0o640)

        # Untrusted: the start records the trust Claude Code's dialog would, then starts Claude.
        result = launch()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "claude workspace trust: pre-trusted" in result.stdout and "CLAUDE_STARTED" in result.stdout
        written = json.loads(config.read_text())
        assert written["projects"].pop(str(workspace)) == {
            "allowedTools": [], "mcpContextUris": [], "mcpServers": {}, "enabledMcpjsonServers": [],
            "disabledMcpjsonServers": [], "hasTrustDialogAccepted": True,
            "hasClaudeMdExternalIncludesApproved": False, "hasClaudeMdExternalIncludesWarningShown": False,
        }
        assert written == other and config.stat().st_mode & 0o777 == 0o640
        assert sorted(path.name for path in account.iterdir()) == [".claude.json"]
        assert "synthetic@example.invalid" not in result.stdout + result.stderr

        # Trusted: the record is kept as it is and Claude starts.
        before = config.stat()
        result = launch()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "claude workspace trust: trusted" in result.stdout and "CLAUDE_STARTED" in result.stdout
        assert (config.stat().st_ino, config.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

        # Untrusted in a config directory it cannot write: refused with a typed reason, Claude never starts.
        config.write_text(json.dumps(other))
        account.chmod(0o500)
        try:
            result = launch()
        finally:
            account.chmod(0o700)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "CLAUDE_TRUST_REFUSED [config-unwritable]" in result.stderr
        assert "CLAUDE_STARTED" not in result.stdout
        assert json.loads(config.read_text()) == other
    finally:
        monitor_cm.__exit__(None, None, None)


def test_cto_successor_signature_binds_the_launch_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a supervisory successor replay crossing launch modes or entrypoints. The
    workspace template is admitted only for a workspace launch whose LC_WORKSPACE_ROOT, REPO and
    working directory agree and whose entrypoint is the package wrapper; the checkout template
    never inside a workspace launch, nor the workspace template outside one."""
    from lu_machinery.session_supervisor import SupervisorError, cto_wrapper_signature

    workspace, _state, _primary = _workspace_roots(tmp_path)
    config = tmp_path / "policy"
    config.mkdir(mode=0o700)
    (config / "CTO-ROLE-PROMPT.txt").write_text("role;\n")
    (config / "CTO-ROLE-PROMPT.txt").chmod(0o600)
    account_a = tmp_path / "account"
    account_a.mkdir(mode=0o700)
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(account_a))
    monkeypatch.delenv("CTO_DESIGNATION_REVISION", raising=False)
    monkeypatch.delenv("CTO_DESIGNATION_DIGEST", raising=False)
    monkeypatch.delenv("CTO_DESIGNATION_ROLE_SHA256", raising=False)
    package_wrapper = machinery_path("start-claude-cto.sh")
    args = ["--epic", "epics", "--model", "claude-opus-5-5", "--effort", "high", "kick", "--",
            "--dangerously-skip-permissions", "--append-system-prompt", "role;"]

    written = iter(range(1, 100))

    def template(
        launcher: Path | str, repo: Path = workspace, selector: str = str(tmp_path / "selector profile.sh"),
        *, codex_enabled: str = "0",
    ) -> Path:
        """A wrapper file of its own per call, so each row is checked with its own contents."""
        return _render_workspace_template(
            tmp_path / f"lu-start-cto-{next(written)}", REPO=str(repo), CFG=str(config), LAUNCHER=str(launcher),
            SELECTOR_PROFILE=selector, MODEL="claude-opus-5-5", EFFORT="high",
            KICK="kick", ACCOUNT_A=str(account_a), ACCOUNT_B=str(tmp_path / "account-b"),
            CODEX_ENABLED=codex_enabled)

    monkeypatch.chdir(workspace)
    monkeypatch.setenv("LC_WORKSPACE_ROOT", str(workspace))
    # Missing designation fails closed.
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(template(package_wrapper), workspace, package_wrapper, args)
    # Confirmed Claude designation passes; pending_transfer fails closed (no destructive replay across switch).
    _write_cto_designation_record(config, provider="claude", account="a", revision=1, state="confirmed")
    claude_sig = cto_wrapper_signature(template(package_wrapper), workspace, package_wrapper, args)
    assert len(claude_sig) == 64
    _write_cto_designation_record(
        config, provider="codex", account="sub", revision=2, state="pending_transfer",
        source_provider="claude", source_account="a", source_model="claude-opus-5-5", confirmed_generation=None,
    )
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(template(package_wrapper), workspace, package_wrapper, args)
    # Confirmed Codex designation passes Codex replay and refuses Claude replay.
    _write_cto_designation_record(config, provider="codex", account="sub", revision=2, state="confirmed")
    codex_wrapper = machinery_path("start-codex-cto.sh")
    codex_args = ["--account", "sub", "--role-file", str(config / "CTO-ROLE-PROMPT.txt")]
    enabled_wrapper = template(package_wrapper, codex_enabled="1")
    assert len(cto_wrapper_signature(enabled_wrapper, workspace, codex_wrapper, codex_args)) == 64
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(template(package_wrapper), workspace, package_wrapper, args)
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(template(package_wrapper), workspace, codex_wrapper, codex_args)
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(enabled_wrapper, workspace, codex_wrapper, [*codex_args, "--resume"])
    # Restore confirmed Claude designation for the remaining path/mode boundary assertions.
    _write_cto_designation_record(config, provider="claude", account="a", revision=3, state="confirmed")
    stray = workspace / "start-claude-cto.sh"
    stray.write_text("#!/usr/bin/env bash\n")
    other = tmp_path / "other"
    other.mkdir()
    alias = tmp_path / "workspace-alias"
    alias.symlink_to(workspace)
    renamed = tmp_path / "cto-launcher"
    renamed.symlink_to(package_wrapper)
    stale = tmp_path / "stale-package-link"
    stale.symlink_to(tmp_path / "removed-package")
    live = tmp_path / "live-package-link"
    live.symlink_to(package_wrapper.parent, target_is_directory=True)
    for wrapper, root, entry in (
        (template(stray), workspace, stray),  # a wrapper copy outside the package
        (template(package_wrapper), workspace, stray),  # an entrypoint other than the named launcher
        (template(package_wrapper, other), other, package_wrapper),  # REPO is not LC_WORKSPACE_ROOT
        (template(package_wrapper, alias), workspace, package_wrapper),  # REPO spelled through a symlink
        (template(renamed), workspace, package_wrapper),  # LAUNCHER resolves there under another name
        (template(f"{package_wrapper}/"), workspace, package_wrapper),  # exec of this spelling fails
        (template(f"{package_wrapper.parent}//{package_wrapper.name}"), workspace, package_wrapper),
        (template(f"{package_wrapper.parent}/./{package_wrapper.name}"), workspace, package_wrapper),
        (template(f"{stale}/{package_wrapper.name}"), workspace, package_wrapper),  # a path exec cannot reach
        (template(f"{live}/{package_wrapper.name}"), workspace, package_wrapper),  # not the canonical path
        (template(package_wrapper), workspace, live / package_wrapper.name),
        (template(package_wrapper, selector="selector-profile.sh"), workspace, package_wrapper),  # wrapper refuses it
        (template(package_wrapper, selector=f"{tmp_path}:~/profile.sh"), workspace, package_wrapper),  # Bash expands ~
    ):
        with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
            cto_wrapper_signature(wrapper, root, entry, args)
    monkeypatch.setenv("LC_WORKSPACE_ROOT", str(alias))
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(template(package_wrapper, alias), workspace, package_wrapper, args)
    monkeypatch.setenv("LC_WORKSPACE_ROOT", str(workspace))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(template(package_wrapper), workspace, package_wrapper, args)
    monkeypatch.chdir(workspace)
    (workspace / ".git").mkdir()  # the admitted workspace has since become a checkout
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(template(package_wrapper), workspace, package_wrapper, args)
    (workspace / ".git").rmdir()
    monkeypatch.chdir(workspace)
    monkeypatch.delenv("LC_WORKSPACE_ROOT")
    with pytest.raises(SupervisorError, match="cto-wrapper-unsupported"):
        cto_wrapper_signature(template(package_wrapper), workspace, package_wrapper, args)


def _workspace_start_host(
    tmp_path: Path, launcher_body: str, *, codex_enabled: str = "0", designation_provider: str | None = "claude",
) -> tuple[Path, dict[str, str], Path]:
    """A rendered workspace start with fake process, auth and launcher programs and a selector profile.

    The launcher stand-in records its working directory, argv and environment; the real flock,
    designation resolver, rollover detector and timeout run.
    """
    workspace, state, primary = _workspace_roots(tmp_path)
    config, bindir = tmp_path / "cto config", tmp_path / "bin"
    config.mkdir(mode=0o700)
    bindir.mkdir()
    (config / "CTO-ROLE-PROMPT.txt").write_text("operator role text\n")
    (config / "CTO-ROLE-PROMPT.txt").chmod(0o600)
    account = tmp_path / "account a"
    account.mkdir(mode=0o700)
    (account / ".credentials.json").write_text("fixture-only")
    profile = tmp_path / "lu-fleet-repo-selector.sh"
    profile.write_text("LU_FLEET_REPO_SELECTOR_FILE=/configured/host/selector.yaml\n")
    calls = tmp_path / "calls"
    for name, body in {
        "pgrep": "exit 1",
        "claude": f'printf "claude %s\\n" "$*" >> {shlex.quote(str(calls))}\nprintf \'%s\\n\' \'{{"loggedIn": true}}\'',
        "cto-launcher": launcher_body,
        "codex-cto-launcher": launcher_body,
    }.items():
        (bindir / name).write_text("#!/bin/bash\n" + body + "\n")
        (bindir / name).chmod(0o755)
    env = launcher_environment(tmp_path=tmp_path)
    layout = _workspace_binding(tmp_path, state, primary, env)
    profile.write_text(f"LU_FLEET_REPO_SELECTOR_FILE={layout.data['selector_file']}\n")
    home = Path(env["HOME"])
    (home / ".codex").mkdir(mode=0o700, exist_ok=True)
    host_bin = home / ".local/bin"
    host_bin.mkdir(parents=True, exist_ok=True)
    wrapper = _render_workspace_template(
        host_bin / "lu-start-cto", REPO=str(workspace), CFG=str(config), LAUNCHER=str(bindir / "cto-launcher"),
        SELECTOR_PROFILE=str(profile), MODEL="claude-opus-5-5", EFFORT="high", KICK="kick;",
        ACCOUNT_A=str(account), ACCOUNT_B=str(tmp_path / "absent-account-b"),
        CODEX_LAUNCHER=str(bindir / "codex-cto-launcher"), CODEX_ENABLED=codex_enabled)
    if designation_provider is not None:
        _write_cto_designation_record(config, provider=designation_provider, revision=1, state="confirmed")
    env["LU_STATE_ROOT"] = str(state)
    env["LU_PRIMARY_REPO_ROOT"] = str(primary)
    env["LU_PYTHON"] = str(layout.python)
    env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
    return wrapper, env, config


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_workspace_cto_recovery_pins_the_admitted_provider(tmp_path, enabled):
    """Defect class: recovery loses the approved designation, opt-in, or caller's file-creation mask, or mutates legacy files."""
    record = tmp_path / "provider-argv"
    mask = tmp_path / "launcher-mask"
    wrapper, env, config = _workspace_start_host(
        tmp_path, f'printf "%s\\n" "$@" > {shlex.quote(str(record))}\numask > {shlex.quote(str(mask))}',
        codex_enabled=enabled, designation_provider=None,
    )
    tmux = tmp_path / "bin/tmux"
    tmux.write_text("#!/bin/sh\nexit 1\n")
    tmux.chmod(0o755)

    def start(*args):
        return subprocess.run(
            [str(wrapper), "--here", *args], env=env, capture_output=True, text=True, timeout=30, umask=0o027,
        )

    assert "CTO_DESIGNATION_MISSING" in start("--recover").stderr
    _write_cto_designation_record(config, provider="codex", account="sub", revision=1, state="confirmed")
    result = start("--provider", "codex")
    if enabled == "0":
        assert result.returncode == 4 and "CTO_CODEX_OPT_IN_REQUIRED" in result.stderr
        assert not record.exists() and not (config / "cto-provider").exists()
        return
    assert result.returncode == 0, result.stderr
    expected = ["--account", "sub", "--role-file", str(config / "CTO-ROLE-PROMPT.txt")]
    assert record.read_text().splitlines() == expected
    assert not (config / "cto-provider").exists() and not (config / "claude-account").exists()
    assert mask.read_text().strip() == "0027"
    assert start("--recover").returncode == 0
    assert record.read_text().splitlines() == expected
    # Arguments assert the designation: requesting claude while codex is designated refuses.
    assert start("--provider", "claude").returncode == 4
    # Switching approved designation to claude lets default start() launch Claude without writing legacy files.
    _write_cto_designation_record(config, provider="claude", account="a", revision=2, state="confirmed")
    assert start().returncode == 0
    assert not (config / "cto-provider").exists() and not (config / "claude-account").exists()
    assert mask.read_text().strip() == "0027"


def _recorded(path: Path) -> tuple[list[str], dict[str, str]]:
    argv = path.with_suffix(".argv").read_bytes().split(b"\0")[:-1]
    pairs = (item.partition(b"=") for item in path.with_suffix(".env").read_bytes().split(b"\0")[:-1])
    return [arg.decode() for arg in argv], {key.decode(): value.decode() for key, _, value in pairs}


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_cto_workspace_start_gives_the_pane_the_callers_selector_and_roots(tmp_path: Path, provider: str) -> None:
    """Defect class: a pane started from a reused tmux server running with that server's stale
    selector, state root, product root or interpreter instead of the configured ones. The new
    session takes the deployed profile's selector and the caller's roots, an unset caller root is
    cleared rather than inherited, the role text stays out of the tmux client argv, and the pane
    runs the start again so its checks and launcher run under the start.lock it holds. Codex
    must also clear the prior Claude account selector on both detached and in-place starts."""
    record, lock = tmp_path / "launch", tmp_path / "cto config/start.lock"
    wrapper, env, _config = _workspace_start_host(
        tmp_path, f'{{ printf "%s\\0" "$PWD" "$@"; }} > {shlex.quote(str(record))}.argv\n'
                  f'{{ flock -n {shlex.quote(str(lock))} true && echo free || echo held; cat "/proc/$PPID/comm"; }}'
                  f' > {shlex.quote(str(record))}.lock\n'
                  f'env -0 > {shlex.quote(str(record))}.env',
        codex_enabled="1" if provider == "codex" else "0",
        designation_provider=provider,
    )
    interpreter = env.pop("LU_PYTHON")
    configured_state = env["LU_STATE_ROOT"]
    configured_selector = (tmp_path / "lu-fleet-repo-selector.sh").read_text().strip().split("=", 1)[1]
    tmux_argv = tmp_path / "tmux-argv"
    stale = ["LU_FLEET_REPO_SELECTOR_FILE=/stale/tmux/selector.yaml", "LU_STATE_ROOT=/stale/state",
             "LU_PRODUCT_ROOT=/stale/product", "LEARN_UKRAINIAN_PYTHON=/stale/python",
             "LC_WORKSPACE_ROOT=/stale/workspace", "CLAUDE_CONFIG_DIR=/stale/tmux/claude",
             f"LU_HOST_CONTEXT={env['LU_HOST_CONTEXT']}",
             f"PATH={env['PATH']}", f"HOME={env['HOME']}"]
    # A reused server: the pane starts from the server's environment, overlaid by each -e, and
    # runs after new-session returns. Its inherited output pipes make the run below wait for it.
    (tmp_path / "bin/tmux").write_text(
        "#!/bin/bash\n"
        f'printf "%s\\0" "$@" >> {shlex.quote(str(tmux_argv))}\n'
        '[ "$1" = new-session ] || exit 1\n'
        f'printf "%s\\0" "$@" > {shlex.quote(str(tmux_argv))}.session\nshift\n'
        f"server=({' '.join(shlex.quote(item) for item in stale)})\n"
        'while [ $# -gt 0 ]; do case "$1" in -d) shift ;; -s) shift 2 ;; -e) server+=("$2"); shift 2 ;; *) break ;; esac; done\n'
        r'pane=(); for a in "$@"; do [[ $a == *"\;" ]] && a="${a%\\;};"; pane+=("$a"); done' "\n"
        '(cd / && exec env -i "${server[@]}" "${pane[@]}" </dev/null) &\n')
    (tmp_path / "bin/tmux").chmod(0o755)
    caller = {**env, "LU_FLEET_REPO_SELECTOR_FILE": "/stale/caller/selector.yaml", "LU_STATE_ROOT": configured_state,
              "LEARN_UKRAINIAN_PYTHON": interpreter, "CLAUDE_CONFIG_DIR": "/stale/caller/claude"}
    caller.pop("LU_PRODUCT_ROOT", None)
    provider_args = ["--provider", "codex"] if provider == "codex" else []

    result = subprocess.run([str(wrapper), *provider_args], cwd=tmp_path, env=caller, capture_output=True, text=True,
                            check=False, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    argv, pane = _recorded(record)
    assert argv[0] == str(tmp_path / "cto-workspace")
    assert pane["LU_FLEET_REPO_SELECTOR_FILE"] == configured_selector
    assert pane["LU_STATE_ROOT"] == configured_state and pane["LEARN_UKRAINIAN_PYTHON"] == interpreter
    assert pane["LC_WORKSPACE_ROOT"] == str(tmp_path / "cto-workspace")
    assert "LU_PRODUCT_ROOT" not in pane and "LU_PYTHON" not in pane
    assert pane["CTO_DESIGNATION_REVISION"] == "1"
    assert pane["CTO_START_EXPECTED_REVISION"] == "1"
    assert len(pane["CTO_START_EXPECTED_DIGEST"]) == 64
    assert len(pane["CTO_START_EXPECTED_ROLE_SHA256"]) == 64
    assert b"operator role text" not in tmux_argv.read_bytes()
    # The pane runs this start again (--pane): its checks and launcher all run
    # under the start.lock its own flock holds, not on the detached client's earlier checks.
    session = tmux_argv.with_suffix(".session").read_bytes().split(b"\0")[:-1]
    assert record.with_suffix(".lock").read_text().split() == ["held", "flock"]
    assert not (tmp_path / "cto config/claude-account").exists()
    assert not (tmp_path / "cto config/cto-provider").exists()
    if provider == "claude":
        assert argv[1:] == ["--epic", "epics", "--model", "claude-opus-5-5", "--effort", "high", "kick;", "--",
                            "--dangerously-skip-permissions", "--append-system-prompt", "operator role text"]
        assert pane["CLAUDE_CONFIG_DIR"] == str(tmp_path / "account a")
        assert [arg.decode() for arg in session[-5:]] == [str(wrapper), "--provider", "claude", "a", "--pane"]
        assert (tmp_path / "calls").read_text().count("claude auth status") == 2
    else:
        assert argv[1:] == ["--account", "sub", "--role-file", str(tmp_path / "cto config/CTO-ROLE-PROMPT.txt")]
        assert "CLAUDE_CONFIG_DIR" not in pane
        assert b"CLAUDE_CONFIG_DIR=" in session
        assert [arg.decode() for arg in session[-4:]] == [str(wrapper), "--provider", "codex", "--pane"]
        assert not (tmp_path / "calls").exists()

    # In place, the profile's selector also replaces a stale one the caller carries.
    (tmp_path / "bin/tmux").write_text("#!/bin/bash\nexit 1\n")
    result = subprocess.run([str(wrapper), "--here", *provider_args], cwd=tmp_path, env=caller, capture_output=True, text=True,
                            check=False, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    _argv, here = _recorded(record)
    assert here["LU_FLEET_REPO_SELECTOR_FILE"] == configured_selector
    assert here["LC_WORKSPACE_ROOT"] == str(tmp_path / "cto-workspace")
    if provider == "codex":
        assert "CLAUDE_CONFIG_DIR" not in here


def test_cto_workspace_start_holds_start_lock_and_admits_its_supervised_successor(tmp_path: Path) -> None:
    """Defect class: a workspace start without start.lock, so a concurrent start passes the
    process check and authenticates beside a running one; or a lock and process check that
    refuse the start's own supervised successor after its predecessor stopped. A held lock refuses
    (exit 3) before any auth call or launch. In the real chain (flock, then the scope waiter
    whose argv carries the role text, then the scoped launcher that execs the successor) the
    successor starts under the still-held lock, while its descendants' in-place starts refuse."""
    record, mark, lock = tmp_path / "launch", tmp_path / "first-run-done", tmp_path / "cto config/start.lock"
    q = shlex.quote
    wrapper, env, config = _workspace_start_host(tmp_path, "exit 99")
    # Rewrite the fake launcher now that we know the host wrapper's exact path under $HOME/.local/bin.
    launcher = (
        f"if [ ! -e {q(str(mark))} ]; then : > {q(str(mark))}\n"
        f"  bash -c 'export LU_DRIVER_SCOPE_PID=$$ SESSION_SUPERVISOR_WAKE_DELIVERY=wake-1; exec \"$0\" --here' {q(str(wrapper))} &\n"
        '  wait "$!"; exit\nfi\n'
        f'{{ printf "%s\\0" "$PWD" "$@"; }} > {q(str(record))}.argv\n'
        f"{{ flock -n {q(str(lock))} true && echo free || echo held\n"
        f"  {q(str(wrapper))} --here >/dev/null 2>&1; echo \"descendant=$?\"\n"
        f"}} > {q(str(record))}.lock\nenv -0 > {q(str(record))}.env"
    )
    (tmp_path / "bin/cto-launcher").write_text("#!/bin/bash\n" + launcher + "\n")
    (tmp_path / "bin/cto-launcher").chmod(0o755)
    assert lock.parent == config
    role = "You are the operator-appointed CTO AND cross-epic lead.\n"
    (config / "CTO-ROLE-PROMPT.txt").write_text(role)
    (config / "CTO-ROLE-PROMPT.txt").chmod(0o600)
    # Real pgrep, limited to this test's processes, so a host CTO never answers for the fixture.
    tree = f"LU_TEST_CTO_TREE={tmp_path.name}"
    real_pgrep = shutil.which("pgrep", path=os.pathsep.join(
        part for part in env["PATH"].split(os.pathsep) if part != str(tmp_path / "bin")))
    assert real_pgrep
    (tmp_path / "bin/pgrep").write_text(
        "#!/bin/bash\nfound=1\n"
        f'for pid in $({q(real_pgrep)} "$@"); do\n'
        f'  if tr "\\0" "\\n" < "/proc/$pid/environ" 2>/dev/null | grep -qx {q(tree)}; then echo "$pid"; found=0; fi\n'
        'done\nexit "$found"\n')
    (tmp_path / "bin/tmux").write_text("#!/bin/bash\nexit 1\n")
    (tmp_path / "bin/tmux").chmod(0o755)
    env["LU_TEST_CTO_TREE"] = tmp_path.name
    calls = tmp_path / "calls"

    import fcntl

    with open(lock, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        for args in ([], ["--here"]):
            refused = subprocess.run([str(wrapper), *args], cwd=tmp_path, env=env, capture_output=True, text=True,
                                     check=False, timeout=60)
            assert refused.returncode == 3, refused.stdout + refused.stderr
    assert not calls.exists() and not mark.exists() and not record.with_suffix(".argv").exists()

    result = subprocess.run([str(wrapper), "--here"], cwd=tmp_path, env=env, capture_output=True, text=True,
                            check=False, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert mark.exists() and calls.read_text().count("claude auth status") == 2
    assert record.with_suffix(".lock").read_text().split() == ["held", "descendant=3"]
    argv, _env = _recorded(record)
    assert argv[-2:] == ["--append-system-prompt", role.rstrip("\n")]


def test_cto_pointer_names_cto_lane_and_operator_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: the CTO pointer sends escalations to the CTO itself and renders the wrong lane."""
    from lu_machinery import driver_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SESSION_SEAT", raising=False)
    monkeypatch.delenv("SESSION_EPIC", raising=False)
    monkeypatch.delenv(driver_state.STATE_ENV, raising=False)
    monkeypatch.delenv(driver_state.MIN_WORKERS_ENV, raising=False)

    # 1. Template generation: CTO keeps .claude/epics-epic/DRIVER-STATE.md and the epics lease,
    #    renders one managed block with --lane cto, operator escalation, and no fixed worker-target wording.
    assert driver_state.main(["init", "--epic", "epics"]) == 0
    cto_path = tmp_path / ".claude" / "epics-epic" / "DRIVER-STATE.md"
    assert cto_path.is_file()
    cto_template = cto_path.read_text(encoding="utf-8")
    assert cto_template.startswith(driver_state.MANAGED_BEGIN + "\n")
    assert cto_template.endswith(driver_state.MANAGED_END + "\n")
    assert "- Stream: epics" in cto_template
    assert "- Seat: cto (the launcher owns the epics lease)" in cto_template
    assert "lu-driver-state render --lane cto" in cto_template
    assert "lu-driver-state check --lane cto" in cto_template
    assert "--lane epics" not in cto_template
    assert "Ask the operator only about deleting data" in cto_template
    assert "Ask the CTO" not in cto_template
    assert "Post it through Fleet Comms" not in cto_template
    assert "End each turn with free worker slots filled with ready work and a wake-up armed" in cto_template
    assert "privately configured worker target" not in cto_template
    assert "LU_DRIVER_MIN_WORKERS" not in cto_template

    # Lane driver template keeps its own lane and CTO escalation even if SESSION_SEAT=cto leaks.
    monkeypatch.setenv("SESSION_SEAT", "cto")
    assert driver_state.main(["init", "--epic", "infra"]) == 0
    infra_path = tmp_path / ".claude" / "infra-epic" / "DRIVER-STATE.md"
    assert infra_path.is_file()
    infra_template = infra_path.read_text(encoding="utf-8")
    assert infra_template.startswith(driver_state.MANAGED_BEGIN + "\n")
    assert infra_template.endswith(driver_state.MANAGED_END + "\n")
    assert "- Stream: infra" in infra_template
    assert "- Seat: driver (one per stream; the launcher owns the lease)" in infra_template
    assert "lu-driver-state render --lane infra" in infra_template
    assert "lu-driver-state check --lane infra" in infra_template
    assert "Ask the CTO only about deleting data" in infra_template
    assert "Post it through Fleet Comms" in infra_template
    assert "Ask the operator" not in infra_template
    assert "End each turn with free worker slots filled with ready work and a wake-up armed" in infra_template
    assert "privately configured worker target" not in infra_template

    # 2. Managed-block replacement: content inside the fixed marker lines is replaced wholesale from
    #    the resolved seat identity; text outside the markers is preserved verbatim (including CRLF
    #    and outer blank lines) and never parsed or rewritten; managed instructions stay top-level
    #    even when an unclosed backtick or tilde fence precedes the markers.
    from markdown_it import MarkdownIt

    monkeypatch.delenv("SESSION_SEAT", raising=False)
    top_note = "\r\n  Top custom note (untouched)\r\n\r\n"
    bottom_note = (
        "\r\n## Pinned notes\r\n"
        "- Keep provider fact (inline `" + driver_state.MANAGED_BEGIN + "` mention stays prose)\r\n"
        "## Standing decision **policy**\r\n"
        "- User note outside markers stays untouched\r\n"
        "```text\r\n"
        "unclosed fence outside markers\r\n\r\n"
    )
    # Cross-seat copied managed block (CTO template injected on infra, and infra template injected on CTO).
    infra_from_cto = driver_state.render_injection(top_note + cto_template + bottom_note, infra_path)
    infra_from_cto_body = infra_from_cto.split("\n\n", 1)[1]
    assert infra_from_cto.count(driver_state.MANAGED_BEGIN) == 2  # 1 marker line + 1 inline prose mention
    assert infra_from_cto.count(driver_state.MANAGED_END) == 1
    assert "- Stream: infra" in infra_from_cto
    assert "- Seat: driver (one per stream; the launcher owns the lease)" in infra_from_cto
    assert "lu-driver-state render --lane infra" in infra_from_cto
    assert "lu-driver-state check --lane infra" in infra_from_cto
    assert "--lane cto" not in infra_from_cto
    assert "Ask the CTO only about deleting data" in infra_from_cto
    assert "Ask the operator" not in infra_from_cto
    assert infra_from_cto_body.startswith(driver_state.MANAGED_BEGIN + "\n")
    assert infra_from_cto_body.endswith(driver_state.MANAGED_END + "\n\n" + top_note + bottom_note)
    assert driver_state.render_injection(infra_from_cto_body, infra_path) == infra_from_cto

    # Both injection hooks preserve internal and outer CRLFs verbatim when reading from disk.
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-infra")
    monkeypatch.setenv(driver_state.STATE_ENV, str(infra_path))
    with infra_path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(top_note + cto_template + bottom_note)
    claude_crlf = driver_state.cmd_claude_hook(
        json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "crlf", "cwd": str(tmp_path)})
    )
    assert claude_crlf["hookSpecificOutput"]["additionalContext"] == infra_from_cto
    agy_crlf = driver_state.cmd_agy_hook(json.dumps({"conversationId": "crlf", "workspacePaths": [str(tmp_path)]}))
    assert agy_crlf["injectSteps"][0]["ephemeralMessage"] == infra_from_cto
    infra_path.write_text(infra_template, encoding="utf-8")

    # Unclosed backtick or tilde fence before the markers cannot swallow the managed block.
    for fence_prefix in ("```python\nunclosed backtick fence\n", "~~~text\nunclosed tilde fence\n"):
        fenced_out = driver_state.render_injection(fence_prefix + infra_template + bottom_note, cto_path)
        fenced_body = fenced_out.split("\n\n", 1)[1]
        assert fenced_body.startswith(driver_state.MANAGED_BEGIN + "\n")
        assert fenced_body.endswith(driver_state.MANAGED_END + "\n\n" + fence_prefix + bottom_note)
        tokens = MarkdownIt().parse(fenced_body)
        headings = [
            tokens[idx + 1].content
            for idx, tok in enumerate(tokens)
            if tok.type == "heading_open" and tok.level == 0 and tok.tag == "h2"
        ]
        assert driver_state.POLICY_TITLE in headings
        assert not any(
            tok.type == "fence" and "Ask the operator only about deleting data" in tok.content for tok in tokens
        )

    cto_from_infra = driver_state.render_injection(infra_template + bottom_note, cto_path)
    cto_from_infra_body = cto_from_infra.split("\n\n", 1)[1]
    assert "- Stream: epics" in cto_from_infra
    assert "- Seat: cto (the launcher owns the epics lease)" in cto_from_infra
    assert "lu-driver-state render --lane cto" in cto_from_infra
    assert "lu-driver-state check --lane cto" in cto_from_infra
    assert "--lane infra" not in cto_from_infra
    assert "Ask the operator only about deleting data" in cto_from_infra
    assert "Ask the CTO" not in cto_from_infra
    assert cto_from_infra_body.endswith(driver_state.MANAGED_END + "\n" + bottom_note)
    assert driver_state.render_injection(cto_from_infra_body, cto_path) == cto_from_infra

    # 3. Fallback injection on pointers without markers: adds the managed block once at the top,
    #    grants the managed block explicit authority in the envelope over retained legacy text,
    #    and preserves the unmarked text verbatim (including blank lines and whitespace-only files).
    legacy_epics_template = (
        "# Driver state: epics\n\n## Epic\n- Stream: epics\n"
        "- Seat: driver (one per stream; the launcher owns the lease)\n\n"
        "## Database authority\n"
        "- First run `lu-driver-state render --lane epics`, then `lu-driver-state check --lane epics` on startup.\n\n"
        "## Standing decision policy\n"
        "- Ask the CTO only about deleting data. Post it through Fleet Comms and start the final message with `CTO-ESCALATION:`.\n"
        "- End every turn with the privately configured worker target met and a wake-up armed.\n"
        "<!-- unclosed html comment\n"
    )
    cto_unmarked = driver_state.render_injection(legacy_epics_template, cto_path)
    cto_preamble, cto_unmarked_body = cto_unmarked.split("\n\n", 1)
    assert "managed block below is authoritative for stream, seat, database lane, escalation" in cto_preamble
    assert "non-authoritative reference only" in cto_preamble
    assert "lu-driver-state render --lane cto" in cto_preamble
    assert cto_unmarked_body.startswith(driver_state.MANAGED_BEGIN + "\n")
    assert cto_unmarked_body.endswith(driver_state.MANAGED_END + "\n\n" + legacy_epics_template)
    assert cto_unmarked_body.index("Ask the operator only about deleting data") < cto_unmarked_body.index("<!-- unclosed html comment")
    assert driver_state.render_injection(cto_unmarked_body, cto_path) == cto_unmarked

    for exact_unmarked in ("\n\nnote\n\n", "   \r\n"):
        unmarked_out = driver_state.render_injection(exact_unmarked, infra_path)
        unmarked_body = unmarked_out.split("\n\n", 1)[1]
        assert unmarked_body.endswith(driver_state.MANAGED_END + "\n\n" + exact_unmarked)
        assert driver_state.render_injection(unmarked_body, infra_path) == unmarked_out

    # 4. Malformed marker arrangements fail closed with a typed ManagedBlockError / gate failure.
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-epics")
    monkeypatch.setenv(driver_state.STATE_ENV, str(cto_path))
    for bad_text in (
        f"{driver_state.MANAGED_BEGIN}\nunclosed\n",
        f"orphan\n{driver_state.MANAGED_END}\n",
        f"{driver_state.MANAGED_END}\n{driver_state.MANAGED_BEGIN}\n",
        f"{cto_template}\n{cto_template}",
    ):
        with pytest.raises(driver_state.ManagedBlockError, match="malformed managed driver-state markers"):
            driver_state.render_injection(bad_text, cto_path)
    cto_path.write_text(f"{driver_state.MANAGED_BEGIN}\nunclosed\n", encoding="utf-8")
    bad_hook = driver_state.cmd_claude_hook(
        json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "bad-markers", "cwd": str(tmp_path)})
    )
    assert "DRIVER-GATE-FAILED: malformed managed driver-state markers" in bad_hook["hookSpecificOutput"]["additionalContext"]
    failure_file = cto_path.parent / "stop-counters" / "stop-claude-bad-markers.failure.json"
    failure_record = json.loads(failure_file.read_text(encoding="utf-8"))
    assert isinstance(failure_record, dict)
    assert failure_record["code"] == "invalid_managed_block"
    cto_path.write_text(cto_template, encoding="utf-8")

    # 5. Invalid -epic directory selectors fail closed before consulting env; genuinely custom paths
    #    validate SESSION_EPIC before SESSION_SEAT=cto and fail closed on invalid selectors.
    invalid_epic_path = tmp_path / ".claude" / "Infra-epic" / "DRIVER-STATE.md"
    invalid_epic_path.parent.mkdir(parents=True, exist_ok=True)
    invalid_epic_path.write_text("# Invalid epic dir\n", encoding="utf-8")
    monkeypatch.setenv("SESSION_SEAT", "cto")
    for env_epic in (None, "infra", "epics"):
        if env_epic is None:
            monkeypatch.delenv("SESSION_EPIC", raising=False)
        else:
            monkeypatch.setenv("SESSION_EPIC", env_epic)
        invalid_dir_out = driver_state.render_injection("# Invalid epic dir\n", invalid_epic_path)
        assert "lu-driver-state render --lane <lane>" in invalid_dir_out
        assert "Ask the CTO only about deleting data" in invalid_dir_out
        assert "Ask the operator" not in invalid_dir_out
        monkeypatch.setenv(driver_state.STATE_ENV, str(invalid_epic_path))
        invalid_dir_stop = driver_state.cmd_claude_stop_hook(
            json.dumps(
                {
                    "session_id": f"invalid-dir-{env_epic or 'unset'}",
                    "cwd": str(tmp_path),
                    "hook_event_name": "Stop",
                    "last_assistant_message": "Should I proceed?",
                }
            )
        )
        assert invalid_dir_stop["decision"] == "block"
        assert "Ask the CTO only about deletes, money, security or rule changes, via Fleet Comms" in invalid_dir_stop["reason"]
        assert "Ask the operator" not in invalid_dir_stop["reason"]
        invalid_dir_pretool = driver_state.cmd_agy_pretool_hook(
            json.dumps({"workspacePaths": [str(tmp_path)], "toolCall": {"name": "ask_question"}})
        )
        assert invalid_dir_pretool["decision"] == "deny"
        assert "post to the CTO via Fleet Comms" in invalid_dir_pretool["reason"]
        assert "ask the operator" not in invalid_dir_pretool["reason"]

    custom_path = tmp_path / ".claude" / "custom" / "DRIVER-STATE.md"
    custom_path.parent.mkdir(parents=True, exist_ok=True)
    custom_path.write_text("# Custom\n", encoding="utf-8")
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "infra")
    custom_infra_with_leak = driver_state.render_injection("# Custom\n", custom_path)
    assert "lu-driver-state render --lane infra" in custom_infra_with_leak
    assert "Ask the CTO only about deleting data" in custom_infra_with_leak
    assert "Ask the operator" not in custom_infra_with_leak
    monkeypatch.setenv("SESSION_EPIC", "../invalid")
    custom_invalid_with_leak = driver_state.render_injection("# Custom\n", custom_path)
    assert "lu-driver-state render --lane <lane>" in custom_invalid_with_leak
    assert "Ask the CTO only about deleting data" in custom_invalid_with_leak
    assert "Ask the operator" not in custom_invalid_with_leak
    monkeypatch.delenv("SESSION_EPIC", raising=False)
    custom_cto = driver_state.render_injection("# Custom\n", custom_path)
    assert "lu-driver-state render --lane cto" in custom_cto
    assert "Ask the operator only about deleting data" in custom_cto
    monkeypatch.delenv("SESSION_SEAT", raising=False)

    # 6. Bare relative vs absolute paths match inside canonical epic dirs and on symlink aliases/loops.
    monkeypatch.chdir(cto_path.parent)
    bare_cto = driver_state.render_injection("# Driver state: epics\n", Path("DRIVER-STATE.md"))
    abs_cto = driver_state.render_injection("# Driver state: epics\n", cto_path)
    assert bare_cto == abs_cto
    assert "lu-driver-state render --lane cto" in bare_cto
    assert "Ask the operator only about deleting data" in bare_cto
    monkeypatch.chdir(tmp_path)

    alias = tmp_path / "DRIVER-STATE.md"
    alias.symlink_to(cto_path)
    monkeypatch.setenv("SESSION_EPIC", "infra")
    rel_out = driver_state.render_injection("# Alias\n", Path("DRIVER-STATE.md"))
    abs_out = driver_state.render_injection("# Alias\n", alias)
    assert rel_out == abs_out
    assert "lu-driver-state render --lane infra" in rel_out
    assert "Ask the CTO only about deleting data" in rel_out
    loop_dir = tmp_path / ".claude" / "epics-epic" / "loop"
    loop_dir.mkdir()
    loop_link = loop_dir / "DRIVER-STATE.md"
    loop_link.symlink_to(loop_link)
    monkeypatch.chdir(loop_dir)
    assert driver_state._epic_from_path(Path("DRIVER-STATE.md")) is None
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SESSION_EPIC", raising=False)

    # 7. Stop-hook continuation and AGY pretool deny messages follow the seat's escalation target,
    #    including custom-path pointers when SESSION_SEAT=cto leaks alongside SESSION_EPIC=infra.
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-epics")
    monkeypatch.setenv(driver_state.STATE_ENV, str(cto_path))
    cto_stop = driver_state.cmd_claude_stop_hook(
        json.dumps(
            {
                "session_id": "cto-s1",
                "cwd": str(tmp_path),
                "hook_event_name": "Stop",
                "last_assistant_message": "Should I proceed?",
            }
        )
    )
    assert cto_stop["decision"] == "block"
    assert "Ask the operator only about deletes, money, security or rule changes" in cto_stop["reason"]
    assert "Ask the CTO" not in cto_stop["reason"]
    cto_pretool = driver_state.cmd_agy_pretool_hook(
        json.dumps({"workspacePaths": [str(tmp_path)], "toolCall": {"name": "ask_question"}})
    )
    assert cto_pretool["decision"] == "deny"
    assert "ask the operator" in cto_pretool["reason"]
    assert "post to the CTO" not in cto_pretool["reason"]

    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-infra")
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "infra")
    for pointer in (infra_path, custom_path):
        monkeypatch.setenv(driver_state.STATE_ENV, str(pointer))
        infra_stop = driver_state.cmd_claude_stop_hook(
            json.dumps(
                {
                    "session_id": f"infra-{pointer.parent.name}",
                    "cwd": str(tmp_path),
                    "hook_event_name": "Stop",
                    "last_assistant_message": "Should I proceed?",
                }
            )
        )
        assert infra_stop["decision"] == "block"
        assert "Ask the CTO only about deletes, money, security or rule changes, via Fleet Comms" in infra_stop["reason"]
        assert "Ask the operator" not in infra_stop["reason"]
        infra_pretool = driver_state.cmd_agy_pretool_hook(
            json.dumps({"workspacePaths": [str(tmp_path)], "toolCall": {"name": "ask_question"}})
        )
        assert infra_pretool["decision"] == "deny"
        assert "post to the CTO via Fleet Comms" in infra_pretool["reason"]
        assert "ask the operator" not in infra_pretool["reason"]


def test_new_starter_preserves_legacy_pair_for_matching_old_starter(tmp_path: Path) -> None:
    """Defect classes: new starter overwriting legacy cto-provider/claude-account or breaking rollback to an old starter."""
    exec_rc = tmp_path / "exec-rc"
    exec_rc.write_text("0", encoding="utf-8")
    wrapper, env, config = _workspace_start_host(
        tmp_path,
        f'exit "$(cat {shlex.quote(str(exec_rc))})"',
        codex_enabled="1",
        designation_provider="codex",
    )
    (tmp_path / "bin/tmux").write_text("#!/bin/sh\nexit 1\n")
    (tmp_path / "bin/tmux").chmod(0o755)

    # Seed the verified legacy Opus rollback pair beside cto-designation.v1.json.
    legacy_provider = config / "cto-provider"
    legacy_account = config / "claude-account"
    legacy_provider.write_text("claude\n", encoding="utf-8")
    legacy_provider.chmod(0o600)
    legacy_account.write_text("b\n", encoding="utf-8")
    legacy_account.chmod(0o600)
    prov_before = (legacy_provider.read_bytes(), legacy_provider.stat().st_mtime_ns)
    acct_before = (legacy_account.read_bytes(), legacy_account.stat().st_mtime_ns)

    # Succeeding Codex start leaves legacy pair completely untouched.
    res_ok = subprocess.run([str(wrapper), "--here"], env=env, capture_output=True, text=True, timeout=30)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert (legacy_provider.read_bytes(), legacy_provider.stat().st_mtime_ns) == prov_before
    assert (legacy_account.read_bytes(), legacy_account.stat().st_mtime_ns) == acct_before

    # Failed exec on Claude also leaves legacy pair completely untouched.
    _write_cto_designation_record(config, provider="claude", account="a", revision=2, state="confirmed")
    exec_rc.write_text("9", encoding="utf-8")
    res_fail = subprocess.run([str(wrapper), "--here"], env=env, capture_output=True, text=True, timeout=30)
    assert res_fail.returncode == 9, res_fail.stdout + res_fail.stderr
    assert (legacy_provider.read_bytes(), legacy_provider.stat().st_mtime_ns) == prov_before
    assert (legacy_account.read_bytes(), legacy_account.stat().st_mtime_ns) == acct_before

    # A matching old starter (one-word cto-provider + claude-account reader) still consumes the untouched legacy pair.
    acct_b = tmp_path / "account-b"
    acct_b.mkdir(mode=0o700)
    old_seen = tmp_path / "old-starter-seen"
    old_starter = tmp_path / "old-lu-start-cto"
    old_starter.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"CFG={shlex.quote(str(config))}\n"
        'PROVIDER=$(tr -d "[:space:]" < "$CFG/cto-provider")\n'
        '[ "$PROVIDER" = claude ] || exit 4\n'
        'ACCT=$(tr -d "[:space:]" < "$CFG/claude-account")\n'
        f'if [ "$ACCT" = b ]; then DIR={shlex.quote(str(acct_b))}; else DIR={shlex.quote(str(tmp_path / "account a"))}; fi\n'
        f'printf "%s|%s|%s\\n" "$PROVIDER" "$ACCT" "$DIR" > {shlex.quote(str(old_seen))}\n',
        encoding="utf-8",
    )
    old_starter.chmod(0o755)
    old_res = subprocess.run([str(old_starter)], env=env, capture_output=True, text=True, timeout=30)
    assert old_res.returncode == 0, old_res.stdout + old_res.stderr
    assert old_seen.read_text(encoding="utf-8").strip() == f"claude|b|{acct_b}"


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_cto_designation_e2e_probe_to_launch_and_pane_drift_zero_claims(tmp_path: Path, provider: str) -> None:
    """Defect classes: pane-creation to admission drift claiming a lease or launching a provider,
    unchecked entry paths, inherited overrides, stale revision or substituted role/package."""
    import http.server
    import threading
    from datetime import UTC, datetime

    workspace, state, primary = _workspace_roots(tmp_path)
    installed = tmp_path / "installed"
    copy_launcher_sources(installed)
    scope = scope_sandbox(installed, tmp_path)
    package = installed / "lu_machinery"
    claude_pkg = package / "start-claude-cto.sh"
    codex_pkg = package / "start-codex-cto.sh"
    with (package / "launchers/codex.sh").open("a") as out:
        out.write('\nlauncher_codex_transport_probe() { [ "$LC_EFFORT" = high ]; }\n')
    with (package / "lib/session_supervisor.sh").open("a") as out:
        out.write("\nsession_supervisor_start_inbox_watch() { return 0; }\n")

    cfg = tmp_path / "cto-cfg"
    cfg.mkdir(mode=0o700)
    role_file = cfg / "CTO-ROLE-PROMPT.txt"
    role_text = "E2E fixture CTO role prompt"
    role_file.write_text(role_text + "\n", encoding="utf-8")
    role_file.chmod(0o600)
    selector = cfg / "selector.sh"
    selector.write_text("LU_FLEET_REPO_SELECTOR_FILE=/configured/host/selector.yaml\n", encoding="utf-8")

    env = launcher_environment(scope, tmp_path=tmp_path, LU_STATE_ROOT=str(state), LU_PRIMARY_REPO_ROOT=str(primary))
    home = Path(env["HOME"])
    acct_a = home / ".claude"
    acct_a.mkdir(mode=0o700, parents=True, exist_ok=True)
    (acct_a / ".credentials.json").write_text('{"token":"ok"}\n', encoding="utf-8")
    (acct_a / ".claude.json").write_text(
        json.dumps({"hasCompletedOnboarding": True, "projects": {str(workspace): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    acct_b = tmp_path / "claude-b"
    acct_b.mkdir(mode=0o700)
    (acct_b / ".credentials.json").write_text('{"token":"ok"}\n', encoding="utf-8")
    (acct_b / ".claude.json").write_text(
        json.dumps({"hasCompletedOnboarding": True, "projects": {str(workspace): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    (home / ".codex").mkdir(mode=0o700, exist_ok=True)
    (home / ".codex/auth.json").write_text('{"auth_mode":"chatgpt","tokens":{"access_token":"t"}}\n', encoding="utf-8")

    # Real SessionStreamStore + Monitor API + routing-budget on one loopback server.
    from lu_machinery.session_supervisor import LaunchRole, SessionSupervisor

    store = SessionStreamStore(SessionStreamDatabase(state / "monitor.sqlite"))
    seed_sup = SessionSupervisor(store, repo_root=state)
    seed_lease = seed_sup.open_driver(
        role=LaunchRole.DRIVER,
        stream_id=EPICS_STREAM,
        holder=LeaseHolder(
            agent=provider,
            harness="claude-code" if provider == "claude" else "codex-cli",
            instance_id="seed-prior-cto",
            process_id=os.getpid(),
            task_id="seed-prior-cto",
        ),
        lineage_id="seed-lineage",
        ttl_seconds=900,
    )
    seed_sup.close_driver(role=LaunchRole.DRIVER, lease=seed_lease)
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    routing_budget = {
        "generated_at": now_iso,
        "agents": {
            "claude": {"stale": False, "codexbar": {"weekly_used_pct": 12.0, "stale": False}},
            "codex": {"weekly_used_pct": 10.0, "stale": False, "status": "ok"},
        },
        "claude_accounts": {"claude:b": {"status": "ok", "stale": False, "weekly": {"left_pct": 80.0}}},
        "codex_accounts": {"codex:a": {"weekly_used_pct": 10.0, "stale": False, "status": "ok"}},
    }

    with epics_monitor_stub(store) as epics_url:
        import urllib.request

        allowed_paths = {
            "/api/epics/v1": "/api/epics/v1",
            "/api/epics/v1/health": "/api/epics/v1/health",
            f"/api/epics/v1/{EPICS_STREAM}": f"/api/epics/v1/{EPICS_STREAM}",
            f"/api/epics/v1/{EPICS_STREAM}/claim": f"/api/epics/v1/{EPICS_STREAM}/claim",
            f"/api/epics/v1/{EPICS_STREAM}/heartbeat": f"/api/epics/v1/{EPICS_STREAM}/heartbeat",
            f"/api/epics/v1/{EPICS_STREAM}/handoff": f"/api/epics/v1/{EPICS_STREAM}/handoff",
            f"/api/epics/v1/{EPICS_STREAM}/release": f"/api/epics/v1/{EPICS_STREAM}/release",
        }

        class CombinedMonitor(http.server.BaseHTTPRequestHandler):
            def _proxy(self, method: str) -> None:
                route = self.path.split("?", 1)[0]
                if method == "GET" and route == "/api/state/routing-budget":
                    body = json.dumps(routing_budget).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                target_path = allowed_paths.get(route)
                if target_path is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(length) if length else None
                req = urllib.request.Request(
                    f"{epics_url}{target_path}", data=data, method=method,
                    headers={k: v for k, v in self.headers.items() if k.lower() in {"content-type", "accept"}},
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                try:
                    with opener.open(req, timeout=10) as resp:
                        body = resp.read()
                        self.send_response(resp.status)
                        self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                except urllib.error.HTTPError as exc:
                    body = exc.read()
                    self.send_response(exc.code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_GET(self) -> None:
                self._proxy("GET")

            def do_POST(self) -> None:
                self._proxy("POST")

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CombinedMonitor)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        monitor_url = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            env["LU_MONITOR_LOOPBACK"] = monitor_url
            env["DELEGATE_MONITOR_API"] = monitor_url
            config_dir = tmp_path / "config-dir"
            config_dir.mkdir(mode=0o700)
            env["LU_CONFIG_DIR"] = str(config_dir)
            layout = _workspace_binding(tmp_path, state, primary, env)
            layout.data["config_dir"] = str(config_dir)
            layout.write()
            selector.write_text(f"LU_FLEET_REPO_SELECTOR_FILE={layout.data['selector_file']}\n", encoding="utf-8")
            site = layout.python.parent.parent / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
            (site / "lu_machinery").unlink()
            (site / "lu_machinery").symlink_to(package, target_is_directory=True)

            # Deploy workspace hooks with codex_cto enabled.
            inventory = json.loads((package / "agent_deploy/release.v1.json").read_bytes())
            settings: dict[str, list[dict]] = {}
            for req in inventory["required_hooks"]["claude"][".claude/settings.json"]:
                settings.setdefault(req["path"][-1], []).append({**req["group"], "hooks": req["hooks"]})
            src = workspace / "agents_extensions"
            (src / "claude").mkdir(parents=True)
            (src / "claude/settings.json").write_text(json.dumps({"hooks": settings}), encoding="utf-8")
            (src / "deployment.v1.json").write_text(
                json.dumps({
                    "providers": ["claude", "codex"], "codex_cto": True,
                    "sources": {"claude": {"path": "agents_extensions/claude", "required": True}},
                    "preserve": [],
                }),
                encoding="utf-8",
            )
            dep = subprocess.run(
                [str(layout.python), "-I", "-m", "lu_machinery.agent_deploy", "--workspace", "--project-root", str(workspace)],
                cwd=workspace, env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            assert dep.returncode == 0, dep.stdout + dep.stderr
            pointer = workspace / ".claude/epics-epic/DRIVER-STATE.md"
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text("## Pinned Facts\nE2E CTO pointer marker.\n", encoding="utf-8")
            (primary / ".python-version").write_text(".".join(map(str, sys.version_info[:3])) + "\n", encoding="utf-8")

            # Fake tracker, fake claude & codex counting real executions, fake pgrep, fake tmux with drift hook.
            exec_log = tmp_path / "provider-execs.log"
            tracker_cli = tmp_path / "lu-driver-state"
            tracker_cli.write_text("#!/bin/sh\nprintf '[]\\n'\n", encoding="utf-8")
            tracker_cli.chmod(0o755)
            bindir = tmp_path / "scope-bin"
            (bindir / "pgrep").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            (bindir / "pgrep").chmod(0o755)
            (bindir / "claude").write_text(
                "#!/bin/sh\n"
                'if [ "${1:-}" = auth ] && [ "${2:-}" = status ]; then printf \'%s\\n\' \'{"loggedIn": true}\'; exit 0; fi\n'
                f'printf "claude\\n" >> {shlex.quote(str(exec_log))}\n',
                encoding="utf-8",
            )
            (bindir / "claude").chmod(0o755)
            hooks_json = workspace / ".codex/hooks.json"
            (bindir / "codex").write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\nfrom pathlib import Path\n"
                f"ws = {str(workspace)!r}\nhooks_path = Path({str(hooks_json)!r})\nexec_log = Path({str(exec_log)!r})\n"
                "args = sys.argv[1:]\n"
                "if 'app-server' in args:\n"
                "    cfg = {'features': {'code_mode': True, 'hooks': True}, 'projects': {ws: {'trust_level': 'trusted'}}, "
                "'model_provider': 'openai', 'service_tier': 'default', 'chatgpt_base_url': 'https://chatgpt.com/backend-api/'}\n"
                "    i = 0\n"
                "    while i < len(args):\n"
                "        if args[i] == '-c' and i + 1 < len(args):\n"
                "            k, v = args[i + 1].split('=', 1); cfg[k] = json.loads(v); i += 2; continue\n"
                "        i += 1\n"
                "    hdata = json.loads(hooks_path.read_text())['hooks']\n"
                "    inv = [{'eventName': ev[0].lower() + ev[1:], 'matcher': g.get('matcher'), 'sourcePath': str(hooks_path), "
                "'enabled': True, 'trustStatus': 'trusted', 'async': False, 'command': h['command'], "
                "'timeoutSec': h['timeout'], 'additionalContextLimit': h.get('additionalContextLimit')} "
                "for ev, gs in hdata.items() for g in gs for h in g['hooks']]\n"
                "    for line in sys.stdin:\n"
                "        mid = json.loads(line).get('id')\n"
                "        res = {0: {'codexHome': os.environ.get('CODEX_HOME', '')}, "
                "1: {'data': [{'cwd': ws, 'errors': [], 'warnings': [], 'hooks': inv}]}, "
                "2: {'config': cfg}, 3: {'requiresOpenaiAuth': True, 'account': {'type': 'chatgpt'}}}.get(mid)\n"
                "        if res is not None: print(json.dumps({'id': mid, 'result': res}), flush=True)\n"
                "    raise SystemExit(0)\n"
                "with exec_log.open('a', encoding='utf-8') as f: f.write('codex\\n')\n",
                encoding="utf-8",
            )
            (bindir / "codex").chmod(0o755)
            # Fake tmux runs the drift hook at pane creation and spawns the pane asynchronously (like real tmux)
            # so parent lu-start-cto exits and releases start.lock immediately while stdout pipe keeps wait deterministic.
            pane_drift_hook = tmp_path / "pane-drift-hook.sh"
            pane_stderr_file = tmp_path / "pane-stderr"
            server_env = [
                f"{k}={v}" for k, v in env.items()
                if k in {"PATH", "HOME", "TMPDIR", "LU_HOST_CONTEXT", "LU_CONFIG_DIR"} or k.startswith("FAKE_")
            ]
            (bindir / "tmux").write_text(
                "#!/bin/bash\n"
                'if [ "${1:-}" = has-session ]; then exit 1; fi\n'
                '[ "${1:-}" = new-session ] || exit 1\n'
                "shift\n"
                f"env_args=({' '.join(shlex.quote(item) for item in server_env)})\n"
                'while [ $# -gt 0 ]; do case "$1" in -d) shift ;; -s) shift 2 ;; -e) env_args+=("$2"); shift 2 ;; *) break ;; esac; done\n'
                r'pane=(); for a in "$@"; do [[ $a == *"\;" ]] && a="${a%\\;};"; pane+=("$a"); done' "\n"
                f'if [ -x {shlex.quote(str(pane_drift_hook))} ]; then {shlex.quote(str(pane_drift_hook))}; fi\n'
                f'(cd / && exec env -i "${{env_args[@]}}" "${{pane[@]}}" </dev/null 2>{shlex.quote(str(pane_stderr_file))}) &\n',
                encoding="utf-8",
            )
            (bindir / "tmux").chmod(0o755)

            host_bin = home / ".local/bin"
            host_bin.mkdir(parents=True, exist_ok=True)
            wrapper = _render_workspace_template(
                host_bin / "lu-start-cto",
                REPO=str(workspace), CFG=str(cfg), LAUNCHER=str(claude_pkg), CODEX_LAUNCHER=str(codex_pkg),
                CODEX_ENABLED="1", CODEX_ACCOUNT="sub", SELECTOR_PROFILE=str(selector),
                MODEL="claude-opus-5-5", EFFORT="high", KICK="kick",
                ACCOUNT_A=str(acct_a), ACCOUNT_B=str(acct_b),
            )
            env["LU_DRIVER_STATE_CLI"] = str(tracker_cli)
            env["LEARN_UKRAINIAN_PYTHON"] = str(layout.python)
            env["LU_PYTHON"] = str(layout.python)
            env.pop("LU_CLAUDE_CAP_OVERRIDE", None)
            env.pop("CLAUDE_CONFIG_DIR", None)

            des = _write_cto_designation_record(cfg, provider=provider, revision=1, state="confirmed")
            rollover_lock_file = state / ".agent" / "thread-rollovers" / ".cto-rollover.lock"
            rollover_lock_file.parent.mkdir(parents=True, exist_ok=True)
            rollover_lock_file.touch()

            def exec_count() -> int:
                return len(exec_log.read_text(encoding="utf-8").splitlines()) if exec_log.exists() else 0

            def lease_gen() -> int:
                proj = store.lease_projection(EPICS_STREAM)
                return proj[0].generation if proj is not None else 0

            initial_gen = lease_gen()
            assert initial_gen == 1

            # 1. Start from a valid cto_start_probe --mode admission (exit 0).
            probe_res = subprocess.run(
                [str(layout.python), "-I", "-m", "lu_machinery.orchestration.cto_start_probe",
                 "--provider", provider, "--mode", "admission",
                 "--expected-revision", "1", "--expected-digest", str(des["designation_digest"])],
                cwd=workspace, env=env, capture_output=True, text=True, check=False, timeout=30,
            )
            assert probe_res.returncode == 0, probe_res.stdout + probe_res.stderr
            verdict = json.loads(probe_res.stdout)
            assert verdict["ready"] is True and verdict["start_permitted"] is True
            assert exec_count() == 0 and lease_gen() == initial_gen

            # 1b. F7-monitor action-time fence proof: even after an advisory probe returned start_permitted=True,
            # if another authorized holder claims the Monitor lease before launch, Monitor's atomic
            # claim_remote_session refuses the launch with zero provider executions!
            raced_lease = seed_sup.open_driver(
                role=LaunchRole.DRIVER,
                stream_id=EPICS_STREAM,
                holder=LeaseHolder(
                    agent="claude",
                    harness="claude-code",
                    instance_id="raced-incumbent-instance",
                    process_id=os.getpid(),
                    task_id="launcher-claude-cto",
                ),
                lineage_id="raced-lineage",
                ttl_seconds=900,
            )
            try:
                raced_gen = lease_gen()
                assert raced_gen == initial_gen + 1
                raced_launch = subprocess.run(
                    [str(wrapper), "--here"],
                    cwd=tmp_path, env=env, capture_output=True, text=True, check=False, timeout=30,
                )
                assert raced_launch.returncode != 0, raced_launch.stdout + raced_launch.stderr
                assert exec_count() == 0 and lease_gen() == raced_gen
            finally:
                seed_sup.close_driver(role=LaunchRole.DRIVER, lease=raced_lease)
            initial_gen = lease_gen()

            # 2. A06 negative control 1: change ONLY designation revision between pane creation and --pane admission.
            rev2_record = _write_cto_designation_record(cfg, provider=provider, revision=2, state="confirmed")
            rev2_json = json.dumps(rev2_record, indent=2) + "\n"
            _write_cto_designation_record(cfg, provider=provider, revision=1, state="confirmed")
            pane_drift_hook.write_text(
                "#!/bin/sh\n"
                f"cat <<'EOF' > {shlex.quote(str(cfg / 'cto-designation.v1.json'))}\n"
                f"{rev2_json}EOF\n"
                f"chmod 600 {shlex.quote(str(cfg / 'cto-designation.v1.json'))}\n",
                encoding="utf-8",
            )
            pane_drift_hook.chmod(0o755)
            subprocess.run([str(wrapper)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
            pane_err = pane_stderr_file.read_text(encoding="utf-8")
            assert "CTO_DESIGNATION_REVISION_CHANGED" in pane_err and "lu-start-cto exited with status 4" in pane_err, pane_err
            assert exec_count() == 0 and lease_gen() == initial_gen

            # 3. A06 negative control 2: change ONLY CTO-ROLE-PROMPT.txt between pane creation and --pane admission.
            _write_cto_designation_record(cfg, provider=provider, revision=1, state="confirmed")
            pane_drift_hook.write_text(
                "#!/bin/sh\n"
                f"printf 'mutated role text\\n' > {shlex.quote(str(role_file))}\n"
                f"chmod 600 {shlex.quote(str(role_file))}\n",
                encoding="utf-8",
            )
            pane_drift_hook.chmod(0o755)
            subprocess.run([str(wrapper)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
            pane_err = pane_stderr_file.read_text(encoding="utf-8")
            assert "CTO_DESIGNATION_ROLE_CHANGED" in pane_err and "lu-start-cto exited with status 4" in pane_err, pane_err
            assert exec_count() == 0 and lease_gen() == initial_gen
            pane_drift_hook.unlink()
            role_file.write_text(role_text + "\n", encoding="utf-8")
            role_file.chmod(0o600)

            # 4. A02 negative controls: wrong provider, wrong account, inherited override, stale revision, substituted role.
            other_prov = "codex" if provider == "claude" else "claude"
            for bad_args, bad_env in (
                (["--provider", other_prov, "--here"], {}),
                (["--here"], {"LAUNCHER_MODEL": "claude-sonnet-5-5"}),
                (["--here"], {"LAUNCHER_EFFORT": "low"}),
                (["--here"], {"LC_DRIVER_LEASE_ENABLED": "0"}),
                (["--here"], {"CTO_START_EXPECTED_REVISION": "99"}),
            ):
                bad = subprocess.run(
                    [str(wrapper), *bad_args], cwd=tmp_path, env={**env, **bad_env},
                    capture_output=True, text=True, check=False, timeout=30,
                )
                assert bad.returncode != 0, (bad_args, bad_env, bad.stdout, bad.stderr)
            assert exec_count() == 0 and lease_gen() == initial_gen

            # Direct package invocation with substituted role, wrong model, or forwarded effort refuses before lease claim.
            if provider == "claude":
                bad_pkg = subprocess.run(
                    [str(claude_pkg), "--epic", "epics", "--model", "claude-sonnet-5-5", "--effort", "high",
                     "kick", "--", "--append-system-prompt", role_text],
                    cwd=workspace, env={**env, "LC_WORKSPACE_ROOT": str(workspace), "CLAUDE_CONFIG_DIR": str(acct_a)},
                    capture_output=True, text=True, check=False, timeout=30,
                )
                assert bad_pkg.returncode != 0
                for bad_fwd in (["--effort", "low"], ["--effort=medium"], ["--ef=low"]):
                    bad_eff = subprocess.run(
                        [str(claude_pkg), "--epic", "epics", "--model", "claude-opus-5-5", "--effort", "high",
                         "kick", "--", *bad_fwd, "--append-system-prompt", role_text],
                        cwd=workspace, env={**env, "LC_WORKSPACE_ROOT": str(workspace), "CLAUDE_CONFIG_DIR": str(acct_a)},
                        capture_output=True, text=True, check=False, timeout=30,
                    )
                    assert bad_eff.returncode == 2, (bad_fwd, bad_eff.stdout, bad_eff.stderr)
                    assert "CTO_DESIGNATION_EFFORT_MISMATCH" in bad_eff.stderr, bad_eff.stderr
            else:
                bad_role = tmp_path / "wrong-role.txt"
                bad_role.write_text("other role\n", encoding="utf-8")
                bad_pkg = subprocess.run(
                    [str(codex_pkg), "--account", "sub", "--role-file", str(bad_role)],
                    cwd=workspace, env={**env, "LC_WORKSPACE_ROOT": str(workspace)},
                    capture_output=True, text=True, check=False, timeout=30,
                )
                assert bad_pkg.returncode != 0
            assert exec_count() == 0 and lease_gen() == initial_gen

            # 5. Positive controls: detached (--pane), --here, --recover, explicit --provider/account, direct package -> exact 1 exec each.
            def assert_one_exec(run_cmd: list[str], run_cwd: Path, run_env: dict[str, str], *, is_pane: bool = False) -> None:
                before_e = exec_count()
                before_g = lease_gen()
                r = subprocess.run(run_cmd, cwd=run_cwd, env=run_env, capture_output=True, text=True, check=False, timeout=60)
                assert r.returncode == 0, f"{run_cmd} failed: {r.stdout}\n{r.stderr}"
                if is_pane:
                    pane_err = pane_stderr_file.read_text(encoding="utf-8")
                    assert "lu-start-cto exited with status" not in pane_err, pane_err
                assert exec_count() == before_e + 1
                assert lease_gen() == before_g + 1

            assert_one_exec([str(wrapper)], tmp_path, env, is_pane=True)
            assert_one_exec([str(wrapper), "--here"], tmp_path, env)
            assert_one_exec([str(wrapper), "--recover", "--here"], tmp_path, env)
            explicit_args = ["--provider", "claude", "a", "--here"] if provider == "claude" else ["--provider", "codex", "--here"]
            assert_one_exec([str(wrapper), *explicit_args], tmp_path, env)
            if provider == "claude":
                assert_one_exec(
                    [str(claude_pkg), "--epic", "epics", "--model", "claude-opus-5-5", "--effort", "high",
                     "kick", "--", "--append-system-prompt", role_text],
                    workspace,
                    {**env, "LC_WORKSPACE_ROOT": str(workspace), "CLAUDE_CONFIG_DIR": str(acct_a)},
                )
            else:
                assert_one_exec(
                    [str(codex_pkg), "--account", "sub", "--role-file", str(role_file)],
                    workspace,
                    {**env, "LC_WORKSPACE_ROOT": str(workspace)},
                )
        finally:
            srv.shutdown()
            srv.server_close()
            srv_thread.join(timeout=5)


def test_claude_supervisory_exec_successor_clears_launcher_defaults_and_preserves_bindings(tmp_path):
    """Defect class (F1): function-scoped LAUNCHER_MODEL/LAUNCHER_EFFORT from start-claude-cto.sh
    causing lu-start-cto --here to fail with CTO_DESIGNATION_OVERRIDE_REFUSED during supervisory replay."""
    workspace, state, primary = _workspace_roots(tmp_path)
    installed = tmp_path / "installed"
    copy_launcher_sources(installed)
    scope = scope_sandbox(installed, tmp_path)
    package = installed / "lu_machinery"
    cfg = tmp_path / "cfg"
    cfg.mkdir(mode=0o700)
    env = launcher_environment(scope, tmp_path=tmp_path, LU_STATE_ROOT=str(state), LU_PRIMARY_REPO_ROOT=str(primary))
    home = Path(env["HOME"])
    acct_a = home / ".claude"
    acct_b = tmp_path / "claude-b"
    for acct in (acct_a, acct_b):
        acct.mkdir(mode=0o700, parents=True, exist_ok=True)
        (acct / ".credentials.json").write_text('{"ok":true}\n', encoding="utf-8")
        (acct / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True, "projects": {str(workspace): {"hasTrustDialogAccepted": True}}}),
            encoding="utf-8",
        )
    role_text = "CTO supervisor replay fixture role"
    role_file = cfg / "CTO-ROLE-PROMPT.txt"
    role_file.write_text(role_text + "\n", encoding="utf-8")
    role_file.chmod(0o600)
    role_sha = hashlib.sha256(role_text.encode("utf-8")).hexdigest()

    layout = _workspace_binding(tmp_path, state, primary, env)
    site = layout.python.parent.parent / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    (site / "lu_machinery").unlink()
    (site / "lu_machinery").symlink_to(package, target_is_directory=True)
    selector = cfg / "selector.sh"
    selector.write_text(f"LU_FLEET_REPO_SELECTOR_FILE={layout.data['selector_file']}\n", encoding="utf-8")

    # Fake package launcher logs received env and exits 0 when lu-start-cto --here execs it.
    captured_env = tmp_path / "successor-env.json"
    fake_pkg_launcher = tmp_path / "fake-start-claude-cto.sh"
    fake_pkg_launcher.write_text(
        "#!/usr/bin/env bash\n"
        f"{shlex.quote(str(layout.python))} -I -c "
        "'import json,os,sys; open(sys.argv[1],\"w\").write(json.dumps({k:os.environ.get(k) for k in "
        "[\"LAUNCHER_MODEL\",\"LAUNCHER_EFFORT\",\"LAUNCHER_HARNESS\",\"CTO_START_EXPECTED_REVISION\","
        "\"CTO_START_EXPECTED_DIGEST\",\"CTO_START_EXPECTED_ROLE_SHA256\"]}))' "
        f"{shlex.quote(str(captured_env))}\n",
        encoding="utf-8",
    )
    fake_pkg_launcher.chmod(0o755)
    fake_codex_launcher = tmp_path / "fake-start-codex-cto.sh"
    fake_codex_launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_codex_launcher.chmod(0o755)

    bindir = tmp_path / "scope-bin"
    (bindir / "pgrep").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (bindir / "pgrep").chmod(0o755)
    (bindir / "tmux").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (bindir / "tmux").chmod(0o755)
    (bindir / "claude").write_text('#!/bin/sh\nif [ "$1" = auth ]; then echo \'{"loggedIn": true}\'; fi\nexit 0\n', encoding="utf-8")
    (bindir / "claude").chmod(0o755)

    host_bin = home / ".local" / "bin"
    host_bin.mkdir(parents=True, exist_ok=True)
    wrapper = _render_workspace_template(
        host_bin / "lu-start-cto",
        REPO=str(workspace), CFG=str(cfg), LAUNCHER=str(fake_pkg_launcher),
        CODEX_LAUNCHER=str(fake_codex_launcher), CODEX_ENABLED="0", CODEX_ACCOUNT="sub",
        SELECTOR_PROFILE=str(selector), MODEL="claude-opus-5-5", EFFORT="high", KICK="kick",
        ACCOUNT_A=str(acct_a), ACCOUNT_B=str(acct_b),
    )
    des = _write_cto_designation_record(cfg, provider="claude", revision=1, state="confirmed")

    env["LU_PYTHON"] = str(layout.python)
    env["LEARN_UKRAINIAN_PYTHON"] = str(layout.python)
    env["LC_WORKSPACE_ROOT"] = str(workspace)
    for drop in ("LAUNCHER_MODEL", "LAUNCHER_EFFORT", "LAUNCHER_HARNESS", "SESSION_STREAM_ID",
                 "LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LU_WRITE_BOUNDARY_BROKER",
                 "CODEX_CANONICAL_REPO_ROOT", "HANDOFF_ISSUE_STREAMS_YAML"):
        env.pop(drop, None)

    script = f"""
set -euo pipefail
source {shlex.quote(str(package / 'lib' / 'session_supervisor.sh'))}
session_supervisor_cto_wrapper_signature() {{ printf 'sig-ok\\n'; }}
run_like_start_claude_cto() {{
  LC_DRIVER_LEASE_CLOSED=1
  LC_SUPERVISORY_DELIVERY='delivery-1'
  SESSION_STREAM_ID='epic:11419'
  SESSION_STREAM_GENERATION='1'
  LC_CTO_SUCCESSOR_WRAPPER={shlex.quote(str(wrapper))}
  LC_CTO_SUCCESSOR_SIGNATURE='sig-ok'
  CTO_DESIGNATION_REVISION={shlex.quote(str(des['revision']))}
  CTO_DESIGNATION_DIGEST={shlex.quote(str(des['designation_digest']))}
  CTO_DESIGNATION_ROLE_SHA256={shlex.quote(role_sha)}
  export LU_DRIVER_SCOPE_PID="$$"
  session_supervisor_exec_successor
}}
LAUNCHER_MODEL='claude-sonnet-5-5' LAUNCHER_EFFORT='high' run_like_start_claude_cto
"""
    res = subprocess.run(
        ["bash", "-c", script, "start-claude-cto.sh"],
        cwd=workspace, env=env, capture_output=True, text=True, check=False, timeout=30,
    )
    assert res.returncode == 0, f"supervisory replay refused:\nstdout={res.stdout}\nstderr={res.stderr}"
    seen = json.loads(captured_env.read_text(encoding="utf-8"))
    assert seen["LAUNCHER_MODEL"] is None
    assert seen["LAUNCHER_EFFORT"] is None
    assert seen["LAUNCHER_HARNESS"] is None
    assert seen["CTO_START_EXPECTED_REVISION"] == "1"
    assert seen["CTO_START_EXPECTED_DIGEST"] == des["designation_digest"]
    assert seen["CTO_START_EXPECTED_ROLE_SHA256"] == role_sha


def test_direct_package_start_fences_lease_claim_with_cto_rollover_lock(tmp_path):
    """Defect class (F2): direct package CTO launch claiming Monitor lease without .cto-rollover.lock
    fence against concurrent cancel-cto/designation mutation, or retaining lock into provider turn."""
    import fcntl
    import shutil

    from tests.wait_helpers import wait_until

    workspace, state, primary = _workspace_roots(tmp_path)
    installed = tmp_path / "installed"
    copy_launcher_sources(installed)
    scope = scope_sandbox(installed, tmp_path)
    package = installed / "lu_machinery"
    claude_pkg = package / "start-claude-cto.sh"
    codex_pkg = package / "start-codex-cto.sh"
    with (package / "lib/session_supervisor.sh").open("a") as out:
        out.write("\nsession_supervisor_start_inbox_watch() { return 0; }\n")

    cfg = tmp_path / "cfg"
    cfg.mkdir(mode=0o700)
    env = launcher_environment(scope, tmp_path=tmp_path, LU_STATE_ROOT=str(state), LU_PRIMARY_REPO_ROOT=str(primary))
    home = Path(env["HOME"])
    acct_a = home / ".claude"
    acct_b = tmp_path / "claude-b"
    for acct in (acct_a, acct_b):
        acct.mkdir(mode=0o700, parents=True, exist_ok=True)
        (acct / ".credentials.json").write_text('{"ok":true}\n', encoding="utf-8")
        (acct / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True, "projects": {str(workspace): {"hasTrustDialogAccepted": True}}}),
            encoding="utf-8",
        )
    role_text = "CTO direct package fence role"
    role_file = cfg / "CTO-ROLE-PROMPT.txt"
    role_file.write_text(role_text + "\n", encoding="utf-8")
    role_file.chmod(0o600)

    store = SessionStreamStore(SessionStreamDatabase(state / "monitor.sqlite"))

    with epics_monitor_stub(store) as monitor_url:
        env["LU_MONITOR_LOOPBACK"] = monitor_url
        env["DELEGATE_MONITOR_API"] = monitor_url
        layout = _workspace_binding(tmp_path, state, primary, env)
        selector = cfg / "selector.sh"
        selector.write_text(f"LU_FLEET_REPO_SELECTOR_FILE={layout.data['selector_file']}\n", encoding="utf-8")
        site = layout.python.parent.parent / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
        (site / "lu_machinery").unlink()
        (site / "lu_machinery").symlink_to(package, target_is_directory=True)

        # Deploy workspace hooks.
        inventory = json.loads((package / "agent_deploy/release.v1.json").read_bytes())
        settings: dict[str, list[dict]] = {}
        for req in inventory["required_hooks"]["claude"][".claude/settings.json"]:
            settings.setdefault(req["path"][-1], []).append({**req["group"], "hooks": req["hooks"]})
        src = workspace / "agents_extensions"
        (src / "claude").mkdir(parents=True)
        (src / "claude/settings.json").write_text(json.dumps({"hooks": settings}), encoding="utf-8")
        (src / "deployment.v1.json").write_text(
            json.dumps({
                "providers": ["claude", "codex"], "codex_cto": True,
                "sources": {"claude": {"path": "agents_extensions/claude", "required": True}},
                "preserve": [],
            }),
            encoding="utf-8",
        )
        dep = subprocess.run(
            [str(layout.python), "-I", "-m", "lu_machinery.agent_deploy", "--workspace", "--project-root", str(workspace)],
            cwd=workspace, env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        assert dep.returncode == 0, dep.stdout + dep.stderr
        pointer = workspace / ".claude/epics-epic/DRIVER-STATE.md"
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text("## Pinned Facts\nFence test pointer.\n", encoding="utf-8")
        (primary / ".python-version").write_text(".".join(map(str, sys.version_info[:3])) + "\n", encoding="utf-8")

        host_bin = home / ".local" / "bin"
        host_bin.mkdir(parents=True, exist_ok=True)
        _render_workspace_template(
            host_bin / "lu-start-cto",
            REPO=str(workspace), CFG=str(cfg), LAUNCHER=str(claude_pkg),
            CODEX_LAUNCHER=str(codex_pkg), CODEX_ENABLED="1", CODEX_ACCOUNT="sub",
            SELECTOR_PROFILE=str(selector), MODEL="claude-opus-5-5", EFFORT="high", KICK="kick",
            ACCOUNT_A=str(acct_a), ACCOUNT_B=str(acct_b),
        )
        _write_cto_designation_record(cfg, provider="claude", revision=1, state="confirmed")

        lock_file = state / ".agent" / "thread-rollovers" / ".cto-rollover.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_waiting_marker = tmp_path / "waiting-on-rollover-lock"
        lock_free_in_provider = tmp_path / "lock-free.txt"
        real_flock = shutil.which("flock")
        assert real_flock is not None

        bindir = tmp_path / "scope-bin"
        (bindir / "flock").write_text(
            "#!/bin/sh\n"
            f'if [ "${{1:-}}" = -w ]; then : > {shlex.quote(str(lock_waiting_marker))}; fi\n'
            f'exec {shlex.quote(real_flock)} "$@"\n',
            encoding="utf-8",
        )
        (bindir / "flock").chmod(0o755)
        (bindir / "claude").write_text(
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = auth ]; then echo \'{"loggedIn": true}\'; exit 0; fi\n'
            f"if {shlex.quote(real_flock)} -n {shlex.quote(str(lock_file))} true; "
            f"then echo free > {shlex.quote(str(lock_free_in_provider))}; "
            f"else echo held > {shlex.quote(str(lock_free_in_provider))}; fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        (bindir / "claude").chmod(0o755)

        run_env = {
            **env,
            "LU_PYTHON": str(layout.python),
            "LEARN_UKRAINIAN_PYTHON": str(layout.python),
            "LC_WORKSPACE_ROOT": str(workspace),
            "CLAUDE_CONFIG_DIR": str(acct_a),
            "LU_CLAUDE_CAP_OVERRIDE": "1",
        }
        for drop in ("LAUNCHER_MODEL", "LAUNCHER_EFFORT", "LAUNCHER_HARNESS", "SESSION_STREAM_ID",
                     "LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LU_WRITE_BOUNDARY_BROKER",
                     "CODEX_CANONICAL_REPO_ROOT", "HANDOFF_ISSUE_STREAMS_YAML"):
            run_env.pop(drop, None)

        cmd = [
            str(claude_pkg), "--epic", "epics", "--model", "claude-opus-5-5", "--effort", "high",
            "kick", "--", "--append-system-prompt", role_text,
        ]

        # 1. Hold .cto-rollover.lock while direct package start runs; wait until it blocks on flock,
        # confirm Monitor still has no claim, mutate designation to codex, then unlock -> must refuse before claim.
        with open(lock_file, "a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            proc = subprocess.Popen(cmd, cwd=workspace, env=run_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            wait_until(
                lambda: lock_waiting_marker.exists(),
                timeout=15.0,
                interval=0.05,
                message="direct package start reached .cto-rollover.lock fence",
            )
            assert store.lease_projection(EPICS_STREAM) is None, "direct start claimed lease while .cto-rollover.lock held"
            _write_cto_designation_record(cfg, provider="codex", revision=2, state="confirmed")
            fcntl.flock(lock_handle, fcntl.LOCK_UN)
            _out, err = proc.communicate(timeout=30)
            assert proc.returncode != 0, f"expected refusal after designation changed under lock:\n{_out}\n{err}"
            assert "CTO_DESIGNATION_PROVIDER_MISMATCH" in err, err
            assert store.lease_projection(EPICS_STREAM) is None, "refused direct start must not claim Monitor lease"

        # 2. Restore matching Claude designation: direct start succeeds AND releases .cto-rollover.lock before provider runs.
        _write_cto_designation_record(cfg, provider="claude", revision=3, state="confirmed")
        ok = subprocess.run(cmd, cwd=workspace, env=run_env, capture_output=True, text=True, check=False, timeout=30)
        assert ok.returncode == 0, f"direct package start failed:\n{ok.stdout}\n{ok.stderr}"
        assert lock_free_in_provider.read_text(encoding="utf-8").strip() == "free"


def test_cto_superseded_wake_claim_releases_rollover_lock_and_closes_lease(tmp_path: Path) -> None:
    """Defect class (F-cto-wake-cleanup-lock): a superseded supervisory wake returning a higher
    Monitor generation while the CTO launcher holds .cto-rollover.lock deadlocking on lease cleanup."""
    import fcntl

    from lu_machinery.session_streams.db import SessionStreamDatabase
    from lu_machinery.session_streams.model import LeaseHolder
    from lu_machinery.session_streams.store import SessionStreamStore
    from lu_machinery.session_supervisor import LaunchRole, SessionSupervisor
    from lu_machinery.session_supervisor.remote import RemoteEpicClient

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    state.chmod(0o700)
    store = SessionStreamStore(SessionStreamDatabase(state / "monitor.sqlite"))

    with epics_monitor_stub(store) as monitor_url:
        # Advance EPICS_STREAM through generation 1 (claimed + closed) so the next claim gets generation 2.
        seed_sup = SessionSupervisor(None, repo_root=tmp_path, remote=RemoteEpicClient(base=monitor_url))
        gen1 = seed_sup.open_driver(
            role=LaunchRole.DRIVER,
            stream_id=EPICS_STREAM,
            holder=LeaseHolder(
                agent="claude",
                harness="claude-code",
                instance_id="intervening-gen1",
                task_id="launcher-claude-cto",
                process_id=os.getpid(),
                host_id="fixture-host",
            ),
            lineage_id="lineage-gen1",
            ttl_seconds=60,
        )
        assert gen1.generation == 1
        assert seed_sup.close_driver(role=LaunchRole.DRIVER, lease=gen1) == "closed"

        # Stage a thin lu_machinery package overlay so session_supervisor.sh resolves our fake
        # inbox_watch.sh returning expected_generation=1 (superseded by Monitor's next generation=2).
        fake_pkg = tmp_path / "overlay" / "lu_machinery"
        fake_pkg.mkdir(parents=True)
        (fake_pkg / "ai_agent_bridge").mkdir(parents=True)
        pkg_root = machinery_path("lib/session_supervisor.sh").parents[1]
        for child in pkg_root.iterdir():
            if child.name == "ai_agent_bridge":
                continue
            (fake_pkg / child.name).symlink_to(child)
        watcher = fake_pkg / "ai_agent_bridge" / "inbox_watch.sh"
        watcher.write_text(
            '#!/bin/sh\nprintf \'{"session_id":"wake-sess-1","generation":1}\\n\'\n',
            encoding="utf-8",
        )
        watcher.chmod(0o755)

        lock_path = state / ".agent" / "thread-rollovers" / ".cto-rollover.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        primary = tmp_path / "primary"
        primary.mkdir()
        fixture_git(primary, "init")
        fixture_git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "--allow-empty", "-m", "init")
        run_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "LU_MONITOR_LOOPBACK": monitor_url,
            "DELEGATE_MONITOR_API": monitor_url,
            "SESSION_SUPERVISOR_WAKE_DELIVERY": "delivery-superseded-1",
            "SESSION_SUPERVISOR_WAKE_STREAM": EPICS_STREAM,
            "LC_CLAUDE_CTO_WORKSPACE": "1",
        }
        layout = _workspace_binding(tmp_path, state, primary, run_env)
        site = layout.python.parent.parent / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
        (site / "lu_machinery").unlink()
        (site / "lu_machinery").symlink_to(pkg_root, target_is_directory=True)
        run_env["LU_PYTHON"] = str(layout.python)
        run_env["LEARN_UKRAINIAN_PYTHON"] = str(layout.python)
        code_root = pkg_root.parent
        script = (
            "set -euo pipefail\n"
            f"PROJECT_CODE_ROOT={shlex.quote(str(code_root))}\n"
            "PROJECT_PACKAGE=lu_machinery\n"
            "SESSION_SUPERVISOR_PACKAGE=lu_machinery\n"
            f"source {shlex.quote(str(pkg_root / 'lib' / 'project_interpreter.sh'))}\n"
            f"source {shlex.quote(str(pkg_root / 'lib' / 'launcher_core.sh'))}\n"
            f"source {shlex.quote(str(fake_pkg / 'lib' / 'session_supervisor.sh'))}\n"
            f"exec {{LC_CTO_ROLLOVER_LOCK_FD}}>>{shlex.quote(str(lock_path))}\n"
            'flock -w 5 "$LC_CTO_ROLLOVER_LOCK_FD"\n'
            f"claim_session_supervisor_env {shlex.quote(EPICS_STREAM)} claude claude-code "
            f"launcher-claude-cto wake-inst-1 {shlex.quote(str(primary))} start-claude-cto.sh epics\n"
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            cwd=primary,
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert proc.returncode != 0, f"expected superseded wake refusal:\n{proc.stdout}\n{proc.stderr}"
        assert "supervisory wake was superseded before the lease claim" in proc.stderr, proc.stderr

        # The unexpected generation-2 lease MUST be cleanly closed in Monitor.
        proj = store.lease_projection(EPICS_STREAM)
        assert proj is not None
        proj_lease, proj_state = proj
        assert proj_lease.generation == 2 and proj_state == "released", proj

        # .cto-rollover.lock MUST be free immediately after refusal.
        with lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

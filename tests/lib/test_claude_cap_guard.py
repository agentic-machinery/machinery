"""Claude weekly cap guard in the launcher (operator 2026-10-10)."""

from __future__ import annotations

import base64
import io
import json
import os
import selectors
import shlex
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.lib import claude_weekly_used
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.launcher_sandbox import launcher_environment
from tests.lib.test_launcher_contract import run_launcher
from tests.rules_core_view import (
    _LOADER_STUB,
    _build_view,
    rules_core_absent_when_marked,  # noqa: F401  (autouse: serves @rules_core_absent)
)

pytestmark = [pytest.mark.usefixtures("configured_roots"), pytest.mark.usefixtures("hermetic_monitor")]


@pytest.fixture(autouse=True)
def reader_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LU_MONITOR_LOOPBACK", "https://configured.invalid")
    # The reader judges the launch's own account (#10630): these cases launch as the default account.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", "")
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2030, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(claude_weekly_used, "datetime", clock)


@pytest.fixture
def launch_with_usage(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _launcher_parent_environment: dict[str, str],
):
    """Inject telemetry in a fixture reader, without a production bypass."""
    reader = tmp_path / "weekly_reader.py"
    for variable in (
        "LAUNCHER_MODEL",
        "LU_CLAUDE_OPUS_BLOCKED",
        "LU_CLAUDE_STOP_PCT",
        "LU_CLAUDE_CAP_OVERRIDE",
        "LU_CLAUDE_OPUS_MAX_PCT",
        "LU_CLAUDE_SONNET_STOP_PCT",
    ):
        # Keep the policy matrix independent of the operator's shell settings.
        if variable not in _launcher_parent_environment:
            monkeypatch.delenv(variable, raising=False)
    overrides = {("lu_machinery", "lib", "claude_weekly_used.py"): reader}
    if request.node.get_closest_marker("rules_core_absent") is not None:
        overrides[("lu_machinery", "lib", "rules_core.sh")] = _LOADER_STUB.format(real=machinery_path('lib/rules_core.sh'))
    checkout = _build_view(tmp_path / "checkout", overrides)

    def launch(pct: str, *args: str, name: str = "start-claude-driver.sh", env=None):
        reader.write_text(f"print({pct!r})\n", encoding="utf-8")
        return run_launcher(name, *args, env=env, root=checkout)

    return launch


# Refusal cases share one bash that calls launcher_claude_cap_guard. One case per
# launcher and per refusal line still runs launcher_main, so an exit before the
# guard still fails a node. Would-exec cases stay on launcher_main.
#
# Full launcher_main sentinels (everything else listed below uses the guard):
# - Weekly stop: pct 99 with no model on start-claude.sh; pct 99 --model fable on
#   start-claude-driver.sh; pct 99 --model opus on start-claude-cto.sh.
#   Driver --model haiku stays on launcher_main: the guard does not certify models.
# - Forwarded selector: start-claude.sh pct 50 -- --model opus; driver -m opus with
#   no separator and no model; CTO -- --model opus.
# - Parse refusal ("unknown launcher flag"): every start-claude.sh case that has
#   no "--", because the guard never sees those arguments.
# - Env-policy and the small CTO override cases stay on launcher_main (few).
_GUARD_SCRIPT = r"""
set +e
source "$CAP_GUARD_CHECKOUT/lu_machinery/lib/launcher_core.sh" >/dev/null
source "$CAP_GUARD_CHECKOUT/lu_machinery/lib/handoff_identity.sh" >/dev/null
printf '%s\n' READY
while IFS= read -r line; do
  [ -n "$line" ] || continue
  IFS=$'\x1f' read -r -a fields <<< "$line"
  name=${fields[0]}
  pct=${fields[1]}
  model=${fields[2]}
  mode=${fields[3]}
  epic=${fields[4]}
  override=${fields[5]}
  forwards=("${fields[@]:6}")
  pct_py=${pct//\\/\\\\}
  pct_py=${pct_py//\'/\\\'}
  printf "print('%s')\\n" "$pct_py" > "$LC_MACHINERY_DIR/lib/claude_weekly_used.py"
  BASH_ARGV0=$name
  LC_PROVIDER=claude
  LC_MODE=$mode
  LC_EPIC=$epic
  LC_MODEL=$model
  LC_DRIVER_FORCE=0
  if [ "${#forwards[@]}" -eq 0 ]; then
    LC_FORWARD_ARGS=()
  else
    LC_FORWARD_ARGS=("${forwards[@]}")
  fi
  if [ -n "$override" ]; then
    export LU_CLAUDE_CAP_OVERRIDE=$override
  else
    unset LU_CLAUDE_CAP_OVERRIDE
  fi
  out=${CAP_GUARD_CHECKOUT}/.guard.out
  err=${CAP_GUARD_CHECKOUT}/.guard.err
  (launcher_claude_cap_guard) >"$out" 2>"$err"
  rc=$?
  printf '%s\x1f%s\x1f%s\n' "$rc" "$(base64 -w0 "$out")" "$(base64 -w0 "$err")"
done
"""


class _CapGuardServer:
    """One bash for the whole session. Each request calls the real cap guard."""

    def __init__(self, checkout: Path) -> None:
        self._checkout = checkout
        self._pending = ""
        # A fresh launcher environment, not the caller's. SHELLOPTS such as
        # noclobber would make the second reply's redirection fail.
        env = launcher_environment(LU_PYTHON=sys.executable, CAP_GUARD_CHECKOUT=str(checkout))
        self._proc = subprocess.Popen(
            ["bash", "-c", _GUARD_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
            env=env,
            start_new_session=True,
        )
        ready = self._read_line()
        if ready.strip() != "READY":
            self._kill()
            raise RuntimeError(f"cap guard server failed to start: {ready!r}")

    def _kill(self) -> None:
        if self._proc.poll() is None:
            os.killpg(self._proc.pid, signal.SIGKILL)
        self._proc.wait(timeout=5)

    def _read_line(self, timeout: float = 30) -> str:
        """Fail the test unless a whole line arrives before the deadline."""
        assert self._proc.stdout is not None
        deadline = time.monotonic() + timeout
        fd = self._proc.stdout.fileno()
        pending = self._pending
        with selectors.PollSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while "\n" not in pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    self._kill()
                    raise RuntimeError("cap guard server timed out")
                data = os.read(fd, 65536)
                if not data:
                    self._kill()
                    raise RuntimeError("cap guard server closed its stdout")
                pending += data.decode()
        line, self._pending = pending.split("\n", 1)
        return line + "\n"

    def close(self) -> None:
        if self._proc.poll() is not None:
            return
        assert self._proc.stdin is not None
        self._proc.stdin.close()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._kill()
            raise

    def run(self, pct: str, *args: str, name: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        if self._proc.poll() is not None:
            raise RuntimeError(f"cap guard server exited {self._proc.returncode}")
        fields = _guard_fields(name, args, env)
        fields[1] = pct
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(("\x1f".join(fields) + "\n").encode())
        self._proc.stdin.flush()
        reply = self._read_line()
        if not reply:
            raise RuntimeError("cap guard server closed its stdout")
        rc_text, out_b64, err_b64 = reply.rstrip("\n").split("\x1f")
        return subprocess.CompletedProcess(
            [name, *args],
            int(rc_text),
            base64.b64decode(out_b64).decode(),
            base64.b64decode(err_b64).decode(),
        )


def _guard_fields(name: str, args: tuple[str, ...], env: dict[str, str]) -> list[str]:
    """The guard's inputs, from the same argv the launcher would have parsed."""
    mode = "interactive" if name == "start-claude.sh" else "driver"
    epic = "epics" if name == "start-claude-cto.sh" else ""
    model = ""
    saw_model = any(arg == "--model" or arg.startswith("--model=") for arg in args)
    if not saw_model and "LAUNCHER_MODEL" in env:
        model = env["LAUNCHER_MODEL"]
    override = env.get("LU_CLAUDE_CAP_OVERRIDE", "")
    forwarded: list[str] = []
    after_separator = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            after_separator = True
            index += 1
            continue
        if after_separator:
            forwarded.append(arg)
            index += 1
            continue
        if arg == "--epic":
            epic = args[index + 1]
            index += 2
            continue
        if arg.startswith("--epic="):
            epic = arg.split("=", 1)[1]
            index += 1
            continue
        if arg == "--model":
            model = args[index + 1]
            index += 2
            continue
        if arg.startswith("--model="):
            model = arg.split("=", 1)[1]
            index += 1
            continue
        if arg.startswith("-"):
            if mode == "driver" and epic and name != "start-claude-cto.sh":
                forwarded.append(arg)
                index += 1
                continue
            raise AssertionError(f"guard path cannot represent a parse refusal of {arg}")
        forwarded.append(arg)
        index += 1
    return [name, "", model, mode, epic, override, *forwarded]


def _launch(
    request: pytest.FixtureRequest,
    full_launcher: bool,
    pct: str,
    *args: str,
    name: str,
    env: dict[str, str] | None = None,
):
    if full_launcher:
        launch = request.getfixturevalue("launch_with_usage")
        return launch(pct, *args, name=name, env=env)
    server: _CapGuardServer = request.getfixturevalue("cap_guard_server")
    return server.run(pct, *args, name=name, env=env or {})


@pytest.fixture(scope="session")
def cap_guard_server(tmp_path_factory: pytest.TempPathFactory) -> _CapGuardServer:
    checkout = _build_view(tmp_path_factory.mktemp("cap-guard") / "checkout", {})
    server = _CapGuardServer(checkout)
    yield server
    server.close()


def _exec_line(stdout: str) -> str:
    return next(line for line in stdout.splitlines() if line.startswith("would exec "))


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("pct", ("0", "98.999", "unknown"))
def test_default_driver_launches_opus(pct, launch_with_usage) -> None:
    """#2643 defect class: the driver default is swapped for a retired model at launch."""
    result = launch_with_usage(pct, "--epic", "infra")
    assert result.returncode == 0, result.stderr
    command = shlex.split(_exec_line(result.stdout))
    assert command[command.index("--model") + 1] == "claude-opus-5-6"


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("model", ("opus", "claude-opus-5-5"))
@pytest.mark.parametrize("via_env", (False, True))
def test_explicit_interactive_opus_is_admitted_below_the_stop(model, via_env, launch_with_usage) -> None:
    """#2643 defect class: the launcher refuses the only everyday Claude model left after Sonnet's retirement."""
    args, env = ((), {"LAUNCHER_MODEL": model}) if via_env else (("--model", model), None)
    result = launch_with_usage("98.999", *args, name="start-claude.sh", env=env)
    assert result.returncode == 0, result.stderr
    command = shlex.split(_exec_line(result.stdout))
    assert command[command.index("--model") + 1] == ("claude-opus-5-6" if model == "opus" else model)
    stopped = launch_with_usage("99", *args, name="start-claude.sh", env=env)
    assert stopped.returncode == 7
    assert "stop at 99%" in stopped.stderr


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("name, lane", (("start-claude-driver.sh", "infra"), ("start-claude-driver.sh", "epics"),
                                        ("start-claude-cto.sh", "epics")))
@pytest.mark.parametrize("via_env", (False, True))
def test_explicit_driver_opus_is_admitted(name, lane, via_env, launch_with_usage) -> None:
    model = "claude-opus-5-6"
    result = launch_with_usage("98.999", "--epic", lane, *(() if via_env else ("--model", model)), name=name,
                               env={"LAUNCHER_MODEL": model} if via_env else None)
    assert result.returncode == 0, result.stderr
    command = shlex.split(_exec_line(result.stdout))
    assert command[command.index("--model") + 1] == model


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("name, lane", (("start-claude-driver.sh", "infra"), ("start-claude-cto.sh", "epics")))
@pytest.mark.parametrize("model", ("claude-opus-5-5", "claude-opus-5-5[1m]", "opus-5.5"))
@pytest.mark.parametrize("via_env", (False, True))
def test_the_previous_opus_never_drives_a_lane(name, lane, model, via_env, launch_with_usage) -> None:
    """#3160 defect class: a leftover pin starts a driver on the Opus that lost its seat."""
    result = launch_with_usage("0", "--epic", lane, *(() if via_env else ("--model", model)), name=name,
                               env={"LAUNCHER_MODEL": model} if via_env else None)
    assert result.returncode != 0
    assert "is not certified for the claude driver" in result.stderr
    assert "would exec" not in result.stdout


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("name", ("start-claude.sh", "start-claude-driver.sh", "start-claude-cto.sh"))
@pytest.mark.parametrize("model", ("sonnet", "claude-sonnet-5-6", "claude-sonnet-5-5", "Sonnet[1m]", "opusplan"))
@pytest.mark.parametrize("via_env", (False, True))
def test_sonnet_never_launches(name, model, via_env, launch_with_usage) -> None:
    """Defect class: a launcher alias or environment pin starts a session on Sonnet, retired or bounded-work only."""
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    result = launch_with_usage("0", *args, *(() if via_env else ("--model", model)), name=name,
                               env={"LAUNCHER_MODEL": model} if via_env else None)
    assert result.returncode == 2, result.stderr
    refusal = "is retired in the model catalog" if model == "claude-sonnet-5-5" else "MECHANICAL_TASK_REFUSED"
    assert refusal in result.stderr
    assert "would claim lease" not in result.stdout
    assert "would exec" not in result.stdout


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("name", ("start-claude.sh", "start-claude-driver.sh", "start-claude-cto.sh"))
def test_an_empty_model_flag_never_clears_the_opus_pin(name, launch_with_usage) -> None:
    """#2643 defect class: `--model=` drops the pin, so a resumed session runs on its saved Sonnet."""
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    result = launch_with_usage("0", *args, "--model=", "--", "--resume", name=name)
    assert result.returncode == 2, result.stderr
    assert "--model requires a nonempty value" in result.stderr
    assert "would exec" not in result.stdout


@pytest.mark.rules_core_absent
@pytest.mark.parametrize(
    ("model", "expected"),
    (
        ("claude-opus-5-6", "claude-opus-5-6"),
        ("claude-opus-5-6[1m]", "claude-opus-5-6[1m]"),
        ("opus", "claude-opus-5-6"),
        ("opus-5-6", "claude-opus-5-6"),
        ("opus-5.6", "claude-opus-5-6"),
        ("opus-5-6[1m]", "claude-opus-5-6[1m]"),
    ),
)
@pytest.mark.parametrize("flag", ("--model", "--model="))
def test_cto_epics_explicit_cli_opus_is_admitted(model, expected, flag, launch_with_usage) -> None:
    """#3160: an alias that already ends in [1m] got the suffix twice and was refused."""
    args = (flag, model) if flag == "--model" else (flag + model,)
    result = launch_with_usage("98.999", "--epic", "epics", *args, name="start-claude-cto.sh")
    assert result.returncode == 0, result.stderr
    command = shlex.split(_exec_line(result.stdout))
    assert command[command.index("--model") + 1] == expected
    assert "slot=claude-epics" in result.stdout








@pytest.mark.parametrize("pct", ("99", "100", "101"))
def test_cto_cli_opus_still_stops_at_weekly_cap(pct, request) -> None:
    # pct 99 is the CTO launcher's full-path weekly-stop sentinel.
    result = _launch(request, pct == "99", pct, "--model", "opus", name="start-claude-cto.sh")
    assert result.returncode == 7, result.stderr
    assert "stop at 99%" in result.stderr
    assert "would exec" not in result.stdout


@pytest.mark.parametrize("override", ("0", "1"))
def test_cto_default_opus_obeys_weekly_cap_and_override(override, launch_with_usage) -> None:
    result = launch_with_usage("99", name="start-claude-cto.sh", env={"LU_CLAUDE_CAP_OVERRIDE": override})
    assert result.returncode == (0 if override == "1" else 7), result.stderr
    if override == "1":
        assert "stop bypassed by operator override" in result.stderr
        assert "--model claude-opus-5-6 " in _exec_line(result.stdout)
    else:
        assert "stop at 99%" in result.stderr
        assert "would exec" not in result.stdout








@pytest.mark.parametrize(
    "forwarded",
    (
        ("--model", "opus"),
        ("-mopus",),
        ("--mo=opus",),
        ("--settings", '{"model":"opus"}'),
        ("--fallback-model=opus",),
    ),
)
def test_allowed_cto_opus_refuses_forwarded_model_selectors(forwarded, request) -> None:
    full = forwarded == ("--model", "opus")
    result = _launch(
        request,
        full,
        "0",
        "--model",
        "opus",
        "--",
        *forwarded,
        name="start-claude-cto.sh",
        env={"LU_CLAUDE_CAP_OVERRIDE": "1"},
    )
    assert result.returncode == 2, result.stderr
    assert "model selectors must use the launcher --model" in result.stderr
    assert "would exec" not in result.stdout


@pytest.mark.parametrize("name", ("start-claude.sh", "start-claude-driver.sh"))
@pytest.mark.parametrize("pct", ("99", "99.1", "100", "100.1", "101"))
@pytest.mark.parametrize("model", ((), ("--model", "fable"), ("--model", "haiku")))
def test_stop_threshold_refuses_every_claude_launch(name, pct, model, request) -> None:
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    # Haiku on the driver is refused at certification, before the guard.
    full = model == ("--model", "haiku") and name == "start-claude-driver.sh"
    full = full or (name, pct, model) in {
        ("start-claude.sh", "99", ()),
        ("start-claude-driver.sh", "99", ("--model", "fable")),
    }
    result = _launch(request, full, pct, *args, *model, name=name)
    if name == "start-claude-driver.sh" and model == ("--model", "haiku"):
        assert result.returncode == 4
        assert "not certified" in result.stderr
    else:
        assert result.returncode == 7
        assert "stop at 99%" in result.stderr
    assert "would exec" not in result.stdout
    assert "would claim lease" not in result.stdout





@pytest.mark.rules_core_absent
@pytest.mark.parametrize("name, model, launched", (("start-claude.sh", "fable", "claude-fable-5-1"),
                                                   ("start-claude.sh", "opus", "claude-opus-5-6"),
                                                   ("start-claude-driver.sh", "opus", "claude-opus-5-6")))
@pytest.mark.parametrize("pct", ("99", "100", "unknown"))
def test_operator_override_bypasses_only_the_stop(name, model, launched, pct, request) -> None:
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    result = _launch(request, True, pct, *args, "--model", model, name=name, env={"LU_CLAUDE_CAP_OVERRIDE": "1"})
    assert result.returncode == 0, result.stderr
    assert "stop bypassed by operator override" in result.stderr
    command = shlex.split(_exec_line(result.stdout))
    assert command[command.index("--model") + 1] == launched


@pytest.mark.parametrize(
    "variable, value",
    (
        ("LU_CLAUDE_STOP_PCT", "100"),
        ("LU_CLAUDE_STOP_PCT", "invalid"),
        ("LU_CLAUDE_OPUS_MAX_PCT", "100"),
        ("LU_CLAUDE_SONNET_STOP_PCT", "100"),
        ("LU_CLAUDE_OPUS_BLOCKED", "0"),
    ),
)
def test_environment_cannot_change_cap_policy(variable, value, launch_with_usage) -> None:
    stopped = launch_with_usage("99", "--epic", "infra", "--model", "opus", env={variable: value})
    assert stopped.returncode == 7
    assert "stop at 99%" in stopped.stderr


@pytest.mark.parametrize("override", ("0", "true", "yes", "2"))
def test_only_exact_operator_override_bypasses_cap(override, request) -> None:
    # override 0 is the full-path sentinel for "only the exact value bypasses".
    result = _launch(
        request,
        override == "0",
        "100",
        "--epic",
        "infra",
        "--model",
        "opus",
        name="start-claude-driver.sh",
        env={"LU_CLAUDE_CAP_OVERRIDE": override},
    )
    assert result.returncode == 7
    assert "stop at 99%" in result.stderr


def _mock_request(monkeypatch, response):
    request = Mock(return_value=response) if not isinstance(response, Exception) else Mock(side_effect=response)
    opener = Mock(open=request)
    builder = Mock(return_value=opener)
    monkeypatch.setattr(claude_weekly_used.urllib.request, "build_opener", builder)
    return request, builder


def test_weekly_reader_uses_environment_target(monkeypatch, capsys) -> None:
    monkeypatch.setenv("LU_MONITOR_LOOPBACK", "https://configured.invalid")
    monkeypatch.setenv("https_proxy", "https://untrusted.invalid")
    payload = {
        "generated_at": "2030-01-01T00:00:00Z",
        "agents": {"claude": {"codexbar": {"weekly_used_pct": 95}}},
    }
    request, builder = _mock_request(monkeypatch, io.BytesIO(json.dumps(payload).encode()))
    claude_weekly_used.main()
    request.assert_called_once_with("https://configured.invalid/api/state/routing-budget", timeout=4)
    proxy_handler, redirect_handler = builder.call_args.args
    assert proxy_handler.proxies == {}
    assert isinstance(redirect_handler, claude_weekly_used._NoRedirect)
    assert capsys.readouterr().out == "95\n"


@pytest.mark.parametrize(
    "base",
    (
        "",
        "file:synthetic",
        "https://",
        "https://user:" + "synthetic-pw" + "@synthetic.invalid",
        "https://synthetic.invalid/?token=secret",
        "https://synthetic.invalid/#fragment",
    ),
)
def test_weekly_reader_rejects_invalid_environment_target(base, monkeypatch, capsys) -> None:
    monkeypatch.setenv("LU_MONITOR_LOOPBACK", base)
    request, _ = _mock_request(monkeypatch, io.BytesIO(b"{}"))
    claude_weekly_used.main()
    request.assert_not_called()
    assert capsys.readouterr().out == "unknown\n"


@pytest.mark.parametrize("base", (None, " https://configured.invalid/ "))
def test_weekly_reader_default_and_normalized_target(base, monkeypatch, capsys) -> None:
    if base is None:
        monkeypatch.delenv("LU_MONITOR_LOOPBACK", raising=False)
    else:
        monkeypatch.setenv("LU_MONITOR_LOOPBACK", base)
    payload = {"generated_at": "2030-01-01T00:00:00Z", "agents": {"claude": {"codexbar": {"weekly_used_pct": 50}}}}
    request, _ = _mock_request(monkeypatch, io.BytesIO(json.dumps(payload).encode()))
    claude_weekly_used.main()
    target = "http://127.0.0.1:8765" if base is None else "https://configured.invalid"
    request.assert_called_once_with(target + "/api/state/routing-budget", timeout=4)
    assert capsys.readouterr().out == "50\n"


def test_weekly_reader_refuses_redirects() -> None:
    with pytest.raises(ValueError, match="redirect refused"):
        claude_weekly_used._NoRedirect().redirect_request(None, None, 302, "", {}, "https://untrusted.invalid")


@pytest.mark.parametrize(
    "pct, expected",
    ((0, "0"), (1e-05, "0.00001"), (98.5, "98.5"), (99, "99"), (100, "100"), (100.1, "100"), (250, "100")),
)
def test_weekly_reader_prints_plain_decimal_and_clamps_overshoot(pct, expected, monkeypatch, capsys) -> None:
    payload = {"generated_at": "2030-01-01T00:00:00Z", "agents": {"claude": {"codexbar": {"weekly_used_pct": pct}}}}
    _mock_request(monkeypatch, io.BytesIO(json.dumps(payload).encode()))
    claude_weekly_used.main()
    assert capsys.readouterr().out == expected + "\n"
    # A release script must not depend on the package installed in its interpreter.
    code = """import io, json, runpy, sys
from datetime import UTC, datetime
namespace = runpy.run_path(sys.argv[1])
state = namespace["main"].__globals__
payload = json.loads(sys.argv[2])
payload["generated_at"] = datetime.now(UTC).isoformat()
class Opener:
    def open(self, *args, **kwargs):
        return io.BytesIO(json.dumps(payload).encode())
state["launch_account"] = lambda: state["DEFAULT_ACCOUNT"]
state["urllib"].request.build_opener = lambda *args: Opener()
namespace["main"]()
"""
    isolated = subprocess.run(
        [sys.executable, "-I", "-S", "-c", code, str(machinery_path("lib/claude_weekly_used.py")), json.dumps(payload)],
        capture_output=True, text=True, timeout=10,
    )
    assert isolated.returncode == 0, isolated.stderr
    assert isolated.stdout == expected + "\n"


@pytest.mark.parametrize("pct", (None, True, -1, -0.5, "0", float("nan"), float("inf")))
def test_weekly_reader_rejects_invalid_percentages(pct, monkeypatch, capsys) -> None:
    payload = {"generated_at": "2030-01-01T00:00:00Z", "agents": {"claude": {"codexbar": {"weekly_used_pct": pct}}}}
    _mock_request(monkeypatch, io.BytesIO(json.dumps(payload).encode()))
    claude_weekly_used.main()
    assert capsys.readouterr().out == "unknown\n"


@pytest.mark.parametrize("pct", (85, 95))
def test_weekly_reader_ignores_environment_override(
    pct: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LU_CLAUDE_WEEKLY_USED_PCT_OVERRIDE", "0")
    payload = {
        "generated_at": "2030-01-01T00:00:00Z",
        "agents": {"claude": {"codexbar": {"weekly_used_pct": pct}}},
    }
    urlopen, _ = _mock_request(monkeypatch, io.BytesIO(json.dumps(payload).encode()))

    claude_weekly_used.main()

    urlopen.assert_called_once()
    assert capsys.readouterr().out == f"{pct}\n"


@pytest.mark.parametrize(
    ("other_provider_stale", "agent_stale", "bar_stale", "expected"),
    (
        (True, False, False, "95"),
        (True, True, False, "unknown"),
        (True, False, True, "unknown"),
        (False, True, False, "unknown"),
        (False, False, True, "unknown"),
        (False, False, False, "95"),
    ),
)
def test_weekly_reader_checks_claude_freshness(
    other_provider_stale: bool,
    agent_stale: bool,
    bar_stale: bool,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "generated_at": "2030-01-01T00:00:00Z",
        "diagnostics": {"stale": other_provider_stale, "data_age_s": 1800},
        "agents": {
            "codex": {"codexbar": {"stale": other_provider_stale}},
            "claude": {
                "stale": agent_stale,
                "codexbar": {"stale": bar_stale, "weekly_used_pct": 95},
            },
        },
    }
    urlopen, _ = _mock_request(monkeypatch, io.BytesIO(json.dumps(payload).encode()))

    claude_weekly_used.main()

    urlopen.assert_called_once()
    assert capsys.readouterr().out == f"{expected}\n"


@pytest.mark.parametrize(
    ("generated_at", "expected"),
    (
        ("2029-12-31T23:45:00Z", "95"),
        ("2029-12-31T23:44:59Z", "unknown"),
        ("2030-01-01T00:00:01Z", "95"),
        ("2030-01-01T00:01:00Z", "95"),
        ("2030-01-01T00:01:01Z", "unknown"),
        ("2030-01-01T00:00:00", "unknown"),
        ("invalid", "unknown"),
        (None, "unknown"),
    ),
)
def test_weekly_reader_rejects_untrusted_response_age(
    generated_at: str | None,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "diagnostics": {"stale": False},
        "agents": {"claude": {"codexbar": {"stale": False, "weekly_used_pct": 95}}},
    }
    if generated_at is not None:
        payload["generated_at"] = generated_at
    _mock_request(monkeypatch, io.BytesIO(json.dumps(payload).encode()))

    claude_weekly_used.main()

    assert capsys.readouterr().out == f"{expected}\n"


# --- #10630: the stop reads the meter of the account the launch runs as ---------------------


def _account_row(left: object, *, status: str = "ok", stale: bool = False) -> dict:
    window = {"left_pct": left, "resets_at": None}
    return {"session5h": dict(window, left_pct=100.0), "weekly": window, "status": status, "stale": stale}


def _accounts_payload(b_row: dict | None, *, a_used: float = 99.5) -> dict:
    return {
        "generated_at": "2030-01-01T00:00:00Z",
        "agents": {"claude": {"codexbar": {"stale": False, "weekly_used_pct": a_used}}},
        "claude_accounts": {} if b_row is None else {"claude:b": b_row},
    }


def _launch_as(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str, *, mode: int = 0o600) -> Path:
    """A home with a default login, account b bound to ``selected``, and ``CLAUDE_CONFIG_DIR`` set to ``directory``."""
    home, selected = tmp_path / "home", tmp_path / "selected"
    (home / ".claude").mkdir(parents=True)
    selected.mkdir()
    bindings = tmp_path / "claude_accounts.json"
    bindings.write_text(
        json.dumps({"schema_version": 1, "accounts": {"b": {"config_dir": str(selected), "account_uuid": "x"}}})
    )
    bindings.chmod(mode)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(bindings))
    target = {"default": home / ".claude", "bound": selected, "unbound": tmp_path / "other"}[directory]
    target.mkdir(exist_ok=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(target))
    return target


@pytest.mark.parametrize(
    ("directory", "b_row", "expected"),
    (
        # The host's default login directory is account a: the lane row's 99.5%.
        ("default", _account_row(88.0), "99.5"),
        # A login directory the bindings name is that account: b has 12% used, not a's 99.5%.
        ("bound", _account_row(88.0), "12"),
        ("bound", _account_row(0.0), "100"),
        ("bound", _account_row(88.0, status="stale", stale=True), "unknown"),
        ("bound", _account_row(88.0, status="unknown"), "unknown"),
        ("bound", _account_row(None), "unknown"),
        ("bound", _account_row(101.0), "unknown"),
        ("bound", None, "unknown"),
    ),
)
def test_weekly_reader_reads_the_launch_accounts_meter(
    directory, b_row, expected, tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _launch_as(tmp_path, monkeypatch, directory)
    _mock_request(monkeypatch, io.BytesIO(json.dumps(_accounts_payload(b_row)).encode()))

    claude_weekly_used.main()

    assert capsys.readouterr().out == f"{expected}\n"


@pytest.mark.parametrize(("directory", "mode"), (("unbound", 0o600), ("bound", 0o640), ("bound", 0o602)))
def test_weekly_reader_cannot_name_an_unbound_launch_account(
    directory, mode, tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A login directory no private binding names is never judged on another account's meter."""
    _launch_as(tmp_path, monkeypatch, directory, mode=mode)
    request, _ = _mock_request(monkeypatch, io.BytesIO(json.dumps(_accounts_payload(_account_row(88.0))).encode()))

    claude_weekly_used.main()

    request.assert_not_called()
    assert capsys.readouterr().out == "unknown\n"


def test_fresh_claude_usage_blocks_launch_when_other_provider_is_stale(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    payload = {
        "generated_at": "2030-01-01T00:00:00Z",
        "diagnostics": {"stale": True, "data_age_s": 1800},
        "agents": {
            "claude": {"codexbar": {"stale": False, "weekly_used_pct": 99}},
            "codex": {"codexbar": {"stale": True}},
        },
    }
    _mock_request(monkeypatch, io.BytesIO(json.dumps(payload).encode()))
    claude_weekly_used.main()
    usage = capsys.readouterr().out.strip()
    assert usage == "99"

    result = _launch(request, False, usage, "--epic", "infra", name="start-claude-driver.sh")

    assert result.returncode == 7
    assert "No Claude launch until the weekly reset" in result.stderr
    assert "would exec" not in result.stdout


def test_weekly_reader_override_cannot_hide_request_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LU_CLAUDE_WEEKLY_USED_PCT_OVERRIDE", "0")
    urlopen, _ = _mock_request(monkeypatch, OSError("unavailable"))

    claude_weekly_used.main()

    urlopen.assert_called_once()
    assert capsys.readouterr().out == "unknown\n"


@pytest.mark.parametrize("name", ("start-claude.sh", "start-claude-driver.sh"))
@pytest.mark.parametrize("pct", ("50", "85", "unknown"))
@pytest.mark.parametrize(
    "forwarded",
    (
        ("--model", "opus"),
        ("--model=opus",),
        ("--model=",),
        ("--model",),
        ("-m", "opus"),
        ("-mopus",),
        ("-m=opus",),
        ("-m",),
        ("--m", "opus"),
        ("--m=opus",),
        ("--mo", "opus"),
        ("--mo=opus",),
        ("--mod", "opus"),
        ("--mod=opus",),
        ("--mode", "opus"),
        ("--mode=opus",),
    ),
)
def test_claude_refuses_forwarded_model_selectors(
    name: str, pct: str, forwarded: tuple[str, ...], request: pytest.FixtureRequest
) -> None:
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    full = name == "start-claude.sh" and pct == "50" and forwarded == ("--model", "opus")
    result = _launch(
        request, full, pct, *args, "--", *forwarded, name=name, env={"LU_CLAUDE_CAP_OVERRIDE": "1"}
    )
    assert result.returncode == 2, result.stderr
    assert "model selectors must use the launcher --model" in result.stderr
    assert "would exec" not in result.stdout


@pytest.mark.parametrize("forwarded", (("-m", "opus"), ("--mod", "opus"), ("--mod=opus",)))
@pytest.mark.parametrize("separator", ((), ("--",)))
@pytest.mark.parametrize("model", ((), ("--model", "fable")))
def test_driver_rejects_forwarded_selectors_before_percentage_check(
    forwarded: tuple[str, ...],
    separator: tuple[str, ...],
    model: tuple[str, ...],
    request: pytest.FixtureRequest,
) -> None:
    full = forwarded == ("-m", "opus") and separator == () and model == ()
    result = _launch(
        request, full, "85", "--epic", "infra", *model, *separator, *forwarded, name="start-claude-driver.sh"
    )
    assert result.returncode == 2, result.stderr
    assert "model selectors must use the launcher --model" in result.stderr
    assert "would exec" not in result.stdout


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("name", ("start-claude.sh", "start-claude-driver.sh"))
@pytest.mark.parametrize("pct", ("unknown", "", "nan", "inf", "-1", "1e-05", "0\n95"))
@pytest.mark.parametrize("model", ((), ("--model", "fable")))
def test_unknown_or_invalid_usage_warns_and_allows_launch(name, pct, model, launch_with_usage) -> None:
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    result = launch_with_usage(pct, *args, *model, name=name)
    assert result.returncode == 0, result.stderr
    assert "warning: Claude weekly usage unknown or invalid" in result.stderr
    assert "would exec" in result.stdout
    # Unknown usage never changes the model: only a defaulted launch runs Opus.
    assert ("claude-opus" in _exec_line(result.stdout)) == (not model)


@pytest.mark.rules_core_absent
def test_claude_still_forwards_other_provider_arguments(launch_with_usage) -> None:
    result = launch_with_usage("85", "--epic", "infra", "--", "--verbose", "synthetic prompt")
    assert result.returncode == 0, result.stderr
    command = _exec_line(result.stdout)
    assert "--model claude-opus-5-6" in command
    assert "--verbose" in command
    assert "synthetic" in command


@pytest.mark.rules_core_absent
@pytest.mark.parametrize(
    ("forwarded", "attached"),
    (
        (("--permission-mode", "auto"), True),
        (("--permission-mode=auto",), True),
        (("--permission-mode", "plan"), False),
        (("--dangerously-skip-permissions",), False),
    ),
)
def test_only_a_lane_in_auto_mode_gets_the_lane_settings(forwarded, attached, launch_with_usage, tmp_path) -> None:
    """Without them the lane waits at a question; with them another lane would lose its own mode."""
    argv = tmp_path / "argv"
    result = launch_with_usage(
        "50", "--epic", "infra", "lane prompt", "--", *forwarded, env={"LAUNCHER_DRY_RUN_ARGV_FILE": str(argv)}
    )
    assert result.returncode == 0, result.stderr
    command = argv.read_text(encoding="utf-8").split("\0")
    assert command.count("--settings") == int(attached)
    assert set(forwarded) <= set(command)
    if attached:
        settings = json.loads(command[command.index("--settings") + 1])
        assert settings["permissions"] == {"denyInsteadOfPrompting": True}
        assert settings.keys() == {"permissions", "autoMode"} and settings["autoMode"].keys() == {"allow"}
        # Without "$defaults" the list would replace Claude Code's own exceptions.
        assert settings["autoMode"]["allow"][0] == "$defaults" and len(settings["autoMode"]["allow"]) == 2


@pytest.mark.parametrize("name", ("start-claude.sh", "start-claude-driver.sh"))
@pytest.mark.parametrize("model", ((), ("--model", "fable")))
@pytest.mark.parametrize("separator", ((), ("--",)))
@pytest.mark.parametrize("override", ("0", "1"))
@pytest.mark.parametrize(
    "forwarded",
    (
        ("--settings", '{"model":"opus"}'),
        ('--settings={"model":"opus"}',),
        ("--settings", "synthetic-settings.json"),
        ("--settings",),
        ("--settings=",),
        ("--settings", "invalid"),
        ("--set", '{"model":"opus"}'),
        ('--set={"model":"opus"}',),
        ("--fallback-model", "opus"),
        ("--fallback-model=opus",),
        ("--fallback-model", "claude-opus-5-5[1m]"),
        ("--fallback-model",),
        ("--fallback-model=",),
        ("--fallback-m", "opus"),
        ("--fallback-m=opus",),
    ),
)
def test_claude_refuses_unvalidated_configuration_models(
    name: str,
    model: tuple[str, ...],
    separator: tuple[str, ...],
    override: str,
    forwarded: tuple[str, ...],
    request: pytest.FixtureRequest,
) -> None:
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    # No separator on the interactive launcher is a parse error, not the guard.
    full = name == "start-claude.sh" and separator == ()
    full = full or (
        name == "start-claude-driver.sh"
        and separator == ()
        and model == ()
        and override == "0"
        and forwarded == ("--settings", '{"model":"opus"}')
    )
    result = _launch(
        request,
        full,
        "85",
        *args,
        *model,
        *separator,
        *forwarded,
        name=name,
        env={"LU_CLAUDE_CAP_OVERRIDE": override},
    )
    assert result.returncode == 2, result.stderr
    if name == "start-claude.sh" and not separator:
        assert "unknown launcher flag" in result.stderr
    else:
        assert "model selectors must use the launcher --model" in result.stderr
    assert "would exec" not in result.stdout
    assert "would enter" not in result.stdout
    assert "would claim lease" not in result.stdout


def test_driver_cap_documentation_matches_enforced_policy() -> None:
    result = run_launcher("start-claude-driver.sh", "--help")
    assert result.returncode == 0


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("name", ("start-claude.sh", "start-claude-driver.sh"))
@pytest.mark.parametrize("forwarded", (("-max-tokens", "100"), ("-max-tokens=100",)))
def test_unrelated_short_provider_flag_is_forwarded(name, forwarded, launch_with_usage) -> None:
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    result = launch_with_usage("50", *args, "--", *forwarded, name=name)
    assert result.returncode == 0, result.stderr
    command = shlex.split(_exec_line(result.stdout))
    assert all(arg in command for arg in forwarded)


@pytest.mark.rules_core_absent
@pytest.mark.parametrize("name", ("start-claude.sh", "start-claude-driver.sh"))
def test_real_reader_unavailable_warns_without_disclosing_target(name, tmp_path) -> None:
    checkout = _build_view(
        tmp_path / "checkout",
        {
            ("lu_machinery", "lib", "rules_core.sh"): _LOADER_STUB.format(real=machinery_path('lib/rules_core.sh')),
        },
    )
    args = ("--epic", "infra") if name == "start-claude-driver.sh" else ()
    unreachable = "http://127.0.0.1:1"
    result = run_launcher(
        name,
        *args,
        "--model",
        "fable",
        root=checkout,
        env={"LU_MONITOR_LOOPBACK": unreachable, "LU_CLAUDE_CAP_OVERRIDE": "0"},
    )
    assert result.returncode == 0, result.stderr
    assert "warning: Claude weekly usage unknown or invalid" in result.stderr
    assert "claude-fable-5-1" in _exec_line(result.stdout)
    assert unreachable not in result.stdout + result.stderr

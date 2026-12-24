"""The combined Bash guard process decides exactly like the separate guard processes it replaces."""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lu_machinery.agent_runtime import agy_hook_config as config
from lu_machinery.agent_runtime import guard_runner
from lu_machinery.common.repo_root import machinery_path
from tests.host_context.conftest import host_layout as host_layout

HOOKS = machinery_path("agents_extensions/shared/hooks")
SHIMS = machinery_path("agent_runtime/shims")
NAMES = [name for name, _ in config.CLAUDE_BASH_GUARDS]

# (expected refusing guard or None, command). Every guard has a refusal and a near miss.
CASES = [
    ("enforce-venv.sh", "python3 -c 'print(1)'"),
    ("enforce-venv.sh", "true\npython script.py"),
    (None, "-e python3 x"),
    ("enforce-venv.sh", "pyth\0on3 x"),
    (None, "python3-config --help"),
    ("guard-branch-switch-in-main", "git checkout -b topic"),
    ("guard-primary-checkout-write", "bash -c 'git checkout -b topic'"),
    (None, "git commit -m 'git checkout -b topic'"),
    ("guard-admin-merge", "gh pr merge 1 --admin"),
    (None, "echo 'gh pr merge 1 --admin'"),
    ("guard-pr-merge", "gh pr merge 1 --auto"),
    ("guard-pr-merge", "echo 1 | xargs gh pr merge"),
    (None, "gh pr view 1"),
    ("guard-secret-print", "printenv"),
    ("guard-secret-print", "cat .env"),
    (None, "git status"),
    ("guard-primary-checkout-write", "echo x > notes.txt"),
    ("guard-primary-checkout-write", "sed -i s/a/b/ notes.txt"),
    (None, "echo x > /dev/null"),
    # Two guards refuse: the first in order speaks.
    ("guard-branch-switch-in-main", "git checkout -b topic && printenv > notes.txt"),
    (None, ""),
]
RAW_PAYLOADS = [b"", b"{", b"[]", b'"text"', b'{"tool_name":"Bash"}', b'{"tool_name":"Bash","tool_input":[]}',
                b'{"tool_name":"Bash","tool_input":{"command":7}}', b"\xff\xfe", b"[" * 5000,
                b'{"tool_name":"Bash","tool_input":{"command":"echo \\ud800"}}']


@pytest.fixture
def launch(host_layout, tmp_path):
    product = Path(host_layout.data["repos"]["public"])
    env = {**host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "LU_PYTHON": str(host_layout.python)}

    def one(name: str, raw: bytes, path: str) -> tuple[int, str, str]:
        command = shlex.quote(str(HOOKS / name)) if name == "enforce-venv.sh" else config.native_hook_command(
            name, python=host_layout.python)
        roots = {"LU_PRIMARY_REPO_ROOT": host_layout.data["repos"]["machinery"]} if name == "enforce-venv.sh" else {}
        done = subprocess.run(["/bin/bash", "-c", command], input=raw, capture_output=True, check=False,
                              cwd=product, env={**env, **roots, "PATH": path}, timeout=120)
        return done.returncode, done.stdout.decode(), done.stderr.decode()

    def both(raw: bytes, path: str = os.defpath):
        modes = ["enforce-venv.sh", *config.CLAUDE_GUARD_MODES, "claude-audit-hook", config.CLAUDE_BASH_MODE]
        with ThreadPoolExecutor(len(modes)) as pool:
            *old, new = pool.map(lambda mode: one(mode, raw, path), modes)
        return dict(zip(NAMES, old, strict=True)), new

    return both


def payload(command: str) -> bytes:
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "parity",
                       "tool_use_id": "call", "tool_input": {"command": command}}).encode()


def text(stderr: str) -> str:
    """A crash names its error; the frames above it differ between the two entries by design."""
    return stderr.splitlines()[-1] if stderr.startswith("Traceback") else stderr


def assert_parity(old, new):
    refusing = [name for name in NAMES if old[name][0]]
    if refusing:
        assert (new[0], new[1], text(new[2])) == (2, "", text(old[refusing[0]][2]))
    else:
        assert new[:2] == (0, "".join(result[1] for result in old.values()))
    return refusing[0] if refusing else None


def test_the_combined_list_is_every_separate_guard():
    """Defect class: a guard left out of the combined process."""
    assert [*(mode.removeprefix("claude-") for mode in config.CLAUDE_GUARD_MODES)] == NAMES[1:-1]
    assert (NAMES[0], NAMES[-1]) == ("enforce-venv.sh", "audit-primary-checkout-dirt")


@pytest.mark.parametrize(("guard", "command"), CASES)
def test_combined_process_decides_like_the_separate_guards(launch, guard, command):
    """Defect class: a guard's decision or text changing because guards share one process."""
    assert assert_parity(*launch(payload(command))) == guard


@pytest.mark.parametrize("raw", RAW_PAYLOADS)
def test_unusual_payloads_keep_their_decision(launch, raw):
    """Defect class: a malformed event passing the combined process but not the separate guards."""
    assert_parity(*launch(raw))


def test_an_earlier_guards_path_change_does_not_reach_the_publishing_guard(launch):
    """Defect class: the primary-write guard's PATH edit making the publishing guard rewrite a covered command."""
    old, new = launch(payload("gh pr view 1"), f"{SHIMS}:{os.defpath}")
    assert_parity(old, new)
    assert new[1] == ""


@pytest.fixture
def scripted(tmp_path, monkeypatch):
    """Run throwaway guards by name through the real runner."""
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.setattr(guard_runner, "GUARD_PACKAGE", "scripted_guards")
    package = tmp_path / "scripted_guards"
    package.mkdir()

    def run(*bodies: str | None) -> int:
        names = []
        for index, body in enumerate(bodies):
            names.append((f"g{index}", 5))
            if body is not None:
                (package / f"g{index}.py").write_text(body)
        return guard_runner.run_guards(names, b"{}")

    return run


@pytest.mark.parametrize(("body", "message"), [
    ("raise RuntimeError('boom')", "RuntimeError: boom"),
    ("raise KeyboardInterrupt", "KeyboardInterrupt"),
    ("def broken(:", "SyntaxError"),
    ("import sys; sys.exit(1)", "guard g1 failed without a message"),
    ("import sys; sys.exit('own words')", "own words"),
    (None, "guard g1 is not installed"),
    ("print('{}')", "guard g1 wrote a second hook answer"),
])
def test_a_guard_that_does_not_pass_cleanly_refuses(scripted, capsys, body, message):
    """Defect class: a crashed, missing or conflicting guard letting the call through."""
    assert scripted("print('{}')", body, "raise SystemExit('later guard ran')") == 2
    captured = capsys.readouterr()
    assert message in captured.err and "later guard ran" not in captured.err
    assert captured.out == ""


def test_each_guard_gets_the_event_and_a_clean_process(scripted, capsys):
    """Defect class: one guard's environment, arguments or consumed stdin reaching the next."""
    check = ("import os, sys\n"
             "assert sys.stdin.read() == '{}' and 'LEAK' not in os.environ and '/leak' not in sys.path\n"
             "assert os.getcwd() != '/' and len(sys.argv) == 1\n"
             "os.environ['LEAK'] = '1'; sys.path.append('/leak'); sys.argv.append('x'); os.chdir('/')\n")
    assert scripted(check, check) == 0, capsys.readouterr().err


def test_an_overdue_guard_refuses_even_when_it_catches_everything(tmp_path):
    """Defect class: a hung guard swallowing its deadline and passing the call."""
    (tmp_path / "slow_guards").mkdir()
    (tmp_path / "slow_guards/hang.py").write_text(
        "import threading\ntry:\n    threading.Event().wait(60)\nexcept BaseException:\n    pass\n")
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "from lu_machinery.agent_runtime import guard_runner as r\n"
            "r.GUARD_PACKAGE = 'slow_guards'; sys.exit(r.run_guards([('hang', 0.2)], b'{}'))")
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True,
                          check=False, timeout=30, cwd=Path(guard_runner.__file__).parents[2])
    assert (done.returncode, done.stderr) == (2, "BLOCKED: guard hang exceeded 0.2s; refusing the call.\n")


def test_an_overdue_audit_lets_the_call_run_and_keeps_the_guards_answer(tmp_path):
    """Defect class: a look that prevents nothing refusing a call on a busy server, or losing a guard's answer."""
    (tmp_path / "slow_guards").mkdir()
    (tmp_path / "slow_guards/first.py").write_text("import sys; print('{}'); print('note', file=sys.stderr)\n")
    (tmp_path / f"slow_guards/{guard_runner.AUDIT}.py").write_text("import threading\nthreading.Event().wait(60)\n")
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "from lu_machinery.agent_runtime import guard_runner as r\n"
            "r.GUARD_PACKAGE = 'slow_guards'; sys.exit(r.run_guards([('first', 5), (r.AUDIT, 0.2)], b'{}'))")
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True,
                          check=False, timeout=30, cwd=Path(guard_runner.__file__).parents[2])
    assert (done.returncode, done.stdout, done.stderr) == (0, "{}\n", "note\n")


# (denying guard or None, event). When both deny, the secret guard speaks.
AGY_CASES = [
    (None, {"name": "run_command", "args": {"CommandLine": "git status"}}),
    ("guard-secret-print", {"name": "run_command", "args": {"CommandLine": "printenv"}}),
    ("guard-secret-print", {"name": "run_command", "args": {"CommandLine": "printenv; echo x > notes.txt"}}),
    ("guard-primary-checkout-write", {"name": "run_command", "args": {"CommandLine": "echo x > notes.txt"}}),
    ("guard-secret-print", {"name": "run_command", "args": {}}),
    ("guard-secret-print", {"name": "run_command", "args": {"CommandLine": 7}}),
    ("guard-secret-print", {"name": "", "args": {}}),
    ("guard-primary-checkout-write", {"name": "write_file", "args": {"Path": "notes.txt"}}),
    (None, {"name": "write_file", "args": {"Path": "/dev/null"}}),
]


@pytest.mark.parametrize(("denying", "call"), AGY_CASES)
def test_agy_shell_entry_decides_like_its_two_guards(host_layout, tmp_path, denying, call):
    """Defect class: an AGY call passing a guard that its own process denied, or two answers for one event."""
    product = host_layout.data["repos"]["public"]
    env = {**host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "LU_PYTHON": str(host_layout.python),
           "LU_PRODUCT_ROOT": product, "LU_PRIMARY_REPO_ROOT": host_layout.data["repos"]["machinery"],
           "LEARN_UK_SECRETS_OK": "1"}
    python, raw = str(host_layout.python), json.dumps({"toolCall": call, "cwd": product}).encode()
    modes = [config.AGY_BASH_MODE, config.GUARD_MODE, config.PRIMARY_GUARD_MODE]
    commands = [
        [python, "-I", "-m", "lu_machinery.agent_runtime.secret_print_hook", "--harness", "agy"],
        [python, "-I", str(HOOKS / "guard-primary-checkout-write.py")],
        *(["/bin/bash", "-c", config.native_hook_command(mode, python=host_layout.python)] for mode in modes),
    ]
    with ThreadPoolExecutor(len(commands)) as pool:
        secret, primary, combined, secret_entry, primary_entry = pool.map(lambda argv: subprocess.run(
            argv, input=raw, capture_output=True, check=False, cwd=product, env=env, timeout=120), commands)
    assert secret_entry.stdout == secret.stdout and primary_entry.stdout == primary.stdout
    denied = [done.stdout for done in (secret, primary) if b'"deny"' in done.stdout]
    assert (combined.returncode, combined.stdout) == (0, denied[0] if denied else secret.stdout), combined.stderr
    assert (json.loads(combined.stdout)["decision"] == "deny") == bool(denied) == bool(denying)
    assert (denying or "") in json.loads(combined.stdout).get("reason", "") or call["name"] == ""


@pytest.mark.parametrize("failing", ["guard-secret-print", "guard-primary-checkout-write"])
def test_agy_guard_that_crashes_denies(host_layout, monkeypatch, capsys, failing):
    """Defect class: a crashed AGY guard leaving no decision, which AGY reads as its normal permission flow."""
    real = guard_runner.run_guard

    def crash(name, raw, seconds):
        if name == failing:
            raise guard_runner.GuardFailure("boom")
        return real(name, raw, seconds) if name == "guard-secret-print" else (0, "", "")

    monkeypatch.setattr(guard_runner, "run_guard", crash)
    monkeypatch.setattr(config, "run_guard", crash)
    monkeypatch.setattr(config, "hook_environment", lambda context: {})
    raw = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    assert config._run_agy_guards(config.AGY_BASH_MODE, None) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "deny"


SECRET_OVERDUE = "BLOCKED by guard-secret-print (#M-5): shared guard deadline exceeded.\n"
HOOK_OVERDUE = "HOOK-BOOTSTRAP-FAILED: [hook_timeout] installed guard exceeded its time limit"


@pytest.mark.parametrize(("mode", "hanging", "reason"), [
    (config.AGY_BASH_MODE, "stdin", HOOK_OVERDUE),
    (config.GUARD_MODE, "stdin", HOOK_OVERDUE),
    (config.PRIMARY_GUARD_MODE, "stdin", HOOK_OVERDUE),
    (config.AGY_BASH_MODE, "validation", HOOK_OVERDUE),
    (config.AGY_BASH_MODE, "guard-secret-print", SECRET_OVERDUE),
    (config.GUARD_MODE, "guard-secret-print", SECRET_OVERDUE),
    (config.AGY_BASH_MODE, "guard-primary-checkout-write", HOOK_OVERDUE),
    (config.PRIMARY_GUARD_MODE, "guard-primary-checkout-write", HOOK_OVERDUE),
])
def test_agy_deadline_denies_with_its_own_reason(host_layout, tmp_path, mode, hanging, reason):
    """Defect class: a stalled event, validation or guard leaving no decision, or one that names a wrong cause."""
    entry = tmp_path / "entry.py"  # The real entry with a shorter deadline and one guard that never ends.
    entry.write_text(
        "import runpy, sys, threading\n"
        "from lu_machinery.agent_runtime import agy_hook_config as config\n"
        f"config.AGY_PROVIDER_SECONDS[{mode!r}] = {config.AGY_ANSWER_MARGIN + 2}\n"
        "real = runpy.run_module\n"
        "def run(module, **options):\n"
        f"    while module.endswith({hanging!r}):\n"
        "        try:\n            threading.Event().wait(60)\n"
        "        except BaseException:\n            pass\n"
        "    return real(module, **options)\n"
        "runpy.run_module = run\n"
        f"if {hanging!r} == 'validation':\n"
        "    config.load_hook_context = lambda cwd: threading.Event().wait(60)\n"
        "raise SystemExit(config.main(sys.argv[-2:]))\n")
    python = tmp_path / "python"
    python.write_text(f'#!/bin/bash\nexec {shlex.quote(str(host_layout.python))} -I {shlex.quote(str(entry))} "$@"\n')
    python.chmod(0o700)
    event = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}).encode()
    process = subprocess.Popen(
        ["/bin/bash", "-c", config.native_hook_command(mode, python=python)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=host_layout.data["repos"]["public"],
        env={**host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "LU_PYTHON": str(host_layout.python)})
    try:
        process.stdin.write(event)
        process.stdin.flush()
        if hanging != "stdin":
            process.stdin.close()
        assert process.wait(timeout=60) == 0
        assert json.loads(process.stdout.read()) == {"decision": "deny", "reason": reason}, process.stderr.read()
    finally:
        process.kill()
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()


SOURCE = f"import sys, threading\nsys.path.insert(0, {str(Path(config.__file__).parents[2])!r})\n"
# What an interpreter does with its -c argument.
RUN_ENTRY = "at = sys.argv.index('-c')\ncode = sys.argv[at + 1]\ndel sys.argv[:at], sys.argv[1]\nexec(code)\n"


NOT_RUN = "HOOK-BOOTSTRAP-FAILED: [hook_exec_failed] machinery interpreter could not run the hook"


def re_enter(tmp_path, admitted_code, mode, wait=0.0):
    """Run the registered command with a worker binding whose admitted interpreter runs ``admitted_code``."""
    entry, admitted = tmp_path / "entry", tmp_path / "admitted"
    admitted.write_text(f"#!{sys.executable} -I\n{SOURCE}{admitted_code}")
    entry.write_text(f"#!{sys.executable} -I\n{SOURCE}"
                     "import os\nfrom lu_machinery.agent_runtime import agy_hook_config as config\n"
                     "def bind():\n"
                     f"    threading.Event().wait({wait})\n"  # The host check that a slow server delays.
                     f"    return {{**os.environ, 'LU_PYTHON': {str(admitted)!r}}}\n"
                     "config.worker_hook_environment = bind\n"
                     "config.run_native_hook(sys.argv[-1])\n")
    for script in (entry, admitted):
        script.chmod(0o700)
    return subprocess.run(["/bin/bash", "-c", config.native_hook_command(mode, python=entry)],
                          capture_output=True, text=True, check=False, timeout=60)


def test_agy_re_entry_leaves_the_admitted_release_its_own_limit(tmp_path):
    """Defect class: an alarm that survives exec ending an older release's hook while its guard still runs."""
    older = ("import signal, types\n"
             "hook = types.ModuleType('agy_hook_config')\n"
             "hook.main = lambda: print(starting > 0, signal.getitimer(signal.ITIMER_REAL)[0])\n"
             "runtime = types.ModuleType('lu_machinery.agent_runtime')\n"
             "runtime.agy_hook_config = sys.modules['lu_machinery.agent_runtime.agy_hook_config'] = hook\n"
             "sys.modules['lu_machinery.agent_runtime'] = runtime\n"
             "starting = signal.getitimer(signal.ITIMER_REAL)[0]\n" + RUN_ENTRY)
    done = re_enter(tmp_path, older, config.GUARD_MODE)
    assert done.stdout == "True 0.0\n", done.stderr


@pytest.mark.parametrize(("stalled", "reason"), [
    ("from lu_machinery.agent_runtime import agy_hook_config as config\n"
     "config.worker_hook_environment = lambda: threading.Event().wait(60)\n" + RUN_ENTRY, HOOK_OVERDUE),
    ("threading.Event().wait(60)\n" + RUN_ENTRY, NOT_RUN),
    # The admitted release loads this module last, just before it sets its own timer.
    ("class Slow:\n"
     "    def find_spec(self, name, *_):\n"
     "        if name.endswith('.secret_print_hook'):\n"
     "            threading.Event().wait(60)\n"
     "sys.meta_path.insert(0, Slow())\n" + RUN_ENTRY, NOT_RUN),
], ids=["check", "start", "import"])
def test_agy_denies_before_the_provider_limit_across_a_re_entry(tmp_path, stalled, reason):
    """Defect class: a stall in or before the admitted release's hook that lets AGY's own cutoff come first."""
    started = time.monotonic()
    done = re_enter(tmp_path, stalled, config.PRIMARY_GUARD_MODE, wait=2)
    assert 7 < time.monotonic() - started < config.AGY_PROVIDER_SECONDS[config.PRIMARY_GUARD_MODE] == 10
    assert json.loads(done.stdout) == {"decision": "deny", "reason": reason}, done.stderr


@pytest.mark.parametrize("mode", config.AGY_PROVIDER_SECONDS)
@pytest.mark.parametrize("age", [-5, 0, 3, 100])
def test_a_process_age_only_shortens_the_agy_deadline(monkeypatch, mode, age):
    """Defect class: a start time in the future that moves the denial past the provider's cutoff."""
    ticks = os.sysconf("SC_CLK_TCK")
    monkeypatch.setattr(config.time, "clock_gettime", lambda clock: 1000)
    monkeypatch.setattr(config, "process_start_time", lambda pid: (1000 - age) * ticks)
    assert config._agy_seconds_left(mode) == config.AGY_PROVIDER_SECONDS[mode] - 2 - max(age, 0)


class Denied(BaseException):
    """The alarm rang."""


class Clock:
    """A clock and its alarm timer for a process that may lose the processor before any use of either."""

    ITIMER_REAL, SIGALRM = signal.ITIMER_REAL, signal.SIGALRM

    def __init__(self, delays, end):
        self.now, self.paused, self.end, self.delays, self.step = 0.0, 0.0, end, delays, 0

    def monotonic(self):
        if self.step in self.delays:
            self.paused = self.now  # The process last ran at this time.
            self.now += self.delays[self.step]
        self.step += 1
        if self.end is not None and self.now >= self.end:
            raise Denied
        return self.now

    def getitimer(self, _which):
        now = self.monotonic()
        return (0 if self.end is None else self.end - now, 0)

    def setitimer(self, _which, seconds):
        now = self.monotonic()
        assert not seconds or self.end is None, "a running alarm was set again"  # A pause here can move it later.
        self.end = now + seconds if seconds else None

    def signal(self, *_):
        return signal.SIG_DFL

    def raise_signal(self, _which):
        raise Denied


@pytest.mark.parametrize("inherited", [None, 5, 7.99])
def test_no_delay_moves_the_agy_deadline(monkeypatch, inherited):
    """Defect class: a timer that is set or checked from an old reading, cleared or replaced, and ends after the deadline."""
    ends = []

    def guards(mode):
        ends.append(clock.end)

    monkeypatch.setattr(config, "_run_native_hook", guards)
    monkeypatch.setattr(config, "_agy_seconds_left", lambda mode: 8 - clock.monotonic())
    # A pause while the timer is set may use half of the answer margin: one second.
    finished, limit = 0, inherited or 8 + config.AGY_ANSWER_MARGIN / 2
    places = [delays for count in range(5) for delays in itertools.combinations(range(12), count)]
    for place in places:
        for delays in itertools.product((0.5, 1.3, 3), repeat=len(place)):
            clock = Clock(dict(zip(place, delays, strict=True)), inherited)
            monkeypatch.setattr(config, "signal", clock)
            monkeypatch.setattr(config, "time", clock)
            ends.clear()
            with contextlib.suppress(Denied):
                config.run_native_hook(config.AGY_BASH_MODE)
                finished += 1
            assert all(end is not None and end <= limit + 1e-6 for end in ends), (place, delays, ends)
            assert clock.paused <= limit or ends, (place, delays)  # Denied as soon as it runs after the limit.
    assert finished > 100


def test_agy_hook_with_an_unknown_start_denies(monkeypatch, capsys):
    """Defect class: a hook that runs without a deadline because it cannot read its own start."""
    monkeypatch.setattr(config, "process_start_time", lambda pid: None)
    assert config.run_native_hook(config.AGY_BASH_MODE) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["decision"] == "deny" and "hook_start_unknown" in answer["reason"]


@pytest.mark.parametrize("mode", config.AGY_PROVIDER_SECONDS)
def test_agy_guards_leave_the_alarm_of_the_hook_run_alone(monkeypatch, capsys, mode):
    """Defect class: a guard's own limit that clears or replaces the only alarm, so a later stall has no denial."""
    changes, timer = [], signal.setitimer
    monkeypatch.setattr(signal, "setitimer", lambda *new: changes.append(new) or timer(*new))
    monkeypatch.setattr(config, "hook_environment", lambda context: {})
    raw = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    handler = signal.getsignal(signal.SIGALRM)
    assert config._run_agy_guards(mode, None) == 0
    assert not changes and signal.getsignal(signal.SIGALRM) is handler
    assert "decision" in json.loads(capsys.readouterr().out)  # The last guard answered.


@pytest.mark.parametrize(("arguments", "command", "expected"), [
    (["worker"], "git push", None),
    (["reviewer"], "git push", "BLOCKED"),
    (["worker"], "printenv", "BLOCKED by guard-secret-print"),
    (["other"], "true", "unknown guard set"),
    ([], "true", "unknown guard set"),
])
def test_worker_entry_runs_its_named_set(host_layout, tmp_path, arguments, command, expected):
    """Defect class: a worker entry that skips its guards, or exits 1, which the provider lets through."""
    repos = host_layout.data["repos"]
    env = {**host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "LU_PRODUCT_ROOT": repos["public"],
           "LU_PRIMARY_REPO_ROOT": repos["machinery"], "LU_PYTHON": str(host_layout.python)}
    done = subprocess.run([host_layout.python, "-I", guard_runner.__file__, *arguments], input=payload(command),
                          capture_output=True, check=False, cwd=tmp_path, env=env, timeout=120)
    assert done.returncode == (2 if expected else 0), done.stderr
    assert (expected or "") in done.stderr.decode()


def test_an_error_outside_the_guards_still_refuses(tmp_path):
    """Defect class: an uncaught error ending the worker entry with exit 1, a non-blocking status."""
    done = subprocess.run([sys.executable, "-I", guard_runner.__file__, "worker"], stdin=None, capture_output=True,
                          check=False, cwd=tmp_path, env={}, timeout=60, preexec_fn=lambda: os.close(0))
    assert done.returncode == 2


@pytest.mark.parametrize(("command", "refusing"), [
    ("git status", None),
    ("python3 -c 1", "Unqualified interpreter blocked"),
    ("git checkout -b topic", "main worktree"),
    ("printenv", "BLOCKED by guard-secret-print"),
    ("echo x > notes.txt", "BLOCKED by guard-primary-checkout-write"),
    ("gh pr merge 1 --admin", "BLOCKED by guard-admin-merge"),
    ("gh pr merge 1 --auto", "BLOCKED by guard-pr-merge"),
])
def test_codex_hook_runs_every_guard_without_guard_processes(host_layout, tmp_path, command, refusing):
    """Defect class: a Codex call passing a guard that the shell entry's policy ran, or stdout on allow."""
    env = {**host_layout.env, "HOME": str(tmp_path), "PATH": os.defpath, "LU_PYTHON": str(host_layout.python)}
    done = subprocess.run(["/bin/bash", "-c", config.native_hook_command("codex-pre-tool-use", python=host_layout.python)],
                          input=payload(command), capture_output=True, check=False, env=env, timeout=120,
                          cwd=host_layout.data["repos"]["public"])
    assert (done.returncode, done.stdout) == (2 if refusing else 0, b""), done.stderr
    assert (refusing or "") in done.stderr.decode()


@pytest.mark.parametrize(("overdue_status", "text"), [(2, "BLOCKED: guard hang exceeded"), (0, "")])
def test_only_a_deciding_guard_refuses_when_overdue(tmp_path, overdue_status, text):
    """Defect class: the Codex dirt snapshot refusing a slow call, or a deciding guard passing one."""
    (tmp_path / "slow_guards").mkdir()
    (tmp_path / "slow_guards/hang.py").write_text("import threading\nthreading.Event().wait(60)\n")
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "from lu_machinery.agent_runtime import guard_runner as r\n"
            "r.GUARD_PACKAGE = 'slow_guards'; r.run_guard('hang', b'{}', 0.2, overdue_status=int(sys.argv[2]))")
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path), str(overdue_status)], capture_output=True,
                          text=True, check=False, timeout=30, cwd=Path(guard_runner.__file__).parents[2])
    assert done.returncode == overdue_status and done.stderr.startswith(text) and done.stdout == ""

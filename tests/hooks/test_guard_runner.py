"""The combined Bash guard process decides exactly like the separate guard processes it replaces."""

from __future__ import annotations

import io
import json
import os
import shlex
import signal
import subprocess
import sys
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
    (config.GUARD_MODE, "guard-secret-print", HOOK_OVERDUE),
    (config.AGY_BASH_MODE, "guard-primary-checkout-write", HOOK_OVERDUE),
    (config.PRIMARY_GUARD_MODE, "guard-primary-checkout-write", HOOK_OVERDUE),
])
def test_agy_deadline_denies_with_its_own_reason(host_layout, tmp_path, mode, hanging, reason):
    """Defect class: a stalled event, validation or guard leaving no decision, or one that names a wrong cause."""
    seconds = (60, 0.5) if reason == SECRET_OVERDUE else (1, 60)
    entry = tmp_path / "entry.py"  # The real entry with shorter deadlines and one guard that never ends.
    entry.write_text(
        "import runpy, sys, threading\n"
        "from lu_machinery.agent_runtime import agy_hook_config as config, secret_print_hook\n"
        f"config.AGY_GUARD_SECONDS, secret_print_hook.DEFAULT_TIMEOUT = {seconds}\n"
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


def test_agy_re_entry_leaves_the_admitted_release_its_own_limit(tmp_path):
    """Defect class: an alarm that survives exec ending an older release's hook while its guard still runs."""
    admitted = tmp_path / "python"
    admitted.write_text(f"#!{sys.executable} -I\nimport signal\nprint(signal.getitimer(signal.ITIMER_REAL))\n")
    admitted.chmod(0o700)
    code = ("import os, sys; sys.path.insert(0, sys.argv[1])\n"
            "from lu_machinery.agent_runtime import agy_hook_config as config\n"
            "config.worker_hook_environment = lambda: {**os.environ, 'LU_PYTHON': sys.argv[2]}\n"
            "config.run_native_hook(config.AGY_BASH_MODE)")
    done = subprocess.run([sys.executable, "-c", code, str(Path(config.__file__).parents[2]), str(admitted)],
                          capture_output=True, text=True, check=False, timeout=60)
    assert done.stdout == "(0.0, 0.0)\n", done.stderr


def test_an_inner_deadline_gives_the_enclosing_one_back():
    """Defect class: the first guard's own deadline switching off the deadline of the whole event."""
    def enclosing(*_):
        raise AssertionError

    with guard_runner.deadline(30, enclosing):
        with guard_runner.deadline(5, lambda *_: None):
            assert signal.getitimer(signal.ITIMER_REAL)[0] <= 5
        assert 5 < signal.getitimer(signal.ITIMER_REAL)[0] <= 30 and signal.getsignal(signal.SIGALRM) is enclosing
        with guard_runner.deadline(60, lambda *_: None):
            assert signal.getsignal(signal.SIGALRM) is enclosing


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

"""Run an ordered list of installed guards for one hook event in this process.

Each guard still runs as ``__main__`` with the hook payload on stdin, so its decision
and its text are its own. Only interpreter start and shared imports are saved.

Contract, fail closed:

- The first guard that exits nonzero refuses the call. Only that guard's text is
  shown and later guards do not run.
- A crash, an overdue guard, an unknown or missing guard and a second hook answer
  refuse too. The deadline ends the process, so a guard cannot catch it. A guard
  stuck inside one C call is ended by the provider's own hook timeout.
- ``AUDIT`` alone is not refused for being overdue. It prevents nothing: it only looks at
  the checkout before the call, after every guard has answered, and names dirt after it.
- A guard's changes to the environment, import path, arguments and working directory
  are undone before the next guard runs.

Dispatched workers run this file with one argument, a name in ``GUARD_SETS``.
"""

from __future__ import annotations

import importlib.util
import io
import os
import re
import runpy
import signal
import subprocess
import sys
import traceback
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from typing import NoReturn

GUARD_PACKAGE = "agents_extensions.shared.hooks"
VENV_GUARD = "enforce-venv.sh"
AUDIT = "audit-primary-checkout-dirt"
# Every guard for one Claude Bash PreToolUse event, in order, with its deadline in seconds.
CLAUDE_BASH_GUARDS: tuple[tuple[str, int], ...] = (
    (VENV_GUARD, 10),
    ("heal-core-bare", 10),
    ("guard-branch-switch-in-main", 10),
    ("guard-admin-merge", 30),
    ("guard-pr-merge", 30),
    ("guard-secret-print", 10),
    ("guard-primary-checkout-write", 10),
    ("guard-public-github-text", 10),
    (AUDIT, 10),
)
# Worker settings carry no PostToolUse hook, so the audit's pre-call snapshot would never be compared.
GUARD_SETS: dict[str, tuple[tuple[str, int], ...]] = {
    "worker": CLAUDE_BASH_GUARDS[:-1],
    "reviewer": (*CLAUDE_BASH_GUARDS[:-1], ("guard-reviewer-publish", 10)),
}
# A line that can start with an unqualified interpreter, or a NUL that Bash drops. Every
# other command passes the shell guard, so it need not start.
_VENV_CANDIDATE = re.compile(r"^python|\0", re.MULTILINE)
# JSON that this process reads but the shell guard's ``jq`` may refuse: surrogate escapes and constants.
_JQ_DOUBT = re.compile(rb"\\u[dD][89a-fA-F]|NaN|Infinity")


class GuardFailure(Exception):
    """A guard ended without a decision; carries its text and traceback."""


def _refuse(name: str, problem: str) -> str:
    return f"BLOCKED: guard {name} {problem}; refusing the call.\n"


def _venv_guard(raw: bytes, seconds: float | None) -> tuple[int, str, str]:
    """Run the shell guard unless its own first test provably passes the command."""
    from lu_machinery.common import json_depth
    from lu_machinery.common.repo_root import machinery_path

    try:
        payload = json_depth.loads(raw.decode("utf-8"), max_depth=512)  # not-a-parameter: every guard's JSON bound
        command = payload["tool_input"]["command"]
        if isinstance(command, str) and not (_VENV_CANDIDATE.search(command) or _JQ_DOUBT.search(raw)):
            return 0, "", ""
    except (ValueError, KeyError, TypeError, RecursionError):
        pass  # The shell guard judges a payload this test cannot read.
    guard = machinery_path(f"agents_extensions/shared/hooks/{VENV_GUARD}")
    if not guard.is_file():
        return 2, "", _refuse(VENV_GUARD, "is not installed")
    try:
        # A fixed interpreter and an installed path; the payload goes to stdin only.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            ["/bin/bash", os.fspath(guard)], input=raw, capture_output=True, check=False, timeout=seconds,
        )
    except subprocess.TimeoutExpired:
        return 2, "", _refuse(VENV_GUARD, f"exceeded {seconds:g}s")
    return result.returncode, result.stdout.decode("utf-8", "replace"), result.stderr.decode("utf-8", "replace")


@contextmanager
def _isolated(name: str, raw: bytes, seconds: float | None, overdue_status: int) -> Iterator[None]:
    """Give one guard its own stdin and deadline, and undo its process-wide changes.

    Without ``seconds`` the caller's own alarm stays as it is.
    """
    env, path, argv, cwd, stdin = dict(os.environ), sys.path[:], sys.argv[:], os.getcwd(), sys.stdin

    def overdue(_signum: int, _frame: object) -> NoReturn:
        if overdue_status:
            os.write(2, _refuse(name, f"exceeded {seconds:g}s").encode())
        os._exit(overdue_status)

    previous = signal.signal(signal.SIGALRM, overdue) if seconds else None
    sys.stdin = io.TextIOWrapper(io.BytesIO(raw), encoding=stdin.encoding, errors=stdin.errors)
    if seconds:
        signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        if seconds:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        sys.stdin, sys.path[:], sys.argv[:] = stdin, path, argv
        if dict(os.environ) != env:
            os.environ.clear()
            os.environ.update(env)
        os.chdir(cwd)


def run_guard(name: str, raw: bytes, seconds: float | None, *, overdue_status: int = 2) -> tuple[int, str, str]:
    """Return one guard's exit status, stdout and stderr; raise ``GuardFailure`` when it crashes.

    ``overdue_status`` 0 is only for a last step that decides nothing: it lets the call through.
    """
    module = f"{GUARD_PACKAGE}.{name}"
    out, err = io.StringIO(), io.StringIO()
    code: object = 0
    try:
        if name == VENV_GUARD:
            return _venv_guard(raw, seconds)
        with _isolated(name, raw, seconds, overdue_status), redirect_stdout(out), redirect_stderr(err):
            if importlib.util.find_spec(module) is None:
                return 2, "", _refuse(name, "is not installed")
            sys.argv[:] = [module]
            runpy.run_module(module, run_name="__main__", alter_sys=True)
    except SystemExit as exc:
        code = exc.code
    except BaseException as exc:
        raise GuardFailure(err.getvalue() + traceback.format_exc()) from exc
    if code is None or code == 0:
        return 0, out.getvalue(), err.getvalue()
    if not isinstance(code, int):
        err.write(f"{code}\n")
    return 2, out.getvalue(), err.getvalue()


def run_guards(guards: Sequence[tuple[str, float]], raw: bytes) -> int:
    """Run every guard in order; write the refusal or the single hook answer."""
    answer, notes, written = "", "", False
    for name, seconds in guards:
        if name == AUDIT:
            # Overdue, it ends the process at once, so what the guards said must be out first.
            sys.stderr.write(notes)
            sys.stdout.write(answer)
            sys.stderr.flush()
            sys.stdout.flush()
            notes, written = "", True
        try:
            code, stdout, stderr = run_guard(name, raw, seconds, overdue_status=0 if name == AUDIT else 2)
        except GuardFailure as exc:
            code, stdout, stderr = 2, "", str(exc)
        if not code and stdout and answer:
            code, stderr = 2, _refuse(name, "wrote a second hook answer")
        if code:
            sys.stderr.write(stderr or _refuse(name, "failed without a message"))
            return 2
        answer, notes = answer or stdout, notes + stderr
    sys.stderr.write(notes)
    sys.stdout.write("" if written else answer)
    return 0


def main() -> int:
    guards = GUARD_SETS.get(sys.argv[1]) if len(sys.argv) == 2 else None
    if guards is None:
        sys.stderr.write("BLOCKED: unknown guard set; refusing the call.\n")
        return 2
    return run_guards(guards, sys.stdin.buffer.read())


if __name__ == "__main__":
    status = 2
    try:
        status = main()
    finally:
        # An uncaught error would exit 1, which the provider treats as non-blocking.
        if sys.exc_info()[0] is not None:
            traceback.print_exc()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(status)

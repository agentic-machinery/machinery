#!/usr/bin/env python3
"""Run Codex PreToolUse guards in one process with fail-closed deadlines.

Only a command that may merge a pull request starts guard processes: its two network
guards run concurrently, so one slow lookup cannot use up the other's time.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from lu_machinery.agent_runtime import guard_runner

LOCAL_BASH_GUARDS = (
    ("heal-core-bare.py", 3),
    ("guard-branch-switch-in-main.py", 3),
    ("guard-secret-print.py", 5),
)
ENFORCE_VENV_TIMEOUT = 3
PRIMARY_WRITE_GUARD = ("guard-primary-checkout-write.py", 5)
# Pre-call snapshot for the primary-checkout dirt audit (#11253). It refuses
# nothing, so it runs only after every guard allowed the call and never blocks.
DIRT_AUDIT_SNAPSHOT = ("audit-primary-checkout-dirt.py", 3)
MERGE_GUARDS = (
    ("guard-admin-merge.py", 20),
    ("guard-pr-merge.py", 20),
)


@dataclass(frozen=True)
class GuardResult:
    name: str
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


def run_guard(
    python_bin: Path,
    guard: Path,
    payload: str,
    timeout_seconds: float,
) -> GuardResult:
    """Run one guard and convert a deadline expiry into a blocking result."""
    try:
        completed = subprocess.run(
            [str(python_bin), "-I", str(guard)],
            input=payload,
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        return GuardResult(
            name=guard.name,
            returncode=2,
            stdout=_timeout_text(exc.stdout),
            stderr=(
                _timeout_text(exc.stderr) + f"Codex hook guard {guard.name} exceeded {timeout_seconds:g}s; "
                "blocking the tool call fail-closed.\n"
            ),
            timed_out=True,
        )

    return GuardResult(
        name=guard.name,
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def _timeout_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _emit(result: GuardResult) -> None:
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)


def _tool_name(payload: str) -> str:
    try:
        from lu_machinery.common import json_depth

        decoded = json_depth.loads(payload or "{}", max_depth=512)
    except (json.JSONDecodeError, TypeError):
        return ""
    value = decoded.get("tool_name") if isinstance(decoded, dict) else None
    return value if isinstance(value, str) else ""


def _run_here(name: str, payload: str, timeout_seconds: float, *, overdue_status: int = 2) -> GuardResult:
    """Run one guard in this process; a crash becomes a blocking result."""
    module = name if name == guard_runner.VENV_GUARD else name.removesuffix(".py")
    try:
        code, stdout, stderr = guard_runner.run_guard(
            module, payload.encode("utf-8", "surrogateescape"), timeout_seconds, overdue_status=overdue_status)
    except guard_runner.GuardFailure as exc:
        code, stdout, stderr = 2, "", str(exc)
    return GuardResult(name=name, returncode=code, stdout=stdout, stderr=stderr)


def _run_merge_guards(
    python_bin: Path,
    hooks_dir: Path,
    payload: str,
) -> list[GuardResult]:
    """Run independent network guards concurrently, return configured order."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(MERGE_GUARDS)) as pool:
        futures = [
            pool.submit(run_guard, python_bin, hooks_dir / name, payload, timeout) for name, timeout in MERGE_GUARDS
        ]
        return [future.result() for future in futures]


def _run_ordinary_merge_guards(payload: str) -> list[GuardResult]:
    """Judge a command that names no merge, inside the time the concurrent guards would take."""
    results = []
    deadline = time.monotonic() + max(timeout for _, timeout in MERGE_GUARDS)
    for name, timeout in MERGE_GUARDS:
        left = max(0.001, min(timeout, deadline - time.monotonic()))  # not-a-parameter: a zero timer never fires
        results.append(_run_here(name, payload, left))
    return results


def _result_code(results: list[GuardResult]) -> int:
    normalized: list[GuardResult] = []
    for result in results:
        if result.stdout:
            result = GuardResult(
                name=result.name,
                returncode=2,
                stdout="",
                stderr=(
                    result.stderr + f"Codex hook guard {result.name} wrote unexpected stdout; "
                    "blocking fail-closed to preserve the single JSON response channel.\n" + result.stdout
                ),
                timed_out=result.timed_out,
            )
        normalized.append(result)
        _emit(result)
    if any(result.returncode == 2 for result in normalized):
        return 2
    return next((result.returncode for result in normalized if result.returncode), 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python-bin", type=Path, required=True)
    parser.add_argument("--hooks-dir", type=Path, required=True)
    parser.add_argument("--canonical-root", type=Path, required=True)
    args = parser.parse_args(argv)
    payload = sys.stdin.read()
    try:
        tool_name = _tool_name(payload)
    except (ImportError, RecursionError) as exc:
        print(f"Codex hook input refused: {type(exc).__name__}", file=sys.stderr)
        return 2
    if tool_name == "Bash":
        os.environ["LEARN_UK_CANONICAL_ROOT"] = str(args.canonical_root)
        venv_result = _run_here(guard_runner.VENV_GUARD, payload, ENFORCE_VENV_TIMEOUT)
        if venv_result.returncode:
            _emit(venv_result)
            return venv_result.returncode

    local_specs = LOCAL_BASH_GUARDS if tool_name == "Bash" else ()
    local_results = [_run_here(name, payload, timeout) for name, timeout in (*local_specs, PRIMARY_WRITE_GUARD)]
    local_code = _result_code(local_results)
    if local_code:
        return local_code

    if tool_name == "Bash":
        merge_code = _result_code(_run_merge_guards(args.python_bin, args.hooks_dir, payload) if "merge" in payload
                                  else _run_ordinary_merge_guards(payload))
        if merge_code:
            return merge_code
        # The snapshot refuses nothing, and its output never reaches the JSON channel. When overdue it
        # ends the process at once, so the guards' own output must be out first.
        sys.stdout.flush()
        name, timeout = DIRT_AUDIT_SNAPSHOT
        _run_here(name, payload, timeout, overdue_status=0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Run Machinery's quick PR checks on a committed checkout against origin/main."""

import argparse
import io
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from lu_machinery.ci.pr_affected_tests import PR_SHARD_LIMIT, TIMEOUT_SECONDS, changed_files, git, plan

RUFF = str(Path(sys.executable).with_name("ruff"))


def check_plan(base: str, head: str, source: str, tests: str) -> None:
    record = plan(base, head, required_tests=(tests,) if {source, tests}.intersection(changed_files(base, head)) else ())
    if record["guards_exceed_safe_budget"] or not record["run_files"] or not 1 <= len(record["shards"]) <= PR_SHARD_LIMIT:
        sys.exit("Invalid or over-budget PR selection")


def commands(job: str, base: str, head: str, scope: dict[str, str], gate_yaml: bytes | None = None) -> dict[str, list[str]]:
    if job == "ruff":
        checks = {"Ruff check lu_machinery/": ["-m", "ruff", "check", "--no-cache", "--config", "pyproject.toml", "--output-format=concise", "lu_machinery"]}
        gate = yaml.safe_load(Path(".github/workflows/ci-gate.yml").read_bytes() if gate_yaml is None else gate_yaml)
        for step in gate["jobs"][job]["steps"]:
            script = step.get("run", "")
            if script.startswith(("python -m lu_machinery.lint.", "python -m lu_machinery.release_cut check-changelog")) and len(script.splitlines()) == 1:
                checks[step["name"]] = [RUFF if a == "$RUNNER_TEMP/ruff-venv/bin/ruff" else a for a in shlex.split(script)[1:]]
        return checks
    if job == "mypy":
        return {"Run the mypy ratchet over lu_machinery/": ["-m", "lu_machinery.lint.mypy_ratchet"]}
    return {
        "Check the pull request size": ["-P", "-m", "lu_machinery.ci.pr_size_warning", "--base", base, "--head", head, "--enforce"],
        "Check tied documents": ["-P", "-m", "lu_machinery.docs.policy", "--base", base, "--head", head, "--warn-legacy"],
        "Select pull request tests": ["-P", __file__, base, head, scope["SELECTOR_SOURCE"], scope["SELECTOR_TESTS"]],
    }


def run(name: str, argv: list[str], env: dict[str, str]) -> tuple[bool, str]:
    started = time.monotonic()
    print(f"Running {name}", flush=True)
    try:
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        proc = subprocess.run([sys.executable, *argv], env=env, check=False,  # No shell. Workflow argv must match origin/main.
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", timeout=TIMEOUT_SECONDS)
        status = "passed"
        if proc.returncode:
            print(proc.stdout)
            lines = proc.stdout.splitlines()
            detail = [line.partition(". Lines:")[0] for line in lines if line.startswith(("FAILED ", "ERROR ", "Error:", "::error", "E     ", "lu_machinery/"))]
            status = "failed " + " ".join(detail or lines[-1:] or [f"exit {proc.returncode}"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        status = f"not run to completion ({exc})"
    return status == "passed", f"{name} ({time.monotonic() - started:.1f}s) {status}"


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    scope = yaml.safe_load(Path(".github/workflows/tests.yml").read_text())["env"]
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, LU_PRODUCT_ROOT=str(Path.cwd()), PYTEST_ADDOPTS="")
        tracked = Path(tmp, "tracked")
        base = head = problem = ""
        ruff = commands("ruff", base, head, scope)
        try:
            if ruff != commands("ruff", base, head, scope, git("show", "origin/main:.github/workflows/ci-gate.yml")):
                raise ValueError("Ruff workflow commands differ from origin/main")
            if git("status", "--porcelain"):
                raise ValueError("commit your changes first")
            git("cat-file", "-e", "origin/main:lu_machinery/lint/mypy_baseline.json")
            head = git("rev-parse", "HEAD").decode().strip()
            base = git("merge-base", "origin/main", head).decode().strip()
            with tarfile.open(fileobj=io.BytesIO(git("archive", "origin/main", "lu_machinery"))) as archive:
                archive.extractall(tmp, filter="data")
            tracked.write_bytes(git("ls-files", "-s", "-z", "--", "tests"))
        except (ValueError, OSError, tarfile.TarError, subprocess.SubprocessError) as exc:
            problem = str(exc)
        checks = {
            **commands("plan-pr", base, head, scope),
            "Test manifest": ["-I", "-B", "lu_machinery/ci/check_test_manifest.py", scope["MANIFEST"], str(tracked), f"{tmp}/files"],
            "Hardcoded parameters": ["-m", "pytest", "-q", "-o", "addopts=", "--tb=short", "tests/guards/test_no_hardcoded_parameters.py"],
            **ruff,
            **commands("mypy", base, head, scope),
        }
        if problem:
            print(*(f"{name} (0s) not run ({problem})" for name in checks), sep="\n")
            return 1
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = [pool.submit(run, name, checks.pop(name), env) for name, args in list(checks.items()) if "lu_machinery.lint.json_readers" in args]
            results = [run(name, args, dict(env, PYTHONPATH=tmp) if "-P" in args else env) for name, args in checks.items()]
            results.extend(future.result() for future in pending)
        print(*(line for _, line in results), sep="\n")
        return int(not all(ok for ok, _ in results))


if __name__ == "__main__":
    if __package__:
        sys.exit(main())
    # Child invoked by file with -P and the base snapshot first on PYTHONPATH.
    check_plan(*sys.argv[1:])

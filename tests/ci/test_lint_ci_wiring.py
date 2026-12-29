"""Contract and planted-violation tests for #3135 AC-04 lint CI and pre-commit wiring."""

from __future__ import annotations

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

from lu_machinery import release_cut
from lu_machinery.lint import json_readers, lint_test_dates, lint_test_waits
from lu_machinery.pre_commit import declared_hook_stages

ROOT = Path(__file__).resolve().parents[2]
CI_GATE = ROOT / ".github" / "workflows" / "ci-gate.yml"
PRE_COMMIT = ROOT / ".pre-commit-config.yaml"
MANIFEST = ROOT / "MANIFEST.in"
RUFF_BASELINE_REL = "lu_machinery/lint/ruff_baseline.json"
TEST_DATES_BASELINE_REL = "lu_machinery/lint/test_dates_baseline.json"
EXPECTED_CI_GATE_JOBS = frozenset({
    "main-proof",
    "ruff",
    "compileall",
    "mypy",
    "test-waits",
    "fleet-security",
    "secret-scan",
    "sast",
    "dependency-audit",
    "installed-wheel",
    "verified-trailer",
    "pytest",
    "pr-affected",
    "ci-gate",
})
EXPECTED_PRE_COMMIT_HOOKS = frozenset({
    "ruff-check",
    "ruff-ratchet",
    "lint-test-dates",
    "lint-test-waits",
    "json-readers",
    "state-path-literals",
})


def _load_yaml(path: Path) -> dict[str, object]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path} must parse to a YAML mapping"
    return data


def _hook_map(config: dict[str, object]) -> dict[str, dict[str, object]]:
    repos = config.get("repos")
    assert isinstance(repos, list)
    hooks: dict[str, dict[str, object]] = {}
    for repo in repos:
        assert isinstance(repo, dict)
        repo_hooks = repo.get("hooks")
        assert isinstance(repo_hooks, list)
        for hook in repo_hooks:
            assert isinstance(hook, dict)
            hook_id = hook.get("id")
            assert isinstance(hook_id, str)
            hooks[hook_id] = hook
    return hooks


def _pin_value(name: str) -> str:
    for line in (ROOT / ".github" / "workflows" / "pins.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"pin {name} not found in .github/workflows/pins.txt")


def test_ci_gate_adds_no_new_job_and_wires_both_ratchets() -> None:
    """Defect class: AC-04 regression adding an extra CI job or dropping either lint ratchet step."""
    workflow = _load_yaml(CI_GATE)
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict)
    assert frozenset(jobs.keys()) == EXPECTED_CI_GATE_JOBS

    ruff_job = jobs["ruff"]
    assert isinstance(ruff_job, dict)
    ruff_steps = ruff_job["steps"]
    assert isinstance(ruff_steps, list)
    checkout = ruff_steps[0]
    assert isinstance(checkout, dict)
    assert checkout.get("with", {}).get("fetch-depth") == 2
    ruff_runs = "\n".join(str(step.get("run", "")) for step in ruff_steps if isinstance(step, dict))
    assert "origin/main:lu_machinery/lint/ruff_baseline.json" in ruff_runs
    assert "lu_machinery.lint.ruff_ratchet" in ruff_runs
    assert "$RUNNER_TEMP/ruff-venv/bin/ruff" in ruff_runs
    assert "lu_machinery.lint.json_readers" in ruff_runs
    assert "lu_machinery.lint.state_path_literals" in ruff_runs
    assert "lu_machinery.release_cut check-changelog" in ruff_runs

    ruff_ratchet_step = next(
        step for step in ruff_steps
        if isinstance(step, dict) and "lu_machinery.lint.ruff_ratchet" in str(step.get("run", ""))
    )
    assert "continue-on-error" not in ruff_ratchet_step
    assert "if" not in ruff_ratchet_step

    waits_job = jobs["test-waits"]
    assert isinstance(waits_job, dict)
    waits_steps = waits_job["steps"]
    assert isinstance(waits_steps, list)
    waits_runs = "\n".join(str(step.get("run", "")) for step in waits_steps if isinstance(step, dict))
    assert "origin/main:lu_machinery/lint/test_dates_baseline.json" in waits_runs
    assert "lu_machinery.lint.lint_test_waits" in waits_runs
    assert "lu_machinery.lint.lint_test_dates" in waits_runs
    dates_step = next(
        step for step in waits_steps
        if isinstance(step, dict) and "lu_machinery.lint.lint_test_dates" in str(step.get("run", ""))
    )
    assert "continue-on-error" not in dates_step
    assert "if" not in dates_step


def test_fleet_security_scan_concurrency_is_scoped_to_caller_job_and_pr_or_run() -> None:
    """Defect class: stranded scans, a serialized gate, or cancellation across callers, scans or non-PR runs."""
    workflow = _load_yaml(CI_GATE.with_name("fleet-security.yml"))
    assert "concurrency" not in workflow
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    gate = jobs["security-gate"]
    assert gate["if"] == "always()"
    assert "concurrency" not in gate

    scans = set(jobs) - {"security-gate"}
    assert scans == set(gate["needs"])
    for scan in sorted(scans):
        concurrency = jobs[scan]["concurrency"]
        assert concurrency["cancel-in-progress"] is True, scan
        group = concurrency["group"]
        assert "${{ github.workflow_ref }}" in group, scan
        assert f"-{scan}-" in group, scan
        assert group.endswith(
            "${{ github.event_name }}-"
            "${{ github.event_name == 'pull_request' && github.event.pull_request.number || github.run_id }}"
        ), scan


def test_pre_commit_config_declares_only_pre_commit_stage_and_matching_hooks() -> None:
    """Defect class: pre-commit hook leaking into pre-push stage or omitting a required lint hook."""
    config = _load_yaml(PRE_COMMIT)
    stages = declared_hook_stages.declared_stages(config)
    assert stages == {"pre-commit"}
    assert "pre-push" not in stages
    assert config.get("default_stages") == ["pre-commit"]

    hooks = _hook_map(config)
    assert EXPECTED_PRE_COMMIT_HOOKS.issubset(hooks.keys())
    for hook_id in EXPECTED_PRE_COMMIT_HOOKS:
        hook = hooks[hook_id]
        assert hook.get("language") == "system", hook_id
        if hook_id in {"json-readers", "lint-test-dates", "lint-test-waits"}:
            assert hook.get("pass_filenames", True) and hook.get("require_serial"), hook_id
        else:
            assert hook.get("pass_filenames") is False, hook_id
    ruff_entry = str(hooks["ruff-ratchet"]["entry"])
    assert "lu_machinery.lint.ruff_ratchet" in ruff_entry
    assert "--only-group lint" in ruff_entry
    assert "uv sync --locked" in ruff_entry
    assert "lu_machinery.lint.lint_test_dates" in str(hooks["lint-test-dates"]["entry"])
    assert "lu_machinery.lint.lint_test_waits" in str(hooks["lint-test-waits"]["entry"])
    assert "lu_machinery.lint.json_readers" in str(hooks["json-readers"]["entry"])
    assert "lu_machinery.lint.state_path_literals" in str(hooks["state-path-literals"]["entry"])

    pre_push = (ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8")
    assert "pre-commit" not in pre_push
    assert ".pre-commit-config.yaml" not in pre_push


def test_packaging_registries_exclude_both_new_baselines() -> None:
    """Defect class: checkout-local lint baseline JSON leaking into the release wheel or window trigger."""
    manifest_lines = {
        line.strip()
        for line in MANIFEST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    for rel in (RUFF_BASELINE_REL, TEST_DATES_BASELINE_REL):
        assert f"exclude {rel}" in manifest_lines, rel
        assert rel in release_cut._NON_WHEEL_MACHINERY_PATHS, rel


def _make_fake_ruff(path: Path, *, version: str, diagnostics: list[dict[str, object]]) -> Path:
    script = (
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print('ruff {version}')\n"
        "    raise SystemExit(0)\n"
        f"print(json.dumps({diagnostics!r}))\n"
        "raise SystemExit(1 if " + ("True" if diagnostics else "False") + " else 0)\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def _plant_repo_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "repo"
    (tree / "lu_machinery").mkdir(parents=True)
    (tree / "tests").mkdir(parents=True)
    (tree / ".github" / "workflows").mkdir(parents=True)
    shutil.copy2(ROOT / ".github" / "workflows" / "pins.txt", tree / ".github" / "workflows" / "pins.txt")
    (tree / "pyproject.toml").write_text('[project]\nname = "fixture"\nversion = "0.0.0"\n', encoding="utf-8")
    (tree / "lu_machinery" / "bad.py").write_text(
        "def f() -> None:\n    try:\n        pass\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )
    (tree / "tests" / "test_date_bomb.py").write_text(
        "def test_window() -> None:\n"
        '    url = "/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z"\n'  # allow-fixed-date: planted fixture written into temp repo for lint_test_dates proof
        "    assert url\n",
        encoding="utf-8",
    )
    baseline_dir = tree / "lu_machinery" / "lint"
    baseline_dir.mkdir(parents=True, exist_ok=True)
    (baseline_dir / "ruff_baseline.json").write_text(
        json.dumps({"schema": "ruff-ratchet-baseline.v1", "ruff": _pin_value("RUFF_VERSION"), "entries": []}),
        encoding="utf-8",
    )
    (baseline_dir / "test_dates_baseline.json").write_text(
        json.dumps({"schema": "test-dates-baseline.v1", "entries": []}),
        encoding="utf-8",
    )
    return tree


@pytest.mark.parametrize(("hook_id", "job", "module", "source", "bad"), [
    ("json-readers", "ruff", "json_readers", "lu_machinery/a b.py", "import json\njson.loads(text)"),
    ("lint-test-dates", "test-waits", "lint_test_dates", "tests/a b.py", "call(since='2026-12-14')"),
    ("lint-test-waits", "test-waits", "lint_test_waits", "tests/a b.py", "import time\ntime.sleep(3)"),
])
def test_hook_scopes_reads_but_ci_and_rule_changes_keep_full_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook_id: str, job: str, module: str, source: str, bad: str,
) -> None:
    """Dropped arguments, skipped symlinks or narrowed CI hide defects. Unfiltered reads scan untouched files."""
    hook = _hook_map(_load_yaml(PRE_COMMIT))[hook_id]
    steps = _load_yaml(CI_GATE)["jobs"][job]["steps"]
    command = f"python -m lu_machinery.lint.{module}"
    (step,) = [s for s in steps if command in str(s.get("run", "")).splitlines()]
    assert "if" not in step and "continue-on-error" not in step

    tree = _plant_repo_tree(tmp_path)
    (tree / "tests/test_date_bomb.py").write_text("pass")
    (tree / "lu_machinery/common").mkdir()
    (tree / "lu_machinery/common/json_depth.py").write_text("pass")
    (tree / "lu_machinery/lint/test_waits_baseline.json").write_text(
        json.dumps({"schema": "test-waits-baseline.v1", "entries": []}),
    )
    (tree / source).write_text(bad)
    env = {**os.environ, "LU_PYTHON": sys.executable, "PYTHONPATH": str(ROOT)}

    def run(*argv: str) -> tuple[int, str]:
        result = subprocess.run(argv, cwd=tree, env=env, text=True, capture_output=True, timeout=30, check=False)
        return result.returncode, result.stderr

    def local(*paths: str) -> tuple[int, str]:
        assert all(re.search(hook["files"], p) for p in paths)
        return run(*shlex.split(hook["entry"]), *(paths if hook.get("pass_filenames", True) else ()))

    full = run(sys.executable, *shlex.split(command)[1:])
    assert full[0] == 1 and source in full[1]
    assert local(source) == full
    other = Path(source).with_name("unchanged.py")
    (tree / other).write_text("since = (")
    assert local(source) == full
    assert str(other) in local(f"lu_machinery/lint/{module}.py")[1]
    assert str(other) in local(".pre-commit-config.yaml")[1]
    if job == "test-waits":
        assert str(other) in local(f"lu_machinery/lint/{module.removeprefix('lint_')}_baseline.json")[1]
    if module == "lint_test_waits":
        assert str(other) in local("pytest.ini")[1]

    # A tracked regular file can become a symlink. Pre-commit excludes these by default.
    link = Path(source).with_name("linked.py")
    (tree / link).symlink_to(other.name)
    assert run("git", "init", "-q")[0] == 0
    assert run("git", "add", ".")[0] == 0
    linked = subprocess.run(
        [sys.executable, "-m", "pre_commit", "run", hook_id, "--config", str(PRE_COMMIT),
         "--files", source, str(link)],
        cwd=tree, env={**env, "PRE_COMMIT_HOME": str(tmp_path / "cache")},
        text=True, capture_output=True, timeout=30, check=False,
    )
    assert linked.returncode == 1 and str(link) in linked.stdout, (linked.stdout, linked.stderr)

    # Count reads as well: reading every file and filtering the findings is still a full scan.
    lint = {"json-readers": json_readers, "lint-test-dates": lint_test_dates, "lint-test-waits": lint_test_waits}[hook_id]
    reads = []
    read = Path.read_text

    def counted(path, *args, **kwargs):
        if path.suffix == ".py":
            reads.append(path.relative_to(tree) if path.is_absolute() else path)
        return read(path, *args, **kwargs)

    monkeypatch.chdir(tree)
    monkeypatch.setattr(Path, "read_text", counted)
    assert lint.main(["--files", source, source]) == 1
    assert reads == [Path(source)]


@pytest.mark.parametrize("kind", ["dates", "waits"])
def test_deletion_only_commit_still_checks_missing_baseline_paths(tmp_path: Path, kind: str) -> None:
    """Pre-commit omits deleted paths, including a removed test recreated as an untracked file."""
    tree = _plant_repo_tree(tmp_path)
    old = "tests/test_date_bomb.py"
    (tree / old).write_text("import time\ntime.sleep(2)\ncall(since='2026-12-14')\n")
    env = {**os.environ, "LU_PYTHON": sys.executable, "PYTHONPATH": str(ROOT)}
    module = f"lu_machinery.lint.lint_test_{kind}"

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(args, cwd=tree, env=env, text=True, capture_output=True, timeout=30, check=False)

    initial = ["--allow-initial-write"] if kind == "dates" else []
    assert run(sys.executable, "-m", module, "--write-baseline", *initial).returncode == 0
    assert run("git", "init", "-q").returncode == 0
    assert run("git", "add", ".").returncode == 0
    assert run("git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
               "commit", "-qm", "freeze").returncode == 0
    assert run("git", "rm", "--cached", old).returncode == 0
    full = run(sys.executable, "-m", module)
    assert full.returncode == 1 and f"{old}: stale" in full.stderr
    hook = _hook_map(_load_yaml(PRE_COMMIT))[f"lint-test-{kind}"]
    assert hook.get("always_run")
    result = run(*shlex.split(hook["entry"]))
    assert (result.returncode, result.stderr) == (1, full.stderr)


def test_configured_cli_commands_fail_on_planted_violations(tmp_path: Path) -> None:
    """Defect class: wired CI Gate / pre-commit CLI invocation silently passing on planted violations."""
    workflow = _load_yaml(CI_GATE)
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    ruff_cmd = next(
        str(step["run"]).strip()
        for step in jobs["ruff"]["steps"]
        if isinstance(step, dict) and "lu_machinery.lint.ruff_ratchet" in str(step.get("run", ""))
    )
    dates_cmd = next(
        str(step["run"]).strip()
        for step in jobs["test-waits"]["steps"]
        if isinstance(step, dict) and "lu_machinery.lint.lint_test_dates" in str(step.get("run", ""))
    )
    config = _load_yaml(PRE_COMMIT)
    hooks = _hook_map(config)
    assert "lu_machinery.lint.ruff_ratchet" in str(hooks["ruff-ratchet"]["entry"])
    assert "lu_machinery.lint.lint_test_dates" in str(hooks["lint-test-dates"]["entry"])

    tree = _plant_repo_tree(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    ruff_bin = runner_temp / "ruff-venv" / "bin" / "ruff"
    ruff_bin.parent.mkdir(parents=True)
    _make_fake_ruff(
        ruff_bin,
        version=_pin_value("RUFF_VERSION"),
        diagnostics=[{
            "code": "BLE001",
            "filename": str(tree / "lu_machinery" / "bad.py"),
            "location": {"row": 4, "column": 5},
            "message": "Do not catch blind exception",
        }],
    )
    env = {
        **os.environ,
        "RUNNER_TEMP": str(runner_temp),
        "LU_PYTHON": sys.executable,
        "PYTHONPATH": str(ROOT),
        "PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}",
    }
    ruff_argv = shlex.split(ruff_cmd.replace("$RUNNER_TEMP", str(runner_temp)))
    ruff_argv[0] = sys.executable
    ruff_res = subprocess.run(
        ruff_argv,
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ruff_res.returncode == 1, f"stdout={ruff_res.stdout!r} stderr={ruff_res.stderr!r}"
    assert "BLE001" in ruff_res.stderr

    dates_argv = shlex.split(dates_cmd)
    dates_argv[0] = sys.executable
    dates_res = subprocess.run(
        dates_argv,
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert dates_res.returncode == 1, f"stdout={dates_res.stdout!r} stderr={dates_res.stderr!r}"
    assert "test_date_bomb.py" in dates_res.stderr

    # Also invoke the exact pre-commit hook entries against the planted tree.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_uv.chmod(0o755)
    pc_env = {
        **env,
        "LU_TASK_SCRATCH": str(runner_temp),
        "PATH": f"{fake_bin}:{env['PATH']}",
    }
    pc_ruff_res = subprocess.run(
        shlex.split(str(hooks["ruff-ratchet"]["entry"])),
        cwd=tree,
        env=pc_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert pc_ruff_res.returncode == 1, f"stdout={pc_ruff_res.stdout!r} stderr={pc_ruff_res.stderr!r}"
    assert "BLE001" in pc_ruff_res.stderr

    pc_dates_res = subprocess.run(
        [*shlex.split(str(hooks["lint-test-dates"]["entry"])), "tests/test_date_bomb.py"],
        cwd=tree,
        env=pc_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert pc_dates_res.returncode == 1, f"stdout={pc_dates_res.stdout!r} stderr={pc_dates_res.stderr!r}"
    assert "test_date_bomb.py" in pc_dates_res.stderr


def test_claude_cto_wake_reason_fails_closed_when_seat_wait_raises(monkeypatch) -> None:
    """Defect class: narrowing BLE001 in _claude_cto_wake_reason lets seat-wait errors allow turn end."""
    from lu_machinery import driver_state
    from lu_machinery.fleet_comms import seat_wait

    def _boom(**_kwargs: object) -> bool | None:
        raise RuntimeError("plane root unavailable")

    monkeypatch.setattr(driver_state, "_claude_cto_seat", lambda: True)
    monkeypatch.setattr(seat_wait, "seat_wait_armed", _boom)

    reason = driver_state._claude_cto_wake_reason({"session_id": "1702172a-ea84-4b7e-8b76-766c38157e4b"})
    assert reason is not None
    assert "inbox wake state is unknown" in reason


def test_read_psutil_mounts_fails_closed_on_psutil_and_os_errors(monkeypatch) -> None:
    """Defect class: narrowing BLE001 in _read_psutil_mounts lets psutil errors escape instead of failing closed."""
    import psutil

    from lu_machinery.storage import topology

    for exc in (psutil.Error("mount read failed"), OSError("proc unavailable")):
        def _boom(_exc: BaseException = exc, **_kwargs: object) -> list[object]:
            raise _exc

        monkeypatch.setattr(psutil, "disk_partitions", _boom)
        assert topology._read_psutil_mounts() is None


def test_before_push_covers_every_quick_workflow_step() -> None:
    """A new PR check must either run locally or be identified as runner setup."""
    from lu_machinery.ci.before_push import commands

    workflow = _load_yaml(CI_GATE.with_name("tests.yml"))
    jobs = {**_load_yaml(CI_GATE)["jobs"], **workflow["jobs"]}
    setup = {
        "Install selector dependencies (uv.lock)", "Fetch origin/main for the shrink check",
        "Install Ruff (uv.lock lint group)", "Install mypy and the lu_machinery import closure (uv.lock)",
    }
    for job in ("plan-pr", "ruff", "mypy"):
        steps = [step for step in jobs[job]["steps"] if "run" in step and step.get("name") not in setup]
        local = commands(job, "base", "head", workflow["env"])
        assert [step["name"] for step in steps] == list(local)
        for step, argv in zip(steps, local.values(), strict=True):
            if "-m" in argv:
                assert argv[argv.index("-m") + 1] in step["run"]

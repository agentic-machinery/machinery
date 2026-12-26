"""Installed CI must not substitute wheel census data for the selected product.

Defect classes: cross-product defaults, missing-input success, a stack report
publishing names from the machinery release instead of the selected product, and a
document catalogue reading owner registries at the installed package's paths.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
import tomllib
import zipfile
from pathlib import Path

import pytest
import yaml

from tests.helpers.wheel import install_release, release_wheel

REPO = Path(__file__).resolve().parents[2]
FILES = [f"tests/test_{name}.py" for name in ("alpha", "beta", "gamma", "delta")]
CENSUS = (
    "ci/history-tests.txt",
    "ci/large_files_allowlist.txt",
    "ci/pr-affected-guards.txt",
    "ci/pytest-file-durations.json",
    "config/package_boundary.yaml",
    "lint/boundary_baseline.json",
    "lint/mypy_baseline.json",
)


@pytest.fixture(autouse=True)
def git_commands_name_their_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the repository-selection names this file's Git commands and CI subprocesses read.

    ``_git`` names its repository with ``--git-dir`` and ``--work-tree``. The product CI modules
    under test call Git with the environment ``_run`` copies, so a caller's ``GIT_DIR`` or object
    directory would select another repository.
    """
    from lu_machinery.common.git_context import GIT_REDIRECT_ENV_KEYS

    for name in (
        *GIT_REDIRECT_ENV_KEYS,
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(name, raising=False)
    # Home and system Git config are also inputs. Point both at an empty file so a
    # caller's core.worktree cannot select a repository after the names above are gone.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in list(os.environ):
        if name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def installed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    scratch = tmp_path_factory.mktemp("product-ci-wheel")
    wheel = release_wheel(REPO, scratch)
    return install_release(wheel, scratch / "consumer", dependencies=True), wheel


def _git(root: Path, *args: str) -> str:
    """Run Git in the fixture repository at ``root``, named explicitly so no inherited setting can choose another."""
    return subprocess.check_output(
        ["git", f"--git-dir={root / '.git'}", f"--work-tree={root}", *args],
        cwd=root, text=True, stderr=subprocess.STDOUT, timeout=30,
    ).strip()


def _product(
    scratch: Path, variant: str, *, missing: str | None = None, extra: dict[str, str] | None = None,
) -> tuple[Path, dict[str, str]]:
    root = scratch / variant
    root.mkdir()
    guard = FILES[0 if variant == "alpha" else 1]
    weights = (100, 1, 50, 2) if variant == "alpha" else (1, 100, 2, 50)
    data = {
        "scripts/__init__.py": "",
        "scripts/runner.py": "VALUE: str = 1\n",
        "scripts/ci/components.json": json.dumps({"product": variant}),
        "scripts/ci/pr-affected-guards.txt": guard + "\n",
        "scripts/ci/pytest-file-durations.json": json.dumps(dict(zip(FILES, weights, strict=True))),
        "scripts/ci/history-tests.txt": guard + "\n",
        "scripts/ci/large_files_allowlist.txt": f"data/{variant}.bin\t5242881\tfixture product\n",
        "scripts/lint/mypy_baseline.json": json.dumps({"schema": "mypy-ratchet-baseline.v1", "entries": [{
            "path": "scripts/runner.py", "code": "assignment",
            "message": 'Incompatible types in assignment (expression has type "int", variable has type "str")',
        }]}),
        "scripts/lint/boundary_baseline.json": json.dumps({"schema": "boundary-ratchet-baseline.v1", "entries": []}),
        "scripts/config/package_boundary.yaml": (
            "schema: package-boundary.v1\npackages: {}\nmodules:\n"
            "  __init__.py: {role: machinery}\n  runner.py: {role: machinery}\n"
        ),
        "scripts/config/stack_pins.yaml": (
            f"pins:\n  - name: product-{variant}\n    pinned: 1.2.3\n    source: fixture\n"
        ),
        "pyproject.toml": '[tool.mypy]\npython_version = "3.12"\n',
        **{name: "def test_ok():\n    assert True\n" for name in FILES},
        **(extra or {}),
    }
    for name, content in data.items():
        if name == f"scripts/{missing}":
            continue
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "CI fixture")
    _git(root, "config", "user.email", "ci@example.com")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.hooksPath", "/dev/null")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "product inputs")
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-b", "feature")
    (root / "scripts/runner.py").write_text("VALUE: str = 2\n", encoding="utf-8")
    _git(root, "commit", "-am", "product change")
    head = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "main")
    _git(root, "merge", "--no-ff", "feature", "-m", "PR candidate")
    event = scratch / f"{variant}-event.json"
    event.write_text(json.dumps({
        "action": "opened", "repository": {"default_branch": "main"},
        "pull_request": {"number": 1, "base": {"sha": base}, "head": {"sha": head}, "body": ""},
    }), encoding="utf-8")
    return root, {
        "LU_PRODUCT_ROOT": str(root), "EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event), "GITHUB_SHA": _git(root, "rev-parse", "HEAD"),
        "GITHUB_REF": "refs/pull/1/merge",
    }


def _run(python: Path, scratch: Path, env: dict[str, str], *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("LU_", "LEARN_UKRAINIAN_", "GITHUB_"))}
    return subprocess.run(
        [str(python), "-I", "-B", *args], cwd=scratch, env={**clean, **env},
        input=stdin, text=True, capture_output=True, timeout=90,
    )


def test_wheel_cannot_supply_checkout_ci_census(installed: tuple[Path, Path]) -> None:
    """Bundled defaults must not silently replace deleted product census inputs."""
    with zipfile.ZipFile(installed[1]) as wheel:
        names = set(wheel.namelist())
    assert not {f"lu_machinery/{name}" for name in CENSUS} & names
    # Host drift probes still need release-owned pins. CI must ignore this copy.
    assert "lu_machinery/config/stack_pins.yaml" in names
    assert "lu_machinery/ci/components.json" in names
    assert "agents_extensions/shared/rules/workflow.md" in names


@pytest.mark.parametrize("variant", ["alpha", "beta"])
def test_product_defaults_control_shards_guards_and_stack_names(
    tmp_path: Path, installed: tuple[Path, Path], variant: str,
) -> None:
    """Wrong product defaults or rejected relative root flags change CI behavior."""
    python, _wheel = installed
    root, env = _product(tmp_path, variant)
    expected = (
        [["alpha"], ["gamma"], ["beta", "delta"]] if variant == "alpha"
        else [["beta"], ["delta"], ["alpha", "gamma"]]
    )
    for shard, members in enumerate(expected, 1):
        result = _run(python, tmp_path, env, "-m", "lu_machinery.ci.split_tests", "split",
                      "--shard", str(shard), "--of", "3", stdin="\n".join(FILES) + "\n")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "".join(f"tests/test_{name}.py\n" for name in members)
    plan = _run(python, tmp_path, env, "-c",
                "import json; from lu_machinery.ci.pr_affected_tests import plan; "
                "print(json.dumps(plan('HEAD^1', 'HEAD', importers=False)))")
    assert plan.returncode == 0, plan.stderr
    assert json.loads(plan.stdout)["run_files"] == [f"tests/test_{variant}.py"]
    collect = _run(python, tmp_path, env, "-m", "lu_machinery.ci.stack_currency_report", "collect",
                   "--out", str(tmp_path / "report.json"))
    assert collect.returncode == 0, collect.stdout + collect.stderr
    assert [row["name"] for row in json.loads((tmp_path / "report.json").read_text())["rows"]] == [f"product-{variant}"]
    # Include a second product and a real bundled component as hostile report names.
    (tmp_path / "report.json").write_text(json.dumps({"rows": [
        {"name": name, "pinned": "1.2.3", "latest": "2.0.0", "source": "1.0.0"}
        for name in ("product-alpha", "product-beta", "python")
    ]}), encoding="utf-8")
    rendered = _run(python, tmp_path, env, "-m", "lu_machinery.ci.stack_currency_report", "render",
                    "--report", str(tmp_path / "report.json"), "--body-out", str(tmp_path / "body.md"))
    assert rendered.returncode == 0, rendered.stdout + rendered.stderr
    body = (tmp_path / "body.md").read_text()
    assert f"| product-{variant} |" in body
    assert f"| product-{'beta' if variant == 'alpha' else 'alpha'} |" not in body
    assert "| python |" not in body
    unavailable = str(tmp_path / "absent")
    refused = _run(python, tmp_path, {**env, "LU_PRODUCT_ROOT": unavailable},
                   "-m", "lu_machinery.ci.stack_currency_report", "collect", "--out", "absent-report.json")
    assert refused.returncode == 1
    assert unavailable not in refused.stdout + refused.stderr
    for module in ("mypy_ratchet", "boundary_ratchet"):
        result = _run(python, tmp_path, env, "-m", f"lu_machinery.lint.{module}")
        assert result.returncode == 0, result.stdout + result.stderr
        explicit = _run(python, tmp_path, {**env, "LU_PRODUCT_ROOT": str(tmp_path / "absent")},
                        "-m", f"lu_machinery.lint.{module}", "--root", variant)
        assert explicit.returncode == 0, explicit.stdout + explicit.stderr
    guard = _run(python, tmp_path, env, "-m", "lu_machinery.ci.check_large_files", "--changed-vs-base", "HEAD^1")
    assert guard.returncode == 0, guard.stdout + guard.stderr
    guard = _run(python, tmp_path, {**env, "LU_PRODUCT_ROOT": str(tmp_path / "absent")},
                 "-m", "lu_machinery.ci.check_large_files", "--changed-vs-base", "HEAD^1", "--repo-root", variant)
    assert guard.returncode == 0, guard.stdout + guard.stderr
    size = _run(python, tmp_path, env, "-m", "lu_machinery.ci.pr_size_warning",
                "--base", _git(root, "rev-parse", "HEAD^1"), "--head", env["GITHUB_SHA"])
    assert size.returncode == 0, size.stderr
    assert json.loads(size.stdout.splitlines()[0])["status"] == "measured"
    assert json.loads(size.stdout.splitlines()[0])["changed_non_test_lines"] == 2
    size = _run(python, tmp_path, {**env, "LU_PRODUCT_ROOT": str(tmp_path / "absent")},
                "-m", "lu_machinery.ci.pr_size_warning", "--repo", variant)
    assert size.returncode == 0, size.stderr
    assert json.loads(size.stdout.splitlines()[0])["status"] == "measured"
    size = _run(python, tmp_path, env, "-m", "lu_machinery.ci.pr_size_warning",
                "--event-path", str(tmp_path / "absent-event.json"))
    assert size.returncode == 0, size.stderr
    assert json.loads(size.stdout.splitlines()[0])["status"] == "unknown"


def test_pytest_build_cannot_install_unlocked_wheels_or_pollute_test_env() -> None:
    """A missing hash, a source fallback or an unscoped install changes what the shard tests."""
    steps = yaml.safe_load((REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    pins = set(project["dependency-groups"]["build"])
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    expected = {
        f"{package['name']}=={package['version']}": {wheel["hash"] for wheel in package["wheels"]}
        for package in lock["package"]
        if f"{package['name']}=={package['version']}" in pins
    }
    assert expected.keys() == pins
    for job in ("pytest", "repository-invariants"):
        build, = (step["run"] for step in steps[job]["steps"] if "build --sdist --wheel" in step.get("run", ""))
        script = build.replace("\\\n", " ")
        requirements = script.split("<<'REQUIREMENTS'\n", 1)[1].split("\nREQUIREMENTS\n", 1)[0]
        rows = [shlex.split(line) for line in requirements.splitlines()]
        assert len(rows) == len(pins)
        for pin, digest in rows:
            assert digest.startswith("--hash=") and digest.removeprefix("--hash=") in expected[pin]
        assert {row[0] for row in rows} == pins
        install, = (shlex.split(line) for line in script.splitlines() if "pip install" in line)
        assert "--require-hashes" in install and "--only-binary=:all:" in install
        assert install[install.index("--requirement") + 1] == "build-requirements.txt"
        assert install[install.index("--python") + 1] == "build-venv/bin/python"


def test_tracked_test_missing_from_all_manifest_sections_fails_ci(tmp_path: Path) -> None:
    """A tracked test omitted from the manifest must fail the job before sharding."""
    workflow = yaml.safe_load((REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))
    step = next(
        step["run"] for step in workflow["jobs"]["pytest"]["steps"]
        if step.get("name") == "Read the [run] files from the manifest"
    )
    manifest = tmp_path / "tests" / "machinery_tests.txt"
    manifest.parent.mkdir()
    unlisted = "tests/test_unlisted.py"
    for path in ["tests/test_run.py", "tests/test_support.py", unlisted]:
        (tmp_path / path).touch()
    manifest.write_text(
        "# [run]\ntests/test_run.py\n# [support]\ntests/test_support.py\n# [held]\n",
        encoding="utf-8",
    )
    _git(tmp_path, "init")
    _git(tmp_path, "add", "tests")
    runner_temp = tmp_path / "runner"
    env = {
        **os.environ,
        "MANIFEST": "tests/machinery_tests.txt",
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"])),
        "RUNNER_TEMP": str(runner_temp),
    }

    refused = subprocess.run(
        ["bash", "-c", step], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert f"::error file=tests/machinery_tests.txt::{unlisted!r} needs" in refused.stdout
    assert not (runner_temp / "pytest" / "all-run-files").exists()

    with manifest.open("a", encoding="utf-8") as handle:
        handle.write(f"# {unlisted}: needs a fixture absent from this checkout.\n")
    accepted = subprocess.run(
        ["bash", "-c", step], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert (runner_temp / "pytest" / "all-run-files").read_text(encoding="utf-8") == "tests/test_run.py\n"


def test_shard_killed_at_its_time_limit_names_the_test_it_was_running(tmp_path: Path) -> None:
    """Defect class: a shard cancelled mid-test leaves no record of the test that used up its time.

    Runs the recorder exactly as tests.yml writes it, kills pytest inside a test, then runs the
    workflow's own minimal-mount sandboxed report step, verifying that it survives unreadable
    records, escapes log commands, hides host socket directories and runner command files from a
    compromised reporter, and publishes both reporter streams as inert plain text under
    ::stop-commands::.
    """
    import shutil

    steps = yaml.safe_load((REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]["pytest"]["steps"]
    run = {step["name"]: step for step in steps if "name" in step}
    recorder = run["pytest"]["run"].split("machinery_ci_recorder.py\" <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    repo_dir = tmp_path / "repo"
    runner_temp = tmp_path / "runner-temp"
    repo_dir.mkdir()
    runner_temp.mkdir()
    (repo_dir / "machinery_ci_recorder.py").write_text(recorder, encoding="utf-8")
    tests = repo_dir / "tests"
    tests.mkdir()
    hostile = "##[error] ~~~ **bold** [link](https://example.com)"
    (tests / "test_stuck.py").write_text(
        "import threading\nfrom pathlib import Path\n\nimport pytest\n\ndef test_quick():\n    pass\n\n"
        f"@pytest.mark.parametrize('n', [1], ids=[{hostile!r}])\ndef test_never_ends(n):\n"
        "    Path('entered').touch()\n    threading.Event().wait(60)\n", encoding="utf-8")
    (tests / "pytest_shard_weights.json").write_text(json.dumps({"tests/test_stuck.py": 0}), encoding="utf-8")
    work = runner_temp / "pytest"
    work.mkdir()
    progress = work / "progress.jsonl"
    killed = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-p", "machinery_ci_recorder", "-p", "no:cacheprovider", "-q",
         f"--rootdir={repo_dir}", "--junitxml", str(work / "pytest.xml"), "tests/test_stuck.py"],
        cwd=repo_dir, env={**os.environ, "PYTHONPATH": str(repo_dir), "MACHINERY_CI_PROGRESS": str(progress)},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    entered = threading.Event()

    def watch() -> None:
        while killed.poll() is None and not entered.wait(0.05):
            if (repo_dir / "entered").exists():
                entered.set()

    watcher = threading.Thread(target=watch)
    watcher.start()
    watcher.join(timeout=60)
    killed.kill()
    output, _ = killed.communicate(timeout=30)
    assert entered.is_set(), output
    assert not (work / "pytest.xml").exists()

    report = run["Files that outgrew their weight"]
    assert report["if"] == "always()"
    # Provision a real isolated venv carrying lu_machinery, matching tests.yml's installed wheel.
    venv_dir = runner_temp / "test-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv_dir)], check=True, timeout=30)
    venv_python = venv_dir / "bin" / "python"
    site_packages = Path(
        subprocess.check_output(
            [str(venv_python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True, timeout=30,
        ).strip()
    )
    import lu_machinery

    shutil.copytree(Path(lu_machinery.__file__).resolve().parent, site_packages / "lu_machinery")
    # Put a trusted `python` symlink on PATH pointing to the same runtime as the venv.
    path_bin = tmp_path / "path-bin"
    path_bin.mkdir()
    (path_bin / "python").symlink_to(Path(sys.executable).resolve())
    summary = runner_temp / "_runner_file_commands" / "step_summary"
    summary.parent.mkdir(parents=True)
    outside_target = tmp_path / "outside-summary.md"

    def show() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", report["run"]], cwd=repo_dir, capture_output=True, text=True, timeout=30,
            env={
                **os.environ,
                "PATH": f"{path_bin}:{os.environ.get('PATH', '')}",
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_STEP_SUMMARY": str(summary),
            },
        )

    def stop_window(stdout: str) -> tuple[str, list[str], list[str]]:
        lines = stdout.splitlines()
        start_idx = next(i for i, line in enumerate(lines) if line.startswith("::stop-commands::"))
        token = lines[start_idx].removeprefix("::stop-commands::")
        assert token.startswith("growth-") and len(token) == len("growth-") + 32
        end_idx = lines.index(f"::{token}::", start_idx + 1)
        return token, lines[start_idx + 1 : end_idx], lines[end_idx + 1 :]

    shown = show()
    assert shown.returncode == 0, shown.stdout + shown.stderr
    assert shown.stderr == ""
    _token, inner, after = stop_window(shown.stdout)
    inner_text = "\n".join(inner)
    escaped_hostile = hostile.replace("#", "\\u0023")
    assert f'- still running when the shard stopped: "tests/test_stuck.py::test_never_ends[{escaped_hostile}]", ' in inner_text
    assert "##[" not in inner_text
    assert '- "tests/test_stuck.py": ' in inner_text
    assert "test_quick" not in inner_text
    assert after == []
    assert not summary.exists()

    progress.write_text("5\n", encoding="utf-8")
    unreadable = show()
    assert unreadable.returncode == 0, unreadable.stdout + unreadable.stderr
    assert unreadable.stderr == ""
    _token, err_inner, err_after = stop_window(unreadable.stdout)
    assert any("growth report unavailable: ValueError" in line for line in err_inner)
    assert err_after == ["::warning::the growth report could not be made"]
    assert not summary.exists()

    # Defect class (F6 + F8): a compromised reporter in test-venv must not see GITHUB_STEP_SUMMARY,
    # /run, /var, or /var/run/docker.sock, must not write to host paths, and any workflow commands
    # it emits on stdout or stderr must stay strictly inside ::stop-commands:: as inert text.
    venv_python.unlink()
    venv_python.write_text(
        f"#!{Path(sys.executable).resolve()}\n"
        "import os, sys\n"
        "assert 'GITHUB_STEP_SUMMARY' not in os.environ, os.environ\n"
        f"for absent in ('/run', '/var', '/var/run', '/var/run/docker.sock', {str(summary)!r}, {str(outside_target)!r}):\n"
        "    assert not os.path.exists(absent), f'unexpectedly visible: {absent}'\n"
        f"for target in ({str(summary)!r}, {str(outside_target)!r}, '/in/progress.jsonl', '/in/weights.json'):\n"
        "    try:\n"
        "        open(target, 'w', encoding='utf-8').write('tampered')\n"
        "    except OSError:\n"
        "        continue\n"
        "    sys.exit('unexpected write succeeded: ' + target)\n"
        "sys.stdout.write('::error::injected stdout\\n')\n"
        "sys.stderr.write('::error::injected stderr-no-nl')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    venv_python.chmod(0o755)
    tampered = show()
    assert tampered.returncode == 0, tampered.stdout + tampered.stderr
    assert tampered.stderr == ""
    _token, tam_inner, tam_after = stop_window(tampered.stdout)
    tam_text = "\n".join(tam_inner)
    assert "::error::injected stdout" in tam_text
    assert "::error::injected stderr-no-nl" in tam_text
    assert tam_after == ["::warning::the growth report could not be made"]
    assert not summary.exists()
    assert not outside_target.exists()

    # Defect class (F9): hosted runners install managed CPython under $RUNNER_TEMP/uv-python-dir.
    # The wrapper must allow that runtime directory while still excluding _runner_file_commands.
    hosted_py = runner_temp / "uv-python-dir" / "cpython-3.14-test" / "bin" / "python"
    hosted_py.parent.mkdir(parents=True)
    hosted_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    hosted_py.chmod(0o755)
    (path_bin / "python").unlink()
    (path_bin / "python").symlink_to(hosted_py)
    venv_python.write_text(
        "#!/bin/sh\n"
        f"if [ -e \"{summary}\" ] || [ -e /run ] || [ -e /var/run/docker.sock ]; then exit 2; fi\n"
        f"if [ ! -f \"{hosted_py}\" ]; then exit 3; fi\n"
        "echo hosted-uv-python-dir-ok\n",
        encoding="utf-8",
    )
    venv_python.chmod(0o755)
    hosted = show()
    assert hosted.returncode == 0, hosted.stdout + hosted.stderr
    assert hosted.stderr == ""
    _token, hosted_inner, hosted_after = stop_window(hosted.stdout)
    assert "hosted-uv-python-dir-ok" in hosted_inner
    assert hosted_after == []
    assert not summary.exists()


def test_long_neighbouring_tests_start_first_on_different_workers(tmp_path: Path) -> None:
    """Defect class: long tests that sit together run one after another on one worker while the others stand idle."""
    steps = yaml.safe_load((REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]["pytest"]["steps"]
    run = next(step["run"] for step in steps if step.get("name") == "pytest")
    recorder = run.split("machinery_ci_recorder.py\" <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    (tmp_path / "machinery_ci_recorder.py").write_text(recorder, encoding="utf-8")
    (tmp_path / "test_order.py").write_text(
        "import os\nfrom pathlib import Path\n\nimport pytest\n\n\ndef note(name):\n"
        "    with Path(os.environ['PYTEST_XDIST_WORKER']).open('a') as log:\n        log.write(name + '\\n')\n\n\n"
        "@pytest.mark.parametrize('n', range(9))\ndef test_quick(n):\n    note('quick')\n\n\n"
        "@pytest.mark.timeout(300)\n@pytest.mark.parametrize('n', range(2))\ndef test_long(n):\n    note(f'long-{n}')\n",
        encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "machinery_ci_recorder", "-p", "no:cacheprovider", "-q",
         "-n", "2", "--dist=worksteal", "-o", "timeout=120", f"--rootdir={tmp_path}", "test_order.py"],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(tmp_path)}, capture_output=True, text=True, timeout=90,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    logs = {worker: (tmp_path / worker).read_text(encoding="utf-8").split() for worker in ("gw0", "gw1")}
    assert {logs["gw0"][0], logs["gw1"][0]} == {"long-0", "long-1"}  # either worker may be ready first
    assert sorted(logs["gw0"] + logs["gw1"]) == ["long-0", "long-1"] + ["quick"] * 9


def test_long_tests_of_one_file_share_no_worker_across_rounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a worker gets two of a file's longest tests, one per dealing round, and outlasts the others."""
    import importlib.util
    from types import SimpleNamespace

    steps = yaml.safe_load((REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]["pytest"]["steps"]
    run = next(step["run"] for step in steps if step.get("name") == "pytest")
    source = tmp_path / "machinery_ci_recorder_deal.py"
    source.write_text(run.split("machinery_ci_recorder.py\" <<'PY'\n", 1)[1].split("\nPY\n", 1)[0], encoding="utf-8")
    spec = importlib.util.spec_from_file_location(source.stem, source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class Item:
        def __init__(self, name: str, limit: int | None) -> None:
            self.name, self.limit = name, limit

        def get_closest_marker(self, _name: str) -> object:
            return self.limit and SimpleNamespace(args=(self.limit,))

    # As the scanner file has them: eight tests under one limit, the slow ones third, fourth and eighth.
    # A shorter-limit neighbour before them must not shift the deal.
    items = [Item("other", 300), *(Item(f"scan-{n}", 1800) for n in range(1, 9)), *(Item("quick", None) for _ in range(31))]
    before = sorted(item.name for item in items)
    monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", "4")
    module.recorder.pytest_collection_modifyitems(SimpleNamespace(getini=lambda _name: "120"), items)

    assert sorted(item.name for item in items) == before
    blocks = [[item.name for item in items[start:start + 10]] for start in range(0, 40, 10)]  # xdist's first deal
    slow = [[name for name in block if name in {"scan-3", "scan-4", "scan-8"}] for block in blocks]
    assert max(map(len, slow)) == 1, slow


def test_progress_recording_io_error_does_not_fail_pytest_outcomes(tmp_path: Path) -> None:
    """Defect class: an OSError opening or flushing progress.jsonl aborts pytest outcome hooks."""
    import errno
    import importlib.util
    from types import SimpleNamespace

    steps = yaml.safe_load((REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]["pytest"]["steps"]
    run = {step["name"]: step for step in steps if "name" in step}
    recorder_src = run["pytest"]["run"].split("machinery_ci_recorder.py\" <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    mod_path = tmp_path / "machinery_ci_recorder_probe.py"
    mod_path.write_text(recorder_src, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("machinery_ci_recorder_probe", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    registered: list[str] = []
    fake_config = SimpleNamespace(pluginmanager=SimpleNamespace(register=lambda _p, name: registered.append(name)))
    old_env = os.environ.get("MACHINERY_CI_PROGRESS")
    try:
        os.environ["MACHINERY_CI_PROGRESS"] = str(tmp_path / "missing-dir" / "progress.jsonl")
        mod.pytest_configure(fake_config)
    finally:
        if old_env is None:
            os.environ.pop("MACHINERY_CI_PROGRESS", None)
        else:
            os.environ["MACHINERY_CI_PROGRESS"] = old_env
    assert registered == ["machinery-recorder"]
    assert mod.recorder.progress is None

    class _FullDisk:
        def __init__(self) -> None:
            self.writes = 0

        def write(self, _data: str) -> int:
            self.writes += 1
            raise OSError(errno.ENOSPC, "No space left on device")

        def flush(self) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        def close(self) -> None:
            pass

    broken = _FullDisk()
    mod.recorder.progress = broken
    pass_report = SimpleNamespace(
        nodeid="tests/test_ok.py::test_pass", when="call", duration=0.1, failed=False, skipped=False, outcome="passed"
    )
    mod.recorder.pytest_runtest_logreport(pass_report)
    assert mod.recorder.progress is None
    assert mod.recorder.results["tests/test_ok.py::test_pass"] == "passed"
    assert broken.writes == 1
    # Subsequent events stay silent and do not touch the disabled handle.
    mod.recorder.pytest_runtest_logstart("tests/test_ok.py::test_next", ("tests/test_ok.py", 1, "test_next"))
    assert broken.writes == 1


def test_growth_report_separates_a_grown_file_from_a_slow_runner(tmp_path: Path) -> None:
    """Defect class: a slow runner makes every file look grown and hides the one that did."""
    from lu_machinery.ci.split_tests import growth_report

    weights = {f"tests/test_{number}.py": 10.0 for number in range(12)}
    seconds = {name: 15.0 for name in weights} | {"tests/test_3.py": 90.0, "tests/test_new.py": 30.0}
    events = [[f"{name}::test_x", "call", value] for name, value in seconds.items()]
    # test_5 started at 100 and spent 2 s in setup; 45 s more have passed by 147.
    events += [["tests/test_5.py::test_y", "start", 100.0], ["tests/test_5.py::test_y", "setup", 2.0]]
    progress = tmp_path / "progress.jsonl"
    progress.write_text("".join(json.dumps(event) + "\n" for event in events) + '["tests/test_3.py::cut', encoding="utf-8")
    assert growth_report(progress, weights, now=147.0) == [
        "13 file(s) ran 332 test-seconds against 120 recorded; runner pace 1.50x the weights.",
        '- still running when the shard stopped: "tests/test_5.py::test_y", 45.0s so far',
        '- "tests/test_3.py": 90.0s run, 10.0s recorded, +50.0s at this pace',
        '- "tests/test_5.py": 62.0s run, 10.0s recorded, +31.3s at this pace',
        '- "tests/test_new.py": 30.0s run, no recorded weight, +20.0s at this pace',
    ]


def test_selection_names_only_manifest_run_files(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    """Defect class: PR selection runs a test file the pytest job never runs.

    A [support] file that names a changed path is not selected, while a [run] file that
    names it is; a changed [support] file selects the [run] file that names it.
    """
    python, _wheel = installed
    reader = 'TARGETS = ("scripts/runner.py", "tests/test_support_reader.py")\n\ndef test_ok():\n    assert TARGETS\n'
    root, env = _product(tmp_path, "alpha", extra={
        "tests/machinery_tests.txt": "\n".join([
            "# [run]", *FILES, "tests/test_run_reader.py", "# [support]", "tests/test_support_reader.py", "# [held]",
        ]) + "\n",
        "tests/test_run_reader.py": reader,
        "tests/test_support_reader.py": reader,
    })
    code = "import json; from lu_machinery.ci.pr_affected_tests import plan; print(json.dumps(plan('HEAD^1', 'HEAD')))"
    plan = _run(python, tmp_path, env, "-c", code)
    assert plan.returncode == 0, plan.stderr
    assert json.loads(plan.stdout)["run_files"] == ["tests/test_alpha.py", "tests/test_run_reader.py"]
    _git(root, "checkout", "-b", "support")
    (root / "tests/test_support_reader.py").write_text(reader + "# changed\n", encoding="utf-8")
    _git(root, "commit", "-am", "support change")
    _git(root, "checkout", "main")
    _git(root, "merge", "--no-ff", "support", "-m", "PR candidate")
    plan = _run(python, tmp_path, env, "-c", code)
    assert plan.returncode == 0, plan.stderr
    assert json.loads(plan.stdout)["run_files"] == ["tests/test_alpha.py", "tests/test_run_reader.py"]


def test_installed_catalogue_reads_the_product_owner_registries(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    """Owner keys come from the tree the index holds, so a valid catalogue searches complete.

    Reading lu_machinery/config/ from the product index fails, which marks every search
    incomplete (catalogue_invalid) and every hit uncatalogued. Machinery's own checkout keeps
    its registries under lu_machinery/config/; an untracked scripts/ there must not move them.
    """
    root, env = _product(tmp_path, "alpha")
    machinery = tmp_path / "machinery-checkout"
    (machinery / "scripts").mkdir(parents=True)
    (machinery / "scripts" / "untracked.py").write_text("", encoding="utf-8")
    _git(machinery, "init", "-b", "main")
    for key, value in (("user.name", "CI fixture"), ("user.email", "ci@example.com"),
                       ("commit.gpgsign", "false"), ("core.hooksPath", "/dev/null")):
        _git(machinery, "config", key, value)
    entry = {"kind": "doc_family", "purpose": "fixture documents", "lifecycle": "active",
             "query": [{"surface": "git_grep", "how": "git grep -n -i -F <term> -- docs"}],
             "content_searchable": True}
    catalogue = {
        "schema_version": 1,
        "denominator": {"tracked_roots": ["docs", "registry", "curriculum/l2-uk-en/evidence"],
                        "local_store_root": "data"},
        "status_mapping": {"current": "active", "historical": "archive", "superseded": "superseded"},
        "entries": [
            {**entry, "id": "knowledge", "paths": ["docs/knowledge/**"], "keywords": ["catalogue"],
             "owner": "docs-knowledge"},
            {**entry, "id": "guide", "paths": ["docs/guide/**"], "keywords": ["workflow"], "owner": "infra-harness"},
        ],
        "residual": [],
    }
    for checkout, tree in ((root, "scripts"), (machinery, "lu_machinery")):
        files = {
            f"{tree}/config/issue_streams.yaml": "streams:\n  docs-knowledge: {epics: [1]}\n",
            f"{tree}/config/area_assignments.yaml": "assignments:\n  infra-harness: {slots: []}\n",
            "docs/knowledge/catalogue.schema.json": json.dumps({"type": "object"}),
            "docs/knowledge/catalogue.yaml": json.dumps(catalogue),
            "docs/guide/workflow.md": "# Workflow\nThe release workflow lands one change at a time.\n",
        }
        for name, content in files.items():
            (checkout / name).parent.mkdir(parents=True, exist_ok=True)
            (checkout / name).write_text(content, encoding="utf-8")
            _git(checkout, "add", name)
        _git(checkout, "commit", "-m", "catalogue")
        result = _run(installed[0], tmp_path, {**env, "LU_PRODUCT_ROOT": str(checkout)},
                      "-m", "lu_machinery.docs.find", "workflow", "--json", "--repo", str(checkout))
        assert result.returncode == 0, result.stdout + result.stderr
        found = json.loads(result.stdout)
        assert found["coverage"]["incomplete"] is False, (tree, found["coverage"]["incomplete_reasons"])
        assert found["coverage"]["catalogue_errors"] == 0
        assert found["hits"] and {hit["status"] for hit in found["hits"]} == {"current"}, found["hits"]


@pytest.mark.parametrize("variant", ["alpha", "beta"])
@pytest.mark.parametrize(("missing", "module", "arguments", "diagnostic"), [
    ("ci/pr-affected-guards.txt", "ci.pr_affected_tests", [], "stage=test_plan"),
    ("ci/pytest-file-durations.json", "ci.pr_affected_tests", [], "stage=test_plan"),
    ("ci/pytest-file-durations.json", "ci.split_tests", ["split", "--shard", "1", "--of", "3"], "FileNotFoundError"),
    ("ci/history-tests.txt", "ci.split_tests", ["split", "--shard", "1", "--of", "3"], "FileNotFoundError"),
    ("ci/large_files_allowlist.txt", "ci.check_large_files", ["--changed-vs-base", "HEAD^1"], "Allowlist file not found"),
    ("lint/mypy_baseline.json", "lint.mypy_ratchet", [], "mypy ratchet could not run"),
    ("lint/boundary_baseline.json", "lint.boundary_ratchet", [], "boundary ratchet could not run"),
    ("config/package_boundary.yaml", "lint.boundary_ratchet", [], "boundary ratchet could not run"),
    ("config/stack_pins.yaml", "ci.stack_currency_report", ["collect", "--out", "missing-report.json"], "stack pins file could not be read"),
    ("config/stack_pins.yaml", "ci.stack_currency_report", ["render", "--report", "report.json", "--body-out", "missing-body.md"], "stack pins file could not be read"),
])
def test_deleted_product_data_never_uses_wheel_defaults(
    tmp_path: Path, installed: tuple[Path, Path], variant: str,
    missing: str, module: str, arguments: list[str], diagnostic: str,
) -> None:
    """Missing required census inputs must fail even with a real installed wheel."""
    _root, env = _product(tmp_path, variant, missing=missing)
    (tmp_path / "report.json").write_text('{"rows": []}', encoding="utf-8")
    result = _run(installed[0], tmp_path, env, "-m", f"lu_machinery.{module}", *arguments,
                  stdin="\n".join(FILES) + "\n")
    assert result.returncode != 0, result.stdout + result.stderr
    assert diagnostic in result.stdout + result.stderr


def test_lock_only_diff_requires_full_suite(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    """Defect class: a machinery lock bump misses consumers of packaged data in PR CI."""
    python, _wheel = installed
    consumer = "from lu_machinery.ci import gate\n\ndef test_ok():\n    assert gate\n"
    root, env = _product(tmp_path, "alpha", extra={
        "tests/test_beta.py": consumer, "requirements-machinery.lock": "old\n",
    })
    _git(root, "checkout", "-b", "lock")
    (root / "requirements-machinery.lock").write_text("new\n", encoding="utf-8")
    _git(root, "commit", "-am", "lock only")
    _git(root, "checkout", "main")
    _git(root, "merge", "--no-ff", "lock", "-m", "PR candidate")
    code = "import json; from lu_machinery.ci.pr_affected_tests import plan; print(json.dumps(plan('HEAD^1', 'HEAD')))"
    result = _run(python, tmp_path, env, "-c", code)
    assert result.returncode == 0, result.stderr
    selected = json.loads(result.stdout)
    assert selected["changed_test_files"] == []
    assert selected["importing_test_files"] == []
    assert selected["reason"] == "pytest infrastructure changed"
    event = Path(env["GITHUB_EVENT_PATH"])
    payload = json.loads(event.read_text())
    payload["pull_request"]["head"]["sha"] = _git(root, "rev-parse", "lock")
    event.write_text(json.dumps(payload))
    env["GITHUB_SHA"] = _git(root, "rev-parse", "HEAD")
    scope = _run(python, root, {**env, "GITHUB_OUTPUT": str(tmp_path / "scope-output")},
                 "-m", "lu_machinery.ci.gate", "--pr-scope")
    assert scope.returncode == 0, scope.stderr
    assert scope.stdout == "full-suite=true\n"


def test_lu12914_f1_guard_list_names_the_stub_provider_dispatcher_module() -> None:
    """Defect class: a conftest Path(__file__).with_name copy is invisible to affected-test selection.

    LU12914-F1. Installed pytest deletes the checkout package and passes no product
    root, so the committed list is read from Git. ``tests/dispatcher/test_core_worktree_entry.py``
    is product-owned and is not in this tree, so the machinery list names the module that is.
    """
    text = subprocess.check_output(
        ["git", "show", "HEAD:lu_machinery/ci/pr-affected-guards.txt"],
        cwd=REPO, text=True, timeout=30,
    )
    assert "tests/dispatcher/test_task_store_records.py" in text.splitlines()


def test_lock_only_diff_needs_no_distribution_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: lock classification unnecessarily depends on distribution metadata."""
    import importlib.metadata
    from importlib.metadata import PackageNotFoundError

    from lu_machinery.ci import components
    from lu_machinery.ci import pr_affected_tests as affected

    def absent(_name: str) -> None:
        raise PackageNotFoundError(_name)

    monkeypatch.setattr(components, "python_sources", dict)
    monkeypatch.setattr(components, "tracked_paths", list)
    monkeypatch.setattr(importlib.metadata, "files", absent)
    assert affected.infrastructure_changed(["requirements-machinery.lock"])
    assert affected.infrastructure_changed(["requirements-dev.txt"])
    assert affected.infrastructure_changed(["uv.lock"])
    assert affected.importing_tests({"requirements-machinery.lock"}, set(), "HEAD", {}) == ([], [], [])


@pytest.fixture
def overflow_import_plan(tmp_path: Path, installed: tuple[Path, Path]) -> dict:
    python, _wheel = installed
    root, env = _product(tmp_path, "alpha", extra={
        "tests/test_beta.py": "def test_ok():\n    from scripts import runner\n    assert runner\n",
        "scripts/unrelated.py": "VALUE = 1\n",
        "tests/test_delta.py": "from scripts import unrelated\n\ndef test_ok():\n    assert unrelated\n",
        "tests/test_epsilon.py": "def test_ok():\n    assert True\n",
        "scripts/ci/pytest-file-durations.json": json.dumps({
            **dict(zip(FILES, (100, 1, 450, 2), strict=True)), "tests/test_epsilon.py": 1,
        }),
    })
    base = _git(root, "rev-parse", "HEAD^1")
    (root / "tests/test_gamma.py").write_text("def test_changed():\n    assert True\n", encoding="utf-8")
    (root / "tests/test_epsilon.py").write_text("def test_changed():\n    assert True\n", encoding="utf-8")
    _git(root, "commit", "-am", "change a test too slow for the remaining PR budget")
    code = (
        "import json, sys; from lu_machinery.ci.pr_affected_tests import plan; "
        "print(json.dumps(plan(sys.argv[1], 'HEAD')))"
    )
    result = _run(python, tmp_path, env, "-c", code, base)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_changed_test_budget_overflow_still_selects_function_from_import(overflow_import_plan: dict) -> None:
    """Defect class: an over-budget changed test suppresses an affordable function-level importer."""
    assert overflow_import_plan["importing_test_files"] == ["tests/test_beta.py"]
    assert overflow_import_plan["run_files"] == [
        "tests/test_alpha.py", "tests/test_beta.py", "tests/test_epsilon.py",
    ]
    assert overflow_import_plan["deferred_files"] == ["tests/test_gamma.py"]
    assert overflow_import_plan["estimate_seconds"] == 162
    assert overflow_import_plan["estimate_seconds"] <= overflow_import_plan["safe_budget_seconds"]


def test_changed_test_budget_overflow_keeps_unrelated_test_unselected(overflow_import_plan: dict) -> None:
    """Control: recovering the importer budget must not select a test of an unrelated module."""
    assert "tests/test_delta.py" not in overflow_import_plan["run_files"]
    assert "tests/test_delta.py" not in overflow_import_plan["importing_test_files"]
    assert "tests/test_delta.py" not in overflow_import_plan["deferred_files"]


def test_direct_importers_and_text_readers_share_extra_budget(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    """Defect classes: budget displaces direct importers, or import scanning misses subprocess execution."""
    python, _wheel = installed
    direct = "tests/test_direct.py"
    cheap_reader = "tests/test_cheap_reader.py"
    expensive_reader = "tests/test_expensive_reader.py"
    shared = "tests/subdir/test_shared.py"
    subprocess_test = "tests/test_subprocess.py"
    oversized_test = "tests/test_slow_subprocess.py"
    subprocess_source = (
        "import subprocess\nimport sys\n\n"
        "def test_entry_point():\n"
        "    subprocess.run([sys.executable, '-c', "
        '''"import runpy; runpy.run_module('scripts.runner')"], check=True)\n'''
    )
    root, env = _product(tmp_path, "alpha", extra={
        direct: "from scripts import runner\n",
        cheap_reader: "TARGET = 'scripts/runner.py'\n",
        expensive_reader: "TARGET = 'scripts/runner.py'\n",
        subprocess_test: subprocess_source,
        oversized_test: subprocess_source,
        "tests/subdir/conftest.py": "from scripts import runner\n",
        shared: "def test_ok():\n    assert True\n",
        "scripts/ci/pytest-file-durations.json": json.dumps({
            FILES[0]: 345, direct: 58.5, cheap_reader: 2, expensive_reader: 59, shared: 6,
            subprocess_test: 190, oversized_test: 1211,
        }),
    })
    base = _git(root, "rev-parse", "HEAD^1")
    code = (
        "import json, sys; from lu_machinery.ci.pr_affected_tests import plan; "
        "print(json.dumps(plan(sys.argv[1], 'HEAD')))"
    )
    result = _run(python, tmp_path, env, "-c", code, base)
    assert result.returncode == 0, result.stderr
    record = json.loads(result.stdout)
    assert record["run_files"] == [FILES[0], cheap_reader, direct]
    assert record["deferred_files"] == [shared, expensive_reader]
    assert record["estimate_seconds"] == 465.5
    assert record["timeout_seconds"] == 550
    shard_code = (
        "import json, sys; from lu_machinery.ci.pr_affected_tests import plan; "
        "print(json.dumps(plan(sys.argv[1], 'HEAD', required_tests=())))"
    )
    result = _run(python, tmp_path, env, "-c", shard_code, base)
    assert result.returncode == 0, result.stderr
    sharded = json.loads(result.stdout)
    assert sharded["execution_test_files"] == [oversized_test, subprocess_test]
    assert sharded["shards"] == [[FILES[0]], [cheap_reader, direct, subprocess_test]]
    assert sharded["shard_estimates"] == [405, 310.5]
    assert sharded["oversized_files"] == {oversized_test: 1211}
    assert oversized_test in sharded["deferred_files"]


def test_two_edge_importer_uses_only_remaining_pr_budget(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    """Defect class: a test of an indirect importer is absent from the PR plan."""
    python, _wheel = installed
    reader = "tests/test_reader.py"
    indirect = "tests/test_indirect.py"
    expensive = "tests/test_expensive.py"
    shared = "tests/direct/test_shared.py"
    _, env = _product(tmp_path, "alpha", extra={
        "scripts/reader.py": "from scripts import runner\n",
        "scripts/wrapper.py": "from scripts import reader\n",
        reader: "TARGET = 'scripts/runner.py'\n",
        indirect: "from scripts import reader\n",
        expensive: "from scripts import reader\n",
        "tests/test_three_edges.py": "from scripts import wrapper\n",
        "tests/direct/conftest.py": "from scripts import runner\n",
        "tests/indirect/conftest.py": "from scripts import reader\n",
        shared: "def test_ok():\n    assert True\n",
        "tests/indirect/test_shared.py": "def test_ok():\n    assert True\n",
        "scripts/ci/pytest-file-durations.json": json.dumps({
            FILES[0]: 345, shared: 1, reader: 59, indirect: 0.5, expensive: 1.75,
            "tests/test_three_edges.py": 0.1, "tests/indirect/test_shared.py": 0.1,
        }),
    })
    code = "import json; from lu_machinery.ci.pr_affected_tests import plan; print(json.dumps(plan('HEAD^1', 'HEAD')))"
    result = _run(python, tmp_path, env, "-c", code)
    assert result.returncode == 0, result.stderr
    record = json.loads(result.stdout)
    assert record["run_files"] == [shared, FILES[0], indirect, reader]
    assert record["deferred_files"] == [expensive]
    assert record["estimate_seconds"] == 465.5


def test_selection_refuses_a_third_party_import_in_the_receipt_gate_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a diff adding a module-level third-party import to integration_sweep passes
    PR CI selection, although the receipt gate's contract test runs it in a subprocess the import
    scan cannot see, so the broken contract first fails in the merge group (PR 1134)."""
    from lu_machinery.ci.pr_affected_tests import plan

    root = tmp_path / "machinery"
    root.mkdir()
    # This checkout's own package, from Git: the installed pytest job removes the worktree copy.
    archive = subprocess.run(["git", "archive", "--format=tar", "HEAD", "lu_machinery"],
                             cwd=REPO, check=True, capture_output=True, timeout=60).stdout
    subprocess.run(["tar", "-x", "-C", str(root)], input=archive, check=True, timeout=60)
    (root / "lu_machinery/ci/pr-affected-guards.txt").write_text(FILES[0] + "\n", encoding="utf-8")
    (root / "lu_machinery/ci/pytest-file-durations.json").write_text(json.dumps({FILES[0]: 1}), encoding="utf-8")
    (root / "tests").mkdir()
    (root / FILES[0]).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    # The package's contract tests must be tracked test files; stubs stand in for them.
    from lu_machinery.ci.pr_affected_tests import IMPORT_TIME_CONTRACTS

    for name in {test for *_, tests in IMPORT_TIME_CONTRACTS for test in tests}:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    shared_hook = root / "agents_extensions/shared/hooks/tool_names.py"
    shared_hook.parent.mkdir(parents=True, exist_ok=True)
    shared_hook.write_text("TOOL = 'ok'\n", encoding="utf-8")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "CI fixture")
    _git(root, "config", "user.email", "ci@example.com")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.hooksPath", "/dev/null")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "machinery base")
    base = _git(root, "rev-parse", "HEAD")
    (root / FILES[0]).write_text("def test_changed():\n    assert True\n", encoding="utf-8")
    _git(root, "commit", "-qam", "unrelated change")
    benign = _git(root, "rev-parse", "HEAD")
    sweep = root / "lu_machinery/orchestration/integration_sweep.py"
    source = sweep.read_text(encoding="utf-8")
    sweep.write_text(source + "\n# A change inside the receipt gate's closure.\n", encoding="utf-8")
    _git(root, "commit", "-qam", "comment in the receipt gate closure")
    inside = _git(root, "rev-parse", "HEAD")
    # Defect class (PR1160-F1): non-string sys.path entries (e.g. Path.cwd()) must be ignored during
    # _NamespacePath recalculation after importlib.invalidate_caches(), matching CPython PathFinder.
    canary = root / "lu_machinery/review/contract_canary.py"
    canary_source = canary.read_text(encoding="utf-8")
    canary.write_text(
        canary_source
        + "\nimport importlib as _imp, importlib.resources as _res, pathlib as _pl, sys as _sys\n"
        + "assert _res.files('agents_extensions.shared').is_dir()\n"
        + "_sys.path.extend([_pl.Path.cwd(), None, 123, b'/tmp'])\n"
        + "_imp.invalidate_caches()\n"
        + "assert _res.files('agents_extensions.shared.hooks').is_dir()\n",
        encoding="utf-8",
    )
    _git(root, "commit", "-qam", "non-string sys.path entry before namespace resource recalculation")
    ns_recalc = _git(root, "rev-parse", "HEAD")
    canary.write_text(canary_source, encoding="utf-8")
    sweep.write_text(source + "\nimport jsonschema  # noqa: E402\n", encoding="utf-8")
    _git(root, "commit", "-qam", "module-level third-party import")
    candidate = _git(root, "rev-parse", "HEAD")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    # The fixture itself selects cleanly: only the import breaks the contract.
    assert plan(base, benign, importers=False)["run_files"] == [FILES[0]]
    # A change in a contract's closure runs that contract's real test, which the import scan cannot see.
    selected = plan(base, inside, importers=False)
    assert selected["contract_test_files"] == ["tests/test_installed_root_contract.py"]
    assert "tests/test_installed_root_contract.py" in selected["run_files"]
    # Namespace resource recalculation ignores non-string sys.path entries and selects the contract test.
    recalc_plan = plan(base, ns_recalc, importers=False)
    assert recalc_plan["contract_test_files"] == ["tests/test_installed_root_contract.py"]
    with pytest.raises(ValueError, match=(
        r"contract canary receipt gate: lu_machinery/orchestration/integration_sweep\.py:\d+ imports jsonschema at import time"
    )):
        plan(base, candidate, importers=False)

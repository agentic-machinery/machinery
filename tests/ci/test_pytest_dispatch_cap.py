"""Bounded invariant selections bypass contention; full-tree runs stay locked (#9670)."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lu_machinery.ci import pytest_dispatch_cap
from lu_machinery.ci.pytest_dispatch_cap import (
    DISPATCH_TASK_ENV,
    FULL_SUITE_BUSY,
    LOCK_ENV,
    PRODUCT_UNRESOLVED,
    is_full_suite,
    repository_root,
)
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import build_host_layout

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("registered", [True, False], ids=["registered-product", "unregistered"])
def test_repository_root_checks_the_running_interpreter(tmp_path: Path, registered: bool) -> None:
    """Defect classes: refusing a bound product interpreter or admitting an unregistered interpreter."""
    host = build_host_layout(tmp_path)
    if registered:
        host.data["products"]["public"]["python"] = sys.executable
        host.write()
    product = Path(host.data["repos"]["public"])
    with patch.dict(os.environ, host.env, clear=True):
        if registered:
            assert repository_root(product) == product
            assert "LU_PRODUCT_ROOT" not in os.environ
        else:
            with pytest.raises(pytest.UsageError) as refused:
                repository_root(product)
            assert str(refused.value) == PRODUCT_UNRESOLVED


@pytest.mark.parametrize(("raw", "expected"), [
    ("tests", True), (".", True), ("tests/ci", False), ("{product}/tests", True), ("{product}/tests/ci", False)])
def test_the_product_and_the_current_checkout_are_both_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool,
) -> None:
    """Defect class: a worker on another repository runs that repository's whole tree without the full-suite lock."""
    monkeypatch.setattr(pytest_dispatch_cap, "repository_root", lambda _directory: tmp_path)
    path = raw.format(product=tmp_path)
    checkout = Path(__file__).resolve().parents[2]
    assert pytest_dispatch_cap.path_covers_full_suite(path, invocation_dir=checkout) is expected


@pytest.mark.parametrize("paths", [[], ["."], ["tests"], [str(_REPO_ROOT / "tests")]])
@pytest.mark.parametrize(
    ("markexpr", "keyword", "expected"),
    [
        ("repo_wide", "", False),
        (" repo_wide ", "", False),
        ("repo_wide", "some_invariant", False),
        ("", "", True),
        ("", "some_invariant", True),
        ("not atlas_release", "", True),
        ("not repo_wide", "", True),
        ("repo_wide or slow", "", True),
        ("repo_wide and slow", "", True),
        ("unknown_marker", "", True),
    ],
)
def test_full_tree_filter_classification(paths: list[str], markexpr: str, keyword: str, expected: bool) -> None:
    paths = [str(_REPO_ROOT / "tests") if Path(path).is_absolute() else path for path in paths]
    source = SimpleNamespace(ARGS="args", TESTPATHS="testpaths")
    config = SimpleNamespace(
        args_source=source.ARGS if paths else source.TESTPATHS,
        ArgsSource=source,
        invocation_params=SimpleNamespace(dir=_REPO_ROOT),
        option=SimpleNamespace(markexpr=markexpr, keyword=keyword),
        getoption=lambda name: paths if name == "file_or_dir" else pytest.fail(f"unexpected option: {name}"),
    )
    assert is_full_suite(config) is expected


@pytest.mark.parametrize(
    ("args", "expected_passes"),
    [
        (["-m", "repo_wide"], 2),
        (["-m", "repo_wide", "-k", "first"], 1),
        (["-m", "repo_wide", "-p", "xdist", "-n", "2"], 2),
        ([], 0),
        (["-k", "first"], 0),
        (["-m", "not repo_wide"], 0),
        (["-m", "repo_wide or slow"], 0),
        (["-m", "unknown_marker"], 0),
    ],
)
def test_selection_while_another_full_suite_holds_lock(tmp_path: Path, args: list[str], expected_passes: int) -> None:
    """Exercise real pytest hooks with a held lock, including the xdist controller."""
    scripts = (_REPO_ROOT / "scripts").as_posix()
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\n"
        "testpaths = ['tests']\n"
        f"pythonpath = ['{scripts}']\n"
        "addopts = '-p lu_machinery.ci.pytest_dispatch_cap'\n"
        "markers = ['repo_wide', 'slow']\n",
        encoding="utf-8",
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_sample.py").write_text(
        "import fcntl\n"
        "import os\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "\n"
        "def record_execution(name):\n"
        "    with open(os.environ['LU_PYTEST_FULL_SUITE_LOCK'], 'r') as lock:\n"
        "        with pytest.raises(BlockingIOError):\n"
        "            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    Path(name).touch()\n"
        "\n"
        "@pytest.mark.repo_wide\n"
        "def test_first():\n"
        "    record_execution('ran-first')\n"
        "\n"
        "@pytest.mark.repo_wide\n"
        "def test_second():\n"
        "    record_execution('ran-second')\n"
        "\n"
        "@pytest.mark.slow\n"
        "def test_unmarked():\n"
        "    record_execution('ran-unmarked')\n",
        encoding="utf-8",
    )
    lock_path = tmp_path / "full-suite.lock"
    env = os.environ.copy()
    env.update(
        {
            DISPATCH_TASK_ENV: "impl-9670-probe",
            LOCK_ENV: str(lock_path),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_PLUGINS": "lu_machinery.ci.pytest_dispatch_cap",
        }
    )
    for name in ("PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "PYTEST_XDIST_TESTRUNUID"):
        env.pop(name, None)
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    combined = completed.stdout + completed.stderr
    if expected_passes:
        assert completed.returncode == 0, combined
        assert f"{expected_passes} passed" in completed.stdout, combined
        assert FULL_SUITE_BUSY not in combined
    else:
        assert completed.returncode == pytest.ExitCode.USAGE_ERROR, combined
        assert FULL_SUITE_BUSY in combined
    assert len(list(tmp_path.glob("ran-*"))) == expected_passes
    assert not (tmp_path / "ran-unmarked").exists()


def test_session_exception_is_not_attributed_to_the_cap(tmp_path: Path) -> None:
    """An error raised inside the session propagates with no teardown warning naming the cap.

    Worker-side report: pytest's ``tmp_path`` teardown raised ``KeyError`` on a
    ``StashKey`` after a SIGINT, and the old-style wrapper's ``get_result()``
    made pluggy blame ``ci.pytest_dispatch_cap``.
    """
    scripts = (_REPO_ROOT / "scripts").as_posix()
    (tmp_path / "boom_plugin.py").write_text(
        "def pytest_cmdline_main(config):\n    raise KeyError('session-boom')\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.update({"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONPATH": f"{scripts}{os.pathsep}{tmp_path}"})
    for name in (DISPATCH_TASK_ENV, "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_XDIST_WORKER"):
        env.pop(name, None)
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "lu_machinery.ci.pytest_dispatch_cap", "-p", "boom_plugin", "-q"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    combined = completed.stdout + completed.stderr
    assert completed.returncode != 0, combined
    assert "session-boom" in combined, combined
    assert "PluggyTeardownRaisedWarning" not in combined, combined


@pytest.fixture(autouse=True)
def _configured_test_roots(configured_roots, monkeypatch):
    """Configure roots only for this module and its inherited child environment."""
    monkeypatch.setattr(sys.modules[__name__], "_REPO_ROOT", configured_roots.product)
    return configured_roots

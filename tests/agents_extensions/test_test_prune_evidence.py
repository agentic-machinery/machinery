"""The test-prune evidence tool never turns missing or partial evidence into a deletion candidate."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from coverage import CoverageData

from lu_machinery.common.repo_root import machinery_path


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(
        name, machinery_path(f"agents_extensions/shared/skills/test-prune/scripts/{file}")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


evidence = _load("test_prune_evidence_tool", "prune_evidence.py")
plugin = _load("test_prune_pytest_plugin", "prune_pytest_plugin.py")

SOURCE = "/repo/pkg/mod.py"


def _coverage(path: Path, arcs_by_test: dict[str, set[tuple[int, int]]], source: str = SOURCE) -> Path:
    data = CoverageData(basename=str(path))
    for test, arcs in arcs_by_test.items():
        data.set_context(test)
        data.add_arcs({source: arcs})
    data.write()
    return path


def _junit(path: Path, tests: list[str]) -> Path:
    cases = []
    for node in tests:
        file, name = node.split("::")
        classname = file.removesuffix(".py").replace("/", ".")
        cases.append(f'<testcase classname="{classname}" name="{name}" file="{file}" time="0.1"/>')
    path.write_text(f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>", encoding="utf-8")
    return path


def test_empty_coverage_test_is_never_a_deletion_candidate(tmp_path):
    """Defect class: a test with no measured arc, or whose work runs partly in a child process, has
    an empty or partial covered set that is vacuously a subset of every other test's, so it would be
    reported redundant although coverage never saw what it checks."""
    full = "tests/test_m.py::test_full"
    no_arc = "tests/test_m.py::test_runs_only_unmeasured_code"
    child = "tests/test_m.py::test_starts_a_child"
    subset = "tests/test_m.py::test_measured_subset"
    data = _coverage(tmp_path / "cov", {
        full: {(-1, 1), (1, 2), (2, 3), (3, -1)},
        child: {(-1, 1), (1, 2)},
        subset: {(-1, 1), (1, 2)},
    })
    # The worker saw two starts: a Python child, measured under the test (pid 11), and the system git.
    processes = tmp_path / "processes.jsonl"
    processes.write_text(
        json.dumps({"pid": 10, "test": None, "spawns": [[child, "python", False], [child, "git", True]]})
        + "\n"
        + json.dumps({"pid": 11, "test": child, "spawns": []})
        + "\n",
        encoding="utf-8",
    )
    junit = _junit(tmp_path / "pytest.xml", [full, no_arc, child, subset])

    tests = evidence.redundancy(data, [processes], [junit], max_dominator_checks=50)["tests"]

    assert tests[no_arc]["coverage_evidence"] == "unknown_no_measured_arc"
    assert tests[child]["coverage_evidence"] == "unknown_spawned_child"
    assert (tests[child]["measured_processes"], tests[child]["child_programs"]) == (1, ["git", "python"])
    for unknown in (no_arc, child):
        assert tests[unknown]["coverage_candidate"] is False
        assert tests[unknown]["dominated_by"] is None
        assert tests[unknown]["removable_by_coverage"] is False
    # The control: the same arcs measured in-process are a candidate, so the refusal above is not vacuous.
    assert tests[subset]["dominated_by"] == full
    assert tests[subset]["removable_by_coverage"] is True


def test_only_a_child_that_runs_the_system_git_binary_counts_as_running_no_project_code(tmp_path):
    """Defect class: a child that is not the system git binary (a stand-in script named git such as
    the repository's git shim, a Python hook git runs, any other program) is taken to run none of the
    project's code, so a test whose work runs in that child is judged on its in-process arcs alone
    and reported redundant."""
    found = shutil.which("git")
    assert found, "the test needs the system git on PATH"
    # The positive candidates have no symbolic link on them (PATH may reach git through a linked /bin).
    real = os.path.realpath(found)
    root = tmp_path.resolve()
    system_git = plugin._system_git()
    stand_in = tmp_path / "bin" / "git"
    stand_in.parent.mkdir()
    stand_in.write_text("#!/bin/sh\nexec python3 -c 'import lu_machinery'\n", encoding="utf-8")
    stand_in.chmod(0o755)
    linked = tmp_path / "linked"
    linked.symlink_to(Path(real).parent)
    # The paths a start tries, in PATH order as subprocess builds them: the first executable file runs.
    first_found = (os.fsencode(root / "no-such-dir" / "git"), os.fsencode(real))
    shadowed = (os.fsencode(stand_in), os.fsencode(real))
    runs = {
        "system": plugin._runs_system_git(first_found, system_git),
        "stand_in": plugin._runs_system_git(shadowed, system_git),
        "relative": plugin._runs_system_git((b"git",), system_git),
        "no_git_known": plugin._runs_system_git(first_found, None),
        # Git here, but a link can resolve differently in the child (/proc/self is the child itself).
        "through_a_link": plugin._runs_system_git((os.fsencode(linked / "git"),), system_git),
        "process_local": plugin._runs_system_git((b"/proc/self/root" + os.fsencode(real),), system_git),
    }
    assert runs == dict.fromkeys(runs, False) | {"system": True}

    full = "tests/test_m.py::test_full"
    git_only = "tests/test_m.py::test_starts_only_git"
    stand_in_git = "tests/test_m.py::test_starts_a_stand_in_named_git"
    hooked = "tests/test_m.py::test_git_runs_a_python_hook"
    mixed = "tests/test_m.py::test_starts_git_and_python"
    subset = {(-1, 1), (1, 2)}
    data = _coverage(
        tmp_path / "cov",
        {
            full: {(-1, 1), (1, 2), (2, 3), (3, -1)},
            git_only: subset,
            stand_in_git: subset,
            hooked: subset,
            mixed: subset,
        },
    )
    processes = tmp_path / "processes.jsonl"
    spawns = [
        [git_only, "git", runs["system"]],
        [stand_in_git, "git", runs["stand_in"]],
        [hooked, "git", runs["system"]],
        [mixed, "git", runs["system"]],
        [mixed, "python", False],
    ]
    processes.write_text(
        json.dumps({"pid": 10, "test": None, "spawns": spawns})
        + "\n"
        # The hook git started was measured under its test.
        + json.dumps({"pid": 11, "test": hooked, "spawns": []})
        + "\n",
        encoding="utf-8",
    )
    junit = _junit(tmp_path / "pytest.xml", [full, git_only, stand_in_git, hooked, mixed])

    report = evidence.redundancy(data, [processes], [junit], max_dominator_checks=50)
    tests = report["tests"]

    assert tests[git_only]["git_only_child"] is True
    assert tests[git_only]["coverage_evidence"] == "measured"
    assert tests[git_only]["dominated_by"] == full
    for unknown in (stand_in_git, hooked, mixed):
        assert tests[unknown]["git_only_child"] is False
        assert tests[unknown]["coverage_evidence"] == "unknown_spawned_child"
        assert tests[unknown]["coverage_candidate"] is False
        assert tests[unknown]["dominated_by"] is None
    assert (report["summary"]["child_starting"], report["summary"]["child_git_only"]) == (4, 1)


def test_dominance_needs_superset_of_arcs_not_only_lines(tmp_path):
    """Defect class: the only test that takes a branch covers no line another test misses, so a
    line-based subset check calls it redundant and deleting it loses the branch."""
    both_ways = "tests/test_m.py::test_takes_the_skip_branch"
    main_path = "tests/test_m.py::test_main_path"
    # Lines 1-4 for both; only `both_ways` jumps from line 2 straight to line 4.
    data = _coverage(tmp_path / "cov", {
        main_path: {(-1, 1), (1, 2), (2, 3), (3, 4), (4, -1)},
        both_ways: {(-1, 1), (1, 2), (2, 4), (4, -1)},
    })
    junit = _junit(tmp_path / "pytest.xml", [both_ways, main_path])

    tests = evidence.redundancy(data, [], [junit], max_dominator_checks=50)["tests"]

    assert tests[both_ways]["unique_arcs"] == 1
    assert tests[both_ways]["coverage_candidate"] is False
    assert tests[both_ways]["dominated_by"] is None
    assert tests[both_ways]["removable_by_coverage"] is False


FAKE_PYTEST = """
import pathlib, sys, time
module, original, mode = sys.argv[1:4]
report = next(a.split("=", 1)[1] for a in sys.argv[4:] if a.startswith("--junitxml="))
if pathlib.Path(module).read_bytes() == pathlib.Path(original).read_bytes():
    pathlib.Path(report).write_text(
        '<testsuite><testcase classname="tests.test_m" name="test_a" file="tests/test_m.py"/></testsuite>')
    sys.exit(0)
pathlib.Path(original).with_name("saw-mutant").write_text("yes")
if mode == "timeout":
    time.sleep(60)
sys.exit(3)
"""


@pytest.mark.parametrize("mode", ["timeout", "crash"])
def test_mutant_restores_module_bytes_after_failing_or_timed_out_run(tmp_path, mode):
    """Defect class: a mutant run that times out or dies without a report leaves the mutated module
    installed, so every later mutant and the after-score measure corrupted source."""
    root = tmp_path / "site"
    module = root / "pkg" / "mod.py"
    module.parent.mkdir(parents=True)
    source = "def f(x):\n    if x > 0:\n        return x + 1\n    return 0\n"
    module.write_text(source, encoding="utf-8")
    original = tmp_path / "original.py"
    original.write_bytes(module.read_bytes())
    data = _coverage(tmp_path / "cov", {"tests/test_m.py::test_a": {(-1, 1), (1, 2), (2, 3), (3, -1), (2, 4), (4, -1)}},
                     source=str(module.resolve()))
    fake = tmp_path / "fake_pytest.py"
    fake.write_text(FAKE_PYTEST, encoding="utf-8")
    out = tmp_path / "mutate.json"

    code = evidence.main([
        "mutate", "--package-root", str(root), "--package", "pkg", "--coverage", str(data),
        "--modules", "1", "--per-module", "2", "--timeout", "1",
        "--pytest-command", shlex.join([sys.executable, str(fake), str(module), str(original), mode]),
        "--out", str(out),
    ])

    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    expected = "killed_timeout" if mode == "timeout" else "killed_no_report"
    assert [m["status"] for m in report["mutants"]] == [expected, expected]
    assert (tmp_path / "saw-mutant").read_text() == "yes"  # the mutants were really installed
    assert module.read_bytes() == original.read_bytes()
    assert not list((module.parent / "__pycache__").glob("mod.*.pyc"))

"""PR selection keeps importers of a changed module, for every import form.

Defect class: importers bound through ``from package import submodule`` and the
other denominator forms (``import a.b.c``, ``from a.b.c import name``, and a
relative import in a test package) are dropped from the PR selection.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

# Above the one-job fill (about 330s once the guard is paid) and inside one shard
# (406s of file time). The fill defers it; six shards can still hold it.
_IMPORTER_SECONDS = 350

_FORMS = (
    ("import_module", "pkg/sub/mod.py", "tests/pkg/test_mod.py", "import pkg.sub.mod\n"),
    ("from_package_import_submodule", "pkg/sub/mod.py", "tests/pkg/test_mod.py", "from pkg.sub import mod\n"),
    ("from_module_import_name", "pkg/sub/mod.py", "tests/pkg/test_mod.py", "from pkg.sub.mod import VALUE\n"),
    ("relative_submodule", "tests/rel/mod.py", "tests/rel/test_mod.py", "from . import mod\n"),
)


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", f"--git-dir={root / '.git'}", f"--work-tree={root}", *args],
        cwd=root, text=True, stderr=subprocess.STDOUT, timeout=30,
    ).strip()


def _repo(tmp_path: Path, module: str, importer: str, source: str) -> tuple[str, str]:
    """A two-commit checkout whose only change is ``module``, imported by ``importer``."""
    root = tmp_path / "repo"
    files = {
        module: "VALUE = 1\n",
        importer: source,
        "tests/test_guard.py": "def test_ok():\n    return None\n",
        "lu_machinery/ci/pr-affected-guards.txt": "tests/test_guard.py\n",
        "lu_machinery/ci/pytest-file-durations.json": json.dumps({
            "tests/test_guard.py": 1,
            importer: _IMPORTER_SECONDS,
        }),
    }
    if module.startswith("tests/"):
        files[str(Path(module).parent / "__init__.py")] = ""
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "CI fixture")
    _git(root, "config", "user.email", "ci@example.com")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.hooksPath", "/dev/null")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / module).write_text("VALUE = 2\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "change the module")
    return base, _git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize(("form", "module", "importer", "source"), _FORMS, ids=[item[0] for item in _FORMS])
def test_plan_selects_importers_for_every_import_form_missed_submodule_from_import(
    form: str,
    module: str,
    importer: str,
    source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred direct importer of a changed module stays in the PR shard selection."""
    for name in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT", "GIT_CONFIG",
    ):
        monkeypatch.delenv(name, raising=False)
    base, head = _repo(tmp_path, module, importer, source)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path / "repo"))
    from lu_machinery.ci.pr_affected_tests import plan

    record = plan(base, head, required_tests=())
    assert importer in record["run_files"], form


@pytest.mark.parametrize(("tools", "guards", "moved"), [
    pytest.param({"big": (6, 400), "small": (1, 400)}, 1, {"tools/big.sh"}, id="costliest_first"),
    pytest.param({name: (1, 360) for name in "abcdefg"}, 1, {"tools/a.sh"}, id="deferred_changed_test_is_not_blamed"),
    pytest.param({"big": (7, 400)}, 1, {"tools/big.sh"}, id="one_file_exceeds_the_shards"),
    pytest.param({"big": (1, 400)}, 7, set(), id="guards_alone_exceed_the_shards"),
])
def test_shard_refusal_names_the_changes_whose_move_makes_the_rest_fit(
    tools: dict[str, tuple[int, int]], guards: int, moved: set[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a refused PR gets no split advice, or advice that names an innocent file, names nothing,
    or leaves a rest that is refused again."""
    root = tmp_path / "repo"
    heavy = "tests/test_heavy.py"  # changed, but too slow for the fill beside a guard: always deferred
    durations = {heavy: 405} | {f"tests/test_guard_{number}.py": 400 if guards > 1 else 1 for number in range(guards)}
    files = {path: "def test_ok():\n    return None\n" for path in durations}
    files["lu_machinery/ci/pr-affected-guards.txt"] = "".join(f"{path}\n" for path in durations if path != heavy)
    for tool, (count, seconds) in tools.items():
        files[f"tools/{tool}.sh"] = "true\n"
        for number in range(count):
            files[test := f"tests/test_{tool}_{number}.py"] = f"import subprocess\nTOOL = 'tools/{tool}.sh'\n"
            durations[test] = seconds
    files["lu_machinery/ci/pytest-file-durations.json"] = json.dumps(durations)

    def commit(changes: dict[str, str]) -> str:
        for name, content in changes.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(content, encoding="utf-8")
        _git(root, "add", ".")
        _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null",
             "commit", "-m", "change")
        return _git(root, "rev-parse", "HEAD")

    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    root.mkdir()
    _git(root, "init", "-b", "main")
    base = commit(files)
    head = commit({f"tools/{tool}.sh": "false\n" for tool in tools} | {heavy: "def test_changed():\n    return None\n"})
    from lu_machinery.ci.pr_affected_tests import plan

    with pytest.raises(ValueError, match="required PR test paths exceed") as refusal:
        plan(base, head, required_tests=())
    message = str(refusal.value)
    assert {path for path in files if json.dumps(path) in message} == moved
    assert ("Split this PR" in message) is bool(moved)
    assert ("even on its own" in message) is any(count > 6 for count, _ in tools.values())
    if moved:
        assert plan(base, commit({path: files[path] for path in moved}), required_tests=())["run_files"]


@pytest.mark.parametrize("flags", [[], ["--repo-wide"]])
def test_the_run_uses_and_records_every_processor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
    """Defect class: a fixed worker count leaves processors idle, or the proof names another count than the run used."""
    from lu_machinery.ci import pr_affected_tests as module

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": "h"}, "base": {"sha": "b"}}}), encoding="utf-8")
    for name, value in {"GITHUB_EVENT_PATH": str(event), "EVENT_NAME": "pull_request", "GITHUB_SHA": "m",
                        "GITHUB_REF": "refs/pull/1/merge"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr("sys.argv", ["pr_affected_tests", *flags])
    monkeypatch.setattr(module, "product_root", lambda: tmp_path)
    monkeypatch.setattr(module, "event_tier", lambda *_args: "admission")
    monkeypatch.setattr(module, "git", lambda *args: b"m\n" if args[0] == "rev-parse" else b"b h\n")
    monkeypatch.setattr(module, "plan", lambda *_args, **_kwargs: {
        "run_files": ["tests/test_a.py"], "timeout_seconds": 480, "guards_exceed_safe_budget": False, "deferred_files": [],
        "reason": None, "estimate_seconds": 1, "unknown_duration_files": [], "deleted_test_files": []})
    monkeypatch.setattr(module.os, "process_cpu_count", lambda: 7)
    started: list[str] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if "pytest" in argv:
            started.append(argv[argv.index("-n") + 1])
            junit = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--junitxml="))
            Path(junit).write_text('<testsuites><testsuite><testcase name="a"/></testsuite></testsuites>', encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.chdir(tmp_path)
    assert module.main() == 0
    record = json.loads(next((tmp_path / "ci-artifacts").glob("*.json")).read_text(encoding="utf-8"))
    assert (started, record["workers"]) == (["7"], 7)

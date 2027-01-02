"""PR selection covers folder readers and importers of a changed module.

Defect class: importers bound through ``from package import submodule`` and the
other denominator forms (``import a.b.c``, ``from a.b.c import name``, and a
relative import in a test package) are dropped from the PR selection.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections import Counter
from pathlib import Path, PurePosixPath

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


@pytest.mark.parametrize(("changed", "reader"), [
    ("lu_machinery/ci/cloud_tests.sh", "tests/hygiene/test_path_safety.py"),
    ("lu_machinery/lib/new.bash", "tests/hygiene/test_path_safety.py"),
    ("lu_machinery/config/new.yaml", "tests/config_layer/test_config_layer.py"),
    ("agents_extensions/shared/skills/new/references/example.md", "tests/dispatcher/test_drive_epic_review_docs.py"),
    ("agents_extensions/shared/prompts/new.md", "tests/agents_extensions/test_skill_instruction_routes.py"),
    ("lu_machinery/sub/new.py", "tests/lint/test_state_path_literals.py"),
    ("lu_machinery/schemas/new.schema.json", "tests/dispatcher/test_codex_read_only_scratch.py"),
    ("lu_machinery/api/dashboards/new.html", "tests/api/test_route_contracts.py"),
    ("packaging/systemd/new.timer", "tests/packaging/test_systemd_templates.py"),
    ("drill/clean-machine/fixtures/new.txt", "tests/drill/test_clean_machine_kit.py"),
])
def test_folder_reader_runs_in_pr_shards_even_for_infrastructure_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str, reader: str,
) -> None:
    """A file discovered by enumeration has no import or literal dependency on its reader."""
    from lu_machinery.ci.pr_affected_tests import plan

    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    base, head = _repo(tmp_path, changed, reader, "def test_sweep(): pass\n")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path / "repo"))
    record = plan(base, head, required_tests=())
    assert sum(shard.count(reader) for shard in record["shards"]) == 1
    assert reader not in plan(head, head, required_tests=())["run_files"]


@pytest.mark.parametrize("path", ["tests/test_guard.py", "tests/pkg/test_mod.py"])
def test_overflowing_recorded_duration_rejects_guard_or_importer_as_invalid(tmp_path, monkeypatch, path):
    from lu_machinery.ci.pr_affected_tests import plan

    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    base, head = _repo(tmp_path, *_FORMS[0][1:])
    root = tmp_path / "repo"
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    table = root / "lu_machinery/ci/pytest-file-durations.json"
    durations = json.loads(table.read_text(encoding="utf-8"))
    durations[path] = 10**400
    table.write_text(json.dumps(durations), encoding="utf-8")

    with pytest.raises(ValueError, match="invalid recorded duration"):
        plan(base, head, required_tests=())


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


def test_deferred_importers_resolve_candidate_stems_at_most_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A wide change must not repeat candidate ownership lookups for each module."""
    from lu_machinery.ci import pr_affected_tests

    modules = [f"pkg/module_{i:02}.py" for i in range(32)]
    edges = [(f"tests/test_importer_{i:02}_{j}.py", module) for i, module in enumerate(modules) for j in range(8)]
    deferred = [path for path, _ in edges]
    candidates = set(deferred)
    resolutions: Counter[str] = Counter()

    def observe_stem_resolution(path: str) -> PurePosixPath:
        if path in candidates:
            resolutions[path] += 1
        return PurePosixPath(path)

    monkeypatch.setattr(pr_affected_tests, "PurePosixPath", observe_stem_resolution)
    durations = {path: 405.0 for path in deferred}
    admitted = pr_affected_tests._admit_deferred_direct_importers(
        set(), deferred, edges, set(modules), durations, 405.0,
    )
    assert admitted == {f"tests/test_importer_{i:02}_0.py" for i in range(6)}
    assert max(resolutions.values(), default=0) <= 1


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

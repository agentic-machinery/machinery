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


def test_shard_refusal_names_the_change_that_must_move_to_another_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: the planner refuses a PR without saying which change to split off, or names one that
    does not make the rest fit."""
    root = tmp_path / "repo"
    names = {f"tests/test_big_{number}.py": "tools/big.sh" for number in range(6)}
    names["tests/test_small.py"] = "tools/small.sh"
    files = {path: f"import subprocess\nTOOL = {target!r}\n" for path, target in names.items()} | {
        "tools/big.sh": "true\n",
        "tools/small.sh": "true\n",
        "tests/test_guard.py": "def test_ok():\n    return None\n",
        "lu_machinery/ci/pr-affected-guards.txt": "tests/test_guard.py\n",
        "lu_machinery/ci/pytest-file-durations.json": json.dumps(dict.fromkeys(names, 400) | {"tests/test_guard.py": 1}),
    }
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content, encoding="utf-8")
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    _git(root, "init", "-b", "main")

    def commit() -> str:
        _git(root, "add", ".")
        _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null",
             "commit", "-m", "change")
        return _git(root, "rev-parse", "HEAD")

    base = commit()
    from lu_machinery.ci.pr_affected_tests import plan

    (root / "tools/small.sh").write_text("false\n", encoding="utf-8")
    small_only = commit()
    (root / "tools/big.sh").write_text("false\n", encoding="utf-8")
    both = commit()
    with pytest.raises(ValueError, match="Split this PR") as refusal:
        plan(base, both, required_tests=())
    assert "tools/big.sh" in str(refusal.value)
    assert "tools/small.sh" not in str(refusal.value)
    _git(root, "checkout", "-q", small_only)
    assert plan(base, small_only, required_tests=())["run_files"] == ["tests/test_guard.py", "tests/test_small.py"]

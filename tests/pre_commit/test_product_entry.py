"""Defect-class coverage for product pre-commit entry-point worktree resolution."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from lu_machinery.common import repo_root
from lu_machinery.pre_commit import product_entry


def _git(cwd: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_product_entry_hook_runs_against_committing_worktree_not_host_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a product entry-point hook writes into the host product checkout
    instead of the committing worktree (or accepts an unrelated/spoofed checkout).
    """
    primary = tmp_path / "product"
    primary.mkdir()
    _git(primary, "init")
    _git(primary, "config", "user.name", "Test Author")
    _git(primary, "config", "user.email", "test@example.invalid")

    module_leaf = f"hook_target_{uuid.uuid4().hex}"
    scripts_dir = primary / "scripts"
    (scripts_dir / "build").mkdir(parents=True)
    (scripts_dir / "demo").mkdir(parents=True)
    (scripts_dir / "__init__.py").write_text("", encoding="utf-8")
    (scripts_dir / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (scripts_dir / "demo" / f"{module_leaf}.py").write_text(
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[2]\n"
        "def main(argv: list[str]) -> int:\n"
        "    if argv != ['--write']:\n"
        "        return 2\n"
        "    (ROOT / 'artifact.txt').write_text(f'{ROOT}|{Path.cwd().resolve()}\\n', encoding='utf-8')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    entry_file = primary / product_entry.ENTRY_POINTS_REL
    entry_file.write_text(
        json.dumps(
            {
                "schema": product_entry.SCHEMA,
                "schema_version": product_entry.SCHEMA_VERSION,
                "origin": product_entry.ENTRY_POINTS_REL,
                "entry_points": {
                    "demo-hook": {
                        "entry_point": f"scripts.demo.{module_leaf}:main",
                        "argv": ["--write"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    primary_artifact = primary / "artifact.txt"
    primary_artifact.write_text("host-primary-initial\n", encoding="utf-8")
    _git(primary, "add", ".")
    _git(primary, "commit", "-m", "initial product checkout")

    worktree = tmp_path / "worktree"
    _git(primary, "worktree", "add", "-b", "wt-branch", str(worktree), "HEAD")
    wt_gitdir = (worktree / ".git").read_text(encoding="utf-8").split(":", 1)[1].strip()
    worktree_artifact = worktree / "artifact.txt"
    worktree_artifact.chmod(0o644)
    primary_artifact.chmod(0o444)

    monkeypatch.setenv(repo_root.PRODUCT_ROOT_ENV, str(primary))
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(var, raising=False)
    for name in [name for name in sys.modules if name == "scripts" or name.startswith("scripts.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    before_modules = set(sys.modules)
    importlib.invalidate_caches()

    try:
        # 1. Committing inside the linked worktree with Git's hook GIT_DIR writes only the worktree.
        monkeypatch.chdir(worktree)
        monkeypatch.setenv("GIT_DIR", wt_gitdir)
        assert product_entry.run_entry_point("demo-hook") == 0
        expected_root = worktree.resolve()
        assert worktree_artifact.read_text(encoding="utf-8") == f"{expected_root}|{expected_root}\n"
        assert primary_artifact.read_text(encoding="utf-8") == "host-primary-initial\n"

        # 2. Explicit GIT_WORK_TREE + GIT_DIR from outside the worktree still targets the worktree and restores cwd.
        worktree_artifact.write_text("reset\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GIT_WORK_TREE", str(worktree))
        monkeypatch.setenv("GIT_DIR", wt_gitdir)
        assert product_entry.run_entry_point("demo-hook") == 0
        assert Path.cwd().resolve() == tmp_path.resolve()
        assert worktree_artifact.read_text(encoding="utf-8") == f"{expected_root}|{expected_root}\n"
        assert primary_artifact.read_text(encoding="utf-8") == "host-primary-initial\n"

        # 3. Unrelated repository refuses fail-closed with EntryPointError.
        unrelated = tmp_path / "unrelated"
        unrelated.mkdir()
        _git(unrelated, "init")
        monkeypatch.delenv("GIT_WORK_TREE", raising=False)
        monkeypatch.delenv("GIT_DIR", raising=False)
        monkeypatch.chdir(unrelated)
        with pytest.raises(product_entry.EntryPointError, match="does not belong to bound product repository"):
            product_entry.run_entry_point("demo-hook")

        # 4. Spoofed GIT_DIR pointing at the bound product with GIT_WORK_TREE pointing elsewhere refuses.
        decoy = tmp_path / "decoy"
        decoy.mkdir()
        monkeypatch.setenv("GIT_DIR", str(primary / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
        with pytest.raises(product_entry.EntryPointError, match="not a valid Git checkout"):
            product_entry.run_entry_point("demo-hook")

        # 5. Mismatched GIT_DIR (primary's gitdir while committing in linked worktree) refuses.
        monkeypatch.delenv("GIT_WORK_TREE", raising=False)
        monkeypatch.chdir(worktree)
        monkeypatch.setenv("GIT_DIR", str(primary / ".git"))
        with pytest.raises(product_entry.EntryPointError, match="GIT_DIR"):
            product_entry.run_entry_point("demo-hook")

        # 6. Running inside .git metadata refuses.
        monkeypatch.delenv("GIT_DIR", raising=False)
        monkeypatch.chdir(primary / ".git")
        with pytest.raises(product_entry.EntryPointError, match=r"inside \.git metadata"):
            product_entry.run_entry_point("demo-hook")
    finally:
        primary_artifact.chmod(0o644)
        for name in set(sys.modules) - before_modules:
            if name == "scripts" or name.startswith("scripts."):
                sys.modules.pop(name, None)

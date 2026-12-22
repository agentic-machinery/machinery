"""The pull request size budget: what counts, when it fails a PR, and that PR CI runs it."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from lu_machinery.ci import pr_size_warning
from lu_machinery.config_layer import load_config

REPO = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo, check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()


@pytest.fixture
def change(tmp_path: Path):
    """Commit files with the given line counts on a base; return (repo, base, head)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    def commit(files: dict[str, int | bytes]) -> tuple[Path, str, str]:
        for name, content in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else b"line\n" * content)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "change")
        return repo, base, _git(repo, "rev-parse", "HEAD")

    return commit


def test_only_code_lines_spend_the_budget(change) -> None:
    """Defect: learner content, data, lockfiles, generated files or tests inflate a small code change,
    or a binary file hides the lines beside it."""
    repo, base, head = change({
        "lu_machinery/a.py": 7, "docs/guide.md": 2, "logo.png": b"\0\1\2",
        "curriculum/a1/lesson.md": 900, "plans/a1-drafts/lesson.md": 900, "src/content/docs/k8s/module.md": 900,
        "data/lexicon/words.json": 900, "uv.lock": 900,
        "site/package-lock.json": 900, "lu_machinery/lint/mypy_baseline.json": 900, "tests/test_a.py": 11,
    })
    size = pr_size_warning.measure(repo, base, head, exclude=load_config("review_size_budget.yaml").data["exclude"])
    assert (size["changed_code_lines"], size["changed_test_lines"]) == (9, 11)
    assert size["excluded_files"]["configured"] == 7


@pytest.mark.parametrize(
    ("mode", "lines", "body", "enforce", "code", "level"),
    [
        ("warn", 6, None, True, 0, "warning"),
        ("block", 3, None, True, 0, "warning"),
        ("block", 6, None, True, 1, "error"),
        ("block", 6, None, False, 0, "warning"),
        ("block", 2, None, True, 0, "notice"),
        ("block", 6, "Size justification: one generated table", True, 0, "warning"),
        ("block", 6, "Size justification:", True, 1, "error"),
    ],
)
def test_mode_decides_whether_an_oversized_pr_fails(
    change, tmp_path: Path, monkeypatch, capsys, mode, lines, body, enforce, code, level
) -> None:
    """Defect: a warning fails a PR, or block mode lets an unexplained oversized PR through."""
    repo, base, head = change({"a.py": lines})
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": base}, "head": {"sha": head}, "body": body}}))
    config = {"mode": mode, "warn_code_lines": 2, "block_code_lines": 5, "exclude": []}
    monkeypatch.setattr(pr_size_warning, "load_config", lambda name: SimpleNamespace(data=config))
    monkeypatch.setattr(sys, "argv", [
        "pr_size_warning", "--repo", str(repo), "--event-path", str(event), "--summary", str(tmp_path / "summary.md"),
        *(["--enforce"] if enforce else []),
    ])
    assert pr_size_warning.main() == code
    assert capsys.readouterr().out.splitlines()[1].startswith(f"::{level} ")


@pytest.mark.parametrize(("mode", "failed"), [("warn", False), ("block", True), (None, True)])
def test_unmeasured_pr_never_passes_an_enforcing_check(mode, failed) -> None:
    """Defect: block mode, or a budget file that cannot be read, reports success without a measurement."""
    unmeasured = {"mode": mode, "status": "unknown", "over_block": None, "justification_present": None}
    assert pr_size_warning.blocks(unmeasured) is failed


def test_pr_ci_enforces_the_budget_before_it_plans_shards() -> None:
    """Defect: setting `mode: block` changes nothing because PR CI does not enforce it."""
    steps = yaml.safe_load((REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]["plan-pr"]["steps"]
    check = next(i for i, step in enumerate(steps) if "lu_machinery.ci.pr_size_warning" in step.get("run", ""))
    assert "--enforce" in steps[check]["run"]
    assert check < next(i for i, step in enumerate(steps) if step.get("id") == "plan")

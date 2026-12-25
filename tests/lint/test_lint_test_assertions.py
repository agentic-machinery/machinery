"""Defect-class tests for lu_machinery.lint.lint_test_assertions root resolution."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from lu_machinery.lint.lint_test_assertions import (
    find_stale_pinned_assertions,
    main,
    scan_file,
)

_FORBIDDEN_TEST_SRC = (
    "def test_stale_stream():\n"
    '    stream = "epic:5555"\n'
    '    assert stream == "epic:5555"\n'
)

_CLEAN_TEST_SRC = (
    "def test_allowed_patterns():\n"
    '    assert "epic:1001" == "epic:1001"\n'
    '    assert "epic:5555" not in "ok"\n'
    '    assert "epic:5555" == "epic:5555"  # noqa: epic-id\n'
)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", str(repo_dir)],
        check=True,
        capture_output=True,
        timeout=30,
    )


def test_missing_cli_path_fails_instead_of_reporting_clean(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class (#2977): a mistyped explicit path is silently ignored."""
    missing = tmp_path / "test_missing.py"
    assert main([str(missing)]) == 2
    output = capsys.readouterr()
    assert str(missing) in output.err
    assert not output.out


def test_peer_git_checkout_outside_product_root_resolves_git_toplevel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (C-12109): peer Git checkout outside LU_PRODUCT_ROOT crashes with ValueError."""
    product_checkout = tmp_path / "product"
    _init_git_repo(product_checkout)
    (product_checkout / "tests").mkdir()
    (product_checkout / "tests" / "test_product_only.py").write_text(
        _FORBIDDEN_TEST_SRC, encoding="utf-8"
    )

    peer_checkout = tmp_path / "hands_run" / "checkout"
    _init_git_repo(peer_checkout)
    peer_test = peer_checkout / "tests" / "sub" / "test_peer.py"
    peer_test.parent.mkdir(parents=True)
    peer_test.write_text(_FORBIDDEN_TEST_SRC, encoding="utf-8")
    clean_test = peer_checkout / "tests" / "test_clean.py"
    clean_test.write_text(_CLEAN_TEST_SRC, encoding="utf-8")

    monkeypatch.setenv("LU_PRODUCT_ROOT", str(product_checkout))
    # Simulate git commit pre-commit hook environment (GIT_DIR=.git relative to checkout).
    monkeypatch.setenv("GIT_DIR", ".git")
    monkeypatch.chdir(peer_checkout)

    # Relative CLI path from peer checkout detects the violation cleanly without ValueError.
    assert main(["tests/sub/test_peer.py"]) == 1
    assert main(["tests/test_clean.py"]) == 0
    findings = find_stale_pinned_assertions(paths=[Path("tests/sub/test_peer.py")])
    assert [(f.path, f.epic_id) for f in findings] == [("tests/sub/test_peer.py", "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture

    # Absolute CLI path from an unrelated cwd still anchors to peer_checkout's Git top-level.
    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    abs_findings = scan_file(peer_test)
    assert [(f.path, f.epic_id) for f in abs_findings] == [("tests/sub/test_peer.py", "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture
    assert main([str(peer_test)]) == 1

    # No-arg scan from a subdirectory of peer_checkout scans peer_checkout, not product_root.
    monkeypatch.chdir(peer_checkout / "tests")
    cwd_findings = find_stale_pinned_assertions()
    assert [(f.path, f.epic_id) for f in cwd_findings] == [("tests/sub/test_peer.py", "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture


def test_product_checkout_and_explicit_root_preserve_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: Git top-level resolution breaks product_root checkouts or --root override."""
    product_checkout = tmp_path / "product"
    _init_git_repo(product_checkout)
    prod_test = product_checkout / "tests" / "test_in_product.py"
    prod_test.parent.mkdir(parents=True)
    prod_test.write_text(_FORBIDDEN_TEST_SRC, encoding="utf-8")

    explicit_root = tmp_path / "custom_root"
    custom_test = explicit_root / "tests" / "test_custom.py"
    custom_test.parent.mkdir(parents=True)
    custom_test.write_text(_FORBIDDEN_TEST_SRC, encoding="utf-8")

    monkeypatch.setenv("LU_PRODUCT_ROOT", str(product_checkout))
    monkeypatch.chdir(product_checkout)

    findings = find_stale_pinned_assertions()
    assert [(f.path, f.epic_id) for f in findings] == [("tests/test_in_product.py", "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture
    assert main(["tests/test_in_product.py"]) == 1

    # Explicit --root overrides both cwd Git top-level and LU_PRODUCT_ROOT.
    override_findings = find_stale_pinned_assertions(repo_root=explicit_root)
    assert [(f.path, f.epic_id) for f in override_findings] == [("tests/test_custom.py", "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture
    assert main(["--root", str(explicit_root)]) == 1


def test_outside_git_repository_falls_back_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: invoking outside Git crashes with ValueError or false-greens without config."""
    other_product = tmp_path / "other_product"
    (other_product / "tests").mkdir(parents=True)
    (other_product / "tests" / "test_other.py").write_text(_FORBIDDEN_TEST_SRC, encoding="utf-8")

    non_git = tmp_path / "non_git_tree"
    plain_test = non_git / "tests" / "test_plain.py"
    plain_test.parent.mkdir(parents=True)
    plain_test.write_text(_FORBIDDEN_TEST_SRC, encoding="utf-8")

    # Outside Git with tests/ under cwd: uses cwd, never forces an unrelated LU_PRODUCT_ROOT.
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(other_product))
    monkeypatch.chdir(non_git)
    assert [(f.path, f.epic_id) for f in scan_file(plain_test)] == [("tests/test_plain.py", "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture
    assert [(f.path, f.epic_id) for f in find_stale_pinned_assertions()] == [("tests/test_plain.py", "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture

    # Outside Git, no tests/ under cwd, LU_PRODUCT_ROOT configured: falls back to LU_PRODUCT_ROOT.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.chdir(empty_dir)
    assert [(f.path, f.epic_id) for f in find_stale_pinned_assertions()] == [("tests/test_other.py", "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture

    # Outside Git, explicit file path with LU_PRODUCT_ROOT unset: scans cleanly without ValueError.
    monkeypatch.delenv("LU_PRODUCT_ROOT", raising=False)
    detached_findings = scan_file(plain_test)
    assert [(f.path, f.epic_id) for f in detached_findings] == [(plain_test.resolve().as_posix(), "epic:5555")]  # allow-hardcoded-epic: assertion-lint-fixture
    assert main([str(plain_test)]) == 1

    # Outside Git, no paths, no tests/ under cwd, LU_PRODUCT_ROOT unset: refuses with exit 2.
    assert main([]) == 2

"""Automated stack-inventory coverage guard for lu_machinery.intake (#3019 Addenda 2 & 3)."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from lu_machinery.intake import stack_inventory


@pytest.mark.repo_wide
def test_machinery_repo_every_derived_component_has_mapped_feed() -> None:
    """Defect class: a new dependency, stack pin, or CI workflow scanner added to machinery lacks a mapped intake feed."""
    checkout_root = Path(__file__).resolve().parents[2]
    report = stack_inventory.build_coverage_report(repo_root=checkout_root)
    assert report["schema"] == "intake-coverage.v1"
    assert report["total"] > 0

    # Verify programmatic derivation covered all key machinery manifest/workflow surfaces.
    sources = {entry["source_file"] for entry in report["entries"]}
    assert "lu_machinery/config/stack_pins.yaml" in sources
    assert "pyproject.toml" in sources
    assert "uv.lock" in sources
    assert ".github/workflows/pins.txt" in sources
    assert any(src.startswith(".github/workflows/") and src.endswith(".yml") for src in sources)

    # Guard: every tracked component in machinery MUST have a mapped feed.
    assert report["unmapped"] == 0, f"Unmapped machinery stack components: {report['unmapped_components']}"


def test_coverage_guard_fails_on_newly_added_unmapped_pin_tool_or_role(tmp_path: Path) -> None:
    """Defect class: coverage guard silently passes when an unmapped stack pin, workflow pin, pre-commit hook, or IaC role is added."""
    repo = tmp_path / "machinery"
    (repo / "lu_machinery" / "config").mkdir(parents=True)
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / "lu_machinery" / "config" / "stack_pins.yaml").write_text(
        "pins:\n"
        "  - name: agy\n    pinned: unknown\n"
        "  - name: brand-new-unwatched-daemon\n    pinned: '1.0.0'\n",
        encoding="utf-8",
    )
    (repo / ".github" / "workflows" / "pins.txt").write_text(
        "RUFF_VERSION=0.15.21\nMYSTERYSCANNER_VERSION=9.9.9\n",
        encoding="utf-8",
    )
    (repo / ".pre-commit-config.yaml").write_text(
        "repos:\n"
        "  - repo: https://github.com/astral-sh/ruff-pre-commit\n"
        "    rev: v0.15.21\n"
        "    hooks:\n"
        "      - id: ruff\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: custom-unmapped-hook\n",
        encoding="utf-8",
    )
    infra = tmp_path / "machinery-infra"
    (infra / "roles" / "fail2ban").mkdir(parents=True)
    (infra / "roles" / "mystery_unmapped_role").mkdir(parents=True)

    report = stack_inventory.build_coverage_report(
        repo_root=repo,
        sibling_repos={"machinery-infra": infra},
    )
    unmapped_names = {row["component"] for row in report["unmapped_components"]}
    assert "brand-new-unwatched-daemon" in unmapped_names
    assert "mysteryscanner" in unmapped_names
    assert "custom-unmapped-hook" in unmapped_names
    assert "mystery_unmapped_role" in unmapped_names

    mapped_names = {row["component"] for row in report["entries"] if row["mapped"]}
    assert {"agy", "ruff", "fail2ban"} <= mapped_names


def test_watch_config_and_inventory_cannot_disagree_on_new_or_invalid_feeds(tmp_path: Path) -> None:
    """Defect class: stack_inventory maps a watch differently from cli_watch or treats an invalid release_watch as mapped."""
    config = tmp_path / "lu_machinery" / "config"
    config.mkdir(parents=True)
    (config / "stack_pins.yaml").write_text(
        "pins:\n"
        "  - name: test-tool\n    release_watch: {github: example/tool}\n"
        "  - name: codex\n    release_watch: {github: invalid}\n"
    )
    good, bad = stack_inventory.extract_stack_pins(tmp_path)
    assert good.mapped and good.feed == "cli-watch:test-tool"
    assert not bad.mapped


def test_coverage_extracts_dpkg_and_package_lock_when_enabled(tmp_path: Path) -> None:
    """Defect class: OS dpkg packages or npm lockfile entries omitted from programmatic full-stack coverage report."""
    repo = tmp_path / "site"
    repo.mkdir()
    (repo / "package-lock.json").write_text(
        json.dumps({"packages": {"": {"version": "1.0.0"}, "node_modules/astro": {"version": "5.1.0"}}}),
        encoding="utf-8",
    )
    fake_dpkg = tmp_path / "fake-dpkg-query"
    fake_dpkg.write_text(
        f"#!{sys.executable}\n"
        "print('openssh\\topenssh-server\\t1:9.9p1-1ubuntu1\\t1:9.9p1-1ubuntu1')\n",
        encoding="utf-8",
    )
    os.chmod(fake_dpkg, stat.S_IRWXU)

    report = stack_inventory.build_coverage_report(
        repo_root=repo,
        include_dpkg=True,
        dpkg_query_bin=str(fake_dpkg),
    )
    assert report["unmapped"] == 0
    by_comp = {row["component"]: row for row in report["entries"]}
    assert by_comp["astro"]["feed"] == "osv:npm"
    assert by_comp["openssh"]["feed"] == "ubuntu-usn"


def test_coverage_falls_back_to_packaged_stack_pins_in_wheel_checkout(tmp_path: Path) -> None:
    """Defect class: installed-wheel runs without a source lu_machinery/ directory omit stack_pins.yaml components."""
    wheel_checkout = tmp_path / "machinery-wheel"
    (wheel_checkout / ".github" / "workflows").mkdir(parents=True)
    (wheel_checkout / "pyproject.toml").write_text('[project]\nname = "lu-machinery"\nrequires-python = ">=3.14"\n', encoding="utf-8")
    report = stack_inventory.build_coverage_report(repo_root=wheel_checkout)
    sources = {row["source_file"] for row in report["entries"]}
    assert "lu_machinery/config/stack_pins.yaml" in sources
    assert "pyproject.toml" in sources
    assert report["unmapped"] == 0


def test_resolve_feed_rejects_url_substring_spoofing_in_pre_commit_repo() -> None:
    """Defect class: incomplete URL substring check in pre-commit-repo mapping accepts spoofed non-GitHub hosts (CodeQL #85)."""
    assert (
        stack_inventory.resolve_feed("https://github.com/astral-sh/ruff-pre-commit", ecosystem="pre-commit-repo")
        == "github-releases:astral-sh/ruff-pre-commit"
    )
    assert (
        stack_inventory.resolve_feed("https://www.github.com/pre-commit/pre-commit-hooks.git", ecosystem="pre-commit-repo")
        == "github-releases:pre-commit/pre-commit-hooks"
    )
    assert stack_inventory.resolve_feed("https://evil.example/github.com/astral-sh/ruff-pre-commit", ecosystem="pre-commit-repo") == ""
    assert stack_inventory.resolve_feed("https://evil-github.com/astral-sh/ruff-pre-commit", ecosystem="pre-commit-repo") == ""
    assert stack_inventory.resolve_feed("javascript://github.com/astral-sh/ruff-pre-commit", ecosystem="pre-commit-repo") == ""

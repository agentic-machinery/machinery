"""Rendered examples and source pointers must survive a package move."""

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest


def _module_help(module: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", module, "--help"], check=False, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("module", [
    "lu_machinery.ci.split_tests",
    "lu_machinery.fleet.hramatka_hygiene_check",
    "lu_machinery.lint.mypy_ratchet",
])
def test_examples_invoke_the_module_that_printed_them(module: str) -> None:
    examples = re.findall(r"\bpython\s+-m\s+([\w.]+)", _module_help(module))
    assert examples and set(examples) == {module}


@pytest.mark.parametrize(("module", "source"), [
    ("lu_machinery.lint.lint_fleet_roster", "model_catalog.yaml"),
    ("lu_machinery.lint.lint_fleet_roster", "fleet_communications.yaml"),
    ("lu_machinery.fleet.hramatka_hygiene_check", "pr_identity.py"),
    ("lu_machinery.lint.mypy_ratchet", "mypy_ratchet.py"),
])
def test_help_source_references_resolve_inside_installed_package(module: str, source: str) -> None:
    package = importlib.util.find_spec(module.split(".")[0])
    assert package and package.submodule_search_locations
    root = Path(next(iter(package.submodule_search_locations))).resolve()
    paths = re.findall(r"[\w./-]+/" + re.escape(source) + r"\b", _module_help(module))
    assert paths
    for path in paths:
        target = (root.parent / path).resolve()
        assert target.is_relative_to(root) and target.is_file(), path

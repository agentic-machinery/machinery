"""PR selection keeps importers of a changed module, for every import form.

Defect class: importers bound through ``from package import submodule`` and the
other denominator forms (``import a.b.c``, ``from a.b.c import name``, and a
relative import in a test package) are dropped from the PR selection.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lu_machinery.ci.components import scan_imports

# PR #2079 merge-base and head. The three-dot diff is the changed-file list the
# selector missed: the tests below import the changed dispatcher modules.
PR_2079_BASE = "24eda1d021ea2690a58ce73f92e3b040bfff00fb"
PR_2079_HEAD = "4d250bcfe0b2544afd389013ccfcac13065615b8"
PR_2079_IMPORTERS = (
    "tests/dispatcher/test_environment.py",
    "tests/dispatcher/test_write_boundary.py",
    "tests/telemetry/test_trace_identity.py",
)

_PKG = {
    "pkg/__init__.py": b"",
    "pkg/sub/__init__.py": b"",
    "pkg/sub/mod.py": b"VALUE = 1\n",
}
_CASES = (
    ("import_module", {**_PKG, "tests/pkg/test_importer.py": b"import pkg.sub.mod\n"}, "pkg/sub/mod.py"),
    (
        "from_package_import_submodule",
        {**_PKG, "tests/pkg/test_importer.py": b"from pkg.sub import mod\n"},
        "pkg/sub/mod.py",
    ),
    (
        "from_module_import_name",
        {**_PKG, "tests/pkg/test_importer.py": b"from pkg.sub.mod import VALUE\n"},
        "pkg/sub/mod.py",
    ),
    (
        "relative_submodule",
        {
            "tests/pkg/__init__.py": b"",
            "tests/pkg/mod.py": b"VALUE = 1\n",
            "tests/pkg/test_importer.py": b"from . import mod\n",
        },
        "tests/pkg/mod.py",
    ),
)


@pytest.mark.parametrize(("form", "sources", "module"), _CASES, ids=[case[0] for case in _CASES])
def test_plan_selects_importers_for_every_import_form_missed_submodule_from_import(
    form: str,
    sources: dict[str, bytes],
    module: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An importer of a changed module stays in the PR shard selection."""
    importer = "tests/pkg/test_importer.py"
    edges = scan_imports(sources, set(sources))["file_edges"]
    assert (importer, module) in edges, form
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(Path(__file__).resolve().parents[2]))
    from lu_machinery.ci import pr_affected_tests

    if form == "from_package_import_submodule":
        record = pr_affected_tests.plan(PR_2079_BASE, PR_2079_HEAD, required_tests=())
        missing = [path for path in PR_2079_IMPORTERS if path not in record["run_files"]]
        assert not missing, missing
    admit = getattr(pr_affected_tests, "_admit_deferred_direct_importers", None)
    assert admit is not None, form
    assert importer in admit(set(), [importer], [(importer, module)], {module}, {}, 1.0), form

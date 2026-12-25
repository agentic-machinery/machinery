"""CLI regression tests for SQLite boundary scan root selection."""

from lu_machinery.hygiene import lint_source_db_writable_connects as lint


def test_cli_scans_invoking_checkout_with_its_own_baseline(tmp_path, monkeypatch, capsys) -> None:
    """Defect class (#3153): an inherited product root hides violations in a peer checkout."""
    primary = tmp_path / "primary"
    checkout = tmp_path / "checkout"
    for root in (primary, checkout):
        (root / "lu_machinery").mkdir(parents=True)
        (root / "pyproject.toml").write_text('[project]\nname = "lu-machinery"\n', encoding="utf-8")
        manifest, baseline = lint.manifest_pair(root)
        manifest.parent.mkdir()
        manifest.write_text("[]", encoding="utf-8")
        baseline.write_text('{"entries": []}', encoding="utf-8")
    bad_file = checkout / "lu_machinery" / "bad.py"
    bad_file.write_text("import sqlite3\nsqlite3.connect('planted.db')\n", encoding="utf-8")

    monkeypatch.setenv("LU_PRODUCT_ROOT", str(primary))
    monkeypatch.chdir(checkout)
    assert lint.main([]) == 1
    assert "lu_machinery/bad.py:2:" in capsys.readouterr().err

"""Unit tests for formal_review_jobs schema migration retention (C-7371)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from lu_machinery.fleet_comms.migrations import MIGRATIONS, apply_migrations


def test_migrations_retain_sealed_column_after_acpx_v3(tmp_path: Path) -> None:
    db = tmp_path / "c.sqlite3"
    conn = sqlite3.connect(str(db))
    assert apply_migrations(conn) == MIGRATIONS[-1].version
    cols = {row[1] for row in conn.execute("PRAGMA table_info(formal_review_jobs)")}
    assert "sealed_verdict_artifact_id" in cols
    conn.close()

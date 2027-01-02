"""Rollout acceptance coverage for the fleet-comms message plane (#5512)."""

from __future__ import annotations

from pathlib import Path

from lu_machinery.fleet_comms.artifacts import ArtifactStore
from lu_machinery.fleet_comms.migrations import MIGRATIONS


def test_schema_v2_contains_rollout_contract_tables_and_columns(tmp_path: Path) -> None:
    """A new plane root migrates to every known schema version before traffic."""
    root = tmp_path / "batch_state" / "fleet-comms" / "v1"
    with ArtifactStore(root=root) as store:
        versions = [
            tuple(row)
            for row in store.connection.execute(
                "SELECT version, name FROM comms_schema_migrations ORDER BY version"
            )
        ]
        tables = {
            str(row[0])
            for row in store.connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        review_columns = {
            str(row[1])
            for row in store.connection.execute("PRAGMA table_info(formal_review_jobs)")
        }
        request_columns = {
            str(row[1]) for row in store.connection.execute("PRAGMA table_info(requests)")
        }

    assert versions == [(migration.version, migration.name) for migration in MIGRATIONS]
    assert {
        "artifacts",
        "comms_messages",
        "comms_schema_migrations",
        "formal_review_attempts",
        "formal_review_jobs",
        "github_publications",
        "requests",
    }.issubset(tables)
    assert {"review_id", "head_sha", "sealed_verdict_artifact_id", "state"}.issubset(
        review_columns
    )
    assert {"request_id", "request_message_id", "completion_state", "state"}.issubset(
        request_columns
    )

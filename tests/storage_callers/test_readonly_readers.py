"""Monitor and Fleet readers open a store only for reading (#9662)."""

import contextlib
import importlib
import sqlite3

import pytest

READERS = (
    "agent_runtime.acpx_discuss",
    "ai_agent_bridge._opencode",
    "api.fleet_router",
    "api.fleet_workers_collect",
    "api.runtime_router",
    "fleet_comms.authority",
    "fleet_comms.efficiency_metrics",
    "orchestration.task_family.codex_state",
)


@pytest.mark.parametrize("reader", READERS)
def test_reader_opens_a_store_that_it_can_neither_change_nor_create(reader, tmp_path):
    """Defect class: a reader's opener falls back to a plain connection that can write."""
    open_readonly = importlib.import_module(f"lu_machinery.{reader}").open_readonly
    store = tmp_path / "store.sqlite3"
    with contextlib.closing(sqlite3.connect(store)) as writer:
        writer.execute("CREATE TABLE rows (value TEXT)")
        writer.commit()

    with contextlib.closing(open_readonly(store)) as reading:
        assert reading.execute("SELECT count(*) FROM rows").fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError):
            reading.execute("INSERT INTO rows VALUES ('x')")
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises((OSError, sqlite3.OperationalError)):
        open_readonly(missing)
    assert not missing.exists()

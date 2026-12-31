"""Connection lifetime across Monitor worker turnover, shutdown and database rotation."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.api.snapshot_store import SnapshotStoreReader, SnapshotStoreWriteError, SnapshotStoreWriter


def _write(db: Path, pid: int) -> None:
    with closing(SnapshotStoreWriter(db)) as writer:
        writer.write_heartbeat(
            pid=pid, started_at=1, heartbeat_at=2, cycle_count=3, rss_bytes=4, cpu_seconds=5,
        )


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> list[sqlite3.Connection]:
    # Retain the handles so neither SQLite's cyclic GC nor thread ID reuse can mask a missed close.
    opened: list[sqlite3.Connection] = []
    connect = sqlite3.connect

    def track(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = connect(*args, **kwargs)
        if kwargs.get("uri"):
            opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", track)
    return opened


def _is_open(conn: sqlite3.Connection) -> bool:
    try:
        _ = conn.in_transaction
    except sqlite3.ProgrammingError:
        return False
    return True


def test_invalid_store_closes_partially_initialized_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "store"
    db.write_bytes(b"invalid SQLite header")
    conn = sqlite3.connect(db)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: conn)
    with closing(SnapshotStoreWriter(db)) as writer, pytest.raises(SnapshotStoreWriteError):
        writer.open()
    assert not _is_open(conn)


def test_ended_workers_release_connections_without_another_read(
    tmp_path: Path, connections: list[sqlite3.Connection],
) -> None:
    db = tmp_path / "store"
    _write(db, 1)
    with closing(SnapshotStoreReader(db)) as reader:
        assert reader.read_heartbeat() is not None
        workers = []
        for _ in range(32):
            with ThreadPoolExecutor(max_workers=1) as pool:
                workers.append(pool.submit(threading.current_thread).result())
                assert pool.submit(reader.read_heartbeat).result() is not None
        assert all(not worker.is_alive() for worker in workers)
        assert len(connections) == len(workers) + 1
        assert sum(map(_is_open, connections)) == 1
        assert _is_open(connections[0])


def test_rotation_and_close_release_connections_on_live_workers(
    tmp_path: Path, connections: list[sqlite3.Connection],
) -> None:
    db, replacement = tmp_path / "store", tmp_path / "new"
    _write(db, 1)
    _write(replacement, 2)
    with ThreadPoolExecutor(max_workers=1) as pool, closing(SnapshotStoreReader(db)) as reader:
        first = pool.submit(reader.read_heartbeat).result()
        assert first and first.pid == 1
        assert pool.submit(reader.read_heartbeat).result() == first
        assert len(connections) == 1
        replacement.replace(db)
        second = pool.submit(reader.read_heartbeat).result()
        assert second and second.pid == 2
        assert list(map(_is_open, connections)) == [False, True]
        assert reader.read_heartbeat() == second
        reader.close()
        assert list(map(_is_open, connections)) == [False, False, False]


def test_close_during_query_releases_connection_only_after_fetch(
    tmp_path: Path, connections: list[sqlite3.Connection], monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "store"
    _write(db, 1)
    entered, resume = threading.Event(), threading.Event()

    class PausedConnection(sqlite3.Connection):
        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            cursor = super().execute(sql, *args)
            if cursor.description:
                entered.set()
                assert resume.wait(timeout=10)
            return cursor

    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=PausedConnection))
    with ThreadPoolExecutor(max_workers=1) as pool, closing(SnapshotStoreReader(db)) as reader:
        result = pool.submit(reader.read_heartbeat)
        try:
            assert entered.wait(timeout=10)
            reader.close()
        finally:
            resume.set()
        assert result.result() is not None
        assert not _is_open(connections[0])

"""The cleaning of old message bodies next to a working message service (#2897)."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.fleet_comms import artifacts as artifacts_module
from lu_machinery.fleet_comms.artifacts import ArtifactRecord, ArtifactStore, ArtifactStoreError
from lu_machinery.fleet_comms.authority import AuthorityService

_LONG_AGO = "2000-01-01T00:00:00Z"
_YESTERDAY = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
_TOMORROW = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _old_body(store: ArtifactStore, name: str, retention_class: str = "message-body") -> ArtifactRecord:
    """The body of one finished message that the rule may remove."""
    record = store.store_bytes(f"body of {name}".encode(), producer="t", retention_class=retention_class)
    store.reference(f"message-{name}", record.artifact_id)
    with store.connection as conn:
        conn.execute("UPDATE artifacts SET created_at = ? WHERE artifact_id = ?", (_LONG_AGO, record.artifact_id))
        conn.execute("UPDATE comms_messages SET created_at = ? WHERE message_id = ?", (_LONG_AGO, f"message-{name}"))
    os.utime(record.blob_path, (946_684_800, 946_684_800))
    return record


class _Locks:
    """The store's connection, with a hook that runs before or after each writer lock is taken."""

    def __init__(self, connection, *, before=lambda count: None, after=lambda count: None) -> None:
        self._connection, self._before, self._after, self.count = connection, before, after, 0

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def execute(self, sql, *args):
        if sql != "BEGIN IMMEDIATE":
            return self._connection.execute(sql, *args)
        self.count += 1
        self._before(self.count)
        cursor = self._connection.execute(sql, *args)
        self._after(self.count)
        return cursor


def test_messages_are_sent_and_read_while_the_cleaning_runs(tmp_path: Path, monkeypatch) -> None:
    """Defect class: the cleaning keeps the writer lock so busy that another
    seat waits out its whole 5 second busy timeout (25 December 2026)."""
    monkeypatch.setattr(artifacts_module, "RETENTION_BATCH_SIZE", 20, raising=False)
    root = tmp_path / "plane"
    with ArtifactStore(root=root) as store:
        # The first run of a store also builds the indexes; this test is about the batches.
        _old_body(store, "first")
        assert store.expire_message_blobs(apply=True).removed == 1
        for index in range(120):
            _old_body(store, f"old-{index}")
        ready, locked, work = threading.Event(), threading.Event(), threading.Event()
        exchanged = threading.Semaphore(0)
        pauses: list[float] = []

        def hold(_count: int) -> None:
            locked.set()
            # One check of a store of the real size takes this long under the lock.
            work.wait(0.05)

        def pause(seconds: float) -> None:
            """The first two pauses last until the seat had its turn."""
            pauses.append(seconds)
            if len(pauses) <= 2:
                assert exchanged.acquire(timeout=30)

        def seat() -> None:
            """Exchange two messages, each begun when the cleaning takes the lock."""
            with AuthorityService(root=root) as service:
                ready.set()
                for text in ("one", "two"):
                    assert locked.wait(30)
                    locked.clear()
                    sent = service.publish_message(sender="codex", body=text, recipients=("claude-cto",))
                    lease = service.claim_next_delivery("claude-cto", "worker")
                    assert lease is not None and lease.delivery.message_id == sent.message_id
                    assert service.read_message_body(sent.message_id) == text
                    service.acknowledge_delivery(
                        lease.delivery.delivery_id, worker_id="worker", fence_token=lease.fence_token
                    )
                    exchanged.release()

        with ThreadPoolExecutor(max_workers=1) as pool:
            other_seat = pool.submit(seat)
            assert ready.wait(30)
            monkeypatch.setattr(store, "_conn", _Locks(store._conn, after=hold))
            monkeypatch.setattr(artifacts_module, "time", SimpleNamespace(monotonic=time.monotonic, sleep=pause))
            report = store.expire_message_blobs(apply=True)
            # Raises what the seat met, for example "database is locked".
            other_seat.result(timeout=60)

    assert report.removed == 120
    # A waiting SQLite writer looks for the lock every 0.1 seconds, so only a
    # longer pause after each of the 12 locks is sure to give it a turn.
    assert len(pauses) >= 11
    assert min(pauses) > 0.1


# What must keep a body, and how it comes about: ``:m`` is the body's message, ``:a`` its artifact.
_MESSAGE = "INSERT INTO comms_messages(message_id, conversation_id, kind, sender, body_artifact_id, created_at) "
_DELIVERY = (
    "INSERT INTO authority_deliveries(delivery_id, message_id, recipient, state, acknowledgment_artifact_id, "
    "created_at, updated_at) "
)
_REQUEST = (
    "INSERT INTO requests(request_id, request_message_id, requested_recipient, resolved_recipient, state, "
    "expires_at, created_at, updated_at) "
)
_JOB = (
    "INSERT INTO authority_jobs(job_id, job_kind, subject_id, payload_artifact_id, result_artifact_id, state, "
    "idempotency_key, created_at, updated_at) "
)
_REVIEW = (
    "INSERT INTO formal_review_jobs(review_id, repository, pr_number, head_sha, gate_kind, state, "
    "snapshot_artifact_id, sealed_verdict_artifact_id, created_at) "
)
_KEEPERS = {
    "young message": (
        _MESSAGE + "VALUES ('young-' || :m, 'c', 'note', 's', NULL, :yesterday)",
        "INSERT INTO message_artifacts VALUES ('young-' || :m, :a, 'attachment')",
    ),
    "body of a young message": (_MESSAGE + "VALUES ('young-' || :m, 'c', 'note', 's', :a, :yesterday)",),
    "queued delivery": (_DELIVERY + "VALUES (:m, :m, 'r', 'queued', NULL, :old, :old)",),
    "running delivery": (_DELIVERY + "VALUES (:m, :m, 'r', 'running', NULL, :old, :old)",),
    "expired delivery": (_DELIVERY + "VALUES (:m, :m, 'r', 'expired', NULL, :old, :old)",),
    "queued request": (_REQUEST + "VALUES (:m, :m, 'r', 'r', 'queued', :old, :old, :old)",),
    "running request": (_REQUEST + "VALUES (:m, :m, 'r', 'r', 'running', :old, :old, :old)",),
    "open discussion": (
        "INSERT INTO acp_conversations VALUES (:m, 't', 'c', 'i', 1, '[]', :old, :tomorrow, 0, 0)",
        "UPDATE comms_messages SET conversation_id = :m WHERE message_id = :m",
    ),
    "class with a hold": ("UPDATE artifacts SET retention_class = 'retained-evidence' WHERE artifact_id = :a",),
    "context revision": ("INSERT INTO authority_context_revisions VALUES (:m, 'c', 's', :a, :old)",),
    "job payload": (_JOB + "VALUES (:m, 'request', :m, :a, NULL, 'complete', :m, :old, :old)",),
    "job result": (_JOB + "VALUES (:m, 'request', :m, 'other', :a, 'complete', :m, :old, :old)",),
    "acknowledgment": (_DELIVERY + "VALUES (:m, 'other', 'r', 'acknowledged', :a, :old, :old)",),
    "delivery attempt": (
        "INSERT INTO authority_delivery_attempts VALUES (:m, 'd', 1, 'acknowledged', :old, :old, NULL, :a)",
    ),
    "raw capture": (
        "INSERT INTO delivery_attempts(attempt_id, delivery_id, attempt_number, state, raw_capture_artifact_id, "
        "started_at) VALUES (:m, 'd', 1, 'complete', :a, :old)",
    ),
    "review snapshot": (_REVIEW + "VALUES (:m, 'r', 1, :m, 'g', 'complete', :a, NULL, :old)",),
    "review verdict": (_REVIEW + "VALUES (:m, 'r', 1, :m, 'g', 'complete', NULL, :a, :old)",),
    "review capture": ("INSERT INTO formal_review_attempts VALUES (:m, 'v', 1, 'complete', :a, :old)",),
    "review seal": ("INSERT INTO formal_review_snapshot_seals VALUES (:m, 'r', 1, 'h', 'g', :a, 's', :old)",),
}


@pytest.mark.parametrize("moment", ["before the run", "after the listing", "after the marking"])
def test_a_body_that_something_needs_stays(tmp_path: Path, monkeypatch, moment: str) -> None:
    """Defect class: the batch check misses one reason to keep a body, or
    misses it when it appears after the run listed or marked the body."""
    with ArtifactStore(root=tmp_path / "plane") as store:
        kept = {name: _old_body(store, name) for name in _KEEPERS}
        touched = _old_body(store, "used again just now")
        free = [_old_body(store, "finished"), _old_body(store, "imported", "historical-message")]
        with store.connection as conn:
            # The seal's own identity check would demand a second reference to the same body.
            conn.execute("DROP TRIGGER authority_snapshot_seal_identity")

        def need_them() -> None:
            os.utime(touched.blob_path)
            other = sqlite3.connect(store.db_path)
            with other:
                for name, record in kept.items():
                    values = {
                        "m": f"message-{name}", "a": record.artifact_id,
                        "old": _LONG_AGO, "yesterday": _YESTERDAY, "tomorrow": _TOMORROW,
                    }
                    for statement in _KEEPERS[name]:
                        other.execute(statement, values)
            other.close()

        when = {"before the run": 0, "after the listing": 1, "after the marking": 2}[moment]
        if when == 0:
            need_them()
        locks = _Locks(store._conn, before=lambda count: need_them() if count == when else None)
        monkeypatch.setattr(store, "_conn", locks)
        report = store.expire_message_blobs(apply=True)

        assert locks.count == 2
        lost = [name for name, record in kept.items() if not record.blob_path.is_file()]
        assert lost == []
        assert touched.blob_path.is_file()
        assert [record.blob_path.is_file() for record in free] == [False, False]
        assert report.removed == len(free)
        marked = [
            name for name, record in {**kept, "touched": touched}.items()
            if store.get(record.artifact_id).retention_class.startswith("expired:")
        ]
        assert marked == []


class _Clock:
    """The time module of the store, where only a pause takes time."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_a_run_ends_at_its_limit_and_the_next_one_continues(tmp_path: Path, monkeypatch) -> None:
    """Defect class: a run that starts a batch after its limit (here the limit
    passes during the pause between two batches), or whose rest is never cleaned."""
    monkeypatch.setattr(artifacts_module, "RETENTION_BATCH_SIZE", 2)
    with ArtifactStore(root=tmp_path / "plane") as store:
        records = [_old_body(store, f"old-{index}") for index in range(5)]
        monkeypatch.setattr(artifacts_module, "time", _Clock())
        limit = 1.5 * artifacts_module.RETENTION_PAUSE_SECONDS
        first = store.expire_message_blobs(apply=True, max_seconds=limit)
        assert (first.candidates, first.removed, first.stopped_at_limit) == (5, 2, True)
        assert sum(record.blob_path.is_file() for record in records) == 3
        assert sum(store.get(r.artifact_id).retention_class == "message-body" for r in records) == 3
        second = store.expire_message_blobs(apply=True)
        assert (second.already_expired, second.removed, second.stopped_at_limit) == (2, 3, False)
        assert not any(record.blob_path.is_file() for record in records)


def test_the_cleaning_refuses_an_open_transaction(tmp_path: Path) -> None:
    """Defect class: a caller's rollback takes the markers back after the
    bodies are gone, so live rows point at missing bytes."""
    with ArtifactStore(root=tmp_path / "plane") as store:
        record = _old_body(store, "old")
        store.connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(ArtifactStoreError, match="open transaction"):
            store.expire_message_blobs(apply=True)
        store.connection.rollback()
        assert store.read_bytes(record.artifact_id) == b"body of old"


def test_an_interrupted_batch_is_finished_by_the_next_run(tmp_path: Path, monkeypatch) -> None:
    """Defect class: a run that dies inside a batch leaves a body without its
    marker, or a marked body that no later run removes."""
    root = tmp_path / "plane"
    with ArtifactStore(root=root) as store:
        records = [_old_body(store, f"old-{index}") for index in range(3)]
        real_unlink, removed = Path.unlink, []

        def die_at_the_second(self: Path, missing_ok: bool = False) -> None:
            if removed:
                raise KeyboardInterrupt
            removed.append(self)
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", die_at_the_second)
        with pytest.raises(KeyboardInterrupt):
            store.expire_message_blobs(apply=True)
        monkeypatch.undo()

    with ArtifactStore(root=root) as store:
        assert [record.blob_path.is_file() for record in records].count(False) == 1
        for record in records:
            assert store.get(record.artifact_id).retention_class == "expired:message-body"
        assert store.expire_message_blobs(apply=True).removed == 2
        assert not any(record.blob_path.is_file() for record in records)


def test_a_body_without_a_backup_copy_stays(tmp_path: Path, monkeypatch) -> None:
    """Defect class: with a backup directory, a body that came back after the
    copies were made is removed although no copy of it exists."""
    with ArtifactStore(root=tmp_path / "plane") as store:
        record = _old_body(store, "old")
        data = record.blob_path.read_bytes()
        record.blob_path.unlink()

        def come_back(count: int) -> None:
            if count == 2:
                record.blob_path.write_bytes(data)
                os.utime(record.blob_path, (946_684_800, 946_684_800))

        monkeypatch.setattr(store, "_conn", _Locks(store._conn, before=come_back))
        report = store.expire_message_blobs(apply=True, backup_dir=tmp_path / "backup")
        assert (report.removed, report.skipped_changed) == (0, 1)
        assert store.read_bytes(record.artifact_id) == data

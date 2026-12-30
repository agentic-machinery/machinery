"""The hot/archive task-record layout shared by every reader (#8625)."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

import pytest

from lu_machinery.orchestration import task_record_store as store


def test_iter_task_records_yields_hot_then_archive(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    (tasks / "archive").mkdir(parents=True)
    for path in (tasks / "b.json", tasks / "a.json", tasks / "archive" / "a.json", tasks / "archive" / "c.json"):
        path.write_text(json.dumps({"task_id": path.stem, "schema_version": 2}), encoding="utf-8")
    (tasks / "a.result").write_text("reply", encoding="utf-8")
    (tasks / "nested.json").mkdir()  # a directory is never a record
    # Dispatcher receipts sit beside records and are not candidates. A foreign JSON file still is.
    for name in ("a.write-boundary.json", "a.sandbox.json", "a.tool-results.json"):
        (tasks / name).write_text("{}", encoding="utf-8")
    (tasks / "archive" / "c.write-boundary.json").write_text("{}", encoding="utf-8")
    (tasks / "receipt.json").write_text("[]", encoding="utf-8")

    names = [str(path.relative_to(tasks)) for path in store.iter_task_records(tasks, include_archive=True)]
    assert names == ["a.json", "b.json", "receipt.json", "archive/a.json", "archive/c.json"]
    hot = [path.name for path in store.iter_task_records(tasks, include_archive=False)]
    assert hot == ["a.json", "b.json", "receipt.json"]
    assert list(store.iter_task_records(tmp_path / "missing", include_archive=True)) == []
    # A reader that publishes counts learns of a listing it could not make; a missing archive is no failure.
    errors = []
    record_error = lambda path, exc: errors.append((path, type(exc)))  # noqa: E731
    (tasks / "archive").rename(tmp_path / "archive-moved")
    assert [path.name for path in store.iter_task_records(tasks, include_archive=True, on_error=record_error)] == hot
    assert errors == []
    assert list(store.iter_task_records(tmp_path / "missing", include_archive=True, on_error=record_error)) == []
    assert errors == [(tmp_path / "missing", FileNotFoundError)]
    errors.clear()
    (tmp_path / "plain").write_text("x", encoding="utf-8")
    assert list(store.iter_task_records(tmp_path / "plain", include_archive=False, on_error=record_error)) == []
    assert errors == [(tmp_path / "plain", NotADirectoryError)]
    errors.clear()

    class Entry:
        def __init__(self, name, error=None):
            self.name, self.error = name, error

        def is_file(self):
            if self.error is not None:
                raise self.error
            return True

    class Listing(list):
        def __enter__(self):
            return iter(self)

        def __exit__(self, *_exc):
            return False

    # One entry whose type cannot be read hides no other record and is reported; one removed mid-scan is not.
    listing = Listing([Entry("a.json"), Entry("b.json", PermissionError(13, "denied")), Entry("c.json", FileNotFoundError())])
    monkeypatch.setattr(store.os, "scandir", lambda _path: listing)
    assert [path.name for path in store.iter_task_records(tasks, include_archive=False, on_error=record_error)] == [
        "a.json"
    ]
    assert errors == [(tasks / "b.json", PermissionError)]


def test_inventory_enumeration_does_not_read_payloads(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    (tasks / "archive").mkdir(parents=True)
    for path in (tasks / "current.json", tasks / "archive" / "prior.json"):
        path.write_text(json.dumps({"schema_version": 2, "task_id": path.stem}))
    original_open = Path.open

    def deny_payload(path, *args, **kwargs):
        if path.parent in {tasks, tasks / "archive"}:
            raise AssertionError("candidate enumeration must not read task payloads")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_payload)
    assert [str(path.relative_to(tasks)) for path in store.iter_task_records(tasks, include_archive=True)] == [
        "current.json", "archive/prior.json"
    ]


def test_locate_prefers_the_hot_record(tmp_path):
    tasks = tmp_path / "tasks"
    archived = store.archived_task_record_path(tasks, "codex/task")
    archived.parent.mkdir(parents=True)
    archived.write_text("{}", encoding="utf-8")
    assert archived.name == "codex_task.json"
    assert store.locate_task_record(tasks, "codex/task") == archived
    hot = store.task_record_path(tasks, "codex/task")
    hot.write_text("{}", encoding="utf-8")
    assert store.locate_task_record(tasks, "codex/task") == hot
    assert store.locate_task_record(tasks, "absent") is None

    names = (
        "codex_task.json", "codex_task.20261023T091234123Z.archived.json",
        "codex_task.20261023T091234Z.42.archived.json",
        "codex_task.20261023T091234Z.42.archived.20261023T101234Z.7.archived.json",
        "codex_task-extra.json", "codex_task.bad.archived.json", "codex_task.result",
    )
    expected = tuple(sorted(names[:4]))
    assert store.candidate_task_record_names("codex/task", names) == expected
    assert store.candidate_task_record_names("codex\\task", names) == expected
    # Pure filtering does not hide an unsafe matching filesystem entry.
    hot.unlink()
    hot.mkdir()
    assert store.candidate_task_record_names("codex/task", [hot.name]) == (hot.name,)
    assert store.candidate_task_record_names("other", names) == ()


def test_a_listed_record_follows_its_own_file_across_archive_and_restore(tmp_path, monkeypatch):
    """Defect class: recovery of a moved file reads another run with the same task ID."""
    canonical = store.archived_task_record_path(tmp_path, "review")
    canonical.parent.mkdir()
    canonical.write_bytes(b'{"task_id": "review", "run_nonce": "canonical"}')
    archived = canonical.with_name("review.20261119T140000Z.archived.json")
    hot = tmp_path / archived.name
    legacy = b'{"task_id": "review", "run_nonce": "legacy"}'
    hot.write_bytes(legacy)
    for path in (canonical, hot):
        os.utime(path, ns=(1, 1))
    read_bytes = store.read_regular_bytes

    def archive_before_read(path):
        if path == hot:
            hot.rename(archived)
        return read_bytes(path)

    monkeypatch.setattr(store, "read_regular_bytes", archive_before_read)
    assert store.read_task_record_bytes(hot, tasks_dir=tmp_path) == (archived, legacy)
    assert store.locate_task_record(tmp_path, "review") == canonical

    def restore_before_read(path):
        if path == archived:
            archived.rename(hot)
        return read_bytes(path)

    monkeypatch.setattr(store, "read_regular_bytes", restore_before_read)
    assert store.read_task_record_bytes(archived, tasks_dir=tmp_path) == (hot, legacy)

    hot_canonical = tmp_path / canonical.name
    hot_canonical.write_bytes(b'{"task_id": "review", "run_nonce": "replacement"}')

    def collide_before_read(path):
        if path == hot_canonical:
            hot_canonical.rename(archived.with_name("review.20261119T150000Z.archived.json"))
        return read_bytes(path)

    monkeypatch.setattr(store, "read_regular_bytes", collide_before_read)
    with pytest.raises(FileNotFoundError):
        store.read_task_record_bytes(hot_canonical, tasks_dir=tmp_path)


def test_relocated_result_file_points_at_the_moved_sidecar(tmp_path, monkeypatch):
    from lu_machinery.dispatcher import store as dispatch_store
    from lu_machinery.orchestration import orchestrator_control, stale_task_records

    tasks = tmp_path / "tasks"
    archived = store.archived_task_record_path(tasks, "old")
    archived.parent.mkdir(parents=True)
    hot_result = str(tasks / "old.result")
    # Sidecar not moved (never had one): the recorded path is returned unchanged.
    assert store.relocated_result_file(archived, hot_result) == hot_result
    archived.with_suffix(".result").write_text("reply", encoding="utf-8")
    assert store.relocated_result_file(archived, hot_result) == str(archived.with_suffix(".result"))
    # Hot records and empty values are never rewritten.
    assert store.relocated_result_file(tasks / "old.json", hot_result) == hot_result
    assert store.relocated_result_file(archived, None) is None

    archived.write_text(json.dumps({"task_id": "old", "run_nonce": "first", "result_file": hot_result}))
    os.utime(archived, ns=(1, 1))
    stamped = archived.with_name("old.20261119T140000Z.archived.json")
    stamped.write_text(json.dumps({"task_id": "old", "run_nonce": "second", "result_file": hot_result}))
    stamped_reply = stamped.with_suffix(".result")
    stamped_reply.write_text("second run's reply", encoding="utf-8")
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))

    for state in (dispatch_store.read("old", tasks_root=tasks), orchestrator_control.load_task_state(tasks, "old")):
        assert state["run_nonce"] == "first"
        assert Path(state["result_file"]).read_text() == "reply"

    states = dispatch_store.list_tasks(include_archive=True, strict=True)
    assert [(state["run_nonce"], Path(state["result_file"]).read_text()) for state in states] == [
        ("second", "second run's reply"), ("first", "reply"),
    ]

    stamped_reply.unlink()
    assert store.relocated_result_file(stamped, hot_result) == str(stamped_reply)
    stamped_reply.write_text("second run's reply", encoding="utf-8")
    (tasks / "old.json").write_text(json.dumps({"task_id": "old", "run_nonce": "third", "result_file": hot_result}))
    Path(hot_result).write_text("third run's reply", encoding="utf-8")

    assert stale_task_records.restore_archived(tasks, [stamped.name], apply=True)["actions"] == {"restored": 1}

    restored = tasks / stamped.name
    assert store.relocated_result_file(restored, str(stamped_reply)) == str(restored.with_suffix(".result"))

    states = dispatch_store.list_tasks(include_archive=True, strict=True)
    by_nonce = {state["run_nonce"]: Path(state["result_file"]).read_text() for state in states}
    assert by_nonce == {"first": "reply", "second": "second run's reply", "third": "third run's reply"}


def test_v2_record_under_another_name_raises_identity_mismatch_with_its_content(tmp_path):
    """Defect class: a reader cannot tell a copied record from a renamed one, or a copy reads as valid."""
    path = tmp_path / "worker.review-wait.json"
    record = {"schema_version": 2, "task_id": "worker", "status": "done"}
    with pytest.raises(store.TaskIdentityMismatch, match="has invalid task identity") as caught:
        store.parse_task_record(path, json.dumps(record).encode())
    assert isinstance(caught.value, ValueError) and caught.value.record == record
    with pytest.raises(ValueError, match="has invalid task identity") as non_string:
        store.parse_task_record(tmp_path / "worker.json", json.dumps({**record, "task_id": 7}).encode())
    assert not isinstance(non_string.value, store.TaskIdentityMismatch)


def test_blank_record_file_is_damaged_not_foreign(tmp_path):
    """Defect class: an empty or NUL-filled record read as foreign (#12219), whatever its name (#1440)."""
    for raw in (b"", b" \n\t", b"\x00" * 64, b"\xef\xbb\xbf\x00"):
        for name in ("worker.json", "worker.20261023T091234Z.7.archived.json", "not a task id.json"):
            path = tmp_path / name
            with pytest.raises(ValueError, match=re.escape(f"task record {path} is empty")):
                store.parse_task_record(path, raw)


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        pytest.param(b'"task_id": "worker", "schema_version": 2, "status": "running"', "Extra data", id="bare-members"),
        pytest.param(
            b'[{"task_id": "worker", "schema_version": 2, "status": "running"}]', "is not a JSON object",
            id="array-of-record",
        ),
        pytest.param(b'["note"]', "is not a JSON object", id="non-empty-array"),
        pytest.param(b"42", "is not a JSON object", id="number"),
        pytest.param(b'"worker"', "is not a JSON object", id="string"),
        pytest.param(b"null", "is not a JSON object", id="null"),
        pytest.param(b'{"status": "ok", "elapsed_s": NaN}', "non-JSON constant NaN", id="nan"),
        pytest.param(b'{"status": "ok", "elapsed_s": Infinity}', "non-JSON constant Infinity", id="infinity"),
        pytest.param(b'{"status": "ok", "elapsed_s": -Infinity}', "non-JSON constant -Infinity", id="negative-infinity"),
        pytest.param(b"NaN", "is not a JSON object", id="bare-nan"),
    ],
)
def test_parser_refuses_input_that_is_not_an_object_or_empty_array(tmp_path, raw, match):
    """Defect class: a reader skips a parser ``None`` that may hold a record (#1440).

    Bare record members, an array holding a record, a scalar and an object that is not strict JSON
    are not a foreign object, so the parser refuses them under every name instead of calling them
    foreign.
    """
    for name in ("worker.json", "worker.ac-policy.json", "not a task id.json"):
        with pytest.raises(ValueError, match=match):
            store.parse_task_record(tmp_path / name, raw)
    # A record object holding a non-JSON constant parses as before: records written before #1440's writer fix hold one.
    record = store.parse_task_record(tmp_path / "worker.json", b'{"task_id": "worker", "status": "running", "cost": NaN}')
    assert record is not None and record["task_id"] == "worker"
    # A foreign object and exactly [] stay foreign.
    assert store.parse_task_record(tmp_path / "worker.ac-policy.json", b'{"criteria": []}') is None
    assert store.parse_task_record(tmp_path / "worker.ac-policy.json", b" [ ]\n") is None


def test_legacy_record_write_refuses_non_finite_numbers_and_names_the_field(tmp_path):
    """Defect class (#1440): the legacy task-record writer stores NaN or Infinity, which strict JSON readers refuse."""
    path = tmp_path / "worker.json"
    store.write_state_unlocked(path, {"task_id": "worker", "status": "running"})
    before = path.read_bytes()
    with pytest.raises(store.NonFiniteRecordValue) as refused:
        store.write_state_unlocked(path, {"task_id": "worker", "status": "failed", "usage": {"cost": float("nan")}})
    assert refused.value.code == 'TASK_RECORD_NON_FINITE: ["usage", "cost"]'
    assert path.read_bytes() == before
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["worker.json"]


def test_legacy_record_write_refuses_records_above_the_configured_byte_bound(tmp_path, monkeypatch):
    """An unbounded legacy task record makes the store and every reader slow or fail."""
    path = tmp_path / "worker.json"
    record = {"task_id": "worker", "status": "running", "usage": {"rows": ["é" * 100]}, "note": "a" * 300}
    expected = json.dumps(record, indent=2).encode("utf-8")
    monkeypatch.setenv("LU_TASK_RECORD_MAX_BYTES", str(len(expected)))
    store.write_state_unlocked(path, record)
    assert path.read_bytes() == expected

    monkeypatch.setenv("LU_TASK_RECORD_MAX_BYTES", str(len(expected) - 1))
    with pytest.raises(ValueError) as refused:
        store.write_state_unlocked(path, record)
    assert isinstance(refused.value, store.OversizedTaskRecord)
    assert refused.value.code == 'TASK_RECORD_TOO_LARGE: ["usage"]'
    assert path.read_bytes() == expected
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["worker.json"]


def test_foreign_filename_cannot_inject_log_lines(tmp_path, caplog):
    """Defect class: a foreign sidecar filename forges a second log entry."""
    store._REPORTED_FOREIGN.clear()
    store._PENDING_FOREIGN.clear()
    # CR/LF, NEL, line/paragraph separators, ESC, and a literal format token.
    fragments = ("\r\n", "\u0085", "\u2028", "\u2029", "\x1b", "%(levelname)s")
    formatter = logging.Formatter("%(levelname)s %(message)s")
    for fragment in fragments:
        before = len(caplog.records)
        path = tmp_path / f"foreign{fragment}FORGED entry.json"
        assert store.parse_task_record(path, b"[]") is None
        assert not [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
        store._flush_foreign_reports()
        assert len(caplog.records) == before + 1
        message = caplog.records[-1].getMessage()
        assert message == f"NON_RECORD_FILE: 1 non-record file, 1 unexpected; examples: {str(path)!r}"
        assert not any(sep in message for sep in ("\n", "\r", "\u0085", "\u2028", "\u2029", "\x1b"))
        assert "\n" not in formatter.format(caplog.records[-1])

    # Dispatcher sidecars are not foreign. The receipt suffixes come from the writers, not a guessed pattern.
    from lu_machinery.dispatcher.agy_sandbox import RECEIPT_SUFFIX as sandbox_suffix
    from lu_machinery.dispatcher.agy_sandbox import tool_results_file
    from lu_machinery.dispatcher.write_boundary import RECEIPT_SUFFIX as boundary_suffix

    record = tmp_path / "task.json"
    sidecars = (
        record.with_suffix(boundary_suffix),
        record.with_suffix(sandbox_suffix),
        tool_results_file(record.with_suffix(".result")),
        record.with_suffix(".prompt"),
        record.with_suffix(".result"),
        record.with_suffix(record.suffix + ".lock"),
        record.with_suffix(".rules-core"),
        record.with_suffix(".launch-prompt"),
        record.with_suffix(".log"),
        record.with_suffix(".diag"),
        Path(str(record.with_suffix(".diag")) + ".prev"),
        record.with_suffix(".snapshots"),
        tmp_path / "task.inputs",
        tmp_path / "task.artifacts",
        tmp_path / "task.evidence",
    )
    payload = b'{"schema": 1, "task_id": "task", "status": "ran"}'
    for path in sidecars:
        before = len(caplog.records)
        assert store.parse_task_record(path, payload) is None
        assert len(caplog.records) == before
    before = len(caplog.records)
    assert store.parse_task_record(tmp_path / "receipt.json", payload) is None
    assert not [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    store._flush_foreign_reports()
    assert len(caplog.records) == before + 1
    assert "receipt.json" in caplog.records[-1].getMessage()

    # A loop of reads outside a scan stays quiet until one flush, then one line.
    before = len(caplog.records)
    for index in range(4):
        assert store.parse_task_record(tmp_path / f"loose-{index}.json", b"[]") is None
    assert not [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    store._flush_foreign_reports()
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    assert notes[0].getMessage().startswith("NON_RECORD_FILE: 4 non-record files, 4 unexpected; examples: ")

    # One directory scan is one line. Unexpected kinds are named; a routine family cannot fill the sample.
    tasks = tmp_path / "scan"
    tasks.mkdir()
    routine = (
        "a.review-state.json", "b.resolver.json", "c.routing-note.json",
        "d.ac-policy.json", "e.closeout-state-2.json",
    )
    for name in routine:
        (tasks / name).write_bytes(b"[]")
    unexpected = (
        tasks / "custom.json",
        tasks / "zzz.custom-tail.json",
        tasks / "other.review.state.json",
        tasks / "second.review.state.json",
        tasks / "bad\nname.json",
    )
    for path in unexpected:
        path.write_bytes(b"[]")
    (tasks / "ok.json").write_text(json.dumps({"task_id": "ok", "schema_version": 2}), encoding="utf-8")
    (tasks / "a.write-boundary.json").write_bytes(payload)
    before = len(caplog.records)
    for path in store.iter_task_records(tasks, include_archive=False):
        raw = path.read_bytes()
        assert store.parse_task_record(path, raw) is None or path.name == "ok.json"
        assert store.parse_task_record(path, raw) is None or path.name == "ok.json"
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 10 non-record files, 5 unexpected; examples: ")
    assert repr(str(tasks / "bad\nname.json")) in message
    assert "custom-tail" in message and "custom.json" in message
    assert "review.state" not in message and "review-state" not in message
    assert "write-boundary" not in message and "ok.json" not in message
    assert not any(sep in message for sep in ("\n", "\r", "\u0085", "\u2028", "\u2029", "\x1b"))
    assert "\n" not in formatter.format(notes[0])

    routine_dir = tmp_path / "routine"
    routine_dir.mkdir()
    for name in ("a.review-state.json", "b.resolver.json"):
        (routine_dir / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(routine_dir, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 2 non-record files; examples: ")
    assert "unexpected" not in message
    assert "review-state" in message and "resolver" in message

    # Hot and archive are one scan, so they share one line.
    both = tmp_path / "both"
    (both / "archive").mkdir(parents=True)
    (both / "hot.custom.json").write_bytes(b"[]")
    (both / "archive" / "old.custom.json").write_bytes(b"[]")
    (both / "archive" / "old.review-state.json").write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(both, include_archive=True):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    assert notes[0].getMessage().startswith("NON_RECORD_FILE: 3 non-record files, 2 unexpected; examples: ")

    # A lookalike name is not the known family. A too-wide pattern would drop it from the unexpected count.
    alike = tmp_path / "alike"
    alike.mkdir()
    for name in ("x.review-state.json", "x.not-review-state.json", "x.routing.json", "x.notrouting.json"):
        (alike / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(alike, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 4 non-record files, 2 unexpected; examples: ")
    assert "not-review-state" in message and "notrouting" in message

    # The family token must end. A word that continues (routingbackup, closeout-stateful)
    # is a different kind and stays in the sample when routine names would otherwise fill it.
    wide = tmp_path / "wide"
    wide.mkdir()
    for name in (
        "a.ac-policy.json", "a.resolver.json", "a.closeout-state-2.json",
        "a.routing.json", "a.routing-note.json",
        "z.routingbackup.json", "z.routing_backup.json", "z.closeout-stateful.json",
    ):
        (wide / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(wide, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 8 non-record files, 3 unexpected; examples: ")
    assert "routingbackup" in message and "routing_backup" in message and "closeout-stateful" in message
    assert "ac-policy" not in message and "resolver" not in message

    # A non-ASCII letter also continues the token, so it stays unexpected beside routine names.
    uni = tmp_path / "uni"
    uni.mkdir()
    for name in ("a.routing.json", "a.resolver.json", "a.ac-policy.json", "z.routing\u043a\u0438.json"):
        (uni / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(uni, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 4 non-record files, 1 unexpected; examples: ")
    assert "routing\u043a\u0438" in message

    # A dotted or multi-part suffix is not the known family, so it stays in the sample.
    dotted = tmp_path / "dotted"
    dotted.mkdir()
    for name in (
        "a.routing.json", "a.routing-note.json", "a.closeout-state-2.json",
        "z.routing.new-sidecar.json", "z.closeout-state.brand-new.json", "fix.routing-bug.evil.json",
    ):
        (dotted / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(dotted, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 6 non-record files, 3 unexpected; examples: ")
    assert "new-sidecar" in message and "brand-new" in message and "routing-bug.evil" in message

    # Numbered copies of one stem share a sample slot, so a different suffix stays visible.
    numbered = tmp_path / "numbered"
    numbered.mkdir()
    for name in ("loose-0.json", "loose-1.json", "loose-2.json", "zzz.new-sidecar.json"):
        (numbered / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(numbered, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 4 non-record files, 4 unexpected; examples: ")
    assert "new-sidecar" in message and "loose-" in message

    # A varying token in front of one suffix must not use up every example slot.
    varied = tmp_path / "varied"
    varied.mkdir()
    for name in (
        "t.AC-01.test-evidence.json", "t.AC-02.test-evidence.json",
        "t.AC-03.test-evidence.json", "t.unique-marker.json",
    ):
        (varied / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(varied, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 4 non-record files, 4 unexpected; examples: ")
    assert "unique-marker" in message and "test-evidence" in message

    # Hyphen-only copies of one family share a slot, so they cannot crowd out another suffix.
    hyphen = tmp_path / "hyphen"
    hyphen.mkdir()
    for name in (
        "aaa-one-ac-policy.json", "bbb-two-ac-policy.json",
        "ccc-three-ac-policy.json", "zzz.unique-marker.json",
    ):
        (hyphen / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(hyphen, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    message = notes[0].getMessage()
    assert message.startswith("NON_RECORD_FILE: 4 non-record files, 4 unexpected; examples: ")
    assert "unique-marker" in message and "ac-policy" in message

    # Breaking out of a scan still emits what was read and does not hold later reads silent.
    early = tmp_path / "early"
    early.mkdir()
    for name in ("a.review-state.json", "b.resolver.json"):
        (early / name).write_bytes(b"[]")
    before = len(caplog.records)
    for path in store.iter_task_records(early, include_archive=False):
        assert store.parse_task_record(path, path.read_bytes()) is None
        break
    assert store._SCAN_DEPTH == 0
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    assert "1 non-record file" in notes[0].getMessage()
    before = len(caplog.records)
    assert store.parse_task_record(tmp_path / "after-break.json", b"[]") is None
    # Depth is back at zero, so the exit flush can see this read. A stuck scan would drop it.
    store._flush_foreign_reports()
    assert len(caplog.records) == before + 1

    # Bytes already covered by a summary stay quiet, including a version overwritten
    # before that summary. A later, different payload is one new line.
    repeat = tmp_path / "repeat.json"
    assert store.parse_task_record(repeat, b"[]") is None
    assert store.parse_task_record(repeat, b"{}") is None
    before = len(caplog.records)
    store._flush_foreign_reports()
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    assert notes[0].getMessage().startswith("NON_RECORD_FILE: 1 non-record file, 1 unexpected; examples: ")
    before = len(caplog.records)
    assert store.parse_task_record(repeat, b"[]") is None
    store._flush_foreign_reports()
    assert not [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert store.parse_task_record(repeat, b'{"changed": true}') is None
    store._flush_foreign_reports()
    notes = [record for record in caplog.records[before:] if "NON_RECORD_FILE" in record.getMessage()]
    assert len(notes) == 1
    assert notes[0].getMessage().startswith("NON_RECORD_FILE: 1 non-record file, 1 unexpected; examples: ")


def test_indexed_queries_match_full_scan_on_30k_records_with_damage_misnames_and_moves(tmp_path, monkeypatch):
    """Defect class: stat-validated task-store index disagrees with a full scan on 30,000 records,
    conceals damaged or misnamed files, or mishandles mid-read archive moves."""
    from lu_machinery.dispatcher import store as dispatch_store
    from lu_machinery.orchestration import pr_ownership
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos

    tasks = tmp_path / "tasks"
    archive = tasks / "archive"
    archive.mkdir(parents=True)
    monkeypatch.setattr(dispatch_store, "tasks_dir", lambda: tasks)

    repo = "agentic-machinery/machinery"
    head_oid = "a" * 40
    old_ts = (1700000000, 1700000000)

    special: dict[int, dict[str, object]] = {
        0: {"status": "running", "pid": os.getpid(), "started_at": "2026-12-25T16:00:00Z"},
        1: {"status": "spawning", "pid": None, "started_at": "2026-12-25T16:00:00Z"},
        2: {"status": "waiting", "finished_at": None},
        3: {"status": "failed", "finished_at": "2026-10-10T00:05:00Z"},
        4: {"status": "crashed", "finished_at": "2026-10-10T00:05:00Z"},
        5: {"status": "rate_limited", "finished_at": "2026-10-10T00:05:00Z"},
        6: {"status": "timeout", "finished_at": "2026-10-10T00:05:00Z"},
        7: {"status": "cancelled", "finished_at": "2026-10-10T00:05:00Z"},
        8: {"status": "no_deliverable", "finished_at": "2026-10-10T00:05:00Z"},
        9: {"status": "failed", "pr": 42, "pinned_head": head_oid, "mode": "read-only"},
        10: {"status": "done", "worktree_branch": "codex/open-pr", "publish_branch": "codex/open-pr"},
    }
    # Fast direct JSON generation for 30,000 small records covering all statuses.
    common_tail = (
        ',"schema_version":2,"agent":"codex","mode":"workspace-write","repo":"machinery",'
        f'"repository":"{repo}","repository_id":"{repo}","run_nonce":"{"1" * 32}",'
        '"started_at":"2026-10-10T00:00:00Z","finished_at":"2026-10-10T00:05:00Z"}'
    )
    for i in range(30000):
        name = f"task-{i:05}"
        path = tasks / f"{name}.json"
        if i in special:
            row = {
                "task_id": name,
                "schema_version": 2,
                "agent": "codex",
                "mode": "workspace-write",
                "repo": "machinery",
                "repository": repo,
                "repository_id": repo,
                "worktree_branch": f"codex/{name}",
                "run_nonce": "1" * 32,
                "started_at": "2026-10-10T00:00:00Z",
                "finished_at": "2026-10-10T00:05:00Z",
                **special[i],
            }
            path.write_text(json.dumps(row), encoding="utf-8")
        else:
            path.write_text(
                f'{{"task_id":"{name}","status":"done","worktree_branch":"codex/{name}"{common_tail}',
                encoding="utf-8",
            )
        os.utime(path, old_ts)

    # Add an earlier superseded run of the open-PR branch writer, a foreign file,
    # an exact misnamed v2 copy, and an archived failed record.
    superseded = tasks / "task-00010.20261001T000000Z.archived.json"
    superseded.write_text(
        json.dumps({
            "task_id": "task-00010", "status": "failed", "schema_version": 2, "agent": "codex",
            "mode": "workspace-write", "repo": "machinery", "repository": repo, "repository_id": repo,
            "worktree_branch": "codex/earlier-branch", "run_nonce": "2" * 32,
            "started_at": "2026-10-01T00:00:00Z", "finished_at": "2026-10-01T00:05:00Z",
            "fallback_survivors": {"42": "unknown"},
        }),
        encoding="utf-8",
    )
    os.utime(superseded, old_ts)
    (tasks / "foreign-sidecar.json").write_text("[]", encoding="utf-8")
    os.utime(tasks / "foreign-sidecar.json", old_ts)
    copy_path = tasks / "copy-of-task-00010.json"
    copy_path.write_bytes((tasks / "task-00010.json").read_bytes())
    os.utime(copy_path, old_ts)
    archived_failed = archive / "archived-fail.json"
    archived_failed.write_text(
        json.dumps({
            "task_id": "archived-fail", "status": "failed", "schema_version": 2, "agent": "codex",
            "mode": "workspace-write", "repo": "machinery", "repository": repo, "repository_id": repo,
            "worktree_branch": "codex/archived-fail", "run_nonce": "3" * 32,
            "started_at": "2026-09-01T00:00:00Z", "finished_at": "2026-09-01T00:05:00Z",
        }),
        encoding="utf-8",
    )
    os.utime(archived_failed, old_ts)

    def full_scan(include_archive: bool = False) -> list[dict]:
        return dispatch_store.list_tasks(include_archive=include_archive, strict=True)

    baseline_hot = full_scan(include_archive=False)
    baseline_all = full_scan(include_archive=True)

    # Cold pass builds the sorted index; warm passes use it.
    assert [r["task_id"] for r in dispatch_store.list_tasks(status="waiting")] == ["task-00002"]
    assert store._task_index_path(tasks, is_archive=False).is_file()

    opened: list[Path] = []
    real_read = store._read_regular_with_stat

    def counting_read(path: Path, identity=None):
        opened.append(path)
        return real_read(path, identity)

    monkeypatch.setattr(store, "_read_regular_with_stat", counting_read)

    # Status queries match full scan while opening only matching/uncached files.
    for target_status in ("running", "spawning", "waiting", "failed", "crashed", "rate_limited"):
        opened.clear()
        got = dispatch_store.list_tasks(status=target_status)
        want = [r for r in baseline_hot if r.get("status") == target_status]
        assert got == want
        assert len(opened) < 25

    got_arch_failed = dispatch_store.list_tasks(include_archive=True, status="failed")
    want_arch_failed = [r for r in baseline_all if r.get("status") == "failed"]
    assert got_arch_failed == want_arch_failed

    # Strict ownership queries match full-scan answers on the warm index.
    repos = load_fleet_repos()
    open_prs = {repo: [{"number": 42, "headRefName": "codex/open-pr", "headRefOid": head_oid, "isCrossRepository": False}]}
    opened.clear()
    owner_rows = pr_ownership._owner_records(open_prs, repos, {})
    assert len(opened) < 25
    assert {r["task_id"] for r in owner_rows} == {"task-00000", "task-00001", "task-00010"}

    pr_payload = {"headRefName": "codex/open-pr", "headRefOid": head_oid, "commits": []}
    opened.clear()
    transfer_rows = pr_ownership._transfer_records(pr_ownership._empty(), repo, 42, pr_payload, "task-00000")
    assert len(opened) < 35
    assert sorted((r["task_id"], r["run_nonce"]) for r in transfer_rows) == sorted([
        ("task-00000", "1" * 32),
        ("task-00001", "1" * 32),
        ("task-00009", "1" * 32),
        ("task-00010", "1" * 32),
        ("task-00010", "2" * 32),
    ])

    # Mid-read archive move: moving a hot record into archive right before open is followed cleanly.
    moving_hot = tasks / "task-00003.json"
    moving_arch = archive / "task-00003.json"
    moved_once = False

    def move_on_read(path: Path, identity=None):
        nonlocal moved_once
        if not moved_once and path == moving_hot:
            moved_once = True
            moving_hot.rename(moving_arch)
        return real_read(path, identity)

    monkeypatch.setattr(store, "_read_regular_with_stat", move_on_read)
    moved_all = dispatch_store.list_tasks(include_archive=True, status="failed")
    assert [r["task_id"] for r in moved_all].count("task-00003") == 1
    assert moving_arch.is_file() and not moving_hot.exists()
    moving_arch.rename(moving_hot)
    os.utime(moving_hot, old_ts)
    monkeypatch.setattr(store, "_read_regular_with_stat", real_read)

    # Damage on an already-indexed record must be detected immediately by strict callers.
    victim = tasks / "task-00500.json"
    saved_victim = victim.read_bytes()
    victim.write_text("{truncated", encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable task record"):
        pr_ownership._live_candidates()
    assert [r["task_id"] for r in dispatch_store.list_tasks(status="waiting")] == ["task-00002"]
    victim.write_bytes(saved_victim)
    os.utime(victim, old_ts)

    # Editing the named sibling invalidates the misnamed copy; strict callers must refuse.
    named = tasks / "task-00010.json"
    saved_named = named.read_bytes()
    edited = json.loads(saved_named)
    edited["status"] = "failed"
    named.write_text(json.dumps(edited), encoding="utf-8")
    with pytest.raises(ValueError, match="misnamed file"):
        pr_ownership._live_candidates()
    named.write_bytes(saved_named)
    os.utime(named, old_ts)

    # Corrupting the index file itself falls back cleanly to disk reads without losing records.
    idx_path = store._task_index_path(tasks, is_archive=False)
    idx_path.write_text("# task-index-v1\nzzz.json\tbad\tdone\tz\n000.json\tbad\tdone\ta\n", encoding="utf-8")
    assert [r["task_id"] for r in dispatch_store.list_tasks(status="waiting")] == ["task-00002"]
    assert {r["task_id"] for r in pr_ownership._live_candidates()} == {"task-00000", "task-00001"}


def test_dispatch_list_streams_one_record_at_a_time_and_heals_active_status_queries(tmp_path, monkeypatch, capsys):
    """Defect class: full dispatch list retains every parsed record in memory, breaks JSON shape,
    or status-filtered list misses active-to-crashed healing or non-finite sanitization."""
    import weakref

    from lu_machinery.dispatcher import cli
    from lu_machinery.dispatcher import store as dispatch_store

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(dispatch_store, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(store, "_TASK_INDEX_MIN_FILES", 4)
    old_ts = (1700000000, 1700000000)

    for i in range(12):
        path = tasks / f"done-{i:02}.json"
        path.write_text(json.dumps({
            "schema_version": 2, "task_id": f"done-{i:02}", "status": "done",
            "run_nonce": f"{i:032d}", "started_at": "2026-10-10T00:00:00Z",
        }), encoding="utf-8")
        os.utime(path, old_ts)
    waiting_path = tasks / "wait-01.json"
    waiting_path.write_text(json.dumps({
        "schema_version": 2, "task_id": "wait-01", "status": "waiting",
        "run_nonce": "a" * 32, "started_at": "2026-10-10T00:00:00Z",
    }), encoding="utf-8")
    os.utime(waiting_path, old_ts)
    expired_spawn = tasks / "expired-spawn.json"
    expired_spawn.write_text(json.dumps({
        "schema_version": 2, "task_id": "expired-spawn", "status": "spawning",
        "pid": None, "run_nonce": "b" * 32, "started_at": "2026-01-01T00:00:00Z",
    }), encoding="utf-8")
    nan_path = tasks / "nan-done.json"
    nan_path.write_text(
        '{"schema_version":2,"task_id":"nan-done","status":"done","run_nonce":"' + "c" * 32 + '","usage":{"x":NaN}}',
        encoding="utf-8",
    )
    os.utime(nan_path, old_ts)

    # Status query for crashed must still observe and heal an expired spawning record.
    assert cli.main(["list", "--full", "--status", "crashed"]) == 0
    crashed_out = capsys.readouterr().out
    crashed_rows = json.loads(crashed_out)
    assert [r["task_id"] for r in crashed_rows] == ["expired-spawn"]
    assert crashed_rows[0]["returncode_reason"] == "spawn_process_missing"
    assert crashed_out == json.dumps(crashed_rows, indent=2) + "\n"

    # Empty status query outputs exact "[]\n".
    assert cli.main(["list", "--full", "--status", "timeout"]) == 0
    assert capsys.readouterr().out == "[]\n"

    # Full list streams without retaining all parsed or observed records simultaneously and sanitizes NaN.
    class TrackedDict(dict):
        pass

    retained: weakref.WeakValueDictionary[str, TrackedDict] = weakref.WeakValueDictionary()
    real_observe = cli._observe_listed

    def tracking_observe(record: dict) -> dict:
        observed = TrackedDict(real_observe(record))
        retained[str(observed.get("task_id"))] = observed
        assert len(retained) <= 2
        return observed

    monkeypatch.setattr(cli, "_observe_listed", tracking_observe)
    assert cli.main(["list", "--full"]) == 0
    captured = capsys.readouterr()
    all_rows = json.loads(captured.out, parse_constant=pytest.fail)
    assert len(all_rows) == 15
    assert captured.out == json.dumps(all_rows, indent=2) + "\n"
    by_id = {r["task_id"]: r for r in all_rows}
    assert by_id["nan-done"]["usage"] is None
    assert "non-finite fields as null" in captured.err


def test_task_index_handles_symlinks_non_regular_entries_pending_verdicts_and_readonly_cache(tmp_path, monkeypatch):
    """Defect class: index caches pending verdicts or symlinks, hides non-regular entries from strict
    scans, prunes entries under not_before, or breaks on an unwritable cache directory."""
    from lu_machinery.dispatcher import store as dispatch_store

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(dispatch_store, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(store, "_TASK_INDEX_MIN_FILES", 2)
    old_ts = (1700000000, 1700000000)

    for i in range(4):
        path = tasks / f"t-{i}.json"
        path.write_text(json.dumps({
            "schema_version": 2, "task_id": f"t-{i}", "status": "done",
            "run_nonce": f"{i:032d}", "started_at": "2026-10-10T00:00:00Z",
        }), encoding="utf-8")
        os.utime(path, old_ts)
    # Pending verdict_record must remain uncached so observation/settlement sees it.
    pending_path = tasks / "t-pending.json"
    pending_path.write_text(json.dumps({
        "schema_version": 2, "task_id": "t-pending", "status": "done",
        "run_nonce": "d" * 32, "started_at": "2026-10-10T00:00:00Z",
        "verdict_record": {"state": "pending"},
    }), encoding="utf-8")
    os.utime(pending_path, old_ts)

    assert [r["task_id"] for r in dispatch_store.list_tasks(status="waiting")] == []
    idx_path = store._task_index_path(tasks, is_archive=False)
    idx_text = idx_path.read_text(encoding="utf-8")
    assert "t-0.json" in idx_text
    assert "t-pending.json" not in idx_text

    # not_before scan must not prune older entries from the index.
    assert dispatch_store.list_tasks(status="waiting", not_before=1800000000.0) == []
    assert "t-0.json" in idx_path.read_text(encoding="utf-8")

    # Symlinked valid record is never cached and still returned; dangling symlink and dir fail strict scans.
    target_outside = tmp_path / "outside.json"
    target_outside.write_text(json.dumps({
        "schema_version": 2, "task_id": "linked", "status": "waiting",
        "run_nonce": "e" * 32, "started_at": "2026-10-10T00:00:00Z",
    }), encoding="utf-8")
    os.utime(target_outside, old_ts)
    linked = tasks / "linked.json"
    linked.symlink_to(target_outside)
    assert [r["task_id"] for r in dispatch_store.list_tasks(status="waiting", strict=True)] == ["linked"]
    assert "linked.json" not in idx_path.read_text(encoding="utf-8")
    linked.unlink()

    dangling = tasks / "dangling.json"
    dangling.symlink_to(tmp_path / "nowhere.json")
    with pytest.raises(ValueError, match="unreadable task record"):
        dispatch_store.list_tasks(status="waiting", strict=True)
    dangling.unlink()
    bad_dir = tasks / "dir.json"
    bad_dir.mkdir()
    with pytest.raises(ValueError, match="unreadable task record"):
        dispatch_store.list_tasks(status="waiting", strict=True)
    bad_dir.rmdir()

    # Unwritable cache path must not fail a scan.
    idx_path.unlink()
    cache_blocker = tasks.parent / store._TASK_INDEX_DIR_NAME
    if cache_blocker.is_dir():
        cache_blocker.rmdir()
    cache_blocker.write_text("not a dir", encoding="utf-8")
    assert [r["task_id"] for r in dispatch_store.list_tasks(status="done")] == [
        "t-0", "t-1", "t-2", "t-3", "t-pending",
    ]


def test_compact_list_filters_refusals_on_cold_warm_and_legacy_index(tmp_path, monkeypatch, capsys):
    """A settled index hit dropped the typed reason before dispatch could filter or show it."""
    from lu_machinery.dispatcher import cli
    from lu_machinery.dispatcher import store as dispatch_store

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(dispatch_store, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(store, "_TASK_INDEX_MIN_FILES", 1)
    for task, reason in (("blocked", "route_eligibility"), ("failed", None), ("bad", ["setup_refusal"])):
        path = tasks / f"{task}.json"
        path.write_text(json.dumps({"task_id": task, "schema_version": 2, "status": "failed",
                                    "never_started_reason": reason, "started_at": dispatch_store.now()}))
        os.utime(path, (1700000000, 1700000000))

    def listed(status):
        assert cli.main(["list", "--status", status]) == 0
        return {r["task_id"]: r for r in json.loads(capsys.readouterr().out)}

    assert set(listed("never_started")) == {"blocked"}
    index = store._task_index_path(tasks, is_archive=False)
    assert set(listed("failed")) == {"failed", "bad"}
    assert listed("never_started")["blocked"]["never_started_reason"] == "route_eligibility"
    # The original v1 compact tail ended with model, server and the UTC timestamp.
    lines = index.read_text().splitlines()
    index.write_text("\n".join("\t".join(line.split("\t")[:19]) for line in lines) + "\n")
    assert listed("never_started")["blocked"]["status"] == "never_started"
    assert len(dispatch_store.list_tasks(status="failed")) == 3

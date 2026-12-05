"""Exercise the lineage CLI and its refusal codes against an isolated task store."""

import hashlib
import json

import pytest

from lu_machinery.dispatcher import lineage, store

REPOSITORY = "example/batches"
STREAM = "epic:42"
TARGET = "a" * 40
FIRST = "turn-first"
NEXT = "turn-next"
FIRST_NONCE = "0" * 32
NEXT_NONCE = "1" * 32
FIRST_START = "2026-01-01T10:00:00Z"
FIRST_FINISH = "2026-01-01T11:00:00Z"
NEXT_START = "2026-01-01T11:10:00Z"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _write_record(root, record):
    (root / f"{record['task_id']}.json").write_text(json.dumps(record), encoding="utf-8")


@pytest.fixture
def batch_store(tmp_path, monkeypatch):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    repository = {"repo": "batches", "repository": REPOSITORY, "repository_id": REPOSITORY}
    common = {"schema_version": 2, **repository}
    archive = tmp_path / "archive"
    archive.mkdir()
    handoff_ref = "handoff-1"
    receipt_id = store.handoff_receipt_id(STREAM, FIRST, FIRST_NONCE, handoff_ref, "handoff")
    predecessor = {
        **common,
        "task_id": FIRST,
        "run_nonce": FIRST_NONCE,
        "status": "no_deliverable",
        "no_deliverable_reason": f"orchestrator_handoff: turn handed off (handoff_ref={handoff_ref})",
        "mode": "workspace-write",
        "orchestrator": {"stream": STREAM},
        "started_at": FIRST_START,
        "finished_at": FIRST_FINISH,
        store.HANDOFF_RECEIPT_KEY: {
            "schema": store.HANDOFF_RECEIPT_SCHEMA,
            "receipt_id": receipt_id,
            "stream": STREAM,
            "task_id": FIRST,
            "run_nonce": FIRST_NONCE,
            "handoff_ref": handoff_ref,
            "outcome": "handoff",
            "recorded_at": "2026-01-01T10:55:00Z",
        },
    }
    next_prompt = f"Successor-of: {FIRST} {FIRST_NONCE} {receipt_id}\nResume the round.\n".encode()
    (tmp_path / f"{NEXT}.prompt").write_bytes(next_prompt)
    _write_record(archive, predecessor)
    _write_record(
        tmp_path,
        {
            **common,
            "task_id": NEXT,
            "run_nonce": NEXT_NONCE,
            "status": "running",
            "mode": "workspace-write",
            "orchestrator": {"stream": STREAM},
            "started_at": NEXT_START,
            "prompt_file": str(tmp_path / f"{NEXT}.prompt"),
            "prompt_sha256": _sha(next_prompt),
        },
    )

    def batch(number, *, previous=True):
        task_id = f"batch-{number:02d}"
        run_nonce = f"{number:032x}"
        prompt = f"Verify batch {number}".encode()
        result = json.dumps({"batch": number, "verdict": "completed"}).encode()
        parent_id, parent_nonce = (FIRST, FIRST_NONCE) if previous else (NEXT, NEXT_NONCE)
        child = {
            **common,
            "task_id": task_id,
            "run_nonce": run_nonce,
            "mode": "read-only",
            "status": "done",
            "parent_task_id": parent_id,
            "parent_run_nonce": parent_nonce,
            "parent_stream": STREAM,
            "started_at": "2026-01-01T10:10:00Z" if previous else "2026-01-01T11:11:00Z",
            "finished_at": "2026-01-01T10:20:00Z" if previous else "2026-01-01T11:25:00Z",
            "worktree_base_sha": TARGET,
            "prompt_file": str(tmp_path / f"{task_id}.prompt"),
            "prompt_sha256": _sha(prompt),
            "result_file": str(tmp_path / f"{task_id}.result"),
            "result_sha256": _sha(result),
        }
        directory = archive if previous else tmp_path
        _write_record(directory, child)
        (tmp_path / f"{task_id}.prompt").write_bytes(prompt)
        (directory / f"{task_id}.result").write_bytes(result)
        args = {
            "task_id": task_id,
            "run_nonce": run_nonce,
            "adopting_turn": NEXT,
            "adopting_run_nonce": NEXT_NONCE,
            "stream": STREAM,
            "repository": REPOSITORY,
            "target_sha": TARGET,
            "prompt_sha256": child["prompt_sha256"],
            "result_sha256": child["result_sha256"],
        }
        return args, child

    return archive, predecessor, batch


def test_lineage_proves_predecessor_turn_children(batch_store, capsys):
    """Defect class: valid finished batches discarded at a turn hand-off."""
    _, predecessor, batch = batch_store
    predecessor_ref = {"task_id": FIRST, "run_nonce": FIRST_NONCE}
    adopter_ref = {"task_id": NEXT, "run_nonce": NEXT_NONCE}
    for number in range(1, 13):
        previous = number <= 6
        args, _ = batch(number, previous=previous)
        flags = [part for key, value in args.items() for part in ("--" + key.replace("_", "-"), value)]
        assert lineage.main(flags) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        assert json.loads(captured.out) == {
            "schema": "lu.dispatch.lineage-proof.v1",
            "child": {"task_id": args["task_id"], "run_nonce": args["run_nonce"]},
            "original_parent": predecessor_ref if previous else adopter_ref,
            "adopting_turn": adopter_ref,
            "stream": STREAM,
            "repository": REPOSITORY,
            "target_sha": TARGET,
            "prompt_sha256": args["prompt_sha256"],
            "result_sha256": args["result_sha256"],
            "handoffs": [
                {
                    "predecessor": predecessor_ref,
                    "successor": adopter_ref,
                    "receipt_id": predecessor[store.HANDOFF_RECEIPT_KEY]["receipt_id"],
                }
            ] if previous else [],
        }


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("other_stream", "stream_binding_mismatch"),
        ("other_repository", "repository_binding_mismatch"),
        ("changed_prompt", "prompt_digest_mismatch"),
        ("changed_target", "target_sha_mismatch"),
        ("changed_result", "result_digest_mismatch"),
        ("failed_child", "child_not_done"),
        ("missing_handoff", "orchestrator_handoff_receipt_missing"),
    ],
)
def test_lineage_refuses_cross_binding_adoption(batch_store, case, reason, capsys):
    """Defect class: unverified or foreign attempt adopted as evidence."""
    archive, predecessor, batch = batch_store
    args, child = batch(1)
    if case == "other_stream":
        predecessor["orchestrator"] = {"stream": "epic:43"}
    elif case == "other_repository":
        child.update(repository="example/foreign", repository_id="example/foreign")
    elif case == "changed_prompt":
        child["prompt_sha256"] = "b" * 64
    elif case == "changed_target":
        child["worktree_base_sha"] = "b" * 40
    elif case == "changed_result":
        (archive / f"{child['task_id']}.result").write_bytes(b"edited")
    elif case == "failed_child":
        child["status"] = "timeout"
    elif case == "missing_handoff":
        predecessor.pop(store.HANDOFF_RECEIPT_KEY)
    _write_record(archive, predecessor)
    _write_record(archive, child)
    flags = [part for key, value in args.items() for part in ("--" + key.replace("_", "-"), value)]
    assert lineage.main(flags) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"lineage_refused: {reason}\n"

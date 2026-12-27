"""Synthetic Claude transcripts only."""

import gzip
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from lu_machinery.api.telemetry import transcript_tokens as telemetry
from lu_machinery.maintenance import session_transcripts as sessions
from lu_machinery.ops import auto_mode_report


@pytest.fixture
def worker(tmp_path, monkeypatch):
    sid = str(uuid4())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_COMPRESS", "1")
    monkeypatch.setattr(sessions, "tasks_dir", lambda: tmp_path)
    monkeypatch.setattr(sessions.scratch, "process_evidence", sessions.scratch.ProcessEvidence)
    old = datetime.now(UTC) - timedelta(days=3)
    record = dict(schema_version=2, task_id="child", run_nonce="a" * 32, agent="claude", claude_account="a",
                  parent_task_id="driver", provider_pgid=None, started_at=(old - timedelta(hours=1)).isoformat(),
                  finished_at=old.isoformat(), status="done")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/child.stdout.log").write_text(json.dumps(dict(type="system", subtype="init", session_id=sid)) + "\n")
    path = tmp_path / ".claude/projects/project" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"type":"user","message":{"content":"The launcher already claimed the test lease"}}\n'
                     b'{"type":"system","subtype":"compact_boundary"}\n'
                     + b'{"type":"assistant","message":{"usage":{"input_tokens":42}}}\n' * 100)
    path.chmod(0o640)
    os.utime(path, (old.timestamp() - 1,) * 2)

    def run(**changes):
        (tmp_path / "child.json").write_text(json.dumps({**record, **changes}))
        return sessions.sweep(apply=True)

    return path, run


def test_restore_preserves_bytes_permissions_and_age(worker, monkeypatch):
    path, run = worker
    raw, before = path.read_bytes(), path.stat()
    monkeypatch.delenv("LU_SESSION_TRANSCRIPT_COMPRESS")
    assert run()["GB"] == len(raw) / 1e9 and path.exists()
    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_COMPRESS", "1")
    assert run()["compressed"] == 1 and not path.exists()
    archive = path.with_suffix(".jsonl.gz")
    after = archive.stat()
    assert after.st_size < len(raw) / 3
    for key in ("st_mode", "st_uid", "st_gid", "st_mtime_ns"):
        assert getattr(before, key) == getattr(after, key)
    subprocess.run(["gzip", "-dk", "--", archive], check=True, timeout=10)
    assert path.read_bytes() == raw


def test_old_sessions_remain_discoverable_with_compactions(worker, tmp_path, monkeypatch):
    path, run = worker
    monkeypatch.setenv("CLAUDE_TRANSCRIPT_PATH", str(path))
    monkeypatch.delenv("LEARN_UKRAINIAN_TRANSCRIPT_PATH", raising=False)
    before = telemetry.current_context_telemetry(tmp_path)
    assert before and before.compaction_count == 1
    verify = sessions.task_log_io.verify_gzip_fd

    def concurrent_read(*args, **kwargs):
        assert telemetry.current_context_telemetry(tmp_path) == before
        return verify(*args, **kwargs)

    monkeypatch.setattr(sessions.task_log_io, "verify_gzip_fd", concurrent_read)
    assert run()["compressed"] == 1
    assert telemetry.current_context_telemetry(tmp_path) == before
    assert auto_mode_report.lane_sessions(path.parents[1], "test") == [path]


def test_invalid_worker_output_does_not_break_cleanup(worker, tmp_path):
    path, run = worker
    (tmp_path / "logs/child.stdout.log").write_bytes(b"\nfailed\n" + b"[" * 600 + b"\n")
    assert run(status="failed")["errors"] == 0 and path.exists()


def test_open_and_nonterminal_or_lead_sessions_stay_plain(worker):
    path, run = worker
    with path.open("rb"):
        assert run()["compressed"] == 0
    assert run(status="running")["files"] == 0
    assert run(status="waiting")["files"] == 0
    assert run(orchestrator=True)["files"] == 0
    assert run(parent_task_id=None)["files"] == 0
    path.touch()
    assert run()["files"] == 0 and path.exists()


def test_interrupted_publication_keeps_complete_plain_and_archive(worker, monkeypatch):
    path, run = worker
    raw, unlink = path.read_bytes(), os.unlink

    def stop(name, **kwargs):
        if name == path.name:
            raise InterruptedError
        unlink(name, **kwargs)

    monkeypatch.setattr(os, "unlink", stop)
    assert run()["withheld"] == 1
    assert path.read_bytes() == gzip.decompress(path.with_suffix(".jsonl.gz").read_bytes()) == raw

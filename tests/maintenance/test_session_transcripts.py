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
    monkeypatch.delenv("LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS", raising=False)
    monkeypatch.setattr(sessions, "tasks_dir", lambda: tmp_path)
    monkeypatch.setattr(sessions.scratch, "process_evidence", sessions.scratch.ProcessEvidence)
    old = datetime.now(UTC) - timedelta(days=8)
    record = dict(schema_version=2, task_id="child", run_nonce="a" * 32, agent="claude", claude_account="a",
                  mode="workspace-write", provider_pgid=None, started_at=(old - timedelta(hours=1)).isoformat(),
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

    def run(*, age_days: float | None = None, apply: bool = True, **changes):
        data = dict(record)
        if age_days is not None:
            when = datetime.now(UTC) - timedelta(days=age_days)
            data["started_at"] = (when - timedelta(hours=1)).isoformat()
            data["finished_at"] = when.isoformat()
            os.utime(path, (when.timestamp() - 1,) * 2)
        (tmp_path / "child.json").write_text(json.dumps({**data, **changes}))
        return sessions.sweep(apply=apply)

    return path, run


def test_restore_preserves_bytes_permissions_and_age(worker, monkeypatch):
    path, run = worker
    raw, before = path.read_bytes(), path.stat()
    monkeypatch.delenv("LU_SESSION_TRANSCRIPT_COMPRESS")
    assert run(parent_task_id="driver")["GB"] == len(raw) / 1e9 and path.exists()
    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_COMPRESS", "1")
    assert run(parent_task_id="driver")["compressed"] == 1 and not path.exists()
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


def test_open_and_nonterminal_or_lead_sessions_stay_plain(worker, monkeypatch):
    """Defect class: open, live, nonterminal, orchestrator, or post-run modified sessions are compressed."""
    path, run = worker
    with path.open("rb"):
        assert run()["compressed"] == 0
    assert run(status="running")["files"] == 0
    assert run(status="waiting")["files"] == 0
    assert run(orchestrator=None)["files"] == 0
    assert run(orchestrator=True)["files"] == 0
    assert run(orchestrator={"stream": "epic:3198"})["files"] == 0
    assert run(mode="orchestrator")["files"] == 0
    assert run(options={"orchestrator_stream": "epic:3198"})["files"] == 0
    monkeypatch.setattr(
        sessions.scratch, "process_evidence",
        lambda: sessions.scratch.ProcessEvidence(live_sessions=frozenset({path.stem})),
    )
    assert run()["files"] == 0
    monkeypatch.setattr(sessions.scratch, "process_evidence", sessions.scratch.ProcessEvidence)
    path.touch()
    assert run()["files"] == 0 and path.exists()


@pytest.mark.parametrize("fields", [{}, {"parent_task_id": None}])
def test_parentless_settled_worker_compresses(worker, monkeypatch, fields):
    """Defect class: settled Claude worker records without parent_task_id are skipped."""
    path, run = worker
    monkeypatch.delenv("LU_SESSION_TRANSCRIPT_COMPRESS")
    assert run(**fields)["files"] == 1 and path.exists()
    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_COMPRESS", "1")
    report = run(**fields)
    assert report["files"] == 1 and report["compressed"] == 1
    assert not path.exists() and path.with_suffix(".jsonl.gz").exists()


def test_unproven_interactive_session_stays_plain(worker, tmp_path):
    """Defect class: an interactive transcript with no proving worker record or init event is compressed."""
    worker_path, run = worker
    interactive_sid = str(uuid4())
    interactive = worker_path.with_name(f"{interactive_sid}.jsonl")
    interactive.write_bytes(worker_path.read_bytes())
    os.utime(interactive, (worker_path.stat().st_mtime,) * 2)
    log = tmp_path / "logs/child.stdout.log"
    init = log.read_text()
    log.write_text(json.dumps({"type": "user", "message": interactive_sid}) + "\n")
    report = run()
    assert report["files"] == 0 and report["compressed"] == 0
    assert worker_path.exists() and interactive.exists()

    log.write_text(log.read_text() + init)
    report = run()
    assert report["files"] == 1 and report["compressed"] == 1
    assert not worker_path.exists() and worker_path.with_suffix(".jsonl.gz").exists()
    assert interactive.exists() and not interactive.with_suffix(".jsonl.gz").exists()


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


def test_younger_transcript_than_min_age_days_stays_plain(worker, monkeypatch):
    """Defect class: transcripts younger than default or configured LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS are taken."""
    path, run = worker
    assert run(age_days=6)["files"] == 0 and path.exists()
    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS", "30")
    assert run(age_days=29)["files"] == 0 and path.exists()
    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS", "2")
    assert run(age_days=1.5)["files"] == 0 and path.exists()
    report = run(age_days=2.5)
    assert report["min_age_days"] == 2 and report["compressed"] == 1 and not path.exists()


@pytest.mark.parametrize("bad", ["", " ", "0", "07", "1", "31", "-7", "+7", "7.0", " 7", "7 ", "abc", "١٠"])
def test_invalid_min_age_days_changes_no_file_and_reports_error(worker, monkeypatch, capsys, bad):
    """Defect class: invalid LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS compresses files or fails without an error."""
    path, run = worker
    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS", bad)
    report = run()
    assert report["errors"] == 1 and report["files"] == 0 and report["compressed"] == 0
    assert report["min_age_days"] is None and "LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS" in report["error"]
    assert "LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS" in capsys.readouterr().err
    assert path.exists() and not path.with_suffix(".jsonl.gz").exists()


def test_cli_report_only_uses_and_reports_min_age_days(worker, monkeypatch, capsys):
    """Defect class: report-only CLI ignores LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS, omits min_age_days, or exits 0 on bad age."""
    path, run = worker
    assert run(age_days=5, apply=False)["files"] == 0
    assert sessions.main([]) == 0
    default_out = json.loads(capsys.readouterr().out)
    assert default_out["min_age_days"] == 7 and default_out["files"] == 0 and path.exists()

    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS", "4")
    assert sessions.main([]) == 0
    custom_out = json.loads(capsys.readouterr().out)
    assert custom_out["min_age_days"] == 4 and custom_out["files"] == 1 and custom_out["compressed"] == 0
    assert path.exists() and not path.with_suffix(".jsonl.gz").exists()

    monkeypatch.setenv("LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS", "1")
    assert sessions.main([]) == 1
    captured = capsys.readouterr()
    err_out = json.loads(captured.out)
    assert err_out["errors"] == 1 and err_out["min_age_days"] is None and path.exists()
    assert "LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS" in err_out["error"] and "LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS" in captured.err

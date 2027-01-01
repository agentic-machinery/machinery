"""Real-file tests for settled task ``.artifacts`` zstd packing."""

from __future__ import annotations

import hashlib
import json
import os
import random
import stat
import subprocess
import sys
from compression import zstd
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.config_layer import CONFIG_DIR_ENV
from lu_machinery.dispatcher import worker
from lu_machinery.maintenance import task_folder_pack as pack
from lu_machinery.maintenance import task_log_retention as retention
from lu_machinery.orchestration import fleet_repos, issue_stream_audit

FIXED_NOW = datetime(2027, 1, 1, 15, 30, 0, tzinfo=UTC)


def _setup_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    live_workers: set[str] | None = None,
) -> tuple[Path, Path, Path, datetime, datetime]:
    tasks = tmp_path / "batch_state" / "tasks"
    archive = tasks / "archive"
    archive.mkdir(parents=True)
    monkeypatch.delenv("LU_HOST_CONTEXT", raising=False)
    empty_config = tmp_path / "empty-config"
    empty_config.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(empty_config))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv("LU_TASK_RETENTION_APPLY", raising=False)
    monkeypatch.delenv("LU_TASK_LOG_COMPRESS", raising=False)
    monkeypatch.delenv("LU_TASK_FOLDER_PACK", raising=False)
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)

    hold_list = tmp_path / "holds.json"
    hold_list.write_text('{"schema":"batch-state-retention.v1","holds":[]}', encoding="utf-8")
    monkeypatch.setattr(retention, "RETENTION_LIST", hold_list)
    repo = fleet_repos.FleetRepo("fixture", "org/repo", "fixture", "public-fixture")
    monkeypatch.setattr(retention, "load_fleet_repos", lambda: {repo.key: repo})
    monkeypatch.setattr(retention, "fetch_open_prs", lambda _slug: [])
    monkeypatch.setattr(retention, "_tracker_refs", set)
    monkeypatch.setattr(issue_stream_audit, "fetch_open_issues", lambda **_kwargs: [])

    live = live_workers or set()
    monkeypatch.setattr(retention, "worker_liveness", lambda rec: rec["task_id"] in live)
    orig_provider = retention.worker._provider_alive
    monkeypatch.setattr(
        retention.worker,
        "_provider_alive",
        lambda rec: (rec["task_id"] in live if rec.get("launch_mode") == "scope" else orig_provider(rec)),
    )
    old = FIXED_NOW - timedelta(days=4)
    return tasks, archive, hold_list, FIXED_NOW, old


def _write_record(
    where: Path,
    task_id: str,
    *,
    finished: datetime,
    name: str | None = None,
    **extra: object,
) -> Path:
    rec: dict[str, object] = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": "a" * 32,
        "status": "done",
        "mode": "workspace-write",
        "finished_at": finished.isoformat(),
        "pid": None,
        "provider_pgid": None,
    }
    rec.update(extra)
    path = where / (name or f"{task_id}.json")
    path.write_text(json.dumps(rec), encoding="utf-8")
    return path


def _write_artifact(
    tasks: Path,
    task_id: str,
    rel: str,
    data: bytes,
    *,
    mtime: datetime,
    mode: int = 0o640,
    parent: str = "",
) -> Path:
    base = (tasks / parent / f"{task_id}.artifacts") if parent else (tasks / f"{task_id}.artifacts")
    target = base / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    target.chmod(mode)
    ts = mtime.timestamp()
    os.utime(target, (ts, ts))
    return target


def _compressible_payload(tag: str, size: int = 64 * 1024) -> bytes:
    line = f'{{"tag":"{tag}","line":"repeatable artifact log entry for lossless packing"}}\n'.encode()
    return (line * ((size // len(line)) + 1))[:size]


def _incompressible_payload(seed: int, size: int = 64 * 1024) -> bytes:
    return random.Random(seed).randbytes(size)


def test_pack_round_trip_mode_mtime_manifest_and_second_run_noop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: packed files lose bytes/mode/mtime, overwrite .zst, skip manifest, or re-try incompressible files."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)

    compact_data = _compressible_payload("compact", 48 * 1024)
    compact_sha = hashlib.sha256(compact_data).hexdigest()
    compact_name = f"audit_files-{compact_sha}.json"
    _write_record(
        tasks,
        "job-pack",
        finished=old,
        audit={"actual": {"files": {"path": f"job-pack.artifacts/{compact_name}", "sha256": compact_sha, "count": 1}}},
    )

    raw_top = _compressible_payload("top", 72 * 1024)
    raw_nested = _compressible_payload("nested", 48 * 1024)
    raw_small = _compressible_payload("small", 16 * 1024)
    raw_rand = _incompressible_payload(42, 64 * 1024)
    raw_exec = _compressible_payload("exec", 48 * 1024)
    raw_git = _compressible_payload("git", 48 * 1024)
    raw_linked = _compressible_payload("linked", 48 * 1024)
    raw_existing = _compressible_payload("existing", 48 * 1024)
    sentinel_zst = b"preexisting-zst-must-never-be-overwritten"

    p_top = _write_artifact(tasks, "job-pack", "report.json", raw_top, mtime=old, mode=0o640)
    p_nested = _write_artifact(tasks, "job-pack", "sub/trace.jsonl", raw_nested, mtime=old, mode=0o600)
    p_small = _write_artifact(tasks, "job-pack", "tiny.txt", raw_small, mtime=old)
    p_rand = _write_artifact(tasks, "job-pack", "random.bin", raw_rand, mtime=old)
    p_exec = _write_artifact(tasks, "job-pack", "run.sh", raw_exec, mtime=old, mode=0o750)
    p_git = _write_artifact(tasks, "job-pack", ".git/objects/pack.dat", raw_git, mtime=old)
    p_linked = _write_artifact(tasks, "job-pack", "linked.log", raw_linked, mtime=old)
    os.link(p_linked, tmp_path / "external-hardlink.log")
    p_existing = _write_artifact(tasks, "job-pack", "existing.log", raw_existing, mtime=old)
    p_existing_zst = _write_artifact(tasks, "job-pack", "existing.log.zst", sentinel_zst, mtime=old)
    p_compact = _write_artifact(tasks, "job-pack", compact_name, compact_data, mtime=old)
    p_symlink = tasks / "job-pack.artifacts" / "link.txt"
    p_symlink.symlink_to(p_top)

    top_before = p_top.stat()
    nested_before = p_nested.stat()

    # Default report mode changes nothing on disk and projects exact savings.
    preview = pack.sweep(tasks, apply=False, as_of=now)
    assert preview.errors == 0
    assert preview.would_pack_files == 2
    assert preview.would_pack_before_bytes == len(raw_top) + len(raw_nested)
    assert 0 < preview.would_pack_after_bytes < preview.would_pack_before_bytes // 4
    assert preview.incompressible_files == 1
    assert preview.packed_files == 0
    assert p_top.exists() and not p_top.with_name("report.json.zst").exists()
    assert not (tasks / "job-pack.artifacts" / pack.PACKED_MANIFEST_NAME).exists()

    # Apply mode packs only the two eligible compressible files.
    applied = pack.sweep(tasks, apply=True, as_of=now)
    assert applied.errors == 0
    assert applied.packed_files == 2
    assert applied.packed_before_bytes == len(raw_top) + len(raw_nested)
    assert applied.packed_after_bytes == preview.would_pack_after_bytes
    assert applied.incompressible_files == 1

    z_top = p_top.with_name("report.json.zst")
    z_nested = p_nested.with_name("trace.jsonl.zst")
    assert not p_top.exists() and z_top.is_file()
    assert not p_nested.exists() and z_nested.is_file()
    assert zstd.decompress(z_top.read_bytes()) == raw_top
    assert zstd.decompress(z_nested.read_bytes()) == raw_nested
    assert pack.read_artifact_bytes(p_top) == raw_top
    assert pack.read_artifact_bytes(p_nested) == raw_nested
    assert pack.read_artifact_bytes(p_small) == raw_small

    top_after = z_top.stat()
    nested_after = z_nested.stat()
    assert stat.S_IMODE(top_after.st_mode) == stat.S_IMODE(top_before.st_mode) == 0o640
    assert top_after.st_mtime_ns == top_before.st_mtime_ns
    assert stat.S_IMODE(nested_after.st_mode) == stat.S_IMODE(nested_before.st_mode) == 0o600
    assert nested_after.st_mtime_ns == nested_before.st_mtime_ns

    # PACKED.tsv first line tells how to read a file, followed by header and rows.
    manifest_lines = (tasks / "job-pack.artifacts" / pack.PACKED_MANIFEST_NAME).read_text(encoding="utf-8").splitlines()
    assert "zstd -d NAME.zst" in manifest_lines[0]
    assert manifest_lines[1] == "name\tsize\tsha256"
    assert set(manifest_lines[2:]) == {
        f"report.json\t{len(raw_top)}\t{hashlib.sha256(raw_top).hexdigest()}",
        f"sub/trace.jsonl\t{len(raw_nested)}\t{hashlib.sha256(raw_nested).hexdigest()}",
    }

    # Ineligible, protected, and pre-existing .zst files remain untouched, with split skip reasons.
    assert applied.skipped_by_reason["executable"] == 1
    assert applied.skipped_by_reason["multi_linked"] == 1
    assert applied.skipped_by_reason["too_small"] == 1
    assert applied.skipped_by_reason["zst_exists"] == 1
    assert applied.skipped_by_reason["reader_protected"] == 1
    assert p_small.read_bytes() == raw_small
    assert p_rand.read_bytes() == raw_rand
    assert p_exec.read_bytes() == raw_exec
    assert p_git.read_bytes() == raw_git
    assert p_linked.read_bytes() == raw_linked
    assert p_existing.read_bytes() == raw_existing
    assert p_existing_zst.read_bytes() == sentinel_zst
    assert p_compact.read_bytes() == compact_data
    assert p_symlink.is_symlink()

    # Second run does nothing and does NOT retry the incompressible file.
    attempts: list[str] = []
    real_write_temp = pack._write_and_verify_temp

    def spy_write_temp(*args, **kwargs):
        attempts.append("called")
        return real_write_temp(*args, **kwargs)

    monkeypatch.setattr(pack, "_write_and_verify_temp", spy_write_temp)
    second = pack.sweep(tasks, apply=True, as_of=now)
    assert second.errors == 0
    assert second.packed_files == 0
    assert second.incompressible_files == 0
    assert second.cached_incompressible_files == 1
    assert attempts == []


@pytest.mark.parametrize("cutoff_stage", [
    "after_temp_write",
    "before_place",
    "after_place_before_manifest",
    "after_manifest_before_unlink",
])
def test_cutoff_after_each_step_loses_nothing_and_recovers(
    cutoff_stage: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: crash after any packing step loses data or leaves permanent half files."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "job-crash", finished=old)
    raw = _compressible_payload("crash", 64 * 1024)
    p = _write_artifact(tasks, "job-crash", "data.log", raw, mtime=old)
    z = p.with_name("data.log.zst")
    art_dir = tasks / "job-crash.artifacts"

    real_write = pack._write_and_verify_temp
    real_place = pack._place_zst
    real_manifest = pack._append_packed_manifest
    real_unlink = pack._unlink_original

    if cutoff_stage == "after_temp_write":
        # Simulate a hard process kill leaving a half-written .task-pack.*.tmp behind (bypassing finally).
        abandoned = art_dir / f".task-pack.{os.getpid()}.0123456789abcdef.tmp"
        abandoned.write_bytes(b"half-written-zstd-frame")
        assert p.read_bytes() == raw
        recovered = pack.sweep(tasks, apply=True, as_of=now)
        assert recovered.cleaned_tmp == 1
        assert recovered.packed_files == 1
        assert not abandoned.exists()
        assert not p.exists() and zstd.decompress(z.read_bytes()) == raw
        return

    if cutoff_stage == "before_place":
        def stop_before_place(dir_fd: int, tmp_name: str, dst_name: str) -> None:
            raise KeyboardInterrupt("simulated kill before rename")

        monkeypatch.setattr(pack, "_place_zst", stop_before_place)
        with pytest.raises(KeyboardInterrupt):
            pack.sweep(tasks, apply=True, as_of=now)
        assert p.read_bytes() == raw
        assert not z.exists()
        assert list(art_dir.glob(".task-pack.*.tmp")) == []
        monkeypatch.setattr(pack, "_place_zst", real_place)
        recovered = pack.sweep(tasks, apply=True, as_of=now)
        assert recovered.packed_files == 1
        assert not p.exists() and zstd.decompress(z.read_bytes()) == raw
        return

    if cutoff_stage == "after_place_before_manifest":
        def stop_before_manifest(*args, **kwargs) -> None:
            raise KeyboardInterrupt("simulated kill before PACKED.tsv")

        monkeypatch.setattr(pack, "_append_packed_manifest", stop_before_manifest)
        with pytest.raises(KeyboardInterrupt):
            pack.sweep(tasks, apply=True, as_of=now)
        # Both original and verified .zst exist; zero bytes lost; no half temp file left.
        assert p.read_bytes() == raw
        assert zstd.decompress(z.read_bytes()) == raw
        assert list(art_dir.glob(".task-pack.*.tmp")) == []
        monkeypatch.setattr(pack, "_append_packed_manifest", real_manifest)
        z_ino = z.stat().st_ino
        follow = pack.sweep(tasks, apply=True, as_of=now)
        assert follow.errors == 0
        assert follow.packed_files == 1
        assert z.stat().st_ino == z_ino
        assert not p.exists()
        assert zstd.decompress(z.read_bytes()) == raw
        assert pack.read_packed_manifest(art_dir)["data.log"] == (len(raw), hashlib.sha256(raw).hexdigest())
        return

    # after_manifest_before_unlink
    def stop_before_unlink(*args, **kwargs) -> None:
        raise KeyboardInterrupt("simulated kill before removing original")

    monkeypatch.setattr(pack, "_unlink_original", stop_before_unlink)
    with pytest.raises(KeyboardInterrupt):
        pack.sweep(tasks, apply=True, as_of=now)
    assert p.read_bytes() == raw
    assert zstd.decompress(z.read_bytes()) == raw
    assert (art_dir / pack.PACKED_MANIFEST_NAME).is_file()
    z_ino = z.stat().st_ino
    monkeypatch.setattr(pack, "_unlink_original", real_unlink)
    monkeypatch.setattr(pack, "_write_and_verify_temp", real_write)
    recovered = pack.sweep(tasks, apply=True, as_of=now)
    assert recovered.errors == 0
    assert recovered.packed_files == 1
    assert not p.exists()
    assert z.stat().st_ino == z_ino
    assert zstd.decompress(z.read_bytes()) == raw


def test_file_changed_while_packing_is_left_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: mutating a file mid-pack unlinks the new bytes or publishes stale .zst."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "job-race", finished=old)
    raw = _compressible_payload("before", 64 * 1024)
    p = _write_artifact(tasks, "job-race", "changing.log", raw, mtime=old)
    mutated = _compressible_payload("after!", 64 * 1024)
    assert len(mutated) == len(raw) and mutated != raw

    real_write = pack._write_and_verify_temp

    def mutate_during_pack(dir_fd: int, src_fd: int, src_info: os.stat_result, tmp_name: str, **kwargs):
        outcome = real_write(dir_fd, src_fd, src_info, tmp_name, **kwargs)
        p.write_bytes(mutated)
        os.utime(p, ns=(src_info.st_atime_ns, src_info.st_mtime_ns))
        return outcome

    monkeypatch.setattr(pack, "_write_and_verify_temp", mutate_during_pack)
    res = pack.sweep(tasks, apply=True, as_of=now)
    assert res.packed_files == 0
    assert p.read_bytes() == mutated
    assert not p.with_name("changing.log.zst").exists()
    assert not (tasks / "job-race.artifacts" / pack.PACKED_MANIFEST_NAME).exists()
    assert list((tasks / "job-race.artifacts").glob(".task-pack.*.tmp")) == []


def test_open_file_stays_unpacked_until_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: packing or reporting an open file as eligible while another reader holds it."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "job-open", finished=old)
    raw = _compressible_payload("open", 64 * 1024)
    p = _write_artifact(tasks, "job-open", "held.log", raw, mtime=old)

    # Same-process open descriptor.
    with p.open("rb"):
        rep = pack.sweep(tasks, apply=False, as_of=now)
        assert rep.would_pack_files == 0
        assert rep.skipped_by_reason["open_file"] == 1
        app = pack.sweep(tasks, apply=True, as_of=now)
        assert app.packed_files == 0
        assert app.skipped_by_reason["open_file"] == 1
        assert p.exists() and not p.with_name("held.log.zst").exists()

    # Cross-process open descriptor.
    script = "import sys\nwith open(sys.argv[1], 'rb'):\n print('open', flush=True)\n sys.stdin.read()\n"
    with subprocess.Popen(
        [sys.executable, "-c", script, str(p)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        assert child.stdout is not None and child.stdout.readline() == b"open\n"
        app_sub = pack.sweep(tasks, apply=True, as_of=now)
        assert app_sub.packed_files == 0
        assert app_sub.skipped_by_reason["open_file"] == 1
        assert p.exists() and not p.with_name("held.log.zst").exists()

    # Once all holders close it, packing succeeds.
    done = pack.sweep(tasks, apply=True, as_of=now)
    assert done.packed_files == 1
    assert not p.exists() and zstd.decompress(p.with_name("held.log.zst").read_bytes()) == raw


def test_held_live_young_and_coordinator_families_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: held, live, young, orphan, or coordinator families get packed."""
    tasks, _archive, hold_list, now, old = _setup_store(
        tmp_path, monkeypatch, live_workers={"live-worker"},
    )
    young = now - timedelta(days=1)
    payload = _compressible_payload("protect", 64 * 1024)

    # Coordinator/lead by turn-* name and by retention._is_worker_family lead markers.
    _write_record(tasks, "turn-ops-lead9", finished=old)
    _write_record(tasks, "coord-by-mode", finished=old, mode="orchestrator")
    _write_record(tasks, "lead-handoff", finished=old, handoff_receipt={"id": "h1"})
    _write_record(tasks, "lead-successor", finished=old, successor_of="earlier-turn")
    _write_record(tasks, "lead-role", finished=old, research_role="lead")
    # Live jobs: running status and live worker liveness.
    _write_record(tasks, "running-job", finished=old, status="running")
    _write_record(tasks, "live-worker", finished=old, pid=1234, launch_mode="scope")
    # Young job (<2d) and old job with young file (<2d).
    _write_record(tasks, "young-job", finished=young)
    _write_record(tasks, "young-file-job", finished=old)
    # Held/kept families: retention hold, batch_state hold, open PR, driver_state tracker, orphan.
    _write_record(tasks, "held-record", finished=old, worktree_retention_hold=True)
    _write_record(tasks, "held-batch", finished=old)
    _write_record(tasks, "held-pr", finished=old, pr=77)
    _write_record(tasks, "held-tracker", finished=old)
    # Eligible control job.
    _write_record(tasks, "eligible-job", finished=old)

    hold_list.write_text(
        json.dumps({"schema": "batch-state-retention.v1", "holds": [
            {"path": "batch_state/tasks/held-batch.artifacts", "reason": "test hold"},
        ]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(retention, "fetch_open_prs", lambda _slug: [{"number": 77, "headRefName": "branch"}])
    monkeypatch.setattr(retention, "_tracker_refs", lambda: {"held-tracker"})

    protected_ids = [
        "turn-ops-lead9", "coord-by-mode", "lead-handoff", "lead-successor", "lead-role",
        "running-job", "live-worker", "young-job",
        "held-record", "held-batch", "held-pr", "held-tracker", "orphan-dir",
    ]
    protected_files = [_write_artifact(tasks, tid, "out.log", payload, mtime=old) for tid in protected_ids]
    young_file = _write_artifact(tasks, "young-file-job", "fresh.log", payload, mtime=young)
    eligible_file = _write_artifact(tasks, "eligible-job", "out.log", payload, mtime=old)

    res = pack.sweep(tasks, apply=True, as_of=now)
    assert res.errors == 0
    assert res.packed_files == 1
    assert not eligible_file.exists() and eligible_file.with_name("out.log.zst").is_file()
    for pf in (*protected_files, young_file):
        assert pf.read_bytes() == payload, pf
        assert not pf.with_name(pf.name + ".zst").exists(), pf
    assert res.held_by_reason["coordinator"] == 5
    assert res.held_by_reason["task_not_settled"] == 1
    assert res.held_by_reason["task_liveness_unproven"] == 1
    assert res.held_by_reason["task_too_recent"] == 1
    assert res.held_by_reason["retention_hold"] == 1
    assert res.held_by_reason["batch_state_hold"] == 1
    assert res.held_by_reason["open_pr"] == 1
    assert res.held_by_reason["driver_state"] == 1
    assert res.held_by_reason["task_record_missing"] == 1


def test_time_limit_and_backup_window_stop_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: run ignores 10-minute budget or runs during the 23:15-01:00 UTC backup window."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "job-budget", finished=old)
    p1 = _write_artifact(tasks, "job-budget", "a.log", _compressible_payload("a", 64 * 1024), mtime=old)
    p2 = _write_artifact(tasks, "job-budget", "b.log", _compressible_payload("b", 64 * 1024), mtime=old)
    p3 = _write_artifact(tasks, "job-budget", "c.log", _compressible_payload("c", 64 * 1024), mtime=old)

    # Backup window boundaries.
    assert not pack.in_backup_window(datetime(2027, 1, 1, 23, 14, 59, tzinfo=UTC))
    assert pack.in_backup_window(datetime(2027, 1, 1, 23, 15, 0, tzinfo=UTC))
    assert pack.in_backup_window(datetime(2027, 1, 2, 0, 0, 0, tzinfo=UTC))
    assert pack.in_backup_window(datetime(2027, 1, 2, 0, 59, 59, tzinfo=UTC))
    assert not pack.in_backup_window(datetime(2027, 1, 2, 1, 0, 0, tzinfo=UTC))

    # Starting inside the backup window stops immediately without touching files.
    bw = pack.sweep(tasks, apply=True, as_of=datetime(2027, 1, 1, 23, 30, 0, tzinfo=UTC))
    assert bw.stopped_reason == "backup_window"
    assert bw.packed_files == 0
    assert all(p.exists() for p in (p1, p2, p3))

    # Monotonic clock crossing max_seconds right after the first file stops cleanly without half files.
    clock_now = [0.0]
    real_pack_one = pack._pack_one_file

    def pack_one_then_expire(*args, **kwargs):
        out = real_pack_one(*args, **kwargs)
        clock_now[0] = 15.0
        return out

    monkeypatch.setattr(pack, "_pack_one_file", pack_one_then_expire)
    limited = pack.sweep(tasks, apply=True, max_seconds=10.0, as_of=now, monotonic_fn=lambda: clock_now[0])
    assert limited.stopped_reason == "time_limit"
    assert limited.errors == 0
    assert limited.packed_files == 1
    assert not p1.exists() and p1.with_name("a.log.zst").is_file()
    assert p2.exists() and p3.exists()
    assert list((tasks / "job-budget.artifacts").glob(".task-pack.*.tmp")) == []

    # Mid-run crossing into 23:15 UTC backup window stops cleanly before packing remaining files.
    wall = [datetime(2027, 1, 1, 23, 14, 59, tzinfo=UTC)]

    def pack_one_then_enter_backup(*args, **kwargs):
        out = real_pack_one(*args, **kwargs)
        wall[0] = datetime(2027, 1, 1, 23, 15, 0, tzinfo=UTC)
        return out

    monkeypatch.setattr(pack, "_pack_one_file", pack_one_then_enter_backup)
    bw_mid = pack.sweep(tasks, apply=True, now_fn=lambda: wall[0])
    assert bw_mid.stopped_reason == "backup_window"
    assert bw_mid.packed_files == 1
    assert not p2.exists() and p3.exists()

    # Follow-up run finishes remaining file.
    monkeypatch.setattr(pack, "_pack_one_file", real_pack_one)
    rest = pack.sweep(tasks, apply=True, as_of=now)
    assert rest.stopped_reason == "complete"
    assert rest.packed_files == 1
    assert not p3.exists()


def test_scheduled_hook_cli_and_withheld_keep_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: daily --scheduled hook runs off-hour, skips packing, ignores switches, or fails open on withheld keep set."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "job-sched", finished=old)
    raw = _compressible_payload("sched", 64 * 1024)
    p = _write_artifact(tasks, "job-sched", "out.log", raw, mtime=old)

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(retention, "datetime", _FrozenDateTime)
    monkeypatch.setattr(pack, "datetime", _FrozenDateTime)

    # Off-hour scheduled run skips both cleaner and packer (once-a-day schedule).
    monkeypatch.setenv("LU_TASK_RETENTION_HOUR_UTC", str((now.hour + 1) % 24))
    monkeypatch.setenv("LU_TASK_RETENTION_APPLY", "1")
    assert retention.main(["--scheduled"]) == 0
    assert capsys.readouterr().out == ""
    assert p.exists()

    # On-hour scheduled run validates LU_TASK_FOLDER_PACK and runs the packer.
    monkeypatch.setenv("LU_TASK_RETENTION_HOUR_UTC", str(now.hour))
    monkeypatch.setenv("LU_TASK_FOLDER_PACK", "yes")
    assert retention.main(["--scheduled"]) == 1
    capsys.readouterr()

    # LU_TASK_FOLDER_PACK=0 keeps scheduled run report-only even with LU_TASK_RETENTION_APPLY=1.
    monkeypatch.setenv("LU_TASK_FOLDER_PACK", "0")
    assert retention.main(["--scheduled"]) == 0
    out_off = capsys.readouterr().out
    assert "task-folder-pack mode=report " in out_off and "would_pack_files=1" in out_off
    assert p.exists()

    # Default LU_TASK_FOLDER_PACK (unset -> "1") with LU_TASK_RETENTION_APPLY=1 packs on the daily scheduled run.
    monkeypatch.delenv("LU_TASK_FOLDER_PACK", raising=False)
    assert retention.main(["--scheduled"]) == 0
    out_on = capsys.readouterr().out
    assert "task-folder-pack mode=apply " in out_on and "packed_files=1" in out_on
    assert not p.exists() and zstd.decompress(p.with_name("out.log.zst").read_bytes()) == raw

    # CLI --json report mode and --tasks-dir.
    assert pack.main(["--tasks-dir", str(tasks), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "report" and data["folders_eligible"] == 1 and data["packed_files"] == 0

    # Withheld keep source fails closed and packs nothing.
    p2 = _write_artifact(tasks, "job-sched", "second.log", raw, mtime=old)
    monkeypatch.setattr(
        retention,
        "_keep_set",
        lambda _root, *, apply, include_stats=True: retention.KeepSet(
            withheld="driver_state", withheld_error="OperationalError",
        ),
    )
    withheld = pack.sweep(tasks, apply=True, as_of=now)
    assert withheld.errors == 1 and withheld.withheld == "driver_state" and withheld.packed_files == 0
    assert p2.exists() and not p2.with_name("second.log.zst").exists()


def test_unreadable_model_stats_stops_cleaner_but_not_packer_and_prep_counts_toward_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: unreadable model_stats withholds packer, fails to withhold cleaner, or prep bypasses max_seconds."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "job-stats", finished=old)
    raw = _compressible_payload("stats", 64 * 1024)
    p = _write_artifact(tasks, "job-stats", "out.log", raw, mtime=old)
    # Plant a corrupt task record that makes model_stats_rows.backfill report unreadable=1.
    (tasks / "broken-stats-record.json").write_text("{not valid json", encoding="utf-8")

    # Cleaner MUST still withhold on model_stats.
    cleaner_res = retention.sweep(
        tasks,
        cutoff=(now - timedelta(days=7)).timestamp(),
        apply=False,
        as_of=now.timestamp(),
    )
    assert cleaner_res.withheld == "model_stats"
    assert cleaner_res.errors == 1

    # Preparation exceeding max_seconds stops immediately before packing any folder.
    mono = [0.0]
    real_keep_set = retention._keep_set

    def slow_keep_set(*args, **kwargs):
        out = real_keep_set(*args, **kwargs)
        mono[0] = 25.0
        return out

    monkeypatch.setattr(retention, "_keep_set", slow_keep_set)
    prep_stopped = pack.sweep(tasks, apply=True, max_seconds=10.0, as_of=now, monotonic_fn=lambda: mono[0])
    assert prep_stopped.stopped_reason == "time_limit" and prep_stopped.errors == 0 and prep_stopped.packed_files == 0
    assert p.exists()

    # With normal budget, packer ignores model_stats and packs cleanly.
    monkeypatch.setattr(retention, "_keep_set", real_keep_set)
    pack_res = pack.sweep(tasks, apply=True, as_of=now)
    assert pack_res.withheld == "none" and pack_res.errors == 0 and pack_res.packed_files == 1
    assert not p.exists() and zstd.decompress(p.with_name("out.log.zst").read_bytes()) == raw


def test_lower_process_priority_sets_nice_19_in_subprocess() -> None:
    """Defect class: lower_process_priority fails to lower CPU scheduling priority."""
    code = (
        "import os; from lu_machinery.maintenance.task_folder_pack import lower_process_priority; "
        "lower_process_priority(); print(os.nice(0))"
    )
    proc = subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True, timeout=15)
    assert int(proc.stdout.strip()) == 19


def test_published_duplicate_folder_left_unpacked_for_retention_reclaim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F1): packing published-duplicate .artifacts makes them permanently unreclaimable by retention."""
    from lu_machinery.common.task_scratch import fd_mount_id
    from lu_machinery.fleet import regenerable_output

    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    repo = tmp_path / "published-repo"
    (repo / "docs").mkdir(parents=True)
    pub_bytes = _compressible_payload("published", 64 * 1024)
    (repo / "docs" / "big.json").write_bytes(pub_bytes)
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.org",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.org"}
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "add", "docs/big.json"], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True, env=git_env)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", head], check=True, env=git_env)

    pub_roots = regenerable_output.PublishedArtifactRoots(repos=(("fixture", repo),))
    orig_keep_set = retention._keep_set

    def keep_with_published(root: Path, *, apply: bool, include_stats: bool = True) -> retention.KeepSet:
        ks = orig_keep_set(root, apply=apply, include_stats=include_stats)
        ks.published_roots = pub_roots
        return ks

    monkeypatch.setattr(retention, "_keep_set", keep_with_published)

    _write_record(tasks, "job-pub", finished=old)
    p_pub = _write_artifact(tasks, "job-pub", "docs/big.json", pub_bytes, mtime=old)
    _write_record(tasks, "job-unpub", finished=old)
    p_unpub = _write_artifact(tasks, "job-unpub", "docs/unique.json", _compressible_payload("unique", 64 * 1024), mtime=old)

    res = pack.sweep(tasks, apply=True, as_of=now)
    assert res.errors == 0
    assert res.held_by_reason["reclaimable_published"] == 1
    assert res.packed_files == 1
    assert p_pub.read_bytes() == pub_bytes
    assert not p_pub.with_name("big.json.zst").exists()
    assert not (tasks / "job-pub.artifacts" / pack.PACKED_MANIFEST_NAME).exists()
    assert not p_unpub.exists() and p_unpub.with_name("unique.json.zst").is_file()

    # Retention's own reclaim proof still succeeds on job-pub.artifacts after packing runs.
    tfd = os.open(tasks, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        mnt = fd_mount_id(tfd)
        assert mnt is not None
        proof = regenerable_output.prove_reclaimable_artifacts(
            tfd, "job-pub.artifacts", tasks / "job-pub.artifacts",
            roots=pub_roots, expected_dev=os.fstat(tfd).st_dev, expected_mount=mnt,
        )
        assert proof.reclaimable and proof.reason == "published_repositories"
    finally:
        os.close(tfd)


def test_non_utf8_filenames_skipped_without_aborting_sweep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F2): surrogate-escaped non-UTF-8 filenames crash PACKED.tsv or skip-cache writes."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "job-bytes", finished=old)
    art = tasks / "job-bytes.artifacts"
    art.mkdir()
    comp_bytes = _compressible_payload("nonutf8", 64 * 1024)
    incomp_bytes = _incompressible_payload(11, 64 * 1024)
    later_bytes = _compressible_payload("later", 64 * 1024)

    bad_comp = os.fsdecode(os.fsencode(art) + b"/caf\xe9.log")
    bad_incomp = os.fsdecode(os.fsencode(art) + b"/bin\xff.dat")
    ts = old.timestamp()
    for raw_path, data in ((bad_comp, comp_bytes), (bad_incomp, incomp_bytes)):
        with open(raw_path, "wb") as fh:
            fh.write(data)
        os.chmod(raw_path, 0o600)
        os.utime(raw_path, (ts, ts))
    p_later = _write_artifact(tasks, "job-bytes", "z-later.log", later_bytes, mtime=old)

    first = pack.sweep(tasks, apply=True, as_of=now)
    assert first.errors == 0 and first.withheld == "none"
    assert first.packed_files == 1
    assert first.skipped_by_reason["unsafe_name"] == 2
    assert not p_later.exists() and zstd.decompress(p_later.with_name("z-later.log.zst").read_bytes()) == later_bytes
    assert Path(bad_comp).read_bytes() == comp_bytes
    assert Path(bad_incomp).read_bytes() == incomp_bytes
    assert not Path(bad_comp + ".zst").exists()

    second = pack.sweep(tasks, apply=True, as_of=now)
    assert second.errors == 0 and second.withheld == "none" and second.packed_files == 0


def test_mid_file_time_limit_and_backup_window_abort_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F4): single multi-chunk file ignores time limit or backup window during apply compression."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "job-large", finished=old)
    raw = _compressible_payload("multichunk", 4 * 64 * 1024)
    p = _write_artifact(tasks, "job-large", "huge.log", raw, mtime=old)
    art = tasks / "job-large.artifacts"

    # Trigger time limit on the 2nd chunk read inside _write_and_verify_temp.
    mono_val = [0.0]
    read_calls = [0]
    real_read = os.read

    def read_advancing_mono(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        if n == pack._CHUNK_BYTES:
            read_calls[0] += 1
            if read_calls[0] >= 2:
                mono_val[0] = 20.0
        return data

    monkeypatch.setattr(os, "read", read_advancing_mono)
    res_tl = pack.sweep(tasks, apply=True, max_seconds=10.0, as_of=now, monotonic_fn=lambda: mono_val[0])
    assert res_tl.stopped_reason == "time_limit" and res_tl.errors == 0 and res_tl.packed_files == 0
    assert p.read_bytes() == raw and not p.with_name("huge.log.zst").exists()
    assert list(art.glob(".task-pack.*.tmp")) == []

    # Trigger 23:15 UTC backup window on the 2nd chunk read inside _write_and_verify_temp.
    wall = [datetime(2027, 1, 1, 23, 14, 59, tzinfo=UTC)]
    read_calls[0] = 0

    def read_entering_backup(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        if n == pack._CHUNK_BYTES:
            read_calls[0] += 1
            if read_calls[0] >= 2:
                wall[0] = datetime(2027, 1, 1, 23, 15, 0, tzinfo=UTC)
        return data

    monkeypatch.setattr(os, "read", read_entering_backup)
    res_bw = pack.sweep(tasks, apply=True, now_fn=lambda: wall[0])
    assert res_bw.stopped_reason == "backup_window" and res_bw.errors == 0 and res_bw.packed_files == 0
    assert p.read_bytes() == raw and not p.with_name("huge.log.zst").exists()
    assert list(art.glob(".task-pack.*.tmp")) == []


def test_seat_classification_packs_core_reviewer_research_worker_and_holds_coordinators(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: positive worker-only deletion rule blocks core, reviewer, and research jobs from packing."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    payload = _compressible_payload("seat-check", 64 * 1024)

    # Real-store ordinary job seats that MUST be packed.
    packable = [
        ("job-core", {"rules_seat": "core", "mode": "workspace-write"}),
        ("job-reviewer", {"rules_seat": "reviewer", "mode": "read-only"}),
        ("job-research", {"rules_seat": "research", "mode": "read-only", "research_role": "researcher"}),
        ("job-worker", {"rules_seat": "worker", "mode": "workspace-write"}),
    ]
    # Coordinator / lead seats that MUST stay untouched.
    held_leads = [
        ("job-coord-seat", {"rules_seat": "coordinator", "mode": "workspace-write"}),
        ("job-coord-start", {"rules_seat": "core", "start_page": "coordinator", "mode": "workspace-write"}),
        ("job-lead-no-turn", {"rules_seat": "core", "mode": "workspace-write", "handoff_receipt": {"id": "h9"}}),
        ("job-lead-stream", {"rules_seat": "core", "mode": "workspace-write", "options": {"stream": "ops"}}),
        ("turn-coord-1", {"rules_seat": "worker", "mode": "workspace-write"}),
    ]

    pack_files: list[Path] = []
    for tid, fields in packable:
        _write_record(tasks, tid, finished=old, **fields)
        pack_files.append(_write_artifact(tasks, tid, "out.log", payload, mtime=old))

    lead_files: list[Path] = []
    for tid, fields in held_leads:
        _write_record(tasks, tid, finished=old, **fields)
        lead_files.append(_write_artifact(tasks, tid, "out.log", payload, mtime=old))

    res = pack.sweep(tasks, apply=True, as_of=now)
    assert res.errors == 0
    assert res.packed_files == len(packable)
    assert res.held_by_reason["coordinator"] == len(held_leads)
    for pf in pack_files:
        assert not pf.exists() and zstd.decompress(pf.with_name("out.log.zst").read_bytes()) == payload
    for lf in lead_files:
        assert lf.read_bytes() == payload and not lf.with_name("out.log.zst").exists()


def test_packed_wav_preserves_backup_media_hold_and_torn_manifest_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F5 + torn PACKED.tsv): packing >5 MB WAV disarms media_lead_approval_required, or torn PACKED.tsv row merges next row."""
    from lu_machinery.common.task_scratch import fd_mount_id
    from lu_machinery.fleet import regenerable_output

    tasks, _archive, _holds, now, _old = _setup_store(tmp_path, monkeypatch)
    pre_rule_finished = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    _write_record(tasks, "job-wav", finished=pre_rule_finished)

    # Plant a torn prior PACKED.tsv lacking a trailing newline to prove append starts on a fresh line.
    art = tasks / "job-wav.artifacts"
    art.mkdir(parents=True, exist_ok=True)
    (art / pack.PACKED_MANIFEST_NAME).write_bytes(
        f"{pack.PACKED_MANIFEST_USAGE}\nname\tsize\tsha256\ntorn.log\t123".encode()
    )

    wav_raw = b"RIFF\x00\x00\x00\x00WAVEfmt " + (b"\x00\x01\x02\x03" * 1_500_000)
    wav_path = _write_artifact(tasks, "job-wav", "take.wav", wav_raw, mtime=pre_rule_finished)

    res = pack.sweep(tasks, apply=True, as_of=now)
    assert res.errors == 0 and res.packed_files == 1
    assert not wav_path.exists()
    packed_wav = wav_path.with_name("take.wav.zst")
    assert packed_wav.stat().st_size < regenerable_output.MEDIA_HOLD_THRESHOLD_BYTES
    assert pack.read_artifact_bytes(wav_path) == wav_raw
    manifest_map = pack.read_packed_manifest(art)
    assert manifest_map["take.wav"] == (len(wav_raw), hashlib.sha256(wav_raw).hexdigest())

    # Use a Sunday snapshot after file st_ctime and prove backup holds on media_lead_approval_required.
    base_day = (datetime.now(UTC) + timedelta(days=1)).date()
    snap_date = base_day + timedelta(days=(6 - base_day.weekday()) % 7)
    snap_started = datetime(snap_date.year, snap_date.month, snap_date.day, 1, 0, 0, tzinfo=UTC)
    as_of = snap_started + timedelta(days=2)
    kept_until = snap_date + timedelta(days=42)
    old_ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC).timestamp()
    for node in [*art.rglob("*"), art]:
        os.utime(node, (old_ts, old_ts))

    parent_fd = os.open(tasks, os.O_RDONLY | os.O_DIRECTORY)
    try:
        dev = os.fstat(parent_fd).st_dev
        mount = fd_mount_id(parent_fd)
        assert mount is not None
        child_fd = os.open(art.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            digest = regenerable_output.dir_tree_digest(child_fd, device=dev, mount_id=mount)
        finally:
            os.close(child_fd)
        assert digest.media_bytes == len(wav_raw)
        backup_manifest = regenerable_output.BackupManifest(
            snapshot="b" * 64,
            snapshot_started=snap_started,
            generated_at=snap_started,
            kept_until=kept_until,
            retention_policy=regenerable_output.BackupRetentionPolicy(keep_daily=7, keep_weekly=7, prune_weekday=0),
            folders={
                art.name: regenerable_output.BackupFolderEntry(
                    snapshot="b" * 64,
                    snapshot_started=snap_started,
                    kept_until=kept_until,
                    weekly=True,
                    files=digest.files,
                    bytes=digest.total_bytes,
                    sha256=digest.sha256,
                ),
            },
        )
        proof = regenerable_output.prove_backed_up_artifacts(
            parent_fd,
            art.name,
            art.name,
            task_id="job-wav",
            manifest=backup_manifest,
            media_releases=regenerable_output.MediaReleaseList(),
            as_of=as_of,
            newest_finished=pre_rule_finished,
            earliest_finished=pre_rule_finished,
            expected_dev=dev,
            expected_mount=mount,
        )
        assert (proof.reclaimable, proof.reason) == (False, "media_lead_approval_required")
    finally:
        os.close(parent_fd)


def test_identical_2mib_files_stay_unlinked_and_expire_in_one_backup_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F7): cross-job hard-linking breaks single-batch backed-up artifact expiry."""
    from lu_machinery.api import delegate_router, model_stats_rows
    from lu_machinery.common.task_scratch import fd_mount_id
    from lu_machinery.fleet import regenerable_output
    from lu_machinery.fleet_comms import peer_relay

    tasks, _archive, _holds, _now, _old = _setup_store(tmp_path, monkeypatch)
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)
    monkeypatch.setattr(peer_relay, "placed_review", lambda: False)
    monkeypatch.setattr(delegate_router.config, "BATCH_STATE_DIR", tasks.parent)

    # Future Wednesday expiry clock and its Sunday weekly snapshot, strictly after current kernel ctime.
    base = max(datetime.now(UTC) + timedelta(days=30), datetime(2027, 1, 13, tzinfo=UTC))
    expiry_now = (base + timedelta(days=(2 - base.weekday()) % 7)).replace(hour=10, minute=0, second=0, microsecond=0)
    snap_started = (expiry_now - timedelta(days=3)).replace(hour=0, minute=45)
    finished = snap_started - timedelta(days=10)
    pack_now = (snap_started - timedelta(days=2)).replace(hour=12, minute=0)

    # Exactly 2 MiB payload that compresses to ~1.2 MiB (<=85% ratio AND >1 MiB packed).
    two_mib = random.Random(2027).randbytes(1_200_000) + b"\x00" * (2 * 1024 * 1024 - 1_200_000)
    assert len(two_mib) == 2 * 1024 * 1024

    job_ids = ("job-dup-a", "job-dup-b", "job-dup-c")
    for tid in job_ids:
        _write_record(tasks, tid, finished=finished, rules_seat="worker", mode="workspace-write")
        _write_artifact(tasks, tid, "shared.bin", two_mib, mtime=finished, mode=0o640)

    pack_res = pack.sweep(tasks, apply=True, as_of=pack_now)
    assert pack_res.errors == 0
    assert pack_res.packed_files == 3

    packed_paths = [tasks / f"{tid}.artifacts" / "shared.bin.zst" for tid in job_ids]
    stats_before = [p.stat() for p in packed_paths]
    assert all(st.st_size > 1024 * 1024 for st in stats_before)

    # Backdate packed file mtimes before the Sunday snapshot and build COMPLETE weekly manifest.
    pre_snap_ts = (snap_started - timedelta(days=1)).timestamp()
    folders_manifest: dict[str, dict[str, object]] = {}
    citation = {
        "snapshot": "c" * 64,
        "snapshot_started": snap_started.isoformat(),
        "weekly": True,
        "kept_until": (snap_started.date() + timedelta(weeks=6)).isoformat(),
    }
    for tid in job_ids:
        art = tasks / f"{tid}.artifacts"
        for node in [*art.rglob("*"), art]:
            os.utime(node, (pre_snap_ts, pre_snap_ts))
        fd = os.open(art, os.O_RDONLY | os.O_DIRECTORY)
        try:
            mnt = fd_mount_id(fd)
            assert mnt is not None
            dg = regenerable_output.dir_tree_digest(fd, device=os.fstat(fd).st_dev, mount_id=mnt)
        finally:
            os.close(fd)
        folders_manifest[art.name] = {**citation, "files": dg.files, "bytes": dg.total_bytes, "sha256": dg.sha256}

    manifest_path = tmp_path / "backup-manifest.json"
    manifest_path.write_text(
        json.dumps({
            **citation,
            "schema": regenerable_output.BACKUP_MANIFEST_SCHEMA,
            "run": snap_started.strftime("%Y%m%dT%H%M%SZ"),
            "complete": True,
            "status": "COMPLETE",
            "generated_at": (snap_started + timedelta(hours=2)).isoformat(),
            "host": "fixture",
            "tasks_root": str(tasks),
            "retention_policy": {"keep_daily": 7, "keep_weekly": 7, "prune_weekday": 6},
            "digest_format": regenerable_output.BACKUP_DIGEST_FORMAT,
            "excluded_entries_recorded": False,
            "folders_total": len(folders_manifest),
            "folders_listed": len(folders_manifest),
            "folders_pending": 0,
            "incomplete_reason": None,
            "folders": folders_manifest,
        }),
        encoding="utf-8",
    )

    # Seed model_stats rows so task_log_retention runs cleanly without model_stats holds.
    rows = []
    for rec_path in sorted(tasks.glob("*.json")):
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        assert isinstance(rec, dict)
        if row := model_stats_rows.summary_row(rec_path, rec, rec_path.stat().st_mtime_ns):
            rows.append(row)
    stats_path = model_stats_rows.rows_path(tasks.parent)
    stats_path.parent.mkdir(parents=True, exist_ok=True)
    stats_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    class _FrozenExpiryDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return expiry_now if tz is None else expiry_now.astimezone(tz)

    monkeypatch.setattr(retention, "datetime", _FrozenExpiryDatetime)
    rc = retention.main(["--apply", "--expire-backed-up-artifacts", "--backup-manifest", str(manifest_path)])
    assert rc == 0
    for tid in job_ids:
        assert not (tasks / f"{tid}.artifacts").exists(), tid
    assert len({st.st_ino for st in stats_before}) == 3
    assert [st.st_nlink for st in stats_before] == [1, 1, 1]


def test_unrecorded_zst_recovery_finishes_matching_and_keeps_differing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (N2): unrecorded matching .zst stays stuck, truncated/foreign-meta .zst misbehaves, or #name row is dropped."""
    tasks, _archive, _holds, now, old = _setup_store(tmp_path, monkeypatch)
    trunc_jobs = (
        ("job-n2-a-trunc-3", "cut3.log", lambda z: z[:-3]),
        ("job-n2-a-trunc-half", "cuthalf.log", lambda z: z[: len(z) // 2]),
        ("job-n2-a-trunc-2b", "cut2b.log", lambda z: z[:2]),
        ("job-n2-a-trunc-0b", "cut0b.log", lambda _z: b""),
    )
    other_jobs = (
        "job-n2-b-hash",
        "job-n2-c-mode",
        "job-n2-c-mtime",
        "job-n2-diff",
        "job-n2-match",
        "job-n2-open",
        "job-n2-z-later",
    )
    for tid in (*(t for t, _, _ in trunc_jobs), *other_jobs):
        _write_record(tasks, tid, finished=old)

    # F1: cut-off or empty unrecorded .zst files must stay zst_exists without aborting later jobs.
    trunc_pairs: list[tuple[str, Path, Path, bytes, bytes]] = []
    for tid, fname, cutter in trunc_jobs:
        raw_t = _compressible_payload(tid, 64 * 1024)
        p_t = _write_artifact(tasks, tid, fname, raw_t, mtime=old, mode=0o640)
        z_t_bytes = cutter(zstd.compress(raw_t))
        z_t = _write_artifact(tasks, tid, f"{fname}.zst", z_t_bytes, mtime=old, mode=0o640)
        trunc_pairs.append((tid, p_t, z_t, raw_t, z_t_bytes))

    raw_hash = _compressible_payload("n2-hash", 64 * 1024)
    raw_mode = _compressible_payload("n2-mode", 64 * 1024)
    raw_mtime = _compressible_payload("n2-mtime", 64 * 1024)
    raw_match = _compressible_payload("n2-match", 64 * 1024)
    raw_diff = _compressible_payload("n2-diff", 64 * 1024)
    other_diff = _compressible_payload("n2-other-bytes", 64 * 1024)
    raw_open = _compressible_payload("n2-open", 64 * 1024)
    raw_later = _compressible_payload("n2-later", 64 * 1024)

    # Hash-prefixed filename recovered without prior PACKED.tsv row must remain readable via read_packed_manifest.
    p_hash = _write_artifact(tasks, "job-n2-b-hash", "#report.md", raw_hash, mtime=old, mode=0o640)
    z_hash = _write_artifact(tasks, "job-n2-b-hash", "#report.md.zst", zstd.compress(raw_hash), mtime=old, mode=0o640)
    z_hash_ino = z_hash.stat().st_ino

    # F2: unrecorded .zst with a different mode or mtime is not a packer leftover -> stay zst_exists, write no row.
    p_mode = _write_artifact(tasks, "job-n2-c-mode", "mode.log", raw_mode, mtime=old, mode=0o640)
    z_mode_bytes = zstd.compress(raw_mode)
    z_mode = _write_artifact(tasks, "job-n2-c-mode", "mode.log.zst", z_mode_bytes, mtime=old, mode=0o600)

    p_mtime = _write_artifact(tasks, "job-n2-c-mtime", "mtime.log", raw_mtime, mtime=old, mode=0o640)
    z_mtime_bytes = zstd.compress(raw_mtime)
    z_mtime = _write_artifact(
        tasks, "job-n2-c-mtime", "mtime.log.zst", z_mtime_bytes, mtime=old - timedelta(seconds=10), mode=0o640,
    )

    p_match = _write_artifact(tasks, "job-n2-match", "report.log", raw_match, mtime=old, mode=0o640)
    z_match = _write_artifact(tasks, "job-n2-match", "report.log.zst", zstd.compress(raw_match), mtime=old, mode=0o640)
    z_match_ino = z_match.stat().st_ino

    p_diff = _write_artifact(tasks, "job-n2-diff", "other.log", raw_diff, mtime=old, mode=0o640)
    z_diff_bytes = zstd.compress(other_diff)
    z_diff = _write_artifact(tasks, "job-n2-diff", "other.log.zst", z_diff_bytes, mtime=old, mode=0o640)

    p_open = _write_artifact(tasks, "job-n2-open", "held.log", raw_open, mtime=old, mode=0o640)
    z_open = _write_artifact(tasks, "job-n2-open", "held.log.zst", zstd.compress(raw_open), mtime=old, mode=0o640)
    z_open_ino = z_open.stat().st_ino

    p_later = _write_artifact(tasks, "job-n2-z-later", "after.log", raw_later, mtime=old, mode=0o640)

    with p_open.open("rb"):
        first = pack.sweep(tasks, apply=True, as_of=now)

    assert first.errors == 0
    assert first.packed_files == 3
    assert first.skipped_by_reason["zst_exists"] == 7
    assert first.skipped_by_reason["open_file"] == 1

    # F1: all 4 truncated/empty unrecorded .zst files stayed intact as zst_exists, and the later job still packed.
    for tid, p_t, z_t, raw_t, z_t_bytes in trunc_pairs:
        assert p_t.read_bytes() == raw_t, tid
        assert z_t.read_bytes() == z_t_bytes, tid
        assert not (tasks / f"{tid}.artifacts" / pack.PACKED_MANIFEST_NAME).exists(), tid
    assert not p_later.exists()
    assert zstd.decompress(p_later.with_name("after.log.zst").read_bytes()) == raw_later

    # F2: different mode or mtime left both files untouched and wrote no PACKED.tsv row.
    assert p_mode.read_bytes() == raw_mode and z_mode.read_bytes() == z_mode_bytes
    assert not (tasks / "job-n2-c-mode.artifacts" / pack.PACKED_MANIFEST_NAME).exists()
    assert p_mtime.read_bytes() == raw_mtime and z_mtime.read_bytes() == z_mtime_bytes
    assert not (tasks / "job-n2-c-mtime.artifacts" / pack.PACKED_MANIFEST_NAME).exists()

    # Hash-prefixed filename recovered and is parsed back by read_packed_manifest.
    assert not p_hash.exists()
    assert z_hash.stat().st_ino == z_hash_ino
    assert pack.read_packed_manifest(tasks / "job-n2-b-hash.artifacts")["#report.md"] == (
        len(raw_hash),
        hashlib.sha256(raw_hash).hexdigest(),
    )

    # Matching unrecorded .zst wrote its PACKED.tsv row and finished removing the original.
    assert not p_match.exists()
    assert z_match.stat().st_ino == z_match_ino
    assert zstd.decompress(z_match.read_bytes()) == raw_match
    assert pack.read_packed_manifest(tasks / "job-n2-match.artifacts")["report.log"] == (
        len(raw_match),
        hashlib.sha256(raw_match).hexdigest(),
    )

    # Differing unrecorded .zst left both untouched and wrote no PACKED.tsv row.
    assert p_diff.read_bytes() == raw_diff
    assert z_diff.read_bytes() == z_diff_bytes
    assert not (tasks / "job-n2-diff.artifacts" / pack.PACKED_MANIFEST_NAME).exists()

    # Open file stayed untouched until closed, then recovered cleanly on the next run.
    assert p_open.read_bytes() == raw_open
    assert not (tasks / "job-n2-open.artifacts" / pack.PACKED_MANIFEST_NAME).exists()

    second = pack.sweep(tasks, apply=True, as_of=now)
    assert second.errors == 0
    assert second.packed_files == 1
    assert not p_open.exists()
    assert z_open.stat().st_ino == z_open_ino
    assert pack.read_packed_manifest(tasks / "job-n2-open.artifacts")["held.log"] == (
        len(raw_open),
        hashlib.sha256(raw_open).hexdigest(),
    )

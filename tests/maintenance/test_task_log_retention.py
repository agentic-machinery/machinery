"""Defect-class tests for task-log retention byte preview and protection invariants."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.api import delegate_router, model_stats_rows
from lu_machinery.control_plane import driver_tracker
from lu_machinery.dispatcher import cli, store, worker
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.maintenance import task_log_retention
from lu_machinery.orchestration import fleet_repos, issue_stream_audit, release_pause, task_lifecycle
from lu_machinery.orchestration.task_record_store import task_state_lock
from lu_machinery.review import record_cf_verdict, review_lineage
from lu_machinery.telemetry import process_report
from tests.orchestration.test_task_lifecycle import _add, _behavior_receipt_reference, _ledger


def _setup_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    live_workers: set[str] | None = None,
    live_providers: set[str] | None = None,
) -> tuple[Path, Path, Path, Path, datetime, datetime]:
    tasks = tmp_path / "batch_state" / "tasks"
    archive = tasks / "archive"
    logs = tasks / "logs"
    archive.mkdir(parents=True)
    logs.mkdir()
    monkeypatch.delenv("LU_HOST_CONTEXT", raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    # CLI reads in these fixtures belong to the isolated store, even on a placed worker.
    monkeypatch.setattr(peer_relay, "placed_review", lambda: False)
    monkeypatch.setattr(delegate_router.config, "BATCH_STATE_DIR", tasks.parent)
    hold_list = tmp_path / "holds.json"
    hold_list.write_text('{"schema":"batch-state-retention.v1","holds":[]}', encoding="utf-8")
    monkeypatch.setattr(task_log_retention, "RETENTION_LIST", hold_list)
    _fake_keep_sources(monkeypatch)
    live_worker_ids = live_workers or set()
    live_provider_ids = live_providers or set()
    monkeypatch.setattr(
        task_log_retention,
        "worker_liveness",
        lambda record: record["task_id"] in live_worker_ids,
    )
    provider_alive = task_log_retention.worker._provider_alive
    monkeypatch.setattr(
        task_log_retention.worker,
        "_provider_alive",
        lambda record: (
            record["task_id"] in live_provider_ids
            if record.get("launch_mode") == "scope"
            else provider_alive(record)
        ),
    )
    now = datetime.now(UTC)
    old = now - timedelta(days=8)
    return tasks, archive, logs, hold_list, now, old


def _write_record(
    where: Path,
    task_id: str,
    *,
    old: datetime,
    name: str | None = None,
    **changes: object,
) -> None:
    record: dict[str, object] = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": "a" * 32,
        "status": "done",
        "finished_at": old.isoformat(),
        "pid": None,
        "provider_pgid": None,
    }
    record.update(changes)
    (where / (name or f"{task_id}.json")).write_text(json.dumps(record), encoding="utf-8")


def _write_log(logs: Path, name: str, size: int, *, mtime: datetime) -> Path:
    path = logs / name
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


def test_dry_run_reports_exact_eligible_bytes_and_leaves_files_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: dry-run missing or miscounting eligible_bytes, or mutating disk state."""
    tasks, archive, logs, _hold_list, _now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "alpha.v2", old=old, pid=101, launch_mode="scope")
    _write_record(archive, "alpha.v2", old=old)
    _write_record(archive, "archived-only", old=old)
    _write_record(tasks, "empty-log", old=old)

    sizes = {
        "alpha.v2.stdout.log": 17,
        "alpha.v2.stderr.log": 31,
        "archived-only.stderr.log": 53,
        "empty-log.stdout.log": 0,
    }
    for name, size in sizes.items():
        _write_log(logs, name, size, mtime=old)

    before = {entry.name: (logs / entry.name).read_bytes() for entry in logs.iterdir()}

    _seed_stats(tasks)
    assert task_log_retention.main(["--summary"]) == 0
    summary = _summary(capsys)
    assert summary["mode"] == "report"
    assert summary["eligible_entries"] == "4"
    assert summary["deleted_entries"] == "0"
    assert "alpha.v2" not in repr(summary)
    receipt = tmp_path / "receipt.json"
    assert task_log_retention.main(["--receipt", str(receipt), "--code-sha", "c" * 40]) == 0
    details = json.loads(receipt.read_text())
    assert details["code_sha"] == "c" * 40
    assert len(details["settings_digest"]) == 64
    assert {Path(row["path"]).name for row in details["eligible_examples"]} == set(sizes)
    assert details["totals"]["eligible"]["allocated_bytes"] == sum(
        (logs / name).stat().st_blocks * 512 for name in sizes
    )
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600

    assert {entry.name: (logs / entry.name).read_bytes() for entry in logs.iterdir()} == before
    assert list(tasks.glob("*.lock")) == []


def test_protected_logs_excluded_from_eligible_bytes_and_apply_reclaims_exact_sum(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: held, live, or non-regular logs counted in eligible_bytes or unlinked."""
    tasks, archive, logs, hold_list, now, old = _setup_store(
        tmp_path,
        monkeypatch,
        live_workers={"still-live"},
        live_providers={"live-provider"},
    )

    # Eligible settled tasks with distinct sizes.
    _write_record(tasks, "ok-one", old=old, pid=101, launch_mode="scope")
    _write_record(archive, "ok-two", old=old)
    _write_log(logs, "ok-one.stdout.log", 19, mtime=old)
    _write_log(logs, "ok-two.stderr.log", 41, mtime=old)
    expected_reclaimed = 19 + 41 + 1061

    # Protected tasks with large payloads so any leakage immediately breaks the byte sum.
    _write_record(tasks, "held-hot", old=old, worktree_retention_hold=True)
    _write_log(logs, "held-hot.stdout.log", 1009, mtime=old)

    _write_record(tasks, "held-arch", old=old)
    _write_record(
        archive,
        "held-arch",
        old=old,
        name="held-arch.20260925T120000Z.7.archived.json",
        worktree_retention_hold=True,
    )
    _write_log(logs, "held-arch.stderr.log", 1013, mtime=old)

    _write_record(tasks, "bad-hold", old=old, worktree_retention_hold="false")
    _write_log(logs, "bad-hold.stdout.log", 1019, mtime=old)

    _write_record(tasks, "unsettled", old=old, status="running")
    _write_log(logs, "unsettled.stdout.log", 1021, mtime=old)

    _write_record(tasks, "still-live", old=old, pid=102, launch_mode="scope")
    _write_log(logs, "still-live.stderr.log", 1031, mtime=old)

    _write_record(tasks, "live-provider", old=old, pid=103, launch_mode="scope")
    _write_log(logs, "live-provider.stdout.log", 1033, mtime=old)

    _write_record(tasks, "admit-hold", old=old, admission_hold={"holder": "worker"})
    _write_log(logs, "admit-hold.stdout.log", 1039, mtime=old)

    _write_record(tasks, "no-scope", old=old, launch_mode="popen-fallback")
    _write_log(logs, "no-scope.stderr.log", 1049, mtime=old)

    _write_record(tasks, "busy", old=old)
    _write_log(logs, "busy.stderr.log", 1051, mtime=old)

    _write_record(tasks, "recent-file", old=old)
    _write_log(logs, "recent-file.stdout.log", 1061, mtime=now)

    # Non-regular entries: symlink to large outside file, directory, and FIFO.
    outside_target = tmp_path / "outside-target.log"
    outside_target.write_bytes(b"z" * 4096)
    os.utime(outside_target, (old.timestamp(), old.timestamp()))
    _write_record(tasks, "sym-task", old=old)
    (logs / "sym-task.stdout.log").symlink_to(outside_target)

    _write_record(tasks, "dir-task", old=old)
    (logs / "dir-task.stderr.log").mkdir()

    _write_record(tasks, "fifo-task", old=old)
    os.mkfifo(logs / "fifo-task.stdout.log")

    def regular_bytes_in_logs() -> int:
        total = 0
        for entry in logs.iterdir():
            info = os.lstat(entry)
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
        return total

    bytes_before = regular_bytes_in_logs()
    names_before = {entry.name for entry in logs.iterdir()}

    _seed_stats(tasks)
    with task_state_lock(tasks / "busy.json"):
        assert task_log_retention.main([]) == 0
        dry = _summary(capsys)
        assert dry["mode"] == "report"
        assert dry["eligible_entries"] == "3"
        assert _held(dry)["retention_hold"] >= 2
        assert _held(dry)["retention_hold_invalid"] >= 1
        assert _held(dry)["task_liveness_unproven"] >= 4
        assert _held(dry)["task_not_settled"] >= 1
        assert _held(dry)["task_lock_busy"] >= 1
        assert regular_bytes_in_logs() == bytes_before
        assert {entry.name for entry in logs.iterdir()} == names_before

        assert task_log_retention.main(["--apply"]) == 0
        applied = _summary(capsys)
        assert applied["deleted_entries"] == "3"
        assert int(applied["unlinked_logical_bytes"]) == expected_reclaimed
        assert bytes_before - regular_bytes_in_logs() == expected_reclaimed
        assert {entry.name for entry in logs.iterdir()} == names_before - {
            "ok-one.stdout.log", "ok-two.stderr.log", "recent-file.stdout.log",
        }
        assert outside_target.read_bytes() == b"z" * 4096
        assert (logs / "sym-task.stdout.log").is_symlink()
        assert (logs / "dir-task.stderr.log").is_dir()
        assert stat.S_ISFIFO(os.lstat(logs / "fifo-task.stdout.log").st_mode)

        # Global batch_state hold on tasks/ protects otherwise eligible logs and reports 0 bytes.
        _write_record(tasks, "ok-three", old=old)
        _write_log(logs, "ok-three.stdout.log", 73, mtime=old)
        hold_list.write_text(
            json.dumps({
                "schema": "batch-state-retention.v1",
                "holds": [{"path": "batch_state/tasks", "reason": "slice-1 test"}],
            }),
            encoding="utf-8",
        )
        assert task_log_retention.main(["--apply", "--summary"]) == 0
        held_report = _summary(capsys)
        assert held_report["eligible_entries"] == "0"
        assert held_report["eligible_allocated_bytes"] == "0"
        assert _held(held_report)["batch_state_hold"] >= 1
        assert (logs / "ok-three.stdout.log").read_bytes() == b"x" * 73


def test_toctou_changed_and_unlink_failure_excluded_from_eligible_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: TOCTOU log swap/rewrite or failed unlink credited to eligible_bytes."""
    tasks, _archive, logs, _hold_list, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "keep-ok", old=old)
    _write_record(tasks, "raced-link", old=old)
    _write_record(tasks, "raced-rewrite", old=old)
    _write_record(tasks, "fail-unlink", old=old)

    _write_log(logs, "keep-ok.stdout.log", 29, mtime=old)
    _write_log(logs, "raced-link.stdout.log", 500, mtime=old)
    _write_log(logs, "raced-rewrite.stdout.log", 600, mtime=old)
    _write_log(logs, "fail-unlink.stdout.log", 700, mtime=old)

    outside = tmp_path / "outside.log"
    outside.write_bytes(b"p" * 500)
    os.utime(outside, (old.timestamp(), old.timestamp()))

    _seed_stats(tasks)

    real_lock_task = task_log_retention._lock_task
    raced = False

    def racing_lock(parent_fd: int, task_id: str, *, apply: bool, stack):
        nonlocal raced
        result = real_lock_task(parent_fd, task_id, apply=apply, stack=stack)
        if not raced:
            raced = True
            link_path = logs / "raced-link.stdout.log"
            link_path.unlink()
            link_path.symlink_to(outside)
            rewrite_path = logs / "raced-rewrite.stdout.log"
            rewrite_path.write_bytes(b"n" * 600)
            os.utime(rewrite_path, (now.timestamp(), now.timestamp()))
        return result

    real_unlink = os.unlink

    def failing_unlink(path, *, dir_fd=None):
        if path == "fail-unlink.stdout.log":
            raise PermissionError("simulated unlink refusal")
        if dir_fd is None:
            return real_unlink(path)
        return real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(task_log_retention, "_lock_task", racing_lock)
    monkeypatch.setattr(os, "unlink", failing_unlink)

    assert task_log_retention.main(["--apply"]) == 1
    report = _summary(capsys)
    assert report["mode"] == "apply"
    assert report["deleted_entries"] == "1"
    assert report["unlinked_logical_bytes"] == "29"
    assert _held(report)["unlink_refused"] == 3
    assert not (logs / "keep-ok.stdout.log").exists()
    assert (logs / "raced-link.stdout.log").is_symlink()
    assert outside.read_bytes() == b"p" * 500
    assert (logs / "raced-rewrite.stdout.log").read_bytes() == b"n" * 600
    assert (logs / "fail-unlink.stdout.log").read_bytes() == b"x" * 700


@pytest.mark.parametrize("bad_cutoff", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_cutoff_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_cutoff: float,
) -> None:
    """Defect class: non-finite cutoff failing open because mtime > NaN is False."""
    tasks, _archive, logs, _hold_list, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "recent-task", old=now)
    _write_log(logs, "recent-task.stdout.log", 123, mtime=now)
    _write_record(tasks, "old-task", old=old)
    _write_log(logs, "old-task.stdout.log", 45, mtime=old)

    with pytest.raises(ValueError, match="finite"):
        task_log_retention.sweep(tasks, cutoff=bad_cutoff, apply=True)

    assert (logs / "recent-task.stdout.log").read_bytes() == b"x" * 123
    assert (logs / "old-task.stdout.log").read_bytes() == b"x" * 45


def test_missing_logs_dir_reports_zero_eligible_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: missing logs directory omitting eligible_bytes."""
    tasks = tmp_path / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    monkeypatch.delenv("LU_HOST_CONTEXT", raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    hold_list = tmp_path / "holds.json"
    hold_list.write_text('{"schema":"batch-state-retention.v1","holds":[]}', encoding="utf-8")
    monkeypatch.setattr(task_log_retention, "RETENTION_LIST", hold_list)

    _fake_keep_sources(monkeypatch)
    assert task_log_retention.main([]) == 0
    report = _summary(capsys)
    assert report["eligible_entries"] == "0"
    assert report["eligible_allocated_bytes"] == "0"


def _fake_keep_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = fleet_repos.FleetRepo("fixture", "org/repo", "fixture", "public-fixture")
    monkeypatch.setattr(task_log_retention, "load_fleet_repos", lambda: {repo.key: repo}, raising=False)
    monkeypatch.setattr(task_log_retention, "fetch_open_prs", lambda _slug: [], raising=False)
    monkeypatch.setattr(task_log_retention, "_tracker_refs", lambda: set(), raising=False)
    monkeypatch.setattr(issue_stream_audit, "fetch_open_issues", lambda **_kwargs: [])
    monkeypatch.delenv("LU_TASK_RETENTION_APPLY", raising=False)
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)


def _seed_stats(tasks: Path) -> None:
    # Each nonce has a real, validated model-stats row, even across redispatch.
    rows = []
    for path in sorted((*tasks.glob("*.json"), *(tasks / "archive").glob("*.json"))):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if row := model_stats_rows.summary_row(path, record, path.stat().st_mtime_ns):
            rows.append(row)
    path = model_stats_rows.rows_path(tasks.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def _summary(capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    line, *more = capsys.readouterr().out.splitlines()
    assert not more
    prefix, *fields = line.split()
    assert prefix == "task-retention"
    return dict(field.split("=", 1) for field in fields)


def _held(summary: dict[str, str]) -> dict[str, int]:
    return {reason: int(n) for item in summary["held_by_reason"].split(",") if item != "none"
            for reason, n in [item.split(":")]}


def _family(tasks: Path, task_id: str, finished: datetime, **record: object) -> tuple[Path, ...]:
    reply = tasks / f"{task_id}.result"
    reply.write_text("sealed reply\n")
    prompt = tasks / f"{task_id}.prompt"
    prompt.write_text("prompt")
    artifact = tasks / f"{task_id}.artifacts"
    artifact.mkdir()
    (artifact / "data.bin").write_bytes(b"fixture")
    _write_record(tasks, task_id, old=finished, result_file=str(reply), result_sha256=hashlib.sha256(reply.read_bytes()).hexdigest(),
                  repository="org/repo", repository_id="org/repo", **record)
    return tasks / f"{task_id}.json", reply, prompt, artifact


@pytest.mark.parametrize("reference", ["none", "driver_state", "open_pr"])
def test_settled_inputs_expire_without_expiring_evidence(
    reference: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: the payload floor or an indirect reference pins disposable inputs."""
    tasks, _, logs, _, now, _ = _setup_store(tmp_path, monkeypatch)
    finished = now - timedelta(days=2 if reference == "none" else 40)
    retained = _family(tasks, "staged", finished, pr=42)
    retained += (_write_log(logs, "staged.stdout.log", 11, mtime=finished),)
    inputs = tasks / "staged.inputs"
    inputs.mkdir()
    (inputs / "snapshot.bin").write_bytes(b"staged")
    if reference == "driver_state":
        monkeypatch.setattr(task_log_retention, "_tracker_refs", lambda: {"staged"})
    elif reference == "open_pr":
        monkeypatch.setattr(task_log_retention, "fetch_open_prs",
                            lambda _slug: [{"number": 42, "headRefName": "branch"}])
    _seed_stats(tasks)

    receipt = tmp_path / "receipt.json"
    assert task_log_retention.main(["--receipt", str(receipt), "--code-sha", "c" * 40]) == 0
    details = json.loads(receipt.read_text())
    assert details["settings"]["inputs_days"] == 1
    assert [row["path"] for row in details["eligible_examples"]] == ["staged.inputs"]
    assert inputs.is_dir()
    capsys.readouterr()
    assert task_log_retention.main(["--apply"]) == 0
    assert _summary(capsys)["deleted_entries"] == "1"
    assert not inputs.exists()
    assert all(path.exists() for path in retained)


@pytest.mark.parametrize(("history", "hold"), [
    ({"status": "running"}, "task_not_settled"),
    ({"finished_at": None}, "task_finish_unknown"),
    ({"launch_mode": "popen-fallback"}, "task_liveness_unproven"),
    ({"worktree_retention_hold": True}, "retention_hold"),
    ({}, "batch_state_hold"),
])
def test_inputs_keep_all_family_holds(
    history: dict, hold: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: short input floor ignores an archived retry or a family-wide explicit hold."""
    tasks, archive, _, hold_list, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=40)
    _write_record(tasks, "staged", old=old)
    _write_record(archive, "staged", old=old, name="staged.20261010T093000Z.archived.json", **history)
    inputs = tasks / "staged.inputs"
    inputs.mkdir()
    _write_record(tasks, "unrelated", old=now - timedelta(days=2))
    unrelated = tasks / "unrelated.inputs"
    unrelated.mkdir()
    if hold == "batch_state_hold":
        hold_list.write_text(json.dumps({"schema": "batch-state-retention.v1", "holds": [
            {"path": "batch_state/tasks/staged.artifacts/file", "reason": "citation"},
        ]}))
    _seed_stats(tasks)
    assert task_log_retention.main(["--apply"]) == 0
    assert _held(_summary(capsys))[hold] == 3
    assert inputs.is_dir()
    assert not unrelated.exists()


def test_inputs_age_setting_and_strict_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: configurable input floor accepts sub-day values or expires on the boundary."""
    tasks, _, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    finished = now.replace(microsecond=0) - timedelta(days=40)
    kept = _family(tasks, "staged", finished)
    inputs = tasks / "staged.inputs"
    inputs.mkdir()
    _seed_stats(tasks)

    with pytest.raises(SystemExit) as exc:
        task_log_retention.main(["--inputs-age-days", "0.5"])
    assert exc.value.code == 2
    assert "inputs" in capsys.readouterr().err
    assert task_log_retention.main(["--apply", "--inputs-age-days", "45"]) == 0
    assert all(path.exists() for path in (*kept[:2], inputs))
    result = task_log_retention.sweep(
        tasks, cutoff=(now - timedelta(days=7)).timestamp(), inputs_cutoff=finished.timestamp(), apply=False,
    )
    assert next(entry.reason for entry in result.entries if entry.name == inputs.name) == "task_too_recent"


def test_orphan_expiry_uses_tree_age_and_keeps_stable_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: orphan storage never expires, recent descendants go, or flock anchors are unlinked."""
    tasks, archive, logs, _, now, old = _setup_store(tmp_path, monkeypatch)
    expired = [_write_log(logs, "orphan.stdout.log", 1, mtime=old)]
    for suffix in (".prompt", ".rules-core", ".launch-prompt", ".diag", ".diag.prev", ".log",
                   ".sandbox.json", ".write-boundary.json", ".tool-results.json"):
        path = _write_log(tasks, f"orphan{suffix}", 2, mtime=old)
        if suffix.endswith(".json"):
            path.write_text("{}")
            os.utime(path, (old.timestamp(), old.timestamp()))
        expired.append(path)
    mid = now - timedelta(days=2)
    inputs = tasks / "orphan.inputs"
    inputs.mkdir()
    _write_log(inputs, "data", 4, mtime=mid)
    os.utime(inputs, (mid.timestamp(), mid.timestamp()))
    expired.append(inputs)
    artifacts = tasks / "orphan.artifacts"
    artifacts.mkdir()
    os.utime(artifacts, (mid.timestamp(), mid.timestamp()))
    old_artifacts = archive / "orphan.artifacts"
    old_artifacts.mkdir()
    os.utime(old_artifacts, (old.timestamp(), old.timestamp()))
    recent_inputs = tasks / "recent.inputs"
    recent_inputs.mkdir()
    nested = recent_inputs / "nested"
    nested.mkdir()
    _write_log(nested, "written-today", 3, mtime=now)
    for path in (nested, recent_inputs):
        os.utime(path, (old.timestamp(), old.timestamp()))
    lock = _write_log(tasks, "orphan.json.lock", 5, mtime=old)
    lock_before = lock.stat()
    result = _write_log(tasks, "orphan.result", 6, mtime=old)
    recent_log = _write_log(logs, "orphan.stderr.log", 7, mtime=mid)

    assert task_log_retention.main([]) == 0
    preview = _summary(capsys)
    assert int(preview["eligible_entries"]) == len(expired)
    assert all(path.exists() for path in expired)
    assert task_log_retention.main(["--apply"]) == 0
    applied = _summary(capsys)
    assert applied["deleted_entries"] == preview["eligible_entries"]
    assert _held(applied)["stable_lock"] == 1
    assert _held(applied)["task_deliverable"] == 1
    assert not any(path.exists() for path in expired)
    assert all(path.exists() for path in (artifacts, old_artifacts, recent_inputs, result, recent_log))
    assert lock.stat() == lock_before


def test_orphans_with_references_or_unsafe_paths_are_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: orphan expiry overrides references, follows symlinks, or crosses mounts."""
    tasks, _, _, hold_list, _, old = _setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(task_log_retention, "_tracker_refs", lambda: {"tracked"})
    monkeypatch.setattr(task_log_retention, "_ledger_refs", lambda *_args: {"lifecycle"})
    monkeypatch.setattr(release_pause, "inspect_active_pauses", lambda _root: [{"targets": {"paused": {}}}])
    monkeypatch.setattr(task_log_retention, "fetch_open_prs",
                        lambda _slug: [{"number": 42, "headRefName": "codex/pr-task"}])
    hold_list.write_text(json.dumps({"schema": "batch-state-retention.v1", "holds": [
        {"path": "batch_state/tasks/explicit.artifacts/data", "reason": "citation"},
    ]}))
    held = [_write_log(tasks, f"{task_id}.prompt", 8, mtime=old)
            for task_id in ("tracked", "lifecycle", "paused", "pr-task", "explicit", "busy")]
    outside = _write_log(tmp_path, "outside", 9, mtime=old)
    top_link = tasks / "top.inputs"
    top_link.symlink_to(tmp_path, target_is_directory=True)
    linked_tree = tasks / "linked.inputs"
    linked_tree.mkdir()
    child_link = linked_tree / "link"
    child_link.symlink_to(outside)
    os.utime(child_link, (old.timestamp(), old.timestamp()), follow_symlinks=False)
    mounted_tree = tasks / "mounted.inputs"
    nested_mount = mounted_tree / "nested"
    nested_mount.mkdir(parents=True)
    for path in (linked_tree, mounted_tree, nested_mount):
        os.utime(path, (old.timestamp(), old.timestamp()))
    monkeypatch.setattr(task_log_retention, "mount_points", lambda: frozenset({str(nested_mount)}))

    with task_state_lock(tasks / "busy.json"):
        assert task_log_retention.main(["--apply"]) == 0
    summary = _summary(capsys)
    assert summary["deleted_entries"] == "0"
    assert {"driver_state", "open_issue_lifecycle", "release_pause", "open_pr",
            "batch_state_hold", "task_lock_busy", "orphan_entry_unsafe"} <= _held(summary).keys()
    assert all(path.exists() for path in (*held, top_link, child_link, nested_mount))
    assert outside.read_bytes() == b"x" * 9


@pytest.mark.parametrize(("record_name", "damaged"), [
    ("staged.json", False),
    ("staged.20261010T093000Z.archived.json", False),
    ("staged.json", True),
])
def test_orphan_candidate_rechecks_history_after_census(
    record_name: str, damaged: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: a record published after the census is ignored during orphan deletion."""
    tasks, archive, _, _, _, old = _setup_store(tmp_path, monkeypatch)
    sidecar = _write_log(tasks, "staged.prompt", 10, mtime=old)
    lock_task = task_log_retention._lock_task

    def publish_before_lock(parent_fd, task_id, *, apply, stack):
        if damaged:
            (archive / record_name).write_text("{")
        else:
            _write_record(archive, task_id, old=old, name=record_name, status="running")
        return lock_task(parent_fd, task_id, apply=apply, stack=stack)

    monkeypatch.setattr(task_log_retention, "_lock_task", publish_before_lock)
    assert task_log_retention.main(["--apply"]) == 0
    expected = "task_record_unknown" if damaged else "task_record_changed"
    assert _held(_summary(capsys))[expected] == 1
    assert sidecar.read_bytes() == b"x" * 10


@pytest.mark.parametrize("change", ["record_created", "entry_replaced", "descendant_written"])
def test_orphan_apply_refuses_changes_after_planning(
    change: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: orphan apply trusts an old plan after new staging or identity changes."""
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    inputs = tasks / "staged.inputs"
    inputs.mkdir()
    data = _write_log(inputs, "data", 10, mtime=old)
    os.utime(inputs, (old.timestamp(), old.timestamp()))
    apply_family = task_log_retention._apply_family

    def stage_after_plan(entries, records, fds, **kwargs):
        if change == "record_created":
            _write_record(tasks, "staged", old=now, status="running")
        elif change == "entry_replaced":
            inputs.rename(tasks / "saved")
            inputs.mkdir()
            os.utime(inputs, (old.timestamp(), old.timestamp()))
        else:
            data.write_bytes(b"fresh inputs")
        return apply_family(entries, records, fds, **kwargs)

    monkeypatch.setattr(task_log_retention, "_apply_family", stage_after_plan)
    assert task_log_retention.main(["--apply"]) == 1
    assert _held(_summary(capsys))["unlink_refused"] == 1
    assert inputs.is_dir()


class _TrackerConnection:
    """Respond to SQL reads from the tracker snapshot and capture settle_inflight writes."""

    def __init__(self) -> None:
        self.writes: list[tuple] = []
        self.rows: list[dict] = []

    def __enter__(self) -> _TrackerConnection:
        return self

    def __exit__(self, *_args: object) -> None:
        pass

    def execute(self, query: str, params: tuple = ()) -> _TrackerConnection:
        self.rows = []
        if "SELECT DISTINCT ON (lane)" in query:
            self.rows = [{"statement": "Resume cited-in-handoff.", "source_ref": None, "done_when": None}]
        elif "SELECT l.ref" in query or "SELECT ref FROM driver_state.link" in query:
            self.rows = [{"ref": "inflight-item"}]
        elif "SELECT id FROM driver_state.item WHERE kind='inflight'" in query:
            self.rows = [{"id": "C-1"}]
        elif query.startswith(("UPDATE ", "INSERT ")):
            self.writes.append(params)
        return self

    def fetchall(self) -> list[dict]:
        return self.rows


@pytest.mark.parametrize("case", ["i", "ii", "iii", "iv", "v", "vi", "vii", "viii"])
def test_family_pass_keeps_held_out_cases(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: deletion of live, cited, open-PR or review-pending task state."""
    tasks, archive, logs, hold_list, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=40)
    expected: set[str]
    match case:
        case "i":
            task_ids = ["old-running"]
            paths = _family(tasks, task_ids[0], old, status="running", created_at=old.isoformat())
            expected = {"task_not_settled"}
        case "ii":
            task_ids = ["open-draft", "previous-head"]
            paths = (*_family(tasks, task_ids[0], old, publish_branch="reviewed"),
                     *_family(tasks, task_ids[1], old, pr=42, review_branch="reviewed", pinned_head="d" * 40,
                              mode="read-only", parent_task_id="active-reader"))
            _write_record(tasks, "active-reader", old=old, status="running", publish_branch="reviewed",
                          repository="org/repo", repository_id="org/repo")
            monkeypatch.setattr(task_log_retention, "fetch_open_prs", lambda _slug: [
                {"number": 42, "headRefName": "reviewed", "isDraft": True},
            ], raising=False)
            monkeypatch.setattr(worker, "_worktree_head", lambda _path: "d" * 40)
            monkeypatch.setenv(worker.ownership.TASK_ID_ENV, "active-reader")
            # Exercise archived detail, reply lookup, and earlier-head lineage.
            for path in paths[4:6]:
                path.rename(archive / path.name)
            paths = (*paths[:4], *(archive / path.name for path in paths[4:6]), *paths[6:])
            expected = {"open_pr"}
        case "iii":
            task_ids = ["inflight-item", "cited-in-handoff", "cited-only-by-evidence"]
            paths = tuple(path for task_id in task_ids for path in _family(tasks, task_id, old))
            conn = _TrackerConnection()
            original = conn.execute

            def execute(query: str, params: tuple = ()) -> _TrackerConnection:
                result = original(query, params)
                if "SELECT e.claim" in query:
                    conn.rows = [{"claim": None, "command": None, "excerpt": "See cited-only-by-evidence."}]
                return result

            monkeypatch.setattr(conn, "execute", execute)
            monkeypatch.setattr(driver_tracker, "connect", lambda: conn)
            if hasattr(task_log_retention, "_tracker_snapshot"):
                monkeypatch.setattr(task_log_retention, "_tracker_refs", task_log_retention._tracker_snapshot)
            expected = {"driver_state"}
        case "iv":
            task_ids = ["ledger-only"]
            paths = _family(tasks, task_ids[0], old)
            reference = _behavior_receipt_reference(paths[-1])
            ledger = _add(_ledger(behavior_proof=True), "AC-IMPL", "behavior_proof", details=reference)
            ledger_path = task_lifecycle.issue_lifecycle_path(tmp_path, "org/repo", 42)
            ledger_path.parent.mkdir(parents=True)
            task_lifecycle.write_lifecycle(ledger_path, ledger)
            monkeypatch.setattr(issue_stream_audit, "fetch_open_issues", lambda **_kwargs: [{"number": 42}])
            expected = {"open_issue_lifecycle"}
        case "v":
            task_ids = ["pending-review", "paused"]
            paths = (*_family(tasks, task_ids[0], old, review_attempt={"review_id": "review", "attempt_id": "attempt"}),
                     *_family(tasks, task_ids[1], old))
            monkeypatch.setattr(release_pause, "inspect_active_pauses", lambda _root: [{"targets": {"paused": {}}}])
            expected = {"review_receipt_missing", "release_pause"}
        case "vi":
            task_ids = ["worktree-held", "path-held"]
            paths = (*_family(tasks, task_ids[0], old, worktree_retention_hold=True),
                     *_family(tasks, task_ids[1], old))
            hold_list.write_text(json.dumps({"schema": "batch-state-retention.v1", "holds": [
                {"path": "batch_state/tasks/path-held.artifacts/data.bin", "reason": "citation"},
            ]}))
            monkeypatch.setattr(store, "INLINE_FILE_ROWS_BYTES", 0)
            rows = [{"path": "owned-file.txt"}]
            ref = store.compact_file_rows(paths[4], "changed_paths", rows)
            expected = {"retention_hold", "batch_state_hold"}
        case "vii":
            task_ids = ["retried"]
            paths = _family(tasks, task_ids[0], now - timedelta(days=1), run_nonce="b" * 32)
            name = "retried.20261010T093000Z.7.archived.json"
            _write_record(archive, task_ids[0], old=old, name=name)
            archived_reply = (archive / name).with_suffix(".result")
            archived_reply.write_text("previous reply")
            paths = (*paths, archive / name, archived_reply)
            expected = {"task_too_recent"}
        case "viii":
            task_ids = ["interrupted"]
            paths = _family(tasks, task_ids[0], old)
            _seed_stats(tasks)
            unlink = os.unlink

            def interrupt_at_record(name, *, dir_fd=None):
                if name == paths[0].name:
                    raise PermissionError("interruption before deleting the anchor")
                return unlink(name, dir_fd=dir_fd)

            with monkeypatch.context() as interrupted:
                interrupted.setattr(os, "unlink", interrupt_at_record)
                first = task_log_retention.main(["--apply"])
            assert paths[0].exists() and paths[-1].exists()
            assert all(not path.exists() for path in paths[1:-1])
            assert first == 1
            assert _held(_summary(capsys))["unlink_refused"] == 1
            assert task_log_retention.main(["--apply"]) == 0
            assert not paths[0].exists()
            assert _summary(capsys)["deleted_entries"] == "1"
            return
        case _:
            raise AssertionError(case)

    for task_id in task_ids:
        paths = (*paths, _write_log(logs, f"{task_id}.stdout.log", 11, mtime=old))
    _family(tasks, "unrelated", old)
    _seed_stats(tasks)
    before = {path: path.read_bytes() for path in paths if path.is_file()}
    assert task_log_retention.main(["--apply"]) == 0
    assert {path: path.read_bytes() for path in before} == before
    assert all(path.exists() for path in paths)
    assert not (tasks / "unrelated.prompt").exists()
    assert expected <= _held(_summary(capsys)).keys()

    if case == "ii":
        assert cli.main(["status", "open-draft"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "done"
        assert cli.main(["wait", "previous-head", "--run-nonce", "a" * 32, "--reply"]) == 0
        reply = json.loads(capsys.readouterr().out)
        assert reply.get("result") == "sealed reply\n", reply.get("result_unavailable")
        for task_id in task_ids:
            _, detail, stale = delegate_router.get_delegate_task_detail(task_id)
            assert not stale
            assert detail and detail["result"] == "sealed reply\n"
        assert record_cf_verdict._task("previous-head", tasks)[1] == "sealed reply\n"
        lineage = review_lineage.lineage_runs(tasks, repository="org/repo", number=42, branch="reviewed")
        assert [(run.task_id, run.reply) for run in lineage] == [("previous-head", "sealed reply\n")]
    if case == "iii":
        driver_tracker.settle_inflight(conn, None, tasks)
        assert ("done", "C-1") in conn.writes
    if case == "v":
        handoff = tasks / "paused.artifacts" / "data.bin"
        digest, _ = release_pause._read_handoff_sha256_anchored(tasks, "paused", handoff)
        assert digest == hashlib.sha256(b"fixture").hexdigest()
    if case == "vi":
        assert store.read_file_rows(paths[4], "changed_paths", ref) == rows


def test_family_pass_deletes_eligible_bulk_after_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: unbounded task-store growth across payload, directory and record kinds."""
    tasks, archive, logs, _, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=40)
    kept_record, kept_result, mid_prompt, mid_artifact = _family(tasks, "midway", now - timedelta(days=12))
    *expired, expired_artifact = _family(tasks, "expired", old)
    for suffix in (".launch-prompt", ".rules-core", ".log", ".diag", ".diag.prev",
                   ".sandbox.json", ".write-boundary.json", ".tool-results.json"):
        sidecar = tasks / f"expired{suffix}"
        sidecar.write_text("{}")
        expired.append(sidecar)
    for suffix in (".inputs", ".evidence", ".snapshots"):
        sidecar = tasks / f"expired{suffix}"
        sidecar.mkdir()
        (sidecar / "payload.bin").write_bytes(b"fixture")
        expired.append(sidecar)
    _write_record(archive, "expired", old=old, name="expired.20261010T093000Z.archived.json", run_nonce="b" * 32)
    archived_reply = archive / "expired.20261010T093000Z.archived.result"
    archived_reply.write_text("earlier reply")
    archived_snapshots = archive / "expired.snapshots.20261010T093000Z.archived"
    archived_snapshots.mkdir()
    expired += [archive / "expired.20261010T093000Z.archived.json", archived_reply, archived_snapshots]
    expired.append(_write_log(logs, "expired.stdout.log", 11, mtime=now))
    expired.append(_write_log(logs, f"expired.{'b' * 32}.sources.jsonl", 11, mtime=now))
    lock = tasks / "expired.json.lock"
    lock.touch()
    foreign = tasks / "expired.some-new-format"
    foreign.touch()
    # A JSON receipt suffix can also be the suffix of another legal task ID.
    damaged_record = tasks / "midway.tool-results.json"
    damaged_record.write_text("{")
    (tasks / "midway.tool-results.json.lock").touch()
    # A legacy stamped snapshot needs the matching archived record. An
    # ordinary task ID may coincide with the stamped name.
    stamp = "20261010T093001Z"
    _write_record(archive, f"another.{stamp}.archived", old=old)
    unmatched_snapshot = archive / f"another.snapshots.{stamp}.archived"
    unmatched_snapshot.mkdir()
    _seed_stats(tasks)
    *missing_stats, missing_stats_artifact = _family(tasks, "missing-stats", old)
    assert task_log_retention.main([]) == 0
    preview = _summary(capsys)
    assert _held(preview)["model_stats_missing"] == len(missing_stats) + 1
    assert task_log_retention.main(["--apply"]) == 0
    assert all(not path.exists() for path in (*expired, mid_prompt))
    assert all(path.exists() for path in (
        kept_record, kept_result, lock, foreign, damaged_record, unmatched_snapshot, *missing_stats,
        expired_artifact, mid_artifact, missing_stats_artifact,
    ))
    summary = _summary(capsys)
    assert int(summary["deleted_entries"]) == len(expired) + 2
    assert summary["deleted_entries"] == preview["eligible_entries"]
    assert _held(summary)["model_stats_missing"] == len(missing_stats) + 1
    assert _held(summary)["task_deliverable"] == 2
    assert task_log_retention.main([]) == 0
    assert int(_summary(capsys)["eligible_entries"]) == len(missing_stats)
    assert task_log_retention.main(["--apply"]) == 0
    assert int(_summary(capsys)["deleted_entries"]) == len(missing_stats)
    assert all(not path.exists() for path in missing_stats)
    assert all(path.exists() for path in (expired_artifact, mid_artifact, missing_stats_artifact))
    assert store.read("expired", missing_ok=True) is None
    assert cli.main(["status", "expired"]) != 0
    capsys.readouterr()
    assert cli.main(["wait", "expired", "--reply"]) != 0
    capsys.readouterr()
    assert delegate_router.get_delegate_task_detail("expired") == (None, None, False)
    _, remaining, _ = delegate_router.get_delegate_task_detail("midway")
    assert remaining and remaining["result"] == "sealed reply\n"
    with pytest.raises(record_cf_verdict.RecordError, match="unavailable"):
        record_cf_verdict._task("expired", tasks)
    assert {row["task_id"] for row in process_report.read_model_stats(tasks.parent).rows[0]} == {
        "expired", "midway", f"another.{stamp}.archived", "missing-stats",
    }


def test_a_tasks_artifacts_folder_is_never_removed_with_or_without_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: retention deletes a task's deliverables because the task settled long enough ago.

    A read-only task can write only into its ``.artifacts`` folder, so its design, issue list or
    report exists nowhere else unless someone published it. The job removed the whole folder at
    the payload floor (#3080). It must keep it at every age: beside a live record, after the
    record itself expired, and in the archive.
    """
    tasks, archive, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=40)
    record, reply, prompt, artifacts = _family(tasks, "designer", old)
    (artifacts / "design.md").write_text("# Design\n")
    mockups = artifacts / "mockups"
    mockups.mkdir()
    (mockups / "issues.md").write_text("- first\n")
    archived = archive / "earlier.artifacts"
    archived.mkdir()
    (archived / "report.md").write_text("report\n")
    for path in (mockups / "issues.md", mockups, artifacts / "design.md", artifacts / "data.bin", artifacts,
                 archived / "report.md", archived):
        os.utime(path, (old.timestamp(), old.timestamp()))
    _seed_stats(tasks)

    assert task_log_retention.main([]) == 0
    preview = _summary(capsys)
    assert _held(preview)["task_deliverable"] == 2
    assert task_log_retention.main(["--apply"]) == 0
    applied = _summary(capsys)

    # The record, result and prompt are past their floors and go; the folders stay, now without a record.
    assert applied["deleted_entries"] == preview["eligible_entries"] == "3"
    assert not any(path.exists() for path in (record, reply, prompt))
    assert _held(applied)["task_deliverable"] == 2

    assert task_log_retention.main(["--apply"]) == 0
    again = _summary(capsys)
    assert again["deleted_entries"] == "0" and _held(again)["task_deliverable"] == 2
    assert (artifacts / "design.md").read_text() == "# Design\n"
    assert (mockups / "issues.md").read_text() == "- first\n"
    assert (artifacts / "data.bin").read_bytes() == b"fixture"
    assert (archived / "report.md").read_text() == "report\n"


def test_report_only_mode_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Control: apply-off cannot unlink eligible records or payloads."""
    tasks, _, logs, _, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=40)
    paths = (*_family(tasks, "preview", old), _write_log(logs, "preview.stdout.log", 9, mtime=old))
    _seed_stats(tasks)
    assert task_log_retention.main([]) == 0
    assert all(path.exists() for path in paths)
    assert list(tasks.glob("*.lock")) == []
    out = capsys.readouterr().out
    # The base also leaves the store intact. The new receipt identifies all
    # eligible entries and reports that it deleted none.
    assert "preview" not in out or out.startswith("{")
    if out.startswith("task-retention "):
        assert "eligible_entries=4 " in out
        assert "deleted_entries=0 " in out


@pytest.mark.parametrize("source", ["open_prs", "driver_state", "issue_lifecycle"])
def test_keep_source_failure_deletes_nothing(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Control: a failed open-PR listing or tracker read withholds the whole pass.

    Defect class (issue_lifecycle): the skip for a stray file widened to a link, which could hide
    open-issue ledgers and let their tasks go.
    """
    tasks, _, logs, _, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=40)
    paths = (*_family(tasks, "eligible", old), _write_log(logs, "eligible.stdout.log", 9, mtime=old),
             _write_log(tasks, "orphan.prompt", 9, mtime=old))
    _seed_stats(tasks)

    def unavailable(*_args: object) -> None:
        raise RuntimeError("private source detail")

    if source == "issue_lifecycle":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        lifecycle_root = tmp_path / ".agent" / "task-lifecycle"
        lifecycle_root.mkdir(parents=True)
        (lifecycle_root / "linked").symlink_to(elsewhere, target_is_directory=True)
    else:
        monkeypatch.setattr(task_log_retention, "fetch_open_prs" if source == "open_prs" else "_tracker_refs",
                            unavailable, raising=False)
    rc = task_log_retention.main(["--apply"])
    assert all(path.exists() for path in paths)
    assert rc == 1
    summary = _summary(capsys)
    assert summary["status"] == "withheld"
    assert summary["withheld_source"] == source
    # The journal names why with a fixed code, never the source's own message.
    assert summary["withheld_error"] == ("ValueError" if source == "issue_lifecycle" else "RuntimeError")
    assert summary["eligible_entries"] == "unknown"
    assert summary["deleted_entries"] == "0"


@pytest.mark.parametrize("case", ["receipts_root_file", "lifecycle_root_file", "malformed_stats_row"])
def test_keep_source_foreign_entry_skipped(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: one entry outside a keep source's contract withholds the whole sweep.

    The entry is skipped, the unrelated family goes, and the family the entry concerns stays held.
    """
    tasks, _, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=40)
    unrelated = _family(tasks, "unrelated", old)
    match case:
        case "receipts_root_file":
            # The review server writes this diagnostics file beside the per-review directories.
            receipts = task_log_retention.state_paths.review_receipts_dir(tmp_path)
            (receipts / "review").mkdir(parents=True)
            (receipts / "review" / "attempt.jsonl").write_text("{}\n")
            (receipts / "receipts-root-permissions.diagnostics.txt").write_text("tightened receipts root\n")
            kept = _family(tasks, "pending-review", old, review_attempt={"review_id": "other", "attempt_id": "a"})
            reviewed = _family(tasks, "reviewed", old, review_attempt={"review_id": "review", "attempt_id": "attempt"})
            expected = "review_receipt_missing"
        case "lifecycle_root_file":
            kept = _family(tasks, "ledger-only", old)
            reference = _behavior_receipt_reference(kept[-1])
            ledger = _add(_ledger(behavior_proof=True), "AC-IMPL", "behavior_proof", details=reference)
            ledger_path = task_lifecycle.issue_lifecycle_path(tmp_path, "org/repo", 42)
            ledger_path.parent.mkdir(parents=True)
            task_lifecycle.write_lifecycle(ledger_path, ledger)
            (tmp_path / ".agent" / "task-lifecycle" / "stray-hydration.json").write_text("{}")
            monkeypatch.setattr(issue_stream_audit, "fetch_open_issues", lambda **_kwargs: [{"number": 42}])
            reviewed = ()
            expected = "open_issue_lifecycle"
        case "malformed_stats_row":
            kept = _family(tasks, "damaged", old)
            reviewed = ()
            expected = "model_stats_missing"
        case _:
            raise AssertionError(case)
    _seed_stats(tasks)
    if case == "malformed_stats_row":
        rows_path = model_stats_rows.rows_path(tasks.parent)
        lines = []
        for line in rows_path.read_text().splitlines():
            row = json.loads(line)
            if row["task_id"] == "damaged":
                row["tokens"] = None  # The shape a reader refuses.
            lines.append(json.dumps(row) + "\n")
        # An interrupted append leaves a torn line, closed by the next writer's newline.
        lines.append('{"schema": "model-stats-row.v1", "task_id": "dam\n')
        rows_path.write_text("".join(lines))
    assert task_log_retention.main(["--apply"]) == 0
    summary = _summary(capsys)
    assert (summary["status"], summary["withheld_source"], summary["withheld_error"]) == ("complete", "none", "none")
    assert all(path.exists() for path in kept)
    # The last path of a family is its artifacts folder, which this job never removes.
    assert not any(path.exists() for path in (*unrelated[:-1], *reviewed[:-1]))
    assert all(family[-1].exists() for family in (unrelated, reviewed) if family)
    assert _held(summary)[expected] == len(kept)

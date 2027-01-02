"""Defect-class tests for task-log retention byte preview and protection invariants."""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.api import delegate_router, model_stats_rows
from lu_machinery.common import task_log_io
from lu_machinery.config_layer import CONFIG_DIR_ENV
from lu_machinery.control_plane import driver_tracker
from lu_machinery.dispatcher import cli, scratch, store, worker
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
    empty_config = tmp_path / "empty-config"
    empty_config.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(empty_config))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    # CLI reads in these fixtures belong to the isolated store, even on a placed worker.
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)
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
    monkeypatch.delenv("LU_TASK_LOG_COMPRESS", raising=False)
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
    lines = [row for row in capsys.readouterr().out.splitlines() if not row.startswith("task-folder-pack ")]
    line, tracker = lines
    prefix, *fields = line.split()
    assert prefix == "task-retention"
    prefix, *tracked = tracker.split()
    assert prefix == "task-retention-tracker"
    return dict(field.split("=", 1) for field in fields + tracked)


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


def test_random_id_refusals_expire_but_own_id_and_started_runs_keep_normal_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: defaults leave eligible refusals, delete held refusals, or expire real tasks early."""
    from lu_machinery.dispatcher import queue
    from lu_machinery.dispatcher.types import StartRefusal

    tasks, _, logs, hold_list, now, _ = _setup_store(tmp_path, monkeypatch)
    paths = {}
    for label in ("expired", "named", "fresh", "held", "referenced", "result", "log", "artifacts", "launched", "started",
                  "legacy", "fresh_lock"):
        when = now - timedelta(hours=12 if label == "fresh" else 25)
        monkeypatch.setattr(store, "now", when.isoformat)
        before = set(tasks.glob("*.json"))
        requested = None if label in {"expired", "fresh_lock", "launched"} else "caller"
        store.record_admission_refusal(requested, "agy", {}, StartRefusal.CAPACITY)
        path, = set(tasks.glob("*.json")) - before
        paths[label] = path
        if label != "fresh_lock":
            os.utime(path.with_suffix(".json.lock"), (when.timestamp(),) * 2)
    (logs / f"{paths['log'].stem}.stderr.log").touch()
    paths["result"].with_suffix(".result").touch()
    paths["artifacts"].with_suffix(".artifacts").mkdir()
    launched = paths["launched"]
    launched.write_text(json.dumps(dict(json.loads(launched.read_text()), pid=101)))
    started = paths["started"]
    started.write_text(json.dumps(dict(json.loads(started.read_text()), pid=102, launch_mode="scope", process_start=42)))
    legacy = json.loads(paths["legacy"].read_text())
    del legacy["requested_task_id"]
    paths["legacy"].write_text(json.dumps(legacy))
    own = "b" * 32
    queue._record_unstarted({
        "task_id": own, "run_nonce": "a" * 32, "agent": "agy", "model": None, "mode": "read-only",
        "repo": "fixture", "pr": None, "pinned_head": None, "queued_at": when.isoformat(),
        "never_started_reason": StartRefusal.CAPACITY, "refusal_reason": None,
    }, "failed", "capacity")
    paths["own"] = tasks / f"{own}.json"
    os.utime(paths["own"].with_suffix(".json.lock"), (when.timestamp(),) * 2)
    hold_list.write_text(json.dumps({"schema": "batch-state-retention.v1", "holds": [
        {"path": f"batch_state/tasks/{paths['held'].name}", "reason": "evidence"},
    ]}), encoding="utf-8")
    monkeypatch.setattr(task_log_retention, "_tracker_refs", lambda: {paths["referenced"].stem})
    _seed_stats(tasks)
    assert task_log_retention.main([]) == 0
    assert _summary(capsys)["refused_entries"] == "5"
    assert all(path.exists() for path in paths.values())
    override = Path(os.environ[CONFIG_DIR_ENV]) / "task_log_retention.yaml"
    override.write_text("retire_refusals: false\n", encoding="utf-8")
    assert task_log_retention.main(["--apply"]) == 0
    assert _summary(capsys)["deleted_entries"] == "0"
    override.write_text("refused_age_days: 2\n", encoding="utf-8")
    assert task_log_retention.main(["--apply"]) == 0
    assert _summary(capsys)["deleted_entries"] == "0"
    override.write_text("refused_age_days: 0\n", encoding="utf-8")
    assert task_log_retention.main(["--apply"]) == 1
    assert _summary(capsys)["withheld_source"] == "settings"
    override.unlink()
    assert task_log_retention.main(["--apply"]) == 0
    assert _summary(capsys)["deleted_entries"] == "5"
    for label, path in paths.items():
        assert path.exists() == (label not in {"expired", "named", "fresh_lock"})
        assert path.with_suffix(".json.lock").exists() == (label not in {"expired", "named"})


def test_requested_name_holds_protect_refusal_and_lock_even_past_normal_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: either expiry path drops a refusal whose requested name is still held."""
    from lu_machinery.dispatcher.types import StartRefusal

    tasks, archive, _, hold_list, now, old = _setup_store(tmp_path, monkeypatch)
    for days in (2, 31):
        when = now - timedelta(days=days)
        monkeypatch.setattr(store, "now", when.isoformat)
        for requested in ("on-hold", "handoff", "branch", "retained", "pr-owner"):
            store.record_admission_refusal(requested, "agy", {}, StartRefusal.CAPACITY)
    paths = list(tasks.glob("*.json"))
    assert len(paths) == 10
    for path in paths:
        os.utime(path.with_suffix(".json.lock"), (old.timestamp(),) * 2)
    hold_list.write_text(json.dumps({"schema": "batch-state-retention.v1", "holds": [
        {"path": "batch_state/tasks/on-hold.json", "reason": "evidence"},
    ]}))
    monkeypatch.setattr(task_log_retention, "_tracker_refs", lambda: {"handoff"})
    monkeypatch.setattr(task_log_retention, "fetch_open_prs", lambda _slug: [{"number": 7, "headRefName": "agy/branch"}])
    _write_record(archive, "retained", old=old, worktree_retention_hold=True)
    _write_record(tasks, "pr-owner", old=old, pr=7)
    _seed_stats(tasks)
    assert task_log_retention.main([]) == 0
    assert _summary(capsys)["eligible_entries"] == "0"
    assert task_log_retention.main(["--apply"]) == 0
    for path in paths:
        assert path.exists() and path.with_suffix(".json.lock").exists(), path.stem


def test_orphan_lock_expires_only_after_other_process_releases_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: an idle orphan lock leaks or a fresh or held inode is unlinked."""
    tasks, _, _, hold_list, _, old = _setup_store(tmp_path, monkeypatch)
    idle = _write_log(tasks, "idle.json.lock", 0, mtime=old)
    (tasks / "idle.prompt").touch()
    busy = _write_log(tasks, "busy.json.lock", 0, mtime=old)
    held = _write_log(tasks, "held.json.lock", 0, mtime=old)
    hold_list.write_text(json.dumps({"schema": "batch-state-retention.v1", "holds": [
        {"path": f"batch_state/tasks/{held.name}", "reason": "evidence"},
    ]}), encoding="utf-8")
    fresh = tasks / "fresh.json.lock"
    fresh.touch()
    script = """import fcntl, sys
with open(sys.argv[1], "rb") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print("locked", flush=True)
    sys.stdin.read()
"""
    with subprocess.Popen([sys.executable, "-c", script, str(busy)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as child:
        assert child.stdout is not None and child.stdout.readline() == b"locked\n"
        assert task_log_retention.main([]) == 0
        assert _summary(capsys)["orphan_locks"] == "1"
        assert idle.exists()
        assert task_log_retention.main(["--apply"]) == 0
        assert not idle.exists() and busy.exists() and fresh.exists() and held.exists()
    assert task_log_retention.main(["--apply"]) == 0
    assert not busy.exists() and fresh.exists() and held.exists()


def test_waiting_writer_rechecks_retired_lock_inode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a writer with a pre-opened descriptor enters on a retired inode."""
    import fcntl

    record = tmp_path / "run.json"
    lock = record.with_suffix(".json.lock")
    acquire = fcntl.flock

    def retire_before_acquire(fd: int, operation: int) -> None:
        if operation == fcntl.LOCK_EX and os.path.samestat(os.fstat(fd), lock.stat()):
            monkeypatch.setattr(fcntl, "flock", acquire)
            lock.unlink()
        acquire(fd, operation)

    monkeypatch.setattr(fcntl, "flock", retire_before_acquire)
    with task_state_lock(record), lock.open("rb") as contender, pytest.raises(BlockingIOError):
        acquire(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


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
    expired.append(old_artifacts)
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
    assert not any(path.exists() for path in expired)
    assert all(path.exists() for path in (artifacts, recent_inputs, result, recent_log))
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
            assert paths[0].exists()
            assert all(not path.exists() for path in paths[1:-1]) and paths[-1].is_dir()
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
    *expired, old_artifact = _family(tasks, "expired", old)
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
    missing_stats = _family(tasks, "missing-stats", old)
    assert task_log_retention.main([]) == 0
    preview = _summary(capsys)
    assert _held(preview)["model_stats_missing"] == len(missing_stats)
    assert task_log_retention.main(["--apply"]) == 0
    assert all(not path.exists() for path in (*expired, mid_prompt))
    assert all(path.exists() for path in (
        kept_record, kept_result, lock, foreign, damaged_record, unmatched_snapshot, *missing_stats, mid_artifact, old_artifact,
    ))
    summary = _summary(capsys)
    assert int(summary["deleted_entries"]) == len(expired) + 2
    assert summary["deleted_entries"] == preview["eligible_entries"]
    assert _held(summary)["model_stats_missing"] == len(missing_stats)
    assert task_log_retention.main([]) == 0
    assert int(_summary(capsys)["eligible_entries"]) == len(missing_stats) - 1
    assert task_log_retention.main(["--apply"]) == 0
    assert int(_summary(capsys)["deleted_entries"]) == len(missing_stats) - 1
    assert all(not path.exists() for path in missing_stats[:-1]) and missing_stats[-1].is_dir()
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


def test_task_deliverables_are_kept_and_reported_at_any_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class (#3080): age alone deleted a settled task's design report, published nowhere else."""
    tasks, archive, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=400)
    record, reply, prompt, settled = _family(tasks, "design", old)
    orphan, archived, empty = tasks / "gone.artifacts", archive / "design.artifacts", tasks / "idle.artifacts"
    for folder in (orphan, archived, empty):
        folder.mkdir()
    for folder in (settled, orphan, archived):
        (folder / "design.md").write_text("the only copy\n")
        os.utime(folder / "design.md", (old.timestamp(), old.timestamp()))
    for folder in (settled, orphan, archived, empty):
        os.utime(folder, (old.timestamp(), old.timestamp()))
    _seed_stats(tasks)

    receipt = tmp_path / "receipt.json"
    assert task_log_retention.main(["--receipt", str(receipt), "--code-sha", "c" * 40]) == 0
    assert task_log_retention.main(["--apply"]) == 0
    assert all((folder / "design.md").read_text() == "the only copy\n" for folder in (settled, orphan, archived))
    assert not any(path.exists() for path in (record, reply, prompt, empty))
    reported = {row["path"]: row["allocated_bytes"] for row in json.loads(receipt.read_text())["entries"]
                if row["reason"] == "task_deliverable"}
    assert reported.keys() == {"design.artifacts", "gone.artifacts", "archive/design.artifacts"}
    assert all(reported.values())

    assert task_log_retention.main(["--apply"]) == 0  # still kept once its task record is gone
    assert all((folder / "design.md").is_file() for folder in (settled, orphan, archived))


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
    unrelated = _family(tasks, "unrelated", old)[:-1]
    match case:
        case "receipts_root_file":
            # The review server writes this diagnostics file beside the per-review directories.
            receipts = task_log_retention.state_paths.review_receipts_dir(tmp_path)
            (receipts / "review").mkdir(parents=True)
            (receipts / "review" / "attempt.jsonl").write_text("{}\n")
            (receipts / "receipts-root-permissions.diagnostics.txt").write_text("tightened receipts root\n")
            kept = _family(tasks, "pending-review", old, review_attempt={"review_id": "other", "attempt_id": "a"})
            reviewed = _family(tasks, "reviewed", old, review_attempt={"review_id": "review", "attempt_id": "attempt"})[:-1]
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
    assert not any(path.exists() for path in (*unrelated, *reviewed))
    assert _held(summary)[expected] == len(kept)


def _jsonl_payload(task_id: str, lines: int = 120) -> bytes:
    return "".join(
        json.dumps({"type": "assistant", "task": task_id, "step": i, "tool": "read_file", "output": "ok " * 20}) + "\n"
        for i in range(lines)
    ).encode("utf-8")


def _write_bytes_log(logs: Path, name: str, data: bytes, *, mtime: datetime) -> Path:
    path = logs / name
    path.write_bytes(data)
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


def test_task_log_io_cold_hot_bounded_and_tail_parity(tmp_path: Path) -> None:
    """Defect class: compressed logs lose bytes, break bounded prefix reads, or treat over-limit originals as missing."""
    payload = _jsonl_payload("parity", lines=1600)
    assert len(payload) > 131_072  # spans multiple 64 KiB streaming chunks
    raw = tmp_path / "hot.stdout.log"
    raw.write_bytes(payload)
    cold = tmp_path / "cold.stdout.log"
    cold_gz = tmp_path / "cold.stdout.log.gz"
    cold_gz.write_bytes(gzip.compress(payload, compresslevel=6, mtime=0))

    # Full raw vs cold parity, including streaming line reads and inspect metadata.
    assert task_log_io.read_task_log_bytes(raw) == (payload, False)
    assert task_log_io.read_task_log_bytes(cold) == (payload, False)
    with task_log_io.open_task_log(raw) as r_stream, task_log_io.open_task_log(cold) as c_stream:
        assert r_stream.source == "raw" and c_stream.source == "gzip"
        assert list(r_stream) == list(c_stream)
        assert not r_stream.truncated and not c_stream.truncated

    # Multi-member gzip and valid empty gzip member decode cleanly.
    part_a, part_b = payload[:1000], payload[1000:]
    multi = tmp_path / "multi.stdout.log"
    (tmp_path / "multi.stdout.log.gz").write_bytes(gzip.compress(part_a, mtime=0) + gzip.compress(part_b, mtime=0))
    assert task_log_io.read_task_log_bytes(multi) == (payload, False)
    empty_gz = tmp_path / "empty.stdout.log"
    (tmp_path / "empty.stdout.log.gz").write_bytes(gzip.compress(b"", mtime=0))
    assert task_log_io.read_task_log_bytes(empty_gz) == (b"", False)

    # Exact cap boundary is not truncated; bounded prefix preserves existing oversized-log truncation.
    for target in (raw, cold):
        assert task_log_io.read_task_log_bytes(target, max_bytes=len(payload), allow_truncate=False) == (payload, False)
        assert task_log_io.read_task_log_bytes(target, max_bytes=len(payload), allow_truncate=True) == (payload, False)
        assert task_log_io.read_task_log_bytes(target, max_bytes=1024, allow_truncate=True) == (payload[:1024], True)
        with pytest.raises(task_log_io.TaskLogTooLargeError) as exc_info:
            task_log_io.read_task_log_bytes(target, max_bytes=1024, allow_truncate=False)
        assert not isinstance(exc_info.value, FileNotFoundError)

    # Tail reads match raw seek byte-for-byte on line-aligned, mid-line, and larger-than-file limits.
    last_nl = payload.rfind(b"\n", 0, len(payload) - 1)
    aligned_limit = len(payload) - (last_nl + 1)
    for limit in (0, aligned_limit, aligned_limit + 5, 70_000, len(payload) + 10):
        assert task_log_io.read_task_log_tail(cold, limit=limit) == task_log_io.read_task_log_tail(raw, limit=limit)
    for target in (raw, cold):
        with pytest.raises(task_log_io.TaskLogTooLargeError) as exc_info:
            task_log_io.read_task_log_tail(target, limit=1024, max_decompressed_bytes=4096)
        assert not isinstance(exc_info.value, FileNotFoundError)

    dir_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        raw_info = task_log_io.inspect_task_log_below(dir_fd, "hot.stdout.log")
        cold_info = task_log_io.inspect_task_log_below(dir_fd, "cold.stdout.log")
    finally:
        os.close(dir_fd)
    assert (raw_info.source, raw_info.original_bytes, raw_info.has_raw, raw_info.has_compressed) == (
        "raw", len(payload), True, False,
    )
    assert (cold_info.source, cold_info.stored_bytes, cold_info.original_bytes, cold_info.has_raw, cold_info.has_compressed) == (
        "gzip", cold_gz.stat().st_size, len(payload), False, True,
    )


def test_task_log_io_missing_stale_unsafe_and_corrupt_fail_closed(tmp_path: Path) -> None:
    """Defect class: missing, stale reused, symlink/FIFO, or corrupt/truncated .gz logs read unsafely or silently succeed."""
    payload = _jsonl_payload("safety", lines=80)
    valid_gz = gzip.compress(payload, mtime=0)

    # Truly missing raises FileNotFoundError.
    with pytest.raises(FileNotFoundError):
        task_log_io.read_task_log_bytes(tmp_path / "absent.stdout.log")

    # Symlink or FIFO at raw name fails closed immediately and never falls back to valid .gz.
    outside = tmp_path / "outside.log"
    outside.write_bytes(b"outside")
    sym_raw = tmp_path / "symraw.stdout.log"
    sym_raw.symlink_to(outside)
    (tmp_path / "symraw.stdout.log.gz").write_bytes(valid_gz)
    with pytest.raises(task_log_io.UnsafeEntryError):
        task_log_io.read_task_log_bytes(sym_raw)

    fifo_raw = tmp_path / "fiforaw.stdout.log"
    os.mkfifo(fifo_raw)
    (tmp_path / "fiforaw.stdout.log.gz").write_bytes(valid_gz)
    with pytest.raises(task_log_io.UnsafeEntryError):
        task_log_io.read_task_log_bytes(fifo_raw)

    # Symlink at .gz fallback fails closed.
    outside_gz = tmp_path / "outside.gz"
    outside_gz.write_bytes(valid_gz)
    (tmp_path / "symgz.stdout.log.gz").symlink_to(outside_gz)
    with pytest.raises(task_log_io.UnsafeEntryError):
        task_log_io.read_task_log_bytes(tmp_path / "symgz.stdout.log")

    # Corrupt, empty, truncated, bad-CRC, and trailing-garbage .gz all raise CorruptTaskLogError.
    bad_crc = bytearray(valid_gz)
    bad_crc[-6] ^= 0xFF
    damaged = {
        "zero": b"",
        "garbage": b"not a gzip stream at all\n",
        "truncated": valid_gz[:-6],
        "bad-crc": bytes(bad_crc),
        "trailing": valid_gz + b"trailing-garbage",
    }
    dir_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for label, bad_bytes in damaged.items():
            target = tmp_path / f"{label}.stdout.log"
            (tmp_path / f"{label}.stdout.log.gz").write_bytes(bad_bytes)
            with pytest.raises(task_log_io.CorruptTaskLogError):
                task_log_io.read_task_log_bytes(target)
            with pytest.raises(task_log_io.CorruptTaskLogError):
                task_log_io.read_task_log_tail(target, limit=512)
            with pytest.raises(task_log_io.CorruptTaskLogError):
                task_log_io.inspect_task_log_below(dir_fd, target.name, verify_gzip=True)
            with pytest.raises(task_log_io.CorruptTaskLogError):
                task_log_io.read_task_log_bytes(target, max_bytes=len(payload) + 100, allow_truncate=True)

        # Stale .gz after failed relaunch (raw absent, .gz predates new run) raises StaleTaskLogError.
        now = datetime.now(UTC)
        prior_mtime = now - timedelta(days=2)
        relaunch_start = now - timedelta(minutes=5)
        stale_target = tmp_path / "reused.stdout.log"
        stale_gz = tmp_path / "reused.stdout.log.gz"
        stale_gz.write_bytes(valid_gz)
        os.utime(stale_gz, (prior_mtime.timestamp(), prior_mtime.timestamp()))
        with pytest.raises(task_log_io.StaleTaskLogError):
            task_log_io.read_task_log_bytes(stale_target, not_before=relaunch_start)
        with pytest.raises(task_log_io.StaleTaskLogError):
            task_log_io.read_task_log_tail(stale_target, limit=512, not_before=relaunch_start)
        with pytest.raises(task_log_io.StaleTaskLogError):
            task_log_io.inspect_task_log_below(dir_fd, stale_target.name, not_before=relaunch_start)
        # Reading Run 1 with Run 1's own start boundary still succeeds.
        assert task_log_io.read_task_log_bytes(stale_target, not_before=prior_mtime - timedelta(minutes=1)) == (payload, False)

        # When raw and preexisting .gz coexist (fresh raw stderr beside old compressed stderr), raw wins without double-count.
        fresh_raw = b"run 2 fresh stderr\n"
        stale_target.write_bytes(fresh_raw)
        assert task_log_io.read_task_log_bytes(stale_target, not_before=relaunch_start) == (fresh_raw, False)
        coexist_info = task_log_io.inspect_task_log_below(dir_fd, stale_target.name, not_before=relaunch_start)
        assert (coexist_info.source, coexist_info.stored_bytes, coexist_info.has_raw, coexist_info.has_compressed) == (
            "raw", len(fresh_raw), True, True,
        )
    finally:
        os.close(dir_fd)


@pytest.mark.parametrize("hold", ["lifecycle", "pauses", "review", "stats", "pr", "pr_task_refs"])
def test_tracker_cannot_mask_another_hold(
    hold: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks, archive, logs, _, now, old = _setup_store(tmp_path, monkeypatch)
    keep = task_log_retention.KeepSet(tracker={"tracked"}, stats={("tracked", "a" * 32)})
    _write_record(tasks, "tracked", old=old)
    if hold == "review":
        _write_record(archive, "tracked", old=old, review_attempt={"review_id": "r", "attempt_id": "a"})
    elif hold == "stats":
        _write_record(archive, "tracked", old=old, run_nonce="b" * 32)
    elif hold == "pr":
        keep.prs["fixture"] = {42}
        keep.branches["fixture"] = set()
        _write_record(archive, "tracked", old=old, pr=42)
    else:
        getattr(keep, hold).add("tracked")
    monkeypatch.setattr(task_log_retention, "_keep_set", lambda *_a, **_kw: keep)
    log = _write_log(logs, "tracked.stdout.log", 8192, mtime=old)
    result = task_log_retention.sweep(tasks, cutoff=(now - timedelta(days=7)).timestamp(), apply=True, compress=True)
    assert not result.errors and not result.compressed
    assert log.read_bytes() == b"x" * 8192 and not logs.joinpath(log.name + ".gz").exists()


def test_tracker_compression_cannot_prove_or_delete_held_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks, _, logs, _, now, _ = _setup_store(tmp_path, monkeypatch)
    old = now - timedelta(days=40)
    record, reply, prompt, artifacts = _family(tasks, "tracked", old)
    data = artifacts / "data.bin"
    empty = tasks / "tracked.evidence"
    empty.mkdir()
    log = _write_log(logs, "tracked.stdout.log", 8192, mtime=old)
    _seed_stats(tasks)
    monkeypatch.setattr(task_log_retention, "_tracker_refs", lambda: {"tracked"})

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("A tracked artifact reached publication proof")

    monkeypatch.setattr(task_log_retention.regenerable_output, "prove_reclaimable_artifacts", forbidden)
    result = task_log_retention.sweep(
        tasks, cutoff=(now - timedelta(days=7)).timestamp(), apply=True, compress=True,
    )
    assert not result.errors and not result.deleted
    assert all(path.is_file() for path in (record, reply, prompt, data)) and empty.is_dir()
    assert not list(tasks.glob("tracked.artifacts.*"))
    assert result.compressed == 1 and not log.exists()
    assert task_log_io.read_task_log_bytes(log) == (b"x" * 8192, False)


@pytest.mark.parametrize(("value", "code"), [("false", 0), ('"false"', 1)])
def test_tracker_compression_respects_disabled_setting_and_rejects_non_boolean(
    value: str, code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    tasks, _, logs, _, _, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "tracked", old=old)
    log = _write_log(logs, "tracked.stdout.log", 8192, mtime=old)
    _seed_stats(tasks)
    monkeypatch.setattr(task_log_retention, "_tracker_refs", lambda: {"tracked"})
    override = Path(os.environ[CONFIG_DIR_ENV]) / "task_log_retention.yaml"
    override.write_text(f"compression: {{compress_tracker_logs: {value}}}\n")
    assert task_log_retention.main(["--apply", "--compress-logs"]) == code
    summary = _summary(capsys)
    assert summary["withheld_source"] == ("settings" if code else "none")
    assert summary["tracker_compressible_entries"] == ("unknown" if code else "0")
    assert log.is_file() and not logs.joinpath(log.name + ".gz").exists()


def test_compress_logs_preserves_bytes_holds_gates_and_expiry_floors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: compression mutates held/recent/tiny/non-log files, bypasses scheduled gate, or alters 7d expiry."""
    tasks, archive, logs, hold_list, real_now, _old = _setup_store(tmp_path, monkeypatch)
    # Freeze the module clock at hh:59:59 UTC so --scheduled tests cannot flake across a wall-clock hour turn.
    now = real_now.replace(minute=59, second=59, microsecond=0)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(task_log_retention, "datetime", _FrozenDatetime)
    two_days = now - timedelta(days=2)
    ten_days = now - timedelta(days=10)
    six_hours = now - timedelta(hours=6)

    # Eligible settled unheld 2-day-old stdout/stderr + non-compressible sidecars.
    _write_record(tasks, "settled-ok", old=two_days, pid=101, launch_mode="scope")
    stdout_bytes = _jsonl_payload("settled-ok", lines=200)
    stderr_bytes = (b"warning: retrying tool call\n" * 300)
    raw_out = _write_bytes_log(logs, "settled-ok.stdout.log", stdout_bytes, mtime=two_days)
    raw_err = _write_bytes_log(logs, "settled-ok.stderr.log", stderr_bytes, mtime=two_days)
    sources_log = _write_bytes_log(logs, f"settled-ok.{'a' * 32}.sources.jsonl", stdout_bytes, mtime=two_days)
    prompt_file = _write_bytes_log(tasks, "settled-ok.prompt", stdout_bytes, mtime=two_days)

    # Tiny (<= 4096 B), empty (0 B), incompressible (> 4096 B random), and recent-mtime logs stay raw.
    _write_record(tasks, "skip-cases", old=two_days)
    tiny_log = _write_bytes_log(logs, "skip-cases.stdout.log", b"x" * 2048, mtime=two_days)
    empty_log = _write_bytes_log(logs, "skip-cases.stderr.log", b"", mtime=two_days)
    _write_record(tasks, "random-incomp", old=two_days)
    random_bytes = os.urandom(16_384)
    incomp_log = _write_bytes_log(logs, "random-incomp.stdout.log", random_bytes, mtime=two_days)
    _write_record(tasks, "recent-mtime", old=two_days)
    recent_mtime_log = _write_bytes_log(logs, "recent-mtime.stdout.log", stdout_bytes, mtime=six_hours)
    _write_record(tasks, "too-recent", old=six_hours)
    too_recent_log = _write_bytes_log(logs, "too-recent.stdout.log", stdout_bytes, mtime=two_days)

    # Only the tracker hold permits compression.
    _write_record(tasks, "held-pr", old=ten_days, pr=77, repository="org/repo", repository_id="org/repo")
    held_pr_log = _write_bytes_log(logs, "held-pr.stdout.log", stdout_bytes, mtime=ten_days)
    _write_record(tasks, "held-tracker", old=two_days)
    held_tracker_log = _write_bytes_log(logs, "held-tracker.stdout.log", stdout_bytes, mtime=two_days)
    _write_record(tasks, "held-ret", old=ten_days, worktree_retention_hold=True)
    held_ret_log = _write_bytes_log(logs, "held-ret.stdout.log", stdout_bytes, mtime=ten_days)
    _write_record(tasks, "held-batch", old=two_days)
    held_batch_log = _write_bytes_log(logs, "held-batch.stdout.log", stdout_bytes, mtime=two_days)
    _write_record(tasks, "held-pause", old=two_days)
    held_pause_log = _write_bytes_log(logs, "held-pause.stdout.log", stdout_bytes, mtime=two_days)
    _write_record(tasks, "held-running", old=two_days, status="running")
    held_running_log = _write_bytes_log(logs, "held-running.stdout.log", stdout_bytes, mtime=two_days)

    # Orphan raw log (2d old, unheld) qualifies for compression and preserves mtime.
    orphan_log = _write_bytes_log(logs, "orphan-comp.stdout.log", stdout_bytes, mtime=two_days)

    monkeypatch.setattr(task_log_retention, "fetch_open_prs", lambda _slug: [{"number": 77, "headRefName": "pr-77"}])
    monkeypatch.setattr(task_log_retention, "_tracker_refs", lambda: {"held-tracker"})
    monkeypatch.setattr(release_pause, "inspect_active_pauses", lambda _root: [{"targets": {"held-pause": {}}}])
    hold_list.write_text(json.dumps({
        "schema": "batch-state-retention.v1",
        "holds": [{"path": "batch_state/tasks/held-batch.json", "reason": "keep raw"}],
    }), encoding="utf-8")

    _seed_stats(tasks)

    # Report-only and default --apply (without --compress-logs) mutate no raw logs.
    receipt = tmp_path / "preview.json"
    assert task_log_retention.main(["--compress-logs", "--receipt", str(receipt), "--code-sha", "c" * 40]) == 0
    preview = _summary(capsys)
    assert preview["compressible_entries"] == "5"
    assert preview["tracker_compressible_entries"] == "1"
    allocated = held_tracker_log.stat().st_blocks * 512
    assert int(preview["tracker_compressible_allocated_bytes"]) == allocated
    details = json.loads(receipt.read_text())
    assert details["compression"]["tracker_compressible_allocated_bytes"] == allocated
    assert details["settings"]["compress_tracker_logs"] is True
    assert preview["compressed_entries"] == "0"
    assert raw_out.is_file() and raw_err.is_file() and orphan_log.is_file()

    assert task_log_retention.main(["--apply"]) == 0
    default_apply = _summary(capsys)
    assert default_apply["compressed_entries"] == "0"
    assert raw_out.is_file() and raw_err.is_file()

    # Scheduled mode skips outside its configured hour and keeps compression OFF by default when matched.
    monkeypatch.setenv("LU_TASK_RETENTION_HOUR_UTC", str((now.hour + 1) % 24))
    monkeypatch.setenv("LU_TASK_RETENTION_APPLY", "1")
    assert task_log_retention.main(["--scheduled"]) == 0
    assert capsys.readouterr().out == ""
    assert raw_out.is_file()

    monkeypatch.setenv("LU_TASK_RETENTION_HOUR_UTC", str(now.hour))
    assert task_log_retention.main(["--scheduled"]) == 0
    sched = _summary(capsys)
    assert sched["compressed_entries"] == "0"
    assert raw_out.is_file()

    # Invalid scheduled settings fail closed.
    monkeypatch.setenv("LU_TASK_LOG_COMPRESS", "yes")
    assert task_log_retention.main(["--scheduled"]) == 1
    assert _summary(capsys)["withheld_source"] == "settings"
    monkeypatch.setenv("LU_TASK_LOG_COMPRESS", "0")
    assert task_log_retention.main(["--scheduled", "--compress-logs"]) == 1
    assert _summary(capsys)["withheld_source"] == "settings"
    monkeypatch.delenv("LU_TASK_RETENTION_HOUR_UTC", raising=False)
    monkeypatch.delenv("LU_TASK_RETENTION_APPLY", raising=False)
    monkeypatch.delenv("LU_TASK_LOG_COMPRESS", raising=False)

    # Missing model_stats stays raw too (added after earlier apply runs so backfill has not seeded it yet).
    _write_record(tasks, "held-no-stats", old=two_days)
    held_no_stats_log = _write_bytes_log(logs, "held-no-stats.stdout.log", stdout_bytes, mtime=two_days)

    # Explicit --apply --compress-logs also compresses the tracker-only log.
    orig_mtime_ns = raw_out.stat().st_mtime_ns
    assert task_log_retention.main(["--apply", "--compress-logs"]) == 0
    applied = _summary(capsys)
    assert applied["errors"] == "0"
    assert applied["compressed_entries"] == "4"
    assert applied["tracker_compressible_entries"] == "1"
    assert int(applied["compressed_before_bytes"]) == len(stdout_bytes) * 3 + len(stderr_bytes)
    assert 0 < int(applied["compressed_after_bytes"]) < int(applied["compressed_before_bytes"]) // 4

    for path, expected_bytes in ((raw_out, stdout_bytes), (raw_err, stderr_bytes),
                                 (orphan_log, stdout_bytes), (held_tracker_log, stdout_bytes)):
        gz = path.with_name(f"{path.name}.gz")
        assert not path.exists() and gz.is_file()
        assert stat.S_IMODE(gz.stat().st_mode) == 0o600
        assert task_log_io.read_task_log_bytes(path) == (expected_bytes, False)
    assert abs(raw_out.with_name(f"{raw_out.name}.gz").stat().st_mtime_ns - orig_mtime_ns) < 10_000

    # Every held, recent, tiny, incompressible, and non-log file remains untouched and raw.
    kept_raw = (
        sources_log, prompt_file, tiny_log, empty_log, incomp_log, recent_mtime_log, too_recent_log,
        held_pr_log, held_ret_log, held_batch_log, held_pause_log,
        held_running_log, held_no_stats_log,
    )
    assert all(p.is_file() and not p.with_name(f"{p.name}.gz").exists() for p in kept_raw)
    assert incomp_log.read_bytes() == random_bytes

    # A corrupt archived record keeps its family raw (and withholds the sweep when backfill sees it).
    _write_record(tasks, "held-bad-arch", old=two_days)
    held_bad_arch_log = _write_bytes_log(logs, "held-bad-arch.stdout.log", stdout_bytes, mtime=two_days)
    _seed_stats(tasks)
    (archive / "held-bad-arch.20261010T093000Z.archived.json").write_text("{")
    assert task_log_retention.main(["--apply", "--compress-logs"]) == 1
    assert _summary(capsys)["withheld_source"] == "model_stats"
    assert held_bad_arch_log.is_file() and not (logs / "held-bad-arch.stdout.log.gz").exists()
    with monkeypatch.context() as mp:
        mp.setattr(task_log_retention, "_stats_runs", lambda *_a, **_kw: {("held-bad-arch", "a" * 32)})
        assert task_log_retention.main(["--apply", "--compress-logs"]) == 0
        bad_arch_summary = _summary(capsys)
        assert bad_arch_summary["compressed_entries"] == "0"
        assert _held(bad_arch_summary)["task_record_unknown"] >= 1
    assert held_bad_arch_log.is_file() and not (logs / "held-bad-arch.stdout.log.gz").exists()
    (archive / "held-bad-arch.20261010T093000Z.archived.json").unlink()

    # Once the corrupt archive is removed and held-no-stats has been backfilled, scheduled mode with
    # LU_TASK_LOG_COMPRESS=1 compresses those 2 logs; the following repeated run is idempotent (0 compressed).
    monkeypatch.setenv("LU_TASK_RETENTION_HOUR_UTC", str(now.hour))
    monkeypatch.setenv("LU_TASK_RETENTION_APPLY", "1")
    monkeypatch.setenv("LU_TASK_LOG_COMPRESS", "1")
    assert task_log_retention.main(["--scheduled"]) == 0
    followup = _summary(capsys)
    assert followup["compressed_entries"] == "2" and followup["errors"] == "0"
    assert task_log_retention.main(["--scheduled"]) == 0
    repeat = _summary(capsys)
    assert repeat["compressed_entries"] == "0" and repeat["errors"] == "0"
    monkeypatch.delenv("LU_TASK_RETENTION_HOUR_UTC", raising=False)
    monkeypatch.delenv("LU_TASK_RETENTION_APPLY", raising=False)
    monkeypatch.delenv("LU_TASK_LOG_COMPRESS", raising=False)

    # Once aged past the unchanged 7d floor, compressed logs expire normally even without --compress-logs.
    _write_record(tasks, "settled-ok", old=ten_days, pid=101, launch_mode="scope")
    orphan_gz = orphan_log.with_name(f"{orphan_log.name}.gz")
    os.utime(orphan_gz, (ten_days.timestamp(), ten_days.timestamp()))
    assert task_log_retention.main(["--apply"]) == 0
    expired = _summary(capsys)
    assert int(expired["deleted_entries"]) >= 3
    assert not raw_out.with_name(f"{raw_out.name}.gz").exists()
    assert not raw_err.with_name(f"{raw_err.name}.gz").exists()
    assert not orphan_gz.exists()


def test_compress_logs_preserves_prior_gz_on_reuse_and_recovers_interrupted_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: ID reuse overwrites preexisting .gz evidence, or a crash after os.link leaks orphan temps or loses raw."""
    tasks, _archive, logs, _hold_list, now, _old = _setup_store(tmp_path, monkeypatch)
    two_days = now - timedelta(days=2)

    # Case 1: ID reuse with preexisting compressed Run 1 stream beside different settled Run 2 raw stream.
    _write_record(tasks, "reused-id", old=two_days)
    run1_bytes = _jsonl_payload("run1-prior", lines=100)
    run2_bytes = _jsonl_payload("run2-current", lines=110)
    run1_gz = gzip.compress(run1_bytes, mtime=0)
    reused_raw = _write_bytes_log(logs, "reused-id.stdout.log", run2_bytes, mtime=two_days)
    reused_gz = _write_bytes_log(logs, "reused-id.stdout.log.gz", run1_gz, mtime=now - timedelta(days=4))

    # Case 2: Interrupted compression after os.link(tmp, dst) and before unlink(tmp) / unlink(raw),
    # plus a pre-link abandoned staging temp file.
    _write_record(tasks, "crashed-mid", old=two_days)
    crashed_bytes = _jsonl_payload("crashed-mid", lines=120)
    crashed_raw = _write_bytes_log(logs, "crashed-mid.stdout.log", crashed_bytes, mtime=two_days)
    crashed_gz = _write_bytes_log(logs, "crashed-mid.stdout.log.gz", gzip.compress(crashed_bytes, mtime=0), mtime=two_days)
    linked_tmp = logs / ".compress.crashed-mid.99999.0123456789abcdef.tmp"
    os.link(crashed_gz, linked_tmp)
    prelink_tmp = logs / ".compress.crashed-mid.99998.fedcba9876543210.tmp"
    prelink_tmp.write_bytes(b"partial-staging")
    assert crashed_gz.stat().st_nlink == 2

    # Case 3: Corrupt preexisting .gz at destination refuses compression and keeps raw intact.
    _write_record(tasks, "corrupt-dst", old=two_days)
    corrupt_raw = _write_bytes_log(logs, "corrupt-dst.stdout.log", crashed_bytes, mtime=two_days)
    corrupt_gz = _write_bytes_log(logs, "corrupt-dst.stdout.log.gz", b"damaged-not-gzip", mtime=two_days)

    _seed_stats(tasks)

    # Dry run leaves orphan temps and logs untouched.
    assert task_log_retention.main(["--compress-logs"]) == 0
    _summary(capsys)
    assert linked_tmp.exists() and prelink_tmp.exists() and crashed_raw.exists()

    # Apply cleans orphan temps, recovers crashed-mid, preserves reused-id's prior .gz, and refuses corrupt-dst.
    assert task_log_retention.main(["--apply", "--compress-logs"]) == 1
    summary = _summary(capsys)
    assert summary["compressed_entries"] == "1"
    assert summary["errors"] == "1"  # corrupt-dst only

    # Case 1 preserved both Run 2 raw AND Run 1 compressed bytes intact.
    assert reused_raw.read_bytes() == run2_bytes
    assert reused_gz.read_bytes() == run1_gz
    assert task_log_io.read_task_log_bytes(reused_raw) == (run2_bytes, False)

    # Case 2 cleaned both orphan tmp links, left crashed_gz with nlink==1, removed crashed_raw.
    assert not linked_tmp.exists() and not prelink_tmp.exists()
    assert not crashed_raw.exists() and crashed_gz.is_file()
    assert crashed_gz.stat().st_nlink == 1
    assert task_log_io.read_task_log_bytes(crashed_raw) == (crashed_bytes, False)

    # Case 3 left raw and corrupt dst untouched (no data lost).
    assert corrupt_raw.read_bytes() == crashed_bytes and corrupt_gz.read_bytes() == b"damaged-not-gzip"
    assert list(logs.glob(".compress.*.tmp")) == []


def test_compress_logs_toctou_race_and_concurrent_reader_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: TOCTOU raw mutation loses bytes, or a concurrent reader racing publication sees missing/corrupt data."""
    tasks, _archive, logs, _hold_list, now, _old = _setup_store(tmp_path, monkeypatch)
    two_days = now - timedelta(days=2)

    # Case A: Raw log mutated between compression and os.link -> compression refused, mutated raw preserved.
    _write_record(tasks, "raced-write", old=two_days)
    original_bytes = _jsonl_payload("raced-write", lines=120)
    mutated_bytes = original_bytes + b'{"late":"write"}\n'
    raced_raw = _write_bytes_log(logs, "raced-write.stdout.log", original_bytes, mtime=two_days)

    # Case B: Unlink failure after os.link -> durable .gz exists, raw preserved, rerun finishes cleanly.
    _write_record(tasks, "unlink-fail", old=two_days)
    unlink_bytes = _jsonl_payload("unlink-fail", lines=120)
    unlink_raw = _write_bytes_log(logs, "unlink-fail.stdout.log", unlink_bytes, mtime=two_days)

    # Case C: Concurrent reader thread racing publication (event-synchronized, zero clock sleep).
    _write_record(tasks, "live-read", old=two_days)
    live_bytes = _jsonl_payload("live-read", lines=160)
    live_raw = _write_bytes_log(logs, "live-read.stdout.log", live_bytes, mtime=two_days)
    live_gz = logs / "live-read.stdout.log.gz"

    _seed_stats(tasks)

    real_link = os.link
    real_unlink = os.unlink
    reader_ready = threading.Event()
    link_done = threading.Event()
    reader_errors: list[Exception] = []
    reads_verified = 0

    def _racing_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if dst == "raced-write.stdout.log.gz":
            # Mutate the raw file right before link; pre-link check already passed, post-link/pre-unlink must catch it!
            raced_raw.write_bytes(mutated_bytes)
        if dst == "live-read.stdout.log.gz":
            reader_ready.wait(timeout=10)
            result = real_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            link_done.set()
            return result
        return real_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    def _failing_unlink(path, *, dir_fd=None):
        if path == "unlink-fail.stdout.log":
            raise PermissionError("simulated unlink refusal after link")
        if dir_fd is None:
            return real_unlink(path)
        return real_unlink(path, dir_fd=dir_fd)

    def _concurrent_reader() -> None:
        nonlocal reads_verified
        try:
            # Hold one open raw stream across the entire link + unlink boundary.
            with task_log_io.open_task_log(live_raw) as held_raw:
                reader_ready.set()
                # Continuously read until .gz is published and raw is removed.
                while True:
                    data, trunc = task_log_io.read_task_log_bytes(live_raw)
                    assert not trunc and data == live_bytes
                    reads_verified += 1
                    if link_done.is_set() and not live_raw.exists() and live_gz.exists():
                        break
                assert held_raw.read() == live_bytes
        except (AssertionError, OSError, ValueError) as exc:
            reader_errors.append(exc)

    reader_thread = threading.Thread(target=_concurrent_reader, daemon=True)
    reader_thread.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(os, "link", _racing_link)
            mp.setattr(os, "unlink", _failing_unlink)
            rc = task_log_retention.main(["--apply", "--compress-logs"])
    finally:
        reader_ready.set()
        link_done.set()
        reader_thread.join(timeout=15)

    assert not reader_thread.is_alive()
    assert not reader_errors, reader_errors
    assert reads_verified >= 1
    assert rc == 1
    summary = _summary(capsys)
    assert summary["compressed_entries"] == "1"  # live-read succeeded
    assert summary["errors"] == "2"  # raced-write + unlink-fail refused raw unlink

    # Mutated raw was NOT unlinked (zero data loss!).
    assert raced_raw.read_bytes() == mutated_bytes
    # unlink-fail has durable .gz AND intact raw; next pass recovers cleanly.
    assert unlink_raw.read_bytes() == unlink_bytes
    assert (logs / "unlink-fail.stdout.log.gz").is_file()
    assert not live_raw.exists() and live_gz.is_file()
    assert task_log_io.read_task_log_bytes(live_raw) == (live_bytes, False)

    # Clear raced-write so rerun only recovers unlink-fail cleanly.
    raced_raw.unlink()
    (logs / "raced-write.stdout.log.gz").unlink()
    assert task_log_retention.main(["--apply", "--compress-logs"]) == 0
    recovered = _summary(capsys)
    assert recovered["compressed_entries"] == "1" and recovered["errors"] == "0"
    assert not unlink_raw.exists() and (logs / "unlink-fail.stdout.log.gz").is_file()
    assert task_log_io.read_task_log_bytes(unlink_raw) == (unlink_bytes, False)
    assert list(logs.glob(".compress.*.tmp")) == []


def test_compress_logs_honors_task_log_retention_config_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: task_log_retention ignores task_log_retention.yaml overrides or fails open on invalid config."""
    from lu_machinery.config_layer import CONFIG_DIR_ENV

    tasks, _archive, logs, _hold_list, real_now, _old = _setup_store(tmp_path, monkeypatch)
    now = real_now.replace(minute=30, second=0, microsecond=0)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(task_log_retention, "datetime", _FrozenDatetime)

    two_days = now - timedelta(days=2)
    four_days = now - timedelta(days=4)
    small_payload = _jsonl_payload("small-ok", lines=40)
    large_payload = _jsonl_payload("large-ok", lines=200)
    assert 4096 < len(small_payload) < 8192 < len(large_payload)

    _write_record(tasks, "young-2d", old=two_days)
    young_log = _write_bytes_log(logs, "young-2d.stdout.log", large_payload, mtime=two_days)
    _write_record(tasks, "small-4d", old=four_days)
    small_log = _write_bytes_log(logs, "small-4d.stdout.log", small_payload, mtime=four_days)
    _write_record(tasks, "large-4d", old=four_days)
    large_log = _write_bytes_log(logs, "large-4d.stdout.log", large_payload, mtime=four_days)
    _seed_stats(tasks)

    override_dir = tmp_path / "cfg-override"
    override_dir.mkdir(mode=0o755)
    override_file = override_dir / "task_log_retention.yaml"
    override_file.write_text("compression:\n  min_age_days: 3\n  min_bytes: 8192\n", encoding="utf-8")
    override_file.chmod(0o644)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    # Override raises the age floor to 3d and size floor to 8192 B: only large-4d compresses.
    assert task_log_retention.main(["--apply", "--compress-logs"]) == 0
    applied = _summary(capsys)
    assert applied["compressed_entries"] == "1" and applied["errors"] == "0"
    assert young_log.is_file() and not young_log.with_name(f"{young_log.name}.gz").exists()
    assert small_log.is_file() and not small_log.with_name(f"{small_log.name}.gz").exists()
    assert not large_log.exists() and large_log.with_name(f"{large_log.name}.gz").is_file()
    assert task_log_io.read_task_log_bytes(large_log) == (large_payload, False)

    # A cold invalid override fails closed with withheld_source=settings.
    bad_dir = tmp_path / "cfg-bad"
    bad_dir.mkdir(mode=0o755)
    bad_file = bad_dir / "task_log_retention.yaml"
    bad_file.write_text("compression:\n  min_age_days: 0.25\n", encoding="utf-8")
    bad_file.chmod(0o644)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(bad_dir))
    assert task_log_retention.main(["--apply", "--compress-logs"]) == 1
    assert _summary(capsys)["withheld_source"] == "settings"


def _rich_claude_stream(task_id: str, *, filler_lines: int = 120) -> bytes:
    """Build a realistic Claude stream-json payload (>4 KiB) exercised by every consumer."""
    rows: list[dict[str, object]] = [
        {
            "type": "assistant",
            "timestamp": datetime.now(UTC).isoformat(),
            "message": {
                "id": f"msg-{task_id}-1",
                "usage": {"input_tokens": 1200, "cache_read_input_tokens": 300, "output_tokens": 90},
                "content": [
                    {"type": "tool_use", "id": "tu-src", "name": "mcp__sources__verify_words", "input": {"words": ["кіт"]}},
                    {"type": "tool_use", "id": "tu-bash", "name": "Bash", "input": {"command": "pytest -q tests/a.py"}},
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu-src",
                        "is_error": False,
                        "content": "verify_words: кіт known",
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu-bash",
                        "is_error": False,
                        "content": "3 passed in 0.12s\n",
                    },
                ],
            },
        },
    ]
    for idx in range(filler_lines):
        rows.append({
            "type": "assistant",
            "message": {
                "id": f"msg-{task_id}-pad-{idx}",
                "content": [{"type": "text", "text": f"step {idx}: verified payload segment " * 3}],
            },
        })
    rows.append({"type": "result", "result": "Credit balance is too low", "is_error": True})
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")


def test_settlement_compresses_logs_and_preserves_all_normal_consumers_before_and_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: compressing logs at settlement breaks normal readers or alters output before vs after."""
    from lu_machinery.api import pool_burn_attribution
    from lu_machinery.dispatcher import pool_selector
    from lu_machinery.hygiene import batch_state_retention
    from lu_machinery.ops import tool_readiness
    from lu_machinery.orchestration import orchestrator_control
    from lu_machinery.telemetry import query as telemetry_query
    from lu_machinery.telemetry import tool_usage

    tasks, _archive, logs, hold_list, now, _old = _setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(batch_state_retention, "RETENTION_LIST", hold_list)
    monkeypatch.setattr(worker, "_provider_alive", lambda _rec: False)
    monkeypatch.setattr(worker, "_end_own_scope", lambda _rec: None)
    monkeypatch.setattr(worker, "_stop_task_services", lambda _rec: None)
    monkeypatch.setattr(worker.git, "settle_worktree", lambda *_a, **_kw: {
        "worktree_disposition": "removed", "worktree_disposition_reason": "clean",
    })

    task_id = "settled-consumers"
    started = now - timedelta(hours=2)
    finished = now - timedelta(minutes=5)
    stdout_bytes = _rich_claude_stream(task_id)
    stderr_bytes = (b"worker stderr diagnostic line with repeated detail\n" * 160)
    assert len(stdout_bytes) > 4096 and len(stderr_bytes) > 4096

    stdout_path = _write_bytes_log(logs, f"{task_id}.stdout.log", stdout_bytes, mtime=finished)
    stderr_path = _write_bytes_log(logs, f"{task_id}.stderr.log", stderr_bytes, mtime=finished)
    record: dict[str, object] = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": "c" * 32,
        "agent": "claude",
        "mode": "read-only",
        "status": "done",
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "pid": None,
        "provider_pgid": None,
        "launch_mode": "scope",
        "worktree_path": str(tmp_path / "wt"),
        "log_paths": {"stdout": str(stdout_path), "stderr": str(stderr_path), "provider": None},
    }
    record_path = tasks / f"{task_id}.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")

    def snapshot_consumers() -> dict[str, object]:
        usage_full = tool_usage.record_tool_usage(record)
        usage_capped = tool_usage.record_tool_usage(record, max_bytes=1200)
        errors = list(pool_selector.provider_error_events(record))
        exhausted = pool_selector._provider_exhausted(record)
        summary = orchestrator_control.summarize_task(
            record, repo_root=tmp_path, include_results=False, include_logs=True,
            max_result_chars=200, max_log_chars=180,
        )
        readiness_calls = tool_readiness._log_calls(record)
        log_sources = telemetry_query._log_sources(
            tasks.parent, [task_id], [], telemetry_query.DEFAULT_SETTINGS,
        )
        sessions = pool_burn_attribution.SessionReader().read_all([record], now)
        session = sessions[(task_id, "c" * 32)]
        # Verify Ukrainian claim check reads the task's stdout Sources events (no error raised).
        reply_ok = (
            "VERDICT: APPROVE\n```ukrainian-item-judgments\n"
            + json.dumps({
                "schema": "ukrainian-item-judgments.v1",
                "items": [{"id": "a", "verdict": "APPROVE", "finding": "none", "sources": "verify_words: кіт known"}],
            }, ensure_ascii=False)
            + "\n```\n"
        )
        record_cf_verdict._require_ukrainian_claim_support(record, reply_ok, task_id, tasks)
        return {
            "raw_out": task_log_io.read_task_log_bytes(stdout_path),
            "raw_err": task_log_io.read_task_log_bytes(stderr_path),
            "tail_out": task_log_io.read_task_log_tail(stdout_path, limit=512),
            "usage_full": usage_full.as_dict() if usage_full else None,
            "usage_capped": (usage_capped.truncated, usage_capped.bytes_read) if usage_capped else None,
            "errors": errors,
            "exhausted": exhausted,
            "stdout_excerpt": summary["stdout_log_excerpt"],
            "stderr_excerpt": summary["stderr_log_excerpt"],
            "readiness_tools": [(c.name, c.command, c.error) for c in readiness_calls],
            "query_states": {k: (v["state"], v.get("count")) for k, v in log_sources.items()},
            "query_bytes": {k: v.get("bytes") for k, v in log_sources.items()},
            "burn_total": session.total,
            "burn_complete": session.complete,
        }

    before = snapshot_consumers()
    assert before["usage_full"] is not None
    assert before["usage_full"]["sources_mcp_tools"] == {"verify_words": 1}  # type: ignore[index]
    assert before["usage_full"]["tests_passed"] == 3  # type: ignore[index]
    assert before["usage_capped"] is not None and before["usage_capped"][0] is True  # type: ignore[index]
    assert len(before["errors"]) == 1 and before["exhausted"] is True  # type: ignore[arg-type]
    assert str(before["stdout_excerpt"]).endswith("\n[truncated]")
    assert str(before["stderr_excerpt"]).endswith("\n[truncated]")
    assert before["query_states"] == {"stdout": ("present", 1), "stderr": ("present", 1)}
    assert before["query_bytes"] == {"stdout": len(stdout_bytes), "stderr": len(stderr_bytes)}
    assert before["burn_complete"] is True and before["burn_total"].input == 1500  # type: ignore[attr-defined]

    # Settle through worker._reap_settled (under task_state_lock, same chokepoint as _supervise/_observe).
    with store.task_state_lock(record_path):
        record["log_compression"] = {"stdout": "deferred", "stderr": "deferred"}
        store.replace(record, record_path, require_existing=True, settlement_retry=True)
        worker._reap_settled(record, patience=0)
        store.replace(record, record_path, require_existing=True, settlement_retry=True)

    gz_out = stdout_path.with_name(f"{stdout_path.name}.gz")
    gz_err = stderr_path.with_name(f"{stderr_path.name}.gz")
    assert record["log_compression"] == {"stdout": "compressed", "stderr": "compressed"}
    assert not stdout_path.exists() and gz_out.is_file()
    assert not stderr_path.exists() and gz_err.is_file()
    assert stat.S_IMODE(gz_out.stat().st_mode) == 0o600
    assert stat.S_IMODE(gz_err.stat().st_mode) == 0o600
    assert 0 < gz_out.stat().st_size < len(stdout_bytes) // 3
    assert 0 < gz_err.stat().st_size < len(stderr_bytes) // 3

    after = snapshot_consumers()
    assert after["query_bytes"] == {"stdout": gz_out.stat().st_size, "stderr": gz_err.stat().st_size}
    assert {k: v for k, v in after.items() if k != "query_bytes"} == {
        k: v for k, v in before.items() if k != "query_bytes"
    }

    # Verify F2: one long-lived SessionReader watching a 3-hour AGY run preserves its prior-hour
    # baseline points across raw -> .gz settlement compression instead of falling back to estimation.
    agy_id = "agy-watched-burn"
    agy_started = now - timedelta(hours=3)
    agy_earlier = now - timedelta(minutes=69)
    agy_finished = now - timedelta(minutes=1)
    agy_raw = logs / f"{agy_id}.stdout.log"
    step_pad = "x" * 240
    early_events = [
        json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-1",
                "step_index": i,
                "usage": {"input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 0, "thinking_tokens": 0},
                "note": step_pad,
            },
        }) + "\n"
        for i in range(20)
    ]
    agy_raw.write_text("".join(early_events), encoding="utf-8")
    os.utime(agy_raw, (agy_earlier.timestamp(), agy_earlier.timestamp()))
    agy_rec: dict[str, object] = {
        "schema_version": 2,
        "task_id": agy_id,
        "run_nonce": "9" * 32,
        "agent": "agy",
        "mode": "workspace-write",
        "status": "running",
        "started_at": agy_started.isoformat(),
        "pid": None,
        "provider_pgid": None,
        "launch_mode": "scope",
        "log_paths": {"stdout": str(agy_raw), "stderr": str(logs / f"{agy_id}.stderr.log"), "provider": None},
    }
    agy_path = tasks / f"{agy_id}.json"
    agy_path.write_text(json.dumps(agy_rec), encoding="utf-8")

    shared_reader = pool_burn_attribution.SessionReader()
    shared_reader.read_all([agy_rec], agy_earlier)
    # Final small request arrives inside the last hour, then the run settles and compresses stdout.
    final_line = json.dumps({
        "event": "step_update",
        "step_update": {
            "conversation_id": "conv-1",
            "step_index": 20,
            "usage": {"input_tokens": 110, "cache_read_tokens": 0, "output_tokens": 0, "thinking_tokens": 0},
            "note": step_pad,
        },
    }) + "\n"
    with agy_raw.open("a", encoding="utf-8") as handle:
        handle.write(final_line)
    os.utime(agy_raw, (agy_finished.timestamp(), agy_finished.timestamp()))
    agy_rec.update(
        status="done",
        finished_at=agy_finished.isoformat(),
        usage={"input_tokens": 20110, "cache_read_tokens": 0, "output_tokens": 0, "thinking_tokens": 0},
    )
    agy_rec["log_compression"] = {"stdout": "deferred", "stderr": "deferred"}
    agy_path.write_text(json.dumps(agy_rec), encoding="utf-8")
    with store.task_state_lock(agy_path):
        worker._reap_settled(agy_rec, patience=0)
        store.replace(agy_rec, agy_path, require_existing=True, settlement_retry=True)
    assert not agy_raw.exists() and agy_raw.with_name(f"{agy_raw.name}.gz").is_file()

    sessions_after = shared_reader.read_all([agy_rec], now)
    agy_session = sessions_after[(agy_id, "9" * 32)]
    assert agy_session.complete is True
    assert agy_session.total.total == 20110
    last_hour_tokens, estimated = pool_burn_attribution._last_hour(
        agy_rec, agy_session.total, agy_session, now - timedelta(hours=1), now,
    )
    assert (last_hour_tokens, estimated) == (110, False)


def test_settlement_preserves_live_held_unsafe_and_recovers_deferred_or_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: settlement compresses live/held/unsafe logs, loses data on reuse, or fails to recover crashes."""
    from lu_machinery.hygiene import batch_state_retention

    tasks, _archive, logs, hold_list, now, _old = _setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(batch_state_retention, "RETENTION_LIST", hold_list)
    monkeypatch.setattr(worker, "_end_own_scope", lambda _rec: None)
    monkeypatch.setattr(worker, "_stop_task_services", lambda _rec: None)
    monkeypatch.setattr(worker.git, "settle_worktree", lambda *_a, **_kw: {
        "worktree_disposition": "removed", "worktree_disposition_reason": "clean",
    })

    payload = _jsonl_payload("guard-case", lines=160)
    assert len(payload) > 4096

    def make_record(task_id: str, **extra: object) -> tuple[dict[str, object], Path]:
        rec: dict[str, object] = {
            "schema_version": 2,
            "task_id": task_id,
            "run_nonce": "d" * 32,
            "status": "done",
            "started_at": (now - timedelta(minutes=10)).isoformat(),
            "finished_at": now.isoformat(),
            "pid": None,
            "provider_pgid": None,
            "launch_mode": "scope",
            **extra,
        }
        rpath = tasks / f"{task_id}.json"
        rpath.write_text(json.dumps(rec), encoding="utf-8")
        return rec, rpath

    # 1. Live running task stays raw.
    live_rec, _ = make_record("live-run", status="running")
    live_log = _write_bytes_log(logs, "live-run.stdout.log", payload, mtime=now)
    assert worker._compress_settled_logs(live_rec) is False
    assert live_log.read_bytes() == payload and not (logs / "live-run.stdout.log.gz").exists()

    # 2. Retention holds (worktree_retention_hold, invalid hold, batch_state_retention.json) stay raw.
    monkeypatch.setattr(worker, "_provider_alive", lambda _rec: False)
    held_rec, _ = make_record("held-wt", worktree_retention_hold=True)
    held_log = _write_bytes_log(logs, "held-wt.stdout.log", payload, mtime=now)
    assert worker._compress_settled_logs(held_rec) is True
    assert held_rec["log_compression"] == {"stdout": "held:retention_hold", "stderr": "held:retention_hold"}
    assert held_log.read_bytes() == payload and not (logs / "held-wt.stdout.log.gz").exists()

    bad_hold_rec, _ = make_record("held-bad", worktree_retention_hold="false")
    bad_hold_log = _write_bytes_log(logs, "held-bad.stdout.log", payload, mtime=now)
    worker._compress_settled_logs(bad_hold_rec)
    assert bad_hold_rec["log_compression"] == {
        "stdout": "held:retention_hold_invalid", "stderr": "held:retention_hold_invalid",
    }
    assert bad_hold_log.read_bytes() == payload

    hold_list.write_text(json.dumps({
        "schema": "batch-state-retention.v1",
        "holds": [{"path": "batch_state/tasks/held-list.json", "reason": "keep raw"}],
    }), encoding="utf-8")
    list_rec, _ = make_record("held-list")
    list_log = _write_bytes_log(logs, "held-list.stdout.log", payload, mtime=now)
    worker._compress_settled_logs(list_rec)
    assert list_rec["log_compression"] == {"stdout": "held:batch_state_hold", "stderr": "held:batch_state_hold"}
    assert list_log.read_bytes() == payload and not (logs / "held-list.stdout.log.gz").exists()
    hold_list.write_text('{"schema":"batch-state-retention.v1","holds":[]}', encoding="utf-8")

    # 3. Unsafe entries (symlink and FIFO) remain untouched and fail closed.
    outside = tmp_path / "outside.log"
    outside.write_bytes(payload)
    unsafe_rec, _ = make_record("unsafe-io")
    sym_out = logs / "unsafe-io.stdout.log"
    sym_out.symlink_to(outside)
    fifo_err = logs / "unsafe-io.stderr.log"
    os.mkfifo(fifo_err)
    worker._compress_settled_logs(unsafe_rec)
    assert unsafe_rec["log_compression"] == {"stdout": "compress_refused", "stderr": "compress_refused"}
    assert sym_out.is_symlink() and outside.read_bytes() == payload
    assert stat.S_ISFIFO(os.lstat(fifo_err).st_mode)
    assert not (logs / "unsafe-io.stdout.log.gz").exists() and not (logs / "unsafe-io.stderr.log.gz").exists()

    # 4. Deferred while provider alive -> retried and compressed by _settle_left once provider exits;
    # and a pre-existing unproven-liveness record without log_compression stays unmutated.
    provider_still_alive = {"retry-live", "unlaunched-unknown"}
    monkeypatch.setattr(worker, "_provider_alive", lambda rec: rec["task_id"] in provider_still_alive)
    unlaunched_rec, _ = make_record(
        "unlaunched-unknown",
        worktree_disposition="retained",
        worktree_disposition_reason="provider_liveness_unknown",
    )
    unlaunched_before = dict(unlaunched_rec)
    assert worker._compress_settled_logs(unlaunched_rec, liveness_kept=True) is False
    assert unlaunched_rec == unlaunched_before
    assert "log_compression" not in unlaunched_rec

    retry_rec, retry_path = make_record("retry-live", log_compression={"stdout": "deferred", "stderr": "deferred"})
    retry_log = _write_bytes_log(logs, "retry-live.stdout.log", payload, mtime=now)
    worker._compress_settled_logs(retry_rec)
    retry_path.write_text(json.dumps(retry_rec), encoding="utf-8")
    assert retry_rec["log_compression"] == {"stdout": "deferred", "stderr": "deferred"}
    assert worker._logs_need_compression(retry_rec) is True
    assert retry_log.is_file()

    provider_still_alive.clear()
    worker._settle_left(retry_rec, salvage=False)
    settled_retry = store.read("retry-live")
    assert settled_retry["log_compression"] == {"stdout": "compressed", "stderr": "missing"}
    assert worker._logs_need_compression(settled_retry) is False
    assert not retry_log.exists() and (logs / "retry-live.stdout.log.gz").is_file()
    assert task_log_io.read_task_log_bytes(retry_log) == (payload, False)

    # 4b. Live supervisor (pid == os.getpid()) compresses stdout immediately and defers large stderr
    # so post-settlement diagnostics are never unlinked, then _settle_left compresses stderr after exit (#3859 F3).
    sup_rec, sup_path = make_record("live-sup", pid=os.getpid(), log_compression={"stdout": "deferred", "stderr": "deferred"})
    sup_out = _write_bytes_log(logs, "live-sup.stdout.log", payload, mtime=now)
    sup_err = _write_bytes_log(logs, "live-sup.stderr.log", payload, mtime=now)
    worker._compress_settled_logs(sup_rec)
    sup_path.write_text(json.dumps(sup_rec), encoding="utf-8")
    assert sup_rec["log_compression"] == {"stdout": "compressed", "stderr": "deferred"}
    assert not sup_out.exists() and (logs / "live-sup.stdout.log.gz").is_file()
    assert sup_err.is_file() and not (logs / "live-sup.stderr.log.gz").exists()
    sup_rec["pid"] = None
    sup_path.write_text(json.dumps(sup_rec), encoding="utf-8")
    worker._settle_left(sup_rec, salvage=False)
    assert store.read("live-sup")["log_compression"] == {"stdout": "missing", "stderr": "compressed"}
    assert not sup_err.exists() and (logs / "live-sup.stderr.log.gz").is_file()

    # 5. Supervisor killed mid-compression leaves the terminal record published with deferred log_compression
    # (before _reap_settled), plus raw, .gz and orphan tmp link -> settle_left_worktrees recovers it (#3859 F1).
    make_record("crash-rec", log_compression={"stdout": "deferred", "stderr": "deferred"})
    crash_raw = _write_bytes_log(logs, "crash-rec.stdout.log", payload, mtime=now)
    crash_gz = _write_bytes_log(logs, "crash-rec.stdout.log.gz", gzip.compress(payload, mtime=0), mtime=now)
    orphan_tmp = logs / ".compress.crash-rec.88888.0123456789abcdef.tmp"
    os.link(crash_gz, orphan_tmp)
    assert crash_gz.stat().st_nlink == 2
    make_record("kill-before", log_compression={"stdout": "deferred", "stderr": "deferred"})
    kill_before_raw = _write_bytes_log(logs, "kill-before.stdout.log", payload, mtime=now)
    kill_before_tmp = logs / ".compress.kill-before.88889.fedcba9876543210.tmp"
    kill_before_tmp.write_bytes(b"partial-before-link")
    worker.settle_left_worktrees(salvage=False)
    recovered = store.read("crash-rec")
    assert recovered["log_compression"] == {"stdout": "compressed", "stderr": "missing"}
    assert not orphan_tmp.exists() and not crash_raw.exists() and crash_gz.stat().st_nlink == 1
    assert task_log_io.read_task_log_bytes(crash_raw) == (payload, False)
    recovered_before = store.read("kill-before")
    assert recovered_before["log_compression"] == {"stdout": "compressed", "stderr": "missing"}
    assert not kill_before_tmp.exists() and not kill_before_raw.exists()
    assert task_log_io.read_task_log_bytes(kill_before_raw) == (payload, False)

    # 6. Task-ID reuse with differing prior .gz keeps both intact and consumers read Run 2 raw.
    run1_payload = _jsonl_payload("run1-old", lines=100)
    run2_payload = _jsonl_payload("run2-new", lines=130)
    reuse_rec, _ = make_record("reuse-id")
    reuse_gz = _write_bytes_log(logs, "reuse-id.stdout.log.gz", gzip.compress(run1_payload, mtime=0), mtime=now - timedelta(days=2))
    reuse_raw = _write_bytes_log(logs, "reuse-id.stdout.log", run2_payload, mtime=now)
    worker._compress_settled_logs(reuse_rec)
    assert reuse_rec["log_compression"] == {"stdout": "compressed_exists", "stderr": "missing"}
    assert reuse_raw.read_bytes() == run2_payload
    assert gzip.decompress(reuse_gz.read_bytes()) == run1_payload
    assert task_log_io.read_task_log_bytes(reuse_raw) == (run2_payload, False)


def test_consumers_reject_stale_reused_and_corrupt_compressed_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: consumers attribute a prior run's stale .gz to a relaunched run or accept corrupt .gz."""
    from lu_machinery.dispatcher import pool_selector
    from lu_machinery.ops import tool_readiness
    from lu_machinery.orchestration import orchestrator_control
    from lu_machinery.telemetry import query as telemetry_query
    from lu_machinery.telemetry import tool_usage

    tasks, _archive, logs, _hold_list, now, _old = _setup_store(tmp_path, monkeypatch)
    run1_mtime = now - timedelta(days=2)
    run2_start = now - timedelta(minutes=5)
    run1_bytes = _rich_claude_stream("stale-reuse")

    # Run 2 started 5 minutes ago and produced no raw log; only Run 1's 2-day-old .gz exists.
    stale_raw = logs / "stale-reuse.stdout.log"
    _write_bytes_log(logs, "stale-reuse.stdout.log.gz", gzip.compress(run1_bytes, mtime=0), mtime=run1_mtime)
    run2_record: dict[str, object] = {
        "schema_version": 2,
        "task_id": "stale-reuse",
        "run_nonce": "e" * 32,
        "agent": "claude",
        "status": "failed",
        "started_at": run2_start.isoformat(),
        "finished_at": now.isoformat(),
        "log_paths": {"stdout": str(stale_raw), "stderr": str(logs / "stale-reuse.stderr.log"), "provider": None},
    }
    assert list(pool_selector.provider_error_events(run2_record)) == []
    assert pool_selector._provider_exhausted(run2_record) is False
    assert tool_usage.record_tool_usage(run2_record) is None
    summary = orchestrator_control.summarize_task(
        run2_record, repo_root=tmp_path, include_results=False, include_logs=True,
        max_result_chars=200, max_log_chars=180,
    )
    assert summary["stdout_log_excerpt"] is None
    with pytest.raises(task_log_io.StaleTaskLogError):
        tool_readiness._log_calls(run2_record)
    ukrainian_reply = (
        "VERDICT: APPROVE\n```ukrainian-item-judgments\n"
        + json.dumps({
            "schema": "ukrainian-item-judgments.v1",
            "items": [{"id": "a", "verdict": "APPROVE", "finding": "none", "sources": "verify_words: кіт known"}],
        }, ensure_ascii=False)
        + "\n```\n"
    )
    with pytest.raises(record_cf_verdict.RecordError, match="UKRAINIAN_CLAIMS_UNSUPPORTED"):
        record_cf_verdict._require_ukrainian_claim_support(run2_record, ukrainian_reply, "stale-reuse", tasks)

    # Corrupt .gz fails closed across all consumers.
    bad_raw = logs / "corrupt-cons.stdout.log"
    _write_bytes_log(logs, "corrupt-cons.stdout.log.gz", b"not-valid-gzip", mtime=now)
    bad_record: dict[str, object] = {
        "schema_version": 2,
        "task_id": "corrupt-cons",
        "run_nonce": "f" * 32,
        "agent": "claude",
        "status": "failed",
        "started_at": run2_start.isoformat(),
        "finished_at": now.isoformat(),
        "log_paths": {"stdout": str(bad_raw), "stderr": str(logs / "corrupt-cons.stderr.log"), "provider": None},
    }
    with pytest.raises(task_log_io.CorruptTaskLogError):
        list(pool_selector.provider_error_events(bad_record))
    assert tool_usage.record_tool_usage(bad_record) is None
    bad_summary = orchestrator_control.summarize_task(
        bad_record, repo_root=tmp_path, include_results=False, include_logs=True,
        max_result_chars=200, max_log_chars=180,
    )
    assert bad_summary["stdout_log_excerpt"] is None
    with pytest.raises(task_log_io.CorruptTaskLogError):
        tool_readiness._log_calls(bad_record)

    # Symlinked .gz fails closed as unknown/store_unreadable in telemetry query.
    outside_gz = tmp_path / "outside.gz"
    outside_gz.write_bytes(gzip.compress(run1_bytes, mtime=0))
    (logs / "sym-cons.stdout.log.gz").symlink_to(outside_gz)
    sym_sources = telemetry_query._log_sources(tasks.parent, ["sym-cons"], [], telemetry_query.DEFAULT_SETTINGS)
    assert sym_sources["stdout"] == {"state": "unknown", "reason": "store_unreadable"}


def test_expired_gz_with_orphan_hardlink_tmp_deletes_in_one_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class (#3718 F3): cleaning a hard-linked compress tmp bumps .gz ctime and breaks expiry in the same pass."""
    tasks, _archive, logs, _hold_list, now, _old = _setup_store(tmp_path, monkeypatch)
    ten_days = now - timedelta(days=10)
    _write_record(tasks, "expired-link", old=ten_days)
    payload = _jsonl_payload("expired-link", lines=100)
    gz = _write_bytes_log(logs, "expired-link.stdout.log.gz", gzip.compress(payload, mtime=0), mtime=ten_days)
    orphan_tmp = logs / ".compress.expired-link.77777.abcdef0123456789.tmp"
    os.link(gz, orphan_tmp)
    assert gz.stat().st_nlink == 2
    _seed_stats(tasks)

    # Default --apply (without --compress-logs) also deletes both the expired .gz and orphan tmp (#3859 F1).
    assert task_log_retention.main(["--apply"]) == 0
    summary = _summary(capsys)
    assert summary["errors"] == "0"
    assert not gz.exists() and not orphan_tmp.exists()


def test_ended_artifacts_reclaim_published_preserve_unique_and_are_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class (#3198 AC-03): ended-task published artifacts leak space, or unique/held/ambiguous/remote-ref deliverables vanish."""
    import subprocess as sp

    def write(path: Path, data: bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    tasks, _, _, hold_list, now, _ = _setup_store(tmp_path, monkeypatch)
    old, repos_dir = now - timedelta(days=10), tmp_path / "repos"
    repo, page_b, audio_b, pron_b = repos_dir / "fixture", b'{"lesson":1}\n', b"ID3" + b"\x07" * 2048, b"OggS" + b"\x09" * 2048
    for rel, data in ((".gitignore", b"site/dist/\nsite/public/audio/pronunciation/\n"), ("site/src/data/a1/lessons/l1.json", page_b), ("site/public/audio/a1/lesson-01/hi.mp3", audio_b)):
        write(repo / rel, data)
    git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    def git(args: list[str], cwd: Path = repo) -> str:
        return sp.run(["git", *args], cwd=cwd, env=git_env, check=True, capture_output=True, text=True).stdout.strip()
    for cmd in (["init", "-b", "main"], ["add", "."], ["-c", "user.name=F", "-c", "user.email=f@e.invalid", "commit", "-m", "pub"]):
        git(cmd)
    pub_sha = git(["rev-parse", "HEAD"])
    git(["update-ref", "refs/remotes/origin/main", pub_sha])
    write(repo / "site/dist/index.html", b"<html>pub</html>")
    write(repo / "site/public/audio/pronunciation/word.opus", pron_b)
    monkeypatch.setenv("LU_REPOS_ROOT", str(repos_dir))
    _write_record(tasks, "pub-repo", old=old)
    (tasks / "pub-repo.artifacts").mkdir()
    git(["bundle", "create", str(tasks / "pub-repo.artifacts/placed-pub.bundle"), "HEAD"])
    git(["clone", str(repo), str(tasks / "pub-repo.artifacts/clone")], tmp_path)
    orphan_f = write(tasks / "orphan-audio.artifacts/site/public/audio/a1/lesson-01/hi.mp3", audio_b)
    for p in (orphan_f, *list(orphan_f.parents)[:6]):
        os.utime(p, (old.timestamp(), old.timestamp()))
    for tid, files, extra in (
        ("pub-page", [(f"placed-{'a' * 32}/site/src/data/a1/lessons/l1.json", page_b), (f"placed-{'a' * 32}/site/dist/index.html", b"<html>pub</html>")], {"head_sha": pub_sha, "worktree_dirty_on_exit": False}),
        ("pub-audio", [("site/public/audio/a1/lesson-01/hi.mp3", audio_b), ("audio/pronunciation/word.opus", pron_b)], {}),
        ("keep-unique", [("dist/report.md", b"only copy\n")], {"head_sha": pub_sha, "worktree_dirty_on_exit": False}),
        ("keep-mixed", [("site/public/audio/a1/lesson-01/hi.mp3", audio_b), ("notes.md", b"unpublished\n")], {}),
        ("keep-pr", [("site/public/audio/a1/lesson-01/hi.mp3", audio_b)], {"pr": 99, "repository": "org/repo", "repository_id": "org/repo"}),
        ("keep-batch", [("site/dist/index.html", b"<html>pub</html>")], {}),
        ("keep-corrupt", [("bad.bundle", b"corrupt")], {}),
        ("keep-toctou", [("site/dist/index.html", b"<html>pub</html>")], {}),
    ):
        _write_record(tasks, tid, old=old, **extra)
        for rel, data in files:
            write(tasks / f"{tid}.artifacts/{rel}", data)
    unmerged = tmp_path / "unmerged_src"
    git(["clone", str(repo), str(unmerged)], tmp_path)
    write(unmerged / "draft.txt", b"draft\n")
    for cmd in (["checkout", "-b", "work"], ["add", "draft.txt"], ["-c", "user.name=F", "-c", "user.email=f@e.invalid", "commit", "-m", "unmerged"], ["checkout", "main"]):
        git(cmd, unmerged)
    for tid in ("keep-unmerged", "keep-remote"):
        _write_record(tasks, tid, old=old)
        (tasks / f"{tid}.artifacts").mkdir()
    git(["bundle", "create", str(tasks / "keep-unmerged.artifacts/unfinished.bundle"), "work"], unmerged)
    git(["clone", str(unmerged), str(tasks / "keep-remote.artifacts/clone")], tmp_path)
    monkeypatch.setattr(task_log_retention, "fetch_open_prs", lambda _slug: [{"number": 99, "headRefName": "pr-99"}])
    hold_list.write_text(json.dumps({"schema": "batch-state-retention.v1", "holds": [{"path": "batch_state/tasks/keep-batch.artifacts", "reason": "hold"}]}))
    _seed_stats(tasks)
    reclaimed = [tasks / f"{t}.artifacts" for t in ("pub-page", "pub-repo", "pub-audio", "orphan-audio")]
    preserved = [tasks / f"{t}.artifacts" for t in ("keep-unique", "keep-mixed", "keep-unmerged", "keep-remote", "keep-pr", "keep-batch", "keep-corrupt", "keep-toctou")]
    receipt = tmp_path / "artifacts-dry-run.json"
    assert task_log_retention.main(["--receipt", str(receipt), "--code-sha", "d" * 40]) == 0
    dry = _summary(capsys)
    assert dry["mode"] == "report" and dry["deleted_entries"] == "0" and int(dry["eligible_allocated_bytes"]) > 0
    rows = {r["path"]: (r["state"], r["reason"]) for r in json.loads(receipt.read_text())["entries"]}
    expected = {"pub-page": ("eligible", "published_pages"), "pub-repo": ("eligible", "published_repositories"), "pub-audio": ("eligible", "published_audio"), "orphan-audio": ("eligible", "published_audio"), "keep-unique": ("held", "task_deliverable"), "keep-mixed": ("held", "task_deliverable"), "keep-unmerged": ("held", "task_deliverable"), "keep-remote": ("held", "task_deliverable"), "keep-pr": ("held", "open_pr"), "keep-batch": ("held", "batch_state_hold"), "keep-corrupt": ("held", "artifact_proof_failed")}
    assert {k: rows[f"{k}.artifacts"] for k in expected} == expected and all(p.is_dir() for p in (*reclaimed, *preserved))
    real_apply = task_log_retention._apply_family
    def mutate_toctou(entries, records, fds, **kwargs):
        if any(e.name == "keep-toctou.artifacts" and e.state == "eligible" for e in entries):
            write(tasks / "keep-toctou.artifacts/site/dist/new-unique.md", b"late write\n")
        return real_apply(entries, records, fds, **kwargs)
    with monkeypatch.context() as mp:
        mp.setattr(task_log_retention, "_apply_family", mutate_toctou)
        assert task_log_retention.main(["--apply"]) == 1
    applied = _summary(capsys)
    assert applied["deleted_entries"] == "4" and _held(applied)["unlink_refused"] == 1
    assert not any(p.exists() for p in reclaimed) and all(p.is_dir() for p in preserved)
    assert (tasks / "keep-toctou.artifacts/site/dist/new-unique.md").read_text() == "late write\n"
    assert task_log_retention.main(["--apply"]) == 0
    repeat = _summary(capsys)
    assert repeat["deleted_entries"] == "0" and repeat["eligible_entries"] == "0" and repeat["errors"] == "0"
    assert (tasks / "keep-unique.artifacts/dist/report.md").read_text() == "only copy\n" and (tasks / "keep-mixed.artifacts/notes.md").read_text() == "unpublished\n"


def test_settlement_prunes_only_unreferenced_test_trees_after_provider_exit(tmp_path, monkeypatch):
    tasks, _, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "owner", old=now, launch_mode="scope", mode="read-only")
    record = json.loads((tasks / "owner.json").read_bytes())
    folder = tasks / "owner.artifacts"
    for path in ("tmp/node_modules", "keep/node_modules", "shared/__pycache__"):
        (folder / path).mkdir(parents=True)
        (folder / path / "proof").write_bytes(b"abc")
    (tasks / "owner.result").write_text(json.dumps({"evidence": "See\nkeep/node_modules/proof"}))
    _write_record(tasks, "reader", old=now, status="running",
                  options={"input": str(folder / "shared/__pycache__/proof")})
    monkeypatch.setattr(worker, "_stop_task_services", lambda rec: None)
    monkeypatch.setattr(worker, "_reap_worktree", lambda rec, **kw: rec.update(worktree_disposition="absent"))
    monkeypatch.setattr(worker, "_settle_task_scratch", lambda rec, **kw: None)
    for status, live in (("running", False), ("done", True), ("done", None), ("done", False)):
        record["status"] = status
        monkeypatch.setattr(worker, "_provider_alive", lambda rec, live=live: live)
        worker._reap_settled(record)
        assert (folder / "tmp/node_modules").exists() == (status == "running" or live is not False)
        assert (folder / "keep/node_modules/proof").read_bytes() == b"abc"
        assert (folder / "shared/__pycache__/proof").read_bytes() == b"abc"
    assert record["test_artifacts"] == {"folders": 1, "bytes": 3}


def test_backfill_counts_exact_roots_without_following_links_or_touching_live_history(tmp_path, monkeypatch, capsys):
    tasks, archive, _, _, now, old = _setup_store(tmp_path, monkeypatch, live_providers={"alive"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data").write_bytes(b"untouched")
    for task in ("running", "alive", "retry", "missing", "held", "stale"):
        _write_record(tasks, task, old=old, status="running" if task == "running" else "done",
                      launch_mode="scope", worktree_retention_hold=task == "held",
                      result_sha256="b" * 64 if task in {"missing", "stale"} else None)
        (tasks / f"{task}.artifacts/site-packages").mkdir(parents=True)
    (tasks / "stale.result").write_text("wrong answer")
    _write_record(archive, "retry", old=old, finished_at=None)
    _write_record(archive, "ok", old=now - timedelta(hours=1))
    (archive / "ok.result").write_text("See ok.artifacts/deliver/node_modules")
    root = tasks / "ok.artifacts"
    doomed = ("site-packages", "a/node_modules", "a/__pycache__", "tool", "pytest-of-user_1")
    keep = ("deliver/node_modules", "venv", ".venv", "site-packages-old", "pytest-of-", "node_modules.txt")
    for path in (*doomed, *keep):
        (root / path).mkdir(parents=True)
        (root / path / "file").write_bytes(b"xx")
    (root / "tool/pyvenv.cfg").touch()
    (root / "tool/site-packages").mkdir()
    (root / "tool/link").symlink_to(outside)
    (root / "b").mkdir()
    (root / "b/node_modules").symlink_to(outside)
    (root / "venv/pyvenv.cfg").symlink_to(outside / "data")
    (root / "proof.whl").touch()
    _seed_stats(tasks)
    before = (archive / "ok.json").read_bytes()
    size = 10 + 2 * len(os.fsencode(outside))
    assert task_log_retention.main(["--summary"]) == 0
    preview = _summary(capsys)
    assert (archive / "ok.json").read_bytes() == before and (root / "tool").exists()
    assert task_log_retention.main(["--apply"]) == 0
    applied = _summary(capsys)
    assert not any((root / path).exists() for path in doomed)
    assert not (root / "b/node_modules").is_symlink() and (outside / "data").read_bytes() == b"untouched"
    assert (root / "proof.whl").is_file() and all((root / path / "file").read_bytes() == b"xx" for path in keep)
    assert all((tasks / f"{task}.artifacts/site-packages").exists()
               for task in ("running", "alive", "retry", "missing", "held", "stale"))
    for summary in (preview, applied):
        assert summary["test_folders"] == "6" and int(summary["test_bytes"]) == size
        assert summary["test_by_kind"] == "__pycache__:1,node_modules:2,pytest:1,site-packages:1,virtualenv:1"
        assert summary["test_deferred_by_reason"] == "answer_invalid:1,answer_missing:1"
    assert json.loads((archive / "ok.json").read_bytes())["test_artifacts"] == {"folders": 6, "bytes": size}
    assert task_log_retention.main(["--apply"]) == 0
    assert _summary(capsys)["test_folders"] == "0"


def test_artifact_preview_excludes_handoffs_and_unsettled_retries_from_private_totals(tmp_path, monkeypatch, capsys):
    tasks, _, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "reader", old=now, status="running", options={"input": "See\nshared.artifacts/run/node_modules"})
    (tasks / "reader.prompt").write_text("Inspect handoff.artifacts/run/node_modules/notes")
    for task in ("handoff", "shared", "quoted", "retry", "free"):
        _write_record(tasks, task, old=now - timedelta(minutes=5),
                      worktree_disposition_reason="borrowed_by_live_task" if task == "retry" else "clean")
        root = tasks / f"{task}.artifacts/run/node_modules"
        root.mkdir(parents=True)
        (root / "notes").write_bytes(b"keep")
    (tasks / "quoted.result").write_text(json.dumps({"evidence": ["See\trun."]}))
    _seed_stats(tasks)
    receipt = tmp_path / "receipt"
    assert task_log_retention.main(["--receipt", str(receipt), "--code-sha", "d" * 40]) == 0
    assert _summary(capsys)["test_folders"] == "1"
    details = json.loads(receipt.read_bytes())["test_artifacts"]
    assert details["bytes_by_kind"] == {"node_modules": 4}
    assert details["largest"] == [["free", 4]]
    assert details["deferred_by_reason"] == {"worktree_pending": 1}
    assert task_log_retention.main(["--apply"]) == 0
    assert not (tasks / "free.artifacts/run/node_modules").exists()
    assert all((tasks / f"{task}.artifacts/run/node_modules/notes").is_file() for task in ("handoff", "shared", "quoted", "retry"))


def test_stale_settlement_cannot_clean_a_reused_artifact_root(tmp_path, monkeypatch):
    tasks, archive, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "owner", old=now, launch_mode="scope", worktree_disposition="absent")
    record = json.loads((tasks / "owner.json").read_bytes())
    proof = tasks / "owner.artifacts/node_modules/proof"
    proof.parent.mkdir(parents=True)
    proof.write_bytes(b"old")
    _write_record(archive, "owner", old=old, run_nonce="b" * 32)
    (archive / "owner.result").write_text("See owner.artifacts/node_modules/proof")
    worker._settle_test_artifacts(record)
    assert proof.read_bytes() == b"old"
    (archive / "owner.json").unlink()
    _write_record(tasks, "owner", old=now, status="running", run_nonce="c" * 32)
    worker._settle_test_artifacts(record)
    assert proof.read_bytes() == b"old"


def test_settlement_defers_if_receipt_would_exceed_record_budget(tmp_path, monkeypatch):
    tasks, _, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "owner", old=now, launch_mode="scope", worktree_disposition="absent")
    record = json.loads((tasks / "owner.json").read_bytes())
    proof = tasks / "owner.artifacts/node_modules/proof"
    proof.parent.mkdir(parents=True)
    proof.write_bytes(b"keep")
    limit = len(worker.store.bounded_record_json(record, trailing_newline=True).encode())
    monkeypatch.setenv("LU_TASK_RECORD_MAX_BYTES", str(limit))
    worker._settle_test_artifacts(record)
    assert proof.is_file() and "test_artifacts" not in record


def test_backfill_does_not_repeat_pacing_or_publish_duplicate_stats(tmp_path, monkeypatch):
    tasks, archive, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    for root, name in ((tasks, "hot"), (archive, "cold")):
        _write_record(root, name, old=now - timedelta(hours=1),
                      admission={"pacing": {"tracked": True, "pool": "fixture"}})
        (root / f"{name}.artifacts/site-packages").mkdir(parents=True)
    _seed_stats(tasks)
    rows = model_stats_rows.rows_path(tasks.parent)
    before = rows.read_bytes()
    assert task_log_retention.main(["--apply"]) == 0
    for root, name in ((tasks, "hot"), (archive, "cold")):
        record = json.loads((root / f"{name}.json").read_bytes())
        assert record["test_artifacts"] == {"folders": 1, "bytes": 0}
    assert (list(tasks.rglob("allowance-pacing.v1*")), rows.read_bytes() == before) == ([], True)


def _future_backup_clock() -> tuple[datetime, datetime]:
    """Wednesday sweep and its Sunday snapshot, both after current kernel ctime."""
    base = max(datetime.now(UTC) + timedelta(days=30), datetime(2027, 1, 13, tzinfo=UTC))
    as_of = (base + timedelta(days=(2 - base.weekday()) % 7)).replace(hour=10, minute=0, second=0, microsecond=0)
    return as_of, (as_of - timedelta(days=3)).replace(hour=0, minute=45)


def _freeze_retention_now(monkeypatch: pytest.MonkeyPatch, target: datetime) -> None:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return target if tz is None else target.astimezone(tz)

    monkeypatch.setattr(task_log_retention, "datetime", _FrozenDatetime)


def _folder_manifest_entry(folder: Path, **overrides: object) -> dict[str, object]:
    from lu_machinery.common.task_scratch import fd_mount_id
    from lu_machinery.fleet import regenerable_output as ro

    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        mount = fd_mount_id(fd)
        assert mount is not None
        digest = ro.dir_tree_digest(fd, device=os.fstat(fd).st_dev, mount_id=mount)
    finally:
        os.close(fd)
    return {"files": digest.files, "bytes": digest.total_bytes, "sha256": digest.sha256, **overrides}


def _write_backup_manifest(
    path: Path,
    tasks_root: Path,
    folders: dict[str, dict[str, object]],
    *,
    top_snap: datetime,
    keep_weekly: int = 7,
    **overrides: object,
) -> Path:
    """Mirror do_task_results from infra #2699, including its single shared snapshot."""
    citation = {
        "snapshot": "a" * 64, "snapshot_started": top_snap.isoformat(), "weekly": True,
        "kept_until": (top_snap.date() + timedelta(weeks=keep_weekly - 1)).isoformat(),
    }
    payload: dict[str, object] = {
        **citation,
        "schema": "lu.offsite_backup.task_results.v1",
        "run": top_snap.strftime("%Y%m%dT%H%M%SZ"),
        "complete": True,
        "status": "COMPLETE",
        "generated_at": (top_snap + timedelta(days=1, hours=2)).isoformat(),
        "host": "fixture",
        "tasks_root": str(tasks_root),
        "retention_policy": {"keep_daily": 7, "keep_weekly": keep_weekly, "prune_weekday": 6},
        "digest_format": "lu.dir_tree_sha256.v1",
        "excluded_entries_recorded": False,
        "excluded_entries_note": (
            "Backup-excluded entries are not recorded in this list; only the directory tree digest decides."
        ),
        "folders_total": len(folders),
        "folders_listed": len(folders),
        "folders_pending": 0,
        "incomplete_reason": None,
        "folders": {key: {**citation, **entry} for key, entry in folders.items()},
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_worker_family(
    tasks: Path,
    task_id: str,
    finished: datetime,
    files: dict[str, bytes],
    *,
    archive_artifacts: bool = False,
    **record_extra: object,
) -> tuple[Path, Path]:
    record_fields: dict[str, object] = {"mode": "workspace-write", "rules_seat": "worker"}
    record_fields.update(record_extra)
    _write_record(tasks, task_id, old=finished, **record_fields)
    (tasks / f"{task_id}.prompt").write_text("worker prompt", encoding="utf-8")
    reply = tasks / f"{task_id}.result"
    reply.write_text("worker result\n", encoding="utf-8")
    art_root = (tasks / "archive" if archive_artifacts else tasks) / f"{task_id}.artifacts"
    art_root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = art_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return tasks / f"{task_id}.json", art_root


def test_weekly_writer_dry_run_checks_snapshot_age_and_full_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A missing exclusions array must neither block a match nor excuse local differences."""
    tasks, *_ = _setup_store(tmp_path, monkeypatch)
    _, snap = _future_backup_clock()
    # Writer digest for the report.md from infra #2699, independent of the local implementation.
    row = {"files": 1, "bytes": 5, "sha256": "080b4f527858a7ef6764e15e3b965178f7bea9c4f501ea089f7a3d19bebe53ca"}
    folders = {}
    for name, patch in (
        ("alpha", {}), ("changed", {}), ("extra", {}), ("count", {"files": 2}), ("size", {"bytes": 6}),
        ("other", {"snapshot": "b" * 64}), ("other-time", {"snapshot_started": (snap - timedelta(seconds=1)).isoformat()}),
        ("bad-exclusions", {"excluded": None}), ("excluded", {"excluded": [{"path": "report.md"}]}),
    ):
        files = {"report.md": b"# no\n" if name == "changed" else b"# ok\n"}
        if name == "extra":
            files["omitted.txt"] = b"extra"
        _write_worker_family(tasks, name, snap - timedelta(days=40), files)
        folders[f"{name}.artifacts"] = {**row, **patch}
    _seed_stats(tasks)
    manifest = _write_backup_manifest(tmp_path / "manifest.json", tasks, folders, top_snap=snap)
    # Day zero of publication, then exact age of the snapshot, irrespective of generation time.
    for age in (timedelta(days=1, hours=2), timedelta(days=8), timedelta(days=8, seconds=1), timedelta(days=9)):
        _freeze_retention_now(monkeypatch, snap + age)
        receipt = tmp_path / f"day-{age.days}-{age.seconds}.json"
        stale = age > timedelta(days=8)
        assert task_log_retention.main([
            "--expire-backed-up-artifacts", "--backup-manifest", str(manifest),
            "--receipt", str(receipt), "--code-sha", "a" * 40,
        ]) == int(stale)
        _summary(capsys)
        result = json.loads(receipt.read_text())["backup_artifacts"]
        assert result["eligible_folders"] == (0 if stale else 1)
        assert result["eligible_logical_bytes"] == (0 if stale else 5)
        assert result["released_folders"] == 0
        assert result["artifacts_held_by_reason"] == ({"backup_manifest_stale": 9} if stale else {
            "backup_digest_mismatch": 4, "backup_entry_invalid": 3, "backup_has_excluded_files": 1,
        })
        assert all((tasks / key / "report.md").exists() for key in folders)


def test_weekly_writer_requires_consistent_retention_and_exclusion_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A forged horizon or incomplete weekly evidence must never unlock a matching folder."""
    tasks, *_ = _setup_store(tmp_path, monkeypatch)
    as_of, snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    _, art = _write_worker_family(tasks, "alpha", snap - timedelta(days=40), {"report.md": b"# ok\n"})
    _seed_stats(tasks)
    path = _write_backup_manifest(tmp_path / "manifest.json", tasks, {art.name: _folder_manifest_entry(art)}, top_snap=snap)
    original = path.read_text()

    def eligible(each: dict, top: dict, entry: dict) -> int:
        data = json.loads(original)
        row = data["folders"][art.name]
        for target, changes in ((data, top), (row, entry)):
            for key, value in (each | changes).items():
                if value is ...:
                    target.pop(key)
                else:
                    target[key] = value
        path.write_text(json.dumps(data))
        task_log_retention.main(["--expire-backed-up-artifacts", "--backup-manifest", str(path)])
        return int(_summary(capsys)["backup_eligible_folders"])

    assert eligible({"kept_until": ...}, {}, {}) == 1
    assert eligible({}, {"excluded_entries_recorded": ...}, {"excluded": []}) == 1
    for date in (None, "bad", snap.date().isoformat(), (snap.date() + timedelta(days=43)).isoformat()):
        assert eligible({"kept_until": date}, {}, {}) == 0
    assert eligible({"kept_until": (as_of.date() + timedelta(days=27)).isoformat()}, {}, {}) == 0
    assert eligible({"kept_until": (as_of.date() + timedelta(days=28)).isoformat()}, {}, {}) == 1
    shorter = (snap.date() + timedelta(days=40)).isoformat()
    assert eligible({"kept_until": shorter}, {}, {}) == 1
    for value in (shorter, ...):
        assert eligible({}, {"kept_until": value}, {}) == 0
        assert eligible({}, {}, {"kept_until": value}) == 0
    assert eligible({}, {"weekly": False}, {"excluded": []}) == 0
    assert eligible({}, {"excluded_entries_recorded": True}, {}) == 0
    for key in ("weekly", "excluded_entries_recorded"):
        for value in (..., 0, None):
            assert eligible({}, {key: value}, {}) == 0
    for daily, weekly in ((7, 6), (44, 7), (7, 10**20)):
        policy = {"keep_daily": daily, "keep_weekly": weekly, "prune_weekday": 6}
        assert eligible({"kept_until": ...}, {"retention_policy": policy}, {}) == 0


def test_backup_rule_switch_off_behaves_identically_to_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """AC-03: with the switch off, backed-up folders stay task_deliverable and existing expiry/records behave unchanged."""
    tasks, _, logs, _, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    old = as_of - timedelta(days=40)
    rec, art = _write_worker_family(tasks, "w-off", old, {"report.md": b"unpublished\n"})
    _write_log(logs, "w-off.stdout.log", 12, mtime=old)
    _seed_stats(tasks)
    manifest = _write_backup_manifest(
        tmp_path / "manifest.json",
        tasks,
        {"w-off.artifacts": _folder_manifest_entry(art)},
        top_snap=sunday_snap,
    )
    del_log = tmp_path / "deletions.jsonl"
    monkeypatch.setenv("LU_TASK_RESULTS_BACKUP_MANIFEST", str(manifest))
    monkeypatch.setenv("LU_TASK_RESULTS_BACKUP_DELETION_LOG", str(del_log))
    monkeypatch.delenv("LU_TASK_RETENTION_BACKUP_ARTIFACTS", raising=False)

    # Report mode with switch off emits no backup fields and leaves folder held as task_deliverable.
    assert task_log_retention.main([]) == 0
    rep = _summary(capsys)
    assert "backup_manifest" not in rep
    assert _held(rep).get("task_deliverable") == 1

    # Apply mode with switch off leaves .artifacts intact and expires the 40d record as today.
    assert task_log_retention.main(["--apply"]) == 0
    app = _summary(capsys)
    assert "backup_manifest" not in app
    assert art.is_dir() and (art / "report.md").read_bytes() == b"unpublished\n"
    assert not rec.exists()
    assert not del_log.exists()

    # Scheduled mode refuses invalid env value or explicit --expire-backed-up-artifacts flag.
    monkeypatch.setenv("LU_TASK_RETENTION_HOUR_UTC", str(as_of.hour))
    monkeypatch.setenv("LU_TASK_RETENTION_APPLY", "1")
    monkeypatch.setenv("LU_TASK_RETENTION_BACKUP_ARTIFACTS", "yes")
    assert task_log_retention.main(["--scheduled"]) == 1
    assert _summary(capsys)["withheld_source"] == "settings"
    monkeypatch.setenv("LU_TASK_RETENTION_BACKUP_ARTIFACTS", "0")
    assert task_log_retention.main(["--scheduled", "--expire-backed-up-artifacts"]) == 1
    assert _summary(capsys)["withheld_source"] == "settings"


def test_backup_rule_releases_verified_worker_and_logs_before_after_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Conditions 1, 5, 6, 10, 11, 12, 16: verified weekly backed-up worker results leave, log before+released, and repeat cleanly."""
    tasks, _, _, _, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    old = as_of - timedelta(days=10)
    rec_hot, art_hot = _write_worker_family(tasks, "w-hot", old, {"out/report.md": b"worker output\n"})
    rec_arch, art_arch = _write_worker_family(
        tasks, "w-arch", old, {"notes.txt": b"archived output\n"}, archive_artifacts=True, mode="read-only",
    )
    # Legacy worker record without rules_seat field still qualifies when mode is worker and no lead signs exist.
    legacy = json.loads(rec_arch.read_text(encoding="utf-8"))
    legacy.pop("rules_seat", None)
    rec_arch.write_text(json.dumps(legacy), encoding="utf-8")
    _seed_stats(tasks)

    manifest = _write_backup_manifest(
        tmp_path / "manifest.json",
        tasks,
        {
            "w-hot.artifacts": _folder_manifest_entry(art_hot),
            "archive/w-arch.artifacts": _folder_manifest_entry(art_arch),
        },
        top_snap=sunday_snap,
    )
    del_log = tmp_path / "deletions.jsonl"
    receipt = tmp_path / "dry-run-receipt.json"

    # Dry run (AC-02 shape): reports eligible folders/bytes without deleting or writing deletion log.
    assert task_log_retention.main([
        "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
        "--receipt", str(receipt),
        "--code-sha", "a" * 40,
    ]) == 0
    dry = _summary(capsys)
    assert dry["backup_manifest"] == "ok"
    assert dry["backup_eligible_folders"] == "2"
    assert int(dry["backup_eligible_bytes"]) > 0
    assert dry["backup_released_folders"] == "0"
    assert "w-hot" not in repr(dry) and "w-arch" not in repr(dry)
    assert art_hot.is_dir() and art_arch.is_dir() and not del_log.exists()
    receipt_data = json.loads(receipt.read_text(encoding="utf-8"))
    assert receipt_data["backup_artifacts"]["eligible_folders"] == 2
    assert receipt_data["backup_artifacts"]["eligible_logical_bytes"] == len(b"worker output\n") + len(b"archived output\n")

    # Apply releases both folders, keeps <30d records, and appends before + released 0600 JSONL lines.
    assert task_log_retention.main([
        "--apply",
        "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
    ]) == 0
    applied = _summary(capsys)
    assert applied["errors"] == "0"
    assert applied["backup_released_folders"] == "2"
    assert applied["backup_released_bytes"] == str(len(b"worker output\n") + len(b"archived output\n"))
    assert not art_hot.exists() and not art_arch.exists()
    assert rec_hot.is_file() and rec_arch.is_file()
    assert stat.S_IMODE(del_log.stat().st_mode) == 0o600
    rows = [json.loads(line) for line in del_log.read_text(encoding="utf-8").splitlines()]
    assert [(r["task"], r["event"], r["snapshot"], r["files"], r["size"]) for r in rows] == [
        ("w-arch", "before", "a" * 64, 1, len(b"archived output\n")),
        ("w-arch", "released", "a" * 64, 1, len(b"archived output\n")),
        ("w-hot", "before", "a" * 64, 1, len(b"worker output\n")),
        ("w-hot", "released", "a" * 64, 1, len(b"worker output\n")),
    ]
    assert all(r["time"] and r["sha256"] for r in rows)

    # Second run is idempotent: nothing more deleted or logged.
    assert task_log_retention.main([
        "--apply",
        "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
    ]) == 0
    again = _summary(capsys)
    assert again["backup_released_folders"] == "0" and again["errors"] == "0"
    assert len(del_log.read_text(encoding="utf-8").splitlines()) == 4


def test_backup_rule_holds_every_manifest_and_snapshot_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Conditions 1, 5, 6, 7, 11, 12 & AC-01: every bad manifest or bad folder proof keeps folder + record with explicit reason."""
    tasks, _, _, _, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    old = as_of - timedelta(days=40)

    # 1. Bad manifest cases: missing, unreadable, incomplete, stale (>8d), wrong root.
    rec_m, art_m = _write_worker_family(tasks, "manifest-check", old, {"a.txt": b"keep me\n"})
    _seed_stats(tasks)
    valid_entry = _folder_manifest_entry(art_m)

    bad_manifests = [
        ("backup_manifest_missing", tmp_path / "does-not-exist.json"),
        ("backup_manifest_unreadable", tmp_path / "corrupt.json"),
        ("backup_manifest_incomplete", _write_backup_manifest(
            tmp_path / "incomplete.json", tasks, {"manifest-check.artifacts": valid_entry},
            top_snap=sunday_snap, complete=False, status="INCOMPLETE", folders_pending=1, incomplete_reason="time-budget-exceeded",
        )),
        ("backup_manifest_stale", _write_backup_manifest(
            tmp_path / "stale.json", tasks, {"manifest-check.artifacts": valid_entry},
            top_snap=sunday_snap - timedelta(days=7),
        )),
        ("backup_manifest_wrong_root", _write_backup_manifest(
            tmp_path / "wrong-root.json", tmp_path / "other_tasks", {"manifest-check.artifacts": valid_entry},
            top_snap=sunday_snap,
        )),
    ]
    (tmp_path / "corrupt.json").write_text("{not-json", encoding="utf-8")
    for expected_reason, mpath in bad_manifests:
        rc = task_log_retention.main(["--apply", "--expire-backed-up-artifacts", "--backup-manifest", str(mpath)])
        out = _summary(capsys)
        assert rc == 1 and out["backup_manifest"] == expected_reason
        assert _held(out).get(expected_reason) == 1
        assert _held(out).get("results_folder_present") == 1
        assert art_m.is_dir() and rec_m.is_file()

    # 2. An eight-day-old snapshot can predate an otherwise eligible (>7d) task.
    as_of = sunday_snap + timedelta(days=8)
    _freeze_retention_now(monkeypatch, as_of)
    cases: dict[str, tuple[Path, Path]] = {}
    for name in (
        "absent", "malformed", "excluded", "not-weekly", "date-conflict",
        "predates-end", "predates-change", "same-size-diff", "symlink-inside",
    ):
        finished = sunday_snap + timedelta(hours=1) if name == "predates-end" else old
        cases[name] = _write_worker_family(tasks, name, finished, {"payload.txt": b"abcdef"})
    # Make predates-change file mtime newer than sunday_snap.
    future_file = cases["predates-change"][1] / "payload.txt"
    after_snap_ts = (sunday_snap + timedelta(hours=1)).timestamp()
    os.utime(future_file, (after_snap_ts, after_snap_ts))
    # Add symlink inside symlink-inside.artifacts.
    (cases["symlink-inside"][1] / "escape").symlink_to(tasks / "absent.json")
    _seed_stats(tasks)

    folders_map: dict[str, dict[str, object]] = {
        "malformed.artifacts": {"snapshot": "bad"},
        "excluded.artifacts": _folder_manifest_entry(
            cases["excluded"][1],
            excluded=[{"path": "secret.env", "reason": "credential-excluded"}],
        ),
        "not-weekly.artifacts": _folder_manifest_entry(cases["not-weekly"][1], weekly=False),
        "date-conflict.artifacts": _folder_manifest_entry(
            cases["date-conflict"][1],
            kept_until=(as_of + timedelta(days=27)).date().isoformat(),
        ),
        "predates-end.artifacts": _folder_manifest_entry(cases["predates-end"][1]),
        "predates-change.artifacts": _folder_manifest_entry(cases["predates-change"][1]),
        "same-size-diff.artifacts": _folder_manifest_entry(cases["same-size-diff"][1]),
    }
    # Rewrite same-size-diff with identical byte length (6 bytes) and restored mtime AFTER hashing manifest.
    same_path = cases["same-size-diff"][1] / "payload.txt"
    orig_stat = same_path.stat()
    same_path.write_bytes(b"ABCDEF")
    os.utime(same_path, (orig_stat.st_atime, orig_stat.st_mtime))
    manifest_ok = _write_backup_manifest(
        tmp_path / "manifest-per-folder.json", tasks, folders_map,
        top_snap=sunday_snap,
    )
    receipt = tmp_path / "per-folder-receipt.json"
    assert task_log_retention.main([
        "--expire-backed-up-artifacts", "--backup-manifest", str(manifest_ok),
        "--receipt", str(receipt), "--code-sha", "b" * 40,
    ]) == 0
    _summary(capsys)
    rows = {r["path"]: (r["state"], r["reason"]) for r in json.loads(receipt.read_text(encoding="utf-8"))["entries"]}
    assert rows["absent.artifacts"] == ("held", "backup_folder_missing")
    assert rows["malformed.artifacts"] == ("held", "backup_entry_invalid")
    assert rows["excluded.artifacts"] == ("held", "backup_has_excluded_files")
    assert rows["not-weekly.artifacts"] == ("held", "backup_not_weekly")
    assert rows["date-conflict.artifacts"] == ("held", "backup_entry_invalid")
    assert rows["predates-end.artifacts"] == ("held", "backup_predates_task_end")
    assert rows["predates-change.artifacts"] == ("held", "backup_predates_file_change")
    assert rows["same-size-diff.artifacts"] == ("held", "backup_digest_mismatch")
    assert rows["symlink-inside.artifacts"] == ("held", "artifact_proof_failed")
    assert rows["predates-end.json"] == ("held", "anchor_too_recent")
    # Every held folder keeps its 40d task record (Condition 14).
    for name in cases.keys() - {"predates-end"}:
        assert rows[f"{name}.json"] == ("held", "results_folder_present")

    # Also test keep_weekly=4 (21 days < 28) fails even if manifest falsely claims a far-future kept_until.
    rec_w4, art_w4 = _write_worker_family(tasks, "w4-policy", old, {"f.txt": b"x"})
    _seed_stats(tasks)
    manifest_w4 = _write_backup_manifest(
        tmp_path / "manifest-w4.json",
        tasks,
        {"w4-policy.artifacts": _folder_manifest_entry(
            art_w4, kept_until=(sunday_snap.date() + timedelta(days=42)).isoformat(),
        )},
        top_snap=sunday_snap,
        keep_weekly=4, kept_until=(sunday_snap.date() + timedelta(days=42)).isoformat(),
    )
    assert task_log_retention.main(["--apply", "--expire-backed-up-artifacts", "--backup-manifest", str(manifest_w4)]) == 0
    out_w4 = _summary(capsys)
    assert _held(out_w4).get("backup_fetchback_too_short") == 1
    assert art_w4.is_dir() and rec_w4.is_file()


def test_backup_rule_tracker_link_vs_mention_and_living_handoffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Conditions 8, 13, 14: tracker link holds results, mere mention holds only record/order/answer/log, living task ref & unreadable handoff hold results."""
    tasks, _, logs, _, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    old = as_of - timedelta(days=40)

    # Set up real _tracker_snapshot() separation test using _TrackerConnection.
    conn = _TrackerConnection()
    orig_exec = conn.execute

    def execute(query: str, params: tuple = ()) -> _TrackerConnection:
        res = orig_exec(query, params)
        if "SELECT statement" in query:
            conn.rows = [{"statement": "Mentioned mentioned-task in prose.", "source_ref": None, "done_when": None}]
        elif "SELECT l.ref" in query:
            conn.rows = [{"ref": "linked-task"}]
        elif "SELECT e.claim" in query:
            conn.rows = [{"claim": None, "command": None, "excerpt": "Evidence cites mentioned-task too."}]
        return res

    monkeypatch.setattr(conn, "execute", execute)
    monkeypatch.setattr(driver_tracker, "connect", lambda: conn)
    monkeypatch.setattr(task_log_retention, "_tracker_refs", task_log_retention._tracker_snapshot)

    snap = task_log_retention._tracker_snapshot()
    assert snap.links == frozenset({"linked-task"})
    assert "mentioned-task" in snap.mentions and "linked-task" not in snap.mentions

    # Create backed-up families for linked, mentioned, prompt-ref, record-ref, settled-ref.
    fams: dict[str, tuple[Path, Path]] = {}
    for tid in ("linked-task", "mentioned-task", "prompt-ref", "record-ref", "settled-ref"):
        fams[tid] = _write_worker_family(tasks, tid, old, {"out.txt": f"data-{tid}".encode()})
        _write_log(logs, f"{tid}.stdout.log", 20, mtime=old)

    # Living task naming prompt-ref.artifacts in its order (.prompt) and record-ref.artifacts in its record (.json).
    _write_record(
        tasks, "living-reader", old=as_of, status="running", mode="workspace-write", rules_seat="worker",
        options={"input": "Read record-ref.artifacts/out.txt"},
    )
    (tasks / "living-reader.prompt").write_text("Please inspect prompt-ref.artifacts before continuing.\n", encoding="utf-8")

    # Settled task naming settled-ref.artifacts in its old prompt does NOT hold settled-ref.artifacts.
    _write_record(tasks, "old-reader", old=old, status="done", mode="workspace-write", rules_seat="worker")
    (tasks / "old-reader.prompt").write_text("Used settled-ref.artifacts/out.txt earlier.\n", encoding="utf-8")
    _seed_stats(tasks)

    manifest = _write_backup_manifest(
        tmp_path / "manifest.json",
        tasks,
        {
            f"{tid}.artifacts": _folder_manifest_entry(art)
            for tid, (_, art) in fams.items()
        },
        top_snap=sunday_snap,
    )
    del_log = tmp_path / "del.jsonl"

    assert task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
    ]) == 0
    _summary(capsys)

    # linked-task: everything stays.
    assert fams["linked-task"][1].is_dir() and fams["linked-task"][0].is_file()
    # mentioned-task: results folder leaves, but record, order (.prompt), answer (.result), and log ALL stay!
    assert not fams["mentioned-task"][1].exists()
    assert (tasks / "mentioned-task.json").is_file()
    assert (tasks / "mentioned-task.prompt").is_file()
    assert (tasks / "mentioned-task.result").is_file()
    assert (logs / "mentioned-task.stdout.log").is_file()
    # prompt-ref and record-ref: held by living-reader.
    assert fams["prompt-ref"][1].is_dir() and fams["record-ref"][1].is_dir()
    # settled-ref: released cleanly.
    assert not fams["settled-ref"][1].exists()

    # Unreadable handoff (.prompt symlink in hot dir) holds backed-up folders as handoff_unreadable.
    rec_h, art_h = _write_worker_family(tasks, "after-handoff", old, {"x.txt": b"hold"})
    (tasks / "broken-handoff.prompt").symlink_to(tmp_path / "missing-target")
    _seed_stats(tasks)
    manifest2 = _write_backup_manifest(
        tmp_path / "manifest2.json",
        tasks,
        {"after-handoff.artifacts": _folder_manifest_entry(art_h)},
        top_snap=sunday_snap,
    )
    assert task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts", "--backup-manifest", str(manifest2),
    ]) == 0
    out2 = _summary(capsys)
    assert _held(out2).get("handoff_unreadable") == 3
    assert art_h.is_dir() and rec_h.is_file()


def test_backup_rule_record_missing_reused_id_lead_six_months_and_record_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Conditions 9 & 14: missing record, reused task name, lead 183-day floor by record (never name), and record staying >= results."""
    tasks, archive, _, _, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    old_worker = as_of - timedelta(days=10)
    lead_182 = as_of - timedelta(days=182)
    lead_184 = as_of - timedelta(days=184)

    # 1. Missing record (orphan .artifacts).
    orphan_art = tasks / "orphan-no-rec.artifacts"
    orphan_art.mkdir()
    (orphan_art / "file.txt").write_bytes(b"orphan")
    os.utime(orphan_art / "file.txt", (old_worker.timestamp(), old_worker.timestamp()))
    os.utime(orphan_art, (old_worker.timestamp(), old_worker.timestamp()))

    # 2. Task named like a lead ("turn-debt-lead99") whose RECORD proves worker -> leaves at 10d!
    rec_named_lead, art_named_lead = _write_worker_family(tasks, "turn-debt-lead99", old_worker, {"ok.txt": b"worker"})

    # 3. Task named like a worker whose RECORD has lead signs -> stays at 182d (and keeps its 182d record!).
    lead_variants = [
        ("worker-mode-orch", {"mode": "orchestrator", "rules_seat": "coordinator"}),
        ("worker-missing-mode", {"mode": None}),
        ("worker-orch-key", {"mode": "workspace-write", "orchestrator": {"stream": "epic:3198"}}),
        ("worker-driver-role", {"mode": "read-only", "research_role": "driver"}),
        ("worker-handoff-rcpt", {"mode": "workspace-write", store.HANDOFF_RECEIPT_KEY: {"receipt_id": "r1"}}),
        ("worker-stage-link", {"mode": "workspace-write", "stage": "s1"}),
        ("worker-successor", {"mode": "workspace-write", "successor": "next-turn"}),
        ("worker-bad-seat", {"mode": "workspace-write", "rules_seat": "coordinator"}),
    ]
    lead_fams: list[tuple[Path, Path]] = []
    for tid, extra in lead_variants:
        frec, fart = _write_worker_family(tasks, tid, lead_182, {"notes.md": b"lead"}, **extra)
        if extra.get("mode") is None:
            raw = json.loads(frec.read_text(encoding="utf-8"))
            raw.pop("mode", None)
            frec.write_text(json.dumps(raw), encoding="utf-8")
        lead_fams.append((frec, fart))

    # 4. Lead older than 183 days (184d) with valid weekly backup -> leaves along with its record!
    rec_old_lead, art_old_lead = _write_worker_family(
        tasks, "old-lead", lead_184, {"done.md": b"old lead"}, mode="orchestrator", rules_seat="coordinator",
    )

    # 5. Task name used twice: earlier run was a lead, newer run was a worker -> whole family counts as lead (183d)!
    rec_reused_lead, art_reused_lead = _write_worker_family(tasks, "reused-lead", old_worker, {"v2.txt": b"v2"}, run_nonce="b" * 32)
    _write_record(
        archive, "reused-lead", old=lead_182, name="reused-lead.20261101T000000Z.archived.json",
        run_nonce="a" * 32, mode="orchestrator",
    )

    # 6. Task name used twice: earlier run 40d ago, newer run 2d ago -> stays task_too_recent!
    rec_reused_recent, art_reused_recent = _write_worker_family(
        tasks, "reused-recent", as_of - timedelta(days=2), {"v2.txt": b"fresh"}, run_nonce="c" * 32,
    )
    _write_record(
        archive, "reused-recent", old=as_of - timedelta(days=40), name="reused-recent.20261101T000000Z.archived.json",
        run_nonce="a" * 32, mode="workspace-write", rules_seat="worker",
    )
    _seed_stats(tasks)

    all_arts = [
        ("orphan-no-rec.artifacts", orphan_art),
        ("turn-debt-lead99.artifacts", art_named_lead),
        ("old-lead.artifacts", art_old_lead),
        ("reused-lead.artifacts", art_reused_lead),
        ("reused-recent.artifacts", art_reused_recent),
        *[(f"{tid}.artifacts", fart) for (tid, _), (_, fart) in zip(lead_variants, lead_fams, strict=True)],
    ]
    manifest = _write_backup_manifest(
        tmp_path / "manifest.json",
        tasks,
        {
            key: _folder_manifest_entry(art)
            for key, art in all_arts
        },
        top_snap=sunday_snap,
    )
    del_log = tmp_path / "lead-del.jsonl"
    assert task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
    ]) == 0
    out = _summary(capsys)
    assert out["errors"] == "0"
    assert out["backup_released_folders"] == "2"  # turn-debt-lead99 + old-lead
    assert not art_named_lead.exists() and rec_named_lead.is_file()  # 10d < 30d record floor
    assert not art_old_lead.exists() and not rec_old_lead.exists()  # 184d >= 183d and >= 30d
    assert orphan_art.is_dir()
    assert art_reused_lead.is_dir() and rec_reused_lead.is_file()
    assert art_reused_recent.is_dir() and rec_reused_recent.is_file()
    for frec, fart in lead_fams:
        assert fart.is_dir() and frec.is_file()


def test_backup_rule_pre_rule_media_hold_and_release_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Conditions 15 & 16: pre-rule >5 MB media/unknown binary stays until lead release list; post-rule media uses same 7d floor."""
    from lu_machinery.fleet import regenerable_output as ro

    tasks, _, _, hold_list, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    pre_rule = datetime(2026, 12, 30, 23, 59, 59, tzinfo=UTC)
    post_rule_old = datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC)
    post_rule_recent = as_of - timedelta(days=3)

    big_pdf = b"%PDF-1.7\n" + b"0" * 5_000_050
    big_unknown_bin = b"\x00\xff\xfe\x01" + b"\xab" * 5_000_050
    big_plain_text = b"plain utf-8 text\n" * 350_000  # > 5 MB plain text (not media)
    small_pdf = b"%PDF-1.7\n" + b"0" * 100_000

    _, art_pre_pdf = _write_worker_family(tasks, "pre-pdf", pre_rule, {"disguised.dat": big_pdf})
    _, art_pre_bin = _write_worker_family(tasks, "pre-bin", pre_rule, {"opaque.bin": big_unknown_bin})
    _, art_pre_approved = _write_worker_family(tasks, "pre-approved", pre_rule, {"clip.mp4": b"\x00\x00\x00\x18ftypisom" + b"\x00" * 5_000_050})
    _, art_pre_held = _write_worker_family(tasks, "pre-held", pre_rule, {"doc.pdf": big_pdf})
    _, art_pre_text = _write_worker_family(tasks, "pre-text", pre_rule, {"dump.txt": big_plain_text})
    _, art_pre_small = _write_worker_family(tasks, "pre-small", pre_rule, {"tiny.pdf": small_pdf})
    _, art_post_old = _write_worker_family(tasks, "post-old-media", post_rule_old, {"doc.pdf": big_pdf})
    _, art_post_recent = _write_worker_family(tasks, "post-recent-media", post_rule_recent, {"doc.pdf": big_pdf})
    _seed_stats(tasks)

    hold_list.write_text(json.dumps({
        "schema": "batch-state-retention.v1",
        "holds": [{"path": "batch_state/tasks/pre-held.artifacts", "reason": "kept by lead"}],
    }), encoding="utf-8")

    all_arts = {
        "pre-pdf.artifacts": art_pre_pdf,
        "pre-bin.artifacts": art_pre_bin,
        "pre-approved.artifacts": art_pre_approved,
        "pre-held.artifacts": art_pre_held,
        "pre-text.artifacts": art_pre_text,
        "pre-small.artifacts": art_pre_small,
        "post-old-media.artifacts": art_post_old,
        "post-recent-media.artifacts": art_post_recent,
    }
    manifest = _write_backup_manifest(
        tmp_path / "manifest.json",
        tasks,
        {
            key: _folder_manifest_entry(art)
            for key, art in all_arts.items()
        },
        top_snap=sunday_snap,
    )

    # Without a release list: pre-rule >5 MB media & unknown binary stay; pre-rule text/small & post-rule >=7d media leave; post-rule 3d media stays!
    del_log = tmp_path / "media-del.jsonl"
    assert task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
    ]) == 0
    out1 = _summary(capsys)
    assert out1["errors"] == "0"
    assert _held(out1).get("media_lead_approval_required") == 3  # pre-pdf, pre-bin, pre-approved
    assert not art_pre_text.exists() and not art_pre_small.exists() and not art_post_old.exists()
    assert art_pre_pdf.is_dir() and art_pre_bin.is_dir() and art_pre_approved.is_dir()
    assert art_pre_held.is_dir() and art_post_recent.is_dir()

    # Malformed release list fails closed (exit 1) and releases nothing.
    bad_rel = tmp_path / "bad-releases.json"
    bad_rel.write_text('{"schema": "wrong", "releases": []}', encoding="utf-8")
    assert task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
        "--media-release-list", str(bad_rel),
    ]) == 1
    assert _held(_summary(capsys)).get("media_release_list_invalid") == 3
    assert art_pre_approved.is_dir()

    # Explicit release list releases ONLY pre-approved (pre-held stays held by batch_state_hold).
    rel_list = tmp_path / "releases.json"
    rel_list.write_text(json.dumps({
        "schema": ro.MEDIA_RELEASE_LIST_SCHEMA,
        "releases": ["pre-approved", {"task": "pre-held", "approved_by": "lead"}],
    }), encoding="utf-8")
    assert task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
        "--media-release-list", str(rel_list),
    ]) == 0
    assert _summary(capsys)["backup_released_folders"] == "1"
    assert not art_pre_approved.exists()
    assert art_pre_pdf.is_dir() and art_pre_bin.is_dir() and art_pre_held.is_dir()


def test_backup_rule_toctou_stopped_halfway_and_concurrent_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Conditions 10, 12, 14: under-lock same-size mutation refused, crash mid-delete logs before+failed and keeps record, concurrent lock holds."""
    tasks, _, _, _, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    old = as_of - timedelta(days=40)

    rec_mut, art_mut = _write_worker_family(tasks, "mutated-under-lock", old, {"f.txt": b"123456"})
    rec_mid, art_mid = _write_worker_family(tasks, "crash-mid-delete", old, {"f.txt": b"abcdef"})
    rec_busy, art_busy = _write_worker_family(tasks, "concurrent-busy", old, {"f.txt": b"zzzzzz"})
    _seed_stats(tasks)

    manifest = _write_backup_manifest(
        tmp_path / "manifest.json",
        tasks,
        {
            "mutated-under-lock.artifacts": _folder_manifest_entry(art_mut),
            "crash-mid-delete.artifacts": _folder_manifest_entry(art_mid),
            "concurrent-busy.artifacts": _folder_manifest_entry(art_busy),
        },
        top_snap=sunday_snap,
    )
    del_log = tmp_path / "toctou-del.jsonl"

    # 1. Symlinked deletion log refuses before deleting anything.
    sym_log = tmp_path / "sym-del.jsonl"
    sym_log.symlink_to(tmp_path / "target.jsonl")
    assert task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(sym_log),
    ]) == 1
    _summary(capsys)
    assert art_mut.is_dir() and rec_mut.is_file()

    # 2. Mutate file with same size + other content right before _apply_family under lock;
    #    fail _rmtree_fd on crash-mid-delete; hold task_state_lock on concurrent-busy.
    real_apply = task_log_retention._apply_family
    real_rmtree = task_log_retention._rmtree_fd
    art_mid_ino = art_mid.stat().st_ino

    def mutate_before_apply(entries, records, fds, **kwargs):
        if any(e.name == "mutated-under-lock.artifacts" and e.state == "eligible" for e in entries):
            f = art_mut / "f.txt"
            st = f.stat()
            f.write_bytes(b"654321")
            os.utime(f, (st.st_atime, st.st_mtime))
        return real_apply(entries, records, fds, **kwargs)

    def fail_mid_delete(fd, *, device, mount_id):
        if os.fstat(fd).st_ino == art_mid_ino:
            raise OSError("simulated crash mid-delete")
        return real_rmtree(fd, device=device, mount_id=mount_id)

    with monkeypatch.context() as mp, task_state_lock(rec_busy):
        mp.setattr(task_log_retention, "_apply_family", mutate_before_apply)
        mp.setattr(task_log_retention, "_rmtree_fd", fail_mid_delete)
        rc = task_log_retention.main([
            "--apply", "--expire-backed-up-artifacts",
            "--backup-manifest", str(manifest),
            "--backup-deletion-log", str(del_log),
        ])
    out = _summary(capsys)
    assert rc == 1
    assert _held(out).get("unlink_refused") == 2
    assert _held(out).get("task_lock_busy") >= 1
    # Mutated and busy folders + all three 40d records stay intact; crash-mid-delete waits in staging.
    assert art_mut.is_dir() and rec_mut.is_file() and (art_mut / "f.txt").read_bytes() == b"654321"
    staged_mid = list(tasks.glob(".backup-retire.crash-mid-delete.artifacts.*"))
    assert len(staged_mid) == 1 and (staged_mid[0] / "f.txt").read_bytes() == b"abcdef" and rec_mid.is_file()
    assert art_busy.is_dir() and rec_busy.is_file()
    # Deletion log has before + failed ONLY for crash-mid-delete (mutated-under-lock stopped before logging!).
    rows = [json.loads(line) for line in del_log.read_text(encoding="utf-8").splitlines()]
    assert [(r["task"], r["event"]) for r in rows] == [
        ("crash-mid-delete", "before"),
        ("crash-mid-delete", "failed"),
    ]
    # Next apply run reconciles staging (restores crash-mid-delete) and judges it afresh.
    with task_state_lock(rec_busy):
        rc2 = task_log_retention.main([
            "--apply", "--expire-backed-up-artifacts",
            "--backup-manifest", str(manifest),
            "--backup-deletion-log", str(del_log),
        ])
    assert rc2 == 0 and not list(tasks.glob(".backup-retire.*"))
    assert not art_mid.exists() and not rec_mid.exists()
    assert art_mut.is_dir() and rec_mut.is_file() and art_busy.is_dir() and rec_busy.is_file()


def test_backup_rule_r1_findings_post_inventory_handoff_period_and_compacted_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Round-1 regression tests (F1, F2, F4): post-inventory store.create(), sentence-ending period, and compact_file_rows()."""
    tasks, _, _, _, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    old_10d = as_of - timedelta(days=10)

    # F2: sentence-ending period holds; longer filename (.artifacts.json) does NOT hold.
    _, art_period = _write_worker_family(tasks, "period-src", old_10d, {"out.txt": b"keep"})
    _, art_longer = _write_worker_family(tasks, "longer-src", old_10d, {"out.txt": b"release"})
    _write_record(tasks, "prose-reader", old=as_of, status="spawning", mode="workspace-write", rules_seat="worker")
    (tasks / "prose-reader.prompt").write_text(
        "Use period-src.artifacts. Ignore longer-src.artifacts.json when parsing.\n", encoding="utf-8",
    )

    # F4: 10d retained record with store.compact_file_rows() evidence inside .artifacts/ keeps folder readable.
    rec_rows, art_rows = _write_worker_family(tasks, "compacted-src", old_10d, {"out.txt": b"keep"})
    with monkeypatch.context() as mp:
        mp.setattr(store, "INLINE_FILE_ROWS_BYTES", 0)
        file_rows_ref = store.compact_file_rows(rec_rows, "paths", [{"path": "saved/file.txt"}])
    raw_rec = json.loads(rec_rows.read_text(encoding="utf-8"))
    raw_rec["preserved_artifacts"] = {"paths": file_rows_ref}
    rec_rows.write_text(json.dumps(raw_rec), encoding="utf-8")

    # F1: store.create() publishes a living follow-up task AFTER inventory, right before _apply_family.
    _, art_race = _write_worker_family(tasks, "race-src", old_10d, {"out.txt": b"keep-for-followup"})
    _seed_stats(tasks)

    manifest = _write_backup_manifest(
        tmp_path / "manifest.json",
        tasks,
        {
            "period-src.artifacts": _folder_manifest_entry(art_period),
            "longer-src.artifacts": _folder_manifest_entry(art_longer),
            "compacted-src.artifacts": _folder_manifest_entry(art_rows),
            "race-src.artifacts": _folder_manifest_entry(art_race),
        },
        top_snap=sunday_snap,
    )
    del_log = tmp_path / "r1-del.jsonl"

    real_apply = task_log_retention._apply_family
    published = False

    def publish_followup_after_inventory(entries, records, fds, **kwargs):
        nonlocal published
        if not published and any(e.name == "race-src.artifacts" and e.state == "eligible" for e in entries):
            published = True
            store.create(
                {
                    "schema_version": 2,
                    "task_id": "late-followup",
                    "run_nonce": "d" * 32,
                    "status": "spawning",
                    "mode": "workspace-write",
                    "rules_seat": "worker",
                    "prompt_file": str(tasks / "late-followup.prompt"),
                },
                b"Read race-src.artifacts.\n",
            )
        return real_apply(entries, records, fds, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(task_log_retention, "_apply_family", publish_followup_after_inventory)
        rc = task_log_retention.main([
            "--apply", "--expire-backed-up-artifacts",
            "--backup-manifest", str(manifest),
            "--backup-deletion-log", str(del_log),
        ])
    out = _summary(capsys)
    assert rc == 1  # race-src refused under lock
    assert _held(out).get("living_task_reference") == 1  # period-src
    assert _held(out).get("record_evidence_in_artifacts") == 1  # compacted-src
    assert _held(out).get("unlink_refused") == 1  # race-src
    assert art_period.is_dir() and art_rows.is_dir() and art_race.is_dir()
    assert not art_longer.exists()
    # F4 proof: compacted file rows on the retained record remain readable via store.read_file_rows().
    assert store.read_file_rows(rec_rows, "paths", file_rows_ref) == [{"path": "saved/file.txt"}]
    # Deletion log recorded only longer-src (never race-src!).
    log_rows = [json.loads(line) for line in del_log.read_text(encoding="utf-8").splitlines()]
    assert [(r["task"], r["event"]) for r in log_rows] == [
        ("longer-src", "before"),
        ("longer-src", "released"),
    ]


def test_backup_rule_r2_option_b_staging_races_and_crash_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Round-2 Option B regression (F1): survive store.create() between scan & rename, between rename & delete, half-written prompt, and crash-leftover staging."""
    import hashlib

    tasks, _, _, _, _, _ = _setup_store(tmp_path, monkeypatch)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    old_40d = as_of - timedelta(days=40)

    rec_r1, art_r1 = _write_worker_family(tasks, "race1-src", old_40d, {"out.txt": b"keep-race-1"})
    rec_r2, art_r2 = _write_worker_family(tasks, "race2-src", old_40d, {"out.txt": b"keep-race-2"})
    rec_ch, art_ch = _write_worker_family(tasks, "crash-held", old_40d, {"out.txt": b"changed-before-crash"})
    rec_co, art_co = _write_worker_family(tasks, "crash-ok", old_40d, {"out.txt": b"valid-crash-ok"})
    _seed_stats(tasks)

    manifest = _write_backup_manifest(
        tmp_path / "manifest.json",
        tasks,
        {
            "race1-src.artifacts": _folder_manifest_entry(art_r1),
            "race2-src.artifacts": _folder_manifest_entry(art_r2),
            "crash-ok.artifacts": _folder_manifest_entry(art_co),
        },
        top_snap=sunday_snap,
    )
    # Simulate a previous crash right after staging rename for both crash-held (not in manifest) and crash-ok (valid).
    os.rename(art_ch, tasks / ".backup-retire.crash-held.artifacts.0123456789ab")
    os.rename(art_co, tasks / ".backup-retire.crash-ok.artifacts.fedcba987654")
    del_log = tmp_path / "r2-del.jsonl"

    def _spawn_in_thread(task_id: str, prompt_bytes: bytes) -> None:
        from concurrent.futures import ThreadPoolExecutor

        def _worker() -> None:
            store.create(
                {
                    "schema_version": 2,
                    "task_id": task_id,
                    "run_nonce": "e" * 32,
                    "status": "spawning",
                    "mode": "workspace-write",
                    "rules_seat": "worker",
                    "prompt_file": str(tasks / f"{task_id}.prompt"),
                    "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
                },
                prompt_bytes,
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_worker).result(timeout=10)

    real_stage_rename = task_log_retention._stage_backup_rename
    real_append_log = task_log_retention._append_backup_deletion_log
    r1_fired = r2_fired = False

    def race_before_rename(parent_fd: int, src: str, dst: str) -> None:
        nonlocal r1_fired
        if not r1_fired and src == "race1-src.artifacts" and dst.startswith(".backup-retire."):
            r1_fired = True
            # Race 1: store.create() runs AFTER Scan #1 and BEFORE the staging rename finishes.
            _spawn_in_thread("followup-r1", b"Use race1-src.artifacts.\n")
        real_stage_rename(parent_fd, src, dst)

    def race_during_before_log(log_path: Path, **kwargs: object) -> None:
        nonlocal r2_fired
        real_append_log(log_path, **kwargs)  # type: ignore[arg-type]
        if not r2_fired and kwargs.get("event") == "before" and kwargs.get("task_id") == "race2-src":
            r2_fired = True
            # Race 2: store.create() runs AFTER staging rename & "before" log, BEFORE deletion from staging.
            _spawn_in_thread("followup-r2", b"Use race2-src.artifacts.\n")

    with monkeypatch.context() as mp:
        mp.setattr(task_log_retention, "_stage_backup_rename", race_before_rename)
        mp.setattr(task_log_retention, "_append_backup_deletion_log", race_during_before_log)
        rc = task_log_retention.main([
            "--apply", "--expire-backed-up-artifacts",
            "--backup-manifest", str(manifest),
            "--backup-deletion-log", str(del_log),
        ])
    out = _summary(capsys)
    assert rc == 1 and r1_fired and r2_fired
    assert not list(tasks.glob(".backup-retire.*"))
    # Both raced folders + their 40d records survived intact and restored to their original paths!
    assert art_r1.is_dir() and (art_r1 / "out.txt").read_bytes() == b"keep-race-1" and rec_r1.is_file()
    assert art_r2.is_dir() and (art_r2 / "out.txt").read_bytes() == b"keep-race-2" and rec_r2.is_file()
    # Crash-leftover crash-held was restored and held (never deleted unseen!); crash-ok was restored, re-judged, and released!
    assert art_ch.is_dir() and (art_ch / "out.txt").read_bytes() == b"changed-before-crash" and rec_ch.is_file()
    assert not art_co.exists() and not rec_co.exists()
    assert _held(out).get("backup_folder_missing") == 1
    assert _held(out).get("named_meanwhile") == 2
    rows = [json.loads(line) for line in del_log.read_text(encoding="utf-8").splitlines()]
    assert [(r["task"], r["event"]) for r in rows] == [
        ("crash-ok", "before"),
        ("crash-ok", "released"),
        ("race2-src", "before"),
        ("race2-src", "failed"),
    ]

    # Original name taken again meanwhile during crash reconciliation: neither overwritten, both stay, exit 1 (loud report).
    rec_col, art_col = _write_worker_family(tasks, "name-taken", old_40d, {"new.txt": b"new-run-output"})
    staged_col = tasks / ".backup-retire.name-taken.artifacts.112233445566"
    staged_col.mkdir()
    (staged_col / "old.txt").write_bytes(b"old-staged-output")
    rc_col = task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts",
        "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(del_log),
    ])
    out_col = _summary(capsys)
    assert rc_col == 1 and out_col["status"] == "partial" and int(out_col["errors"]) >= 1
    assert (art_col / "new.txt").read_bytes() == b"new-run-output" and rec_col.is_file()
    assert (staged_col / "old.txt").read_bytes() == b"old-staged-output"

    # Half-written prompt (open(..., "xb") created 0-byte file before write()) fails closed via prompt_sha256.
    (tasks / "half-written.prompt").write_bytes(b"")
    _write_record(
        tasks, "half-written", old=as_of, status="spawning", mode="workspace-write", rules_seat="worker",
        prompt_file=str(tasks / "half-written.prompt"),
        prompt_sha256=hashlib.sha256(b"Read race1-src.artifacts.\n").hexdigest(),
    )
    tfd = os.open(tasks, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert task_log_retention._scan_hot_living_handoffs(tfd) == (False, set())
    finally:
        os.close(tfd)


def _plain_full_scan(tasks_fd: int, *_args: object, **_options: object) -> tuple[bool, set[str]]:
    """The reference answer: read, parse and ask about everything in every scan, as before facts were kept (#3198)."""
    module = task_log_retention
    try:
        names = sorted(os.listdir(tasks_fd))
    except OSError:
        return False, set()
    hot_refs: dict[str, set[str]] = {}
    hot_settled: dict[str, bool] = {}
    spawning_with_prompt: set[str] = set()
    expected_prompt_sha: dict[str, str] = {}
    present_prompts: set[str] = set()
    for name in names:
        if not name.endswith(".json"):
            continue
        known_non_record = any(name.endswith(suffix) for suffix in module._SUFFIXES) or module._routine_kind(name) is not None
        try:
            record, _ = module._read_record(tasks_fd, name)
        except (OSError, ValueError):
            if not known_non_record:
                return False, set()
            continue
        if record is None:
            continue
        task_id = record.get("task_id")
        if not (module._task_id(task_id) and task_id in module._record_ids(name)):
            if not known_non_record:
                return False, set()
            continue
        settled = module._record_settlement(record, float("inf"))[0] is None
        hot_settled[task_id] = hot_settled.get(task_id, True) and settled
        if not settled:
            if refs := module._artifact_refs_in_text(json.dumps(record, ensure_ascii=False), task_id):
                hot_refs.setdefault(task_id, set()).update(refs)
            if record.get("prompt_file"):
                spawning_with_prompt.add(task_id)
            prompt_sha = record.get("prompt_sha256")
            if isinstance(prompt_sha, str) and prompt_sha:
                expected_prompt_sha[task_id] = prompt_sha
    for name in names:
        if not name.endswith(".prompt"):
            continue
        task_id = name.removesuffix(".prompt")
        if not module._task_id(task_id):
            continue
        present_prompts.add(task_id)
        try:
            info = os.stat(name, dir_fd=tasks_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                return False, set()
            text = scratch.artifact_reference(tasks_fd, name, digest=expected_prompt_sha.get(task_id))
            after = os.stat(name, dir_fd=tasks_fd, follow_symlinks=False)
            if module._entry_identity(after) != module._entry_identity(info):
                return False, set()
        except (OSError, ValueError, RecursionError):
            return False, set()
        if refs := module._artifact_refs_in_text(text, task_id):
            hot_refs.setdefault(task_id, set()).update(refs)
    # Fail closed if a living task's record names a prompt file that has not finished publishing yet.
    if spawning_with_prompt - present_prompts:
        return False, set()
    return True, {t for owner, targets in hot_refs.items() if not hot_settled.get(owner, False) for t in targets}


def _replace(path: Path, text: str) -> None:
    """Publish a new version as the store does: a new inode under the old name, here with the old mtime."""
    before = path.stat()
    fresh = path.with_name(path.name + ".new")
    fresh.write_text(text, encoding="utf-8")
    os.utime(fresh, ns=(before.st_atime_ns, before.st_mtime_ns))
    fresh.replace(path)


def test_backup_report_parses_each_file_as_often_in_a_large_store_as_in_a_small_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class (#3198): every lock batch parsed the whole hot store again, so the work grew with its square."""
    monkeypatch.setattr(task_log_retention, "_LOCK_BATCH_SIZE", 1)
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    parsed: Counter[str] = Counter()
    real_record, real_refs = task_log_retention.parse_task_record, task_log_retention._artifact_refs_in_text

    def parse_record(path: Path, raw: bytes):
        parsed[path.name] += 1
        return real_record(path, raw)

    def parse_text(text: str, owner: str):
        parsed[f"{owner} text"] += 1
        return real_refs(text, owner)

    monkeypatch.setattr(task_log_retention, "parse_task_record", parse_record)
    monkeypatch.setattr(task_log_retention, "_artifact_refs_in_text", parse_text)
    most = {}
    for count in (3, 12):
        root = tmp_path / str(count)
        root.mkdir()
        tasks, *_ = _setup_store(root, monkeypatch)
        folders = {}
        for index in range(count):
            _, folder = _write_worker_family(tasks, f"task-{index}", as_of - timedelta(days=40), {"out.txt": b"x"})
            folders[folder.name] = _folder_manifest_entry(folder)
        _seed_stats(tasks)
        manifest = _write_backup_manifest(root / "manifest.json", tasks, folders, top_snap=sunday_snap)
        parsed.clear()
        receipt = root / "receipt.json"
        assert task_log_retention.main([
            "--expire-backed-up-artifacts", "--backup-manifest", str(manifest),
            "--receipt", str(receipt), "--code-sha", "c" * 40,
        ]) == 0
        assert json.loads(receipt.read_text())["backup_artifacts"]["eligible_folders"] == count
        assert {f"task-{index}{kind}" for index in range(count) for kind in (".json", " text")} <= parsed.keys()
        most[count] = max(parsed.values())
    capsys.readouterr()
    assert most[12] == most[3]


def test_repeated_handoff_scan_answers_like_a_first_scan_after_every_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a fact kept from an earlier scan hides a living task that names a folder now."""
    living_workers: set[str] = {"ending"}
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch, live_workers=living_workers)
    fd = os.open(tasks, os.O_RDONLY | os.O_DIRECTORY)
    facts: dict = {}

    def scan() -> tuple[bool, set[str]]:
        ok, refs = answer = task_log_retention._scan_hot_living_handoffs(fd, facts)
        assert answer == _plain_full_scan(fd)
        for name in ("one-src", "two-src", "six-src", "ten-src", "new-src"):
            for last in (False, True):
                assert task_log_retention._scan_hot_living_handoffs(fd, facts, only={name}, last=last) == (ok, refs & {name})
        return answer

    try:
        _write_record(tasks, "reader", old=now, status="running")
        order = tasks / "reader.prompt"
        order.write_text("Read one-src.artifacts first.", encoding="utf-8")
        _write_record(tasks, "ending", old=old, pid=7, launch_mode="scope", note="two-src.artifacts")
        assert scan() == (True, {"one-src", "two-src"})
        # The same size and modification time, another folder.
        _replace(order, "Read six-src.artifacts first.")
        assert scan() == (True, {"six-src", "two-src"})
        # A worker ends without a new record.
        living_workers.clear()
        assert scan() == (True, {"six-src"})
        # A finished task starts again under its name, and a new task appears.
        _write_record(tasks, "again", old=old, note="ten-src.artifacts")
        assert scan() == (True, {"six-src"})
        _replace(tasks / "again.json", (tasks / "again.json").read_text().replace('"done"', '"running"'))
        _write_record(tasks, "late", old=now, status="spawning", note="new-src.artifacts")
        assert scan() == (True, {"six-src", "ten-src", "new-src"})
        # The reader ends.
        _write_record(tasks, "reader", old=old)
        assert scan() == (True, {"ten-src", "new-src"})
        # An order that is not the one its living task's record names, then a missing one.
        wanted = hashlib.sha256(b"whole order").hexdigest()
        _write_record(tasks, "late", old=now, status="spawning", prompt_file="late.prompt", prompt_sha256=wanted)
        (tasks / "late.prompt").write_bytes(b"whole")
        assert scan() == (False, set())
        (tasks / "late.prompt").write_bytes(b"whole order")
        assert scan() == (True, {"ten-src"})
        (tasks / "late.prompt").unlink()
        assert scan() == (False, set())
        (tasks / "late.prompt").write_bytes(b"whole order")
        assert scan() == (True, {"ten-src"})
        # Two records of one living task name different orders: the last one by file name counts.
        other = {"old": now, "status": "running", "prompt_sha256": "0" * 64}
        _write_record(tasks, "late", name="late.20260101T000000Z.archived.json", **other)
        assert scan() == (True, {"ten-src"})
        _write_record(tasks, "again", name="again.json", old=old, note="ten-src.artifacts")
        assert scan() == (True, set())
        # A damaged record that was readable before.
        (tasks / "again.json").write_text("{", encoding="utf-8")
        assert scan() == (False, set())
    finally:
        os.close(fd)


def test_handoff_scan_sees_a_second_write_that_leaves_the_same_file_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: two writes in one clock tick of the file system look the same, and the second is never seen."""
    tasks, _, _, _, now, _ = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "reader", old=now, status="running")
    order = tasks / "reader.prompt"
    order.write_text("Read one-src.artifacts first.", encoding="utf-8")
    written = order.stat()
    monkeypatch.setattr(task_log_retention, "_entry_identity", lambda _info: ())
    facts: dict = {}
    fd = os.open(tasks, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert task_log_retention._scan_hot_living_handoffs(fd, facts) == (True, {"one-src"})
        order.write_text("Read two-src.artifacts first.", encoding="utf-8")
        os.utime(order, ns=(written.st_atime_ns, written.st_mtime_ns))
        assert task_log_retention._scan_hot_living_handoffs(fd, facts) == (True, {"two-src"})
    finally:
        os.close(fd)


def test_handoff_scan_holds_when_a_record_changes_before_its_worker_is_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: the scan joins the references of one version of a record with the verdict on another."""
    tasks, _, _, _, _, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "ended", old=old, launch_mode="scope", note="one-src.artifacts")
    fd = os.open(tasks, os.O_RDONLY | os.O_DIRECTORY)
    real_read = task_log_retention._read_record

    def rewritten(parent_fd: int, name: str):
        _write_record(tasks, "ended", old=old, launch_mode="scope", note="two-src.artifacts")
        return real_read(parent_fd, name)

    try:
        assert task_log_retention._scan_hot_living_handoffs(fd) == (True, set())
        monkeypatch.setattr(task_log_retention, "_read_record", rewritten)
        assert task_log_retention._scan_hot_living_handoffs(fd) == (False, set())
    finally:
        os.close(fd)


# What is lost, and the reason that holds the folder when the batch scan meets the loss.
_LOSSES = {
    "nothing": None,
    "record cannot be read": "handoff_unreadable",
    "order cannot be read": "handoff_unreadable",
    "scope of a record that names the folder": "living_task_reference",
    "scope of an order that names the folder": "living_task_reference",
    "every scope, and an ended task has no order": "handoff_unreadable",
    "one scope of an ended task without an order": "handoff_unreadable",
}


def _sweep_with_loss(
    root: Path, patch: pytest.MonkeyPatch, program: Callable[..., tuple[bool, set[str]]], loss: str, scan: int,
) -> tuple[int, int, bool, str, list[str]]:
    """Apply one sweep to a new store with this scan program, and lose one proof during its scan number ``scan``."""
    as_of, sunday_snap = _future_backup_clock()
    ended, recent = as_of - timedelta(days=40), as_of - timedelta(days=3)  # The recent tasks stay in this sweep.
    real_open, real_sweep = os.open, task_log_retention.sweep
    root.mkdir()
    tasks, *_ = _setup_store(root, patch)
    _freeze_retention_now(patch, as_of)
    _, folder = _write_worker_family(tasks, "target", ended, {"out.txt": b"kept?"})
    _write_record(tasks, "busy", old=as_of, status="running")
    (tasks / "busy.prompt").write_text("Read other-src.artifacts.", encoding="utf-8")
    names_it = {"note": "Read target.artifacts."} if loss == "scope of a record that names the folder" else {}
    _write_record(tasks, "scoped", old=recent, launch_mode="scope", **names_it)
    if loss == "scope of an order that names the folder":
        (tasks / "scoped.prompt").write_text("Read target.artifacts.", encoding="utf-8")
    if "without an order" in loss or "has no order" in loss:
        for task_id in ("past-1", "past-2"):
            _write_record(tasks, task_id, old=recent, launch_mode="scope", prompt_file=f"{task_id}.prompt")
    _seed_stats(tasks)
    manifest = _write_backup_manifest(
        root / "manifest.json", tasks, {folder.name: _folder_manifest_entry(folder)}, top_snap=sunday_snap)
    unreadable = {"record cannot be read": "busy.json", "order cannot be read": "busy.prompt"}.get(loss)
    unproven = {"past-2"} if loss.startswith("one scope") else {"scoped", "past-1", "past-2"} if "scope" in loss else set()
    scans = 0
    lost = False
    provider_alive = worker._provider_alive

    def open_file(path, *args, **kwargs):
        if lost and path == unreadable:
            raise OSError(errno.EIO, "input/output error")
        return real_open(path, *args, **kwargs)

    def counted(*args, **kwargs):
        nonlocal scans, lost
        scans += 1
        lost = scans == scan
        try:
            return program(*args, **kwargs)
        finally:
            lost = False

    patch.setattr(os, "open", open_file)
    patch.setattr(worker, "_provider_alive",
                  lambda record: None if lost and record["task_id"] in unproven else provider_alive(record))
    patch.setattr(task_log_retention, "_scan_hot_living_handoffs", counted)
    sweeps = []
    patch.setattr(task_log_retention, "sweep",
                  lambda *args, **kwargs: (sweeps.append(real_sweep(*args, **kwargs)), sweeps[-1])[1])
    log = root / "deletions.jsonl"
    code = task_log_retention.main([
        "--apply", "--expire-backed-up-artifacts", "--backup-manifest", str(manifest),
        "--backup-deletion-log", str(log),
    ])
    reason = next(entry.reason for entry in sweeps[0].entries if entry.path.name == folder.name)
    events = [json.loads(line)["event"] for line in log.read_text().splitlines()] if log.exists() else []
    return code, scans, folder.is_dir(), reason, events


@pytest.mark.parametrize(("loss", "scan"), [
    (loss, scan) for loss in _LOSSES for scan in (1, 2, 3, 4)
    # Before the last look, one ended task without an order stands for all of them.
    if scan == 4 or not loss.startswith("one scope")
])
def test_lost_proof_keeps_the_folder_like_a_plain_full_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], loss: str, scan: int,
) -> None:
    """Defect class: a fact kept from an earlier scan stands in for a read or a proof of exit that fails now.

    The scans of one sweep: 1 for the batch, 2 before the rename, 3 before the log entry, 4 before the deletion.
    """
    programs = {"plain": _plain_full_scan, "kept-facts": task_log_retention._scan_hot_living_handoffs}
    outcomes = {}
    for name, program in programs.items():
        with monkeypatch.context() as patch:
            outcomes[name] = _sweep_with_loss(tmp_path / name, patch, program, loss, scan)
    capsys.readouterr()
    assert outcomes["kept-facts"] == outcomes["plain"]
    at_batch = _LOSSES[loss]
    late = "named_meanwhile" if at_batch == "living_task_reference" else at_batch
    held_as = {1: at_batch, 2: "unlink_refused"}.get(scan, late) if at_batch else "deleted"
    assert outcomes["kept-facts"][2:4] == (at_batch is not None, held_as)


def test_kept_facts_decide_every_entry_like_a_plain_full_scan_for_each_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: the faster scan changes the state or reason of an entry."""
    monkeypatch.setattr(task_log_retention, "_LOCK_BATCH_SIZE", 1)
    tasks, *_ = _setup_store(tmp_path, monkeypatch, live_workers={"unproven"})
    as_of, sunday_snap = _future_backup_clock()
    _freeze_retention_now(monkeypatch, as_of)
    folders = {}
    for task_id, days in {"free": 40, "young": 3, "named": 40, "recorded": 40, "unproven": 40, "old-named": 40}.items():
        extra = {"pid": 9, "launch_mode": "scope"} if task_id == "unproven" else {}
        _, folder = _write_worker_family(tasks, task_id, as_of - timedelta(days=days), {"out.txt": task_id.encode()}, **extra)
        folders[folder.name] = _folder_manifest_entry(folder)
    _write_record(tasks, "reader", old=as_of, status="running", options={"input": "recorded.artifacts/out.txt"})
    (tasks / "reader.prompt").write_text("Read named.artifacts.", encoding="utf-8")
    _write_record(tasks, "past-reader", old=as_of - timedelta(days=40))
    (tasks / "past-reader.prompt").write_text("Read old-named.artifacts.", encoding="utf-8")
    _seed_stats(tasks)
    manifest = _write_backup_manifest(tmp_path / "manifest.json", tasks, folders, top_snap=sunday_snap)

    def report(name: str) -> dict:
        receipt = tmp_path / name
        assert task_log_retention.main([
            "--expire-backed-up-artifacts", "--backup-manifest", str(manifest),
            "--receipt", str(receipt), "--code-sha", "c" * 40,
        ]) == 0
        return json.loads(receipt.read_text())

    kept = report("kept.json")
    monkeypatch.setattr(task_log_retention, "_scan_hot_living_handoffs", _plain_full_scan)
    assert kept == report("read-again.json")
    capsys.readouterr()
    reasons = {row["task_id"]: row["reason"] for row in kept["entries"] if row["kind"] == ".artifacts"}
    assert reasons == {
        "free": "backed_up_weekly", "old-named": "backed_up_weekly", "young": "task_too_recent",
        "named": "living_task_reference", "recorded": "living_task_reference", "unproven": "task_liveness_unproven",
    }


@pytest.mark.parametrize("apply", [False, True])
def test_report_counts_unreadable_records_without_building_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool,
) -> None:
    """Defect class: the report parses every answer for rows that it never writes, or no longer sees a damaged record."""
    tasks, _, _, _, _, old = _setup_store(tmp_path, monkeypatch)
    _family(tasks, "ended", old)
    _seed_stats(tasks)
    built = []
    real_row = model_stats_rows.summary_row
    monkeypatch.setattr(model_stats_rows, "summary_row", lambda *args: (built.append(args[0].name), real_row(*args))[1])
    arguments = ["--apply"] if apply else []
    (tasks / "damaged.json").write_text("{", encoding="utf-8")
    assert task_log_retention.main(arguments) == 1
    summary = _summary(capsys)
    assert summary["withheld_source"] == "model_stats" and summary["deleted_entries"] == "0"
    assert built == (["ended.json"] if apply else [])
    (tasks / "damaged.json").unlink()
    assert task_log_retention.main(arguments) == 0
    assert _summary(capsys)["withheld_source"] == "none"

"""Once-per-crossing cto alert for the disk reap watermark (#10871)."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.helpers.product_tree import configured_roots as configured_roots
from lu_machinery.orchestration import backup_failure_alert as alerts
from lu_machinery.orchestration import disk_watermark_alert as watermark
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup

pytestmark = pytest.mark.usefixtures("configured_roots")

_GIB = 1024**3
_LIMITS = adm.Thresholds(max_live_write_workers=2, min_mem_available_gib=3.5, max_load_per_cpu=1.5)


def _disk(used_percent: float) -> adm.DiskProbe:
    used = int(400 * _GIB * used_percent / 100)
    return adm.DiskProbe(used_bytes=used, free_bytes=400 * _GIB - used)


class _Recorder:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = fail

    def __call__(self, message: str, key: str) -> None:
        if self.fail:
            raise alerts.AlertError("fleet_comms publish exited 1: plane unavailable")
        self.calls.append((message, key))


_GROWTH = "Largest growth over 7 days, by disk census category: worker_scratch +6.0 GiB."


@pytest.fixture(autouse=True)
def _no_host_census(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs through the scheduler must not read this host's census settings or call its Monitor."""
    monkeypatch.setattr(watermark, "_default_growth", lambda: _GROWTH)


def _run(tmp_path: Path, used: float, publish: _Recorder, stamp: str) -> str:
    return watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=_LIMITS, probe=_disk(used), publish=publish, now=stamp,
        growth=lambda: _GROWTH,
    )


def test_alerts_once_per_level_names_growth_and_rearms_each_level(tmp_path: Path) -> None:
    """Defect class (#3080): a disk that fills is first reported at the 85% watermark, with no directory named."""
    publish = _Recorder()

    assert "below the 80% alert level" in _run(tmp_path, 79.9, publish, "2026-10-16T01:00:00Z")
    assert publish.calls == []  # below: nothing to say

    assert "crossed the 80% level; reported to the cto channel" in _run(tmp_path, 80.0, publish, "2026-10-16T02:00:00Z")
    early, early_key = publish.calls[0]
    assert early.startswith("[sre-timers] disk 80.0% used, 80.0 GiB free on the .worktrees filesystem")
    assert "at or above the 80% alert level" in early and "the next alert is at 85%" in early
    assert _GROWTH in early and "refused at 90%" in early
    assert "already reported" in _run(tmp_path, 84.9, publish, "2026-10-16T02:30:00Z")
    assert len(publish.calls) == 1

    assert "crossed the 85% level; reported to the cto channel" in _run(tmp_path, 85.0, publish, "2026-10-16T03:00:00Z")
    assert len(publish.calls) == 2
    message, key = publish.calls[1]
    assert message.startswith("[sre-timers] disk 85.0% used, 60.0 GiB free on the .worktrees filesystem")
    assert "reap watermark of 85%" in message and "refused at 90%" in message and _GROWTH in message
    assert key.startswith("lu-disk-watermark:") and key != early_key

    for hour, used in ((4, 86.0), (5, 91.0), (6, 85.0)):  # stays above, even past the refuse level
        assert "already reported" in _run(tmp_path, used, publish, f"2026-10-16T0{hour}:00:00Z")
    assert len(publish.calls) == 2

    # Under the watermark but still above 80%: the watermark re-arms without a report.
    assert "below the 85% level; that level is re-armed" in _run(tmp_path, 84.0, publish, "2026-10-16T07:00:00Z")
    assert json.loads((tmp_path / "state" / watermark.STATE_NAME).read_text())["level"] == "80.0"
    assert len(publish.calls) == 2
    _run(tmp_path, 88.0, publish, "2026-10-16T08:00:00Z")
    assert len(publish.calls) == 3 and "reap watermark of 85%" in publish.calls[2][0]

    assert "re-armed" in _run(tmp_path, 79.0, publish, "2026-10-16T09:00:00Z")
    assert not (tmp_path / "state" / watermark.STATE_NAME).exists()
    assert len(publish.calls) == 3

    # A jump from below 80% straight past the watermark is one report, at the higher level.
    _run(tmp_path, 88.0, publish, "2026-10-16T10:00:00Z")
    assert len(publish.calls) == 4 and "reap watermark of 85%" in publish.calls[3][0]
    assert publish.calls[3][1] != key


@pytest.mark.parametrize("level", [None, "nan", "not a number"])
def test_a_record_without_a_usable_level_counts_as_the_watermark(tmp_path: Path, level: str | None) -> None:
    """Defect class: a record from before the levels, or a damaged one, re-posts the watermark alert every run."""
    state = tmp_path / "state" / watermark.STATE_NAME
    state.parent.mkdir()
    record = {"state": "above", "since_utc": "2026-10-15T00:00:00Z"} | ({} if level is None else {"level": level})
    state.write_text(json.dumps(record))
    publish = _Recorder()

    assert "already reported" in _run(tmp_path, 86.0, publish, "2026-10-16T01:00:00Z")
    assert publish.calls == []


def test_a_fractional_watermark_is_reported_once_not_on_every_run(tmp_path: Path) -> None:
    """Defect class: the recorded level is rounded, never equals the configured one, and the alert repeats hourly."""
    limits = adm.Thresholds(
        max_live_write_workers=2, min_mem_available_gib=3.5, max_load_per_cpu=1.5, disk_reap_used_percent=85.00001,
    )
    publish = _Recorder()

    outcomes = [
        watermark.check_and_alert(
            tmp_path / "state", tmp_path, limits=limits, probe=_disk(86.0), publish=publish, now=f"run-{run}",
            growth=lambda: _GROWTH,
        )
        for run in range(3)
    ]

    assert len(publish.calls) == 1
    assert "reported to the cto channel" in outcomes[0]
    assert "already reported" in outcomes[1] and "already reported" in outcomes[2]
    assert float(json.loads((tmp_path / "state" / watermark.STATE_NAME).read_text())["level"]) == 85.00001


def test_a_watermark_at_or_below_80_keeps_one_level(tmp_path: Path) -> None:
    limits = adm.Thresholds(
        max_live_write_workers=2, min_mem_available_gib=3.5, max_load_per_cpu=1.5, disk_reap_used_percent=70.0,
    )
    assert watermark.alert_levels(limits) == (70.0,)
    assert watermark.alert_levels(_LIMITS) == (80.0, 85.0)
    publish = _Recorder()
    watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=limits, probe=_disk(82.0), publish=publish, now="x", growth=lambda: "",
    )
    assert len(publish.calls) == 1 and "reap watermark of 70%" in publish.calls[0][0]


def _census_settings(tmp_path: Path) -> Path:
    settings = tmp_path / "disk-census.json"
    settings.write_text(json.dumps({
        "schema": "disk-census.settings.v1", "server": "host-one", "prom_out": str(tmp_path / "census.prom"),
        "filesystems": [{"name": "root", "path": str(tmp_path), "categories": [
            {"name": "work_records", "paths": [str(tmp_path / "records")]},
        ]}],
    }))
    return settings


def _census(server: str, categories: list[dict]) -> dict:
    return {"servers": [{"server": server, "filesystems": [{"filesystem": "root", "categories": categories}]}]}


def test_growth_names_the_largest_growing_categories_of_this_server_only(tmp_path: Path) -> None:
    settings = _census_settings(tmp_path)
    document = _census("host-one", [
        {"category": "work_records", "change_7d_bytes": 3 * _GIB},
        {"category": "worker_scratch", "change_7d_bytes": 6 * _GIB},
        {"category": "releases", "change_7d_bytes": -2 * _GIB},
        {"category": "agent_histories", "change_7d_bytes": _GIB // 2},
        {"category": "source_data", "change_7d_bytes": 1},
        {"category": "user_tools", "change_7d_bytes": None},
        {"category": "/home/private", "change_7d_bytes": 9 * _GIB},
    ])
    document["servers"].insert(0, _census("host-two", [{"category": "ci_runners", "change_7d_bytes": 50 * _GIB}])["servers"][0])

    assert watermark.census_growth(tmp_path, settings_path=settings, fetch=lambda: document) == (
        "Largest growth over 7 days, by disk census category: "
        "worker_scratch +6.0 GiB, work_records +3.0 GiB, agent_histories +0.5 GiB."
    )
    shrinking = _census("host-one", [{"category": "releases", "change_7d_bytes": -1}])
    assert watermark.census_growth(tmp_path, settings_path=settings, fetch=lambda: shrinking) == (
        "No disk census category grew over the last 7 days."
    )


def test_growth_says_why_it_is_unknown_and_the_alert_is_still_sent(tmp_path: Path) -> None:
    """Defect class: a census or Monitor outage silences or fails the disk alert."""
    settings = _census_settings(tmp_path)

    def down() -> object:
        raise ConnectionRefusedError("monitor down")

    unknown = watermark.census_growth(tmp_path, settings_path=settings, fetch=down)
    assert unknown == "Growth by directory is unknown: the disk census could not be read (ConnectionRefusedError)."
    assert "unknown" in watermark.census_growth(tmp_path, settings_path=tmp_path / "absent.json", fetch=down)
    other = _census("host-two", [{"category": "ci_runners", "change_7d_bytes": 5}])
    assert watermark.census_growth(tmp_path, settings_path=settings, fetch=lambda: other) == (
        "Growth by directory is unknown: Monitor has no seven-day census comparison for this server."
    )
    assert "unknown" in watermark.census_growth(tmp_path, settings_path=settings, fetch=lambda: ["not a document"])

    publish = _Recorder()
    watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=_LIMITS, probe=_disk(81.0), publish=publish, now="2026-10-16T01:00:00Z",
        growth=lambda: unknown,
    )
    assert len(publish.calls) == 1 and unknown in publish.calls[0][0]


def test_a_failed_publish_keeps_the_disk_unreported_so_the_next_run_retries(tmp_path: Path) -> None:
    with pytest.raises(alerts.AlertError, match="plane unavailable"):
        _run(tmp_path, 90.0, _Recorder(fail=True), "2026-10-16T02:00:00Z")
    assert not (tmp_path / "state" / watermark.STATE_NAME).exists()

    publish = _Recorder()
    _run(tmp_path, 90.0, publish, "2026-10-16T03:00:00Z")
    assert len(publish.calls) == 1


def test_an_unreadable_disk_changes_nothing(tmp_path: Path) -> None:
    state = tmp_path / "state" / watermark.STATE_NAME
    state.parent.mkdir()
    state.write_text(json.dumps({"state": "above", "since_utc": "x"}))
    publish = _Recorder()

    result = watermark.check_and_alert(
        state.parent, tmp_path, limits=_LIMITS, probe=adm.DiskProbe(skipped="unreadable"), publish=publish
    )

    assert "skipped" in result
    assert json.loads(state.read_text())["state"] == "above" and publish.calls == []


def test_scheduled_apply_run_alerts_and_a_failed_alert_fails_the_run(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        cleanup,
        "build_receipt",
        lambda *_a, **_k: {"observed_at": "2026-10-16T00:00:00Z", "summary": {"errors": 0}, "repositories": []},
    )
    monkeypatch.setattr(cleanup.home_session_retention_check, "build_report", lambda: {})
    monkeypatch.setattr(cleanup.home_session_retention_check, "warning_lines", lambda _report: [])
    monkeypatch.setattr(cleanup, "sweep_sessions", lambda **_k: {"summary": {"errors": 0}})
    publish = _Recorder()
    monkeypatch.setattr(adm, "probe_disk", lambda: _disk(88.0))
    monkeypatch.setattr(alerts, "fleet_comms_publisher", lambda _root: publish)
    monkeypatch.setattr(adm, "load_thresholds", lambda *_a, **_k: _LIMITS)
    args = [
        "--repo-root",
        str(tmp_path),
        "--receipt-dir",
        str(tmp_path / "r"),
        "--alert-state-dir",
        str(tmp_path / "a"),
    ]

    assert cleanup.main([*args, "--apply"]) == 0
    assert cleanup.main([*args, "--apply"]) == 0  # still above: quiet
    assert len(publish.calls) == 1

    (tmp_path / "a" / watermark.STATE_NAME).unlink()
    monkeypatch.setattr(alerts, "fleet_comms_publisher", lambda _root: _Recorder(fail=True))
    assert cleanup.main([*args, "--apply"]) == 1
    assert "disk watermark alert failed" in capsys.readouterr().err


def test_scheduled_dry_run_never_alerts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        cleanup,
        "build_receipt",
        lambda *_a, **_k: {"observed_at": "2026-10-16T00:00:00Z", "summary": {"errors": 0}, "repositories": []},
    )
    monkeypatch.setattr(cleanup.home_session_retention_check, "build_report", lambda: {})
    monkeypatch.setattr(cleanup.home_session_retention_check, "warning_lines", lambda _report: [])
    monkeypatch.setattr(cleanup, "sweep_sessions", lambda **_k: {"summary": {"errors": 0}})
    monkeypatch.setattr(adm, "probe_disk", lambda: pytest.fail("a dry run must not read the disk for the alert"))

    assert cleanup.main(["--repo-root", str(tmp_path), "--receipt-dir", str(tmp_path / "r")]) == 0


@pytest.mark.parametrize("fault", ["replace", "fsync", "pending-unlink"])
def test_oserror_after_publish_preserves_hygiene_receipt_and_retries_same_delivery(
    tmp_path, monkeypatch, capsys, fault
):
    """A failed state replacement after Fleet commit must not lose the pending publication."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    root = tmp_path / "authority"
    with AuthorityService(root=root) as service:
        service.create_channel("cto")
    calls = []

    def publish(message, key):
        with AuthorityService(root=root) as service:
            delivered = service.publish_message(
                sender=alerts.SENDER,
                channel=alerts.CHANNEL,
                recipients=(alerts.RECIPIENT,),
                kind=alerts.KIND,
                body=message,
                correlation_id=key,
                idempotency_key=key,
            )
        calls.append((message, key, delivered.message_id, delivered.delivery_ids))

    monkeypatch.setattr(cleanup, "build_receipt", lambda *_a, **_k: {"summary": {"errors": 0}, "repositories": []})
    monkeypatch.setattr(cleanup.home_session_retention_check, "build_report", lambda: {})
    monkeypatch.setattr(cleanup.home_session_retention_check, "warning_lines", lambda _report: [])
    monkeypatch.setattr(cleanup, "batch_state_retention_reports", lambda *_a, **_k: [])
    monkeypatch.setattr(cleanup, "sweep_sessions", lambda **_k: {"summary": {"errors": 0}})
    monkeypatch.setattr(adm, "load_thresholds", lambda: _LIMITS)
    monkeypatch.setattr(adm, "probe_disk", lambda: _disk(88.0))
    monkeypatch.setattr(alerts, "fleet_comms_publisher", lambda _root: publish)
    monkeypatch.setattr(alerts, "utc_now", lambda: "first-at")
    state_dir = tmp_path / "state"
    state = state_dir / watermark.STATE_NAME
    pending = state.with_name(state.name + ".pending")
    replace = alerts.os.replace
    sync_directory, unlink = alerts._sync_directory, Path.unlink

    def fail_state_replace(source, destination):
        if Path(destination) == state:
            raise OSError("private storage detail")
        return replace(source, destination)

    def fail_state_sync(directory):
        if state.exists() and calls:
            raise OSError("private storage detail")
        return sync_directory(directory)

    def fail_pending_unlink(target, *args, **kwargs):
        if target == pending:
            raise OSError("private storage detail")
        return unlink(target, *args, **kwargs)

    captured = []
    monkeypatch.setattr(
        cleanup, "write_receipt", lambda receipt, _directory: captured.append(receipt) or tmp_path / "r.json"
    )
    monkeypatch.setattr(cleanup, "build_public_summary", lambda receipt, _path: receipt)
    args = ["--apply", "--repo-root", str(tmp_path), "--alert-state-dir", str(state_dir)]
    with monkeypatch.context() as patch:
        if fault == "replace":
            patch.setattr(alerts.os, "replace", fail_state_replace)
        elif fault == "fsync":
            patch.setattr(alerts, "_sync_directory", fail_state_sync)
        else:
            patch.setattr(Path, "unlink", fail_pending_unlink)
        assert cleanup.main(args) == 1
    assert captured[-1]["summary"]["errors"] == 1
    assert "private storage detail" not in capsys.readouterr().err
    assert pending.stat().st_mode & 0o777 == 0o600
    assert state.exists() is (fault != "replace")
    assert not list(state_dir.glob("*.tmp"))

    monkeypatch.setattr(alerts, "utc_now", lambda: "retry-at")
    monkeypatch.setattr(adm, "probe_disk", lambda: _disk(92.0))
    assert cleanup.main(args) == 0
    assert len(calls) == 2 and calls[0] == calls[1]
    assert json.loads(state.read_text()) == {"state": "above", "level": "85.0", "since_utc": "first-at"}
    assert state.stat().st_mode & 0o777 == 0o600
    assert not pending.exists()
    with AuthorityService(root=root) as service:
        assert service._conn.execute("SELECT COUNT(*) FROM authority_deliveries").fetchone()[0] == 1


@pytest.mark.parametrize("target", ["disk", "backup"])
def test_overlapping_runs_serialize_the_full_publication_transaction(tmp_path, monkeypatch, target):
    """A second reader cannot publish while the first run awaits its state commit."""
    import fcntl

    entered, second_lock, release = threading.Event(), threading.Event(), threading.Event()
    publish = _Recorder()
    flock = fcntl.flock
    attempts = []

    def observe_lock(descriptor, operation):
        if operation & fcntl.LOCK_EX:
            attempts.append(descriptor)
            if len(attempts) == 2:
                second_lock.set()
        return flock(descriptor, operation)

    def held_publish(message, key):
        publish(message, key)
        entered.set()
        assert release.wait(5), "first publication was never released"

    def run(stamp):
        if target == "disk":
            return _run(tmp_path, 88.0, held_publish, stamp)
        return alerts.handle(
            "failed",
            "learn-ukrainian-backup.service",
            state_dir=tmp_path / "state",
            project_root=tmp_path,
            publish=held_publish,
            environment={},
            now=stamp,
        )

    monkeypatch.setattr(fcntl, "flock", observe_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run, "first-at")
        try:
            assert entered.wait(5)
            second = pool.submit(run, "second-at")
            assert second_lock.wait(5), "second run did not try to take the transaction lock"
            assert not second.done() and len(publish.calls) == 1
        finally:
            release.set()
        assert "reported" in first.result(timeout=5)
        assert "not re-posting" in second.result(timeout=5)
    assert len(publish.calls) == 1
    state = (
        tmp_path / "state" / watermark.STATE_NAME
        if target == "disk"
        else alerts.state_path(tmp_path / "state", "learn-ukrainian-backup.service")
    )
    assert state.stat().st_mode & 0o777 == 0o600

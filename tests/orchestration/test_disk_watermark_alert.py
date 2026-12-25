"""Once-per-crossing cto alert for the disk reap watermark (#10871)."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.orchestration import backup_failure_alert as alerts
from lu_machinery.orchestration import disk_watermark_alert as watermark
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup
from tests.helpers.product_tree import configured_roots as configured_roots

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


def _run(tmp_path: Path, used: float, publish: _Recorder, stamp: str) -> str:
    return watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=_LIMITS, probe=_disk(used), publish=publish, now=stamp
    )


def test_alerts_once_per_crossing_and_rearms_after_falling_below(tmp_path: Path) -> None:
    publish = _Recorder()

    assert "below the notice level" in _run(tmp_path, 79.9, publish, "2026-10-16T01:00:00Z")
    assert publish.calls == []  # below: nothing to say

    assert "reported to the cto channel" in _run(tmp_path, 85.0, publish, "2026-10-16T02:00:00Z")
    assert len(publish.calls) == 1
    message, key = publish.calls[0]
    assert message.startswith("[sre-timers] disk 85.0% used, 60.0 GiB free on the .worktrees filesystem")
    assert "reap watermark of 85%" in message and "refused at 90%" in message
    assert key.startswith("lu-disk-watermark:")

    for hour, used in ((3, 86.0), (4, 91.0), (5, 85.0)):  # stays above, even past the refuse level
        assert "already reported" in _run(tmp_path, used, publish, f"2026-10-16T0{hour}:00:00Z")
    assert len(publish.calls) == 1

    assert "re-armed" in _run(tmp_path, 84.9, publish, "2026-10-16T06:00:00Z")
    assert json.loads((tmp_path / "state" / watermark.STATE_NAME).read_text())["state"] == "notice"
    assert len(publish.calls) == 1

    _run(tmp_path, 88.0, publish, "2026-10-16T07:00:00Z")
    assert len(publish.calls) == 2
    assert publish.calls[1][1].startswith("lu-disk-watermark:")
    assert publish.calls[1][1] != key


def test_the_disk_is_reported_at_80_and_again_at_85_percent(tmp_path: Path) -> None:
    """Defect class (#3080): the disk filled from 80 to 85 percent with nobody told."""
    publish = _Recorder()
    for hour, used in ((1, 80.0), (2, 82.0), (3, 85.0), (4, 86.0)):
        _run(tmp_path, used, publish, f"2026-12-20T0{hour}:00:00Z")
    assert ["notice level of 80%" in text for text, _ in publish.calls] == [True, False]
    assert "reap watermark of 85%" in publish.calls[1][0]

    assert "alerts re-armed" in _run(tmp_path, 79.0, publish, "2026-12-20T05:00:00Z")
    _run(tmp_path, 81.0, publish, "2026-12-20T06:00:00Z")
    assert len(publish.calls) == 3


def _census(tmp_path: Path, monkeypatch, at: float, sizes: dict[str, float], other: float | None = None) -> None:
    """Install one census run, a minute old: its settings file and the textfile it wrote.

    ``other`` is the size of a category on a second disk; ``/proc`` stands in for it, a device of its own.
    """
    monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: at + 60))
    monkeypatch.setattr(adm, "worktrees_disk_path", lambda: Path("/"))
    prom = tmp_path / "census.prom"
    prom.write_text(
        f'lu_disk_census_last_run_timestamp_seconds{{server="host-a"}} {at}\n'
        + "".join(
            f'lu_disk_census_category_bytes{{category="{name}",filesystem="root",server="host-a"}} {gib * _GIB}\n'
            for name, gib in sizes.items()
        )
        + ("" if other is None else
           f'lu_disk_census_category_bytes{{category="dumps",filesystem="other",server="host-a"}} {other * _GIB}\n')
    )
    settings = tmp_path / "census.json"
    settings.write_text(json.dumps({
        "schema": "disk-census.settings.v1", "server": "host-a", "prom_out": str(prom),
        "filesystems": [{"name": "root", "path": "/", "categories": [
            {"name": name, "paths": [f"/srv/{name}"]} for name in ("records", "scratch", "caches", "tools")
        ]}, {"name": "other", "path": "/proc", "categories": [{"name": "dumps", "paths": ["/proc/dumps"]}]}],
    }))
    settings.chmod(0o600)
    monkeypatch.setenv("LU_DISK_CENSUS_SETTINGS", str(settings))


def test_the_alert_names_the_directories_that_grew_most(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3080): a full-disk alert that does not say what filled the disk."""
    publish, hour = _Recorder(), 3600
    _census(tmp_path, monkeypatch, 1_000_000, {"records": 10, "scratch": 5, "caches": 9, "tools": 1})
    _run(tmp_path, 70.0, publish, "t1")
    _census(tmp_path, monkeypatch, 1_000_000 + 6 * hour, {"records": 12, "scratch": 13.5, "caches": 8, "tools": 1})
    _run(tmp_path, 81.0, publish, "t2")

    text = publish.calls[0][0]
    assert "Largest growth in the last day:\n- scratch +8.5 GiB in 6 h, now 13.5 GiB (/srv/scratch)\n- records +2.0 GiB" in text
    assert "caches" not in text and "tools" not in text  # shrank, unchanged

    # A day later only runs inside the window remain, so the history cannot grow without bound.
    _census(tmp_path, monkeypatch, 1_000_000 + 48 * hour, {"records": 12, "scratch": 1, "caches": 8, "tools": 1})
    _run(tmp_path, 81.0, publish, "t3")
    assert len(json.loads((tmp_path / "state" / watermark.GROWTH_NAME).read_text())["samples"]) == 1


@pytest.mark.parametrize(("full", "expected"), [
    ("/", "Largest growth in the last day:\n- records +2.0 GiB"),
    ("/proc", "Largest growth in the last day:\n- dumps +40.0 GiB"),
    ("/sys", "Largest growth: unknown, the disk census has no figures for this filesystem."),
])
def test_growth_is_named_only_for_the_disk_that_is_full(tmp_path: Path, monkeypatch, full: str, expected: str) -> None:
    """Defect class (#3080): a category on another disk named as the cause of this disk's alert."""
    publish = _Recorder()
    _census(tmp_path, monkeypatch, 1_000_000, {"records": 10}, other=10)
    _run(tmp_path, 70.0, publish, "t1")
    _census(tmp_path, monkeypatch, 1_003_600, {"records": 12}, other=50)
    monkeypatch.setattr(adm, "worktrees_disk_path", lambda: Path(full))
    _run(tmp_path, 81.0, publish, "t2")

    text = publish.calls[0][0]
    assert expected in text
    assert [name for name in ("records", "dumps") if name in text] == [n for n in ("records", "dumps") if n in expected]


@pytest.mark.parametrize(("runs", "expected"), [
    # The oldest run finished nothing on this disk; a later one did.
    ([{}, {"records": 5}, {"records": 12}], "- records +7.0 GiB in 1 h"),
    # The oldest run finished one category of two.
    ([{"caches": 1}, {"caches": 1, "records": 5}, {"caches": 1, "records": 12}], "- records +7.0 GiB in 1 h"),
    # The newest run did not finish the category that may have grown.
    ([{"caches": 1, "records": 5}, {"caches": 1}], "- unknown for records, scratch, tools, unclassified: no two complete"),
    ([{}, {"records": 12}], "Largest growth: unknown until a second census run."),
    ([{"records": 5}, {}], "Largest growth: unknown, the disk census has no figures"),
])
def test_a_partial_census_is_never_reported_as_no_growth(tmp_path: Path, monkeypatch, runs, expected: str) -> None:
    """Defect class (#3080): an unfinished category read as "none" while it was filling the disk."""
    publish = _Recorder()
    for hour, sizes in enumerate(runs):
        _census(tmp_path, monkeypatch, 1_000_000 + hour * 3600, sizes, other=10)
        _run(tmp_path, 81.0 if hour == len(runs) - 1 else 70.0, publish, "t")
    assert expected in publish.calls[0][0] and "- none" not in publish.calls[0][0]


def test_unfinished_unclassified_walk_is_unknown_even_when_configured_sizes_are_flat(tmp_path, monkeypatch):
    sizes = dict.fromkeys(("records", "scratch", "caches", "tools"), 1)
    publish = _Recorder()
    _census(tmp_path, monkeypatch, 1_000_000, {**sizes, "unclassified": 5})
    _run(tmp_path, 70.0, publish, "t1")
    _census(tmp_path, monkeypatch, 1_003_600, sizes)
    _run(tmp_path, 81.0, publish, "t2")

    text = publish.calls[0][0]
    assert "- none" not in text
    assert "unknown for unclassified" in text


@pytest.mark.parametrize("damage", ["missing", "no-run", "bad-history"])
def test_an_unreadable_census_never_stops_the_alert(tmp_path: Path, monkeypatch, damage: str) -> None:
    """Defect class (#3080): the growth detail failing and taking the disk alert down with it."""
    _census(tmp_path, monkeypatch, 1_000_000, {"records": 10})
    if damage == "missing":
        (tmp_path / "census.prom").unlink()
    elif damage == "no-run":
        (tmp_path / "census.prom").write_text("")
    else:
        (tmp_path / "state").mkdir()
        (tmp_path / "state" / watermark.GROWTH_NAME).write_text('{"samples": [{"at": "soon"}]}')
    publish = _Recorder()
    _run(tmp_path, 86.0, publish, "t1")
    assert "Largest growth: unknown" in publish.calls[0][0] and "reap watermark of 85%" in publish.calls[0][0]


def test_growth_returns_after_a_damaged_history(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3080): one damaged row made every later run report unknown growth."""
    (tmp_path / "state").mkdir()
    history = tmp_path / "state" / watermark.GROWTH_NAME
    damaged = ['"x"', '{"at": "soon"}', '{"at": 999000}', '{"at": 999000, "bytes": {"root/records": "big"}}',
               f'{{"at": 999000, "bytes": {{"root/records": 1{"0" * 400}}}}}']
    history.write_text(f'{{"samples": [{", ".join(damaged)}]}}')
    publish = _Recorder()
    _census(tmp_path, monkeypatch, 1_000_000, {"records": 10})
    _run(tmp_path, 70.0, publish, "t1")
    _census(tmp_path, monkeypatch, 1_003_600, {"records": 12})
    _run(tmp_path, 81.0, publish, "t2")
    assert "Largest growth in the last day:\n- records +2.0 GiB in 1 h" in publish.calls[0][0]


def test_a_census_that_stopped_is_not_reported_as_current_growth(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3080): growth from days ago named as the cause of today's alert."""
    publish = _Recorder()
    for at, gib in ((1_000_000, 10), (1_003_600, 12)):
        _census(tmp_path, monkeypatch, at, {"records": gib})
        _run(tmp_path, 70.0, publish, "t1")
    monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: 1_003_600 + 72 * 3600))
    _run(tmp_path, 81.0, publish, "t2")
    assert "unknown, the last disk census is 72 h old" in publish.calls[0][0] and "records" not in publish.calls[0][0]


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
    assert json.loads(state.read_text()) == {"state": "above", "since_utc": "first-at"}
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

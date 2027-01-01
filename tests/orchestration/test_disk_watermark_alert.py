"""Once-per-crossing disk watermark alerts for each host and active hygiene owner (#10871, #3080, #3198)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lu_machinery import state_paths
from lu_machinery.orchestration import backup_failure_alert as alerts
from lu_machinery.orchestration import deleted_files
from lu_machinery.orchestration import disk_watermark_alert as watermark
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup
from tests.helpers.product_tree import configured_roots as configured_roots

pytestmark = pytest.mark.usefixtures("configured_roots")

_GIB = 1024**3
_LIMITS = adm.Thresholds(max_live_write_workers=2, min_mem_available_gib=3.5, max_load_per_cpu=1.5)


@pytest.fixture(autouse=True)
def isolated_process_scan(monkeypatch):
    monkeypatch.setattr(deleted_files, "report", lambda disk: "Deleted files: PID 42")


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


class _RecipientRecorder:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []
        self.fail = fail

    def __call__(self, message: str, key: str, recipients: tuple[str, ...]) -> None:
        if self.fail:
            raise alerts.AlertError("fleet_comms publish exited 1: plane unavailable")
        self.calls.append((message, key, recipients))


def _run(tmp_path: Path, used: float, publish: _Recorder, stamp: str, *, limits: adm.Thresholds = _LIMITS) -> str:
    return watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=limits, probe=_disk(used), publish=publish, now=stamp
    )


def _setup_hygiene_lease(
    project_root: Path,
    *,
    stream_id: str = "epic:6943",
    holder_agent: str = "codex",
    holder_harness: str = "dispatch-turn",
    holder_task_id: str | None = "turn-hygiene-heldout",
    holder_nonce: str | None = "a" * 32,
    task_status: str | None = "running",
    task_stream: str | None = "epic:6943",
    settling_at: str | None = None,
    liveness: str | None = None,
    expires_delta: timedelta = timedelta(hours=1),
    now: datetime | None = None,
) -> tuple[Path, Path]:
    """Create an isolated session_streams SQLite DB and optional task record under ``project_root``."""
    from lu_machinery.session_streams.db import DEFAULT_RELATIVE_DATABASE, SessionStreamDatabase
    from lu_machinery.session_streams.model import LeaseHolder
    from lu_machinery.session_streams.store import SessionStreamStore

    base_now = now or datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    db_path = project_root / DEFAULT_RELATIVE_DATABASE
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = SessionStreamStore(SessionStreamDatabase(db_path))
    holder = LeaseHolder(
        agent=holder_agent,
        harness=holder_harness,
        instance_id=holder_nonce or "seat-instance-1",
        task_id=holder_task_id if holder_harness == "dispatch-turn" else None,
        process_id=12345,
        host_id="host-a",
    )
    if expires_delta.total_seconds() <= 0:
        open_at = base_now + expires_delta - timedelta(seconds=3600)
        ttl_s = 3600
    else:
        open_at = base_now
        ttl_s = max(60, int(expires_delta.total_seconds()))
    store.open_session(
        stream_id=stream_id,
        holder=holder,
        lineage_id="hygiene-test-lineage",
        ttl_seconds=ttl_s,
        now=open_at,
    )

    tasks_dir = state_paths.tasks_dir(project_root)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    if holder_task_id and task_status is not None:
        record: dict[str, object] = {
            "task_id": holder_task_id,
            "run_nonce": holder_nonce or "a" * 32,
            "status": task_status,
            "agent": holder_agent,
            "mode": "workspace-write",
            "started_at": base_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if task_stream is not None:
            record["orchestrator"] = {"stream": task_stream}
        if settling_at is not None:
            record["settling_at"] = settling_at
        if liveness is not None:
            record["liveness"] = liveness
        (tasks_dir / f"{holder_task_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return db_path, tasks_dir


def _install_isolated_authority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, state_root_dir: Path) -> Path:
    """Redirect Fleet Comms CLI calls to an isolated AuthorityService inside ``tmp_path``."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_dir.chmod(0o700)
    root = tmp_path / "authority"
    with AuthorityService(root=root) as service:
        service.create_channel("cto")
    sandbox_ctx = tmp_path / "sandbox-state.v1.json"
    sandbox_ctx.write_text(
        json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(state_root_dir.resolve())}),
        encoding="utf-8",
    )
    sandbox_ctx.chmod(0o600)
    real_run = subprocess.run

    def isolated_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        assert command[0] == sys.executable
        assert command[1:4] == ["-I", "-m", "lu_machinery.fleet_comms"]
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": os.environ.get("HOME", str(tmp_path)),
            "LU_CONFIG_DIR": str(config_dir),
            "LU_HOST_CONTEXT": str(sandbox_ctx),
        }
        return real_run(
            [sys.executable, *command[1:], "--root", str(root)],
            **{**kwargs, "cwd": state_root_dir, "env": env},
        )

    monkeypatch.setattr(watermark.subprocess, "run", isolated_run)
    monkeypatch.setattr(alerts.subprocess, "run", isolated_run)
    return root


def test_alerts_once_per_crossing_and_rearms_after_falling_below(tmp_path: Path) -> None:
    """Defect class (#10871, #3198): duplicate alerts while above watermark or failing to re-arm below 75%."""
    publish = _Recorder()

    assert "below the notice level" in _run(tmp_path, 74.9, publish, "2026-10-16T01:00:00Z")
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


def test_the_disk_is_reported_before_80_and_again_at_85_percent(tmp_path: Path) -> None:
    """Defect class (#3080, #3198 AC-06): disk crossing 75% (before 80%) silent, or high-water 85% suppressed."""
    publish = _Recorder()
    for hour, used in ((1, 75.0), (2, 79.9), (3, 82.0), (4, 85.0), (5, 86.0)):
        _run(tmp_path, used, publish, f"2026-12-20T0{hour}:00:00Z")
    assert ["notice level of 75%" in text for text, _ in publish.calls] == [True, False]
    assert "reap watermark of 85%" in publish.calls[1][0]

    assert "alerts re-armed" in _run(tmp_path, 74.0, publish, "2026-12-20T06:00:00Z")
    _run(tmp_path, 76.5, publish, "2026-12-20T07:00:00Z")
    assert len(publish.calls) == 3
    assert "notice level of 75%" in publish.calls[2][0]


def test_pre_80_warning_enforces_strictly_below_80_even_with_high_alert_pct(tmp_path: Path) -> None:
    """Defect class (#3198 AC-06): misconfigured disk_alert_used_percent >= 80 delays warning until 80%+."""
    publish = _Recorder()
    misconfigured = adm.Thresholds(
        max_live_write_workers=2,
        min_mem_available_gib=3.5,
        max_load_per_cpu=1.5,
        disk_alert_used_percent=82.0,
        disk_reap_used_percent=85.0,
        disk_refuse_used_percent=90.0,
    )
    assert "crossed the notice level" in _run(tmp_path, 76.0, publish, "2026-12-27T01:00:00Z", limits=misconfigured)
    assert len(publish.calls) == 1
    assert "notice level of 75%" in publish.calls[0][0]

    # A stricter configured alert_pct (e.g. 72%) is respected.
    stricter = adm.Thresholds(
        max_live_write_workers=2,
        min_mem_available_gib=3.5,
        max_load_per_cpu=1.5,
        disk_alert_used_percent=72.0,
        disk_reap_used_percent=85.0,
        disk_refuse_used_percent=90.0,
    )
    publish_strict = _Recorder()
    assert "crossed the notice level" in _run(tmp_path / "s2", 72.5, publish_strict, "2026-12-27T01:00:00Z", limits=stricter)
    assert "notice level of 72%" in publish_strict.calls[0][0]


def _census(
    tmp_path: Path,
    monkeypatch,
    at: float,
    sizes: Mapping[str, float],
    other: float | None = None,
    *,
    extra_lines: str = "",
) -> None:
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
        + extra_lines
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
    """Defect class (#3080, #3198): a full-disk alert that does not name the largest measured grower."""
    publish, hour = _Recorder(), 3600
    _census(tmp_path, monkeypatch, 1_000_000, {"records": 10, "scratch": 5, "caches": 9, "tools": 1})
    _run(tmp_path, 70.0, publish, "t1")
    _census(tmp_path, monkeypatch, 1_000_000 + 6 * hour, {"records": 12, "scratch": 13.5, "caches": 8, "tools": 1})
    _run(tmp_path, 77.0, publish, "t2")

    text = publish.calls[0][0]
    assert "Largest measured grower: scratch (+8.5 GiB in 6 h, now 13.5 GiB, /srv/scratch)" in text
    assert "Largest growth in the last day:\n- scratch +8.5 GiB in 6 h, now 13.5 GiB (/srv/scratch)\n- records +2.0 GiB" in text
    assert "caches" not in text and "tools" not in text  # shrank, unchanged

    # A day later only runs inside the window remain, so the history cannot grow without bound.
    _census(tmp_path, monkeypatch, 1_000_000 + 48 * hour, {"records": 12, "scratch": 1, "caches": 8, "tools": 1})
    _run(tmp_path, 77.0, publish, "t3")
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
    _run(tmp_path, 77.0, publish, "t2")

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
        _run(tmp_path, 77.0 if hour == len(runs) - 1 else 70.0, publish, "t")
    assert expected in publish.calls[0][0] and "- none" not in publish.calls[0][0]


def test_unfinished_unclassified_walk_is_unknown_even_when_configured_sizes_are_flat(tmp_path, monkeypatch):
    sizes = dict.fromkeys(("records", "scratch", "caches", "tools"), 1)
    publish = _Recorder()
    _census(tmp_path, monkeypatch, 1_000_000, {**sizes, "unclassified": 5})
    _run(tmp_path, 70.0, publish, "t1")
    _census(tmp_path, monkeypatch, 1_003_600, sizes)
    _run(tmp_path, 77.0, publish, "t2")

    text = publish.calls[0][0]
    assert "- none" not in text
    assert "unknown for unclassified" in text


def test_fewer_shared_copies_are_not_growth_of_unmeasured_space(tmp_path, monkeypatch):
    """Defect class: deleting a copy that shares blocks is reported as growth of unmeasured space."""
    publish = _Recorder()
    for hour, (scratch, remainder) in enumerate(((20, -10), (15, -5))):
        _census(tmp_path, monkeypatch, 1_000_000 + hour * 3600, {"records": 10 + hour, "scratch": scratch}, extra_lines=(
            'lu_disk_census_filesystem_complete{filesystem="root",reason="none"} 1\n'
            f'lu_disk_census_filesystem_unmeasured_bytes{{filesystem="root"}} {remainder * _GIB}\n'
        ))
        _run(tmp_path, 77 if hour else 70, publish, "t")
    text = publish.calls[0][0]
    assert "- records +1.0 GiB" in text
    assert "unmeasured space" not in text


@pytest.mark.parametrize("reason", ["unmeasured_over_tolerance", "time_budget_exceeded"])
def test_unmeasured_jump_outranks_logs_only_after_finished_walks(tmp_path, monkeypatch, reason):
    publish = _Recorder()
    for hour, gap in enumerate((2, 5, 14, 39)):
        _census(tmp_path, monkeypatch, 1_000_000 + hour * 3600, {"records": 10 + hour}, extra_lines=(
            f'lu_disk_census_filesystem_complete{{filesystem="root",reason="{reason}"}} {int(hour < 2)}\n'
            f'lu_disk_census_filesystem_unmeasured_bytes{{filesystem="root"}} {gap * _GIB}\n'
        ))
        _run(tmp_path, 77 if hour == 3 else 70, publish, "t")
    text = publish.calls[0][0]
    first = "unmeasured space: no two complete" if reason == "time_budget_exceeded" else "unmeasured space +34.0 GiB"
    assert (text.index(first) < text.index("records +3.0 GiB")) == (reason == "unmeasured_over_tolerance")
    assert "Deleted files: PID 42" in text


def test_local_incomplete_filesystem_over_tolerance_never_reports_no_growth(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3198 AC-06): unmeasured_over_tolerance with flat categories reported as '- none'."""
    sizes = dict.fromkeys(("records", "scratch", "caches", "tools", "unclassified"), 1)
    extra = (
        'lu_disk_census_filesystem_complete{filesystem="root",reason="unmeasured_over_tolerance",server="host-a"} 0\n'
        f'lu_disk_census_filesystem_unmeasured_bytes{{filesystem="root",server="host-a"}} {14 * _GIB}\n'
    )
    publish = _Recorder()
    _census(tmp_path, monkeypatch, 1_000_000, sizes, extra_lines=extra)
    _run(tmp_path, 70.0, publish, "t1")
    _census(tmp_path, monkeypatch, 1_003_600, sizes, extra_lines=extra)
    _run(tmp_path, 77.0, publish, "t2")

    text = publish.calls[0][0]
    assert "- none" not in text
    assert "census incomplete (unmeasured_over_tolerance, unmeasured 14.0 GiB)" in text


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
               f'{{"at": 999000, "bytes": {{"root/records": 1{"0" * 400}}}}}',
               '{"at": true, "bytes": {"root/records": 10}}']
    history.write_text(f'{{"samples": [{", ".join(damaged)}]}}')
    publish = _Recorder()
    _census(tmp_path, monkeypatch, 1_000_000, {"records": 10})
    _run(tmp_path, 70.0, publish, "t1")
    _census(tmp_path, monkeypatch, 1_003_600, {"records": 12})
    _run(tmp_path, 77.0, publish, "t2")
    assert "Largest growth in the last day:\n- records +2.0 GiB in 1 h" in publish.calls[0][0]


def test_a_census_that_stopped_is_not_reported_as_current_growth(tmp_path: Path, monkeypatch) -> None:
    """Defect class (#3080): growth from days ago named as the cause of today's alert."""
    publish = _Recorder()
    for at, gib in ((1_000_000, 10), (1_003_600, 12)):
        _census(tmp_path, monkeypatch, at, {"records": gib})
        _run(tmp_path, 70.0, publish, "t1")
    monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: 1_003_600 + 72 * 3600))
    _run(tmp_path, 77.0, publish, "t2")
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


@pytest.mark.parametrize("registry_available", [True, False], ids=["registry-available", "registry-unavailable"])
def test_disk_warning_reaches_the_lead_named_in_the_fleet_hygiene_roster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_available: bool
) -> None:
    """The Fleet hygiene lead receives the warning even when the issue-stream registry is unavailable."""
    from lu_machinery.api.session_streams_router import _coordinator_roster, _expected_coordinators
    from lu_machinery.orchestration import issue_stream_audit

    roster = _coordinator_roster()
    assert roster is not None and _expected_coordinators(roster)
    (hygiene_anchor,) = (anchor for anchor, area in roster.items() if area["name"] == "Technical debt and hygiene")
    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    _setup_hygiene_lease(tmp_path, stream_id=hygiene_anchor, task_stream=hygiene_anchor, now=now)

    def registry_unavailable() -> dict[str, list[int]]:
        raise OSError("issue-stream registry unavailable")

    if not registry_available:
        monkeypatch.setattr(issue_stream_audit, "load_registry", registry_unavailable)
    recorder = _RecipientRecorder()
    watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=_LIMITS, probe=_disk(75.0), publish_to=recorder, now=now.isoformat()
    )
    assert [recipients for _, _, recipients in recorder.calls] == [("turn-hygiene-heldout",)]


def test_active_hygiene_turn_receives_pre_80_warning_and_reap_preserves_cto_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (#3198 AC-06): pre-80% warning sent only to CTO or reap alert dropping CTO/owner visibility."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    _setup_hygiene_lease(tmp_path, holder_task_id="turn-hygiene-heldout", now=now)
    authority_root = _install_isolated_authority(tmp_path, monkeypatch, state_root_dir=tmp_path)
    _census(tmp_path, monkeypatch, 1_000_000, {"records": 10, "scratch": 4})
    watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=_LIMITS, probe=_disk(68.0), now="2026-12-27T12:00:00Z"
    )
    _census(tmp_path, monkeypatch, 1_007_200, {"records": 11, "scratch": 15})

    # Pre-80% crossing (76.0%): goes directly to active hygiene owner on channel cto.
    res_notice = watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=_LIMITS, probe=_disk(76.0), now="2026-12-27T12:10:00Z"
    )
    assert "reported to turn-hygiene-heldout on the cto channel" in res_notice

    # Repeat reading at 79.0% stays quiet (duplicate suppression).
    res_dup = watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=_LIMITS, probe=_disk(79.0), now="2026-12-27T12:20:00Z"
    )
    assert "already reported" in res_dup

    # High-water reap crossing (85.5%): delivers atomically to both active hygiene owner and claude-cto.
    res_reap = watermark.check_and_alert(
        tmp_path / "state", tmp_path, limits=_LIMITS, probe=_disk(85.5), now="2026-12-27T12:30:00Z"
    )
    assert "turn-hygiene-heldout, claude-cto" in res_reap

    with AuthorityService(root=authority_root) as service:
        rows = service._conn.execute(
            "SELECT recipient, message_id FROM authority_deliveries ORDER BY rowid"
        ).fetchall()
        msg_ids = list(dict.fromkeys(row["message_id"] for row in rows))
        assert len(msg_ids) == 2
        first_recipients = [row["recipient"] for row in rows if row["message_id"] == msg_ids[0]]
        second_recipients = sorted(row["recipient"] for row in rows if row["message_id"] == msg_ids[1])
        assert first_recipients == ["turn-hygiene-heldout"]
        assert second_recipients == ["claude-cto", "turn-hygiene-heldout"]

        first_body = service.read_message_body(msg_ids[0])
        second_body = service.read_message_body(msg_ids[1])
        assert "WARNING: at or above the notice level of 75% (before 80%)" in first_body
        assert "Largest measured grower: scratch (+11.0 GiB in 2 h, now 15.0 GiB, /srv/scratch)" in first_body
        assert "Owner: turn-hygiene-heldout" in first_body
        assert "ALERT: still at or above the reap watermark of 85%" in second_body
        assert "Routed to: turn-hygiene-heldout, claude-cto" in second_body


@pytest.mark.parametrize(
    ("case", "kwargs", "expected_recipient", "expected_active"),
    [
        (
            "legacy-seat",
            {"holder_harness": "tmux-launcher", "holder_agent": "codex", "holder_task_id": None, "task_status": None},
            "codex-infra",
            True,
        ),
        (
            "expired-lease",
            {"expires_delta": timedelta(minutes=-5)},
            "claude-cto",
            False,
        ),
        (
            "settled-turn",
            {"task_status": "done"},
            "claude-cto",
            False,
        ),
        (
            "settling-turn",
            {"settling_at": "2026-12-27T12:00:00Z"},
            "claude-cto",
            False,
        ),
        (
            "dead-turn",
            {"liveness": "dead"},
            "claude-cto",
            False,
        ),
        (
            "wrong-stream-turn",
            {"task_stream": "epic:7994"},
            "claude-cto",
            False,
        ),
    ],
)
def test_hygiene_owner_routing_handles_legacy_seat_and_falls_back_to_cto(
    tmp_path: Path,
    case: str,
    kwargs: dict[str, Any],
    expected_recipient: str,
    expected_active: bool,
) -> None:
    """Defect class (#3198 AC-06): stale/settled/wrong-stream owner hijacks or drops disk warnings."""
    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    _setup_hygiene_lease(tmp_path, now=now, **kwargs)
    route = watermark.resolve_hygiene_owner(tmp_path, now=now)
    assert route.recipient == expected_recipient, case
    assert route.active_hygiene_owner is expected_active, case

    # When fallback is claude-cto, high-water reap must deduplicate to 1 recipient (never 2).
    if not expected_active:
        recorder = _RecipientRecorder()
        watermark.check_and_alert(
            tmp_path / "state",
            tmp_path,
            limits=_LIMITS,
            probe=_disk(86.0),
            publish_to=recorder,
            now="2026-12-27T12:00:00Z",
        )
        assert len(recorder.calls) == 1
        assert recorder.calls[0][2] == ("claude-cto",)


def test_missing_or_corrupt_session_streams_db_falls_back_safely_to_cto(tmp_path: Path) -> None:
    """Defect class (#3198 AC-06): missing or corrupt session-stream DB crashes or silences disk alerts."""
    from lu_machinery.session_streams.db import DEFAULT_RELATIVE_DATABASE

    # Missing DB falls back cleanly.
    recorder = _RecipientRecorder()
    watermark.check_and_alert(
        tmp_path / "s1", tmp_path, limits=_LIMITS, probe=_disk(76.0), publish_to=recorder, now="2026-12-27T12:00:00Z"
    )
    assert recorder.calls[0][2] == ("claude-cto",)
    assert "fallback: session_streams_unavailable" in recorder.calls[0][0]

    # Corrupt DB also falls back cleanly.
    db_path = tmp_path / DEFAULT_RELATIVE_DATABASE
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_text("not a sqlite db", encoding="utf-8")
    recorder2 = _RecipientRecorder()
    watermark.check_and_alert(
        tmp_path / "s2", tmp_path, limits=_LIMITS, probe=_disk(76.0), publish_to=recorder2, now="2026-12-27T12:00:00Z"
    )
    assert recorder2.calls[0][2] == ("claude-cto",)
    assert "fallback: session_streams_unreadable" in recorder2.calls[0][0]


def test_midflight_settled_hygiene_owner_refusal_falls_back_to_cto_without_losing_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (#3198 AC-06): hygiene turn settling mid-flight wedges alert on recipient_settled."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    _, tasks_dir = _setup_hygiene_lease(tmp_path, holder_task_id="turn-hygiene-raced", now=now)
    authority_root = _install_isolated_authority(tmp_path, monkeypatch, state_root_dir=tmp_path)

    # Settle the turn in the task store right after owner resolution succeeds (simulated via owner_resolver).
    settled_record = json.loads((tasks_dir / "turn-hygiene-raced.json").read_text(encoding="utf-8"))
    settled_record["status"] = "done"
    (tasks_dir / "turn-hygiene-raced.json").write_text(json.dumps(settled_record), encoding="utf-8")

    stale_route = watermark.OwnerRoute(
        recipient="turn-hygiene-raced", active_hygiene_owner=True, stream_id="epic:5703", reason="active_hygiene_turn"
    )
    result = watermark.check_and_alert(
        tmp_path / "state",
        tmp_path,
        limits=_LIMITS,
        probe=_disk(77.0),
        owner_resolver=lambda: stale_route,
        now="2026-12-27T12:05:00Z",
    )
    assert "reported to the cto channel" in result
    assert not (tmp_path / "state" / (watermark.STATE_NAME + ".pending")).exists()
    assert json.loads((tmp_path / "state" / watermark.STATE_NAME).read_text())["recipients"] == ["claude-cto"]

    with AuthorityService(root=authority_root) as service:
        rows = service._conn.execute("SELECT recipient, message_id FROM authority_deliveries").fetchall()
        assert len(rows) == 1
        assert rows[0]["recipient"] == "claude-cto"
        body = service.read_message_body(rows[0]["message_id"])
        assert "Fallback delivery: original recipient(s) turn-hygiene-raced unavailable; routed to claude-cto." in body


def test_each_host_alerts_independently_with_largest_grower_and_duplicate_suppression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (#3198 AC-06): second host or second filesystem ignored, or hosts suppress each other's alerts."""
    t0 = 1_700_000_000.0
    t1 = t0 + 3 * 3600
    t2 = t0 + 4 * 3600
    t3 = t0 + 5 * 3600
    t4 = t0 + 6 * 3600

    # Held-out Prometheus vectors for server-1 (local) and server-2 (remote, root + data + decoy rootfs mount).
    def make_vectors(
        at: float,
        *,
        s2_root_pct: float,
        s2_root_cats: dict[str, float],
        s2_data_pct: float,
        s2_data_cats: dict[str, float],
    ) -> dict[str, list[dict[str, object]]]:
        s2_total = 500 * _GIB
        s2_avail = round(s2_total * (100.0 - s2_root_pct) / 100.0)
        s2_data_total = 200 * _GIB
        s2_data_used = round(s2_data_total * s2_data_pct / 100.0)
        census_rows: list[dict[str, object]] = [
            {"metric": {"__name__": "lu_disk_census_last_run_timestamp_seconds", "server": "server-1"}, "value": [at, str(at)]},
            {"metric": {"__name__": "lu_disk_census_last_run_timestamp_seconds", "server": "server-2"}, "value": [at, str(at)]},
            # server-1 root (should be skipped in fleet_samples because local_host/root is handled locally)
            {"metric": {"__name__": "lu_disk_census_filesystem_size_bytes", "server": "server-1", "filesystem": "root"}, "value": [at, str(400 * _GIB)]},
            {"metric": {"__name__": "lu_disk_census_filesystem_used_bytes", "server": "server-1", "filesystem": "root"}, "value": [at, str(350 * _GIB)]},
            {"metric": {"__name__": "lu_disk_census_filesystem_complete", "server": "server-1", "filesystem": "root", "reason": "none"}, "value": [at, "1"]},
            # server-2 root
            {"metric": {"__name__": "lu_disk_census_filesystem_size_bytes", "server": "server-2", "filesystem": "root"}, "value": [at, str(s2_total)]},
            {"metric": {"__name__": "lu_disk_census_filesystem_used_bytes", "server": "server-2", "filesystem": "root"}, "value": [at, str(s2_total - s2_avail)]},
            {"metric": {"__name__": "lu_disk_census_filesystem_complete", "server": "server-2", "filesystem": "root", "reason": "none"}, "value": [at, "1"]},
            # server-2 data
            {"metric": {"__name__": "lu_disk_census_filesystem_size_bytes", "server": "server-2", "filesystem": "data"}, "value": [at, str(s2_data_total)]},
            {"metric": {"__name__": "lu_disk_census_filesystem_used_bytes", "server": "server-2", "filesystem": "data"}, "value": [at, str(s2_data_used)]},
            {"metric": {"__name__": "lu_disk_census_filesystem_complete", "server": "server-2", "filesystem": "data", "reason": "none"}, "value": [at, "1"]},
        ]
        for cat, gib in s2_root_cats.items():
            census_rows.append({"metric": {"__name__": "lu_disk_census_category_complete", "server": "server-2", "filesystem": "root", "category": cat}, "value": [at, "1"]})
            census_rows.append({"metric": {"__name__": "lu_disk_census_category_bytes", "server": "server-2", "filesystem": "root", "category": cat}, "value": [at, str(round(gib * _GIB))]})
        for cat, gib in s2_data_cats.items():
            census_rows.append({"metric": {"__name__": "lu_disk_census_category_complete", "server": "server-2", "filesystem": "data", "category": cat}, "value": [at, "1"]})
            census_rows.append({"metric": {"__name__": "lu_disk_census_category_bytes", "server": "server-2", "filesystem": "data", "category": cat}, "value": [at, str(round(gib * _GIB))]})
        fs_rows: list[dict[str, object]] = [
            # Decoy tiny rootfs mount on server-2 must NOT corrupt the real ext4 root mount reading.
            {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node_remote", "instance": "peer:9100", "host": "server-2", "device": "rootfs", "fstype": "rootfs"}, "value": [at, str(10 * _GIB)]},
            {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node_remote", "instance": "peer:9100", "host": "server-2", "device": "rootfs", "fstype": "rootfs"}, "value": [at, str(9 * _GIB)]},
            {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node_remote", "instance": "peer:9100", "host": "server-2", "device": "/dev/vda1", "fstype": "ext4"}, "value": [at, str(s2_total)]},
            {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node_remote", "instance": "peer:9100", "host": "server-2", "device": "/dev/vda1", "fstype": "ext4"}, "value": [at, str(s2_avail)]},
        ]
        return {watermark._FLEET_CENSUS_QUERY: census_rows, watermark._FLEET_ROOT_FS_QUERY: fs_rows}

    owner = watermark.OwnerRoute(recipient="turn-hygiene-fleet", active_hygiene_owner=True, stream_id="epic:5703", reason="active_hygiene_turn")
    recorder = _RecipientRecorder()

    def run_step(at: float, stamp: str, local_pct: float, **s2_kwargs: object) -> str:
        monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: at + 60))
        vecs = make_vectors(at, **s2_kwargs)  # type: ignore[arg-type]
        return watermark.check_and_alert(
            tmp_path / "state",
            tmp_path,
            limits=_LIMITS,
            probe=_disk(local_pct),
            publish_to=recorder,
            owner_resolver=lambda: owner,
            fleet_reader=lambda **kw: watermark.read_fleet_disk_samples(
                local_host="server-1",
                local_filesystems={"root"},
                prometheus_vector=lambda q: vecs[q],
            ),
            now=stamp,
        )

    # T0: baseline census, all healthy.
    run_step(t0, "2026-12-27T01:00:00Z", 60.0, s2_root_pct=65.0, s2_root_cats={"scratch": 10, "caches": 20, "unclassified": 5}, s2_data_pct=50.0, s2_data_cats={"logs": 10, "unclassified": 2})
    assert recorder.calls == []

    # T1: server-1 still healthy, server-2/root crosses 77% (before 80%) -> warns active hygiene owner with largest grower.
    run_step(t1, "2026-12-27T04:00:00Z", 62.0, s2_root_pct=77.0, s2_root_cats={"scratch": 22, "caches": 21, "unclassified": 5}, s2_data_pct=55.0, s2_data_cats={"logs": 12, "unclassified": 2})
    assert len(recorder.calls) == 1
    msg1, _, recips1 = recorder.calls[0]
    assert recips1 == ("turn-hygiene-fleet",)
    assert "host server-2 (root filesystem): disk 77.0% used" in msg1
    assert "Largest measured grower: scratch (+12.0 GiB in 3 h, now 22.0 GiB)" in msg1
    assert "peer:9100" not in msg1  # OPSEC: scrape instance never leaks

    # T2: server-2/root still at 78.5% (duplicate suppressed), server-2/data crosses 76% independently.
    run_step(t2, "2026-12-27T05:00:00Z", 62.0, s2_root_pct=78.5, s2_root_cats={"scratch": 25, "caches": 21, "unclassified": 5}, s2_data_pct=76.0, s2_data_cats={"logs": 35, "unclassified": 2})
    assert len(recorder.calls) == 2
    msg2, _, recips2 = recorder.calls[1]
    assert recips2 == ("turn-hygiene-fleet",)
    assert "host server-2 (data filesystem): disk 76.0% used" in msg2
    assert "Largest measured grower: logs (+25.0 GiB in 4 h, now 35.0 GiB)" in msg2

    # T3: server-2/root falls below 75% (re-arms), server-2/data stays above 75% (quiet).
    res3 = run_step(t3, "2026-12-27T06:00:00Z", 62.0, s2_root_pct=72.0, s2_root_cats={"scratch": 10, "caches": 21, "unclassified": 5}, s2_data_pct=77.0, s2_data_cats={"logs": 36, "unclassified": 2})
    assert "server-2/root: disk 72.0% used is below the notice level; alerts re-armed" in res3
    assert "server-2/data: disk 77.0% used is at the notice level; already reported" in res3
    assert len(recorder.calls) == 2

    # T4: server-2/root climbs to 86% (reap watermark) -> alerts BOTH active hygiene owner and claude-cto.
    run_step(t4, "2026-12-27T07:00:00Z", 62.0, s2_root_pct=86.0, s2_root_cats={"scratch": 40, "caches": 21, "unclassified": 5}, s2_data_pct=77.0, s2_data_cats={"logs": 36, "unclassified": 2})
    assert len(recorder.calls) == 3
    msg3, _, recips3 = recorder.calls[2]
    assert recips3 == ("turn-hygiene-fleet", "claude-cto")
    assert "host server-2 (root filesystem): disk 86.0% used" in msg3
    assert "reap watermark of 85%" in msg3


def test_remote_host_warns_safely_when_census_missing_or_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (#3198 AC-06): missing or incomplete census on remote host drops alert or hides missing categories."""
    t0 = 1_700_100_000.0
    t1 = t0 + 3600
    owner = watermark.OwnerRoute(recipient="turn-hygiene-census", active_hygiene_owner=True, stream_id="epic:5703", reason="active_hygiene_turn")
    recorder = _RecipientRecorder()

    # Case 1: server-2 has node_filesystem at 78% and ZERO disk census series.
    monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: t0 + 60))
    missing_census_vecs = {
        watermark._FLEET_CENSUS_QUERY: [],
        watermark._FLEET_ROOT_FS_QUERY: [
            {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node_remote", "instance": "peer:9100", "host": "server-2", "device": "/dev/vda1", "fstype": "ext4"}, "value": [t0, str(500 * _GIB)]},
            {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node_remote", "instance": "peer:9100", "host": "server-2", "device": "/dev/vda1", "fstype": "ext4"}, "value": [t0, str(110 * _GIB)]},
        ],
    }
    watermark.check_and_alert(
        tmp_path / "s_missing",
        tmp_path,
        limits=_LIMITS,
        probe=_disk(50.0),
        publish_to=recorder,
        owner_resolver=lambda: owner,
        fleet_reader=lambda **_kw: watermark.read_fleet_disk_samples(
            local_host="server-1",
            local_filesystems={"root"},
            known_remote_hosts=("server-2",),
            prometheus_vector=lambda q: missing_census_vecs[q],
        ),
        now="2026-12-27T01:00:00Z",
    )
    assert len(recorder.calls) == 1
    msg, _, recips = recorder.calls[0]
    assert recips == ("turn-hygiene-census",)
    assert "host server-2 (root filesystem): disk 78.0% used" in msg
    assert "Largest growth: unknown, the disk census is unavailable (missing)." in msg

    # Case 2: server-2 census timed out: logs completed and grew, scratch has category_complete=0 (must be ignored).
    recorder2 = _RecipientRecorder()
    baseline = watermark.HostDiskSample(
        host="server-2",
        filesystem="root",
        probe=_disk(60.0),
        census_at=t0,
        category_bytes={"logs": 5 * _GIB, "scratch": 10 * _GIB, "unclassified": 2 * _GIB},
        expected_categories=("logs", "scratch", "unclassified"),
        census_complete=True,
    )
    monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: t0 + 60))
    watermark.check_and_alert(
        tmp_path / "s_partial",
        tmp_path,
        limits=_LIMITS,
        probe=_disk(50.0),
        publish_to=recorder2,
        owner_resolver=lambda: owner,
        fleet_samples=[baseline],
        now="2026-12-27T01:00:00Z",
    )
    assert recorder2.calls == []

    monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: t1 + 60))
    partial_vecs = {
        watermark._FLEET_CENSUS_QUERY: [
            {"metric": {"__name__": "lu_disk_census_last_run_timestamp_seconds", "server": "server-2"}, "value": [t1, str(t1)]},
            {"metric": {"__name__": "lu_disk_census_filesystem_size_bytes", "server": "server-2", "filesystem": "root"}, "value": [t1, str(400 * _GIB)]},
            {"metric": {"__name__": "lu_disk_census_filesystem_used_bytes", "server": "server-2", "filesystem": "root"}, "value": [t1, str(round(400 * _GIB * 0.77))]},
            {"metric": {"__name__": "lu_disk_census_filesystem_complete", "server": "server-2", "filesystem": "root", "reason": "time_budget_exceeded"}, "value": [t1, "0"]},
            {"metric": {"__name__": "lu_disk_census_category_complete", "server": "server-2", "filesystem": "root", "category": "logs"}, "value": [t1, "1"]},
            {"metric": {"__name__": "lu_disk_census_category_bytes", "server": "server-2", "filesystem": "root", "category": "logs"}, "value": [t1, str(11 * _GIB)]},
            # scratch marked incomplete (0) even if a stale/bogus bytes gauge were present -> must be excluded.
            {"metric": {"__name__": "lu_disk_census_category_complete", "server": "server-2", "filesystem": "root", "category": "scratch"}, "value": [t1, "0"]},
            {"metric": {"__name__": "lu_disk_census_category_bytes", "server": "server-2", "filesystem": "root", "category": "scratch"}, "value": [t1, str(99 * _GIB)]},
            {"metric": {"__name__": "lu_disk_census_category_complete", "server": "server-2", "filesystem": "root", "category": "unclassified"}, "value": [t1, "0"]},
        ],
        watermark._FLEET_ROOT_FS_QUERY: [],
    }
    watermark.check_and_alert(
        tmp_path / "s_partial",
        tmp_path,
        limits=_LIMITS,
        probe=_disk(50.0),
        publish_to=recorder2,
        owner_resolver=lambda: owner,
        fleet_reader=lambda **_kw: watermark.read_fleet_disk_samples(
            local_host="server-1", local_filesystems={"root"}, prometheus_vector=lambda q: partial_vecs[q]
        ),
        now="2026-12-27T02:00:00Z",
    )
    assert len(recorder2.calls) == 1
    msg2, _, recips2 = recorder2.calls[0]
    assert recips2 == ("turn-hygiene-census",)
    assert "Largest measured grower: logs (+6.0 GiB in 1 h, now 11.0 GiB); census incomplete." in msg2
    assert "unknown for scratch, unclassified: no two complete census figures" in msg2
    assert "census incomplete (time_budget_exceeded)" in msg2
    assert "99.0 GiB" not in msg2


def test_local_root_is_never_double_alerted_when_census_missing_or_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (#3198 F2): missing disk-census.json, non-'root' fs name, or local host label doubles local alert."""
    t0 = 1_700_200_000.0
    monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: t0 + 60))
    monkeypatch.setattr(adm, "worktrees_disk_path", lambda: Path("/"))
    # Point census settings to an absent file so local_filesystems is empty.
    monkeypatch.setenv("LU_DISK_CENSUS_SETTINGS", str(tmp_path / "absent-census.json"))
    owner = watermark.OwnerRoute(recipient="turn-hygiene-f2", active_hygiene_owner=True, stream_id="epic:5703", reason="active_hygiene_turn")
    local_node_vecs = {
        watermark._FLEET_CENSUS_QUERY: [],
        watermark._FLEET_ROOT_FS_QUERY: [
            # Local node_exporter with an opaque host label that differs from local_host must NOT invent a second host.
            {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node", "instance": "localhost:9100", "host": "main-box", "device": "/dev/vda1", "fstype": "ext4"}, "value": [t0, str(400 * _GIB)]},
            {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node", "instance": "localhost:9100", "host": "main-box", "device": "/dev/vda1", "fstype": "ext4"}, "value": [t0, str(92 * _GIB)]},
            # Unknown remote host label not in known_remote_hosts must also be ignored.
            {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node_remote", "instance": "rogue:9100", "host": "rogue-box", "device": "/dev/vda1", "fstype": "ext4"}, "value": [t0, str(400 * _GIB)]},
            {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node_remote", "instance": "rogue:9100", "host": "rogue-box", "device": "/dev/vda1", "fstype": "ext4"}, "value": [t0, str(92 * _GIB)]},
        ],
    }
    recorder = _RecipientRecorder()
    watermark.check_and_alert(
        tmp_path / "state_absent",
        tmp_path,
        limits=_LIMITS,
        probe=_disk(77.0),
        publish_to=recorder,
        owner_resolver=lambda: owner,
        fleet_reader=lambda **kw: watermark.read_fleet_disk_samples(
            local_host="server-1",
            local_filesystems=kw["local_filesystems"],
            known_remote_hosts=("server-2",),
            prometheus_vector=lambda q: local_node_vecs[q],
        ),
        now="2026-12-27T01:00:00Z",
    )
    assert len(recorder.calls) == 1
    assert "on the .worktrees filesystem" in recorder.calls[0][0]
    assert "main-box" not in recorder.calls[0][0]

    # Case (b): census names '/' as 'system' (not 'root'): local_filesystems={'system'}, still only ONE alert.
    prom = tmp_path / "system.prom"
    prom.write_text(
        f'lu_disk_census_last_run_timestamp_seconds{{server="server-1"}} {t0}\n'
        f'lu_disk_census_category_bytes{{category="scratch",filesystem="system",server="server-1"}} {10 * _GIB}\n',
        encoding="utf-8",
    )
    settings = tmp_path / "system-census.json"
    settings.write_text(
        json.dumps({
            "schema": "disk-census.settings.v1",
            "server": "server-1",
            "prom_out": str(prom),
            "filesystems": [{"name": "system", "path": "/", "categories": [{"name": "scratch", "paths": ["/srv/scratch"]}]}],
        }),
        encoding="utf-8",
    )
    settings.chmod(0o600)
    monkeypatch.setenv("LU_DISK_CENSUS_SETTINGS", str(settings))
    recorder2 = _RecipientRecorder()
    watermark.check_and_alert(
        tmp_path / "state_renamed",
        tmp_path,
        limits=_LIMITS,
        probe=_disk(77.0),
        publish_to=recorder2,
        owner_resolver=lambda: owner,
        fleet_reader=lambda **kw: watermark.read_fleet_disk_samples(
            local_host="server-1",
            local_filesystems=kw["local_filesystems"],
            known_remote_hosts=("server-2",),
            prometheus_vector=lambda q: local_node_vecs[q],
        ),
        now="2026-12-27T01:00:00Z",
    )
    assert len(recorder2.calls) == 1
    assert "on the .worktrees filesystem" in recorder2.calls[0][0]


def test_stale_census_on_non_root_filesystem_is_skipped_and_never_reports_healthy_or_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (#3198 F3): stale census usage on non-root fs evaluated as current healthy or crossing reading."""
    ten_days_ago = 1_700_000_000.0
    now_s = ten_days_ago + 10 * 86400
    monkeypatch.setattr(watermark, "time", SimpleNamespace(time=lambda: now_s))
    owner = watermark.OwnerRoute(recipient="turn-hygiene-f3", active_hygiene_owner=True, stream_id="epic:5703", reason="active_hygiene_turn")

    # Pre-seed an existing 'notice' state on server-2/data so we also prove a stale 60% reading does NOT clear/re-arm it.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    data_state = state_dir / watermark._host_state_name("server-2", "data")
    data_state.write_text(json.dumps({"state": "notice", "since_utc": "2026-12-17T00:00:00Z"}), encoding="utf-8")

    for pct in (60.0, 78.0):
        stale_vecs = {
            watermark._FLEET_CENSUS_QUERY: [
                {"metric": {"__name__": "lu_disk_census_last_run_timestamp_seconds", "server": "server-2"}, "value": [now_s, str(ten_days_ago)]},
                {"metric": {"__name__": "lu_disk_census_filesystem_size_bytes", "server": "server-2", "filesystem": "data"}, "value": [now_s, str(200 * _GIB)]},
                {"metric": {"__name__": "lu_disk_census_filesystem_used_bytes", "server": "server-2", "filesystem": "data"}, "value": [now_s, str(round(200 * _GIB * pct / 100.0))]},
                {"metric": {"__name__": "lu_disk_census_filesystem_complete", "server": "server-2", "filesystem": "data", "reason": "none"}, "value": [now_s, "1"]},
            ],
            watermark._FLEET_ROOT_FS_QUERY: [],
        }
        recorder = _RecipientRecorder()
        def _stale_reader(
            vecs: Mapping[str, list[dict[str, Any]]] = stale_vecs, **_kw: object
        ) -> list[watermark.HostDiskSample]:
            return watermark.read_fleet_disk_samples(
                local_host="server-1", local_filesystems={"root"}, prometheus_vector=lambda q: vecs[q]
            )

        res = watermark.check_and_alert(
            state_dir,
            tmp_path,
            limits=_LIMITS,
            probe=_disk(50.0),
            publish_to=recorder,
            owner_resolver=lambda: owner,
            fleet_reader=_stale_reader,
            now="2026-12-27T01:00:00Z",
        )
        assert "server-2/data: disk watermark alert skipped: disk check skipped (disk census is stale)" in res
        assert "below the notice level" not in res.split("server-2/data:")[1]
        assert recorder.calls == []
        assert json.loads(data_state.read_text())["state"] == "notice"


def test_older_stored_state_and_pending_records_upgrade_without_duplicates(tmp_path: Path) -> None:
    """Defect class (CLASS-FIRST): upgrading state/pending schema breaks existing records or duplicates alerts."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_file = state_dir / watermark.STATE_NAME

    # Legacy state file without "recipients": suppresses duplicate notice, still escalates to reap.
    state_file.write_text(json.dumps({"state": "notice", "since_utc": "2026-12-20T00:00:00Z"}), encoding="utf-8")
    recorder = _RecipientRecorder()
    res = watermark.check_and_alert(
        state_dir, tmp_path, limits=_LIMITS, probe=_disk(78.0), publish_to=recorder, now="2026-12-27T01:00:00Z"
    )
    assert "already reported" in res and recorder.calls == []

    # Legacy pending file without "recipients": replays exact prior message & key to claude-cto.
    pending_file = state_file.with_name(state_file.name + ".pending")
    pending_file.write_text(
        json.dumps({"message": "legacy pending body\n", "key": "lu-disk-watermark:legacykey", "state": {"state": "above", "since_utc": "old"}}),
        encoding="utf-8",
    )
    watermark.check_and_alert(
        state_dir, tmp_path, limits=_LIMITS, probe=_disk(86.0), publish_to=recorder, now="2026-12-27T02:00:00Z"
    )
    assert recorder.calls == [("legacy pending body\n", "lu-disk-watermark:legacykey", ("claude-cto",))]
    assert not pending_file.exists()
    assert json.loads(state_file.read_text()) == {"state": "above", "since_utc": "old"}


def test_scheduled_cleanup_entry_point_routes_pre_80_and_reap_to_active_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (#3198 AC-06): normal scheduled_worktree_cleanup entry point fails to route pre-80% to hygiene owner."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    _setup_hygiene_lease(
        tmp_path,
        holder_task_id="turn-hygiene-entry",
        now=datetime.now(UTC),
        expires_delta=timedelta(hours=2),
    )
    authority_root = _install_isolated_authority(tmp_path, monkeypatch, state_root_dir=tmp_path)
    monkeypatch.setattr(cleanup, "state_root", lambda: tmp_path)
    monkeypatch.setattr(
        cleanup,
        "build_receipt",
        lambda *_a, **_k: {"observed_at": "2026-12-27T12:00:00Z", "summary": {"errors": 0}, "repositories": []},
    )
    monkeypatch.setattr(cleanup, "batch_state_retention_reports", lambda *_a, **_k: [])
    monkeypatch.setattr(cleanup, "sweep_sessions", lambda **_k: {"summary": {"errors": 0}})
    monkeypatch.setattr(adm, "load_thresholds", lambda *_a, **_k: _LIMITS)
    monkeypatch.setattr(alerts, "utc_now", lambda: "2026-12-27T12:15:00Z")
    _census(tmp_path, monkeypatch, 1_000_000, {"scratch": 3})
    monkeypatch.setattr(adm, "probe_disk", lambda: _disk(65.0))
    args = [
        "--apply",
        "--repo-root",
        str(tmp_path),
        "--receipt-dir",
        str(tmp_path / "r"),
        "--alert-state-dir",
        str(tmp_path / "a"),
    ]
    assert cleanup.main(args) == 0

    _census(tmp_path, monkeypatch, 1_003_600, {"scratch": 14})
    monkeypatch.setattr(adm, "probe_disk", lambda: _disk(76.5))
    assert cleanup.main(args) == 0

    with AuthorityService(root=authority_root) as service:
        deliveries = service._conn.execute("SELECT recipient, message_id FROM authority_deliveries").fetchall()
        assert len(deliveries) == 1
        assert deliveries[0]["recipient"] == "turn-hygiene-entry"
        body = service.read_message_body(deliveries[0]["message_id"])
        assert "notice level of 75% (before 80%)" in body
        assert "Largest measured grower: scratch (+11.0 GiB in 1 h, now 14.0 GiB, /srv/scratch)" in body


def test_scheduled_apply_run_alerts_and_a_failed_alert_fails_the_run(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cleanup, "state_root", lambda: tmp_path)
    monkeypatch.setattr(
        cleanup,
        "build_receipt",
        lambda *_a, **_k: {"observed_at": "2026-10-16T00:00:00Z", "summary": {"errors": 0}, "repositories": []},
    )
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

    monkeypatch.setattr(cleanup, "state_root", lambda: tmp_path)
    monkeypatch.setattr(cleanup, "build_receipt", lambda *_a, **_k: {"summary": {"errors": 0}, "repositories": []})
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
    assert json.loads(state.read_text()) == {"state": "above", "since_utc": "first-at", "recipients": ["claude-cto"]}
    assert state.stat().st_mode & 0o777 == 0o600
    assert not pending.exists()

    with AuthorityService(root=root) as service:
        assert service._conn.execute("SELECT COUNT(*) FROM authority_deliveries").fetchone()[0] == 1


@pytest.mark.parametrize("recipients", [(alerts.RECIPIENT,), ("turn-hygiene-conflict",)])
def test_recipient_publisher_classifies_exact_idempotency_conflict_without_leaking_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recipients: tuple[str, ...],
) -> None:
    """Defect class (#3170): disk_watermark_alert publisher fails to classify exact key-reuse conflicts cleanly."""
    import hashlib

    publish = watermark.fleet_comms_publisher(tmp_path)

    conflict_cases = [
        "idempotency_key_reused_with_different_payload\n",
        (
            "fleet_comms recipient roster incomplete (slots=0, lanes=1, external=available): "
            "unregistered names are admitted and no subscription or delivery is ended\n"
            "idempotency_key_reused_with_different_payload\n"
        ),
        "fleet_comms recipient roster incomplete\nidempotency_key_reused_with_different_payload\n\n",
    ]
    for stderr in conflict_cases:
        def exact_conflict(
            command: list[str],
            *,
            _stderr: str = stderr,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                command,
                3,
                stdout="secret-stdout-token",
                stderr=_stderr,
            )

        monkeypatch.setattr(watermark.subprocess, "run", exact_conflict)
        monkeypatch.setattr(alerts.subprocess, "run", exact_conflict)
        with pytest.raises(alerts.IdempotencyConflictError) as exc_info:
            publish("body", "lu-kept-run-test", recipients)
        assert isinstance(exc_info.value, alerts.AlertError)
        assert not isinstance(exc_info.value, watermark._RecipientRefusedError)
        assert "idempotency_key_reused_with_different_payload" not in str(exc_info.value)
        assert "secret-stdout-token" not in str(exc_info.value)

    non_conflict_cases = [
        ("publish", 3, "error: idempotency_key_reused_with_different_payload\n"),
        ("publish", 3, "idempotency_key_reused_with_different_payload extra\n"),
        ("publish", 3, "  idempotency_key_reused_with_different_payload\n"),
        ("publish", 3, "idempotency_key_reused_with_different_payload\nchannel_not_found\n"),
        ("publish", 1, "idempotency_key_reused_with_different_payload\n"),
        ("publish", 3, "channel_not_found\n"),
        ("status", 3, "idempotency_key_reused_with_different_payload\n"),
    ]
    for stage, code, stderr in non_conflict_cases:
        def fake_run(
            command: list[str],
            *,
            _stage: str = stage,
            _code: int = code,
            _stderr: str = stderr,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            if _stage == "publish":
                return subprocess.CompletedProcess(command, _code, stdout="secret-stdout", stderr=_stderr)
            if "publish" in command:
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps(
                        {
                            "message_id": "msg-1",
                            "recipient": recipients[0],
                            "sender": alerts.SENDER,
                            "kind": alerts.KIND,
                            "correlation_id": "lu-kept-run-test",
                            "content_sha256": hashlib.sha256(b"body").hexdigest(),
                            "delivery_ids": ["del-1"],
                        }
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(command, _code, stdout="secret-stdout", stderr=_stderr)

        monkeypatch.setattr(watermark.subprocess, "run", fake_run)
        monkeypatch.setattr(alerts.subprocess, "run", fake_run)
        with pytest.raises(alerts.AlertError) as err_info:
            publish("body", "lu-kept-run-test", recipients)
        assert not isinstance(err_info.value, alerts.IdempotencyConflictError)
        assert "idempotency_key_reused_with_different_payload" not in str(err_info.value)
        assert "secret-stdout" not in str(err_info.value)
        assert "channel_not_found" not in str(err_info.value)


def test_real_authority_non_cto_idempotency_conflict_raises_subclass_and_finish_pending_still_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3170): non-CTO Fleet key-reuse conflict must raise IdempotencyConflictError without fallback."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    _setup_hygiene_lease(
        tmp_path,
        holder_task_id="turn-hygiene-conflict",
        now=datetime.now(UTC),
        expires_delta=timedelta(hours=2),
    )
    authority_root = _install_isolated_authority(tmp_path, monkeypatch, state_root_dir=tmp_path)
    publish = watermark.fleet_comms_publisher(tmp_path)
    key = "lu-kept-run-non-cto-conflict"
    publish("first notice", key, ("turn-hygiene-conflict",))

    with pytest.raises(alerts.IdempotencyConflictError) as exc_info:
        publish("changed notice", key, ("turn-hygiene-conflict",))
    assert isinstance(exc_info.value, alerts.AlertError)
    assert "idempotency_key_reused_with_different_payload" not in str(exc_info.value)

    # _finish_pending treats IdempotencyConflictError as an AlertError (never falls back to claude-cto).
    state_path = tmp_path / "state" / watermark.STATE_NAME
    pending_path = state_path.with_name(state_path.name + ".pending")
    alerts.write_state(
        pending_path,
        {
            "message": "changed pending notice",
            "key": key,
            "state": {"state": "notice", "since_utc": "2026-12-27T01:00:00Z", "recipients": ["turn-hygiene-conflict"]},
            "recipients": ["turn-hygiene-conflict"],
        },
    )
    with pytest.raises(alerts.AlertError):
        watermark._finish_pending(state_path, publish)
    assert not state_path.exists() and pending_path.exists()

    with AuthorityService(root=authority_root) as service:
        deliveries = service._conn.execute("SELECT recipient, message_id FROM authority_deliveries").fetchall()
        assert len(deliveries) == 1
        assert deliveries[0]["recipient"] == "turn-hygiene-conflict"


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

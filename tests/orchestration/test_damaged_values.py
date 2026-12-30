"""Regression tests for damaged state in a single record (#3170)."""

import json
from inspect import signature
from types import SimpleNamespace

import pytest

from lu_machinery.api.session_router import _assemble_session
from lu_machinery.orchestration import sources_watchdog as watchdog
from lu_machinery.review import isolation


def test_null_last_restart_closes_reported_incident_after_quiet_time_from_opening(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "hang_diagnostics", lambda: SimpleNamespace(ensure_dump_dir=lambda path: path))
    config = watchdog.Config(dump_dir=tmp_path, apply=True, incident_quiet=60)
    state_path = tmp_path / watchdog.STATE_FILE
    incident = {"id": "reported", "opened": 100, "notified": True, "last_restart": None}
    state_path.write_text(json.dumps({"incident": incident}), encoding="utf-8")
    host = watchdog.Host(probe=lambda *_: (True, "ok"), now=lambda: 159)

    watchdog.run_once(config, host)
    assert watchdog.read_state(state_path)["incident"] == incident
    host.now = lambda: 160
    watchdog.run_once(config, host)
    assert "incident" not in watchdog.read_state(state_path)


@pytest.mark.parametrize("damaged_field", [
    {"created_at_epoch": 10**400},
    {"created_at_epoch": False},
    {"created_at_epoch": float("nan")},
    {"owner_pid": 10**30},
    {"owner_pid_started_at": 10**400},
])
def test_damaged_review_manifest_skips_only_that_root(tmp_path, monkeypatch, damaged_field):
    monkeypatch.setattr(isolation, "_scratch_scan_roots", lambda: [tmp_path])
    damaged = tmp_path / "lu-review-snap-damaged"
    orphan = tmp_path / "lu-review-snap-orphan"
    for root in (damaged, orphan):
        root.mkdir()
        manifest = {
            "schema_version": "lu-review-root-v2",
            "created_at_epoch": 100,
            "owner_pid": 1 if root == damaged else 2,
            "owner_pid_started_at": 1,
        }
        if root == damaged:
            manifest.update(damaged_field)
        (root / isolation.REVIEW_TEMP_ROOT_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(isolation, "_review_temp_orphan_candidates", lambda _: (damaged, orphan))
    probe = isolation._process_is_alive
    monkeypatch.setattr(isolation, "_process_is_alive", lambda pid: pid == 1 if pid <= 2 else probe(pid))
    monkeypatch.setattr(isolation, "_default_process_snapshot", lambda _: SimpleNamespace(started_at=10))

    result = isolation.sweep_review_temp_orphans(now=200)
    assert result["errors"] == 1
    assert result["skipped_roots"] == [damaged.name]
    assert damaged.is_dir()
    assert result["roots_reaped"] == 1
    assert not orphan.exists()


@pytest.mark.parametrize("last_restart", [10**400, False, float("nan")])
def test_damaged_restart_time_reports_damage_and_waits_for_a_fresh_quiet_period(tmp_path, monkeypatch, last_restart):
    monkeypatch.setattr(watchdog, "hang_diagnostics", lambda: SimpleNamespace(ensure_dump_dir=lambda path: path))
    config = watchdog.Config(dump_dir=tmp_path, apply=True, incident_quiet=60)
    state_path = tmp_path / watchdog.STATE_FILE
    incident = {"id": "reported", "opened": 100, "notified": True, "last_restart": last_restart}
    state_path.write_text(json.dumps({"incident": incident}), encoding="utf-8")
    host = watchdog.Host(probe=lambda *_: (True, "ok"), now=lambda: 200.0)

    note = watchdog.run_once(config, host)
    assert "last_restart" in note and "closed" not in note
    assert watchdog.read_state(state_path)["incident"]["id"] == "reported"
    host.now = lambda: 259.0
    watchdog.run_once(config, host)
    assert "incident" in watchdog.read_state(state_path)
    host.now = lambda: 260.0
    assert "closed" in watchdog.run_once(config, host)
    assert "incident" not in watchdog.read_state(state_path)


def test_session_assembly_rejects_missing_project_root_at_call_boundary():
    with pytest.raises(TypeError, match="project_root"):
        signature(_assemble_session).bind("orchestrator")

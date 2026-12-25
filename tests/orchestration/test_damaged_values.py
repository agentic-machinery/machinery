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


def test_overflowing_review_creation_time_skips_and_names_only_damaged_root(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, "_scratch_scan_roots", lambda: [tmp_path])
    damaged = tmp_path / "lu-review-snap-damaged"
    orphan = tmp_path / "lu-review-snap-orphan"
    for root, created in [(damaged, 10**400), (orphan, 100)]:
        root.mkdir()
        manifest = {
            "schema_version": "lu-review-root-v2",
            "created_at_epoch": created,
            "owner_pid": 1,
            "owner_pid_started_at": 1,
        }
        (root / isolation.REVIEW_TEMP_ROOT_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(isolation, "_review_temp_orphan_candidates", lambda _: (damaged, orphan))
    monkeypatch.setattr(isolation, "_process_is_alive", lambda _: False)

    result = isolation.sweep_review_temp_orphans(now=200)
    assert result["errors"] == 1
    assert result["skipped_roots"] == [damaged.name]
    assert damaged.is_dir()
    assert result["roots_reaped"] == 1
    assert not orphan.exists()


def test_session_assembly_rejects_missing_project_root_at_call_boundary():
    with pytest.raises(TypeError, match="project_root"):
        signature(_assemble_session).bind("orchestrator")

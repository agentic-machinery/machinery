"""Tests for packaged and runtime-overridden dispatch admission limits (#2358)."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from lu_machinery import config, config_layer
from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError
from lu_machinery.orchestration import dispatch_admission as adm


def _make_override_dir(tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "override_cfg"
    cfg_dir.mkdir(mode=0o755)
    os.chmod(cfg_dir, 0o755)
    return cfg_dir


def _write_override(cfg_dir: Path, payload: dict) -> Path:
    path = cfg_dir / "admission_limits.yaml"
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    os.chmod(path, 0o644)
    return path


def test_packaged_admission_limits_match_config_constants_and_defaults() -> None:
    """Defect class: packaged admission_limits.yaml drifts from config.py or Thresholds defaults."""
    resolved = config_layer.load_config("admission_limits.yaml", env={})
    assert resolved.merge_mode == "packaged"
    assert resolved.override_path is None

    defaults = adm.config_defaults({})
    thresholds = adm.load_thresholds({})
    assert defaults == thresholds
    assert thresholds.max_live_write_workers == config.DISPATCH_MAX_LIVE_WRITE_WORKERS == 2
    assert thresholds.write_scaler is None
    assert thresholds.max_live_orchestrators == config.DISPATCH_MAX_LIVE_ORCHESTRATORS == 2
    assert thresholds.max_children_per_turn == config.DISPATCH_MAX_CHILDREN_PER_TURN == 4
    assert thresholds.max_live_write_workers_per_meter == config.DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER == 8
    assert (
        thresholds.max_live_write_workers_per_meter_unknown
        == config.DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN
        == 2
    )
    assert thresholds.min_meter_launch_interval_s == config.DISPATCH_MIN_METER_LAUNCH_INTERVAL_S == 30.0
    assert thresholds.min_mem_available_gib == config.DISPATCH_MIN_MEM_AVAILABLE_GIB == 8.5
    assert thresholds.max_load_per_cpu == config.DISPATCH_MAX_LOAD_PER_CPU == 1.0
    assert thresholds.worker_mem_reserve_gib == config.DISPATCH_WORKER_MEM_RESERVE_GIB == 2.5
    assert thresholds.reserve_matrix_map() == config.DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB
    assert thresholds.worker_mem_warmup_s == config.DISPATCH_WORKER_MEM_WARMUP_S == 60.0
    assert thresholds.worker_mem_decay_margin == config.DISPATCH_WORKER_MEM_DECAY_MARGIN == 1.25
    assert thresholds.worker_mem_decay_floor_gib == config.DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB == 0.25
    assert thresholds.test_slot_mem_gib == config.DISPATCH_TEST_SLOT_MEM_GIB == 0.5
    assert thresholds.write_admission_headroom_gib == config.DISPATCH_WRITE_ADMISSION_HEADROOM_GIB == 3.5
    assert thresholds.max_test_slot_queue == config.DISPATCH_MAX_TEST_SLOT_QUEUE == 4
    assert thresholds.disk_alert_used_percent == config.DISPATCH_DISK_ALERT_USED_PERCENT == 75.0
    assert thresholds.disk_reap_used_percent == config.DISPATCH_DISK_REAP_USED_PERCENT == 85.0
    assert thresholds.disk_refuse_used_percent == config.DISPATCH_DISK_REFUSE_USED_PERCENT == 90.0
    assert thresholds.release_hold_s == config.DISPATCH_RELEASE_HOLD_S == 900.0


def test_runtime_override_updates_thresholds_scaler_and_orchestrator_ceiling(tmp_path: Path) -> None:
    """Defect class: runtime admission_limits.yaml overrides are ignored or blocked by static ceilings."""
    cfg_dir = _make_override_dir(tmp_path)
    _write_override(
        cfg_dir,
        {
            "admission": {
                "max_live_write_workers": 5,
                "write_scaler": {"floor": 2, "ceiling": 6, "cadence_s": 180},
                "max_live_orchestrators": 4,
                "max_children_per_turn": 8,
                "min_mem_available_gib": 12.0,
                "worker_mem_reserve_matrix_gib": {"agy:read-only": 0.9},
                "disk": {"alert_pct": 70.0, "reap_pct": 80.0, "refuse_pct": 92.0},
                "release_hold_s": 1200.0,
            }
        },
    )

    limits = adm.load_thresholds({CONFIG_DIR_ENV: str(cfg_dir)})
    assert limits.max_live_write_workers == 5
    assert limits.write_scaler == adm.WriteScalerConfig(floor=2, ceiling=6, cadence_s=180)
    assert limits.max_live_orchestrators == 4
    assert limits.max_children_per_turn == 8
    assert limits.min_mem_available_gib == 12.0
    # Deep-merge preserves sibling reserve matrix entries while overriding the targeted one.
    matrix = limits.reserve_matrix_map()
    assert matrix["agy:read-only"] == 0.9
    assert matrix["claude:read-only"] == 1.5
    assert limits.disk_alert_used_percent == 70.0
    assert limits.disk_reap_used_percent == 80.0
    assert limits.disk_refuse_used_percent == 92.0
    assert limits.release_hold_s == 1200.0

    # Explicit env vars still take precedence over runtime overrides (and fixed worker cap disables scaler).
    with_env = adm.load_thresholds(
        {
            CONFIG_DIR_ENV: str(cfg_dir),
            adm.ENV_MAX_LIVE_WRITE_WORKERS: "3",
            adm.ENV_MAX_LIVE_ORCHESTRATORS: "2",
            adm.ENV_MIN_MEM_AVAILABLE_GIB: "10.0",
        }
    )
    assert with_env.max_live_write_workers == 3
    assert with_env.write_scaler is None
    assert with_env.max_live_orchestrators == 2
    assert with_env.min_mem_available_gib == 10.0

    # Env still cannot exceed the operator-configured orchestrator ceiling.
    with pytest.raises(ValueError, match=adm.ENV_MAX_LIVE_ORCHESTRATORS):
        adm.load_thresholds({CONFIG_DIR_ENV: str(cfg_dir), adm.ENV_MAX_LIVE_ORCHESTRATORS: "5"})
    with pytest.raises(ValueError, match=adm.ENV_MAX_CHILDREN_PER_TURN):
        adm.load_thresholds({CONFIG_DIR_ENV: str(cfg_dir), adm.ENV_MAX_CHILDREN_PER_TURN: "9"})


def test_runtime_override_updates_class_peaks_and_disk_alert_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: class_peaks and disk_alert stay pinned to import-time constants instead of live config."""
    cfg_dir = _make_override_dir(tmp_path)
    _write_override(
        cfg_dir,
        {
            "admission": {
                "class_peaks": {"percentile": 50.0, "window_days": 3, "min_samples": 2},
                "disk_alert": {"interval_s": 120.0, "retry_s": 30.0, "channel": "ops", "publish_timeout_s": 12.0},
            }
        },
    )
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))

    # Class peaks read min_samples=2 and percentile=50 live without restart.
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    gib = 1024**3
    adm._record_class_peaks(
        tasks_dir,
        {
            "run-1": ("claude:workspace-write", int(0.8 * gib)),
            "run-2": ("claude:workspace-write", int(1.6 * gib)),
        },
        now=now,
    )
    derived, basis = adm.measured_class_reserves(adm.load_thresholds(), tasks_dir, now=now)
    assert "claude:workspace-write" in basis
    assert basis["claude:workspace-write"] == "measured p50 of 2 runs in 3 d"
    assert derived.reserve_matrix_map()["claude:workspace-write"] < 2.5

    # Disk alert respects overridden interval_s=120 without restart.
    posted: list[str] = []
    probe = adm.DiskProbe(used_bytes=80 * gib, free_bytes=20 * gib)
    check = adm.DiskCheck(probe=probe)
    limits = adm.load_thresholds()
    start = now.timestamp()
    first = adm.maybe_alert_disk(
        tasks_dir, check, limits, refused=False, now=start, publish=lambda body, _key: posted.append(body)
    )
    assert first == "epics alert posted"
    assert len(posted) == 1
    within = adm.maybe_alert_disk(
        tasks_dir, check, limits, refused=False, now=start + 119.0, publish=lambda body, _key: posted.append(body)
    )
    assert within.startswith("epics alert already posted")
    after = adm.maybe_alert_disk(
        tasks_dir, check, limits, refused=False, now=start + 121.0, publish=lambda body, _key: posted.append(body)
    )
    assert after == "epics alert posted"
    assert len(posted) == 2

    # Peak window_days=3 drops entries older than 3 days.
    old_day = now - timedelta(days=4)
    oldest, _newest = adm._class_peak_days(now)
    assert adm._class_peak_day(old_day) < oldest


@pytest.mark.parametrize(
    ("override_payload", "expected_key"),
    [
        ({"admission": {"unknown_limit": 1}}, "admission.unknown_limit"),
        ({"admission": {"max_live_write_workers": True}}, "admission.max_live_write_workers"),
        ({"admission": {"write_scaler": {"floor": 5, "ceiling": 2, "cadence_s": 60}}}, "admission.write_scaler.floor"),
        ({"admission": {"write_scaler": {"floor": 1, "ceiling": 2, "cadence_s": 7200}}}, "admission.write_scaler.cadence_s"),
        ({"admission": {"worker_mem_reserve_matrix_gib": {"bad_key": 1.0}}}, "admission.worker_mem_reserve_matrix_gib.bad_key"),
        ({"admission": {"disk": {"reap_pct": 90.0, "refuse_pct": 90.0}}}, "admission.disk.reap_pct"),
        ({"admission": {"release_hold_s": 7200.0}}, "admission.release_hold_s"),
        ({"admission": {"decay": {"margin": 0.5}}}, "admission.decay.margin"),
        ({"admission": {"disk_alert": {"channel": "BAD CHANNEL!"}}}, "admission.disk_alert.channel"),
    ],
)
def test_malformed_admission_limits_override_fails_loudly_with_file_and_key(
    tmp_path: Path, override_payload: dict, expected_key: str
) -> None:
    """Defect class: malformed admission_limits.yaml override is silently accepted or drops error location."""
    cfg_dir = _make_override_dir(tmp_path)
    override_file = _write_override(cfg_dir, override_payload)

    with pytest.raises(ConfigOverrideError) as exc_info:
        adm.load_thresholds({CONFIG_DIR_ENV: str(cfg_dir)})
    err = exc_info.value
    assert err.key_path == expected_key
    assert override_file.name in str(err)

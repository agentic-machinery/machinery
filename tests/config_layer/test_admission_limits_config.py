"""Tests for packaged and runtime-overridden dispatch admission limits (#2358)."""

from __future__ import annotations

import json
import math
import os
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery import config, config_layer
from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError
from lu_machinery.orchestration import dispatch_admission as adm

# Literal values carried by main in lu_machinery/config.py and dispatch_admission.py prior to
# packaging them into admission_limits.json. Kept inline as literals so an unintended packaged
# change cannot pass by shifting both sides together.
_MAIN_RESERVE_MATRIX_GIB: dict[str, float] = {
    "agy:read-only": 0.6,
    "gemini:read-only": 0.6,
    "codex:read-only": 0.6,
    "claude:read-only": 1.5,
    "cursor:read-only": 1.0,
    "grok:read-only": 1.0,
    "opencode:read-only": 1.0,
    "agy:orchestrator": 0.75,
    "gemini:orchestrator": 0.75,
    "codex:orchestrator": 0.75,
    "claude:orchestrator": 0.85,
    "cursor:orchestrator": 0.85,
    "grok:orchestrator": 0.85,
    "opencode:orchestrator": 0.85,
    "agy:workspace-write": 2.0,
    "gemini:workspace-write": 2.0,
    "codex:workspace-write": 2.5,
    "claude:workspace-write": 2.5,
    "cursor:workspace-write": 2.0,
    "grok:workspace-write": 2.0,
    "opencode:workspace-write": 2.0,
    "agy:danger": 2.0,
    "gemini:danger": 2.0,
    "codex:danger": 2.5,
    "claude:danger": 2.5,
    "cursor:danger": 2.0,
    "grok:danger": 2.0,
    "opencode:danger": 2.0,
}


def _make_override_dir(tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "override_cfg"
    cfg_dir.mkdir(mode=0o700)
    return cfg_dir


def _write_override(cfg_dir: Path, payload: dict) -> Path:
    path = cfg_dir / "admission_limits.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_no_override_keeps_every_admission_threshold_of_main(tmp_path: Path) -> None:
    """Defect class: moving admission literals to packaged JSON alters a threshold when no override exists."""
    empty_dir = _make_override_dir(tmp_path)
    env = {CONFIG_DIR_ENV: str(empty_dir)}
    resolved = config_layer.load_config("admission_limits.json", env=env)
    assert resolved.merge_mode == "packaged"
    assert resolved.override_path is None

    thresholds = adm.load_thresholds(env)
    assert adm.config_defaults(env) == thresholds
    # Thresholds constructed from dataclass defaults agree with packaged config_defaults.
    assert adm.Thresholds(max_live_write_workers=2, min_mem_available_gib=4.0, max_load_per_cpu=1.0) == thresholds

    expected = {
        "max_live_write_workers": 2,
        "min_mem_available_gib": 4.0,
        "max_load_per_cpu": 1.0,
        "worker_mem_reserve_gib": 2.5,
        "max_test_slot_queue": 4,
        "disk_reap_used_percent": 85.0,
        "disk_refuse_used_percent": 90.0,
        "disk_alert_used_percent": 75.0,
        "max_live_write_workers_per_meter": 8,
        "max_live_write_workers_per_meter_unknown": 2,
        "min_meter_launch_interval_s": 30.0,
        "max_live_orchestrators": 4,
        "max_children_per_turn": 4,
        "max_review_children_per_turn": 3,
        "worker_mem_warmup_s": 60.0,
        "worker_mem_decay_margin": 1.25,
        "worker_mem_decay_floor_gib": 0.25,
        "release_hold_s": 900.0,
        "test_slot_mem_gib": 0.5,
        "pool_burst_margin_gib": 0.0,
        "write_admission_headroom_gib": 3.5,
        "write_scaler": None,
        "worker_mem_peak_window_s": 60,
        "worker_class_peak_percentile": 50.0,
        "test_slot_peak_percentile": 95.0,
        "class_peak_window_days": 7,
        "class_peak_min_samples": 20,
        "memory_psi_max_avg10": 20.0,
        "memory_psi_max_avg60": 15.0,
        "memory_psi_max_age_s": 5.0,
        "disk_alert_interval_s": 21600.0,
        "disk_alert_retry_s": 900.0,
    }
    assert {name: getattr(thresholds, name) for name in expected} == expected
    assert thresholds.reserve_matrix_map() == _MAIN_RESERVE_MATRIX_GIB

    # The environment can lower the packaged ceiling but cannot raise it.
    assert adm.load_thresholds({**env, adm.ENV_MAX_LIVE_ORCHESTRATORS: "3"}).max_live_orchestrators == 3
    with pytest.raises(ValueError, match=adm.ENV_MAX_LIVE_ORCHESTRATORS):
        adm.load_thresholds({**env, adm.ENV_MAX_LIVE_ORCHESTRATORS: "5"})
    with pytest.raises(ValueError, match=adm.ENV_MAX_CHILDREN_PER_TURN):
        adm.load_thresholds({**env, adm.ENV_MAX_CHILDREN_PER_TURN: "5"})
    assert adm.load_thresholds({**env, adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN: "2"}).max_review_children_per_turn == 2
    assert adm.load_thresholds({**env, adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN: "1"}).max_review_children_per_turn == 1
    with pytest.raises(ValueError, match=adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN):
        adm.load_thresholds({**env, adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN: "4"})
    with pytest.raises(ValueError, match=adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN):
        adm.load_thresholds({**env, adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN: "0"})
    assert config.DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN == 3

    # Module constants imported by other modules retain main's literals.
    assert config.DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB == _MAIN_RESERVE_MATRIX_GIB
    assert (
        config.DISPATCH_WORKER_MEM_RESERVE_PERCENTILE,
        config.DISPATCH_WORKER_CLASS_PEAK_PERCENTILE,
        config.DISPATCH_TEST_SLOT_PEAK_PERCENTILE,
        config.DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS,
        config.DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES,
        config.DISPATCH_WORKER_MEM_PEAK_WINDOW_S,
        config.DISPATCH_MEMORY_PSI_MAX_AVG10,
        config.DISPATCH_MEMORY_PSI_MAX_AVG60,
        config.DISPATCH_MEMORY_PSI_MAX_AGE_S,
    ) == (50.0, 50.0, 95.0, 7, 20, 60, 20.0, 15.0, 5.0)
    assert (adm.DISK_ALERT_INTERVAL_S, adm.DISK_ALERT_RETRY_S, adm.DISK_ALERT_CHANNEL) == (
        21600.0,
        900.0,
        "epics",
    )
    assert adm._DEFAULT_RELEASE_HOLD_S == 900.0
    assert adm._DEFAULT_WORKER_MEM_RESERVE_GIB == 2.5
    assert config.DISPATCH_POOL_BURST_MARGIN_GIB == 0.0


def test_runtime_override_applies_on_next_read_without_restart(tmp_path: Path) -> None:
    """Defect class: runtime admission_limits.json overrides are ignored, cached, or blocked by static ceilings."""
    cfg_dir = _make_override_dir(tmp_path)
    env = {CONFIG_DIR_ENV: str(cfg_dir)}
    override = _write_override(
        cfg_dir,
        {
            "admission": {
                "max_live_write_workers": 5,
                "write_scaler": {"floor": 2, "ceiling": 6, "cadence_s": 180},
                "max_live_orchestrators": 3,
                "max_children_per_turn": 8,
                "max_review_children_per_turn": 6,
                "min_mem_available_gib": 12.0,
                "worker_mem_reserve_matrix_gib": {"agy:read-only": 0.9},
                "disk": {"alert_pct": 70.0, "reap_pct": 80.0, "refuse_pct": 92.0},
                "release_hold_s": 1200.0,
            }
        },
    )

    limits = adm.load_thresholds(env)
    assert limits.max_live_write_workers == 5
    assert limits.write_scaler == adm.WriteScalerConfig(floor=2, ceiling=6, cadence_s=180)
    assert limits.max_live_orchestrators == 3
    assert limits.max_children_per_turn == 8
    assert limits.max_review_children_per_turn == 6
    assert limits.min_mem_available_gib == 12.0
    # Deep-merge preserves sibling reserve matrix entries while overriding the targeted one.
    matrix = limits.reserve_matrix_map()
    assert matrix["agy:read-only"] == 0.9
    assert matrix["claude:read-only"] == 1.5
    assert limits.disk_alert_used_percent == 70.0
    assert limits.disk_reap_used_percent == 80.0
    assert limits.disk_refuse_used_percent == 92.0
    assert limits.release_hold_s == 1200.0

    # Explicit env vars still take precedence over runtime overrides (and a fixed worker cap disables the scaler).
    with_env = adm.load_thresholds(
        {
            **env,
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
        adm.load_thresholds({**env, adm.ENV_MAX_LIVE_ORCHESTRATORS: "4"})
    with pytest.raises(ValueError, match=adm.ENV_MAX_CHILDREN_PER_TURN):
        adm.load_thresholds({**env, adm.ENV_MAX_CHILDREN_PER_TURN: "9"})
    assert adm.load_thresholds({**env, adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN: "4"}).max_review_children_per_turn == 4
    with pytest.raises(ValueError, match=adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN):
        adm.load_thresholds({**env, adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN: "7"})

    # In-process edits and removal take effect on the next decision without restart.
    _write_override(cfg_dir, {"admission": {"max_live_write_workers": 6}})
    assert adm.load_thresholds(env).max_live_write_workers == 6
    override.unlink()
    assert adm.load_thresholds(env).max_live_write_workers == 2


def test_decision_consumers_use_decision_thresholds_without_rereading_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: pool HWM, class-peak, and disk-alert consumers re-read os.environ mid-decision.

    The override is supplied only to ``load_thresholds`` while ``LU_CONFIG_DIR`` is absent from
    ``os.environ``. Any consumer that re-reads config from the process environment sees packaged
    defaults instead of the decision's ``Thresholds`` and fails these assertions.
    """
    cfg_dir = _make_override_dir(tmp_path)
    _write_override(
        cfg_dir,
        {
            "admission": {
                "decay": {"peak_window_s": 10},
                "class_peaks": {
                    "worker_class_peak_percentile": 50.0,
                    "test_slot_peak_percentile": 90.0,
                    "window_days": 3,
                    "min_samples": 2,
                },
                "memory_psi": {"max_avg10": 25.0, "max_avg60": 18.0, "max_sample_age_s": 4.0},
                "disk_alert": {"interval_s": 120.0, "retry_s": 30.0},
            }
        },
    )
    monkeypatch.delenv(CONFIG_DIR_ENV, raising=False)
    limits = adm.load_thresholds({CONFIG_DIR_ENV: str(cfg_dir)})
    assert limits.worker_mem_peak_window_s == 10
    assert (
        limits.worker_class_peak_percentile,
        limits.test_slot_peak_percentile,
        limits.class_peak_window_days,
        limits.class_peak_min_samples,
    ) == (50.0, 90.0, 3, 2)
    assert (limits.memory_psi_max_avg10, limits.memory_psi_max_avg60, limits.memory_psi_max_age_s) == (25.0, 18.0, 4.0)
    assert (limits.disk_alert_interval_s, limits.disk_alert_retry_s) == (120.0, 30.0)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    now = datetime(2026, 12, 10, 12, 0, 15, tzinfo=UTC)
    gib = 1024**3

    # Pool HWM buckets use limits.worker_mem_peak_window_s through summarize_pool_pending rather than 60 s.
    pool_dir = tmp_path / "pool"
    scope_dir = pool_dir / "lu-dispatch.slice" / "lu-worker-t-hwm.scope"
    scope_dir.mkdir(parents=True)
    (scope_dir / "memory.current").write_text(f"{int(0.5 * gib)}\n", encoding="ascii")
    (scope_dir / "memory.high").write_text(f"{21 * gib}\n", encoding="ascii")
    (scope_dir / "memory.max").write_text(f"{23 * gib}\n", encoding="ascii")
    (scope_dir / "memory.stat").write_text("active_file 0\ninactive_file 0\n", encoding="ascii")
    worker = {
        "task_id": "t-hwm",
        "run_nonce": "nonce-1",
        "agent": "claude",
        "mode": "read-only",
        "launch_mode": "scope",
        "launch_unit": "lu-worker-t-hwm",
    }
    adm.summarize_pool_pending((worker,), limits, pool_dir, now=now, tasks_dir=tasks_dir, record_hwm=True)
    hwm_state = json.loads((tasks_dir / adm.POOL_HWM_STATE_NAME).read_text(encoding="utf-8"))
    assert hwm_state[adm._POOL_HWM_BUCKET] == math.floor(now.timestamp() / 10)
    assert hwm_state[adm._POOL_HWM_BUCKET] != math.floor(now.timestamp() / 60)

    # Class peaks read min_samples=2, percentile=50, and window_days=3 from limits.
    adm._record_class_peaks(
        tasks_dir,
        {
            "run-1": ("claude:workspace-write", int(0.8 * gib)),
            "run-2": ("claude:workspace-write", int(1.6 * gib)),
        },
        now=now,
        window_days=limits.class_peak_window_days,
    )
    derived, basis = adm.measured_class_reserves(limits, tasks_dir, now=now)
    assert basis == {"claude:workspace-write": "measured p50 of 2 runs in 3 d"}
    assert derived.reserve_matrix_map()["claude:workspace-write"] < 2.5

    oldest, _newest = adm._class_peak_days(now, window_days=limits.class_peak_window_days)
    assert adm._class_peak_day(now - timedelta(days=4)) < oldest

    # Disk alert respects overridden interval_s=120 and retry_s=30 from limits.
    posted: list[str] = []
    check = adm.DiskCheck(probe=adm.DiskProbe(used_bytes=80 * gib, free_bytes=20 * gib))
    start = now.timestamp()

    def alert(at: float, *, fail: bool = False) -> str:
        def _publish(body: str, _key: str) -> None:
            if fail:
                raise RuntimeError("boom")
            posted.append(body)

        return adm.maybe_alert_disk(tasks_dir, check, limits, refused=False, now=at, publish=_publish)

    assert alert(start) == "epics alert posted"
    assert alert(start + 119.0).startswith("epics alert already posted")
    assert alert(start + 121.0) == "epics alert posted"
    assert len(posted) == 2
    assert "Next alert no sooner than 0.0333333 h from now." in posted[0]

    # After a failed post, retry_s=30 governs the retry window.
    assert alert(start + 250.0, fail=True).startswith("epics alert failed: boom")
    assert "retry after 0.5 min" in alert(start + 279.0)
    assert alert(start + 281.0) == "epics alert posted"


def test_disk_alert_retry_with_a_duplicate_state_descriptor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reference to a completed admission's open file must not look like an active publisher."""
    limits = adm.Thresholds(
        max_live_write_workers=2, min_mem_available_gib=4, max_load_per_cpu=1, disk_alert_retry_s=30
    )
    check = adm.DiskCheck(probe=adm.DiskProbe(used_bytes=80, free_bytes=20))
    attempts: list[str] = []
    during_publish: list[str] = []

    def publish(_body: str, key: str) -> None:
        attempts.append(key)
        if len(attempts) == 1:
            during_publish.append(alert(1))
            raise RuntimeError("boom")

    def alert(now: float) -> str:
        return adm.maybe_alert_disk(tmp_path, check, limits, refused=False, now=now, publish=publish)

    read_state = adm._read_alert_state

    def retain_descriptor(descriptor: int) -> dict:
        # Like a fork, dup keeps the open file description alive after close().
        held.callback(os.close, os.dup(descriptor))
        return read_state(descriptor)

    with ExitStack() as held:
        monkeypatch.setattr(adm, "_read_alert_state", retain_descriptor)
        assert alert(0) == "epics alert failed: boom"
        assert during_publish == ["epics alert in progress in another admission"]
        assert "retry after 0.5 min" in alert(29)
        assert len(attempts) == 1
        assert alert(30) == "epics alert posted"
        assert alert(31).startswith("epics alert already posted")
        assert len(attempts) == 2


@pytest.mark.parametrize(
    ("override_payload", "expected_key"),
    [
        ({"admission": {"max_load_per_cpu": 10**400}}, "admission.max_load_per_cpu"),  # overflows a float
        ({"admission": {"unknown_limit": 1}}, "admission.unknown_limit"),
        ({"admission": {"worker_tasks_max": 100}}, "admission.worker_tasks_max"),  # no provider could start
        ({"admission": {"max_live_write_workers": True}}, "admission.max_live_write_workers"),
        ({"admission": {"write_scaler": {"floor": 5, "ceiling": 2, "cadence_s": 60}}}, "admission.write_scaler.floor"),
        ({"admission": {"write_scaler": {"floor": 1, "ceiling": 2, "cadence_s": 7200}}}, "admission.write_scaler.cadence_s"),
        ({"admission": {"worker_mem_reserve_matrix_gib": {"bad_key": 1.0}}}, "admission.worker_mem_reserve_matrix_gib.bad_key"),
        ({"admission": {"disk": {"reap_pct": 90.0, "refuse_pct": 90.0}}}, "admission.disk.reap_pct"),
        ({"admission": {"release_hold_s": 7200.0}}, "admission.release_hold_s"),
        ({"admission": {"decay": {"margin": 0.5}}}, "admission.decay.margin"),
        ({"admission": {"disk_alert": {"retry_s": 0}}}, "admission.disk_alert.retry_s"),
        ({"admission": {"disk_alert": {"channel": "ops"}}}, "admission.disk_alert.channel"),
        ({"admission": {"class_peaks": {"percentile": 95.0}}}, "admission.class_peaks.percentile"),
        ({"admission": {"class_peaks": {"worker_class_peak_percentile": 0.0}}}, "admission.class_peaks.worker_class_peak_percentile"),
        ({"admission": {"class_peaks": {"test_slot_peak_percentile": 101.0}}}, "admission.class_peaks.test_slot_peak_percentile"),
        ({"admission": {"memory_psi": {"max_avg10": 101.0}}}, "admission.memory_psi.max_avg10"),
        ({"admission": {"memory_psi": {"max_avg60": -1.0}}}, "admission.memory_psi.max_avg60"),
        ({"admission": {"memory_psi": {"max_sample_age_s": 0.0}}}, "admission.memory_psi.max_sample_age_s"),
        ({"admission": {"memory_psi": {"max_sample_age_s": 61.0}}}, "admission.memory_psi.max_sample_age_s"),
        ({"admission": {"memory_psi": {"extra": 1}}}, "admission.memory_psi.extra"),
        ({"admission": {"max_review_children_per_turn": 0}}, "admission.max_review_children_per_turn"),
        ({"admission": {"max_review_children_per_turn": -1}}, "admission.max_review_children_per_turn"),
        ({"admission": {"max_review_children_per_turn": 7}}, "admission.max_review_children_per_turn"),
        ({"admission": {"max_review_children_per_turn": True}}, "admission.max_review_children_per_turn"),
        ({"admission": {"max_review_children_per_turn": False}}, "admission.max_review_children_per_turn"),
        ({"admission": {"max_review_children_per_turn": 3.5}}, "admission.max_review_children_per_turn"),
        ({"admission": {"max_review_children_per_turn": "3"}}, "admission.max_review_children_per_turn"),
        ({"admission": {"max_review_children_per_turn": None}}, "admission.max_review_children_per_turn"),
    ],
)
def test_malformed_admission_limits_override_fails_closed_with_file_and_key(
    tmp_path: Path, override_payload: dict, expected_key: str
) -> None:
    """Defect class: a malformed admission_limits.json override is silently accepted or drops its error location."""
    cfg_dir = _make_override_dir(tmp_path)
    override_file = _write_override(cfg_dir, override_payload)

    with pytest.raises(ConfigOverrideError) as exc_info:
        adm.load_thresholds({CONFIG_DIR_ENV: str(cfg_dir)})
    err = exc_info.value
    assert err.key_path == expected_key
    assert override_file.name in str(err)


def test_contract_canary_timeout_reads_deployment_env_file_hold_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: Cut.contract_canary ignores DISPATCH_RELEASE_HOLD_S in dispatch-admission.env."""
    import subprocess
    import sys

    from lu_machinery.release_cut import Cut

    xdg = tmp_path / "xdg"
    env_file = xdg / "learn-ukrainian" / adm.ADMISSION_ENV_FILE_NAME
    env_file.parent.mkdir(parents=True, mode=0o700)
    env_file.write_text("DISPATCH_RELEASE_HOLD_S=1800\n", encoding="utf-8")
    env_file.chmod(0o600)

    empty_cfg = _make_override_dir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(empty_cfg))
    monkeypatch.delenv(adm.ENV_RELEASE_HOLD_S, raising=False)
    monkeypatch.delenv(adm.ENV_ADMISSION_FILE, raising=False)
    monkeypatch.delenv("LU_HOST_CONTEXT", raising=False)

    cut = Cut(
        work=tmp_path,
        dry_run=True,
        machinery_remote="",
        product_remote="",
        machinery_repo="example/machinery",
        product_repo="example/product",
        host_python=Path(sys.executable),
        primary=tmp_path,
        alert=False,
        x_agent="agy/fixture",
    )
    cut.head = "a" * 40

    seen: dict[str, object] = {}

    def fake_run(argv, *, timeout, check, env):
        seen["timeout"] = timeout
        seen["env"] = env
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cut, "run", fake_run)
    assert cut.contract_canary().returncode == 0
    assert seen["timeout"] == 2400 + 1800


def test_changing_peak_window_at_runtime_keeps_warm_decay_working(tmp_path: Path) -> None:
    """Defect class: raising or shrinking decay.peak_window_s at runtime stalls warm decay or drops peaks."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    pool_dir = tmp_path / "pool"
    scope_dir = pool_dir / "lu-dispatch.slice" / "lu-worker-t-win.scope"
    scope_dir.mkdir(parents=True)
    gib = 1024**3
    (scope_dir / "memory.current").write_text(f"{int(0.8 * gib)}\n", encoding="ascii")
    (scope_dir / "memory.high").write_text(f"{21 * gib}\n", encoding="ascii")
    (scope_dir / "memory.max").write_text(f"{23 * gib}\n", encoding="ascii")
    (scope_dir / "memory.stat").write_text("active_file 0\ninactive_file 0\n", encoding="ascii")

    t0 = datetime(2026, 12, 10, 12, 0, 15, tzinfo=UTC)
    old_start = (t0 - timedelta(minutes=5)).isoformat()
    worker = {
        "task_id": "t-win",
        "run_nonce": "nonce-win",
        "agent": "claude",
        "mode": "read-only",
        "launch_mode": "scope",
        "launch_unit": "lu-worker-t-win",
        "started_at": old_start,
        "provider_started_at": old_start,
    }

    cfg_dir = _make_override_dir(tmp_path)
    env = {CONFIG_DIR_ENV: str(cfg_dir)}
    _write_override(cfg_dir, {"admission": {"decay": {"peak_window_s": 10}}})
    limits_10 = adm.load_thresholds(env)
    s1 = adm.summarize_pool_pending((worker,), limits_10, pool_dir, now=t0, tasks_dir=tasks_dir, record_hwm=True)
    assert s1.decayed_workers == 1
    state1 = json.loads((tasks_dir / adm.POOL_HWM_STATE_NAME).read_text(encoding="utf-8"))
    assert state1[adm._POOL_HWM_WINDOW_S] == 10

    # Raising peak_window_s (10 -> 60) must not trip 'ahead of the clock' and must keep warm decay active.
    _write_override(cfg_dir, {"admission": {"decay": {"peak_window_s": 60}}})
    limits_60 = adm.load_thresholds(env)
    t1 = t0 + timedelta(seconds=5)
    (scope_dir / "memory.current").write_text(str(int(0.3 * gib)), encoding="utf-8")
    s2 = adm.summarize_pool_pending((worker,), limits_60, pool_dir, now=t1, tasks_dir=tasks_dir, record_hwm=True)
    assert s2.decayed_workers == 1
    state2 = json.loads((tasks_dir / adm.POOL_HWM_STATE_NAME).read_text(encoding="utf-8"))
    assert state2[adm._POOL_HWM_WINDOW_S] == 60
    assert state2[adm._POOL_HWM_BUCKET] == math.floor(t1.timestamp() / 60)
    # Retained peak (0.8 GiB) is carried across the window change rather than dropped to 0.3 GiB.
    assert state2["steady/t-win:nonce-win"] == int(0.8 * gib)

    # Shrinking peak_window_s (60 -> 15) also keeps warm decay active and retains the 0.8 GiB peak.
    _write_override(cfg_dir, {"admission": {"decay": {"peak_window_s": 15}}})
    limits_15 = adm.load_thresholds(env)
    t2 = t1 + timedelta(seconds=5)
    s3 = adm.summarize_pool_pending((worker,), limits_15, pool_dir, now=t2, tasks_dir=tasks_dir, record_hwm=True)
    assert s3.decayed_workers == 1
    state3 = json.loads((tasks_dir / adm.POOL_HWM_STATE_NAME).read_text(encoding="utf-8"))
    assert state3[adm._POOL_HWM_WINDOW_S] == 15
    assert state3["steady/t-win:nonce-win"] == int(0.8 * gib)

    # Genuine future state (clock stepped back) still fails closed and skips warm decay.
    future_state = {adm._POOL_HWM_BUCKET: math.floor((t2 + timedelta(hours=1)).timestamp() / 15), adm._POOL_HWM_WINDOW_S: 15}
    (tasks_dir / adm.POOL_HWM_STATE_NAME).write_text(json.dumps(future_state), encoding="utf-8")
    s_future = adm.summarize_pool_pending((worker,), limits_15, pool_dir, now=t2, tasks_dir=tasks_dir, record_hwm=True)
    assert s_future.decayed_workers == 0


def test_importing_config_for_cto_safe_mode_does_not_require_admission_limits_json(tmp_path: Path) -> None:
    """Defect class: importing lu_machinery.config eagerly reads admission_limits.json and breaks staged publisher imports."""
    import subprocess
    import sys

    from tests.opsec_fixtures import copy_publisher_scripts

    pkg_src = Path(config.__file__).resolve().parent
    staged = tmp_path / "staged" / "lu_machinery"
    staged.mkdir(parents=True)
    copy_publisher_scripts(pkg_src, staged)
    assert not (staged / "config" / "admission_limits.json").exists()

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                f"import sys; sys.path.insert(0, {str(tmp_path / 'staged')!r}); "
                "from lu_machinery import config, cto_safe_mode; "
                "assert config.CTO_SAFE_MODE_FILE == '~/.config/learn-ukrainian/cto-seat/safe-mode.json'; "
                "assert cto_safe_mode.safe_mode_file().name == 'safe-mode.json'"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    with pytest.raises(AttributeError):
        _ = config.NON_EXISTENT_ADMISSION_CONSTANT  # type: ignore[attr-defined]


def test_worker_memory_caps_defaults_overrides_and_refusals(tmp_path: Path) -> None:
    """Defect class: per-worker memory caps drift from approved defaults, ignore overrides, or allow disabling."""
    from lu_machinery.dispatcher import admission

    cfg_dir = _make_override_dir(tmp_path)
    env = {CONFIG_DIR_ENV: str(cfg_dir)}
    expected_defaults = {
        "read-only": 8.0,
        "workspace-write": 8.0,
        "danger": 8.0,
        "orchestrator": 8.0,
    }
    assert expected_defaults == config.DISPATCH_WORKER_MEM_CAP_GIB
    assert admission.load_worker_memory_caps_gib(env) == expected_defaults
    assert admission.worker_memory_cap_bytes("read-only", env) == 8 * 1024**3
    assert admission.worker_memory_cap_bytes("workspace-write", env) == 8 * 1024**3
    assert admission.worker_memory_cap_bytes("danger", env) == 8 * 1024**3
    assert admission.worker_memory_cap_bytes("orchestrator", env) == 8 * 1024**3

    # Runtime override deep-merges a targeted mode while keeping sibling modes intact.
    _write_override(cfg_dir, {"admission": {"worker_mem_cap_gib": {"workspace-write": 12.0}}})
    assert admission.load_worker_memory_caps_gib(env) == {**expected_defaults, "workspace-write": 12.0}

    # Explicit JSON and per-mode env overrides take precedence over runtime overrides.
    with_env = {
        **env,
        admission.ENV_WORKER_MEM_CAP_GIB: '{"read-only": 6.0}',
        admission.ENV_WORKER_MEM_CAP_BY_MODE["orchestrator"]: "7.5",
    }
    assert admission.load_worker_memory_caps_gib(with_env) == {
        "read-only": 6.0,
        "workspace-write": 12.0,
        "danger": 8.0,
        "orchestrator": 7.5,
    }

    # Schema refuses zero, negative, null, bool, string disable tokens, and unknown modes.
    for bad_payload, expected_key in (
        ({"admission": {"worker_mem_cap_gib": None}}, "admission.worker_mem_cap_gib"),
        ({"admission": {"worker_mem_cap_gib": {"read-only": 0}}}, "admission.worker_mem_cap_gib.read-only"),
        ({"admission": {"worker_mem_cap_gib": {"workspace-write": -2}}}, "admission.worker_mem_cap_gib.workspace-write"),
        ({"admission": {"worker_mem_cap_gib": {"danger": None}}}, "admission.worker_mem_cap_gib.danger"),
        ({"admission": {"worker_mem_cap_gib": {"orchestrator": False}}}, "admission.worker_mem_cap_gib.orchestrator"),
        ({"admission": {"worker_mem_cap_gib": {"read-only": "off"}}}, "admission.worker_mem_cap_gib.read-only"),
        ({"admission": {"worker_mem_cap_gib": {"unknown": 8.0}}}, "admission.worker_mem_cap_gib.unknown"),
    ):
        _write_override(cfg_dir, bad_payload)
        with pytest.raises(ConfigOverrideError) as exc_info:
            admission.load_worker_memory_caps_gib(env)
        assert exc_info.value.key_path == expected_key

    # Reset valid override and verify env overrides refuse invalid or disabled caps.
    (cfg_dir / "admission_limits.json").unlink()
    for bad_env in (
        {**env, admission.ENV_WORKER_MEM_CAP_GIB: "off"},
        {**env, admission.ENV_WORKER_MEM_CAP_GIB: '{"read-only": 0}'},
        {**env, admission.ENV_WORKER_MEM_CAP_GIB: '{"read-only": -1}'},
        {**env, admission.ENV_WORKER_MEM_CAP_GIB: '{"read-only": null}'},
        {**env, admission.ENV_WORKER_MEM_CAP_GIB: '{"unknown": 8}'},
        {**env, admission.ENV_WORKER_MEM_CAP_BY_MODE["read-only"]: "0"},
        {**env, admission.ENV_WORKER_MEM_CAP_BY_MODE["workspace-write"]: "off"},
        {**env, admission.ENV_WORKER_MEM_CAP_BY_MODE["danger"]: "infinity"},
        {**env, admission.ENV_WORKER_MEM_CAP_BY_MODE["orchestrator"]: "nan"},
    ):
        with pytest.raises(ValueError):
            admission.load_worker_memory_caps_gib(bad_env)
    with pytest.raises(ValueError, match="unknown worker mode"):
        admission.worker_memory_cap_bytes("unknown-mode", env)


def test_memory_psi_config_env_overrides_and_validation(tmp_path: Path) -> None:
    """Defect class: memory PSI config or env overrides fail to apply or accept invalid thresholds."""
    cfg_dir = _make_override_dir(tmp_path)
    env = {CONFIG_DIR_ENV: str(cfg_dir)}
    _write_override(cfg_dir, {"admission": {"memory_psi": {"max_avg10": 30.0, "max_avg60": 22.0, "max_sample_age_s": 8.0}}})
    from_cfg = adm.load_thresholds(env)
    assert (from_cfg.memory_psi_max_avg10, from_cfg.memory_psi_max_avg60, from_cfg.memory_psi_max_age_s) == (30.0, 22.0, 8.0)

    from_env = adm.load_thresholds({
        **env,
        adm.ENV_MEMORY_PSI_MAX_AVG10: "100",
        adm.ENV_MEMORY_PSI_MAX_AVG60: "100",
        adm.ENV_MEMORY_PSI_MAX_AGE_S: "3.5",
    })
    assert (from_env.memory_psi_max_avg10, from_env.memory_psi_max_avg60, from_env.memory_psi_max_age_s) == (100.0, 100.0, 3.5)

    for bad_env in (
        {**env, adm.ENV_MEMORY_PSI_MAX_AVG10: "101"},
        {**env, adm.ENV_MEMORY_PSI_MAX_AVG60: "-1"},
        {**env, adm.ENV_MEMORY_PSI_MAX_AVG10: "nan"},
        {**env, adm.ENV_MEMORY_PSI_MAX_AGE_S: "0"},
        {**env, adm.ENV_MEMORY_PSI_MAX_AGE_S: "61"},
    ):
        with pytest.raises(ValueError):
            adm.load_thresholds(bad_env)


def test_pool_burst_margin_override_env_and_validation(tmp_path: Path) -> None:
    """Defect class: pool_burst_margin_gib config or env overrides fail to apply or accept invalid values (#2960)."""
    cfg_dir = _make_override_dir(tmp_path)
    env = {CONFIG_DIR_ENV: str(cfg_dir)}
    _write_override(cfg_dir, {"admission": {"pool_burst_margin_gib": 3.5}})
    assert adm.load_thresholds(env).pool_burst_margin_gib == 3.5

    # Explicit env override wins, including 0.0 to disable speculative burst padding.
    assert adm.load_thresholds({**env, adm.ENV_POOL_BURST_MARGIN_GIB: "0"}).pool_burst_margin_gib == 0.0
    assert adm.load_thresholds({**env, adm.ENV_POOL_BURST_MARGIN_GIB: "1.75"}).pool_burst_margin_gib == 1.75

    for idx, bad_val in enumerate((-0.1, True, "2.5")):
        bad_dir = tmp_path / f"bad_burst_{idx}"
        bad_dir.mkdir(mode=0o700)
        _write_override(bad_dir, {"admission": {"pool_burst_margin_gib": bad_val}})
        with pytest.raises(ConfigOverrideError) as exc_info:
            adm.load_thresholds({CONFIG_DIR_ENV: str(bad_dir)})
        assert exc_info.value.key_path == "admission.pool_burst_margin_gib"

    (cfg_dir / "admission_limits.json").unlink()
    for bad_env in (
        {**env, adm.ENV_POOL_BURST_MARGIN_GIB: "-1"},
        {**env, adm.ENV_POOL_BURST_MARGIN_GIB: "nan"},
        {**env, adm.ENV_POOL_BURST_MARGIN_GIB: "inf"},
        {**env, adm.ENV_POOL_BURST_MARGIN_GIB: "bad"},
    ):
        with pytest.raises(ValueError):
            adm.load_thresholds(bad_env)


def test_max_review_children_per_turn_env_and_dataclass_bounds_fail_closed(tmp_path: Path) -> None:
    """Defect class: out-of-range, negative, non-integer, or boolean review-child caps bypass validation (#2983)."""
    cfg_dir = _make_override_dir(tmp_path)
    env = {CONFIG_DIR_ENV: str(cfg_dir)}
    for raw in ("0", "-1", "4", "7", "2.5", "true", "bad"):
        with pytest.raises(ValueError, match=adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN):
            adm.load_thresholds({**env, adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN: raw})
    for bad_cap in (0, -1, 4, True, False, 2.5):  # type: ignore[var-annotated]
        with pytest.raises(ValueError, match=adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN):
            adm.Thresholds(
                max_live_write_workers=2,
                min_mem_available_gib=4.0,
                max_load_per_cpu=1.0,
                max_review_children_per_turn=bad_cap,  # type: ignore[arg-type]
            )
    for bad_ceiling in (0, -1, 7, True, False):
        with pytest.raises(ValueError, match=adm.ENV_MAX_REVIEW_CHILDREN_PER_TURN):
            adm.Thresholds(
                max_live_write_workers=2,
                min_mem_available_gib=4.0,
                max_load_per_cpu=1.0,
                max_review_children_per_turn=1,
                _max_review_children_per_turn_ceiling=bad_ceiling,  # type: ignore[arg-type]
            )




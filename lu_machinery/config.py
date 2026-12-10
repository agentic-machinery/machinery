"""
Learn Ukrainian Project - machinery configuration.

Dispatch admission floors (``DISPATCH_*``), backed by packaged defaults in
``lu_machinery/config/admission_limits.json`` (runtime overrides are read per
decision via :mod:`lu_machinery.config_layer`). The pedagogical tables (track
settings, immersion policy, wiki coverage, recycle cadence) are product data
and live in ``scripts/curriculum/pedagogy_config.py`` (#12680).

Stdlib-only at import time: installed guardrails hooks import this module
under the stdlib-only import-time dependency contract.
"""

from __future__ import annotations

import json
from typing import Any

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer.schemas import validate_config


def _load_packaged_admission_defaults() -> dict[str, Any]:
    path = machinery_path("config/admission_limits.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    validate_config("admission_limits.json", data, path)
    admission: dict[str, Any] = data["admission"]
    return admission


_ADMISSION = _load_packaged_admission_defaults()
_CLASS_PEAKS: dict[str, Any] = _ADMISSION["class_peaks"]
_DECAY: dict[str, Any] = _ADMISSION["decay"]
_DISK: dict[str, Any] = _ADMISSION["disk"]
_DISK_ALERT: dict[str, Any] = _ADMISSION["disk_alert"]

# Dispatch admission (#8645 part A; lu_machinery/orchestration/dispatch_admission.py).
# Packaged defaults below come from lu_machinery/config/admission_limits.json.
# Each host sets its real values through the operator-owned runtime override
# directory (/etc/machinery/config/admission_limits.json or $LU_CONFIG_DIR),
# dispatch-admission.env, or explicit DISPATCH_* environment overrides.
DISPATCH_MAX_LIVE_WRITE_WORKERS: int = int(_ADMISSION["max_live_write_workers"])
DISPATCH_MAX_LIVE_ORCHESTRATORS: int = int(_ADMISSION["max_live_orchestrators"])
DISPATCH_MAX_CHILDREN_PER_TURN: int = int(_ADMISSION["max_children_per_turn"])
DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER: int = int(_ADMISSION["max_live_write_workers_per_meter"])
DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN: int = int(
    _ADMISSION["max_live_write_workers_per_meter_unknown"]
)
DISPATCH_MIN_METER_LAUNCH_INTERVAL_S: float = float(_ADMISSION["min_meter_launch_interval_s"])
DISPATCH_MIN_MEM_AVAILABLE_GIB: float = float(_ADMISSION["min_mem_available_gib"])
DISPATCH_MAX_LOAD_PER_CPU: float = float(_ADMISSION["max_load_per_cpu"])
DISPATCH_WORKER_MEM_RESERVE_GIB: float = float(_ADMISSION["worker_mem_reserve_gib"])
DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB: dict[str, float] = {
    str(key): float(value) for key, value in _ADMISSION["worker_mem_reserve_matrix_gib"].items()
}
DISPATCH_WORKER_MEM_RESERVE_PERCENTILE: float = float(_CLASS_PEAKS["percentile"])
DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS: int = int(_CLASS_PEAKS["window_days"])
DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES: int = int(_CLASS_PEAKS["min_samples"])
DISPATCH_WORKER_MEM_WARMUP_S: float = float(_DECAY["warmup_s"])
DISPATCH_WORKER_MEM_PEAK_WINDOW_S: int = int(_DECAY["peak_window_s"])
DISPATCH_WORKER_MEM_DECAY_MARGIN: float = float(_DECAY["margin"])
DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB: float = float(_DECAY["floor_gib"])
DISPATCH_TEST_SLOT_MEM_GIB: float = float(_ADMISSION["test_slot_mem_gib"])
DISPATCH_WRITE_ADMISSION_HEADROOM_GIB: float = float(_ADMISSION["write_admission_headroom_gib"])
DISPATCH_MAX_TEST_SLOT_QUEUE: int = int(_ADMISSION["max_test_slot_queue"])
DISPATCH_DISK_REAP_USED_PERCENT: float = float(_DISK["reap_pct"])
DISPATCH_DISK_REFUSE_USED_PERCENT: float = float(_DISK["refuse_pct"])
DISPATCH_DISK_ALERT_USED_PERCENT: float = float(_DISK["alert_pct"])
DISPATCH_RELEASE_HOLD_S: float = float(_ADMISSION["release_hold_s"])
DISPATCH_DISK_ALERT_INTERVAL_S: float = float(_DISK_ALERT["interval_s"])
DISPATCH_DISK_ALERT_RETRY_S: float = float(_DISK_ALERT["retry_s"])
DISPATCH_DISK_ALERT_CHANNEL: str = str(_DISK_ALERT["channel"])

# CTO seat safe mode (lu_machinery/cto_safe_mode.py). The CTO supervisor writes this file after two
# consecutive fast deaths of the CTO seat and clears it only with its own clear command. While it
# exists, new write dispatches and pr-merge from the CTO seat are refused; dispatched workers are not.
CTO_SAFE_MODE_FILE = "~/.config/learn-ukrainian/cto-seat/safe-mode.json"

"""Legacy host/credit admission and the atomic pre-launch write-slot hold.

Checks host/credit admission before reserving a write-slot hold.
The retained admission scanner and ownership ledger read the same hold format.
"""

import contextlib
import http.client
import math
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeGuard

from lu_machinery.common import admission_memory, json_depth, test_slots
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.dispatcher import lineage, placement, seat_parent, store
from lu_machinery.dispatcher.store import RefusalReason
from lu_machinery.orchestration import dispatch_admission as legacy
from lu_machinery.orchestration import worktree_prep
from lu_machinery.orchestration.dead_worker_state import (
    mark_dead_worker_terminal,
    mark_orphaned_admission_hold_crashed,
    mark_orphaned_worktree_prep_crashed,
    worker_liveness,
)
from lu_machinery.orchestration.task_record_store import (
    NonFiniteRecordValue,
    _is_dispatcher_sidecar,
    read_regular_bytes,
    task_state_lock,
)


class Refused(ValueError):
    def __init__(self, message: str, code: int, *, admission_record: dict | None = None,
                 refusal_reason: RefusalReason | None = None):
        super().__init__(message)
        self.code = code
        self.admission_record = admission_record
        self.refusal_reason = refusal_reason


def _write(path, record):
    # Shared healers recheck the nonce/status/identity under task_state_lock.
    if record.get("schema_version") == 2:
        store.replace(record, path)
    else:
        from lu_machinery.orchestration.task_record_store import write_record_unlocked

        write_record_unlocked(path, record)


def _heal_dead_in_scan(path, state):
    """``heal_dead`` for the admission scan: a record the writer refuses (#1440) stays unhealed; admission goes on.

    Returns whether the record was written, so the admission receipt lists only confirmed heals.
    """
    try:
        return heal_dead(path, state)
    except NonFiniteRecordValue as exc:
        print(f"dispatcher: dead task record {Path(path).name} not healed: {exc.code}", file=sys.stderr)
        return False


def heal_dead(path, state):
    """Adapter for legacy _heal_dead_task: only proven death permits a write. Returns whether it wrote."""
    if state.get("status") not in legacy.ACTIVE_STATUSES:
        return False
    if state.get("pid"):
        if legacy.is_placed(state):
            return False  # the placement observer settles it; do not wait for its record lock to learn that
        _record, wrote = mark_dead_worker_terminal(
            path, state, source="admission", terminal_status="crashed",
            allowed_statuses=("running", "spawning"), pid_alive=legacy.process_alive,
            resolve_head=_head, write=_write,
        )
    elif worktree_prep.is_orphaned_prep_record(state):
        _record, wrote = mark_orphaned_worktree_prep_crashed(
            path, state, source="admission", is_orphaned=worktree_prep.is_orphaned_prep_record, write=_write,
        )
    elif legacy.is_orphaned_admission_hold(state):
        _record, wrote = mark_orphaned_admission_hold_crashed(
            path, state, source="admission", is_orphaned=legacy.is_orphaned_admission_hold,
            reason=legacy.ORPHANED_HOLD_REASON, write=_write,
        )
    else:
        return False
    return wrote


def _head(root):
    from lu_machinery.dispatcher.git import _git

    try:
        return _git(root, "rev-parse", "HEAD")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _monitor_json(read) -> tuple[Mapping | None, str | None]:
    try:
        data = read()
    except urllib.error.HTTPError as exc:
        return None, f"http_{exc.code}"
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            return None, "timeout"
        return None, "unreachable"
    except TimeoutError:
        return None, "timeout"
    except http.client.HTTPException:
        return None, "http_error"
    except OSError:
        return None, "unreachable"
    except (ValueError, RecursionError):
        return None, "invalid_budget"
    if not isinstance(data, Mapping):
        return None, "invalid_budget"
    return data, None


def _meter_budget(spec, *, placed=False, shared=False, keeps_line=False):
    """Read the routing budget outside the admission lock for a metered worker.

    ``shared`` takes the short-lived answer dispatch processes share, for a verdict that is checked again.

    A local read-only worker reads it only on a ``READ_ONLY_CONSERVE_METERS`` meter, whose pool's
    drain-plan closure holds it (#2439), or as ordinary work (``keeps_line``), which waits for its account's line.
    """
    if spec is None:
        return None, None, None
    meter = legacy.subscription_meter(
        spec.agent, model=spec.model, claude_account=spec.claude_account, codex_account=spec.codex_account,
        agy_account=getattr(spec, "agy_account", None),
    )
    if meter is None or not (
        placed or keeps_line or spec.mode in legacy.WRITE_CAPABLE_MODES or meter in legacy.READ_ONLY_CONSERVE_METERS
    ):
        return None, None, None
    from lu_machinery.dispatcher import pool_selector

    budget, budget_error = _monitor_json(pool_selector.shared_budget if shared else pool_selector.read_budget)
    return meter, budget, budget_error


def pace_decision(spec, hold, *, budget=None, budget_error=None, review=False, preview=False, retry=False,
                  observation=None):
    """Reuse the locked evaluation's snapshot, fetching only for otherwise unmetered modes."""
    from lu_machinery.dispatcher import allowance_pacing, pool_selector

    if budget is None and budget_error is None:
        budget, _ = _monitor_json(pool_selector.read_budget)
    decision = allowance_pacing.decide(store.tasks_dir(), spec, hold, budget, review=review, preview=preview, retry=retry)
    if observation is not None:
        observation["budget"] = budget  # receipt only, no second Monitor read
    return decision


def observation_hash(task_id: object, nonce: object) -> str | None:
    """The dispatcher's opaque run key, never the task name, raw nonce or an inferred identity."""
    if (isinstance(task_id, str) and placement._ID.fullmatch(task_id)
            and isinstance(nonce, str) and placement._NONCE.fullmatch(nonce)):
        return placement.run_hash(task_id, nonce)
    return None


def evaluate(
    mode,
    *,
    sweep,
    thresholds=None,
    disk_guard=True,
    meter=None,
    budget=None,
    budget_error=None,
    orchestrator=False,
    agent=None,
    model=None,
    placed=False,
    keeps_line=False,
    record_shadow=True,
    update_write_limit=False,
    trial_phase=None,
    run_hash=None,
):
    """Copy-adapted from delegate._evaluate_dispatch_admission, including v2 liveness.

    Disk admission measures, alerts and refuses; it never removes anything. Each task's creator
    removes its own worktree at settlement (worker._reap_settled), so no reaper runs here.
    """
    root = tasks_dir()
    if update_write_limit and mode in legacy.WRITE_CAPABLE_MODES and not (placed or orchestrator):
        thresholds = thresholds or legacy.load_thresholds()
        update_write_limit = thresholds.write_scaler is not None
    else:
        update_write_limit = False
    lock = legacy.admission_lock(root) if update_write_limit else contextlib.nullcontext()
    try:
        with lock:
            return legacy.evaluate(
                mode, root, pid_alive=legacy.process_alive,
                record_liveness=lambda record: worker_liveness(record, pid_alive=legacy.process_alive),
                on_dead=_heal_dead_in_scan if sweep else None, thresholds=thresholds, disk_guard=disk_guard,
                meter=meter, meter_budget=budget, meter_budget_error=budget_error, orchestrator=orchestrator,
                agent=agent, model=model, placed=placed, keeps_line=keeps_line, record_shadow=record_shadow,
                update_write_limit=update_write_limit, trial_phase=trial_phase, run_hash=run_hash,
            )
    except legacy.AdmissionLockTimeout as exc:
        failure = "dispatch admission lock unavailable during write limit update"
        clause, record = _refusal_admission_record(None, failure=failure)
        raise Refused(f"❌ {failure} ({clause})", 3, admission_record=record,
                      refusal_reason=RefusalReason.ADMISSION_LOCK) from exc


def allows(decision, force_reason):
    """Force may override host checks, except disk, subscription meter, fleet orchestrator cap, release pause, and memory PSI."""
    return decision.admitted or (
        force_reason is not None and not (
            decision.disk_refused
            or decision.meter_refused
            or decision.orchestrator_cap_refused
            or decision.release_pause_refused
            or decision.memory_pressure_refused
        )
    )


def _refusal_admission_record(
    decision: legacy.AdmissionDecision | None,
    *,
    failure: str,
) -> tuple[str, dict]:
    """Meter status clause and unforced refusal admission record for non-decision exits."""
    if decision is not None:
        clause = decision.meter_status_clause()
        record = decision.to_record(force_reason=None)
        record["admitted"] = False
        record["forced"] = False
        if failure not in record["failures"]:
            record["failures"] = [*record["failures"], failure]
        return clause, record
    clause = f"meter telemetry={legacy.METER_TELEMETRY_NOT_CHECKED}, effective cap=none"
    return clause, {
        "checked_at": datetime.now(UTC).isoformat(),
        "admitted": False,
        "forced": False,
        "force_reason": None,
        "failures": [failure],
        "meter": None,
        "meter_live_write_workers": None,
        "meter_effective_cap": None,
        "meter_normal_cap": None,
        "meter_unknown_cap": None,
        "meter_telemetry": legacy.METER_TELEMETRY_NOT_CHECKED,
        "meter_defer": None,
        "meter_refused": False,
    }


def _capacity_refusal_reason(decision: legacy.AdmissionDecision) -> RefusalReason | None:
    if decision.disk_refused:
        return RefusalReason.DISK_PRESSURE
    if decision.release_pause_refused:
        return RefusalReason.RELEASE_PAUSED
    if decision.orchestrator_cap_refused:
        return RefusalReason.TURN_CAP
    if decision.meter_refused:
        return RefusalReason.SUBSCRIPTION_CAPACITY
    if decision.memory_pressure_refused:
        return RefusalReason.HOST_CAPACITY
    return None


def report(decision, *, force_reason=None):
    """Legacy refusal/admit/override text and exits."""
    if decision.admitted:
        summary = decision.summary()
        if decision.meter is None:
            summary = f"{summary}, {decision.meter_status_clause()}"
        print(f"🚦 dispatch admission: admitted — {summary}", file=sys.stderr)
    elif allows(decision, force_reason):
        print(
            f"⚠️  dispatch admission overridden by --force-admission ({force_reason!r}): "
            f"{'; '.join(decision.failures)}; {decision.meter_status_clause()}",
            file=sys.stderr,
        )
    else:
        raise Refused(
            f"❌ {decision.refusal_line()}",
            4 if decision.disk_refused else 3,
            admission_record=decision.to_record(force_reason=force_reason),
            refusal_reason=_capacity_refusal_reason(decision),
        )


def precheck(mode, *, force_reason=None, placed=False, orchestrator=False, record_trial=True, run_hash=None):
    # This early check only rejects on local worker memory/load. A peer has already passed its own
    # capacity check. The shared release and meter checks still run in evaluate(), including under lock.
    if force_reason is not None or placed:
        return
    try:
        thresholds = None
        if mode in legacy.WRITE_CAPABLE_MODES and not orchestrator:
            thresholds = legacy.load_thresholds()
            if thresholds.write_scaler is not None:
                # The locked check samples refused attempts too. It enforces
                # the same host gates using the inputs it gives the scaler.
                return
        decision = legacy.precheck(mode, thresholds=thresholds, record_trial=record_trial, orchestrator=orchestrator,
                                   run_hash=run_hash)
    except ValueError as exc:
        failure = f"invalid dispatch admission threshold: {exc}"
        clause, record = _refusal_admission_record(None, failure=failure)
        raise Refused(f"❌ {failure} ({clause})", 2, admission_record=record,
                      refusal_reason=RefusalReason.ADMISSION_CONFIG) from exc
    if decision is not None:
        report(decision)


def check(mode, *, dry_run, disk_guard, force_reason=None, spec=None, orchestrator=None, placed=False, intake=False,
          keeps_line=False, run_hash=None):
    """The first check. ``reserve`` decides an admitted start again, on Monitor's own answer.

    Nothing checks a refusal or a dry run again, so neither rests on the answer dispatch processes share.
    """
    shared = not dry_run
    try:
        meter, budget, budget_error = _meter_budget(spec, placed=placed, shared=shared, keeps_line=keeps_line)
        resolved_agent = spec.agent if spec is not None else None
        resolved_model = (
            _resolved_model(resolved_agent, getattr(spec, "model", None)) if spec is not None else None
        )
        gates = {"disk_guard": disk_guard, "orchestrator": orchestrator is not None, "agent": resolved_agent,
                 "model": resolved_model, "placed": placed, "keeps_line": keeps_line, "run_hash": run_hash}
        decision = evaluate(
            mode, sweep=not dry_run, meter=meter, budget=budget, budget_error=budget_error,
            # A dry run is report-only: it records no peaks or shadow state (#2311).
            record_shadow=not dry_run, update_write_limit=not dry_run, **gates,
        )
        if shared and decision.meter_refused:
            meter, budget, budget_error = _meter_budget(spec, placed=placed, keeps_line=keeps_line)
            decision = evaluate(mode, sweep=False, meter=meter, budget=budget, budget_error=budget_error,
                                record_shadow=False, trial_phase="retry", **gates)
    except ValueError as exc:
        failure = f"invalid dispatch admission threshold: {exc}"
        clause, record = _refusal_admission_record(None, failure=failure)
        diagnostic = exc.refusal_reason if isinstance(exc, Refused) else None
        raise Refused(f"❌ {failure} ({clause})", 2, admission_record=record,
                      refusal_reason=diagnostic or RefusalReason.ADMISSION_CONFIG) from exc
    if intake and dry_run and not decision.admitted:
        from lu_machinery.dispatcher import queue

        # A future job needs no slot now. Keep the refusal intact and tolerate
        # only known transient host limits, never a mixed or untyped failure.
        if decision.limits_hit and queue._HOST_LIMITS.issuperset(decision.limits_hit):
            return decision
    report(decision, force_reason=force_reason)
    return decision


_RECENT_START_JSON_MAX_DEPTH = 8  # not-a-parameter: task JSON depth bound (#3584)
_ACTIVE_START_STATUSES = frozenset({"spawning", "running", "starting"})


def _recent_starts_by_server(
    tasks: Path, index: placement.ChargeIndex, *, now_epoch: float, window_s: float = placement.RECENT_START_WINDOW_S,
) -> dict[str, int]:
    """Count active starts launched within ``window_s`` per server so bursts spread before loadavg rises."""
    cutoff = now_epoch - window_s
    seen: dict[str, set[str]] = {}
    try:
        for path in tasks.iterdir():
            if path.suffix != ".json" or path.name.startswith(".") or _is_dispatcher_sidecar(path):
                continue
            try:
                if path.lstat().st_mtime < cutoff:
                    continue
                record = json_depth.loads(read_regular_bytes(path), max_depth=_RECENT_START_JSON_MAX_DEPTH)
            except (OSError, ValueError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            status = record.get("status")
            if not isinstance(status, str) or status not in _ACTIVE_START_STATUSES:
                continue
            started_raw = record.get("started_at") or record.get("created_at")
            if isinstance(started_raw, str):
                with contextlib.suppress(ValueError, OverflowError):
                    parsed = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
                    if parsed.tzinfo is not None and parsed.timestamp() < cutoff:
                        continue
            placed = record.get("placement")
            target = record.get("server") or (placed.get("server") if isinstance(placed, dict) else None) or placement.MAIN
            if isinstance(target, str):
                seen.setdefault(target, set()).add(str(record.get("task_id") or path.stem))
    except OSError:
        pass
    try:
        for server_dir in index.root.iterdir():
            if not server_dir.is_dir():
                continue
            for path in server_dir.iterdir():
                if path.suffix != ".json" or path.name.startswith("."):
                    continue
                try:
                    if path.lstat().st_mtime < cutoff:
                        continue
                except OSError:
                    continue
                # A charge counts by its filename even when its contents cannot be read.
                task, _, nonce = path.stem.rpartition(".")
                if placement._ID.fullmatch(task) and placement._NONCE.fullmatch(nonce):
                    seen.setdefault(server_dir.name, set()).add(task)
    except OSError:
        pass
    return {name: len(ids) for name, ids in seen.items()}


def _main_snapshot(recent_starts: int, *, taken_at: float) -> placement.Snapshot | None:
    """Main server's live load, memory, PSI and disk snapshot for room-based placement."""
    host = legacy.probe_host()
    if not host.proc_available or host.mem_available_bytes is None:
        return None
    disk = legacy.probe_disk()
    psi = legacy.probe_memory_pressure()
    pressure = legacy._pressure_with_memory_sample(psi)
    psi_ok = psi.error is None and psi.avg10 is not None and psi.avg60 is not None
    return placement.Snapshot(
        placement.MAIN,
        taken_at,
        True,
        host.mem_available_bytes,
        memory_psi_some_avg10=psi.avg10 if psi_ok else None,
        memory_psi_some_avg60=psi.avg60 if psi_ok else None,
        memory_psi_some_avg300=psi.avg300 if psi_ok else None,
        memory_psi_some_total=psi.total if psi_ok else None,
        memory_psi_age_s=0.0 if psi_ok else None,
        load_per_cpu=host.load_per_cpu,
        cpu_avg10=pressure["cpu.some"]["avg10"], cpu_avg60=pressure["cpu.some"]["avg60"],
        io_full_avg60=pressure["io.full"]["avg60"], sample_age_s=0.0,
        disk_used_pct=disk.used_percent,
        recent_starts=recent_starts,
    )


def plan_placement(
    server: str | None, *, config: placement.PlacementConfiguration, job_class: str, eligible: bool, dry_run: bool,
    record_path: Path, takeover: bool, check_upload: Callable[[dict[str, bytes]], None],
    requires_sources: bool = False, origin: Callable[[], str] | None = None, model: str | None = None,
    account: str | None = None, awaited: frozenset[str] = frozenset(), forced: bool = False,
    run_hash: str | None = None,
) -> tuple[placement.Decision | None, tuple[int, frozenset[str]]]:
    """Resolve placement before admission. An explicit peer request cannot become a main run.

    The second value is for ``placement.reserve_slot``: how many workers of this class the chosen peer's memory
    reading has room for, and the charges that were open before that reading. ``forced`` (``--force-admission``)
    passes a peer's load aim, as it passes main's.
    """
    no_room: tuple[int, frozenset[str]] = (0, frozenset())
    closed = placement.closed_servers()

    def main_only(reason: str) -> tuple[placement.Decision, tuple[int, frozenset[str]]]:
        placement.require_open(placement.MAIN, closed)
        return placement.Decision(placement.MAIN, reason), no_room

    if config.missing_default is not None and server not in (None, placement.MAIN):
        raise placement.PlacementError("placement_disabled", f"no settings file at {config.missing_default}")
    if not config.settings.enabled or server == placement.MAIN:
        decision = placement.place(
            config.settings, task_class=placement.ClassReserve(job_class, 1), snapshots=dict,
            quarantined=lambda _: False, now=time.monotonic(), server=server, closed=frozenset(closed),
        )
        return (decision if config.settings.enabled else None), no_room
    task_class = config.classes.get(job_class)
    if not eligible or task_class is None:
        if server is not None:
            raise placement.PlacementError("placement_class_unsupported", job_class)
        return main_only("class not placeable")
    if reason := placement.main_only_reason(record_path, takeover=takeover, budget=config.settings.upload_budget_bytes,
                                            check_upload=check_upload):
        if server is not None:
            raise placement.PlacementError("placement_requires_main", reason)
        return main_only(reason)
    if server is not None and server not in config.servers:
        raise placement.PlacementError("placement_server_ineligible", f"{server}: unknown")
    if server is not None:
        placement.require_open(server, closed)
    repository = None
    if origin is not None:
        try:
            repository = origin()
        except (OSError, ValueError, subprocess.SubprocessError):
            if server is not None:
                raise
            return main_only("origin unverified")

    from lu_machinery.dispatcher import worker

    tasks = tasks_dir()
    index = placement.ChargeIndex(placement.state_directory(tasks))
    recent_starts = _recent_starts_by_server(tasks, index, now_epoch=time.time())
    snapshots: dict[str, placement.Snapshot | None] = {}
    covered: dict[str, frozenset[str]] = {}
    for name, entry in config.servers.items():
        if server is not None and name != server:
            continue
        if name in closed:
            # Only remember a place in line for peers that accept automatic work of this class.
            if entry.weight != "manual_only" and job_class in entry.classes:
                snapshots[name] = None
            continue
        if entry.weight == "manual_only" and server is None:
            snapshots[name] = placement.Snapshot(name, 0, False, 0, weight=entry.weight)
            continue
        hands = config.hands(name)
        covered[name] = index.names(name)
        try:
            snapshot = config.snapshot(hands)
        except (placement.HandsUnreachable, placement.HandsReplyLost):
            # A restart may have begun while hello was in flight.
            if name in placement.closed_servers():
                if server == name:
                    raise placement.PlacementError("server_closed", name) from None
                snapshots[name] = None
                continue
            if not dry_run:
                placement.quarantine(tasks, name)
            if server == name:
                raise placement.PlacementError("placement_unreachable") from None
            snapshots[name] = None
            continue
        except placement.HandsRefused as exc:
            if server == name:
                raise placement.PlacementError("placement_hello_refused", exc.code) from None
            snapshots[name] = None
            continue
        if snapshot.hello_ok and not dry_run:
            worker.reconcile_placement(tasks, hands, config.settings)
        snapshots[name] = replace(snapshot, recent_starts=recent_starts.get(name, 0))
    limits = legacy.load_thresholds()
    now_mono = time.monotonic()
    main_refusal: str | None = None
    if server is None and (main_snap := _main_snapshot(recent_starts.get(placement.MAIN, 0), taken_at=now_mono)) is not None:
        snapshots[placement.MAIN] = main_snap
        agent_name, _, raw_mode = job_class.partition(":")
        mode = raw_mode or "read-only"
        try:
            local = evaluate(
                mode,
                agent=agent_name or None,
                model=_resolved_model(agent_name, model) if agent_name else None,
                sweep=False,
                thresholds=limits,
                disk_guard=(mode in legacy.WRITE_CAPABLE_MODES),
                record_shadow=False, trial_phase=None if dry_run else "placement", run_hash=run_hash,
            )
            if not allows(local, "forced" if forced else None):
                main_refusal = next(iter(local.limits_hit), "local_capacity")
        except (OSError, ValueError, Refused):
            main_refusal = "local_capacity_unknown"
    floor_bytes = int(limits.min_mem_available_gib * 1024**3)
    model, account = _runs_on(job_class.partition(":")[0], model, account)
    decision = placement.place(
        config.settings, task_class=task_class, snapshots=lambda: snapshots,
        quarantined=index.quarantined, now=now_mono, server=server, requires_sources=requires_sources,
        origin=repository, model=model, account=account, awaited=awaited, closed=frozenset(closed),
        memory_psi_max_avg10=limits.memory_psi_max_avg10,
        memory_psi_max_avg60=limits.memory_psi_max_avg60,
        memory_psi_max_age_s=limits.memory_psi_max_age_s,
        min_mem_available_bytes=floor_bytes, max_load_per_cpu=limits.max_load_per_cpu, force_load=forced,
        max_disk_used_pct=limits.disk_refuse_used_percent, main_refusal=main_refusal,
        server_full_limits=limits.server_full, record_trial=not dry_run, trial_now=time.monotonic(),
    )
    chosen = snapshots.get(decision.server)
    if chosen is None:
        return decision, no_room
    decision = replace(decision, load_per_cpu=chosen.load_per_cpu, max_load_per_cpu=limits.max_load_per_cpu)
    if decision.server == placement.MAIN:
        return decision, no_room
    if forced:
        decision = replace(decision, overridden=placement.load_refusal(chosen, limits.max_load_per_cpu))
    return decision, (int(placement.memory_fit(chosen, task_class, floor_bytes)), covered[decision.server])


def confirm_placement(
    decision: placement.Decision, *, config: placement.PlacementConfiguration, server: str | None, repo: Path, origin: str,
    head: str, mode: str, push_gate: Mapping[str, str] | None = None, branch: str | None = None,
) -> placement.Decision:
    """Ask the chosen peer to check this exact commit with its own import code, before anything is reserved (#3162).

    ``hello`` cannot answer this: the review environment and the site packages depend on the start commit. A peer
    that refuses, or does not answer, leaves automatic work on main with the reason; an explicit peer is refused.
    """
    try:
        hands = config.hands(decision.server)
        reason = hands.can_run(origin, head, mode, push_gate, branch)
        if mode == "read-only" and reason in {"commit_missing", "origin_fetch_unsupported"}:
            # An unpublished pin may exist only in the registered primary. Importing it is never admission.
            hands.import_head(repo, origin, head, limit=config.settings.upload_budget_bytes)
            reason = hands.can_run(origin, head, mode, push_gate, branch)
    except placement.HandsRefused as exc:
        reason = exc.code
    except (placement.HandsUnreachable, placement.HandsReplyLost):
        reason = "can_run_unknown"
    if reason is None:
        return decision
    if server is not None:
        placement.require_open(server, placement.closed_servers())
        raise placement.PlacementError("placement_server_ineligible", f"{decision.server}: {reason}")
    fallback = placement.Decision(
        placement.MAIN, "main fallback", {name: score for name, score in decision.scores.items() if name != decision.server},
        {**decision.refused, decision.server: reason})
    if placement.MAIN in placement.closed_servers():
        raise placement.MainClosed(fallback, head)
    return fallback


def _runs_on(agent: str, model: str | None, account: str | None) -> tuple[str, str | None]:
    """The catalog model ID and ``<agent>:<label>`` a server must report for this task (``Host.hello``)."""
    from lu_machinery.agent_runtime import agy_accounts, attempt_boundary, codex_accounts
    from lu_machinery.dispatcher import checks
    from lu_machinery.review.model_catalog import canonical_model_id, load_model_catalog

    catalog = load_model_catalog()
    model = _resolved_model(agent, model) or "unspecified"
    defaults = {"agy": agy_accounts.DEFAULT_AGY_ACCOUNT, "claude": attempt_boundary.DEFAULT_CLAUDE_ACCOUNT,
                "codex": codex_accounts.DEFAULT_CODEX_ACCOUNT}
    return (canonical_model_id(checks._normalize_native_claude_alias(agent, model, catalog), catalog) or model,
            f"{agent}:{account or defaults[agent]}" if agent in defaults else None)


# --- An orchestrator turn's stream lease (DRIVERS-1122) -------------------------------------------------------------
# Monitor's stream lease is the one exclusion authority for a stream, shared with the legacy launchers. reserve()
# claims it through Monitor's CAS claim before the admission lock, as holder harness TURN_HOLDER_HARNESS with the
# turn's run nonce and task id. Only the exact holder's release (settlement's proof that the run is gone, or a
# provably pre-launch abort) or an attributed operator force release frees it: Monitor never supersedes an active
# turn lease, expired or not, and a turn never supersedes an active lease (session_streams.store).
# The claimed lease and the Monitor that granted it are the hold's and the record's TURN_LEASE_KEY:
# {"monitor": "http://127.0.0.1:<port>", "lease": {stream_id, session_id, lease_id, generation, fencing_token,
#  holder, expires_at, ttl_seconds}}.
TURN_LEASE_KEY = "turn_lease"
# Every turn's task id, and so its tree's name, starts with this. A --cwd attachment names the tree it borrows: a
# tree so named is a turn's whatever its task record says, or whether one exists.
TURN_TASK_PREFIX = "turn-"
# A turn's lease TTL covers, in order: claim to scope start (admission, worktree creation, the record), the run
# (--hard-timeout) and the supervisor's settlement after it (the scope's RuntimeMaxSec covers both), the scope's
# stop (TimeoutStopSec, then SIGKILL) and clock and rounding margin. Expiry only says someone should look.
TURN_SETUP_BUDGET_S = 600
TURN_SUPERVISOR_GRACE_S = 600
TURN_STOP_TIMEOUT_S = 30
TURN_TTL_MARGIN_S = 60
_TURN_LEASE_FIELDS = frozenset({"stream_id", "session_id", "lease_id", "generation", "fencing_token", "holder",
                                "expires_at", "ttl_seconds"})
_HOLDER_FIELDS = ("agent", "harness", "instance_id", "task_id", "process_id", "holder_kind", "host_id")
# Monitor's status read publishes a holder without its secret identity fields (instance_id, process_id) and the
# exact envelope only as its lease_digest (epics_router._lease_payload).
_STATUS_HOLDER_FIELDS = ("agent", "harness", "task_id", "holder_kind", "host_id")


def turn_timing(hard_timeout) -> tuple[int, int]:
    """A turn's scope ``RuntimeMaxSec`` and lease TTL in whole seconds; a typed ValueError for an unusable deadline."""
    from lu_machinery.session_streams.store import MAX_TTL_SECONDS

    fixed = TURN_SUPERVISOR_GRACE_S + TURN_SETUP_BUDGET_S + TURN_STOP_TIMEOUT_S + TURN_TTL_MARGIN_S
    if (isinstance(hard_timeout, bool) or not isinstance(hard_timeout, int | float) or not math.isfinite(hard_timeout)
            or not 0 < hard_timeout <= MAX_TTL_SECONDS - fixed):
        raise ValueError(f"orchestrator_timeout_refused: a turn needs a finite --hard-timeout above 0 and at most "
                         f"{MAX_TTL_SECONDS - fixed} s, so its lease fits Monitor's {MAX_TTL_SECONDS} s limit")
    runtime = math.ceil(hard_timeout) + TURN_SUPERVISOR_GRACE_S
    return runtime, runtime + TURN_SETUP_BUDGET_S + TURN_STOP_TIMEOUT_S + TURN_TTL_MARGIN_S


def _turn_holder(agent: str, task_id: str, run_nonce: str) -> dict:
    """The holder fields a turn claims with, in the order Monitor's projection names them."""
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS

    return {"agent": agent, "harness": TURN_HOLDER_HARNESS, "instance_id": run_nonce, "task_id": task_id,
            "process_id": os.getpid(), "holder_kind": "process", "host_id": None}


def _lease_refused(reason: str, *, diagnostic: RefusalReason = RefusalReason.TURN_LEASE_UNKNOWN) -> Refused:
    clause, record = _refusal_admission_record(None, failure=reason)
    return Refused(f"❌ {reason} ({clause})", 3, admission_record=record, refusal_reason=diagnostic)


def same_typed(value, expected) -> bool:
    """``value`` equals ``expected`` with the same JSON type at every level: 1.0 or True never stands in for 1."""
    if isinstance(expected, dict):
        return (isinstance(value, dict) and set(value) == set(expected)
                and all(same_typed(value[key], item) for key, item in expected.items()))
    return type(value) is type(expected) and value == expected


def _valid_token(value) -> bool:
    """A public Monitor projection token, by Monitor's own sanitizer (epics_router._token)."""
    from lu_machinery.api.occupancy_sanitize import safe_field

    return isinstance(value, str) and safe_field(value, role="task_id") == value


def _positive(value) -> bool:
    return type(value) is int and value > 0


def _non_negative(value) -> bool:
    return type(value) is int and value >= 0


def _valid_holder(holder) -> bool:
    """A holder as Monitor's projection writes it (epics_router._lease_payload), by Monitor's own rule.

    ``LeaseHolder.validate`` decides identities, an app thread's canonical UUID task id and a process holder's
    pid; Monitor's projection sanitizers decide public tokens and opaque host ids; a JSON boolean is never a pid.
    """
    from lu_machinery.api.occupancy_sanitize import opaque_host_id
    from lu_machinery.session_streams.model import HolderKind, LeaseHolder

    if not (isinstance(holder, dict) and set(holder) == set(_HOLDER_FIELDS)
            and all(_valid_token(holder[name]) for name in ("agent", "harness", "instance_id"))
            and (holder["task_id"] is None or _valid_token(holder["task_id"]))
            and (holder["host_id"] is None or (isinstance(holder["host_id"], str) and opaque_host_id(holder["host_id"])))
            and isinstance(holder["holder_kind"], str)
            and holder["holder_kind"] in {kind.value for kind in HolderKind}
            and (holder["process_id"] is None or _positive(holder["process_id"]))):
        return False
    try:
        LeaseHolder(agent=holder["agent"], harness=holder["harness"], instance_id=holder["instance_id"],
                    process_id=holder["process_id"], task_id=holder["task_id"],
                    holder_kind=HolderKind(holder["holder_kind"]), host_id=holder["host_id"]).validate()
    except (ValueError, TypeError):
        return False
    return True


def _valid_lease_identity(lease, stream: str) -> bool:
    """A lease on ``stream`` whose identity, fence and holder are all well formed."""
    return (isinstance(lease, dict) and lease.get("stream_id") == stream
            and _valid_token(lease.get("session_id")) and _valid_token(lease.get("lease_id"))
            and _positive(lease.get("generation")) and _positive(lease.get("fencing_token"))
            and _valid_holder(lease.get("holder")))


def _valid_status_lease(lease: object, stream: str) -> TypeGuard[dict[str, Any]]:
    """A lease as Monitor's status read publishes it: public holder fields and the envelope's ``lease_digest``."""
    from lu_machinery.api.occupancy_sanitize import opaque_host_id
    from lu_machinery.session_streams.model import HolderKind

    holder = lease.get("holder") if isinstance(lease, dict) else None
    digest = lease.get("lease_digest") if isinstance(lease, dict) else None
    return (isinstance(lease, dict) and lease.get("stream_id") == stream
            and isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
            and _positive(lease.get("generation")) and _positive(lease.get("fencing_token"))
            and isinstance(holder, dict) and set(holder) == set(_STATUS_HOLDER_FIELDS)
            and _valid_token(holder["agent"]) and _valid_token(holder["harness"])
            and (holder["task_id"] is None or _valid_token(holder["task_id"]))
            and (holder["host_id"] is None or (isinstance(holder["host_id"], str) and opaque_host_id(holder["host_id"])))
            and isinstance(holder["holder_kind"], str) and holder["holder_kind"] in {kind.value for kind in HolderKind}
            # LeaseHolder.validate's rule for the fields the status still names: an app thread's canonical UUID.
            and (holder["holder_kind"] != HolderKind.APP_THREAD.value or _canonical_uuid(holder["task_id"]))
            and _valid_lease_timing(lease, match_ttl=True))


def _canonical_uuid(value) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _valid_projection_lease(lease: object, stream: str, *, match_ttl: bool = True) -> TypeGuard[dict[str, Any]]:
    """A lease payload as Monitor's holder-operation replies write it, envelope included (epics_router._lease_payload).

    For claim answers (``match_ttl=True``), Monitor computes ``expires_at`` by adding ``ttl_seconds`` to
    ``heartbeat_at``. Release acknowledgements echo default timestamps, so ``match_ttl=False`` checks only that
    ``expires_at`` does not precede ``heartbeat_at``.
    """
    return isinstance(lease, dict) and _valid_lease_identity(lease, stream) and _valid_lease_timing(
        lease, match_ttl=match_ttl)


def _valid_lease_timing(lease: dict, *, match_ttl: bool) -> bool:
    """A lease's states, version, TTL and timestamps as Monitor's projection writes them."""
    from lu_machinery.session_streams.store import MAX_TTL_SECONDS

    state, session = lease.get("state"), lease.get("session_state")
    heartbeat = store.parse_utc_timestamp(lease.get("heartbeat_at"))
    expires = store.parse_utc_timestamp(lease.get("expires_at"))
    if not (isinstance(state, str) and state in _LEASE_STATES
            and isinstance(session, str) and session in _SESSION_STATES
            and (session in ("closed", "expired") if state == "released" else session in ("open", "rolling"))
            and _positive(lease.get("version"))
            and _positive(lease.get("ttl_seconds")) and lease["ttl_seconds"] <= MAX_TTL_SECONDS
            and _non_negative(lease.get("age_seconds"))
            and heartbeat is not None and expires is not None):
        return False
    if match_ttl:
        return expires - heartbeat == timedelta(seconds=lease["ttl_seconds"])
    return expires >= heartbeat


def _claimed_lease(response, stream: str, holder: dict, session_id: str, lease_id: str, ttl_s: int) -> dict | None:
    """The lease envelope part of a claim answer, when it is exactly the new lease this claim asked for."""
    lease = response.get("lease") if isinstance(response, dict) else None
    if not (isinstance(response, dict) and response.get("schema") == _REMOTE_LIFECYCLE_SCHEMA
            and response.get("outcome") == "claimed" and response.get("stream_id") == stream
            and response.get("session_state") == "open" and _valid_projection_lease(lease, stream)):
        return None
    expires = store.parse_utc_timestamp(lease.get("expires_at"))
    remaining = None if expires is None else (expires - datetime.now(UTC)).total_seconds()
    if not (lease["session_id"] == session_id and lease["lease_id"] == lease_id
            and lease["state"] == "active" and lease["session_state"] == "open"
            and same_typed(lease["holder"], holder) and lease["ttl_seconds"] == ttl_s
            and remaining is not None and 0 < remaining <= ttl_s + TURN_TTL_MARGIN_S):
        return None
    return {name: lease[name] for name in _TURN_LEASE_FIELDS}


def claim_turn(stream: str, task_id: str, run_nonce: str, *, agent: str, ttl_s: int,
               prompt: bytes = b"", launch: dict | None = None, _released_predecessor: bool = False) -> dict:
    """Claim ``stream``'s Monitor lease for this turn: the envelope to keep, or a typed Refused (exit 3).

    ``orchestrator_stream_leased`` only for a verified conflict (Monitor's turn-conflict detail); every other
    answer, an outage, a malformed or replayed one included, is ``orchestrator_lease_unknown``. An unknown
    answer is not retried: it may hide a committed claim, which then holds the stream until an operator
    releases it. A verified conflict is retried once, and only after this call released the exact lease of
    a settled turn whose children no longer block (the turn kept the claim while they were live). Its live
    children do not block when ``prompt`` proves this turn continues it: this turn adopts them.
    """
    from lu_machinery.session_streams.store import TURN_CONFLICT_PREFIX
    from lu_machinery.session_supervisor.remote import RemoteClaimConflictError, RemoteEpicClient

    holder = _turn_holder(agent, task_id, run_nonce)
    # Random, never derived from the run nonce (task listings publish it): these ids are what no other reader can
    # rebuild, and only the hold's TURN_LEASE_KEY envelope keeps them.
    session_id, lease_id = f"turn-session-{uuid.uuid4().hex}", f"turn-lease-{uuid.uuid4().hex}"
    try:
        from lu_machinery.session_streams.model import HolderKind, LeaseHolder

        client = RemoteEpicClient()
        _lease, response = client.claim(
            stream_id=stream, lineage_id=f"dispatch-turn-{run_nonce}", ttl_seconds=ttl_s, session_id=session_id,
            lease_id=lease_id, digest_limit=0,
            holder=LeaseHolder(agent=holder["agent"], harness=holder["harness"], instance_id=run_nonce,
                               process_id=holder["process_id"], task_id=task_id, holder_kind=HolderKind.PROCESS),
        )
    except RemoteClaimConflictError as exc:
        if exc.detail.startswith(f"{TURN_CONFLICT_PREFIX}:"):
            detail = exc.detail[len(TURN_CONFLICT_PREFIX) + 1:].strip()
            if not _released_predecessor and _release_cleared_predecessor(stream, detail, prompt, launch=launch):
                return claim_turn(stream, task_id, run_nonce, agent=agent, ttl_s=ttl_s, _released_predecessor=True)
            match = _LEASE_DIGEST_RE.search(detail)
            note = _held_turn_lease_note(stream, lease_digest=match.group(1), prompt=prompt) if match else None
            suffix = f"; {note}" if note else ""
            raise _lease_refused(f"orchestrator_stream_leased: {stream} has an active lease that no turn supersedes "
                                 f"({detail:.300}){suffix}", diagnostic=RefusalReason.TURN_STREAM_LEASED) from None
        raise _lease_refused(f"orchestrator_lease_unknown: Monitor refused the claim without naming a turn conflict "
                             f"({exc.detail:.160}); nothing started") from None
    except Exception as exc:  # the lease authority's boundary: any failure is unknown, never "no lease"
        raise _lease_refused(f"orchestrator_lease_unknown: the Monitor claim failed ({type(exc).__name__}); nothing "
                             "started, and a claim Monitor committed holds the stream until an operator releases "
                             "it") from None
    lease = _claimed_lease(response, stream, holder, session_id, lease_id, ttl_s)
    envelope = None if lease is None else {"monitor": client.base, "lease": lease}
    try:
        if envelope is None:
            raise ValueError("not this turn's new lease")
        _turn_lease(envelope, stream=stream, task_id=task_id, run_nonce=run_nonce)  # exactly what release accepts
    except (ValueError, TypeError):
        raise _lease_refused("orchestrator_lease_unknown: Monitor's claim answer is not exactly this turn's new "
                             "lease; nothing started, and the stream stays held until an operator releases it") from None
    return envelope


def _turn_lease(envelope, *, stream: str, task_id: str, run_nonce: str):
    """The Monitor base and Lease an envelope names, when it is exactly this turn's; ValueError otherwise."""
    from lu_machinery.session_streams.model import HolderKind, Lease, LeaseHolder
    from lu_machinery.session_streams.store import MAX_TTL_SECONDS, TURN_HOLDER_HARNESS
    from lu_machinery.session_supervisor.remote import RemoteSupervisorError, monitor_url

    lease = envelope.get("lease") if isinstance(envelope, dict) else None
    holder = lease.get("holder") if isinstance(lease, dict) else None
    if not (isinstance(envelope, dict) and set(envelope) == {"monitor", "lease"} and isinstance(lease, dict)
            and set(lease) == _TURN_LEASE_FIELDS and isinstance(holder, dict) and set(holder) == set(_HOLDER_FIELDS)
            and _valid_lease_identity(lease, stream) and holder["harness"] == TURN_HOLDER_HARNESS
            and holder["instance_id"] == run_nonce and holder["task_id"] == task_id
            and holder["holder_kind"] == "process" and holder["host_id"] is None
            and store.parse_utc_timestamp(lease["expires_at"]) is not None
            and _positive(lease["ttl_seconds"]) and lease["ttl_seconds"] <= MAX_TTL_SECONDS
            and isinstance(envelope["monitor"], str)):
        raise ValueError("the turn's lease envelope is not this run's")
    try:
        base = monitor_url(envelope["monitor"])
    except RemoteSupervisorError:
        raise ValueError("the turn's lease names no loopback Monitor") from None
    if base != envelope["monitor"]:
        raise ValueError("the turn's lease names another Monitor spelling")
    return base, Lease(
        stream_id=stream, session_id=lease["session_id"], lease_id=lease["lease_id"], generation=lease["generation"],
        fencing_token=lease["fencing_token"], expires_at=lease["expires_at"], heartbeat_at=lease["expires_at"],
        ttl_seconds=lease["ttl_seconds"], version=1,
        holder=LeaseHolder(agent=holder["agent"], harness=TURN_HOLDER_HARNESS, instance_id=run_nonce,
                           process_id=holder["process_id"], task_id=task_id, holder_kind=HolderKind.PROCESS),
    )


def release_turn(envelope, *, stream: str, task_id: str, run_nonce: str) -> str | None:
    """Release exactly this turn's lease at the Monitor that granted it: None once released, else why it stays.

    One attempt: an outage or a lost answer leaves the lease held (Monitor fences any late release away from a
    successor), and nothing re-claims or force-releases it.
    """
    from lu_machinery.session_supervisor.remote import RemoteEpicClient, RemoteLeaseLostError

    try:
        base, lease = _turn_lease(envelope, stream=stream, task_id=task_id, run_nonce=run_nonce)
    except (ValueError, TypeError) as exc:
        return f"orchestrator_lease_release_refused: {exc}"
    try:
        response = RemoteEpicClient(base=base).release(lease)
    except RemoteLeaseLostError:
        return ("orchestrator_lease_release_fenced: Monitor no longer holds this exact lease (an operator force "
                "release or a successor)")
    except Exception as exc:  # the lease authority's boundary: any failure is unknown, never "released"
        return (f"orchestrator_lease_release_unknown: ({type(exc).__name__}); the lease stays held until its exact "
                "holder or an operator releases it")
    acknowledged = response.get("lease") if isinstance(response, dict) else None
    if not (isinstance(response, dict) and response.get("schema") == _REMOTE_LIFECYCLE_SCHEMA
            and response.get("outcome") == "released"
            and ("stream_id" not in response or response["stream_id"] == stream)
            and ("session_state" not in response or response["session_state"] == "closed")
            and _valid_projection_lease(acknowledged, stream, match_ttl=False)
            and acknowledged["state"] == "released" and acknowledged["session_state"] == "closed"
            and all(same_typed(acknowledged.get(name), envelope["lease"][name])
                    for name in ("stream_id", "session_id", "lease_id", "generation", "fencing_token", "holder"))):
        return "orchestrator_lease_release_unknown: Monitor's answer does not acknowledge this exact lease"
    return None


def turn_start_deadline(envelope, runtime_s: int) -> float | None:
    """The latest time (POSIX seconds) the turn's scope may start so its lease outlasts run, stop and margin.

    None when the lease's expiry is unreadable. The scope launch itself enforces it again, right before it starts
    the scope (``dispatch_isolation``), after every blocking step of the launch.
    """
    lease = envelope.get("lease") if isinstance(envelope, dict) else None
    expires = store.parse_utc_timestamp(lease.get("expires_at")) if isinstance(lease, dict) else None
    if expires is None:
        return None
    return expires.timestamp() - (runtime_s + TURN_STOP_TIMEOUT_S + TURN_TTL_MARGIN_S)


def turn_launch_refusal(envelope, runtime_s: int) -> str | None:
    """Why the turn's lease no longer covers its run and stop (checked before its record is published), or None."""
    deadline = turn_start_deadline(envelope, runtime_s)
    if deadline is None:
        return "orchestrator_lease_budget_unknown: the turn's lease expiry is unreadable; nothing started"
    if (late := datetime.now(UTC).timestamp() - deadline) > 0:
        return (f"orchestrator_lease_budget_short: the turn's lease no longer covers its run and stop "
                f"({runtime_s + TURN_STOP_TIMEOUT_S + TURN_TTL_MARGIN_S} s) by {late:.0f} s; nothing started")
    return None


def turn_tree_refusal(tree) -> str | None:
    """Why a ``--cwd`` attachment to ``tree`` would add a writer to an orchestrator turn's tree, or None.

    The caller holds the repository's worktree lock. A tree named like a turn (TURN_TASK_PREFIX) is a turn's,
    whatever records exist; a tree whose name is a task id whose record is a turn, or cannot be read, refuses too.
    The name is the tree's real one, whatever spelling (``TREE/sub/..``) the caller used.
    """
    from lu_machinery.orchestration.task_record_store import archived_task_record_path, task_archive_lock

    try:
        name = Path(os.path.realpath(tree)).name
    except (OSError, ValueError):  # a spelling the filesystem cannot resolve names no tree it can vouch for
        return "orchestrator_turn_writer_refused: the tree's real path cannot be resolved"
    if name.startswith(TURN_TASK_PREFIX):
        return f"orchestrator_turn_writer_refused: {name:.128} is an orchestrator turn's tree, which no other task writes"
    try:
        hot = store.record_path(name)
    except ValueError:
        return None  # no task id names it
    unreadable = f"orchestrator_turn_writer_refused: the record of {name:.128}, which may own this tree, cannot be read"
    try:
        # Archive and restore move records under this lock, so no owner is between the two names while both are read.
        with task_archive_lock(hot.parent):
            return _owner_refusal(name, (hot, archived_task_record_path(hot.parent, name)), unreadable)
    except (OSError, ValueError):
        return unreadable


def _owner_refusal(name: str, locations, unreadable: str) -> str | None:
    """The refusal the first present owner record of ``name`` gives, in ``locations`` order (hot, then archive).

    Only a location proven absent (``lstat``: not found) yields to the next. A record once observed decides: it must
    be a regular file that validates through ``parse_task_record`` and names ``name``, or the tree's owner is unknown
    and the tree refused.
    """
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream
    from lu_machinery.orchestration.task_record_store import parse_task_record

    for candidate in locations:
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):  # an inaccessible record is not an absent one
            return unreadable
        try:
            if not stat.S_ISREG(info.st_mode):
                return unreadable
            record = parse_task_record(candidate, candidate.read_bytes())
            if not (isinstance(record, dict) and record.get("task_id") == name):
                return unreadable
            stream = orchestrator_stream(record)
        except (OSError, ValueError, RecursionError):  # vanished since observed, damaged, or an unknown turn stream
            return unreadable
        if stream is not None:
            return f"orchestrator_turn_writer_refused: {name:.128} is the orchestrator turn on {stream}"
        return None
    return None  # no record names it, and every turn's tree carries the turn prefix


def turn_lease_probe(stream):
    """A dry run's read of ``stream``'s lease: why a turn would be refused, or None when it would claim.

    Any active lease is busy, expired or not (a turn never supersedes one); an unreachable, refused or malformed
    answer is unknown. Reads only.
    """
    from lu_machinery.session_supervisor.remote import RemoteEpicClient

    try:
        response = RemoteEpicClient().stream(stream, digest_limit=0)
    except Exception as exc:  # the lease authority's boundary: any failure is unknown, never "no lease"
        return f"orchestrator_lease_unknown: the Monitor stream lease read failed ({type(exc).__name__})"
    if not isinstance(response, dict) or response.get("schema") != _REMOTE_LIFECYCLE_SCHEMA:
        return "orchestrator_lease_unknown: the Monitor answer uses an unsupported schema"
    if response.get("stream_id") != stream:
        return "orchestrator_lease_unknown: the Monitor answer names another stream"
    if "lease" not in response or "session_state" not in response:
        return "orchestrator_lease_unknown: the Monitor answer has no lease or session state field"
    lease = response["lease"]
    if lease is None:  # the projection's explicit "no lease", which has no session either
        return None if response["session_state"] is None else (
            "orchestrator_lease_unknown: the Monitor answer names a session but no lease")
    if not (_valid_status_lease(lease, stream) and response["session_state"] == lease["session_state"]):
        return "orchestrator_lease_unknown: the Monitor lease is malformed or its states disagree"
    state = lease["state"]
    if state == "released":
        return None
    holder = lease["holder"]
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS

    note = (_held_turn_lease_note(stream, lease_digest=lease["lease_digest"], task_id=holder.get("task_id"))
            if holder.get("harness") == TURN_HOLDER_HARNESS else None)
    suffix = f"; {note}" if note else ""
    return (f"orchestrator_stream_leased: {stream} has an active lease, which no turn supersedes "
            f"(holder {holder.get('agent')!s:.64}/{holder.get('harness')!s:.64}, {state}, "
            f"expires {lease['expires_at']!s:.40}){suffix}")


_LEASE_DIGEST_RE = re.compile(r"\blease_digest=([0-9a-f]{64})\b")


def _single_line(text: object, limit: int = 160) -> str | None:
    if not isinstance(text, str):
        return None
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    if not cleaned:
        return None
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 3] + "..."


def _record_matches_turn_lease(record: object, stream: str, digest: str) -> bool:
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream
    from lu_machinery.session_supervisor.remote import envelope_digest

    if not isinstance(record, dict):
        return False
    try:
        if orchestrator_stream(record) != stream:
            return False
        envelope = record.get(TURN_LEASE_KEY)
        lease = envelope.get("lease") if isinstance(envelope, dict) else None
        return isinstance(lease, dict) and envelope_digest(lease) == digest
    except (KeyError, TypeError, ValueError):
        return False


def _held_turn_lease_reason(record: dict) -> str | None:
    if reason := _single_line(record.get("turn_lease_disposition_reason"), limit=160):
        return reason
    parts: list[str] = []
    for label, key in (("live", "orphaned_child_tasks"), ("unknown", "unknown_child_tasks"),
                       ("unreadable", "unreadable_child_records")):
        raw = record.get(key)
        if isinstance(raw, list):
            names = [item for item in raw if isinstance(item, str) and item]
            if names:
                parts.append(f"{label}={', '.join(names)}")
    if parts:
        return _single_line(f"children_unsettled: {'; '.join(parts)}", limit=160)
    return None


def _held_turn_lease_note(
    stream: str, *, lease_digest: str | None = None, task_id: str | None = None, prompt: bytes = b"",
) -> str | None:
    """Best-effort explanation from the matching local turn record for an active ``dispatch-turn`` lease.

    Matches only by exact ``lease_digest`` on ``stream`` so an unrelated or overwritten task record is never
    attributed to the current lease. Never raises and never alters a refusal decision.
    """
    if not (isinstance(lease_digest, str) and len(lease_digest) == 64
            and all(ch in "0123456789abcdef" for ch in lease_digest)):
        return None
    try:
        matched: dict | None = None
        if isinstance(task_id, str) and task_id:
            candidate = store.read(task_id, missing_ok=True)
            if _record_matches_turn_lease(candidate, stream, lease_digest):
                matched = candidate
        if matched is None:
            holders = store.list_tasks(match_record=lambda held: _record_matches_turn_lease(held, stream, lease_digest))
            matched = next(iter(holders), None)
        if matched is None:
            return None
        tid = _single_line(matched.get("task_id"), limit=64)
        status = _single_line(matched.get("status"), limit=32)
        if not tid or not status:
            return None
        if status in store.ACTIVE:
            return f"holder_task={tid} status={status}"
        held = _held_turn_lease_reason(matched)
        base = f"holder_task={tid} status={status} held_reason={held}" if held else f"holder_task={tid} status={status}"
        from lu_machinery.dispatcher import worker

        if worker._children_hold_may_rerelease(matched) and (
            hint := lineage.successor_adoption_hint(prompt, stream, matched, lease_digest=lease_digest)
        ):
            return f"{base}; {hint}"
        return base
    except Exception:
        return None


def _release_cleared_predecessor(
    stream: str, detail: str, prompt: bytes = b"", *, launch: dict | None = None,
) -> bool:
    """Release the settled turn that holds ``stream`` when a fresh proof says nothing of it still blocks.

    Matches only the lease digest in this conflict's detail, then runs the turn's own release proof
    when that turn's settlement recorded a children_unsettled hold. Live children do not block when
    ``prompt`` proves the claimant continues that turn (``lineage.handed_off_by``). A running turn, a child that
    still blocks, lost evidence, a stranded supervisor, or any unreadable state stays held. One attempt.
    Never raises.
    """
    match = _LEASE_DIGEST_RE.search(detail)
    if match is None:
        return False
    digest = match.group(1)
    try:
        from lu_machinery.dispatcher import worker

        matched = lineage.handed_off_by(prompt, stream, lease_digest=digest)
        adopted = matched is not None
        if matched is None:
            holders = store.list_tasks(match_record=lambda held: _record_matches_turn_lease(held, stream, digest))
            matched = next(iter(holders), None)
        elif launch is None:
            raise lineage.LineageRefusal("successor_launch_missing")
        if not isinstance(matched, dict) or matched.get("status") in store.ACTIVE:
            return False
        if not worker._children_hold_may_rerelease(matched):
            return False
        if worker._release_stream(matched, evidence_lost=False, adopted=adopted) is not True:
            return False
        if adopted and launch is not None:
            # Carry the exact holder through admission and any proven pre-launch refusal.
            launch["predecessor_lease_digest"] = digest
            launch["predecessor"] = matched
        return True
    except lineage.LineageRefusal as exc:
        print(f"dispatcher: the brief's Successor-of line adopts no children: {exc}", file=sys.stderr)
        return False
    except Exception:
        return False


# The schema and states Monitor's /api/epics/v1 projection names (epics_router.SCHEMA, _lease_payload; SessionState).
_REMOTE_LIFECYCLE_SCHEMA = "remote-epic-lifecycle.v1"
_LEASE_STATES = frozenset({"active", "released", "expired"})
_SESSION_STATES = frozenset({"open", "rolling", "closed", "expired"})


def _resolved_model(agent: str | None, model: str | None) -> str | None:
    if model or not agent:
        return model
    from lu_machinery.agent_runtime.telemetry import _default_model_for
    from lu_machinery.review.model_catalog import substitution_default_model

    return substitution_default_model(agent) or _default_model_for(agent)


def credit_period_refusal(agent, model, *, codex_account=None):
    """Import errors propagate; only the reader owns unknown-state policy."""
    from lu_machinery.fleet import credit_lane

    return credit_lane.dispatch_refusal(agent, _resolved_model(agent, model), codex_account=codex_account)


def check_credit(agent, model, codex_account=None):
    if refusal := credit_period_refusal(agent, model, codex_account=codex_account):
        raise Refused(f"❌ dispatch refused: {refusal}", 2)


def check_turn_child_cap(
    linkage: Mapping | None,
    *,
    thresholds=None,
    mode: str | None = None,
    review: bool = False,
) -> None:
    """Refuse a child dispatch when its orchestrator turn or T3 Code seat has no free live-child slots.

    A seat counts the live runs of its whole stream, so a fresh session or a change from a turn frees no slot.

    Verified read-only review dispatches (``review=True`` with ``mode`` read-only or omitted)
    use ``max_review_children_per_turn`` and refuse with :attr:`RefusalReason.TURN_REVIEW_CHILD_CAP`.
    Write-capable dispatches and non-review children always fail closed to ``max_children_per_turn``.
    """
    if not linkage or linkage.get("parent_stream") is None:
        return
    parent_id = linkage.get("parent_task_id")
    parent_nonce = linkage.get("parent_run_nonce")
    stream = linkage["parent_stream"] if seat_parent.KEY in linkage else None
    if stream is None and (not isinstance(parent_id, str) or not parent_id):
        return
    parent = f"turn {parent_id}" if stream is None else f"the seat of {stream}"
    is_review = bool(review) and (mode is None or mode == "read-only")
    try:
        limits = thresholds or legacy.load_thresholds()
        cap = limits.max_review_children_per_turn if is_review else limits.max_children_per_turn
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
            raise ValueError(f"invalid turn child cap {cap!r}")
        count = legacy.count_turn_children(
            tasks_dir(),
            parent_id or "",
            parent_nonce if isinstance(parent_nonce, str) else None,
            review=is_review,
            **({} if stream is None else {"stream": stream}),
        )
    except (AttributeError, OSError, ValueError) as exc:
        failure = f"orchestrator_child_cap_unknown: {exc}"
        clause, record = _refusal_admission_record(None, failure=failure)
        raise Refused(f"❌ {failure} ({clause})", 3, admission_record=record,
                      refusal_reason=RefusalReason.TURN_CHILD_CAP_UNKNOWN) from None
    if count >= cap:
        if is_review:
            failure = (
                f"orchestrator_review_child_cap_reached: {parent} has {count}/{cap} live review children "
                f"({legacy.ENV_MAX_REVIEW_CHILDREN_PER_TURN}={cap})"
            )
            refusal_reason = RefusalReason.TURN_REVIEW_CHILD_CAP
        else:
            failure = (
                f"orchestrator_child_cap_reached: {parent} has {count}/{cap} live children "
                f"({legacy.ENV_MAX_CHILDREN_PER_TURN}={cap})"
            )
            refusal_reason = RefusalReason.TURN_CHILD_CAP
        clause, record = _refusal_admission_record(None, failure=failure)
        raise Refused(f"❌ {failure} ({clause})", 3, admission_record=record,
                      refusal_reason=refusal_reason)


@contextlib.contextmanager
def _capacity_lock(placed: bool):
    """Lock order is dispatch, then slot pool. Slot claimants never take the first lock."""
    with legacy.admission_lock(tasks_dir()):
        if placed or legacy.skip_host_slots():
            yield None
            return
        try:
            if not admission_memory.managed(test_slots.pool_dir(), os.environ):
                yield None
                return
            pool = test_slots._open_pool(os.environ)
            deadline = time.monotonic() + legacy.DEFAULT_LOCK_TIMEOUT_S
            while True:
                with test_slots._pool_mutex(pool) as acquired:
                    if acquired:
                        yield pool
                        return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    legacy.server_full.lock_timeout()
                    raise legacy.AdmissionLockTimeout("test slot capacity lock busy")
                time.sleep(min(test_slots.POLL_S, remaining))
        except test_slots.SlotError as exc:
            raise legacy.AdmissionLockTimeout("test slot capacity lock unavailable") from exc


@contextlib.contextmanager
def test_slot_transition():
    """Release operator only. Keep both gates closed through attestation and first debit.

    The release must independently verify every entry point and quiesce callers
    outside dispatch. Neither an empty pool nor the canary hold proves that.
    """
    from lu_machinery.orchestration.release_pause import inspect_active_pauses

    with _capacity_lock(placed=False) as pool:
        if pool is None or not test_slots.enabled():
            raise RuntimeError("shared test pool required")
        size = test_slots.pool_size()
        directory = legacy.pool_headroom.default_pool_cgroup()
        tasks = tasks_dir()

        def verify_drain():
            pauses = inspect_active_pauses(tasks)
            if (len(pauses) != 1
                    or any(state.get("status") in legacy.ACTIVE_STATUSES and not legacy.is_placed(state)
                           for state in legacy.strict_task_inventory_in(tasks, include_archive=False))
                    or test_slots.locked_slots(pool, size)
                    or test_slots._scan(pool / "holders", reap=False)
                    or test_slots._scan(pool / "queue", reap=False)):
                raise RuntimeError("test slot transition needs a paused, drained host")
            return pauses[0]["pause_id"], admission_memory.admission_id(tasks / legacy.LOCK_FILE_NAME)

        pause_id, lock_id = verify_drain()
        with admission_memory.authority(pool, publish=True) as fd:
            os.ftruncate(fd, 0)
        challenge = b" ".join((admission_memory.drain_challenge(pool, directory, size), lock_id,
                               uuid.uuid4().hex.encode("ascii"))) + b"\n"
        yield challenge
        if verify_drain() != (pause_id, lock_id):
            raise RuntimeError("test slot transition lost its admission fence")
        sampled_ns = time.monotonic_ns()
        limits, _ = legacy.measured_class_reserves(legacy.load_thresholds(), tasks, now=datetime.now(UTC), transition=True)
        memory = legacy.probe_pool(0).memory
        if memory is None or limits.test_slot_mem_gib <= 0:
            raise RuntimeError("test slot transition needs live memory counters")
        admission_memory.publish(
            pool, directory, sampled_ns=sampled_ns, size=size, charge=math.ceil(limits.test_slot_mem_gib * 1024**3),
            workers=0, ceiling=memory.limit if memory.limit is not None else admission_memory.UNLIMITED,
            headroom=int(limits.write_admission_headroom_gib * 1024**3), expected=challenge,
        )


def _publish_capacity(pool: Path, decision: legacy.AdmissionDecision, sampled_ns: int, *, incoming: bool = True) -> None:
    """Pre-debit the incoming cold reserve before its hold becomes visible.

    A crash between writes leaves a conservative overcharge. Even a reader
    consumes capacity. Test claims always leave the full reader headroom.
    """
    memory = decision.pool.memory if decision.pool else None
    limits = decision.thresholds
    directory = legacy.pool_headroom.default_pool_cgroup()
    size = test_slots.pool_size()
    if admission_memory.current(pool, directory, size, admission_lock=tasks_dir() / legacy.LOCK_FILE_NAME) is None:
        if decision.slot_charge:
            raise legacy.AdmissionLockTimeout("test slot transition changed during admission")
        admission_memory.withdraw(pool)
        return
    if not decision.pool or memory is None or not limits or decision.slot_charge <= 0:
        raise legacy.AdmissionLockTimeout("shared test memory authority unavailable")
    admission_memory.publish(
        pool, directory, sampled_ns=sampled_ns, size=size,
        charge=decision.slot_charge, workers=decision.worker_budget + (decision.pool.reserve_bytes if incoming else 0),
        ceiling=memory.limit if memory.limit is not None else admission_memory.UNLIMITED,
        headroom=int(limits.write_admission_headroom_gib * 1024**3),
    )


def refresh_after_settlement(task_id: str, run_nonce: str, *, unused: bool = False, thresholds=None) -> None:
    """Recompute the debit after proven local settlement, outside any task lock.

    Never subtract the departed worker from an old snapshot. A concurrent
    launch may have already replaced it. A failed refresh stays conservative
    and must not interrupt durable settlement or stream release.
    """
    try:
        if not run_nonce or legacy.skip_host_slots() or not admission_memory.managed(test_slots.pool_dir(), os.environ):
            return
        with _capacity_lock(placed=False) as pool:
            if pool is None:
                return
            terminal = store.read(task_id, run_nonce, missing_ok=unused)
            if unused:
                if terminal is not None:
                    return
            elif (not terminal or terminal.get("task_id") != task_id or terminal.get("status") not in store.TERMINAL
                  or legacy.is_placed(terminal)):
                return
            sampled_ns = time.monotonic_ns()
            current = evaluate("read-only", sweep=False, thresholds=thresholds, disk_guard=False, record_shadow=False)
            _publish_capacity(pool, current, sampled_ns, incoming=False)
    except (OSError, ValueError, RuntimeError, test_slots.SlotError) as exc:
        print(f"dispatcher: test memory refresh unavailable ({type(exc).__name__})", file=sys.stderr)


@contextlib.contextmanager
def reserve(task_id, mode, decision, *, agent, disk_guard, force_reason=None, spec=None, orchestrator=None,
            linkage=None, launch=None, run_nonce=None, turn_ttl_s=None,
            placement_decision=None, peer_room=(0, frozenset()), review: bool = False, observation=None,
            gate=None, on_published=None, write_scope=None, keeps_line=False, priority_fields=None):
    """Publish a creation hold for either mode; release unused setup only when its tree is absent.

    An orchestrator turn (``orchestrator`` is its ``{"stream": ...}`` record field) first claims its stream's
    Monitor lease (claim_turn) with ``run_nonce``, minted by the caller and kept by the hold, the record and the
    scope, for ``turn_ttl_s`` seconds: outside the admission lock, as its CAS is the stream's exclusion, and before
    anything else is held. No ``--force-admission`` reason or reused task id overrides a refused claim. The hold
    keeps the lease envelope (TURN_LEASE_KEY). ``launch`` is the caller's own launch progress: it sets
    ``launch["record"] = True`` before it can publish a record naming the prompt file and ``launch["started"] =
    True`` before it starts a supervisor. Only a dispatch that ends before a supervisor start, and either before
    that record or with this run's unclaimed hold read back, releases the lease here. So does one whose launch was
    refused before any of its processes started (``launch["refused_before_start"]``) when this run's record reads
    back as that failed, pid-less launch holding this lease (C-6991). Otherwise only the turn's settlement does. ``linkage`` (the parent fields of a task dispatched from inside another run) is in the hold
    before anything spawns. ``gate`` (``queue.Submission.publishing``) is held, outermost, only while the hold is
    decided and published. ``keeps_line``: ordinary new work, which an account ahead of its even line does not take
    (``pool_pace.line``). ``on_published`` gets the hold right after that, before anything else can wait (#3320).
    """
    from lu_machinery.orchestration import task_record_store

    if task_record_store._is_dispatcher_sidecar(store.record_path(task_id)):
        raise ValueError("task_id_refused: task_id ends like a dispatcher sidecar file name")
    if orchestrator is not None and not (isinstance(run_nonce, str) and isinstance(turn_ttl_s, int)):
        raise ValueError("an orchestrator turn's hold needs its run nonce and lease TTL")
    hold = turn_lease = adopting = None
    yielded = False
    placed = placement_decision is not None and placement_decision.server != placement.MAIN
    meter, budget, budget_error = _meter_budget(spec, placed=placed, keeps_line=keeps_line)
    try:
        if orchestrator is not None:
            prompt = spec.prompt_file.read_bytes() if spec is not None else b""
            turn_lease = claim_turn(orchestrator["stream"], task_id, run_nonce, agent=agent, ttl_s=turn_ttl_s,
                                    prompt=prompt, launch=launch)
            if prompt.startswith(lineage._SUCCESSOR_LINE) and launch is not None:
                from lu_machinery.dispatcher import worker
                from lu_machinery.session_supervisor.remote import envelope_digest

                generation = turn_lease["lease"].get("generation")
                if not _positive(generation):
                    raise _lease_refused("successor_lease_generation_invalid")
                if prior := launch.get("predecessor"):
                    # A contender could have both claimed and released between our release and retry.
                    if generation != prior[TURN_LEASE_KEY]["lease"]["generation"] + 1:
                        raise _lease_refused("predecessor_not_last_holder")
                    adopting = prior
                else:
                    try:
                        prior = lineage.handed_off_by(prompt, orchestrator["stream"], retry_generation=generation)
                    except lineage.LineageRefusal as exc:
                        raise _lease_refused(f"invalid Successor-of first line ({exc})") from None
                    if prior and prior.get("turn_lease_disposition_reason") in ("adopted", f"adoption_aborted:{generation - 1}"):
                        launch["predecessor_lease_digest"] = envelope_digest(prior[TURN_LEASE_KEY]["lease"])
                        adopting = prior
                        worker._record_turn_lease_disposition(prior, "released", "adopted")
        refusal = None
        locked = None
        locked_eval = None
        try:
            with gate or contextlib.nullcontext(), _capacity_lock(placed) as capacity_pool:
                sampled_ns = time.monotonic_ns()
                is_review = bool(review) and mode == "read-only" and orchestrator is None
                check_turn_child_cap(
                    linkage,
                    thresholds=decision.thresholds if decision is not None else None,
                    mode=mode,
                    review=is_review,
                )
                resolved_agent = agent or (spec.agent if spec is not None else None)
                resolved_model = (
                    _resolved_model(resolved_agent, getattr(spec, "model", None)) if spec is not None else None
                )
                nonce = run_nonce or uuid.uuid4().hex
                # No sweep: it takes other runs' record locks, and a relayed start holds its writer's before this gate.
                current = evaluate(
                    mode, sweep=False, thresholds=decision.thresholds, disk_guard=disk_guard(),
                    meter=meter, budget=budget, budget_error=budget_error,
                    orchestrator=orchestrator is not None,
                    agent=resolved_agent,
                    model=resolved_model,
                    placed=placed,
                    keeps_line=keeps_line, trial_phase="locked", run_hash=observation_hash(task_id, nonce),
                )
                locked_eval = current
                if allows(current, force_reason):
                    taken = "task id already exists; choose a new task id"  # since dispatch looked
                    if store.read(task_id, missing_ok=True) is not None:
                        raise ValueError(taken)  # before its lock: that run may hold it and wait for this gate
                    if write_scope is not None and write_scope[2]:
                        from lu_machinery.dispatcher import checks

                        # The early scan can race another admission. Publish the claim with the
                        # hold under the same lock, before worktree preparation or peer launch.
                        repo, paths, _ = write_scope
                        if checks.owned_path_overlap(paths, task_id, repo)[0]:
                            raise ValueError("owned_path_overlap_refused: live writer acquired scope during admission")
                    # Two preflights can see the same last reserve. Recheck under the admission lock
                    # and publish the endpoint on the hold before the next start can count it.
                    credit_provider = None
                    if agent == "opencode" and spec is not None:
                        from lu_machinery.dispatcher.providers import opencode

                        if spec.provider in opencode.OPENAI_ENDPOINTS:
                            credit_provider = spec.provider
                            if reason := opencode.openai_credit_refusal(credit_provider, mode=mode):
                                raise ValueError(reason)
                        elif spec.provider in opencode.GEMINI_ENDPOINTS:
                            credit_provider = spec.provider
                            if reason := opencode.gemini_credit_refusal(credit_provider, mode=mode):
                                raise ValueError(reason)
                    if capacity_pool is not None:
                        _publish_capacity(capacity_pool, current, sampled_ns)
                    locked = current
                    owner = legacy.new_admission_hold(nonce)
                    hold = dict(schema_version=2, task_id=task_id, agent=agent, run_nonce=nonce, status="spawning", pid=None,
                                mode=mode, started_at=owner["admitted_at"], finished_at=None, admission_hold=owner,
                                **(linkage or {}))
                    if credit_provider is not None:
                        hold["provider"] = credit_provider
                    if priority_fields:
                        hold.update(priority_fields)
                    if write_scope is not None:
                        hold.update(repo=write_scope[0], owned_paths=write_scope[1])
                    if is_review:
                        hold[legacy.TURN_CHILD_SLOT_KEY] = legacy.TURN_CHILD_SLOT_REVIEW
                    if orchestrator is not None:
                        hold[legacy.ORCHESTRATOR_KEY] = orchestrator
                        hold[TURN_LEASE_KEY] = turn_lease
                    if spec is not None and meter is not None:
                        hold.update(model=spec.model, claude_account=spec.claude_account, codex_account=spec.codex_account)
                        if getattr(spec, "agy_account", None) is not None:
                            hold["agy_account"] = spec.agy_account
                    hold["admission"] = current.to_record(force_reason=force_reason)
                    if placement_decision is not None:
                        hold["placement"] = placement_decision.to_record()
                        if placement_decision.overridden is not None:  # main admitted it; the reason passed the peer's load
                            hold["admission"].update(
                                admitted=False, forced=True, limits_hit=[*current.limits_hit, "load"],
                                failures=[*current.failures, f"{placement_decision.server}: {placement_decision.overridden}"])
                    path = store.record_path(task_id)
                    with task_state_lock(path):
                        if store.read(task_id, missing_ok=True) is not None:
                            raise ValueError(taken)
                        # The peer checks and admission scan may have outlasted the plan.
                        placement.require_open(placement_decision.server if placed else placement.MAIN,
                                               placement.closed_servers())
                        if placed:
                            room, covered = peer_room
                            placement.reserve_slot(path.parent, placement_decision.server, room, task_id, nonce,
                                                   lambda: store._write(path, hold, exclusive=True), covered)
                        else:
                            store._write(path, hold, exclusive=True)
                else:
                    refusal = Refused(
                        f"❌ {current.refusal_line()}",
                        4 if current.disk_refused else 3,
                        admission_record=current.to_record(force_reason=force_reason),
                        refusal_reason=_capacity_refusal_reason(current) or RefusalReason.HOST_CAPACITY,
                    )
        except legacy.AdmissionLockTimeout as exc:
            failure = f"dispatch admission lock unavailable: {exc}; retry the dispatch"
            clause, record = _refusal_admission_record(None, failure=failure)
            raise Refused(f"❌ {failure} ({clause})", 3, admission_record=record,
                          refusal_reason=RefusalReason.ADMISSION_LOCK) from exc
        except (OSError, RuntimeError) as exc:
            failure = f"could not publish the admission hold for {task_id!r}: {exc}"
            clause, record = _refusal_admission_record(locked_eval, failure=failure)
            raise Refused(f"❌ {failure} ({clause})", 1, admission_record=record,
                          refusal_reason=RefusalReason.SLOT_RESERVATION) from exc
        if refusal is not None:
            raise refusal
        if (locked is not None and decision is not None
                and (locked.admitted, locked.meter_telemetry, locked.meter_effective_cap,
                     locked.thresholds.max_live_write_workers if locked.thresholds is not None else None)
                != (decision.admitted, decision.meter_telemetry, decision.meter_effective_cap,
                    decision.thresholds.max_live_write_workers if decision.thresholds is not None else None)):
            report(locked, force_reason=force_reason)
        if on_published is not None:
            on_published(hold)
        # The host slot is published. Never wait for Monitor or the ledger under the capacity lock.
        if spec is not None and hold is not None:
            pace = pace_decision(spec, hold, budget=budget, budget_error=budget_error, review=review,
                                 observation=observation)
            hold["admission"]["pacing"] = pace
            if pace["mode"] == "enforce" and not pace["admit"]:
                raise Refused(f"allowance pacing: {pace['reason']}; retry when the pool has room", 3,
                              admission_record=hold["admission"], refusal_reason=RefusalReason.SUBSCRIPTION_CAPACITY)
            # A crash during worktree creation must leave the same decision as the full record.
            with task_state_lock(path):
                current_hold = store.read(task_id, hold["run_nonce"])
                if not current_hold or current_hold.get("admission_hold") != hold["admission_hold"]:
                    raise Refused("allowance pacing: admission hold changed", 3)
                current_hold["admission"] = hold["admission"]
                store._write(path, current_hold)
        yielded = True
        yield hold
    finally:
        # Read before anything else here can fail: missing progress means a supervisor may have started.
        launch_started = launch is None or launch.get("started") is not False
        refused_unstarted = launch is not None and launch.get("refused_before_start") is True
        # Once the record may have been handed over (store.create), only reading it back as this run's unclaimed
        # hold proves that no record of the run names a prompt file or pid; a lost or damaged one is not proof.
        unclaimed = launch is not None and launch.get("record", False) is False
        try:
            if hold is not None:
                unused = _discard_unused_hold(task_id, hold, yielded=yielded)
                if unused and not placed:
                    refresh_after_settlement(task_id, hold["run_nonce"], unused=True, thresholds=decision.thresholds)
                unclaimed = unused or unclaimed
        finally:
            # A known pre-launch abort: this dispatch never started a supervisor and no record of the run can
            # start one. The hold's cleanup is independent: whatever it finds or raises, this still runs.
            if (turn_lease is not None
                    and ((not launch_started
                          and (unclaimed or _launch_failed_unstarted(
                              task_id, run_nonce, orchestrator["stream"], turn_lease,
                              reasons=_UNSTARTED_SETUP_REASONS)))
                         or (refused_unstarted
                             and _launch_failed_unstarted(task_id, run_nonce, orchestrator["stream"], turn_lease)))):
                if adopting is not None:
                    # While this generation is still fenced, preserve the proof for one retry of the same link.
                    worker._record_turn_lease_disposition(adopting, "released", f"adoption_aborted:{generation}")
                if reason := release_turn(turn_lease, stream=orchestrator["stream"], task_id=task_id, run_nonce=run_nonce):
                    print(f"dispatcher: {orchestrator['stream']} stays leased: {reason}", file=sys.stderr)


# The failure codes worker._record_failed_launch writes for a placement refusal (admission.spawn_supervisor)
# or a pre-spawn setup failure before admission.spawn_supervisor is entered.
_UNSTARTED_LAUNCH_REASONS = frozenset({"dispatch_fallback_refused", "dispatch_isolation_failed"})
_UNSTARTED_SETUP_REASONS = frozenset({"spawn_setup_failed"})


def _launch_failed_unstarted(
    task_id, run_nonce, stream, envelope, *, reasons=_UNSTARTED_LAUNCH_REASONS,
) -> bool:
    """True when this run's record reads back as its own launch that failed before any process started (C-6991).

    That record is this task's and run's, a turn on ``stream``, terminal ``failed``, names no pid or launch
    identity, holds exactly the claimed lease (same JSON types) and a failure code in ``reasons`` with its
    matching ``never_started_reason``, so no supervisor runs for it or can start from it. Anything else, a
    malformed or unreadable record included, is False and never raises.
    """
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.orchestration.dispatch_admission import NEVER_STARTED_LAUNCH_FIELDS, orchestrator_stream

    expected_refusal = str(StartRefusal.SETUP if reasons == _UNSTARTED_SETUP_REASONS else StartRefusal.PLACEMENT)
    try:
        with task_state_lock(store.record_path(task_id)):
            current = store.read(task_id, missing_ok=True)
        return bool(isinstance(current, dict) and same_typed(current.get("task_id"), task_id)
                    and same_typed(current.get("run_nonce"), run_nonce) and same_typed(current.get("status"), "failed")
                    and "pid" in current and all(current.get(field) is None for field in NEVER_STARTED_LAUNCH_FIELDS)
                    and orchestrator_stream(current) == stream
                    and same_typed(current.get(TURN_LEASE_KEY), envelope)
                    and isinstance(reason := current.get("returncode_reason"), str)
                    and reason in reasons
                    and same_typed(current.get("never_started_reason"), expected_refusal))
    except Exception:  # the proof's boundary: anything unreadable or unexpected is not proof
        return False


def _discard_unused_hold(task_id, hold, *, yielded):
    """True when this run's record reads back naming no pid and no prompt file: no supervisor can start for it.

    That record, if it is still the active creation hold, is removed when its tree does not exist; one whose
    status or tree path has the wrong type is kept. A record that is missing, unreadable, damaged (TaskRecordError is a ValueError),
    another run's or handed to the supervisor is False and left as it is.
    """
    from lu_machinery.dispatcher import pace_ledger

    path = store.record_path(task_id)
    run_nonce = hold["run_nonce"]
    # Before yield no worker can have started, even if publishing the
    # decision failed or the hold was replaced. Later require the exact hold.
    settled = yielded or pace_ledger.settle(path.parent, hold, unused=True)
    unclaimed = False
    with contextlib.suppress(OSError, ValueError), task_state_lock(path):
        current = store.read(task_id, missing_ok=True)
        if not isinstance(current, dict):
            return False
        status, tree = current.get("status"), current.get("worktree_path")
        unclaimed = (current.get("run_nonce") == run_nonce and "pid" in current and current["pid"] is None
                     and "prompt_file" not in current)  # store.create handed this record to the supervisor
        if unclaimed and yielded:
            settled = pace_ledger.settle(path.parent, hold, unused=True)
        if not settled:
            # Retain evidence for orphan recovery if the ledger write failed.
            return unclaimed
        if (unclaimed and isinstance(status, str) and status in store.ACTIVE
                and legacy.is_admission_hold_record(current) and (tree is None or isinstance(tree, str))):
            tree_absent = not tree
            if not tree_absent:
                try:
                    Path(tree).lstat()
                except FileNotFoundError:
                    tree_absent = True
            if tree_absent:
                path.unlink(missing_ok=True)
    return unclaimed

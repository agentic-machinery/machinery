"""One private, atomic reservation ledger in the dispatcher task store.

The lock covers reconciliation, both bucket updates and the nonce claim. Task reads
are atomic snapshots only. Never take a task lock here (terminal writers own it).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field

from lu_machinery.dispatcher import store
from lu_machinery.orchestration import dispatch_admission as admission
from lu_machinery.orchestration.dead_worker_state import worker_liveness
from lu_machinery.orchestration.task_family.storage import atomic_write_json

LEDGER = "allowance-pacing.v1"
# Expiry requests a liveness check. It is never proof a worker has stopped.
CHECK_AFTER_S = 300
HISTORY = 128
Amount = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class _State(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Bucket(_State):
    since: Amount
    at: Amount
    tokens: Amount
    rate: Amount
    reset: Amount
    target: Amount
    observed: Amount


class Run(_State):
    task: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    model: str
    kind: str
    start: Amount
    check_after: Amount
    cost: dict[str, Amount]
    children: int = Field(ge=0)
    charged: bool
    extra: dict[str, Amount] = Field(default_factory=dict)
    reconciled: list[str] = Field(default_factory=list)
    end: Amount | None = None
    tokens: int | None = Field(default=None, ge=0)


class Pool(_State):
    buckets: dict[str, Bucket]
    history: dict[str, list[tuple[Amount, Amount, Amount]]]
    runs: dict[str, Run]


class Ledger(_State):
    version: Literal[1]
    pools: dict[str, Pool]


def read(root: Path) -> Ledger:
    try:
        return Ledger.model_validate_json((root / LEDGER).read_bytes())
    except FileNotFoundError:
        return Ledger(version=1, pools={})


@contextmanager
def transaction(root: Path, pool: str, *, preview: bool = False) -> Iterator[Pool]:
    if preview:
        yield read(root).pools.get(pool, Pool(buckets={}, history={}, runs={}))
        return
    with FileLock(root / (LEDGER + ".lock"), timeout=2, mode=0o600):
        ledger = read(root)
        state = ledger.pools.setdefault(pool, Pool(buckets={}, history={}, runs={}))
        yield state
        atomic_write_json(root / LEDGER, ledger.model_dump(mode="json"))


def _finish(state: Pool, nonce: str, record: dict, now: float, *, unused: bool = False) -> None:
    from lu_machinery.api.pool_burn_attribution import usage_counts
    from lu_machinery.api.subscriptions import _moment

    run = state.runs.get(nonce)
    if run is None or run.task != record["task_id"] or run.end is not None:
        return
    stop = _moment(record.get("finished_at"))
    run.end = max(run.start, min(now, stop.timestamp() if stop else now))
    counts = usage_counts(record.get("usage"), record.get("agent", ""))
    run.tokens = counts.total if counts and counts.output is not None else None
    if record.get("pacing_retries"):
        # Provider usage on these records describes the final attempt only.
        run.tokens = None
    unused = unused or bool(record.get("never_started_reason")) or admission.is_unspawned_terminal_record(record)
    # Return unused child slots and pre-launch aborts exactly once. A completed
    # run's own debit stands until a meter observation covers the spend.
    for name, cost in run.cost.items():
        bucket = state.buckets.get(name)
        if run.charged and bucket and bucket.reset > now and bucket.at >= run.start and bucket.observed <= run.start:
            bucket.tokens += cost * (run.children + int(unused))
    run.children = 0
    if unused:
        del state.runs[nonce]


def settle(root: Path, record: dict, *, unused: bool = False) -> bool:
    """Called after durable terminal publication. A missed write is recovered on admission."""
    decision = (record.get("admission") or {}).get("pacing")
    if not isinstance(decision, dict) or not decision.get("tracked"):
        return True
    try:
        with transaction(root, decision["pool"]) as state:
            _finish(state, record["run_nonce"], record, datetime.now(UTC).timestamp(), unused=unused)
        return True
    except (OSError, ValueError, RuntimeError, OverflowError, TypeError, KeyError) as exc:
        # Never turn a delivered result into a failed one or log a private record.
        logging.getLogger(__name__).warning("pacing settlement deferred (%s)", type(exc).__name__)
        return False


def reconcile(state: Pool, root: Path, now: float) -> None:
    """Retain live and uncertain claims. Heal exact terminal records and proven local deaths."""
    for nonce, run in list(state.runs.items()):
        if run.end is not None or run.check_after > now:
            continue
        try:
            record = store.read(run.task, missing_ok=True, tasks_root=root)
            if record is None or record.get("run_nonce") != nonce:
                record = store._wait_history(run.task, nonce, root=root)
        except store.TaskRecordError:
            record = None
        if record is None or record.get("task_id") != run.task:
            # A missing snapshot does not prove death. Preserve the outstanding bound.
            run.check_after = now + CHECK_AFTER_S
        elif record.get("status") in store.TERMINAL:
            _finish(state, nonce, record, now)
        elif admission.is_orphaned_admission_hold(record):
            _finish(state, nonce, record, now, unused=True)
        elif not record.get("placement") and worker_liveness(record) is False:
            _finish(state, nonce, record, now)
        else:
            run.check_after = now + CHECK_AFTER_S
    # Retain all live claims plus the last history horizon. Without a fresh
    # sample, settled charges must still count against that old reading.
    cutoff = max(now - 31 * 86400, min((points[0][0] for points in state.history.values() if points), default=0.0))
    state.runs = {key: run for key, run in state.runs.items() if run.end is None or run.end >= cutoff}

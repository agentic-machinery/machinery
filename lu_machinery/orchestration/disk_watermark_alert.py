"""Change-only disk watermark alerts for each host, routed to the active hygiene owner (#10871, #3080, #3198).

The scheduled worktree cleanup calls :func:`check_and_alert` after its sweep
with the disk usage of the local filesystem holding ``.worktrees/``, and also
evaluates every other monitored host filesystem when fleet telemetry is
available. The first reading at or above the pre-80% warning level
(:data:`NOTICE_USED_PERCENT`, default 75% from ``admission_limits.json``) warns
the active hygiene owner on the ``cto`` Fleet Comms channel (falling back to
``claude-cto`` when no hygiene owner holds an active lease). The first reading
at or above ``DISPATCH_DISK_REAP_USED_PERCENT`` (default 85%) alerts both the
active hygiene owner and ``claude-cto`` so high-water protections and CTO
visibility are preserved. Each report identifies the largest measured grower;
missing, stale, or incomplete census data never stops the alert and is never
reported as zero growth.
"""

from __future__ import annotations

import hashlib
import http.client
import math
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from lu_machinery import config, state_paths
from lu_machinery.api.occupancy_sanitize import opaque_host_id
from lu_machinery.common import json_depth
from lu_machinery.fleet_comms.authority import RECIPIENT_NOT_REGISTERED_REASON, RECIPIENT_SETTLED_REASON
from lu_machinery.hygiene import disk_census
from lu_machinery.orchestration import backup_failure_alert as alerts
from lu_machinery.orchestration import deleted_files
from lu_machinery.orchestration import dispatch_admission as admission

# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Its dotted parts
# are also its directories in checkout-relative paths.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"

STATE_NAME = "disk-watermark-alert.json"
GROWTH_NAME = "disk-growth.json"
NOTICE_USED_PERCENT = config.DISPATCH_DISK_ALERT_USED_PERCENT
_MAX_NOTICE_USED_PERCENT = 80.0
# Fleet's Technical debt and hygiene row is anchored to this issue-stream lane.
HYGIENE_STREAM_NAME = "infra-harness"
HYGIENE_STREAM_ANCHOR = "epic:6943"
_NOTICE, _ABOVE = "notice", "above"
_RANK = {_NOTICE: 1, _ABOVE: 2}
_GROWTH_WINDOW_S = 86400
# The census runs hourly; three missed runs make its figures stale, as on the ops dashboard.
_CENSUS_STALE_S = 3 * 3600
_CENSUS_FUTURE_SKEW_S = 300  # not-a-parameter: clock-skew guard on census timestamp
_GROWTH_LISTED = 3
_GIB = 1024**3
_FLEET_CENSUS_QUERY = '{__name__=~"lu_disk_census_.+"}'
_FLEET_ROOT_FS_QUERY = (
    '{__name__=~"node_filesystem_size_bytes|node_filesystem_avail_bytes",job=~"node|node_remote",mountpoint="/"}'
)
_RECIPIENT_REFUSED_TOKENS = (RECIPIENT_SETTLED_REASON, RECIPIENT_NOT_REGISTERED_REASON)

RecipientPublisher = Callable[[str, str, tuple[str, ...]], None]


class _RecipientRefusedError(alerts.AlertError):
    """Fleet Comms refused an unreadable recipient before committing any message."""


@dataclass(frozen=True)
class OwnerRoute:
    """Resolved alert owner for hygiene warnings."""

    recipient: str
    active_hygiene_owner: bool
    stream_id: str | None = None
    reason: str = "fallback_cto"


@dataclass(frozen=True)
class HostDiskSample:
    """One host filesystem's disk probe and optional census snapshot."""

    host: str
    filesystem: str
    probe: admission.DiskProbe
    census_at: float | None = None
    category_bytes: Mapping[str, float] | None = None
    expected_categories: tuple[str, ...] = ()
    category_paths: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    census_complete: bool | None = None
    census_incomplete_reason: str | None = None
    unmeasured_bytes: float | None = None
    census_error: str | None = None


@dataclass(frozen=True)
class _PromCensusData:
    at: float
    sizes: dict[str, float]
    incomplete_categories: dict[str, set[str]]
    fs_complete: dict[str, tuple[bool, str | None]]
    fs_unmeasured: dict[str, float]


def _notice_threshold(limits: admission.Thresholds) -> float:
    configured = limits.disk_alert_used_percent
    if (
        isinstance(configured, int | float)
        and not isinstance(configured, bool)
        and math.isfinite(configured)
        and 0.0 < configured < _MAX_NOTICE_USED_PERCENT
    ):
        return float(configured)
    return NOTICE_USED_PERCENT


def _hygiene_stream_roots() -> tuple[str, ...]:
    try:
        from lu_machinery.orchestration.issue_stream_audit import load_registry

        epics = load_registry().get(HYGIENE_STREAM_NAME) or ()
        roots = tuple(f"epic:{epic}" for epic in epics if isinstance(epic, int) and epic > 0)
        if roots:
            return roots
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass
    return (HYGIENE_STREAM_ANCHOR,)


def _parse_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def resolve_hygiene_owner(
    project_root: Path,
    *,
    session_streams_db: Path | None = None,
    tasks_dir: Path | None = None,
    now: datetime | None = None,
) -> OwnerRoute:
    """Resolve the active hygiene owner from live session-stream leases, falling back to ``claude-cto``."""
    from lu_machinery.dispatcher import store as task_store
    from lu_machinery.fleet_comms.authority import _registered_recipients
    from lu_machinery.session_streams.db import DEFAULT_RELATIVE_DATABASE, SessionStreamDatabase
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS, SessionStreamStore

    def fallback(reason: str, stream_id: str | None = None) -> OwnerRoute:
        return OwnerRoute(alerts.RECIPIENT, active_hygiene_owner=False, stream_id=stream_id, reason=reason)

    db_path = session_streams_db if session_streams_db is not None else (project_root / DEFAULT_RELATIVE_DATABASE)
    resolved_tasks_dir = tasks_dir if tasks_dir is not None else state_paths.tasks_dir(project_root)
    current_time = now or datetime.now(UTC)
    if not db_path.is_file():
        return fallback("session_streams_unavailable")
    try:
        leases = SessionStreamStore(SessionStreamDatabase(db_path)).list_remote_projections()
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return fallback("session_streams_unreadable")

    roots = set(_hygiene_stream_roots())
    active = [
        lease
        for lease in leases
        if isinstance(lease, dict)
        and isinstance(sid := lease.get("stream_id"), str)
        and sid in roots
        and lease.get("state") == "active"
        and (exp := _parse_utc(lease.get("expires_at"))) is not None
        and exp > current_time
    ]
    if not active:
        return fallback("no_active_hygiene_lease")

    best = max(active, key=lambda row: (str(row.get("heartbeat_at") or ""), str(row.get("expires_at") or "")))
    stream_id = str(best["stream_id"])
    if best.get("holder_harness") == TURN_HOLDER_HARNESS:
        task_id, run_nonce = best.get("holder_task_id"), best.get("holder_instance_id")
        if not (isinstance(task_id, str) and task_id.strip() and isinstance(run_nonce, str) and run_nonce.strip()):
            return fallback("hygiene_turn_invalid", stream_id)
        try:
            record = task_store.read(task_id, run_nonce, missing_ok=True, tasks_root=resolved_tasks_dir)
        except (OSError, ValueError):
            return fallback("hygiene_turn_unreadable", stream_id)
        if (
            isinstance(record, dict)
            and record.get("task_id") == task_id
            and record.get("run_nonce") == run_nonce
            and isinstance(status := record.get("status"), str)
            and status in task_store.ACTIVE
            and not record.get("settling_at")
            and record.get("liveness") != "dead"
            and admission.orchestrator_stream(record) == stream_id
        ):
            return OwnerRoute(task_id, active_hygiene_owner=True, stream_id=stream_id, reason="active_hygiene_turn")
        return fallback("hygiene_turn_inactive", stream_id)

    holder = str(best.get("holder_agent") or "").strip()
    if not holder:
        return fallback("hygiene_holder_missing", stream_id)
    try:
        registered = _registered_recipients()
    except (OSError, ValueError, RuntimeError):
        return fallback("recipient_roster_unreadable", stream_id)
    # Legacy leases can carry a bare provider. The registered seat suffix is infra.
    for candidate in (holder, f"{holder}-infra"):
        if candidate in registered:
            return OwnerRoute(candidate, active_hygiene_owner=True, stream_id=stream_id, reason="active_hygiene_seat")
    return fallback("hygiene_holder_unregistered", stream_id)


def _target_recipients(level: str, owner: OwnerRoute) -> tuple[str, ...]:
    if level == _ABOVE:
        return tuple(dict.fromkeys((owner.recipient, alerts.RECIPIENT)))
    return (owner.recipient,)


def fleet_comms_publisher(project_root: Path) -> RecipientPublisher:
    """Publish to explicit recipients on the ``cto`` channel and verify every bound delivery."""

    def run_json(arguments: list[str], message: str | None = None) -> dict[str, Any]:
        command = [sys.executable, "-I", "-m", "lu_machinery.fleet_comms", *arguments]
        # Fixed interpreter, -I and module argv list; message body travels on stdin, no shell runs.
        try:
            result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                command,
                input=message,
                cwd=project_root,
                capture_output=True,
                text=True,
                check=False,
                timeout=120,  # not-a-parameter: bounded CLI timeout matching backup_failure_alert
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise alerts.AlertError("fleet_comms delivery could not run") from error
        if result.returncode != 0:
            if (
                arguments[:2] == ["channel", "publish"]
                and result.returncode == 3
                and alerts.last_nonempty_stderr_line(result.stderr) == alerts.IDEMPOTENCY_CONFLICT_CODE
            ):
                raise alerts.IdempotencyConflictError(f"fleet_comms delivery exited {result.returncode}")
            if any(token in (result.stderr or "") for token in _RECIPIENT_REFUSED_TOKENS):
                raise _RecipientRefusedError("fleet_comms refused alert recipient")
            raise alerts.AlertError(f"fleet_comms delivery exited {result.returncode}")
        try:
            receipt = json_depth.loads(
                result.stdout,
                max_depth=512,  # not-a-parameter: JSON nesting guard matching backup_failure_alert
            )
        except ValueError as error:
            raise alerts.AlertError("fleet_comms delivery returned malformed JSON") from error
        if not isinstance(receipt, dict):
            raise alerts.AlertError("fleet_comms delivery returned an invalid receipt")
        return receipt

    def publish(message: str, idempotency_key: str, recipients: tuple[str, ...]) -> None:
        expected = tuple(dict.fromkeys(r.strip() for r in recipients if isinstance(r, str) and r.strip()))
        if not expected:
            raise alerts.AlertError("fleet_comms delivery requires at least one recipient")
        if expected == (alerts.RECIPIENT,):
            alerts.fleet_comms_publisher(project_root)(message, idempotency_key)
            return
        recipient_args = [arg for target in expected for arg in ("--recipient", target)]
        receipt = run_json(
            [
                "channel", "publish", alerts.CHANNEL, "-", "--sender", alerts.SENDER, "--kind", alerts.KIND,
                *recipient_args, "--correlation-id", idempotency_key, "--idempotency-key", idempotency_key,
            ],
            message,
        )
        message_id, deliveries, receipt_recipient = (
            receipt.get("message_id"), receipt.get("delivery_ids"), receipt.get("recipient")
        )
        if (
            not isinstance(message_id, str) or not message_id.strip()
            or receipt.get("sender") != alerts.SENDER or receipt.get("kind") != alerts.KIND
            or receipt.get("correlation_id") != idempotency_key
            or receipt.get("content_sha256") != hashlib.sha256(message.encode("utf-8")).hexdigest()
            or (len(expected) > 1 and receipt_recipient is not None)
            or (len(expected) == 1 and (not isinstance(receipt_recipient, str) or not receipt_recipient.strip()))
            or not isinstance(deliveries, list) or len(deliveries) != len(expected)
            or any(not isinstance(item, str) or not item.strip() for item in deliveries)
            or len(set(deliveries)) != len(deliveries)
        ):
            raise alerts.AlertError("fleet_comms publication has no bound intended-recipient delivery")
        delivered_to: set[str] = set()
        for delivery_id in deliveries:
            delivery = run_json(["deliveries", "status", delivery_id])
            recipient_name = delivery.get("recipient")
            if (
                delivery.get("delivery_id") != delivery_id or delivery.get("message_id") != message_id
                or not isinstance(recipient_name, str) or not recipient_name.strip()
            ):
                raise alerts.AlertError("fleet_comms delivery is not bound to the publication and intended recipient")
            delivered_to.add(recipient_name)
        expected_set = set(expected)
        if delivered_to != expected_set and (
            (alerts.RECIPIENT in expected_set and alerts.RECIPIENT not in delivered_to)
            or len(delivered_to) != len(expected_set)
            or (len(expected) == 1 and delivered_to != {receipt_recipient})
        ):
            raise alerts.AlertError("fleet_comms delivery is not bound to the publication and intended recipient")

    return publish


def _valid_byte_value(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    if isinstance(value, int):
        return 0 <= value < 2**63
    return math.isfinite(value) and 0 <= value < 2**63


def _read_census_prom(prom_out: Path) -> _PromCensusData:
    """Parse local census textfile metrics, ignoring incomplete or malformed category figures."""
    from prometheus_client.parser import text_string_to_metric_families

    at = 0.0
    raw_sizes: dict[str, float] = {}
    cat_complete: dict[str, float] = {}
    fs_complete: dict[str, tuple[bool, str | None]] = {}
    fs_unmeasured: dict[str, float] = {}
    for family in text_string_to_metric_families(prom_out.read_text(encoding="utf-8")):
        for sample in family.samples:
            val = sample.value
            if sample.name == "lu_disk_census_last_run_timestamp_seconds" and _valid_byte_value(val):
                at = float(val)
            elif sample.name == "lu_disk_census_category_bytes" and _valid_byte_value(val):
                raw_sizes[f"{sample.labels['filesystem']}/{sample.labels['category']}"] = float(val)
            elif sample.name == "lu_disk_census_category_complete":
                cat_complete[f"{sample.labels['filesystem']}/{sample.labels['category']}"] = float(val)
            elif sample.name == "lu_disk_census_filesystem_complete":
                fs = sample.labels["filesystem"]
                fs_complete[fs] = (val == 1.0, None if val == 1.0 else (sample.labels.get("reason") or "incomplete"))
            elif (
                sample.name == "lu_disk_census_filesystem_unmeasured_bytes"
                and isinstance(val, int | float)
                and not isinstance(val, bool)
                and math.isfinite(val)
            ):
                fs_unmeasured[sample.labels["filesystem"]] = float(val)
    sizes = {key: value for key, value in raw_sizes.items() if cat_complete.get(key, 1.0) == 1.0}
    incomplete_categories: dict[str, set[str]] = {}
    for key, flag in cat_complete.items():
        if flag != 1.0:
            fs, _, cat = key.partition("/")
            incomplete_categories.setdefault(fs, set()).add(cat)
    if not at or (not sizes and not fs_complete and not cat_complete):
        raise ValueError("census textfile holds no run")
    return _PromCensusData(at, sizes, incomplete_categories, fs_complete, fs_unmeasured)


def _on_worktrees_disk(settings: disk_census.Settings) -> set[str]:
    """Census names of the filesystem the alert is about; growth on another disk did not fill this one."""
    device = os.stat(admission.worktrees_disk_path()).st_dev
    names = set()
    for filesystem in settings.filesystems:
        try:
            if os.stat(filesystem.path).st_dev == device:
                names.add(filesystem.name)
        except OSError:  # an unmounted disk is not this one
            continue
    return names


def _local_host_id(settings: disk_census.Settings | None) -> str | None:
    if settings is not None and opaque_host_id(settings.server):
        return settings.server
    try:
        from lu_machinery import host_context

        host_id = host_context.load_host_id()
        if isinstance(host_id, str) and opaque_host_id(host_id):
            return host_id
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _shown(paths: tuple[str, ...]) -> str:
    home = str(Path.home())
    names = [f"~{path.removeprefix(home)}" if path.startswith(f"{home}/") else path for path in paths[:_GROWTH_LISTED]]
    more = len(paths) - len(names)
    return ", ".join(names) + (f" and {more} more" if more else "")


def _valid_sample(row: Any) -> bool:
    """A damaged row is dropped, so the history recovers with the next census."""
    if not isinstance(row, dict) or not isinstance(row.get("bytes"), dict) or not _valid_byte_value(row.get("at")):
        return False
    return all(isinstance(k, str) and _valid_byte_value(v) for k, v in row["bytes"].items())


def _format_growth_from_history(
    growth_path: Path,
    *,
    at: float,
    sizes: Mapping[str, float],
    selected_keys: list[str],
    expected_keys: list[str],
    directories: Mapping[str, tuple[str, ...]],
    remainders: Mapping[str, float], status: Mapping[str, tuple[bool, str | None]],
    incomplete_reasons: Sequence[tuple[str, float | None]] = (),
    now_epoch: float | None = None,
) -> str:
    age = (time.time() if now_epoch is None else now_epoch) - at
    if age > _CENSUS_STALE_S:
        return f"Largest growth: unknown, the last disk census is {age / 3600:.0f} h old."
    if age < -_CENSUS_FUTURE_SKEW_S:
        return "Largest growth: unknown, the disk census timestamp is invalid."

    history: Any = alerts.read_state(growth_path)
    samples = history.get("samples")
    kept = [
        row for row in (samples if isinstance(samples, list) else [])
        if _valid_sample(row) and at - _GROWTH_WINDOW_S <= row["at"] < at
    ]
    # Carry the last complete figure over partial runs, including signed remainders.
    prior = reversed(samples) if isinstance(samples, list) else ()
    previous: object = next((row.get("complete", {}) for row in prior if _valid_sample(row) and row["at"] < at), {})
    baseline = {
        key: pair for key, pair in previous.items()
        if isinstance(pair, list) and len(pair) == 2 and _valid_byte_value(pair[0]) and pair[0] < at
        and isinstance(pair[1], int | float) and not isinstance(pair[1], bool) and abs(pair[1]) < 2**63
    } if isinstance(previous, dict) else {}
    latest, gaps = dict(baseline), {}
    for fs, val in remainders.items():
        key = f"{fs}/unmeasured space"
        complete, reason = status.get(fs, (False, None))
        expected_keys.append(key)
        if complete or reason in (disk_census.REASON_UNMEASURED, disk_census.REASON_OVERCOUNT):
            # A complete census below zero counts shared copies more than once: nothing is unmeasured.
            gaps[key] = max(0.0, val) if complete else val
            if complete:
                latest[key] = [at, gaps[key]]
    alerts.write_state(growth_path, {"samples": [*kept, {"at": at, "bytes": dict(sizes), "complete": latest}]})
    sizes, selected_keys = {**sizes, **gaps}, [*selected_keys, *gaps]
    reasons_text = ", ".join(dict.fromkeys(reason for reason, _ in incomplete_reasons))
    if not selected_keys:
        suffix = f" (census incomplete: {reasons_text})" if reasons_text else ""
        return f"Largest growth: unknown, the disk census has no figures for this filesystem{suffix}."
    # A census leaves out a category it could not finish, so each one has its own oldest figure.
    oldest = {name: (row["at"], size) for row in reversed(kept) for name, size in row["bytes"].items()}
    oldest.update(baseline)
    grown = sorted(((sizes[name] - oldest[name][1], name) for name in selected_keys if name in oldest), reverse=True)
    if not grown:
        suffix = f" (census incomplete: {reasons_text})" if reasons_text else ""
        return f"Largest growth: unknown until a second census run{suffix}."

    compared = {name for _, name in grown}
    missing = list(dict.fromkeys(name.partition("/")[2] for name in expected_keys if name not in compared))
    positive = [(delta, name) for delta, name in grown if delta > 0]
    rows = [
        f"- {name.partition('/')[2]} +{delta / _GIB:.1f} GiB in {(at - oldest[name][0]) / 3600:.0f} h, now {sizes[name] / _GIB:.1f} GiB"
        + (f" ({_shown(directories[name])})" if directories.get(name) else "")
        for delta, name in positive[:_GROWTH_LISTED]
    ]
    if missing:
        rows.append(f"- unknown for {', '.join(missing)}: no two complete census figures")
    for reason, unmeasured in incomplete_reasons:
        extra = f", unmeasured {unmeasured / _GIB:.1f} GiB" if unmeasured is not None and abs(unmeasured) > 0 else ""
        rows.append(f"- census incomplete ({reason}{extra})")

    lines: list[str] = []
    if positive:
        top_delta, top_name = positive[0]
        top_paths = f", {_shown(directories[top_name])}" if directories.get(top_name) else ""
        caveat = "; census incomplete" if (missing or incomplete_reasons) else ""
        label = "Largest growth" if top_name in gaps else "Largest measured grower"
        lines.append(
            f"{label}: {top_name.partition('/')[2]} (+{top_delta / _GIB:.1f} GiB in "
            f"{(at - oldest[top_name][0]) / 3600:.0f} h, now {sizes[top_name] / _GIB:.1f} GiB{top_paths}){caveat}."
        )
    lines.append("Largest growth since the last complete census and in the last day:" if gaps else "Largest growth in the last day:")
    lines.extend(rows or ["- none"])
    return "\n".join(lines)


def growth_report(state_dir: Path) -> str:
    """Keep this census run's figures for a day and name the categories that grew most since their oldest one."""
    try:
        settings = disk_census.load_settings(disk_census.default_settings_path())
        parsed = _read_census_prom(Path(settings.prom_out))
        measured = _on_worktrees_disk(settings)
        here = [name for name in parsed.sizes if name.partition("/")[0] in measured]
        directories = {f"{fs.name}/{c.name}": c.paths for fs in settings.filesystems for c in fs.categories}
        expected = [name for name in directories if name.partition("/")[0] in measured]
        for fs_name in sorted(measured):
            for cat in (*sorted(parsed.incomplete_categories.get(fs_name, ())), disk_census.UNCLASSIFIED):
                if (key := f"{fs_name}/{cat}") not in expected:
                    expected.append(key)
        incomplete_reasons = [
            (status[1] or "incomplete", parsed.fs_unmeasured.get(fs_name))
            for fs_name in sorted(measured)
            if (status := parsed.fs_complete.get(fs_name)) is not None and not status[0]
        ]
        return _format_growth_from_history(
            state_dir / GROWTH_NAME, at=parsed.at, sizes=parsed.sizes, selected_keys=here,
            remainders={fs: parsed.fs_unmeasured[fs] for fs in measured if fs in parsed.fs_unmeasured},
            status=parsed.fs_complete,
            expected_keys=expected, directories=directories, incomplete_reasons=incomplete_reasons,
        )
    except (disk_census.SettingsError, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return f"Largest growth: unknown, the disk census could not be read ({type(error).__name__})."


def _sample_growth_report(state_dir: Path, sample: HostDiskSample, *, now_epoch: float | None = None) -> str:
    if sample.census_error:
        return f"Largest growth: unknown, the disk census is unavailable ({sample.census_error})."
    if sample.census_at is None or sample.category_bytes is None:
        return "Largest growth: unknown, the disk census is missing for this host."
    try:
        fs = sample.filesystem
        sizes = {f"{fs}/{cat}": float(val) for cat, val in sample.category_bytes.items() if isinstance(cat, str) and _valid_byte_value(val)}
        expected = list(dict.fromkeys([*(f"{fs}/{cat}" for cat in sample.expected_categories), f"{fs}/{disk_census.UNCLASSIFIED}"]))
        directories = {f"{fs}/{cat}": tuple(paths) for cat, paths in sample.category_paths.items()}
        incomplete = [(sample.census_incomplete_reason or "incomplete", sample.unmeasured_bytes)] if sample.census_complete is False else []
        return _format_growth_from_history(
            state_dir / _host_growth_name(sample.host, fs), at=sample.census_at, sizes=sizes,
            remainders={fs: sample.unmeasured_bytes} if sample.unmeasured_bytes is not None else {},
            status={fs: (bool(sample.census_complete), sample.census_incomplete_reason)},
            selected_keys=list(sizes), expected_keys=expected, directories=directories,
            incomplete_reasons=incomplete, now_epoch=now_epoch,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return f"Largest growth: unknown, the disk census could not be read ({type(error).__name__})."


def _safe_target_part(value: str, *, host: bool) -> str:
    if not (opaque_host_id(value) if host else bool(disk_census.NAME_PATTERN.fullmatch(value))):
        raise ValueError(f"invalid {'host' if host else 'filesystem'} identifier for disk watermark state")
    return value


def _host_state_name(host: str, filesystem: str) -> str:
    return f"disk-watermark-alert.{_safe_target_part(host, host=True)}.{_safe_target_part(filesystem, host=False)}.json"


def _host_growth_name(host: str, filesystem: str) -> str:
    return f"disk-growth.{_safe_target_part(host, host=True)}.{_safe_target_part(filesystem, host=False)}.json"


def _level(used: float, limits: admission.Thresholds) -> str | None:
    if used >= limits.disk_reap_used_percent:
        return _ABOVE
    return _NOTICE if used >= _notice_threshold(limits) else None


def alert_message(
    probe: admission.DiskProbe,
    limits: admission.Thresholds,
    now: str,
    level: str,
    growth: str,
    *,
    host: str | None = None,
    filesystem: str | None = None,
    owner: OwnerRoute | None = None,
    recipients: tuple[str, ...] | None = None,
) -> str:
    notice_pct = _notice_threshold(limits)
    subject = f"{probe.text()} on the .worktrees filesystem" if filesystem is None else f"host {host} ({filesystem} filesystem): {probe.text()}"
    meta = [
        *([f"Host: {host}"] if host is not None else []),
        *([f"Filesystem: {filesystem}"] if filesystem is not None else []),
        *([f"Owner: {owner.recipient if owner.active_hygiene_owner else f'{owner.recipient} (fallback: {owner.reason})'}"] if owner is not None else []),
        *([f"Routed to: {', '.join(recipients)}"] if recipients else []),
    ]
    meta_line = (" | ".join(meta) + "\n") if meta else ""
    if level == _NOTICE:
        return (
            f"[{alerts.SENDER}] {subject} at {now}, WARNING: at or above the notice level of "
            f"{notice_pct:g}% (before 80%) after the scheduled worktree cleanup. Next alert at "
            f"{limits.disk_reap_used_percent:g}%; new write dispatches are refused at "
            f"{limits.disk_refuse_used_percent:g}%.\n{meta_line}{growth}\n"
            f"Change-only: no further notice until usage falls below {notice_pct:g}% and crosses again.\n"
        )
    return (
        f"[{alerts.SENDER}] {subject} at {now}, ALERT: still at or above the reap "
        f"watermark of {limits.disk_reap_used_percent:g}% after the scheduled worktree cleanup. New write "
        f"dispatches are refused at {limits.disk_refuse_used_percent:g}%.\n{meta_line}{growth}\n"
        f"Act: remove settled dispatch worktrees with `python -m {_PACKAGE}.worktree_claims remove` and clear other disk use.\n"
        f"Change-only: no further alert until usage falls below {limits.disk_reap_used_percent:g}% and crosses again.\n"
    )


def _pending_recipients(pending: Mapping[str, Any]) -> tuple[str, ...]:
    raw = pending.get("recipients")
    if raw is None:
        return (alerts.RECIPIENT,)
    if not isinstance(raw, list) or not raw or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise alerts.AlertError("pending alert is invalid; driver reconciliation required")
    return tuple(dict.fromkeys(item.strip() for item in raw))


def _commit_pending_state(path: Path, pending_path: Path, state: dict[str, Any] | None) -> None:
    if state is None:
        alerts.clear_state(path)
    else:
        alerts.write_state(path, state)
    alerts.clear_state(pending_path)


def _finish_pending(path: Path, publish: RecipientPublisher) -> None:
    """Replay the frozen payload and recipients through Fleet idempotency under ``state_lock``."""
    pending_path = path.with_name(path.name + ".pending")
    try:
        pending = json_depth.loads(
            pending_path.read_text(encoding="utf-8"),
            max_depth=512,  # not-a-parameter: JSON nesting guard matching backup_failure_alert
        )
    except FileNotFoundError:
        return
    except ValueError as error:
        raise alerts.AlertError("pending alert is invalid; driver reconciliation required") from error
    if (
        not isinstance(pending, dict) or not isinstance(pending.get("message"), str)
        or not isinstance(pending.get("key"), str) or not pending["key"]
        or "state" not in pending or (pending["state"] is not None and not isinstance(pending["state"], dict))
    ):
        raise alerts.AlertError("pending alert is invalid; driver reconciliation required")
    recipients = _pending_recipients(pending)
    alerts._sync_directory(path.parent)
    try:
        publish(pending["message"], pending["key"], recipients)
    except _RecipientRefusedError:
        if recipients == (alerts.RECIPIENT,):
            raise
        # Authority checks idempotency before recipient standing, so refusal proves nothing committed.
        fallback_key = f"lu-disk-watermark:{uuid4().hex}"
        fallback_msg = (
            pending["message"].rstrip("\n")
            + f"\nFallback delivery: original recipient(s) {', '.join(recipients)} unavailable; routed to {alerts.RECIPIENT}.\n"
        )
        next_state = {**pending["state"], "recipients": [alerts.RECIPIENT]} if isinstance(pending["state"], dict) else pending["state"]
        alerts.write_state(
            pending_path, {"message": fallback_msg, "key": fallback_key, "state": next_state, "recipients": [alerts.RECIPIENT]}
        )
        alerts._sync_directory(path.parent)
        publish(fallback_msg, fallback_key, (alerts.RECIPIENT,))
        _commit_pending_state(path, pending_path, next_state)
        return
    _commit_pending_state(path, pending_path, pending["state"])


def _publish_transition(
    path: Path, publish: RecipientPublisher, message: str, key: str, state: dict[str, Any] | None, recipients: tuple[str, ...],
) -> tuple[str, ...]:
    alerts.write_state(
        path.with_name(path.name + ".pending"),
        {"message": message, "key": key, "state": state, "recipients": list(recipients)},
    )
    _finish_pending(path, publish)
    recorded = alerts.read_state(path).get("recipients")
    return tuple(recorded) if isinstance(recorded, list) and all(isinstance(r, str) for r in recorded) else recipients


def _prom_item(item: object) -> tuple[dict[str, Any], float] | None:
    if not isinstance(item, dict):
        return None
    metric, value = item.get("metric"), item.get("value")
    if not isinstance(metric, dict) or not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], str):
        return None
    try:
        num = float(value[1])
    except ValueError:
        return None
    return (metric, num) if math.isfinite(num) else None


def _local_root_is_worktrees() -> bool:
    """True when ``/`` and ``.worktrees/`` live on the same device, regardless of census naming."""
    try:
        return os.stat("/").st_dev == os.stat(admission.worktrees_disk_path()).st_dev
    except OSError:
        return False


def _census_freshness_error(census_at: float | None, now_s: float) -> str | None:
    if census_at is None:
        return "disk census timestamp is missing"
    age = now_s - census_at
    if age > _CENSUS_STALE_S:
        return "disk census is stale"
    if age < -_CENSUS_FUTURE_SKEW_S:
        return "disk census timestamp is invalid"
    return None


def read_fleet_disk_samples(
    *,
    local_host: str | None = None,
    local_filesystems: set[str] | None = None,
    local_root_is_worktrees: bool | None = None,
    known_remote_hosts: Iterable[str] | None = None,
    prometheus_vector: Callable[[str], list[dict[str, Any]]] | None = None,
    now_epoch: float | None = None,
) -> list[HostDiskSample]:
    """Read multi-host disk usage and census snapshots from loopback Prometheus (fail-safe)."""
    from lu_machinery.api import ops_router

    query_fn = prometheus_vector or ops_router._prometheus_vector
    prom_errors = (OSError, ValueError, RuntimeError, TypeError, KeyError, http.client.HTTPException)
    try:
        census_vec = query_fn(_FLEET_CENSUS_QUERY)
    except prom_errors:
        census_vec = []
    try:
        fs_vec = query_fn(_FLEET_ROOT_FS_QUERY)
    except prom_errors:
        fs_vec = []
    if not census_vec and not fs_vec:
        return []

    by_server_at: dict[str, float] = {}
    by_target_fs: dict[tuple[str, str], dict[str, Any]] = {}
    for item in census_vec:
        if (parsed := _prom_item(item)) is None:
            continue
        metric, num = parsed
        server = metric.get("server")
        if not isinstance(server, str) or not opaque_host_id(server):
            continue
        name = str(metric.get("__name__", ""))
        if name == "lu_disk_census_last_run_timestamp_seconds" and _valid_byte_value(num):
            by_server_at[server] = num
            continue
        fs = metric.get("filesystem")
        if not isinstance(fs, str) or not disk_census.NAME_PATTERN.fullmatch(fs):
            continue
        entry = by_target_fs.setdefault(
            (server, fs),
            {"size_bytes": None, "used_bytes": None, "unmeasured_bytes": None, "complete": None, "reason": None, "raw_bytes": {}, "cat_complete": {}},
        )
        if name == "lu_disk_census_filesystem_size_bytes" and _valid_byte_value(num):
            entry["size_bytes"] = round(num)
        elif name == "lu_disk_census_filesystem_used_bytes" and _valid_byte_value(num):
            entry["used_bytes"] = round(num)
        elif name == "lu_disk_census_filesystem_unmeasured_bytes":
            entry["unmeasured_bytes"] = num
        elif name == "lu_disk_census_filesystem_complete":
            entry["complete"], entry["reason"] = (num == 1.0), (None if num == 1.0 else str(metric.get("reason") or "incomplete"))
        elif name in {"lu_disk_census_category_bytes", "lu_disk_census_category_complete"}:
            cat = metric.get("category")
            if isinstance(cat, str) and disk_census.NAME_PATTERN.fullmatch(cat):
                if name == "lu_disk_census_category_bytes" and _valid_byte_value(num):
                    entry["raw_bytes"][cat] = num
                elif name == "lu_disk_census_category_complete":
                    entry["cat_complete"][cat] = num

    configured_remotes: list[str] = []
    if known_remote_hosts is not None:
        configured_remotes = [s for s in known_remote_hosts if s != local_host and opaque_host_id(s)]
    else:
        try:
            from lu_machinery.api import telemetry_router

            configured_remotes = [s for s in telemetry_router._default_server_host_ids()[1] if s != local_host and opaque_host_id(s)]
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            configured_remotes = []
    remote_servers = sorted(
        {s for s, _ in by_target_fs if s != local_host}
        | {s for s in by_server_at if s != local_host}
        | set(configured_remotes)
    )
    remote_id_set = set(remote_servers)
    skip_local_root = _local_root_is_worktrees() if local_root_is_worktrees is None else local_root_is_worktrees

    live_root_mounts: dict[tuple[str, str], dict[tuple[str, str], dict[str, int | None]]] = {}
    live_host_labels: dict[tuple[str, str], str] = {}
    live_labeled_targets: set[tuple[str, str]] = set()
    for item in fs_vec:
        if (parsed := _prom_item(item)) is None:
            continue
        metric, num = parsed
        job, instance = metric.get("job"), metric.get("instance")
        if job not in {"node", "node_remote"} or not isinstance(instance, str) or not instance or not _valid_byte_value(num):
            continue
        target_key = (job, instance)
        slot = live_root_mounts.setdefault(target_key, {}).setdefault(
            (str(metric.get("device", "")), str(metric.get("fstype", ""))), {"size": None, "avail": None}
        )
        name = str(metric.get("__name__", ""))
        if name == "node_filesystem_size_bytes":
            slot["size"] = round(num)
        elif name == "node_filesystem_avail_bytes":
            slot["avail"] = round(num)
        if job == "node_remote":
            for label_key in ("server", "host"):
                if isinstance(cand := metric.get(label_key), str) and cand.strip():
                    live_labeled_targets.add(target_key)
                    if cand in remote_id_set and target_key not in live_host_labels:
                        live_host_labels[target_key] = cand
                    break

    live_root_by_server: dict[str, admission.DiskProbe] = {}
    remote_targets = [k for k in live_root_mounts if k[0] == "node_remote"]
    for (job, instance), mounts in live_root_mounts.items():
        valid = [(m["size"], m["avail"]) for m in mounts.values() if m["size"] is not None and m["avail"] is not None and 0 <= m["avail"] <= m["size"] and m["size"] > 0]
        if not valid:
            continue
        total, avail = max(valid, key=lambda pair: pair[0])
        if job == "node":
            if skip_local_root or local_host is None or not opaque_host_id(local_host):
                continue
            server_id: str | None = local_host
        else:
            server_id = live_host_labels.get((job, instance))
            if server_id is None and (job, instance) not in live_labeled_targets and len(remote_servers) == 1 and len(remote_targets) == 1:
                server_id = remote_servers[0]
        if server_id is not None and opaque_host_id(server_id):
            live_root_by_server[server_id] = admission.DiskProbe(used_bytes=total - avail, free_bytes=avail)

    now_s = time.time() if now_epoch is None else now_epoch
    skip_local = local_filesystems or set()
    samples: list[HostDiskSample] = []
    seen: set[tuple[str, str]] = set()
    for (server, fs), entry in sorted(by_target_fs.items()):
        if local_host is not None and server == local_host and fs in skip_local:
            continue
        seen.add((server, fs))
        census_at = by_server_at.get(server)
        probe = live_root_by_server.get(server) if fs == "root" else None
        if probe is None:
            freshness_err = _census_freshness_error(census_at, now_s)
            if freshness_err is not None:
                probe = admission.DiskProbe(skipped=freshness_err)
            else:
                size_b, used_b = entry["size_bytes"], entry["used_bytes"]
                probe = (
                    admission.DiskProbe(used_bytes=used_b, free_bytes=size_b - used_b)
                    if size_b is not None and used_b is not None and size_b > 0 and 0 <= used_b <= size_b
                    else admission.DiskProbe(skipped="disk usage unavailable from census")
                )
        cat_complete = entry["cat_complete"]
        cat_bytes = {cat: val for cat, val in entry["raw_bytes"].items() if cat_complete.get(cat, 1.0) == 1.0}
        expected = tuple(sorted(set(cat_complete) | set(cat_bytes) | {disk_census.UNCLASSIFIED}))
        samples.append(
            HostDiskSample(
                server, fs, probe, census_at, cat_bytes, expected,
                census_complete=entry["complete"], census_incomplete_reason=entry["reason"],
                unmeasured_bytes=entry["unmeasured_bytes"],
            )
        )
    for server, probe in sorted(live_root_by_server.items()):
        if (local_host is None or server != local_host or (not skip_local_root and "root" not in skip_local)) and (server, "root") not in seen:
            samples.append(HostDiskSample(server, "root", probe, census_error="missing"))
    return samples


def _evaluate_target_locked(
    path: Path, *, limits: admission.Thresholds, probe: admission.DiskProbe, growth: str, owner: OwnerRoute,
    send: RecipientPublisher, now: str | None, host: str | None = None, filesystem: str | None = None,
) -> str:
    prefix = f"{host}/{filesystem}: " if host is not None and filesystem is not None else ""
    used = probe.used_percent
    if used is None:
        return f"{prefix}disk watermark alert skipped: {probe.text()}"
    recorded = alerts.read_state(path)
    level, known = _level(used, limits), recorded.get("state")
    if level is None:
        if known is not None:
            alerts.clear_state(path)
            return f"{prefix}disk {used:.1f}% used is below the notice level; alerts re-armed"
        return f"{prefix}disk {used:.1f}% used is below the notice level"
    if level == _NOTICE and known == _ABOVE:
        alerts.write_state(path, {**recorded, "state": _NOTICE})
        return f"{prefix}disk {used:.1f}% used is below the reap watermark; its alert is re-armed"
    if _RANK[level] <= _RANK.get(known or "", 0):
        return f"{prefix}disk {used:.1f}% used is at the {level} level; already reported, not re-posting"
    stamp = now or alerts.utc_now()
    if filesystem is None:
        growth += "\n" + deleted_files.report(admission.worktrees_disk_path)
    recipients = _target_recipients(level, owner)
    delivered = _publish_transition(
        path, send,
        alert_message(probe, limits, stamp, level, growth, host=host, filesystem=filesystem, owner=owner, recipients=recipients),
        f"lu-disk-watermark:{uuid4().hex}",
        {"state": level, "since_utc": stamp, "recipients": list(recipients)},
        recipients,
    )
    crossed = "reap watermark" if level == _ABOVE else "notice level"
    if delivered == (alerts.RECIPIENT,):
        return f"{prefix}disk {used:.1f}% used crossed the {crossed}; reported to the {alerts.CHANNEL} channel"
    return f"{prefix}disk {used:.1f}% used crossed the {crossed}; reported to {', '.join(delivered)} on the {alerts.CHANNEL} channel"


def check_and_alert(
    state_dir: Path,
    project_root: Path,
    *,
    limits: admission.Thresholds | None = None,
    probe: admission.DiskProbe | None = None,
    publish: alerts.Publisher | None = None,
    publish_to: RecipientPublisher | None = None,
    now: str | None = None,
    owner_resolver: Callable[[], OwnerRoute] | None = None,
    session_streams_db: Path | None = None,
    tasks_dir: Path | None = None,
    fleet_samples: Iterable[HostDiskSample] | None = None,
    fleet_reader: Callable[..., list[HostDiskSample]] | None = None,
) -> str:
    """Alert once per upward crossing of the pre-80% notice level and of the reap watermark across hosts.

    Raises ``ValueError`` for invalid thresholds, ``OSError`` for state I/O and
    :class:`~lu_machinery.orchestration.backup_failure_alert.AlertError` when publication fails.
    """
    limits = limits or admission.load_thresholds()
    if publish_to is not None:
        send: RecipientPublisher = publish_to
    elif publish is not None:
        send = lambda message, key, _recipients: publish(message, key)  # noqa: E731
    else:
        send = fleet_comms_publisher(project_root)

    now_dt = _parse_utc(now) if now is not None else None
    owner = (
        owner_resolver()
        if owner_resolver is not None
        else resolve_hygiene_owner(project_root, session_streams_db=session_streams_db, tasks_dir=tasks_dir, now=now_dt)
    )
    local_settings: disk_census.Settings | None = None
    local_worktrees_fs: set[str] = set()
    try:
        local_settings = disk_census.load_settings(disk_census.default_settings_path())
        local_worktrees_fs = _on_worktrees_disk(local_settings)
    except (disk_census.SettingsError, OSError, ValueError):
        pass
    local_host = _local_host_id(local_settings)

    results: list[str] = []
    errors: list[Exception] = []
    local_path = state_dir / STATE_NAME
    try:
        with alerts.state_lock(local_path):
            local_probe = probe or admission.probe_disk()
            if local_probe.used_percent is None:
                results.append(f"disk watermark alert skipped: {local_probe.text()}")
            else:
                _finish_pending(local_path, send)
                results.append(
                    _evaluate_target_locked(
                        local_path, limits=limits, probe=local_probe, growth=growth_report(local_path.parent),
                        owner=owner, send=send, now=now, host=local_host,
                    )
                )
    except (alerts.AlertError, OSError) as exc:
        errors.append(exc)

    extra_samples = (
        list(fleet_samples) if fleet_samples is not None
        else fleet_reader(local_host=local_host, local_filesystems=local_worktrees_fs) if fleet_reader is not None
        else read_fleet_disk_samples(local_host=local_host, local_filesystems=local_worktrees_fs)
        if probe is None and not os.environ.get("PYTEST_CURRENT_TEST") else []
    )
    for sample in extra_samples:
        target_path = state_dir / _host_state_name(sample.host, sample.filesystem)
        try:
            with alerts.state_lock(target_path):
                if sample.probe.used_percent is None:
                    results.append(f"{sample.host}/{sample.filesystem}: disk watermark alert skipped: {sample.probe.text()}")
                    continue
                _finish_pending(target_path, send)
                results.append(
                    _evaluate_target_locked(
                        target_path, limits=limits, probe=sample.probe,
                        growth=_sample_growth_report(target_path.parent, sample),
                        owner=owner, send=send, now=now, host=sample.host, filesystem=sample.filesystem,
                    )
                )
        except (alerts.AlertError, OSError) as exc:
            errors.append(exc)

    if errors:
        raise errors[0]
    return "; ".join(results)

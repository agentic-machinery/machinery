"""Change-only cto alert for the disk notice level and reap watermark (#10871, #3080).

The scheduled worktree cleanup calls :func:`check_and_alert` after its sweep
with the disk usage of the filesystem holding ``.worktrees/``. The first
reading at or above :data:`NOTICE_USED_PERCENT` posts one report to the cto
Fleet Comms channel, and the first at or above ``DISPATCH_DISK_REAP_USED_PERCENT``
posts another; the recorded level keeps later readings quiet while the disk
stays there. Falling below a level re-arms it. A publish that fails leaves the
record unchanged so the next run retries.

Each report names the directories that grew most on that filesystem. The hourly disk census
(:mod:`lu_machinery.hygiene.disk_census`) already measures them by category; every
run keeps its figures for a day in :data:`GROWTH_NAME` to compare against. A
census that cannot be read makes the growth unknown and never stops the alert.
The locked transaction persists the exact message and a per-crossing key before
publishing, so state I/O failures replay Fleet's existing durable publication.

It reuses the backup alert's publisher and state files
(:mod:`scripts.orchestration.backup_failure_alert`) rather than adding a bus.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from lu_machinery.hygiene import disk_census
from lu_machinery.orchestration import backup_failure_alert as alerts
from lu_machinery.orchestration import dispatch_admission as admission

# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Its dotted parts
# are also its directories in checkout-relative paths.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"

STATE_NAME = "disk-watermark-alert.json"
GROWTH_NAME = "disk-growth.json"
NOTICE_USED_PERCENT = 80.0
_NOTICE = "notice"
_ABOVE = "above"
_RANK = {_NOTICE: 1, _ABOVE: 2}
_GROWTH_WINDOW_S = 86400
# The census runs hourly; three missed runs make its figures stale, as on the ops dashboard.
_CENSUS_STALE_S = 3 * 3600
_GROWTH_LISTED = 3
_GIB = 1024**3


def _census_bytes(prom_out: Path) -> tuple[float, dict[str, float]]:
    """``(run time, bytes per category)`` of the last census; a category it could not finish is absent."""
    from prometheus_client.parser import text_string_to_metric_families

    at = 0.0
    sizes: dict[str, float] = {}
    for family in text_string_to_metric_families(prom_out.read_text(encoding="utf-8")):
        for sample in family.samples:
            if sample.name == "lu_disk_census_last_run_timestamp_seconds":
                at = sample.value
            elif sample.name == "lu_disk_census_category_bytes":
                sizes[f"{sample.labels['filesystem']}/{sample.labels['category']}"] = sample.value
    if not at or not sizes:
        raise ValueError("census textfile holds no run")
    return at, sizes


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


def _shown(paths: tuple[str, ...]) -> str:
    home = str(Path.home())
    names = [f"~{path.removeprefix(home)}" if path.startswith(f"{home}/") else path for path in paths[:_GROWTH_LISTED]]
    more = len(paths) - len(names)
    return ", ".join(names) + (f" and {more} more" if more else "")


def _valid_sample(row: Any) -> bool:
    """A damaged row is dropped, so the history recovers with the next census."""
    if not isinstance(row, dict) or not isinstance(row.get("bytes"), dict):
        return False
    return all(isinstance(value, int | float) and 0 <= value < 2**63 for value in (row.get("at"), *row["bytes"].values()))


def growth_report(state_dir: Path) -> str:
    """Keep this census run's figures for a day and name the categories that grew most since their oldest one."""
    try:
        settings = disk_census.load_settings(disk_census.default_settings_path())
        at, sizes = _census_bytes(Path(settings.prom_out))
        age = time.time() - at
        if age > _CENSUS_STALE_S:
            return f"Largest growth: unknown, the last disk census is {age / 3600:.0f} h old."
        path = state_dir / GROWTH_NAME
        history: Any = alerts.read_state(path)
        samples = history.get("samples")
        kept = [row for row in (samples if isinstance(samples, list) else [])
                if _valid_sample(row) and at - _GROWTH_WINDOW_S <= row["at"] < at]
        alerts.write_state(path, {"samples": [*kept, {"at": at, "bytes": sizes}]})
        measured = _on_worktrees_disk(settings)
        here = [name for name in sizes if name.partition("/")[0] in measured]
        if not here:
            return "Largest growth: unknown, the disk census has no figures for this filesystem."
        # A census leaves out a category it could not finish, so each one has its own oldest figure.
        oldest = {name: (row["at"], size) for row in reversed(kept) for name, size in row["bytes"].items()}
        grown = sorted(((sizes[name] - oldest[name][1], name) for name in here if name in oldest), reverse=True)
        if not grown:
            return "Largest growth: unknown until a second census run."
    except (disk_census.SettingsError, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return f"Largest growth: unknown, the disk census could not be read ({type(error).__name__})."
    directories = {f"{fs.name}/{category.name}": category.paths for fs in settings.filesystems for category in fs.categories}
    compared = {name for _, name in grown}
    missing = [name.partition("/")[2] for name in directories if name.partition("/")[0] in measured and name not in compared]
    # The census adds this walk to every filesystem, outside configured paths.
    if any(f"{name}/{disk_census.UNCLASSIFIED}" not in compared for name in measured):
        missing.append(disk_census.UNCLASSIFIED)
    rows = [
        f"- {name.partition('/')[2]} +{delta / _GIB:.1f} GiB in {(at - oldest[name][0]) / 3600:.0f} h, now {sizes[name] / _GIB:.1f} GiB"
        + (f" ({_shown(directories[name])})" if name in directories else "")
        for delta, name in grown[:_GROWTH_LISTED] if delta > 0
    ]
    if missing:
        rows.append(f"- unknown for {', '.join(missing)}: no two complete census figures")
    return "Largest growth in the last day:\n" + ("\n".join(rows) or "- none")


def _level(used: float, limits: admission.Thresholds) -> str | None:
    if used >= limits.disk_reap_used_percent:
        return _ABOVE
    return _NOTICE if used >= NOTICE_USED_PERCENT else None


def alert_message(probe: admission.DiskProbe, limits: admission.Thresholds, now: str, level: str, growth: str) -> str:
    if level == _NOTICE:
        return (
            f"[{alerts.SENDER}] {probe.text()} on the .worktrees filesystem at {now}, at or above the notice level of "
            f"{NOTICE_USED_PERCENT:g}% after the scheduled worktree cleanup. Next alert at "
            f"{limits.disk_reap_used_percent:g}%; new write dispatches are refused at "
            f"{limits.disk_refuse_used_percent:g}%.\n"
            f"{growth}\n"
            f"Change-only: no further notice until usage falls below {NOTICE_USED_PERCENT:g}% and crosses again.\n"
        )
    return (
        f"[{alerts.SENDER}] {probe.text()} on the .worktrees filesystem at {now}, still at or above the reap "
        f"watermark of {limits.disk_reap_used_percent:g}% after the scheduled worktree cleanup. New write "
        f"dispatches are refused at {limits.disk_refuse_used_percent:g}%.\n"
        f"{growth}\n"
        "Act: remove settled dispatch worktrees with "
        f"`python -m {_PACKAGE}.worktree_claims remove` and clear other disk use.\n"
        f"Change-only: no further alert until usage falls below {limits.disk_reap_used_percent:g}% and crosses again.\n"
    )


def check_and_alert(
    state_dir: Path,
    project_root: Path,
    *,
    limits: admission.Thresholds | None = None,
    probe: admission.DiskProbe | None = None,
    publish: alerts.Publisher | None = None,
    now: str | None = None,
) -> str:
    """Alert once per upward crossing of the notice level and of the reap watermark; return what happened.

    Raises ``ValueError`` for invalid thresholds, ``OSError`` for state I/O and
    :class:`~scripts.orchestration.backup_failure_alert.AlertError` when the
    publish fails. An unreadable disk changes nothing.
    """
    limits = limits or admission.load_thresholds()
    path = state_dir / STATE_NAME
    with alerts.state_lock(path):
        return _check_locked(path, project_root, limits, probe, publish, now)


def _check_locked(
    path: Path,
    project_root: Path,
    limits: admission.Thresholds,
    probe: admission.DiskProbe | None,
    publish: alerts.Publisher | None,
    now: str | None,
) -> str:
    probe = probe or admission.probe_disk()
    used = probe.used_percent
    if used is None:
        return f"disk watermark alert skipped: {probe.text()}"
    send = publish or alerts.fleet_comms_publisher(project_root)
    alerts.finish_pending(path, send)
    growth = growth_report(path.parent)
    recorded = alerts.read_state(path)
    level, known = _level(used, limits), recorded.get("state")
    if level is None:
        if known is not None:
            alerts.clear_state(path)
            return f"disk {used:.1f}% used is below the notice level; alerts re-armed"
        return f"disk {used:.1f}% used is below the notice level"
    if level == _NOTICE and known == _ABOVE:
        alerts.write_state(path, {**recorded, "state": _NOTICE})
        return f"disk {used:.1f}% used is below the reap watermark; its alert is re-armed"
    if _RANK[level] <= _RANK.get(known or "", 0):
        return f"disk {used:.1f}% used is at the {level} level; already reported, not re-posting"
    stamp = now or alerts.utc_now()
    alerts.publish_transition(
        path,
        send,
        alert_message(probe, limits, stamp, level, growth),
        f"lu-disk-watermark:{uuid4().hex}",
        {"state": level, "since_utc": stamp},
    )
    crossed = "reap watermark" if level == _ABOVE else "notice level"
    return f"disk {used:.1f}% used crossed the {crossed}; reported to the {alerts.CHANNEL} channel"

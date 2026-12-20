"""Change-only cto alerts for disk use at 80% and at the reap watermark (#10871, #3080).

The scheduled worktree cleanup calls :func:`check_and_alert` after its sweep
with the disk usage of the filesystem holding ``.worktrees/``. There are two
levels: :data:`EARLY_USED_PERCENT` (80) and ``DISPATCH_DISK_REAP_USED_PERCENT``
(85 by default). The first reading at or above a level posts one report to the
cto Fleet Comms channel and records that level; later readings stay quiet while
the disk stays at that level. Reaching the next level posts again. A reading
below a recorded level re-arms it, so the next crossing alerts again. A publish
that fails leaves the record unchanged so the next run retries.
The locked transaction persists the exact message and a per-crossing key before
publishing, so state I/O failures replay Fleet's existing durable publication.

Each report names the disk census categories that grew most in seven days
(:func:`census_growth`), read from Monitor's ``/api/ops/v1/disk``. Category names
carry no path. When the census cannot answer, the report says why instead.

It reuses the backup alert's publisher and state files
(:mod:`scripts.orchestration.backup_failure_alert`) rather than adding a bus.
"""

from __future__ import annotations

import http.client
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from lu_machinery.common import json_depth
from lu_machinery.hygiene import disk_census
from lu_machinery.orchestration import backup_failure_alert as alerts
from lu_machinery.orchestration import dispatch_admission as admission

# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Its dotted parts
# are also its directories in checkout-relative paths.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"

STATE_NAME = "disk-watermark-alert.json"
_ABOVE = "above"
# The first alert level (#3080): the disk is meant to stay below it. The second is the reap watermark.
EARLY_USED_PERCENT = 80.0
# How many growing census categories a report names.
GROWTH_NAMES = 3
MONITOR_URL_ENV = "AB_MONITOR_URL"
DEFAULT_MONITOR_URL = "http://127.0.0.1:8765"
_MONITOR_TIMEOUT_S = 10.0
_GIB = 1024**3
_GROWTH_UNKNOWN = "Growth by directory is unknown"

Growth = Callable[[], str]


def alert_levels(limits: admission.Thresholds) -> tuple[float, ...]:
    """The alert levels, ascending: 80%, then the reap watermark (alone when it is not above 80%)."""
    reap = limits.disk_reap_used_percent
    return (EARLY_USED_PERCENT, reap) if reap > EARLY_USED_PERCENT else (reap,)


def _fetch_census() -> object:
    """Monitor's disk census document (``AB_MONITOR_URL``, else the loopback default)."""
    base = (os.environ.get(MONITOR_URL_ENV) or DEFAULT_MONITOR_URL).strip().rstrip("/")
    url = f"{base.removesuffix('/api')}/api/ops/v1/disk"
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("invalid Monitor URL")
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=_MONITOR_TIMEOUT_S) as response:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected
        return json_depth.loads(response.read().decode("utf-8"), max_depth=64)


def census_growth(
    disk_path: Path, *, settings_path: Path | None = None, fetch: Callable[[], object] | None = None,
) -> str:
    """One sentence naming the census categories that grew most in seven days on ``disk_path``'s filesystem.

    The server name and the filesystem come from this host's census settings; the figures come
    from Monitor, which compares the current census with the one a week earlier. Anything that
    cannot be read yields a sentence that says so: the alert is sent either way.
    """
    try:
        settings = disk_census.load_settings(settings_path or disk_census.default_settings_path())
        device = os.stat(disk_path).st_dev
        names = set()
        for filesystem in settings.filesystems:
            try:
                if os.stat(filesystem.path).st_dev == device:
                    names.add(filesystem.name)
            except OSError:
                continue
        if not names:
            return f"{_GROWTH_UNKNOWN}: the disk census does not cover this filesystem."
        document = (fetch or _fetch_census)()
        grown: list[tuple[int, str]] = []
        measured = False
        servers = document["servers"] if isinstance(document, dict) else None
        for server in servers if isinstance(servers, list) else []:
            if not isinstance(server, dict) or server.get("server") != settings.server:
                continue
            for filesystem in server.get("filesystems") or []:
                if not isinstance(filesystem, dict) or filesystem.get("filesystem") not in names:
                    continue
                for category in filesystem.get("categories") or []:
                    name, change = category.get("category"), category.get("change_7d_bytes")
                    if not isinstance(name, str) or not disk_census.NAME_PATTERN.fullmatch(name):
                        continue
                    if isinstance(change, int) and not isinstance(change, bool):
                        measured = True
                        if change > 0:
                            grown.append((change, name))
    except (
        disk_census.SettingsError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError,
        urllib.error.URLError, http.client.HTTPException,
    ) as error:
        return f"{_GROWTH_UNKNOWN}: the disk census could not be read ({type(error).__name__})."
    if not measured:
        return f"{_GROWTH_UNKNOWN}: Monitor has no seven-day census comparison for this server."
    if not grown:
        return "No disk census category grew over the last 7 days."
    grown.sort(key=lambda item: (-item[0], item[1]))
    listed = ", ".join(f"{name} +{change / _GIB:.1f} GiB" for change, name in grown[:GROWTH_NAMES])
    return f"Largest growth over 7 days, by disk census category: {listed}."


def alert_message(
    probe: admission.DiskProbe, limits: admission.Thresholds, now: str, *, level: float | None = None, growth: str = "",
) -> str:
    levels = alert_levels(limits)
    reap = limits.disk_reap_used_percent
    level = reap if level is None else level
    if level >= reap:
        crossed = f"still at or above the reap watermark of {reap:g}% after the scheduled worktree cleanup"
        further = f"Change-only: no further alert until usage falls below {reap:g}% and crosses again.\n"
    else:
        crossed = f"at or above the {level:g}% alert level after the scheduled worktree cleanup"
        higher = next(item for item in levels if item > level)
        further = (
            f"Change-only: the next alert is at {higher:g}%; this level alerts again only after usage "
            f"falls below {level:g}% and crosses again.\n"
        )
    return (
        f"[{alerts.SENDER}] {probe.text()} on the .worktrees filesystem at {now}, {crossed}. New write "
        f"dispatches are refused at {limits.disk_refuse_used_percent:g}%.\n"
        + (f"{growth}\n" if growth else "")
        + "Act: remove settled dispatch worktrees with "
        f"`python -m {_PACKAGE}.worktree_claims remove` and clear other disk use.\n"
        + further
    )


def check_and_alert(
    state_dir: Path,
    project_root: Path,
    *,
    limits: admission.Thresholds | None = None,
    probe: admission.DiskProbe | None = None,
    publish: alerts.Publisher | None = None,
    now: str | None = None,
    growth: Growth | None = None,
) -> str:
    """Alert once per crossing of each level; return what happened.

    ``growth`` supplies the sentence that names the growing directories (default:
    :func:`census_growth` for the ``.worktrees`` filesystem). It runs only when a report is sent.

    Raises ``ValueError`` for invalid thresholds, ``OSError`` for state I/O and
    :class:`~scripts.orchestration.backup_failure_alert.AlertError` when the
    publish fails. An unreadable disk changes nothing.
    """
    limits = limits or admission.load_thresholds()
    path = state_dir / STATE_NAME
    with alerts.state_lock(path):
        return _check_locked(path, project_root, limits, probe, publish, now, growth)


def _reported_level(state: dict[str, str], levels: tuple[float, ...]) -> float | None:
    """The level the record says was reported; a record from before the levels means the watermark."""
    if state.get("state") != _ABOVE:
        return None
    try:
        level = float(state["level"])
    except (KeyError, TypeError, ValueError):
        return levels[-1]
    return level if level == level else levels[-1]  # NaN is no level


def _default_growth() -> str:
    try:
        return census_growth(admission.worktrees_disk_path())
    except OSError as error:
        return f"{_GROWTH_UNKNOWN}: the disk census could not be read ({type(error).__name__})."


def _check_locked(
    path: Path,
    project_root: Path,
    limits: admission.Thresholds,
    probe: admission.DiskProbe | None,
    publish: alerts.Publisher | None,
    now: str | None,
    growth: Growth | None,
) -> str:
    probe = probe or admission.probe_disk()
    used = probe.used_percent
    if used is None:
        return f"disk watermark alert skipped: {probe.text()}"
    send = publish or alerts.fleet_comms_publisher(project_root)
    alerts.finish_pending(path, send)
    levels = alert_levels(limits)
    state = alerts.read_state(path)
    reported = _reported_level(state, levels)
    reached = max((level for level in levels if used >= level), default=None)
    if reached is None:
        if reported is not None:
            alerts.clear_state(path)
            return f"disk {used:.1f}% used is below the {levels[0]:g}% alert level; alert re-armed"
        return f"disk {used:.1f}% used is below the {levels[0]:g}% alert level"
    if reported is not None and reached < reported:
        # Fell back under a reported level without leaving the lower one: re-arm the higher, quietly.
        alerts.write_state(path, {**state, "state": _ABOVE, "level": f"{reached:g}"})
        return f"disk {used:.1f}% used is below the {reported:g}% level; that level is re-armed"
    if reported is not None and reached == reported:
        return f"disk {used:.1f}% used is above the {reached:g}% level; already reported, not re-posting"
    stamp = now or alerts.utc_now()
    named = (growth or _default_growth)()
    alerts.publish_transition(
        path,
        send,
        alert_message(probe, limits, stamp, level=reached, growth=named),
        f"lu-disk-watermark:{uuid4().hex}",
        {"state": _ABOVE, "level": f"{reached:g}", "since_utc": stamp},
    )
    return f"disk {used:.1f}% used crossed the {reached:g}% level; reported to the {alerts.CHANNEL} channel"

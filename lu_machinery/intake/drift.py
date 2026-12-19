"""Deterministic daily drift check collector (ported from eggbot machinery-drift-check)."""

from __future__ import annotations

import http.client
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from lu_machinery.common import json_depth
from lu_machinery.intake.http_safe import resolve_safe_executable, run_checked_command
from lu_machinery.intake.models import (
    CollectorResult,
    CollectorStatus,
    IntakeItem,
    safe_summary,
    safe_title,
    sanitize_event_key,
)

DEFAULT_MONITOR_URL = "http://127.0.0.1:8765"
DEFAULT_TRACKED_REPOS: tuple[tuple[str, str], ...] = (
    ("machinery", "agentic-machinery/machinery"),
    ("public", "learn-ukrainian/learn-ukrainian.github.io"),
    ("kube-dojo", "kube-dojo/kube-dojo.github.io"),
)
# Held A1 PRs that must not trigger stale-PR drift alerts.
A1_HELD_PR_NUMBERS: frozenset[int] = frozenset({13700, 13688, 13693, 13696})
STALE_PR_DAYS = 3

MonitorOrientReader = Callable[[], dict[str, Any] | None]
MonitorAlertsReader = Callable[[], dict[str, Any] | None]
JournalReader = Callable[[datetime], list[dict[str, Any]] | None]
GhCommandRunner = Callable[[Sequence[str]], Any]

_CRITICAL_HEALTH_FLAGS: tuple[str, ...] = (
    "api",
    "git_core_bare_ok",
    "primary_integrity_ok",
    "venv_integrity_ok",
    "tmp_usability_ok",
)
_WARNING_HEALTH_FLAGS: tuple[str, ...] = (
    "mcp_sources",
    "node_modules_symlinks_ok",
    "node_modules_integrity_ok",
    "worktree_cleanup_integrity_ok",
)
_DRIFT_JOURNAL_TYPES: frozenset[str] = frozenset({"incident", "escalation"})
_JOURNAL_PAGE_LIMIT = 100
_JOURNAL_MAX_PAGES = 20


def _read_loopback_monitor_json(
    path: str,
    *,
    monitor_url: str = DEFAULT_MONITOR_URL,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Read a loopback-only Monitor JSON endpoint safely."""
    parsed = urlsplit(monitor_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in {"127.0.0.1", "localhost", "::1"}:
        return None
    port = parsed.port or 8765
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read(1024 * 1024 + 1)
        if resp.status != 200 or len(body) > 1024 * 1024:
            return None
        data = json_depth.loads(body.decode("utf-8"), max_depth=32)
        return data if isinstance(data, dict) else None
    except (OSError, http.client.HTTPException, ValueError, RecursionError, TypeError):
        return None
    finally:
        conn.close()


def _default_monitor_orient(monitor_url: str = DEFAULT_MONITOR_URL, timeout: float = 5.0) -> dict[str, Any] | None:
    """Read loopback-only Monitor /api/orient?lean=true safely."""
    return _read_loopback_monitor_json("/api/orient?lean=true", monitor_url=monitor_url, timeout=timeout)


def _default_monitor_alerts(monitor_url: str = DEFAULT_MONITOR_URL, timeout: float = 5.0) -> dict[str, Any] | None:
    """Read loopback-only Monitor /api/ops/v1/alerts safely."""
    return _read_loopback_monitor_json("/api/ops/v1/alerts", monitor_url=monitor_url, timeout=timeout)


def _default_journal_reader(since: datetime) -> list[dict[str, Any]] | None:
    """Read all recent journal items in the window via paginated lu-driver-state CLI calls."""
    cli = resolve_safe_executable(os.environ.get("LU_DRIVER_STATE_CLI")) or resolve_safe_executable("lu-driver-state")
    if not cli:
        return None
    since_iso = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    collected: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    offset = 0

    for _page in range(_JOURNAL_MAX_PAGES):
        try:
            proc = run_checked_command(
                cli,
                [
                    "journal",
                    "list",
                    "--json",
                    "--since",
                    since_iso,
                    "--limit",
                    str(_JOURNAL_PAGE_LIMIT),
                    "--offset",
                    str(offset),
                ],
                timeout=15.0,
            )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            payload = json_depth.loads(proc.stdout, max_depth=24)
        except (ValueError, RecursionError, TypeError):
            return None

        total: int | None = None
        if isinstance(payload, list):
            page_rows = [row for row in payload if isinstance(row, dict)]
        elif isinstance(payload, dict) and isinstance(payload.get("entries"), list):
            page_rows = [row for row in payload["entries"] if isinstance(row, dict)]
            raw_total = payload.get("total")
            if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0:
                total = raw_total
        else:
            return None

        for row in page_rows:
            row_id = row.get("id")
            if row_id is not None:
                if row_id in seen_ids:
                    continue
                seen_ids.add(row_id)
            collected.append(row)

        offset += len(page_rows)
        if len(page_rows) < _JOURNAL_PAGE_LIMIT:
            break
        if total is not None and offset >= total:
            break

    return collected


def _default_gh_runner(args: Sequence[str]) -> Any:
    gh_bin = resolve_safe_executable("gh")
    if not gh_bin:
        raise RuntimeError("gh_cli_missing")
    proc = run_checked_command(gh_bin, list(args), timeout=20.0)
    if proc.returncode != 0:
        raise RuntimeError(f"gh_exit_{proc.returncode}")
    if not proc.stdout.strip():
        return None
    return json_depth.loads(proc.stdout, max_depth=24)


def _parse_iso_dt(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _drift_item(
    *,
    day_stamp: str,
    kind: str,
    title: str,
    summary: str,
    link: str,
    projects: tuple[str, ...],
    urgency: str,
    severity: str,
    now: datetime,
    active_exposure: bool = False,
) -> IntakeItem:
    return IntakeItem(
        event_key=sanitize_event_key(f"drift:{day_stamp}:{kind}", fallback_prefix="drift"),
        title=safe_title(title),
        link=link,
        source="daily-drift",
        topic="servers",
        projects=projects,
        urgency=urgency,
        summary=safe_summary(summary),
        collector="drift",
        published_at=now,
        severity=severity,
        active_exposure=active_exposure,
    )


def collect_drift(
    *,
    monitor_reader: MonitorOrientReader | None = None,
    alerts_reader: MonitorAlertsReader | None = None,
    journal_reader: JournalReader | None = None,
    gh_runner: GhCommandRunner | None = None,
    tracked_repos: Sequence[tuple[str, str]] = DEFAULT_TRACKED_REPOS,
    held_pr_numbers: frozenset[int] = A1_HELD_PR_NUMBERS,
    stale_pr_days: int = STALE_PR_DAYS,
    now: datetime | None = None,
) -> CollectorResult:
    """Run read-only drift checks against Monitor orient/alerts, driver journal, and GitHub state."""
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    day_stamp = current_now.strftime("%Y%m%d")
    read_orient = monitor_reader or _default_monitor_orient
    read_alerts = alerts_reader or _default_monitor_alerts
    read_journal = journal_reader or _default_journal_reader
    run_gh = gh_runner or _default_gh_runner

    items: list[IntakeItem] = []
    errors: list[str] = []
    meta: dict[str, Any] = {
        "monitor_ok": False,
        "alerts_ok": False,
        "journal_entries": 0,
        "repos_checked": [],
        "held_prs_ignored": [],
    }

    # 1. Monitor /api/orient?lean=true (real sections: git, runtime, delegate, capacity, rollovers, health, session_hints)
    orient = read_orient()
    if orient is None:
        errors.append("monitor:unavailable")
        items.append(
            _drift_item(
                day_stamp=day_stamp,
                kind="monitor-unavailable",
                title="Drift: Monitor /api/orient unavailable",
                summary="Monitor API /api/orient?lean=true did not return HTTP 200 JSON during daily drift check.",
                link="https://github.com/agentic-machinery/machinery/issues/3019",
                projects=("fleet",),
                urgency="urgent",
                severity="high",
                now=current_now,
                active_exposure=True,
            )
        )
    else:
        meta["monitor_ok"] = True

        # 1a. git section: primary_checkout_dirty, primary_checkout.dirty_count, ahead_of_origin, branch
        git_section = orient.get("git")
        if isinstance(git_section, Mapping):
            primary_checkout = git_section.get("primary_checkout")
            dirty_count = (
                primary_checkout.get("dirty_count")
                if isinstance(primary_checkout, Mapping)
                and isinstance(primary_checkout.get("dirty_count"), int)
                and not isinstance(primary_checkout.get("dirty_count"), bool)
                else None
            )
            primary_dirty = git_section.get("primary_checkout_dirty")
            branch = str(git_section.get("branch") or "").strip()
            head = str(git_section.get("head") or "").strip()[:12]
            ahead = git_section.get("ahead_of_origin")
            ahead_int = ahead if isinstance(ahead, int) and not isinstance(ahead, bool) else 0

            if primary_dirty is True or (dirty_count is not None and dirty_count > 0):
                count_label = f"{dirty_count} dirty path(s)" if dirty_count is not None else "dirty working tree"
                items.append(
                    _drift_item(
                        day_stamp=day_stamp,
                        kind="primary-git-dirty",
                        title=f"Drift: primary checkout dirty ({count_label})",
                        summary=(
                            f"Monitor /api/orient git reported primary checkout dirty "
                            f"({count_label}, branch={branch or 'unknown'}, head={head or 'unknown'})."
                        ),
                        link="https://github.com/agentic-machinery/machinery/issues/3019",
                        projects=("fleet",),
                        urgency="daily",
                        severity="medium",
                        now=current_now,
                    )
                )
            if ahead_int > 0 or (branch and branch != "main"):
                items.append(
                    _drift_item(
                        day_stamp=day_stamp,
                        kind="primary-git-branch-drift",
                        title=f"Drift: primary checkout on {branch or 'detached'} (ahead={ahead_int})",
                        summary=(
                            f"Monitor /api/orient git reported primary checkout off clean main "
                            f"(branch={branch or 'detached'}, head={head or 'unknown'}, ahead_of_origin={ahead_int})."
                        ),
                        link="https://github.com/agentic-machinery/machinery/issues/3019",
                        projects=("fleet",),
                        urgency="daily",
                        severity="medium",
                        now=current_now,
                    )
                )

        # 1b. health section: real boolean integrity/service flags + backup_last_run
        health = orient.get("health")
        if isinstance(health, Mapping):
            critical_failed: list[str] = []
            warning_failed: list[str] = []
            for flag in _CRITICAL_HEALTH_FLAGS:
                if health.get(flag) is False:
                    critical_failed.append(flag)
            tmp_usability = health.get("tmp_usability")
            if (
                "tmp_usability_ok" not in critical_failed
                and isinstance(tmp_usability, Mapping)
                and tmp_usability.get("ok") is False
            ):
                critical_failed.append("tmp_usability")
            for flag in _WARNING_HEALTH_FLAGS:
                if health.get(flag) is False:
                    warning_failed.append(flag)
            backup = health.get("backup_last_run")
            if isinstance(backup, Mapping):
                backup_status = str(backup.get("status") or "").lower()
                if backup_status == "failed":
                    critical_failed.append("backup_last_run=failed")
                elif backup_status == "stale":
                    warning_failed.append("backup_last_run=stale")

            all_degraded = critical_failed + warning_failed
            if all_degraded:
                is_critical = bool(critical_failed)
                items.append(
                    _drift_item(
                        day_stamp=day_stamp,
                        kind="monitor-health-degraded",
                        title=f"Drift: Monitor health degraded ({len(all_degraded)} check(s))",
                        summary="Monitor /api/orient health reported degraded checks: " + ", ".join(all_degraded),
                        link="https://github.com/agentic-machinery/machinery/issues/3019",
                        projects=("fleet",),
                        urgency="urgent" if is_critical else "daily",
                        severity="high" if is_critical else "medium",
                        now=current_now,
                        active_exposure=is_critical,
                    )
                )

        # 1c. runtime section: headroom, unreadable usage telemetry, and optional installed version drift
        runtime = orient.get("runtime")
        if isinstance(runtime, Mapping):
            agents = runtime.get("agents")
            if isinstance(agents, list):
                meta["runtime_agents"] = [str(a) for a in agents if isinstance(a, str)]
            installed_ver = runtime.get("installed_version") or runtime.get("version")
            if isinstance(installed_ver, str) and installed_ver.strip():
                meta["runtime_installed_version"] = installed_ver.strip()
            if runtime.get("behind_main") is True:
                items.append(
                    _drift_item(
                        day_stamp=day_stamp,
                        kind="runtime-behind-main",
                        title=f"Drift: installed runtime {meta.get('runtime_installed_version', 'unknown')} behind main",
                        summary=(
                            f"Monitor /api/orient runtime reported installed version "
                            f"{meta.get('runtime_installed_version', 'unknown')} behind main."
                        ),
                        link="https://github.com/agentic-machinery/machinery/releases",
                        projects=("machinery",),
                        urgency="daily",
                        severity="medium",
                        now=current_now,
                    )
                )
            headroom = runtime.get("headroom")
            if isinstance(headroom, Mapping) and headroom and not any(bool(v) for v in headroom.values()):
                items.append(
                    _drift_item(
                        day_stamp=day_stamp,
                        kind="runtime-no-headroom",
                        title="Drift: zero agents report runtime headroom",
                        summary="Monitor /api/orient runtime.headroom is false for all tracked agents: "
                        + ", ".join(sorted(str(k) for k in headroom)),
                        link="https://github.com/agentic-machinery/machinery/issues/3019",
                        projects=("fleet",),
                        urgency="urgent",
                        severity="high",
                        now=current_now,
                        active_exposure=True,
                    )
                )
            unreadable = runtime.get("unreadable")
            if isinstance(unreadable, Mapping):
                bad_files = int(unreadable.get("files") or 0)
                bad_records = int(unreadable.get("records") or 0)
                if bad_files > 0 or bad_records > 0:
                    items.append(
                        _drift_item(
                            day_stamp=day_stamp,
                            kind="runtime-usage-unreadable",
                            title=f"Drift: unreadable runtime usage telemetry (files={bad_files}, records={bad_records})",
                            summary=(
                                f"Monitor /api/orient runtime.unreadable reported "
                                f"files={bad_files}, records={bad_records}."
                            ),
                            link="https://github.com/agentic-machinery/machinery/issues/3019",
                            projects=("machinery",),
                            urgency="daily",
                            severity="medium",
                            now=current_now,
                        )
                    )

    # 2. Monitor /api/ops/v1/alerts (real Alertmanager firing-alerts projection)
    alerts_payload = read_alerts()
    if alerts_payload is None:
        errors.append("monitor-alerts:unavailable")
        if meta["monitor_ok"]:
            items.append(
                _drift_item(
                    day_stamp=day_stamp,
                    kind="monitor-alerts-unavailable",
                    title="Drift: Monitor /api/ops/v1/alerts unavailable",
                    summary="Monitor /api/ops/v1/alerts did not return HTTP 200 JSON during daily drift check.",
                    link="https://github.com/agentic-machinery/machinery/issues/3019",
                    projects=("fleet",),
                    urgency="daily",
                    severity="medium",
                    now=current_now,
                )
            )
    else:
        alert_status = str(alerts_payload.get("status") or "unknown").lower()
        if alert_status != "ok":
            reason = str(alerts_payload.get("reason_code") or "unknown")
            errors.append(f"monitor-alerts:{reason}")
            items.append(
                _drift_item(
                    day_stamp=day_stamp,
                    kind="monitor-alerts-unknown",
                    title=f"Drift: Alertmanager alerts status {alert_status} ({reason})",
                    summary=f"Monitor /api/ops/v1/alerts returned status={alert_status}, reason_code={reason}.",
                    link="https://github.com/agentic-machinery/machinery/issues/3019",
                    projects=("fleet",),
                    urgency="daily",
                    severity="medium",
                    now=current_now,
                )
            )
        else:
            meta["alerts_ok"] = True
            active_alerts = [a for a in (alerts_payload.get("alerts") or ()) if isinstance(a, Mapping)]
            if active_alerts:
                urgent_alert = any(str(a.get("severity") or "").lower() != "info" for a in active_alerts)
                labels = []
                for alert_row in active_alerts[:5]:
                    name = str(alert_row.get("alertname") or alert_row.get("title") or "alert")
                    sev = str(alert_row.get("severity") or "unknown")
                    subj = alert_row.get("subject")
                    labels.append(f"{name}[{sev}/{subj}]" if subj else f"{name}[{sev}]")
                items.append(
                    _drift_item(
                        day_stamp=day_stamp,
                        kind="monitor-open-alerts",
                        title=f"Drift: {len(active_alerts)} active Alertmanager alert(s)",
                        summary=f"Monitor /api/ops/v1/alerts reported {len(active_alerts)} firing alert(s): "
                        + ", ".join(labels),
                        link="https://github.com/agentic-machinery/machinery/issues/3019",
                        projects=("fleet",),
                        urgency="urgent" if urgent_alert else "daily",
                        severity="high" if urgent_alert else "medium",
                        now=current_now,
                        active_exposure=urgent_alert,
                    )
                )
            if alerts_payload.get("heartbeat") is False:
                items.append(
                    _drift_item(
                        day_stamp=day_stamp,
                        kind="monitor-alerts-no-heartbeat",
                        title="Drift: Alertmanager heartbeat missing",
                        summary="Monitor /api/ops/v1/alerts reported heartbeat=false (watchdog alert not firing).",
                        link="https://github.com/agentic-machinery/machinery/issues/3019",
                        projects=("fleet",),
                        urgency="urgent",
                        severity="high",
                        now=current_now,
                        active_exposure=True,
                    )
                )

    # 3. lu-driver-state journal list --json --since <7d> (real schema: id, type, project, headline, occurred_at, ...)
    journal_since = current_now - timedelta(days=7)
    journal_entries = read_journal(journal_since)
    if journal_entries is None:
        errors.append("journal:unavailable")
    else:
        meta["journal_entries"] = len(journal_entries)
        incident_entries = [
            e for e in journal_entries if str(e.get("type") or "").lower() in _DRIFT_JOURNAL_TYPES
        ]
        if incident_entries:
            excerpts = [
                f"[{e.get('type')}/{e.get('project') or 'fleet'}] {e.get('headline') or e.get('id') or 'entry'}"
                for e in incident_entries[:5]
            ]
            items.append(
                _drift_item(
                    day_stamp=day_stamp,
                    kind="journal-incidents",
                    title=f"Drift: {len(incident_entries)} incident/escalation journal entry(s) in last 7d",
                    summary="Recent driver journal incidents/escalations: " + "; ".join(excerpts),
                    link="https://github.com/agentic-machinery/machinery/issues/3019",
                    projects=("fleet",),
                    urgency="daily",
                    severity="medium",
                    now=current_now,
                )
            )

    # 3. GitHub checks via gh CLI (24h merged PRs/releases, open PR age honoring A1 hold, active milestone)
    cutoff_24h = current_now - timedelta(hours=24)
    stale_cutoff = current_now - timedelta(days=stale_pr_days)
    for project_key, repo_slug in tracked_repos:
        meta["repos_checked"].append(project_key)
        # 3a. Open PRs & age (honoring A1 hold #13700/#13688/#13693/#13696)
        try:
            open_prs = run_gh(
                [
                    "pr",
                    "list",
                    "--repo",
                    repo_slug,
                    "--state",
                    "open",
                    "--limit",
                    "50",
                    "--json",
                    "number,title,createdAt,updatedAt,isDraft,url",
                ]
            )
            if isinstance(open_prs, list):
                stale_prs: list[dict[str, Any]] = []
                for pr in open_prs:
                    if not isinstance(pr, Mapping):
                        continue
                    pr_num = pr.get("number")
                    if isinstance(pr_num, int) and pr_num in held_pr_numbers:
                        meta["held_prs_ignored"].append(f"{repo_slug}#{pr_num}")
                        continue
                    updated = _parse_iso_dt(pr.get("updatedAt") or pr.get("createdAt"))
                    if updated is not None and updated < stale_cutoff:
                        stale_prs.append(dict(pr))
                if stale_prs:
                    nums = ", ".join(f"#{p.get('number')}" for p in stale_prs[:8])
                    items.append(
                        _drift_item(
                            day_stamp=day_stamp,
                            kind=f"stale-prs-{project_key}",
                            title=f"Drift: {len(stale_prs)} stale open PR(s) in {repo_slug}",
                            summary=f"Open PRs untouched >{stale_pr_days}d (excluding A1 held PRs): {nums}.",
                            link=f"https://github.com/{repo_slug}/pulls",
                            projects=(project_key,),
                            urgency="daily",
                            severity="medium",
                            now=current_now,
                        )
                    )
        except Exception as exc:
            errors.append(f"gh-open-prs:{project_key}:{type(exc).__name__}")

        # 3b. 24h merged PRs / releases summary (informational check; records count in metadata)
        try:
            merged_prs = run_gh(
                [
                    "pr",
                    "list",
                    "--repo",
                    repo_slug,
                    "--state",
                    "merged",
                    "--limit",
                    "20",
                    "--json",
                    "number,title,mergedAt,url",
                ]
            )
            if isinstance(merged_prs, list):
                recent_merged = [
                    p
                    for p in merged_prs
                    if isinstance(p, Mapping)
                    and (_parse_iso_dt(p.get("mergedAt")) or datetime.min.replace(tzinfo=UTC)) >= cutoff_24h
                ]
                meta[f"merged_24h_{project_key}"] = len(recent_merged)
        except Exception as exc:
            errors.append(f"gh-merged-prs:{project_key}:{type(exc).__name__}")

        # 3c. Active milestone check
        try:
            milestones = run_gh(["api", f"repos/{repo_slug}/milestones?state=open&per_page=10"])
            if isinstance(milestones, list):
                overdue = []
                for ms in milestones:
                    if not isinstance(ms, Mapping):
                        continue
                    due = _parse_iso_dt(ms.get("due_on"))
                    if due is not None and due < current_now and int(ms.get("open_issues") or 0) > 0:
                        overdue.append(str(ms.get("title") or ms.get("number") or "milestone"))
                if overdue:
                    items.append(
                        _drift_item(
                            day_stamp=day_stamp,
                            kind=f"overdue-milestone-{project_key}",
                            title=f"Drift: overdue open milestone(s) in {repo_slug}",
                            summary=f"Past-due active milestone(s) with open issues: {', '.join(overdue[:5])}.",
                            link=f"https://github.com/{repo_slug}/milestones",
                            projects=(project_key,),
                            urgency="daily",
                            severity="medium",
                            now=current_now,
                        )
                    )
        except Exception as exc:
            errors.append(f"gh-milestones:{project_key}:{type(exc).__name__}")

    status: CollectorStatus = (
        "ok"
        if not errors
        else ("degraded" if meta["monitor_ok"] or meta["alerts_ok"] or meta["journal_entries"] > 0 else "error")
    )
    return CollectorResult(
        collector="drift",
        status=status,
        items=tuple(items),
        errors=tuple(errors),
        metadata=meta,
    )

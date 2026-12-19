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
JournalReader = Callable[[datetime], list[dict[str, Any]] | None]
GhCommandRunner = Callable[[Sequence[str]], Any]


def _default_monitor_orient(monitor_url: str = DEFAULT_MONITOR_URL, timeout: float = 5.0) -> dict[str, Any] | None:
    """Read loopback-only Monitor /api/orient?lean=true safely."""
    parsed = urlsplit(monitor_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in {"127.0.0.1", "localhost", "::1"}:
        return None
    port = parsed.port or 8765
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/api/orient?lean=true", headers={"Accept": "application/json"})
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


def _default_journal_reader(since: datetime) -> list[dict[str, Any]] | None:
    """Read recent journal items via lu-driver-state CLI."""
    cli = resolve_safe_executable(os.environ.get("LU_DRIVER_STATE_CLI")) or resolve_safe_executable("lu-driver-state")
    if not cli:
        return None
    since_iso = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        proc = run_checked_command(
            cli,
            ["journal", "list", "--json", "--since", since_iso],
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
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("entries"), list):
        return [row for row in payload["entries"] if isinstance(row, dict)]
    return None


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
    journal_reader: JournalReader | None = None,
    gh_runner: GhCommandRunner | None = None,
    tracked_repos: Sequence[tuple[str, str]] = DEFAULT_TRACKED_REPOS,
    held_pr_numbers: frozenset[int] = A1_HELD_PR_NUMBERS,
    stale_pr_days: int = STALE_PR_DAYS,
    now: datetime | None = None,
) -> CollectorResult:
    """Run read-only drift checks against Monitor orient, driver journal, and GitHub state."""
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    day_stamp = current_now.strftime("%Y%m%d")
    read_orient = monitor_reader or _default_monitor_orient
    read_journal = journal_reader or _default_journal_reader
    run_gh = gh_runner or _default_gh_runner

    items: list[IntakeItem] = []
    errors: list[str] = []
    meta: dict[str, Any] = {
        "monitor_ok": False,
        "journal_entries": 0,
        "repos_checked": [],
        "held_prs_ignored": [],
    }

    # 1. Monitor /api/orient?lean=true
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
        # Check open alerts, hardening service health, or release drift in orient payload.
        alerts = orient.get("alerts") or orient.get("open_alerts") or []
        if isinstance(alerts, list) and alerts:
            items.append(
                _drift_item(
                    day_stamp=day_stamp,
                    kind="monitor-open-alerts",
                    title=f"Drift: {len(alerts)} active Monitor alert(s)",
                    summary=f"Monitor /api/orient reported {len(alerts)} active alert(s): "
                    + ", ".join(str(a.get("name") or a.get("kind") or "alert") if isinstance(a, Mapping) else str(a) for a in alerts[:5]),
                    link="https://github.com/agentic-machinery/machinery/issues/3019",
                    projects=("fleet",),
                    urgency="urgent",
                    severity="high",
                    now=current_now,
                    active_exposure=True,
                )
            )
        release = orient.get("release")
        if isinstance(release, Mapping) and release.get("behind_main") is True:
            installed_rel = str(release.get("installed") or "unknown")
            main_sha = str(release.get("main_head") or "unknown")[:12]
            items.append(
                _drift_item(
                    day_stamp=day_stamp,
                    kind="release-behind-main",
                    title=f"Drift: installed release {installed_rel} behind main",
                    summary=f"Installed machinery release ({installed_rel}) lags main ({main_sha}).",
                    link="https://github.com/agentic-machinery/machinery/releases",
                    projects=("machinery",),
                    urgency="daily",
                    severity="medium",
                    now=current_now,
                )
            )
        git_hygiene = orient.get("git_hygiene") or orient.get("public_git_hygiene")
        if isinstance(git_hygiene, Mapping):
            dirty_count = int(git_hygiene.get("residue_count") or git_hygiene.get("dirty_count") or 0)
            if dirty_count > 0:
                items.append(
                    _drift_item(
                        day_stamp=day_stamp,
                        kind="public-git-hygiene",
                        title=f"Drift: {dirty_count} git hygiene residue item(s)",
                        summary=f"Monitor git hygiene reported {dirty_count} leftover worktree/branch item(s).",
                        link="https://github.com/agentic-machinery/machinery/issues/3019",
                        projects=("fleet",),
                        urgency="daily",
                        severity="medium",
                        now=current_now,
                    )
                )

    # 2. lu-driver-state journal list --json --since <7d>
    journal_since = current_now - timedelta(days=7)
    journal_entries = read_journal(journal_since)
    if journal_entries is None:
        errors.append("journal:unavailable")
    else:
        meta["journal_entries"] = len(journal_entries)
        blocked_entries = [
            e for e in journal_entries if str(e.get("status") or "").lower() in {"blocked", "escalated", "failed"}
        ]
        if blocked_entries:
            items.append(
                _drift_item(
                    day_stamp=day_stamp,
                    kind="journal-blocked",
                    title=f"Drift: {len(blocked_entries)} blocked/escalated journal item(s) in last 7d",
                    summary="Recent blocked/escalated driver journal entries: "
                    + "; ".join(str(e.get("alias") or e.get("id") or "entry") for e in blocked_entries[:5]),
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

    status: CollectorStatus = "ok" if not errors else ("degraded" if meta["monitor_ok"] or meta["journal_entries"] > 0 else "error")
    return CollectorResult(
        collector="drift",
        status=status,
        items=tuple(items),
        errors=tuple(errors),
        metadata=meta,
    )

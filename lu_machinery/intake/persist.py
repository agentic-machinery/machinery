"""Idempotent news_store persistence and single HIGH-impact Fleet Comms CTO alerting."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.control_plane import news_store
from lu_machinery.intake.http_safe import resolve_safe_executable, run_checked_command
from lu_machinery.intake.models import IntakeItem, TriageVerdict, safe_summary, scrub_opsec_text

NEWS_STORE_CLI_ENV = "LU_NEWS_STORE_CLI"
DEFAULT_CTO_RECIPIENT = "claude-cto"
DEFAULT_ALERT_CHANNEL = "cto"
DEFAULT_ALERT_SENDER = "daily-intake"

CtoPublisher = Callable[[str, str], dict[str, Any]]
DirectAddFn = Callable[..., dict[str, Any]]


def _resolve_news_cli(explicit_cli: str | None = None) -> str | None:
    raw = explicit_cli if explicit_cli is not None else os.environ.get(NEWS_STORE_CLI_ENV)
    return resolve_safe_executable(raw)


def _normalize_valid_projects(projects: Sequence[str]) -> list[str]:
    """Ensure every project tag is accepted by news_store.validate_projects, falling back to ['fleet']."""
    valid: list[str] = []
    for raw in projects:
        try:
            checked = news_store.validate_projects([raw])
        except ValueError:
            continue
        for key in checked:
            if key not in valid:
                valid.append(key)
    return valid if valid else ["fleet"]


def _urgency_from_verdict(item: IntakeItem, verdict: TriageVerdict | None) -> str:
    if verdict is None:
        return item.urgency if item.urgency in news_store.NEWS_URGENCIES else "daily"
    if verdict.impact == "HIGH":
        return "urgent"
    if item.urgency == "urgent":
        return "urgent"
    return "daily"


def _summary_with_verdict(item: IntakeItem, verdict: TriageVerdict | None) -> str:
    if verdict is None:
        return safe_summary(item.summary)
    combined = (
        f"[{verdict.impact} | affects_us={verdict.affects_us} | via {verdict.model}] "
        f"{verdict.one_line_summary} | Next: {verdict.suggested_action}"
    )
    if item.summary:
        combined = f"{combined}\n{item.summary}"
    return safe_summary(combined)


def fetch_existing_event_keys(
    *,
    conn: Any | None = None,
    news_cli: str | None = None,
    timeout: float = 10.0,
) -> set[str]:
    """Best-effort read of recent news_store event_keys so LLM triage runs only on unseen items."""
    if conn is not None:
        try:
            payload = news_store.list_news(conn, limit=100, offset=0)
            return {
                str(entry["event_key"])
                for entry in payload.get("entries") or ()
                if isinstance(entry, Mapping) and isinstance(entry.get("event_key"), str)
            }
        except Exception:
            return set()

    cli = _resolve_news_cli(news_cli)
    if cli is not None:
        try:
            proc = run_checked_command(cli, ["list", "--json", "--limit", "100"], timeout=timeout)
            if proc.returncode == 0 and proc.stdout.strip():
                payload = json_depth.loads(proc.stdout, max_depth=16)
                if isinstance(payload, Mapping) and isinstance(payload.get("entries"), list):
                    return {
                        str(entry["event_key"])
                        for entry in payload["entries"]
                        if isinstance(entry, Mapping) and isinstance(entry.get("event_key"), str)
                    }
        except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError, TypeError):
            return set()
        return set()

    status, env_payload = news_store.list_news_from_env(limit=100, offset=0)
    if status == "available" and isinstance(env_payload, Mapping):
        return {
            str(entry["event_key"])
            for entry in env_payload.get("entries") or ()
            if isinstance(entry, Mapping) and isinstance(entry.get("event_key"), str)
        }
    return set()


def _persist_via_cli(
    cli: str,
    *,
    event_key: str,
    title: str,
    link: str,
    extra_links: Sequence[str],
    source: str,
    topic: str,
    projects: Sequence[str],
    urgency: str,
    summary: str,
    published_at: datetime | None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    argv = [
        cli,
        "add",
        "--event-key",
        event_key,
        "--title",
        title,
        "--link",
        link,
        "--source",
        source,
        "--topic",
        topic,
        "--urgency",
        urgency,
        "--summary",
        summary,
    ]
    for proj in projects:
        argv.extend(["--project", proj])
    for extra in extra_links[: news_store.MAX_EXTRA_LINKS]:
        argv.extend(["--extra-link", extra])
    if published_at is not None:
        argv.extend(["--published-at", published_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")])

    proc = run_checked_command(argv[0], argv[1:], timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"news_cli_exit_{proc.returncode}")
    parsed = json_depth.loads(proc.stdout, max_depth=16)
    if not isinstance(parsed, dict):
        raise RuntimeError("news_cli_non_object_json")
    return parsed


def persist_items(
    items: Sequence[IntakeItem],
    verdicts: Mapping[str, TriageVerdict],
    *,
    dry_run: bool = False,
    conn: Any | None = None,
    news_cli: str | None = None,
    direct_add_fn: DirectAddFn | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Idempotently persist triaged IntakeItems via LU_NEWS_STORE_CLI or news_store.add_news."""
    created = 0
    updated = 0
    skipped = 0
    errors: list[str] = []
    persisted: list[dict[str, Any]] = []

    resolved_cli = _resolve_news_cli(news_cli)

    opened_conn: Any | None = None
    active_conn = conn
    if not dry_run and active_conn is None and resolved_cli is None and direct_add_fn is None:
        try:
            opened_conn = news_store.connect()
            active_conn = opened_conn
        except Exception as exc:
            return {
                "dry_run": False,
                "backend": "unavailable",
                "created": 0,
                "updated": 0,
                "skipped": len(items),
                "errors": [f"news_store_unavailable:{type(exc).__name__}"],
                "items": [],
            }

    backend = (
        "dry-run"
        if dry_run
        else (
            "direct-seam"
            if direct_add_fn is not None
            else ("news-cli" if resolved_cli is not None and active_conn is None else "postgres")
        )
    )

    try:
        for item in items:
            verdict = verdicts.get(item.event_key)
            projects = _normalize_valid_projects(item.projects)
            urgency = _urgency_from_verdict(item, verdict)
            summary = _summary_with_verdict(item, verdict)
            title = scrub_opsec_text(item.title, field_path="title")
            topic = item.topic if item.topic in news_store.NEWS_TOPICS else "security"

            try:
                validated = news_store._validate_add_fields(
                    event_key=item.event_key,
                    title=title,
                    link=item.link,
                    extra_links=item.extra_links,
                    source=item.source,
                    topic=topic,
                    projects=projects,
                    urgency=urgency,
                    summary=summary,
                    archived_quote="",
                    judged_by=None,
                    disposition="pending",
                )
            except ValueError as exc:
                skipped += 1
                errors.append(f"{item.event_key}:validation:{exc}")
                continue

            if dry_run:
                persisted.append(
                    {
                        "event_key": validated["event_key"],
                        "topic": validated["topic"],
                        "projects": validated["projects"],
                        "urgency": validated["urgency"],
                        "title": validated["title"],
                        "link": validated["link"],
                        "created": None,
                    }
                )
                continue

            try:
                if direct_add_fn is not None:
                    res = direct_add_fn(
                        active_conn,
                        event_key=validated["event_key"],
                        title=validated["title"],
                        link=validated["link"],
                        extra_links=validated["extra_links"],
                        source=validated["source"],
                        topic=validated["topic"],
                        projects=validated["projects"],
                        urgency=validated["urgency"],
                        summary=validated["summary"],
                        published_at=item.published_at,
                        disposition="pending",
                    )
                elif active_conn is not None:
                    res = news_store.add_news(
                        active_conn,
                        event_key=validated["event_key"],
                        title=validated["title"],
                        link=validated["link"],
                        extra_links=validated["extra_links"],
                        source=validated["source"],
                        topic=validated["topic"],
                        projects=validated["projects"],
                        urgency=validated["urgency"],
                        summary=validated["summary"],
                        published_at=item.published_at,
                        disposition="pending",
                    )
                else:
                    assert resolved_cli is not None
                    res = _persist_via_cli(
                        resolved_cli,
                        event_key=validated["event_key"],
                        title=validated["title"],
                        link=validated["link"],
                        extra_links=validated["extra_links"],
                        source=validated["source"],
                        topic=validated["topic"],
                        projects=validated["projects"],
                        urgency=validated["urgency"],
                        summary=validated["summary"],
                        published_at=item.published_at,
                        timeout=timeout,
                    )
                was_created = bool(res.get("created", False))
                if was_created:
                    created += 1
                else:
                    updated += 1
                persisted.append(
                    {
                        "event_key": validated["event_key"],
                        "topic": validated["topic"],
                        "projects": validated["projects"],
                        "urgency": validated["urgency"],
                        "created": was_created,
                        "id": (res.get("item") or {}).get("id") if isinstance(res.get("item"), Mapping) else None,
                    }
                )
            except Exception as exc:
                skipped += 1
                errors.append(f"{item.event_key}:persist:{type(exc).__name__}")
        if opened_conn is not None:
            opened_conn.commit()
    finally:
        if opened_conn is not None:
            opened_conn.close()

    return {
        "dry_run": dry_run,
        "backend": backend,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "items": persisted,
    }


def _default_cto_publisher(body: str, idempotency_key: str) -> dict[str, Any]:
    """Publish one concise alert to claude-cto via Fleet Comms CLI."""
    argv = [
        sys.executable,
        "-I",
        "-m",
        "lu_machinery.fleet_comms",
        "channel",
        "publish",
        DEFAULT_ALERT_CHANNEL,
        "-",
        "--sender",
        DEFAULT_ALERT_SENDER,
        "--source",
        "intake",
        "--recipient",
        DEFAULT_CTO_RECIPIENT,
        "--idempotency-key",
        idempotency_key,
    ]
    proc = run_checked_command(argv[0], argv[1:], input_text=body, timeout=20.0)
    if proc.returncode != 0:
        raise RuntimeError(f"fleet_comms_exit_{proc.returncode}")
    if not proc.stdout.strip():
        return {"published": True}
    parsed = json_depth.loads(proc.stdout, max_depth=16)
    return parsed if isinstance(parsed, dict) else {"published": True}


def select_high_impact_items(
    items: Sequence[IntakeItem],
    verdicts: Mapping[str, TriageVerdict],
) -> list[tuple[IntakeItem, TriageVerdict | None]]:
    """Return items warranting a CTO alert: HIGH triage impact, active exposure, or urgent drift."""
    high: list[tuple[IntakeItem, TriageVerdict | None]] = []
    for item in items:
        verdict = verdicts.get(item.event_key)
        is_high = (
            (verdict is not None and verdict.impact == "HIGH")
            or item.active_exposure
            or item.in_kev
            or (item.collector == "drift" and item.urgency == "urgent")
        )
        if is_high:
            high.append((item, verdict))
    return high


def alert_cto_if_high(
    items: Sequence[IntakeItem],
    verdicts: Mapping[str, TriageVerdict],
    *,
    dry_run: bool = False,
    publisher: CtoPublisher | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Send ONE concise Fleet Comms alert to claude-cto ONLY when HIGH-impact items exist."""
    high_items = select_high_impact_items(items, verdicts)
    if not high_items:
        return {"sent": False, "reason": "no_high_impact_items", "high_count": 0}

    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    day_stamp = current_now.strftime("%Y%m%d")
    keys_sorted = sorted(item.event_key for item, _ in high_items)
    digest = hashlib.sha256(",".join(keys_sorted).encode("utf-8")).hexdigest()[:12]
    idempotency_key = f"intake-high-{day_stamp}-{digest}"

    lines = [
        f"Daily intake HIGH-impact alert ({len(high_items)} item(s), {day_stamp}):",
    ]
    for item, verdict in high_items[:10]:
        summary = verdict.one_line_summary if verdict else item.title
        action = verdict.suggested_action if verdict else "Review in news store [proposal - awaiting security review]."
        lines.append(
            f"- [{item.collector}] {item.event_key}: {scrub_opsec_text(summary)} "
            f"(action: {scrub_opsec_text(action)}) {item.link}"
        )
    if len(high_items) > 10:
        lines.append(f"... plus {len(high_items) - 10} more HIGH-impact item(s) in /api/news.")
    body = "\n".join(lines) + "\n"

    if dry_run:
        return {
            "sent": False,
            "reason": "dry_run",
            "high_count": len(high_items),
            "idempotency_key": idempotency_key,
            "preview": body,
        }

    pub = publisher or _default_cto_publisher
    try:
        receipt = pub(body, idempotency_key)
    except Exception as exc:
        return {
            "sent": False,
            "reason": f"publish_failed:{type(exc).__name__}",
            "high_count": len(high_items),
            "idempotency_key": idempotency_key,
        }
    return {
        "sent": True,
        "recipient": DEFAULT_CTO_RECIPIENT,
        "high_count": len(high_items),
        "idempotency_key": idempotency_key,
        "receipt": receipt,
    }

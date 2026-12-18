"""Loopback-only read API for project news and security advisories (GET /api/news)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.api import panel_values
from lu_machinery.api.config import MonitorProjects, monitor_projects
from lu_machinery.api.git_hygiene_router import confirmed_public_by_key
from lu_machinery.api.journal_router import (
    _DEFAULT_LIMIT,
    _DEFAULT_SINCE,
    _JSON_MAX_DEPTH,
    _MAX_LIMIT,
    _MAX_OFFSET,
    _NO_STORE_HEADERS,
    _SINCE_WINDOWS,
    DRIVER_STATE_CLI_ENV,
    _is_non_negative_int,
    _is_positive_int,
    _is_utf8_str,
    _monitor_journal_projects,
    _parse_bounded_int,
    _parse_rfc3339,
    _project_catalog,
    _reject_json_constant,
    _validate_safe_url,
)
from lu_machinery.api.journal_router import (
    _resolve_cli as _resolve_driver_state_cli,
)
from lu_machinery.api.panel_values import isoformat_z as _isoformat_z
from lu_machinery.api.runtime_router import local_body_read_refusal_response
from lu_machinery.common import json_depth
from lu_machinery.control_plane import news_store

router = APIRouter()
RESPONSE_SCHEMA_VERSION = news_store.NEWS_SCHEMA_VERSION
NEWS_STORE_CLI_ENV = "LU_NEWS_STORE_CLI"
DRIVER_STATE_DSN_ENV = "LU_DRIVER_STATE_DSN"
NEWS_CLI_TIMEOUT_S = 10.0
NEWS_FRESHNESS_BOUND_S = 60.0
_TOPIC_CANONICAL = {name: name for name in news_store.NEWS_TOPICS}
_URGENCY_CANONICAL = {name: name for name in news_store.NEWS_URGENCIES}


def _resolve_news_cli() -> str | None:
    raw = os.environ.get(NEWS_STORE_CLI_ENV)
    if not raw or not raw.strip() or raw != raw.strip() or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    return shutil.which(raw)


def _validate_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    entry_id = raw.get("id")
    published_at = panel_values.timestamp(raw.get("published_at"))
    fetched_at = panel_values.timestamp(raw.get("fetched_at"))
    updated_at = panel_values.timestamp(raw.get("updated_at")) if raw.get("updated_at") is not None else fetched_at
    archived_raw = raw.get("archived_at")
    archived_at = None if archived_raw is None else panel_values.timestamp(archived_raw)
    topic, urgency, projects_raw, extra_raw, keep = (
        raw.get("topic"), raw.get("urgency"), raw.get("projects"), raw.get("extra_links"), raw.get("keep_forever")
    )
    if (
        not _is_positive_int(entry_id) or published_at is None or fetched_at is None or updated_at is None
        or (archived_raw is not None and archived_at is None)
        or not isinstance(topic, str) or topic not in _TOPIC_CANONICAL
        or not isinstance(urgency, str) or urgency not in _URGENCY_CANONICAL
        or not isinstance(projects_raw, list) or not projects_raw
        or not isinstance(extra_raw, list) or len(extra_raw) > news_store.MAX_EXTRA_LINKS
        or not isinstance(keep, bool)
    ):
        return None
    projects: list[str] = []
    for proj in projects_raw:
        if not _is_utf8_str(proj) or not proj or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in proj):
            return None
        if proj not in projects:
            projects.append(proj)
    link = _validate_safe_url(raw.get("link"))
    if link is None:
        return None
    extra_links: list[str] = []
    for u in extra_raw:
        safe = _validate_safe_url(u)
        if safe is None:
            return None
        if safe != link and safe not in extra_links:
            extra_links.append(safe)
    try:
        event_key = news_store.validate_event_key(raw.get("event_key"))
        title = news_store.sanitize_plain_text(raw.get("title"), field="title", max_len=news_store.MAX_TITLE_LEN)
        source = news_store.sanitize_plain_text(raw.get("source"), field="source", max_len=80)
        summary = news_store.sanitize_plain_text(raw.get("summary", ""), field="summary", max_len=news_store.MAX_SUMMARY_LEN, allow_empty=True, multiline=True)
        quote = news_store.sanitize_plain_text(raw.get("archived_quote", ""), field="archived_quote", max_len=news_store.MAX_QUOTE_LEN, allow_empty=True, multiline=True)
        disposition = news_store.validate_disposition(raw.get("disposition"))
        judged_raw = raw.get("judged_by")
        judged_by = None if judged_raw is None else news_store.sanitize_plain_text(judged_raw, field="judged_by", max_len=80)
    except ValueError:
        return None
    return {
        "id": entry_id, "event_key": event_key, "title": title, "link": link, "extra_links": extra_links,
        "source": source, "published_at": published_at, "fetched_at": fetched_at, "updated_at": updated_at,
        "summary": summary, "archived_quote": quote, "archived_at": archived_at,
        "topic": _TOPIC_CANONICAL[topic], "projects": projects, "urgency": _URGENCY_CANONICAL[urgency],
        "judged_by": judged_by, "disposition": disposition, "keep_forever": keep, "untrusted_external_data": True,
    }


def _parse_news_dict(parsed: Any) -> tuple[int, int | None, list[dict[str, Any]]] | None:
    if not isinstance(parsed, dict) or parsed.get("schema") != RESPONSE_SCHEMA_VERSION:
        return None
    total, latest_id, raw_entries = parsed.get("total"), parsed.get("latest_id"), parsed.get("entries")
    if (
        not _is_non_negative_int(total)
        or (latest_id is not None and not _is_positive_int(latest_id))
        or not isinstance(raw_entries, list) or len(raw_entries) > total or (raw_entries and latest_id is None)
    ):
        return None
    entries: list[dict[str, Any]] = []
    for item in raw_entries:
        validated = _validate_entry(item)
        if validated is None:
            return None
        entries.append(validated)
    return total, latest_id, entries


def _parse_cli_payload(stdout: str) -> tuple[int, int | None, list[dict[str, Any]]] | None:
    try:
        parsed = json_depth.loads(stdout, max_depth=_JSON_MAX_DEPTH, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError, TypeError):
        return None
    return _parse_news_dict(parsed)


def _issue_repo_allowed(disposition: str, allowed_repos: frozenset[str]) -> bool:
    if not disposition.startswith("issue:"):
        return True
    repo_part = disposition[6:].partition("#")[0].lower()
    return repo_part in allowed_repos


def _news_response(
    *, availability: str, observed_at: str, total: int | None, latest_id: int | None, limit: int, offset: int,
    filters: dict[str, Any], projects: list[dict[str, Any]], entries: list[dict[str, Any]],
    monitor: MonitorProjects | None, visible: dict[str, dict[str, Any]] | None,
    allowed_issue_repos: frozenset[str] = frozenset(),
) -> JSONResponse:
    unavailable = availability != "available"
    if unavailable:
        total, latest_id, entries, next_offset = None, None, [], None
    else:
        next_offset = offset + len(entries) if entries and total is not None and offset + len(entries) < total else None
    payload: dict[str, Any] = {
        "response_schema_version": RESPONSE_SCHEMA_VERSION, "availability": availability, "observed_at": observed_at,
        "untrusted_external_data": True, "untrusted_notice": news_store.UNTRUSTED_NOTICE,
        "total": total, "latest_id": latest_id, "limit": limit, "offset": offset, "next_offset": next_offset,
        "filters": filters, "projects": projects, "topics": list(news_store.NEWS_TOPICS),
        "urgencies": list(news_store.NEWS_URGENCIES), "entries": entries,
    }
    if monitor is not None and visible is not None:
        scoped = filters["project"]
        shown = [
            {**entry, "projects": [visible[k]["key"] for k in entry["projects"]]}
            for entry in entries
            if (scoped is None or scoped in entry["projects"])
            and all(k in visible for k in entry["projects"])
            and _issue_repo_allowed(entry["disposition"], allowed_issue_repos)
        ]
        # The CLI filters before counting/paginating; partial is true only if defense-in-depth dropped a row.
        partial = not unavailable and len(shown) != len(entries)
        payload.update({
            "monitor": monitor.catalog(), "projects": list(visible.values()), "entries": shown,
            "filters": {**filters, "project": visible[scoped]["key"] if scoped in visible else None},
            "coverage_partial": partial, "total": None if partial else total,
            "latest_id": max((e["id"] for e in shown), default=None) if partial else latest_id,
            "next_offset": None if partial else next_offset,
        })
    return JSONResponse(
        content=payload,
        headers=panel_values.snapshot_headers(None if unavailable else 0.0, NEWS_FRESHNESS_BOUND_S, unavailable=unavailable),
    )


@router.get("")
def get_news(
    request: Request,
    project: str | None = Query(default=None),
    topic: str | None = Query(default=None),
    urgency: str | None = Query(default=None),
    since: str | None = Query(default=None),
    limit: str | None = Query(default=None),
    offset: str | None = Query(default=None),
    view: str | None = None,
) -> JSONResponse:
    """Read newest-first project news and security advisories via LU_NEWS_STORE_CLI."""
    if (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    for param in ("project", "topic", "urgency", "since", "limit", "offset", "view"):
        if len(request.query_params.getlist(param)) > 1:
            return JSONResponse(status_code=422, content={"detail": f"duplicate_{param}"}, headers=_NO_STORE_HEADERS)
    if view is not None and view != "monitor":
        return JSONResponse(status_code=422, content={"detail": "unknown_view"}, headers=_NO_STORE_HEADERS)

    projects = _project_catalog()
    monitor = monitor_projects() if view == "monitor" else None
    visible = _monitor_journal_projects(
        projects, monitor, confirmed_public_by_key(ctx) if (ctx := getattr(request.app.state, "ctx", None)) is not None else frozenset()
    ) if monitor is not None else None
    allowed_issue_repos = frozenset(
        token.lower()
        for k in (visible or ())
        if k != "fleet"
        for token in (k, monitor.active_slugs.get(k) if monitor is not None else None)
        if token
    )
    allowed = {r["key"]: k for k, r in visible.items()} if visible is not None else {i["key"]: i["key"] for i in projects}

    canonical_project = allowed.get(project) if project is not None else None
    if project is not None and canonical_project is None:
        return JSONResponse(status_code=422, content={"detail": "unknown_project"}, headers=_NO_STORE_HEADERS)
    canonical_topic = _TOPIC_CANONICAL.get(topic) if topic is not None else None
    if topic is not None and canonical_topic is None:
        return JSONResponse(status_code=422, content={"detail": "unknown_topic"}, headers=_NO_STORE_HEADERS)
    canonical_urgency = _URGENCY_CANONICAL.get(urgency) if urgency is not None else None
    if urgency is not None and canonical_urgency is None:
        return JSONResponse(status_code=422, content={"detail": "unknown_urgency"}, headers=_NO_STORE_HEADERS)

    now = datetime.now(UTC)
    observed_at = _isoformat_z(now)
    since_dt: datetime | None
    if since is None or since in _SINCE_WINDOWS:
        since_filter = since or _DEFAULT_SINCE
        since_dt = now - _SINCE_WINDOWS[since_filter]
        since_arg: str | None = _isoformat_z(since_dt)
    elif since == "all":
        since_filter, since_arg, since_dt = "all", None, None
    else:
        parsed_since = _parse_rfc3339(since)
        if parsed_since is None:
            return JSONResponse(status_code=422, content={"detail": "invalid_since"}, headers=_NO_STORE_HEADERS)
        since_dt = parsed_since
        since_filter = _isoformat_z(parsed_since)
        since_arg = since_filter

    ok_limit, parsed_limit = _parse_bounded_int(limit, default=_DEFAULT_LIMIT, minimum=1, maximum=_MAX_LIMIT)
    ok_offset, parsed_offset = _parse_bounded_int(offset, default=0, minimum=0, maximum=_MAX_OFFSET)
    if not ok_limit or parsed_limit is None:
        return JSONResponse(status_code=422, content={"detail": "invalid_limit"}, headers=_NO_STORE_HEADERS)
    if not ok_offset or parsed_offset is None:
        return JSONResponse(status_code=422, content={"detail": "invalid_offset"}, headers=_NO_STORE_HEADERS)

    filters = {"project": canonical_project, "topic": canonical_topic, "urgency": canonical_urgency, "since": since_filter}

    def unavailable(reason: str) -> JSONResponse:
        return _news_response(
            availability=reason, observed_at=observed_at, total=None, latest_id=None, limit=parsed_limit,
            offset=parsed_offset, filters=filters, projects=projects, entries=[], monitor=monitor, visible=visible,
            allowed_issue_repos=allowed_issue_repos,
        )

    cmd_prefix: list[str] | None = None
    explicit_news_env = os.environ.get(NEWS_STORE_CLI_ENV)
    cli = _resolve_news_cli()
    if explicit_news_env is not None:
        if cli is None:
            return unavailable("cli_unavailable")
        cmd_prefix = [cli]
    elif cli is not None:
        cmd_prefix = [cli]
    elif os.environ.get(DRIVER_STATE_CLI_ENV) is not None:
        driver_cli = _resolve_driver_state_cli()
        if driver_cli is None:
            return unavailable("cli_unavailable")
        cmd_prefix = [driver_cli, "news"]
    elif (os.environ.get(DRIVER_STATE_DSN_ENV) or "").strip():
        status, direct_payload = news_store.list_news_from_env(
            project=canonical_project,
            topic=canonical_topic,
            urgency=canonical_urgency,
            since=since_dt,
            limit=parsed_limit,
            offset=parsed_offset,
            visible_projects=list(visible) if visible is not None else None,
            visible_issue_repos=sorted(allowed_issue_repos) if visible is not None else None,
        )
        if status != "available":
            return unavailable(status)
        parsed_payload = _parse_news_dict(direct_payload)
        if parsed_payload is None:
            return unavailable("invalid_payload")
        total, latest_id, entries = parsed_payload
        return _news_response(
            availability="available", observed_at=observed_at, total=total, latest_id=latest_id, limit=parsed_limit,
            offset=parsed_offset, filters=filters, projects=projects, entries=entries, monitor=monitor, visible=visible,
            allowed_issue_repos=allowed_issue_repos,
        )
    else:
        return unavailable("cli_unavailable")

    cmd = [*cmd_prefix, "list", "--json", "--limit", str(parsed_limit), "--offset", str(parsed_offset)]
    for flag, val in (("--project", canonical_project), ("--topic", canonical_topic), ("--urgency", canonical_urgency), ("--since", since_arg)):
        if val is not None:
            cmd.extend([flag, val])
    if visible is not None:
        cmd.append("--visible-only")
        for key in visible:
            cmd.extend(["--visible-project", key])
        for repo_ref in sorted(allowed_issue_repos):
            cmd.extend(["--visible-issue-repo", repo_ref])
    try:
        completed = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=NEWS_CLI_TIMEOUT_S, check=False)  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return unavailable("cli_unavailable")
    if completed.returncode == 3:
        return unavailable("db_unavailable")
    if completed.returncode != 0:
        return unavailable("cli_unavailable")
    parsed_payload = _parse_cli_payload(completed.stdout)
    if parsed_payload is None:
        return unavailable("invalid_payload")
    total, latest_id, entries = parsed_payload
    return _news_response(
        availability="available", observed_at=observed_at, total=total, latest_id=latest_id, limit=parsed_limit,
        offset=parsed_offset, filters=filters, projects=projects, entries=entries, monitor=monitor, visible=visible,
        allowed_issue_repos=allowed_issue_repos,
    )

"""Loopback-only read API for the append-only project journal (JOURNAL-1124)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import unicodedata
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any, TypeGuard
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.api import panel_values, state_helpers
from lu_machinery.api.config import MonitorProjects, monitor_projects
from lu_machinery.api.git_hygiene_router import confirmed_public_by_key
from lu_machinery.api.monitor_context import get_ctx
from lu_machinery.api.panel_values import isoformat_z as _isoformat_z
from lu_machinery.api.runtime_router import local_body_read_refusal_response
from lu_machinery.api.state_helpers import (
    cache_get_or_compute,
    cache_get_or_compute_async,
    cache_get_stored,
    cache_get_with_age,
    cache_retain,
    ctx_scoped_ttl_key,
)
from lu_machinery.common import json_depth
from lu_machinery.orchestration.fleet_repos import FleetRepo, FleetRepoError, load_fleet_repos

router = APIRouter()

RESPONSE_SCHEMA_VERSION = "journal.v1"
DRIVER_STATE_CLI_ENV = "LU_DRIVER_STATE_CLI"
JOURNAL_CLI_TIMEOUT_S = 10.0
JOURNAL_FRESHNESS_BOUND_S = 60.0
JOURNAL_HTTP_TTL_S = 15.0
OWNER_WAITS_HTTP_TTL_S = 15.0
_JOURNAL_HTTP_CACHE_MAX = 32
_JOURNAL_HTTP_CACHE: OrderedDict[tuple[Any, ...], tuple[float, dict[str, Any]]] = OrderedDict()
_JOURNAL_HTTP_CACHE_LOCK = Lock()
_ORIG_SUBPROCESS_RUN = subprocess.run


class _UnstorablePayload(Exception):
    """Typed non-available payload returned directly without storing in the TTL cache."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__("payload unavailable")
        self.payload = payload


def _cli_stamp(cli: str) -> str:
    """Identity + metadata stamp for a resolved CLI executable so swaps invalidate cached reads."""
    try:
        st = os.stat(cli)
    except OSError:
        return cli
    return f"{cli}:{st.st_mtime_ns}:{st.st_size}:{st.st_ino}"


def _owner_waits_http_cache_key(request: Request, cli: str) -> tuple[str, str]:
    ctx = getattr(getattr(request.app, "state", None), "ctx", None)
    stamp = _cli_stamp(cli)
    if ctx is not None and hasattr(ctx, "roots"):
        prefix = ctx_scoped_ttl_key(ctx, "journal", "owner-waits-http")
    else:
        prefix = "journal:owner-waits-http"
    return f"{prefix}:", f"{prefix}:{stamp}"
_JSON_MAX_DEPTH = 32
_INT64_MAX = (1 << 63) - 1
_MAX_OFFSET = 2_147_483_647
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 100
_DEFAULT_SINCE = "7d"

JOURNAL_TYPES: tuple[str, ...] = (
    "decision",
    "landed",
    "applied",
    "started",
    "stopped",
    "incident",
    "escalation",
    "correction",
    "note",
    "compact_recall",
)
COMPACT_RECALL_TYPE = "compact_recall"
_JOURNAL_TYPE_CANONICAL: dict[str, str] = {name: name for name in JOURNAL_TYPES}
_SINCE_WINDOWS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
_ASCII_UINT_RE = re.compile(r"^[0-9]+$")
_RFC3339_RE = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(?:([Zz])|([+-])([0-9]{2}):([0-9]{2}))$"
)
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


def _is_private_repo(repo: FleetRepo) -> bool:
    if repo.visibility is not None:
        return repo.visibility != "public"
    return not repo.role.startswith("public-")


def _project_catalog() -> list[dict[str, Any]]:
    projects: list[dict[str, Any]] = [{"key": "fleet", "label": "Fleet", "private": False}]
    try:
        repos = load_fleet_repos()
    except FleetRepoError:
        return projects
    for repo in repos.values():
        projects.append(
            {
                "key": repo.key,
                "label": repo.local_name,
                "private": _is_private_repo(repo),
            }
        )
    return projects


def _parse_rfc3339(value: str) -> datetime | None:
    match = _RFC3339_RE.fullmatch(value)
    if match is None:
        return None
    year_s, month_s, day_s, hour_s, minute_s, second_s, frac_s, z_flag, sign, tz_h_s, tz_m_s = match.groups()
    if z_flag is None:
        tz_h, tz_m = int(tz_h_s), int(tz_m_s)
        if tz_h > 23 or tz_m > 59:
            return None
        tz_part = f"{sign}{tz_h_s}:{tz_m_s}"
    else:
        tz_part = "+00:00"
    frac_part = ""
    if frac_s is not None:
        frac_part = "." + frac_s[:6].ljust(6, "0")
    canonical = f"{year_s}-{month_s}-{day_s}T{hour_s}:{minute_s}:{second_s}{frac_part}{tz_part}"
    try:
        parsed = datetime.fromisoformat(canonical)
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _parse_bool_flag(raw: str | None) -> tuple[bool, bool]:
    if raw is None:
        return True, False
    if raw in {"true", "1"}:
        return True, True
    if raw in {"false", "0"}:
        return True, False
    return False, False


def _is_compact_recall_entry(entry: dict[str, Any]) -> bool:
    if entry.get("type") == COMPACT_RECALL_TYPE:
        return True
    source_key = entry.get("source_key")
    if isinstance(source_key, str) and source_key.startswith("claude-compact:"):
        return True
    return entry.get("type") == "note" and entry.get("headline") == "Claude compact recall"


def _parse_bounded_int(
    raw: str | None, *, default: int | None, minimum: int, maximum: int
) -> tuple[bool, int | None]:
    if raw is None:
        return True, default
    if not _ASCII_UINT_RE.fullmatch(raw):
        return False, None
    try:
        value = int(raw)
    except ValueError:
        return False, None
    if value < minimum or value > maximum:
        return False, None
    return True, value


def _resolve_cli() -> str | None:
    raw = os.environ.get(DRIVER_STATE_CLI_ENV)
    if not raw or not raw.strip() or raw != raw.strip():
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    return shutil.which(raw)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"unexpected JSON constant: {token}")


def _is_utf8_str(value: Any) -> TypeGuard[str]:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _validate_safe_url(value: Any) -> str | None:
    if not _is_utf8_str(value) or not value or value != value.strip():
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        return None
    return value


def _is_positive_int(value: Any) -> TypeGuard[int]:
    return type(value) is int and 1 <= value <= _INT64_MAX


def _is_non_negative_int(value: Any) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= _INT64_MAX


def _validate_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    entry_id = raw.get("id")
    occurred_at = panel_values.timestamp(raw.get("occurred_at"))
    recorded_at = panel_values.timestamp(raw.get("recorded_at"))
    project = raw.get("project")
    entry_type = raw.get("type")
    headline = raw.get("headline")
    body = raw.get("body")
    links_raw = raw.get("links")
    author_seat = raw.get("author_seat")
    source_key = raw.get("source_key")
    source_item_id = raw.get("source_item_id")
    corrects_id = raw.get("corrects_id")

    if not _is_positive_int(entry_id):
        return None
    if occurred_at is None or recorded_at is None:
        return None
    if not _is_utf8_str(project) or not project or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in project):
        return None
    if not isinstance(entry_type, str) or entry_type not in _JOURNAL_TYPE_CANONICAL:
        return None
    if not _is_utf8_str(headline) or not headline:
        return None
    if not _is_utf8_str(body):
        return None
    if not isinstance(links_raw, list):
        return None
    links: list[dict[str, str]] = []
    for item in links_raw:
        if not isinstance(item, dict):
            return None
        label = item.get("label")
        url = _validate_safe_url(item.get("url"))
        if not _is_utf8_str(label) or not label or url is None:
            return None
        links.append({"label": label, "url": url})
    if not _is_utf8_str(author_seat) or not author_seat:
        return None
    if source_key is not None and not _is_utf8_str(source_key):
        return None
    if source_item_id is not None and not _is_utf8_str(source_item_id):
        return None
    if corrects_id is not None and not _is_positive_int(corrects_id):
        return None

    return {
        "id": entry_id,
        "occurred_at": occurred_at,
        "recorded_at": recorded_at,
        "project": project,
        "type": _JOURNAL_TYPE_CANONICAL[entry_type],
        "headline": headline,
        "body": body,
        "links": links,
        "author_seat": author_seat,
        "source_key": source_key,
        "source_item_id": source_item_id,
        "corrects_id": corrects_id,
    }


def _parse_cli_payload(stdout: str) -> tuple[int, int | None, list[dict[str, Any]]] | None:
    try:
        parsed = json_depth.loads(stdout, max_depth=_JSON_MAX_DEPTH, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("schema") != RESPONSE_SCHEMA_VERSION:
        return None
    total = parsed.get("total")
    latest_id = parsed.get("latest_id")
    raw_entries = parsed.get("entries")
    if not _is_non_negative_int(total):
        return None
    if latest_id is not None and not _is_positive_int(latest_id):
        return None
    if not isinstance(raw_entries, list):
        return None
    if len(raw_entries) > total:
        return None
    if raw_entries and latest_id is None:
        return None

    entries: list[dict[str, Any]] = []
    for item in raw_entries:
        validated = _validate_entry(item)
        if validated is None:
            return None
        entries.append(validated)
    return total, latest_id, entries


def _journal_payload(
    *,
    availability: str,
    observed_at: str,
    total: int | None,
    latest_id: int | None,
    limit: int,
    offset: int,
    filters: dict[str, Any],
    projects: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    raw_page_count: int | None = None,
    raw_total: int | None = None,
) -> dict[str, Any]:
    unavailable = availability != "available"
    if unavailable:
        total = None
        latest_id = None
        entries = []
        next_offset = None
    else:
        page_count = len(entries) if raw_page_count is None else raw_page_count
        cursor_total = total if raw_total is None else raw_total
        next_offset = offset + page_count if page_count > 0 and cursor_total is not None and offset + page_count < cursor_total else None

    return {
        "response_schema_version": RESPONSE_SCHEMA_VERSION,
        "availability": availability,
        "observed_at": observed_at,
        "total": total,
        "latest_id": latest_id,
        "limit": limit,
        "offset": offset,
        "next_offset": next_offset,
        "filters": filters,
        "projects": projects,
        "entries": entries,
    }


def _monitor_journal_projects(
    projects: list[dict[str, Any]], monitor: MonitorProjects, confirmed: frozenset[tuple[str, str]],
) -> dict[str, dict[str, Any]]:
    named_keys = {project.key for project in monitor.named.values()}
    result = {}
    for row in projects:
        key = row["key"]
        if key == "fleet":
            result[key] = {"key": "repo:fleet" if key in named_keys else key, "label": "Fleet", "private": False}
            continue
        if row["private"] or key in monitor.hidden:
            continue
        slug = monitor.active_slugs.get(key)
        if slug is None or (key, slug) not in confirmed:
            continue
        if project := monitor.named.get(key):
            projected = {**row, "key": project.key, "label": project.name}
            if project_key := monitor.public_key(key, slug, "journal"):
                projected["project_key"] = project_key
        else:
            projected = {**row, "key": f"repo:{key}" if key in named_keys else key}
        result[key] = projected
    order = {key: index for index, key in enumerate(monitor.named)}
    return dict(sorted(result.items(), key=lambda item: order.get(item[0], len(order))))


def _journal_response(
    payload: dict[str, Any], age: float, monitor: MonitorProjects | None, projects: dict[str, dict[str, Any]] | None,
) -> JSONResponse:
    unavailable = payload["availability"] != "available"
    if monitor is not None and projects is not None:
        scoped = payload["filters"]["project"]
        entries = [
            {**entry, "project": project["key"], "project_key": project.get("project_key")}
            for entry in payload["entries"]
            if (scoped is None or entry["project"] == scoped)
            and (project := projects.get(entry["project"])) is not None
        ]
        # The CLI paginates before presentation. Keep its cursor, but withhold the
        # all-repository total and watermark when they include excluded projects.
        partial = not unavailable and (
            len(entries) != len(payload["entries"])
            or (scoped is None and payload["total"] != 0 and len(projects) != len(payload["projects"]))
        )
        payload = {
            **payload, "monitor": monitor.catalog(), "projects": list(projects.values()), "entries": entries,
            "filters": {**payload["filters"], "project": projects[scoped]["key"] if scoped in projects else None},
            "coverage_partial": partial,
            "total": None if partial else payload["total"],
            "latest_id": max((entry["id"] for entry in entries), default=None) if partial else payload["latest_id"],
        }
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        None if unavailable else age, JOURNAL_FRESHNESS_BOUND_S, unavailable=unavailable,
    ))


@router.get("")
def get_journal(
    request: Request,
    project: str | None = Query(default=None),
    type: str | None = Query(default=None),
    since: str | None = Query(default=None),
    after_id: str | None = Query(default=None),
    limit: str | None = Query(default=None),
    offset: str | None = Query(default=None),
    include_telemetry: str | None = Query(default=None),
    view: str | None = None,
) -> JSONResponse:
    """Read newest-first project journal entries via the configured driver-state CLI."""
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal

    for param_name in ("project", "type", "since", "after_id", "limit", "offset", "include_telemetry", "view"):
        if len(request.query_params.getlist(param_name)) > 1:
            return JSONResponse(
                status_code=422,
                content={"detail": f"duplicate_{param_name}"},
                headers=_NO_STORE_HEADERS,
            )

    projects = _project_catalog()
    monitor = monitor_projects() if view == "monitor" else None
    visible_projects = None
    if monitor is not None:
        ctx = getattr(request.app.state, "ctx", None)
        confirmed = confirmed_public_by_key(ctx) if ctx is not None else frozenset()
        visible_projects = _monitor_journal_projects(projects, monitor, confirmed)
    allowed_projects = ({row["key"]: key for key, row in visible_projects.items()}
                        if visible_projects is not None else {item["key"]: item["key"] for item in projects})

    canonical_project: str | None = None
    if project is not None:
        canonical_project = allowed_projects.get(project)
        if canonical_project is None:
            return JSONResponse(status_code=422, content={"detail": "unknown_project"}, headers=_NO_STORE_HEADERS)

    canonical_type: str | None = None
    if type is not None:
        canonical_type = _JOURNAL_TYPE_CANONICAL.get(type)
        if canonical_type is None:
            return JSONResponse(status_code=422, content={"detail": "unknown_type"}, headers=_NO_STORE_HEADERS)

    now = datetime.now(UTC)
    observed_at = _isoformat_z(now)

    since_filter: str
    since_cli_arg: str | None
    if since is None:
        since_filter = _DEFAULT_SINCE
        since_cli_arg = _isoformat_z(now - _SINCE_WINDOWS[_DEFAULT_SINCE])
    elif since == "all":
        since_filter = "all"
        since_cli_arg = None
    elif since in _SINCE_WINDOWS:
        since_filter = since
        since_cli_arg = _isoformat_z(now - _SINCE_WINDOWS[since])
    else:
        parsed_since = _parse_rfc3339(since)
        if parsed_since is None:
            return JSONResponse(status_code=422, content={"detail": "invalid_since"}, headers=_NO_STORE_HEADERS)
        since_filter = _isoformat_z(parsed_since)
        since_cli_arg = since_filter

    ok_after, parsed_after_id = _parse_bounded_int(after_id, default=None, minimum=0, maximum=_INT64_MAX)
    if not ok_after:
        return JSONResponse(status_code=422, content={"detail": "invalid_after_id"}, headers=_NO_STORE_HEADERS)
    ok_limit, parsed_limit = _parse_bounded_int(limit, default=_DEFAULT_LIMIT, minimum=1, maximum=_MAX_LIMIT)
    if not ok_limit or parsed_limit is None:
        return JSONResponse(status_code=422, content={"detail": "invalid_limit"}, headers=_NO_STORE_HEADERS)
    ok_offset, parsed_offset = _parse_bounded_int(offset, default=0, minimum=0, maximum=_MAX_OFFSET)
    if not ok_offset or parsed_offset is None:
        return JSONResponse(status_code=422, content={"detail": "invalid_offset"}, headers=_NO_STORE_HEADERS)
    ok_telemetry, parsed_include_telemetry = _parse_bool_flag(include_telemetry)
    if not ok_telemetry:
        return JSONResponse(
            status_code=422, content={"detail": "invalid_include_telemetry"}, headers=_NO_STORE_HEADERS
        )

    filters: dict[str, Any] = {
        "project": canonical_project,
        "type": canonical_type,
        "since": since_filter,
        "after_id": parsed_after_id,
    }
    if parsed_include_telemetry:
        filters["include_telemetry"] = True

    def respond(availability: str) -> JSONResponse:
        return _journal_response(_journal_payload(
            availability=availability, observed_at=observed_at, total=None, latest_id=None,
            limit=parsed_limit, offset=parsed_offset, filters=filters, projects=projects, entries=[],
        ), 0.0, monitor, visible_projects)

    cli = _resolve_cli()
    if cli is None:
        return respond("cli_unavailable")

    cacheable = (
        subprocess.run is _ORIG_SUBPROCESS_RUN
        and (since is None or since == "all" or since in _SINCE_WINDOWS)
        and parsed_after_id is None
        and parsed_offset == 0
    )
    cache_key: tuple[Any, ...] | None = None
    if cacheable:
        cache_key = (
            _cli_stamp(cli),
            canonical_project,
            canonical_type,
            since_filter,
            parsed_limit,
            parsed_include_telemetry,
            tuple((p["key"], p["label"], p["private"]) for p in projects),
        )
        now_mono = state_helpers._ttl_clock()
        with _JOURNAL_HTTP_CACHE_LOCK:
            cached = _JOURNAL_HTTP_CACHE.get(cache_key)
            if cached is not None and (now_mono - cached[0]) < JOURNAL_HTTP_TTL_S:
                _JOURNAL_HTTP_CACHE.move_to_end(cache_key)
                age_s = max(0.0, now_mono - cached[0])
                return _journal_response(cached[1], age_s, monitor, visible_projects)

    cmd = [cli, "journal", "list", "--json", "--limit", str(parsed_limit), "--offset", str(parsed_offset)]
    if canonical_project is not None:
        cmd.extend(["--project", canonical_project])
    if canonical_type is not None:
        cmd.extend(["--type", canonical_type])
    if since_cli_arg is not None:
        cmd.extend(["--since", since_cli_arg])
    if parsed_after_id is not None:
        cmd.extend(["--after-id", str(parsed_after_id)])
    if parsed_include_telemetry:
        cmd.append("--include-telemetry")

    try:
        completed = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=JOURNAL_CLI_TIMEOUT_S,
            check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return respond("cli_unavailable")

    if completed.returncode == 3:
        return respond("db_unavailable")

    if completed.returncode != 0:
        return respond("cli_unavailable")

    parsed_payload = _parse_cli_payload(completed.stdout)
    if parsed_payload is None:
        return respond("invalid_payload")

    total, latest_id, entries = parsed_payload
    raw_total = total
    raw_page_count = len(entries)
    if not parsed_include_telemetry and canonical_type != COMPACT_RECALL_TYPE:
        # Defense-in-depth: hide compact-recall telemetry rows even if an older CLI returned them.
        filtered_entries = [entry for entry in entries if not _is_compact_recall_entry(entry)]
        if len(filtered_entries) != len(entries):
            dropped = len(entries) - len(filtered_entries)
            entries = filtered_entries
            total = max(len(entries), total - dropped)
            if not entries and total == 0:
                latest_id = None
            elif entries and (latest_id is None or all(entry["id"] != latest_id for entry in entries)):
                latest_id = max(entry["id"] for entry in entries)
    payload = _journal_payload(
        availability="available",
        observed_at=observed_at,
        total=total,
        latest_id=latest_id,
        limit=parsed_limit,
        offset=parsed_offset,
        filters=filters,
        projects=projects,
        entries=entries,
        raw_page_count=raw_page_count,
        raw_total=raw_total,
    )
    if cache_key is not None:
        now_mono = state_helpers._ttl_clock()
        with _JOURNAL_HTTP_CACHE_LOCK:
            _JOURNAL_HTTP_CACHE[cache_key] = (now_mono, payload)
            _JOURNAL_HTTP_CACHE.move_to_end(cache_key)
            while len(_JOURNAL_HTTP_CACHE) > _JOURNAL_HTTP_CACHE_MAX:
                _JOURNAL_HTTP_CACHE.popitem(last=False)
    return _journal_response(payload, 0.0, monitor, visible_projects)


# ---- Owner waits (#1753): decisions and actions waiting on the owner ----

owner_waits_router = APIRouter()

OWNER_WAITS_SCHEMA_VERSION = "owner_waits.v1"
OWNER_WAIT_CLI_SCHEMA = "owner_wait.v1"
_OWNER_WAIT_MAX_ITEMS = 500
_OWNER_WAIT_TEXT_MAX = 200
_OWNER_WAIT_BLOCKS_MAX = 20
_OWNER_WAIT_LINKS_MAX = 10
_OWNER_WAIT_LINK_LABEL_MAX = 80
_OWNER_WAIT_LINK_URL_MAX = 2048
_LINK_DISALLOWED_UNICODE_CATS = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_HOST_FS_ROOT_PREFIXES = (
    "/home",
    "/users",
    "/volumes",
    "/private",
    "/opt",
    "/srv",
    "/tmp",
    "/var",
    "/etc",
    "/proc",
    "/root",
)
_ITEM_ID_RE = re.compile(r"C-[0-9]{4,}")
_LANE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_REPO_REF_RE = re.compile(r"([a-z0-9][a-z0-9.-]{0,99})#([1-9][0-9]{0,9})")


def _instant(value: Any) -> datetime | None:
    return _parse_rfc3339(value) if isinstance(value, str) else None


def _plain_line(value: Any, *, maximum: int) -> str | None:
    if not _is_utf8_str(value) or not value.strip() or len(value) > maximum:
        return None
    if any(not ch.isprintable() for ch in value):
        return None
    return value


def _project_blocks(refs: Any, repos: dict[str, FleetRepo] | None) -> dict[str, Any] | None:
    """Item IDs and public issue/PR numbers as typed refs; private or unknown repositories as a count."""
    if not isinstance(refs, list) or len(refs) > _OWNER_WAIT_BLOCKS_MAX:
        return None
    items: list[str] = []
    public: list[dict[str, Any]] = []
    private_count = 0
    for ref in refs:
        if not isinstance(ref, str):
            return None
        if _ITEM_ID_RE.fullmatch(ref):
            items.append(ref)
            continue
        match = _REPO_REF_RE.fullmatch(ref)
        if match is None:
            return None
        repo = (repos or {}).get(match.group(1))
        if repo is None or _is_private_repo(repo):
            private_count += 1
            continue
        number = int(match.group(2))
        public.append({"repo": repo.key, "number": number, "url": f"https://github.com/{repo.github}/issues/{number}"})
    return {"items": items, "public": public, "private_count": private_count}


def _validate_owner_wait_link_url(value: Any) -> str | None:
    if not _is_utf8_str(value) or not value or value != value.strip() or len(value) > _OWNER_WAIT_LINK_URL_MAX:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() or ch == "\\" for ch in value):
        return None
    if any(unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in value):
        return None
    if value.startswith("/"):
        if value.startswith("//"):
            return None
        parsed = urlsplit(value)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
            return None
        decoded_path = unquote(parsed.path)
        if "\\" in decoded_path or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS
            for ch in decoded_path
        ):
            return None
        if any(seg in {".", ".."} for seg in parsed.path.split("/")) or any(
            seg in {".", ".."} for seg in decoded_path.split("/")
        ):
            return None
        decoded_lower = decoded_path.lower()
        for prefix in _HOST_FS_ROOT_PREFIXES:
            if decoded_lower == prefix or decoded_lower.startswith(prefix + "/"):
                return None
        return value
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return value


def _project_links(raw_links: Any) -> list[dict[str, str]] | None:
    if not isinstance(raw_links, list) or len(raw_links) > _OWNER_WAIT_LINKS_MAX:
        return None
    links: list[dict[str, str]] = []
    for entry in raw_links:
        if not isinstance(entry, dict):
            return None
        label = _plain_line(entry.get("label"), maximum=_OWNER_WAIT_LINK_LABEL_MAX)
        if label is None or any(unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in label):
            return None
        url = _validate_owner_wait_link_url(entry.get("url"))
        if url is None:
            return None
        links.append({"label": label, "url": url})
    return links


def _is_hidden_github_link(url: str, hidden_slugs: frozenset[str]) -> bool:
    if not hidden_slugs or url.startswith("/"):
        return False
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or (parsed.hostname or "").lower() != "github.com":
        return False
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return False
    return f"{parts[0]}/{parts[1]}".lower() in hidden_slugs


def _parse_owner_wait_payload(
    stdout: str, repos: dict[str, FleetRepo] | None
) -> tuple[str, list[dict[str, Any]]] | None:
    """Validate the whole CLI payload and keep only allowlisted fields; any bad row fails the read."""
    try:
        parsed = json_depth.loads(stdout, max_depth=_JSON_MAX_DEPTH, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError, TypeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("schema") != OWNER_WAIT_CLI_SCHEMA:
        return None
    as_of = _instant(parsed.get("as_of"))
    raw_items = parsed.get("items")
    if as_of is None or not isinstance(raw_items, list) or len(raw_items) > _OWNER_WAIT_MAX_ITEMS:
        return None
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            return None
        item_id = raw.get("id")
        lane = raw.get("lane") if isinstance(raw.get("lane"), str) and _LANE_RE.fullmatch(raw["lane"]) else None
        what = _plain_line(raw.get("what"), maximum=_OWNER_WAIT_TEXT_MAX)
        since = _instant(raw.get("since"))
        blocks = _project_blocks(raw.get("blocks"), repos)
        links = _project_links(raw.get("links", []))
        if not isinstance(item_id, str) or not _ITEM_ID_RE.fullmatch(item_id):
            return None
        if lane is None or what is None or since is None or blocks is None or links is None:
            return None
        # The feed lists open asks only; a resolved row here means the CLI contract changed.
        if raw.get("resolved_at") is not None:
            return None
        items.append(
            {
                "id": item_id,
                "lane": lane,
                "what": what,
                "since": since,
                "blocks": blocks,
                "links": links,
                "resolved_at": None,
            }
        )
    # Oldest first; equal instants keep a stable order by item number.
    items.sort(key=lambda item: (item["since"], len(item["id"]), item["id"]))
    return _isoformat_z(as_of), [{**item, "since": _isoformat_z(item["since"])} for item in items]


def _owner_waits_payload(
    availability: str, observed_at: str, as_of: str | None, items: list[dict[str, Any]]
) -> dict[str, Any]:
    unavailable = availability != "available"
    return {
        "response_schema_version": OWNER_WAITS_SCHEMA_VERSION,
        "availability": availability,
        "observed_at": observed_at,
        "as_of": None if unavailable else as_of,
        "total": None if unavailable else len(items),
        "items": [] if unavailable else items,
    }


def _monitor_owner_waits(
    payload: dict[str, Any], monitor: MonitorProjects, confirmed: frozenset[tuple[str, str]],
) -> dict[str, Any]:
    items = []
    for item in payload["items"]:
        blocks = item["blocks"]
        refs = []
        withheld = 0
        for ref in blocks["public"]:
            key = ref["repo"]
            # The CLI supplied an exact registry key and number. Its default v1 URL
            # may name the older slug of that same repository during a transfer.
            slug = monitor.active_slugs.get(key)
            if slug is None or key in monitor.hidden or (key, slug) not in confirmed:
                withheld += 1
                continue
            project = monitor.named.get(key)
            refs.append({**ref, "repo": project.name if project is not None else key,
                         "url": f"https://github.com/{slug}/issues/{ref['number']}",
                         "project_key": monitor.public_key(key, slug, "owner_waits")})
        is_withheld = bool(withheld or item["lane"] in monitor.hidden)
        raw_links = item.get("links") if isinstance(item.get("links"), list) else []
        visible_links = (
            []
            if is_withheld
            else [
                link
                for link in raw_links
                if isinstance(link, dict)
                and isinstance(link.get("url"), str)
                and not _is_hidden_github_link(link["url"], monitor.hidden_slugs)
            ]
        )
        items.append({
            **item,
            "lane": "Withheld" if is_withheld else item["lane"],
            "what": "Details withheld" if is_withheld else item["what"],
            "links": visible_links,
            "blocks": {**blocks, "public": refs, "withheld_count": withheld},
        })
    return {
        **payload, "items": items, "monitor": monitor.catalog(),
        "covered_project_keys": sorted({
            display_key for key, slug in confirmed if (display_key := monitor.public_key(key, slug, "owner_waits"))
        }),
    }


@owner_waits_router.get("")
async def get_owner_waits(request: Request, view: str | None = None) -> JSONResponse:
    """Read open owner waits on every lane, oldest first, via the configured driver-state CLI."""
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal

    async def respond(payload: dict[str, Any], age: float | None) -> JSONResponse:
        unavailable = payload["availability"] != "available"
        if view == "monitor":
            ctx = getattr(request.app.state, "ctx", None)
            confirmed = await asyncio.to_thread(confirmed_public_by_key, get_ctx(request)) if ctx is not None else frozenset()
            payload = _monitor_owner_waits(payload, await asyncio.to_thread(monitor_projects), confirmed)
        return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
            None if unavailable else age, JOURNAL_FRESHNESS_BOUND_S, unavailable=unavailable,
        ))

    cli = _resolve_cli()
    if cli is None or subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return await respond(owner_waits_reading(), 0.0)
    prefix, cache_key = _owner_waits_http_cache_key(request, cli)
    cache_retain(prefix, cache_key)
    cached = cache_get_with_age(cache_key, OWNER_WAITS_HTTP_TTL_S)
    if cached is not None:
        cached_payload, age = cached
        assert isinstance(cached_payload, dict)
        return await respond(cached_payload, age)

    def _compute() -> dict[str, Any]:
        result = owner_waits_reading()
        if result["availability"] != "available":
            raise _UnstorablePayload(result)
        return result

    try:
        payload = await cache_get_or_compute_async(cache_key, OWNER_WAITS_HTTP_TTL_S, _compute)
        stored = cache_get_stored(cache_key)
        age = 0.0 if stored is None else stored[1]
        return await respond(payload, age)
    except _UnstorablePayload as failed:
        return await respond(failed.payload, None)


# The steering warmer keeps this reading current; the HTTP route caches available reads for OWNER_WAITS_HTTP_TTL_S.
OWNER_WAITS_TTL_S = 30.0


def warm_owner_waits(ctx: Any) -> None:
    """Keep the owner-wait reading current without a page open: one CLI read per TTL at most."""
    cache_get_or_compute(ctx_scoped_ttl_key(ctx, "journal", "owner-waits"), OWNER_WAITS_TTL_S, owner_waits_reading)


def stored_owner_waits(ctx: Any) -> dict[str, Any] | None:
    """The last owner-wait reading, never a new one; None before the first."""
    stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "journal", "owner-waits"))
    return stored[0] if stored is not None and isinstance(stored[0], dict) else None


def owner_waits_reading() -> dict[str, Any]:
    """One read of the open owner waits through the driver-state CLI; a failure is typed, never zero."""
    observed_at = _isoformat_z(datetime.now(UTC))
    cli = _resolve_cli()
    if cli is None:
        return _owner_waits_payload("cli_unavailable", observed_at, None, [])
    try:
        completed = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [cli, "owner-wait", "list", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=JOURNAL_CLI_TIMEOUT_S,
            check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return _owner_waits_payload("cli_unavailable", observed_at, None, [])
    if completed.returncode == 3:
        return _owner_waits_payload("db_unavailable", observed_at, None, [])
    if completed.returncode != 0:
        return _owner_waits_payload("cli_unavailable", observed_at, None, [])
    try:
        repos: dict[str, FleetRepo] | None = load_fleet_repos()
    except FleetRepoError:
        repos = None
    parsed = _parse_owner_wait_payload(completed.stdout, repos)
    if parsed is None:
        return _owner_waits_payload("invalid_payload", observed_at, None, [])
    as_of, items = parsed
    return _owner_waits_payload("available", observed_at, as_of, items)

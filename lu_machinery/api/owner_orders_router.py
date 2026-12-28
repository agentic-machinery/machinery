"""Loopback-only read API for unproven owner orders, actionable decisions, and standing steps (#3024)."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from lu_machinery.api import journal_router, opsec_scan, panel_values, planning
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
from lu_machinery.control_plane.driver_tracker import KINDS, contains_non_public_github_url, owner_orders_line
from lu_machinery.orchestration.fleet_repos import FleetRepo, FleetRepoError, load_fleet_repos

router = APIRouter()

OWNER_ORDERS_SCHEMA_VERSION = "owner_orders.v1"
OWNER_ORDERS_CLI_SCHEMA = "owner_orders.v1"
DRIVER_STATE_CLI_ENV = "LU_DRIVER_STATE_CLI"
OWNER_ORDERS_CLI_TIMEOUT_S = journal_router.JOURNAL_CLI_TIMEOUT_S
OWNER_ORDERS_FRESHNESS_BOUND_S = journal_router.JOURNAL_FRESHNESS_BOUND_S
OWNER_ORDERS_HTTP_TTL_S = journal_router.OWNER_WAITS_HTTP_TTL_S
OWNER_ORDERS_TTL_S = journal_router.OWNER_WAITS_TTL_S
_JSON_MAX_DEPTH = 32  # not-a-parameter: JSON parser recursion safety bound
_MAX_ITEMS = 500  # not-a-parameter: wire response item safety cap
_SUMMARY_MAX = 240  # not-a-parameter: wire display string width bound
_MISSING_MAX = 400  # not-a-parameter: wire display string width bound
_CHECK_MAX = 300  # not-a-parameter: wire display string width bound
_ORIG_SUBPROCESS_RUN = subprocess.run
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}
_ITEM_ID_RE = re.compile(r"(?:C-[0-9]{4,}|MSG-[0-9]{8}-[0-9]{4}(?:-[0-9]+)?)")
_MSG_ID_RE = re.compile(r"MSG-[0-9]{8}-[0-9]{4}(?:-[0-9]+)?")
_REPO_REF_RE = re.compile(r"([a-z0-9][a-z0-9.-]{0,99})#([1-9][0-9]{0,9})")
_QUOTE_MARKS = frozenset('"\u201c\u201d\u201e\u201f\u00ab\u00bb\u2039\u203a\u300c\u300d\u300e\u300f\uff02')
_ORDER_KINDS = frozenset(KINDS) - {"owner_wait"}
_ALLOWED_KINDS = _ORDER_KINDS | {"owner_message"}
_ALLOWED_CATEGORIES = frozenset({"standing_step", "order", "decision", "not_entered"})
_ALLOWED_STATUSES = frozenset({"open", "in_progress", "blocked", "done", "not_entered"})
_ALLOWED_RED_FLAGS = frozenset({
    "standing_proof_stale",
    "standing_proof_missing",
    "standing_check_unregistered",
    "standing_step_candidate",
    "not_entered",
    "missing_issue",
    "closed_without_evidence",
    "overdue_target",
    "blocked",
    "unproven_over_3d",
})


class _UnstorablePayload(Exception):
    """Typed non-available payload returned directly without storing in the TTL cache."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__("payload unavailable")
        self.payload = payload


def _cli_stamp(cli: str) -> str:
    try:
        st = os.stat(cli)
    except OSError:
        return cli
    return f"{cli}:{st.st_mtime_ns}:{st.st_size}:{st.st_ino}"


def _http_cache_key(request: Request, cli: str) -> tuple[str, str]:
    ctx = getattr(getattr(request.app, "state", None), "ctx", None)
    stamp = _cli_stamp(cli)
    if ctx is not None and hasattr(ctx, "roots"):
        prefix = ctx_scoped_ttl_key(ctx, "owner-orders", "http")
    else:
        prefix = "owner-orders:http"
    return f"{prefix}:", f"{prefix}:{stamp}"


def _resolve_cli() -> str | None:
    raw = os.environ.get(DRIVER_STATE_CLI_ENV)
    if not raw or not raw.strip() or raw != raw.strip():
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    return shutil.which(raw)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"unexpected JSON constant: {token}")


def _is_private_repo(repo: FleetRepo) -> bool:
    if repo.visibility is not None:
        return repo.visibility != "public"
    return not repo.role.startswith("public-")


def _nonneg_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _nonneg_float(value: Any) -> float | None:
    if type(value) is bool or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return round(num, 2) if math.isfinite(num) and num >= 0 else None


def _plain_line(value: Any, *, maximum: int) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    cleaned = " ".join(value.splitlines()).strip()
    if not cleaned or len(cleaned) > maximum:
        return None
    if any(not ch.isprintable() for ch in cleaned):
        return None
    return cleaned


def _safe_public_text(value: Any, public_slugs: set[str], *, maximum: int, fallback: str) -> tuple[str, bool]:
    text = _plain_line(value, maximum=maximum)
    if text is None or _QUOTE_MARKS.intersection(text) or contains_non_public_github_url(text, public_slugs) or opsec_scan.scan_text(text):
        return fallback, True
    return text, False


def _project_issues(refs: Any, repos: dict[str, FleetRepo] | None) -> dict[str, Any] | None:
    if not isinstance(refs, list) or len(refs) > 20:
        return None
    public: list[dict[str, Any]] = []
    private_count = 0
    for ref in refs:
        if not isinstance(ref, str):
            return None
        match = _REPO_REF_RE.fullmatch(ref)
        if match is None:
            return None
        repo = (repos or {}).get(match.group(1))
        if repo is None or _is_private_repo(repo):
            private_count += 1
            continue
        number = int(match.group(2))
        public.append({
            "repo": repo.key,
            "slug": repo.github,
            "number": number,
            "url": f"https://github.com/{repo.github}/issues/{number}",
        })
    return {"public": public, "private_count": private_count}


def _reconcile_issue_state(
    item: dict[str, Any],
    issue_snap: planning.IssueSnapshot | None,
) -> dict[str, Any]:
    """Reconcile linked issue state from Monitor's stored IssueSnapshot without calling GitHub."""
    issues = item["issues"]
    public_refs = issues["public"]
    private_count = issues["private_count"]
    red_flags = list(item["red_flags"])
    missing = item["missing"]

    if not public_refs and private_count == 0:
        issue_state = "missing"
        if item["category"] not in {"standing_step", "not_entered"} and "missing_issue" not in red_flags:
            red_flags.append("missing_issue")
    elif issue_snap is None or not public_refs:
        issue_state = "unverified"
    else:
        covered_refs = [
            (ref["slug"].lower(), ref["number"])
            for ref in public_refs
            if ref["slug"].lower() in issue_snap.public
        ]
        complete_refs = [ref for ref in covered_refs if ref[0] in issue_snap.complete_repos]
        if not covered_refs:
            issue_state = "unverified"
        elif any(ref in issue_snap.issues for ref in covered_refs):
            issue_state = "open"
        elif len(complete_refs) != len(public_refs):
            issue_state = "unverified"
        elif item["proof"]["qualifying_count"] == 0:
            issue_state = "closed_without_evidence"
            if "closed_without_evidence" not in red_flags:
                red_flags.append("closed_without_evidence")
            if "closed without" not in missing:
                missing = f"{missing}; linked issue closed without verification proof"
        else:
            issue_state = "closed_with_evidence"

    # Public API omits raw internal slug helper once reconciled.
    public_out = [
        {"repo": ref["repo"], "number": ref["number"], "url": ref["url"]}
        for ref in public_refs
    ]
    return {
        **item,
        "issues": {"public": public_out, "private_count": private_count},
        "issue_state": issue_state,
        "red_flags": red_flags,
        "missing": missing,
    }


def _validate_counts(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    total_active = _nonneg_int(raw.get("total_active"))
    unproven_total = _nonneg_int(raw.get("unproven_total"))
    groups_total = _nonneg_int(raw.get("groups_total"))
    shown = _nonneg_int(raw.get("shown"))
    overflow = _nonneg_int(raw.get("overflow"))
    if None in (total_active, unproven_total, groups_total, shown, overflow):
        return None
    raw_by_kind = raw.get("by_kind")
    raw_by_kind_age = raw.get("by_kind_and_age")
    raw_disp = raw.get("dispositions")
    if not isinstance(raw_by_kind, dict) or not isinstance(raw_by_kind_age, dict) or not isinstance(raw_disp, dict):
        return None
    by_kind: dict[str, int] = {}
    kinds = {"operator_order", "decision", "standing_order"} | (_ORDER_KINDS & raw_by_kind.keys())
    for kind in kinds:
        val = _nonneg_int(raw_by_kind.get(kind))
        if val is None:
            return None
        by_kind[kind] = val
    by_kind_and_age: dict[str, dict[str, int]] = {}
    for kind in kinds:
        buckets = raw_by_kind_age.get(kind)
        if not isinstance(buckets, dict):
            return None
        checked: dict[str, int] = {}
        for bucket in ("<1d", "1-3d", "3-7d", "7-14d", "14-30d", ">=30d"):
            val = _nonneg_int(buckets.get(bucket))
            if val is None:
                return None
            checked[bucket] = val
        by_kind_and_age[kind] = checked
    disp_keys = (
        "red_standing_steps",
        "proven_standing_steps",
        "unproven_action_over_3d",
        "recent_under_3d",
        "proven_pending_close",
        "standing_rules_apart",
        "non_actionable_decisions",
        "joined_duplicates_and_children",
        "not_entered_owner_messages",
        "finished_without_later_proof",
    )
    dispositions: dict[str, int] = {}
    for key in disp_keys:
        raw_val = raw_disp.get(
            key,
            0 if key in {"not_entered_owner_messages", "finished_without_later_proof"} else None,
        )
        val = _nonneg_int(raw_val)
        if val is None:
            return None
        dispositions[key] = val
    counts: dict[str, Any] = {
        "total_active": total_active,
        "by_kind": by_kind,
        "by_kind_and_age": by_kind_and_age,
        "dispositions": dispositions,
        "unproven_total": unproven_total,
        "groups_total": groups_total,
        "shown": shown,
        "overflow": overflow,
    }
    if "messages_not_looked_at" in raw:
        raw_msgs = raw.get("messages_not_looked_at")
        if not isinstance(raw_msgs, dict) or "oldest" not in raw_msgs:
            return None
        msg_count = _nonneg_int(raw_msgs.get("count"))
        raw_oldest_msg = raw_msgs.get("oldest")
        if msg_count is None or (raw_oldest_msg is None) != (msg_count == 0):
            return None
        oldest_msg: dict[str, str] | None = None
        if raw_oldest_msg is not None:
            if (
                not isinstance(raw_oldest_msg, dict)
                or not isinstance(raw_oldest_msg.get("id"), str)
                or not _MSG_ID_RE.fullmatch(raw_oldest_msg["id"])
            ):
                return None
            since = panel_values.timestamp(raw_oldest_msg.get("since"))
            if since is None:
                return None
            oldest_msg = {"id": raw_oldest_msg["id"], "since": since}
        counts["messages_not_looked_at"] = {"count": msg_count, "oldest": oldest_msg}
    # Old v1 snapshots lack both fields. Never pass a free-text line through the CLI boundary.
    if "waiting" in raw or "oldest" in raw:
        waits, oldest = raw.get("waiting"), raw.get("oldest")
        if not isinstance(waits, list) or "oldest" not in raw or (oldest is None) != (unproven_total == 0):
            return None
        refs = []
        for ref in [*waits, *([oldest] if oldest is not None else [])]:
            if not isinstance(ref, dict) or not isinstance(ref.get("id"), str) or not _ITEM_ID_RE.fullmatch(ref["id"]):
                return None
            since = panel_values.timestamp(ref.get("since"))
            if since is None:
                return None
            refs.append({"id": ref["id"], "since": since})
        counts["oldest"] = refs.pop() if oldest is not None else None
        counts["waiting"] = refs
        counts["owner_line"] = owner_orders_line(counts)
    return counts


def _parse_cli_payload(
    stdout: str,
    repos: dict[str, FleetRepo] | None,
    issue_snap: planning.IssueSnapshot | None,
) -> tuple[str, dict[str, Any], str, list[dict[str, Any]]] | None:
    try:
        parsed = json_depth.loads(stdout, max_depth=_JSON_MAX_DEPTH, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError, TypeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("schema") != OWNER_ORDERS_CLI_SCHEMA:
        return None
    as_of = panel_values.timestamp(parsed.get("as_of"))
    counts = _validate_counts(parsed.get("counts"))
    raw_items = parsed.get("items")
    if as_of is None or counts is None or not isinstance(raw_items, list) or len(raw_items) > _MAX_ITEMS:
        return None
    public_slugs = {slug.lower() for repo in (repos or {}).values() if not _is_private_repo(repo) for slug in repo.slugs}
    reduction, _ = _safe_public_text(parsed.get("reduction_method"), public_slugs, maximum=600, fallback="")  # not-a-parameter: wire text bound
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            return None
        item_id = raw.get("id")
        kind = raw.get("kind")
        category = raw.get("category")
        lane = _plain_line(raw.get("lane"), maximum=80)  # not-a-parameter: identifier display width
        owner = _plain_line(raw.get("owner"), maximum=80)  # not-a-parameter: identifier display width
        status = raw.get("status")
        created_utc = panel_values.timestamp(raw.get("created_utc"))
        age_days = _nonneg_float(raw.get("age_days"))
        target_utc = panel_values.timestamp(raw.get("target_utc")) if raw.get("target_utc") is not None else None
        if raw.get("target_utc") is not None and target_utc is None:
            return None
        overdue = raw.get("overdue")
        if (
            not isinstance(item_id, str)
            or not _ITEM_ID_RE.fullmatch(item_id)
            or not isinstance(kind, str)
            or kind not in _ALLOWED_KINDS
            or not isinstance(category, str)
            or category not in _ALLOWED_CATEGORIES
            or lane is None
            or owner is None
            or contains_non_public_github_url(lane, public_slugs)
            or contains_non_public_github_url(owner, public_slugs)
            or not isinstance(status, str)
            or status not in _ALLOWED_STATUSES
            or created_utc is None
            or age_days is None
            or type(overdue) is not bool
        ):
            return None
        issues = _project_issues(raw.get("issues"), repos)
        if issues is None:
            return None
        raw_flags = raw.get("red_flags")
        if not isinstance(raw_flags, list) or any(not isinstance(f, str) or f not in _ALLOWED_RED_FLAGS for f in raw_flags):
            return None
        raw_joined = raw.get("joined_ids")
        if not isinstance(raw_joined, list) or any(
            not isinstance(j, str) or not _ITEM_ID_RE.fullmatch(j) for j in raw_joined
        ):
            return None
        raw_proof = raw.get("proof")
        if not isinstance(raw_proof, dict):
            return None
        ev_cnt = _nonneg_int(raw_proof.get("evidence_count"))
        qual_cnt = _nonneg_int(raw_proof.get("qualifying_count"))
        last_ev = (
            panel_values.timestamp(raw_proof.get("last_evidence_at"))
            if raw_proof.get("last_evidence_at") is not None
            else None
        )
        if ev_cnt is None or qual_cnt is None or (raw_proof.get("last_evidence_at") is not None and last_ev is None):
            return None
        raw_sc = raw.get("standing_check")
        standing_check: dict[str, Any] | None = None
        if raw_sc is not None:
            if not isinstance(raw_sc, dict):
                return None
            sc_cmd, _ = _safe_public_text(raw_sc.get("check"), public_slugs, maximum=_CHECK_MAX, fallback="check withheld")
            sc_period = _nonneg_float(raw_sc.get("period_hours"))
            sc_last = (
                panel_values.timestamp(raw_sc.get("last_proven_at"))
                if raw_sc.get("last_proven_at") is not None
                else None
            )
            sc_age = _nonneg_float(raw_sc.get("age_hours")) if raw_sc.get("age_hours") is not None else None
            sc_stale = raw_sc.get("stale")
            if sc_period is None or sc_period <= 0 or type(sc_stale) is not bool:
                return None
            if raw_sc.get("last_proven_at") is not None and sc_last is None:
                return None
            standing_check = {
                "check": sc_cmd,
                "period_hours": sc_period,
                "last_proven_at": sc_last,
                "age_hours": sc_age,
                "stale": sc_stale,
            }
        cost_score = _nonneg_int(raw.get("cost_score"))
        if cost_score is None:
            return None
        raw_alias = raw.get("alias")
        safe_alias: str | None = None
        if isinstance(raw_alias, str) and raw_alias.strip():
            alias_text, alias_withheld = _safe_public_text(raw_alias, public_slugs, maximum=80, fallback="")  # not-a-parameter: identifier display width
            safe_alias = None if alias_withheld else alias_text
        fallback_summary = f"Order {safe_alias or item_id} (details withheld — run lu-driver-state show {item_id})"
        has_non_public_in_summary = any(
            (repo := (repos or {}).get(m.group(1))) is None or _is_private_repo(repo)
            for m in _REPO_REF_RE.finditer(str(raw.get("summary") or ""))
        )
        if issues["private_count"] > 0 or has_non_public_in_summary:
            summary, summary_withheld = fallback_summary, True
        else:
            summary, summary_withheld = _safe_public_text(
                raw.get("summary"), public_slugs, maximum=_SUMMARY_MAX, fallback=fallback_summary
            )
            summary_withheld = bool(summary_withheld or raw.get("summary_withheld"))
        missing, _ = _safe_public_text(
            raw.get("missing"), public_slugs, maximum=_MISSING_MAX, fallback="verification proof missing"
        )
        item = {
            "id": item_id,
            "alias": safe_alias,
            "kind": kind,
            "category": category,
            "lane": lane,
            "owner": owner,
            "status": status,
            "created_utc": created_utc,
            "age_days": age_days,
            "target_utc": target_utc,
            "overdue": overdue,
            "summary": summary,
            "summary_withheld": summary_withheld,
            "issues": issues,
            "red_flags": list(raw_flags),
            "missing": missing,
            "standing_check": standing_check,
            "proof": {
                "evidence_count": ev_cnt,
                "qualifying_count": qual_cnt,
                "last_evidence_at": last_ev,
            },
            "joined_ids": list(raw_joined),
            "cost_score": cost_score,
        }
        items.append(_reconcile_issue_state(item, issue_snap))
    return as_of, counts, reduction, items


def _payload(
    *,
    availability: str,
    observed_at: str,
    as_of: str | None,
    counts: dict[str, Any] | None,
    reduction_method: str,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    unavailable = availability != "available"
    return {
        "response_schema_version": OWNER_ORDERS_SCHEMA_VERSION,
        "availability": availability,
        "observed_at": observed_at,
        "as_of": None if unavailable else as_of,
        "total_unproven": None if unavailable or counts is None else counts["unproven_total"],
        "groups_total": None if unavailable or counts is None else counts["groups_total"],
        "overflow": None if unavailable or counts is None else counts["overflow"],
        "counts": None if unavailable else counts,
        "reduction_method": "" if unavailable else reduction_method,
        "items": [] if unavailable else items,
    }


def _monitor_owner_orders(
    payload: Mapping[str, Any],
    monitor: MonitorProjects,
    confirmed: frozenset[tuple[str, str]],
) -> dict[str, Any]:
    if payload.get("availability") != "available":
        return {**payload, "monitor": monitor.catalog()}
    projected_items: list[dict[str, Any]] = []
    for item in payload.get("items") or ():
        if not isinstance(item, Mapping):
            continue
        issues = item.get("issues") or {}
        refs: list[dict[str, Any]] = []
        withheld = 0
        for ref in issues.get("public") or ():
            key = ref.get("repo")
            slug = monitor.active_slugs.get(key) if isinstance(key, str) else None
            if slug is None or key in monitor.hidden or (key, slug) not in confirmed:
                withheld += 1
                continue
            project = monitor.named.get(key)
            refs.append({
                "repo": project.name if project is not None else key,
                "number": ref["number"],
                "url": f"https://github.com/{slug}/issues/{ref['number']}",
            })
        is_withheld = bool(withheld or item.get("lane") in monitor.hidden)
        projected_items.append({
            **item,
            "lane": "Withheld" if is_withheld else item["lane"],
            "summary": "Details withheld" if is_withheld else item["summary"],
            "summary_withheld": bool(is_withheld or item.get("summary_withheld")),
            "issues": {
                "public": refs,
                "private_count": int(issues.get("private_count") or 0),
                "withheld_count": withheld,
            },
        })
    return {**payload, "items": projected_items, "monitor": monitor.catalog()}


def owner_orders_reading(ctx: Any | None = None) -> dict[str, Any]:
    """Read unproven owner orders via driver-state CLI and reconcile stored issue state; never zero on fault."""
    observed_at = _isoformat_z(datetime.now(UTC))
    cli = _resolve_cli()
    if cli is None:
        return _payload(
            availability="cli_unavailable", observed_at=observed_at, as_of=None,
            counts=None, reduction_method="", items=[],
        )
    try:
        completed = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [cli, "owner-orders", "list", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=OWNER_ORDERS_CLI_TIMEOUT_S,
            check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return _payload(
            availability="cli_unavailable", observed_at=observed_at, as_of=None,
            counts=None, reduction_method="", items=[],
        )
    if completed.returncode == 3:
        return _payload(
            availability="db_unavailable", observed_at=observed_at, as_of=None,
            counts=None, reduction_method="", items=[],
        )
    if completed.returncode != 0:
        return _payload(
            availability="cli_unavailable", observed_at=observed_at, as_of=None,
            counts=None, reduction_method="", items=[],
        )
    try:
        repos: dict[str, FleetRepo] | None = load_fleet_repos()
    except FleetRepoError:
        repos = None
    issue_snap: planning.IssueSnapshot | None = None
    if ctx is not None:
        stored = planning.stored_issues(ctx)
        if stored is not None and stored[1] <= planning.ISSUE_STALE_S:
            issue_snap = stored[0]
    parsed = _parse_cli_payload(completed.stdout, repos, issue_snap)
    if parsed is None:
        return _payload(
            availability="invalid_payload", observed_at=observed_at, as_of=None,
            counts=None, reduction_method="", items=[],
        )
    as_of, counts, reduction, items = parsed
    return _payload(
        availability="available",
        observed_at=observed_at,
        as_of=as_of,
        counts=counts,
        reduction_method=reduction,
        items=items,
    )


def warm_owner_orders(ctx: Any) -> None:
    """Keep the owner-orders reading current without a page open: one CLI read per TTL at most."""
    cache_get_or_compute(
        ctx_scoped_ttl_key(ctx, "owner-orders", "reading"),
        OWNER_ORDERS_TTL_S,
        lambda: owner_orders_reading(ctx),
    )


def stored_owner_orders(ctx: Any) -> dict[str, Any] | None:
    """The last stored owner-orders reading, never triggering a new read; None before the first."""
    stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "owner-orders", "reading"))
    return stored[0] if stored is not None and isinstance(stored[0], dict) else None


@router.get("")
async def get_owner_orders(request: Request, view: str | None = None) -> JSONResponse:
    """Read unproven owner orders, actionable decisions, and stale standing steps in one loopback call."""
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal
    if len(request.query_params.getlist("view")) > 1:
        return JSONResponse(status_code=422, content={"detail": "duplicate_view"}, headers=_NO_STORE_HEADERS)
    if view is not None and view != "monitor":
        return JSONResponse(status_code=422, content={"detail": "invalid_view"}, headers=_NO_STORE_HEADERS)

    ctx = getattr(getattr(request.app, "state", None), "ctx", None)

    async def respond(payload: dict[str, Any], age: float | None) -> JSONResponse:
        unavailable = payload["availability"] != "available"
        if view == "monitor":
            confirmed = await asyncio.to_thread(confirmed_public_by_key, get_ctx(request)) if ctx is not None else frozenset()
            payload = _monitor_owner_orders(payload, await asyncio.to_thread(monitor_projects), confirmed)
        return JSONResponse(
            content=payload,
            headers=panel_values.snapshot_headers(
                None if unavailable else age, OWNER_ORDERS_FRESHNESS_BOUND_S, unavailable=unavailable,
            ),
        )

    cli = _resolve_cli()
    if cli is None or subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return await respond(await asyncio.to_thread(owner_orders_reading, ctx), 0.0)
    prefix, cache_key = _http_cache_key(request, cli)
    cache_retain(prefix, cache_key)
    cached = cache_get_with_age(cache_key, OWNER_ORDERS_HTTP_TTL_S)
    if cached is not None:
        cached_payload, age = cached
        if isinstance(cached_payload, dict):
            return await respond(cached_payload, age)

    def _compute() -> dict[str, Any]:
        result = owner_orders_reading(ctx)
        if result["availability"] != "available":
            raise _UnstorablePayload(result)
        return result

    try:
        payload = await cache_get_or_compute_async(cache_key, OWNER_ORDERS_HTTP_TTL_S, _compute)
        stored = cache_get_stored(cache_key)
        age = 0.0 if stored is None else stored[1]
        return await respond(payload, age)
    except _UnstorablePayload as failed:
        return await respond(failed.payload, None)

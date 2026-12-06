"""Issues map API router — grouped open issues with supersede metadata.

Mounted at /api/issues in main.py.

Endpoints:
    GET /api/issues/map         Open issues grouped by label category
    GET /api/issues/streams     Issue-stream hygiene report
    GET /api/issues/upkeep      Newest daily issue-upkeep report (#2205), local callers only

Why this exists (Codex-6 / #1313): ``/api/orient.issues`` returns a
flat list of 10. `/api/state/issues` is about curriculum content
issues. Neither answers "what's my infra/pipeline/wiki queue look
like, and what's been superseded?" This endpoint shells out to ``gh
issue list`` with a rich JSON selection, buckets by label category,
and extracts ``superseded-by: #N`` / ``merged-in: PR #N`` hints from
issue bodies when present.

Read-only. Single 5-second ``gh`` call. Degrades gracefully to
``{"categories": {}, "error": "..."}`` when ``gh`` is unavailable; the
error text is fixed, and exception detail goes to the server log only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.common import github_client, json_depth
from lu_machinery.hygiene import issue_upkeep
from lu_machinery.orchestration import issue_stream_audit as audit
from lu_machinery.orchestration.fleet_repos import parse_ascii_positive_int

from .monitor_context import MonitorContext, get_ctx, resolve_context
from .runtime_router import local_body_read_refusal_response
from .state_helpers import swr_route

# One ``gh issue list`` call per refresh; a read never waits on GitHub after the first.
ISSUES_MAP_TTL_S = 120.0

# The request's ``limit`` selects one of these constant arguments; the request
# value itself never reaches the ``gh`` command line.
_MAX_LIMIT = 200
_LIMIT_ARGUMENTS: dict[int, str] = {n: str(n) for n in range(1, _MAX_LIMIT + 1)}

logger = logging.getLogger(__name__)

router = APIRouter(tags=["issues"])

# Categories driven by label prefixes we use in this repo. Anything
# not matching lands in "other" so new label schemes don't silently
# fall off the map.
_CATEGORY_ORDER: tuple[str, ...] = (
    "infrastructure",
    "pipeline",
    "content",
    "wiki",
    "agent",
    "priority:high",
    "other",
)

# ``\s*:?\s*`` is quadratic: the optional colon does not anchor the split, so a
# keyword plus a long space run (and no ``#``) makes the two ``\s*`` try every
# partition. ``\s*(?::\s*)?`` is the same language — whitespace, then an optional
# colon and the whitespace after it — and that failure is linear.
_SUPERSEDED_RE = re.compile(
    # ``superseded-by`` / ``supersedes`` / ``closes`` / ``replaces`` /
    # ``obsoletes``. Catches both the "this issue is-superseded-by X"
    # and "this issue supersedes X" phrasings (the latter flagged by
    # Codex on #1312 pre-merge as a regex gap).
    r"(?ai:superseded[- ]?by|supersedes|closes|replaces|obsoletes)"
    r"[ \t\r\n]*(?::[ \t\r\n]*)?(?:(?ai:standalone)[ \t\r\n]+)?#([0-9]+)(?!\w)",
)
_MERGED_IN_RE = re.compile(
    r"(?ai:merged[- ]?in|landed[- ]?in|shipped[- ]?in|fixed[- ]?in)"
    r"[ \t\r\n]*(?::[ \t\r\n]*)?(?:(?ai:PR)[ \t\r\n]*)?#([0-9]+)(?!\w)",
)




def _run_gh(
    args: list[str],
    timeout_s: float = 5.0,
    ctx: MonitorContext | None = None,
) -> tuple[int, str, str]:
    """Bounded ``gh`` call that never raises — see ``site_router._run``."""
    try:
        proc = github_client.run(
            args,
            cwd=resolve_context(ctx).roots.project_root,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"gh timed out after {timeout_s}s"
    except OSError:
        logger.warning("gh could not be started", exc_info=True)
        return 127, "", "gh unavailable"


def _categorize(labels: list[str | None]) -> str:
    """Pick the most specific category a label set falls into.

    Order matters — we return the first match in ``_CATEGORY_ORDER``
    so an issue labeled both ``priority:high`` and ``infrastructure``
    bucketises as ``infrastructure`` (the domain label wins).
    """
    label_names = {str(lbl).lower() for lbl in labels if lbl}
    for cat in _CATEGORY_ORDER:
        if cat == "other":
            continue
        if cat in label_names:
            return cat
        # Allow label prefixes: "priority:high" matches "priority:high";
        # "agent:codex" matches "agent".
        if any(name.startswith(cat + ":") for name in label_names):
            return cat
    return "other"


def _extract_supersede_hint(body: str | None) -> dict[str, Any]:
    """Pull ``superseded-by: #N`` and ``merged-in: PR #N`` hints from body."""
    if not body:
        return {}
    out: dict[str, Any] = {}
    m = _SUPERSEDED_RE.search(body)
    if m:
        parsed = parse_ascii_positive_int(m.group(1))
        if parsed is not None:
            out["superseded_by"] = parsed
    m = _MERGED_IN_RE.search(body)
    if m:
        parsed = parse_ascii_positive_int(m.group(1))
        if parsed is not None:
            out["merged_in_pr"] = parsed
    return out


def _fetch_issues(limit: int, ctx: MonitorContext | None = None) -> dict[str, Any]:
    code, stdout, stderr = _run_gh(
        [
            "gh", "issue", "list",
            "--state", "open",
            "--limit", _LIMIT_ARGUMENTS[limit],
            "--json", "number,title,labels,body,createdAt,updatedAt,assignees,url",
        ],
        ctx=ctx,
    )
    if code != 0:
        return {
            "categories": {},
            "count": 0,
            "error": stderr.strip() or "gh issue list failed",
        }

    try:
        payload = json_depth.loads(stdout or "[]", max_depth=512)
    except json.JSONDecodeError:
        logger.warning("gh issue list returned invalid JSON", exc_info=True)
        return {"categories": {}, "count": 0, "error": "invalid gh json"}

    categories: dict[str, list[dict[str, Any]]] = {cat: [] for cat in _CATEGORY_ORDER}
    for item in payload:
        labels_raw = item.get("labels") or []
        label_names = [
            lbl.get("name") for lbl in labels_raw
            if isinstance(lbl, dict) and lbl.get("name")
        ]
        assignees = [
            a.get("login") for a in (item.get("assignees") or [])
            if isinstance(a, dict) and a.get("login")
        ]
        cat = _categorize(label_names)
        compact = {
            "number": item.get("number"),
            "title": item.get("title"),
            "labels": label_names,
            "assignees": assignees,
            "created_at": item.get("createdAt"),
            "updated_at": item.get("updatedAt"),
            "url": item.get("url"),
        }
        compact.update(_extract_supersede_hint(item.get("body")))
        categories[cat].append(compact)

    # Drop empty buckets from the response for readability.
    categories = {k: v for k, v in categories.items() if v}

    return {
        "count": sum(len(v) for v in categories.values()),
        "categories": categories,
        "category_order": list(_CATEGORY_ORDER),
    }


@router.get("/map")
@swr_route("issues-map", ISSUES_MAP_TTL_S, vary=("limit",))
def issues_map(
    limit: int = Query(50, ge=1, le=_MAX_LIMIT, description="Upper bound on issues to scan."),
    ctx: MonitorContext = Depends(get_ctx),
):
    """Open issues grouped by category with superseded-by / merged-in hints.

    Returns ``{count, categories, category_order}``. Each issue entry
    carries its number, title, labels, assignees, timestamps, URL, and
    (when present in the body) ``superseded_by`` / ``merged_in_pr``
    integer references.

    Reviewer Codex-6 / #1313: makes queue management less manual.
    """
    return _fetch_issues(limit, ctx)


@router.get("/streams")
async def issues_streams(
    request: Request,
    fresh: bool = Query(False, description="Schedule a refresh instead of only serving the cache."),
):
    """Issue-stream hygiene report (#4708) — orphans, multi-homed, pending links.

    Serves ``batch_state/issue_stream_audit.json`` written by
    ``scripts/orchestration/issue_stream_audit.py``. ``?fresh=true`` is an
    idempotent scheduling hint: the request returns immediately while one
    detached, single-flight worker performs the network audit. Registry:
    ``scripts/config/issue_streams.yaml``. Because it starts that audit, only a
    caller the shared local guard accepts may ask for it; any other caller gets
    that guard's 403.
    """
    if fresh and (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal

    def _load() -> dict[str, Any]:
        try:
            report = audit.read_cache(max_age_s=3600)
            stale = None if report is not None else audit.read_cache(max_age_s=7 * 24 * 3600)

            # A default fresh-cache read is strictly cache-only. Explicit
            # ``fresh=true``, stale fallback, and no-cache all use the same
            # detached scheduler; no live GitHub work is request-bound.
            state = (
                audit.schedule_refresh(force=fresh)
                if fresh or report is None
                else audit.read_refresh_state()
            )

            if report is not None:
                payload = _strip_private_index(report)
            elif stale is not None:
                payload = {**_strip_private_index(stale), "stale": True}
            else:
                payload = {"status": "no-cache", "ok": None}
            return _with_refresh(payload, state)
        except Exception:  # degrade without exposing raw exception text
            return _with_refresh(
                {"error": "issue_stream_state_unavailable", "ok": False},
                audit.read_refresh_state(),
            )

    # Cache/state reads, atomic fsync, flock, and Popen are bounded but still
    # synchronous OS operations. Keep them off the shared ASGI event loop;
    # the live GitHub audit itself remains detached in the worker process.
    return await asyncio.to_thread(_load)


def _with_refresh(payload: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Attach the stable privacy-safe refresh projection to one response."""
    refresh = audit.public_refresh_view(state)
    return {
        **_strip_private_index(payload),
        "refreshing": refresh["phase"] in {"scheduled", "running"},
        "refresh": refresh,
    }


def _strip_private_index(report: dict[str, Any]) -> dict[str, Any]:
    """Drop the ADR-011 P4 private membership index from a public response.

    The effective issue→epic index (and the raw open-issue set) exist for the
    strict adoption gate/observability; they are never part of the public
    issue-stream hygiene report. Returns a shallow copy so the cached dict is
    untouched.
    """
    return {k: v for k, v in report.items() if k not in audit.PRIVATE_CACHE_KEYS}


@router.get("/upkeep")
async def issues_upkeep(request: Request, ctx: MonitorContext = Depends(get_ctx)):
    """Newest daily issue-upkeep report (#2205): duplicates, already-fixed, no-stream-epic and stale issues.

    Serves ``batch_state/reports/issue-upkeep-<UTC date>.json`` written by
    ``lu_machinery.hygiene.issue_upkeep`` (daily, from the issue-quality-report unit), with ``age_s`` and
    ``report_outdated`` (older than 26 hours). The report carries private-repository issue text, so only a caller
    the shared local guard accepts may read it; any other caller gets that guard's 403. Never calls GitHub.
    """
    if (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    reports = resolve_context(ctx).roots.batch_state_dir / "reports"
    report = await asyncio.to_thread(issue_upkeep.read_latest, reports)
    # Private issue text: no browser or proxy keeps a copy, as for the other guarded body reads.
    return JSONResponse(content=report, headers={"Cache-Control": "no-store"})

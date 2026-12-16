"""Read-only Monitor API for per-page credits summaries and rows (#2336)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from lu_machinery.api.monitor_context import MonitorContext, get_ctx
from lu_machinery.common import json_depth
from lu_machinery.credits.check import list_checkout_files
from lu_machinery.credits.schema import (
    CreditsError,
    SurfaceMap,
    findings_attempt_digest,
    is_valid_page_id,
    load_surface_map,
    parse_canonical_row,
    sha256_bytes,
    task_record_digest,
    validate_summary,
)
from lu_machinery.orchestration.fleet_repos import (
    FleetRepo,
    FleetRepoError,
    load_fleet_repos,
    resolve_fleet_repo,
    resolve_fleet_repo_by_slug,
)
from lu_machinery.review.model_catalog import load_current_model_catalog

router = APIRouter()

RESPONSE_SCHEMA_VERSION = "credits_api.v1"
_JSON_MAX_DEPTH = 16
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


def _json_error(status_code: int, code: str, *, repo: str | None = None) -> JSONResponse:
    payload: dict[str, Any] = {"schema": RESPONSE_SCHEMA_VERSION, "error": code}
    if repo is not None:
        payload["repo"] = repo
    return JSONResponse(status_code=status_code, content=payload, headers=_NO_STORE_HEADERS)


def _safe_child_file(root: Path, rel_path: str) -> Path | None:
    resolved_root = root.resolve()
    candidate = root / rel_path
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(resolved_root):
        return None
    # Reject any symlink component between root and resolved.
    current = root
    for part in Path(rel_path).parts:
        current = current / part
        if current.is_symlink():
            return None
    return resolved if resolved.is_file() else None


def _resolve_repo_checkout(fleet_repo: FleetRepo, ctx: MonitorContext) -> Path | None:
    """Resolve the primary checkout of *fleet_repo* without exposing paths on error."""
    if ctx.root is not None:
        # Fixture/isolated context: look for sibling local_name or live_repo_root.
        sibling = ctx.root / fleet_repo.local_name
        if sibling.is_dir() and not sibling.is_symlink():
            return sibling
        if ctx.roots.live_repo_root.is_dir():
            return ctx.roots.live_repo_root
        return None
    try:
        _, root = resolve_fleet_repo(fleet_repo.key, primary_root=ctx.roots.live_repo_root)
    except FleetRepoError:
        return None
    return root if root.is_dir() else None


def _checkout_page_paths(checkout: Path, surface_map: SurfaceMap) -> dict[tuple[str, str], Path]:
    """Map ``(surface, page_id)`` to the checkout's current page file path using ``git ls-files``."""
    out: dict[tuple[str, str], Path] = {}
    for rel in list_checkout_files(checkout, include_untracked=False):
        if surface_map.is_under_credits_dir(rel):
            continue
        matched = surface_map.match_page(rel)
        if matched is not None:
            safe = _safe_child_file(checkout, rel)
            if safe is not None:
                out[(matched[0].surface, matched[1])] = safe
    return out


def _resolve_single_page_path(checkout: Path, surface_cfg: Any, page_id: str) -> Path | None:
    """Resolve one page's file path inside *checkout* without walking unrelated surfaces."""
    for rel in list_checkout_files(checkout, include_untracked=False):
        if surface_cfg.page_id_for_path(rel) == page_id:
            return _safe_child_file(checkout, rel)
    return None


def _resolve_store_evidence(evidence: Mapping[str, Any], *, batch_state_dir: Path) -> dict[str, Any]:
    """Verify a ``store`` evidence reference read-only and return public fields only (never paths)."""
    store = evidence.get("store")
    key = evidence.get("key")
    expected_sha = evidence.get("sha256")
    if not isinstance(store, str) or not isinstance(key, str) or not isinstance(expected_sha, str):
        return {"present": False, "record": None}

    if store == "findings_db":
        parts = key.split("/")
        if len(parts) != 3:
            return {"present": False, "record": None}
        level, review_id, attempt_id = parts
        db_file = _safe_child_file(batch_state_dir, f"review-findings/{level}.sqlite")
        if db_file is None:
            return {"present": False, "record": None}
        try:
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                row = conn.execute(
                    "SELECT * FROM attempts WHERE review_id = ? AND attempt_id = ?",
                    (review_id, attempt_id),
                ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return {"present": False, "record": None}
        if row is None:
            return {"present": False, "record": None}
        attempt = dict(row)
        digest = findings_attempt_digest(attempt)
        return {
            "present": digest == expected_sha,
            "record": {
                "model": attempt.get("reviewer_model"),
                "verdict": attempt.get("verdict"),
                "task": attempt.get("task_id"),
                "time": attempt.get("validated_at"),
            },
        }

    if store == "task_record":
        tasks_root = batch_state_dir / "tasks"
        if not tasks_root.is_dir():
            return {"present": False, "record": None}
        task_file = _safe_child_file(tasks_root, f"{key}.json") or _safe_child_file(tasks_root, f"archive/{key}.json")
        if task_file is None:
            return {"present": False, "record": None}
        try:
            parsed = json_depth.loads(task_file.read_text(encoding="utf-8"), max_depth=32)
        except (OSError, ValueError, RecursionError):
            return {"present": False, "record": None}
        if not isinstance(parsed, dict):
            return {"present": False, "record": None}
        digest = task_record_digest(parsed)
        resolved_model = parsed.get("resolved_model") if parsed.get("resolved_model_known") is True else None
        return {
            "present": digest == expected_sha,
            "record": {
                "model": resolved_model or parsed.get("model"),
                "verdict": None,
                "task": parsed.get("task_id"),
                "time": parsed.get("finished_at") or parsed.get("started_at"),
            },
        }

    return {"present": False, "record": None}


@router.get("")
def get_credits(
    repo: str | None = Query(default=None, description="Fleet repo key or owner/name slug"),
    page: str | None = Query(default=None, description="Optional <surface>/<page> target"),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Read-only per-surface credits counts or one page's credits rows (design §7)."""
    if repo is None:
        try:
            catalog_repos = load_fleet_repos()
        except FleetRepoError:
            return JSONResponse(
                status_code=200,
                content={"schema": RESPONSE_SCHEMA_VERSION, "configured_repos": []},
                headers=_NO_STORE_HEADERS,
            )
        configured = [
            {
                "key": item.key,
                "github": item.github,
                "credits_map": item.credits_map,
            }
            for item in sorted(catalog_repos.values(), key=lambda r: r.key)
            if item.credits_map is not None and item.authorized_visibility == "public"
        ]
        return JSONResponse(
            status_code=200,
            content={"schema": RESPONSE_SCHEMA_VERSION, "configured_repos": configured},
            headers=_NO_STORE_HEADERS,
        )

    try:
        fleet_repo = resolve_fleet_repo_by_slug(repo)
    except FleetRepoError:
        return _json_error(404, "unknown_repo")

    if not fleet_repo.credits_map:
        return _json_error(404, "credits_not_configured", repo=fleet_repo.github)

    checkout = _resolve_repo_checkout(fleet_repo, ctx)
    if checkout is None:
        return _json_error(404, "checkout_unavailable", repo=fleet_repo.github)

    map_file = _safe_child_file(checkout, fleet_repo.credits_map)
    if map_file is None:
        return _json_error(404, "credits_map_missing", repo=fleet_repo.github)

    try:
        surface_map = load_surface_map(map_file)
    except CreditsError as exc:
        return _json_error(422, exc.code, repo=fleet_repo.github)

    summary_file = _safe_child_file(checkout, surface_map.summary_file)
    if summary_file is None:
        return _json_error(404, "summary_missing", repo=fleet_repo.github)

    try:
        summary = validate_summary(json_depth.loads(summary_file.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH))
    except (CreditsError, OSError, ValueError, RecursionError):
        return _json_error(422, "summary_invalid", repo=fleet_repo.github)

    if page is None:
        page_paths = _checkout_page_paths(checkout, surface_map)
        surfaces_out: dict[str, dict[str, int]] = {}
        pages_map = summary["pages"]
        for surface in surface_map.surfaces:
            prefix = f"{surface.surface}/"
            total = writer_named = reviser_named = checker_named = incomplete = stale = 0
            for key, entry in pages_map.items():
                if not key.startswith(prefix):
                    continue
                page_id = key[len(prefix) :]
                total += 1
                if entry["writer"] is not None:
                    writer_named += 1
                if entry["revisers"]:
                    reviser_named += 1
                if entry["checkers"]:
                    checker_named += 1
                if entry["incomplete"]:
                    incomplete += 1
                page_file = page_paths.get((surface.surface, page_id))
                recorded_sha = entry.get("page_sha256")
                if page_file is None or not recorded_sha:
                    stale += 1
                else:
                    try:
                        if sha256_bytes(page_file.read_bytes()) != recorded_sha:
                            stale += 1
                    except OSError:
                        stale += 1
            surfaces_out[surface.surface] = {
                "total": total,
                "writer_named": writer_named,
                "reviser_named": reviser_named,
                "checker_named": checker_named,
                "incomplete": incomplete,
                "stale": stale,
            }
        return JSONResponse(
            status_code=200,
            content={
                "schema": RESPONSE_SCHEMA_VERSION,
                "repo": fleet_repo.github,
                "surfaces": surfaces_out,
            },
            headers=_NO_STORE_HEADERS,
        )

    if "/" not in page:
        return _json_error(400, "invalid_page", repo=fleet_repo.github)
    surface_name, page_id = page.split("/", 1)
    surface_cfg = surface_map.by_name().get(surface_name)
    if surface_cfg is None or not is_valid_page_id(page_id):
        return _json_error(400, "invalid_page", repo=fleet_repo.github)

    row_file = _safe_child_file(checkout, surface_cfg.row_file_rel(page_id))
    if row_file is None:
        return _json_error(404, "page_not_found", repo=fleet_repo.github)

    model_catalog = load_current_model_catalog()
    rows_out: list[dict[str, Any]] = []
    try:
        raw_text = row_file.read_text(encoding="utf-8")
        for line in raw_text.splitlines():
            if not line:
                continue
            parsed = parse_canonical_row(line, catalog=model_catalog)
            if parsed["evidence"]["kind"] == "store":
                parsed["store_resolution"] = _resolve_store_evidence(
                    parsed["evidence"],
                    batch_state_dir=ctx.roots.batch_state_dir,
                )
            rows_out.append(parsed)
    except (CreditsError, OSError):
        return _json_error(422, "credits_row_invalid", repo=fleet_repo.github)

    summary_entry = summary["pages"].get(page)
    page_file = _resolve_single_page_path(checkout, surface_cfg, page_id)
    is_stale = True
    if page_file is not None and isinstance(summary_entry, Mapping) and summary_entry.get("page_sha256"):
        try:
            is_stale = sha256_bytes(page_file.read_bytes()) != summary_entry["page_sha256"]
        except OSError:
            is_stale = True

    return JSONResponse(
        status_code=200,
        content={
            "schema": RESPONSE_SCHEMA_VERSION,
            "repo": fleet_repo.github,
            "page": page,
            "summary": summary_entry,
            "stale": is_stale,
            "rows": rows_out,
        },
        headers=_NO_STORE_HEADERS,
    )

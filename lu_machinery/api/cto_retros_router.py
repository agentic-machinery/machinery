"""Read-only API for the weekly CTO retros and how their decisions were delivered.

Each retro is one dated folder, ``docs/cto/retros/<YYYY-MM-DD>/``, in the private infra
checkout, found the way the Monitor already finds it (``resolve_work_private_root``).
The folder holds the retro documents and ``decisions.yaml`` (schema ``retro-decisions.v1`` or
``retro-decisions.v2``), parsed by ``lu_machinery.retro_ledger``; rows carry the v1 keys for both.

The routes fail closed. A missing, unreadable or invalid ``decisions.yaml`` reads as
unavailable with a typed reason, never as an empty or all-done list. A date that is
not ``YYYY-MM-DD`` is refused before any filesystem access. Bodies are private, so the
shared loopback body-read guard applies, and free text from the file has every OPSEC
scanner finding redacted. No host path is ever part of a response.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from lu_machinery.api import panel_values
from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.api.project_state_collect import (
    default_collection_root,
    resolve_primary_repo_root,
    resolve_work_private_root,
)
from lu_machinery.api.runtime_router import local_body_read_refusal_response
from lu_machinery.orchestration.fleet_repos import FleetRepoError, resolve_active_fleet_repo
from lu_machinery.retro_ledger import REPO_RE, STATUSES, dated_folders, parse_retro_date, read_decisions
from lu_machinery.secret_redactor import redact_text

router = APIRouter()

RESPONSE_SCHEMA_VERSION = "cto-retros.v1"
RETROS_REL = ("docs", "cto", "retros")
FRESHNESS_BOUND_S = 300.0

_MAX_RETROS = 260
_MAX_DOCUMENTS = 100
_DOCUMENT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _retros_dir() -> tuple[Path | None, str | None]:
    """The retros folder of the private infra checkout, or ``None`` and a typed reason."""
    try:
        root = resolve_work_private_root(resolve_primary_repo_root(default_collection_root()))
    except (ValueError, OSError):
        return None, "infra_root_unconfigured"
    # Each of docs/, docs/cto/ and docs/cto/retros/ must be a real directory, never a symlink.
    path = root
    for part in RETROS_REL:
        path = path / part
        try:
            mode = path.lstat().st_mode
        except OSError:
            return None, "retros_dir_missing"
        if not stat.S_ISDIR(mode):
            return None, "retros_dir_not_directory"
    return path, None


def _document_url_base() -> str | None:
    try:
        slug = resolve_active_fleet_repo("infra-private").active_github
    except (FleetRepoError, ValueError, OSError):
        return None
    if not REPO_RE.fullmatch(slug):
        return None
    return f"https://github.com/{slug}/blob/main/{'/'.join(RETROS_REL)}"


def _documents(folder: Path, url_base: str | None, retro: str) -> tuple[list[dict[str, Any]] | None, bool]:
    documents: list[dict[str, Any]] = []
    try:
        with os.scandir(folder) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
    except OSError:
        return None, False
    for entry in entries:
        # A name the OPSEC scanner or the secret redactor would flag is not listed at all.
        if not _DOCUMENT_NAME_RE.fullmatch(entry.name) or scan_text(entry.name) or redact_text(entry.name) != entry.name:
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if len(documents) >= _MAX_DOCUMENTS:
            return documents, True
        documents.append(
            {
                "name": entry.name,
                "bytes": info.st_size,
                "url": None if url_base is None else f"{url_base}/{retro}/{entry.name}",
            }
        )
    return documents, False


def _retro(folder: Path, retro: date, url_base: str | None, *, rows: bool) -> dict[str, Any]:
    documents, truncated = _documents(folder, url_base, retro.isoformat())
    decisions = read_decisions(folder, retro)
    if not rows:
        decisions = {key: value for key, value in decisions.items() if key != "rows"}
    return {
        "date": retro.isoformat(),
        "documents": documents,
        "documents_truncated": truncated,
        "decisions": decisions,
    }


def _response(payload: dict[str, Any], *, unavailable: bool) -> JSONResponse:
    headers = panel_values.snapshot_headers(None if unavailable else 0.0, FRESHNESS_BOUND_S, unavailable=unavailable)
    return JSONResponse(content=payload, headers=headers)


def _guarded(request: Request, build: Callable[[], JSONResponse]) -> JSONResponse:
    refusal = local_body_read_refusal_response(request)
    return refusal if refusal is not None else build()


@router.get("")
def list_retros(request: Request) -> JSONResponse:
    """Every weekly retro, newest first, with its documents and a decision count by status."""

    def build() -> JSONResponse:
        base, reason = _retros_dir()
        payload: dict[str, Any] = {
            "response_schema_version": RESPONSE_SCHEMA_VERSION,
            "observed_at": _now(),
            "statuses": list(STATUSES),
            "status": "unavailable",
            "reason": reason,
            "retros": None,
            "truncated": False,
        }
        if base is None:
            return _response(payload, unavailable=True)
        try:
            folders, _rejected = dated_folders(base)
        except OSError:
            payload["reason"] = "retros_dir_unreadable"
            return _response(payload, unavailable=True)
        url_base = _document_url_base()
        payload.update(
            status="ok",
            reason=None,
            retros=[_retro(folder, retro, url_base, rows=False) for retro, folder in folders[:_MAX_RETROS]],
            truncated=len(folders) > _MAX_RETROS,
        )
        return _response(payload, unavailable=False)

    return _guarded(request, build)


@router.get("/{retro_date}")
def get_retro(request: Request, retro_date: str) -> JSONResponse:
    """One retro: its documents, its decisions table and the count by status."""

    def build() -> JSONResponse:
        parsed = parse_retro_date(retro_date)
        if parsed is None:
            return JSONResponse(status_code=422, content={"detail": "invalid_date"}, headers=_NO_STORE_HEADERS)
        base, reason = _retros_dir()
        payload: dict[str, Any] = {
            "response_schema_version": RESPONSE_SCHEMA_VERSION,
            "observed_at": _now(),
            "statuses": list(STATUSES),
            "status": "unavailable",
            "reason": reason,
            "retro": None,
        }
        if base is None:
            return _response(payload, unavailable=True)
        folder = base / parsed.isoformat()
        try:
            is_folder = stat.S_ISDIR(folder.lstat().st_mode)
        except OSError:
            is_folder = False
        if not is_folder:
            return JSONResponse(status_code=404, content={"detail": "retro_not_found"}, headers=_NO_STORE_HEADERS)
        payload.update(status="ok", reason=None, retro=_retro(folder, parsed, _document_url_base(), rows=True))
        return _response(payload, unavailable=False)

    return _guarded(request, build)

"""Read-only API for the weekly CTO retros and how their decisions were delivered.

Each retro is one dated folder, ``docs/cto/retros/<YYYY-MM-DD>/``, in the private infra
checkout, found the way the Monitor already finds it (``resolve_work_private_root``).
The folder holds the retro documents and ``decisions.yaml`` (schema ``retro-decisions.v1``).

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
import unicodedata
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml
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
from lu_machinery.secret_redactor import redact_text

router = APIRouter()

RESPONSE_SCHEMA_VERSION = "cto-retros.v1"
DECISIONS_SCHEMA = "retro-decisions.v1"
DECISIONS_FILE = "decisions.yaml"
RETROS_REL = ("docs", "cto", "retros")
STATUSES: tuple[str, ...] = ("not_started", "slotted", "in_progress", "done", "rejected", "carried_over")
FRESHNESS_BOUND_S = 300.0
REDACTED = "[redacted]"

_MAX_RETROS = 260
_MAX_DOCUMENTS = 100
_MAX_DECISIONS_BYTES = 512 * 1024
_MAX_DECISIONS = 500
_MAX_LIST_ITEMS = 50
_MAX_TEXT = 2000
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_DOCUMENT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
_ID_RE = re.compile(r"R([0-9]{8})-([1-9][0-9]{0,5})", re.ASCII)
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
_ISSUE_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100})#([1-9][0-9]{0,9})", re.ASCII)
_HTTPS_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[^\s]*)?", re.ASCII)
# The secret redactor reads a commit SHA as an opaque token; an exact commit URL is kept as a link.
_COMMIT_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}/commit/[0-9a-f]{40}", re.ASCII
)
_TOP_KEYS = frozenset({"schema", "retro_date", "decisions"})
_DECISION_KEYS = frozenset(
    {"id", "change", "repo", "milestone", "issues", "owner", "status", "status_reason", "evidence", "updated"}
)
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}
# Controls, format (bidi), surrogate, private-use and unassigned code points: a surrogate cannot be
# encoded in the JSON response, and the others hide or reorder what the page shows.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})


class _Invalid(ValueError):
    """``decisions.yaml`` breaks the schema; the message names the field, never its value."""


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def parse_retro_date(value: str) -> date | None:
    """The calendar date ``value`` names in exactly ``YYYY-MM-DD`` form, else ``None``."""
    if not _DATE_RE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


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
    if not _REPO_RE.fullmatch(slug):
        return None
    return f"https://github.com/{slug}/blob/main/{'/'.join(RETROS_REL)}"


class _NoAliasLoader(yaml.SafeLoader):
    """A safe loader that refuses aliases, so a small file cannot expand into a large object graph."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()
            raise yaml.composer.ComposerError(None, None, "aliases are not allowed", event.start_mark)
        return super().compose_node(parent, index)


def _plain(value: str) -> str:
    """One line of text with secrets and every OPSEC scanner finding replaced."""
    line = redact_text(" ".join(value.split())) or ""
    findings = sorted(scan_text(line), key=lambda finding: finding.start)
    parts: list[str] = []
    position = 0
    for finding in findings:
        if finding.start >= position:
            parts.append(line[position : finding.start])
            parts.append(REDACTED)
        position = max(position, finding.end)
    parts.append(line[position:])
    return "".join(parts)


def _visible(value: str, where: str) -> str:
    """``value`` as one line, or ``_Invalid`` when it holds a character the response or page cannot show as is."""
    line = " ".join(value.split())
    if any(unicodedata.category(character) in _HIDDEN_CATEGORIES for character in line):
        raise _Invalid(f"{where}: has a control, format, surrogate or unassigned character")
    return line


def _text(raw: dict[str, Any], key: str, where: str, *, required: bool = True, nullable: bool = False) -> str | None:
    value = raw.get(key)
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        raise _Invalid(f"{where}.{key}: must be a string")
    if len(value) > _MAX_TEXT:
        raise _Invalid(f"{where}.{key}: longer than {_MAX_TEXT} characters")
    text = _plain(_visible(value, f"{where}.{key}"))
    if required and not text:
        raise _Invalid(f"{where}.{key}: must not be empty")
    return text


def _day(value: Any, where: str) -> date:
    # A YAML timestamp loads as datetime, a subclass of date; only a bare date is admitted.
    if type(value) is date:
        return value
    if isinstance(value, str) and (parsed := parse_retro_date(value)) is not None:
        return parsed
    raise _Invalid(f"{where}: must be a YYYY-MM-DD date")


def _string_list(raw: dict[str, Any], key: str, where: str) -> list[str]:
    value = raw.get(key)
    if not isinstance(value, list):
        raise _Invalid(f"{where}.{key}: must be a list")
    if len(value) > _MAX_LIST_ITEMS:
        raise _Invalid(f"{where}.{key}: more than {_MAX_LIST_ITEMS} items")
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or len(item) > _MAX_TEXT:
            raise _Invalid(f"{where}.{key}[{index}]: must be a non-empty string of at most {_MAX_TEXT} characters")
    return [_visible(item, f"{where}.{key}[{index}]") for index, item in enumerate(value)]


def _decision(raw: Any, index: int, retro: date, seen: set[str]) -> dict[str, Any]:
    where = f"decisions[{index}]"
    if not isinstance(raw, dict):
        raise _Invalid(f"{where}: must be a mapping")
    if missing := sorted(_DECISION_KEYS - raw.keys()):
        raise _Invalid(f"{where}: missing {', '.join(missing)}")
    if any(key not in _DECISION_KEYS for key in raw):
        raise _Invalid(f"{where}: has a field outside {DECISIONS_SCHEMA}")
    decision_id = raw["id"]
    match = _ID_RE.fullmatch(decision_id) if isinstance(decision_id, str) else None
    if match is None or match.group(1) != retro.strftime("%Y%m%d"):
        raise _Invalid(f"{where}.id: must be R<retro date YYYYMMDD>-<n>")
    if decision_id in seen:
        raise _Invalid(f"{where}.id: duplicate id")
    seen.add(decision_id)
    repo = raw["repo"]
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        raise _Invalid(f"{where}.repo: must be owner/name")
    status = raw["status"]
    if status not in STATUSES:
        raise _Invalid(f"{where}.status: must be one of {', '.join(STATUSES)}")
    issues = []
    for item_index, item in enumerate(_string_list(raw, "issues", where)):
        issue = _ISSUE_RE.fullmatch(item)
        if issue is None:
            raise _Invalid(f"{where}.issues[{item_index}]: must be owner/name#number")
        issues.append({"ref": item, "url": f"https://github.com/{issue.group(1)}/issues/{issue.group(2)}"})
    evidence: list[dict[str, str | None]] = []
    # Items arrive as one visible line each (``_string_list``).
    for item in _string_list(raw, "evidence", where):
        prefix = item[:-40]
        if _COMMIT_URL_RE.fullmatch(item) and not scan_text(item) and redact_text(prefix) == prefix:
            evidence.append({"text": item, "url": item})
            continue
        line = _plain(item)
        url = item if _HTTPS_URL_RE.fullmatch(item) and line == item else None
        evidence.append({"text": line, "url": url})
    return {
        "id": decision_id,
        "change": _text(raw, "change", where),
        "repo": repo,
        "milestone": _text(raw, "milestone", where, nullable=True),
        "issues": issues,
        "owner": _text(raw, "owner", where),
        "status": status,
        "status_reason": _text(raw, "status_reason", where, required=False),
        "evidence": evidence,
        "updated": _day(raw["updated"], f"{where}.updated").isoformat(),
    }


def _read_decisions_bytes(folder: Path) -> bytes:
    """The bytes of a regular, bounded ``decisions.yaml``; ``_Invalid`` otherwise, typed by the caller."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(folder / DECISIONS_FILE, flags)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise _Invalid("decisions.yaml: not a regular file")
        data = handle.read(_MAX_DECISIONS_BYTES + 1)
    if len(data) > _MAX_DECISIONS_BYTES:
        raise _Invalid(f"decisions.yaml: larger than {_MAX_DECISIONS_BYTES} bytes")
    return data


def _unavailable(reason: str, detail: str) -> dict[str, Any]:
    return {"status": "unavailable", "reason": reason, "detail": detail, "total": None, "summary": None, "rows": None}


def read_decisions(folder: Path, retro: date) -> dict[str, Any]:
    """The decisions of one retro folder, or an unavailable reading with its reason."""
    try:
        data = _read_decisions_bytes(folder)
    except FileNotFoundError:
        return _unavailable("decisions_missing", "decisions.yaml is not in this retro folder")
    except _Invalid as exc:
        return _unavailable("decisions_unreadable", str(exc))
    except OSError:
        return _unavailable("decisions_unreadable", "decisions.yaml could not be read as a regular file")
    try:
        loader = _NoAliasLoader(data.decode("utf-8"))
        try:
            loaded = loader.get_single_data()
        finally:
            loader.dispose()
    except RecursionError:
        return _unavailable("decisions_invalid", "decisions.yaml nests too deeply")
    # PyYAML's constructors raise plain ValueError, KeyError, OverflowError and others, not only
    # YAMLError (an unquoted 2026-11-31 is one). Any failure to build the document is an invalid ledger.
    except Exception:
        return _unavailable("decisions_invalid", "decisions.yaml is not valid UTF-8 YAML without aliases")
    try:
        if not isinstance(loaded, dict):
            raise _Invalid("top level: must be a mapping")
        if set(loaded) != _TOP_KEYS:
            raise _Invalid(f"top level: must have exactly {', '.join(sorted(_TOP_KEYS))}")
        if loaded["schema"] != DECISIONS_SCHEMA:
            raise _Invalid(f"schema: must be {DECISIONS_SCHEMA}")
        if _day(loaded["retro_date"], "retro_date") != retro:
            raise _Invalid("retro_date: must equal the folder date")
        raw = loaded["decisions"]
        if not isinstance(raw, list):
            raise _Invalid("decisions: must be a list")
        if len(raw) > _MAX_DECISIONS:
            raise _Invalid(f"decisions: more than {_MAX_DECISIONS} items")
        seen: set[str] = set()
        rows = [_decision(item, index, retro, seen) for index, item in enumerate(raw)]
    except _Invalid as exc:
        return _unavailable("decisions_invalid", str(exc))
    summary = dict.fromkeys(STATUSES, 0)
    for row in rows:
        summary[row["status"]] += 1
    return {"status": "ok", "reason": None, "detail": None, "total": len(rows), "summary": summary, "rows": rows}


def _documents(folder: Path, url_base: str | None, retro: str) -> tuple[list[dict[str, Any]], bool]:
    documents: list[dict[str, Any]] = []
    try:
        with os.scandir(folder) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
    except OSError:
        return [], False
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


def _dated_folders(base: Path) -> list[tuple[date, Path]]:
    folders: list[tuple[date, Path]] = []
    with os.scandir(base) as iterator:
        entries = list(iterator)
    for entry in entries:
        parsed = parse_retro_date(entry.name)
        if parsed is None:
            continue
        try:
            if not stat.S_ISDIR(entry.stat(follow_symlinks=False).st_mode):
                continue
        except OSError:
            continue
        folders.append((parsed, base / entry.name))
    return sorted(folders, key=lambda item: item[0], reverse=True)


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
            folders = _dated_folders(base)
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

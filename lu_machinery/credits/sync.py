"""Shared credits writer for ``python -m lu_machinery.credits sync`` (#2336).

Reads only durable records that already exist:
- Git first-parent commit history (commit SHA, date, subject, X-Agent trailers; NEVER author or
  committer names, emails, logins or Co-Authored-By trailers);
- ``record_cf_verdict.attribute_commit_authors`` + task records;
- ``publications.jsonl`` via ``model_stats_rows.read_publications``;
- PR ``### Cross-family review`` comments (when GitHub access is enabled);
- declared ``record_paths`` (KubeDojo ledger/rebinds, A1 ``lesson-<n>.writer.yaml``);
- optional ``archived_dispatch`` metadata in Git;
- off-Git A1 ``findings_db`` attempts and late ``publications.jsonl`` imports via host-local
  watermarks under ``batch_state/credits/<repo>.watermarks.json`` (never inside
  ``credits/summary.json``, F9).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml

from lu_machinery.api import model_stats_rows
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.credits.schema import (
    ROW_SCHEMA,
    CreditsError,
    SurfaceConfig,
    SurfaceMap,
    canonical_row_line,
    findings_attempt_digest,
    format_summary_json,
    is_valid_page_id,
    load_surface_map,
    parse_canonical_row,
    reduce_summary,
    resolve_model_identity,
    sha256_bytes,
    task_record_digest,
)
from lu_machinery.orchestration.fleet_repos import repository_identity
from lu_machinery.review import record_cf_verdict
from lu_machinery.review.model_catalog import load_current_model_catalog

_GIT_TIMEOUT_S = 60.0
_GH_TIMEOUT_S = 30.0
_JSON_MAX_DEPTH = 16
_PR_SUFFIX_RE = re.compile(r"\(#([1-9][0-9]*)\)\s*$")
_X_AGENT_RE = re.compile(r"(?m)^X-Agent:[^\r\n]*")
_TASK_ID_RE = re.compile(r"[a-z0-9._-]{1,120}\Z")
_SHA1_RE = re.compile(r"[0-9a-f]{40}\Z")
_HEAD_SHORT_RE = re.compile(r"[0-9a-f]{7,40}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_PR_COMMENT_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}/pull/[1-9][0-9]*#issuecomment-[1-9][0-9]*\Z"
)
_DATE_PREFIX_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_ARCHIVE_AGENT_MODEL_RE = re.compile(r"\(([^)]+)\)")
_COMMENT_FIELDS: dict[str, re.Pattern[str]] = {
    "head": re.compile(r"(?m)^head:\s*([0-9a-f]{7,40})\s*$"),
    "verdict": re.compile(r"(?m)^VERDICT:\s*([A-Z][A-Z0-9_-]*)\s*$"),
    "reviewer": re.compile(r"(?m)^Reviewer model:\s*(\S+)\s*$"),
    "author": re.compile(r"(?m)^Authored by:\s*(.+?)\s*$"),
    "task": re.compile(r"(?m)^Task id:\s*(\S+)\s*$"),
}
_VERDICT_ALIASES = {
    "APPROVE": "APPROVED",
    "APPROVED": "APPROVED",
    "CHANGES_REQUESTED": "CHANGES_REQUESTED",
    "BLOCKED": "BLOCKED",
    "REVISE": "REVISE",
    "REJECTED": "REJECTED",
}


@dataclass(frozen=True)
class SyncResult:
    repo: str
    commits_walked: int
    rows_appended: int
    pages_updated: tuple[str, ...]
    summary_changed: bool
    dry_run: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "commits_walked": self.commits_walked,
            "rows_appended": self.rows_appended,
            "pages_updated": list(self.pages_updated),
            "summary_changed": self.summary_changed,
            "dry_run": self.dry_run,
        }


def _git_text(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=check,
        env=sanitized_git_env(),
        timeout=_GIT_TIMEOUT_S,
    )


def _git_bytes(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), *args],
        capture_output=True,
        check=check,
        env=sanitized_git_env(),
        timeout=_GIT_TIMEOUT_S,
    )


def _git_blob(repo_root: Path, rev: str, rel_path: str) -> bytes | None:
    proc = _git_bytes(repo_root, "cat-file", "blob", f"{rev}:{rel_path}", check=False)
    return proc.stdout if proc.returncode == 0 else None


def _git_rev_parse(repo_root: Path, rev: str) -> str | None:
    proc = _git_text(repo_root, "rev-parse", "--verify", f"{rev}^{{commit}}", check=False)
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and _SHA1_RE.fullmatch(sha) else None


def _git_last_commit_for_path(repo_root: Path, head_sha: str, rel_path: str, fallback_date: str) -> tuple[str, str]:
    proc = _git_text(repo_root, "log", "-1", "--format=%H%x1f%cs", head_sha, "--", rel_path, check=False)
    if proc.returncode == 0:
        line = proc.stdout.strip()
        if "\x1f" in line:
            sha, commit_date = line.split("\x1f", 1)
            sha = sha.strip()
            if _SHA1_RE.fullmatch(sha):
                return sha, _extract_date(commit_date, fallback_date)
    return head_sha, fallback_date


def _gh_run(args: Sequence[str], *, text: bool = True) -> subprocess.CompletedProcess[Any]:
    """Run a read-only GitHub API call through the shared ``github_client``."""
    return cast(
        subprocess.CompletedProcess[Any],
        github_client.run(
            ["gh", *args],
            capture_output=True,
            text=text,
            check=False,
            timeout=_GH_TIMEOUT_S,
        ),
    )


def _is_github_status(proc: subprocess.CompletedProcess[Any], statuses: tuple[int, ...]) -> bool:
    result = getattr(proc, "github_result", None)
    if result is not None and getattr(result, "status", None) in statuses:
        return True
    err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode("utf-8", errors="ignore")
    try:
        parsed = json_depth.loads(err, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        return False
    return isinstance(parsed, dict) and parsed.get("status") in statuses


def _default_pr_comments_fetcher(repo_slug: str, pr_number: int) -> list[dict[str, Any]]:
    """Fetch PR comments via ``github_client`` REST pagination, dropping untrusted/edited comments and logins."""
    proc = _gh_run(
        [
            "api",
            "--paginate",
            f"repos/{repo_slug}/issues/{pr_number}/comments?per_page=100",
        ],
        text=True,
    )
    if proc.returncode != 0:
        raise CreditsError("source_unavailable", f"github_comments: PR #{pr_number} unreadable")
    try:
        raw = json_depth.loads(proc.stdout or "[]", max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError) as exc:
        raise CreditsError("source_unavailable", f"github_comments: PR #{pr_number} malformed JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise CreditsError("source_unavailable", f"github_comments: PR #{pr_number} expected JSON list")
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        association = item.get("author_association")
        if association not in record_cf_verdict.TRUSTED_ASSOCIATIONS:
            continue
        created_at = item.get("created_at")
        updated_at = item.get("updated_at")
        if updated_at is not None and updated_at != created_at:
            continue
        out.append({
            "body": item.get("body"),
            "created_at": created_at,
            "updated_at": updated_at,
            "author_association": association,
            "html_url": item.get("html_url"),
        })
    return out


def _default_github_blob_fetcher(repo_slug: str, ref: str, rel_path: str) -> bytes | None:
    proc = _gh_run(
        [
            "api",
            f"repos/{repo_slug}/contents/{rel_path}?ref={ref}",
            "-H",
            "Accept: application/vnd.github.raw+json",
        ],
        text=False,
    )
    if proc.returncode == 0:
        return proc.stdout if isinstance(proc.stdout, bytes) else proc.stdout.encode("utf-8")
    if _is_github_status(proc, (404,)):
        return None
    raise CreditsError("source_unavailable", f"github_blob: {repo_slug}@{ref}:{rel_path} unreadable")


def _default_github_commit_sha_fetcher(repo_slug: str, short_sha: str) -> str | None:
    proc = _gh_run(["api", f"repos/{repo_slug}/commits/{short_sha}"], text=True)
    if proc.returncode != 0:
        if _is_github_status(proc, (404, 422)):
            return None
        raise CreditsError("source_unavailable", f"github_commit: {repo_slug}@{short_sha} unreadable")
    try:
        payload = json_depth.loads(proc.stdout or "{}", max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        return None
    sha = payload.get("sha") if isinstance(payload, dict) else None
    return sha if isinstance(sha, str) and _SHA1_RE.fullmatch(sha) else None


def _normalize_task_id(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    token = raw.strip()
    return token if _TASK_ID_RE.fullmatch(token) else None


def _extract_date(raw: object, fallback: str) -> str:
    if isinstance(raw, str):
        match = _DATE_PREFIX_RE.match(raw.strip())
        if match:
            return match.group(1)
    return fallback


def _build_row(
    *,
    surface: str,
    page: str,
    role: str,
    model: str | None,
    family: str,
    unknown_reason: str | None,
    verdict: str | None,
    round_num: int,
    task: str | None,
    pr: int | None,
    commit: str | None,
    row_date: str,
    page_sha256: str | None,
    checked_head: str | None,
    checked_sha256: str | None,
    checked_unknown_reason: str | None,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "schema": ROW_SCHEMA,
        "surface": surface,
        "page": page,
        "role": role,
        "model": model,
        "family": family,
        "verdict": verdict,
        "round": round_num,
        "task": task,
        "pr": pr,
        "commit": commit,
        "date": row_date,
        "page_sha256": page_sha256,
        "checked_head": checked_head,
        "checked_sha256": checked_sha256,
        "evidence": evidence,
    }
    if model is None:
        row["unknown_reason"] = unknown_reason or "not_recorded"
    if role in ("reviewer", "verifier") and checked_sha256 is None:
        row["checked_unknown_reason"] = checked_unknown_reason or "not_recorded"
    return row


def _load_existing_rows(
    repo_root: Path,
    surface_map: SurfaceMap,
    *,
    catalog: Mapping[str, Any],
) -> tuple[dict[tuple[str, str], list[str]], dict[tuple[str, str], list[dict[str, Any]]]]:
    lines_by_page: dict[tuple[str, str], list[str]] = {}
    parsed_by_page: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for surface in surface_map.surfaces:
        rec_dir = repo_root / surface.record_dir
        if not rec_dir.is_dir():
            continue
        for file_path in sorted(rec_dir.rglob("*.jsonl")):
            if not file_path.is_file() or file_path.is_symlink():
                continue
            rel = file_path.relative_to(repo_root).as_posix()
            page_id = surface.page_id_for_row_file(rel)
            if page_id is None:
                continue
            raw_lines = [line for line in file_path.read_text(encoding="utf-8").splitlines() if line]
            rows = [parse_canonical_row(line, catalog=catalog) for line in raw_lines]
            lines_by_page[(surface.surface, page_id)] = raw_lines
            parsed_by_page[(surface.surface, page_id)] = rows
    return lines_by_page, parsed_by_page


def _watermarks_path(batch_state_dir: Path | None, repo_key: str) -> Path | None:
    if batch_state_dir is None:
        return None
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", repo_key)
    return batch_state_dir / "credits" / f"{safe}.watermarks.json"


def _load_watermarks(path: Path | None) -> dict[str, int | str]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=8)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, int | str] = {}
    for k, v in data.items():
        if not isinstance(k, str):
            continue
        if (type(v) is int and v >= 0) or (
            k == "summary_sha256" and isinstance(v, str) and _SHA256_RE.fullmatch(v)
        ):
            out[k] = v
    return out


def _save_watermarks(path: Path | None, watermarks: Mapping[str, int | str]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(sorted(watermarks.items())), sort_keys=True, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _parse_review_comment(comment: Mapping[str, Any]) -> dict[str, Any] | None:
    """Parse one trusted, unedited verdict recorder PR comment without reading any user login."""
    if comment.get("author_association") not in record_cf_verdict.TRUSTED_ASSOCIATIONS:
        return None
    created_at = comment.get("created_at")
    updated_at = comment.get("updated_at")
    if updated_at is not None and updated_at != created_at:
        return None
    body = comment.get("body")
    if not isinstance(body, str):
        return None
    if not (
        body.startswith("### Cross-family review")
        or body.startswith("### Adversarial red-team review")
        or record_cf_verdict.MARKER_PREFIX in body
    ):
        return None
    marker = record_cf_verdict.parse_marker(body)
    prefix = body.split("<details>", 1)[0]
    extracted: dict[str, str | None] = {}
    for key, pattern in _COMMENT_FIELDS.items():
        match = pattern.search(prefix)
        extracted[key] = match.group(1).strip() if match else None

    raw_head = marker["sha"] if marker and "sha" in marker else extracted["head"]
    head = raw_head if isinstance(raw_head, str) and _HEAD_SHORT_RE.fullmatch(raw_head) else None
    verdict_raw = marker["verdict"] if marker and "verdict" in marker else extracted["verdict"]
    verdict = _VERDICT_ALIASES.get(verdict_raw) if isinstance(verdict_raw, str) else None
    if verdict is None:
        return None
    reviewer = marker["model"] if marker and "model" in marker else extracted["reviewer"]
    task = marker["task"] if marker and "task" in marker else extracted["task"]
    authors: list[str] = []
    if extracted["author"]:
        authors = list(dict.fromkeys(part.strip() for part in extracted["author"].split(",") if part.strip()))

    raw_url = comment.get("html_url")
    safe_url = raw_url if isinstance(raw_url, str) and _PR_COMMENT_URL_RE.fullmatch(raw_url) else None
    return {
        "head": head,
        "verdict": verdict,
        "reviewer": reviewer,
        "authors": authors,
        "task": _normalize_task_id(task),
        "url": safe_url,
        "created_at": created_at if isinstance(created_at, str) else None,
    }


def _read_local_publications_lines(batch_state_dir: Path | None) -> list[dict[str, Any]]:
    if batch_state_dir is None:
        return []
    path = batch_state_dir / model_stats_rows.ROWS_DIR / model_stats_rows.PUBLICATIONS_FILE
    if not path.is_file():
        return []
    counts: model_stats_rows.Counter[str] = model_stats_rows.Counter()
    return model_stats_rows._publication_lines(path, counts)


def _read_task_record_dict(task_root: Path | None, task_id: str) -> dict[str, Any] | None:
    if task_root is None or not _TASK_ID_RE.fullmatch(task_id):
        return None
    for candidate in (task_root / f"{task_id}.json", task_root / "archive" / f"{task_id}.json"):
        try:
            resolved = candidate.resolve()
            if not resolved.is_relative_to(task_root.resolve()) or not resolved.is_file():
                continue
            parsed = json_depth.loads(resolved.read_text(encoding="utf-8"), max_depth=32)
            if isinstance(parsed, dict):
                return parsed
        except (OSError, ValueError, RecursionError):
            continue
    return None


def _parse_ledger_pages(raw_bytes: bytes | None) -> dict[str, dict[str, Any]]:
    if not raw_bytes:
        return {}
    try:
        data = json_depth.loads(raw_bytes, max_depth=24)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    pages = data.get("pages")
    if isinstance(pages, list):
        return {
            str(item["path"]): item
            for item in pages
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        }
    if isinstance(pages, dict):
        return {str(k): v for k, v in pages.items() if isinstance(v, dict)}
    return {}


def _ledger_page_id(raw_path: str, surface: SurfaceConfig) -> str | None:
    direct = surface.page_id_for_path(raw_path)
    if direct is not None:
        return direct
    candidate = raw_path.removesuffix(".md").removesuffix(".mdx")
    return candidate if is_valid_page_id(candidate) and candidate not in surface.exclude_pages else None


def _derive_kubedojo_ledger_rows(
    *,
    repo_root: Path,
    surface: SurfaceConfig,
    ledger_rel: str,
    commit_sha: str,
    commit_date: str,
    pr_number: int | None,
    catalog: Mapping[str, Any],
    only_page: tuple[str, str] | None,
) -> list[tuple[tuple[str, str], dict[str, Any]]]:
    cur_pages = _parse_ledger_pages(_git_blob(repo_root, commit_sha, ledger_rel))
    prev_pages = _parse_ledger_pages(_git_blob(repo_root, f"{commit_sha}^", ledger_rel))
    evidence = {"kind": "git", "path": ledger_rel, "commit": commit_sha}
    derived: list[tuple[tuple[str, str], dict[str, Any]]] = []
    for raw_path in sorted(cur_pages):
        entry = cur_pages[raw_path]
        if prev_pages.get(raw_path) == entry:
            continue
        page_id = _ledger_page_id(raw_path, surface)
        if page_id is None:
            continue
        if only_page is not None and only_page != (surface.surface, page_id):
            continue
        sa = entry.get("source_acceptance")
        if not isinstance(sa, dict):
            continue
        raw_digest = sa.get("page_digest")
        page_digest = raw_digest if isinstance(raw_digest, str) and _SHA256_RE.fullmatch(raw_digest) else None

        author_obj = sa.get("author")
        if isinstance(author_obj, dict) and author_obj.get("identity") is not None:
            model, family, unknown = resolve_model_identity(author_obj.get("identity"), catalog=catalog)
            derived.append((
                (surface.surface, page_id),
                _build_row(
                    surface=surface.surface,
                    page=page_id,
                    role="reviser",
                    model=model,
                    family=family,
                    unknown_reason=unknown,
                    verdict=None,
                    round_num=0,
                    task=_normalize_task_id(author_obj.get("task_id")),
                    pr=pr_number,
                    commit=commit_sha,
                    row_date=commit_date,
                    page_sha256=page_digest,
                    checked_head=None,
                    checked_sha256=None,
                    checked_unknown_reason=None,
                    evidence=evidence,
                ),
            ))

        verifier_obj = sa.get("verifier")
        if isinstance(verifier_obj, dict) and verifier_obj.get("identity") is not None:
            model, family, unknown = resolve_model_identity(verifier_obj.get("identity"), catalog=catalog)
            derived.append((
                (surface.surface, page_id),
                _build_row(
                    surface=surface.surface,
                    page=page_id,
                    role="verifier",
                    model=model,
                    family=family,
                    unknown_reason=unknown,
                    verdict="SUPPORTED",
                    round_num=1,
                    task=_normalize_task_id(verifier_obj.get("task_id")),
                    pr=pr_number,
                    commit=commit_sha,
                    row_date=commit_date,
                    page_sha256=page_digest,
                    checked_head=commit_sha,
                    checked_sha256=page_digest,
                    checked_unknown_reason="not_recorded" if page_digest is None else None,
                    evidence=evidence,
                ),
            ))

        editorial_obj = sa.get("editorial")
        ed_reviewer = editorial_obj.get("reviewer") if isinstance(editorial_obj, dict) else None
        if isinstance(ed_reviewer, dict) and ed_reviewer.get("identity") is not None:
            model, family, unknown = resolve_model_identity(ed_reviewer.get("identity"), catalog=catalog)
            derived.append((
                (surface.surface, page_id),
                _build_row(
                    surface=surface.surface,
                    page=page_id,
                    role="verifier",
                    model=model,
                    family=family,
                    unknown_reason=unknown,
                    verdict="APPROVED",
                    round_num=1,
                    task=_normalize_task_id(ed_reviewer.get("task_id")),
                    pr=pr_number,
                    commit=commit_sha,
                    row_date=commit_date,
                    page_sha256=page_digest,
                    checked_head=commit_sha,
                    checked_sha256=page_digest,
                    checked_unknown_reason="not_recorded" if page_digest is None else None,
                    evidence=evidence,
                ),
            ))
    return derived


def _derive_kubedojo_rebind_rows(
    *,
    repo_root: Path,
    surface: SurfaceConfig,
    rebind_rel: str,
    match: re.Match[str] | bool,
    commit_sha: str,
    commit_date: str,
    pr_number: int | None,
    catalog: Mapping[str, Any],
    only_page: tuple[str, str] | None,
) -> list[tuple[tuple[str, str], dict[str, Any]]]:
    blob = _git_blob(repo_root, commit_sha, rebind_rel)
    if not blob:
        return []
    try:
        data = json_depth.loads(blob, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        return []
    if not isinstance(data, dict):
        return []
    raw_page = (
        match.group("page")
        if isinstance(match, re.Match) and "page" in match.groupdict()
        else data.get("path")
    )
    if not isinstance(raw_page, str):
        return []
    page_id = _ledger_page_id(raw_page, surface)
    if page_id is None or (only_page is not None and only_page != (surface.surface, page_id)):
        return []
    raw_digest = data.get("page_digest") or data.get("new_digest")
    page_digest = raw_digest if isinstance(raw_digest, str) and _SHA256_RE.fullmatch(raw_digest) else None
    verifier = data.get("verifier") or data.get("reviewer")
    identity = verifier.get("identity") if isinstance(verifier, dict) else verifier
    if identity is None:
        return []
    model, family, unknown = resolve_model_identity(identity, catalog=catalog)
    return [(
        (surface.surface, page_id),
        _build_row(
            surface=surface.surface,
            page=page_id,
            role="verifier",
            model=model,
            family=family,
            unknown_reason=unknown,
            verdict="SUPPORTED",
            round_num=1,
            task=_normalize_task_id(verifier.get("task_id") if isinstance(verifier, dict) else data.get("task_id")),
            pr=pr_number,
            commit=commit_sha,
            row_date=commit_date,
            page_sha256=page_digest,
            checked_head=commit_sha,
            checked_sha256=page_digest,
            checked_unknown_reason="not_recorded" if page_digest is None else None,
            evidence={"kind": "git", "path": rebind_rel, "commit": commit_sha},
        ),
    )]


def _derive_a1_lesson_state_rows(
    *,
    repo_root: Path,
    surface: SurfaceConfig,
    state_rel: str,
    match: re.Match[str] | bool,
    commit_sha: str,
    commit_date: str,
    pr_number: int | None,
    catalog: Mapping[str, Any],
    only_page: tuple[str, str] | None,
    existing_has_writer: bool,
) -> list[tuple[tuple[str, str], dict[str, Any]]]:
    if not state_rel.endswith(".writer.yaml") or not isinstance(match, re.Match):
        return []
    groups = match.groupdict()
    slug = groups.get("slug")
    lesson = groups.get("lesson")
    page_id = groups.get("page") or (f"{slug}/{lesson}" if slug and lesson else None)
    if not page_id or not is_valid_page_id(page_id):
        return []
    if only_page is not None and only_page != (surface.surface, page_id):
        return []
    blob = _git_blob(repo_root, commit_sha, state_rel)
    if not blob:
        return []
    try:
        meta = yaml.safe_load(blob.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return []
    if not isinstance(meta, dict):
        return []
    model, family, unknown = resolve_model_identity(meta.get("model"), catalog=catalog)
    page_digest = meta.get("lesson_sha256")
    if not (isinstance(page_digest, str) and _SHA256_RE.fullmatch(page_digest)):
        page_digest = None
    return [(
        (surface.surface, page_id),
        _build_row(
            surface=surface.surface,
            page=page_id,
            role="reviser" if existing_has_writer else "writer",
            model=model,
            family=family,
            unknown_reason=unknown,
            verdict=None,
            round_num=0,
            task=_normalize_task_id(meta.get("task_id")),
            pr=pr_number,
            commit=commit_sha,
            row_date=commit_date,
            page_sha256=page_digest,
            checked_head=None,
            checked_sha256=None,
            checked_unknown_reason=None,
            evidence={"kind": "git", "path": state_rel, "commit": commit_sha},
        ),
    )]


def _derive_archived_dispatch_rows(
    *,
    repo_root: Path,
    surface: SurfaceConfig,
    head_sha: str,
    head_date: str,
    catalog: Mapping[str, Any],
    only_page: tuple[str, str] | None,
) -> list[tuple[tuple[str, str], dict[str, Any]]]:
    adapter = surface.archive_adapter
    if adapter is None or adapter.kind != "archived_dispatch":
        return []
    ls_proc = _git_text(repo_root, "ls-tree", "-r", "--name-only", head_sha, check=False)
    if ls_proc.returncode != 0:
        return []
    all_files = ls_proc.stdout.splitlines()
    page_ids = sorted({
        pid
        for rel in all_files
        if (pid := surface.page_id_for_path(rel)) is not None
    })
    derived: list[tuple[tuple[str, str], dict[str, Any]]] = []
    for page_id in page_ids:
        if only_page is not None and only_page != (surface.surface, page_id):
            continue
        prefix = adapter.path_template.format(page=page_id).rstrip("/") + "/"
        meta_files = sorted(f for f in all_files if f.startswith(prefix) and f.endswith("-meta.json"))
        if not meta_files:
            continue
        writes: list[tuple[str, str, str, str]] = []  # (raw_model, path, date, meta_commit)
        revisers: list[tuple[str, str, str, str]] = []
        reviews: list[tuple[str, str, str, str]] = []
        for meta_rel in meta_files:
            blob = _git_blob(repo_root, head_sha, meta_rel)
            if not blob:
                continue
            try:
                meta = json_depth.loads(blob, max_depth=_JSON_MAX_DEPTH)
            except (ValueError, RecursionError):
                continue
            if not isinstance(meta, dict) or not meta.get("ok"):
                continue
            agent_text = meta.get("agent")
            if not isinstance(agent_text, str):
                continue
            model_match = _ARCHIVE_AGENT_MODEL_RE.search(agent_text)
            if not model_match or model_match.group(1).strip().lower() == "auto":
                continue
            raw_model = model_match.group(1).strip()
            meta_commit, meta_commit_date = _git_last_commit_for_path(repo_root, head_sha, meta_rel, head_date)
            meta_date = _extract_date(meta.get("finished_at") or meta.get("started_at"), meta_commit_date)
            phase = meta.get("phase")
            if phase == "write":
                writes.append((raw_model, meta_rel, meta_date, meta_commit))
            elif phase in {"write-fix", "section-rewrite"}:
                revisers.append((raw_model, meta_rel, meta_date, meta_commit))
            elif phase == "review":
                reviews.append((raw_model, meta_rel, meta_date, meta_commit))

        distinct_write_models = list(dict.fromkeys(m for m, _, _, _ in writes))
        if len(distinct_write_models) == 1:
            raw_model, meta_rel, meta_date, meta_commit = writes[0]
            model, family, unknown = resolve_model_identity(raw_model, catalog=catalog)
            derived.append((
                (surface.surface, page_id),
                _build_row(
                    surface=surface.surface,
                    page=page_id,
                    role="writer",
                    model=model,
                    family=family,
                    unknown_reason=unknown,
                    verdict=None,
                    round_num=0,
                    task=None,
                    pr=None,
                    commit=meta_commit,
                    row_date=meta_date,
                    page_sha256=None,
                    checked_head=None,
                    checked_sha256=None,
                    checked_unknown_reason=None,
                    evidence={"kind": "git", "path": meta_rel, "commit": meta_commit},
                ),
            ))
        elif len(distinct_write_models) > 1:
            _, meta_rel, meta_date, meta_commit = writes[0]
            derived.append((
                (surface.surface, page_id),
                _build_row(
                    surface=surface.surface,
                    page=page_id,
                    role="writer",
                    model=None,
                    family="unknown",
                    unknown_reason="ambiguous_record",
                    verdict=None,
                    round_num=0,
                    task=None,
                    pr=None,
                    commit=meta_commit,
                    row_date=meta_date,
                    page_sha256=None,
                    checked_head=None,
                    checked_sha256=None,
                    checked_unknown_reason=None,
                    evidence={"kind": "git", "path": meta_rel, "commit": meta_commit},
                ),
            ))

        for raw_model, meta_rel, meta_date, meta_commit in revisers:
            model, family, unknown = resolve_model_identity(raw_model, catalog=catalog)
            derived.append((
                (surface.surface, page_id),
                _build_row(
                    surface=surface.surface,
                    page=page_id,
                    role="reviser",
                    model=model,
                    family=family,
                    unknown_reason=unknown,
                    verdict=None,
                    round_num=0,
                    task=None,
                    pr=None,
                    commit=meta_commit,
                    row_date=meta_date,
                    page_sha256=None,
                    checked_head=None,
                    checked_sha256=None,
                    checked_unknown_reason=None,
                    evidence={"kind": "git", "path": meta_rel, "commit": meta_commit},
                ),
            ))

        for idx, (raw_model, meta_rel, meta_date, meta_commit) in enumerate(reviews, 1):
            model, family, unknown = resolve_model_identity(raw_model, catalog=catalog)
            derived.append((
                (surface.surface, page_id),
                _build_row(
                    surface=surface.surface,
                    page=page_id,
                    role="verifier",
                    model=model,
                    family=family,
                    unknown_reason=unknown,
                    verdict="APPROVED",
                    round_num=idx,
                    task=None,
                    pr=None,
                    commit=meta_commit,
                    row_date=meta_date,
                    page_sha256=None,
                    checked_head=None,
                    checked_sha256=None,
                    checked_unknown_reason="not_recorded",
                    evidence={"kind": "git", "path": meta_rel, "commit": meta_commit},
                ),
            ))
    return derived


def _resolve_manifest_lesson_sha(
    manifest_sha: str,
    *,
    task_id: str | None,
    review_id: str,
    attempt_id: str,
    task_root: Path | None,
    batch_state_dir: Path | None,
    manifest_pins: Mapping[str, str],
) -> tuple[str | None, str | None]:
    """Resolve ``inputs.lesson.sha256`` for *manifest_sha* after verifying the manifest digest.

    Returns ``(checked_sha256, checked_unknown_reason)``.
    """
    if manifest_sha in manifest_pins:
        pin = manifest_pins[manifest_sha]
        if isinstance(pin, str) and _SHA256_RE.fullmatch(pin):
            return pin, None
        return None, "not_recorded"

    candidates: list[Path] = []
    if task_id is not None:
        task_dict = _read_task_record_dict(task_root, task_id)
        if isinstance(task_dict, dict):
            opts = task_dict.get("options")
            if isinstance(opts, Mapping) and isinstance(opts.get("review_attempt"), str):
                candidates.append(Path(opts["review_attempt"]))
            contract = task_dict.get("review_contract")
            if isinstance(contract, Mapping) and isinstance(contract.get("manifest_path"), str):
                candidates.append(Path(contract["manifest_path"]))
            attempt_meta = task_dict.get("review_attempt")
            if isinstance(attempt_meta, Mapping) and isinstance(attempt_meta.get("manifest_path"), str):
                candidates.append(Path(attempt_meta["manifest_path"]))
        if task_root is not None:
            candidates.append(task_root / f"{task_id}.inputs" / "manifest.yaml")
    if batch_state_dir is not None:
        candidates.extend([
            batch_state_dir / "review-receipts" / review_id / "manifest.yaml",
            batch_state_dir / "review-receipts" / review_id / f"{attempt_id}.manifest.yaml",
            batch_state_dir / "review-findings" / "manifests" / f"{manifest_sha}.yaml",
        ])

    for path in candidates:
        try:
            if not path.is_file():
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        if sha256_bytes(raw) != manifest_sha:
            continue
        try:
            parsed = yaml.safe_load(raw)
        except yaml.YAMLError:
            continue
        if not isinstance(parsed, Mapping):
            return None, "not_recorded"
        inputs = parsed.get("inputs")
        lesson = inputs.get("lesson") if isinstance(inputs, Mapping) else None
        lesson_sha = lesson.get("sha256") if isinstance(lesson, Mapping) else None
        if isinstance(lesson_sha, str) and _SHA256_RE.fullmatch(lesson_sha):
            return lesson_sha, None
        return None, "not_recorded"

    return None, "manifest_unavailable"


def _derive_findings_db_rows(
    *,
    surface: SurfaceConfig,
    db_file: Path,
    since_seq: int,
    catalog: Mapping[str, Any],
    manifest_pins: Mapping[str, str],
    only_page: tuple[str, str] | None,
    task_root: Path | None = None,
    batch_state_dir: Path | None = None,
    valid_pages: set[tuple[str, str]] | None = None,
    deleted_pages: set[tuple[str, str]] | None = None,
    existing_rows_by_page: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> tuple[list[tuple[tuple[str, str], dict[str, Any]]], int]:
    """Read new lesson-review attempts from ``findings_db`` read-only above ``since_seq``."""
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise CreditsError("source_unavailable", f"findings_db: {type(exc).__name__}") from exc
    try:
        rows = conn.execute(
            "SELECT * FROM attempts WHERE kind = 'lesson' AND seed_id IS NULL AND seq > ? ORDER BY seq",
            (since_seq,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise CreditsError("source_unavailable", f"findings_db: {type(exc).__name__}") from exc
    finally:
        conn.close()

    watermark_seq = since_seq
    advance_wm = True
    # Track existing findings_db attempts by evidence key so unadvanced watermarks stay idempotent.
    existing_round_by_key: dict[tuple[str, str], int] = {}
    existing_resolved_keys: set[tuple[str, str]] = set()
    rounds_by_page: dict[str, int] = {}
    for pid, page_rows in (existing_rows_by_page or {}).items():
        seen_keys_for_page: set[str] = set()
        for existing_row in page_rows:
            ev = existing_row.get("evidence")
            if not isinstance(ev, Mapping) or ev.get("store") != "findings_db":
                continue
            ev_key = ev.get("key")
            if isinstance(ev_key, str):
                seen_keys_for_page.add(ev_key)
                existing_round_by_key.setdefault((pid, ev_key), int(existing_row.get("round") or 1))
                if existing_row.get("checked_sha256") is not None:
                    existing_resolved_keys.add((pid, ev_key))
        rounds_by_page[pid] = len(seen_keys_for_page)

    derived: list[tuple[tuple[str, str], dict[str, Any]]] = []
    for row in rows:
        attempt = dict(row)
        seq = attempt.get("seq")
        slug = attempt.get("slug")
        lesson_n = attempt.get("lesson_n")
        if not isinstance(slug, str) or type(lesson_n) is not int or lesson_n < 1:
            if advance_wm and isinstance(seq, int) and seq > watermark_seq:
                watermark_seq = seq
            continue
        page_id = f"{slug}/{lesson_n}"
        if not is_valid_page_id(page_id):
            if advance_wm and isinstance(seq, int) and seq > watermark_seq:
                watermark_seq = seq
            continue
        if valid_pages is not None and (surface.surface, page_id) not in valid_pages:
            # Advance past lessons deleted from Git history; hold watermark for pre-merge lessons not yet landed (F12).
            if deleted_pages is not None and (surface.surface, page_id) in deleted_pages:
                if advance_wm and isinstance(seq, int) and seq > watermark_seq:
                    watermark_seq = seq
            else:
                advance_wm = False
            continue
        if only_page is not None and only_page != (surface.surface, page_id):
            continue
        level = attempt.get("level") or surface.findings_level
        ev_key = f"{level}/{attempt['review_id']}/{attempt['attempt_id']}"
        if (page_id, ev_key) in existing_resolved_keys:
            if advance_wm and isinstance(seq, int) and seq > watermark_seq:
                watermark_seq = seq
            continue
        if (page_id, ev_key) in existing_round_by_key:
            round_num = existing_round_by_key[(page_id, ev_key)]
        else:
            rounds_by_page[page_id] = rounds_by_page.get(page_id, 0) + 1
            round_num = rounds_by_page[page_id]
            existing_round_by_key[(page_id, ev_key)] = round_num
        model, family, unknown = resolve_model_identity(attempt.get("reviewer_model"), catalog=catalog)
        task_id = _normalize_task_id(attempt.get("task_id"))
        manifest_sha = attempt.get("manifest_sha256")
        checked_head = manifest_sha if isinstance(manifest_sha, str) and _SHA256_RE.fullmatch(manifest_sha) else None
        if checked_head is not None:
            checked_sha, checked_unknown = _resolve_manifest_lesson_sha(
                checked_head,
                task_id=task_id,
                review_id=str(attempt.get("review_id") or ""),
                attempt_id=str(attempt.get("attempt_id") or ""),
                task_root=task_root,
                batch_state_dir=batch_state_dir,
                manifest_pins=manifest_pins,
            )
        else:
            checked_sha, checked_unknown = None, "not_recorded"
        if checked_unknown == "manifest_unavailable":
            advance_wm = False
        elif advance_wm and isinstance(seq, int) and seq > watermark_seq:
            watermark_seq = seq
        evidence = {
            "kind": "store",
            "store": "findings_db",
            "key": ev_key,
            "sha256": findings_attempt_digest(attempt),
        }
        verdict = attempt.get("verdict")
        verdict_str = verdict if isinstance(verdict, str) and verdict else "FAILED"
        derived.append((
            (surface.surface, page_id),
            _build_row(
                surface=surface.surface,
                page=page_id,
                role="verifier",
                model=model,
                family=family,
                unknown_reason=unknown,
                verdict=verdict_str,
                round_num=round_num,
                task=task_id,
                pr=None,
                commit=None,
                row_date=_extract_date(attempt.get("validated_at"), "1970-01-01"),
                page_sha256=None,
                checked_head=checked_head,
                checked_sha256=checked_sha,
                checked_unknown_reason=checked_unknown if checked_sha is None else None,
                evidence=evidence,
            ),
        ))
    return derived, watermark_seq


def _walk_commits(
    repo_root: Path,
    since_commit: str | None,
) -> list[tuple[str, str, str, str, list[tuple[str, str, str | None]]]]:
    """Return first-parent commits in chronological order as ``(sha, YYYY-MM-DD, subject, body, changes)``.

    Uses one ``git log`` invocation (no per-commit ``diff-tree`` subprocesses) and never requests
    Git author or committer names or emails (design §8).
    """
    rev_range = f"{since_commit}..HEAD" if since_commit else "HEAD"
    proc = _git_text(
        repo_root,
        "log",
        "--first-parent",
        "--reverse",
        "--root",
        "--name-status",
        "-M",
        "--format=%x1e%H%x1f%cs%x1f%s%x1f%B%x1f",
        rev_range,
        check=False,
    )
    if proc.returncode != 0:
        raise CreditsError("git_error", f"git log failed for range {rev_range!r}")
    commits: list[tuple[str, str, str, str, list[tuple[str, str, str | None]]]] = []
    for record in proc.stdout.split("\x1e"):
        if not record:
            continue
        parts = record.split("\x1f", 4)
        if len(parts) != 5:
            continue
        sha, commit_date, subject, body, files_block = parts
        sha = sha.strip()
        if not _SHA1_RE.fullmatch(sha):
            continue
        changes: list[tuple[str, str, str | None]] = []
        for line in files_block.splitlines():
            if not line:
                continue
            cols = line.split("\t")
            status = cols[0]
            if status.startswith("R") and len(cols) == 3:
                changes.append((status, cols[1], cols[2]))
            elif len(cols) >= 2:
                changes.append((status, cols[1], None))
        commits.append((sha, commit_date, subject, body, changes))
    return commits


def sync_repo(
    repo_root: Path,
    *,
    repo_slug: str,
    repo_key: str | None = None,
    credits_map_rel: str = "credits/surfaces.v1.json",
    since_commit: str | None = None,
    only_page: tuple[str, str] | None = None,
    dry_run: bool = False,
    use_github: bool = True,
    task_root: Path | None = None,
    batch_state_dir: Path | None = None,
    findings_db_paths: Mapping[str, Path] | None = None,
    manifest_pins: Mapping[str, str] | None = None,
    catalog: Mapping[str, Any] | None = None,
    pr_comments_fetcher: Callable[[str, int], list[dict[str, Any]]] | None = None,
    github_blob_fetcher: Callable[[str, str, str], bytes | None] | None = None,
    github_commit_sha_fetcher: Callable[[str, str], str | None] | None = None,
) -> SyncResult:
    """Derive and idempotently append ``page_credits.v1`` rows and regenerate ``credits/summary.json``."""
    root = Path(repo_root).resolve()
    surface_map = load_surface_map(root / credits_map_rel)
    source_catalog = dict(catalog) if catalog is not None else load_current_model_catalog()
    comments_fn = pr_comments_fetcher or _default_pr_comments_fetcher
    blob_fn = github_blob_fetcher or _default_github_blob_fetcher
    commit_sha_fn = github_commit_sha_fetcher or _default_github_commit_sha_fetcher
    effective_task_root = task_root if task_root is not None else (
        batch_state_dir / "tasks" if batch_state_dir is not None else None
    )

    lines_by_page, parsed_by_page = _load_existing_rows(root, surface_map, catalog=source_catalog)
    seen_lines_by_page: dict[tuple[str, str], set[str]] = {
        key: set(lines) for key, lines in lines_by_page.items()
    }
    pending_by_page: dict[tuple[str, str], list[str]] = {}

    def queue_row(key: tuple[str, str], row: Mapping[str, Any]) -> None:
        line = canonical_row_line(row, catalog=source_catalog)
        seen = seen_lines_by_page.setdefault(key, set())
        if line in seen:
            return
        # Semantic deduplication so re-walking history after expired tasks or source shifts stays idempotent (F11).
        existing_rows = parsed_by_page.get(key, ())
        role = row["role"]
        if role in ("writer", "reviser") and row.get("commit") is not None:
            row_commit = row["commit"]
            row_pr = row.get("pr")
            row_model = row.get("model")
            matching = [
                r
                for r in existing_rows
                if r["role"] == role and r.get("commit") == row_commit and r.get("pr") == row_pr
            ]
            if matching:
                if role == "writer":
                    if (
                        row_model is None
                        or any(r.get("model") is not None for r in matching)
                    ):
                        return
                else:
                    if row_model is None or any(r.get("model") == row_model for r in matching):
                        return
        elif role == "reviewer" and row.get("pr") is not None:
            row_pr = row["pr"]
            row_head = row.get("checked_head")
            row_task = row.get("task")
            row_verdict = row.get("verdict")
            row_checked_sha = row.get("checked_sha256")
            for r in existing_rows:
                if (
                    r["role"] == "reviewer"
                    and r.get("pr") == row_pr
                    and r.get("checked_head") == row_head
                    and r.get("task") == row_task
                    and r.get("verdict") == row_verdict
                    and (r.get("checked_sha256") is not None or row_checked_sha is None)
                ):
                    return
        seen.add(line)
        lines_by_page.setdefault(key, []).append(line)
        parsed_by_page.setdefault(key, []).append(parse_canonical_row(line, catalog=source_catalog))
        pending_by_page.setdefault(key, []).append(line)

    head_sha = _git_rev_parse(root, "HEAD")
    head_date_proc = _git_text(root, "show", "-s", "--format=%cs", "HEAD", check=False)
    head_date = _extract_date(head_date_proc.stdout, "1970-01-01")

    pages_at_head: dict[tuple[str, str], str] = {}
    if head_sha is not None:
        head_tree_proc = _git_text(root, "ls-tree", "-r", "--name-only", head_sha, check=False)
        if head_tree_proc.returncode == 0:
            for rel in head_tree_proc.stdout.splitlines():
                if not rel or surface_map.is_under_credits_dir(rel):
                    continue
                matched_head = surface_map.match_page(rel)
                if matched_head is not None:
                    pages_at_head[(matched_head[0].surface, matched_head[1])] = rel

    summary_path = root / surface_map.summary_file
    current_summary_text = summary_path.read_text(encoding="utf-8") if summary_path.is_file() else None
    current_summary_sha = sha256_bytes(current_summary_text.encode("utf-8")) if current_summary_text is not None else None

    wm_path = _watermarks_path(batch_state_dir, repo_key or repo_slug)
    watermarks = _load_watermarks(wm_path)
    # Trust off-Git watermarks only when this checkout holds the exact summary they were written for (F10).
    watermarks_valid_for_checkout = (
        current_summary_sha is not None and watermarks.get("summary_sha256") == current_summary_sha
    )
    updated_watermarks: dict[str, int | str] = dict(watermarks) if watermarks_valid_for_checkout else {}

    # Always walk from start unless --since is explicitly given; F11 semantic dedup keeps re-walks idempotent (F10).
    commits = _walk_commits(root, since_commit)

    # Resolve deleted and renamed pages against HEAD so backfill never emits orphaned row files (F5).
    commit_target_map: dict[tuple[str, tuple[str, str]], tuple[str, str]] = {}
    record_path_live: dict[str, dict[tuple[str, str], tuple[str, str]]] = {}
    ever_existed_pages: set[tuple[str, str]] = set(pages_at_head)
    has_record_paths = any(s.record_paths for s in surface_map.surfaces)
    live: dict[tuple[str, str], tuple[str, str]] = {key: key for key in pages_at_head}
    for commit_sha, _cdate, _subj, _body, changes in reversed(commits):
        touches_record_path = False
        for status, path_a, path_b in changes:
            for candidate_path in (path_a, path_b):
                if candidate_path:
                    seen_m = surface_map.match_page(candidate_path)
                    if seen_m is not None:
                        ever_existed_pages.add((seen_m[0].surface, seen_m[1]))
            if status == "D":
                continue
            tpath = path_b if status.startswith("R") and path_b is not None else path_a
            matched_p = surface_map.match_page(tpath)
            if matched_p is not None:
                orig_key = (matched_p[0].surface, matched_p[1])
                dest_key = live.get(orig_key)
                if dest_key is not None:
                    commit_target_map[(commit_sha, orig_key)] = dest_key
            if has_record_paths and not touches_record_path:
                for surf_c in surface_map.surfaces:
                    if any(rule.match(tpath) for rule in surf_c.record_paths):
                        touches_record_path = True
                        break
        if touches_record_path:
            record_path_live[commit_sha] = dict(live)
        # Step live map backward to the tree immediately before this commit.
        next_live = dict(live)
        for status, path_a, path_b in changes:
            if status.startswith("R") and path_b is not None:
                old_m = surface_map.match_page(path_a)
                new_m = surface_map.match_page(path_b)
                if new_m is not None:
                    new_key = (new_m[0].surface, new_m[1])
                    dest = live.get(new_key)
                    next_live.pop(new_key, None)
                    if old_m is not None and dest is not None:
                        next_live[(old_m[0].surface, old_m[1])] = dest
            elif status == "A":
                add_m = surface_map.match_page(path_a)
                if add_m is not None:
                    next_live.pop((add_m[0].surface, add_m[1]), None)
        live = next_live

    # Index local publications.jsonl for this repository.
    repo_id = repository_identity(repo_slug)
    pub_lines = _read_local_publications_lines(batch_state_dir)
    pubs_by_pr: dict[int, list[dict[str, Any]]] = {}
    for entry in pub_lines:
        if repository_identity(entry["repository"]) == repo_id:
            pubs_by_pr.setdefault(entry["pr"], []).append(entry)

    pr_comments_cache: dict[int, list[dict[str, Any]]] = {}
    blob_sha_cache: dict[tuple[str, str], str | None] = {}

    def get_pr_comments(pr_num: int) -> list[dict[str, Any]]:
        if pr_num not in pr_comments_cache:
            if not use_github:
                pr_comments_cache[pr_num] = []
            else:
                raw_comments = comments_fn(repo_slug, pr_num)
                parsed = [c for item in raw_comments if (c := _parse_review_comment(item)) is not None]
                pr_comments_cache[pr_num] = parsed
        return pr_comments_cache[pr_num]

    def resolve_full_head(short_or_full: str | None) -> str | None:
        if not short_or_full:
            return None
        if _SHA1_RE.fullmatch(short_or_full):
            return short_or_full
        local = _git_rev_parse(root, short_or_full)
        if local is not None:
            return local
        if use_github:
            return commit_sha_fn(repo_slug, short_or_full)
        return None

    def resolve_checked_sha(checked_head: str | None, page_rel: str, commit_sha: str, page_sha: str | None) -> str | None:
        if checked_head is None:
            return None
        cache_key = (checked_head, page_rel)
        if cache_key in blob_sha_cache:
            return blob_sha_cache[cache_key]
        local_blob = _git_blob(root, checked_head, page_rel)
        if local_blob is not None:
            digest = sha256_bytes(local_blob)
            blob_sha_cache[cache_key] = digest
            return digest
        if checked_head == commit_sha and page_sha is not None:
            blob_sha_cache[cache_key] = page_sha
            return page_sha
        if use_github:
            remote_blob = blob_fn(repo_slug, checked_head, page_rel)
            if remote_blob is not None:
                digest = sha256_bytes(remote_blob)
                blob_sha_cache[cache_key] = digest
                return digest
        blob_sha_cache[cache_key] = None
        return None

    # Track PR -> (surface, page_id, page_rel, commit_sha, page_sha) for off-Git late publication imports.
    surfaces_by_name = surface_map.by_name()
    pages_by_pr: dict[int, list[tuple[SurfaceConfig, str, str | None, str | None, str | None]]] = {}

    for commit_sha, commit_date, subject, body, changes in commits:
        pr_match = _PR_SUFFIX_RE.search(subject)
        pr_number = int(pr_match.group(1)) if pr_match else None

        for status, path_a, path_b in changes:
            target_path = path_b if status.startswith("R") and path_b is not None else path_a
            if status == "D":
                continue

            # 1. Direct page file changes (A, M, R).
            matched_page = surface_map.match_page(target_path)
            if matched_page is not None:
                orig_surface, orig_page_id = matched_page
                final_key = commit_target_map.get((commit_sha, (orig_surface.surface, orig_page_id)))
                if final_key is None:
                    continue
                final_surface_name, page_id = final_key
                surface = surfaces_by_name[final_surface_name]
                if only_page is None or only_page == (surface.surface, page_id):
                    page_blob = _git_blob(root, commit_sha, target_path)
                    page_sha = sha256_bytes(page_blob) if page_blob is not None else None
                    is_add = status == "A"
                    if pr_number is not None:
                        pages_by_pr.setdefault(pr_number, []).append(
                            (surface, page_id, target_path, commit_sha, page_sha)
                        )

                    # 1a. Author (writer / reviser) rows (skip if already credited on disk for this commit, F11).
                    author_role = "writer" if is_add else "reviser"
                    existing_page_rows = parsed_by_page.get((surface.surface, page_id), ())
                    author_already_credited = any(
                        r["role"] == author_role
                        and r.get("commit") == commit_sha
                        and r.get("pr") == pr_number
                        and r.get("model") is not None
                        for r in existing_page_rows
                    )
                    author_rows: list[dict[str, Any]] = []
                    unresolved_trailer_task: str | None = None
                    if not author_already_credited and _X_AGENT_RE.search(body):
                        entry = {"sha": commit_sha, "commit": {"message": body}, "parents": []}
                        try:
                            attributions = record_cf_verdict.attribute_commit_authors(
                                entry,
                                repository=repo_slug,
                                task_root=effective_task_root or Path(os.devnull),
                                base_sha=lambda: "",
                                checkout=root,
                            )
                        except record_cf_verdict.RecordError:
                            attributions = ()

                        # Deduplicate resolved models first so repeated trailers from one author in a squash commit stay unambiguous (F7).
                        distinct_resolved: dict[
                            tuple[str | None, str, str | None],
                            tuple[str | None, dict[str, Any]],
                        ] = {}
                        for attr in attributions:
                            raw_model = attr.author_models[0] if attr.author_models else None
                            task_id = _normalize_task_id(attr.task_store_id or attr.record_task_id or attr.task_id)
                            if raw_model is None:
                                # Archived/missing task record: allow fallback to publications/PR comments first.
                                unresolved_trailer_task = unresolved_trailer_task or task_id
                                continue
                            model, family, unknown = resolve_model_identity(raw_model, catalog=source_catalog)
                            task_dict = _read_task_record_dict(effective_task_root, task_id) if task_id else None
                            if task_dict is not None and task_id is not None:
                                ev: dict[str, Any] = {
                                    "kind": "store",
                                    "store": "task_record",
                                    "key": task_id,
                                    "sha256": task_record_digest(task_dict),
                                }
                            else:
                                ev = {"kind": "git", "path": target_path, "commit": commit_sha}
                            distinct_resolved.setdefault((model, family, unknown), (task_id, ev))

                        if is_add and len(distinct_resolved) > 1:
                            author_rows.append(
                                _build_row(
                                    surface=surface.surface,
                                    page=page_id,
                                    role="writer",
                                    model=None,
                                    family="unknown",
                                    unknown_reason="ambiguous_record",
                                    verdict=None,
                                    round_num=0,
                                    task=None,
                                    pr=pr_number,
                                    commit=commit_sha,
                                    row_date=commit_date,
                                    page_sha256=page_sha,
                                    checked_head=None,
                                    checked_sha256=None,
                                    checked_unknown_reason=None,
                                    evidence={"kind": "git", "path": target_path, "commit": commit_sha},
                                )
                            )
                        else:
                            for (model, family, unknown), (task_id, ev) in distinct_resolved.items():
                                author_rows.append(
                                    _build_row(
                                        surface=surface.surface,
                                        page=page_id,
                                        role="writer" if is_add else "reviser",
                                        model=model,
                                        family=family,
                                        unknown_reason=unknown,
                                        verdict=None,
                                        round_num=0,
                                        task=task_id,
                                        pr=pr_number,
                                        commit=commit_sha,
                                        row_date=commit_date,
                                        page_sha256=page_sha,
                                        checked_head=None,
                                        checked_sha256=None,
                                        checked_unknown_reason=None,
                                        evidence=ev,
                                    )
                                )

                    # Fallback author lookup from publications ledger or PR review comments.
                    if not author_already_credited and not author_rows and pr_number is not None:
                        pub_authors: list[tuple[str, dict[str, Any]]] = []
                        for pub in pubs_by_pr.get(pr_number, ()):
                            for am in pub.get("author_models") or ():
                                pub_authors.append((
                                    am,
                                    {
                                        "kind": "verdict",
                                        "repository": pub["repository"],
                                        "pr": pub["pr"],
                                        "head": pub["head"],
                                        "task": pub["task_id"],
                                    },
                                ))
                        if not pub_authors:
                            pr_comments_already_recorded = any(
                            r["role"] == "reviewer"
                            and r.get("pr") == pr_number
                            and r.get("commit") == commit_sha
                            and isinstance(r.get("evidence"), Mapping)
                            and r["evidence"].get("kind") == "pr_comment"
                            for r in parsed_by_page.get((surface.surface, page_id), ())
                        )
                        for comment in (() if pr_comments_already_recorded else get_pr_comments(pr_number)):
                                comment_url = comment.get("url")
                                ev_ref = (
                                    {"kind": "pr_comment", "url": comment_url}
                                    if comment_url
                                    else {"kind": "git", "path": target_path, "commit": commit_sha}
                                )
                                for am in comment.get("authors") or ():
                                    pub_authors.append((am, ev_ref))

                        dedup_authors: dict[tuple[str | None, str, str | None], dict[str, Any]] = {}
                        for raw_am, ev_ref in pub_authors:
                            dedup_authors.setdefault(
                                resolve_model_identity(raw_am, catalog=source_catalog),
                                ev_ref,
                            )
                        if is_add and len(dedup_authors) > 1:
                            first_ev = next(iter(dedup_authors.values()))
                            author_rows.append(
                                _build_row(
                                    surface=surface.surface,
                                    page=page_id,
                                    role="writer",
                                    model=None,
                                    family="unknown",
                                    unknown_reason="ambiguous_record",
                                    verdict=None,
                                    round_num=0,
                                    task=None,
                                    pr=pr_number,
                                    commit=commit_sha,
                                    row_date=commit_date,
                                    page_sha256=page_sha,
                                    checked_head=None,
                                    checked_sha256=None,
                                    checked_unknown_reason=None,
                                    evidence=first_ev,
                                )
                            )
                        else:
                            for (model, family, unknown), ev_ref in dedup_authors.items():
                                author_rows.append(
                                    _build_row(
                                        surface=surface.surface,
                                        page=page_id,
                                        role="writer" if is_add else "reviser",
                                        model=model,
                                        family=family,
                                        unknown_reason=unknown,
                                        verdict=None,
                                        round_num=0,
                                        task=unresolved_trailer_task,
                                        pr=pr_number,
                                        commit=commit_sha,
                                        row_date=commit_date,
                                        page_sha256=page_sha,
                                        checked_head=None,
                                        checked_sha256=None,
                                        checked_unknown_reason=None,
                                        evidence=ev_ref,
                                    )
                                )

                    # Never drop an unattributed merged change unless archived_dispatch owns creation.
                    if not author_already_credited and not author_rows and not (is_add and surface.archive_adapter is not None):
                        author_rows.append(
                            _build_row(
                                surface=surface.surface,
                                page=page_id,
                                role="writer" if is_add else "reviser",
                                model=None,
                                family="unknown",
                                unknown_reason="not_recorded",
                                verdict=None,
                                round_num=0,
                                task=unresolved_trailer_task,
                                pr=pr_number,
                                commit=commit_sha,
                                row_date=commit_date,
                                page_sha256=page_sha,
                                checked_head=None,
                                checked_sha256=None,
                                checked_unknown_reason=None,
                                evidence={"kind": "git", "path": target_path, "commit": commit_sha},
                            )
                        )

                    for row in author_rows:
                        queue_row((surface.surface, page_id), row)

                    # 1b. Reviewer rows for this PR (publications.jsonl + PR comments).
                    if pr_number is not None:
                        rounds: list[dict[str, Any]] = []
                        seen_round_keys: set[tuple[str | None, str | None, str]] = set()
                        for pub in pubs_by_pr.get(pr_number, ()):
                            rev_model = pub.get("reviewer_model")
                            if not rev_model:
                                continue
                            rkey = (pub["head"], pub["task_id"], pub["verdict"])
                            if rkey in seen_round_keys:
                                continue
                            seen_round_keys.add(rkey)
                            rounds.append({
                                "head": pub["head"],
                                "verdict": pub["verdict"],
                                "reviewer": rev_model,
                                "task": _normalize_task_id(pub["task_id"]),
                                "date": _extract_date(pub.get("published_at"), commit_date),
                                "evidence": {
                                    "kind": "verdict",
                                    "repository": pub["repository"],
                                    "pr": pub["pr"],
                                    "head": pub["head"],
                                    "task": pub["task_id"],
                                },
                            })
                        pr_comments_already_recorded = any(
                            r["role"] == "reviewer"
                            and r.get("pr") == pr_number
                            and r.get("commit") == commit_sha
                            and isinstance(r.get("evidence"), Mapping)
                            and r["evidence"].get("kind") == "pr_comment"
                            for r in parsed_by_page.get((surface.surface, page_id), ())
                        )
                        for comment in (() if pr_comments_already_recorded else get_pr_comments(pr_number)):
                            full_head = resolve_full_head(comment.get("head"))
                            rkey = (full_head, comment.get("task"), comment["verdict"])
                            if rkey in seen_round_keys:
                                continue
                            seen_round_keys.add(rkey)
                            ev_ref = (
                                {"kind": "pr_comment", "url": comment["url"]}
                                if comment.get("url")
                                else {"kind": "git", "path": target_path, "commit": commit_sha}
                            )
                            rounds.append({
                                "head": full_head,
                                "verdict": comment["verdict"],
                                "reviewer": comment.get("reviewer"),
                                "task": comment.get("task"),
                                "date": _extract_date(comment.get("created_at"), commit_date),
                                "evidence": ev_ref,
                            })
                        for round_idx, item in enumerate(rounds, 1):
                            model, family, unknown = resolve_model_identity(item["reviewer"], catalog=source_catalog)
                            checked_head = item["head"]
                            checked_sha = resolve_checked_sha(checked_head, target_path, commit_sha, page_sha)
                            queue_row(
                                (surface.surface, page_id),
                                _build_row(
                                    surface=surface.surface,
                                    page=page_id,
                                    role="reviewer",
                                    model=model,
                                    family=family,
                                    unknown_reason=unknown,
                                    verdict=item["verdict"],
                                    round_num=round_idx,
                                    task=item["task"],
                                    pr=pr_number,
                                    commit=commit_sha,
                                    row_date=commit_date,
                                    page_sha256=page_sha,
                                    checked_head=checked_head,
                                    checked_sha256=checked_sha,
                                    checked_unknown_reason=(
                                        None
                                        if checked_sha is not None
                                        else ("object_unavailable" if checked_head is not None else "not_recorded")
                                    ),
                                    evidence=item["evidence"],
                                ),
                            )

            # 2. Record-path changes (e.g. receipt-only acceptance commits).
            live_for_commit = record_path_live.get(commit_sha)
            for surface in surface_map.surfaces:
                for rule in surface.record_paths:
                    matched_rule = rule.match(target_path)
                    if not matched_rule:
                        continue
                    derived_rp: list[tuple[tuple[str, str], dict[str, Any]]] = []
                    if rule.resolver == "kubedojo_ledger":
                        derived_rp = _derive_kubedojo_ledger_rows(
                            repo_root=root,
                            surface=surface,
                            ledger_rel=target_path,
                            commit_sha=commit_sha,
                            commit_date=commit_date,
                            pr_number=pr_number,
                            catalog=source_catalog,
                            only_page=None,
                        )
                    elif rule.resolver == "kubedojo_rebind":
                        derived_rp = _derive_kubedojo_rebind_rows(
                            repo_root=root,
                            surface=surface,
                            rebind_rel=target_path,
                            match=matched_rule,
                            commit_sha=commit_sha,
                            commit_date=commit_date,
                            pr_number=pr_number,
                            catalog=source_catalog,
                            only_page=None,
                        )
                    elif rule.resolver == "a1_lesson_state":
                        has_writer = False
                        if isinstance(matched_rule, re.Match):
                            g = matched_rule.groupdict()
                            pid = g.get("page") or (f"{g.get('slug')}/{g.get('lesson')}" if g.get("slug") and g.get("lesson") else None)
                            if pid:
                                resolved_key = (live_for_commit.get((surface.surface, pid)) if live_for_commit is not None else (surface.surface, pid))
                                if resolved_key is not None:
                                    has_writer = any(
                                        r["role"] == "writer" and r.get("commit") != commit_sha
                                        for r in parsed_by_page.get(resolved_key, ())
                                    )
                        derived_rp = _derive_a1_lesson_state_rows(
                            repo_root=root,
                            surface=surface,
                            state_rel=target_path,
                            match=matched_rule,
                            commit_sha=commit_sha,
                            commit_date=commit_date,
                            pr_number=pr_number,
                            catalog=source_catalog,
                            only_page=None,
                            existing_has_writer=has_writer,
                        )
                    for orig_key, row in derived_rp:
                        dest_key = live_for_commit.get(orig_key) if live_for_commit is not None else (
                            orig_key if orig_key in pages_at_head else None
                        )
                        if dest_key is None:
                            continue
                        if only_page is not None and only_page != dest_key:
                            continue
                        if dest_key != orig_key:
                            row = dict(row, surface=dest_key[0], page=dest_key[1])
                        queue_row(dest_key, row)

    # 3. Archived dispatch adapter (only on backfill or when configured surfaces exist).
    if head_sha is not None:
        for surface in surface_map.surfaces:
            if surface.archive_adapter is not None:
                for key, row in _derive_archived_dispatch_rows(
                    repo_root=root,
                    surface=surface,
                    head_sha=head_sha,
                    head_date=head_date,
                    catalog=source_catalog,
                    only_page=only_page,
                ):
                    if key in pages_at_head:
                        queue_row(key, row)

    # 4. Off-Git sources via host-local watermarks (findings_db and late publications.jsonl imports).
    head_page_set = set(pages_at_head) if head_sha is not None else None
    deleted_page_set = (ever_existed_pages - set(pages_at_head)) if (head_sha is not None and since_commit is None) else set()
    for surface in surface_map.surfaces:
        if surface.findings_level is None:
            continue
        level = surface.findings_level
        db_file: Path | None = None
        if findings_db_paths and level in findings_db_paths:
            db_file = findings_db_paths[level]
        elif batch_state_dir is not None:
            candidate = batch_state_dir / "review-findings" / f"{level}.sqlite"
            if candidate.is_file():
                db_file = candidate
        if db_file is None:
            continue
        wm_key = f"findings_db/{level}"
        raw_wm = watermarks.get(wm_key, 0) if watermarks_valid_for_checkout else 0
        since_seq = 0 if only_page is not None else (raw_wm if type(raw_wm) is int else 0)
        existing_findings_rows = {
            pid: rows
            for (surf_name, pid), rows in parsed_by_page.items()
            if surf_name == surface.surface
        }
        new_attempts, max_seq = _derive_findings_db_rows(
            surface=surface,
            db_file=db_file,
            since_seq=since_seq,
            catalog=source_catalog,
            manifest_pins=manifest_pins or {},
            only_page=only_page,
            task_root=effective_task_root,
            batch_state_dir=batch_state_dir,
            valid_pages=head_page_set,
            deleted_pages=deleted_page_set,
            existing_rows_by_page=existing_findings_rows,
        )
        for key, row in new_attempts:
            queue_row(key, row)
        if only_page is None:
            updated_watermarks[wm_key] = max_seq

    # Late publications.jsonl imports past local line watermark.
    raw_ledger_wm = watermarks.get("verdict_ledger", 0) if watermarks_valid_for_checkout else 0
    ledger_wm = 0 if only_page is not None else (raw_ledger_wm if type(raw_ledger_wm) is int else 0)
    if len(pub_lines) > ledger_wm:
        # Combine PR targets from the current walk and pre-existing rows on disk (with page_rel for checked_sha256, F9).
        pr_targets: dict[int, list[tuple[SurfaceConfig, str, str | None, str | None, str | None]]] = {
            pr_num: list(items) for pr_num, items in pages_by_pr.items()
        }
        for (surf_name, page_id), rows in parsed_by_page.items():
            if head_page_set is not None and (surf_name, page_id) not in head_page_set:
                continue
            surf_cfg = surfaces_by_name.get(surf_name)
            if surf_cfg is None:
                continue
            page_rel_head = pages_at_head.get((surf_name, page_id))
            for r in rows:
                if isinstance(r.get("pr"), int):
                    pr_targets.setdefault(r["pr"], [])
                    row_ev = r.get("evidence")
                    ev_path = row_ev.get("path") if isinstance(row_ev, Mapping) and row_ev.get("kind") == "git" else None
                    page_rel_candidate = (
                        ev_path
                        if isinstance(ev_path, str) and surf_cfg.page_id_for_path(ev_path) is not None
                        else page_rel_head
                    )
                    entry_tuple = (surf_cfg, page_id, page_rel_candidate, r.get("commit"), r.get("page_sha256"))
                    if entry_tuple not in pr_targets[r["pr"]]:
                        pr_targets[r["pr"]].append(entry_tuple)

        for pub in pub_lines[ledger_wm:]:
            if repository_identity(pub["repository"]) != repo_id or not pub.get("reviewer_model"):
                continue
            targets = pr_targets.get(pub["pr"], ())
            for surf_cfg, page_id, target_page_rel, target_commit_sha, target_page_sha in targets:
                if only_page is not None and only_page != (surf_cfg.surface, page_id):
                    continue
                existing_rows = parsed_by_page.get((surf_cfg.surface, page_id), ())
                already_recorded = any(
                    r["role"] == "reviewer"
                    and r.get("pr") == pub["pr"]
                    and r.get("checked_head") == pub["head"]
                    and r.get("task") == _normalize_task_id(pub["task_id"])
                    and r.get("verdict") == pub["verdict"]
                    and r.get("checked_sha256") is not None
                    for r in existing_rows
                )
                if already_recorded:
                    continue
                model, family, unknown = resolve_model_identity(pub["reviewer_model"], catalog=source_catalog)
                existing_rev_rounds = sum(
                    1
                    for r in existing_rows
                    if r["role"] == "reviewer" and r.get("pr") == pub["pr"]
                )
                checked_sha = (
                    resolve_checked_sha(pub["head"], target_page_rel, target_commit_sha or "", target_page_sha)
                    if target_page_rel is not None
                    else (target_page_sha if pub["head"] == target_commit_sha else None)
                )
                checked_unknown = (
                    None
                    if checked_sha is not None
                    else ("object_unavailable" if target_page_rel is not None else "not_recorded")
                )
                queue_row(
                    (surf_cfg.surface, page_id),
                    _build_row(
                        surface=surf_cfg.surface,
                        page=page_id,
                        role="reviewer",
                        model=model,
                        family=family,
                        unknown_reason=unknown,
                        verdict=pub["verdict"],
                        round_num=existing_rev_rounds + 1,
                        task=_normalize_task_id(pub["task_id"]),
                        pr=pub["pr"],
                        commit=target_commit_sha,
                        row_date=_extract_date(pub.get("published_at"), head_date),
                        page_sha256=target_page_sha,
                        checked_head=pub["head"],
                        checked_sha256=checked_sha,
                        checked_unknown_reason=checked_unknown,
                        evidence={
                            "kind": "verdict",
                            "repository": pub["repository"],
                            "pr": pub["pr"],
                            "head": pub["head"],
                            "task": pub["task_id"],
                        },
                    ),
                )
        if only_page is None and use_github:
            updated_watermarks["verdict_ledger"] = len(pub_lines)

    # 5. Recompute summary purely from non-orphaned rows and write files atomically (unless dry_run).
    summary_rows_by_key = {
        f"{surf}/{pid}": rows
        for (surf, pid), rows in parsed_by_page.items()
        if rows and (head_page_set is None or (surf, pid) in head_page_set)
    }
    expected_summary_text = format_summary_json(reduce_summary(summary_rows_by_key))
    summary_changed = current_summary_text != expected_summary_text

    rows_appended = sum(len(new_lines) for new_lines in pending_by_page.values())
    pages_updated = tuple(sorted(f"{surf}/{pid}" for surf, pid in pending_by_page))

    if not dry_run:
        for (surf, pid), new_lines in sorted(pending_by_page.items()):
            row_path = root / surfaces_by_name[surf].row_file_rel(pid)
            row_path.parent.mkdir(parents=True, exist_ok=True)
            existing_text = row_path.read_text(encoding="utf-8") if row_path.is_file() else ""
            if existing_text and not existing_text.endswith("\n"):
                existing_text += "\n"
            tmp_row = row_path.with_suffix(".jsonl.tmp")
            tmp_row.write_text(existing_text + "".join(line + "\n" for line in new_lines), encoding="utf-8")
            os.replace(tmp_row, row_path)
        if summary_changed:
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_summary = summary_path.with_suffix(".tmp")
            tmp_summary.write_text(expected_summary_text, encoding="utf-8")
            os.replace(tmp_summary, summary_path)
        if only_page is None and since_commit is None and updated_watermarks:
            updated_watermarks["summary_sha256"] = sha256_bytes(expected_summary_text.encode("utf-8"))
        if updated_watermarks != watermarks:
            _save_watermarks(wm_path, updated_watermarks)

    return SyncResult(
        repo=repo_slug,
        commits_walked=len(commits),
        rows_appended=rows_appended,
        pages_updated=pages_updated,
        summary_changed=summary_changed,
        dry_run=dry_run,
    )

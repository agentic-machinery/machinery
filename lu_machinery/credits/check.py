"""Offline append-only and summary verification for ``python -m lu_machinery.credits check`` (#2336)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.credits.schema import (
    CreditsError,
    SurfaceMap,
    load_surface_map,
    parse_canonical_row,
    reduce_summary,
    validate_summary,
)
from lu_machinery.review.model_catalog import load_current_model_catalog

_GIT_TIMEOUT_S = 30.0
_JSON_MAX_DEPTH = 16


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    pages_checked: int
    rows_checked: int
    errors: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "pages_checked": self.pages_checked,
            "rows_checked": self.rows_checked,
            "errors": list(self.errors),
        }


def _git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=check,
        env=sanitized_git_env(),
        timeout=_GIT_TIMEOUT_S,
    )


def _git_ls_files(repo_root: Path, rev: str) -> list[str]:
    proc = _git(repo_root, "ls-tree", "-r", "--name-only", rev)
    return [line for line in proc.stdout.splitlines() if line]


def _git_read_text(repo_root: Path, rev: str, rel_path: str) -> str | None:
    proc = _git(repo_root, "cat-file", "blob", f"{rev}:{rel_path}", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


_IGNORED_WALK_DIRS = frozenset({".git", ".worktrees", "node_modules", ".venv", "__pycache__", "dist", "build"})


def list_checkout_files(repo_root: Path, *, include_untracked: bool = True) -> list[str]:
    """List repo-relative regular non-symlink files via ``git ls-files`` (pruned walk fallback outside Git)."""
    root = repo_root.resolve()
    args = ["ls-files", "-z", "--cached"]
    if include_untracked:
        args.extend(["--others", "--exclude-standard"])
    try:
        proc = _git(root, *args, check=False)
    except (OSError, subprocess.TimeoutExpired):
        proc = None
    if proc is not None and proc.returncode == 0:
        files: list[str] = []
        for rel in sorted(set(proc.stdout.split("\x00"))):
            if not rel:
                continue
            candidate = root / rel
            if candidate.is_symlink():
                continue
            try:
                resolved = candidate.resolve()
            except (OSError, RuntimeError):
                continue
            if resolved.is_relative_to(root) and resolved.is_file():
                files.append(rel)
        return files

    fallback: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_WALK_DIRS and not (Path(dirpath) / d).is_symlink())
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.is_symlink() or not path.is_file():
                continue
            fallback.append(path.relative_to(root).as_posix())
    return fallback


def _worktree_files(repo_root: Path) -> list[str]:
    return list_checkout_files(repo_root, include_untracked=True)


def _read_text(repo_root: Path, rev: str | None, rel_path: str) -> str | None:
    if rev is not None:
        return _git_read_text(repo_root, rev, rel_path)
    target = (repo_root / rel_path).resolve()
    if not target.is_relative_to(repo_root.resolve()) or not target.is_file() or target.is_symlink():
        return None
    return target.read_text(encoding="utf-8")


def _load_map_at(repo_root: Path, rev: str | None, credits_map_rel: str) -> SurfaceMap:
    text = _read_text(repo_root, rev, credits_map_rel)
    if text is None:
        raise CreditsError("credits_map_missing", f"surface map not found: {credits_map_rel}")
    try:
        raw = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError) as exc:
        raise CreditsError("credits_map_invalid", f"cannot parse surface map: {exc}") from exc
    return load_surface_map(raw)


def _classify_append_only_violation(base_lines: list[str], head_lines: list[str]) -> str | None:
    """Return None when *head_lines* strictly extends *base_lines*, else ``credits_reordered`` or ``credits_rewritten``."""
    if head_lines[: len(base_lines)] == base_lines:
        return None
    if len(head_lines) >= len(base_lines):
        # Every original line still present with at least its original count -> reordered or prepended.
        remaining = list(head_lines)
        all_preserved = True
        for line in base_lines:
            try:
                remaining.remove(line)
            except ValueError:
                all_preserved = False
                break
        if all_preserved:
            return "credits_reordered"
    return "credits_rewritten"


def _check_git_append_only(
    repo_root: Path,
    surface_map: SurfaceMap,
    *,
    base: str,
    head: str,
    errors: list[dict[str, str]],
) -> None:
    """Enforce append-only history on every credits row file across ``base..head``."""
    diff = _git(repo_root, "diff", "--name-status", "-M", base, head)
    page_deletes: set[tuple[str, str]] = set()
    page_renames: dict[tuple[str, str], tuple[str, str]] = {}
    row_changes: list[tuple[str, str, str | None]] = []

    for raw_line in diff.stdout.splitlines():
        if not raw_line:
            continue
        parts = raw_line.split("\t")
        status = parts[0]
        if status.startswith("R") and len(parts) == 3:
            old_path, new_path = parts[1], parts[2]
            old_page = surface_map.match_page(old_path)
            new_page = surface_map.match_page(new_path)
            if old_page is not None and new_page is not None:
                page_renames[(old_page[0].surface, old_page[1])] = (new_page[0].surface, new_page[1])
            if (old_path.endswith(".jsonl") and surface_map.is_under_credits_dir(old_path)) or (
                new_path.endswith(".jsonl") and surface_map.is_under_credits_dir(new_path)
            ):
                row_changes.append((status, old_path, new_path))
        elif len(parts) >= 2:
            path = parts[1]
            if status == "D":
                deleted_page = surface_map.match_page(path)
                if deleted_page is not None:
                    page_deletes.add((deleted_page[0].surface, deleted_page[1]))
            if path.endswith(".jsonl") and surface_map.is_under_credits_dir(path):
                row_changes.append((status, path, None))

    for status, changed_path, renamed_path in row_changes:
        if status == "A":
            continue
        if status == "D":
            matched = surface_map.match_row_file(changed_path)
            if matched is None or (matched[0].surface, matched[1]) not in page_deletes:
                errors.append({
                    "code": "credits_rewritten",
                    "path": changed_path,
                    "detail": "credits row file deleted without deleting its page in the same change",
                })
            continue
        if status.startswith("R") and renamed_path is not None:
            old_matched = surface_map.match_row_file(changed_path)
            new_matched = surface_map.match_row_file(renamed_path)
            if (
                old_matched is None
                or new_matched is None
                or page_renames.get((old_matched[0].surface, old_matched[1]))
                != (new_matched[0].surface, new_matched[1])
            ):
                errors.append({
                    "code": "credits_rewritten",
                    "path": renamed_path,
                    "detail": "credits row file renamed without a matching page rename in the same change",
                })
                continue
            base_text = _git_read_text(repo_root, base, changed_path) or ""
            head_text = _git_read_text(repo_root, head, renamed_path) or ""
            violation = _classify_append_only_violation(base_text.splitlines(), head_text.splitlines())
            if violation is not None:
                errors.append({
                    "code": violation,
                    "path": renamed_path,
                    "detail": f"renamed credits row file violated append-only rule ({violation})",
                })
            continue
        if status == "M":
            base_text = _git_read_text(repo_root, base, changed_path) or ""
            head_text = _git_read_text(repo_root, head, changed_path) or ""
            violation = _classify_append_only_violation(base_text.splitlines(), head_text.splitlines())
            if violation is not None:
                errors.append({
                    "code": violation,
                    "path": changed_path,
                    "detail": f"credits row file violated append-only rule ({violation})",
                })


def check_repo(
    repo_root: Path,
    *,
    credits_map_rel: str = "credits/surfaces.v1.json",
    base: str | None = None,
    head: str | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> CheckResult:
    """Verify all credits row files, append-only history (when base/head given) and summary offline."""
    root = Path(repo_root).resolve()
    if (base is None) != (head is None):
        raise CreditsError("invalid_args", "--base and --head must be given together")

    source_catalog = dict(catalog) if catalog is not None else load_current_model_catalog()
    surface_map = _load_map_at(root, head, credits_map_rel)
    all_files = _git_ls_files(root, head) if head is not None else _worktree_files(root)

    existing_pages: set[tuple[str, str]] = set()
    for rel in all_files:
        matched_page = surface_map.match_page(rel)
        if matched_page is not None:
            existing_pages.add((matched_page[0].surface, matched_page[1]))

    errors: list[dict[str, str]] = []
    if base is not None and head is not None:
        _check_git_append_only(root, surface_map, base=base, head=head, errors=errors)

    rows_by_key: dict[str, list[dict[str, Any]]] = {}
    rows_checked = 0

    for rel in sorted(all_files):
        if not rel.endswith(".jsonl") or not surface_map.is_under_credits_dir(rel):
            continue
        matched_row = surface_map.match_row_file(rel)
        if matched_row is None:
            errors.append({
                "code": "credits_orphaned",
                "path": rel,
                "detail": "row file is outside every configured surface record_dir",
            })
            continue
        surface_cfg, page_id = matched_row
        if (surface_cfg.surface, page_id) not in existing_pages:
            errors.append({
                "code": "credits_orphaned",
                "path": rel,
                "detail": f"no matching page file exists for {surface_cfg.surface}/{page_id}",
            })
            continue

        content = _read_text(root, head, rel)
        if content is None:
            errors.append({"code": "credits_unreadable", "path": rel, "detail": "unable to read row file"})
            continue

        seen_lines: set[str] = set()
        parsed_rows: list[dict[str, Any]] = []
        for line_no, raw_line in enumerate(content.splitlines(), 1):
            if not raw_line:
                errors.append({
                    "code": "non_canonical_row",
                    "path": rel,
                    "detail": f"line {line_no}: blank line not allowed in canonical JSONL",
                })
                continue
            if raw_line in seen_lines:
                errors.append({
                    "code": "duplicate_row",
                    "path": rel,
                    "detail": f"line {line_no}: duplicate credits row",
                })
                continue
            seen_lines.add(raw_line)
            try:
                parsed = parse_canonical_row(raw_line, catalog=source_catalog)
            except CreditsError as exc:
                errors.append({"code": exc.code, "path": rel, "detail": f"line {line_no}: {exc.message}"})
                continue
            if parsed["surface"] != surface_cfg.surface:
                errors.append({
                    "code": "surface_mismatch",
                    "path": rel,
                    "detail": f"line {line_no}: row surface {parsed['surface']!r} != {surface_cfg.surface!r}",
                })
                continue
            parsed_rows.append(parsed)
            rows_checked += 1

        rows_by_key[f"{surface_cfg.surface}/{page_id}"] = parsed_rows

    expected_summary = reduce_summary(rows_by_key)
    summary_text = _read_text(root, head, surface_map.summary_file)
    if summary_text is None:
        errors.append({
            "code": "summary_stale",
            "path": surface_map.summary_file,
            "detail": "summary file is missing",
        })
    else:
        try:
            loaded_summary = validate_summary(json_depth.loads(summary_text, max_depth=_JSON_MAX_DEPTH))
        except (CreditsError, ValueError, RecursionError) as exc:
            errors.append({
                "code": "summary_stale",
                "path": surface_map.summary_file,
                "detail": f"invalid summary file: {exc}",
            })
        else:
            if loaded_summary != expected_summary:
                errors.append({
                    "code": "summary_stale",
                    "path": surface_map.summary_file,
                    "detail": "committed summary.json does not match recomputed row files",
                })

    return CheckResult(
        ok=not errors,
        pages_checked=len(rows_by_key),
        rows_checked=rows_checked,
        errors=tuple(errors),
    )

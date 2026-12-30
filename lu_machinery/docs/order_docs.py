"""Deliver role onboarding pages and runbooks with matching write task orders.

Reads optional ``dispatch_injection`` entries from a repository's
``docs/knowledge/docs-as-code.yaml`` and appends the matched onboarding page and
runbooks to the task prompt at dispatch time. Repositories without the settings
file or ``dispatch_injection`` still receive matching same-folder module ``README.md`` files.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath

from lu_machinery.docs import catalogue

SETTINGS = "docs/knowledge/docs-as-code.yaml"
MAX_DOC_BYTES = 64 * 1024  # not-a-parameter: DoS safety ceiling for one injected markdown file
MAX_TOTAL_BYTES = 256 * 1024  # not-a-parameter: DoS safety ceiling for total injected prompt bytes
MAX_FRONTMATTER_BYTES = 16 * 1024  # not-a-parameter: parser safety ceiling matching docs_inventory metadata cap
MAX_RULES = 64  # not-a-parameter: parser safety ceiling on dispatch_injection list length
_RULE_KEYS = frozenset({"role", "path_globs", "onboarding", "runbooks"})
_WILDCARD_CHARS = frozenset("*?")
_IGNORED_README_ROOTS = frozenset({"docs", "tests"})


def local_readme_path(path: str) -> str | None:
    """Return ``<dir>/README.md`` for a file outside the root, ``docs/`` and ``tests/``, else ``None``."""
    parent, sep, name = path.rpartition("/")
    if not sep or name == "README.md" or parent.split("/", 1)[0] in _IGNORED_README_ROOTS:
        return None
    return f"{parent}/README.md"


def _owned_local_readme(repo_root: Path, owned: str) -> str | None:
    if not isinstance(owned, str):
        return None
    clean = owned.rstrip("/")
    if (clean in ("", ".") or clean.startswith("/") or ".." in clean.split("/") or set(clean).intersection(":\\")
            or str(PurePosixPath(clean)) != clean or not clean.isprintable() or catalogue.CONTROL_CHARS.search(clean)):
        return None
    readme = local_readme_path(f"{clean}/_" if owned.endswith("/") or _safe_is_dir(repo_root, clean) else clean)
    return readme if readme is not None and _safe_is_dir(repo_root, readme.rpartition("/")[0]) else None


@dataclass(frozen=True)
class InjectionRule:
    role: str
    path_globs: tuple[str, ...]
    onboarding: str | None
    runbooks: tuple[str, ...]


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _repo_rel_path(value: object, source: str) -> str:
    if not isinstance(value, str) or not value.isprintable() or catalogue.CONTROL_CHARS.search(value):
        raise ValueError(f"Use a printable path in {source}.")
    _require(
        value not in ("", ".")
        and not value.startswith("/")
        and not value.endswith("/")
        and ".." not in value.split("/")
        and str(PurePosixPath(value)) == value
        and not set(value).intersection(":\\"),
        f"Use a repository-relative file path for {value!r} in {source}.",
    )
    return value


def _parse_rules(raw: object, source: str = SETTINGS) -> list[InjectionRule]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_RULES:
        raise ValueError(f"Supply dispatch_injection as a list of at most {MAX_RULES} rules in {source}.")
    rules: list[InjectionRule] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"Supply dispatch_injection[{index}] as a mapping in {source}.")
        unknown = set(entry) - _RULE_KEYS
        _require(not unknown, f"Remove unsupported dispatch_injection field(s) {sorted(unknown)} in {source}.")
        role = entry.get("role")
        if (
            not isinstance(role, str)
            or not role.strip()
            or not role.isprintable()
            or catalogue.CONTROL_CHARS.search(role)
        ):
            raise ValueError(f"Set a printable role name on dispatch_injection[{index}] in {source}.")
        raw_globs = entry.get("path_globs")
        if not isinstance(raw_globs, list) or not raw_globs:
            raise ValueError(f"Supply a non-empty path_globs list on dispatch_injection[{index}] in {source}.")
        globs: list[str] = []
        for pattern in raw_globs:
            if not isinstance(pattern, str) or (error := catalogue.glob_error(pattern)) is not None:
                detail = "a glob must be a non-empty string" if not isinstance(pattern, str) else error
                raise ValueError(f"Fix dispatch_injection[{index}] glob {pattern!r} in {source}: {detail}.")
            catalogue.glob_regex(pattern)
            globs.append(pattern)
        onboarding = entry.get("onboarding")
        if onboarding is not None:
            onboarding = _repo_rel_path(onboarding, source)
        raw_runbooks = entry.get("runbooks", [])
        if not isinstance(raw_runbooks, list):
            raise ValueError(f"Supply runbooks as a list on dispatch_injection[{index}] in {source}.")
        runbooks = tuple(_repo_rel_path(item, source) for item in raw_runbooks)
        _require(onboarding is not None or bool(runbooks),
                 f"Name an onboarding page or runbook on dispatch_injection[{index}] in {source}.")
        rules.append(InjectionRule(role=role.strip(), path_globs=tuple(globs), onboarding=onboarding, runbooks=runbooks))
    return rules


def validate_rules(raw: object, source: str = SETTINGS) -> list[dict[str, object]]:
    """Validate optional ``dispatch_injection`` entries from ``docs-as-code.yaml``."""
    return [
        {
            "role": rule.role,
            "path_globs": list(rule.path_globs),
            "onboarding": rule.onboarding,
            "runbooks": list(rule.runbooks),
        }
        for rule in _parse_rules(raw, source)
    ]


def _safe_file(repo_root: Path, rel: str, *, allow_missing: bool = False) -> Path | None:
    """Resolve ``rel`` inside ``repo_root`` without traversing any symlink."""
    _repo_rel_path(rel, SETTINGS)
    current = repo_root
    for part in PurePosixPath(rel).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Refuse symlink in order document path {rel!r}.")
        if not current.exists():
            if allow_missing:
                return None
            raise ValueError(f"Restore missing order document {rel!r}.")
    resolved = current.resolve()
    _require(resolved.is_relative_to(repo_root), f"Refuse order document outside repository: {rel!r}.")
    _require(current.is_file(), f"Restore {rel!r} as a regular file.")
    return current


class _OversizedDoc(ValueError):
    """Raised by ``_read_bounded`` when a file exceeds its byte ceiling."""


def _read_bounded(path: Path, rel: str, *, max_bytes: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"Read order document {rel!r} failed: {exc.strerror or type(exc).__name__}.") from None
    try:
        st = os.fstat(fd)
        _require(stat.S_ISREG(st.st_mode), f"Restore {rel!r} as a regular file.")
        if st.st_size > max_bytes:
            raise _OversizedDoc(f"Reduce the size of {rel!r} to at most {max_bytes} bytes.")
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(fd, 65536):
            total += len(chunk)
            if total > max_bytes:
                raise _OversizedDoc(f"Reduce the size of {rel!r} to at most {max_bytes} bytes.")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _safe_is_dir(repo_root: Path, rel: str) -> bool:
    if not rel or rel.startswith("/") or ".." in rel.split("/") or set(rel).intersection(":\\"):
        return False
    current = repo_root
    for part in PurePosixPath(rel).parts:
        if part in ("", ".", ".."):
            return False
        current = current / part
        if current.is_symlink() or not current.exists():
            return False
    return current.resolve().is_relative_to(repo_root) and current.is_dir()


def _glob_literal_prefix(glob: str) -> str:
    parts: list[str] = []
    for part in glob.split("/"):
        if part == "**" or _WILDCARD_CHARS.intersection(part):
            break
        parts.append(part)
    return "/".join(parts)


def _owned_matches_glob(repo_root: Path, owned: str, glob: str, pattern: re.Pattern[str]) -> bool:
    if not isinstance(owned, str):
        return False
    clean = owned.rstrip("/")
    if not clean or clean.startswith("/") or ".." in clean.split("/") or set(clean).intersection(":\\"):
        return False
    if pattern.fullmatch(clean):
        return True
    if owned.endswith("/") or _safe_is_dir(repo_root, clean):
        if pattern.fullmatch(clean + "/_"):
            return True
        prefix = _glob_literal_prefix(glob)
        if prefix and (prefix == clean or prefix.startswith(clean + "/")):
            return True
    return False


def _frontmatter_due(text: str) -> tuple[date, date, int] | None:
    """Return ``(last_verified, due_date, review_in_days)`` from Living-doc YAML front matter, or None."""
    lines = re.split(r"\r\n?|\n", text)
    if not lines or lines[0] != "---":
        return None
    end = next((i for i, line in enumerate(lines[1:], 1) if line in ("---", "...")), None)
    if end is None:
        return None
    raw = "\n".join(lines[1:end]).encode("utf-8")
    if len(raw) > MAX_FRONTMATTER_BYTES:
        return None
    try:
        meta = catalogue.parse(raw)
    except catalogue.CatalogueLoadError:
        return None
    verified_raw = meta.get("last_verified")
    days_raw = meta.get("review_in_days")
    if type(days_raw) is not int or days_raw <= 0:
        return None
    if type(verified_raw) is date:
        verified = verified_raw
    elif isinstance(verified_raw, str):
        try:
            verified = date.fromisoformat(verified_raw.strip())
        except ValueError:
            return None
    else:
        return None
    return verified, verified + timedelta(days=days_raw), days_raw


def deliver(
    repo: Path,
    mode: str,
    owned_paths: Sequence[str],
    prompt: bytes,
    *,
    orchestrator: bool = False,
    today: date | None = None,
) -> bytes:
    """Append matched onboarding and runbook pages to ``prompt`` for workspace-write tasks.

    Returns ``prompt`` unchanged for non-write or orchestrator tasks, repositories
    without matching rules or same-folder module ``README.md`` files, or
    tasks whose ``owned_paths`` match no rule. Fails closed with ``ValueError``
    when configured settings or matched documents are invalid, missing, symlinked,
    or exceed size caps (oversized implicit module ``README.md`` files are named by path).
    """
    if mode != "workspace-write" or orchestrator or not owned_paths:
        return prompt
    repo_root = repo.resolve()
    settings_path = _safe_file(repo_root, SETTINGS, allow_missing=True)
    try:
        config = catalogue.parse(_read_bounded(settings_path, SETTINGS, max_bytes=catalogue.MAX_CATALOGUE_BYTES)) if settings_path else {}
    except catalogue.CatalogueLoadError as exc:
        raise ValueError(f"Fix {exc.code} in {SETTINGS}.") from None
    raw_rules = config.get("dispatch_injection")
    rules = _parse_rules(raw_rules, SETTINGS) if raw_rules is not None else []
    raw_exclusions = config.get("exclusions")
    exclusions = [s for s in raw_exclusions if isinstance(s, str)] if isinstance(raw_exclusions, list) else []

    matched_roles: list[str] = []
    docs_to_deliver: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for rule in rules:
        compiled = [(g, catalogue.glob_regex(g)) for g in rule.path_globs]
        if not any(
            _owned_matches_glob(repo_root, owned, glob, regex)
            for owned in owned_paths
            for glob, regex in compiled
        ):
            continue
        if rule.role not in matched_roles:
            matched_roles.append(rule.role)
        if rule.onboarding is not None and rule.onboarding not in seen_paths:
            seen_paths.add(rule.onboarding)
            docs_to_deliver.append(("Onboarding", rule.onboarding))
        for runbook in rule.runbooks:
            if runbook not in seen_paths:
                seen_paths.add(runbook)
                docs_to_deliver.append(("Runbook", runbook))

    for owned in owned_paths:
        readme_rel = _owned_local_readme(repo_root, owned)
        if (readme_rel is None or readme_rel in seen_paths
                or any(p.startswith(e) if e.endswith("/") else p == e for e in exclusions for p in (owned.rstrip("/"), readme_rel))
                or _safe_file(repo_root, readme_rel, allow_missing=True) is None):
            continue
        seen_paths.add(readme_rel)
        docs_to_deliver.append(("Module README", readme_rel))

    if not docs_to_deliver:
        return prompt

    today_date = today or datetime.now(UTC).date()
    total_bytes = 0
    staleness_notes: list[str] = []
    sections: list[str] = []
    for label, rel in docs_to_deliver:
        doc_path = _safe_file(repo_root, rel)
        if doc_path is None:
            raise ValueError(f"Restore missing order document {rel!r}.")
        try:
            cap = min(MAX_DOC_BYTES, MAX_TOTAL_BYTES - total_bytes) if label == "Module README" else MAX_DOC_BYTES
            raw = _read_bounded(doc_path, rel, max_bytes=max(cap, 0))
        except _OversizedDoc:
            if label != "Module README":
                raise
            sections.append(f"### {label}: `{rel}`\n\nExceeds inline delivery limit; read `{rel}` in the checkout.")
            continue
        total_bytes += len(raw)
        _require(total_bytes <= MAX_TOTAL_BYTES,
                 f"Reduce total delivered order documents to at most {MAX_TOTAL_BYTES} bytes.")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"Decode {rel!r} as UTF-8 failed.") from None
        due_info = _frontmatter_due(text)
        if due_info is not None:
            verified, due, review_days = due_info
            if due < today_date:
                staleness_notes.append(
                    f"- NOTE: `{rel}` review date passed on {due.isoformat()} "
                    f"(last_verified {verified.isoformat()} + {review_days}d); "
                    "the task still starts — verify steps against live code and notify the document owner."
                )
        sections.append(f"### {label}: `{rel}`\n\n{text.rstrip()}")

    header = ["---", f"## Delivered Onboarding and Runbooks (from `{SETTINGS if matched_roles else 'module README'}`)"]
    if matched_roles:
        header.extend(["", f"Matched role(s): {', '.join(matched_roles)}"])
    if staleness_notes:
        header.extend(["", "### Review-Date Notes", *staleness_notes])
    block = "\n".join(header) + "\n\n" + "\n\n".join(sections) + "\n"
    prefix = prompt.rstrip(b"\r\n") + b"\n\n" if prompt.strip() else b""
    return prefix + block.encode("utf-8")

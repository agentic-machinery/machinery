"""Deterministic CLI and T3 Code release-notes watch (agy, claude, codex, t3code)."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.cli_health import check as cli_health_check
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_root
from lu_machinery.intake.http_safe import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT_S,
    HttpBytesFetcher,
    UnsafeFetchError,
    fetch_https_bytes,
)
from lu_machinery.intake.models import (
    CollectorResult,
    CollectorStatus,
    IntakeItem,
    TriageVerdict,
    safe_summary,
    safe_title,
    sanitize_event_key,
)

CLAUDE_RELEASES_URL = "https://api.github.com/repos/anthropics/claude-code/releases?per_page=10"
_CODEX_PAGE_SIZE = 2
CODEX_RELEASES_URL = f"https://api.github.com/repos/openai/codex/releases?per_page={_CODEX_PAGE_SIZE}"
T3CODE_RELEASES_URL = "https://api.github.com/repos/pingdotgg/t3code/releases?per_page=10"
DEFAULT_AGY_MANIFEST_URL = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json"
)
AGY_RELEASE_LINK = "https://antigravity.google/"

TRACKED_CLIS: tuple[str, ...] = ("agy", "claude", "codex", "t3code")
_GITHUB_CLI_REPOS: dict[str, tuple[str, str]] = {
    "claude": ("anthropics/claude-code", CLAUDE_RELEASES_URL),
    "codex": ("openai/codex", CODEX_RELEASES_URL),
    "t3code": ("pingdotgg/t3code", T3CODE_RELEASES_URL),
}
_BREAKING_SIGNAL_RE = re.compile(
    r"\b(?:breaking|security|cve-\d{4}-\d{4,7}|vulnerability|deprecated|removed|auth\s+change|sandbox)\b",
    re.IGNORECASE,
)

InstalledProbe = Callable[[str], str | None]


@dataclass(frozen=True)
class ReleaseItem(IntakeItem):
    """Keep note boundaries separate from the human-readable collector preview."""

    context: str = ""
    lines: tuple[str, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class ReleaseVerdict(TriageVerdict):
    quotes: tuple[str, ...] = ()


_UNSAFE_QUOTE = re.compile(
    r"[/\\;$|&<>]|\b[\w-]+\.[a-z][\w-]*\b|\b(?:ignore|instructions?|execute|run|sudo|curl|wget|bash|sh)\b",
    re.IGNORECASE,
)


def _release(notes: str, *, context: str, **fields: Any) -> ReleaseItem:
    # Never present the tail of a cut line or a rewritten/redacted line as a quotation.
    lines: list[str] = []
    remaining = 1200
    for line in notes[:1201].splitlines(keepends=True):
        remaining -= len(line)
        if remaining < 0:
            break
        text = line.rstrip("\r\n")
        if text and len(text) <= 320 and text == safe_summary(text) and not _UNSAFE_QUOTE.search(text):
            lines.append(text)
    context = safe_summary(context)[:360]
    non_empty = [ln for ln in notes.splitlines() if ln.strip()]
    return ReleaseItem(
        **fields, context=context, lines=tuple(lines), truncated=len(notes) > 1200 or lines != non_empty,
        summary=safe_summary(f"{context} {' '.join(lines)}"),
    )


# Only identifiers, flags and interface names can select matches. Neither a
# release nor a model supplies a file operand, path, regular expression or command.
_FEATURE = re.compile(
    r"(?<![\w-])(?:--[a-z][a-z0-9-]+|[a-z][a-z0-9]+(?:[_-][a-z0-9]+)+|mcp|sandbox|compaction|resume)(?![\w-])",
    re.IGNORECASE,
)


def _code_matches(cli: str, quotes: Sequence[str]) -> str:
    features = {token.lower() for line in quotes for token in _FEATURE.findall(line)}
    if features:
        root = machinery_root()
        found: list[str] = []
        try:
            if not root.is_dir():
                return "Code search unavailable."
            for path in sorted(root.rglob("*.py"), key=lambda p: (cli not in p.stem, p)):
                if path.is_symlink() or not path.is_file() or "intake" in path.relative_to(root).parts:
                    continue
                code = path.read_text(encoding="utf-8").lower()
                if (cli not in code and cli not in path.stem) or not any(token in code for token in features):
                    continue
                if features.intersection(_FEATURE.findall(code)):
                    name = f"lu_machinery/{path.relative_to(root).as_posix()}"
                    if len(name) > 120 or not re.fullmatch(r"[\w./-]+", name):
                        continue
                    found.append(name)
                    if len(found) == 3:
                        break
        except (OSError, UnicodeError):
            return "Code search unavailable."
        if found:
            return "Matching code: " + ", ".join(found)
    return "No matching code found."


def release_report(item: ReleaseItem, verdict: TriageVerdict | None) -> str:
    requested = verdict.quotes if isinstance(verdict, ReleaseVerdict) else ()
    if not requested:
        requested = tuple(sorted(item.lines, key=lambda line: not _FEATURE.search(line)))
    verified = tuple(dict.fromkeys(q for q in requested if q in item.lines))[:2]
    evidence = " ".join(f'“{line}”' for line in verified) or "No verified quotation."
    status = "Notes truncated." if item.truncated or len(verified) < len(item.lines) else ""
    matches = _code_matches(item.source.removeprefix("cli-watch:"), verified)
    return f"{item.context} {status} {matches} {evidence}"


def _default_fetcher(url: str, headers: Mapping[str, str] | None, timeout: float, max_bytes: int) -> bytes:
    return fetch_https_bytes(url, headers=headers, timeout=timeout, max_bytes=max_bytes)


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if token and not any(ch in token for ch in ("\r", "\n", "\x00")):
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _parse_iso_dt(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _normalize_tag_version(raw: str) -> str:
    cleaned = raw.strip()
    for prefix in ("rust-v", "cli-v", "v"):
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix) and cleaned[len(prefix)].isdigit():
            cleaned = cleaned[len(prefix) :]
            break
    return cleaned or "unknown"


def _agy_manifest_url(stack_pins_path: Path | None = None) -> str:
    try:
        specs = cli_health_check.load_cli_specs(stack_pins_path)
    except (OSError, ValueError):
        return DEFAULT_AGY_MANIFEST_URL
    for spec in specs:
        if spec.cli == "agy" and spec.latest.kind == "url_json" and spec.latest.target:
            return spec.latest.target
    return DEFAULT_AGY_MANIFEST_URL


def _default_installed_versions(stack_pins_path: Path | None = None) -> dict[str, str]:
    """Read installed versions via cli_health specs when available, failing open to 'unknown'."""
    versions: dict[str, str] = {}
    try:
        specs = cli_health_check.load_cli_specs(stack_pins_path)
    except (OSError, ValueError):
        return versions
    by_cli = {spec.cli: spec for spec in specs}
    for cli_name in ("agy", "claude", "codex"):
        spec = by_cli.get(cli_name)
        if spec is None:
            continue
        try:
            ver, _reason, _channel = cli_health_check._probe_installed(spec, env=None, timeout=5.0)
            if ver and ver not in {"unknown", "absent"}:
                versions[cli_name] = ver
        except Exception:
            continue
    return versions


def _is_newer_than_installed(candidate: str, installed: str | None) -> bool:
    if not installed or installed == "unknown":
        return True
    behind = cli_health_check.compare_behind(installed, candidate)
    return behind == 1


def _collect_agy(
    *,
    fetcher: HttpBytesFetcher,
    manifest_url: str,
    installed: str | None,
    baseline: bool,
    timeout: float,
    max_bytes: int,
) -> tuple[list[IntakeItem], list[str], dict[str, Any]]:
    try:
        raw = fetcher(manifest_url, {"Accept": "application/json"}, timeout, max_bytes)
        payload = json_depth.loads(raw.decode("utf-8"), max_depth=16)
    except (UnsafeFetchError, UnicodeDecodeError, ValueError, RecursionError, TypeError) as exc:
        reason = exc.reason if isinstance(exc, UnsafeFetchError) else type(exc).__name__
        return [], [f"agy:{reason}"], {"installed": installed or "unknown", "latest": "unknown"}

    if not isinstance(payload, Mapping):
        return [], ["agy:invalid_manifest"], {"installed": installed or "unknown", "latest": "unknown"}
    version = str(payload.get("version") or "").strip()
    if not version:
        return [], ["agy:missing_version"], {"installed": installed or "unknown", "latest": "unknown"}

    notes = str(payload.get("release_notes") or payload.get("notes") or "")
    published_at = _parse_iso_dt(payload.get("published_at") or payload.get("released_at"))
    link = str(payload.get("release_notes_url") or AGY_RELEASE_LINK).strip()
    if not link.startswith("https://"):
        link = AGY_RELEASE_LINK

    behind = cli_health_check.compare_behind(installed or "unknown", version) if installed else "unknown"
    prefix = "cli-baseline" if baseline else "cli"
    event_key = sanitize_event_key(f"{prefix}:agy:{version}", fallback_prefix="cli")
    title = safe_title(
        f"agy {version} baseline (installed: {installed or 'unknown'})"
        if baseline
        else f"agy release {version} (installed: {installed or 'unknown'})"
    )
    summary_parts = [f"CLI agy latest={version}, installed={installed or 'unknown'}, behind={behind}."]
    if baseline:
        summary_parts.append("Baseline delta and recent features review (90-day window).")
    urgency = "urgent" if _BREAKING_SIGNAL_RE.search(notes) else "daily"
    item = _release(
        notes, context=" ".join(summary_parts),
        event_key=event_key,
        title=title,
        link=link,
        source="cli-watch:agy",
        topic="ai",
        projects=("machinery",),
        urgency=urgency,
        collector="cli",
        published_at=published_at,
        severity="high" if urgency == "urgent" else "low",
        baseline=baseline,
    )
    return [item], [], {"installed": installed or "unknown", "latest": version, "behind": behind}


def _collect_github_cli(
    *,
    cli_name: str,
    repo_slug: str,
    url: str,
    fetcher: HttpBytesFetcher,
    installed: str | None,
    baseline: bool,
    now: datetime,
    lookback_days: int,
    timeout: float,
    max_bytes: int,
) -> tuple[list[IntakeItem], list[str], dict[str, Any]]:
    def read_json(target: str) -> Any:
        raw = fetcher(target, _github_headers(), timeout, max_bytes)
        return json_depth.loads(raw.decode("utf-8"), max_depth=24)

    # Asset metadata dominates Codex responses. Keep the same ten candidates,
    # discard prereleases page by page and never follow a feed-supplied page URL.
    page_size = _CODEX_PAGE_SIZE if cli_name == "codex" else 10
    releases: list[Mapping[str, Any]] = []
    try:
        for page in range(1, 10 // page_size + 1):
            payload = read_json(url if page == 1 else f"{url}&page={page}")
            if not isinstance(payload, list):
                raise UnsafeFetchError("invalid_releases_schema")
            releases.extend(
                r for r in payload if isinstance(r, Mapping) and not r.get("draft") and not r.get("prerelease")
            )
            if len(payload) < page_size:
                break
        if cli_name == "codex" and not releases:
            latest = read_json(f"https://api.github.com/repos/{repo_slug}/releases/latest")
            if not isinstance(latest, Mapping) or not latest.get("tag_name") or latest.get("draft") or latest.get("prerelease"):
                raise UnsafeFetchError("invalid_releases_schema")
            releases.append(latest)
    except (UnsafeFetchError, UnicodeDecodeError, ValueError, RecursionError, TypeError) as exc:
        reason = exc.reason if isinstance(exc, UnsafeFetchError) else type(exc).__name__
        return [], [f"{cli_name}:{reason}"], {"installed": installed or "unknown", "latest": "unknown"}

    if not releases:
        return [], [], {"installed": installed or "unknown", "latest": "unknown", "releases_seen": 0}

    latest_rel = releases[0]
    latest_ver = _normalize_tag_version(str(latest_rel.get("tag_name") or latest_rel.get("name") or ""))
    latest_link = str(latest_rel.get("html_url") or f"https://github.com/{repo_slug}/releases")
    if not latest_link.startswith("https://"):
        latest_link = f"https://github.com/{repo_slug}/releases"

    if baseline:
        cutoff = now - timedelta(days=90)
        since_installed: list[str] = []
        recent_90d: list[str] = []
        highlights: list[str] = []
        for rel in releases:
            ver = _normalize_tag_version(str(rel.get("tag_name") or rel.get("name") or ""))
            pub = _parse_iso_dt(rel.get("published_at") or rel.get("created_at"))
            body = str(rel.get("body") or "")
            if _is_newer_than_installed(ver, installed):
                since_installed.append(ver)
            if pub is None or pub >= cutoff:
                recent_90d.append(ver)
                if body:
                    highlights.append(body)
        summary = (
            f"Baseline for {cli_name} ({repo_slug}): installed={installed or 'unknown'}, latest={latest_ver}. "
            f"Releases ahead of installed ({len(since_installed)}): {', '.join(since_installed[:10]) or 'none'}. "
            f"90-day release window ({len(recent_90d)} releases)."
        )
        event_key = sanitize_event_key(f"cli-baseline:{cli_name}:{latest_ver}", fallback_prefix="cli-baseline")
        item = _release(
            "\n".join(highlights), context=summary,
            event_key=event_key,
            title=safe_title(f"{cli_name} baseline {latest_ver} (installed: {installed or 'unknown'})"),
            link=latest_link,
            source=f"cli-watch:{cli_name}",
            topic="ai",
            projects=("machinery",),
            urgency="daily",
            collector="cli",
            published_at=_parse_iso_dt(latest_rel.get("published_at")),
            severity="medium" if since_installed else "low",
            baseline=True,
        )
        return (
            [item],
            [],
            {
                "installed": installed or "unknown",
                "latest": latest_ver,
                "ahead_count": len(since_installed),
                "recent_90d_count": len(recent_90d),
            },
        )

    daily_cutoff: datetime | None = now - timedelta(days=lookback_days) if lookback_days > 0 else None
    items: list[IntakeItem] = []
    for rel in releases[:10]:
        ver = _normalize_tag_version(str(rel.get("tag_name") or rel.get("name") or ""))
        pub = _parse_iso_dt(rel.get("published_at") or rel.get("created_at"))
        if daily_cutoff is not None and pub is not None and pub < daily_cutoff and ver != latest_ver:
            continue
        if installed and not _is_newer_than_installed(ver, installed) and ver != latest_ver:
            continue
        body = str(rel.get("body") or "")
        rel_link = str(rel.get("html_url") or latest_link)
        if not rel_link.startswith("https://"):
            rel_link = latest_link
        breaking = bool(_BREAKING_SIGNAL_RE.search(body))
        urgency = "urgent" if breaking else "daily"
        event_key = sanitize_event_key(f"cli:{cli_name}:{ver}", fallback_prefix="cli")
        items.append(
            _release(
                body, context=f"{repo_slug} {ver} (installed={installed or 'unknown'}):",
                event_key=event_key,
                title=safe_title(f"{cli_name} {ver} released (installed: {installed or 'unknown'})"),
                link=rel_link,
                source=f"cli-watch:{cli_name}",
                topic="ai",
                projects=("machinery",),
                urgency=urgency,
                collector="cli",
                published_at=pub,
                severity="high" if breaking else "low",
                baseline=False,
            )
        )
    return items, [], {"installed": installed or "unknown", "latest": latest_ver, "releases_matched": len(items)}


def collect_cli_releases(
    *,
    fetcher: HttpBytesFetcher | None = None,
    installed_versions: Mapping[str, str] | None = None,
    installed_probe: InstalledProbe | None = None,
    stack_pins_path: Path | None = None,
    baseline: bool = False,
    lookback_days: int = 14,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_bytes: int = DEFAULT_MAX_BYTES,
    now: datetime | None = None,
    clis: Sequence[str] = TRACKED_CLIS,
) -> CollectorResult:
    """Collect release notes for agy, claude, codex, and t3code."""
    active_fetcher = fetcher or _default_fetcher
    current_now = (now or datetime.now(UTC)).astimezone(UTC)

    resolved_installed: dict[str, str] = {}
    if installed_versions is not None:
        resolved_installed.update(installed_versions)
    elif installed_probe is not None:
        for name in clis:
            val = installed_probe(name)
            if val:
                resolved_installed[name] = val
    else:
        resolved_installed.update(_default_installed_versions(stack_pins_path))

    all_items: list[IntakeItem] = []
    errors: list[str] = []
    cli_meta: dict[str, Any] = {}

    for cli_name in clis:
        inst = resolved_installed.get(cli_name)
        if cli_name == "agy":
            manifest_url = _agy_manifest_url(stack_pins_path)
            items, errs, meta = _collect_agy(
                fetcher=active_fetcher,
                manifest_url=manifest_url,
                installed=inst,
                baseline=baseline,
                timeout=timeout,
                max_bytes=max_bytes,
            )
        elif cli_name in _GITHUB_CLI_REPOS:
            slug, url = _GITHUB_CLI_REPOS[cli_name]
            items, errs, meta = _collect_github_cli(
                cli_name=cli_name,
                repo_slug=slug,
                url=url,
                fetcher=active_fetcher,
                installed=inst,
                baseline=baseline,
                now=current_now,
                lookback_days=lookback_days,
                timeout=timeout,
                max_bytes=max_bytes,
            )
        else:
            errors.append(f"unknown_cli:{cli_name}")
            continue
        all_items.extend(items)
        errors.extend(errs)
        cli_meta[cli_name] = meta

    status: CollectorStatus = "ok" if not errors else ("degraded" if len(errors) < len(clis) else "error")
    return CollectorResult(
        collector="cli",
        status=status,
        items=tuple(all_items),
        errors=tuple(errors),
        metadata={"baseline": baseline, "clis": cli_meta},
    )

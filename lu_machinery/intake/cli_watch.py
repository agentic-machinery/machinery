"""Deterministic release watch for feeds declared in stack pins."""

from __future__ import annotations

import hashlib
import http.client
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from lu_machinery.api.occupancy_sanitize import opaque_host_id
from lu_machinery.api.ops_router import _prometheus_vector
from lu_machinery.cli_health import check as cli_health_check
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_root
from lu_machinery.config_layer.loader import read_runtime_yaml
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

_BREAKING_SIGNAL_RE = re.compile(
    r"\b(?:breaking|security|cve-\d{4}-\d{4,7}|vulnerability|deprecated|removed|auth\s+change|sandbox)\b",
    re.IGNORECASE,
)

InstalledProbe = Callable[[str], str | None]
_CONTEXT_LIMIT = 360  # not-a-parameter: reserves news summary budget for verdict, paths, and two quotes


@dataclass(frozen=True)
class ReleaseItem(IntakeItem):
    """Keep note boundaries separate from the human-readable collector preview."""

    context: str = ""
    lines: tuple[str, ...] = ()
    truncated: bool = False
    classify: bool = False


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
    context = safe_summary(context)[:_CONTEXT_LIMIT]
    non_empty = [ln for ln in notes.splitlines() if ln.strip()]
    return ReleaseItem(
        **fields, context=context, lines=tuple(lines), truncated=len(notes) > 1200 or lines != non_empty,
        summary=safe_summary(f"{context} {' '.join(lines)}"),
    )


# Only identifiers, flags and interface names can select matches. Neither a
# release nor a model supplies a file operand, path, regular expression or command.
_FEATURE_WORDS = frozenset({"mcp", "sandbox", "compaction", "resume"})
_FEATURE_TOKEN = re.compile(r"(?<![\w-])(?:--)?[a-z][a-z0-9_-]*(?![\w-])", re.IGNORECASE)


def _feature_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in _FEATURE_TOKEN.findall(text):
        token = raw.lower()
        if token in _FEATURE_WORDS or (token.startswith("--") and len(token) >= 4 and "_" not in token):
            tokens.add(token)
        elif ("_" in token or "-" in token) and not token.startswith("-"):
            parts = token.replace("-", "_").split("_")
            if len(parts) >= 2 and len(parts[0]) >= 2 and all(parts):
                tokens.add(token)
    return tokens


def _code_matches(cli: str, quotes: Sequence[str]) -> str:
    features = {token for line in quotes for token in _feature_tokens(line)}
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
                if features.intersection(_feature_tokens(code)):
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
        requested = tuple(sorted(item.lines, key=lambda line: not _feature_tokens(line)))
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


@dataclass(frozen=True)
class Watch:
    cli: str
    pinned: str | None
    repo: str
    manifest: str
    page_size: int
    classify: bool
    has_health_probe: bool = False


def watch_from_pin(row: Mapping[str, Any]) -> Watch | None:
    config = row.get("release_watch")
    if config is None:
        return None
    raw_health = row.get("cli_health")
    health = {} if raw_health is None else raw_health
    if not isinstance(config, Mapping) or not isinstance(health, Mapping):
        raise ValueError("invalid watch")
    cli = health.get("cli", row.get("name"))
    if not isinstance(cli, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,48}", cli):
        raise ValueError("invalid CLI")
    size = config.get("page_size", 10)  # not-a-parameter: exact divisor of fixed 10-release window
    if type(size) is not int or size not in (1, 2, 5, 10):  # not-a-parameter: divisors of 10-release window
        raise ValueError("invalid release page size")
    repo = config.get("github", "")
    manifest = ""
    if config.get("manifest") is True:
        latest = health.get("latest")
        if not isinstance(latest, Mapping) or latest.get("kind") != "url_json" or repo:
            raise ValueError("invalid manifest")
        manifest = latest.get("url", "")
        if not isinstance(manifest, str) or not manifest.startswith("https://"):
            raise ValueError("invalid manifest URL")
    elif not isinstance(repo, str) or not re.fullmatch(r"[\w-]+/[\w-][\w.-]*", repo, re.ASCII):
        raise ValueError("invalid release repository")
    raw_pinned = row.get("pinned")
    pinned_text = str(raw_pinned).strip() if raw_pinned is not None else ""
    if pinned_text and pinned_text.lower() != "unknown":
        pinned: str | None = pinned_text
    elif row.get("source") == "host":
        pinned = None
    else:
        pinned = "unknown"
    return Watch(cli, pinned, repo, manifest, size, config.get("classify") is True, has_health_probe=bool(health))


def _parse_cli_health_max_age_s(data: Mapping[str, Any]) -> float | None:
    schedule = data.get("cli_health_schedule")
    if schedule is None:
        return None
    if not isinstance(schedule, Mapping):
        raise ValueError("invalid cli_health_schedule")
    interval = schedule.get("interval_s")
    margin = schedule.get("margin_s")
    if (
        isinstance(interval, bool)
        or not isinstance(interval, (int, float))
        or isinstance(margin, bool)
        or not isinstance(margin, (int, float))
        or not math.isfinite(interval)
        or not math.isfinite(margin)
        or interval <= 0
        or margin < 0
    ):
        raise ValueError("invalid cli_health_schedule")
    return float(interval) + float(margin)


def _is_loopback_instance(instance: str) -> bool:
    return instance in {"127.0.0.1", "localhost", "::1"} or instance.startswith(("127.0.0.1:", "localhost:", "[::1]:"))


def _fleet_versions(
    now: datetime, *, max_age_s: float,
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]], list[str]]:
    """One local instant vector. Never publish instance/job/host or authentication labels."""
    try:
        samples = _prometheus_vector('{__name__=~"lu_cli_health_(info|last_run_timestamp_seconds)"}')
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        return {}, {}, ["cli_health_unavailable:prometheus"]

    TargetKey = tuple[str | None, str, str]
    observations: dict[TargetKey, dict[str, str]] = {}
    timestamps: dict[TargetKey, float | None] = {}
    ts_seen: set[TargetKey] = set()

    for sample in samples:
        labels = sample.get("metric") if isinstance(sample, dict) else None
        if not isinstance(labels, dict):
            continue
        raw_server = labels.get("server")
        if raw_server is not None and str(raw_server).strip() != "":
            if not isinstance(raw_server, str) or not opaque_host_id(raw_server):
                continue
            explicit_server: str | None = raw_server
        else:
            explicit_server = None
        target: TargetKey = (explicit_server, str(labels.get("job", "")), str(labels.get("instance", "")))
        observed = observations.setdefault(target, {})
        value = sample.get("value")
        if not isinstance(value, list) or len(value) != 2:
            continue
        try:
            number = float(value[1])
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(number):
            continue
        if labels.get("__name__") == "lu_cli_health_last_run_timestamp_seconds":
            if target in ts_seen and timestamps.get(target) != number:
                timestamps[target] = None
            else:
                ts_seen.add(target)
                timestamps[target] = number
        elif labels.get("__name__") == "lu_cli_health_info" and number == 1:
            name, version = labels.get("cli"), labels.get("installed")
            if (isinstance(name, str) and isinstance(version, str) and len(version) <= 64
                    and cli_health_check.compare_behind(version, version) == 0):
                observed[name] = version if name not in observed else "unknown"

    versions: dict[str, dict[str, str]] = {}
    server_health: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    def evaluate(server: str, target: TargetKey) -> None:
        observed = observations[target]
        ts = timestamps.get(target)
        if ts is None:
            versions[server] = {}
            server_health[server] = {"status": "missing_timestamp"}
            warnings.append(f"cli_health_missing_timestamp:{server}")
            return
        age_s = now.timestamp() - ts
        if 0 <= age_s <= max_age_s:
            versions[server] = observed
            server_health[server] = {"status": "ok", "age_s": round(age_s, 1)}
        else:
            versions[server] = {}
            server_health[server] = {"status": "stale", "age_s": round(age_s, 1)}
            warnings.append(f"cli_health_stale:{server}")

    explicit_by_server: dict[str, list[TargetKey]] = {}
    unlabelled: list[TargetKey] = []
    for target in observations:
        if target[0] is not None:
            explicit_by_server.setdefault(target[0], []).append(target)
        else:
            unlabelled.append(target)

    used_servers = set(explicit_by_server)
    for server in sorted(explicit_by_server):
        targets = explicit_by_server[server]
        if len(targets) > 1:
            versions[server] = {}
            server_health[server] = {"status": "conflict"}
            warnings.append(f"cli_health_conflict:{server}")
        else:
            evaluate(server, targets[0])

    unlabelled.sort(key=lambda t: (t[1] != "node", not _is_loopback_instance(t[2]), t[1], t[2]))
    next_slot = 1
    for target in unlabelled:
        while f"server-{next_slot}" in used_servers:
            next_slot += 1
        server = f"server-{next_slot}"
        used_servers.add(server)
        next_slot += 1
        evaluate(server, target)

    return versions, server_health, warnings


def _is_newer_than_installed(candidate: str, installed: str | None) -> bool:
    if not installed or installed == "unknown":
        return True
    behind = cli_health_check.compare_behind(installed, candidate)
    return behind == 1


def _collect_manifest(
    *,
    cli_name: str,
    fetcher: HttpBytesFetcher,
    manifest_url: str,
    installed: str | None,
    baseline: bool,
    timeout: float,
    max_bytes: int,
) -> tuple[list[ReleaseItem], list[str], dict[str, Any]]:
    try:
        raw = fetcher(manifest_url, {"Accept": "application/json"}, timeout, max_bytes)
        payload = json_depth.loads(raw.decode("utf-8"), max_depth=16)
    except (UnsafeFetchError, UnicodeDecodeError, ValueError, RecursionError, TypeError) as exc:
        reason = exc.reason if isinstance(exc, UnsafeFetchError) else type(exc).__name__
        return [], [f"{cli_name}:{reason}"], {"installed": installed or "unknown", "latest": "unknown"}

    if not isinstance(payload, Mapping):
        return [], [f"{cli_name}:invalid_manifest"], {"installed": installed or "unknown", "latest": "unknown"}
    version = str(payload.get("version") or "").strip()
    if not version:
        return [], [f"{cli_name}:missing_version"], {"installed": installed or "unknown", "latest": "unknown"}

    notes = str(payload.get("release_notes") or payload.get("notes") or "")
    published_at = _parse_iso_dt(payload.get("published_at") or payload.get("released_at"))
    link = str(payload.get("release_notes_url") or manifest_url).strip()
    if not link.startswith("https://"):
        link = manifest_url

    behind = cli_health_check.compare_behind(installed or "unknown", version) if installed else "unknown"
    prefix = "cli-baseline" if baseline else "cli"
    event_key = sanitize_event_key(f"{prefix}:{cli_name}:{version}", fallback_prefix="cli")
    title = safe_title(
        f"{cli_name} {version} baseline (installed: {installed or 'unknown'})"
        if baseline
        else f"{cli_name} release {version} (installed: {installed or 'unknown'})"
    )
    summary_parts = [f"CLI {cli_name} latest={version}, installed={installed or 'unknown'}, behind={behind}."]
    if baseline:
        summary_parts.append("Baseline delta and recent features review (90-day window).")
    urgency = "urgent" if _BREAKING_SIGNAL_RE.search(notes) else "daily"
    item = _release(
        notes, context=" ".join(summary_parts),
        event_key=event_key,
        title=title,
        link=link,
        source=f"cli-watch:{cli_name}",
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
    page_size: int,
    fetcher: HttpBytesFetcher,
    installed: str | None,
    baseline: bool,
    now: datetime,
    lookback_days: int,
    timeout: float,
    max_bytes: int,
) -> tuple[list[ReleaseItem], list[str], dict[str, Any]]:
    def read_json(target: str) -> Any:
        raw = fetcher(target, _github_headers(), timeout, max_bytes)
        return json_depth.loads(raw.decode("utf-8"), max_depth=24)

    # Asset metadata can dominate responses. Keep the same ten candidates,
    # discard prereleases page by page and never follow a feed-supplied page URL.
    url = f"https://api.github.com/repos/{repo_slug}/releases?per_page={page_size}"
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
        if page_size < 10 and not releases:  # not-a-parameter: fallback when paginated 10-item window has no stable release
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
    items: list[ReleaseItem] = []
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
    clis: Sequence[str] | None = None,
) -> CollectorResult:
    """Collect configured feeds and compare existing health readings without running probes."""
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        data = read_runtime_yaml(stack_pins_path or cli_health_check.default_config_path())
        if not isinstance(data, dict) or not isinstance(data.get("pins"), list):
            raise ValueError("missing pins")
        max_age_s = _parse_cli_health_max_age_s(data)
        if max_age_s is None and stack_pins_path is not None:
            default_data = read_runtime_yaml(cli_health_check.default_config_path())
            if isinstance(default_data, Mapping):
                max_age_s = _parse_cli_health_max_age_s(default_data)
        watches: dict[str, Watch] = {}
        for row in data["pins"]:
            if not isinstance(row, dict):
                raise ValueError("invalid pin")
            spec = watch_from_pin(row)
            if spec is not None:
                if spec.cli in watches:
                    raise ValueError("duplicate watch")
                watches[spec.cli] = spec
        if not watches:
            raise ValueError("no release feeds")
    except (OSError, ValueError, yaml.YAMLError):
        return CollectorResult("cli", "error", errors=("invalid_release_watch",))

    names = tuple(watches) if clis is None else clis
    live_health = installed_versions is None and installed_probe is None
    server_health: dict[str, dict[str, Any]] = {}
    health_warnings: list[str] = []
    if installed_versions is not None:
        fleet = {"server-1": dict(installed_versions)}
    elif installed_probe is not None:
        fleet = {"server-1": {name: installed_probe(name) or "unknown" for name in names}}
    else:
        if max_age_s is None:
            return CollectorResult("cli", "error", errors=("invalid_cli_health_schedule",))
        fleet, server_health, health_warnings = _fleet_versions(current_now, max_age_s=max_age_s)

    prom_unavailable = "cli_health_unavailable:prometheus" in health_warnings
    if len(fleet) < 2:
        for label in ("server-1", "server-2"):
            if label not in fleet:
                fleet[label] = {}
                if live_health:
                    server_health.setdefault(label, {"status": "unavailable" if prom_unavailable else "missing"})
                    if not prom_unavailable:
                        health_warnings.append(f"cli_health_missing:{label}")
            if len(fleet) == 2:
                break

    probed_names = [n for n in names if n in watches and watches[n].has_health_probe]
    if live_health and probed_names:
        for server in sorted(fleet):
            if server_health.get(server, {}).get("status") == "ok" and not any(
                fleet[server].get(n) for n in probed_names
            ):
                server_health[server] = {**server_health[server], "status": "empty"}
                health_warnings.append(f"cli_health_empty:{server}")

    all_items: list[IntakeItem] = []
    fetch_errors: list[str] = []
    cli_meta: dict[str, Any] = {}
    for cli_name in names:
        watch = watches.get(cli_name)
        if watch is None:
            fetch_errors.append(f"unknown_cli:{cli_name}")
            continue
        versions = {s: fleet[s].get(cli_name) or "unknown" for s in sorted(fleet)}
        known = [v for v in versions.values() if v != "unknown"]
        # Preserve the original server as the comparison point for the
        # historical release window, independent of the peer's availability.
        installed: str | None = versions.get("server-1", next(iter(versions.values())))
        if installed == "unknown":
            installed = None
        status_line = ", ".join(f"{key}={value}" for key, value in versions.items())
        if watch.manifest:
            items, errs, meta = _collect_manifest(
                cli_name=cli_name, fetcher=fetcher or _default_fetcher, manifest_url=watch.manifest,
                installed=installed, baseline=baseline, timeout=timeout, max_bytes=max_bytes,
            )
        else:
            items, errs, meta = _collect_github_cli(
                cli_name=cli_name, repo_slug=watch.repo, page_size=watch.page_size,
                fetcher=fetcher or _default_fetcher, installed=installed, baseline=baseline,
                now=current_now, lookback_days=lookback_days, timeout=timeout, max_bytes=max_bytes,
            )
        pin_part = f"pinned={watch.pinned}" if watch.pinned is not None else "unpinned"
        prefix = f"{status_line}, {pin_part}. "
        for index, item in enumerate(items):
            all_items.append(replace(
                item, context=(prefix + item.context)[:_CONTEXT_LIMIT], summary=safe_summary(prefix + item.summary),
                # Missing health can admit extra historical releases. Those
                # must not expand the model budget either.
                classify=watch.classify and (installed is not None or index == 0),
            ))
        if len(set(known)) > 1:
            digest = hashlib.sha256(status_line.encode()).hexdigest()[:16]
            all_items.append(IntakeItem(
                event_key=f"cli-drift:{cli_name}:{digest}",
                title=safe_title(f"{cli_name} installed versions differ: {status_line}"),
                link=watch.manifest or f"https://github.com/{watch.repo}/releases",
                source=f"cli-watch:{cli_name}", topic="ai", projects=("machinery",), urgency="daily",
                summary=safe_summary(f"{cli_name} version difference: {prefix}"), collector="cli", severity="medium",
            ))
        fetch_errors.extend(errs)
        cli_meta[cli_name] = {**meta, "installed_by_server": versions, "pinned": watch.pinned}

    all_errors = [*fetch_errors, *health_warnings]
    if fetch_errors and len(fetch_errors) >= len(names):
        status: CollectorStatus = "error"
    elif all_errors:
        status = "degraded"
    else:
        status = "ok"
    metadata: dict[str, Any] = {"baseline": baseline, "clis": cli_meta}
    if live_health:
        metadata["max_age_s"] = max_age_s
        metadata["fleet_health"] = server_health
        metadata["warnings"] = list(health_warnings)
    return CollectorResult(
        collector="cli", status=status, items=tuple(all_items), errors=tuple(all_errors),
        metadata=metadata,
    )

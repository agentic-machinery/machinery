"""Deterministic advisories collector reusing lu_machinery.security.advisory_match."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from lu_machinery.intake.http_safe import (
    HARD_MAX_BYTES,
    UnsafeFetchError,
    fetch_https_bytes,
    resolve_safe_executable,
    run_checked_command,
)
from lu_machinery.intake.models import (
    CollectorResult,
    CollectorStatus,
    IntakeItem,
    safe_summary,
    safe_title,
    sanitize_event_key,
)
from lu_machinery.security import advisory_match as am

_KEV_MIRROR = "https://raw.githubusercontent.com/cisagov/kev-data/develop/known_exploited_vulnerabilities.json"


def _read_kev(url: str, _body: bytes | None, timeout: float) -> bytes:
    try:
        return fetch_https_bytes(url, timeout=timeout, max_bytes=HARD_MAX_BYTES, max_redirects=0)
    except UnsafeFetchError as exc:
        raise am.FeedReadError(exc.reason) from None


def collect_dpkg_packages(
    *,
    ecosystem: str = am.DEFAULT_OS_ECOSYSTEM,
    project: str = "fleet",
    dpkg_query_bin: str | None = None,
) -> list[am.PackageRecord]:
    """Read installed Debian/Ubuntu source packages from dpkg-query when available."""
    binary = resolve_safe_executable(dpkg_query_bin if dpkg_query_bin is not None else "dpkg-query")
    if not binary:
        return []
    try:
        proc = run_checked_command(
            binary,
            ["-W", "-f=${source:Package}\t${Package}\t${source:Version}\t${Version}\n"],
            timeout=15.0,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []

    seen: dict[tuple[str, str], am.PackageRecord] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        src_pkg = (parts[0].strip() or parts[1].strip())
        src_ver = (parts[2].strip() or parts[3].strip())
        if not src_pkg or not src_ver:
            continue
        if src_pkg.lower().startswith(("linux-image", "linux-headers", "linux-modules")):
            continue
        key = (src_pkg, src_ver)
        if key not in seen:
            seen[key] = am.PackageRecord(
                ecosystem=ecosystem,
                name=src_pkg,
                version=src_ver,
                project=project,
                source_file="dpkg",
                kernel=src_pkg == "linux",
            )
    return list(seen.values())


def derive_installed_package_names(
    *,
    include_dpkg: bool = False,
    inventory_path: Path | None = None,
    extra_names: Sequence[str] = (),
    dpkg_query_bin: str | None = None,
) -> tuple[str, ...]:
    """Derive normalized OS/installed package names from dpkg, inventory file, and explicit extras."""
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        cleaned = raw.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            names.append(cleaned)

    for extra in extra_names:
        _add(extra)
    if include_dpkg:
        for rec in collect_dpkg_packages(dpkg_query_bin=dpkg_query_bin):
            _add(rec.name)
    if inventory_path is not None:
        try:
            for rec in am.load_inventory_file(inventory_path):
                _add(rec.name)
        except (ValueError, OSError):
            pass
    return tuple(names)


def collect_advisories(
    *,
    repo_dirs: Mapping[str, Path] | None = None,
    repos_root_dir: Path | None = None,
    inventory_path: Path | None = None,
    extra_packages: Sequence[am.PackageRecord] = (),
    include_dpkg: bool = False,
    fetcher: am.HttpFetcher | None = None,
    timeout: float = 20.0,
) -> CollectorResult:
    """Run lu_machinery.security.advisory_match and convert matches into IntakeItem records."""
    packages: list[am.PackageRecord] = []
    scanned_repos: list[str] = []
    missing_repos: list[str] = []
    errors: list[str] = []

    try:
        repo_pkgs, scanned_repos, missing_repos = am.collect_repo_lockfiles(
            repo_dirs=repo_dirs,
            repos_root_dir=repos_root_dir,
        )
        packages.extend(repo_pkgs)
    except (ValueError, OSError) as exc:
        errors.append(f"lockfiles:{type(exc).__name__}")

    if inventory_path is not None:
        try:
            packages.extend(am.load_inventory_file(inventory_path))
        except (ValueError, OSError) as exc:
            errors.append(f"inventory:{type(exc).__name__}")

    if include_dpkg:
        packages.extend(collect_dpkg_packages())

    if extra_packages:
        packages.extend(extra_packages)

    # Keep the OSV fetcher unchanged so the matcher's bounded detail pool still runs.
    kev_source = am.CISA_KEV_URL

    def fetch_kev(url: str, _body: bytes | None, timeout: float) -> bytes:
        nonlocal kev_source
        read = fetcher or _read_kev
        try:
            return read(url, None, timeout)
        except am.FeedReadError as exc:
            if exc.category != "http_403":
                raise
            kev_source = _KEV_MIRROR
            return read(kev_source, None, timeout)

    report = am.run_match(
        packages=packages,
        fetcher=fetcher,
        kev_fetcher=fetch_kev,
        timeout=timeout,
        scanned_repos=scanned_repos,
        missing_repos=missing_repos,
    )

    for feed_name, feed_info in (report.get("feeds") or {}).items():
        if isinstance(feed_info, Mapping) and feed_info.get("status") != "ok":
            errors.append(f"{feed_name}:{feed_info.get('error') or 'unknown'}")

    items: list[IntakeItem] = []
    for match in report.get("matches") or ():
        if not isinstance(match, Mapping):
            continue
        urgency = str(match.get("urgency") or "daily")
        if urgency == "dropped":
            continue
        event_key = sanitize_event_key(str(match.get("event_key") or "advisory"), fallback_prefix="advisory")
        title = safe_title(str(match.get("title") or event_key))
        summary = safe_summary(str(match.get("summary") or title))
        link = str(match.get("link") or "")
        extra_links = tuple(str(u) for u in (match.get("extra_links") or ()) if isinstance(u, str))
        projects = tuple(str(p) for p in (match.get("projects") or ("fleet",)) if isinstance(p, str))
        cves = tuple(str(c) for c in (match.get("cves") or ()) if isinstance(c, str))
        adv_ids = tuple(str(a) for a in (match.get("advisory_ids") or ()) if isinstance(a, str))
        in_kev = bool(match.get("in_kev", False))
        severity = str(match.get("severity") or "unknown")
        items.append(
            IntakeItem(
                event_key=event_key,
                title=title,
                link=link,
                source=str(match.get("source") or "osv"),
                topic="security",
                projects=projects or ("fleet",),
                urgency=urgency,
                summary=summary,
                collector="advisories",
                extra_links=extra_links,
                advisory_ids=tuple(dict.fromkeys([*adv_ids, *cves])),
                severity=severity,
                in_kev=in_kev,
                active_exposure=in_kev or urgency == "urgent",
            )
        )

    status: CollectorStatus = "error" if report.get("status") == "unknown" else ("degraded" if errors else "ok")
    return CollectorResult(
        collector="advisories",
        status=status,
        items=tuple(items),
        errors=tuple(errors),
        metadata={
            "advisory_status": report.get("status"),
            "kev_source": kev_source,
            "checked_packages": report.get("checked_packages", 0),
            "scanned_repos": scanned_repos,
            "missing_repos": missing_repos,
        },
    )

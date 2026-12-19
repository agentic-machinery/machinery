"""Deterministic KubeDojo curriculum feed (Kubernetes releases, deprecations, CKA/CKAD/CKS & CNCF)."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from lu_machinery.common import json_depth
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
    safe_summary,
    safe_title,
    sanitize_event_key,
)

# Registered project key in fleet_repos.yaml (accepted by news_store.validate_projects).
KUBEDOJO_PROJECT_KEY = "kube-dojo"

# Canonical CNCF/Kubernetes feed mapping used when KubeDojo repo is absent or to map discovered projects.
KUBEDOJO_CNCF_FEEDS: dict[str, tuple[str, str]] = {
    "kubernetes": ("kubernetes/kubernetes", "https://api.github.com/repos/kubernetes/kubernetes/releases?per_page=10"),
    "cncf-curriculum": ("cncf/curriculum", "https://api.github.com/repos/cncf/curriculum/releases?per_page=10"),
    "helm": ("helm/helm", "https://api.github.com/repos/helm/helm/releases?per_page=5"),
    "cilium": ("cilium/cilium", "https://api.github.com/repos/cilium/cilium/releases?per_page=5"),
    "etcd": ("etcd-io/etcd", "https://api.github.com/repos/etcd-io/etcd/releases?per_page=5"),
    "argocd": ("argoproj/argo-cd", "https://api.github.com/repos/argoproj/argo-cd/releases?per_page=5"),
    "prometheus": ("prometheus/prometheus", "https://api.github.com/repos/prometheus/prometheus/releases?per_page=5"),
    "coredns": ("coredns/coredns", "https://api.github.com/repos/coredns/coredns/releases?per_page=5"),
    "envoy": ("envoyproxy/envoy", "https://api.github.com/repos/envoyproxy/envoy/releases?per_page=5"),
}

_DEPRECATION_OR_EXAM_RE = re.compile(
    r"\b(?:deprecat(?:ed|ion)|removed|breaking|cka|ckad|cks|kubernetes\s+1\.\d+|v1\.\d+\.0\b|security|cve-\d{4}-\d{4,7})\b",
    re.IGNORECASE,
)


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


def discover_kubedojo_projects(kubedojo_repo: Path | None) -> tuple[str, ...]:
    """Derive watched CNCF project slugs from KubeDojo repo docs/data if present, else KUBEDOJO_CNCF_FEEDS."""
    always = ["kubernetes", "cncf-curriculum"]
    if kubedojo_repo is None or not kubedojo_repo.is_dir():
        return tuple(KUBEDOJO_CNCF_FEEDS.keys())

    discovered: list[str] = list(always)
    # Scan markdown/yaml/json docs in KubeDojo for known CNCF project mentions.
    corpus_parts: list[str] = []
    for rel_dir in ("src/content/docs", "src/data", "docs"):
        target = kubedojo_repo / rel_dir
        if not target.is_dir():
            continue
        for path in sorted(target.rglob("*")):
            if path.is_file() and path.suffix.lower() in {".md", ".mdx", ".yaml", ".yml", ".json"}:
                try:
                    corpus_parts.append(path.read_text(encoding="utf-8", errors="ignore")[:32768])
                except OSError:
                    continue
    corpus = "\n".join(corpus_parts).lower()
    if not corpus:
        return tuple(KUBEDOJO_CNCF_FEEDS.keys())

    for slug in KUBEDOJO_CNCF_FEEDS:
        if slug in discovered:
            continue
        token = slug.replace("-", " ")
        if slug in corpus or token in corpus:
            discovered.append(slug)
    return tuple(discovered)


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


def _clean_version(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("v") and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]
    return cleaned or "unknown"


def collect_kubedojo(
    *,
    fetcher: HttpBytesFetcher | None = None,
    kubedojo_repo: Path | None = None,
    slugs: Sequence[str] | None = None,
    lookback_days: int = 30,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_bytes: int = DEFAULT_MAX_BYTES,
    now: datetime | None = None,
) -> CollectorResult:
    """Fetch Kubernetes releases/deprecations and CNCF/CKA/CKAD/CKS curriculum updates."""
    active_fetcher = fetcher or _default_fetcher
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current_now - timedelta(days=lookback_days) if lookback_days > 0 else None

    target_slugs = tuple(slugs) if slugs is not None else discover_kubedojo_projects(kubedojo_repo)
    items: list[IntakeItem] = []
    errors: list[str] = []
    matched_by_slug: dict[str, int] = {}

    for slug in target_slugs:
        feed = KUBEDOJO_CNCF_FEEDS.get(slug)
        if feed is None:
            errors.append(f"unknown_slug:{slug}")
            continue
        repo_slug, url = feed
        try:
            raw = active_fetcher(url, _github_headers(), timeout, max_bytes)
            payload = json_depth.loads(raw.decode("utf-8"), max_depth=24)
        except (UnsafeFetchError, UnicodeDecodeError, ValueError, RecursionError, TypeError) as exc:
            reason = exc.reason if isinstance(exc, UnsafeFetchError) else type(exc).__name__
            errors.append(f"{slug}:{reason}")
            matched_by_slug[slug] = 0
            continue

        if not isinstance(payload, list):
            errors.append(f"{slug}:invalid_schema")
            matched_by_slug[slug] = 0
            continue

        releases = [r for r in payload if isinstance(r, Mapping) and not r.get("draft") and not r.get("prerelease")]
        slug_count = 0
        for rel in releases[:5]:
            ver = _clean_version(str(rel.get("tag_name") or rel.get("name") or ""))
            pub = _parse_iso_dt(rel.get("published_at") or rel.get("created_at"))
            if cutoff is not None and pub is not None and pub < cutoff:
                continue
            body = str(rel.get("body") or "").strip()
            link = str(rel.get("html_url") or f"https://github.com/{repo_slug}/releases")
            if not link.startswith("https://"):
                link = f"https://github.com/{repo_slug}/releases"

            is_major_k8s = slug == "kubernetes" and bool(re.fullmatch(r"1\.\d+\.0", ver))
            is_exam_update = slug == "cncf-curriculum" or bool(re.search(r"\b(?:cka|ckad|cks)\b", f"{ver} {body}", re.IGNORECASE))
            has_signal = bool(_DEPRECATION_OR_EXAM_RE.search(f"{ver} {body}"))
            urgency = "urgent" if (is_major_k8s or is_exam_update) else "daily"
            severity = "high" if (is_major_k8s or is_exam_update) else ("medium" if has_signal else "low")

            event_key = sanitize_event_key(f"kubedojo:{slug}:{ver}", fallback_prefix="kubedojo")
            title = safe_title(f"KubeDojo watch: {slug} {ver} ({repo_slug})")
            summary = safe_summary(
                f"CNCF/Kubernetes curriculum watch ({repo_slug} {ver}): "
                f"{body[:1200] or 'Release published; check Release Radar and exam curriculum alignment.'}"
            )
            items.append(
                IntakeItem(
                    event_key=event_key,
                    title=title,
                    link=link,
                    source=f"kubedojo:{slug}",
                    topic="kubedojo",
                    projects=(KUBEDOJO_PROJECT_KEY,),
                    urgency=urgency,
                    summary=summary,
                    collector="kubedojo",
                    published_at=pub,
                    severity=severity,
                )
            )
            slug_count += 1
        matched_by_slug[slug] = slug_count

    status: CollectorStatus = "ok" if not errors else ("degraded" if len(errors) < len(target_slugs) else "error")
    return CollectorResult(
        collector="kubedojo",
        status=status,
        items=tuple(items),
        errors=tuple(errors),
        metadata={"watched_slugs": list(target_slugs), "matched_by_slug": matched_by_slug},
    )

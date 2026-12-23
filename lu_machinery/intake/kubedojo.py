"""Deterministic KubeDojo curriculum feed (Kubernetes releases, deprecations, CKA/CKAD/CKS & CNCF)."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from lu_machinery.common import json_depth
from lu_machinery.control_plane import news_store
from lu_machinery.intake.http_safe import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT_S,
    HttpBytesFetcher,
    UnsafeFetchError,
    UnsafeXmlError,
    fetch_https_bytes,
    parse_xml_safe,
)
from lu_machinery.intake.models import (
    CollectorResult,
    CollectorStatus,
    IntakeItem,
    safe_summary,
    safe_title,
    sanitize_event_key,
    strip_html_text,
)
from lu_machinery.intake.secnews import _parse_feed_datetime, _rss_entries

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

ANNOUNCEMENT_FEEDS = {
    "kubernetes-blog": "https://kubernetes.io/feed.xml",
    "cncf-announcements": "https://www.cncf.io/announcements/feed/",
    "lf-training": "https://training.linuxfoundation.org/feed/",
}
_PROGRAM_PAGES = {
    "kubestronaut": "https://www.cncf.io/training/kubestronaut/kubestronaut-faq/",
    "golden-kubestronaut": "https://training.linuxfoundation.org/certification/golden-kubestronaut-bundle/",
}
_EXAM_RE = re.compile(r"\b(?:cka|ckad|cks|kcna|kcsa|ckne|cnpe|kubestronaut)\b", re.I)
_CHANGE_RE = re.compile(
    r"\b(?:new|updat\w*|chang\w*|revis\w*|launch\w*|introduc\w*|retir\w*|announc\w*|transition\w*|"
    r"effective|version|refresh\w*|releas\w*|expir\w*|mov\w*|replac\w*|require\w*|mandatory|added)\b", re.I,
)
_DEPRECATION_RE = re.compile(r"\b(?:deprecat\w*|remov(?:als?|ed|ing|es?)|end of life|sunset\w*|retir\w*)\b", re.I)
_K8S_VERSION_RE = re.compile(r"\b(?:kubernetes|k8s)\s+v?1\.\d+\b", re.I)
_GRADUATION_RE = re.compile(r"\bgraduat(?:e[ds]?|ion|ing)\b", re.I)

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
        if slug in corpus or token in corpus or (slug == "argocd" and "argo cd" in corpus):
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


def _collect_commits_fallback(
    *,
    slug: str,
    repo_slug: str,
    fetcher: HttpBytesFetcher,
    cutoff: datetime | None,
    timeout: float,
    max_bytes: int,
) -> list[IntakeItem]:
    """Fallback to recent commits when a watched repository (e.g. cncf/curriculum) publishes no GitHub Releases."""
    commits_url = f"https://api.github.com/repos/{repo_slug}/commits?per_page=5"
    try:
        raw = fetcher(commits_url, _github_headers(), timeout, max_bytes)
        payload = json_depth.loads(raw.decode("utf-8"), max_depth=24)
    except (UnsafeFetchError, UnicodeDecodeError, ValueError, RecursionError, TypeError):
        return []
    if not isinstance(payload, list):
        return []

    items: list[IntakeItem] = []
    for entry in payload[:5]:
        if not isinstance(entry, Mapping):
            continue
        sha = str(entry.get("sha") or "").strip()
        commit_obj = entry.get("commit")
        if not sha or not isinstance(commit_obj, Mapping):
            continue
        short_sha = sha[:10]
        message = str(commit_obj.get("message") or "").strip()
        first_line = next((ln.strip() for ln in message.splitlines() if ln.strip()), f"commit {short_sha}")
        committer = commit_obj.get("committer")
        author = commit_obj.get("author")
        raw_date = (
            committer.get("date")
            if isinstance(committer, Mapping) and committer.get("date")
            else (author.get("date") if isinstance(author, Mapping) else None)
        )
        pub = _parse_iso_dt(raw_date)
        if cutoff is not None and pub is not None and pub < cutoff:
            continue
        link = str(entry.get("html_url") or f"https://github.com/{repo_slug}/commit/{sha}")
        if not link.startswith("https://"):
            link = f"https://github.com/{repo_slug}/commits"

        is_exam_update = slug == "cncf-curriculum" or bool(_EXAM_RE.search(message))
        has_signal = bool(_DEPRECATION_OR_EXAM_RE.search(message))
        urgency = "urgent" if is_exam_update else "daily"
        severity = "high" if is_exam_update else ("medium" if has_signal else "low")

        items.append(
            IntakeItem(
                event_key=sanitize_event_key(f"kubedojo:{slug}:commit-{short_sha}", fallback_prefix="kubedojo"),
                title=safe_title(f"KubeDojo watch: {slug} {short_sha} ({first_line[:100]})"),
                link=link,
                source=f"kubedojo:{slug}",
                topic="kubedojo",
                projects=(KUBEDOJO_PROJECT_KEY,),
                urgency=urgency,
                summary=safe_summary(
                    f"CNCF/Kubernetes curriculum watch ({repo_slug} commit {short_sha}): {message[:1200] or first_line}"
                ),
                collector="kubedojo",
                published_at=pub,
                severity=severity,
            )
        )
    return items


class _ProgramNotices(HTMLParser):
    """Read dated prerequisite notices that do not appear in the announcement feeds."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] | None = None
        self.notices: set[str] = set()
        self.has_program = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "p":
            self.parts = []

    def handle_data(self, data: str) -> None:
        if self.parts is not None:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "p" or self.parts is None:
            return
        text = " ".join("".join(self.parts).split())
        self.parts = None
        if "kubestronaut" in text.lower():
            self.has_program = True
            if re.search(r"\b20\d\d\b", text) and re.search(r"\b(?:require\w*|mandatory|prerequisites?)\b", text, re.I):
                self.notices.add(text)


def _program_entries(url: str, raw: bytes) -> list[dict[str, str]]:
    parser = _ProgramNotices()
    try:
        parser.feed(raw.decode("utf-8"))
        parser.close()
    except ValueError:
        raise UnsafeFetchError("invalid_program_html") from None
    if not parser.has_program:
        raise UnsafeFetchError("missing_program_content")
    return [{"title": text, "description": text, "link": url, "published": ""} for text in sorted(parser.notices)]


def _announcement_topic(slug: str, title: str, summary: str, watched: Sequence[str]) -> str | None:
    """Use the headline and lead, excluding long article bodies and promotional footers."""
    if re.search(r"\b(?:save|discount|sale|black friday)\b|\d+%\s*off", title, re.I):
        return None
    lead = f"{title} {summary[:400]}"
    if _GRADUATION_RE.search(title):
        for project in watched:
            if project not in KUBEDOJO_CNCF_FEEDS or project == "cncf-curriculum":
                continue
            pattern = r"argo[ -]?cd" if project == "argocd" else re.escape(project)
            if re.search(rf"\b{pattern}\b", title, re.I):
                return "graduation"
        return None
    k8s = re.search(r"\b(?:kubernetes|k8s)\b", lead, re.I)
    exam = _EXAM_RE.search(lead) or (
        re.search(r"\b(?:exams?|certifications?|curricul(?:um|a))\b", lead, re.I)
        and (k8s or slug == "cncf-announcements" or re.search(r"\b(?:CNCF|cloud native)\b", lead, re.I))
    )
    if exam and (_CHANGE_RE.search(lead) or _K8S_VERSION_RE.search(lead)):
        return "exam"
    if _K8S_VERSION_RE.search(title) or (
        (slug == "kubernetes-blog" or k8s) and _DEPRECATION_RE.search(title)
    ) or re.search(r"\b(?:kubernetes|k8s)\s+release\b", title, re.I):
        return "kubernetes"
    return None


def _collect_announcements(
    slug: str, watched: Sequence[str], fetcher: HttpBytesFetcher, cutoff: datetime | None, timeout: float, max_bytes: int,
) -> list[IntakeItem]:
    if slug in _PROGRAM_PAGES:
        url = _PROGRAM_PAGES[slug]
        raw = fetcher(url, {"Accept": "text/html"}, timeout, max_bytes)
        if len(raw) > max_bytes:
            raise UnsafeFetchError("response_too_large")
        entries = _program_entries(url, raw)
    else:
        url = ANNOUNCEMENT_FEEDS[slug]
        headers = {"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"}
        root = parse_xml_safe(fetcher(url, headers, timeout, max_bytes), max_bytes=max_bytes)
        if root.local_name not in {"rss", "feed"}:
            raise UnsafeXmlError("invalid_feed")
        entries = _rss_entries(root)
    items: dict[str, IntakeItem] = {}
    for entry in entries:
        title = strip_html_text(entry["title"][:512])
        summary = strip_html_text(entry["description"][:1600])
        topic = "exam" if slug in _PROGRAM_PAGES else _announcement_topic(slug, title, summary, watched)
        if not title or not topic:
            continue
        try:
            link = news_store.validate_http_url(entry["link"])
            pub = _parse_feed_datetime(entry["published"])
        except (ValueError, OverflowError):
            continue
        if not link.startswith(f"https://{urlsplit(url).netloc}/") or (cutoff and pub and pub < cutoff):
            continue
        identity = entry["title"] if slug in _PROGRAM_PAGES else link
        digest = hashlib.sha256(identity.encode()).hexdigest()[:24]
        items[digest] = IntakeItem(
            event_key=f"kubedojo:{slug}:{digest}",
            title=safe_title(title),
            link=link,
            source=f"kubedojo:{slug}",
            topic="kubedojo",
            projects=(KUBEDOJO_PROJECT_KEY,),
            urgency="urgent" if topic == "exam" else "daily",
            severity="high" if topic == "exam" else "medium",
            summary=safe_summary(summary or title),
            collector="kubedojo",
            published_at=pub,
        )
    return list(items.values())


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

    watched = discover_kubedojo_projects(kubedojo_repo)
    target_slugs = tuple(slugs) if slugs is not None else (*watched, *ANNOUNCEMENT_FEEDS, *_PROGRAM_PAGES)
    items: list[IntakeItem] = []
    errors: list[str] = []
    matched_by_slug: dict[str, int] = {}

    for slug in target_slugs:
        if slug in ANNOUNCEMENT_FEEDS or slug in _PROGRAM_PAGES:
            try:
                announcements = _collect_announcements(slug, watched, active_fetcher, cutoff, timeout, max_bytes)
            except (UnsafeFetchError, UnsafeXmlError) as exc:
                errors.append(f"{slug}:{exc.reason}")
                matched_by_slug[slug] = 0
                continue
            items.extend(announcements)
            matched_by_slug[slug] = len(announcements)
            continue
        feed = KUBEDOJO_CNCF_FEEDS.get(slug)
        if feed is None:
            errors.append(f"unknown_slug:{slug}")
            continue
        repo_slug, url = feed
        releases_not_found = False
        try:
            raw = active_fetcher(url, _github_headers(), timeout, max_bytes)
            payload = json_depth.loads(raw.decode("utf-8"), max_depth=24)
        except UnsafeFetchError as exc:
            if exc.reason == "http_404":
                releases_not_found = True
                payload = []
            else:
                errors.append(f"{slug}:{exc.reason}")
                matched_by_slug[slug] = 0
                continue
        except (UnicodeDecodeError, ValueError, RecursionError, TypeError) as exc:
            errors.append(f"{slug}:{type(exc).__name__}")
            matched_by_slug[slug] = 0
            continue

        if not isinstance(payload, list):
            errors.append(f"{slug}:invalid_schema")
            matched_by_slug[slug] = 0
            continue

        releases = [r for r in payload if isinstance(r, Mapping) and not r.get("draft") and not r.get("prerelease")]
        if not releases:
            fallback_items = _collect_commits_fallback(
                slug=slug,
                repo_slug=repo_slug,
                fetcher=active_fetcher,
                cutoff=cutoff,
                timeout=timeout,
                max_bytes=max_bytes,
            )
            items.extend(fallback_items)
            matched_by_slug[slug] = len(fallback_items)
            if releases_not_found and not fallback_items:
                matched_by_slug[slug] = 0
            continue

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
            is_exam_update = slug == "cncf-curriculum" or bool(_EXAM_RE.search(f"{ver} {body}"))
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

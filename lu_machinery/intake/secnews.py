"""Deterministic security news collector (The Hacker News RSS + Ubuntu USN RSS)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

from lu_machinery.control_plane import news_store
from lu_machinery.intake.http_safe import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT_S,
    HttpBytesFetcher,
    UnsafeFetchError,
    UnsafeXmlError,
    XmlNode,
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

THN_RSS_URL = "https://feeds.feedburner.com/TheHackersNews"
UBUNTU_USN_RSS_URL = "https://ubuntu.com/security/notices/rss.xml"

_CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,7}\b", re.IGNORECASE)
_USN_RE = re.compile(r"\bUSN-\d+-\d+\b", re.IGNORECASE)
_GHSA_RE = re.compile(r"\bGHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}\b", re.IGNORECASE)

_URGENT_SIGNAL_RE = re.compile(
    r"\b(?:zero-day|0-day|actively\s+exploited|in\s+the\s+wild|cisa\s+kev|"
    r"remote\s+code\s+execution|\brce\b|critical\s+flaw|account\s+takeover|"
    r"supply[- ]chain\s+attack|malicious\s+package)\b",
    re.IGNORECASE,
)

# Core OS/kernel/security packages matched when Ubuntu USN RSS runs without an explicit dpkg/inventory package list.
_CORE_USN_KEYWORD_RE = re.compile(
    r"\b(?:linux\s+kernel|openssh|systemd|glibc|libc6|openssl|sudo|bubblewrap|"
    r"fail2ban|apparmor|ufw|postgresql|sqlite3?|python3?|ca-certificates|curl|git|"
    r"gnupg2?|nginx|docker(?:\.io)?|containerd|runc)\b",
    re.IGNORECASE,
)

# Port of eggbot's security-news-watch stack filter.
# Each entry maps category -> (compiled regex, associated fleet_repos project tags).
STACK_FILTER_RULES: dict[str, tuple[re.Pattern[str], tuple[str, ...]]] = {
    "python_pypi": (
        re.compile(
            r"\b(?:python|pypi|pip|uv\b|setuptools|wheel|fastapi|starlette|pydantic|pyjwt|psycopg|pytest)\b",
            re.IGNORECASE,
        ),
        ("machinery", "public"),
    ),
    "npm_node": (
        re.compile(
            r"\b(?:npm|node\.?js|javascript|typescript|astro|starlight|react|vitest|playwright|vite|webpack)\b",
            re.IGNORECASE,
        ),
        ("machinery", "public", "kube-dojo"),
    ),
    "github_ci": (
        re.compile(
            r"\b(?:github\s+actions|ci/cd|ci\s+secrets?|workflow\s+injection|dependabot|actionlint|trufflehog|semgrep|codeql|trivy)\b",
            re.IGNORECASE,
        ),
        ("machinery", "fleet"),
    ),
    "github_account": (
        re.compile(
            r"\b(?:github\s+account|account\s+takeover|github\s+token|personal\s+access\s+token|oauth\s+app|repo(?:sitory)?\s+hijack)\b",
            re.IGNORECASE,
        ),
        ("fleet",),
    ),
    "ai_agents": (
        re.compile(
            r"\b(?:claude\s*code|codex|antigravity|cursor\s*(?:ide|agent)?|coding\s+agent|ai\s+agent|"
            r"model\s+context\s+protocol|\bmcp\b|openai\s+api|anthropic\s+api|gemini\s+api|xai|grok)\b",
            re.IGNORECASE,
        ),
        ("machinery", "fleet"),
    ),
    "llm_security": (
        re.compile(
            r"\b(?:prompt\s+injection|jailbreak|indirect\s+prompt|tool\s+poisoning|llm\s+(?:flaw|vuln|attack|exploit)|agentic\s+hijack)\b",
            re.IGNORECASE,
        ),
        ("machinery", "fleet"),
    ),
    "linux_os": (
        re.compile(
            r"\b(?:linux\s+kernel|ubuntu|openssh|systemd|openssl|glibc|sudo|bubblewrap|fail2ban|apparmor|ufw|usn-\d+-\d+)\b",
            re.IGNORECASE,
        ),
        ("infra-private", "fleet"),
    ),
    "docker_containers": (
        re.compile(
            r"\b(?:docker|containerd|runc|container\s+escape|oci\s+runtime)\b",
            re.IGNORECASE,
        ),
        ("infra-private", "kube-dojo"),
    ),
    "cloudflare": (
        re.compile(
            r"\b(?:cloudflare|cloudflare\s+pages|cloudflare\s+workers|cloudflare\s+tunnel)\b",
            re.IGNORECASE,
        ),
        ("public", "fleet"),
    ),
    "browsers": (
        re.compile(
            r"\b(?:chrome|chromium|firefox|safari|webkit|v8\s+engine|browser\s+zero-day)\b",
            re.IGNORECASE,
        ),
        ("fleet",),
    ),
    "macos": (
        re.compile(
            r"\b(?:macos|mac\s+os|darwin|homebrew|xcode|launchd)\b",
            re.IGNORECASE,
        ),
        ("fleet",),
    ),
    "databases": (
        re.compile(
            r"\b(?:postgres(?:ql)?|sqlite)\b",
            re.IGNORECASE,
        ),
        ("machinery", "infra-private"),
    ),
    "kubernetes_cncf": (
        re.compile(
            r"\b(?:kubernetes|\bk8s\b|cncf|kubelet|etcd|cilium|helm|istio|argo\s*cd|ingress-nginx|kubedojo)\b",
            re.IGNORECASE,
        ),
        ("kube-dojo",),
    ),
    "brokers_trading": (
        re.compile(
            r"\b(?:broker\s+api|trading\s+api|interactive\s+brokers|tradovate|alpaca\s+api|schwab\s+api|fix\s+protocol|algorithmic\s+trading)\b",
            re.IGNORECASE,
        ),
        ("mnq-orb",),
    ),
}


def match_stack_categories(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(matched_categories, projects)`` for untrusted article text."""
    categories: list[str] = []
    projects: list[str] = []
    for category, (pattern, cat_projects) in STACK_FILTER_RULES.items():
        if pattern.search(text):
            categories.append(category)
            for proj in cat_projects:
                if proj not in projects:
                    projects.append(proj)
    return tuple(categories), tuple(projects)


def _parse_feed_datetime(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (TypeError, ValueError, IndexError):
        pass
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _extract_advisory_ids(text: str) -> tuple[str, ...]:
    found: set[str] = set()
    for regex in (_USN_RE, _CVE_RE, _GHSA_RE):
        for match in regex.findall(text):
            found.add(match.upper())
    return tuple(sorted(found))


def _rss_entries(root: XmlNode) -> list[dict[str, str]]:
    """Extract normalized entries from RSS 2.0 or Atom XML nodes (untrusted data only)."""
    entries: list[dict[str, str]] = []
    rss_items = root.find_all("item")
    if rss_items:
        for item in rss_items:
            title = item.find_child("title")
            link = item.find_child("link")
            desc = item.find_child("description") or item.find_child("encoded")
            pub = item.find_child("pubDate") or item.find_child("date")
            entries.append(
                {
                    "title": title.text if title else "",
                    "link": link.text if link else "",
                    "description": desc.text if desc else "",
                    "published": pub.text if pub else "",
                }
            )
        return entries

    for entry in root.find_all("entry"):
        title = entry.find_child("title")
        link_node = entry.find_child("link")
        link_href = ""
        if link_node is not None:
            link_href = link_node.attrs.get("href") or link_node.text
        desc = entry.find_child("summary") or entry.find_child("content")
        pub = entry.find_child("updated") or entry.find_child("published")
        entries.append(
            {
                "title": title.text if title else "",
                "link": link_href,
                "description": desc.text if desc else "",
                "published": pub.text if pub else "",
            }
        )
    return entries


def _default_fetcher(url: str, headers: Mapping[str, str] | None, timeout: float, max_bytes: int) -> bytes:
    return fetch_https_bytes(url, headers=headers, timeout=timeout, max_bytes=max_bytes)


def _build_secnews_item(
    *,
    entry: Mapping[str, str],
    feed_slug: str,
    source_name: str,
    installed_packages: Collection[str],
    now: datetime,
    lookback_days: int,
) -> IntakeItem | None:
    raw_link = (entry.get("link") or "").strip()
    try:
        link = news_store.validate_http_url(raw_link, field="link")
    except ValueError:
        return None
    if not link.lower().startswith("https://"):
        return None

    published_at = _parse_feed_datetime(entry.get("published"))
    if published_at is not None and lookback_days > 0 and published_at < now - timedelta(days=lookback_days):
        return None

    plain_title = strip_html_text(entry.get("title") or "")
    plain_desc = strip_html_text(entry.get("description") or "")
    if not plain_title:
        return None

    combined = f"{plain_title} {plain_desc}"
    advisory_ids = _extract_advisory_ids(combined)
    categories, projects = match_stack_categories(combined)

    # For Ubuntu USN, NEVER blindly admit every USN-n-n / "Ubuntu" notice.
    # Match affected packages against supplied installed_packages (dpkg/inventory) when given,
    # or strictly against core kernel/OpenSSH/systemd/glibc/openssl/runtime keywords otherwise.
    matched_installed: list[str] = []
    if feed_slug == "usn":
        lower_text = combined.lower()
        normalized_installed = sorted({pkg.strip().lower() for pkg in installed_packages if pkg and pkg.strip()})
        if normalized_installed:
            for pkg_clean in normalized_installed:
                if re.search(rf"(?<![a-z0-9._+-]){re.escape(pkg_clean)}(?![a-z0-9._+-])", lower_text):
                    matched_installed.append(pkg_clean)
            if not matched_installed:
                return None
        elif not _CORE_USN_KEYWORD_RE.search(combined):
            return None
        if "linux_os" not in categories:
            categories = (*categories, "linux_os")
        if not projects:
            projects = ("infra-private", "fleet")
    elif not categories:
        return None

    if not projects:
        projects = ("fleet",)

    urgent = bool(_URGENT_SIGNAL_RE.search(combined)) or bool(matched_installed and "linux" in matched_installed)
    urgency = "urgent" if urgent else "daily"
    severity = "high" if urgent else "medium"

    if feed_slug == "usn":
        usn_ids = [aid for aid in advisory_ids if aid.startswith("USN-")]
        raw_key = f"usn:{usn_ids[0]}" if usn_ids else f"secnews:usn:{hashlib.sha256(link.encode('utf-8')).hexdigest()[:16]}"
    else:
        cves = [aid for aid in advisory_ids if aid.startswith("CVE-")]
        raw_key = (
            f"secnews:thn:{cves[0]}"
            if len(cves) == 1
            else f"secnews:thn:{hashlib.sha256(link.encode('utf-8')).hexdigest()[:16]}"
        )

    cat_prefix = f"[stack: {', '.join(categories)}] "
    if matched_installed:
        cat_prefix += f"[installed: {', '.join(sorted(set(matched_installed))[:5])}] "
    summary = safe_summary(f"{cat_prefix}{plain_desc or plain_title}")
    title = safe_title(plain_title)

    return IntakeItem(
        event_key=sanitize_event_key(raw_key, fallback_prefix="secnews"),
        title=title,
        link=link,
        source=source_name,
        topic="security",
        projects=projects,
        urgency=urgency,
        summary=summary,
        collector="secnews",
        published_at=published_at,
        matched_categories=categories,
        advisory_ids=advisory_ids,
        severity=severity,
        active_exposure=bool(matched_installed),
    )


def collect_secnews(
    *,
    fetcher: HttpBytesFetcher | None = None,
    thn_url: str = THN_RSS_URL,
    usn_url: str = UBUNTU_USN_RSS_URL,
    installed_packages: Sequence[str] = (),
    lookback_days: int = 7,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_bytes: int = DEFAULT_MAX_BYTES,
    now: datetime | None = None,
) -> CollectorResult:
    """Fetch and stack-filter The Hacker News RSS and Ubuntu USN RSS safely."""
    active_fetcher = fetcher or _default_fetcher
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    feeds = (
        ("thn", "thehackernews", thn_url),
        ("usn", "ubuntu-usn", usn_url),
    )
    items_by_key: dict[str, IntakeItem] = {}
    errors: list[str] = []
    feed_counts: dict[str, int] = {}

    for slug, source_name, url in feeds:
        try:
            raw = active_fetcher(url, {"Accept": "application/rss+xml, application/xml, text/xml"}, timeout, max_bytes)
            root = parse_xml_safe(raw, max_bytes=max_bytes)
        except (UnsafeFetchError, UnsafeXmlError) as exc:
            errors.append(f"{slug}:{exc.reason}")
            feed_counts[slug] = 0
            continue
        except Exception as exc:
            errors.append(f"{slug}:{type(exc).__name__}")
            feed_counts[slug] = 0
            continue

        matched = 0
        for entry in _rss_entries(root):
            item = _build_secnews_item(
                entry=entry,
                feed_slug=slug,
                source_name=source_name,
                installed_packages=installed_packages,
                now=current_now,
                lookback_days=lookback_days,
            )
            if item is None:
                continue
            matched += 1
            if item.event_key not in items_by_key:
                items_by_key[item.event_key] = item
        feed_counts[slug] = matched

    status: CollectorStatus = "ok" if not errors else ("degraded" if len(errors) < len(feeds) else "error")
    return CollectorResult(
        collector="secnews",
        status=status,
        items=tuple(items_by_key.values()),
        errors=tuple(errors),
        metadata={"feed_counts": feed_counts, "lookback_days": lookback_days},
    )

"""Turn intake news that changes what a site teaches into one tracked issue in that site's repository.

GitHub is the only record; a lock file lets one run write at a time. Every run looks at all collected items, not only the unseen ones, and an
issue body names the change (``Update key``) and each source item it covers. So a repeated run writes
nothing, and a failed write is repaired by the next run while the item is still in the feed.

Rules decide. An item from a watched curriculum source that they cannot decide is sent to the stream
coordinator as a message and files nothing. Feed text is untrusted: a title reaches an issue only inside
a code span, and a link only inside an autolink that it cannot close.
"""

from __future__ import annotations

import contextlib
import fcntl
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from lu_machinery.agent_identity import default_assignments_path
from lu_machinery.common import github_client
from lu_machinery.common.github_client import loads_strict_json
from lu_machinery.intake.kubedojo import (
    _DEPRECATION_RE,
    _EXAM_RE,
    _K8S_VERSION_RE,
    _PROGRAM_PAGES,
    ANNOUNCEMENT_FEEDS,
    KUBEDOJO_CNCF_FEEDS,
    KUBEDOJO_PROJECT_KEY,
)
from lu_machinery.intake.models import IntakeItem
from lu_machinery.intake.persist import default_state_dir, publish_fleet_message
from lu_machinery.orchestration import fleet_repos, issue_stream_audit
from lu_machinery.orchestration.integration_sweep import TRUSTED_ASSOCIATIONS
from lu_machinery.orchestration.postmerge_criteria import acceptance_items, item_assignment
from lu_machinery.orchestration.validate_fleet_taxonomy import load_validated_assignments
from lu_machinery.publish import github as publisher

_PAGE_SUFFIXES = frozenset({".md", ".mdx", ".yaml", ".yml"})
_LISTED_PAGES = 100  # not-a-parameter: keeps an issue body below GitHub's 65,536 characters
_CURRICULUM = "cncf-curriculum"

_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_DATE_RE = re.compile(
    rf"\b(?:(?P<m1>{'|'.join(_MONTHS)})\s+(?P<d1>\d{{1,2}}),?\s+(?P<y1>20\d\d)"
    rf"|(?P<d2>\d{{1,2}})\s+(?P<m2>{'|'.join(_MONTHS)})\s+(?P<y2>20\d\d))\b"
)
_NEW_EXAM_RE = re.compile(r"\bCertified\b[^()]{3,80}\(([A-Z][A-Za-z]{2,5})\)")
# Narrower than the collector's words: "new" alone also matches study tips.
_EXAM_CHANGE_RE = re.compile(
    r"\b(?:announc\w*|introduc\w*|launch\w*|updat\w*|chang\w*|revis\w*|refresh\w*|retir\w*|expir\w*|"
    r"transition\w*|replac\w*|requir\w*|mandatory|now available|moves?|v?1\.\d+)\b", re.I,
)
_K8S_MINOR_RE = re.compile(r"\bv?1\.(\d+)\b")
# Cyrillic only: in software news "NMT" is memory tracking or machine translation.
_LU_EXAM_RE = re.compile(r"\b(?:НМТ|ЗНО)\b")


@dataclass(frozen=True)
class Site:
    """Where one site keeps its pages, and who takes its cards."""

    repo: str  # key in fleet_repos.yaml
    stream: str  # key in issue_streams.yaml and in area_assignments.yaml
    milestone: str
    pages: tuple[str, ...]
    hub: str  # the page to change when no page names the subject yet
    pins: str | None = None


KUBEDOJO = Site(
    repo=KUBEDOJO_PROJECT_KEY,
    stream="kube-dojo",
    milestone="KubeDojo lane",
    pages=("src/content/docs", "docs/pins"),
    hub="src/content/docs/k8s/index.md",
    pins="docs/pins",
)
LEARN_UKRAINIAN = Site(
    repo="public",
    stream="practice",
    milestone="Practice Hub on word cards (after word cards)",
    pages=("site/src/content/docs",),
    hub="site/src/pages/practice.astro",
)


@dataclass(frozen=True)
class Subject:
    """One change on a site. Items with the same key belong to the same issue."""

    key: str
    name: str
    mentions: re.Pattern[str]
    proposal: str
    due: date | None = None


@dataclass
class _Group:
    site: Site
    subject: Subject
    items: list[IntakeItem] = field(default_factory=list)
    dues: dict[str, date] = field(default_factory=dict)  # event key -> date, for the items that have one

    def due(self, items: Sequence[IntakeItem]) -> date | None:
        return min((self.dues[item.event_key] for item in items if item.event_key in self.dues), default=None)


def _next_date(text: str, today: date) -> date | None:
    """Return the earliest date in the text that is still ahead."""
    ahead = []
    for match in _DATE_RE.finditer(text):
        month = _MONTHS.index(match["m1"] or match["m2"]) + 1
        try:
            found = date(int(match["y1"] or match["y2"]), month, int(match["d1"] or match["d2"]))
        except ValueError:
            continue
        if found >= today:
            ahead.append(found)
    return min(ahead, default=None)


def _kubernetes(minor: int) -> Subject:
    versions = rf"1\.(?:{minor - 1}|{minor})\b"
    return Subject(
        key=f"kubernetes-1.{minor}",
        name=f"Kubernetes 1.{minor}",
        mentions=re.compile(rf"\bv{versions}|\b(?:kubernetes|k8s|kindest/node:)[^\n]{{0,40}}\b{versions}", re.I),
        proposal=(
            f"Update the version pins and the release pages for 1.{minor}, then correct each listed page that "
            "teaches a changed default, a removed API or an older version as the newest. Exam pages keep the "
            "version that the exam uses."
        ),
    )


def _exam(names: Sequence[str], due: date | None) -> Subject:
    programme = "Kubestronaut" in names
    subject = "Kubestronaut" if programme else ", ".join(names)
    return Subject(
        key="kubestronaut" if programme else "exam-" + "-".join(names).lower(),
        name=f"{subject} requirements" if programme else f"{subject} exam",
        mentions=re.compile(rf"\b(?:{'|'.join(map(re.escape, [subject] if programme else names))})\b"),
        proposal=(
            "State the change and its date on each listed page that describes the old rule, link the source, "
            "and keep the English and Ukrainian pages in step."
        ),
        due=due,
    )


def _tool(slug: str, change: str) -> Subject:
    name = "Argo CD" if slug == "argocd" else slug
    pattern = r"argo[ -]?cd" if slug == "argocd" else re.escape(slug)
    return Subject(
        key=f"{slug}-{change}",
        name=f"{name} {change}",
        mentions=re.compile(rf"\b{pattern}\b", re.I),
        proposal=f"Check each listed page and pin against {name} {change} and correct what no longer holds.",
    )


def _exam_names(title: str) -> list[str]:
    found = {name.upper() for name in _EXAM_RE.findall(title)} | set(_NEW_EXAM_RE.findall(title))
    if "KUBESTRONAUT" in found:
        found = found - {"KUBESTRONAUT"} | {"Kubestronaut"}
    return sorted(found)


def match_item(item: IntakeItem, *, pinned: frozenset[str], today: date) -> tuple[Site, Subject | None] | None:
    """Match one item to a site and its change.

    ``None`` means the item changes no site. A site without a subject means the rules cannot decide.
    ``pinned`` holds the names of the tools that the KubeDojo repository pins.
    """
    if _LU_EXAM_RE.search(item.title):
        due = _next_date(f"{item.title} {item.summary}", today)
        return LEARN_UKRAINIAN, Subject(
            key="exam-nmt",
            name="НМТ/ЗНО exam",
            mentions=_LU_EXAM_RE,
            proposal="Correct each listed page that describes the old exam, and link the source.",
            due=due,
        )
    if item.collector != "kubedojo":
        return None
    slug = item.source.partition(":")[2]
    if slug in KUBEDOJO_CNCF_FEEDS and slug != _CURRICULUM:
        # Only a new minor version changes a lesson. Patch releases do not.
        release = re.fullmatch(r"(\d+)\.(\d+)\.0", item.event_key.rpartition(":")[2])
        if release is None:
            return None
        if slug == "kubernetes":
            return KUBEDOJO, _kubernetes(int(release[2]))
        return (KUBEDOJO, _tool(slug, f"{release[1]}.{release[2]}")) if slug in pinned else None

    due = _next_date(f"{item.title} {item.summary}", today)
    if slug in _PROGRAM_PAGES:
        # These pages keep a notice after its date has passed.
        return (KUBEDOJO, _exam(["Kubestronaut"], due)) if due else None
    if slug == _CURRICULUM:
        names = _exam_names(item.summary)
        return KUBEDOJO, _exam(names, due) if names and _K8S_MINOR_RE.search(item.summary) else None
    if slug not in ANNOUNCEMENT_FEEDS:
        return None
    names = _exam_names(item.title)
    if names and _EXAM_CHANGE_RE.search(item.title):
        return KUBEDOJO, _exam(names, due)
    if version := _K8S_VERSION_RE.search(item.title):
        return KUBEDOJO, _kubernetes(int(version[0].rpartition(".")[2]))
    if _DEPRECATION_RE.search(item.title):
        for tool in KUBEDOJO_CNCF_FEEDS:
            if tool not in {"kubernetes", _CURRICULUM} and _tool(tool, "").mentions.search(item.title):
                return KUBEDOJO, _tool(tool, "deprecation")
    return KUBEDOJO, None


def pinned_tools(checkout: Path | None) -> frozenset[str]:
    """Return the tools that have a pin file in the KubeDojo checkout."""
    if checkout is None or KUBEDOJO.pins is None:
        return frozenset()
    return frozenset(path.stem for path in (checkout / KUBEDOJO.pins).glob("*.yaml"))


def affected_pages(site: Site, subject: Subject, checkout: Path) -> list[str]:
    """List the pages that name the subject, hub pages first."""
    found = []
    for root in site.pages:
        for path in (checkout / root).rglob("*"):
            if (
                path.suffix in _PAGE_SUFFIXES
                and path.is_file()
                and subject.mentions.search(path.read_text(encoding="utf-8", errors="replace"))
            ):
                found.append(path.relative_to(checkout).as_posix())
    return sorted(found, key=lambda page: (Path(page).stem != "index", page))


def _source_marker(item: IntakeItem) -> str:
    return f"<!-- intake:{item.event_key} -->"


def _source_line(item: IntakeItem, seen: date) -> str:
    day = item.published_at.date() if item.published_at else seen
    title = item.title.replace("`", "'")
    link = item.link.replace("<", "%3C").replace(">", "%3E")
    return f"- {day.isoformat()}: `{title}` <{link}> {_source_marker(item)}"


def _key_line(subject: Subject) -> str:
    return f"Update key: `site-update:{subject.key}`"


def build_issue(
    site: Site, subject: Subject, items: Sequence[IntakeItem], pages: Sequence[str], *, due: date | None, today: date,
) -> tuple[str, str]:
    """Return the title and body of a new issue."""
    before = f" before {due.isoformat()}" if due else ""
    due_mark = f"; due: {due.isoformat()}" if due else ""
    listed = [f"- `{page}`" for page in pages[:_LISTED_PAGES]]
    if len(pages) > _LISTED_PAGES:
        more = len(pages) - _LISTED_PAGES
        listed.append(f"- and {more} more. Find them with this pattern: `{subject.mentions.pattern}`")
    count = f"{len(pages)} page(s) or pin file(s) name the subject. Each is a page to check, not a proven error."
    if not pages:
        count = "No page names the subject yet. Start from this page:"
        listed = [f"- `{site.hub}`"]
    sources = "\n".join(_source_line(item, today) for item in items)
    page_list = "\n".join(listed)
    body = f"""## Outcome
The pages agree with the news on {subject.name}{before}, so learners are not taught the old state.

## Evidence
{sources}

## Affected pages
{count}

{page_list}

## Proposed change
{subject.proposal}

## Acceptance criteria
- [ ] **AC-01** — every affected page is checked against the sources under Evidence, and this issue says which pages change.
- [ ] **AC-02** — the changed pages are live{due_mark}

{_key_line(subject)}

Filed by the daily news intake. Later news on the same change is added under Evidence. Keep the update key and the hidden source markers, because they prevent a second issue.
"""
    return f"{subject.name}: check and update the affected pages", body


def add_sources(body: str, items: Sequence[IntakeItem], *, due: date | None, today: date) -> str:
    """Add source lines after the last recorded one, or at the end of the body.

    A date that no criterion of the issue carries yet gets its own criterion. Nothing else changes.
    """
    lines = body.splitlines()
    last = max((i for i, line in enumerate(lines) if "<!-- intake:" in line), default=len(lines) - 1)
    lines[last + 1:last + 1] = [_source_line(item, today) for item in items]
    criteria = acceptance_items(body)
    if due and due.isoformat() not in {item_assignment(row["text"])[1] for row in criteria}:
        taken = {row["id"] for row in criteria}
        free = next(name for n in range(1, len(taken) + 2) if (name := f"AC-{n:02d}") not in taken)
        lines += ["", f"- [ ] **{free}** — the pages agree with the news sources added here; due: {due.isoformat()}"]
    return "\n".join(lines) + "\n"


def _slug(repo: str) -> str:
    return fleet_repos.resolve_active_fleet_repo(repo).active_github


def _coordinator(site: Site) -> str:
    """Any slot of the area reaches the coordinator that holds the stream."""
    slot: str = load_validated_assignments(default_assignments_path())["assignments"][site.stream]["slots"][0]
    return slot


def _read_api(path: str, *fields: str) -> Any:
    result = github_client.run(
        ["gh", "api", "-X", "GET", path, "-F", "per_page=100", *fields], capture_output=True, text=True, check=True,
    )
    return loads_strict_json(result.stdout)


def _find_issues(slug: str, subject: Subject) -> list[dict[str, Any]]:
    """Return trusted issues, open and closed, whose body carries the update key."""
    found = _read_api("search/issues", "-f", f'q=repo:{slug} is:issue in:body "site-update:{subject.key}"')
    # The search index lags, so an immediate second run also needs the newest issues.
    newest = _read_api(f"repos/{slug}/issues", "-f", "state=all")
    if not isinstance(found, dict) or found.get("incomplete_results") is not False or not isinstance(newest, list):
        raise ValueError("GitHub returned an incomplete or unexpected issue list")
    rows = {issue["number"]: issue for issue in (*found["items"], *newest) if "pull_request" not in issue}
    # Prefer the newest association and body when the search index lags.
    return [
        issue for issue in rows.values()
        if isinstance(association := issue.get("author_association"), str)
        and association in TRUSTED_ASSOCIATIONS
        and _key_line(subject) in (issue["body"] or "")
    ]


def _publish(verb: str, **fields: Any) -> str:
    result = publisher.publish(verb, capture_output=True, text=True, check=True, **fields)
    return str(result.stdout or "").strip()


def _node_id(slug: str, number: int) -> str:
    result = publisher.read("issue", repo=slug, number=number, capture_output=True, text=True, check=True)
    node: str = loads_strict_json(result.stdout)["node_id"]
    return node


def _link(slug: str, number: int, epic: int) -> None:
    _publish(
        "issue-link", repo=slug,
        parent_id=_node_id(_slug(fleet_repos.default_repo_key()), epic), child_id=_node_id(slug, number),
    )


def _create(site: Site, slug: str, title: str, body: str, epic: int) -> tuple[int, str]:
    # The publisher links an issue in the epic's own repository. It cannot name a parent in another
    # organization, so that issue is linked after it exists.
    native = site.repo == fleet_repos.default_repo_key()
    parent = {"parent": epic} if native else {}
    url = _publish("issue-create", repo=slug, title=title, body=body, milestone=site.milestone, **parent)
    number = int(url.rpartition("/")[2])
    if not native:
        _link(slug, number, epic)
    return number, url


def _file_group(
    group: _Group, checkout: Path, *, dry_run: bool, today: date, notify: Callable[..., Any],
) -> dict[str, Any]:
    site, subject = group.site, group.subject
    slug = _slug(site.repo)
    known = _find_issues(slug, subject)
    unrecorded = [item for item in group.items if not any(_source_marker(item) in issue["body"] for issue in known)]
    still_open = [issue for issue in known if issue["state"] == "open"]
    if known and not still_open:
        # The change was handled. Only a release or an exam change opens it again, not another article.
        unrecorded = [item for item in unrecorded if item.urgency == "urgent"]
    due = group.due(unrecorded)
    report: dict[str, Any] = {
        "repo": site.repo, "key": subject.key, "event_keys": [item.event_key for item in unrecorded],
        "due": due.isoformat() if due else None,
    }
    epic = issue_stream_audit.load_registry(audit_only=True)[site.stream][-1]
    if still_open:
        issue = max(still_open, key=lambda row: row["number"])
        number, url = issue["number"], issue["html_url"]
        report |= {"action": "updated" if unrecorded else "unchanged", "url": url}
        if dry_run:
            return report
        if unrecorded:
            body = add_sources(issue["body"], unrecorded, due=due, today=today)
            _publish("issue-edit", repo=slug, number=number, body=body)
        if not issue.get("parent_issue_url"):
            _link(slug, number, epic)
    elif unrecorded:
        pages = affected_pages(site, subject, checkout)
        title, body = build_issue(site, subject, unrecorded, pages, due=due, today=today)
        report |= {"action": "created", "pages": len(pages), "title": title}
        if dry_run:
            return report | {"body": body}
        number, url = _create(site, slug, title, body, epic)
        report["url"] = url
    else:
        return report | {"action": "unchanged"}
    # The same key and body every day: Fleet Comms delivers the message once.
    notify(
        f"News changes pages of your site. The card is {url}, with its sources, affected pages and any due date. "
        "Plan it in your stream.\n",
        f"site-update-{site.repo}-{number}",
        recipient=_coordinator(site),
    )
    return report


@contextlib.contextmanager
def _one_writer(state_dir: Path) -> Iterator[None]:
    """Make a second run wait, so that it reads the issues that the first one filed."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "site_updates.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def file_site_updates(
    items: Sequence[IntakeItem],
    *,
    checkouts: Mapping[str, Path],
    dry_run: bool = False,
    now: datetime | None = None,
    state_dir: Path | None = None,
    notify: Callable[..., Any] = publish_fleet_message,
) -> dict[str, Any]:
    """File or update one issue per change, and report what was done. One failure stops only its own change."""
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    groups: dict[tuple[str, str], _Group] = {}
    undecided: list[tuple[Site, IntakeItem]] = []
    pinned = pinned_tools(checkouts.get(KUBEDOJO.repo))
    for item in items:
        matched = match_item(item, pinned=pinned, today=today)
        if matched is None:
            continue
        site, subject = matched
        if subject is None:
            undecided.append((site, item))
            continue
        group = groups.setdefault((site.repo, subject.key), _Group(site, subject))
        group.items.append(item)
        if subject.due:
            group.dues[item.event_key] = subject.due

    report: dict[str, Any] = {"issues": [], "undecided": [item.event_key for _, item in undecided], "errors": []}
    try:
        with contextlib.nullcontext() if dry_run else _one_writer(state_dir or default_state_dir()):
            _file_all(list(groups.values()), undecided, report, checkouts, dry_run=dry_run, today=today, notify=notify)
    except OSError as exc:
        report["errors"].append(f"site_updates:lock:{type(exc).__name__}")
    return report


def _file_all(
    groups: Sequence[_Group], undecided: Sequence[tuple[Site, IntakeItem]], report: dict[str, Any],
    checkouts: Mapping[str, Path], *, dry_run: bool, today: date, notify: Callable[..., Any],
) -> None:
    failures = (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError)
    for group in groups:
        checkout = checkouts.get(group.site.repo)
        try:
            if checkout is None:
                raise FileNotFoundError(f"no checkout of {group.site.repo}")
            report["issues"].append(_file_group(group, checkout, dry_run=dry_run, today=today, notify=notify))
        except failures as exc:
            report["errors"].append(f"site_updates:{group.subject.key}:{type(exc).__name__}")
    for site, item in () if dry_run else undecided:
        try:
            notify(
                f"The daily news intake cannot decide if {item.link} changes your site. Read it, and propose a card "
                "to the CTO if it does.\n",
                f"site-update-undecided-{site.repo}-{item.event_key}",
                recipient=_coordinator(site),
            )
        except failures as exc:
            report["errors"].append(f"site_updates:{item.event_key}:{type(exc).__name__}")

"""Read-only planning inputs for the model statistics dashboard."""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import threading
import time
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException

from lu_machinery import github_rest_cache as github
from lu_machinery.common import json_depth
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher.checks import _ISSUE_REF, card_dependencies
from lu_machinery.guardrails.delegate_ownership import ClaimKind, PathClaim, claims_conflict, expand_claim
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos, resolve_active_fleet_repo

from . import subscriptions
from .config import MonitorProjects
from .delegate_router import active_snapshot
from .git_hygiene_router import confirmed_public_by_key, registry_public
from .monitor_context import MonitorContext
from .opsec_sanitize import sanitize_text
from .panel_values import mapping, number, timestamp
from .state_helpers import cache_get_stored, ctx_scoped_ttl_key, schedule_cache_refresh

SCHEMA_VERSION = "model-planning.v1"
# monitor_schedule.yaml explains each value.
_SCHEDULE: Mapping[str, Any] = load_config_data("monitor_schedule.yaml")
_ISSUES: Mapping[str, Any] = _SCHEDULE["issues"]
_METERS: Mapping[str, Any] = _SCHEDULE["meters"]
ISSUE_REFRESH_S = float(_ISSUES["refresh_s"])
ISSUE_STALE_S = float(_ISSUES["stale_after_s"])
WORKER_STALE_S = float(_SCHEDULE["workers"]["stale_after_s"])
METER_REFRESH_S = float(_METERS["refresh_s"])
METER_STALE_S = float(_METERS["stale_after_s"])
ISSUE_LIMIT: int = _ISSUES["max_open"]
FORGE_TIMEOUT_S = float(_ISSUES["timeout_s"])
CORE_SENDS_PER_HOUR: int = _ISSUES["core_sends_per_hour"]
MAX_TITLE_SEARCHES_PER_RUN: int = _ISSUES["title_searches_per_run"]
SEARCH_SENDS_PER_HOUR: int = _ISSUES["search_sends_per_hour"]
TITLE_MEMO_S = float(_ISSUES["title_memo_s"])
TITLE_MEMO_MAX: int = _ISSUES["title_memo_max"]
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
# A card's dependency line may open with its references, each with an optional parenthetical
# gloss, joined by a comma, a semicolon or "and"; free text after them describes them.
_LEADING_REF = re.compile(r"(?:[A-Za-z0-9][\w.-]*/[\w.-]+)?#[1-9][0-9]*(?![\w/#])(?:[ \t]*\([^()]*\))?", re.ASCII)
_REF_JOIN = re.compile(r"[ \t]*(?:[,;][ \t]*(?:and\b[ \t]*)?|and\b[ \t]*|or\b[ \t]*)", re.I)
_NO_DEPENDENCY = re.compile(r"none(?:[ \t]*[(.,;:]|[ \t]*$)", re.I)
_SCOPE = re.compile(r"^##[ \t]+In scope[ \t]*$(.*?)(?=^#{1,2}[ \t]|\Z)", re.M | re.S)
_SCOPE_ITEM = re.compile(r"^(?:(?:[-*+]|\d+[.)])\s+)?(?:\[[ xX]\]\s+)?(?:Paths:[ \t]*)?", re.I)
_SCOPE_SEPARATOR = re.compile(r"\s*(?:[,;]\s*(?:and\s+)?|\s+and\s+)\s*")
_SOURCE_LINE = re.compile(r":[1-9][0-9]*(?:-[1-9][0-9]*)?$")
_PATH = re.compile(r"(?:\./)?[\w.@+-][\w.@+*/?\[\]-]*")
_FILE_SUFFIX = re.compile(r"\.[A-Za-z][A-Za-z0-9_-]*$")
_PROSE_PATH = re.compile(r"`([^`\s]+)`|(?<![\w./`-])([\w.@+-][\w.@+*/?\[\]-]*/[\w.@+*/?\[\]-]*)")
# The scorecard publisher's pool labels (its ``_POOL_LABELS``) for each subscription pool id.
_SCORECARD_POOLS = {
    "claude-a": "claude:a", "claude-b": "claude:b", "codex-a": "codex:a", "codex-b": "codex:b",
    "agy": "agy:gemini", "agy-b": "agy:gemini:b", "agy-gemini-b": "agy:gemini:b",
    "agy-claude-gpt": "agy:claude_gpt", "agy-claude-gpt-b": "agy:claude_gpt:b",
    "grok-cursor": "grok",
}
_ALLOWANCE_POOLS = {"agy:gemini": "gemini", "agy:gemini:b": "gemini:b", "agy:claude_gpt": "agy_claude",
                    "agy:claude_gpt:b": "agy_claude:b"}
_METRICS = frozenset(f"lu_cto_pool_{field}" for field in (
    "left_percent", "reset_days", "burn_percent_per_hour", "required_burn_percent_per_hour",
))
_LEFT = "lu_cto_pool_left_percent"
_RESET = "lu_cto_pool_reset_days"
_BURN = "lu_cto_pool_burn_percent_per_hour"
# The burn that reaches the pool's effective target; the planning row reports it as the sustainable pace.
_SUSTAIN = "lu_cto_pool_required_burn_percent_per_hour"
_HEALTH = "lu_cto_source_ok"
_MTIME = "node_textfile_mtime_seconds"
_HISTORY_HOURS: int = _METERS["history_hours"]
_RESET_ROUNDING_S = 0.1 * 86400  # not-a-parameter: scorecard reset days have one decimal place
_WEEKLY_RESET_DAYS = 7  # not-a-parameter: a weekly meter resets within a week


def _meter_query() -> str:
    gauges = '{__name__=~"' + "|".join(sorted(_METRICS)) + '"}'
    history = '{__name__=~"' + "|".join(sorted({_LEFT, _RESET})) + '"}'
    health = _HEALTH + '{source="pools"}'
    mtime = _MTIME + '{file=~"(.*/)?lu_cto_scorecard[.]prom"}'
    previous = [f'label_replace({series} offset {_HISTORY_HOURS}h, "planning_sample", "previous", "job", ".*")'
                for series in (history, health, mtime)]
    return " or ".join([gauges, health, mtime, *previous])

type Ref = tuple[str, int]


@dataclass(frozen=True)
class Issue:
    title: str
    body: str
    created_at: str | None = None


@dataclass(frozen=True)
class IssueSnapshot:
    public: frozenset[str]
    aliases: Mapping[str, str]
    issues: Mapping[Ref, Issue]
    dependencies: Mapping[Ref, frozenset[Ref]]
    unresolved: frozenset[Ref]
    repositories_read: int
    # The registry key each collected active slug belongs to: public evidence is per (key, slug).
    key_by_slug: Mapping[str, str] = field(default_factory=dict)
    observed_at: str | None = None
    # What this collection sent to GitHub, by pool, and the title backlog it left (counts only).
    forge_reads: Mapping[str, int] = field(default_factory=dict)
    complete_repos: frozenset[str] = field(default_factory=frozenset)


class _HourlyBudget:
    """A rolling one-hour send ceiling shared by every collection in this process."""

    _window_s = timedelta(hours=1).total_seconds()  # not-a-parameter: convert the hourly unit to seconds

    def __init__(self, per_hour: int) -> None:
        self.per_hour = per_hour
        self._sent: deque[float] = deque()
        self._lock = threading.Lock()

    def admit(self) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._sent and now - self._sent[0] >= self._window_s:
                self._sent.popleft()
            if len(self._sent) >= self.per_hour:
                return False
            self._sent.append(now)
            return True

    def retry_at(self, needed: int) -> float:
        """Monotonic time when enough existing sends will have expired for the next collection."""
        with self._lock:
            missing = len(self._sent) + min(needed, self.per_hour) - self.per_hour
            return self._sent[missing - 1] + self._window_s if missing > 0 else 0.0


_CORE_BUDGET = _HourlyBudget(CORE_SENDS_PER_HOUR)
_SEARCH_BUDGET = _HourlyBudget(SEARCH_SENDS_PER_HOUR)
_TITLE_MEMO: OrderedDict[tuple[str, tuple[str, ...]], tuple[float, Ref | None]] = OrderedDict()
_TITLE_MEMO_LOCK = threading.Lock()


class _BudgetRefused(github.GitHubRestRateLimited):
    """This process's own hourly ceiling refused the send: handled exactly as GitHub's typed refusal."""

    def __init__(self) -> None:
        super().__init__(None, "planning_hourly_budget")


class _Budgeted(github.GitHubRestCache):
    """The shared REST cache, with every send admitted by one hourly budget and counted."""

    def __init__(self, budget: _HourlyBudget, counts: Counter[str], name: str) -> None:
        super().__init__()
        self._budget, self._counts, self._name = budget, counts, name

    def get_json(self, path: str, *, timeout: float) -> github.RestResult:
        if not self._budget.admit():
            self._counts[f"{self._name}_refused"] += 1
            raise _BudgetRefused()
        self._counts[self._name] += 1
        return github.shared_cache().get_json(path, timeout=timeout)


def _inventory(slug: str, cache: github.GitHubRestCache | None = None) -> tuple[dict[Ref, Issue], bool]:
    try:
        page = github.list_open_issues(slug, limit=ISSUE_LIMIT, timeout=FORGE_TIMEOUT_S, cache=cache)
    except (github.GitHubRestError, github.GitHubRestTimeout):
        return {}, False
    if page.stale:
        return {}, False
    found = {}
    complete = not page.truncated
    for row in page:
        value, title, body = row.get("number"), row.get("title"), row.get("body")
        if (type(value) is not int or not 0 < value < 10**16 or not isinstance(title, str)
                or row.get("state") != "OPEN" or (slug, value) in found):
            complete = False
            continue
        found[slug, value] = Issue(title, body if isinstance(body, str) else "", timestamp(row.get("createdAt")))
    return found, complete


def _leading_refs(line: str) -> list[str] | None:
    """The references a dependency line opens with, or None when it does not open with one.

    A joiner followed by anything but another reference (``#1, design approval``) and an
    alternative (``#1 or #2``) are conditions this reader cannot settle, so the line stays
    unresolved.
    """
    refs: list[str] = []
    rest = line
    while match := _LEADING_REF.match(rest):
        refs.append(match[0].split("(", 1)[0].strip())
        rest = rest[match.end():]
        if not (join := _REF_JOIN.match(rest)):
            return refs
        if join[0].strip().lower() == "or":
            return None
        rest = rest[join.end():]
    return None


def _dependency_entries(lines: list[str]) -> list[str]:
    """Card dependency lines as resolvable entries: ``None ...`` drops, leading references split out."""
    entries: list[str] = []
    for line in lines:
        if _NO_DEPENDENCY.match(line):
            continue
        refs = _leading_refs(line)
        entries.extend(refs if refs else [line])
    return entries


def _literal_ref(entry: str, repo: str) -> Ref | None:
    match = _ISSUE_REF.fullmatch(entry)
    if match is None or len(match[2]) > 16:
        return None
    return (match[1] or repo).lower(), int(match[2])


class _NoAnswer(Exception):
    """A search that settled nothing (error, timeout, stale or incomplete page): never remembered."""


def _searchable(title: str) -> bool:
    return title.isprintable() and 0 < len(title) <= 256


def _title_ref(title: str, repos: Sequence[str], aliases: Mapping[str, str], timeout: float,
               cache: github.GitHubRestCache | None = None) -> Ref | None:
    """The one registered issue with exactly this title, or None when there is none or several.

    A read that settles nothing raises :class:`_NoAnswer`; a rate refusal (GitHub's or this
    process's budget) propagates as :class:`github.GitHubRestRateLimited` so the caller stops.
    """
    # GitHub search supplies candidates. Only an exact title in a registered repository can resolve.
    if not _searchable(title) or not repos:
        return None
    terms = f'{json.dumps(title, ensure_ascii=False)} in:title is:issue'
    endpoint = "search/issues?" + urlencode({
        "q": " ".join([terms, *(f"repo:{repo}" for repo in repos)]),
        "per_page": 100,  # not-a-parameter: GitHub's largest page
    })
    try:
        result = (cache or github.shared_cache()).get_json(endpoint, timeout=timeout)
    except github.GitHubRestRateLimited:
        raise
    except (github.GitHubRestError, github.GitHubRestTimeout) as exc:
        raise _NoAnswer from exc
    page = mapping(result.body)
    items = page.get("items")
    if (result.stale or result.status == 404 or result.link_next or page.get("incomplete_results") is not False
            or not isinstance(items, list) or page.get("total_count") != len(items)):
        raise _NoAnswer
    found = set()
    for item in items:
        row = mapping(item)
        if row.get("title") != title or "pull_request" in row:
            continue
        url, issue = row.get("repository_url"), row.get("number")
        if (not isinstance(url, str) or not url.startswith("https://api.github.com/repos/")
                or type(issue) is not int or not 0 < issue < 10**16):
            return None
        repo = url.removeprefix("https://api.github.com/repos/")
        if not _SLUG.fullmatch(repo):
            return None
        repo = repo.lower()
        repo = aliases.get(repo, repo)
        if repo not in repos:
            return None
        found.add((repo, issue))
    return next(iter(found)) if len(found) == 1 else None


def _memo_get(key: tuple[str, tuple[str, ...]]) -> tuple[bool, Ref | None]:
    with _TITLE_MEMO_LOCK:
        entry = _TITLE_MEMO.get(key)
        if entry is None or time.monotonic() - entry[0] >= TITLE_MEMO_S:
            _TITLE_MEMO.pop(key, None)
            return False, None
        return True, entry[1]


def _memo_put(key: tuple[str, tuple[str, ...]], value: Ref | None) -> None:
    with _TITLE_MEMO_LOCK:
        _TITLE_MEMO[key] = (time.monotonic(), value)
        _TITLE_MEMO.move_to_end(key)
        while len(_TITLE_MEMO) > TITLE_MEMO_MAX:
            _TITLE_MEMO.popitem(last=False)


def _search_titles(titles: Sequence[str], slugs: Sequence[str], aliases: Mapping[str, str],
                   counts: Counter[str]) -> dict[str, Ref]:
    """Resolve titles from the memo, then search at most ``MAX_TITLE_SEARCHES_PER_RUN`` uncached ones.

    Searches run one at a time and stop at the first rate refusal; every title left is unresolved
    this run. ``counts`` records the uncached and unsearched backlog for the request budget report.
    """
    found: dict[str, Ref] = {}
    uncached: list[str] = []
    slugs_key = tuple(sorted(slugs))
    for title in titles:
        if not _searchable(title):
            continue
        known, ref = _memo_get((title, slugs_key))
        if not known:
            uncached.append(title)
        elif ref is not None:
            found[title] = ref
    counts["titles_uncached"] = len(uncached)
    cache = _Budgeted(_SEARCH_BUDGET, counts, "search")
    deadline = time.monotonic() + FORGE_TIMEOUT_S
    searched = 0
    for title in uncached[:MAX_TITLE_SEARCHES_PER_RUN]:
        left = min(5.0, deadline - time.monotonic())
        if left <= 0:
            break
        try:
            ref = _title_ref(title, slugs, aliases, left, cache)
        except github.GitHubRestRateLimited:
            counts["search_stopped"] = 1
            break
        except _NoAnswer:
            searched += 1
            continue
        searched += 1
        _memo_put((title, slugs_key), ref)
        if ref is not None:
            found[title] = ref
    counts["titles_unsearched"] = len(uncached) - searched
    return found


def _lookup_refs(
    entries: Mapping[Ref, list[str]], issues: Mapping[Ref, Issue], slugs: Sequence[str],
    aliases: Mapping[str, str], counts: Counter[str] | None = None,
) -> tuple[dict[Ref, set[Ref]], set[Ref]]:
    counts = Counter() if counts is None else counts
    by_title: dict[str, set[Ref]] = defaultdict(set)
    for issue_ref, card in issues.items():
        by_title[card.title].add(issue_ref)

    # Cards also use semicolons between exact titles on one dependency line.
    # Check the full title first before treating a semicolon as a separator.
    titles = sorted({part for lines in entries.values() for line in lines for part in
                     [line, *(piece.strip() for piece in line.split(";"))]
                     if part and part not in by_title and _ISSUE_REF.fullmatch(part) is None},
                    key=lambda title: (";" in title, title))
    # A refresh cannot turn arbitrary issue prose into unlimited forge reads.
    for title, found in _search_titles(titles, slugs, aliases, counts).items():
        by_title[title].add(found)

    def resolve(entry: str, repo: str) -> Ref | None:
        if ref := _literal_ref(entry, repo):
            return aliases.get(ref[0], ref[0]), ref[1]
        matches = by_title.get(entry, set())
        return next(iter(matches)) if len(matches) == 1 else None

    deps: dict[Ref, set[Ref]] = defaultdict(set)
    unresolved = set(issues) - entries.keys()
    for source, lines in entries.items():
        for line in lines:
            # An ambiguous exact title stays unresolved even if it contains a separator.
            parts = line.split(";") if line not in by_title else [line]
            for part in parts:
                resolved = resolve(part.strip().strip('`"\'').strip(), source[0])
                if resolved is None:
                    unresolved.add(source)
                else:
                    deps[source].add(resolved)

    absent: dict[str, set[int]] = defaultdict(set)
    for dests in deps.values():
        for repo, issue_number in dests - issues.keys():
            if repo in slugs:
                absent[repo].add(issue_number)
    closed: set[Ref] = set()
    deadline = time.monotonic() + FORGE_TIMEOUT_S
    core = _Budgeted(_CORE_BUDGET, counts, "core")
    for repo, values in sorted(absent.items()):
        states = github.issue_states(repo, sorted(values), timeout=deadline - time.monotonic(), cache=core)
        closed.update((repo, issue) for issue, state in states.items() if state == "closed")
    for source, dests in deps.items():
        if dests - closed - issues.keys():
            unresolved.add(source)
        dests.intersection_update(issues)
    return deps, unresolved


def collect_issues() -> IssueSnapshot | None:
    observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    try:
        repos = load_fleet_repos()
    except FleetRepoError:
        return None
    aliases: dict[str, str] = {}
    valid: dict[str, bool] = {}
    key_by_slug: dict[str, str] = {}
    for key, repo in repos.items():
        try:
            slug = resolve_active_fleet_repo(key, repos=repos).active_github
        except FleetRepoError:
            # Keep the repository in the coverage denominator without querying an inactive slug.
            if _SLUG.fullmatch(repo.github):
                aliases[key] = repo.github.lower()
            continue
        if _SLUG.fullmatch(slug):
            active = slug.lower()
            aliases[key] = active
            aliases.update({name.lower(): active for name in repo.slugs if _SLUG.fullmatch(name)})
            # Collection-time evidence is the registry's; serving adds the fresh GitHub confirmation.
            valid[active] = registry_public(repo)
            key_by_slug[active] = key
    counts: Counter[str] = Counter()
    core = _Budgeted(_CORE_BUDGET, counts, "core")
    with ThreadPoolExecutor(max_workers=_ISSUES["parallel_reads"]) as pool:
        inventories = list(pool.map(lambda slug: _inventory(slug, core), valid))
    issues = {ref: issue for rows, _ in inventories for ref, issue in rows.items()}
    entries = {ref: _dependency_entries(lines) for ref, issue in issues.items()
               if (lines := card_dependencies(issue.body)) is not None}
    deps, unresolved = _lookup_refs(entries, issues, sorted(valid), aliases, counts)
    return IssueSnapshot(
        frozenset(slug for slug, public in valid.items() if public),
        aliases,
        issues, {ref: frozenset(dests) for ref, dests in deps.items()}, frozenset(unresolved),
        sum(complete for _, complete in inventories),
        key_by_slug, observed_at, dict(counts),
        frozenset(slug for slug, (_, complete) in zip(valid, inventories, strict=True) if complete),
    )


def _registered_prefix(token: str, repositories: Collection[str]) -> tuple[str | None, str]:
    """Split a registered ``owner/name/`` prefix. A plain path stays in the issue's repository.

    The original two segments must match the ASCII slug grammar before case is folded.
    A character that becomes a slug letter only after case folding cannot select a repository.
    ``./`` is an explicit relative path and is not a repository prefix.
    """
    if token.startswith("./"):
        return None, token
    owner, slash, rest = token.partition("/")
    name, slash2, relative = rest.partition("/")
    if not slash or not slash2 or not relative or relative.startswith("/"):
        return None, token
    candidate = f"{owner}/{name}"
    if not _SLUG.fullmatch(candidate):
        return None, token
    slug = candidate.lower()
    if slug not in {repo.lower() for repo in repositories}:
        return None, token
    return slug, relative


def _relative_scope_rejected(token: str, repositories: Collection[str], *, prefixed: bool) -> bool:
    """The prose checks that used to run on the whole scope token, applied to the path we keep.

    A dotted first segment marks prose only on an unqualified path. Once a registered
    repository prefix is recognized, ``release.v2/file.py`` is a path in that repository.
    """
    if token.startswith("./"):
        return False
    root, separator, _ = token.partition("/")
    bare = token.removesuffix("/**").removesuffix("/")
    # A qualified remainder names a repository only when the original text matches the
    # ASCII slug grammar. Folding case first would hide a path a worker still holds.
    names_repository = (
        bare.isascii() and (not prefixed or _SLUG.fullmatch(bare) is not None) and bare.lower() in repositories
    )
    return bool(
        names_repository
        or (not prefixed and separator and "." in root.lstrip("."))
        or (not token.endswith(("/", "/**")) and not _FILE_SUFFIX.search(token))
    )


def _scope_claims(token: str, repositories: Collection[str]) -> list[tuple[str | None, PathClaim]] | None:
    """The claims one scope token names, or None when it is not a path this reader can compare."""
    token = _SOURCE_LINE.sub("", token)
    # A repeated slash is not a relative path. Normalizing it would keep the claim
    # in the issue's repository and hide a worker in the repository the slug names.
    if token.startswith("-") or token.endswith(".") or "//" in token or not _PATH.fullmatch(token):
        return None
    repo, path = _registered_prefix(token, repositories)
    # A parent segment is not a relative path we can reassign. Collapsing it would
    # hide the bad item and could mark the issue ready in another repository.
    if repo is not None and ".." in path.split("/"):
        return None
    if _relative_scope_rejected(path, repositories, prefixed=repo is not None):
        return None
    claims = expand_claim(path)
    if any(claim.kind == ClaimKind.UNKNOWN for claim in claims):
        return None
    return [(repo, claim) for claim in claims]


def _scope(body: str, repositories: Collection[str]) -> list[tuple[str | None, PathClaim]]:
    """Read explicit path lists. A prose or unreadable item makes the scope unknown.

    A path that starts with a registered ``owner/name/`` is that repository plus the
    remaining relative path. None means the issue's own repository.
    """
    section = _SCOPE.search(body)
    if section is None:
        return []
    paths: list[tuple[str | None, PathClaim]] = []
    for raw in section[1].splitlines():
        line = raw.strip()
        if not line or line.lower() == "paths:":
            continue
        for item in _SCOPE_SEPARATOR.split(_SCOPE_ITEM.sub("", line, count=1)):
            for wrapper in ("**", "`"):
                if len(item) > 2 * len(wrapper) and item.startswith(wrapper) and item.endswith(wrapper):
                    item = item[len(wrapper):-len(wrapper)]
            claims = _scope_claims(item, repositories)
            if claims is None:
                return []
            paths.extend(claims)
    return paths


def _named_scope(body: str, repositories: Collection[str]) -> list[tuple[str | None, PathClaim]]:
    """The paths a prose In scope section names: a floor of its scope, never all of it.

    A token counts when it is a path by the list reader's rules (a file or a ``dir/``), or
    when it is code-quoted and holds a slash, which prose uses for a directory. Other words
    are prose and are skipped.
    """
    section = _SCOPE.search(body)
    if section is None:
        return []
    paths: list[tuple[str | None, PathClaim]] = []
    for quoted, bare in _PROSE_PATH.findall(section[1]):
        token = quoted or bare.rstrip(".,;:)")
        if "/" not in token:
            continue
        claims = _scope_claims(token, repositories)
        if claims is None and quoted and not token.endswith("/"):
            claims = _scope_claims(token + "/", repositories)
        paths.extend(claims or [])
    return paths


def _workers(
    ctx: MonitorContext, aliases: Mapping[str, str], *, cache_only: bool = False,
) -> dict[str, list[PathClaim] | None] | None:
    """Live workers' claims by repository, or None when the observation is not current and complete.

    ``cache_only`` never waits on a dormant writer: it wakes it and reads the stored observation.
    """
    if cache_only:
        stored = active_snapshot(ctx).read_stored(wake=True)
        if stored is None:
            return None
        snapshot, age = stored
    else:
        try:
            snapshot, age = active_snapshot(ctx).read()
        except HTTPException:
            return None
    rows = snapshot.get("planning_claims")
    # A store read only in part lists only some workers: no claim list proves a path free.
    if age > WORKER_STALE_S or not isinstance(rows, list) or snapshot.get("live_by_repository") is None:
        return None
    known = set(aliases.values())
    claims: dict[str, list[PathClaim] | None] = {}
    for repo, paths in rows:
        if not isinstance(repo, str) or not repo.isascii():
            return None
        spelling = repo.lower()
        if (slug := aliases.get(spelling, spelling)) not in known:
            return None
        expanded = [claim for path in paths for claim in expand_claim(path)] if all(
            isinstance(path, str) for path in paths) else []
        if not expanded or any(claim.kind == ClaimKind.UNKNOWN for claim in expanded):
            claims[slug] = None
        elif (current := claims.setdefault(slug, [])) is not None:
            current.extend(expanded)
    return claims


def _ref_text(ref: Ref) -> str:
    return f"{ref[0]}#{ref[1]}"


def project_issues(
    snap: IssueSnapshot, workers: Mapping[str, list[PathClaim] | None] | None, *, stale: bool,
) -> dict[str, Any]:
    reverse: dict[Ref, set[Ref]] = defaultdict(set)
    for dependent_ref, blockers in snap.dependencies.items():
        for blocker in blockers:
            reverse[blocker].add(dependent_ref)
    ranking: list[tuple[int, int, Ref]] = []
    for blocker, direct in reverse.items():
        seen = {blocker}
        pending = list(direct)
        while pending:
            dependent = pending.pop()
            if dependent not in seen:
                seen.add(dependent)
                pending.extend(reverse.get(dependent, ()))
        if len(seen) > 1:
            ranking.append((len(seen) - 1, len(direct - {blocker}), blocker))

    blocked, ready, ready_now = [], [], []
    states: Counter[str] = Counter()
    repositories = {alias for alias in snap.aliases if _SLUG.fullmatch(alias)} | set(snap.aliases.values())
    for ref, issue in sorted(snap.issues.items()):
        if deps := snap.dependencies.get(ref):
            if ref[0] in snap.public:
                blocked.append({"ref": _ref_text(ref),
                                "blocked_by": [_ref_text(dep) for dep in sorted(deps) if dep[0] in snap.public],
                                "private_blockers": sum(dep[0] not in snap.public for dep in deps)})
            states["blocked"] += 1
        elif ref not in snap.unresolved:
            states["ready"] += 1
            scope = _scope(issue.body, repositories)
            # Paths named in prose are a floor: they can prove a conflict, never readiness.
            partial = not scope and bool(scope := _named_scope(issue.body, repositories))
            if not scope:
                path_status = "scope_unknown"
            elif workers is None or stale:
                path_status = "worker_scope_unknown"
            else:
                # A prefixed path is compared with the repository it names. Unknown claims
                # withhold ready; a proven overlap still reports the conflict.
                conflict = unknown = False
                for repo, path in scope:
                    live = workers.get(snap.aliases.get(repo, repo) if repo is not None else ref[0], [])
                    if live is None:
                        unknown = True
                    elif any(claims_conflict(path, worker) for worker in live):
                        conflict = True
                if conflict:
                    path_status = "path_conflicts"
                elif unknown:
                    path_status = "worker_scope_unknown"
                elif partial:
                    path_status = "scope_partial"
                else:
                    path_status = "ready_now"
            states[path_status] += 1
            if ref[0] in snap.public:
                ready.append({"ref": _ref_text(ref), "path_status": path_status})
                if path_status == "ready_now":
                    ready_now.append({"ref": _ref_text(ref)})
    total = len(set(snap.aliases.values()))
    status = "stale" if stale else "unknown" if not snap.issues and not snap.repositories_read else (
        "ok" if snap.repositories_read == total else "partial")
    return {
        "status": status, "workers": "unknown" if workers is None else "partial" if None in workers.values() else "ok",
        "coverage": {"repositories_read": snap.repositories_read, "repositories_total": total,
                     "open_issues": len(snap.issues), "dependency_unknown": len(snap.unresolved),
                     "private_open_issues": sum(repo not in snap.public for repo, _ in snap.issues), **states},
        # A private blocker is typed, never named: its repository and number stay out of the response.
        "blockers": [{"ref": _ref_text(ref) if ref[0] in snap.public else None, "private": ref[0] not in snap.public,
                      "direct": direct_count, "total": blocked_count,
                      "created_at": snap.issues[ref].created_at if ref[0] in snap.public and ref in snap.issues else None}
                     for blocked_count, direct_count, ref in sorted(ranking, key=lambda row: (-row[0], -row[1], row[2]))],
        "ready": ready, "ready_now": ready_now, "blocked": blocked,
    }


@dataclass(frozen=True)
class Meter:
    observed_at: datetime
    remaining_pct: float
    reset_at: datetime
    reported_burn: float | None
    sustainable: float | None


@dataclass(frozen=True)
class MeterSnapshot:
    current: Mapping[str, Meter]
    previous: Mapping[str, Meter]
    weekly: Mapping[str, Mapping[str, Any]]


def _prometheus() -> list[Any]:
    """Read the existing local scorecard series in one query."""
    try:
        port = int(os.environ.get("LU_PROMETHEUS_PORT", "9090"))
        if not 0 < port <= 65535:
            return []
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=float(_METERS["timeout_s"]))
        try:
            connection.request("GET", "/api/v1/query?" + urlencode({"query": _meter_query()}))
            response = connection.getresponse()
            body_limit: int = _METERS["max_bytes"]
            data = response.read(body_limit + 1) if response.status == 200 else b""
        finally:
            connection.close()
        if len(data) > body_limit:
            return []
        page = mapping(json_depth.loads(data, max_depth=20))
    except (OSError, ValueError, http.client.HTTPException):
        return []
    payload = mapping(page.get("data"))
    rows = payload.get("result")
    return rows if page.get("status") == "success" and payload.get("resultType") == "vector" and isinstance(rows, list) else []


def _meter_samples(rows: list[Any], *, previous: bool, now: datetime) -> dict[str, Meter]:
    expected = now - timedelta(hours=_HISTORY_HOURS if previous else 0)
    values: dict[tuple[str, str], float | None] = {}
    sources: set[tuple[str, str]] = set()
    for row in rows:
        series = mapping(row)
        labels = mapping(series.get("metric"))
        if (labels.get("planning_sample") == "previous") != previous:
            continue
        name, pool = labels.get("__name__"), labels.get("pool", "")
        if not isinstance(name, str) or not isinstance(pool, str):
            continue
        if name in _METRICS:
            if pool not in _SCORECARD_POOLS:
                continue
        elif name not in {_HEALTH, _MTIME} or pool:
            continue
        sources.add((str(labels.get("job", "")), str(labels.get("instance", ""))))
        sample = series.get("value")
        try:
            value = float(sample[1]) if isinstance(sample, list) and len(sample) == 2 and isinstance(sample[1], str) else math.nan
        except ValueError:
            value = math.nan
        key = name, pool
        values[key] = value if math.isfinite(value) and key not in values else None
    observed = values.get((_MTIME, ""))
    if (len(sources) != 1 or values.get((_HEALTH, "")) != 1 or observed is None
            or not 0 <= expected.timestamp() - observed <= METER_STALE_S):
        return {}
    observed_at = datetime.fromtimestamp(observed, UTC)
    meters = {}
    for label, pool in _SCORECARD_POOLS.items():
        if pool in meters:
            continue
        remaining, reset_days = values.get((_LEFT, label)), values.get((_RESET, label))
        burn, sustainable = values.get((_BURN, label)), values.get((_SUSTAIN, label))
        if remaining is None or not 0 <= remaining <= 100 or reset_days is None or not 0 < reset_days <= _WEEKLY_RESET_DAYS:
            continue
        # Only left and reset are compared across observations. The reported rates are optional:
        # a missing or invalid one is unknown and does not hide the measured burn.
        burn = None if previous or burn is None or not 0 <= burn <= 200 else burn
        sustainable = None if previous or sustainable is None or not 0 <= sustainable <= 200 else sustainable
        meters[pool] = Meter(observed_at, remaining, observed_at + timedelta(days=reset_days), burn, sustainable)
    return meters


def collect_meters() -> MeterSnapshot:
    now = datetime.now(UTC)
    rows = _prometheus()
    snapshot = subscriptions.subscriptions_snapshot(now=now)
    weekly = {subscriptions.POOL_IDS[row["account"]]: row["weekly"]
              for provider in snapshot["providers"] for row in provider["accounts"]
              if row["reading"]["status"] == "fresh" and row["weekly"]["status"] == "ok"}
    return MeterSnapshot(_meter_samples(rows, previous=False, now=now), _meter_samples(rows, previous=True, now=now),
                         weekly)


def _time(raw: object) -> datetime | None:
    stamp = timestamp(raw)
    return datetime.fromisoformat(stamp) if stamp is not None and len(stamp) > 10 else None


def forecast(snap: MeterSnapshot, rates: Mapping[str, Any], *, now: datetime) -> list[dict[str, Any]]:
    rows = []
    for pool in subscriptions.active_pool_ids().values():
        current, previous = snap.current.get(pool), snap.previous.get(pool)
        weekly = snap.weekly.get(pool, {})
        reset = _time(weekly.get("resets_at"))
        used = number(weekly.get("used_pct_exact"))
        remaining = 100 - used if used is not None and 0 <= used <= 100 else None
        burn = sustainable = reported_burn = unused = workers = None
        if (current is not None and current.reset_at > now
                and 0 <= (now - current.observed_at).total_seconds() <= METER_STALE_S
                and (reset is None or abs((reset - current.reset_at).total_seconds()) <= _RESET_ROUNDING_S)):
            reset = reset or current.reset_at
            remaining, sustainable, reported_burn = current.remaining_pct, current.sustainable, current.reported_burn
            # A changing reset or a rising meter makes the two observations incomparable.
            if (reset > now and previous is not None and previous.observed_at < current.observed_at
                    and previous.remaining_pct >= current.remaining_pct
                    and abs((previous.reset_at - current.reset_at).total_seconds()) <= _RESET_ROUNDING_S):
                elapsed = (current.observed_at - previous.observed_at).total_seconds() / 3600
                burn = (previous.remaining_pct - remaining) / elapsed
                hours_to_reset = (reset - current.observed_at).total_seconds() / 3600
                unused = max(0.0, remaining - burn * hours_to_reset)
        if reset is not None and reset <= now:
            reset = remaining = None
        allowance = mapping(rates.get(_ALLOWANCE_POOLS.get(pool, pool)))
        rate, samples = number(allowance.get("points_per_hour")), number(allowance.get("tasks"))
        if unused == 0:
            workers = 0
        elif unused is not None and reset is not None and rate is not None and rate > 0:
            estimate = unused / ((reset - now).total_seconds() / 3600) / rate
            if math.isfinite(estimate):
                workers = math.ceil(estimate)
        rows.append({
            "pool": pool, "remaining_pct": remaining, "reset_at": reset.isoformat() if reset else None,
            "burn_pct_per_hour": round(burn, 3) if burn is not None else None,
            "reported_burn_pct_per_hour": reported_burn,
            "sustainable_pct_per_hour": sustainable, "unused_pct": round(unused, 2) if unused is not None else None,
            "workers_needed": workers, "worker_samples": samples,
        })
    return rows


def _cached(
    ctx: MonitorContext, name: str, interval: float, collect: Callable[[], object], *, schedule: bool = True,
) -> tuple[object, float] | None:
    key = ctx_scoped_ttl_key(ctx, "planning", name, ctx.roots)
    stored = cache_get_stored(key)
    if schedule and (stored is None or stored[1] >= interval):
        schedule_cache_refresh(key, interval, collect)
    return stored


def warm_planning(ctx: MonitorContext) -> None:
    """The scheduled warmer's planning step: the same refresh rule a page read applies."""
    _cached(ctx, "issues", ISSUE_REFRESH_S, collect_issues)
    _cached(ctx, "meters", METER_REFRESH_S, collect_meters)


def _served_public(snap: IssueSnapshot, confirmed: frozenset[tuple[str, str]]) -> IssueSnapshot:
    """The snapshot with only the slugs GitHub confirms public now, for the key they were collected under."""
    return replace(snap, public=frozenset(
        slug for slug in snap.public if (key := snap.key_by_slug.get(slug)) is not None and (key, slug) in confirmed))


def stored_issues(ctx: MonitorContext) -> tuple[IssueSnapshot, float] | None:
    """The stored issue collection and its age, public as confirmed now; cache-only."""
    stored = _cached(ctx, "issues", ISSUE_REFRESH_S, collect_issues, schedule=False)
    if stored is None or not isinstance(stored[0], IssueSnapshot):
        return None
    return _served_public(stored[0], confirmed_public_by_key(ctx)), stored[1]


def blocked_among(snap: IssueSnapshot, slug: str, numbers: Collection[int]) -> tuple[int, int]:
    """Of a repository's open issues: how many are blocked, and how many have no settled dependency answer.

    An issue this collection did not list as open is unsettled too: nothing is known about it here.
    """
    refs = {(slug.lower(), value) for value in numbers}
    return (sum(1 for ref in refs if snap.dependencies.get(ref)),
            sum(1 for ref in refs if ref in snap.unresolved or ref not in snap.issues))


def stored_payload(
    ctx: MonitorContext, rates: Mapping[str, Any], *, cache_only: bool = False, monitor: MonitorProjects | None = None,
) -> dict[str, Any]:
    """The planning payload from stored collections; ``cache_only`` schedules nothing and never waits."""
    stored_issues = _cached(ctx, "issues", ISSUE_REFRESH_S, collect_issues, schedule=not cache_only)
    stored_meters = _cached(ctx, "meters", METER_REFRESH_S, collect_meters, schedule=not cache_only)
    issues: dict[str, Any] = {"status": "pending" if stored_issues is None else "unknown"}
    if stored_issues is not None and isinstance(snap := stored_issues[0], IssueSnapshot):
        age = stored_issues[1]
        stale = age > ISSUE_STALE_S
        snap = _served_public(snap, confirmed_public_by_key(ctx))
        if monitor is not None:
            snap = replace(snap, public=snap.public - monitor.hidden_slugs)
        issues = project_issues(
            snap, _workers(ctx, snap.aliases, cache_only=cache_only) if not stale else None, stale=stale)
        if monitor is not None:
            for group in ("blocked", "ready", "ready_now", "blockers"):
                for row in issues[group]:
                    if row["ref"] is not None:
                        slug, _, raw_num = row["ref"].partition("#")
                        if key := monitor.public_key(snap.key_by_slug.get(slug, ""), slug, "planning"):
                            row["project_key"] = key
                        if group != "blocked" and raw_num.isascii() and raw_num.isdigit():
                            issue = snap.issues.get((slug, int(raw_num)))
                            if issue is not None and slug in snap.public:
                                row["title"] = sanitize_text(issue.title)
            issues["covered_project_keys"] = sorted({
                key for slug in snap.public
                if (key := monitor.public_key(snap.key_by_slug.get(slug, ""), slug, "planning"))
            }) if issues["status"] == "ok" else []
            issues["repository_coverage"] = {
                slug: {
                    "open_issues": sum(1 for r, _ in snap.issues if r == slug),
                    "dependency_unknown": sum(1 for r, _ in snap.unresolved if r == slug),
                    "complete": (not stale) and (
                        (slug in snap.complete_repos) if snap.complete_repos else (issues["status"] == "ok")
                    ),
                    **({"project_key": key}
                       if (key := monitor.public_key(snap.key_by_slug.get(slug, ""), slug, "planning")) else {}),
                }
                for slug in sorted(snap.public)
            }
        issues["age_s"] = round(age, 2)
        issues["observed_at"] = snap.observed_at
        issues["forge_reads"] = dict(snap.forge_reads)
    meters = MeterSnapshot({}, {}, {})
    if stored_meters is not None and stored_meters[1] <= METER_STALE_S and isinstance(stored_meters[0], MeterSnapshot):
        meters = stored_meters[0]
    result = {"schema_version": SCHEMA_VERSION, "issues": issues,
              "capacity": forecast(meters, rates, now=datetime.now(UTC))}
    if monitor is not None:
        result["monitor"] = monitor.catalog()
    return result

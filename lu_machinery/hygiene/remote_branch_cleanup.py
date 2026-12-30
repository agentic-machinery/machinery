"""Fail-closed public GitHub branch cleanup; metadata races use Git's restore path."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from itertools import batched
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from lu_machinery.common import github_client, json_depth


def _machinery_top() -> str:
    # Name the package from the unresolved file location, never from __package__
    # (design-v1 amendment 1): a copy loaded without a package must name the same tree.
    return Path(os.path.abspath(__file__)).parents[1].name


def _mod(*parts: str) -> str:
    return ".".join((_machinery_top(), *parts))


KEEP_PATH = ".github/branch-cleanup-keep.txt"
API = "https://api.github.com"
MIN_AGE = timedelta(hours=48)
PROTECTED_PREFIXES = ("salvage/", "claude/cto-opus56-seat")
MERGE_QUEUE_PREFIX = "gh-readonly-queue/"


class Unknown(ValueError):
    """Evidence is unavailable or invalid; deletion is forbidden."""


class BudgetReached(Unknown):
    """No more reads fit before the shared client's reserve."""


class NotFound(Unknown):
    """GitHub returned HTTP 404 for the requested endpoint."""


class BranchNotFound(NotFound):
    """A listed candidate branch returned HTTP 404 when read."""


def git(*args: str) -> str:
    """Run argument arrays, without disclosing potentially sensitive diagnostics."""
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unknown("git unavailable or timed out; outcome unknown") from exc
    if result.returncode:
        raise Unknown("git refused operation")
    return result.stdout


def branch_name(value: object) -> str:
    if not isinstance(value, str) or not value or any(unicodedata.category(c).startswith("C") for c in value):
        raise Unknown("invalid branch name")
    git("check-ref-format", f"refs/heads/{value}")
    return value


def sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise Unknown("invalid commit SHA")
    return value


def repository(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", value):
        raise Unknown("invalid repository identity")
    if value.split("/")[1] in {".", ".."}:
        raise Unknown("invalid repository identity")
    return value


def utc_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise Unknown("invalid UTC committer timestamp")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise Unknown("invalid UTC committer timestamp") from exc


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Unknown("API redirect refused")


class GitHub:
    def __init__(self, repo: str, token: str):
        self.repo = repository(repo)
        self.repository_id: int | None = None
        self.token = token
        self.opener = build_opener(NoRedirect())
        # Bound the entire run even without rate headers. Never spend the landing reserve.
        self.remaining = 500

    def get(self, endpoint: str = "", *, graphql: dict | None = None) -> tuple[object, str]:
        """Read a repository endpoint or send a query to the fixed GraphQL endpoint."""
        url = f"{API}/repos/{self.repo}" + (f"/{endpoint}" if endpoint else "")
        if graphql is not None:
            url = f"{API}/graphql"
        if self.remaining <= 0:
            raise BudgetReached("budget exhausted during discovery")
        self.remaining -= 1
        request = Request(
            url,
            data=json.dumps(graphql).encode() if graphql is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Cache-Control": "no-cache",
                **({"Content-Type": "application/json"} if graphql is not None else {}),
            },
        )
        try:
            with github_client.http_open(request, opener=self.opener.open, timeout=30) as response:
                if response.status != 200:
                    raise Unknown("API status unknown")
                if graphql is not None:
                    return github_client.parse_graphql_envelope(response.read()), ""
                remaining = response.headers.get("x-ratelimit-remaining")
                if remaining is not None:
                    if not re.fullmatch(r"[0-9]+", remaining):
                        raise Unknown("invalid remaining budget")
                    self.remaining = min(self.remaining, int(remaining) - github_client.LANDING_RESERVE)
                return json_depth.load(response, max_depth=512), response.headers.get("link", "")
        except HTTPError as exc:
            if exc.code == 404:
                raise NotFound("API unavailable or malformed") from exc
            raise Unknown("API unavailable or malformed") from exc
        except (URLError, OSError, ValueError, HTTPException, github_client.GitHubRateLimited) as exc:
            raise Unknown("API unavailable or malformed") from exc

    def batch(self, names: tuple[str, ...], cursors: dict[str, str] | None) -> dict:
        """Read exact refs and optionally one page of closed PRs per name."""
        owner, repo = self.repo.split("/")
        variables = {"owner": owner, "repo": repo}
        definitions = ["$owner:String!", "$repo:String!"]
        fields = []
        aliases = {"databaseId", "nameWithOwner"}
        for i, name in enumerate(names):
            variables[f"ref{i}"] = f"refs/heads/{name}"
            definitions.append(f"$ref{i}:String!")
            aliases.add(f"r{i}")
            fields.append(
                f"r{i}:ref(qualifiedName:$ref{i}) {{name prefix branchProtectionRule {{id}} rules(first:1) {{totalCount}} "
                "target {oid ... on Commit {committedDate}}}"
            )
            if cursors is not None:
                definitions.extend([f"$head{i}:String!", f"$after{i}:String"])
                variables[f"head{i}"] = name
                if name in cursors:
                    variables[f"after{i}"] = cursors[name]
                aliases.add(f"p{i}")
                fields.append(
                    f"p{i}:pullRequests(headRefName:$head{i},states:[CLOSED,MERGED],first:100,after:$after{i})"
                    " {totalCount pageInfo {hasNextPage endCursor} nodes {number state headRefName headRefOid"
                    " headRepository {nameWithOwner}}}"
                )
        return self._query(definitions, variables, fields, aliases)

    def open_pr_page(self, after: str | None) -> dict:
        owner, repo = self.repo.split("/")
        connection = (
            "pullRequests(states:OPEN,orderBy:{field:CREATED_AT,direction:ASC},first:100,after:$after)"
            " {totalCount pageInfo {hasNextPage endCursor} nodes {number state headRefName headRefOid"
            " headRepository {nameWithOwner} baseRefName baseRepository {nameWithOwner}}}"
        )
        result = self._query(
            ["$owner:String!", "$repo:String!", "$after:String"],
            {"owner": owner, "repo": repo, "after": after},
            [connection],
            {"databaseId", "nameWithOwner", "pullRequests"},
        )
        page = result["pullRequests"]
        if not isinstance(page, dict):
            raise Unknown("malformed open PR page")
        return page

    def _query(self, definitions: list[str], variables: dict, fields: list[str], aliases: set[str]) -> dict:
        query = (
            f"query({','.join(definitions)})"
            " {repository(owner:$owner,name:$repo) {databaseId nameWithOwner " + " ".join(fields) + "}}"
        )
        result, _ = self.get(graphql={"query": query, "variables": variables})
        data = result["data"].get("repository") if isinstance(result, dict) else None
        if (
            not isinstance(data, dict)
            or set(data) != aliases
            or type(data["databaseId"]) is not int
            or data["databaseId"] != self.repository_id
            or repository(data["nameWithOwner"]).lower() != self.repo.lower()
        ):
            raise Unknown("incomplete or inconsistent branch batch")
        return data

    def ls_remote(self) -> str:
        # Protocol v0 advertises the refs in one HTTP response. GraphQL refs uses offset cursors.
        if self.remaining <= 0:
            raise BudgetReached("budget exhausted during discovery")
        self.remaining -= 1
        return git("-c", "protocol.version=0", "ls-remote", "--heads", "--refs", f"https://github.com/{self.repo}.git")

    def iter_pages(self, endpoint: str) -> Iterator[list[dict]]:
        """Yield each validated page; a full final page also requires an empty sentinel page."""
        for page in range(1, 10001):
            separator = "&" if "?" in endpoint else "?"
            path = f"{endpoint}{separator}per_page=100&page={page}"
            data, link = self.get(path)
            if not isinstance(data, list) or len(data) > 100 or any(not isinstance(x, dict) for x in data):
                raise Unknown("malformed pagination")
            relations = {}
            if link:
                for part in link.split(","):
                    match = re.fullmatch(r'\s*<([^<>]+)>; rel="(next|last|first|prev)"\s*', part)
                    if not match or match[2] in relations:
                        raise Unknown("malformed pagination link")
                    url, relation = match.groups()
                    try:
                        parsed = urlsplit(url)
                        expected = urlsplit(f"{API}/repos/{self.repo}/{endpoint}")
                        paths = {expected.path}
                        if self.repository_id is not None:
                            paths.add(f"/repositories/{self.repository_id}/{urlsplit(endpoint).path}")
                        query = parse_qs(parsed.query, keep_blank_values=True)
                        expected_query = parse_qs(expected.query)
                        page_value = query.pop("page", [])
                        page_number = (
                            int(page_value[0])
                            if len(page_value) == 1 and page_value[0].isascii() and page_value[0].isdigit()
                            else 0
                        )
                    except ValueError as exc:
                        raise Unknown("malformed pagination link") from exc
                    if (
                        parsed.scheme != expected.scheme
                        or parsed.netloc != expected.netloc
                        or parsed.path not in paths
                        or parsed.fragment
                        or query != {**expected_query, "per_page": ["100"]}
                        or page_number < 1
                    ):
                        raise Unknown("untrusted pagination link")
                    relations[relation] = page_number
                if "next" in relations and relations["next"] != page + 1:
                    raise Unknown("incomplete pagination")
                if relations.get("last", page) > page and "next" not in relations:
                    raise Unknown("incomplete pagination")
            yield data
            if "next" not in relations and len(data) < 100:
                return
            if not data:
                raise Unknown("incomplete pagination")
        raise Unknown("pagination limit reached")

    def pages(self, endpoint: str) -> list[dict]:
        """Validate every Link; a full final page also requires an empty sentinel page."""
        items = []
        for page_items in self.iter_pages(endpoint):
            items.extend(page_items)
        return items

    def object(self, endpoint: str) -> dict:
        data, _ = self.get(endpoint)
        if not isinstance(data, dict):
            raise Unknown("malformed API object")
        return data


@dataclass(frozen=True)
class Candidate:
    name: str
    sha: str
    committed: datetime
    protected: bool


@dataclass(frozen=True)
class Evidence:
    default: str
    revision: str
    keep_blob: str
    keep: frozenset[str]
    protected: frozenset[str]
    prs: frozenset[tuple[int, str, str, str, str]]
    private: bool = False


def branch_record(data: dict) -> tuple[str, str, bool]:
    name = branch_name(data.get("name"))
    commit = data.get("commit")
    if not isinstance(commit, dict) or type(data.get("protected")) is not bool:
        raise Unknown("unknown branch protection or commit")
    return name, sha(commit.get("sha")), data["protected"]


def _read_branches(api: GitHub) -> dict[str, str]:
    """Take one ref advertisement. Protection comes from the exact ref batch and final REST read."""
    heads = {}
    for line in api.ls_remote().splitlines():
        oid, sep, ref = line.partition("\t")
        if not sep or not ref.startswith("refs/heads/"):
            raise Unknown("malformed branch inventory")
        name = branch_name(ref.removeprefix("refs/heads/"))
        if name in heads:
            raise Unknown("inconsistent branch inventory")
        heads[name] = sha(oid)
    return heads


def _read_open_prs(api: GitHub) -> frozenset[tuple[int, str, str, str, str]]:
    """Page by creation cursor, rejecting incomplete evidence before authorizing any deletion."""
    prs = set()
    numbers = set()
    cursors: set[str] = set()
    after = None
    total = None
    while True:
        page = api.open_pr_page(after)
        if total is None and isinstance(page, dict):
            total = page.get("totalCount")
        nodes = _pr_nodes(page, total)
        for pr in nodes:
            number = pr.get("number")
            if (
                pr.get("state") != "OPEN"
                or type(number) is not int
                or number <= 0
                or number in numbers
            ):
                raise Unknown("malformed open PR")
            numbers.add(number)
            head, base = pr.get("headRepository"), pr.get("baseRepository")
            if not isinstance(head, dict) or not isinstance(base, dict):
                raise Unknown("unknown PR repository")
            if repository(base.get("nameWithOwner")).lower() != api.repo.lower():
                raise Unknown("PR base repository mismatch")
            prs.add(
                (
                    number,
                    repository(head.get("nameWithOwner")).lower(),
                    branch_name(pr.get("headRefName")),
                    sha(pr.get("headRefOid")),
                    branch_name(pr.get("baseRefName")),
                )
            )
        after = _next_pr_cursor(page, len(numbers), cursors)
        if after is None:
            return frozenset(prs)


def read_evidence(api: GitHub, *, allow_private: bool = False) -> tuple[Evidence, dict[str, str]]:
    repo = api.object("")
    private = repo.get("private")
    if repository(repo.get("full_name")).lower() != api.repo.lower() or type(private) is not bool:
        raise Unknown("repository identity/public state mismatch")
    if private and not allow_private:
        raise Unknown("repository identity/public state mismatch")
    repo_id = repo.get("id")
    if type(repo_id) is not int or repo_id <= 0 or api.repository_id not in {None, repo_id}:
        raise Unknown("repository ID unknown or changed")
    api.repository_id = repo_id
    default = branch_name(repo.get("default_branch"))
    name, revision, protected = branch_record(api.object(f"branches/{quote(default, safe='')}"))
    if name != default:
        raise Unknown("default branch mismatch")
    content = api.object(f"contents/{KEEP_PATH}?ref={revision}")
    if content.get("type") != "file" or content.get("encoding") != "base64" or content.get("path") != KEEP_PATH:
        raise Unknown("unknown keep file")
    try:
        raw = base64.b64decode("".join(content["content"].split()), validate=True)
        text = raw.decode("utf-8")
    except (KeyError, AttributeError, ValueError, UnicodeError, binascii.Error) as exc:
        raise Unknown("malformed keep file") from exc
    blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    if sha(content.get("sha")) != blob:
        raise Unknown("keep blob mismatch")
    keep = frozenset(branch_name(line) for line in text.splitlines() if line and not line.startswith("#"))
    branches = _read_branches(api)
    if branches.get(default) != revision:
        raise Unknown("inconsistent branch inventory")
    prs = _read_open_prs(api)
    return Evidence(
        default,
        revision,
        blob,
        keep,
        frozenset({default}) if protected else frozenset(),
        prs,
        private,
    ), branches


def read_candidate(api: GitHub, name: str) -> Candidate:
    try:
        data = api.object(f"branches/{quote(name, safe='')}")
    except NotFound as exc:
        raise BranchNotFound("branch gone") from exc
    actual, head, protected = branch_record(data)
    if actual != name:
        raise Unknown("candidate name mismatch")
    commit = api.object(f"git/commits/{head}")
    committer = commit.get("committer")
    if sha(commit.get("sha")) != head or not isinstance(committer, dict):
        raise Unknown("candidate commit mismatch")
    return Candidate(name, head, utc_timestamp(committer.get("date")), protected)


def has_matching_closed_pr(api: GitHub, candidate: Candidate) -> bool:
    """Return True only when a closed PR in this repository matches the branch name and exact head SHA."""
    owner = api.repo.split("/", 1)[0]
    head_filter = quote(f"{owner}:{candidate.name}", safe="")
    normalized_repo = api.repo.lower()
    for pr in api.pages(f"pulls?state=closed&head={head_filter}"):
        head, base = pr.get("head"), pr.get("base")
        number = pr.get("number")
        if (
            pr.get("state") != "closed"
            or type(number) is not int
            or number <= 0
            or not isinstance(head, dict)
            or not isinstance(base, dict)
        ):
            raise Unknown("malformed closed PR")
        head_repo, base_repo = head.get("repo"), base.get("repo")
        if not isinstance(base_repo, dict):
            raise Unknown("unknown PR repository")
        if repository(base_repo.get("full_name")).lower() != normalized_repo:
            raise Unknown("PR base repository mismatch")
        if head_repo is None:
            continue
        if not isinstance(head_repo, dict):
            raise Unknown("unknown PR repository")
        if (
            repository(head_repo.get("full_name")).lower() == normalized_repo
            and branch_name(head.get("ref")) == candidate.name
            and sha(head.get("sha")) == candidate.sha
        ):
            return True
    return False


def _excluded(evidence: Evidence, repo: str) -> frozenset[str]:
    normalized_repo = repository(repo).lower()
    excluded = {"main", evidence.default} | evidence.keep | evidence.protected
    excluded |= {ref for _, owner, ref, _, _ in evidence.prs if owner == normalized_repo}
    excluded |= {base for _, _, _, _, base in evidence.prs}
    return frozenset(excluded)


def eligible(candidate: Candidate, evidence: Evidence, repo: str, now: datetime) -> bool:
    if now.tzinfo != UTC:
        raise Unknown("clock must be UTC")
    return (
        candidate.name not in _excluded(evidence, repo)
        and not candidate.name.startswith(MERGE_QUEUE_PREFIX)
        and not candidate.name.startswith(PROTECTED_PREFIXES)
        and not candidate.protected
        and timedelta(0) <= now - candidate.committed
        and now - candidate.committed >= MIN_AGE
    )


def _batch_candidate(ref: object, name: str) -> Candidate | None:
    if ref is None:  # Explicit null from repository.ref, never an omitted alias or a GraphQL error.
        return None
    target = ref.get("target") if isinstance(ref, dict) else None
    if (
        not isinstance(ref, dict)
        or ref.get("prefix") != "refs/heads/"
        or ref.get("name") != name
        or not isinstance(target, dict)
    ):
        raise Unknown("inconsistent branch batch")
    # Classic branch protection and active rulesets both veto deletion. Missing fields are unknown.
    rules = ref.get("rules")
    protected = (
        "branchProtectionRule" not in ref
        or ref["branchProtectionRule"] is not None
        or not isinstance(rules, dict)
        or type(rules.get("totalCount")) is not int
        or rules["totalCount"] != 0
    )
    return Candidate(name, sha(target.get("oid")), utc_timestamp(target.get("committedDate")), protected)


def _pr_nodes(page: object, total: object) -> list[dict]:
    if not isinstance(page, dict) or type(page.get("totalCount")) is not int or page["totalCount"] != total:
        raise Unknown("inconsistent PR count")
    nodes, info = page.get("nodes"), page.get("pageInfo")
    if not isinstance(nodes, list) or len(nodes) > 100 or not isinstance(info, dict):
        raise Unknown("malformed PR page")
    if any(not isinstance(node, dict) for node in nodes):
        raise Unknown("malformed PR page")
    return nodes


def _next_pr_cursor(page: dict, count: int, cursors: set[str]) -> str | None:
    info = page["pageInfo"]
    if "endCursor" not in info:
        raise Unknown("missing PR cursor")
    cursor = info["endCursor"]
    total = page["totalCount"]
    complete = count == total and info.get("hasNextPage") is False
    if not page["nodes"] and complete:
        return None
    if not isinstance(cursor, str) or not cursor or cursor in cursors:
        raise Unknown("invalid PR cursor")
    if complete:
        return None
    if count >= total or not page["nodes"] or info.get("hasNextPage") is not True:
        raise Unknown("incomplete PR page")
    cursors.add(cursor)
    return cursor


def _closed_match(api: GitHub, page: dict, name: str, head: str, ref: object, numbers: set[int]) -> bool:
    """Check all pages, including fork collisions and reused branch names."""
    total = page.get("totalCount") if isinstance(page, dict) else None
    count = 0
    cursors: set[str] = set()
    match = False
    while True:
        for pr in _pr_nodes(page, total):
            if (
                not isinstance(pr, dict)
                or type(pr.get("number")) is not int
                or pr["number"] <= 0
                or pr["number"] in numbers
                or pr.get("state") not in ("CLOSED", "MERGED")
                or pr.get("headRefName") != name
                or "headRepository" not in pr
            ):
                raise Unknown("malformed closed PR")
            numbers.add(pr["number"])
            count += 1
            owner = pr["headRepository"]
            oid = sha(pr.get("headRefOid"))
            if owner is None:
                continue
            if not isinstance(owner, dict):
                raise Unknown("unknown PR repository")
            if repository(owner.get("nameWithOwner")).lower() == api.repo.lower() and oid == head:
                match = True
        cursor = _next_pr_cursor(page, count, cursors)
        if cursor is None:
            return match
        more = api.batch((name,), {name: cursor})
        if more["r0"] != ref:
            raise Unknown("branch changed during closed PR pagination")
        page = more["p0"]


def delete(candidate: Candidate) -> None:
    name, head = branch_name(candidate.name), sha(candidate.sha)
    ref = f"refs/heads/{name}"
    output = git(
        "-c",
        "remote.origin.mirror=false",
        "-c",
        "push.followTags=false",
        "push",
        "--porcelain",
        f"--force-with-lease={ref}:{head}",
        "--no-follow-tags",
        "origin",
        f":{ref}",
    )
    # A zero exit alone can mean 'up to date'. Only Git's deletion receipt counts.
    if f"-\t:{ref}\t[deleted]" not in output.splitlines():
        raise Unknown("no confirmed deletion receipt; outcome unknown")


def validate_source(api: GitHub, evidence: Evidence) -> None:
    expected = f"https://github.com/{api.repo}.git"
    for args in [("remote", "get-url", "--all", "origin"), ("remote", "get-url", "--push", "--all", "origin")]:
        if git(*args).splitlines() != [expected]:
            raise Unknown("untrusted origin URL")
    if (
        os.environ.get("GITHUB_EVENT_NAME") not in {"schedule", "workflow_dispatch"}
        or os.environ.get("GITHUB_REF") != f"refs/heads/{evidence.default}"
        or sha(os.environ.get("GITHUB_SHA")) != evidence.revision
        or git("rev-parse", "HEAD").strip() != evidence.revision
    ):
        raise Unknown("execution requires the current trusted default-branch revision")


def _default_protection(api: GitHub, evidence: Evidence) -> dict:
    """Compare discovery's exact-ref fields with REST on a ref normally excluded from batches."""
    name = evidence.default
    ref = api.batch((name,), None)["r0"]
    candidate = _batch_candidate(ref, name)
    if candidate is None or candidate.sha != evidence.revision:
        raise Unknown("default ref absent or changed during protection check")
    classic = ref.get("branchProtectionRule")
    classic_id = classic.get("id") if isinstance(classic, dict) else None
    rules = ref.get("rules")
    count = rules.get("totalCount") if isinstance(rules, dict) else None
    if (
        "branchProtectionRule" not in ref
        or (classic is not None and (not isinstance(classic_id, str) or not classic_id))
        or type(count) is not int
        or count < 0
        or candidate.protected != (name in evidence.protected)
    ):
        raise Unknown("unknown or inconsistent default branch protection")
    return {"name": name, "rest": name in evidence.protected, "classic": classic is not None, "rules": count}


def cleanup(
    api: GitHub,
    now: datetime,
    *,
    allow_private: bool = False,
    require_closed_pr: bool = False,
    dry_run: bool = False,
) -> dict:
    report: dict = {
        "deleted": [],
        "retained": [],
        "failures": [],
        "source_sha": None,
        "git_version": git("--version").strip(),
        "clock_utc": now.isoformat(),
    }
    if dry_run:
        report["would_delete"] = []
    try:
        if now.tzinfo != UTC:
            raise Unknown("clock must be UTC")
        initial, heads = read_evidence(api, allow_private=allow_private)
        validate_source(api, initial)
        report["source_sha"] = initial.revision
        if dry_run:
            report["default_protection"] = _default_protection(api, initial)
        excluded = _excluded(initial, api.repo)
        pending = []
        for name in heads:
            if name.startswith(MERGE_QUEUE_PREFIX):
                report["retained"].append({"name": name, "reason": "merge queue branch"})
            elif name in excluded or name.startswith(PROTECTED_PREFIXES):
                report["retained"].append({"name": name, "reason": "ineligible"})
            else:
                pending.append(name)

        # Validate the entire discovery pass before attempting even the first deletion.
        candidates = []
        numbers: set[int] = set()
        for names in batched(pending, 50, strict=False):
            data = api.batch(names, {} if require_closed_pr else None)
            for i, name in enumerate(names):
                try:
                    ref = data[f"r{i}"]
                    candidate = _batch_candidate(ref, name)
                    matched = not require_closed_pr or _closed_match(
                        api, data[f"p{i}"], name, heads[name], ref, numbers
                    )
                    if candidate is None:
                        reason = "gone before read"
                    elif candidate.sha != heads[name]:
                        reason = "head changed before read"
                    elif not eligible(candidate, initial, api.repo, now):
                        reason = "ineligible"
                    elif not matched:
                        reason = "no matching closed PR"
                    else:
                        candidates.append(candidate)
                        continue
                    report["retained"].append({"name": name, "reason": reason})
                except Unknown as exc:
                    report["failures"].append({"name": name, "reason": str(exc)})
                    return report

        # Completed deletions leave the inventory. Newly aged heads wait behind older work.
        candidates.sort(key=lambda item: item.committed)
        report["deferred"] = 0
        for index, candidate in enumerate(candidates):
            name = candidate.name
            try:
                # At least five evidence reads, two candidate reads and optionally the closed PR.
                if api.remaining < 7 + int(require_closed_pr):
                    raise BudgetReached
                fresh, inventory = read_evidence(api, allow_private=allow_private)
                if (
                    fresh.default != initial.default
                    or fresh.revision != initial.revision
                    or fresh.protected != initial.protected
                ):
                    raise Unknown("default branch or protection changed")
                try:
                    current: Candidate | None = read_candidate(api, name)
                except BranchNotFound:
                    current = None
                if (
                    current is None
                    or inventory.get(name) != candidate.sha
                    or fresh != initial
                    or current != candidate
                    or not eligible(current, fresh, api.repo, now)
                    or (require_closed_pr and not has_matching_closed_pr(api, current))
                ):
                    report["retained"].append(
                        {
                            "name": name,
                            "reason": "gone before read" if current is None else "eligibility evidence changed",
                        }
                    )
                    continue
                receipt = {"name": name, "sha": current.sha}
                if dry_run:
                    report["would_delete"].append(receipt)
                else:
                    delete(current)
                    report["deleted"].append(receipt)
            except BudgetReached:
                # The cap is checked before each read, including retries and pagination.
                # No push can start with partial evidence.
                report["deferred"] = len(candidates) - index
                break
            except Unknown as exc:
                report["failures"].append({"name": name, "reason": str(exc)})
                # Stop on unknown evidence or ambiguous operation; never infer success from absence.
                break
    except Unknown as exc:
        report["failures"].append({"reason": str(exc)})
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Delete eligible GitHub branches at least 48 hours old.\n"
        "Use only in the default-branch scheduled/manual workflow; never for local worktree cleanup.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"Example: python -m {_mod('hygiene', 'remote_branch_cleanup')} --repo owner/name --dry-run\n"
        "Outputs: JSON stdout and GITHUB_STEP_SUMMARY; --dry-run reports would_delete without pushing.\n"
        "Exit codes: 0 completed (possibly deferred by budget); 1 unknown evidence or deletion failure.\n"
        "Related: docs/runbooks/remote-branch-cleanup.md, #10945.\n"
        "Requires GH_TOKEN and GitHub Actions event/ref/SHA environment; no local apply mode.",
    )
    parser.add_argument(
        "--repo", required=True, help="Exact owner/repository identity, e.g. owner/name"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compare default branch protection and report eligible branches without deleting them (default off)",
    )
    parser.add_argument(
        "--allow-private",
        action="store_true",
        help="Permit a private repository when explicitly configured in its workflow",
    )
    parser.add_argument(
        "--require-closed-pr",
        action="store_true",
        help="Delete only branches whose current HEAD matches a closed pull request in this repository",
    )
    args = parser.parse_args(argv)
    try:
        repo = repository(args.repo)
        if repository(os.environ.get("GITHUB_REPOSITORY")) != repo or not os.environ.get("GH_TOKEN"):
            raise Unknown("missing or mismatched workflow identity/token")
        client = GitHub(repo, os.environ["GH_TOKEN"])
        now = datetime.now(UTC)
        report = cleanup(
            client,
            now,
            allow_private=args.allow_private,
            require_closed_pr=args.require_closed_pr,
            dry_run=args.dry_run,
        )
    except Unknown as exc:
        report = {"deleted": [], "failures": [{"reason": str(exc)}]}
    rendered = json.dumps(report, ensure_ascii=True, indent=2)
    print(rendered)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(
                "## Remote branch cleanup\n\n" + "\n".join("    " + line for line in rendered.splitlines()) + "\n"
            )
    return int(bool(report["failures"]))


if __name__ == "__main__":
    raise SystemExit(main())

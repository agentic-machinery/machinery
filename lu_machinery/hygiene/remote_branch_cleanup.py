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

    def get(self, endpoint: str) -> tuple[object, str]:
        request = Request(
            f"{API}/repos/{self.repo}" + (f"/{endpoint}" if endpoint else ""),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Cache-Control": "no-cache",
            },
        )
        try:
            with github_client.http_open(request, opener=self.opener.open, timeout=30) as response:
                if response.status != 200:
                    raise Unknown("API status unknown")
                return json_depth.load(response, max_depth=512), response.headers.get("link", "")
        except HTTPError as exc:
            if exc.code == 404:
                raise NotFound("API unavailable or malformed") from exc
            raise Unknown("API unavailable or malformed") from exc
        except (URLError, OSError, ValueError, HTTPException, github_client.GitHubRateLimited) as exc:
            raise Unknown("API unavailable or malformed") from exc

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


def _read_branches(api: GitHub) -> list[tuple[str, str, bool]]:
    """Read branch inventory, retrying boundedly on cross-page pagination shifts."""
    for _ in ("first", "second", "third"):
        branches: list[tuple[str, str, bool]] = []
        seen: set[str] = set()
        shifted = False
        for page_items in api.iter_pages("branches"):
            page_seen: set[str] = set()
            for item in page_items:
                record = branch_record(item)
                name = record[0]
                if name in page_seen:
                    raise Unknown("inconsistent branch inventory")
                page_seen.add(name)
                if name in seen:
                    shifted = True
                    break
                seen.add(name)
                branches.append(record)
            if shifted:
                break
        if not shifted:
            return branches
    raise Unknown("inconsistent branch inventory")


def _read_open_prs(api: GitHub) -> frozenset[tuple[int, str, str, str, str]]:
    """Read open PRs, retrying boundedly on cross-page pagination shifts."""
    for _ in ("first", "second", "third"):
        prs: set[tuple[int, str, str, str, str]] = set()
        numbers: set[int] = set()
        shifted = False
        for page_items in api.iter_pages("pulls?state=open"):
            page_numbers: set[int] = set()
            for pr in page_items:
                head, base = pr.get("head"), pr.get("base")
                number = pr.get("number")
                if (
                    pr.get("state") != "open"
                    or type(number) is not int
                    or number <= 0
                    or number in page_numbers
                    or not isinstance(head, dict)
                    or not isinstance(base, dict)
                ):
                    raise Unknown("malformed open PR")
                page_numbers.add(number)
                if number in numbers:
                    shifted = True
                    break
                numbers.add(number)
                head_repo, base_repo = head.get("repo"), base.get("repo")
                if not isinstance(head_repo, dict) or not isinstance(base_repo, dict):
                    raise Unknown("unknown PR repository")
                if repository(base_repo.get("full_name")).lower() != api.repo.lower():
                    raise Unknown("PR base repository mismatch")
                prs.add(
                    (
                        number,
                        repository(head_repo.get("full_name")).lower(),
                        branch_name(head.get("ref")),
                        sha(head.get("sha")),
                        branch_name(base.get("ref")),
                    )
                )
            if shifted:
                break
        if not shifted:
            return frozenset(prs)
    raise Unknown("open PR pagination shifted")


def read_evidence(api: GitHub, *, allow_private: bool = False) -> tuple[Evidence, list[str]]:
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
    name, revision, _ = branch_record(api.object(f"branches/{quote(default, safe='')}"))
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
    if (default, revision) not in {(b[0], b[1]) for b in branches}:
        raise Unknown("inconsistent branch inventory")
    prs = _read_open_prs(api)
    return Evidence(
        default,
        revision,
        blob,
        keep,
        frozenset(b[0] for b in branches if b[2] and not b[0].startswith(MERGE_QUEUE_PREFIX)),
        prs,
        private,
    ), [b[0] for b in branches]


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


def eligible(candidate: Candidate, evidence: Evidence, repo: str, now: datetime) -> bool:
    if now.tzinfo != UTC:
        raise Unknown("clock must be UTC")
    normalized_repo = repository(repo).lower()
    excluded = {"main", evidence.default} | evidence.keep | evidence.protected
    excluded |= {ref for _, owner, ref, _, _ in evidence.prs if owner == normalized_repo}
    excluded |= {base for _, _, _, _, base in evidence.prs}
    return (
        candidate.name not in excluded
        and not candidate.name.startswith(MERGE_QUEUE_PREFIX)
        and not candidate.name.startswith(PROTECTED_PREFIXES)
        and not candidate.protected
        and timedelta(0) <= now - candidate.committed
        and now - candidate.committed >= MIN_AGE
    )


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


def cleanup(
    api: GitHub,
    now: datetime,
    *,
    allow_private: bool = False,
    require_closed_pr: bool = False,
) -> dict:
    report = {
        "deleted": [],
        "retained": [],
        "failures": [],
        "source_sha": None,
        "git_version": git("--version").strip(),
        "clock_utc": now.isoformat(),
    }
    try:
        initial, names = read_evidence(api, allow_private=allow_private)
        validate_source(api, initial)
        report["source_sha"] = initial.revision
        for name in names:
            try:
                reason: str | None = None
                candidate: Candidate | None = None
                if name.startswith(MERGE_QUEUE_PREFIX):
                    reason = "merge queue branch"
                else:
                    try:
                        candidate = read_candidate(api, name)
                    except BranchNotFound:
                        reason = "gone before read"
                    else:
                        if not eligible(candidate, initial, api.repo, now):
                            reason = "ineligible"
                        elif require_closed_pr and not has_matching_closed_pr(api, candidate):
                            reason = "no matching closed PR"
                if reason is not None:
                    report["retained"].append({"name": name, "reason": reason})
                    continue
                fresh, _ = read_evidence(api, allow_private=allow_private)
                try:
                    current: Candidate | None = read_candidate(api, name)
                except BranchNotFound:
                    current = None
                if (
                    current is None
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
                delete(current)
                report["deleted"].append({"name": name, "sha": current.sha})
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
        epilog=f"Example: python -m {_mod('hygiene', 'remote_branch_cleanup')} --repo owner/name\n"
        "Outputs: JSON stdout and GITHUB_STEP_SUMMARY; conditional remote branch deletes.\n"
        "Exit codes: 0 completed (possibly no eligible branches); 1 unknown evidence or deletion failure.\n"
        "Related: docs/runbooks/remote-branch-cleanup.md, #10945.\n"
        "Requires GH_TOKEN and GitHub Actions event/ref/SHA environment; no local apply mode.",
    )
    parser.add_argument(
        "--repo", required=True, help="Exact owner/repository identity, e.g. owner/name"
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
        if args.allow_private or args.require_closed_pr:
            report = cleanup(
                client,
                now,
                allow_private=args.allow_private,
                require_closed_pr=args.require_closed_pr,
            )
        else:
            report = cleanup(client, now)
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

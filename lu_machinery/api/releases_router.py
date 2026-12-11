"""Read-only projection of release, pull request and rehearsal evidence."""

from __future__ import annotations

import http.client
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from lu_machinery.common import json_depth
from lu_machinery.github_rest_cache import GitHubRestError, GitHubRestTimeout, RestResult, shared_cache
from lu_machinery.orchestration.fleet_repos import FleetRepoError, resolve_active_fleet_repo
from lu_machinery.release_cut import BUMP_TITLE, next_version
from lu_machinery.review import contract_canary

from .git_hygiene_router import confirmed_public_by_key
from .monitor_context import MonitorContext, get_ctx
from .ops_router import _prometheus_vector
from .panel_values import isoformat_z, mapping, number, rows, timestamp

router = APIRouter(tags=["releases"])
_PAGE_SIZE = 10
_GITHUB_TIMEOUT = 3.0
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"\A\n*- Commit: `([0-9a-f]{40})`\s*$", re.MULTILINE)
_CANARY = re.compile(r"^- Review-contract canary at `([0-9a-f]{40})`: (.+); receipt check passed\.$", re.MULTILINE)
_CANARY_RESULT = re.compile(r"([a-z][a-z0-9_-]{0,31}): (PASS \(exit 0\)|FAIL \(exit [1-9][0-9]*\))")
_PR_SOURCES = {
    "infra_pin_pr": ("infra-private", '"pin lu-machinery" "for rehearsal"'),
    "product_adopt_pr": ("public", '"adopt lu-machinery"'),
    "post_release_pr": ("machinery", '"record" "and start"'),
}
_PR_TITLES = {
    "infra_pin_pr": (
        "chore(iac): pin lu-machinery {version} for rehearsal, runtime and CI",
        "chore(release): pin lu-machinery {version} for rehearsal, runtime and CI",
    ),
    "product_adopt_pr": ("chore(deps): adopt lu-machinery {version}",),
    "post_release_pr": (BUMP_TITLE.replace("{released}", "{version}"),),
}
_SUCCESS = "lu_release_rehearsal_last_success"
_ATTEMPT = "lu_release_rehearsal_last_attempt_unixtime"
_REHEARSAL_QUERY = (
    f'{_SUCCESS}{{job="node_remote"}} or {_ATTEMPT}{{job="node_remote",trigger="nightly"}}'
    f' or {_ATTEMPT}{{job="node_remote",trigger="manual",wheel_sha256!=""}}'
)


@dataclass(frozen=True)
class Stage:
    state: Literal["pending", "running", "done", "failed", "unknown"] = "unknown"
    time: str | None = None
    link: str | None = None


@dataclass(frozen=True)
class Rehearsal:
    accepted: bool = False
    run: Stage = Stage()


def _match(pattern: re.Pattern[str], value: object) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _repo(key: str) -> str | None:
    try:
        return resolve_active_fleet_repo(key).active_github
    except FleetRepoError:
        return None


def _release_repository(ctx: MonitorContext) -> str | None:
    # Fixture contexts cannot call live GitHub or Prometheus services.
    return _repo("machinery") if ctx.root is None else None


def _github(path: str) -> RestResult | None:
    try:
        result = shared_cache().get_json(path, timeout=_GITHUB_TIMEOUT)
    except (GitHubRestError, GitHubRestTimeout):
        return None
    return None if result.stale else result


def _release_notes(raw: dict[str, Any]) -> tuple[str | None, str]:
    body = raw.get("body")
    if not isinstance(body, str):
        return None, ""
    _, _, build = ("\n" + body).rpartition("\n## Build\n")
    match = _COMMIT.search(build)
    return (match[1] if match else None), build.partition("\n## Acceptance\n")[2]


def _wheel_digest(raw: dict[str, Any], version: str) -> str | None:
    name = f"lu_machinery-{version}-py3-none-any.whl"
    assets = [asset for asset in rows(raw.get("assets"), 100) if asset.get("name") == name]
    if len(assets) != 1 or assets[0].get("state") != "uploaded":
        return None
    digest = assets[0].get("digest")
    if isinstance(digest, str) and digest.startswith("sha256:"):
        return _match(_DIGEST, digest.removeprefix("sha256:"))
    return None


def _canaries(
    head: str | None, acceptance: str, root: Path, required: tuple[str, ...],
) -> dict[str, str]:
    if head is None:
        return dict.fromkeys(required, "unknown")
    note = _CANARY.search(acceptance)
    if note and note[1] == head:
        entries = [_CANARY_RESULT.fullmatch(item) for item in note[2].split("; ")]
        reported = {item[1]: item[2].split()[0].lower() for item in entries if item is not None}
        if len(reported) == len(entries):
            # The promoted release's exact-head acceptance note preserves the historical route set.
            return reported

    reported = {}
    for route in required:
        try:
            path = contract_canary.receipt_root(root) / head / f"{route}.json"
            with path.open("rb") as stream:
                payload = stream.read(65537)
            receipt = mapping(json_depth.loads(payload, max_depth=16)) if len(payload) <= 65536 else {}
        except (OSError, ValueError):
            receipt = {}
        valid = (
            receipt.get("schema") == contract_canary.SCHEMA
            and receipt.get("eligible_as_review") is False
            and receipt.get("route") == route
            and receipt.get("head") == receipt.get("dispatcher_head") == head
            and _match(_DIGEST, receipt.get("result_sha256")) is not None
        )
        reported[route] = "pass" if valid else "unknown"
    return reported


def _prs(repo: str | None, terms: str, version: str | None) -> list[dict[str, Any]]:
    if repo is None:
        return []
    query = f"repo:{repo} is:pr in:title {terms}"
    if version is not None:
        query += f' "{version}"'
    path = "search/issues?" + urlencode({"q": query, "sort": "created", "order": "desc", "per_page": 100})
    result = _github(path)
    search = mapping(result.body if result else None)
    if search.get("incomplete_results") is not False:
        return []
    return rows(search.get("items"), 100)


def _pr_stage(
    prs: list[dict[str, Any]], kind: str, version: str, link_repo: str | None,
) -> Stage:
    titles = {title.format(version=version, next=next_version(version)) for title in _PR_TITLES[kind]}
    matches = [pr for pr in prs if isinstance(pr.get("title"), str) and pr["title"] in titles
               and isinstance(pr.get("pull_request"), dict) and type(pr.get("number")) is int and pr["number"] > 0]
    if not matches:
        return Stage()
    # A replacement PR has a higher number than the closed PR it replaces.
    pr = max(matches, key=lambda item: item["number"])
    link = f"https://github.com/{link_repo}/pull/{pr['number']}" if link_repo else None
    merged = timestamp(pr["pull_request"].get("merged_at"))
    if pr.get("state") == "closed" and merged:
        return Stage("done", merged, link)
    if (pr.get("state") == "closed" and pr["pull_request"].get("merged_at", False) is None
            and (closed := timestamp(pr.get("closed_at")))):
        return Stage("failed", closed, link)
    if pr.get("state") == "open" and type(pr.get("draft")) is bool:
        return Stage("pending" if pr["draft"] else "running", timestamp(pr.get("updated_at")), link)
    return Stage()


def _rehearsals() -> dict[tuple[str, str], Rehearsal]:
    """Join the receipt's result and completion time on the same scrape target and trigger."""
    try:
        vector = _prometheus_vector(_REHEARSAL_QUERY)
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    attempts: dict[tuple[str, str, str | None], int] = {}
    results: dict[tuple[str, str], tuple[str, str, bool, float]] = {}
    for row in vector:
        metric = mapping(mapping(row).get("metric"))
        instance, trigger = metric.get("instance"), metric.get("trigger")
        if metric.get("job") != "node_remote" or not isinstance(instance, str) or not instance:
            return {}
        if trigger not in ("manual", "nightly"):
            return {}
        digest = _match(_DIGEST, metric.get("wheel_sha256"))
        value = row.get("value")
        if not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], str):
            return {}
        sample = number(value[0])
        if sample is None:
            return {}
        if metric.get("__name__") == _ATTEMPT:
            key = (instance, trigger, digest)
            if (key in attempts or (digest is None) != (trigger == "nightly")
                    or len(value[1]) > 12 or not value[1].isdecimal()):
                return {}
            finished = int(value[1])
            if not 0 < finished <= min(sample, 253402300799):
                return {}
            attempts[key] = finished
        elif metric.get("__name__") == _SUCCESS:
            version = _match(_VERSION, metric.get("version"))
            if (instance, trigger) in results or not version or not digest or value[1] not in ("0", "1"):
                return {}
            results[(instance, trigger)] = (version, digest, value[1] == "1", sample)
        else:
            return {}

    latest: dict[tuple[str, str], tuple[int, bool]] = {}
    accepted: set[tuple[str, str]] = set()
    unreadable: set[tuple[str, str]] = set()
    for (instance, trigger), (version, digest, passed, sample) in results.items():
        release = (version, digest)
        finished_at = attempts.get((instance, trigger, digest if trigger == "manual" else None))
        if finished_at is None or finished_at > sample:
            unreadable.add(release)
            continue
        if passed:
            accepted.add(release)
        previous = latest.get(release)
        if previous is None or finished_at > previous[0]:
            latest[release] = (finished_at, passed)
        elif finished_at == previous[0]:
            latest[release] = (finished_at, passed and previous[1])
    return {
        release: Rehearsal(
            accepted=release in accepted,
            run=Stage("done" if passed else "failed", isoformat_z(datetime.fromtimestamp(finished, UTC)))
            if release not in unreadable else Stage(),
        )
        for release, (finished, passed) in latest.items()
    }


def _release_version(raw: dict[str, Any]) -> str | None:
    tag = raw.get("tag_name")
    if raw.get("draft") is False and isinstance(tag, str) and tag.startswith("v"):
        return _match(_VERSION, tag[1:])
    return None


def _project_releases(
    ctx: MonitorContext, releases: list[tuple[str, dict[str, Any]]], repo: str, *, exact: str | None = None,
) -> list[dict[str, Any]]:
    if not releases:
        return []
    repos = {"machinery": repo, "infra-private": _repo("infra-private"), "public": _repo("public")}
    public = confirmed_public_by_key(ctx)
    public_repos = {key: slug for key, slug in repos.items()
                    if key != "infra-private" and slug and (key, slug.lower()) in public}
    with ThreadPoolExecutor(max_workers=4) as pool:
        searches = {kind: pool.submit(_prs, repos[key], terms, exact) for kind, (key, terms) in _PR_SOURCES.items()}
        rehearsal = pool.submit(_rehearsals)
    prs = {kind: result.result() for kind, result in searches.items()}
    rehearsals = rehearsal.result()
    try:
        installed = distribution_version("lu-machinery")
    except PackageNotFoundError:
        installed = None
    try:
        routes = contract_canary.required_routes()
    except contract_canary.CanaryError:
        routes = ()

    projected = []
    for version, raw in releases:
        head, acceptance = _release_notes(raw)
        digest = _wheel_digest(raw, version)
        published = timestamp(raw.get("published_at"))
        link = f"https://github.com/{repo}/releases/tag/v{version}" if "machinery" in public_repos else None
        cut = Stage()
        if published and type(raw.get("prerelease")) is bool:
            if raw["prerelease"] and str(raw.get("body", "")).startswith("**Withdrawn:** release acceptance failed"):
                cut = Stage("failed", link=link)
            else:
                cut = Stage("pending" if raw["prerelease"] else "done", published, link)
        rehearsal_state = rehearsals.get((version, digest), Rehearsal()) if digest else Rehearsal()
        projected.append({
            "version": version,
            "source_commit": head,
            "published_at": published,
            "wheel_sha256": digest,
            "contract_canary": _canaries(head, acceptance, ctx.roots.state_root, routes),
            "stages": {
                "cut": cut,
                **{kind: _pr_stage(prs[kind], kind, version, public_repos.get(key))
                   for kind, (key, _) in _PR_SOURCES.items()},
                # The rehearsal verifies the accepted set before install. A success proves acceptance happened.
                "rehearsal_accepted": Stage("done") if rehearsal_state.accepted else Stage(),
                "rehearsal_run": rehearsal_state.run,
                "installed": Stage("done") if installed == version else Stage(),
            },
        })
    return projected


@router.get("/api/releases/v1")
def list_releases(
    response: Response, ctx: MonitorContext = Depends(get_ctx),
    page: int = Query(1, ge=1, le=1000),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    repo = _release_repository(ctx)
    result = _github(f"repos/{repo}/releases?per_page={_PAGE_SIZE}&page={int(page)}") if repo else None
    if not repo or result is None or not isinstance(result.body, list):
        return {"availability": "unknown", "releases": [], "next_page": None}
    candidates = [(v, raw) for raw in rows(result.body, _PAGE_SIZE) if (v := _release_version(raw))]
    return {
        "availability": "ok",
        "releases": _project_releases(ctx, candidates, repo),
        "next_page": page + 1 if result.link_next and page < 1000 else None,
    }


@router.get("/api/releases/v1/{version}")
def release_detail(
    version: str, response: Response, ctx: MonitorContext = Depends(get_ctx),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    if not _VERSION.fullmatch(version):
        raise HTTPException(404, "Release not found")
    # Rebuild the GitHub tag from integers before the shared client forms its argv.
    version = ".".join(str(int(part)) for part in version.split("."))
    repo = _release_repository(ctx)
    result = _github(f"repos/{repo}/releases/tags/v{version}") if repo else None
    if not repo or result is None:
        return {"availability": "unknown", "release": None}
    raw = mapping(result.body)
    if result.status == 404 or raw.get("draft") is True:
        raise HTTPException(404, "Release not found")
    if _release_version(raw) != version:
        return {"availability": "unknown", "release": None}
    return {"availability": "ok", "release": _project_releases(ctx, [(version, raw)], repo, exact=version)[0]}

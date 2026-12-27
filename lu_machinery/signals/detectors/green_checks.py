"""Fresh CI observations for the existing Signals tick (#3791). No launch or notification here."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from typing import Any

from lu_machinery.common.github_client import GitHubClient, time_limit
from lu_machinery.orchestration.fleet_repos import resolve_active_fleet_repo
from lu_machinery.signals import ledger
from lu_machinery.signals.detectors.stalls import GraphQL, _graphql
from lu_machinery.signals.detectors.telemetry import DEFAULT_HTTP_TIMEOUT_S
from lu_machinery.signals.types import CaseState, DetectorOutput, ReadingStatus, SignalReading, SignalSpec

# A publication can still be broken after main moves. Follow each workflow independently.
PUBLICATIONS = {
    "machinery": ("release-proof.yml", "publish-machinery-shfmt.yml"),
    "infra-private": ("hramatka-cd.yml",),
    "public": ("deploy-pages.yml",),
    "kube-dojo": ("deploy.yml",),
}
_RED = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED"}
_SHA = re.compile("[0-9a-f]{40}")
_UNAVAILABLE = (OSError, RuntimeError, TypeError, ValueError, LookupError, AttributeError)
_FIELDS = """
    nameWithOwner
    ref(qualifiedName: "refs/heads/main") { target { ... on Commit { oid statusCheckRollup { state } } } }
    pullRequests(states: OPEN, first: 100, after: CURSOR) {
      pageInfo { endCursor hasNextPage }
      nodes { number isCrossRepository headRefName headRefOid
              commits(last: 1) { nodes { commit { oid messageHeadline messageBody statusCheckRollup { state } } } } }
    }
"""


def _unknown(subject: str) -> SignalReading:
    return SignalReading(subject, ReadingStatus.UNKNOWN, "check_unavailable")


def _reading(subject: str, sha: str, state: str | None, **detail: Any) -> SignalReading:
    if not _SHA.fullmatch(sha):
        return _unknown(subject)
    if state == "SUCCESS":
        return SignalReading(subject, ReadingStatus.CLEAR, "check_passed", evidence_ref=sha)
    if state in _RED:
        return SignalReading(subject, ReadingStatus.BREACHED, "check_failed", evidence_ref=sha,
                             detail={"conclusion": state, **detail})
    return SignalReading(subject, ReadingStatus.UNKNOWN, "check_pending", evidence_ref=sha, detail=detail)


def heads(repo: str, slug: str, graphql: GraphQL) -> list[SignalReading]:
    """Read every open PR including drafts. A different commit cannot attest the advertised head."""
    owner, name = slug.split("/")
    first_head = None
    cursor = None
    seen: set[int] = set()
    readings: list[SignalReading] = []
    while True:
        fields = _FIELDS.replace("CURSOR", json.dumps(cursor))
        data = graphql(f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}')["repository"]
        if data["nameWithOwner"].casefold() != slug.casefold():
            raise ValueError("repository changed")
        tip = data["ref"]["target"]
        if not readings:
            readings.append(_reading(f"main:{repo}", tip["oid"], (tip["statusCheckRollup"] or {}).get("state")))
        elif tip["oid"] != first_head:
            raise ValueError("main changed during pagination")
        first_head = tip["oid"]
        connection = data["pullRequests"]
        for pr in connection["nodes"]:
            number = pr["number"]
            if type(number) is not int or number < 1 or number in seen:
                raise ValueError("unstable PR inventory")
            seen.add(number)
            subject = f"pr:{repo}:{number}"
            nodes = pr["commits"]["nodes"]
            if not nodes or nodes[0]["commit"]["oid"] != pr["headRefOid"]:
                readings.append(_unknown(subject))
                continue
            state = (nodes[0]["commit"]["statusCheckRollup"] or {}).get("state")
            identity = {**pr, "commits": [nodes[0]["commit"]]}
            readings.append(_reading(subject, pr["headRefOid"], state, pr=identity))
        info = connection["pageInfo"]
        if info["hasNextPage"] is False:
            return readings
        if not info["endCursor"] or info["endCursor"] == cursor or not connection["nodes"]:
            raise ValueError("incomplete PR inventory")
        cursor = info["endCursor"]


def workflows(repo: str, kind: str, runs: list[dict[str, Any]]) -> list[SignalReading]:
    """Actions lists runs newest first. Old failures and PR test runs of a deploy workflow don't count."""
    latest: dict[int, SignalReading] = {}
    for run in runs:
        if run["head_branch"] != "main" or run["event"] in {"pull_request", "pull_request_target", "merge_group"}:
            continue
        workflow = run["workflow_id"]
        if workflow in latest:
            continue
        if any(type(n) is not int or n < 1 for n in (workflow, run["id"], run["run_attempt"])):
            raise ValueError("bad Actions identity")
        state = (run["conclusion"] or "").upper() if run["status"] == "completed" else ""
        latest[workflow] = _reading(f"{kind}:{repo}:{workflow}", run["head_sha"], state,
                                    run=run["id"], attempt=run["run_attempt"])
    return list(latest.values())


@time_limit(DEFAULT_HTTP_TIMEOUT_S)
def _collect(repo: str) -> list[SignalReading]:
    slug = resolve_active_fleet_repo(repo).active_github
    client = GitHubClient()
    rows: list[SignalReading] = []
    try:
        rows.extend(heads(repo, slug, _graphql))
    except _UNAVAILABLE:
        rows.extend((_unknown(f"main:{repo}"), _unknown(f"pr:{repo}")))
    sources = [("nightly", "runs?event=schedule"), *(
        ("publication", f"workflows/{name}/runs?branch=main") for name in PUBLICATIONS[repo])]
    for kind, path in sources:
        try:
            result = client.request("GET", f"repos/{slug}/actions/{path}&per_page=100", fresh=True)
            rows.extend(workflows(repo, kind, result.require_fresh()["workflow_runs"]))
        except _UNAVAILABLE:
            rows.append(_unknown(f"{kind}:{repo}"))
    return rows


def scan(now: datetime, collect: Callable[[str], list[SignalReading]], previous: Iterable[str]) -> list[SignalReading]:
    """Omission resolves a Signals case. Only a complete open-PR inventory can prove closure by omission."""
    rows: dict[str, SignalReading] = {}
    with ThreadPoolExecutor(max_workers=len(PUBLICATIONS)) as pool:
        pending = {key: pool.submit(collect, key) for key in PUBLICATIONS}
        for key, future in pending.items():
            try:
                rows.update((r.subject, r) for r in future.result())
            except _UNAVAILABLE:
                rows[f"source:{key}"] = _unknown(f"source:{key}")
    for subject in previous:
        if subject == "_source":
            continue
        kind, repo, *_ = subject.split(":")
        if kind != "pr" or f"source:{repo}" in rows or f"pr:{repo}" in rows:
            rows.setdefault(subject, _unknown(subject))
    return [replace(r, observed_at=now) for r in rows.values()]


def detect_green_checks(spec: SignalSpec, *, now: datetime, thresholds: Mapping[str, Any]) -> DetectorOutput:
    from lu_machinery.signals.handlers.green_checks import ready

    with ledger.connect_ledger() as conn:
        rows = ledger.fetch_action_rows(conn, signal_id=spec.id)
    cases = ledger.reconstruct_cases_from_rows(rows)
    previous = [c for c in cases.values() if c.status != "resolved"]
    # A worker can outlive the main case. Bind the assignment to its committed start intent.
    intents: dict[str, str] = {}
    claims: dict[tuple[str, str], tuple[CaseState, str, dict[str, list[int]]]] = {}
    workflow_owners: dict[tuple[str, str], set[str]] = {}
    history: dict[str, dict[str, Any]] = {}
    open_ids = {c.case_id: c for c in previous}
    for row in rows:
        key = row["case_id"]
        if row["event"] == "intent":
            intents[key] = row["evidence_ref"]
        meta = row["metadata"] or {}
        if row["reason_code"] == "workflow_covered":
            claim = claims.get((row["subject"].split(":")[1], row["evidence_ref"]))
            if claim and claim[1] == meta["worker"]:
                claim[2].update(meta["workflows"])
        if row["event"] != "acted":
            continue
        started = row["reason_code"] == "repair_started"
        if started and key in intents:
            kind, repo, *_ = row["subject"].split(":")
            if kind == "main":
                claims[repo, intents[key]] = (cases[key], meta["owner"], dict(meta.get("workflows", {})))
            elif kind in {"nightly", "publication"}:
                workflow_owners.setdefault((repo, intents[key]), set()).add(meta["owner"])
        case = open_ids.get(key)
        if case and meta.get("owner") == case.owner:
            detail = history.setdefault(case.subject, {"sent": set()})
            detail["sent"].add(row["reason_code"])
            if (started or row["reason_code"] == "author_contacted") and key in intents:
                detail["assigned_head"] = intents[key]
                if "run" in meta:
                    detail["assigned_run"] = (meta["run"], meta["attempt"])
    readings = scan(now, _collect, (case.subject for case in previous))
    readings = [replace(r, detail={**r.detail, **history.get(r.subject, {})}) for r in readings]
    for main in readings:
        if main.subject.startswith("main:") and main.status == ReadingStatus.BREACHED:
            repo = main.subject.split(":")[1]
            main.detail["workflow_owners"] = workflow_owners.get((repo, str(main.evidence_ref)), set())
            main.detail["workflows"] = {
                r.subject: [r.detail["run"], r.detail["attempt"]] for r in readings
                if r.subject.startswith((f"nightly:{repo}:", f"publication:{repo}:"))
                and r.status != ReadingStatus.CLEAR and r.evidence_ref == main.evidence_ref and "run" in r.detail
            }
            main.detail["matching_workers"] = {
                c.owner for c in previous if c.owner and c.subject in main.detail["workflows"]
                and c.owner in main.detail["workflow_owners"]
                and history.get(c.subject, {}).get("assigned_run") == tuple(main.detail["workflows"][c.subject])
            }
    return DetectorOutput(spec.id, tuple(ready(readings, previous, spec.limits.attempts, claims)))

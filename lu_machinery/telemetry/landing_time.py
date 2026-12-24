"""Where merged pull requests spend the time from opened to merged, each minute counted once.

``.venv/bin/python -m lu_machinery.telemetry.landing_time --repo owner/name`` reads the last merged pull requests from
GitHub and prints the median and 90th percentile, then the share of five waits. Every minute between two recorded
events belongs to the first wait that fits: ``queue`` (in the merge queue), ``repair`` (after the queue removed the
change, after a review asked for changes, or after red checks), ``review`` (from a push to its first verdict),
``tests`` (reviewed, checks still running) and ``waiting`` (nobody acts: approved and green but not queued, no checks
yet, or green without a review). Read only; see ``docs/runbooks/ci-gate.md``, "Time from opened to merged".
"""
from __future__ import annotations

import argparse
import json
import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from itertools import pairwise
from statistics import median
from typing import Any

from lu_machinery.api.model_stats_rows import REPOSITORY_SLUG
from lu_machinery.common.github_client import GitHubClient
from lu_machinery.review.record_cf_verdict import publication_of

WAITS = ("queue", "review", "tests", "repair", "waiting")
DEFAULT_COUNT = 200
_BATCH = 10  # not-a-parameter: pull requests per detail query; GitHub times out on larger ones
_PAGES = 10  # not-a-parameter: GitHub returns at most 1,000 search results, 100 a page
_LIST = """{search(query:%s,type:ISSUE,first:100,after:%s){issueCount pageInfo{endCursor hasNextPage}
nodes{...on PullRequest{number mergedAt updatedAt}}}}"""
# One change in ten has more than eight commits, and every commit read costs: older ones are read only where they exist.
_COMMITS = """{pageInfo{hasPreviousPage startCursor} nodes{commit{oid checkSuites(first:20){pageInfo{hasNextPage}
nodes{createdAt workflowRun{event} checkRuns(first:1,filterBy:{checkName:"CI Gate"}){nodes{conclusion completedAt}}}}}}}"""
_DETAIL = """number createdAt mergedAt
timelineItems(first:100,itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT,REMOVED_FROM_MERGE_QUEUE_EVENT]){pageInfo{hasNextPage}
nodes{__typename
...on AddedToMergeQueueEvent{createdAt} ...on RemovedFromMergeQueueEvent{createdAt reason}}}
comments(first:100){pageInfo{hasNextPage} nodes{created_at:createdAt body}}
commits(last:8)""" + _COMMITS


class ReadFailed(RuntimeError):
    """GitHub did not return every pull request; a partial sample would give a wrong median."""


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _heads(repo: str, row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each pushed head GitHub checked, oldest first: push, end and result of ``CI Gate``, verdicts in order."""
    said: dict[str, list[tuple[datetime, bool]]] = {}
    for comment in row["comments"]["nodes"]:
        entry, _ = publication_of(repo, row["number"], comment)
        if entry is not None:
            said.setdefault(entry["head"], []).append((_time(comment["created_at"]), entry["verdict"] == "APPROVED"))
    heads = []
    for node in row["commits"]["nodes"]:
        commit = node["commit"]
        suites = [suite for suite in commit["checkSuites"]["nodes"]
                  if (suite["workflowRun"] or {}).get("event") == "pull_request" and suite["checkRuns"]["nodes"]]
        if not suites:
            if commit["checkSuites"]["pageInfo"]["hasNextPage"]:
                raise ReadFailed(f"the checks of pull request {row['number']} do not fit in one answer")
            continue
        gate = suites[-1]["checkRuns"]["nodes"][0]
        heads.append({
            "push": min(_time(suite["createdAt"]) for suite in suites),
            "tested": _time(gate["completedAt"]) if gate["completedAt"] else None,
            "green": gate["conclusion"] == "SUCCESS",
            "verdicts": sorted(said.get(commit["oid"], [])),
        })
    return sorted(heads, key=lambda head: head["push"])


def split(repo: str, row: Mapping[str, Any]) -> dict[str, float]:
    """Minutes per wait for one merged pull request; they add up to opened to merged."""
    opened, merged = _time(row["createdAt"]), _time(row["mergedAt"])
    heads = _heads(repo, row)
    queued: list[tuple[datetime, datetime]] = []
    ejected: list[datetime] = []
    entered = None
    for event in row["timelineItems"]["nodes"]:
        at = _time(event["createdAt"])
        if event["__typename"] == "AddedToMergeQueueEvent":
            entered = at
            continue
        if entered:
            queued.append((entered, at))
        if event["reason"] != "merged":
            ejected.append(at)
        entered = None
    if entered:
        queued.append((entered, merged))
    moments = {opened, merged, *(at for span in queued for at in span)}
    for head in heads:
        moments |= {head["push"], *(at for at, _ in head["verdicts"])} | ({head["tested"]} if head["tested"] else set())
    line = sorted(at for at in moments if opened <= at <= merged)

    def wait(start: datetime) -> str:
        if any(since <= start < until for since, until in queued):
            return "queue"
        head = next((head for head in reversed(heads) if head["push"] <= start), None)
        if head is None:
            return "waiting"
        said = [approved for at, approved in head["verdicts"] if at <= start]
        red = not head["green"] and head["tested"] and head["tested"] <= start
        if any(head["push"] <= at <= start for at in ejected) or (said and not said[-1]) or red:
            return "repair"
        if head["verdicts"] and not said:
            return "review"
        if head["tested"] and start < head["tested"]:
            return "tests"
        return "waiting" if head["green"] else "repair"

    minutes = dict.fromkeys(WAITS, 0.0)
    for start, end in pairwise(line):
        minutes[wait(start)] += (end - start).total_seconds() / 60
    return minutes


def _p90(values: Sequence[float]) -> float:
    return sorted(values)[math.ceil(0.9 * len(values)) - 1]


def report(repo: str, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Median and p90, and per wait its share of all minutes and of the middle 40% of changes, with its median."""
    waits = sorted((split(repo, row) for row in rows), key=lambda minutes: sum(minutes.values()))
    totals = [sum(minutes.values()) for minutes in waits]
    middle = waits[len(waits) * 3 // 10: len(waits) * 7 // 10] or waits

    def share(part: Sequence[Mapping[str, float]], name: str) -> float:
        whole = sum(sum(minutes.values()) for minutes in part)
        return round(100 * sum(minutes[name] for minutes in part) / whole, 1) if whole else 0.0

    return {
        "merged": len(rows), "from": min(row["mergedAt"] for row in rows), "to": max(row["mergedAt"] for row in rows),
        "median_minutes": round(median(totals), 1), "p90_minutes": round(_p90(totals), 1),
        "waits": {name: {
            "share_percent": share(waits, name), "middle_share_percent": share(middle, name),
            "median_minutes": round(median(minutes[name] for minutes in waits), 1),
        } for name in WAITS},
    }


def _query(text: str) -> Mapping[str, Any] | None:
    result = GitHubClient().request("POST", "graphql", payload={"query": text, "variables": {}}, fresh=True)
    if result.error == "github_rate_limited":
        raise ReadFailed("GitHub's limit is reached; run it again later")
    if result.error or result.stale or not isinstance(result.value, dict) or result.value.get("errors"):
        return None
    data: Mapping[str, Any] | None = result.value.get("data")
    return data


def _newest(repo: str, count: int) -> list[int]:
    """The numbers of the last *count* merged pull requests, newest merge first."""
    listed: dict[int, str] = {}
    after = "null"
    for _ in range(_PAGES):
        data = _query(_LIST % (json.dumps(f"repo:{repo} is:pr is:merged sort:updated-desc"), after))
        if data is None:
            raise ReadFailed("the list of merged pull requests could not be read")
        found = data["search"]
        listed |= {node["number"]: node["mergedAt"] for node in found["nodes"]}
        newest = sorted(listed, key=lambda number: (listed[number], number), reverse=True)[:count]
        # A merge updates its pull request, so whatever is not listed yet merged before the oldest update listed.
        if len(listed) >= found["issueCount"] or (
            len(newest) == count and found["nodes"] and found["nodes"][-1]["updatedAt"] < listed[newest[-1]]
        ):
            return newest
        if not found["pageInfo"]["hasNextPage"]:
            break
        after = json.dumps(found["pageInfo"]["endCursor"])
    raise ReadFailed(f"GitHub's list does not prove which {count} changes merged last; try a smaller --count")


def read(repo: str, count: int) -> list[Mapping[str, Any]]:
    """The last *count* merged pull requests of *repo* with their whole history, newest merge first."""
    owner, name = repo.split("/")

    def ask(fields: str) -> Mapping[str, Any] | None:
        data = _query(f'{{repository(owner:"{owner}",name:"{name}"){{{fields}}}}}')
        return data and data["repository"]

    def details(part: Sequence[int]) -> list[Mapping[str, Any]]:
        found = ask(" ".join(f"p{number}:pullRequest(number:{number}){{{_DETAIL}}}" for number in part))
        if found is not None:
            return [found[f"p{number}"] for number in part]
        if len(part) == 1:
            raise ReadFailed(f"pull request {part[0]} could not be read")
        return [row for number in part for row in details([number])]

    def whole(row: Mapping[str, Any]) -> Mapping[str, Any]:
        number, commits = row["number"], row["commits"]
        if row["comments"]["pageInfo"]["hasNextPage"] or row["timelineItems"]["pageInfo"]["hasNextPage"]:
            raise ReadFailed(f"the history of pull request {number} does not fit in one answer")
        nodes, page = commits["nodes"], commits["pageInfo"]
        while page["hasPreviousPage"]:
            before = json.dumps(page["startCursor"])
            found = ask(f"p:pullRequest(number:{number}){{commits(last:20,before:{before}){_COMMITS}}}")
            if found is None:
                raise ReadFailed(f"the commits of pull request {number} could not be read")
            nodes, page = found["p"]["commits"]["nodes"] + nodes, found["p"]["commits"]["pageInfo"]
        return {**row, "commits": {"nodes": nodes}}

    # One query at a time: parallel ones reach GitHub's short-term limit, which then holds every caller of this host.
    numbers = _newest(repo, count)
    rows = [whole(row) for at in range(0, len(numbers), _BATCH) for row in details(numbers[at: at + _BATCH])]
    if not any(_heads(repo, row) for row in rows):
        raise ReadFailed("no pull request with a CI Gate run found")
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Where merged pull requests spend the time from opened to merged.")
    parser.add_argument("--repo", required=True, help="GitHub owner/name")
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT, help=f"last merged changes to read (default {DEFAULT_COUNT})")
    parser.add_argument("--json", action="store_true", help="print the numbers as JSON")
    args = parser.parse_args(argv)
    if not REPOSITORY_SLUG.fullmatch(args.repo):
        parser.error("--repo must be a GitHub owner/name")
    if args.count < 1:
        parser.error("--count must be at least 1")
    try:
        result = report(args.repo, read(args.repo, args.count))
    except ReadFailed as exc:
        parser.exit(1, f"landing_time: {exc}\n")
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"{args.repo}: last {result['merged']} merged changes, {result['from']} to {result['to']}")
    print(f"opened to merged: median {result['median_minutes']:.0f} min, p90 {result['p90_minutes']:.0f} min")
    print(f"{'wait':9}{'all':>7}{'middle 40%':>12}{'median':>10}")
    for name, row in result["waits"].items():
        print(f"{name:9}{row['share_percent']:6.0f}%{row['middle_share_percent']:11.0f}%{row['median_minutes']:6.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

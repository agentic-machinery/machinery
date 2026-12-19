"""Daily read-only issue-upkeep report over every fleet repository (#2205).

One pass reads every open issue of each fleet repository through the shared GitHub
client (and its budget) and writes one report with four sections, each row carrying
its evidence:

- ``duplicates``: an issue that states it duplicates another, or whose title or body
  text matches another open issue's;
- ``already_fixed``: an issue a merged pull request references (``closing_reference``
  when GitHub says that PR closes it, else ``merged_reference``);
- ``no_stream_epic``: an issue in no registered stream epic, or in more than one,
  with its assignees (``ownerless`` when it has none);
- ``stale``: an issue with no update for ``--stale-days`` days.

The report only reads GitHub. ``claude-cto`` closes or reassigns from it under core P4.
Registered stream epics are exempt from the first three sections. A repository whose
read failed is marked incomplete with a stable code, never reported as clean.

The daily run is the last ``ExecStart`` of ``learn-ukrainian-issue-quality-report.service``.
``GET /api/issues/upkeep`` serves the newest report.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery import state_paths
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.repo_root import product_root, state_root

SCHEMA = "issue-upkeep-report.v1"
REPORT_PREFIX = "issue-upkeep-"
DEFAULT_STALE_DAYS = 14
DEFAULT_TITLE_RATIO = 0.9
DEFAULT_BODY_OVERLAP = 0.8
# A body line shorter than this is template or prose glue, not evidence of the same issue.
MIN_BODY_LINE = 40
# Two issues must share at least this many distinctive body lines.
MIN_SHARED_LINES = 2
# A normalized title shorter than this matches too easily to be evidence.
MIN_TITLE_CHARS = 15
PAGE_SIZE = 50
TIMELINE_SIZE = 100
PAGE_LIMIT = 100
GRAPHQL_TIMEOUT_S = 60.0
EVIDENCE_CHARS = 200

# Pull requests that mention an issue, in timeline order; one page of them per issue read.
_TIMELINE = (
    f"timelineItems(first: {TIMELINE_SIZE}, after: $timeline, itemTypes: [CROSS_REFERENCED_EVENT]) {{"
    " pageInfo { hasNextPage endCursor } nodes { ... on CrossReferencedEvent { willCloseTarget"
    " source { __typename ... on PullRequest { number title merged mergedAt mergeCommit { oid }"
    " repository { nameWithOwner } } } } } }"
)
_ISSUES_QUERY = (
    "query($owner: String!, $name: String!, $after: String, $timeline: String) {"
    " repository(owner: $owner, name: $name) {"
    f" issues(states: [OPEN], first: {PAGE_SIZE}, after: $after, orderBy: {{field: CREATED_AT, direction: ASC}}) {{"
    " totalCount pageInfo { hasNextPage endCursor } nodes { number title body createdAt updatedAt"
    " assignees(first: 10) { nodes { login } } parent { number repository { nameWithOwner } }"
    f" {_TIMELINE} }} }} }} }}"
)
_TIMELINE_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $timeline: String) {"
    f" repository(owner: $owner, name: $name) {{ issue(number: $number) {{ {_TIMELINE} }} }} }}"
)
# Issue bodies are untrusted text. ``[ \t]*:?[ \t]*`` would be quadratic on a long blank run (the
# optional colon does not anchor the split); ``[ \t]*(?::[ \t]*)?`` is the same language and linear.
_DUPLICATE_STATEMENT = re.compile(
    r"(?ai:\bduplicate[sd]?(?:[ \t]+of\b)?|\bdup(?:e)?[ \t]+of\b|\bsame[ \t]+root[ \t]+cause[ \t]+as\b)"
    r"[ \t]*(?::[ \t]*)?(?:([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}))?#([0-9]{1,7})(?![0-9A-Za-z_])"
)
_NEGATION = re.compile(r"(?ai:\b(?:not|no|never|isn't|is not)[ \t]+(?:an?[ \t]+)?)$")
_WORD = re.compile(r"[^\w]+")


class ReadFailed(Exception):
    """A GitHub read failed; ``code`` is a stable reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _graphql(query: str, **variables: str | int) -> dict[str, Any]:
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in variables.items():
        # -F sends a typed integer; -f always a string.
        args += ["-F" if isinstance(value, int) else "-f", f"{name}={value}"]
    try:
        proc = github_client.run(args, capture_output=True, text=True, timeout=GRAPHQL_TIMEOUT_S, check=False)
    except github_client.GitHubRateLimited:
        raise ReadFailed("rate_limited") from None
    except (subprocess.TimeoutExpired, OSError):
        raise ReadFailed("forge_unavailable") from None
    if github_client.refusal_of(proc) is not None:  # the shared budget refused: a result, not an exception
        raise ReadFailed("rate_limited")
    try:
        document = json_depth.loads(proc.stdout or "", max_depth=512)
    except (ValueError, RecursionError):
        raise ReadFailed("forge_unavailable") from None
    data = document.get("data") if isinstance(document, dict) else None
    if proc.returncode != 0 or not isinstance(data, dict) or document.get("errors"):
        raise ReadFailed("forge_unavailable")
    return data


def _obj(value: object) -> dict[str, Any]:
    """A GraphQL object, ``{}`` for null; any other shape is an invalid response, never a crash."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReadFailed("invalid_response")
    return value


def _pull_request(source: object) -> dict[str, Any] | None:
    if not isinstance(source, dict) or source.get("__typename") != "PullRequest":
        return None
    repository = _obj(source.get("repository")).get("nameWithOwner")
    number = source.get("number")
    if type(number) is not int or not isinstance(repository, str):
        raise ReadFailed("invalid_response")
    commit = source.get("mergeCommit") or {}
    return {
        "repository": repository,
        "number": number,
        "title": str(source.get("title") or ""),
        "merged": source.get("merged") is True,
        "merged_at": source.get("mergedAt"),
        "merge_commit": commit.get("oid") if isinstance(commit, dict) else None,
    }


def _timeline_page(timeline: object) -> tuple[list[dict[str, Any]], str | None]:
    """The pull requests of one timeline page and the cursor of the next page (``None`` at the end)."""
    if not isinstance(timeline, dict) or not isinstance(timeline.get("nodes"), list):
        raise ReadFailed("invalid_response")
    references = []
    for event in timeline["nodes"]:
        pull = _pull_request(event.get("source")) if isinstance(event, dict) else None
        if pull is not None:
            references.append({**pull, "will_close": event.get("willCloseTarget") is True})
    info = _obj(timeline.get("pageInfo"))
    if not info.get("hasNextPage"):
        return references, None
    cursor = info.get("endCursor")
    if not isinstance(cursor, str) or not cursor:
        raise ReadFailed("invalid_response")
    return references, cursor


def _issue(node: object, owner: str, name: str) -> dict[str, Any]:
    if not isinstance(node, dict) or type(node.get("number")) is not int:
        raise ReadFailed("invalid_response")
    updated, created = node.get("updatedAt"), node.get("createdAt")
    if not isinstance(updated, str) or not isinstance(created, str):
        raise ReadFailed("invalid_response")
    references, cursor = _timeline_page(node.get("timelineItems"))
    for _ in range(PAGE_LIMIT):
        if cursor is None:
            break
        data = _graphql(_TIMELINE_QUERY, owner=owner, name=name, number=node["number"], timeline=cursor)
        page, cursor = _timeline_page(_obj(_obj(data.get("repository")).get("issue")).get("timelineItems"))
        references.extend(page)
    else:
        raise ReadFailed("page_limit")
    parent = node.get("parent")
    return {
        "number": node["number"],
        "title": str(node.get("title") or ""),
        "body": str(node.get("body") or ""),
        "created_at": created,
        "updated_at": updated,
        "assignees": sorted(
            a["login"] for a in (_obj(node.get("assignees")).get("nodes") or ())
            if isinstance(a, dict) and isinstance(a.get("login"), str)
        ),
        "parent": (
            {"number": parent.get("number"), "repository": _obj(parent.get("repository")).get("nameWithOwner")}
            if isinstance(parent, dict) else None
        ),
        "references": references,
    }


def read_open_issues(slug: str) -> list[dict[str, Any]]:
    """Every open issue of ``slug`` with its merged-PR cross references; ``ReadFailed`` when not exact."""
    owner, _, name = slug.partition("/")
    issues: list[dict[str, Any]] = []
    after = ""
    for _ in range(PAGE_LIMIT):
        variables = {"owner": owner, "name": name}
        if after:
            variables["after"] = after
        connection = _obj(_graphql(_ISSUES_QUERY, **variables).get("repository")).get("issues")
        if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
            raise ReadFailed("invalid_response")
        issues.extend(_issue(node, owner, name) for node in connection["nodes"])
        info = _obj(connection.get("pageInfo"))
        if not info.get("hasNextPage"):
            if connection.get("totalCount") != len(issues) or len({i["number"] for i in issues}) != len(issues):
                raise ReadFailed("listing_count_mismatch")
            return issues
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise ReadFailed("invalid_response")
        after = cursor
    raise ReadFailed("page_limit")


def _registry_roots(slug: str) -> dict[str, list[int]] | None:
    from lu_machinery.ci import check_issue_task_quality as checker

    return checker.registry_for(slug)


def stream_membership(repo: Any) -> tuple[set[int], dict[int, str], set[int]] | None:
    """``(roots, problems, members)`` for a repository with its own stream roots, from the canonical
    membership audit (the issue-quality report's reads): its registered roots, each open issue in no stream
    epic (``no_stream_epic``) or in more than one (``ambiguous_stream``), and every issue with exactly one
    stream. ``None`` for a repository without roots (``lu_machinery/config/issue_streams.yaml``).
    """
    from lu_machinery.ci import check_issue_task_quality as checker
    from lu_machinery.orchestration import issue_stream_audit as audit

    registry = _registry_roots(repo.github)
    if not registry:
        return None
    report = (
        checker.live_audit(repo.github, registry, root=product_root())
        if repo.default else audit.run_audit(repo=repo.github)
    )
    if not isinstance(report, dict) or report.get("membership_complete") is False or report.get("incomplete_nodes"):
        raise ReadFailed("membership_audit_incomplete")
    problems = {row["number"]: "no_stream_epic" for row in report.get("orphans") or ()}
    problems.update({row["number"]: "ambiguous_stream" for row in report.get("multi_homed") or ()})
    members = {
        int(number) for number, entry in (report.get("effective_membership") or {}).items()
        if isinstance(entry, dict) and entry.get("unique_stream") is True
    }
    return {n for numbers in registry.values() for n in numbers}, problems, members


def inherited_problems(
    listed: list[dict[str, Any]], index: dict[tuple[str, int], dict[str, Any]], members: set[tuple[str, int]],
) -> dict[int, str]:
    """``no_stream_epic`` for each issue of a repository without roots whose native parent chain never
    reaches a registered root or a member of an audited stream. The chain is followed through the open
    issues read in this run; a closed or unread ancestor ends it.
    """
    def inherits(issue: dict[str, Any]) -> bool:
        parent, seen = issue["parent"], set()
        while parent and isinstance(parent.get("repository"), str) and type(parent.get("number")) is int:
            key = (parent["repository"].casefold(), parent["number"])
            if key in members:
                return True
            if key in seen:  # a parent cycle is no membership
                return False
            seen.add(key)
            parent = (index.get(key) or {}).get("parent")
        return False

    return {issue["number"]: "no_stream_epic" for issue in listed if not inherits(issue)}


def _normal_title(title: str) -> str:
    return " ".join(_WORD.sub(" ", title.casefold()).split())


def _body_lines(body: str) -> dict[str, str]:
    """Normalized distinctive line -> its original text."""
    lines: dict[str, str] = {}
    for raw in body.splitlines():
        text = raw.strip().lstrip("#>*-+ ").strip()
        key = " ".join(_WORD.sub(" ", text.casefold()).split())
        if len(key) >= MIN_BODY_LINE:
            lines.setdefault(key, text[:EVIDENCE_CHARS])
    return lines


def _ref(issue: dict[str, Any]) -> dict[str, Any]:
    return {"repository": issue["repository"], "number": issue["number"], "title": issue["title"]}


def find_duplicates(issues: list[dict[str, Any]], *, title_ratio: float, body_overlap: float) -> list[dict[str, Any]]:
    """Duplicate pairs with evidence: the issue that states it duplicates another, else the newer of a pair."""
    by_key = {(i["repository"].casefold(), i["number"]): i for i in issues}
    rows: dict[tuple, dict[str, Any]] = {}

    def add(dup: dict, target: dict, kind: str, evidence: dict) -> None:
        # A stated duplicate keeps its stated direction; a matched pair names the newer issue.
        if kind != "stated" and (dup["created_at"], dup["number"]) < (target["created_at"], target["number"]):
            dup, target = target, dup
        key = (dup["repository"], dup["number"], target["repository"], target["number"])
        row = rows.setdefault(key, {"issue": _ref(dup), "duplicate_of": _ref(target), "evidence": []})
        row["evidence"].append({"kind": kind, **evidence})

    for issue in issues:
        for match in _DUPLICATE_STATEMENT.finditer(issue["body"]):
            if _NEGATION.search(issue["body"][max(0, match.start() - 16):match.start()]):
                continue  # "not a duplicate of #N" is evidence against
            target = by_key.get(((match.group(1) or issue["repository"]).casefold(), int(match.group(2))))
            if target is not None and target is not issue:
                add(issue, target, "stated", {"text": match.group(0)})

    titles = [(_normal_title(i["title"]), i) for i in issues]
    for index, (left, a) in enumerate(titles):
        if len(left) < MIN_TITLE_CHARS:
            continue
        for right, b in titles[index + 1:]:
            if len(right) < MIN_TITLE_CHARS:
                continue
            matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
            if matcher.real_quick_ratio() >= title_ratio and matcher.quick_ratio() >= title_ratio:
                ratio = matcher.ratio()
                if ratio >= title_ratio:
                    add(a, b, "title", {"ratio": round(ratio, 3), "text": [a["title"], b["title"]]})

    lines = [(_body_lines(i["body"]), i) for i in issues]
    holders: dict[str, list[int]] = {}
    for index, (distinct, _) in enumerate(lines):
        for key in distinct:
            holders.setdefault(key, []).append(index)
    shared: dict[tuple[int, int], list[str]] = {}
    for key, owners in holders.items():
        if len(owners) == 2:  # a line in three or more issues is boilerplate, not evidence
            shared.setdefault((owners[0], owners[1]), []).append(key)
    for (left_index, right_index), keys in shared.items():
        (left_lines, a), (right_lines, b) = lines[left_index], lines[right_index]
        # Against the longer body: siblings cut from one template share part of it, duplicates nearly all.
        overlap = len(keys) / max(len(left_lines), len(right_lines))
        if len(keys) >= MIN_SHARED_LINES and overlap >= body_overlap:
            add(a, b, "body", {"overlap": round(overlap, 3), "text": [left_lines[k] for k in sorted(keys)[:3]]})
    return sorted(rows.values(), key=lambda r: (r["issue"]["repository"], r["issue"]["number"]))


def _days(now: datetime, stamp: str) -> float:
    return (now - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() / 86400


def build_report(
    *,
    stale_days: int = DEFAULT_STALE_DAYS,
    title_ratio: float = DEFAULT_TITLE_RATIO,
    body_overlap: float = DEFAULT_BODY_OVERLAP,
    now: datetime | None = None,
) -> dict[str, Any]:
    from lu_machinery.orchestration import fleet_repos

    now = now or datetime.now(UTC)
    repos = fleet_repos.load_fleet_repos()
    coverage: dict[str, dict[str, Any]] = {}
    listings: dict[str, list[dict[str, Any]]] = {}
    problems: dict[str, dict[int, str] | None] = {}
    roots_by_repo: dict[str, set[int]] = {}
    members: set[tuple[str, int]] = set()
    audits_complete = True
    for key, repo in sorted(repos.items()):
        codes: list[str] = []
        coverage[key] = {"repository": repo.github, "open_total": None, "incomplete_codes": codes}
        try:
            repo = replace(repo, github=fleet_repos.resolve_active_fleet_repo(key, repos=repos).active_github)
            coverage[key]["repository"] = repo.github
            listed = read_open_issues(repo.github)
        except fleet_repos.FleetRepoError:
            codes.append("repository_resolution_failed")
            audits_complete = False  # its issues and roots are missing from every inherited chain
            continue
        except ReadFailed as exc:
            codes.append(exc.code)
            audits_complete = False
            continue
        coverage[key]["open_total"] = len(listed)
        for issue in listed:
            issue["repository"] = repo.github
        listings[key] = listed
        problems[key] = None
        try:
            membership = stream_membership(repo)
            if membership is None:
                problems[key] = {}  # decided below from the parent chains
            else:
                roots, problems[key], audited = membership
                roots_by_repo[repo.github] = roots
                members.update((repo.github.casefold(), n) for n in roots | audited)
        except ReadFailed as exc:
            codes.append(exc.code)
        except github_client.GitHubRateLimited:
            codes.append("rate_limited")
        except Exception:  # the audit's own failure classes; never leak its diagnostics
            codes.append("membership_audit_incomplete")
        audits_complete = audits_complete and problems[key] is not None
    index = {(i["repository"].casefold(), i["number"]): i for listed in listings.values() for i in listed}
    membership_rows: list[dict[str, Any]] = []
    for key, listed in listings.items():
        slug = coverage[key]["repository"]
        found = problems[key]
        if found == {} and slug not in roots_by_repo:
            # No roots of its own: membership is inherited through native parents from an audited stream,
            # so every repository must have been read and every audit complete.
            if not audits_complete or not members:
                coverage[key]["incomplete_codes"].append("membership_audit_incomplete")
                continue
            found = inherited_problems(listed, index, members)
        for issue in listed:
            reason = (found or {}).get(issue["number"])
            if reason and issue["number"] not in roots_by_repo.get(slug, set()):
                membership_rows.append({
                    **_ref(issue), "reason": reason, "assignees": issue["assignees"],
                    "ownerless": not issue["assignees"], "parent": issue["parent"],
                })
    for entry in coverage.values():
        entry["incomplete_codes"] = sorted(set(entry["incomplete_codes"]))
    issues = [i for listed in listings.values() for i in listed]

    candidates = [i for i in issues if i["number"] not in roots_by_repo.get(i["repository"], set())]
    fixed = []
    for issue in candidates:
        merged = [r for r in issue["references"] if r["merged"]]
        if merged:
            closing = any(r["will_close"] for r in merged)
            last_merge = max(r["merged_at"] or "" for r in merged)
            fixed.append({
                **_ref(issue),
                "evidence": "closing_reference" if closing else "merged_reference",
                # Someone touched the issue after its last referencing PR merged (often a note of work left).
                "updated_after_last_merge": issue["updated_at"] > last_merge,
                "pull_requests": [
                    {k: r[k] for k in ("repository", "number", "title", "merged_at", "merge_commit", "will_close")}
                    for r in sorted(merged, key=lambda r: (not r["will_close"], r["merged_at"] or ""))
                ],
            })
    fixed.sort(key=lambda r: (
        r["evidence"] != "closing_reference", r["updated_after_last_merge"], r["repository"], r["number"]))
    stale = sorted(
        (
            {**_ref(i), "updated_at": i["updated_at"], "days_idle": int(_days(now, i["updated_at"]))}
            for i in issues if _days(now, i["updated_at"]) >= stale_days
        ),
        key=lambda r: r["updated_at"],
    )
    sections = {
        "duplicates": find_duplicates(candidates, title_ratio=title_ratio, body_overlap=body_overlap),
        "already_fixed": fixed,
        "no_stream_epic": sorted(membership_rows, key=lambda r: (r["repository"], r["number"])),
        "stale": stale,
    }
    return {
        "schema": SCHEMA,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "settings": {"stale_days": stale_days, "title_ratio": title_ratio, "body_overlap": body_overlap},
        "coverage": "complete" if not any(c["incomplete_codes"] for c in coverage.values()) else "incomplete",
        "repositories": coverage,
        "counts": {name: len(rows) for name, rows in sections.items()},
        **sections,
    }


def write_report(report: dict[str, Any], day: str, *, root: Path | None = None) -> Path:
    """Atomically replace today's report in shared ``batch_state/reports``; mode 0600 (private-repo text)."""
    directory = state_paths.reports_dir(state_root(root))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{REPORT_PREFIX}{day}.json"
    descriptor, temporary = tempfile.mkstemp(prefix=f".{REPORT_PREFIX}", suffix=".json", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(report, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return path


def read_latest(reports: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """The newest persisted report under ``reports`` with its age, or ``{"status": "no-report"}``."""
    names = sorted(
        p.name for p in reports.glob(f"{REPORT_PREFIX}*.json")
        if re.fullmatch(rf"{REPORT_PREFIX}\d{{4}}-\d{{2}}-\d{{2}}\.json", p.name)
    ) if reports.is_dir() else []
    if not names:
        return {"status": "no-report"}
    try:
        report = json_depth.loads((reports / names[-1]).read_text(encoding="utf-8"), max_depth=512)
        generated = datetime.strptime(report["generated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {"status": "unreadable", "file": names[-1]}
    age = ((now or datetime.now(UTC)) - generated).total_seconds()
    # A daily report older than a day and a few hours means the timer did not run.
    return {**report, "status": "ok", "age_s": int(age), "report_outdated": age > timedelta(hours=26).total_seconds()}


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.hygiene.issue_upkeep",
        description=(
            "Write the daily read-only issue-upkeep report for every fleet repository: likely duplicates,\n"
            "already-fixed, no-stream-epic and stale open issues, each row with its evidence. No GitHub writes."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -I -m lu_machinery.hygiene.issue_upkeep\n"
            "  .venv/bin/python -I -m lu_machinery.hygiene.issue_upkeep --stale-days 30\n"
            "Outputs: batch_state/reports/issue-upkeep-<UTC date>.json (replaced on rerun); prints the counts.\n"
            "Read it through GET /api/issues/upkeep (local callers only).\n"
            "Exit codes: 0 = written, every repository complete; 1 = written with incomplete coverage\n"
            "(codes per repository) or not written; 2 = invalid usage.\n"
            "Related: #2205, learn-ukrainian-issue-quality-report.service (daily run)."
        ),
    )
    parser.add_argument("--stale-days", type=int, default=DEFAULT_STALE_DAYS,
                        help=f"Days without an update that make an issue stale (default: {DEFAULT_STALE_DAYS})")
    parser.add_argument("--title-ratio", type=float, default=DEFAULT_TITLE_RATIO,
                        help=f"Normalized title similarity that marks a duplicate, 0-1 (default: {DEFAULT_TITLE_RATIO})")
    parser.add_argument("--body-overlap", type=float, default=DEFAULT_BODY_OVERLAP,
                        help=f"Share of the longer body's distinctive lines two issues must share, 0-1 (default: {DEFAULT_BODY_OVERLAP})")
    args = parser.parse_args(argv)
    if args.stale_days < 1 or not 0 < args.title_ratio <= 1 or not 0 < args.body_overlap <= 1:
        parser.error("--stale-days must be >= 1; --title-ratio and --body-overlap must be in (0, 1]")
    try:
        report = build_report(
            stale_days=args.stale_days,
            title_ratio=args.title_ratio,
            body_overlap=args.body_overlap,
            now=now,
        )
        path = write_report(report, date.fromisoformat(report["generated_at"][:10]).isoformat())
    except Exception as exc:  # name the class only: issue text and paths stay out of the journal
        print(f"issue upkeep: report not written ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(json.dumps({
        "report": path.name,
        "coverage": report["coverage"],
        "counts": report["counts"],
        "incomplete": {k: v["incomplete_codes"] for k, v in report["repositories"].items() if v["incomplete_codes"]},
    }, sort_keys=True))
    return 0 if report["coverage"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())

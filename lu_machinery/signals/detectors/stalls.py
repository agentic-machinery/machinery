"""Ownership-plan stall detectors (#3195): work that stopped between two owners.

Each detector reports a stall as soon as its condition holds. The case's own age is the clock:
``escalate_after_s`` in ``signals.yaml`` says how long it may stay open before the first alarm.
A subject names the state it is waiting in, so any movement ends that case and starts a new clock.

A reading's ``detail`` carries the Fleet recipients: ``owner`` and, when the task record names one,
``deputy``. A source that cannot be read is ``UNKNOWN``, never clear.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Any

from lu_machinery.common import github_client
from lu_machinery.common.task_store_paths import tasks_dir as default_tasks_dir
from lu_machinery.dispatcher.placement import PlacementConfiguration
from lu_machinery.fleet.pr_identity import ACTIVE_TASK_STATUSES
from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT
from lu_machinery.fleet_comms.paths import default_plane_root
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.orchestration import merge_queue_keeper, pr_ownership
from lu_machinery.orchestration.fleet_repos import load_fleet_repos, resolve_active_fleet_repo
from lu_machinery.orchestration.stalled_work import MAX_AGE_DAYS, REVIEW_STATUS_FIELD, owner_lanes, review_status
from lu_machinery.orchestration.task_record_store import iter_task_record_stats, locate_task_record, read_task_record
from lu_machinery.orchestration.validate_fleet_taxonomy import load_validated_assignments
from lu_machinery.release_cut import BUMP_TITLE
from lu_machinery.signals.types import DetectorOutput, ReadingStatus, SignalReading, SignalSpec

GraphQL = Callable[[str], Mapping[str, Any]]

_TICKET = re.compile(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9][0-9]*)")
_BUMP = re.compile(re.escape(BUMP_TITLE).replace(r"\{released\}", r"\S+").replace(r"\{next\}", r"\S+"))
_OPEN_PRS = (
    "pullRequests(states: OPEN, first: 100) { totalCount nodes { number title isDraft headRefName headRefOid"
    " labels(first: 20) { totalCount nodes { name } } mergeQueueEntry { state }"
    " commits(last: 1) { nodes { commit { statusCheckRollup { state }"
    f" {REVIEW_STATUS_FIELD} }} }} }} }} }}"
)
_LATEST_RELEASE = (
    "latestRelease { tagName releaseAssets(first: 20) { nodes { name digest } }"
    ' tag { compare(headRef: "main") { commits(first: 100) { nodes { messageHeadline } } } } }'
)


class SourceUnreadable(RuntimeError):
    """A stall source answered nothing usable, so its state is unknown."""


def _graphql(query: str) -> Mapping[str, Any]:
    result = github_client.GitHubClient().request("POST", "graphql", payload={"query": query}, fresh=True)
    # GitHub answers null for a repository or number that does not exist, and the rest of the answer stands.
    errors = result.value["errors"] if result.reason == "graphql_errors" else []
    absent_only = bool(errors) and all(isinstance(row, Mapping) and row.get("type") == "NOT_FOUND" for row in errors)
    document = result.value if absent_only else result.require_fresh()
    if not isinstance(document, Mapping) or not isinstance(document.get("data"), Mapping):
        raise SourceUnreadable("github_answer_incomplete")
    data: Mapping[str, Any] = document["data"]
    return data


# Two detectors read the open PRs in one tick. The tick is one process, so the second reuses the answer.
_open_prs_read: tuple[float, list[tuple[str, Mapping[str, Any]]]] | None = None


def _open_pull_requests(spec: SignalSpec, graphql: GraphQL | None) -> list[tuple[str, Mapping[str, Any]]]:
    """Every open PR of every registered repository as ``(owner/name, node)``."""
    global _open_prs_read
    max_age = spec.freshness.max_age_s if spec.freshness is not None else 0
    if graphql is None and _open_prs_read is not None and time.monotonic() - _open_prs_read[0] < max_age:
        return _open_prs_read[1]
    repos = load_fleet_repos()
    slugs = [resolve_active_fleet_repo(key, repos=repos).active_github for key in repos]
    fields = []
    for index, slug in enumerate(slugs):
        owner, name = slug.split("/", 1)
        fields.append(f'r{index}: repository(owner: "{owner}", name: "{name}") {{ {_OPEN_PRS} }}')
    data = (graphql or _graphql)("query { " + " ".join(fields) + " }")
    found: list[tuple[str, Mapping[str, Any]]] = []
    for index, slug in enumerate(slugs):
        connection = data[f"r{index}"]["pullRequests"]
        if len(connection["nodes"]) != connection["totalCount"]:
            raise SourceUnreadable("open_pull_requests_truncated")
        found.extend((slug, node) for node in connection["nodes"])
    if graphql is None:
        _open_prs_read = (time.monotonic(), found)
    return found


def _lanes() -> dict[str, str]:
    """Every lane slot and the recipient that answers for it. The CTO reads one inbox whatever slot holds the seat."""
    areas = load_validated_assignments()["assignments"].values()
    cto_slots = {slot for area in areas if area["driver_agent_type"] == "cto" for slot in area["slots"]}
    return {name: DURABLE_CTO_RECIPIENT if slot in cto_slots else slot for name, slot in owner_lanes().items()}


def _record(tasks_dir: Path, task_id: object) -> Mapping[str, Any] | None:
    if not isinstance(task_id, str) or not task_id or "/" in task_id:
        return None
    path = locate_task_record(tasks_dir, task_id)
    return read_task_record(path) if path is not None else None


def _seat(tasks_dir: Path, name: object, lanes: Mapping[str, str]) -> str | None:
    """The seat that answers for ``name`` now: a lane slot, a running task, else whoever started that task."""
    seen: set[str] = set()
    while isinstance(name, str) and name and name not in seen:
        if name == DURABLE_CTO_RECIPIENT or name in lanes:
            return lanes.get(name, name)
        seen.add(name)
        record = _record(tasks_dir, name)
        if record is None:
            return None
        if record.get("status") in ACTIVE_TASK_STATUSES:
            return name
        name = record.get("initiator")
    return None


def _people(tasks_dir: Path, record: Mapping[str, Any] | None, lanes: Mapping[str, str]) -> dict[str, str]:
    """``owner`` and ``deputy`` recipients of a task record; the initiator owns a record that names no owner."""
    if record is None:
        return {}
    owner = _seat(tasks_dir, record.get("owner"), lanes) or _seat(tasks_dir, record.get("initiator"), lanes)
    deputy = _seat(tasks_dir, record.get("deputy"), lanes)
    people = {"owner": owner} if owner else {}
    if deputy and deputy != owner:
        people["deputy"] = deputy
    return people


def _branch_record(tasks_dir: Path, node: Mapping[str, Any]) -> Mapping[str, Any] | None:
    branch = node["headRefName"]
    record = _record(tasks_dir, branch.rsplit("/", 1)[-1])
    if record is None or branch not in (record.get("worktree_branch"), record.get("publish_branch")):
        return None
    return record


def _states(node: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """The head commit's CI state and recorded review state."""
    commit = node["commits"]["nodes"][0]["commit"]
    return (commit["statusCheckRollup"] or {}).get("state"), review_status(commit)


def _waiting(slug: str, node: Mapping[str, Any], record: Mapping[str, Any] | None, custody: Mapping[str, Any]) -> bool:
    """Whether someone wrote down what this PR waits for: a note, a hold or recorded decision custody."""
    if record is not None and record.get("waiting_for"):
        return True
    # An unreadable label list is not a hold.
    return merge_queue_keeper._hold(node) is True or pr_ownership.decision_custody(
        custody.get(pr_ownership.pr_key(slug, node["number"]))
    )


def _output(spec: SignalSpec, readings: Iterable[SignalReading], now: datetime) -> DetectorOutput:
    found = tuple(readings)
    return DetectorOutput(spec.id, found or (SignalReading("_all", ReadingStatus.CLEAR, "nothing_stalled", observed_at=now),))


def _unreadable(spec: SignalSpec, now: datetime, exc: Exception) -> DetectorOutput:
    reading = SignalReading(
        "_source", ReadingStatus.UNKNOWN, "stall_source_unreadable", evidence_ref=f"error:{type(exc).__name__}", observed_at=now,
    )
    return DetectorOutput(spec.id, (reading,), source_unknown=True, unknown_reason="stall_source_unreadable")


_READ_ERRORS = (
    OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, IndexError, sqlite3.Error,
)

# Placed workers can also ask with a "question:" message. An expired or failed delivery was never read.
_QUESTION_CANDIDATES = """
    FROM authority_deliveries AS d JOIN comms_messages AS m ON m.message_id = d.message_id
    WHERE d.created_at >= ? AND m.kind IN ('question', 'message', 'request')
      AND (d.state <> 'acknowledged' OR m.kind = 'question' OR ltrim(m.body_inline) LIKE 'question:%')
"""
# One bound list keeps interleaved deliveries together even with more senders than SQLite variables.
# A coordinator's session answers as "<seat>-<session id>".
_NO_REPLY = """
    AND m.sender IN (SELECT value FROM json_each(?))
    AND NOT EXISTS (
        SELECT 1 FROM authority_deliveries AS a JOIN comms_messages AS r ON r.message_id = a.message_id
        WHERE a.recipient = m.sender AND a.created_at >= d.created_at
          AND (r.in_reply_to = m.message_id OR r.sender = d.recipient
               OR substr(r.sender, 1, length(d.recipient) + 1) = d.recipient || '-')
    )
"""


def detect_unanswered_questions(
    spec: SignalSpec, *, now: datetime, thresholds: Mapping[str, Any] | None = None,
    tasks_dir: Path | None = None, database: Path | None = None,
) -> DetectorOutput:
    """Report unanswered questions from running workers, one reading per asked seat.

    A missing sender record means nobody is waiting. A damaged one makes the source
    unknown only if the question is still unanswered.
    """
    _ = thresholds
    try:
        tasks = tasks_dir or default_tasks_dir()
        since = (now - timedelta(days=MAX_AGE_DAYS)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with contextlib.closing(open_readonly(database or default_plane_root() / "comms.sqlite3")) as conn:
            conn.execute("BEGIN")  # Both reads must see the same deliveries and replies.
            records: dict[str, Mapping[str, Any] | Exception] = {}
            for (sender,) in conn.execute("SELECT DISTINCT m.sender " + _QUESTION_CANDIDATES, (since,)):
                try:
                    record = _record(tasks, sender)
                    if record is None or record.get("status") not in ACTIVE_TASK_STATUSES:
                        continue  # Nobody is waiting for this answer any more.
                    records[sender] = record
                except _READ_ERRORS as exc:
                    records[sender] = exc  # An answered question must not make the source unknown.

            rows = conn.execute(
                "SELECT m.message_id, m.sender, d.recipient " + _QUESTION_CANDIDATES + _NO_REPLY,
                (since, json.dumps(list(records))),
            ).fetchall()
        lanes = _lanes()
        readings = []
        for message_id, sender, recipient in rows:
            asker = records[sender]
            if isinstance(asker, Exception):
                return _unreadable(spec, now, asker)
            # The seat that was asked answers first, then the asker's own coordinator.
            people = _people(tasks, asker, lanes)
            asked = _seat(tasks, recipient, lanes)
            if asked and asked != people.get("owner"):
                people = {"owner": asked, **({"deputy": people["owner"]} if "owner" in people else {})}
            readings.append(SignalReading(
                # One case per asked seat. The ledger holds 256 characters, and only the sender may be cut.
                f"question {message_id} to {recipient} from {sender}"[:256],  # not-a-parameter: ledger column width
                ReadingStatus.BREACHED, "worker_question_unanswered", observed_at=now, detail=people,
            ))
        return _output(spec, readings, now)
    except _READ_ERRORS as exc:
        return _unreadable(spec, now, exc)


def _pull_request_stalls(
    spec: SignalSpec, now: datetime, tasks: Path, graphql: GraphQL | None, custody_path: Path | None,
) -> Iterable[tuple[str, Mapping[str, Any], dict[str, str]]]:
    """Open PRs that carry no waiting note, with the people who answer for each."""
    lanes = _lanes()
    custody = pr_ownership.load(custody_path or pr_ownership.state_path())["handoffs"]
    for slug, node in _open_pull_requests(spec, graphql):
        record = _branch_record(tasks, node)
        if not _waiting(slug, node, record, custody):
            yield slug, node, _people(tasks, record, lanes)


def detect_approved_not_queued(
    spec: SignalSpec, *, now: datetime, thresholds: Mapping[str, Any] | None = None,
    tasks_dir: Path | None = None, graphql: GraphQL | None = None, custody_path: Path | None = None,
) -> DetectorOutput:
    """An open PR is approved at its head and green, and nobody put it in the merge queue."""
    _ = thresholds
    try:
        tasks = tasks_dir or default_tasks_dir()
        readings = [
            SignalReading(
                f"{slug}#{node['number']}@{node['headRefOid'][:12]}", ReadingStatus.BREACHED, "approved_not_queued",
                observed_at=now, detail=people,
            )
            for slug, node, people in _pull_request_stalls(spec, now, tasks, graphql, custody_path)
            if not node["isDraft"] and node["mergeQueueEntry"] is None and _states(node) == ("SUCCESS", "SUCCESS")
        ]
        return _output(spec, readings, now)
    except _READ_ERRORS as exc:
        return _unreadable(spec, now, exc)


def _latest_release(graphql: GraphQL | None) -> Mapping[str, Any] | None:
    owner, name = resolve_active_fleet_repo("machinery").active_github.split("/", 1)
    data = (graphql or _graphql)(f'query {{ m: repository(owner: "{owner}", name: "{name}") {{ {_LATEST_RELEASE} }} }}')
    release: Mapping[str, Any] | None = data["m"]["latestRelease"]
    return release


def detect_merged_not_released(
    spec: SignalSpec, *, now: datetime, thresholds: Mapping[str, Any] | None = None, graphql: GraphQL | None = None,
) -> DetectorOutput:
    """Machinery ``main`` holds a merged change that the newest release does not. The release's own bump is not one."""
    _ = thresholds
    try:
        release = _latest_release(graphql)
        headlines = [row["messageHeadline"] for row in release["tag"]["compare"]["commits"]["nodes"]] if release else []
        readings = [SignalReading(
            f"machinery merges after {release['tagName']}", ReadingStatus.BREACHED, "merged_not_released", observed_at=now,
        )] if release and any(not _BUMP.match(headline) for headline in headlines) else []
        return _output(spec, readings, now)
    except _READ_ERRORS as exc:
        return _unreadable(spec, now, exc)


def _peer_wheels() -> dict[str, object]:
    """Each configured peer server's installed wheel digest, as the peer reports it."""
    placement = PlacementConfiguration.load()
    return {name: placement.hands(name).hello()["wheel_sha256"] for name in placement.servers}


def detect_released_not_installed(
    spec: SignalSpec, *, now: datetime, thresholds: Mapping[str, Any] | None = None, graphql: GraphQL | None = None,
    installed: Callable[[], str] | None = None, peer_wheels: Callable[[], Mapping[str, object]] | None = None,
) -> DetectorOutput:
    """The newest machinery release is not what this server, or a configured peer, runs."""
    _ = thresholds
    try:
        release = _latest_release(graphql)
        if release is None:
            return _output(spec, (), now)
        tag = release["tagName"]
        wheel = f"lu_machinery-{tag.removeprefix('v')}-py3-none-any.whl"
        digest = next(row["digest"] for row in release["releaseAssets"]["nodes"] if row["name"] == wheel)
        behind = [] if (installed or _installed_version)() == tag.removeprefix("v") else ["main"]
        behind += [name for name, sha in (peer_wheels or _peer_wheels)().items() if f"sha256:{sha}" != digest]
        return _output(spec, [
            SignalReading(f"machinery {tag} on {server}", ReadingStatus.BREACHED, "released_not_installed", observed_at=now)
            for server in behind
        ], now)
    except (*_READ_ERRORS, StopIteration) as exc:
        return _unreadable(spec, now, exc)


def _installed_version() -> str:
    return distribution_version("lu-machinery")


def _merged_tickets(tasks: Path, now: datetime) -> dict[tuple[str, str, int], Mapping[str, Any]]:
    """Tickets whose worker merged a change lately, each with the record of its latest merge."""
    latest: dict[tuple[str, str, int], tuple[datetime, Mapping[str, Any]]] = {}
    oldest = now - timedelta(days=MAX_AGE_DAYS)
    for path, entry in iter_task_record_stats(tasks, include_archive=False):
        if entry is not None and entry.st_mtime < oldest.timestamp():
            continue  # Not written since, so it names no later merge.
        try:
            record = read_task_record(path)
        except (OSError, ValueError):
            continue  # One damaged record is stalled_work's finding, and must not blind this one.
        merged_at, ticket = (record.get("delivery_merged_at"), record.get("ticket")) if record else (None, None)
        match = _TICKET.fullmatch(ticket) if isinstance(ticket, str) else None
        if record is None or not isinstance(merged_at, str) or match is None:
            continue
        merged = datetime.fromisoformat(merged_at)
        key = (match[1], match[2], int(match[3]))
        if merged >= oldest and (key not in latest or merged > latest[key][0]):
            latest[key] = (merged, record)
    return {key: record for key, (_, record) in latest.items()}


def detect_no_movement(
    spec: SignalSpec, *, now: datetime, thresholds: Mapping[str, Any] | None = None,
    tasks_dir: Path | None = None, graphql: GraphQL | None = None, custody_path: Path | None = None,
) -> DetectorOutput:
    """The catch-all: an open PR that does not change, or a merged ticket nobody has shown working.

    A ticket closes only with evidence, so one that is still open after its change merged is not shown working.
    """
    _ = thresholds
    try:
        tasks = tasks_dir or default_tasks_dir()
        readings = []
        for slug, node, people in _pull_request_stalls(spec, now, tasks, graphql, custody_path):
            state = json.dumps([node["headRefOid"], node["isDraft"], node["mergeQueueEntry"], *_states(node)])
            readings.append(SignalReading(
                f"{slug}#{node['number']} open in state {hashlib.sha256(state.encode()).hexdigest()[:12]}",
                ReadingStatus.BREACHED, "open_without_movement", observed_at=now, detail=people,
            ))
        lanes = _lanes()
        tickets = {key: record for key, record in _merged_tickets(tasks, now).items() if not record.get("waiting_for")}
        if tickets:
            issue = "{{ issueOrPullRequest(number: {}) {{ ... on Issue {{ state repository {{ nameWithOwner }} }} }} }}"
            data = (graphql or _graphql)("query { " + " ".join(
                f't{index}: repository(owner: "{owner}", name: "{name}") {issue.format(number)}'
                for index, (owner, name, number) in enumerate(tickets)
            ) + " }")
            for index, ((_owner, _name, number), record) in enumerate(tickets.items()):
                found = (data[f"t{index}"] or {}).get("issueOrPullRequest") or {}  # a mistyped ticket names nothing
                if found.get("state") == "OPEN":
                    readings.append(SignalReading(
                        f"{found['repository']['nameWithOwner']}#{number} merged", ReadingStatus.BREACHED, "merged_not_shown_working",
                        observed_at=now, detail=_people(tasks, record, lanes),
                    ))
        return _output(spec, readings, now)
    except _READ_ERRORS as exc:
        return _unreadable(spec, now, exc)


__all__ = [
    "detect_approved_not_queued",
    "detect_merged_not_released",
    "detect_no_movement",
    "detect_released_not_installed",
    "detect_unanswered_questions",
]

"""Keeper admission/revocation cases ported from the product suite for F2."""

from __future__ import annotations

import contextlib
import json
import subprocess
import zipfile
from collections.abc import Collection, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.ci.deploy_paths import DeployPaths
from lu_machinery.orchestration import integration_sweep as sweep
from lu_machinery.orchestration import merge_queue_keeper as keeper
from lu_machinery.orchestration.integration_sweep import Verdict
from lu_machinery.review.record_cf_verdict import build_comment
from tests.helpers.product_tree import configured_roots as configured_roots

HEAD_A = "a" * 40
HEAD_B = "b" * 40



@pytest.fixture(autouse=True)
def product_policy(monkeypatch: pytest.MonkeyPatch, configured_roots) -> None:
    """Return the keeper policy, read through the hermetic product tree."""
    from lu_machinery.orchestration import fleet_repos

    policy = DeployPaths(
        content_path_prefixes=("curriculum/",),
        site_code_path_exceptions=frozenset(),
        site_code_path_prefixes=("site/",),
    )
    product = Path(configured_roots.product)

    def load(product_root: Path | None = None) -> DeployPaths:
        if product_root != product:
            raise AssertionError("deploy policy was not read from the hermetic product tree")
        return policy

    monkeypatch.setattr(sweep, "load_deploy_paths", load)
    real_catalog = fleet_repos.load_fleet_repos()
    fixture_catalog = {
        **real_catalog,
        "unit-public": fleet_repos.FleetRepo(
            key="unit-public",
            github="unit/public",
            local_name="unit-public",
            role="public-monorepo",
            default=False,
            admission_policy=fleet_repos.POLICY_REL,
        ),
        "unit-private-infra": fleet_repos.FleetRepo(
            key="unit-private-infra",
            github="unit/private-infra",
            local_name="unit-private-infra",
            role="private-infra",
            default=False,
        ),
    }
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda *_a, **_kw: fixture_catalog)


def pr(**changes: Any) -> dict[str, Any]:
    row = {
        "id": "PR_node_42",
        "number": 42,
        "title": "A change",
        "isDraft": False,
        "headRefOid": HEAD_A,
        "isCrossRepository": False,
        "baseRefName": "main",
        "isInMergeQueue": False,
        "mergeStateStatus": "CLEAN",
        "autoMergeRequest": None,
        "labels": {"totalCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []},
    }
    row.update(changes)
    return row


def checks(head: str = HEAD_A, conclusion: str = "success", status: str = "completed") -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "head_sha": head,
            "status": status,
            "conclusion": conclusion,
            "started_at": "2026-09-23T00:00:00Z",
        }
        for name in ("CI Gate", "Analyze (python)")
    ]


def recovery_comment(head: str = HEAD_A) -> dict[str, Any]:
    data = {
        "pr": 42,
        "head": head,
        "run_id": 123,
        "job_ids": [456],
        "tested_sha": "c" * 40,
        "queue_group_diff": {"base_sha": "d" * 40, "head_sha": "c" * 40, "paths": ["scripts/earlier-pr.py", "scripts/this-pr.py"]},
        "failure_evidence": "Runner outage in linked job log",
        "unrelated_to_diff": "Runner failed before checkout",
    }
    return {
        "id": 789,
        "body": "<!-- ci-recovery-evidence " + json.dumps(data) + " -->",
        "user": {"login": "driver"},
        "author_association": "MEMBER",
    }


class FakeGitHub:
    root = Path.cwd()
    repository = "github.com/unit/public"

    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.row = row or pr()
        self.fresh = dict(self.row)
        self.fresh["state"] = "OPEN"
        self.fresh["labels"] = []
        self.check_rows = checks(self.row["headRefOid"])
        self.queue_enabled = True
        self.remaining = 3000
        self.membership_result = True
        self.comments_rows: list[dict[str, Any]] = [
            recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", self.row["headRefOid"]),
            recovery_comment(self.row["headRefOid"]),
        ]
        self.actions: list[tuple[str, Any]] = []
        self.fail_removal = False
        self.removal_read_failure = False
        self.events: list[dict[str, Any]] = []
        self.run_rows: list[dict[str, Any]] = []
        self.job_rows: list[dict[str, Any]] = []
        self.squash: bool | None = False
        self.files = ["scripts/example.py"]

    def squash_blocked(self, number: int, head: str) -> bool | None:
        self.actions.append(("squash-read", (number, head)))
        return self.squash

    def branch_names(self) -> set[str]:
        return {self.row["baseRefName"]}

    def snapshot(self, branches: set[str]) -> dict[str, Any]:
        return {
            "prs": [self.row],
            "queues": {self.row["baseRefName"]: self.queue_enabled},
            "remaining": self.remaining,
            "cost": 10,
        }

    def identity(self) -> str:
        return "driver"

    def comments(self, number: int) -> list[dict[str, Any]]:
        return list(self.comments_rows)

    def pr_file_rows(self, number: int) -> list[dict[str, Any]]:
        return [{"filename": path, "status": "modified"} for path in self.files]

    def pr_files(self, number: int) -> list[str]:
        return keeper.pr_file_paths(self.pr_file_rows(number))

    def checks(self, head: str) -> list[dict[str, Any]]:
        return self.check_rows

    def current(self, number: int) -> dict[str, Any]:
        return self.fresh

    def enqueue(self, number: int, head: str) -> None:
        if self.row.get("isInMergeQueue") is True:
            self.actions.append(("cleanup", (number, head)))
            return
        self.actions.append(("enqueue", (number, head)))

    def membership(self, number: int) -> bool:
        return self.membership_result

    def dequeue(self, node_id: str) -> None:
        self.actions.append(("dequeue", node_id))
        if self.fail_removal:
            raise keeper.KeeperError("remove failed")

    def disarm(self, number: int) -> None:
        self.actions.append(("disarm", number))

    def comment(self, number: int, body: str) -> None:
        self.actions.append(("comment", body))
        self.comments_rows.append({"body": body, "user": {"login": "driver"}})

    def timeline(self, number: int) -> list[dict[str, Any]]:
        return self.events

    def created_at(self, number: int) -> str:
        return "2026-09-01T00:00:00Z"

    def runs(self, since: str) -> list[dict[str, Any]]:
        return self.run_rows

    def jobs(self, run_id: int) -> list[dict[str, Any]]:
        return self.job_rows


def run(
    fake: FakeGitHub, path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str = "APPROVED", *, apply: bool = True
) -> tuple[list[str], bool]:
    reason = "comments-unavailable" if verdict == "unknown" else None
    monkeypatch.setattr(keeper, "lookup_verdict", lambda comments, head, login, **_: Verdict(verdict, reason=reason))
    monkeypatch.setattr(keeper, "_ever_approved", lambda comments, login: verdict == "APPROVED")
    return keeper.run(fake, path, apply=apply)


def mutations(fake: FakeGitHub) -> list[str]:
    return [kind for kind, _ in fake.actions if kind not in {"squash-read", "cleanup"}]


def recorded(verdict: str, started: str, head: str = HEAD_A, *, review_mode: str = "cross_family") -> dict[str, Any]:
    return {
        "body": build_comment(
            sha=head,
            task_id="review",
            started=started,
            verdict=verdict,
            model="gpt-6.1-sol",
            family="openai",
            reply="VERDICT: " + verdict,
            review_mode=review_mode,
        ),
        "user": {"login": "driver"},
        "author_association": "MEMBER",
        "created_at": "2026-09-23T13:00:00Z",
        "updated_at": "2026-09-23T13:00:00Z",
    }


def _keeper_comment(fake: FakeGitHub) -> str:
    bodies = [body for kind, body in fake.actions if kind == "comment"]
    assert len(bodies) == 1
    return bodies[0]


def test_queued_with_cf_at_head_is_kept(tmp_path: Path) -> None:
    fake = FakeGitHub(pr(isInMergeQueue=True))
    fake.check_rows.extend([
        {"name": "Reject negated closing references", "head_sha": HEAD_A,
         "status": "completed", "conclusion": "failure"},
    ])
    fake.comments_rows = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00")]
    path = tmp_path / "state.json"
    lines, failed = keeper.run(fake, path, apply=True)
    assert not failed
    assert mutations(fake) == []
    assert ("cleanup", (42, HEAD_A)) not in fake.actions
    assert "reason=ready" in lines[0]
    assert not any("revoked" in line for line in lines)
    assert json.loads(path.read_text())["queued"]["42"] == HEAD_A


def test_drafts_and_held_prs_cost_no_read_beyond_the_snapshot(tmp_path: Path) -> None:
    """Defect class: a run's length grows with open PRs that cannot enter the queue (#3379)."""
    held = {"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [{"name": "hold"}]}
    fake = FakeGitHub()
    rows = [pr(number=n, id=f"PR_{n}", **({"isDraft": True} if n % 2 else {"labels": held})) for n in range(100, 200)]
    fake.snapshot = lambda branches: {  # type: ignore[method-assign]
        "prs": [*rows, fake.row], "queues": {"main": True}, "remaining": 3000, "cost": 10,
    }
    read: list[int] = []

    def counted(original: Any) -> Any:
        return lambda number: (read.append(number), original(number))[1]

    for name in ("comments", "pr_file_rows", "current", "timeline"):
        setattr(fake, name, counted(getattr(fake, name)))
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"queued": {}, "approved": {"100": HEAD_A}, "ejections": {f"101:{HEAD_A}": [7]}}))

    lines, failed = keeper.run(fake, path, apply=True)

    assert not failed and ("enqueue", (42, HEAD_A)) in fake.actions
    assert set(read) == {42, 101}  # 101 still owes the report of its queue exit
    assert sum("reason=hold" in line for line in lines) == 50 and sum("reason=draft" in line for line in lines) == 50
    assert json.loads(path.read_text())["approved"]["100"] == HEAD_A
    read.clear()
    keeper.run(fake, path, apply=True)
    assert set(read) == {42}  # reported once, then as cheap as the others


class SlowGitHub(FakeGitHub):
    """Many approved, green pull requests on a GitHub that takes ``seconds`` for each answer."""

    def __init__(self, numbers: range, *, seconds: float = 0.0, drafts: range = range(0)) -> None:
        super().__init__()
        self.now, self.seconds, self.read = 0.0, seconds, []
        self.ends = float("inf")
        self.rows = {n: pr(number=n, id=f"PR_{n}", headRefOid=f"{n:040x}") for n in reversed(numbers)}
        self.rows |= {n: pr(number=n, id=f"PR_{n}", isDraft=True) for n in reversed(drafts)}

    def _answer(self, value: Any) -> Any:
        self.now = min(self.now + self.seconds, self.ends)
        if self.now == self.ends:
            raise keeper.KeeperError("GitHub request timed out")
        return value

    @contextlib.contextmanager
    def time_limit(self, seconds: float) -> Iterator[None]:
        self.ends = self.now + seconds
        try:
            yield
        finally:
            self.ends = float("inf")

    def snapshot(self, branches: set[str]) -> dict[str, Any]:
        rows = [dict(row) for row in self.rows.values()]
        return self._answer({"prs": rows, "queues": {"main": True}, "remaining": 5000, "cost": 1})

    def comments(self, number: int) -> list[dict[str, Any]]:
        if number not in self.read:
            self.read.append(number)
        return self._answer([recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", f"{number:040x}")])

    def pr_file_rows(self, number: int) -> list[dict[str, Any]]:
        return self._answer(super().pr_file_rows(number))

    def checks(self, head: str) -> list[dict[str, Any]]:
        return self._answer(checks(head))

    def timeline(self, number: int) -> list[dict[str, Any]]:
        return self._answer([])

    def current(self, number: int) -> dict[str, Any]:
        return self._answer({**self.rows[number], "state": "OPEN", "labels": []})

    def enqueue(self, number: int, head: str) -> None:
        self.rows[number]["isInMergeQueue"] = self._answer(True)

    def pass_(self, path: Path) -> tuple[list[int], float]:
        """The pull requests one ``--apply`` pass read, and how long it took."""
        self.read, started = [], self.now
        keeper.run(self, path, apply=True, clock=lambda: self.now)
        return self.read, self.now - started


def test_slow_github_ends_the_pass_in_time_and_the_next_one_goes_on(tmp_path: Path) -> None:
    """Defect class: with many open PRs or slow answers a pass outlives its time limit and starts over (#3379)."""
    fake = SlowGitHub(range(1, 41), seconds=2.0, drafts=range(41, 101))
    path = tmp_path / "state.json"
    # Since the last pass 1 left the queue and 3 came back into it. Both take priority over 40.
    old, left, back = "b" * 40, fake.rows[1]["headRefOid"], fake.rows[3]["headRefOid"]
    fake.rows[3]["isInMergeQueue"] = True
    path.write_text(json.dumps({
        "queued": {"1": left, "3": old}, "observed": "2026-09-23T12:00:00+00:00", "approved": {"2": old},
        "ejection_alerts": {f"3:{back}": "2026-09-23T11:00:00+00:00"},
    }))

    read, seconds = fake.pass_(path)
    state = json.loads(path.read_text())
    assert read[:2] == [3, 1] and list(state["ejection_alerts"]) == [f"1:{left}"]  # an exit is reported at once
    read = read[2:]
    assert seconds <= 180 and read == list(range(40, 40 - len(read), -1)) and 3 < len(read) < 38
    assert state["resume_at"] == read[-1] - 1 and set(state["queued"]) == {"3", *map(str, read)}
    assert state["queued"]["3"] == back and state["approved"]["2"] == old

    seen = [3, 1, *read]
    while len(seen) < 40:
        read, seconds = fake.pass_(path)
        assert seconds <= 180 and read[0] == seen[-1] - 1
        seen += [number for number in read if number not in seen]
    assert seen == [3, 1, *range(40, 3, -1), 2]
    assert all(fake.rows[n]["isInMergeQueue"] for n in range(2, 41))
    fake.seconds = 0.0
    assert len(fake.pass_(path)[0]) == 40 and "resume_at" not in json.loads(path.read_text())


def test_partial_pass_prints_every_change_of_a_pull_request_it_read(tmp_path: Path) -> None:
    """Defect class: the journal keeps an old line of a PR, so its return to that state is never printed (#3379)."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"queued": {}}))
    held, ready, other = "#1 held: hold", "#1 remains queued", "#2 held: hold"
    printed = [
        keeper.quiet_for_journal(path, lines, full_pass=False)
        for lines in ([held, other], [ready], [ready], [held], [other])
    ]
    assert printed == [[held, other], [ready], [], [held], []]


@pytest.mark.parametrize("seconds", [2.0, 25.0])
def test_apply_run_ends_within_three_minutes_and_keeps_its_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: float
) -> None:
    """Defect class: one PR with several slow answers, or the ownership check, outlives the run's time limit (#3379)."""
    fake = SlowGitHub(range(1, 102), seconds=seconds)
    pass_ = keeper.run
    monkeypatch.setattr(keeper, "run", lambda *args, **kwargs: pass_(*args, **kwargs, clock=lambda: fake.now))
    monkeypatch.setattr(keeper, "GitHub", lambda *_args: fake)
    monkeypatch.setattr(keeper, "time_limit", fake.time_limit)
    monkeypatch.setattr(keeper.pr_ownership, "keeper_tick", lambda: fake._answer(([], False)))
    argv = ["--apply", "--repo", PRIVATE_REPO, "--repo-root", str(tmp_path), "--state-file", str(tmp_path / "state.json"),
            "--lock-file", str(tmp_path / "lock")]

    read: list[int] = []
    for _ in range(3):
        started, fake.read = fake.now, []
        keeper.main(argv)
        assert fake.now - started <= 180
        read += fake.read
    assert read == list(range(101, 101 - len(read), -1)) and len(read) >= 3  # each run went on where the last one ended


def test_every_pull_request_is_read_when_a_pass_has_time_for_one(tmp_path: Path) -> None:
    """Defect class: the next pass starts at another PR than the saved one when the list is not in order (#3379)."""
    fake = SlowGitHub(range(1, 5), seconds=float(keeper.READ_SECONDS))
    fake.rows = {number: fake.rows[number] for number in (3, 4, 2, 1)}
    path = tmp_path / "state.json"
    assert [fake.pass_(path)[0] for _ in range(5)] == [[3], [4], [2], [1], [4]]


class SlowTransport:
    """The real client on a GitHub that takes 0.42 s for each request, as measured on the service (#3198).

    ``hangs`` maps an approved pull request to the request that never answers; the others wait for a review.
    """

    workflow_runs = range(11)  # one head's check rows come from this many Actions runs

    def __init__(self, monkeypatch: pytest.MonkeyPatch, numbers: range, *, hangs: dict[int, str], unreadable: int = 0) -> None:
        self.now, self.ends = 0.0, float("inf")
        self.numbers, self.hangs, self.unreadable = numbers, hangs, unreadable
        self.queued: Collection[int] = ()
        self.accepted: Collection[int] = ()  # in the queue although their enqueue never answered
        self.takes = {"read-queue-snapshot": 6.42}  # measured: the open list and one query for the queue and merge states
        self.listed: range | None = self.workflow_runs  # the ones the list of a head's runs has; None is no answer
        self.conclusion = "success"
        self.sent: list[tuple[str, int, float]] = []
        self.events: set[int] = set()
        clock = type("Clock", (datetime,), {"now": lambda tz=None: datetime(2026, 9, 24, tzinfo=tz) + timedelta(seconds=self.now)})
        fakes = {"request_run": self.request_run, "time_limit": self.time_limit, "_emit_ci_result": self.emit, "datetime": clock}
        for name, fake in fakes.items():
            monkeypatch.setattr(keeper, name, fake)

    @contextlib.contextmanager
    def time_limit(self, seconds: float) -> Iterator[None]:
        outer, self.ends = self.ends, self.now + seconds
        try:
            yield
        finally:
            self.ends = outer

    def request_run(self, request: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        verb = " ".join(request[1:3]) if isinstance(request, list) else request.verb
        fields = {} if isinstance(request, list) else request.fields
        sha = str(fields.get("sha", ""))
        number = int(request[3]) if verb == "pr view" else int(sha, 16) if sha else fields.get("number", 0)
        self.sent.append((verb, number, self.now))
        # An enqueue is many requests of the publisher, so no single request limit ends it.
        limit = float("inf") if verb == "pr-merge" else kwargs["timeout"]
        took = limit if self.hangs.get(number) == verb else self.takes.get(verb, 0.42)
        if self.now + took >= self.ends or took >= limit:
            self.now = min(self.now + took, self.ends)
            raise subprocess.TimeoutExpired("gh", took)
        self.now += took
        if (verb == "read-comments" and number == self.unreadable) or (verb == "read-head-runs" and self.listed is None):
            return subprocess.CompletedProcess([], 1, "", "HTTP 502")
        return subprocess.CompletedProcess([], 0, json.dumps(self.answer(verb, number)), "")

    def emit(self, gh: Any, number: int, _head: str, rows: list[Any], _seen: Any) -> str:
        """The event writer: a head's first event costs the three reads of its jobs, tested commit and message."""
        with contextlib.suppress(keeper.KeeperError):
            for _ in range(3 if rows and number not in self.events else 0):
                gh.call(keeper.Request("read-labels", repo=gh.repository, number=number))
            self.events.update([number] if rows else [])
            return "written" if rows else "pending"
        return "error: KeeperError"

    def run_row(self, number: int) -> dict[str, Any]:
        return {"id": number, "head_sha": f"{number // 100:040x}", "check_suite_id": 5, "workflow_id": 1 + number % 100}

    def answer(self, verb: str, number: int) -> Any:
        head = f"{number:040x}"
        if verb == "read-queue-snapshot":
            nodes = [pr(number=n, headRefOid=f"{n:040x}", isInMergeQueue=n in self.queued) for n in reversed(self.numbers)]
            found = {"nodes": nodes, "totalCount": len(nodes), "pageInfo": {"hasNextPage": False}}
            return {"data": {"rateLimit": {"remaining": 5000, "cost": 1}, "repository": {"q0": {}, "pullRequests": found}}}
        approval = recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", head)
        return {
            "pr list": [{"baseRefName": "main"}],
            "pr view": {**pr(number=number, headRefOid=head), "state": "OPEN"},
            "read-identity": {"login": "driver"},
            "read-comments": [[approval] if number in self.hangs else []],
            "read-pr-files": [[{"filename": "scripts/tool.py", "status": "modified", "additions": 1, "deletions": 0}]],
            "read-checks": [{"total_count": len(self.workflow_runs), "check_runs": [
                {**checks(head, self.conclusion)[0], "id": run + 1, "name": "CI Gate" if run == 0 else f"job {run}",
                 "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 5},
                 "details_url": f"https://github.com/unit/public/actions/runs/{number * 100 + run}/job/1"}
                for run in self.workflow_runs]}],
            "read-head-runs": [{"workflow_runs": [self.run_row(number * 100 + run) for run in self.listed or ()]}],
            "read-run": self.run_row(number),
            "read-membership": {"data": {"repository": {"pullRequest": {"isInMergeQueue": number in self.accepted}}}},
            "read-timeline": [[]], "read-labels": [[]], "read-pull": {}, "pr-comment": {"ok": True},
            "pr-dequeue": {"data": {"dequeuePullRequest": {"clientMutationId": None}}},
        }[verb]

    def pass_(self, path: Path) -> tuple[float, list[str]]:
        """One service run and its start: it has RUN_SECONDS, and the timer starts the next one on a full minute."""
        started = self.now = -(-self.now // 60) * 60
        self.ends = started + keeper.RUN_SECONDS
        gh = keeper.GitHub(path.parent, "github.com/unit/public")
        return started, keeper.run(gh, path, apply=True, clock=lambda: self.now)[0]


@pytest.mark.parametrize(
    ("quiet", "hangs", "queued"),
    [
        (0, {14: "pr-merge", 30: "read-comments", 45: "pr-merge", 60: "pr-merge", 75: "pr-merge"}, ()),
        (0, dict.fromkeys(range(76, 81), "read-comments"), range(76, 81)),
        (0, dict.fromkeys(range(77, 81), "pr-merge") | dict.fromkeys(range(74, 77), "read-comments"), range(74, 77)),
        (3, dict.fromkeys(range(76, 80), "pr-merge") | dict.fromkeys(range(73, 76), "read-comments"), range(73, 76)),
    ],
    ids=["enqueues", "queued", "both-first", "both-after-a-round"],
)
def test_every_pull_request_is_read_within_half_an_hour_beside_slow_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quiet: int, hangs: dict[int, str], queued: Collection[int]
) -> None:
    """Defect class: PRs whose publication proof or reads never end use up the runs, and the others wait (#3198)."""
    fake = SlowTransport(monkeypatch, range(1, 81), hangs={}, unreadable=20)
    path, printed = tmp_path / "state.json", []
    for _ in range(quiet):  # the slow ones come up after a round without any
        fake.pass_(path)
    fake.hangs, fake.queued = hangs, queued
    own: set[int] = set()  # the enqueues tried at the start of a run, with nearly all of it
    while fake.now < 5400:
        started, lines = fake.pass_(path)
        assert fake.now - started <= 180
        printed += lines
        own |= {n for verb, n, at in fake.sent if verb == "pr-merge" and started <= at < started + 20}
    for start in range(0, 3601, 180):
        read = {n for verb, n, at in fake.sent if verb == "read-comments" and start <= at < start + 1800}
        assert read == set(range(1, 81)), f"not read in the half hour from {start} s"
    assert {line.split()[0] for line in printed if " slow: " in line} == {f"#{number}" for number in hangs}
    assert own == {number for number, verb in hangs.items() if verb == "pr-merge"}
    assert fake.events == set(range(1, 81))


def test_new_slow_enqueues_do_not_keep_the_oldest_from_its_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: each new slow PR starts the wait of all again, so the oldest is never tried a second time (#3198)."""
    fake = SlowTransport(monkeypatch, range(1, 81), hangs={80: "pr-merge"})
    for number in range(81, 88):  # a new slow one with every third run
        for _ in range(3):
            fake.pass_(tmp_path / "state.json")
        fake.numbers = range(1, number + 1)
        fake.hangs[number] = "pr-merge"
    assert sum(verb == "pr-merge" and number == 80 for verb, number, _at in fake.sent) >= 2


@pytest.mark.parametrize("first", [True, False])
def test_an_enqueue_stopped_after_github_took_it_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: bool) -> None:
    """Defect class: a PR is in the queue, but no pass knows it, so its exit is never reported (#3198)."""
    fake, path = SlowTransport(monkeypatch, range(7, 8), hangs={7: "pr-merge"}), tmp_path / "state.json"
    fake.accepted, fake.takes["read-membership"] = [7], 3  # the run has time for one such read, not for two
    path.write_text(json.dumps({"queued": {}, "round_done": first}))
    _started, lines = fake.pass_(path)
    assert "#7 enqueued" in lines and list(json.loads(path.read_text())["queued"]) == ["7"]
    assert (fake.now > 2 * keeper.SLOW_SECONDS) is first  # only one long enqueue of a round has the rest of the run
    assert any("queue exit alerted" in line for line in fake.pass_(path)[1])


@pytest.mark.parametrize(("failing", "still_open"), [("read-checks", 1), ("read-checks", 8), ("read-labels", 1)])
def test_an_event_left_by_an_earlier_run_outlives_a_failed_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str, still_open: int) -> None:
    """Defect class: a ci.result event left for the next run is lost, or read for ever, when its reads fail (#3198)."""
    fake = SlowTransport(monkeypatch, range(still_open, still_open + 1), hangs={7: failing, 8: failing})
    path = tmp_path / "state.json"
    left = {f"{number}:{number:040x}": "2026-09-23T23:58:00+00:00" for number in (7, 8)}  # two minutes before the first pass
    path.write_text(json.dumps({"queued": {}, "ci_results": left}))
    fake.pass_(path)
    del fake.hangs[7]
    fake.pass_(path)
    assert 7 in fake.events and [item[0] for item in json.loads(path.read_text())["ci_results"]] == ["8"]
    fake.now = keeper.CI_RESULT_KEEP_SECONDS - 60  # a wait counted from the last try would keep it
    assert fake.pass_(path) and json.loads(path.read_text())["ci_results"] == {}


def test_a_failed_list_of_workflow_runs_does_not_keep_a_red_head_queued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: CI is unknown, and a red head stays queued, when only the list of its runs fails (#3198)."""
    fake = SlowTransport(monkeypatch, range(7, 8), hangs={7: "never"})
    fake.queued, fake.listed, fake.conclusion = [7], None, "failure"
    assert "#7 revoked: CI-red-CI Gate" in fake.pass_(tmp_path / "state.json")[1]


@pytest.mark.parametrize("unlisted", [0, 2])
def test_an_ordinary_pull_request_costs_one_request_for_all_its_workflow_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unlisted: int) -> None:
    """Defect class: each Actions run of a head costs a request, and the check read before a decision all again (#3198)."""
    fake = SlowTransport(monkeypatch, range(7, 8), hangs={})
    fake.listed = fake.workflow_runs[unlisted:]
    _started, lines = fake.pass_(tmp_path / "state.json")
    assert not any("FAILED" in line or "unknown" in line for line in lines)
    verbs = [verb for verb, _number, _at in fake.sent]
    assert (verbs.count("read-head-runs"), verbs.count("read-run")) == (1, unlisted)
    assert verbs.count("read-checks") == 2 and verbs.count("read-comments") == 2  # the evidence itself is read fresh


@pytest.mark.parametrize("damage", [{"slow": ["7"]}, {"slow": {"7": 5}}, {"slow_turn_at": 5}, {"ci_results": {"7": ""}}])
def test_a_malformed_slow_state_is_refused(tmp_path: Path, damage: dict[str, Any]) -> None:
    """Defect class: damaged data on slow pull requests or unwritten events ends every pass with a crash (#3198)."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"queued": {}, **damage}))
    with pytest.raises(keeper.KeeperError, match="keeper state malformed"):
        keeper._load(path)


def test_queued_without_cf_at_head_is_revoked(tmp_path: Path) -> None:
    fake = FakeGitHub(pr(isInMergeQueue=True))
    fake.comments_rows = []
    path = tmp_path / "state.json"
    lines, failed = keeper.run(fake, path, apply=True)
    assert not failed
    assert mutations(fake) == ["dequeue", "comment"]
    assert ("dequeue", "PR_node_42") in fake.actions
    assert "#42 revoked: needs-CF" in lines
    assert "reason=needs-CF" in lines[0]
    body = _keeper_comment(fake)
    assert body == (
        "Merge queue keeper: #42 was not queued because needs-CF.\n\n"
        f"<!-- mq-keeper head={HEAD_A} reason=needs-CF -->"
    )
    state = json.loads(path.read_text())
    assert "42" not in state["queued"]
    assert "drops" not in state
    assert f"42:{HEAD_A}" not in state.get("pending_comments", {})
    assert f"42:{HEAD_A}" not in state.get("squash_revoked", {})


def test_revocation_comment_ignores_scalar_user(tmp_path: Path) -> None:
    """A matching marker with a scalar user cannot suppress a revocation notice."""
    fake = FakeGitHub(pr(isInMergeQueue=True))
    marker = f"<!-- mq-keeper head={HEAD_A} reason=needs-CF -->"
    fake.comments_rows = [{"body": marker, "user": "driver"}]

    _, failed = keeper.run(fake, tmp_path / "state.json", apply=True)

    assert not failed
    assert mutations(fake) == ["dequeue", "comment"]
    assert _keeper_comment(fake).endswith(marker)


def test_queued_cf_only_at_old_head_is_revoked(tmp_path: Path) -> None:
    fake = FakeGitHub(pr(isInMergeQueue=True, headRefOid=HEAD_B))
    fake.fresh["headRefOid"] = HEAD_B
    fake.check_rows = checks(HEAD_B)
    fake.comments_rows = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", head=HEAD_A)]
    lines, failed = keeper.run(fake, tmp_path / "state.json", apply=True)
    assert not failed
    assert mutations(fake) == ["dequeue", "comment"]
    assert "#42 revoked: needs-CF" in lines
    assert "reason=needs-CF" in lines[0]
    body = _keeper_comment(fake)
    assert f"head={HEAD_B} reason=needs-CF" in body
    assert "was not queued because needs-CF." in body


def test_queued_recorded_rejection_revokes(tmp_path: Path) -> None:
    fake = FakeGitHub(pr(isInMergeQueue=True))
    fake.comments_rows = [
        recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00"),
        recorded("CHANGES_REQUESTED", "2026-09-23T12:00:01.000001+00:00"),
    ]
    approval = recorded("APPROVED", "2026-09-23T12:00:02.000001+00:00")
    approval.update(created_at="2026-09-23T13:10:00Z", updated_at="2026-09-23T13:10:00Z")
    fake.comments_rows.append(approval)
    lines, failed = keeper.run(fake, tmp_path / "state.json", apply=True)
    assert not failed
    assert ("dequeue", "PR_node_42") in fake.actions
    assert "CF-changes_requested" in lines[0]


def test_queued_recorded_approval_then_hold_revokes(tmp_path: Path) -> None:
    fake = FakeGitHub(pr(isInMergeQueue=True))
    fake.comments_rows = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00")]
    fake.fresh["labels"] = [{"name": "hold"}]
    keeper.run(fake, tmp_path / "state.json", apply=True)
    assert ("dequeue", "PR_node_42") in fake.actions


def test_queued_verdict_lookup_error_reports_without_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGitHub(pr(isInMergeQueue=True))
    monkeypatch.setattr(
        keeper, "lookup_verdict", lambda *args, **_: (_ for _ in ()).throw(keeper.KeeperError("lookup failed"))
    )
    lines, failed = keeper.run(fake, tmp_path / "state.json", apply=True)
    assert not failed
    assert mutations(fake) == []
    assert "reason=CF-unknown" in lines[0]


def test_queued_approval_then_unknown_marker_revokes(tmp_path: Path) -> None:
    fake = FakeGitHub(pr(isInMergeQueue=True))
    fake.comments_rows = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00")]
    path = tmp_path / "state.json"
    keeper.run(fake, path, apply=True)
    assert mutations(fake) == []
    assert ("cleanup", (42, HEAD_A)) not in fake.actions
    fake.comments_rows[0]["updated_at"] = "2026-09-23T13:00:01Z"
    keeper.run(fake, path, apply=True)
    assert ("dequeue", "PR_node_42") in fake.actions


def test_cf_unknown_lookup_failure_names_reason(tmp_path: Path) -> None:
    fake = FakeGitHub()

    def broken(number: int) -> list[dict[str, Any]]:
        raise keeper.KeeperError("comments unavailable")

    fake.comments = broken  # type: ignore[method-assign]
    lines, _failed = keeper.run(fake, tmp_path / "state.json", apply=False)
    assert lines[0].endswith(" cf-unknown=comments-unavailable comment=none")


def test_queued_stale_recorded_approval_is_revoked(tmp_path: Path) -> None:
    fake = FakeGitHub(pr(isInMergeQueue=True, headRefOid=HEAD_B))
    fake.check_rows = checks(HEAD_B)
    fake.comments_rows = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00")]
    lines, failed = keeper.run(fake, tmp_path / "state.json", apply=True)
    assert not failed
    assert ("dequeue", "PR_node_42") in fake.actions
    assert "#42 revoked: needs-CF" in lines
    assert "reason=needs-CF" in lines[0]


def test_enqueue_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub()
    lines, failed = run(fake, tmp_path / "state.json", monkeypatch)
    assert not failed
    assert mutations(fake) == ["enqueue"]
    assert fake.actions[0][1] == (42, HEAD_A)
    assert "#42 enqueued" in lines


def test_low_scoped_pair_cannot_replace_a_whole_head_non_author_approval(tmp_path: Path) -> None:
    """Scoped co-author reviews must never admit or keep a Low head queued."""
    for queued in (False, True):
        fake = FakeGitHub(pr(isInMergeQueue=queued))
        fake.files = ["tests/test_example.py"]
        whole = recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00")
        whole["body"] = build_comment(
            sha=HEAD_A, task_id="non-author", started="2026-09-23T12:00:00.000001+00:00",
            verdict="APPROVED", model="gpt-6.1-sol", family="openai",
            author_models=["gpt-6.1-sol"], reply="VERDICT: APPROVE",
        )
        fake.comments_rows = [whole]
        lines, failed = keeper.run(fake, tmp_path / f"whole-{queued}.json", apply=True)
        assert not failed
        assert "reason=ready" in lines[0]
        assert mutations(fake) == ([] if queued else ["enqueue"])

        fake = FakeGitHub(pr(isInMergeQueue=queued))
        fake.files = ["tests/test_example.py"]
        fake.comments_rows = []
        for family, model, scope in (
            ("openai", "gpt-6.1-sol", "c" * 40),
            ("anthropic", "claude-opus-5-5", "d" * 40),
        ):
            scoped = dict(whole)
            scoped["body"] = build_comment(
                sha=HEAD_A, task_id=f"co-author-{family}", started="2026-09-23T12:00:00.000001+00:00",
                verdict="APPROVED", model=model, family=family,
                author_models=["gpt-6.1-sol", "claude-opus-5-5"],
                scope_commits=[scope], reply="VERDICT: APPROVE",
            )
            fake.comments_rows.append(scoped)
        lines, failed = keeper.run(fake, tmp_path / f"scoped-{queued}.json", apply=True)
        assert not failed
        assert "reason=needs-CF" in lines[0]
        assert "enqueue" not in mutations(fake)
        assert ("dequeue" in mutations(fake)) is queued
        assert "42" not in json.loads((tmp_path / f"scoped-{queued}.json").read_text())["approved"]

        fake = FakeGitHub(pr(isInMergeQueue=queued))
        fake.comments_rows = [whole]
        lines, failed = keeper.run(fake, tmp_path / f"medium-{queued}.json", apply=True)
        assert not failed
        assert "reason=needs-CF" in lines[0]
        assert "enqueue" not in mutations(fake)
        assert ("dequeue" in mutations(fake)) is queued


def test_queued_security_pr_with_one_review_stays_queued(tmp_path: Path) -> None:
    """Defect class: the keeper revokes a security-sensitive PR that has its one review of record."""
    fake = FakeGitHub(pr(isInMergeQueue=True))
    fake.files = ["lu_machinery/publish/github.py"]
    fake.comments_rows = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00")]
    lines, failed = keeper.run(fake, tmp_path / "state.json", apply=True)
    assert not failed
    assert ("dequeue", "PR_node_42") not in fake.actions
    assert not any("revoked" in line for line in lines)


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("rejected", [False, True])
def test_machinery_carbon_debt_admission_preserves_rejections(tmp_path: Path, queued, rejected) -> None:
    """Defect class: machinery missing Carbon is revoked, or Carbon rejection is waived as debt."""
    fake = FakeGitHub(pr(isInMergeQueue=queued))
    fake.repository = "github.com/learn-ukrainian/machinery"
    fake.files = ["lu_machinery/publish/github.py"]
    if rejected:
        fake.comments_rows.append({
            **fake.comments_rows[0],
            "body": build_comment(
                sha=HEAD_A, task_id="review-carbon", started="2026-09-23T12:00:00.000001+00:00",
                verdict="CHANGES_REQUESTED", model="gemini-4-carbon-medium", family="google",
                reply="VERDICT: REQUEST_CHANGES", second_review=True, author_models=("gpt-6.1-sol",),
            ),
        })
    _lines, failed = keeper.run(fake, tmp_path / "state.json", apply=True)
    assert not failed
    if rejected:
        assert "enqueue" not in mutations(fake)
        assert ("dequeue" in mutations(fake)) is queued
    else:
        assert "dequeue" not in mutations(fake)
        assert ("enqueue" in mutations(fake)) is (not queued)


@pytest.mark.parametrize("queued", [False, True])
def test_fork_needs_recorded_review_at_each_queue_decision(tmp_path: Path, queued: bool) -> None:
    """Defect class: inconsistent fork review enforcement before and after queue admission."""
    fake = FakeGitHub(pr(isInMergeQueue=queued, isCrossRepository=True))
    fake.files = ["CHANGELOG.md"]
    fake.comments_rows = []
    lines, failed = keeper.run(fake, tmp_path / "fork.json", apply=True)
    assert not failed
    assert "reason=needs-CF" in lines[0]
    assert "enqueue" not in mutations(fake)
    assert ("dequeue" in mutations(fake)) is queued


def test_trivial_head_is_ready_without_verdict(tmp_path: Path) -> None:
    """Defect class: the keeper holds or dequeues a Trivial head for a review it does not need."""
    for queued in (False, True):
        fake = FakeGitHub(pr(isInMergeQueue=queued))
        fake.files = ["CHANGELOG.md"]
        fake.comments_rows = []
        lines, failed = keeper.run(fake, tmp_path / f"trivial-{queued}.json", apply=True)
        assert not failed
        assert "reason=ready" in lines[0]
        assert mutations(fake) == ([] if queued else ["enqueue"])
    # One non-Trivial file makes the whole head wait for its review again.
    fake = FakeGitHub(pr())
    fake.files = ["CHANGELOG.md", "scripts/example.py"]
    fake.comments_rows = []
    lines, failed = keeper.run(fake, tmp_path / "mixed.json", apply=True)
    assert not failed
    assert "reason=needs-CF" in lines[0]
    assert "enqueue" not in mutations(fake)
    # Unreadable evidence for a queued Trivial head removes it: no review status backs it in the queue gate.
    fake = FakeGitHub(pr(isInMergeQueue=True))
    fake.files = ["CHANGELOG.md"]
    malformed = recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00")
    malformed["body"] = malformed["body"].replace("verdict=APPROVED model", "verdict=MAYBE model")
    fake.comments_rows = [malformed]
    lines, failed = keeper.run(fake, tmp_path / "unknown.json", apply=True)
    assert "#42 revoked: CF-unknown" in "\n".join(lines)
    assert "dequeue" in mutations(fake)


def test_keeper_enqueue_pins_the_queue_landing_kind(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Defect class: a keeper enqueue on a base whose merge queue was turned off becomes a direct squash merge."""
    sent: list[Any] = []

    def request_run(request: Any, **kwargs: Any) -> Any:
        sent.append(request)
        return keeper.subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(keeper, "request_run", request_run)
    keeper.GitHub(tmp_path, "unit/public").enqueue(42, HEAD_A)
    assert [(request.verb, request.fields) for request in sent] == [
        ("pr-merge", {"repo": "unit/public", "number": 42, "match_head": HEAD_A, "expect_queue": "true"}),
    ]


# --- opt-in direct landing, CTO rules, closeout reconciliation & shared recovery ---

PRIVATE_REPO = "unit/private-infra"
BASE_SHA = "e" * 40
BASE_SHA_2 = "f" * 40


class DirectFakeGitHub(FakeGitHub):
    """Multi-PR fake supporting direct landing, base-branch CI runs, and post-merge reconciliation."""

    def __init__(self, rows: list[dict[str, Any]] | None = None, *, repository: str = PRIVATE_REPO) -> None:
        initial = rows if rows is not None else [pr()]
        super().__init__(initial[0] if initial else pr())
        self.repository = repository
        self.rows: list[dict[str, Any]] = list(initial)
        self.queue_enabled = False
        self.fresh_by_pr: dict[int, dict[str, Any]] = {
            row["number"]: {**row, "state": "OPEN", "labels": []} for row in self.rows
        }
        self.comments_by_pr: dict[int, list[dict[str, Any]]] = {
            row["number"]: [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", row["headRefOid"])]
            for row in self.rows
        }
        self.checks_by_head: dict[str, list[dict[str, Any]]] = {
            row["headRefOid"]: checks(row["headRefOid"]) for row in self.rows
        }
        self.files_by_pr: dict[int, list[str]] = {row["number"]: ["scripts/example.py"] for row in self.rows}
        self.file_rows_by_pr: dict[int, list[dict[str, Any]]] = {}
        self.blobs_by_ref: dict[tuple[str, str], str | None] = {}
        self.read_source_blob: Any = self._fake_read_source_blob
        self.base_heads: dict[str, str] = {"main": BASE_SHA}
        self.base_runs_by_sha: dict[str, list[dict[str, Any]]] = {
            BASE_SHA: [{
                "id": 9001,
                "workflow_id": 1,
                "name": "CI",
                "head_sha": BASE_SHA,
                "head_branch": "main",
                "event": "push",
                "status": "completed",
                "conclusion": "success",
                "updated_at": "2026-09-23T12:00:00Z",
            }],
        }
        self.direct_merge_error: Exception | None = None
        self.auto_merge_marks_merged = True

    def branch_names(self) -> set[str]:
        return {row["baseRefName"] for row in self.rows} or {"main"}

    def snapshot(self, branches: set[str]) -> dict[str, Any]:
        return {
            "prs": list(self.rows),
            "queues": {branch: self.queue_enabled for branch in branches},
            "remaining": self.remaining,
            "cost": 10,
        }

    def comments(self, number: int) -> list[dict[str, Any]]:
        return list(self.comments_by_pr.get(number, []))

    def pr_file_rows(self, number: int) -> list[dict[str, Any]]:
        if number in self.file_rows_by_pr:
            return [dict(row) for row in self.file_rows_by_pr[number]]
        return [{"filename": path, "status": "modified"} for path in self.files_by_pr.get(number, ["scripts/example.py"])]

    def _fake_read_source_blob(
        self,
        number: int,
        head: str,
        path: str,
        *,
        base_name: str | None = None,
        removed: bool = False,
    ) -> str | None:
        if (head, path) in self.blobs_by_ref:
            return self.blobs_by_ref[(head, path)]
        return ""

    def checks(self, head: str) -> list[dict[str, Any]]:
        return list(self.checks_by_head.get(head, []))

    def current(self, number: int) -> dict[str, Any]:
        return dict(self.fresh_by_pr[number])

    def direct_merge(self, number: int, head: str) -> None:
        self.actions.append(("direct-merge", (number, head)))
        if self.direct_merge_error is not None:
            raise self.direct_merge_error
        if self.auto_merge_marks_merged:
            self.fresh_by_pr[number]["state"] = "MERGED"
            self.rows = [row for row in self.rows if row["number"] != number]

    def re_enqueue(self, number: int, head: str, recovery_run_id: int) -> bool:
        self.actions.append(("re-enqueue", (number, head, recovery_run_id)))
        return False

    def branch_head(self, branch: str) -> str:
        if branch not in self.base_heads:
            raise keeper.KeeperError(f"base branch head unknown for {branch}")
        return self.base_heads[branch]

    def head_runs(self, sha: str) -> list[dict[str, Any]]:
        if sha not in self.base_runs_by_sha:
            raise keeper.KeeperError("base branch workflow runs incomplete")
        return list(self.base_runs_by_sha[sha])


def _direct_cfg(**overrides: Any) -> keeper.DirectLandingConfig:
    defaults: dict[str, Any] = {
        "repository": PRIVATE_REPO,
        "bases": frozenset({"main"}),
        "required_checks": ("CI Gate",),
    }
    defaults.update(overrides)
    return keeper.DirectLandingConfig(**defaults)


@pytest.mark.parametrize("mode", [["--apply"], ["--report", "--direct-land-repo", PRIVATE_REPO, "--direct-land-base", "main"]])
def test_three_failed_or_killed_runs_raise_one_alert_that_names_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: list[str]
) -> None:
    """Defect class: the keeper is killed on every run and nobody is told (#3379)."""
    sent: list[dict[str, Any]] = []
    inbox_down = False

    class Inbox:
        def __enter__(self) -> Inbox:
            if inbox_down:
                raise OSError("inbox down")
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def publish_message(self, **message: Any) -> None:
            sent.append(message)

    monkeypatch.setattr(keeper, "_alert_service", Inbox)
    monkeypatch.setattr(keeper.pr_ownership, "keeper_tick", lambda: ([], False))

    def scheduled_run(outcome: str) -> None:
        def one_pass(*_args: Any, **_kwargs: Any) -> tuple[list[str], bool]:
            if outcome == "killed":
                raise SystemExit("killed")
            return [], outcome == "failed"

        monkeypatch.setattr(keeper, "run", one_pass)
        argv = ["--repo", PRIVATE_REPO, "--repo-root", str(tmp_path), "--state-file", str(tmp_path / "state.json"),
                "--lock-file", str(tmp_path / "lock"), *mode]
        with contextlib.suppress(SystemExit):
            keeper.main(argv)

    for outcome in ("killed", "failed", "ok", "killed", "failed", "killed"):
        scheduled_run(outcome)
    assert sent == []  # the good run in between ended the first series
    for _ in range(3):
        scheduled_run("killed")
    assert len(sent) == 1 and sent[0]["recipients"] == ("claude-cto",)
    assert PRIVATE_REPO in sent[0]["body"] and "3 runs in a row failed or were killed" in sent[0]["body"]
    scheduled_run("ok")
    for _ in range(3):
        scheduled_run("failed")
    assert len(sent) == 1
    inbox_down = True
    scheduled_run("ok")  # the run after the third failure; its message outlives the good run
    assert len(sent) == 1
    inbox_down = False
    scheduled_run("ok")
    scheduled_run("ok")
    assert len(sent) == 2


def test_overlapping_report_cannot_clear_a_failing_scheduled_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A manual report that succeeds mid-tick must not erase the scheduled report's failure."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    state = tmp_path / "state.json"
    argv = [
        "--report", "--repo", PRIVATE_REPO, "--repo-root", str(tmp_path),
        "--direct-land-repo", PRIVATE_REPO, "--direct-land-base", "main",
        "--state-file", str(state), "--lock-file", str(tmp_path / "keeper.lock"),
    ]
    started, finish = Event(), Event()

    class Reports(DirectFakeGitHub):
        def snapshot(self, branches: set[str]) -> dict[str, Any]:
            if started.is_set():
                return super().snapshot(branches)
            started.set()
            assert finish.wait(timeout=10)
            raise keeper.KeeperError("scheduled snapshot failed")

    reports = Reports([pr(number=45, headRefOid=HEAD_A)])
    reports.comments_by_pr[45] = []
    reports.checks_by_head[HEAD_A] = checks(HEAD_A, conclusion="", status="in_progress")
    monkeypatch.setattr(keeper, "GitHub", lambda *_args: reports)
    with ThreadPoolExecutor(max_workers=1) as pool:
        scheduled = pool.submit(keeper.main, argv)
        try:
            assert started.wait(timeout=10)
            assert keeper.main(argv) == 0
        finally:
            finish.set()
        assert scheduled.result() == 1
    assert keeper._load(keeper._failed_runs_path(state)).get("failed_runs") == 1
    assert keeper.main(argv) == 0
    assert not keeper._failed_runs_path(state).exists()
    assert json.loads(state.read_text())["report_heads"]["45"] == HEAD_A


def test_direct_landing_dormant_by_default_and_cli_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: direct landing activates without explicit configuration or accepts mismatched flags."""
    fake = DirectFakeGitHub([pr(number=42)])
    state = tmp_path / "state.json"
    lines, failed = keeper.run(fake, state, apply=True)
    assert not failed
    assert mutations(fake) == []
    assert "reason=no-merge-queue" in lines[0]

    # Partial or repo-mismatched CLI flags fail closed before any GitHub call.
    monkeypatch.setattr(keeper, "GitHub", lambda *a: (_ for _ in ()).throw(AssertionError("should not connect")))
    assert keeper.main(["--report", "--repo", PRIVATE_REPO, "--direct-land-repo", PRIVATE_REPO]) == 2
    assert keeper.main(["--report", "--repo", PRIVATE_REPO, "--direct-land-base", "main"]) == 2
    assert keeper.main([
        "--report", "--repo", "unit/other", "--direct-land-repo", PRIVATE_REPO, "--direct-land-base", "main",
    ]) == 2


def test_direct_landing_green_ci_lands_exactly_once_and_pins_expect_queue_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: direct landing skips expect_queue=false, lands twice, or ignores separate recorder login."""
    sent: list[Any] = []

    def fake_request_run(request: Any, **kwargs: Any) -> Any:
        sent.append(request)
        return keeper.subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(keeper, "request_run", fake_request_run)
    keeper.GitHub(tmp_path, PRIVATE_REPO).direct_merge(42, HEAD_A)
    assert [(req.verb, req.fields) for req in sent] == [
        ("pr-merge", {"repo": PRIVATE_REPO, "number": 42, "match_head": HEAD_A, "expect_queue": "false"}),
    ]

    # Full run lands exactly once and closes out after confirmed MERGED + settled worktree.
    closed: list[tuple[int, str]] = []
    fake = DirectFakeGitHub([pr(number=42)])
    state = tmp_path / "state.json"
    lines, failed = keeper.run(
        fake,
        state,
        apply=True,
        direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: closed.append((num, repo)) or ("closed_out", ""),
    )
    assert not failed
    assert mutations(fake) == ["direct-merge"]
    assert "#42 direct-merged" in "\n".join(lines)
    assert closed == [(42, PRIVATE_REPO)]
    # Second tick does nothing because PR #42 is already closed out.
    _lines2, failed2 = keeper.run(
        fake,
        state,
        apply=True,
        direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: closed.append((num, repo)) or ("closed_out", ""),
    )
    assert not failed2 and mutations(fake) == ["direct-merge"] and closed == [(42, PRIVATE_REPO)]

    # Separate verdict_recorder_login validates recorder identity distinctly from merger login.
    sep = DirectFakeGitHub([pr(number=44)])
    # Comment authored by merger ("driver"), not by configured recorder ("fleet-recorder") -> refused.
    lines_refused, failed_refused = keeper.run(
        sep, tmp_path / "sep1.json", apply=True,
        direct_config=_direct_cfg(verdict_recorder_login="fleet-recorder"),
    )
    assert not failed_refused and mutations(sep) == [] and "reason=needs-CF" in lines_refused[0]
    sep.comments_by_pr[44] = [{**recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00"), "user": {"login": "fleet-recorder"}}]
    _lines_ok, failed_ok = keeper.run(
        sep, tmp_path / "sep2.json", apply=True,
        direct_config=_direct_cfg(verdict_recorder_login="fleet-recorder"),
        closeout_runner=lambda num, repo, root: ("closed_out", ""),
    )
    assert not failed_ok and mutations(sep) == ["direct-merge"]


def test_queue_landing_still_requires_merge_group_ci_even_with_direct_config(tmp_path: Path) -> None:
    """Defect class: enabling direct_config bypasses the GitHub merge queue on a queue-enabled base."""
    fake = DirectFakeGitHub([pr(number=42)])
    fake.queue_enabled = True
    fake.fresh = fake.fresh_by_pr[42]
    lines, failed = keeper.run(fake, tmp_path / "state.json", apply=True, direct_config=_direct_cfg())
    assert not failed
    assert mutations(fake) == ["enqueue"]
    assert "#42 enqueued" in lines


def test_direct_landing_merges_at_most_one_pr_per_tick_per_repository(tmp_path: Path) -> None:
    """Defect class: CTO rule violation merging more than one PR per keeper tick in direct landing."""
    pr42 = pr(number=42, id="PR_42", headRefOid=HEAD_A)
    pr43 = pr(number=43, id="PR_43", headRefOid=HEAD_B)
    fake = DirectFakeGitHub([pr42, pr43])
    state = tmp_path / "state.json"
    lines1, failed1 = keeper.run(
        fake, state, apply=True, direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: ("closed_out", ""),
    )
    assert not failed1
    assert [action for action in fake.actions if action[0] == "direct-merge"] == [("direct-merge", (42, HEAD_A))]
    assert "#43 deferred: direct-land-tick-limit" in lines1

    # Tick 2 lands PR #43.
    lines2, failed2 = keeper.run(
        fake, state, apply=True, direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: ("closed_out", ""),
    )
    assert not failed2
    assert [action for action in fake.actions if action[0] == "direct-merge"] == [
        ("direct-merge", (42, HEAD_A)),
        ("direct-merge", (43, HEAD_B)),
    ]
    assert "#43 direct-merged" in "\n".join(lines2)


def test_direct_landing_halts_and_alerts_cto_once_while_base_ci_is_red(tmp_path: Path) -> None:
    """Defect class: CTO rule violation merging onto red base CI or spamming duplicate base-CI alerts."""
    pr42 = pr(number=42, id="PR_42", headRefOid=HEAD_A)
    pr43 = pr(number=43, id="PR_43", headRefOid=HEAD_B)
    fake = DirectFakeGitHub([pr42, pr43])
    fake.base_runs_by_sha[BASE_SHA] = [{
        "id": 9100,
        "workflow_id": 1,
        "name": "CI",
        "head_sha": BASE_SHA,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "failure",
        "updated_at": "2026-09-23T12:00:00Z",
    }]
    state = tmp_path / "state.json"
    lines1, failed1 = keeper.run(fake, state, apply=True, direct_config=_direct_cfg())
    assert not failed1
    assert mutations(fake) == []
    assert all("reason=base-ci-red" in line for line in lines1 if line.startswith("#") and "head=" in line)
    saved = json.loads(state.read_text())
    assert len(saved["cto_outbox"]) == 1
    assert "9100" in saved["cto_outbox"][0]["body"] and BASE_SHA in saved["cto_outbox"][0]["body"]

    # Second tick while base head is still red merges nothing and sends NO second alert.
    _lines2, failed2 = keeper.run(fake, state, apply=True, direct_config=_direct_cfg())
    assert not failed2 and mutations(fake) == []
    assert len(json.loads(state.read_text())["cto_outbox"]) == 1

    # Once a newer completed run on base head succeeds, direct landing resumes.
    fake.base_runs_by_sha[BASE_SHA].append({
        "id": 9101,
        "workflow_id": 1,
        "name": "CI",
        "head_sha": BASE_SHA,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "updated_at": "2026-09-23T12:05:00Z",
    })
    _lines3, failed3 = keeper.run(
        fake, state, apply=True, direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: ("closed_out", ""),
    )
    assert not failed3
    assert [action for action in fake.actions if action[0] == "direct-merge"] == [("direct-merge", (42, HEAD_A))]


def test_direct_landing_refuses_wrong_repo_base_draft_hold_verdict_and_checks(tmp_path: Path) -> None:
    """Defect class: direct landing accepts wrong repo/base, draft/hold, forged/revoked verdict, or bad checks."""
    # Wrong repository
    wrong_repo = DirectFakeGitHub([pr(number=42)], repository="unit/other")
    lines, failed = keeper.run(wrong_repo, tmp_path / "r1.json", apply=True, direct_config=_direct_cfg())
    assert not failed and mutations(wrong_repo) == [] and "reason=direct-land-repo-mismatch" in lines[0]

    # Wrong base branch
    wrong_base = DirectFakeGitHub([pr(number=42, baseRefName="release")])
    lines, failed = keeper.run(wrong_base, tmp_path / "r2.json", apply=True, direct_config=_direct_cfg())
    assert not failed and mutations(wrong_base) == [] and "reason=direct-land-base-not-configured" in lines[0]

    # Draft PR
    draft = DirectFakeGitHub([pr(number=42, isDraft=True)])
    lines, failed = keeper.run(draft, tmp_path / "r3.json", apply=True, direct_config=_direct_cfg())
    assert not failed and mutations(draft) == [] and "reason=draft" in lines[0]

    # Held PR (label)
    held = DirectFakeGitHub([pr(number=42, labels={"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [{"name": "hold"}]})])
    lines, failed = keeper.run(held, tmp_path / "r4.json", apply=True, direct_config=_direct_cfg())
    assert not failed and mutations(held) == [] and "reason=hold" in lines[0]

    # Forged (untrusted author) verdict
    forged = DirectFakeGitHub([pr(number=42)])
    forged.comments_by_pr[42] = [{
        **recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00"),
        "user": {"login": "outsider"},
        "author_association": "NONE",
    }]
    lines, failed = keeper.run(forged, tmp_path / "r5.json", apply=True, direct_config=_direct_cfg())
    assert not failed and mutations(forged) == [] and "reason=needs-CF" in lines[0]

    # Revoked (rejected) verdict
    revoked = DirectFakeGitHub([pr(number=42)])
    revoked.comments_by_pr[42].append(recorded("CHANGES_REQUESTED", "2026-09-23T12:01:00.000001+00:00"))
    lines, failed = keeper.run(revoked, tmp_path / "r6.json", apply=True, direct_config=_direct_cfg())
    assert not failed and mutations(revoked) == [] and "reason=CF-changes_requested" in lines[0]

    # Missing checks
    no_checks = DirectFakeGitHub([pr(number=42)])
    no_checks.checks_by_head[HEAD_A] = []
    lines, failed = keeper.run(no_checks, tmp_path / "r7.json", apply=True, direct_config=_direct_cfg())
    assert not failed and mutations(no_checks) == [] and "reason=CI-missing" in lines[0]

    # Cancelled check
    cancelled = DirectFakeGitHub([pr(number=42)])
    cancelled.checks_by_head[HEAD_A] = [{
        "id": 701, "name": "CI Gate", "head_sha": HEAD_A,
        "status": "completed", "conclusion": "cancelled", "started_at": "2026-09-23T00:00:00Z",
    }]
    lines, failed = keeper.run(cancelled, tmp_path / "r8.json", apply=True, direct_config=_direct_cfg())
    assert not failed and mutations(cancelled) == [] and "reason=CI-cancelled-CI Gate" in lines[0]


def test_direct_landing_head_move_ci_failure_and_queue_mode_race_hold_and_deduplicate_alerts(tmp_path: Path) -> None:
    """Defect class: head move, CI failure, or queue-mode race fails to hold in repair or spams CTO alerts."""
    from datetime import UTC, datetime

    from lu_machinery.orchestration import pr_ownership as own
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    own_path = tmp_path / "pr_ownership.json"
    fleet = {"private": FleetRepo("private", PRIVATE_REPO, "private-infra", "private-infra")}
    worker = {"task_id": "w1", "worktree_branch": "codex/x", "status": "running", "repository": PRIVATE_REPO, "run_nonce": "n1"}
    own.acknowledge_keeper_transfer(
        own_path,
        repo=PRIVATE_REPO,
        number=42,
        pr={"state": "OPEN", "isDraft": False, "headRefOid": HEAD_A, "headRefName": "codex/x", "baseRefName": "main", "isCrossRepository": False},
        worker_task="w1",
        worker_nonce="n1",
        records=[worker],
        now=datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
        rerun="unspent",
        repos=fleet,
        verdict_receipt={"pr": 42, "head": HEAD_A, "task": "rev1", "verdict": "APPROVED", "status": "posted"},
        live=lambda r: r is not None and r.get("status") == "running",
    )

    # Head moved from HEAD_A to HEAD_B -> hold, repair custody, ONE alert naming both SHAs.
    moved = DirectFakeGitHub([pr(number=42, headRefOid=HEAD_B)])
    state = tmp_path / "moved.json"
    lines1, failed1 = keeper.run(moved, state, apply=True, direct_config=_direct_cfg(), ownership_path=own_path)
    assert not failed1 and mutations(moved) == [] and "#42 held: head-moved" in lines1
    custody = own.keeper_custody_for(own_path, PRIVATE_REPO, 42)
    assert custody is not None and custody["keeper_state"] == "repair" and custody["observed_head"] == HEAD_B
    outbox = json.loads(state.read_text())["cto_outbox"]
    assert len(outbox) == 1 and HEAD_A in outbox[0]["body"] and HEAD_B in outbox[0]["body"]
    # Second tick sends no duplicate alert and keeps holding.
    _lines2, failed2 = keeper.run(moved, state, apply=True, direct_config=_direct_cfg(), ownership_path=own_path)
    assert not failed2 and mutations(moved) == [] and len(json.loads(state.read_text())["cto_outbox"]) == 1

    # Queue-mode race from publisher pr-merge -> caught, held, alerted.
    raced = DirectFakeGitHub([pr(number=42)])
    raced.direct_merge_error = keeper.KeeperError("QUEUE_MODE_CHANGED: base branch merge queue is on")
    race_state = tmp_path / "race.json"
    lines_race, failed_race = keeper.run(raced, race_state, apply=True, direct_config=_direct_cfg())
    assert failed_race
    assert any("QUEUE_MODE_CHANGED" in line for line in lines_race)
    race_outbox = json.loads(race_state.read_text())["cto_outbox"]
    assert len(race_outbox) == 1 and "queue-mode-changed" in race_outbox[0]["body"]

    # CI failure on a tracked PR -> held + ONE alert with run IDs.
    ci_fail_own = tmp_path / "ci_fail_own.json"
    own.acknowledge_keeper_transfer(
        ci_fail_own,
        repo=PRIVATE_REPO,
        number=42,
        pr={"state": "OPEN", "isDraft": False, "headRefOid": HEAD_A, "headRefName": "codex/x", "baseRefName": "main", "isCrossRepository": False},
        worker_task="w1",
        worker_nonce="n1",
        records=[worker],
        now=datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
        rerun="unspent",
        repos=fleet,
        verdict_receipt={"pr": 42, "head": HEAD_A, "task": "rev1", "verdict": "APPROVED", "status": "posted"},
        live=lambda r: r is not None and r.get("status") == "running",
    )
    ci_fail = DirectFakeGitHub([pr(number=42)])
    ci_fail.checks_by_head[HEAD_A] = [{
        "id": 777, "workflow_run_id": 8888, "name": "CI Gate", "head_sha": HEAD_A,
        "status": "completed", "conclusion": "failure", "started_at": "2026-09-23T00:00:00Z",
    }]
    ci_state = tmp_path / "ci_fail.json"
    keeper.run(ci_fail, ci_state, apply=True, direct_config=_direct_cfg(), ownership_path=ci_fail_own)
    keeper.run(ci_fail, ci_state, apply=True, direct_config=_direct_cfg(), ownership_path=ci_fail_own)
    ci_outbox = json.loads(ci_state.read_text())["cto_outbox"]
    assert len(ci_outbox) == 1 and "8888" in ci_outbox[0]["body"]

    # F1 regression: tab/control chars in failing check name and corrupt ownership state never crash the tick.
    tab_own = tmp_path / "tab_own.json"
    own.acknowledge_keeper_transfer(
        tab_own, repo=PRIVATE_REPO, number=42,
        pr={"state": "OPEN", "isDraft": False, "headRefOid": HEAD_A, "headRefName": "codex/x", "baseRefName": "main", "isCrossRepository": False},
        worker_task="w1", worker_nonce="n1", records=[worker], now=datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
        rerun="unspent", repos=fleet, verdict_receipt={"pr": 42, "head": HEAD_A, "task": "rev1", "verdict": "APPROVED", "status": "posted"},
        live=lambda r: r is not None and r.get("status") == "running",
    )
    tab_fail = DirectFakeGitHub([pr(number=42)])
    tab_fail.checks_by_head[HEAD_A] = [
        {"id": 701, "name": "CI Gate", "head_sha": HEAD_A, "status": "completed", "conclusion": "success", "started_at": "2026-09-23T00:00:00Z"},
        {"id": 702, "workflow_run_id": 8889, "name": "lint\tjob", "head_sha": HEAD_A, "status": "completed", "conclusion": "failure", "started_at": "2026-09-23T00:00:00Z"},
    ]
    tab_lines, tab_failed = keeper.run(tab_fail, tmp_path / "tab.json", apply=True, direct_config=_direct_cfg(), ownership_path=tab_own)
    assert not tab_failed and any("held: CI-red-lint\tjob" in line for line in tab_lines)
    corrupt_own = tmp_path / "corrupt_own.json"
    corrupt_own.write_text("{not json")
    corrupt_lines, corrupt_failed = keeper.run(DirectFakeGitHub([pr(number=42)]), tmp_path / "corrupt.json", apply=True, direct_config=_direct_cfg(), ownership_path=corrupt_own)
    assert corrupt_failed and any("custody-unknown" in line for line in corrupt_lines)

    # F2/F6 regression: failed direct-merge write at HEAD_A must not permanently block a newly
    # approved HEAD_B when require_custody=False, yet must STILL hold with no-keeper-custody when
    # require_custody=True and no valid keeper custody exists.
    retry_state = tmp_path / "retry.json"
    retry_fake = DirectFakeGitHub([pr(number=42, headRefOid=HEAD_A)])
    retry_fake.direct_merge_error = keeper.KeeperError("OPSEC: squash text refused")
    _rl1, rf1 = keeper.run(retry_fake, retry_state, apply=True, direct_config=_direct_cfg())
    assert rf1 and json.loads(retry_state.read_text())["tracked"]["42"]["status"] == "merge-failed"
    retry_fake.direct_merge_error = None
    retry_fake.rows = [pr(number=42, headRefOid=HEAD_B)]
    retry_fake.fresh_by_pr[42] = {**retry_fake.rows[0], "state": "OPEN", "labels": []}
    retry_fake.comments_by_pr[42] = [recorded("APPROVED", "2026-09-23T12:10:00.000001+00:00", HEAD_B)]
    retry_fake.checks_by_head[HEAD_B] = checks(HEAD_B)
    # F6 variant: require_custody=True with stale HEAD_A tracked entry and no keeper custody MUST hold.
    req_state = tmp_path / "retry_req.json"
    req_state.write_text(retry_state.read_text())
    req_fake = DirectFakeGitHub([pr(number=42, headRefOid=HEAD_B)])
    req_fake.comments_by_pr[42] = [recorded("APPROVED", "2026-09-23T12:10:00.000001+00:00", HEAD_B)]
    req_fake.checks_by_head[HEAD_B] = checks(HEAD_B)
    req_lines, req_failed = keeper.run(
        req_fake, req_state, apply=True, direct_config=_direct_cfg(require_custody=True),
        ownership_path=tmp_path / "empty_own.json",
    )
    assert not req_failed
    assert any("#42 held: no-keeper-custody" in line for line in req_lines)
    assert ("direct-merge", (42, HEAD_B)) not in req_fake.actions
    assert "42" not in json.loads(req_state.read_text()).get("tracked", {})
    # F2 variant: require_custody=False clears stale HEAD_A tracking and lands approved HEAD_B.
    rl2, rf2 = keeper.run(
        retry_fake, retry_state, apply=True, direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: ("closed_out", ""),
    )
    assert not rf2 and ("direct-merge", (42, HEAD_B)) in retry_fake.actions and "#42 direct-merged" in "\n".join(rl2)


def test_restart_after_lost_response_reconciles_closeout_only_after_merged_and_worktree_settled(tmp_path: Path) -> None:
    """Defect class: lost direct-merge response drops closeout, or closeout runs before MERGED/worktree settlement."""
    state = tmp_path / "state.json"
    fake = DirectFakeGitHub([pr(number=42)])
    fake.direct_merge_error = keeper.KeeperError("GitHub request timed out")
    closeout_calls: list[int] = []

    # Tick 1: tracking persisted BEFORE direct_merge; response is lost after GitHub merged the PR.
    _lines1, failed1 = keeper.run(
        fake, state, apply=True, direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: closeout_calls.append(num) or ("closed_out", ""),
    )
    assert failed1
    assert "42" in json.loads(state.read_text())["tracked"]
    assert closeout_calls == []

    # Simulate GitHub having merged PR #42 before timeout: PR #42 leaves the open list.
    fake.rows = []
    fake.fresh_by_pr[42]["state"] = "MERGED"
    fake.direct_merge_error = None

    # Tick 2 (restart): worktree is NOT yet settled -> waits in pending_closeout, does NOT mark closed out.
    lines2, failed2 = keeper.run(
        fake, state, apply=True, direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: ("awaiting_worktree", "worktrees=1"),
    )
    assert not failed2
    assert "#42 reconciled: merged, awaiting worktree settlement" in lines2
    assert "42" in json.loads(state.read_text())["pending_closeout"]

    # Tick 3: worktree settled -> closeout runs and finishes.
    lines3, failed3 = keeper.run(
        fake, state, apply=True, direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: closeout_calls.append(num) or ("closed_out", ""),
    )
    assert not failed3
    assert "#42 reconciled: merged and closed out" in lines3
    assert closeout_calls == [42]
    assert json.loads(state.read_text()).get("pending_closeout", {}) == {}

    # A tracked PR closed WITHOUT merging never runs closeout and alerts CTO once.
    closed_state = tmp_path / "closed.json"
    closed_state.write_text(json.dumps({
        "queued": {},
        "tracked": {"99": {"number": 99, "repo": PRIVATE_REPO, "base": "main", "head": HEAD_A, "status": "merging"}},
    }))
    closed_fake = DirectFakeGitHub([])
    closed_fake.fresh_by_pr[99] = {**pr(number=99), "state": "CLOSED"}
    closed_calls: list[int] = []
    lines_c, failed_c = keeper.run(
        closed_fake, closed_state, apply=True, direct_config=_direct_cfg(),
        closeout_runner=lambda num, repo, root: closed_calls.append(num) or ("closed_out", ""),
    )
    assert not failed_c and closed_calls == []
    assert "#99 reconciled: closed without merge" in lines_c
    assert len(json.loads(closed_state.read_text())["cto_outbox"]) == 1

    # F5 regression: malformed non-digit tracked key fails closed in _load and is skipped in reconciliation.
    bad_state = tmp_path / "bad_tracked.json"
    bad_state.write_text(json.dumps({"queued": {}, "tracked": {"not-a-number": "corrupt"}}))
    with pytest.raises(keeper.KeeperError, match="keeper state malformed"):
        keeper._load(bad_state)
    rec_lines, rec_failed = keeper._reconcile_closed_tracked(
        closed_fake, {"tracked": {"bad": "corrupt"}}, set(),
        canonical_repo=PRIVATE_REPO, observed="2026-09-23T12:00:00+00:00",
        ownership_path=None, closeout_runner=lambda num, repo, root: ("closed_out", ""),
    )
    assert rec_lines == [] and rec_failed is False


def test_recovery_concurrent_rerun_vs_reenqueue_and_keeper_sole_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synthetic_opsec
) -> None:
    """Defect class: rerun and re-enqueue bypass shared atomic reservation, or worker/bad diagnosis spends allowance."""
    import io
    import subprocess
    import zipfile
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime
    from threading import Barrier

    from lu_machinery.opsec import prepublish as gate
    from lu_machinery.orchestration import pr_ownership as own
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.publish import github as pub
    from lu_machinery.publish import recovery
    from tests.opsec_fixtures import CATALOG

    monkeypatch.setattr(gate, "catalog", lambda: CATALOG)
    monkeypatch.delenv("AGENT_NO_MERGE", raising=False)
    ledger = tmp_path / ".git" / "ci-recovery.sqlite3"
    ledger.parent.mkdir()
    monkeypatch.setattr(recovery, "ledger_path", lambda cwd: ledger)

    tested = "c" * 40
    base_sha = "d" * 40

    def infra_evidence(head: str = HEAD_A, **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pr": 42,
            "head": head,
            "run_id": 123,
            "job_ids": [456],
            "tested_sha": tested,
            "queue_group_diff": {"base_sha": base_sha, "head_sha": tested, "paths": ["scripts/this-pr.py"]},
            "failure_evidence": "Runner lost before checkout",
            "unrelated_to_diff": "Runner infrastructure outage before repo checkout",
            "diagnosis": "infrastructure",
            "undermines_approval": False,
            "failed_tests": [],
        }
        payload.update(extra)
        return payload

    # 1. Atomic reservation across repo-spelling variants ("unit/public" vs "github.com/unit/public").
    barrier = Barrier(2)

    def race(pair: tuple[str, str]) -> str:
        repo_spelling, action = pair
        barrier.wait(timeout=10)
        try:
            recovery.consume(ledger, repo_spelling, 42, HEAD_A, action, infra_evidence())
            return "allowed"
        except gate.PublishBlocked as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(race, [("unit/public", "run-rerun"), ("github.com/unit/public", "re-enqueue")]))
    assert outcomes.count("allowed") == 1
    assert sum(item.startswith("RECOVERY_ALLOWANCE_SPENT:") for item in outcomes) == 1

    # 2. Publisher pr-merge --recovery-run-id enforces positive infra diagnosis, no failed tests,
    # undermines_approval=False, and keeper sole ownership when under keeper custody.
    ledger2 = tmp_path / ".git" / "ci-recovery-2.sqlite3"
    monkeypatch.setattr(recovery, "ledger_path", lambda cwd: ledger2)
    evidence_holder: dict[str, Any] = {"proof": infra_evidence()}
    writes: list[list[str]] = []

    def transport(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["pr", "view"]:
            data: Any = {
                "number": 42, "isDraft": False, "mergeStateStatus": "CLEAN", "headRefOid": HEAD_A,
                "headRefName": "codex/x", "state": "OPEN", "isCrossRepository": False, "baseRefName": "main",
                "statusCheckRollup": [{"__typename": "CheckRun", "name": "CI Gate", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        elif argv[1:3] == ["pr", "checks"]:
            data = [{"name": "CI Gate", "bucket": "pass", "workflow": "CI"}]
        elif argv[1:5] == ["api", "--method", "POST", "graphql"]:
            payload = json.loads(Path(argv[6]).read_text())
            query = payload["query"]
            if query.startswith("mutation"):
                writes.append(argv)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {"position": 1}}}}), "")
            if "mergeQueueEntry" in query:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"repository": {"pullRequest": {
                    "number": 42, "state": "OPEN", "headRefOid": HEAD_A, "headRefName": "codex/x", "isInMergeQueue": bool(writes),
                }}}}), "")
            data = {"data": {"repository": {"pullRequest": {
                "headRefOid": HEAD_A, "isMergeQueueEnabled": True, "id": "PR_42",
                "title": "Change", "labels": {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}},
                "viewerMergeHeadlineText": "change (#42)", "viewerMergeBodyText": "change",
            }}}}
        elif argv[1] == "api":
            endpoint = next(arg for arg in argv if arg.startswith("repos/") or arg.split("?", 1)[0] == "user").split("?", 1)[0]
            if endpoint.endswith("/comments"):
                comments = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", HEAD_A)]
                if evidence_holder["proof"] is not None:
                    comments.append({
                        "id": 789,
                        "body": "<!-- ci-recovery-evidence " + json.dumps(evidence_holder["proof"]) + " -->",
                        "user": {"login": "driver"},
                        "author_association": "MEMBER",
                    })
                data = [comments]
            elif endpoint.endswith("/files"):
                data = [[{"filename": "scripts/this-pr.py", "status": "modified"}]]
            elif endpoint.endswith("/jobs"):
                data = [{"jobs": [{"id": 456, "conclusion": "failure"}]}]
            elif endpoint.endswith("/runs/123"):
                data = {
                    "id": 123, "status": "completed", "conclusion": "failure", "head_sha": tested,
                    "event": "merge_group", "head_branch": "gh-readonly-queue/main/pr-42-" + "e" * 40,
                    "run_attempt": 1, "pull_requests": [],
                }
            elif endpoint.endswith("/actions/runs/123/artifacts"):
                data = {"total_count": 1, "artifacts": [{"name": "ci-queue-candidate", "id": 77, "expired": False, "size_in_bytes": 1024}]}
            elif endpoint.endswith("/actions/artifacts/77/zip"):
                with io.BytesIO() as buf:
                    with zipfile.ZipFile(buf, "w") as zf:
                        zf.writestr("queue-candidate.json", json.dumps({
                            "base_sha": base_sha, "head_sha": tested,
                            "head_ref": "refs/heads/gh-readonly-queue/main/pr-42-" + "e" * 40,
                            "run_id": 123, "run_attempt": 1,
                        }))
                    kwargs["stdout"].write(buf.getvalue())
                return subprocess.CompletedProcess(argv, 0, "", "")
            elif "/compare/" in endpoint:
                data = {"base_commit": {"sha": base_sha}, "merge_base_commit": {"sha": base_sha}, "status": "ahead", "files": [{"filename": "scripts/this-pr.py"}]}
            elif endpoint.endswith("/pulls/42"):
                data = {"state": "open", "head": {"sha": HEAD_A}}
            elif endpoint == "user":
                data = {"login": "driver"}
            else:
                pytest.fail(f"unexpected endpoint {endpoint}")
        else:
            writes.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

    # Refuses CI evidence that undermines approval.
    evidence_holder["proof"] = infra_evidence(undermines_approval=True)
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_REVIEW_DISPOSITION_REQUIRED"):
        pub.publish("pr-merge", number=42, repo="unit/public", match_head=HEAD_A, expect_queue="true", recovery_run_id=123, cwd=tmp_path, env={}, runner=transport)
    assert writes == []

    # Refuses failing test node or unknown diagnosis.
    evidence_holder["proof"] = infra_evidence(failed_tests=["tests/test_x.py::test_fail"])
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_TEST_FAILURE_FORBIDDEN"):
        pub.publish("pr-merge", number=42, repo="unit/public", match_head=HEAD_A, expect_queue="true", recovery_run_id=123, cwd=tmp_path, env={}, runner=transport)
    evidence_holder["proof"] = infra_evidence(diagnosis="unknown")
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_INFRA_DIAGNOSIS_REQUIRED"):
        pub.publish("pr-merge", number=42, repo="unit/public", match_head=HEAD_A, expect_queue="true", recovery_run_id=123, cwd=tmp_path, env={}, runner=transport)

    # Dispatched worker is refused when PR is under keeper custody (keeper sole ownership).
    own_path = tmp_path / "own.json"
    monkeypatch.setattr(own, "state_path", lambda: own_path)
    fleet = {"public": FleetRepo("public", "unit/public", "unit-public", "public-monorepo", True)}
    worker = {"task_id": "w1", "worktree_branch": "codex/x", "status": "running", "repository": "unit/public", "run_nonce": "n1"}
    own.acknowledge_keeper_transfer(
        own_path, repo="unit/public", number=42,
        pr={"state": "OPEN", "isDraft": False, "headRefOid": HEAD_A, "headRefName": "codex/x", "baseRefName": "main", "isCrossRepository": False},
        worker_task="w1", worker_nonce="n1", records=[worker], now=datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
        rerun="unspent", repos=fleet, verdict_receipt={"pr": 42, "head": HEAD_A, "task": "rev1", "verdict": "APPROVED", "status": "posted"},
        live=lambda r: r is not None and r.get("status") == "running",
    )
    evidence_holder["proof"] = infra_evidence()
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_KEEPER_OWNED"):
        pub.publish(
            "pr-merge", number=42, repo="unit/public", match_head=HEAD_A, expect_queue="true",
            recovery_run_id=123, cwd=tmp_path, env={"LEARN_UKRAINIAN_DISPATCH_TASK_ID": "w1"}, runner=transport,
        )
    assert writes == []

    # Keeper (no worker task env) succeeds once and exhausts the shared allowance for subsequent run-rerun.
    pub.publish("pr-merge", number=42, repo="unit/public", match_head=HEAD_A, expect_queue="true", recovery_run_id=123, cwd=tmp_path, env={}, runner=transport)
    assert len(writes) == 1
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        pub.publish("run-rerun", number=123, repo="unit/public", cwd=tmp_path, env={}, runner=transport)
    assert len(writes) == 1


def test_head_moved_to_unreviewed_head_alerts_once_in_custody_and_report_mode(tmp_path: Path) -> None:
    """Defect class: PR in keeper custody (merge-queue) or report mode moved to unreviewed head misses immediate CTO alert."""
    from datetime import UTC, datetime

    from lu_machinery.orchestration import pr_ownership as own
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    own_path = tmp_path / "pr_ownership.json"
    fleet = {"public": FleetRepo("public", "unit/public", "unit-public", "public-monorepo", True)}
    worker = {"task_id": "w1", "worktree_branch": "codex/x", "status": "running", "repository": "unit/public", "run_nonce": "n1"}
    own.acknowledge_keeper_transfer(
        own_path,
        repo="unit/public",
        number=42,
        pr={"state": "OPEN", "isDraft": False, "headRefOid": HEAD_A, "headRefName": "codex/x", "baseRefName": "main", "isCrossRepository": False},
        worker_task="w1",
        worker_nonce="n1",
        records=[worker],
        now=datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
        rerun="unspent",
        repos=fleet,
        verdict_receipt={"pr": 42, "head": HEAD_A, "task": "rev1", "verdict": "APPROVED", "status": "posted"},
        live=lambda r: r is not None and r.get("status") == "running",
    )

    # Merge-queue mode, apply=True: HEAD_B has NO recorded verdict and pending CI (not ready),
    # yet keeper custody MUST alert claude-cto immediately on this tick and never duplicate.
    mq = DirectFakeGitHub([pr(number=42, headRefOid=HEAD_B)], repository="unit/public")
    mq.queue_enabled = True
    mq.comments_by_pr[42] = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", HEAD_A)]
    mq.checks_by_head[HEAD_B] = checks(HEAD_B, conclusion="", status="in_progress")
    mq_state = tmp_path / "mq_moved.json"
    lines1, failed1 = keeper.run(mq, mq_state, apply=True, ownership_path=own_path)
    assert not failed1 and mutations(mq) == []
    assert "#42 held: head-moved" in lines1
    custody = own.keeper_custody_for(own_path, "unit/public", 42)
    assert custody is not None and custody["keeper_state"] == "repair" and custody["observed_head"] == HEAD_B
    outbox = json.loads(mq_state.read_text())["cto_outbox"]
    assert len(outbox) == 1 and HEAD_A in outbox[0]["body"] and HEAD_B in outbox[0]["body"]
    # Second tick sends no duplicate alert.
    _lines2, failed2 = keeper.run(mq, mq_state, apply=True, ownership_path=own_path)
    assert not failed2 and len(json.loads(mq_state.read_text())["cto_outbox"]) == 1

    # Report mode (apply=False) with direct_config (no custody yet): prior approved HEAD_A moved
    # to unreviewed HEAD_B raises ONE CTO alert on that tick with zero GitHub mutations.
    rep = DirectFakeGitHub([pr(number=42, headRefOid=HEAD_B)], repository=PRIVATE_REPO)
    rep.comments_by_pr[42] = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", HEAD_A)]
    rep.checks_by_head[HEAD_B] = checks(HEAD_B, conclusion="", status="in_progress")
    rep_state = tmp_path / "report_moved.json"
    rep_lines1, rep_failed1 = keeper.run(rep, rep_state, apply=False, direct_config=_direct_cfg())
    assert not rep_failed1 and mutations(rep) == []
    assert any("unreviewed head move alerted" in line for line in rep_lines1)
    rep_outbox = json.loads(rep_state.read_text())["cto_outbox"]
    assert len(rep_outbox) == 1 and HEAD_A in rep_outbox[0]["body"] and HEAD_B in rep_outbox[0]["body"]
    # Second report tick does not duplicate the alert.
    rep_lines2, rep_failed2 = keeper.run(rep, rep_state, apply=False, direct_config=_direct_cfg())
    assert not rep_failed2 and mutations(rep) == []
    assert not any("unreviewed head move alerted" in line for line in rep_lines2)
    assert len(json.loads(rep_state.read_text())["cto_outbox"]) == 1

    # Dormant mode (no direct_config, no ownership_path): report mode stays completely dormant.
    dormant_state = tmp_path / "dormant_report.json"
    _dl, df = keeper.run(rep, dormant_state, apply=False)
    assert not df and not dormant_state.exists()

    # F6 (fresh-read head move): active merge-queue custody at HEAD_A; initial snapshot sees HEAD_A,
    # fresh read returns unreviewed HEAD_B -> alerts immediately on that tick and moves to repair custody.
    fresh_own = tmp_path / "fresh_own.json"
    own.acknowledge_keeper_transfer(
        fresh_own,
        repo="unit/public",
        number=44,
        pr={"state": "OPEN", "isDraft": False, "headRefOid": HEAD_A, "headRefName": "codex/x", "baseRefName": "main", "isCrossRepository": False},
        worker_task="w1",
        worker_nonce="n1",
        records=[worker],
        now=datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
        rerun="unspent",
        repos=fleet,
        verdict_receipt={"pr": 44, "head": HEAD_A, "task": "rev1", "verdict": "APPROVED", "status": "posted"},
        live=lambda r: r is not None and r.get("status") == "running",
    )
    fresh_mq = DirectFakeGitHub([pr(number=44, headRefOid=HEAD_A)], repository="unit/public")
    fresh_mq.queue_enabled = True
    fresh_mq.fresh_by_pr[44] = {**fresh_mq.rows[0], "headRefOid": HEAD_B, "state": "OPEN", "labels": []}
    fresh_mq.comments_by_pr[44] = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", HEAD_A)]
    fresh_state = tmp_path / "fresh_moved.json"
    fm_lines, fm_failed = keeper.run(fresh_mq, fresh_state, apply=True, ownership_path=fresh_own)
    assert not fm_failed and "enqueue" not in mutations(fresh_mq) and "re-enqueue" not in mutations(fresh_mq)
    assert "#44 held: head-moved" in fm_lines
    fm_custody = own.keeper_custody_for(fresh_own, "unit/public", 44)
    assert fm_custody is not None and fm_custody["keeper_state"] == "repair" and fm_custody["observed_head"] == HEAD_B
    fm_outbox = json.loads(fresh_state.read_text())["cto_outbox"]
    assert len(fm_outbox) == 1 and HEAD_A in fm_outbox[0]["body"] and HEAD_B in fm_outbox[0]["body"]

    # F6 (report mode without prior verdict/custody): tick 1 observes unreviewed HEAD_A (no alert),
    # tick 2 observes unreviewed HEAD_B (ONE alert), tick 3 stays silent.
    unrev = DirectFakeGitHub([pr(number=45, headRefOid=HEAD_A)], repository=PRIVATE_REPO)
    unrev.comments_by_pr[45] = []
    unrev.checks_by_head[HEAD_A] = checks(HEAD_A, conclusion="", status="in_progress")
    unrev_state = tmp_path / "unrev_report.json"
    _u_lines1, u_failed1 = keeper.run(unrev, unrev_state, apply=False, direct_config=_direct_cfg())
    assert not u_failed1 and mutations(unrev) == []
    assert json.loads(unrev_state.read_text()).get("cto_outbox", []) == []
    assert json.loads(unrev_state.read_text())["report_heads"]["45"] == HEAD_A
    unrev.rows = [pr(number=45, headRefOid=HEAD_B)]
    unrev.fresh_by_pr[45] = {**unrev.rows[0], "state": "OPEN", "labels": []}
    unrev.checks_by_head[HEAD_B] = checks(HEAD_B, conclusion="", status="in_progress")
    u_lines2, u_failed2 = keeper.run(unrev, unrev_state, apply=False, direct_config=_direct_cfg())
    assert not u_failed2 and mutations(unrev) == []
    assert any("unreviewed head move alerted" in line for line in u_lines2)
    u_outbox = json.loads(unrev_state.read_text())["cto_outbox"]
    assert len(u_outbox) == 1 and HEAD_A in u_outbox[0]["body"] and HEAD_B in u_outbox[0]["body"]
    u_lines3, u_failed3 = keeper.run(unrev, unrev_state, apply=False, direct_config=_direct_cfg())
    assert not u_failed3 and not any("unreviewed head move alerted" in line for line in u_lines3)
    assert len(json.loads(unrev_state.read_text())["cto_outbox"]) == 1

    # F1 (R1 + R2): interleaved apply write (repaired_reenqueues reservation + newer report_heads for PRs 46 and 47)
    # during an activated report run is preserved without overwriting newer heads or pruning other PRs.
    head_c = "c" * 40
    race_state = tmp_path / "race_report.json"
    race_lock = tmp_path / "race_report.lock"
    race_state.write_text(json.dumps({"queued": {}, "report_heads": {"46": HEAD_A}}))

    class InterleavedReportGitHub(DirectFakeGitHub):
        def checks(self, head: str) -> list[dict[str, Any]]:
            # Simulate an overlapping --apply tick advancing PR 46 and 47 to head_c and reserving a repair.
            concurrent = json.loads(race_state.read_text())
            concurrent["repaired_reenqueues"] = {"99": {"head": HEAD_A, "proof": "repair-verified", "at": "2026-09-23T12:00:00Z"}}
            concurrent["report_heads"] = {"46": head_c, "47": head_c}
            race_state.write_text(json.dumps(concurrent))
            return super().checks(head)

    interleaved = InterleavedReportGitHub([pr(number=46, headRefOid=HEAD_B)], repository=PRIVATE_REPO)
    interleaved.comments_by_pr[46] = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", HEAD_A)]
    interleaved.checks_by_head[HEAD_B] = checks(HEAD_B, conclusion="", status="in_progress")
    ir_lines, ir_failed = keeper.run(
        interleaved, race_state, apply=False, direct_config=_direct_cfg(), lock_path=race_lock,
    )
    assert not ir_failed and any("unreviewed head move alerted" in line for line in ir_lines)
    merged_state = json.loads(race_state.read_text())
    assert "99" in merged_state["repaired_reenqueues"]
    assert merged_state["report_heads"] == {"46": head_c, "47": head_c}
    assert len(merged_state["cto_outbox"]) == 1

    # F6 (R2): CI check lookup failure does NOT discard a determined unreviewed verdict;
    # and when comments/verdict lookup itself fails, report_heads retains the predecessor until evaluated.
    class FlakyChecksReportGitHub(DirectFakeGitHub):
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            self.fail_checks = False
            self.fail_comments = False

        def checks(self, head: str) -> list[dict[str, Any]]:
            if self.fail_checks:
                raise keeper.KeeperError("checks lookup unavailable")
            return super().checks(head)

        def comments(self, number: int) -> list[dict[str, Any]]:
            if self.fail_comments:
                raise keeper.KeeperError("comments lookup unavailable")
            return super().comments(number)

    flaky_ci = FlakyChecksReportGitHub([pr(number=48, headRefOid=HEAD_A)], repository=PRIVATE_REPO)
    flaky_ci.comments_by_pr[48] = []
    flaky_ci_state = tmp_path / "flaky_ci_report.json"
    _fc1, fc_f1 = keeper.run(flaky_ci, flaky_ci_state, apply=False, direct_config=_direct_cfg())
    assert not fc_f1 and json.loads(flaky_ci_state.read_text())["report_heads"]["48"] == HEAD_A
    flaky_ci.rows = [pr(number=48, headRefOid=HEAD_B)]
    flaky_ci.fresh_by_pr[48] = {**flaky_ci.rows[0], "state": "OPEN", "labels": []}
    flaky_ci.fail_checks = True
    fc_lines2, fc_f2 = keeper.run(flaky_ci, flaky_ci_state, apply=False, direct_config=_direct_cfg())
    assert not fc_f2 and any("unreviewed head move alerted" in line for line in fc_lines2)
    assert len(json.loads(flaky_ci_state.read_text())["cto_outbox"]) == 1

    flaky_comm = FlakyChecksReportGitHub([pr(number=49, headRefOid=HEAD_A)], repository=PRIVATE_REPO)
    flaky_comm.comments_by_pr[49] = []
    flaky_comm_state = tmp_path / "flaky_comm_report.json"
    _fm1, fmf1 = keeper.run(flaky_comm, flaky_comm_state, apply=False, direct_config=_direct_cfg())
    assert not fmf1 and json.loads(flaky_comm_state.read_text())["report_heads"]["49"] == HEAD_A
    flaky_comm.rows = [pr(number=49, headRefOid=HEAD_B)]
    flaky_comm.fresh_by_pr[49] = {**flaky_comm.rows[0], "state": "OPEN", "labels": []}
    flaky_comm.fail_comments = True
    _fm2, fmf2 = keeper.run(flaky_comm, flaky_comm_state, apply=False, direct_config=_direct_cfg())
    assert not fmf2 and json.loads(flaky_comm_state.read_text())["report_heads"]["49"] == HEAD_A
    flaky_comm.fail_comments = False
    fm_lines3, fmf3 = keeper.run(flaky_comm, flaky_comm_state, apply=False, direct_config=_direct_cfg())
    assert not fmf3 and any("unreviewed head move alerted" in line for line in fm_lines3)
    assert len(json.loads(flaky_comm_state.read_text())["cto_outbox"]) == 1

    # F6 (R3): in merge-queue apply=True without custody, if a previously approved PR's fresh read sees
    # head moved A->B while comments lookup fails, report_heads preserves HEAD_A so the next tick alerts A->B
    # with an honest non-custody alert body (never claiming held repair custody).
    class FlakyFreshMoveGitHub(DirectFakeGitHub):
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            self.comment_calls = 0

        def comments(self, number: int) -> list[dict[str, Any]]:
            self.comment_calls += 1
            if self.comment_calls == 2:
                raise keeper.KeeperError("transient comments failure on fresh read")
            return super().comments(number)

    f6_mq = FlakyFreshMoveGitHub([pr(number=50, headRefOid=HEAD_A)], repository="unit/public")
    f6_mq.queue_enabled = True
    f6_mq.comments_by_pr[50] = [recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", HEAD_A)]
    f6_mq.fresh_by_pr[50] = {**f6_mq.rows[0], "headRefOid": HEAD_B, "state": "OPEN", "labels": []}
    f6_state = tmp_path / "f6_mq_fresh.json"
    f6_cfg = _direct_cfg(repository="unit/public")
    _f6_l1, f6_f1 = keeper.run(f6_mq, f6_state, apply=True, direct_config=f6_cfg)
    assert not f6_f1
    f6_saved1 = json.loads(f6_state.read_text())
    assert f6_saved1["report_heads"]["50"] == HEAD_A
    assert f6_saved1.get("cto_outbox", []) == []
    # Next tick sees HEAD_B with readable comments -> alerts HEAD_A->HEAD_B once and advances report_heads.
    f6_mq.rows = [pr(number=50, headRefOid=HEAD_B)]
    f6_mq.checks_by_head[HEAD_B] = checks(HEAD_B, conclusion="", status="in_progress")
    f6_l2, f6_f2 = keeper.run(f6_mq, f6_state, apply=True, direct_config=f6_cfg)
    assert not f6_f2 and any("unreviewed head move alerted" in line for line in f6_l2)
    f6_saved2 = json.loads(f6_state.read_text())
    assert f6_saved2["report_heads"]["50"] == HEAD_B
    assert len(f6_saved2["cto_outbox"]) == 1 and HEAD_A in f6_saved2["cto_outbox"][0]["body"] and HEAD_B in f6_saved2["cto_outbox"][0]["body"]
    assert "No keeper repair custody is held" in f6_saved2["cto_outbox"][0]["body"]
    assert "Keeper repair custody stays held" not in f6_saved2["cto_outbox"][0]["body"]

    # F1 (R1 on PR #1234): in apply=True without custody/tracking/prior approval (including drafts),
    # ordinary WIP pushes HEAD_A->HEAD_B MUST NOT raise head-moved-unreviewed CTO alerts; draft PRs
    # in report mode also stay silent.
    for draft_flag, mode_apply in ((False, True), (True, True), (True, False)):
        wip = DirectFakeGitHub([pr(number=51, headRefOid=HEAD_A, isDraft=draft_flag)], repository=PRIVATE_REPO)
        wip.comments_by_pr[51] = []
        wip.checks_by_head[HEAD_A] = checks(HEAD_A, conclusion="", status="in_progress")
        wip_state = tmp_path / f"wip_{draft_flag}_{mode_apply}.json"
        _wl1, wf1 = keeper.run(wip, wip_state, apply=mode_apply, direct_config=_direct_cfg())
        assert not wf1
        wip.rows = [pr(number=51, headRefOid=HEAD_B, isDraft=draft_flag)]
        wip.fresh_by_pr[51] = {**wip.rows[0], "state": "OPEN", "labels": []}
        wip.checks_by_head[HEAD_B] = checks(HEAD_B, conclusion="", status="in_progress")
        wl2, wf2 = keeper.run(wip, wip_state, apply=mode_apply, direct_config=_direct_cfg())
        assert not wf2 and not any("unreviewed head move alerted" in line for line in wl2)
        assert json.loads(wip_state.read_text()).get("cto_outbox", []) == []
    assert "No keeper repair custody is held" in json.loads(rep_state.read_text())["cto_outbox"][0]["body"]

    # F10 (R2): malformed non-string outbox key fails closed with KeeperError instead of TypeError.
    bad_outbox = tmp_path / "bad_outbox.json"
    bad_outbox.write_text(json.dumps({"queued": {}, "cto_outbox": [{"key": ["bad"], "kind": "x", "body": "y"}]}))
    with pytest.raises(keeper.KeeperError, match="keeper state malformed"):
        keeper.run(rep, bad_outbox, apply=False, direct_config=_direct_cfg())


def test_required_verify_run_failure_blocks_landing_and_alerts(tmp_path: Path) -> None:
    """Defect class: keeper enqueues or direct-merges a PR touching a verify_run area when verify_run fails."""
    # Area mapping checks (verify/SKILL.md): api, sources, host, combined, tests/docs exclusions, and fail-closed code blobs.
    assert keeper._verify_run_areas_for_files(
        ["lu_machinery/api/state_router.py"], repository=PRIVATE_REPO, blob_reader=lambda _p, _r: "x = 1\n",
    ) == ("api",)
    assert keeper._verify_run_areas_for_files([".mcp/servers/sources/server.py"], repository=PRIVATE_REPO) == ("sources",)
    assert keeper._verify_run_areas_for_files(["packaging/systemd/learn-ukrainian-sources.service"], repository=PRIVATE_REPO) == ("sources", "host")
    assert keeper._verify_run_areas_for_files(["lu_machinery/packaging/systemd/learn-ukrainian-loopback.target"], repository=PRIVATE_REPO) == ("host",)
    assert keeper._verify_run_areas_for_files(["tests/fixtures/foo.service", "docs/runbooks/foo.md", "CHANGELOG.md"], repository=PRIVATE_REPO) == ()
    assert keeper._verify_run_areas_for_files(
        ["scripts/example.py"], repository=PRIVATE_REPO, blob_reader=lambda _p, _r: "print('ok')\n",
    ) == ()
    # F2 (R1 on PR #1234): a clean rename's previous_filename is read ONLY at the diff base (removed=True),
    # never at PR head (where it does not exist), so clean renames do not falsely require "sources".
    rename_calls: list[tuple[str, bool]] = []

    def rename_reader(path: str, removed: bool) -> str | None:
        rename_calls.append((path, removed))
        if path == "scripts/old_name.py" and not removed:
            return None
        return "VALUE = 1\n"

    rename_rows = [{"filename": "scripts/new_name.py", "previous_filename": "scripts/old_name.py", "status": "renamed"}]
    assert keeper._verify_run_areas_for_files(
        keeper.pr_file_paths(rename_rows),
        repository=PRIVATE_REPO,
        file_rows=rename_rows,
        blob_reader=rename_reader,
    ) == ()
    assert rename_calls == [("scripts/new_name.py", False), ("scripts/old_name.py", True)]
    # Unreadable code blob (e.g. empty checkout with no remote) fails closed and requires Sources verification.
    empty_dir = tmp_path / "empty_checkout"
    empty_dir.mkdir()
    assert keeper._verify_run_areas_for_files(
        ["scripts/example.py"],
        repository=PRIVATE_REPO,
        file_rows=[{"filename": "scripts/example.py", "status": "modified", "patch": "@@ -1 +1 @@\n+x = 1\n"}],
        repo_root=empty_dir,
        head=HEAD_A,
    ) == ("sources",)

    # Direct-landing mode: PR touches api area -> failing verify_run refuses direct_merge and alerts CTO once.
    seen_areas: list[tuple[str, ...]] = []

    def fail_verify(areas: Any) -> dict[str, Any]:
        seen_areas.append(tuple(areas))
        return {"schema_version": "verify-run.v1", "ok": False, "areas": [{"area": a, "ok": False} for a in areas]}

    def pass_verify(areas: Any) -> dict[str, Any]:
        seen_areas.append(tuple(areas))
        return {"schema_version": "verify-run.v1", "ok": True, "areas": [{"area": a, "ok": True} for a in areas]}

    direct = DirectFakeGitHub([pr(number=42)], repository=PRIVATE_REPO)
    direct.files_by_pr[42] = ["lu_machinery/api/state_router.py"]
    direct_state = tmp_path / "verify_direct.json"
    lines1, failed1 = keeper.run(
        direct, direct_state, apply=True, direct_config=_direct_cfg(), verify_runner=fail_verify,
    )
    assert not failed1 and mutations(direct) == []
    assert "#42 held: verify-run-failed:api" in lines1
    assert seen_areas == [("api",)]
    outbox = json.loads(direct_state.read_text())["cto_outbox"]
    assert len(outbox) == 1 and "verify-run-failed:api" in outbox[0]["body"]

    # Once verify_run passes, direct_merge succeeds.
    lines2, failed2 = keeper.run(
        direct, direct_state, apply=True, direct_config=_direct_cfg(),
        verify_runner=pass_verify, closeout_runner=lambda num, repo, root: ("closed_out", ""),
    )
    assert not failed2 and mutations(direct) == ["direct-merge"]
    assert "#42 direct-merged" in "\n".join(lines2)

    # Merge-queue mode: PR touches host area -> failing verify_run blocks enqueue and alerts CTO once.
    mq = DirectFakeGitHub([pr(number=43, headRefOid=HEAD_B)], repository="unit/public")
    mq.queue_enabled = True
    mq.files_by_pr[43] = ["lu_machinery/packaging/systemd/learn-ukrainian-loopback.target"]
    mq_state = tmp_path / "verify_mq.json"
    mq_cfg = _direct_cfg(repository="unit/public")
    mq_lines1, mq_failed1 = keeper.run(mq, mq_state, apply=True, direct_config=mq_cfg, verify_runner=fail_verify)
    assert not mq_failed1 and mutations(mq) == []
    assert "#43 held: verify-run-failed:host" in mq_lines1
    mq_outbox = json.loads(mq_state.read_text())["cto_outbox"]
    assert len(mq_outbox) == 1 and "verify-run-failed:host" in mq_outbox[0]["body"]

    # Once verify_run passes, enqueue succeeds.
    mq_lines2, mq_failed2 = keeper.run(mq, mq_state, apply=True, direct_config=mq_cfg, verify_runner=pass_verify)
    assert not mq_failed2 and mutations(mq) == ["enqueue"]
    assert "#43 enqueued" in mq_lines2

    # F4: verify_word callers outside server dirs (lu_machinery/ops/verify_run.py and patch-matched caller)
    # require the Sources verification gate and block enqueue on failure.
    assert keeper._verify_run_areas_for_files(["lu_machinery/ops/verify_run.py"], repository="unit/public") == ("sources",)
    caller_mq = DirectFakeGitHub([pr(number=44, headRefOid=HEAD_A)], repository="unit/public")
    caller_mq.queue_enabled = True
    caller_mq.files_by_pr[44] = ["lu_machinery/ops/verify_run.py"]
    caller_state = tmp_path / "verify_caller.json"
    c_lines, c_failed = keeper.run(caller_mq, caller_state, apply=True, direct_config=mq_cfg, verify_runner=fail_verify)
    assert not c_failed and mutations(caller_mq) == []
    assert "#44 held: verify-run-failed:sources" in c_lines

    patch_mq = DirectFakeGitHub([pr(number=45, headRefOid=HEAD_B)], repository="unit/public")
    patch_mq.queue_enabled = True
    patch_mq.file_rows_by_pr[45] = [{
        "filename": "scripts/custom_checker.py",
        "status": "modified",
        "patch": "+result = client.verify_word(lemma)\n",
    }]
    patch_state = tmp_path / "verify_patch_caller.json"
    p_lines, p_failed = keeper.run(patch_mq, patch_state, apply=True, direct_config=mq_cfg, verify_runner=fail_verify)
    assert not p_failed and mutations(patch_mq) == []
    assert "#45 held: verify-run-failed:sources" in p_lines

    # F4 (R2): exact PR-head Git blob inspection (and diff-base inspection for removed callers)
    # from a base-only keeper checkout where the file is absent locally and verify_word is outside the patch hunk.
    import os
    import subprocess

    git_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def _git(repo: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            env=git_env,
            timeout=30,
        ).stdout.strip()

    bare = tmp_path / "verify_origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True, env=git_env, timeout=30)
    author = tmp_path / "verify_author"
    subprocess.run(["git", "clone", str(bare), str(author)], check=True, capture_output=True, env=git_env, timeout=30)
    (author / "scripts").mkdir()
    (author / "scripts/removed_caller.py").write_text("def old():\n    return verify_word('x')\n")
    (author / "scripts/plain.py").write_text("VALUE = 1\n")
    _git(author, "add", ".")
    _git(author, "commit", "-m", "base")
    _git(bare, "fetch", str(author), "+HEAD:refs/heads/main")
    keeper_repo = tmp_path / "verify_keeper"
    subprocess.run(["git", "clone", str(bare), str(keeper_repo)], check=True, capture_output=True, env=git_env, timeout=30)

    # PR 46: adds scripts/deep_caller.py with verify_word far from the patch hunk (not in keeper checkout).
    _git(author, "checkout", "-b", "pr-46")
    (author / "scripts/deep_caller.py").write_text("def call(c):\n    return c.verify_word('a')\n" + ("# pad\n" * 40) + "X = 2\n")
    _git(author, "add", "scripts/deep_caller.py")
    _git(author, "commit", "-m", "add deep caller")
    pr46_sha = _git(author, "rev-parse", "HEAD")
    _git(bare, "fetch", str(author), "+refs/heads/pr-46:refs/pull/46/head")

    deep_mq = DirectFakeGitHub([pr(number=46, headRefOid=pr46_sha)], repository="unit/public")
    deep_mq.root = keeper_repo
    deep_mq.read_source_blob = None
    deep_mq.queue_enabled = True
    deep_mq.file_rows_by_pr[46] = [{"filename": "scripts/deep_caller.py", "status": "modified", "patch": "@@ -42 +42 @@\n+X = 2\n"}]
    d_lines, d_failed = keeper.run(deep_mq, tmp_path / "verify_deep.json", apply=True, direct_config=mq_cfg, verify_runner=fail_verify)
    assert not d_failed and mutations(deep_mq) == []
    assert "#46 held: verify-run-failed:sources" in d_lines

    # PR 47: removes scripts/removed_caller.py (patch omits verify_word, proven diff base contains it).
    _git(author, "checkout", "main")
    _git(author, "checkout", "-b", "pr-47")
    (author / "scripts/removed_caller.py").unlink()
    _git(author, "add", "-A")
    _git(author, "commit", "-m", "remove caller")
    pr47_sha = _git(author, "rev-parse", "HEAD")
    _git(bare, "fetch", str(author), "+refs/heads/pr-47:refs/pull/47/head")

    rem_mq = DirectFakeGitHub([pr(number=47, headRefOid=pr47_sha)], repository="unit/public")
    rem_mq.root = keeper_repo
    rem_mq.read_source_blob = None
    rem_mq.queue_enabled = True
    rem_mq.file_rows_by_pr[47] = [{"filename": "scripts/removed_caller.py", "status": "removed", "patch": ""}]
    r_lines, r_failed = keeper.run(rem_mq, tmp_path / "verify_rem.json", apply=True, direct_config=mq_cfg, verify_runner=fail_verify)
    assert not r_failed and mutations(rem_mq) == []
    assert "#47 held: verify-run-failed:sources" in r_lines

    # F4 (R3): remote main advances AFTER keeper_repo was cloned, adding verify_word to scripts/plain.py;
    # PR 49 branches from the newer remote main and removes scripts/plain.py -> isolated store resolves
    # merge-base against live remote main (not stale keeper_repo origin/main) and requires "sources".
    _git(author, "checkout", "main")
    (author / "scripts/plain.py").write_text("def late():\n    return verify_word('z')\n")
    _git(author, "add", "scripts/plain.py")
    _git(author, "commit", "-m", "advance main with verify_word caller")
    _git(bare, "fetch", str(author), "+HEAD:refs/heads/main")
    _git(author, "checkout", "-b", "pr-49")
    (author / "scripts/plain.py").unlink()
    _git(author, "add", "-A")
    _git(author, "commit", "-m", "remove late caller")
    pr49_sha = _git(author, "rev-parse", "HEAD")
    _git(bare, "fetch", str(author), "+refs/heads/pr-49:refs/pull/49/head")

    stale_rem_mq = DirectFakeGitHub([pr(number=49, headRefOid=pr49_sha)], repository="unit/public")
    stale_rem_mq.root = keeper_repo
    stale_rem_mq.read_source_blob = None
    stale_rem_mq.queue_enabled = True
    stale_rem_mq.file_rows_by_pr[49] = [{"filename": "scripts/plain.py", "status": "removed", "patch": ""}]
    sr_lines, sr_failed = keeper.run(stale_rem_mq, tmp_path / "verify_stale_rem.json", apply=True, direct_config=mq_cfg, verify_runner=fail_verify)
    assert not sr_failed and mutations(stale_rem_mq) == []
    assert "#49 held: verify-run-failed:sources" in sr_lines

    # F4 (R3): orphan PR with no common ancestor with main cannot prove merge-base -> fails closed ("sources").
    _git(author, "checkout", "--orphan", "pr-50-orphan")
    _git(author, "rm", "-rf", ".")
    (author / "scripts").mkdir()
    (author / "scripts/other.py").write_text("A = 1\n")
    _git(author, "add", ".")
    _git(author, "commit", "-m", "orphan")
    pr50_sha = _git(author, "rev-parse", "HEAD")
    _git(bare, "fetch", str(author), "+refs/heads/pr-50-orphan:refs/pull/50/head")
    assert keeper._verify_run_areas_for_files(
        ["scripts/removed_caller.py"],
        repository="unit/public",
        file_rows=[{"filename": "scripts/removed_caller.py", "status": "removed", "patch": ""}],
        repo_root=keeper_repo,
        head=pr50_sha,
        base_name="main",
        number=50,
    ) == ("sources",)

    # F12 (R3): multi-file clean PR absent locally opens ONE isolated object store per pass,
    # and short-circuits with ZERO store opens when "sources" is already matched or excluded.
    _git(author, "checkout", "main")
    _git(author, "checkout", "-b", "pr-48")
    (author / "scripts/clean_a.py").write_text("VALUE_A = 1\n")
    (author / "scripts/clean_b.py").write_text("VALUE_B = 2\n")
    _git(author, "add", "scripts/clean_a.py", "scripts/clean_b.py")
    _git(author, "commit", "-m", "add two clean files")
    pr48_sha = _git(author, "rev-parse", "HEAD")
    _git(bare, "fetch", str(author), "+refs/heads/pr-48:refs/pull/48/head")

    from lu_machinery.review import record_cf_verdict

    iso_opens = 0
    real_iso = record_cf_verdict.isolated_object_store

    def counting_iso(checkout: Path | None = None) -> Any:
        nonlocal iso_opens
        iso_opens += 1
        return real_iso(checkout)

    orig_iso = record_cf_verdict.isolated_object_store
    record_cf_verdict.isolated_object_store = counting_iso  # type: ignore[assignment]
    try:
        plain_mq = DirectFakeGitHub([pr(number=48, headRefOid=pr48_sha)], repository="unit/public")
        plain_mq.root = keeper_repo
        plain_mq.read_source_blob = None
        plain_mq.queue_enabled = True
        plain_mq.file_rows_by_pr[48] = [
            {"filename": "scripts/clean_a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+VALUE_A = 1\n"},
            {"filename": "scripts/clean_b.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+VALUE_B = 2\n"},
        ]
        pl_lines, pl_failed = keeper.run(plain_mq, tmp_path / "verify_plain.json", apply=True, direct_config=mq_cfg, verify_runner=fail_verify)
        assert not pl_failed and mutations(plain_mq) == ["enqueue"]
        assert "#48 enqueued" in pl_lines
        assert iso_opens == 1

        # Already matched by path -> ZERO isolated store opens.
        iso_opens = 0
        assert keeper._verify_run_areas_for_files(
            ["scripts/clean_a.py", ".mcp/servers/sources/server.py"],
            repository="unit/public",
            file_rows=[
                {"filename": "scripts/clean_a.py", "status": "added", "patch": "+VALUE_A = 1\n"},
                {"filename": ".mcp/servers/sources/server.py", "status": "modified", "patch": "+X = 1\n"},
            ],
            repo_root=keeper_repo,
            head=pr48_sha,
            base_name="main",
            number=48,
        ) == ("sources",)
        assert iso_opens == 0

        # Repository catalog excludes "sources" -> ZERO isolated store opens.
        orig_cat = keeper.prepublish_catalog
        keeper.prepublish_catalog = lambda: {"p": {"github": "unit/api-only", "verify_run_areas": ["api"]}}
        try:
            assert keeper._verify_run_areas_for_files(
                ["scripts/clean_a.py", "lu_machinery/api/state_router.py"],
                repository="unit/api-only",
                repo_root=keeper_repo,
                head=pr48_sha,
                base_name="main",
                number=48,
            ) == ("api",)
            assert iso_opens == 0
        finally:
            keeper.prepublish_catalog = orig_cat
    finally:
        record_cf_verdict.isolated_object_store = orig_iso  # type: ignore[assignment]


def test_pr_ci_infra_failure_alerts_without_rerun(tmp_path: Path) -> None:
    """Defect class: PR CI infrastructure failure triggers an automatic rerun or spams duplicate CTO alerts."""
    cfg = _direct_cfg(allow_infra_reenqueue=True)
    infra_check = {
        "id": 701, "workflow_run_id": 8888, "name": "CI Gate", "head_sha": HEAD_A,
        "status": "completed", "conclusion": "failure", "started_at": "2026-09-23T00:00:00Z",
    }

    # 1. Direct-landing mode (even with allow_infra_reenqueue=True): PR CI infra failure raises ONE
    # claude-cto alert for that head, performs ZERO reruns or PR comments, and does not duplicate on
    # later ticks even when another check on the same head also fails.
    direct = DirectFakeGitHub([pr(number=42)], repository=PRIVATE_REPO)
    direct.checks_by_head[HEAD_A] = [infra_check]
    direct_state = tmp_path / "direct_infra_alert.json"
    lines1, failed1 = keeper.run(direct, direct_state, apply=True, direct_config=cfg)
    assert not failed1 and mutations(direct) == []
    assert "#42 held: CI-red-CI Gate" in lines1
    outbox1 = json.loads(direct_state.read_text())["cto_outbox"]
    assert len(outbox1) == 1 and "8888" in outbox1[0]["body"] and HEAD_A in outbox1[0]["body"]

    direct.checks_by_head[HEAD_A].append({
        "id": 702, "workflow_run_id": 8889, "name": "lint", "head_sha": HEAD_A,
        "status": "completed", "conclusion": "failure", "started_at": "2026-09-23T00:01:00Z",
    })
    _lines2, failed2 = keeper.run(direct, direct_state, apply=True, direct_config=cfg)
    assert not failed2 and mutations(direct) == []
    assert len(json.loads(direct_state.read_text())["cto_outbox"]) == 1

    # 2. Merge-queue mode with activation flags: PR CI infra failure alerts claude-cto ONCE,
    # performs ZERO reruns or enqueues, and does not duplicate on the next tick.
    mq = DirectFakeGitHub([pr(number=43, headRefOid=HEAD_A)], repository="unit/public")
    mq.queue_enabled = True
    mq.checks_by_head[HEAD_A] = [infra_check]
    mq_state = tmp_path / "mq_infra_alert.json"
    mq_cfg = _direct_cfg(repository="unit/public", allow_infra_reenqueue=True)
    mq_lines1, mq_failed1 = keeper.run(mq, mq_state, apply=True, direct_config=mq_cfg)
    assert not mq_failed1 and "enqueue" not in mutations(mq) and "re-enqueue" not in mutations(mq)
    assert "#43 held: CI-red-CI Gate" in mq_lines1
    mq_outbox = json.loads(mq_state.read_text())["cto_outbox"]
    assert len(mq_outbox) == 1 and "8888" in mq_outbox[0]["body"] and HEAD_A in mq_outbox[0]["body"]
    _mq_lines2, mq_failed2 = keeper.run(mq, mq_state, apply=True, direct_config=mq_cfg)
    assert not mq_failed2 and len(json.loads(mq_state.read_text())["cto_outbox"]) == 1

    # 3. Dormant mode (no direct_config, no ownership_path): no CTO alert queued and no mutation.
    dormant = DirectFakeGitHub([pr(number=44, headRefOid=HEAD_A)], repository="unit/public")
    dormant.queue_enabled = True
    dormant.checks_by_head[HEAD_A] = [infra_check]
    dormant_state = tmp_path / "dormant_ci_fail.json"
    _dl, df = keeper.run(dormant, dormant_state, apply=True)
    assert not df and "enqueue" not in mutations(dormant)
    assert json.loads(dormant_state.read_text()).get("cto_outbox", []) == []


@pytest.mark.parametrize("first_read", ["merged", "unread"])
def test_pr_that_left_the_queue_by_merging_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_read: str
) -> None:
    """Defect class: a PR that merges after the snapshot, or whose state is unread, is reported as ejected (#3149)."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"queued": {"42": HEAD_A}, "observed": "2026-09-23T00:00:00Z"}))
    fake = FakeGitHub()
    fake.events = [{"event": "removed_from_merge_queue", "created_at": "2026-09-23T00:00:01Z"}]
    merged = {**fake.fresh, "state": "MERGED"}
    for fake.fresh in ([{}, merged] if first_read == "unread" else [merged]):
        lines, failed = run(fake, path, monkeypatch)
        assert not failed and mutations(fake) == []
        assert "cto_outbox" not in json.loads(path.read_text())
    assert "#42 merged since the snapshot" in lines


@pytest.mark.parametrize("run_found", [False, True])
def test_queue_exit_without_a_failed_run_is_reported_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_found: bool
) -> None:
    """Defect class: an exit with no merge_group run found is announced as an ejection (#3149)."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"queued": {"42": HEAD_A}, "observed": "2026-09-23T00:00:00Z"}))
    fake = FakeGitHub()
    fake.events = [{"event": "removed_from_merge_queue", "created_at": "2026-09-23T00:00:01Z"}]
    if run_found:
        fake.run_rows = [{
            "id": 321, "event": "merge_group", "status": "completed", "conclusion": "failure",
            "created_at": "2026-09-23T00:00:02Z", "head_branch": "gh-readonly-queue/main/pr-42-deadbeef",
        }]
    for _ in range(2):  # The second pass repeats nothing.
        _lines, failed = run(fake, path, monkeypatch)
        assert not failed and "enqueue" not in mutations(fake)
    comments = [body for kind, body in fake.actions if kind == "comment"]
    [report] = json.loads(path.read_text())["cto_outbox"]
    assert report["kind"] == ("queue-ejection" if run_found else "queue-exit-unknown")
    assert ("321" in report["body"]) is run_found
    assert ("cause unknown" in report["body"]) is not run_found
    assert sum("because ejected" in body for body in comments) == run_found
    assert sum("left the merge queue, cause unknown" in body for body in comments) == (not run_found)


def test_ejected_repaired_head_reenqueues_once_only_with_repair_evidence(tmp_path: Path) -> None:
    """Defect class: ejected PR's approved repaired head re-enqueues without repair evidence, fails to re-enqueue with it, or re-enqueues twice."""
    from lu_machinery.review import repair_round

    head_c = "c" * 40
    mq_cfg = _direct_cfg(repository="unit/public", allow_infra_reenqueue=True)

    # 1. Without repair evidence (ordinary new approved head HEAD_B after ejection at HEAD_A): MUST NOT re-enqueue.
    no_proof = DirectFakeGitHub([pr(number=42, headRefOid=HEAD_B)], repository="unit/public")
    no_proof.queue_enabled = True
    no_proof.comments_by_pr[42] = [
        recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", HEAD_A),
        recorded("APPROVED", "2026-09-23T12:10:00.000001+00:00", HEAD_B),
    ]
    no_proof_state = tmp_path / "no_proof.json"
    no_proof_state.write_text(json.dumps({"queued": {}, "ejections": {f"42:{HEAD_A}": [123]}}))
    lines_np, failed_np = keeper.run(
        no_proof, no_proof_state, apply=True, direct_config=mq_cfg, repair_prover=lambda *a, **kw: None,
    )
    assert not failed_np and "enqueue" not in mutations(no_proof) and "re-enqueue" not in mutations(no_proof)
    assert "#42 held: queued-before" in lines_np

    # A consumed legacy receipt remains proof at the current slug for the same PR and heads.
    old, current = "learn-ukrainian/machinery", "agentic-machinery/machinery"
    receipts = tmp_path / "repair_receipts"
    legacy = {
        "schema": repair_round.RECEIPT_SCHEMA,
        "repository": old,
        "pr": 42,
        "lineage_keys": [f"pr:{old}#42"],
        "approved_head": HEAD_A,
        "candidate_head": HEAD_B,
    }
    repair_round.record_admission(receipts, legacy)
    repair_round.record_consumption(receipts, legacy, comment="fixture")
    assert keeper._default_repair_proof(
        no_proof, canonical_repo=current, number=42, head=HEAD_B, base_name="main", head_branch="codex/x",
        comments=[], verdict_login="fixture", repair_receipt_root=receipts, ejected_heads=[HEAD_A],
    ) == "repair-verified"
    assert keeper._default_repair_proof(
        no_proof, canonical_repo=current, number=43, head=HEAD_B, base_name="main", head_branch="codex/x",
        comments=[], verdict_login="fixture", repair_receipt_root=receipts, ejected_heads=[HEAD_A],
    ) is None

    # 2. Real git repo for F5 (cryptographic binding of REPAIR_VERIFIED digest to ejected head)
    # and F8 (isolated fetch clean-base-merge proof from base-only keeper checkout), with timeouts on all git calls.
    import hashlib
    import os
    import subprocess

    git_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def _git(repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            env=git_env,
            timeout=30,
        )
        return proc.stdout.strip()

    origin_bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_bare)], check=True, capture_output=True, env=git_env, timeout=30)
    author_repo = tmp_path / "author_repo"
    subprocess.run(["git", "clone", str(origin_bare), str(author_repo)], check=True, capture_output=True, env=git_env, timeout=30)
    (author_repo / "base.txt").write_text("v1\n")
    _git(author_repo, "add", "base.txt")
    _git(author_repo, "commit", "-m", "base v1")
    _git(origin_bare, "fetch", str(author_repo), "+HEAD:refs/heads/main")
    # Keeper checkout is cloned BEFORE the PR branch or base advancement exists locally.
    keeper_clone = tmp_path / "keeper_clone"
    subprocess.run(["git", "clone", str(origin_bare), str(keeper_clone)], check=True, capture_output=True, env=git_env, timeout=30)
    refs_before = _git(keeper_clone, "for-each-ref")

    # Author creates ejected PR commit (ejected_sha), repaired commit (repaired_sha), and third commit (third_sha).
    _git(author_repo, "checkout", "-b", "pr-42")
    (author_repo / "feature.txt").write_text("feat v1\n")
    _git(author_repo, "add", "feature.txt")
    _git(author_repo, "commit", "-m", "pr feature v1")
    ejected_sha = _git(author_repo, "rev-parse", "HEAD")

    (author_repo / "feature.txt").write_text("feat v2\n")
    _git(author_repo, "add", "feature.txt")
    _git(author_repo, "commit", "-m", "pr repair v2")
    repaired_sha = _git(author_repo, "rev-parse", "HEAD")
    _git(origin_bare, "fetch", str(author_repo), "+refs/heads/pr-42:refs/pull/42/head")
    ab_diff = subprocess.run(
        ["git", "-C", str(author_repo), "diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv", ejected_sha, repaired_sha],
        check=True, capture_output=True, env=git_env, timeout=30,
    ).stdout
    ab_digest = hashlib.sha256(ab_diff).hexdigest()

    # F5 (R2): an unrelated REPAIR_VERIFIED digest (e.g., digest of repaired_sha..third_sha, NOT ejected_sha..third_sha)
    # MUST NOT satisfy the ejected-head repair gate!
    (author_repo / "feature.txt").write_text("feat v3\n")
    _git(author_repo, "add", "feature.txt")
    _git(author_repo, "commit", "-m", "pr v3")
    third_sha = _git(author_repo, "rev-parse", "HEAD")
    _git(origin_bare, "fetch", str(author_repo), "+refs/heads/pr-42:refs/pull/46/head")
    bc_diff = subprocess.run(
        ["git", "-C", str(author_repo), "diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv", repaired_sha, third_sha],
        check=True, capture_output=True, env=git_env, timeout=30,
    ).stdout
    bc_digest = hashlib.sha256(bc_diff).hexdigest()

    unrelated = DirectFakeGitHub([pr(number=46, headRefOid=third_sha)], repository="unit/public")
    unrelated.root = keeper_clone
    unrelated.queue_enabled = True
    unrelated.comments_by_pr[46] = [
        recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", ejected_sha),
        recorded("APPROVED", "2026-09-23T12:10:00.000001+00:00", repaired_sha),
        {
            "body": build_comment(
                sha=third_sha,
                task_id="review-unrelated",
                started="2026-09-23T12:20:00.000001+00:00",
                verdict="APPROVED",
                model="gpt-6.1-sol",
                family="openai",
                reply=f"VERDICT: APPROVE\nREPAIR_VERIFIED: {bc_digest}",
            ),
            "user": {"login": "driver"},
            "author_association": "MEMBER",
            "created_at": "2026-09-23T13:05:00Z",
            "updated_at": "2026-09-23T13:05:00Z",
        },
    ]
    unrelated.checks_by_head[third_sha] = checks(third_sha)
    unrel_state = tmp_path / "unrelated_repair.json"
    unrel_state.write_text(json.dumps({"queued": {}, "ejections": {f"46:{ejected_sha}": [123]}}))
    unrel_lines, unrel_failed = keeper.run(unrelated, unrel_state, apply=True, direct_config=mq_cfg)
    assert not unrel_failed and "enqueue" not in mutations(unrelated)
    assert "#46 held: queued-before" in unrel_lines

    # With REPAIR_VERIFIED bound to the exact delta ejected_sha..repaired_sha: re-enqueues ONCE.
    repaired = DirectFakeGitHub([pr(number=42, headRefOid=repaired_sha)], repository="unit/public")
    repaired.root = keeper_clone
    repaired.queue_enabled = True
    approved_b = {
        "body": build_comment(
            sha=repaired_sha,
            task_id="review-repair",
            started="2026-09-23T12:10:00.000001+00:00",
            verdict="APPROVED",
            model="gpt-6.1-sol",
            family="openai",
            reply=f"VERDICT: APPROVE\nREPAIR_VERIFIED: {ab_digest}",
        ),
        "user": {"login": "driver"},
        "author_association": "MEMBER",
        "created_at": "2026-09-23T13:00:00Z",
        "updated_at": "2026-09-23T13:00:00Z",
    }
    repaired.comments_by_pr[42] = [
        recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", ejected_sha),
        approved_b,
    ]
    repaired.checks_by_head[repaired_sha] = checks(repaired_sha)
    rep_state = tmp_path / "repaired.json"
    rep_state.write_text(json.dumps({"queued": {}, "ejections": {f"42:{ejected_sha}": [123]}}))
    lines_ok, failed_ok = keeper.run(repaired, rep_state, apply=True, direct_config=mq_cfg)
    assert not failed_ok
    assert [action for action in repaired.actions if action[0] == "enqueue"] == [("enqueue", (42, repaired_sha))]
    assert "#42 re-enqueued (repaired:repair-verified)" in lines_ok
    assert not any(name == "comment" for name, _ in repaired.actions)

    # If repaired_sha is later ejected and a third head HEAD_C is pushed with repair evidence,
    # the keeper MUST NOT re-enqueue a second time and alerts claude-cto once.
    saved = json.loads(rep_state.read_text())
    saved["queued"] = {}
    saved["ejections"][f"42:{repaired_sha}"] = [124]
    rep_state.write_text(json.dumps(saved))
    repaired.rows = [pr(number=42, headRefOid=head_c)]
    repaired.fresh_by_pr[42] = {**repaired.rows[0], "state": "OPEN", "labels": []}
    repaired.comments_by_pr[42].append(recorded("APPROVED", "2026-09-23T12:20:00.000001+00:00", head_c))
    repaired.checks_by_head[head_c] = checks(head_c)
    lines_twice, failed_twice = keeper.run(
        repaired, rep_state, apply=True, direct_config=mq_cfg, repair_prover=lambda *a, **kw: "repair-verified",
    )
    assert not failed_twice
    assert [action for action in repaired.actions if action[0] == "enqueue"] == [("enqueue", (42, repaired_sha))]
    assert "#42 held: repaired-reenqueue-exhausted" in lines_twice
    outbox = json.loads(rep_state.read_text())["cto_outbox"]
    assert len(outbox) == 1 and "repaired-reenqueue-exhausted" in outbox[0]["body"]

    # 3. Clean base merge proof also re-enqueues once; dormant flag blocks it.
    clean = DirectFakeGitHub([pr(number=43, headRefOid=HEAD_B)], repository="unit/public")
    clean.queue_enabled = True
    clean.comments_by_pr[43] = [
        recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", HEAD_A),
        recorded("APPROVED", "2026-09-23T12:10:00.000001+00:00", HEAD_B),
    ]
    dormant_state = tmp_path / "clean_dormant.json"
    dormant_state.write_text(json.dumps({"queued": {}, "ejections": {f"43:{HEAD_A}": [200]}}))
    _dl, df = keeper.run(
        clean, dormant_state, apply=True, direct_config=_direct_cfg(repository="unit/public", allow_infra_reenqueue=False),
        repair_prover=lambda *a, **kw: "clean-base-merge",
    )
    assert not df and "enqueue" not in mutations(clean) and "re-enqueue" not in mutations(clean)

    clean_state = tmp_path / "clean_ok.json"
    clean_state.write_text(json.dumps({"queued": {}, "ejections": {f"43:{HEAD_A}": [200]}}))
    clean_lines, clean_failed = keeper.run(
        clean, clean_state, apply=True, direct_config=mq_cfg, repair_prover=lambda *a, **kw: "clean-base-merge",
    )
    assert not clean_failed
    assert [action for action in clean.actions if action[0] == "enqueue"] == [("enqueue", (43, HEAD_B))]
    assert "#43 re-enqueued (repaired:clean-base-merge)" in clean_lines

    # F5 (R1): a prior queue stay without a confirmed ejection (only keeper revocation
    # in ejection_alerts, no ejections entry) MUST NOT re-enqueue even with REPAIR_VERIFIED.
    not_ejected = DirectFakeGitHub([pr(number=44, headRefOid=repaired_sha)], repository="unit/public")
    not_ejected.root = keeper_clone
    not_ejected.queue_enabled = True
    not_ejected.comments_by_pr[44] = [
        recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", ejected_sha),
        approved_b,
    ]
    not_ejected.checks_by_head[repaired_sha] = checks(repaired_sha)
    not_ejected_state = tmp_path / "not_ejected.json"
    not_ejected_state.write_text(json.dumps({
        "queued": {},
        "ejection_alerts": {f"44:{ejected_sha}": "2026-09-23T12:05:00Z"},
    }))
    ne_lines, ne_failed = keeper.run(not_ejected, not_ejected_state, apply=True, direct_config=mq_cfg)
    assert not ne_failed and "enqueue" not in mutations(not_ejected) and "re-enqueue" not in mutations(not_ejected)
    assert "#44 held: queued-before" in ne_lines

    # F8: default clean-base-merge proof fetches missing PR/base objects into an isolated store
    # from a base-only keeper checkout without mutating the keeper checkout's refs.
    _git(author_repo, "checkout", "main")
    (author_repo / "base.txt").write_text("v2\n")
    _git(author_repo, "add", "base.txt")
    _git(author_repo, "commit", "-m", "base v2")
    new_base = _git(author_repo, "rev-parse", "HEAD")
    _git(origin_bare, "fetch", str(author_repo), "+refs/heads/main:refs/heads/main")

    _git(author_repo, "checkout", "-b", "pr-45", ejected_sha)
    _git(author_repo, "merge", "--no-edit", "main")
    merged_sha = _git(author_repo, "rev-parse", "HEAD")
    _git(origin_bare, "fetch", str(author_repo), "+refs/heads/pr-45:refs/pull/45/head")

    # Confirm keeper_clone does NOT have merged_sha locally before keeper.run().
    assert subprocess.run(
        ["git", "-C", str(keeper_clone), "cat-file", "-e", f"{merged_sha}^{{commit}}"],
        capture_output=True,
        timeout=30,
    ).returncode != 0

    real_clean = DirectFakeGitHub([pr(number=45, headRefOid=merged_sha)], repository="unit/public")
    real_clean.root = keeper_clone
    real_clean.queue_enabled = True
    real_clean.base_heads["main"] = new_base
    real_clean.comments_by_pr[45] = [
        recorded("APPROVED", "2026-09-23T12:00:00.000001+00:00", ejected_sha),
        recorded("APPROVED", "2026-09-23T12:10:00.000001+00:00", merged_sha),
    ]
    real_clean.checks_by_head[merged_sha] = checks(merged_sha)
    real_clean_state = tmp_path / "real_clean.json"
    real_clean_state.write_text(json.dumps({"queued": {}, "ejections": {f"45:{ejected_sha}": [300]}}))
    rc_lines, rc_failed = keeper.run(real_clean, real_clean_state, apply=True, direct_config=mq_cfg)
    assert not rc_failed
    assert [action for action in real_clean.actions if action[0] == "enqueue"] == [("enqueue", (45, merged_sha))]
    assert "#45 re-enqueued (repaired:clean-base-merge)" in rc_lines
    assert _git(keeper_clone, "for-each-ref") == refs_before


def test_many_shard_jobs_of_one_run_with_no_failing_test_node_produce_one_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: per-shard alert flood.

    Shard jobs that share one PR set and one run-id set, and name no failing test node, are one
    CTO report. A failing test node on those same runs stays its own report.
    """
    client = keeper.GitHub(tmp_path, "unit/public")
    calls: list[tuple[object, ...]] = []

    def _call(*args: object) -> str:
        calls.append(args)
        return (
            "pytest (1)\tSet up job\t2026-11-24T00:00:00.0000000Z "
            "##[error]Process completed with exit code 100.\n"
            "pytest (1)\tSet up job\t2026-11-24T00:00:01.0000000Z "
            "E: Failed to fetch http://snapshot.ubuntu.com/ubuntu 503 Service Unavailable @octocat\n"
        )

    monkeypatch.setattr(client, "call", _call)
    nodes, setup_line = client.job_failure(7)
    expected = "E: Failed to fetch http://snapshot.ubuntu.com/ubuntu 503 Service Unavailable @octocat"
    assert nodes == [] and setup_line == expected
    assert len(calls) == 1 and calls[0][-3:] == ("--job", "7", "--log")

    def _only_runner(*_args: object) -> str:
        return (
            "pytest (1)\tRun pytest\t2026-11-24T00:00:00.0000000Z "
            "##[error]Process completed with exit code 137.\n"
        )

    monkeypatch.setattr(client, "call", _only_runner)
    nodes, error = client.job_failure(8)
    assert nodes == [] and error is None

    def _pytest_assertion(*_args: object) -> str:
        return (
            "pytest (1)\tRun pytest\t2026-11-24T00:00:00.0000000Z "
            "FAILED tests/my-dir/test_x.py::test_y - AssertionError\n"
            "pytest (1)\tRun pytest\t2026-11-24T00:00:01.0000000Z "
            "E   assert 'HTTP 503 from upstream' == ''\n"
        )

    monkeypatch.setattr(client, "call", _pytest_assertion)
    nodes, error = client.job_failure(9)
    assert nodes == [] and error is None

    class _AnnotatedJobs:
        def timeline(self, number: int) -> list[dict[str, Any]]:
            return [
                {"event": "added_to_merge_queue", "created_at": "2026-09-23T00:00:00Z"},
                {"event": "removed_from_merge_queue", "created_at": "2026-09-23T00:00:01Z"},
            ]

        def created_at(self, number: int) -> str:
            return "2026-09-01T00:00:00Z"

        def runs(self, since: str) -> list[dict[str, Any]]:
            return [{
                "id": 45339348369,
                "event": "merge_group",
                "conclusion": "failure",
                "created_at": "2026-09-23T00:00:02Z",
                "updated_at": "2026-09-23T00:00:03Z",
                "head_branch": "gh-readonly-queue/main/pr-42-deadbeef",
            }]

        def jobs(self, run_id: int) -> list[dict[str, Any]]:
            return [{
                "id": 9,
                "name": "pytest (1)",
                "conclusion": "failure",
                "annotations": [{"message": "HTTP 503 from snapshot.ubuntu.com"}],
            }]

        def failed_tests(self, job_id: int) -> list[str]:
            return []

    _detail, failed_jobs, failed_tests, run_id, run_ids, setup = keeper._drop_detail(
        _AnnotatedJobs(), 42, HEAD_A, "2026-09-23T00:00:00Z"
    )
    assert failed_jobs == ["pytest (1)"] and failed_tests == {} and run_id == 45339348369
    assert run_ids == [45339348369]
    assert setup == {"pytest (1)": "HTTP 503 from snapshot.ubuntu.com"}

    shards = [f"pytest ({index})" for index in range(1, 25)]
    stamp = "2999-01-01T00:00:00+00:00"
    failures: list[dict[str, Any]] = []
    for number, shard_run in ((42, 45339348369), (43, 45339348370)):
        for job in shards:
            failures.append({"job": job, "pr": number, "at": stamp, "run_id": shard_run})
    failures[0]["setup_error"] = setup_line
    node = "tests/test_example.py::test_keeps_its_own_report"
    for number, shard_run in ((42, 45339348369), (43, 45339348370)):
        failures.append({"job": "pytest (1)", "pr": number, "at": stamp, "run_id": shard_run, "test": node})
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"queued": {}, "drops": {}, "failures": failures}))
    fake = FakeGitHub()
    lines, failed = run(fake, path, monkeypatch)
    assert not failed, lines

    def _bodies(kind_phrase: str) -> list[dict[str, Any]]:
        return [
            entry for entry in json.loads(path.read_text()).get("cto_outbox", [])
            if entry["kind"] == "queue-test-defect" and kind_phrase in entry["body"]
        ]

    infra = _bodies("No failing test node was read")
    node_reports = _bodies("never infrastructure and is never rerun")
    assert len(infra) == 1 and len(node_reports) == 1
    body = infra[0]["body"]
    for job in shards:
        assert f"`{job}`" in body
    assert "#42" in body and "#43" in body
    assert "45339348369" in body and "45339348370" in body
    assert keeper.code_span(setup_line, keeper.DISPLAY_REASON_LIMIT) in body
    assert "http://" not in body and "@" not in body
    assert "Setup error: setup error not read." not in body
    assert "a failure with no failing test node is infrastructure" in body
    assert f"`{node}`" in node_reports[0]["body"]
    job_lines = [line for line in lines if line.startswith("repeated job failure:")]
    assert len(job_lines) == 1 and "pytest (1)" in job_lines[0] and "pytest (24)" in job_lines[0]
    run(fake, path, monkeypatch)
    again = _bodies("No failing test node was read")
    assert len(again) == 1 and again[0]["key"] == infra[0]["key"] and again[0]["body"] == body


def test_merge_queue_keeper_refuses_non_ascii_pr_keys_and_slugs(tmp_path):
    """Defect class: Unicode-digit state keys or non-ASCII slugs bypass keeper state and canonical slug guards."""
    bad_state = tmp_path / "state.json"
    bad_state.write_text(json.dumps({"queued": {}, "tracked": {"\u0664\u0662": {"head": "a" * 40}}}))
    with pytest.raises(keeper.KeeperError, match="malformed"):
        keeper._load(bad_state)
    assert keeper._canonical_slug("learn-u\u212arainian/machinery") == "unknown"
    assert keeper._canonical_slug("\u00a0learn-ukrainian/machinery") == "unknown"
    assert keeper._repeat_kind("#42 remains queued") == "steady"
    assert keeper._repeat_kind("#\u0664\u0662 remains queued") == "once"


@pytest.mark.parametrize("failure", ["event-log", "github-read"])
def test_ci_result_telemetry_failure_never_changes_the_keeper_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """Defect class: a ci.result telemetry failure (the event-log write or one of its GitHub reads) escapes the
    keeper pass or changes what it decides, prints or mutates; or it fails silently, with no typed log line."""
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.telemetry import emit

    repos = {"pub": FleetRepo(key="pub", github="unit/public", local_name="pub", role="public-labs")}
    monkeypatch.setattr(emit, "load_fleet_repos", lambda: repos)
    batch = tmp_path / "batch"
    batch.mkdir()
    monkeypatch.setattr(emit, "default_batch_state", lambda: batch)

    class TelemetryGitHub(FakeGitHub):
        repository = "unit/public"

        def __init__(self) -> None:
            super().__init__()
            actions_row = {"id": 2, "app": {"id": 15368, "slug": "github-actions"},
                           "details_url": "https://github.com/unit/public/actions/runs/9001/job/2"}
            self.check_rows = [{**row, **actions_row} if row["name"] == "CI Gate" else row for row in self.check_rows]

        def run(self, run_id: int) -> dict[str, Any]:
            if failure == "github-read":
                raise keeper.KeeperError("run read failed")
            return {"id": run_id, "run_attempt": 1, "head_sha": HEAD_A, "status": "completed", "conclusion": "success",
                    "pull_requests": [{"number": 42}]}

        def attempt_jobs(self, run_id: int, attempt: int) -> list[dict[str, Any]]:
            return [{"id": 2, "name": "CI Gate", "status": "completed", "run_id": run_id, "head_sha": HEAD_A,
                     "conclusion": "success"}]

        def check_annotations(self, check_run_id: int) -> list[dict[str, Any]]:
            return []

        def head_commit_message(self, sha: str) -> str:
            return "a change"

    def keeper_pass(name: str) -> tuple[list[str], bool, list[tuple[str, Any]]]:
        fake = TelemetryGitHub()
        lines, failed = keeper.run(fake, tmp_path / f"{name}.json", apply=True)
        return lines, failed, fake.actions

    if failure == "event-log":
        def broken_append(*_args: Any, **_kwargs: Any) -> str:
            raise OSError("event log unwritable")

        monkeypatch.setattr(emit, "append_event", broken_append)
    with caplog.at_level("WARNING", logger=keeper.__name__):
        failing = keeper_pass("failing")
    assert f"telemetry ci.result for PR 42 not written: {'error' if failure == 'event-log' else 'error: KeeperError'}" in [
        record.getMessage() for record in caplog.records if record.name == keeper.__name__]
    assert not list(emit.events_root(batch).rglob("*.jsonl"))
    monkeypatch.setattr(keeper, "_emit_ci_result", lambda *_args, **_kwargs: "off")
    assert failing == keeper_pass("baseline")  # same lines, failure flag and GitHub mutations as with no telemetry
    assert ("enqueue", (42, HEAD_A)) in failing[2]


_CI_HEAD, _CI_MERGE = "e" * 40, "f" * 40
_CI_TRACE = {"trace_id": "4bf92f3577b34da6a3ce929d0e0e4736", "span_id": "00f067aa0ba902b7"}


class _CiGitHub:
    """The keeper's reads of one shared head's CI: each Actions run, its attempt's jobs, notice and head commit."""

    repository = "example-org/priv"

    def __init__(self, prs_by_run: dict[int, list[int]]) -> None:
        self.runs = {run_id: {"id": run_id, "run_attempt": 1, "head_sha": _CI_HEAD, "status": "completed",
                              "conclusion": "success", "pull_requests": [{"number": pr} for pr in prs]}
                     for run_id, prs in prs_by_run.items()}

    def run(self, run_id: int) -> dict[str, Any]:
        return self.runs[run_id]

    def attempt_jobs(self, run_id: int, attempt: int) -> list[dict[str, Any]]:
        return [{"id": run_id, "name": "CI Gate", "status": "completed", "run_id": run_id, "run_attempt": attempt,
                 "head_sha": _CI_HEAD, "conclusion": "success"}]

    def check_annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        note = {"kind": "ci-tested-commit", "head_sha": _CI_HEAD, "tested_sha": _CI_MERGE, "run_id": check_run_id,
                "run_attempt": self.runs[check_run_id]["run_attempt"]}
        return [{"path": ".github", "line": 1, "level": "notice", "message": json.dumps(note)}]

    def head_commit_message(self, sha: str) -> str:
        return "feat: a change\n\nX-Agent: claude/owner-task\n"


def _ci_gate(run_id: int) -> dict[str, Any]:
    return {"id": run_id, "name": "CI Gate", "head_sha": _CI_HEAD, "status": "completed", "conclusion": "success",
            "app": {"id": 15368, "slug": "github-actions"},
            "details_url": f"https://github.com/example-org/priv/actions/runs/{run_id}/job/{run_id}"}


@pytest.fixture
def ci_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.telemetry import emit

    state = tmp_path / "state"
    tasks = state / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    repos = {"priv": FleetRepo(key="priv", github="example-org/priv", local_name="priv", role="private-labs")}
    monkeypatch.setattr(emit, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(emit, "default_batch_state", lambda: tasks.parent)
    monkeypatch.setattr(emit, "disk_space", lambda _p: emit.DiskSpace(available=50 * 2**30, total=100 * 2**30))
    return tasks.parent


def _ci_events(batch_state: Path) -> list[dict[str, Any]]:
    from lu_machinery.telemetry import emit

    return [json.loads(line) for path in sorted((emit.events_root(batch_state) / "private").glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def test_ci_result_skips_gate_run_not_naming_this_pr(ci_state: Path) -> None:
    """Defect class: CI result misattributed to another PR on the same head. Check runs are read by commit, so a
    head two PRs share shows both PRs' runs; a run is credited only to the PR its own pull_requests[] names, a run
    naming several PRs is never exact, and each run keeps its own event and id."""
    gh = _CiGitHub({9001: [7], 9002: [8], 9003: [7, 8]})
    gates = [_ci_gate(9001), _ci_gate(9002), _ci_gate(9003)]

    assert keeper._emit_ci_result(gh, 8, _CI_HEAD, [_ci_gate(9001)]) == "skipped"
    assert _ci_events(ci_state) == []
    assert keeper._emit_ci_result(gh, 8, _CI_HEAD, gates) == "skipped; written; written"
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, gates) == "written; skipped; written"
    events = {(event["pr"], event["run_id"]): (event["ci_binding"], event["conclusion"])
              for event in _ci_events(ci_state)}
    assert events == {(8, 9002): ("exact", "success"), (8, 9003): ("ambiguous", "unknown"),
                      (7, 9001): ("exact", "success"), (7, 9003): ("ambiguous", "unknown")}


def test_head_owner_keeps_record_pr_and_head(ci_state: Path) -> None:
    """Defect class: a trailer-named task gets another PR's CI span. The PR author writes the X-Agent trailer, so it
    only locates a candidate record: the record's own pr and head_sha decide, never the observed PR and head."""
    from lu_machinery.dispatcher import store

    record = {"task_id": "owner-task", "repo": "priv", **_CI_TRACE, "pr": 5, "head_sha": "9" * 40}
    store._write(store.record_path("owner-task"), record, exclusive=True)
    gh = _CiGitHub({9001: [7]})

    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "written"
    (event,) = _ci_events(ci_state)
    assert (event["ci_binding"], event["ownership"], event.get("span_id")) == ("exact", "unknown", None)
    assert [(owner["task_id"], owner["pr"], owner["head_sha"]) for owner in keeper._head_owners(
        gh, _CI_HEAD, "priv")] == [("owner-task", 5, "9" * 40)]

    store._write(store.record_path("owner-task"), {**record, "pr": 7, "head_sha": _CI_HEAD}, exclusive=False)
    gh.runs[9001]["run_attempt"] = 2
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "written"
    owned = _ci_events(ci_state)[-1]
    assert (owned["ownership"], owned["trace_id"], owned["span_id"]) == ("single", _CI_TRACE["trace_id"],
                                                                         _CI_TRACE["span_id"])


def _failed_pr_attempt(
    state: Path, monkeypatch: pytest.MonkeyPatch, *, created_at: str, lint: bool = False, delayed: bool = False,
) -> tuple[_CiGitHub, list[int], list[int]]:
    run_id = 9001
    downloaded: list[int] = []
    listed: list[int] = []
    job_name = "PR repository invariants" if lint else "pytest (1)"
    artifact_name = "pr-invariants-proof" if lint else "pytest-junit-shard-1"
    filename = "pr-repo-wide.xml" if lint else "pytest-shard-1.xml"
    upload_name = "Run actions/upload-artifact@pinned" if lint else "Upload pytest JUnit report"
    steps = [{"name": upload_name, "conclusion": "success",
              "started_at": "2026-12-02T03:02:00Z", "completed_at": "2026-12-02T03:02:01Z"}]
    if delayed:
        steps.append({**steps[0], "name": "Retry pytest JUnit report upload"})
        steps[0].update(started_at="2026-12-02T03:01:00Z", completed_at="2026-12-02T03:01:01Z")

    class FailedCi(_CiGitHub):
        root = state

        def attempt_jobs(self, run_id: int, attempt: int) -> list[dict[str, Any]]:
            gate, = super().attempt_jobs(run_id, attempt)
            return [
                {**gate, "conclusion": "failure"},
                {**gate, "id": 9002, "name": job_name, "conclusion": "success" if lint else "failure",
                 "started_at": "2026-12-02T03:00:00Z", "completed_at": "2026-12-02T03:02:01Z",
                 "steps": steps},
                {**gate, "id": 9003, "name": "Ruff", "conclusion": "failure" if lint else "success"},
            ]

        def json(self, request: Any) -> dict[str, Any]:
            assert request.verb == "read-run-artifacts" and request.fields["number"] == run_id
            listed.append(run_id)
            return {"total_count": 1, "artifacts": [
                {"id": 100, "name": artifact_name, "expired": False, "size_in_bytes": 512,
                 "created_at": created_at, "workflow_run": {"id": run_id, "head_sha": _CI_HEAD}},
            ]}

    def request_run(request: Any, **kwargs: Any) -> subprocess.CompletedProcess:
        assert request.verb == "read-artifact-archive"
        downloaded.append(request.fields["number"])
        if delayed and len(downloaded) == 1:
            return subprocess.CompletedProcess([], 1)
        case = '<testcase classname="tests.test_sample" name="test_result">'
        if not lint:
            case += '<failure message="fixture failure"/>'
        with zipfile.ZipFile(kwargs["stdout"], "w") as archive:
            archive.writestr(filename, f"<testsuite>{case}</testcase></testsuite>")
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(keeper, "request_run", request_run)
    gh = FailedCi({run_id: [7]})
    gh.runs[run_id].update(run_attempt=2, conclusion="failure", event="pull_request")
    return gh, downloaded, listed


def _pr_failure_report(state: Path) -> tuple[dict[str, Any], str]:
    from lu_machinery.telemetry import process_report, query

    read = query.open_read(state, query.TRUSTED_CALLER)
    report = process_report.build(read, rows=lambda: ([], {}), first_pass=lambda _: process_report._block(0, 0, 0))
    metric = next(metric for metric in report["result"]["metrics"] if metric["id"] == "ci_failure_rate")
    return metric["this_week"]["detail"]["failed_by_kind"], process_report.render_text(report)


def test_pr_failure_report_counts_the_failed_node_after_a_proof_download_retry(
    ci_state: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: the keeper discards exact failed-shard proof, or dedup prevents its retry."""
    gh, downloaded, listed = _failed_pr_attempt(ci_state, monkeypatch, created_at="2026-12-02T03:02:00Z", delayed=True)
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "written"
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "duplicate"
    kinds, text = _pr_failure_report(ci_state)
    assert kinds == {"test_node": 1, "infrastructure": 0, "unknown": 0}
    assert "'test_node': 1" in text
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "duplicate"
    assert downloaded == [100, 100]
    assert listed == [9001, 9001]


def test_pr_failure_report_refuses_another_attempts_proof(ci_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: prior-attempt XML is credited to a failing rerun with no matching proof."""
    from lu_machinery.telemetry import query

    gh, downloaded, listed = _failed_pr_attempt(ci_state, monkeypatch, created_at="2026-12-02T02:02:00Z")
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "written"
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "duplicate"
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "duplicate"
    kinds, _ = _pr_failure_report(ci_state)
    assert kinds == {"test_node": 0, "infrastructure": 0, "unknown": 1}
    directory = query.junit_root(ci_state) / "priv" / "9001" / "2"
    assert directory.is_dir() and not list(directory.glob("*.xml"))
    assert downloaded == []
    assert listed == [9001, 9001]


def test_pr_failure_report_names_the_lint_check_beside_clean_junit(
    ci_state: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: clean JUnit from a parallel job is mistaken for infrastructure evidence."""
    gh, downloaded, listed = _failed_pr_attempt(ci_state, monkeypatch, created_at="2026-12-02T03:02:00Z", lint=True)
    assert keeper._emit_ci_result(gh, 7, _CI_HEAD, [_ci_gate(9001)]) == "written"
    kinds, text = _pr_failure_report(ci_state)
    assert kinds == {"test_node": 0, "infrastructure": 0, "unknown": 0, "check: Ruff": 1}
    assert "'check: Ruff': 1" in text
    assert downloaded == [100]
    assert listed == [9001]


def test_keeper_reads_only_relevant_ci_history_and_still_acts_on_changes(ci_state, monkeypatch):
    """Previous attempts are telemetry alone. Every pass must still see the current landing evidence."""
    from lu_machinery.telemetry import emit, reader

    class ObservedGitHub(FakeGitHub):
        def head_commit_message(self, _sha):
            return "a change"

    monkeypatch.setattr(emit, "fleet_repo_of", lambda _slug: ("priv", "private"))
    fake = ObservedGitHub()
    path = ci_state / "keeper.json"
    old = emit.ci_result_event(repo="priv", visibility="private", pr=7, pr_head_sha=HEAD_A, runs=[{}],
                               tested_sha=None, jobs=None, jobs_attempt=None, owners=())
    assert emit.append_event(ci_state, old) == "written"
    decoded = []
    original = reader._decode

    def counted(line, limits):
        event = original(line, limits)
        if event:
            decoded.append(event.get("pr"))
        return event

    monkeypatch.setattr(reader, "_decode", counted)

    def tick():
        fake.actions.clear()
        fake.fresh = {**fake.row, "labels": fake.row["labels"]["nodes"], "state": "OPEN"}
        _, failed = keeper.run(fake, path, apply=True)
        assert not failed
        return mutations(fake)

    approval = fake.comments_rows[0]
    fake.comments_rows = []
    assert "enqueue" not in tick()
    decoded.clear()
    assert "enqueue" not in tick()
    assert decoded == [42]
    fake.comments_rows = [approval]
    assert tick() == ["enqueue"]
    fake.row["isInMergeQueue"] = True
    fake.row["labels"] = {"nodes": [{"name": "hold"}], "totalCount": 1, "pageInfo": {"hasNextPage": False}}
    assert "dequeue" in tick()

    fake = ObservedGitHub(pr(number=43))
    fake.check_rows = checks(status="in_progress")
    assert "enqueue" not in tick()
    fake.check_rows = checks()
    assert tick() == ["enqueue"]
    fake.row.update(isInMergeQueue=True, headRefOid=HEAD_B)
    fake.check_rows = checks(HEAD_B)
    assert "dequeue" in tick()
    assert any(e["pr_head_sha"] == HEAD_B for e in _ci_events(ci_state))

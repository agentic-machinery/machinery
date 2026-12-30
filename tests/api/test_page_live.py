"""One page as it is now: both rows by the same rules, changes at the next look, and a named age for a silent source (#2805)."""

from __future__ import annotations

import base64
import json
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import main as api_main
from lu_machinery.api import page_history, page_life, page_live
from lu_machinery.api.monitor_context import MonitorContext, fixture_context
from lu_machinery.common import github_client
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.telemetry import emit as telemetry_emit
from tests.api.test_page_life import _a1_workflow, _edition_digest, _git_commit_all, _populate_sample_repo, _write_json

PAGE = "bio/oleksa-dovbush"
URL = f"/api/state/page-live/v1/{PAGE}"
CHECK = "site/src/data/source-checks/bio/oleksa-dovbush.json"
DRAFT = "plans/bio-drafts/oleksa-dovbush/draft.md"


class GitHub:
    """The REST answers for branches of a local repository."""

    def __init__(self, repo: Path) -> None:
        self.repo, self.main, self.open, self.merged = repo, "", {}, {}
        self.foreign: set[int] = set()
        self.runs: list[dict[str, Any]] = []
        self.places: dict[int, dict[str, Any]] = {}
        self.fault: Exception | None = None
        self.deployments: list[dict[str, Any]] = []  # the newest first, each with its ``states``
        self.asked: list[str] = []
        self.last: str | None = None  # the question that uses up the limit
        self.ended = page_live._utc(datetime.now(UTC).timestamp() - 60)  # when a pull request was merged or closed
        self.main = self.git("rev-parse", "HEAD")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True, timeout=30).stdout.strip()

    def propose(self, number: int, change: Callable[[], None]) -> str:
        """A pull request with one commit; the checkout goes back to where it was."""
        self.git("checkout", "-q", "-b", f"pr-{number}-{uuid4().hex[:6]}")
        change()
        head = _git_commit_all(self.repo, f"Version of {number}")
        self.git("checkout", "-q", "-")
        self.open[number] = head
        return head

    def __call__(self, endpoint: str) -> Any:
        if self.fault:
            raise self.fault
        self.asked.append(endpoint)
        url = urlsplit(endpoint)
        if url.path == self.last:
            self.fault = RuntimeError("github_rate_limited")
        query = {key: value[0] for key, value in parse_qs(url.query).items()}
        parts = url.path.split("/")
        if url.path == "commits/main":
            return {"sha": self.main, "commit": {"committer": {"date": self.git("log", "-1", "--format=%cI", self.main)}}}
        if url.path == "pulls":
            return [{"number": n, "title": f"Change {n}", "html_url": f"https://github.com/o/r/pull/{n}", "draft": False,
                     "head": {"sha": head, "repo": {"id": 2} if n in self.foreign else {"id": 1}}, "base": {"repo": {"id": 1}}}
                    for n, head in self.open.items()]
        if parts[0] == "pulls" and parts[-1] == "files":
            names = {"A": "added", "M": "modified", "D": "removed", "R": "renamed"}
            rows = [line.split("\t") for line in self.git("diff", "-M", "--name-status", f"main...{self.open[int(parts[1])]}").splitlines()]
            return [{"filename": paths[-1], "status": names[kind[0]], **({"previous_filename": paths[0]} if kind[0] == "R" else {})}
                    for kind, *paths in rows]
        if parts[0] == "pulls":
            return {"merged_at": self.ended if int(parts[1]) in self.merged else None,
                    "closed_at": self.ended, "merge_commit_sha": self.merged.get(int(parts[1]))}
        if url.path == "deployments":
            return self.deployments
        if parts[0] == "deployments":
            return next(row["states"] for row in self.deployments if row["id"] == int(parts[1]))
        if parts[-1] == "check-runs":
            return {"check_runs": self.runs}
        if parts[0] == "contents":
            body = self.git("show", f"{query['ref']}:{unquote('/'.join(parts[1:]))}")
            if len(body) > 1_000_000:
                return {"encoding": "none", "content": ""}
            return {"encoding": "base64", "content": base64.b64encode(body.encode()).decode()}
        sha, date = self.git("log", "-1", "--format=%H %cI", query["sha"], "--", query["path"]).split()
        return [{"sha": sha, "commit": {"committer": {"date": date}}}]


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MonitorContext:
    plane = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    with AuthorityService(root=plane):
        pass
    repo = tmp_path / "content"
    _populate_sample_repo(repo)
    subprocess.run(["git", "branch", "-M", "main"], cwd=repo, check=True, timeout=30)
    found = fixture_context(tmp_path)
    found.roots.resolved_tasks_dir.mkdir(parents=True, exist_ok=True)
    return replace(found, roots=replace(found.roots, project_root=repo))


class Watch:
    """Looks with a clock and with GitHub reads that the test starts itself."""

    def __init__(self, ctx: MonitorContext, monkeypatch: pytest.MonkeyPatch) -> None:
        import time

        self.now = time.time()
        self.github = GitHub(ctx.roots.project_root)
        self.live = page_live.Live(ctx, get=self.github, queue=self._queue, clock=lambda: self.now)
        monkeypatch.setattr(self.live, "_wake", lambda: None)
        monkeypatch.setattr(self.live, "_wake_local", self.live._refresh_local)

    def _queue(self, numbers: list[int]) -> dict[int, dict[str, Any]]:
        return {n: page_live._queue_of(row) for n, row in self.github.places.items() if n in numbers}

    def look(self, known: str | None = None) -> dict[str, Any]:
        self.now += 5
        return self.live.look(PAGE, known)

    def after_github(self) -> dict[str, Any]:
        self.live._refresh()
        return self.look()


@pytest.fixture
def watch(ctx: MonitorContext, monkeypatch: pytest.MonkeyPatch) -> Watch:
    return Watch(ctx, monkeypatch)


def _states(row: dict[str, Any]) -> dict[str, str]:
    return {step["id"]: step["status"] for step in row["steps"]}


def _raise(fault: Exception) -> Any:
    raise fault


def _task(ctx: MonitorContext, name: str, **fields: Any) -> dict[str, Any]:
    """One task record, written as the dispatcher writes it."""
    record = {"task_id": name, "run_nonce": f"{len(name):032x}", "agent": "agy", "model": "gemini-4-neon-high", "status": "running",
              "mode": "read-only", "repo": "public", "page": PAGE, **fields}
    path = ctx.roots.resolved_tasks_dir / f"{name}.json"
    _write_json(path.with_suffix(".tmp"), record)
    path.with_suffix(".tmp").replace(path)
    return record


def _settle(ctx: MonitorContext, record: dict[str, Any], at: datetime, **fields: Any) -> dict[str, Any]:
    ended = {**record, "finished_at": page_live._utc(at.timestamp()), **fields}
    _task(ctx, ended["task_id"], **{key: value for key, value in ended.items() if key != "task_id"})
    _publish(ctx, at, telemetry_emit.settlement_event(ended, now=at))
    return ended


def _publish(ctx: MonitorContext, at: datetime, event: dict[str, Any]) -> None:
    log = ctx.roots.batch_state_dir / f"telemetry/events/public/{at:%Y-%m-%d}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")


def _source(answer: dict[str, Any], name: str) -> dict[str, Any]:
    return next(source for source in answer["live"]["sources"] if source["id"] == name)


def test_a_version_in_work_is_counted_from_its_own_files_and_never_changes_the_public_row(watch: Watch) -> None:
    """Defect class: the open pull request is hidden, takes its proofs from the public files, or changes the public row."""
    repo = watch.github.repo
    before = watch.look()
    assert before["work"] == [] and _states(before["page"])["source_check"] == "done"

    def fault() -> None:
        checks = json.loads((repo / CHECK).read_text())
        checks["checks"][0]["faults"][0]["settled"] = "open"
        _write_json(repo / CHECK, checks)

    first = watch.github.propose(7, fault)
    watch.github.propose(9, lambda: (repo / DRAFT).write_text("# From a stranger's copy\n"))
    watch.github.foreign.add(9)
    answer = watch.after_github()
    [row] = answer["work"]
    assert (row["number"], row["head"], row["total_steps"]) == (7, first, 7)
    assert _states(row)["source_check"] != "done"
    assert row["done_count"] == sum(status == "done" for status in _states(row).values()) < answer["page"]["done_count"]
    assert _states(answer["page"]) == _states(before["page"])
    assert answer["live"]["revision"] != before["live"]["revision"]

    # A removed file is no proof, although the public version still has it.
    watch.github.propose(7, (repo / DRAFT).unlink)
    [row] = watch.after_github()["work"]
    assert _states(row)["draft"] != "done"
    assert row["changed_at"] is not None  # a removal is a change too


@pytest.mark.parametrize("target", ["plans/bio-drafts/oleksa-dovbush/other.md", "docs/elsewhere.md"])
def test_a_renamed_proof_is_gone_from_the_new_version(watch: Watch, target: str) -> None:
    """Defect class: a proof that the branch moved away still counts, or the version is not in the list at all."""
    repo = watch.github.repo

    def move() -> None:
        (repo / target).parent.mkdir(parents=True, exist_ok=True)
        (repo / DRAFT).rename(repo / target)

    watch.look()
    watch.github.propose(7, move)
    answer = watch.after_github()
    assert _states(answer["work"][0])["draft"] != "done" and _states(answer["page"])["draft"] == "done"


def test_a_version_is_counted_by_its_own_plan_and_from_every_kind_of_file(watch: Watch) -> None:
    """Defect class: a file with another ending keeps the public proof, or the version is counted by the public list of steps."""
    repo = watch.github.repo
    plan_path, proof = repo / "plans/workflow/bio.json", repo / "plans/bio-drafts/oleksa-dovbush/draft.yaml"
    plan = json.loads(plan_path.read_text())
    plan["steps"][1]["proof"]["path"] = "plans/bio-drafts/{slug}/draft.yaml"
    _write_json(plan_path, plan)
    proof.write_text("text: old")
    watch.github.main = _git_commit_all(repo, "Draft in another format")

    def change() -> None:
        proof.write_text("")
        _write_json(plan_path, {**plan, "steps": plan["steps"][:-1]})

    watch.look()
    watch.github.propose(7, change)
    answer = watch.after_github()
    assert _states(answer["page"])["draft"] == "done" and _states(answer["work"][0])["draft"] != "done"
    assert (answer["page"]["total_steps"], answer["work"][0]["total_steps"]) == (7, 6)


def test_a_file_that_cannot_be_read_hides_only_the_count_of_its_own_page(watch: Watch) -> None:
    """Defect class: one oversized file of another page takes the count away from every page of the pull request."""
    repo, other = watch.github.repo, "bio/early-person"

    def change() -> None:
        (repo / DRAFT).write_text("# New text\n")
        (repo / "plans/bio-drafts/early-person-sources/sources.md").write_text("a" * 1_000_001)

    watch.live.look(PAGE), watch.live.look(other)
    watch.github.propose(7, change)
    assert watch.after_github()["work"][0]["done_count"] is not None
    [row] = watch.live.look(other)["work"]
    assert (row["done_count"], row["reason"]) == (None, "version_unreadable")


def test_a_version_never_counts_as_published_or_looked_at_before_it_is_merged(watch: Watch) -> None:
    """Defect class: a file of the new version says "published", and the row claims a publication that did not happen."""
    repo = watch.github.repo
    plan = json.loads((repo / "plans/workflow/bio.json").read_text())
    plan["steps"][-1]["needs"] = ["sources"]  # nothing else holds the publication back
    _write_json(repo / "plans/workflow/bio.json", plan)
    watch.github.main = _git_commit_all(repo, "Plan")
    watch.github.propose(7, lambda: (repo / DRAFT).write_text("# New text\n"))
    watch.look()
    answer = watch.after_github()
    [published] = [step for step in answer["work"][0]["steps"] if step["id"] == "published"]
    assert _states(answer["page"])["published"] == "done"
    assert published["status"] == "next"


def test_a_version_whose_files_are_not_here_yet_shows_no_count(watch: Watch, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a half-read version shows the proofs of the public files as its own."""
    draft = watch.github.repo / DRAFT
    watch.github.propose(7, lambda: draft.write_text("# New text\n"))
    with monkeypatch.context() as patch:
        patch.setattr(watch.live, "_load", lambda *_: None)
        watch.live.look(PAGE)
        [row] = watch.after_github()["work"]
        assert (row["steps"], row["done_count"], row["reason"]) == (None, None, "version_not_read_yet")
    [row] = watch.after_github()["work"]
    assert row["reason"] is None and row["done_count"] is not None


def test_a_merged_version_stays_in_view_until_its_files_are_here(watch: Watch) -> None:
    """Defect class: between the merge and our copy of the files the new version is in neither row."""
    github, draft = watch.github, watch.github.repo / DRAFT
    head = github.propose(7, lambda: draft.write_text("# New text\n"))
    other = github.propose(8, lambda: draft.write_text("# Refused text\n"))
    watch.look()
    assert {row["number"] for row in watch.after_github()["work"]} == {7, 8}
    del github.open[7], github.open[8]
    github.main = github.merged[7] = head
    answer = watch.after_github()
    assert [(row["number"], row["merged_at"]) for row in answer["work"]] == [(7, github.ended)]
    source = _source(answer, "files")
    assert (source["state"], source["reason"]) == ("late", "files_behind_github") and source["since"]
    github.git("merge", "-q", "--ff-only", head)
    answer = watch.after_github()
    assert answer["work"] == [] and _source(answer, "files")["state"] == "ok"
    assert other  # the closed one left without a merge


def test_a_change_in_our_own_records_shows_at_the_next_look_and_a_quiet_look_sends_no_page(
    ctx: MonitorContext, watch: Watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: the view waits for the next collection of all pages, or sends the whole page at every look."""
    first = watch.look()
    known = first["live"]["revision"]
    quiet = watch.look(known)
    assert quiet["unchanged"] is True and "page" not in quiet
    assert quiet["live"]["looked_at"] > first["live"]["looked_at"]
    record = {"task_id": "read-dovbush", "run_nonce": "a" * 32, "agent": "agy", "model": "gemini-4-neon-high", "status": "running",
              "mode": "read-only", "repo": "public", "page": PAGE, "started_at": page_live._utc(watch.now)}
    # Two people can look one second apart: a quiet look may not hold back the change that follows it.
    watch.now -= 4
    path = ctx.roots.resolved_tasks_dir / "read-dovbush.json"
    _write_json(path.with_suffix(".tmp"), record)
    path.with_suffix(".tmp").replace(path)
    running = watch.look(known)
    assert [(task["task_id"], task["status"]) for task in running["page"]["tasks"]][:1] == [("read-dovbush", "running")]
    assert running["live"]["changed_at"] == record["started_at"]
    # A record that is archived while the list is read says nothing about the other tasks.
    ghost, lstat = ctx.roots.resolved_tasks_dir / "ghost.json", Path.lstat
    _write_json(ghost, {})
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", lambda self: _raise(FileNotFoundError()) if self == ghost else lstat(self))
        assert watch.look()["page"]["tasks"][0]["status"] == "running"
    # The collector owns the permanent record: a look only reads it, also when a task has ended.
    _write_json(path, {**record, "status": "done", "finished_at": page_live._utc(watch.now)})
    path.replace(path.with_suffix(".tmp")).replace(path)
    assert watch.look()["page"]["tasks"][0]["status"] == "done"
    assert not (ctx.roots.batch_state_dir / "page-history").exists()


def test_a_silent_source_keeps_its_last_answer_and_its_age(
    ctx: MonitorContext, watch: Watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: an old state looks like the present one after GitHub, the files or the messages stop to answer."""
    draft = watch.github.repo / DRAFT
    assert _source(watch.look(), "github")["state"] == "reading"
    watch.github.propose(7, lambda: draft.write_text("# New text\n"))
    good = _source(watch.after_github(), "github")
    assert good["state"] == "ok"
    for fault, reason in ((OSError("no route"), "github_unavailable"),
                          (github_client.GitHubRateLimited(None, "limit"), "github_rate_limited")):
        watch.github.fault = fault
        answer = watch.after_github()
        source = _source(answer, "github")
        assert (source["state"], source["reason"], source["read_at"]) == ("unreachable", reason, good["read_at"])
        assert [row["number"] for row in answer["work"]] == [7]
    watch.github.fault = None
    assert _source(watch.after_github(), "github")["state"] == "ok"
    watch.now += page_live.GITHUB_LATE_S
    before = watch.look()
    assert _source(before, "github")["state"] == "late"

    # A failed read of the history, of the telemetry or of the list of tasks, or a Git that hangs, is not kept as an answer.
    tasks_dir, listing = ctx.roots.resolved_tasks_dir, Path.iterdir
    watch.live._github.main = "0" * 40  # not in our copy: the look asks Git
    hang = subprocess.TimeoutExpired("git", 1)
    for source, target, name, broken in (
        ("files", page_life, "collect_git_file_index", lambda *_, **__: (False, {}, {})),
        ("tasks", page_life.telemetry_reader, "events", lambda *_, **__: _raise(OSError("busy"))),
        ("tasks", Path, "iterdir", lambda self: _raise(OSError("busy")) if self == tasks_dir else listing(self)),
        ("files", watch.live, "_is_here", lambda sha: _raise(hang)),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, broken)
            watch.live._history = None
            entry = watch.live._pages[PAGE]
            assert entry.saved is not None
            entry.saved = replace(entry.saved, marks=None)
            silent = watch.look()
            assert _source(silent, source)["state"] == "unreachable" and silent["page"] == before["page"]
        assert _source(watch.look(), "files")["state"] == "late"
    watch.live._github.main = watch.github.main

    # Without the list of tasks nobody knows who works: the last answer stays, and the page names the source.
    _write_json(tasks_dir / "read-draft.json", {
        "task_id": "read-draft", "status": "running", "agent": "agy", "model": "gemini-4-neon-high", "repo": "public", "page": PAGE,
        "mode": "read-only", "started_at": page_live._utc(watch.now)})
    before = watch.look()
    assert before["page"]["tasks"][0]["status"] == "running"
    away = tasks_dir.rename(tasks_dir.with_name("away"))
    silent = watch.look()
    assert _source(silent, "tasks")["state"] == "unreachable" and silent["page"] == before["page"]
    away.rename(tasks_dir)
    before = watch.look()
    assert _source(before, "tasks")["state"] == "ok"

    monkeypatch.setattr(watch.live, "_head", lambda: _raise(OSError("gone")))
    watch.now += 100
    blind = watch.look()
    for name, state in (("files", "unreachable"), ("tasks", "late"), ("messages", "late")):
        assert (_source(blind, name)["state"], _source(blind, name)["read_at"]) == (state, _source(before, name)["read_at"])
    assert blind["page"] == before["page"]
    monkeypatch.undo()
    nothing = page_live.Live(replace(ctx, roots=replace(ctx.roots, project_root=ctx.roots.state_root / "none")), get=watch.github)
    monkeypatch.setattr(nothing, "_wake", lambda: None)
    monkeypatch.setattr(nothing, "_wake_local", nothing._refresh_local)
    with pytest.raises(OSError, match="files_unreadable"):
        nothing.look(PAGE)


def test_the_call_never_waits_for_github_and_a_click_uses_the_page_that_is_shown(
    ctx: MonitorContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a slow GitHub holds the page back, a stranger reads it, or a request from it is refused as outdated."""
    asked, answer_now = threading.Event(), threading.Event()
    allow_collection, collected = threading.Event(), threading.Event()

    def slow(endpoint: str) -> Any:
        asked.set()
        assert answer_now.wait(30)
        raise OSError("no answer")

    now = datetime.now(UTC).timestamp()
    observation = page_live.Live(ctx, get=slow, clock=lambda: now)
    refresh = observation._refresh_local

    def collect() -> None:
        try:
            assert allow_collection.wait(30)
            refresh()
        finally:
            collected.set()

    monkeypatch.setattr(observation, "_refresh_local", collect)
    monkeypatch.setattr(page_live, "live", lambda _: observation)
    app = api_main.create_app(ctx, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    try:
        assert client.get(URL).status_code == 503
        assert asked.wait(30)
        allow_collection.set()
        assert collected.wait(30)
        answer = client.get(URL)
        assert answer.status_code == 200 and answer.headers["X-Snapshot-State"] == "fresh"
        body = answer.json()
        assert _source(body, "github")["state"] == "reading"
        quiet = client.get(URL, params={"known": body["live"]["revision"]}).json()
        assert quiet["unchanged"] is True
        assert client.get(URL, headers={"X-Forwarded-For": "203.0.113.5"}).status_code == 403
        collected.clear()
        now += 11
        assert client.get("/api/state/page-live/v1/bio/nobody").status_code in (503, 404)
        assert collected.wait(30)
        assert client.get("/api/state/page-live/v1/bio/nobody").status_code == 404
        assert client.get("/api/state/page-live/v1/bio/Bad%20Name").status_code == 400
        # No collection of all pages is stored here: only the shown page can vouch for the click.
        click = {"action": "fault", "request_id": uuid4().hex, "revision": body["page"]["request_revision"], "words": "A word is wrong."}
        sent = client.post(f"/api/state/page-requests/v1/{PAGE}", json=click)
        assert sent.status_code == 200, sent.text
    finally:
        allow_collection.set()
        answer_now.set()
    observer = page_live.Live(ctx, get=slow)
    monkeypatch.setattr(observer, "_wake", lambda: None)
    monkeypatch.setattr(observer, "_wake_local", observer._refresh_local)
    later = observer.look(PAGE)
    assert later["page"]["history"]["messages_total"] == 1


def test_the_page_names_what_runs_and_what_each_version_waits_for(ctx: MonitorContext, watch: Watch) -> None:
    """Defect class: a running reader, check, queue place or publication is hidden, or a finished one still "runs"."""
    github, draft = watch.github, watch.github.repo / DRAFT
    assert watch.look()["running"] == []
    since = page_live._utc(watch.now)
    # Neither names the page: the reviewer has the pull request, the writer the file.
    reader = _task(ctx, "read-new", page=None, running_at=since, pr=7)
    writer = _task(ctx, "write-draft", page=None, mode="workspace-write", model="claude-opus-5-6", running_at=since,
                   owned_paths=[DRAFT])
    head = github.propose(7, lambda: draft.write_text("# New text\n"))
    run = {"id": 1, "name": "Checks", "conclusion": "failure", "started_at": since, "completed_at": since}
    github.runs = [run, {**run, "id": 3, "conclusion": None, "completed_at": None}, {**run, "id": 2, "conclusion": "cancelled"},
                   {**run, "id": 4, "name": "Links", "conclusion": "success"}, {**run, "id": 5, "name": "Size"},
                   {**run, "id": 6, "name": "Nightly", "conclusion": "skipped"}]
    watch.look()
    rows = watch.after_github()["running"]
    tasks = {row["task_id"]: row for row in rows if row["what"] == "task"}
    assert (tasks["read-new"]["who"], tasks["read-new"]["since"], tasks["read-new"]["pr"]) == ("gemini-4-neon-high", since, 7)
    assert (tasks["write-draft"]["step"], tasks["write-draft"]["mode"]) == ("draft", "workspace-write")
    assert [(row["name"], row["state"]) for row in rows if row["what"] == "check"] == [("Checks", "running"), ("Size", "failure")]

    for record in (reader, writer):
        _settle(ctx, record, datetime.fromtimestamp(watch.now, UTC), status="done")
    entered = {"createdAt": since}
    github.runs, github.places = [], {7: {"mergeQueueEntry": {"position": 2, "enqueuedAt": since},
                                          "timelineItems": {"nodes": [entered]}}}
    assert watch.after_github()["running"] == [{"what": "queue", "pr": 7, "position": 2, "since": since}]
    # GitHub took it out again: nothing runs, and the failed try stays in the list with its reason.
    out = {"createdAt": page_live._utc(watch.now), "reason": "failed_checks"}
    github.places = {7: {"mergeQueueEntry": None, "timelineItems": {"nodes": [entered, out]}}}
    thrown = watch.after_github()
    assert thrown["running"] == []
    assert [(row["at"], row["state"], row["reason"]) for row in thrown["changes"] if row["what"] == "queue"] == [
        (out["createdAt"], "removed", "failed_checks"), (since, "queued", None)]
    assert thrown["live"]["changed_at"] == out["createdAt"]
    # A rerun that passed ends the wait and stays visible as a repeated try. The rows keep their order.
    github.open = {9: github.propose(9, lambda: draft.write_text("# Other text\n")), 7: head}
    github.runs = [run, {**run, "id": 7, "conclusion": "success"}, {**run, "id": 4, "name": "Links", "conclusion": "success"}]
    again = watch.after_github()
    assert [row["number"] for row in again["work"]] == [7, 9]
    assert again["running"] == []
    assert sorted((row["name"], row["state"]) for row in again["changes"] if row["what"] == "check" and row["pr"] == 7) == [
        ("Checks", "cancelled"), ("Checks", "failure"), ("Checks", "success"), ("Size", "failure")]
    # A version that was given up leaves the rows, and what happened to it stays in the list.
    del github.open[9]
    closed = watch.after_github()
    assert [row["number"] for row in closed["work"]] == [7]
    assert {row["what"] for row in closed["changes"] if row.get("pr") == 9} == {"check", "closed"}
    del github.open[7]
    github.main = github.merged[7] = head
    merged = watch.after_github()
    assert {("queue", "failed_checks"), ("merged", None)} <= {(row["what"], row.get("reason")) for row in merged["changes"]}
    assert merged["running"] == [{"what": "publication", "since": github.ended, "pr": 7}]


def test_a_silent_merge_queue_does_not_hold_back_the_new_version(watch: Watch, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: one refused question to GitHub throws away the versions and checks it did answer."""
    github = watch.github
    watch.look()
    github.propose(7, lambda: (github.repo / DRAFT).write_text("# New text\n"))
    monkeypatch.setattr(watch.live, "_queue", lambda numbers: _raise(RuntimeError("refused")))
    answer = watch.after_github()
    assert [row["number"] for row in answer["work"]] == [7]
    source = answer["live"]["sources"][-1]
    assert (source["state"], source["reason"]) == ("unreachable", "github_unavailable")

    # Nor does the question about the publications, when it uses up the limit or its answer is malformed.
    monkeypatch.setattr(watch.live, "_queue", lambda numbers: {})
    ended = [{"state": "success", "created_at": page_live._utc(watch.now)}]
    github.deployments, github.last = [{"id": 1, "sha": github.main, "states": ended}], "deployments"
    github.propose(8, lambda: (github.repo / DRAFT).write_text("# Newer text\n"))
    answer = watch.after_github()
    assert [row["number"] for row in answer["work"]] == [7, 8]
    assert _source(answer, "github")["state"] == "unreachable"
    github.fault = github.last = None
    for broken in ({"id": 1, "sha": {}, "states": ended}, {"id": 1, "sha": "--all", "states": ended},
                   {"id": 1, "sha": github.main, "states": [{"state": "success", "created_at": {"a": 1}}]}):
        github.deployments = [broken]
        assert _source(watch.after_github(), "github")["state"] == "unreachable"
    github.deployments = []

    # The last known place stays, with the age of the reading that saw it.
    since = page_live._utc(watch.now)
    row = {"mergeQueueEntry": {"position": 1, "enqueuedAt": since}, "timelineItems": {"nodes": [{"createdAt": since}]}}
    monkeypatch.setattr(watch.live, "_queue", lambda numbers: {7: page_live._queue_of(row)})
    seen = _source(watch.after_github(), "github")["read_at"]
    monkeypatch.setattr(watch.live, "_queue", lambda numbers: _raise(RuntimeError("refused")))
    answer = watch.after_github()
    assert [row["what"] for row in answer["running"]] == ["queue"]
    assert _source(answer, "github")["read_at"] == seen


def test_a_failed_try_stays_in_the_list_of_changes_with_its_cause(ctx: MonitorContext, watch: Watch) -> None:
    """Defect class: the second try hides the failed one, a cause is lost, or a review stands there twice."""
    start = datetime.fromtimestamp(watch.now, UTC) - timedelta(hours=1)
    first = _task(ctx, "write-draft", mode="workspace-write", owned_paths=[DRAFT], running_at=page_live._utc(start.timestamp()))
    _settle(ctx, first, start + timedelta(minutes=5), status="timeout", kill_reason="hard_timeout")
    _settle(ctx, {**first, "run_nonce": "b" * 32}, start + timedelta(minutes=20), status="done")
    review = _settle(ctx, _task(ctx, "read-1", pr=14558), start + timedelta(minutes=30), status="done")
    _publish(ctx, start + timedelta(minutes=31), telemetry_emit.review_round_event(
        review, pr=14558, reviewed_sha="c" * 40, review_round=1, verdict="CHANGES_REQUESTED", now=start + timedelta(minutes=31)))
    changes = [row for row in watch.look()["changes"] if row["what"] in ("task", "review")]
    assert [(row["what"], row["state"], row.get("reason")) for row in changes] == [
        ("review", "CHANGES_REQUESTED", None), ("task", "done", None), ("task", "timeout", "process_deadline_timeout")]
    assert {row["who"] for row in changes} == {"gemini-4-neon-high"}
    # A run whose event is missing: its own record still says why it ended.
    _task(ctx, "write-late", owned_paths=[DRAFT], status="timeout", timeout_code="silence_timeout",
          finished_at=page_live._utc(watch.now))
    assert [row["reason"] for row in watch.look()["changes"] if row.get("task_id") == "write-late"] == ["silence_timeout"]

    # The page runner writes its tries into the page's record.
    page_history.add(ctx.roots.batch_state_dir, PAGE, {})
    path = ctx.roots.batch_state_dir / "page-history" / f"{PAGE}.json"
    record = {"schema_version": page_history.SCHEMA_VERSION, "page": PAGE, "kind": "bio", "slug": "oleksa-dovbush", "updated_at": None,
              "tasks": [], "verdicts": [], "fleet_messages": [], "runner": [{
                  "request_id": "a", "state": "stopped", "reason": "No fresh proof after two tries at draft", "steps": ["draft"], "attempts": [
                      {"step": "draft", "try": n, "task_id": f"run-{n}", "state": "stopped",
                       **({"reason": "Task timeout"} if n == 1 else {}),
                       "finished_at": page_live._utc((start + timedelta(minutes=40 + n)).timestamp())} for n in (1, 2)]}]}
    _write_json(path, record)
    answer = watch.look()
    tries = [row for row in answer["changes"] if row["what"] == "attempt"]
    assert [(row["try"], row["state"], row["reason"]) for row in tries] == [
        (2, "stopped", "No fresh proof after two tries at draft"), (1, "stopped", "Task timeout")]
    assert "run-1" not in json.dumps(answer) and "run-2" not in json.dumps(answer)  # the tasks of a page can be private


def test_the_page_says_since_when_the_public_site_has_this_version(watch: Watch, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the page doubts that a published version is public, or calls one public before its publication."""
    github, entry = watch.github, watch.github.repo / "site/src/data/bio/entries/oleksa-dovbush/entry.json"
    times = [page_live._utc(watch.now - 60 * n) for n in range(4)]

    def deployment(number: int, sha: str, *states: tuple[str, str]) -> dict[str, Any]:
        return {"id": number, "sha": sha, "states": [{"state": state, "created_at": at} for state, at in states]}

    def site(answer: dict[str, Any]) -> tuple[Any, ...]:
        found = answer["page"]["places"]["public_site"]
        return found["state"], found["public"], found.get("since")

    before = github.main
    (github.repo / "plans/teacher-reads/before-check.json").unlink()  # the old list says "public" without a date
    _write_json(entry, {**json.loads(entry.read_text()), "published": True, "edition": 2})
    # The list of public pages counts from its first commit. The version is as old, whatever the clock does between them.
    monkeypatch.setenv("GIT_AUTHOR_DATE", github.git("show", "-s", "--format=%aI", before))
    github.main = _git_commit_all(github.repo, "Publish the life")
    watch.look()
    old = deployment(1, before, ("queued", times[3]), ("success", times[2]), ("inactive", times[1]))
    # Nobody read a publication, or the last one is of a commit that is not here: nothing is claimed.
    for rows in ([], [deployment(9, "f" * 40, ("success", times[0]))]):
        github.deployments = rows
        answer = watch.after_github()
        assert (site(answer)[:2], answer["running"]) == (("not_confirmed", False), [])
    # The site has only the version before. The new publication runs, and one that failed counts for nothing.
    github.deployments = [deployment(3, github.main, ("in_progress", times[1])), deployment(2, github.main, ("failure", times[1])), old]
    answer = watch.after_github()
    assert site(answer)[:2] == ("not_confirmed", False)
    assert [(row["what"], row["state"]) for row in answer["running"]] == [("publication", "deploy")]
    steps_done = answer["page"]["done_count"]
    github.asked.clear()
    github.deployments[0]["states"].append({"state": "success", "created_at": times[0]})
    answer = watch.after_github()
    assert site(answer) == ("deployed", True, times[0])
    assert answer["running"] == [] and not answer["page"]["places"]["merged_not_public"]
    assert {"what": "published", "at": times[0], "pr": None} in answer["changes"]
    assert answer["page"]["done_count"] == steps_done  # the publication proves no step
    assert [path for path in github.asked if "statuses" in path] == ["deployments/3/statuses?per_page=100"]  # an ended one is settled
    # Somebody recorded it as public: that word stays, and so does the time.
    _write_json(github.repo / "plans/teacher-reads/before-check.json", {"bio/oleksa-dovbush": "b" * 64})
    github.main = _git_commit_all(github.repo, "Record the public page")
    answer = watch.after_github()
    assert site(answer) == ("public", True, times[0])
    assert {"what": "published", "at": times[0], "pr": None} in answer["changes"]
    # Every known publication has it: public, and nobody knows since when.
    github.deployments = github.deployments[:1]
    assert site(watch.after_github()) == ("public", True, None)


def test_the_page_runner_is_named_while_it_waits(ctx: MonitorContext, watch: Watch) -> None:
    """Defect class: the page says "Nothing runs now" while the runner waits for a merge, a place or the next step."""
    page_history.add(ctx.roots.batch_state_dir, PAGE, {})
    path = ctx.roots.batch_state_dir / "page-history" / f"{PAGE}.json"
    since = page_live._utc(watch.now)
    task = _task(ctx, "order-1", page=None, running_at=since, pr=7)
    watch.github.propose(7, lambda: (watch.github.repo / DRAFT).write_text("# New text\n"))
    watch.look()

    def runner(**fields: Any) -> list[tuple[Any, ...]]:
        run = {"request_id": "a", "steps": ["draft", "review"], "attempts": [
            {"step": "draft", "try": 1, "task_id": "order-1", "state": "running", "handed_at": since}], **fields}
        _write_json(path, {"schema_version": page_history.SCHEMA_VERSION, "page": PAGE, "kind": "bio", "slug": "oleksa-dovbush",
                           "updated_at": None, "tasks": [], "verdicts": [], "fleet_messages": [], "runner": [run]})
        return [(row["what"], row["step"], row.get("reason")) for row in watch.after_github()["running"]]

    # The task names only the pull request. The runner knows which step it does, and the task stands there once.
    assert runner(state="running", reason="Task in progress") == [("task", "draft", None)]
    _settle(ctx, task, datetime.fromtimestamp(watch.now, UTC), status="done")
    wait = "Waiting for the merged change to reach the checkout"
    assert runner(state="running", reason=wait) == [("runner", "draft", wait)]
    done = {"step": "draft", "try": 1, "task_id": "order-1", "state": "done", "handed_at": since}
    assert runner(state="waiting", steps=["review"], attempts=[done], reason="Waiting for account pace or capacity") == [
        ("runner", "review", "Waiting for account pace or capacity")]
    assert runner(state="done", steps=[], attempts=[done], reason="Every requested step has proof") == []

    # Several readings of one pull request run at once. Their tasks are private: no answer names them.
    readings = [{"step": "review", "part": part, "try": 1, "task_id": f"page-7-{part}", "state": state, "handed_at": since,
                 "why": why} for part, state, why in (("a", "running", None), ("b", "running", None), ("c", "stopped", "Task failed"))]
    both = [("runner", "review", "Readings are running")] * 2
    assert runner(state="running", pr=7, steps=["review"], attempts=readings, reason="Readings are running") == both
    answer = watch.look()
    assert [(row["part"], row["pr"]) for row in answer["running"]] == [("a", 7), ("b", 7)]
    assert ("c", "Task failed") in [(row.get("part"), row["reason"]) for row in answer["changes"] if row["what"] == "attempt"]
    ended = [{**row, "state": "done", "why": "Task done"} for row in readings]
    asks = {"state": "stopped", "pr": 7, "decision": True, "attempts": ended, "reason": "The answer of page-7-a is not in the form of a reading"}
    assert runner(**asks) == [("runner", None, "The answer of a reading is not in the form of a reading")]
    assert {row["reason"] for row in watch.look()["changes"] if row["what"] == "attempt"} == {None}
    assert "page-7-" not in json.dumps(watch.look())
    del watch.github.open[7]
    assert runner(state="waiting", pr=7, attempts=ended, reason="Its pull request is closed") == []


def test_a_merge_is_told_also_on_a_page_that_was_just_opened(watch: Watch) -> None:
    """Defect class: a pull request known from another page ends before the first reading for this page, and nobody says so."""
    head = watch.github.propose(7, lambda: (watch.github.repo / DRAFT).write_text("# New text\n"))
    watch.live._refresh()  # nobody looked at this page, so nothing is kept for its pull request
    watch.look()
    del watch.github.open[7]
    watch.github.merged[7] = head
    changes = watch.after_github()["changes"]
    assert [row["at"] for row in changes if row["what"] == "merged"] == [watch.github.ended]
    # The list of a page that stays open does not grow for ever.
    watch.now += page_live._RECENT.total_seconds()
    assert not [row for row in watch.after_github()["changes"] if row["what"] == "merged"]


def test_the_new_version_shows_its_own_number_and_not_the_public_one(watch: Watch) -> None:
    """Defect class: the row of the new version repeats the number of the public version."""
    repo = watch.github.repo
    path = repo / f"site/page-versions/{PAGE}/index.json"
    entry = "site/src/data/bio/entries/oleksa-dovbush/entry.json"
    first = {"version": "0.9", "date": "2026-12-26", "change": "First public text.", "sha256": _edition_digest(repo, PAGE, entry)}
    index = {"schema": "page-versions.v1", "page": PAGE, "selected": first, "kept": []}
    _write_json(path, index)
    watch.github.main = _git_commit_all(repo, "Version 0.9")

    def change() -> None:
        story = repo / entry
        story.write_text(json.dumps({**json.loads(story.read_bytes()), "title": "New title"}))
        second = {**first, "version": "1.0", "change": "New title.", "sha256": _edition_digest(repo, PAGE, entry)}
        _write_json(path, {**index, "selected": second, "kept": [{**first, "state": "former"}]})

    watch.github.propose(7, change)
    watch.look()
    answer = watch.after_github()
    assert answer["page"]["versions"]["selected"]["version"] == "0.9"
    assert answer["work"][0]["versions"]["selected"]["version"] == "1.0"

    # A new picture changes the input digest even if the PR never touched the index.
    def add_picture() -> None:
        (repo / entry).with_name("portrait.webp").write_bytes(b"image")

    watch.github.propose(8, add_picture)
    answer = watch.after_github()
    assert next(row for row in answer["work"] if row["number"] == 8)["versions"] is None


def test_open_pr_draft_carries_its_own_edition_record_and_prompt_language(watch: Watch, tmp_path: Path) -> None:
    """Defect class (F1): Live._version drops editions and prompt_language so open PR drafts say not recorded and lose their record."""
    from lu_machinery.common.repo_root import machinery_path

    repo = watch.github.repo
    idx_path = repo / f"site/page-versions/{PAGE}/index.json"
    entry = "site/src/data/bio/entries/oleksa-dovbush/entry.json"
    tr_rel = f"plans/teacher-reads/{PAGE}.json"
    first = {"version": "1.0", "date": "2026-12-26", "change": "First release.", "sha256": _edition_digest(repo, PAGE, entry)}
    _write_json(idx_path, {"schema": "page-versions.v1", "page": PAGE, "selected": first, "kept": []})
    _write_json(repo / tr_rel, {
        "page": PAGE, "writer": "gpt-6.3-astra", "editor": "claude-opus-5-6", "reviewer": "gemini-4-neon",
        "recorded_at": "2026-12-26T11:00:00Z", "step_timestamps": {"draft": "2026-12-26T10:00:00Z"},
    })
    (repo / "plans/prompt-language.tsv").write_text("kind\tslug\tprompt_language\nbio\toleksa-dovbush\ten\n", encoding="utf-8")
    watch.github.main = _git_commit_all(repo, "Version 1.0 with en prompt language")

    def propose_draft() -> None:
        story = repo / entry
        story.write_text(json.dumps({**json.loads(story.read_bytes()), "title": "Draft 2.0"}))
        draft = {**first, "version": "draft of 2.0", "date": "2026-12-30", "change": "Draft rewrite.",
                 "sha256": _edition_digest(repo, PAGE, entry)}
        _write_json(idx_path, {"schema": "page-versions.v1", "page": PAGE, "selected": draft, "kept": [{**first, "state": "former"}]})
        _write_json(repo / tr_rel, {
            "page": PAGE, "writer": "claude-opus-5-6", "editor": "gpt-6.3-astra", "reviewer": "gemini-4-neon",
            "recorded_at": "2026-12-30T11:00:00Z",
            "step_timestamps": {"draft": "2026-12-30T10:00:00Z", "final_read": "2026-12-30T12:00:00Z"},
            "verdicts": {"final_read": "https://github.com/org/repo/pull/7#issuecomment-7"},
        })
        (repo / "plans/prompt-language.tsv").write_text("kind\tslug\tprompt_language\nbio\toleksa-dovbush\tuk\n", encoding="utf-8")

    def propose_broken() -> None:
        story = repo / entry
        story.write_text(json.dumps({**json.loads(story.read_bytes()), "title": "Broken draft"}))
        draft = {**first, "version": "draft of 2.0", "date": "2026-12-30", "change": "Broken draft.",
                 "sha256": _edition_digest(repo, PAGE, entry)}
        _write_json(idx_path, {"schema": "page-versions.v1", "page": PAGE, "selected": draft, "kept": [{**first, "state": "former"}]})
        (repo / tr_rel).write_text("{damaged", encoding="utf-8")
        (repo / "plans/prompt-language.tsv").write_text("bad\theader\n", encoding="utf-8")

    watch.github.propose(7, propose_draft)
    watch.github.propose(8, propose_broken)
    watch.look()
    answer = watch.after_github()

    assert answer["page"]["prompt_language"] == "en"
    work7 = next(row for row in answer["work"] if row["number"] == 7)
    assert work7["prompt_language"] == "uk"
    sel7 = work7["editions"]["selected"]
    assert sel7["version"] == "draft of 2.0" and sel7["prompt_language"] == "uk" and sel7["status"] == "ok"
    assert (sel7["writer"], sel7["editor"], sel7["reviewer"]) == ("claude-opus-5-6", "gpt-6.3-astra", "gemini-4-neon")
    steps7 = {s["id"]: s for s in sel7["steps"]}
    assert steps7["draft"]["when"] == "2026-12-30T10:00:00Z"
    assert steps7["final_read"]["url"] == "https://github.com/org/repo/pull/7#issuecomment-7"
    assert "2026-12-26T10:00:00Z" not in json.dumps(sel7)

    work8 = next(row for row in answer["work"] if row["number"] == 8)
    assert work8["prompt_language"] == "unreadable"
    assert work8["editions"]["selected"]["prompt_language"] == "unreadable"
    assert work8["editions"]["selected"]["status"] == "unreadable"

    # End-to-end render from Live.look answer through pages.html's renderPage.
    dash = machinery_path("api/dashboards")
    inline = (dash / "pages.html").read_text(encoding="utf-8").split('<script src="/machinery.js"></script>', 1)[1].split("<script>", 1)[1].split("</script>", 1)[0]
    script = tmp_path / "render_live.cjs"
    script.write_text(
        f"const assert = require('node:assert/strict');\n"
        f"const Machinery = require({json.dumps(str(dash / 'machinery.js'))});\n{inline}\n"
        f"const answer = {json.dumps(answer)};\n"
        f"const html = renderPage(answer);\n"
        f"const visible = s => s.replace(/<details[\\s\\S]*?<\\/details>/g, '').replace(/<[^>]+>/g, ' ');\n"
        f"const [pubHtml, draft7Html, draft8Html] = html.split('New version in work');\n"
        f"assert.match(visible(pubHtml), /Version 1\\.0[\\s\\S]*Language of the prompt: English/);\n"
        f"assert.match(visible(draft7Html), /Version draft of 2\\.0[\\s\\S]*Language of the prompt: Ukrainian/);\n"
        f"assert.match(visible(draft7Html), /Written by Claude Opus 5\\.6, edited by GPT 6\\.3 Astra, read by Gemini 4 Neon\\./);\n"
        f"assert.match(visible(draft7Html), /First text · 30 Dec 2026, 10:00 UTC/);\n"
        f"assert.ok(draft7Html.includes('href=\"https://github.com/org/repo/pull/7#issuecomment-7\"'));\n"
        f"assert.doesNotMatch(visible(draft7Html), /26 Dec 2026, 10:00 UTC/);\n"
        f"assert.match(draft8Html, /<span class=\"warn\">Language of the prompt cannot be read<\\/span>/);\n"
        f"assert.match(draft8Html, /<p class=\"warn\">The record of this edition cannot be read<\\/p>/);\n"
        f"assert.doesNotMatch(visible(draft8Html), /Language of the prompt not recorded/);\n",
        encoding="utf-8",
    )
    rendered = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30, check=False)
    assert rendered.returncode == 0, rendered.stderr


def test_an_edited_title_cannot_inherit_the_base_dictionary_check(watch: Watch, monkeypatch: pytest.MonkeyPatch) -> None:
    """Compare the proposed words with the checked text, even when the checkout still matches the receipt."""
    path = watch.github.repo / "site/src/data/bio/entries/oleksa-dovbush/entry.json"
    later = int(watch.github.git("log", "-1", "--format=%ct")) + 1
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{later} +0000")
    watch.github.propose(7, lambda: _write_json(path, {**json.loads(path.read_bytes()), "title": "Changed title"}))
    watch.look()
    answer = watch.after_github()
    assert _states(answer["page"])["language_check"] == "done"
    assert _states(answer["work"][0])["language_check"] != "done"


def test_a_large_edition_input_uses_the_blob_instead_of_an_empty_picture(ctx: MonitorContext) -> None:
    """The contents endpoint can omit image bytes. The preview needs those exact bytes for its version digest."""
    sha = "a" * 40
    path = "site/src/data/bio/entries/oleksa-dovbush/portrait.webp"
    raw = b"\x00\xff\x01"

    def get(endpoint: str) -> Any:
        if endpoint.startswith("commits?"):
            return [{"sha": sha, "commit": {"committer": {"date": "2026-12-25T01:02:03Z"}}}]
        if endpoint.startswith("contents/"):
            return {"encoding": "none", "sha": sha, "content": ""}
        assert endpoint == f"git/blobs/{sha}"
        return {"encoding": "base64", "size": len(raw), "content": base64.b64encode(raw).decode()}

    contents: dict[tuple[str, str], tuple[bytes | None, dict[str, Any]]] = {}
    pull = page_live.Pull(7, "New picture", "", sha, False, {path: "modified"})
    page_live.Live(ctx, get=get)._load(pull, PAGE, contents)
    assert contents[sha, path][0] == raw


def test_local_pull_head_reads_exact_binary_audio_without_a_github_call_per_file(watch: Watch) -> None:
    """A lesson with dozens of recordings exhausted the read budget before its steps reached the view."""
    path = "site/public/audio/a1/lesson-08/voice.mp3"
    audio = watch.github.repo / path
    _write_json(watch.github.repo / "plans/workflow/a1.json", _a1_workflow())
    watch.github.main = _git_commit_all(watch.github.repo, "Add the A1 plan")
    audio.parent.mkdir(parents=True)
    raw = b"\xff\x00\x80\n"

    def add_audio() -> None:
        audio.write_bytes(raw)

    head = watch.github.propose(8, add_audio)
    pull = page_live.Pull(8, "Recording", "", head, False, {path: "added"})
    contents: dict[tuple[str, str], tuple[bytes | None, dict[str, Any]]] = {}
    watch.live._load(pull, "a1/lesson-08", contents)
    assert contents[head, path][0] == raw
    assert not watch.github.asked


def test_overview_tracks_worker_start_end_and_pull_without_fetching_one_history_per_page(
    ctx: MonitorContext, watch: Watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored list cannot report a start, settlement, merge or deployment between snapshot collections."""
    monkeypatch.setattr(page_live, "live", lambda _: watch.live)
    app = api_main.create_app(ctx, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    url = "/api/state/page-live/v1"
    assert client.get(url, headers={"X-Forwarded-For": "203.0.113.5"}).status_code == 403
    run = _task(ctx, "worker", started_at=page_live._utc(watch.now))
    head = watch.github.propose(7, lambda: _write_json(watch.github.repo / CHECK, {}))
    watch.live.read_github()
    first = client.get(url).json()
    assert PAGE in first["running"] and first["pulls"][PAGE] == [7]
    assert "worker" not in json.dumps(first)
    _settle(ctx, run, datetime.fromtimestamp(watch.now, UTC), status="done")
    watch.github.git("merge", "--ff-only", head)
    watch.github.open.clear()
    watch.github.main = watch.github.merged[7] = head
    watch.github.deployments = [{"id": 1, "sha": head, "states": [{"state": "success", "created_at": page_live._utc(watch.now)}]}]
    watch.live.read_github()
    last = client.get(url).json()
    assert PAGE not in last["running"] and not last["pulls"]
    assert last["head"] == last["deployed"] == head != first["head"]
    assert not watch.live._pages


def test_parallel_live_routes_serve_saved_rows_during_a_blocked_task_scan(
    ctx: MonitorContext, watch: Watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: five view polls queue behind or repeat a slow scan of the same task store."""
    _task(ctx, "worker", started_at=page_live._utc(watch.now))
    watch.look()
    watch.live.overview()
    monkeypatch.setattr(page_live, "live", lambda _: watch.live)
    app = api_main.create_app(ctx, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    entered, finish, collected = threading.Event(), threading.Event(), threading.Event()
    original = page_life.collect_task_and_verdict_index
    refresh = watch.live._refresh_local
    scans = []

    def blocked(*args: Any, **kwargs: Any) -> Any:
        scans.append(1)
        entered.set()
        assert finish.wait(30)
        return original(*args, **kwargs)

    def collect() -> None:
        try:
            refresh()
        finally:
            collected.set()

    monkeypatch.setattr(page_life, "collect_task_and_verdict_index", blocked)
    monkeypatch.setattr(watch.live, "_refresh_local", collect)
    monkeypatch.setattr(watch.live, "_wake_local", lambda: page_live.Live._wake_local(watch.live))
    watch.now += 30
    with ThreadPoolExecutor(max_workers=5) as pool:
        try:
            overview = pool.submit(client.get, "/api/state/page-live/v1")
            assert entered.wait(30)
            detail = pool.submit(client.get, URL)
            repeated = [pool.submit(client.get, "/api/state/page-live/v1") for _ in range(3)]
            for result in (overview, *repeated):
                assert PAGE in result.result(timeout=1).json()["running"]
            assert detail.result(timeout=1).json()["page"]["tasks"][0]["status"] == "running"
            assert scans == [1]
        finally:
            finish.set()
            assert collected.wait(30)


def test_a_failed_overview_scan_preserves_running_workers_and_their_observation_time(
    watch: Watch, ctx: MonitorContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: an unreadable task store clears the working page flags or renews their age."""
    _task(ctx, "worker", started_at=page_live._utc(watch.now))
    before = watch.live.overview()
    assert PAGE in before["running"]
    watch.now += 30
    monkeypatch.setattr(page_life.telemetry_reader, "events", lambda *a, **k: _raise(OSError("unreadable")))
    later = watch.live.overview()
    assert later["running"] == before["running"]
    assert later["activity"]["read_at"] == before["activity"]["read_at"]
    assert later["activity"]["state"] == "unreachable"


def test_an_unreadable_active_task_does_not_disappear_from_live_views(watch: Watch, ctx: MonitorContext) -> None:
    """Defect class: a partially readable task directory looks like an observed worker settlement."""
    run = _task(ctx, "worker", started_at=page_live._utc(watch.now))
    before = watch.look()
    overview = watch.live.overview()
    (ctx.roots.resolved_tasks_dir / "worker.json").write_text("{")
    after = watch.look()
    latest = watch.live.overview()
    assert after["page"]["tasks"] == before["page"]["tasks"]
    assert latest["running"] == overview["running"] == [PAGE]
    assert latest["activity"]["read_at"] == overview["activity"]["read_at"]
    assert _source(after, "tasks")["state"] == latest["activity"]["state"] == "unreachable"
    _settle(ctx, run, datetime.fromtimestamp(watch.now, UTC), status="done")
    assert watch.look()["page"]["tasks"][0]["status"] == "done"
    assert watch.live.overview()["running"] == []


@pytest.mark.parametrize("silent", ["messages", "history"])
def test_healthy_task_updates_survive_an_unreadable_history_source(
    watch: Watch, ctx: MonitorContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, silent: str,
) -> None:
    """Defect class: a history fault drops archived step proof or freezes healthy worker updates."""
    repo = watch.github.repo
    _write_json(repo / f"plans/teacher-reads/{PAGE}.json", {
        "page": PAGE, "fingerprint": "e" * 64, "tutor_sha256": "a" * 64,
        "model": "gemini-4-neon", "date": "2026-12-25", "could_count": 0, "must": [],
    })
    watch.github.main = _git_commit_all(repo, "Complete the teacher reading")
    past = datetime.fromtimestamp(watch.now, UTC) - timedelta(days=5)
    archived = {
        "task_id": "archived-review", "run_nonce": "a" * 32, "agent": "agy", "model": "gemini-4-neon-high",
        "repo": "public", "status": "done", "pr": 14558, "finished_at": past.isoformat(),
    }
    verdict = {**archived, "reviewed_sha": watch.github.main, "review_round": 1,
               "verdict": "APPROVED", "ts": past.isoformat()}
    page_history.add(ctx.roots.batch_state_dir, PAGE, {
        "tasks": [page_history.task_row(archived, match_kind="page_label")],
        "verdicts": [page_history.verdict_row(verdict)],
    }, now=past)
    with AuthorityService(root=tmp_path / "plane") as service:
        service.publish_message(sender="claude-cto", body=f"{PAGE} is ready for work.", created_at=page_live._utc(watch.now))
    before = watch.look()
    assert before["page"]["history"]["messages_total"] == 1
    assert _states(before["page"])["review"] == "done"
    assert [row["task_id"] for row in before["page"]["tasks"]] == ["archived-review"]
    name = "message_rows" if silent == "messages" else "read"
    with monkeypatch.context() as patch:
        patch.setattr(page_history, name, lambda *a, **k: _raise(page_history.HistoryError(f"{silent}_unreadable")))
        watch.now += 70
        run = _task(ctx, "worker", started_at=page_live._utc(watch.now))
        started = watch.look()
        assert _states(started["page"])["review"] == "done"
        assert {row["task_id"]: row["status"] for row in started["page"]["tasks"]} == {
            "worker": "running", "archived-review": "done",
        }
        assert started["page"]["history"]["messages"] == before["page"]["history"]["messages"]
        assert _source(started, "tasks")["state"] == "ok"
        assert _source(started, silent)["state"] == "unreachable"
        assert _source(started, silent)["read_at"] == _source(before, silent)["read_at"]
        _settle(ctx, run, datetime.fromtimestamp(watch.now, UTC), status="done")
        assert watch.look()["page"]["tasks"][0]["status"] == "done"
    assert _source(watch.look(), silent)["state"] == "ok"


def test_unpublished_merge_cannot_replace_the_version_shown_on_the_public_page(watch: Watch) -> None:
    """An unrelated main commit must not hide a deployment, or a later edition claim it before it goes live."""
    repo = watch.github.repo
    entry = "site/src/data/bio/entries/oleksa-dovbush/entry.json"
    index = repo / f"site/page-versions/{PAGE}/index.json"

    def select(version: str) -> str:
        _write_json(index, {"schema": "page-versions.v1", "page": PAGE, "kept": [], "selected": {
            "version": version, "date": "2026-12-26", "sha256": _edition_digest(repo, PAGE, entry), "change": "Edition."}})
        return _git_commit_all(repo, "Select edition")

    deployed = select("0.9")
    watch.github.deployments = [{"id": 1, "sha": deployed, "states": [{"state": "success", "created_at": page_live._utc(watch.now)}]}]
    (repo / "unrelated.md").write_text("Another change")
    watch.github.main = _git_commit_all(repo, "Other merge")
    watch.look()
    assert watch.after_github()["page"]["places"]["public_site"]["public"]
    watch.github.main = select("1.0")
    pending = watch.after_github()["page"]
    assert pending["versions"]["selected"]["version"] == "0.9"
    assert pending["places"]["merged_not_public"]


def test_dirty_checkout_cannot_substitute_an_unpublished_lesson_for_its_deployed_edition(watch: Watch) -> None:
    """Defect class: when current work cannot be bound to a clean commit, the public row shows its version."""
    repo = watch.github.repo
    page = "a1/lesson-05"
    source = "site/src/data/a1/lessons/lesson-05/lesson.ts"
    (repo / source).parent.mkdir(parents=True, exist_ok=True)
    _write_json(repo / "plans/workflow/a1.json", _a1_workflow())
    index = repo / f"site/page-versions/{page}/index.json"

    def select(version: str) -> None:
        (repo / source).write_text(f"export const lesson = {{ title: 'Lesson {version}' }};")
        _write_json(index, {"schema": "page-versions.v1", "page": page, "kept": [], "selected": {
            "version": version, "date": "2026-12-26", "sha256": _edition_digest(repo, page, source), "change": "Edition."}})

    select("0.9")
    deployed = _git_commit_all(repo, "Deploy the first lesson edition")
    watch.github.deployments = [{"id": 1, "sha": deployed, "states": [{"state": "success", "created_at": page_live._utc(watch.now)}]}]
    select("1.0")
    watch.live.read_github()
    lesson = watch.live.look(page)["page"]
    assert lesson["versions"]["selected"]["version"] == "0.9"
    assert lesson["places"]["public_site"]["public"]
    assert lesson["release"]["ready"] is False


def test_unknown_deployment_comparison_does_not_invent_publication_work(watch: Watch) -> None:
    """Defect class: an unrelated dirty file makes a deployed edition look like a merge awaiting publication."""
    repo = watch.github.repo
    entry = "site/src/data/bio/entries/oleksa-dovbush/entry.json"
    _write_json(repo / f"site/page-versions/{PAGE}/index.json", {
        "schema": "page-versions.v1", "page": PAGE, "kept": [], "selected": {
            "version": "1.0", "date": "2026-12-26", "sha256": _edition_digest(repo, PAGE, entry), "change": "Edition."}})
    deployed = watch.github.main = _git_commit_all(repo, "Deploy the first edition")
    watch.github.deployments = [{"id": 1, "sha": deployed, "states": [{"state": "success", "created_at": page_live._utc(watch.now)}]}]
    (repo / "unrelated.md").write_text("Local notes")
    answer = watch.after_github()
    assert answer["page"]["versions"]["selected"]["version"] == "1.0"
    places = answer["page"]["places"]
    assert places["public_site"]["state"] == "deployed"
    assert not places["merged_not_public"]
    assert not any(row["what"] == "publication" for row in answer["running"])


def test_lagging_checkout_does_not_attribute_other_merged_pages_to_a_pull_request(watch: Watch) -> None:
    """A proposal based on newer main used to claim every other page merged since the checkout."""
    github = watch.github
    behind = github.main
    _write_json(github.repo / CHECK, {})
    github.main = _git_commit_all(github.repo, "Another page was merged")
    github.propose(7, lambda: _write_json(github.repo / "site/src/data/a1/lessons/lesson-08/input.json", {}))
    github.git("checkout", "-q", "--detach", behind)
    watch.live.read_github()
    assert watch.live.overview()["pulls"] == {"a1/lesson-08": [7]}


def test_unmappable_path_cannot_hide_a_worker_on_another_page(watch: Watch, ctx: MonitorContext) -> None:
    """A path glob inside one worker's scope broke all activity for the open list."""
    _task(ctx, "worker", owned_paths=["site/src/data/bio/entries/*/entry.json",
                                     "site/src/data/a1/lessons/lesson-08/lesson.ts"])
    assert "a1/lesson-08" in watch.live.overview()["running"]


def test_completed_github_refresh_updates_overview_and_look_immediately_without_waiting_for_local_scan(
    watch: Watch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: overview() and look() serve a frozen stale GitHub source after _refresh() completes until a later _refresh_local() runs."""
    # Initial local scan finishes before GitHub has been read.
    first_overview = watch.live.overview()
    first_look = watch.look()
    assert first_overview["github"]["state"] == "reading"
    assert _source(first_look, "github")["state"] == "reading"

    # Simulate an idle gap followed by a single visit where _refresh_local() runs first,
    # then _refresh() completes after _refresh_local() already saved its snapshot.
    watch.now += page_live.GITHUB_LATE_S + 300
    watch.live._refresh_local()
    head = watch.github.propose(7, lambda: _write_json(watch.github.repo / CHECK, {}))
    watch.github.deployments = [
        {"id": 1, "sha": watch.github.main, "states": [{"state": "success", "created_at": page_live._utc(watch.now)}]},
    ]
    assert head

    # Disable _wake_local so we prove overview() and look() reflect _refresh() without a second local scan.
    monkeypatch.setattr(watch.live, "_wake_local", lambda: None)
    watch.live._refresh()

    after_overview = watch.live.overview()
    assert after_overview["github"]["state"] == "ok"
    assert after_overview["github"]["read_at"] == page_live._utc(watch.now)
    assert after_overview["pulls"][PAGE] == [7]
    assert after_overview["deployed"] == watch.github.main

    after_look = watch.live.look(PAGE, known=first_look["live"]["revision"])
    assert _source(after_look, "github")["state"] == "ok"
    assert _source(after_look, "github")["read_at"] == page_live._utc(watch.now)

    # Even when a later local scan fails, overview() still reports the live GitHub state and fresh timestamp.
    watch.now += 60
    monkeypatch.setattr(watch.live, "_head", lambda: _raise(OSError("gone")))
    watch.live._refresh_local()
    watch.live._refresh()
    during_local_fault = watch.live.overview()
    assert during_local_fault["activity"]["state"] == "unreachable"
    assert during_local_fault["github"]["state"] == "ok"
    assert during_local_fault["github"]["read_at"] == page_live._utc(watch.now)


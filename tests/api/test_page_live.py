"""One page as it is now: both rows by the same rules, changes at the next look, and a named age for a silent source (#2805)."""

from __future__ import annotations

import base64
import json
import subprocess
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import main as api_main
from lu_machinery.api import page_live
from lu_machinery.api.monitor_context import MonitorContext, fixture_context
from lu_machinery.common import github_client
from lu_machinery.fleet_comms.authority import AuthorityService
from tests.api.test_page_life import _git_commit_all, _populate_sample_repo, _write_json

PAGE = "bio/oleksa-dovbush"
URL = f"/api/state/page-live/v1/{PAGE}"
CHECK = "site/src/data/source-checks/bio/oleksa-dovbush.json"
DRAFT = "plans/bio-drafts/oleksa-dovbush/draft.md"


class GitHub:
    """The REST answers for branches of a local repository."""

    def __init__(self, repo: Path) -> None:
        self.repo, self.main, self.open, self.merged = repo, "", {}, {}
        self.foreign: set[int] = set()
        self.fault: Exception | None = None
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
        url = urlsplit(endpoint)
        query = {key: value[0] for key, value in parse_qs(url.query).items()}
        parts = url.path.split("/")
        if url.path == "commits/main":
            return {"sha": self.main, "commit": {"committer": {"date": self.git("log", "-1", "--format=%cI", self.main)}}}
        if url.path == "pulls":
            return [{"number": n, "title": f"Change {n}", "html_url": f"https://github.com/o/r/pull/{n}", "draft": False,
                     "head": {"sha": head, "repo": {"id": 2} if n in self.foreign else {"id": 1}}, "base": {"repo": {"id": 1}}}
                    for n, head in self.open.items()]
        if parts[0] == "pulls" and parts[-1] == "files":
            names = {"A": "added", "M": "modified", "D": "removed"}
            rows = [line.split("\t") for line in self.git("diff", "--name-status", f"main...{self.open[int(parts[1])]}").splitlines()]
            return [{"filename": path, "status": names[kind]} for kind, path in rows]
        if parts[0] == "pulls":
            return {"merged_at": "2026-12-26T12:00:00Z" if int(parts[1]) in self.merged else None,
                    "merge_commit_sha": self.merged.get(int(parts[1]))}
        if parts[0] == "contents":
            body = self.git("show", f"{query['ref']}:{unquote('/'.join(parts[1:]))}")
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
        self.live = page_live.Live(ctx, get=self.github, clock=lambda: self.now)
        monkeypatch.setattr(self.live, "_wake", lambda: None)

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
    assert _states(row)["draft"] != "done" and _states(row)["source_check"] != "done"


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
        patch.setattr(watch.live, "_load", lambda pull, page: None)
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
    assert [(row["number"], row["merged_at"]) for row in answer["work"]] == [(7, "2026-12-26T12:00:00Z")]
    source = _source(answer, "files")
    assert (source["state"], source["reason"]) == ("late", "files_behind_github") and source["since"]
    github.git("merge", "-q", "--ff-only", head)
    answer = watch.after_github()
    assert answer["work"] == [] and _source(answer, "files")["state"] == "ok"
    assert other  # the closed one left without a merge


def test_a_change_in_our_own_records_shows_at_the_next_look_and_a_quiet_look_sends_no_page(
    ctx: MonitorContext, watch: Watch,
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

    monkeypatch.setattr(watch.live, "_head", lambda: (_ for _ in ()).throw(OSError("gone")))
    watch.now += 100
    blind = watch.look()
    for name, state in (("files", "unreachable"), ("tasks", "ok"), ("messages", "ok")):
        assert (_source(blind, name)["state"], _source(blind, name)["read_at"]) == (state, _source(before, name)["read_at"])
    assert blind["page"] == before["page"]
    monkeypatch.undo()
    nothing = page_live.Live(replace(ctx, roots=replace(ctx.roots, project_root=ctx.roots.state_root / "none")), get=watch.github)
    with pytest.raises(OSError, match="files_unreadable"):
        nothing.look(PAGE)


def test_the_call_never_waits_for_github_and_a_click_uses_the_page_that_is_shown(
    ctx: MonitorContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a slow GitHub holds the page back, a stranger reads it, or a request from it is refused as outdated."""
    asked, answer_now = threading.Event(), threading.Event()

    def slow(endpoint: str) -> Any:
        asked.set()
        assert answer_now.wait(30)
        raise OSError("no answer")

    monkeypatch.setattr(page_live, "_github_get", slow)
    app = api_main.create_app(ctx, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    try:
        answer = client.get(URL)
        assert asked.wait(30)
        assert answer.status_code == 200 and answer.headers["X-Snapshot-State"] == "fresh"
        body = answer.json()
        assert _source(body, "github")["state"] == "reading"
        quiet = client.get(URL, params={"known": body["live"]["revision"]}).json()
        assert quiet["unchanged"] is True
        assert client.get(URL, headers={"X-Forwarded-For": "203.0.113.5"}).status_code == 403
        assert client.get("/api/state/page-live/v1/bio/nobody").status_code == 404
        assert client.get("/api/state/page-live/v1/bio/Bad%20Name").status_code == 400
        # No collection of all pages is stored here: only the shown page can vouch for the click.
        click = {"action": "fault", "request_id": uuid4().hex, "revision": body["page"]["request_revision"], "words": "A word is wrong."}
        sent = client.post(f"/api/state/page-requests/v1/{PAGE}", json=click)
        assert sent.status_code == 200, sent.text
    finally:
        answer_now.set()
    later = page_live.Live(ctx, get=slow).look(PAGE)
    assert later["page"]["history"]["messages_total"] == 1

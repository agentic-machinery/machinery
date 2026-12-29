from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import delegate_router, git_hygiene_router, git_prometheus, state_helpers
from lu_machinery.api.config import MonitorProjects
from lu_machinery.api.main import app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.common import git_credentials
from lu_machinery.orchestration.fleet_repos import FleetRepo, MonitorProject


def test_pull_requests_cache_key_uses_task_store_canonicalized_at_setup(tmp_path: Path) -> None:
    """A task-store alias disappearing after setup must not change the PR cache key."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    batch = tmp_path / "batch_state"
    batch.mkdir()
    alias = batch / "tasks"
    alias.symlink_to(tasks, target_is_directory=True)
    ctx = fixture_context(tmp_path).with_roots(batch_state_dir=batch)
    alias.unlink()

    assert git_hygiene_router._pull_requests_cache_key(ctx) == f"{tmp_path}:git:pull-requests:{tasks}"


def test_monitor_pull_requests_omit_hidden_empty_groups_and_keep_private_counts(tmp_path, monkeypatch):
    """Display names and filtered empty groups must never come from the agent inventory response."""
    ctx = fixture_context(tmp_path)
    test_app = FastAPI()
    test_app.state.ctx = ctx
    test_app.include_router(git_hygiene_router.router, prefix="/api/git")
    monitor = MonitorProjects(
        {"int-visible": MonitorProject("nv", "North View", "#316abc", ("pull_requests",), 0)},
        frozenset({"int-hidden"}), frozenset({"fixture/hidden"}), {"int-visible": "fixture/visible"},
        {"int-private": "private-1", "int-visible": "private-2"},
    )
    rows = [
        {"key": "int-hidden", "repository": "fixture/hidden", "name": "Hidden empty group",
         "private": False, "status": "ok", "open_total": 0, "pull_requests": []},
        {"key": "int-visible", "repository": "fixture/visible", "name": "Old label",
         "private": False, "status": "ok", "open_total": 0, "pull_requests": []},
        {"key": "int-private", "repository": "fixture/private", "name": "Private raw label",
         "private": True, "status": "ok", "open_total": 2, "pull_requests": [{"title": None}, {"title": None}]},
        {"key": "int-removed", "repository": "fixture/old", "name": "Removed repository",
         "private": True, "status": "ok", "open_total": 0, "pull_requests": []},
    ]
    payload = {"status": "ok", "observed_at": "2030-01-01T00:00:00Z", "repositories": rows}
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), payload)
    monkeypatch.setattr(git_hygiene_router, "stored_pull_requests", lambda _: (payload, 0.0))
    monkeypatch.setattr(git_hygiene_router, "_live_workers", lambda _: None)
    monkeypatch.setattr(git_hygiene_router, "monitor_projects", lambda: monitor)
    with TestClient(test_app) as client:
        response = client.get("/api/git/pull-requests?view=monitor")
        default = client.get("/api/git/pull-requests").json()
        monkeypatch.setattr(git_hygiene_router, "monitor_projects",
                            lambda: MonitorProjects({}, frozenset(), frozenset(), {}, {}, "monitor_registry_unavailable"))
        unavailable = client.get("/api/git/pull-requests?view=monitor")
    assert response.status_code == 200
    visible, private = response.json()["repositories"]
    assert (visible["name"], visible["project_key"], visible["open_total"]) == ("North View", "nv", 0)
    assert (private["name"], private["repository"], private["open_total"]) == ("Private project", None, 2)
    for text in ("Old label", "int-visible", "int-hidden", "Hidden empty group", "Private raw label", "fixture/private",
                 "Removed repository", "int-removed"):
        assert text not in response.text
    assert [row["key"] for row in default["repositories"]] == ["int-hidden", "int-visible", "int-private", "int-removed"]
    assert "monitor" not in default
    assert unavailable.json()["coverage_partial"] is True
    assert unavailable.json()["repositories"] == []
    assert unavailable.headers["x-snapshot-state"] == "unavailable"


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR", "AGENT_NO_MERGE"):
        env.pop(key, None)
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        env=env,
        text=True,
        check=True,
        timeout=30,
    )
    return proc.stdout


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)


def _create_branch(repo: Path, branch: str, filename: str) -> None:
    _git(repo, "checkout", "-b", branch, "main")
    _write(repo / filename, f"{branch}\n")
    _commit_all(repo, f"add {branch}")
    _git(repo, "checkout", "main")


def _create_merged_branch(repo: Path, branch: str, filename: str) -> None:
    _create_branch(repo, branch, filename)
    _git(repo, "cherry-pick", branch)


def _create_upstream_gone_branch(repo: Path, branch: str, filename: str) -> None:
    _create_branch(repo, branch, filename)
    # A configured upstream with no corresponding tracking ref is what Git reports as gone.
    _git(repo, "config", f"branch.{branch}.remote", "origin")
    _git(repo, "config", f"branch.{branch}.merge", f"refs/heads/{branch}")


def _add_worktree(repo: Path, path: Path, branch: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", str(path), branch)


def _cleanup_fixture(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "codex@example.invalid")
    _git(repo, "config", "user.name", "Codex Test")
    _git(repo, "remote", "add", "origin", f"https://github.com/{_PUBLIC_SLUG}.git")
    _write(repo / ".gitignore", ".worktrees/\nbatch_state/\n")
    _write(repo / "README.md", "base\n")
    _commit_all(repo, "initial")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "branch", "--set-upstream-to=origin/main", "main")

    _create_upstream_gone_branch(repo, "codex/upstream-gone", "branches/upstream-gone.txt")
    _create_merged_branch(repo, "codex/merged-stale", "branches/merged-stale.txt")

    _create_merged_branch(repo, "codex/removable-merged", "branches/removable-merged.txt")
    _add_worktree(repo, repo / ".worktrees" / "removable-merged", "codex/removable-merged")

    _create_upstream_gone_branch(repo, "codex/dirty-gone", "branches/dirty-gone.txt")
    _add_worktree(repo, repo / ".worktrees" / "dirty-gone", "codex/dirty-gone")
    _write(repo / ".worktrees" / "dirty-gone" / "local.txt", "dirty\n")

    _create_merged_branch(repo, "codex/interactive-merged", "branches/interactive-merged.txt")
    _add_worktree(repo, repo / ".worktrees" / "codex-interactive", "codex/interactive-merged")

    _create_merged_branch(repo, "codex/active-dispatch-merged", "branches/active-dispatch.txt")
    _add_worktree(
        repo,
        repo / ".worktrees" / "dispatch" / "codex" / "1526-item2-anchor-parity",
        "codex/active-dispatch-merged",
    )
    batch_state = tmp_path / "state" / "batch_state"
    monkeypatch.setenv("LU_TASKS_DIR", str(batch_state / "tasks"))
    _write(
        batch_state / "tasks" / "1526-item2-anchor-parity.json",
        json.dumps({"task_id": "1526-item2-anchor-parity", "status": "running", "repo": "public",
                    "repository": _PUBLIC_SLUG, "worktree_branch": "codex/active-dispatch-merged",
                    "ticket": f"{_PUBLIC_SLUG}#1526"}),
    )
    # Another repository's task on a branch of the same name, and a task of this repository whose ticket
    # comes from a private record: neither may show its id or ticket on this repository's report.
    _write(batch_state / "tasks" / "merged-stale.json", json.dumps({
        "task_id": "merged-stale", "status": "done", "repo": "elsewhere", "repository": "other-owner/other-repo",
        "worktree_branch": "codex/merged-stale", "ticket": "other-owner/other-repo#5"}))
    _write(batch_state / "tasks" / "removable-merged.json", json.dumps({
        "task_id": "removable-merged", "status": "done", "repo": "public", "repository": _PUBLIC_SLUG,
        "worktree_branch": "codex/removable-merged", "ticket": f"{_PUBLIC_SLUG}#9", "ticket_source_private": True}))

    # The /cleanup route serves ctx.roots.live_repo_root (#7269 step 8) —
    # without swapping the app context, endpoint tests scan the REAL
    # repository: 100+ branches and a dozen multi-GB worktrees on a working
    # orchestrator machine → the resilience middleware's deadline converts
    # the slow scan into a 504 (#5360 isolation class; it only ever passed
    # on checkouts with no worktrees, e.g. CI).
    monkeypatch.setattr(
        app.state,
        "ctx",
        app.state.ctx.with_roots(live_repo_root=repo, project_root=repo, batch_state_dir=batch_state),
    )
    return repo


_PUBLIC_SLUG = "learn-ukrainian/learn-ukrainian.github.io"


def _report(tmp_path: Path, monkeypatch):
    repo = _cleanup_fixture(tmp_path, monkeypatch)
    return git_hygiene_router.compute_git_cleanup(repo)


def _leftovers(tmp_path: Path, monkeypatch, *, warm: bool = True, public: bool = True, key: str = "public",
               request: bool = True):
    """``GET /api/git/cleanup?repo=<key>`` for the fixture repository (built under ``tmp_path`` unless a
    test already built it), with GitHub answered from the fixture.

    Pull requests: #11 merged at ``codex/merged-stale``'s tip, #12 closed at ``codex/upstream-gone``'s tip and
    closing issue 77, #13 open for the name ``codex/dirty-gone`` (its head is another commit). The live remote
    holds ``main``, ``codex/merged-stale``, ``codex/stray`` and the running dispatch's branch. With ``warm`` False the PR history is still loading;
    with ``request`` False only the fixture and the stubs are set up.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "repo" if (tmp_path / "repo").exists() else _cleanup_fixture(tmp_path, monkeypatch)
    tip = lambda branch: _git(repo, "rev-parse", branch).strip()  # noqa: E731
    stamp = "2026-12-06T00:00:00Z"
    other, stray = "f" * 40, "e" * 40

    def node(number, state, branch, oid, issues=()):
        return {"number": number, "state": state, "headRefName": branch, "headRefOid": oid, "updatedAt": stamp,
                "closingIssuesReferences": {"nodes": [{"number": n} for n in issues]}}

    nodes = [
        node(13, "OPEN", "codex/dirty-gone", other),
        node(12, "CLOSED", "codex/upstream-gone", tip("codex/upstream-gone"), (77,)),
        node(11, "MERGED", "codex/merged-stale", tip("codex/merged-stale")),
    ]
    heads = {"main": tip("main"), "codex/merged-stale": tip("codex/merged-stale"), "codex/stray": stray,
             # pushed by the running dispatch whose task id is not the branch's last segment
             "codex/active-dispatch-merged": tip("codex/active-dispatch-merged")}

    def graphql(_cwd, query, **variables):
        page = {"hasNextPage": False, "endCursor": None}
        if "refs(" not in query:
            assert (variables["field"], variables["direction"]) in {("CREATED_AT", "ASC"), ("UPDATED_AT", "DESC")}
            return {"repository": {"pullRequests": {"totalCount": len(nodes), "pageInfo": page, "nodes": nodes}}}
        refs = [{"name": name, "target": {"oid": oid, "committedDate": stamp}} for name, oid in heads.items()]
        return {"repository": {"defaultBranchRef": {"name": "main"}, "pullRequests": {"totalCount": 1},
                               "issues": {"totalCount": 5},
                               "recentlyUpdatedIssues": {"totalCount": 2},
                               "refs": {"totalCount": len(refs), "pageInfo": page, "nodes": refs}}}

    monkeypatch.setattr(git_hygiene_router, "_graphql", graphql)
    monkeypatch.setattr(git_hygiene_router, "_pr_indexes", {})
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key",
                        lambda _ctx: frozenset({("public", _PUBLIC_SLUG)} if public else ()))
    if warm:
        git_hygiene_router.fill_pr_index(_PUBLIC_SLUG, repo)
    else:  # the background fill never finishes: the history is still loading
        monkeypatch.setattr(git_hygiene_router, "fill_pr_index", lambda *_args: None)
    return TestClient(app).get(f"/api/git/cleanup?repo={key}") if request else None


class _History:
    """Fake GitHub with opaque creation cursors and independently sorted updates."""

    def __init__(self, monkeypatch, tmp_path, count=401):
        self.nodes = {
            i: {"number": i, "headRefName": f"topic/{i}", "headRefOid": f"{i:040x}", "state": "CLOSED",
                "updatedAt": (datetime(2025, 1, 1, tzinfo=UTC) + timedelta(minutes=i * 10)).isoformat(),
                "closingIssuesReferences": {"nodes": []}}
            for i in range(1, count + 1)
        }
        self.calls = []
        self.refuse = None
        monkeypatch.setenv("LU_MONITOR_SNAPSHOT_DB", str(tmp_path / "snapshots.sqlite3"))
        monkeypatch.setattr(git_hygiene_router, "_pr_indexes", {})
        monkeypatch.setattr(git_hygiene_router, "_graphql", self.read)

    def read(self, cwd, query, *, name, field, after="offset:0", **kwargs):
        offset = int(after.removeprefix("offset:"))
        self.calls.append((name, field, offset))
        if self.refuse == offset:
            raise git_hygiene_router._ReadFailed("github_rate_limited")
        rows = list(self.nodes.values())
        if field == "UPDATED_AT":
            rows.sort(key=lambda row: row["updatedAt"], reverse=True)
        end = offset + 100
        return {"repository": {"pullRequests": {
            "totalCount": len(rows), "nodes": rows[offset:end],
            "pageInfo": {"hasNextPage": end < len(rows), "endCursor": f"offset:{end}"},
        }}}


def test_restart_refreshes_five_projects_without_replaying_history(tmp_path, monkeypatch):
    history = _History(monkeypatch, tmp_path)
    for project in range(5):
        git_hygiene_router.fill_pr_index(f"org/p{project}", tmp_path)
    history.nodes[1].update(state="OPEN", updatedAt="2026-02-01T00:00:00Z")
    history.nodes[2].update(headRefOid="f" * 40, updatedAt="2026-02-02T00:00:00Z")
    git_hygiene_router._pr_indexes.clear()
    for restart in (True, False):
        history.calls.clear()
        for project in range(5):
            slug = f"org/p{project}"
            if restart:
                git_hygiene_router.fill_pr_index(slug, tmp_path)
            else:
                git_hygiene_router._pr_indexes[slug].refreshed_at = -1000
            view = git_hygiene_router._pr_view(slug, tmp_path)
            assert view["status"] == "ok" and view["indexed"] == 401
            assert view["by_name"]["topic/1"][0]["state"] == "open"
            assert view["by_sha"]["f" * 40][0]["number"] == 2 and f"{2:040x}" not in view["by_sha"]
            calls = [field for name, field, _ in history.calls if name == f"p{project}"]
            assert 1 <= len(calls) <= 2 and set(calls) == {"UPDATED_AT"}


def test_restart_refusal_or_deletion_never_exposes_cached_leftovers(tmp_path, monkeypatch):
    history = _History(monkeypatch, tmp_path)
    slug = "org/p"
    git_hygiene_router.fill_pr_index(slug, tmp_path)
    del history.nodes[1]
    for refusal in (0, None):
        history.refuse = refusal
        git_hygiene_router._pr_indexes.clear()
        git_hygiene_router.fill_pr_index(slug, tmp_path)
        view = git_hygiene_router._pr_view(slug, tmp_path)
        assert view["status"] == "unavailable" and not git_hygiene_router._pr_indexes[slug].complete
        row = git_hygiene_router._leftover_row(name="topic/1", tip=None, committed_at=None, protected=False,
                                               running=False, view=view, decidable=True)
        assert row["class"] == "unknown"
    git_hygiene_router.fill_pr_index(slug, tmp_path)
    assert 1 not in git_hygiene_router._pr_indexes[slug].rows and git_hygiene_router._pr_indexes[slug].complete


def test_refused_page_40_resumes_and_rechecks_earlier_pages(tmp_path, monkeypatch):
    history = _History(monkeypatch, tmp_path, count=4000)
    slug = "org/p"
    history.refuse = 3900
    git_hygiene_router.fill_pr_index(slug, tmp_path)
    assert history.calls[-1] == ("p", "CREATED_AT", 3900)
    assert not git_hygiene_router._pr_indexes[slug].complete
    git_hygiene_router._pr_indexes.clear()
    history.calls.clear()
    history.refuse = None
    now = datetime.now(UTC)
    history.nodes[1].update(state="OPEN", updatedAt=now.isoformat())
    history.nodes[4000].update(updatedAt=(now + timedelta(hours=1)).isoformat())
    git_hygiene_router.fill_pr_index(slug, tmp_path)
    assert history.calls[0] == ("p", "CREATED_AT", 3900)
    index = git_hygiene_router._pr_indexes[slug]
    assert index.complete and len(index.rows) == 4000 and index.rows[1]["state"] == "open"


def test_full_reads_are_serial_across_projects(tmp_path, monkeypatch):
    history = _History(monkeypatch, tmp_path)
    entered, contended = threading.Event(), threading.Event()
    gate = getattr(git_hygiene_router, "_full_read_lock", threading.Lock())

    class ObservedLock:
        def __enter__(self):
            if gate.locked():
                contended.set()
            gate.acquire()

        def __exit__(self, *_):
            gate.release()

    def read(*args, **kwargs):
        if kwargs["name"] == "first" and not entered.is_set():
            entered.set()
            assert contended.wait(timeout=5)
        elif kwargs["name"] == "second":
            contended.set()
        return history.read(*args, **kwargs)

    monkeypatch.setattr(git_hygiene_router, "_full_read_lock", ObservedLock(), raising=False)
    monkeypatch.setattr(git_hygiene_router, "_graphql", read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(git_hygiene_router.fill_pr_index, "org/first", tmp_path)
        assert entered.wait(timeout=5)
        second = pool.submit(git_hygiene_router.fill_pr_index, "org/second", tmp_path)
        first.result()
        second.result()
    assert [name for name, field, _ in history.calls if field == "CREATED_AT"] == ["first"] * 5 + ["second"] * 5


def test_damaged_or_incompatible_history_rebuilds(tmp_path, monkeypatch):
    history = _History(monkeypatch, tmp_path)
    git_hygiene_router.fill_pr_index("org/p", tmp_path)
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    path = files[0]
    for damage in ("truncated", "version", "row", "slug"):
        saved = json.loads(path.read_bytes())
        if damage == "version":
            saved["version"] = "older"
        elif damage == "row":
            saved["rows"][0].pop("head_ref")
        elif damage == "slug":
            saved["slug"] = "org/other"
        path.write_text("{" if damage == "truncated" else json.dumps(saved))
        git_hygiene_router._pr_indexes.clear()
        history.calls.clear()
        git_hygiene_router.fill_pr_index("org/p", tmp_path)
        assert history.calls[0] == ("p", "CREATED_AT", 0)
        assert git_hygiene_router._pr_indexes["org/p"].complete


def _rows(body: dict, section: str, key: str = "name") -> dict:
    return {row[key]: row for row in body[section]}


def test_stale_branch_upstream_gone(tmp_path: Path, monkeypatch) -> None:
    result = _report(tmp_path, monkeypatch)

    stale = {branch.name: branch for branch in result.stale_branches}
    assert stale["codex/upstream-gone"].upstream_gone is True

    # The per-repository report: a closed PR at the tip, its issue from the PR's closing reference (never
    # stored), an unknown key refused before anything is cached, and a PR history still loading is
    # "unknown" with its reason, never "no-PR".
    response = _leftovers(tmp_path, monkeypatch)
    body = response.json()
    assert response.status_code == 200 and body["availability"] == "ok" and body["error"] is None
    gone = _rows(body, "local_branches")["codex/upstream-gone"]
    assert gone["class"] == "closed"
    assert gone["pr"] == {"number": 12, "state": "closed", "matched_by": "tip", "tip_is_pr_head": True}
    assert gone["issue"] == {"numbers": [77], "source": "closing_reference"}
    assert TestClient(app).get("/api/git/cleanup?repo=nope").status_code == 404
    # A PR deleted on GitHub leaves the index larger than GitHub's count: that reads as unavailable with a
    # reason (never a missing one), and a full read replaces the rows instead of keeping the stale one.
    index = git_hygiene_router._pr_indexes[_PUBLIC_SLUG.lower()]
    index.rows[99] = {**index.rows[11], "number": 99}
    index.complete, index.failure, index.refill_at = False, "pr_index_incomplete", time.monotonic() + 1000
    view = git_hygiene_router._pr_view(_PUBLIC_SLUG, tmp_path / "repo")
    assert (view["status"], view["reason"]) == ("unavailable", "pr_index_incomplete")
    # A refresh that finds the index still incomplete leaves the time of the next full read alone.
    index.refill_at = 5.0
    git_hygiene_router._store_pr_rows(index, [], len(index.rows) - 1, replace=False)
    assert index.refill_at == 5.0 and not index.complete
    git_hygiene_router.fill_pr_index(_PUBLIC_SLUG, tmp_path / "repo")
    assert 99 not in index.rows and index.complete and index.failure is None and index.refill_at == 0.0
    warming = _leftovers(tmp_path / "again", monkeypatch, warm=False).json()
    assert warming["availability"] == "partial" and "pull_requests:warming" in warming["error"]
    assert {row["class"] for row in warming["local_branches"]} <= {"unknown", "protected", "running task"}
    assert warming["counts"]["tip_at_merged_or_closed_pr_head"] is None and warming["counts"]["no_issue_link"] is None


def test_stale_branch_merged_to_main(tmp_path: Path, monkeypatch) -> None:
    result = _report(tmp_path, monkeypatch)

    stale = {branch.name: branch for branch in result.stale_branches}
    assert stale["codex/merged-stale"].fully_merged_to_main is True

    # Class column and the plan's success measures, from the live remote heads and the merged PR's head.
    body = _leftovers(tmp_path, monkeypatch).json()
    local, remote = _rows(body, "local_branches"), _rows(body, "remote_branches")
    assert local["codex/merged-stale"]["class"] == "merged" and remote["codex/merged-stale"]["class"] == "merged"
    assert local["codex/merged-stale"]["pr"]["tip_is_pr_head"] is True
    assert remote["codex/stray"]["class"] == "no-PR" and remote["main"]["class"] == "protected"
    assert local["codex/removable-merged"]["class"] == "no-PR"
    counts = body["counts"]
    assert counts["tip_at_merged_or_closed_pr_head"] == 3  # merged-stale local and remote, upstream-gone local
    assert counts["remote_leftovers"] == 2  # merged-stale and stray; main is protected
    assert counts["leftovers"] == 6  # three local branches, two remote branches and one worktree
    assert counts["no_pr_local_older_than_7_days"] == 0 and counts["worktrees_idle_over_24_hours"] == 0
    assert counts["local_branches"] == {
        "protected": 2, "running task": 1, "open PR": 1, "merged": 1, "closed": 1, "no-PR": 1, "unknown": 0}
    # No issue link: the open and merged local branches (the closed PR closes issue 77, and the no-PR one's
    # task names issue 9 from a withheld ticket), the merged and stray remote ones; protected and
    # running-task entries are never counted, and another repository's task ticket is no link.
    assert counts["no_issue_link"]["local_branches"] == 2 and counts["no_issue_link"]["remote_branches"] == 2
    assert counts["no_issue_link"]["worktrees"] == sum(
        row["class"] in {"open PR", "merged", "closed", "no-PR"} and row["issue"] is None
        and not (row["task"] and row["task"]["issue_ticket"]) for row in body["worktrees"])
    assert (counts["open_pull_requests"], counts["open_issues"]) == (1, 5)
    assert counts["open_issues_stale_14_days"] == 3

    # The host scrape reads the same snapshot with no census or GitHub call of its own.
    from prometheus_client import CollectorRegistry, generate_latest

    ctx = app.state.ctx
    registry = CollectorRegistry()
    registry.register(git_prometheus.FleetGitCollector(ctx, scope="all"))
    scrape = generate_latest(registry).decode()
    assert 'lu_fleet_git_leftovers{repo="public"} 6.0\n' in scrape
    assert 'lu_fleet_github_open_issues_stale_14_days{repo="public"} 3.0\n' in scrape
    assert 'lu_fleet_git_entry_count{kind="local_branches",repo="public"} 7.0\n' in scrape
    assert 'lu_fleet_git_entry_count{kind="remote_branches",repo="public"} 4.0\n' in scrape
    assert 'lu_fleet_git_entry_count{kind="worktrees",repo="public"} 5.0\n' in scrape
    stored = git_hygiene_router.stored_repo_leftovers(ctx, "public")
    monkeypatch.setattr(git_prometheus, "stored_repo_leftovers",
                        lambda _ctx, key: (stored[0], git_prometheus.REPORT_MAX_AGE_S) if key == "public" else None)
    stale_scrape = generate_latest(registry).decode()
    assert 'lu_fleet_git_report_age_seconds{repo="public"}' in stale_scrape
    assert 'lu_fleet_git_leftovers{repo="public"}' not in stale_scrape
    assert 'lu_fleet_github_open_issues{repo="public"}' not in stale_scrape


def test_checked_out_branch_not_stale(tmp_path: Path, monkeypatch) -> None:
    result = _report(tmp_path, monkeypatch)

    stale_names = {branch.name for branch in result.stale_branches}
    assert "codex/removable-merged" not in stale_names
    assert "codex/dirty-gone" not in stale_names

    # A name match with another tip is an open PR whose branch moved; a repository not confirmed public keeps
    # classes and counts only, with no names, commits or PR numbers.
    body = _leftovers(tmp_path, monkeypatch).json()
    moved = _rows(body, "local_branches")["codex/dirty-gone"]
    assert moved["class"] == "open PR" and moved["pr"]["matched_by"] == "name" and moved["pr"]["tip_is_pr_head"] is False
    hidden = _leftovers(tmp_path, monkeypatch, public=False).json()
    assert hidden["public"] is False and hidden["counts"] == body["counts"]
    assert all(row["name"] is None and row["tip_sha"] is None and row["last_commit_at"] is None
               for row in hidden["local_branches"])
    assert {row["pr"]["number"] for row in hidden["local_branches"] if row["pr"]} == {None}
    assert {(row["task"]["id"], row["task"]["ticket"]) for row in hidden["worktrees"] if row["task"]} == {(None, None)}


def test_clean_merged_worktree_is_removable(tmp_path: Path, monkeypatch) -> None:
    result = _report(tmp_path, monkeypatch)

    removable = {worktree.branch: worktree for worktree in result.removable_worktrees}
    assert removable["codex/removable-merged"].clean is True
    assert removable["codex/removable-merged"].fully_merged_to_main is True


def test_default_cleanup_from_linked_worktree_protects_primary(tmp_path: Path, monkeypatch) -> None:
    """The primary and serving checkouts both stay protected when they are different."""
    repo = _cleanup_fixture(tmp_path, monkeypatch)
    linked = repo / ".worktrees" / "removable-merged"
    monkeypatch.setattr(app.state, "ctx", app.state.ctx.with_roots(live_repo_root=linked))

    response = TestClient(app).get("/api/git/cleanup")

    assert response.status_code == 200
    body = response.json()
    protected = _rows(body, "protected_worktrees", "branch")
    assert protected["main"]["reason"] == "primary checkout"
    assert protected["codex/removable-merged"]["reason"] == "Monitor checkout"
    removable = _rows(body, "removable_worktrees", "branch")
    assert "main" not in removable
    assert "codex/removable-merged" not in removable


def test_dirty_worktree_not_removable(tmp_path: Path, monkeypatch) -> None:
    result = _report(tmp_path, monkeypatch)

    assert "codex/dirty-gone" not in {worktree.branch for worktree in result.removable_worktrees}


def test_interactive_worktree_is_protected(tmp_path: Path, monkeypatch) -> None:
    result = _report(tmp_path, monkeypatch)

    protected = {worktree.branch: worktree for worktree in result.protected_worktrees}
    assert protected["codex/interactive-merged"].reason == "interactive session (contains 'interactive' in path)"
    body = _leftovers(tmp_path, monkeypatch).json()
    assert _rows(body, "worktrees", "branch")["codex/interactive-merged"]["class"] == "protected"
    assert _rows(body, "worktrees", "branch")["main"]["primary"] is True
    assert "codex/interactive-merged" not in {worktree.branch for worktree in result.removable_worktrees}


def test_interactive_path_substrings_do_not_protect_cleanup_rows(tmp_path: Path, monkeypatch) -> None:
    """Interactive names protect their own worktrees without protecting descendants."""
    parent = tmp_path / "interactive"
    parent.mkdir()
    repo = _cleanup_fixture(parent, monkeypatch)
    _git(repo, "worktree", "move", ".worktrees/codex-interactive", ".worktrees/my-interactive-tab")

    plain = TestClient(app).get("/api/git/cleanup").json()
    assert _rows(plain, "removable_worktrees", "branch")["codex/removable-merged"]["clean"] is True
    assert _rows(plain, "protected_worktrees", "branch")["codex/interactive-merged"]["reason"].startswith("interactive session")
    report = _leftovers(parent, monkeypatch).json()
    for section, key in (("worktrees", "branch"), ("local_branches", "name")):
        rows = _rows(report, section, key)
        assert rows["codex/removable-merged"]["class"] == "no-PR"
        assert rows["codex/interactive-merged"]["class"] == "protected"


def test_active_dispatch_worktree_is_protected(tmp_path: Path, monkeypatch) -> None:
    result = _report(tmp_path, monkeypatch)

    protected = {worktree.branch: worktree for worktree in result.protected_worktrees}
    assert protected["codex/active-dispatch-merged"].reason == "active dispatch (matches .worktrees/dispatch/**)"
    body = _leftovers(tmp_path, monkeypatch).json()
    assert _rows(body, "worktrees", "branch")["codex/active-dispatch-merged"]["class"] == "running task"
    assert _rows(body, "local_branches")["codex/active-dispatch-merged"]["class"] == "running task"
    # The same branch on the live remote is the same running task, not a remote leftover.
    assert _rows(body, "remote_branches")["codex/active-dispatch-merged"]["class"] == "running task"
    # Each entry the task record names carries its task and ticket; an entry no record names has none.
    task = {"id": "1526-item2-anchor-parity", "status": "running", "ticket": f"{_PUBLIC_SLUG}#1526",
            "issue_ticket": True}
    assert _rows(body, "local_branches")["codex/active-dispatch-merged"]["task"] == task
    assert _rows(body, "remote_branches")["codex/active-dispatch-merged"]["task"] == task
    assert _rows(body, "worktrees", "branch")["codex/active-dispatch-merged"]["task"] == task
    # Another repository's record never names this repository's branch; a record that is not public
    # (its ticket comes from a private record) keeps its id and ticket back.
    assert _rows(body, "local_branches")["codex/merged-stale"]["task"] is None
    assert _rows(body, "local_branches")["codex/removable-merged"]["task"] == {
        "id": None, "status": "done", "ticket": None, "issue_ticket": True}
    assert "codex/active-dispatch-merged" not in {worktree.branch for worktree in result.removable_worktrees}


def test_foreign_running_task_does_not_protect_repo_leftovers(tmp_path: Path, monkeypatch) -> None:
    """A matching candidate ID from another repository must not give any row the running class."""
    _cleanup_fixture(tmp_path, monkeypatch)
    tasks = tmp_path / "state" / "batch_state" / "tasks"
    for task_id, branch in (("upstream-gone", "upstream-gone"), ("1526-item2-anchor-parity", "active-dispatch-merged")):
        _write(tasks / f"{task_id}.json", json.dumps({
            "task_id": task_id, "status": "running", "repository": "other-owner/other-repo",
            "worktree_branch": f"codex/{branch}",
        }))

    report = _leftovers(tmp_path, monkeypatch).json()

    assert _rows(report, "local_branches")["codex/upstream-gone"]["class"] == "closed"
    for section, key in (("local_branches", "name"), ("remote_branches", "name"), ("worktrees", "branch")):
        row = _rows(report, section, key)["codex/active-dispatch-merged"]
        assert row["class"] == "no-PR"
        assert row["task"] is None


def test_git_read_failure_is_unavailable_never_an_empty_list(tmp_path: Path, monkeypatch) -> None:
    """Defect class: git that cannot list the branches must not read as a repository with none (an empty
    list a steward would take for "nothing left over", and a count of 0 for "clean")."""
    _leftovers(tmp_path, monkeypatch, request=False)  # fixture, warm PR index, GitHub answers
    real_run_git = git_hygiene_router._run_git

    def failing(args, **kwargs):
        return (128, "", "fatal: broken") if "for-each-ref" in args else real_run_git(args, **kwargs)

    monkeypatch.setattr(git_hygiene_router, "_run_git", failing)
    client = TestClient(app)
    body = client.get("/api/git/cleanup?repo=public").json()
    assert body["availability"] == "partial" and "local_branches:git_branches_unreadable" in body["error"]
    assert body["local_branches"] is None and body["sections"]["local_branches"]["status"] == "unavailable"
    assert body["counts"]["local_branches"] is None
    assert body["counts"]["no_pr_local_older_than_7_days"] is None
    assert body["counts"]["tip_at_merged_or_closed_pr_head"] is None
    assert body["counts"]["no_issue_link"]["local_branches"] is None
    assert body["remote_branches"], "a read that did succeed stays visible"
    plain = client.get("/api/git/cleanup")  # the plain report names the failed read too
    assert plain.status_code == 200 and plain.json()["availability"] == "unavailable"
    assert plain.json()["error"] == "git_unreadable" and plain.headers["x-snapshot-state"] == "unavailable"
    monkeypatch.setattr(git_hygiene_router, "_run_git", real_run_git)
    # The failed report was not kept: the next read is a fresh, complete one.
    assert client.get("/api/git/cleanup?repo=public").json()["availability"] == "ok"

    # Branch classes also need the worktree list and the task store: an unreadable one leaves the rows
    # "unknown" and the counts null, never a class or a zero worked out from an empty list.
    monkeypatch.setattr(git_hygiene_router, "_run_git",
                        lambda args, **kwargs: (128, "", "") if "worktree" in args else real_run_git(args, **kwargs))
    state_helpers.cache_invalidate()  # the complete report above is cached for its TTL
    blind = client.get("/api/git/cleanup?repo=public").json()
    assert "worktrees:git_worktrees_unreadable" in blind["error"] and blind["worktrees"] is None
    assert {row["class"] for row in blind["local_branches"]} <= {"unknown", "protected"}
    assert {row["worktree"] for row in blind["local_branches"]} == {None}
    assert blind["counts"]["remote_leftovers"] is None and blind["counts"]["worktrees"] is None
    monkeypatch.setattr(git_hygiene_router, "_run_git", real_run_git)
    monkeypatch.setattr(git_hygiene_router, "_task_record_names", lambda _dir: None)
    tasks = client.get("/api/git/cleanup?repo=public").json()
    assert "running_tasks:task_store_unreadable" in tasks["error"]
    assert tasks["counts"]["tip_at_merged_or_closed_pr_head"] is None

    # A failed GitHub refresh still uses the repository's 15-minute refresh budget.
    state_helpers.cache_invalidate()
    now = [1000.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now[0])
    calls = []

    def remote_timeout(*_args, **_kwargs):
        calls.append(now[0])
        raise git_hygiene_router._ReadFailed("github_timeout")

    monkeypatch.setattr(git_hygiene_router, "_read_remote_heads", remote_timeout)
    for instant in (1000.0, 1899.0, 1900.0):
        now[0] = instant
        body = client.get("/api/git/cleanup?repo=public").json()
        assert body["sections"]["remote_branches"]["reason"] == "github_timeout"
        assert body["counts"]["open_issues_stale_14_days"] is None
    assert calls == [1000.0, 1900.0]


def test_git_cleanup_reuses_cherry_answers_until_a_tip_moves(tmp_path: Path, monkeypatch) -> None:
    """Defect class: a stale ``fully_merged_to_main`` after ``main`` or a branch moves, ``git cherry``
    re-run for every unchanged branch on each report, an answer filed under tips it was not
    computed for, or a failed cherry (git error or ancestry fallback) remembered."""
    main_tip = ["m1"]
    asked: list[tuple[str, str, str | None]] = []
    # branch -> (fully merged, cacheable); cacheable False is a failed cherry.
    answers: dict[str, tuple[bool, bool]] = {"a": (True, True), "b": (False, True)}

    def run_git(args: list[str], *, cwd: Path, **_kwargs: object) -> tuple[int, str, str]:
        if args[:1] != ["rev-parse"]:
            # Without a merge base the cheap prefilter decides nothing: every branch goes to cherry.
            return 1, "", "stub: no git"
        return 0, f"{main_tip[0]}\n", ""

    def answer(branch: str, cwd: Path, *, main: str, tip: str | None) -> tuple[bool, bool]:
        asked.append((branch, main, tip))
        return answers[branch]

    monkeypatch.setattr(git_hygiene_router, "_run_git", run_git)
    monkeypatch.setattr(git_hygiene_router, "_merged_to_main_answer", answer)
    monkeypatch.setattr(git_hygiene_router, "_merged_memo", {})
    branches = [{"name": "a", "_full_sha": "a1"}, {"name": "b", "_full_sha": "b1"}]

    def merged() -> dict[str, bool]:
        return git_hygiene_router._branches_merged_to_main(branches, tmp_path)

    assert merged() == {"a": True, "b": False}
    # Each answer is computed for the exact tips its memo key names.
    assert sorted(asked) == [("a", "m1", "a1"), ("b", "m1", "b1")]
    asked.clear()
    assert merged() == {"a": True, "b": False}
    assert asked == []

    branches[1] = {"name": "b", "_full_sha": "b2"}
    answers["b"] = (True, True)
    assert merged() == {"a": True, "b": True}
    assert asked == [("b", "m1", "b2")]
    asked.clear()

    main_tip[0] = "m2"
    answers["a"] = (False, True)
    assert merged() == {"a": False, "b": True}
    assert sorted(asked) == [("a", "m2", "a1"), ("b", "m2", "b2")]
    asked.clear()

    # A failed cherry answers this report only and is asked again next time.
    answers["a"] = (False, False)
    branches[0] = {"name": "a", "_full_sha": "a2"}
    assert merged() == {"a": False, "b": True}
    answers["a"] = (True, True)
    assert merged() == {"a": True, "b": True}
    assert asked == [("a", "m2", "a2"), ("a", "m2", "a2")]


def test_merged_decision_matches_git_cherry_for_every_branch(tmp_path: Path, monkeypatch) -> None:
    """Defect class: the cherry-free branch decision answers differently from ``git cherry``
    (a branch reported merged that is not, or the reverse), or decides a branch it cannot judge;
    or git output that is not UTF-8 (a path, branch name, committer name or worktree path) makes the
    report fail (HTTP 500) or drop the entry instead of naming its bytes."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "codex@example.invalid")
    _git(repo, "config", "user.name", "Codex Test")
    _write(repo / "shared.txt", "base\n")
    _commit_all(repo, "initial")

    def branch_with(name: str, filename: str, body: str) -> None:
        _git(repo, "checkout", "-b", name, "main")
        _write(repo / filename, body)
        _commit_all(repo, f"add {name}")
        _git(repo, "checkout", "main")

    _git(repo, "branch", "in-main", "main")
    branch_with("pick", "picked.txt", "p\n")
    branch_with("samepath", "shared.txt", "branch\n")
    branch_with("newpaths", "only-here.txt", "n\n")
    branch_with("spaced", "x y.txt", "same body\n")
    branch_with("quoted", "a\tb.txt", "same body\n")
    # A path that is not UTF-8 must not break the report, and git hashes its bytes with whitespace removed.
    for name, filename, body in (
        ("latin1", b"caf\xe9.txt", b"latin\n"), ("splitutf8", b"caf\xc3 \xa9.txt", b"same body\n"),
    ):
        _git(repo, "checkout", "-b", name, "main")
        with open(os.fsencode(repo) + b"/" + filename, "wb") as handle:
            handle.write(body)
        _commit_all(repo, f"add {name}")
        _git(repo, "checkout", "main")
    # ``main`` moves on, so the cherry-picked commit gets an id of its own.
    _write(repo / "shared.txt", "main\n")
    _commit_all(repo, "main moves")
    _git(repo, "cherry-pick", "pick")
    # Git hashes a path with its whitespace removed: these equal the two branches' patches.
    _write(repo / "xy.txt", "same body\n")
    _commit_all(repo, "spaceless")
    _write(repo / "ab.txt", "same body\n")
    _commit_all(repo, "tabless")
    with open(os.fsencode(repo) + b"/caf\xc3\xa9.txt", "wb") as handle:
        handle.write(b"same body\n")
    _commit_all(repo, "splitless")

    main = _git(repo, "rev-parse", "main").strip()
    expected = {
        "main": True, "in-main": True, "pick": True, "samepath": False,
        "newpaths": False, "spaced": True, "quoted": True, "latin1": False, "splitutf8": True,
    }

    def answers() -> dict[str, bool]:
        branches = git_hygiene_router._list_local_branches(repo)
        monkeypatch.setattr(git_hygiene_router, "_merged_memo", {})
        merged = git_hygiene_router._branches_merged_to_main(branches, repo, main)
        cherry = {
            branch["name"]: git_hygiene_router._merged_to_main_answer(
                branch["name"], repo, main=main, tip=branch["_full_sha"])[0]
            for branch in branches
        }
        assert merged == cherry
        return merged

    assert answers() == expected
    keys = [(b["name"], b["_full_sha"]) for b in git_hygiene_router._list_local_branches(repo)]
    decided = git_hygiene_router._decide_without_cherry(keys, main, repo)
    names = {name: verdict for (name, _tip), verdict in decided.items()}
    # Only the branches the cheap facts settle; one whose paths ``main`` also changed, or whose path git quotes, is left to cherry.
    assert names == {"main": True, "in-main": True, "newpaths": False, "latin1": False}

    # No common ancestor with main: the decision stands aside and cherry answers for every branch.
    _git(repo, "checkout", "--orphan", "unrelated")
    _git(repo, "rm", "-rf", ".")
    _write(repo / "lone.txt", "x\n")
    _commit_all(repo, "unrelated root")
    _git(repo, "checkout", "main")
    assert answers() == {**expected, "unrelated": False}
    keys = [(b["name"], b["_full_sha"]) for b in git_hygiene_router._list_local_branches(repo)]
    assert git_hygiene_router._decide_without_cherry(keys, main, repo) == {}

    # Output that is not UTF-8 (a branch name, a committer name, a dispatch worktree path) and names
    # that text decoding or ``str.splitlines``/``strip`` would damage: a committer name with a carriage
    # return, a branch name with U+2028, a worktree path ending in U+0085. ``main`` moves to a commit
    # whose committer is latin-1, so the branches at it are merged. Each must be named by its bytes, over HTTP too.
    tree = _git(repo, "rev-parse", "main^{tree}").strip()
    commit = (
        f"tree {tree}\nparent {main}\nauthor T <a@example.invalid> 1700000000 +0000\n"
        "committer Jos\udce9\rK <a@example.invalid> 1700000000 +0000\n\nlatin-1 committer\n"
    ).encode("utf-8", "surrogateescape")
    sha = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo, input=commit,
        capture_output=True, check=True, timeout=30).stdout.decode().strip()
    _git(repo, "update-ref", "refs/heads/main", sha)
    for ref in (b"refs/heads/br\xe9", "refs/heads/br\u2028tail".encode()):
        subprocess.run(["git", "update-ref", ref, sha], cwd=repo, check=True, timeout=30)
    worktree = os.fsencode(repo) + b"/.worktrees/dispatch/codex/wt\xe9\xc2\x85"
    subprocess.run(["git", "worktree", "add", worktree, "in-main"], cwd=repo, check=True, capture_output=True, timeout=30)
    monkeypatch.setattr(app.state, "ctx", app.state.ctx.with_roots(live_repo_root=repo, project_root=repo))
    report = git_hygiene_router.compute_git_cleanup(repo)
    response = TestClient(app).get("/api/git/cleanup")
    assert response.status_code == 200
    assert response.json()["stale_branches"] == [
        branch.model_dump(mode="json") for branch in report.stale_branches]
    stale = {branch.name: branch for branch in report.stale_branches}
    assert stale["br\\xe9"].committer == "Jos\\xe9\rK"
    assert "br\u2028tail" in stale
    removable = ".worktrees/dispatch/codex/wt\\xe9\x85"
    assert [item.path for item in report.removable_worktrees] == [removable]
    assert [item["path"] for item in response.json()["removable_worktrees"]] == [removable]
    # The ancestry fallback (``git cherry`` failed) keeps a ref name whole too.
    assert git_hygiene_router._merged_to_main_answer("br\u2028tail", repo, main=sha, tip="not-a-commit") == (True, False)


def _graphql_result(monkeypatch, returncode: int, stdout: str) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        git_hygiene_router.github_client,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=returncode, stdout=stdout, stderr=""),
    )


# The three-project registry's active slugs, in query alias order (r0, r1, r2).
_THREE_SLUGS = ("new-owner/machinery", "old-owner/product.pages", "other-owner/private-infra")


def _canonical(repos: dict) -> dict:
    """GitHub's canonical ``nameWithOwner`` on each aliased repository, as a real reading carries it (#2119)."""
    return {alias: {"nameWithOwner": _THREE_SLUGS[int(alias[1:])], **row} if isinstance(row, dict) else row
            for alias, row in repos.items()}


def _three_repo_registry(monkeypatch) -> dict:
    """The test's own three-project registry and an empty unknown-since memory."""
    catalog = {
        "machinery": FleetRepo("machinery", "new-owner/machinery", "machinery", "public-machinery", default=True),
        "public": FleetRepo("public", "old-owner/product.pages", "product", "public-monorepo"),
        "infra-private": FleetRepo("infra-private", "other-owner/private-infra", "private-infra", "private-infra",
                                   repository_id=1, visibility="private", alternate_github="alt-owner/Private-Infra"),
    }
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "_UNKNOWN_SINCE", {})
    _select_slugs(monkeypatch, catalog)
    return catalog


def _select_slugs(monkeypatch, catalog: dict, chosen: dict[str, str] | None = None) -> None:
    """The test's own host selector (CI hosts have none): each transferred row's chosen slug, default its github.

    Read at every resolution, so a row the test swaps into ``catalog`` later is selected too.
    """
    monkeypatch.setattr(git_credentials, "load_selector", lambda **_kwargs: git_credentials.SelectorState(
        {key: (chosen or {}).get(key, row.github) for key, row in catalog.items() if row.alternate_github},
        "d" * 64,
    ))


def test_pull_requests_route_hides_private_repo_titles_and_branches(monkeypatch, tmp_path: Path) -> None:
    """Defect class: a private repository's PR titles or branch names leak through the Monitor."""

    node = {"number": 7, "title": "secret-title", "url": "https://github.com/o/r/pull/7", "isDraft": False,
            "createdAt": "2030-01-01T00:00:00Z", "headRefName": "codex/secret-branch", "mergeStateStatus": "CLEAN",
            "mergeQueueEntry": {"position": 1, "state": "QUEUED"},
            "headRefOid": "abc", "headRef": {"target": {"oid": "abc", "statusCheckRollup": {"state": "SUCCESS"},
                                                        "status": {"context": {"state": "SUCCESS"}}}}}
    pinned = {"isTruncated": False, "text": '[[package]]\nname = "lu-machinery"\nversion = "0.1.68"\n'}
    tip = {"target": {"statusCheckRollup": {"state": "FAILURE"}}}
    extra = {"defaultBranchRef": tip, "pin": pinned}
    repos = {"r0": {"isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [node]}, **extra},
             "r1": {"isPrivate": True, "pullRequests": {"totalCount": 1, "nodes": [node]}, **extra},
             "r2": {"pullRequests": {"totalCount": 1, "nodes": [node]}, **extra}}
    catalog = _three_repo_registry(monkeypatch)
    # r2 states no visibility and carries a public role: only the fail-closed default can make it private.
    catalog["infra-private"] = FleetRepo("infra-private", "other-owner/private-infra", "private-infra", "public-labs")

    def github_run(args, **_kwargs):
        if "mergeStateStatus" in args[-1]:  # the second read asks for merge states and nothing that names a PR
            assert not any(field in args[-1] for field in ("title", "headRefName", "isPrivate", "pin:"))
            return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {key: {"p7": node} for key in repos}}))
        assert 'r0: repository(owner: "new-owner", name: "machinery")' in args[-1]
        # The machinery repository's own lock is never fetched; every other project's uv.lock is.
        assert args[-1].count('pin: object(expression: "HEAD:uv.lock")') == 2
        assert "pyproject" not in args[-1]
        assert 'r1: repository(owner: "old-owner", name: "product.pages")' in args[-1]
        assert 'r2: repository(owner: "other-owner", name: "private-infra")' in args[-1]
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": _canonical(repos)}))

    monkeypatch.setattr(git_hygiene_router.github_client, "run", github_run)
    payload = git_hygiene_router.compute_pull_requests(tmp_path)
    public, private, unstated = payload["repositories"]
    assert public["pull_requests"][0]["url"] == "https://github.com/new-owner/machinery/pull/7"
    assert public["pull_requests"][0]["number"] == 7 and public["pull_requests"][0]["created_at"]
    assert public["pull_requests"][0]["title"] == "secret-title"
    # An unrecorded branch suffix is withheld on a public repository too.
    assert public["pull_requests"][0]["task_reference"] is None
    assert "secret-branch" not in json.dumps(public["pull_requests"])
    assert public["pull_requests"][0]["queue"] == {"position": 1, "state": "queued"}
    assert public["pull_requests"][0]["merge_state"] == "clean"
    assert public["default_branch"] == {"ci": "failure"}
    # The machinery repository itself shows "self", never a version read from elsewhere.
    assert public["pin"] == {"state": "self", "version": None}
    for repo in (private, unstated):
        assert repo["default_branch"] == {"ci": "failure"}
        # A private project shows counts and states only: its pin is withheld.
        assert repo["pin"] == {"state": "withheld", "version": None}
        assert repo["private"] is True
        # A private project's PRs are states only: no number, title, link or creation time.
        assert [repo["pull_requests"][0][key] for key in ("number", "title", "url", "created_at")] == [None] * 4
        assert repo["pull_requests"][0]["queue"] is not None and repo["pull_requests"][0]["ci"] == "success"
        assert repo["pull_requests"][0]["task_reference"] is None
        assert "secret" not in json.dumps(repo)

    # A private registry role alone makes a project private, whatever GitHub states.
    catalog["machinery"] = FleetRepo("machinery", "new-owner/machinery", "machinery", "private-product")
    by_role = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"][0]
    assert by_role["private"] is True and by_role["pin"]["state"] == "withheld"

    # The pin is the version of the one [[package]] entry named exactly lu-machinery in the uv.lock,
    # read as TOML (CTO ruling for this lineage); anything else is unknown. pyproject.toml is not read.
    def pin_of(repo: dict, *, own: bool = False) -> dict:
        return git_hygiene_router._pin(repo, private=False, errored=False, own=own)

    def lock(body: str) -> dict:
        return {"pin": {"isTruncated": False, "text": body}}

    locked = '[[package]]\nname = "other"\nversion = "9.9.9"\n\n[[package]]\nname = "lu-machinery"\nversion = "1.2.3"\n'
    assert pin_of(lock(locked)) == {"state": "pinned", "version": "1.2.3"}
    assert pin_of(lock(locked), own=True) == {"state": "self", "version": None}
    assert git_hygiene_router._pin(lock(locked), private=True, errored=False, own=True)["state"] == "withheld"
    for malformed in ("not = [toml", 'package = "x"\n', "package = [1]\n", "version = 1\n",
                      '[[package]]\nname = "other"\nversion = "1"\n# name = "lu-machinery"\n',
                      '[[package]]\nname = "lu_machinery"\nversion = "1.2.3"\n',
                      '[[package]]\nname = "lu-machinery"\n', '[[package]]\nname = "lu-machinery"\nversion = 1\n',
                      '[[package]]\nname = "lu-machinery"\nversion = ""\n', locked + locked.split("\n\n")[1],
                      # tomllib raises ValueError past the integer digit limit and RecursionError when nested deep.
                      locked + "n = " + "1" * 5000 + "\n", locked + "d = " + "[" * 5000 + "]" * 5000 + "\n"):
        assert pin_of(lock(malformed)) == {"state": "unknown", "version": None}, malformed
    # A missing, unreadable (non-text) or cut-short lock is unknown, never "does not pin".
    for unread in ({}, {"pin": None}, {"pin": {}}, {"pin": {"isTruncated": False, "text": None}},
                   {"pin": {"isTruncated": True, "text": locked}}, {"pin": {"text": locked}}):
        assert pin_of(unread) == {"state": "unknown", "version": None}, unread
    assert git_hygiene_router._pin(lock(locked), private=False, errored=True, own=False)["state"] == "unknown"
    assert git_hygiene_router._default_branch_ci({}, errored=False) is None
    # Default-branch CI: "none reported" only when GitHub says there is no branch or no rollup;
    # a missing or malformed part, or a state outside GitHub's set, is unknown.
    def ci_of(branch: object) -> dict | None:
        return git_hygiene_router._default_branch_ci({"defaultBranchRef": branch}, errored=False)

    assert ci_of(None) == {"ci": None}
    assert ci_of({"target": {"statusCheckRollup": None}}) == {"ci": None}
    assert ci_of({"target": {"statusCheckRollup": {"state": "SUCCESS"}}}) == {"ci": "success"}
    for malformed in ({}, {"target": None}, {"target": {}}, {"target": {"statusCheckRollup": "x"}},
                      {"target": {"statusCheckRollup": {}}}, {"target": {"statusCheckRollup": {"state": "GREEN"}}}, "x",
                      {"target": {"statusCheckRollup": {"state": "success"}}}, {"target": {"statusCheckRollup": {"state": []}}}):
        assert ci_of(malformed) is None, malformed


def _heading_repo(*, loaded: bool) -> dict:
    if loaded:
        return {"isPrivate": False, "pullRequests": {"totalCount": 0, "nodes": []}}
    return {"isPrivate": False}


def _heading_payload(*loaded: bool) -> dict:
    return {f"r{index}": _heading_repo(loaded=flag) for index, flag in enumerate(loaded)}


def test_pull_request_heading_uses_loaded_repositories(monkeypatch, tmp_path: Path) -> None:
    """Defect class: one unreadable repository marks the pull-request heading unavailable and drops the age of repositories that loaded."""
    state_helpers.cache_invalidate()
    _three_repo_registry(monkeypatch)
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(git_hygiene_router.router, prefix="/api/git")
    payload: dict = {}
    call = {"code": 0, "stdout": None}

    def fake_run(*_args, **_kwargs):
        stdout = call["stdout"] or json.dumps({"data": payload})
        return SimpleNamespace(returncode=call["code"], stdout=stdout, stderr="")

    monkeypatch.setattr(git_hygiene_router.github_client, "run", fake_run)
    client = TestClient(app)

    def heading(loaded: tuple[bool, ...]) -> tuple[object, dict]:
        call["code"] = 0
        payload.clear()
        payload.update(_heading_payload(*loaded))
        state_helpers.cache_invalidate()
        response = client.get("/api/git/pull-requests")
        assert response.status_code == 200
        return response.headers, response.json()

    headers, body = heading((True, True, True))
    assert headers["X-Snapshot-State"] == "fresh"
    assert float(headers["X-Snapshot-Age-S"]) >= 0
    assert headers["X-Snapshot-Stale-After-S"] == "210.0"
    assert [repo["status"] for repo in body["repositories"]] == ["ok", "ok", "ok"]

    headers, body = heading((True, False, True))
    assert headers["X-Snapshot-State"] == "stale"
    assert float(headers["X-Snapshot-Age-S"]) >= 0
    assert [repo["status"] for repo in body["repositories"]] == ["ok", "unknown", "ok"]
    assert body["repositories"][1]["reason"] == "not_readable"
    # The unreadable project says since when, and the live-worker count is unknown (no snapshot), never zero.
    assert body["repositories"][1]["unknown_since"] == body["observed_at"]
    assert body["repositories"][0]["unknown_since"] is None
    assert [repo["live_workers"] for repo in body["repositories"]] == [None, None, None]
    # Live workers count over every slug of a registry row, ignore letter case, and the ones no row
    # names (or with no claim) are reported apart, never dropped. A snapshot past its bound is unknown.
    # A row whose two slugs differ only in case is counted once.
    catalog = git_hygiene_router.load_fleet_repos()
    catalog["machinery"] = FleetRepo("machinery", "new-owner/machinery", "machinery", "public-machinery",
                                     repository_id=2, visibility="public", alternate_github="New-Owner/MACHINERY")
    counts = {"new-owner/machinery": 2, "alt-owner/private-infra": 1, "other-owner/private-infra": 1,
              "ALT-OWNER/PRIVATE-INFRA": 1, "": 1, "gone/elsewhere": 1}
    snapshot = {"age": 1.0}
    real_snapshot = git_hygiene_router.active_snapshot
    monkeypatch.setattr(git_hygiene_router, "active_snapshot",
                        lambda _ctx: SimpleNamespace(read=lambda: ({"live_by_repository": counts}, snapshot["age"])))
    state_helpers.cache_invalidate()
    counted = client.get("/api/git/pull-requests").json()
    assert [repo["live_workers"] for repo in counted["repositories"]] == [2, 0, 3]
    assert counted["live_workers_unattributed"] == 2
    snapshot["age"] = git_hygiene_router.LIVE_WORKERS_MAX_AGE_S + 1
    state_helpers.cache_invalidate()
    aged = client.get("/api/git/pull-requests").json()
    assert [repo["live_workers"] for repo in aged["repositories"]] == [None, None, None]
    # A case-only alternate is no valid transfer: the selector refuses it, so that project is unknown, never read.
    assert (aged["repositories"][0]["status"], aged["repositories"][0]["reason"]) == (
        "unknown", "repository_resolution_failed")
    catalog["machinery"] = FleetRepo("machinery", "new-owner/machinery", "machinery", "public-machinery", default=True)
    monkeypatch.setattr(git_hygiene_router, "active_snapshot", real_snapshot)
    # gh exits 1 when any one repository cannot be resolved; the others still read.
    call["code"] = 1
    payload.clear()
    payload.update({**_heading_payload(True, False, True), "r1": None})
    state_helpers.cache_invalidate()
    partial = client.get("/api/git/pull-requests").json()
    call["code"] = 0
    assert [repo["status"] for repo in partial["repositories"]] == ["ok", "unknown", "ok"]
    # The first failure's time survives the next failed reading of the same project.
    assert partial["repositories"][1]["unknown_since"] == body["repositories"][1]["unknown_since"]
    # A PR list beside an open count that is no non-negative integer is no reading: still unknown,
    # still since the first failure.
    for bad_total in (False, -1, "3", None):
        payload.clear()
        payload.update({**_heading_payload(True, True, True),
                        "r1": {"isPrivate": False, "pullRequests": {"totalCount": bad_total, "nodes": []}}})
        state_helpers.cache_invalidate()
        invalid = client.get("/api/git/pull-requests").json()["repositories"][1]
        assert (invalid["status"], invalid["reason"], invalid["open_total"]) == ("unknown", "github_invalid_response", None)
        assert invalid["unknown_since"] == body["repositories"][1]["unknown_since"]

    headers, body = heading((False, False, False))
    assert (headers["X-Snapshot-State"], headers["X-Snapshot-Age-S"]) == ("unavailable", "unknown")
    assert [repo["status"] for repo in body["repositories"]] == ["unknown", "unknown", "unknown"]

    call["code"] = 1
    call["stdout"] = '{"error": "github_rate_limited"}'
    state_helpers.cache_invalidate()
    failed = client.get("/api/git/pull-requests")
    assert failed.status_code == 200
    assert (failed.headers["X-Snapshot-State"], failed.headers["X-Snapshot-Age-S"]) == ("unavailable", "unknown")
    assert failed.json()["status"] == "unknown"
    # A failed whole read still lists every registered project, each unknown, never an empty list.
    assert [(repo["name"], repo["status"], repo["reason"]) for repo in failed.json()["repositories"]] == [
        ("machinery", "unknown", "github_unavailable"), ("product", "unknown", "github_unavailable"),
        ("private-infra", "unknown", "github_unavailable")]
    assert all(repo["unknown_since"] for repo in failed.json()["repositories"])
    state_helpers.cache_invalidate()


def test_pull_requests_route_reports_unknown_when_github_fails(monkeypatch, tmp_path: Path) -> None:
    """Defect class: a failed or malformed GitHub read renders as "no open PRs" or crashes the route."""
    _three_repo_registry(monkeypatch)
    _graphql_result(monkeypatch, 1, '{"error": "github_rate_limited"}')
    payload = git_hygiene_router.compute_pull_requests(tmp_path)
    assert payload["status"] == "unknown"
    assert payload["reason"] == "github_unavailable"
    assert [(repo["key"], repo["status"], repo["unknown_since"]) for repo in payload["repositories"]] == [
        (key, "unknown", payload["observed_at"]) for key in ("machinery", "public", "infra-private")]
    # No repository came back and gh failed (rate limit): a failed read, not a reading of unreadable projects.
    _graphql_result(monkeypatch, 1, json.dumps({"data": {}, "errors": [{"type": "RATE_LIMITED"}]}))
    limited = git_hygiene_router.compute_pull_requests(tmp_path)
    assert (limited["status"], limited["reason"]) == ("unknown", "github_unavailable")
    _graphql_result(monkeypatch, 0, "not json")
    assert git_hygiene_router.compute_pull_requests(tmp_path)["reason"] == "github_invalid_response"
    _graphql_result(monkeypatch, 0, "[" * 600 + "]" * 600)  # past the JSON depth bound
    assert git_hygiene_router.compute_pull_requests(tmp_path)["reason"] == "github_invalid_response"
    # GitHub's nullable head and contexts read as "no CI yet", never an exception.
    node = {**_open_pr("codex/one", 1), "headRef": None}
    nulls = {**_open_pr("codex/two", 2), "headRef": {"target": {"oid": "abc", "statusCheckRollup": None, "status": None}}}
    repos = _canonical(
        {f"r{i}": {"isPrivate": False, "pullRequests": {"totalCount": 2, "nodes": [node, nulls]}} for i in range(3)})
    _graphql_result(monkeypatch, 0, json.dumps({"data": repos}))
    rows = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"][0]["pull_requests"]
    assert [(row["number"], row["ci"], row["review"]) for row in rows] == [(1, None, None), (2, None, None)]
    # The shared GitHub client refuses a response that carries errors and holds the whole document on its
    # typed result; its stdout is only the error diagnostic. The partial data must still be read.
    document = {"data": {"r0": repos["r0"], "r1": None, "r2": repos["r2"]},
                "errors": [{"type": "NOT_FOUND", "path": ["r1"], "message": "gone"}]}

    def adapter_run(*_args, **_kwargs):
        # The response goes through the shared client's own classifier and process builder.
        client = git_hygiene_router.github_client
        response = client.Response(status=200, headers={"content-type": "application/json"},
                                   body=json.dumps(document).encode())
        result = client._classify_graphql_response(response, response.headers, raw_response=False, reset_at=None, now=0)
        proc = client._result_process(["gh", "api", "graphql"], result, {}, {"capture_output": True, "text": True})
        assert proc.returncode == 1 and "r0" not in proc.stdout  # stdout is only the error diagnostic
        return proc

    monkeypatch.setattr(git_hygiene_router.github_client, "run", adapter_run)
    typed = git_hygiene_router.compute_pull_requests(tmp_path)
    assert typed["status"] == "ok"
    assert [row["status"] for row in typed["repositories"]] == ["ok", "unknown", "ok"]
    # One invalid slug is that project's unknown row; the others are still read in the same call.
    catalog = _three_repo_registry(monkeypatch)
    catalog["public"] = FleetRepo("public", "fixture/invalid!", "product", "public-monorepo")
    queries = []

    def github_run(args, **_kwargs):
        queries.append(args[-1])
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"r0": repos["r0"], "r2": repos["r2"]}}))

    monkeypatch.setattr(git_hygiene_router.github_client, "run", github_run)
    isolated = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"]
    assert [(row["status"], row["reason"]) for row in isolated] == [
        ("ok", None), ("unknown", "invalid_repository"), ("ok", None)]
    assert "invalid!" not in queries[0] and 'r2: repository(owner: "other-owner"' in queries[0]
    _three_repo_registry(monkeypatch)
    _graphql_result(monkeypatch, 0, json.dumps({"data": repos}))
    # A null PR node or a non-list connection marks that repository unknown, never "fewer PRs".
    repos["r1"] = {"isPrivate": False, "pullRequests": {"totalCount": 2, "nodes": [node, None]}}
    repos["r2"] = {"isPrivate": False, "pullRequests": {"totalCount": 2, "nodes": None}}
    _graphql_result(monkeypatch, 0, json.dumps({"data": repos}))
    _ok, null_node, no_list = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"]
    for repo in (null_node, no_list):
        assert (repo["status"], repo["reason"], repo["pull_requests"]) == ("unknown", "github_invalid_response", [])
    # A PR node that lacks a field the query asked for is no reading of that PR either.
    for field in ("mergeQueueEntry", "headRef", "headRefOid", "isDraft", "title"):
        partial = {key: value for key, value in _open_pr("codex/x", 3).items() if key != field}
        repos["r1"] = {"isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [partial]}}
        _graphql_result(monkeypatch, 0, json.dumps({"data": repos}))
        assert git_hygiene_router.compute_pull_requests(tmp_path)["repositories"][1]["status"] == "unknown", field
    # Nor is one whose number, draft flag, queue entry, CI or review state is malformed, or a count below
    # the PRs listed.
    def commit(rollup: object, context: object) -> dict:
        return {"headRef": {"target": {"oid": "abc", "statusCheckRollup": rollup, "status": {"context": context}}}}

    for malformed, total in (({"number": "3"}, 1), ({"number": 0}, 1), ({"isDraft": None}, 1), ({}, 0),
                             ({"mergeQueueEntry": {"position": -2.5, "state": "QUEUED"}}, 1),
                             ({"mergeQueueEntry": {"position": True, "state": "QUEUED"}}, 1),
                             ({"mergeQueueEntry": {"position": 1, "state": "PARKED"}}, 1),
                             (commit({"state": {}}, {"state": "SUCCESS"}), 1),
                             (commit({"state": "SUCCESS"}, {"state": True}), 1),
                             # GitHub's exact enum names and Int range: no other spelling, no case folding.
                             (commit({"state": "success"}, {"state": "SUCCESS"}), 1),
                             (commit({"state": "SUCCESS"}, {"state": "sUcCeSs"}), 1),
                             ({"mergeQueueEntry": {"position": 1, "state": "queued"}}, 1),
                             ({"mergeQueueEntry": {"position": 1, "state": "LOC\u212aED"}}, 1),
                             ({"mergeQueueEntry": {"position": 2**31, "state": "QUEUED"}}, 1),
                             ({"mergeQueueEntry": {"position": 1, "state": []}}, 1),
                             ({"createdAt": "2030-01-01"}, 1), ({"createdAt": "2030-01-01T00:00:00+05:00"}, 1),
                             ({"createdAt": None}, 1), ({"headRefName": 7}, 1), ({}, 2**31),
                             ({"title": None}, 1), ({"title": 7}, 1)):
        repos["r1"] = {"isPrivate": False, "pullRequests": {"totalCount": total, "nodes": [{**_open_pr("codex/x", 3), **malformed}]}}
        _graphql_result(monkeypatch, 0, json.dumps({"data": repos}))
        assert git_hygiene_router.compute_pull_requests(tmp_path)["repositories"][1]["status"] == "unknown", malformed
    # A merge state GitHub did not give, or spelled otherwise, is unknown on that PR alone.
    for state in ("clean", {}, None):
        repos["r1"] = {"isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [
            {**_open_pr("codex/x", 3), "mergeStateStatus": state}]}}
        _graphql_result(monkeypatch, 0, json.dumps({"data": _canonical(repos)}))
        row = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"][1]
        assert (row["status"], row["pull_requests"][0]["merge_state"]) == ("ok", "unknown"), state
    # GitHub nulls a failed field and keeps its parent: an error anywhere in a repository's PRs leaves
    # that repository unknown (never "not queued" or "no CI yet"); one on its pin or CI leaves only that
    # field unknown; an error naming no repository of the query is no reading at all.
    uv_lock = {"isTruncated": False, "text": '[[package]]\nname = "lu-machinery"\nversion = "0.1.70"\n'}
    repos["r0"] = {"isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [_open_pr("codex/x", 3)]}}
    repos["r1"] = {"isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [_open_pr("codex/y", 4)]}, "pin": uv_lock}
    repos["r2"] = {"isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [_open_pr("codex/z", 5)]}, "pin": uv_lock}
    repos = _canonical(repos)
    _graphql_result(monkeypatch, 0, json.dumps({"data": repos}))
    assert [row["pin"] for row in git_hygiene_router.compute_pull_requests(tmp_path)["repositories"]] == [
        {"state": "self", "version": None}, {"state": "pinned", "version": "0.1.70"},
        {"state": "withheld", "version": None}]
    errors = [{"path": ["r0", "pullRequests", "nodes", 0, "mergeQueueEntry"], "message": "failed"},
              {"path": ["r1", "pin"], "message": "failed"}]
    _graphql_result(monkeypatch, 1, json.dumps({"data": repos, "errors": errors}))
    queue_failed, pin_failed, third = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"]
    assert (queue_failed["status"], queue_failed["pull_requests"], queue_failed["unknown_since"] is not None) == (
        "unknown", [], True)
    assert (pin_failed["status"], pin_failed["pin"]["state"], third["status"]) == ("ok", "unknown", "ok")
    # An error on isPrivate makes the project private, whatever value stands beside it.
    _graphql_result(monkeypatch, 1, json.dumps({"data": repos, "errors": [{"path": ["r1", "isPrivate"], "message": "x"}]}))
    forced = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"][1]
    assert (forced["private"], forced["pin"]["state"], forced["pull_requests"][0]["number"]) == (True, "withheld", None)
    # Every path segment after the first must be a field name or a list index, else the error names
    # no field and the whole read is unknown.
    for stray in ({"message": "no path"}, {"path": ["elsewhere"], "message": "x"}, {"path": [], "message": "x"},
                  {"path": [[]], "message": "x"}, {"path": [{}], "message": "x"}, "not an object",
                  {"path": ["r1", "isPrivate", {}], "message": "x"}, {"path": ["r1", True], "message": "x"},
                  {"path": ["r1", "pullRequests", -1], "message": "x"}, {"path": ["r1", "pin", 1.5], "message": "x"},
                  {"path": ["r1", None], "message": "x"}, {"path": ["r1", ["isPrivate"]], "message": "x"}):
        _graphql_result(monkeypatch, 1, json.dumps({"data": repos, "errors": [stray]}))
        assert git_hygiene_router.compute_pull_requests(tmp_path)["status"] == "unknown", stray


def test_merge_states_are_not_read_after_the_shared_deadline(monkeypatch, tmp_path: Path) -> None:
    """Defect class: a slow first read gives the second a fresh 30 s, past the collector's bound for both."""
    calls: list[object] = []
    monkeypatch.setattr(git_hygiene_router.github_client, "run", lambda *_a, **kwargs: calls.append(kwargs["timeout"]))
    for left in (0.0, -0.5):
        assert git_hygiene_router._merge_states(tmp_path, [("machinery", "new-owner", "machinery")], {}, timeout=left) == {}
    assert calls == []


# Untrusted identifier text. These strings are filename-safe under the old check.
_DOTTED = "host.fixture.invalid"
_ADDRESS = "192.0.2.17"
_ARBITRARY = "not a task"
_UPPER = "Kept-Task"
_UNDERSCORE = "has_underscore"
_OVER_LONG = "a" * 65
_UNKNOWN = "no-such-task"
_MISMATCH_NAME = "looks-valid"
_MISMATCH_RECORDED = "other-task"
_KEPT = "kept-task"
_KEPT_LONG = "k" * 64
_KEPT_ARCHIVED = "kept-archived"


def _open_pr(branch: str, number: int, *, is_cross_repository: bool | None = False) -> dict:
    node = {
        "number": number, "title": f"PR {number}", "isDraft": False, "createdAt": "2030-01-01T00:00:00Z",
        "headRefName": branch, "mergeStateStatus": "CLEAN", "mergeQueueEntry": None,
        "headRefOid": "abc", "headRef": {"target": {"oid": "abc", "statusCheckRollup": {"state": "SUCCESS"},
                                                "status": {"context": {"state": "SUCCESS"}}}},
    }
    if is_cross_repository is not None:
        node["isCrossRepository"] = is_cross_repository
    return node


def test_open_pull_pages_report_missing_rows_and_keep_holds_when_titles_are_withheld(tmp_path, monkeypatch):
    """A short page hides open PRs, and removing a title can lose its hold marker."""
    client, _ = _identifier_client(tmp_path, monkeypatch, "", {})
    catalog = git_hygiene_router.load_fleet_repos()
    totals = (80, 107, 1)
    queries = []

    def github(_cwd, query, *, timeout):
        queries.append(query)
        if "mergeStateStatus" in query:
            assert "pullRequest(number: 80)" not in query.split("r1:")[0]
            assert "pullRequest(number: 79)" in query.split("r1:")[0]
            return {"data": {"r0": {"p79": {"number": 79, "mergeStateStatus": "DIRTY"}}}}, 0
        limit = int(query.split("pullRequests(states: OPEN, first: ")[1].split(",")[0])
        data = {}
        for index, (repo, total) in enumerate(zip(catalog.values(), totals, strict=True)):
            nodes = [_open_pr("feature", n) for n in range(1, min(total, limit) + 1)]
            nodes[-1].update(title="[hold] Wait", mergeStateStatus="DIRTY")
            if index == 1:
                nodes[0]["headRef"] = None
            data[f"r{index}"] = {"nameWithOwner": repo.github, "isPrivate": index == 2,
                                  "pullRequests": {"totalCount": total, "nodes": nodes}}
        return {"data": data}, 0

    monkeypatch.setattr(git_hygiene_router, "_graphql_document", github)
    complete, overflow, private = client.get("/api/git/pull-requests").json()["repositories"]
    assert len(queries) == 2
    assert len(complete["pull_requests"]) == complete["open_total"] == 80
    assert complete["pull_requests"][-2]["merge_state"] == "dirty"
    assert complete["missing"] == 0
    assert len(overflow["pull_requests"]) == 100
    assert overflow["missing"] == 7
    assert overflow["missing_heads"] == 1
    assert all(str(n) in overflow["coverage_note"] for n in (100, 107, 7))
    assert private["pull_requests"][0]["title"] is None
    assert private["pull_requests"][0]["held"] is True


def test_moved_pr_head_withholds_only_that_prs_checks(tmp_path, monkeypatch):
    """A branch moving during the read can hide every other pull and revoke public confirmation."""
    _three_repo_registry(monkeypatch)
    moved = {**_open_pr("feature", 1), "headRefOid": "new"}
    stable = _open_pr("other", 2)
    repos = _canonical({"r0": {"isPrivate": False, "pullRequests": {"totalCount": 2, "nodes": [moved, stable]}}})
    _graphql_result(monkeypatch, 0, json.dumps({"data": repos}))
    row = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"][0]
    assert (row["status"], row["private"], row["open_total"], row["missing_heads"]) == ("ok", False, 2, 1)
    assert [(p["ci"], p["review"]) for p in row["pull_requests"]] == [(None, None), ("success", "success")]
    assert "incomplete" in row["coverage_note"]


def _graphql_repos(*repo_nodes: list[dict]) -> str:
    repos = {
        f"r{index}": {"isPrivate": False, "pullRequests": {"totalCount": len(nodes), "nodes": nodes}}
        for index, nodes in enumerate(repo_nodes)
    }
    return json.dumps({"data": repos})


def _write_task_record(
    tasks: Path,
    task_id: str,
    *,
    recorded: str | None = None,
    repository: str = "new-owner/machinery",
    worktree_branch: str | None = None,
    publish_branch: str | None = None,
) -> None:
    tasks.mkdir(parents=True, exist_ok=True)
    body: dict[str, object] = {
        "schema_version": 2, "task_id": task_id if recorded is None else recorded, "status": "running",
        "repository": repository,
    }
    if worktree_branch is not None:
        body["worktree_branch"] = worktree_branch
    if publish_branch is not None:
        body["publish_branch"] = publish_branch
    (tasks / f"{task_id}.json").write_text(json.dumps(body), encoding="utf-8")


def _identifier_client(tmp_path: Path, monkeypatch, repos: str, tasks: dict):
    """Serve the three routes with task records outside the project batch_state default."""
    state_helpers.cache_invalidate()
    _three_repo_registry(monkeypatch)
    store = tmp_path / "dispatcher-store"
    ctx = fixture_context(tmp_path).with_roots(batch_state_dir=store)
    panel = FastAPI()
    panel.state.ctx = ctx
    panel.include_router(delegate_router.router, prefix="/api/delegate")
    panel.include_router(git_hygiene_router.router, prefix="/api/git")
    monkeypatch.setattr(
        git_hygiene_router.github_client, "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=repos, stderr=""),
    )
    snapshot = SimpleNamespace(read=lambda: (tasks, 0.0))
    monkeypatch.setattr(delegate_router, "active_snapshot", lambda _ctx: snapshot)
    monkeypatch.setattr(delegate_router, "recent_snapshot", lambda _ctx: snapshot)
    return TestClient(panel), store / "tasks"


def test_identifier_routes_withhold_untrusted_text(tmp_path, monkeypatch):
    """Defect class: identifier fields accept untrusted text and echo it on the public routes."""
    refused = (_DOTTED, _ADDRESS, _ARBITRARY, _UPPER, _UNDERSCORE, _OVER_LONG)
    nodes = [_open_pr(f"contributor/{value}", number) for number, value in enumerate(refused, start=1)]
    nodes.append(_open_pr(f"contributor/{_UNKNOWN}", 7))
    nodes.append(_open_pr(f"contributor/{_MISMATCH_NAME}", 8))
    attention = {"task_id": _DOTTED, "agent": "codex", "model": "gpt-6.1-sol", "status": "needs_finalize"}
    listed = [{"task_id": value, "agent": "codex", "model": "gpt-6.1-sol", "status": "running"} for value in refused]
    listed.append({"task_id": _UNKNOWN, "agent": "codex", "model": "gpt-6.1-sol", "status": "running"})
    payload = {"total": len(listed), "tasks": listed, "needs_attention": {"total": 1, "tasks": [attention]}}
    client, tasks = _identifier_client(tmp_path, monkeypatch, _graphql_repos(nodes, [], []), payload)
    _write_task_record(tasks, _MISMATCH_NAME, recorded=_MISMATCH_RECORDED)

    pulls = client.get("/api/git/pull-requests")
    assert pulls.status_code == 200
    rows = pulls.json()["repositories"][0]["pull_requests"]
    assert [row["task_reference"] for row in rows] == [None] * len(nodes)
    assert all("task_reference" in row for row in rows)
    body = pulls.text
    for value in (*refused, _UNKNOWN, _MISMATCH_NAME, _MISMATCH_RECORDED):
        assert value not in body

    client = TestClient(client.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    for route in ("/api/delegate/active", "/api/delegate/recent"):
        response = client.get(route)
        assert response.status_code == 200
        data = response.json()
        assert [row["task_id"] for row in data["tasks"]] == [*([None] * len(refused)), _UNKNOWN]
        assert data["needs_attention"]["tasks"][0]["task_id"] is None
        assert _DOTTED not in response.text
        assert _OVER_LONG not in response.text


def test_identifier_routes_keep_a_recorded_task_id(tmp_path, monkeypatch):
    """Defect class: a real dispatcher task id is dropped when untrusted text is withheld."""
    kept = (_KEPT, _KEPT_LONG, _KEPT_ARCHIVED)
    nodes = [_open_pr(f"cursor/{task_id}", number) for number, task_id in enumerate(kept, start=1)]
    private = [_open_pr(f"cursor/{_KEPT}", 9)]
    listed = [{"task_id": task_id, "agent": "codex", "model": "gpt-6.1-sol", "status": "running"} for task_id in kept]
    payload = {"total": len(listed), "tasks": listed}
    repos = {
        "r0": {"isPrivate": False, "pullRequests": {"totalCount": len(nodes), "nodes": nodes}},
        "r1": {"isPrivate": True, "pullRequests": {"totalCount": 1, "nodes": private}},
        "r2": {"isPrivate": False, "pullRequests": {"totalCount": 0, "nodes": []}},
    }
    client, tasks = _identifier_client(tmp_path, monkeypatch, json.dumps({"data": _canonical(repos)}), payload)
    _write_task_record(tasks, _KEPT, repository="New-Owner/MACHINERY", worktree_branch=f"cursor/{_KEPT}")  # slugs compare casefolded
    _write_task_record(tasks, _KEPT_LONG, worktree_branch=f"cursor/{_KEPT_LONG}")
    _write_task_record(tasks / "archive", _KEPT_ARCHIVED, worktree_branch=f"cursor/{_KEPT_ARCHIVED}")

    pulls = client.get("/api/git/pull-requests")
    assert pulls.status_code == 200
    public, hidden, empty = pulls.json()["repositories"]
    assert [row["task_reference"] for row in public["pull_requests"]] == list(kept)
    assert all("_head_branch" not in row for row in public["pull_requests"])
    assert hidden["pull_requests"][0]["task_reference"] is None
    assert empty["pull_requests"] == []
    assert "cursor/" not in pulls.text
    assert _KEPT not in json.dumps(hidden)
    # A record of another project's task never gives this project's PR its reference.
    _write_task_record(tasks, _KEPT, repository="old-owner/product.pages", worktree_branch=f"cursor/{_KEPT}")
    state_helpers.cache_invalidate()
    moved = client.get("/api/git/pull-requests").json()["repositories"][0]["pull_requests"]
    assert [row["task_reference"] for row in moved] == [None, _KEPT_LONG, _KEPT_ARCHIVED]
    _write_task_record(tasks, _KEPT, worktree_branch=f"cursor/{_KEPT}")
    state_helpers.cache_invalidate()
    # The route reads the context task store, not the empty project default.
    missed = git_hygiene_router.compute_pull_requests(tmp_path)
    assert missed["repositories"][0]["pull_requests"][0]["task_reference"] is None

    client = TestClient(client.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    active = client.get("/api/delegate/active")
    recent = client.get("/api/delegate/recent")
    assert active.status_code == recent.status_code == 200
    assert [row["task_id"] for row in active.json()["tasks"]] == list(kept)
    assert [row["task_id"] for row in recent.json()["tasks"]] == list(kept)
    # A second context with the same project root and a different task store
    # must not reuse the cached authorization.
    other = FastAPI()
    other.state.ctx = fixture_context(tmp_path).with_roots(batch_state_dir=tmp_path / "other-store")
    other.include_router(git_hygiene_router.router, prefix="/api/git")
    second = TestClient(other).get("/api/git/pull-requests")
    assert second.status_code == 200
    assert second.json()["repositories"][0]["pull_requests"][0]["task_reference"] is None
    assert _KEPT not in second.text


def test_pull_requests_and_live_workers_reject_kelvin_sign_slug_folding(tmp_path, monkeypatch):
    """Defect class: non-ASCII Kelvin-sign (U+212A) look-alike slugs fold into real repository slugs."""
    kelvin_slug = "learn-u\u212arainian/machinery"
    real_slug = "learn-ukrainian/machinery"
    tasks = tmp_path / "tasks"
    _write_task_record(tasks, _KEPT, repository=kelvin_slug)
    assert git_hygiene_router._recorded_task_reference(tasks, _KEPT, frozenset({real_slug})) is None
    # Non-ASCII whitespace (U+00A0) on repository must be rejected before trimming even when repository_id is ASCII.
    (tasks / f"{_KEPT}.json").write_text(json.dumps({
        "task_id": _KEPT, "repository_id": real_slug, "repository": f"{real_slug}\u00a0",
    }))
    assert git_hygiene_router._recorded_task_reference(tasks, _KEPT, frozenset({real_slug})) is None
    _write_task_record(tasks, _KEPT, repository="Learn-Ukrainian/Machinery")
    assert git_hygiene_router._recorded_task_reference(tasks, _KEPT, frozenset({real_slug})) == _KEPT

    # Live-worker attribution must not fold a Kelvin-sign claim into the real project; it stays unattributed.
    snapshot = SimpleNamespace(read=lambda: ({"live_by_repository": {kelvin_slug: 2, "Learn-Ukrainian/Machinery": 1}}, 0.0))
    monkeypatch.setattr(git_hygiene_router, "active_snapshot", lambda _ctx: snapshot)
    counts = git_hygiene_router._live_workers(fixture_context(tmp_path))
    assert counts is not None
    assert counts.get(real_slug) == 1
    assert counts.get(kelvin_slug) == 2

    catalog = {
        "machinery": FleetRepo(
            key="machinery", local_name="machinery", github=real_slug, role="public-tooling", default=False,
        ),
        "kelvin": FleetRepo(
            key="kelvin", local_name="kelvin", github=kelvin_slug, role="public-tooling", default=False,
        ),
    }
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    enriched = git_hygiene_router._with_live_workers(
        {"repositories": [{"key": "machinery"}, {"key": "kelvin"}]},
        counts,
    )
    assert [row["live_workers"] for row in enriched["repositories"]] == [1, 0]
    assert enriched["live_workers_unattributed"] == 2

    # A row whose alternate is a non-ASCII look-alike never resolves to an active slug, so compute_pull_requests
    # neither reads it nor folds the look-alike into its matching set: the project is unknown, with no PRs.
    _write_task_record(tasks, _KEPT, repository="learn-ukrainian/other")
    dual = {
        "machinery": FleetRepo(
            key="machinery",
            local_name="machinery",
            github=real_slug,
            alternate_github="learn-u\u212arainian/other",
            role="public-tooling",
            default=False,
        ),
    }
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: dual)
    _select_slugs(monkeypatch, dual)
    node = _open_pr(f"agy/{_KEPT}", 7)
    monkeypatch.setattr(
        git_hygiene_router.github_client,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"data": {"r0": {"isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [node]}}}}),
            stderr="",
        ),
    )
    computed = git_hygiene_router.compute_pull_requests(tmp_path, tasks_dir=tasks)
    (row,) = computed["repositories"]
    assert (row["status"], row["reason"], row["pull_requests"]) == ("unknown", "repository_resolution_failed", [])
    assert _KEPT not in json.dumps(computed)


def test_pull_requests_read_each_project_at_its_active_slug(monkeypatch, tmp_path: Path) -> None:
    """Defect class: reader acts on the baked slug after the selector flips to the alternate."""
    catalog = _three_repo_registry(monkeypatch)
    queries: list[str] = []
    node = _open_pr("codex/one", 1)
    repos = {f"r{i}": {"isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [node]}} for i in range(3)}

    def github_run(args, **_kwargs):
        queries.append(args[-1])
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": repos}))

    monkeypatch.setattr(git_hygiene_router.github_client, "run", github_run)
    _select_slugs(monkeypatch, catalog, {"infra-private": "alt-owner/Private-Infra"})
    flipped = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"]
    assert 'r2: repository(owner: "alt-owner", name: "Private-Infra")' in queries[-1]
    assert "other-owner" not in queries[-1]
    assert (flipped[2]["repository"], flipped[2]["status"]) == ("alt-owner/Private-Infra", "ok")
    # The baked slug stays the read while the selector keeps it active.
    _select_slugs(monkeypatch, catalog)
    baked = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"]
    assert 'r2: repository(owner: "other-owner", name: "private-infra")' in queries[-1]
    assert baked[2]["repository"] == "other-owner/private-infra"
    # Without a trusted selector the transferred row is unknown and not read; the others still are.
    monkeypatch.setattr(git_credentials, "load_selector", lambda **_kwargs: (_ for _ in ()).throw(
        git_credentials.SelectorError("fleet repository selector unavailable")))
    missing = git_hygiene_router.compute_pull_requests(tmp_path)["repositories"]
    assert "r2:" not in queries[-1] and "private-infra" not in queries[-1].casefold()
    assert [(row["status"], row["reason"]) for row in missing] == [
        ("ok", None), ("ok", None), ("unknown", "repository_resolution_failed")]
    # A whole failed read keeps that refusal: only the projects it queried take the read's reason.
    monkeypatch.setattr(git_hygiene_router.github_client, "run", lambda *_a, **_k: (_ for _ in ()).throw(
        subprocess.TimeoutExpired("gh", 1)))
    timed_out = git_hygiene_router.compute_pull_requests(tmp_path)
    assert timed_out["reason"] == "github_timeout"
    assert [row["reason"] for row in timed_out["repositories"]] == [
        "github_timeout", "github_timeout", "repository_resolution_failed"]


def test_pull_requests_periodic_refresher_renews_cache_before_freshness_bound(monkeypatch, tmp_path: Path) -> None:
    """Defect class: /api/git/pull-requests relies on startup-only warmup so an idle cache exceeds its 210s freshness bound before the next visit."""
    import asyncio

    import pytest

    from lu_machinery.api import main as api_main

    state_helpers.cache_invalidate()
    ctx = fixture_context(tmp_path)
    key = git_hygiene_router._pull_requests_cache_key(ctx)
    now = [1000.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now[0])
    # Simulate startup warmup stored at t=1002s (age 0 at t=1002s).
    now[0] = 1002.0
    state_helpers.cache_set(key, {"status": "ok", "repositories": []})

    sleeps: list[float] = []
    warmed: list[float] = []

    class _StopLoop(BaseException):
        pass

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds
        if len(sleeps) >= 3:
            raise _StopLoop

    def fake_warm(_ctx) -> None:
        warmed.append(now[0])
        state_helpers.cache_set(key, {"status": "ok", "repositories": []})

    real_sleep = asyncio.sleep
    real_warm = git_hygiene_router.warm_pull_requests
    monkeypatch.setattr(git_hygiene_router.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(git_hygiene_router, "warm_pull_requests", fake_warm)

    # First check at t=1010s (stored age 8s < 120s): sleeps remaining 112s, then triggers refresh at age 120s.
    now[0] = 1010.0
    with pytest.raises(_StopLoop):
        asyncio.run(git_hygiene_router.refresh_pull_requests_periodically(ctx))
    monkeypatch.setattr(git_hygiene_router.asyncio, "sleep", real_sleep)

    assert sleeps[0] == pytest.approx(git_hygiene_router.PULL_REQUESTS_TTL_S - 8.0)
    assert sleeps[1] == pytest.approx(git_hygiene_router.PULL_REQUESTS_TTL_S)
    assert len(warmed) >= 1
    assert warmed[0] - 1002.0 == pytest.approx(git_hygiene_router.PULL_REQUESTS_TTL_S)
    assert git_hygiene_router.PULL_REQUESTS_TTL_S < git_hygiene_router.PULL_REQUESTS_FRESHNESS_BOUND_S

    # Verify warm_pull_requests skips redundant refresh while cache is fresh and runs when expired.
    scheduled: list[bool] = []

    def capture_schedule(_key, _ttl, _compute, *, should_refresh=None):
        scheduled.append(True if should_refresh is None else bool(should_refresh()))

    monkeypatch.setattr(git_hygiene_router, "schedule_cache_refresh", capture_schedule)
    monkeypatch.setattr(git_hygiene_router, "warm_pull_requests", real_warm)
    state_helpers.cache_set(key, {"status": "ok", "repositories": []})
    git_hygiene_router.warm_pull_requests(ctx)
    now[0] += git_hygiene_router.PULL_REQUESTS_TTL_S
    git_hygiene_router.warm_pull_requests(ctx)
    assert scheduled == [False, True]

    # Verify Monitor lifespan starts and cancels the periodic PR refresher.
    started = asyncio.Event()
    cancelled = False

    async def fake_periodic(_ctx) -> None:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
            raise

    async def _idle(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(api_main, "assert_component_supported", lambda *_a, **_k: None)
    monkeypatch.setattr(api_main, "preload_all", lambda *_a, **_k: None)
    monkeypatch.setattr(api_main, "install_signal_logging", lambda: None)
    monkeypatch.setattr(api_main, "warm_panel_metrics", lambda _ctx: None)
    monkeypatch.setattr(api_main, "warm_pull_requests", lambda _ctx: None)
    monkeypatch.setattr(api_main, "seed_manifest_inventory", lambda *_a, **_k: None)
    monkeypatch.setattr(api_main.isa, "schedule_refresh", lambda **_k: None)
    monkeypatch.setattr(api_main, "schedule_state_scan_warmup", lambda *_a, **_k: None)
    monkeypatch.setattr(api_main, "refresh_panel_metrics_periodically", _idle)
    monkeypatch.setattr(api_main, "refresh_pull_requests_periodically", fake_periodic)
    monkeypatch.setattr(api_main, "refresh_orient_periodically", _idle)
    monkeypatch.setattr(api_main, "start_periodic_refresh", lambda: None)
    monkeypatch.setattr(api_main, "stop_periodic_refresh", lambda: None)

    async def exercise_lifespan() -> None:
        app = FastAPI()
        app.state.ctx = ctx
        app.state.product = SimpleNamespace(preload=(), preload_optional=(), warmup=())
        async with api_main._lifespan(app):
            await asyncio.wait_for(started.wait(), timeout=2.0)

    asyncio.run(exercise_lifespan())
    assert started.is_set()
    assert cancelled is True
    state_helpers.cache_invalidate()


def test_pr_attribution_requires_verified_same_repo_and_exact_branch_match(tmp_path: Path, monkeypatch) -> None:
    """Defect class: fork lookalike PRs, suffix-only branch collisions, or absent head-repo provenance claim dispatcher task attribution."""
    state_helpers.cache_invalidate()
    synth_pub = "synth-org/synth-pub"
    synth_priv = "synth-org/synth-priv"
    catalog = {
        "synth-pub": FleetRepo("synth-pub", synth_pub, "synth-pub", "public-synth", visibility="public"),
        "synth-priv": FleetRepo("synth-priv", synth_priv, "synth-priv", "private-synth", visibility="private"),
    }
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "_UNKNOWN_SINCE", {})

    store = tmp_path / "synth-store"
    tasks = store / "tasks"
    _write_task_record(tasks, "task-same", repository=synth_pub, worktree_branch="agy/task-same")
    _write_task_record(tasks, "task-pub", repository=synth_pub, worktree_branch="agy/other", publish_branch="codex/task-pub")
    _write_task_record(tasks, "task-nobranches", repository=synth_pub)

    nodes = [
        _open_pr("agy/task-same", 10, is_cross_repository=False),       # verified same-repo + exact worktree_branch
        _open_pr("codex/task-pub", 11, is_cross_repository=False),      # verified same-repo + exact publish_branch
        _open_pr("agy/task-same", 12, is_cross_repository=True),        # held-out fork lookalike with exact same branch name
        _open_pr("other/task-same", 13, is_cross_repository=False),     # same-repo suffix-only lookalike
        _open_pr("agy/task-same", 14, is_cross_repository=None),        # absent head-repo provenance
        _open_pr("agy/task-nobranches", 15, is_cross_repository=False), # absent branch provenance on task record
    ]
    priv_nodes = [_open_pr("agy/task-same", 16, is_cross_repository=False)]
    queries: list[str] = []

    def fake_run(args, **_kwargs):
        queries.append(args[-1])
        data = {
            "r0": {"nameWithOwner": synth_pub, "isPrivate": False, "pullRequests": {"totalCount": len(nodes), "nodes": nodes}},
            "r1": {"nameWithOwner": synth_priv, "isPrivate": True, "pullRequests": {"totalCount": 1, "nodes": priv_nodes}},
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": data}), stderr="")

    monkeypatch.setattr(git_hygiene_router.github_client, "run", fake_run)
    computed = git_hygiene_router.compute_pull_requests(tmp_path, tasks_dir=tasks)
    assert "isCrossRepository" in queries[0]
    pub_row, priv_row = computed["repositories"]
    assert pub_row["status"] == "ok" and priv_row["status"] == "ok"
    prs = {pr["number"]: pr for pr in pub_row["pull_requests"]}
    assert prs[10]["task_reference"] == "task-same" and prs[10]["_head_branch"] == "agy/task-same"
    assert prs[11]["task_reference"] == "task-pub" and prs[11]["_head_branch"] == "codex/task-pub"
    for rejected in (12, 13, 14, 15):
        assert prs[rejected]["task_reference"] is None, rejected
        assert "_head_branch" not in prs[rejected], rejected
        assert prs[rejected]["title"] == f"PR {rejected}"  # protected view still renders the PR row
    assert priv_row["pull_requests"][0]["task_reference"] is None
    assert "_head_branch" not in priv_row["pull_requests"][0]

    # Official HTTP route preserves protected view and strips internal _head_branch; redaction strips it too.
    ctx = fixture_context(tmp_path).with_roots(batch_state_dir=store)
    panel = FastAPI()
    panel.state.ctx = ctx
    panel.include_router(git_hygiene_router.router, prefix="/api/git")
    http_resp = TestClient(panel).get("/api/git/pull-requests")
    assert http_resp.status_code == 200
    http_prs = {pr["number"]: pr for pr in http_resp.json()["repositories"][0]["pull_requests"]}
    assert http_prs[10]["task_reference"] == "task-same" and "_head_branch" not in http_prs[10]
    assert http_prs[12]["task_reference"] is None and http_prs[14]["task_reference"] is None
    assert "agy/" not in http_resp.text and "codex/" not in http_resp.text

    redacted = git_hygiene_router.redact_unconfirmed(computed, frozenset())
    assert all(
        pr["task_reference"] is None and "_head_branch" not in pr and pr["number"] is None
        for pr in redacted["repositories"][0]["pull_requests"]
    )

    # Direct helper inputs with absent/false same-repo provenance fail closed.
    assert git_hygiene_router._recorded_task_reference(tasks, "task-same", frozenset({synth_pub}), branch="agy/task-same") is None
    assert git_hygiene_router._recorded_task_reference(tasks, "task-same", frozenset({synth_pub}), branch="agy/task-same", same_repository=False) is None
    assert git_hygiene_router._recorded_task_reference(tasks, "task-same", frozenset({synth_pub}), branch="agy/task-same", same_repository=True) == "task-same"

    # Non-bool isCrossRepository in GraphQL response is rejected as invalid response (fail closed).
    for bad in (None, "false", 0, 1):
        bad_node = {**_open_pr("agy/task-same", 10, is_cross_repository=False), "isCrossRepository": bad}
        monkeypatch.setattr(
            git_hygiene_router.github_client, "run",
            lambda *_a, _n=bad_node, **_k: SimpleNamespace(returncode=0, stdout=json.dumps({"data": {
                "r0": {"nameWithOwner": synth_pub, "isPrivate": False, "pullRequests": {"totalCount": 1, "nodes": [_n]}},
                "r1": {"nameWithOwner": synth_priv, "isPrivate": True, "pullRequests": {"totalCount": 0, "nodes": []}},
            }}), stderr=""),
        )
        res = git_hygiene_router.compute_pull_requests(tmp_path, tasks_dir=tasks)["repositories"][0]
        assert (res["status"], res["reason"], res["pull_requests"]) == ("unknown", "github_invalid_response", []), bad
    state_helpers.cache_invalidate()

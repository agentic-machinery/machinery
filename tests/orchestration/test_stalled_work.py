"""Stalled-work behavior with fixture task records, fake Git and fake GitHub."""

from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import tracemalloc
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.orchestration import stalled_work as mod
from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.review.record_cf_verdict import build_comment

NOW = datetime(2026, 10, 20, 18, tzinfo=UTC)
SLUG = "example/public"
MACHINERY = "example/machinery"
REPOS = {
    "public": FleetRepo("public", SLUG, "public", "public-monorepo", True),
    "machinery": FleetRepo("machinery", MACHINERY, "machinery", "public-machinery"),
}
BASE, LOCAL, REMOTE = "a" * 40, "b" * 40, "c" * 40


class KeptRecord(dict):
    """A loaded record that refuses a read of a field the scan dropped, where a plain dict would say absent."""

    def get(self, key, default=None):
        assert key in {*mod.RECORD_FIELDS, "auto_finalize", "review"}, f"the scan reads {key} but does not keep it"
        return super().get(key, default)


@pytest.fixture
def host(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    kept_fields = mod.kept_fields
    monkeypatch.setattr(mod, "kept_fields", lambda record: KeptRecord(kept_fields(record)))
    target = mod.stale.FetchTarget("fixture", "https://github.com/example/public.git")
    facts = mod.stale.RepoFacts(SLUG, tmp_path, target, {"main": BASE}, {})
    prs, comments, calls, closed = [], {}, [], []
    merged = {BASE}
    # Object ids the fixture checkout has not fetched; real Git refuses them as rev-list input.
    unfetched = set()
    # A replacement cat-file reply, to model malformed Git output.
    catfile_reply = []
    # Full refname -> object id that rev-parse names now; absent refs are missing.
    live_refs = {}

    def git(args, **kwargs):
        calls.append(args)
        # The scan's own evidence reads never let a partial clone fetch a missing object.
        assert args[0] == "--no-lazy-fetch", args
        args = args[1:]
        assert args[0] in {"rev-list", "rev-parse", "cat-file"}, args
        if args[0] == "cat-file":
            assert args[1] == "--batch-check=%(objectname)"
            output = "".join(
                f"{sha} missing\n" if sha in unfetched else f"{sha}\n" for sha in kwargs["stdin"].splitlines()
            )
            output = catfile_reply[0] if catfile_reply else output
        elif args[0] == "rev-parse" and args[-1] != "HEAD":
            # A live local ref read; a ref deleted since the inventory is absent (exit 1).
            if args[-1] not in live_refs:
                return subprocess.CompletedProcess(["git", *args], 1, "", "")
            output = live_refs[args[-1]] + "\n"
        elif args[0] == "rev-parse":
            output = LOCAL
        elif args[2] in unfetched or any(line[1:] in unfetched for line in kwargs["stdin"].splitlines()):
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: bad object")
        elif args[2] in merged:
            output = ""
        else:
            assert args[3] == "--stdin"
            if BASE not in unfetched:
                assert f"^{BASE}\n" in kwargs["stdin"]
            output = args[2]
        return subprocess.CompletedProcess(["git", *args], 0, output, "")

    def gh(args):
        if getattr(args, "verb", None) == "read-identity":
            return json.dumps({"login": "fleet"})
        if getattr(args, "verb", None) == "read-comments":
            return json.dumps([comments.get(args.fields["number"], [])])
        assert args[:3] == ["gh", "pr", "list"]
        return json.dumps(prs)

    monkeypatch.setattr(mod.stale, "collect_repo_facts", lambda *a: facts)
    monkeypatch.setattr(mod.stale, "fleet_fetch_target", lambda *a: target)
    monkeypatch.setattr(mod.stale, "_git", git)
    monkeypatch.setattr(mod, "closed_pull_pager", lambda slug: lambda _slug, page: closed if page == 1 else [])

    def record(task="one", **changes):
        data = {
            "task_id": task,
            "initiator": "codex-devops",
            "agent": "claude",
            "repository": SLUG,
            "status": "needs_finalize",
            "worktree_branch": "codex/fix",
            "worktree_path": str(tmp_path / "missing"),
            "finished_at": (NOW - timedelta(hours=3)).isoformat(),
            "worktree_base_sha": BASE,
            "final_branch_head_commit": LOCAL,
            "commits_ahead": 1,
        }
        data.update(changes)
        path = tasks / f"{task}.json"
        path.write_text(json.dumps(data))
        return path

    def scan():
        return mod.scan(
            tasks, {SLUG: tmp_path}, repos=REPOS, now=NOW,
            adapter_factory=lambda path: mod.GitHubAdapter(path, runner=gh),
        )

    return SimpleNamespace(**locals())


def pr(host, sha=REMOTE):
    host.prs.append({"number": 42, "headRefName": "codex/fix", "headRefOid": sha})
    return host.prs[-1]


def rejection(host, *, hours=3, sha=REMOTE, verdict="CHANGES_REQUESTED", login="fleet", mode="cross_family"):
    stamp = (NOW - timedelta(hours=hours)).isoformat(timespec="microseconds")
    body = build_comment(
        sha=sha,
        task_id=f"review-{hours}-{verdict}",
        started=stamp,
        verdict=verdict,
        model="claude-opus-5-5",
        family="anthropic",
        reply="VERDICT: " + verdict,
        review_mode=mode,
    )
    host.comments.setdefault(42, []).append(
        {
            "body": body,
            "user": {"login": login},
            "author_association": "OWNER",
            "created_at": stamp,
            "updated_at": stamp,
        }
    )


@pytest.mark.parametrize("status", ["needs_finalize", "failed", "timeout", "timed_out", "timed-out"])
def test_unpushed_commit_is_returned_to_dispatch_owner(host, status):
    path = host.record(status=status)
    before = path.read_bytes()
    host.facts.local_branches["codex/fix"] = LOCAL
    report = host.scan()
    assert report["errors"] == []
    assert report["rows"] == [
        {
            "task_id": "one",
            "lane": "codex-devops",
            "repository": SLUG,
            "kind": "unpushed",
            "commit": LOCAL,
            "pr": None,
            "since": "2026-10-20T15:00:00+00:00",
            "age_hours": 3.0,
        }
    ]
    assert path.read_bytes() == before
    archive = host.tasks / "archive"
    archive.mkdir()
    cold = archive / path.name
    cold.write_bytes(before)
    assert host.scan() == report  # A duplicate slot must not duplicate the task.
    path.unlink()
    assert host.scan() == report
    for days in (3, 13):
        record = json.loads(before)
        record["finished_at"] = (NOW - timedelta(days=days)).isoformat()
        cold.write_text(json.dumps(record))
        historical = host.scan()
        assert historical["errors"] == []
        assert historical["terminal_records"] == len(historical["rows"]) == 1
        assert historical["rows"][0]["age_hours"] == days * 24


def test_detached_worktree_commit_is_detected(host):
    tree = host.tmp_path / "tree"
    tree.mkdir()
    (tree / ".git").write_text("fixture")
    host.record(worktree_path=str(tree))
    assert host.scan()["rows"][0]["commit"] == LOCAL


def test_pushed_dispatch_without_pr_is_detected(host):
    host.record(status="done", worktree_disposition="removed", final_branch_head_commit=REMOTE)
    host.facts.remote_heads["codex/fix"] = REMOTE
    # The task has no local branch or worktree. The advertised main can move ahead of the checkout.
    host.unfetched.add(BASE)
    report = host.scan()
    assert report["rows"] == report["errors"] == []
    assert mod.journal_lines(report, mod._empty_journal(), NOW)[0] == []

    host.unfetched.remove(BASE)
    assert host.scan()["rows"][0]["kind"] == "no_open_pr"


def test_squash_merged_dispatch_is_not_stalled(host):
    host.record(status="done", final_branch_head_commit=REMOTE)
    host.facts.remote_heads["codex/fix"] = REMOTE
    host.closed.append(
        {
            "number": 41,
            "merged_at": NOW.isoformat(),
            "updated_at": NOW.isoformat(),
            "merge_commit_sha": BASE,
            "head": {"ref": "codex/fix", "sha": REMOTE, "repo": {"full_name": SLUG}},
        }
    )
    assert host.scan()["rows"] == []


def test_incomplete_merged_pr_evidence_is_unknown(host):
    host.record(status="done")
    host.facts.remote_heads["codex/fix"] = REMOTE

    def unavailable(*args):
        raise RuntimeError("unavailable")

    host.monkeypatch.setattr(mod, "closed_pull_pager", lambda slug: unavailable)
    assert host.scan()["errors"] == [f"{SLUG}: merged PR evidence incomplete"]


def test_closed_pull_pager_keeps_fields_and_pages_without_full_rest_bodies(monkeypatch):
    node = {"number": 41, "url": "https://example.test/41", "updatedAt": NOW.isoformat(),
            "mergedAt": NOW.isoformat(), "headRefName": "codex/fix", "headRefOid": REMOTE,
            "headRepository": {"nameWithOwner": SLUG}, "mergeCommit": {"oid": BASE}}
    calls = []

    class Client:
        def request(self, method, endpoint, *, payload, fresh):
            calls.append(payload)
            assert method == "POST" and endpoint == "graphql" and fresh
            assert "body" not in payload["query"]
            first = payload["variables"]["cursor"] is None
            return mod.github_client.Result({"data": {"repository": {"nameWithOwner": SLUG,
                "pullRequests": {"nodes": [node] * 100 if first else [node],
                                 "pageInfo": {"hasNextPage": first, "endCursor": "next" if first else "end"}}}}})

    monkeypatch.setattr(mod.github_client, "GitHubClient", Client)
    pager = mod.closed_pull_pager(SLUG)
    index = mod.stale.build_pull_index(SLUG, oldest_start=None, pager=pager, max_pages=3)
    assert index.error is None and index.covered_since is None and index.pages == 2
    assert REMOTE in index.merged_by_sha and BASE in index.merged_by_sha
    assert [call["variables"]["cursor"] for call in calls] == [None, "next"]


@pytest.mark.parametrize("case", ["pr", "merged", "young", "old", "abandoned", "abandon_receipt", "review"])
def test_exclusions(host, case):
    changes = {"status": "done", "final_branch_head_commit": REMOTE}
    host.facts.remote_heads["codex/fix"] = REMOTE
    if case == "pr":
        pr(host)
    elif case == "merged":
        host.merged.add(REMOTE)
    elif case in {"young", "old"}:
        changes["finished_at"] = (NOW - timedelta(hours=1 if case == "young" else 14 * 24)).isoformat()
    elif case == "abandoned":
        changes["status"] = "terminal_abandon"
    elif case == "abandon_receipt":
        changes["worktree_abandon"] = {"schema": "terminal-abandon.v1", "disposition": "ABANDON"}
    elif case == "review":
        changes["review"] = True
    path = host.record(**changes)
    assert host.scan()["rows"] == []
    archive = host.tasks / "archive"
    archive.mkdir()
    path.rename(archive / path.name)
    assert host.scan()["rows"] == []


def test_existing_remote_branch_can_still_hold_unpushed_local_work(host):
    host.record()
    host.facts.remote_heads["codex/fix"] = REMOTE
    host.facts.local_branches["codex/fix"] = LOCAL
    pr(host)
    assert host.scan()["rows"][0]["kind"] == "unpushed"


def test_renamed_local_branch_retains_recorded_work(host):
    host.record()
    host.facts.local_branches["codex/renamed"] = LOCAL
    assert host.scan()["rows"][0]["commit"] == LOCAL


UNFETCHED, QUEUED = "d" * 40, "e" * 40
SETTLED_REVIEW = {
    "status": "failed",
    "mode": "read-only",
    "pr": 42,
    "worktree_branch": None,
    "worktree_path": None,
    "final_branch_head_commit": None,
    "worktree_base_sha": None,
    "commits_ahead": None,
}


def test_a_cleared_task_with_a_removed_worktree_is_not_an_error(host):
    """Defect class: a settled, cleared task is reported as an error every tick.

    A failed review that never had a worktree and whose record names no
    repository has no work to deliver. A pushed task is still pushed while
    ls-remote also lists a head this checkout has not fetched yet, and an
    unpushed one is a row, not an error, beside an unfetched merge-queue head.
    """
    host.record("review-none", repository=None, repo=None, **SETTLED_REVIEW)
    host.record("review-empty", repository=None, repo="", **SETTLED_REVIEW)
    host.record(status="failed")
    host.facts.local_branches["codex/fix"] = LOCAL
    host.facts.remote_heads.update(
        {"codex/fix": REMOTE, "codex/elsewhere": UNFETCHED, f"gh-readonly-queue/main/pr-9-{BASE}": QUEUED}
    )
    host.merged.update({LOCAL, REMOTE})  # The pushed branch holds the local commit and has landed.
    host.unfetched.update({UNFETCHED, QUEUED})
    report = host.scan()
    assert report["errors"] == []
    assert report["rows"] == []
    assert report["unbound_terminal_records"] == {"task_repository_missing": 1, "task_repository_unregistered": 1}
    lines, journal = mod.journal_lines(report, mod._empty_journal(), NOW)
    assert mod.journal_lines(host.scan(), journal, NOW + timedelta(hours=2))[0] == []
    assert not any("error" in line for line in lines)
    del host.facts.remote_heads["codex/fix"], host.facts.remote_heads["codex/elsewhere"]
    host.merged.discard(LOCAL)
    report = host.scan()
    assert report["errors"] == []
    assert [(row["kind"], row["commit"]) for row in report["rows"]] == [("unpushed", LOCAL)]


def test_a_live_task_with_unreadable_git_evidence_is_still_an_error(host):
    """Defect class: the fix hides a real stall.

    A live, branch-holding or writable record without a repository and a malformed
    object listing stay scan errors. A local commit that an unfetched remote head
    might contain stays unresolved.
    """
    host.record("live", repository=None, repo=None, status="running", worktree_branch="codex/live", pr=7)
    host.record("branch", repository=None, repo=None, status="failed", worktree_branch="codex/other")
    host.record("writer", repository=None, repo=None, status="failed", worktree_branch=None, pr=8)
    host.record("reviewtree", repository=None, repo=None, **{**SETTLED_REVIEW, "worktree_path": str(host.tmp_path)})
    host.record(status="failed")
    host.facts.local_branches["codex/fix"] = LOCAL
    host.facts.remote_heads["codex/elsewhere"] = UNFETCHED
    host.unfetched.add(UNFETCHED)
    report = host.scan()
    assert report["errors"] == [
        "branch: task_repository_missing",
        "live: task_repository_missing",
        "reviewtree: task_repository_missing",
        "writer: task_repository_missing",
    ]
    assert report["needs_git_evidence"] == {"one": "missing_remote_object"}
    assert report["rows"] == []
    assert report["unbound_terminal_records"] == {}
    host.unfetched.clear()
    host.merged.add(LOCAL)
    for reply in (f"{BASE}\n{LOCAL}\n", f"{BASE}\n{UNFETCHED}\n\n", f"{BASE}\n{LOCAL} unknown\n", ""):
        host.catfile_reply[:] = [reply]
        assert host.scan()["errors"][-1] == "one: git evidence unavailable: cat-file", reply

    def failed_walk(args, **kwargs):
        if args[:2] == ["--no-lazy-fetch", "rev-list"]:
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: traversal failed")
        return host.git(args, **kwargs)

    host.catfile_reply.clear()
    host.monkeypatch.setattr(mod.stale, "_git", failed_walk)
    assert host.scan()["errors"][-1] == "one: git evidence unavailable: rev-list"


def test_missing_remote_object_does_not_block_independent_stall_routing(host):
    """Defect class: one task's missing remote Git object suppresses independently proven stalls."""
    host.record("uncertain", worktree_branch="codex/uncertain")
    host.record("proven", status="done", worktree_disposition="removed", final_branch_head_commit=REMOTE)
    host.facts.local_branches["codex/uncertain"] = LOCAL
    host.facts.remote_heads.update({"codex/uncertain": UNFETCHED, "codex/fix": REMOTE})
    host.unfetched.add(UNFETCHED)

    report = host.scan()
    plane = host.tmp_path / "fleet"
    host.monkeypatch.setattr(mod, "load_fleet_repos", lambda: {})
    host.monkeypatch.setattr(mod, "state_root", lambda: host.tmp_path)
    host.monkeypatch.setattr(mod, "scan", lambda *args, **kwargs: report)
    host.monkeypatch.setattr(mod, "AuthorityService", lambda *, root: AuthorityService(root=plane))
    routed = mod.run(argparse.Namespace(tasks_dir=host.tasks, route=True, cadence_seconds=1800), now=NOW)

    assert len(routed.get("messages", [])) == 2
    assert routed["errors"] == []
    assert routed["needs_git_evidence"] == {"uncertain": "missing_remote_object"}
    assert [(row["task_id"], row["kind"]) for row in routed["rows"]] == [("proven", "no_open_pr")]
    with AuthorityService(root=plane) as service:
        lane_id, summary_id = routed["messages"]
        assert [service.get_message(mid).recipient for mid in (lane_id, summary_id)] == ["codex-devops", "claude-cto"]
        for mid in (lane_id, summary_id):
            payload = json.loads(service.read_message_body(mid).split("\n", 1)[1])
            assert [(row["task_id"], row["kind"]) for row in payload] == [("proven", "no_open_pr")]


def test_settled_task_with_deleted_branch_has_no_stalled_error(host):
    """Defect class: a gone ref of a settled task reported as a stalled-work error."""
    host.record(status="failed")
    # The branch was deleted and its commit pruned after the local ref inventory.
    host.facts.local_branches["codex/fix"] = LOCAL
    host.unfetched.add(LOCAL)

    report = host.scan()
    assert report["terminal_records"] == 1
    assert report["rows"] == []
    assert report["errors"] == []
    lines, _ = mod.journal_lines(report, mod._empty_journal(), NOW)
    assert lines == []


@pytest.mark.parametrize(
    ("status", "disposition"),
    [("done", "removed"), ("running", None)],
    ids=["settled-removed", "live-missing"],
)
def test_missing_git_evidence_respects_task_settlement(host, capsys, status, disposition):
    """Defect class: a settled task's removed Git evidence reported as an error."""
    host.record(status=status, worktree_disposition=disposition)
    if disposition == "removed":
        # A later checkout at the old path is not evidence for the settled task.
        (host.tmp_path / "missing" / ".git").mkdir(parents=True)
    host.facts.remote_heads["codex/fix"] = REMOTE
    host.unfetched.add(REMOTE)
    host.monkeypatch.setattr(mod, "run", lambda *a, **k: host.scan())
    checked_at = NOW
    host.monkeypatch.setattr(
        mod, "datetime", SimpleNamespace(now=lambda tz: checked_at, fromisoformat=datetime.fromisoformat)
    )
    args = ["stalled", "--tasks-dir", str(host.tasks), "--state-file", str(host.tmp_path / "state.json")]
    tick_args = [*args, "--tick"]
    unknown_lines = ["<6>stalled-work: unknown: one: git evidence unavailable"]

    assert mod.main(tick_args) == 0
    assert capsys.readouterr().out.splitlines() == unknown_lines
    assert mod.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == report["rows"] == []
    assert report["unknown_tasks"] == ["one"]
    assert report["needs_git_evidence"] == {"one": "missing_remote_object"}

    checked_at += timedelta(hours=1)
    assert mod.main(tick_args) == 0
    assert capsys.readouterr().out == ""

    if status == "running":
        host.unfetched.clear()
        checked_at += timedelta(hours=1)
        assert mod.main(tick_args) == 0
        assert capsys.readouterr().out == ""
        host.unfetched.add(REMOTE)
        checked_at += timedelta(hours=1)
        assert mod.main(tick_args) == 0
        assert capsys.readouterr().out.splitlines() == unknown_lines


def test_settled_task_ref_naming_a_missing_object_is_a_broken_ref(host):
    """Defect class: a corrupt ref that still names a missing object silenced as a deleted branch.

    Every source of a local tip (the task branch, a renamed branch holding recorded work, and a
    surviving worktree's HEAD) is reported as broken, also when the missing object is a published
    remote head and no earlier task in the scan read it; an unreadable ref is an error.
    """
    host.record(status="failed")
    host.unfetched.add(LOCAL)
    tree = host.tmp_path / "tree"
    for source in ("branch", "published", "renamed", "worktree"):
        host.facts.local_branches.clear()
        host.facts.remote_heads.pop("codex/fix", None)
        host.live_refs.clear()
        if source == "published":
            host.facts.remote_heads["codex/fix"] = LOCAL
            host.facts.local_branches["codex/fix"] = LOCAL
            host.live_refs["refs/heads/codex/fix"] = LOCAL
        elif source == "worktree":
            tree.mkdir()
            (tree / ".git").write_text("fixture")
            host.record(status="failed", worktree_path=str(tree))
        else:
            name = "codex/fix" if source == "branch" else "codex/renamed"
            host.facts.local_branches[name] = LOCAL
            host.live_refs[f"refs/heads/{name}"] = LOCAL
        report = host.scan()
        assert report["errors"] == [], source
        assert [(row["kind"], row["commit"]) for row in report["rows"]] == [("broken_ref", LOCAL)], source

    def unreadable_ref(args, **kwargs):
        if args[1] == "rev-parse" and args[-1] != "HEAD":
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: unreadable ref")
        return host.git(args, **kwargs)

    host.record(status="failed")
    host.facts.local_branches["codex/fix"] = LOCAL
    host.monkeypatch.setattr(mod.stale, "_git", unreadable_ref)
    assert host.scan()["errors"] == ["one: git evidence unavailable: rev-parse"]


def test_rejection_of_current_head_without_live_task_is_detected(host):
    host.record(status="done")
    pr(host)
    rejection(host)
    report = host.scan()
    assert report["errors"] == []
    assert report["rows"][0]["kind"] == "changes_requested"
    assert report["rows"][0]["pr"] == 42
    assert report["rows"][0]["age_hours"] == 3


@pytest.mark.parametrize(
    "review_fields",
    [{"mode": "read-only"}, {"review_branch": "codex/fix"}, {"mode": "read-only", "review_branch": "codex/fix"}],
)
def test_rejection_owner_prefers_author_over_newer_review_task(host, review_fields):
    host.record(status="done", finished_at=(NOW - timedelta(hours=5)).isoformat())
    host.record(
        "review",
        status="done",
        initiator="claude-infra",
        worktree_branch="review/other",
        pr=42,
        finished_at=(NOW - timedelta(hours=4)).isoformat(),
        **review_fields,
    )
    pr(host)
    rejection(host)
    report = host.scan()
    assert report["errors"] == []
    assert len(report["rows"]) == 1
    row = report["rows"][0]
    assert (row["kind"], row["task_id"], row["lane"]) == ("changes_requested", "one", "codex-devops")
    assert row["age_hours"] == 3


@pytest.mark.parametrize(
    "case",
    [
        "new_head",
        "new_approval",
        "young",
        "live_branch",
        "live_pr",
        "live_review",
        "untrusted",
        "red_team",
        "recent_repair",
    ],
)
def test_rejection_exclusions_and_standing_same_head_rejection(host, case):
    host.record(status="done")
    p = pr(host)
    rejection(
        host,
        hours=1 if case == "young" else 3,
        login="stranger" if case == "untrusted" else "fleet",
        mode="red_team" if case == "red_team" else "cross_family",
    )
    if case == "new_head":
        p["headRefOid"] = LOCAL
    elif case == "new_approval":
        rejection(host, hours=1, verdict="APPROVED")
    elif case.startswith("live_"):
        host.record(
            "repair",
            status="running",
            finished_at=(NOW - timedelta(days=20)).isoformat(),
            **{"pr": 42, "worktree_branch": "other"}
            if case == "live_pr"
            else {"review_branch": "codex/fix", "worktree_branch": "other"}
            if case == "live_review"
            else {"worktree_branch": "codex/fix"},
        )
    elif case == "recent_repair":
        host.record("repair", status="failed", finished_at=(NOW - timedelta(minutes=5)).isoformat())
    rows = host.scan()["rows"]
    if case == "new_approval":
        assert len(rows) == 1
        assert (rows[0]["kind"], rows[0]["task_id"], rows[0]["lane"]) == (
            "changes_requested", "one", "codex-devops"
        )
        assert rows[0]["pr"] == 42
        assert rows[0]["age_hours"] == 3
    else:
        assert rows == []
    archive = host.tasks / "archive"
    archive.mkdir()
    for path in host.tasks.glob("*.json"):
        path.rename(archive / path.name)
    assert host.scan()["rows"] == rows


def test_unowned_pr_goes_to_cto(host):
    pr(host)
    rejection(host)
    row = host.scan()["rows"][0]
    assert (row["task_id"], row["lane"]) == ("unknown", "claude-cto")


@pytest.mark.parametrize(
    "initiator,lane",
    [
        ("codex-infra", "codex-infra"),
        ("claude-epics", "claude-epics"),
        ("grok-devops", "grok-devops"),
        ("claude-monitor", "muse-monitor"),
        ("codex-monitor", "muse-monitor"),
        ("grok-curriculum-upgrade", "grok-core"),
        ("unrecognized", "claude-cto"),
        ("codex", "claude-cto"),
        ("session-123", "claude-cto"),
        (None, "claude-cto"),
    ],
)
def test_dispatch_owner_uses_registry_and_retired_seat_succession(host, initiator, lane):
    host.record(initiator=initiator)
    host.facts.local_branches["codex/fix"] = LOCAL
    assert host.scan()["rows"][0]["lane"] == lane


def test_failed_fetch_is_unknown_and_cannot_route(host):
    host.record()
    host.facts.fetch_error = "unavailable"
    report = host.scan()
    assert report["rows"] == []
    assert report["errors"] == [f"{SLUG}: git repository evidence unavailable"]
    with pytest.raises(ValueError, match="incomplete"):
        mod.route(report, cycle=1, service=None)


def test_unknown_pr_verdict_routes_to_cto_without_blocking_other_work(host):
    host.record()
    host.facts.local_branches["codex/fix"] = LOCAL
    pr(host)
    rejection(host)
    host.comments[42][0]["updated_at"] = NOW.isoformat()
    report = host.scan()
    assert report["errors"] == []
    assert report["rows"][0] == {
        "task_id": "unknown",
        "lane": "claude-cto",
        "repository": SLUG,
        "kind": "verdict_unknown",
        "commit": REMOTE,
        "pr": 42,
        "since": None,
        "age_hours": None,
        "reason": "marker-edited",
    }
    assert report["rows"][1]["kind"] == "unpushed"
    with AuthorityService(root=host.tmp_path / "fleet") as service:
        first = mod.route(report, cycle=1, service=service)
        assert mod.route(host.scan(), cycle=1, service=service) == first
        messages = [service.get_message(mid) for mid in first]
        assert [m.recipient for m in messages] == ["claude-cto", "codex-devops", "claude-cto"]
        assert '"kind":"verdict_unknown"' in service.read_message_body(first[0])
        assert '"kind":"unpushed"' in service.read_message_body(first[1])


def test_keeper_post_step_failure_does_not_fail_the_keeper_unit():
    unit = Path(__file__).resolve().parents[2] / "packaging/systemd/learn-ukrainian-merge-queue-keeper.service"
    post = [line for line in unit.read_text().splitlines() if line.startswith("ExecStartPost=")]
    assert post == ["ExecStartPost=-@REPO_ROOT@/.venv/bin/python -m lu_machinery.orchestration.stalled_work stalled --tick"]


def test_malformed_record_is_visible(host):
    path = host.record("broken")
    archive = host.tasks / "archive"
    archive.mkdir()
    cold = archive / path.name
    cold.write_bytes(path.read_bytes())
    path.write_text("{")
    assert host.scan()["errors"] == ["task record broken.json: JSONDecodeError"]
    assert mod.load_records(host.tasks, NOW)[0] == []
    cold.write_text("{")
    path.unlink()
    assert host.scan()["errors"] == ["task record broken.json: JSONDecodeError"]


def test_empty_scan_sends_no_lane_request_or_cto_summary(host):
    primary = host.tmp_path / "public"
    machinery = host.tmp_path / "machinery"
    for checkout in (primary, machinery):
        (checkout / ".git").mkdir(parents=True)
    host.monkeypatch.setattr(mod, "load_fleet_repos", lambda: REPOS)
    host.monkeypatch.setattr(mod, "state_root", lambda: primary)
    host.monkeypatch.setattr(mod, "_fetch_remote_streams", list)
    gh_repos = []
    scan = mod.scan

    def gh(args):
        if isinstance(args, list) and args[:3] == ["gh", "pr", "list"]:
            gh_repos.append(args[args.index("--repo") + 1])
        return host.gh(args)

    def scan_fleet(*args, **kwargs):
        return scan(*args, **kwargs, adapter_factory=lambda path: mod.GitHubAdapter(path, runner=gh))

    host.monkeypatch.setattr(mod, "scan", scan_fleet)
    args = argparse.Namespace(tasks_dir=host.tasks, route=False)
    report = mod.run(args, now=NOW)
    assert gh_repos == [SLUG, MACHINERY]
    assert report["rows"] == []
    assert report["errors"] == []

    def enqueue(**kwargs):
        pytest.fail("empty scan must not enqueue any message")

    service = SimpleNamespace(publish_message=enqueue)
    assert mod.route(report, cycle=1, service=service) == []
    (machinery / ".git").rmdir()
    assert mod.run(args, now=NOW)["errors"] == []
    assert mod.route(report, cycle=2, service=service) == []


def test_a_scan_holds_a_small_part_of_each_record(host):
    """Defect class (#3198): whole records held for a scan outgrow the service's memory limit and it only swaps."""
    count, bulk = 200, 50_000
    for number in range(count):
        host.record(f"task-{number}", admission={"note": "x" * bulk}, review={"brief": "y" * bulk},
                    auto_finalize={"commit_sha": LOCAL, "log": "z" * bulk})
    tracemalloc.start()
    try:
        records, errors = mod.load_records(host.tasks, NOW)
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert len(records) == count and errors == []
    assert held / count < 10_000


def test_missing_checkout_is_an_error_only_for_a_repository_with_task_records(host):
    """Defect class: a catalogued repository without a checkout on this host is reported as
    missing_fleet_checkout even though no task record belongs to it (a false owned incident)."""
    host.monkeypatch.setattr(mod, "_fetch_remote_streams", list)

    def scan(checkouts):
        return mod.scan(
            host.tasks, checkouts, repos=REPOS, now=NOW,
            adapter_factory=lambda path: mod.GitHubAdapter(path, runner=host.gh),
        )

    # Only the public repository has a record; machinery has none and no checkout here.
    host.record(repository=SLUG)
    report = scan({SLUG: host.tmp_path, MACHINERY: None})
    assert f"{MACHINERY}: missing_fleet_checkout" not in report["errors"]

    # A settled record past the lookback is never scanned, checkout or not, so it needs no checkout.
    old = (NOW - timedelta(days=mod.MAX_AGE_DAYS + 1)).isoformat()
    host.record("old", repository=MACHINERY, finished_at=old, started_at=old, created_at=old)
    assert [c.task_id for c in mod.load_records(host.tasks, NOW)[0]] == ["one"]
    report = scan({SLUG: host.tmp_path, MACHINERY: None})
    assert f"{MACHINERY}: missing_fleet_checkout" not in report["errors"]
    (host.tasks / "old.json").unlink()

    # A record that belongs to machinery makes the missing checkout a real evidence gap.
    host.record("two", repository=MACHINERY)
    report = scan({SLUG: host.tmp_path, MACHINERY: None})
    assert f"{MACHINERY}: missing_fleet_checkout" in report["errors"]


def test_route_is_idempotent_per_lane_and_cycle_with_real_authority(host):
    host.record()
    host.facts.local_branches["codex/fix"] = LOCAL
    report = host.scan()
    second = copy.deepcopy(report["rows"][0])
    second.update(task_id="two", lane="claude-infra")
    report["rows"].append(second)
    with AuthorityService(root=host.tmp_path / "fleet") as service:
        first = mod.route(report, cycle=1, service=service)
        report["rows"].reverse()
        report["rows"][0]["age_hours"] += 0.1
        assert mod.route(report, cycle=1, service=service) == first
        again = mod.route(report, cycle=2, service=service)
        assert set(again).isdisjoint(first)
        messages = [service.get_message(mid) for mid in first]
        assert [message.recipient for message in messages] == ["claude-infra", "codex-devops", "claude-cto"]


def test_stalled_cycle_sends_mail_to_lane_and_cto(host, capsys):
    """Defect class: a stalled-work cycle enqueues a supervisory request to a recipient without a supervisory consumer."""
    from lu_machinery.fleet_comms.cli import EXIT_OK, main

    host.record()
    host.facts.local_branches["codex/fix"] = LOCAL
    report = host.scan()
    report["rows"].append({
        "kind": "held_turn_lease",
        "lane": "claude-cto",
        "stream_id": "epic:9999",
        "lease_digest": "f" * 64,
        "generation": 1,
        "task_id": "fixture-turn",
    })
    plane = host.tmp_path / "fleet"
    host.monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    with AuthorityService(root=plane) as service:
        lane_id, summary_id, alert_id = mod.route(report, cycle=42, service=service)

    for recipient, expected_ids in (
        ("codex-devops", {lane_id}),
        ("claude-cto", {summary_id, alert_id}),
    ):
        received = set()
        for _ in expected_ids:
            worker = ["--worker-id", recipient]
            assert main(["deliveries", "receive", "--recipient", recipient, *worker]) == EXIT_OK
            delivery = json.loads(capsys.readouterr().out)["delivery"]
            received.add(delivery["message_id"])
            assert delivery["kind"] == "request"
            assert main([
                "deliveries", "ack", delivery["delivery_id"], *worker,
                "--fence-token", str(delivery["fence_token"]),
            ]) == EXIT_OK
            assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"
        assert received == expected_ids


def test_tick_cadence_and_retry(host):
    args = argparse.Namespace(state_file=host.tmp_path / "state.json", route=False, cadence_seconds=1800)
    calls = []

    def run(args, *, now):
        calls.append(now)
        return {"rows": [], "errors": []}

    host.monkeypatch.setattr(mod, "run", run)
    assert mod.tick(args, now=NOW)["errors"] == []
    assert args.journal_lines == []
    assert mod.tick(args, now=NOW + timedelta(minutes=5))["skipped"] == "cadence"
    assert args.journal_lines == []
    args.route = True
    assert mod.tick(args, now=NOW + timedelta(minutes=5))["errors"] == []
    assert mod.tick(args, now=NOW + timedelta(minutes=30))["errors"] == []
    assert len(calls) == 3
    args.state_file.unlink()
    host.monkeypatch.setattr(mod, "run", lambda *a, **k: {"errors": ["unknown"]})
    assert mod.tick(args, now=NOW)["errors"] == ["unknown"]
    assert args.journal_lines == ["stalled-work: error: unknown"]
    saved = json.loads(args.state_file.read_text())
    assert "report" not in saved and "route" not in saved
    assert mod.tick(args, now=NOW + timedelta(minutes=1))["errors"] == ["unknown"]
    assert args.journal_lines == []
    assert mod.tick(args, now=NOW + timedelta(hours=1))["errors"] == ["unknown"]
    assert args.journal_lines == ["stalled-work: summary: 1 error(s): unknown"]
    host.monkeypatch.setattr(mod, "run", lambda *a, **k: {"errors": ["other"]})
    assert mod.tick(args, now=NOW + timedelta(hours=1, minutes=1))["errors"] == ["other"]
    assert args.journal_lines == ["stalled-work: error: other", "stalled-work: cleared: unknown"]


@pytest.mark.parametrize(
    ("failure", "reason", "has_turn_record"),
    [
        (TimeoutError("socket detail"), "timeout", True),
        (urllib.error.URLError(TimeoutError("socket detail")), "timeout", False),
        (ConnectionResetError("socket detail"), "connection_failure", False),
        (urllib.error.URLError(ConnectionRefusedError("socket detail")), "connection_failure", True),
    ],
)
def test_tick_reports_monitor_transport_failure_without_lease_routing(host, failure, reason, has_turn_record):
    """Defect class: a failed Monitor read loses its cause or silently skips orphaned lease checks."""
    if has_turn_record:
        host.record(mode="orchestrator", orchestrator={"stream": "epic:11151"}, worktree_branch=None)
    requests = []

    def offline(request, *, timeout):
        requests.append((request.get_method(), request.selector))
        raise failure

    def unexpected_routing(*, root):
        pytest.fail("a scan with unreadable lease state must not route")

    host.monkeypatch.setattr(urllib.request, "urlopen", offline)
    host.monkeypatch.setattr(mod, "load_fleet_repos", dict)
    host.monkeypatch.setattr(mod, "state_root", lambda: host.tmp_path)
    host.monkeypatch.setattr(mod, "AuthorityService", unexpected_routing)
    args = argparse.Namespace(
        tasks_dir=host.tasks, state_file=host.tmp_path / "cadence.json", route=True, cadence_seconds=1800
    )

    report = mod.tick(args, now=NOW)

    error = f"monitor: turn lease state unavailable ({reason})"
    assert report["errors"] == [error]
    assert args.journal_lines == [f"stalled-work: error: {error}"]
    assert report["rows"] == [] and "messages" not in report
    assert requests == [("GET", "/api/epics/v1")]


def test_untrusted_copy_cannot_delay_a_trusted_rejection(host):
    host.record(status="done")
    pr(host)
    rejection(host)
    spoof = copy.deepcopy(host.comments[42][0])
    spoof["user"]["login"] = "stranger"
    spoof["created_at"] = NOW.isoformat()
    spoof["updated_at"] = NOW.isoformat()
    host.comments[42].append(spoof)
    assert host.scan()["rows"][0]["age_hours"] == 3


def test_cli_report_only_and_tick_enable_flag(host, capsys):
    calls = []

    def run(args, *, now):
        calls.append(args.route)
        return {"errors": [], "rows": []}

    host.monkeypatch.setattr(mod, "run", run)
    host.monkeypatch.setenv("LU_STALLED_WORK_ROUTE_ENABLED", "1")
    assert mod.main(["stalled"]) == 0
    assert calls == [False]
    assert mod.main(["stalled", "--tick", "--state-file", str(host.tmp_path / "state")]) == 0
    assert calls == [False, True]
    assert '"errors": []' in capsys.readouterr().out


@pytest.mark.parametrize("state", [[], {"route": "1"}, {"report": -1}])
def test_invalid_checkpoint_does_not_run_scan(host, state):
    path = host.tmp_path / "cadence.json"
    path.write_text(json.dumps(state))
    args = argparse.Namespace(state_file=path, route=False, cadence_seconds=1800)
    with pytest.raises(ValueError, match="checkpoint malformed"):
        mod.tick(args, now=NOW)


@pytest.mark.parametrize(
    "options,env", [(["--cadence-minutes", "0"], {}), ([], {"LU_STALLED_WORK_ROUTE_ENABLED": "yes"})]
)
def test_invalid_config(host, options, env):
    for key, value in env.items():
        host.monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as exc:
        mod.main(["stalled", *options])
    assert exc.value.code == 2


def test_held_turn_lease_surfaces_one_cto_alert_and_refuses_ttl_takeover_advice(host, tmp_path):
    """Defect class (DRIVERS PR 3 item 5): a held dispatch-turn lease after a terminal or overdue turn
    goes unnoticed or spams claude-cto, or diagnose_handoff / recover_expired_driver advise TTL takeover."""
    from lu_machinery.session_streams.handoff import diagnose_handoff
    from lu_machinery.session_streams.model import LeaseHolder
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS, SessionStreamDatabase, SessionStreamStore
    from lu_machinery.session_supervisor import LaunchRole, SessionSupervisor, SupervisorError
    from lu_machinery.session_supervisor.remote import RemoteEpicClient, lease_digest
    from tests.epics_monitor_stub import epics_monitor_stub, public_lease

    terminal_nonce = "1" * 32
    overdue_nonce = "2" * 32
    healthy_nonce = "3" * 32
    released_nonce = "4" * 32

    host.record(
        "turn-terminal",
        status="done",
        mode="orchestrator",
        orchestrator={"stream": "epic:11151"},
        run_nonce=terminal_nonce,
        worktree_branch=None,
        finished_at=(NOW - timedelta(minutes=5)).isoformat(),
    )
    host.record(
        "turn-overdue",
        status="running",
        mode="orchestrator",
        orchestrator={"stream": "epic:11152"},
        run_nonce=overdue_nonce,
        worktree_branch=None,
        started_at=(NOW - timedelta(hours=3)).isoformat(),
        scope_runtime_max_s=3600,
        scope_stop_timeout_s=30,
        hard_timeout=3000,
    )
    host.record(
        "turn-healthy",
        status="running",
        mode="orchestrator",
        orchestrator={"stream": "epic:11153"},
        run_nonce=healthy_nonce,
        worktree_branch=None,
        started_at=(NOW - timedelta(minutes=10)).isoformat(),
        scope_runtime_max_s=7800,
        scope_stop_timeout_s=30,
        hard_timeout=7200,
    )

    def stream_row(stream_id, task_id, nonce, *, state="active", expires_delta=1800, gen=1, public=True):
        """One listing row; ``public=False`` gives the exact envelope a turn record keeps (TURN_LEASE_KEY)."""
        envelope = {
            "stream_id": stream_id,
            "session_id": f"turn-session-{nonce}",
            "lease_id": f"turn-lease-{nonce}",
            "generation": gen,
            "fencing_token": gen,
            "state": state,
            "session_state": "closed" if state == "released" else "open",
            "heartbeat_at": (NOW - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
            "expires_at": (NOW + timedelta(seconds=expires_delta)).isoformat().replace("+00:00", "Z"),
            "ttl_seconds": 3600,
            "version": 1,
            "age_seconds": 600,
            "holder": {
                "agent": "claude",
                "harness": TURN_HOLDER_HARNESS,
                "instance_id": nonce,
                "task_id": task_id,
                "process_id": 999999,
                "holder_kind": "process",
                "host_id": None,
            },
        }
        return {"stream_id": stream_id, "lease": public_lease(envelope) if public else envelope}

    streams = [
        stream_row("epic:11151", "turn-terminal", terminal_nonce, state="active", expires_delta=1800, gen=2),
        stream_row("epic:11152", "turn-overdue", overdue_nonce, state="expired", expires_delta=-120, gen=4),
        stream_row("epic:11153", "turn-healthy", healthy_nonce, state="active", expires_delta=3000, gen=1),
        stream_row("epic:11154", "turn-released", released_nonce, state="released", expires_delta=1800, gen=1),
    ]
    report = mod.scan(
        host.tasks,
        {SLUG: host.tmp_path},
        repos=REPOS,
        now=NOW,
        adapter_factory=lambda path: mod.GitHubAdapter(path, runner=host.gh),
        stream_fetcher=lambda: streams,
    )
    assert report["errors"] == []
    by_task = {row["task_id"]: row for row in report["rows"]}
    assert set(by_task) == {"turn-terminal", "turn-overdue"}
    assert by_task["turn-terminal"]["kind"] == "held_turn_lease"
    assert by_task["turn-terminal"]["lane"] == "claude-cto"
    assert by_task["turn-terminal"]["reason"] == "terminal_turn:done"
    assert by_task["turn-overdue"]["reason"] == "overdue_turn_lease_expired"
    assert by_task["turn-terminal"]["lease_digest"] == streams[0]["lease"]["lease_digest"]
    assert by_task["turn-terminal"]["run_nonce"] is None  # this record keeps no claimed envelope to prove it

    # machinery-infra#1659: the status names a lease only by its digest, so the turn record's own claimed envelope
    # (TURN_LEASE_KEY) decides whether a held lease is that record's run or a lease the record no longer owns.
    # (task, stream, the record's run nonce, the nonce of the run whose lease Monitor still holds)
    cases = (("turn-own", "epic:11156", "6" * 32, "6" * 32), ("turn-replaced", "epic:11155", "7" * 32, "5" * 32))
    for task_id, stream_id, record_nonce, _held in cases:
        claimed = stream_row(stream_id, task_id, record_nonce, public=False)["lease"]
        host.record(task_id, status="done", mode="orchestrator", orchestrator={"stream": stream_id},
                    run_nonce=record_nonce, worktree_branch=None, finished_at=(NOW - timedelta(minutes=5)).isoformat(),
                    turn_lease={"monitor": "http://127.0.0.1:8765", "lease": claimed})
    claimed_report = mod.scan(
        host.tasks,
        {SLUG: host.tmp_path},
        repos=REPOS,
        now=NOW,
        adapter_factory=lambda path: mod.GitHubAdapter(path, runner=host.gh),
        stream_fetcher=lambda: [stream_row(stream_id, task_id, held) for task_id, stream_id, _nonce, held in cases],
    )
    claimed_rows = {row["task_id"]: row for row in claimed_report["rows"] if row["kind"] == "held_turn_lease"}
    assert (claimed_rows["turn-own"]["reason"], claimed_rows["turn-own"]["run_nonce"]) == ("terminal_turn:done", "6" * 32)
    assert (claimed_rows["turn-replaced"]["reason"], claimed_rows["turn-replaced"]["run_nonce"]) == (
        "turn_record_superseded", None)
    # The alert's idempotency key is fixed per lease, so its body never carries the record-derived nonce:
    # a matching record that ages out (nonce gone) re-routes to the same message instead of a conflict.
    with AuthorityService(root=host.tmp_path / "fleet-aged") as service:
        first = mod.route(claimed_report, cycle=1, service=service)
        aged = copy.deepcopy(claimed_report)
        for row in aged["rows"]:
            row["run_nonce"] = None
        assert mod.route(aged, cycle=2, service=service) == first
    for task_id in ("turn-own", "turn-replaced"):
        (host.tasks / f"{task_id}.json").unlink()

    # Routing sends exactly one deduplicated alert per held turn lease to claude-cto across cycles,
    # even when the lease transitions from active to expired between scans (F5).
    streams_cycle2 = [
        stream_row("epic:11151", "turn-terminal", terminal_nonce, state="expired", expires_delta=-300, gen=2),
        stream_row("epic:11152", "turn-overdue", overdue_nonce, state="expired", expires_delta=-420, gen=4),
        stream_row("epic:11153", "turn-healthy", healthy_nonce, state="active", expires_delta=2700, gen=1),
        stream_row("epic:11154", "turn-released", released_nonce, state="released", expires_delta=1500, gen=1),
    ]
    report2 = mod.scan(
        host.tasks,
        {SLUG: host.tmp_path},
        repos=REPOS,
        now=NOW + timedelta(minutes=5),
        adapter_factory=lambda path: mod.GitHubAdapter(path, runner=host.gh),
        stream_fetcher=lambda: streams_cycle2,
    )
    with AuthorityService(root=host.tmp_path / "fleet") as service:
        cycle1 = mod.route(report, cycle=1, service=service)
        cycle2 = mod.route(report2, cycle=2, service=service)
        assert len(cycle1) == 2
        assert cycle2 == cycle1
        for mid in cycle1:
            msg = service.get_message(mid)
            assert msg.recipient == "claude-cto"
            body = service.read_message_body(mid)
            assert "exact fenced lease envelope" in body and "never unfenced session_supervisor release --force" in body

        # PR1299-F4 & PR1304-F4: verified held_turn_lease alerts still route even when an unrelated corrupt task
        # record or parseable v2 record with an unhashable status (status: []) produces a per-record scan error.
        (host.tasks / "truncated-unrelated.json").write_text("{", encoding="utf-8")
        (host.tasks / "malformed-status-unrelated.json").write_text(
            json.dumps({"schema_version": 2, "task_id": "malformed-status-unrelated", "status": []}),
            encoding="utf-8",
        )
        report_err = mod.scan(
            host.tasks,
            {SLUG: host.tmp_path},
            repos=REPOS,
            now=NOW + timedelta(minutes=10),
            adapter_factory=lambda path: mod.GitHubAdapter(path, runner=host.gh),
            stream_fetcher=lambda: streams_cycle2,
        )
        assert any("truncated-unrelated.json" in err for err in report_err["errors"]), report_err["errors"]
        assert any("malformed-status-unrelated.json" in err for err in report_err["errors"]), report_err["errors"]
        assert mod.route(report_err, cycle=3, service=service) == cycle1
        (host.tasks / "truncated-unrelated.json").unlink()
        (host.tasks / "malformed-status-unrelated.json").unlink()

        # PR1306-F3: an overflowing/malformed runtime budget on a running turn never crashes the scan or
        # suppresses held-lease alerts supported by Monitor lease evidence.
        bad_budget_path = host.tasks / "turn-overdue.json"
        orig_overdue = bad_budget_path.read_text(encoding="utf-8")
        try:
            bad_rec = json.loads(orig_overdue)
            bad_rec["scope_runtime_max_s"] = 10**400
            bad_budget_path.write_text(json.dumps(bad_rec), encoding="utf-8")
            report_overflow = mod.scan(
                host.tasks,
                {SLUG: host.tmp_path},
                repos=REPOS,
                now=NOW + timedelta(minutes=12),
                adapter_factory=lambda path: mod.GitHubAdapter(path, runner=host.gh),
                stream_fetcher=lambda: streams_cycle2,
            )
            assert any("turn-overdue: malformed turn runtime budget" in err for err in report_overflow["errors"]), report_overflow["errors"]
            assert {row["task_id"] for row in report_overflow["rows"]} == {"turn-terminal", "turn-overdue"}
            assert mod.route(report_overflow, cycle=4, service=service) == cycle1
        finally:
            bad_budget_path.write_text(orig_overdue, encoding="utf-8")

    # diagnose_handoff and SessionSupervisor.recover_expired_driver (local and remote) never advise TTL takeover.
    local_store = SessionStreamStore(SessionStreamDatabase(tmp_path / "local-streams.db"))
    holder = LeaseHolder("claude", TURN_HOLDER_HARNESS, terminal_nonce, process_id=999999, task_id="turn-terminal")
    claimed_at = datetime.now(UTC) - timedelta(seconds=120)
    local_store.claim_remote_session(
        stream_id="epic:11151",
        holder=holder,
        lineage_id="lin-1",
        ttl_seconds=60,
        session_id=f"turn-session-{terminal_nonce}",
        lease_id=f"turn-lease-{terminal_nonce}",
        now=claimed_at,
    )
    check_now = datetime.now(UTC)
    diag = diagnose_handoff(local_store, "epic:11151", now=check_now)
    assert diag.lease_expired is True
    assert diag.holder_harness == TURN_HOLDER_HARNESS
    assert diag.claimable_force_close is False
    assert diag.holder_process_alive is None
    assert "TTL" in diag.reason and "exact fenced lease envelope" in diag.reason

    candidate = LeaseHolder("codex", "codex-cli", "candidate-1", process_id=4242)
    local_sup = SessionSupervisor(local_store, repo_root=tmp_path)
    with pytest.raises(SupervisorError) as local_exc:
        local_sup.recover_expired_driver(role=LaunchRole.DRIVER, stream_id="epic:11151", holder=candidate)
    local_msg = str(local_exc.value)
    assert "exact fenced lease envelope" in local_msg
    assert "TTL takeover and local PID recovery refused" in local_msg

    monitor_store = SessionStreamStore(SessionStreamDatabase(tmp_path / "remote-streams.db"))
    claimed_lease, _ = monitor_store.claim_remote_session(
        stream_id="epic:11151",
        holder=holder,
        lineage_id="lin-1",
        ttl_seconds=60,
        session_id=f"turn-session-{terminal_nonce}",
        lease_id=f"turn-lease-{terminal_nonce}",
        now=claimed_at,
    )
    with epics_monitor_stub(monitor_store) as base:
        client = RemoteEpicClient(base=base)
        remote_sup = SessionSupervisor(None, remote=client, repo_root=tmp_path)
        with pytest.raises(SupervisorError) as remote_exc:
            remote_sup.recover_expired_driver(role=LaunchRole.DRIVER, stream_id="epic:11151", holder=candidate)
        remote_msg = str(remote_exc.value)
        assert "exact fenced lease envelope" in remote_msg
        assert "TTL takeover and local PID recovery refused" in remote_msg

        # PR1299-F5: fenced exact-envelope release closes the checked expired lease and rejects a stale envelope
        # once a successor holds a new generation (never closing the successor).
        from lu_machinery.session_supervisor.remote import RemoteLeaseLostError

        rel = client.release(claimed_lease)
        assert rel["outcome"] == "released" and rel["lease"]["lease_id"] == claimed_lease.lease_id
        successor = LeaseHolder("claude", TURN_HOLDER_HARNESS, overdue_nonce, process_id=999998, task_id="turn-next")
        monitor_store.claim_remote_session(
            stream_id="epic:11151",
            holder=successor,
            lineage_id="lin-2",
            ttl_seconds=3600,
            session_id=f"turn-session-{overdue_nonce}",
            lease_id=f"turn-lease-{overdue_nonce}",
        )
        with pytest.raises(RemoteLeaseLostError):
            client.release(claimed_lease)
        current, _state = monitor_store.lease_projection("epic:11151")
        assert current.lease_id == f"turn-lease-{overdue_nonce}"
        assert client.stream("epic:11151")["lease"]["lease_digest"] == lease_digest(current)


def test_stalled_work_backs_off_on_pool_exhausted_without_tight_get_user_loop(host):
    """Defect class (AC-03): stalled_work retries GET user in a tight loop across repos and ticks under pool_exhausted."""
    reset_at = int((NOW + timedelta(minutes=25)).timestamp())
    identity_calls: list[str] = []
    list_calls: list[str] = []

    def exhausted_gh(args):
        if getattr(args, "verb", None) == "read-identity":
            identity_calls.append("read-identity")
            raise mod.github_client.GitHubRateLimited(reset_at, "pool_exhausted")
        if isinstance(args, list) and args[:3] == ["gh", "pr", "list"]:
            repo = args[args.index("--repo") + 1]
            list_calls.append(repo)
            return json.dumps([])
        raise AssertionError(f"unexpected gh call: {args!r}")

    # Multi-repo scan: first repo hits pool_exhausted on GET user (read-identity); scan must stop
    # immediately and NOT retry GET user or list_open_prs on the second repo.
    stream_calls: list[int] = []
    report = mod.scan(
        host.tasks,
        {SLUG: host.tmp_path, MACHINERY: host.tmp_path},
        repos=REPOS,
        now=NOW,
        adapter_factory=lambda path: mod.GitHubAdapter(path, runner=exhausted_gh),
        stream_fetcher=lambda: stream_calls.append(1) or [],
    )
    assert identity_calls == ["read-identity"]
    assert list_calls == [SLUG]
    assert stream_calls == [1]  # Local Monitor lease check still runs during GitHub backoff.
    assert report["errors"] == [f"{SLUG}: GitHub rate limited (pool_exhausted)"]
    assert report["rate_limited"] == {
        "reason": "pool_exhausted",
        "reset_at": reset_at,
        "backoff_until": reset_at,
    }

    # Repeated tick() calls every 1-2 seconds before reset_at must skip cleanly without re-running GET user.
    run_calls: list[datetime] = []

    def run_once(args, *, now):
        run_calls.append(now)
        if int(now.timestamp()) < reset_at:
            return mod.scan(
                host.tasks,
                {SLUG: host.tmp_path, MACHINERY: host.tmp_path},
                repos=REPOS,
                now=now,
                adapter_factory=lambda path: mod.GitHubAdapter(path, runner=exhausted_gh),
            )
        return {"rows": [], "errors": []}

    identity_calls.clear()
    list_calls.clear()
    host.monkeypatch.setattr(mod, "run", run_once)
    monitor_streams: list[list[dict[str, object]]] = [[]]
    monitor_calls: list[int] = []
    host.monkeypatch.setattr(mod, "_fetch_remote_streams", lambda: monitor_calls.append(1) or list(monitor_streams[0]))
    state_file = host.tmp_path / "backoff-cadence.json"
    args = argparse.Namespace(tasks_dir=host.tasks, state_file=state_file, route=False, cadence_seconds=1800)

    first = mod.tick(args, now=NOW)
    assert first["rate_limited"]["backoff_until"] == reset_at
    assert identity_calls == ["read-identity"]
    assert args.journal_lines == [f"stalled-work: error: {SLUG}: GitHub rate limited (pool_exhausted)"]

    for offset_s in (1, 2, 5, 60):
        skipped = mod.tick(args, now=NOW + timedelta(seconds=offset_s))
        assert skipped == {"skipped": "github_rate_limited", "backoff_until": reset_at, "rows": [], "errors": []}
        assert args.journal_lines == []
    assert len(run_calls) == 1
    assert identity_calls == ["read-identity"]

    # F2 regression check: a dispatch-turn lease that becomes alertable mid-cooldown MUST still be detected and routed
    # to claude-cto with zero GitHub calls and without changing github_backoff_until.
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS

    lease_now = NOW + timedelta(minutes=5)
    host.record(
        "turn-mid-cooldown",
        status="done",
        mode="orchestrator",
        orchestrator={"stream": "epic:2986"},
        run_nonce="9" * 32,
        worktree_branch=None,
        finished_at=(lease_now - timedelta(minutes=3)).isoformat(),
    )
    monitor_streams[0] = [
        {
            "stream_id": "epic:2986",
            "lease": {
                "lease_digest": "e" * 64,
                "generation": 1,
                "state": "active",
                "heartbeat_at": (lease_now - timedelta(minutes=4)).isoformat().replace("+00:00", "Z"),
                "expires_at": (lease_now + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
                "holder": {"agent": "claude", "harness": TURN_HOLDER_HARNESS, "task_id": "turn-mid-cooldown"},
            },
        }
    ]
    plane = host.tmp_path / "fleet-cooldown"
    host.monkeypatch.setattr(mod, "AuthorityService", lambda *, root: AuthorityService(root=plane))
    route_args = argparse.Namespace(tasks_dir=host.tasks, state_file=state_file, route=True, cadence_seconds=1800)
    mid_tick = mod.tick(route_args, now=lease_now)
    assert mid_tick["skipped"] == "github_rate_limited"
    assert mid_tick["backoff_until"] == reset_at
    assert len(mid_tick["rows"]) == 1 and mid_tick["rows"][0]["kind"] == "held_turn_lease"
    assert mid_tick["rows"][0]["task_id"] == "turn-mid-cooldown"
    assert len(mid_tick.get("messages", [])) == 1
    assert len(run_calls) == 1  # Still ZERO GitHub retries during cooldown.
    assert identity_calls == ["read-identity"]
    assert json.loads(state_file.read_text())["github_backoff_until"] == reset_at

    # Once reset_at passes, tick() resumes cleanly, clears backoff, and checkpoints the cycle.
    resumed = mod.tick(args, now=NOW + timedelta(minutes=25))
    assert resumed == {"rows": [], "errors": []}
    assert len(run_calls) == 2
    saved = json.loads(state_file.read_text())
    assert "github_backoff_until" not in saved
    assert "report" in saved


def test_stalled_work_caches_identity_once_per_scan_and_bounds_missing_or_far_reset(host):
    """Defect class: stalled_work calls GET user per repo on healthy scans or wedges on implausible reset_at."""
    identity_calls = 0

    def healthy_gh(args):
        nonlocal identity_calls
        if getattr(args, "verb", None) == "read-identity":
            identity_calls += 1
            return json.dumps({"login": "fleet"})
        return json.dumps([])

    report = mod.scan(
        host.tasks,
        {SLUG: host.tmp_path, MACHINERY: host.tmp_path},
        repos=REPOS,
        now=NOW,
        adapter_factory=lambda path: mod.GitHubAdapter(path, runner=healthy_gh),
    )
    assert report["errors"] == []
    assert "rate_limited" not in report
    assert identity_calls == 1

    now_ts = int(NOW.timestamp())
    assert mod._rate_limit_backoff_until(None, now=NOW) == now_ts + mod.RATE_LIMIT_DEFAULT_BACKOFF_SECONDS
    assert mod._rate_limit_backoff_until(now_ts - 10, now=NOW) == now_ts + mod.RATE_LIMIT_DEFAULT_BACKOFF_SECONDS
    assert mod._rate_limit_backoff_until(now_ts + 999_999, now=NOW) == now_ts + mod.RATE_LIMIT_MAX_BACKOFF_SECONDS


def test_backoff_skips_unrelated_settled_reads_without_losing_held_turn_errors(host, monkeypatch):
    from lu_machinery.orchestration import task_record_store as store

    archive = host.tasks / "archive"
    archive.mkdir()
    for i in range(store._TASK_INDEX_MIN_FILES):
        for folder in (host.tasks, archive):
            path = folder / f"{folder.name}-{i}.json"
            path.write_text(json.dumps({"task_id": path.stem, "status": "done"}))
            os.utime(path, (1, 1))
    host.record("held", status="done").rename(archive / "held.json")
    host.record("broken", status="done").rename(archive / "broken.json")
    (host.tasks / "broken.json").write_text("{")
    host.record("old", status="done", finished_at=(NOW - timedelta(days=30)).isoformat())
    streams = [
        {"stream_id": task, "lease": {"state": "expired",
                                      "holder": {"harness": mod.TURN_HOLDER_HARNESS, "task_id": task}}}
        for task in ("held", "broken", "old", "missing")
    ]
    args = argparse.Namespace(tasks_dir=host.tasks, route=False)
    monkeypatch.setattr(mod, "_fetch_remote_streams", lambda: streams)
    list(store.iter_indexed_task_records(host.tasks, include_archive=True, strict=False))
    reads = []
    original = store._read_regular_with_stat

    def counted(path, *args, **kwargs):
        reads.append(path.stem)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(store, "_read_regular_with_stat", counted)
    report = mod._run_held_turn_leases_only(args, now=NOW)
    assert report["errors"] == ["task record broken.json: JSONDecodeError"]
    assert {row["task_id"]: row["reason"] for row in report["rows"]} == {
        "held": "terminal_turn:done",
        "broken": "missing_turn_record_expired",
        "old": "missing_turn_record_expired",
        "missing": "missing_turn_record_expired",
    }
    assert set(reads) == {"broken", "held", "old"}


def test_full_scan_skips_expired_records_but_sees_settlement_and_damaged_index(host, monkeypatch):
    from lu_machinery.orchestration import task_record_store as store

    archive = host.tasks / "archive"
    archive.mkdir()
    expired = (NOW - timedelta(days=14)).isoformat()
    for folder in (host.tasks, archive):
        for i in range(store._TASK_INDEX_MIN_FILES):
            path = folder / f"{folder.name}-{i}.json"
            path.write_text(json.dumps({"task_id": path.stem, "status": "done", "finished_at": expired}))
            os.utime(path, (1, 1))
    # A skipped hot task must still shadow a recent archived run of the same name.
    host.record("shadow").rename(archive / "shadow.json")
    os.utime(host.record("shadow", status="done", finished_at=expired), (1, 1))
    host.record("working", status="running", finished_at=expired)
    host.facts.local_branches["codex/fix"] = LOCAL
    assert host.scan()["rows"] == []

    reads = []
    original = store._read_regular_with_stat

    def counted(path, *args, **kwargs):
        reads.append(path.stem)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(store, "_read_regular_with_stat", counted)
    host.record("working", status="needs_finalize")
    os.utime(host.record("tasks-0", status="failed"), (1, 1))
    report = host.scan()
    assert [(row["task_id"], row["kind"]) for row in report["rows"]] == [
        ("tasks-0", "unpushed"), ("working", "unpushed"),
    ]
    assert "tasks-1" not in reads and "archive-1" not in reads
    for archived in (False, True):
        store._task_index_path(host.tasks, is_archive=archived).write_bytes(b"broken")
    reads.clear()
    assert host.scan() == report
    assert {"tasks-1", "archive-1"} <= set(reads)

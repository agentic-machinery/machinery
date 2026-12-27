"""Merge rescue of a write task whose remote branch was deleted after its pull request merged (machinery #118)."""

import json
import os
import subprocess
from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.common import github_client
from lu_machinery.dispatcher import git, ownership, worker
from lu_machinery.orchestration import pr_ownership
from tests.test_fleet_repos import transferred_catalog


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize(("error", "marker"), [
    ("claude_advisor_executor_unverified", None), ("agy_model_identity_unverified", False),
    ("review_gate_error", False), ("structured_output_invalid", False),
])
def test_merged_delivery_never_waives_dispatcher_integrity_refusals(monkeypatch, error, marker):
    """Defect class: merged PR evidence erased dispatcher identity, receipt and schema refusals as if
    they were provider-terminal errors. Neither an absent nor a false provider-origin marker permits rescue.
    """
    record = dict(mode="workspace-write", status="failed", error=error, owned_paths=[],
                  commits_ahead=1, push_state="pushed", worktree_dirty_on_exit=False)
    if marker is not None:
        record["provider_terminal_failure"] = marker
    monkeypatch.setattr(git, "merged_delivery", Mock(return_value={
        "repo": "org/repo", "number": 7, "merge_sha": "a" * 40, "paths": ["docs/owned.md"],
    }))
    worker._enforce_delivery(record)
    assert (record["status"], record["error"]) == ("failed", error)
    assert "delivery_pr" not in record
    assert "provider_terminal_error" not in record


def test_landing_only_task_gets_credit_for_pr_accepted_before_transfer(tmp_path, monkeypatch):
    """A historical acceptance must discover a merged PR when the worker pushed no commits."""
    moved = transferred_catalog(monkeypatch, github="old-org/old-repo", alternate="new-org/new-repo")
    active_repo, number = "new-org/new-repo", 42
    start, pr_head, merge = "a" * 40, "b" * 40, "c" * 40
    state = tmp_path / "ownership.json"
    state.write_text(json.dumps({
        "schema": 1, "episodes": {}, "handoffs": {},
        "history": [{"event": "accepted", "pr": f"{moved.github}#{number}", "successor": "landing-task"}],
    }))
    monkeypatch.setattr(pr_ownership, "state_path", lambda: state)
    record = dict(
        task_id="landing-task", agent="codex", mode="workspace-write", status="done", owned_paths=[],
        worktree_remote_url=f"https://github.com/{active_repo}.git", worktree_base_ref="origin/main",
        worktree_branch="codex/landing-task", worktree_base_sha=start, head_sha=start,
        started_at="2026-11-25T14:00:00+00:00", commits_ahead=0, worktree_dirty_on_exit=False,
        push_state="unpushed",
    )

    def gh(*args):
        if args[0] == "api" and args[-1].startswith(f"repos/{active_repo}/pulls?"):
            return "[[]]"
        assert args[:5] == ("pr", "view", str(number), "--repo", active_repo)
        return json.dumps({
            "state": "MERGED", "baseRefName": "main", "mergedAt": "2026-11-25T15:00:00Z",
            "headRefOid": pr_head, "headRefName": "pre-existing-branch", "mergeCommit": {"oid": merge},
            "isCrossRepository": False,
        })

    @contextmanager
    def ownership_git(_record, *, head):
        assert head == pr_head
        yield Mock(return_value=start)

    monkeypatch.setattr(git, "_gh", gh)
    monkeypatch.setattr(git, "ownership_git", ownership_git)
    monkeypatch.setattr(ownership, "delivered_paths", Mock(return_value=[]))
    worker._enforce_delivery(record)

    assert record["status"] == "done"
    assert (record["delivery_pr"], record["delivery_merge_sha"]) == (f"{active_repo}#{number}", merge)
    assert "merged_delivery_lookup" not in record


def test_dispatch_on_existing_pr_head_lands_unchanged_as_delivered(tmp_path, monkeypatch):
    """Defect class: dispatch on an existing PR head that lands it unchanged settles no_deliverable.

    A ``--branch`` takeover checks out that pull request's head (``publish_branch``) and can
    merge it without a new commit. The commits are not this task's: a predecessor's
    ``X-Agent`` trailer, or none at all when a bot authored the head. ``commits_ahead`` is 0,
    and the task never accepts the PR through ``pr_ownership``. Settlement must still name
    that merged PR as the deliverable. A zero-commit head on any other branch stays
    uncredited: commit association is not how this candidate is found.
    """
    from urllib.parse import parse_qs

    repo, number = "org/repo", 13701
    publish, task_branch = "release/existing", "claude/land-unchanged"
    start = pr_head = "c" * 40
    merge, parent = "e" * 40, "d" * 40
    monkeypatch.setattr(pr_ownership, "state_path", lambda: tmp_path / "ownership.json")
    record = dict(
        task_id="land-unchanged", agent="claude", mode="workspace-write", status="done", error=None,
        owned_paths=["pyproject.toml"], worktree_remote_url=f"https://github.com/{repo}.git",
        worktree_base_ref="origin/main", worktree_branch=task_branch, publish_branch=publish,
        worktree_base_sha=start, worktree_start_sha=start, head_sha=pr_head,
        started_at="2026-12-05T04:55:46+00:00", commits_ahead=0, worktree_dirty_on_exit=False,
        push_state="unpushed", push_state_reason="remote_branch_missing",
    )

    def gh(*args):
        if args[0] == "api" and "pulls?" in args[-1]:
            assert "--slurp" in args, args
            head = parse_qs(args[-1].partition("?")[2]).get("head", [""])[0]
            if head != f"org:{publish}":
                return "[[]]"
            return json.dumps([[{
                "number": number, "state": "closed", "merged_at": "2026-12-05T05:14:41Z",
                "head": {"ref": publish, "sha": pr_head, "repo": {"full_name": repo}},
                "base": {"repo": {"full_name": repo}},
            }]])
        if args[:2] == ("pr", "view"):
            return json.dumps({
                "state": "MERGED", "baseRefName": "main", "mergedAt": "2026-12-05T05:14:41Z",
                "headRefOid": pr_head, "headRefName": publish, "mergeCommit": {"oid": merge},
                "isCrossRepository": False,
            })
        if args[0] == "api" and "/commits?" in args[-1]:
            # A bot-authored head has no X-Agent line. A predecessor trailer is the same refusal:
            # this task's trailer is absent, which is why main settles no_deliverable.
            return json.dumps([[{"commit": {"message": "deps: bump minimatch from 11.0.9 to 11.0.10\n"}}]])
        raise AssertionError(args)

    def run(command, *args, **_kwargs):
        if command == "fetch":
            return ""
        if command == "rev-parse" and args[:1] == ("--is-shallow-repository",):
            return "false"
        if command == "rev-parse":
            return parent
        if command == "rev-list":
            return ""  # start is the PR head: this task added no commit
        if command == "version":
            return "git version 2.47.0"
        if command == "log":
            return ""
        raise AssertionError((command, args))

    @contextmanager
    def ownership_git(_record, *, head):
        assert head == pr_head
        yield run

    monkeypatch.setattr(git, "_gh", gh)
    monkeypatch.setattr(git, "ownership_git", ownership_git)
    worker._enforce_delivery(record)

    assert (record["status"], record["error"]) == ("done", None)
    assert (record["delivery_pr"], record["delivery_merge_sha"]) == (f"{repo}#{number}", merge)
    assert "merged_delivery_lookup" not in record
    assert "no_deliverable_reason" not in record


@pytest.mark.parametrize(("task", "number", "head", "merge", "status", "verification_error"), [
    ("cto-1949-canary-opus", 336, "18ebfefd3431ffe6938d572439ab54c490bce033",
     "20eee9cf52219bb9d0a2ddaab3bb59fa7a29f100", "done", ValueError("remote delivery tip does not match snapshot")),
    ("cto-1949-pcon-sonnet", 335, "242494b0b835b2f308c12fc9c25679f0b4619416",
     "05ab87d270a5a2c5b98251b2f96541db718de9d0", "done", subprocess.CalledProcessError(128, ["git", "fetch"])),
    ("cto-c69c-allowsync-carbon", 338, "d077d37e7b46620c546f7ada793e12e9aa72ff8c",
     "1e6c84e7d4fcb8680483f14ccae1dddac76b6094", "failed", subprocess.CalledProcessError(128, ["git", "fetch"])),
], ids=["336-replacement-tip-mismatch", "335-deleted-replacement-branch", "338-provider-error-after-merge"])
def test_merged_task_survives_missing_branch_search_and_provider_error(
        tmp_path, monkeypatch, task, number, head, merge, status, verification_error):
    """Merged workers settled as failures when a replacement branch was absent from the record and indexed
    SHA search found nothing, or when a provider reported an error after merge. Direct commit association,
    the merged PR and its task trailer prove delivery without either branch or search visibility.
    Historical records retain no lookup trace; absent search models the failed discovery, not its hidden cause.
    """
    agent = "agy" if number == 338 else "claude"
    provider_error = "agy: terminal result unsuccessful (ERROR): unclassified error" if status == "failed" else None
    record = {
        "task_id": task, "agent": agent, "mode": "workspace-write", "status": status, "error": provider_error,
        "owned_paths": ["docs/owned.md"], "worktree_remote_url": "https://github.com/org/repo.git",
        "worktree_base_ref": "origin/main", "worktree_branch": f"{agent}/{task}",
        "started_at": "2026-11-11T15:00:00+00:00", "worktree_base_sha": "c" * 40, "head_sha": head, "commits_ahead": 1,
        "push_state": "unpushed", "worktree_dirty_on_exit": False,
        "provider_terminal_failure": status == "failed",
    }

    def gh(args, **_):
        words = args[1:]
        if words[0] == "api" and "/pulls?" in words[-1]:
            assert "--slurp" in words and "pulls?state=closed" not in words[-1], words
            out = "[[]]"  # Neither the recorded branch nor indexed SHA search discovers the replacement PR.
        elif words[:2] == ["pr", "view"]:
            out = json.dumps({"state": "MERGED", "baseRefName": "main", "mergedAt": "2026-11-11T18:55:00Z",
                              "headRefOid": head, "headRefName": record["worktree_branch"],
                              "mergeCommit": {"oid": merge}, "isCrossRepository": False})
        elif words[0] == "api" and f"commits/{head}/pulls" in words[-1]:
            assert "--slurp" in words, words
            out = json.dumps([[{"number": number, "head": {"sha": head, "repo": {"full_name": "org/repo"}},
                                "base": {"repo": {"full_name": "org/repo"}}}]])
        elif words[0] == "api" and "/commits?" in words[-1]:
            assert "--slurp" in words, words
            out = json.dumps([[{"commit": {"message": f"deliver\n\nX-Agent: {agent}/{task}\n"}}]])
        else:
            raise AssertionError(words)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    @contextmanager
    def ownership_git(walked, head=None):
        if head is None:
            raise verification_error  # the branch walk fails; the merged PR's head is still served by id
        assert head == walked["head_sha"]
        yield Mock(return_value=merge)

    monkeypatch.setattr(github_client, "run", gh)
    monkeypatch.setattr(pr_ownership, "state_path", lambda: tmp_path / "ownership.json")
    monkeypatch.setattr(git, "ownership_git", ownership_git)
    monkeypatch.setattr(ownership, "delivered_paths", Mock(return_value=["docs/owned.md"]))
    worker._enforce_delivery(record)
    assert (record["status"], record["error"], record.get("delivery_pr")) == ("done", None, f"org/repo#{number}")
    assert record["delivery_merge_sha"] == merge
    if provider_error:
        assert record["provider_terminal_status"] == "failed"
        assert record["provider_terminal_error"] == provider_error


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("provider_status", ["done", "failed"])
@pytest.mark.parametrize(("case", "tree"), [
    ("merged", "clean"), ("open", "clean"), ("merged-other-head", "clean"),
    ("outside", "clean"), ("rename-outside", "clean"), ("wrong-base", "clean"), ("before-start", "clean"),
    ("merged", "untracked"), ("merged", "tracked"), ("merged", "staged"), ("merged", "late-commit"),
    ("foreign-trailer", "clean"), ("accepted-foreign-trailer", "clean"), ("accepted-reset", "clean"),
    ("foreign-repository", "clean"),
    ("missing-merge", "clean"),
    ("history-outside", "clean"),
    ("commit-unavailable", "clean"),
    ("release-trailer", "clean"),
    ("takeover-inherited-outside", "clean"),
    ("pr-head-advanced", "clean"),
    ("unpublished-snapshot", "clean"),
])
def test_merged_pr_proves_delivery_after_branch_and_pull_ref_are_gone(
        tmp_path, monkeypatch, case, tree, replacement, provider_status):
    """Defect class: a squash-merged task whose branch closeout deleted, and whose refs/pull/N/head the remote
    no longer advertises, or whose tree held only untracked scratch, settled no_deliverable. An open PR, a
    merged PR whose head is not the task's head, a tracked or staged change left in the tree, or one committed
    after the exit snapshot still refuses. An unchanged accepted takeover can reset to the squash merge
    without making the PR's legitimately empty ownership range a refusal."""
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    # GitHub still serves a merged pull request's commits by id after its branch is deleted.
    _git(remote, "config", "uploadpack.allowAnySHA1InWant", "true")
    _git(tmp_path, "clone", str(remote), str(work))
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
        _git(work, "config", key, value)
    _git(work, "commit", "--allow-empty", "-m", "base")
    if case == "rename-outside":
        (work / "outside.md").write_text("existing contents\n")
        _git(work, "add", "outside.md")
        _git(work, "commit", "-m", "add original path")
    base = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "main")
    _git(work, "switch", "-c", "claude/rescue-probe")
    branch = "claude/rescue-probe-v3" if replacement else "claude/rescue-probe"
    if replacement:
        _git(work, "push", "origin", "claude/rescue-probe")
        _git(work, "switch", "-c", branch)
    if case == "takeover-inherited-outside":
        (work / "outside.md").write_text("predecessor contents\n")
        _git(work, "add", "outside.md")
        _git(work, "commit", "-m", "predecessor")
        base = _git(work, "rev-parse", "HEAD")
    (work / "docs").mkdir()
    if case == "rename-outside":
        _git(work, "mv", "outside.md", "docs/owned.md")
    else:
        (work / "docs" / "owned.md").write_text("delivered\n")
        _git(work, "add", "docs/owned.md")
    if case == "outside":
        (work / "outside.md").write_text("outside scope\n")
        _git(work, "add", "outside.md")
    trailer = "claude/claude-opus-5-5" if case == "release-trailer" else "claude/rescue-probe"
    _git(work, "commit", "-m", "deliver", "--trailer", f"X-Agent: {trailer}")
    if case == "history-outside":
        # The ownership walk sees every commit; the final PR diff omits this reverted change.
        (work / "outside.md").write_text("outside scope\n")
        _git(work, "add", "outside.md")
        _git(work, "commit", "-m", "outside", "--trailer", "X-Agent: claude/rescue-probe")
        _git(work, "rm", "outside.md")
        _git(work, "commit", "-m", "revert outside", "--trailer", "X-Agent: claude/rescue-probe")
    head = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", branch)
    pr_head = head
    if case == "pr-head-advanced":
        _git(work, "switch", "main")
        (work / "upstream.md").write_text("upstream\n")
        _git(work, "add", "upstream.md")
        _git(work, "commit", "-m", "advance base")
        _git(work, "switch", branch)
        _git(work, "merge", "--no-edit", "main")
        pr_head = _git(work, "rev-parse", "HEAD")
        _git(work, "push", "origin", branch)
    # The queue squash-merges the work as a new commit on main, then closeout deletes the task branch.
    _git(work, "switch", "main")
    _git(work, "merge", "--squash", branch)
    _git(work, "commit", "-m", "deliver (#7)")
    _git(work, "push", "origin", "main", f":{branch}")
    # The task worktree stays on its branch, with the canonical origin recorded at dispatch.
    _git(work, "switch", branch)
    if case == "pr-head-advanced":
        _git(work, "reset", "--hard", head)
    if case == "unpublished-snapshot":
        _git(work, "commit", "--allow-empty", "-m", "unpublished work")
    _git(work, "remote", "set-url", "origin", "https://github.com/org/repo.git")

    @contextmanager
    def private_remote(task_id, url, tip=None):
        namespace = tmp_path / f"ns-{task_id}-{len(list(tmp_path.glob('ns-*')))}"
        namespace.mkdir()
        run = partial(git._verification_git, namespace, git_dir=namespace)
        run("init", "--bare", "--template=")
        run("config", "remote.origin.url", str(remote))
        yield run, namespace

    pr = {"state": "OPEN" if case == "open" else "MERGED", "baseRefName": "other" if case == "wrong-base" else "main",
          "mergedAt": "2026-11-08T12:00:00Z" if case == "before-start" else "2026-11-08T12:50:00Z",
          "headRefOid": "b" * 40 if case == "merged-other-head" else pr_head,
          "headRefName": "other/task" if case == "foreign-trailer" else branch,
          "mergeCommit": None if case == "missing-merge" else {"oid": _git(work, "rev-parse", "main")},
          "isCrossRepository": case == "foreign-repository"}

    real_run = github_client.run
    association_requests = []

    def transport(method, endpoint, headers, body, timeout):
        association_requests.append(endpoint)
        return github_client.Response(422, {}, b'{"message":"No commit found"}')

    client = github_client.GitHubClient(cache_dir=tmp_path / "github-cache", transport=transport,
                                        env={"GH_HOST": "github.com"})

    def gh(args, **kwargs):
        words = args[1:]
        if words[0] == "api" and "/pulls?" in words[-1]:
            assert "--slurp" in words and "pulls?state=closed" not in words[-1], words
            out = "[[]]" if replacement else json.dumps([[{
                "number": 7,
                "state": "open" if pr["state"] == "OPEN" else "closed",
                "merged_at": None if pr["state"] == "OPEN" else pr["mergedAt"],
                "head": {"ref": branch, "sha": pr["headRefOid"],
                         "repo": {"full_name": "other/repo" if pr["isCrossRepository"] else "org/repo"}},
                "base": {"repo": {"full_name": "org/repo"}},
            }]])
        elif words[:2] == ["pr", "view"]:
            out = json.dumps(pr)
        elif words[0] == "api" and words[-1].endswith("/pulls"):
            assert "--slurp" in words, words
            if case in {"merged-other-head", "unpublished-snapshot"}:
                return SimpleNamespace(returncode=0, stdout="[[]]", stderr="")
            if case == "commit-unavailable":
                return real_run(args, client=client, runner=Mock(side_effect=AssertionError("native fallthrough")),
                                **kwargs)
            out = json.dumps([[{"number": 7, "head": {"sha": pr["headRefOid"], "repo": {"full_name": "org/repo"}},
                                "base": {"repo": {"full_name": "org/repo"}}}]])
        elif words[0] == "api" and "/commits?" in words[-1]:
            assert "--slurp" in words, words
            out = json.dumps([[{"commit": {
                "message": "deliver\n\nX-Agent: " + ("claude/foreign" if "foreign-trailer" in case else trailer),
            }}]])
        else:
            raise AssertionError(words)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(git, "_private_remote_git", private_remote)
    monkeypatch.setattr(github_client, "run", gh)
    monkeypatch.setattr(pr_ownership, "state_path", lambda: tmp_path / "ownership.json")
    if case in {"accepted-foreign-trailer", "accepted-reset"}:
        # A takeover accepted the PR; its commits carry only the predecessor's trailer.
        (tmp_path / "ownership.json").write_text(json.dumps({
            "schema": 1, "last_tick": None, "episodes": {}, "handoffs": {}, "outbox": [],
            "history": [{"event": "accepted", "pr": "org/repo#7", "successor": "rescue-probe"}]}))
    # The ownership walk fetches the deleted branch, as the recorded failures did; the merged head is fetched by id.
    if not replacement:
        walk = git.ownership_git

        def ownership_git(walked, head=None):
            if head is None:
                raise subprocess.CalledProcessError(128, ["git", "fetch"])
            return walk(walked, head=head)

        monkeypatch.setattr(git, "ownership_git", ownership_git)
    assert not _git(remote, "for-each-ref", "refs/pull", f"refs/heads/{branch}")
    if replacement:
        assert _git(remote, "rev-parse", "refs/heads/claude/rescue-probe") != head
    if tree == "untracked":
        (work / ".pytest_breadcrumbs").mkdir()
        (work / ".pytest_breadcrumbs" / "breadcrumb_master.txt").write_text("scratch\n")
    elif tree in {"tracked", "staged", "late-commit"}:
        (work / "docs" / "owned.md").write_text("further work\n")
        if tree == "staged":
            _git(work, "add", "docs/owned.md")
    record = {
        "task_id": "rescue-probe", "agent": "claude", "mode": "workspace-write", "status": provider_status,
        "error": "provider failed" if provider_status == "failed" else None,
        "provider_terminal_failure": provider_status == "failed",
        "owned_paths": ["docs/owned.md"], "worktree_remote_url": "https://github.com/org/repo.git",
        "worktree_base_ref": "origin/main", "worktree_branch": "claude/rescue-probe", "publish_branch": None,
        "started_at": "2026-11-08T12:30:00+00:00", "worktree_base_sha": base, "worktree_path": str(work),
    }
    if case == "accepted-reset":
        record["worktree_start_sha"] = head
        _git(work, "reset", "--hard", "main")
    record.update(git.snapshot_delivery(SimpleNamespace(worktree=work, mode="workspace-write"), record))
    assert (record["head_sha"], record["commits_ahead"], record["worktree_dirty_on_exit"]) == (
        _git(work, "rev-parse", "HEAD"), {"history-outside": 3, "unpublished-snapshot": 2}.get(case, 1),
        tree != "clean")
    if case in {"pr-head-advanced", "unpublished-snapshot"}:
        monkeypatch.setattr(git, "_canonical_publication", Mock(return_value=(None, False)))
    if tree == "late-commit":
        # A surviving descendant commits after the exit snapshot: the gate reads the snapshot, not the tree.
        _git(work, "commit", "-am", "further work")
    worker._enforce_delivery(record)
    if case == "commit-unavailable":
        # Aggregation inspects association candidates even after an exact-branch match.
        assert association_requests == [f"repos/org/repo/commits/{head}/pulls"]
    if (case in {"merged", "accepted-foreign-trailer", "accepted-reset", "takeover-inherited-outside", "pr-head-advanced"}
            or (case in {"commit-unavailable", "release-trailer"} and not replacement)
            ) and tree in {"clean", "untracked"}:
        assert (record["status"], record["error"], record["delivery_pr"]) == ("done", None, "org/repo#7")
    elif case in {"outside", "rename-outside", "history-outside"}:
        assert (record["status"], record["error"]) == ("no_deliverable", "outside_owned_paths: outside.md")
    else:
        reason = "work_not_pushed_or_unknown" if tree == "clean" else "worktree_dirty_or_unknown"
        expected = (("failed", "provider failed") if provider_status == "failed" else
                    ("no_deliverable", reason))
        assert (record["status"], record["error"]) == expected
        assert "delivery_pr" not in record
        if tree == "clean":
            # Exact-branch candidates reach history verification. Replacement candidates
            # with another head are filtered by association before any fetch.
            assert record["merged_delivery_lookup"] == (
                "error:VerificationFetchError" if case == "merged-other-head" and not replacement else "no_match")


def test_stacked_pr_merged_to_default_branch_after_base_ref_deleted(tmp_path, monkeypatch):
    """Defect class: a stacked worker settled no_deliverable after its pull request merged.

    The recorded base was a parent branch (``origin/claude/stacked-base``) while GitHub merged
    the pull request into the default branch and both refs were then deleted. Lookup stayed
    ``no_match`` because the base names differed, and the rescue walk fetched the deleted
    base ref. The default branch also moved on its own, so a depth-limited fetch of the
    squash commit left its parent as a shallow boundary and ``merge-base`` failed. The task
    resets onto a later main commit after the squash, so the recorded ahead count includes
    upstream history. The shape
    is the cto-9069-handoffreq2-opus and cto-9069-packet5-opus records: commits ahead, a
    clean tree, ``push_state`` unpushed, ``remote_branch_missing``.
    """
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    parent, branch = "claude/stacked-base", "claude/rescue-stacked"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    _git(remote, "config", "uploadpack.allowAnySHA1InWant", "true")
    _git(tmp_path, "clone", str(remote), str(work))
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
        _git(work, "config", key, value)
    # Older than the ownership walk's one-day shallow window, so the rescue fetch stays shallow
    # until it has the squash commit. A depth limit then hides the shared ancestor.
    old = {**os.environ, "GIT_AUTHOR_DATE": "2026-10-01T00:00:00+00:00",
           "GIT_COMMITTER_DATE": "2026-10-01T00:00:00+00:00"}
    subprocess.run(["git", "-C", str(work), "commit", "--allow-empty", "-m", "root"], check=True, env=old)
    _git(work, "push", "origin", "main")
    _git(work, "switch", "-c", parent)
    (work / "parent.md").write_text("parent\n")
    _git(work, "add", "parent.md")
    _git(work, "commit", "-m", "parent")
    start = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", parent)
    _git(work, "switch", "main")
    (work / "main.md").write_text("advanced\n")
    _git(work, "add", "main.md")
    _git(work, "commit", "-m", "main moved")
    _git(work, "push", "origin", "main")
    _git(work, "switch", parent)
    _git(work, "switch", "-c", branch)
    (work / "docs").mkdir()
    (work / "docs" / "owned.md").write_text("delivered\n")
    _git(work, "add", "docs/owned.md")
    _git(work, "commit", "-m", "deliver", "--trailer", "X-Agent: claude/rescue-stacked")
    head = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", branch)
    _git(work, "switch", "main")
    _git(work, "merge", "--squash", branch)
    _git(work, "commit", "-m", "deliver (#1250)")
    merge = _git(work, "rev-parse", "HEAD")
    (work / "main.md").write_text("advanced after squash\n")
    _git(work, "add", "main.md")
    _git(work, "commit", "-m", "main moved after delivery")
    _git(work, "push", "origin", "main", f":{parent}", f":{branch}")
    _git(work, "switch", branch)
    _git(work, "reset", "--hard", "main")
    snapshot = _git(work, "rev-parse", "HEAD")
    commits_ahead = int(_git(work, "rev-list", "--count", f"{start}..HEAD"))
    _git(work, "remote", "set-url", "origin", "https://github.com/org/repo.git")
    assert not _git(remote, "for-each-ref", f"refs/heads/{parent}", f"refs/heads/{branch}")
    assert _git(remote, "rev-parse", "refs/heads/main") == snapshot
    assert snapshot != merge and commits_ahead > 1

    @contextmanager
    def private_remote(task_id, url, tip=None):
        namespace = tmp_path / f"ns-{task_id}-{len(list(tmp_path.glob('ns-*')))}"
        namespace.mkdir()
        run = partial(git._verification_git, namespace, git_dir=namespace)
        run("init", "--bare", "--template=")
        run("config", "remote.origin.url", str(remote))
        yield run, namespace

    def gh(args, **_kwargs):
        words = args[1:]
        if words[0] == "api" and "/pulls?" in words[-1]:
            assert "--slurp" in words and "pulls?state=closed" not in words[-1], words
            out = json.dumps([[{
                "number": 1250, "state": "closed", "merged_at": "2026-11-16T08:18:10Z",
                "head": {"ref": branch, "sha": head, "repo": {"full_name": "org/repo"}},
                "base": {"repo": {"full_name": "org/repo"}},
            }]])
        elif words[:2] == ["pr", "view"]:
            out = json.dumps({"state": "MERGED", "baseRefName": "main", "mergedAt": "2026-11-16T08:18:10Z",
                              "headRefOid": head, "headRefName": branch,
                              "mergeCommit": {"oid": merge}, "isCrossRepository": False})
        elif words[0] == "api" and words[-1].endswith("/pulls"):
            assert "--slurp" in words, words
            out = "[[]]"
        elif words[0] == "api" and "/commits?" in words[-1]:
            assert "--slurp" in words, words
            out = json.dumps([[{"commit": {"message": "deliver\n\nX-Agent: claude/rescue-stacked\n"}}]])
        else:
            raise AssertionError(words)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(git, "_private_remote_git", private_remote)
    monkeypatch.setattr(github_client, "run", gh)
    monkeypatch.setattr(pr_ownership, "state_path", lambda: tmp_path / "ownership.json")
    record = {
        "task_id": "rescue-stacked", "agent": "claude", "mode": "workspace-write", "status": "done",
        "error": None, "owned_paths": ["docs/owned.md"],
        "worktree_remote_url": "https://github.com/org/repo.git",
        "worktree_base_ref": f"origin/{parent}", "worktree_branch": branch, "publish_branch": None,
        "started_at": "2026-11-16T07:55:45+00:00", "worktree_base_sha": start, "worktree_start_sha": start,
        "worktree_path": str(work), "head_sha": snapshot, "remote_head_sha": None, "commits_ahead": commits_ahead,
        "push_state": "unpushed", "push_state_reason": "remote_branch_missing",
        "worktree_dirty_on_exit": False, "worktree_untracked_only_on_exit": False,
    }
    worker._enforce_delivery(record)
    assert (record["status"], record["error"], record.get("delivery_pr")) == ("done", None, "org/repo#1250")
    assert record["delivery_merge_sha"] == merge
    assert "merged_delivery_lookup" not in record


def test_settlement_reads_use_filtered_conditional_rest_without_closed_pr_pagination(tmp_path, monkeypatch):
    """Defect class: settlement paginated all closed PRs and hit native gh fallthrough on branch and commit reads.

    Approved by claude-cto (D-SETTLE-FRESH, message_f4fb3df7f3034eb3b55e29d9049bb59c).
    """
    from urllib.parse import urlencode

    real_run = github_client.run
    requests: list[str] = []
    branch = "agy/fix+a#b%20c"
    head_sha = "a" * 40
    expected_pulls = "repos/org/repo/pulls?" + urlencode({"head": f"org:{branch}", "state": "all", "per_page": 100})
    expected_commits = "repos/org/repo/pulls/42/commits?per_page=100"

    def transport(method, endpoint, headers, body, timeout):
        assert method == "GET"
        requests.append(endpoint)
        if endpoint == expected_pulls:
            payload = [
                # Merged exact-branch same-repo PR: included by _delivery_prs, ignored by _refresh_at_settlement.
                {"number": 42, "state": "closed", "merged_at": "2026-11-23T09:00:00Z",
                 "head": {"ref": branch, "sha": "b" * 40, "repo": {"full_name": "org/repo"}},
                 "base": {"repo": {"full_name": "org/repo"}}},
                # Open exact-branch same-repo PR at current head: picked by _refresh_at_settlement, skipped by _delivery_prs.
                {"number": 43, "state": "open", "merged_at": None,
                 "head": {"ref": branch, "sha": head_sha, "repo": {"full_name": "org/repo"}},
                 "base": {"repo": {"full_name": "org/repo"}}},
                # Cross-repo PR and prefix-split branch must be ignored by both.
                {"number": 44, "state": "closed", "merged_at": "2026-11-23T09:00:00Z",
                 "head": {"ref": branch, "sha": head_sha, "repo": {"full_name": "fork/repo"}},
                 "base": {"repo": {"full_name": "org/repo"}}},
                {"number": 45, "state": "closed", "merged_at": "2026-11-23T09:00:00Z",
                 "head": {"ref": branch + "-split", "sha": head_sha, "repo": {"full_name": "org/repo"}},
                 "base": {"repo": {"full_name": "org/repo"}}},
            ]
            return github_client.Response(200, {"ETag": '"pulls-v1"'}, json.dumps(payload).encode())
        if endpoint == expected_commits:
            payload = [{"commit": {"message": "deliver\n\nX-Agent: agy/t1\n"}}]
            return github_client.Response(200, {"ETag": '"commits-v1"'}, json.dumps(payload).encode())
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    client = github_client.GitHubClient(cache_dir=tmp_path / "gh-cache", transport=transport,
                                        env={"GH_HOST": "github.com"})
    native_forbidden = Mock(side_effect=AssertionError("native gh fallthrough"))
    monkeypatch.setattr(github_client, "run", lambda args, **kw: real_run(
        args, client=client, runner=native_forbidden, **kw))
    monkeypatch.setattr(pr_ownership, "state_path", lambda: tmp_path / "ownership.json")

    record = {
        "task_id": "t1", "worktree_branch": branch, "publish_branch": None,
        "worktree_remote_url": "https://github.com/org/repo.git", "worktree_base_ref": "origin/main",
        "started_at": "2026-11-23T08:00:00+00:00",
    }
    assert git._delivery_prs(record, "org/repo") == [42]
    assert git._commit_messages("org/repo", 42) == ["deliver\n\nX-Agent: agy/t1\n"]

    recorded_pr: list[int | None] = []
    monkeypatch.setattr(git, "resolve_repo", lambda _key=None: (tmp_path, {"worktree_registry": "reg.json"}))
    monkeypatch.setattr(git, "registry_path", lambda _repo, _info: tmp_path / "reg.json")
    monkeypatch.setattr(git, "refresh_worktree", lambda _reg, _tree, pr: (recorded_pr.append(pr), True)[1])
    assert git._refresh_at_settlement(record, tmp_path / "tree", head_sha) == "refreshed"
    assert recorded_pr == [43]
    assert requests == [expected_pulls, expected_commits, expected_pulls]
    assert not any("state=closed" in endpoint for endpoint in requests)


def test_settlement_reads_reuse_etag_304_and_honour_landing_reserve(tmp_path, monkeypatch):
    """Defect class: unchanged settlement reads burn REST quota instead of 304 and ignore the landing reserve.

    Approved by claude-cto (D-SETTLE-FRESH, message_f4fb3df7f3034eb3b55e29d9049bb59c).
    """
    import time

    from lu_machinery.common import github_usage

    real_run = github_client.run
    cache_dir = tmp_path / "gh-cache"
    now = int(time.time())
    calls: list[tuple[str, str | None]] = []
    remaining = [4500]

    def transport(method, endpoint, headers, body, timeout):
        assert method == "GET"
        inm = headers.get("If-None-Match")
        calls.append((endpoint, inm))
        rate_headers = {
            "X-RateLimit-Resource": "core",
            "X-RateLimit-Remaining": str(remaining[0]),
            "X-RateLimit-Reset": str(now + 1800),
        }
        if endpoint.startswith("repos/org/repo/pulls?"):
            if inm == '"branch-v1"':
                return github_client.Response(304, {**rate_headers, "ETag": '"branch-v1"'}, b"")
            body_bytes = json.dumps([
                {"number": 9, "state": "closed", "merged_at": "2026-11-23T09:00:00Z",
                 "head": {"ref": "agy/t2", "sha": "a" * 40, "repo": {"full_name": "org/repo"}},
                 "base": {"repo": {"full_name": "org/repo"}}},
            ]).encode()
            return github_client.Response(200, {**rate_headers, "ETag": '"branch-v1"'}, body_bytes)
        if endpoint == "repos/org/repo/pulls/9/commits?per_page=100":
            if inm == '"commits-v1"':
                return github_client.Response(304, {**rate_headers, "ETag": '"commits-v1"'}, b"")
            body_bytes = json.dumps([{"commit": {"message": "ok\n\nX-Agent: agy/t2\n"}}]).encode()
            return github_client.Response(200, {**rate_headers, "ETag": '"commits-v1"'}, body_bytes)
        raise AssertionError(endpoint)

    client = github_client.GitHubClient(cache_dir=cache_dir, transport=transport, env={"GH_HOST": "github.com"})
    native_forbidden = Mock(side_effect=AssertionError("native gh fallthrough"))
    monkeypatch.setattr(github_client, "run", lambda args, **kw: real_run(
        args, client=client, runner=native_forbidden, **kw))
    monkeypatch.setattr(pr_ownership, "state_path", lambda: tmp_path / "ownership.json")

    record = {
        "task_id": "t2", "worktree_branch": "agy/t2", "publish_branch": None,
        "worktree_remote_url": "https://github.com/org/repo.git", "worktree_base_ref": "origin/main",
        "started_at": "2026-11-23T08:00:00+00:00",
    }
    # Pass 1: cold cache -> 200 charged.
    assert git._delivery_prs(record, "org/repo") == [9]
    assert git._commit_messages("org/repo", 9) == ["ok\n\nX-Agent: agy/t2\n"]
    after_first = {row["endpoint"]: (row["charged"], row["requests"]) for row in github_usage.top(cache_dir, hours=1)}
    assert after_first == {
        "GET repos/:repo/pulls": (1, 1),
        "GET repos/:repo/pulls/:n/commits": (1, 1),
    }

    # Pass 2: unchanged -> If-None-Match sent -> 304 free (0 additional charged calls), then observe low budget.
    assert git._delivery_prs(record, "org/repo") == [9]
    remaining[0] = github_client.LANDING_RESERVE - 1
    assert git._commit_messages("org/repo", 9) == ["ok\n\nX-Agent: agy/t2\n"]
    assert calls[2][1] == '"branch-v1"' and calls[3][1] == '"commits-v1"'
    after_second = {row["endpoint"]: (row["charged"], row["requests"]) for row in github_usage.top(cache_dir, hours=1)}
    assert after_second == {
        "GET repos/:repo/pulls": (1, 2),
        "GET repos/:repo/pulls/:n/commits": (1, 2),
    }

    # Pass 3: core remaining below LANDING_RESERVE -> refused before any transport request is sent.
    before_refusal = len(calls)
    with pytest.raises(git.GitHubRefused):
        git._delivery_prs(record, "org/repo")
    assert len(calls) == before_refusal


@pytest.mark.parametrize("at_exit", ["refused", "unmerged"])
@pytest.mark.parametrize(("merged_path", "status", "error"), [
    ("docs/owned.md", "done", None),
    ("outside.txt", "no_deliverable", "outside_owned_paths: outside.txt"),
], ids=["owned", "outside"])
def test_refusal_settled_before_the_merge_is_answered_by_the_later_merge(
        tmp_path, monkeypatch, at_exit, merged_path, status, error):
    """Defect class: settlement status decided before the delivery PR merges is never revisited (#1953).

    The task exits with its branch gone while GitHub refuses the merged lookup (its tree is kept for the sweep),
    or before its PR merges (its tree is kept while the provider lingers). The hourly sweep's reap then finds the
    PR merged: the record settles ``done`` with ``delivery_pr``, and an outside-owned path in that PR still
    refuses. Cases approved by claude-cto in the cto-2b41-settle-opus brief.
    """
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    tree = tmp_path / "tree"
    tree.mkdir()
    record = dict(task_id="late-merge", agent="claude", run_nonce="f" * 32, schema_version=2, repo="machinery",
                  mode="workspace-write", status="done", error=None, owned_paths=["docs/owned.md"],
                  commits_ahead=1, push_state="unpushed", worktree_dirty_on_exit=False, head_sha="b" * 40,
                  worktree_path=str(tree), task_cache_residue=[], opened_prs=[])
    merged = {"repo": "org/repo", "number": 9, "merge_sha": "c" * 40, "paths": [merged_path]}
    answers = iter([None, None, merged])  # exit settlement, its reap, then the sweep's reap

    def merged_delivery(looked_up):
        found = next(answers)
        if found is None:
            looked_up["merged_delivery_lookup"] = "error:GitHubRefused" if at_exit == "refused" else "no_match"
        return found

    removals = []

    def reap_worktree(current, *, keep_reason=None, **_):
        kept = keep_reason or (at_exit == "unmerged" and not removals and "provider_processes_alive")
        removals.append(kept or "removed")
        current.update(worktree_disposition="retained" if kept else "removed", worktree_disposition_reason=kept or "clean")

    closeout = Mock(return_value={"pr": 9, "returncode": 0, "stdout": "", "stderr": ""})
    monkeypatch.setattr(git, "merged_delivery", merged_delivery)
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, {"github": "org/repo"}))
    monkeypatch.setattr(worker, "_reap_worktree", reap_worktree)
    monkeypatch.setattr(worker, "_run_merge_closeout", closeout)
    monkeypatch.setattr(worker, "_stop_task_services", lambda _: None)
    monkeypatch.setattr(worker.scratch, "settleable", lambda _: False)
    worker._enforce_delivery(record)
    # The report predates the merge proof. Declaring a path cannot authorize it.
    record["changes_report"] = {"files": [merged_path], "outside": []}
    notify = Mock(return_value="received")
    monkeypatch.setattr(worker.change_audit, "_alert", notify)
    worker.change_audit.settle(record, tree, placed=True)
    worker._reap_settled(record)
    assert (record["status"], record["no_deliverable_reason"]) == ("no_deliverable", "work_not_pushed_or_unknown")
    assert record["worktree_disposition"] == "retained" and "delivery_pr" not in record
    path = tmp_path / "late-merge.json"
    path.write_text(json.dumps(record))
    worker._settle_left(record, salvage=True)
    record = json.loads(path.read_text())
    assert (record["status"], record["error"], record.get("no_deliverable_reason")) == (status, error, error)
    assert (record["delivery_pr"], record["delivery_merge_sha"]) == ("org/repo#9", "c" * 40)
    assert record["change_audit"]["actual"]["files"] == [merged_path]
    assert notify.call_count == int(status == "no_deliverable")
    assert removals == ["github_deferred" if at_exit == "refused" else "provider_processes_alive", "removed"]
    assert record["merged_delivery_recheck"] == "answered" and "merged_delivery_recheck_until" not in record
    closeout.assert_called_once_with({"pr": 9, "repo": "org/repo", "repo_root": str(tmp_path)})

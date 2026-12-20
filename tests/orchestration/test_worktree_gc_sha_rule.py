"""The worktree-gc head-SHA rule, the closed-PR issue gate and the scheduled archive.

Scratch repositories with a local bare origin. GitHub is faked at the shared client's GraphQL
boundary, so the bulk pull-request read is parsed for real; the protected-branch read and the
task-record census are faked at their one-call seams.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.common import github_client
from lu_machinery.hygiene import branch_sweep
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and not k.startswith("PRE_COMMIT")}
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd, capture_output=True, text=True, check=True, env={**base, **(env or {})}, timeout=30,
    )
    return proc.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    remote = tmp_path / "origin.git"
    root = tmp_path / "checkout"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(tmp_path, "init", "--initial-branch=main", str(root))
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test User")
    (root / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
    _git(root, "add", ".gitignore")
    _git(root, "commit", "-m", "base")
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "-u", "origin", "main")
    monkeypatch.setenv("LU_STATE_ROOT", str(root))
    return root


def _commit(repo: Path, branch: str, *, start: str = "main", days: int = 0) -> str:
    """One unique commit on ``branch`` (created from ``start``), dated ``days`` ago, without a checkout."""
    when = (datetime.now(UTC) - timedelta(days=days, hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    parent = _git(repo, "rev-parse", start)
    blob_name = branch.replace("/", "-") + f"-{parent[:7]}.txt"
    index = repo / ".git" / f"index-{blob_name}"
    env["GIT_INDEX_FILE"] = str(index)
    _git(repo, "read-tree", parent, env=env)
    (repo / blob_name).write_text(branch + "\n", encoding="utf-8")
    _git(repo, "add", blob_name, env=env)
    (repo / blob_name).unlink()
    sha = _git(repo, "commit-tree", _git(repo, "write-tree", env=env), "-p", parent, "-m", branch, env=env)
    index.unlink(missing_ok=True)
    _git(repo, "update-ref", f"refs/heads/{branch}", sha)
    return sha


def _node(
    number: int, state: str, ref: str, sha: str, issues: tuple[tuple[int, str], ...] = (), *, fork: bool = False
) -> dict:
    return {
        "number": number, "state": state, "headRefName": ref, "headRefOid": sha, "isCrossRepository": fork,
        "closingIssuesReferences": {
            "totalCount": len(issues),
            "nodes": [{"number": n, "state": s, "repository": {"nameWithOwner": "o/r"}} for n, s in issues],
        },
    }


def _github(
    monkeypatch: pytest.MonkeyPatch,
    nodes: list[dict],
    *,
    protected: frozenset[str] = frozenset(),
    running: frozenset[str] = frozenset(),
) -> list[str | None]:
    """Serve ``nodes`` (with 100 filler pull requests first, so the walk takes two pages) as the bulk read."""
    filler = [_node(10_000 + i, "MERGED", f"filler/{i}", f"{i:040x}") for i in range(100)]
    pages = [filler, nodes]
    cursors: list[str | None] = []

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        def request(self, method, endpoint, *, payload, fresh):
            assert (method, endpoint, fresh) == ("POST", "graphql", True)
            cursor = payload["variables"]["cursor"]
            cursors.append(cursor)
            page = pages[0 if cursor is None else 1]
            return github_client.Result(value={"data": {"repository": {
                "nameWithOwner": "o/r",
                "pullRequests": {
                    "totalCount": len(filler) + len(nodes), "nodes": page,
                    "pageInfo": {"hasNextPage": cursor is None, "endCursor": "c1" if cursor is None else None},
                },
            }}})

    by_ref: dict[str, list[cleanup.worktree_git.PullRequestState]] = {}
    for node in (node for node in nodes if not node["isCrossRepository"]):  # head=<owner>:<branch>
        by_ref.setdefault(node["headRefName"], []).append(
            cleanup.worktree_git.PullRequestState(node["number"], node["state"], node["headRefOid"])
        )
    monkeypatch.setattr(cleanup.worktree_git, "_github_owner_repo", lambda _root: ("o", "r"))
    monkeypatch.setattr(cleanup.github_client, "GitHubClient", Client)
    # The per-branch read is only the fresh check right before an origin deletion.
    monkeypatch.setattr(cleanup.worktree_git, "_query_pr_states", lambda _root, branch: (by_ref.get(branch, []), None))
    monkeypatch.setattr(
        cleanup, "_query_pr_by_number",
        lambda _root, number: ([cleanup.worktree_git.PullRequestState(n["number"], n["state"], n["headRefOid"])
                                for n in nodes if n["number"] == number], None),
    )
    monkeypatch.setattr(cleanup, "_query_protected_branches", lambda _root: (protected | branch_sweep.PROTECTED, None))
    monkeypatch.setattr(cleanup.branch_sweep, "_active_tasks", lambda _root: set(running))
    return cursors


def _row(rows: list[dict], branch: str) -> dict:
    return next(row for row in rows if row["branch"] == branch)


def test_branch_at_merged_pr_head_is_deleted_though_its_name_differs(repo: Path, monkeypatch) -> None:
    """Defect class: name-only PR matching kept every review or rescue branch whose tip is a merged PR's head.

    The bulk read takes two pages; the matching pull request is on the second.
    """
    head = _commit(repo, "codex/feature")
    _git(repo, "branch", "claude/feature-review-r2", head)
    _git(repo, "push", "origin", "claude/feature-review-r2")
    cursors = _github(monkeypatch, [_node(41, "MERGED", "codex/feature", head)])
    _git(repo, "branch", "-D", "codex/feature")
    github = cleanup.GitHubReads()

    origin = cleanup.cleanup_stale_origin_branches(repo, apply=True, github=github)

    row = _row(origin, "claude/feature-review-r2")
    assert row["action"] == "deleted"
    assert row["reason"] == "origin head; head SHA of MERGED PR #41"
    assert cursors == [None, "c1"]  # one walk, both pages
    assert "claude/feature-review-r2" not in _git(repo.parent / "origin.git", "branch", "--format=%(refname:short)")


@pytest.mark.parametrize("variant", ["issue_closed", "superseded"])
def test_closed_pr_branch_is_deleted_once_its_issue_is_closed_or_a_merged_pr_supersedes_it(
    repo: Path, monkeypatch, variant: str
) -> None:
    """Defect class: a closed, unmerged PR's leftover copy was never deleted after its work ended."""
    head = _commit(repo, "codex/abandoned")
    _git(repo, "branch", "rescue/abandoned-copy", head)
    _git(repo, "push", "origin", f"{head}:refs/pull/7/head")  # GitHub keeps a closed PR's head here
    issue_state = "CLOSED" if variant == "issue_closed" else "OPEN"
    nodes = [_node(7, "CLOSED", "codex/abandoned", head, ((900, issue_state),))]
    if variant == "superseded":
        nodes.append(_node(9, "MERGED", "codex/abandoned", "f" * 40))
    _github(monkeypatch, nodes)

    rows = cleanup.cleanup_untracked_local_branches(repo, apply=True, github=cleanup.GitHubReads())

    row = _row(rows, "rescue/abandoned-copy")
    detail = "its linked issues are closed" if variant == "issue_closed" else "superseded by MERGED PR #9"
    assert (row["action"], row["reason"]) == ("deleted", f"untracked local; head SHA of CLOSED PR #7, {detail}")


def test_closed_pr_branch_is_kept_while_its_issue_is_open_and_nothing_supersedes_it(repo: Path, monkeypatch) -> None:
    """Defect class: a closed PR's branch deleted while its issue still asks for the work (retro rule)."""
    head = _commit(repo, "codex/paused")
    _git(repo, "branch", "claude/paused-review-r1", head)
    _git(repo, "push", "origin", f"{head}:refs/pull/8/head")  # GitHub keeps a closed PR's head here
    # A merged PR from another branch that closes another issue does not supersede it.
    _github(monkeypatch, [_node(8, "CLOSED", "codex/paused", head, ((901, "OPEN"),)),
                          _node(12, "MERGED", "codex/other", "e" * 40, ((902, "CLOSED"),))])

    rows = cleanup.cleanup_untracked_local_branches(repo, apply=True, github=cleanup.GitHubReads())

    row = _row(rows, "claude/paused-review-r1")
    assert row["action"] == "skipped"
    assert "head SHA of CLOSED PR #8 kept: a linked issue is open and no merged PR supersedes it" in row["reason"]
    assert _git(repo, "rev-parse", "claude/paused-review-r1") == head


def test_branch_with_commits_beyond_the_pr_head_is_kept(repo: Path, monkeypatch) -> None:
    """Defect class: unpushed unique commits on top of a merged PR head deleted with the branch."""
    head = _commit(repo, "codex/landed")
    _commit(repo, "claude/landed-followup", start=head)
    _github(monkeypatch, [_node(51, "MERGED", "codex/landed", head)])

    rows = cleanup.cleanup_untracked_local_branches(repo, apply=True, github=cleanup.GitHubReads())

    row = _row(rows, "claude/landed-followup")
    assert row["action"] == "skipped"
    assert _git(repo, "rev-parse", "--verify", "claude/landed-followup")


def test_open_pr_head_is_kept_though_a_merged_pr_has_the_same_head(repo: Path, monkeypatch) -> None:
    """Defect class: the head-SHA rule deleting a branch that is still an OPEN pull request's head."""
    head = _commit(repo, "codex/stacked")
    _git(repo, "branch", "claude/stacked-copy", head)
    _github(monkeypatch, [_node(60, "MERGED", "codex/stacked", head), _node(61, "OPEN", "codex/stacked-2", head)])

    rows = cleanup.cleanup_untracked_local_branches(repo, apply=True, github=cleanup.GitHubReads())

    row = _row(rows, "claude/stacked-copy")
    assert (row["action"], row["reason"]) == ("skipped", "untracked local but tip is the head of OPEN PR #61")


@pytest.mark.parametrize("guard", ["protected", "running_task"])
def test_protected_and_running_task_branches_at_a_merged_head_are_kept(repo: Path, monkeypatch, guard: str) -> None:
    """Defect class: the head-SHA rule deleting a protected branch or a branch a running dispatch still uses."""
    head = _commit(repo, "codex/shipped")
    name = "release/shipped" if guard == "protected" else "claude/shipped-closeout"
    _git(repo, "branch", name, head)
    _github(
        monkeypatch, [_node(70, "MERGED", "codex/shipped", head)],
        protected=frozenset({name}) if guard == "protected" else frozenset(),
        running=frozenset({name}) if guard == "running_task" else frozenset(),
    )

    rows = cleanup.cleanup_untracked_local_branches(repo, apply=True, github=cleanup.GitHubReads())

    row = _row(rows, name)
    expected = "branch is protected" if guard == "protected" else "a running task names this branch"
    assert (row["action"], row["reason"]) == ("skipped", f"untracked local but {expected}; head-SHA rule not applied")
    assert _git(repo, "rev-parse", name) == head


def test_expired_no_pr_branch_is_archived_and_a_pr_head_is_not(repo: Path, monkeypatch) -> None:
    """Defect class: no scheduled archive of week-old no-PR agent branches, or one that bundles a PR's head."""
    lone = _commit(repo, "codex/lone-experiment", days=9)
    closed = _commit(repo, "claude/kept-copy", days=9)
    _github(monkeypatch, [_node(80, "CLOSED", "codex/elsewhere", closed, ((903, "OPEN"),))])

    archive = cleanup.archive_expired_branches(repo, apply=True, github=cleanup.GitHubReads())

    assert archive["ok"] is True
    assert [(item["branch"], item["local_sha"]) for item in archive["archived"]] == [("codex/lone-experiment", lone)]
    assert archive["would_archive"] == []
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "refs/heads/codex/lone-experiment"], cwd=repo,
                          check=False, capture_output=True, timeout=30).returncode == 1
    assert _git(repo, "rev-parse", "claude/kept-copy") == closed
    bundles = list((repo / branch_sweep.ARCHIVE_DIR).glob("*.bundle"))
    assert len(bundles) == 1


def test_a_scheduled_proven_delete_removes_the_remote_ref_and_keeps_every_local_branch(repo: Path, monkeypatch) -> None:
    """Defect class: an unattended run deletes a local branch, which Git cannot rule a checkout out of.

    The switch applies the two ancestry proofs to the remote ref, where the server compares and
    deletes in one step, and nothing weaker. A local branch stays and is listed, whether its
    remote ref went or it never had one (#3080).
    """
    landed = _commit(repo, "codex/landed")
    _git(repo, "merge", "--ff-only", "codex/landed")
    local_only = _commit(repo, "codex/local-only")
    _git(repo, "merge", "--ff-only", "codex/local-only")
    same_patch = _commit(repo, "codex/same-patch")
    _git(repo, "cherry-pick", same_patch)
    _git(repo, "push", "origin", "main", "codex/landed")
    _git(repo, "branch", "--set-upstream-to=origin/main", "codex/local-only")
    unmerged = _commit(repo, "claude/unmerged")
    assert _git(repo, "rev-parse", "main") != same_patch
    _github(monkeypatch, [])
    kept = {"codex/landed": landed, "codex/local-only": local_only, "codex/same-patch": same_patch,
            "claude/unmerged": unmerged}

    listed = cleanup.archive_expired_branches(repo, apply=True, github=cleanup.GitHubReads())

    assert listed["ok"] is True and listed["deleted"] == [] and listed["kept_local"] == []
    assert (listed["classes"]["delete-ancestor"], listed["classes"]["delete-evidence"]) == (2, 1)
    assert _git(repo, "ls-remote", "--heads", "origin", "codex/landed").startswith(landed)

    dry = cleanup.archive_expired_branches(repo, apply=False, github=cleanup.GitHubReads(), proven_deletes=True)

    assert dry["deleted"] == [] and _git(repo, "ls-remote", "--heads", "origin", "codex/landed").startswith(landed)

    applied = cleanup.archive_expired_branches(repo, apply=True, github=cleanup.GitHubReads(), proven_deletes=True)

    assert applied["ok"] is True
    assert [(item["branch"], item["classification"], item["local_sha"], item["local_deleted"], item["remote_deleted"])
            for item in applied["deleted"]] == [("codex/landed", "delete-ancestor", landed, False, True)]
    assert applied["deleted"][0]["reason"].endswith(branch_sweep.LOCAL_REF_KEPT)
    assert _git(repo, "ls-remote", "--heads", "origin", "codex/landed") == ""
    assert {name: _git(repo, "rev-parse", name) for name in kept} == kept
    assert (applied["classes"]["delete-ancestor"], applied["classes"]["delete-evidence"]) == (1, 1)
    assert applied["classes"]["report-only"] == listed["classes"].get("report-only", 0) + 1
    # Named with SHA and reason: a count alone leaves nobody able to follow the kept branch up.
    assert [(item["branch"], item["local_sha"]) for item in applied["kept_local"]] == [
        ("codex/landed", landed),
        ("codex/local-only", local_only),
    ]
    assert all(item["reason"].endswith(branch_sweep.LOCAL_REF_KEPT) for item in applied["kept_local"])


def test_a_proven_delete_that_stops_after_removing_the_remote_ref_is_listed_and_fails_the_step(
    repo: Path, monkeypatch
) -> None:
    """Defect class: a deletion that removed one ref and then failed is dropped from the receipt of a green run."""
    landed = _commit(repo, "codex/landed")
    _git(repo, "merge", "--ff-only", "codex/landed")
    _git(repo, "push", "origin", "main", "codex/landed")
    _github(monkeypatch, [])
    read_origin = branch_sweep._origin_head

    def unreadable_once_gone(root: Path, name: str):
        head = read_origin(root, name)
        if name == "codex/landed" and head is None:
            raise RuntimeError("origin did not answer")
        return head

    monkeypatch.setattr(branch_sweep, "_origin_head", unreadable_once_gone)

    result = cleanup.archive_expired_branches(repo, apply=True, github=cleanup.GitHubReads(), proven_deletes=True)

    assert [(item["branch"], item["classification"], item["remote_deleted"], item["local_deleted"], item["reason"])
            for item in result["deleted"]] == [
        ("codex/landed", "report-only", True, False, "remote verification failed: origin did not answer"),
    ]
    assert (result["ok"], result["action"]) == (False, "error")
    assert result["error"] == "1 proven branch deletion(s) removed a ref and then stopped; see deleted"
    assert _git(repo, "ls-remote", "--heads", "origin", "codex/landed") == ""
    assert _git(repo, "rev-parse", "codex/landed") == landed


def test_a_partial_proven_delete_is_an_error_even_when_the_sweep_then_defers(repo: Path, monkeypatch) -> None:
    """Defect class: a later transient refusal turns a run that removed a ref and stopped into a green deferral."""
    partial = branch_sweep.Decision(
        "codex/landed", "report-only", "remote verification failed: origin did not answer",
        "a" * 40, "a" * 40, 1, remote_deleted=True,
    )
    lost = branch_sweep.Decision(
        "codex/lost", "report-only", "local ref removed and not restored: no space left on device",
        "b" * 40, None, 1, local_deleted=True,
    )
    transient = f"{cleanup._ARCHIVE_TRANSIENT} in a worktree"

    def stops_after_one(*_args, **_kwargs):
        raise branch_sweep.SweepError(transient, [partial, lost])

    _github(monkeypatch, [])
    monkeypatch.setattr(branch_sweep, "sweep", stops_after_one)

    result = cleanup.archive_expired_branches(repo, apply=True, github=cleanup.GitHubReads(), proven_deletes=True)

    assert (result["ok"], result["action"]) == (False, "error")
    assert result["error"] == (
        f"2 proven branch deletion(s) removed a ref and then stopped; see deleted; {transient}"
    )
    assert [(item["branch"], item["local_deleted"], item["remote_deleted"]) for item in result["deleted"]] == [
        ("codex/landed", False, True),
        ("codex/lost", True, False),
    ]

    def only_defers(*_args, **_kwargs):
        raise branch_sweep.SweepError(transient, [])

    monkeypatch.setattr(branch_sweep, "sweep", only_defers)
    deferred = cleanup.archive_expired_branches(repo, apply=True, github=cleanup.GitHubReads(), proven_deletes=True)
    assert (deferred["ok"], deferred["action"], deferred["deleted"]) == (True, "deferred", [])


def test_fork_closed_pr_at_branch_tip_never_proves_deletion(repo: Path, monkeypatch) -> None:
    """Defect class: a cross-repository (fork) pull request accepted as deletion proof.

    A fork author chooses the head SHA, head branch name, closing references and closure of their
    pull request. Here two fork PRs reuse the branch name and its tip: one is closed with a closed
    issue, one is merged and shares the branch's issue; the branch's own closed PR still has an
    open issue. None of them may prove the deletion by name, by head SHA or by supersession.
    """
    head = _commit(repo, "codex/unmerged")
    _git(repo, "push", "origin", "codex/unmerged")
    _git(repo, "branch", "-D", "codex/unmerged")
    for number in (20, 21):
        _git(repo, "push", "origin", f"{head}:refs/pull/{number}/head")
    _github(monkeypatch, [
        _node(20, "CLOSED", "codex/unmerged", head, ((904, "OPEN"),)),
        _node(21, "CLOSED", "codex/unmerged", head, ((905, "CLOSED"),), fork=True),
        _node(22, "MERGED", "codex/unmerged", head, ((904, "CLOSED"),), fork=True),
    ])

    origin = cleanup.cleanup_stale_origin_branches(repo, apply=True, github=cleanup.GitHubReads())

    row = _row(origin, "codex/unmerged")
    assert (row["action"], row["reason"]) == (
        "skipped",
        "origin head but head SHA of CLOSED PR #20 kept: a linked issue is open and no merged PR supersedes it",
    )
    assert "codex/unmerged" in _git(repo.parent / "origin.git", "branch", "--format=%(refname:short)")


def test_bulk_read_timeout_fails_only_that_repository(repo: Path, monkeypatch) -> None:
    """Defect class: a transport exception from the bulk pull-request read aborting the whole run.

    The first repository's GraphQL page times out; it keeps its merged-head branch and records the
    error, and the run still sweeps the second repository (o/s, a clone of the same scratch origin).
    """
    second = (repo.parent / "second").resolve()
    _git(repo.parent, "clone", "-q", "-b", "main", str(repo.parent / "origin.git"), str(second))
    _git(second, "config", "user.email", "test@example.invalid")
    _git(second, "config", "user.name", "Test User")
    heads = {root: _commit(root, "codex/done") for root in (repo, second)}
    for root in (repo, second):
        _git(root, "branch", "claude/done-review-r1", heads[root])
    _github(monkeypatch, [_node(31, "MERGED", "codex/done", heads[repo]), _node(32, "MERGED", "codex/done", heads[second])])
    served = cleanup.github_client.GitHubClient

    class Client(served):
        def __init__(self, *, cwd, **kwargs) -> None:
            super().__init__(cwd=cwd, **kwargs)
            self.cwd = Path(cwd)

        def request(self, method, endpoint, *, payload, fresh):
            if self.cwd == repo.resolve():
                raise subprocess.TimeoutExpired(["gh", "api", "graphql"], 30)
            result = super().request(method, endpoint, payload=payload, fresh=fresh)
            result.value["data"]["repository"]["nameWithOwner"] = "o/s"
            return result

    monkeypatch.setattr(cleanup.github_client, "GitHubClient", Client)
    monkeypatch.setattr(
        cleanup.worktree_git, "_github_owner_repo", lambda root: ("o", "s") if Path(root).resolve() == second else ("o", "r")
    )

    receipt = cleanup.build_receipt([repo, second], apply=True, observed_at="2026-12-06T12:00:00Z")

    first, other = receipt["repositories"]
    assert _row(first["branches"], "claude/done-review-r1")["action"] == "error"
    assert first["archive"]["error"].startswith("bulk PR read failed: TimeoutExpired")
    assert _git(repo, "rev-parse", "claude/done-review-r1") == heads[repo]
    assert _row(other["branches"], "claude/done-review-r1")["action"] == "deleted"

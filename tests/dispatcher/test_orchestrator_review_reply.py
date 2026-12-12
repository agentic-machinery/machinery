"""Exercise the orchestrator's sealed review reply through dispatch wait."""

import hashlib
import json

import pytest

from lu_machinery.dispatcher import cli, ownership, worker
from lu_machinery.orchestration import pr_ownership

REPO = "org/repo"
HEAD = "a" * 40
BRANCH = "codex/child"
REPLY = '{"verdict": "APPROVE"}\n'


@pytest.fixture
def turn(tmp_path, monkeypatch, capsys):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    archive = tasks / "archive"
    archive.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "lead")
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)
    parent = dict(status="running", run_nonce="turn-nonce", orchestrator={"stream": "epic:15"})
    child = dict(status="running", run_nonce="child-nonce", mode="workspace-write", publish_branch=BRANCH,
                 worktree_branch="codex/child-worktree", parent_task_id="lead", parent_run_nonce="turn-nonce")
    review = dict(status="done", run_nonce="review-nonce", mode="read-only", pr=42, review_branch=BRANCH,
                  pinned_head=HEAD, parent_task_id="lead", parent_run_nonce="turn-nonce",
                  result_sha256=hashlib.sha256(REPLY.encode()).hexdigest())
    pr = dict(number=42, headRefName=BRANCH, headRefOid=HEAD, isCrossRepository=False)
    (tasks / "review.result").write_text(REPLY, encoding="utf-8")

    def wait(case):
        case(parent, child, review, pr, tasks)
        for task_id, fields in (("lead", parent), ("child", child), ("review", review)):
            path = (archive if fields["status"] == "done" and task_id == "child" else tasks) / f"{task_id}.json"
            record = {"schema_version": 2, "task_id": task_id, "repository_id": REPO, **fields}
            path.write_text(json.dumps(record), encoding="utf-8")

        def gh_pr(repo, number, *, fields):
            assert (repo, number) == (REPO, 42)
            return pr

        monkeypatch.setattr(pr_ownership, "_gh_pr", gh_pr)
        assert cli.main(["wait", "review", "--run-nonce", "review-nonce", "--reply"]) == 0
        return json.loads(capsys.readouterr().out)

    return wait


@pytest.mark.parametrize("status", ["running", "done"])
def test_branchless_orchestrator_reads_child_authored_review_reply(turn, status):
    """Defect #2566: a lead without a PR checkout is refused its child's sealed review reply."""
    result = turn(lambda parent, child, review, pr, tasks: child.update(status=status))
    assert (result.get("result"), result.get("result_unavailable")) == (REPLY, None)


def test_branchless_orchestrator_reads_review_reply_under_accepted_custody(turn):
    """Defect #2566: a lead with accepted PR custody is refused its own sealed review reply."""
    def custody(parent, child, review, pr, tasks):
        child["parent_task_id"] = "another-lead"
        state = pr_ownership.state_path()
        state.parent.mkdir()
        state.write_text(json.dumps({
            "schema": 1,
            "episodes": {},
            "handoffs": {f"{REPO}#42": {
                "successor": "lead", "predecessor": "child", "head": HEAD,
                "accepted_at": "2026-12-12T02:00:00+00:00", "custody": list(pr_ownership.CUSTODY_COVERS),
            }},
        }), encoding="utf-8")

    result = turn(custody)
    assert (result.get("result"), result.get("result_unavailable")) == (REPLY, None)


@pytest.mark.parametrize(("subject", "field", "value", "refusal"), [
    ("child", "parent_task_id", "another-lead", "review_not_of_parent_branch"),
    ("child", "repository_id", "org/other", "review_not_of_parent_branch"),
    ("lead", "repository_id", "org/other", "review_not_of_parent_branch"),
    ("lead", "status", "done", "parent_not_running"),
    ("lead", "settling_at", "2026-12-12T02:05:00+00:00", "parent_not_running"),
    ("lead", "orchestrator", None, "review_not_of_parent_branch"),
    ("lead", "orchestrator", {}, "review_not_of_parent_branch"),
    ("child", "parent_run_nonce", "previous-turn", "review_not_of_parent_branch"),
    ("review", "parent_run_nonce", "previous-turn", "review_not_of_parent_branch"),
    ("review", "pr", None, "review_not_of_parent_branch"),
    ("pr", "isCrossRepository", True, "review_not_of_parent_branch"),
    ("pr", "headRefOid", "b" * 40, "head_moved"),
    ("review", "result_sha256", "0" * 64, "result_unreadable"),
    ("review", "result_sha256", None, "result_unreadable"),
])
def test_orchestrator_reply_refuses_unproven_child_pr_or_review(turn, subject, field, value, refusal):
    """Defect class: the lead receives a reply without live turn, ownership, head or seal evidence."""
    def change(parent, child, review, pr, tasks):
        selected = {"lead": parent, "child": child, "review": review, "pr": pr}[subject]
        if value is None:
            del selected[field]
        else:
            selected[field] = value

    result = turn(change)
    assert "result" not in result
    assert result["result_unavailable"].split(":", 1)[0] == refusal


def test_orchestrator_reply_refuses_ambiguous_branch_ownership(turn):
    """Defect class: a reused publish branch is treated as proof the child owns the PR."""
    def reuse(parent, child, review, pr, tasks):
        other = {**child, "schema_version": 2, "repository_id": REPO, "task_id": "previous-child",
                 "run_nonce": "previous-child-nonce", "parent_run_nonce": "previous-turn"}
        (tasks / "archive" / "previous-child.json").write_text(json.dumps(other), encoding="utf-8")

    result = turn(reuse)
    assert (result.get("result"), result.get("result_unavailable")) == (None, "review_not_of_parent_branch")

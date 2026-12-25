"""A placed author's finding must bind the verdict on the PR even after a ledger write failed."""

import io
import json

from lu_machinery.api import model_stats_rows as rows
from lu_machinery.dispatcher import git, ownership
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.orchestration import fleet_repos, pr_ownership
from lu_machinery.review import record_cf_verdict as recorder
from tests.review.record_support import recorded_verdict
from tests.review.test_review_to_lint_class import _write_review_task


def test_placed_author_can_label_a_posted_rejection_after_publication_write_timeout(tmp_path, monkeypatch, capsys):
    """The requirement precedes the post. A failed publication write leaves the next round stranded."""
    tasks = tmp_path / "tasks"
    repository = "example/machinery"
    catalog = {"machinery": fleet_repos.FleetRepo("machinery", repository, "unit", "test")}
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda *args: catalog)
    monkeypatch.setattr(recorder, "load_fleet_repos", lambda: catalog)
    head = "b" * 40
    comment = recorded_verdict(head, "CHANGES_REQUESTED", task_id="review")
    started = recorder.parse_marker(comment["body"])["started"]
    _write_review_task(tasks, "review", head=head, started_at=started, repository=repository)
    child = tasks / "review.json"
    child.write_text(json.dumps({
        **json.loads(child.read_text()), "run_nonce": "e" * 32, "pr": 17, "require_review_verdict": True,
        "parent_task_id": "writer", "parent_run_nonce": "a" * 32, "agent": "claude", "model": "claude-opus-5-6",
        "resolved_model": "claude-opus-5-6",
    }))
    (tasks / "writer.json").write_text(json.dumps({
        "task_id": "writer", "run_nonce": "a" * 32, "status": "running", "mode": "workspace-write",
        "placement": {"server": "test-peer"}, "repo": "machinery", "repository": repository,
        "worktree_branch": "feature/test",
    }))
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, repository))
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **kw: {
        "number": 17, "headRefOid": "c" * 40, "headRefName": "feature/test", "state": "OPEN", "isCrossRepository": False,
    })
    rows.record_finding_outcomes(tmp_path, [rows.verdict_outcome(
        task_id="review", repository=repository, pr=17, head=head, started_at=started, recorded_at=started, finding_ids=["F1"],
    )])

    def busy(*args, **kwargs):
        raise TimeoutError

    with monkeypatch.context() as blocked:
        blocked.setattr(rows, "record_publications", busy)
        receipt = recorder._store_publication(tasks, repository=repository, number=17, comment=comment)
        assert receipt.startswith("failed: TimeoutError")
    comments = [
        {**comment, "updated_at": "2026-09-24T00:00:00Z"},
        {**comment, "body": comment["body"].replace(started, "2026-09-23T10:00:00.000001+00:00")},
        {**comment, "user": {"login": "someone-else"}},
        recorded_verdict(head, "CHANGES_REQUESTED", task_id="another-review"),
    ]
    monkeypatch.setattr(recorder.GitHubAdapter, "identity", lambda self: "fleet")
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, repo, number: list(comments))
    request = json.dumps({"verb": "review-finding", "task": "writer", "nonce": "a" * 32,
                          "review_task": "review", "pr": 17, "finding": "F1", "label": "fixed"})

    def label():
        code = peer_relay.serve("test-peer", request, io.BytesIO())
        return code, capsys.readouterr().out

    code, out = label()
    assert code == 1 and "no published blocking verdict" in out, out
    assert not rows.read_publications(tmp_path)[0]
    comments.append(comment)
    code, out = label()
    assert code == 0, out
    assert json.loads(out)["status"] == "recorded"
    ledger = rows.read_publications(tmp_path)[0]
    assert list(ledger) == ["review"] and [entry["head"] for entry in ledger["review"]] == [head]
    comments.clear()
    assert json.loads(label()[1])["status"] == "already recorded"

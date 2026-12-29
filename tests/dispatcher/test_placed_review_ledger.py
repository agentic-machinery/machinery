"""Placed writers rely on main for author provenance and the review ledger."""

import io
import json

import pytest

from lu_machinery.api import model_stats_rows as rows
from lu_machinery.dispatcher import cli, git, ownership, store
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.orchestration import fleet_repos, pr_ownership
from lu_machinery.review import record_cf_verdict as recorder
from tests.agent_runtime.test_authoring_review_feasibility import mini_repo
from tests.dispatcher.test_placed_relay import REPO, TASK, placed  # noqa: F401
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


def test_successor_can_attribute_both_placed_helpers_after_the_writer_ends(placed, tmp_path, monkeypatch):  # noqa: F811
    """The writer credits two helpers. A peer-local start strands their records when the writer exits."""
    repo = mini_repo(tmp_path, monkeypatch)
    store.tasks_dir().mkdir(exist_ok=True, parents=True)
    order = b"Follow-up cap: 2.\n"
    placed.path.with_suffix(".prompt").write_bytes(order)
    parent = {**json.loads(placed.path.read_text()), "prompt_sha256": store.digest(order)}
    placed.path.write_text(json.dumps(parent))

    def admit(args, submission=None):
        # Stand in for provider execution in the store selected by the real dispatch route.
        nonce = "b" * 32 if args.task_id == "first" else "c" * 32
        store.record_path(args.task_id).write_text(json.dumps({
            "schema_version": 2, "task_id": args.task_id, "run_nonce": nonce, "mode": args.mode, "status": "done",
            "repository": REPO, "agent": args.agent, "model": args.model, **cli._parent_linkage(args.task_id),
        }))
        print(args.task_id, nonce, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", admit)
    repo.commit(f"codex/{TASK}")
    for child in ("first", "second"):
        assert cli.main(["dispatch", "--agent", "claude", "--model", "claude-opus-5-6", "--mode", "read-only",
                         "--worktree", "--prompt", "Check the document", "--task-id", child]) == 0
        repo.commit(f"claude/{child}")

    placed.path.write_text(json.dumps({**parent, "status": "done"}))
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "next-writer")
    monkeypatch.setenv("LU_TASKS_DIR", str(placed.tasks))
    monkeypatch.setattr(peer_relay, "_ssh", lambda *_: pytest.fail("review queried the peer"))
    branch = recorder.collect_branch_review_facts(
        repository=REPO, repo_root=repo.root, base_tip_sha=repo.sha("origin/main"),
        head_sha=repo.sha("feature"), task_root=placed.tasks,
    )
    recorder.require_resolved_branch_authors(branch)
    assert {commit.task_store_id for commit in branch.commits} == {TASK, "first", "second"}
    assert branch.author_families == {"openai", "anthropic"}


def test_placed_resolution_names_the_missing_commit_and_task_without_leaking_the_store(placed, tmp_path, monkeypatch):  # noqa: F811
    """A pre-#3807 helper exists only on the peer. The caller needs a safe way to report the refusal."""
    from unittest.mock import Mock

    from lu_machinery.fleet import credit_lane
    from lu_machinery.review import closeout_cli
    from lu_machinery.review.target_resolution import ReviewTarget

    repo = mini_repo(tmp_path, monkeypatch)
    known = repo.commit(f"codex/{TASK}")
    helper = "claude-OldHelper"
    head = repo.commit(f"claude/{helper}")
    peer_record = store.record_path(helper)
    peer_record.parent.mkdir(parents=True, exist_ok=True)
    peer_record.write_text(json.dumps({
        "task_id": helper, "repository": REPO, "agent": "claude", "model": "claude-opus-5-6",
    }))
    placed.pr["headRefOid"] = head
    target = ReviewTarget("pr", repo.sha("origin/main"), head, ("docs/a.md",), 1, True, "PR", "main", "topic")
    monkeypatch.setattr(git, "resolve_repo", lambda key: (repo.root, {}))
    monkeypatch.setattr(closeout_cli, "resolve_review_target", lambda *a, **kw: target)
    monkeypatch.setattr(credit_lane, "read_routing_budget", lambda **kw: None)
    ssh = Mock(wraps=peer_relay._ssh)
    monkeypatch.setattr(peer_relay, "_ssh", ssh)
    code, output = peer_relay.review_call("review-resolve", {"repo": "machinery", "pr": 17, "head": head})
    result = json.loads(output)
    assert code == 1 and result["selected"] is None and result["reason_code"] == "AUTHOR_UNRESOLVED", result
    assert head in result["fail_closed_reason"] and helper in result["fail_closed_reason"]
    assert "coordinator" in result["fail_closed_reason"]
    assert known not in output and str(placed.tasks) not in output
    assert [call.args[1]["verb"] for call in ssh.call_args_list] == ["scope", "review-resolve"]


@pytest.mark.parametrize("record", ['{"repository":"other/project","agent":"claude","model":"claude-opus-5-6"}', "{"])
def test_foreign_or_unreadable_helper_record_still_refuses_review(tmp_path, monkeypatch, record):
    from tests.agent_runtime.test_authoring_review_feasibility import facts

    repo = mini_repo(tmp_path, monkeypatch)
    repo.commit("claude/helper")
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "helper.json").write_text(record)
    with pytest.raises(recorder.BranchFactsError, match="author task provenance"):
        facts(repo, tasks)

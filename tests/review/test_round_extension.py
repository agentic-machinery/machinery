"""Review budget extension behavior at the recorder and dispatch entry points."""

from __future__ import annotations

import json

import pytest

from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review import round_extension
from tests.agent_runtime.product_roots import agent_runtime_roots as agent_runtime_roots
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.review.record_support import (
    BRANCH,
    REPOSITORY,
    SHA,
    recorded_verdict,
    recorder_matcher,  # noqa: F401 - autouse publication scanner rules
    setup_record,
    write_task,
)

REASON = "Verify the fix for F2"
ARGS = ["extend-budget", "--repository", REPOSITORY, "--pr", "42", "--reason", REASON]
ROUNDS = ("1" * 40, "2" * 40, "3" * 40)
WORKER_MARKER = "LEARN_UKRAINIAN_DISPATCH_TASK_ID"


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
def test_cto_extension_admits_only_one_more_round(monkeypatch, tmp_path, capsys):
    """Defect classes: grants before the cap, extra-round refusal, and repeat grants bypassing the cap."""
    from lu_machinery.common import task_store_paths

    monkeypatch.delenv(WORKER_MARKER, raising=False)
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    monkeypatch.setenv("SESSION_SEAT", "cto")
    tasks, comments, calls = setup_record(monkeypatch, tmp_path, head=ROUNDS[-1])
    for filename in ("review-one.json", "review-one.result"):
        (tasks / filename).unlink()
    monkeypatch.setattr(task_store_paths, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(round_extension, "tasks_dir", lambda: tasks)
    run_json = recorder._run_json
    live_head = ROUNDS[-1]

    def read_pr(request, **kwargs):
        reply = run_json(request, **kwargs)
        if isinstance(request, list) and request[:3] == ["gh", "pr", "view"]:
            return {**reply, "headRefOid": live_head}
        return reply

    monkeypatch.setattr(recorder, "_run_json", read_pr)

    assert recorder.main(ARGS) == 1
    assert "REVIEW_EXTENSION_BELOW_CAP" in json.loads(capsys.readouterr().out)["refusal"]
    assert calls["posts"] == 0

    for index, head in enumerate(ROUNDS, start=1):
        task_id = f"round-{index}"
        write_task(tasks, task_id=task_id, pr=42, worktree_base_sha=head)
        comments.append(recorded_verdict(head, "CHANGES_REQUESTED", task_id=task_id))

    live_head = SHA
    with pytest.raises(recorder.RecordError, match=r"REVIEW_BUDGET_EXHAUSTED:.*budget is 3 rounds"):
        recorder.dispatch_budget_check(REPOSITORY, number=42, branch=BRANCH, head=live_head, task_root=tasks)
    write_task(tasks, pr=42)
    with pytest.raises(recorder.RecordError, match=r"REVIEW_BUDGET_EXHAUSTED:.*budget is 3 rounds"):
        recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")

    for filename in ("review-one.json", "review-one.result"):
        (tasks / filename).unlink()

    # The CTO can grant the round while the PR is still on its last charged head.
    live_head = ROUNDS[-1]
    expected = {
        "pr": 42, "comment_id": 1, "granted_at": "2026-09-23T13:00:00Z",
        "actor": "claude-cto", "reason": REASON, "additional_rounds": 1,
    }
    assert recorder.main(ARGS) == 0
    assert json.loads(capsys.readouterr().out) == {**expected, "comment": "posted"}
    assert recorder.main(ARGS) == 0
    assert json.loads(capsys.readouterr().out) == {**expected, "comment": "existing"}
    assert recorder.main([*ARGS[:-1], "Try a second extension"]) == 1
    assert "REVIEW_EXTENSION_ALREADY_RECORDED" in json.loads(capsys.readouterr().out)["refusal"]
    assert calls["posts"] == 1

    live_head = SHA
    budget = recorder.dispatch_budget_check(REPOSITORY, number=42, branch=BRANCH, head=live_head, task_root=tasks)
    assert (budget["budget"], budget["rounds_used"], budget["final_round"]) == (4, 3, True)
    write_task(tasks, pr=42)
    verdict = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    grant = {key: value for key, value in expected.items() if key != "pr"}
    assert verdict["review_round_extension"] == budget["review_round_extension"] == grant
    assert recorder._fully_approved(comments, SHA, "fleet")

    # A retry at round four reuses that head. A fifth head cannot use the grant again.
    assert recorder.dispatch_budget_check(REPOSITORY, number=42, branch=BRANCH, head=live_head, task_root=tasks) is None
    live_head = "5" * 40
    with pytest.raises(recorder.RecordError, match=r"REVIEW_BUDGET_EXHAUSTED:.*budget is 4 rounds"):
        recorder.dispatch_budget_check(REPOSITORY, number=42, branch=BRANCH, head=live_head, task_root=tasks)
    assert calls == {"posts": 2, "statuses": 1}


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
def test_superseding_pr_starts_with_fresh_rounds_on_same_branch(monkeypatch, tmp_path):
    """Defect class: the predecessor's capped rounds are charged to a new PR."""
    tasks, comments, _ = setup_record(monkeypatch, tmp_path)
    write_task(tasks, pr=42)
    prior_comments = []
    for index, head in enumerate(ROUNDS, start=1):
        task_id = f"prior-{index}"
        write_task(tasks, task_id=task_id, pr=41, worktree_base_sha=head)
        prior_comments.append(recorded_verdict(head, "CHANGES_REQUESTED", task_id=task_id))

    run_json = recorder._run_json

    def pr_with_predecessor(request, **kwargs):
        if isinstance(request, list) and request[:3] == ["gh", "pr", "view"]:
            if request[3] == "41":
                return {"number": 41, "headRefName": BRANCH, "state": "CLOSED"}
            return {**run_json(request, **kwargs), "body": "Supersedes #41"}
        return run_json(request, **kwargs)

    monkeypatch.setattr(recorder, "_run_json", pr_with_predecessor)
    monkeypatch.setattr(
        recorder.GitHubAdapter, "comments",
        lambda _self, _repo, number: list(prior_comments if number == 41 else comments),
    )
    budget = recorder.budget_check(REPOSITORY, 42, task_root=tasks)
    assert (budget["rounds_used"], budget["budget"], budget["final_round"]) == (0, 3, False)
    assert recorder.dispatch_budget_check(REPOSITORY, number=42, branch=BRANCH, head=SHA, task_root=tasks) is None
    verdict = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert verdict["verdict"] == "APPROVED" and verdict["head"] == SHA


def test_dispatched_worker_cannot_grant_round_even_with_cto_seat_in_environment(monkeypatch, capsys):
    """Defect class: a dispatched worker inherits CTO environment variables and grants itself a round."""
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv(WORKER_MARKER, "worker")

    assert recorder.main(ARGS) == 1
    assert json.loads(capsys.readouterr().out)["refusal"].startswith("CTO_CALLER_REQUIRED:")


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        ({"user": {"login": "contributor"}}, False),
        ({"author_association": "CONTRIBUTOR"}, False),
        ({"updated_at": "2026-09-23T13:01:00Z"}, True),
        ({"created_at": None, "updated_at": None}, True),
    ],
    ids=["foreign-login", "untrusted-association", "edited", "missing-timestamp"],
)
def test_untrusted_or_changed_extension_cannot_raise_cap(change, refused):
    """Defect class: foreign, edited, or unverifiable comments add a review round."""
    stamp = "2026-09-23T13:00:00Z"
    comment = {
        "id": 42, "body": round_extension._body(REPOSITORY, 42, REASON), "user": {"login": "fleet"},
        "author_association": "MEMBER", "created_at": stamp, "updated_at": stamp, **change,
    }
    if refused:
        with pytest.raises(ValueError, match="REVIEW_EXTENSION_INVALID:"):
            round_extension.read_extension([comment], "fleet", repository=REPOSITORY, pr=42)
    else:
        assert round_extension.read_extension([comment], "fleet", repository=REPOSITORY, pr=42) is None


@pytest.mark.parametrize("verb", ["pr-comment", "issue-comment-json", "comment-edit"])
def test_plain_publisher_comment_cannot_forge_cto_extension(verb, synthetic_opsec):
    """Defect class: the shared GitHub login lets a plain comment bypass CTO-only round grants."""
    from lu_machinery.opsec.prepublish import PublishBlocked
    from lu_machinery.publish import github

    target = {"comment_id": 42} if verb == "comment-edit" else {"number": 42}
    with pytest.raises(PublishBlocked, match="REVIEW_ROUND_EXTENSION_MARKER_REFUSED"):
        github.publish(
            verb, repo="unit/public", body=round_extension._body(REPOSITORY, 42, REASON), **target,
            runner=lambda *_args, **_kwargs: pytest.fail("the forged grant reached GitHub"),
        )

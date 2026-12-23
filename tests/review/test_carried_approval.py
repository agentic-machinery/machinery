"""A clean update from the default branch keeps a PR's approval and costs no review round (#3319, AC-02)."""

from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from lu_machinery.dispatcher.git import review_budget_lock
from lu_machinery.orchestration.integration_sweep import lookup_verdict, parse_marker
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review import repair_round
from lu_machinery.review.review_lineage import check_lineage, dispatched_rounds, lineage_runs
from tests.review.record_support import (
    BRANCH,
    REPOSITORY,
    facts_for,
    recorded_verdict,
    recorder_matcher,  # noqa: F401 - autouse publication scanner rules
    setup_record,
    write_task,
)
from tests.review.test_capability_charge import budget_merge_repo  # noqa: F401 - real Git objects

TASK = "review-one"


@pytest.fixture
def carry(budget_merge_repo, monkeypatch, tmp_path):  # noqa: F811 - the imported fixture
    """The recorder over a real repository whose PR head and default branch a test moves."""
    repo, git, commit, files, root, approved, _same_file, _candidate = budget_merge_repo
    base = commit(files(0, 0, "base update\n"), root)
    candidate = commit(files(1, 0, "base update\n"), approved, base)
    git("symbolic-ref", "HEAD", "refs/heads/main")
    git("update-ref", "refs/heads/main", base)
    git("remote", "add", "origin", str(repo))
    tasks, comments, calls = setup_record(monkeypatch, tmp_path)
    write_task(tasks, task_id=TASK, worktree_base_sha=approved, review_base_sha=root, pr=42, require_review_verdict=True)
    heads = [approved]
    monkeypatch.setattr(recorder, "_review_repository_root", lambda *_a, **_k: repo)
    monkeypatch.setattr(recorder, "_pr", lambda *_a: {
        "number": 42, "headRefOid": heads[-1], "headRefName": BRANCH, "state": "OPEN",
    })
    monkeypatch.setattr(
        recorder, "pr_review_facts", lambda *_a, head_sha, **_k: replace(facts_for({"xai"}), head_sha=head_sha))

    files_and_tier = [[{"filename": "data.json", "status": "modified"}], "medium"]
    monkeypatch.setattr(recorder, "_pr_files_and_tier", lambda *_a: tuple(files_and_tier))
    monkeypatch.setattr(recorder, "_learner_content", lambda paths, **_k: "lesson.md" in paths)

    def record():
        return recorder.record(TASK, pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")

    class Case:
        pass

    case = Case()
    case.__dict__.update(
        git=git, commit=commit, files=files, root=root, approved=approved, base=base, candidate=candidate,
        tasks=tasks, comments=comments, calls=calls, heads=heads, files_and_tier=files_and_tier, record=record,
    )
    return case


def test_a_clean_update_keeps_the_approval_and_opens_no_round(carry):
    """Defect class: an update from main loses the approval, or its head is charged as a reviewed head."""
    assert "carried_from" not in carry.record()
    carry.heads.append(carry.candidate)
    result = carry.record()
    assert (result["verdict"], result["head"], result["carried_from"]) == ("APPROVED", carry.candidate, carry.approved)
    assert lookup_verdict(carry.comments, carry.candidate, "fleet").state == "APPROVED"
    assert carry.record()["comment"] == "existing"
    assert carry.calls["posts"] == 2

    # One reviewed head is on record: the budget, the round number and the lineage all read one round.
    runs = lineage_runs(carry.tasks, repository=REPOSITORY, number=42, branch=BRANCH)
    assert set(dispatched_rounds(runs=runs, comments=carry.comments, login="fleet")) == {carry.approved}
    fresh = "f" * 40
    assert recorder.review_round_of(carry.comments, "fleet", fresh) == 2
    assert recorder.require_review_round_within_budget(carry.comments, fresh, "fleet", budget=2, pr=42) == {}
    with pytest.raises(recorder.RecordError, match="REVIEW_BUDGET_EXHAUSTED"):
        recorder.require_review_round_within_budget(carry.comments, fresh, "fleet", budget=1, pr=42)
    assert check_lineage(
        runs=runs, comments=carry.comments, login="fleet", approved=carry.candidate, low_tier=False) == ["openai"]


def test_a_carried_approval_is_the_base_of_no_other_one(carry):
    """Defect class: approvals chain over several updates, or a carried head frees a later merge from its round."""
    carry.record()
    carry.heads.append(carry.candidate)
    carry.record()
    newer = carry.commit(carry.files(0, 0, "later update\n"), carry.base)
    carry.git("update-ref", "refs/heads/main", newer)
    second = carry.commit(carry.files(1, 0, "later update\n"), carry.candidate, newer)
    carry.heads.append(second)
    with pytest.raises(recorder.RecordError, match=NOT_A_CLEAN_UPDATE):
        carry.record()
    proven = []
    recorder.budget_exempt_heads(
        carry.comments, second, "fleet", prove=lambda anchor, head: proven.append((anchor, head)) or [newer])
    assert proven == [(carry.approved, second)]
    # The same newer main merged onto the reviewed head itself is one clean update again.
    carry.heads.append(carry.commit(carry.files(1, 0, "later update\n"), carry.approved, newer))
    assert carry.record()["carried_from"] == carry.approved


@pytest.mark.parametrize("onto", ["approved", "candidate"])
@pytest.mark.parametrize("change", ["conflict", "ci fix", "ci fix of the carried head"])
def test_a_repair_round_after_a_carried_approval_starts_from_the_reviewed_head(carry, monkeypatch, tmp_path, onto, change):
    """Defect class: the carried approval counts as its seat's latest review, so no repair round is ever admitted."""
    carry.record()
    carry.heads.append(carry.candidate)
    carry.record()
    parent = getattr(carry, onto)
    if change == "conflict":
        newer = carry.commit(carry.files(3, 0, "base update\n"), carry.base)
        carry.git("update-ref", "refs/heads/main", newer)
        head = carry.commit(carry.files(4, 0, "base update\n"), parent, newer)
    else:
        head = carry.commit(carry.files(2, 0, "base update\n" if onto == "candidate" else "original\n"), parent)
    failed = carry.candidate if change == "ci fix of the carried head" else carry.approved
    monkeypatch.setattr(repair_round, "required_workflows", lambda _repository: [".github/workflows/ci-gate.yml"])
    github = repair_round.GitHubReads(
        failed_runs=lambda sha: [{
            "id": 1, "head_sha": failed, "event": "pull_request", "conclusion": "failure",
            "path": ".github/workflows/ci-gate.yml",
        }] if sha == failed else [],
        queue_runs=list, commit_tree=lambda _: None, closing_issues=list,
    )

    def admit():
        return repair_round.admit_repair_round(
            repository=REPOSITORY, number=42, branch=BRANCH, head=head, comments=carry.comments, login="fleet",
            task_root=carry.tasks, repo_root=recorder._review_repository_root(), receipt_root=tmp_path / "receipts",
            github=github,
        )

    if change == "ci fix of the carried head":
        with pytest.raises(repair_round.RepairRefused, match="no failed CI run is tied to the approved head"):
            admit()
        return
    receipt = admit()
    assert (receipt["approved_head"], receipt["approved_seats"]) == (carry.approved, ["openai"])
    assert receipt["class"] == (repair_round.CONFLICT_RESOLUTION if change == "conflict" else repair_round.CI_FIX)


def _moved_head(carry, change):
    """One way a head can differ from a clean update of the reviewed one."""
    commit, files, approved, base = carry.commit, carry.files, carry.approved, carry.base
    if change == "own commit":
        return commit(files(2, 0), approved)
    if change == "edit in the merge":
        return commit(files(2, 0, "base update\n"), approved, base)
    if change == "commit before the merge":
        return commit(files(2, 0, "base update\n"), commit(files(2, 0), approved), base)
    if change == "merge of another branch":
        return commit(files(1, 0, "base update\n"), approved, commit(files(0, 0, "base update\n"), carry.root, base))
    if change == "main took the change":
        same = commit(files(1, 0, "base update\n"), base)
        carry.git("update-ref", "refs/heads/main", same)
        return commit(files(1, 0, "base update\n"), approved, same)
    if change == "main changed another part of a file of the PR":
        other = commit(files(0, 1), carry.root)
        carry.git("update-ref", "refs/heads/main", other)
        return commit(files(1, 1), approved, other)
    assert change == "rebase"
    return commit(files(1, 0, "base update\n"), base)


NOT_A_CLEAN_UPDATE = "it is not one clean merge of the default branch"


@pytest.mark.parametrize("change,reason", [
    ("own commit", NOT_A_CLEAN_UPDATE),
    ("edit in the merge", NOT_A_CLEAN_UPDATE),
    ("commit before the merge", NOT_A_CLEAN_UPDATE),
    ("merge of another branch", NOT_A_CLEAN_UPDATE),
    ("rebase", NOT_A_CLEAN_UPDATE),
    ("main took the change", "own diff changed"),
    ("main changed another part of a file of the PR", "touches a file of the PR"),
])
def test_any_other_moved_head_needs_a_new_review(carry, change, reason):
    """Defect class: an approval is carried to content its reviewer never read."""
    carry.record()
    carry.heads.append(_moved_head(carry, change))
    with pytest.raises(recorder.RecordError, match=f"PR head moved since review.*{reason}"):
        carry.record()
    assert carry.calls["posts"] == 1


def test_the_reviewed_diff_counts_from_the_base_of_the_review(carry):
    """Defect class: main takes in a part of the reviewed range, and its files drop out of the comparison."""
    shared = carry.commit(carry.files(0, 0, "shared\n"), carry.root)
    reviewed = carry.commit(carry.files(1, 0, "shared\n"), shared)
    write_task(carry.tasks, task_id=TASK, worktree_base_sha=reviewed, review_base_sha=carry.root, pr=42,
               require_review_verdict=True)
    carry.heads.append(reviewed)
    carry.record()
    absorbed = carry.commit(carry.files(0, 0, "shared\n"), carry.root, shared)
    newer = carry.commit(carry.files(0, 0, "changed again\n"), absorbed)
    carry.git("update-ref", "refs/heads/main", newer)
    carry.heads.append(carry.commit(carry.files(1, 0, "changed again\n"), reviewed, newer))
    with pytest.raises(recorder.RecordError, match="own diff changed"):
        carry.record()


@pytest.mark.parametrize("base", [None, "main"])
def test_a_review_without_a_recorded_base_is_not_carried(carry, base):
    """Defect class: a review from before the base was recorded is compared with a base nobody read."""
    write_task(carry.tasks, task_id=TASK, worktree_base_sha=carry.approved, review_base_sha=base, pr=42,
               require_review_verdict=True)
    carry.record()
    carry.heads.append(carry.candidate)
    with pytest.raises(recorder.RecordError, match="no merge base on record"):
        carry.record()


def test_no_review_can_start_while_an_approval_is_carried(carry, monkeypatch):
    """Defect class: a review dispatched after the lineage check runs beside the carried approval."""
    carry.record()
    carry.heads.append(carry.candidate)
    outcomes = []

    def dispatch():
        try:
            with review_budget_lock(REPOSITORY, tasks_root=carry.tasks, timeout=0):
                outcomes.append("started")
        except TimeoutError:
            outcomes.append("waits")

    def beside(function):
        def call(*args, **kwargs):
            other = threading.Thread(target=dispatch)
            other.start()
            other.join(30)
            return function(*args, **kwargs)
        return call

    monkeypatch.setattr(recorder, "_require_approval_to_carry", beside(recorder._require_approval_to_carry))
    monkeypatch.setattr(recorder, "_post_comment", beside(recorder._post_comment))
    assert carry.record()["carried_from"] == carry.approved
    assert outcomes == ["waits", "waits"]
    dispatch()
    assert outcomes[-1] == "started"


@pytest.mark.parametrize("kind", ["high tier", "unknown tier", "learner content", "critical path", "high risk review"])
def test_a_high_tier_critical_or_learner_change_needs_a_new_review(carry, monkeypatch, kind):
    """Defect class: an update carries an approval of a change whose tier always needs a fresh read."""
    if kind == "high risk review":
        write_task(carry.tasks, task_id=TASK, worktree_base_sha=carry.approved, review_base_sha=carry.root, pr=42,
                   require_review_verdict=True, review_risk="high")
    carry.record()
    carry.heads.append(carry.candidate)
    if kind == "high tier":
        carry.files_and_tier[1] = "high"
    elif kind == "unknown tier":
        carry.files_and_tier[1] = None
    elif kind == "learner content":
        carry.files_and_tier[0] = [{"filename": "lesson.md", "status": "modified"}]
    elif kind == "critical path":
        monkeypatch.setattr(recorder, "_critical_review", lambda *_a: True)
    with pytest.raises(recorder.RecordError, match="is never carried"):
        carry.record()
    assert carry.calls["posts"] == 1


@pytest.mark.parametrize("status,reason", [("running", "is not terminal"), ("done", "verdict is unpublished")])
def test_an_unsettled_review_of_the_pr_stops_the_carry(carry, status, reason):
    """Defect class: an approval moves on while another review of the PR is open or was never published."""
    carry.record()
    write_task(carry.tasks, task_id="review-two", worktree_base_sha=carry.candidate, pr=42, status=status,
               require_review_verdict=True, started_at="2026-09-23T12:30:00.000001+00:00")
    carry.heads.append(carry.candidate)
    with pytest.raises(recorder.RecordError, match=f"PR head moved since review.*{reason}"):
        carry.record()


@pytest.mark.parametrize("prior,reason", [
    ("none", "this review has no approval on record"),
    ("another review", "this review has no approval on record"),
    ("rejected too", "PR head moved since review.*"),
])
def test_only_a_standing_approval_of_this_review_is_carried(carry, prior, reason):
    """Defect class: an unrecorded, foreign or contested approval reaches the updated head."""
    if prior == "another review":
        carry.comments.append(recorded_verdict(carry.approved, "APPROVED"))
    elif prior == "rejected too":
        carry.record()
        carry.comments.append(recorded_verdict(carry.approved, "CHANGES_REQUESTED"))
    posts = carry.calls["posts"]
    carry.heads.append(carry.candidate)
    with pytest.raises(recorder.RecordError, match=reason):
        carry.record()
    assert carry.calls["posts"] == posts


def test_a_carried_marker_must_match_its_readable_line_and_be_an_approval():
    """Defect class: an altered or rejecting record passes as a carried approval."""
    fields = dict(sha="c" * 40, task_id=TASK, started="2026-09-23T12:00:00.000001+00:00", model="claude-opus-5-5",
                  family="anthropic", reply="VERDICT: APPROVED")
    body = recorder.build_comment(**fields, verdict="APPROVED", carried_from="a" * 40)
    assert parse_marker(body)["carried_from"] == "a" * 40
    assert parse_marker(body.replace(f"Carried from: {'a' * 40}\n", "")) is None
    assert parse_marker(body.replace(f"Carried from: {'a' * 40}", f"Carried from: {'b' * 40}")) is None
    assert parse_marker(body.replace(f" carried_from={'a' * 40}", "")) is None
    assert parse_marker(body.replace("APPROVED", "CHANGES_REQUESTED")) is None
    with pytest.raises(recorder.RecordError, match="only a cross-family approval"):
        recorder.build_comment(**fields, verdict="CHANGES_REQUESTED", carried_from="a" * 40)

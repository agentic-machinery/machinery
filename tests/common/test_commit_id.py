"""Full Git object IDs through the worker, review, landing and cleanup path (#3888)."""

import json
import re
import subprocess
from functools import partial
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from lu_machinery.ai_agent_bridge import _gemini_review
from lu_machinery.common.repo_root import machinery_path, machinery_root
from lu_machinery.dispatcher import git
from lu_machinery.opsec import git_push, prepublish
from lu_machinery.orchestration import execution_safe_git, integration_sweep, merge_closeout, task_lifecycle
from lu_machinery.publish import github
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review import review_lineage, security_paths, target_resolution
from tests.dispatcher.test_real_run import World
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.opsec_fixtures import CATALOG, recorded_approval
from tests.publish.test_guard_pr_merge import _load_hook
from tests.publish.test_pr_create_guards import _make_runner

REPO = "unit/public"
BRANCH = "claude/sha256-test"


class Sha256World(World):
    @staticmethod
    def git(cwd, *args):
        if args[0] == "init":
            args = ("init", "--object-format=sha256", *args[1:])
        return World.git(cwd, *args)


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
def test_sha256_worker_head_survives_review_direct_landing_and_closeout(tmp_path, monkeypatch):
    """A SHA-1-only reader can strand a pushed branch or lose its exact-head approval."""
    world = Sha256World(tmp_path / "host")
    # A 40-digit pin is syntactically valid, but here Git would expand it to a different object name.
    prefix = world.git(world.repo, "rev-parse", "HEAD")[:40]
    refused = world.dispatch("prefix-test", "--mode", "workspace-write", "--pinned-head", prefix, "--dry-run")
    assert refused.returncode == 2 and "pinned head" in refused.stderr
    order = world.dispatch("sha256-test", "--mode", "workspace-write")
    assert order.returncode == 0, order.stderr
    task, nonce = order.stdout.splitlines()
    result = world.python("-m", "lu_machinery.dispatch", "wait", task, "--run-nonce", nonce, "--timeout", "45")
    assert result.returncode == 0, result.stdout + result.stderr
    head = world.git(world.origin, "rev-parse", BRANCH)
    assert len(head) == 64 and world.git(world.origin, "rev-parse", head + "^") == world.main
    assert world.git(world.origin, "show", head + ":delivered.txt") == "delivered"
    record = json.loads((world.tasks / f"{task}.json").read_text())
    assert record["credited_commits"] == [head]
    assert record["worktree_disposition"] == "removed" and not Path(record["worktree_path"]).exists()
    repo = world.repo
    with monkeypatch.context() as patch:
        # Select the isolated transport on a local origin, without any real credential.
        patch.setattr(execution_safe_git, "verification_credentials", lambda remote: ["credential.helper="])
        fetched = execution_safe_git.run_git(["fetch", "--no-tags", "origin"], cwd=repo, profile="remote",
                                              capture_output=True, text=True)
        assert fetched.returncode == 0, fetched.stderr
        assert world.git(repo, "rev-parse", f"origin/{BRANCH}") == head
    url = f"https://github.com/{REPO}.git"
    world.git(repo, "config", f"url.{world.origin}.insteadOf", url)
    world.git(repo, "remote", "set-url", "origin", url)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.delenv("AGENT_NO_MERGE", raising=False)
    monkeypatch.setattr(prepublish, "catalog", lambda: CATALOG)
    create, _ = _make_runner(issues={(REPO, 2): {"number": 2, "state": "open"}})
    created = github.publish("pr-create", repo=REPO, base="main", head=BRANCH, title="Deliver file",
                             body="Refs #2", runner=create, capture_output=True, text=True)
    number = int(created.stdout.strip().split("/")[-1])
    pr = {
        "number": number, "url": created.stdout.strip(), "state": "OPEN", "headRefName": BRANCH,
        "headRefOid": head, "baseRefName": "main", "baseRefOid": world.main, "isCrossRepository": False,
        "isDraft": False, "mergeStateStatus": "CLEAN", "isMergeQueueEnabled": False, "isInMergeQueue": False,
        "id": "PR_node", "title": "Deliver file", "viewerMergeHeadlineText": "Deliver file", "viewerMergeBodyText": "",
        "statusCheckRollup": [{"__typename": "CheckRun", "name": "CI Gate", "workflowName": "CI",
                               "status": "COMPLETED", "conclusion": "SUCCESS"}],
    }
    comments = []
    statuses = {}

    def send(args, **kwargs):
        def reply(data):
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

        if args[:3] == ["gh", "pr", "view"]:
            return reply(pr)
        if args[:3] == ["gh", "pr", "checks"]:
            return reply([{"name": "CI Gate", "bucket": "pass", "workflow": "CI"}])
        if args[:3] == ["gh", "pr", "merge"]:
            assert "--squash" in args and "--match-head-commit=" + head in args
            tree = world.git(world.origin, "rev-parse", head + "^{tree}")
            merged = world.git(world.origin, "commit-tree", tree, "-p", world.main, "-m", "Deliver file")
            world.git(world.origin, "update-ref", "refs/heads/main", merged, world.main)
            pr["state"] = "MERGED"
            return reply({})
        if args[:4] == ["gh", "api", "--method", "POST"]:
            body = json.loads(Path(args[args.index("--input") + 1]).read_text())
            if args[4] == "graphql":
                assert not body["query"].startswith("mutation")
                labels = {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}}
                return reply({"data": {"repository": {"pullRequest": {**pr, "labels": labels}}}})
            if args[4].endswith("/comments"):
                comments.append({**recorded_approval(head), "body": body["body"]})
                return reply(comments[0])
            if "/statuses/" in args[4]:
                statuses[args[4].split("/")[-1]] = body["state"]
                return reply({})
        if args[:4] == ["gh", "api", "--method", "GET"]:
            if "/issues/comments/" in args[4]:
                return reply(comments[0])
            if "/comments" in args[4]:
                return reply([comments])
            if "/files" in args[4]:
                return reply([[{"filename": "delivered.txt", "status": "added"}]])
            if args[4].startswith("user"):
                return reply({"login": "unit"})
        if args[:2] == ["gh", "api"] and pr["state"] == "MERGED":
            row = {"number": number, "merged_at": "2026-10-29T11:00:00Z", "state": "closed",
                   "head": {"ref": BRANCH, "sha": head}, "base": {"repo": {"full_name": REPO}}}
            return reply([[row]] if "--paginate" in args else row)
        raise AssertionError(args)

    monkeypatch.setattr(target_resolution, "_run_gh", lambda args, cwd: send(["gh", *args]))
    target = target_resolution.resolve_pr_target(repo, number)
    assert (target.base_sha, target.head_sha, target.changed_paths) == (world.main, head, ("delivered.txt",))
    assert security_paths.git_changed_paths(repo, world.main, head) == target.changed_paths
    comment = recorder.build_comment(sha=target.head_sha, task_id="review-one", started="2026-10-29T10:00:00.000001+00:00",
                                     verdict="APPROVED", model="gpt-6.2-sol", family="openai", reply="VERDICT: APPROVE")
    monkeypatch.setattr(recorder, "request_run", partial(github.request_run, runner=send))
    posted = recorder._post_verdict(REPO, number, comment, "unit")
    publication, error = recorder.publication_of(REPO, number, posted)
    assert publication and publication["head"] == head, error
    assert integration_sweep.lookup_verdict([posted], head, "unit").state == "APPROVED"
    assert integration_sweep.lookup_verdict([posted], head[:40], "unit").state != "APPROVED"
    recorder.post_commit_status(repository=REPO, head_sha=head, state="success", context=recorder.DEFAULT_STATUS_CONTEXT,
                                description="Approved", runner=send)
    assert statuses == {head: "success"}
    guard = _load_hook()
    assert guard._bound_states(str(number), REPO, None, lambda: pr, pr) == ([], [], 1)
    assert guard._bound_states(str(number), REPO, None, lambda: pr, {**pr, "headRefOid": world.main}) is None
    github.publish("pr-merge", repo=REPO, number=number, match_head=head, expect_queue="false", runner=send)
    assert world.git(world.origin, "show", "main:delivered.txt") == "delivered"
    monkeypatch.setattr(merge_closeout, "_run_gh", send)
    monkeypatch.setattr(merge_closeout.rw, "_run_gh", send)
    closed = merge_closeout.run_merge_closeout(repo, number, repo=REPO, apply=True)
    assert closed.ok and closed.pr.head_sha == head, closed.errors
    assert not world.git(world.origin, "branch", "--list", BRANCH)
    assert not world.git(repo, "branch", "--list", BRANCH)


def test_review_does_not_replace_a_malformed_pin_with_the_live_pr_head(tmp_path, monkeypatch):
    """Re-resolving a malformed pin can silently send another revision for review."""
    head = "b" * 64
    monkeypatch.setattr(_gemini_review, "resolve_same_repo_pr_head", lambda *a, **kw: (BRANCH, head))
    monkeypatch.setattr(_gemini_review, "list_commit_changed_paths", lambda *a, **kw: ["lesson.md"])
    for pin in ("", head[:41], head.upper(), head + "\n"):
        observed = []
        error = _gemini_review.gemini_pr_or_branch_content_error(
            pr_number=1, branch=BRANCH, repo_root=str(tmp_path), head_sha=pin, head_out=observed,
        )
        assert error and not observed


def test_review_branch_refuses_abbreviations_even_if_git_can_expand_them(tmp_path, monkeypatch):
    """An abbreviated review base must not pass as the exact advertised commit."""
    Sha256World.git(tmp_path, "init", "-q")
    World.git(tmp_path, "commit", "--allow-empty", "-qm", "base")
    head = World.git(tmp_path, "rev-parse", "HEAD")
    monkeypatch.setattr(git, "publish_start", lambda *a, **kw: (head, "origin"))
    assert git.review_branch_start(tmp_path, {}, BRANCH, "review", base=head) == head
    for pin in (head[:41], head[:63], head.upper(), head + "a"):
        with pytest.raises(ValueError, match=r"^read_only_branch_base_mismatch:"):
            git.review_branch_start(tmp_path, {}, BRANCH, "review", base=pin)


def test_verdict_round_trip_keeps_distinct_sha256_history_with_the_same_sha1_prefix():
    """Dropping the last 24 digits would collapse two distinct commits in the recorded history."""
    head, other = "a" * 64, "a" * 40 + "b" * 24
    comment = recorder.build_comment(
        sha=head, task_id="review-one", started="2026-10-29T10:00:00.000001+00:00",
        verdict="APPROVED", model="gpt-6.2-sol", family="openai", reply="VERDICT: APPROVE",
        review_mode="red_team", unknown_history=[head, other],
    )
    marker = recorder.parse_marker(comment)
    assert marker and marker["sha"] == head and tuple(marker["unknown_history"]) == (head, other)


def test_status_and_landing_reject_short_mixed_case_and_intermediate_ids():
    """Neither an abbreviation nor a 41–63 digit prefix may bind a status or a merge."""
    for verb, field, fields in (
        ("pr-merge", "match_head", {"number": 1}),
        ("commit-status", "sha", {"state": "success", "context": "review", "description": "Approved"}),
    ):
        for invalid in ["a" * n for n in range(66) if n not in (40, 64)] + ["A" * 40, "g" * 64, "a" * 64 + "\n"]:
            with pytest.raises(prepublish.PublishBlocked):
                github._validate(verb, {**fields, field: invalid})
        for valid in ("a" * 40, "b" * 64):
            github._validate(verb, {**fields, field: valid})


def test_delivery_readers_do_not_reintroduce_local_commit_width_checks():
    """Catch another SHA-1-only reader even on a delivery branch the fixture did not take."""
    package = machinery_root()
    readers = [machinery_path("agents_extensions/shared/hooks/guard-pr-merge.py")]
    for folder in ("ai_agent_bridge", "dispatcher", "publish", "review"):
        readers.extend((package / folder).rglob("*.py"))
    readers.extend(package / path for path in (
        "api/model_stats_rows.py", "common/github_client.py", "fleet/sibling_git.py", "opsec/git_push.py", "orchestration/execution_safe_git.py",
        "orchestration/integration_sweep.py", "orchestration/lifecycle_observation.py", "orchestration/merge_closeout.py",
        "orchestration/pr_ownership.py", "orchestration/task_lifecycle.py", "orchestration/worktree_git.py",
    ))
    # Separate contracts for workflow inputs, release proofs, queue branches, security alert dismissal, external drafts and hosts.
    off_path = {"contract_canary.py", "hands_serve.py", "lineage.py"}
    width = re.compile(r"\[(?:0-9a-f|a-f0-9)(?:A-F)?\]\{\{?40\}|len\([^)]+\)\s*[!=]=\s*40\b")
    copies = []
    for path in readers:
        if path.name in off_path:
            continue
        scope = ""
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if line.startswith("def "):
                scope = line.split("(", 1)[0].removeprefix("def ")
            if path.name == "github.py" and line.startswith("_WORKFLOW_SHA ="):
                continue
            if path.name == "github.py" and scope in {
                "_workflow_input_schema",
                "_validate_open_pr", "_open_pr_instance_matches_head", "_external_ready",
            }:
                continue
            if path.name == "model_stats_rows.py" and line.startswith("_GIT_HEAD_SHA ="):  # CI dashboard
                continue
            if width.search(line) and "gh-readonly-queue/" not in line:
                copies.append(f"{path.relative_to(package.parent)}:{i}")
    assert not copies, copies


def test_review_and_lifecycle_accept_git_ids_without_shortening_evidence_digests(tmp_path):
    """The persisted commit and review pins support both formats. Evidence digests stay SHA-256."""
    schema = machinery_path("schemas/task-lifecycle.v1.schema.json")
    subject = Draft202012Validator(json.loads(schema.read_text())["$defs"]["subject"])
    for invalid in ("a" * 63, "a" * 64 + "\n", "a" * 40 + "\n"):
        assert not subject.is_valid({"repository": REPO, "issue": 2, "pr": 1, "commit": invalid})
    for head in ("a" * 64, "b" * 40):
        subject.validate({"repository": REPO, "issue": 2, "pr": 1, "commit": head})
        review_lineage._require_record_shape("example", {"worktree_base_sha": head, "pinned_head": head})
        proof = {"receipt_path": str(tmp_path / "receipt"), "target_sha": head,
                 "receipt_sha256": "sha256:" + "d" * 64, "input_sha256": "e" * 64}
        assert task_lifecycle._validate_behavior_proof_reference_shape({"behavior_proof_receipt": proof}) == proof
    with pytest.raises(review_lineage.LineageRefused):
        review_lineage._require_record_shape("example", {"result_sha256": "a" * 40})
    with pytest.raises(task_lifecycle.LifecycleError):
        task_lifecycle._validate_behavior_proof_reference_shape({"behavior_proof_receipt": {**proof, "input_sha256": "e" * 40}})


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
def test_push_scan_does_not_exclude_history_on_a_sha256_prefix(tmp_path, monkeypatch):
    """Git will resolve a 40-digit abbreviation in a SHA-256 repository. It cannot prove a public head."""
    monkeypatch.setattr(prepublish, "catalog", lambda: CATALOG)
    Sha256World.git(tmp_path, "init", "-q")
    World.git(tmp_path, "commit", "--allow-empty", "-qm", "base")
    head = World.git(tmp_path, "rev-parse", "HEAD")
    repo = git_push.Repository("git", {}, options=("-C", str(tmp_path)))

    def public_head(oid):
        def read(args, **kwargs):
            data = {"full_name": REPO, "default_branch": "main"} if args[-1] == f"repos/{REPO}" else {"sha": oid}
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

        client = git_push.CanonicalPublicRepository("github.com/" + REPO, {}, runner=read)
        return git_push.public_history(repo, client, repo.object_format())

    assert public_head(head) == (head, "present")
    assert public_head(head[:40])[1] != "present"

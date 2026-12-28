"""Behavioral proof for rerun safeguards and recovery-free queue admission."""

from __future__ import annotations

import io
import json
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
import yaml

from lu_machinery import release_cut
from lu_machinery.opsec import prepublish as gate
from lu_machinery.orchestration import merge_queue_keeper as keeper
from lu_machinery.publish import github as pub
from lu_machinery.review import release_proof
from lu_machinery.review.record_cf_verdict import build_comment
from tests.opsec_fixtures import CATALOG

HEAD = "a" * 40
NEW_HEAD = "b" * 40
TESTED = "c" * 40


def evidence(head=HEAD):
    return {
        "pr": 42,
        "head": head,
        "run_id": 123,
        "job_ids": [456],
        "tested_sha": TESTED,
        "queue_group_diff": {"base_sha": "d" * 40, "head_sha": TESTED, "paths": ["lu_machinery/earlier-pr.py", "lu_machinery/this-pr.py"]},
        "failure_evidence": "Job log confirms runner checkout failure",
        "unrelated_to_diff": "Failure precedes execution of changed code",
    }


class Transport:
    def __init__(self):
        self.head = HEAD
        self.proof = evidence()
        self.approved = True
        self.review_status = False
        self.attempt = 1
        self.status = "completed"
        self.conclusion = "failure"
        self.event = "merge_group"
        self.failed_ids = [456]
        self.removed = True
        self.future_commit = False
        self.removal_head = HEAD
        self.removal_date = "2026-10-09T11:00:00Z"
        self.removal_failure = False
        self.removal_history = None
        self.removal_page_size = 100
        self.removal_reason = "removed by actor"
        self.timeline_count = None
        self.removal_reads = []
        self.pushes = []
        self.associations = None
        self.proof_login = "driver"
        self.proof_association = "MEMBER"
        self.sibling_proofs = []
        self.failure = False
        self.moved = False
        self.pull_reads = 0
        self.writes = []
        self.queued = False
        self.files = [[{"filename": "lu_machinery/example.py", "status": "modified"}]]
        self.compare_rows = {"base_commit": {"sha": "d" * 40}, "merge_base_commit": {"sha": "d" * 40}, "status": "ahead", "files": [{"filename": "lu_machinery/earlier-pr.py"}, {"filename": "lu_machinery/this-pr.py"}]}
        self.candidate_record = {"base_sha": "d" * 40, "head_sha": TESTED, "head_ref": "refs/heads/gh-readonly-queue/main/pr-42-" + "e" * 40, "run_id": 123, "run_attempt": 1}
        self.candidate_file = None
        self.jobs = None
        self.jobs_pages = None
        self.run_jobs = {}
        self.run_pages = None
        self.runs = {}
        self.workflow_path = ".github/workflows/ci.yml"
        self.artifacts_response = None
        self.merge_queue_enabled = True
        self.title = "Change"
        self.queue_entry_oid = TESTED
        self.merge_state = "CLEAN"
        self.mutation_queries = []


    def __call__(self, argv, **kwargs):
        if argv[1:3] == ["pr", "view"]:
            assert "isInMergeQueue" not in argv[argv.index("--json") + 1].split(",")
            data = {"number": 42, "isDraft": False, "mergeStateStatus": self.merge_state, "headRefOid": self.head,
                    "headRefName": "codex/fixture", "state": "OPEN", "isCrossRepository": False,
                    "baseRefName": "main", "statusCheckRollup": [{
                        "__typename": "CheckRun", "name": "CI Gate", "workflowName": "CI",
                        "status": "COMPLETED", "conclusion": "SUCCESS",
                    }]}
            if self.review_status:
                data["statusCheckRollup"].append({"name": "fleet/cross-family-review"})
        elif argv[1:3] == ["pr", "checks"]:
            data = [{"name": "CI Gate", "bucket": "pass", "workflow": "CI"}]
        elif argv[1:5] == ["api", "--method", "POST", "graphql"]:
            payload = json.loads(Path(argv[6]).read_text())
            query = payload["query"]
            if query.startswith("mutation"):
                assert "enqueuePullRequest" in query
                self.writes.append(argv)
                self.mutation_queries.append((query, payload.get("variables")))
                if self.failure:
                    raise subprocess.TimeoutExpired(argv, 60)
                self.queued = True
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {"position": 1}}}}), ""
                )
            if "mergeQueueEntry" in query:
                entry = (
                    {"headCommit": {"oid": self.queue_entry_oid}}
                    if self.queue_entry_oid is not None
                    else None
                )
                data = {"number": 42, "state": "OPEN", "headRefOid": self.head,
                        "headRefName": "codex/fixture", "isInMergeQueue": self.queued,
                        "mergeQueueEntry": entry}
                return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"repository": {"pullRequest": data}}}), "")
            if "timelineItems" in query:
                self.removal_reads.append(payload)
                if self.removal_failure:
                    return subprocess.CompletedProcess(argv, 1, "", "lookup failed")
                events = (
                    self.removal_history
                    if self.removal_history is not None
                    else [
                        {
                            "beforeCommit": {
                                "oid": self.removal_head,
                                "committedDate": "2099-01-01T00:00:00Z"
                                if self.future_commit
                                else "2026-10-09T10:00:00Z",
                            }
                            if self.removal_head
                            else None,
                            "createdAt": self.removal_date,
                            "reason": self.removal_reason,
                        }
                    ]
                    if self.removed
                    else []
                )
                if "first:100" in query:
                    start = int(payload["variables"].get("cursor") or 0)
                    nodes = events[start : start + self.removal_page_size]
                    end = start + len(nodes)
                    removals = {
                        "nodes": nodes,
                        "totalCount": self.timeline_count if self.timeline_count is not None else len(events),
                        "pageInfo": {
                            "hasNextPage": end < len(events),
                            "endCursor": str(end) if nodes else None,
                        },
                    }
                else:
                    # Preserve the old API's latest-only response for baseline proof.
                    removals = {"nodes": events[-1:]}
                pull = {"headRefOid": self.head, "pushes": {"nodes": self.pushes}, "removals": removals}
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"data": {"repository": {"pullRequest": pull}}}), ""
                )
            data = {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "headRefOid": self.head,
                            "isMergeQueueEnabled": self.merge_queue_enabled, "id": "PR_fixture_42",
                            "title": self.title, "labels": {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}},
                            "viewerMergeHeadlineText": "change (#42)",
                            "viewerMergeBodyText": "change",
                        }
                    }
                }
            }
        elif argv[1] == "api":
            endpoint = next(arg for arg in argv if arg.startswith("repos/") or arg.split("?", 1)[0] == "user").split(
                "?", 1
            )[0]
            if endpoint.endswith("/comments"):
                approval = {
                    "body": build_comment(
                        sha=self.head,
                        task_id="review",
                        started="2026-10-09T10:00:00.000001+00:00",
                        verdict="APPROVED" if self.approved else "CHANGES_REQUESTED",
                        model="claude-opus-5-5",
                        family="anthropic",
                        reply="VERDICT: APPROVE",
                    ),
                    "user": {"login": "driver"},
                    "author_association": "MEMBER",
                    "created_at": "2026-10-09T10:00:01Z",
                    "updated_at": "2026-10-09T10:00:01Z",
                }
                comments = [] if self.approved is None else [approval]
                for comment_id, proof in enumerate([self.proof, *self.sibling_proofs], start=789):
                    if proof is None:
                        continue
                    comments.append(
                        {
                            "id": comment_id,
                            "body": "<!-- ci-recovery-evidence " + json.dumps(proof) + " -->",
                            "user": {"login": self.proof_login},
                            "author_association": self.proof_association,
                        }
                    )
                data = [comments]
            elif endpoint.endswith("/files"):
                data = self.files
            elif endpoint.endswith("/timeline"):
                data = (
                    [[{"id": 987, "event": "removed_from_merge_queue", "created_at": "2026-10-09T11:00:00Z"}]]
                    if self.removed
                    else [[]]
                )
                if self.future_commit:
                    data[0].append(
                        {"event": "committed", "sha": self.head, "committer": {"date": "2099-01-01T00:00:00Z"}}
                    )
            elif endpoint.endswith("/jobs"):
                run_id = int(endpoint.split("/")[-2])
                if run_id in self.run_jobs:
                    data = self.run_jobs[run_id]
                elif self.jobs_pages is not None:
                    data = self.jobs_pages
                else:
                    jobs = self.jobs if self.jobs is not None else [{"id": job, "conclusion": "failure"} for job in self.failed_ids]
                    data = [{"total_count": len(jobs), "jobs": jobs}]
            elif endpoint.endswith("/actions/runs") and self.run_pages is not None:
                assert f"{endpoint}?head_sha={self.head}&per_page=100" in argv
                assert "--paginate" in argv and "--slurp" in argv
                data = self.run_pages
            elif endpoint.endswith("/runs/123") and not self.runs:
                data = {
                    "id": 123,
                    "status": self.status,
                    "conclusion": self.conclusion,
                    "head_sha": TESTED,
                    "event": self.event,
                    "path": self.workflow_path,
                    "head_branch": "gh-readonly-queue/main/pr-42-" + "e" * 40,
                    "run_attempt": self.attempt,
                    "pull_requests": self.associations
                    if self.associations is not None
                    else ([] if self.event == "merge_group" else [{"number": 42, "head": {"sha": self.head}}]),
                }
            elif "/actions/runs/" in endpoint and endpoint.rsplit("/", 1)[-1].isdigit():
                data = self.runs[int(endpoint.rsplit("/", 1)[-1])]
            elif endpoint.endswith("/actions/runs/123/artifacts"):
                data = (
                    self.artifacts_response
                    if self.artifacts_response is not None
                    else {"total_count": 1, "artifacts": [{"name": "ci-queue-candidate", "id": 77, "expired": False, "size_in_bytes": 1024}]}
                )
            elif endpoint.endswith("/actions/artifacts/77/zip"):
                with io.BytesIO() as buffer:
                    with zipfile.ZipFile(buffer, "w") as archive:
                        if self.candidate_file is None:
                            archive.writestr("queue-candidate.json", json.dumps(self.candidate_record))
                        else:
                            archive.write(self.candidate_file, arcname=self.candidate_file.name)
                    kwargs["stdout"].write(buffer.getvalue())
                return subprocess.CompletedProcess(argv, 0, "", "")
            elif "/compare/" in endpoint:
                data = self.compare_rows
            elif endpoint.endswith("/pulls/42"):
                self.pull_reads += 1
                data = {"state": "open", "head": {"sha": NEW_HEAD if self.moved and self.pull_reads > 1 else self.head}}
            elif endpoint == "user":
                data = {"login": "driver"}
            else:
                pytest.fail(f"unexpected read {endpoint}")
        else:
            self.writes.append(argv)
            if self.failure:
                raise subprocess.TimeoutExpired(argv, 60)
            if argv[1:3] == ["pr", "merge"]:
                self.queued = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")


@pytest.fixture
def setup(tmp_path, monkeypatch, synthetic_opsec):
    monkeypatch.setattr(gate, "catalog", lambda: CATALOG)
    monkeypatch.delenv("AGENT_NO_MERGE", raising=False)
    common = tmp_path / ".git"
    common.mkdir()
    # On origin/main the behavioral regressions exercise the old publisher.
    if hasattr(pub, "recovery"):
        monkeypatch.setattr(pub.recovery, "ledger_path", lambda cwd: common / "ci-recovery.sqlite3")
    return tmp_path, Transport()


def recover(setup, action, *, recovery=False):
    root, transport = setup
    # These recovery attempts model a fresh ejection, not an already-queued PR.
    transport.queued = False
    if action == "run-rerun":
        return pub.publish(action, number=123, repo="unit/public", cwd=root, env={}, runner=transport)
    if action in {"keeper", "keeper-initial"}:
        client = keeper.GitHub(root, "unit/public")
        # Use the real keeper adapter and real publisher, with only the transport replaced.
        with pytest.MonkeyPatch.context() as patches:
            patches.setattr(
                keeper,
                "request_run",
                lambda request, **kwargs: pub.request_run(request, runner=transport, env={}, **kwargs),
            )
            return client.enqueue(42, transport.head)
    return pub.publish("pr-merge", number=42, repo="unit/public", cwd=root, env={}, runner=transport)


@pytest.mark.parametrize("first", ["run-rerun", "keeper", "direct"])
@pytest.mark.parametrize("second", ["run-rerun", "keeper", "direct"])
def test_paths_share_allowance_and_preserve_old_head(setup, first, second):
    _, transport = setup
    recover(setup, first)
    if first == second == "run-rerun":
        with pytest.raises(gate.PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
            recover(setup, second)
        assert len(transport.writes) == 1
    else:
        recover(setup, second)
        assert len(transport.writes) == 2
    transport.head = NEW_HEAD
    transport.proof = evidence(NEW_HEAD)
    recover(setup, second)
    assert len(transport.writes) == (2 if first == second == "run-rerun" else 3)


@pytest.mark.parametrize(
    "action,flag", [("direct", False), ("direct", True), ("keeper-initial", False), ("keeper", True)]
)
def test_old_head_after_new_head_dequeue_cannot_refund_reenqueue(setup, action, flag):
    root, transport = setup
    for head in (HEAD, NEW_HEAD, HEAD):
        transport.head = head
        transport.proof = None
        recover(setup, action, recovery=flag)
    assert len(transport.writes) == 3
    assert not pub.recovery.ledger_path(root).exists()


@pytest.mark.parametrize("action", ["direct", "keeper-initial"])
@pytest.mark.parametrize("removed", [False, True])
def test_spent_reenqueue_blocks_normal_enqueue_without_matching_removal(setup, action, removed):
    root, transport = setup
    pub.recovery.consume(pub.recovery.ledger_path(root), "github.com/unit/public", 42, HEAD, "re-enqueue", evidence())
    transport.removed, transport.proof = removed, None
    recover(setup, action)
    assert len(transport.writes) == 1
    assert transport.removal_reads == []


@pytest.mark.parametrize("action", ["direct", "keeper-initial"])
@pytest.mark.parametrize("legacy", [True, False])
def test_normal_enqueue_checks_legacy_or_unreadable_ledger(setup, action, legacy):
    root, transport = setup
    transport.proof = None
    if legacy:
        (root / "batch_state").mkdir()
        (root / "batch_state/merge_queue_keeper.json").write_text(json.dumps({"requeued": {f"42:{HEAD}": "previous"}}))
    else:
        pub.recovery.ledger_path(root).write_text("unreadable")
    recover(setup, action)
    assert len(transport.writes) == 1
    assert transport.removal_reads == []


@pytest.mark.parametrize("action", ["direct", "keeper-initial"])
def test_earlier_removal_requires_evidence_across_pages(setup, action):
    _, transport = setup
    transport.proof = None
    transport.removal_page_size = 1
    recover(setup, action)
    assert transport.removal_reads == []
    assert len(transport.writes) == 1


@pytest.mark.parametrize("action", ["run-rerun", "direct"])
def test_missing_evidence_refuses_without_consuming(setup, action):
    _, transport = setup
    transport.proof = None
    if action == "run-rerun":
        with pytest.raises(gate.PublishBlocked, match="RECOVERY_EVIDENCE_MISSING"):
            recover(setup, action)
        assert transport.writes == []
    else:
        recover(setup, action)
        assert len(transport.writes) == 1


@pytest.mark.parametrize("field", ["run_id", "job_ids", "tested_sha", "failure_evidence", "unrelated_to_diff", "head"])
def test_partial_evidence_refuses(setup, field):
    _, transport = setup
    del transport.proof[field]
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_EVIDENCE_MISSING"):
        recover(setup, "run-rerun")
    assert transport.writes == []
    # Queue recovery must also prove the complete candidate diff, regardless
    # of which legacy evidence field this existing case exercises.
    transport.proof = evidence()
    original = json.loads(json.dumps(transport.proof["queue_group_diff"]))
    for bad in (None, {}, {**original, "paths": ["lu_machinery/this-pr.py"]}, {**original, "base_sha": "f" * 40}, {**original, "head_sha": HEAD}):
        transport.proof["queue_group_diff"] = bad
        with pytest.raises(gate.PublishBlocked, match="RECOVERY_QUEUE_DIFF_UNKNOWN"):
            recover(setup, "run-rerun")
        assert transport.writes == []
    transport.proof["queue_group_diff"] = original
    for bad in ({}, {**transport.compare_rows, "files": [{"filename": "lu_machinery/this-pr.py"}] * 300}, {**transport.compare_rows, "status": "diverged"}):
        saved = transport.compare_rows
        transport.compare_rows = bad
        with pytest.raises(gate.PublishBlocked, match="RECOVERY_QUEUE_DIFF_UNKNOWN"):
            recover(setup, "run-rerun")
        assert transport.writes == []
        transport.compare_rows = saved
    # A moved main cannot narrow the original event's group delta. Missing
    # original-base proof and candidate/run mismatches must remain blockers.
    saved_record = dict(transport.candidate_record)
    for bad in ({}, {**saved_record, "base_sha": "f" * 40}, {**saved_record, "head_sha": HEAD}, {**saved_record, "run_id": 124}, {**saved_record, "run_attempt": 2}):
        transport.candidate_record = bad
        with pytest.raises(gate.PublishBlocked, match="RECOVERY_QUEUE_DIFF_UNKNOWN"):
            recover(setup, "run-rerun")
        assert transport.writes == []
    transport.candidate_record = saved_record



@pytest.mark.parametrize("action", ["run-rerun", "direct"])
@pytest.mark.parametrize("cause", ["unapproved", "jobs", "tested", "moved"])
def test_invalid_live_evidence_refuses(setup, action, cause):
    _, transport = setup
    if cause == "unapproved":
        transport.approved = False
    elif cause == "jobs":
        transport.failed_ids.append(999)
    elif cause == "tested":
        transport.proof["tested_sha"] = HEAD
    else:
        transport.moved = True
    # A direct merge never needs recovery evidence, but it refuses a recorded rejection (#12020).
    if action == "run-rerun" or cause == "unapproved":
        with pytest.raises(gate.PublishBlocked):
            recover(setup, action)
        assert transport.writes == []
    else:
        recover(setup, action)
        assert len(transport.writes) == 1


def test_malformed_file_evidence_refuses_recovery(setup):
    # #12181: a page that is not a list is unknown file evidence, never an empty code-only list.
    _, transport = setup
    transport.files = [{}]
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_LOOKUP_UNKNOWN"):
        recover(setup, "run-rerun")
    assert transport.writes == []


def test_failed_transport_does_not_refund(setup):
    _, transport = setup
    transport.failure = True
    with pytest.raises(subprocess.TimeoutExpired):
        recover(setup, "run-rerun")
    transport.failure = False
    with pytest.raises(gate.PublishBlocked, match=r"RECOVERY_ALLOWANCE_SPENT.*run-rerun"):
        recover(setup, "run-rerun")
    assert len(transport.writes) == 1


def test_concurrent_consumption_serializes(setup):
    root, _ = setup
    module = pub.recovery
    path = module.ledger_path(root)
    barrier = Barrier(2)

    def attempt(action):
        barrier.wait(timeout=10)
        try:
            module.consume(path, "github.com/unit/public", 42, HEAD, action, evidence())
            return "allowed"
        except gate.PublishBlocked as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["run-rerun", "re-enqueue"]))
    assert results.count("allowed") == 1
    assert sum(value.startswith("RECOVERY_ALLOWANCE_SPENT:") for value in results) == 1
    assert module.first_attempt(path, "github.com/unit/public", 42, HEAD)["action"] in {"run-rerun", "re-enqueue"}


def test_first_enqueue_does_not_spend_recovery(setup):
    root, transport = setup
    transport.removed = False
    transport.proof = None
    recover(setup, "direct")
    assert len(transport.writes) == 1
    assert not pub.recovery.ledger_path(root).exists()


@pytest.mark.parametrize("action", ["run-rerun", "direct"])
def test_prior_workflow_attempt_without_record_refuses(setup, action):
    _, transport = setup
    transport.attempt = 2
    if action == "run-rerun":
        with pytest.raises(gate.PublishBlocked, match=r"RECOVERY_ALLOWANCE_SPENT.*prior workflow"):
            recover(setup, action)
        assert transport.writes == []
    else:
        recover(setup, action)
        assert len(transport.writes) == 1


def test_ledger_path_shared_across_linked_worktrees(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True, timeout=30)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        ],
        check=True,
        timeout=30,
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "--detach", str(linked)],
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert pub.recovery.ledger_path(root) == pub.recovery.ledger_path(linked)


def test_ledger_unavailable_refuses(tmp_path):
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_RECORD_UNAVAILABLE"):
        pub.recovery.ledger_path(tmp_path)
    corrupt = tmp_path / "ci-recovery.sqlite3"
    corrupt.write_text("corrupt")
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_RECORD_UNAVAILABLE"):
        pub.recovery.first_attempt(corrupt, "unit/public", 42, HEAD)
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_RECORD_UNAVAILABLE"):
        pub.recovery.consume(corrupt, "unit/public", 42, HEAD, "run-rerun", evidence())


def test_cli_uses_the_same_allowance(setup, capsys):
    """Wrong run selectors must stay unknown without spending the CLI recovery allowance."""
    root, transport = setup
    unreadable = Mock(return_value=subprocess.CompletedProcess([], 1, "private response", "private diagnostic"))
    with pytest.raises(SystemExit) as shown:
        pub.main(["run-rerun", "--help"], runner=unreadable)
    assert shown.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Actions run ID" in help_text and "not a PR number" in help_text
    assert "/actions/runs/<RUN_ID>" in help_text and "--number 12345678901" in help_text
    assert "Rerun failed jobs" in help_text and "--failed by default" in help_text
    assert "incoherent check row" in help_text and "omits --failed" in help_text
    assert "coherent all-green run is refused with RECOVERY_RUN_INVALID" in help_text
    assert "startup_failure PR run" in help_text and "one ci-recovery-evidence record per such run" in help_text
    assert "job_ids=[]" in help_text and "requests whole reruns for the batch" in help_text
    assert "Outputs:" in help_text and "one PR-head recovery allowance" in help_text
    assert "Exit codes: 0 request accepted, job results unverified" in help_text
    assert "2 invalid input, unknown lookup, policy refusal or transport error" in help_text
    assert all(
        text in help_text
        for text in (
            "The project GitHub client returns 75 for a rate-limit refusal at either stage:",
            "During any preflight lookup: no rerun request; no allowance consumed.",
            "At the rerun request: PR recovery has already consumed its allowance; no refund.",
            "A later retry for that PR head exits 2 with RECOVERY_ALLOWANCE_SPENT.",
        )
    )
    assert "Other gh exit codes propagate." in help_text
    assert "Related:" in help_text and "pr-update-branch" in help_text
    unreadable.assert_not_called()

    assert pub.main(["run-rerun", "--repo", "unit/public", "--number", "42"], runner=unreadable) == 2
    assert capsys.readouterr().err == (
        "RECOVERY_LOOKUP_UNKNOWN: live evidence unavailable; Actions run lookup failed; "
        "--number requires an Actions run ID, not a PR number\n"
    )
    assert unreadable.call_count == 1
    assert unreadable.call_args.args[0] == [
        "gh", "api", "--method", "GET", "repos/unit/public/actions/runs/42?per_page=100",
    ]
    assert transport.writes == []
    assert not pub.recovery.ledger_path(root).exists()

    assert pub.main(["run-rerun", "--repo", "unit/public", "--number", "123"], runner=transport) == 0
    assert pub.main(["run-rerun", "--repo", "unit/public", "--number", "123"], runner=transport) == 2
    assert transport.writes == [["gh", "run", "rerun", "123", "--repo", "unit/public", "--failed"]]


def test_machinery_workflow_artifact_authorizes_queue_recovery(setup):
    root, transport = setup
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/ci-gate.yml"
    gate_job = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["ci-gate"]
    record, upload, *_ = gate_job["steps"]
    assert gate_job["if"] == "always()"
    assert record["if"] == upload["if"] == "github.event_name == 'merge_group'"
    assert upload["with"]["name"] == "ci-queue-candidate"
    assert upload["with"]["path"] == "${{ runner.temp }}/queue-candidate.json"
    assert upload["with"]["if-no-files-found"] == "error"

    expected = transport.candidate_record
    event = root / "merge group.json"
    event.write_text(json.dumps({
        "action": "checks_requested",
        "merge_group": {
            "base_ref": "refs/heads/main",
            "base_sha": expected["base_sha"],
            "head_ref": expected["head_ref"],
            "head_sha": TESTED,
        },
    }), encoding="utf-8")
    subprocess.run(
        ["bash", "-c", record["run"]],
        cwd=root,
        env={
            "PATH": "/usr/bin:/bin",
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_REF": expected["head_ref"],
            "GITHUB_SHA": TESTED,
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "RUNNER_TEMP": str(root),
        },
        check=True,
        timeout=10,
    )
    transport.candidate_file = root / "queue-candidate.json"
    assert json.loads(transport.candidate_file.read_bytes()) == expected
    transport.proof.update(diagnosis="infrastructure", undermines_approval=False, failed_tests=[])
    result = pub.publish(
        "pr-merge", number=42, repo="unit/public", match_head=HEAD, expect_queue="true",
        recovery_run_id=123, cwd=root, env={}, runner=transport,
    )
    assert result.returncode == 0
    assert len(transport.writes) == 1
    assert transport.queued


def test_pull_request_run_uses_pr_head_not_tested_merge_sha(setup):
    _, transport = setup
    transport.event = "pull_request"
    recover(setup, "run-rerun")
    assert len(transport.writes) == 1


@pytest.fixture
def release_rerun(setup, monkeypatch):
    """Supply the GitHub inputs for a real release replay, with no review comment."""
    root, transport = setup
    repo = "agentic-machinery/machinery"
    monkeypatch.setattr(gate, "catalog", lambda: {"machinery": {**CATALOG["public"], "github": repo}})
    transport.approved = None
    transport.event = "pull_request"
    transport.proof.update(diagnosis="infrastructure", undermines_approval=False, failed_tests=[])
    transport.files = [[{"filename": name, "status": "modified"} for name in sorted(release_proof.RECORD)]]
    base = "d" * 40
    old, new, day = "0.1.2", "0.1.3", "2026-12-28"
    notes = "### Fixed\n\n- Repair CI\n"
    before = {
        "pyproject.toml": f'[project]\nname = "lu-machinery"\nversion = "{old}"\n',
        "package.json": json.dumps({"version": old}, indent=2) + "\n",
        "package-lock.json": json.dumps({"version": old, "packages": {"": {"version": old}}}, indent=2) + "\n",
        "uv.lock": f'[[package]]\nname = "lu-machinery"\nversion = "{old}"\nsource = {{ editable = "." }}\n',
        "CHANGELOG.md": f"# Changelog\n\n## [Unreleased]\n\n[Unreleased]: https://github.com/{repo}/compare/v0.1.1...HEAD\n",
    }
    after = {name: release_cut.bump_version_file(name, before[name], old, new) for name in release_cut.VERSION_FILES}
    after["uv.lock"] = before["uv.lock"].replace(old, new)
    after["CHANGELOG.md"] = release_cut.record_changelog(
        before["CHANGELOG.md"], version=old, previous="0.1.1", date=day, notes=notes, repo=repo,
    )
    api = {
        f"repos/{repo}/pulls/42": {
            "number": 42, "state": "open", "created_at": day, "changed_files": len(before),
            "title": release_cut.BUMP_TITLE.format(released=old, next=new),
            "base": {"sha": base, "ref": "main", "repo": {"full_name": repo}},
            "head": {"sha": HEAD, "repo": {"full_name": repo}},
        },
        f"repos/{repo}/compare/{base}...{HEAD}": {"files": transport.files[0], "merge_base_commit": {"sha": base}},
        f"repos/{repo}/releases/tags/v{old}": {
            "tag_name": f"v{old}", "draft": False, "prerelease": False, "published_at": day,
            "body": notes + "\n\n## Build\n",
            "assets": [{
                "name": f"lu_machinery-{old}-py3-none-any.whl", "state": "uploaded", "digest": "sha256:" + "3" * 64,
                "browser_download_url": f"https://github.com/{repo}/releases/download/v{old}/lu_machinery-{old}-py3-none-any.whl",
            }],
        },
    }
    monkeypatch.setattr(release_proof, "_api", api.__getitem__)
    monkeypatch.setattr(release_proof, "_blobs", lambda *_: {base: before, HEAD: after})

    def rerun():
        return pub.publish("run-rerun", number=123, repo=repo, cwd=root, env={}, runner=transport)

    return transport, rerun, after, api[f"repos/{repo}/pulls/42"]


@pytest.mark.parametrize("conclusion", ["cancelled", "failure"])
def test_exact_release_replay_can_rerun_once_without_review(release_rerun, conclusion):
    """Defect class: the rerun gate demands an approval for a release the merge gate exempts."""
    transport, rerun, _, _ = release_rerun
    transport.conclusion = conclusion
    transport.jobs = [{"id": 456, "conclusion": conclusion}]
    assert rerun().returncode == 0
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        rerun()
    assert len(transport.writes) == 1
    assert transport.writes[0][:4] == ["gh", "run", "rerun", "123"]


@pytest.mark.parametrize("fault", ["extra-file", "extra-edit", "wrong-head", "ordinary-trivial", "rejection", "orphan-status"])
def test_release_exemption_requires_exact_replay_and_no_review_objection(release_rerun, fault):
    """Defect class: an unrelated change or a recorded objection inherits the release exemption."""
    transport, rerun, after, pull = release_rerun
    if fault == "extra-file":
        transport.files[0].append({"filename": "tests/extra.py", "status": "added"})
    elif fault == "extra-edit":
        after["pyproject.toml"] += 'description = "Extra edit"\n'
    elif fault == "wrong-head":
        pull["head"]["sha"] = NEW_HEAD
    elif fault == "ordinary-trivial":
        transport.files = [[{"filename": "README.md", "status": "modified"}]]
    elif fault == "rejection":
        transport.approved = False
    else:
        transport.review_status = True
    with pytest.raises(gate.PublishBlocked):
        rerun()
    assert transport.writes == []


@pytest.mark.parametrize("fault,reason", [
    ("missing-proof", "RECOVERY_EVIDENCE_MISSING"),
    ("failed-test", "RECOVERY_TEST_FAILURE_FORBIDDEN"),
    ("moved-head", "RECOVERY_HEAD_MOVED"),
])
def test_release_exemption_still_requires_evidence_and_a_stable_head(release_rerun, fault, reason):
    """Defect class: the release exemption bypasses the evidence or final head check."""
    transport, rerun, _, _ = release_rerun
    if fault == "missing-proof":
        transport.proof = None
    elif fault == "failed-test":
        transport.proof["failed_tests"] = ["tests/test_release.py::test_failure"]
    else:
        transport.moved = True
    with pytest.raises(gate.PublishBlocked, match=reason):
        rerun()
    assert transport.writes == []


@pytest.fixture
def startup_failure_batch(setup):
    _, transport = setup
    transport.runs = {
        run_id: {
            "id": run_id,
            "event": "pull_request",
            "status": "completed",
            "conclusion": "startup_failure",
            "head_sha": HEAD,
            "run_attempt": 1,
            "pull_requests": [{"number": 42, "head": {"sha": HEAD}}],
        }
        for run_id in (123, 124, 125, 126, 127, 128)
    }
    transport.runs[127]["pull_requests"][0]["number"] = 43
    transport.runs[128].update(event="push", pull_requests=[])
    transport.run_pages = [
        {"total_count": 6, "workflow_runs": [transport.runs[124], transport.runs[126], transport.runs[127]]},
        {"total_count": 6, "workflow_runs": [transport.runs[123], transport.runs[125], transport.runs[128]]},
    ]
    transport.run_jobs = {run_id: [{"total_count": 0, "jobs": []}] for run_id in (123, 124, 125, 127, 128)}
    transport.run_jobs[126] = [{"total_count": 1, "jobs": [{"id": 456, "conclusion": "failure"}]}]
    proofs = [
        {
            "pr": 42,
            "head": HEAD,
            "run_id": run_id,
            "job_ids": [],
            "tested_sha": HEAD,
            "failure_evidence": "GitHub Actions outage. The live job list is empty.",
            "unrelated_to_diff": "No job could execute the changed code.",
            "diagnosis": "infrastructure",
            "undermines_approval": False,
        }
        for run_id in (123, 124, 125)
    ]
    transport.proof = proofs[0]
    transport.sibling_proofs = proofs[1:]
    return setup


def test_startup_failure_reruns_zero_job_batch_once(startup_failure_batch):
    """Recover the whole eligible set once and leave out job-bearing or unrelated runs."""
    root, transport = startup_failure_batch
    assert recover(startup_failure_batch, "run-rerun").returncode == 0
    assert transport.writes == [
        ["gh", "run", "rerun", "123", "--repo", "unit/public"],
        ["gh", "run", "rerun", "124", "--repo", "unit/public"],
        ["gh", "run", "rerun", "125", "--repo", "unit/public"],
    ]
    ledger = pub.recovery.ledger_path(root)
    prior = pub.recovery.first_attempt(ledger, "unit/public", 42, HEAD)
    assert prior["action"] == "run-rerun"
    assert [(row["run_id"], row["job_ids"], row["tested_sha"]) for row in prior["startup_failure_runs"]] == [
        (123, [], HEAD), (124, [], HEAD), (125, [], HEAD),
    ]
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        pub.publish("run-rerun", number=124, repo="unit/public", cwd=root, env={}, runner=transport)
    assert len(transport.writes) == 3


@pytest.mark.parametrize(
    "case, reason",
    [
        ("incomplete runs", "RECOVERY_LOOKUP_UNKNOWN"),
        ("duplicate run", "RECOVERY_LOOKUP_UNKNOWN"),
        ("unproven empty jobs", "RECOVERY_LOOKUP_UNKNOWN"),
        ("missing sibling evidence", "RECOVERY_EVIDENCE_MISSING"),
        ("wrong tested sha", "RECOVERY_EVIDENCE_MISMATCH"),
        ("failing tests in sibling evidence", "RECOVERY_TEST_FAILURE_FORBIDDEN"),
        ("job-bearing seed", "RECOVERY_EVIDENCE_MISMATCH"),
        ("prior sibling attempt", "RECOVERY_ALLOWANCE_SPENT"),
        ("stale run sha", "RECOVERY_HEAD_MOVED"),
        ("moved head", "RECOVERY_HEAD_MOVED"),
        ("missing approval", "RECOVERY_APPROVAL_MISSING"),
    ],
)
def test_startup_failure_batch_refuses_before_writing(startup_failure_batch, case, reason):
    """Incomplete or invalid proof must refuse before any write or allowance reservation."""
    root, transport = startup_failure_batch
    if case == "incomplete runs":
        transport.run_pages.pop()
    elif case == "duplicate run":
        transport.run_pages[1]["workflow_runs"][1] = transport.runs[124]
    elif case == "unproven empty jobs":
        transport.run_jobs[124] = [{"jobs": []}]
    elif case == "missing sibling evidence":
        transport.sibling_proofs.pop()
    elif case == "wrong tested sha":
        transport.sibling_proofs[0]["tested_sha"] = NEW_HEAD
    elif case == "failing tests in sibling evidence":
        transport.sibling_proofs[0]["failed_tests"] = ["tests/test_example.py::test_failure"]
    elif case == "job-bearing seed":
        transport.run_jobs[123] = transport.run_jobs[126]
    elif case == "prior sibling attempt":
        transport.runs[124]["run_attempt"] = 2
    elif case == "stale run sha":
        transport.runs[123]["head_sha"] = NEW_HEAD
    elif case == "moved head":
        transport.moved = True
    else:
        transport.approved = False
    with pytest.raises(gate.PublishBlocked, match=reason):
        recover(startup_failure_batch, "run-rerun")
    assert transport.writes == []
    assert not pub.recovery.ledger_path(root).exists()


def test_startup_failure_batch_transport_failure_keeps_allowance(startup_failure_batch):
    """A partial batch write must neither refund the allowance nor retry automatically."""
    root, transport = startup_failure_batch

    def fail_second_rerun(argv, **kwargs):
        result = transport(argv, **kwargs)
        if argv[:4] == ["gh", "run", "rerun", "124"]:
            return subprocess.CompletedProcess(argv, 1, "", "rerun request failed")
        return result

    result = pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=fail_second_rerun)
    assert result.returncode == 1
    assert [argv[3] for argv in transport.writes] == ["123", "124"]
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        recover(startup_failure_batch, "run-rerun")
    assert [argv[3] for argv in transport.writes] == ["123", "124"]


def test_malformed_posted_evidence_refuses(setup):
    module = pub.recovery
    comments = [
        {"id": 1, "body": "<!-- ci-recovery-evidence {bad json} -->"},
        {"id": 2, "body": '<!-- ci-recovery-evidence {"job_ids":[]} -->'},
    ]
    for comment in comments:
        comment.update(user={"login": "driver"}, author_association="MEMBER")
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_EVIDENCE_MISSING"):
        module.evidence_from_comments(comments, 42, HEAD, authenticated_login="driver")


def test_future_commit_date_cannot_refund_same_head(setup):
    _, transport = setup
    recover(setup, "run-rerun")
    transport.future_commit = True
    recover(setup, "direct")
    assert len(transport.writes) == 2
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        recover(setup, "run-rerun")


@pytest.mark.parametrize("action", ["direct", "keeper-initial"])
@pytest.mark.parametrize("history", ["unbound", "keeper-revoked", "manual-dequeue", "multiple", "predates-deploy"])
def test_old_removal_allows_successive_new_heads_without_local_binding(setup, action, history):
    root, transport = setup
    transport.proof = None
    if history == "predates-deploy":
        transport.removal_date = "2020-01-01T00:00:00Z"
    if history == "multiple":
        (root / "batch_state").mkdir()
        (root / "batch_state/merge_queue_keeper.json").write_text(
            json.dumps({"drop_events": {f"42:{HEAD}": [986]}, "requeued": {}})
        )
    for head in (NEW_HEAD, "d" * 40):
        transport.head = head
        recover(setup, action)
        assert pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, head) is None
    assert len(transport.writes) == 2


@pytest.mark.parametrize("action", ["direct", "keeper-initial"])
def test_current_head_removal_requires_recovery_even_without_local_binding(setup, action):
    root, transport = setup
    transport.proof = None
    recover(setup, action)
    recover(setup, action)
    assert len(transport.writes) == 2
    assert transport.removal_reads == []
    assert not pub.recovery.ledger_path(root).exists()


@pytest.mark.parametrize("action", ["direct", "keeper-initial"])
def test_removal_read_failure_is_typed_and_never_mutates(setup, action):
    _, transport = setup
    transport.removal_failure = True
    transport.proof = None
    recover(setup, action)
    assert transport.removal_reads == []
    assert len(transport.writes) == 1


@pytest.mark.parametrize("login,association", [("outsider", "NONE"), ("outsider", "MEMBER"), ("driver", "NONE")])
def test_untrusted_recovery_comment_is_rejected(setup, login, association):
    _, transport = setup
    transport.proof_login, transport.proof_association = login, association
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_EVIDENCE_MISSING"):
        recover(setup, "run-rerun")
    assert transport.writes == []


@pytest.mark.parametrize("event", ["push", "schedule"])
@pytest.mark.parametrize(
    "status,conclusion", [("completed", "failure"), ("completed", "success"), ("in_progress", None)]
)
def test_non_pr_failed_runs_keep_rerun_behavior(setup, event, status, conclusion):
    root, transport = setup
    transport.event, transport.associations, transport.proof = event, [], None
    transport.status, transport.conclusion = status, conclusion
    transport.attempt = 3
    recover(setup, "run-rerun")
    assert len(transport.writes) == 1
    assert "--failed" in transport.writes[0]
    assert not pub.recovery.ledger_path(root).exists()


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_trusted_recovery_authors_are_accepted(setup, association):
    _, transport = setup
    transport.proof_association = association
    recover(setup, "run-rerun")
    assert len(transport.writes) == 1


@pytest.mark.parametrize(
    "event,associations",
    [
        ("pull_request", []),
        ("pull_request_target", []),
        ("merge_group", []),
        ("push", [{"number": 42}, {"number": 43}]),
        ("push", "unknown"),
    ],
)
def test_ambiguous_pr_runs_still_refuse(setup, event, associations):
    _, transport = setup
    transport.event, transport.associations = event, associations
    if event == "merge_group":
        # A merge-group branch must identify its PR even without REST associations.
        original = transport.__call__

        def sender(argv, **kwargs):
            result = original(argv, **kwargs)
            if any("/runs/123?" in arg for arg in argv):
                run = json.loads(result.stdout)
                run["head_branch"] = "unknown"
                result.stdout = json.dumps(run)
            return result

        root, _ = setup
        with pytest.raises(gate.PublishBlocked, match="RECOVERY_PR_UNKNOWN"):
            pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=sender)
    else:
        with pytest.raises(gate.PublishBlocked, match="RECOVERY_PR_UNKNOWN"):
            recover(setup, "run-rerun")
    assert transport.writes == []


















@pytest.mark.parametrize("action", ["direct", "keeper-initial", "keeper"])
@pytest.mark.parametrize("removed", [False, True])
def test_timeline_total_includes_unrelated_events(setup, action, removed):
    root, transport = setup
    transport.timeline_count = 7
    transport.removed = removed
    transport.removal_head = NEW_HEAD
    transport.proof = None
    recover(setup, action)
    assert len(transport.writes) == 1
    assert not pub.recovery.ledger_path(root).exists()






@pytest.mark.parametrize("action", ["direct", "keeper-initial", "keeper"])
@pytest.mark.parametrize("reason", ["manual", "merge_conflict", "behind", "MANUAL", "MERGE_CONFLICT", "BEHIND"])
@pytest.mark.parametrize("removed_head", [None, HEAD, NEW_HEAD])
@pytest.mark.parametrize("current_head", [HEAD, NEW_HEAD])
def test_non_ci_removal_does_not_require_failure_evidence(setup, action, reason, removed_head, current_head):
    root, transport = setup
    transport.removal_reason = reason
    transport.removal_head = removed_head
    transport.timeline_count = 7
    transport.proof = None
    transport.head = current_head
    # No force-push evidence: ordinary pushes after these removals stay usable.
    recover(setup, action)
    assert len(transport.writes) == 1
    assert not pub.recovery.ledger_path(root).exists()










@pytest.mark.parametrize("action", ["direct", "keeper-initial"])
@pytest.mark.parametrize("removed", [False, True])
def test_branch_rerun_does_not_block_normal_initial_enqueue(setup, action, removed):
    root, transport = setup
    transport.event = "pull_request"
    recover(setup, "run-rerun")
    transport.removed = removed
    transport.removal_head = NEW_HEAD
    transport.proof = None
    recover(setup, action)
    assert len(transport.writes) == 2
    prior = pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, HEAD)
    assert prior["action"] == "run-rerun"


@pytest.mark.parametrize("mode", ["already-ejected", "zero-cancelled-jobs", "pr-merge-ejected", "held", "stopped"])
def test_cancelled_merge_group_no_artifact_recovers_via_dequeue_and_enqueue(setup, mode, monkeypatch):
    """Defect class: ejected cancelled merge-group run of the configured CI workflow with 0 candidate artifacts and no failing job/step recovers via one-per-head re-enqueue."""
    root, transport = setup
    transport.event = "merge_group"
    transport.conclusion = "cancelled"
    transport.artifacts_response = {"total_count": 0, "artifacts": []}
    transport.queued = False
    transport.proof = {
        "pr": 42,
        "head": HEAD,
        "run_id": 123,
        "job_ids": [] if mode == "zero-cancelled-jobs" else [456],
        "tested_sha": TESTED,
        "diagnosis": "infrastructure",
        "undermines_approval": False,
        "failure_evidence": "merge-group run cancelled by GitHub during repository transfer; no test node failed",
        "unrelated_to_diff": "GitHub cancelled the in-flight merge-group run before CI Gate uploaded ci-queue-candidate",
    }
    if mode == "zero-cancelled-jobs":
        transport.jobs = [
            {"id": 100, "status": "completed", "conclusion": "success", "steps": [{"name": "pytest", "conclusion": "success"}]},
            {"id": 101, "status": "completed", "conclusion": "skipped", "steps": []},
        ]
    else:
        transport.jobs = [
            {"id": 100, "status": "completed", "conclusion": "success", "steps": [{"name": "pytest", "conclusion": "success"}]},
            {"id": 456, "status": "completed", "conclusion": "cancelled", "steps": [{"name": "pytest", "conclusion": "cancelled"}, {"name": "cleanup", "conclusion": None}]},
        ]

    if mode == "stopped":
        # Explicit publisher env must not hide an unread worker stop on the recovery path.
        from lu_machinery.fleet_comms import authority

        monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-task")
        monkeypatch.setenv("FLEET_COMMS_ROOT", str(root / "inbox"))
        monkeypatch.setattr(authority, "_load_roster", lambda: (frozenset({"worker-task"}), True))
        with authority.AuthorityService(root=root / "inbox") as service:
            service.publish_message(sender="owner", recipients=("worker-task",), body="Pause", kind="stop")
        with pytest.raises(gate.PublishBlocked, match="deliveries receive --recipient worker-task"):
            pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)
        assert not transport.writes
        assert pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, HEAD) is None
        return
    if mode == "held":
        # A later hold must prevent run-rerun from enqueueing or consuming the one recovery.
        transport.title = "[hold] Wait"
        with pytest.raises(gate.PublishBlocked, match="PR_ON_HOLD"):
            pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)
        assert not transport.writes
        assert pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, HEAD) is None
        return
    if mode == "pr-merge-ejected":
        transport.proof.update(diagnosis="infrastructure", undermines_approval=False, failed_tests=[])
        result = pub.publish(
            "pr-merge",
            number=42,
            repo="unit/public",
            match_head=HEAD,
            expect_queue="true",
            recovery_run_id=123,
            cwd=root,
            env={},
            runner=transport,
        )
    else:
        result = pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)

    assert result.returncode == 0
    assert transport.queued is True
    assert [
        "dequeuePullRequest" if "dequeuePullRequest" in query else "enqueuePullRequest"
        for query, _ in transport.mutation_queries
    ] == ["enqueuePullRequest"]
    prior = pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, HEAD)
    assert prior is not None
    assert prior["action"] == "re-enqueue"
    assert prior["recovery_mode"] == pub.recovery.CANCELLED_MERGE_GROUP_RECOVERY_MODE
    assert prior["run_id"] == 123
    with pytest.raises(gate.PublishBlocked, match=r"RECOVERY_ALLOWANCE_SPENT.*re-enqueue"):
        pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)
    assert len(transport.writes) == 1


@pytest.mark.parametrize(
    "case,expected_error",
    [
        ("still-queued", r"RECOVERY_STILL_QUEUED:.*pr-dequeue"),
        ("failing-job", "RECOVERY_LOOKUP_UNKNOWN"),
        ("failing-step-in-cancelled-job", "RECOVERY_LOOKUP_UNKNOWN"),
        ("missing-steps-field", "RECOVERY_LOOKUP_UNKNOWN"),
        ("missing-step-conclusion-key", "RECOVERY_LOOKUP_UNKNOWN"),
        ("missing-job-status", "RECOVERY_LOOKUP_UNKNOWN"),
        ("incomplete-job-status", "RECOVERY_LOOKUP_UNKNOWN"),
        ("wrong-workflow", "RECOVERY_LOOKUP_UNKNOWN"),
        ("missing-workflow-path", "RECOVERY_LOOKUP_UNKNOWN"),
        ("jobs-missing-total-count", "RECOVERY_EVIDENCE_MISSING"),
        ("jobs-missing-total-count-nonempty", "RECOVERY_LOOKUP_UNKNOWN"),
        ("jobs-duplicate-id-across-pages", "RECOVERY_LOOKUP_UNKNOWN"),
        ("jobs-changing-total-count", "RECOVERY_LOOKUP_UNKNOWN"),
        ("non-cancelled-run", "RECOVERY_LOOKUP_UNKNOWN"),
        ("partial-artifacts", "RECOVERY_LOOKUP_UNKNOWN"),
        ("artifact-missing-name", "RECOVERY_LOOKUP_UNKNOWN"),
        ("artifact-blank-name", "RECOVERY_LOOKUP_UNKNOWN"),
        ("failed-tests-in-evidence", "RECOVERY_TEST_FAILURE_FORBIDDEN"),
        ("missing-infra-diagnosis", "RECOVERY_INFRA_DIAGNOSIS_REQUIRED"),
        ("missing-undermines-approval", "RECOVERY_REVIEW_DISPOSITION_REQUIRED"),
        ("empty-jobs-missing-infra-diagnosis", "RECOVERY_INFRA_DIAGNOSIS_REQUIRED"),
        ("conflicting-pr-association", "RECOVERY_PR_UNKNOWN"),
        ("pr-merge-conflicting-pr-association", "RECOVERY_PR_UNKNOWN"),
        ("queue-disabled", "RECOVERY_QUEUE_REQUIRED"),
        ("unready-pr", "OPSEC: merge refused"),
        ("unapproved-pr", "RECOVERY_APPROVAL_MISSING"),
        ("missing-evidence", "RECOVERY_EVIDENCE_MISSING"),
        ("job-id-mismatch", "RECOVERY_EVIDENCE_MISMATCH"),
        ("pr-merge-failing-job", "RECOVERY_LOOKUP_UNKNOWN"),
    ],
)
def test_cancelled_merge_group_no_artifact_refuses_on_failure_or_invalid_state(setup, case, expected_error):
    """Defect class: still-queued PR, failing job/step, wrong workflow, incomplete pagination/rows, non-cancelled run, missing infra diagnosis, conflicting PR identity, failed_tests, or unmet merge gates refuse without spending allowance."""
    root, transport = setup
    transport.event = "merge_group"
    transport.conclusion = "cancelled"
    transport.artifacts_response = {"total_count": 0, "artifacts": []}
    transport.queued = False
    transport.jobs = [
        {"id": 100, "status": "completed", "conclusion": "success", "steps": [{"name": "pytest", "conclusion": "success"}]},
        {"id": 456, "status": "completed", "conclusion": "cancelled", "steps": [{"name": "pytest", "conclusion": "cancelled"}]},
    ]
    transport.proof = {
        "pr": 42,
        "head": HEAD,
        "run_id": 123,
        "job_ids": [456],
        "tested_sha": TESTED,
        "diagnosis": "infrastructure",
        "undermines_approval": False,
        "failure_evidence": "cancelled by GitHub",
        "unrelated_to_diff": "repository transfer cancelled run",
    }

    if case == "still-queued":
        transport.queued = True
    elif case == "failing-job":
        transport.jobs = [
            {"id": 456, "status": "completed", "conclusion": "cancelled", "steps": [{"name": "pytest", "conclusion": "cancelled"}]},
            {"id": 457, "status": "completed", "conclusion": "failure", "steps": [{"name": "pytest", "conclusion": "failure"}]},
        ]
        transport.proof["job_ids"] = [456, 457]
    elif case == "failing-step-in-cancelled-job":
        transport.jobs[1]["steps"] = [{"name": "pytest", "conclusion": "failure"}, {"name": "post", "conclusion": "cancelled"}]
    elif case == "missing-steps-field":
        del transport.jobs[1]["steps"]
    elif case == "missing-step-conclusion-key":
        transport.jobs[1]["steps"] = [{"name": "pytest"}]
    elif case == "missing-job-status":
        del transport.jobs[1]["status"]
    elif case == "incomplete-job-status":
        transport.jobs[1]["status"] = "in_progress"
    elif case == "wrong-workflow":
        transport.workflow_path = ".github/workflows/security.yml"
    elif case == "missing-workflow-path":
        transport.workflow_path = None
    elif case == "jobs-missing-total-count":
        transport.jobs_pages = [{"jobs": []}]
        transport.proof["job_ids"] = []
    elif case == "jobs-missing-total-count-nonempty":
        transport.jobs_pages = [{"jobs": transport.jobs}]
    elif case == "jobs-duplicate-id-across-pages":
        dup = {"id": 456, "status": "completed", "conclusion": "cancelled", "steps": [{"name": "pytest", "conclusion": "cancelled"}]}
        transport.jobs_pages = [{"total_count": 2, "jobs": [dup]}, {"total_count": 2, "jobs": [dup]}]
    elif case == "jobs-changing-total-count":
        transport.jobs_pages = [
            {"total_count": 1, "jobs": [transport.jobs[0]]},
            {"total_count": 2, "jobs": [transport.jobs[1]]},
        ]
    elif case == "non-cancelled-run":
        transport.conclusion = "failure"
        transport.jobs[1]["conclusion"] = "failure"
    elif case == "partial-artifacts":
        transport.artifacts_response = {"total_count": 2, "artifacts": []}
    elif case == "artifact-missing-name":
        transport.artifacts_response = {"total_count": 1, "artifacts": [{"id": 77, "expired": False}]}
    elif case == "artifact-blank-name":
        transport.artifacts_response = {"total_count": 1, "artifacts": [{"id": 77, "name": "   ", "expired": False}]}
    elif case == "failed-tests-in-evidence":
        transport.proof["failed_tests"] = ["tests/test_x.py::test_fail"]
    elif case == "missing-infra-diagnosis":
        del transport.proof["diagnosis"]
    elif case == "missing-undermines-approval":
        del transport.proof["undermines_approval"]
    elif case == "empty-jobs-missing-infra-diagnosis":
        transport.jobs = [
            {"id": 100, "status": "completed", "conclusion": "success", "steps": [{"name": "pytest", "conclusion": "success"}]},
        ]
        transport.proof["job_ids"] = []
        del transport.proof["diagnosis"]
    elif case in {"conflicting-pr-association", "pr-merge-conflicting-pr-association"}:
        transport.associations = [{"number": 99}]
    elif case == "queue-disabled":
        transport.merge_queue_enabled = False
    elif case == "unready-pr":
        transport.merge_state = "DIRTY"
    elif case == "unapproved-pr":
        transport.approved = False
    elif case == "missing-evidence":
        transport.proof = None
    elif case == "job-id-mismatch":
        transport.proof["job_ids"] = [999]
    elif case == "pr-merge-failing-job":
        transport.jobs = [
            {"id": 456, "status": "completed", "conclusion": "cancelled", "steps": [{"name": "pytest", "conclusion": "cancelled"}]},
            {"id": 457, "status": "completed", "conclusion": "failure", "steps": [{"name": "pytest", "conclusion": "failure"}]},
        ]
        transport.proof.update(
            job_ids=[456, 457], diagnosis="infrastructure", undermines_approval=False, failed_tests=[]
        )

    if case in {"pr-merge-failing-job", "pr-merge-conflicting-pr-association"}:
        with pytest.raises(gate.PublishBlocked, match=expected_error):
            pub.publish(
                "pr-merge",
                number=42,
                repo="unit/public",
                match_head=HEAD,
                expect_queue="true",
                recovery_run_id=123,
                cwd=root,
                env={},
                runner=transport,
            )
    else:
        with pytest.raises(gate.PublishBlocked, match=expected_error):
            pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)
    assert transport.writes == []
    assert pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, HEAD) is None


@pytest.mark.parametrize("mode", ["single-in-progress-pr", "multiple-incoherent-noncompleted", "neutral-skipped-passing"])
def test_incoherent_check_row_all_green_run_recovers_with_full_rerun(setup, mode):
    """Defect class: completed all-green PR run with an incoherent check row (non-completed status with conclusion and completed_at set) recovers via governed full-run rerun without --failed while sharing the one-per-head allowance."""
    root, transport = setup
    transport.event = "pull_request"
    transport.status = "completed"
    transport.conclusion = "success" if mode != "neutral-skipped-passing" else "neutral"
    completed_at = "2026-11-25T21:54:06Z"
    if mode == "single-in-progress-pr":
        transport.jobs = [
            {
                "id": 100,
                "run_id": 123,
                "run_attempt": 1,
                "head_sha": TESTED,
                "status": "completed",
                "conclusion": "success",
                "completed_at": completed_at,
                "steps": [{"name": "Run checks", "status": "completed", "conclusion": "success", "completed_at": completed_at}],
            },
            {
                "id": 456,
                "run_id": 123,
                "run_attempt": 1,
                "head_sha": TESTED,
                "status": "in_progress",
                "conclusion": "success",
                "completed_at": completed_at,
                "steps": [
                    {"name": "Lint", "status": "completed", "conclusion": "success", "completed_at": completed_at},
                    {"name": "Skip cache", "status": "completed", "conclusion": "skipped", "completed_at": completed_at},
                ],
            },
        ]
        incoherent_ids = [456]
    elif mode == "multiple-incoherent-noncompleted":
        transport.jobs = [
            {
                "id": 456,
                "run_id": 123,
                "run_attempt": 1,
                "head_sha": TESTED,
                "status": "in_progress",
                "conclusion": "success",
                "completed_at": completed_at,
                "steps": [{"name": "Lint", "status": "completed", "conclusion": "success", "completed_at": completed_at}],
            },
            {
                "id": 457,
                "run_id": 123,
                "run_attempt": 1,
                "head_sha": TESTED,
                "status": "queued",
                "conclusion": "skipped",
                "completed_at": completed_at,
                "steps": [],
            },
        ]
        incoherent_ids = [456, 457]
    else:
        transport.jobs = [
            {
                "id": 100,
                "run_id": 123,
                "run_attempt": 1,
                "head_sha": TESTED,
                "status": "completed",
                "conclusion": "skipped",
                "completed_at": completed_at,
                "steps": [],
            },
            {
                "id": 456,
                "run_id": 123,
                "run_attempt": 1,
                "head_sha": TESTED,
                "status": "waiting",
                "conclusion": "neutral",
                "completed_at": completed_at,
                "steps": [{"name": "Check", "status": "completed", "conclusion": "neutral", "completed_at": completed_at}],
            },
        ]
        incoherent_ids = [456]
    transport.proof = {
        "pr": 42,
        "head": HEAD,
        "run_id": 123,
        "job_ids": incoherent_ids,
        "tested_sha": TESTED,
        "failure_evidence": "job row reports non-completed status with passing conclusion and completed_at set",
        "unrelated_to_diff": "GitHub check-run state inconsistency on completed green run",
    }

    result = pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)
    assert result.returncode == 0
    assert transport.writes == [["gh", "run", "rerun", "123", "--repo", "unit/public"]]
    prior = pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, HEAD)
    assert prior is not None
    assert prior["action"] == "run-rerun"
    assert prior["recovery_mode"] == pub.recovery.INCOHERENT_CHECK_RECOVERY_MODE
    assert prior["job_ids"] == incoherent_ids
    with pytest.raises(gate.PublishBlocked, match=r"RECOVERY_ALLOWANCE_SPENT.*run-rerun"):
        pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)
    assert len(transport.writes) == 1

    # A failed run with any failing job still uses failed-only (--failed) on a new head,
    # even when the evidence comment carries a spoofed recovery_mode field (F1).
    transport.head = NEW_HEAD
    transport.conclusion = "failure"
    transport.jobs = [
        {
            "id": 456,
            "run_id": 123,
            "run_attempt": 1,
            "head_sha": TESTED,
            "status": "completed",
            "conclusion": "failure",
            "completed_at": completed_at,
            "steps": [{"name": "Checkout", "status": "completed", "conclusion": "failure", "completed_at": completed_at}],
        },
        {
            "id": 457,
            "run_id": 123,
            "run_attempt": 1,
            "head_sha": TESTED,
            "status": "in_progress",
            "conclusion": "success",
            "completed_at": completed_at,
            "steps": [{"name": "Lint", "status": "completed", "conclusion": "success", "completed_at": completed_at}],
        },
    ]
    transport.proof = {
        "pr": 42,
        "head": NEW_HEAD,
        "run_id": 123,
        "job_ids": [456],
        "tested_sha": TESTED,
        "recovery_mode": pub.recovery.INCOHERENT_CHECK_RECOVERY_MODE,
        "failure_evidence": "runner checkout failure on job 456",
        "unrelated_to_diff": "failed before changed code ran",
    }
    failed_result = pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)
    assert failed_result.returncode == 0
    assert transport.writes[-1] == ["gh", "run", "rerun", "123", "--repo", "unit/public", "--failed"]
    failed_prior = pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, NEW_HEAD)
    assert failed_prior is not None
    assert "recovery_mode" not in failed_prior


@pytest.mark.parametrize(
    "case,expected_error",
    [
        ("coherent-all-green", r"RECOVERY_RUN_INVALID: coherent all-green run"),
        ("coherent-all-green-no-evidence", r"RECOVERY_RUN_INVALID: coherent all-green run"),
        ("running-job-no-conclusion", "RECOVERY_RUN_INVALID"),
        ("incoherent-missing-completed-at", "RECOVERY_RUN_INVALID"),
        ("incoherent-invalid-completed-at", "RECOVERY_RUN_INVALID"),
        ("incoherent-invalid-offset-minutes", "RECOVERY_RUN_INVALID"),
        ("incoherent-invalid-offset-hours", "RECOVERY_RUN_INVALID"),
        ("coherent-missing-completed-at", "RECOVERY_RUN_INVALID"),
        ("step-missing-completed-at", "RECOVERY_RUN_INVALID"),
        ("step-invalid-completed-at", "RECOVERY_RUN_INVALID"),
        ("unhashable-job-conclusion", "RECOVERY_RUN_INVALID"),
        ("unhashable-step-conclusion", "RECOVERY_RUN_INVALID"),
        ("unhashable-run-conclusion", "RECOVERY_RUN_INVALID"),
        ("failed-run-malformed-sibling-conclusion", "RECOVERY_RUN_INVALID"),
        ("failed-run-unknown-sibling-conclusion", "RECOVERY_RUN_INVALID"),
        ("failed-run-malformed-sibling-id", "RECOVERY_RUN_INVALID"),
        ("failed-run-malformed-sibling-id-no-total-count", "RECOVERY_RUN_INVALID"),
        ("failed-run-non-dict-job-row", "RECOVERY_RUN_INVALID"),
        ("merge-group-incoherent-run", "RECOVERY_RUN_INVALID"),
        ("non-pr-event-with-pr-association", "RECOVERY_RUN_INVALID"),
        ("malformed-pr-association-head-null", "RECOVERY_RUN_INVALID"),
        ("malformed-pr-association-head-sha", "RECOVERY_RUN_INVALID"),
        ("failing-job-on-green-run", "RECOVERY_RUN_INVALID"),
        ("failing-step-on-incoherent-job", "RECOVERY_RUN_INVALID"),
        ("incomplete-step-on-incoherent-job", "RECOVERY_RUN_INVALID"),
        ("missing-steps-field", "RECOVERY_RUN_INVALID"),
        ("unknown-job-status", "RECOVERY_RUN_INVALID"),
        ("mismatched-job-run-id", "RECOVERY_RUN_INVALID"),
        ("mismatched-job-head-sha", "RECOVERY_RUN_INVALID"),
        ("mismatched-job-run-attempt", "RECOVERY_RUN_INVALID"),
        ("empty-jobs", "RECOVERY_RUN_INVALID"),
        ("jobs-missing-total-count", "RECOVERY_LOOKUP_UNKNOWN"),
        ("uncompleted-run", "RECOVERY_RUN_INVALID"),
        ("unapproved-pr", "RECOVERY_APPROVAL_MISSING"),
        ("missing-evidence", "RECOVERY_EVIDENCE_MISSING"),
        ("job-id-mismatch", "RECOVERY_EVIDENCE_MISMATCH"),
        ("tested-sha-mismatch", "RECOVERY_EVIDENCE_MISMATCH"),
        ("prior-attempt", r"RECOVERY_ALLOWANCE_SPENT.*prior workflow"),
        ("failed-tests-in-evidence", "RECOVERY_TEST_FAILURE_FORBIDDEN"),
        ("undermines-approval", "RECOVERY_REVIEW_DISPOSITION_REQUIRED"),
        ("non-infra-diagnosis", "RECOVERY_INFRA_DIAGNOSIS_REQUIRED"),
        ("head-moved-during-preflight", "RECOVERY_HEAD_MOVED"),
        ("pr-merge-incoherent-run", "RECOVERY_RUN_INVALID"),
    ],
)
def test_coherent_or_invalid_all_green_run_refuses_recovery(setup, case, expected_error):
    """Defect class: coherent all-green runs (nothing to recover), incomplete/failing/malformed job or step rows, invalid timestamps, unhashable conclusions, incomplete pagination, missing gates, or pr-merge misuse refuse without writing or consuming allowance."""
    root, transport = setup
    completed_at = "2026-11-25T21:54:06Z"
    transport.event = "pull_request"
    transport.status = "completed"
    transport.conclusion = "success"
    transport.jobs = [
        {
            "id": 100,
            "run_id": 123,
            "run_attempt": 1,
            "head_sha": TESTED,
            "status": "completed",
            "conclusion": "success",
            "completed_at": completed_at,
            "steps": [{"name": "Run checks", "status": "completed", "conclusion": "success", "completed_at": completed_at}],
        },
        {
            "id": 456,
            "run_id": 123,
            "run_attempt": 1,
            "head_sha": TESTED,
            "status": "in_progress",
            "conclusion": "success",
            "completed_at": completed_at,
            "steps": [{"name": "Lint", "status": "completed", "conclusion": "success", "completed_at": completed_at}],
        },
    ]
    transport.proof = {
        "pr": 42,
        "head": HEAD,
        "run_id": 123,
        "job_ids": [456],
        "tested_sha": TESTED,
        "failure_evidence": "job 456 reports in_progress with conclusion success and completed_at set",
        "unrelated_to_diff": "GitHub check-run state inconsistency",
    }

    if case == "coherent-all-green":
        transport.jobs[1]["status"] = "completed"
    elif case == "coherent-all-green-no-evidence":
        transport.jobs[1]["status"] = "completed"
        transport.proof = None
    elif case == "running-job-no-conclusion":
        transport.jobs[1]["conclusion"] = None
        transport.jobs[1]["completed_at"] = None
    elif case == "incoherent-missing-completed-at":
        transport.jobs[1]["completed_at"] = None
    elif case == "incoherent-invalid-completed-at":
        transport.jobs[1]["completed_at"] = "not-a-timestamp"
    elif case == "incoherent-invalid-offset-minutes":
        transport.jobs[1]["completed_at"] = "2026-11-25T21:54:06+00:99"
    elif case == "incoherent-invalid-offset-hours":
        transport.jobs[1]["completed_at"] = "2026-11-25T21:54:06+24:00"
    elif case == "coherent-missing-completed-at":
        transport.jobs[0]["completed_at"] = None
    elif case == "step-missing-completed-at":
        transport.jobs[1]["steps"] = [{"name": "Lint", "status": "completed", "conclusion": "success"}]
    elif case == "step-invalid-completed-at":
        transport.jobs[1]["steps"] = [
            {"name": "Lint", "status": "completed", "conclusion": "success", "completed_at": "2026-11-25T21:54:06+00:99"}
        ]
    elif case == "unhashable-job-conclusion":
        transport.jobs[1]["conclusion"] = ["success"]
    elif case == "unhashable-step-conclusion":
        transport.jobs[1]["steps"] = [
            {"name": "Lint", "status": "completed", "conclusion": ["success"], "completed_at": completed_at}
        ]
    elif case == "unhashable-run-conclusion":
        transport.conclusion = ["success"]
    elif case == "failed-run-malformed-sibling-conclusion":
        transport.conclusion = "failure"
        transport.jobs = [
            {"id": 456, "status": "completed", "conclusion": "failure", "completed_at": completed_at, "steps": []},
            {"id": 457, "status": "completed", "conclusion": ["failure"], "completed_at": completed_at, "steps": []},
        ]
    elif case == "failed-run-unknown-sibling-conclusion":
        transport.conclusion = "failure"
        transport.jobs = [
            {"id": 456, "status": "completed", "conclusion": "failure", "completed_at": completed_at, "steps": []},
            {"id": 457, "status": "completed", "conclusion": "bogus", "completed_at": completed_at, "steps": []},
        ]
    elif case == "failed-run-malformed-sibling-id":
        transport.conclusion = "failure"
        transport.jobs_pages = [
            {
                "total_count": 2,
                "jobs": [
                    {"id": 456, "status": "completed", "conclusion": "failure"},
                    {"id": [457], "status": "completed", "conclusion": "failure"},
                ],
            }
        ]
    elif case == "failed-run-malformed-sibling-id-no-total-count":
        transport.conclusion = "failure"
        transport.jobs_pages = [
            {
                "jobs": [
                    {"id": 456, "status": "completed", "conclusion": "failure"},
                    {"id": [457], "status": "completed", "conclusion": "failure"},
                ]
            }
        ]
    elif case == "failed-run-non-dict-job-row":
        transport.conclusion = "failure"
        transport.jobs_pages = [
            {
                "total_count": 2,
                "jobs": [
                    {"id": 456, "status": "completed", "conclusion": "failure"},
                    "not-a-job-dict",
                ],
            }
        ]
    elif case == "merge-group-incoherent-run":
        transport.event = "merge_group"
        transport.proof.update(
            diagnosis="infrastructure",
            undermines_approval=False,
            failed_tests=[],
            queue_group_diff={"base_sha": "d" * 40, "head_sha": TESTED, "paths": ["scripts/build.py"]},
        )
    elif case == "non-pr-event-with-pr-association":
        transport.event = "push"
        transport.associations = [{"number": 42, "head": {"sha": HEAD}}]
    elif case == "malformed-pr-association-head-null":
        transport.associations = [{"number": 42, "head": None}]
    elif case == "malformed-pr-association-head-sha":
        transport.associations = [{"number": 42, "head": {"sha": "not-a-sha"}}]
    elif case == "failing-job-on-green-run":
        transport.jobs[0]["conclusion"] = "failure"
    elif case == "failing-step-on-incoherent-job":
        transport.jobs[1]["steps"] = [
            {"name": "Lint", "status": "completed", "conclusion": "failure", "completed_at": completed_at}
        ]
    elif case == "incomplete-step-on-incoherent-job":
        transport.jobs[1]["steps"] = [
            {"name": "Lint", "status": "in_progress", "conclusion": "success", "completed_at": completed_at}
        ]
    elif case == "missing-steps-field":
        del transport.jobs[1]["steps"]
    elif case == "unknown-job-status":
        transport.jobs[1]["status"] = "bogus"
    elif case == "mismatched-job-run-id":
        transport.jobs[1]["run_id"] = 999
    elif case == "mismatched-job-head-sha":
        transport.jobs[1]["head_sha"] = HEAD
    elif case == "mismatched-job-run-attempt":
        transport.jobs[1]["run_attempt"] = 2
    elif case == "empty-jobs":
        transport.jobs = []
    elif case == "jobs-missing-total-count":
        transport.jobs_pages = [{"jobs": transport.jobs}]
    elif case == "uncompleted-run":
        transport.status = "in_progress"
    elif case == "unapproved-pr":
        transport.approved = False
    elif case == "missing-evidence":
        transport.proof = None
    elif case == "job-id-mismatch":
        transport.proof["job_ids"] = [999]
    elif case == "tested-sha-mismatch":
        transport.proof["tested_sha"] = HEAD
    elif case == "prior-attempt":
        transport.attempt = 2
    elif case == "failed-tests-in-evidence":
        transport.proof["failed_tests"] = ["tests/test_x.py::test_fail"]
    elif case == "undermines-approval":
        transport.proof["undermines_approval"] = True
    elif case == "non-infra-diagnosis":
        transport.proof["diagnosis"] = "test_failure"
    elif case == "head-moved-during-preflight":
        transport.moved = True
    elif case == "pr-merge-incoherent-run":
        transport.event = "merge_group"
        transport.proof.update(diagnosis="infrastructure", undermines_approval=False, failed_tests=[])

    if case == "pr-merge-incoherent-run":
        with pytest.raises(gate.PublishBlocked, match=expected_error):
            pub.publish(
                "pr-merge",
                number=42,
                repo="unit/public",
                match_head=HEAD,
                expect_queue="true",
                recovery_run_id=123,
                cwd=root,
                env={},
                runner=transport,
            )
    else:
        with pytest.raises(gate.PublishBlocked, match=expected_error):
            pub.publish("run-rerun", number=123, repo="unit/public", cwd=root, env={}, runner=transport)
    assert transport.writes == []
    assert pub.recovery.first_attempt(pub.recovery.ledger_path(root), "github.com/unit/public", 42, HEAD) is None


from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")


# learn-ukrainian PR #14086 (#2985): three required runs failed in actions/checkout with curl network
# errors; advisory job 155420976486 (continue-on-error) failed the same way inside run 50377654367,
# which GitHub concluded success.
_OUTAGE_REPO = "agentic-machinery/machinery"
_OUTAGE_RUNS = {
    50377587125: ("failure", [(155420700001, "failure")]),
    50377654136: ("failure", [(155420700002, "failure"), (155420700003, "success")]),
    50377586420: ("failure", [(155420700004, "failure")]),
    50377654367: ("success", [(155420976486, "failure"), (155420976487, "success")]),
}
_ADVISORY_RUN = 50377654367


def _outage_reads(*, runs=None, failed_tests_run=None, advisory_record=True):
    """Live reads and trusted records of a head whose failed jobs are checkout network errors only."""
    runs = _OUTAGE_RUNS if runs is None else runs
    api, check_runs, failing_rows, records = {}, [], [], []
    for run_id, (conclusion, jobs) in runs.items():
        api[f"repos/{_OUTAGE_REPO}/actions/runs/{run_id}"] = {
            "id": run_id, "event": "pull_request", "status": "completed", "conclusion": conclusion,
            "run_attempt": 1, "head_sha": HEAD, "pull_requests": [{"number": 42, "head": {"sha": HEAD}}],
            "check_suite_id": run_id + 1, "workflow_id": run_id + 2, "name": f"wf-{run_id}",
        }
        api[f"repos/{_OUTAGE_REPO}/actions/runs/{run_id}/jobs?per_page=100"] = {
            "total_count": len(jobs),
            "jobs": [{"id": job, "run_id": run_id, "status": "completed", "conclusion": result}
                     for job, result in jobs],
        }
        for job, result in jobs:
            url = f"https://github.com/{_OUTAGE_REPO}/actions/runs/{run_id}/job/{job}"
            check_runs.append({
                "id": job, "name": f"job-{job}", "head_sha": HEAD, "status": "completed",
                "conclusion": result, "app": {"slug": "github-actions", "id": 15368},
                "check_suite": {"id": run_id + 1}, "details_url": url,
                "started_at": "2026-12-18T20:02:00Z", "completed_at": "2026-12-18T20:03:00Z",
            })
            if result == "failure":
                failing_rows.append({"__typename": "CheckRun", "name": f"job-{job}", "detailsUrl": url})
        if run_id != _ADVISORY_RUN or advisory_record:
            records.append({
                "pr": 42, "head": HEAD, "run_id": run_id, "tested_sha": HEAD,
                "job_ids": [job for job, result in jobs if result == "failure"],
                "diagnosis": "infrastructure", "undermines_approval": False,
                "failure_evidence": "actions/checkout: curl network error before any step of the change ran",
                "unrelated_to_diff": "GitHub-side network outage; zero test nodes ran",
                **({"failed_tests": ["tests/test_x.py::test_y"]} if run_id == failed_tests_run else {}),
            })
    api[f"repos/{_OUTAGE_REPO}/commits/{HEAD}/check-runs?filter=all&per_page=100"] = {
        "total_count": len(check_runs), "check_runs": check_runs,
    }
    comment = {"id": 7, "user": {"login": "fleet-bot"}, "author_association": "MEMBER",
               "body": "\n".join(f"<!-- ci-recovery-evidence {json.dumps(record)} -->" for record in records)}
    return failing_rows, api.get, lambda: ([comment], "fleet-bot")


def _prove_outage(**shape):
    failing_rows, get_json, context = _outage_reads(**shape)
    return pub.recovery.require_infrastructure_failures(
        _OUTAGE_REPO, 42, HEAD, failing_rows, get_json=get_json, evidence_context=context,
    )


def test_advisory_continue_on_error_failure_does_not_invalidate_infrastructure_evidence():
    """Defect class: a failed continue-on-error job in a run concluded success voids valid infrastructure evidence.

    AC-01 (#2985): with every failed job diagnosed, the #14086 shape proves the three failed required
    runs; the advisory run is diagnosed but not returned for rerun.
    """
    proofs = _prove_outage()
    assert sorted(proof["run_id"] for proof in proofs) == sorted(
        run_id for run_id, (conclusion, _jobs) in _OUTAGE_RUNS.items() if conclusion == "failure"
    )


@pytest.mark.parametrize("run_id", [50377654136, _ADVISORY_RUN], ids=["required-run", "advisory-run"])
def test_failed_test_node_in_any_run_invalidates_infrastructure_evidence(run_id):
    """Defect class: an advisory exemption lets a failing test node pass as infrastructure.

    AC-02 (#2985): a trusted record naming a failed test node refuses, whether its run is required or advisory.
    """
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_TEST_FAILURE_FORBIDDEN"):
        _prove_outage(failed_tests_run=run_id)


def test_undiagnosed_advisory_failure_never_passes_as_infrastructure():
    """Defect class: an advisory job failure with no record, which may be a failed test node, passes as infrastructure.

    A passing run conclusion cannot tell a checkout outage from a failed test, so the advisory job needs its record.
    """
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_EVIDENCE_MISSING"):
        _prove_outage(advisory_record=False)


def test_advisory_failures_alone_never_prove_a_recovery():
    """Defect class: an advisory exemption admits a head with no failed run proven."""
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_RUN_INVALID: only advisory jobs failed"):
        _prove_outage(runs={_ADVISORY_RUN: _OUTAGE_RUNS[_ADVISORY_RUN]})

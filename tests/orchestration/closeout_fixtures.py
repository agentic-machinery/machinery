"""Verbatim helpers from LU tests/orchestration/test_closeout_run_evidence.py at 5aba2adb.

Only the existing package-3 import codemod was applied before extraction.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from lu_machinery.opsec import prepublish
from lu_machinery.orchestration import lifecycle_observation as lo
from lu_machinery.orchestration import task_lifecycle as tl
from tests.orchestration.test_task_lifecycle import HEAD, MERGE, NOW, REVIEW_URL, _identity, _observation

RUN_URL = "https://github.com/org/repo/actions/runs/123"


JOB_URL = RUN_URL + "/job/456"


BODY = "- [x] **AC-RUN** — The criterion has executed tests and CI.\n"


def evidence(ledger, kind, *, ac_id="AC-RUN", url=JOB_URL, details=None):
    return tl.add_evidence(
        ledger, ac_id=ac_id, evidence_type=kind, summary="criterion evidence",
        url=url, commit=HEAD, details=details or {}, recorded_at=NOW,
    )[0]


@pytest.fixture
def bound_case():
    snapshot = tl.build_ac_snapshot(BODY, {
        "AC-RUN": {"due_state": "MERGED", "required_evidence": ["test", "ci", "review"]},
    }, finalized_at=NOW)
    ledger = tl.build_lifecycle(_identity(), author_family="codex", ac_snapshot=snapshot,
                                required_checks=["CI Gate"], now=NOW, pr_number=77)
    ledger = evidence(ledger, "test", details={"step_names": ["Run criterion tests"]})
    ledger = evidence(ledger, "review", url=REVIEW_URL, details={
        "author_family": "codex", "reviewer_family": "claude", "verdict": "pass",
    })
    ledger, _, _ = tl.reconcile(ledger, _observation(BODY), now=NOW)
    pull = {
        "number": 77, "html_url": "https://github.com/org/repo/pull/77", "merged": True,
        "merged_at": NOW, "merge_commit_sha": MERGE, "state": "closed", "head": {"sha": HEAD},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
        "created_at": "2026-07-16T08:00:00Z",
    }
    run = {
        "id": 123, "run_attempt": 2, "repository": {"full_name": "org/repo"},
        "event": "merge_group", "head_sha": MERGE, "head_branch": "gh-readonly-queue/main/pr-77-abcdef",
        "html_url": RUN_URL, "path": ".github/workflows/ci.yml", "status": "completed", "conclusion": "success",
        "created_at": "2026-07-16T09:00:00Z", "run_started_at": "2026-07-16T09:01:00Z",
    }
    step = {"name": "Run criterion tests", "status": "completed", "conclusion": "success",
            "started_at": "2026-07-16T09:02:00Z", "completed_at": "2026-07-16T09:03:00Z"}
    job = {"id": 456, "run_id": 123, "run_attempt": 2, "head_sha": MERGE, "html_url": JOB_URL,
           "name": "CI Gate", "status": "completed", "conclusion": "success",
           "started_at": "2026-07-16T09:01:00Z", "completed_at": "2026-07-16T09:05:00Z", "steps": [step]}
    return ledger, _observation(BODY, pr_state="MERGED", clean=True), pull, run, [job]


def derive(case):
    ledger, observation, pull, run, jobs = case
    return lo.merged_run_evidence(ledger, observation, pull=pull, run=run, jobs=jobs, now=NOW)


def closeout_reads(case, root):
    """merge_closeout._closeout_api stand-in answering the case's named GitHub reads, read at call time."""
    _, _, pull, run, jobs = case

    def api(request_root, request):
        assert request_root == root
        assert request.fields["repo"] == "org/repo"
        return {
            "read-pull": pull, "read-runs": [{"total_count": 1, "workflow_runs": [run]}],
            "read-run": run, "read-jobs": [{"total_count": len(jobs), "jobs": jobs}],
        }[request.verb]

    return api


def fleet_row(monkeypatch, **row):
    """Register the case repository (org/repo) as the only fleet_repos.yaml row, with the given keys."""
    monkeypatch.setattr(prepublish, "catalog", lambda: {"case": {"github": "org/repo", "default": True, **row}})


def queue_status(enabled):
    return {"data": {"repository": {"pullRequest": {
        "isMergeQueueEnabled": enabled, "number": 77, "state": "MERGED", "merged": True,
        "headRefOid": HEAD, "headRefName": "codex/42-closeout", "baseRefName": "main",
    }}}}


@pytest.fixture
def direct_case(bound_case, monkeypatch, tmp_path):
    """Four required workflows, including one with two required jobs."""
    from lu_machinery.orchestration import merge_closeout as mc

    ledger, observation, pull, template, (job,) = bound_case
    branch = observation["github"]["pr"]["head_branch"]
    pull["head"].update(ref=branch, repo={"full_name": "org/repo"})
    mode = queue_status(False)
    runs, jobs, checks = [], {}, []
    for i, names in enumerate([["Lint"], ["Build", "Docs"], ["Smoke"], ["CI Gate"]]):
        number = 120 + i
        url = f"https://github.com/org/repo/actions/runs/{number}"
        runs.append(dict(template, id=number, head_sha=HEAD, head_branch=branch, workflow_id=700 + i,
                         head_repository=pull["head"]["repo"], event="pull_request", pull_requests=[],
                         path=f".github/workflows/test-{i}.yml", html_url=url))
        jobs[number] = []
        for name in names:
            job_id = 452 + len(checks)
            link = f"{url}/job/{job_id}"
            jobs[number].append(dict(job, id=job_id, name=name, head_sha=HEAD, run_id=number, html_url=link))
            checks.append({"name": name, "status": "COMPLETED", "conclusion": "SUCCESS", "url": link,
                           "workflowId": 700 + i, "appSlug": "github-actions", "appId": 15368,
                           "startedAt": job["started_at"], "completedAt": job["completed_at"]})
    ledger["required_checks"] = [row["name"] for row in checks]
    observation["github"]["pr"]["checks"] = checks
    fleet_row(monkeypatch, required_workflow=[run["path"] for run in runs])

    def transport(argv, **kwargs):
        assert kwargs["fresh"] and kwargs["cwd"] == tmp_path
        endpoint = urlsplit(argv[4])
        query = parse_qs(endpoint.query)
        path = endpoint.path.removeprefix("repos/org/repo/")
        if path == "graphql":
            request = json.loads(Path(argv[6]).read_text())
            assert "isMergeQueueEnabled" in request["query"]
            assert request["variables"] == {"owner": "org", "name": "repo", "branch": "main", "number": 77}
            response = mode
        elif path == "pulls/77":
            response = pull
        elif path == "actions/runs":
            assert argv[-2:] == ["--paginate", "--slurp"]
            if query.get("event") == ["merge_group"]:
                assert query["head_sha"] == [MERGE]
                response = [{"total_count": 0, "workflow_runs": []}]
            else:
                assert query["head_sha"] == [HEAD] and "event" not in query
                response = [{"total_count": len(runs), "workflow_runs": runs}]
        else:
            assert path.startswith("actions/runs/")
            number = int(path.split("/")[2])
            if path.endswith("/jobs"):
                response = [{"total_count": len(jobs[number]), "jobs": jobs[number]}]
            else:
                response = next(row for row in runs if row["id"] == number)
        return subprocess.CompletedProcess(argv, 0, json.dumps(response), "")

    monkeypatch.setattr(mc.github_client, "run", transport)
    monkeypatch.setattr(mc, "_gh_json", lambda *a, **k: [[{"number": 77, "head": {"label": f"org:{branch}"}}]])
    return ledger, observation, pull, mode["data"]["repository"]["pullRequest"], runs, jobs

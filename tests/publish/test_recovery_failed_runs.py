"""One recovery allowance reruns every failed PR run that is proven CI infrastructure (#2985)."""

from __future__ import annotations

import json
import subprocess

import pytest

from lu_machinery.opsec import prepublish as gate
from lu_machinery.publish import github as pub
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.test_ci_recovery import HEAD, setup  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")

REPO = "unit/public"
FAILED_RUNS = (123, 124, 125)
ADVISORY_RUN = 126


class Outage:
    """The PR #14086 shape: three failed runs and one failed advisory job in a run concluded success."""

    def __init__(self, transport):
        self.transport = transport
        self.writes = transport.writes
        self.refuse_rerun_of = None
        self.runs, self.jobs, self.records = {}, {}, {}
        for run_id in (*FAILED_RUNS, ADVISORY_RUN):
            self.add(run_id, "success" if run_id == ADVISORY_RUN else "failure")

    def add(self, run_id, conclusion, *, workflow_id=None, job="failure", started="2026-12-18T20:02:00Z"):
        self.runs[run_id] = {
            "id": run_id, "event": "pull_request", "status": "completed", "conclusion": conclusion,
            "run_attempt": 1, "head_sha": HEAD, "pull_requests": [{"number": 42, "head": {"sha": HEAD}}],
            "check_suite_id": run_id + 1000, "workflow_id": workflow_id or run_id, "name": f"wf-{workflow_id or run_id}",
        }
        self.jobs[run_id] = [{
            "id": run_id * 10, "run_id": run_id, "name": "check", "status": "completed", "conclusion": job,
            "started_at": started, "completed_at": "2026-12-18T20:09:00Z",
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{run_id * 10}",
        }]
        self.records[run_id] = {
            "pr": 42, "head": HEAD, "run_id": run_id, "job_ids": [run_id * 10], "tested_sha": HEAD,
            "failure_evidence": "actions/checkout: network error before any step of the change ran",
            "unrelated_to_diff": "GitHub-side network outage; no test node ran",
            "diagnosis": "infrastructure", "undermines_approval": False,
        }

    def _raw(self, endpoint):
        if "/check-runs?" in endpoint:
            rows = [
                {"id": job["id"], "name": job["name"], "head_sha": HEAD, "status": job["status"],
                 "conclusion": job["conclusion"], "app": {"slug": "github-actions", "id": 15368},
                 "check_suite": {"id": run_id + 1000}, "details_url": job["html_url"],
                 "started_at": job["started_at"], "completed_at": job["completed_at"]}
                for run_id, jobs in self.jobs.items() for job in jobs
            ]
            return {"total_count": len(rows), "check_runs": rows}
        run_id = int(endpoint.split("/actions/runs/")[1].split("?")[0].split("/")[0])
        if "/jobs" in endpoint:
            return {"total_count": len(self.jobs[run_id]), "jobs": self.jobs[run_id]}
        return self.runs[run_id]

    def __call__(self, argv, **kwargs):
        endpoint = next((arg for arg in argv if arg.startswith(f"repos/{REPO}/")), "")
        if "--slurp" not in argv and ("/check-runs?" in endpoint or "/actions/runs/" in endpoint):
            return subprocess.CompletedProcess(argv, 0, json.dumps(self._raw(endpoint)), "")
        inner = self.transport
        inner.runs = self.runs
        inner.run_pages = [{"total_count": len(self.runs), "workflow_runs": list(self.runs.values())}]
        inner.run_jobs = {
            run_id: [{"total_count": len(jobs), "jobs": jobs}] for run_id, jobs in self.jobs.items()
        }
        inner.proof, *inner.sibling_proofs = self.records.values()
        result = inner(argv, **kwargs)
        if argv[:3] == ["gh", "run", "rerun"] and argv[3] == str(self.refuse_rerun_of):
            return subprocess.CompletedProcess(argv, 1, "", "rerun request failed")
        return result


@pytest.fixture
def outage(setup):  # noqa: F811
    root, transport = setup
    return root, Outage(transport)


def rerun(outage, run_id=123):
    root, transport = outage
    return pub.publish("run-rerun", number=run_id, repo=REPO, cwd=root, env={}, runner=transport)


def expected(*run_ids):
    return [["gh", "run", "rerun", str(run_id), "--repo", REPO, "--failed"] for run_id in run_ids]


def prior(outage):
    return pub.recovery.first_attempt(pub.recovery.ledger_path(outage[0]), REPO, 42, HEAD)


@pytest.mark.parametrize("named", FAILED_RUNS)
def test_one_allowance_reruns_every_proven_failed_run(outage, named):
    """Defect class: an outage that broke several runs stays unrepaired because the first rerun spends the allowance."""
    assert rerun(outage, named).returncode == 0
    assert outage[1].writes == expected(*FAILED_RUNS)
    assert [row["run_id"] for row in prior(outage)["failed_runs"]] == list(FAILED_RUNS)
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        rerun(outage, 124)
    assert outage[1].writes == expected(*FAILED_RUNS)


@pytest.mark.parametrize("case, reason", [
    ("no record", "RECOVERY_EVIDENCE_MISSING"),
    ("failing test node", "RECOVERY_TEST_FAILURE_FORBIDDEN"),
    ("no positive diagnosis", "RECOVERY_INFRA_DIAGNOSIS_REQUIRED"),
    ("undiagnosed failed job", "RECOVERY_EVIDENCE_MISMATCH"),
    ("second attempt", "RECOVERY_RUN_INVALID"),
    ("no failed job", "RECOVERY_EVIDENCE_MISSING: failed run 125"),
    ("advisory failure without record", "RECOVERY_EVIDENCE_MISSING"),
    ("missing approval", "RECOVERY_APPROVAL_MISSING"),
    ("moved head", "RECOVERY_HEAD_MOVED"),
])
def test_one_unproven_run_refuses_all(outage, case, reason):
    """Defect class: the shared allowance is spent, or a real failure is rerun, while one failed run lacks proof."""
    transport = outage[1]
    if case == "no record":
        del transport.records[125]
    elif case == "failing test node":
        transport.records[125]["failed_tests"] = ["tests/test_x.py::test_y"]
    elif case == "no positive diagnosis":
        del transport.records[125]["diagnosis"]
    elif case == "undiagnosed failed job":
        transport.jobs[125].append({**transport.jobs[125][0], "id": 1259, "name": "other",
                                    "html_url": f"https://github.com/{REPO}/actions/runs/125/job/1259"})
    elif case == "second attempt":
        transport.runs[125]["run_attempt"] = 2
    elif case == "no failed job":
        transport.jobs[125][0]["conclusion"] = "success"
    elif case == "advisory failure without record":
        del transport.records[ADVISORY_RUN]
    elif case == "missing approval":
        transport.transport.approved = False
    else:
        transport.transport.moved = True
    with pytest.raises(gate.PublishBlocked, match=reason):
        rerun(outage)
    assert transport.writes == []
    assert prior(outage) is None


def test_superseded_failed_run_is_neither_proven_nor_rerun(outage):
    """Defect class: an old failed run that a newer run of its workflow replaced blocks or joins the recovery."""
    transport = outage[1]
    transport.add(110, "cancelled", workflow_id=124, job="cancelled", started="2026-12-18T19:00:00Z")
    del transport.records[110]
    rerun(outage)
    assert transport.writes == expected(*FAILED_RUNS)


def test_single_failed_run_keeps_its_evidence_rule(outage):
    """Defect class: the batch proof tightens the evidence a lone failed run needs."""
    transport = outage[1]
    for run_id in (124, 125, ADVISORY_RUN):
        del transport.runs[run_id], transport.jobs[run_id], transport.records[run_id]
    del transport.records[123]["diagnosis"], transport.records[123]["undermines_approval"]
    rerun(outage)
    assert transport.writes == expected(123)
    assert "failed_runs" not in prior(outage)


def test_refused_request_stops_the_batch_and_keeps_the_allowance_spent(outage):
    """Defect class: a partial batch reports success or refunds the allowance."""
    transport = outage[1]
    transport.refuse_rerun_of = 124
    assert rerun(outage).returncode == 1
    assert transport.writes == expected(123, 124)
    with pytest.raises(gate.PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        rerun(outage, 125)

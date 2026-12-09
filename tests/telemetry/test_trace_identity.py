"""Durable trace identity and exact CI/merge-group joins (TRACETEL-1128 Slice 3, plan of record row 3).

Each test names the defect class it fails for; every one fails on the base (no trace identity, no TRACEPARENT check,
no attempt-specific join) and passes with the change.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery import host_context
from lu_machinery.dispatcher import admission, environment, review_attempt, store, worker
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.orchestration import merge_closeout, merge_queue_keeper
from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.telemetry import emit

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
REPOS = {
    "pub": FleetRepo(key="pub", github="example-org/pub", local_name="pub", role="public-labs"),
    "priv": FleetRepo(key="priv", github="example-org/priv", local_name="priv", role="private-labs"),
}
TRACE = {"trace_id": "4bf92f3577b34da6a3ce929d0e0e4736", "span_id": "00f067aa0ba902b7"}
OTHER = {"trace_id": "0af7651916cd43dd8448eb211c80319c", "span_id": "b7ad6b7169203331"}
HEAD, OLD_HEAD, CANDIDATE = "a" * 40, "b" * 40, "c" * 40


@pytest.fixture
def batch_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    tasks = state / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    state.chmod(0o700)
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(emit, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit, "_utcnow", lambda: NOW)
    monkeypatch.setattr(emit, "disk_space", lambda _p: emit.DiskSpace(available=50 * 2**30, total=100 * 2**30))
    return tasks.parent


@pytest.fixture
def service_binding(batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binding = tmp_path / "host.json"
    binding.write_text(json.dumps({
        "schema": "machinery.sandbox-state.v1", "state_root": str(batch_state.parent), "host_id": "host-beta",
    }), encoding="utf-8")
    for name, path in host_context._state_assertions(batch_state.parent).items():
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(binding))


def _events(batch_state: Path, scope: str = "public") -> list[dict]:
    path = emit.events_root(batch_state) / scope / f"{NOW:%Y-%m-%d}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _hold(tmp_path: Path, task_id: str, *, worktree: bool) -> dict:
    tree = tmp_path / "trees" / task_id
    if worktree:
        tree.mkdir(parents=True)
    hold = {"schema_version": 2, "task_id": task_id, "agent": "claude", "run_nonce": "n" * 32, "status": "spawning",
            "pid": None, "mode": "workspace-write", "started_at": "2026-11-28T11:59:00+00:00", "finished_at": None,
            "admission_hold": {"run_nonce": "n" * 32, "admitted_at": "2026-11-28T11:59:00+00:00"},
            "repo": "pub", "worktree_path": str(tree), **TRACE}
    store._write(store.record_path(task_id), dict(hold), exclusive=True)
    return hold


def test_worktree_present_refusal_hold_update_keeps_trace_identity(batch_state: Path, tmp_path: Path) -> None:
    """Defect class: a setup refusal that settles the hold in place (worktree may exist) loses the trace identity."""
    hold = _hold(tmp_path, "task-hold", worktree=True)

    store.record_admission_refusal("task-hold", "claude", {"repo": "pub"}, StartRefusal.SETUP, hold=hold,
                                   detail="setup failed", trace=dict(TRACE))

    record = store.read("task-hold")
    assert (record["status"], record["never_started_reason"]) == ("failed", StartRefusal.SETUP)
    assert (record["trace_id"], record["span_id"]) == (TRACE["trace_id"], TRACE["span_id"])
    (event,) = _events(batch_state)
    assert (event["task_id"], event["trace_id"], event["span_id"]) == ("task-hold", TRACE["trace_id"],
                                                                       TRACE["span_id"])


def test_fresh_refusal_id_record_carries_trace_identity(batch_state: Path, tmp_path: Path) -> None:
    """Defect class: a refusal written under a fresh refusal id (no worktree, or no hold) has no trace identity."""
    store.record_admission_refusal("task-early", "claude", {"repo": "pub"}, StartRefusal.ELIGIBILITY,
                                   trace=dict(TRACE))
    hold = _hold(tmp_path, "task-no-tree", worktree=False)
    store.record_admission_refusal("task-no-tree", "claude", {"repo": "pub"}, StartRefusal.SETUP, hold=hold)
    store.record_admission_refusal("task-bare", "claude", {"repo": "pub"}, StartRefusal.CAPACITY)

    by_request = {}
    for path in (batch_state / "tasks").glob("*.json"):
        record = json.loads(path.read_text())
        if record.get("requested_task_id"):
            by_request[record["requested_task_id"]] = record
    assert by_request["task-early"]["trace_id"] == TRACE["trace_id"]
    assert by_request["task-no-tree"]["trace_id"] == TRACE["trace_id"]  # the hold's own trace
    assert emit.trace_of(by_request["task-bare"]) is not None  # a caller with none still gets a valid one
    assert all(emit.trace_of(event) is not None for event in _events(batch_state))

    # A child that joined a (possibly private) parent's trace keeps that linkage on its record only.
    store.record_admission_refusal("task-child", "claude", {"repo": "pub"}, StartRefusal.SETUP,
                                   trace={**TRACE, "parent_span_id": OTHER["span_id"]})
    child = [e for e in _events(batch_state) if e["span_id"] == TRACE["span_id"] and e["trace_id"] is None]
    assert len(child) == 1
    joined = {"task_id": "task-j", "run_nonce": "j" * 32, "status": "done", "repo": "pub", **TRACE,
              "options": {**TRACE, "parent_span_id": OTHER["span_id"]}}  # the parent named on the options copy only
    assert emit.settlement_event(joined, repos=REPOS)["trace_id"] is None
    review = emit.review_round_event(joined, pr=7, reviewed_sha=HEAD, review_round=1, verdict="APPROVED", repos=REPOS)
    assert (review["visibility"], review["trace_id"], review["parent_span_id"]) == ("public", None, None)
    assert emit.settlement_event({**joined, "options": {}}, repos=REPOS)["trace_id"] == TRACE["trace_id"]  # own root


@pytest.mark.parametrize("value", [
    "", "garbage", "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7",
    "00-4BF92F3577B34DA6A3CE929D0E0E4736-00f067aa0ba902b7-01",
    "00-00000000000000000000000000000000-00f067aa0ba902b7-01",
    "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",
    "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    "01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01-extra",
    " 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01\n",
])
def test_invalid_traceparent_is_refused_at_every_boundary(batch_state: Path, monkeypatch: pytest.MonkeyPatch,
                                                         value: str) -> None:
    """Defect class: an invalid inherited TRACEPARENT is accepted (joined, passed to the supervisor or provider)."""
    trace = emit.mint_trace()
    args = SimpleNamespace(task_id="task-tp", dry_run=False, print_advisory_binding=False, repo="pub")
    with (pytest.raises(ValueError, match="trace_context_invalid"),
          admission.record_refusal(args, "claude", StartRefusal.ELIGIBILITY, trace=trace)):
        emit.join_inbound_trace(trace, {"TRACEPARENT": value})
    (refusal,) = [json.loads(path.read_text()) for path in (batch_state / "tasks").glob("*.json")]
    assert (refusal["never_started_reason"], refusal["trace_id"]) == (StartRefusal.ELIGIBILITY, trace["trace_id"])
    assert "parent_span_id" not in refusal

    monkeypatch.setenv("TRACEPARENT", value)
    supervisor = worker._supervisor_trace_env(dict(TRACE))
    assert supervisor["TRACEPARENT"] == f"00-{TRACE['trace_id']}-{TRACE['span_id']}-01"
    assert "TRACEPARENT" not in worker._supervisor_trace_env({})
    assert review_attempt._trace_context_refusal(dict(TRACE), dict(TRACE)) is not None
    assert review_attempt._trace_context_refusal({}, {}) is not None
    monkeypatch.setenv("TRACEPARENT", f"00-{TRACE['trace_id']}-{TRACE['span_id']}-01")
    for record, options in (({"trace_id": "xyz", "span_id": TRACE["span_id"]}, dict(TRACE)),  # malformed copy
                            (dict(TRACE), dict(OTHER)), (dict(TRACE), {}), ({"trace_id": TRACE["trace_id"]}, {})):
        assert "trace_context_invalid" in (emit.task_trace_refusal(record, options, {}) or "")
        assert "trace_context_invalid" in (emit.task_trace_refusal(record, options, dict(os.environ))
                                           or "")
    assert emit.task_trace_refusal(dict(TRACE), dict(TRACE), {"TRACEPARENT": supervisor["TRACEPARENT"]}) is None
    assert emit.task_trace_refusal({}, {}, {}) is None  # a task dispatched before traces existed
    assert emit.task_trace_refusal(dict(TRACE), dict(TRACE), {}) is None  # no context passed on: absent, never wrong
    assert emit.task_trace_refusal(dict(TRACE), dict(TRACE), {"TRACEPARENT": value}) is not None
    with pytest.raises(ValueError, match="trace_context_invalid"):
        environment._trace_env({"trace_id": TRACE["trace_id"], "span_id": value})


def test_valid_traceparent_joins_the_parent_trace_and_reaches_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a valid inherited trace context is dropped, so a child dispatch starts an unrelated trace."""
    trace = emit.mint_trace()
    own_span = trace["span_id"]
    emit.join_inbound_trace(trace, {"TRACEPARENT": f"00-{OTHER['trace_id']}-{OTHER['span_id']}-01"})
    assert trace == {"trace_id": OTHER["trace_id"], "span_id": own_span, "parent_span_id": OTHER["span_id"]}
    assert environment._trace_env(trace) == {"TRACEPARENT": f"00-{OTHER['trace_id']}-{own_span}-01"}
    monkeypatch.setenv("TRACEPARENT", f"00-{OTHER['trace_id']}-{own_span}-01")
    assert review_attempt._trace_context_refusal(trace, dict(trace)) is None


def _run(**overrides) -> dict:
    return {"id": 9001, "run_attempt": 1, "head_sha": HEAD, "status": "completed", "conclusion": "success",
            **overrides}


def _jobs(run_id: int = 9001, attempt: int = 1, conclusion: str = "success", head: str = HEAD) -> list[dict]:
    return [{"id": 1, "run_id": run_id, "run_attempt": attempt, "head_sha": head, "conclusion": conclusion},
            {"id": 2, "run_id": run_id, "run_attempt": attempt, "head_sha": head, "conclusion": "success"}]


MERGE = "d" * 40  # the merge commit a pull-request run checks out


def _owner(trace: dict, pr: int = 7, head: str = HEAD, **extra) -> dict:
    """An owner is a task record (here a public one) that owned ``(pr, head)``."""
    return {"task_id": f"owner-{trace['span_id']}", "repo": "pub", **trace, "pr": pr, "head_sha": head, **extra}


def _ci(**kwargs) -> dict:
    values = {"repo": "pub", "visibility": "public", "pr": 7, "pr_head_sha": HEAD, "runs": [_run()],
              "tested_sha": MERGE, "jobs": _jobs(), "jobs_attempt": 1, "owners": [_owner(TRACE)], "now": NOW,
              "repos": REPOS, **kwargs}
    event = emit.ci_result_event(**values)
    assert emit.validate_event(event) is None
    return event


def test_rebase_does_not_attach_old_ci_to_the_new_head() -> None:
    """Defect class: after a rebase or push, the old head's green run is joined to the PR's new head."""
    event = _ci(runs=[_run(head_sha=OLD_HEAD)])
    assert (event["ci_binding"], event["conclusion"], event["pr_head_sha"]) == ("stale_head", "unknown", HEAD)
    exact = _ci()
    assert (exact["ci_binding"], exact["conclusion"], exact["pr_head_sha"], exact["tested_sha"]) == (
        "exact", "success", HEAD, MERGE)  # the tested merge commit, never the PR head copied over
    assert (exact["run_id"], exact["run_attempt"]) == (9001, 1)
    untested = _ci(tested_sha=None)
    assert (untested["ci_binding"], untested["tested_sha"]) == ("ambiguous", None)
    other_head_jobs = _ci(jobs=_jobs(head=OLD_HEAD))
    assert other_head_jobs["ci_binding"] == "ambiguous"
    stale_owner = _ci(owners=[_owner(OTHER, head=OLD_HEAD)])  # owned the PR before the push: not this head's owner
    assert (stale_owner["ownership"], stale_owner.get("trace_id")) == ("unknown", None)


def test_rerun_attempt_two_joins_only_its_own_attempt_jobs(batch_state: Path, service_binding: None) -> None:
    """Defect class: a rerun (run_attempt 2) is judged by run-level jobs instead of that attempt's own jobs."""
    rerun = _run(run_attempt=2, conclusion="failure")
    stale = _ci(runs=[rerun], jobs=_jobs(attempt=1), jobs_attempt=1)
    assert (stale["ci_binding"], stale["conclusion"], stale.get("failed_jobs")) == ("ambiguous", "unknown", None)
    unproven = _ci(runs=[rerun], jobs=_jobs(attempt=1), jobs_attempt=None)  # run-level read: no provenance
    assert unproven["ci_binding"] == "ambiguous"
    endpoint_rows = [{key: value for key, value in job.items() if key != "run_attempt"}
                     for job in _jobs(attempt=2, conclusion="failure")]  # the attempt endpoint may omit run_attempt
    assert _ci(runs=[rerun], jobs=endpoint_rows, jobs_attempt=2)["ci_binding"] == "exact"
    assert _ci(runs=[rerun], jobs=endpoint_rows, jobs_attempt=None)["ci_binding"] == "ambiguous"
    own = _ci(runs=[rerun], jobs=_jobs(attempt=2, conclusion="failure"), jobs_attempt=2)
    assert (own["ci_binding"], own["conclusion"], own["run_attempt"], own["failed_jobs"]) == ("exact", "failure", 2, 1)

    calls: list[tuple[str, int, int | None]] = []

    class FakeGitHub:
        repository = "example-org/pub"

        def jobs(self, run_id: int) -> list[dict]:
            calls.append(("run", run_id, None))
            return _jobs(run_id, attempt=1, head=CANDIDATE)

        def attempt_jobs(self, run_id: int, attempt: int) -> list[dict]:
            calls.append(("attempt", run_id, attempt))
            return [{key: value for key, value in job.items() if key != "run_attempt"}
                    for job in _jobs(run_id, attempt=attempt, conclusion="failure", head=CANDIDATE)]

    group_run = _run(id=9002, run_attempt=2, head_sha=CANDIDATE, conclusion="failure")
    assert merge_queue_keeper._emit_merge_group_result(FakeGitHub(), group_run) == "written"
    assert calls == [("attempt", 9002, 2)]
    (event,) = _events(batch_state)
    assert (event["event_type"], event["run_attempt"], event["ci_binding"], event["conclusion"],
            event["failed_jobs"]) == ("merge_group.result", 2, "exact", "failure", 1)
    assert event["host_id"] == "host-beta"


def test_multi_pr_merge_group_records_pr_head_receipt_and_span_links() -> None:
    """Defect class: a multi-PR merge-group event has no PR-head-to-tested-SHA receipt or no span links."""
    entries = [{"pr": 5, "head_sha": OLD_HEAD}, {"pr": 7, "head_sha": HEAD}]
    receipt = {"tested_sha": CANDIDATE, "entries": entries}
    third = {"trace_id": "1" * 32, "span_id": "2" * 16}
    owners = [_owner(OTHER, pr=5, head=OLD_HEAD), _owner(TRACE), _owner(third, head=OLD_HEAD),  # PR 7's old head
              _owner({"trace_id": "3" * 32, "span_id": "4" * 16}, pr=5, head=OLD_HEAD, parent_task_id="private-1"),
              _owner({"trace_id": "5" * 32, "span_id": "6" * 16}, pr=5, head=OLD_HEAD,
                     options={"parent_span_id": "7" * 16}),  # inherited, named only on the options copy
              _owner({"trace_id": "8" * 32, "span_id": "9" * 16}, data_class="private-ops")]  # a private task
    run = _run(id=9003, head_sha=CANDIDATE)
    event = emit.merge_group_event(jobs_attempt=1, repo="pub", visibility="public", run=run, jobs=_jobs(9003, head=CANDIDATE),
                                   receipt=receipt, owners=owners, now=NOW, repos=REPOS)
    assert emit.validate_event(event) is None
    assert (event["tested_sha"], event["receipt_state"], event["receipts"]) == (CANDIDATE, "recorded", entries)
    assert event["span_links"] == [{**OTHER, "pr": 5, "head_sha": OLD_HEAD}, {**TRACE, "pr": 7, "head_sha": HEAD}]
    private = emit.merge_group_event(jobs_attempt=1, repo="priv", visibility="private", run=run, jobs=_jobs(9003, head=CANDIDATE),
                                     receipt=receipt, owners=owners, now=NOW, repos=REPOS)
    assert len(private["span_links"]) == 5  # inherited and private owners link only in the private scope
    odd_owner = emit.merge_group_event(jobs_attempt=1, repo="pub", visibility="public", run=run,
                                       jobs=_jobs(9003, head=CANDIDATE), receipt=receipt, now=NOW, repos=REPOS,
                                       owners=[_owner(OTHER, pr=5.0, head=OLD_HEAD), _owner(TRACE)])
    assert odd_owner["span_links"] == [{**TRACE, "pr": 7, "head_sha": HEAD}]
    for bad in (None, {"tested_sha": OLD_HEAD, "entries": entries}, {"tested_sha": CANDIDATE, "entries": [
            *entries, {"pr": 7, "head_sha": OLD_HEAD}]}):
        unproven = emit.merge_group_event(jobs_attempt=1, repo="pub", visibility="public", run=run, jobs=_jobs(9003, head=CANDIDATE),
                                          receipt=bad, owners=owners, now=NOW, repos=REPOS)
        assert (unproven["receipts"], unproven["span_links"]) == (None, None)
        assert unproven["receipt_state"] == ("mismatch" if bad and bad["tested_sha"] == OLD_HEAD else "missing")
        assert emit.validate_event(unproven) is None


def test_unattributable_group_failure_is_not_blamed_on_one_pr(batch_state: Path) -> None:
    """Defect class: a merge-group failure that evidence cannot pin on one PR is attributed to one PR."""
    failing = _run(id=9004, head_sha=CANDIDATE, conclusion="failure")
    jobs = _jobs(9004, conclusion="failure", head=CANDIDATE)
    group = [{"pr": 5, "head_sha": OLD_HEAD}, {"pr": 7, "head_sha": HEAD}]

    def event(receipt: object, job_rows: object = jobs) -> dict:
        built = emit.merge_group_event(jobs_attempt=1, repo="pub", visibility="public", run=failing, jobs=job_rows, receipt=receipt,
                                       now=NOW)
        assert emit.validate_event(built) is None
        return built

    multi = event({"tested_sha": CANDIDATE, "entries": group})
    assert (multi["attribution"], multi["blamed_pr"]) == ("candidate_only", None)
    unbound = event({"tested_sha": CANDIDATE, "entries": group[1:]}, _jobs(1, conclusion="failure", head=CANDIDATE))
    assert (unbound["attribution"], unbound["blamed_pr"]) == ("candidate_only", None)
    foreign = event({"tested_sha": OLD_HEAD, "entries": group[1:]})  # a singleton receipt of another candidate
    assert (foreign["attribution"], foreign["blamed_pr"], foreign["receipt_state"]) == ("candidate_only", None,
                                                                                      "mismatch")
    solo = event({"tested_sha": CANDIDATE, "entries": group[1:]})
    assert (solo["attribution"], solo["blamed_pr"]) == ("pr", 7)

    class FakeGitHub:  # the keeper's queue branch names PR 7, but it holds no receipt of the group's members
        repository = "example-org/pub"

        def attempt_jobs(self, run_id: int, attempt: int) -> list[dict]:
            return _jobs(run_id, attempt=attempt, conclusion="failure", head=CANDIDATE)

    merge_queue_keeper._emit_merge_group_result(FakeGitHub(), {**failing, "head_branch": "gh-readonly-queue/main/pr-7-x"})
    (event,) = _events(batch_state)
    assert (event["attribution"], event["blamed_pr"], event["receipt_state"]) == ("candidate_only", None, "missing")


def test_ownership_transfer_cancellation_and_missing_or_ambiguous_ci_are_explicit() -> None:
    """Defect class: an ownership transfer, a cancelled run, or missing/ambiguous CI is reported as a plain result."""
    transferred = _ci(owners=[_owner(OTHER), _owner(TRACE)])
    assert (transferred["ownership"], transferred.get("trace_id")) == ("transferred", None)
    assert [link["trace_id"] for link in transferred["span_links"]] == [OTHER["trace_id"], TRACE["trace_id"]]
    assert _ci(owners=[])["ownership"] == "unknown"
    for odd in (7.0, True, "7"):  # a malformed owner PR number is no owner, never a second (transfer) one
        assert _ci(owners=[_owner(OTHER, pr=odd), _owner(TRACE)])["ownership"] == "single"
    assert _ci(pr=1, owners=[_owner(TRACE, pr=True)])["ownership"] == "unknown"
    hidden = _ci(owners=[_owner(OTHER, data_class="private-ops"), _owner(TRACE)])  # one owner is a private task
    assert (hidden["ownership"], hidden["trace_id"], hidden.get("span_links")) == ("single", TRACE["trace_id"], None)
    single = _ci()
    assert (single["ownership"], single["trace_id"], single["span_id"]) == ("single", TRACE["trace_id"],
                                                                             TRACE["span_id"])

    cancelled = _ci(runs=[_run(conclusion="cancelled")])
    assert (cancelled["ci_binding"], cancelled["conclusion"]) == ("exact", "cancelled")
    for unproven_success in (_ci(jobs=None), _ci(tested_sha=None), _ci(jobs=_jobs(attempt=1), jobs_attempt=2)):
        assert (unproven_success["ci_binding"], unproven_success["conclusion"]) == ("ambiguous", "unknown")
    for unread in (None, []):  # the cancellation stays visible when that attempt's jobs cannot be read
        assert (_ci(runs=[_run(conclusion="cancelled")], jobs=unread)["ci_binding"],
                _ci(runs=[_run(conclusion="cancelled")], jobs=unread)["conclusion"]) == ("ambiguous", "cancelled")
        group = emit.merge_group_event(jobs_attempt=1, repo="pub", visibility="public", jobs=unread, receipt=None, now=NOW,
                                       run=_run(id=9006, head_sha=CANDIDATE, conclusion="cancelled"))
        assert (group["ci_binding"], group["conclusion"], group["attribution"]) == ("ambiguous", "cancelled",
                                                                                    "candidate_only")
    assert _ci(runs=[_run(status="in_progress", conclusion=None)])["conclusion"] == "pending"

    missing = _ci(runs=[])
    assert (missing["ci_binding"], missing["conclusion"]) == ("missing", "missing")
    ambiguous = _ci(runs=[_run(), _run(id=9005)])
    assert (ambiguous["ci_binding"], ambiguous["conclusion"]) == ("ambiguous", "unknown")
    assert (_ci(runs=[_run(id=[1])])["ci_binding"], _ci(runs=[_run(id=[1])])["conclusion"]) == ("ambiguous",
                                                                                                "unknown")
    odd_jobs = _ci(jobs=[{**_jobs()[0], "conclusion": ["failure"]}])  # malformed JSON never raises
    assert (odd_jobs["ci_binding"], odd_jobs["failed_jobs"]) == ("exact", None)  # no count from malformed rows
    assert _ci(runs=[_run(status=["completed"])])["conclusion"] == "unknown"
    odd_head = _ci(runs=[_run(head_sha=["x"])])
    assert (odd_head["ci_binding"], odd_head["conclusion"]) == ("ambiguous", "unknown")
    odd_group = emit.merge_group_event(jobs_attempt=1, repo="pub", visibility="public", jobs=None, receipt=None, now=NOW,
                                       run={**_run(id=[1], head_sha=CANDIDATE)})
    assert emit.validate_event(odd_group) is None and odd_group["run_id"] is None


def _gate(status: str = "completed", run_id: int = 9001, check_id: int = 2) -> dict:
    return {"id": check_id, "name": "CI Gate", "head_sha": HEAD, "status": status, "conclusion": "success",
            "app": {"id": 15368, "slug": "github-actions"},
            "details_url": f"https://github.com/example-org/pub/actions/runs/{run_id}/job/{check_id}"}


class _PrCiGitHub:
    """The keeper's reads of one PR head's CI: the run, its attempt's jobs, the gate's notice and the head commit."""

    repository = "example-org/pub"

    def __init__(self) -> None:
        self.runs = {9001: _run(pull_requests=[{"number": 7}])}  # the PR the run itself names
        self.gate_id = 2  # each attempt's CI Gate job is a check run of its own
        self.gate_status = "completed"
        self.reads: list[str] = []

    def run(self, run_id: int) -> dict:
        return self.runs[run_id]

    def attempt_jobs(self, run_id: int, attempt: int) -> list[dict]:
        self.reads.append("jobs")
        gate = {**_jobs(run_id, attempt=attempt)[1], "id": self.gate_id, "name": "CI Gate", "status": self.gate_status}
        return [_jobs(run_id, attempt=attempt)[0], gate]

    def check_annotations(self, check_run_id: int) -> list[dict]:
        self.reads.append("notice")
        run = self.runs[9001]
        note = {"kind": "ci-tested-commit", "head_sha": HEAD, "tested_sha": MERGE, "run_id": run["id"],
                "run_attempt": run["run_attempt"]}
        return [{"path": ".github", "line": 1, "level": "notice", "message": json.dumps(note)}]

    def head_commit_message(self, sha: str) -> str:
        self.reads.append("commit")
        return "feat: a change\n\nX-Agent: claude/owner-task\n"


def test_pr_ci_gate_attempt_emits_exactly_one_ci_result(batch_state: Path, service_binding: None) -> None:
    """Defect class: a PR head's CI Gate outcome is missing from telemetry, or one observed attempt is written
    more than once (every keeper pass re-observes it)."""
    store._write(store.record_path("owner-task"), {"task_id": "owner-task", "repo": "pub", **TRACE, "pr": 7,
                                                   "head_sha": HEAD}, exclusive=True)
    gh = _PrCiGitHub()

    assert merge_queue_keeper._emit_ci_result(gh, 7, HEAD, [_gate(status="in_progress")]) == "pending"
    assert _events(batch_state) == [] and gh.reads == []
    seen: dict = {}
    assert merge_queue_keeper._emit_ci_result(gh, 7, HEAD, [_gate()], seen) == "written"
    assert merge_queue_keeper._emit_ci_result(gh, 7, HEAD, [_gate()], seen) == "duplicate"  # this pass's cache
    assert merge_queue_keeper._emit_ci_result(gh, 7, HEAD, [_gate()]) == "duplicate"  # a later pass: the log
    assert gh.reads == ["jobs", "notice", "commit"]  # a re-observation reads nothing beyond the run
    (event,) = _events(batch_state)
    assert (event["event_type"], event["repo"], event["pr"], event["pr_head_sha"], event["run_id"],
            event["run_attempt"]) == ("ci.result", "pub", 7, HEAD, 9001, 1)
    assert (event["ci_binding"], event["conclusion"], event["tested_sha"], event["failed_jobs"]) == (
        "exact", "success", MERGE, 0)
    assert event["host_id"] == "host-beta"
    assert (event["ownership"], event["trace_id"], event["span_id"]) == ("single", TRACE["trace_id"],
                                                                         TRACE["span_id"])
    # Two writers that both missed the cache still write one line: the log re-checks under its lock.
    assert emit.emit_v2(event, batch_state, unique_key=emit.CI_RESULT_KEY) == "duplicate"

    # A rerun is its own observed attempt. The check-run list may still show attempt 1's gate while the run and
    # its jobs already show attempt 2: the attempt's own jobs decide, never that earlier list.
    rerun_run = _run(run_attempt=2, conclusion="failure", pull_requests=[{"number": 7}])
    gh.runs[9001], gh.gate_id, gh.gate_status = rerun_run, 3, "in_progress"
    assert merge_queue_keeper._emit_ci_result(gh, 7, HEAD, [_gate(check_id=2)], seen) == "error: KeeperError"
    gh.gate_status = "completed"  # the next pass, once the attempt's gate job has completed
    assert merge_queue_keeper._emit_ci_result(gh, 7, HEAD, [_gate(check_id=2)], seen) == "written"
    assert merge_queue_keeper._emit_ci_result(gh, 7, HEAD, [_gate(check_id=3)], seen) == "duplicate"
    rerun = _events(batch_state)[-1]
    assert (rerun["run_attempt"], rerun["ci_binding"], rerun["conclusion"], rerun["tested_sha"]) == (
        2, "exact", "failure", MERGE)

    gh.repository = "github.com/example-org/pub"  # every repository spelling the keeper accepts is registered
    assert merge_queue_keeper._emit_ci_result(gh, 7, HEAD, [_gate(check_id=3)]) == "duplicate"
    # PR 8 shares the head, so its check list shows PR 7's run: never credited to PR 8.
    assert merge_queue_keeper._emit_ci_result(gh, 8, HEAD, [_gate(check_id=3)], seen) == "skipped"
    assert [(item["pr"], item["run_attempt"]) for item in _events(batch_state)] == [(7, 1), (7, 2)]


def test_merge_closeout_landing_names_its_server(
    batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service_binding: None,
) -> None:
    """A landing event can lose the emitter's identity even when the binding is readable."""
    pr = merge_closeout.PullRequestInfo(7, "MERGED", "fixture", HEAD, "example-org/pub")
    pull = {"number": 7, "merged_at": NOW.isoformat(), "head": {"sha": HEAD}}
    monkeypatch.setattr(merge_closeout, "_gh_json", lambda _root, path, **_kw: (
        pull if path == "repos/example-org/pub/pulls/7" else []))
    monkeypatch.setattr(merge_closeout, "_ci_attempts", lambda *_args: [])

    assert merge_closeout.emit_landing(tmp_path, pr, batch_state=batch_state) == "written"
    (event,) = _events(batch_state)
    assert (event["event_type"], event["host_id"]) == ("pr.landed", "host-beta")

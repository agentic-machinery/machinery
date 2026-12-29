"""Tests for unified PR, CI, review, merge, and worker-mail waiting (#3909)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.common import github_client
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.orchestration import merge_queue_keeper as keeper
from lu_machinery.orchestration import pr_wait
from lu_machinery.orchestration.pr_wait import (
    EXIT_EVENT,
    EXIT_STILL_WAITING,
    EXIT_UNKNOWN,
    MailPollResult,
    ProbeError,
    PRSnapshot,
    ReviewPollResult,
    WaitBackend,
    evaluate_checks,
    extract_failed_log_lines,
    extract_failed_test_nodes,
    extract_open_findings,
    harness_default_timeout,
    run_pr_wait,
)

HEAD = "a" * 40
OTHER_HEAD = "b" * 40
MERGE_SHA = "c" * 40
REPO = "agentic-machinery/machinery"
RECORDER_LOGIN = "recorder-bot"


def _register_live_task(tasks_dir: Path, task_id: str) -> None:
    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / f"{task_id}.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": task_id,
            "run_nonce": "a" * 32,
            "status": "running",
            "mode": "workspace-write",
            "started_at": "2026-12-28T00:00:00+00:00",
        }),
        encoding="utf-8",
    )


class FakeClock:
    """Deterministic monotonic clock for wait-loop tests without wall-clock sleeps."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _check_row(
    name: str,
    *,
    head: str = HEAD,
    status: str = "completed",
    conclusion: str | None = "success",
    check_id: int = 101,
    run_id: int = 5001,
    workflow_id: int = 77,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "name": name,
        "head_sha": head,
        "status": status,
        "conclusion": conclusion,
        "started_at": "2026-12-28T00:00:00Z",
        "completed_at": "2026-12-28T00:01:00Z" if status == "completed" else None,
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{check_id}",
        "workflowId": workflow_id,
        "workflowName": "CI",
    }


@pytest.mark.parametrize("program", ["wait", "keeper"])
@pytest.mark.parametrize("case", ["single", "complete", "overlap", "missing", "duplicate_instead_of_missing"])
def test_check_pages_require_every_distinct_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               program: str, case: str) -> None:
    """A check on page two must arrive, and a repeated ID cannot stand in for one that did not."""
    total = 100 if case == "single" else 157
    rows = [{"id": n, "name": f"job {n}", "head_sha": HEAD} for n in range(1, total + 1)]
    second = rows[100:]
    if case in ("missing", "duplicate_instead_of_missing"):
        second.pop()
    if case in ("overlap", "duplicate_instead_of_missing"):
        second.insert(0, rows[99])
    endpoint = f"repos/{REPO}/commits/{HEAD}/check-runs?per_page=100"
    following = f"https://api.github.com/{endpoint}&page=2"
    reads = []

    def request(self, method, url, **kwargs):
        reads.append(url)
        assert method == "GET"
        if url == endpoint:
            links = {"link": f'<{following}>; rel="next"'} if second else {}
            return github_client.Result(value={"total_count": total, "check_runs": rows[:100]}, headers=links)
        assert url == following
        return github_client.Result(value={"total_count": total, "check_runs": second})

    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    monkeypatch.setattr(github_client.GitHubClient, "request", request)
    monkeypatch.setattr(pr_wait, "publish_read", partial(pr_wait.publish_read, runner=github_client.run))
    monkeypatch.setattr(keeper, "request_run", partial(keeper.request_run, runner=github_client.run))
    if program == "wait":
        read = partial(pr_wait._LiveGitHubAdapter(cwd=tmp_path).read_checks, REPO, HEAD)
    else:
        read = partial(keeper.GitHub(tmp_path, REPO).checks, HEAD)

    if case in ("missing", "duplicate_instead_of_missing"):
        with pytest.raises(ProbeError if program == "wait" else keeper.KeeperError) as error:
            read()
        if isinstance(error.value, ProbeError):
            assert error.value.reason == "github_checks_unavailable"
    else:
        assert read() == rows
    assert reads == ([endpoint, following] if second else [endpoint])


def test_brokered_check_pages_arrive_as_separate_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read-only broker refuses --slurp and relays one JSON document per page."""
    from lu_machinery.dispatcher import write_boundary

    rows = [{"id": n, "head_sha": HEAD} for n in range(1, 158)]
    pages = [json.dumps({"total_count": len(rows), "check_runs": part}) for part in (rows[:100], rows[100:])]

    def relay(verb, payload):
        assert verb == "github-read" and payload["name"] == "checks"
        return {"returncode": 0, "stdout": "\n".join(pages) if payload.get("paginate") else pages[0]}

    monkeypatch.setenv("LU_WRITE_BOUNDARY_BROKER", "unused")
    monkeypatch.setattr(write_boundary, "broker_call", relay)
    assert pr_wait._LiveGitHubAdapter().read_checks(REPO, HEAD) == rows


def _verdict_comment(
    verdict: str,
    *,
    head: str = HEAD,
    task: str = "cto-test-r1",
    model: str = "gpt-6.2-sol",
    family: str = "openai",
    extra_body: str = "Findings are held privately.",
    login: str = RECORDER_LOGIN,
    edited: bool = False,
) -> dict[str, Any]:
    if extra_body == "Findings are held privately.":
        section = "Withheld findings: 0\nFindings are held privately."
    else:
        section = f"<details><summary>Reviewer's reply</summary>\n\n{extra_body}\n\n</details>"
    body = (
        f"### Cross-family review\n"
        f"head: {head}\n"
        f"Reviewer family: {family}\n"
        f"VERDICT: {verdict}\n"
        f"Reviewer model: {model}\n"
        f"Reviewer effort: high\n"
        f"Task id: {task}\n\n"
        f"{section}\n\n"
        f"<!-- cf-verdict v1 sha={head} task={task} started=2026-12-28T00:00:00.000000+00:00 "
        f"verdict={verdict} model={model} family={family} effort=high -->\n"
    )
    created = "2026-12-28T00:01:00Z"
    return {
        "id": 9001,
        "body": body,
        "user": {"login": login},
        "author_association": "OWNER",
        "created_at": created,
        "updated_at": "2026-12-28T00:02:00Z" if edited else created,
    }


def _open_pr(
    *,
    head: str = HEAD,
    state: str = "OPEN",
    merged: bool = False,
    merge_sha: str | None = None,
    in_queue: bool | None = None,
    queue_enabled: bool | None = None,
) -> PRSnapshot:
    resolved_mq_enabled = (True if in_queue is not None else None) if queue_enabled is None else queue_enabled
    return PRSnapshot(
        number=3909,
        repo=REPO,
        state=state,
        merged=merged,
        merge_sha=merge_sha,
        head_sha=head,
        base_ref="main",
        draft=False,
        merge_state_status="CLEAN",
        in_merge_queue=in_queue,
        merge_queue_enabled=resolved_mq_enabled,
        queue_position=1 if in_queue else None,
        queue_state="AWAITING_CHECKS" if in_queue else None,
    )


def _backend(
    *,
    read_pr=None,
    read_checks=None,
    read_comments=None,
    read_identity=None,
    read_failure_detail=None,
    read_merge_group_failure=None,
    poll_mail=None,
    poll_review=None,
    read_pr_files=None,
    mail_is_local: bool = False,
) -> WaitBackend:
    return WaitBackend(
        read_pr=read_pr or (lambda _repo, _pr, _base, _q: _open_pr()),
        read_checks=read_checks or (lambda _repo, _head: [_check_row("CI Gate")]),
        read_comments=read_comments or (lambda _repo, _pr: []),
        read_identity=read_identity or (lambda: RECORDER_LOGIN),
        read_failure_detail=read_failure_detail
        or (
            lambda _repo, row: {
                "name": row["name"],
                "conclusion": str(row.get("conclusion") or "").upper(),
                "run_id": 5001,
                "check_run_id": row.get("id"),
                "failed_tests": ["tests/orchestration/test_pr_wait.py::test_example"],
                "log_lines": ["FAILED tests/orchestration/test_pr_wait.py::test_example - AssertionError"],
            }
        ),
        read_merge_group_failure=read_merge_group_failure or (lambda _repo, _pr, _snap: []),
        poll_mail=poll_mail or (lambda _tid: MailPollResult(ok=True, delivery=None)),
        poll_review=poll_review or (lambda _tid, _nonce: ReviewPollResult(ok=True, status="running")),
        read_pr_files=read_pr_files,
        mail_is_local=mail_is_local,
    )


def test_normal_pr_ready_then_merged_in_two_wait_turns() -> None:
    """Defect class: pr_wait wakes early on partial progress or needs more than two wait turns from push to merge (AC-01)."""
    clock = FakeClock()
    pr_polls = {"n": 0}

    def checks_fn(_repo: str, _head: str) -> list[dict[str, Any]]:
        pr_polls["n"] += 1
        if pr_polls["n"] <= 2:
            return [_check_row("CI Gate", status="in_progress", conclusion=None)]
        return [_check_row("CI Gate", status="completed", conclusion="success")]

    def comments_fn(_repo: str, _pr: int) -> list[dict[str, Any]]:
        # Verdict lands on poll 2 while CI is still pending: --until ready must stay asleep until poll 3.
        if pr_polls["n"] >= 2:
            return [_verdict_comment("APPROVED")]
        return []

    payload_ready, rc_ready = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="ready",
        required_checks=("CI Gate",),
        task_id="cto-waitone1",
        timeout=540.0,
        poll_interval=45.0,
        backend=_backend(read_checks=checks_fn, read_comments=comments_fn),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert rc_ready == EXIT_EVENT
    assert payload_ready["event"] == "ready"
    assert payload_ready["polls"] == 3
    assert payload_ready["checks"]["state"] == "green"
    assert payload_ready["verdict"]["state"] == "APPROVED"
    assert payload_ready["verdict"]["model"] == "gpt-6.2-sol"

    # Turn 2: wait in merge queue until MERGED.
    mq_polls = {"n": 0}

    def mq_pr(_repo: str, _pr: int, _base: str | None, include_queue: bool) -> PRSnapshot:
        assert include_queue is True
        mq_polls["n"] += 1
        if mq_polls["n"] == 1:
            return _open_pr(in_queue=True)
        return _open_pr(state="MERGED", merged=True, merge_sha=MERGE_SHA, in_queue=False)

    payload_merged, rc_merged = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="merged",
        task_id="cto-waitone1",
        timeout=540.0,
        poll_interval=45.0,
        backend=_backend(read_pr=mq_pr),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert rc_merged == EXIT_EVENT
    assert payload_merged["event"] == "merged"
    assert payload_merged["merge_sha"] == MERGE_SHA


@pytest.mark.parametrize("trigger", ["red_check", "verdict_rejected", "urgent_mail"])
def test_red_check_rejection_and_urgent_mail_wake_within_two_minutes(
    trigger: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a red check, rejection, or urgent mail fails to wake within two minutes or omits triage details (AC-02)."""
    clock = FakeClock()
    plane = tmp_path / "plane"
    tasks = tmp_path / "tasks"
    _register_live_task(tasks, "cto-waitone1")
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.delenv("LU_FLEET_COMMS_RELAY", raising=False)
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    with AuthorityService(root=plane):
        pass
    tick = {"n": 0}
    gh_calls = {"n": 0}

    def checks_fn(_repo: str, _head: str) -> list[dict[str, Any]]:
        gh_calls["n"] += 1
        tick["n"] += 1
        if trigger == "red_check" and tick["n"] >= 2:
            return [_check_row("Ruff", status="completed", conclusion="failure")]
        return [_check_row("CI Gate", status="in_progress", conclusion=None)]

    def comments_fn(_repo: str, _pr: int) -> list[dict[str, Any]]:
        if trigger == "verdict_rejected" and tick["n"] >= 2:
            return [
                _verdict_comment(
                    "CHANGES_REQUESTED",
                    extra_body="- F1 [blocker]: handle missing head SHA in pr_wait.py",
                )
            ]
        return []

    def sleep_with_mail(seconds: float) -> None:
        clock.sleep(seconds)
        if trigger == "urgent_mail" and len(clock.sleeps) == 1:
            with AuthorityService(root=plane) as service:
                service.publish_message(
                    sender="claude-cto",
                    body="RELEASE-PAUSE pause_id=p1 token=t1",
                    recipients=("cto-waitone1",),
                    kind="stop",
                )

    mail_fn = (
        (lambda tid: pr_wait._poll_mail_local(tid, plane_root=plane))
        if trigger == "urgent_mail"
        else (lambda _tid: MailPollResult(ok=True, delivery=None))
    )

    payload, rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="ready",
        required_checks=("CI Gate",),
        task_id="cto-waitone1",
        timeout=540.0,
        poll_interval=45.0,
        local_mail_slice_s=5.0,
        backend=_backend(
            read_checks=checks_fn,
            read_comments=comments_fn,
            poll_mail=mail_fn,
            mail_is_local=(trigger == "urgent_mail"),
        ),
        clock=clock.monotonic,
        sleep_fn=sleep_with_mail,
    )
    assert rc == EXIT_EVENT
    assert payload["elapsed_seconds"] <= 120.0

    if trigger == "red_check":
        assert payload["event"] == "ci_red"
        failed = payload["checks"]["failed"]
        assert failed and failed[0]["name"] == "Ruff"
        assert failed[0]["failed_tests"]
        assert failed[0]["log_lines"]
    elif trigger == "verdict_rejected":
        assert payload["event"] == "verdict_rejected"
        assert payload["verdict"]["state"] == "CHANGES_REQUESTED"
        assert any("F1" in item["summary"] for item in payload["verdict"]["open_findings"])
    else:
        assert payload["event"] == "mail"
        assert payload["content_included"] is True
        assert payload["mail"]["sender"] == "claude-cto"
        assert payload["mail"]["kind"] == "stop"
        assert payload["mail"]["fence_token"] == 1
        assert "RELEASE-PAUSE" in payload["mail"]["body"]
        # Woke on the 5-second local mail slice without triggering a second GitHub poll.
        assert payload["elapsed_seconds"] <= 10.0
        assert gh_calls["n"] == 1


@pytest.mark.parametrize(
    "fault",
    [
        "github_pr_error",
        "github_checks_error",
        "check_row_wrong_head",
        "verdict_unreadable",
        "verdict_malformed_marker",
        "mail_store_unavailable",
        "mail_delivery_error",
        "review_probe_failed",
    ],
)
def test_unreadable_github_or_mail_fails_closed_and_never_reports_green(fault: str) -> None:
    """Defect class: unreadable GitHub, mail, or review state is ignored or misreported as green (AC-03)."""
    clock = FakeClock()

    def read_pr(_repo: str, _pr: int, _base: str | None, _q: bool) -> PRSnapshot:
        if fault == "github_pr_error":
            raise ProbeError("github_pr_unavailable", "502 Bad Gateway")
        return _open_pr()

    def read_checks(_repo: str, _head: str) -> list[dict[str, Any]]:
        if fault == "github_checks_error":
            raise ProbeError("github_checks_unavailable", "rate limit exceeded")
        if fault == "check_row_wrong_head":
            return [_check_row("CI Gate", head=OTHER_HEAD)]
        return [_check_row("CI Gate")]

    def read_comments(_repo: str, _pr: int) -> list[dict[str, Any]]:
        if fault == "verdict_unreadable":
            raise ProbeError("github_verdict_unavailable", "connection reset")
        if fault == "verdict_malformed_marker":
            return [_verdict_comment("APPROVED", edited=True)]
        return [_verdict_comment("APPROVED")]

    def poll_mail(_tid: str) -> MailPollResult:
        if fault == "mail_store_unavailable":
            return MailPollResult(ok=False, reason="mail_store_unavailable", detail="sqlite locked")
        if fault == "mail_delivery_error":
            return MailPollResult(
                ok=False,
                delivery={"delivery_id": "d1", "kind": "delivery-error", "reason_code": "corrupt"},
                reason="mail_delivery_error",
                detail="corrupt",
            )
        return MailPollResult(ok=True, delivery=None)

    def poll_review(_tid: str, _nonce: str) -> ReviewPollResult:
        if fault == "review_probe_failed":
            return ReviewPollResult(ok=False, status="unknown", reason="review_probe_failed", detail="relay down")
        return ReviewPollResult(ok=True, status="running")

    payload, rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="ready",
        required_checks=("CI Gate",),
        task_id="cto-waitone1",
        review_task="cto-waitone1-r1" if fault == "review_probe_failed" else None,
        review_nonce="f" * 32 if fault == "review_probe_failed" else None,
        timeout=60.0,
        poll_interval=10.0,
        backend=_backend(
            read_pr=read_pr,
            read_checks=read_checks,
            read_comments=read_comments,
            poll_mail=poll_mail,
            poll_review=poll_review,
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert rc == EXIT_UNKNOWN
    assert payload["event"] == "unknown"
    assert payload["reason"]


def test_queue_ejection_head_move_closed_and_review_failure_wake_immediately() -> None:
    """Defect class: ejection, head movement, closure, or review failure is missed so the worker sleeps to timeout."""
    clock = FakeClock()

    # 1. Queue ejection wakes with merge-group failure details.
    mq_n = {"n": 0}

    def mq_ejected(_repo: str, _pr: int, _base: str | None, _q: bool) -> PRSnapshot:
        mq_n["n"] += 1
        return _open_pr(in_queue=(mq_n["n"] == 1))

    ejected_payload, ejected_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="merged",
        timeout=540.0,
        poll_interval=45.0,
        backend=_backend(
            read_pr=mq_ejected,
            read_merge_group_failure=lambda _r, _p, _s: [
                {"name": "pytest shard 2", "conclusion": "FAILURE", "log_lines": ["FAILED tests/x.py::test_y"]}
            ],
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert ejected_rc == EXIT_EVENT
    assert ejected_payload["event"] == "ejected"
    assert ejected_payload["checks"]["failed"][0]["name"] == "pytest shard 2"

    # 2. Head moved wakes immediately.
    moved_payload, moved_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        timeout=60.0,
        backend=_backend(read_pr=lambda _r, _p, _b, _q: _open_pr(head=OTHER_HEAD)),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert moved_rc == EXIT_EVENT
    assert moved_payload["event"] == "head_moved"
    assert moved_payload["head_sha"] == OTHER_HEAD

    # 3. Closed unmerged PR wakes immediately.
    closed_payload, closed_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        timeout=60.0,
        backend=_backend(read_pr=lambda _r, _p, _b, _q: _open_pr(state="CLOSED", merged=False)),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert closed_rc == EXIT_EVENT
    assert closed_payload["event"] == "closed"

    # 4. Watched review task terminal failure wakes immediately.
    rf_payload, rf_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        review_task="cto-waitone1-r1",
        review_nonce="e" * 32,
        timeout=60.0,
        backend=_backend(
            poll_review=lambda _t, _n: ReviewPollResult(ok=True, status="timeout", record={"status": "timeout"})
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert rf_rc == EXIT_EVENT
    assert rf_payload["event"] == "review_failed"
    assert rf_payload["review_task"]["status"] == "timeout"

    # 5. Watched review task ending with structured findings + withheld GitHub CHANGES_REQUESTED wakes with open findings.
    reply_json = json.dumps({
        "schema_version": "code-review-findings.v1",
        "overall": {"correctness": "incorrect", "review_complete": True, "explanation": "One blocker"},
        "findings": [
            {
                "id": "F1",
                "priority": "P1",
                "location": {"path": "lu_machinery/orchestration/pr_wait.py", "start_line": 42},
                "title": "Missing fail-closed check",
            },
            {
                "id": "F2",
                "priority": "P2",
                "disposition": "fixed",
                "location": {"path": "lu_machinery/orchestration/pr_wait.py", "start_line": 90},
                "title": "Already fixed",
            },
        ],
    })
    rej_payload, rej_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        review_task="cto-waitone1-r1",
        review_nonce="e" * 32,
        timeout=60.0,
        backend=_backend(
            read_comments=lambda _r, _p: [
                _verdict_comment("CHANGES_REQUESTED", task="cto-waitone1-r1", extra_body="Findings are held privately.")
            ],
            poll_review=lambda _t, _n: ReviewPollResult(ok=True, status="done", reply=reply_json),
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert rej_rc == EXIT_EVENT
    assert rej_payload["event"] == "verdict_rejected"
    assert len(rej_payload["verdict"]["open_findings"]) == 1
    assert rej_payload["verdict"]["open_findings"][0]["id"] == "F1"
    assert rej_payload["verdict"]["open_findings"][0]["location"] == "lu_machinery/orchestration/pr_wait.py:42"

    # 6. Review task done with refused verdict_record wakes early with review_done_unrecorded.
    unrec_payload, unrec_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        review_task="cto-waitone1-r1",
        review_nonce="e" * 32,
        timeout=60.0,
        backend=_backend(
            read_checks=lambda _r, _h: [_check_row("CI Gate", status="in_progress", conclusion=None)],
            poll_review=lambda _t, _n: ReviewPollResult(
                ok=True,
                status="done",
                reply="VERDICT: APPROVE\n",
                record={"status": "done", "verdict_record": {"state": "refused", "text": "github 502"}},
            ),
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert unrec_rc == EXIT_EVENT
    assert unrec_payload["event"] == "review_done_unrecorded"
    assert unrec_payload["review_task"]["verdict_record_state"] == "refused"
    assert "github 502" in unrec_payload["review_task"]["verdict_record_text"]


def test_harness_timeout_caps_and_still_waiting_exit_124() -> None:
    """Defect class: harness command timeout drops below the 8-minute re-arm floor or fails to report still waiting."""
    for harness in ("agy", "claude", "codex", "auto"):
        cap = harness_default_timeout(harness, environ={"LEARN_UKRAINIAN_DISPATCH_AGENT": harness})
        assert cap >= 480.0, (harness, cap)
    assert harness_default_timeout("agy") > harness_default_timeout("claude")

    clock = FakeClock()
    payload, rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="ready",
        required_checks=("CI Gate",),
        timeout=90.0,
        poll_interval=45.0,
        backend=_backend(
            read_checks=lambda _r, _h: [_check_row("CI Gate", status="in_progress", conclusion=None)],
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert rc == EXIT_STILL_WAITING
    assert payload["event"] == "still_waiting"
    assert payload["status"] == "still waiting"
    assert "CI Gate" in payload["checks"]["pending"]
    assert clock.sleeps == [45.0, 45.0]


def test_local_and_relayed_mail_only_wait_delivers_body_and_handles_leased_mail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: mail-only wait spins on leased mail, omits fence/body, or misses relayed mail errors."""
    plane = tmp_path / "plane"
    tasks = tmp_path / "tasks"
    _register_live_task(tasks, "cto-waitone1")
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.delenv("LU_FLEET_COMMS_RELAY", raising=False)
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    with AuthorityService(root=plane):
        pass
    clock = FakeClock()

    # Empty inbox -> still_waiting (exit 124).
    empty_payload, empty_rc = run_pr_wait(
        task_id="cto-waitone1",
        timeout=10.0,
        poll_interval=5.0,
        local_mail_slice_s=5.0,
        plane_root=plane,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert empty_rc == EXIT_STILL_WAITING
    assert empty_payload["event"] == "still_waiting"

    # Message leased to another consumer does not spin or crash; expires cleanly to still_waiting.
    with AuthorityService(root=plane) as service:
        service.publish_message(
            sender="claude-cto", body="held elsewhere", recipients=("cto-waitone1",), kind="message"
        )
        service.claim_next_delivery("cto-waitone1", "other-consumer", lease_seconds=300)

    clock_leased = FakeClock()
    leased_payload, leased_rc = run_pr_wait(
        task_id="cto-waitone1",
        timeout=10.0,
        poll_interval=5.0,
        local_mail_slice_s=5.0,
        plane_root=plane,
        clock=clock_leased.monotonic,
        sleep_fn=clock_leased.sleep,
    )
    assert leased_rc == EXIT_STILL_WAITING
    assert leased_payload["event"] == "still_waiting"

    # Real reply arrives -> claimed with body + fence token and can be acknowledged directly.
    with AuthorityService(root=plane) as service:
        service.publish_message(
            sender="claude-cto", body="Granted path X.", recipients=("cto-waitone1",), kind="message"
        )
    mail_payload, mail_rc = run_pr_wait(
        task_id="cto-waitone1",
        timeout=10.0,
        plane_root=plane,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert mail_rc == EXIT_EVENT
    assert mail_payload["event"] == "mail"
    assert mail_payload["mail"]["body"] == "Granted path X."
    with AuthorityService(root=plane) as service:
        acked = service.acknowledge_delivery(
            mail_payload["mail"]["delivery_id"],
            worker_id="cto-waitone1",
            fence_token=mail_payload["mail"]["fence_token"],
        )
    assert acked.state == "acknowledged"

    # Relayed mail helper handles empty, delivered, delivery-error, and nonzero exit.
    def fake_run(responses):
        it = iter(responses)
        monkeypatch.setattr(pr_wait.subprocess, "run", lambda *a, **k: next(it))

    fake_run([
        subprocess.CompletedProcess(["x"], 0, json.dumps({"delivery": None, "content_included": False}), ""),
        subprocess.CompletedProcess(
            ["x"],
            0,
            json.dumps({
                "delivery": {
                    "delivery_id": "d2",
                    "sender": "claude-cto",
                    "kind": "message",
                    "fence_token": 1,
                    "body": "Go ahead.",
                },
                "waiting": 0,
            }),
            "",
        ),
        subprocess.CompletedProcess(
            ["x"], 0, json.dumps({"delivery": {"delivery_id": "d3", "kind": "delivery-error", "reason_code": "bad"}}), ""
        ),
        subprocess.CompletedProcess(["x"], 3, "", "ssh relay refused"),
    ])
    r_empty = pr_wait._poll_mail_relayed("cto-waitone1")
    assert r_empty.ok is True and r_empty.delivery is None
    r_msg = pr_wait._poll_mail_relayed("cto-waitone1")
    assert r_msg.ok is True and r_msg.delivery is not None and r_msg.delivery["body"] == "Go ahead."
    r_err = pr_wait._poll_mail_relayed("cto-waitone1")
    assert r_err.ok is False and r_err.reason == "mail_delivery_error"
    r_fail = pr_wait._poll_mail_relayed("cto-waitone1")
    assert r_fail.ok is False and r_fail.reason == "mail_unavailable"


def test_log_and_findings_extractors_handle_actions_logs_and_private_verdicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: failed log or findings extractors leak Actions shell echoes, drop pytest nodes, misdetect required checks, or hang relayed review probes."""
    raw_log = (
        "PR Tests\tRun pytest\t2026-12-28T00:01:01.000000Z \x1b[36;1mecho '::error::shell echo line'\x1b[0m\n"
        "PR Tests\tRun pytest\t2026-12-28T00:01:02.123456Z collecting ... collected 5 items\n"
        "PR Tests\tRun pytest\t2026-12-28T00:01:03.123456Z \x1b[31mFAILED tests/orchestration/test_pr_wait.py::test_x - AssertionError: boom\x1b[0m\n"
        "PR Tests\tRun pytest\t2026-12-28T00:01:03.223456Z ##[error]Process completed with exit code 1.\n"
    )
    assert extract_failed_test_nodes(raw_log) == ["tests/orchestration/test_pr_wait.py::test_x"]
    lines = extract_failed_log_lines(raw_log, max_lines=5)
    assert any("FAILED tests/orchestration/test_pr_wait.py::test_x" in line for line in lines)
    assert all("PR Tests\tRun pytest" not in line for line in lines)
    assert all("shell echo line" not in line and "\x1b[" not in line for line in lines)

    private_findings, is_private = extract_open_findings(
        comment_body="### Cross-family review\nVERDICT: CHANGES_REQUESTED\n\nFindings are held privately.\n"
    )
    assert private_findings == []
    assert is_private is True

    # evaluate_checks fails pending on empty list (never green when checks have not appeared yet).
    empty_checks = evaluate_checks([], HEAD, required_checks=("CI Gate",))
    assert empty_checks.state == "pending"
    assert empty_checks.pending == ("CI Gate",)

    # default_required_checks resolves machinery's CI Gate from fleet_repos.yaml by GitHub slug.
    assert pr_wait.default_required_checks("agentic-machinery/machinery") == ("CI Gate",)

    # Relayed review probe must pass --timeout 1 (never 0, which peer_relay.review_call treats as unbounded).
    seen_cmd: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        seen_cmd.append(list(cmd))
        return subprocess.CompletedProcess(cmd, EXIT_STILL_WAITING, '{"status": "running"}', "")

    monkeypatch.setattr(pr_wait.subprocess, "run", fake_run)
    probe = pr_wait._poll_review_task_live("r1", "a" * 32)
    assert probe.ok is True and probe.status == "running"
    assert seen_cmd and seen_cmd[0][seen_cmd[0].index("--timeout") + 1] == "1"


def test_cli_argument_validation_and_write_boundary_guard(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: malformed CLI arguments or --root inside a write boundary bypass validation."""
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)

    with pytest.raises(SystemExit) as no_target:
        pr_wait.main([])
    assert no_target.value.code == 2

    with pytest.raises(SystemExit) as half_review:
        pr_wait.main(["--task-id", "t1", "--review-task", "r1"])
    assert half_review.value.code == 2

    with pytest.raises(SystemExit) as bad_head:
        pr_wait.main(["--task-id", "t1", "--head", "not-a-sha"])
    assert bad_head.value.code == 2

    monkeypatch.setenv("LU_WRITE_BOUNDARY_BROKER", "/tmp/unused.sock")
    rc = pr_wait.main(["--task-id", "t1", "--root", "/tmp/plane"])
    assert rc == EXIT_UNKNOWN
    assert "forbidden inside a read-only write boundary" in capsys.readouterr().err


def test_poll_review_reads_dispatcher_result_and_prefers_recorded_pr_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: pr_wait drops dispatcher `result` replies, misses unfenced JSON in <details>, or overrides recorded APPROVED with raw carried-only reply."""
    carried_only_reply = json.dumps({
        "schema_version": "code-review-findings.v1",
        "overall": {"correctness": "incorrect", "review_complete": True, "explanation": "Carried P3 note only"},
        "findings": [
            {
                "id": "F1",
                "priority": "P3",
                "title": "Minor style note",
                "location": {"path": "lu_machinery/orchestration/pr_wait.py", "start_line": 12},
            }
        ],
    })
    dispatcher_record = {
        "task_id": "cto-test-r1",
        "status": "done",
        "result": carried_only_reply,
        "verdict_record": {"state": "recorded", "text": "APPROVED"},
    }
    monkeypatch.setattr(
        pr_wait.subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, json.dumps(dispatcher_record), ""),
    )
    probe = pr_wait._poll_review_task_live("cto-test-r1", "a" * 32)
    assert probe.ok is True
    assert probe.status == "done"
    assert probe.reply == carried_only_reply
    assert probe.result_unavailable is None

    # Also surfaces result_unavailable when the dispatcher withholds the reply.
    monkeypatch.setattr(
        pr_wait.subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd, 0, json.dumps({"status": "done", "result_unavailable": "head_moved"}), ""
        ),
    )
    unavail = pr_wait._poll_review_task_live("cto-test-r1", "a" * 32)
    assert unavail.ok is True and unavail.reply is None and unavail.result_unavailable == "head_moved"

    # Unfenced JSON inside <details><summary>Reviewer's reply</summary>...</details> is extracted.
    comment_with_details = _verdict_comment("CHANGES_REQUESTED", extra_body=carried_only_reply)["body"]
    extracted, is_private = extract_open_findings(comment_body=comment_with_details)
    assert is_private is False
    assert len(extracted) == 1
    assert extracted[0]["id"] == "F1"
    assert extracted[0]["location"] == "lu_machinery/orchestration/pr_wait.py:12"

    # When PR is given and GitHub records APPROVED (e.g. carried-only P2/P3), pr_wait returns ready, NOT verdict_rejected.
    clock = FakeClock()
    ready_payload, ready_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="ready",
        required_checks=("CI Gate",),
        review_task="cto-test-r1",
        review_nonce="a" * 32,
        timeout=60.0,
        backend=_backend(
            read_comments=lambda _r, _p: [_verdict_comment("APPROVED", task="cto-test-r1")],
            poll_review=lambda _t, _n: probe,
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert ready_rc == EXIT_EVENT
    assert ready_payload["event"] == "ready"
    assert ready_payload["verdict"]["state"] == "APPROVED"

    # Standalone review wait (no PR) parses the JSON correctness verdict and returns open findings.
    standalone_payload, standalone_rc = run_pr_wait(
        review_task="cto-test-r1",
        review_nonce="a" * 32,
        timeout=60.0,
        backend=_backend(poll_review=lambda _t, _n: probe),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert standalone_rc == EXIT_EVENT
    assert standalone_payload["event"] == "review_done"
    assert standalone_payload["review_task"]["verdict"] == "CHANGES_REQUESTED"
    assert len(standalone_payload["review_task"]["open_findings"]) == 1


def test_fetch_job_failed_log_uses_per_job_rest_endpoint_and_handles_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: failed job log fetch uses `gh run view --log-failed` (refused while sibling jobs run) or breaks on UTF-8 BOM / refusal."""
    calls: list[list[str]] = []
    log_body = (
        "\ufeff2026-12-28T01:08:42.438Z ##[group]Run pytest\n"
        "2026-12-28T01:08:43.100Z FAILED tests/orchestration/test_pr_wait.py::test_boom - AssertionError\n"
    )

    def fake_gh(cmd, **_kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, log_body, "")

    monkeypatch.setattr(pr_wait.github_client, "run", fake_gh)
    adapter = pr_wait._LiveGitHubAdapter()
    raw, err = adapter._fetch_job_failed_log("agentic-machinery/machinery", 161419399871)
    assert err is None and raw == log_body
    assert calls[0][:3] == ["gh", "api", "repos/agentic-machinery/machinery/actions/jobs/161419399871/logs"]
    assert extract_failed_test_nodes(raw) == ["tests/orchestration/test_pr_wait.py::test_boom"]
    assert all(not line.startswith("\ufeff") for line in extract_failed_log_lines(raw))

    # Falls back without --allow-escape-sequences when an older gh rejects that flag, and returns error on API refusal.
    responses = iter([
        subprocess.CompletedProcess(["gh"], 1, "", "unknown flag: --allow-escape-sequences"),
        subprocess.CompletedProcess(["gh"], 1, "", "HTTP 404: job logs unavailable"),
    ])
    monkeypatch.setattr(pr_wait.github_client, "run", lambda _cmd, **_k: next(responses))
    raw2, err2 = adapter._fetch_job_failed_log("agentic-machinery/machinery", 161419399871)
    assert raw2 is None
    assert err2 is not None and "404" in err2


def test_local_mail_probe_fails_closed_on_sqlite_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a locked SQLite mail store crashes pr_wait with sqlite3.OperationalError instead of exit 3 unknown (AC-03)."""
    plane = tmp_path / "plane"
    tasks = tmp_path / "tasks"
    _register_live_task(tasks, "cto-waitone1")
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.delenv("LU_FLEET_COMMS_RELAY", raising=False)
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    with AuthorityService(root=plane) as service:
        service.publish_message(sender="claude-cto", body="urgent", recipients=("cto-waitone1",), kind="message")

    def _raise_locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pr_wait.AuthorityService, "claim_next_delivery", _raise_locked)
    clock = FakeClock()
    payload, rc = run_pr_wait(
        task_id="cto-waitone1",
        timeout=30.0,
        plane_root=plane,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert rc == EXIT_UNKNOWN
    assert payload["event"] == "unknown"
    assert payload["reason"] == "mail_unavailable"
    assert payload["detail"] == "OperationalError"


def test_ejected_between_waits_and_trivial_tier_reporting() -> None:
    """Defect class: ejection between two waits sleeps silently until timeout, or unreviewed Trivial PR falsely claims recorded GitHub approval."""
    clock = FakeClock()
    # F4: restarted --until merged sees merge_queue_enabled=True and in_merge_queue=False on poll 1 -> wakes ejected at once.
    ej_payload, ej_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="merged",
        timeout=540.0,
        poll_interval=45.0,
        backend=_backend(
            read_pr=lambda _r, _p, _b, _q: _open_pr(in_queue=False, queue_enabled=True),
            read_merge_group_failure=lambda _r, _p, _s: [
                {"name": "CI Gate", "conclusion": "FAILURE", "log_lines": ["FAILED tests/a.py::test_b"]}
            ],
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert ej_rc == EXIT_EVENT
    assert ej_payload["event"] == "ejected"
    assert ej_payload["polls"] == 1
    assert ej_payload["was_queued_this_wait"] is False
    assert ej_payload["checks"]["failed"][0]["name"] == "CI Gate"

    # F5: Trivial PR (README.md only) with no recorded verdict reports not_required + recorded_on_github=False.
    triv_payload, triv_rc = run_pr_wait(
        pr=3909,
        repo=REPO,
        expected_head=HEAD,
        until="ready",
        required_checks=("CI Gate",),
        timeout=60.0,
        backend=_backend(
            read_pr_files=lambda _r, _p: [{"filename": "README.md", "status": "modified"}],
            read_comments=lambda _r, _p: [],
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    assert triv_rc == EXIT_EVENT
    assert triv_payload["event"] == "ready"
    assert triv_payload["verdict"]["state"] == "not_required"
    assert triv_payload["verdict"]["recorded_on_github"] is False


def _gql_pr_node(
    number: int,
    *,
    state: str = "OPEN",
    merged: bool = False,
    head: str = HEAD,
    head_ref: str = "agy/test-branch",
    check_runs: list[dict[str, Any]] | None = None,
    comments: list[dict[str, Any]] | None = None,
    files: list[dict[str, str]] | None = None,
    in_queue: bool = False,
    queue_pos: int | None = None,
    queue_state: str | None = None,
    timeline: list[dict[str, Any]] | None = None,
    merge_sha: str | None = None,
    checks_truncated: bool = False,
    comments_truncated: bool = False,
) -> dict[str, Any]:
    runs = check_runs if check_runs is not None else [
        {
            "__typename": "CheckRun",
            "name": "CI Gate",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "startedAt": "2026-12-28T00:00:00Z",
            "completedAt": "2026-12-28T00:01:00Z",
            "detailsUrl": f"https://github.com/{REPO}/actions/runs/5001/job/101",
            "checkSuite": {
                "app": {"slug": "github-actions", "databaseId": 15368},
                "workflowRun": {"databaseId": 5001, "workflow": {"databaseId": 77, "name": "CI"}},
            },
        }
    ]
    file_nodes = files if files is not None else [{"path": "lu_machinery/fleet_comms/seat_wait.py", "changeType": "MODIFIED"}]
    return {
        "number": number,
        "state": state,
        "merged": merged,
        "isDraft": False,
        "isCrossRepository": False,
        "headRefName": head_ref,
        "headRefOid": head,
        "baseRefName": "main",
        "mergeStateStatus": "CLEAN",
        "isInMergeQueue": in_queue,
        "isMergeQueueEnabled": True,
        "mergeCommit": {"oid": merge_sha} if merge_sha else None,
        "mergeQueueEntry": {"position": queue_pos, "state": queue_state} if in_queue else None,
        "labels": {"totalCount": 0, "nodes": []},
        "files": {"totalCount": len(file_nodes), "nodes": file_nodes},
        "timelineItems": {"nodes": timeline or []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": head,
                        "statusCheckRollup": {
                            "state": "SUCCESS",
                            "contexts": {
                                "totalCount": len(runs),
                                "pageInfo": {"hasNextPage": checks_truncated},
                                "nodes": runs,
                            },
                        },
                    }
                }
            ]
        },
        "comments": {
            "totalCount": len(comments or []),
            "pageInfo": {"hasPreviousPage": comments_truncated},
            "nodes": comments or [],
        },
    }


def _gql_verdict_comment(verdict: str, *, head: str = HEAD, task: str = "rev-1") -> dict[str, Any]:
    rest_comment = _verdict_comment(verdict, head=head, task=task)
    return {
        "databaseId": rest_comment["id"],
        "body": rest_comment["body"],
        "author": {"login": RECORDER_LOGIN},
        "authorAssociation": "OWNER",
        "createdAt": rest_comment["created_at"],
        "updatedAt": rest_comment["updated_at"],
    }


def test_read_repo_pull_requests_single_graphql_call_evaluates_all_states_and_fails_closed() -> None:
    """Defect class: batch repo PR reader makes multiple calls per repo, misreads verdicts/ejections, or reports green on truncation/errors."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        calls.append((query, variables))
        return {
            "data": {
                "viewer": {"login": RECORDER_LOGIN},
                "repository": {
                    "pullRequests": {
                        "totalCount": 3,
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [
                            _gql_pr_node(
                                101,
                                head_ref="agy/w1",
                                comments=[_gql_verdict_comment("APPROVED", task="rev-101")],
                            ),
                            _gql_pr_node(
                                102,
                                head_ref="agy/w2",
                                check_runs=[
                                    {
                                        "__typename": "CheckRun",
                                        "name": "Ruff",
                                        "status": "COMPLETED",
                                        "conclusion": "FAILURE",
                                        "startedAt": "2026-12-28T00:00:00Z",
                                        "completedAt": "2026-12-28T00:01:00Z",
                                        "detailsUrl": f"https://github.com/{REPO}/actions/runs/5002/job/102",
                                        "checkSuite": {
                                            "app": {"slug": "github-actions", "databaseId": 15368},
                                            "workflowRun": {"databaseId": 5002, "workflow": {"databaseId": 77, "name": "CI"}},
                                        },
                                    }
                                ],
                                timeline=[
                                    {
                                        "__typename": "RemovedFromMergeQueueEvent",
                                        "beforeCommit": {"oid": HEAD},
                                        "createdAt": "2026-12-28T00:02:00Z",
                                        "reason": "MERGE_CONFLICT",
                                    }
                                ],
                            ),
                            _gql_pr_node(103, head_ref="agy/w3", checks_truncated=True, comments_truncated=True),
                        ],
                    },
                    "p_200": _gql_pr_node(200, state="MERGED", merged=True, merge_sha=MERGE_SHA),
                    "p_201": None,
                },
            },
            "errors": [{"type": "NOT_FOUND", "path": ["repository", "p_201"], "message": "not found"}],
        }

    batch = pr_wait.read_repo_pull_requests(
        REPO,
        pr_numbers=(200, 201),
        include_open=True,
        graphql_fn=fake_graphql,
    )
    assert len(calls) == 1
    assert batch.ok is True
    assert batch.by_number[101].checks_state == "green"
    assert batch.by_number[101].verdict_state == "APPROVED"
    assert batch.by_number[102].checks_state == "red"
    assert batch.by_number[102].failed_checks == ("Ruff",)
    assert batch.by_number[102].failed_check_keys == ("Ruff@2026-12-28T00:01:00Z",)
    assert batch.by_number[102].queue_ejected_token == "2026-12-28T00:02:00Z:MERGE_CONFLICT"
    # Truncated check/comment pages must fail closed as unknown, never green.
    assert batch.by_number[103].checks_state == "unknown"
    assert batch.by_number[103].verdict_state == "unknown"
    assert batch.by_number[200].state == "MERGED"
    assert batch.by_number[200].merge_commit == MERGE_SHA
    assert batch.by_number[201].state == "unknown"
    assert batch.by_number[201].reason == "pr_not_found"

    # N1: null files on a Ukrainian repo must fail closed as unknown, never APPROVED.
    null_files_node = _gql_pr_node(
        301,
        comments=[_gql_verdict_comment("APPROVED", task="rev-301")],
    )
    null_files_node["files"] = None
    uk_batch = pr_wait.read_repo_pull_requests(
        "learn-ukrainian/learn-ukrainian.github.io",
        pr_numbers=(301,),
        include_open=False,
        graphql_fn=lambda _q, _v: {
            "data": {"viewer": {"login": RECORDER_LOGIN}, "repository": {"p_301": null_files_node}}
        },
    )
    assert uk_batch.ok is True
    assert uk_batch.by_number[301].verdict_state == "unknown"
    assert uk_batch.by_number[301].reason == "pr_files_incomplete"

    # Non-NOT_FOUND GraphQL failure fails closed for the repository.
    failed_batch = pr_wait.read_repo_pull_requests(
        REPO,
        pr_numbers=(101,),
        include_open=False,
        graphql_fn=lambda _q, _v: {"errors": [{"type": "INTERNAL", "message": "boom"}]},
    )
    assert failed_batch.ok is False
    assert failed_batch.reason == "github_graphql_error"

    # parse_pr_ref accepts OWNER/NAME#N and rejects malformed strings.
    assert pr_wait.parse_pr_ref("agentic-machinery/machinery#3909") == ("agentic-machinery/machinery", 3909)
    with pytest.raises(ValueError, match="invalid PR reference"):
        pr_wait.parse_pr_ref("3909")

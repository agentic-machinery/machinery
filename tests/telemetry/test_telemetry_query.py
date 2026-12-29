"""Caller scoping of ``telemetry.query`` (TRACETEL-1128 plan Slice 4).

Binding invariants: a public caller sees confirmed-public events only, its answers are identical with and without
private data, and any identifier it may not see answers exactly like an unknown one.
"""

from __future__ import annotations

import json
import os
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import query
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.telemetry import heldout_fixtures as fixtures

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
REPOS = fixtures.REPOS


@pytest.fixture
def batch_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    fixtures.build(tmp_path, NOW)
    return tmp_path / "batch_state"


def _public(batch_state: Path) -> query._Read:
    return query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS)


def test_legacy_event_shown_with_a_guessed_server(
        batch_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-beta")
    task = "heldout-fix-1"
    timeline = query.trace(_public(batch_state), task)["result"]["timeline"]
    assert [event["host_id"] for event in timeline] == ["unknown", "host-alpha", "host-beta", "host-beta"]
    mismatched = query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS, host_id="unknown")
    assert [event["host_id"] for event in query.trace(mismatched, task)["result"]["timeline"]] == ["unknown"]
    selected = query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS, host_id="host-beta")
    filtered = query.trace(selected, task)["result"]["timeline"]
    assert [event["stage"] for event in filtered] == ["review", "ci"]
    assert [event["host_id"] for event in query.errors(selected)["result"]["failures"]] == ["host-beta"]


@pytest.mark.usefixtures("configured_roots")
def test_task_trace_names_the_ticket_it_was_dispatched_for(
        batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hermetic_monitor: None,
        capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: a task trace cannot name the ticket it was dispatched for."""
    from lu_machinery.dispatcher import cli, git, store, worker
    from lu_machinery.orchestration import task_identity, task_lifecycle
    from lu_machinery.review import record_cf_verdict as cf

    monkeypatch.setenv("LU_TASKS_DIR", str(batch_state / "tasks"))
    monkeypatch.setattr(emit_mod, "disk_space", fixtures._ample_disk)
    monkeypatch.setattr(git, "resolve_repo", lambda _key: (tmp_path, {"key": "pub", "github": "example-org/pub"}))
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_kw: (tmp_path, "codex/fixture", fixtures.SHA["fix"]))
    monkeypatch.setattr(git, "create_worktree", lambda *_a, **_kw: None)

    def settle(_spec, record, prompt, _timeout):
        store.create(record, prompt)
        store.replace({**record, "status": "done"})

    monkeypatch.setattr(worker, "start", settle)
    issue_reads = []

    def gh(*args, **_kwargs):
        issue_reads.append(args)
        return json.dumps({"body": "## Dependencies\nnone\n"})

    monkeypatch.setattr(git, "_gh", gh)
    cases = (
        ("codex-Explicit-Card", ("--task-card", "example-org/pub#1712"), "example-org/pub#1712"),
        ("explicit-card", (), "example-org/pub#1713"),
    )
    brief = tmp_path / "brief.md"
    brief.write_text("Card: example-org/pub#1713 (trace correlation)\n", encoding="utf-8")
    for task_id, flags, _ in cases:
        assert cli.main([
            "dispatch", "--agent", "codex", "--model", current_sol(), "--mode", "read-only",
            "--task-id", task_id, "--prompt-file", str(brief), *flags,
        ]) == 0
    assert issue_reads == [("api", "repos/example-org/pub/issues/1712")]

    for task_id, _, ticket in cases:
        record = store.read(task_id)
        assert record is not None and record.get("ticket") == ticket
        result = query.trace(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), task_id)["result"]
        repo, _, number = ticket.partition("#")
        assert result["ticket"] == ticket
        assert result["ticket_url"] == f"https://github.com/{repo}/issues/{number}"
        assert [item["ticket"] for item in result["timeline"]] == [ticket]

    head, older = fixtures.SHA["fix"], fixtures.SHA["review_a"]
    monkeypatch.setattr(git, "review_branch_start", lambda *_a, **_kw: head)
    monkeypatch.setattr(git, "worktree_lock", lambda _repo: nullcontext())
    monkeypatch.setattr(cf, "dispatch_budget_check", lambda *_a, **_kw: None)
    monkeypatch.setattr(cf, "default_branch_review_base", lambda *_a: (older, older))

    def review_facts(**kw):
        commits = tuple(cf._attribute_trailer(  # read the real, case-sensitive task-store keys
            sha, f"codex/{task_id}", repository=kw["repository"], task_root=kw["task_root"],
        ) for sha, (task_id, _, _) in zip((head, older), cases, strict=True))
        return cf.BranchReviewFacts(kw["repository"], older, kw["head_sha"], older, commits,
                                    frozenset({"openai"}), None, None, (), (), frozenset(), frozenset(), ())

    monkeypatch.setattr(cf, "collect_branch_review_facts", review_facts)
    assert cli.main([
        "dispatch", "--agent", "agy", "--model", "gemini-4-neon-high", "--mode", "read-only",
        "--task-id", "card-review", "--branch", "codex/fixture", "--risk", "medium", "--prompt-file", str(brief),
    ]) == 0
    review = store.read("card-review")
    assert review is not None and review.get("ticket") == "example-org/pub#1712"
    fixtures._append(batch_state, emit_mod.review_round_event(
        review, pr=171, reviewed_sha=head, review_round=1, verdict="APPROVED", now=NOW, repos=REPOS,
    ), NOW)
    timeline = query.trace(_public(batch_state), "card-review")["result"]["timeline"]
    assert len(timeline) == 3
    assert {event["ticket"] for event in timeline} == {"example-org/pub#1712"}
    assert {event["task_id"] for event in timeline} == {"codex-Explicit-Card", "card-review"}
    assert issue_reads == [("api", "repos/example-org/pub/issues/1712")]

    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--mode", "read-only",
        "--task-id", "ordered-brief", "--prompt", "Card: none\n",
    ]) == 0
    ordered = query.trace(_public(batch_state), "ordered-brief")["result"]
    assert (ordered["ticket"], ordered["ticket_url"], ordered["acceptance_criteria"]) == ("none", None, None)

    card_file = tmp_path / "card.md"
    card_file.write_text("## Dependencies\nnone\n", encoding="utf-8")
    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--mode", "read-only",
        "--task-id", "local-card", "--task-card", str(card_file), "--prompt-file", str(brief),
    ]) == 0
    assert query.trace(_public(batch_state), "local-card")["result"]["ticket"] is None

    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--mode", "read-only",
        "--task-id", "private-card", "--prompt", "Card: example-org/priv#1714\n",
    ]) == 0
    with pytest.raises(query.NotFound):
        query.trace(_public(batch_state), "private-card")
    private = query.trace(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), "private-card")["result"]
    assert private["ticket"] == "example-org/priv#1714"

    identity = task_identity.build_identity(
        repository="example-org/pub", github_issue_number=1712, github_issue_url=None,
        stream_epic=1, stream_epic_url=None, semantic_title="Correlate task tickets", task_family="telemetry",
        role="implementation", fresh_task_id="codex-Explicit-Card", terminal_goal="merge", lifecycle_state="active",
    )
    snapshot = task_lifecycle.build_ac_snapshot(
        "## Acceptance criteria\n- [ ] AC-01 — The trace names the ticket.\n",
        {"AC-01": {"due_state": "MERGED", "required_evidence": ["test"]}}, finalized_at=NOW.isoformat(),
    )
    ledger = task_lifecycle.build_lifecycle(
        identity, author_family="openai", ac_snapshot=snapshot, required_checks=["CI Gate"], now=NOW.isoformat(),
    )
    path = task_lifecycle.issue_lifecycle_path(tmp_path, "example-org/pub", 1712)
    task_lifecycle.write_lifecycle(path, ledger)
    capsys.readouterr()
    assert query.main(["--scope", "all", "--batch-state", str(batch_state), "trace", "card-review"]) == 0
    traced = json.loads(capsys.readouterr().out)["result"]
    assert traced["acceptance_criteria"] == [{"id": "AC-01", "due_state": "MERGED", "state": "unknown"}]
    assert query.trace(_public(batch_state), "card-review")["result"]["acceptance_criteria"] is None

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lu_machinery.api import telemetry_router
    from lu_machinery.api.monitor_context import fixture_context

    app = FastAPI()
    app.include_router(telemetry_router.router)
    app.dependency_overrides[telemetry_router.get_ctx] = lambda: fixture_context(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/telemetry/v1/trace/card-review")
    assert response.status_code == 200 and response.json()["result"] == traced

    other_state = tmp_path / "other-state"
    task_lifecycle.write_lifecycle(task_lifecycle.issue_lifecycle_path(other_state, "example-org/pub", 1712), ledger)
    path.unlink()
    monkeypatch.setenv("LU_STATE_ROOT", str(other_state))
    assert query.main(["--scope", "all", "trace", "card-review"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == traced


def _public_answers(batch_state: Path) -> str:
    """Every public answer the fixtures allow, as one canonical document."""
    deployed_at = (NOW - timedelta(hours=2)).isoformat()
    answers = {
        "trace": query.trace(_public(batch_state), "heldout-fix-1"),
        "errors": query.errors(_public(batch_state), hours=24),
        "triggers": query.triggers(_public(batch_state), "pub", 102),
        "tests": query.tests(_public(batch_state), "pub", 5102, junit=query.junit_root(batch_state)),
        "deploy": query.deploy_check(_public(batch_state), deployed_at=deployed_at, live_revision="d" * 40),
        "capacity": query.capacity(_public(batch_state), hours=24),
    }
    return json.dumps(answers, sort_keys=True)


def _private_burst(batch_state: Path) -> None:
    """Private data touching every join a public answer makes: same task id, PR, head, run id and window."""
    at = NOW - timedelta(minutes=30)
    for status, reason in (("failed", "admission_capacity"), ("failed", None), ("done", None)):
        event = emit_mod.settlement_event({"task_id": "heldout-fix-1", "run_nonce": f"p-{status}-{reason}",
                                           "status": status, "never_started_reason": reason, "repo": "priv",
                                           "pr": 101, "pinned_head": fixtures.SHA["fix"],
                                           **fixtures.TRACE_FIX}, now=at, repos=REPOS)
        assert emit_mod.append_event(batch_state, event, now=at, disk=fixtures._ample_disk) == "written"
    review = emit_mod.review_round_event({"task_id": "private-review", "run_nonce": "p", "repo": "priv"}, pr=102,
                                         reviewed_sha=fixtures.SHA["review_b"], review_round=3, verdict="BLOCKED",
                                         now=at, repos=REPOS)
    assert emit_mod.append_event(batch_state, review, now=at, disk=fixtures._ample_disk) == "written"
    fixtures._ci(batch_state, at, repo="priv", pr=102, head=fixtures.SHA["review_b"], run_id=5102)


def test_private_only_data_leaves_every_public_answer_identical(batch_state: Path) -> None:
    """Defect class: a private settlement, review or CI run moves a public lookup, join or aggregate."""
    before = _public_answers(batch_state)
    _private_burst(batch_state)
    assert _public_answers(batch_state) == before
    trusted = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    assert query.errors(trusted, hours=24)["result"] != json.loads(before)["errors"]["result"]  # the burst is real


@pytest.mark.parametrize(("probe", "private_id", "unknown_id"), [
    ("trace", "heldout-capacity-1", "never-dispatched"),
    ("capacity", "heldout-capacity-1", "never-dispatched"),
    ("tests", 9001, 424242),
    ("triggers", 103, 999),
])
def test_private_and_unknown_ids_are_indistinguishable_to_a_public_caller(
        batch_state: Path, probe: str, private_id: object, unknown_id: object) -> None:
    """Defect class: a public existence probe tells a private identifier from an unknown one."""

    def ask(identifier: object) -> str:
        read = _public(batch_state)
        try:
            if probe == "trace":
                query.trace(read, identifier)  # type: ignore[arg-type]
            elif probe == "capacity":
                query.capacity(read, task_id=identifier)  # type: ignore[arg-type]
            elif probe == "tests":
                query.tests(read, "priv", identifier, junit=query.junit_root(batch_state))  # type: ignore[arg-type]
            else:
                query.triggers(read, "priv", identifier)  # type: ignore[arg-type]
        except query.NotFound:
            return "not_found"
        return "found"

    assert ask(private_id) == ask(unknown_id) == "not_found"
    trusted = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    if probe == "trace":
        assert query.trace(trusted, private_id)["result"]["task_id"] == private_id  # type: ignore[arg-type]


def test_legacy_and_unclassified_records_never_reach_a_public_query(batch_state: Path) -> None:
    """Defect class: a legacy v1 line (with cwd) or a public-scope event no longer confirmed public is served."""
    root = emit_mod.events_root(batch_state)
    legacy = {"schema_version": 1, "ts": NOW.isoformat(), "event_type": "task.settled", "task_id": "legacy-task",
              "run_nonce": "n", "status": "failed", "cwd": "/somewhere/private"}
    (root / f"{NOW:%Y-%m-%d}.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    unclassified = emit_mod.settlement_event({"task_id": "gone-public", "run_nonce": "n", "status": "failed",
                                              "repo": "pub"}, now=NOW, repos=REPOS)
    assert emit_mod.append_event(batch_state, unclassified, now=NOW, disk=fixtures._ample_disk) == "written"
    narrowed = {"priv": REPOS["priv"]}  # "pub" is no longer registered: its public events are unclassified
    read = query.open_read(batch_state, query.PUBLIC_CALLER, repos=narrowed)
    for task_id in ("legacy-task", "gone-public", "heldout-fix-1"):
        with pytest.raises(query.NotFound):
            query.trace(read, task_id)
    assert query.errors(read, hours=24)["denominators"]["events_read"] == 0
    assert "/somewhere" not in json.dumps(query.errors(query.open_read(batch_state, query.TRUSTED_CALLER), hours=24))


def test_public_caller_reads_no_private_counters_or_scopes(batch_state: Path) -> None:
    """Defect class: the public envelope reports private drop counters, sources or freshness."""
    document = query.errors(_public(batch_state), hours=24)
    assert document["scopes"] == ["public"] and list(document["denominators"]["log_loss"]) == ["public"]
    assert document["provenance"]["source"] == ["telemetry-event.v2:public"]
    assert all(entry["visibility"] == "public" for entry in document["result"]["failures"])


def test_cli_window_reaches_oldest_retained_date_and_rejects_an_extra_hour(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A shorter query cap hides failures still in the event log."""
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    fixtures._settle(tmp_path, NOW - timedelta(days=29), task_id="oldest", run_nonce="r1", status="failed", repo="pub")
    args = ["--batch-state", str(tmp_path), "errors", "--hours"]
    assert query.main([*args, "720"]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["window"]["since"] == (NOW - timedelta(days=30)).isoformat()
    assert [row["task_id"] for row in answer["result"]["failures"]] == ["oldest"]
    assert query.main([*args, "721"]) == 2
    assert "720" in json.loads(capsys.readouterr().out)["reason"]


def test_deploy_check_keeps_two_equal_windows_at_retention_limit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A deploy too far back would lose part of its equal-length baseline."""
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    deployed = NOW - timedelta(hours=360)
    read = _public(tmp_path)
    result = query.deploy_check(read, deployed_at=deployed.isoformat(), live_revision=None)["result"]
    assert result["baseline"]["since"] == (NOW - timedelta(hours=720)).isoformat()
    assert result["baseline"]["until"] == result["after"]["since"] == deployed.isoformat()
    assert result["after"]["until"] == NOW.isoformat()
    with pytest.raises(query.QueryError, match="360"):
        query.deploy_check(read, deployed_at=(deployed - timedelta(seconds=1)).isoformat(), live_revision=None)


def test_settlement_reemitted_later_counts_in_its_finish_window(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a settlement re-emitted after its finish time is counted in a window it did not finish in."""
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    finished = NOW - timedelta(hours=25)
    task = {"task_id": "replayed", "run_nonce": "r1", "status": "failed", "repo": "pub",
            "finished_at": finished.isoformat()}
    fixtures._settle(tmp_path, finished, **task)
    fixtures._settle(tmp_path, NOW - timedelta(hours=1), **{**task, "status": "timeout"})
    # A later replay of an older version must lose to the later finish.
    fixtures._settle(tmp_path, NOW, **{**task, "finished_at": (finished - timedelta(hours=1)).isoformat()})
    fixtures._settle(tmp_path, NOW - timedelta(hours=2), task_id="legacy", run_nonce="r1",
                     status="failed", repo="pub")

    read = _public(tmp_path)
    recent = query.errors(read, hours=24)["result"]
    assert [entry["task_id"] for entry in recent["failures"]] == ["legacy"]
    wider = query.errors(read, hours=48)["result"]
    assert [entry["task_id"] for entry in wider["failures"]] == ["legacy", "replayed"]
    replayed = wider["failures"][1]
    assert replayed["ts"] == replayed["finished_at"] == finished.isoformat()
    assert replayed["status"] == "timeout"


def test_settled_timeouts_are_classified_under_distinct_failure_codes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: settled timeouts are classified as generic failures."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lu_machinery.agent_runtime.adapters.grok_build import GrokBuildAdapter
    from lu_machinery.api import telemetry_router
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.dispatcher.providers import grok
    from tests.api.test_telemetry_query_api import _confirm_fixture_repos

    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    ctx = fixture_context(tmp_path)
    ctx.roots.batch_state_dir.mkdir()
    _confirm_fixture_repos(ctx, monkeypatch)
    deadline = {"error_kind": "retry_deadline", "message": "The model did not answer within 300s, the headless retry deadline."}
    grok_error = grok.parse("", json.dumps(deadline), 1, None).error
    grok_review_code = GrokBuildAdapter().parse_response(
        stdout="", stderr=json.dumps(deadline), returncode=1, output_file=None,
    ).failure_code
    grok_tool_output = grok.parse("", json.dumps({"type": "tool_result", **deadline}), 1, None).error
    cases = (
        ("process-deadline", {"status": "timeout", "error": "process deadline exceeded"}),
        ("deadline-with-child", {"status": "timeout", "kill_reason": "hard_timeout",
                                 "error": "orphaned_child_tasks: child; process deadline exceeded"}),
        ("initial-response", {"status": "timeout", "kill_reason": "initial_response_timeout"}),
        ("stdout-silence", {"status": "timeout", "error": "stdout_silence_timeout fired after 3600s without stdout output"}),
        ("scope-runtime", {"status": "timeout", "kill_reason": "scope_runtime_max_timeout"}),
        ("placed-deadline", {"status": "timeout", "error": "placed provider deadline exceeded"}),
        ("admission-lock", {"status": "failed", "never_started_reason": "admission_capacity",
                            "error": "admission_capacity: ❌ dispatch admission lock unavailable: "
                                     "another dispatch held /fixture/.lock for more than 60s; retry the dispatch"}),
        ("worktree-lock", {"status": "failed", "never_started_reason": "setup_refusal",
                           "error": "setup_refusal: worktree lock for /fixture/tree still held by another process after 30s"}),
        ("repository-lock", {"status": "failed", "never_started_reason": "setup_refusal",
                             "error": "setup_refusal: dispatcher worktree attachment lock busy"}),
        ("provider-deadline", {"status": "failed", "agent": "grok", "error": grok_error}),
        ("provider-review-deadline", {"status": "failed", "agent": "grok", "error": grok_review_code}),
        ("provider-tool-output", {"status": "failed", "agent": "grok", "error": grok_tool_output}),
        ("startup-gate", {"status": "no_deliverable", "timeout_code": "startup_gate_timeout"}),
        ("untyped-startup-gate", {"status": "no_deliverable", "no_deliverable_reason": "no_commits_or_unknown",
                                  "final_text": "The session gate timed out (rc=124)"}),
        ("delivered", {"status": "done", "timeout_code": "startup_gate_timeout"}),
        ("legacy-unknown", {"status": "timeout"}),
    )
    for task_id, record in cases:
        fixtures._settle(ctx.roots.batch_state_dir, NOW, task_id=task_id, run_nonce="r1", repo="pub", **record)

    app = FastAPI()
    app.include_router(telemetry_router.router)
    app.dependency_overrides[telemetry_router.get_ctx] = lambda: ctx
    response = TestClient(app).get("/api/telemetry/v1/errors?hours=24")
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["failures_by_code"] == {
        "admission:admission_lock_timeout": 1,
        "admission:worktree_lock_timeout": 2,
        "run:failed": 1,
        "run:initial_response_timeout": 1,
        "run:no_commits_or_unknown": 1,
        "run:placed_provider_deadline_timeout": 1,
        "run:process_deadline_timeout": 2,
        "run:provider_retry_deadline_timeout": 2,
        "run:scope_runtime_max_timeout": 1,
        "run:startup_gate_timeout": 1,
        "run:stdout_silence_timeout": 1,
        "run:timeout": 1,
    }
    assert "/fixture/.lock" not in json.dumps(result)
    assert "/fixture/tree" not in json.dumps(result)


def test_unknown_is_never_reported_as_zero(batch_state: Path) -> None:
    """Defect class: an empty window, damaged counters or an unbound CI attempt read as zero or as passing."""
    empty = query.capacity(_public(batch_state), since=(NOW - timedelta(minutes=1)).isoformat())["result"]
    assert empty["state"] == "unknown" and empty["settlements"] is None and empty["constraints"] is None
    (emit_mod.events_root(batch_state) / "public" / emit_mod.COUNTERS_FILE).write_text("{", encoding="ascii")
    document = query.errors(_public(batch_state), hours=24)
    assert document["denominators"]["log_loss"] == {"public": None}
    assert document["denominators"]["log_complete"] is False


def test_loss_before_the_window_leaves_the_window_complete(batch_state: Path) -> None:
    """Defect class: lifetime drop counters mark every later window incomplete, so one past reserve shortage
    reads as continuing loss; or a loss inside the window is reported as complete."""
    counters = emit_mod.events_root(batch_state) / "public" / emit_mod.COUNTERS_FILE
    document = {"schema": emit_mod.COUNTERS_SCHEMA, "dropped": dict.fromkeys(emit_mod.DROP_REASONS, 0),
                "emit_errors": 0}
    document["dropped"]["reserve"] = 3
    counters.write_text(json.dumps(document), encoding="ascii")
    lost_at = (query._now() - timedelta(hours=3)).replace(microsecond=0)
    os.utime(counters, (lost_at.timestamp(), lost_at.timestamp()))

    after = query.errors(_public(batch_state), hours=1)["denominators"]
    covering = query.errors(_public(batch_state), hours=6)["denominators"]
    assert after["log_loss"]["public"]["dropped"] == {"reserve": 3}
    assert after["log_loss"]["public"]["last_loss_at"] == lost_at.isoformat()
    assert (after["log_complete"], covering["log_complete"]) == (True, False)
    assert query.trace(_public(batch_state), "heldout-fix-1")["denominators"]["log_complete"] is False


def test_symlinked_scope_is_unavailable_not_empty(batch_state: Path, tmp_path: Path) -> None:
    """Defect class: a symlinked telemetry directory is followed, or reads as an empty log."""
    private = emit_mod.events_root(batch_state) / "private"
    moved = tmp_path / "elsewhere"
    private.rename(moved)
    private.symlink_to(moved, target_is_directory=True)
    with pytest.raises(query.Unavailable):
        query.errors(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), hours=24)
    query.errors(query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS), hours=24)  # public stays readable


def test_malformed_arguments_refuse_before_any_lookup(batch_state: Path) -> None:
    """Defect class: a path-like or oversized identifier reaches a file path or a join."""
    read = _public(batch_state)
    for call in (lambda: query.trace(read, "../x"), lambda: query.triggers(read, "a/b", 1),
                 lambda: query.tests(read, "pub", 0, junit=query.junit_root(batch_state)),
                 lambda: query.errors(read, hours=10_000),
                 lambda: query.deploy_check(read, deployed_at="yesterday", live_revision=None)):
        with pytest.raises(query.QueryError):
            call()


def test_cli_exit_codes_and_public_default(batch_state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: the CLI reads private data without --scope all, or a miss exits 0."""
    assert query.main(["--batch-state", str(batch_state), "capacity", "--task-id", "heldout-capacity-1"]) == 3
    assert json.loads(capsys.readouterr().out) == {"detail": "not_found"}
    assert query.main(["--batch-state", str(batch_state), "--scope", "all", "capacity", "--task-id",
                       "heldout-capacity-1"]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["latest"] == "constraint_recorded"
    assert query.main(["--batch-state", str(batch_state), "trace", "../etc"]) == 2


def _junit(batch_state: Path, run_id: int, attempt: int, cases: str) -> None:
    directory = query.junit_root(batch_state) / "priv" / str(run_id) / str(attempt)
    directory.mkdir(parents=True)
    (directory / "shard.xml").write_text(f'<testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>',
                                         encoding="utf-8")


def test_bracketed_parameters_and_unsafe_paths_are_never_served(batch_state: Path) -> None:
    """Defect class: a parameter holding ']' survives stripping, or a non-repository path is served as a test id."""
    at = NOW - timedelta(minutes=5)
    fixtures._ci(batch_state, at, repo="priv", pr=110, head=fixtures.SHA["group"], run_id=9100)
    _junit(batch_state, 9100, 1, (
        '<testcase classname="tests.test_a" name="test_model[claude-opus-5-5[1m]]" file="tests/test_a.py">'
        '<failure message="m"/></testcase>'
        '<testcase classname="tests.test_a" name="test_net[[::1]:443]" file="tests/test_a.py"><failure/></testcase>'
        '<testcase classname="tests.test_a" name="test_env[{&quot;env&quot;: [&quot;X&quot;]}]" file="tests/test_a.py">'
        '<failure/></testcase>'
        '<testcase classname="home.op.tests.test_b" name="test_b" file="/home/op/tests/test_b.py"><failure/></testcase>'
        '<testcase classname="tests.test_c" name="test_c" file="tests/../../test_c.py"><failure/></testcase>'))
    read = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    document = query.tests(read, "priv", 9100, junit=query.junit_root(batch_state))
    result = document["result"]
    assert result["failing_tests"] == ["tests/test_a.py::test_env", "tests/test_a.py::test_model",
                                       "tests/test_a.py::test_net"]
    assert result["unrecognized_failing_ids"] == 2
    served = json.dumps(document)
    assert "[" not in "".join(result["failing_tests"]) and "/home/op" not in served and ".." not in served


def test_sibling_tasks_of_one_driver_trace_never_join(batch_state: Path) -> None:
    """Defect class: a bare shared trace id pulls a sibling task's review and CI into another task's timeline."""
    driver = emit_mod.mint_trace()
    at = NOW - timedelta(minutes=20)
    for index, (pr, verdict, conclusion) in enumerate(((120, "APPROVED", "success"),
                                                       (121, "CHANGES_REQUESTED", "failure"))):
        span = {"trace_id": driver["trace_id"], "span_id": f"{index + 1:016x}", "parent_span_id": driver["span_id"]}
        head = f"{index + 7:x}" * 40
        worker = {"task_id": f"worker-{index}", "run_nonce": "w", "status": "done", "repo": "priv", "pr": pr,
                  "pinned_head": "0" * 39 + "1" if index else "0" * 39 + "2", **span}
        _append = fixtures._append
        _append(batch_state, emit_mod.settlement_event(worker, now=at, repos=REPOS), at)
        review = {"task_id": f"review-{index}", "run_nonce": "r", "repo": "priv",
                  "trace_id": driver["trace_id"], "span_id": f"{index + 9:016x}", "parent_span_id": span["span_id"]}
        _append(batch_state, emit_mod.review_round_event(review, pr=pr, reviewed_sha=head, review_round=1,
                                                         verdict=verdict, now=at, repos=REPOS), at)
        owner = {"pr": pr, "head_sha": head, "repo": "priv", **span}
        fixtures._ci(batch_state, at, repo="priv", pr=pr, head=head, run_id=9200 + index, conclusion=conclusion,
                     owners=(owner,))
    read = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    green = query.trace(read, "worker-0")["result"]
    assert green["stages"] == {"run": "ok", "review": "approved", "ci": "ok"} and green["failed_stage"] is None
    assert {entry.get("pr") for entry in green["timeline"]} == {120}
    assert query.trace(read, "worker-1")["result"]["failed_stage"] == "ci"


def test_trace_names_each_run_stage_duration_and_the_slowest_stage(batch_state: Path) -> None:
    """Defect class: a stage time is missing or wrong in the trace, so the slow stage of a run cannot be identified.

    A run with every stage time gets each stage's seconds and its slowest stage; an older run without them gets
    nulls and no slowest stage (unknown, never zero); a stage time that is not a UTC instant is refused as invalid.
    """
    at = NOW - timedelta(minutes=5)
    start = NOW - timedelta(minutes=30)
    offsets = {"requested_at": 0, "admitted_at": 4, "running_at": 10, "provider_exited_at": 610, "finished_at": 622}
    times = {name: (start + timedelta(seconds=value)).isoformat() for name, value in offsets.items()}
    fixtures._settle(batch_state, at, task_id="staged", run_nonce="s", status="done", repo="pub", **times)
    fixtures._settle(batch_state, at, task_id="unstaged", run_nonce="u", status="done", repo="pub")
    local = {**times, "running_at": "2026-11-28T11:40:10"}
    fixtures._settle(batch_state, at, task_id="naive", run_nonce="n", status="done", repo="pub", **local)
    read = _public(batch_state)

    (staged,) = query.trace(read, "staged")["result"]["timeline"]
    assert staged["run_stages_s"] == {"admission": 4.0, "setup": 6.0, "execution": 600.0, "closeout": 12.0}
    assert staged["slowest_run_stage"] == "execution"
    assert {name: staged[name] for name in emit_mod.STAGE_TIMES} == times
    (unstaged,) = query.trace(read, "unstaged")["result"]["timeline"]
    assert unstaged["run_stages_s"] == dict.fromkeys(query.RUN_STAGES)
    assert unstaged["slowest_run_stage"] is None
    (naive,) = query.trace(read, "naive")["result"]["timeline"]
    assert "running_at" not in naive
    assert naive["run_stages_s"] == {"admission": 4.0, "setup": None, "execution": None, "closeout": 12.0}
    assert naive["slowest_run_stage"] is None


def test_tests_reports_the_exact_attempt_record_after_a_later_push(batch_state: Path) -> None:
    """Defect class: a later stale_head record of the same run masks the attempt's exact conclusion."""
    at = NOW - timedelta(minutes=10)
    fixtures._ci(batch_state, at, repo="priv", pr=130, head=fixtures.SHA["group"], run_id=9300)
    stale = emit_mod.ci_result_event(repo="priv", visibility="private", pr=130, pr_head_sha="e" * 40,
                                     runs=[fixtures._run(9300, 1, fixtures.SHA["group"], "failure")[0]],
                                     tested_sha=None, jobs=None, jobs_attempt=None, owners=[], now=at + timedelta(
                                         minutes=1), repos=REPOS)
    fixtures._append(batch_state, stale, at + timedelta(minutes=1))
    result = query.tests(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), "priv", 9300,
                         junit=query.junit_root(batch_state))["result"]
    assert (result["evidence"], result["ci_binding"], result["conclusion"], result["failed_jobs"]) == (
        "missing_junit", "exact", "failure", 1)


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59", "", "2026-11-28"])
def test_out_of_range_or_naive_times_are_invalid_queries(batch_state: Path, value: str) -> None:
    """Defect class: a caller-supplied time overflows or slips through as a 500 instead of an invalid query."""
    read = _public(batch_state)
    for call in (lambda: query.errors(read, since=value), lambda: query.capacity(read, since=value),
                 lambda: query.deploy_check(read, deployed_at=value, live_revision=None)):
        with pytest.raises(query.QueryError):
            call()


def test_malformed_arguments_never_read_the_log(batch_state: Path) -> None:
    """Defect class: a malformed request scans the log before it is refused."""
    read = _public(batch_state)
    for call in (lambda: query.trace(read, "../x"), lambda: query.triggers(read, "a/b", 1),
                 lambda: query.tests(read, "pub", 0, junit=query.junit_root(batch_state)),
                 lambda: query.errors(read, hours=10_000), lambda: query.capacity(read, since="yesterday"),
                 lambda: query.deploy_check(read, deployed_at="yesterday", live_revision=None)):
        with pytest.raises(query.QueryError):
            call()
    assert read.counters == {}
    public = emit_mod.events_root(batch_state) / "public"
    public.rename(public.with_name("moved"))
    public.symlink_to(public.with_name("moved"), target_is_directory=True)
    assert query.main(["--batch-state", str(batch_state), "trace", "../etc"]) == 2  # invalid, not unavailable


def test_unreadable_junit_directory_is_unavailable(batch_state: Path) -> None:
    """Defect class: an unreadable JUnit directory escapes as an unhandled error (a 500 or a path traceback)."""
    directory = query.junit_root(batch_state) / "priv" / "9001" / "2"
    directory.chmod(0)
    try:
        with pytest.raises(query.Unavailable):
            query.tests(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), "priv", 9001,
                        junit=query.junit_root(batch_state))
    finally:
        directory.chmod(0o700)


def test_an_unbound_refresh_never_replaces_exact_attempt_evidence(batch_state: Path) -> None:
    """Defect class: a later same-key refresh without bound jobs (PR poll or merge-group lookup failure) erases the
    exact conclusion of that attempt."""
    at = NOW - timedelta(minutes=8)
    head = fixtures.SHA["group"]
    fixtures._ci(batch_state, at, repo="priv", pr=140, head=head, run_id=9400)
    run = fixtures._run(9400, 1, head, "failure")[0]
    unbound = emit_mod.ci_result_event(repo="priv", visibility="private", pr=140, pr_head_sha=head, runs=[run],
                                       tested_sha=None, jobs=None, jobs_attempt=None, owners=[],
                                       now=at + timedelta(minutes=1), repos=REPOS)
    assert unbound["ci_binding"] == "ambiguous"
    fixtures._append(batch_state, unbound, at + timedelta(minutes=1))
    group_run, group_jobs = fixtures._run(9500, 1, "f" * 40, "failure")
    for offset, jobs in ((2, group_jobs), (3, None)):  # the second lookup of the attempt's jobs failed
        when = at + timedelta(minutes=offset)
        fixtures._append(batch_state, emit_mod.merge_group_event(
            repo="priv", visibility="private", run=group_run, jobs=jobs, jobs_attempt=1 if jobs else None,
            receipt=None, now=when, repos=REPOS), when)
    read = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    for run_id in (9400, 9500):
        result = query.tests(read, "priv", run_id, junit=query.junit_root(batch_state))["result"]
        assert (result["ci_binding"], result["conclusion"], result["evidence"]) == ("exact", "failure",
                                                                                    "missing_junit")


@pytest.mark.parametrize("argv", [
    ["errors", "--since", NOW.isoformat(), "--hours", "10000"],
    ["capacity", "--since", NOW.isoformat(), "--hours", "10000"],
    ["capacity", "--task-id", "heldout-capacity-1", "--hours", "10000"],
    ["capacity", "--task-id", "heldout-capacity-1", "--since", "yesterday"],
])
def test_mixed_or_unused_selectors_are_invalid(batch_state: Path, argv: list[str]) -> None:
    """Defect class: a supplied selector is ignored instead of refused (an out-of-range value slips through)."""
    assert query.main(["--batch-state", str(batch_state), "--scope", "all", *argv]) == 2


def test_junit_with_an_unknown_encoding_is_unavailable(batch_state: Path) -> None:
    """Defect class: a staged JUnit declaring an unknown encoding escapes as an unhandled LookupError."""
    fixtures._ci(batch_state, NOW - timedelta(minutes=3), repo="priv", pr=150, head=fixtures.SHA["group"], run_id=9600)
    directory = query.junit_root(batch_state) / "priv" / "9600" / "1"
    directory.mkdir(parents=True)
    (directory / "shard.xml").write_bytes(b'<?xml version="1.0" encoding="no-such-codec"?><testsuites/>')
    with pytest.raises(query.Unavailable):
        query.tests(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), "priv", 9600,
                    junit=query.junit_root(batch_state))


def test_extreme_integer_in_a_line_is_skipped_not_raised(batch_state: Path) -> None:
    """Defect class: one planted line with a huge integer overflows validation and breaks every public query."""
    line = json.dumps({**emit_mod.settlement_event({"task_id": "huge", "run_nonce": "n", "status": "done",
                                                    "repo": "pub"}, now=NOW, repos=REPOS)})
    line = line.replace('"duration_s": null', '"duration_s": 1' + "0" * 400)
    segment = emit_mod.events_root(batch_state) / "public" / f"{NOW:%Y-%m-%d}.jsonl"
    with segment.open("a", encoding="ascii") as stream:
        stream.write(line + "\n")
    with pytest.raises(query.NotFound):
        query.trace(_public(batch_state), "huge")
    assert query.errors(_public(batch_state), hours=24)["denominators"]["events_read"] > 0


def test_unbound_cancellation_not_counted_failed(batch_state: Path) -> None:
    """Defect class: an unbound cancellation counted as failed. A run cancelled before its tested-commit notice
    (``ci_binding`` ambiguous) made ``trace`` report a failed CI stage and ``errors`` list it as a failure."""
    at = NOW - timedelta(minutes=5)
    head, span = "9" * 40, {"trace_id": "1" * 32, "span_id": "2" * 16}
    worker = {"task_id": "worker-cancel", "run_nonce": "w", "status": "done", "repo": "priv", "pr": 150,
              "pinned_head": head, **span}
    fixtures._append(batch_state, emit_mod.settlement_event(worker, now=at, repos=REPOS), at)
    run = fixtures._run(9600, 1, head, "cancelled")[0]
    cancelled = emit_mod.ci_result_event(repo="priv", visibility="private", pr=150, pr_head_sha=head, runs=[run],
                                         tested_sha=None, jobs=None, jobs_attempt=None,
                                         owners=[{"pr": 150, "head_sha": head, "repo": "priv", **span}],
                                         now=at, repos=REPOS)
    assert (cancelled["ci_binding"], cancelled["conclusion"]) == ("ambiguous", "cancelled")
    fixtures._append(batch_state, cancelled, at)
    read = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    result = query.trace(read, "worker-cancel")["result"]
    assert (result["stages"]["ci"], result["failed_stage"]) == ("unknown", None)
    assert [entry.get("conclusion") for entry in result["timeline"] if entry.get("run_id") == 9600] == ["cancelled"]
    errors = query.errors(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), hours=1)["result"]
    assert [entry for entry in errors["failures"] if entry.get("run_id") == 9600] == []
    assert "ci:cancelled" not in errors["failures_by_code"]


# --- Stage spans inside a delivered run (#1752; fixtures named in its design approval) ----------------------------

_T0 = NOW - timedelta(hours=3)
_HEAD_A, _HEAD_B = "a" * 40, "b" * 40


def _at(minutes: float) -> str:
    return (_T0 + timedelta(minutes=minutes)).isoformat(timespec="microseconds")


def _gh(minutes: float) -> str:
    return (_T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _put(state: Path, event: dict) -> None:
    assert emit_mod.append_event(state, event, now=NOW, disk=fixtures._ample_disk) == "written"


def _author(state: Path, *, nonce: str = "run-1", start: float = 0, end: float = 100, prs=(7,),
            task_id: str = "author", repo: str = "priv", **record_fields) -> None:
    _put(state, emit_mod.settlement_event({
        "task_id": task_id, "run_nonce": nonce, "status": "done", "repo": repo, "mode": "workspace-write",
        "running_at": _at(start), "provider_exited_at": _at(end),
        **({"delivery_prs": [f"example-org/{repo}#{pr}" for pr in prs]} if prs else {}),
        **record_fields}, now=_T0 + timedelta(minutes=end), repos=REPOS))


def _review(state: Path, task_id: str, *, start: float, end: float, head: str = _HEAD_A, pr: int = 7,
            parent: str | None = None, parent_nonce: str | None = None, verdict: str | None = "APPROVED",
            repo: str = "priv") -> None:
    record = {"task_id": task_id, "run_nonce": f"{task_id}-n", "status": "done", "repo": repo, "mode": "read-only",
              "pr": pr, "pinned_head": head, "requested_at": _at(start), "finished_at": _at(end),
              "parent_task_id": parent, "parent_run_nonce": parent_nonce}
    _put(state, emit_mod.settlement_event(record, now=_T0 + timedelta(minutes=end), repos=REPOS))
    if verdict:
        _put(state, emit_mod.review_round_event(record, pr=pr, reviewed_sha=head, review_round=1, verdict=verdict,
                                                now=_T0 + timedelta(minutes=end), repos=REPOS))


def _landing(state: Path, *, pr: int = 7, head: str = _HEAD_A, stays=((80, 90),), attempts=((_HEAD_A, 1, 1, 20, 30),),
             timeline: list | None = None, repo: str = "priv") -> None:
    edges = timeline if timeline is not None else [
        item for entered, left in stays for item in (
            {"event": "added_to_merge_queue", "created_at": _gh(entered)},
            *([{"event": "removed_from_merge_queue", "created_at": _gh(left)}] if left is not None else []))]
    runs = [{"id": run_id, "run_attempt": attempt, "head_sha": sha, "run_started_at": _gh(start),
             "updated_at": _gh(end) if end is not None else _gh(start), "status": "completed" if end is not None
             else "in_progress"} for sha, run_id, attempt, start, end in attempts]
    _put(state, emit_mod.pr_landed_event(repo=repo, visibility="public" if repo == "pub" else "private", pr=pr,
                                         head_sha=head,
                                         merged_at=_gh(95), timeline=edges, attempts=runs, now=NOW))


def _runs(state: Path, task_id: str = "author") -> list[dict]:
    read = query.open_read(state, query.TRUSTED_CALLER, repos=REPOS)
    return [run for run in query.trace(read, task_id)["result"]["runs"] if run["split_state"] != "legacy"]


@pytest.fixture
def spans_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    (tmp_path / "batch_state").mkdir()
    return tmp_path / "batch_state"


def test_overlapping_review_and_ci_are_never_double_counted(spans_state: Path) -> None:
    """Defect class: overlap double-counting. Review 10-40 and CI 20-30 overlap: CI under review counts once (as
    review), the four clipped totals reconcile to the execution, and slowest_stage reads the clipped totals."""
    _author(spans_state)
    _review(spans_state, "rev-1", start=10, end=40)
    _landing(spans_state, attempts=((_HEAD_A, 1, 1, 20, 50),))
    (run,) = _runs(spans_state)
    assert run["split_state"] == "complete"
    assert run["stage_seconds"] == {"queue": 600.0, "review": 1800.0, "ci": 600.0, "authoring_other": 3000.0}
    assert sum(run["stage_seconds"].values()) == run["execution_s"] == 6000.0
    assert run["reconciliation_delta_s"] == 0.0
    raw = {span["stage"]: span["seconds"] for span in run["spans"]}
    assert raw["ci"] == 1800.0  # the raw span keeps its full length; only the additive split is clipped
    assert run["slowest_stage"] == "authoring_other"


def test_slowest_stage_uses_clipped_not_raw_totals(spans_state: Path) -> None:
    """Defect class: mixing raw and clipped totals. CI's raw span (50 min) is the longest, but 40 of its minutes
    fall under review, so its clipped total is the smaller one and review is the slowest stage."""
    _author(spans_state, end=60)
    _review(spans_state, "rev-1", start=0, end=40)
    _landing(spans_state, stays=(), attempts=((_HEAD_A, 1, 1, 0, 50),))
    (run,) = _runs(spans_state)
    assert run["stage_seconds"]["ci"] == 600.0 and run["stage_seconds"]["review"] == 2400.0
    assert run["slowest_stage"] == "review"


@pytest.mark.parametrize(("repo", "parent_nonce"), [("priv", None), ("pub", "run-1")])
def test_review_child_without_nonce_of_multi_run_task_is_unattributed(spans_state: Path, repo: str,
                                                                      parent_nonce: str | None) -> None:
    """Defect class: cross-nonce join guessing the run (approval condition 2). The author task ran twice; its review
    child names the task but not the run (private), or its public settlement carries no parent ids at all (the
    scope rule nulls them even when the record names run-1), so neither run (never the newer one) gets a review
    total."""
    _author(spans_state, nonce="run-1", start=0, end=50, repo=repo)
    _author(spans_state, nonce="run-2", start=60, end=100, repo=repo)
    _review(spans_state, "rev-1", start=65, end=70, parent="author", parent_nonce=parent_nonce, repo=repo)
    _landing(spans_state, attempts=((_HEAD_A, 1, 1, 61, 62),), repo=repo)
    runs = {run["run_nonce"]: run for run in _runs(spans_state)}
    assert runs["run-2"]["stage_seconds"]["review"] is None
    assert runs["run-2"]["unknown_reasons"]["review"] == "review_run_unattributed"
    assert runs["run-2"]["slowest_stage"] is None and runs["run-2"]["stage_seconds"]["authoring_other"] is None


def test_review_child_of_the_other_run_is_not_joined(spans_state: Path) -> None:
    """Defect class: cross-nonce joins. A review dispatched by run-1 (its parent nonce) never counts in run-2."""
    _author(spans_state, nonce="run-1", start=0, end=50)
    _author(spans_state, nonce="run-2", start=60, end=100)
    _review(spans_state, "rev-1", start=65, end=70, parent="author", parent_nonce="run-1")
    _landing(spans_state, attempts=((_HEAD_A, 1, 1, 61, 62),))
    runs = {run["run_nonce"]: run for run in _runs(spans_state)}
    assert [span for span in runs["run-2"]["spans"] if span["stage"] == "review"] == []
    assert runs["run-2"]["stage_seconds"]["review"] == 0.0


def test_another_prs_ci_and_review_on_the_same_head_never_join(spans_state: Path) -> None:
    """Defect class: cross-PR head reuse. PR 8 shares head A with the delivered PR 7; its review and CI stay out."""
    _author(spans_state)
    _review(spans_state, "rev-other", start=10, end=40, pr=8)
    _landing(spans_state, stays=(), attempts=((_HEAD_A, 1, 1, 5, 6),))
    _landing(spans_state, pr=8, stays=((10, 90),), attempts=((_HEAD_A, 2, 1, 10, 90),))
    (run,) = _runs(spans_state)
    assert run["stage_seconds"] == {"queue": 0.0, "review": 0.0, "ci": 60.0, "authoring_other": 5940.0}


def test_superseded_head_without_ci_is_null_not_zero(spans_state: Path) -> None:
    """Defect class: a head superseded before any CI record. Head A was reviewed, only head B has a CI attempt:
    CI (and everything after it in the split) is unknown, never zero."""
    _author(spans_state)
    _review(spans_state, "rev-1", start=10, end=20, head=_HEAD_A)
    _landing(spans_state, head=_HEAD_B, attempts=((_HEAD_B, 1, 1, 50, 60),))
    (run,) = _runs(spans_state)
    assert run["split_state"] == "incomplete"
    assert run["stage_seconds"]["ci"] is None and run["stage_seconds"]["authoring_other"] is None
    assert run["unknown_reasons"]["ci"] == "head_ci_missing"
    assert run["stage_seconds"]["review"] == 600.0  # stages before CI in the split stay known


@pytest.mark.parametrize("missing", ["queue_exit", "ci_end", "landing"])
def test_missing_endpoint_leaves_the_stage_unknown(spans_state: Path, missing: str) -> None:
    """Defect class: missing endpoints read as zero. An open queue stay, a CI attempt still running, or no landing
    record at all leaves that stage and the remainder null."""
    _author(spans_state)
    if missing == "queue_exit":
        _landing(spans_state, stays=((80, None),))
    elif missing == "ci_end":
        _landing(spans_state, attempts=((_HEAD_A, 1, 1, 20, None),))
    (run,) = _runs(spans_state)
    stage = "ci" if missing == "ci_end" else "queue"
    assert run["stage_seconds"][stage] is None and run["stage_seconds"]["authoring_other"] is None
    assert run["slowest_stage"] is None and run["reconciliation_delta_s"] is None


def test_stage_aggregate_counts_each_delivered_task_once(spans_state: Path) -> None:
    """Defect class: a denominator of runs instead of tasks (approval condition 3), and a hard-coded window
    (condition 4): two delivering runs of one task are one task, and the window comes from QuerySettings."""
    _author(spans_state, nonce="run-1", start=0, end=40, prs=(7,))
    _author(spans_state, nonce="run-2", start=50, end=100, prs=(7,))
    _landing(spans_state, stays=(), attempts=((_HEAD_A, 1, 1, 20, 30),))
    read = query.open_read(spans_state, query.TRUSTED_CALLER, repos=REPOS)
    result = query.stage_aggregate(read, settings=query.QuerySettings(stage_window_hours=4))["result"]
    assert result["delivered_tasks"] == 1 and result["complete_splits"] == 1
    assert result["tasks"][0]["runs"] == 2
    assert result["stages"]["ci"] == {"known": 1, "unknown": 0, "p50_s": 600.0, "p95_s": 600.0}
    assert result["denominator_complete"] is True
    read = query.open_read(spans_state, query.TRUSTED_CALLER, repos=REPOS)
    narrow = query.stage_aggregate(read, settings=query.QuerySettings(stage_window_hours=1))["result"]
    assert narrow["delivered_tasks"] == 0


def test_late_landing_joins_the_opener_without_crediting_a_reused_branch(spans_state: Path) -> None:
    """Defect class: terminal opener and successor landing fail to join, or a later run inherits the opener's PR."""
    _author(spans_state, end=45, prs=(), opened_prs=["example-org/priv#7"])
    _author(spans_state, nonce="run-2", start=45, end=50, prs=(), pr=7, opened_prs=[])
    _author(spans_state, task_id="successor", start=50, end=100, prs=(7,))
    _review(spans_state, "successor-review", start=55, end=60, parent="successor", parent_nonce="run-1")
    _landing(spans_state, stays=((80, 90),), attempts=((_HEAD_A, 1, 1, 20, 30),))
    _landing(spans_state, pr=8)
    opener, reuse = _runs(spans_state)
    assert opener["delivery_prs"] == [7] and opener["split_state"] == "complete"
    assert opener["stage_seconds"] == {"queue": 0.0, "review": 0.0, "ci": 600.0, "authoring_other": 2100.0}
    assert reuse["split_state"] == "no_delivery"
    (successor,) = _runs(spans_state, "successor")
    assert successor["stage_seconds"] == {"queue": 600.0, "review": 300.0, "ci": 0.0, "authoring_other": 2100.0}
    result = query.stage_aggregate(query.open_read(spans_state, query.TRUSTED_CALLER, repos=REPOS),
                                   since=_at(60))["result"]
    assert result["delivered_tasks"] == result["complete_splits"] == 2
    assert result["landed_prs"] == 2
    assert result["denominator_complete"] is True
    assert result["unmatched_landings"] == [{"repo": "priv", "number": 8, "merged_at": "2026-11-28T10:35:00+00:00"}]


def test_public_review_joins_the_exact_author_run_without_parent_nonce(
        spans_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a public review with a redacted nonce ambiguously joins two runs sharing a PR."""
    from lu_machinery.dispatcher import cli, ownership, store

    first, second = emit_mod.mint_trace(), emit_mod.mint_trace()
    _author(spans_state, nonce="run-1", start=0, end=50, repo="pub", **first)
    _author(spans_state, nonce="run-2", start=60, end=100, repo="pub", **second)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "author")
    monkeypatch.setenv(emit_mod.TRACEPARENT_ENV, emit_mod.traceparent(second))
    parent = {"task_id": "author", "status": "running", "run_nonce": "run-2", "repo": "pub",
              "mode": "workspace-write", **second}
    monkeypatch.setattr(store, "read", lambda *_a, **_kw: parent)
    child_trace = emit_mod.mint_trace()
    emit_mod.join_inbound_trace(child_trace, {emit_mod.TRACEPARENT_ENV: emit_mod.traceparent(second)})
    linkage = cli._parent_linkage("review")
    record = {"task_id": "review", "run_nonce": "review-n", "status": "done", "repo": "pub", "mode": "read-only",
              "pr": 7, "pinned_head": _HEAD_A, "requested_at": _at(65), "finished_at": _at(70),
              **child_trace, **linkage}
    event = emit_mod.settlement_event(record, now=_T0 + timedelta(minutes=70), repos=REPOS)
    assert event["parent_task_id"] is None and event["parent_run_nonce"] is None
    assert event["trace_id"] is None and event["review_author_span_id"] == second["span_id"]
    parent["data_class"] = "private-code"
    private_link = {**record, **cli._parent_linkage("review")}
    assert emit_mod.settlement_event(private_link, repos=REPOS)["review_author_span_id"] is None
    parent.pop("data_class")
    monkeypatch.setenv(emit_mod.TRACEPARENT_ENV, emit_mod.traceparent(first))
    stale_link = {**record, "review_author_span": None, **cli._parent_linkage("review")}
    assert emit_mod.settlement_event(stale_link, repos=REPOS)["review_author_span_id"] is None
    _put(spans_state, event)
    _put(spans_state, emit_mod.review_round_event(record, pr=7, reviewed_sha=_HEAD_A, review_round=1,
                                                verdict="APPROVED", now=_T0 + timedelta(minutes=70), repos=REPOS))
    _landing(spans_state, repo="pub")
    first_run, second_run = query.trace(_public(spans_state), "author")["result"]["runs"]
    assert first_run["stage_seconds"]["review"] == 0.0
    assert not [span for span in first_run["spans"] if span["stage"] == "review"]
    assert second_run["stage_seconds"]["review"] == 300.0
    assert [span["round_or_attempt"] for span in second_run["spans"] if span["stage"] == "review"] == [1]


def test_before_hold_refusal_keeps_request_time_and_untimed_review_stays_unknown(
        spans_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a pre-hold review refusal discards its request timestamp, leaving the span unknown."""
    from lu_machinery.dispatcher import store
    from lu_machinery.dispatcher.types import StartRefusal

    (spans_state / "tasks").mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(spans_state / "tasks"))
    monkeypatch.setattr(emit_mod, "disk_space", fixtures._ample_disk)
    monkeypatch.setattr(store, "now", lambda: _at(20))
    _author(spans_state, repo="pub")
    _landing(spans_state, repo="pub")
    metadata = {"repo": "pub", "mode": "read-only", "pr": 7, "pinned_head": _HEAD_A}
    store.record_admission_refusal("timed", "claude", metadata, StartRefusal.REVIEW_SETUP,
                                   trace={"requested_at": _at(10)})
    (run,) = _runs(spans_state)
    assert run["stage_seconds"]["review"] == 600.0 and run["split_state"] == "complete"
    assert [(span["start"], span["end"]) for span in run["spans"] if span["stage"] == "review"] == [
        (query._iso(query._parse_ts(_at(10))), query._iso(query._parse_ts(_at(20)))),
    ]
    store.record_admission_refusal("untimed", "claude", metadata, StartRefusal.REVIEW_SETUP)
    (run,) = _runs(spans_state)
    assert run["stage_seconds"]["review"] is None and run["unknown_reasons"]["review"] == "endpoint_missing"
    assert [span["seconds"] for span in run["spans"] if span["stage"] == "review"] == [600.0, None]


_TASK = "corr-task-1"
_TRACE = {"trace_id": "c1" * 16, "span_id": "d1" * 8}
_NONCE = "c0ffee" * 5 + "c0"  # the dispatcher mints 32 hex digits


def _correlated_task(batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Every record type one dispatched task produces, written by its real producer into ``batch_state``."""
    from lu_machinery.agent_runtime import primary_tree_watch, usage
    from lu_machinery.api import model_stats_rows as rows
    from lu_machinery.dispatcher import store, write_boundary
    from lu_machinery.research import consumption

    monkeypatch.setattr(emit_mod, "disk_space", fixtures._ample_disk)
    head = fixtures.SHA["fix"]
    record = {"task_id": _TASK, "run_nonce": _NONCE, "repo": "pub", "pr": 171, "pinned_head": head,
              "agent": "claude", "mode": "read-only", "status": "done", "started_at": _at(0), "finished_at": _at(5),
              "duration_s": 300.0, "ticket": fixtures.TICKET, **_TRACE}
    fixtures._settle(batch_state, NOW, **record)
    fixtures._append(batch_state, emit_mod.review_round_event(
        record, pr=171, reviewed_sha=head, review_round=1, verdict="APPROVED", now=NOW, repos=REPOS), NOW)
    ci = emit_mod.ci_result_event(
        repo="pub", visibility="public", pr=171, pr_head_sha=head, runs=[fixtures._run(5171, 1, head, "success")[0]],
        tested_sha=fixtures.SHA["tested"], jobs=fixtures._run(5171, 1, head, "success")[1], jobs_attempt=1,
        owners=[{**record, "head_sha": head}], now=NOW, repos=REPOS, run_names_pr=True)
    fixtures._append(batch_state, ci, NOW)

    monkeypatch.delenv("LU_TELEMETRY_DISABLED", raising=False)
    monkeypatch.setenv("LU_TELEMETRY_EVENTS_DIR", str(batch_state / "telemetry" / "events"))
    consumption.emit_consumption(task_id=_TASK, research_id="research-1", status=200)
    primary_tree_watch.PrimaryTreeWatch(
        main_root=tmp_path, baseline=set(), agent_name="claude", mode="workspace-write", task_id=_TASK,
        worktree=tmp_path, interval_s=1.0, event_sink=None,
        state_dir=batch_state / "telemetry" / "primary-integrity")._record(["tracked.py"])

    task_path = batch_state / "tasks" / f"{_TASK}.json"
    rows.append_row(batch_state, rows.summary_row(task_path, record))
    rows.record_publications(batch_state, [rows.publication(
        task_id=_TASK, repository="example-org/pub", pr=171, head=head, verdict="APPROVED", published_at=_at(6))])
    rows.record_verdict_receipts(batch_state, [rows.verdict_receipt(
        task_id=_TASK, repository="example-org/pub", pr=171, head=head, verdict="APPROVED", published_at=_at(6),
        second_review=True)])
    rows.record_finding_outcomes(batch_state, [rows.finding_outcome(
        kind="contest", task_id=_TASK, repository="example-org/pub", pr=171, finding_id="F1", head=head,
        started_at=_at(0), contested_by="corr-task-2", recorded_at=_at(7))])
    (batch_state / "api_usage").mkdir()
    monkeypatch.setattr(usage, "_usage_dir", lambda: batch_state / "api_usage")
    usage.write_record({"ts": _at(5), "agent": "claude", "entrypoint": "dispatch", "model": "claude-opus-5-5",
                        "outcome": "success", "task_id": _TASK})

    stdout, stderr = store.name_stream_logs({}, task_path)
    stdout.parent.mkdir(parents=True)
    stdout.write_text("provider output\n", encoding="utf-8")
    stderr.write_text("", encoding="utf-8")
    write_boundary.sources_capture_path(batch_state / "tasks", _TASK, _NONCE).write_text("{}\n", encoding="utf-8")
    return ci


def test_every_record_type_carries_task_id(batch_state: Path, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a record a dispatched task produces is written without the task identifier, so one query
    cannot return the task's events, metrics, logs and traces together."""
    state = tmp_path / "correlated" / "batch_state"
    state.mkdir(parents=True)
    ci = _correlated_task(state, tmp_path, monkeypatch)
    pr_records = {emit_mod.CI_EVENT, emit_mod.MERGE_GROUP_EVENT, emit_mod.LANDING_EVENT}  # PR records: keeper, closeout
    task_records = {kind for kind, (required, _) in emit_mod._SCHEMAS.items() if "task_id" in required}
    assert task_records | pr_records == emit_mod.EVENT_TYPES and not task_records & pr_records
    written = [path for path in state.rglob("*") if path.is_file() and path.suffix in {".jsonl", ".log"}]
    assert {path.parent.name for path in written} == {
        "public", "events", "primary-integrity", "model-stats", "api_usage", "logs"}
    for path in written:
        if path.parent.name == "logs":
            assert path.name.startswith(f"{_TASK}."), path.name  # a log carries the task id in its name
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            if record.get("event_type") not in pr_records:
                assert record.get("task_id") == _TASK, (path.name, line[:120])

    result = query.trace(query.open_read(state, query.TRUSTED_CALLER, repos=REPOS), _TASK)["result"]
    records = result["records"]
    assert list(records) == list(query.RECORD_KINDS)
    for kind, found in records.items():
        assert found["state"] == "present", kind
        assert {name: source["state"] for name, source in found["sources"].items()} == dict.fromkeys(
            found["sources"], "present"), kind
    configured = {(kind, name) for kind, name, *_ in query.DEFAULT_SETTINGS.task_ledgers}
    assert configured <= {(kind, name) for kind in records for name in records[kind]["sources"]}
    events = records["events"]["sources"]["telemetry_v2"]
    # The keeper's ci.result is a PR record joined to its owner's span, so it is linked, never counted as own.
    assert events["by_type"] == {emit_mod.REVIEW_EVENT: 1, emit_mod.SETTLEMENT_EVENT: 1}
    assert events["linked"] >= 1 and ci["span_id"] == _TRACE["span_id"]
    assert records["metrics"]["sources"]["model_stats"]["latest"]["duration_s"] == 300.0
    assert set(records["logs"]["sources"]) == {"stdout", "stderr", f"sources.{_NONCE}"}
    assert records["traces"]["sources"]["trace_context"]["trace_ids"] == [_TRACE["trace_id"]]


def test_query_reports_missing_record_types(batch_state: Path, tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: missing data shown as empty: a record type the task has none of, cannot be read, or the caller
    may not see comes back as an empty list or zero count instead of a typed missing, unknown or withheld state."""
    fix = "heldout-fix-1"
    trusted = query.trace(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), fix)["result"]["records"]
    assert {kind: found["state"] for kind, found in trusted.items()} == {
        "events": "present", "metrics": "missing", "logs": "missing", "traces": "present"}
    assert trusted["metrics"]["sources"]["model_stats"] == {"state": "missing", "reason": "no_store"}
    assert trusted["logs"]["sources"] == {"logs": {"state": "missing", "reason": "no_store"}}
    untraced = query.trace(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS),
                           "heldout-deploy-before-0")["result"]["records"]["traces"]
    assert untraced == {"state": "missing", "sources": {
        "trace_context": {"state": "missing", "reason": "no_trace_context_recorded"}}}

    child = {"task_id": "corr-child-review", "run_nonce": "cr1", "repo": "priv", "parent_task_id": "corr-running"}
    fixtures._append(batch_state, emit_mod.review_round_event(
        child, pr=103, reviewed_sha=fixtures.SHA["test"], review_round=1, verdict="APPROVED", now=NOW, repos=REPOS), NOW)
    running = query.trace(query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS), "corr-running")["result"]
    assert running["records"]["events"]["sources"]["telemetry_v2"] == {
        "state": "missing", "reason": "no_record_of_the_task", "linked": 3}  # its child's review and the PR's CI

    public = query.trace(_public(batch_state), fix)["result"]["records"]
    assert public["metrics"]["state"] == public["logs"]["state"] == "withheld"
    assert {source["reason"] for kind in ("metrics", "logs") for source in public[kind]["sources"].values()} == {
        "trusted_scope_only"}

    _correlated_task(batch_state, tmp_path, monkeypatch)
    (batch_state / "tasks" / "logs" / f"{_TASK}.stderr.log").unlink()
    with (batch_state / "model-stats" / "publications.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(f'{{"task_id": "{_TASK}", truncated\n')
    usage_dir = batch_state / "api_usage"
    usage_dir.rename(batch_state / "api_usage_real")
    usage_dir.symlink_to(batch_state / "api_usage_real")
    small = query.QuerySettings(ledger_max_bytes=64)
    read = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    records = query.trace(read, _TASK)["result"]["records"]
    assert records["logs"]["sources"]["stderr"] == {"state": "missing", "reason": "no_record_of_the_task"}
    assert records["metrics"]["sources"]["review_publications"]["state"] == "present"
    assert records["metrics"]["sources"]["api_usage"] == {"state": "unknown", "reason": "store_unreadable"}
    oversize = query.trace(read, _TASK, settings=small)["result"]["records"]["metrics"]
    assert oversize["state"] == "unknown"
    assert oversize["sources"]["model_stats"] == {"state": "unknown", "reason": "store_oversize"}
    (batch_state / "model-stats" / "verdict-receipts.jsonl").write_text(
        f'{{"task_id": "{_TASK}", broken\n', encoding="utf-8")
    receipts = query.trace(read, _TASK)["result"]["records"]["metrics"]["sources"]["verdict_receipts"]
    assert receipts == {"state": "unknown", "reason": "unparsed_lines_name_the_task"}
    with (batch_state / "model-stats" / "rows.jsonl").open("a", encoding="utf-8") as stream:
        stream.write('{"task_id": "heldout-capacity-1", "status": "never_started"}\n')
    asked = query.trace(read, "heldout-capacity-asked-1")["result"]["records"]["metrics"]["sources"]["model_stats"]
    assert asked["state"] == "present"  # a refusal looked up by its requested ID: its row is under its own ID
    for answer in (trusted, public, records, oversize):
        for found in answer.values() if "state" not in answer else (answer,):
            assert found["state"] in {"present", "missing", "unknown", "withheld"} and found["sources"]


def test_errors_skip_success_timing_details_without_losing_run_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Building a timeline for every success multiplies the cost of each error window."""
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    at = NOW - timedelta(minutes=5)
    for task, status, reason in (("completed", "done", None), ("bad-marker", "done", "invalid"),
                                 ("broken", "failed", None)):
        fixtures._settle(tmp_path, at, task_id=task, run_nonce="a" * 32, repo="pub", status=status,
                         never_started_reason=reason, requested_at=(at - timedelta(seconds=3)).isoformat(),
                         admitted_at=at.isoformat())

    timed = []
    run_stages = query._run_stages

    def track(event):
        timed.append(event["task_id"])
        return run_stages(event)

    monkeypatch.setattr(query, "_run_stages", track)
    result = query.errors(_public(tmp_path), hours=1)["result"]
    assert result["accounting"]["normal_or_delivered_events"] == 2
    # A rejected admission marker still puts the event in admission, even on a done record.
    assert result["work_health"]["missing_traces"] == {"missing": 2, "total_started_runs": 2}
    assert result["failures"][0]["run_stages_s"]["admission"] == 3
    assert timed == ["broken"]


def test_errors_accounting_separates_work_failures_refused_recovered_cancelled_and_reporting_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: refused starts, intentionally cancelled runs/CI, recovered attempts, or unknown outcomes
    inflate the failed-work count, duplicate rows per event, or leave events unaccounted."""
    bs = tmp_path / "batch_state"
    bs.mkdir()
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(query, "_now", lambda: NOW)
    t0 = NOW - timedelta(hours=3)

    # 1. Active failed run (2 failed attempts of same logical task -> 1 work item, 2 failed_work events).
    for idx, mins in enumerate((10, 20), start=1):
        fixtures._settle(
            bs, t0 + timedelta(minutes=mins),
            task_id="work-failed-1", run_nonce=f"f{idx}" * 16, repo="pub",
            status="no_deliverable", no_deliverable_reason="no_commits_or_unknown",
            finished_at=(t0 + timedelta(minutes=mins)).isoformat(),
        )
    # 2. Failed run that later succeeded -> recovered.
    fixtures._settle(
        bs, t0 + timedelta(minutes=15),
        task_id="work-recovered-1", run_nonce="r1" * 16, repo="pub", status="failed",
        finished_at=(t0 + timedelta(minutes=15)).isoformat(),
    )
    fixtures._settle(
        bs, t0 + timedelta(minutes=25),
        task_id="work-recovered-1", run_nonce="r2" * 16, repo="pub", status="done",
        trace_id="1" * 32, span_id="2" * 16,
        finished_at=(t0 + timedelta(minutes=25)).isoformat(),
    )
    # 3. Failed -> succeeded -> failed again: latest state is still failed (must NOT mark recovered!).
    fixtures._settle(
        bs, t0 + timedelta(minutes=30),
        task_id="work-relapsed", run_nonce="p1" * 16, repo="pub", status="failed",
        finished_at=(t0 + timedelta(minutes=30)).isoformat(),
    )
    fixtures._settle(
        bs, t0 + timedelta(minutes=35),
        task_id="work-relapsed", run_nonce="p2" * 16, repo="pub", status="done",
        finished_at=(t0 + timedelta(minutes=35)).isoformat(),
    )
    fixtures._settle(
        bs, t0 + timedelta(minutes=40),
        task_id="work-relapsed", run_nonce="p3" * 16, repo="pub", status="timeout",
        timeout_code="stdout_silence_timeout",
        finished_at=(t0 + timedelta(minutes=40)).isoformat(),
    )
    # 4. Exact-bound CI failure that later passed on the exact same (repo, pr, head) -> recovered.
    head_rec = "a" * 40
    fixtures._ci(bs, t0 + timedelta(minutes=45), repo="pub", pr=201, head=head_rec, run_id=2011, attempt=1, conclusion="failure")
    fixtures._ci(bs, t0 + timedelta(minutes=50), repo="pub", pr=201, head=head_rec, run_id=2012, attempt=1, conclusion="success")
    # 5. Refused starts: 3 tries for a task that started later + 2 tries for a task that never started.
    for idx in range(3):
        fixtures._settle(
            bs, t0 + timedelta(minutes=55 + idx),
            task_id=f"ref-hex-a-{idx}", requested_task_id="work-refused-started",
            run_nonce=f"a{idx}" * 16, repo="pub", status="failed", never_started_reason="admission_capacity",
            finished_at=(t0 + timedelta(minutes=55 + idx)).isoformat(),
        )
    fixtures._settle(
        bs, t0 + timedelta(minutes=60),
        task_id="work-refused-started", run_nonce="a9" * 16, repo="pub", status="done",
        trace_id="3" * 32, span_id="4" * 16,
        finished_at=(t0 + timedelta(minutes=60)).isoformat(),
    )
    for idx in range(2):
        fixtures._settle(
            bs, t0 + timedelta(minutes=65 + idx),
            task_id=f"ref-hex-b-{idx}", requested_task_id="work-refused-stuck",
            run_nonce=f"b{idx}" * 16, repo="pub", status="failed", never_started_reason="route_eligibility",
            finished_at=(t0 + timedelta(minutes=65 + idx)).isoformat(),
        )
    # 6. Cancelled on purpose (1 run + 1 CI + 1 merge_group -> never counted as failed work).
    fixtures._settle(
        bs, t0 + timedelta(minutes=70),
        task_id="work-cancelled-run", run_nonce="c1" * 16, repo="pub", status="cancelled",
        finished_at=(t0 + timedelta(minutes=70)).isoformat(),
    )
    fixtures._ci(bs, t0 + timedelta(minutes=72), repo="pub", pr=202, head="b" * 40, run_id=2021, attempt=1, conclusion="cancelled")
    mg_run, mg_jobs = fixtures._run(9550, 1, "d" * 40, "cancelled")
    fixtures._append(
        bs,
        emit_mod.merge_group_event(
            repo="pub", visibility="public", run=mg_run, jobs=mg_jobs, jobs_attempt=1,
            receipt=None, now=t0 + timedelta(minutes=73), repos=REPOS,
        ),
        t0 + timedelta(minutes=73),
    )
    # 7. Reporting faults: 1 unknown settlement cause + 1 unbound CI attempt.
    fixtures._settle(
        bs, t0 + timedelta(minutes=75),
        task_id="work-unknown-cause", run_nonce="u1" * 16, repo="pub", status="no_deliverable",
        finished_at=(t0 + timedelta(minutes=75)).isoformat(),
    )
    fixtures._ci(bs, t0 + timedelta(minutes=80), repo="pub", pr=203, head="c" * 40, run_id=None, conclusion="failure")

    read = query.open_read(bs, query.TRUSTED_CALLER, repos=REPOS)
    res = query.errors(read, hours=24)["result"]
    acc = res["accounting"]
    wh = res["work_health"]

    assert acc["unaccounted"] == 0
    assert acc["non_ok_accounted"] == acc["non_ok_events_total"]
    assert acc["normal_or_delivered_events"] + acc["non_ok_accounted"] == acc["events_total"]
    assert acc["by_bucket"] == {
        "failed_work": 3,       # 2 attempts of work-failed-1 + final attempt of work-relapsed
        "recovered": 3,         # work-recovered-1 + first attempt of work-relapsed + CI 2011
        "refused": 5,           # 3 + 2 admission refusals
        "cancelled": 3,         # 1 cancelled run + 1 cancelled CI + 1 cancelled merge_group
        "reporting_faults": 2,  # 1 unknown settlement + 1 unbound CI
    }
    assert sum(acc["by_bucket"].values()) == acc["non_ok_events_total"] == 16

    # Deduplicated work items: 2 active failed work items (work-failed-1 with 2 attempts, work-relapsed with 2 failed attempts).
    assert wh["failed_work_total"] == 2
    failed_by_task = {row["drill"]["task_id"]: row for row in wh["failed_work"]}
    assert set(failed_by_task) == {"work-failed-1", "work-relapsed"}
    assert failed_by_task["work-failed-1"]["attempts"] == 2
    assert failed_by_task["work-relapsed"]["attempts"] == 2

    # Recovered work: work-recovered-1 + CI on PR 201 (work-relapsed is NOT in recovered_work).
    assert wh["recovered_work_total"] == 2
    assert {row["recovery_kind"] for row in wh["recovered_work"]} == {"later_attempt_succeeded", "later_ci_passed_same_head"}

    # Refused starts: 2 logical tasks (5 tries total, 1 started later).
    assert wh["refused_tasks_total"] == 2
    assert wh["refused_tries_total"] == 5
    assert wh["refused_started_later_total"] == 1
    ref_by_id = {row["logical_task_id"]: row for row in wh["refused_starts"]}
    assert ref_by_id["work-refused-started"]["tries"] == 3 and ref_by_id["work-refused-started"]["started_later"] is True
    assert ref_by_id["work-refused-stuck"]["tries"] == 2 and ref_by_id["work-refused-stuck"]["started_later"] is False

    # Cancelled & unknown outcomes & missing traces stay separate.
    assert wh["cancelled_work_total"] == 3
    assert wh["unknown_outcomes_total"] == 2
    assert wh["missing_traces"]["total_started_runs"] == 10
    assert wh["missing_traces"]["missing"] == 8  # only 2 of the 10 started runs carried trace_id


def test_errors_host_filter_preserves_cross_host_recovery_and_later_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: filtering by host_id hides recoveries or later starts recorded on another host."""
    bs = tmp_path / "batch_state"
    bs.mkdir(parents=True)
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(query, "_now", lambda: NOW)
    t0 = NOW - timedelta(hours=2)

    def _emit_host(at: datetime, host: str, **rec: object) -> None:
        ev = emit_mod.settlement_event(rec, now=at, repos=REPOS)
        ev["host_id"] = host
        fixtures._append(bs, ev, at)

    _emit_host(t0, "host-a", task_id="moved-work", run_nonce="m1" * 16, repo="pub", status="failed", finished_at=t0.isoformat())
    _emit_host(t0 + timedelta(minutes=10), "host-b", task_id="moved-work", run_nonce="m2" * 16, repo="pub", status="done", finished_at=(t0 + timedelta(minutes=10)).isoformat())
    _emit_host(t0 + timedelta(minutes=20), "host-a", task_id="ref-hex-host", requested_task_id="moved-refusal", run_nonce="m3" * 16, repo="pub", status="failed", never_started_reason="admission_capacity", finished_at=(t0 + timedelta(minutes=20)).isoformat())
    _emit_host(t0 + timedelta(minutes=25), "host-b", task_id="moved-refusal", run_nonce="m4" * 16, repo="pub", status="done", finished_at=(t0 + timedelta(minutes=25)).isoformat())

    read = query.open_read(bs, query.TRUSTED_CALLER, repos=REPOS, host_id="host-a")
    wh = query.errors(read, hours=24)["result"]["work_health"]
    assert wh["failed_work_total"] == 0
    assert wh["recovered_work_total"] == 1 and wh["recovered_work"][0]["drill"]["task_id"] == "moved-work"
    assert wh["refused_tasks_total"] == 1 and wh["refused_starts"][0]["started_later"] is True


def test_stage_aggregate_does_not_double_count_overlapping_review_and_ci(spans_state: Path) -> None:
    """Defect class: concurrent CI and review spans are double-counted in stage_aggregate."""
    # Execution [0..60] min (3600s); review [10..20] (600s) overlaps CI [15..25] (600s) by 300s -> CI non-overlap = 300s.
    fixtures._append(
        spans_state,
        emit_mod.settlement_event({
            "task_id": "author-overlap", "run_nonce": "ov-1", "repo": "priv", "status": "done",
            "mode": "workspace-write", "delivery_prs": [7], "span_id": "a" * 16,
            "running_at": _at(0), "provider_exited_at": _at(60), "finished_at": _at(60),
        }, now=_T0 + timedelta(minutes=61), repos=REPOS),
        _T0 + timedelta(minutes=61),
    )
    fixtures._append(
        spans_state,
        emit_mod.settlement_event({
            "task_id": "rev-overlap", "run_nonce": "rv-1", "repo": "priv", "pr": 7, "status": "done",
            "mode": "read-only", "pinned_head": _HEAD_A, "review_author_span_id": "a" * 16,
            "requested_at": _at(10), "finished_at": _at(20),
        }, now=_T0 + timedelta(minutes=20), repos=REPOS),
        _T0 + timedelta(minutes=20),
    )
    _landing(spans_state, pr=7, stays=(), attempts=((_HEAD_A, 1, 1, 15, 25),))

    read = query.open_read(spans_state, query.TRUSTED_CALLER, repos=REPOS)
    sa = query.stage_aggregate(read, settings=query.QuerySettings(stage_window_hours=4))["result"]
    assert sa["delivered_tasks"] == 1 and sa["complete_splits"] == 1
    ov = sa["tasks"][0]
    assert ov["stage_seconds"] == {"queue": 0.0, "review": 600.0, "ci": 300.0, "authoring_other": 2700.0}
    assert sum(ov["stage_seconds"].values()) == 3600.0


def test_deferred_admission_settlement_is_never_counted_as_failed_in_errors_trace_or_deploy_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3325 AC-05): telemetry.query counts admission_class='deferred' as a failure in errors, trace, or deploy_check."""
    bs = tmp_path / "batch_state"
    bs.mkdir()
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(query, "_now", lambda: NOW)
    t0 = NOW - timedelta(hours=1)

    deferred_ev = emit_mod.settlement_event({
        "task_id": "def-rec-1", "requested_task_id": "job-deferred", "run_nonce": "d1" * 16,
        "repo": "pub", "status": "failed", "pid": None,
        "never_started_reason": "admission_capacity", "admission_class": "deferred",
        "refusal_reason": "subscription_capacity", "finished_at": t0.isoformat(),
    }, now=t0, repos=REPOS)
    refused_ev = emit_mod.settlement_event({
        "task_id": "ref-rec-1", "requested_task_id": "job-refused", "run_nonce": "r1" * 16,
        "repo": "pub", "status": "failed", "pid": None,
        "never_started_reason": "admission_capacity", "refusal_reason": "disk_pressure",
        "finished_at": (t0 + timedelta(minutes=1)).isoformat(),
    }, now=t0 + timedelta(minutes=1), repos=REPOS)
    fixtures._append(bs, deferred_ev, t0)
    fixtures._append(bs, refused_ev, t0 + timedelta(minutes=1))

    read = query.open_read(bs, query.TRUSTED_CALLER, repos=REPOS)
    err = query.errors(read, hours=24)["result"]
    assert err["deferred"] == 1
    assert err["failures_total"] == 1
    assert [f["requested_task_id"] for f in err["failures"]] == ["job-refused"]
    assert err["work_health"]["refused_tasks_total"] == 1

    tr = query.trace(read, "job-deferred")["result"]
    assert tr["failed_stage"] is None
    assert tr["stages"]["admission"] == "deferred"
    assert tr["timeline"][0]["outcome"] == "deferred"
    assert tr["timeline"][0]["admission_class"] == "deferred"

    dc = query.deploy_check(
        read, deployed_at=(t0 - timedelta(minutes=5)).isoformat(), live_revision="a" * 40,
    )["result"]
    assert dc["after"]["judged"] == 1 and dc["after"]["failed"] == 1


def test_orchestrator_handoff_is_not_counted_as_telemetry_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3494 AC-03): verified orchestrator_handoff turns count as failed work in telemetry errors and deploy_check."""
    bs = tmp_path / "batch_state"
    bs.mkdir()
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(query, "_now", lambda: NOW)
    t0 = NOW - timedelta(hours=1)

    handoff_ev = emit_mod.settlement_event({
        "task_id": "turn-lead-1", "run_nonce": "h1" * 16, "repo": "pub",
        "status": "no_deliverable",
        "no_deliverable_reason": "orchestrator_handoff: turn handed off (handoff_ref=note-1)",
        "finished_at": t0.isoformat(),
    }, now=t0, repos=REPOS)
    missing_ev = emit_mod.settlement_event({
        "task_id": "turn-lead-bad", "run_nonce": "h2" * 16, "repo": "pub",
        "status": "no_deliverable",
        "no_deliverable_reason": "orchestrator_handoff_receipt_missing",
        "finished_at": (t0 + timedelta(minutes=1)).isoformat(),
    }, now=t0 + timedelta(minutes=1), repos=REPOS)
    fixtures._append(bs, handoff_ev, t0)
    fixtures._append(bs, missing_ev, t0 + timedelta(minutes=1))

    read = query.open_read(bs, query.TRUSTED_CALLER, repos=REPOS)
    err = query.errors(read, hours=24)["result"]
    assert err["failures_by_code"] == {"run:orchestrator_handoff_receipt_missing": 1}
    assert err["work_health"]["failed_work_total"] == 1
    assert [f["task_id"] for f in err["failures"]] == ["turn-lead-bad"]

    dc = query.deploy_check(
        read, deployed_at=(t0 - timedelta(minutes=5)).isoformat(), live_revision="a" * 40,
    )["result"]
    assert dc["after"]["judged"] == 2 and dc["after"]["failed"] == 1

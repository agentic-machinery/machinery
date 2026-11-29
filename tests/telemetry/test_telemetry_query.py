"""Caller scoping of ``telemetry.query`` (TRACETEL-1128 plan Slice 4).

Binding invariants: a public caller sees confirmed-public events only, its answers are identical with and without
private data, and any identifier it may not see answers exactly like an unknown one.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import query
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


def test_unknown_is_never_reported_as_zero(batch_state: Path) -> None:
    """Defect class: an empty window, damaged counters or an unbound CI attempt read as zero or as passing."""
    empty = query.capacity(_public(batch_state), since=(NOW - timedelta(minutes=1)).isoformat())["result"]
    assert empty["state"] == "unknown" and empty["settlements"] is None and empty["constraints"] is None
    (emit_mod.events_root(batch_state) / "public" / emit_mod.COUNTERS_FILE).write_text("{", encoding="ascii")
    document = query.errors(_public(batch_state), hours=24)
    assert document["denominators"]["log_loss"] == {"public": None}
    assert document["denominators"]["log_complete"] is False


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
    assert green["stages"] == {"run": "ok", "review": "ok", "ci": "ok"} and green["failed_stage"] is None
    assert {entry.get("pr") for entry in green["timeline"]} == {120}
    assert query.trace(read, "worker-1")["result"]["failed_stage"] == "review"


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


def test_malformed_arguments_never_read_the_log_or_take_a_slot(batch_state: Path) -> None:
    """Defect class: a malformed request scans the log or holds a scan slot before it is refused."""
    entered: list[bool] = []

    @contextmanager
    def gate():
        entered.append(True)
        yield True

    read = query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS, gate=gate)
    for call in (lambda: query.trace(read, "../x"), lambda: query.triggers(read, "a/b", 1),
                 lambda: query.tests(read, "pub", 0, junit=query.junit_root(batch_state)),
                 lambda: query.errors(read, hours=10_000), lambda: query.capacity(read, since="yesterday"),
                 lambda: query.deploy_check(read, deployed_at="yesterday", live_revision=None)):
        with pytest.raises(query.QueryError):
            call()
    assert entered == []
    public = emit_mod.events_root(batch_state) / "public"
    public.rename(public.with_name("moved"))
    public.symlink_to(public.with_name("moved"), target_is_directory=True)
    assert query.main(["--batch-state", str(batch_state), "trace", "../etc"]) == 2  # invalid, not unavailable


def test_busy_gate_answers_busy(batch_state: Path) -> None:
    """Defect class: a scan beyond the concurrency bound queues or runs instead of refusing at once."""

    @contextmanager
    def full():
        yield False

    with pytest.raises(query.Busy):
        query.errors(query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS, gate=full), hours=1)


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


def test_the_gate_slot_is_held_until_the_query_is_closed(batch_state: Path) -> None:
    """Defect class: the concurrency slot is released before the query's processing and JUnit parsing finish."""
    held: list[str] = []

    @contextmanager
    def gate():
        held.append("enter")
        try:
            yield True
        finally:
            held.append("exit")

    read = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS, gate=gate)
    query.tests(read, "priv", 9001, junit=query.junit_root(batch_state))
    assert held == ["enter"]  # still held after the answer was built: the caller decides when it is done
    read.close()
    assert held == ["enter", "exit"]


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

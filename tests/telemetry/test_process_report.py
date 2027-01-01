"""The weekly process report on a fixture week (#1880).

Defect class: a weekly metric reported without its denominator, or with unknown data counted as success (an
unrecorded lead time, an unbound CI attempt, an unrecorded queue timeline or a missing ledger read as a good week).
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.ops import health_round
from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import process_report, query
from tests.telemetry import heldout_fixtures as fixtures

NOW = datetime(2026, 11, 29, 6, 0, 0, tzinfo=UTC)  # fixed UTC morning for the daily rolling 7-day data pack
THIS_WEEK = NOW - timedelta(days=3)
LAST_WEEK = NOW - timedelta(days=10)
WEEK_AGO = timedelta(days=7)
REPOS = fixtures.REPOS


def _gh(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _delivered(events: list[tuple[datetime, dict[str, Any]]], pr: int, dispatched: datetime, merged: datetime, *,
               stays: int = 1, timeline: bool = True, settled: bool = True, review_round: int = 1) -> None:
    """One merged PR of the public repository: its author's settlement (dispatched at ``dispatched``), one review
    round, and its landing with ``stays`` merge-queue stays."""
    head = f"{pr:040x}"
    if settled:
        record = {"task_id": f"author-{pr}", "run_nonce": "n1", "status": "done", "repo": "pub",
                  "requested_at": dispatched.isoformat(), "delivery_pr": f"example-org/pub#{pr}",
                  "delivery_prs": [f"example-org/pub#{pr}"]}
        settle_at = merged - timedelta(minutes=1)
        events.append((settle_at, emit_mod.settlement_event(record, now=settle_at, repos=REPOS)))
    review_at = merged - timedelta(minutes=30)
    events.append((review_at, emit_mod.review_round_event(
        {"task_id": f"review-{pr}", "run_nonce": "r1", "repo": "pub"}, pr=pr, reviewed_sha=head,
        review_round=review_round, verdict="APPROVED", now=review_at, repos=REPOS)))
    edges: list[dict[str, Any]] | None = None
    if timeline:
        edges = []
        for stay in range(stays):
            entered = merged - timedelta(minutes=20 - stay * 5)
            edges.append({"event": "added_to_merge_queue", "created_at": _gh(entered)})
            if stay < stays - 1:
                edges.append({"event": "removed_from_merge_queue", "created_at": _gh(entered + timedelta(minutes=2))})
        edges.append({"event": "merged", "created_at": _gh(merged)})
    events.append((merged, emit_mod.pr_landed_event(repo="pub", visibility="public", pr=pr, head_sha=head,
                                                    merged_at=_gh(merged), timeline=edges, attempts=None, now=merged)))


def _write(batch_state: Path, events: Sequence[tuple[datetime, dict[str, Any]]]) -> None:
    for at, event in sorted(events, key=lambda item: item[0]):
        fixtures._append(batch_state, event, at)


def _ci(events: list[tuple[datetime, dict[str, Any]]], at: datetime, pr: int, run_id: int | None,
        conclusion: str) -> None:
    head = f"{pr:040x}"
    runs, jobs = [], None
    if run_id is not None:
        run, jobs = fixtures._run(run_id, 1, head, conclusion)
        runs = [run]
    events.append((at, emit_mod.ci_result_event(
        repo="pub", visibility="public", pr=pr, pr_head_sha=head, runs=runs,
        tested_sha=fixtures.SHA["tested"] if run_id else None, jobs=jobs,
        jobs_attempt=1 if run_id else None, owners=[], now=at, repos=REPOS,
        run_names_pr=True if run_id else None)))


@pytest.fixture
def batch_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Six merged PRs a week. Last week each took 1 hour from dispatch to merge; this week each took 5 hours (the
    known regression). This week also has two merged PRs with no recorded dispatch and one with no queue timeline,
    one exactly bound failed CI attempt and one CI attempt bound to no run."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    root = tmp_path / "batch_state"
    root.mkdir()
    events: list[tuple[datetime, dict[str, Any]]] = []
    for index in range(6):
        merged = LAST_WEEK + timedelta(hours=index)
        _delivered(events, 200 + index, merged - timedelta(hours=1), merged)
        merged = THIS_WEEK + timedelta(hours=index)
        # PR 305's earlier review rounds aged out of the log: only its round-3 event remains.
        _delivered(events, 300 + index, merged - timedelta(hours=5), merged, stays=2 if index == 0 else 1,
                   review_round=3 if index == 5 else 1)
    _delivered(events, 310, THIS_WEEK, THIS_WEEK + timedelta(hours=8), settled=False)
    _delivered(events, 311, THIS_WEEK, THIS_WEEK + timedelta(hours=9), settled=False, timeline=False)
    _ci(events, THIS_WEEK + timedelta(hours=10), 300, 9300, "failure")
    _ci(events, THIS_WEEK + timedelta(hours=11), 301, None, "success")
    _write(root, events)
    # A settlement written before delivery was recorded (no delivery_prs member): the stage cohort is incomplete.
    legacy = emit_mod.settlement_event({"task_id": "legacy-1", "run_nonce": "l1", "status": "done", "repo": "pub"},
                                       now=THIS_WEEK, repos=REPOS)
    legacy.pop("delivery_prs")
    fixtures._append(root, legacy, THIS_WEEK + timedelta(hours=12))
    # The private scope has no events this week but is initialised: zero counters, so no loss is unknown.
    private = emit_mod.events_root(root) / emit_mod.PRIVATE
    emit_mod._ensure_dir(private)
    emit_mod._write_counters(private / emit_mod.COUNTERS_FILE, emit_mod._zero_counters())
    counting_began = (LAST_WEEK - timedelta(days=30)).timestamp()  # both scopes counted losses before the report
    for scope in emit_mod.SCOPES:
        os.utime(emit_mod.events_root(root) / scope / emit_mod.COUNTERS_FILE, (counting_began, counting_began))
    return root


def _stable_rows() -> tuple[list[dict[str, Any]], Mapping[str, int]]:
    rows = []
    for week, moment in (("last", LAST_WEEK), ("this", THIS_WEEK)):
        for index in range(10):
            rows.append({"task_id": f"{week}-{index}", "role": "write", "finished_at": moment.isoformat(),
                         "status": "done" if index < 9 else "no_deliverable"})
    return rows, {"rows": len(rows)}


def _stable_first_pass(_until: datetime) -> dict[str, Any]:
    return process_report._block(0.5, 20, 20)


def _report(batch_state: Path, caller: query.Caller = query.TRUSTED_CALLER, **kwargs: Any) -> dict[str, Any]:
    read = query.open_read(batch_state, caller, repos=REPOS, today=NOW)
    kwargs.setdefault("rows", _stable_rows)
    kwargs.setdefault("first_pass", _stable_first_pass)
    return process_report.build(read, **kwargs)


def _metric(document: Mapping[str, Any], metric_id: str) -> dict[str, Any]:
    return next(metric for metric in document["result"]["metrics"] if metric["id"] == metric_id)


def test_fixture_week_regression_is_the_top_bottleneck_with_every_denominator(batch_state: Path) -> None:
    """Defect class: a weekly metric reported without its denominator (or a known regression not surfaced)."""
    document = _report(batch_state)
    result = document["result"]
    assert result["bottleneck"]["metric"] == "lead_time_p50_s"
    assert result["bottleneck"]["this_week"] == 5 * 3600 and result["bottleneck"]["last_week"] == 3600
    for metric in result["metrics"]:
        for week in process_report.WEEKS:
            block = metric[week]
            assert {"value", "denominator", "known", "unknown", "unknown_share"} <= set(block)
            if block["denominator"] is None:
                assert block["value"] is None and block["reason"]  # a gap or a withheld source says why
    assert _metric(document, "rework_after_merge")["this_week"]["reason"] == "ledger_inputs_not_supplied"
    assert _metric(document, "worker_done_rate")["change"]["state"] == "same"
    # Default retention covers both rolling weeks, even after midnight.
    assert result["weeks"]["last_week"]["retained_share"] == 1 == result["weeks"]["this_week"]["retained_share"]
    assert _metric(document, "lead_time_p50_s")["change"]["basis"] == "full_weeks"
    assert "merge_queue_ejections" not in {metric["id"] for metric in result["metrics"]}
    assert "merge_queue_ejections" not in result["gaps"]
    assert "merge_queue_reentry_rate" in result["removed_metrics"]["merge_queue_ejections"]
    text = process_report.render_text(document)
    assert "Top bottleneck: Lead time, dispatch to merge (p50): 1.00 h -> 5.00 h" in text
    assert "Removed metrics: merge_queue_ejections" in text


def test_unknown_items_are_counted_as_unknown_never_as_success(batch_state: Path) -> None:
    """Defect class: unknown data counted as success (no dispatch record, unbound CI, no queue timeline)."""
    document = _report(batch_state)
    lead = _metric(document, "lead_time_p50_s")["this_week"]
    assert (lead["denominator"], lead["known"], lead["unknown"]) == (8, 6, 2)
    ci = _metric(document, "ci_failure_rate")["this_week"]
    assert (ci["denominator"], ci["known"], ci["value"]) == (2, 1, 1.0)  # the unbound attempt is no pass
    assert ci["detail"]["failed_by_kind"] == {"test_node": 0, "infrastructure": 0, "unknown": 1}  # no JUnit staged
    assert ci["detail"]["unknown_failures"] == [{"repo": "pub", "run_id": 9300, "run_attempt": 1,
                                                  "evidence_gap": "no staged JUnit, no usable job diagnosis receipt"}]
    assert "unknown_failures" not in _metric(document, "ci_failure_rate")["last_week"]["detail"]
    reentry = _metric(document, "merge_queue_reentry_rate")["this_week"]
    assert (reentry["denominator"], reentry["known"], reentry["detail"]["reentered"]) == (8, 7, 1)
    assert reentry["value"] == round(1 / 7, 4)
    rounds = _metric(document, "review_rounds_per_merged_pr")["this_week"]
    assert rounds["value"] == 1.25 and rounds["detail"]["distribution"] == {"1": 7, "3": 1}  # round 3 counts 3
    stage = _metric(document, "stage_data_complete_share")["this_week"]
    assert (stage["value"], stage["denominator"], stage["reason"]) == (None, None, "denominator_incomplete")
    assert stage["detail"]["legacy_unclassified_runs"] == 1

    events: list[tuple[datetime, dict[str, Any]]] = []
    _ci(events, THIS_WEEK + timedelta(hours=13), 302, 9301, "failure")
    _write(batch_state, events)
    capped = _report(batch_state, settings=process_report.ReportSettings(max_unknown_failures=1))
    text = process_report.render_text(capped)
    assert "Unknown PR CI failures this week (showing 1 of 2):\n" in text
    assert "  pub run 9300 attempt 1: no staged JUnit, no usable job diagnosis receipt\n" in text
    assert "run 9301" not in text


def test_missing_sources_are_unknown_and_public_callers_never_read_the_ledgers(
        batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a missing ledger or event log reads as a week without tasks, or a public answer reads private
    ledgers."""
    from lu_machinery.review import first_pass_report

    missing = _report(batch_state, rows=lambda: ([], {"missing": 1}))
    worker = _metric(missing, "worker_done_rate")
    assert worker["this_week"]["reason"] == "model_stats_rows_missing" and worker["change"]["state"] == "unknown"
    monkeypatch.setattr(first_pass_report, "build_first_pass_report", lambda *_a, **_kw: {
        "overall": {"approved": 0, "prs": 0, "rate": None, "ci_95": None}, "by_task_family_and_risk": [],
        "coverage": {"publications": {"missing": 1}, "unjoined_publications_in_window": 0}})
    first = _metric(_report(batch_state, first_pass=None), "first_pass_approval_rate")["this_week"]
    assert (first["denominator"], first["reason"]) == (None, "model_stats_publications_missing")
    empty = tmp_path / "empty_state"
    empty.mkdir()
    no_log = _report(empty)
    for metric in no_log["result"]["metrics"]:
        if metric["source"] == process_report.TELEMETRY and metric["id"] not in process_report.GAPS:
            assert metric["this_week"]["reason"] == "telemetry_log_missing", metric["id"]

    def refuse(*_args: object) -> Any:
        raise AssertionError("a public caller read the model-stats ledgers")

    public = _report(batch_state, query.PUBLIC_CALLER, rows=refuse, first_pass=refuse)
    for metric_id in ("first_pass_approval_rate", "worker_done_rate"):
        assert _metric(public, metric_id)["this_week"]["reason"] == "trusted_scope_only"
    assert (public["result"]["anomaly"]["reason"], public["result"]["anomaly"]["pools"]["reason"]) == (
        "trusted_scope_only", "trusted_scope_only")


def test_coverage_lost_to_retention_is_never_a_regression(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a week whose early part aged out of the log compared with a full week (unknown as success)."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    root = tmp_path / "batch_state"
    root.mkdir()
    events: list[tuple[datetime, dict[str, Any]]] = []
    early_this_week = NOW - WEEK_AGO + timedelta(hours=6)  # inside this week, before the matched window starts
    for index in range(5):
        # Last week's early failures fell before the oldest retained day, so only its later passes remain.
        _ci(events, LAST_WEEK + timedelta(hours=index), 400 + index, 9400 + index, "success")
        _ci(events, early_this_week + timedelta(minutes=index), 410 + index, 9410 + index, "failure")
        _ci(events, THIS_WEEK + timedelta(hours=index), 420 + index, 9420 + index, "success")
    _write(root, events)
    # Keep only two calendar weeks, cutting off the start of the first rolling week.
    limits = emit_mod.EventLogLimits(age_days=2 * WEEK_AGO.days)
    read = query.open_read(root, query.TRUSTED_CALLER, repos=REPOS, today=NOW, limits=limits)
    document = process_report.build(read, rows=_stable_rows, first_pass=_stable_first_pass)
    ci = _metric(document, "ci_failure_rate")
    assert ci["last_week"]["retained_share"] < 1 == ci["this_week"]["retained_share"]
    assert ci["this_week"]["value"] == 0.5 and ci["last_week"]["value"] == 0.0  # the observed weeks stay visible
    assert ci["change"]["basis"] == "matched_retained_window"
    assert ci["change"]["values"] == {"this_week": 0.0, "last_week": 0.0} and ci["change"]["state"] == "same"
    assert document["result"]["bottleneck"]["metric"] is None


def test_a_worse_metric_below_min_samples_is_never_the_bottleneck(batch_state: Path) -> None:
    """Defect class: a change measured on too few known items is named the bottleneck."""
    settings = process_report.ReportSettings(min_samples=7)
    result = _report(batch_state, settings=settings)["result"]
    assert result["bottleneck"]["metric"] is None
    assert result["bottleneck"]["reason"] == "too_few_known_items"
    assert "lead_time_p50_s" in result["bottleneck"]["worsened_below_min_samples"]


def test_prometheus_output_omits_unknown_values_and_the_cli_answers(
        batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: an unknown weekly value exported as 0."""
    prom = process_report.render_prometheus(_report(batch_state))
    assert 'lu_process_metric_value{metric="rework_after_merge"' not in prom
    assert 'lu_process_metric_value{metric="lead_time_p50_s",week="this_week"} 18000.0' in prom
    assert 'lu_process_bottleneck{metric="lead_time_p50_s"} 1' in prom
    out = tmp_path / "process.prom"
    monkeypatch.setattr(process_report, "_model_stats_rows", lambda _root: _stable_rows())
    monkeypatch.setattr(process_report, "_first_pass", lambda _root, _inputs, until: _stable_first_pass(until))
    monkeypatch.setattr(query, "open_read", lambda root, caller, **kwargs: query._Read(
        root, caller, repos=REPOS, limits=None, today=NOW, **kwargs))
    monkeypatch.setattr(health_round, "section", lambda: "Decisions due: 1.")
    assert process_report.main(["--scope", "all", "--batch-state", str(batch_state), "--prom-out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("Decisions due: 1.\n\n") and "Top bottleneck: Lead time" in printed
    assert out.read_text(encoding="utf-8").startswith("# HELP lu_process_metric_value")
    assert process_report.main(["--scope", "all", "--batch-state", str(batch_state), "--host-id", "unknown", "--json"]) == 0
    filtered = json.loads(capsys.readouterr().out)
    assert filtered["host_id"] == "unknown"
    assert set(filtered["result"]["events_by_host"]) == {"unknown"}
    assert _metric(filtered, "worker_done_rate")["this_week"]["reason"] == "server_scope_unavailable"
    assert process_report.main(["--batch-state", str(batch_state), "--until", "2026-11-01T00:00:00+00:00"]) == 2


def test_daily_report_counts_only_recent_review_filters_and_the_first_completed_follow_up(
    batch_state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Overlapping refusals across midnight must neither hide nor double-count one completed retry."""
    monkeypatch.setattr(health_round, "section", lambda: "Decisions due")
    monkeypatch.setattr(query, "_now", lambda: NOW)
    tasks = batch_state / "tasks"
    tasks.mkdir()
    (tasks / "archive").mkdir()

    def write(task: str, finished: datetime, **fields: Any) -> None:
        record = {
            "task_id": task, "schema_version": 2, "repository": "example-org/pub", "pr": 17,
            "pinned_head": "a" * 40, "mode": "read-only", "require_review_verdict": True,
            "agent": "codex", "status": "failed", "error": "codex: provider_policy_refusal (cyber_policy)",
            "finished_at": finished.isoformat(), "started_at": (finished - timedelta(minutes=1)).isoformat(),
            **fields,
        }
        directory = tasks / "archive" if task == "first" else tasks
        (directory / f"{task}.json").write_text(json.dumps(record), encoding="utf-8")

    def lines(*args: str) -> list[str]:
        assert process_report.main(["--batch-state", str(batch_state), *args]) == 0
        return [line for line in capsys.readouterr().out.splitlines() if "Safety filters ended" in line]

    write("old", NOW - timedelta(days=1, minutes=1))
    write("author", NOW - timedelta(hours=2), mode="workspace-write", require_review_verdict=False)
    write("probe", NOW - timedelta(hours=1), advisory_role="consult")
    assert lines("--scope", "all") == []

    midnight = NOW.replace(hour=0)
    write("first", midnight - timedelta(minutes=1))
    write("second", midnight + timedelta(minutes=20), started_at=(midnight - timedelta(minutes=5)).isoformat(),
          provider_safety_refusal={"cause": "provider_policy_refusal", "provider": "openai"})
    write("google", midnight + timedelta(minutes=35), agent="agy", status="done",
          started_at=(midnight + timedelta(minutes=10)).isoformat())
    write("later", midnight + timedelta(hours=1), agent="claude", status="done")
    [line] = lines("--scope", "all")
    assert "2 reviews" in line and "openai 2" in line
    assert "Claude 0" in line and "google 1" in line
    assert lines() == []
    assert lines("--scope", "all", "--host-id", "unknown") == []

    write("output", NOW - timedelta(minutes=20), pr=18, agent="agy", error="agy: output_content_filter (copyright)")
    write("other", NOW - timedelta(minutes=15), pr=19, agent="claude", status="done")
    write("claude", NOW - timedelta(minutes=10), pr=18, agent="claude", status="done")
    [line] = lines("--scope", "all")
    assert "3 reviews" in line and "google 1" in line and "openai 2" in line
    assert "Claude 1" in line


def test_monitor_route_serves_the_report_without_private_ledgers_to_public_callers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the Monitor view reads private model-stats ledgers for a public caller."""
    from contextlib import asynccontextmanager

    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import ProductContribution
    from tests.api.test_telemetry_query_api import _confirm_fixture_repos

    @asynccontextmanager
    async def no_lifespan(_app: Any) -> Any:
        yield

    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    context = fixture_context(tmp_path)
    fixtures.build(context.roots.batch_state_dir.parent, NOW)
    _confirm_fixture_repos(context, monkeypatch)

    def refuse(*_args: object) -> Any:
        raise AssertionError("a public caller read the model-stats ledgers")

    monkeypatch.setattr(process_report, "_model_stats_rows", refuse)
    monkeypatch.setattr(process_report, "_first_pass", refuse)
    app = create_app(context, lifespan=no_lifespan, product=ProductContribution())
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("203.0.113.9", 50000))
    response = client.get("/api/telemetry/v1/process-report")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["caller_scope"] == "public" and body["query"] == "process-report"
    assert _metric(body, "first_pass_approval_rate")["this_week"]["reason"] == "trusted_scope_only"
    assert client.get("/api/telemetry/v1/process-report?until=not-a-time").status_code == 422


def test_monitor_route_reads_each_model_stats_input_once_for_both_weeks(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a Monitor GET scans ledgers whose cost grows with the telemetry window."""
    from fastapi import FastAPI

    from lu_machinery.api import model_stats_rows
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.telemetry_router import router

    context = fixture_context(tmp_path)
    monkeypatch.setattr(query, "_now", lambda: NOW)
    reads: Counter[str] = Counter()
    rows, counts = _stable_rows()
    publications = {
        task: [{"task_id": task, "repository": "example-org/pub", "pr": pr, "head": f"{pr:040x}",
                "verdict": verdict, "published_at": at.isoformat()}]
        for task, pr, verdict, at in (
            ("review-last", 1, "CHANGES_REQUESTED", LAST_WEEK), ("review-this", 2, "APPROVED", THIS_WEEK),
        )
    }

    def read_rows(root: Path) -> tuple[list[dict[str, Any]], Mapping[str, int]]:
        assert root == context.roots.batch_state_dir
        reads["rows"] += 1
        return rows, counts

    def read_publications(root: Path) -> tuple[dict[str, list[dict[str, Any]]], Counter[str]]:
        assert root == context.roots.batch_state_dir
        reads["publications"] += 1
        return publications, Counter(tasks=2)

    monkeypatch.setattr(model_stats_rows, "read_rows", read_rows)
    monkeypatch.setattr(model_stats_rows, "read_publications", read_publications)
    monkeypatch.setattr(model_stats_rows, "fleet_catalog", lambda: REPOS)
    app = FastAPI()
    app.state.ctx = context
    app.include_router(router)
    route = "/api/telemetry/v1/process-report"
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        response = client.get(route)
        historical_end = (NOW - timedelta(hours=1)).isoformat()
        historical = client.get(route, params={"until": historical_end})

    assert response.status_code == 200
    body = response.json()
    assert body["caller_scope"] == "trusted"
    assert body["generated_at"] == NOW.isoformat()
    assert body["freshness"]["report_stale"] is False
    assert historical.status_code == 200
    assert historical.json()["window"]["until"] == historical_end
    first_pass = _metric(body, "first_pass_approval_rate")
    assert [(first_pass[week]["value"], first_pass[week]["denominator"]) for week in process_report.WEEKS] == [
        (1.0, 1), (0.0, 1),
    ]
    worker = _metric(body, "worker_done_rate")
    assert [(worker[week]["value"], worker[week]["denominator"]) for week in process_report.WEEKS] == [
        (0.9, 10), (0.9, 10),
    ]
    assert reads == {"rows": 1, "publications": 1}
    read_at = body["freshness"]["model_stats_read_at"]
    assert datetime.fromisoformat(read_at).tzinfo is not None
    assert historical.json()["freshness"]["model_stats_read_at"] == read_at


def _anomaly_report() -> dict[str, Any]:
    """One stratum the live medium-risk code cell resembles, with the counts the scan reads and nothing else."""
    reviewers = [
        ("gpt-6.2-sol", 15, 80), ("claude-opus-5-5", 88, 103), ("gemini-4-neon", 59, 90), ("grok-4.7", 28, 35),
    ]
    return {
        "window": {"days": 7, "since": "2026-12-02T00:00:00+00:00", "until": "2026-12-09T00:00:00+00:00"},
        "overall": {"approved": 190, "prs": 308},
        "coverage": {"publications": {}},
        "by_task_family_and_risk": [{
            "task_family": "code", "risk_tier": "medium", "approved": 190, "prs": 308,
            "by_reviewer": [
                {"reviewer": name, "approved": approved, "prs": total, "extra_round_prs": 0, "extra_rounds": 0}
                for name, approved, total in reviewers
            ],
        }],
        "reviewer_findings": [],
        "family_pairs": [],
        "family_pair_findings": [],
    }


def test_outlier_not_flagged() -> None:
    """Defect class: outlier not flagged.

    A reviewer whose approval rate is the unique low extreme against adequate peers must be flagged, and the
    peers of that extreme must not be flagged with it.
    """
    from lu_machinery.telemetry.anomaly_report import build_anomaly, rate_outliers

    groups = [("gpt-6.2-sol", 15, 80), ("claude-opus-5-5", 88, 103), ("gemini-4-neon", 59, 90), ("grok-4.7", 28, 35)]
    flags = rate_outliers(groups)
    assert [row["name"] for row in flags] == ["gpt-6.2-sol"]
    assert flags[0]["direction"] == "lower"
    anomaly = build_anomaly(_anomaly_report(), None)
    assert [(row["name"], row["direction"]) for row in anomaly["approval_outliers"]] == [("gpt-6.2-sol", "lower")]
    assert anomaly["pools"]["reason"] == "pool_pace_not_requested"
    assert anomaly["finding_outcome_outliers"] == []


def test_small_sample_flagged() -> None:
    """Defect class: small sample flagged.

    An extreme rate on too few reviews, or on a sample the normal approximation does not cover, is not a flag.
    """
    from lu_machinery.telemetry.anomaly_report import rate_outliers

    assert rate_outliers([("solo", 0, 9), ("peers", 80, 100)]) == []
    # n is 10, but min(n) * min(p, 1-p) is under 5, so the approximation does not hold.
    assert rate_outliers([("solo", 1, 10), ("peers", 10, 10)]) == []


def test_balanced_peers_flagged() -> None:
    """Defect class: balanced peers flagged.

    Peers whose rates sit next to each other, and peers with the same rate, are not outliers.
    """
    from lu_machinery.telemetry.anomaly_report import rate_outliers

    assert rate_outliers([("a", 40, 50), ("b", 42, 50), ("c", 38, 50)]) == []
    assert rate_outliers([("a", 40, 50), ("b", 40, 50)]) == []


def test_ci_failure_queries_do_not_rescan_the_event_log_per_attempt(batch_state: Path) -> None:
    """Catch quadratic report scans and collisions between attempts or repositories with the same run id."""
    read = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS, today=NOW)
    events = read.events
    original = next(row for row in events if row.get("run_id") == 9300 and row["event_type"] == emit_mod.CI_EVENT)
    later = {**original, "run_attempt": 2, "conclusion": "success"}
    other = {**original, "repo": "priv", "run_attempt": 3, "conclusion": "cancelled"}
    group = {**original, "event_type": emit_mod.MERGE_GROUP_EVENT, "run_id": 9400}

    class CountedEvents(list):
        passes = 0

        def __iter__(self):
            self.passes += 1
            return super().__iter__()

    counted = CountedEvents([*events, later, other, group])
    read.events = counted
    junit = query.junit_root(batch_state)
    for end in (NOW, NOW - WEEK_AGO):
        process_report._ci_failures(read, (end - WEEK_AGO, end), 1.0, junit, process_report.DEFAULT_SETTINGS)
    first = query.tests(read, "pub", 9300, run_attempt=1, junit=junit)["result"]
    latest = query.tests(read, "pub", 9300, junit=junit)["result"]
    assert first["conclusion"] == "failure" and first["recorded_attempts"] == [1, 2]
    assert latest["run_attempt"] == 2 and latest["conclusion"] == "success"
    assert query.tests(read, "pub", 9400, junit=junit)["result"]["run_attempt"] == 1
    assert counted.passes == 1


# --- daily coordinator shift token and output report (#2954) -------------------------------------------------------


def _write_task_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def _shift_record(
    task_id: str,
    run_nonce: str,
    *,
    stream: str,
    agent: str,
    model: str,
    status: str = "done",
    started_at: str = "2026-12-17T08:00:00+00:00",
    finished_at: str | None = "2026-12-17T10:00:00+00:00",
    usage: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": run_nonce,
        "agent": agent,
        "model": model,
        "resolved_model": model,
        "resolved_model_known": True,
        "mode": "workspace-write",
        "status": status,
        "started_at": started_at,
        "orchestrator": {"stream": stream},
    }
    if finished_at is not None:
        record["finished_at"] = finished_at
    if usage is not None:
        record["usage"] = dict(usage)
    if extra:
        record.update(extra)
    return record


def _seed_fleet_comms_reports(
    batch_state: Path,
    messages: Sequence[tuple[str, str, dict[str, Any]]],
) -> None:
    """Create a real local Fleet Comms store with ``coordinator-report.v1`` status messages."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    plane_root = batch_state / "fleet-comms"
    with AuthorityService(root=plane_root) as service:
        for sender, created_at, payload in messages:
            service.publish_message(
                sender=sender,
                recipients=["claude-cto"],
                kind="status",
                body=json.dumps(payload),
                created_at=created_at,
            )


def test_coordinator_shifts_normalize_three_harnesses_and_exclude_child_workers(
    batch_state: Path,
) -> None:
    """Defect class: inclusive Codex cache counters double-counted, Claude/AGY cache counters dropped, child worker
    tokens leaked into coordinator totals, or private account/path fields exposed in report output."""
    from lu_machinery.telemetry import coordinator_shift_report as csr

    tasks = batch_state / "tasks"
    expected = [
        csr.ExpectedStream("epic:11254", "Machinery"),
        csr.ExpectedStream("epic:7994", "A1 lessons"),
        csr.ExpectedStream("epic:2836", "Folk"),
    ]
    # Exact deployed fixture shapes for Codex/Sol, Claude/Opus, and AGY/Neon.
    _write_task_json(
        tasks / "turn-sol-1.json",
        _shift_record(
            "turn-sol-1", "a" * 32, stream="epic:11254", agent="codex", model="gpt-6.2-sol",
            status="no_deliverable",
            usage={"input_tokens": 350_000_000, "cached_input_tokens": 340_000_000,
                   "output_tokens": 450_000, "reasoning_output_tokens": 120_000},
            extra={
                "codex_account": "secret-acct-codex-a",
                "prompt_file": "/private/host/path/turn-sol-1.prompt",
                "no_deliverable_reason": "orchestrator_handoff: turn handed off (handoff_ref=note-1)",
                "orchestrator_handoff_receipt": {"outcome": "handoff", "handoff_ref": "note-1"},
            },
        ),
    )
    _write_task_json(
        tasks / "turn-opus-1.json",
        _shift_record(
            "turn-opus-1", "b" * 32, stream="epic:7994", agent="claude", model="claude-opus-5-5",
            usage={
                "input_tokens": 120_000,
                "cache_creation_input_tokens": 850_000,
                "cache_read_input_tokens": 45_000_000,
                "output_tokens": 180_000,
                "total_cost_usd": 12.34,
                "modelUsage": {
                    "claude-opus-5-5": {
                        "inputTokens": 120_000, "outputTokens": 180_000,
                        "cacheReadInputTokens": 45_000_000, "cacheCreationInputTokens": 850_000,
                        "costUSD": 12.34, "canonicalModel": "claude-opus-5-5",
                    },
                },
            },
            extra={"claude_account": "secret-acct-claude-b"},
        ),
    )
    _write_task_json(
        tasks / "turn-neon-1.json",
        _shift_record(
            "turn-neon-1", "c" * 32, stream="epic:2836", agent="agy", model="gemini-4-neon-high",
            usage={
                "input_tokens": 250_000,
                "cache_read_tokens": 4_000_000,
                "output_tokens": 35_000,
                "thinking_tokens": 15_000,
                "total_tokens": 4_300_000,
            },
            extra={"agy_account": "secret-acct-agy-a"},
        ),
    )
    # Ordinary child workers with large token counts must NEVER enter coordinator totals.
    _write_task_json(
        tasks / "worker-sol-child.json",
        {
            "schema_version": 2, "task_id": "worker-sol-child", "run_nonce": "1" * 32,
            "agent": "codex", "model": "gpt-6.2-sol", "mode": "workspace-write", "status": "done",
            "parent_task_id": "turn-sol-1", "parent_run_nonce": "a" * 32, "parent_stream": "epic:11254",
            "repo": "pub", "delivery_pr": "example-org/pub#501", "delivery_merge_sha": "f" * 40,
            "started_at": "2026-12-17T08:15:00+00:00", "finished_at": "2026-12-17T09:00:00+00:00",
            "usage": {"input_tokens": 999_000_000, "cached_input_tokens": 900_000_000, "output_tokens": 5_000_000},
        },
    )
    _write_task_json(
        tasks / "reviewer-sol-child.json",
        {
            "schema_version": 2, "task_id": "reviewer-sol-child", "run_nonce": "2" * 32,
            "agent": "claude", "model": "claude-opus-5-5", "mode": "read-only", "status": "done",
            "review_profile": "code", "pr": 501,
            "parent_task_id": "turn-sol-1", "parent_run_nonce": "a" * 32, "parent_stream": "epic:11254",
            "started_at": "2026-12-17T08:40:00+00:00", "finished_at": "2026-12-17T08:55:00+00:00",
            "usage": {"input_tokens": 50_000, "cache_read_input_tokens": 8_000_000, "output_tokens": 20_000},
        },
    )

    doc = _report(
        batch_state,
        coordinator_day="2026-12-17",
        coordinator_expected_streams=expected,
    )
    section = doc["result"]["coordinator_shifts"]
    assert section["schema_version"] == csr.REPORT_SCHEMA
    assert section["available"] is True and section["withheld"] is False
    assert section["denominator"]["recorded_shifts"] == 3
    assert section["denominator"]["total_shifts"] == 3
    assert section["denominator"]["child_workers_excluded"] == 2
    assert section["denominator"]["by_receipt_state"] == {
        "final": 3, "current": 0, "failed": 0, "unreported": 0, "ambiguous": 0,
    }

    by_id = {row["task_id"]: row for row in section["shifts"]}
    sol = by_id["turn-sol-1"]
    assert sol["receipt_state"] == "final" and sol["coordinator_family"] == "sol"
    assert sol["tokens"]["input_tokens"] == 350_000_000  # inclusive: never 350M + 340M
    assert sol["tokens"]["uncached_input_tokens"] == 10_000_000
    assert sol["tokens"]["cache_read_tokens"] == 340_000_000
    assert sol["tokens"]["output_tokens"] == 450_000  # inclusive of reasoning_output_tokens
    assert sol["output"]["prs_merged"] == 1

    opus = by_id["turn-opus-1"]
    assert opus["receipt_state"] == "final" and opus["coordinator_family"] == "opus"
    assert opus["tokens"]["uncached_input_tokens"] == 970_000  # input + cache_creation
    assert opus["tokens"]["cache_read_tokens"] == 45_000_000
    assert opus["tokens"]["cache_write_tokens"] == 850_000
    assert opus["tokens"]["input_tokens"] == 45_970_000
    assert opus["tokens"]["output_tokens"] == 180_000

    neon = by_id["turn-neon-1"]
    assert neon["receipt_state"] == "final" and neon["coordinator_family"] == "neon"
    assert neon["tokens"]["uncached_input_tokens"] == 250_000
    assert neon["tokens"]["cache_read_tokens"] == 4_000_000
    assert neon["tokens"]["input_tokens"] == 4_250_000
    assert neon["tokens"]["output_tokens"] == 50_000  # output + thinking

    # Coordinator totals match only the 3 shifts (never the 999M child worker).
    assert section["totals"]["tokens"]["input_tokens"]["total"] == 350_000_000 + 45_970_000 + 4_250_000
    assert section["totals"]["tokens"]["uncached_input_tokens"]["total"] == 10_000_000 + 970_000 + 250_000
    assert section["totals"]["tokens"]["output_tokens"]["total"] == 450_000 + 180_000 + 50_000

    # Privacy boundary: no account identifiers or host paths leak, and public callers never read tasks.
    rendered = process_report.render_text(doc)
    serialized = json.dumps(section) + "\n" + rendered
    for private_marker in ("secret-acct-codex-a", "secret-acct-claude-b", "secret-acct-agy-a", "/private/host/path"):
        assert private_marker not in serialized

    public_doc = _report(batch_state, query.PUBLIC_CALLER, coordinator_day="2026-12-17")
    assert public_doc["result"]["coordinator_shifts"]["withheld"] is True
    assert public_doc["result"]["coordinator_shifts"]["reason"] == "trusted_scope_only"
    assert public_doc["result"]["coordinator_shifts"]["shifts"] == []


def test_coordinator_shifts_distinguish_known_zero_absent_cache_and_incomplete_counters(
    tmp_path: Path,
) -> None:
    """Defect class: missing or corrupt provider counters treated as zero, or known-zero cache reads conflated
    with absent cache attribution."""
    from lu_machinery.telemetry import coordinator_shift_report as csr

    # Known zero vs absent vs invalid across all three deployed harnesses.
    codex_zero = csr.normalize_usage({"input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 40}, harness="codex")
    assert (codex_zero.input_tokens, codex_zero.uncached_input_tokens, codex_zero.cache_read_tokens,
            codex_zero.cache_attribution, codex_zero.usage_status) == (500, 500, 0, "known_zero", "complete")

    codex_no_cache = csr.normalize_usage({"input_tokens": 500, "output_tokens": 40}, harness="codex")
    assert (codex_no_cache.input_tokens, codex_no_cache.uncached_input_tokens, codex_no_cache.cache_read_tokens,
            codex_no_cache.cache_attribution, codex_no_cache.usage_status) == (500, None, None, "absent", "partial")

    codex_corrupt = csr.normalize_usage({"input_tokens": 100, "cached_input_tokens": 200, "output_tokens": 10}, harness="codex")
    assert (codex_corrupt.input_tokens, codex_corrupt.uncached_input_tokens, codex_corrupt.cache_read_tokens,
            codex_corrupt.cache_attribution, codex_corrupt.usage_status,
            codex_corrupt.usage_unknown_reason) == (None, None, None, "invalid", "invalid", "inclusive_cache_exceeds_input")

    claude_zero = csr.normalize_usage({"input_tokens": 400, "cache_read_input_tokens": 0, "output_tokens": 200}, harness="claude")
    assert (claude_zero.input_tokens, claude_zero.uncached_input_tokens, claude_zero.cache_read_tokens,
            claude_zero.cache_attribution, claude_zero.usage_status) == (400, 400, 0, "known_zero", "complete")

    claude_no_cache = csr.normalize_usage({"input_tokens": 400, "output_tokens": 200}, harness="claude")
    assert (claude_no_cache.input_tokens, claude_no_cache.uncached_input_tokens, claude_no_cache.cache_read_tokens,
            claude_no_cache.cache_attribution, claude_no_cache.usage_status) == (None, 400, None, "absent", "partial")

    claude_interrupted = csr.normalize_usage(
        {"claude_usage_unknown_reason": "interrupted_before_usage_collection"}, harness="claude",
    )
    assert (claude_interrupted.input_tokens, claude_interrupted.uncached_input_tokens,
            claude_interrupted.output_tokens, claude_interrupted.usage_status) == (None, None, None, "missing")

    grok_row = {"inputTokens": 300, "outputTokens": 50, "cacheReadInputTokens": 1000, "modelCalls": 2}
    grok_two = csr.normalize_usage({"made-up-report": grok_row, "made-up-helper": grok_row}, harness="grok")
    assert (grok_two.input_tokens, grok_two.cache_read_tokens, grok_two.output_tokens) == (2600, 2000, 100)
    assert grok_two.usage_status == "complete"
    grok_unknown = csr.normalize_usage({"made-up-report": grok_row, "made-up-helper": {"inputTokens": 1}}, harness="grok")
    assert (grok_unknown.cache_read_tokens, grok_unknown.output_tokens) == (None, None)  # unknown, not the other model's
    assert (csr.coordinator_family("xai-grok5"), csr.coordinator_family("made-up")) == ("grok", "other")

    agy_zero = csr.normalize_usage({"input_tokens": 300, "cache_read_tokens": 0, "output_tokens": 50}, harness="agy")
    assert (agy_zero.input_tokens, agy_zero.uncached_input_tokens, agy_zero.cache_read_tokens,
            agy_zero.cache_attribution, agy_zero.usage_status) == (300, 300, 0, "known_zero", "complete")

    agy_no_cache = csr.normalize_usage({"input_tokens": 300, "output_tokens": 50}, harness="agy")
    assert (agy_no_cache.input_tokens, agy_no_cache.uncached_input_tokens, agy_no_cache.cache_read_tokens,
            agy_no_cache.cache_attribution, agy_no_cache.usage_status) == (None, 300, None, "absent", "partial")

    # End-to-end rollup never treats a shift with missing counters as 0.
    state = tmp_path / "batch_state"
    tasks = state / "tasks"
    _write_task_json(
        tasks / "turn-sol-complete.json",
        _shift_record("turn-sol-complete", "a" * 32, stream="epic:11254", agent="codex", model="gpt-6.2-sol",
                      usage={"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 100}),
    )
    _write_task_json(
        tasks / "turn-sol-missing.json",
        _shift_record("turn-sol-missing", "b" * 32, stream="epic:11254", agent="codex", model="gpt-6.2-sol",
                      started_at="2026-12-17T11:00:00+00:00", finished_at="2026-12-17T12:00:00+00:00", usage=None),
    )
    section = csr.build_coordinator_shifts(
        state, until=datetime(2026, 12, 18, 6, 0, tzinfo=UTC), report_day="2026-12-17",
        expected_streams=[csr.ExpectedStream("epic:11254", "Machinery")],
    )
    sol_input = section["by_coordinator_family"]["sol"]["tokens"]["input_tokens"]
    assert sol_input["total"] is None and sol_input["known_sum"] == 1000
    assert (sol_input["denominator"], sol_input["known"], sol_input["unknown"], sol_input["complete"]) == (2, 1, 1, False)


def test_coordinator_shifts_utc_boundaries_duplicate_receipts_and_receipt_states(
    tmp_path: Path,
) -> None:
    """Defect class: shifted UTC offsets misassigned across day boundaries, duplicated/replayed receipts
    double-counted or conflicting silently, or expected/failed/current/ambiguous states collapsed."""
    from lu_machinery.telemetry import coordinator_shift_report as csr

    state = tmp_path / "batch_state"
    tasks = state / "tasks"
    archive = tasks / "archive"
    expected = [
        csr.ExpectedStream("epic:11254", "Machinery"),
        csr.ExpectedStream("epic:7994", "A1 lessons"),
        csr.ExpectedStream("epic:2836", "Folk"),
    ]
    # Shifted UTC boundary: 2026-12-18T01:30:00+02:00 == 2026-12-17T23:30:00Z -> IN day 2026-12-17,
    # even when it finishes across UTC midnight on 2026-12-18T00:15:00Z.
    in_day_shifted = _shift_record(
        "turn-in-shifted", "a" * 32, stream="epic:11254", agent="codex", model="gpt-6.2-sol",
        started_at="2026-12-18T01:30:00+02:00", finished_at="2026-12-18T00:15:00+00:00",
        usage={"input_tokens": 2000, "cached_input_tokens": 500, "output_tokens": 100},
    )
    _write_task_json(tasks / "turn-in-shifted.json", in_day_shifted)
    # Identical replayed receipt in archive -> must collapse once, never double-count tokens.
    _write_task_json(archive / "turn-in-shifted.20261218T001600Z.archived.json", in_day_shifted)

    # Shifted UTC boundary: 2026-12-17T22:30:00-02:00 == 2026-12-18T00:30:00Z -> OUTSIDE day 2026-12-17.
    _write_task_json(
        tasks / "turn-next-day-shifted.json",
        _shift_record(
            "turn-next-day-shifted", "b" * 32, stream="epic:11254", agent="codex", model="gpt-6.2-sol",
            started_at="2026-12-17T22:30:00-02:00", finished_at="2026-12-17T23:30:00-02:00",
            usage={"input_tokens": 9_000_000, "cached_input_tokens": 0, "output_tokens": 9000},
        ),
    )
    # Prior day boundary: started 2026-12-16T23:59:59Z -> OUTSIDE day 2026-12-17 (anchored to 2026-12-16).
    _write_task_json(
        tasks / "turn-prev-day.json",
        _shift_record(
            "turn-prev-day", "c" * 32, stream="epic:11254", agent="codex", model="gpt-6.2-sol",
            started_at="2026-12-16T23:59:59+00:00", finished_at="2026-12-17T00:45:00+00:00",
            usage={"input_tokens": 8_000_000, "cached_input_tokens": 0, "output_tokens": 8000},
        ),
    )
    # Conflicting duplicate receipts for the same (task_id, run_nonce) -> ambiguous, tokens None.
    _write_task_json(
        tasks / "turn-conflict.json",
        _shift_record(
            "turn-conflict", "d" * 32, stream="epic:11254", agent="claude", model="claude-opus-5-5",
            started_at="2026-12-17T06:00:00+00:00", finished_at="2026-12-17T07:00:00+00:00",
            usage={"input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 50},
        ),
    )
    _write_task_json(
        archive / "turn-conflict.20261217T070100Z.archived.json",
        _shift_record(
            "turn-conflict", "d" * 32, stream="epic:11254", agent="claude", model="claude-opus-5-5",
            started_at="2026-12-17T06:00:00+00:00", finished_at="2026-12-17T07:00:00+00:00",
            usage={"input_tokens": 999, "cache_read_input_tokens": 1000, "output_tokens": 50},
        ),
    )
    # Current (active) shift on epic:7994.
    _write_task_json(
        tasks / "turn-running.json",
        _shift_record(
            "turn-running", "e" * 32, stream="epic:7994", agent="agy", model="gemini-4-neon-high",
            status="running", started_at="2026-12-17T20:00:00+00:00", finished_at=None,
        ),
    )
    # Failed shift on epic:7994 (missing handoff receipt).
    _write_task_json(
        tasks / "turn-failed.json",
        _shift_record(
            "turn-failed", "f" * 32, stream="epic:7994", agent="claude", model="claude-opus-5-5",
            status="no_deliverable", started_at="2026-12-17T10:00:00+00:00", finished_at="2026-12-17T11:00:00+00:00",
            usage={"input_tokens": 500, "cache_read_input_tokens": 500, "output_tokens": 100},
            extra={"no_deliverable_reason": "orchestrator_handoff_receipt_missing"},
        ),
    )
    # Corrupt task file -> counted as unreadable, inventory marked incomplete.
    (tasks / "turn-corrupt.json").write_text("{truncated", encoding="utf-8")

    first = csr.build_coordinator_shifts(
        state, until=datetime(2026, 12, 18, 6, 0, tzinfo=UTC), report_day="2026-12-17",
        expected_streams=expected,
    )
    replay = csr.build_coordinator_shifts(
        state, until=datetime(2026, 12, 18, 6, 0, tzinfo=UTC), report_day="2026-12-17",
        expected_streams=expected,
    )
    assert first == replay  # replay-safe determinism
    assert first["delivery_idempotency_key"] == "coordinator-shift-report-2026-12-17"

    denom = first["denominator"]
    assert denom["recorded_shifts"] == 4
    assert denom["unreported_expected_streams"] == 1  # epic:2836 had no shifts
    assert denom["total_shifts"] == 5
    assert denom["duplicate_receipts_collapsed"] == 1
    assert denom["unreadable_task_records"] == 1
    assert denom["complete"] is False
    assert denom["by_receipt_state"] == {
        "final": 1, "current": 1, "failed": 1, "unreported": 1, "ambiguous": 1,
    }
    by_id = {row["task_id"]: row for row in first["shifts"]}
    assert set(by_id) == {"turn-in-shifted", "turn-conflict", "turn-running", "turn-failed", None}
    assert by_id["turn-in-shifted"]["tokens"]["input_tokens"] == 2000
    assert by_id["turn-conflict"]["receipt_state"] == "ambiguous"
    assert by_id["turn-conflict"]["ambiguity_reason"] == "conflicting_duplicate_receipts"
    assert by_id["turn-conflict"]["tokens"]["input_tokens"] is None
    assert by_id["turn-running"]["receipt_state"] == "current"
    assert by_id["turn-failed"]["receipt_state"] == "failed"
    assert by_id[None]["stream"] == "epic:2836" and by_id[None]["receipt_state"] == "unreported"

    # Settling turn-running across midnight on 2026-12-18 keeps it anchored to 2026-12-17 (no vanish on replay).
    _write_task_json(
        tasks / "turn-running.json",
        _shift_record(
            "turn-running", "e" * 32, stream="epic:7994", agent="agy", model="gemini-4-neon-high",
            status="done", started_at="2026-12-17T20:00:00+00:00", finished_at="2026-12-18T01:15:00+00:00",
            usage={"input_tokens": 100, "cache_read_tokens": 200, "output_tokens": 50},
        ),
    )
    settled_replay = csr.build_coordinator_shifts(
        state, until=datetime(2026, 12, 18, 6, 0, tzinfo=UTC), report_day="2026-12-17",
        expected_streams=expected,
    )
    assert settled_replay["denominator"]["recorded_shifts"] == 4
    assert settled_replay["denominator"]["by_receipt_state"] == {
        "final": 2, "current": 0, "failed": 1, "unreported": 1, "ambiguous": 1,
    }
    settled_by_id = {row["task_id"]: row for row in settled_replay["shifts"]}
    assert settled_by_id["turn-running"]["receipt_state"] == "final"
    next_day = csr.build_coordinator_shifts(
        state, until=datetime(2026, 12, 19, 6, 0, tzinfo=UTC), report_day="2026-12-18",
        expected_streams=expected,
    )
    assert "turn-running" not in {row["task_id"] for row in next_day["shifts"]}


def test_coordinator_shifts_compare_output_vs_cost_across_families_and_label_unavailable_sources(
    batch_state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: shift output metrics omitted from Sol/Opus/Neon comparison, Fleet Comms missed reports or
    repeated blockers miscounted, or unavailable sources reported as zero instead of unknown."""
    from lu_machinery.telemetry import coordinator_shift_report as csr

    tasks = batch_state / "tasks"
    expected = [
        csr.ExpectedStream("epic:11254", "Machinery", silence_minutes=60),
        csr.ExpectedStream("epic:7994", "A1 lessons", silence_minutes=60),
        csr.ExpectedStream("epic:2836", "Folk", silence_minutes=60),
    ]
    # Shift day = 2026-11-28 (latest completed UTC day before NOW = 2026-11-29T06:00Z).
    _write_task_json(
        tasks / "turn-sol-day.json",
        _shift_record(
            "turn-sol-day", "a" * 32, stream="epic:11254", agent="codex", model="gpt-6.2-sol",
            started_at="2026-11-28T08:00:00+00:00", finished_at="2026-11-28T10:10:00+00:00",
            usage={"input_tokens": 400_000_000, "cached_input_tokens": 380_000_000, "output_tokens": 300_000},
        ),
    )
    _write_task_json(
        tasks / "turn-opus-day.json",
        _shift_record(
            "turn-opus-day", "b" * 32, stream="epic:7994", agent="claude", model="claude-opus-5-5",
            started_at="2026-11-28T08:00:00+00:00", finished_at="2026-11-28T10:00:00+00:00",
            usage={"input_tokens": 100_000, "cache_creation_input_tokens": 400_000,
                   "cache_read_input_tokens": 30_000_000, "output_tokens": 120_000},
        ),
    )
    _write_task_json(
        tasks / "turn-neon-day.json",
        _shift_record(
            "turn-neon-day", "c" * 32, stream="epic:2836", agent="agy", model="gemini-4-neon-high",
            started_at="2026-11-28T08:00:00+00:00", finished_at="2026-11-28T09:30:00+00:00",
            usage={"input_tokens": 200_000, "cache_read_tokens": 3_000_000, "output_tokens": 40_000, "thinking_tokens": 10_000},
        ),
    )
    # Child deliveries for Sol (2 PRs) and Opus (1 PR); Neon lands 1 non-PR result via coordinator-report.v1.
    for task_id, nonce, parent_id, parent_nonce, stream, pr in (
        ("w-sol-1", "1" * 32, "turn-sol-day", "a" * 32, "epic:11254", 701),
        ("w-sol-2", "2" * 32, "turn-sol-day", "a" * 32, "epic:11254", 702),
        ("w-opus-1", "3" * 32, "turn-opus-day", "b" * 32, "epic:7994", 703),
    ):
        _write_task_json(
            tasks / f"{task_id}.json",
            {
                "schema_version": 2, "task_id": task_id, "run_nonce": nonce,
                "agent": "codex", "model": "gpt-6.2-sol", "mode": "workspace-write", "status": "done",
                "parent_task_id": parent_id, "parent_run_nonce": parent_nonce, "parent_stream": stream,
                "repo": "pub", "delivery_pr": f"example-org/pub#{pr}", "delivery_merge_sha": "e" * 40,
                "started_at": "2026-11-28T08:10:00+00:00", "finished_at": "2026-11-28T09:00:00+00:00",
            },
        )
    # Review round telemetry: Sol PRs 701 & 702 approved (rounds 2 & 4 -> mean 3.0); Opus PR 703 approved (round 1);
    # PR 704 has only CHANGES_REQUESTED (no approval on record) -> must stay unknown, never counted as approval round.
    rev_events = [
        (datetime(2026, 11, 28, 8, 50, tzinfo=UTC), emit_mod.review_round_event(
            {"task_id": f"rev-{pr}", "run_nonce": f"r{pr}", "repo": "pub"},
            pr=pr, reviewed_sha=f"{pr:040x}", review_round=rnd, verdict=verdict,
            now=datetime(2026, 11, 28, 8, 50, tzinfo=UTC), repos=REPOS,
        ))
        for pr, rnd, verdict in (
            (701, 2, "APPROVED"),
            (702, 4, "APPROVED"),
            (703, 1, "APPROVED"),
            (704, 2, "CHANGES_REQUESTED"),
        )
    ]
    _write(batch_state, rev_events)
    unapproved_index, _, _ = csr._review_rounds_index([ev for _at, ev in rev_events], None, REPOS)
    assert ("pub", 704) not in unapproved_index and unapproved_index[("pub", 703)] == 1

    # First run WITHOUT Fleet Comms DB -> owner_visible_results_landed, missed_reports, repeated_blockers and
    # owner_corrections MUST all be unknown (None), while prs_merged remains known from task records.
    no_comms = _report(batch_state, coordinator_expected_streams=expected)["result"]["coordinator_shifts"]
    assert no_comms["report_day"] == "2026-11-28"
    assert no_comms["sources"]["coordinator_reports"]["available"] is False
    assert no_comms["sources"]["owner_corrections"] == {"available": False, "reason": "no_recorded_source"}
    assert no_comms["totals"]["output"]["owner_visible_results_landed"]["total"] is None
    assert no_comms["totals"]["output"]["owner_visible_results_landed"]["complete"] is False
    assert no_comms["by_coordinator_family"]["neon"]["output"]["owner_visible_results_landed"]["total"] is None
    assert no_comms["by_coordinator_family"]["sol"]["output"]["prs_merged"]["total"] == 2
    for row in no_comms["shifts"]:
        assert row["output"]["owner_visible_results_landed"] is None
        assert row["output"]["missed_reports"] is None
        assert row["output"]["repeated_blockers"] is None
        assert row["output"]["owner_corrections"] is None

    # Now seed real local Fleet Comms SQLite + ArtifactStore reports for the shifts.
    _seed_fleet_comms_reports(
        batch_state,
        [
            # Sol sends 0 reports across 130 minutes -> 2 missed 60-min intervals.
            # Opus sends on-time reports at 08:50 and 09:40 -> 0 missed, 1 repeated blocker, 2 landed items.
            ("turn-opus-day", "2026-11-28T08:50:00+00:00", {
                "schema": "coordinator-report.v1", "landed": "PR #703 merged",
                "moving": "Tracking release", "stuck": "CI queue stalled", "need": "",
            }),
            ("turn-opus-day", "2026-11-28T09:40:00+00:00", {
                "schema": "coordinator-report.v1", "landed": ["PR #703 merged", "Published daily release"],
                "moving": "Wrapping shift", "stuck": "CI queue stalled", "need": "",
            }),
            # Neon sends 1 on-time report at 08:50 across 90 minutes -> 0 missed, 1 non-PR landed item.
            ("turn-neon-day", "2026-11-28T08:50:00+00:00", {
                "schema": "coordinator-report.v1", "landed": "Verified folk lesson plan",
                "moving": "Idle", "stuck": "none", "need": "",
            }),
        ],
    )

    doc = _report(batch_state, coordinator_expected_streams=expected)
    sec = doc["result"]["coordinator_shifts"]
    assert sec["sources"]["coordinator_reports"] == {"available": True, "reason": None}
    assert sec["sources"]["owner_corrections"] == {"available": False, "reason": "no_recorded_source"}

    fams = sec["by_coordinator_family"]
    assert set(fams) == {"sol", "opus", "neon"}
    assert fams["sol"]["tokens"]["input_tokens"]["total"] == 400_000_000
    assert fams["sol"]["output"]["prs_merged"]["total"] == 2
    assert fams["sol"]["output"]["owner_visible_results_landed"]["total"] == 2
    assert fams["sol"]["output"]["review_rounds_to_approval"]["mean"] == 3.0
    assert fams["sol"]["output"]["missed_reports"]["total"] == 2
    assert fams["sol"]["output"]["repeated_blockers"]["total"] == 0
    assert fams["sol"]["output"]["owner_corrections"]["total"] is None

    assert fams["opus"]["tokens"]["input_tokens"]["total"] == 30_500_000
    assert fams["opus"]["output"]["prs_merged"]["total"] == 1
    assert fams["opus"]["output"]["owner_visible_results_landed"]["total"] == 2
    assert fams["opus"]["output"]["review_rounds_to_approval"]["mean"] == 1.0
    assert fams["opus"]["output"]["missed_reports"]["total"] == 0
    assert fams["opus"]["output"]["repeated_blockers"]["total"] == 1

    assert fams["neon"]["tokens"]["input_tokens"]["total"] == 3_200_000
    assert fams["neon"]["output"]["prs_merged"]["total"] == 0
    assert fams["neon"]["output"]["owner_visible_results_landed"]["total"] == 1
    assert fams["neon"]["output"]["review_rounds_to_approval"]["mean"] is None
    assert fams["neon"]["output"]["missed_reports"]["total"] == 0
    assert fams["neon"]["output"]["repeated_blockers"]["total"] == 0

    text = process_report.render_text(doc)
    assert "Coordinator shifts (2026-11-28 UTC" in text
    assert "By coordinator family (Sol vs Opus vs Neon):" in text
    assert "owner_corrections (no_recorded_source)" in text

    # CLI entry point supports --coordinator-day and rejects malformed dates with exit 2.
    monkeypatch.setattr(process_report, "_model_stats_rows", lambda _root: _stable_rows())
    monkeypatch.setattr(process_report, "_first_pass", lambda _root, _inputs, until: _stable_first_pass(until))
    monkeypatch.setattr(query, "open_read", lambda root, caller, **kwargs: query._Read(
        root, caller, repos=REPOS, limits=None, today=NOW, **kwargs))
    assert process_report.main([
        "--scope", "all", "--batch-state", str(batch_state), "--coordinator-day", "2026-11-28", "--json",
    ]) == 0
    cli_doc = json.loads(capsys.readouterr().out)
    assert cli_doc["result"]["coordinator_shifts"]["report_day"] == "2026-11-28"
    assert cli_doc["result"]["coordinator_shifts"]["denominator"]["recorded_shifts"] == 3
    assert process_report.main([
        "--scope", "all", "--batch-state", str(batch_state), "--coordinator-day", "not-a-date",
    ]) == 2
    capsys.readouterr()


def test_coordinator_shifts_report_recorded_cpu_and_peak_memory_per_shift_and_family(batch_state: Path) -> None:
    """Defect class: a shift's recorded CPU time or peak memory missing from the report, peaks of separate shifts
    added up, or a child worker's usage counted for its coordinator."""
    tasks = batch_state / "tasks"
    for name, nonce, hour, cpu, peak in (("one", "a", 8, 90_000_000, 3 * 2**30), ("two", "b", 11, 0, 2**30)):
        _write_task_json(tasks / f"turn-{name}.json", _shift_record(
            f"turn-{name}", nonce * 32, stream="epic:11254", agent="codex", model="gpt-6.2-sol",
            started_at=f"2026-12-17T{hour:02}:00:00+00:00", finished_at=f"2026-12-17T{hour + 1:02}:00:00+00:00",
            extra={"worker_cpu_usage_usec": cpu, "worker_memory_peak_bytes": peak}))
    _write_task_json(tasks / "child.json", {
        "schema_version": 2, "task_id": "child", "run_nonce": "1" * 32, "agent": "codex", "model": "gpt-6.2-sol",
        "status": "done", "parent_task_id": "turn-one", "parent_run_nonce": "a" * 32,
        "started_at": "2026-12-17T08:10:00+00:00", "finished_at": "2026-12-17T08:20:00+00:00",
        "worker_cpu_usage_usec": 10**12, "worker_memory_peak_bytes": 2**40})

    doc = _report(batch_state, coordinator_day="2026-12-17", coordinator_expected_streams=[])
    section = doc["result"]["coordinator_shifts"]
    assert {row["task_id"]: row["resources"] for row in section["shifts"]} == {
        "turn-one": {"cpu_time_usec": 90_000_000, "peak_memory_bytes": 3 * 2**30},
        "turn-two": {"cpu_time_usec": 0, "peak_memory_bytes": 2**30},  # a recorded zero is known
    }
    for block in (section["totals"], section["by_coordinator_family"]["sol"]):
        cpu_time, memory = block["resources"]["cpu_time_usec"], block["resources"]["peak_memory_bytes"]
        assert (cpu_time["total"], cpu_time["complete"]) == (90_000_000, True)
        assert (memory["max"], memory["complete"]) == (3 * 2**30, True)
    text = process_report.render_text(doc)
    assert "90.0s" in text and "3,072MiB" in text


def test_coordinator_shifts_without_recorded_cpu_or_memory_are_unknown_never_zero(
        batch_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: an older record without the counters, or a corrupt counter, reads as zero or as a complete
    family figure, or a public caller's stub reads task records."""
    from lu_machinery.telemetry import coordinator_shift_report as csr

    tasks = batch_state / "tasks"
    for name, nonce, extra in (
        ("measured", "a", {"worker_cpu_usage_usec": 5_000_000, "worker_memory_peak_bytes": 2**30}),
        ("older", "b", {}),
        ("corrupt", "c", {"worker_cpu_usage_usec": -1, "worker_memory_peak_bytes": "1024"}),
    ):
        _write_task_json(tasks / f"{name}.json", _shift_record(
            name, nonce * 32, stream="epic:7994", agent="claude", model="claude-opus-5-5", extra=extra))
    expected = [csr.ExpectedStream("epic:7994", "A1 lessons"), csr.ExpectedStream("epic:2836", "Folk")]
    doc = _report(batch_state, coordinator_day="2026-12-17", coordinator_expected_streams=expected)
    section = doc["result"]["coordinator_shifts"]
    unknown = {"cpu_time_usec": None, "peak_memory_bytes": None}
    resources = {row["task_id"]: row["resources"] for row in section["shifts"]}
    assert resources["older"] == resources["corrupt"] == resources[None] == unknown  # None: the unreported stream
    opus = section["by_coordinator_family"]["opus"]["resources"]
    cpu_time, memory = opus["cpu_time_usec"], opus["peak_memory_bytes"]
    assert (cpu_time["total"], cpu_time["known_sum"], cpu_time["known"], cpu_time["unknown"]) == (None, 5_000_000, 1, 2)
    assert (memory["max"], memory["known_max"], memory["known"], memory["unknown"]) == (None, 2**30, 1, 2)
    neon = section["by_coordinator_family"]["neon"]["resources"]
    assert (neon["cpu_time_usec"]["total"], neon["peak_memory_bytes"]["max"]) == (None, None)

    def refuse(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("a public caller read task records")

    monkeypatch.setattr(csr, "_load_task_store", refuse)
    public = _report(batch_state, query.PUBLIC_CALLER, coordinator_day="2026-12-17")["result"]["coordinator_shifts"]
    assert public == csr.withheld("trusted_scope_only", report_day=date(2026, 12, 17))


def test_coordinator_shift_delivery_idempotency_key_avoids_opsec_host_port_match(
    batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: coordinator_shifts.delivery_idempotency_key uses a `<label>:<digits>` shape that triggers
    the OPSEC scanner's `host-port` finding in public process-report responses."""
    from contextlib import asynccontextmanager
    from datetime import date

    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.opsec_scan import scan_body, scan_text
    from lu_machinery.api.product_contribution import ProductContribution
    from lu_machinery.telemetry import coordinator_shift_report as csr
    from tests.api.test_telemetry_query_api import _confirm_fixture_repos

    day = date(2026, 12, 18)
    key = csr.delivery_idempotency_key(day)
    assert key == "coordinator-shift-report-2026-12-18"
    assert scan_text(
        key,
        operation="GET /api/telemetry/v1/process-report",
        field_path="body.result.coordinator_shifts.delivery_idempotency_key",
    ) == []

    withheld_stub = csr.withheld("trusted_scope_only", report_day=day)
    assert withheld_stub["delivery_idempotency_key"] == key
    assert scan_body(withheld_stub, operation="GET /api/telemetry/v1/process-report") == []

    unavailable = csr.build_coordinator_shifts(
        tmp_path / "missing-batch-state",
        until=datetime(2026, 12, 19, 6, 0, tzinfo=UTC),
        report_day=day,
        expected_streams=[csr.ExpectedStream("epic:9999", "Synthetic stream")],
    )
    assert unavailable["delivery_idempotency_key"] == key
    assert scan_body(unavailable, operation="GET /api/telemetry/v1/process-report") == []

    tasks = batch_state / "tasks"
    _write_task_json(
        tasks / "turn-opsec-check.json",
        _shift_record(
            "turn-opsec-check", "a" * 32, stream="epic:9999", agent="codex", model="gpt-6.2-sol",
            started_at="2026-12-18T08:00:00+00:00", finished_at="2026-12-18T09:00:00+00:00",
            usage={"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50},
        ),
    )
    populated = csr.build_coordinator_shifts(
        batch_state,
        until=datetime(2026, 12, 19, 6, 0, tzinfo=UTC),
        report_day=day,
        expected_streams=[csr.ExpectedStream("epic:9999", "Synthetic stream")],
    )
    assert populated["delivery_idempotency_key"] == key
    assert scan_body(populated, operation="GET /api/telemetry/v1/process-report") == []
    assert scan_text(
        "\n".join(csr.render_coordinator_shifts(populated)),
        operation="GET /api/telemetry/v1/process-report",
    ) == []

    public_doc = _report(batch_state, query.PUBLIC_CALLER, coordinator_day="2026-12-18")
    assert public_doc["result"]["coordinator_shifts"]["delivery_idempotency_key"] == key
    assert scan_body(public_doc, operation="GET /api/telemetry/v1/process-report") == []

    @asynccontextmanager
    async def no_lifespan(_app: Any) -> Any:
        yield

    context = fixture_context(tmp_path / "route-opsec")
    fixtures.build(context.roots.batch_state_dir.parent, NOW)
    _confirm_fixture_repos(context, monkeypatch)
    app = create_app(context, lifespan=no_lifespan, product=ProductContribution())
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("203.0.113.9", 50000)) as client:
        response = client.get("/api/telemetry/v1/process-report")
    assert response.status_code == 200
    route_body = response.json()
    assert route_body["result"]["coordinator_shifts"]["delivery_idempotency_key"] == "coordinator-shift-report-2026-11-28"
    assert scan_body(route_body, operation="GET /api/telemetry/v1/process-report") == []


def test_lead_time_joins_unique_opened_pr_when_task_settled_before_merge(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: lead time is reported as unknown when a workspace-write task opened a PR and settled before
    merge (delivery_prs null, opened_prs recorded), or guesses when multiple openers claim the same PR."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    root = tmp_path / "batch_state"
    root.mkdir()
    events: list[tuple[datetime, dict[str, Any]]] = []

    def land(pr: int, merged: datetime) -> None:
        events.append((merged, emit_mod.pr_landed_event(
            repo="pub", visibility="public", pr=pr, head_sha=f"{pr:040x}",
            merged_at=_gh(merged), timeline=None, attempts=None, now=merged,
        )))

    def settle(task_id: str, nonce: str, at: datetime, *, requested_at: datetime | None,
               opened_prs: list[str] | None = None, delivery_prs: list[str] | None = None) -> None:
        record: dict[str, Any] = {
            "task_id": task_id, "run_nonce": nonce, "status": "done", "mode": "workspace-write", "repo": "pub",
        }
        if requested_at is not None:
            record["requested_at"] = requested_at.isoformat()
        if opened_prs is not None:
            record["opened_prs"] = opened_prs
        if delivery_prs is not None:
            record["delivery_prs"] = delivery_prs
            record["delivery_pr"] = delivery_prs[0]
        events.append((at, emit_mod.settlement_event(record, now=at, repos=REPOS)))

    # 1. Unique workspace-write opener settled before merge (delivery_prs=None, opened_prs=[501]): known (2h).
    t1_merged = THIS_WEEK + timedelta(hours=4)
    settle("opener-501", "n1", t1_merged - timedelta(hours=1),
           requested_at=t1_merged - timedelta(hours=2), opened_prs=["example-org/pub#501"])
    land(501, t1_merged)

    # 2. Ambiguous multiple openers for PR 502 with no delivery_prs: must stay unknown, never guess.
    t2_merged = THIS_WEEK + timedelta(hours=5)
    settle("opener-502-a", "n2a", t2_merged - timedelta(hours=2),
           requested_at=t2_merged - timedelta(hours=3), opened_prs=["example-org/pub#502"])
    settle("opener-502-b", "n2b", t2_merged - timedelta(hours=1),
           requested_at=t2_merged - timedelta(hours=2), opened_prs=["example-org/pub#502"])
    land(502, t2_merged)

    # 3. Both an earlier opener and a later delivering run exist for PR 503: delivery_prs wins (1h, not 4h).
    t3_merged = THIS_WEEK + timedelta(hours=6)
    settle("opener-503", "n3a", t3_merged - timedelta(hours=3),
           requested_at=t3_merged - timedelta(hours=4), opened_prs=["example-org/pub#503"])
    settle("deliverer-503", "n3b", t3_merged - timedelta(minutes=1),
           requested_at=t3_merged - timedelta(hours=1), delivery_prs=["example-org/pub#503"])
    land(503, t3_merged)

    # 4. Unique opener without requested_at for PR 504: must stay unknown.
    t4_merged = THIS_WEEK + timedelta(hours=7)
    settle("opener-504", "n4", t4_merged - timedelta(hours=1),
           requested_at=None, opened_prs=["example-org/pub#504"])
    land(504, t4_merged)

    _write(root, events)
    doc = _report(root)
    lead = _metric(doc, "lead_time_p50_s")["this_week"]
    assert (lead["denominator"], lead["known"], lead["unknown"]) == (4, 2, 2)
    # Known durations are 1h (3600s) for PR 503 (delivery_prs wins over 4h opener) and 2h (7200s) for PR 501.
    assert lead["value"] == 3600.0
    assert lead["detail"]["p95_s"] == 7200.0


def test_delivered_findings_distinguish_heads_and_unchecked_labels(
        batch_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: repeated publications become later findings or a contest, stale run or diff counts as real."""
    from lu_machinery.review import first_pass_report as fp

    monkeypatch.setattr(fp.msr, "fleet_catalog", lambda: REPOS)
    inputs = fp.read_first_pass_inputs(batch_state, rows=_stable_rows)
    inputs.publication_counts.clear()
    inputs.outcome_counts.clear()
    started = LAST_WEEK - timedelta(hours=1)
    for task, head, at, ids in (
        ("first", "a" * 40, LAST_WEEK, ("a", "b")),
        ("same", "a" * 40, LAST_WEEK, ("c",)),
        ("later", "b" * 40, THIS_WEEK - timedelta(hours=1), ("d", "e", "f", "g")),
    ):
        pub = {"task_id": task, "repository": "example-org/pub", "pr": 300, "head": head,
               "verdict": "CHANGES_REQUESTED", "published_at": at.isoformat()}
        inputs.publications[task] = [pub, pub.copy()]
        key = fp.msr.publication_key(pub)
        inputs.outcome_requirements[(*key[:4], started)] = ids
        for fid in ids:
            finding = (*key[:3], fid, head, started)
            if fid == "g":
                inputs.resolutions[finding] = {"outcome": "confirmed", "recorded_at": THIS_WEEK}
                inputs.labels[(*finding[:-1], started - WEEK_AGO)] = ("model", "fixed", THIS_WEEK)
            else:
                label = {"a": "fixed", "b": "wrong", "c": "invented"}.get(fid, "fixed")
                inputs.labels[finding] = ("model", label, NOW if fid == "e" else THIS_WEEK)
            if fid == "f":
                inputs.contests[finding] = THIS_WEEK
    # A later approval can carry findings even when there are no blocking IDs.
    inputs.publications["approved"] = [{"task_id": "approved", "repository": "example-org/pub",
                                      "pr": 300, "head": f"{300:040x}", "verdict": "APPROVED",
                                      "published_at": (THIS_WEEK - timedelta(minutes=10)).isoformat()}]
    rows = [*inputs.rows[0], {"role": "review", "repo": "pub", "pr": 300, "task_id": "approved",
                              "pinned_head": f"{300:040x}", "review": {"priorities": {"P2": 1}}}]

    document = _report(batch_state, first_pass=None, model_stats=lambda: replace(inputs, rows=(rows, {})))
    later = _metric(document, "later_round_findings")["this_week"]
    assert (later["detail"]["numerator"], later["denominator"], later["unknown"]) == (1, 8, 7)
    assert later["detail"]["findings"] == 5
    real = _metric(document, "confirmed_real_share")["this_week"]
    assert (real["detail"]["numerator"], real["denominator"], real["unknown"], real["value"]) == (2, 8, 4, 0.5)
    assert real["detail"]["prs_without_counts"] == 7


def test_rework_tracks_named_repairs_and_reverts_only_within_fourteen_days(
        batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a foreign reference, stale history, late fix or immature merge is counted as a known outcome."""
    import subprocess

    from lu_machinery.orchestration import fleet_repos
    from lu_machinery.review import first_pass_report as fp

    repo = tmp_path / "history"
    repo.mkdir()

    def git(*args: str, at: datetime = NOW) -> str:
        env = dict(os.environ, GIT_AUTHOR_DATE=at.isoformat(), GIT_COMMITTER_DATE=at.isoformat())
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        *args], cwd=repo, env=env, text=True, timeout=10).strip()

    git("init", "--quiet", "-b", "main")
    mature = THIS_WEEK - 2 * WEEK_AGO
    events: list[tuple[datetime, dict[str, Any]]] = []
    for pr in range(10, 16):
        _delivered(events, pr, mature - timedelta(hours=1), mature)
        if pr != 15:  # no local merge evidence for this delivery
            git("commit", "--allow-empty", "-m", f"feature (#{pr})", at=mature)
    _write(batch_state, events)
    reverted = git("rev-parse", "HEAD")
    git("commit", "--allow-empty", "-m", "fix: repair PR #10 and foreign/repo#11 (#20)", at=THIS_WEEK)
    git("commit", "--allow-empty", "-m", "fix finding review-twelve:F1. (#21)", at=THIS_WEEK)
    git("commit", "--allow-empty", "-m", "fix: repair PR #200 (#26)", at=THIS_WEEK)
    git("commit", "--allow-empty", "-m", "Revert PR #13 (#22)", at=THIS_WEEK)
    git("commit", "--allow-empty", "-m", f'Revert "feature"\n\nThis reverts commit {reverted}.', at=THIS_WEEK)
    git("commit", "--allow-empty", "-m", "fix finding unpublished:F1 (#25)", at=THIS_WEEK)
    git("commit", "--allow-empty", "-m", "docs: #11 needs no fix (#24)", at=THIS_WEEK)
    git("commit", "--allow-empty", "-m", "fix #11 (#23)", at=THIS_WEEK + timedelta(seconds=1))
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setattr(fleet_repos, "resolve_fleet_repo", lambda key, **kw: (REPOS[key], repo))
    monkeypatch.setattr(fp.msr, "fleet_catalog", lambda: REPOS)
    inputs = fp.read_first_pass_inputs(batch_state, rows=_stable_rows)
    inputs.publication_counts.clear()
    inputs.publications["review-twelve"] = [
        {"task_id": "review-twelve", "repository": "example-org/pub", "pr": 12, "head": "d" * 40,
         "verdict": "CHANGES_REQUESTED", "published_at": mature.isoformat()}]
    inputs.outcome_requirements["review-twelve", "example-org/pub", 12, "d" * 40, mature] = ("F1",)
    inputs.outcome_requirements["unpublished", "example-org/pub", 11, "a" * 40, mature] = ("F1",)
    doc = _report(batch_state, first_pass=None, model_stats=lambda: inputs)
    assert doc["result"]["gaps"] == {}
    for name in ("rework_after_merge", "revert_after_merge"):
        block = _metric(doc, name)["this_week"]
        assert (block["detail"]["numerator"], block["denominator"], block["unknown"], block["value"]) == (2, 6, 1, 0.4)
        assert block["detail"]["recent"]["unknown"] == 8
        assert _metric(doc, name)["last_week"]["detail"]["recent"]["detail"]["numerator"] == 0
        assert f'lu_process_metric_value{{metric="{name}",week="this_week"}} 0.4' in process_report.render_prometheus(doc)
    assert "count=2" in process_report.render_text(doc)
    assert _metric(doc, "later_round_findings")["this_week"]["unknown"] == 8
    git("update-ref", "refs/remotes/origin/main", "HEAD~8")
    stale = _report(batch_state, first_pass=None, model_stats=lambda: inputs)
    assert _metric(stale, "rework_after_merge")["this_week"]["unknown"] == 6


def test_merge_queue_ejections_removed_with_reason_and_rework_gap_retired(batch_state: Path) -> None:
    """Defect class: a removed gap metric lingers without a recorded reason, or rework_after_merge is dropped
    when its inputs are withheld."""
    doc = _report(batch_state)
    result = doc["result"]
    metric_ids = [metric["id"] for metric in result["metrics"]]
    assert "merge_queue_ejections" not in metric_ids
    assert "rework_after_merge" in metric_ids
    assert result["gaps"] == {}
    assert "merge_queue_ejections" in result["removed_metrics"]
    assert "merge_queue_reentry_rate" in result["removed_metrics"]["merge_queue_ejections"]
    prom = process_report.render_prometheus(doc)
    assert 'metric="merge_queue_ejections"' not in prom
    assert 'lu_process_metric_value{metric="rework_after_merge"' not in prom


def _counted(root: Path, at: datetime, **dropped: int) -> None:
    """Each scope's loss counters as written at ``at``: when counting began, or the latest loss."""
    for scope in emit_mod.SCOPES:
        path = emit_mod.events_root(root) / scope / emit_mod.COUNTERS_FILE
        emit_mod._ensure_dir(path.parent)
        counters = emit_mod._zero_counters()
        counters["dropped"].update(dropped)
        emit_mod._write_counters(path, counters)
        os.utime(path, (at.timestamp(), at.timestamp()))


def test_daily_false_failures_and_refused_starts_are_counted_by_day(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: merged work recorded as failed goes unseen, or a failure whose work did not land counts as false;
    a start submitted again and again counts as that many jobs."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    root = tmp_path / "batch_state"
    root.mkdir()
    events: list[tuple[datetime, dict[str, Any]]] = []
    merged = THIS_WEEK + timedelta(hours=2)
    for pr in (601, 602):
        events.append((merged, emit_mod.pr_landed_event(
            repo="pub", visibility="public", pr=pr, head_sha=f"{pr:040x}", merged_at=_gh(merged), timeline=None,
            attempts=None, now=merged)))

    def settle(task_id: str, status: str, at: datetime, *prs: int, **fields: Any) -> None:
        record = {"task_id": task_id, "run_nonce": "n1", "status": status, "mode": "workspace-write", "repo": "pub",
                  "opened_prs": [f"example-org/pub#{pr}" for pr in prs], **fields}
        events.append((at, emit_mod.settlement_event(record, now=at, repos=REPOS)))

    after, before = merged + timedelta(minutes=5), merged - timedelta(minutes=5)
    settle("false-failure", "failed", after, 601)
    settle("false-no-deliverable", "no_deliverable", after, 601, 602)
    settle("part-merged", "failed", after, 601, 699)
    settle("merged-by-a-successor", "timeout", before, 602)
    settle("really-failed", "failed", after, 699)
    settle("delivered", "done", after, 601)
    settle("reader", "failed", after, mode="read-only")
    for attempt in range(3):
        settle(f"refused-{attempt}", "failed", after, requested_task_id="wants-a-slot",
               never_started_reason="admission_capacity", refusal_reason="host_capacity")
    settle("refused-setup", "failed", after, never_started_reason="setup_refusal")
    settle("today", "failed", NOW, 601)
    # It merged, but the closeout that records when has not run: that can also have been after the end.
    settle("merge-time-unknown", "timeout", after, 603, delivery_prs=["example-org/pub#603"])
    settle("finished-another-tasks-pr", "timeout", after, delivery_prs=["example-org/pub#601"])
    settle("a-week-ago", "done", NOW - timedelta(days=7))
    _write(root, events)
    _counted(root, LAST_WEEK)

    document = _report(root)
    days = {row["day"]: row for row in document["result"]["daily_outcomes"]}
    assert len(days) == 7 and max(days) == (NOW - timedelta(days=1)).date().isoformat()  # today is not over
    assert days.pop((NOW - timedelta(days=7)).date().isoformat())["write_runs"] == 1
    assert days.pop(merged.date().isoformat()) == {
        "day": merged.date().isoformat(), "complete": False, "write_runs": 8, "not_done": 7, "false_failures": 2,
        "merged_part_or_later": 3, "refused_starts": 4, "refused_jobs": 2, "refused_by_reason": {"host_capacity": 3, "setup_refusal": 1}}
    assert not any(row["write_runs"] or row["refused_starts"] for row in days.values())
    assert "2 false failures of 7 not done (8 write runs; 3 more merged in part or later); 4 refused starts of 2 jobs" in (
        process_report.render_text(document))


@pytest.mark.parametrize("merge_offset_minutes", [-1, 0, 1])
def test_verified_merge_time_counts_before_closeout(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, merge_offset_minutes: int) -> None:
    """Defect class: a verified delivery loses its merge time while closeout is deferred."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    settled = THIS_WEEK
    pr_ref = "example-org/pub#601"
    record = {"task_id": "deferred", "run_nonce": "n1", "status": "timeout", "mode": "workspace-write", "repo": "pub",
              "opened_prs": [pr_ref], "delivery_prs": [pr_ref],
              "delivery_pr_merged_at": {pr_ref: _gh(settled + timedelta(minutes=merge_offset_minutes))}}
    _write(tmp_path, [(settled, emit_mod.settlement_event(record, now=settled, repos=REPOS))])
    _counted(tmp_path, LAST_WEEK)
    row = next(row for row in _report(tmp_path)["result"]["daily_outcomes"] if row["day"] == settled.date().isoformat())
    assert (row["complete"], row["false_failures"], row["merged_part_or_later"]) == (
        True, int(merge_offset_minutes <= 0), int(merge_offset_minutes > 0))


def test_settlement_merge_times_only_identify_verified_prs_in_its_repository() -> None:
    """Defect class: a settlement attributes a foreign, unverified or malformed merge to its own repository."""
    verified, missing, foreign = "Example-Org/pub#41", "Example-Org/pub#42", "Example-Org/priv#43"
    merged = "2026-11-30T10:00:00.123456Z"
    record = {"task_id": "deferred", "run_nonce": "n1", "status": "timeout", "repo": "pub",
              "delivery_prs": [verified, missing], "delivery_pr_merged_at": {
                  verified: merged, missing: "unknown", foreign: merged, "Example-Org/pub#44": merged}}
    event = emit_mod.settlement_event(record, repos=REPOS)
    assert event["delivery_merges"] == [{"pr": 41, "merged_at": "2026-11-30T10:00:00.123456+00:00"}]
    assert emit_mod.validate_event(event) is None
    assert emit_mod.validate_event({**event, "delivery_prs": [42]}) == "bad_delivery_merges"
    assert "delivery_merges" not in emit_mod.settlement_event({**record, "delivery_prs": [verified, foreign]}, repos=REPOS)


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "opener-only"])
def test_evicted_landing_marks_retained_settlement_day_incomplete(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified: bool) -> None:
    """Defect class: evicting a landing makes a legacy settlement's false-failure count look exact."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    merged, settled = THIS_WEEK - timedelta(days=1), THIS_WEEK
    record = {"task_id": "legacy", "run_nonce": "n1", "status": "timeout", "mode": "workspace-write", "repo": "pub",
              "opened_prs": ["example-org/pub#601"]}
    if verified:
        record["delivery_prs"] = record["opened_prs"]

    def landing(pr: int, at: datetime) -> dict[str, Any]:
        return emit_mod.pr_landed_event(repo="pub", visibility="public", pr=pr, head_sha=f"{pr:040x}",
                                        merged_at=_gh(at), timeline=None, attempts=None, now=at)

    _write(tmp_path, [(merged, landing(601, merged)), (settled, emit_mod.settlement_event(record, now=settled, repos=REPOS))])
    _counted(tmp_path, LAST_WEEK)

    def settlement_day() -> dict[str, Any]:
        return next(row for row in _report(tmp_path)["result"]["daily_outcomes"] if row["day"] == settled.date().isoformat())

    before = settlement_day()
    assert (before["complete"], before["false_failures"]) == (True, 1)
    public = emit_mod.events_root(tmp_path) / "public"
    limits = emit_mod.EventLogLimits(scope_bytes=emit_mod.scope_bytes(public))
    assert emit_mod.append_event(tmp_path, landing(602, settled), now=settled, limits=limits,
                                 disk=fixtures._ample_disk) == "written"
    assert not (public / f"{merged:%Y-%m-%d}.jsonl").exists()
    after = settlement_day()
    assert (after["not_done"], after["complete"], after["false_failures"], after["merged_part_or_later"]) == (
        1, False, 0, int(verified))


def test_a_day_the_log_lost_is_not_a_day_without_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: missing telemetry read as a day with no false failure."""
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    document = _report(tmp_path / "batch_state")
    assert document["result"]["daily_outcomes"] is None

    assert "False failures and refused starts per UTC day: unknown" in process_report.render_text(document)

    # The byte cap removes a scope's oldest segments, however young they are.
    root = tmp_path / "evicted"
    root.mkdir()
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    _write(root, [(at := NOW - timedelta(days=days), emit_mod.settlement_event(
        {"task_id": f"{repo}-{days}", "run_nonce": "n1", "status": "failed", "mode": "workspace-write", "repo": repo},
        now=at, repos=REPOS)) for repo in ("pub", "priv") for days in (1, 3, 5)])
    _counted(root, LAST_WEEK)

    def rows() -> dict[int, tuple[int, bool]]:
        return {(NOW.date() - date.fromisoformat(row["day"])).days: (row["not_done"], row["complete"])
                for row in _report(root)["result"]["daily_outcomes"]}

    assert rows() == {5: (2, True), 4: (0, True), 3: (2, True), 2: (0, True), 1: (2, True)}
    (emit_mod.events_root(root) / "private" / f"{NOW - timedelta(days=5):%Y-%m-%d}.jsonl").unlink()
    assert rows() == {5: (1, False), 3: (2, True), 2: (0, True), 1: (2, True)}  # the other scope still has a run of day 5

    # A full segment or disk loses events of a day that others remain of.
    _counted(root, NOW - timedelta(days=2), segment_full=1)
    assert rows() == {5: (1, False), 3: (2, False), 2: (0, False), 1: (2, True)}
    assert "(at least: incomplete event data)" in process_report.render_text(_report(root))
    assert _report(root, query.PUBLIC_CALLER)["result"]["daily_outcomes"] is None  # its days would date private work


@pytest.mark.parametrize("written_after_min", [(0, 5), (5,)], ids=["again", "first"])
def test_a_settlement_written_after_midnight_keeps_its_day(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written_after_min: tuple[int, ...]) -> None:
    """Defect class: a run's last event is written the day after its end, and the report drops the day of the end."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    end = NOW.replace(hour=23, minute=59) - timedelta(days=2)
    record = {"task_id": "late", "run_nonce": "n1", "status": "failed", "mode": "workspace-write", "repo": "pub",
              "finished_at": end.isoformat()}
    _write(tmp_path, [(at, emit_mod.settlement_event(record, now=at, repos=REPOS))
                      for at in (end + timedelta(minutes=late) for late in written_after_min)])
    _counted(tmp_path, LAST_WEEK)
    rows = _report(tmp_path)["result"]["daily_outcomes"]
    # Without a segment of its own the log cannot tell whether other runs of that day are gone.
    assert [(row["day"], row["not_done"], row["complete"]) for row in rows] == [
        (end.date().isoformat(), 1, 0 in written_after_min), ((end + timedelta(days=1)).date().isoformat(), 0, True)]


def test_parenthesized_refs_in_revert_title_is_not_a_revert_target() -> None:
    for refs in ("Refs #2049", "Refs #29, Refs #100", "Refs #2049, #2050"):
        title = f"revert(ci): restore defaults ({refs})"
        assert process_report._links(title, "", frozenset(), {}, {}) == set()
        target = f"revert(ci): restore #10 ({refs})"
        assert process_report._links(target, "", frozenset(), {}, {}) == {(10, True)}


def test_links_rejects_body_prose_and_misplaced_revert_title_numbers() -> None:
    """Defect class: body prose counted as a repair or revert, or a PR number taken from the wrong place in a revert title."""
    slugs = frozenset({"example-org/pub"})
    sha_11 = "a" * 40
    earlier = {sha_11: 11}
    findings = {("rev-1", "F1"): 12}

    # Negated, prepositional, and descriptive body prose must never register as a repair or revert.
    prose_body = "\n".join([
        "Re-verified 155 claims after repair #10: 196 passed.",
        "This change does not fix #11.",
        "Do not revert PR #12.",
        "No regression from PR #13 was observed.",
        "The earlier commit that fixed #14 also touched this file.",
        "This does not fix finding rev-1:F1.",
    ])
    assert process_report._links("docs: record verification round", prose_body, slugs, earlier, findings) == set()
    assert process_report._links("fix: unrelated bug", prose_body, slugs, earlier, findings) == set()

    # Revert titles must not pick up PR numbers embedded inside the reverted subject or parenthetical context.
    assert process_report._links('Revert "fix: repair #10 (#11)"', "", slugs, earlier, findings) == {(11, True)}
    assert process_report._links(
        'Revert "fix: repair #10"', f"This reverts commit {sha_11}.", slugs, earlier, findings,
    ) == {(11, True)}
    assert process_report._links(
        'Revert "feat: follow up (#10)"', f"This reverts commit {sha_11}.", slugs, earlier, findings,
    ) == {(11, True)}
    assert process_report._links("revert(ci): restore #10 behavior after #11", "", slugs, earlier, findings) == set()
    assert process_report._links(
        "revert(ci): restore pytest shard weights from before the #2049 refresh", "", slugs, earlier, findings,
    ) == {(2049, True)}
    assert process_report._links(
        "revert(ci): roll back trial (#20)", "Reverts PR #10 (merge commit abcdef).", slugs, earlier, findings,
    ) == {(10, True)}
    assert process_report._links("Revert PR #13", "", slugs, earlier, findings) == {(13, True)}

    # Explicit body declarations still register as repairs or reverts.
    explicit_body = "\n".join([
        "- Address #10 R2 residuals.",
        "Root cause was cached validation (regression from PR #11 / deadbeef).",
        "This PR fixes finding rev-1:F1.",
        "This reverts #14.",
    ])
    assert process_report._links("fix(api): repair regressions", explicit_body, slugs, earlier, findings) == {
        (10, False), (11, False), (12, False), (14, True),
    }


def test_links_bounds_long_lines_without_quadratic_prefix_scans(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a very long commit line or huge body causes unbounded or quadratic scanning in _links."""
    from lu_machinery.api import model_stats_router as stats

    slugs = frozenset({"example-org/pub"})
    seen_lengths: list[int] = []
    real_pr_ref = stats._PR_REFERENCE

    class _LengthRecorder:
        def finditer(self, text: str) -> Any:
            seen_lengths.append(len(text))
            return real_pr_ref.finditer(text)

    monkeypatch.setattr(stats, "_PR_REFERENCE", _LengthRecorder())

    long_line = "#1 " * 4_000  # 12,000 chars of repeated references on one line
    assert process_report._links("docs: long line", long_line, slugs, {}, {}) == set()
    assert seen_lengths and max(seen_lengths) < len(long_line)

    # Links placed far beyond the per-line or per-body scan bound are not read.
    beyond_line = ("x" * 20_000) + " (regression from PR #10)"
    assert process_report._links("fix: long line", beyond_line, slugs, {}, {}) == set()
    beyond_body = ("note\n" * 20_000) + "Fixes PR #10"
    assert process_report._links("fix: huge body", beyond_body, slugs, {}, {}) == set()


def test_delivered_findings_counts_carried_approval_once(
        batch_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: an approval carried to a new head counts a review task twice or corrupts later-round counts."""
    from lu_machinery.review import first_pass_report as fp

    monkeypatch.setattr(fp.msr, "fleet_catalog", lambda: REPOS)
    inputs = fp.read_first_pass_inputs(batch_state, rows=_stable_rows)
    inputs.publication_counts.clear()
    inputs.outcome_counts.clear()
    head_1, head_2, head_3 = "1" * 40, "2" * 40, "3" * 40
    merged = {("pub", 300): THIS_WEEK, ("pub", 301): THIS_WEEK}

    # PR 300: single round approved on head_1 with 1 nonblocking finding, then carried to head_2 (legacy shape).
    inputs.publications["rev-300"] = [
        {"task_id": "rev-300", "repository": "example-org/pub", "pr": 300, "head": head_1,
         "verdict": "APPROVED", "published_at": (THIS_WEEK - timedelta(hours=2)).isoformat()},
        {"task_id": "rev-300", "repository": "example-org/pub", "pr": 300, "head": head_2,
         "verdict": "APPROVED", "published_at": (THIS_WEEK - timedelta(hours=1)).isoformat()},
    ]
    # PR 301: round 1 rejected on head_1 (1 finding), round 2 approved on head_2 (1 finding), carried to head_3.
    started = THIS_WEEK - timedelta(hours=4)
    pub_r1 = {"task_id": "rev-301-r1", "repository": "example-org/pub", "pr": 301, "head": head_1,
              "verdict": "CHANGES_REQUESTED", "published_at": (THIS_WEEK - timedelta(hours=3)).isoformat()}
    inputs.publications["rev-301-r1"] = [pub_r1]
    key_r1 = fp.msr.publication_key(pub_r1)
    inputs.outcome_requirements[(*key_r1[:4], started)] = ("F1",)
    inputs.publications["rev-301-r2"] = [
        {"task_id": "rev-301-r2", "repository": "example-org/pub", "pr": 301, "head": head_2,
         "verdict": "APPROVED", "published_at": (THIS_WEEK - timedelta(hours=2)).isoformat()},
        {"task_id": "rev-301-r2", "repository": "example-org/pub", "pr": 301, "head": head_3,
         "verdict": "APPROVED", "published_at": (THIS_WEEK - timedelta(hours=1)).isoformat()},
    ]
    rows = [
        *inputs.rows[0],
        {"role": "review", "repo": "pub", "pr": 300, "task_id": "rev-300",
         "pinned_head": head_1, "review": {"priorities": {"P2": 1}}},
        {"role": "review", "repo": "pub", "pr": 301, "task_id": "rev-301-r2",
         "pinned_head": head_2, "review": {"priorities": {"P3": 1}}},
    ]
    counts = fp.delivered_findings(replace(inputs, rows=(rows, {})), merged, NOW)
    assert counts["findings"] == 3  # 1 on PR 300 + 2 on PR 301 (carried approvals never double-count)
    assert counts["later_prs"] == 1  # only PR 301 had a real later round
    assert counts["later_findings"] == 1
    assert counts["known_prs"] == 2
    assert counts["prs_without_counts"] == 0


def test_worker_outcomes_excludes_non_lost_no_deliverable_from_loss() -> None:
    """Defect class (#3494 AC-03, AC-05): worker_done_rate counts verified handoffs and delivered old reports as lost."""
    window = (THIS_WEEK - timedelta(days=1), NOW)
    finished = THIS_WEEK.isoformat()
    sample_rows = [
        {"role": "write", "status": "done", "finished_at": finished, "counts_as_lost": False},
        {"role": "write", "status": "no_deliverable", "finished_at": finished, "counts_as_lost": False},
        {"role": "write", "status": "no_deliverable", "finished_at": finished, "counts_as_lost": True},
        {"role": "write", "status": "failed", "finished_at": finished, "counts_as_lost": True},
    ]
    block = process_report._worker_outcomes(sample_rows, {"lines": 4}, window)
    assert block["denominator"] == 4 and block["known"] == 4
    assert block["value"] == 0.5
    assert block["detail"]["no_deliverable"] == 2

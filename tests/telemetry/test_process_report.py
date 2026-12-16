"""The weekly process report on a fixture week (#1880).

Defect class: a weekly metric reported without its denominator, or with unknown data counted as success (an
unrecorded lead time, an unbound CI attempt, an unrecorded queue timeline or a missing ledger read as a good week).
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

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
    assert _metric(document, "rework_after_merge")["this_week"]["reason"] == "no_recorded_source"
    assert _metric(document, "worker_done_rate")["change"]["state"] == "same"
    # Last week starts before the oldest retained day: its share is stated, and the change says it is partial.
    assert result["weeks"]["last_week"]["retained_share"] < 1 == result["weeks"]["this_week"]["retained_share"]
    assert _metric(document, "lead_time_p50_s")["change"]["basis"] == "matched_retained_window"
    assert _metric(document, "merge_queue_ejections")["this_week"]["reason"] == "no_recorded_denominator"
    text = process_report.render_text(document)
    assert "Top bottleneck: Lead time, dispatch to merge (p50): 1.00 h -> 5.00 h" in text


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
    document = _report(root)
    ci = _metric(document, "ci_failure_rate")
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
    assert process_report.main(["--scope", "all", "--batch-state", str(batch_state), "--prom-out", str(out)]) == 0
    assert "Top bottleneck: Lead time" in capsys.readouterr().out
    assert out.read_text(encoding="utf-8").startswith("# HELP lu_process_metric_value")
    assert process_report.main(["--scope", "all", "--batch-state", str(batch_state), "--host-id", "unknown", "--json"]) == 0
    filtered = json.loads(capsys.readouterr().out)
    assert filtered["host_id"] == "unknown"
    assert set(filtered["result"]["events_by_host"]) == {"unknown"}
    assert _metric(filtered, "worker_done_rate")["this_week"]["reason"] == "server_scope_unavailable"
    assert process_report.main(["--batch-state", str(batch_state), "--until", "2026-11-01T00:00:00+00:00"]) == 2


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

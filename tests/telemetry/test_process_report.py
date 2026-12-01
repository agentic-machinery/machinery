"""The weekly process report on a fixture week (#1880).

Defect class: a weekly metric reported without its denominator, or with unknown data counted as success (an
unrecorded lead time, an unbound CI attempt, an unrecorded queue timeline or a missing ledger read as a good week).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import process_report, query
from tests.telemetry import heldout_fixtures as fixtures

NOW = datetime(2026, 11, 29, 6, 0, 0, tzinfo=UTC)  # a Sunday morning, before the retro
THIS_WEEK = NOW - timedelta(days=3)
LAST_WEEK = NOW - timedelta(days=10)
REPOS = fixtures.REPOS


def _gh(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _delivered(events: list[tuple[datetime, dict[str, Any]]], pr: int, dispatched: datetime, merged: datetime, *,
               stays: int = 1, timeline: bool = True, settled: bool = True) -> None:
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
        {"task_id": f"review-{pr}", "run_nonce": "r1", "repo": "pub"}, pr=pr, reviewed_sha=head, review_round=1,
        verdict="APPROVED", now=review_at, repos=REPOS)))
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
        _delivered(events, 300 + index, merged - timedelta(hours=5), merged, stays=2 if index == 0 else 1)
    _delivered(events, 310, THIS_WEEK, THIS_WEEK + timedelta(hours=8), settled=False)
    _delivered(events, 311, THIS_WEEK, THIS_WEEK + timedelta(hours=9), settled=False, timeline=False)
    _ci(events, THIS_WEEK + timedelta(hours=10), 300, 9300, "failure")
    _ci(events, THIS_WEEK + timedelta(hours=11), 301, None, "success")
    _write(root, events)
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
    assert _metric(document, "lead_time_p50_s")["change"]["partial"] is True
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
    ejections = _metric(document, "merge_queue_ejection_rate")["this_week"]
    assert (ejections["denominator"], ejections["known"], ejections["detail"]["ejected"]) == (8, 7, 1)
    assert ejections["value"] == round(1 / 7, 4)


def test_missing_sources_are_unknown_and_public_callers_never_read_the_ledgers(batch_state: Path) -> None:
    """Defect class: a missing ledger reads as a week without tasks, or a public answer reads private ledgers."""
    missing = _report(batch_state, rows=lambda: ([], {"missing": 1}))
    worker = _metric(missing, "worker_done_rate")
    assert worker["this_week"]["reason"] == "model_stats_rows_missing" and worker["change"]["state"] == "unknown"

    def refuse(*_args: object) -> Any:
        raise AssertionError("a public caller read the model-stats ledgers")

    public = _report(batch_state, query.PUBLIC_CALLER, rows=refuse, first_pass=refuse)
    for metric_id in ("first_pass_approval_rate", "worker_done_rate"):
        assert _metric(public, metric_id)["this_week"]["reason"] == process_report.TRUSTED_ONLY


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
    monkeypatch.setattr(process_report, "_first_pass", lambda _root, until: _stable_first_pass(until))
    monkeypatch.setattr(query, "open_read", lambda root, caller: query._Read(
        root, caller, repos=REPOS, limits=None, today=NOW))
    assert process_report.main(["--scope", "all", "--batch-state", str(batch_state), "--prom-out", str(out)]) == 0
    assert "Top bottleneck: Lead time" in capsys.readouterr().out
    assert out.read_text(encoding="utf-8").startswith("# HELP lu_process_metric_value")
    assert process_report.main(["--batch-state", str(batch_state), "--until", "2026-11-01T00:00:00+00:00"]) == 2


def test_monitor_route_serves_the_report_without_private_ledgers_to_public_callers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the Monitor view reads private model-stats ledgers for a public caller."""
    from contextlib import asynccontextmanager

    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import ProductContribution

    @asynccontextmanager
    async def no_lifespan(_app: Any) -> Any:
        yield

    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    context = fixture_context(tmp_path)
    fixtures.build(context.roots.batch_state_dir.parent, NOW)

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
    assert _metric(body, "first_pass_approval_rate")["this_week"]["reason"] == process_report.TRUSTED_ONLY
    assert client.get("/api/telemetry/v1/process-report?until=not-a-time").status_code == 422

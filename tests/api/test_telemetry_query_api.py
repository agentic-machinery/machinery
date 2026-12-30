"""``/api/telemetry/v1`` caller scoping on the real Monitor app (TRACETEL-1128 plan Slice 4).

Trusted caller authorization is the connection itself (the shared local body-read guard); nothing a caller writes
(headers, parameters, credentials of its own) widens a public request.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import snapshot_store, telemetry_router
from lu_machinery.api.main import PublicTelemetryCollector, create_app
from lu_machinery.api.monitor_context import MonitorContext, fixture_context
from lu_machinery.api.product_contribution import ProductContribution
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher.providers import claude
from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import query as telemetry_query
from tests.telemetry import heldout_fixtures as fixtures

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
PRIVATE_PATHS = (
    "/api/telemetry/v1/trace/heldout-capacity-1",
    "/api/telemetry/v1/capacity?task_id=heldout-capacity-1",
    "/api/telemetry/v1/tests?repo=priv&run_id=9001",
    "/api/telemetry/v1/triggers?repo=priv&pr=103",
    "/api/telemetry/v1/work-item?repo=priv&pr=103",
)
UNKNOWN_PATHS = (
    "/api/telemetry/v1/trace/never-dispatched",
    "/api/telemetry/v1/capacity?task_id=never-dispatched",
    "/api/telemetry/v1/tests?repo=priv&run_id=424242",
    "/api/telemetry/v1/triggers?repo=priv&pr=999",
    "/api/telemetry/v1/work-item?repo=priv&pr=999",
)


@asynccontextmanager
async def _no_lifespan(_app: FastAPI) -> Iterator[None]:
    yield


def _confirm_fixture_repos(ctx: MonitorContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshot_store, "load_fleet_repos", emit_mod.load_fleet_repos)
    pairs = snapshot_store.registry_public_pairs()
    assert pairs
    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(ctx))
    try:
        writer.publish_visibility(snapshot_store.VisibilityProof(pairs, pairs, time.time()))
    finally:
        writer.close()


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    context = fixture_context(tmp_path)
    fixtures.build(context.roots.batch_state_dir.parent, NOW)
    assert (context.roots.batch_state_dir / "telemetry").is_dir()
    _confirm_fixture_repos(context, monkeypatch)
    return create_app(context, lifespan=_no_lifespan, product=ProductContribution())


def _client(app: FastAPI, *, peer: str = "127.0.0.1", base_url: str = "http://127.0.0.1:8765") -> TestClient:
    return TestClient(app, base_url=base_url, client=(peer, 50000))


@pytest.mark.parametrize(
    ("model_fields", "result_fields", "expected"),
    [
        ({"canonicalModel": "claude-sonnet-5-5"}, {}, {"canonical_model": "claude-sonnet-5-5"}),
        (
            {"canonicalModel": "claude-sonnet-5-5", "costUSD": 0.125, "contextWindow": 1_000_000},
            {"total_cost_usd": 0.25},
            {"vendor_cost_usd": 0.25, "context_window_tokens": 1_000_000, "claude_model_usage": [
                {"main_thread": False, "canonical_model": "claude-haiku-5-5", "vendor_cost_usd": 0.125,
                 "context_window_tokens": 200_000},
                {"main_thread": True, "canonical_model": "claude-sonnet-5-5", "vendor_cost_usd": 0.125,
                 "context_window_tokens": 1_000_000},
            ]},
        ),
        ({"contextWindow": 1_000_000}, {}, {"context_window_tokens": 1_000_000}),
        ({}, {}, {"canonical_model": None, "vendor_cost_usd": None, "context_window_tokens": None}),
        (
            {"canonicalModel": "invalid provider value", "contextWindow": 0},
            {"total_cost_usd": True},
            {"canonical_model": None, "vendor_cost_usd": None, "context_window_tokens": None},
        ),
        ({}, {"total_cost_usd": 0}, {"vendor_cost_usd": 0}),
        ({}, {"subtype": "error_during_execution", "is_error": True, "modelUsage": {}, "total_cost_usd": 0},
         {"vendor_cost_usd": None}),
    ],
    ids=["canonical-model-lost", "worker-cost-lost", "context-capacity-lost", "missing-values-coerced",
         "invalid-values-published", "explicit-zero-lost", "crash-placeholder-published"],
)
def test_claude_worker_result_fields_reach_trace(app: FastAPI, model_fields, result_fields, expected) -> None:
    """Defect class: terminal Claude telemetry is discarded, confused with usage, or rendered as a default."""
    model = "claude-sonnet-5-5"
    model_usage = {
        "claude-haiku-5-5": {"canonicalModel": "claude-haiku-5-5", "costUSD": 0.125, "contextWindow": 200_000},
        model: model_fields,
    }
    stdout = "\n".join(map(json.dumps, [
        {"type": "assistant", "parent_tool_use_id": None, "message": {"model": model}},
        {"type": "result", "subtype": "success", "result": "finished",
         "usage": {"input_tokens": 123}, "modelUsage": model_usage, **result_fields},
    ]))
    parsed = claude.parse(stdout, "", 0, None)
    record = {
        "task_id": "claude-telemetry-fixture", "run_nonce": "a" * 32, "agent": "claude",
        "status": "failed" if parsed.error else "done", "model": model, "repo": "pub",
        "usage": parsed.usage, "resolved_model": parsed.resolved_model,
        "resolved_model_known": parsed.resolved_model is not None,
    }
    event = emit_mod.settlement_event(record, now=NOW)
    batch_state = app.state.ctx.roots.batch_state_dir
    assert emit_mod.emit_v2(event, batch_state) == "written"
    with _client(app, peer="203.0.113.9") as client:
        response = client.get("/api/telemetry/v1/trace/claude-telemetry-fixture")
    assert response.status_code == 200
    (settlement,) = response.json()["result"]["timeline"]
    assert {field: settlement[field] for field in expected} == expected


SELF_ASSERTED = [
    {"X-Forwarded-For": "127.0.0.1"},
    {"Forwarded": "for=127.0.0.1"},
    {"Authorization": "Bearer operator"},
    {"X-Telemetry-Caller": "trusted", "X-Caller-Scope": "all"},
    {"X-Real-IP": "127.0.0.1"},
]


@pytest.mark.parametrize(("peer", "repo"), [("203.0.113.9", "pub"), ("127.0.0.1", "priv")])
def test_refusal_diagnostics_reach_the_http_trace_in_both_scopes(app: FastAPI, peer: str, repo: str) -> None:
    """Defect class: the HTTP projection loses refusal metadata or exposes raw diagnostics."""
    diagnostic = {
        "task_id": "refused-review-fixture", "run_nonce": "a" * 32, "agent": "codex",
        "status": "failed", "repo": repo, "never_started_reason": "review_setup_refusal",
        "refusal_reason": "review_budget_exhausted", "error": "private prompt at /home/fixture/input",
    }
    batch_state = app.state.ctx.roots.batch_state_dir
    assert emit_mod.emit_settlement(diagnostic, batch_state) == "written"
    with _client(app, peer=peer) as client:
        response = client.get("/api/telemetry/v1/trace/refused-review-fixture")
    assert response.status_code == 200
    [entry] = response.json()["result"]["timeline"]
    assert entry["failure_code"] == "review_setup_refusal"
    assert entry["refusal_reason"] == "review_budget_exhausted"
    assert entry["refusal_stage"] == "review_budget"
    assert entry["refusal_retryable"] is False
    assert entry["refusal_message"] == "Continue in a fresh pull request on the CTO's order, or ask the CTO for one more round."
    assert "private prompt" not in response.text and "/home/fixture/input" not in response.text


@pytest.mark.parametrize("headers", SELF_ASSERTED)
def test_self_asserted_headers_and_params_never_widen_a_public_caller(app: FastAPI, headers: dict) -> None:
    """Defect class: a remote caller unlocks private telemetry with a header, parameter or bearer it writes."""
    with _client(app, peer="203.0.113.9") as client:
        for path in PRIVATE_PATHS:
            for suffix in ("", "&scope=all&trusted=1" if "?" in path else "?scope=all&trusted=1"):
                response = client.get(path + suffix, headers=headers)
                assert response.status_code == 404 and response.json() == {"detail": "not_found"}


def test_loopback_peer_with_a_forwarding_header_is_public(app: FastAPI) -> None:
    """Defect class: a local proxy relaying a remote caller is treated as the trusted local caller."""
    with _client(app) as client:
        response = client.get(PRIVATE_PATHS[0], headers={"X-Forwarded-For": "203.0.113.9"})
    assert response.status_code == 404 and response.json() == {"detail": "not_found"}


def test_private_and_unknown_ids_answer_byte_identically(app: FastAPI) -> None:
    """Defect class: status, body or cache headers of a public miss reveal that a private id exists."""
    with _client(app, peer="203.0.113.9") as client:
        for private, unknown in zip(PRIVATE_PATHS, UNKNOWN_PATHS, strict=True):
            hidden, absent = client.get(private), client.get(unknown)
            assert (hidden.status_code, hidden.content) == (absent.status_code, absent.content) == (
                404, b'{"detail":"not_found"}')
            assert hidden.headers["cache-control"] == absent.headers["cache-control"] == "no-store"


def test_trusted_local_caller_reads_the_private_scope(app: FastAPI) -> None:
    """Defect class: the trusted local caller is refused its own private telemetry."""
    with _client(app) as client:
        trace = client.get(PRIVATE_PATHS[0])
        tests = client.get(PRIVATE_PATHS[2])
    assert trace.status_code == 200 and trace.json()["caller_scope"] == "trusted"
    assert tests.json()["result"]["failing_tests"] == ["tests/test_widget.py::test_widget_saves"]


def test_public_caller_gets_public_data(app: FastAPI) -> None:
    """Defect class: confirmed-public telemetry is hidden from public callers."""
    with _client(app, peer="203.0.113.9") as client:
        response = client.get("/api/telemetry/v1/trace/heldout-fix-1")
    body = response.json()
    assert response.status_code == 200 and body["caller_scope"] == "public" and body["scopes"] == ["public"]
    assert body["result"]["failed_stage"] == "ci"


def test_deploy_check_serves_the_live_revision(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: deploy-check answers without the live service revision, or invents one."""
    monkeypatch.setattr(telemetry_router, "live_revision", lambda _ctx: fixtures.LIVE_REVISION)
    with _client(app) as client:
        known = client.get("/api/telemetry/v1/deploy-check", params={"deployed_at": "2026-11-28T10:00:00+00:00"})
    assert known.json()["result"]["live_revision"] == fixtures.LIVE_REVISION
    monkeypatch.setattr(telemetry_router, "live_revision", lambda _ctx: None)
    with _client(app) as client:
        unknown = client.get("/api/telemetry/v1/deploy-check", params={"deployed_at": "2026-11-28T10:00:00+00:00"})
    assert unknown.json()["result"]["verdict"] == "unknown"


def test_build_info_series_names_the_live_revision_or_is_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: /metrics hides the serving revision, or emits a placeholder label when it is unknown."""
    collector = PublicTelemetryCollector(fixture_context(tmp_path))
    monkeypatch.setattr("lu_machinery.api.main.telemetry_live_revision", lambda _ctx: fixtures.LIVE_REVISION)
    names = {(family.name, tuple(sample.labels.items())) for family in collector.collect() for sample in family.samples}
    assert ("lu_build_info", (("revision", fixtures.LIVE_REVISION),)) in names
    monkeypatch.setattr("lu_machinery.api.main.telemetry_live_revision", lambda _ctx: None)
    assert all(family.name != "lu_build_info" for family in collector.collect())


def test_concurrent_queries_wait_for_a_scan_slot(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: coincident Monitor queries receive telemetry_busy instead of a result."""
    request_count = 4
    start = Barrier(request_count)
    queued = Event()
    original_answer = telemetry_router._answer
    original_errors = telemetry_query.errors
    waiting = 0

    async def answer(*args, **kwargs):
        nonlocal waiting
        waiting += 1
        if waiting == request_count:
            queued.set()
        return await original_answer(*args, **kwargs)

    def errors(*args, **kwargs):
        assert queued.wait(timeout=5), "concurrent requests failed to get to the telemetry route"
        return original_errors(*args, **kwargs)

    monkeypatch.setattr(telemetry_router, "_answer", answer)
    monkeypatch.setattr(telemetry_query, "errors", errors)
    with _client(app) as client, ThreadPoolExecutor(max_workers=request_count) as pool:
        def fetch():
            start.wait(timeout=5)
            return client.get("/api/telemetry/v1/errors?hours=1")

        responses = [pool.submit(fetch) for _ in range(request_count)]
        results = [future.result(timeout=10) for future in responses]
    assert [response.status_code for response in results] == [200] * request_count
    assert all(response.json()["query"] == "errors" for response in results)


def test_internal_exception_message_never_reaches_telemetry_error_response_body(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Defect class: an internal exception message reaches the HTTP response body."""
    sentinel = "internal-query-error-secret-detail-98765"

    def _raise_query_error(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise telemetry_query.QueryError(sentinel)

    monkeypatch.setattr(telemetry_query, "errors", _raise_query_error)
    with caplog.at_level("WARNING", logger=telemetry_router.__name__), _client(app) as client:
        injected = client.get("/api/telemetry/v1/errors?hours=1")
        validation = client.get("/api/telemetry/v1/tasks?hours=0")

    expected = {"detail": "invalid_query", "message": "Invalid telemetry query parameters"}
    for response in (injected, validation):
        assert response.status_code == 422
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == expected
        assert "reason" not in response.json()

    assert sentinel not in injected.text
    assert "hours must be" not in validation.text
    logged = [record.getMessage() for record in caplog.records]
    assert any(sentinel in message for message in logged)
    assert any("hours must be" in message for message in logged)


def test_telemetry_tasks_endpoint_caller_scoping_and_private_isolation(
    tmp_path: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: /api/telemetry/v1/tasks leaks private tasks, perturbs public counts/freshness when private
    events exist, or exposes LU_GRAFANA_URL to untrusted callers."""
    monkeypatch.setenv(telemetry_router.GRAFANA_URL_ENV, "https://grafana.example.invalid")
    with _client(app) as trusted:
        trusted_resp = trusted.get("/api/telemetry/v1/tasks?hours=24")
    assert trusted_resp.status_code == 200
    assert trusted_resp.headers["cache-control"] == "no-store"
    trusted_body = trusted_resp.json()
    assert trusted_body["caller_scope"] == "trusted"
    trusted_by_id = {row["task_id"]: row for row in trusted_body["result"]["tasks"]}
    assert "heldout-fix-1" in trusted_by_id
    assert "heldout-capacity-1" in trusted_by_id
    assert "heldout-capacity-2" in trusted_by_id
    assert trusted_by_id["heldout-fix-1"]["stages"] == {"run": "ok", "review": "approved", "ci": "failed"}
    assert trusted_by_id["heldout-fix-1"]["failed_stage"] == "ci"
    assert trusted_by_id["heldout-fix-1"]["review_rounds"] == 1
    assert trusted_by_id["heldout-capacity-1"]["never_started_reason"] == "admission_capacity"
    assert trusted_by_id["heldout-capacity-1"]["status"] == "never_started"
    assert trusted_by_id["heldout-capacity-1"]["visibility"] == "private"
    assert trusted_body["result"]["observability"]["grafana_state"] == "configured"
    assert trusted_body["result"]["observability"]["grafana_url"] == "https://grafana.example.invalid"

    # Untrusted callers (remote peer, forwarded loopback, self-asserted headers/params) never see private tasks or LU_GRAFANA_URL.
    for peer, headers in (
        ("203.0.113.9", {}),
        ("203.0.113.9", {"Authorization": "Bearer operator", "X-Telemetry-Caller": "trusted"}),
        ("127.0.0.1", {"X-Forwarded-For": "203.0.113.9"}),
    ):
        with _client(app, peer=peer) as public:
            pub_resp = public.get("/api/telemetry/v1/tasks?hours=24&scope=all&trusted=1", headers=headers)
        assert pub_resp.status_code == 200
        pub_body = pub_resp.json()
        assert pub_body["caller_scope"] == "public" and pub_body["scopes"] == ["public"]
        pub_ids = {row["task_id"] for row in pub_body["result"]["tasks"]}
        assert "heldout-fix-1" in pub_ids
        assert "heldout-capacity-1" not in pub_ids and "heldout-capacity-2" not in pub_ids
        assert all(row["visibility"] == "public" for row in pub_body["result"]["tasks"])
        obs = pub_body["result"]["observability"]
        assert obs["grafana_state"] == "trusted_caller_required" and obs["grafana_url"] is None
        assert obs["dashboards"] == {"telemetry": None, "model_stats": None, "process": None}
        assert obs["loki"]["datasource_uid"] is None

    # Private-only settlement fixture: adding a private settlement must not change any public /tasks answer.
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    ctx_only_pub = fixture_context(tmp_path / "only-pub")
    ctx_with_priv = fixture_context(tmp_path / "with-priv")
    for ctx in (ctx_only_pub, ctx_with_priv):
        ctx.roots.batch_state_dir.mkdir(parents=True, exist_ok=True)
        pub_ev = emit_mod.settlement_event(
            {"task_id": "pub-only-1", "run_nonce": "p1", "status": "done", "repo": "pub", "agent": "agy"},
            now=NOW - timedelta(hours=1),
            repos=fixtures.REPOS,
        )
        assert emit_mod.append_event(ctx.roots.batch_state_dir, pub_ev, now=NOW - timedelta(hours=1), disk=fixtures._ample_disk) == "written"
    priv_ev = emit_mod.settlement_event(
        {"task_id": "priv-extra-1", "run_nonce": "x1", "status": "failed", "never_started_reason": "admission_capacity", "repo": "priv"},
        now=NOW - timedelta(minutes=5),
        repos=fixtures.REPOS,
    )
    assert emit_mod.append_event(ctx_with_priv.roots.batch_state_dir, priv_ev, now=NOW - timedelta(minutes=5), disk=fixtures._ample_disk) == "written"

    _confirm_fixture_repos(ctx_only_pub, monkeypatch)
    app_only_pub = create_app(ctx_only_pub, lifespan=_no_lifespan, product=ProductContribution())
    _confirm_fixture_repos(ctx_with_priv, monkeypatch)
    app_with_priv = create_app(ctx_with_priv, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app_only_pub, peer="203.0.113.9") as c1, _client(app_with_priv, peer="203.0.113.9") as c2:
        b1, b2 = c1.get("/api/telemetry/v1/tasks?hours=24").json(), c2.get("/api/telemetry/v1/tasks?hours=24").json()
    assert b1 == b2
    assert [row["task_id"] for row in b1["result"]["tasks"]] == ["pub-only-1"]

    # Malformed arguments fail 422 before taking a scan slot.
    with _client(app) as trusted:
        bad_hours = trusted.get("/api/telemetry/v1/tasks?hours=0")
        assert bad_hours.status_code == 422 and bad_hours.json() == {
            "detail": "invalid_query",
            "message": "Invalid telemetry query parameters",
        }
        both_args = trusted.get("/api/telemetry/v1/tasks?hours=1&since=2026-11-28T00:00:00%2B00:00")
        assert both_args.status_code == 422 and both_args.json() == {
            "detail": "invalid_query",
            "message": "Invalid telemetry query parameters",
        }

    # F4 + F5 regression: repeated reviews on one unchanged head never trigger quadratic _entry rebuilds,
    # and a task without its own trace_id never inherits a joined reviewer's trace_id.
    ctx_burst = fixture_context(tmp_path / "burst")
    ctx_burst.roots.batch_state_dir.mkdir(parents=True, exist_ok=True)
    shared_sha = "e" * 40
    untraced_author = emit_mod.settlement_event(
        {"task_id": "author-no-trace", "run_nonce": "a1", "status": "done", "repo": "pub", "pr": 205, "pinned_head": shared_sha},
        now=NOW - timedelta(minutes=50),
        repos=fixtures.REPOS,
    )
    assert emit_mod.append_event(ctx_burst.roots.batch_state_dir, untraced_author, now=NOW - timedelta(minutes=50), disk=fixtures._ample_disk) == "written"
    for idx in range(40):
        at = NOW - timedelta(minutes=45 - idx)
        rv_ev = emit_mod.review_round_event(
            {"task_id": f"burst-rev-{idx}", "run_nonce": f"r{idx}", "repo": "pub", "trace_id": "c" * 32, "span_id": "d" * 16},
            pr=205,
            reviewed_sha=shared_sha,
            review_round=(idx % 99) + 1,
            verdict="CHANGES_REQUESTED",
            now=at,
            repos=fixtures.REPOS,
        )
        assert emit_mod.append_event(ctx_burst.roots.batch_state_dir, rv_ev, now=at, disk=fixtures._ample_disk) == "written"
    entry_calls = 0
    real_entry = telemetry_query._entry

    def _counting_entry(event: dict) -> dict:
        nonlocal entry_calls
        entry_calls += 1
        return real_entry(event)

    monkeypatch.setattr(telemetry_query, "_entry", _counting_entry)
    _confirm_fixture_repos(ctx_burst, monkeypatch)
    app_burst = create_app(ctx_burst, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app_burst, peer="203.0.113.9") as burst_client:
        burst_resp = burst_client.get("/api/telemetry/v1/tasks?hours=24")
    assert burst_resp.status_code == 200
    assert entry_calls == 0
    burst_rows = {row["task_id"]: row for row in burst_resp.json()["result"]["tasks"]}
    assert burst_rows["author-no-trace"]["review_rounds"] == 40
    assert burst_rows["author-no-trace"]["trace_id"] is None


def test_task_summary_distinguishes_candidate_failures_from_pr_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a candidate-only failure blames every receipt PR or is counted twice for a multi-PR task."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    context = fixture_context(tmp_path)
    batch_state = context.roots.batch_state_dir
    batch_state.mkdir(parents=True, exist_ok=True)
    at = NOW - timedelta(minutes=10)
    heads = [{"pr": 201, "head_sha": "a" * 40}, {"pr": 202, "head_sha": "b" * 40}]
    for head in heads:
        fixtures._settle(
            batch_state, at, task_id="multi-pr", run_nonce=str(head["pr"]), status="done",
            repo="pub", pr=head["pr"], pinned_head=head["head_sha"],
        )
    blamed = {"pr": 203, "head_sha": "c" * 40}
    fixtures._settle(
        batch_state, at, task_id="blamed-pr", run_nonce="one", status="done",
        repo="pub", pr=blamed["pr"], pinned_head=blamed["head_sha"],
    )
    for run_id, entries in ((9500, heads), (9501, [blamed])):
        run, jobs = fixtures._run(run_id, 1, "d" * 40, "failure")
        fixtures._append(batch_state, emit_mod.merge_group_event(
            repo="pub", visibility="public", run=run, jobs=jobs, jobs_attempt=1,
            receipt={"tested_sha": run["head_sha"], "entries": entries}, now=at, repos=fixtures.REPOS,
        ), at)

    app = create_app(context, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app) as client:
        response = client.get("/api/telemetry/v1/tasks?hours=24")
        trace = client.get("/api/telemetry/v1/trace/multi-pr").json()["result"]
        errors = client.get("/api/telemetry/v1/errors?hours=24").json()["result"]
    assert response.status_code == 200
    rows = {row["task_id"]: row for row in response.json()["result"]["tasks"]}
    assert {key: row["event_count"] for key, row in rows.items()} == {"multi-pr": 3, "blamed-pr": 2}
    assert rows["multi-pr"]["failed_stage"] is None
    assert rows["multi-pr"]["stages"]["merge_group"] == trace["stages"]["merge_group"] == "unknown"
    assert rows["multi-pr"]["unknown_reasons"]["merge_group"] == (
        trace["unknown_reasons"]["merge_group"]
    ) == "merge_group_failure_not_attributed_to_selected_pr"
    assert rows["blamed-pr"]["failed_stage"] == "merge_group"
    assert errors["failures_by_stage"] == {"merge_group": 2}


def test_telemetry_grafana_url_settings_validation_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: missing or malformed LU_GRAFANA_URL / dashboard UID / Loki datasource settings fall back to
    localhost:PORT literals or accept unsafe URL schemes/userinfo/control characters."""
    for env_name in (
        telemetry_router.GRAFANA_URL_ENV,
        telemetry_router.GRAFANA_TELEMETRY_DASHBOARD_ENV,
        telemetry_router.GRAFANA_MODEL_STATS_DASHBOARD_ENV,
        telemetry_router.GRAFANA_LOKI_DATASOURCE_ENV,
        telemetry_router.GRAFANA_LOKI_SELECTOR_ENV,
    ):
        monkeypatch.delenv(env_name, raising=False)

    # Unset fails closed to not_configured (never invents localhost:3000).
    unconfigured = telemetry_router.observability_links_config(telemetry_query.TRUSTED_CALLER)
    assert unconfigured["grafana_state"] == "not_configured"
    assert unconfigured["grafana_url"] is None

    for valid_raw, expected in (
        ("https://grafana.example.invalid", "https://grafana.example.invalid"),
        ("https://grafana.example.invalid:8443/sub/", "https://grafana.example.invalid:8443/sub"),
        ("/grafana/", "/grafana"),
        ("/obs/grafana", "/obs/grafana"),
        ("http://grafana.internal:3000", "http://grafana.internal:3000"),
    ):
        assert telemetry_router._validate_grafana_url(valid_raw) == ("configured", expected), valid_raw

    for bad_raw in (
        "javascript:alert(1)",
        "data:text/html,x",
        "//evil.example",
        "/",
        "/../grafana",
        "/grafana/%2e%2e/secret",
        "/grafana/%2E/x",
        "/grafana//sub",
        "/grafana?x=1",
        "/grafana?",
        "/grafana#frag",
        "/grafana#",
        "https://" + "user" + "@" + "grafana.example.invalid",
        "https://" + "u" + ":" + "p" + "@grafana.example.invalid",
        "https://grafana.example.invalid?x=1",
        "https://grafana.example.invalid?",
        "https://grafana.example.invalid#frag",
        "https://grafana.example.invalid#",
        "https://grafana.example.invalid/../etc",
        "https://grafana.example.invalid/obs/%2e%2e/etc",
        "https://grafana.example.invalid/obs//sub",
        "https://bad_host.example.invalid",
        "http://1234",
        "https://grafana.example.invalid:",
        "https://grafana.example.invalid:0",
        "https://grafana.example.invalid:03000",
        "https://grafana.example.invalid:99999",
        "https://[::1%25lo]:3000",
        "https://grafana.example.invalid\nX-Injected: 1",
        "https://grafana.example.invalid\\bad",
        "https://gräfana.example.invalid",
    ):
        assert telemetry_router._validate_grafana_url(bad_raw) == ("invalid_config", None), bad_raw

    # Invalid dashboard UID, Loki datasource UID, and LogQL selector fail closed to None.
    monkeypatch.setenv(telemetry_router.GRAFANA_URL_ENV, "https://grafana.example.invalid")
    monkeypatch.setenv(telemetry_router.GRAFANA_TELEMETRY_DASHBOARD_ENV, "../escape")
    monkeypatch.setenv(telemetry_router.GRAFANA_MODEL_STATS_DASHBOARD_ENV, "good-uid_1")
    monkeypatch.setenv(telemetry_router.GRAFANA_LOKI_DATASOURCE_ENV, "bad;uid")
    monkeypatch.setenv(telemetry_router.GRAFANA_LOKI_SELECTOR_ENV, '{job="a\\"b"}')
    cfg = telemetry_router.observability_links_config(telemetry_query.TRUSTED_CALLER)
    assert cfg["grafana_state"] == "configured"
    assert cfg["dashboards"] == {"telemetry": None, "model_stats": "good-uid_1", "process": "lu-process"}
    assert cfg["loki"] == {"datasource_uid": None, "selector": None}
    assert telemetry_router._validate_loki_selector('{job="monitor", env=~"prod|stage"}') == '{job="monitor", env=~"prod|stage"}'
    assert telemetry_router._validate_loki_selector("{}") is None
    assert telemetry_router._validate_loki_selector('{job="unterminated}') is None

    # Public callers never receive host Grafana URL or custom env settings.
    pub_cfg = telemetry_router.observability_links_config(telemetry_query.PUBLIC_CALLER)
    assert pub_cfg["grafana_state"] == "trusted_caller_required"
    assert pub_cfg["grafana_url"] is None
    assert pub_cfg["dashboards"] == {"telemetry": None, "model_stats": None, "process": None}
    assert pub_cfg["loki"]["datasource_uid"] is None


def test_telemetry_page_renders_timeline_refusals_and_opsec_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: telemetry.html embeds localhost:PORT or 127.0.0.1:PORT literals, renders untrusted fields
    unescaped, conflates 404/503/unknown with empty healthy state, or drops Grafana/Loki links for trusted callers."""
    dashboards = machinery_path("api/dashboards")
    for asset in sorted(dashboards.iterdir()):
        if asset.is_file():
            content = asset.read_text(encoding="utf-8")
            assert re.search(r"localhost:\d+", content) is None, asset.name
            assert re.search(r"127\.0\.0\.1:\d+", content) is None, asset.name

    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setenv(telemetry_router.GRAFANA_URL_ENV, "https://grafana.example.invalid")
    context = fixture_context(tmp_path)
    context = replace(context, roots=replace(context.roots, dashboards_dir=dashboards))
    fixtures.build(context.roots.batch_state_dir.parent, NOW)
    _confirm_fixture_repos(context, monkeypatch)
    app = create_app(context, lifespan=_no_lifespan, product=ProductContribution())
    claude_run = {"run_nonce": "b" * 32, "agent": "claude", "status": "done", "repo": "pub", "model": "sonnet"}
    model = "claude-sonnet-5-5"
    reported = emit_mod.settlement_event({
        **claude_run, "task_id": "claude-reported", "resolved_model": model, "resolved_model_known": True,
        "usage": {"total_cost_usd": 0.125, "modelUsage": {
            model: {"canonicalModel": model, "costUSD": 0.125, "contextWindow": 1_000_000},
        }},
    }, now=NOW)
    legacy = emit_mod.settlement_event({**claude_run, "task_id": "claude-legacy"}, now=NOW)
    for event in (reported, legacy):
        assert emit_mod.emit_v2(event, context.roots.batch_state_dir) == "written"

    with _client(app) as trusted, _client(app, peer="203.0.113.9") as public:
        page_resp = trusted.get("/telemetry")
        assert page_resp.status_code == 200
        served_html = page_resp.text
        assert "__MACHINERY_" not in served_html
        assert 'href="/telemetry" aria-current="page"' in served_html
        assert re.search(r"localhost:\d+", served_html) is None
        assert re.search(r"127\.0\.0\.1:\d+", served_html) is None
        assert 'id="deploy-use-task"' not in served_html

        tasks_trusted = trusted.get("/api/telemetry/v1/tasks?hours=24").json()
        trace_public_task = trusted.get("/api/telemetry/v1/trace/heldout-fix-1").json()
        trace_private_task = trusted.get("/api/telemetry/v1/trace/heldout-capacity-1").json()
        claude_reported = public.get("/api/telemetry/v1/trace/claude-reported").json()
        claude_legacy = public.get("/api/telemetry/v1/trace/claude-legacy").json()
        cap_private_task = trusted.get("/api/telemetry/v1/capacity?task_id=heldout-capacity-1").json()
        triggers_pub = trusted.get("/api/telemetry/v1/triggers?repo=pub&pr=101").json()
        errors_trusted = trusted.get("/api/telemetry/v1/errors?hours=24").json()
        tasks_untrusted = public.get("/api/telemetry/v1/tasks?hours=24").json()
        refused_private = public.get("/api/telemetry/v1/trace/heldout-capacity-1")
        assert refused_private.status_code == 404

    payload = json.dumps({
        "tasksTrusted": tasks_trusted,
        "tracePublicTask": trace_public_task,
        "tracePrivateTask": trace_private_task,
        "claudeReported": claude_reported,
        "claudeLegacy": claude_legacy,
        "capPrivateTask": cap_private_task,
        "triggersPub": triggers_pub,
        "errorsTrusted": errors_trusted,
        "tasksUntrusted": tasks_untrusted,
    })
    node_script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require(process.argv[1]);
const html = fs.readFileSync(path.join(path.dirname(process.argv[1]), 'telemetry.html'), 'utf8');
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
const body = inline.slice(0, inline.indexOf('\nbindTelemetryPage();'));
const ui = new Function('Machinery', body + '\nreturn {state, renderTrace, renderTasks, renderErrors, renderDeployCheck, renderChips, buildGrafanaLinks, safeGrafanaBase, fetchTelemetry, navigateTo, syncFormInputs};')(M);
const data = JSON.parse(process.argv[2]);

// Trusted caller viewing public task: pipeline, timeline, triggers, Grafana & Loki links present.
const pubTraceHtml = ui.renderTrace(data.tracePublicTask, null, {
  taskId: 'heldout-fix-1',
  observability: data.tasksTrusted.result.observability,
  triggersDoc: data.triggersPub,
});
assert.match(pubTraceHtml, /Failed stage: CI/);
assert.match(pubTraceHtml, /https:\/\/grafana\.example\.invalid\/d\/lu-telemetry\?/);
assert.match(pubTraceHtml, /https:\/\/grafana\.example\.invalid\/d\/lu-model-stats\?/);
assert.match(pubTraceHtml, /https:\/\/grafana\.example\.invalid\/explore\?schemaVersion=1&amp;panes=/);
assert.match(pubTraceHtml, /heldout-fix-1/);
assert.match(pubTraceHtml, /rel="noopener noreferrer"/);

const claudeReported = ui.renderTrace(data.claudeReported, null, {taskId: 'claude-reported'});
assert.match(claudeReported, /Canonical model: claude-sonnet-5-5/);
assert.match(claudeReported, /Worker cost estimate \(USD\): \$0\.125/);
assert.match(claudeReported, /Context window: 1,000,000 tokens/);
const claudeLegacy = ui.renderTrace(data.claudeLegacy, null, {taskId: 'claude-legacy'});
assert.match(claudeLegacy, /Canonical model: unknown/);
assert.match(claudeLegacy, /Worker cost estimate \(USD\): unknown/);
assert.match(claudeLegacy, /Context window: unknown/);

// Trusted caller viewing private refusal task: private badge and admission_capacity refusal shown.
const privTraceHtml = ui.renderTrace(data.tracePrivateTask, null, {
  taskId: 'heldout-capacity-1',
  observability: data.tasksTrusted.result.observability,
  taskCapacityDoc: data.capPrivateTask,
});
assert.match(privTraceHtml, />private</);
assert.match(privTraceHtml, /admission_capacity/);

// Untrusted caller refusal (404): uniform refusal callout, Grafana links withheld.
const refusalHtml = ui.renderTrace(null, {status: 404, detail: 'not_found'}, {
  taskId: 'heldout-capacity-1',
  observability: data.tasksUntrusted.result.observability,
});
assert.match(refusalHtml, /not found \(or not visible in the current caller scope\)/);
assert.doesNotMatch(refusalHtml, /grafana\.example\.invalid/);

const untrustedIdle = ui.renderTrace(null, null, {
  taskId: '',
  observability: data.tasksUntrusted.result.observability,
});
assert.match(untrustedIdle, /shown only for trusted local callers/);
assert.doesNotMatch(untrustedIdle, /grafana\.example\.invalid/);

// A 503 and unknown capacity never paint as empty healthy state.
const unavailableHtml = ui.renderTrace(null, {status: 503, detail: 'telemetry_unavailable'}, {taskId: 'heldout-fix-1'});
assert.match(unavailableHtml, /store is unavailable/);
assert.match(unavailableHtml, /data-retry-trace/);
const unknownCapHtml = ui.renderErrors(data.errorsTrusted, null, {result: {state: 'unknown', settlements: null}}, null);
assert.match(unknownCapHtml, /Unknown \(no settlements observed in this window\)/);

// F2: rejected Loki selector (null) disables Loki queries & Explore links with explicit warning.
const badSelObs = {
  grafana_state: 'configured',
  grafana_url: 'https://grafana.example.invalid',
  dashboards: {telemetry: 'lu-telemetry', model_stats: 'lu-model-stats'},
  loki: {datasource_uid: 'loki', selector: null},
};
const badSelBuilt = ui.buildGrafanaLinks(badSelObs, {taskId: 'heldout-fix-1', traceId: 'a1'.repeat(16)});
assert.equal(badSelBuilt.queries.length, 0);
assert.equal(badSelBuilt.links.some(l => l.href.includes('/explore')), false);
const badSelHtml = ui.renderTrace(data.tracePublicTask, null, {taskId: 'heldout-fix-1', observability: badSelObs});
assert.match(badSelHtml, /Loki stream selector.*is invalid/);
assert.doesNotMatch(badSelHtml, /\/explore\?/);

// F5: own-task trace_id only (joined reviewer trace must not overwrite author trace or fabricate one).
const authorTrace = '11'.repeat(16);
const reviewerTrace = '99'.repeat(16);
const mixedTraceDoc = {
  caller_scope: 'trusted',
  result: {
    task_id: 'author-task',
    stages: {run: 'ok', review: 'ok'},
    failed_stage: null,
    unknown_stages: [],
    timeline: [
      {ts: '2026-11-28T06:00:00+00:00', stage: 'run', event_type: 'task.settled', outcome: 'ok', visibility: 'public', task_id: 'author-task', trace_id: authorTrace, span_id: 'aa'.repeat(8)},
      {ts: '2026-11-28T06:05:00+00:00', stage: 'review', event_type: 'review.round', outcome: 'ok', visibility: 'public', task_id: 'reviewer-task', trace_id: reviewerTrace, span_id: 'bb'.repeat(8)},
    ],
  },
};
const mixedHtml = ui.renderTrace(mixedTraceDoc, null, {taskId: 'author-task', observability: data.tasksTrusted.result.observability});
assert.match(mixedHtml, new RegExp(`Trace: <span class="mono">${authorTrace}</span>`));
assert.match(mixedHtml, new RegExp(`Loki trace_id query:</span> <code>[^<]*${authorTrace}[^<]*</code>`));
assert.doesNotMatch(mixedHtml, new RegExp(`Loki trace_id query:</span> <code>[^<]*${reviewerTrace}[^<]*</code>`));

const untracedAuthorDoc = {
  caller_scope: 'trusted',
  result: {
    task_id: 'author-untraced',
    stages: {run: 'ok', review: 'ok'},
    failed_stage: null,
    unknown_stages: [],
    timeline: [
      {ts: '2026-11-28T06:00:00+00:00', stage: 'run', event_type: 'task.settled', outcome: 'ok', visibility: 'public', task_id: 'author-untraced'},
      {ts: '2026-11-28T06:05:00+00:00', stage: 'review', event_type: 'review.round', outcome: 'ok', visibility: 'public', task_id: 'reviewer-task', trace_id: reviewerTrace, span_id: 'bb'.repeat(8)},
    ],
  },
};
const untracedHtml = ui.renderTrace(untracedAuthorDoc, null, {taskId: 'author-untraced', observability: data.tasksTrusted.result.observability});
assert.doesNotMatch(untracedHtml, /Loki trace_id query/);

// F8: full failure count in summary chip and truncation callout when failures list is capped.
const cappedErrorsDoc = {
  caller_scope: 'trusted',
  result: {
    failures_by_stage: {ci: 200, run: 41},
    failures_by_code: {'ci:failure': 200, 'run:failed': 41},
    unknown_by_stage: {},
    failures: Array.from({length: 200}, (_, i) => ({
      ts: '2026-11-28T06:00:00+00:00', stage: 'ci', event_type: 'ci.result', outcome: 'failed', visibility: 'public', task_id: `t-${i}`,
    })),
  },
};
ui.state.errorsDoc = cappedErrorsDoc;
assert.match(ui.renderChips(), /<b>241<\/b> failures/);
const cappedErrHtml = ui.renderErrors(cappedErrorsDoc, null, null, null);
assert.match(cappedErrHtml, /showing newest 200 of 241/);

// F9: CI / trigger rows without run_attempt render unbound badge with no inspect-tests button.
const unboundCiDoc = {
  caller_scope: 'trusted',
  result: {
    task_id: 't-unbound',
    stages: {ci: 'unknown'},
    failed_stage: null,
    unknown_stages: ['ci'],
    timeline: [
      {ts: '2026-11-28T06:00:00+00:00', stage: 'ci', event_type: 'ci.result', outcome: 'unknown', visibility: 'public', repo: 'pub', pr: 101, run_id: 777, ci_binding: 'ambiguous'},
      {ts: '2026-11-28T06:01:00+00:00', stage: 'ci', event_type: 'ci.result', outcome: 'failed', visibility: 'public', repo: 'pub', pr: 101, run_id: 778, run_attempt: 2, ci_binding: 'exact'},
    ],
  },
};
const unboundHtml = ui.renderTrace(unboundCiDoc, null, {
  taskId: 't-unbound',
  observability: data.tasksTrusted.result.observability,
  triggersDoc: {
    result: {
      heads: [{
        head_sha: 'a'.repeat(40),
        evidence: 'observed_trigger',
        review_rounds: [],
        ci_runs: 1,
        ci_bindings: {exact: 1},
        triggering_runs: [{event_type: 'ci.result', run_id: 777, run_attempt: null, conclusion: 'failure'}],
        candidate_only_failures: 0,
      }],
    },
  },
});
assert.match(unboundHtml, /unbound \(no attempt\)/);
assert.doesNotMatch(unboundHtml, /data-run-id="777"/);
assert.match(unboundHtml, /data-run-id="778" data-run-attempt="2"/);

// F1: navigateTo keeps state.taskId and #task-id-input in sync.
const fakeInputs = {
  'window-hours': {value: '24'},
  'task-id-input': {value: ''},
};
globalThis.document = {getElementById: id => fakeInputs[id] || null};
globalThis.history = {pushState() {}};
globalThis.location = {pathname: '/telemetry', search: ''};
globalThis.fetch = async () => ({ok: true, status: 200, text: async () => JSON.stringify(data.tracePublicTask)});
ui.navigateTo(24, 'heldout-fix-1');
assert.equal(ui.state.taskId, 'heldout-fix-1');
assert.equal(fakeInputs['task-id-input'].value, 'heldout-fix-1');

// F7 + XSS: reject percent-encoded dot segments, empty ?/#, unsafe schemes, and escape HTML.
for (const bad of ['javascript:alert(1)', '//evil.example', 'https://grafana.example.invalid?', 'https://grafana.example.invalid#', '/grafana/%2e%2e/x', 'https://grafana.example.invalid/obs/%2e%2e/x']) {
  assert.equal(ui.safeGrafanaBase(bad), null, bad);
}
const xssHtml = ui.renderTrace(null, {status: 404, detail: 'not_found'}, {taskId: '<img src=x onerror=alert(1)>'});
assert.doesNotMatch(xssHtml, /<img/);
assert.match(xssHtml, /&lt;img src=x onerror=alert\(1\)&gt;/);

// F3: stalled request times out and unblocks subsequent queued request; abort during body read throws AbortError.
(async () => {
  globalThis.fetch = (url, opts) => {
    if (String(url).includes('stall-test')) {
      return new Promise((_res, rej) => {
        opts.signal.addEventListener('abort', () => rej(Object.assign(new Error('aborted'), {name: 'AbortError'})));
      });
    }
    if (String(url).includes('abort-body-test')) {
      return Promise.resolve({
        ok: true,
        status: 200,
        text: () => new Promise((_res, rej) => {
          opts.signal.addEventListener('abort', () => rej(Object.assign(new Error('aborted'), {name: 'AbortError'})));
          queueMicrotask(() => abortBodyController.abort());
        }),
      });
    }
    return Promise.resolve({ok: true, status: 200, text: async () => JSON.stringify({ok: true})});
  };
  const abortBodyController = new AbortController();
  const p1 = ui.fetchTelemetry('/api/telemetry/v1/tasks?hours=24&stall-test=1', null, 40).catch(e => e);
  const p2 = ui.fetchTelemetry('/api/telemetry/v1/trace/heldout-fix-1', null, 500);
  const [r1, r2] = await Promise.all([p1, p2]);
  assert.equal(r1.detail, 'timeout');
  assert.deepEqual(r2, {ok: true});

  const r3 = await ui.fetchTelemetry('/api/telemetry/v1/errors?hours=24&abort-body-test=1', abortBodyController.signal, 500).catch(e => e);
  assert.equal(r3.name, 'AbortError');
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    ran = subprocess.run(
        ["node", "-e", node_script, str(dashboards / "machinery.js"), payload],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def _run_telemetry_browser_probe(
    chrome: str,
    *,
    html: str,
    css_bytes: bytes,
    js_bytes: bytes,
    trace_payload: bytes,
    readiness_timeout_s: float = 90.0,
) -> dict[str, object]:
    """Load telemetry.html in headless Chrome (1280px and 390px iframes) and wait for its readiness POST.

    Uses an explicit readiness callback (/probe-result or /probe-error) plus a process-exit watcher
    instead of --virtual-time-budget/--dump-dom so completion does not burn virtual timer ticks or
    race a short fixed wall-clock timeout under CI load. The 90s watchdog stays below the 120s CI
    per-test timeout so diagnostics and Chrome process-group teardown always complete first.
    """
    import http.server
    import os
    import signal
    import tempfile
    import threading

    telemetry_bytes = html.replace("__MACHINERY_NAV__", "").encode("utf-8")
    empty_errors = json.dumps({
        "caller_scope": "trusted",
        "provenance": {"source": ["telemetry-event.v2:public"]},
        "freshness": {"events_last_ts": None, "dataset_last_ts": None},
        "denominators": {"events_considered": 0, "events_read": 0, "log_complete": True, "log_loss": {}},
        "result": {
            "failures_by_stage": {}, "failures_by_code": {}, "unknown_by_stage": {}, "unknown_by_reason": {},
            "review_outcomes": {"approved": 0, "changes_requested": 0, "unrecorded": 0}, "delegated": 0,
            "failures": [], "failures_total": 0, "filter": {"stage": None, "failure_code": None}, "events_by_host": {},
        },
    }).encode("utf-8")
    empty_cap = json.dumps({
        "caller_scope": "trusted",
        "provenance": {"source": ["telemetry-event.v2:public"]},
        "freshness": {"events_last_ts": None, "dataset_last_ts": None},
        "denominators": {"events_considered": 0, "log_complete": True},
        "result": {"state": "unknown", "settlements_by_host": {}},
    }).encode("utf-8")
    empty_servers = json.dumps({
        "availability": "ok",
        "provenance": {"source": ["prometheus:node"]},
        "result": {"servers": []},
    }).encode("utf-8")
    empty_tasks = json.dumps({
        "caller_scope": "trusted",
        "provenance": {"source": ["telemetry-event.v2:public"]},
        "freshness": {"events_last_ts": None, "dataset_last_ts": None},
        "denominators": {"events_considered": 0, "log_complete": True},
        "result": {"tasks": [], "host_ids": [], "total_tasks": 0, "tasks_truncated": False},
    }).encode("utf-8")
    empty_owner_waits = json.dumps({
        "response_schema_version": "owner_waits.v1",
        "availability": "available",
        "as_of": "2026-12-11T10:00:00Z",
        "items": [],
        "total": 0,
    }).encode("utf-8")
    probe_host = (
        b"<!doctype html><html><head><meta charset='utf-8'></head><body style='margin:0'>"
        b"<iframe id='desktop' src='/telemetry?task_id=t-layout' style='width:1280px;height:900px;border:0'></iframe>"
        b"<iframe id='mobile' src='/telemetry?task_id=t-layout' style='width:390px;height:900px;border:0'></iframe>"
        b"<pre id='probe-out'></pre>"
        b"<script>"
        b"let finished = false;"
        b"function postSignal(path, body) {"
        b"  if (finished) return;"
        b"  finished = true;"
        b"  fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body, keepalive: true});"
        b"}"
        b"function reportError(msg) {"
        b"  postSignal('/probe-error', JSON.stringify({error: String(msg || 'unknown probe error')}));"
        b"}"
        b"window.addEventListener('error', ev => reportError(ev.message || 'window error'));"
        b"window.addEventListener('unhandledrejection', ev => reportError(ev.reason || 'unhandled rejection'));"
        b"function frameStatus(id) {"
        b"  const f = document.getElementById(id);"
        b"  const doc = f && f.contentDocument;"
        b"  if (!doc || doc.readyState !== 'complete' || !doc.location || doc.location.pathname !== '/telemetry') return '';"
        b"  return (doc.getElementById('telemetry-status')?.textContent || '').trim();"
        b"}"
        b"function measure(id) {"
        b"  const f = document.getElementById(id);"
        b"  const win = f && f.contentWindow;"
        b"  const doc = f && f.contentDocument;"
        b"  if (!win || !doc || doc.readyState !== 'complete') return null;"
        b"  if (!doc.location || doc.location.pathname !== '/telemetry') return null;"
        b"  const p = doc.querySelector('.pipeline');"
        b"  const details = doc.querySelector('#trace-content td[data-label=Details]');"
        b"  const stages = p ? Array.from(p.querySelectorAll('.pstage')) : [];"
        b"  if (!p || !stages.length || !details) return null;"
        b"  const cs = win.getComputedStyle(p);"
        b"  const bounds = details.getBoundingClientRect();"
        b"  return {"
        b"    innerWidth: win.innerWidth,"
        b"    count: stages.length,"
        b"    tops: stages.map(el => Math.round(el.getBoundingClientRect().top)),"
        b"    overflowX: cs.overflowX,"
        b"    scrollWidth: p.scrollWidth,"
        b"    clientWidth: p.clientWidth,"
        b"    traceDetails: details.textContent,"
        b"    detailsOnScreen: bounds.left >= 0 && bounds.right <= doc.documentElement.clientWidth"
        b"      && details.scrollWidth <= details.clientWidth"
        b"  };"
        b"}"
        b"function tryFinish() {"
        b"  if (finished) return true;"
        b"  const d = measure('desktop');"
        b"  const m = measure('mobile');"
        b"  if (d && m) {"
        b"    const payload = JSON.stringify({desktop: d, mobile: m});"
        b"    document.getElementById('probe-out').textContent = payload;"
        b"    postSignal('/probe-result', payload);"
        b"    return true;"
        b"  }"
        b"  const settled = s => s.includes('Loaded trace for t-layout.') || s.includes('Failed to load') || s.includes('not found');"
        b"  for (const [id, measured] of [['desktop', d], ['mobile', m]]) {"
        b"    if (!measured) {"
        b"      const st = frameStatus(id);"
        b"      if (settled(st)) {"
        b"        reportError(`${id} trace settled without pipeline/details (${st})`);"
        b"        return true;"
        b"      }"
        b"    }"
        b"  }"
        b"  return false;"
        b"}"
        b"function watchFrame(id) {"
        b"  const f = document.getElementById(id);"
        b"  const attach = () => {"
        b"    if (tryFinish()) return;"
        b"    const win = f.contentWindow;"
        b"    const doc = f.contentDocument;"
        b"    if (win) {"
        b"      win.addEventListener('error', ev => reportError(`${id}: ${ev.message}`));"
        b"      win.addEventListener('unhandledrejection', ev => reportError(`${id}: ${ev.reason}`));"
        b"    }"
        b"    if (doc && doc.body) {"
        b"      const obs = new MutationObserver(() => { if (tryFinish()) obs.disconnect(); });"
        b"      obs.observe(doc.body, {childList: true, subtree: true, characterData: true});"
        b"    }"
        b"  };"
        b"  f.addEventListener('load', attach);"
        b"  if (f.contentDocument && f.contentDocument.readyState === 'complete') attach();"
        b"}"
        b"watchFrame('desktop');"
        b"watchFrame('mobile');"
        b"</script></body></html>"
    )

    state_lock = threading.Lock()
    probe_state: dict[str, str | None] = {"payload": None, "error": None}
    seen_paths: list[str] = []
    ready_event = threading.Event()

    class _FixtureHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            with state_lock:
                seen_paths.append(f"GET {path}")
            routes: dict[str, tuple[str, bytes]] = {
                "/probe": ("text/html; charset=utf-8", probe_host),
                "/telemetry": ("text/html; charset=utf-8", telemetry_bytes),
                "/machinery.css": ("text/css; charset=utf-8", css_bytes),
                "/machinery.js": ("application/javascript; charset=utf-8", js_bytes),
                "/api/telemetry/v1/trace": ("application/json", trace_payload),
                "/api/telemetry/v1/errors": ("application/json", empty_errors),
                "/api/telemetry/v1/capacity": ("application/json", empty_cap),
                "/api/telemetry/v1/servers": ("application/json", empty_servers),
                "/api/telemetry/v1/tasks": ("application/json", empty_tasks),
                "/api/telemetry/v1/tests": ("application/json", b"{}"),
                "/api/telemetry/v1/triggers": ("application/json", b"{}"),
                "/api/ops/v1/owner-waits": ("application/json", b'{"items":[]}'),
                "/api/state/owner-waits/v1": ("application/json", empty_owner_waits),
                "/api/meta": ("application/json", b"{}"),
            }
            if path.startswith("/api/telemetry/v1/trace/"):
                path = "/api/telemetry/v1/trace"
            if path in routes:
                ctype, payload = routes[path]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
            should_signal = False
            with state_lock:
                seen_paths.append(f"POST {path}")
                if path == "/probe-result" and probe_state["payload"] is None:
                    probe_state["payload"] = body
                    should_signal = True
                elif path == "/probe-error" and probe_state["error"] is None:
                    probe_state["error"] = body
                    should_signal = True
            self.send_response(204)
            self.end_headers()
            if should_signal:
                ready_event.set()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    started = time.monotonic()
    exit_code: int | None = None
    stderr_text = ""
    try:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="ct_") as short_dir:
            chrome_env = {**os.environ, "TMPDIR": short_dir, "XDG_CONFIG_HOME": short_dir, "XDG_CACHE_HOME": short_dir}
            stderr_path = Path(short_dir) / "chrome.stderr"
            with stderr_path.open("wb") as stderr_file:
                proc = subprocess.Popen(
                    [
                        chrome,
                        "--headless=new",
                        "--disable-gpu",
                        "--no-sandbox",
                        "--disable-background-networking",
                        "--disable-component-update",
                        "--disable-sync",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-extensions",
                        "--disable-dev-shm-usage",
                        "--remote-debugging-port=0",
                        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost , EXCLUDE ::1",
                        f"--user-data-dir={short_dir}/u",
                        "--window-size=1400,1900",
                        f"http://127.0.0.1:{port}/probe",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    env=chrome_env,
                    start_new_session=True,
                )
                try:
                    def _watch_proc() -> None:
                        proc.wait()
                        ready_event.set()

                    watcher = threading.Thread(target=_watch_proc, daemon=True)
                    watcher.start()
                    ready_event.wait(timeout=readiness_timeout_s)
                    exit_code = proc.poll()
                finally:
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGTERM)
                            proc.wait(timeout=5)
                        except (OSError, subprocess.TimeoutExpired):
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                                proc.wait(timeout=5)
                            except (OSError, subprocess.TimeoutExpired):
                                pass
            stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")[-1500:]
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)

    elapsed_s = time.monotonic() - started
    with state_lock:
        payload_text = probe_state["payload"]
        error_text = probe_state["error"]
        requests_seen = list(seen_paths)
    assert error_text is None, (
        f"telemetry browser probe reported error after {elapsed_s:.2f}s: {error_text} "
        f"(requests={requests_seen}, stderr={stderr_text!r})"
    )
    assert payload_text is not None and payload_text.strip(), (
        f"telemetry browser probe did not reach readiness within {readiness_timeout_s:.0f}s "
        f"(elapsed={elapsed_s:.2f}s, exit_code={exit_code}, requests={requests_seen}, stderr={stderr_text!r})"
    )
    return json.loads(payload_text)


def test_telemetry_page_failure_first_source_age_unknown_and_gemini_labels() -> None:
    """Defect class: telemetry.html buries failures below a blank picker, wraps 6 pipeline stages onto
    multiple rows or drops horizontal scrolling at mobile widths (F10), hides per-dataset source/age metadata,
    conflates missing telemetry coverage with healthy zero counts (F13), omits model-stats provenance on weekly
    process report metrics/bottlenecks (F14), omits clickable filters beyond 10 failure codes (F15), coerces
    missing counts to 0, or prints raw 'agy' / 'Slice 4' labels."""
    import shutil

    dashboards = machinery_path("api/dashboards")
    html = (dashboards / "telemetry.html").read_text(encoding="utf-8")

    # Layout order: What failed (#errors) leads before Task trace (#picker) and Recent tasks (#tasks).
    errors_pos = html.index('id="errors"')
    picker_pos = html.index('id="picker"')
    tasks_pos = html.index('id="tasks"')
    assert errors_pos < picker_pos < tasks_pos
    assert "Slice 4" not in html

    # F7/F10: Render the ACTUAL production telemetry.html (real renderTrace(), machinery.css, machinery.js)
    # in headless Chrome inside real 1280px and 390px iframes, waiting on an explicit /probe-result readiness
    # POST rather than --virtual-time-budget/--dump-dom behind a fixed 30s timeout.
    chrome = (
        shutil.which("google-chrome")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or ("/opt/google/chrome/chrome" if Path("/opt/google/chrome/chrome").is_file() else None)
    )
    assert chrome is not None, "headless browser binary required for computed pipeline layout check"

    css_bytes = (dashboards / "machinery.css").read_bytes()
    js_bytes = (dashboards / "machinery.js").read_bytes()
    trace_payload = json.dumps({
        "caller_scope": "trusted",
        "provenance": {"source": ["telemetry-event.v2:public"]},
        "freshness": {"events_last_ts": "2026-12-11T10:00:00+00:00", "dataset_last_ts": "2026-12-11T10:00:00+00:00"},
        "denominators": {"events_considered": 6, "log_complete": True},
        "result": {
            "task_id": "t-layout",
            "stages": {
                "admission": "ok", "run": "ok", "review": "ok",
                "ci": "ok", "merge_group": "ok", "landing": "ok",
            },
            "failed_stage": None,
            "unknown_stages": [],
            "unknown_reasons": {},
            "prs": [],
            "timeline": [{
                "task_id": "t-layout",
                "ts": "2026-12-11T10:00:00+00:00",
                "stage": "run",
                "event_type": "task.settled",
                "status": "done",
                "agent": "claude",
                "canonical_model": "claude-sonnet-5-5",
                "vendor_cost_usd": 0.1875,
                "context_window_tokens": 1_000_000,
            }],
            "timeline_total": 1,
            "runs": [],
            "records": None,
        },
    }).encode("utf-8")
    measured = _run_telemetry_browser_probe(
        chrome,
        html=html,
        css_bytes=css_bytes,
        js_bytes=js_bytes,
        trace_payload=trace_payload,
    )
    desktop, mobile = measured["desktop"], measured["mobile"]
    assert isinstance(desktop, dict) and isinstance(mobile, dict)
    assert desktop["innerWidth"] == 1280, desktop
    assert mobile["innerWidth"] == 390, mobile
    for label, view in (("desktop", desktop), ("mobile", mobile)):
        assert view["count"] == 6, f"{label}: {view}"
        assert max(view["tops"]) - min(view["tops"]) <= 1, f"{label}: {view}"
    assert mobile["scrollWidth"] > mobile["clientWidth"], mobile
    assert mobile["overflowX"] in {"auto", "scroll"}, mobile
    assert mobile["detailsOnScreen"], mobile
    assert "Canonical model: claude-sonnet-5-5" in mobile["traceDetails"]
    assert "Worker cost estimate (USD): $0.1875" in mobile["traceDetails"]
    assert "Context window: 1,000,000 tokens" in mobile["traceDetails"]

    node_script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require(process.argv[1]);
const html = fs.readFileSync(path.join(path.dirname(process.argv[1]), 'telemetry.html'), 'utf8');
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
const body = inline.slice(0, inline.indexOf('\nbindTelemetryPage();'));
const ui = new Function('Machinery', body + '\nreturn {state, sectionAgeLabel, renderTrace, renderTasks, renderErrors, renderChips, renderDeployCheck, renderProcessReport, displayAgent};')(M);

function cellsByLabel(fragment, label) {
  const results = [];
  const tdRe = /<td\b([^>]*)>([\s\S]*?)<\/td>/g;
  for (const m of fragment.matchAll(tdRe)) {
    const attrs = m[1];
    const lblMatch = attrs.match(/\bdata-label="([^"]*)"/);
    if (lblMatch && lblMatch[1] === label) {
      results.push({attrs, text: m[2].replace(/<[^>]+>/g, '').trim()});
    }
  }
  return results;
}

// 1. Source, denominator, and age shown per dataset; missing delegated/unknown stay unknown (never 0).
const errorsDoc = {
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:00:00+00:00'},
  denominators: {events_considered: 42, log_complete: true},
  result: {
    failures_by_stage: {admission: 2, ci: 1},
    failures_by_code: {'admission:admission_capacity': 2, 'ci:failure': 1},
    unknown_by_stage: {ci: 1},
    unknown_by_reason: {missing_junit: 1},
    review_outcomes: {approved: 3},
    delegated: null,
    failures: [
      {ts: '2026-12-11T10:00:00+00:00', stage: 'admission', event_type: 'task.settled', outcome: 'failed', task_id: 't-adm', agent: 'agy', model: 'gemini-4-neon', never_started_reason: 'admission_capacity', failure_code: 'admission_capacity'},
      {ts: '2026-12-11T09:59:00+00:00', stage: 'ci', event_type: 'ci.result', outcome: 'failed', task_id: 't-ci', conclusion: 'failure', failure_code: 'failure'},
      {ts: '2026-12-11T09:58:00+00:00', stage: 'run', event_type: 'task.settled', outcome: 'failed', task_id: 't-to', status: 'timeout', failure_code: 'reason_unknown'},
    ],
  },
};
const capacityDoc = {
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T09:55:00+00:00'},
  denominators: {events_considered: 12, log_complete: true},
  result: {state: 'observed', settlements: 12, admitted: 10, constraint_recorded: 2, unknown: 0, constraints: {admission_capacity: 2}},
};
const errHtml = ui.renderErrors(errorsDoc, null, capacityDoc, null);
assert.match(errHtml, /Failures — Source: telemetry-event\.v2:public/);
assert.match(errHtml, /Considered: 42 events/);
assert.match(errHtml, /Latest event: 11 December, \d{2}:\d{2}/);
assert.doesNotMatch(errHtml, /2026-12-11|\bUTC\b/);
assert.match(errHtml, /<li><span>delegated<\/span><span class="val">unknown<\/span><\/li>/);
assert.match(errHtml, /Gemini \/ gemini-4-neon/);
assert.doesNotMatch(errHtml, /agy \/ gemini-4-neon/);

// F1: Absent events_last_ts on a populated window reports unknown event age (never "no events in window").
const populatedMissingTs = {
  generated_at: '2026-12-11T10:05:00+00:00',
  freshness: {events_last_ts: null},
  denominators: {events_considered: 23},
};
const popLabel = ui.sectionAgeLabel(populatedMissingTs, 'Loading', Date.parse('2026-12-11T10:06:00Z'));
assert.match(popLabel, /Checked 11 December/);
assert.doesNotMatch(popLabel, /no events in window/i);
const emptyWin = {
  generated_at: '2026-12-11T10:05:00+00:00',
  freshness: {events_last_ts: null},
  denominators: {events_considered: 0},
};
assert.match(ui.sectionAgeLabel(emptyWin, 'Loading', Date.parse('2026-12-11T10:06:00Z')), /No events in window/);

// 2. Stage and failure-code click filters narrow the failures table cleanly (honoring backend failure_code first).
const ciOnlyHtml = ui.renderErrors(errorsDoc, null, null, null, {stage: 'ci'});
assert.match(ciOnlyHtml, /Filtered by stage: CI/);
assert.match(ciOnlyHtml, /t-ci/);
assert.doesNotMatch(ciOnlyHtml, /t-adm/);

const codeOnlyHtml = ui.renderErrors(errorsDoc, null, null, null, {code: 'admission:admission_capacity'});
assert.match(codeOnlyHtml, /Filtered by code: admission:admission_capacity/);
assert.match(codeOnlyHtml, /t-adm/);
assert.doesNotMatch(codeOnlyHtml, /t-ci/);

const backendCodeHtml = ui.renderErrors(errorsDoc, null, null, null, {code: 'run:reason_unknown'});
assert.match(backendCodeHtml, /t-to/);
assert.doesNotMatch(backendCodeHtml, /t-adm/);

// 3. Missing review_rounds renders unknown (never 0) and raw 'agy' displays as Gemini while staying searchable.
const tasksDoc = {
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {},
  denominators: {events_considered: 1, log_complete: true},
  result: {
    total_tasks: 1,
    tasks_truncated: false,
    tasks: [{
      task_id: 't-gem',
      last_ts: '2026-12-11T10:00:00+00:00',
      host_id: 'host-a',
      visibility: 'public',
      repo: 'machinery',
      agent: 'agy',
      model: 'gemini-4-neon',
      stages: {run: 'ok'},
      review_rounds: null,
      status: 'done',
    }],
  },
};
const tasksHtml = ui.renderTasks(tasksDoc, null, {search: 'gemini', mode: 'all'});
assert.match(tasksHtml, /Event age unknown/);
assert.match(tasksHtml, /Gemini \/ gemini-4-neon/);
const reviewCells = cellsByLabel(tasksHtml, 'Reviews');
assert.equal(reviewCells.length, 1);
assert.equal(reviewCells[0].text, 'unknown');
assert.match(ui.renderTasks(tasksDoc, null, {search: 'agy', mode: 'all'}), /t-gem/);

// 4. Missing candidate_only_failures and deploy judged/failed stay unknown (never 0) + subpanels show own source/age.
const traceUnknownHtml = ui.renderTrace(
  {
    caller_scope: 'trusted',
    provenance: {source: ['telemetry-event.v2:public']},
    freshness: {events_last_ts: '2026-12-11T10:00:00+00:00'},
    result: {task_id: 't-tr', stages: {run: 'ok'}, failed_stage: null, unknown_stages: [], prs: [{repo: 'pub', number: 7}], timeline: []},
  },
  null,
  {
    taskId: 't-tr',
    testsTarget: {repo: 'pub', runId: 55, runAttempt: 1},
    testsDoc: {
      provenance: {source: ['telemetry-event.v2:public']},
      freshness: {events_last_ts: '2026-12-11T09:41:00+00:00'},
      result: {evidence: 'exact_attempt_junit', run_attempt: 1, recorded_attempts: [1], conclusion: 'success', ci_binding: 'exact', failing_tests: []},
    },
    triggersDoc: {
      provenance: {source: ['telemetry-event.v2:public']},
      freshness: {events_last_ts: '2026-12-11T09:42:00+00:00'},
      result: {
        heads: [{head_sha: 'a'.repeat(40), evidence: 'exact_pass', review_rounds: [], ci_runs: 1, ci_bindings: {exact: 1}, triggering_runs: [], candidate_only_failures: null}],
      },
    },
    taskCapacityDoc: {
      provenance: {source: ['telemetry-event.v2:public']},
      freshness: {events_last_ts: '2026-12-11T09:43:00+00:00'},
      result: {latest: 'admitted', attempts: [{ts: '2026-12-11T09:43:00+00:00', host_id: 'host-a', run_nonce: 'n1', status: 'done', admission: 'admitted'}]},
    },
  },
);
assert.match(traceUnknownHtml, /Latest event: 11 December, \d{2}:41/);
assert.match(traceUnknownHtml, /Latest event: 11 December, \d{2}:42/);
assert.match(traceUnknownHtml, /Latest event: 11 December, \d{2}:43/);
const candCells = cellsByLabel(traceUnknownHtml, 'Candidate-only failures');
assert.equal(candCells.length, 1);
assert.equal(candCells[0].text, 'unknown');

const deployUnknownHtml = ui.renderDeployCheck({
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  generated_at: '2026-12-11T10:05:00+00:00',
  result: {verdict: 'insufficient_data', live_revision: null, live_revision_state: 'unknown', min_samples: 5, baseline: {}, after: {}, new_failure_codes: []},
}, null);
assert.match(deployUnknownHtml, /Source: telemetry-event\.v2:public/);
assert.deepEqual(cellsByLabel(deployUnknownHtml, 'Judged').map(c => c.text), ['unknown', 'unknown']);
assert.deepEqual(cellsByLabel(deployUnknownHtml, 'Failed').map(c => c.text), ['unknown', 'unknown']);

// F13a: Missing telemetry coverage (empty store, log_complete=false) keeps heading and chip unknown (never 0).
const stripTags = s => s.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
const missingCovDoc = {
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: null, dataset_last_ts: null},
  denominators: {events_read: 0, events_considered: 0, log_complete: false, log_loss: {public: null}},
  result: {
    failures_by_stage: {}, failures_by_code: {}, unknown_by_stage: {}, unknown_by_reason: {},
    review_outcomes: {approved: 0, changes_requested: 0, unrecorded: 0}, delegated: 0,
    failures_total: 0, filter: {stage: null, failure_code: null}, failures: [],
  },
};
const missingCovHtml = ui.renderErrors(missingCovDoc, null, null, null);
assert.doesNotMatch(missingCovHtml, /is-ok/);
assert.match(missingCovHtml, /Failure count unknown \(event log incomplete\)/);
assert.match(stripTags(missingCovHtml), /Recent failures \(unknown\)/);
assert.doesNotMatch(stripTags(missingCovHtml), /Recent failures \(0\)/);
ui.state.errorsDoc = missingCovDoc;
const missingCovChipText = stripTags(ui.renderChips());
assert.match(missingCovChipText, /\bunknown failures\b/);
assert.doesNotMatch(missingCovChipText, /\b0(?:\s+seen)? failures\b/);

// F13b: Older retained event outside selected window (events_read=1, events_considered=0, log_complete=false) stays unknown.
const outsideWindowDoc = {
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T02:00:00+00:00', dataset_last_ts: null},
  denominators: {events_read: 1, events_considered: 0, log_complete: false, log_loss: {public: {dropped: {}, emit_errors: 0, last_loss_at: null}}},
  result: {
    failures_by_stage: {}, failures_by_code: {}, unknown_by_stage: {}, unknown_by_reason: {},
    review_outcomes: {approved: 0, changes_requested: 0, unrecorded: 0}, delegated: 0,
    failures_total: 0, filter: {stage: null, failure_code: null}, failures: [],
  },
};
const outsideWindowHtml = ui.renderErrors(outsideWindowDoc, null, null, null);
assert.doesNotMatch(outsideWindowHtml, /is-ok/);
assert.doesNotMatch(outsideWindowHtml, /0 seen/);
assert.match(outsideWindowHtml, /Failure count unknown \(event log incomplete\)/);
assert.match(stripTags(outsideWindowHtml), /Recent failures \(unknown\)/);
ui.state.errorsDoc = outsideWindowDoc;
const outsideWindowChipText = stripTags(ui.renderChips());
assert.match(outsideWindowChipText, /\bunknown failures\b/);
assert.doesNotMatch(outsideWindowChipText, /\b0(?:\s+seen)? failures\b/);

// F13c: Incomplete log with observed events in selected window labels heading and chip as seen (never green ok).
const partialCovDoc = {
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:00:00+00:00', dataset_last_ts: '2026-12-11T10:00:00+00:00'},
  denominators: {events_read: 5, events_considered: 5, log_complete: false, log_loss: {public: {dropped: {busy: 1}, emit_errors: 0, last_loss_at: '2026-12-11T09:50:00+00:00'}}},
  result: {
    failures_by_stage: {}, failures_by_code: {}, unknown_by_stage: {}, unknown_by_reason: {},
    review_outcomes: {approved: 0, changes_requested: 0, unrecorded: 0}, delegated: 0,
    failures_total: 0, filter: {stage: null, failure_code: null}, failures: [],
  },
};
const partialCovHtml = ui.renderErrors(partialCovDoc, null, null, null);
assert.doesNotMatch(partialCovHtml, /is-ok/);
assert.match(partialCovHtml, /0 seen/);
assert.match(stripTags(partialCovHtml), /Recent failures \(0 seen\)/);
ui.state.errorsDoc = partialCovDoc;
const partialCovChipText = stripTags(ui.renderChips());
assert.match(partialCovChipText, /\b0 seen failures\b/);

// F14: Process report shows model_stats read time in local time without UTC.
const procHtml = ui.renderProcessReport({
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: null, dataset_last_ts: null, model_stats_read_at: '2026-12-11T11:30:00+00:00'},
  denominators: {events_read: 0, events_considered: 0, log_complete: true},
  result: {
    weeks: {this_week: {since: '2026-12-04T12:00:00+00:00', until: '2026-12-11T12:00:00+00:00'}, last_week: {since: '2026-11-27T12:00:00+00:00', until: '2026-12-04T12:00:00+00:00'}},
    event_log_retained_since: '2026-12-01T00:00:00+00:00',
    bottleneck: {metric: 'worker_done_rate', title: 'Worker outcomes: done', this_week: 0.8, last_week: 0.95, adverse_score: 0.15, basis: 'full_weeks'},
    gaps: {},
    events_by_host: {},
    metrics: [
      {id: 'worker_done_rate', title: 'Worker outcomes: done', unit: 'rate', source: 'model_stats', definition: 'done share',
       this_week: {value: 0.8, denominator: 20, known: 20, unknown_share: 0}, last_week: {value: 0.95, denominator: 20, known: 20, unknown_share: 0},
       change: {state: 'worse', adverse_score: 0.15, basis: 'full_weeks'}},
      {id: 'ci_failure_rate', title: 'PR CI failure rate', unit: 'rate', source: 'telemetry', definition: 'ci fail share',
       this_week: {value: null, reason: 'no_events'}, last_week: {value: null, reason: 'no_events'},
       change: {state: 'unknown', adverse_score: null, basis: 'full_weeks'}},
    ],
  },
}, null, null);
assert.match(procHtml, /Model stats — read 11 December, \d{2}:30/);
assert.match(procHtml, /Top bottleneck:[\s\S]*Worker outcomes: done/);
assert.doesNotMatch(procHtml, /\bUTC\b|2026-12-11/);

// F15: Failure codes beyond top 10 remain clickable inside expandable <details> filter buttons.
const twelveCodes = {};
for (let i = 1; i <= 10; i++) twelveCodes[`admission:reason_${String(i).padStart(2, '0')}`] = 20 - i;
twelveCodes['ci:failure'] = 2;
twelveCodes['ci:timed_out'] = 1;
const manyCodesHtml = ui.renderErrors({
  caller_scope: 'trusted',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:00:00+00:00', dataset_last_ts: '2026-12-11T10:00:00+00:00'},
  denominators: {events_read: 50, events_considered: 50, log_complete: true},
  result: {
    failures_by_stage: {admission: 145, ci: 3},
    failures_by_code: twelveCodes,
    unknown_by_stage: {}, unknown_by_reason: {},
    review_outcomes: {approved: 0, changes_requested: 0, unrecorded: 0}, delegated: 0,
    failures_total: 148, filter: {stage: null, failure_code: null}, failures: [],
  },
}, null, null, null);
const disclosureMatches = [...manyCodesHtml.matchAll(/<details\b[^>]*>([\s\S]*?)<\/details>/g)];
const overflowDisclosure = disclosureMatches.find(
  m => /data-filter-failure-code="ci:failure"/.test(m[1]) && /data-filter-failure-code="ci:timed_out"/.test(m[1]),
);
assert.ok(overflowDisclosure, 'expected a <details> disclosure containing both overflow failure-code filter buttons');
const outsideOverflowDisclosure = manyCodesHtml.replace(overflowDisclosure[0], '');
assert.doesNotMatch(outsideOverflowDisclosure, /data-filter-failure-code="ci:failure"/);
assert.doesNotMatch(outsideOverflowDisclosure, /data-filter-failure-code="ci:timed_out"/);
"""
    ran = subprocess.run(
        ["node", "-e", node_script, str(dashboards / "machinery.js")],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_telemetry_errors_envelope_freshness_and_pre_truncation_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: _Read.envelope overwrites events_last_ts with healthy loss-counter last_loss_at=None,
    or /api/telemetry/v1/errors truncates failures to 200 before applying stage/failure_code filters so older
    counted failures cannot be reached."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(emit_mod, "_emitter_host_id", lambda: "srv-main")
    context = fixture_context(tmp_path)
    batch_state = context.roots.batch_state_dir
    batch_state.mkdir(parents=True, exist_ok=True)

    # Emit 1 older run:timeout failure followed by 205 newer ci:failure events through the real emitter.
    t_old = NOW - timedelta(minutes=210)
    fixtures._settle(
        batch_state,
        t_old,
        task_id="older-timeout-task",
        run_nonce="a" * 32,
        repo="pub",
        agent="codex",
        model="gpt-6.2-sol",
        status="timeout",
        finished_at=t_old.isoformat(),
    )
    for i in range(205):
        fixtures._ci(
            batch_state,
            NOW - timedelta(minutes=205 - i),
            repo="pub",
            pr=100,
            head="b" * 40,
            run_id=5000 + i,
            attempt=1,
            conclusion="failure",
            host_id="srv-main",
        )

    monkeypatch.setattr(telemetry_query, "_now", lambda: NOW)
    app = create_app(context, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app) as client:
        unfiltered = client.get("/api/telemetry/v1/errors?hours=24")
        assert unfiltered.status_code == 200
        body = unfiltered.json()
        # F1: Healthy scope loss counter has last_loss_at=None, but events_last_ts stays populated.
        assert body["denominators"]["events_considered"] == 206
        assert body["denominators"]["log_loss"]["public"]["last_loss_at"] is None
        assert body["freshness"]["events_last_ts"] is not None
        assert body["freshness"]["events_last_ts"].startswith((NOW - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S"))
        assert body["result"]["failures_by_code"]["ci:failure"] == 205
        assert body["result"]["failures_by_code"]["run:timeout"] == 1
        assert len(body["result"]["failures"]) == 200
        assert all(row.get("task_id") != "older-timeout-task" for row in body["result"]["failures"])

        # F3: Filtering by failure_code or stage applies BEFORE the 200-row limit while keeping window counts.
        by_code = client.get("/api/telemetry/v1/errors?hours=24&failure_code=run:timeout")
        assert by_code.status_code == 200
        code_body = by_code.json()
        assert code_body["result"]["failures_by_code"]["ci:failure"] == 205
        assert code_body["result"]["failures_total"] == 1
        assert [row.get("task_id") for row in code_body["result"]["failures"]] == ["older-timeout-task"]

        by_stage = client.get("/api/telemetry/v1/errors?hours=24&stage=run")
        assert by_stage.status_code == 200
        stage_body = by_stage.json()
        assert stage_body["result"]["failures_total"] == 1
        assert [row.get("task_id") for row in stage_body["result"]["failures"]] == ["older-timeout-task"]

        bad_stage = client.get("/api/telemetry/v1/errors?hours=24&stage=bogus")
        assert bad_stage.status_code == 422


def test_telemetry_servers_endpoint_and_ui_isolate_fixtures_redact_instances_and_keep_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: /api/telemetry/v1/servers leaks raw Prometheus instance/host/device labels, contacts live
    Prometheus from a fixture context, reports query evaluation time instead of PromQL timestamp() scrape time,
    fails to bind opaque telemetry host IDs, drops the second server slot, hides 5m load/CPUs when 1m load is
    absent, or coerces missing host metrics to 0."""
    # 1. Fixture context without monkeypatch never contacts live Prometheus and returns unknown slots.
    app = create_app(fixture_context(tmp_path), lifespan=_no_lifespan, product=ProductContribution())
    with _client(app) as client:
        iso = client.get("/api/telemetry/v1/servers")
        assert iso.status_code == 200
        assert iso.headers["cache-control"] == "no-store"
        iso_body = iso.json()
        assert iso_body["availability"] == "unknown"
        assert iso_body["reason"] == "isolated_context"
        assert [s["server_key"] for s in iso_body["result"]["servers"]] == ["main", "second"]
        assert all(s["host_id"] is None and s["observed_at"] is None for s in iso_body["result"]["servers"])
        assert all(s["load_1m"] is None and s["memory"] is None and s["disk_root"] is None for s in iso_body["result"]["servers"])

    # 2. Live Prometheus vector with node + node_remote: populates main/second, uses PromQL timestamp() for
    #    observed_at (NOT newer eval_ts), binds opaque host IDs, pairs root mounts, and drops raw scrape labels.
    eval_ts = 1796985600.0
    scrape_ts_main = 1796985000.0  # 10 minutes older than eval_ts
    sample_metrics = [
        {"metric": {"__name__": "up", "job": "node", "instance": "secret-main.internal:9100"}, "value": [eval_ts, "1"]},
        {"metric": {"__name__": "node_load1", "job": "node", "instance": "secret-main.internal:9100"}, "value": [eval_ts, "2.5"]},
        {"metric": {"__name__": "node_load5", "job": "node", "instance": "secret-main.internal:9100"}, "value": [eval_ts, "2.1"]},
        {"metric": {"__name__": "node_memory_MemTotal_bytes", "job": "node", "instance": "secret-main.internal:9100"}, "value": [eval_ts, str(32 * 1024**3)]},
        {"metric": {"__name__": "node_memory_MemAvailable_bytes", "job": "node", "instance": "secret-main.internal:9100"}, "value": [eval_ts, str(24 * 1024**3)]},
        {"metric": {"__name__": "up", "job": "node_remote", "instance": "10.99.88.77:9100", "host": "secret-second"}, "value": [eval_ts, "1"]},
        # Second server omits load_1m and timestamp() sample to prove independent 5m/CPU display and unknown scrape age.
        {"metric": {"__name__": "node_load5", "job": "node_remote", "instance": "10.99.88.77:9100", "host": "secret-second"}, "value": [eval_ts, "0.45"]},
        {"metric": {"__name__": "node_memory_MemTotal_bytes", "job": "node_remote", "instance": "10.99.88.77:9100", "host": "secret-second"}, "value": [eval_ts, str(32 * 1024**3)]},
        {"metric": {"__name__": "node_memory_MemAvailable_bytes", "job": "node_remote", "instance": "10.99.88.77:9100", "host": "secret-second"}, "value": [eval_ts, str(30 * 1024**3)]},
    ]
    sample_fs = [
        # Primary root mount plus a smaller overlay alias with a higher avail value:
        # size and avail must stay paired per (device, fstype), never mixed across mounts.
        {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node", "instance": "secret-main.internal:9100", "mountpoint": "/", "device": "/dev/sda1", "fstype": "ext4"}, "value": [eval_ts, str(300 * 1024**3)]},
        {"metric": {"__name__": "node_filesystem_free_bytes", "job": "node", "instance": "secret-main.internal:9100", "mountpoint": "/", "device": "/dev/sda1", "fstype": "ext4"}, "value": [eval_ts, str(75 * 1024**3)]},
        {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node", "instance": "secret-main.internal:9100", "mountpoint": "/", "device": "/dev/sda1", "fstype": "ext4"}, "value": [eval_ts, str(75 * 1024**3)]},
        {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node", "instance": "secret-main.internal:9100", "mountpoint": "/", "device": "overlay-secret", "fstype": "overlay"}, "value": [eval_ts, str(200 * 1024**3)]},
        {"metric": {"__name__": "node_filesystem_free_bytes", "job": "node", "instance": "secret-main.internal:9100", "mountpoint": "/", "device": "overlay-secret", "fstype": "overlay"}, "value": [eval_ts, str(180 * 1024**3)]},
        {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node", "instance": "secret-main.internal:9100", "mountpoint": "/", "device": "overlay-secret", "fstype": "overlay"}, "value": [eval_ts, str(180 * 1024**3)]},
        # Second server missing avail -> disk_root stays None (unknown), never 0.
        {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node_remote", "instance": "10.99.88.77:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(300 * 1024**3)]},
        {"metric": {"__name__": "node_filesystem_free_bytes", "job": "node_remote", "instance": "10.99.88.77:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(75 * 1024**3)]},
    ]
    sample_cpus = [
        {"metric": {"job": "node", "instance": "secret-main.internal:9100"}, "value": [eval_ts, "16"]},
        {"metric": {"job": "node_remote", "instance": "10.99.88.77:9100"}, "value": [eval_ts, "16"]},
    ]
    sample_timestamps = [
        {"metric": {"job": "node", "instance": "secret-main.internal:9100"}, "value": [eval_ts, str(scrape_ts_main)]},
    ]

    def fake_prom(query: str) -> list[dict[str, object]]:
        if query.startswith("timestamp("):
            return sample_timestamps
        if "node_cpu_seconds_total" in query:
            return sample_cpus
        if "node_filesystem_" in query:
            return sample_fs
        return sample_metrics

    monkeypatch.setattr(telemetry_router, "_prometheus_vector", fake_prom)
    monkeypatch.setattr(telemetry_router, "_server_host_ids", lambda: ("host-main", ("host-second",)))
    with _client(app) as client:
        resp = client.get("/api/telemetry/v1/servers")
        assert resp.status_code == 200
        raw_text = resp.text
        for secret in ("secret-main", "secret-second", "10.99.88.77", "overlay-secret", "/dev/sda1"):
            assert secret not in raw_text
        body = resp.json()
        assert body["availability"] == "ok"
        main_s, second_s = body["result"]["servers"]
        assert main_s["label"] == "Main server" and main_s["host_id"] == "host-main"
        assert main_s["observed_at"] == datetime.fromtimestamp(scrape_ts_main, UTC).isoformat().replace("+00:00", "Z")
        assert main_s["load_1m"] == 2.5 and main_s["cpus"] == 16
        assert main_s["memory"]["used_pct"] == 25.0
        assert main_s["disk_root"]["used_pct"] == 75.0
        assert second_s["label"] == "Second server" and second_s["host_id"] == "host-second"
        assert second_s["observed_at"] is None
        assert second_s["load_1m"] is None and second_s["load_5m"] == 0.45 and second_s["cpus"] == 16
        assert second_s["disk_root"] is None

    # 2b. Prometheus outage returns availability=unknown and prometheus_unreachable without raising 500.
    def failing_prom(_query: str) -> list[dict[str, object]]:
        raise OSError("connection refused")

    monkeypatch.setattr(telemetry_router, "_prometheus_vector", failing_prom)
    with _client(app) as client:
        down = client.get("/api/telemetry/v1/servers")
        assert down.status_code == 200
        down_body = down.json()
        assert down_body["availability"] == "unknown"
        assert down_body["reason"] == "prometheus_unreachable"
        assert all(s["load_1m"] is None and s["disk_root"] is None for s in down_body["result"]["servers"])

    # 3. UI renderServers connects cards to telemetry host IDs, displays independent 1m/5m/CPU values,
    #    keeps missing disk as unknown, and renders separate Prometheus vs telemetry dataset ages.
    dashboards = machinery_path("api/dashboards")
    node_script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require(process.argv[1]);
const html = fs.readFileSync(path.join(path.dirname(process.argv[1]), 'telemetry.html'), 'utf8');
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
const body = inline.slice(0, inline.indexOf('\nbindTelemetryPage();'));
const ui = new Function('Machinery', body + '\nreturn {renderServers, renderServerCard};')(M);
const serversDoc = JSON.parse(process.argv[2]);
const tasksDoc = {
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:01:00+00:00'},
  result: {host_ids: ['host-main', 'host-second'], tasks_truncated: false, tasks: [
    {task_id: 't1', host_id: 'host-main'}, {task_id: 't2', host_id: 'host-second'}, {task_id: 't3', host_id: 'unknown'},
  ]},
};
const capDoc = {
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:02:00+00:00'},
  result: {settlements_by_host: {'host-main': 10, 'host-second': 2, unknown: 4}},
};
const errDoc = {
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:03:00+00:00'},
  result: {events_by_host: {'host-main': 40, 'host-second': 6}},
};
const rendered = ui.renderServers(serversDoc, null, tasksDoc, capDoc, errDoc);
assert.match(rendered, /Main server/);
assert.match(rendered, /Second server/);
assert.match(rendered, /Well/);
assert.match(rendered, /Disk 75% used \(225\.0 GiB of 300\.0 GiB\) · Memory 25% used \(8\.0 GiB of 32\.0 GiB\) · Load 2\.5 on 16 cores/);
assert.match(rendered, /Disk unknown · Memory 6% used \(2\.0 GiB of 32\.0 GiB\) · Load unknown/);
assert.match(rendered, /1-minute load: 2\.50 · 5-minute load: 2\.10 · Cores: 16/);
assert.match(rendered, /1-minute load: unknown · 5-minute load: 0\.45 · Cores: 16/);
const partialCard = ui.renderServerCard({label: 'Third server', server_key: 'remote-2', source_job: 'node_remote', scrape_state: 'up', load_1m: 0.15, load_5m: null, cpus: null});
assert.match(partialCard, /Third server/);
assert.match(partialCard, /1-minute load: 0\.15 · 5-minute load: unknown · Cores: unknown/);
assert.match(rendered, /data-filter-host="host-second"/);
assert.match(rendered, /Check time unknown/);
assert.doesNotMatch(rendered, /prometheus:node|2026-12-11|\bUTC\b/);

// F4: When tasksDoc is scoped to one host, emit scopedRendered for quote-independent DOM verification in Python.
const scopedTasksDoc = {
  host_id: 'host-main',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:01:00+00:00', dataset_last_ts: '2026-12-11T10:01:00+00:00'},
  result: {host_ids: ['host-main', 'host-second'], tasks_truncated: false, tasks: [
    {task_id: 't1', host_id: 'host-main'},
  ]},
};
const scopedCapDoc = {
  host_id: 'host-main',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:02:00+00:00', dataset_last_ts: '2026-12-11T10:02:00+00:00'},
  result: {settlements_by_host: {'host-main': 1}},
};
const scopedErrDoc = {
  host_id: 'host-main',
  provenance: {source: ['telemetry-event.v2:public']},
  freshness: {events_last_ts: '2026-12-11T10:03:00+00:00', dataset_last_ts: '2026-12-11T10:03:00+00:00'},
  result: {events_by_host: {'host-main': 2}},
};
process.stdout.write(ui.renderServers(serversDoc, null, scopedTasksDoc, scopedCapDoc, scopedErrDoc));
"""
    ran = subprocess.run(
        ["node", "-e", node_script, str(dashboards / "machinery.js"), json.dumps(body)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr

    # F4/F11: Parse the rendered HTML with html.parser (quote- and attribute-order-independent) to locate
    # server cards by class + heading and table rows by parsed cell text + data-label attribute.
    from html.parser import HTMLParser

    class _Node:
        def __init__(self, tag: str, attrs: dict[str, str | None]) -> None:
            self.tag = tag
            self.attrs = attrs
            self.children: list[_Node | str] = []

        @property
        def classes(self) -> set[str]:
            return set((self.attrs.get("class") or "").split())

        def text(self) -> str:
            parts = [child if isinstance(child, str) else child.text() for child in self.children]
            return re.sub(r"\s+", " ", " ".join(parts)).strip()

        def walk(self) -> list[_Node]:
            out = [self]
            for child in self.children:
                if isinstance(child, _Node):
                    out.extend(child.walk())
            return out

    class _DomBuilder(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.root = _Node("root", {})
            self._stack = [self.root]
            self._void = {"br", "hr", "img", "input", "meta", "link"}

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            node = _Node(tag.lower(), {k.lower(): v for k, v in attrs})
            self._stack[-1].children.append(node)
            if tag.lower() not in self._void:
                self._stack.append(node)

        def handle_endtag(self, tag: str) -> None:
            low = tag.lower()
            for idx in range(len(self._stack) - 1, 0, -1):
                if self._stack[idx].tag == low:
                    del self._stack[idx:]
                    break

        def handle_data(self, data: str) -> None:
            self._stack[-1].children.append(data)

    dom = _DomBuilder()
    dom.feed(ran.stdout)
    all_nodes = dom.root.walk()
    cards = [n for n in all_nodes if "srv-row" in n.classes]
    assert len(cards) == 2
    cards_by_heading = {
        next((s.text() for s in card.walk() if "srv-name" in s.classes), ""): card.text()
        for card in cards
    }
    assert re.search(r"\bTasks:\s*1\b", cards_by_heading["Main server"])
    assert re.search(r"\bTasks:\s*unknown\b", cards_by_heading["Second server"])
    assert not re.search(r"\bTasks:\s*0\b", cards_by_heading["Second server"])


def test_telemetry_servers_root_disk_matches_df_with_reserved_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: /api/telemetry/v1/servers counts filesystem reserved blocks as used (size - avail instead of
    size - free), computes used_pct against total instead of df's used / (used + available), silently falls back
    when node_filesystem_free_bytes is missing, or adds a separate Prometheus query for free blocks."""
    gib = 1024**3
    eval_ts = 1796985600.0
    queries: list[str] = []

    sample_metrics = [
        {"metric": {"__name__": "up", "job": "node", "instance": "main:9100"}, "value": [eval_ts, "1"]},
        {"metric": {"__name__": "node_memory_MemTotal_bytes", "job": "node", "instance": "main:9100"}, "value": [eval_ts, str(32 * gib)]},
        {"metric": {"__name__": "node_memory_MemAvailable_bytes", "job": "node", "instance": "main:9100"}, "value": [eval_ts, str(24 * gib)]},
        {"metric": {"__name__": "up", "job": "node_remote", "instance": "peer1:9100"}, "value": [eval_ts, "1"]},
        {"metric": {"__name__": "up", "job": "node_remote", "instance": "peer2:9100"}, "value": [eval_ts, "1"]},
        {"metric": {"__name__": "up", "job": "node_remote", "instance": "peer3:9100"}, "value": [eval_ts, "1"]},
    ]
    # Main: 300 GiB size, 90 GiB free, 75 GiB avail -> 15 GiB reserved; df used = 210 GiB, pct = 210 / 285 = 73.7%.
    # peer1: root wrote into reserved space (avail=0, free=2 GiB) -> df used = 98 GiB, avail = 0, pct = 100.0%.
    # peer2: missing node_filesystem_free_bytes -> disk_root must stay None (no fallback to avail).
    # peer3: contradictory avail > free -> disk_root must stay None.
    sample_fs = [
        {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node", "instance": "main:9100", "mountpoint": "/", "device": "/dev/sda1", "fstype": "ext4"}, "value": [eval_ts, str(300 * gib)]},
        {"metric": {"__name__": "node_filesystem_free_bytes", "job": "node", "instance": "main:9100", "mountpoint": "/", "device": "/dev/sda1", "fstype": "ext4"}, "value": [eval_ts, str(90 * gib)]},
        {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node", "instance": "main:9100", "mountpoint": "/", "device": "/dev/sda1", "fstype": "ext4"}, "value": [eval_ts, str(75 * gib)]},
        {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node_remote", "instance": "peer1:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(100 * gib)]},
        {"metric": {"__name__": "node_filesystem_free_bytes", "job": "node_remote", "instance": "peer1:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(2 * gib)]},
        {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node_remote", "instance": "peer1:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, "0"]},
        {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node_remote", "instance": "peer2:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(300 * gib)]},
        {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node_remote", "instance": "peer2:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(75 * gib)]},
        {"metric": {"__name__": "node_filesystem_size_bytes", "job": "node_remote", "instance": "peer3:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(300 * gib)]},
        {"metric": {"__name__": "node_filesystem_free_bytes", "job": "node_remote", "instance": "peer3:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(70 * gib)]},
        {"metric": {"__name__": "node_filesystem_avail_bytes", "job": "node_remote", "instance": "peer3:9100", "mountpoint": "/", "device": "/dev/vda1", "fstype": "ext4"}, "value": [eval_ts, str(75 * gib)]},
    ]

    def fake_prom(query: str) -> list[dict[str, object]]:
        queries.append(query)
        if query.startswith("timestamp(") or "node_cpu_seconds_total" in query:
            return []
        if "node_filesystem_" in query:
            # Respect the PromQL metric selector so a query omitting free_bytes returns no free_bytes samples.
            return [row for row in sample_fs if row["metric"]["__name__"] in query]
        return sample_metrics

    monkeypatch.setattr(telemetry_router, "_prometheus_vector", fake_prom)
    monkeypatch.setattr(telemetry_router, "_server_host_ids", lambda: ("host-main", ()))
    app = create_app(fixture_context(tmp_path), lifespan=_no_lifespan, product=ProductContribution())
    with _client(app) as client:
        resp = client.get("/api/telemetry/v1/servers")
        assert resp.status_code == 200
        servers = resp.json()["result"]["servers"]

    main_s, peer1_s, peer2_s, peer3_s = servers
    assert main_s["disk_root"] == {
        "total_bytes": 300 * gib,
        "available_bytes": 75 * gib,
        "used_bytes": 210 * gib,
        "used_pct": 73.7,
    }
    fs_queries = [q for q in queries if "node_filesystem_" in q]
    assert len(fs_queries) == 1
    assert "node_filesystem_free_bytes" in fs_queries[0]
    assert main_s["memory"] == {
        "total_bytes": 32 * gib,
        "available_bytes": 24 * gib,
        "used_bytes": 8 * gib,
        "used_pct": 25.0,
    }
    assert peer1_s["disk_root"] == {
        "total_bytes": 100 * gib,
        "available_bytes": 0,
        "used_bytes": 98 * gib,
        "used_pct": 100.0,
    }
    assert peer2_s["disk_root"] is None
    assert peer3_s["disk_root"] is None
    # Degenerate 100%-reserved empty filesystem (used == 0 and available == 0) stays unknown, not ZeroDivisionError.
    assert telemetry_router._capacity_pair(100.0, 0.0, 100.0) is None


def test_telemetry_dataset_freshness_isolation_and_filter_error_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: unrelated newer stream events advance capacity, tasks, or PR-trigger dataset freshness
    timestamps (F6), or a transient 503 when switching failure filters hides the previously loaded failure rows,
    admission counts, and Clear/Retry controls (F9)."""
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(emit_mod, "_emitter_host_id", lambda: "srv-main")
    context = fixture_context(tmp_path)
    batch_state = context.roots.batch_state_dir
    batch_state.mkdir(parents=True, exist_ok=True)
    settlement_ts = NOW - timedelta(hours=2)
    newer_ci_ts = NOW - timedelta(minutes=1)
    monkeypatch.setattr(telemetry_query, "_now", lambda: NOW)
    fixtures._settle(
        batch_state,
        settlement_ts,
        task_id="t-cap-old",
        run_nonce="c" * 32,
        repo="pub",
        agent="codex",
        model="gpt-6.2-sol",
        status="done",
        finished_at=settlement_ts.isoformat(),
    )
    # Unrelated CI event for a PR with no matching task (must NOT advance Tasks or Capacity dataset_last_ts).
    fixtures._ci(
        batch_state,
        newer_ci_ts,
        repo="pub",
        pr=99,
        head="a" * 40,
        run_id=9901,
        attempt=1,
        conclusion="success",
        host_id="srv-main",
    )
    # Trigger PR (#77): older CI evidence at settlement_ts + newer settlement linked to #77 at newer_ci_ts.
    fixtures._ci(
        batch_state,
        settlement_ts,
        repo="pub",
        pr=77,
        head="d" * 40,
        run_id=7701,
        attempt=1,
        conclusion="success",
        host_id="srv-main",
    )
    fixtures._settle(
        batch_state,
        newer_ci_ts,
        task_id="t-pr77-later",
        run_nonce="d" * 32,
        repo="pub",
        agent="codex",
        model="gpt-6.2-sol",
        status="done",
        delivery_prs=[77],
        finished_at=newer_ci_ts.isoformat(),
    )
    app = create_app(context, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app) as client:
        expected_stream = newer_ci_ts.strftime("%Y-%m-%dT%H:%M:%S")
        expected_settle = settlement_ts.strftime("%Y-%m-%dT%H:%M:%S")

        # F6a: task-specific capacity stays at settlement_ts despite newer stream events.
        task_cap = client.get("/api/telemetry/v1/capacity", params={"task_id": "t-cap-old"}).json()
        assert task_cap["freshness"]["events_last_ts"].startswith(expected_stream)
        assert task_cap["freshness"]["dataset_last_ts"].startswith(expected_settle)

        # F6b: PR triggers stays at settlement_ts despite a later settlement on the same PR (#77).
        trig = client.get("/api/telemetry/v1/triggers", params={"repo": "pub", "pr": 77}).json()
        assert trig["freshness"]["events_last_ts"].startswith(expected_stream)
        assert trig["freshness"]["dataset_last_ts"].startswith(expected_settle)

    # F6c: Separate fixture where the sole newer event in the window is an unrelated CI event (no matching task).
    ctx_tasks = fixture_context(tmp_path / "tasks_iso")
    bs_tasks = ctx_tasks.roots.batch_state_dir
    bs_tasks.mkdir(parents=True, exist_ok=True)
    fixtures._settle(
        bs_tasks,
        settlement_ts,
        task_id="t-sole",
        run_nonce="e" * 32,
        repo="pub",
        agent="codex",
        model="gpt-6.2-sol",
        status="done",
        finished_at=settlement_ts.isoformat(),
    )
    fixtures._ci(
        bs_tasks,
        newer_ci_ts,
        repo="pub",
        pr=123,
        head="e" * 40,
        run_id=12301,
        attempt=1,
        conclusion="success",
        host_id="srv-main",
    )
    app_tasks = create_app(ctx_tasks, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app_tasks) as client:
        win_cap = client.get("/api/telemetry/v1/capacity", params={"hours": 24}).json()
        assert win_cap["freshness"]["events_last_ts"].startswith(expected_stream)
        assert win_cap["freshness"]["dataset_last_ts"].startswith(expected_settle)
        empty_cap = client.get("/api/telemetry/v1/capacity", params={"hours": 1}).json()
        assert empty_cap["denominators"]["events_considered"] == 0
        assert empty_cap["freshness"]["events_last_ts"].startswith(expected_stream)
        assert empty_cap["freshness"]["dataset_last_ts"] is None

        # Tasks (24h): sole task is at settlement_ts; unrelated CI at newer_ci_ts must NOT advance dataset_last_ts.
        tasks_24h = client.get("/api/telemetry/v1/tasks", params={"hours": 24}).json()
        assert [row["task_id"] for row in tasks_24h["result"]["tasks"]] == ["t-sole"]
        assert tasks_24h["freshness"]["events_last_ts"].startswith(expected_stream)
        assert tasks_24h["freshness"]["dataset_last_ts"].startswith(expected_settle)

        # Tasks (1h): 0 tasks in window -> dataset_last_ts is None despite newer unrelated CI event.
        tasks_1h = client.get("/api/telemetry/v1/tasks", params={"hours": 1}).json()
        assert tasks_1h["result"]["tasks"] == []
        assert tasks_1h["denominators"]["events_considered"] == 0
        assert tasks_1h["freshness"]["events_last_ts"].startswith(expected_stream)
        assert tasks_1h["freshness"]["dataset_last_ts"] is None

    # F12: Two tasks pinned to the same PR head share one CI event; events_considered must count it once (3, not 4).
    ctx_shared = fixture_context(tmp_path / "shared_head")
    bs_shared = ctx_shared.roots.batch_state_dir
    bs_shared.mkdir(parents=True, exist_ok=True)
    shared_sha = "f" * 40
    fixtures._settle(
        bs_shared,
        settlement_ts,
        task_id="t-shared-1",
        run_nonce="1" * 32,
        repo="pub",
        agent="codex",
        model="gpt-6.2-sol",
        status="done",
        delivery_prs=[88],
        pinned_head=shared_sha,
        finished_at=settlement_ts.isoformat(),
    )
    fixtures._settle(
        bs_shared,
        settlement_ts + timedelta(minutes=5),
        task_id="t-shared-2",
        run_nonce="2" * 32,
        repo="pub",
        agent="codex",
        model="gpt-6.2-sol",
        status="done",
        delivery_prs=[88],
        pinned_head=shared_sha,
        finished_at=(settlement_ts + timedelta(minutes=5)).isoformat(),
    )
    fixtures._ci(
        bs_shared,
        settlement_ts + timedelta(minutes=10),
        repo="pub",
        pr=88,
        head=shared_sha,
        run_id=8801,
        attempt=1,
        conclusion="success",
        host_id="srv-main",
    )
    app_shared = create_app(ctx_shared, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app_shared) as client:
        shared_resp = client.get("/api/telemetry/v1/tasks", params={"hours": 24}).json()
        assert shared_resp["denominators"]["events_read"] == 3
        assert shared_resp["denominators"]["events_considered"] == 3
        assert {row["task_id"]: row["event_count"] for row in shared_resp["result"]["tasks"]} == {
            "t-shared-1": 2,
            "t-shared-2": 2,
        }

    dashboards = machinery_path("api/dashboards")
    expected_settle_ui = f"{settlement_ts.day} {settlement_ts.strftime('%B')}, {settlement_ts.strftime('%H:%M')}"
    expected_stream_ui = f"{newer_ci_ts.day} {newer_ci_ts.strftime('%B')}, {newer_ci_ts.strftime('%H:%M')}"
    node_script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require(process.argv[1]);
const html = fs.readFileSync(path.join(path.dirname(process.argv[1]), 'telemetry.html'), 'utf8');
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
const body = inline.slice(0, inline.indexOf('\nbindTelemetryPage();'));

const winCap = JSON.parse(process.argv[2]);
const emptyCap = JSON.parse(process.argv[3]);
const expectedSettleUi = process.argv[4];
const expectedStreamUi = process.argv[5];
const painted = {};
globalThis.document = {
  getElementById(id) {
    if (!painted[id]) painted[id] = {innerHTML: '', textContent: '', value: ''};
    return painted[id];
  },
  querySelectorAll() { return []; },
};
let fetchImpl = async () => ({
  ok: false,
  status: 503,
  headers: {get() { return null; }},
  text: async () => JSON.stringify({detail: 'telemetry_unavailable'}),
});
globalThis.fetch = (...args) => fetchImpl(...args);

const ui = new Function('Machinery', body + '\nreturn {state, renderErrors, renderSourceMeta, loadFilteredErrors, paintAll};')(M);

// F6: renderSourceMeta uses dataset_last_ts rather than newer unrelated stream events_last_ts.
const capMeta = ui.renderSourceMeta(winCap);
assert.ok(capMeta.includes(expectedSettleUi), capMeta);
assert.ok(!capMeta.includes(expectedStreamUi), capMeta);
const emptyMeta = ui.renderSourceMeta(emptyCap);
assert.match(emptyMeta, /No events in window/);
assert.ok(!emptyMeta.includes(expectedStreamUi), emptyMeta);

// F9: switching from a successful CI filter to a non-overlapping Run filter that returns 503
// keeps the previously loaded CI rows, applied CI filter, Admission & constraints, Clear + Retry for Run.
(async () => {
  const ciOnlyDoc = {
    caller_scope: 'trusted',
    provenance: {source: ['telemetry-event.v2:public']},
    freshness: {events_last_ts: '2026-11-12T11:59:00+00:00', dataset_last_ts: '2026-11-12T11:59:00+00:00'},
    denominators: {events_considered: 2, log_complete: true},
    result: {
      failures_by_stage: {ci: 1, run: 1},
      failures_by_code: {'ci:failure': 1, 'run:timeout': 1},
      unknown_by_stage: {},
      unknown_by_reason: {},
      review_outcomes: {approved: 0, changes_requested: 0, unrecorded: 0},
      delegated: 0,
      failures_total: 1,
      filter: {stage: 'ci', failure_code: null},
      failures: [{ts: '2026-11-12T11:50:00+00:00', host_id: 'host-main', stage: 'ci', event_type: 'ci.result', task_id: 't-ci-only', conclusion: 'failure'}],
    },
  };
  ui.state.errorsDoc = ciOnlyDoc;
  ui.state.failureStage = 'ci';
  ui.state.capacityDoc = winCap;

  // Attempt to switch from CI -> Run; endpoint returns 503.
  await ui.loadFilteredErrors('run', '');
  const out = painted['errors-content'].innerHTML;
  assert.strictEqual(ui.state.errorsDoc, ciOnlyDoc, 'loaded CI errorsDoc must remain preserved');
  assert.equal(ui.state.errorsError, null, 'full-panel errorsError must remain null');
  assert.equal(ui.state.failureStage, 'ci', 'applied filter must remain ci after failed switch');
  assert.equal(ui.state.requestedFailureStage, 'run', 'failed selection must be retained for Retry');
  assert.match(out, /Start checks &amp; constraints/);
  assert.match(out, /t-ci-only/, 'previously loaded CI row must stay visible');
  assert.match(out, /Filtered by stage: CI/);
  assert.match(out, /Could not load stage: Run/);
  assert.match(out, /data-clear-failure-filter/);
  assert.match(out, /data-retry-failure-filter/);
  assert.match(out, /Showing previously loaded failures/);

  // Retry succeeds for Run and updates the applied filter + visible rows.
  let retriedUrl = null;
  fetchImpl = async url => {
    retriedUrl = String(url);
    return {
      ok: true,
      status: 200,
      headers: {get() { return null; }},
      text: async () => JSON.stringify({
        ...ciOnlyDoc,
        result: {
          ...ciOnlyDoc.result,
          filter: {stage: 'run', failure_code: null},
          failures: [{ts: '2026-11-12T11:40:00+00:00', host_id: 'host-main', stage: 'run', event_type: 'task.settlement', task_id: 't-run-only', status: 'timeout'}],
        },
      }),
    };
  };
  await ui.loadFilteredErrors(ui.state.requestedFailureStage, ui.state.requestedFailureCode);
  assert.match(retriedUrl, /stage=run/);
  assert.equal(ui.state.failureStage, 'run');
  assert.equal(ui.state.errorsFilterError, null);
  assert.match(painted['errors-content'].innerHTML, /t-run-only/);
  assert.doesNotMatch(painted['errors-content'].innerHTML, /Showing previously loaded failures/);
})().catch(err => { console.error(err); process.exit(1); });
"""
    ran = subprocess.run(
        [
            "node", "-e", node_script, str(dashboards / "machinery.js"),
            json.dumps(win_cap), json.dumps(empty_cap), expected_settle_ui, expected_stream_ui,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


_PAGE_REQUESTS_SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require(process.argv[1]);
const html = fs.readFileSync(path.join(path.dirname(process.argv[1]), 'telemetry.html'), 'utf8');
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
const body = inline.slice(0, inline.indexOf('\nbindTelemetryPage();'));

// Every request stays open until the case answers it. An abort is ignored: a reply may already be on its way.
const open = [], els = {}, paints = [];
globalThis.document = {
  getElementById(id) {
    if (id === 'telemetry-host' || id === 'telemetry-project') return null;
    if (!els[id]) els[id] = {textContent: '', value: '', set innerHTML(v) { this.html = v; paints.push(`${id} ${v}`); }, get innerHTML() { return this.html || ''; }};
    return els[id];
  },
  querySelectorAll() { return []; },
};
globalThis.fetch = url => new Promise(resolve => open.push({url: String(url), resolve}));
const settle = () => new Promise(resolve => setImmediate(resolve));
const pending = part => open.filter(r => r.url.includes(part));
async function answer(part, result, headers) {
  const at = open.findIndex(r => r.url.includes(part));
  assert.notEqual(at, -1, `no open request for ${part}: ${open.map(r => r.url)}`);
  const [request] = open.splice(at, 1);
  request.resolve({ok: true, status: 200, headers, text: async () => JSON.stringify({caller_scope: 'trusted', denominators: {events_considered: 1, log_complete: true}, result})});
  await settle();
}
const tasks = id => ({tasks: [{task_id: id, stages: {run: 'ok'}}], host_ids: [], total_tasks: 1});
const errors = code => ({failures_by_stage: {run: 1}, failures_by_code: {[code]: 1}, failures: [], failures_total: 1});
const ui = new Function('Machinery', body + '\nreturn {state, loadWindow, loadFilteredErrors, loadSelectedTask, loadProcessReport, loadMoreTasks};')(M);

const cases = {
  async stale_page() {
    ui.loadWindow(); await settle();
    const timers = [];
    globalThis.setTimeout = fn => timers.push(fn);
    await answer('/tasks', {...tasks('first-row'), next_offset: 1, total_tasks: 2}, new Headers({
      'X-Snapshot-Source': 'store', 'X-Snapshot-State': 'fresh',
      'X-Snapshot-Age-S': '10', 'X-Snapshot-Stale-After-S': '360',
    }));
    ui.loadMoreTasks(); await settle();
    await answer('offset=1', {...tasks('second-row'), total_tasks: 2});
    timers[0](); await settle();
    assert.equal(pending('/tasks').length, 0, 'a retry must not replace a paginated list');
    assert.match(els['tasks-content'].innerHTML, /second-row/);
  },
  async stale_snapshot() {
    ui.loadWindow(); await settle();
    const timers = [];
    globalThis.setTimeout = (fn, delay) => timers.push({fn, delay});
    await answer('/tasks', tasks('yesterday'), new Headers({
      'X-Snapshot-Source': 'store', 'X-Snapshot-State': 'stale',
      'X-Snapshot-Age-S': '86400', 'X-Snapshot-Stale-After-S': '360',
    }));
    assert.doesNotMatch(els['tasks-content'].innerHTML, /yesterday/, 'old snapshot figures must be withheld');
    assert.match(els['tasks-content'].innerHTML, /1 day old — reading again now/);
    assert.match(els['tasks-age'].textContent, /Reading again/);
    assert.ok(timers[0]?.delay < 60000);
    timers[0].fn(); await settle();
    const fail = (status, headers = {}) => open.splice(open.findIndex(r => r.url.includes('/tasks')), 1)[0].resolve({
      ok: false, status, headers: new Headers(headers), text: async () => '{}',
    });
    timers.length = 0;
    fail(502); await settle();
    assert.doesNotMatch(els['tasks-content'].innerHTML, /yesterday/, 'old figures stay withheld after failed retry');
    assert.match(els['tasks-content'].innerHTML, /could not be refreshed/i);
    timers[0].fn(); await settle();
    await answer('/tasks', tasks('today'), new Headers({
      'X-Snapshot-Source': 'store', 'X-Snapshot-State': 'fresh',
      'X-Snapshot-Age-S': '5', 'X-Snapshot-Stale-After-S': '360',
    }));
    assert.match(els['tasks-content'].innerHTML, /today/);
    assert.equal(pending('/errors').length, 1, 'a retry must leave other queries alone');
    timers.at(-1).fn(); await settle();
    fail(503, {'X-Snapshot-Source': 'store-empty', 'Retry-After': '9'}); await settle();
    assert.doesNotMatch(els['tasks-content'].innerHTML, /today/, 'a withdrawn view must be cleared');
    assert.equal(timers.at(-1).delay, 9000);
  },
  async hanging_source() {
    ui.loadWindow(); await settle();
    await answer('/tasks', tasks('t-shown'));
    assert.match(els['tasks-content'].innerHTML, /t-shown/, 'open requests: ' + open.map(r => r.url));
    await answer('/errors', errors('shown-code'));
    assert.match(els['errors-content'].innerHTML, /shown-code/);
    assert.equal(pending('/capacity').length, 1, 'capacity still hangs');
  },
  async hanging_report() {
    ui.loadProcessReport(); await settle();
    ui.loadSelectedTask('t-clicked'); await settle();
    assert.equal(pending('/process-report').length, 1);
    assert.equal(pending('/trace/t-clicked').length, 1, 'the click waits for the report');
  },
  async live_scans() {
    for (const [hours, hostId] of [[336, ''], [24, 'host-a']]) {
      open.length = 0;
      Object.assign(ui.state, {hours, hostId});
      ui.loadWindow(); await settle();
      for (const [part, result] of [['/errors', errors('c')], ['/capacity', {state: 'unknown'}], ['/tasks', tasks('t')]]) {
        const scans = open.filter(r => !r.url.includes('/servers') && !r.url.includes('/tool-readiness')).map(r => r.url);
        assert.equal(scans.length, 1, `scans at once for ${hours} h ${hostId}: ${scans}`);
        assert.equal(pending('/servers').length, 1, 'the servers never wait for a scan');
        await answer(part, result);
      }
    }
  },
  async late_reply() {
    ui.loadWindow(); await settle();
    const old = open.splice(0);
    ui.state.hours = 168;
    ui.loadWindow(); await settle();
    open.push(...old);
    await answer('/errors?hours=24', errors('old-code'));
    await answer('/tasks?hours=24', tasks('t-old'));
    await answer('/errors?hours=168', errors('new-code'));
    await answer('/capacity?hours=168', {state: 'unknown'});
    await answer('/tasks?hours=168', tasks('t-new'));
    assert.match(els['tasks-content'].innerHTML, /t-new/);
    assert.match(els['errors-content'].innerHTML, /new-code/);
    assert.deepEqual(paints.filter(p => /t-old|old-code/.test(p)), []);
  },
  async filter_during_load() {
    ui.loadWindow(); await settle();
    ui.loadFilteredErrors('run', ''); await settle();
    if (pending('stage=run').length) await answer('stage=run', errors('filtered-code'));
    await answer('/errors?hours=24&view=monitor', errors('whole-code'));
    if (pending('stage=run').length) await answer('stage=run', errors('filtered-code'));
    assert.equal(ui.state.failureStage, 'run');
    assert.match(els['errors-content'].innerHTML, /filtered-code/, 'the table shows another list than its filter says');
  },
};
let finished = false;
process.on('exit', code => { if (!code && !finished) { console.error('the case never finished'); process.exitCode = 1; } });
cases[process.argv[2]]().then(() => { finished = true; process.exit(0); }, err => { console.error(err); process.exit(1); });
"""


@pytest.mark.parametrize("case", ["hanging_source", "hanging_report", "live_scans", "late_reply", "filter_during_load", "stale_snapshot", "stale_page"])
def test_telemetry_page_requests_do_not_wait_for_or_overwrite_each_other(case: str) -> None:
    """Defect classes: one source that hangs keeps the other tables empty; a hanging process report holds a click on a
    task; a window that is not prepared starts several event-log scans at once; a late reply for the old window is
    painted; a retry fails to replace stale data, loses stale status on pagination or clears a good reading on a transient error."""
    script = str(machinery_path("api/dashboards") / "machinery.js")
    ran = subprocess.run(["node", "-e", _PAGE_REQUESTS_SCRIPT, script, case], capture_output=True, text=True,
                         check=False, timeout=30)
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_health_distinguishes_empty_unreadable_and_legacy_comparisons_without_exposing_diagnostics(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(telemetry_query, "_now", lambda: NOW)
    context = fixture_context(tmp_path)
    batch = context.roots.batch_state_dir
    (batch / "tasks").mkdir(parents=True, exist_ok=True)
    causes = {
        "empty": "no_commits_no_changes", "unknown": "commit_count_unknown: git_timeout",
        "legacy": "no_commits_or_unknown", "stale": "commit_count_unknown: private-detail",
        "report": "changes_report_missing_or_invalid", "historical-zero": "no_commits_or_unknown",
        "unknown-detail": "commit_count_unknown: private-detail",
    }
    for i, (task, cause) in enumerate(causes.items()):
        at = NOW - timedelta(minutes=i + 1)
        record = dict(task_id=task, run_nonce=f"{i:032x}", repo="pub", status="no_deliverable",
                      no_deliverable_reason=cause, finished_at=at.isoformat())
        fixtures._settle(batch, at, **record)
        if task == "stale":
            record.update(run_nonce="a" * 32, no_deliverable_reason="commit_count_unknown: git_timeout")
        if task == "historical-zero":
            record.update(commits_ahead=0, worktree_dirty_on_exit=False)
        (batch / "tasks" / f"{task}.json").write_text(json.dumps(record))
    _confirm_fixture_repos(context, monkeypatch)
    app = create_app(context, lifespan=_no_lifespan, product=ProductContribution())
    for peer in ("127.0.0.1", "203.0.113.9"):
        with _client(app, peer=peer) as client:
            response = client.get("/api/telemetry/v1/errors?view=monitor&hours=24")
        assert response.status_code == 200 and "private-detail" not in response.text
        result = response.json()["result"]
        rows = {r["drill"]["task_id"]: r for r in result["monitor"]["failed_work"]}
        assert len(rows) == result["failures_total"] == len(causes)
        assert rows["empty"]["cause_plain"] == "The worker made no change"
        assert rows["empty"]["cause_known"] is True
        assert rows["legacy"]["cause_known"] is False
        assert "older record" in rows["legacy"]["cause_plain"].lower()
        assert (rows["historical-zero"]["cause_plain"] == rows["empty"]["cause_plain"]) == (peer == "127.0.0.1")
        assert result["failures_by_code"]["run:no_commits_or_unknown"] == 2
        assert "change report" in rows["report"]["cause_plain"].lower()
        assert rows["unknown"]["cause_plain"].startswith("Could not tell whether there was a change: ")
        assert ("timed out" in rows["unknown"]["cause_plain"]) == (peer == "127.0.0.1")
        assert "timed out" not in rows["stale"]["cause_plain"]
        assert result["failures_by_code"]["run:commit_count_unknown"] == 3


def test_monitor_errors_view_separates_work_failures_token_staleness_project_mismatch_and_live_aging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: /api/telemetry/v1/errors?view=monitor accepts invalid views, leaks private attempts or
    task-record metadata to public callers, guesses mismatched project/ticket attribution, infers token
    freshness from the absence of an alert, omits TokenDataStale responsible role, leaks raw codes/nonces
    into the first view, or stops ageing token/alert readings in the browser while the tab stays open."""
    from lu_machinery.api import config as api_config
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.orchestration import fleet_repos

    # F2: every StartRefusal and closed timeout code has plain-English copy in _CODE_COPY.
    for member in StartRefusal:
        assert member.value in telemetry_router._CODE_COPY, f"missing StartRefusal copy: {member.value}"
    for tcode in emit_mod._TIMEOUT_CODES:
        assert tcode in telemetry_router._CODE_COPY, f"missing timeout code copy: {tcode}"

    repos_with_two_public = {
        **fixtures.REPOS,
        "pub2": replace(fixtures.REPOS["pub"], key="pub2", github="example-org/pub2", local_name="pub2"),
        "machinery": replace(fixtures.REPOS["pub"], key="machinery", github="example-org/machinery", local_name="machinery"),
    }
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: repos_with_two_public)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(telemetry_query, "_now", lambda: NOW)

    context = fixture_context(tmp_path)
    bs = context.roots.batch_state_dir
    (bs / "tasks").mkdir(parents=True, exist_ok=True)
    t0 = NOW - timedelta(hours=2)

    # 1. Public failed run with recorded owner (parent_stream epic:11254 -> Infrastructure lane) and missing trace.
    fixtures._settle(
        bs, t0, task_id="mon-failed-pub", run_nonce="1a" * 16, repo="pub",
        ticket="example-org/pub#501", status="no_deliverable", no_deliverable_reason="no_commits_or_unknown",
        finished_at=t0.isoformat(),
    )
    (bs / "tasks" / "mon-failed-pub.json").write_text(json.dumps({
        "task_id": "mon-failed-pub", "repo": "pub", "initiator": "turn-cto-abcd-mach1",
        "parent_stream": "epic:11254", "research_role": "author", "research_task_family": "monitor",
    }), encoding="utf-8")

    # 2. Public failed run with mismatched ticket slug (pub repo vs pub2 ticket -> Project mismatch, never guessed).
    ev_mismatch = emit_mod.settlement_event({
        "task_id": "mon-mismatch", "run_nonce": "2b" * 16, "repo": "pub",
        "ticket": "example-org/pub2#77", "status": "failed",
        "finished_at": (t0 + timedelta(minutes=5)).isoformat(),
    }, now=t0 + timedelta(minutes=5), repos=repos_with_two_public)
    fixtures._append(bs, ev_mismatch, t0 + timedelta(minutes=5))

    # 3. Private failed run (must stay hidden from public callers; trusted sees "Private project" / details withheld).
    fixtures._settle(
        bs, t0 + timedelta(minutes=10), task_id="mon-priv-fail", run_nonce="3c" * 16, repo="priv",
        ticket="example-org/priv#99", status="failed",
        finished_at=(t0 + timedelta(minutes=10)).isoformat(),
    )
    (bs / "tasks" / "mon-priv-fail.json").write_text(json.dumps({
        "task_id": "mon-priv-fail", "repo": "priv", "initiator": "claude-cto",
    }), encoding="utf-8")

    # 4. Refused starts: 3 tries of one logical task that started later, and 1 machinery refusal with hex task_id (F1).
    for idx in range(3):
        fixtures._settle(
            bs, t0 + timedelta(minutes=15 + idx), task_id=f"ref-raw-{idx}",
            requested_task_id="mon-ref-started", run_nonce=f"4{idx}" * 16, repo="pub",
            status="failed", never_started_reason="admission_capacity",
            finished_at=(t0 + timedelta(minutes=15 + idx)).isoformat(),
        )
    fixtures._settle(
        bs, t0 + timedelta(minutes=25), task_id="mon-ref-started", run_nonce="49" * 16, repo="pub",
        status="done", finished_at=(t0 + timedelta(minutes=25)).isoformat(),
    )
    ev_mach_ref = emit_mod.settlement_event({
        "task_id": "7e94689c593349e4b287cec7fdd918e9", "requested_task_id": "fix-2594-admission-capacity",
        "run_nonce": "4f" * 16, "repo": "machinery", "status": "failed", "never_started_reason": "worker_placement",
        "finished_at": (t0 + timedelta(minutes=26)).isoformat(),
    }, now=t0 + timedelta(minutes=26), repos=repos_with_two_public)
    fixtures._append(bs, ev_mach_ref, t0 + timedelta(minutes=26))
    # Unmapped raw initiator label (no parent_stream) must not leak as owner (F6).
    (bs / "tasks" / "mon-mismatch.json").write_text(json.dumps({
        "task_id": "mon-mismatch", "repo": "pub", "initiator": "turn-cto-abcd-mach1",
    }), encoding="utf-8")

    # 5. Cancelled run + unknown outcome.
    fixtures._settle(
        bs, t0 + timedelta(minutes=30), task_id="mon-cancelled", run_nonce="5a" * 16, repo="pub",
        status="cancelled", finished_at=(t0 + timedelta(minutes=30)).isoformat(),
    )
    fixtures._settle(
        bs, t0 + timedelta(minutes=35), task_id="mon-unknown-out", run_nonce="6a" * 16, repo="pub",
        status="no_deliverable", finished_at=(t0 + timedelta(minutes=35)).isoformat(),
    )

    # Configured monitor projects fixture.
    mp = api_config.MonitorProjects(
        named={"pub": fleet_repos.MonitorProject(key="pb", name="Public Course", accent="#e7ac32", sources=("journal",), order=10)},
        hidden=frozenset(),
        hidden_slugs=frozenset(),
        active_slugs={"pub": "example-org/pub", "machinery": "example-org/machinery"},
        aggregate_keys={"pub": "private-1", "priv": "private-2", "machinery": "private-3"},
        reason=None,
    )
    monkeypatch.setattr(telemetry_router, "_MONITOR_PROJECTS", lambda: mp)

    # Case A: Missing token snapshot + NO firing alerts -> token_freshness MUST be "unknown" (never "fresh"!).
    alerts_now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(telemetry_router, "_CACHED_TOKEN_SNAPSHOT", lambda _ctx, **_kw: None)
    monkeypatch.setattr(telemetry_router, "_STORED_ALERTS", lambda _ctx: {
        "status": "ok", "reason_code": None, "observed_at": alerts_now, "heartbeat": True, "alerts": [],
    })

    _confirm_fixture_repos(context, monkeypatch)
    app = create_app(context, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app) as trusted, _client(app, peer="203.0.113.9") as public:
        # Invalid view fails closed with 422.
        assert trusted.get("/api/telemetry/v1/errors", params={"hours": 24, "view": "bogus"}).status_code == 422

        # Public caller: private attempt is completely absent and task JSON owner metadata is never read.
        pub_doc = public.get("/api/telemetry/v1/errors", params={"hours": 24, "view": "monitor"}).json()
        pub_mon = pub_doc["result"]["monitor"]
        assert pub_mon["failed_work_total"] == 2
        assert all(row["visibility"] == "public" for row in pub_mon["failed_work"])
        assert all(row["owner"] is None for row in pub_mon["failed_work"])
        assert pub_mon["token_freshness"]["state"] == "unknown"
        assert pub_mon["token_freshness"]["cost_state"] == "unknown"
        assert pub_mon["token_freshness"]["absence_is_not_fresh"] is True

        # Trusted caller with missing snapshot + no alerts: still unknown token freshness, sees private item withheld & owners.
        tr_unknown = trusted.get("/api/telemetry/v1/errors", params={"hours": 24, "view": "monitor"}).json()
        mon_u = tr_unknown["result"]["monitor"]
        assert mon_u["failed_work_total"] == 3
        assert mon_u["refused_tasks_total"] == 2 and mon_u["refused_tries_total"] == 4
        assert mon_u["refused_started_later_total"] == 1
        ref_mach = next(r for r in mon_u["refused_starts"] if r["project"]["key"] == "machinery")
        assert ref_mach["work_summary"] == "fix-2594-admission-capacity"
        assert "7e94689c5933" not in ref_mach["work_summary"]
        assert ref_mach["cause_known"] is True and "placement" in ref_mach["cause_plain"].lower()
        assert mon_u["cancelled_work_total"] == 1
        assert mon_u["unknown_outcomes_total"] == 1
        assert mon_u["token_freshness"]["state"] == "unknown"
        assert mon_u["token_freshness"]["cost_state"] == "unknown"
        by_tid = {row["drill"]["task_id"]: row for row in mon_u["failed_work"]}
        assert by_tid["mon-failed-pub"]["project"]["name"] == "Public Course"
        assert by_tid["mon-failed-pub"]["owner"] == "Technical debt and hygiene"
        assert by_tid["mon-failed-pub"]["work_link"] == {"label": "#501", "url": "https://github.com/example-org/pub/issues/501"}
        assert by_tid["mon-failed-pub"]["next_check"] is None
        assert by_tid["mon-mismatch"]["project"]["status"] == "mismatch"
        assert by_tid["mon-mismatch"]["project"]["name"] == "Project mismatch"
        assert by_tid["mon-mismatch"]["owner"] is None
        assert by_tid["mon-priv-fail"]["project"]["name"] == "Private project"
        assert "details withheld" in by_tid["mon-priv-fail"]["work_summary"].lower()
        assert by_tid["mon-priv-fail"]["work_link"] is None
        assert by_tid["mon-priv-fail"]["owner"] == "CTO"
        assert telemetry_router._format_owner("epic:99999", {}) == "stream 99999"
        assert telemetry_router._format_owner("turn-cto-abcd-mach1", {}) is None

        # Case B: Stale token snapshot (age 900s > 420s) + unrelated DiskCensusIncomplete alert -> stale + unknown cost + TokenDataStale owner.
        monkeypatch.setattr(telemetry_router, "_CACHED_TOKEN_SNAPSHOT", lambda _ctx, **_kw: ({"metrics": {}}, 900.0))
        monkeypatch.setattr(telemetry_router, "_STORED_ALERTS", lambda _ctx: {
            "status": "ok", "reason_code": None, "observed_at": alerts_now, "heartbeat": True,
            "alerts": [{
                "alertname": "DiskCensusIncomplete",
                "title": "Disk census is incomplete",
                "meaning": "The disk census could not account for all used space within its tolerance.",
                "next_step": "The infrastructure lane reads the census reason and fixes access or the time budget.",
                "subject": None,
                "severity": "warning",
                "starts_at": alerts_now,
            }],
        })
        tr_stale = trusted.get("/api/telemetry/v1/errors", params={"hours": 24, "view": "monitor"}).json()
        mon_s = tr_stale["result"]["monitor"]
        assert mon_s["token_freshness"]["state"] == "stale"
        assert mon_s["token_freshness"]["cost_state"] == "unknown"
        assert mon_s["token_freshness"]["alert_copy"]["owner"] == "Monitor: API and pages"
        assert mon_s["reporting_alerts"]["causal_link_to_work_failures"] is False
        assert mon_s["reporting_alerts"]["alerts"][0]["owner"] == "Technical debt and hygiene"

        # Case C: Fresh token snapshot (age 400s <= 420s) so browser live-aging test can advance clock past 420s!
        monkeypatch.setattr(telemetry_router, "_CACHED_TOKEN_SNAPSHOT", lambda _ctx, **_kw: ({"metrics": {}}, 400.0))
        tr_fresh = trusted.get("/api/telemetry/v1/errors", params={"hours": 24, "view": "monitor"}).json()
        assert tr_fresh["result"]["monitor"]["token_freshness"]["state"] == "fresh"

    dashboards = machinery_path("api/dashboards")
    node_script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require(process.argv[1]);
const html = fs.readFileSync(path.join(path.dirname(process.argv[1]), 'telemetry.html'), 'utf8');
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
const body = inline.slice(0, inline.indexOf('\nbindTelemetryPage();'));
const ui = new Function('Machinery', body + '\nreturn {state, renderErrors, renderNotStarted, renderReportingFaultsSection, renderStageTimingSection, renderTools, renderChips, liveTokenState, liveAlertsState, formatDurationShort, groupFailedByCause};')(M);

const unknownDoc = JSON.parse(process.argv[2]);
const staleDoc = JSON.parse(process.argv[3]);
const freshDoc = JSON.parse(process.argv[4]);

// 1. Failed work groups by plain cause (each work item once with attempts counted), keeps raw codes/nonces/lane/stale out.
const staleHtml = ui.renderErrors(staleDoc, null, null, null);
const staleText = staleHtml.replace(/<[^>]+>/g, ' ');
assert.doesNotMatch(staleText, /admission_capacity|no_commits_or_unknown|1a1a1a1a|\blane\b|\bstale\b|\bUTC\b/i);
assert.match(staleHtml, /3 pieces of work failed in the last 24 hours/);
assert.match(staleHtml, /Public Course/);
assert.match(staleHtml, /Technical debt and hygiene/);
assert.match(staleHtml, /https:\/\/github\.com\/example-org\/pub\/issues\/501/);
assert.match(staleHtml, /1 attempt/);
assert.match(staleHtml, /Project mismatch/);
assert.match(staleHtml, /<details class="health-fold"/);

// 1b. Work not started stays apart by reason with tries and started-later status.
const notStartedHtml = ui.renderNotStarted(staleDoc, null);
assert.match(notStartedHtml, /2 tasks kept apart from failed work · 1 started later/);
assert.match(notStartedHtml, /3 tries/);
assert.match(notStartedHtml, /Started later/);

// 1c. Measuring and reporting faults + stage timing stay in their closed sections, never using "lane" or "stale".
const repHtml = ui.renderReportingFaultsSection(staleDoc.result.monitor, staleDoc);
assert.match(repHtml, /Token usage readings are too old/);
assert.match(repHtml, /Cost:<\/b> unknown/);
assert.match(repHtml, /Monitor: API and pages/);
assert.match(repHtml, /Technical debt and hygiene/);
assert.match(repHtml, /Concurrent alerts do not establish cause/);
assert.doesNotMatch(repHtml.replace(/<[^>]+>/g, ' '), /\blane\b|\bstale\b/i);
const stageHtml = ui.renderStageTimingSection(staleDoc.result.monitor.stage_timing);
assert.match(stageHtml, /delivered/i);

// 2. Absence of alert never proves token freshness.
const unknownHtml = ui.renderReportingFaultsSection(unknownDoc.result.monitor, unknownDoc);
assert.match(unknownHtml, /absence of an alert never proves data is current/i);
assert.match(unknownHtml, /Cost:<\/b> unknown/);

// 3. Browser keeps ageing token freshness while tab stays open: fresh at t0 -> stale at t0 + 60s.
const tf = freshDoc.result.monitor.token_freshness;
const obsMs = Date.parse(tf.observed_at);
assert.equal(ui.liveTokenState(tf, obsMs + 400_000).state, 'fresh');
const aged = ui.liveTokenState(tf, obsMs + 460_000);
assert.equal(aged.state, 'stale');
assert.equal(aged.agedInBrowser, true);
assert.equal(aged.costState, 'unknown');
const agedHtml = ui.renderReportingFaultsSection(freshDoc.result.monitor, freshDoc, obsMs + 460_000);
assert.match(agedHtml, /data-token-state="stale"/);
assert.match(agedHtml, /This page's reading has grown old; select Refresh/);
assert.match(agedHtml, /Cost:<\/b> unknown/);

// 3b. Truncated refused list never presents a cut list sum as the full count.
const truncDoc = structuredClone(staleDoc);
truncDoc.result.monitor.refused_tasks_total = 264;
const truncUnfiltered = ui.renderNotStarted(truncDoc, null);
assert.match(truncUnfiltered, /Showing 2 of 264 tasks \(not started first, then most tries, then newest\)/);
assert.match(truncUnfiltered, /1 shown/);

// 3c. Deduplication inside Failed work merges duplicate task rows once with summed attempts.
const dupGroups = ui.groupFailedByCause([
  {ts: '2026-12-30T10:00:00Z', stage: 'run', cause_known: true, cause_plain: 'Exceeded the hard time limit', attempts: 2, drill: {task_id: 'same-task'}},
  {ts: '2026-12-30T11:00:00Z', stage: 'ci', cause_known: true, cause_plain: 'Exceeded the hard time limit', attempts: 1, drill: {task_id: 'same-task'}},
]);
assert.equal(dupGroups.length, 1);
assert.equal(dupGroups[0].items.length, 1);
assert.equal(dupGroups[0].items[0].attempts, 3);

// 4. Genuine zero failed work with complete log renders calm positive lead; incomplete log qualifies it.
const zeroDoc = structuredClone(freshDoc);
zeroDoc.result.monitor.failed_work_total = 0;
zeroDoc.result.monitor.failed_work = [];
zeroDoc.denominators.log_complete = false;
assert.match(ui.renderErrors(zeroDoc, null, null, null), /No failed work seen in the last 24 hours \(event log incomplete\)/);
zeroDoc.denominators.log_complete = true;
const zeroHtml = ui.renderErrors(zeroDoc, null, null, null);
assert.match(zeroHtml, /Nothing failed in the last 24 hours/);

// 4b. Tool checks separates failed, unmeasured (with last checked day), and working tools.
const toolsHtml = ui.renderTools({
  status: 'ok', open_cases: 1, counts: {fail: 1, not_run: 2, pass: 5},
  cells: [
    {server: 'main', seat: 'writer-codex', role: 'writer', tool: 'tests', status: 'fail', change: 'broke', case_open_since: '2026-12-26T05:00:00Z', last_measured_at: '2026-12-29T05:00:00Z', reason: 'tool_failed', error: 'boom'},
    {server: 'host-peer', seat: 'reviewer-claude', role: 'reviewer', tool: 'github', status: 'not_run', change: 'not_measured', case_open_since: null, last_measured_at: null, reason: 'not_checked'},
  ],
}, null);
assert.match(toolsHtml, /1 failed tool \(1 open case\)/);
assert.match(toolsHtml, /2 unmeasured \(not a pass\)/);
assert.match(toolsHtml, /5 working/);
assert.match(toolsHtml, /Main server/);
assert.match(toolsHtml, /Second server/);
assert.match(toolsHtml, /last checked: never/);

// 5. Header chips reflect separated failed work and refused starts.
ui.state.errorsDoc = staleDoc;
const chipHtml = ui.renderChips();
assert.match(chipHtml, /3 seen<\/b> failed work/);
assert.match(chipHtml, /2 seen<\/b> not started/);
const completeChipDoc = structuredClone(staleDoc);
completeChipDoc.denominators.log_complete = true;
ui.state.errorsDoc = completeChipDoc;
assert.match(ui.renderChips(), /3<\/b> failed work/);
"""
    ran = subprocess.run(
        [
            "node", "-e", node_script, str(dashboards / "machinery.js"),
            json.dumps(tr_unknown), json.dumps(tr_stale), json.dumps(tr_fresh),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_telemetry_titles_from_stored_planning_milestones_and_prs_withhold_private_and_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: Telemetry omits stored issue/PR titles from milestones, planning, or PR caches,
    triggers a GitHub call on read, or leaks private/hidden issue or PR titles."""
    from lu_machinery.api import config as api_config
    from lu_machinery.api import planning
    from lu_machinery.orchestration import fleet_repos

    repos = {
        **fixtures.REPOS,
        "hid": replace(fixtures.REPOS["pub"], key="hid", github="example-org/hid", local_name="hid"),
    }
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(telemetry_query, "_now", lambda: NOW)

    context = fixture_context(tmp_path)
    bs = context.roots.batch_state_dir
    (bs / "tasks").mkdir(parents=True, exist_ok=True)
    t0 = NOW - timedelta(hours=1)
    cases = [
        ("t-ms-iss", "pub", "example-org/pub#501", None),
        ("t-plan-iss", "pub", "example-org/pub#502", None),
        ("t-notitle-iss", "pub", "example-org/pub#503", None),
        ("t-open-pr", "pub", None, 801),
        ("t-landed-pr", "pub", None, 802),
        ("t-notitle-pr", "pub", None, 803),
        ("t-priv-iss", "priv", "example-org/priv#901", None),
        ("t-hid-iss", "hid", "example-org/hid#902", None),
    ]
    for idx, (tid, repo, ticket, pr_num) in enumerate(cases):
        ev = emit_mod.settlement_event({
            "task_id": tid, "run_nonce": f"a{idx}" * 16, "repo": repo, "status": "failed",
            "finished_at": (t0 + timedelta(minutes=idx)).isoformat(),
            **({"ticket": ticket} if ticket else {}), **({"pr": pr_num} if pr_num else {}),
        }, now=t0 + timedelta(minutes=idx), repos=repos)
        fixtures._append(bs, ev, t0 + timedelta(minutes=idx))

    mp = api_config.MonitorProjects(
        named={"pub": fleet_repos.MonitorProject(key="pb", name="Public App", accent="#4198db", sources=("milestones",), order=10)},
        hidden=frozenset({"hid"}), hidden_slugs=frozenset({"example-org/hid"}),
        active_slugs={"pub": "example-org/pub"},
        aggregate_keys={"pub": "private-1", "priv": "private-2", "hid": "private-3"},
    )
    monkeypatch.setattr(telemetry_router, "_MONITOR_PROJECTS", lambda: mp)
    monkeypatch.setattr(telemetry_router.git_hygiene_router, "confirmed_public_by_key",
                        lambda _ctx: frozenset({("pub", "example-org/pub"), ("hid", "example-org/hid")}))

    def fail_github(*_a, **_kw):
        pytest.fail("Telemetry title lookup must never call GitHub")

    monkeypatch.setattr(planning, "collect_issues", fail_github)
    snap = planning.IssueSnapshot(
        public=frozenset({"example-org/pub", "example-org/hid"}), aliases={},
        issues={
            ("example-org/pub", 502): planning.Issue("Title from planning cache", ""),
            ("example-org/hid", 902): planning.Issue("HIDDEN_PLAN_SECRET", ""),
            ("example-org/priv", 901): planning.Issue("PRIV_PLAN_SECRET", ""),
        },
        dependencies={}, unresolved=frozenset(), repositories_read=3,
        key_by_slug={"example-org/pub": "pub", "example-org/hid": "hid", "example-org/priv": "priv"},
    )

    def assert_false(flag: bool) -> None:
        assert flag is False, "cache-only reader must pass schedule=False"

    monkeypatch.setattr(planning, "_cached", lambda _ctx, name, _i, _c, schedule=True: (
        assert_false(schedule) or (snap, 5.0) if name == "issues" else None
    ))

    def fake_ms(_ctx, *, schedule_refresh: bool = True):
        assert schedule_refresh is False
        return {
            "repositories": [
                {"key": "pub", "repository": "example-org/pub", "private": False, "milestones": [
                    {"issues": [{"number": 501, "title": "Title from milestones cache"}]},
                ]},
                {"key": "hid", "repository": "example-org/hid", "private": False, "milestones": [
                    {"issues": [{"number": 902, "title": "HIDDEN_MS_SECRET"}]},
                ]},
                {"key": "priv", "repository": "example-org/priv", "private": True, "milestones": [
                    {"issues": [{"number": 901, "title": "PRIV_MS_SECRET"}]},
                ]},
            ],
            "history": {"repositories": [
                {"key": "pub", "repository": "example-org/pub", "private": False, "landed_recently": [
                    {"number": 802, "title": "Merged PR from history", "url": "https://github.com/example-org/pub/pull/802"},
                ]},
            ]},
        }

    def fake_prs(_ctx, *, schedule_refresh: bool = True):
        assert schedule_refresh is False
        return ({
            "repositories": [
                {"key": "pub", "repository": "example-org/pub", "private": False, "pull_requests": [
                    {"number": 801, "title": "Open PR from snapshot", "url": "https://github.com/example-org/pub/pull/801"},
                ]},
                {"key": "hid", "repository": "example-org/hid", "private": False, "pull_requests": [
                    {"number": 902, "title": "HIDDEN_PR_SECRET", "url": "https://github.com/example-org/hid/pull/902"},
                ]},
            ],
        }, 5.0)

    monkeypatch.setattr(telemetry_router, "_STORED_MILESTONES", fake_ms)
    monkeypatch.setattr(telemetry_router, "_STORED_PULL_REQUESTS", fake_prs)
    monkeypatch.setattr(telemetry_router, "_CACHED_TOKEN_SNAPSHOT", lambda _ctx, **_kw: None)
    monkeypatch.setattr(telemetry_router, "_STORED_ALERTS", lambda _ctx: {"status": "ok", "observed_at": NOW.isoformat(), "alerts": []})

    app = create_app(context, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app) as trusted:
        res = trusted.get("/api/telemetry/v1/errors", params={"hours": 24, "view": "monitor"})
        assert res.status_code == 200
        raw = res.text
        for secret in ("HIDDEN_PLAN_SECRET", "PRIV_PLAN_SECRET", "HIDDEN_MS_SECRET", "PRIV_MS_SECRET", "HIDDEN_PR_SECRET"):
            assert secret not in raw
        rows = res.json()["result"]["monitor"]["failed_work"]
        by_tid = {r["drill"].get("task_id"): r for r in rows if r["drill"].get("task_id")}
        assert by_tid["t-ms-iss"]["work_summary"] == "Title from milestones cache"
        assert by_tid["t-ms-iss"]["work_link"] == {"label": "#501", "url": "https://github.com/example-org/pub/issues/501"}
        assert by_tid["t-plan-iss"]["work_summary"] == "Title from planning cache"
        assert by_tid["t-notitle-iss"]["work_summary"] == "issue #503"
        assert by_tid["t-open-pr"]["work_summary"] == "Open PR from snapshot"
        assert by_tid["t-open-pr"]["work_link"] == {"label": "PR #801", "url": "https://github.com/example-org/pub/pull/801"}
        assert by_tid["t-landed-pr"]["work_summary"] == "Merged PR from history"
        assert by_tid["t-notitle-pr"]["work_summary"] == "PR #803"
        assert by_tid["t-priv-iss"]["work_summary"] == "Private work item (details withheld)"
        assert by_tid["t-priv-iss"]["work_link"] is None
        withheld = [r for r in rows if r["project"]["status"] == "withheld"]
        assert len(withheld) == 1 and withheld[0]["work_link"] is None


def test_approved_palette_lives_once_in_machinery_css_not_in_single_pages():
    """Defect class (#2598 B): individual dashboards duplicate or drift from the approved light/dark colour
    table in machinery.css, or telemetry.html references removed local token aliases (--attn-fill, --unk)."""
    import re

    from lu_machinery.common.repo_root import machinery_path

    dashboards = machinery_path("api/dashboards")
    shared_css = (dashboards / "machinery.css").read_text(encoding="utf-8")
    for token in (
        "#f8f7f1", "#fffefa", "#152f2b", "#506461", "#006754", "#dceee6",
        "#963c0b", "#fce7d1", "#634a86", "#efeaf7", "#a31566",
        "#101d20", "#18292c", "#f2f4eb", "#b3c9c8", "#82e1c4", "#1d443e",
        "#ffc18b", "#493025", "#dbc5ff", "#39314c", "#ffe663",
    ):
        assert token in shared_css, f"approved colour {token} missing from machinery.css"

    palette_decls = re.compile(
        r"--(?:bg|card|fg|muted|line|ok|ok-fill|warn|warn-fill|bad|unknown|unknown-fill|link|soft|focus|attn-fill|unk|unk-fill)\s*:"
    )
    html_pages = sorted(dashboards.glob("*.html"))
    assert len(html_pages) == 16
    for page in html_pages:
        body = page.read_text(encoding="utf-8")
        assert '<link rel="stylesheet" href="/machinery.css">' in body, page.name
        assert not palette_decls.search(body), f"{page.name} still duplicates shared palette tokens"

    telemetry_html = (dashboards / "telemetry.html").read_text(encoding="utf-8")
    for alias in (r"--attn-fill\b", r"--unk\b", r"--unk-fill\b"):
        assert not re.search(alias, telemetry_html), f"telemetry.html still references removed alias {alias}"
    for shared_token in ("var(--warn-fill)", "var(--unknown)", "var(--unknown-fill)"):
        assert shared_token in telemetry_html, f"telemetry.html missing shared token {shared_token}"


def test_on_demand_public_queries_never_restore_revoked_events_from_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A serving worker must reclassify cached events on revocation and refuse absent or expired proof."""
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(snapshot_store, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(telemetry_query, "_now", lambda: NOW)
    ctx = fixture_context(tmp_path)
    fixtures.build(ctx.roots.batch_state_dir.parent, NOW)
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    paths = ["/api/telemetry/v1/" + path for path in (
        "trace/heldout-fix-1", "work-item?repo=pub&pr=101", "capacity?task_id=heldout-fix-1",
        "errors?hours=23", "tasks?hours=23", "process-report?until=2026-11-28T12:00:00Z",
        "deploy-check?deployed_at=2026-11-28T10:00:00Z",
    )]
    pairs = snapshot_store.registry_public_pairs()
    assert pairs
    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(ctx))
    try:
        with _client(app, peer="203.0.113.9") as public, _client(app) as trusted:
            for proof in (None, snapshot_store.VisibilityProof(pairs, pairs, time.time() - 211),
                          snapshot_store.VisibilityProof(frozenset(), frozenset(), time.time())):
                writer.publish_visibility(proof)
                for path in [*paths, "/api/telemetry/v1/servers?extra=1",
                             "/api/telemetry/v1/tests?repo=pub&run_id=9001", "/api/telemetry/v1/triggers?repo=pub&pr=101"]:
                    response = public.get(path)
                    assert response.status_code == 503 and response.json()["detail"] == "telemetry_unavailable", path
                    if path in paths:
                        assert trusted.get(path).status_code == 200, path
            writer.publish_visibility(snapshot_store.VisibilityProof(pairs, pairs, time.time()))
            for path in paths:
                response = public.get(path)
                assert response.status_code == 200, path
                assert response.json()["denominators"]["events_considered"] > 0, path
            writer.publish_visibility(snapshot_store.VisibilityProof(pairs, frozenset(), time.time()))
            for path in paths:
                response = public.get(path)
                if path in paths[:3]:
                    assert response.status_code == 404, path
                else:
                    assert response.status_code == 200 and response.json()["denominators"]["events_considered"] == 0, path
                assert trusted.get(path).status_code == 200, path
    finally:
        writer.close()


def test_legacy_monitor_without_snapshot_store_never_restores_unconfirmed_events_or_breaks_empty_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a collector, a missing GitHub reading must hide registered events and preserve route contracts."""
    from lu_machinery.api import git_hygiene_router, state_helpers

    for module in (emit_mod, git_hygiene_router, snapshot_store):
        monkeypatch.setattr(module, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(telemetry_query, "_now", lambda: NOW)
    ctx = fixture_context(tmp_path)
    fixtures.build(ctx.roots.batch_state_dir.parent, NOW)
    legacy = create_app(ctx, snapshot_mode="legacy", lifespan=_no_lifespan, product=ProductContribution())
    trace = "/api/telemetry/v1/trace/heldout-fix-1"
    with _client(legacy, peer="203.0.113.9") as public, _client(legacy) as trusted:
        assert trusted.get(trace).status_code == 200
        assert public.get(trace).status_code == 404
        assert public.get("/api/telemetry/v1/work-item?repo=pub&pr=101").status_code == 404
        assert public.get("/api/telemetry/v1/servers").status_code == 200
        for route in ("errors", "capacity", "tasks", "process-report"):
            response = public.get(f"/api/telemetry/v1/{route}")
            assert response.status_code == 200, route
            assert response.json()["denominators"]["events_considered"] == 0, route
        key = git_hygiene_router._pull_requests_cache_key(ctx)
        for private, expected in ((False, 200), (True, 404)):
            state_helpers.cache_set(key, {
                "status": "ok", "observed_at": datetime.now(UTC).isoformat(),
                "repositories": [{"key": "pub", "repository": fixtures.REPOS["pub"].github,
                                  "status": "ok", "private": private}],
            })
            assert public.get(trace).status_code == expected


def test_revocation_during_on_demand_query_discards_in_flight_response(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """An on-demand trace opened before a privacy change must not leave the server after revocation."""
    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(app.state.ctx))
    trace = telemetry_query.trace

    def revoke(*args, **kwargs):
        body = trace(*args, **kwargs)
        writer.publish_visibility(None)
        return body

    monkeypatch.setattr(telemetry_query, "trace", revoke)
    try:
        with _client(app, peer="203.0.113.9") as client:
            response = client.get("/api/telemetry/v1/trace/heldout-fix-1")
            assert response.status_code == 503 and response.json() == {"detail": "telemetry_unavailable"}
    finally:
        writer.close()


def test_health_page_contract_hides_owner_waits_withholds_old_readings_and_scales_past_two_servers() -> None:
    """Defect class: Health mounts 'Needs the owner', shows old evening numbers as today's, fabricates 0 on
    unreadable sources, exposes hex task IDs as work titles, or assumes exactly two servers (#3973)."""
    from lu_machinery.api import config as api_config

    mp = api_config.MonitorProjects(
        named={}, hidden=frozenset(), hidden_slugs=frozenset(),
        active_slugs={"machinery": "agentic-machinery/machinery"}, aggregate_keys={}, reason=None,
    )
    hex_label, _ = telemetry_router._work_label(
        {"repo": "machinery", "visibility": "public", "logical_task_id": "7e20ce9f30de543839be972c"},
        {"status": "public_other"}, {"task_id": "7e20ce9f30de543839be972c"}, mp, {}, {},
    )
    assert hex_label == "Recorded task"

    dashboards = machinery_path("api/dashboards")
    html = (dashboards / "telemetry.html").read_text(encoding="utf-8")
    assert "<body data-monitor-health>" in html
    assert "__MACHINERY_VERSION__" in html

    node_script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require(process.argv[1]);
const html = fs.readFileSync(path.join(path.dirname(process.argv[1]), 'telemetry.html'), 'utf8');
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
const body = inline.slice(0, inline.indexOf('\nbindTelemetryPage();'));

// 1. Browser bootstrap with data-monitor-health skips Needs the owner while still populating #machinery-version.
const vm = require('node:vm');
const fetchedUrls = [];
const inserted = [];
const versionEl = {dataset: {version: '0.1.185', repository: 'agentic-machinery/machinery'}, innerHTML: ''};
const mainEl = {firstChild: null, insertBefore(node) { inserted.push(node); }};
const mkNode = () => ({id: '', className: '', innerHTML: '', textContent: '', dataset: {}, hidden: false,
  setAttribute() {}, querySelector() { return mkNode(); }, querySelectorAll() { return []; }, addEventListener() {}});
let onReady = null;
const browserCtx = {
  URL, Headers, AbortController, Date, Math, Object, Array, Set, Map, RegExp, Number, String, Boolean, JSON, Error,
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
  fetch: async url => { fetchedUrls.push(String(url)); return {ok: true, status: 200, headers: new Headers(), text: async () => '{}'}; },
  location: {pathname: '/telemetry', search: '', hash: ''},
  document: {
    body: {hasAttribute: name => name === 'data-monitor-health'},
    documentElement: {dataset: {}},
    createElement: () => mkNode(),
    getElementById: id => id === 'machinery-version' ? versionEl : null,
    querySelector: sel => sel === 'main' ? mainEl : null,
    querySelectorAll: () => [],
    addEventListener: (ev, fn) => { if (ev === 'DOMContentLoaded') onReady = fn; },
  },
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), browserCtx);
assert.equal(typeof onReady, 'function');
onReady();
assert.equal(inserted.length, 0, 'Health must not insert Needs the owner section');
assert.equal(fetchedUrls.some(u => u.includes('owner-waits')), false, 'Health must not fetch owner-waits');
assert.match(versionEl.innerHTML, /lu-machinery 0\.1\.185/);

// 2. Whole-page old reading shows one banner at top and withholds old numbers across Failed work & Servers;
//    60 failures collapse to closed cause lines with exact counts; 3 servers render dynamically; unreadable shows no 0.
const els = {};
const mkEl = () => ({textContent: '', innerHTML: '', hidden: true, className: '', dataset: {}, classList: {toggle() {}}, querySelectorAll() { return []; }});
globalThis.document = {
  getElementById: id => (els[id] ||= mkEl()),
  querySelector: () => null,
  querySelectorAll: () => [],
};
const ui = new Function('Machinery', body + '\nreturn {state, snapshotReadings, paintAll, renderServers, renderErrors, renderNotStarted, wholePageOld};')(M);

const sixty = Array.from({length: 60}, (_, i) => ({
  ts: '2026-12-30T10:00:00Z', stage: 'run', stage_label: 'Run',
  cause_known: true, cause_plain: i < 35 ? 'No output before the silence limit' : 'Exceeded the hard time limit',
  symptom: 'Timed out', attempts: (i % 3) + 1, owner: 'Monitor: API and pages',
  project: {name: 'Machinery', key: 'machinery'}, work_summary: `task-work-${i}`, drill: {task_id: `task-work-${i}`},
}));
const freshErr = {
  caller_scope: 'trusted', denominators: {events_considered: 120, log_complete: true},
  result: {monitor: {failed_work_total: 60, failed_work: sixty, recovered_work_total: 0, recovered_work: [],
    refused_tasks_total: 0, refused_starts: [], cancelled_work_total: 0, cancelled_work: [],
    unknown_outcomes_total: 0, unknown_outcomes: [], missing_traces: {missing: 0, total_started_runs: 60},
    token_freshness: {state: 'fresh', observed_at: '2026-12-30T10:00:00Z', stale_after_s: 420},
    reporting_alerts: {status: 'ok', observed_at: '2026-12-30T10:00:00Z', stale_after_s: 60, alerts: []},
    stage_timing: {delivered_tasks: 12, complete_splits: 12, stages: {authoring_other: {p50_s: 90, p95_s: 200, known: 12}}}}},
};
const threeSrvs = {
  availability: 'ok',
  result: {servers: [
    {server_key: 'main', label: 'Main server', scrape_state: 'up', load_1m: 1.2, cpus: 8, memory: {used_bytes: 8e9, total_bytes: 32e9, used_pct: 25}, disk_root: {used_bytes: 50e9, total_bytes: 200e9, used_pct: 25}},
    {server_key: 'second', label: 'Second server', scrape_state: 'up', load_1m: 2.0, cpus: 8, memory: {used_bytes: 10e9, total_bytes: 32e9, used_pct: 31}, disk_root: {used_bytes: 170e9, total_bytes: 200e9, used_pct: 85}},
    {server_key: 'remote-2', label: 'Third server', scrape_state: 'down', load_1m: null, cpus: null, memory: null, disk_root: null},
  ]},
};

// Case A: Both primary snapshots are 14 hours 11 minutes old -> ONE banner, old numbers withheld.
const oldReceipt = {ageHeader: '51060', boundHeader: '360', receivedAt: Date.now(), receivedMono: M.snapshotClockStamp(), stale: true, failed: false};
ui.state.errorsDoc = freshErr;
ui.state.serversDoc = threeSrvs;
ui.snapshotReadings.set(freshErr, {...oldReceipt});
ui.snapshotReadings.set(threeSrvs, {...oldReceipt});
ui.paintAll();
assert.equal(els['stale-banner'].hidden, false);
assert.match(els['stale-banner'].textContent, /14 hours 11 minutes old — reading again now/);
assert.doesNotMatch(els['errors-content'].innerHTML, /60 pieces of work failed/);
assert.doesNotMatch(els['servers-content'].innerHTML, /Main server/);

// Case B: Fresh readings arrive -> banner hidden, 60 failures collapse into 2 closed cause lines (35 + 25), 3 servers shown.
const freshReceipt = {ageHeader: '10', boundHeader: '360', receivedAt: Date.now(), receivedMono: M.snapshotClockStamp(), stale: false, failed: false};
ui.snapshotReadings.set(freshErr, {...freshReceipt});
ui.snapshotReadings.set(threeSrvs, {...freshReceipt});
ui.paintAll();
assert.equal(els['stale-banner'].hidden, true);
assert.match(els['errors-content'].innerHTML, /60 pieces of work failed/);
assert.match(els['errors-content'].innerHTML, /No output before the silence limit[\s\S]*>35</);
assert.match(els['errors-content'].innerHTML, /Exceeded the hard time limit[\s\S]*>25</);
assert.doesNotMatch(els['errors-content'].innerHTML, /<details[^>]*\bopen\b/);
assert.match(els['servers-content'].innerHTML, /Main server[\s\S]*Well/);
assert.match(els['servers-content'].innerHTML, /Second server[\s\S]*Disk high/);
assert.match(els['servers-content'].innerHTML, /Third server[\s\S]*Down/);

// Case C: Unreadable sources never show 0.
ui.state.errorsDoc = null;
ui.state.errorsError = {status: 503, detail: 'telemetry_unavailable'};
ui.state.serversDoc = null;
ui.state.serversError = {status: 503, detail: 'telemetry_unavailable'};
ui.paintAll();
assert.match(els['errors-content'].innerHTML, /could not be read/i);
assert.doesNotMatch(els['errors-content'].innerHTML, /\b0\b/);
assert.match(els['servers-content'].innerHTML, /could not be read/i);
assert.doesNotMatch(els['servers-content'].innerHTML, /\b0\b/);
"""
    ran = subprocess.run(["node", "-e", node_script, str(dashboards / "machinery.js")], capture_output=True, text=True, check=False, timeout=30)
    assert ran.returncode == 0, ran.stdout + ran.stderr


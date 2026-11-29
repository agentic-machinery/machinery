"""``/api/telemetry/v1`` caller scoping on the real Monitor app (TRACETEL-1128 plan Slice 4).

Trusted caller authorization is the connection itself (the shared local body-read guard); nothing a caller writes
(headers, parameters, credentials of its own) widens a public request.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import telemetry_router
from lu_machinery.api.main import PublicTelemetryCollector, create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import ProductContribution
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import query as telemetry_query
from tests.telemetry import heldout_fixtures as fixtures

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
PRIVATE_PATHS = (
    "/api/telemetry/v1/trace/heldout-capacity-1",
    "/api/telemetry/v1/capacity?task_id=heldout-capacity-1",
    "/api/telemetry/v1/tests?repo=priv&run_id=9001",
    "/api/telemetry/v1/triggers?repo=priv&pr=103",
)
UNKNOWN_PATHS = (
    "/api/telemetry/v1/trace/never-dispatched",
    "/api/telemetry/v1/capacity?task_id=never-dispatched",
    "/api/telemetry/v1/tests?repo=priv&run_id=424242",
    "/api/telemetry/v1/triggers?repo=priv&pr=999",
)


@asynccontextmanager
async def _no_lifespan(_app: FastAPI) -> Iterator[None]:
    yield


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    context = fixture_context(tmp_path)
    fixtures.build(context.roots.batch_state_dir.parent, NOW)
    assert (context.roots.batch_state_dir / "telemetry").is_dir()
    return create_app(context, lifespan=_no_lifespan, product=ProductContribution())


def _client(app: FastAPI, *, peer: str = "127.0.0.1", base_url: str = "http://127.0.0.1:8765") -> TestClient:
    return TestClient(app, base_url=base_url, client=(peer, 50000))


SELF_ASSERTED = [
    {"X-Forwarded-For": "127.0.0.1"},
    {"Forwarded": "for=127.0.0.1"},
    {"Authorization": "Bearer operator"},
    {"X-Telemetry-Caller": "trusted", "X-Caller-Scope": "all"},
    {"X-Real-IP": "127.0.0.1"},
]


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


def test_full_slots_answer_busy_and_malformed_requests_take_none(app: FastAPI) -> None:
    """Defect class: scans beyond the bound queue up, a malformed request needs a slot, or a slot leaks."""
    taken = [telemetry_router._query_slots.acquire(blocking=False) for _ in range(telemetry_router.QUERY_CONCURRENCY)]
    assert all(taken)
    try:
        with _client(app) as client:
            busy = client.get("/api/telemetry/v1/errors?hours=1")
            malformed = client.get("/api/telemetry/v1/errors?hours=1&since=2026-11-28T00:00:00%2B00:00")
    finally:
        for _ in taken:
            telemetry_router._query_slots.release()
    assert busy.status_code == 503 and busy.json() == {"detail": "telemetry_busy"}
    assert busy.headers["retry-after"] == "1"
    assert malformed.status_code == 422
    with _client(app) as client:
        for _ in range(telemetry_router.QUERY_CONCURRENCY + 1):  # every slot came back
            assert client.get("/api/telemetry/v1/errors?hours=1").status_code == 200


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
    assert trusted_by_id["heldout-fix-1"]["stages"] == {"run": "ok", "review": "ok", "ci": "failed"}
    assert trusted_by_id["heldout-fix-1"]["failed_stage"] == "ci"
    assert trusted_by_id["heldout-fix-1"]["review_rounds"] == 1
    assert trusted_by_id["heldout-capacity-1"]["never_started_reason"] == "admission_capacity"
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
        assert obs["dashboards"] == {"telemetry": None, "model_stats": None}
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

    app_only_pub = create_app(ctx_only_pub, lifespan=_no_lifespan, product=ProductContribution())
    app_with_priv = create_app(ctx_with_priv, lifespan=_no_lifespan, product=ProductContribution())
    with _client(app_only_pub, peer="203.0.113.9") as c1, _client(app_with_priv, peer="203.0.113.9") as c2:
        b1, b2 = c1.get("/api/telemetry/v1/tasks?hours=24").json(), c2.get("/api/telemetry/v1/tasks?hours=24").json()
    assert b1 == b2
    assert [row["task_id"] for row in b1["result"]["tasks"]] == ["pub-only-1"]

    # Malformed arguments fail 422 before taking a scan slot.
    with _client(app) as trusted:
        assert trusted.get("/api/telemetry/v1/tasks?hours=0").status_code == 422
        assert trusted.get("/api/telemetry/v1/tasks?hours=1&since=2026-11-28T00:00:00%2B00:00").status_code == 422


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
        "/grafana?x=1",
        "/grafana#frag",
        "https://" + "user" + "@" + "grafana.example.invalid",
        "https://" + "u" + ":" + "p" + "@grafana.example.invalid",
        "https://grafana.example.invalid?x=1",
        "https://grafana.example.invalid#frag",
        "https://grafana.example.invalid/../etc",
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
    assert cfg["dashboards"] == {"telemetry": None, "model_stats": "good-uid_1"}
    assert cfg["loki"] == {"datasource_uid": None, "selector": None}

    # Public callers never receive host Grafana URL or custom env settings.
    pub_cfg = telemetry_router.observability_links_config(telemetry_query.PUBLIC_CALLER)
    assert pub_cfg["grafana_state"] == "trusted_caller_required"
    assert pub_cfg["grafana_url"] is None
    assert pub_cfg["dashboards"] == {"telemetry": None, "model_stats": None}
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
    app = create_app(context, lifespan=_no_lifespan, product=ProductContribution())

    with _client(app) as trusted, _client(app, peer="203.0.113.9") as public:
        page_resp = trusted.get("/telemetry")
        assert page_resp.status_code == 200
        served_html = page_resp.text
        assert "__MACHINERY_" not in served_html
        assert 'href="/telemetry" aria-current="page"' in served_html
        assert re.search(r"localhost:\d+", served_html) is None
        assert re.search(r"127\.0\.0\.1:\d+", served_html) is None

        tasks_trusted = trusted.get("/api/telemetry/v1/tasks?hours=24").json()
        trace_public_task = trusted.get("/api/telemetry/v1/trace/heldout-fix-1").json()
        trace_private_task = trusted.get("/api/telemetry/v1/trace/heldout-capacity-1").json()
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
const ui = new Function('Machinery', body + '\nreturn {renderTrace, renderTasks, renderErrors, renderDeployCheck, buildGrafanaLinks, safeGrafanaBase};')(M);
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

// 503 busy and unknown capacity never paint as empty healthy state.
const busyHtml = ui.renderTrace(null, {status: 503, detail: 'telemetry_busy'}, {taskId: 'heldout-fix-1'});
assert.match(busyHtml, /busy with concurrent scans/);
assert.match(busyHtml, /data-retry-trace/);
const unknownCapHtml = ui.renderErrors(data.errorsTrusted, null, {result: {state: 'unknown', settlements: null}}, null);
assert.match(unknownCapHtml, /Unknown \(no settlements observed in this window\)/);

// XSS and unsafe URL guards.
assert.equal(ui.safeGrafanaBase('javascript:alert(1)'), null);
assert.equal(ui.safeGrafanaBase('//evil.example'), null);
const xssHtml = ui.renderTrace(null, {status: 404, detail: 'not_found'}, {taskId: '<img src=x onerror=alert(1)>'});
assert.doesNotMatch(xssHtml, /<img/);
assert.match(xssHtml, /&lt;img src=x onerror=alert\(1\)&gt;/);
"""
    ran = subprocess.run(
        ["node", "-e", node_script, str(dashboards / "machinery.js"), payload],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr

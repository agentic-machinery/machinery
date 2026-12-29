"""API, contract, reconciliation, brief, and home-page tests for /api/state/owner-orders/v1 (#3024)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from lu_machinery.api import (
    main as api_main,
)
from lu_machinery.api import (
    orient_steering,
    owner_orders_router,
    planning,
    route_contracts,
    snapshot_store,
    state_helpers,
)
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer import load_config_data
from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.signals.registry import load_registry


def _make_cli(tmp_path: Path) -> Path:
    cli = tmp_path / "fake-driver-state"
    cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)
    return cli


def _sample_cli_payload(items: list[dict], *, as_of: str = "2026-12-25T11:00:00Z") -> str:
    return json.dumps({
        "schema": "owner_orders.v1",
        "as_of": as_of,
        "min_age_days": 3.0,
        "limit": 10,
        "counts": {
            "total_active": 12,
            "by_kind": {"operator_order": 8, "decision": 2, "standing_order": 2},
            "by_kind_and_age": {
                k: {"<1d": 0, "1-3d": 0, "3-7d": 1, "7-14d": 1, "14-30d": 0, ">=30d": 0}
                for k in ("operator_order", "decision", "standing_order")
            },
            "dispositions": {
                "red_standing_steps": sum(1 for i in items if i["category"] == "standing_step"),
                "proven_standing_steps": 1,
                "unproven_action_over_3d": sum(1 for i in items if i["category"] != "standing_step"),
                "recent_under_3d": 1,
                "proven_pending_close": 1,
                "standing_rules_apart": 1,
                "non_actionable_decisions": 1,
                "joined_duplicates_and_children": 0,
                "not_entered_owner_messages": sum(1 for i in items if i["category"] == "not_entered"),
            },
            "unproven_total": len(items),
            "groups_total": len(items),
            "shown": len(items),
            "overflow": 0,
        },
        "reduction_method": "Standing rules apart; duplicates joined; top 10 shown.",
        "items": items,
    })


def _item(
    item_id: str,
    *,
    kind: str = "operator_order",
    category: str = "order",
    issues: list[str] | None = None,
    summary: str = "Implement deterministic check",
    red_flags: list[str] | None = None,
    qualifying_count: int = 0,
    standing_check: dict | None = None,
) -> dict:
    return {
        "id": item_id,
        "alias": None,
        "kind": kind,
        "category": category,
        "lane": "cto",
        "owner": "claude-cto",
        "status": "open",
        "created_utc": "2026-12-20T10:00:00Z",
        "age_days": 5.0,
        "target_utc": None,
        "overdue": False,
        "summary": summary,
        "summary_withheld": False,
        "issues": issues or [],
        "issue_state": "linked" if issues else "missing",
        "red_flags": red_flags or ["unproven_over_3d"],
        "missing": "no verification proof",
        "standing_check": standing_check,
        "proof": {"evidence_count": qualifying_count, "qualifying_count": qualifying_count, "last_evidence_at": None},
        "joined_ids": [],
        "cost_score": 3,
    }


def _repos() -> dict[str, FleetRepo]:
    return {
        "machinery": FleetRepo(
            key="machinery", local_name="machinery", github="agentic-machinery/machinery",
            role="public-infra", visibility="public", default=False,
        ),
        "private-ops": FleetRepo(
            key="private-ops", local_name="private-ops", github="org/private-ops",
            role="private-ops", visibility="private", default=False,
        ),
    }


def test_owner_orders_route_contract_snapshot_and_signals_registered() -> None:
    """Defect class: /api/state/owner-orders/v1 missing from route contracts, snapshot store, schedule, or signals registry."""
    contract = route_contracts.contract_for_route("/api/state/owner-orders/v1")
    assert contract is not None
    assert contract.match == "exact"
    assert contract.mutates is False
    assert contract.locality == "cluster_authoritative"
    assert contract.response_schema_version == "owner_orders.v1"

    assert "owner-orders:default" in snapshot_store.SNAPSHOT_SPECS_BY_KEY
    assert "owner-orders:monitor" in snapshot_store.SNAPSHOT_SPECS_BY_KEY
    schedule_keys = set(load_config_data("monitor_schedule.yaml")["snapshots"])
    assert {"owner-orders:default", "owner-orders:monitor"} <= schedule_keys
    req_default = Request({"type": "http", "method": "GET", "path": "/api/state/owner-orders/v1", "query_string": b"", "headers": []})
    req_monitor = Request({"type": "http", "method": "GET", "path": "/api/state/owner-orders/v1", "query_string": b"view=monitor", "headers": []})
    assert snapshot_store.resolve_request_snapshot(req_default)[0].key == "owner-orders:default"
    assert snapshot_store.resolve_request_snapshot(req_monitor)[0].key == "owner-orders:monitor"

    reg = load_registry(check_imports=False, check_runbooks=False)
    refs = {(s.kind, s.ref) for sig in reg.signals for s in sig.surfaces}
    assert ("route", "/api/state/owner-orders/v1") in refs
    assert ("ui_predicate", "index.html:renderBriefOwnerOrders") in refs


def test_owner_orders_api_reconciles_issue_state_and_withholds_private_and_owner_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: closed-without-evidence issues missed, private repo refs leaked, or quoted owner speech exposed."""
    cli = _make_cli(tmp_path)
    monkeypatch.setenv(owner_orders_router.DRIVER_STATE_CLI_ENV, str(cli))
    monkeypatch.setattr(owner_orders_router, "load_fleet_repos", _repos)

    ctx = fixture_context(tmp_path)
    app = api_main.create_app(ctx, product=EMPTY)

    snap = planning.IssueSnapshot(
        public=frozenset({"agentic-machinery/machinery"}),
        aliases={"agentic-machinery/machinery": "machinery"},
        issues={("agentic-machinery/machinery", 3024): planning.Issue(title="Order watch", body="")},
        dependencies={},
        unresolved=frozenset(),
        repositories_read=1,
        key_by_slug={"agentic-machinery/machinery": "machinery"},
        complete_repos=frozenset({"agentic-machinery/machinery"}),
    )
    monkeypatch.setattr(planning, "stored_issues", lambda _ctx: (snap, 5.0))

    raw_items = [
        _item("C-0001", issues=["machinery#3024"], summary="Open linked order"),
        _item("C-0002", issues=["machinery#9999"], summary="Issue closed without tracker proof"),
        _item("C-0003", issues=[], summary='Quoted "owner words" leak attempt'),
        _item("C-0004", issues=["private-ops#42"], summary="Rotate backup job tracked at private-ops#42"),
        {
            **_item(
                "MSG-20261221-1015",
                kind="owner_message",
                category="not_entered",
                issues=[],
                summary="Owner message of 2026-12-21 10:15Z was not entered in the tracker",
                red_flags=["not_entered"],
            ),
            "status": "not_entered",
            "summary_withheld": True,
            "missing": "not entered in the tracker (check private owner-messages/2026-12-21.md at 10:15Z)",
        },
    ]
    payload_str = _sample_cli_payload(raw_items)
    monkeypatch.setattr(
        owner_orders_router.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=payload_str, stderr=""),
    )

    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    resp = client.get("/api/state/owner-orders/v1")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["response_schema_version"] == "owner_orders.v1"
    assert body["availability"] == "available"
    assert body["total_unproven"] == 5
    by_id = {row["id"]: row for row in body["items"]}

    assert by_id["C-0001"]["issue_state"] == "open"
    assert by_id["C-0001"]["issues"]["public"][0]["url"] == "https://github.com/agentic-machinery/machinery/issues/3024"

    assert by_id["C-0002"]["issue_state"] == "closed_without_evidence"
    assert "closed_without_evidence" in by_id["C-0002"]["red_flags"]

    assert by_id["C-0003"]["issue_state"] == "missing"
    assert "missing_issue" in by_id["C-0003"]["red_flags"]
    assert by_id["C-0003"]["summary_withheld"] is True
    assert "owner words" not in by_id["C-0003"]["summary"]

    assert by_id["C-0004"]["issues"]["public"] == []
    assert by_id["C-0004"]["issues"]["private_count"] == 1
    assert by_id["C-0004"]["summary_withheld"] is True
    assert "private-ops" not in json.dumps(by_id["C-0004"])
    assert "#42" not in json.dumps(by_id["C-0004"])

    assert by_id["MSG-20261221-1015"]["category"] == "not_entered"
    assert "not_entered" in by_id["MSG-20261221-1015"]["red_flags"]

    # Incomplete issue snapshot (complete_repos empty) must NEVER mark an absent issue as closed_without_evidence.
    incomplete_snap = planning.IssueSnapshot(
        public=frozenset({"agentic-machinery/machinery"}),
        aliases={"agentic-machinery/machinery": "machinery"},
        issues={},
        dependencies={},
        unresolved=frozenset(),
        repositories_read=1,
        key_by_slug={"agentic-machinery/machinery": "machinery"},
        complete_repos=frozenset(),
    )
    monkeypatch.setattr(planning, "stored_issues", lambda _ctx: (incomplete_snap, 5.0))
    resp_inc = client.get("/api/state/owner-orders/v1")
    assert resp_inc.status_code == 200
    by_id_inc = {row["id"]: row for row in resp_inc.json()["items"]}
    assert by_id_inc["C-0002"]["issue_state"] == "unverified"
    assert "closed_without_evidence" not in by_id_inc["C-0002"]["red_flags"]


def test_owner_orders_api_guard_errors_and_no_cache_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: non-loopback caller allowed, outage reported as 0 orders, or failed read cached."""
    cli = _make_cli(tmp_path)
    monkeypatch.setenv(owner_orders_router.DRIVER_STATE_CLI_ENV, str(cli))
    monkeypatch.setattr(owner_orders_router, "load_fleet_repos", _repos)
    ctx = fixture_context(tmp_path)
    app = api_main.create_app(ctx, product=EMPTY)

    # Non-loopback client refused.
    remote = TestClient(app, base_url="http://127.0.0.1:8765", client=("192.0.2.5", 50000))
    refused = remote.get("/api/state/owner-orders/v1")
    assert refused.status_code == 403
    assert refused.headers.get("cache-control") == "no-store"

    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    assert local.get("/api/state/owner-orders/v1?view=bogus").status_code == 422
    assert local.get("/api/state/owner-orders/v1?view=monitor&view=monitor").status_code == 422

    # Exit 3 -> db_unavailable with total_unproven=None (never 0).
    monkeypatch.setattr(
        owner_orders_router.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=3, stdout="", stderr="db down"),
    )
    db_err = local.get("/api/state/owner-orders/v1").json()
    assert db_err["availability"] == "db_unavailable"
    assert db_err["total_unproven"] is None
    assert db_err["items"] == []

    # Invalid JSON -> invalid_payload.
    monkeypatch.setattr(
        owner_orders_router.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout='{"schema":"wrong"}', stderr=""),
    )
    bad = local.get("/api/state/owner-orders/v1").json()
    assert bad["availability"] == "invalid_payload"
    assert bad["total_unproven"] is None


def test_owner_orders_in_monitor_brief_and_home_page_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: Monitor brief triggers live CLI read, omits owner_orders, or index.html misrenders count/XSS/unknown."""
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(
        owner_orders_router,
        "owner_orders_reading",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("build_brief must never spawn CLI")),
    )
    now = datetime(2026, 12, 25, 11, 0, tzinfo=UTC)
    stored_payload = {
        "response_schema_version": "owner_orders.v1",
        "availability": "available",
        "observed_at": "2026-12-25T10:59:50Z",
        "as_of": "2026-12-25T10:59:50Z",
        "total_unproven": 3,
        "groups_total": 2,
        "overflow": 0,
        "counts": {"dispositions": {"red_standing_steps": 1}, "owner_line": "3 open, oldest C-0111, waiting C-0222 <script>"},
        "reduction_method": "Standing rules apart.",
        "items": [
            {
                **_item(
                    "C-12563",
                    kind="decision",
                    category="standing_step",
                    summary="Teacher review after each deploy <script>x</script>",
                    red_flags=["standing_proof_stale"],
                ),
                "issues": {"public": [], "private_count": 0},
                "issue_state": "missing",
            },
        ],
    }
    cache_key = state_helpers.ctx_scoped_ttl_key(ctx, "owner-orders", "reading")
    state_helpers.cache_set(cache_key, stored_payload)
    try:
        brief = orient_steering.build_brief(ctx, now=now)
    finally:
        state_helpers.cache_invalidate(cache_key)

    sec = brief["owner_orders"]
    assert sec["state"] == "fresh"
    assert sec["total_unproven"] == 3
    assert sec["groups_total"] == 2
    assert len(sec["items"]) == 1
    assert sec["items"][0]["id"] == "C-12563"

    # Verify index.html renders renderBriefOwnerOrders cleanly with XSS escaping and distinct unknown/zero states.
    index_html_path = machinery_path("api/dashboards/index.html")
    html_text = index_html_path.read_text(encoding="utf-8")
    assert 'id="brief-owner-orders"' in html_text
    assert "function renderBriefOwnerOrders(" in html_text
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const html = fs.readFileSync(process.argv[1], 'utf8');
const start = html.indexOf('function renderBriefOwnerOrders(');
const end = html.indexOf('function renderBriefBlocked(');
if (start < 0 || end < 0) throw new Error('renderBriefOwnerOrders not found');
const fnSrc = html.slice(start, end);
const ctx = {
  briefSectionState: (sec) => ({state: sec?.state || 'unknown', ageS: sec?.age_s ?? null, boundS: sec?.bound_s ?? 90, reason: sec?.reason || null}),
  escapeHtml: (s) => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  plainReason: (r) => r ? String(r).replaceAll('_', ' ') : '',
  safeHref: (u) => (typeof u === 'string' && u.startsWith('https://')) ? u : null,
  sectionMetaFooter: (_sec, _st, more = '') => `<div class="foot">${more}</div>`,
};
vm.runInNewContext(fnSrc, ctx);
const out = ctx.renderBriefOwnerOrders(JSON.parse(process.argv[2]));
if (!out.includes('C-12563') || !out.includes('>3<') || !out.includes('Overdue check') || out.includes('<script>')) {
  throw new Error('unexpected render output: ' + out);
}
if (!out.includes('C-0111') || !out.includes('C-0222')) throw new Error('missing daily line');
const waiting = ctx.renderBriefOwnerOrders({state: 'fresh', total_unproven: 0, counts: {owner_line: 'Waiting C-0222'}});
if (!waiting.includes('C-0222')) throw new Error('questions hidden at zero orders');
const unk = ctx.renderBriefOwnerOrders({state: 'unknown', reason: 'owner_orders_pending'});
if (!unk.includes('Could not check your orders') || unk.includes('Every tracked order')) throw new Error('unknown misrendered: ' + unk);
const zero = ctx.renderBriefOwnerOrders({state: 'fresh', age_s: 5, bound_s: 90, total_unproven: 0, groups_total: 0, overflow: 0, items: []});
if (!zero.includes('Every tracked order and repeating check is proven')) throw new Error('zero misrendered: ' + zero);
console.log('OK');
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(index_html_path), json.dumps(sec)],
        capture_output=True, text=True, check=False, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


def test_legacy_cli_private_github_url_with_no_issue_link_is_withheld() -> None:
    url = "https://github.com/org/private-ops/pull/42"
    row = _item("C-0001", summary=f"Investigate {url}")
    row.update(alias=url, missing=f"Check {url}")
    payload = _sample_cli_payload([row])
    for repos in (_repos(), None):
        result = owner_orders_router._parse_cli_payload(payload, repos, None)
        assert result is not None
        assert result[3][0]["summary_withheld"]
        assert "private-ops" not in json.dumps(result)


@pytest.mark.parametrize("covered", [True, False])
def test_partial_multi_repo_snapshot_cannot_prove_all_linked_issues_closed(covered: bool) -> None:
    repos = _repos()
    repos["other"] = FleetRepo(key="other", github="org/other", local_name="other", role="public-code")
    first = repos["machinery"].github
    snap = planning.IssueSnapshot(
        public=frozenset({first, "org/other"} if covered else {first}), aliases={}, issues={},
        dependencies={}, unresolved=frozenset(), repositories_read=1, complete_repos=frozenset({first}),
    )
    payload = _sample_cli_payload([_item("C-0001", issues=["machinery#1", "other#2"])])
    result = owner_orders_router._parse_cli_payload(payload, repos, snap)
    assert result is not None
    item = result[3][0]
    assert item["issue_state"] == "unverified"
    assert "closed_without_evidence" not in item["red_flags"]


def test_new_kinds_and_pending_waits_survive_cli_validation_without_forwarding_free_text():
    """A closed, unproved next action or duplicate minute must not blank the whole dashboard."""
    raw = json.loads(_sample_cli_payload([
        {**_item("C-0003", kind="next_action"), "status": "done"},
        _item("MSG-20261215-1100-2", kind="owner_message", category="not_entered"),
    ]))
    counts = raw["counts"]
    counts["by_kind"]["next_action"] = 1
    counts["by_kind_and_age"]["next_action"] = counts["by_kind_and_age"]["decision"]
    counts["oldest"] = {"id": "MSG-20261215-1100-2", "since": "2026-12-15T11:00:00Z"}
    counts["waiting"] = [{"id": "C-0004", "since": "2026-12-05T12:00:00Z"}]
    counts["owner_line"] = "untrusted raw text"
    parsed = owner_orders_router._parse_cli_payload(json.dumps(raw), _repos(), None)
    assert parsed is not None
    line = parsed[1]["owner_line"]
    assert parsed[1]["by_kind"]["next_action"] == 1
    assert "untrusted" not in line and "MSG-20261215-1100-2" in line and "C-0004" in line and "2026-12-05" in line
    counts["waiting"][0]["id"] = "private text"
    assert owner_orders_router._parse_cli_payload(json.dumps(raw), _repos(), None) is None


def test_monitor_router_validates_apart_message_and_legacy_done_counts_and_recomputes_line():
    """Defect class: Monitor router drops apart message/legacy-done counts, forwards untrusted line text, or accepts malformed message counts (#3539)."""
    raw = json.loads(_sample_cli_payload([_item("C-0010", issues=["machinery#3539"])]))
    counts = raw["counts"]
    counts["dispositions"]["not_entered_owner_messages"] = 0
    counts["dispositions"]["finished_without_later_proof"] = 828
    counts["oldest"] = {"id": "C-0010", "since": "2026-12-20T10:00:00Z"}
    counts["waiting"] = []
    counts["messages_not_looked_at"] = {
        "count": 1701,
        "oldest": {"id": "MSG-20261212-0800", "since": "2026-12-12T08:00:00Z"},
    }
    counts["owner_line"] = "forged raw line"

    parsed = owner_orders_router._parse_cli_payload(json.dumps(raw), _repos(), None)
    assert parsed is not None
    validated_counts = parsed[1]
    assert validated_counts["unproven_total"] == 1
    assert validated_counts["messages_not_looked_at"] == {
        "count": 1701,
        "oldest": {"id": "MSG-20261212-0800", "since": "2026-12-12T08:00:00Z"},
    }
    assert validated_counts["dispositions"]["finished_without_later_proof"] == 828
    assert validated_counts["owner_line"] == (
        "1 open order · oldest C-0010 since 2026-12-20 · waiting for your answer none "
        "· messages not looked at for orders: 1701, oldest 2026-12-12 "
        "· finished without the later proof: 828"
    )
    assert "forged" not in validated_counts["owner_line"]

    # Non-zero message count with missing oldest is rejected fail-closed.
    counts["messages_not_looked_at"] = {"count": 3, "oldest": None}
    assert owner_orders_router._parse_cli_payload(json.dumps(raw), _repos(), None) is None


def test_home_page_shows_three_owner_order_numbers_with_list_or_command_for_each() -> None:
    """Defect class: home page hides one of the three order/message/legacy counts, omits its list/command, or drops apart counts at zero open orders (#3539 AC-04)."""
    index_html_path = machinery_path("api/dashboards/index.html")
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const html = fs.readFileSync(process.argv[1], 'utf8');
const start = html.indexOf('function renderBriefOwnerOrders(');
const end = html.indexOf('function renderBriefBlocked(');
if (start < 0 || end < 0) throw new Error('renderBriefOwnerOrders not found');
const ctx = {
  briefSectionState: (sec) => ({state: sec?.state || 'unknown', ageS: sec?.age_s ?? null, boundS: sec?.bound_s ?? 90, reason: sec?.reason || null}),
  escapeHtml: (s) => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  plainReason: (r) => r ? String(r).replaceAll('_', ' ') : '',
  safeHref: (u) => (typeof u === 'string' && u.startsWith('https://')) ? u : null,
  sectionMetaFooter: (_sec, _st, more = '') => `<div class="foot">${more}</div>`,
};
vm.runInNewContext(html.slice(start, end), ctx);

// 1. Populated section shows open orders first and primary, then messages not looked at, then finished without the later proof.
const populated = ctx.renderBriefOwnerOrders({
  state: 'fresh', age_s: 10, bound_s: 90, total_unproven: 14, groups_total: 11, overflow: 8,
  counts: {
    messages_not_looked_at: {count: 382, oldest: {id: 'MSG-20261212-0800', since: '2026-12-12T08:00:00Z'}},
    dispositions: {red_standing_steps: 1, finished_without_later_proof: 240, not_entered_owner_messages: 0},
    owner_line: '14 open orders · oldest C-0108 since 2026-12-10',
  },
  items: [{
    id: 'C-0108', category: 'order', owner: 'lead', age_days: 5, overdue: false,
    summary: 'Synthetic order', issues: {public: [], private_count: 0}, issue_state: 'missing', missing: 'proof', joined_ids: [],
  }],
});
const iOpen = populated.indexOf('orders-stat-primary');
const iMsgs = populated.indexOf('Messages not looked at');
const iLegacy = populated.indexOf('Finished without the later proof');
if (!(iOpen >= 0 && iMsgs > iOpen && iLegacy > iMsgs)) {
  throw new Error('three-number ordering wrong: ' + populated);
}
for (const expected of [
  '>14<', '>382<', '>240<',
  'href="#brief-owner-orders-list"', 'id="brief-owner-orders-list"',
  'lu-driver-state owner-orders list --all --json',
  'lu-driver-state owner-orders messages --json',
  'lu-driver-state owner-orders list --legacy-done --json',
  'oldest 2026-12-12',
]) {
  if (!populated.includes(expected)) throw new Error('missing ' + expected + ' in: ' + populated);
}

// 2. Zero open orders still shows apart message and legacy counts (nothing hidden).
const zeroOpen = ctx.renderBriefOwnerOrders({
  state: 'fresh', age_s: 10, bound_s: 90, total_unproven: 0, groups_total: 0, overflow: 0,
  counts: {
    messages_not_looked_at: {count: 7, oldest: {id: 'MSG-20261220-0900', since: '2026-12-20T09:00:00Z'}},
    dispositions: {finished_without_later_proof: 19},
    owner_line: '0 open orders',
  },
  items: [],
});
for (const expected of ['>0<', '>7<', '>19<', 'lu-driver-state owner-orders messages --json', 'lu-driver-state owner-orders list --legacy-done --json']) {
  if (!zeroOpen.includes(expected)) throw new Error('zero-open missing ' + expected + ' in: ' + zeroOpen);
}

// 3. Missing apart counts render em-dash instead of faking zero.
const minimal = ctx.renderBriefOwnerOrders({state: 'fresh', age_s: 10, bound_s: 90, total_unproven: 2, items: []});
if ((minimal.match(/>—</g) || []).length !== 2) {
  throw new Error('expected two em-dash placeholders when apart counts absent: ' + minimal);
}
console.log('OK');
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(index_html_path)],
        capture_output=True, text=True, check=False, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


@pytest.mark.parametrize("orders", [True, False], ids=["orders", "waits"])
def test_warmer_and_http_share_one_cli_read_and_retry_faults(tmp_path, monkeypatch, orders):
    """The warmer, both projections and stored readers must see the same observation."""
    from lu_machinery.api import journal_router

    ctx = fixture_context(tmp_path)
    cli = _make_cli(tmp_path)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))
    tick = [0.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: tick[0])
    warm = owner_orders_router.warm_owner_orders if orders else journal_router.warm_owner_waits
    stored = owner_orders_router.stored_owner_orders if orders else journal_router.stored_owner_waits
    url = "/api/state/owner-orders/v1" if orders else "/api/state/owner-waits/v1"
    result = _sample_cli_payload([]) if orders else json.dumps(
        {"schema": "owner_wait.v1", "as_of": "2026-12-25T10:00:00Z", "items": []}
    )
    client = TestClient(api_main.create_app(ctx, product=EMPTY), base_url="http://127.0.0.1:8765",
                        client=("127.0.0.1", 50000))
    calls = tmp_path / "starts"
    cli.write_text(f"#!/bin/sh\necho start >> '{calls}'\necho '{result}'\n")
    warm(ctx)
    tick[0] += 4
    response = client.get(url)
    assert response.json() == stored(ctx)
    assert response.json()["availability"] == "available"
    assert client.get(url + "?view=monitor").json()["availability"] == "available"
    assert calls.read_text().splitlines() == ["start"]
    assert float(response.headers["x-snapshot-age-s"]) == 4

    tick[0] += 12
    assert client.get(url).json() == stored(ctx)
    warm(ctx)
    assert len(calls.read_text().splitlines()) == 2

    key = owner_orders_router._owner_orders_key(ctx) if orders else journal_router._owner_waits_key(ctx)
    state_helpers.cache_set(key, ["invalid"])
    assert client.get(url).json()["availability"] == "available"
    assert len(calls.read_text().splitlines()) == 3

    cli.write_text(f"#!/bin/sh\necho retry >> '{calls}'\nexit 3\n")
    warm(ctx)
    assert stored(ctx)["availability"] == "db_unavailable"
    assert client.get(url).json()["availability"] == "db_unavailable"
    assert calls.read_text().splitlines()[-2:] == ["retry", "retry"]

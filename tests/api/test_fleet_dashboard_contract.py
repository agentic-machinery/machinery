"""Route-registration contract for the fleet observer routes."""

from __future__ import annotations

import json
import subprocess

from fastapi import FastAPI

from lu_machinery.api.fleet_router import router as fleet_router
from lu_machinery.api.monitor_context import production_context
from lu_machinery.api.route_contracts import contract_for_route
from lu_machinery.common.repo_root import machinery_path


def test_fleet_routes_are_registered_get_only_and_contracted() -> None:
    observer_app = FastAPI()
    observer_app.state.ctx = production_context()
    observer_app.include_router(fleet_router, prefix="/api/fleet")
    openapi = observer_app.openapi()["paths"]
    paths = {path for path in openapi if path.startswith("/api/fleet")}

    expected = {
        "/api/fleet/health",
        "/api/fleet/overview",
        "/api/fleet/operations",
        "/api/fleet/agents",
        "/api/fleet/endpoints",
        "/api/fleet/seats",
        "/api/fleet/deliveries",
        "/api/fleet/messages/{message_id}/body",
        "/api/fleet/messages/{message_id}/thread",
        "/api/fleet/requests",
        "/api/fleet/authority/jobs",
        "/api/fleet/migrations",
        "/api/fleet/acp/conversations",
        "/api/fleet/acp/conversations/{conversation_id}",
        "/api/fleet/activity",
    }
    assert paths == expected
    assert all(set(openapi[path]) == {"get"} for path in paths)
    operations_contract = contract_for_route("/api/fleet/operations", "http")
    assert operations_contract is not None
    assert operations_contract.pattern == "/api/fleet/operations"


def _render_worker_panel(*hosts: dict, snapshot_state: str = "fresh") -> str:
    return subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const render = new Function("Machinery", script.split("const OUTCOME_CLASS")[0] + "return renderWorkers;");
const {hosts, snapshotState} = JSON.parse(fs.readFileSync(0, "utf8"));
process.stdout.write(render(machinery)({hosts}, null, snapshotState));
"""],
        cwd=machinery_path("api/dashboards"),
        input=json.dumps({"hosts": hosts, "snapshotState": snapshot_state}),
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout


def test_live_worker_shown_without_its_server() -> None:
    html = _render_worker_panel(
        {"host_id": "host-secondary", "freshness": "fresh", "workers_status": "reported", "workers": [{
            "id": "review-task", "agent": "codex", "kind": "delegate", "source": "project_state",
            "state": "live", "age_s": 12,
        }]},
        {"host_id": "host-primary", "freshness": "unknown", "worker_freshness": "fresh", "workers_status": "reported", "workers": [
            {"id": "turn-task", "agent": "codex", "source": "delegate", "state": "live", "run_id": "abc123de"},
            {"id": "turn-abc123de", "task_id": "turn-task", "agent": "codex", "source": "driver",
             "harness": "dispatch-turn", "state": "live", "run_id": "abc123de", "represented_by_dispatch": True},
            {"id": "starting-turn", "agent": "codex", "source": "delegate", "state": "starting", "run_id": "123abcde"},
            {"id": "turn-123abcde", "task_id": "starting-turn", "agent": "codex", "source": "driver",
             "harness": "dispatch-turn", "state": "live", "run_id": "123abcde", "represented_by_dispatch": True},
        ]},
    )
    assert '<td>review-task</td><td data-label="Agent">codex</td><td data-label="Server">host-secondary</td>' in html
    assert '<td>host-secondary</td><td data-label="Live agents" class="num">1</td>' in html
    assert '<td>host-primary</td><td data-label="Live agents" class="num">1</td>' in html
    assert html.count('<td>turn-task</td>') == 1
    assert html.count('<td>starting-turn</td>') == 1


def test_observer_fresh_reporter_and_missing_report_render_distinct_counts() -> None:
    """Defect class: hiding the cause of unknown worker freshness makes a reporting fault look routine."""
    observer = {"host_id": "observer", "freshness": "unknown", "workers_status": "reported",
                "reason": "observer_only", "workers": []}
    reported_empty = {"host_id": "host-a", "freshness": "fresh", "workers_status": "reported", "workers": []}
    unreported = {"host_id": "host-b", "freshness": "unknown", "workers_status": "unreported",
                  "reason": "worker_report_missing", "workers": []}
    html = _render_worker_panel(observer, reported_empty, unreported)
    assert '<td>observer</td><td data-label="Live agents" class="num">—</td><td data-label="Freshness">Observer only</td>' in html
    assert '<td>host-a</td><td data-label="Live agents" class="num">0</td><td data-label="Freshness">Fresh</td>' in html
    assert '<td>host-b</td><td data-label="Live agents" class="num">Unknown</td><td data-label="Freshness" class="warn">Worker report missing (Infra)</td>' in html
    stale = _render_worker_panel(reported_empty, snapshot_state="stale")
    assert '<td>host-a</td><td data-label="Live agents" class="num">Unknown</td><td data-label="Freshness">Stale</td>' in stale


def test_active_observer_preserves_live_count_and_snapshot_freshness() -> None:
    """Defect class: the observer-only label hides a measured live count or stale snapshot."""
    hosts = [
        {"host_id": host, "worker_freshness": "fresh", "workers_status": "reported", "reason": "observer_only",
         "workers": [{"id": f"{host}-seat", "agent": "codex", "kind": "observer", "state": "live"}]}
        for host in ("cloud-observer", "mac-operator")
    ]
    for snapshot, count, label in (("fresh", "1", "Fresh"), ("stale", "Unknown", "Stale"),
                                   ("unknown", "Unknown", "Worker freshness unavailable")):
        html = _render_worker_panel(*hosts, snapshot_state=snapshot)
        for host in hosts:
            assert (f'<td>{host["host_id"]}</td><td data-label="Live agents" class="num">{count}</td>'
                    f'<td data-label="Freshness">{label}</td>') in html

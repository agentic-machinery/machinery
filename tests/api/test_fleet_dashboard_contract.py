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
    assert (
        '<td>review-task</td><td data-label="Doing">delegate · live</td><td data-label="Project">—</td>'
        '<td data-label="Agent">codex</td><td data-label="Model">—</td>'
        '<td data-label="Account">—</td><td data-label="Running" class="num">&lt; 1 min</td>'
        '<td data-label="Server">host-secondary</td><td data-label="PR" class="muted">—</td>'
    ) in html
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
    assert "Missing worker report on host-b — Infrastructure role to check reporter. Excluded from active totals (never counted as zero)." in html
    stale = _render_worker_panel(reported_empty, snapshot_state="stale")
    assert '<td>host-a</td><td data-label="Live agents" class="num">Unknown</td><td data-label="Freshness" class="bad">Stale</td>' in stale


def test_active_observer_preserves_live_count_and_snapshot_freshness() -> None:
    """Defect class: the observer-only label hides a measured live count or stale snapshot."""
    hosts = [
        {"host_id": host, "worker_freshness": "fresh", "workers_status": "reported", "reason": "observer_only",
         "workers": [{"id": f"{host}-seat", "agent": "codex", "kind": "observer", "state": "live"}]}
        for host in ("cloud-observer", "mac-operator")
    ]
    for snapshot, count, tone, label in (
        ("fresh", "1", "", "Fresh"),
        ("stale", "Unknown", ' class="bad"', "Stale"),
        ("unknown", "Unknown", ' class="warn"', "Worker freshness unavailable"),
    ):
        html = _render_worker_panel(*hosts, snapshot_state=snapshot)
        for host in hosts:
            assert (
                f'<td>{host["host_id"]}</td><td data-label="Live agents" class="num">{count}</td>'
                f'<td data-label="Freshness"{tone}>{label}</td>'
            ) in html


def test_fleet_leads_with_workers_folds_quiet_sections_and_excludes_missing_reporters() -> None:
    """Defect class: Fleet buries active workers below empty tables or counts a missing reporter as zero."""
    html_text = (machinery_path("api/dashboards/fleet.html")).read_text(encoding="utf-8")
    order = [html_text.index(f'id="{sid}"') for sid in ("fleet", "finished", "decisions", "comms", "seats")]
    assert order == sorted(order), "Fleet must open with workers, then finished, then decisions/comms/seats"

    out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderWorkers, renderDecisions, renderComms, renderChips, setLatest: v => { latestWorkerInputs = v; }};")(machinery);
const fleet = {
  hosts: [
    {host_id: "host-a", worker_freshness: "fresh", workers_status: "reported", workers: [
      {id: "task-review-42-r1", agent: "codex", source: "delegate", state: "live", age_s: 90},
    ]},
    {host_id: "host-b", freshness: "unknown", workers_status: "unreported", reason: "worker_report_missing", workers: []},
  ],
};
const active = {tasks: [{
  task_id: "task-review-42-r1", agent: "codex", status: "running", research_role: "reviewer",
  project: "Learn Ukrainian", observed_model: "gpt-6.2-sol", account_pool: "codex-b",
  commits_ahead: 2, push_state: "pushed",
}]};
const workersHtml = api.renderWorkers(fleet, active, "fresh");
const decisionsEmpty = api.renderDecisions({needs_attention: {total: 0, tasks: []}});
const decisionsUnknown = api.renderDecisions({needs_attention: {total: null}});
const commsHealthy = api.renderComms({
  source: "authority", store: {reachable: true}, deliveries: {queued: 0}, jobs: {queued: 0},
  failure_windows: {
    "24h": {dead_letters: {total: 0}, failed_deliveries: {total: 0}, failed_jobs: {total: 0}},
    "7d": {dead_letters: {total: 0}, failed_deliveries: {total: 0}, failed_jobs: {total: 0}},
  },
  failure_lifetime: {dead_letters: 0, failed_deliveries: 0, failed_jobs: 0},
});
api.setLatest({fleet, active, reading: {ageHeader: "10", boundHeader: "60", state: "fresh", receivedAt: Date.now()}, state: "fresh"});
const chips = api.renderChips({workers: fleet});
process.stdout.write(JSON.stringify({workersHtml, decisionsEmpty, decisionsUnknown, commsHealthy, chips}));
"""],
        cwd=machinery_path("api/dashboards"),
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    data = json.loads(out)
    assert "Reviewing PR #42, round 1 · 2 commits ahead · pushed" in data["workersHtml"]
    assert '<td data-label="Project">Learn Ukrainian</td>' in data["workersHtml"]
    assert "1 agent working now across 1 reporting server." in data["workersHtml"]
    assert "Missing worker report on host-b — Infrastructure role to check reporter" in data["workersHtml"]
    assert "<details>" in data["decisionsEmpty"]
    assert "unavailable" in data["decisionsUnknown"].lower()
    assert "<details>" in data["commsHealthy"]
    assert "1+" in data["chips"] and "1 server missing" in data["chips"]


def test_comms_unresolved_first_separates_jobs_windows_cleanup_and_unregistered_senders() -> None:
    """Defect class: Comms merges delivery/job failures, double-counts 24h in 7d, repeats 'other', or drops event_set_changed."""
    html_text = (machinery_path("api/dashboards/comms.html")).read_text(encoding="utf-8")
    assert html_text.index('id="broken"') < html_text.index('id="waiting"') < html_text.index('id="deliveries"')

    out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("comms.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderUnresolved, renderDeliveries, setSeats: s => { knownSeatSet = new Set(s); }};")(machinery);
api.setSeats(["cto"]);
const metrics = {
  store: {reachable: true},
  failure_windows: {
    "24h": {dead_letters: {total: 1}, failed_deliveries: {total: 1}, failed_jobs: {total: 2}},
    "7d": {dead_letters: {total: 4}, failed_deliveries: {total: 3}, failed_jobs: {total: 5}},
  },
  coverage: {complete: true},
};
const dl = {
  availability: "available", total: 4, limit: 25, offset: 0, next_offset: null,
  event_set_version: "dead_letters:v1:abc", observed_at: "2026-12-15T12:00:00Z",
  coverage: {complete: true},
  excluded_cleanup: {total: 3, by_reason: {recipient_settled: 2, expired_by_cleanup: 1}},
  dead_letters: [
    {subject_kind: "delivery", message_id: "msg_1", recipient: "supervisor:monitor", seat: "other", cause: "attempts_exhausted", dead_lettered_at: "2026-12-15T11:50:00Z"},
    {subject_kind: "job", job_id: "job_1", job_kind: "formal_review", recipient: "other", seat: "other", cause: "job_expired", dead_lettered_at: "2026-12-15T11:40:00Z"},
  ],
};
const unresolvedHtml = api.renderUnresolved(metrics, dl);
const driftHtml = api.renderUnresolved(metrics, {availability: "available", coverage: {complete: false, reason: "event_set_changed"}});
const zeroHtml = api.renderUnresolved(metrics, {availability: "available", total: 0, limit: 25, offset: 0, dead_letters: [], excluded_cleanup: {total: 0, by_reason: {recipient_settled: 0, expired_by_cleanup: 0}}});
const missingHtml = api.renderUnresolved({db_missing: true}, dl);
const deliveriesHtml = api.renderDeliveries({
  availability: "available", driver_roster: "available", external_roster: "available",
  filters: {seat: null, state: null, since: "7d"}, total: 3, limit: 25, offset: 0, next_offset: null,
  deliveries: [
    {message_id: "m1", sender: "other", recipient: "cto", kind: "report", state: "acknowledged", attempt_count: 1, created_at: "2026-12-15T11:00:00Z", completed_at: "2026-12-15T11:01:00Z", waited_s: 5},
    {message_id: "m2", sender: "other", recipient: "supervisor:monitor", kind: "question", state: "queued", attempt_count: 0, created_at: "2026-12-15T11:02:00Z", completed_at: null, waited_s: 12},
    {message_id: "m3", sender: "turn-cto-mon1", recipient: "cto", kind: "note", state: "acknowledged", attempt_count: 1, created_at: "2026-12-15T11:03:00Z", completed_at: "2026-12-15T11:04:00Z", waited_s: 1},
  ],
});
process.stdout.write(JSON.stringify({unresolvedHtml, driftHtml, zeroHtml, missingHtml, deliveriesHtml}));
"""],
        cwd=machinery_path("api/dashboards"),
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    data = json.loads(out)
    # Unresolved panel: separate deliveries vs jobs, non-double-counted 24h + earlier in 7d, cleanup apart, safe names.
    assert "1 in 24 h · 3 earlier in 7 d (4 total in 7 d)" in data["unresolvedHtml"]
    assert "1 in 24 h · 2 earlier in 7 d (3 total in 7 d)" in data["unresolvedHtml"]
    assert "2 in 24 h · 3 earlier in 7 d (5 total in 7 d)" in data["unresolvedHtml"]
    assert "monitor supervisor" in data["unresolvedHtml"]
    assert "Review job" in data["unresolvedHtml"]
    assert "Infra / Fleet Comms (check job worker)" in data["unresolvedHtml"]
    assert "3 excluded cleanup in 7d" in data["unresolvedHtml"]
    assert "Reload page 1" in data["driftHtml"]
    assert "No unresolved dead-lettered deliveries or jobs" in data["zeroHtml"]
    assert "unavailable" in data["missingHtml"].lower()
    # Delivery list: unregistered sender stated ONCE, never "other" on every line, safe task & stream labels, known kinds.
    assert "Unregistered sender on 2 deliveries below." in data["deliveriesHtml"]
    assert "other →" not in data["deliveriesHtml"]
    assert "Task turn-cto-mon1 → cto" in data["deliveriesHtml"]
    assert "→ monitor supervisor" in data["deliveriesHtml"]
    assert "Other message" not in data["deliveriesHtml"]

"""Route-registration contract for the fleet observer routes."""

from __future__ import annotations

import json
import subprocess
from html.parser import HTMLParser

from fastapi import FastAPI

from lu_machinery.api.fleet_router import router as fleet_router
from lu_machinery.api.monitor_context import production_context
from lu_machinery.common.repo_root import machinery_path


def test_fleet_routes_are_registered_get_only() -> None:
    observer_app = FastAPI()
    observer_app.state.ctx = production_context()
    observer_app.include_router(fleet_router, prefix="/api/fleet")
    openapi = observer_app.openapi()["paths"]
    paths = {path for path in openapi if path.startswith("/api/fleet")}

    expected = {
        "/api/fleet/health",
        "/api/fleet/seats",
        "/api/fleet/deliveries",
        "/api/fleet/messages/{message_id}/body",
        "/api/fleet/messages/{message_id}/thread",
        "/api/fleet/acp/conversations",
    }
    assert paths == expected
    assert all(set(openapi[path]) == {"get"} for path in paths)


def _render_worker_panel(*hosts: dict, snapshot_state: str = "fresh") -> str:
    return subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const render = new Function("Machinery", script.split("function renderRecent")[0] + "return renderWorkers;");
const {hosts, snapshotState} = JSON.parse(fs.readFileSync(0, "utf8"));
process.stdout.write(render(machinery)({hosts}, null, snapshotState));
"""],
        cwd=machinery_path("api/dashboards"),
        input=json.dumps({"hosts": hosts, "snapshotState": snapshot_state}),
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout


def _render_outside(payload: dict, *, own: bool = False) -> str:
    return subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const render = new Function("Machinery", script.split("const runner = ")[0] + "return {renderOutside, renderOwnComputers};");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const {renderOutside, renderOwnComputers} = render(machinery);
process.stdout.write(input.own ? renderOwnComputers(input.payload, null, Date.now()) : renderOutside(input.payload));
"""],
        cwd=machinery_path("api/dashboards"), input=json.dumps({"payload": payload, "own": own}),
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout


def test_cloud_sessions_show_state_and_result() -> None:
    """Defect class: a missing session list reads as no sessions, or a run without a result reads as passed,
    or the page hides that it cannot see cloud sessions started by hand (#3388)."""
    row = {"repository": "owner/repo", "commit": "a" * 9, "shard": 1, "shards": 8, "started_at": "2026-12-23T10:00:00Z",
           "state": "finished", "result": "failed", "counts": {"passed": 5, "failed": 1}}
    lost, running = {**row, "state": "unknown", "result": "no result", "counts": {}}, {**row, "state": "running", "result": None, "counts": {}}
    html = _render_outside({"cloud_sessions": {"availability": "available", "sessions": [row, lost, running], "unreadable": 1}})
    assert "owner/repo · aaaaaaaaa · part 1/8" in html and "failed · 5 passed, 1 failed" in html
    assert '<td data-label="Result" class="warn">no result</td>' in html and "cannot be read: 1." in html
    assert '<td data-label="State" class="ok">running</td>' in html and 'class="warn">unknown</td>' in html
    assert "unavailable" in _render_outside({"cloud_sessions": {"availability": "unavailable", "sessions": []}})
    assert "unavailable" in _render_outside({})
    page = machinery_path("api/dashboards/fleet.html").read_text(encoding="utf-8")
    outside = page.split('id="outside"')[1].split("</section>")[0]
    assert "Sessions that a person starts by hand in the cloud do not report here" in outside


def _cells(html: str) -> dict[str, list[tuple[str, str]]]:
    """The text and tone of each cell of a rendered table, by the text of the row's first cell."""
    rows: list[list[tuple[str, str]]] = []

    class Reader(HTMLParser):
        cell = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "tr":
                rows.append([])
            elif tag == "td":
                self.cell = True
                rows[-1].append(("", dict(attrs).get("class") or ""))

        def handle_endtag(self, tag: str) -> None:
            self.cell = self.cell and tag != "td"

        def handle_data(self, data: str) -> None:
            if self.cell:
                rows[-1][-1] = (rows[-1][-1][0] + data, rows[-1][-1][1])

    Reader().feed(html)
    return {row[0][0]: row[1:] for row in rows if row}


def test_external_coordinators_show_contact_silence_and_waiting_messages() -> None:
    """Defect class: a silent coordinator looks connected, or one whose silence is unknown is called silent."""
    def row(seat: str, at: str | None, source: str | None, silent: bool | None, queued: int | None = 0) -> dict:
        return {"seat": seat, "kind": "external", "queued": queued, "last_activity_at": at, "last_activity_source": source, "silent": silent}

    payload = {
        "driver_roster": "available", "external_roster": "available", "external_silence_hours": 24,
        "seats": [row("heard", "2026-12-23T10:00:00Z", "contact", False, 2), row("silent", "2026-12-01T10:00:00Z", "ack", True),
                  row("never", None, None, True), row("unread", None, None, None, None), {"seat": "own", "kind": "driver"}]}
    html = _render_outside(payload)
    cells = _cells(html)
    assert {name: state[1] for name, (state, *_) in cells.items()} == {"heard": "ok", "silent": "bad", "never": "bad", "unread": "warn"}
    assert cells["heard"][2][0] == "2" and "warn" in cells["unread"][2][1]
    assert "acknowledged" in cells["silent"][1][0] and "acknowledged" not in cells["heard"][1][0]
    assert "unavailable" in html  # the cloud half; it does not hide this one
    cloud = {"availability": "available", "unreadable": 0, "sessions": [{
        "repository": "owner/repo", "commit": "a" * 9, "shard": 1, "shards": 1, "started_at": "2026-12-23T10:00:00Z",
        "state": "running", "result": None, "counts": {}}]}
    html = _render_outside({**payload, "external_roster": "unavailable", "cloud_sessions": cloud})
    assert "unavailable" in html and len(_cells(html)) == 1


def test_own_computers_render_silence_and_escape_report_labels() -> None:
    """Defect class: a stale session looks open, or an external label becomes executable markup."""
    project = '<img src=x onerror="alert(1)">'
    row = {"tool": "codex", "model": "gpt-6.2-sol", "account": "b", "project": project,
           "received": "2026-12-24T11:00:00Z", "start": "2026-12-24T10:59:00Z", "state": "no_news"}
    html = _render_outside({"computers": [
        {"computer": "own-mac", "availability": "partial", "sessions": [row], "usage": []},
        {"computer": "own-windows", "availability": "missing", "sessions": [], "usage": []},
    ]}, own=True)
    assert "<img" not in html
    assert "&lt;img" in html
    assert _cells(html)[project][3][0] == "No news since 2026-12-24 11:00Z"
    assert "No report file yet" in html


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


def test_fresh_reporter_and_missing_report_render_distinct_counts() -> None:
    """Defect class: hiding the cause of unknown worker freshness makes a reporting fault look routine."""
    reported_empty = {"host_id": "host-a", "freshness": "fresh", "workers_status": "reported", "workers": []}
    unreported = {"host_id": "host-b", "freshness": "unknown", "workers_status": "unreported",
                  "reason": "worker_report_missing", "workers": []}
    html = _render_worker_panel(reported_empty, unreported)
    assert '<td>host-a</td><td data-label="Live agents" class="num">0</td><td data-label="Freshness">Fresh</td>' in html
    assert '<td>host-b</td><td data-label="Live agents" class="num">Unknown</td><td data-label="Freshness" class="warn">Worker report missing (Infra)</td>' in html
    assert "Missing worker report on host-b — Infrastructure role to check reporter. Excluded from active totals (never counted as zero)." in html
    stale = _render_worker_panel(reported_empty, snapshot_state="stale")
    assert '<td>host-a</td><td data-label="Live agents" class="num">Unknown</td><td data-label="Freshness" class="bad">Stale</td>' in stale


def test_snapshot_freshness_decides_the_shown_live_count() -> None:
    """Defect class: a stale or unknown snapshot shows its old live count as current."""
    hosts = [
        {"host_id": host, "worker_freshness": "fresh", "workers_status": "reported",
         "workers": [{"id": f"{host}-seat", "agent": "codex", "kind": "job", "state": "live"}]}
        for host in ("host-a", "host-b")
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
    order = [html_text.index(f'id="{sid}"') for sid in ("owners", "fleet", "finished", "decisions", "comms", "seats")]
    assert order == sorted(order), "Fleet must open with owners, then workers, finished, decisions/comms/seats"

    out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderWorkers, renderRecent, renderDecisions, renderComms, renderChips, setLatest: v => { latestWorkerInputs = v; }};")(machinery);
const fleet = {
  hosts: [
    {host_id: "host-a", worker_freshness: "fresh", workers_status: "reported", workers: [
      {id: "task-review-42-r1", agent: "codex", source: "delegate", state: "live", age_s: 90},
      {id: "job-seat", agent: "codex", kind: "job", source: "job", state: "live", age_s: 30},
    ]},
    {host_id: "host-b", freshness: "unknown", workers_status: "unreported", reason: "worker_report_missing", workers: []},
  ],
};
const active = {tasks: [{
  task_id: "task-review-42-r1", agent: "codex", status: "running", research_role: "reviewer",
  project: "Learn Ukrainian", observed_model: "gpt-6.2-sol", account_pool: "codex-b",
  commits_ahead: 2, push_state: "pushed",
}], queued: [
  {task_id: "task-waiting", agent: "codex", model: "gpt-6.2-sol", priority: "review", position: 1, age_s: 300,
   limits: ["load", "write_workers"], waiter_alive: true},
  {task_id: "task-lost", agent: "codex", model: null, priority: "ordinary", position: 2, age_s: 9, limits: ["load"], waiter_alive: false},
]};
const workersHtml = api.renderWorkers(fleet, active, "fresh");
const missingOnlyHtml = api.renderWorkers({hosts: [{host_id: "host-b", freshness: "unknown", workers_status: "unreported", reason: "worker_report_missing", workers: []}]}, null, "fresh");
const hiddenRecentHtml = api.renderRecent({ended: {state: "fresh", age_s: 1, bound_s: 90, window_hours: 12, total: 1, failed: 0,
  items: [{task_id: "t-hidden", private: true, title: "hidden-secret-repo", result: "finished", project: null, agent: "codex"}]}});
require("node:assert/strict").match(hiddenRecentHtml, /Private work/);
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
api.setLatest({fleet, active, reading: {ageHeader: "10", boundHeader: "90", state: "fresh", receivedAt: Date.now()}, state: "fresh"});
const chips = api.renderChips({workers: fleet});
process.stdout.write(JSON.stringify({workersHtml, missingOnlyHtml, hiddenRecentHtml, decisionsEmpty, decisionsUnknown, commsHealthy, chips}));
"""],
        cwd=machinery_path("api/dashboards"),
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    data = json.loads(out)
    assert "Reviewing PR #42, round 1 · 2 commits ahead · pushed" in data["workersHtml"]
    assert '<td data-label="Project">Learn Ukrainian</td>' in data["workersHtml"]
    # Defect class (#2996): starts waiting for capacity are invisible, or a dead one looks as if it still waits.
    assert "Waiting for capacity" in data["workersHtml"] and "Waiting for capacity" not in data["missingOnlyHtml"]
    assert '<td data-label="Limit hit">load, write workers</td>' in data["workersHtml"]
    assert '<td data-label="Waiting" class="num">5m</td>' in data["workersHtml"]
    assert '<td data-label="Limit hit" class="bad">Waiting process gone</td>' in data["workersHtml"]
    # F6: a job counts as "other", never as "driver".
    assert "2 agents working now (1 dispatched, 1 other) across 1 reporting server." in data["workersHtml"]
    assert "Missing worker report on host-b — Infrastructure role to check reporter" in data["workersHtml"]
    # F4: missing-only host never claims "No agents working right now."
    assert "No agents working right now" not in data["missingOnlyHtml"]
    assert "Working agent count is unknown" in data["missingOnlyHtml"]
    # F1: hidden project (project: null) never falls back to task.repo.
    assert "hidden-secret-repo" not in data["hiddenRecentHtml"]
    assert "<details>" in data["decisionsEmpty"]
    assert "unavailable" in data["decisionsUnknown"].lower()
    assert "<details>" in data["commsHealthy"]
    assert "2+" in data["chips"] and "1 server missing" in data["chips"]


def test_comms_unresolved_first_separates_jobs_windows_cleanup_and_unregistered_senders() -> None:
    """Defect class (F2/F3/F5): Comms merges delivery/job failures, double-counts 24h in 7d, repeats 'other', or drops in-flight window switch / drift reload."""
    html_text = (machinery_path("api/dashboards/comms.html")).read_text(encoding="utf-8")
    assert html_text.index('id="broken"') < html_text.index('id="waiting"') < html_text.index('id="deliveries"')

    out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("comms.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderUnresolved, renderDeliveries, renderChips, setSeats: s => { knownSeatSet = new Set(s); }, setUnresolved: (d, j) => { latestUnresolvedDeliveries = d; latestUnresolvedJobs = j; }};")(machinery);
api.setSeats(["cto"]);
const metrics = {
  store: {reachable: true},
  failure_windows: {
    "24h": {dead_letters: {total: 3}, failed_deliveries: {total: 1}, failed_jobs: {total: 2}},
    "7d": {dead_letters: {total: 9}, failed_deliveries: {total: 3}, failed_jobs: {total: 5}},
  },
  coverage: {complete: true},
};
const dlDeliveries = {
  availability: "available", total: 4, limit: 25, offset: 0, next_offset: null,
  event_set_version: "dead_letters:v1:abc", observed_at: "2026-12-15T12:00:00Z",
  filters: {since: "7d", subject_kind: "delivery"},
  coverage: {complete: true},
  excluded_cleanup: {total: 3, by_reason: {recipient_settled: 2, expired_by_cleanup: 1}},
  dead_letters: [
    {subject_kind: "delivery", message_id: "msg_1", recipient: "supervisor:monitor", seat: "other", cause: "attempts_exhausted", dead_lettered_at: "2026-12-15T11:50:00Z"},
  ],
};
const dlJobs = {
  availability: "available", total: 2, limit: 25, offset: 0, next_offset: null,
  filters: {since: "7d", subject_kind: "job"},
  coverage: {complete: true},
  excluded_cleanup: {total: 0, by_reason: {recipient_settled: 0, expired_by_cleanup: 0}},
  dead_letters: [
    {subject_kind: "job", job_id: "job_1", job_kind: "formal_review", recipient: "other", seat: "other", cause: "job_expired", dead_lettered_at: "2026-12-15T11:40:00Z"},
  ],
};
const unresolvedHtml = api.renderUnresolved(metrics, dlDeliveries, dlJobs);
api.setUnresolved(dlDeliveries, dlJobs);
const chipsHtml = api.renderChips({broken: metrics});
const driftHtml = api.renderUnresolved(metrics, {availability: "available", coverage: {complete: false, reason: "event_set_changed"}}, dlJobs);
const zeroHtml = api.renderUnresolved(metrics, {availability: "available", total: 0, limit: 25, offset: 0, filters: {since: "7d"}, dead_letters: [], excluded_cleanup: {total: 0, by_reason: {recipient_settled: 0, expired_by_cleanup: 0}}}, {availability: "available", total: 0, limit: 25, offset: 0, filters: {since: "7d"}, dead_letters: []});
const missingHtml = api.renderUnresolved({db_missing: true}, dlDeliveries, dlJobs);
const deliveriesHtml = api.renderDeliveries({
  availability: "available", driver_roster: "available", external_roster: "available",
  filters: {seat: null, state: null, since: "7d"}, total: 3, limit: 25, offset: 0, next_offset: null,
  deliveries: [
    {message_id: "m1", sender: "other", recipient: "cto", kind: "report", state: "acknowledged", attempt_count: 1, created_at: "2026-12-15T11:00:00Z", completed_at: "2026-12-15T11:01:00Z", waited_s: 5},
    {message_id: "m2", sender: "other", recipient: "supervisor:monitor", kind: "question", state: "queued", attempt_count: 0, created_at: "2026-12-15T11:02:00Z", completed_at: null, waited_s: 12},
    {message_id: "m3", sender: "turn-cto-mon1", recipient: "cto", kind: "note", state: "acknowledged", attempt_count: 1, created_at: "2026-12-15T11:03:00Z", completed_at: "2026-12-15T11:04:00Z", waited_s: 1},
  ],
});
process.stdout.write(JSON.stringify({unresolvedHtml, chipsHtml, driftHtml, zeroHtml, missingHtml, deliveriesHtml}));
"""],
        cwd=machinery_path("api/dashboards"),
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    data = json.loads(out)
    # F3: Deliveries (4) and jobs (2) stay strictly separate — never combined as 6 or 9.
    assert "Unresolved deliveries (7d):</b> 4" in data["unresolvedHtml"]
    assert "Unresolved jobs (7d, separate):</b> 2" in data["unresolvedHtml"]
    assert "unresolved deliveries / 7d" in data["chipsHtml"] and ">4<" in data["chipsHtml"]
    assert "unresolved jobs / 7d" in data["chipsHtml"] and ">2<" in data["chipsHtml"]
    assert "1 in 24 h · 2 earlier in 7 d (3 total in 7 d)" in data["unresolvedHtml"]
    assert "2 in 24 h · 3 earlier in 7 d (5 total in 7 d)" in data["unresolvedHtml"]
    assert "monitor supervisor" in data["unresolvedHtml"]
    assert "Review job" in data["unresolvedHtml"]
    assert "Infra / Fleet Comms (check job worker)" in data["unresolvedHtml"]
    assert "3 excluded cleanup in 7d" in data["unresolvedHtml"]
    assert "Reload page 1" in data["driftHtml"]
    assert "No unresolved dead-lettered deliveries" in data["zeroHtml"]
    assert "unavailable" in data["missingHtml"].lower()
    # Delivery list: unregistered sender stated ONCE, never "other" on every line, safe task & stream labels, known kinds.
    assert "Unregistered sender on 2 deliveries below." in data["deliveriesHtml"]
    assert "other →" not in data["deliveriesHtml"]
    assert "Task turn-cto-mon1 → cto" in data["deliveriesHtml"]
    assert "→ monitor supervisor" in data["deliveriesHtml"]
    assert "Other message" not in data["deliveriesHtml"]

    # F2 & F5: Switching window while in flight rejects stale payload and reloads once settled; event_set_changed auto-reloads page 1.
    race_out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("comms.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nrunner.start();")[0];
const els = new Map();
const getEl = id => {
  if (!els.has(id)) els.set(id, {id, innerHTML: "", textContent: "", hidden: false, className: "", classList: {toggle() {}}, dataset: {}, querySelector: () => null, querySelectorAll: () => []});
  return els.get(id);
};
globalThis.document = {
  getElementById: getEl,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
  createElement: tag => ({tag, className: "", textContent: "", dataset: {}, appendChild() {}, setAttribute() {}}),
  _commsBound: true,
};
globalThis.window = {innerWidth: 1200, scrollY: 0, addEventListener: () => {}};
globalThis.location = {pathname: "/comms", search: "", hash: ""};
globalThis.setInterval = () => 1;
const fetched = [];
const held = [];
const respOf = body => ({ok: true, status: 200, headers: {get: () => null}, text: async () => JSON.stringify(body)});
let mode = "hold_7d";
globalThis.fetch = url => {
  const u = String(url);
  fetched.push(u);
  if (mode === "hold_7d" && u.startsWith("/api/comms/v1/")) {
    return new Promise(resolve => held.push({u, resolve}));
  }
  if (u === "/api/comms/v1/metrics") {
    return Promise.resolve(respOf({store: {reachable: true}, failure_windows: {"24h": {failed_deliveries: {total: 0}, failed_jobs: {total: 0}}, "7d": {failed_deliveries: {total: 0}, failed_jobs: {total: 0}}}}));
  }
  if (u.startsWith("/api/comms/v1/dead-letters")) {
    const params = new URLSearchParams(u.split("?")[1] || "");
    const since = params.get("since") || "7d";
    const offset = Number(params.get("offset") || "0");
    if (mode === "drift" && offset > 0) {
      return Promise.resolve(respOf({availability: "available", filters: {since}, offset, coverage: {complete: false, reason: "event_set_changed"}, dead_letters: []}));
    }
    return Promise.resolve(respOf({availability: "available", total: 1, limit: 25, offset, filters: {since}, coverage: {complete: true}, excluded_cleanup: {total: since === "7d" ? 53 : 2, by_reason: {recipient_settled: 2, expired_by_cleanup: 0}}, dead_letters: [{subject_kind: "delivery", message_id: "m1", recipient: "cto", seat: "cto", cause: "attempts_exhausted", dead_lettered_at: "2026-12-15T11:00:00Z"}]}));
  }
  return Promise.resolve(respOf({availability: "available", driver_roster: "available", external_roster: "available", seats: [], total: 0, deliveries: [], filters: {seat: null, state: null, since: "7d"}}));
};
const api = new Function("Machinery", script + "\\nreturn {runner, reloadUnresolved};")(machinery);
(async () => {
  api.runner.retryPanel("broken");
  // Switch to 24h while initial 7d fetch is in flight.
  api.reloadUnresolved({since: "24h", offset: 0});
  mode = "live";
  // Resolve the stale 7d responses.
  for (const h of held.splice(0)) {
    if (h.u === "/api/comms/v1/metrics") h.resolve(respOf({store: {reachable: true}, failure_windows: {"24h": {failed_deliveries: {total: 0}, failed_jobs: {total: 0}}, "7d": {failed_deliveries: {total: 0}, failed_jobs: {total: 0}}}}));
    else h.resolve(respOf({availability: "available", total: 5, limit: 25, offset: 0, filters: {since: "7d"}, coverage: {complete: true}, excluded_cleanup: {total: 53, by_reason: {recipient_settled: 53, expired_by_cleanup: 0}}, dead_letters: []}));
  }
  await new Promise(r => setTimeout(r, 30));
  const afterSwitchHtml = getEl("broken-content").innerHTML;
  const fetchedAfterSwitch = [...fetched];
  // Trigger page-2 drift -> must auto-reload page 1.
  mode = "drift";
  api.reloadUnresolved({offset: 25});
  await new Promise(r => setTimeout(r, 40));
  const afterDriftHtml = getEl("broken-content").innerHTML;
  process.stdout.write(JSON.stringify({afterSwitchHtml, fetchedAfterSwitch, allFetched: fetched, afterDriftHtml}));
})();
"""],
        cwd=machinery_path("api/dashboards"),
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    race = json.loads(race_out)
    assert "53 excluded cleanup in 24h" not in race["afterSwitchHtml"]
    assert "2 excluded cleanup in 24h" in race["afterSwitchHtml"]
    assert any("since=24h" in u for u in race["fetchedAfterSwitch"])
    # F5: after offset=25 returned event_set_changed, a follow-up page-1 (no offset=25) request fired automatically.
    dl_urls = [u for u in race["allFetched"] if u.startswith("/api/comms/v1/dead-letters?since=24h&subject_kind=delivery")]
    assert any("offset=25" in u for u in dl_urls)
    assert "offset=25" not in dl_urls[-1]
    assert "Showing 1–1 of 1 unresolved deliveries" in race["afterDriftHtml"]


def test_fleet_unknown_count_guard_catches_unattributed_work_beside_idle_server() -> None:
    """Defect class: Fleet reports 'No agents working right now' or '0 live agents' when one reporting
    server is idle while another reporting server has unattributed work."""
    out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderWorkers, renderChips, setLatest: v => { latestWorkerInputs = v; }};")(machinery);
const fleet = {
  hosts: [
    {host_id: "host-idle", worker_freshness: "fresh", workers_status: "reported", workers: []},
    {host_id: "host-burn", worker_freshness: "fresh", workers_status: "reported", workers: [], unattributed_burn: {codex: 1}},
  ],
};
const workersHtml = api.renderWorkers(fleet, null, "fresh");
api.setLatest({fleet, active: null, reading: {ageHeader: "5", boundHeader: "90", state: "fresh", receivedAt: Date.now()}, state: "fresh"});
const chipsHtml = api.renderChips({workers: fleet});
process.stdout.write(JSON.stringify({workersHtml, chipsHtml}));
"""],
        cwd=machinery_path("api/dashboards"), check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    data = json.loads(out)
    assert "No agents working right now" not in data["workersHtml"]
    assert "Working agent count is unknown until all reporting servers answer cleanly." in data["workersHtml"]
    assert "Live agent count unknown on host-burn" in data["workersHtml"]
    assert "Unattributed work" in data["workersHtml"]
    assert "0+" in data["chipsHtml"] and "1 server unknown" in data["chipsHtml"]


def test_comms_failed_jobs_table_states_when_truncated_at_25() -> None:
    """Defect class: Comms silently cuts its separate unresolved failed-jobs table at 25 without saying so."""
    out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("comms.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderUnresolved};")(machinery);
const metrics = {
  store: {reachable: true},
  failure_windows: {
    "24h": {dead_letters: {total: 0}, failed_deliveries: {total: 0}, failed_jobs: {total: 32}},
    "7d": {dead_letters: {total: 0}, failed_deliveries: {total: 0}, failed_jobs: {total: 32}},
  },
  coverage: {complete: true},
};
const dlDeliveries = {
  availability: "available", total: 0, limit: 25, offset: 0, filters: {since: "7d", subject_kind: "delivery"},
  coverage: {complete: true}, excluded_cleanup: {total: 0, by_reason: {recipient_settled: 0, expired_by_cleanup: 0}}, dead_letters: [],
};
const makeJob = i => ({subject_kind: "job", job_id: `job_${i}`, job_kind: "formal_review", recipient: "other", seat: "other", cause: "job_expired", dead_lettered_at: "2026-12-15T11:40:00Z"});
const truncatedHtml = api.renderUnresolved(metrics, dlDeliveries, {
  availability: "available", total: 32, limit: 25, offset: 0, filters: {since: "7d", subject_kind: "job"},
  coverage: {complete: true}, dead_letters: Array.from({length: 25}, (_, i) => makeJob(i)),
});
const completeHtml = api.renderUnresolved(metrics, dlDeliveries, {
  availability: "available", total: 2, limit: 25, offset: 0, filters: {since: "7d", subject_kind: "job"},
  coverage: {complete: true}, dead_letters: [makeJob(0), makeJob(1)],
});
process.stdout.write(JSON.stringify({truncatedHtml, completeHtml}));
"""],
        cwd=machinery_path("api/dashboards"), check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    data = json.loads(out)
    assert "Showing newest 25 of 32 unresolved dead-lettered jobs; 7 older jobs are omitted." in data["truncatedHtml"]
    assert "omitted" not in data["completeHtml"]


def test_all_dashboard_pages_share_single_topbar_contract_and_highlight_current_page() -> None:
    """Defect class: a Monitor HTML page omits the shared top bar contract, overrides header layout, or renders a divergent hardcoded nav bar."""
    import re
    from html.parser import HTMLParser

    from lu_machinery.api.route_contracts import PAGE_CONTRACTS

    class _HeaderContractParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.headers: list[dict[str, str | None]] = []
            self.in_header = False
            self.header_depth = 0
            self.in_nav = False
            self.in_style = False
            self.styles: list[str] = []
            self.nav_anchors: list[str] = []
            self.nav_text_chunks: list[str] = []
            self.header_classes: set[str] = set()
            self.header_ids: set[str] = set()
            self.has_h1 = False
            self.has_purpose = False
            self.has_refresh_button = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            attr_map = dict(attrs)
            classes = set((attr_map.get("class") or "").split())
            elem_id = attr_map.get("id")
            if tag == "style":
                self.in_style = True
            if tag == "header":
                self.headers.append(attr_map)
                self.in_header = True
                self.header_depth += 1
            if self.in_header:
                self.header_classes.update(classes)
                if elem_id:
                    self.header_ids.add(elem_id)
                if tag == "h1":
                    self.has_h1 = True
                if tag == "p" and "purpose" in classes:
                    self.has_purpose = True
                if tag == "button" and "retry" in classes:
                    self.has_refresh_button = True
                if tag == "nav" and elem_id == "machinery-nav":
                    self.in_nav = True
                elif self.in_nav and tag == "a":
                    self.nav_anchors.append(attr_map.get("href") or "")

        def handle_endtag(self, tag: str) -> None:
            if tag == "style":
                self.in_style = False
            if tag == "nav" and self.in_nav:
                self.in_nav = False
            if tag == "header" and self.in_header:
                self.header_depth -= 1
                if self.header_depth == 0:
                    self.in_header = False

        def handle_data(self, data: str) -> None:
            if self.in_style:
                self.styles.append(data)
            if self.in_nav:
                self.nav_text_chunks.append(data)

    dashboards_dir = machinery_path("api/dashboards")
    html_files = sorted(p.name for p in dashboards_dir.glob("*.html"))
    expected_files = sorted(page.file for page in PAGE_CONTRACTS)
    assert html_files == expected_files, "Every dashboard HTML file must be registered in PAGE_CONTRACTS"
    assert len(html_files) == 16

    for filename in html_files:
        text = (dashboards_dir / filename).read_text(encoding="utf-8")
        parser = _HeaderContractParser()
        parser.feed(text)
        assert len(parser.headers) == 1, f"{filename}: must have exactly one <header>"
        header_attrs = parser.headers[0]
        assert "machinery-topbar" in (header_attrs.get("class") or "").split(), f"{filename}: missing machinery-topbar class"
        assert "data-machinery-topbar" in header_attrs, f"{filename}: missing data-machinery-topbar attribute"
        if filename == "index.html":
            assert {"home-bar", "pages"} <= parser.header_classes, f"{filename}: missing home top-bar classes: {parser.header_classes}"
            assert {"machinery-sites", "theme-toggle", "last-refresh", "machinery-nav"} <= parser.header_ids, (
                f"{filename}: missing home top-bar IDs: {parser.header_ids}"
            )
        else:
            assert {"header-top", "title", "header-utils", "refresh", "header-nav", "pages", "chips"} <= parser.header_classes, (
                f"{filename}: missing shared top-bar classes: {parser.header_classes}"
            )
            assert {"machinery-sites", "theme-toggle", "last-refresh", "machinery-nav", "chips"} <= parser.header_ids, (
                f"{filename}: missing shared top-bar IDs: {parser.header_ids}"
            )
        assert parser.has_h1 and parser.has_purpose and parser.has_refresh_button, f"{filename}: incomplete shared top-bar chrome"
        assert parser.nav_anchors == [], f"{filename}: hardcoded nav links found in #machinery-nav: {parser.nav_anchors}"
        assert "".join(parser.nav_text_chunks).strip() == "__MACHINERY_NAV__", f"{filename}: #machinery-nav must contain only __MACHINERY_NAV__"
        combined_style = "\n".join(parser.styles)
        assert not re.search(r"(^|[\s,}])header(\s*[{.:])", combined_style, re.MULTILINE), (
            f"{filename}: inline <style> must not override shared header styling"
        )

    # Verify Machinery.mountTopBar renders the 10 primary menu links in order, companion links under
    # their active parent, and Talk to the CTO below across all 16 pages.
    page_urls = [page.url for page in PAGE_CONTRACTS]
    lead_urls = [
        "/machinery",
        "/pages",
        "/projects",
        "/subscriptions",
        "/fleet",
        "/model-stats",
        "/telemetry",
        "/news",
        "/journal",
        "/retros",
    ]
    companions_by_lead = {
        "/projects": ["/pull-requests"],
        "/subscriptions": ["/ai-accounts"],
        "/fleet": ["/prompts"],
        "/telemetry": ["/routing", "/comms", "/releases"],
    }
    node_out = subprocess.run(
        [
            "node", "-e",
            """
const assert = require("node:assert/strict");
const M = require("./machinery.js");
const urls = JSON.parse(process.argv[1]);
const leadUrls = JSON.parse(process.argv[2]);
const companionsByLead = JSON.parse(process.argv[3]);
assert.equal(typeof M.mountTopBar, "function");
assert.equal(typeof M.renderTopBarNav, "function");
assert.equal(typeof M.normalizeTopBarPath, "function");

const parentOf = new Map();
for (const lead of leadUrls) {
  parentOf.set(lead, lead);
  for (const child of (companionsByLead[lead] || [])) parentOf.set(child, lead);
}

for (const url of urls) {
  const nav = {
    innerHTML: "",
    querySelectorAll: () => [],
    querySelector: () => null,
  };
  const attrs = new Map();
  const classes = new Set();
  const header = {
    classList: { add: c => classes.add(c) },
    setAttribute: (k, v) => attrs.set(k, v),
  };
  const doc = {
    querySelector: sel => sel.startsWith("header") ? header : null,
    getElementById: id => id === "machinery-nav" ? nav : null,
  };
  M.mountTopBar(doc, url);
  assert.equal(attrs.get("data-topbar-mounted"), "true");
  assert.ok(classes.has("machinery-topbar"));
  const links = [...nav.innerHTML.matchAll(/<a href="([^"]+)"([^>]*)>([\\s\\S]*?)<\\/a>/g)]
    .map(m => ({href: m[1], attrs: m[2], inner: m[3]}));
  const activeParent = parentOf.get(url);
  const expectedUrls = [];
  for (const lead of leadUrls) {
    expectedUrls.push(lead);
    if (lead === activeParent && companionsByLead[lead]) {
      expectedUrls.push(...companionsByLead[lead]);
    }
  }
  expectedUrls.push("https://claude.ai/code");
  assert.deepEqual(links.map(l => l.href), expectedUrls, `wrong menu links on ${url}`);
  const current = links.filter(l => l.attrs.includes('aria-current="page"')).map(l => l.href);
  const srCurrent = links.filter(l => l.inner.includes('(current page)')).map(l => l.href);
  const inGroup = links.filter(l => l.attrs.includes('class="in-group"')).map(l => l.href);
  assert.deepEqual(current, [url], `wrong aria-current on ${url}`);
  assert.deepEqual(srCurrent, [url], `wrong screen-reader current marker on ${url}`);
  if (leadUrls.includes(url)) {
    assert.deepEqual(inGroup, [], `unexpected in-group on lead ${url}`);
  } else {
    assert.deepEqual(inGroup, [activeParent], `missing in-group parent on companion ${url}`);
  }
}

assert.equal(M.normalizeTopBarPath("/"), "/machinery");
assert.equal(M.normalizeTopBarPath("/index.html"), "/machinery");
assert.equal(M.normalizeTopBarPath("/news.html"), "/news");
process.stdout.write(JSON.stringify({count: leadUrls.length, urls: leadUrls}));
""",
            json.dumps(page_urls),
            json.dumps(lead_urls),
            json.dumps(companions_by_lead),
        ],
        cwd=dashboards_dir,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout
    summary = json.loads(node_out)
    assert summary["count"] == 10
    assert summary["urls"] == lead_urls

    # Defect class (desktop left menu, narrow wrapping menu, no phone bottom bar):
    # desktop >=960px pins #machinery-nav to the left; narrow screens wrap at top and never pin to bottom.
    css_text = (dashboards_dir / "machinery.css").read_text(encoding="utf-8")
    assert "header.machinery-topbar" not in css_text, (
        "machinery.css must not use higher-specificity header.machinery-topbar selector that overrides @media header rules"
    )
    assert re.search(
        r"@media\s*\(min-width:\s*960px\)\s*\{[\s\S]*?#machinery-nav\s*\{[^}]*position:\s*fixed[^}]*left:\s*0",
        css_text,
    ), "machinery.css must pin #machinery-nav at the left on desktop (>=960px)"
    assert not re.search(
        r"\.header-nav(?::[a-zA-Z0-9_-]+(?:\([^)]*\))?)*\s*\{[^}]*display:\s*none",
        css_text,
        re.DOTALL,
    ), "machinery.css must never set display:none on .header-nav because #machinery-nav lives inside .header-nav on 15 pages"
    # Verify across all 16 pages that no CSS rule hides any ancestor element wrapping #machinery-nav.
    for filename in html_files:
        page_html = (dashboards_dir / filename).read_text(encoding="utf-8")
        if filename != "index.html":
            assert '<div class="header-nav">' in page_html and 'id="machinery-nav"' in page_html.split('<div class="header-nav">', 1)[1].split("</div>", 1)[0], (
                f"{filename}: expected #machinery-nav inside .header-nav"
            )
    assert not re.search(
        r"#machinery-nav\s*\{[^}]*bottom:\s*0[^}]*safe-area-inset-bottom",
        css_text,
        re.DOTALL,
    ), "phone bottom tab bar must not remain in machinery.css"


def test_fleet_owners_panel_attention_unowned_resting_and_ledger() -> None:
    """Defect class (#3853): Fleet buries owners, hides silent/ended-without-successor attention rows, exposes resting areas unfolded, drops unowned areas, or injects HTML in owner/ledger text."""
    out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderOwners, renderOwnerLedger, renderChips};")(machinery);
const payload = {
  registry_available: true, reporting_policy_available: true,
  coordinators: [
    {
      id: "epic:7994", name: "A1 lessons", answers_for: "Build A1", owner_state: "works", state: "running",
      roster_state: "assigned", owner_label: "claude", coordinator: "claude", model: "claude-opus-5-6",
      since_at: "2026-12-27T08:00:00Z", until_at: "2026-12-27T18:00:00Z",
      workers: [{agent: "agy", model: "gemini-4-neon-high", job: "Review drills", state: "running"}],
      results_24h: {status: "ok", merged_prs_count: 4, merged_prs: [{name: "Yesterday", url: "https://github.com/o/r/pull/8"}]},
      results_today: {status: "ok", merged_prs_count: 3, merged_prs: [{name: "PR #9", url: "https://github.com/o/r/pull/9"}]},
      landed: "3 today", need: "Check <img src=x> gate", next: "turn-a1-lead2",
      goal: {title: "Build A1", ticket: "o/r#7994", url: "https://github.com/o/r/issues/7994"},
    },
    {
      id: "area:routing", name: "Model routing", answers_for: "Models and servers", owner_state: "waits",
      state: "running", roster_state: "assigned", owner_label: "CTO", coordinator: "claude", model: "claude-opus-5-6",
      workers: [{agent: "codex", state: "running"}], results_24h: {status: "ok", merged_prs_count: 0, merged_prs: []},
      goal: {title: "Models", ticket: "o/r#3584", url: "javascript:alert(1)"},
    },
    {
      id: "epic:5703", name: "Disk hygiene", owner_state: "silent", state: "running",
      roster_state: "assigned", owner_label: "codex", attention: true, attention_reason: "report_overdue",
      report_state: "overdue", need: "Need disk approval", since_at: "2026-12-27T11:33:00Z",
      results_today: {status: "unknown", reason: "History unavailable"},
    },
    {
      id: "epic:11254", name: "Machinery", owner_state: "ended_without_successor", state: "missing",
      roster_state: "ended", attention: true, attention_reason: "ended_without_successor",
      ended_at: "2026-12-27T09:00:00Z",
    },
    {
      id: "epic:4431", name: "History and lives", owner_state: "unowned", state: "missing",
      roster_state: "unowned", attention: false,
    },
    {
      id: "epic:2836", name: "Folk stories", owner_state: "resting", state: "missing",
      roster_state: "resting", resting: true, attention: false,
    },
  ],
};
const ownersHtml = api.renderOwners(payload);
const partialHtml = api.renderOwners({...payload, coordinators: [{
  ...payload.coordinators[0], report_state: "reported",
  last_report_at: "2026-12-27T10:20:00Z", report_partial_at: "2026-12-27T10:15:00Z",
}]});
const unavailHtml = api.renderOwners({registry_available: false, coordinators: []});
const chipsHtml = api.renderChips({owners: payload});
const ledgerHtml = api.renderOwnerLedger({
  coordinator: {id: "epic:7994", name: "A1 lessons", answers_for: "Build A1"},
  ledger: {
    entries: [{
      owner: "claude", model: "claude-opus-5-6", state: "done",
      started_at: "2026-12-26T08:00:00Z", ended_at: "2026-12-26T18:00:00Z",
      handover: "Handed to <script>bad</script> lead1",
      landed: [{name: "PR #9", url: "https://github.com/o/r/pull/9"}],
      open_points: ["PR #12 dirty"],
    }],
    open_points: [{kind: "owner_wait", summary: "Waiting on gate"}],
    sources: {sessions: "ok", tasks: "ok", reports: "ok", waits: "ok"},
  },
});
process.stdout.write(JSON.stringify({ownersHtml, partialHtml, unavailHtml, chipsHtml, ledgerHtml}));
"""],
        cwd=machinery_path("api/dashboards"), check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    data = json.loads(out)
    visible, _, resting = data["ownersHtml"].partition("</table>")
    assert "Yesterday" not in visible and "History unavailable" in visible
    assert "11:33" in visible and "No report" in visible
    # A withheld field must not make a reporting lead look silent or re-date the warning.
    warning = "one part of the report could not be shown"
    assert warning in data["partialHtml"] and "since 2026-12-27 10:15Z" in data["partialHtml"]
    assert "Reported " in data["partialHtml"] and "No report" not in data["partialHtml"]
    assert "3 today" in data["partialHtml"] and warning not in visible
    worker_detail = visible.split("Review drills")[0].rsplit("<details", 1)
    assert len(worker_detail) == 2 and "<summary" in worker_detail[1] and ">1</summary>" in worker_detail[1]
    assert "</details>" not in worker_detail[1]
    assert "Needs attention" in visible and "Disk hygiene" in visible and "Machinery" in visible
    assert "Silent" in visible and "Ended without a successor" in visible
    assert "A1 lessons" in visible and "turn-a1-lead2" in visible and "3 today" in visible
    assert "+2 other" in visible  # F4: unlinked/private merged PR count never silently dropped
    assert "No owner" in visible and "History and lives" in visible
    assert "Folk stories" not in visible and "Folk stories" in resting and "1 resting area" in resting
    assert "&lt;img src=x&gt;" in visible and "<img" not in visible and "javascript:" not in visible
    assert "unavailable" in data["unavailHtml"].lower()
    assert "owners need attention" in data["chipsHtml"] and ">2<" in data["chipsHtml"]
    assert "claude-opus-5-6" in data["ledgerHtml"] and "&lt;script&gt;bad&lt;/script&gt;" in data["ledgerHtml"]
    assert "<script>" not in data["ledgerHtml"] and "javascript:" not in data["ledgerHtml"]
    assert "PR #9" in data["ledgerHtml"] and "PR #12 dirty" in data["ledgerHtml"] and "Waiting on gate" in data["ledgerHtml"]
    # F4: partial 24h results and incomplete workers/PRs must not render as definite None.
    partial_html = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs"), machinery = require("./machinery.js");
const script = fs.readFileSync("fleet.html", "utf8").split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const {renderOwners} = new Function("Machinery", script + "\\nreturn {renderOwners};")(machinery);
process.stdout.write(renderOwners({registry_available: true, reporting_policy_available: true, coordinators: [{
  id: "epic:99", name: "Partial area", owner_state: "works", state: "running",
  workers: [], workers_complete: false, pull_requests: [], pull_requests_complete: false,
  results_24h: {status: "partial", complete: false, merged_prs_count: 0, merged_prs: [], unverifiable_merged_prs: 2},
}, {
  id: "cto", name: "CTO", owner_kind: "cto", owner_state: "works", state: "running",
  workers: null, pull_requests: null, pull_requests_complete: false,
  results_24h: {status: "unknown", complete: false, merged_prs_count: null, merged_prs: null},
}]}));
"""],
        cwd=machinery_path("api/dashboards"), check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    assert "Unknown (incomplete)" in partial_html and "24h results incomplete" in partial_html and "Open PRs: unknown" in partial_html
    # F8: CTO row shows a plain dash rather than spurious incomplete-data warnings.
    cto_row = partial_html.split('data-owner-id="cto"')[1].split("</tr>")[0]
    assert "24h results incomplete" not in cto_row and "Open PRs: unknown" not in cto_row


def test_fleet_owners_planned_start_and_real_gap_rendering() -> None:
    """Defect class (#3195 AC-02/AC-03): planned starts warn or fold away, or expired/unreadable plans fail to warn on /fleet#owners."""
    out = subprocess.run(
        ["node", "-e", """
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync("fleet.html", "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\\nconst runner =")[0];
const api = new Function("Machinery", script + "\\nreturn {renderOwners, renderChips};")(machinery);
const base = {
  registry_available: true, reporting_policy_available: true,
  coordinators: [
    {
      id: "epic:7994", name: "A1 lessons", owner_state: "planned", resting: true, state: "finished",
      roster_state: "ended", owner_label: "codex", attention: false,
      ended_at: "2026-12-28T20:50:00Z", next_start: "2026-12-29T08:05:00Z",
    },
    {
      id: "epic:14937", name: "Our films", owner_state: "planned", resting: true, state: "finished",
      roster_state: "ended", owner_label: "claude", attention: false,
      ended_at: "2026-12-28T20:50:00Z", next_start: "2026-12-29T08:02:00Z",
    },
    {
      id: "epic:5703", name: "Servers and security", owner_state: "ended_without_successor", state: "finished",
      roster_state: "ended", owner_label: "claude", attention: true, attention_reason: "ended_without_successor",
      ended_at: "2026-12-28T20:50:00Z", next_start: null,
    },
    {
      id: "epic:7919", name: "Monitor: API and pages", owner_state: "planned", resting: true, state: "finished",
      roster_state: "ended", owner_label: "agy", attention: false,
      ended_at: "2026-12-28T20:50:00Z", next_start: "2026-02-30T08:05:00Z",
    },
  ],
};
const origNow = Date.now;
Date.now = () => Date.parse("2026-12-28T22:50:00Z");
const beforeStart = {html: api.renderOwners(base), chips: api.renderChips({owners: base})};
Date.now = () => Date.parse("2026-12-29T08:20:01Z");
const afterGrace = {html: api.renderOwners(base), chips: api.renderChips({owners: base})};
Date.now = origNow;
process.stdout.write(JSON.stringify({beforeStart, afterGrace}));
"""],
        cwd=machinery_path("api/dashboards"), check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    data = json.loads(out)
    visible, _, resting = data["beforeStart"]["html"].partition("</table>")
    # Valid future plans appear in the visible table (not folded into resting) with formatted UTC time and no warning.
    assert "A1 lessons" in visible and "Next start 29 December, 08:05 UTC" in visible
    assert "Our films" in visible and "Next start 29 December, 08:02 UTC" in visible
    assert "A1 lessons" not in resting and "Our films" not in resting
    a1_row = visible.split('data-owner-id="epic:7994"')[1].split("</tr>")[0]
    assert "Ended without a successor" not in a1_row and "bad" not in a1_row
    # Missing plan (epic:5703) and unreadable calendar date (epic:7919) both warn -> Needs attention (2).
    assert "Needs attention (2)" in visible
    assert ">2<" in data["beforeStart"]["chips"] and "owners need attention" in data["beforeStart"]["chips"]
    mon_row = visible.split('data-owner-id="epic:7919"')[1].split("</tr>")[0]
    assert "Ended without a successor" in mon_row and "bad" in mon_row

    # Once >15 minutes pass after 08:05 UTC without a start, all four warn even on a cached payload.
    after_vis = data["afterGrace"]["html"].partition("</table>")[0]
    assert "Needs attention (4)" in after_vis
    assert "Next start 29 December" not in after_vis
    assert ">4<" in data["afterGrace"]["chips"]

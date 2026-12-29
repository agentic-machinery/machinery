"""Behavioral regressions for Monitor loading and honest queue evidence (#7684)."""

from __future__ import annotations

import importlib.metadata
import json
import re
import subprocess
import tempfile
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api.main import app
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.orchestration import fleet_repos


def _node(script: str) -> None:
    # The script of the first page is longer than one argument may be, so node runs it from a file.
    with tempfile.NamedTemporaryFile("w", suffix=".cjs", encoding="utf-8") as page:
        page.write(script)
        page.flush()
        script = f"require('vm').runInThisContext(require('fs').readFileSync({json.dumps(page.name)}, 'utf8'))"
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def _machinery_js_prelude() -> str:
    js_path = machinery_path("api/dashboards/machinery.js")
    return f"const Machinery = require({json.dumps(str(js_path))});\nglobalThis.Machinery = Machinery;\n"


def _page_script(page: str, *, until: str = "\nrunner.start();") -> str:
    html = (machinery_path("api/dashboards") / page).read_text()
    marker = '<script src="/machinery.js"></script>'
    after = html.split(marker, 1)[1]
    inline = after.split("<script>", 1)[1].split("</script>", 1)[0]
    return inline.split(until, 1)[0]


_DOM = r"""
const assert = require('node:assert/strict');
const elements = new Map();
const document = {querySelectorAll() { return []; }, getElementById(id) {
  if (!elements.has(id)) elements.set(id, {textContent: 'old data', innerHTML: 'old data', className: '',
    setAttribute() {}, classList: {toggle() {}, add() {}, remove() {}}});
  return elements.get(id);
}};
const tick = () => new Promise(resolve => setImmediate(resolve));
"""


@pytest.mark.parametrize("url", ["/subscriptions", "/telemetry"])
def test_monitor_destination_heading_and_browser_title_match_its_menu_link(url):
    html = TestClient(app).get(url).text
    _node(
        _machinery_js_prelude()
        + f"const html = {json.dumps(html)}, url = {json.dumps(url)};\n"
        + r"""
const assert = require("node:assert/strict");
const link = Machinery.TOPBAR_GROUPS.flatMap(group => group.pages).find(page => page.url === url);
assert.equal(html.match(/<h1[^>]*>([^<]+)/)[1], link.label);
assert.equal(html.match(/<title>([^<]+)/)[1].split(" — ")[0], link.label);
"""
    )


def test_home_panels_paint_independently_and_a_failed_panel_clears_old_data():
    _node(
        _DOM
        + _machinery_js_prelude()
        + r"""
const calls = [];
let loginPolls = 0;
const setTimeout = (fn, ms) => {if (ms === 3000) loginPolls++;};
globalThis.setTimeout = setTimeout;
let resolveSlow;
const slow = new Promise(resolve => {resolveSlow = resolve;});
const fakeFetch = async url => {
  calls.push(url);
  if (url === '/slow') return slow;
  if (url === '/broken') throw new Error('/broken: HTTP 503');
  if (url === '/login') return {data: {state: 'pending'}, age: null, snapshot: false};
  return {data: {tasks: []}, age: 900, bound: 150, snapshot: true};
};
const PANELS = [
  {id: 'fast', urls: ['/fast'], render: data => `fast ${data.tasks.length}`},
  {id: 'broken', urls: ['/broken'], render: () => 'never'},
  {id: 'slow', urls: ['/slow'], render: data => `slow ${data.marker}`},
  {id: 'logins', urls: ['/login'], render: data => data.state, retry: data => data.state === 'pending'},
];
const runner = Machinery.createPanelRunner({panels: PANELS, optionalUrls: new Set(), fetchJson: fakeFetch});
(async () => {
  const first = Promise.all(PANELS.map(runner.loadPanel));
  await tick();
  assert.equal(document.getElementById('fast-content').innerHTML, 'fast 0');
  assert.match(document.getElementById('fast-age').textContent, /^Fetched at \d{2}:\d{2}:\d{2} UTC · STALE · 15 min old · bound 2 min 30 s$/);
  assert.equal(document.getElementById('fast-age').className, 'age bad');
  assert.equal(loginPolls, 1, 'pending login retries independently of another failed panel');
  const broken = document.getElementById('broken-content').innerHTML;
  assert.match(broken, /This panel couldn't load/);
  assert.match(broken, /\/broken: HTTP 503/);
  assert.doesNotMatch(broken.split('<details>')[0], /\/broken/);
  assert.doesNotMatch(broken, /old data/);
  assert.equal(document.getElementById('slow-content').innerHTML, 'old data');
  await runner.loadPanel(PANELS[2]);
  assert.equal(calls.filter(url => url === '/slow').length, 1, 'overlap must not duplicate requests');
  resolveSlow({data: {marker: 'new'}, age: null, snapshot: false});
  await first;
  assert.equal(document.getElementById('slow-content').innerHTML, 'slow new');
})().catch(e => {console.error(e); process.exitCode = 1;});
"""
    )
    fleet_script = _page_script("fleet.html", until="\nconst PANELS = [")
    _node(_DOM + _machinery_js_prelude() + fleet_script + r"""
const payload = {tasks: [{task_id: 'finished', status: 'done'}],
  needs_attention: {total: 1530, tasks: [{task_id: 'unfinished', status: 'needs_finalize'},
    {task_id: 'crashed', status: 'zombie'}]}};
const decisions = renderDecisions(payload);
assert.match(decisions, /1530 unfinished task records need a keep\/close decision/);
assert.match(decisions, /Showing up to 2/);
assert.match(decisions, /needs_finalize/);
assert.match(decisions, /zombie/);
assert.match(renderDecisions({needs_attention: {total: 0, tasks: []}}), /No task records need a keep\/close decision/);
assert.doesNotMatch(renderDecisions({needs_attention: {total: null}}), /No task records/);
const recent = renderRecent({ended: {state: 'fresh', age_s: 1, bound_s: 90, window_hours: 12, total: 1, failed: 0,
  items: [{task_id: 'finished', result: 'finished'}]}});
assert.match(recent, /finished/);
assert.doesNotMatch(recent, /needs_finalize|zombie|keep\/close/);
assert.doesNotMatch(renderWorkers({tasks: []}), /unfinished|zombie/);
""")


def test_account_refresh_uses_same_reading_on_both_pages_after_reset_and_expiry():
    """Defect class: a reset reorders accounts, retains old figures or shows a different cached pool on Budget."""
    _node(
        _DOM
        + _machinery_js_prelude()
        + r"""
globalThis.document = document;
const now = Date.parse("2030-01-01T12:00:00Z");
Date.now = () => now;
globalThis.performance = {now: () => 0};
const before = {pool: "codex:a", account: "Codex a", used_pct: 73, target_used_pct: 41,
  burn_pp_per_h: 1.25, in_flight: 4, verdict: "too_fast", runs_out_before_reset_s: 7200,
  reading: {status: "fresh", age_s: 60, read_at: "2030-01-01T11:59:00Z"}};
const reset = {...before, used_pct: 0, target_used_pct: null, burn_pp_per_h: null, in_flight: 0,
  verdict: "unknown", status_reason: "recent_use_unknown", runs_out_before_reset_s: null};
const peer = {...before, pool: "codex:b", account: "Codex b", used_pct: 27,
  reading: {...before.reading, age_s: 850}};
const pace = accounts => ({schema_version: "state-pace.v1", state: "partial", age_s: 850, bound_s: 900, accounts});
let current = pace([before, peer]);
const responses = {
  "/api/monitor/brief/v1": {schema_version: "monitor-brief.v1", pace: current},
  "/api/state/routing-budget?include_subscriptions=true": {subscriptions: {providers: [
    {provider: "codex", accounts: [{account: "Codex a", reading: before.reading, weekly: {status: "ok", used_pct: 91}}]}]},
    pools: {"codex:a": {in_flight: 9, target_used_pct: 20}}},
  "/api/runtime/logins": {state: "ok", accounts: []},
  "/api/ai-accounts/v1": {credit_pools: []},
};
globalThis.fetch = async url => ({ok: true, status: 200, headers: {get: name =>
  ({"X-Snapshot-Age-S": url === "/api/state/pace/v1" ? "860" : "10",
    "X-Snapshot-Stale-After-S": "900", "X-Snapshot-State": "fresh"})[name]},
  text: async () => JSON.stringify(url === "/api/state/pace/v1" ? current : responses[url])});
const brief = (() => {
"""
        + _page_script("index.html", until="\nstartBrief();")
        + "\nreturn {refreshBrief, accounts};})();\nconst budget = (() => {\n"
        + _page_script("subscriptions.html")
        + r"""
return runner;})();
const accountTable = id => document.getElementById(id).innerHTML.match(/<table class="acct-table">[\s\S]*?<\/table>/)?.[0];
const row = (html, pool) => html.split('<tr').find(r => r.includes('data-pool="' + pool + '"'));
async function refresh() {
  await brief.refreshBrief();
  const first = accountTable("brief-pace-content");
  assert.match(first, /Codex a[\s\S]*Codex b/);
  document.getElementById("brief-pace-content").innerHTML = "";
  await budget.refreshAll();
  assert.equal(first, accountTable("brief-pace-content"));
  return first;
}
(async () => {
  const first = await refresh();
  assert.match(row(first, "codex:a"), /27% left[\s\S]*1\.25 pp\/h/);
  assert.match(row(first, "codex:a"), /data-acct-age="70"/);
  assert.match(row(first, "codex:b"), /data-acct-age="860"/);
  current = pace([peer, reset]);
  const after = row(await refresh(), "codex:a");
  assert.match(after, /less than 1 h measured[\s\S]*100% left[\s\S]*target unknown/);
  assert.doesNotMatch(after, /1\.25 pp\/h|empty 2 h|On plan/i);
  assert.match(after, /data-label="Agents"[^>]*>0</);
  globalThis.performance.now = () => 600000;
  brief.accounts.onTick(brief.accounts, null, null, now + 600000);
  const later = accountTable("brief-pace-content");
  document.getElementById("brief-pace-content").innerHTML = "";
  for (const panel of budget.panels) panel.onTick?.(panel, budget.latest, null, now + 600000);
  assert.equal(later, accountTable("brief-pace-content"));
  assert.match(row(later, "codex:a"), /100% left/);
  assert.match(row(later, "codex:b"), /STALE/);
  assert.doesNotMatch(row(later, "codex:b"), /73% left|1\.25 pp\/h/);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    )


def test_brief_accounts_retry_age_and_missing_usage_preserve_sign_in():
    """Defect class: the account retry is inert, the heading stops aging or missing usage hides a lost login."""
    _node(
        _DOM
        + _machinery_js_prelude()
        + r"""
globalThis.document = document;
let click;
document.addEventListener = (type, handler) => { if (type === 'click') click = handler; };
document.getElementById("refresh-retry").addEventListener = () => {};
globalThis.setInterval = () => 0;
const now = Date.parse("2030-01-01T12:00:00Z");
Date.now = () => now;
globalThis.performance = {now: () => 0};
const account = {pool: "codex:a", account: "Codex a", reading: {status:"unknown", age_s:null, read_at:null},
  sign_in: {status:"signed_out", logged_in:false}};
let reads = 0;
let pace = {schema_version:"state-pace.v1", state:"unknown", age_s:null, bound_s:900, accounts:[account]};
globalThis.fetch = async url => {
  const isPace = url === "/api/state/pace/v1";
  const failed = isPace && ++reads === 1;
  const data = isPace ? pace : {schema_version:"monitor-brief.v1"};
  return {ok:!failed, status:failed ? 503 : 200, text:async () => JSON.stringify(data),
    headers:{get: name => ({"X-Snapshot-Age-S":isPace ? String(pace.age_s ?? "unknown") : "0",
      "X-Snapshot-Stale-After-S":"900", "X-Snapshot-State":isPace && pace.age_s === null ? "unavailable" : "fresh"})[name]}};
};
"""
        + _page_script("index.html", until="\nstartBrief();")
        + r"""
(async () => {
  startBrief();
  await tick();
  const content = document.getElementById("brief-pace-content");
  assert.match(content.innerHTML, /data-retry-panel="brief-pace"/);
  click({target:{closest: selector => selector === "button[data-retry-panel]" ? {dataset:{retryPanel:"brief-pace"}} : null}});
  await tick();
  assert.equal(reads, 2);
  assert.match(content.innerHTML, /NO READING/);
  assert.match(content.innerHTML, /SIGNED OUT/);
  assert.doesNotMatch(content.innerHTML, /STALE/);
  pace = {...pace, state:"fresh", age_s:20, accounts:[{...account, used_pct:40, reading:{status:"fresh", age_s:20}}]};
  await refreshBrief();
  const heading = document.getElementById("brief-pace-age");
  const earlier = heading.textContent;
  globalThis.performance.now = () => 120000;
  paintBrief(now + 120000);
  assert.notEqual(heading.textContent, earlier);
  assert.match(heading.textContent, /2 min old/);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    )


def test_home_hides_stale_subscription_quota_and_api_balances():
    """Stale or unverified readings must not render actionable quota, pace, reset or balance numbers."""
    subs_script = _page_script("subscriptions.html", until="\nconst PANELS = [")
    overview_script = _page_script("index.html", until="\nconst FOLD_PANELS = {")
    _node(
        _DOM
        + _machinery_js_prelude()
        + "(() => {\n"
        + subs_script
        + "\nglobalThis.renderUsage = renderUsage; globalThis.apiRows = apiRows;\n})();\n"
        + "(() => {\n"
        + overview_script
        + "\nglobalThis.renderAlerts = renderAlerts; globalThis.renderChips = renderChips; globalThis.renderBriefLimits = renderBriefLimits;\n})();\n"
        + r"""
const row = {account: 'Codex a', pool: 'codex:a', reading: {status: 'fresh', age_s: 60, read_at: '2026-11-12T00:00:00Z'},
  used_pct: 30, resets_at: '2099-01-02T03:04:00Z', verdict: 'ok',
  five_hour: {status: 'ok', used_pct: 39, resets_at: '2099-01-02T03:04:00Z'},
  credits_left: {status: 'ok', balance: 37.2}, plan: {name: 'Fixture plan'},
  reset_credits: {status: 'ok', available_count: 17, expires_at: ['2099-02-03']}};
const render = (reading) => Machinery.renderAccountTable(Machinery.accountRowsFromBriefPace({
  bound_s: 900, accounts: [{...row, reading}]}));
assert.match(render(row.reading), /70% left/);
assert.match(render(row.reading), /37\.2 credits/);
for (const reading of [{...row.reading, age_s: 1800}, {...row.reading, status: 'stale'},
    {...row.reading, status: 'unknown'}, {...row.reading, age_s: null}]) {
  const html = render(reading);
  assert.doesNotMatch(html, /2099-02-03|2099-02-04/);
  assert.doesNotMatch(html, /70% left|61% left|84%|91 units|37\.2|2099-01-02|18 pp|lasts to reset|unspent headroom/);
  assert.match(html, /data-label="Plan end"[^>]*>unknown/);
}
assert.match(renderBriefLimits({source: 'ai_accounts', state: 'unknown', age_s: null, bound_s: 900, reason: 'stale_reading', items: []}), /Unknown: reading is stale/);
assert.match(renderBriefLimits({source: 'ai_accounts', state: 'stale', age_s: 1200, bound_s: 900, items: [], unknown_count: 1, fine_count: 0}), /Stale reading/);
const renderSignIn = accounts => Machinery.renderAccountTable(Machinery.accountRowsFromBriefPace({accounts}));
const noReader = renderSignIn([{...row, sign_in: {reason: 'no_sign_in_reader'}}]);
assert.match(noReader, /no reader/);
const loginRows = renderSignIn([
  {...row, account: 'AGY Gemini', sign_in: {logged_in: true}},
  {...row, account: 'AGY Claude/GPT', sign_in: {logged_in: true}},
  {...row, account: 'Grok bot', sign_in: {logged_in: false}},
]);
assert.match(loginRows, /Gemini account a \(Gemini\)(?:(?!<\/tr>).)*signed in/);
assert.match(loginRows, /Gemini account a \(Claude\/GPT\)(?:(?!<\/tr>).)*signed in/);
assert.match(loginRows, /Grok bot(?:(?!<\/tr>).)*SIGNED OUT/);
// No work runs on the Grok account, so its sign-in stops nothing; another account's lost sign-in still counts.
assert.equal(Machinery.summarizeSubscriptions({providers: []}, {accounts: [
  {account: 'Grok', logged_in: false}, {account: 'Codex a', logged_in: false}]}).signedOut, 1);
// A check without an answer does not hide when the login ends.
const unchecked = {account: 'Grok', logged_in: null, reason_code: 'login_unverified', expires_at: '2099-02-03T00:00:00Z'};
const uncheckedCell = login => renderSignIn([{...row, account: 'Grok bot', sign_in: {...login, reason: login.reason_code}}]);
assert.match(uncheckedCell(unchecked), /unknown \(login unverified\) · in /);
assert.doesNotMatch(uncheckedCell({...unchecked, expires_at: null}), /unknown \(login unverified\) · /);
// A login that ended after the snapshot was taken is not shown as signed in.
const endedLogin = {account: 'Grok', logged_in: true, expires_at: new Date(Date.now() - 60000).toISOString()};
assert.match(uncheckedCell(endedLogin), /SIGNED OUT · ended /);
assert.match(uncheckedCell({...endedLogin, expires_at: '2099-02-03T00:00:00Z'}), /signed in · in /);
// The next snapshot, which calls it signed out, still says when it ended. A refused login has an end that means nothing.
assert.match(uncheckedCell({...endedLogin, logged_in: false}), /SIGNED OUT · ended /);
assert.doesNotMatch(uncheckedCell({...endedLogin, logged_in: false, expires_at: '2099-02-03T00:00:00Z'}), /SIGNED OUT · /);
assert.equal(Machinery.summarizeSubscriptions({providers: []}, {accounts: [{...endedLogin, account: 'Codex a'},
  {account: 'Codex b', logged_in: true, expires_at: null}]}).signedOut, 1);
// Each server's login stands in the cell of its account, with its own state and end.
const codexTable = logins => Machinery.renderAccountTable(Machinery.accountRowsFromBriefPace({
  accounts: [{...row, sign_in: {...logins.accounts[0], servers: logins.servers?.filter(s => s.account === 'Codex a')}}],
  other_server_sign_ins: [{account: 'Codex b', sign_in: {reason: 'no_sign_in_reader', servers: logins.servers?.filter(s => s.account === 'Codex b')}}],
}));
const onMain = {account: 'Codex a', logged_in: true, expires_at: '2099-02-03T00:00:00Z'};
const everywhere = {accounts: [onMain], servers: [{...onMain, server: 'peer-w', logged_in: false},
  {...onMain, server: 'peer-v', reason_code: 'codex_account_renewal_late'}, {...onMain, server: 'peer-x', account: 'Codex b'}]};
const everywhereHtml = codexTable(everywhere);
const codexARow = everywhereHtml.split('<tr').find(r => r.includes('<strong>Codex a</strong>')) || '';
assert.match(codexARow, /class="acct-signin-line ok">main · signed in · in [^<]*<\/div><div class="acct-signin-line bad">⚠ peer-w · SIGNED OUT<\/div>/);
assert.match(codexARow, /peer-v · signed in \(codex account renewal late\) · in /);
assert.doesNotMatch(codexARow, /peer-x/);
assert.match(everywhereHtml, /<strong>Codex b<\/strong>(?:(?!<\/tr>).)*peer-x · signed in/);
assert.doesNotMatch(codexTable({accounts: [onMain]}), /main · /);
assert.equal(Machinery.summarizeSubscriptions({providers: []}, everywhere).signedOut, 1);
assert.doesNotMatch(render({...row.reading, status: 'stale'}), /2099-02-03/);
// Defect class (PR #3612 F2): repainting a kept brief reading after elapsedS > 0 must not double-count age on the 1s tick.
const baseNow = Date.parse('2026-12-25T20:00:00Z');
const repainted = Machinery.accountRowsFromBriefPace({
  bound_s: 900, state: 'fresh', age_s: 60,
  accounts: [{pool: 'codex:a', account: 'Codex a', verdict: 'ok', used_pct: 30, target_used_pct: 30,
    reading: {status: 'fresh', read_at: '2026-12-25T19:54:00Z', age_s: 60}}],
}, {receivedAt: baseNow - 300000}, baseNow, 300);
const repaintedHtml = Machinery.renderAccountTable(repainted, baseNow);
const spanMatch = repaintedHtml.match(/data-acct-age="([^"]+)" data-acct-received="([^"]+)" data-acct-bound="([^"]+)">([^<]+)</);
assert.ok(spanMatch, repaintedHtml);
const classes = new Set();
const fakeEl = {
  dataset: {acctAge: spanMatch[1], acctReceived: spanMatch[2], acctBound: spanMatch[3]},
  textContent: spanMatch[4],
  classList: {add: c => classes.add(c)},
};
const origQSA = document.querySelectorAll;
document.querySelectorAll = () => [fakeEl];
try {
  Machinery.tickAccountReadingAges(baseNow + 1000);
} finally {
  document.querySelectorAll = origQSA;
}
assert.equal(fakeEl.textContent, '6 min old');
assert.ok(!classes.has('warn'));
const apiAccountRow = {freshness: 'fresh', age_s: 60, total_balance: 42, currency: 'USD', usage_weekly_usd: 9};
const api = reading => apiRows({api_accounts: {Fixture: {...apiAccountRow, ...reading}},
  diagnostics: {stale_threshold_s: 900}}).flat().join('');
assert.match(api({}), /42\.00 USD balance/);
assert.match(api({}), /9\.00 this week/);
for (const reading of [{age_s: 1800}, {freshness: 'stale'}, {freshness: 'unknown'}, {age_s: null}])
  assert.doesNotMatch(api(reading), /42\.00|9\.00/);
const lastGood = api({freshness: 'stale_last_good', balance_probe_state: 'NEED_KEY'});
assert.match(lastGood, /42\.00 USD balance/);
assert.match(lastGood, /\$9\.00 this week \(last good\)/);
assert.match(lastGood, /Last good reading, 1m old/);
assert.match(lastGood, /needs an API key/);
assert.doesNotMatch(lastGood, /STALE_LAST_GOOD|NEED_KEY/);
assert.match(lastGood, /class="warn">Last good reading/);
const known = {title: 'Approved change not merged', meaning: 'Held over 30 minutes.', next_step: 'The owner lands it.', owner: 'CTO'};
const pool = {title: 'Subscription pool will run out early', meaning: 'Ends before reset.', next_step: 'Work goes elsewhere.', owner: 'Model, account and server routing'};
const named = renderAlerts({status: 'ok', heartbeat: true, alerts: [
  {alertname: 'UnrecognizedAlert', severity: 'warning', starts_at: '2026-11-01T00:00:00Z', owner: null},
  {alertname: 'ApprovedNotLanded30m', severity: 'warning', starts_at: '2026-11-12T00:00:00Z', ...known},
  {alertname: 'ApprovedNotLanded30m', severity: 'warning', starts_at: '2026-11-11T00:00:00Z', ...known},
  {alertname: 'SubscriptionPoolRunsOutBeforeReset', severity: 'warning', subject: 'Codex b', ...pool},
  {alertname: 'SubscriptionPoolRunsOutBeforeReset', severity: 'warning', subject: 'AGY Claude/GPT', ...pool},
  {alertname: 'SubscriptionPoolRunsOutBeforeReset', severity: 'warning', subject: 'AGY Claude/GPT', ...pool},
  {alertname: 'CliHealthBehind', severity: 'warning', starts_at: '2026-11-02T00:00:00Z', owner: 'Technical debt and hygiene'},
  {alertname: 'CliHealthCheckFailed', severity: 'warning', subject: 'Claude', starts_at: '2026-11-06T00:00:00Z', owner: 'Technical debt and hygiene'},
  {alertname: 'CliHealthCheckFailed', severity: 'critical', subject: 'Claude', starts_at: '2026-11-05T00:00:00Z', owner: 'Technical debt and hygiene'},
  {alertname: 'CliHealthCheckFailed', severity: 'unknown', subject: 'Claude', starts_at: '2026-11-07T00:00:00Z', owner: 'Technical debt and hygiene'},
  {alertname: 'SubscriptionPoolRunsOutBeforeReset', severity: 'warning', subject: 'Claude b', starts_at: '2026-11-08T00:00:00Z', owner: 'Model, account and server routing'},
  {alertname: 'SomeFutureAlert', severity: 'critical', starts_at: '2026-11-03T00:00:00Z', title: null, owner: null},
  {alertname: 'UsagePoolRestored', severity: 'info', subject: 'Grok bot', starts_at: '2026-11-04T00:00:00Z',
   title: 'Pool allowance is back', meaning: 'Recovered.', next_step: 'No action needed.', owner: 'Model, account and server routing'}]});
const [problems, information] = named.split('<h3>Recent information</h3>');
assert.match(problems, /Unknown alert \(name not listed\)/);
assert.match(problems, /Unknown alert \(name not listed\): CliHealthBehind/);
assert.match(problems, /Critical: Unknown alert \(name not listed\): SomeFutureAlert/);
assert.doesNotMatch(named, /UnrecognizedAlert/);
assert.match(problems, /Approved change not merged \(2 firing\)/);
// Owner column shows configured Fleet area and flags unmapped alerts as "nobody yet" in problem colour.
assert.match(problems, /<th>Owner<\/th>/);
assert.match(problems, /Model, account and server routing/);
assert.match(problems, /class="bad"[^>]*>nobody yet</);
// Severity is per instance: one alert and subject is one row, at its highest severity and earliest start.
assert.equal((problems.match(/CliHealthCheckFailed|Unknown alert \(name not listed\): CliHealthCheckFailed/g) || []).length, 1);
assert.match(problems, /Critical: Unknown alert \(name not listed\): CliHealthCheckFailed: Claude \(3 firing\)/);
assert.match(problems, /2026-11-05 00:00Z/);
// A listed name without text keeps its subject.
assert.match(problems, /Unknown alert \(name not listed\): SubscriptionPoolRunsOutBeforeReset: Claude b/);
assert.match(problems, /Subscription pool will run out early: Codex b</);
assert.match(problems, /Subscription pool will run out early: Gemini account a \(Claude\/GPT\) \(2 firing\)/);
assert.equal((problems.match(/Approved change not merged/g) || []).length, 1);
assert.equal((problems.match(/Subscription pool will run out early/g) || []).length, 2);
assert.match(problems, /2026-11-11 00:00Z \(/);
assert.match(problems, /What happens next/);
// Good news is shown apart, never as a problem.
assert.ok(information, 'information block');
assert.match(information, /Pool allowance is back: Grok bot/);
assert.doesNotMatch(problems, /Pool allowance is back/);
assert.match(renderAlerts({status: 'ok', heartbeat: true, alerts: []}), /Nothing firing\./);
// All warning groups are rendered directly with no hidden "and N more" fold.
assert.doesNotMatch(problems, /alerts-more|and \d+ more/);
assert.equal((problems.match(/<tbody>[\s\S]*?<\/tbody>/)[0].match(/<tr>/g) || []).length, 8);
assert.equal(renderChips({machinery: {alerts: {firing: 0, critical: 0}}}), '');
assert.match(renderChips({machinery: {alerts: {firing: 1, critical: 1}}}), /class="chip bad"[^>]*><b>1<\/b> alert firing/);
assert.match(renderAlerts({status: 'ok', heartbeat: true, alerts: [
  {alertname: 'UsagePoolRestored', severity: 'info', title: 'Pool allowance is back'}]}), /No problems firing\./);
""")


def test_home_comms_collection_errors_are_unavailable_even_when_store_exists():
    """A collector failure must not appear as successful plane access just because the database exists."""
    fleet_script = _page_script("fleet.html", until="\nconst PANELS = [")
    _node(_DOM + _machinery_js_prelude() + fleet_script + r"""
const metrics = {source: 'authority', store: {reachable: true}, deliveries: {queued: 99}};
assert.match(renderComms(metrics), /authority reachable/);
for (const failure of [{db_error: 'DatabaseError'}, {db_missing: true}]) {
  const html = renderComms({...metrics, ...failure});
  assert.match(html, /unavailable/i);
  assert.doesNotMatch(html, /authority reachable|class="ok"|99/);
}
""")


@pytest.mark.parametrize("body", ["not-json", "null", "[]"])
def test_home_invalid_json_is_an_error(body):
    _node(
        _DOM
        + "globalThis.fetch = async () => ({ok: true, text: async () => "
        + json.dumps(body)
        + "});\n"
        + _machinery_js_prelude()
        + r"""
assert.rejects(Machinery.fetchJson('/fixture'), /Invalid/).catch(e => {console.error(e); process.exitCode = 1;});
"""
    )


def test_failing_panel_shows_a_calm_sentence_retry_and_hidden_detail():
    """Defect class: a failed panel shows a raw API path, omits Retry, or leaves its age blank."""
    _node(
        _DOM
        + _machinery_js_prelude()
        + r"""
const fakeFetch = async url => { throw new Error(`${url}: HTTP 503`); };
const PANELS = [{id: 'usage', label: 'Subscriptions', urls: ['/api/runtime/subscriptions'], render: () => 'never'}];
const runner = Machinery.createPanelRunner({panels: PANELS, optionalUrls: new Set(), fetchJson: fakeFetch});
(async () => {
  await runner.loadPanel(PANELS[0]);
  const html = document.getElementById('usage-content').innerHTML;
  const visible = html.split('<details>')[0];
  assert.match(visible, /This panel couldn't load: the source failed\./);
  assert.match(visible, /<button[^>]*>Retry<\/button>/);
  assert.doesNotMatch(visible, /\/api\/runtime\/subscriptions/);
  assert.match(html, /<details><summary>Technical detail<\/summary>/);
  assert.match(html, /\/api\/runtime\/subscriptions: HTTP 503/);
  const age = document.getElementById('usage-age');
  assert.match(age.textContent, /^Last attempt at \d{2}:\d{2}:\d{2} UTC · unavailable · source age unknown$/);
  assert.equal(age.className, 'age bad');
  assert.equal(document.getElementById('usage-status').textContent, "Subscriptions couldn't load.");
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    )


def test_refresh_header_names_a_failure_and_claims_updated_only_after_success(monkeypatch):
    """Defect class: the header says Updated when a panel refresh failed, or hides the running lu-machinery release."""
    health = TestClient(app).get("/api/health")
    assert health.status_code == 200
    version = health.json()["machinery_version"]
    assert version == importlib.metadata.version("lu-machinery")
    machinery = fleet_repos.FleetRepo("machinery", "new-owner/machinery", "machinery", "public-machinery")
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda path=None: {"machinery": machinery})
    served = TestClient(app).get("/machinery")
    assert served.status_code == 200
    data = re.search(r'id="machinery-version" data-version="([^"]*)" data-repository="([^"]*)"', served.text)
    assert data is not None
    assert data.groups() == (version, "new-owner/machinery")
    dataset = dict(zip(("version", "repository"), data.groups(), strict=True))
    assert "__MACHINERY_VERSION__" not in served.text
    script = _page_script("index.html", until="\nstartBrief();")
    _node(
        _DOM
        + f"const dataset = {json.dumps(dataset)};\nconst VERSION = dataset.version;\n"
        + r"""
globalThis.document = document;
document.getElementById('machinery-version').dataset = dataset;
let failBrief = true;
const emptyBrief = {
  schema_version: 'monitor-brief.v1',
  generated_at: '2026-12-15T12:00:00Z',
  lead: {kind: 'quiet', headline: 'Nothing needs you.', reason: null, target: null},
  projects: [],
  needs_answer: {source: 'owner_waits', state: 'fresh', age_s: 5, bound_s: 60, total: 0, items: [], owner_waits: {availability: 'available', items: []}},
  blocked: {source: 'coordinators,pull_requests,planning', state: 'fresh', age_s: 5, bound_s: 60, sources: {coordinators: {state: 'fresh', age_s: 5, bound_s: 60, problem: false}}, items: [], total: 0, private_count: 0, more_url: '/projects'},
  running_out: {source: 'ai_accounts', state: 'fresh', age_s: 5, bound_s: 900, items: [], total: 0, runs_out_count: 0, unspent_count: 0, fine_count: 1, unknown_count: 0, more_url: '/subscriptions'},
  delivered: {source: 'milestones_history', state: 'fresh', age_s: 5, bound_s: 5400, sources: {milestones_history: {state: 'fresh', age_s: 5, bound_s: 5400}}, items: [], total_24h: 0, private_24h_total: 0, unreadable_repositories: [], more_url: '/projects'},
  machinery: {source: 'alerts,telemetry', state: 'fresh', age_s: 5, bound_s: 60, ok: true, alerts: {source: 'alerts', state: 'fresh', age_s: 5, bound_s: 60, firing: 0, critical: 0, heartbeat: true, problem: false}, failures: {source: 'telemetry', state: 'fresh', age_s: 5, bound_s: 180, failed_work: 0, reporting_faults: 0, log_complete: true, window_hours: 24}, disk: {source: 'disk', state: 'unknown', reason: 'disk_not_cached', problem: null}, untrusted_readings: []},
  repo_status: {source: 'pull_requests', state: 'fresh', age_s: 5, bound_s: 210, repositories: [], unattributed_workers: 0, main_ci_problem: false},
};
globalThis.fetch = async (url) => {
  if (String(url) === '/api/health') throw new Error('the header must not request /api/health');
  if (failBrief) return {ok: false, status: 503, text: async () => '{}', headers: {get: () => null}};
  return {ok: true, status: 200, text: async () => JSON.stringify(emptyBrief), headers: {get: () => null}};
};
"""
        + _machinery_js_prelude()
        + script
        + r"""
(async () => {
  Machinery.loadVersion();
  await refreshBrief();
  assert.equal(document.getElementById('machinery-version').innerHTML,
    `<a href="https://github.com/new-owner/machinery/blob/main/CHANGELOG.md#v${VERSION}" title="What changed in this release">lu-machinery ${VERSION}</a>`);
  const status = document.getElementById('last-refresh');
  const retry = document.getElementById('refresh-retry');
  assert.match(status.textContent, /^Couldn't refresh, \d{2}:\d{2}:\d{2} UTC$/);
  assert.equal(retry.hidden, false);
  assert.doesNotMatch(status.textContent, /Brief/);
  assert.match(document.getElementById('brief-blocked-content').innerHTML, /couldn(?:&#39;|')t load/i);
  failBrief = false;
  await refreshBrief();
  assert.match(status.textContent, /^Brief 2026-12-15 12:00Z/);
  assert.equal(retry.hidden, true);
  assert.doesNotMatch(status.textContent, /Couldn't refresh/);
  assert.doesNotMatch(document.getElementById('brief-blocked-content').innerHTML, /couldn(?:&#39;|')t load/i);
  assert.match(document.getElementById('brief-blocked-content').innerHTML, /Nothing blocked/);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    )


def test_home_announces_panel_status_and_has_skip_purpose_and_sites_label():
    """Defect class: a panel status change is silent, or the skip link, sites label, or purpose line is missing."""
    dashboards = machinery_path("api/dashboards")
    for name in ("index.html", "projects.html", "subscriptions.html", "fleet.html", "comms.html", "pull-requests.html", "model-stats.html", "journal.html", "telemetry.html"):
        page = (dashboards / name).read_text()
        assert 'class="skip" href="#main"' in page, name
        assert '<main id="main" tabindex="-1">' in page, name
        assert 'aria-label="Sites"' in page, name
    index_page = (dashboards / "index.html").read_text()

    def live_regions(page: str) -> dict[str | None, str | None]:
        found: dict[str | None, str | None] = {}

        class Reader(HTMLParser):
            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                found[dict(attrs).get("id")] = dict(attrs).get("aria-live")

        Reader().feed(page)
        return found

    live = live_regions(index_page)
    for panel in ("brief-running", "brief-blocked", "brief-limits", "brief-pace", "brief-delivered", "alerts", "disk", "tools"):
        assert live.get(f"{panel}-status") == "polite", panel
    assert (dashboards / "projects.html").read_text().count('aria-live="polite"') == 1
    subs_page = (dashboards / "subscriptions.html").read_text()
    assert {key for key, value in live_regions(subs_page).items() if value == "polite"} == {
        "brief-pace-status", "usage-status", "voice-limits-status",
    }
    assert "Which allowance or credit runs out first, what will be left unspent, and whether work can still be sent there now." in subs_page
    live = live_regions((dashboards / "fleet.html").read_text())
    for panel in ("owners", "workers", "recent", "outside", "decisions", "comms", "seats"):
        assert live.get(f"{panel}-status") == "polite", panel
    assert (dashboards / "comms.html").read_text().count('aria-live="polite"') == 5
    assert (dashboards / "pull-requests.html").read_text().count('aria-live="polite"') == 1
    assert (dashboards / "journal.html").read_text().count('aria-live="polite"') == 1
    assert (dashboards / "telemetry.html").read_text().count('aria-live="polite"') == 1

    subs_script = _page_script("subscriptions.html")
    fleet_script = _page_script("fleet.html")
    _node(
        r"""
const assert = require('node:assert/strict');
const announced = [];
const elements = new Map();
const document = {querySelectorAll() { return []; }, getElementById(id) {
  if (!elements.has(id)) {
    let text = '';
    const el = {innerHTML: '', className: '', hidden: true, setAttribute() {}, classList: {toggle() {}, add() {}, remove() {}}};
    Object.defineProperty(el, 'textContent', {
      get() { return text; },
      set(next) { text = String(next); if (id.endsWith('-status')) announced.push(text); },
    });
    elements.set(id, el);
  }
  return elements.get(id);
}};
globalThis.document = document;
const realSetTimeout = setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => ms === 1500 || ms === 3000 ? 0 : realSetTimeout(fn, ms, ...args);
let failSubscriptions = true;
globalThis.fetch = async (url) => {
  const refused = failSubscriptions && String(url) === '/api/state/routing-budget?include_subscriptions=true';
  return {ok: !refused, status: refused ? 403 : 200, text: async () => '{}', headers: {get: name => ({'X-Snapshot-Age-S': '2', 'X-Snapshot-Stale-After-S': '60', 'X-Snapshot-State': 'fresh'}[name] ?? null)}};
};
"""
        + _machinery_js_prelude()
        + "const subsRunner = (() => {\n" + subs_script + "\nreturn runner;\n})();\n"
        + "const fleetRunner = (() => {\n" + fleet_script + "\nreturn runner;\n})();\n"
        + r"""
(async () => {
  await subsRunner.refreshAll();
  await fleetRunner.refreshAll();
  assert.ok(announced.indexOf('Loading Subscriptions.') < announced.indexOf("Subscriptions isn't available in this view."));
  assert.equal(announced.filter(item => item === 'Agent fleet loaded.').length, 1);
  failSubscriptions = false;
  await subsRunner.refreshAll();
  await fleetRunner.refreshAll();
  assert.equal(announced.filter(item => item === 'Subscriptions loaded.').length, 1);
  await subsRunner.refreshAll();
  await fleetRunner.refreshAll();
  assert.equal(announced.filter(item => item === 'Subscriptions loaded.').length, 1);
  assert.equal(announced.filter(item => item === 'Agent fleet loaded.').length, 1);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    )


def test_refused_panels_stay_unavailable_and_do_not_fail_refresh():
    """Defect class: a panel refused in this view turns the page into Couldn't refresh, or shows Retry and a red age."""
    overview_script = _page_script("index.html", until="\nstartBrief();")
    fleet_script = _page_script("fleet.html")
    _node(
        _DOM
        + r"""
globalThis.document = document;
const realSetTimeout = setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => ms === 1500 || ms === 3000 ? 0 : realSetTimeout(fn, ms, ...args);
const REFUSED = ['/api/monitor/brief/v1', '/api/ops/v1/alerts', '/api/fleet/workers/v1', '/api/delegate/active', '/api/delegate/recent'];
globalThis.fetch = async (url) => {
  const refused = REFUSED.some(item => String(url).includes(item));
  return {ok: !refused, status: refused ? 403 : 200, headers: {get: name => ({'X-Snapshot-Age-S': '2', 'X-Snapshot-Stale-After-S': '60', 'X-Snapshot-State': 'fresh'}[name] ?? null)}, text: async () => JSON.stringify({
    tasks: [], status: 'ok', alerts: [], heartbeat: true, providers: [], deliveries: {}, jobs: {},
    dead_letters: 0, store: {reachable: true}, repositories: []})};
};
"""
        + _machinery_js_prelude()
        + "const overview = (() => {\n" + overview_script + "\nreturn {refreshBrief, loadFoldPanel};\n})();\n"
        + "const fleetRunner = (() => {\n" + fleet_script + "\nreturn runner;\n})();\n"
        + r"""
(async () => {
  await overview.refreshBrief();
  const status = document.getElementById('last-refresh');
  assert.match(status.textContent, /^Not available in this view, \d{2}:\d{2}:\d{2} UTC$/);
  assert.equal(document.getElementById('refresh-retry').hidden, true);
  assert.doesNotMatch(status.textContent, /Couldn't refresh/);
  assert.match(document.getElementById('brief-blocked-content').innerHTML, /isn't available in this view/);
  assert.doesNotMatch(document.getElementById('brief-blocked-content').innerHTML, /class="error"|couldn't load/);
  await overview.loadFoldPanel('alerts');
  assert.match(document.getElementById('alerts-content').innerHTML, /isn't available in this view/);
  assert.equal(document.getElementById('alerts-age').textContent, 'Unavailable');
  assert.equal(document.getElementById('alerts-age').className, 'age');
  await fleetRunner.refreshAll();
  assert.match(status.textContent, /^Updated \d{2}:\d{2}:\d{2} UTC \u00b7 every 30 s$/);
  assert.equal(document.getElementById('refresh-retry').hidden, true);
  assert.doesNotMatch(status.textContent, /Couldn't refresh/);
  for (const id of ['workers', 'recent']) {
    const html = document.getElementById(id + '-content').innerHTML;
    assert.match(html, /isn't available in this view/);
    assert.doesNotMatch(html, /Retry|couldn't load|class="error"/);
    const age = document.getElementById(id + '-age');
    assert.match(age.textContent, /^Last attempt at \d{2}:\d{2}:\d{2} UTC · unavailable · source age unknown$/);
    assert.equal(age.className, 'age');
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    )


def test_at_risk_chip_counts_fresh_run_outs_and_names_unknowns():
    """Defect class: one account with no reading replaces counts with ?, or runs-out-before-reset shows red."""
    overview_script = _page_script("index.html", until="\nconst FOLD_PANELS = {")
    _node(
        _DOM
        + _machinery_js_prelude()
        + overview_script
        + r"""
const now = Date.parse('2030-01-10T00:00:00Z');
const runsOut = {category: 'runs_out', account: 'Codex a', kind_label: 'Weekly', exhausted: false,
  runs_out_at: '2030-01-10T12:00:00Z', comes_back_at: '2030-01-12T00:00:00Z', routing: {state: 'admitting'}};
const mixed = renderBriefLimits({source: 'ai_accounts', state: 'partial', age_s: 30, bound_s: 900,
  items: [runsOut, {...runsOut, account: 'Claude b'}], total: 2, runs_out_count: 2, fine_count: 1, unknown_count: 1, more_url: '/subscriptions'}, null, now);
assert.match(mixed, /Codex a \(Weekly\): <strong class="warn">runs out/);
assert.match(mixed, /1 unknown/);
assert.doesNotMatch(mixed, /class="bad"|\?/);
const noneWithUnknown = renderBriefLimits({source: 'ai_accounts', state: 'partial', age_s: 30, bound_s: 900,
  items: [], total: 0, runs_out_count: 0, fine_count: 1, unknown_count: 1}, null, now);
assert.match(noneWithUnknown, /No measured limit running out; 1 unknown/);
assert.doesNotMatch(noneWithUnknown, /class="ok"/);
const clear = renderBriefLimits({source: 'ai_accounts', state: 'fresh', age_s: 30, bound_s: 900,
  items: [], total: 0, runs_out_count: 0, fine_count: 3, unknown_count: 0}, null, now);
assert.match(clear, /<p class="ok">All 3 measured limits on pace\.<\/p>/);
assert.match(renderChips({running_out: {runs_out_count: 2}}), /class="chip warn"[^>]*><b>2<\/b> limits run out/);
"""
    )


def test_overview_headroom_colours_and_working_now_panel():
    """Defect class: overview miscolours unspent headroom (RED/AMBER/GREEN/unknown), paints runs-out-early as red,
    leaks 'deficit' wording, drops live/empty working-now tasks, or embeds localhost:PORT literals."""
    dashboards = machinery_path("api/dashboards")
    for filename in ("index.html", "projects.html", "subscriptions.html", "telemetry.html", "machinery.js", "machinery.css"):
        body = (dashboards / filename).read_text(encoding="utf-8")
        assert re.search(r"localhost:\d+", body) is None, filename
        assert re.search(r"127\.0\.0\.1:\d+", body) is None, filename
        assert "deficit" not in body.lower(), filename

    overview_script = _page_script("index.html", until="\nconst FOLD_PANELS = {")
    _node(
        _DOM
        + _machinery_js_prelude()
        + "(() => {\n" + overview_script + "\nglobalThis.renderBriefLimits = renderBriefLimits; globalThis.renderBriefMachinery = renderBriefMachinery;\n})();\n"
        + r"""
const now = Date.parse('2030-01-10T00:00:00Z');
const limitsHtml = renderBriefLimits({
  source: 'ai_accounts', state: 'fresh', age_s: 30, bound_s: 900, more_url: '/subscriptions',
  total: 6, runs_out_count: 2, unspent_count: 2, fine_count: 1, unknown_count: 1,
  items: [
    {category: 'runs_out', account: 'Pool Exhausted', kind_label: '5-hour', exhausted: true, comes_back_at: '2030-01-10T03:00:00Z'},
    {category: 'runs_out', account: 'Pool RunsOut', kind_label: 'Weekly', exhausted: false, runs_out_at: '2030-01-10T12:00:00Z', comes_back_at: '2030-01-12T00:00:00Z', routing: {state: 'held'}},
    {category: 'unspent', account: 'Pool Red', kind_label: 'Weekly', severity: 'red', projected_left_pct: 40, forecast: 'at this speed 40 % is left over', comes_back_at: '2030-01-12T00:00:00Z'},
    {category: 'unspent', account: 'Pool Amber', kind_label: 'Weekly', severity: 'amber', projected_left_pct: 15, forecast: 'at this speed 15 % is left over', comes_back_at: '2030-01-12T00:00:00Z'},
    {category: 'unknown', account: 'Pool Unknown', kind_label: 'Weekly', reason: 'no_reading'},
    {category: 'unspent', account: 'Pool Sixth', kind_label: 'Weekly', severity: 'amber', projected_left_pct: 12},
  ],
}, null, now);
assert.equal(/deficit/i.test(limitsHtml), false, 'overview must not use deficit wording');
assert.match(limitsHtml, /Pool Exhausted \(5-hour\): <strong class="bad">used up now<\/strong>/);
assert.match(limitsHtml, /Pool RunsOut \(Weekly\): <strong class="warn">runs out/);
assert.match(limitsHtml, /Pool Red \(Weekly\): <strong class="bad">at this speed 40 % is left over<\/strong>/);
assert.match(limitsHtml, /Pool Amber \(Weekly\): <strong class="warn">at this speed 15 % is left over<\/strong>/);
assert.match(limitsHtml, /Pool Unknown \(Weekly\): <span class="brief-who">unknown \(no reading yet\)<\/span>/);
assert.doesNotMatch(limitsHtml, /Pool Sixth/);
assert.match(limitsHtml, /and 1 more · 1 unknown/);

// Forecast gaps belong beside the account, even when every reading is fresh.
const noExpiry = renderBriefLimits({
  state: 'fresh', age_s: 5, bound_s: 900, items: [], unknown_count: 1,
  unknown_items: [{account: 'Example', window: 'credit', balance: 20, unit: 'USD', reason: 'no_expiry'}],
});
assert.match(noExpiry, /Example.*20 USD.*no renewal or expiry date/);
assert.doesNotMatch(noExpiry, /class="warn"/);

// Machinery one-line summary: healthy vs trouble links.
const healthyMach = renderBriefMachinery({
  ok: true,
  alerts: {state: 'fresh', age_s: 5, bound_s: 60, firing: 0, critical: 0, heartbeat: true},
  failures: {state: 'fresh', age_s: 5, bound_s: 180, failed_work: 0, reporting_faults: 0, log_complete: true, window_hours: 24},
  disk: {state: 'unknown', reason: 'disk_not_cached'},
  untrusted_readings: [],
});
assert.match(healthyMach, /healthy — 0 alerts, 0 failed work \(24h\), all readings fresh\./);
const troubleMach = renderBriefMachinery({
  ok: false,
  alerts: {state: 'fresh', age_s: 5, bound_s: 60, firing: 2, critical: 1, heartbeat: true},
  failures: {state: 'fresh', age_s: 5, bound_s: 180, failed_work: 5, reporting_faults: 1, log_complete: true, window_hours: 24},
  disk: {state: 'fresh', age_s: 5, bound_s: 120, problem: true, summary: '1 over limit'},
  untrusted_readings: [{label: 'Delivered history', state: 'stale', url: '/projects'}],
});
assert.match(troubleMach, /2 alerts firing/);
assert.match(troubleMach, /5 work failures \(24h\)/);
assert.match(troubleMach, /1 reporting fault/);
assert.match(troubleMach, /Disk: 1 over limit/);
assert.match(troubleMach, /Delivered history \(stale\)/);
"""
    )


def test_panel_age_is_the_snapshot_header_plus_elapsed():
    """Defect class: client-side age from observed_at, or Number('') becoming 0, disagrees with the server snapshot age."""
    subs_script = _page_script("subscriptions.html", until="\nconst PANELS = [")
    _node(_DOM + _machinery_js_prelude() + subs_script + r"""
const {headingAge, panelAgeSeconds} = Machinery;
const now = Date.now();
const skewed = new Date(now + 120000).toISOString();
const line = (...readings) => headingAge(readings.map(reading => ({receivedAt: now, snapshot: true, ...reading})), false, null, undefined, now);
// A present header wins over a body age and a future observed_at.
assert.match(line({url: '/api/milestones', age: 40, bound: 420, state: 'fresh',
  data: {status: 'ok', age_seconds: 817, stale: true, observed_at: skewed}}).text, /· fresh · < 1 min old · bound 7 min$/);
assert.equal(panelAgeSeconds({ageHeader: '200', receivedAt: now - 11000, data: {observed_at: skewed}}, now), 211);
assert.equal(panelAgeSeconds({ageHeader: '30', receivedAt: now + 5000}, now), 30);
assert.equal(panelAgeSeconds({ageHeader: '30', receivedAt: now}, Number.NaN), null);
// Missing, empty, whitespace, and non-decimal headers are unknown, never 0.
for (const raw of [undefined, null, '', ' ', '\t', 'unknown', '-1', '1e2', '0x10', '+5']) {
  const reading = {ageHeader: raw, boundHeader: '210', state: 'fresh', receivedAt: now,
    data: {status: 'ok', observed_at: skewed, age_seconds: 12, stale: true}};
  assert.equal(panelAgeSeconds(reading, now), null, JSON.stringify(raw));
  assert.match(line(reading).text, /source age unknown/);
  assert.doesNotMatch(line(reading).text, /< 1 min old/);
}
// A real zero stays fresh under a positive bound. Age past the bound is stale.
assert.match(line({ageHeader: '0', boundHeader: '60', state: 'fresh', receivedAt: now, data: {status: 'ok'}}).text,
  /· fresh · < 1 min old · bound 1 min$/);
assert.match(line({ageHeader: '0.000', boundHeader: '60.000', state: 'fresh', receivedAt: now, data: {status: 'ok'}}).text,
  /· fresh · < 1 min old · bound 1 min$/);
assert.match(line({age: 240, bound: 210, state: 'fresh', receivedAt: now, data: {status: 'ok', observed_at: skewed}}).text,
  /· STALE · 4 min old · bound 3 min 30 s$/);
assert.equal(line({age: 240, bound: 210, state: 'fresh', receivedAt: now, data: {status: 'ok'}}).bad, true);
// Server state stale (partial coverage) keeps the heading stale at the header age, without observed_at.
assert.match(line({age: 30, bound: 210, state: 'stale', receivedAt: now, url: '/api/git/pull-requests',
  data: {status: 'ok', observed_at: skewed, repositories: [{status: 'ok'}, {status: 'unknown'}]}}).text,
  /· STALE · < 1 min old · bound 3 min 30 s$/);
assert.match(line({ageHeader: '30', boundHeader: ' 210 ', state: ' STALE ', receivedAt: now, url: '/api/git/pull-requests?limit=1',
  data: {status: 'ok', observed_at: skewed, repositories: [{status: 'ok'}]}}).text,
  /· STALE · < 1 min old · bound 3 min 30 s$/);
assert.match(line({ageHeader: '5', boundHeader: '210', state: ' Unavailable ', receivedAt: now, url: '/api/git/pull-requests',
  data: {status: 'ok', repositories: [{status: 'ok'}]}}).text, /· unavailable · < 1 min old/);
// No header at all is unknown, including when the body carries its own age.
assert.match(line({url: '/api/delegate/active', data: {tasks: []}, age: null, bound: null, state: null}).text,
  /· freshness unknown · source age unknown · bound unknown$/);
assert.match(line({url: '/api/milestones', data: {status: 'ok', age_seconds: 12, stale: false, observed_at: skewed}}).text,
  /· freshness unknown · source age unknown/);
assert.match(line({data: null, age: null, snapshot: false}).text, /· unavailable · source age unknown/);
assert.match(line({url: '/api/ops/v1/alerts', age: 0, bound: 60, state: 'unavailable',
  data: {status: 'unknown', observed_at: skewed, stale_after_s: 60}}).text, /· unavailable · < 1 min old/);
assert.match(line({url: '/api/delegate/active', data: {tasks: []}, age: 27, bound: 60, state: 'fresh'}).text,
  /· fresh · < 1 min old · bound 1 min$/);
// Account rows still show the server's age_s. That number is not the panel age.
const claudeRow = age => ({account: 'Claude a', reading: {status: 'fresh', age_s: age, read_at: '2030-01-01T00:00:00Z'}, plan: {status: 'ok'}});
const subs = {bound_s: 900, accounts: [claudeRow(51)]};
assert.match(line({url: '/api/state/pace/v1', data: subs}).text, /source age unknown/);
assert.match(Machinery.renderAccountTable(Machinery.accountRowsFromBriefPace(subs)), /fresh[\s\S]*51 s old/);
assert.match(Machinery.renderAccountTable(Machinery.accountRowsFromBriefPace({bound_s: 900, accounts: [claudeRow(1800)]})), /STALE[\s\S]*30 min old/);
const partial = {bound_s: 900, accounts: [claudeRow(51),
  {account: 'Claude b', reading: {status: 'unknown', age_s: null, reason: 'provider_error'}, plan: {status: 'ok'}}]};
assert.match(Machinery.renderAccountTable(Machinery.accountRowsFromBriefPace(partial)), /NO READING/);
// Without a monotonic stamp, elapsed still never shrinks: a rollback cannot make an expired snapshot fresh.
const wall = {ageHeader: '0', boundHeader: '10', state: 'fresh', receivedAt: now, data: {status: 'ok'}};
assert.equal(panelAgeSeconds(wall, now + 11000), 11);
assert.equal(panelAgeSeconds(wall, now - 20000), 11);
const clock = performance.now;
performance.now = undefined;
assert.equal(Machinery.snapshotClockStamp(), null);
performance.now = clock;
// A wall-clock jump does not change an age stamped with the monotonic clock, and a backward step does not shrink it.
const realPerf = performance.now.bind(performance);
let mono = realPerf();
performance.now = () => mono;
try {
  const stamped = {ageHeader: '200', boundHeader: '210', state: 'fresh', receivedAt: now, receivedMono: mono, data: {status: 'ok'}};
  assert.equal(panelAgeSeconds(stamped, now + 60000), 200);
  mono += 11000;
  assert.equal(panelAgeSeconds(stamped, now), 211);
  mono -= 20000;
  assert.equal(panelAgeSeconds(stamped, now - 60000), 211);
  assert.equal(panelAgeSeconds({ageHeader: '0', receivedAt: Number.NaN, data: {status: 'ok'}}, now), null);
  assert.equal(panelAgeSeconds({ageHeader: '0', receivedAt: now, receivedMono: Number.NaN, data: {status: 'ok'}}, now), null);
} finally {
  performance.now = realPerf;
}
""")



def _swr_app(monkeypatch, tmp_path, handler_factory, *, ttl: float = 10.0, vary: tuple[str, ...] = ()):
    """A one-route app on ``state_helpers.swr_route`` with a fake cache clock."""
    from fastapi import APIRouter, Depends, FastAPI

    from lu_machinery.api import state_helpers
    from lu_machinery.api.monitor_context import fixture_context

    now = [1000.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now[0])
    ctx = fixture_context(tmp_path)
    router = APIRouter()
    router.get("/probe")(state_helpers.swr_route("probe", ttl, vary=vary)(handler_factory(Depends(lambda: ctx))))
    probe_app = FastAPI()
    probe_app.include_router(router)
    key_prefix = state_helpers.ctx_scoped_ttl_key(ctx, "swr", "probe", repr(ctx.roots))
    return TestClient(probe_app), now, key_prefix


def test_swr_route_serves_stale_value_with_true_age_and_one_refresh(monkeypatch, tmp_path):
    """Defect class: an expired value served without its age (or as fresh), a reader blocking on
    the recompute, or several stale reads starting more than one refresh."""
    import threading

    from lu_machinery.api import state_helpers

    calls: list[int] = []
    refreshing, release = threading.Event(), threading.Event()

    def factory(ctx_dependency):
        def handler(ctx=ctx_dependency):
            calls.append(len(calls) + 1)
            if len(calls) > 1:
                refreshing.set()
                assert release.wait(5)
            return {"n": len(calls)}

        return handler

    client, now, key = _swr_app(monkeypatch, tmp_path, factory)
    first = client.get("/probe")
    assert first.json() == {"n": 1}
    assert first.headers["X-Snapshot-Age-S"] == "0.000"
    assert first.headers["X-Snapshot-State"] == "fresh"

    now[0] += 25.0
    try:
        for _ in range(3):  # the refresh is held open: none of these may wait for it
            stale = client.get("/probe")
            assert stale.json() == {"n": 1}
            assert stale.headers["X-Snapshot-Age-S"] == "25.000"
            assert stale.headers["X-Snapshot-State"] == "stale"
        assert refreshing.wait(5)
    finally:
        release.set()
    # Join the one refresh flight; a second collection would fail this read.
    refreshed = state_helpers.cache_get_or_compute(key, 10.0, lambda: pytest.fail("second refresh"))
    assert refreshed == {"n": 2}
    assert calls == [1, 2]
    fresh = client.get("/probe")
    assert fresh.json() == {"n": 2}
    assert fresh.headers["X-Snapshot-Age-S"] == "0.000"


def test_swr_route_recomputes_a_dormant_value_instead_of_serving_it(monkeypatch, tmp_path):
    """Defect class: a value nobody read for longer than ttl + DEMAND_WINDOW_S handed to a
    one-shot caller (an hour-old board or task list) when a fresh computation fits the
    bounded dormant wait."""
    from lu_machinery.api import state_helpers

    calls: list[int] = []

    def factory(ctx_dependency):
        def handler(ctx=ctx_dependency):
            calls.append(1)
            return {"n": len(calls)}

        return handler

    client, now, _key = _swr_app(monkeypatch, tmp_path, factory)
    assert client.get("/probe").json() == {"n": 1}
    now[0] += 10.0 + state_helpers.DEMAND_WINDOW_S + 1.0
    dormant = client.get("/probe")
    assert dormant.json() == {"n": 2}
    assert dormant.headers["X-Snapshot-Age-S"] == "0.000"
    assert len(calls) == 2


def test_swr_route_caches_only_default_or_varied_parameters(monkeypatch, tmp_path):
    """Defect class: a filtered query answered from another filter's cache entry."""
    from fastapi import Query

    calls: list[tuple[str, str | None]] = []

    def factory(ctx_dependency):
        def handler(status: str = Query("all"), agent: str | None = Query(None), ctx=ctx_dependency):
            calls.append((status, agent))
            return {"status": status, "agent": agent, "n": len(calls)}

        return handler

    client, _now, _key = _swr_app(monkeypatch, tmp_path, factory, vary=("status",))
    assert client.get("/probe?status=done").json() == {"status": "done", "agent": None, "n": 1}
    assert client.get("/probe?status=failed").json() == {"status": "failed", "agent": None, "n": 2}
    cached = client.get("/probe?status=done")
    assert cached.json() == {"status": "done", "agent": None, "n": 1}
    assert "X-Snapshot-Age-S" in cached.headers
    # A parameter outside ``vary`` is never cached: every call runs the handler.
    for expected in (3, 4):
        direct = client.get("/probe?status=done&agent=codex")
        assert direct.json() == {"status": "done", "agent": "codex", "n": expected}
        assert "X-Snapshot-Age-S" not in direct.headers
    assert len(calls) == 4


def test_swr_route_cached_hit_needs_no_executor_for_a_new_context(tmp_path, monkeypatch):
    """Defect class: a warm snapshot lookup waits for a cache-key executor hop or uses another cache scope."""
    import asyncio
    from dataclasses import replace

    from fastapi import Response

    from lu_machinery.api.monitor_context import MonitorRuntime, fixture_context
    from lu_machinery.api.state_helpers import swr_route

    calls = []

    @swr_route("executor-saturation-probe", 60, vary=("choice",))
    def route(ctx, choice="a"):
        calls.append((ctx.roots.project_root, choice))
        return str(ctx.roots.project_root), choice

    async def exercise():
        contexts = [fixture_context(tmp_path / name) for name in ("one", "two")]
        combinations = [(contexts[0], "a"), (contexts[0], "b"), (contexts[1], "a")]
        for ctx, choice in combinations:
            assert await route(ctx=ctx, choice=choice, _swr_response=Response()) == (
                str(ctx.roots.project_root), choice
            )

        def unexpected_executor(*_args, **_kwargs):
            pytest.fail("cached route submitted work to an executor")

        with monkeypatch.context() as patched:
            patched.setattr(asyncio.get_running_loop(), "run_in_executor", unexpected_executor)
            for ctx, choice in combinations:
                # The snapshot is warm even when this runtime has never computed a route key.
                fresh_context = replace(ctx, runtime=MonitorRuntime())
                assert await route(ctx=fresh_context, choice=choice, _swr_response=Response()) == (
                    str(ctx.roots.project_root), choice
                )
        assert len(calls) == len(combinations)

    asyncio.run(exercise())


def test_overview_shows_one_honest_as_of_time_from_oldest_source_age():
    """Defect class: Monitor home fetches folded tables when healthy, fails to age readings to stale in an open tab, or breaks focus/disclosure state on refresh."""
    overview_script = _page_script("index.html", until="\nstartBrief();")
    _node(
        _DOM
        + r"""
globalThis.document = document;
const realDateNow = Date.now;
const fixedNow = Date.parse('2026-11-29T12:20:00Z');
Date.now = () => fixedNow;
const fetches = [];
const briefPayload = {
  schema_version: 'monitor-brief.v1',
  generated_at: '2026-11-29T12:20:00Z',
  lead: {kind: 'quiet', headline: 'Nothing needs you.', reason: null, target: null},
  projects: [],
  needs_answer: {source: 'owner_waits', state: 'fresh', age_s: 10, bound_s: 60, total: 0, items: [], owner_waits: {availability: 'available', items: []}},
  blocked: {source: 'coordinators,pull_requests,planning', state: 'fresh', age_s: 10, bound_s: 60,
    sources: {coordinators: {source: 'coordinators', state: 'fresh', age_s: 10, bound_s: 60, problem: false}},
    items: [], total: 0, private_count: 0, more_url: '/projects'},
  running_out: {source: 'ai_accounts', state: 'fresh', age_s: 60, bound_s: 900, items: [], total: 0, runs_out_count: 0, fine_count: 2, unknown_count: 0, more_url: '/subscriptions'},
  delivered: {source: 'milestones_history', state: 'fresh', age_s: 120, bound_s: 5400,
    sources: {milestones_history: {source: 'milestones_history', state: 'fresh', age_s: 120, bound_s: 5400}},
    items: [], total_24h: 0, private_24h_total: 0, unreadable_repositories: [], more_url: '/projects'},
  machinery: {source: 'alerts,telemetry', state: 'fresh', age_s: 10, bound_s: 60, ok: true,
    alerts: {source: 'alerts', state: 'fresh', age_s: 10, bound_s: 60, firing: 0, critical: 0, heartbeat: true, problem: false},
    failures: {source: 'telemetry', state: 'fresh', age_s: 10, bound_s: 180, failed_work: 0, reporting_faults: 0, log_complete: true, window_hours: 24},
    disk: {source: 'disk', state: 'unknown', reason: 'disk_not_cached', problem: null},
    untrusted_readings: []},
  repo_status: {source: 'pull_requests', state: 'fresh', age_s: 10, bound_s: 210, repositories: [], unattributed_workers: 0, main_ci_problem: false},
};
globalThis.fetch = async (url) => {
  fetches.push(String(url));
  return {ok: true, status: 200, headers: {get: () => null}, text: async () => JSON.stringify(briefPayload)};
};
"""
        + _machinery_js_prelude()
        + overview_script
        + r"""
(async () => {
  try {
    for (const k of ['alerts', 'coordinators', 'disk', 'tools', 'repo-status']) {
      const d = document.getElementById(`${k}-disclosure`);
      d.open = false;
      d.dataset = {foldKey: k};
    }
    await refreshBrief();
    // The account table reads the same two cached sources as Budget. No folded sections are fetched.
    assert.deepEqual(fetches, ['/api/state/pace/v1', '/api/ai-accounts/v1', '/api/monitor/brief/v1']);
    assert.equal(document.getElementById('alerts-disclosure').open, false);
    assert.match(document.getElementById('brief-blocked-content').innerHTML, /Nothing blocked/);
    assert.match(document.getElementById('brief-machinery-content').innerHTML, /healthy — 0 alerts/);

    // Without reloading, advancing wall/monotonic clock past 60s turns blocked and alerts stale.
    briefReading = {...briefReading, receivedAt: fixedNow, receivedMono: undefined, _heldElapsedS: 0};
    paintBrief(fixedNow + 70000);
    assert.match(document.getElementById('brief-blocked-age').textContent, /^Stale/);
    assert.match(document.getElementById('brief-blocked-content').innerHTML, /Stale reading/);
    assert.match(document.getElementById('brief-machinery-content').innerHTML, /Alerts stale/);

    // Direct hash link opens the folded panel and preserves manual open state across refresh.
    openFoldById('alerts');
    assert.equal(document.getElementById('alerts-disclosure').open, true);
    await refreshBrief();
    assert.equal(document.getElementById('alerts-disclosure').open, true);

    // An open tool check is read again with each brief and on manual reopen; otherwise it would show an old run as current.
    openFoldById('tools');
    const toolsDisc = document.getElementById('tools-disclosure');
    assert.equal(toolsDisc.open, true);
    const toolReads = () => fetches.filter(url => url.includes('/tool-readiness')).length;
    const readsWhenOpened = toolReads();
    assert.ok(readsWhenOpened >= 1);
    await new Promise(resolve => setImmediate(resolve));
    await refreshBrief();
    assert.equal(toolReads(), readsWhenOpened + 1);
    await new Promise(resolve => setImmediate(resolve));
    toolsDisc.open = false;
    recordFoldDisclosureToggle({target: toolsDisc});
    toolsDisc.open = true;
    recordFoldDisclosureToggle({target: toolsDisc});
    assert.equal(toolReads(), readsWhenOpened + 2);

    // Focus preservation: setHtmlStable does not clobber an element containing document.activeElement.
    const focusedChild = {};
    const target = document.getElementById('brief-delivered-content');
    target.contains = node => node === focusedChild;
    document.activeElement = focusedChild;
    const beforeFocus = target.innerHTML;
    setHtmlStable('brief-delivered-content', '<p>replaced</p>');
    assert.equal(target.innerHTML, beforeFocus);
    // A paint that focus held back is made up for when the focus is gone.
    const [heldNow, current] = [fixedNow + 3 * 5400000, briefReading];
    briefReading = {...briefReading, receivedAt: fixedNow, receivedMono: undefined, _heldElapsedS: 0};
    paintBrief(heldNow);
    assert.equal(target.innerHTML, beforeFocus);
    document.activeElement = null;
    paintBrief(heldNow);
    assert.notEqual(target.innerHTML, beforeFocus);
    // Also when the next reading is as fresh as the one shown; until then the badge does not give the old lines a new age.
    const endedNow = document.getElementById('brief-ended-content');
    const endedAge = document.getElementById('brief-ended-age');
    const reads = failed => ({...current, receivedAt: fixedNow, receivedMono: undefined, _heldElapsedS: 0, data: {...current.data,
      ended: {source: 'task_store', state: 'fresh', age_s: 5, bound_s: 90, reason: null, window_hours: 12, other_servers: [], total: 0, failed, items: []}}});
    briefReading = reads(0);
    paintBrief(fixedNow, true);
    assert.match(endedNow.innerHTML, />0<\/strong> failed/);
    endedNow.contains = node => node === focusedChild;
    document.activeElement = focusedChild;
    briefReading = reads(1);
    paintBrief(fixedNow, true);
    assert.match(endedNow.innerHTML, />0<\/strong> failed/);
    assert.match(endedAge.textContent, /older reading/);
    document.activeElement = null;
    paintBrief(fixedNow);
    assert.match(endedNow.innerHTML, />1<\/strong> failed/);
    assert.doesNotMatch(endedAge.textContent, /older reading/);
    briefReading = current;
    // Focus on the line of a fold holds nothing back, and comes back to that line.
    const fold = {tagName: 'SUMMARY', parentElement: {dataset: {subfoldKey: 'ended-items'}}};
    const ended = document.getElementById('brief-ended-content');
    const given = [];
    ended.contains = node => node === fold;
    ended.querySelector = selector => ({focus: () => given.push(selector)});
    document.activeElement = fold;
    setHtmlStable('brief-ended-content', '<p>newer</p>');
    assert.equal(ended.innerHTML, '<p>newer</p>');
    assert.deepEqual(given, ['details[data-subfold-key="ended-items"] > summary']);
    document.activeElement = null;

    // F4: async toggle after programmatic auto-open does not lock manualFoldState, so recovery re-folds,
    // and manual close of a problem stays closed until recovery.
    const alDisc = document.getElementById('alerts-disclosure');
    manualFoldState.clear();
    alDisc.open = false;
    syncFoldDisclosure('alerts', true);
    assert.equal(alDisc.open, true);
    recordFoldDisclosureToggle({target: alDisc}); // simulates browser's async toggle event
    assert.equal(manualFoldState.has('alerts'), false);
    syncFoldDisclosure('alerts', false);
    assert.equal(alDisc.open, false);
    // Manual close during active problem stays closed until recovery, then auto-opens on a new problem.
    syncFoldDisclosure('alerts', true);
    alDisc.open = false;
    recordFoldDisclosureToggle({target: alDisc});
    syncFoldDisclosure('alerts', true);
    assert.equal(alDisc.open, false);
    // F6: hash link (#alerts) opens once via openFoldById, and a later manual close stays closed across refresh
    // even while location.hash remains '#alerts'.
    globalThis.location = {hash: '#alerts'};
    openFoldById('alerts');
    assert.equal(alDisc.open, true);
    alDisc.open = false;
    recordFoldDisclosureToggle({target: alDisc});
    syncFoldDisclosure('alerts', true);
    assert.equal(alDisc.open, false);
    globalThis.location = {hash: ''};
    syncFoldDisclosure('alerts', false);
    syncFoldDisclosure('alerts', true);
    assert.equal(alDisc.open, true);

    // F3: failed 503 refresh after a good brief keeps the last good reading so the 1-second clock keeps ageing
    // badges, chips, repo-status, and sections to stale while showing the refresh error beside it.
    const origFetch = globalThis.fetch;
    try {
      const populatedBrief = {
        ...briefPayload,
        blocked: {...briefPayload.blocked, total: 3},
        delivered: {...briefPayload.delivered, total_24h: 4},
        repo_status: {source: 'pull_requests', state: 'fresh', age_s: 10, bound_s: 210, main_ci_problem: false,
          repositories: [{name: 'machinery', status: 'ok', open: 1, queued: 0, ci_red: 0, main_ci: 'success', live_workers: 2}]},
      };
      globalThis.fetch = async () => ({ok: true, status: 200, headers: {get: () => null}, text: async () => JSON.stringify(populatedBrief)});
      await refreshBrief();
      briefReading = {...briefReading, receivedAt: fixedNow, receivedMono: undefined, _heldElapsedS: 0};
      assert.match(document.getElementById('chips').innerHTML, /<b>3<\/b> blocked/);
      assert.match(document.getElementById('repo-status-content').innerHTML, /class="ok">green</);

      globalThis.fetch = async () => ({ok: false, status: 503, headers: {get: () => null}, text: async () => '{}'});
      await refreshBrief();
      assert.match(document.getElementById('last-refresh').textContent, /^Couldn't refresh,/);
      assert.equal(document.getElementById('refresh-retry').hidden, false);
      assert.match(document.getElementById('brief-machinery-content').innerHTML, /Refresh failed at/);

      // Advancing clock +2 hours ages every badge, chip, and repo-status cell to stale while keeping refresh error pinned.
      paintBrief(fixedNow + 7200000);
      assert.match(document.getElementById('last-refresh').textContent, /^Couldn't refresh,/);
      for (const ageId of ['brief-blocked-age', 'brief-limits-age', 'brief-delivered-age', 'repo-status-age']) {
        assert.match(document.getElementById(ageId).textContent, /^Stale/);
        assert.equal(document.getElementById(ageId).className, 'age bad');
      }
      assert.match(document.getElementById('chips').innerHTML, /blocked \(stale\)/);
      assert.match(document.getElementById('chips').innerHTML, /delivered \(24h, stale\)/);
      assert.match(document.getElementById('repo-status-content').innerHTML, /green \(stale\)/);
      assert.doesNotMatch(document.getElementById('repo-status-content').innerHTML, /class="ok">green</);

      // A 403 refusal clears chips, marks badges Unavailable, and applies pending error to a focused box once focus leaves.
      globalThis.fetch = async () => ({ok: false, status: 403, headers: {get: () => null}, text: async () => '{}'});
      const beforeRefuse = target.innerHTML;
      document.activeElement = focusedChild;
      await refreshBrief();
      assert.equal(document.getElementById('chips').innerHTML, '');
      for (const ageId of ['brief-blocked-age', 'brief-limits-age', 'brief-delivered-age', 'repo-status-age']) {
        assert.equal(document.getElementById(ageId).textContent, 'Unavailable');
        assert.equal(document.getElementById(ageId).className, 'age');
      }
      assert.equal(target.innerHTML, beforeRefuse);
      document.activeElement = null;
      paintBrief(fixedNow + 7201000);
      assert.match(target.innerHTML, /isn't available in this view/);
    } finally {
      globalThis.fetch = origFetch;
    }

    // Failure (503) and all-refused (403) attempt timestamps stay pinned to attemptedAt across 1-second ticks.
    document.getElementById('theme-toggle').dataset = {};
    const savedSetInterval = globalThis.setInterval;
    const intervals = [];
    globalThis.setInterval = (fn, ms) => { intervals.push({fn, ms}); return intervals.length; };
    try {
      let nowTick = Date.parse('2026-11-29T12:00:00Z');
      Date.now = () => nowTick;
      const failPanel = [{id: 'alerts', label: 'Alerts', urls: ['/api/ops/v1/alerts'], render: () => 'ok'}];
      const failRunner = Machinery.createPanelRunner({
        panels: failPanel,
        singleAsOf: true,
        fetchJson: async () => { throw new Error('/api/ops/v1/alerts: HTTP 503'); },
      });
      failRunner.start();
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(document.getElementById('last-refresh').textContent, "Couldn't refresh, last attempt 12:00:00 UTC");
      nowTick += 5000;
      intervals.find(entry => entry.ms === 1000).fn();
      assert.equal(document.getElementById('last-refresh').textContent, "Couldn't refresh, last attempt 12:00:00 UTC");

      intervals.length = 0;
      nowTick = Date.parse('2026-11-29T12:05:00Z');
      const refusedPanel = [{id: 'alerts', label: 'Alerts', urls: ['/api/ops/v1/alerts'], render: () => 'ok'}];
      const refusedRunner = Machinery.createPanelRunner({
        panels: refusedPanel,
        singleAsOf: true,
        fetchJson: async () => { throw new Error('/api/ops/v1/alerts: HTTP 403'); },
      });
      refusedRunner.start();
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(document.getElementById('last-refresh').textContent, 'Nothing is available in this view, 12:05:00 UTC');
      nowTick += 5000;
      intervals.find(entry => entry.ms === 1000).fn();
      assert.equal(document.getElementById('last-refresh').textContent, 'Nothing is available in this view, 12:05:00 UTC');
    } finally {
      globalThis.setInterval = savedSetInterval;
    }
  } finally {
    Date.now = realDateNow;
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    )


def test_home_marks_incomplete_pr_counts_beside_the_open_total():
    """The home table can silently present a page of CI and queue counts as the whole repository."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nconst FOLD_PANELS = {") + r"""
const html = renderRepoStatus({
  state: 'partial', age_s: 4, bound_s: 210,
  repositories: [{name: 'Public', status: 'ok', open: 107, missing: 7, drafts: 9, held: 3, queued: 2, ci_red: 37,
                  coverage_note: 'Showing 100 of 107 open pull requests. 7 missing. Counts incomplete.'}],
});
const visible = html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ');
assert.match(visible, /107 .*9\+ drafts.*3\+ held/);
assert.match(visible, /2\+ 37\+/);
assert.match(visible, /100 of 107.*7 missing.*incomplete/);
""")


def test_overview_projects_table_drops_unactionable_pin_column():
    """Defect class: home brief leaks private titles, hides unreadable repos, or drops/unqualifies folded Main CI and Live workers."""
    overview_script = _page_script("index.html", until="\nconst FOLD_PANELS = {")
    _node(
        _DOM
        + _machinery_js_prelude()
        + overview_script
        + r"""
const now = Date.parse('2030-01-10T00:00:00Z');
const deliveredHtml = renderBriefDelivered({
  source: 'milestones_history', state: 'partial', age_s: 120, bound_s: 5400,
  total_24h: 7, private_24h_total: 4, unreadable_repositories: ['machinery'], more_url: '/projects',
  items: [
    {kind: 'pr', project: 'Learn Ukrainian', number: 55, title: 'Shipped lesson fix', url: 'https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/55'},
  ],
}, null, now);
assert.match(deliveredHtml, /Could not read: machinery\./);
assert.match(deliveredHtml, /<strong>7<\/strong> delivered in last 24h \(4 private\) \(partial\)/);
assert.match(deliveredHtml, /<strong>Learn Ukrainian<\/strong>: Shipped lesson fix <a href="https:\/\/github\.com\/learn-ukrainian\/learn-ukrainian\.github\.io\/pull\/55">#55<\/a>/);
assert.match(deliveredHtml, /and 2 more \(\+4 private\)/);
assert.doesNotMatch(deliveredHtml, /cached \(expired\)|lu-machinery pin/);

// Folded Repository status retains default-branch Main CI and per-project Live workers (F1).
const repoFixture = {
  source: 'pull_requests', state: 'fresh', age_s: 60, bound_s: 210,
  unattributed_workers: 1,
  repositories: [
    {name: 'machinery', status: 'ok', open: 1, queued: 0, ci_red: 0, main_ci: 'failure', live_workers: 3},
    {name: 'learn-ukrainian', status: 'ok', open: 0, queued: 0, ci_red: 0, main_ci: 'success', live_workers: 1},
  ],
};
const repoHtml = renderRepoStatus(repoFixture, null, now);
assert.match(repoHtml, /<th>Main CI<\/th><th>Live workers<\/th><th>Status<\/th>/);
assert.match(repoHtml, /<td>machinery<\/td><td[^>]*>1<\/td><td[^>]*>0<\/td><td[^>]*>0<\/td><td class="bad">red<\/td><td class="num ok">3<\/td><td class="ok">ok<\/td>/);
assert.match(repoHtml, /1 live worker not counted above/);

// F4: expired, age-unknown, and unbounded PR snapshots qualify Main CI and Status as warn without hiding local Live workers.
const expiredRepoHtml = renderRepoStatus({...repoFixture, state: 'stale', age_s: 240}, null, now);
assert.match(expiredRepoHtml, /default-branch CI below may be out of date/);
assert.match(expiredRepoHtml, /<td class="warn">red \(stale\)<\/td><td class="num ok">3<\/td><td class="warn">stale \(4 min old\)<\/td>/);
assert.match(expiredRepoHtml, /<td class="warn">green \(stale\)<\/td><td class="num ok">1<\/td><td class="warn">stale \(4 min old\)<\/td>/);
assert.doesNotMatch(expiredRepoHtml, /class="ok">green<|class="ok">ok</);

for (const [patch, label] of [[{state: 'unknown', age_s: null}, 'age unknown'], [{state: 'partial', age_s: 60, bound_s: null}, 'freshness unknown']]) {
  const unqualified = renderRepoStatus({...repoFixture, ...patch}, null, now);
  assert.match(unqualified, new RegExp(`<td class="warn">green \\(${label}\\)<\\/td><td class="num ok">1<\\/td><td class="warn">${label}<\\/td>`));
  assert.doesNotMatch(unqualified, /class="ok">green<|class="ok">ok</);
}
"""
    )


_PROJECTS_FIXTURE = r"""
const now = Date.parse('2030-01-10T00:00:00Z');
const slug = 'agentic-machinery/machinery';
const issue = (number, title) => ({number, title, url: `https://github.com/${slug}/issues/${number}`, labels: []});
const ms = {
  status: 'ok', age_seconds: 60, stale: false,
  repositories: [{
    key: 'machinery', name: 'machinery', repository: slug, private: false, status: 'ok', stale: false, age_seconds: 60,
    milestones: [
      {number: 20, title: 'Stabilize', due_on: null, open_issues: 3, closed_issues: 5, issues_status: 'ok',
       issues: [issue(11, 'Blocked work'), issue(12, 'Ready work'), issue(13, 'No dependency line')]},
      {number: 21, title: 'Finished goal', due_on: null, open_issues: 0, closed_issues: 1, issues_status: 'ok', issues: []},
    ],
  }],
};
const planningWith = dependencyUnknown => ({issues: {
  status: 'ok', workers: 'ok', age_s: 30,
  coverage: {repositories_read: 1, repositories_total: 1, open_issues: 4, dependency_unknown: dependencyUnknown,
             private_open_issues: 0, ready: 1, scope_unknown: 1, blocked: 1},
  blockers: [{ref: `${slug}#9`, direct: 1, total: 2, created_at: '2030-01-01T00:00:00Z'}],
  ready: [{ref: `${slug}#12`, path_status: 'scope_unknown'}],
  ready_now: [],
  blocked: [{ref: `${slug}#11`, blocked_by: [`${slug}#9`], private_blockers: 0}],
}});
const fresh = milestoneFreshness(ms, null, now);
"""


def _projects_script() -> str:
    return _DOM + _machinery_js_prelude() + _page_script("projects.html", until="\nlet planningGeneration = 0;") + _PROJECTS_FIXTURE


def test_projects_goal_counts_do_not_depend_on_fleet_wide_dependency_coverage():
    """Defect class: a goal's open and blocked counts are hidden as 'count unknown' because other issues fleet-wide lack dependency lines."""
    _node(_projects_script() + r"""
const plan = analyzePlanning(planningWith(40), null, now);
const html = renderProjectsOverview(ms, plan, now, null, fresh).html;
assert.doesNotMatch(html, /count unknown|Blocker count unknown/);
assert.match(html, /Open issues \(3\)/);
assert.match(html, /1 open issue has unresolved dependencies; blocked and ready counts are lower bounds\./);
assert.match(html, /<span class="bad">at least 1 blocked<\/span>/);
assert.match(html, /<h4>Blocked \(at least 1\)<\/h4>/);
assert.match(html, /<h4>Other open \(2 listed\)<\/h4>/);
assert.match(html, /1 of 1 issue closed\.<\/span><\/div><div class="goal-meta"><span class="ok">No blockers<\/span>/);
""")


def test_projects_blocked_issue_is_not_labelled_as_a_blocker():
    """Defect class: a blocked issue is labelled 'Open blocker' or 'known blocker', inverting who blocks whom."""
    _node(_projects_script() + r"""
const html = renderProjectsOverview(ms, analyzePlanning(planningWith(40), null, now), now, null, fresh).html;
assert.doesNotMatch(html, /Open blocker|known blocker/);
assert.match(html, /<li data-detail-key="[^"]+">Blocked work \(<a href="[^"]+\/issues\/11">#11<\/a>\) <span class="bad">blocked<\/span> by <a href="[^"]+\/issues\/9">#9<\/a>/);
""")


def test_projects_known_floor_counts_are_not_shown_as_unknown():
    """Defect class: known lower-bound counts (impact, blocked chip, scope gaps) render as 'unknown' when dependency coverage is incomplete."""
    _node(_projects_script() + r"""
const partial = analyzePlanning(planningWith(40), null, now);
const top = renderTopBlockers(partial, ms, now);
assert.match(top, /at least 2 dependent issues \(at least 1 direct\)/);
assert.match(top, /40 open issues have unresolved dependencies.*lower bounds\./);
const complete = analyzePlanning(planningWith(0), null, now);
assert.match(renderTopBlockers(complete, ms, now), /2 dependent issues \(1 direct\)/);
const chips = renderProjectChips({projects: ms, planning: planningWith(40)}, now, null, null, {plan: partial, fresh});
assert.match(chips, /<b>1\+<\/b> blocked \(incomplete\)/);
const ready = renderReadyNow(partial, ms);
assert.match(ready, /at least 1<\/strong> ready/);
assert.match(ready, /no comparable scope paths/);
assert.match(ready, /40 open issues have unresolved dependencies/);
// The blocked chip counts planning rows: stale milestones do not turn an exact planning count into a floor.
const staleMs = {...ms, stale: true};
const exactChips = renderProjectChips({projects: staleMs, planning: planningWith(0)}, now, null, null,
  {plan: complete, fresh: milestoneFreshness(staleMs, null, now)});
assert.match(exactChips, /<b>1<\/b> blocked</);
assert.doesNotMatch(ready, /Some ready cards|the rest are unknown/);
assert.equal(privateBlockersText(2, partial), "+2 private");
assert.equal(privateBlockersText(null, partial), "private blockers unknown");
""")


def _overview_script() -> str:
    return _DOM + _machinery_js_prelude() + _page_script("index.html", until="\nconst FOLD_PANELS = {")


def test_overview_goal_blocked_count_does_not_depend_on_fleet_wide_dependency_coverage():
    """Defect class: home brief Blocked section drops 'and N more', shows 'Nothing blocked' on partial coverage, or mislabels blocked items."""
    _node(_overview_script() + r"""
const items = Array.from({length: 6}, (_, idx) => ({
  kind: 'pr', project_name: 'Machinery', title: `Blocked PR ${idx + 1}`, ref_label: `#${idx + 10}`,
  detail: 'checks failed', who: 'PR author', url: `https://github.com/agentic-machinery/machinery/pull/${idx + 10}`,
}));
const html = renderBriefBlocked({
  source: 'coordinators,pull_requests,planning', state: 'fresh', age_s: 20, bound_s: 60,
  items, total: 8, private_count: 2, more_url: '/projects',
});
assert.match(html, /Blocked PR 1 <a href="https:\/\/github\.com\/agentic-machinery\/machinery\/pull\/10">#10<\/a> — checks failed/);
assert.doesNotMatch(html, /Blocked PR 6/);
assert.match(html, /and 3 more \(2 private\)/);
assert.doesNotMatch(html, /known blocker/);
const partialEmpty = renderBriefBlocked({
  source: 'coordinators,pull_requests,planning', state: 'partial', age_s: 20, bound_s: 60, reason: 'planning_unknown',
  items: [], total: 0, private_count: 0,
});
assert.match(partialEmpty, /No blocked work in readable sources\./);
assert.doesNotMatch(partialEmpty, /Nothing blocked\./);

// Brief owners summary surfaces unknown owners in warning tone (never false '0 working') and marks stale readings.
const unkOnly = renderBriefOwners({
  state: 'fresh', age_s: 5, bound_s: 300,
  owners: {working: 0, waiting: 0, attention: 0, unowned: 0, resting: 0, unknown: 7, total: 7},
});
assert.match(unkOnly, /<strong class="warn">7<\/strong> unknown/);
assert.doesNotMatch(unkOnly, /0<\/strong> working/);
const staleMixed = renderBriefOwners({
  state: 'stale', age_s: 400, bound_s: 300,
  owners: {working: 2, waiting: 0, attention: 1, unowned: 0, resting: 0, unknown: 3, total: 6},
});
assert.match(staleMixed, /<strong>2<\/strong> working.*<strong class="warn">3<\/strong> unknown.*\(stale\)/);
""")


def test_overview_blocked_issue_is_not_labelled_as_a_blocker():
    """Defect class: home mounts a duplicate /api/state/owner-waits/v1 poll or fails to show/expire the zero-decision lead,
    or an old reading warns although nothing waits, or stays silent although something does."""
    _node(r"""
const assert = require('node:assert/strict');
const calls = [];
let inserted = null;
const main = {insertBefore(node) { inserted = node; }, firstChild: null};
const elements = new Map();
const makeEl = (tag) => {
  const children = new Map();
  const el = {
    tagName: tag.toUpperCase(), id: '', className: '', innerHTML: '', textContent: '', hidden: false,
    attributes: {}, dataset: {},
    setAttribute(k, v) { this.attributes[k] = v; },
    getAttribute(k) { return this.attributes[k] ?? null; },
    querySelector(sel) {
      if (!children.has(sel)) children.set(sel, makeEl('div'));
      return children.get(sel);
    },
    querySelectorAll() { return []; },
    contains() { return false; },
    classList: {toggle() {}, add() {}, remove() {}},
  };
  return el;
};
globalThis.location = {hash: ''};
globalThis.window = {addEventListener() {}};
globalThis.document = {
  body: {hasAttribute: name => name === 'data-monitor-home'},
  querySelector: sel => sel === 'main' ? main : null,
  querySelectorAll: () => [],
  getElementById: id => elements.get(id) || null,
  createElement: tag => makeEl(tag),
};
""" + _machinery_js_prelude() + r"""
const now = Date.parse('2030-01-10T00:00:00Z');
const savedNow = Date.now;
Date.now = () => now;
const savedSetInterval = globalThis.setInterval;
const ticks = [];
globalThis.setInterval = (fn, ms) => { ticks.push({fn, ms}); return ticks.length; };
try {
  const controller = Machinery.mountOwnerWaits(async (url) => { calls.push(url); return {}; }, {external: true});
  assert.equal(calls.length, 0, 'external mode must not fetch /api/state/owner-waits/v1');
  Machinery.updateOwnerWaitsFromBrief({
    data: {
      response_schema_version: 'owner_waits.v1', availability: 'available',
      observed_at: new Date(now - 10000).toISOString(), as_of: new Date(now).toISOString(),
      total: 0, items: [],
    },
    ageHeader: '10', boundHeader: '60', dateHeader: new Date(now).toUTCString(), state: 'fresh', receivedAt: now,
  }, {kind: 'limit', headline: 'Running out: Codex a (Weekly) runs out before reset', target: '/subscriptions'});
  const leadEl = inserted.querySelector('.owner-waits-lead');
  const statusEl = inserted.querySelector('.owner-waits-state');
  assert.match(leadEl.innerHTML, /Running out: Codex a \(Weekly\) runs out before reset/);
  assert.match(leadEl.innerHTML, /href="\/subscriptions"/);
  // Once the owner-waits reading expires without a reload, the zero-decision lead is withdrawn.
  Date.now = () => now + 70000;
  ticks.find(t => t.ms === 1000).fn();
  // An old reading of an empty list warns nobody; its age stays.
  assert.equal(statusEl.textContent, '');
  assert.match(inserted.querySelector('.owner-waits-age').textContent, /Source observed 1 min/);
  assert.doesNotMatch(leadEl.innerHTML, /Running out: Codex a/);
  // With somebody waiting, the same old reading still warns.
  leadEl.querySelector('.owner-wait-meta').insertAdjacentHTML = () => {};
  Date.now = () => now;
  Machinery.updateOwnerWaitsFromBrief({
    data: {
      response_schema_version: 'owner_waits.v1', availability: 'available', as_of: new Date(now).toISOString(), total: 1,
      items: [{id: 'C-0001', lane: 'infra', what: 'Approve the plan', since: new Date(now - 60000).toISOString(),
        blocks: {items: [], public: [], private_count: 0}, resolved_at: null}],
    },
    ageHeader: '10', boundHeader: '60', dateHeader: new Date(now).toUTCString(), state: 'fresh', receivedAt: now,
  });
  Date.now = () => now + 70000;
  ticks.find(t => t.ms === 1000).fn();
  assert.match(statusEl.textContent, /Owner waits are stale.*Showing the last confirmed waits/);
} finally {
  Date.now = savedNow;
  globalThis.setInterval = savedSetInterval;
}
""")


def test_slice3_gemini_labels_unknown_vs_zero_disk_collapse_and_pr_priority():
    """Defect class: dashboards print raw 'AGY' labels or misattribute unspecified Gemini accounts,
    coerce missing counts to 0 on routing/comms/retros/pull-requests, drop healthy disk open state on
    refresh, bypass PR filters for private repos or omit unknown summary counters on outage, or leave
    failing PRs unsorted below drafts."""
    dashboards = machinery_path("api/dashboards")
    fleet_html = (dashboards / "fleet.html").read_text(encoding="utf-8")
    assert 'href="/model-stats#token-use"' in fleet_html

    cell_helpers = r"""
function stripTags(s) { return String(s).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim(); }
function labelledCells(fragment, label) {
  const out = [];
  for (const m of fragment.matchAll(/<td\b([^>]*)>([\s\S]*?)<\/td>/g)) {
    const lbl = m[1].match(/\bdata-label="([^"]*)"/);
    if (lbl && lbl[1] === label) out.push(stripTags(m[2]));
  }
  return out;
}
function tableRows(fragment) {
  const rows = [];
  for (const rm of fragment.matchAll(/<tr\b[^>]*>([\s\S]*?)<\/tr>/g)) {
    const cells = [...rm[1].matchAll(/<td\b[^>]*>([\s\S]*?)<\/td>/g)].map(cm => stripTags(cm[1]));
    if (cells.length) rows.push(cells);
  }
  return rows;
}
"""

    # Shared Gemini naming + account a/b mapping + Overview healthy/unhealthy disk disclosure.
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nconst FOLD_PANELS = {") + cell_helpers + r"""
assert.equal(Machinery.displayAgent('agy'), 'Gemini');
assert.equal(Machinery.displayAgent('codex'), 'codex');
assert.equal(Machinery.poolDisplayLabel('agy:gemini'), 'Gemini account a (Gemini)');
assert.equal(Machinery.poolDisplayLabel('agy:claude_gpt:b'), 'Gemini account b (Claude/GPT)');
assert.equal(Machinery.taskAccountPool({agent: 'agy', agy_account: 'b', model: 'claude-opus-5-5'}), 'Gemini account b (Claude/GPT)');
assert.equal(Machinery.taskAccountPool({agent: 'agy', agy_account: 'a', model: 'gemini-4-neon'}), 'Gemini account a (Gemini)');
assert.equal(Machinery.taskAccountPool({agent: 'agy', model: 'gemini-4-neon'}), 'Gemini (unspecified account)');
assert.equal(Machinery.taskAccountPool({agent: 'agy', model: 'claude-opus-5-5'}), 'Gemini (Claude/GPT, unspecified account)');

const healthyPayload = {
  status: 'ok',
  servers: [{
    server: 'server-a', status: 'ok', census_age_s: 60,
    filesystems: [{filesystem: '/data', used_bytes: 10e9, size_bytes: 100e9, unmeasured_bytes: 0, unmeasured_share: 0,
      complete: true, tolerance: 0.05, categories: [{category: 'logs', bytes: 1e9, share: 0.1, change_7d_bytes: 0, oldest_item_age_s: 3600, retention_days: 7, over_limit_bytes: 0, complete: true}]}],
  }],
};
const healthyDisk = renderDisk(healthyPayload);
assert.match(healthyDisk, /<details\b[^>]*>/);
assert.doesNotMatch(healthyDisk, /<details\b[^>]*\bopen\b/);
assert.match(stripTags(healthyDisk), /Category breakdown \(1 category\)/);

// Recovery sequence 1 (F4): stale auto-open collapses again when a healthy reading arrives with no user click.
const stalePayload = {
  status: 'ok',
  servers: [{...healthyPayload.servers[0], status: 'stale'}],
};
assert.match(renderDisk(stalePayload), /<details\b[^>]*\bopen\b/);
// Browser toggle matching rendered data-rendered-state="1" is ignored (not a user choice).
recordDiskDisclosureToggle({
  target: {tagName: 'DETAILS', open: true, closest: sel => sel === '#disk-content', dataset: {diskKey: 'server-a::/data', diskProblem: '1', renderedState: '1'}},
});
assert.doesNotMatch(renderDisk(healthyPayload), /<details\b[^>]*\bopen\b/);

// Recovery sequence 2 (F4 + F16): manually opened healthy disclosure survives a transient outage,
// closing it clears the manual-open override, and an immediate stale reading auto-expands.
const userEl = {tagName: 'DETAILS', open: true, closest: sel => sel === '#disk-content', dataset: {diskKey: 'server-a::/data', diskProblem: '0', renderedState: '0'}};
recordDiskDisclosureToggle({target: userEl});
assert.match(renderDisk({status: 'unknown', reason_code: 'disk_census_unavailable'}), /Unknown/);
assert.match(renderDisk(healthyPayload), /<details\b[^>]*\bopen\b/);
userEl.open = false;
recordDiskDisclosureToggle({target: userEl});
assert.match(renderDisk(stalePayload), /<details\b[^>]*\bopen\b/);

// Recovery sequence 3 (F15): manually closing an auto-expanded stale disclosure keeps it closed across stale refreshes and outages,
// while recovering to healthy clears the manual-close override so a future problem auto-expands again.
const staleCloseEl = {tagName: 'DETAILS', open: false, closest: sel => sel === '#disk-content', dataset: {diskKey: 'server-a::/data', diskProblem: '1', renderedState: '1'}};
recordDiskDisclosureToggle({target: staleCloseEl});
assert.doesNotMatch(renderDisk(stalePayload), /<details\b[^>]*\bopen\b/);
assert.match(renderDisk({status: 'unknown', reason_code: 'disk_census_unavailable'}), /Unknown/);
assert.doesNotMatch(renderDisk(stalePayload), /<details\b[^>]*\bopen\b/);
assert.doesNotMatch(renderDisk(healthyPayload), /<details\b[^>]*\bopen\b/);
assert.match(renderDisk(stalePayload), /<details\b[^>]*\bopen\b/);

const problemDisk = renderDisk({
  status: 'ok',
  servers: [{
    server: 'server-a', status: 'ok', census_age_s: 60,
    filesystems: [{filesystem: '/data', used_bytes: 90e9, size_bytes: 100e9, unmeasured_bytes: 0, unmeasured_share: 0,
      complete: true, tolerance: 0.05, categories: [{category: 'logs', bytes: 50e9, share: 0.55, change_7d_bytes: 10e9, oldest_item_age_s: 3600, retention_days: 7, over_limit_bytes: 5e9, complete: true}]}],
  }],
});
assert.match(problemDisk, /<details\b[^>]*\bopen\b/);
assert.match(stripTags(problemDisk), /1 category over limit/);
""")

    # Routing: Gemini pool labels, unspecified-account preservation (F14) fed from real _routing_decision,
    # and missing counts stay unknown (never 0).
    from datetime import UTC, datetime

    from lu_machinery.api import runtime_router

    now = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
    routing_rows = [
        runtime_router._routing_decision(
            {"task_id": "t-unlabelled", "agent": "agy", "model": "gemini-4-neon", "mode": "workspace-write",
             "status": "done", "started_at": "2026-12-11T09:50:00Z"},
            now=now,
        ),
        runtime_router._routing_decision(
            {"task_id": "t-explicit-a", "agent": "agy", "agy_account": "a", "model": "gemini-4-neon", "mode": "workspace-write",
             "status": "done", "started_at": "2026-12-11T09:51:00Z"},
            now=now,
        ),
        runtime_router._routing_decision(
            {"task_id": "t-unlabelled-cg", "agent": "agy", "model": "claude-opus-5-5", "mode": "workspace-write",
             "status": "done", "started_at": "2026-12-11T09:52:00Z"},
            now=now,
        ),
        runtime_router._routing_decision(
            {"task_id": "t-explicit-b", "agent": "agy", "agy_account": "b", "model": "claude-opus-5-5", "mode": "workspace-write",
             "status": "done", "started_at": "2026-12-11T09:53:00Z"},
            now=now,
        ),
    ]
    assert all(row is not None for row in routing_rows)
    routing_brief_counts = runtime_router._routing_lane_counts(routing_rows)

    _node(
        _DOM
        + _machinery_js_prelude()
        + _page_script("routing.html", until="\nfunction paintAges(")
        + cell_helpers
        + f"const projectedRoutingRows = {json.dumps(routing_rows)};\n"
        + f"const projectedBriefCounts = {json.dumps(routing_brief_counts)};\n"
        + r"""
const flowHtml = renderFlow({
  recent: {
    status: 'ok', as_of: '2026-12-11T10:00:00Z', window_s: 86400, total: null,
    counts: {
      brief: {total: null, live: null, by_pool: {'agy:gemini': 4, 'agy:claude_gpt:b': 2}, admission: {}},
      resolver: {total: 1, live: 0, by_pool: null, admission: {admitted: 1}},
    },
  },
});
const flowText = stripTags(flowHtml);
assert.match(flowText, /Gemini account a \(Gemini\) 4/);
assert.match(flowText, /Gemini account b \(Claude\/GPT\) 2/);
assert.match(flowText, /unknown dispatches/);
assert.match(flowText, /unknown deferred/);
assert.match(flowText, /unknown refused/);
assert.match(flowText, /unknown decisions started/);

// F14: unlabelled AGY records (account_by: single_account) keep unspecified account in both rows and flow counts.
const unlabelledRowText = stripTags(decisionRow(projectedRoutingRows[0]).join(' '));
assert.match(unlabelledRowText, /on Gemini \(unspecified account\)/);
assert.doesNotMatch(unlabelledRowText, /Gemini account a/);
const explicitARowText = stripTags(decisionRow(projectedRoutingRows[1]).join(' '));
assert.match(explicitARowText, /on Gemini account a \(Gemini\)/);
const unlabelledCgRowText = stripTags(decisionRow(projectedRoutingRows[2]).join(' '));
assert.match(unlabelledCgRowText, /on Gemini \(Claude\/GPT, unspecified account\)/);
assert.doesNotMatch(unlabelledCgRowText, /Gemini account a/);
const explicitBRowText = stripTags(decisionRow(projectedRoutingRows[3]).join(' '));
assert.match(explicitBRowText, /on Gemini account b \(Claude\/GPT\)/);

const liveFlowText = stripTags(renderFlow({
  recent: {
    status: 'ok', as_of: '2026-12-11T10:00:00Z', window_s: 86400, total: projectedRoutingRows.length,
    counts: {brief: projectedBriefCounts, resolver: {total: 0, live: 0, by_pool: {}, admission: {}}},
    decisions: projectedRoutingRows,
  },
}));
assert.match(liveFlowText, /Gemini \(unspecified account\) 1/);
assert.match(liveFlowText, /Gemini account a \(Gemini\) 1/);
assert.match(liveFlowText, /Gemini \(Claude\/GPT, unspecified account\) 1/);
assert.match(liveFlowText, /Gemini account b \(Claude\/GPT\) 1/);
""")

    # Fleet: Gemini display in workers fed by real delegate_router projection + missing comms window renders '?' (never 0).
    from pathlib import Path

    from lu_machinery.api import delegate_router

    projected_active = delegate_router._panel_tasks(
        {
            "total": 2,
            "tasks": [
                delegate_router._task_summary(
                    Path("t1.json"),
                    {"task_id": "t1", "agent": "agy", "agy_account": "b", "model": "claude-opus-5-5", "status": "running"},
                ),
                delegate_router._task_summary(
                    Path("t2.json"),
                    {"task_id": "t2", "agent": "agy", "model": "gemini-4-neon", "status": "running"},
                ),
                delegate_router._task_summary(
                    Path("t3.json"),
                    {"task_id": "t3", "agent": "agy", "agy_account": "unexpected-evil", "model": "gemini-4-neon", "status": "running"},
                ),
            ],
        }
    )
    assert [t["agy_account"] for t in projected_active["tasks"]] == ["b", None, None]

    _node(
        _DOM
        + _machinery_js_prelude()
        + _page_script("fleet.html", until="\nconst PANELS = [")
        + cell_helpers
        + f"const projectedActive = {json.dumps(projected_active)};\n"
        + r"""
const wHtml = renderWorkers(
  {hosts: [{host_id: 'worker-a', freshness: 'fresh', workers_status: 'reported', workers: [
    {id: 't1', agent: 'agy', kind: 'delegate', source: 'delegate', state: 'live', age_s: 30},
    {id: 't2', agent: 'agy', kind: 'delegate', source: 'delegate', state: 'live', age_s: 20},
  ]}]},
  projectedActive,
  'fresh',
  null,
);
assert.deepEqual(labelledCells(wHtml, 'Agent'), ['Gemini', 'Gemini']);
assert.deepEqual(labelledCells(wHtml, 'Account'), ['Gemini account b (Claude/GPT)', 'Gemini (unspecified account)']);

const commsHtml = renderComms({
  store: {reachable: true}, source: 'authority', deliveries: {queued: 0}, jobs: {queued: 0},
  failure_windows: {'7d': {dead_letters: {total: 2, by_recipient: {cto: 2}}, failed_deliveries: {total: 0, by_recipient: {}}, failed_jobs: {total: 0, by_recipient: {}}}},
  failure_lifetime: {dead_letters: 2, failed_deliveries: 0, failed_jobs: 0},
});
const ctoRow = tableRows(commsHtml).find(cells => cells[0] === 'cto');
assert.ok(ctoRow, 'expected cto recipient row in comms table');
assert.equal(ctoRow[2], '?');
assert.equal(ctoRow[3], '2');
""")

    # Pull requests: summary strip + CI red sorted ahead of queued ahead of ready ahead of draft + filter works.
    _node(_DOM + _machinery_js_prelude() + _page_script("pull-requests.html", until="\nconst PANELS = [") + cell_helpers + r"""
const prsData = {
  status: 'ok',
  repositories: [{
    name: 'machinery', private: false, status: 'ok', open_total: 4,
    pull_requests: [
      {number: 10, title: 'Draft PR', draft: true, ci: 'success', review: 'none', queue: null},
      {number: 11, title: 'Ready PR', draft: false, ci: 'success', review: 'none', queue: null},
      {number: 12, title: 'Queued PR', draft: false, ci: 'success', review: 'success', queue: {position: 1, state: 'queued'}},
      {number: 13, title: 'Red CI PR', draft: false, ci: 'failure', review: 'none', queue: null},
    ],
  }],
};
const allHtml = renderPrs(prsData, 'fresh', 'all');
const allText = stripTags(allHtml);
assert.match(allText, /\b4 open\b/);
assert.match(allText, /\b1 CI red\b/);
assert.match(allText, /\b1 queued\b/);
assert.ok(allHtml.indexOf('#13') < allHtml.indexOf('#12'));
assert.ok(allHtml.indexOf('#12') < allHtml.indexOf('#11'));
assert.ok(allHtml.indexOf('#11') < allHtml.indexOf('#10'));
const redHtml = renderPrs(prsData, 'fresh', 'red');
assert.match(redHtml, /#13/);
assert.doesNotMatch(redHtml, /#12|#11|#10/);

// Private repositories respect PR filter pills without leaking identities (F2),
// and qualify the empty-match message when the row list is truncated (F9).
const privateOnlyGreen = {
  status: 'ok',
  repositories: [{
    name: 'private-repo', private: true, status: 'ok', open_total: 1,
    pull_requests: [{number: null, title: null, draft: false, ci: 'success', review: 'none', queue: null}],
  }],
};
const privateRedHtml = renderPrs(privateOnlyGreen, 'fresh', 'red');
assert.match(stripTags(privateRedHtml), /No open PRs match this filter\./);
assert.doesNotMatch(stripTags(privateRedHtml), /1 green/);

const truncatedPrivateGreen = {
  status: 'ok',
  repositories: [{
    name: 'private-repo', private: true, status: 'ok', open_total: 51,
    pull_requests: [{number: null, title: null, draft: false, ci: 'success', review: 'none', queue: null}],
  }],
};
const truncPrivateRedText = stripTags(renderPrs(truncatedPrivateGreen, 'fresh', 'red'));
assert.match(truncPrivateRedText, /Showing newest 1 of 51 open PRs\./);
assert.match(truncPrivateRedText, /No returned PRs match this filter\./);
assert.doesNotMatch(truncPrivateRedText, /No open PRs match this filter\./);

// Outage paths through renderPrs still display unknown summary counters (never 0+) (F3).
for (const outage of [
  {status: 'unknown', reason: 'github_unavailable', repositories: []},
  {status: 'ok', repositories: [{name: 'machinery', private: false, status: 'unknown', reason: 'timeout'}]},
]) {
  const outText = stripTags(renderPrs(outage, 'unavailable', 'all'));
  assert.match(outText, /\bunknown open\b/);
  assert.match(outText, /\bunknown CI red\b/);
  assert.match(outText, /\bunknown queued\b/);
  assert.match(outText, /\bunknown waiting review\b/);
  assert.doesNotMatch(outText, /\b0\+/);
}

// Truncated row list keeps exact open_total while marking status breakdowns with '+' (F8).
const truncatedPrs = {
  status: 'ok',
  repositories: [{
    name: 'machinery', private: false, status: 'ok', open_total: 53,
    pull_requests: [{number: 99, title: 'Red', draft: false, ci: 'failure', review: 'none', queue: null}],
  }],
};
const truncText = stripTags(renderPrs(truncatedPrs, 'fresh', 'all'));
assert.match(truncText, /\b53 open\b/);
assert.doesNotMatch(truncText, /\b53\+ open\b/);
assert.match(truncText, /\b1\+ CI red\b/);
""")

    # Retros: missing documents renders unknown (never 0 or empty) in both overview and detail.
    _node(_DOM + _machinery_js_prelude() + _page_script("retros.html", until="\nconst PANELS = [") + cell_helpers + r"""
const retrosHtml = renderRetros({
  status: 'ok',
  statuses: ['done'],
  retros: [{date: '2026-12-08', documents: null, decisions: {status: 'ok', total: 1, summary: {done: 1}}}],
});
const retroRows = tableRows(retrosHtml);
assert.equal(retroRows.length, 1);
assert.equal(retroRows[0][1], 'unknown');
assert.match(stripTags(renderDocuments({date: '2026-12-08', documents: null})), /Documents list is unknown/);
""")


def test_subscriptions_page_consolidates_tables_drops_clutter_and_uses_gemini_labels():
    """Defect class: subscriptions.html duplicates Burn Plan + Subscriptions in two tables, prints raw AGY
    labels or paused-SubQ/catalog clutter, or leaks stale pool targets/verdicts into the unified rows."""
    dashboards = machinery_path("api/dashboards")
    subs_html = (dashboards / "subscriptions.html").read_text(encoding="utf-8")
    assert "SubQ credit balance" not in subs_html
    assert "Current catalog models" not in subs_html
    assert 'href="/ai-accounts"' in subs_html

    _node(
        _DOM
        + _machinery_js_prelude()
        + _page_script("subscriptions.html", until="\nconst PANELS = [")
        + r"""
Date.now = () => Date.parse('2030-01-01T12:00:00Z');
function stripTags(s) { return String(s).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim(); }
const freshRow = (account, pool, extra = {}) => ({
  account, pool, reading: {status: 'fresh', age_s: 45, read_at: '2030-01-01T11:59:15Z'},
  used_pct: 36, target_used_pct: 40, resets_at: '2030-01-05T00:00:00Z',
  verdict: 'ok', in_flight: 2, ...extra,
});
const pace = {state: 'partial', bound_s: 900, accounts: [
  freshRow('Codex a', 'codex:a', {reset_credits: {status: 'ok', available_count: 1, expires_at: ['2030-01-06T00:00:00Z']}}),
  freshRow('AGY Gemini', 'agy:gemini'), freshRow('AGY b Gemini', 'agy:gemini:b'),
  freshRow('AGY Claude/GPT', 'agy:claude_gpt', {plan_problem: 'other_window'}),
  freshRow('AGY b Claude/GPT', 'agy:claude_gpt:b'),
]};
const budget = {diagnostics: {stale: false}, unattributed_in_flight: 1, pools: {}, api_accounts: {}};
const subs = {providers: []};
const logins = {state: 'ok', accounts: []};
const show = (pace, limits = null, routing = budget) => {
  const reading = {ageHeader: '0', receivedAt: Date.now()};
  const table = Machinery.renderPaceTable(pace, reading, Date.now(), limits, reading);
  return table + renderUsage(subs, routing, logins, limits, Date.now(), pace);
};
function claudeSession(extra) {
  const account = freshRow("Claude b", "claude:b", extra);
  const html = show({...pace, accounts: [account]});
  const rows = [...html.matchAll(/<tr\b[^>]*>([\s\S]*?)<\/tr>/g)].map(m => stripTags(m[1]));
  return rows.find(r => r.startsWith("Claude b")) || "";
}
const omitted = {status: "unknown", reason: "not_reported"};
assert.match(claudeSession({five_hour: omitted}), /not reported/);
assert.match(claudeSession({five_hour: {status: "ok", used_pct: 100}}), /0% left reset unknown/);
const aged = claudeSession({reading: {status: "stale", age_s: 901}, five_hour: omitted});
assert.match(aged, /stale/i);
assert.doesNotMatch(aged, /not reported/);
const html = show(pace);
const plain = stripTags(html);

// Only one subscription table, unfolded at the top (no <details> around it), no duplicate Burn Plan table.
assert.doesNotMatch(html, /id="subs-accounts-detail"/);
const tables = [...html.matchAll(/<table\b[^>]*>([\s\S]*?)<\/table>/g)].map(m => stripTags(m[1]));
assert.equal(tables.filter(t => t.includes('Weekly left')).length, 1);
assert.equal(tables.filter(t => t.includes('Weekly: actual vs target')).length, 0);
assert.doesNotMatch(plain, /Burn plan: each pool/);
assert.doesNotMatch(plain, /Current catalog models/);
assert.doesNotMatch(plain, /\bAGY\b/);

// Plain Gemini account a/b labels + shared target (should be left), in-flight, and drain-plan note.
assert.match(plain, /Gemini account a \(Gemini\)/);
assert.match(plain, /Gemini account b \(Gemini\)/);
assert.match(plain, /Gemini account a \(Claude\/GPT\)/);
assert.match(plain, /Gemini account b \(Claude\/GPT\)/);
assert.match(plain, /should be 60%/);
assert.match(plain, /plan is for another week/);
assert.match(plain, /1 running task\(s\) recorded no subscription account/);

// A stale budget cannot override a fresh pace reading. The account snapshot has its own age.
const staleBudgetHtml = show(pace, null, {...budget, diagnostics: {stale: true}});
assert.match(staleBudgetHtml, /Stale routing budget/);
assert.match(staleBudgetHtml, /should be 60%/);
const stalePlain = stripTags(show({...pace, state: 'stale'}));
assert.match(stalePlain, /reading is stale/);
assert.doesNotMatch(stalePlain, /should be 60%|2030-01-06T00:00:00Z/);
const mixedPace = {...pace, accounts: [
  {...pace.accounts[0], reading: {status:'stale', age_s: 901}},
  freshRow('Codex b', 'codex:b', {verdict:'too_fast', target_used_pct: 31.4, burn_pp_per_h: 0.3,
    required_burn_pp_per_h: 0.6, word: 'empty 36 hours too early', word_kind: 'too_fast'}),
]};
const mixedHtml = show(mixedPace);
const rowByAccount = (fragment, acct) => {
  const rows = [...fragment.matchAll(/<tr\b[^>]*>([\s\S]*?)<\/tr>/g)].map(m => stripTags(m[1]));
  return rows.find(r => r.startsWith(acct));
};
const staleCodexA = rowByAccount(mixedHtml, 'Codex a');
assert.ok(staleCodexA, 'expected Codex a row');
assert.match(staleCodexA, /reading is stale/);
assert.doesNotMatch(staleCodexA, /2030-01-02T12:00:00Z/);
assert.doesNotMatch(staleCodexA, /should be 60%/);

const freshCodexB = rowByAccount(mixedHtml, 'Codex b');
assert.ok(freshCodexB, 'expected Codex b row');
assert.match(freshCodexB, /should be 69%/);
assert.match(freshCodexB, /0\.30 pp\/h need 0\.60 pp\/h/);
assert.match(freshCodexB, /▲ Empty 36 hours too early/);

// A missing pace snapshot cannot revive the previous budget figures.
assert.doesNotMatch(show(null), /Weekly left/);

// AC-02: renderUsage does not duplicate boxes for accounts already shown in the table, while non-table limits still appear after it.
const aiLimits = {
  credit_pools: [
    {id: 'gemini:a:api_credit', account: 'Google AI plan a', unit: 'USD',
      left: {value: 63.72, source: 'estimate', age_s: 30}, expires_at: {value: '2030-02-01T00:00:00Z', source: 'estimate', age_s: 30}},
    {id: 'gemini:b:api_credit', account: 'Google AI plan b', unit: 'USD',
      left: {value: null, source: 'unknown', age_s: null}, expires_at: {value: '2030-02-01T00:00:00Z', source: 'estimate', age_s: 30}},
  ],
  limits: {
    runs_out: [{id: 'codex:b:weekly', pool_id: 'codex:b', account: 'Codex b', window: 'weekly', kind_label: 'Weekly', category: 'runs_out', exhausted: false, forecast: 'runs out early'}],
    unspent: [],
    fine: [],
    unknown: [
      {id: 'gemini:b:api_credit', pool_id: 'gemini:b:api_credit', account: 'Google AI plan b', window: 'credit', kind_label: 'Prepaid credit', category: 'unknown', reason: 'balance_unmeasured'},
      {id: 'deepseek:api_credit', pool_id: 'deepseek:api_credit', account: 'DeepSeek', window: 'credit', kind_label: 'Prepaid credit', category: 'unknown', reason: 'no_expiry', balance: 0.97, unit: 'USD'},
    ],
  },
};
const withLimitsHtml = show(mixedPace, aiLimits);
const withoutAccount = show({...mixedPace, accounts: []}, {
  credit_pools: [{id:"codex:b:api_credit", account:"Codex b", left:{value:12, age_s:30}}],
  limits: {unknown:[{id:"codex:b:api_credit", account:"Codex b", window:"credit", category:"unknown", balance:12, unit:"USD"}]},
});
assert.match(withoutAccount, /Codex b[\s\S]*12 USD left/);
const [beforeLimits, afterLimits = ''] = withLimitsHtml.split('id="limits-summary"');
assert.match(beforeLimits, /Google AI plan a[\s\S]*\$63\.72 USD[\s\S]*our own end date: 2030-02-01/);
assert.match(beforeLimits, /Google AI plan b[\s\S]*not measured[\s\S]*our own end date: 2030-02-01/);
assert.ok(afterLimits.includes('DeepSeek'), 'non-table API limit should appear after the account table');
assert.ok(!afterLimits.includes('Codex b'), 'table-covered weekly limit must not be repeated in boxes');
assert.ok(!afterLimits.includes('Google AI plan b'), 'table-covered Google AI plan credit must not be repeated in boxes');
"""
    )


def test_ai_accounts_removes_duplicate_quota_table_and_ages_credit_figures():
    """Defect class: AI Accounts duplicates subscription quotas or stops advancing credit reading ages."""
    dashboards = machinery_path("api/dashboards")
    html = (dashboards / "ai-accounts.html").read_text(encoding="utf-8")
    assert 'id="quotas"' not in html
    assert 'href="/subscriptions"' in html
    _node(_DOM + _machinery_js_prelude()
          + _page_script("ai-accounts.html", until="\nlet warmingRetry;")
          + r"""
const t0 = Date.parse('2030-01-01T12:00:00Z');
render({
  pool_configuration_readable: true,
  credit_pools: [
    {id: 'claude:b:api_credit', account: 'Claude b', unit: 'USD',
      granted: {value: 200, source: 'estimate', age_s: 120},
      spent: {value: 0, source: 'estimate', age_s: 120},
      left: {value: 200, source: 'estimate', age_s: 120},
      expires_at: {value: '2030-02-01T00:00:00Z', source: 'estimate', age_s: 120},
      pace_reason: 'credit_expiring_unspent'},
  ],
}, t0);
assert.match(credits.innerHTML, /200 USD/);
assert.match(credits.innerHTML, /2 min old/);
assert.match(credits.innerHTML, /Expiring unspent/);
const fakeAgeEl = {dataset: {figureAge: '120', figureReceived: String(t0)}, textContent: '2 min old'};
document.querySelectorAll = sel => sel === '[data-figure-age]' ? [fakeAgeEl] : [];
tickFigureAges(t0 + 180000);
assert.equal(fakeAgeEl.textContent, '5 min old');
""")


def test_subscriptions_limits_block_renders_name_order_separate_routing_and_ticks_ages():
    """Defect class: Subscriptions ranks rows by urgency instead of display name, merges forecast and routing, leaks AGY/codes, or freezes ages."""
    _node(_DOM + _machinery_js_prelude()
          + _page_script("subscriptions.html", until="\nconst PANELS = [")
          + r"""
const now = Date.parse('2030-01-01T09:00:00Z');
Date.now = () => now;
const aiAccounts = {
  limits: {
    runs_out: [
      {id: 'agy:claude_gpt:b:weekly', account: 'AGY b Claude/GPT', window: 'weekly', kind_label: 'Weekly',
        category: 'runs_out', exhausted: true, runs_out_at: '2030-01-01T08:58:00Z', runs_out_in_s: 0,
        shortfall_s: 172800, comes_back_at: '2030-01-03T09:00:00Z', comes_back_kind: 'reset',
        reading_age_s: 120, reading_source: 'provider',
        routing: {state: 'held', reason: 'weekly_used_up', source: 'pool_status'}},
      {id: 'codex:a:weekly', account: 'Codex a', window: 'weekly', kind_label: 'Weekly',
        category: 'runs_out', exhausted: false, runs_out_at: '2030-01-01T11:00:00Z', runs_out_in_s: 7200,
        forecast: 'at this speed used up on 1 Jan 11:00 UTC, 4 hours too early',
        shortfall_s: 14400, comes_back_at: '2030-01-01T15:00:00Z', comes_back_kind: 'reset',
        reading_age_s: 60, reading_source: 'provider',
        routing: {state: 'admitting', reason: null, source: 'pool_status'}},
    ],
    unspent: [
      {id: 'agy:gemini:b:weekly', account: 'AGY b Gemini', window: 'weekly', kind_label: 'Weekly',
        category: 'unspent', severity: 'red', projected_left_pct: 27, forecast: 'at this speed 27 % is left over',
        comes_back_at: '2030-01-02T09:00:00Z', comes_back_kind: 'reset',
        reading_age_s: 120, reading_source: 'provider',
        routing: {state: 'admitting', reason: null, source: 'pool_status'}},
    ],
    fine: [
      {id: 'agy:gemini:session', account: 'AGY Gemini', window: 'session', kind_label: '5-hour',
        category: 'fine', reading_age_s: 60, reading_source: 'provider',
        routing: {state: 'admitting', reason: null, source: 'pool_status'}},
    ],
    unknown: [
      {id: 'gemini:a:api_credit', account: 'Google AI plan a', window: 'credit', kind_label: 'Prepaid credit',
        category: 'unknown', reason: 'burn_rate_not_measured', balance: 94.43, unit: 'USD',
        comes_back_at: '2030-02-01T00:00:00Z', comes_back_kind: 'expiry',
        reading_age_s: 180, reading_source: 'estimate',
        routing: {state: 'pinned_only', reason: 'api_key_route', source: 'credit_pool'}},
    ],
  },
};
const html = renderLimitsBlock(aiAccounts, now);
assert.doesNotMatch(html, /\bAGY\b/);
assert.doesNotMatch(html, /weekly_used_up|burn_rate_not_measured/);
assert.match(limitsHeadline(aiAccounts.limits), /Gemini account b \(Claude\/GPT\).*used up now/);
const names = [...html.matchAll(/class="limit-name">([^<]+)</g)].map(match => match[1]);
assert.deepEqual(names, ["Codex a", "Gemini account a (Gemini)", "Gemini account b (Claude/GPT)",
  "Gemini account b (Gemini)", "Google AI plan a"]);
// Two limits of the same account must not trade places as one runs out.
const weekly = aiAccounts.limits.runs_out[1];
const session = {...weekly, window: "session", kind_label: "5-hour"};
for (const [urgent, other] of [[weekly, session], [session, weekly]]) {
  const limits = {runs_out: [urgent], fine: [{...other, category: "fine"}]};
  const both = renderLimitsBlock({limits}, now);
  assert.deepEqual([...both.matchAll(/class="limit-kind">([^<]+)</g)].map(m => m[1]), ["5-hour", "Weekly"]);
}
assert.match(html, /Used up now/);
assert.match(html, /Routing: held \(weekly window used up\)/);
assert.match(html, /at this speed used up on 1 Jan 11:00 UTC, 4 hours too early/);
assert.match(html, /Routing: admitting work now/);
assert.match(html, /at this speed 27 % is left over/);
assert.match(html, /Gemini account a \(Gemini\)[\s\S]*5-hour[\s\S]*Fine/);
assert.match(html, /Unknown: burn rate not measured · \$94\.43 USD left · expires 2030-02-01 00:00Z/);
assert.match(html, /Shared fleet allowances \(global across all projects\)/);

const ageNode = {dataset: {limitAge: '60', limitReceived: String(now), limitCat: 'runs_out'}, textContent: '1 min old',
  classes: new Set(), classList: {add(c) { ageNode.classes.add(c); }}};
document.querySelectorAll = sel => sel === '[data-limit-age]' ? [ageNode] : [];
tickLimitAges(now + 120000);
assert.equal(ageNode.textContent, '3 min old');
assert.equal(ageNode.classes.has('warn'), false);
tickLimitAges(now + 900000);
assert.match(ageNode.textContent, /16 min old \(stale/);
assert.equal(ageNode.classes.has('warn'), true);
""")


def test_routing_page_keeps_last_good_on_pending_within_90s_and_renders_work_description():
    """Defect class: Routing blanks to pending while a <90s reading exists, ignores store faults, or drops work description."""
    _node(_DOM + _machinery_js_prelude()
          + "const documentEl = document;\n"
          + "documentEl.addEventListener = () => {};\n"
          + "documentEl.createElement = () => ({value: '', textContent: ''});\n"
          + "documentEl.getElementById('decision-filters').addEventListener = () => {};\n"
          + "documentEl.getElementById('filter-pool').options = [{}];\n"
          + "documentEl.getElementById('filter-pool').append = () => {};\n"
          + "const {PANELS} = (() => {\n"
          + _page_script("routing.html", until="\ncreatePanelRunner(")
          + "\nreturn {PANELS};\n})();\n"
          + r"""
const now = Date.parse('2030-01-01T12:00:00Z');
Date.now = () => now;
const good = {
  pools: [{pool: 'codex:a', label: 'Codex a'}],
  recent: {
    status: 'ok', reason: null, as_of: '2030-01-01T11:59:30Z', window_s: 86400, total: 2, unreadable: 0,
    counts: {
      brief: {total: 2, by_model: {'gpt-6.2-sol': 2}, by_pool: {'Codex a': 2}, by_account_chooser: {},
        admission: {admitted: 2, forced: 0, deferred: 0, refused: 0, not_checked: 0, unknown: 0}, substitutions: 0, live: 0},
      resolver: {total: 0, by_model: {}, by_pool: {}, by_account_chooser: {},
        admission: {admitted: 0, forced: 0, deferred: 0, refused: 0, not_checked: 0, unknown: 0}, substitutions: 0, live: 0},
    },
    decisions: [
      {task_id: 't1', ticket: 'agentic-machinery/machinery#2593', work_description: 'Authoring (write) on Machinery',
        started_at: '2030-01-01T11:50:00Z', kind: 'write', role: 'author', model: 'gpt-6.2-sol', effort: 'high',
        pool: 'codex:a', pool_label: 'Codex a', model_by: 'brief', account_by: 'helper',
        admission: {state: 'admitted', reason: null}, status: 'done', live: false, substitution: null},
      {task_id: null, ticket: null, work_description: 'Work description unavailable',
        started_at: '2030-01-01T11:45:00Z', kind: 'read_only', role: null, model: 'gpt-6.2-sol', effort: 'high',
        pool: null, pool_label: null, model_by: 'brief', account_by: null,
        admission: {state: 'not_checked', reason: null}, status: 'done', live: false, substitution: null},
    ],
  },
};
const panel = PANELS[0];
const firstFlow = panel.render(good);
assert.match(firstFlow, /2 decisions started/);
assert.match(document.getElementById('decisions-content').innerHTML, /Authoring \(write\) on Machinery/);
assert.match(document.getElementById('decisions-content').innerHTML, /Work description unavailable/);

// Pending response while good reading is 30s old (<= 90s): keeps the last good reading and still asks to retry.
const pending = {pools: good.pools, recent: {status: 'pending', reason: 'task_records_being_read', as_of: good.recent.as_of}};
const keptFlow = panel.render(pending);
assert.match(keptFlow, /A newer scan is running; showing the last good reading/);
assert.match(keptFlow, /2 decisions started/);
assert.equal(panel.retry(pending), true);

// Store fault (unknown) replaces the last good reading immediately.
const fault = {pools: good.pools, recent: {status: 'unknown', reason: 'task_records_unreadable', as_of: good.recent.as_of}};
const faultFlow = panel.render(fault);
assert.match(faultFlow, /Recent decisions are unknown since 2030-01-01 11:59Z · task records unreadable/);
assert.doesNotMatch(faultFlow, /2 decisions started/);
""")


def test_stacked_cards_keep_line_breaks_and_block_cells_on_phone():
    """Defect class (#2598 F): at phone width (max-width: 640px), .stacked td used display: flex
    (crushing links in Coordinators cards into 1-letter columns) and inherited td br { display: none; }
    (mashing adjacent status phrases like 'UnknownOpen PRs' together)."""
    import re

    from lu_machinery.common.repo_root import machinery_path

    css = (machinery_path("api/dashboards/machinery.css")).read_text(encoding="utf-8")
    mobile_match = re.search(r"@media\s*\(max-width:\s*640px\)\s*\{(?P<body>.*?\n)\}", css, re.S)
    assert mobile_match, "expected @media (max-width: 640px) block in machinery.css"
    mobile = mobile_match.group("body")
    assert re.search(r"\.stacked\s+td\s+br\s*\{\s*display:\s*initial\s*;", mobile), "stacked cards must restore <br> line breaks"
    assert re.search(r"\.stacked\s+td,\s*\.stacked\s+table\.subs\s+td\s*\{[^}]*display:\s*block\s*;", mobile), (
        "stacked cells must be display: block, never flex, so inline links do not split into 1-letter columns"
    )
    assert not re.search(r"\.stacked\s+td\b[^}]*display:\s*flex", mobile)
    assert re.search(r"\.stacked\s+td::before\s*\{[^}]*display:\s*block\s*;", mobile)
    # Defect class (#2598 F2): long stale/failed refresh lines must not wrap header-utils onto a 3rd row (>120px).
    assert re.search(r"\.header-utils\s*\{[^}]*flex-wrap:\s*nowrap\s*;", mobile)
    assert re.search(r"\.header-utils\s+\.refresh\s*\{[^}]*flex-wrap:\s*nowrap\s*;", mobile)
    assert re.search(r"#last-refresh\s*\{[^}]*text-overflow:\s*ellipsis\s*;", mobile)


def test_home_names_every_running_agent_and_never_shows_an_unread_store_as_idle():
    """Defect class: the first page hides who works now, calls a missing server or account nothing at all, or says
    that nobody works when the task store could not be read."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nconst FOLD_PANELS = {") + r"""
const row = extra => ({task_id: 'job-1', agent: 'claude', model: 'claude-opus-5-6', project: 'Machinery', claude_account: 'a',
  server: 'main', title: 'Repair the <queue>', private: false, state: 'working', limits: [], depth: 0, age_s: 3600, ...extra});
const section = extra => ({source: 'task_store', state: 'fresh', age_s: 5, bound_s: 90, reason: null, total: 4, waiting: 1, items: [
  row({}),
  row({task_id: 'job-2', depth: 1, title: 'Review of pull request #7', state: 'starting'}),
  row({task_id: 'job-3', title: null, private: true, server: null, claude_account: null, project: null}),
  row({task_id: 'job-4', title: null, state: 'waiting', server: null, limits: ['write_workers', 'new_code'], age_s: 120}),
  row({task_id: 'job-5', title: 'Review', state: 'waiting_gone', server: null, limits: ['load'], age_s: 60}),
  row({task_id: 'job-6', title: null, title_withheld: true, agent: 'opencode', endpoint: 'openai-b', state: 'gone'}),
  row({task_id: 'job-7', agent: 'codex', claude_account: null, codex_account: 'b-sub'}),
], ...extra});
const html = renderBriefRunning(section({}));
const rows = html.split('<li ').slice(1);
assert.equal(rows.length, 7);
assert.match(html, /count"><strong>4<\/strong> agents running: 3 on main, 1 on unknown server · <strong>1<\/strong> waiting to start/);
assert.match(rows[4], /Start gone[\s\S]*Review[\s\S]*waits 1m/);
assert.match(rows[5], /Process gone[\s\S]*Title withheld[\s\S]*job-6[\s\S]*OpenAI API b/);
for (const word of ['Working', 'Repair the &lt;queue&gt;', 'Machinery', 'claude-opus-5-6', 'Claude a', 'main', '1h 0m']) assert.ok(rows[0].includes(word), word);
assert.match(rows[1], /data-depth="1"[\s\S]*Starting[\s\S]*Helper: /);
assert.match(rows[2], /Private work[\s\S]*project unknown[\s\S]*account unknown[\s\S]*server unknown/);
assert.match(rows[3], /Waiting[\s\S]*run-title">job-4 <[\s\S]*all places for writers are taken, new code[\s\S]*account not recorded yet[\s\S]*any server[\s\S]*waits 2m/);

const unread = renderBriefRunning({source: 'task_store', state: 'unknown', reason: 'task_store_unreadable', age_s: null, bound_s: 90, total: null, waiting: null, items: []});
assert.match(unread, /Unknown who is working: task store unreadable/);
assert.doesNotMatch(unread, /0<\/strong> agents/);
assert.match(renderBriefRunning(undefined), /Unknown who is working/);
assert.match(renderBriefRunning(section({state: 'partial', reason: 'some_task_records_unreadable'})), /Not complete: some task records unreadable[\s\S]*At least <strong>4/);
assert.match(renderBriefRunning(section({state: 'partial', reason: 'peer_task_report_missing', unseen_servers: ['host-peer']})),
  /Missing task report from host-peer/);
assert.match(renderBriefRunning(section({server_reports: [{server: 'host-<peer>', age_s: 100, complete: true}]})), /What host-&lt;peer&gt; started itself is as it reported 1m/);
const both = renderBriefRunning(section({state: 'partial', reason: 'some_task_records_unreadable', unseen_servers: ['host-c'], server_reports: [{server: 'host-b', age_s: 100, complete: false}]}));
assert.match(both, /Not complete: some task records unreadable[\s\S]*Missing task report from host-c[\s\S]*At least[\s\S]*class="warn">What host-b started itself is only partly known, as it reported 1m/);
assert.match(renderBriefRunning(section({waiting: null})), /queue unknown/);
assert.match(renderBriefRunning(section({age_s: 200})), /Unknown who is working now. Last seen:<\/span> <strong>4/);
const servedAgain = () => ({ageHeader: '240', receivedAt: Date.now()});
for (const _read of [1, 2]) {
  assert.match(renderBriefRunning(section({total: 0, waiting: 0, items: []}), servedAgain()), /Unknown who is working now. Last seen:/);
}
assert.match(renderChips({running: section({})}), /4[\s\S]*working/);
assert.doesNotMatch(renderChips({running: section({state: 'stale'})}), /working/);
assert.match(renderBriefRunning(section({total: 0, waiting: 0, items: []})), /<strong>0<\/strong> agents running/);
""")


def test_home_lists_failures_with_their_code_and_never_shows_an_unread_store_as_quiet():
    """Defect class: the first page hides a failure among finished tasks or leaves out its code, cuts the list without
    saying so, or says that nothing failed when the task store could not be read, or only in part, or long ago."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nconst FOLD_PANELS = {") + r"""
const now = Date.now();
const row = extra => ({task_id: 'job', agent: 'claude', model: 'claude-opus-5-6', project: 'Machinery', claude_account: 'b',
  title: 'Repair the <queue>', private: false, result: 'finished', code: null, ended_at: new Date(now - 3600e3).toISOString(), ...extra});
const section = extra => ({source: 'task_store', state: 'fresh', age_s: 5, bound_s: 90, reason: null, window_hours: 12, other_servers: ['host-peer'],
  total: 30, failed: 2,
  items: [row({}), row({result: 'failed', code: 'outside_owned_paths'}), row({result: 'stopped', title: null, project: null, claude_account: null}),
    row({result: 'failed', code: 'other', private: true, title: null}), ...Array.from({length: 28}, () => row({}))], ...extra});
const html = renderBriefEnded(section({}));
const rows = html.split('<li ').slice(1);
assert.match(html, /Past 12 hours: <strong>29<\/strong> finished · <strong>1<\/strong> stopped · <strong class="bad">2<\/strong> failed/);
assert.match(rows[0], />Failed<[\s\S]*outside owned paths<\/strong>: Repair the &lt;queue&gt;[\s\S]*Claude b[\s\S]*1h/);
assert.match(rows[1], />Failed<[\s\S]*other<\/strong>: Private work/);
assert.match(rows[2], /Finished[\s\S]*Repair the/);
assert.match(rows[3], /Stopped<[\s\S]*run-title">job<\/span>[\s\S]*project unknown[\s\S]*account unknown/);
assert.match(html, /<details class="brief-subfold" data-subfold-key="ended-items" data-rendered-state="0"><summary>25 more<\/summary>/);
assert.match(html, /Without the tasks that host-peer started itself/);

const unread = renderBriefEnded({source: 'task_store', state: 'unknown', reason: 'task_store_unreadable', age_s: null, bound_s: 90, total: null, failed: null, items: []});
assert.match(unread, /Unknown what finished or failed: task store unreadable/);
assert.doesNotMatch(unread, /<\/strong> failed/);
assert.match(renderBriefEnded(undefined), /Unknown what finished or failed/);  // a brief of an older release
assert.match(renderBriefEnded(section({state: 'partial'})), /Not complete[\s\S]*at least <strong>29[\s\S]*at least <strong class="bad">2/);
assert.match(renderBriefEnded(section({age_s: 200})), /Old reading/);
assert.doesNotMatch(renderBriefEnded(section({age_s: 200})), /at least/);
const short = {reason: 'some_task_records_unreadable', failed: 0, items: []};
for (const old of [renderBriefEnded(section({...short, state: 'partial'}), {ageHeader: '240', receivedAt: Date.now()}), renderBriefEnded(section({...short, state: 'stale', age_s: 200}))]) {
  assert.match(old, /Old reading[\s\S]*Not complete[\s\S]*at least <strong class="">0/);
}
""")


def test_home_and_fleet_show_the_same_outcomes_and_name_untitled_jobs():
    """A refused start appears as a failure, a run ID replaces the job description, or Fleet uses a different window."""
    home = _page_script("index.html", until="\nconst FOLD_PANELS = {")
    fleet = _page_script("fleet.html", until="\nconst runner =")
    _node(_DOM + _machinery_js_prelude() + f"const home = new Function('Machinery', {json.dumps(home)} + '\\nreturn renderBriefEnded')(Machinery);\n"
          + fleet + r"""
const id = 'a'.repeat(32);
const row = (result, code = null, extra = {}) => ({task_id: id, title: null, agent: 'codex', result, code, ...extra});
const ended = {source: 'task_store', state: 'fresh', age_s: 5, bound_s: 90, window_hours: 12, other_servers: [],
  total: 2, failed: 1, items: [
    row('finished', null, {private: true, title: 'Private title'}),
    row('stopped', null, {title: 'Check the <queue>'}),
    row('failed', 'other', {research_role: 'researcher'}),
    row('deferred', 'subscription_capacity'),
    row('not_started', 'disk_pressure'),
    row('not_started', 'route_eligibility'),
    row('not_started', 'route_eligibility'),
  ]};
const recent = PANELS.find(panel => panel.id === 'recent');
assert.equal(recent.urls[0], '/api/monitor/brief/v1');
const fleet = (section, age = 0) => recent.render({ended: section}, [{ageHeader: String(age)}], Date.now());
const visible = html => html.replace(/<[^>]*>/g, '').replace(/\s+/g, ' ');
for (const render of [home, fleet]) {
  const html = render(ended);
  const words = visible(html);
  for (const outcome of ['1 finished', '1 stopped', '1 failed', '1 deferred', '3 not started']) {
    assert.ok(words.includes(outcome), words);
  }
  assert.match(words, /12 hours.*most common.*route eligibility.*2/i);
  assert.match(words, /Research/);
  assert.match(words, /Private work/);
  assert.match(html, /Check the &lt;queue&gt;/);
  assert.doesNotMatch(html, /Private title|a{32}/);
  assert.match(visible(render({...ended, state: 'partial'})), /at least 3 not started/);
  assert.match(visible(render({...ended, age_s: 120})), /Old reading/);
  assert.doesNotMatch(visible(render({...ended, state: 'unknown'})), /1 failed/);
}
assert.match(fleet(ended, 100), /Old reading/);
""")


def test_home_and_fleet_count_compact_outcomes_beyond_the_visible_rows():
    """A short list must not turn omitted work or refused starts into zeroes."""
    home = _page_script("index.html", until="\nconst FOLD_PANELS = {")
    fleet = _page_script("fleet.html", until="\nconst runner =")
    _node(_DOM + _machinery_js_prelude() + f"const home = new Function('Machinery', {json.dumps(home)} + '\\nreturn renderBriefEnded')(Machinery);\n"
          + fleet + r"""
const row = (result, title) => ({result, title, agent: 'codex', ended_at: new Date().toISOString()});
const ended = {state: 'fresh', age_s: 1, bound_s: 90, window_hours: 12, other_servers: [],
  total: 40, stopped: 3, failed: 1, deferred: 5, not_started: 12,
  start_reasons: {deferred: {admission_capacity: 5}, not_started: {route_eligibility: 9, disk_pressure: 3}},
  items: [...Array.from({length: 20}, (_, i) => row('finished', 'Job ' + i)), row('failed', 'Older failure')]};
const fleet = section => renderRecent({ended: section});
for (const render of [home, fleet]) {
  const words = render(ended).replace(/<[^>]*>/g, '').replace(/\s+/g, ' ');
  for (const label of ['37 finished', '3 stopped', '1 failed', '5 deferred', '12 not started',
                       'admission capacity', 'route eligibility', 'disk pressure']) {
    assert.ok(words.includes(label), words);
  }
  assert.match(render({...ended, state: 'partial'}), /at least <strong>37/);
  assert.doesNotMatch(render({...ended, state: 'unknown'}), /route eligibility/);
}
assert.match(home(ended), /Older failure/);
assert.match(home(ended), /20 more finished or stopped/);
assert.doesNotMatch(fleet(ended), /Older failure/);
assert.match(fleet(ended), /21 more tasks/);
assert.match(fleet(ended), /latest 20 of 41/);
""")


def test_home_renders_deferred_starts_without_crashing_and_separates_their_count():
    """Defect class (#3325 / PR #3940 F1): endedRow throws TypeError on result='deferred', stopping the home page
    from painting, or counts deferred starts in the 'finished or stopped' total."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nconst FOLD_PANELS = {") + r"""
const now = Date.now();
const row = extra => ({task_id: 'job', agent: 'agy', model: 'gemini-4-neon-high', project: 'Machinery', agy_account: 'b',
  title: 'Queue cadence work', private: false, result: 'finished', code: null, ended_at: new Date(now - 600e3).toISOString(), ...extra});
const section = {
  source: 'task_store', state: 'fresh', age_s: 5, bound_s: 90, reason: null, window_hours: 12, other_servers: [],
  total: 1, failed: 1, deferred: 1,
  items: [
    row({task_id: 'def-1', result: 'deferred', code: 'subscription_capacity'}),
    row({task_id: 'fail-1', result: 'failed', code: 'disk_pressure'}),
    row({task_id: 'ok-1', result: 'finished', code: null}),
  ],
};
const html = renderBriefEnded(section);
assert.match(html, /Past 12 hours: <strong>1<\/strong> finished · <strong>0<\/strong> stopped · <strong class="bad">1<\/strong> failed · <strong>1<\/strong> deferred/);
assert.match(html, /<span class="run-state ">Deferred<\/span><span class="run-title"><strong>subscription capacity<\/strong>: Queue cadence work/);
// Backward compatibility: older API snapshots without a top-level `deferred` count still derive it from items.
const withoutTopCount = {...section};
delete withoutTopCount.deferred;
assert.match(renderBriefEnded(withoutTopCount), /· <strong>1<\/strong> deferred/);
""")


def test_home_page_tells_the_last_sign_of_a_cloud_agent_and_never_that_it_runs():
    """Defect class: the first page calls a cloud agent running, hides one that is past its time, or shows no
    group although its records could not be read."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nconst FOLD_PANELS = {") + r"""
const ago = minutes => new Date(Date.now() - minutes * 60000).toISOString();
const row = extra => ({task_id: 'cloud-queue', agent: 'claude', model: 'claude-opus-5-6', project: 'Machinery', claude_account: 'a',
  title: 'Repair the <queue>', private: false, title_withheld: false, started_at: ago(12), seen_at: null, pr: null, state: 'started', ...extra});
const section = extra => ({source: 'cloud_agents', state: 'fresh', age_s: 5, bound_s: 90, reason: null, branches_age_s: 960, items: [
  row({}), row({state: 'pushed', seen_at: ago(8)}), row({state: 'in_review', pr: 77}), row({state: 'unread'}),
  row({state: 'overdue', started_at: ago(400), seen_at: ago(180)}), row({state: 'of_a_newer_release'}),
], ...extra});
const html = renderBriefCloud(section({}));
const rows = html.split('<li ').slice(1);
assert.match(html, /<strong>6<\/strong> started on machines of the provider/);
assert.match(html, /read at most 16m ago/);
assert.doesNotMatch(html, /running|working/i);
for (const word of ['Started', 'Repair the &lt;queue&gt;', 'Machinery', 'claude-opus-5-6', 'Claude a', 'started 12m ago, nothing pushed yet']) assert.ok(rows[0].includes(word), word);
assert.match(rows[1], /Pushed[\s\S]*last push 8m ago/);
assert.match(rows[2], /In review[\s\S]*pull request #77/);
assert.match(rows[3], /Not known[\s\S]*its branch was not read/);
assert.match(rows[4], /class="run-state bad">Overdue[\s\S]*past its time limit, last sign 3h/);
assert.match(rows[5], /Not known[\s\S]*state unknown/);
assert.equal(renderBriefCloud(section({items: [], branches_age_s: null})), '');
assert.match(renderBriefCloud(section({state: 'unknown', reason: 'cloud_agents_unreadable', items: []})), /Unknown which agents work in the cloud: cloud agents unreadable/);
assert.match(renderBriefCloud(undefined), /Unknown which agents work in the cloud/);
assert.match(renderBriefCloud(section({state: 'partial', reason: 'some_cloud_agents_unreadable'})), /Not complete[\s\S]*at least <strong>6/);
assert.match(renderBriefCloud(section({state: 'partial', reason: 'some_cloud_agents_unreadable', age_s: 200})), /Old reading[\s\S]*Not complete/);
assert.match(renderBriefCloud(section({age_s: 200})), /Old reading/);
""")

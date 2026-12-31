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


@pytest.mark.parametrize(
    ("url", "expected_label"),
    [
        ("/machinery", "Home"),
        ("/pages", "Lessons and results"),
        ("/projects", "Projects"),
        ("/subscriptions", "Accounts"),
        ("/fleet", "Agents"),
        ("/model-stats", "Model statistics and efficiency"),
        ("/telemetry", "Servers and problems"),
        ("/news", "News"),
        ("/journal", "Journal"),
        ("/retros", "Decisions"),
    ],
)
def test_monitor_destination_heading_and_browser_title_match_its_menu_link(url, expected_label):
    """Defect class: a primary menu destination drops its active marker, serves an error, or loses its agreed label."""
    resp = TestClient(app).get(url)
    assert resp.status_code == 200
    html = resp.text
    _node(
        _machinery_js_prelude()
        + f"const html = {json.dumps(html)}, url = {json.dumps(url)}, expectedLabel = {json.dumps(expected_label)};\n"
        + r"""
const assert = require("node:assert/strict");
const link = Machinery.TOPBAR_GROUPS.flatMap(group => group.pages).find(page => page.url === url);
assert.ok(link, `missing menu entry for ${url}`);
assert.equal(link.label, expectedLabel);
assert.ok(html.includes(`href="${url}"`), `served page missing link ${url}`);
assert.ok(html.includes('aria-current="page"'), `served page missing aria-current on ${url}`);
assert.ok(html.includes('href="https://claude.ai/code"'), `served page missing Talk to the CTO link on ${url}`);
"""
    )


def test_shared_words_clocks_and_owner_waits_home_only():
    """Defect class (#3973): shared clock/account/who helpers drift from owner rules, or initChrome mounts Needs you on non-Home pages."""
    js_path = json.dumps(str(machinery_path("api/dashboards/machinery.js")))
    _node(
        _machinery_js_prelude()
        + f"const MACHINERY_JS_PATH = {js_path};\n"
        + r"""
const assert = require("node:assert/strict");
const now = new Date(2026, 11, 30, 14, 0, 0).getTime();
const todayIso = new Date(2026, 11, 30, 13, 10, 0).toISOString();
const yestIso = new Date(2026, 11, 29, 9, 13, 0).toISOString();
const olderIso = new Date(2026, 11, 27, 10, 0, 0).toISOString();

assert.equal(Machinery.formatReaderClock(todayIso, now), "today, 13:10");
assert.equal(Machinery.formatReaderClock(yestIso, now), "yesterday, 09:13");
assert.equal(Machinery.formatReaderClock(olderIso, now), "27 December");
assert.equal(Machinery.formatReaderDay("2026-12-27", now), "27 December");
assert.equal(Machinery.formatReaderDay("2026-12-30", now), "today");
assert.equal(Machinery.formatReaderDay("2026-12-29", now), "yesterday");
const reading28hAgo = new Date(now - 28 * 3600 * 1000).toISOString();
assert.equal(Machinery.formatOldReading(reading28hAgo, now), "Counted yesterday, 10:00. New numbers come in about half a minute.");
assert.equal(Machinery.formatOldReading(null, now), "Old reading. New numbers come in about half a minute.");
assert.equal(Machinery.parseDetailHash("#area/monitor")?.kind, "area");

assert.equal(Machinery.shortAccountName("claude:a"), "Claude a");
assert.equal(Machinery.shortAccountName("codex:b-sub"), "Codex b");
assert.equal(Machinery.shortAccountName("agy:gemini"), "Gemini a");
assert.equal(Machinery.shortAccountName("agy:gemini:b"), "Gemini b");
assert.equal(Machinery.shortAccountName("Gemini account b (Gemini)"), "Gemini b");
assert.equal(Machinery.shortAccountName("grok"), "Grok bot");

assert.equal(Machinery.displayWho("claude-opus-5-6"), "Claude");
assert.equal(Machinery.displayWho("gpt-6.2-sol"), "Codex");
assert.equal(Machinery.displayWho("agy"), "Gemini");
assert.equal(Machinery.displayWho("gemini-4-neon-high"), "Gemini");
assert.equal(Machinery.displayWho("grok-4.8"), "Grok");

// Verify initChrome never mounts #owner-waits on other pages ("Needs you" stands on Home only).
const src = require("node:fs").readFileSync(MACHINERY_JS_PATH, "utf8");
const initBody = src.split("function initChrome(preference)")[1].split("function snapshotClockStamp")[0];
assert.doesNotMatch(initBody, /mountOwnerWaits/, "initChrome must not mount #owner-waits on other pages");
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
const budget = (() => {
"""
        + _page_script("subscriptions.html")
        + r"""
return {runner, accountDetailSpec};})();
const card = (html, pool) => html.match(new RegExp(`<a[^>]*data-pool="${pool}"[^>]*>[\\s\\S]*?</a>`))?.[0] || "";
(async () => {
  await budget.runner.refreshAll();
  const first = document.getElementById("brief-pace-content").innerHTML;
  assert.match(first, /Codex a[\s\S]*Codex b/);
  assert.match(card(first, "codex:a"), /27 % left[\s\S]*1\.3 % an hour/);
  assert.match(card(first, "codex:a"), /data-budget-age="70"/);
  assert.match(card(first, "codex:b"), /data-budget-age="860"/);
  current = pace([peer, reset]);
  await budget.runner.refreshAll();
  const afterCard = card(document.getElementById("brief-pace-content").innerHTML, "codex:a");
  assert.match(afterCard, /acct-s-word is-unknown">unknown</);
  assert.match(afterCard, /100 % left/);
  assert.doesNotMatch(afterCard, /1\.3 % an hour|empty 2 h/);
  const detailReset = budget.accountDetailSpec("codex:a");
  assert.match(detailReset.factsHtml, /100 % left · expected share unknown/);
  globalThis.performance.now = () => 600000;
  for (const panel of budget.runner.panels) panel.onTick?.(panel, budget.runner.latest, null, now + 600000);
  const laterBudget = document.getElementById("brief-pace-content").innerHTML;
  assert.match(card(laterBudget, "codex:a"), /100 % left/);
  assert.match(card(laterBudget, "codex:b").replace(/<[^>]+>/g, ""), /Too old to show \(24 minutes\)/);
  assert.doesNotMatch(card(laterBudget, "codex:b"), /73 % left|1\.3 % an hour/);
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
  const data = isPace ? pace : {credit_pools: []};
  return {ok:!failed, status:failed ? 503 : 200, text:async () => JSON.stringify(data),
    headers:{get: name => ({"X-Snapshot-Age-S":isPace ? String(pace.age_s ?? "unknown") : "0",
      "X-Snapshot-Stale-After-S":"900", "X-Snapshot-State":isPace && pace.age_s === null ? "unavailable" : "fresh"})[name]}};
};
const accounts = Machinery.accountPanel(["/api/state/pace/v1", "/api/ai-accounts/v1"]);
const runner = Machinery.createPanelRunner({panels: [accounts], optionalUrls: new Set([accounts.urls[1]])});
(async () => {
  runner.start();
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
  await runner.refreshAll();
  const heading = document.getElementById("brief-pace-age");
  const earlier = heading.textContent;
  globalThis.performance.now = () => 120000;
  runner.tickPanels(now + 120000);
  assert.notEqual(heading.textContent, earlier);
  assert.match(heading.textContent, /2 min old/);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    )


def test_home_hides_stale_subscription_quota_and_api_balances():
    """Stale or unverified readings must not render actionable quota, pace, reset or balance numbers."""
    subs_script = _page_script("subscriptions.html", until="\nconst PANELS = [")
    home_script = _page_script("index.html", until="\nstartBrief();")
    _node(
        _DOM
        + _machinery_js_prelude()
        + "(() => {\n"
        + subs_script
        + "\nglobalThis.renderUsage = renderUsage; globalThis.renderPrepaidCredits = renderPrepaidCredits;\n})();\n"
        + "(() => {\n"
        + home_script
        + "\nglobalThis.renderAccounts = renderAccounts;\n})();\n"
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
assert.match(renderAccounts({running_out: {source: 'ai_accounts', state: 'unknown', age_s: null, bound_s: 900, reason: 'stale_reading', items: []}}).html, /Could not read accounts/);
assert.match(renderAccounts({running_out: {source: 'ai_accounts', state: 'stale', age_s: 1200, bound_s: 900, items: [], unknown_count: 1}}).html, /New numbers come in about half a minute/);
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
const prepaidFresh = renderPrepaidCredits({
  pool_configuration_readable: true,
  credit_pools: [{id: 'deepseek:api_credit', account: 'DeepSeek', unit: 'USD',
    left: {value: 42, source: 'provider', age_s: 60}, spent: {value: 9, source: 'provider', age_s: 60},
    granted: {value: null, source: 'unknown', age_s: null}, expires_at: {value: null, source: 'unknown', age_s: null}}],
}, baseNow);
assert.match(prepaidFresh, /42 USD/);
assert.match(prepaidFresh, /9 USD/);
assert.match(prepaidFresh, /1 minute ago/);
const prepaidMissing = renderPrepaidCredits({
  pool_configuration_readable: false,
  credit_pools: [{id: 'deepseek:api_credit', account: 'DeepSeek', unit: 'USD',
    left: {value: null, source: 'unknown', age_s: null}, spent: {value: 9, source: 'unknown', age_s: null}}],
}, baseNow);
assert.match(prepaidMissing, /could not be read/);
assert.doesNotMatch(prepaidMissing, /0 credits|0 pools|9 USD/);
assert.match(renderPrepaidCredits(null, baseNow), /Prepaid API credits could not be read/);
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
  prompt_surprises: {source: 'prompts', state: 'fresh', age_s: 5, bound_s: 300, total: 0, items: []},
  unread_lessons: {source: 'page_history', state: 'fresh', age_s: 5, bound_s: 300, total: 0, url: '/pages'},
  new_since_yesterday: {source: 'page_history,journal', state: 'fresh', age_s: 5, bound_s: 300, sources: {pages: {state: 'fresh', age_s: 5, bound_s: 300}, journal: {state: 'fresh', age_s: 5, bound_s: 300}}, total: 0, items: []},
  stands_still: {source: 'coordinators,projects,waiting_lessons', state: 'fresh', age_s: 5, bound_s: 60, sources: {areas: {state: 'fresh', age_s: 5, bound_s: 60}, projects: {state: 'fresh', age_s: 5, bound_s: 60}, waiting_lessons: {state: 'fresh', age_s: 5, bound_s: 60}}, areas_without_lead: [], areas_without_lead_total: 0, idle_projects: [], idle_projects_total: 0, waiting_lessons: {state: 'fresh', age_s: 5, bound_s: 60, total: 0, oldest_at: null}},
  blocked: {source: 'coordinators,pull_requests,planning,sign_ins', state: 'fresh', age_s: 5, bound_s: 60, sources: {coordinators: {state: 'fresh', age_s: 5, bound_s: 60, problem: false}, pull_requests: {state: 'fresh', age_s: 5, bound_s: 60}, planning: {state: 'fresh', age_s: 5, bound_s: 60}, sign_ins: {state: 'fresh', age_s: 5, bound_s: 60}}, items: [], total: 0, private_count: 0, more_url: '/projects'},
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
  assert.match(status.textContent, /^Couldn't refresh, /);
  assert.doesNotMatch(status.textContent, /UTC/);
  assert.equal(retry.hidden, false);
  assert.match(document.getElementById('home-problems-content').innerHTML, /Could not read Home:/);
  failBrief = false;
  await refreshBrief();
  assert.match(status.textContent, /15 December/);
  assert.equal(retry.hidden, true);
  assert.doesNotMatch(status.textContent, /Couldn't refresh/);
  assert.doesNotMatch(document.getElementById('home-problems-content').innerHTML, /Could not read Home:/);
  assert.match(document.getElementById('home-needs-content').innerHTML, /Nothing waits\./);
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
    for panel in ("home-needs", "home-still", "home-runs", "home-new", "home-accounts", "home-problems"):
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
        + "const overview = (() => {\n" + overview_script + "\nreturn {refreshBrief};\n})();\n"
        + "const fleetRunner = (() => {\n" + fleet_script + "\nreturn runner;\n})();\n"
        + r"""
(async () => {
  await overview.refreshBrief();
  const status = document.getElementById('last-refresh');
  assert.match(status.textContent, /^Not available in this view, /);
  assert.doesNotMatch(status.textContent, /UTC|Couldn't refresh/);
  assert.equal(document.getElementById('refresh-retry').hidden, true);
  assert.match(document.getElementById('home-problems-content').innerHTML, /not available in this view/);
  assert.doesNotMatch(document.getElementById('home-problems-content').innerHTML, /class="error"|couldn't load/);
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


def test_overview_headroom_colours_and_working_now_panel():
    """Defect class: dashboards embed localhost:PORT literals, leak 'deficit' wording, or show unspent accounts on Home Budget."""
    dashboards = machinery_path("api/dashboards")
    for filename in ("index.html", "projects.html", "subscriptions.html", "telemetry.html", "machinery.js", "machinery.css"):
        body = (dashboards / filename).read_text(encoding="utf-8")
        assert re.search(r"localhost:\d+", body) is None, filename
        assert re.search(r"127\.0\.0\.1:\d+", body) is None, filename
        assert "deficit" not in body.lower(), filename

    home_script = _page_script("index.html", until="\nstartBrief();")
    _node(
        _DOM
        + _machinery_js_prelude()
        + "(() => {\n" + home_script + "\nglobalThis.renderAccounts = renderAccounts;\n})();\n"
        + r"""
const now = Date.parse('2030-01-10T00:00:00Z');
const html = renderAccounts({
  pace: {
    state: 'fresh', age_s: 30, bound_s: 900,
    accounts: [
      {pool: 'codex:a', account: 'Codex a', reading_status: 'fresh', used_pct: 100, exhausted: true, verdict: 'used_up', resets_at: '2030-01-11T03:00:00Z'},
      {pool: 'codex:b', account: 'Codex b', reading_status: 'fresh', used_pct: 70, verdict: 'too_fast', runs_out_at: '2030-01-10T12:00:00Z', resets_at: '2030-01-12T00:00:00Z'},
      {pool: 'claude:a', account: 'Claude a', reading_status: 'missing', used_pct: null, verdict: 'unknown'},
      {pool: 'claude:b', account: 'Claude b', reading_status: 'fresh', used_pct: 20, verdict: 'ok'},
    ],
  },
  running_out: {source: 'ai_accounts', state: 'fresh', age_s: 30, bound_s: 900, items: []},
}, null, now).html;
assert.match(html, /Codex a.*0%.*back/);
assert.match(html, /Codex b.*30%.*out/);
assert.match(html, /Claude a.*not measured/);
assert.match(html, /Claude b.*80%.*enough/);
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
  prompt_surprises: {source: 'prompts', state: 'fresh', age_s: 10, bound_s: 300, total: 0, items: []},
  unread_lessons: {source: 'page_history', state: 'fresh', age_s: 10, bound_s: 300, total: 0, url: '/pages'},
  new_since_yesterday: {source: 'page_history,journal', state: 'fresh', age_s: 10, bound_s: 5400,
    sources: {pages: {source: 'page_history', state: 'fresh', age_s: 10, bound_s: 5400},
      journal: {source: 'journal', state: 'fresh', age_s: 10, bound_s: 5400}},
    total: 0, items: []},
  stands_still: {source: 'coordinators,projects,waiting_lessons', state: 'fresh', age_s: 10, bound_s: 60,
    sources: {areas: {state: 'fresh', age_s: 10, bound_s: 60}, projects: {state: 'fresh', age_s: 10, bound_s: 60}, waiting_lessons: {state: 'fresh', age_s: 10, bound_s: 60}},
    areas_without_lead: [], areas_without_lead_total: 0, idle_projects: [], idle_projects_total: 0,
    waiting_lessons: {state: 'fresh', age_s: 10, bound_s: 60, total: 0, oldest_at: null}},
  blocked: {source: 'coordinators,pull_requests,planning,sign_ins', state: 'fresh', age_s: 10, bound_s: 60,
    sources: {coordinators: {source: 'coordinators', state: 'fresh', age_s: 10, bound_s: 60, problem: false},
      pull_requests: {source: 'pull_requests', state: 'fresh', age_s: 10, bound_s: 60},
      planning: {source: 'planning', state: 'fresh', age_s: 10, bound_s: 60},
      sign_ins: {source: 'sign_ins', state: 'fresh', age_s: 10, bound_s: 60}},
    items: [], total: 0, private_count: 0, more_url: '/projects'},
  running_out: {source: 'ai_accounts', state: 'fresh', age_s: 60, bound_s: 900, items: [], total: 0, runs_out_count: 0, fine_count: 2, unknown_count: 0, more_url: '/subscriptions'},
  delivered: {source: 'milestones_history', state: 'fresh', age_s: 120, bound_s: 5400,
    sources: {milestones_history: {source: 'milestones_history', state: 'fresh', age_s: 120, bound_s: 5400}},
    items: [], total_24h: 0, private_24h_total: 0, unreadable_repositories: [], more_url: '/projects'},
  machinery: {source: 'alerts,telemetry', state: 'fresh', age_s: 10, bound_s: 60, ok: true,
    alerts: {source: 'alerts', state: 'fresh', age_s: 10, bound_s: 60, firing: 0, critical: 0, heartbeat: true, public_site_measured: true, problem: false},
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
    await refreshBrief();
    // Home fetches ONLY /api/monitor/brief/v1.
    assert.deepEqual(fetches, ['/api/monitor/brief/v1']);
    assert.match(document.getElementById('home-needs-content').innerHTML, /Nothing waits\./);
    assert.match(document.getElementById('home-problems-content').innerHTML, /Nothing you use is down/);

    // Without reloading, advancing clock past 60s turns sections stale with plain reader-clock wording.
    briefReading = {...briefReading, receivedAt: fixedNow, receivedMono: undefined, _heldElapsedS: 0};
    paintBrief(fixedNow + 70000);
    assert.match(document.getElementById('home-problems-content').innerHTML, /New numbers come in about half a minute/);

    // Focus preservation: setHtmlStable does not clobber an element containing document.activeElement.
    const focusedChild = {};
    const target = document.getElementById('home-new-content');
    target.contains = node => node === focusedChild;
    document.activeElement = focusedChild;
    const beforeFocus = target.innerHTML;
    setHtmlStable('home-new-content', '<p>replaced</p>');
    assert.equal(target.innerHTML, beforeFocus);
    document.activeElement = null;
    paintBrief(fixedNow + 3 * 5400000);
    assert.notEqual(target.innerHTML, beforeFocus);

    // Focus on a link inside home-runs-content defers DOM replacement until focus leaves.
    const linkNode = {tagName: 'A'};
    const runsEl = document.getElementById('home-runs-content');
    runsEl.contains = node => node === linkNode;
    const beforeRuns = runsEl.innerHTML;
    document.activeElement = linkNode;
    setHtmlStable('home-runs-content', '<p>newer</p>');
    assert.equal(runsEl.innerHTML, beforeRuns);
    document.activeElement = null;
    setHtmlStable('home-runs-content', '<p>newer</p>');
    assert.equal(runsEl.innerHTML, '<p>newer</p>');

    // Failed 503 refresh after a good brief keeps the last good reading and ages it while showing Couldn't refresh.
    const origFetch = globalThis.fetch;
    try {
      globalThis.fetch = async () => ({ok: false, status: 503, headers: {get: () => null}, text: async () => '{}'});
      await refreshBrief();
      assert.match(document.getElementById('last-refresh').textContent, /^Couldn't refresh,/);
      assert.equal(document.getElementById('refresh-retry').hidden, false);

      // A 403 refusal clears to unavailable once focus leaves.
      globalThis.fetch = async () => ({ok: false, status: 403, headers: {get: () => null}, text: async () => '{}'});
      const beforeRefuse = target.innerHTML;
      document.activeElement = focusedChild;
      await refreshBrief();
      assert.equal(target.innerHTML, beforeRefuse);
      document.activeElement = null;
      paintBrief(fixedNow + 7201000);
      assert.match(target.innerHTML, /not available in this view/);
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

    # Shared Gemini naming + account a/b mapping.
    _node(_DOM + _machinery_js_prelude() + r"""
assert.equal(Machinery.displayAgent('agy'), 'Gemini');
assert.equal(Machinery.displayAgent('codex'), 'codex');
assert.equal(Machinery.poolDisplayLabel('agy:gemini'), 'Gemini account a (Gemini)');
assert.equal(Machinery.poolDisplayLabel('agy:claude_gpt:b'), 'Gemini account b (Claude/GPT)');
assert.equal(Machinery.taskAccountPool({agent: 'agy', agy_account: 'b', model: 'claude-opus-5-5'}), 'Gemini account b (Claude/GPT)');
assert.equal(Machinery.taskAccountPool({agent: 'agy', agy_account: 'a', model: 'gemini-4-neon'}), 'Gemini account a (Gemini)');
assert.equal(Machinery.taskAccountPool({agent: 'agy', model: 'gemini-4-neon'}), 'Gemini (unspecified account)');
assert.equal(Machinery.taskAccountPool({agent: 'agy', model: 'claude-opus-5-5'}), 'Gemini (Claude/GPT, unspecified account)');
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


def test_subscriptions_page_shows_two_line_attention_first_accounts_and_closed_lists():
    """Defect class: Budget mounts Needs the owner, puts side pools ahead of routed accounts, prints jargon/UTC/ISO dates, shows zero on unreadable sources, or labels a 49-second row as old under a stale snapshot."""
    dashboards = machinery_path("api/dashboards")
    subs_html = (dashboards / "subscriptions.html").read_text(encoding="utf-8")
    assert "SubQ credit balance" not in subs_html
    assert "Current catalog models" not in subs_html
    assert "<body data-monitor-budget>" in subs_html

    _node(
        _DOM
        + _machinery_js_prelude()
        + _page_script("subscriptions.html", until="\nconst PANELS = [")
        + r"""
const now = Date.parse('2030-01-01T12:00:00Z');
Date.now = () => now;
const stripTags = s => String(s).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
const freshRow = (account, pool, extra = {}) => ({
  account, pool, reading: {status: 'fresh', age_s: 45, read_at: '2030-01-01T11:59:15Z'},
  used_pct: 36, target_used_pct: 40, resets_at: '2030-01-05T00:00:00Z',
  verdict: 'ok', in_flight: 2, sign_in: {status: 'signed_in', logged_in: true, servers: []}, ...extra,
});
const pace = {state: 'partial', age_s: 45, bound_s: 900, accounts: [
  freshRow('Claude a', 'claude:a', {verdict: 'too_slow', used_pct: 48}),
  freshRow('Codex b', 'codex:b', {verdict: 'too_fast', runs_out_at: '2030-01-03T06:00:00Z', resets_at: '2030-01-06T00:00:00Z',
    credits_left: {status: 'ok', balance: 0, unit: 'credits'}}),
  freshRow('Codex a', 'codex:a', {verdict: 'too_fast', runs_out_at: '2030-01-02T04:00:00Z', resets_at: '2030-01-06T00:00:00Z'}),
  freshRow('AGY Gemini', 'agy:gemini', {sign_in: {status: 'signed_in', logged_in: true, servers: [
    {server: 'host-peer', logged_in: true}, {server: 'peer-3', logged_in: false}]}}),
  freshRow('AGY b Claude/GPT', 'agy:claude_gpt:b', {verdict: 'used_up', exhausted: true, used_pct: 100, resets_at: '2030-01-02T10:00:00Z'}),
  {account: 'Claude b', pool: 'claude:b', reading: {status: 'unknown', age_s: null, read_at: null, reason: 'no_reading'},
    sign_in: {status: 'signed_in', logged_in: true}},
]};
const aiAccounts = {
  pool_configuration_readable: true,
  credit_pools: [
    {id: 'gemini:a:api_credit', account: 'Google AI plan a', unit: 'USD',
      left: {value: 63.72, source: 'estimate', age_s: 120}, expires_at: {value: '2030-02-01T00:00:00Z', source: 'estimate', age_s: 120}},
    {id: 'deepseek:api_credit', account: 'DeepSeek', unit: 'USD',
      left: {value: 0.97, source: 'provider', age_s: 60}, expires_at: {value: null, source: 'unknown', age_s: null}},
  ],
};
const reading = {ageHeader: '45', receivedAt: now};
const acctsHtml = renderAccounts(pace, reading, now, aiAccounts, {ageHeader: '0', receivedAt: now});
const poolsInOrder = [...acctsHtml.matchAll(/data-pool="([^"]+)"/g)].map(m => m[1]);
// Order: signed out, then routed accounts (by run-out time, unknown, lasts), then side pools (Claude/GPT).
assert.deepEqual(poolsInOrder, ['agy:gemini', 'codex:a', 'codex:b', 'claude:b', 'claude:a', 'agy:claude_gpt:b']);
assert.doesNotMatch(stripTags(acctsHtml), /\bAGY\b|\bUTC\b|\b2030-\d\d-\d\d\b|\bpp\/h\b|\bhost-peer\b|\bshould be\b|\bstale\b/i);
assert.doesNotMatch(acctsHtml, /Google AI plan a|DeepSeek/);
const card = pool => acctsHtml.match(new RegExp(`<a[^>]*data-pool="${pool}"[^>]*>[\\s\\S]*?</a>`))[0];
assert.doesNotMatch(acctsHtml, /<details[^>]* open\b/);
assert.match(card('agy:gemini'), /href="#account\/agy%3Agemini"/);
assert.match(card('agy:gemini'), /acct-s-word is-signed-out">signed out<[\s\S]*Signed out \(peer-3\)/);
assert.match(card('agy:claude_gpt:b'), /acct-s-word is-runs-out">runs out<[\s\S]*Used up now · full /);
assert.match(card('codex:a'), /acct-s-word is-runs-out">runs out<[\s\S]*Runs out /);
assert.match(card('codex:b'), /0 credits/);
assert.match(card('claude:b'), /acct-s-word is-unknown">unknown<[\s\S]*No reading yet/);
assert.match(card('claude:a'), /acct-s-word is-lasts">lasts<[\s\S]*52 % left · full /);
// Budget detail view (/subscriptions#account/<name>) serves one-sentence answer, facts, technical details, and not-found.
const gemDetail = accountDetailSpec('agy:gemini');
assert.equal(gemDetail.title, 'Gemini account a (Gemini)');
assert.match(gemDetail.summary, /Signed out \(peer-3\)/);
assert.match(gemDetail.factsHtml, /second server/);
assert.match(gemDetail.technicalHtml, /Pool: agy:gemini/);
assert.equal(accountDetailSpec('Codex a').title, 'Codex a');
assert.equal(accountDetailSpec('does-not-exist').notFound, true);
assert.match(budgetListSpec('budget').title, /Accounts running out early: 4/);

// Whole-snapshot old reading says so once above the list and never repeats it or calls a 45-second row old.
const staleHtml = renderAccounts({...pace, state: 'stale'}, {ageHeader: '1500', receivedAt: now}, now, aiAccounts, {ageHeader: '0', receivedAt: now}).replace(/<[^>]+>/g, '');
assert.match(staleHtml, /The last check is too old to show \(25 minutes\)/);
assert.equal((staleHtml.match(/Too old to show \(25 minutes\)/g) || []).length, 0);
assert.doesNotMatch(staleHtml, /52 % left|Runs out 2 January|45 seconds/);
assert.match(renderAccounts(null, reading, now, null, null), /The accounts could not be read\./);

// Prepaid API credits closed list shows plain summary, local dates, figure ages, and no zero on unreadable config.
const prepaidHtml = renderPrepaidCredits(aiAccounts, now);
assert.match(prepaidHtml, /<details class="budget-fold"[^>]*>/);
assert.doesNotMatch(prepaidHtml, /<details[^>]* open\b/);
assert.match(prepaidHtml, /Prepaid API credits[\s\S]*2 credits/);
assert.match(prepaidHtml, /63\.72 USD[\s\S]*2 minutes ago[\s\S]*Our own end date/);
assert.match(prepaidHtml, /0\.97 USD[\s\S]*1 minute ago/);
assert.doesNotMatch(prepaidHtml, /\bUTC\b|\b2030-\d\d-\d\d\b|\bpools?\b/i);
const unreadablePrepaid = renderPrepaidCredits({pool_configuration_readable: false, credit_pools: []}, now);
assert.match(unreadablePrepaid, /could not be read/);
assert.doesNotMatch(unreadablePrepaid, /0 pools|0 credits/);
// Stale prepaid balances and failed probes withhold amounts, and Codex grant estimate + warning stay visible.
const stalePrepaid = renderPrepaidCredits(
  {pool_configuration_readable: true, credit_pools: [
    {id: 'deepseek:api_credit', account: 'DeepSeek', unit: 'USD', left: {value: 42.5, source: 'provider', age_s: 901}},
    {id: 'openrouter:api_credit', account: 'OpenRouter', unit: 'USD', left: {value: 19.0, source: 'provider', age_s: 60}},
  ]}, now,
  {staleAfterS: 900, budget: {
    diagnostics: {stale_threshold_s: 900},
    api_accounts: {openrouter: {freshness: 'stale_last_good', age_s: 60}},
    codex_api_credit: {source: 'dispatch_token_estimate', freshness: 'fresh', age_s: 10, starts_on: '2029-12-02',
      usage_daily_usd: 1.5, usage_usd: 185, estimated_remaining_usd: 15, reference_budget_usd: 200, status: 'near_cap'},
  }},
);
assert.doesNotMatch(stalePrepaid, /42\.5 USD|19 USD/);
assert.match(stalePrepaid, /too old to show/);
assert.match(stalePrepaid, /Codex API \(since 2 December\)/);
assert.match(stalePrepaid, /\$15 USD left[\s\S]*credit warning/);
const fakeAge = {dataset: {figureAge: '60', figureReceived: String(now)}, textContent: '1 minute ago'};
document.querySelectorAll = sel => sel === '[data-figure-age]' ? [fakeAge] : [];
tickFigureAges(now + 180000);
assert.equal(fakeAge.textContent, '4 minutes ago');

// Usage renders Usage now and Details as closed lists, keeps owner email errors visible, and preserves disclosures on 503.
const usageHtml = renderUsage({providers: []}, {diagnostics: {stale: false}, unattributed_in_flight: 1, pools: {}},
  {state: 'ok', accounts: [], servers: [{account: 'Codex a', server: 'host-peer', owner_email_error: 'refused'}]});
assert.doesNotMatch(usageHtml, /<details[^>]* open\b/);
assert.match(usageHtml, /Usage now[\s\S]*not measured yet/);
assert.doesNotMatch(usageHtml, /0 pools|0 accounts/);
assert.match(usageHtml, /Details[\s\S]*2 notes/);
assert.match(usageHtml, /1 running task\(s\) recorded no subscription account/);
assert.match(usageHtml, /Sign-in alert email for Codex a \(second server\): refused\./);
assert.doesNotMatch(usageHtml, /id="limits-summary"|API account balances/);

// Live tick detects sign-in expiry passing between reads and redraws the account as signed out.
const expiringPace = {state: 'fresh', age_s: 10, bound_s: 900, accounts: [
  freshRow('Claude a', 'claude:a', {verdict: 'ok', sign_in: {status: 'signed_in', logged_in: true, expires_at: '2030-01-01T12:00:10Z', servers: []}}),
]};
const paceReading = {data: expiringPace, ageHeader: '10', boundHeader: '900', state: 'fresh', receivedAt: now};
const aiReading = {data: aiAccounts, ageHeader: '0', boundHeader: '900', state: 'fresh', receivedAt: now};
const paceBox = {innerHTML: ''};
const origGetById = document.getElementById;
document.getElementById = id => id === 'brief-pace-content' ? paceBox : origGetById(id);
try {
  accounts.readings = [paceReading, aiReading];
  accounts.budgetMask = budgetDeadlineMask(expiringPace, aiAccounts, aiReading, now);
  paceBox.innerHTML = accounts.render(expiringPace, aiAccounts, [paceReading, aiReading], now);
  assert.match(paceBox.innerHTML, /acct-s-word is-lasts">lasts</);
  accounts.onTick(accounts, {}, null, now + 15000);
  assert.match(paceBox.innerHTML, /acct-s-word is-signed-out">signed out</);
} finally {
  document.getElementById = origGetById;
}

// HTTP 503 on usage or voice-limits preserves the named closed disclosures and Retry button.
{
  const fullScript = require('node:fs').readFileSync(
"""
        + json.dumps(str(dashboards / "subscriptions.html"))
        + r""", 'utf8').split('<script src="/machinery.js"></script>')[1].split('<script>')[1].split('runner.start();')[0];
  const errPanels = new Function('Machinery', fullScript + '\nreturn PANELS;')(Machinery);
  const usageErr = errPanels[1].renderError(new Error('/api/state/routing-budget?include_subscriptions=true: HTTP 503'));
  assert.match(usageErr, /data-fold-key="pool-burn"[\s\S]*Usage now[\s\S]*could not be read[\s\S]*data-retry-panel="usage"/);
  assert.match(usageErr, /data-fold-key="details"[\s\S]*Details[\s\S]*could not be read[\s\S]*data-retry-panel="usage"/);
  const voiceErr = errPanels[2].renderError(new Error('/api/provider-limits/v1: HTTP 503'));
  assert.match(voiceErr, /data-fold-key="voice-limits"[\s\S]*Voice models[\s\S]*could not be read[\s\S]*data-retry-panel="voice-limits"/);
}

// Needs the owner does not mount on Budget (data-monitor-budget).
{
  const vm = require('node:vm');
  const fs = require('node:fs');
  let mounted = false, fetched = false;
  let ready = null;
  const fakeDoc = {
    documentElement: {dataset: {}},
    body: {hasAttribute: a => a === 'data-monitor-budget'},
    addEventListener: (ev, fn) => { if (ev === 'DOMContentLoaded') ready = fn; },
    getElementById: () => null,
    querySelector: sel => sel === 'main' ? {insertBefore: () => { mounted = true; }, firstChild: null} : null,
    createElement: () => ({setAttribute() {}, querySelector() { return null; }, querySelectorAll() { return []; }}),
  };
  const ctx = {
    document: fakeDoc,
    fetch: () => { fetched = true; return Promise.resolve({ok: true, text: async () => '{}'}); },
    setInterval: () => 0, clearInterval: () => {}, setTimeout: () => 0, clearTimeout: () => {},
    console, Date, Math, JSON, Object, Array, Number, String, Boolean, RegExp, Map, Set, Promise, Intl, URL, Error,
  };
  ctx.globalThis = ctx;
  vm.runInNewContext(fs.readFileSync(
"""
        + json.dumps(str(dashboards / "machinery.js"))
        + r""", 'utf8'), ctx);
  assert.equal(typeof ready, 'function');
  ready();
  assert.equal(mounted, false, 'Budget must not mount Needs the owner');
  assert.equal(fetched, false, 'Budget must not fetch owner waits');
}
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
    assert re.search(r"\.stacked\s+td\s*\{[^}]*display:\s*block\s*;", mobile), (
        "stacked cells must be display: block, never flex, so inline links do not split into 1-letter columns"
    )
    assert not re.search(r"\.stacked\s+td\b[^}]*display:\s*flex", mobile)
    assert re.search(r"\.stacked\s+td::before\s*\{[^}]*display:\s*block\s*;", mobile)
    # Defect class (#2598 F2): long stale/failed refresh lines must not wrap header-utils onto a 3rd row (>120px).
    assert re.search(r"\.header-utils\s*\{[^}]*flex-wrap:\s*nowrap\s*;", mobile)
    assert re.search(r"\.header-utils\s+\.refresh\s*\{[^}]*flex-wrap:\s*nowrap\s*;", mobile)
    assert re.search(r"#last-refresh\s*\{[^}]*text-overflow:\s*ellipsis\s*;", mobile)


def test_home_needs_rule_prevents_contradictions_and_separates_problems():
    """Defect class (#3973 AC-01): Needs you prints 'Nothing waits.' while a question, surprise, sign-in, or
    owner alert waits or while a source is unreadable; or Problems prints 'Nothing you use is down' when a source is unmeasured."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nstartBrief();") + r"""
const now = new Date(2026, 11, 30, 14, 0, 0).getTime();
const obsNow = new Date(now - 5000).toISOString();
const fresh = {state: 'fresh', age_s: 5, bound_s: 180, observed_at: obsNow};

// 1. All readable and empty -> "Nothing waits." in Needs you; "Nothing you use is down" in Problems.
const quietBrief = {
  needs_answer: {...fresh, total: 0, items: []},
  prompt_surprises: {...fresh, total: 0, items: []},
  blocked: {
    ...fresh,
    sources: {coordinators: fresh, pull_requests: fresh, planning: fresh, sign_ins: fresh},
    items: [
      {kind: 'coordinator', title: 'Our films', detail: 'ended without a successor', who: 'CTO'},
      {kind: 'pull_request', project_name: 'machinery', title: 'Fix CI', detail: 'checks failed', who: 'Nobody'},
    ],
  },
  machinery: {alerts: {...fresh, firing: 0, heartbeat: true, public_site_measured: true, items: []}, failures: {...fresh, failed_work: 0}},
};
const needsQuiet = renderNeeds(quietBrief, null, now);
assert.equal(needsQuiet.heading, 'Needs you');
assert.match(needsQuiet.html, /Nothing waits\./);
assert.doesNotMatch(needsQuiet.html, /Our films|Fix CI/);

const quietProblems = renderProblems(quietBrief, null, now);
assert.equal(quietProblems.hasDown, false);
assert.match(quietProblems.html, /Nothing you use is down\. · 2 small problems wait/);
assert.match(quietProblems.html, /href="\/telemetry#errors"/);

// Without PublicSiteDown measured, Problems states "Not measured: the learning site." and distinguishes running repairs vs waiting problems.
const siteUnmeasured = renderProblems({
  machinery: {alerts: {...fresh, firing: 2, heartbeat: true, public_site_measured: false, items: [
    {alertname: 'Bg1', severity: 'warning', title: 'Check 1', repairing: true, count: 1, subjects: []},
    {alertname: 'Bg2', severity: 'warning', title: 'Check 2', count: 1, subjects: []},
  ]}, failures: {...fresh, failed_work: 0}},
  blocked: {sources: {coordinators: fresh, pull_requests: fresh}, items: []},
}, null, now);
assert.match(siteUnmeasured.html, /Nothing we measure is down\. Not measured: the learning site\. · 1 small repair runs, 1 small problem waits/);

// 2. Question (even with empty links -> gets Answer link), 2 judged-missing surprises FIRST, 5 unshown collapsed
//    into ONE line ("5 surprises were not shown to you yet"), sign-in, and needs_owner alert -> exact line count!
const activeBrief = {
  needs_answer: {...fresh, total: 1, items: [
    {id: 'C-1', lane: 'devops', what: 'May the second server restart at 14:00?', since: obsNow, links: []},
  ]},
  prompt_surprises: {...fresh, total: 7, needs_verdict_total: 2, unshown_total: 5, items: [
    {kind: 'needs_verdict', title: 'Ukrainian idioms map', project: 'Learn Ukrainian', private: false, day: '2026-12-30', url: '/prompts'},
    {kind: 'needs_verdict', title: 'Learn Ukrainian grammar card', project: 'Learn Ukrainian', private: false, day: '2026-12-29', url: '/prompts'},
    {kind: 'unshown', title: null, project: null, private: true, day: '2026-12-29', url: '/prompts'},
  ]},
  blocked: {
    ...fresh,
    sources: {coordinators: fresh, pull_requests: fresh, planning: fresh, sign_ins: fresh},
    items: [{kind: 'sign_in', title: 'codex:b-sub', pool_id: 'codex:b-sub', detail: 'sign in again, it does not work now', urgent: true}],
  },
  machinery: {
    alerts: {...fresh, firing: 1, heartbeat: true, items: [
      {alertname: 'CliSignedOut', severity: 'critical', title: 'Sign in to Codex', meaning: 'Codex cannot run until signed in.',
       owner: 'CTO', needs_owner: true, down_for_owner: false, since: obsNow, count: 1, subjects: []},
    ]},
    failures: {...fresh, failed_work: 0},
  },
};
const needsActive = renderNeeds(activeBrief, null, now);
assert.equal(needsActive.heading, 'Needs you: 6');
assert.match(needsActive.html, /Sign in to Codex b/);
assert.match(needsActive.html, /May the second server restart at 14:00\?/);
assert.match(needsActive.html, /href="https:\/\/claude\.ai\/code"[^>]*>Answer<\/a>/);
assert.match(needsActive.html, /Ukrainian idioms map/);
assert.match(needsActive.html, /Your word is missing: loved, liked or no/);
assert.match(needsActive.html, /Servers and security/);
assert.doesNotMatch(needsActive.html, /Nothing waits|\bdevops\b/);
// Full rows include the collapsed unshown line and never repeat project name twice on "Learn Ukrainian grammar card".
const allActiveRows = needsActive.rows.join('');
assert.match(allActiveRows, /5 surprises were not shown to you yet/);
assert.doesNotMatch(allActiveRows, /Learn Ukrainian grammar card<\/b><span class="home-who">[^<]*Learn Ukrainian/);

// 2b. Two judged-missing surprises + 5 unshown -> heading counts exactly 3 lines!
const surprises3 = renderNeeds({
  needs_answer: {...fresh, total: 0, items: []},
  prompt_surprises: {...fresh, total: 7, needs_verdict_total: 2, unshown_total: 5, items: [
    {kind: 'needs_verdict', title: 'Map A', project: 'Learn Ukrainian', private: false, day: '2026-12-30', url: '/prompts'},
    {kind: 'needs_verdict', title: 'Map B', project: 'Learn Ukrainian', private: false, day: '2026-12-29', url: '/prompts'},
  ]},
  blocked: {sources: {sign_ins: fresh}, items: []},
  machinery: {alerts: {...fresh, items: []}},
}, null, now);
assert.equal(surprises3.heading, 'Needs you: 3');
assert.match(surprises3.html, /5 surprises were not shown to you yet/);
assert.ok(surprises3.html.indexOf('Map A') < surprises3.html.indexOf('5 surprises were not shown to you yet'));

// 3. Surprise alone (0 questions) STILL prevents "Nothing waits.".
const surpriseOnly = renderNeeds({
  needs_answer: {...fresh, total: 0, items: []},
  prompt_surprises: {...fresh, total: 1, unshown_total: 1, items: [
    {kind: 'unshown', title: null, project: 'KubeDojo', private: false, day: '2026-12-30', url: '/prompts'},
  ]},
  blocked: {sources: {sign_ins: fresh}, items: []},
  machinery: {alerts: {...fresh, items: []}},
}, null, now);
assert.equal(surpriseOnly.heading, 'Needs you: 1');
assert.match(surpriseOnly.html, /1 surprise was not shown to you yet/);
assert.doesNotMatch(surpriseOnly.html, /Nothing waits/);

// 4. Unreadable sources in Needs you: says what could not be read, NO number, NEVER "Nothing waits." —
//    including when ONLY machinery.alerts is unknown!
const needsUnread = renderNeeds({
  needs_answer: {state: 'unknown', total: null, items: []},
  prompt_surprises: {state: 'unknown', total: null, items: []},
  blocked: {sources: {sign_ins: {state: 'unknown'}}, items: []},
  machinery: {alerts: {state: 'unknown', items: []}},
}, null, now);
assert.equal(needsUnread.heading, 'Needs you');
assert.match(needsUnread.html, /Could not read questions waiting for you, regular prompt surprises, account sign-ins, alerts/);
assert.doesNotMatch(needsUnread.html, /Nothing waits|:\s*0/);

const alertsOnlyUnread = renderNeeds({
  needs_answer: {...fresh, total: 0, items: []},
  prompt_surprises: {...fresh, total: 0, items: []},
  blocked: {sources: {sign_ins: fresh}, items: []},
  machinery: {alerts: {state: 'unknown', items: []}},
}, null, now);
assert.equal(alertsOnlyUnread.heading, 'Needs you');
assert.match(alertsOnlyUnread.html, /Could not read alerts/);
assert.doesNotMatch(alertsOnlyUnread.html, /Nothing waits/);
// Opening #list/needs when alerts are unreadable must also show the incomplete state, never "Nothing waits."
briefReading = {data: {needs_answer: {...fresh, total: 0, items: []}, prompt_surprises: {...fresh, total: 0, items: []}, blocked: {sources: {sign_ins: fresh}, items: []}, machinery: {alerts: {state: 'unknown', items: []}}}};
latestRendered = {needs: alertsOnlyUnread, still: null, fresh: null};
const needsListBody = latestRendered.needs?.rows?.length ? `${latestRendered.needs.notesHtml || ""}<ul class="home-list home-link-list">${latestRendered.needs.rows.join("")}</ul>` : (latestRendered.needs?.html || '<p class="home-quiet">Nothing waits.</p>');
assert.match(needsListBody, /Could not read alerts/);
assert.doesNotMatch(needsListBody, /Nothing waits/);

const signInPartial = renderNeeds({
  needs_answer: {...fresh, total: 0, items: []},
  prompt_surprises: {...fresh, total: 0, items: []},
  blocked: {sources: {sign_ins: {state: 'partial', age_s: 5, bound_s: 1200, reason: 'some_sign_ins_unreadable'}}, items: []},
  machinery: {alerts: {...fresh, items: []}},
}, null, now);
assert.equal(signInPartial.heading, 'Needs you');
assert.match(signInPartial.html, /Some account sign-ins could not be read\./);
assert.doesNotMatch(signInPartial.html, /Nothing waits/);

// Sign-in item without pool_id still links to clean account name (not "Codex a on main").
const signInClean = renderNeeds({
  needs_answer: {...fresh, total: 0, items: []},
  prompt_surprises: {...fresh, total: 0, items: []},
  blocked: {sources: {sign_ins: fresh}, items: [{kind: 'sign_in', account: 'Codex a', pool_id: 'codex:sub', title: 'Codex a on main', detail: 'sign in again', urgent: true}]},
  machinery: {alerts: {...fresh, items: []}},
}, null, now);
assert.match(signInClean.html, /href="\/subscriptions#account\/codex%3Asub"/);
assert.doesNotMatch(signInClean.html, /on%20main/);

// 5. Problems: unmeasured source -> "Nothing we measure is down. Not measured: <names>." (never "Nothing you use is down").
const partialProbs = renderProblems({
  machinery: {alerts: {state: 'unknown'}, failures: {...fresh, failed_work: 0}},
  blocked: {sources: {coordinators: fresh, pull_requests: {state: 'unknown'}}, items: []},
}, null, now);
assert.equal(partialProbs.hasDown, false);
assert.match(partialProbs.html, /Nothing we measure is down\. Not measured: Alerts, Pull requests\./);
assert.doesNotMatch(partialProbs.html, /Nothing you use is down/);

// 6. Problems: red ONLY when down_for_owner is true, naming title, who repairs it, since when, linking to /telemetry#errors.
const downProbs = renderProblems({
  machinery: {
    alerts: {...fresh, firing: 2, heartbeat: true, items: [
      {alertname: 'LearningSiteDown', severity: 'critical', title: 'The learning site is down',
       owner: 'devops', down_for_owner: true, needs_owner: false, since: obsNow, count: 1, subjects: []},
      {alertname: 'OwnCheck1', severity: 'warning', title: 'Probe failed',
       owner: 'devops', down_for_owner: false, own_check: true, since: obsNow, count: 1, subjects: []},
    ]},
    failures: {...fresh, failed_work: 0},
  },
  blocked: {sources: {coordinators: fresh, pull_requests: fresh}, items: []},
}, null, now);
assert.equal(downProbs.hasDown, true);
assert.match(downProbs.html, /is-down/);
assert.match(downProbs.html, /The learning site is down — Servers and security, today, /);
assert.match(downProbs.html, /href="\/telemetry#errors"/);
""")


def test_home_stands_still_new_since_yesterday_accounts_and_busy_day_rules():
    """Defect class (#3973 AC-01, AC-02): Stands still, New since yesterday, Accounts, or Works now drops
    unreadable warnings, prints forbidden jargon/ISO dates/Google estimate dates, or exceeds busy-day line caps."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nstartBrief();") + r"""
const now = new Date(2026, 11, 30, 14, 0, 0).getTime();
const obsNow = new Date(now - 5000).toISOString();
const obs28h = new Date(now - 28 * 3600 * 1000).toISOString();
const fresh = {state: 'fresh', age_s: 5, bound_s: 180, observed_at: obsNow};

// 1. Stands still: areas without lead say "The CTO still has to say why." (no lead quote, no "no reason written down");
//    stalled areas with a lead say "Its lead still has to say why."; idle projects stay on one line; waiting lessons link to /pages.
const stillOut = renderStandsStill({
  stands_still: {
    ...fresh,
    sources: {areas: fresh, projects: fresh, waiting_lessons: fresh},
    areas_without_lead: [
      {name: 'History and lives', owner_state: 'unowned', owner_reason: null, url: '/fleet#owners'},
      {name: 'Our films', owner_state: 'ended_without_successor', since: '2026-12-29T10:00:00Z', owner_reason: null, url: '/fleet#owners'},
    ],
    areas_without_lead_total: 2,
    stalled_areas: [
      {name: 'Folk stories', owner_state: 'waits', has_lead: true, since: '2026-12-29T10:00:00Z', owner_reason: null, url: '/fleet#owners'},
    ],
    stalled_areas_total: 1,
    idle_projects: [
      {name: 'KubeDojo', reason: null},
      {name: 'kubedojo-labs', reason: null},
      {name: 'ukrainian-llm-eval', reason: null},
    ],
    idle_projects_total: 3,
    waiting_lessons: {
      ...fresh, total: 21, oldest_at: '2026-12-27T09:00:00Z', url: '/pages',
      by_kind: [
        {kind: 'a1', label: 'A1 lessons', singular: 'A1 lesson', count: 19, url: '/pages'},
        {kind: 'life', label: 'lives', singular: 'life', count: 2, url: '/pages'},
      ],
    },
  },
}, null, now);
assert.match(stillOut.html, /Our films: no lead since yesterday\.<\/b> <span class="home-who">The CTO still has to say why\.<\/span>/);
assert.match(stillOut.html, /History and lives: no lead\.<\/b> <span class="home-who">The CTO still has to say why\.<\/span>/);
assert.match(stillOut.html, /Folk stories: stands still since yesterday\.<\/b> <span class="home-who">Its lead still has to say why\.<\/span>/);
assert.doesNotMatch(stillOut.html, /no reason written down|\u201C/);
assert.match(stillOut.html, /href="\/projects#projects"[^>]*><span class="home-row-text">Nobody works on KubeDojo, KubeDojo labs, Ukrainian test for models/);
assert.match(stillOut.html, /href="\/pages"[^>]*><span class="home-row-text"><b>19 written A1 lessons and 2 lives wait, the oldest since 27 December<\/b>/);

// Warming state (freshly started server before page-live finishes first read) says "Waiting lessons are being counted.", NOT "Could not read".
const stillWarming = renderStandsStill({
  stands_still: {
    ...fresh, sources: {areas: fresh, projects: fresh, waiting_lessons: {state: 'unknown', reason: 'page_live_reading'}},
    areas_without_lead: [], idle_projects: [],
    waiting_lessons: {state: 'unknown', reason: 'page_live_reading', warming: true, total: null, by_kind: []},
  },
}, null, now);
assert.match(stillWarming.html, /Waiting lessons are being counted\./);
assert.doesNotMatch(stillWarming.html, /Could not read|Nothing stands still/);

// Stands still unreadable state: says what could not be read, never "Nothing stands still." or 0.
const stillUnread = renderStandsStill({
  stands_still: {
    state: 'unknown',
    sources: {areas: {state: 'unknown'}, projects: {state: 'unknown'}, waiting_lessons: {state: 'unknown'}},
    areas_without_lead: [], idle_projects: [], waiting_lessons: {state: 'unknown', total: null},
  },
}, null, now);
assert.match(stillUnread.html, /Could not read areas without a lead, idle projects, waiting lessons/);
assert.doesNotMatch(stillUnread.html, /Nothing stands still|0 written/);

// 2. New since yesterday: at most 5 lines + "All 25" + "7 lessons not read yet" as last line.
const newItems = Array.from({length: 25}, (_, i) => i % 2 === 0
  ? {kind: 'page', title: `Lesson ${i + 1}`, what_changed: 'Added audio check.', version: '1.2', at: obsNow, url: `https://learn-ukrainian.github.io/a1/lesson-${i + 1}/`}
  : {kind: 'journal', project: 'machinery', title: `Landed change ${i + 1}`, at: obsNow, url: `https://github.com/agentic-machinery/machinery/pull/${4100 + i}`}
);
const newOut = renderNewSinceYesterday({
  new_since_yesterday: {
    ...fresh, sources: {pages: fresh, journal: fresh}, total: 25, items: newItems,
  },
  unread_lessons: {...fresh, total: 7, url: '/pages'},
}, null, now);
assert.equal(newOut.heading, 'New since yesterday: 25');
assert.equal((newOut.html.match(/<li>/g) || []).length, 5);
assert.match(newOut.html, /href="#list\/new-since-yesterday">All 25/);
assert.match(newOut.html, /href="https:\/\/learn-ukrainian\.github\.io\/a1\/lesson-1\/"/);
assert.match(newOut.html, /v1\.2 · Added audio check\./);
assert.match(newOut.html, /Machinery · today, /);
assert.match(newOut.html, /7 lessons not read yet/);
assert.ok(newOut.html.indexOf('All 25') < newOut.html.indexOf('7 lessons not read yet'));

// Unreadable page history omits exact total and says so.
const newUnread = renderNewSinceYesterday({
  new_since_yesterday: {
    state: 'partial', sources: {pages: {state: 'unknown'}, journal: fresh}, total: null, items: [],
  },
  unread_lessons: {state: 'unknown', total: null},
}, null, now);
assert.equal(newUnread.heading, 'New since yesterday');
assert.match(newUnread.html, /Could not read page history/);
assert.doesNotMatch(newUnread.html, /:\s*0|Nothing new since yesterday/);

// Aged empty partial journal stays incomplete and NEVER turns into "Nothing new since yesterday."
const agedPartialNew = renderNewSinceYesterday({
  new_since_yesterday: {
    state: 'partial',
    sources: {pages: fresh, journal: {state: 'partial', coverage_incomplete: true, age_s: 5, bound_s: 180, observed_at: obsNow}},
    total: null, items: [],
  },
  unread_lessons: {...fresh, total: 0, url: '/pages'},
}, {ageHeader: 500, receivedAt: now}, now);
assert.equal(agedPartialNew.heading, 'New since yesterday');
assert.doesNotMatch(agedPartialNew.html, /Nothing new since yesterday|:\s*0/);

// 3. Accounts: up to 12 working single-line rows, trouble first, short names, Google credit says "end not known, see AI Studio" never a date!
const acctsOut = renderAccounts({
  pace: {
    ...fresh,
    accounts: [
      {pool: 'claude:a', account: 'Claude a', reading_status: 'fresh', used_pct: 20, verdict: 'ok', resets_at: '2027-01-05T00:00:00Z'},
      {pool: 'codex:b-sub', account: 'Codex b', reading_status: 'fresh', used_pct: 60, verdict: 'ok', sign_in: {servers: [{logged_in: false}]}},
      {pool: 'agy:gemini:b', account: 'AGY b Gemini', reading_status: 'fresh', used_pct: 100, exhausted: true, verdict: 'used_up', resets_at: '2027-01-02T12:00:00Z'},
      {pool: 'codex:sub', account: 'Codex a', reading_status: 'fresh', used_pct: 72, verdict: 'too_fast', runs_out_at: '2026-12-31T18:00:00Z', resets_at: '2027-01-04T00:00:00Z'},
      {pool: 'grok:bot', account: 'Grok', reading_status: 'missing', used_pct: null, verdict: 'unknown'},
      ...Array.from({length: 9}, (_, i) => ({pool: `extra:${i}`, account: `Extra ${i + 1}`, reading_status: 'fresh', used_pct: 10 + i, verdict: 'ok'})),
    ],
    credit_pools: [
      {id: 'gemini:a:api_credit', account: 'Google AI plan a', unit: 'USD', left: {value: 145}, expiry: {value: '2027-01-15T00:00:00Z'}},
    ],
  },
  running_out: {
    ...fresh,
    items: [
      {id: 'gemini:a:api_credit', account: 'Google AI plan a', window: 'credit', category: 'unspent', balance: 317, unit: 'USD', comes_back_at: '2027-01-15T00:00:00Z'},
      {id: 'claude:b:credit', account: 'Claude b', window: 'credit', category: 'unspent', balance: 50, unit: 'USD', comes_back_at: '2027-01-15T00:00:00Z'},
      {id: 'claude:extra', account: 'Claude extra credit', window: 'credit', category: 'unspent', balance: 40, unit: 'USD', comes_back_at: '2027-01-03T00:00:00Z'},
    ],
  },
}, null, now);
assert.equal((acctsOut.html.match(/<li>/g) || []).length, 12);
assert.match(acctsOut.html, /href="\/subscriptions#list\/all">All 14/);
assert.ok(acctsOut.html.indexOf('Codex b') < acctsOut.html.indexOf('Gemini b'));
assert.ok(acctsOut.html.indexOf('Gemini b') < acctsOut.html.indexOf('Codex a'));
assert.ok(acctsOut.html.indexOf('Codex a') < acctsOut.html.indexOf('Grok bot'));
assert.ok(acctsOut.html.indexOf('Grok bot') < acctsOut.html.indexOf('Claude a'));
assert.match(acctsOut.html, /Gemini b<\/span><span class="acct-p">0%<\/span><span class="acct-s is-bad">back 2 January<\/span>/);
assert.doesNotMatch(acctsOut.html, /\b2027\b/);
assert.match(acctsOut.html, /Codex a<\/span><span class="acct-p">28%<\/span><span class="acct-s is-warn">out tomorrow/);
assert.match(acctsOut.html, /Claude a<\/span><span class="acct-p">80%<\/span><span class="acct-s is-ok">enough/);
assert.match(acctsOut.html, /Gemini a<\/b>: \$317 prepaid, end not known, see AI Studio/);
assert.doesNotMatch(acctsOut.html, /Google AI plan a|Claude b<\/b>: \$50|15 January|2027-01-15/);
assert.match(acctsOut.html, /Claude extra credit<\/b>: \$40 prepaid, ends 3 January/);

// Unreadable accounts shows warning, no number.
const acctsUnread = renderAccounts({pace: {state: 'unknown'}, running_out: {state: 'unknown'}}, null, now);
assert.match(acctsUnread.html, /Could not read accounts/);

// Refill boundary aging: once resets_at passes, Home stops showing old 0% / exhausted balance (matches Accounts).
const acctsRefilled = renderAccounts({
  pace: {
    ...fresh,
    accounts: [
      {pool: 'codex:a', account: 'Codex a', reading: {status: 'fresh', age_s: 5, read_at: obsNow},
       used_pct: 100, exhausted: true, verdict: 'used_up', resets_at: new Date(now - 60 * 1000).toISOString()},
    ],
  },
}, null, now);
assert.match(acctsRefilled.html, /Codex a<\/span><span class="acct-p">—<\/span><span class="acct-s is-muted">refill passed<\/span>/);
assert.doesNotMatch(acctsRefilled.html, /0%|empty|back /);

// 4. Stale reading (28 hours old) uses shared formatOldReading sentence, never bare "stale".
const staleRuns = renderRuns({
  running: {state: 'stale', age_s: 28 * 3600, bound_s: 180, observed_at: obs28h, total: 3, items: []},
}, null, now);
assert.match(staleRuns.html, /Counted yesterday, 10:00\. New numbers come in about half a minute\./);
assert.doesNotMatch(staleRuns.html, /\bstale\b/i);

// 5. Forbidden words check across all rendered Home text on a busy day.
const allText = [stillOut.html, newOut.html, acctsOut.html, staleRuns.html]
  .join(' ').replace(/<[^>]+>/g, ' ');
for (const banned of [/\btask\b/i, /\bdispatch\b/i, /\blane\b/i, /\bseat\b/i, /\bpool\b/i, /\bepic\b/i, /\bstale\b/i, /\bdegraded\b/i, /\bbound\b/i, /\bUTC\b/, /\b2026-12-\d\d\b/, /\bfeat\([^)]+\):/i]) {
  assert.doesNotMatch(allText, banned, `Forbidden wording matched ${banned}`);
}
""")


def test_home_names_every_running_agent_and_never_shows_an_unread_store_as_idle():
    """Defect class (#3973): Works now links each catalog project to /projects#project-<key> (matching projects.html),
    writes Machinery with capital M, gives plain sentence for missing peer server, and omits exact total when partial/unread."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nstartBrief();") + r"""
const now = new Date(2026, 11, 30, 14, 0, 0).getTime();
const obsNow = new Date(now - 5000).toISOString();
const fresh = {state: 'fresh', age_s: 5, bound_s: 180, observed_at: obsNow};
const brief = {
  projects: {projects: [
    {key: 'machinery', name: 'Machinery'},
    {key: 'lu', name: 'Learn Ukrainian'},
  ]},
  running: {
    ...fresh, total: 5, waiting: 1,
    items: [
      {task_id: 'lu-1', project: 'Learn Ukrainian', private: false, title: 'Add voices', state: 'working'},
      {task_id: 'm-1', project: 'machinery', private: false, title: 'Tighten Home layout', state: 'working'},
      {task_id: 'priv-task-7', project: 'Private infrastructure', private: true, area: 'Servers and security', title: 'SECRET TITLE', title_withheld: true, state: 'working'},
      {task_id: 'priv-task-8', project: 'Private infrastructure', private: true, area: null, title: null, title_withheld: false, state: 'working'},
      {task_id: 'infra-approved-1', project: 'machinery-infra', private: true, title: 'Renew host certificate', title_withheld: false, state: 'working'},
      {task_id: 'wait-1', project: 'machinery', private: false, title: 'Queued cleanup', state: 'waiting'},
      {task_id: 'fail-1', project: 'machinery', private: false, title: 'Repair check', state: 'working'},
    ],
  },
  blocked: {sources: {coordinators: {planned_starts: [
    {name: 'A1 lessons', at: obsNow},
  ]}}},
};
const out = renderRuns(brief, null, now);
assert.equal(out.heading, 'Works now: 5 agents');
assert.doesNotMatch(out.html, /<details|SECRET TITLE/);
assert.match(out.html, /href="\/projects#project-machinery"[^>]*><span class="home-row-text"><b>Machinery<\/b><span class="home-who">Repair check, Tighten Home layout<\/span><\/span><i class="home-num">2<\/i>/);
assert.match(out.html, /href="\/projects#project-lu"[^>]*><span class="home-row-text"><b>Learn Ukrainian<\/b><span class="home-who">Add voices<\/span><\/span><i class="home-num">1<\/i>/);
assert.match(out.html, /href="\/fleet"[^>]*><span class="home-row-text"><b>Private work<\/b><span class="home-who">Servers and security 1, other private work 1<\/span><\/span><i class="home-num">2<\/i>/);
assert.match(out.html, /href="\/projects#projects"[^>]*><span class="home-row-text"><b>machinery-infra<\/b><span class="home-who">Renew host certificate<\/span><\/span><i class="home-num">1<\/i>/);
assert.match(out.html, /href="\/fleet"[^>]*><span class="home-row-text">Waiting to start<\/span><i class="home-num">1<\/i>/);
assert.match(out.html, /A1 lessons starts today, /);

const unread = renderRuns({running: {state: 'unknown', total: null, items: []}}, null, now);
assert.equal(unread.heading, 'Works now');
assert.match(unread.html, /Could not read running agents/);
assert.doesNotMatch(unread.html, /:\s*0/);

const peerMissing = renderRuns({
  running: {state: 'partial', age_s: 5, bound_s: 180, reason: 'peer_task_report_missing', total: 2, items: []},
}, null, now);
assert.equal(peerMissing.heading, 'Works now');
assert.match(peerMissing.html, /The second server has not reported; its agents are missing here\./);
assert.doesNotMatch(peerMissing.html, /peer task report missing|Nobody works/);

const partialUnreadable = renderRuns({
  running: {state: 'partial', age_s: 5, bound_s: 180, reason: 'some_task_records_unreadable', total: 0, items: []},
}, null, now);
assert.equal(partialUnreadable.heading, 'Works now');
assert.doesNotMatch(partialUnreadable.html, /Nobody works|:\s*0/);

// Click-through resolution: emitted hrefs from Home actually select their target on Projects & Accounts.
const fs = require('node:fs');
const projSrc = fs.readFileSync(""" + json.dumps(str(machinery_path("api/dashboards/projects.html"))) + r""", 'utf8');
const selFnSrc = projSrc.match(/function selectedMonitorProject\([\s\S]*?\{[\s\S]*?\n\}/)[0];
const selectedMonitorProject = new Function('currentHashId', 'return ' + selFnSrc)(() => '');
const machHref = out.html.match(/href="(\/projects#[^"]+)"[^>]*><span[^>]*><b>Machinery<\/b>/)[1];
assert.equal(selectedMonitorProject(brief.projects, machHref.split('#')[1])?.key, 'machinery');
const luHref = out.html.match(/href="(\/projects#[^"]+)"[^>]*><span[^>]*><b>Learn Ukrainian<\/b>/)[1];
assert.equal(selectedMonitorProject(brief.projects, luHref.split('#')[1])?.key, 'lu');

const subSrc = fs.readFileSync(""" + json.dumps(str(machinery_path("api/dashboards/subscriptions.html"))) + r""", 'utf8');
const findFnSrc = subSrc.match(/function findAccountEntry\([^)]*\)\s*\{[\s\S]*?\n\}/)[0];
const findAccountEntry = new Function('labelAccount', 'return ' + findFnSrc)(Machinery.poolDisplayLabel);
const signInHtml = renderNeeds({
  needs_answer: {...fresh, total: 0, items: []},
  prompt_surprises: {...fresh, total: 0, items: []},
  blocked: {sources: {sign_ins: fresh}, items: [{kind: 'sign_in', account: 'Codex a', pool_id: 'codex:a', title: 'Codex a on main', detail: 'sign in again', urgent: true}]},
  machinery: {alerts: {...fresh, items: []}},
}, null, now).html;
const acctFrag = decodeURIComponent(signInHtml.match(/href="\/subscriptions#account\/([^"]+)"/)[1]);
const matchedAcct = findAccountEntry(acctFrag, [{row: {pool: 'codex:a', account: 'Codex a'}}]);
assert.equal(matchedAcct?.row?.pool, 'codex:a');
""")


def test_home_works_now_caps_project_titles_at_two_lines_with_and_n_more():
    """Defect class (#3973): a project under Works now wraps past two lines of titles at 1440px or omits 'and N more'."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nstartBrief();") + r"""
const now = Date.UTC(2026, 11, 30, 12, 0, 0);
const obsNow = new Date(now - 5 * 1000).toISOString();
const fresh = {state: 'fresh', age_s: 5, bound_s: 180, observed_at: obsNow};
const brief = {
  projects: {projects: [{key: 'machinery', name: 'Machinery'}, {key: 'lu', name: 'Learn Ukrainian'}]},
  running: {
    ...fresh, total: 6, waiting: 0,
    items: [
      {task_id: 'm1', project: 'machinery', private: false, title: 'Home: three last points', state: 'working'},
      {task_id: 'm2', project: 'machinery', private: false, title: 'Alert copy and owner marks', state: 'working'},
      {task_id: 'm3', project: 'machinery', private: false, title: 'Snapshot collector visibility proof', state: 'working'},
      {task_id: 'm4', project: 'machinery', private: false, title: 'Routing budget refill boundary', state: 'working'},
      {task_id: 'l1', project: 'Learn Ukrainian', private: false, title: 'Add A1 lesson-words and Ukrainian instructions schedule, guide, and checker for module two', state: 'working'},
      {task_id: 'l2', project: 'Learn Ukrainian', private: false, title: 'Write lesson 14 dialogue and audio script', state: 'working'},
    ],
  },
};
const out = renderRuns(brief, null, now);
const machSub = out.html.match(/<b>Machinery<\/b><span class="home-who">([^<]+)<\/span>/)?.[1] || '';
assert.ok(machSub.length <= 76, `Machinery subtitle too long for 2 lines at 1440: ${machSub.length} (${machSub})`);
assert.match(machSub, / and 2 more$/, `Expected 'and 2 more' suffix, got: ${machSub}`);
assert.doesNotMatch(machSub, /, \u2026$/);

const luSub = out.html.match(/<b>Learn Ukrainian<\/b><span class="home-who">([^<]+)<\/span>/)?.[1] || '';
assert.ok(luSub.length <= 76, `Learn Ukrainian subtitle too long for 2 lines at 1440: ${luSub.length} (${luSub})`);
assert.match(luSub, / and 1 more$/, `Expected 'and 1 more' suffix, got: ${luSub}`);

// Short titles that fit within two lines keep all titles with no 'and N more'.
const shortOut = renderRuns({
  projects: brief.projects,
  running: {
    ...fresh, total: 3, waiting: 0,
    items: [
      {task_id: 's1', project: 'machinery', private: false, title: 'Home page', state: 'working'},
      {task_id: 's2', project: 'machinery', private: false, title: 'Alert copy', state: 'working'},
      {task_id: 's3', project: 'machinery', private: false, title: 'Snapshot fix', state: 'working'},
    ],
  },
}, null, now);
const shortSub = shortOut.html.match(/<b>Machinery<\/b><span class="home-who">([^<]+)<\/span>/)?.[1] || '';
assert.equal(shortSub, 'Alert copy, Home page, Snapshot fix');
""")


def test_home_cto_button_other_pages_and_no_t3_links():
    """Defect class (#3973): Talk to the CTO does not point to https://claude.ai/code, any primary menu destination is missing, or Home links to T3 Code."""
    html = TestClient(app).get("/machinery").text
    assert 'href="https://claude.ai/code"' in html
    assert "Talk to the CTO" in html
    assert "Other pages" not in html
    assert "t3" not in re.sub(r"[^a-z0-9]", " ", html.lower()).split()
    for url in ("/machinery", "/pages", "/projects", "/subscriptions", "/fleet",
                "/model-stats", "/telemetry", "/news", "/journal", "/retros"):
        assert f'href="{url}"' in html, url
    for parent_url, companions in (
        ("/subscriptions", ("/ai-accounts",)),
        ("/telemetry", ("/routing", "/comms", "/releases")),
        ("/projects", ("/pull-requests",)),
        ("/fleet", ("/prompts",)),
    ):
        parent_html = TestClient(app).get(parent_url).text
        for comp_url in companions:
            assert f'href="{comp_url}"' in parent_html, (parent_url, comp_url)


def test_home_phone_gate_403_shows_single_message_not_five_error_cards():
    """Defect class (#3973): HTTP 403 forwarding_header_present renders error cards instead of one plain
    'Not open on the phone yet' notice, or another 403/500 error triggers the phone-gate message."""
    _node(_DOM + _machinery_js_prelude() + _page_script("index.html", until="\nstartBrief();") + r"""
const nodes = {};
for (const id of [
  'home-gate-notice', 'home-overview', 'home-detail', 'last-refresh', 'refresh-retry',
  'home-needs-head', 'home-still-head', 'home-runs-head', 'home-new-head', 'home-accounts-head', 'home-problems-head',
  'home-problems', 'home-needs-content', 'home-still-content', 'home-runs-content',
  'home-new-content', 'home-accounts-content', 'home-problems-content',
]) {
  nodes[id] = {id, hidden: id === 'home-gate-notice' || id === 'home-detail', innerHTML: '', textContent: '', className: '',
    classList: {toggle() {}, remove() {}}, contains: () => false};
}
document.getElementById = id => nodes[id] || null;
document.getSelection = () => null;

(async () => {
  globalThis.fetch = async () => ({
    ok: false, status: 403,
    text: async () => JSON.stringify({detail: 'Forbidden', reason: 'forwarding_header_present'}),
  });
  await refreshBrief();
  assert.equal(nodes['home-gate-notice'].hidden, false);
  assert.equal(nodes['home-overview'].hidden, true);
  assert.equal(nodes['home-detail'].hidden, true);
  assert.equal(nodes['refresh-retry'].hidden, true);
  assert.equal(nodes['home-needs-content'].innerHTML, '');

  globalThis.fetch = async () => ({
    ok: false, status: 403,
    text: async () => JSON.stringify({detail: 'Forbidden', reason: 'non_loopback_peer'}),
  });
  await refreshBrief();
  assert.equal(nodes['home-gate-notice'].hidden, true);
  assert.equal(nodes['home-overview'].hidden, false);
  assert.match(nodes['home-needs-content'].innerHTML, /This page is not available in this view/);

  globalThis.fetch = async () => ({ok: false, status: 500, text: async () => 'Internal error'});
  await refreshBrief();
  assert.equal(nodes['home-gate-notice'].hidden, true);
  assert.equal(nodes['home-overview'].hidden, false);
  assert.equal(nodes['refresh-retry'].hidden, false);
  assert.match(nodes['home-needs-content'].innerHTML, /source failed/);
})().catch(err => { console.error(err); process.exit(1); });
""")


def test_home_and_fleet_show_the_same_outcomes_and_name_untitled_jobs():
    """A refused start appears as a failure, a run ID replaces the job description, or Fleet uses a different window."""
    fleet = _page_script("fleet.html", until="\nconst runner =")
    _node(_DOM + _machinery_js_prelude() + fleet + r"""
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
const fleetRender = (section, age = 0) => recent.render({ended: section}, [{ageHeader: String(age)}], Date.now());
const visible = html => html.replace(/<[^>]*>/g, '').replace(/\s+/g, ' ');
const html = fleetRender(ended);
const words = visible(html);
for (const outcome of ['1 finished', '1 stopped', '1 failed', '1 deferred', '3 not started']) {
  assert.ok(words.includes(outcome), words);
}
assert.match(words, /12 hours.*most common.*route eligibility.*2/i);
assert.match(words, /Research/);
assert.match(words, /Private work/);
assert.match(html, /Check the &lt;queue&gt;/);
assert.doesNotMatch(html, /Private title|a{32}/);
assert.match(visible(fleetRender({...ended, state: 'partial'})), /at least 3 not started/);
assert.match(visible(fleetRender({...ended, age_s: 120})), /Old reading/);
assert.doesNotMatch(visible(fleetRender({...ended, state: 'unknown'})), /1 failed/);
assert.match(fleetRender(ended, 100), /Old reading/);
""")


def test_home_and_fleet_count_compact_outcomes_beyond_the_visible_rows():
    """A short list must not turn omitted work or refused starts into zeroes."""
    fleet = _page_script("fleet.html", until="\nconst runner =")
    _node(_DOM + _machinery_js_prelude() + fleet + r"""
const row = (result, title) => ({result, title, agent: 'codex', ended_at: new Date().toISOString()});
const ended = {state: 'fresh', age_s: 1, bound_s: 90, window_hours: 12, other_servers: [],
  total: 40, stopped: 3, failed: 1, deferred: 5, not_started: 12,
  start_reasons: {deferred: {admission_capacity: 5}, not_started: {route_eligibility: 9, disk_pressure: 3}},
  items: [...Array.from({length: 20}, (_, i) => row('finished', 'Job ' + i)), row('failed', 'Older failure')]};
const fleetRender = section => renderRecent({ended: section});
const words = fleetRender(ended).replace(/<[^>]*>/g, '').replace(/\s+/g, ' ');
for (const label of ['37 finished', '3 stopped', '1 failed', '5 deferred', '12 not started',
                     'admission capacity', 'route eligibility', 'disk pressure']) {
  assert.ok(words.includes(label), words);
}
assert.match(fleetRender({...ended, state: 'partial'}), /at least <strong>37/);
assert.doesNotMatch(fleetRender({...ended, state: 'unknown'}), /route eligibility/);
assert.doesNotMatch(fleetRender(ended), /Older failure/);
assert.match(fleetRender(ended), /21 more tasks/);
assert.match(fleetRender(ended), /latest 20 of 41/);
""")


def test_shared_detail_router_open_back_cross_page_reload_and_not_found():
    """Defect class (#3973 app pattern): Machinery.createDetailRouter fails to open a detail view, restore scroll
    and focus on back within a page or back to another page after async load, handle direct reload, render not found,
    or return to overview on tapping the active menu item."""
    _node(
        _machinery_js_prelude()
        + r"""
const assert = require("node:assert/strict");

function makeStorage() {
  const m = new Map();
  return {
    getItem: k => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: k => m.delete(k),
  };
}

function makeEnv({pathname = "/subscriptions", hash = "", storage = makeStorage(), historyLen = 2} = {}) {
  const winListeners = new Map();
  const docListeners = new Map();
  const scrolls = [];
  const historyStack = [{pathname, hash}];
  let activeEl = null;

  const win = {
    scrollY: 0,
    scrollTo(x, y) { this.scrollY = y; scrolls.push(y); },
    location: {
      pathname,
      search: "",
      _hash: hash,
      get hash() { return this._hash; },
      set hash(val) {
        const next = val ? (val.startsWith("#") ? val : `#${val}`) : "";
        if (next === this._hash) return;
        this._hash = next;
        historyStack.push({pathname: this.pathname, hash: next});
        for (const fn of winListeners.get("hashchange") || []) fn();
      },
      href: `${pathname}${hash}`,
    },
    history: {
      get length() { return Math.max(historyLen, historyStack.length); },
      backCalled: 0,
      back() {
        this.backCalled += 1;
        if (historyStack.length > 1) {
          historyStack.pop();
          const prev = historyStack[historyStack.length - 1];
          win.location.pathname = prev.pathname;
          win.location._hash = prev.hash;
          for (const fn of winListeners.get("hashchange") || []) fn();
        }
      },
      replaceState(_s, _t, url) {
        const [p, h] = String(url).split("#");
        win.location.pathname = p || win.location.pathname;
        win.location._hash = h ? `#${h}` : "";
      },
    },
    addEventListener(type, fn) {
      const list = winListeners.get(type) || [];
      list.push(fn);
      winListeners.set(type, list);
    },
    removeEventListener(type, fn) {
      winListeners.set(type, (winListeners.get(type) || []).filter(f => f !== fn));
    },
  };

  function makeBox(id) {
    const listeners = new Map();
    let titleNode = null;
    let techNode = null;
    return {
      id,
      hidden: false,
      _html: "",
      get innerHTML() { return this._html; },
      set innerHTML(v) {
        this._html = String(v);
        titleNode = this._html.includes("detail-title")
          ? {focused: 0, focus() { this.focused += 1; activeEl = this; }}
          : null;
        techNode = this._html.includes("detail-tech") ? {open: false} : null;
      },
      get titleNode() { return titleNode; },
      get techNode() { return techNode; },
      contains(node) { return Boolean(node) && (node === titleNode || node === techNode); },
      querySelector(sel) {
        if (sel === ".detail-title") return titleNode;
        if (sel === "details.detail-tech") return techNode;
        return null;
      },
      addEventListener(type, fn) {
        const list = listeners.get(type) || [];
        list.push(fn);
        listeners.set(type, list);
      },
      removeEventListener(type, fn) {
        listeners.set(type, (listeners.get(type) || []).filter(f => f !== fn));
      },
      clickBack() {
        const btn = {closest: s => s === "[data-detail-back]" ? {} : null};
        for (const fn of listeners.get("click") || []) fn({target: btn, preventDefault() {}});
      },
    };
  }

  const overview = makeBox("overview");
  const detail = makeBox("detail");
  const triggers = new Map();
  const doc = {
    get activeElement() { return activeEl; },
    set activeElement(v) { activeEl = v; },
    contains(node) { return [...triggers.values()].includes(node); },
    getElementById: id => id === "overview" ? overview : id === "detail" ? detail : (triggers.get(id) || null),
    querySelectorAll: () => [...triggers.values()],
    addEventListener(type, fn) {
      const list = docListeners.get(type) || [];
      list.push(fn);
      docListeners.set(type, list);
    },
    removeEventListener(type, fn) {
      docListeners.set(type, (docListeners.get(type) || []).filter(f => f !== fn));
    },
    fireClick(anchor) {
      for (const fn of docListeners.get("click") || []) fn({target: {closest: () => anchor}, preventDefault() {}});
    },
    registerTrigger(id, href) {
      const el = {
        id,
        dataset: {detailTrigger: href},
        focused: 0,
        getAttribute: k => k === "href" ? href : null,
        focus() { this.focused += 1; activeEl = this; },
      };
      triggers.set(id, el);
      return el;
    },
  };
  return {win, doc, storage, overview, detail, scrolls};
}

// 1. detailHref + parseDetailHash round-trip and ignore non-detail hashes like #alerts.
assert.equal(Machinery.detailHref("/subscriptions", "account", "codex:a"), "/subscriptions#account/codex%3Aa");
assert.equal(Machinery.detailHref("/telemetry", "warning", "DiskHigh", "host-peer"), "/telemetry#warning/DiskHigh/host-peer");
assert.deepEqual(Machinery.parseDetailHash("#account/codex%3Aa", ["account"]), {
  kind: "account", parts: ["codex:a"], rawHash: "#account/codex%3Aa",
});
assert.equal(Machinery.parseDetailHash("#alerts", {account: () => null}), null);

// 2. Open + back within a page: hides overview, focuses title, scrolls to 0, back restores scrollY + trigger focus.
{
  const env = makeEnv({pathname: "/subscriptions"});
  const trigger = env.doc.registerTrigger("acct-codex-a", "#account/codex%3Aa");
  const items = new Map([["codex:a", {title: "Codex a", summary: "Runs out about 11:20.", factsHtml: "<p>27% left</p>", technicalHtml: "<p>pool: codex:a</p>"}]]);
  const router = Machinery.createDetailRouter({
    pageUrl: "/subscriptions", pageLabel: "Budget", overview: env.overview, detail: env.detail,
    win: env.win, doc: env.doc, storage: env.storage,
    views: {account: ([id]) => items.get(id) || null},
  });
  assert.equal(env.overview.hidden, false);
  assert.equal(env.detail.hidden, true);

  env.win.scrollY = 420;
  router.open("account", ["codex:a"], trigger);
  assert.equal(env.win.location.hash, "#account/codex%3Aa");
  assert.equal(env.overview.hidden, true);
  assert.equal(env.detail.hidden, false);
  assert.match(env.detail.innerHTML, /‹<\/span> Budget/);
  assert.match(env.detail.innerHTML, /Codex a/);
  assert.match(env.detail.innerHTML, /Runs out about 11:20\./);
  assert.match(env.detail.innerHTML, /<details class="detail-tech"><summary>Technical details<\/summary>/);
  assert.equal(env.win.scrollY, 0);
  assert.equal(env.detail.titleNode.focused, 1);

  // Clicking back calls history.back(), restores scrollY=420 and focuses the original trigger.
  env.detail.clickBack();
  assert.equal(env.win.history.backCalled, 1);
  assert.equal(env.overview.hidden, false);
  assert.equal(env.detail.hidden, true);
  assert.equal(env.win.scrollY, 420);
  assert.equal(trigger.focused, 1);

  // Tapping active menu tab (toOverview) clears hash back to overview.
  router.open("account", ["codex:a"], trigger);
  assert.equal(env.overview.hidden, true);
  router.toOverview();
  assert.equal(env.win.location.hash, "");
  assert.equal(env.overview.hidden, false);
  assert.equal(env.detail.hidden, true);
  router.destroy();
}

// 3. Back to another page: click on Home -> Budget detail shows "‹ Home"; back restores Home scrollY + focus after async render.
{
  const sharedStorage = makeStorage();
  const homeEnv = makeEnv({pathname: "/machinery", storage: sharedStorage});
  const homeTrigger = homeEnv.doc.registerTrigger("home-codex-a", "/subscriptions#account/codex%3Aa");
  homeEnv.win.scrollY = 310;
  // Simulate mountTopBar click tracking on Home.
  const nav = {innerHTML: "", querySelectorAll: () => [], querySelector: () => null, addEventListener() {}, dataset: {}};
  const homeDoc = {
    ...homeEnv.doc,
    getElementById: id => id === "machinery-nav" ? nav : homeEnv.doc.getElementById(id),
    querySelector: () => null,
  };
  globalThis.window = homeEnv.win;
  globalThis.sessionStorage = sharedStorage;
  try {
    Machinery.mountTopBar(homeDoc, "/machinery");
    homeEnv.doc.fireClick(homeTrigger);
  } finally {
    delete globalThis.window;
    delete globalThis.sessionStorage;
  }

  // Now open Budget directly on the target hash using the same sessionStorage.
  const budgetEnv = makeEnv({pathname: "/subscriptions", hash: "#account/codex%3Aa", storage: sharedStorage});
  const router = Machinery.createDetailRouter({
    pageUrl: "/subscriptions", pageLabel: "Budget", overview: budgetEnv.overview, detail: budgetEnv.detail,
    win: budgetEnv.win, doc: budgetEnv.doc, storage: sharedStorage,
    views: {account: ([id]) => ({title: id, summary: "Summary."})},
  });
  assert.match(budgetEnv.detail.innerHTML, /‹<\/span> Home/);
  budgetEnv.detail.clickBack();
  assert.equal(budgetEnv.win.history.backCalled, 1);

  // Home loads again asynchronously: before trigger renders, restore is not consumed; once rendered, scroll + focus restore.
  const homeAfter = makeEnv({pathname: "/machinery", storage: sharedStorage});
  assert.equal(Machinery.restoreReturnPosition(homeAfter.doc, homeAfter.win, sharedStorage), false);
  const restoredTrigger = homeAfter.doc.registerTrigger("home-codex-a", "/subscriptions#account/codex%3Aa");
  assert.equal(Machinery.restoreReturnPosition(homeAfter.doc, homeAfter.win, sharedStorage), true);
  assert.equal(homeAfter.win.scrollY, 310);
  assert.equal(restoredTrigger.focused, 1);
  // Consumed once restored.
  assert.equal(Machinery.restoreReturnPosition(homeAfter.doc, homeAfter.win, sharedStorage), false);
  router.destroy();
}

// 4. Reload (direct open with empty storage) + live 30s update preserves open tech fold and does not steal focus.
{
  const env = makeEnv({pathname: "/subscriptions", hash: "#account/codex%3Aa", historyLen: 1});
  let loaded = false;
  const router = Machinery.createDetailRouter({
    pageUrl: "/subscriptions", pageLabel: "Budget", overview: env.overview, detail: env.detail,
    win: env.win, doc: env.doc, storage: env.storage,
    views: {
      account: ([id]) => (!loaded
        ? {loading: true, title: id}
        : {title: id, summary: "Updated summary.", technicalHtml: "<p>tech</p>"}),
    },
  });
  assert.match(env.detail.innerHTML, /‹<\/span> Budget/);
  assert.match(env.detail.innerHTML, /Reading the latest data\./);
  loaded = true;
  router.render();
  assert.match(env.detail.innerHTML, /Updated summary\./);
  // Open tech fold and move focus elsewhere; subsequent render preserves open fold and does not re-focus title.
  env.detail.techNode.open = true;
  const focusCountBefore = env.detail.titleNode.focused;
  router.render();
  assert.equal(env.detail.techNode.open, true);
  assert.equal(env.detail.titleNode.focused, focusCountBefore);
  // Direct open back button goes to page overview (not history.back off-site).
  env.detail.clickBack();
  assert.equal(env.win.history.backCalled, 0);
  assert.equal(env.win.location.hash, "");
  assert.equal(env.overview.hidden, false);
  router.destroy();
}

// 5. Not found: missing item shows Not found + focuses title + offers working way back.
{
  const env = makeEnv({pathname: "/subscriptions", hash: "#account/deleted-account"});
  const router = Machinery.createDetailRouter({
    pageUrl: "/subscriptions", pageLabel: "Budget", overview: env.overview, detail: env.detail,
    win: env.win, doc: env.doc, storage: env.storage,
    views: {account: () => null},
  });
  assert.equal(env.overview.hidden, true);
  assert.equal(env.detail.hidden, false);
  assert.match(env.detail.innerHTML, /Not found/);
  assert.match(env.detail.innerHTML, /Back to Budget/);
  assert.equal(env.detail.titleNode.focused, 1);
  env.detail.clickBack();
  assert.equal(env.overview.hidden, false);
  assert.equal(env.win.location.hash, "");
  router.destroy();
}
"""
    )

"""The Monitor page "How each page was made": what a reader sees for each answer of the two page-life calls (#2805)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from lu_machinery.api.main import app
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.orchestration.fleet_repos import resolve_active_fleet_repo
from tests.api.test_milestones_router import _MONITOR_DOM

_DASHBOARDS = machinery_path("api/dashboards")

_PAGES = r"""
const assert = require('node:assert/strict');
const step = (id, status, extra = {}) => ({id, title: `Plan text of ${id}`, status, needs: [], who: [], ...extra});
const act = (extra = {}) => ({id: 'run:x', step_id: 'sound', in_progress: false, needs_decision: false, starts_by_itself: true, ...extra});
const site = (state, isPublic, merged = false) => ({plan: {state: 'planned'}, repository: {state: 'merged_published'},
  public_site: {state, public: isPublic}, merged_not_public: merged});
const page = (slug, extra = {}) => ({kind: 'a1', kind_title: 'A1 lessons', slug, title: slug, plan_status: 'planned',
  places: site('public', true), steps: [step('write', 'done'), step('sound', 'missing', {reason: 'proof_file_missing'})],
  attention_steps: ['sound'], next_action: act(), url: `/a1/${slug}/`, ...extra});
const visible = html => html.replace(/<details[\s\S]*?<\/details>/g, '').replace(/<[^>]+>/g, ' ');
const none = {kind: '', state: '', text: ''};
"""


def _run(tmp_path: Path, script: str) -> None:
    html = (_DASHBOARDS / "pages.html").read_text(encoding="utf-8")
    inline = html.split('<script src="/machinery.js"></script>', 1)[1].split("<script>", 1)[1].split("</script>", 1)[0]
    program = tmp_path / "page.cjs"
    program.write_text(
        f"const Machinery = require({json.dumps(str(_DASHBOARDS / 'machinery.js'))});\n{inline}\n{_PAGES}\n"
        f"(async () => {{{script}}})().catch(error => {{ console.error(error); process.exit(1); }});\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(program)], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr


def test_the_list_puts_waiting_pages_first_and_names_the_three_kinds_of_gap(tmp_path: Path) -> None:
    """Defect class: a page that waits sinks below complete ones, or a gap between plan, files and site is not visible."""
    _run(tmp_path, r"""
const pages = [
  page('complete', {steps: [step('write', 'done')], attention_steps: [], next_action: null}),
  page('no-files', {plan_status: 'planned_without_files', places: site('not_public', false), steps: [step('plan', 'next')],
    attention_steps: [], next_action: act({step_id: 'plan'})}),
  page('merged', {places: site('not_public', false, true)}),
  page('open'),
  page('unplanned', {plan_status: 'unplanned_public', next_action: act({step_id: null, needs_decision: true, starts_by_itself: false,
    decision_reason: 'unplanned_public_page'})}),
];
const html = renderList({pages}, none);
const row = slug => visible(html.split(`page:a1/${slug}"`)[1].split('</li>')[0]);
const order = [...html.matchAll(/page:a1\/([a-z-]+)"/g)].map(match => match[1]);
assert.deepEqual(order, ['open', 'merged', 'unplanned', 'no-files', 'complete']);
assert.match(row('unplanned'), /Not in the plan[\s\S]*add the page to the plan, or take it offline/);
assert.match(row('open'), /Sound\. There is no record that this was done\. Nobody has started this yet/);
assert.match(row('merged'), /Merged, but not public/);
assert.match(row('no-files'), /No files yet[\s\S]*First: Plan/);
for (const [state, slug] of [['unplanned', 'unplanned'], ['hidden', 'merged'], ['planned', 'no-files'], ['decision', 'unplanned']]) {
  assert.deepEqual(pages.filter(item => matches(item, {...none, state})).map(item => item.slug), [slug], state);
}
assert.equal(pages.filter(item => matches(item, {...none, kind: 'bio'})).length, 0);
""")


def test_a_page_counts_as_public_only_after_a_recorded_look_at_the_site(tmp_path: Path) -> None:
    """Defect class: the "published" mark in our files is shown as a public page, or an unconfirmed page as not public."""
    _run(tmp_path, r"""
const marked = page('marked', {plan_status: 'unplanned_public', published: true, places: site('not_confirmed', false, true)});
const line = visible(renderRow(marked));
assert.match(line, /nobody has recorded that it is public/);
assert.match(line, /Our files say that the page is public, but nobody has recorded a look at it/);
assert.doesNotMatch(line, /The page is public|but not public/);
assert.equal(matches(marked, {...none, state: 'open'}), false);
assert.equal(isPublic({...marked, places: undefined}), false);
// "stale" also means a look at the wrong time, so no newer version may be claimed.
const stale = {...marked, places: site('stale', true, true)};
for (const html of [renderRow(stale), renderPage({page: stale})]) {
  assert.match(visible(html), /not confirmed for the version in our files/);
  assert.doesNotMatch(visible(html), /newer version/i);
}
assert.match(visible(renderRow({...marked, places: site('public', true)})), /The page is public, but the plan does not name it/);
""")


def test_work_in_progress_does_not_hide_the_decision_that_a_page_waits_for(tmp_path: Path) -> None:
    """Defect class: while an agent works on a page, the decision it waits for and the reason disappear."""
    _run(tmp_path, r"""
const both = {needs_decision: true, in_progress: true, starts_by_itself: false};
const read = page('read', {next_action: act({...both, decision_reason: 'owner_approval'})});
for (const html of [renderRow(read), renderPage({page: read})]) {
  assert.match(visible(html), /It needs a decision\. The owner has to read it and say yes\. Somebody is working on this page now/);
}
const extra = page('extra', {plan_status: 'unplanned_public', next_action: act({...both, step_id: null, decision_reason: 'unplanned_public_page'})});
assert.match(visible(renderRow(extra)), /Work is going on now[\s\S]*add the page to the plan, or take it offline/);
""")


def test_a_step_without_its_plan_version_and_an_accepted_step_are_not_plainly_done(tmp_path: Path) -> None:
    """Defect class: proof without a plan version reads as "no difference", or an accepted exception counts as done."""
    _run(tmp_path, r"""
const version = status => visible(differenceText(step('write', 'done', {plan_version: status && {status}})));
assert.match(version('current'), /^None\./);
for (const unknown of ['not_recorded', null]) assert.match(version(unknown), /not known whether the plan has changed/);
const steps = [step('write', 'done'), step('sound', 'accepted_without_step')];
const waits = {steps: [...steps, step('publish', 'next')], next_action: act({step_id: 'publish'})};
assert.doesNotMatch(visible(renderRow(page('lesson-01', waits))), /every step/i);
const row = renderRow(page('lesson-01', {steps, next_action: null}));
assert.match(row, /aria-label="1 of 2 steps are done, 1 accepted without being done"/);
assert.match(visible(row), /Every step is done or was accepted without being done\./);
""")


def test_a_reason_with_several_causes_does_not_name_one_of_them(tmp_path: Path) -> None:
    """Defect class: a reason code that the collector uses for several causes is told as one certain cause."""
    _run(tmp_path, r"""
const says = reason => differenceText(step('live_check', 'outdated', {reason}));
assert.doesNotMatch(says('outdated'), /changed after/);
assert.match(says('outdated'), /does not fit today's page or the order of the steps/);
assert.doesNotMatch(says('invalid_proof_path'), /record/);
assert.match(says('invalid_time'), /There is a record, but it has a mistake/);
""")


def test_focus_goes_to_the_heading_when_a_refresh_takes_the_focused_button_away(tmp_path: Path) -> None:
    """Defect class: a group shrinks, its "Show all" button goes, and the keyboard place falls back to the document."""
    _run(tmp_path, _MONITOR_DOM + r"""
const doc = globalThis.document = makeDom(), box = doc.getElementById('projects-live');
box.parentElement.innerHTML = '<h2 id="top">All pages</h2><div id="rows"></div>';
const rows = doc.getElementById('rows');
const paint = n => replaceHtmlPreservingFocus(rows, renderList({pages: Array.from({length: n}, (_, i) => page(`p${i}`))}, none));
paint(9);
doc.getElementById('group-public').focus();
paint(8);
assert.equal(doc.activeElement.tagName.toLowerCase(), 'h3');
paint(9);
assert.equal(doc.activeElement.tagName.toLowerCase(), 'button');
paint(0);
assert.equal(doc.activeElement.id, 'top');
""")


def test_a_step_shows_exceptions_older_plans_and_the_reason_of_an_unknown_value(tmp_path: Path) -> None:
    """Defect class: an exception, an outdated plan or an unknown value reads like a normal finished step."""
    _run(tmp_path, r"""
useRepository('org/org.github.io');
const commit = 'a'.repeat(40);
const steps = [
  step('write', 'done', {when: '2026-12-25T02:15:51Z', who: ['claude-opus-5-6'], plan_version: {status: 'older_plan_valid'},
    proof: {path: 'site/a b.ts', commit, pr_number: 14527}}),
  step('edit', 'done under an older plan', {reason: 'older_plan', when: '2026-12-24', proof: {url: 'javascript:alert(1)'}}),
  step('sound', 'accepted_without_step', {planned: {exception: {name: 'Olha', reason: 'No <b>recording</b> exists', date: '2026-12-20'}}}),
  step('sources', 'unknown', {reason: 'a1_unit_unknown',
    next_action: act({step_id: 'sources', needs_decision: true, starts_by_itself: false, decision_reason: 'unknown_step'})}),
  step('brand_new', 'unknown', {reason: 'never_seen', explanation: 'A new kind of reason.'}),
  step('publish', 'not yet', {needs: ['write', 'sound', 'sources']}),
];
const html = renderPage({page: page('lesson-01', {steps, next_action: null})});
const part = id => html.split(`step:${id}"`)[1].split('data-detail-key="step:')[0];
const says = id => visible(part(id));
assert.match(says('write'), /25 Dec 2026, 02:15 UTC\. By Claude Opus 5\.6/);
assert.match(says('write'), /Done under an older plan[\s\S]*still counts/);
assert.ok(part('write').includes(`"https://github.com/org/org.github.io/blob/${commit}/site/a%20b.ts"`));
assert.ok(part('write').includes('"https://github.com/org/org.github.io/pull/14527"'));
assert.match(html, /href="https:\/\/org\.github\.io\/a1\/lesson-01\/"/);
assert.match(says('edit'), /has to be done again/);
assert.doesNotMatch(html, /javascript:/);
assert.match(says('sound'), /by Olha on 20 Dec 2026\. Reason: No &lt;b&gt;recording/);
assert.match(says('sources'), /not known[\s\S]*does not say which unit/);
assert.match(says('sources'), /Next\s+It needs a decision\. This step cannot be checked/);
assert.match(says('brand_new'), /A new kind of reason/);
assert.match(says('publish'), /It waits for: sources\./);
assert.match(visible(html), /What happens next\s+Not known/);
assert.doesNotMatch(visible(html), /a1_unit_unknown|never_seen|claude-opus/);
""")


def test_a_failed_refresh_keeps_the_last_answer_and_a_first_failure_says_why(tmp_path: Path) -> None:
    """Defect class: a failed, collecting or missing answer empties the page, or shows an old answer as a new one."""
    _run(tmp_path, r"""
const elements = new Map(), timers = [];
const element = id => {
  if (!elements.has(id)) elements.set(id, {id, innerHTML: '', textContent: '', className: '', value: '', dataset: {}, on: {},
    addEventListener(kind, run) { this.on[kind] = run; }});
  return elements.get(id);
};
globalThis.document = {getElementById: element, addEventListener() {}, activeElement: null, title: ''};
globalThis.setInterval = (run, every) => { timers.push([run, every]); };
globalThis.setTimeout = () => {};
const good = {availability: 'ok', stale: false, git_available: true, page: page('lesson-01', {title: 'Hello!'})};
let answer;
Machinery.fetchJson = async url => {
  assert.equal(url, '/api/state/page/v1/a1/lesson-01');
  if (answer instanceof Error) throw answer;
  return {data: answer, ageHeader: '300', boundHeader: '420', state: 'fresh', receivedAt: Date.now(), url};
};
const show = async next => {
  answer = next;
  timers.length ? timers.find(([, every]) => every === Machinery.REFRESH_MS)[0]() : boot();
  await new Promise(resolve => setImmediate(resolve));
  return element('pages-content').innerHTML;
};
globalThis.location = {search: '?page=a1/lesson-01', pathname: '/pages'};
assert.match(await show(new Error('x: HTTP 404')), /not part of the page history[\s\S]*href="\/pages"/);
assert.match(await show(new Error('x: HTTP 503')), /being collected/);
assert.match(await show(good), /Hello!/);
assert.match(document.title, /^Lesson 1: Hello!/);
for (const failure of [new Error('x: HTTP 500'), new Error('x: HTTP 404'), {availability: 'warming', reason: 'snapshot_not_ready', stale: true}]) {
  const html = await show(failure);
  assert.match(html, /class="warn"[\s\S]*You see the last answer/);
  assert.match(html, /Hello!/);
}
// A filter or a group button paints the kept answer again: the reason why it is old must stay.
assert.match(await show(new Error('x: HTTP 500')), /error 500/);
element('pages-content').on.click({target: {closest: () => ({dataset: {group: 'public'}})}});
assert.match(element('pages-content').innerHTML, /error 500[\s\S]*You see the last answer/);
assert.match(await show({...good, stale: true}), /These records are old/);
assert.doesNotMatch(await show(good), /class="warn"/);
""")


def test_an_address_opens_the_same_view_again(tmp_path: Path) -> None:
    """Defect class: an address sent to somebody opens another page or loses the chosen filters."""
    _run(tmp_path, r"""
const filter = {kind: 'bio', state: 'hidden', text: 'Довбуш & син'};
const again = parseAddress(new URL(filterAddress(filter), 'http://monitor').search);
assert.deepEqual([again.view, again.filter], ['all', filter]);
const link = pageAddress({kind: 'bio', slug: 'oleksa-dovbush'});
assert.equal(sourceUrl(parseAddress(new URL(link, 'http://monitor').search)), '/api/state/page/v1/bio/oleksa-dovbush');
""")


def test_the_served_page_names_the_content_repository_of_the_registry() -> None:
    """Defect class: the placeholder reaches the reader, so every proof loses its link."""
    served = TestClient(app).get("/pages").text
    assert f'data-repository="{resolve_active_fleet_repo("public").active_github}"' in served


def test_release_switch_keeps_search_decisions_and_progress_for_both_list_shapes(tmp_path: Path) -> None:
    """Defect class: the dashboard loses filter matches or step marks when the list format changes."""
    _run(tmp_path, r"""
const working = page('now', {title: 'First steps', next_action: act({in_progress: true})});
const extra = page('extra', {plan_status: 'unplanned_public', next_action: act({
  step_id: null, needs_decision: true, decision_reason: 'unplanned_public_page',
})});
const pages = [working, extra];
const compact = {pages: [], row_states: []};
for (const {kind, title, slug, ...state} of pages) {
  compact.pages.push({kind, title, slug, row_state: compact.row_states.length});
  compact.row_states.push(state);
}
for (const input of [{pages}, compact]) {
  const data = expandList(input);
  const html = renderList(data, none);
  assert.ok(html.indexOf('page:a1/now') < html.indexOf('page:a1/extra'));
  assert.match(visible(html), /decision is still open/i);
  assert.match(renderList(data, {...none, state:'working', text:'STEPS'}), /1 of 2 steps are done/);
  assert.match(renderList(data, {...none, state:'decision', text:'extra'}), /add the page to the plan/);
}
""")


def test_page_orders_never_claim_mail_or_unrelated_work_as_a_started_step(tmp_path: Path) -> None:
    _run(tmp_path, r"""
const order = {action: 'redo', request_id: 'a'.repeat(32), step: 'write', task_id: 'page-123',
  created_at: '2026-12-25T02:15:51Z', delivery: 'running'};
const show = (tasks, changes = {}) => visible(renderPage({page: page('lesson-01', {
  orders: [{...order, ...changes}], tasks})}));
const task = {task_id: order.task_id, match_kind: 'page_label', started_at: '2026-12-25T03:00:00Z'};
assert.match(show([{...task, task_id: 'other', status: 'running'}]), /Ordered[\s\S]*25 Dec 2026, 02:15 UTC/);
assert.match(show([{...task, status: 'queued'}]), /Ordered/);
assert.match(show([{...task, status: 'running'}]), /Running[\s\S]*03:00 UTC/);
assert.match(show([{...task, status: 'done', finished_at: '2026-12-25T03:05:00Z'}]), /Finished[\s\S]*03:05 UTC/);
assert.doesNotMatch(show([{...task, status: 'failed'}]), /Finished/);
assert.match(show([], {stop: 'withdrawn'}), /Withdrawn/);
assert.match(show([{...task, status: 'running'}], {stop: 'requested'}), /Stop requested/);
const repair = {...order, action: 'repair', step: null, steps: ['sound']};
const lesson = page('lesson-01', {orders: [repair]});
assert.match(visible(renderStep(lesson.steps[1], lesson)), /Ordered[\s\S]*25 Dec 2026, 02:15 UTC/);
assert.doesNotMatch(visible(renderStep(lesson.steps[0], lesson)), /Ordered/);
""")


def test_retry_after_a_lost_receipt_must_not_reuse_a_withdrawn_order(tmp_path: Path) -> None:
    _run(tmp_path, r"""
const storage = new Map(), sent = [];
globalThis.crypto ??= require('node:crypto').webcrypto;
const cancel = {}, send = {}, note = {value: ''}, alert = {};
const dialog = {querySelectorAll: () => [cancel, send], querySelector: s => s === 'textarea' ? note : alert,
  showModal() { this.open = true; }, close() { this.open = false; }};
globalThis.document = {getElementById: () => dialog};
Object.defineProperty(globalThis, 'sessionStorage', {value: {
  getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)
}});
globalThis.fetch = async (url, opts) => { sent.push(JSON.parse(opts.body)); throw new Error('answer lost'); };
let answered;
Machinery.fetchJson = () => new Promise(done => { answered = () => done({data: {preview: null}}); });
const open = async orders => {
  confirmRequest(page('lesson-01', {orders}), {dataset: {action:'redo', key:'write'}}, () => {});
  // Defect class: an order sent before the reader could see what it starts.
  assert.equal(send.disabled, true);
  await send.onclick({});
  assert.equal(sent.length, before);
  answered();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(send.disabled, false);
};
let before = 0;
await open([]);
assert.equal(sent.length, 0);
await send.onclick({});
await send.onclick({});
assert.equal(sent.length, 2);
assert.equal(sent[0].request_id, sent[1].request_id);
cancel.onclick();
// After reloading, the receipt confirms that the first order was withdrawn.
before = 2;
await open([{...sent[0], stop: 'withdrawn'}]);
await send.onclick({});
assert.notEqual(sent[2].request_id, sent[0].request_id);
""")


def test_the_window_names_the_steps_that_follow_and_never_an_unknown_figure_as_zero(tmp_path: Path) -> None:
    """Defect class: a button pressed without its price, or a missing figure shown as nothing."""
    _run(tmp_path, r"""
const line = {}, asked = [];
const item = page('lesson-01');
const told = {steps: ['write', 'sound'], private: ['sound'], stops_at: 'publish', reason: 'Waiting for a decision at publish', may_repeat: ['write'],
  seconds: 1500, weekly_points: {'claude-b': 3.2, 'codex-a': 1}};
const answer = preview => { Machinery.fetchJson = async url => { asked.push(url); return {data: {orders: [], preview}}; }; };
answer({repair: {...told, steps: []}, redo: {write: told}});
await tellSteps(item, 'redo', 'write', line);
assert.match(asked[0], /page-requests\/v1\/a1\/lesson-01\?preview=true$/);
const [one, two] = item.steps.map(stepName);
assert.ok(line.textContent.includes(`${one} → ${two}.`) && line.textContent.includes('Waiting for a decision at publish'));
assert.match(line.textContent, /25 min\..*3\.2% of the weekly allowance of claude-b and 1% .*codex-a/);
assert.match(line.textContent, new RegExp(`can also repeat ${one}`));
assert.ok(line.textContent.includes(`${two} starts only when its private text is in place.`));
answer({redo: {write: {...told, weekly_points: {'claude-b': 0}}}});
await tellSteps(item, 'redo', 'write', line);
assert.match(line.textContent, /no measurable part of the weekly allowance of claude-b/);
assert.doesNotMatch(line.textContent, /0%/);
answer({repair: {...told, steps: []}, redo: {write: told}});
await tellSteps(item, 'repair', undefined, line);
assert.match(line.textContent, /No step starts by itself/);
assert.doesNotMatch(line.textContent, /min|allowance/);
answer({redo: {write: {...told, seconds: null, weekly_points: null}}});
await tellSteps(item, 'redo', 'write', line);
assert.match(line.textContent, /How long they take is unknown.*allowance they use is unknown/);
assert.doesNotMatch(line.textContent, /0 min|0%/);
for (const broken of [() => answer(null), () => { Machinery.fetchJson = async () => { throw new Error(); }; },
  () => { Machinery.fetchJson = () => new Promise(() => {}); }]) {
  broken();
  await tellSteps(item, 'redo', 'write', line, 20);
  assert.match(line.textContent, /not known/);
}
""")


def test_public_date_and_unrecorded_reading_points_do_not_look_like_missing_work(tmp_path: Path) -> None:
    """An old task must not be presented as an unread page, a settled reading, or an automatic start."""
    _run(tmp_path, r"""
const steps = [step('sources', 'before_recording'), step('teacher_read', 'read', {
  when: '2026-12-25T18:00:00Z', reason: 'points_not_recorded',
}), step('publish', 'done')];
const item = page('story', {steps, published_at: '2026-12-19T15:26:57Z', next_action: act({step_id: 'teacher_read'})});
for (const html of [renderRow(item), renderPage({page: item})]) {
  const says = visible(html);
  assert.match(says, /Public since 19 Dec 2026/);
  assert.match(says, /Teacher reading[\s\S]*points.*not.*recorded/i);
  assert.doesNotMatch(says, /starts by itself|Every step is done|0 points/);
}
assert.match(visible(renderPage({page:item})), /made before this step was recorded/i);
""")


def test_selected_and_retained_versions_cannot_hide_missing_release_proof_or_inject_markup(tmp_path: Path) -> None:
    _run(tmp_path, r"""
const selected = {version: "0.9", date: "2026-12-26", change: "First <img src=x>", sha256: "a".repeat(64)};
const versions = {selected, kept: [{...selected, state: "former", change: "Previous edition"},
  {...selected, state: "waiting", change: "Repaired edition"}]};
const release = {ready: false, missing: ["sound"], verdict:"refused"};
const item = page("lesson-01", {versions, release});
for (const show of [renderRow, p => renderPage({page:p})]) {
  const html = show(item), text = visible(html);
  assert.match(text, /0\.9.*26 Dec 2026.*First/i);
  assert.match(text, /former.*Previous edition/i);
  assert.match(text, /waiting.*Repaired edition/i);
  assert.match(text, /1\.0.*Sound/);
  assert.doesNotMatch(html, /<img/);
  assert.match(visible(show(page("old"))), /version unknown/i);
}
""")


def test_overview_never_counts_a_refused_or_stale_live_page_as_ready_or_drops_a_filtered_tile(tmp_path: Path) -> None:
    _run(tmp_path, r"""
const clean = {steps:[step('write','done')], next_action:null, attention_steps:[],
  release:{ready:true,verdict:'proved',missing:[]}, versions:{selected:{version:'1.0', date:'2026-07-01', change:'First release'}}};
const hidden = {places: site('not_public', false)};
const pages = [
  page('checked', clean), page('refused', {...clean,release:{ready:false,verdict:'missing',missing:['teacher_read']}}),
  page('earlier', {...clean,places:site('stale',true,true)}), page('unverified'),
  page('permission', {...hidden,next_action:act({needs_decision:true})}),
  page('last', {...hidden, steps:[step('write','done'),step('final_read','missing'),step('publish','not yet')]}),
  page('draft', {...hidden,title:"A <script>draft</script>"}),
];
const data = {collected_at:'2026-06-30T22:15:00Z',pages};
const html = renderList(data, none);
const overview = html.split('What the signs mean')[0];
assert.match(visible(overview), /4 pages are live.*1 is fully ready/s);
assert.match(visible(overview), /1 Jul 2026, 00:15 Budapest/);
assert.match(visible(overview), /Live but not ready\s+3/);
for (const item of pages) assert.equal(overview.split('href="' + pageAddress(item) + '"').length, 2);
assert.doesNotMatch(overview, /<script>/);
const labels = [...overview.matchAll(/<h[34][^>]*>(.*?)<\/h[34]>/g)].map(m=>visible(m[1]).trim());
for (const title of ['Live and ready', 'Live but not ready', 'Waiting for a decision', 'Almost finished', 'In work'])
  assert.ok(labels.some(label => label.startsWith(title)), title);
const filtered = renderList(data, {...none,text:'draft'}).split('What the signs mean')[0];
assert.ok(filtered.includes(pageAddress(pages.at(-1))) && !filtered.includes(pageAddress(pages[0])));
const winter = renderList({...data, stale:true, collected_at:'2026-12-26T23:15:00Z'}, none);
assert.match(visible(winter), /27 Dec 2026, 00:15 Budapest/);
assert.match(visible(winter), /None is fully ready/);
""")


def test_settled_historical_work_is_not_announced_as_release_ready(tmp_path: Path) -> None:
    _run(tmp_path, r"""
const history = page('history', {steps:[step('sources','before_recording'),step('draft','done')],
  next_action:null, release:{ready:false,verdict:'unknown',missing:['sources']}});
for (const html of [renderRow(history), renderPage({page:history})]) {
  assert.match(visible(html), /historical work is settled.*release proof is incomplete/i);
}
""")


def test_only_confirmed_public_tiles_open_the_lesson_site_and_unknown_time_is_not_today(tmp_path: Path) -> None:
    _run(tmp_path, r"""
useRepository('org/site.github.io');
const html = renderList({pages:[page('live'),page('unsure', {places:site('not_confirmed',false,true)}),
  page('bad', {url:'//elsewhere.invalid/'})]},none).split('What the signs mean')[0];
assert.ok(html.includes('href="https://site.github.io/a1/live/"'));
assert.doesNotMatch(html, /elsewhere|site\.github\.io\/a1\/unsure/);
assert.match(visible(html), /time unknown/i);
""")


def test_expired_cached_overview_and_detail_do_not_repeat_a_current_release_claim(tmp_path: Path) -> None:
    _run(tmp_path, r"""
const item = page("old", {next_action:null,steps:[step("publish","done")],
  versions:{selected:{version:"1.0",date:"2026-12-26",change:"Released"}},release:{ready:true,verdict:"proved",missing:[]}});
const data = {availability:"ok",stale:false,pages:[item],page:item};
const reading = {data,ageHeader:"421",boundHeader:"420",state:"stale",receivedAt:Date.now()};
for (const view of ["all","page"]) {
  const html = render({view,filter:none},data,reading,new Set());
  assert.doesNotMatch(visible(html), /1 is fully ready|Release checks passed/);
  assert.match(visible(html), /publication check unverified/);
}
assert.equal(item.release.ready,true);
""")


def test_kubedojo_uses_its_own_live_links_and_never_promises_a_course_version(tmp_path: Path) -> None:
    _run(tmp_path, r"""
useRepository('example/learn.github.io');
const pods = page('pods', {kind: 'kubedojo-en', plan_status:'coverage', next_action:null, steps:[step('deployed_smoke','done')],
  release:{ready:true, verdict:'proved'}, url:'https://kube-dojo.github.io/k8s/cka/module-2.1-pods/'});
assert.equal(overviewGroup(pods,false),'ready');
assert.equal(overviewGroup(pods,true),'live');
for (const html of [overviewTile(pods,'ready'), renderPage({page:pods})]) {
  assert.ok(html.includes('href="'+pods.url+'"'));
  assert.doesNotMatch(html,/learn.github.io|Version unknown|For 1.0/);
}
assert.ok(matches(pods,{...none,text:'module-2.1'}));
assert.doesNotMatch(overviewTile({...pods,url:'javascript:bad()'},'ready'),/javascript:/);
""")


def test_two_project_overview_renders_kubedojo_track_cards_live_counts_and_course_order_drawer(tmp_path: Path) -> None:
    """Defect class (AC-02/AC-05): public KubeDojo pages without review records appear as in work, tracks lack visual bars/drill-down, or unknown sources repeat per card."""
    _run(tmp_path, r"""
const luLive = page('lesson-01', {title: 'Hello!', steps: [step('write', 'done')], attention_steps: [], next_action: null,
  release: {ready: true, verdict: 'proved', missing: []}, versions: {selected: {version: '1.0', date: '2026-12-27', change: 'First'}}});
const kdDeployedUnreviewed = {
  kind: 'kubedojo-en', kind_title: 'KubeDojo · English', slug: 'cka-1-1', title: 'Module 1.1: Control Plane',
  plan_status: 'coverage', page_class: 'lesson', track: 'k8s/cka', checked: false, lab_proven: false,
  segment: 'not_checked', missing_words: ['Not checked yet', 'Lab run'], sweep: null,
  url: 'https://kube-dojo.github.io/k8s/cka/part1/module-1.1-control-plane/',
  places: {repository: {state: 'present'}, public_site: {public: true, state: 'deployed'}},
  release: {ready: false, verdict: 'unknown', missing: ['technical_source', 'acceptance']},
  steps: [step('page_presence', 'done'), step('structural_checks', 'done'), step('acceptance', 'unknown')],
};
const kdDangerous = {
  kind: 'kubedojo-en', kind_title: 'KubeDojo · English', slug: 'cka-5-4', title: 'Module 5.4: Worker Nodes',
  plan_status: 'coverage', page_class: 'lesson', track: 'k8s/cka', checked: true, lab_proven: true,
  segment: 'dangerous_open', missing_words: ['1 dangerous finding open', '2 dangerous findings not judged yet'],
  sweep: {dangerous_open: 1, dangerous_not_judged: 2, dangerous_repaired: 3},
  url: 'https://kube-dojo.github.io/k8s/cka/part5/module-5.4-worker-nodes/',
  places: {repository: {state: 'present'}, public_site: {public: true, state: 'deployed'}},
  release: {ready: false, verdict: 'unknown', missing: ['acceptance']},
  steps: [step('page_presence', 'done'), step('lab_execution', 'done'), step('acceptance', 'unknown')],
};
const kdLinux = {
  kind: 'kubedojo-en', kind_title: 'KubeDojo · English', slug: 'linux-2-1', title: 'Module 2.1: Namespaces',
  plan_status: 'coverage', page_class: 'lesson', track: 'linux', checked: true, lab_proven: true,
  segment: 'ready', missing_words: [], sweep: null,
  url: 'https://kube-dojo.github.io/linux/foundations/container-primitives/module-2.1-namespaces/',
  places: {repository: {state: 'present'}, public_site: {public: true, state: 'public'}},
  release: {ready: true, verdict: 'proved', missing: []},
  steps: [step('page_presence', 'done'), step('acceptance', 'done')],
};
const kdUk = {
  kind: 'kubedojo-uk', kind_title: 'KubeDojo · Ukrainian', slug: 'uk-linux-2-1', title: 'Модуль 2.1',
  plan_status: 'coverage', page_class: 'parked_uk', track: null,
  url: 'https://kube-dojo.github.io/uk/linux/foundations/container-primitives/module-2.1-namespaces/',
  places: {repository: {state: 'present'}, public_site: {public: true, state: 'deployed'}},
  release: {ready: false, verdict: 'unknown', missing: ['translation_fidelity']},
  steps: [step('page_presence', 'done')],
};

// Public KubeDojo page without a review record MUST count as live (not "work").
assert.equal(overviewGroup(kdDeployedUnreviewed, false), 'live');

const data = {
  availability: 'ok', stale: false, collected_at: '2026-12-29T12:45:00Z',
  pages: [luLive, kdDeployedUnreviewed, kdDangerous, kdLinux, kdUk],
  kubedojo: {
    sources: {navigation: 'ok', deployment: 'ok', reviews: 'ok', coverage: 'ok', sweep: 'ok', sweep_updated_at: '2026-12-29T12:45:00Z'},
    totals: {lessons: 3, public: 3, checked: 2, lab_proven: 2, accepted: 1, sweep_checked: 1,
      dangerous_open: 1, dangerous_not_judged: 2, dangerous_repaired: 3,
      segments: {ready: 1, needs_work: 0, dangerous_open: 1, not_checked: 1}},
    tracks: [
      {id: 'linux', title: 'Linux', lessons: 1, public: 1, checked: 1, lab_proven: 1, accepted: 1,
        sweep_checked: 0, dangerous_open: null, dangerous_not_judged: null, dangerous_repaired: null,
        segments: {ready: 1, needs_work: 0, dangerous_open: 0, not_checked: 0}, lesson_slugs: ['linux-2-1']},
      {id: 'k8s/cka', title: 'CKA: K8s Administrator', lessons: 2, public: 2, checked: 1, lab_proven: 1, accepted: 0,
        sweep_checked: 1, dangerous_open: 1, dangerous_not_judged: 2, dangerous_repaired: 3,
        segments: {ready: 0, needs_work: 0, dangerous_open: 1, not_checked: 1}, lesson_slugs: ['cka-1-1', 'cka-5-4']},
    ],
    excluded: {index: 165, error: 1, other: 28, parked_uk: 562, parked_uk_public: 562},
  },
};

const html = renderList(data, none, new Set(), 'k8s/cka');
const plain = visible(html).replace(/\s+/g, ' ');
// Two project bars on top, each with its own headline.
assert.match(plain, /Learn Ukrainian[\s\S]*1 page is live\. 1 is fully ready\./);
assert.match(plain, /KubeDojo[\s\S]*3 lessons are live\. 1 is good\./);
// Track cards show Linux (not checked in sweep -> "not checked", never 0) and CKA (dangerous open + not judged + repaired).
assert.match(plain, /Linux[\s\S]*1 lesson[\s\S]*Public 1[\s\S]*Findings: not checked/);
assert.match(plain, /CKA: K8s Administrator[\s\S]*2 lessons[\s\S]*Public 2[\s\S]*Dangerous open 1[\s\S]*Not judged 2[\s\S]*Repaired 3/);
// Drawer lists CKA lessons in course order (1.1 before 5.4) with plain-words missing text.
assert.match(plain, /Module 1\.1: Control Plane[\s\S]*Missing: Not checked yet · Lab run[\s\S]*Module 5\.4: Worker Nodes[\s\S]*Missing: 1 dangerous finding open · 2 dangerous findings not judged yet/);
// Excluded index/error/other and parked Ukrainian stand apart.
assert.match(plain, /Not counted as lessons: 165 index pages · 1 error page · 28 other pages/);
assert.match(html, /Parked Ukrainian pages \(562, 562 public\)/);

// When sweep file is missing, "not known" appears ONCE, not on every track card.
const noSweep = {
  ...data,
  kubedojo: {
    ...data.kubedojo,
    sources: {...data.kubedojo.sources, sweep: 'missing', deployment: 'unknown'},
    totals: {...data.kubedojo.totals, public: null, dangerous_open: null, dangerous_not_judged: null, dangerous_repaired: null},
    tracks: data.kubedojo.tracks.map(t => ({...t, public: null, sweep_checked: null, dangerous_open: null, dangerous_not_judged: null, dangerous_repaired: null})),
  },
};
const unknownHtml = visible(renderList(noSweep, none));
assert.equal((unknownHtml.match(/Not known:/g) || []).length, 1);
assert.match(unknownHtml, /3 lessons\. Live count is not known\./);

// Stale snapshot never claims KubeDojo lessons are "good".
const stalePlain = visible(renderList({...data, stale: true}, none));
assert.match(stalePlain, /3 lessons are live\. None is good\./);
""")


def test_an_open_page_shows_the_new_version_and_each_change_without_a_reload(tmp_path: Path) -> None:
    """Defect class: a version in work is hidden or mixed with the public one, a change waits for a reload, a quiet look
    rebuilds the page, or an older stored answer replaces a live one."""
    _run(tmp_path, r"""
const elements = new Map(), timers = [], asked = [];
let painted = 0;
const element = id => {
  if (!elements.has(id)) {
    let html = '';
    elements.set(id, {id, textContent: '', className: '', value: '', hidden: false, dataset: {}, addEventListener() {},
      get innerHTML() { return html; }, set innerHTML(next) { html = next; if (id === 'pages-content') painted += 1; }});
  }
  return elements.get(id);
};
globalThis.document = {getElementById: element, addEventListener() {}, activeElement: null, title: '', visibilityState: 'visible'};
globalThis.setInterval = (run, every) => { timers.push([run, every]); };
globalThis.setTimeout = () => {};
globalThis.location = {search: '?page=a1/lesson-01', pathname: '/pages'};
const ok = id => ({id, state: 'ok', read_at: '2026-12-26T21:30:00Z', reason: null, since: null});
const live = (revision, second, extra = {}) => ({revision, looked_at: `2026-12-26T21:30:0${second}Z`, changed_at: '2026-12-26T21:14:00Z',
  sources: [ok('files'), ok('github')], ...extra});
const work = {number: 7, title: 'New <b>text</b>', url: 'https://github.com/o/r/pull/7', head: 'a', draft: false, merged_at: null,
  changed_at: '2026-12-26T21:00:00Z', reason: null, steps: [step('write', 'done'), step('sound', 'done'), step('publish', 'next')]};
const full = (state, extra = {}) => ({availability: 'ok', stale: false, git_available: true, page: page('lesson-01', {title: 'Hello!'}),
  work: [], live: state, ...extra});
let answers = {};
Machinery.fetchJson = async url => {
  asked.push(url);
  const answer = url.startsWith('/api/state/page-live/') ? answers.live : answers.stored;
  if (answer instanceof Error) throw answer;
  return {data: answer, ageHeader: '0', boundHeader: '60', state: 'fresh', receivedAt: Date.now(), url};
};
const settle = () => new Promise(resolve => setImmediate(() => setImmediate(resolve)));
const tick = async every => { timers.find(([, time]) => time === every)[0](); await settle(); };
const plain = html => visible(html).replace(/\s+/g, ' ');
const top = () => plain(element('pages-live').innerHTML), body = () => element('pages-content').innerHTML;

// Without a live answer the stored records are shown, and the page says so.
answers = {live: new Error('x: HTTP 503'), stored: full(undefined)};
boot(); await settle();
assert.match(body(), /Hello!/);
assert.match(top(), /live view does not answer/);

// A course without a step file has no live view. Its stored records are the normal answer, without a warning.
answers.live = new Error('x: HTTP 404');
await tick(Machinery.REFRESH_MS);
assert.equal(element('pages-live').hidden, true);

let count = asked.length;
await tick(LIVE_EVERY_MS);
assert.equal(asked.length, count);

// After a failure that passes, the next tick of the live look shows the page, not the slower refresh.
answers.live = new Error('x: HTTP 503');
await tick(Machinery.REFRESH_MS);
answers = {live: full(live('one', 1)), stored: new Error('not asked')};
await tick(LIVE_EVERY_MS);
assert.equal(element('pages-live').hidden, false);
assert.match(top(), /Last change: 26 Dec 2026, 21:14 UTC · Last look: 21:30:01 UTC/);
assert.doesNotMatch(element('pages-live').innerHTML + body(), /class="warn"/);
assert.doesNotMatch(body(), /New version in work/);

// A quiet look asks with the revision on the page, moves the time and leaves the page alone.
let before = painted;
answers.live = {unchanged: true, live: live('one', 6)};
await tick(LIVE_EVERY_MS);
assert.match(asked.at(-1), /page-live\/v1\/a1\/lesson-01\?known=one$/);
assert.match(top(), /Last look: 21:30:06/);
assert.equal(painted, before);

// A new version gets its own row, beside the public one.
answers.live = full(live('two', 7), {work: [work]});
await tick(LIVE_EVERY_MS);
const [now, next] = body().split('New version in work');
assert.match(plain(now), /Public now[\s\S]*1 of 2 steps are done/);
assert.match(plain(next), /pull request 7 · New &lt;b&gt;text[\s\S]*2 of 3 steps are done/);
assert.match(next, /href="https:\/\/github.com\/o\/r\/pull\/7"/);

// A row without a count says why, and a silent source is named with its age.
const silent = {id: 'github', state: 'unreachable', read_at: '2026-12-26T21:00:00Z', reason: 'github_rate_limited', since: null};
const late = {id: 'files', state: 'late', read_at: '2026-12-26T21:30:00Z', reason: 'files_behind_github', since: '2026-12-26T21:20:00Z'};
answers.live = full(live('three', 8, {sources: [late, silent]}), {work: [{...work, steps: null, reason: 'version_unreadable'}]});
await tick(LIVE_EVERY_MS);
assert.match(plain(body()), /steps are not known\. One of its files could not be read/);
assert.match(top(), /behind GitHub\. The change of 26 Dec 2026, 21:20 UTC \(.* old\) is not here yet\. Our copy was read at 21:30:00 UTC/);
assert.match(top(), /GitHub cannot be read[\s\S]*limit of calls[\s\S]*from 21:00:00 UTC \(.* old\)/);

// When the Monitor falls silent the live answer stays, with a warning; the older stored one never replaces it.
answers = {live: new Error('Failed to fetch'), stored: full(undefined, {page: page('lesson-01', {title: 'Old!'})})};
await tick(LIVE_EVERY_MS);
assert.match(top(), /could not be reached[\s\S]*Newer changes can be missing/);
await tick(Machinery.REFRESH_MS);
assert.match(body(), /You see the last answer[\s\S]*Hello!/);
assert.doesNotMatch(body(), /Old!/);
answers.live = {unchanged: true, live: live('three', 9)};
await tick(LIVE_EVERY_MS);
assert.doesNotMatch(body(), /You see the last answer/);
assert.match(top(), /Last look: 21:30:09/);

// A hidden page asks nothing.
document.visibilityState = 'hidden';
count = asked.length;
await tick(LIVE_EVERY_MS);
assert.equal(asked.length, count);
""")


def test_the_page_says_in_plain_words_what_runs_what_holds_it_and_what_changed(tmp_path: Path) -> None:
    """Defect class: silence about a running step reads as "nothing runs", a cause stays a code, or old tries disappear."""
    _run(tmp_path, r"""
const at = '2026-12-26T21:14:00Z', plain = html => visible(html).replace(/\s+/g, ' ');
const data = {page: page('lesson-01', {next_action: act({needs_decision: true, decision_reason: 'owner_approval'})}), running: [], changes: []};
assert.match(plain(renderRunning(data)), /What runs now Nothing runs now\. It waits for a person\. The owner has to read it/);
assert.equal(renderRunning({...data, running: undefined}), '');   // the stored records do not know it, so they say nothing

data.page = page('lesson-01');
data.running = [
  {what: 'task', step: 'final_read', who: 'gemini-4-neon-high', mode: 'read-only', state: 'running', since: at, pr: 7},
  {what: 'runner', step: 'sound', state: 'waiting', try: 2, reason: 'no_capacity', since: null},
  {what: 'queue', position: 2, since: at, pr: 7},
  {what: 'check', name: 'Links <b>', state: 'running', since: at, pr: 7},
  {what: 'check', name: 'Frontend', state: 'failure', since: at, pr: 7},
];
assert.equal(runningText({what: 'task', who: 'gpt-6.2-sol', mode: 'read-only', state: 'running', pr: 7}), 'A review of the new version: GPT 6.2 Sol reads and checks it');
const [runs, held] = plain(renderRunning(data)).split('The new version cannot go on:');
assert.match(runs, /Final reading: Gemini 4 Neon reads and checks it, since 26 Dec 2026, 21:14 UTC · pull request 7/);
assert.match(runs, /Sound: the page runner waits, try 2\. Reason: no capacity/);
assert.match(runs, /merge queue, place 2, since/);
const asks = {what: 'runner', state: 'decision', reason: 'May it run again?', since: at, pr: 7};
assert.match(plain(renderRunning({...data, running: [asks]})), /Nothing runs now\. The new version cannot go on: The page runner needs a decision: May it run again\?, since/);
// A question of the runner is no work: the page must not say both.
assert.doesNotMatch(plain(renderPage({...data, running: [asks], page: page('lesson-01')})), /Somebody is working|Work is going on/);
assert.match(runningText({what: 'publication', state: 'deploy'}), /^It is in our files and waits to reach the public site$/);
assert.equal(changeText({what: 'published', at}), 'This version reached the public site.');
const deployed = (since, site = {}) => plain(renderPage({changes: [], page: page('lesson-01', {places: {repository: {state: 'merged_published'},
  public_site: {state: 'deployed', public: true, since, ...site}, merged_not_public: false}})}));
assert.match(deployed(at), /This version is public since 26 Dec 2026, 21:14 UTC[\s\S]*Yes, its publication succeeded/);
assert.match(deployed(null), /This version is public /);
assert.match(deployed(at), /Nobody has recorded a look/);
const looked = deployed(at, {checked_at: at});  // a look at the version before
assert.match(looked, /The last recorded look was at an older version \(recorded 26 Dec 2026/);
assert.doesNotMatch(looked, /Nobody has recorded a look/);
assert.match(deployed(at, {state: 'public', checked_at: at}), /This version is public since 26 Dec 2026, 21:14 UTC/);
assert.match(runningText({what: 'runner', step: 'source_check', part: 'gemini', state: 'running', try: 1}), /, part gemini: the page runner runs/);
assert.match(runs, /“Links &lt;b&gt;” runs/);
assert.match(held, /“Frontend” failed, since 26 Dec/);
assert.doesNotMatch(runs + held, /Nothing runs/);
// "No task is active" stood on a page while an agent and a reviewer worked on its new version.
assert.match(plain(renderPage({...data, page: page('lesson-01')})), /Somebody is working on this page now/);
assert.doesNotMatch(plain(renderPage({...data, page: page('lesson-01')})), /No task is active|Nobody has started/);

const failed = {what: 'task', at, who: 'claude-opus-5-6', mode: 'workspace-write', state: 'timeout', reason: 'process_deadline_timeout'};
data.changes = [
  {what: 'review', at, who: 'gpt-6.2-sol', state: 'CHANGES_REQUESTED', pr: 7},
  {what: 'step', at, who: 'gemini-4-neon, gpt-6.2-sol', step: 'sound', state: 'does not count', reason: 'too_early'},
  {what: 'attempt', at, step: 'sound', try: 1, state: 'failed', reason: null}, {what: 'merged', at, pr: 7},
  {what: 'files', at, pr: 7}, {what: 'queue', at, pr: 7}, failed,
];
const html = renderChanges(data);
assert.match(plain(html), /21:14 UTC GPT 6\.2 Sol asked for changes\. · pull request 7/);
assert.match(plain(html), /Sound: does not count, by Gemini 4 Neon and GPT 6\.2 Sol\. It was done before an earlier step was finished/);
assert.match(plain(html), /Sound, try 1: failed\./);
assert.equal(changeText({what: 'closed', at, pr: 7}), 'The new version was given up: its pull request was closed.');
assert.equal(changeText({what: 'check', at, name: 'Links', state: 'success'}), 'The check “Links” passed.');
assert.equal(changeText({what: 'queue', at, state: 'queued', reason: null}), 'The new version entered the merge queue.');
assert.equal(changeText({what: 'queue', at, state: 'removed', reason: 'failed_checks'}), 'The new version left the merge queue. Reason: failed checks.');
assert.match(html, /1 earlier change<\/summary>[\s\S]*Claude Opus 5\.6 \(writing\) ran out of time\. Reason: process deadline timeout/);
assert.match(plain(renderChanges({changes: []})), /No change is recorded/);
""")


def test_a1_tiles_and_work_rows_follow_lesson_numbers_despite_different_gap_counts(tmp_path: Path) -> None:
    """A later lesson with more gaps must not outrank an earlier lesson or lose its number."""
    _run(tmp_path, r"""
const items = [10,4,100].map(n => page('lesson-'+String(n).padStart(2,'0'), {
  title: n === 4 ? 'Good day!' : 'Reading', places:site('not_public',false),
  steps:[step('write','next')],attention_steps:n === 10 ? ['sound','write'] : []}));
const [tiles, rows] = renderList({pages:items}, none).split('What the signs mean');
for (const part of [tiles, rows]) assert.match(visible(part), /Lesson 4: Good day!.*Lesson 10: Reading.*Lesson 100: Reading/s);
assert.match(visible(renderList({pages:items}, {...none,text:'Lesson 4'})), /Good day!/);
""")


def test_slow_live_and_order_readers_never_hold_the_first_stored_page_or_replace_a_newer_row(tmp_path: Path) -> None:
    """An unresolved live or orders promise used to leave the page blank even with a stored answer."""
    _run(tmp_path, r"""
const elements = new Map(), pending = {}, asked = [];
const element = id => {
  if (!elements.has(id)) elements.set(id,{id,textContent:'',innerHTML:'',hidden:false,dataset:{},addEventListener(){}});
  return elements.get(id);
};
globalThis.document = {getElementById:element,addEventListener(){},activeElement:null,title:'',visibilityState:'visible'};
globalThis.setInterval = () => {};
globalThis.location = {search:'?page=a1/lesson-04',pathname:'/pages'};
const response = data => ({data,ageHeader:'0',boundHeader:'60',state:'fresh',receivedAt:Date.now()});
const full = title => ({availability:'ok',stale:false,page:page('lesson-04',{title,workflow_sha256:'x'})});
Machinery.fetchJson = async url => {
  const name = url.split('/')[3];
  asked.push(name);
  if (name==='page') return response(full('Stored lesson'));
  return new Promise(resolve => {pending[name] = resolve;});
};
const settle = () => new Promise(resolve => setImmediate(() => setImmediate(resolve)));
boot(); await settle();
assert.match(element('pages-content').innerHTML,/Stored lesson/);
assert.ok(asked.includes('page-live'));
pending['page-live'](response({...full('Fresh lesson'),live:{revision:'one',sources:[]}}));
await settle();
assert.match(element('pages-content').innerHTML,/Fresh lesson/);
pending['page-requests'](response({orders:[]}));
await settle();
assert.doesNotMatch(element('pages-content').innerHTML,/Stored lesson/);
""")


def test_open_list_shows_worker_and_proposal_changes_without_reloading_the_snapshot(tmp_path: Path) -> None:
    """A fixed snapshot must not hide a new worker or keep showing a closed PR and a finished task."""
    _run(tmp_path, r"""
const original = [page('lesson-08', {places:site('not_public',false), title:'Writing', steps:[step('write','next')]}),
  page('person',{kind:'life',title:'Life'})];
const now = {running:['a1/lesson-08'], pulls:{'a1/lesson-08':[14892],'bio/person':[19]}};
const current = {pages:original,activity:now};
const html = visible(renderList(current,none));
assert.match(html,/Lesson 8: Writing.*Work in progress.*#14892/s);
assert.match(html,/Life.*#19/s);
const later = {pages:original,activity:{running:[],pulls:{}}};
assert.doesNotMatch(visible(renderList(later,none)), /Work in progress|#14892|#19/);
assert.deepEqual(original.map(isWorking),[false,false]);
""")


def test_open_list_keeps_work_and_its_age_when_activity_fetch_fails(tmp_path: Path) -> None:
    """Defect class: a missing live response clears the worker from the list or hides the age of the last observation."""
    _run(tmp_path, r"""
const elements = new Map(), timers = [];
const element = id => {
  if (!elements.has(id)) elements.set(id, {id, innerHTML: '', textContent: '', className: '', value: '', dataset: {},
    addEventListener() {}});
  return elements.get(id);
};
globalThis.document = {getElementById: element, addEventListener() {}, activeElement: null};
globalThis.location = {search: '?state=working', pathname: '/pages'};
globalThis.setInterval = (run, every) => { timers.push([run, every]); };
globalThis.setTimeout = () => {};
const live = {head: 'a'.repeat(40), running: ['a1/lesson-05'], pulls: {},
  activity: {id: 'tasks', state: 'ok', read_at: '2026-12-27T12:15:00Z'}, github: {state: 'ok'}};
let activity = {...live, head: null, running: [], activity: {id: 'tasks', state: 'reading', read_at: null}};
Machinery.fetchJson = async url => {
  if (url === LIVE_URL && activity instanceof Error) throw activity;
  const data = url === LIVE_URL ? activity : {availability: 'ok', stale: false,
    pages: [page('lesson-05', {title: 'The fifth lesson', next_action: act({in_progress: true})})]};
  return {data, ageHeader: '1', boundHeader: '420', state: 'fresh', receivedAt: Date.now(), url};
};
boot();
await new Promise(resolve => setImmediate(resolve));
assert.match(element('pages-content').innerHTML, /The fifth lesson/);
const poll = timers.find(([, every]) => every === LIVE_EVERY_MS)[0];
activity = live;
await poll();
assert.match(element('pages-live').textContent, /12:15/);
activity = new Error('HTTP 503');
await poll();
assert.match(element('pages-content').innerHTML, /The fifth lesson/);
assert.match(element('pages-live').textContent, /12:15/);
assert.match(element('pages-live').textContent, /could not be refreshed/);
activity = {...live, running: []};
await poll();
assert.doesNotMatch(element('pages-content').innerHTML, /The fifth lesson/);
""")


def test_kubedojo_unknown_coverage_and_idle_live_wake_do_not_show_false_zero_or_stall(tmp_path: Path) -> None:
    """Defect class: unavailable coverage renders 0/None is good instead of not known, or idle wake waits 5 s before re-checking late GitHub."""
    _run(tmp_path, r"""
const kd = {
  sources: {navigation: 'ok', deployment: 'ok', reviews: 'ok', coverage: 'unavailable', lab: 'unknown', sweep: 'missing'},
  totals: {lessons: 10, public: 10, checked: 2, lab_proven: null, accepted: null, sweep_checked: null,
    dangerous_open: null, dangerous_not_judged: null, dangerous_repaired: null,
    segments: {ready: 0, needs_work: 2, dangerous_open: 0, not_checked: 8}},
  tracks: [{id: 'linux', title: 'Linux', lessons: 10, public: 10, checked: 2, lab_proven: null,
    segments: {ready: 0, needs_work: 2, dangerous_open: 0, not_checked: 8}, lesson_slugs: []}],
  excluded: {index: 0, error: 0, other: 0, parked_uk: 0, parked_uk_public: 0},
};
const html = renderKubeDojoBar(kd, {stale: false});
assert.match(visible(html), /10 lessons are live\. Good count is not known\./);
assert.match(html, /Good <b>—<\/b>/);
assert.match(visible(html), /Not known:.*acceptance coverage.*lab CI runs.*dangerous findings/);
assert.doesNotMatch(visible(html), /None is good/);

// Idle wake schedules one fast follow-up (LIVE_WAKE_MS) when GitHub is late/reading, then returns to steady state.
const elements = new Map(), scheduled = [];
const element = id => {
  if (!elements.has(id)) elements.set(id, {id, innerHTML: '', textContent: '', className: '', value: '', dataset: {},
    hidden: false, addEventListener() {}});
  return elements.get(id);
};
globalThis.document = {getElementById: element, addEventListener() {}, activeElement: null, visibilityState: 'visible'};
globalThis.location = {search: '', pathname: '/pages'};
globalThis.setInterval = () => {};
globalThis.setTimeout = (fn, ms) => { scheduled.push([fn, ms]); return scheduled.length; };
let liveResp = {head: 'a'.repeat(40), running: [], pulls: {}, deployed: 'a'.repeat(40),
  activity: {id: 'tasks', state: 'ok', read_at: '2026-12-29T11:17:00Z'},
  github: {id: 'github', state: 'late', read_at: '2026-12-29T08:51:00Z'}};
Machinery.fetchJson = async url => ({
  data: url === LIVE_URL ? liveResp : {availability: 'ok', stale: false, pages: []},
  ageHeader: '1', boundHeader: '420', state: 'fresh', receivedAt: Date.now(), url,
});
boot();
await new Promise(resolve => setImmediate(resolve));
assert.equal(scheduled.length, 1);
assert.equal(scheduled[0][1], LIVE_WAKE_MS);
assert.match(element('pages-live').textContent, /GitHub was not read in time/);
liveResp = {...liveResp, github: {id: 'github', state: 'ok', read_at: '2026-12-29T11:17:02Z'}};
await scheduled[0][0]();
assert.equal(scheduled.length, 1); // no further wake retry once healthy
assert.doesNotMatch(element('pages-live').textContent, /GitHub was not read in time/);
""")


def test_one_page_shows_each_edition_steps_prompt_language_unreadable_distinction_and_next_version(tmp_path: Path) -> None:
    """Defect class (AC-01/AC-02/AC-03/AC-04): editions share steps, hide unreadable records as pre-recording, show prompt language on kept rows, hardcode For 1.0, or bloat list rows."""
    _run(tmp_path, r"""
const sha = ch => ch.repeat(64);
const versions = {
  selected: {version: "1.2", date: "2026-12-29", change: "Third edition.", sha256: sha("c")},
  kept: [
    {version: "0.9", date: "2026-12-25", change: "Early draft.", sha256: sha("0"), state: "waiting"},
    {version: "1.0", date: "2026-12-26", change: "First checked.", sha256: sha("a"), state: "former"},
    {version: "1.1", date: "2026-12-27", change: "Second checked.", sha256: sha("b"), state: "former"},
    {version: "0.9", date: "2026-12-24", change: "Broken archive.", sha256: sha("d"), state: "former"},
  ],
};
const editions = {
  selected: {
    version: "1.2", date: "2026-12-29", change: "Third edition.", sha256: sha("c"),
    prompt_language: "uk", status: "ok", writer: "claude-opus-5-6", editor: "gpt-6.3-astra", reviewer: "gemini-4-neon",
    steps: [
      {id: "write", when: "2026-12-29T10:00:00Z"},
      {id: "final_read", when: "2026-12-29T12:00:00Z", url: "https://github.com/org/repo/pull/12#issuecomment-1"},
    ],
  },
  kept: [
    {version: "0.9", date: "2026-12-25", change: "Early draft.", sha256: sha("0"), state: "waiting", status: "none", steps: []},
    {version: "1.0", date: "2026-12-26", change: "First checked.", sha256: sha("a"), state: "former", status: "ok",
      writer: "claude-opus-5-6", editor: "gpt-6.3-astra", reviewer: "gemini-4-neon",
      steps: [{id: "write", when: "2026-12-26T10:00:00Z"}, {id: "final_read", when: "2026-12-26T12:00:00Z", url: "javascript:bad()"}]},
    {version: "1.1", date: "2026-12-27", change: "Second checked.", sha256: sha("b"), state: "former", status: "ok",
      writer: "gpt-6.3-astra", editor: "claude-opus-5-6", reviewer: "gemini-4-neon",
      steps: [{id: "write", when: "2026-12-27T10:00:00Z"}]},
    {version: "0.9", date: "2026-12-24", change: "Broken archive.", sha256: sha("d"), state: "former", status: "unreadable", steps: []},
  ],
};
const release = {ready: false, missing: ["sound"], verdict: "missing"};
const item = page("lesson-01", {versions, editions, release});
const work = [{
  number: 20, title: "Draft 2.0", url: "https://github.com/org/repo/pull/20", head: "a".repeat(40),
  draft: true, merged_at: null, changed_at: "2026-12-30T08:00:00Z", reason: null,
  versions: {selected: {version: "draft of 2.0", date: "2026-12-30", change: "Rewrite.", sha256: sha("e")}, kept: []},
  prompt_language: "en",
  steps: [step("write", "done", {when: "2026-12-30T08:00:00Z", who: ["claude-opus-5-6"]}), step("sound", "missing")],
}];

// AC-04: list row omits edition steps and prompt language, while still fixing "For 1.2:".
const rowText = visible(renderRow(item));
assert.match(rowText, /For 1\.2: Sound/);
assert.doesNotMatch(rowText, /For 1\.0:|Made before the steps were recorded|Language of the prompt|26 Dec 2026, 10:00 UTC/);

// AC-01, AC-02, AC-03 on one-page view with a draft proposal.
const html = renderPage({page: item, work});
const [pubPart, draftPart] = html.split("New version in work");
const keptSection = pubPart.split('<ul aria-label="Kept versions">')[1].split('</div>')[0];
const keptItems = keptSection.split(/(?=<li>(?:waiting|former) ·)/).filter(Boolean);
const selPart = pubPart.split('<ul aria-label="Kept versions">')[0];

assert.match(visible(selPart), /Version 1\.2[\s\S]*For 1\.2: Sound[\s\S]*Language of the prompt: Ukrainian/);
assert.match(visible(selPart), /Written by Claude Opus 5\.6, edited by GPT 6\.3 Astra, read by Gemini 4 Neon\./);
assert.match(visible(selPart), /Text and page · 29 Dec 2026, 10:00 UTC/);
assert.ok(selPart.includes('href="https://github.com/org/repo/pull/12#issuecomment-1"'));
assert.doesNotMatch(visible(selPart), /26 Dec 2026, 10:00 UTC|27 Dec 2026, 10:00 UTC|30 Dec 2026, 08:00 UTC/);

// Kept 0.9: pre-recording only, no prompt language, no steps.
assert.match(visible(keptItems[0]), /Early draft\.[\s\S]*Made before the steps were recorded/);
assert.doesNotMatch(visible(keptItems[0]), /Language of the prompt|The record of this edition cannot be read|Text and page/);
// Kept 1.0: its own time, no javascript: URL, no prompt language, no 1.1/1.2 times.
assert.match(visible(keptItems[1]), /Text and page · 26 Dec 2026, 10:00 UTC/);
assert.doesNotMatch(keptItems[1], /javascript:/);
assert.doesNotMatch(visible(keptItems[1]), /Language of the prompt|27 Dec 2026, 10:00 UTC|29 Dec 2026, 10:00 UTC/);
// Kept 1.1: its own time and writer, no 1.0/1.2 times.
assert.match(visible(keptItems[2]), /Written by GPT 6\.3 Astra[\s\S]*Text and page · 27 Dec 2026, 10:00 UTC/);
assert.doesNotMatch(visible(keptItems[2]), /Language of the prompt|26 Dec 2026, 10:00 UTC|29 Dec 2026, 10:00 UTC/);
// Broken kept record: unreadable sentence only, NEVER pre-recording.
assert.match(visible(keptItems[3]), /The record of this edition cannot be read/);
assert.doesNotMatch(visible(keptItems[3]), /Made before the steps were recorded|Language of the prompt/);

// Draft of 2.0: For 2.0:, English prompt language, its own step, no 1.x times.
assert.match(visible(draftPart), /Version draft of 2\.0[\s\S]*For 2\.0: Sound[\s\S]*Language of the prompt: English/);
assert.match(visible(draftPart), /Text and page · 30 Dec 2026, 08:00 UTC/);
assert.doesNotMatch(visible(draftPart), /29 Dec 2026, 10:00 UTC|26 Dec 2026, 10:00 UTC/);

// AC-03: 0.9 -> For 1.0:, draft of 2.0 -> For 2.0:, missing prompt language -> not recorded.
const v09 = page("lesson-02", {
  versions: {selected: {version: "0.9", date: "2026-12-26", change: "Initial.", sha256: sha("1")}, kept: []},
  editions: {selected: {version: "0.9", date: "2026-12-26", change: "Initial.", sha256: sha("1"), prompt_language: null, status: "none", steps: []}, kept: []},
  release: {ready: false, missing: ["sound"], verdict: "missing"},
});
assert.match(visible(renderPage({page: v09})), /For 1\.0: Sound and release version[\s\S]*Language of the prompt not recorded[\s\S]*Made before the steps were recorded/);
const vDraft = page("lesson-02", {
  versions: {selected: {version: "draft of 2.0", date: "2026-12-30", change: "Next.", sha256: sha("2")}, kept: []},
  release: {ready: false, missing: ["sound"], verdict: "missing"},
});
assert.match(visible(renderRow(vDraft)), /For 2\.0: Sound and release version/);

// Unreadable prompt-language.tsv surfaces both as a page-level .warn fault and in noticeHtml workflow_errors, never as "not recorded".
const vBrokenLang = page("lesson-02", {
  versions: {selected: {version: "1.0", date: "2026-12-26", change: "Released.", sha256: sha("3")}, kept: []},
  editions: {selected: {version: "1.0", date: "2026-12-26", change: "Released.", sha256: sha("3"), prompt_language: "unreadable", status: "none", steps: []}, kept: []},
  release: {ready: true, missing: [], verdict: "proved"},
});
const brokenHtml = renderPage({page: vBrokenLang});
assert.match(brokenHtml, /<span class="warn">Language of the prompt cannot be read<\/span>/);
assert.doesNotMatch(visible(brokenHtml), /Language of the prompt not recorded/);
const errNotice = noticeHtml(
  {availability: "ok", stale: false, git_available: true, workflow_errors: [{file: "plans/prompt-language.tsv", error: "prompt_language_table_unreadable"}]},
  {ageHeader: "1", boundHeader: "420", state: "fresh", receivedAt: Date.now()},
);
assert.match(errNotice, /plans\/prompt-language\.tsv: prompt language table unreadable/);
""")


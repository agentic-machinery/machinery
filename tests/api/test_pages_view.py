"""The Monitor page "Lessons and results" (/pages): New, How far, courses, lessons, routing, and failure states (#3973)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from lu_machinery.api.main import app
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.orchestration.fleet_repos import resolve_active_fleet_repo

_DASHBOARDS = machinery_path("api/dashboards")

_HELPERS = r"""
const assert = require('node:assert/strict');
const NOW = Date.parse('2026-12-30T14:20:00Z');
const step = (id, status, extra = {}) => ({id, title: `Plan for ${id}`, status, needs: [], who: [], ...extra});
const site = (state, isPublic, merged = false) => ({
  plan: {state: 'planned'},
  repository: {state: isPublic ? 'merged_published' : 'absent'},
  public_site: {state, public: isPublic},
  merged_not_public: merged,
});
const page = (slug, extra = {}) => ({
  kind: 'a1', kind_title: 'A1 lessons', slug, title: slug, plan_status: 'planned',
  places: site('public', true),
  versions: {selected: {version: '1.0', date: '2026-12-29', change: 'First release'}, kept: []},
  release: {ready: true, verdict: 'proved', missing: []},
  steps: [step('plan', 'done'), step('write', 'done'), step('sound', 'done'), step('teacher_read', 'done'), step('owner_read', 'not yet')],
  attention_steps: [], next_action: null, url: `/a1/${slug}/`, ...extra,
});
const visible = html => html.replace(/<details[\s\S]*?<\/details>/g, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
const kindMeta = (kind, title, planList, extra = {}) => ({
  kind, title,
  steps: [{id: 'plan'}, {id: 'write'}, ...(kind === 'a1' ? [{id: 'sound'}, {id: 'owner_read'}] : [])],
  plan_comparison: {plan_list_available: planList, planned_total: planList ? 114 : 0, planned_without_files: 0},
  ...extra,
});

function makeBootEnv({search = '', hash = '', scrollY = 0} = {}) {
  const elements = new Map();
  const listeners = {doc: new Map(), win: new Map()};
  const historyStack = [{url: `/pages${search}${hash}`, hash}];
  let historyIdx = 0;
  let curScroll = scrollY;
  const makeEl = id => ({
    id, innerHTML: '', textContent: '', className: '', hidden: false,
    dataset: id === 'pages-overview' ? {repository: 'learn-ukrainian/learn-ukrainian.github.io'} : {},
    listeners: new Map(),
    addEventListener(k, fn) { if (!this.listeners.has(k)) this.listeners.set(k, []); this.listeners.get(k).push(fn); },
    removeEventListener(k, fn) { const l = this.listeners.get(k); if (l) this.listeners.set(k, l.filter(x => x !== fn)); },
    querySelector(sel) {
      if (sel === '.detail-title') return {focus() { doc.activeElement = this; }};
      return null;
    },
    querySelectorAll() { return []; },
    contains() { return false; },
    focus() { doc.activeElement = this; },
    clickBack() {
      for (const fn of this.listeners.get('click') || []) {
        fn({target: {closest: s => (s === '[data-detail-back]' ? {} : null)}, preventDefault() {}});
      }
    },
  });
  const doc = {
    activeElement: null, visibilityState: 'visible', title: '',
    getElementById: id => { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); },
    addEventListener(k, fn) { if (!listeners.doc.has(k)) listeners.doc.set(k, []); listeners.doc.get(k).push(fn); },
    removeEventListener(k, fn) { const l = listeners.doc.get(k); if (l) listeners.doc.set(k, l.filter(x => x !== fn)); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    contains() { return true; },
  };
  const loc = {
    pathname: '/pages', search,
    get hash() { return historyStack[historyIdx].hash; },
    set hash(next) {
      const h = next ? (next.startsWith('#') ? next : `#${next}`) : '';
      historyStack.splice(historyIdx + 1);
      historyStack.push({url: `/pages${this.search}${h}`, hash: h});
      historyIdx = historyStack.length - 1;
      for (const fn of listeners.win.get('hashchange') || []) fn();
    },
  };
  const hist = {
    get length() { return historyStack.length; },
    replaceState(_s, _t, url) {
      const u = new URL(url, 'http://monitor');
      loc.search = u.search;
      historyStack[historyIdx] = {url, hash: u.hash};
    },
    back() {
      if (historyIdx > 0) {
        historyIdx -= 1;
        for (const fn of listeners.win.get('hashchange') || []) fn();
      }
    },
  };
  const win = {
    location: loc, history: hist,
    get scrollY() { return curScroll; },
    scrollTo(_x, y) { curScroll = y; },
    addEventListener(k, fn) { if (!listeners.win.has(k)) listeners.win.set(k, []); listeners.win.get(k).push(fn); },
    removeEventListener(k, fn) { const l = listeners.win.get(k); if (l) listeners.win.set(k, l.filter(x => x !== fn)); },
  };
  const storageMap = new Map();
  const storage = {
    getItem: k => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v)),
    removeItem: k => storageMap.delete(k),
  };
  const timers = [], timeouts = [];
  globalThis.document = doc;
  globalThis.window = win;
  globalThis.location = loc;
  globalThis.history = hist;
  Object.defineProperty(globalThis, 'sessionStorage', {value: storage, configurable: true});
  globalThis.setInterval = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
  globalThis.setTimeout = (fn, ms) => { timeouts.push([fn, ms]); return timeouts.length; };
  globalThis.clearTimeout = () => {};
  const clickLink = (href, scroll = 240) => {
    curScroll = scroll;
    const anchor = {
      id: 'trig-link', dataset: {detailTrigger: href},
      getAttribute: a => (a === 'href' ? href : null),
      focus() { doc.activeElement = this; },
    };
    for (const fn of listeners.doc.get('click') || []) {
      fn({target: {closest: s => (s === 'a[href]' ? anchor : null)}});
    }
    const idx = href.indexOf('#');
    if (idx >= 0) loc.hash = href.slice(idx);
    return anchor;
  };
  const settle = () => new Promise(r => setImmediate(() => setImmediate(r)));
  return {doc, win, loc, hist, el: id => doc.getElementById(id), timers, timeouts, clickLink, settle, getScroll: () => curScroll};
}
"""


def _run(tmp_path: Path, script: str) -> None:
    html = (_DASHBOARDS / "pages.html").read_text(encoding="utf-8")
    inline = html.split('<script src="/machinery.js"></script>', 1)[1].split("<script>", 1)[1].split("</script>", 1)[0]
    program = tmp_path / "pages_test.cjs"
    program.write_text(
        f"const Machinery = require({json.dumps(str(_DASHBOARDS / 'machinery.js'))});\n{inline}\n{_HELPERS}\n"
        f"(async () => {{{script}}})().catch(error => {{ console.error(error); process.exit(1); }});\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(program)], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr


def test_overview_new_column_merges_versions_media_handles_unknown_site_and_groups_all_n_by_day(tmp_path: Path) -> None:
    """Defect class: media journal entries unnamed, unknown site drops all lessons, or All N renders 71 rows ungrouped."""
    _run(tmp_path, r"""
useRepository('learn-ukrainian/learn-ukrainian.github.io');
const pages = Array.from({length: 30}, (_, i) => page(`lesson-${String(i + 1).padStart(2, '0')}`, {
  title: `Lesson title ${i + 1}`,
  versions: {selected: {version: `1.${i % 3}`, date: `2026-12-${String(Math.max(1, 30 - Math.floor(i / 5))).padStart(2, '0')}`, change: `feat(a1): new dialogues (#${100 + i})`}, kept: []},
}));
const journal = {
  availability: 'available',
  entries: [
    {id: 1, type: 'landed', occurred_at: '2026-12-30T10:00:00Z', project: 'films', headline: 'feat(video): Saint Sophia film', body: '', links: [{label: 'Watch film', url: 'https://learn-ukrainian.github.io/films/sophia.mp4'}]},
    {id: 2, type: 'landed', occurred_at: '2026-12-30T09:00:00Z', project: 'public', headline: 'Recorded voices for lesson 5', body: '', links: [{label: 'Listen', url: 'https://learn-ukrainian.github.io/audio/l05.mp3'}]},
    {id: 3, type: 'landed', occurred_at: '2026-12-30T08:00:00Z', project: 'public', headline: 'New portrait illustration of Lesia', body: '', links: [{label: 'Portrait', url: 'https://learn-ukrainian.github.io/img/lesia.webp'}]},
    {id: 4, type: 'landed', occurred_at: '2026-12-30T11:00:00Z', project: 'public', headline: 'Landed without a link', body: '', links: []},
    {id: 5, type: 'note', occurred_at: '2026-12-30T12:00:00Z', project: 'public', headline: 'Not a landed entry', body: '', links: [{label: 'Link', url: 'https://example.org/x'}]},
  ],
};
const state = {pages: {availability: 'ok', pages, kinds: []}, journal};
const items = collectNewItems(state, NOW);
assert.equal(items.length, 33);
assert.deepEqual(items.slice(0, 3).map(i => i.tag), ['Film', 'Sound', 'Picture']);
const html = renderNewColumn(state, NOW);
assert.equal((html.match(/<li /g) || []).length, 8);
assert.match(html, /href="#list\/new"[\s\S]*All 33/);
assert.doesNotMatch(visible(html), /feat\(a1\):|feat\(video\):|#10\d|2026-12-|UTC|Landed without a link|Not a landed entry/);

// Grouped by day, first 25, then "Older ones (8)".
const allView = newListViewSpec([], state, NOW);
assert.match(allView.bodyHtml, /<h3 class="lr-day-head">Today<\/h3>/);
assert.equal((allView.bodyHtml.match(/<li /g) || []).length, 25);
assert.match(allView.bodyHtml, /href="#list\/new\/older"[\s\S]*Older ones \(8\)/);
const olderView = newListViewSpec(['older'], state, NOW);
assert.equal((olderView.bodyHtml.match(/<li /g) || []).length, 8);

// When public site address is unknown (non-*.github.io repo), items still appear without dropping them.
useRepository('org/content-repo');
const noSiteHtml = renderNewColumn(state, NOW);
assert.equal((noSiteHtml.match(/<li /g) || []).length, 8);
assert.match(visible(noSiteHtml), /address of the public site is not known/i);
assert.doesNotMatch(visible(noSiteHtml), /Nothing new to show yet/);
""")


def test_how_far_counts_ac01_kubedojo_three_groups_and_plain_wording(tmp_path: Path) -> None:
    """Defect class (AC-01/AC-03): counts disagree with routes, KubeDojo numbers do not add up to total, or old wording remains."""
    _run(tmp_path, r"""
const a1Online = Array.from({length: 10}, (_, i) => page(`lesson-${String(i + 1).padStart(2, '0')}`, {
  steps: [step('plan', 'done'), step('write', 'done'), step('sound', 'done'), step('owner_read', i === 0 ? 'done' : 'not yet')],
}));
const a1Waiting = Array.from({length: 19}, (_, i) => page(`lesson-${i + 11}`, {
  places: site('not_public', false), steps: [step('plan', 'done'), step('write', 'missing'), step('owner_read', 'not yet')],
}));
const a1Planned = Array.from({length: 7}, (_, i) => page(`lesson-${i + 30}`, {
  places: site('not_public', false), steps: [step('plan', 'done'), step('write', 'not yet'), step('owner_read', 'not yet')],
}));
const a1NameOnly = Array.from({length: 78}, (_, i) => page(`lesson-${i + 37}`, {
  plan_status: 'planned_without_files', places: site('not_public', false), steps: [step('plan', 'next'), step('owner_read', 'not yet')],
}));
const histPages = [
  page('kyiv', {kind: 'history', kind_title: 'History lessons', url: '/hist/kyiv/', steps: [step('scenes', 'done'), step('draft', 'done')]}),
  page('slovo', {kind: 'history', kind_title: 'History lessons', url: '/hist/slovo/', places: site('not_public', false), steps: [step('scenes', 'done'), step('draft', 'missing')]}),
];
const lifePages = [
  page('volodymyr', {kind: 'life', kind_title: 'Lives', url: '/bio/volodymyr/', steps: [step('scenes', 'done'), step('draft', 'done')]}),
];
const pulls = {
  'a1/lesson-01': [15175], // already online -> not double-counted
  ...Object.fromEntries(Array.from({length: 19}, (_, i) => [`a1/lesson-${i + 11}`, [14800 + i]])),
  'bio/borys-hrinchenko': [14628], // PR-only life -> counts in written and waiting
};
const kd = {
  sources: {navigation: 'ok', deployment: 'ok', reviews: 'ok', coverage: 'unavailable', sweep: 'missing'},
  totals: {lessons: 913, public: 913, checked: 54, segments: {ready: 0, needs_work: 92, dangerous_open: 0, not_checked: 821}},
  tracks: [{id: 'linux', title: 'Linux', lessons: 100, public: 100, checked: 12, dangerous_open: 0, segments: {ready: 0, needs_work: 20, dangerous_open: 0, not_checked: 80}, lesson_slugs: []}],
};
const data = {
  availability: 'ok', stale: false,
  kinds: [kindMeta('a1', 'A1 lessons', true), kindMeta('history', 'History lessons', false), kindMeta('life', 'Lives', false)],
  pages: [...a1Online, ...a1Waiting, ...a1Planned, ...a1NameOnly, ...histPages, ...lifePages],
  kubedojo: kd,
};
const activity = {running: [], pulls, github: {id: 'github', state: 'ok', read_at: '2026-12-30T14:19:00Z'}, activity: {id: 'tasks', state: 'ok', read_at: '2026-12-30T14:19:00Z'}};
const state = {pages: data, activity, pagesStale: false};

const {courses} = buildCourses(state);
const a1 = courses.find(c => c.kind === 'a1');
assert.deepEqual([a1.online, a1.waiting, a1.planned, a1.onlyName, a1.ownerRead], [10, 19, 7, 78, 1]);

const html = visible(renderHowFarColumn(state));
assert.match(html, /A1 lessons\s*›\s*10 online 19 written and waiting 7 planned 78 only a name 1 read by you/);
assert.match(html, /History lessons\s*›\s*1 online 0 written and waiting 1 planned how many are planned is not written down/);
assert.doesNotMatch(html, /no plan list|read by the owner/);
assert.match(html, /Lives\s*›\s*1 online 1 written and waiting 0 planned how many are planned is not written down/);
// KubeDojo three groups add up to 913 (0 + 92 + 821 = 913), same in each track (0 + 20 + 80 = 100).
assert.match(html, /KubeDojo\s*›\s*0 good 92 need work \(54 of them checked\) 821 not checked/);
const kdCourse = courseDetailSpec(['kubedojo'], state, NOW);
assert.match(kdCourse.summary, /0 good, 92 need work \(54 of them checked\), 821 not checked/);
assert.match(visible(kdCourse.bodyHtml), /Linux 100 lessons 0 good 20 need work \(12 of them checked\) 80 not checked/);

// Unreadable GitHub -> waiting is not known, NEVER 0.
const noGh = visible(renderHowFarColumn({pages: data, activity: {running: [], pulls: {}, github: {state: 'unreachable', read_at: null}}, pagesStale: false}));
assert.match(noGh, /A1 lessons\s*›\s*10 online written and waiting not known/);
assert.doesNotMatch(noGh, /A1 lessons\s*›\s*10 online 0 written and waiting/);
// Unreadable KubeDojo reviews & sweep -> not known, NEVER 0.
const noKd = visible(renderHowFarColumn({
  pages: {...data, kubedojo: {...kd, sources: {deployment: 'unknown', reviews: 'missing', sweep: 'missing'}}},
  activity, pagesStale: false,
}));
assert.match(noKd, /KubeDojo\s*›\s*good not known need work not known not checked not known/);
""")


def test_course_view_legend_written_text_mark_waiting_owner_and_parts(tmp_path: Path) -> None:
    """Defect class (AC-02/AC-03): course table lacks legend, written-waiting Text mark, 'read by you', waiting day/who, or parts for large courses."""
    _run(tmp_path, r"""
useRepository('learn-ukrainian/learn-ukrainian.github.io');
const a1Pages = [
  page('lesson-10', {title: 'Ten', places: site('public', true), versions: {selected: {version: '1.2', date: '2026-12-29', change: 'Updated'}}, steps: [step('plan', 'done'), step('write', 'done'), step('sound', 'done'), step('owner_read', 'outdated')]}),
  page('lesson-01', {title: 'Hello!', places: site('public', true), steps: [step('plan', 'done'), step('write', 'done'), step('sound', 'done'), step('teacher_read', 'done'), step('owner_read', 'done')]}),
  page('lesson-11', {title: 'Waiting nobody', places: site('not_public', false), steps: [step('plan', 'done'), step('write', 'next'), step('sound', 'not yet'), step('owner_read', 'not yet')]}),
  page('lesson-12', {title: 'Waiting Codex', places: site('not_public', false), steps: [step('plan', 'done'), step('write', 'next'), step('sound', 'not yet'), step('owner_read', 'not yet')]}),
  ...Array.from({length: 25}, (_, i) => page(`lesson-${i + 13}`, {plan_status: 'planned_without_files', places: site('not_public', false)})),
];
const state = {
  pages: {availability: 'ok', stale: false, kinds: [kindMeta('a1', 'A1 lessons', true)], pages: a1Pages},
  activity: {
    running: ['a1/lesson-12'],
    pulls: {'a1/lesson-11': [14814], 'a1/lesson-12': [14810]},
    github: {id: 'github', state: 'ok', read_at: '2026-12-30T14:19:00Z'},
    activity: {id: 'tasks', state: 'ok', read_at: '2026-12-30T14:19:00Z'},
  },
  prs: {
    status: 'ok',
    repositories: [{
      key: 'public', status: 'ok', repository: 'learn-ukrainian/learn-ukrainian.github.io',
      pull_requests: [
        {number: 14814, title: 'feat(a1): lesson 11', created_at: '2026-12-27T10:00:00Z', url: 'https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14814', task_reference: null},
        {number: 14810, title: 'feat(a1): lesson 12', created_at: '2026-12-27T11:00:00Z', url: 'https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14810', task_reference: 'lead1-write12'},
      ],
    }],
  },
  brief: {
    running: {items: [{task_id: 'lead1-write12', agent: 'codex', model: 'gpt-6.2-sol', state: 'running', results: [{kind: 'page', url: '/pages?page=a1/lesson-12'}]}]},
  },
  pagesStale: false,
};

const spec = courseDetailSpec(['a1'], state, NOW);
assert.equal((spec.bodyHtml.match(/<tr><td>/g) || []).length, 20);
assert.match(spec.bodyHtml, /href="#list\/course\/a1\/all"[\s\S]*All 29/);
// Legend below table and written-and-waiting mark (✎) in column Text for lesson 11.
assert.match(spec.bodyHtml, /class="lr-legend"[\s\S]*done[\s\S]*written and waiting[\s\S]*not yet[\s\S]*needs a second look/);
assert.match(spec.bodyHtml, /Lesson 11: Waiting nobody[\s\S]*title="Written and waiting"[^>]*>✎</);
const text = visible(spec.bodyHtml);
assert.match(text, /Read by you/);
assert.match(text, /you read an older version/);
assert.match(text, /Waiting · 27 December · nobody/);
assert.match(text, /Waiting · 27 December · Codex/);
assert.doesNotMatch(text, /Read by the owner|gpt-6\.2-sol|2026-12-27|UTC/);

// Course with >= 150 lessons shows parts first.
const bigPages = Array.from({length: 180}, (_, i) => page(`person-${i + 1}`, {kind: 'life', kind_title: 'Lives', url: `/bio/person-${i + 1}/`}));
const partsSpec = courseDetailSpec(['life'], {...state, pages: {availability: 'ok', stale: false, kinds: [kindMeta('life', 'Lives', true)], pages: bigPages}}, NOW);
assert.match(partsSpec.bodyHtml, /#list\/course\/life\/part\/1-50/);
""")


def test_lesson_detail_open_change_consistency_named_reading_folds_and_settled_steps(tmp_path: Path) -> None:
    """Defect class: waiting lesson contradicts itself, Roksolana says '15 of 16 done' beside 'settled', or folds repeat lines without reading names."""
    _run(tmp_path, r"""
useRepository('learn-ukrainian/learn-ukrainian.github.io');
// 1) Waiting lesson (Lesson 11): open PR exists while main only has plan -> must NOT contradict itself!
const lesson11 = {
  availability: 'ok', stale: false,
  page: page('lesson-11', {
    title: 'Coffee shop', places: site('not_public', false),
    versions: {selected: null, kept: []},
    steps: [step('plan', 'done'), step('write', 'next')],
    next_action: {step_id: 'write', in_progress: false, needs_decision: false},
  }),
  work: [{number: 14814, title: 'feat(a1): lesson 11, At the cafe', url: 'https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14814', changed_at: '2026-12-27T10:00:00Z', steps: [step('write', 'done'), step('sound', 'missing')]}],
  running: [], changes: [],
};
const waitState = {
  detailKey: 'a1/lesson-11', detail: lesson11,
  activity: {running: [], pulls: {'a1/lesson-11': [14814]}, github: {state: 'ok', read_at: '2026-12-30T14:19:00Z'}, activity: {state: 'ok', read_at: '2026-12-30T14:19:00Z'}},
  prs: {status: 'ok', repositories: [{key: 'public', status: 'ok', repository: 'learn-ukrainian/learn-ukrainian.github.io', pull_requests: [{number: 14814, title: 'feat(a1): lesson 11, At the cafe', url: 'https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14814', created_at: '2026-12-27T10:00:00Z'}]}]},
};
const waitSpec = lessonDetailSpec(['a1', 'lesson-11'], waitState, NOW);
const waitText = visible(waitSpec.bodyHtml);
assert.match(waitText, /Written, waits since 27 December\. Nobody has it\./);
assert.match(waitSpec.bodyHtml, /href="https:\/\/github\.com\/learn-ukrainian\/learn-ukrainian\.github\.io\/pull\/14814"[\s\S]*Lesson 11, At the cafe/);
assert.match(waitText, /What comes next Read, checked, put online\./);
assert.doesNotMatch(waitText, /Version not recorded|Not done yet\. Ready to start|Nobody has started this yet|feat\(a1\):/);

// 2) Settled public lesson (Roksolana): 1 step before_recording + 1 done, kept 'former' -> 'earlier', named point folds, no duplicate summary line.
const roksolana = {
  availability: 'ok', stale: false,
  page: page('roksolana', {
    kind: 'life', kind_title: 'Lives', title: 'Roksolana', url: '/bio/roksolana/',
    versions: {
      selected: {version: '1.0', date: '2026-12-28', change: 'First release'},
      kept: [{state: 'former', version: '0.9', date: '2026-12-26', change: 'Draft release'}],
    },
    steps: [
      step('sources', 'before_recording'),
      step('language_check', 'done', {
        when: '2026-12-27T12:00:00Z', who: ['gemini-4-neon-high'],
        points_summary: {total: 4, open: 0},
        points: [{said: 'Check stress', disposition: 'repaired'}],
      }),
      step('teacher_read', 'done', {
        when: '2026-12-28T09:00:00Z', who: ['gpt-6.2-sol'],
        points_summary: {total: 2, open: 1},
        points: [{said: 'Shorten lead', disposition: 'open'}],
      }),
    ],
    next_action: null,
  }),
  work: [], running: [], changes: [],
};
const rokSpec = lessonDetailSpec(['life', 'roksolana'], {detailKey: 'life/roksolana', detail: roksolana}, NOW);
assert.match(rokSpec.bodyHtml, /<summary>Steps and proofs<\/summary>/);
assert.doesNotMatch(rokSpec.bodyHtml, /<details[^>]*\bopen\b/);
assert.doesNotMatch(rokSpec.bodyHtml, /of 3 done/);
assert.match(rokSpec.bodyHtml, /<summary>Word check: 4 points, all settled<\/summary>/);
assert.match(rokSpec.bodyHtml, /<summary>Teacher reading: 2 points, 1 still open<\/summary>/);
// No duplicate summary line outside <details> repeating the points counts.
assert.doesNotMatch(visible(rokSpec.bodyHtml), /Word check: 4 points/);
assert.match(visible(rokSpec.bodyHtml), /earlier · v0\.9/);
assert.doesNotMatch(visible(rokSpec.bodyHtml), /\bformer\b/);
""")


def test_direct_detail_open_warming_503_shows_no_red_error_and_updates_clock_and_back_works(tmp_path: Path) -> None:
    """Defect class (Fix 2 & Fix 9 & AC-03): direct detail open shows red 'Live updates did not answer' during 503 warming, or top right shows 'Updated' without a time."""
    _run(tmp_path, r"""
const a1 = page('lesson-01', {title: 'Hello!'});
const pagesPayload = {availability: 'ok', stale: false, collected_at: '2026-12-30T14:19:00Z', kinds: [kindMeta('a1', 'A1 lessons', true)], pages: [a1]};
const liveOverview = {running: [], pulls: {}, github: {id: 'github', state: 'ok', read_at: '2026-12-30T14:19:00Z'}, activity: {id: 'tasks', state: 'ok', read_at: '2026-12-30T14:19:00Z'}};
const storedDetail = {availability: 'ok', stale: false, page: a1};
const liveDetail = {availability: 'ok', stale: false, page: a1, work: [], running: [], changes: [], live: {revision: 'r1', looked_at: '2026-12-30T14:19:30Z', sources: [{id: 'files', state: 'ok', read_at: '2026-12-30T14:19:30Z'}]}};
let liveCalls = 0;

Machinery.fetchJson = async url => {
  if (url === LIST_URL) return {data: pagesPayload, ageHeader: '5', boundHeader: '420', state: 'fresh', receivedAt: Date.now(), url};
  if (url === LIVE_URL) return {data: liveOverview, ageHeader: '2', boundHeader: '60', state: 'fresh', receivedAt: Date.now(), url};
  if (url.startsWith('/api/journal')) return {data: {availability: 'available', entries: []}, ageHeader: '5', boundHeader: '60', state: 'fresh', receivedAt: Date.now(), url};
  if (url === PRS_URL) return {data: {status: 'ok', repositories: []}, ageHeader: '5', boundHeader: '210', state: 'fresh', receivedAt: Date.now(), url};
  if (url === BRIEF_URL) return {data: {running: {items: []}}, ageHeader: '5', boundHeader: '60', state: 'fresh', receivedAt: Date.now(), url};
  if (url.startsWith('/api/state/page-live/v1/a1/lesson-01')) {
    liveCalls += 1;
    if (liveCalls === 1) throw new Error(`${url}: HTTP 503`); // warming on first direct open
    return {data: liveDetail, ageHeader: '0', boundHeader: '60', state: 'fresh', receivedAt: Date.now(), url};
  }
  if (url === '/api/state/page/v1/a1/lesson-01') return {data: storedDetail, ageHeader: '5', boundHeader: '420', state: 'fresh', receivedAt: Date.now(), url};
  throw new Error(`${url}: HTTP 404`);
};

// Direct open by address (#lesson/a1/lesson-01): 503 warming falls back to stored page with ZERO red warning!
const env = makeBootEnv({hash: '#lesson/a1/lesson-01'});
boot();
await env.settle();
assert.equal(env.el('pages-detail').hidden, false);
assert.match(env.el('pages-detail').innerHTML, /Lesson 1: Hello!/);
assert.doesNotMatch(env.el('pages-detail').innerHTML, /Live updates did not answer|class="warn"/);
// Top right says "Updated today, HH:MM" (never bare "Updated").
assert.match(env.el('last-refresh').textContent, /^Updated (today|yesterday), \d\d:\d\d$/);
// Fast wake scheduled for LIVE_WAKE_MS -> fetches 200 live detail cleanly.
assert.ok(env.timeouts.some(([, ms]) => ms === LIVE_WAKE_MS));
await env.timeouts.find(([, ms]) => ms === LIVE_WAKE_MS)[0]();
assert.equal(liveCalls, 2);
assert.doesNotMatch(env.el('pages-detail').innerHTML, /Live updates did not answer|class="warn"/);

// Back returns to overview; Overview -> Course -> Lesson -> Back -> Back restores scroll.
env.el('pages-detail').clickBack();
assert.equal(env.el('pages-overview').hidden, false);
env.clickLink('#list/course/a1', 310);
env.clickLink('#lesson/a1/lesson-01', 100);
await env.settle();
env.el('pages-detail').clickBack();
assert.equal(env.loc.hash, '#list/course/a1');
env.el('pages-detail').clickBack();
assert.equal(env.loc.hash, '');
assert.equal(env.getScroll(), 310);

// Incoming query links resolve to the right hash route.
assert.equal(resolveInitialHash('?page=bio/monomakh', ''), '#lesson/life/monomakh');
assert.equal(resolveInitialHash('?kind=a1', ''), '#list/course/a1');
assert.equal(resolveInitialHash('?kind=hist', ''), '#list/course/history');
assert.equal(resolveInitialHash('?view=steps', ''), '#list/steps');
assert.equal(resolveInitialHash('?view=plan', ''), '#list/plan');
""")


def test_unreadable_history_unreadable_journal_and_old_reading_update_without_reload(tmp_path: Path) -> None:
    """Defect class (AC-03): unreadable history/journal shows 0, or old readings print bare 'stale' and stall."""
    _run(tmp_path, r"""
const a1 = page('lesson-01', {title: 'Hello!'});
let pagesResp = new Error('/api/state/pages/v1: HTTP 503');
let journalResp = new Error('/api/journal: HTTP 503');
let ageHeader = '10', staleFlag = false;

Machinery.fetchJson = async url => {
  if (url === LIST_URL) {
    if (pagesResp instanceof Error) throw pagesResp;
    return {data: pagesResp, ageHeader, boundHeader: '420', state: staleFlag ? 'stale' : 'fresh', receivedAt: NOW, url};
  }
  if (url.startsWith('/api/journal')) {
    if (journalResp instanceof Error) throw journalResp;
    return {data: journalResp, ageHeader: '5', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
  }
  if (url === LIVE_URL) return {data: {running: [], pulls: {}, github: {state: 'ok', read_at: '2026-12-30T14:19:00Z'}, activity: {state: 'ok', read_at: '2026-12-30T14:19:00Z'}}, ageHeader: '2', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
  return {data: {status: 'ok', repositories: [], running: {items: []}}, ageHeader: '5', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
};

const env = makeBootEnv();
boot();
await env.settle();
assert.match(visible(env.el('pages-new-content').innerHTML), /journal could not be read/i);
assert.match(visible(env.el('pages-how-far-content').innerHTML), /records are being collected/i);
assert.doesNotMatch(visible(env.el('pages-how-far-content').innerHTML), /\b0 online\b/);

pagesResp = {availability: 'ok', stale: true, collected_at: '2026-12-29T09:52:00Z', kinds: [kindMeta('a1', 'A1 lessons', true)], pages: [a1]};
staleFlag = true; ageHeader = '500';
const refreshTick = env.timers.find(([, ms]) => ms === Machinery.REFRESH_MS)[0];
await refreshTick();
const noticeText = visible(env.el('pages-notice').innerHTML);
assert.match(noticeText, /Counted .*New numbers come in about half a minute\./);
assert.doesNotMatch(noticeText, /\bstale\b/i);

pagesResp = {...pagesResp, stale: false, collected_at: '2026-12-30T14:19:00Z'};
staleFlag = false; ageHeader = '5';
journalResp = {availability: 'available', entries: [{id: 9, type: 'landed', occurred_at: '2026-12-30T14:18:00Z', project: 'public', headline: 'Cover picture for A1', body: '', links: [{label: 'Cover', url: 'https://learn-ukrainian.github.io/cover.webp'}]}]};
await refreshTick();
assert.equal(visible(env.el('pages-notice').innerHTML), '');
assert.match(visible(env.el('pages-new-content').innerHTML), /Picture Cover picture for A1/);
""")


def test_no_forbidden_words_unsafe_urls_or_brown_planned_bar(tmp_path: Path) -> None:
    """Defect class: forbidden jargon, UTC, ISO dates, javascript: URLs, or brown 'Planned' bar leak into pages.html."""
    html_src = (_DASHBOARDS / "pages.html").read_text(encoding="utf-8")
    assert ".lr-bar .is-planned { background: var(--warn)" not in html_src
    assert ".lr-bar .is-needs-work { background: var(--warn); }" in html_src
    _run(tmp_path, r"""
useRepository('learn-ukrainian/learn-ukrainian.github.io');
const badPage = page('lesson-01', {
  title: 'Hello <script>x</script>', url: 'javascript:alert(1)',
  places: {plan: {state: 'planned'}, repository: {state: 'merged_published'}, public_site: {state: 'public', public: true, url: 'javascript:alert(2)'}},
  versions: {selected: {version: '1.0', date: '2026-12-30', change: '[hold] feat(a1): fix intro (#9999)'}},
});
const goodPage = page('lesson-02', {
  title: 'Second', versions: {selected: {version: '1.1', date: '2026-12-30', change: 'fix(a1): clearer dialogue (#1234)'}},
});
const state = {
  pages: {availability: 'ok', stale: false, kinds: [kindMeta('a1', 'A1 lessons', true)], pages: [badPage, goodPage]},
  activity: {running: [], pulls: {}, github: {state: 'ok', read_at: '2026-12-30T14:19:00Z'}, activity: {state: 'ok', read_at: '2026-12-30T14:19:00Z'}},
  journal: {availability: 'available', entries: [
    {id: 1, type: 'landed', occurred_at: '2026-12-30T13:10:00Z', project: 'public', headline: 'docs(a1): unsafe link', body: '', links: [{label: 'Bad', url: 'javascript:evil()'}]},
  ]},
  pagesStale: false,
};
const combinedHtml = renderNewColumn(state, NOW) + renderHowFarColumn(state) + courseDetailSpec(['a1'], state, NOW).bodyHtml;
assert.doesNotMatch(combinedHtml, /<script>|javascript:/i);
const plain = visible(combinedHtml);
assert.doesNotMatch(plain, /\b(task|dispatch|lane|seat|pool|epic|stale|degraded|bound|UTC)\b|\b2026-\d\d-\d\d\b|#\d{3,}/);
assert.doesNotMatch(plain, /\b(?:feat|fix|docs|chore|refactor)\([^)]*\):/i);
""")


def test_lesson_live_polling_and_request_preview_format(tmp_path: Path) -> None:
    """Defect class: live polling omits ?known=, polls while hidden, or preview leaks raw pool ids or 0%."""
    _run(tmp_path, r"""
const a1 = page('lesson-01', {title: 'Hello!', workflow_sha256: 'a'.repeat(64)});
const told = {steps: ['write', 'sound'], stops_at: 'publish', reason: 'Waiting for owner', seconds: 900, weekly_points: {'claude:b': 2.5, 'codex:sub': 0}};
const line = toldText(a1, told);
assert.match(line, /Text and page → Sound[\s\S]*15 min[\s\S]*Claude b[\s\S]*no measurable part of Codex a/);
assert.doesNotMatch(line, /0%|claude:b|codex:sub/);

const asked = [];
let liveAnswer = {availability: 'ok', stale: false, page: a1, work: [], running: [], changes: [], live: {revision: 'rev1', looked_at: '2026-12-30T14:19:00Z', sources: [{id: 'files', state: 'ok', read_at: '2026-12-30T14:19:00Z'}]}};
Machinery.fetchJson = async url => {
  asked.push(url);
  if (url.startsWith('/api/state/page-live/v1/a1/lesson-01')) return {data: liveAnswer, ageHeader: '0', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
  if (url.startsWith('/api/state/page-requests/')) return {data: {orders: []}, ageHeader: '0', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
  if (url === LIST_URL) return {data: {availability: 'ok', stale: false, kinds: [kindMeta('a1', 'A1 lessons', true)], pages: [a1]}, ageHeader: '1', boundHeader: '420', state: 'fresh', receivedAt: NOW, url};
  return {data: {availability: 'available', entries: [], status: 'ok', repositories: [], running: [], pulls: {}, github: {state: 'ok', read_at: '2026-12-30T14:19:00Z'}}, ageHeader: '1', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
};
const env = makeBootEnv({hash: '#lesson/a1/lesson-01'});
boot();
await env.settle();
liveAnswer = {unchanged: true, live: {revision: 'rev1', looked_at: '2026-12-30T14:19:05Z', sources: [{id: 'files', state: 'ok', read_at: '2026-12-30T14:19:05Z'}]}};
const livePoll = env.timers.find(([, ms]) => ms === LIVE_EVERY_MS)[0];
await livePoll();
assert.ok(asked.some(u => u.endsWith('/api/state/page-live/v1/a1/lesson-01?known=rev1')));
env.doc.visibilityState = 'hidden';
const before = asked.length;
await livePoll();
assert.equal(asked.length, before);
""")


def test_served_page_title_repository_and_smaller_line_count() -> None:
    """Defect class (AC-04): placeholder leaks, title regresses, or pages.html exceeds the prior 1666-line length."""
    served = TestClient(app).get("/pages").text
    assert "<title>Lessons and results — Machinery</title>" in served
    assert "<h1>Lessons and results</h1>" in served
    assert f'data-repository="{resolve_active_fleet_repo("public").active_github}"' in served
    line_count = len((_DASHBOARDS / "pages.html").read_text(encoding="utf-8").splitlines())
    assert line_count < 1666, f"Expected fewer lines than 1666, got {line_count}"

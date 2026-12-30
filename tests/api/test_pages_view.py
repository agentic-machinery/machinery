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
  const makeEl = id => {
    const el = {
      id, innerHTML: '', textContent: '', className: '', hidden: false,
      dataset: id === 'pages-overview' ? {repository: 'learn-ukrainian/learn-ukrainian.github.io'} : {},
      listeners: new Map(),
      addEventListener(k, fn) { if (!this.listeners.has(k)) this.listeners.set(k, []); this.listeners.get(k).push(fn); },
      removeEventListener(k, fn) { const l = this.listeners.get(k); if (l) this.listeners.set(k, l.filter(x => x !== fn)); },
      querySelector(sel) {
        if (sel === '.detail-title') return {focus() { doc.activeElement = this; }};
        if (sel === 'details.detail-tech') return null;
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
    };
    return el;
  };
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


def test_overview_new_column_merges_public_versions_and_landed_media_journal_newest_first_with_all_n(tmp_path: Path) -> None:
    """Defect class: public versions do not open the public page, media journal entries are unnamed, or overview overflows past 8 lines."""
    _run(tmp_path, r"""
useRepository('learn-ukrainian/learn-ukrainian.github.io');
const pages = Array.from({length: 7}, (_, i) => page(`lesson-0${i + 1}`, {
  title: `Lesson title ${i + 1}`,
  versions: {selected: {version: `1.${i}`, date: `2026-12-2${i + 1}`, change: `feat(a1): new dialogues (#${100 + i})`}, kept: []},
}));
const journal = {
  availability: 'available',
  entries: [
    {id: 1, type: 'landed', occurred_at: '2026-12-30T10:00:00Z', project: 'films', headline: 'feat(video): Saint Sophia film', body: '', links: [{label: 'Watch film', url: 'https://learn-ukrainian.github.io/films/sophia.mp4'}]},
    {id: 2, type: 'landed', occurred_at: '2026-12-30T09:00:00Z', project: 'public', headline: 'Recorded voices for lesson 5', body: '', links: [{label: 'Listen', url: 'https://learn-ukrainian.github.io/audio/l05.mp3'}]},
    {id: 3, type: 'landed', occurred_at: '2026-12-29T18:00:00Z', project: 'public', headline: 'New portrait illustration of Lesia', body: '', links: [{label: 'Portrait', url: 'https://learn-ukrainian.github.io/img/lesia.webp'}]},
    {id: 4, type: 'landed', occurred_at: '2026-12-30T11:00:00Z', project: 'public', headline: 'Landed without a link', body: '', links: []},
    {id: 5, type: 'note', occurred_at: '2026-12-30T12:00:00Z', project: 'public', headline: 'Not a landed entry', body: '', links: [{label: 'Link', url: 'https://example.org/x'}]},
    // Duplicate of public lesson-07 URL (non-media) must not appear twice.
    {id: 6, type: 'landed', occurred_at: '2026-12-27T12:00:00Z', project: 'public', headline: 'Lesson 7 landed', body: '', links: [{label: 'Open', url: 'https://learn-ukrainian.github.io/a1/lesson-07/'}]},
  ],
};
const state = {pages: {availability: 'ok', pages, kinds: []}, journal};
const items = collectNewItems(state, NOW);
assert.equal(items.length, 10); // 7 public lessons + 3 media landed entries
assert.equal(items[0].tag, 'Film');
assert.equal(items[1].tag, 'Sound');
assert.equal(items[2].tag, 'Picture');
assert.equal(items[0].href, 'https://learn-ukrainian.github.io/films/sophia.mp4');
assert.equal(items[3].href, 'https://learn-ukrainian.github.io/a1/lesson-07/');

const html = renderNewColumn(state, NOW);
assert.equal((html.match(/<li /g) || []).length, 8);
assert.match(html, /href="#list\/new"[\s\S]*All 10/);
assert.doesNotMatch(visible(html), /feat\(a1\):|feat\(video\):|#10\d|2026-12-|UTC|Landed without a link|Not a landed entry/);
assert.match(visible(html), /Film Saint Sophia film[\s\S]*Sound Recorded voices for lesson 5[\s\S]*Picture New portrait illustration of Lesia/);
""")


def test_how_far_counts_match_ac01_and_handle_no_plan_list_and_unknown_sources(tmp_path: Path) -> None:
    """Defect class (AC-01/AC-03): counts disagree with /api/state/pages/v1 or open PRs, a course without a plan list shows 0, or unreadable GitHub/KubeDojo shows 0."""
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
  'a1/lesson-01': [15175], // already online -> must NOT be double-counted in written and waiting!
  ...Object.fromEntries(Array.from({length: 19}, (_, i) => [`a1/lesson-${i + 11}`, [14800 + i]])),
  'bio/borys-hrinchenko': [14628], // PR-only life not on main yet -> MUST count as 1 written and waiting!
};
const kd = {
  sources: {navigation: 'ok', deployment: 'ok', reviews: 'ok', coverage: 'ok', sweep: 'ok'},
  totals: {lessons: 100, public: 100, checked: 40, segments: {ready: 10, needs_work: 28, dangerous_open: 2, not_checked: 60}},
  tracks: [{id: 'linux', title: 'Linux', lessons: 100, public: 100, checked: 40, dangerous_open: 2, segments: {ready: 10, needs_work: 28, dangerous_open: 2, not_checked: 60}, lesson_slugs: []}],
};
const data = {
  availability: 'ok', stale: false,
  kinds: [
    kindMeta('a1', 'A1 lessons', true),
    kindMeta('history', 'History lessons', false),
    kindMeta('life', 'Lives', false),
  ],
  pages: [...a1Online, ...a1Waiting, ...a1Planned, ...a1NameOnly, ...histPages, ...lifePages],
  kubedojo: kd,
};
const activity = {running: [], pulls, github: {id: 'github', state: 'ok', read_at: '2026-12-30T14:19:00Z'}, activity: {id: 'tasks', state: 'ok', read_at: '2026-12-30T14:19:00Z'}};
const state = {pages: data, activity, pagesStale: false};

const {courses} = buildCourses(state);
const a1 = courses.find(c => c.kind === 'a1');
assert.deepEqual([a1.online, a1.waiting, a1.planned, a1.onlyName, a1.ownerRead], [10, 19, 7, 78, 1]);
const hist = courses.find(c => c.kind === 'history');
assert.equal(hist.hasPlanList, false);
assert.equal(hist.onlyName, null);
const life = courses.find(c => c.kind === 'life');
assert.equal(life.online, 1);
assert.equal(life.waiting, 1); // includes PR-only bio/borys-hrinchenko

const html = visible(renderHowFarColumn(state));
assert.match(html, /A1 lessons\s*›\s*10 online 19 written and waiting 7 planned 78 only a name 1 read by the owner/);
assert.match(html, /History lessons\s*›\s*1 online 0 written and waiting 1 planned no plan list/);
assert.doesNotMatch(html, /History lessons[^K]*only a name/);
assert.match(html, /Lives\s*›\s*1 online 1 written and waiting 0 planned no plan list/);
assert.match(html, /KubeDojo\s*›\s*100 online 40 checked 30 needs work 60 not checked 2 dangerous open/);

// Unreadable GitHub -> waiting is not known, NEVER 0.
const noGh = visible(renderHowFarColumn({pages: data, activity: {running: [], pulls: {}, github: {state: 'unreachable', read_at: null}}, pagesStale: false}));
assert.match(noGh, /Open changes on GitHub could not be read/);
assert.match(noGh, /A1 lessons\s*›\s*10 online written and waiting not known/);
assert.doesNotMatch(noGh, /A1 lessons\s*›\s*10 online 0 written and waiting/);

// Unreadable KubeDojo deployment & reviews -> says not known, NEVER 0.
const noKdSrc = visible(renderHowFarColumn({
  pages: {...data, kubedojo: {...kd, sources: {deployment: 'unknown', reviews: 'missing', sweep: 'missing'}, totals: {lessons: 100, public: null, checked: null, segments: {ready: 0, needs_work: 0, dangerous_open: 0, not_checked: 100}}}},
  activity, pagesStale: false,
}));
assert.match(noKdSrc, /KubeDojo\s*›\s*online not known checked not known needs work not known not checked not known/);
""")


def test_course_view_shows_ordered_columns_waiting_day_owner_or_nobody_and_parts_for_large_courses(tmp_path: Path) -> None:
    """Defect class (AC-02/AC-03): course view loses lesson order, drops waiting day or who/nobody, overflows 2 screens, or flattens a 200-lesson course."""
    _run(tmp_path, r"""
useRepository('learn-ukrainian/learn-ukrainian.github.io');
const a1Pages = [
  page('lesson-10', {title: 'Ten', places: site('public', true), versions: {selected: {version: '1.2', date: '2026-12-29', change: 'Updated'}}}),
  page('lesson-01', {title: 'Hello!', places: site('public', true), steps: [step('plan', 'done'), step('write', 'done'), step('sound', 'done'), step('teacher_read', 'done'), step('owner_read', 'done')]}),
  page('lesson-11', {title: 'Waiting nobody', places: site('not_public', false), steps: [step('plan', 'done'), step('write', 'missing'), step('sound', 'not yet'), step('owner_read', 'not yet')]}),
  page('lesson-12', {title: 'Waiting Codex', places: site('not_public', false), steps: [step('plan', 'done'), step('write', 'missing'), step('sound', 'not yet'), step('owner_read', 'not yet')]}),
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
assert.equal(spec.title, 'A1 lessons');
// Capped at 20 rows + "All 29" link (AC-02).
assert.equal((spec.bodyHtml.match(/<tr><td>/g) || []).length, 20);
assert.match(spec.bodyHtml, /href="#list\/course\/a1\/all"[\s\S]*All 29/);
// Order: Lesson 1 before Lesson 10 before Lesson 11 before Lesson 12.
const text = visible(spec.bodyHtml);
assert.ok(text.indexOf('Lesson 1: Hello!') < text.indexOf('Lesson 10: Ten'));
assert.ok(text.indexOf('Lesson 10: Ten') < text.indexOf('Lesson 11: Waiting nobody'));
assert.ok(text.indexOf('Lesson 11: Waiting nobody') < text.indexOf('Lesson 12: Waiting Codex'));
assert.match(text, /Online v1\.2/);
assert.match(text, /Waiting · 27 December · nobody/);
assert.match(text, /Waiting · 27 December · Codex/);
assert.doesNotMatch(text, /gpt-6\.2-sol|lead1-write12|2026-12-27|UTC/);

// Course with >= 150 lessons shows parts first.
const bigPages = Array.from({length: 180}, (_, i) => page(`person-${i + 1}`, {kind: 'life', kind_title: 'Lives', url: `/bio/person-${i + 1}/`}));
const bigState = {...state, pages: {availability: 'ok', stale: false, kinds: [kindMeta('life', 'Lives', true)], pages: bigPages}};
const partsSpec = courseDetailSpec(['life'], bigState, NOW);
assert.match(partsSpec.bodyHtml, /#list\/course\/life\/part\/1-50/);
assert.match(partsSpec.bodyHtml, /#list\/course\/life\/part\/151-180/);
const partView = courseDetailSpec(['life', 'part', '1-50'], bigState, NOW);
assert.equal(partView.title, 'Lives · 1–50');
assert.equal((partView.bodyHtml.match(/<tr><td>/g) || []).length, 20);
assert.match(partView.bodyHtml, /All 50/);
""")


def test_lesson_detail_puts_public_link_first_shows_versions_people_findings_and_keeps_proofs_closed(tmp_path: Path) -> None:
    """Defect class (AC-03): lesson detail buries the public link, omits authors/findings/next, or opens proofs/steps by default."""
    _run(tmp_path, r"""
useRepository('learn-ukrainian/learn-ukrainian.github.io');
const detail = {
  availability: 'ok', stale: false,
  page: page('lesson-05', {
    title: 'Thank you!',
    versions: {
      selected: {version: '1.2', date: '2026-12-29', change: 'feat(a1): two whole conversations'},
      kept: [{state: 'former', version: '1.1', date: '2026-12-26', change: 'Initial dialogues'}],
    },
    steps: [
      step('write', 'done', {when: '2026-12-28T10:00:00Z', who: ['gemini-4-neon-high'], proof: {path: 'site/src/data/a1/lessons/lesson-05/lesson.ts', commit: 'a'.repeat(40)}}),
      step('edit', 'done', {when: '2026-12-28T14:00:00Z', who: ['claude-opus-5-6']}),
      step('teacher_read', 'done', {
        when: '2026-12-29T09:00:00Z', who: ['gpt-6.2-sol'],
        points_summary: {total: 2, open: 1},
        points: [{said: 'Shorten intro sentence', disposition: 'open'}, {said: 'Fix stress on дякую', disposition: 'repaired'}],
      }),
      step('owner_read', 'next', {needs: ['teacher_read']}),
    ],
    next_action: {step_id: 'owner_read', needs_decision: true, decision_reason: 'owner_approval', in_progress: false},
    sources: [{path: 'plans/a1-course/lessons/lesson-05/plan.md', exists: true}],
  }),
  work: [{number: 14960, title: 'feat(a1): edition 1.3 voice fix', url: 'https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14960', changed_at: '2026-12-30T11:00:00Z', steps: [step('write', 'done'), step('sound', 'missing')]}],
  running: [{what: 'task', step: 'sound', who: 'claude-opus-5-6', mode: 'workspace-write', state: 'running', since: '2026-12-30T13:30:00Z', pr: 14960}],
  changes: [{what: 'review', at: '2026-12-30T12:00:00Z', who: 'gpt-6.2-sol', state: 'APPROVED', pr: 14960}],
};
const state = {detailKey: 'a1/lesson-05', detail};
const spec = lessonDetailSpec(['a1', 'lesson-05'], state, NOW);
assert.equal(spec.title, 'Lesson 5: Thank you!');
const html = spec.bodyHtml;
// Public link comes FIRST before Versions and Who worked on it.
const linkIdx = html.indexOf('https://learn-ukrainian.github.io/a1/lesson-05/');
const verIdx = html.indexOf('<h3>Versions</h3>');
const peopleIdx = html.indexOf('<h3>Who worked on it and what they found</h3>');
const nextIdx = html.indexOf('<h3>What comes next</h3>');
assert.ok(linkIdx > -1 && linkIdx < verIdx && verIdx < peopleIdx && peopleIdx < nextIdx);

// Visible text (outside closed <details>) shows versions, exact readable models, findings summary, and what comes next.
const shown = visible(html);
assert.match(shown, /Version 1\.2[\s\S]*Two whole conversations/);
assert.match(shown, /New version waiting:[\s\S]*Edition 1\.3 voice fix/);
assert.match(shown, /Wrote Gemini 4 Neon/);
assert.match(shown, /Edited Claude Opus 5\.6/);
assert.match(shown, /Read and checked GPT 6\.2 Sol/);
assert.match(shown, /Teacher reading: 2 points, 1 still open/);
assert.match(shown, /What comes next[\s\S]*Sound: Claude Opus 5\.6 works on it/);
assert.doesNotMatch(shown, /UTC|2026-12-|feat\(a1\):|claude-opus-5-6|gpt-6\.2-sol/);

// Proofs/steps, revisions/changes, places, and files are CLOSED <details>.
for (const key of ['steps', 'changes', 'places', 'behind']) {
  assert.match(html, new RegExp(`<details class="lr-fold" data-detail-key="${key}">`), key);
  assert.doesNotMatch(html, new RegExp(`<details[^>]*data-detail-key="${key}"[^>]*\\bopen\\b`), key);
}
""")


def test_detail_router_way_back_reload_on_detail_and_incoming_links(tmp_path: Path) -> None:
    """Defect class (AC-03): back button fails to return/restore scroll, reload on a detail breaks, or ?page=/?kind= links stop working."""
    _run(tmp_path, r"""
const a1 = page('lesson-01', {title: 'Hello!'});
const pagesPayload = {availability: 'ok', stale: false, collected_at: '2026-12-30T14:19:00Z', kinds: [kindMeta('a1', 'A1 lessons', true)], pages: [a1]};
const livePayload = {running: [], pulls: {}, github: {id: 'github', state: 'ok', read_at: '2026-12-30T14:19:00Z'}, activity: {id: 'tasks', state: 'ok', read_at: '2026-12-30T14:19:00Z'}};
const detailPayload = {availability: 'ok', stale: false, page: a1, work: [], running: [], changes: [], live: {revision: 'r1', looked_at: '2026-12-30T14:19:00Z', sources: [{id: 'files', state: 'ok', read_at: '2026-12-30T14:19:00Z'}]}};

Machinery.fetchJson = async url => {
  if (url === LIST_URL) return {data: pagesPayload, ageHeader: '5', boundHeader: '420', state: 'fresh', receivedAt: NOW, url};
  if (url === LIVE_URL) return {data: livePayload, ageHeader: '2', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
  if (url.startsWith('/api/journal')) return {data: {availability: 'available', entries: []}, ageHeader: '5', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
  if (url === PRS_URL) return {data: {status: 'ok', repositories: []}, ageHeader: '5', boundHeader: '210', state: 'fresh', receivedAt: NOW, url};
  if (url === BRIEF_URL) return {data: {running: {items: []}}, ageHeader: '5', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
  if (url.includes('/a1/lesson-01')) return {data: detailPayload, ageHeader: '2', boundHeader: '60', state: 'fresh', receivedAt: NOW, url};
  throw new Error(`${url}: HTTP 404`);
};

// 1) Overview -> Course -> Lesson -> Back (to Course) -> Back (to Overview, restoring scroll).
const env = makeBootEnv({scrollY: 310});
boot();
await env.settle();
assert.equal(env.el('pages-overview').hidden, false);
assert.equal(env.el('pages-detail').hidden, true);

env.clickLink('#list/course/a1', 310);
assert.equal(env.el('pages-overview').hidden, true);
assert.equal(env.el('pages-detail').hidden, false);
assert.match(env.el('pages-detail').innerHTML, /A1 lessons/);

env.clickLink('#lesson/a1/lesson-01', 120);
await env.settle();
assert.match(env.el('pages-detail').innerHTML, /Lesson 1: Hello!/);

env.el('pages-detail').clickBack();
assert.equal(env.loc.hash, '#list/course/a1');
assert.match(env.el('pages-detail').innerHTML, /A1 lessons/);

env.el('pages-detail').clickBack();
assert.equal(env.loc.hash, '');
assert.equal(env.el('pages-overview').hidden, false);
assert.equal(env.el('pages-detail').hidden, true);
assert.equal(env.getScroll(), 310);

// 2) Reload directly on a detail hash (#lesson/a1/lesson-01) loads the lesson and Back goes to overview.
const envReload = makeBootEnv({hash: '#lesson/a1/lesson-01'});
boot();
await envReload.settle();
assert.equal(envReload.el('pages-overview').hidden, true);
assert.equal(envReload.el('pages-detail').hidden, false);
assert.match(envReload.el('pages-detail').innerHTML, /Lesson 1: Hello!/);
envReload.el('pages-detail').clickBack();
assert.equal(envReload.el('pages-overview').hidden, false);

// 3) Incoming query-string links lead to the right hash route.
assert.equal(resolveInitialHash('?page=bio/monomakh', ''), '#lesson/life/monomakh');
assert.equal(resolveInitialHash('?page=hist/kyiv', ''), '#lesson/history/kyiv');
assert.equal(resolveInitialHash('?kind=a1', ''), '#list/course/a1');
assert.equal(resolveInitialHash('?kind=hist', ''), '#list/course/history');
assert.equal(resolveInitialHash('?kind=kubedojo-en&track=k8s/cka', ''), '#list/course/kubedojo/part/k8s%2Fcka');
assert.equal(resolveInitialHash('?view=steps', ''), '#list/steps');
assert.equal(resolveInitialHash('?view=plan', ''), '#list/plan');
""")


def test_unreadable_history_unreadable_journal_and_old_reading_update_without_reload(tmp_path: Path) -> None:
    """Defect class (AC-03): unreadable history/journal fails silently or shows 0, or old readings print bare 'stale' and stall."""
    _run(tmp_path, r"""
const a1 = page('lesson-01', {title: 'Hello!'});
let pagesResp = new Error('/api/state/pages/v1: HTTP 503');
let journalResp = new Error('/api/journal: HTTP 503');
let ageHeader = '10';
let staleFlag = false;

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
// Unreadable history and unreadable journal both say so explicitly (never 0).
assert.match(visible(env.el('pages-new-content').innerHTML), /journal could not be read/i);
assert.match(visible(env.el('pages-how-far-content').innerHTML), /records are being collected/i);
assert.doesNotMatch(visible(env.el('pages-how-far-content').innerHTML), /\b0 online\b/);

// Stale reading shows "Counted ... New numbers come in about half a minute." and NEVER bare "stale".
pagesResp = {availability: 'ok', stale: true, collected_at: '2026-12-29T09:52:00Z', kinds: [kindMeta('a1', 'A1 lessons', true)], pages: [a1]};
staleFlag = true;
ageHeader = '500';
const refreshTick = env.timers.find(([, ms]) => ms === Machinery.REFRESH_MS)[0];
await refreshTick();
const noticeText = visible(env.el('pages-notice').innerHTML);
assert.match(noticeText, /Counted .*New numbers come in about half a minute\./);
assert.doesNotMatch(noticeText, /\bstale\b/i);
// Journal is still unreadable -> notice remains while lesson version appears.
assert.match(visible(env.el('pages-new-content').innerHTML), /journal could not be read[\s\S]*Lesson 1: Hello!/);

// Fresh answer arrives on next tick without reload -> old-reading notice clears and journal item appears.
pagesResp = {...pagesResp, stale: false, collected_at: '2026-12-30T14:19:00Z'};
staleFlag = false;
ageHeader = '5';
journalResp = {availability: 'available', entries: [{id: 9, type: 'landed', occurred_at: '2026-12-30T14:18:00Z', project: 'public', headline: 'Cover picture for A1', body: '', links: [{label: 'Cover', url: 'https://learn-ukrainian.github.io/cover.webp'}]}]};
await refreshTick();
assert.equal(visible(env.el('pages-notice').innerHTML), '');
assert.match(visible(env.el('pages-new-content').innerHTML), /Picture Cover picture for A1/);
assert.doesNotMatch(visible(env.el('pages-new-content').innerHTML), /journal could not be read/i);
""")


def test_no_forbidden_words_or_unsafe_urls_leak_into_visible_views(tmp_path: Path) -> None:
    """Defect class: forbidden internal jargon, UTC, ISO dates, or javascript: URLs appear on rendered views."""
    _run(tmp_path, r"""
useRepository('learn-ukrainian/learn-ukrainian.github.io');
const badPage = page('lesson-01', {
  title: 'Hello <script>x</script>',
  url: 'javascript:alert(1)',
  places: {plan: {state: 'planned'}, repository: {state: 'merged_published'}, public_site: {state: 'public', public: true, url: 'javascript:alert(2)'}},
  versions: {selected: {version: '1.0', date: '2026-12-30', change: '[hold] feat(a1): fix intro (#9999)'}},
});
const goodPage = page('lesson-02', {
  title: 'Second',
  versions: {selected: {version: '1.1', date: '2026-12-30', change: 'fix(a1): clearer dialogue (#1234)'}},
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
const forbidden = /\b(task|dispatch|lane|seat|pool|epic|stale|degraded|bound|UTC)\b|\b2026-\d\d-\d\d\b|#\d{3,}/;
const commitPrefix = /\b(?:feat|fix|docs|chore|refactor)\([^)]*\):/i;
assert.doesNotMatch(plain, forbidden, `Forbidden term found in: ${plain}`);
assert.doesNotMatch(plain, commitPrefix, `Commit prefix found in: ${plain}`);
""")


def test_lesson_live_polling_and_request_preview_format(tmp_path: Path) -> None:
    """Defect class: live polling omits ?known=, polls while hidden, or preview shows raw pool ids or 0% for unknown allowance."""
    _run(tmp_path, r"""
const a1 = page('lesson-01', {title: 'Hello!', workflow_sha256: 'a'.repeat(64)});
const told = {steps: ['write', 'sound'], stops_at: 'publish', reason: 'Waiting for owner', seconds: 900, weekly_points: {'claude:b': 2.5, 'codex:sub': 0}};
const line = toldText(a1, told);
assert.match(line, /Text and page → Sound/);
assert.match(line, /15 min/);
assert.match(line, /Claude b/);
assert.match(line, /no measurable part of Codex a/);
assert.doesNotMatch(line, /0%|claude:b|codex:sub/);
assert.match(toldText(a1, {...told, seconds: null, weekly_points: null}), /How long they take is unknown.*Weekly usage is unknown/);
assert.match(toldText(a1, null), /not known/i);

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

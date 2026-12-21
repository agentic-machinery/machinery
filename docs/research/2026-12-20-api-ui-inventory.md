# Inventory of the Learn Ukrainian and KubeDojo API UIs, 2026-12-20

For [#3081](https://github.com/agentic-machinery/machinery/issues/3081), AC-01. **Status:** research. The dispositions
are proposals; nothing was changed in either product.

## 1. Result

- **Learn Ukrainian:** 3 pages, 2 page assets, 78 HTTP operations (74 GET, 4 POST) and 1 WebSocket.
- **KubeDojo:** 8 page families, 1 alias, 3 redirects, 1 static-file route, 31 GET API routes, `/healthz` and 2 POST
  routes.
- **Recommendation:** build two things in the Monitor and drop the rest.
  1. A **curriculum section in the project detail on `/projects`**, one for both products: pages or modules by track,
     what is published or accepted, and a drill-down to one page. It replaces `/`, `/curriculum-dashboard.html`,
     KubeDojo `/`, `/quality`, `/quality/{module}` and `/uk`. [#2949](https://github.com/agentic-machinery/machinery/issues/2949)
     is its first slice.
  2. **One document list** for all projects, also in the project detail. It replaces both `/artifacts` browsers.
- **Do not copy KubeDojo `/quality` as it is.** It works, but it has nine defects (section 5). The worst: the first
  load takes 25 to 31 seconds, and the page keeps saying "Connected" after its API has stopped.
- **Do not copy the Learn Ukrainian totals as they are.** They leave out the current A1 track, which has all 55 planned
  modules published (section 3).
- **Most other routes have nothing left to show.** They read build-pipeline files that are no longer in the repository.

## 2. How this was checked

| Item | Value |
| --- | --- |
| Learn Ukrainian | `c24e2393789722a2c173535c1c7121a34b74fc67`, served by the real Monitor app from `lu-machinery` 0.1.141 |
| KubeDojo | `b282968c43fd23ea4107d7e089d320f31154fa5d`, served by its own `scripts/local_api.py` |
| When | 2026-12-20, 19:12 to 19:20 UTC |
| Method | Fresh clones, real HTTP requests, one at a time. Pages were also rendered in Chrome at 390 and 1366 pixels |

**Live check.** `claude-cto` ran the same GET requests against the two running services on 2026-12-20, 19:27 to 19:31 UTC.
Status codes and totals agreed with the clones, except where a row says "Live". The live run did not render pages, and it
returned counts and times, not whole responses. The KubeDojo coverage report was already cached, so a live first load was
not measured.

Not requested, because each one changes state or is a stream: the 4 Learn Ukrainian POST operations, the 2
KubeDojo POST routes, `GET /api/atlas-jobs/{job_id}` (it updates the job registry) and `/ws/batch`. Their rows come from the code.

**Reading the tables.** "Result" is the HTTP status, the same in the clone and live unless the row says otherwise. "Data" says whether the content is right:

- **current**: computed from files in Git, and correct for the commit above;
- **wrong** or **partial**: answers, but the content misleads;
- **empty**: the source is not in Git, and the live service has no data in it either;
- **dead**: the producer or the source format no longer exists in the repository.

## 3. Learn Ukrainian

The Monitor serves these pages and routes itself, from the product's `scripts/project_api/`. When the product stops
declaring a home page, the machinery home takes over `/`.

### Pages

| Path | Shows | Data source | Result and data | Proposal |
| --- | --- | --- | --- | --- |
| `/` (`/index.html`) | Totals: tracks, modules, published, plans reviewed, research documents | `/api/dashboard/overview` | 200, **wrong**: 20 tracks, 1,979 modules, 351 published. The current A1 track is missing | Move: `/projects`, curriculum section |
| `/curriculum-dashboard.html` | The same totals by track, then each module's plan and content | `/api/dashboard/overview`, `/track/{track_id}`, `/module/{track_id}/{slug}` | 200, **partial**: same A1 gap; the audit, review and build fields are empty | Move: `/projects`, curriculum section. Leave out the empty fields |
| `/artifacts/` (`/artifacts.html`) | Reports, handoffs and decisions, with filters: 1,465 in Git, 1,757 live | `/api/artifacts/html` | 200, current | Move: the shared document list. Duplicates KubeDojo `/artifacts` |
| `/artifacts/{root}/{path}`, alias `/files/{root}/{path}` | One document, opened from a card in that list | The file, through the Monitor's own `lu_machinery/api/docs_router.py` | 200, current: 40 of 40 sampled documents opened in the clone. Not requested live | Keep: it is already Monitor code. The shared list keeps these links, and the KubeDojo documents need the same route |
| `/monitor.css`, `/product-nav.js` | Page assets | Static files | 200 | Drop with the pages |

No page overflowed sideways or raised a script error at either width.

**The A1 gap has two causes.** The summary looks only for `a1/{slug}.mdx`, while the current lessons are
`a1/{slug}/index.mdx`, so `/api/dashboard/overview` reports 0 of 55 published. All 55 planned A1 modules have such a
page. `state_build.py` knows both layouts; `state_coverage.py` does not. The home page then hides the track, because it
filters out tracks whose `module_source` is `plans-fallback`, and A1 is the only one.

### API routes

| Route | Shows | Data source | Read by | Result and data | Proposal |
| --- | --- | --- | --- | --- | --- |
| `/api/dashboard/overview` | Totals by track | Curriculum manifest, learner pages, research files | Both pages | 200, **wrong** for A1 | Move: `/projects` |
| `/api/dashboard/track/{track_id}`, `/api/dashboard/track/{track_id}/summary` | Modules of one track | Same | Curriculum page | 200, partial | Move: `/projects` |
| `/api/dashboard/module/{track_id}/{slug}` | Plan, content and gates of one module | Plans, learner files, status files | Curriculum page | 200, partial: `status` is null | Move: `/projects`, plan and content only |
| `/api/dashboard/pipeline` | Build queues | Orchestration files | `lu_machinery/ops/verify_run.py` | 200, dead: no active build, 50 queued modules listed | Drop, after `verify_run.py` uses another route |
| `/api/dashboard/activity-config` | Activity types and limits | Constants in code | None found | 200, current | Drop: the code is the reference |
| `/api/dashboard/comms`, `/api/dashboard/comms/messages`, `/api/dashboard/comms/conversation/{task_id}`, `/api/dashboard/comms/message/{message_id}` | Nothing: retirement stubs | None | A quick reference | 200 with empty lists; 404 for the message | Drop. Duplicates Monitor `/comms` |
| `/api/state/summary` | Totals by track and build stage | As overview, plus status and review files | `session_start.sh`, `session_end.sh`, `monitor_client.py`, Fleet Comms CLI, the product's `services.sh` | 200, **wrong** for A1; stage counts are 0 | Drop, after those callers move |
| `/api/state/preparation/{track}/{slug}` | Whether one module is ready to prepare | Manifest, learner files, readiness rules | Agents | 200, current | **Owner decision:** an agent contract, not a UI feature. Keep it until it has a new home |
| `/api/state/research/{track_id}` | Research quality by module | Research files | None found | 200, current | Drop; the count by track moves with the overview |
| `/api/state/module/{track_id}/{num}`, `/api/state/module/{track_id}/slug/{slug}` | One module's state | Orchestration, audit and review files | The learner site's `LiveStatus.tsx`, `workflow.md` | 200, partial | Drop, after `LiveStatus.tsx` and the rule change |
| `/api/state/module-range/{track_id}`, `/api/state/range/{track_id}` | State of a range of modules | Committed files, orchestration files | `workflow.md` (`range`) | 200, partial | Drop, after the rule changes |
| `/api/state/pipeline/{track_id}`, `/api/state/build-status/{track_id}`, `/api/state/track-health/{track_id}` | Build stages of a track | Orchestration and status files | Agent quick references | 200, dead: every stage is 0 | Drop |
| `/api/state/build-stats`, `/api/state/build-stats/{track_id}` | Build attempts of the V6 builder | `build-stats.jsonl` | None found | 200, dead: no entries | Drop |
| `/api/state/scores/{track}`, `/api/state/scores/{track}/{slug}`, `/api/state/llm-qg/{track_id}` | Model-graded quality scores | `llm_qg.json` | None found | 200, dead: `not_run` | Drop |
| `/api/state/review-coverage`, `/api/state/final-reviews/{track_id}` | Review coverage by track | Review files | Agent quick reference | 200, dead: no review file | Drop |
| `/api/state/reviewer-ghosts/{track}` | Reviewer fixes that cite missing text | Ghost-review files | None found | 200, dead: no file | Drop |
| `/api/state/governance` | Decision records and their hygiene | `docs/decisions/` | `/api/orient` | 200, current | Drop the route; the orient section can stay |
| `/api/decisions`, `/api/decisions/stale`, `/api/decisions/budget`, `/api/decisions/scope/{scope}`, `/api/decisions/{dec_id}` | 22 decision records, 2 of them stale | `docs/decisions/` | None found | 200, current | Drop: the records are in Git and in the document list. Overlaps Monitor `/journal` |
| `/api/agent/module/{level}/{slug}`, `/api/agent/orchestration/{level}/{slug}`, `/api/agent/prompt-summary/{level}/{slug}` | Module snapshots for agents | Module and orchestration files | None found | 200, 404, 404: dead | Drop |
| `/api/agent/runtime`, `/api/agent/worktree` | Running processes, worktree changes | Process list, Git | None found | 200, current | Drop. Duplicates Monitor `/fleet` and `/api/worktrees` |
| `/api/artifacts/html` | The document list | Documentation tree | Artifacts page | 200, current | Move: the shared document list |
| `/api/artifacts/{track}/{slug}`, `/api/artifacts/{track}/{slug}/files`, `/api/artifacts/{track}/{slug}/review-snapshot`, `/api/artifacts/{track}/{slug}/drift` | Files and drift of one module | Plans, generated files, reviews | `workflow.md` | 404 "unknown module" for an A1 module; the others 200 | Drop, after the rule changes |
| `/api/artifacts/{track}/{slug}/force-preview` | What a forced rebuild would delete | Mirrors `scripts/build/v6_build.py` | `workflow.md` | 200, dead: that script no longer exists | Drop, after the rule changes |
| `/api/atlas-jobs`, `/api/atlas-jobs/health`, `/api/atlas-jobs/results`, `/api/atlas-jobs/load` | Atlas job list, health, results, host load | Job registry, host probes | Monitor occupancy (`load`) | 200, empty: 0 jobs. `load` answers live | Drop the list, health and results. Keep the load reading inside Monitor occupancy, its only reader |
| `/api/atlas-jobs/{job_id}`, `POST /api/atlas-jobs/submit`, `POST /api/atlas-jobs/{job_id}/close` | Job status and control | Job registry, host service | Operators | Not requested | **Owner decision:** job control, not a UI feature. Keep until it has a new home |
| `/api/batch/active`, `/api/batch/usage` | Running builds, batch usage | Batch state files | `session_start.sh`, `session_end.sh`, `wt.sh` (`active`) | 200, empty | Drop, after the scripts change. Duplicates Monitor `/fleet` |
| `/api/batch/dispatcher`, `/api/batch/dispatcher/running`, `/api/batch/dispatcher/logs`, `/api/batch/failures`, `/api/batch/checkpoints`, `POST /api/batch/dispatcher/scan` | The old batch dispatcher | Batch state files, process list | None found | 200, empty; POST not requested | Drop. Duplicates Monitor `/fleet` |
| `/api/comms/batch-progress`, `/api/comms/batch-progress/{track}` | Progress of batch builds | Batch state files | Monitor fleet projection | 200, empty | Drop, with the projection |
| `/ws/batch` | A heartbeat every 5 seconds, no data | None | None found | Not requested | Drop |
| `/api/config` | Version and 21 levels | Constants, manifest | `lu_machinery/ops/verify_run.py`, through the route contract | 200, current | Drop, with its exact route contract: `/api/health` has the version, and the manifest has the levels |
| `/api/sources/search_text`, `/api/sources/search_literary`, `/api/sources/stats`, `/api/sources/browse_images`, `/images/{path}` | Textbook search, statistics, page images | `data/sources.db`, image files | Agent quick reference | Live: text and literary search return results in 0.4 s and 1.3 s; `browse_images` finds 0 images. In the clone all are empty | Drop, once live request logs show no reader. Duplicates the Sources MCP server |
| `/api/site/deployments` | The last public site deployments | GitHub Actions, through `gh` | `workflow.md` | 200, current: 5 runs, newest the same day | Move: `/projects`, one line "last deployed" |
| `/api/telemetry/module-builds`, `/api/telemetry/module-builds/{level}/{slug}`, `POST /api/telemetry/module-builds` | Tokens used per module build | Telemetry database | Build prompts, `lint_prompts.py` | 200, empty: 0 records, live too; POST not requested | Drop, after the prompts and the lint rule change: nothing has reported to it. Duplicates the KubeDojo routes |
| `/api/wiki/status/{track}`, `/api/wiki/quality-gate/{track}`, `/api/wiki/build-log`, `/api/wiki/sources` | Wiki compilation state | Wiki files, progress database | `/api/orient` | 200. `status` has content, and `sources` lists 13 tables live; the other two are empty | Drop the routes |
| `/api/wiki/article/{track}/{slug}`, `/api/wiki/sources/{track}/{slug}` | One article and its sources | Wiki files | None found | 410 for A1, by design | Drop: the files are in Git |

`/api/state/ready-to-build` and `/api/rag/*` are already retired and answer 404. `hramatka_router.py` is in the same
folder, but the Monitor does not mount it, so its three routes are out of scope.

**The API verifier also reads these routes.** `lu_machinery/ops/verify_run.py` joins the Monitor's and the product's route
contracts, and requests every GET route in this table that has no path parameter. "None found" does not count it. When a
route goes, treat its contract by type:

- **Exact contract**, such as `/api/config`: remove it with the route. The verifier counts a 404 as a pass, so it would
  otherwise keep requesting the removed route and report success.
- **Shared prefix**, such as `/api/dashboard`, `/api/comms` or `/api/telemetry`: keep it while any route under it remains.
  Without it, the verifier silently skips those routes. The last two belong to the Monitor and stay.

**Why so many rows are dead.** At this commit the curriculum has no tracked `orchestration/`, `status/` or `review/` file
and no `llm_qg.json`. The live
service returned the same zero counts.

## 4. KubeDojo

A separate service, `scripts/local_api.py`.

### Pages

| Path | Shows | Data source | Result and data | Proposal |
| --- | --- | --- | --- | --- |
| `/` (alias `/dashboard`) | Accepted pages by track; recorded work | `/api/content/coverage` | 200, current: 54 of 1,093 English pages accepted. Same slow first load as `/quality` | Move: `/projects`, KubeDojo (#2949). Drop the alias |
| `/quality` | Every page with its acceptance, blockers and recorded work | `/api/content/coverage` | 200, **partial**: see section 5 | Move: `/projects`, curriculum section, with the defects fixed |
| `/quality/{module}` | Acceptance, layers and evidence of one page | The coverage report, page frontmatter | 200; an unknown module gives a 404 page. 31 s when it is the first request; 2.4 s live. The source links of Markdown pages are broken (Q9) | Move: the drill-down of that section |
| `/operations` | Active leases and the pipeline snapshot | `/api/pipeline/leases`, `/api/pipeline/v2/status` | 200, **dead**. Live: the database exists, with 0 leases, 0 events and nothing queued. In the clone, which has no database, both halves say "Unavailable" | Drop. Duplicates Monitor `/fleet` |
| `/uk` | Ukrainian translation by page | `/api/uk/board` | 200, current: 396 current, 166 stale, 531 missing | Move: the Ukrainian row of the curriculum section |
| `/telemetry` | Tokens per module build | `/api/telemetry/module-builds` | 200, empty: 0 records, live too | Drop. Its path also clashes with Monitor `/telemetry` |
| `/artifacts` | HTML and Markdown documents | Documentation tree | 200, current | Move: the shared document list |
| `/artifacts/{path}` | One document | The file | 200, current | Move: the shared document reader |
| `/operator`, `/pipeline`, `/quality-board` | Redirects to `/operations` (302, 302) and `/quality` (301) | None | Work | Drop |
| `/static/{file}` | Styles and scripts | `static/` | 200 | Drop with the pages |

No page overflowed sideways or raised a script error at either width.

### API routes

| Route | Shows | Data source | Read by | Result and data | Proposal |
| --- | --- | --- | --- | --- | --- |
| `/api/content/coverage` | Acceptance and recorded work of all 1,655 pages | Page files, `docs/content-upgrade/page-reviews.json`, citation seeds, Git history | `/`, `/quality`, agents | 200, partial; 25 s cold, 0.3 s warm | Move: the source of the curriculum section, after section 5 |
| `/api/uk/board` | Translation state by page | Page files, word ratio, calque-review stamps | `/uk` | 200, current, 1.9 s | Move: the Ukrainian row |
| `/api/artifacts` | The document list | Documentation tree | `/artifacts` | 200, current | Move: the shared document list |
| `/api/telemetry/module-builds`, `/api/telemetry/module-builds/{track}/{slug}`, `POST /api/telemetry/module-builds` | Tokens per module build | `.pipeline/telemetry/module_builds.db` | `/telemetry` | 200, empty: 0 records, live too; POST not requested | Drop, with the recording step in `finalize_module.sh` |
| `/api/tracks/readiness` | Two measures by track and section: `readiness_pct`, and `source_accepted`, the pages with a complete source receipt that matches the live page and its citation seed | Two old frontmatter flags for the first; page files, the ledger and citation seeds for the second | `AGENTS.md`, `CLAUDE.md` | 200 after **160 s** (156 s live). `readiness_pct` is **wrong**: Prerequisites 0%, while 50 of its 51 pages are accepted. `source_accepted` is current: 46 of 831, live too | Move `source_accepted` to the curriculum section: the coverage report has no such count. Then drop the route and `readiness_pct`, after both files change |
| `/api/quality/scores` | A score from page length and headings | Page files | `rubric_gaps.py`, `run_section_v3.py`, `AGENTS.md` | 200, **no signal**: 827 of 831 modules score 5.0 | Drop, after the two scripts call the function directly and `AGENTS.md` changes |
| `/api/citations/status` | Pages that fail the citation check | Page files | None found | 200, current: 101 of 831 fail | Drop the route; the check still runs as a script |
| `/api/reviews` | 829 older review records | `.pipeline/reviews/` | `AGENTS.md`, `CLAUDE.md`, onboarding | 200, old: they predate the current acceptance workflow | Drop, after both files change |
| `/api/module/{key}/state` | State and advice for one page | Page files, pipeline stores | `AGENTS.md`, `CLAUDE.md` | 200, partial: it advises the removed `scripts/pipeline_v2` command | Drop, after both files change: the drill-down replaces it |
| `/api/module/{key}/lease`, `/api/module/{key}/orchestration/latest`, `/api/pipeline/leases`, `/api/pipeline/v2/events`, `/api/pipeline/v2/stuck` | Pipeline leases, events, stuck jobs | `.pipeline/v2.db` | `/operations`, `AGENTS.md` and `CLAUDE.md` (`leases`) | 200, dead. Live: 0 leases, 0 events, 0 stuck jobs. Clone: `exists: false` | Drop, after both files change |
| `/api/pipeline/v2/status` | Pipeline queue | `.pipeline/v2.db` | `/operations` | Live: 200 with nothing queued. Clone: **404** `missing_db` | Drop |
| `/api/translation/v2/status` | Translation queue | `.pipeline/translation_v2.db` | None found | 200, dead: `queue: null` | Drop |
| `/api/388/batches`, `/api/388/batch/{log_stem}` | Runs of the retired #388 batch tool | `logs/388_*.jsonl` | None found | 200 with none; 404 | Drop |
| `/api/briefing/book` | 73 history chapters by part | Chapter `status.yaml` files | None found | 200, old: 71 of 73 chapters last updated in April 2026 | Drop: coverage lists the chapters |
| `/api/ztt/status` | The Zero to Terminal pilot | Page files, lab state | None found | 200, **wrong**: 0 pages audited, while the track's pages are accepted | Drop |
| `/api/labs/status` | Lab checks | `.pipeline/lab-state.yaml` | None found | 200, empty | Drop |
| `/api/status/summary`, `/api/missing-modules/status` | Page totals and a finished list of missing modules | Page files, a fixed list | None found | 200, current but finished | Drop |
| `/api/navigation/status` | Index pages older than their children | File times | None found | 200, **wrong**: 153 "stale" pages, several by 1 second, because Git sets file times at checkout | Drop |
| `/api/delivery/status` | Local build age and site health | `dist/`, `check_site_health.py` | None found | Live: 200 after **22 s**; 0 site errors, 4 warnings, and a local build from 3 December that is out of date | Drop: CI builds and checks the site |
| `/api/build/status`, `POST /api/build/run` | A local site build | Background process | None found | 400 without a job, 404 for an unknown one; POST not requested | Drop: the Monitor should not start builds |
| `/api/issue-watch/{n}` | One watched issue | `.pipeline/issue-watch/` | None found | 404 | Drop. Duplicates Monitor `/projects` |
| `/api/schema`, `/api/state/manifest`, `/api/cache/stats`, `/healthz` | The service itself | Code, process state | Agents | 200, partial: `/api/schema` omits 10 of the 44 route patterns, among them `/uk` and `/telemetry`. **Live: `/healthz` says `ok: false`, with 1 warning**; the probe did not return its text | Drop with the service |

## 5. What is broken on KubeDojo `/quality`

The page loads, the filters work, and its counts agree with the ledger. The live report has the same counts, the same 14
rejected records and the same size to the byte. These defects were reproduced in the clone:

| # | Defect | Evidence | Fix in the replacement |
| --- | --- | --- | --- |
| Q1 | **The first load takes 25 to 31 seconds**, showing only "Loading canonical coverage…" | 25.16 s cold and 0.25 s warm, measured alone; 31.40 s in the full route run. In a profile, 24.4 of 30.8 s went to seven calls of `landed_adoption_error`, part of 238 Git processes | Compute on a schedule and serve the stored result |
| Q2 | **Any page edit brings the wait back** | Changing one page's file time made the next request take 25.82 s. The cache key covers every page's time and size, so each pull that touches content has the same effect | Same |
| Q3 | **"Connected" is fixed text.** It stays green after the API stops | `local_api.py:4291`; no script writes to `conn-status`. With the server stopped, the summary said "Unavailable" while "Connected" and "Updated 7:18:30 PM" stayed | Show the real state of the last read |
| Q4 | **"Updated" is the time of the browser's request, not of the data**, so old data never looks old | The response has no `generated_at`. `setPollTs` then uses the current time; the stored value equalled the browser clock exactly | Send the computation time and the ledger's commit |
| Q5 | **14 of the 65 work records are rejected, and the page says "Health: Known"** | `work_errors` has 14 entries, "invalid or stale work record". They appear only in the closed "Coverage definitions" section | Show the number beside the health state |
| Q6 | **Three pages are labelled "Not recorded" although the ledger has work for them** | `ai-history/ch-01-the-laws-of-thought.md` and `part3-cumulative-quiz.md` (CKA) are `awaiting_review`, and `module-3.1-services.md` (CKA) is `preparing`. All three are among the rejected records | Show "record out of date" and the last recorded state |
| Q7 | **Each refresh sends 3.0 MB, uncompressed, every 60 seconds** | 3,029,277 bytes, no `Content-Encoding`. About 91% of the page rows belong to pages with no review. `new_pages`, 1,601 paths, is never used by the page | Send totals first, and rows on request |
| Q8 | **The list opens on pages with nothing to act on** | The first row is the 404 page, then unreviewed chapters. On a phone the list starts 1,745 pixels down. "Process time: Not measured" is on all 1,655 rows; its source, `.agent/module-timing.jsonl`, is not in Git, and the live value was not checked | Open on waiting, blocked and rejected work |
| Q9 | **The "english" and "ukrainian" links on the detail view of a Markdown page are broken** | Both point to `/src/content/docs/…`, which the service does not serve: 404 for both | Link to the file on GitHub or to the published page |

Two things look wrong but are not defects:

- **"UK (parked): 0/562 accepted"** beside 396 current translations on `/uk`. The first counts recorded acceptance, the
  second compares word counts. The new section must name both measures.
- **"1,039 pages: No review recorded"** is what the ledger holds: it has 54 page records.

The earlier report that only the green status was shown
([kube-dojo #4734](https://github.com/kube-dojo/kube-dojo.github.io/issues/4734)) is fixed: every state now has its own
label and colour. [kube-dojo #4735](https://github.com/kube-dojo/kube-dojo.github.io/issues/4735), a gate on these
pages, is parked. It would protect pages that this plan removes, so I recommend closing it in favour of the moves below.

## 6. Proposed order

1. **Correct the numbers first:** the A1 count in `state_coverage.py`, and Q4 to Q6 in the coverage report. Otherwise the
   new section copies wrong figures.
2. **Build the curriculum section** on `/projects` after #2949, then retire the six pages it replaces.
3. **Build the document list**, then retire both `/artifacts` browsers.
4. **Move the callers** named in the tables: the session scripts, `workflow.md`, KubeDojo's `AGENTS.md` and `CLAUDE.md`,
   and the learner site's `LiveStatus.tsx`.
5. **Remove the rest.** Before each removal, check the live request log for readers that a code search cannot find. For
   Learn Ukrainian routes, follow the contract rule in section 3.

**For the owner:** `/api/state/preparation/{track}/{slug}` and the Atlas job control routes are not UI features. They need
a home, or an explicit exception, before AC-03 can close.

## 7. Limits

- "None found" means no reader in the scripts, pages, rules and workflows of the two products and machinery at the
  commits above. Session notes, archives and tests were not counted, and people's bookmarks cannot be.
- Timings come from shared machines under normal load. Read them as sizes, not benchmarks.
- The live probe did not report which commit each service runs.

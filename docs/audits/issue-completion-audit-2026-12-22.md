# Issue completion audit, 2026-12-22

Scope: every open issue (364) in the four repositories, and every issue closed as completed since 2026-12-01 (707): 1071 issues. State of issues and of `main`: 2026-12-22 00:51 UTC. Card: machinery#3168.

## Counts

Open issues, by recommended action:

| Repository | Close as completed | Keep open | Duplicate | Obsolete | Owner decision | Total |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| machinery | 13 | 106 | 1 | 1 | 1 | 122 |
| machinery-infra | 5 | 58 | 1 | 0 | 12 | 76 |
| kube-dojo.github.io | 1 | 47 | 0 | 0 | 1 | 49 |
| learn-ukrainian.github.io | 6 | 92 | 1 | 2 | 16 | 117 |
| **All** | **25** | **303** | **3** | **3** | **30** | **364** |

Issues closed as completed, by what `main` shows:

| Repository | Criteria met | A criterion is not met | A criterion is unproven | Total |
| --- | ---: | ---: | ---: | ---: |
| machinery | 366 | 15 | 10 | 391 |
| machinery-infra | 107 | 2 | 3 | 112 |
| kube-dojo.github.io | 77 | 3 | 0 | 80 |
| learn-ukrainian.github.io | 121 | 3 | 0 | 124 |
| **All** | **671** | **23** | **13** | **707** |

Criteria checked on open issues: 485 MET, 1115 NOT MET, 45 UNKNOWN. On closed issues: 1884 MET, 49 NOT MET, 20 UNKNOWN. Some long checklists are grouped, so these are entries, not boxes.

What this means for the backlog:

- Closing the 25 finished, 3 duplicate and 3 obsolete issues takes the open count from 364 to 333. It does not reach the target of under 100: most open issues hold real unfinished work. Going lower means deciding not to do work, or merging issues.
- 105 more open issues have their main work merged and lack only the remainder named below.
- 23 closed issues have a criterion that `main` does not meet, and 13 rest on a check nobody recorded. For 671 of 707 the closing was right.

## How to read this

- **MET**: proof was seen on `main`, or a recorded result with concrete values exists ("recorded evidence"). **NOT MET**: the place where it would be was checked and it is missing. **UNKNOWN**: only a live system or an owner can settle it; the evidence names the check.
- A ticked box, a closing comment or a merged PR was treated as a claim, not as proof.
- References: `machinery`, `infra`, `kube` and `lu` stand for the four repositories in the table order. Commit hashes are on `main` unless a PR head or a content digest is named.
- `machinery-infra` is private. This public file gives only numbers, counts and actions for it; titles, evidence, remaining work and owner questions are in the private annex held with the task artifacts of `cto-opus56-issueaudit`.

Limits:

- Issues were judged in batches by Claude Opus 5.6 auditors from one shared guide. A script then checked that every issue is covered, that cited commits, PR states, file lines and test names exist, and the coordinator read every close, duplicate, obsolete, owner-decision and closed-but-not-met row and re-ran a sample of the checks.
- No test suite, lab or build was run. The Monitor API did not answer from the audit host, so live state rests on recorded evidence or is UNKNOWN.
- Superseded work counts as met when its outcome still holds, or is named as superseded in the note.
- Changes after the snapshot are not judged. Known ones: machinery#3172 merged at 01:20 UTC (affects machinery#2960 and machinery#3162), kube#4803 merged at 00:53 UTC (kube#4777), infra#2297 merged at 00:54 UTC (infra#2293), and kube#4815 was opened.

## 1. Owner decisions (30)

Each needs one answer from the owner. The 12 questions for the private repository are in the annex.

| Issue | Question | Recommendation |
| --- | --- | --- |
| [machinery#2775](https://github.com/agentic-machinery/machinery/issues/2775) | May agents open issues and pull requests in the learn-ukrainian/atlas repository through the publisher? | Yes: the repository already exists and is public, and the atlas data site setup cannot be tracked or landed there without it. |
| [kube#4120](https://github.com/kube-dojo/kube-dojo.github.io/issues/4120) | Do you approve a one-time spend of at most $2.00 for 12 simulated-learner test calls on one named model, with no retries? | Approve it only when the content upgrade resumes and three pilot pages are reserved; if you do not want it, say no and the issue closes with that recorded reason. |
| [lu#2836](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/2836) | Which of the three blind trial voices is chosen, and is version 4 of the folk plan (62 stories) approved? | Pick one voice from the blind reading file and approve plan version 4 so that writing can start with the harvest-wreath story. |
| [lu#4384](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4384) | Should the project host and maintain user accounts and synced practice data now, or drop this until learners need it? | Keep it parked or close it as not planned until real practice use justifies accounts; the sync code on main stays unused and harmless. |
| [lu#8312](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8312) | Should the Atlas move to its own Pages site and grow to the full VESUM word list now, or stay parked while certified, sourced articles come first? | Keep it parked and close the two open deploy PRs with a pointer: the site was about 118 MiB of a 1 GB limit on 2026-12-06, and sourced meanings (#14025) matter more to learners than more thin pages. |
| [lu#9178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9178) | Do you authorize the paid model runs, and for which study: the 96-attempt four-model writing pilot, the 36-cell Sources comparison, or both? | Authorize only the 96-attempt pilot with its spending cap once the cues are reviewed, and keep the 36-cell comparison solely in ukrainian-llm-eval#102. |
| [lu#9233](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9233) | Should the embedder and reranker bake-off be finished (about 20 hours of encoding on the shared host plus judging), or stopped after the keyword phase? | Stop here and build lemma-aware keyword search: in Phase 1 it found the cited chunk in the top 20 for 79% of inflected Ukrainian queries, against 5% for exact-form search. |
| [lu#9471](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9471) | Do you approve publishing a new live Sources generation that contains the re-checked resource catalogue? | Approve it: the code is merged, a full round trip on a copy left all other tables unchanged, and the previous generation can be restored. |
| [lu#12596](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12596) | May the prepared Atlas runtime release be uploaded and made the pinned source for the public site? | Yes: replay it first to confirm the digest, then update the pin and deploy, because the site has served the September data since. |
| [lu#13282](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13282) | Should the hold on the teacher product be lifted so its failure handling can be finished and proven on an exact release? | Keep the hold while biographies, history and A1 come first; when it lifts, add the concurrent quota test and verify it together with #13283. |
| [lu#13283](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13283) | Should the teacher product hold be lifted and one exact release approved for a full teacher journey with a qualified model? | Keep it held until the open recovery and rollback release gate is closed, then approve one release candidate for a single recorded journey. |
| [lu#13287](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13287) | Should the open-model-data lane resume so the column archive can be re-indexed and certified? | Yes, as one small bounded job: freeze the index, fetch missing articles with the existing ingest, and publish counts; no wider lane restart is needed. |
| [lu#13288](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13288) | Should the open-model-data lane resume to build the first UNLP dataset version now, or stay paused behind word cards? | Keep it paused until the A1 word cards are accepted, then build v1 with every source tagged, as already agreed. |
| [lu#13642](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13642) | May we look up the 311 A1 words one by one on the official SUM-20 site at its 10-second pace, or must we wait for an export agreed with the publisher? | Approve one targeted lookup run through the publisher-documented word address (about 72 minutes); a full export can be asked for later. |
| [lu#13662](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13662) | Do you approve plan v3.6.0, which lets the word-forms-and-stress dataset be built before the first pilot passes, with training still blocked until all gates pass? | Approve: building the configuration early trains nothing and removes a wait, and all training gates stay. |
| [lu#13927](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13927) | Which of the three blind texts (Story 1, 2 or 3) sets the shared voice for the folk, history and biography tracks? | Read the blind file once and pick; if none stands out, take the text that needed the fewest language and fact corrections. |
| [lu#13930](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13930) | Do you approve version 4 of the folk plan (62 stories in eight chapters)? | Approve it, on condition that dialect spellings are checked against the printed pages and archive recordings are heard before each story is published. |
| [lu#14207](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14207) | Do you confirm the 11 standing rules as written, and is A1 lesson 1 accepted, or what must change? | Confirm the rules once links to their source decisions are added, and decide lesson 1 on the readable revision 9 (PR #14214). |

### machinery (1)

#### [machinery#2775](https://github.com/agentic-machinery/machinery/issues/2775) Register learn-ukrainian/atlas in the fleet repository registry

- Action: **needs owner decision**. PRs: none found.
- Remaining: After approval: add the fleet_repos.yaml row and stream link with an authenticated ID readback, add the readback test, land it and run the publisher dry run.
- AC-01 **NOT MET** Atlas row validates; test fails if a row lacks its repository ID readback: lu_machinery/config/fleet_repos.yaml lists nine repositories, no atlas; issue_streams.yaml has only the older atlas-practice stream
- AC-02 **NOT MET** Publisher dry run against atlas passes the registry check: Without a registry row the publisher refuses the repository (REPO_REFUSED in the issue); nothing on main changes that
- AC-03 **NOT MET** Exact-head review, green CI, landed, closeout: No PR; no commit on main names #2775
- Note: The issue makes the operator confirmation a dependency. The repository exists and is public (gh repo view learn-ukrainian/atlas). learn-ukrainian#13742, which needs this, is still open.

### kube-dojo.github.io (1)

#### [kube#4120](https://github.com/kube-dojo/kube-dojo.github.io/issues/4120) [Proposal] Simulated-learner Stage A: blind, answer-stripped check of whether pages teach their quizzes and labs

- Action: **needs owner decision**. PRs: none found.
- Remaining: After the spending decision: either prove the isolated route, run Stage A once and commit the labelled result, or record that it was not activated and close.
- AC-01 **NOT MET** Stage A runs once with a recorded pass/stop decision, or a record of why it did not activate: No simulated-learner file, result or decision exists on main (search for simulated learner / simlearn finds nothing); the last comment only parks the proposal.
- AC-02 **NOT MET** Exact-head APPROVE and green CI; landed; closeout OK: No delivery PR exists: no main commit names this issue and the dossier links none.
- Note: The issue says two decisions were asked on 2026-12-04 and not answered; no later answer is recorded on the issue. AC-01 can also be met by recording that no spend was granted.

### learn-ukrainian.github.io (16)

#### [lu#2836](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/2836) [EPIC][seminars-folk] Folk track: told as stories

- Action: **needs owner decision**. PRs: lu#14118 (merged), lu#14082 (merged), lu#14081 (closed).
- Remaining: Record the voice (#13927), approve the plan (#13930), settle page form (#13932), close out the removal (#13928), then write and publish the stories, harvest songs first.
- outcome **NOT MET** A folk track teaches tradition as stories in Ukrainian at B2-C1: No story on main: site/src/content/docs/folk/index.mdx has moduleCount 0 and site/src/pages/folk-stories.astro is only a notice page.
- D1 **NOT MET** Storytelling voice chosen: #13927 AC-04 is open: three blind texts were written and checked (comment 2026-12-15), but no voice is recorded as chosen and no voice guide is on main.
- D2 **NOT MET** Plan and its sources corrected; owner approval: #13930 comment 2026-12-15: plan version 4 (62 stories) judged ready for decision; AC-06, the approval, is still open. The plan is not on main.
- D3 **MET** Old track removed: 620d9c056e (#14118): 571 files, 111612 deletions. git ls-files shows no plans/folk or wiki/folk; 83 redirects in folk-legacy-redirects.json; guarded by tests/test_retired_folk_zero_trace.py.
- D4 **NOT MET** Stories written, starting with the harvest songs: No folk story file or route on main; git grep for the harvest-wreath story title returns nothing.
- D5 **NOT MET** Track rules hold in the text (one story per page, no activities, sourced texts): Nothing is published to check. #13930 records that the plan follows the rules, which is not proof for finished stories.
- Note: No AC list; derived from Outcome, Order and Rules. Sub-issues: 4 open (#13927, #13928, #13930, #13932), 9 closed. Only the removal is done. #13928 still has a small follow-up: the README badge says 1,778 modules.

#### [lu#4384](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4384) [atlas][infra] Practice Hub backend — accounts, cross-device FSRS sync, analytics (scale-up)

- Action: **needs owner decision**. PRs: lu#4393 (merged), lu#7396 (merged), lu#7403 (merged), lu#7415 (merged), lu#7715 (merged), lu#7718 (merged).
- Remaining: If approved: host the backend, add sign-in, connect the adapter to the Practice page, prove sync on two devices, then add analytics.
- D1 **MET** Sync model, auth and data model defined in the Practice Hub spec first: docs/poc/word-atlas/PRACTICE-HUB-SPEC.md sections 10.1-10.4 (cfffe5ddc5, #4393).
- D2 **NOT MET** Accounts and cross-device sync of FSRS state: Parts exist (pocketbase/ schema and hooks, review-event-pocketbase.ts, 5c6a537135), but only tests use the adapter, there is no sign-in UI, and no backend is configured or deployed.
- D3 **MET** Conflict-free sync of review data: Append-only event log with serverSeq cursor in site/src/lib/lexicon (fd899b7039, 5c6a537135). Unit test review-event-pocketbase.test.ts covers two devices converging. Library level only.
- D4 **NOT MET** Server-side scheduling and analytics: Only described in spec section 10.3. pb_hooks holds just the review-event ingest hook.
- D5 **NOT MET** Search or data API if the client index outgrows a shippable size: Not built; spec section 10.4 puts it outside backend v1.
- D6 **NOT MET** Live enrichment behind a cache API: Not built; spec section 10.4 puts it outside backend v1.
- D7 **MET** Static offline path keeps working; self-hostable open-source stack: pocketBaseAdapterFromEnv returns null unless URL and token are set (review-event-pocketbase.ts:295). PocketBase is MIT-licensed and self-hostable (spec 10.2).
- Note: No AC list; derived from Goal and Constraints. Parked since 2026-10-12; triage 2026-10-01 says no work starts without a hosting decision. The client-side Google Drive sync of custom decks (#5719) is separate and exists on main.

#### [lu#8312](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8312) [4387][atlas] Program: Atlas at full-lexicon size (~410k entries) — move entry data off GitHub Pages, prerender stub pages for head words

- Action: **needs owner decision**. PRs: lu#8670 (merged), lu#13720 (merged), lu#13728 (merged), lu#13736 (merged), lu#13740 (open), lu#13741 (open).
- Remaining: After the decision: finish or close PRs #13740 and #13741, prerender head words beyond the 751 A1 words, and run the 410k test end to end.
- D1 **NOT MET** Every child closed with its Definition of Done: #8307-#8311 were closed 2026-12-16 as folded into this issue and #8332 as obsolete; the host decision, off-site publishing and stubs were not delivered
- D2 **NOT MET** A 410k-entry run executed end to end with the numbers posted: #8307 records a local 410k export only (2,463 files, 642,886,958 bytes); deploy size, word-page load and search at 410k were never run
- D3 **NOT MET** Entry data served from outside the main Pages site: Live /atlas/current.json is on the main site; [lemma].astro:67 passes a fixed /atlas base; PRs #13740 and #13741 for a separate Atlas site are open
- D4 **MET** Word pages no longer download the whole search index: 9268ffc50f (#13728) removed the search data; live /lexicon/search-index.json returns 404
- D5 **NOT MET** Head words return a real 200 page with headword and gloss: deploy-pages.yml:326 prerenders 751 A1 words only; live /lexicon/книга/ gives 200 but /lexicon/саботаж/, the example in the issue, still gives 404
- D6 **MET** Site size gate extended: d0b08c7fe9 (#13720): check_site_size.py fails above 900,000,000 bytes and uploads a size summary
- Note: D3-D6 derived from the goal and chain. Labelled parked since 2026-10-12. PR #13740 waits on repository settings only the owner can make. The 410k goal predates the rule to publish only certified cards (c3c98d485a). Sub-issues: 6 closed, 0 open.

#### [lu#9178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9178) [fleet][eval] Ukrainian quality: Claude Sonnet 5.5 vs GPT-6 Sol (deferred by operator)

- Action: **needs owner decision**. PRs: ukrainian-llm-eval#119 (merged), ukrainian-llm-eval#123 (merged), ukrainian-llm-eval#125 (merged), ukrainian-llm-eval#124 (open).
- Remaining: Writing pilot: independent Ukrainian review of the 24 cues and keys, an authorized frozen schedule, 96 attempts, blinded scoring. Sources comparison: finish the 36 cells under ukrainian-llm-eval#102.
- AC-1 **NOT MET** Frozen sample, identical treatment for six models; 36 cells reconciled: Recorded state: 13 of 36 cells scored, 2 failed, 21 not run, and the later gate holds all 36 with zero accepted comparisons
- AC-2 **NOT MET** Per-type paired results, two worked examples per type, reviewed report: No report exists; the body says GEC answers, worked scoring and the final independent review are pending
- AC-3 **NOT MET** Harness defects repaired in reviewed PRs, reruns reconciled, cleanup done: Scoring repair merged (ukrainian-llm-eval#119 as c6ef2dd753), but its issues #65, #66, #67 and PR #124 are open and no rerun was done
- Note: The issue now holds two studies. The 36-cell Sources study is also tracked, with the same denominator, in ukrainian-llm-eval#102 (open), so AC-1 to AC-3 overlap it. The writing pilot has no AC here. The runner is merged in the evaluator repo.

#### [lu#9233](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9233) [infra][retrieval] Ukrainian retrieval bake-off: exact FTS vs lemma-aware FTS vs embedder+reranker (UNLP-sourced candidates)

- Action: **needs owner decision**. PRs: lu#9359 (merged), lu#9376 (merged).
- Remaining: If continued: admission, full encodes, search on the frozen queries, blind judging, scoring, report. If stopped: record the decision and open a ticket for lemma-aware keyword search.
- AC-01 **MET** Candidate list confirmed against current leaderboards, sources cited: Recorded evidence: comment 2026-09-30T10:56Z lists five embedders and three rerankers with UNLP 2026 paper links; unread figures are marked unverified
- AC-02 **NOT MET** Held-out Ukrainian eval set of at least 100 queries, built independently: g3-queries.yaml has 144 queries and judging-rubric.md exists, but no relevance judgements are committed or recorded, so the set cannot score a model
- AC-03 **NOT MET** Results table: FTS5-only against each model: phase1-results.md covers only the lexical arms ("no semantic judging was run"); five encode-rate measurements are in a comment; no recall@10 or nDCG@10 for any model
- AC-04 **NOT MET** Recommendation written and decision recorded: Neither exists; docs/decisions/decisions.yaml:375 still says the method is under evaluation in #9233; no progress since 2026-10-01
- Note: The harness and Phase 1 results are merged; the study itself is unfinished. The 2026-10-20 comment marks this as an owner-level decision. Phase 1 is narrow: 19 Ukrainian queries from one pack, so 79% is indicative only.

#### [lu#9471](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9471) [7994][corpus] Catalogue ingest link checks: reuse the honest evidence link checker (live ULP pages recorded as 403)

- Action: **needs owner decision**. PRs: lu#11914 (merged), lu#12604 (merged).
- Remaining: After approval: run the ingest with --publish and network checks against the live store, confirm no http_error rows remain, list the hosts still unverifiable, close.
- AC-01 **MET** Catalogue ingest uses the shared link checker: f58b19f7d8 (#11914); resource_catalogue_ingest.py:460-463 calls sources.check_url and sources.classify_link_status
- AC-02 **MET** Outcome classes stored; tests for 200, 403, 429-then-200, 503, 404: tests/test_resource_catalogue_ingest.py:220-224: 200 live, 403 bot_blocked, 429 then 200 live, 503 unverifiable, 404 dead_link, against a local server
- AC-03 **NOT MET** Re-ingest on a copy reclassifies the 403 rows; live store re-activated: The probe reclassified all 403 rows, but the live store was not updated: search_resources on 2026-12-22 still returns link_check http_error with HTTP 403 checked 2026-10-01
- AC-04 **MET** Cross-family approval, CI green, merged: #11914 merged as f58b19f7d8 and #12604 as 045711a563; recorded evidence: approvals and CI Gate at both merged heads
- Note: docs/corpus-inventory.md says live activation needs approval from the data owner. In a sample of 20 live results 11 still carried the false 403 label, so live_only searches hide working Ukrainian Lessons pages.

#### [lu#12596](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12596) Atlas deploy ships a pinned search/browse projection about 362 articles behind main, silently

- Action: **needs owner decision**. PRs: lu#12597 (merged), lu#12629 (merged).
- Remaining: After the go-ahead: replay the prepared release, upload it, update the Pages asset ID and digest, deploy once and record that the counts match.
- AC-01 **MET** State which projection the live site should serve and why the pin exists: docs/runbooks/word-atlas-static-api.md, Runtime source freshness: serve the reviewed projection of the pinned runtime; the pin gives reproducible, digest-checked releases (2ee1b65069).
- AC-02 **NOT MET** Chosen source is kept current by its pipeline; a deploy reports or refuses a stale pin: Half done: Pages run 50907503925 (2026-12-21) warns stale, 26765 against 27105 projected. The pin was never refreshed; it is still the 2026-09-09 archive 78410e75.
- AC-03 **NOT MET** Deployed article count matches the chosen source after one release: The same run ships articles=26765 while the source projects 27105. The prepared release in atlas-runtime-release.json (atlas-v1-4d8e034769600b49) was never uploaded.
- Note: The gap is no longer silent, but every deploy still ships 340 fewer articles than the source. The runbook requires a human go-ahead for upload, pin change and activation. Public search files were removed on 2026-12-06; browse still uses the pin.

#### [lu#13282](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13282) Make teacher generation failures actionable

- Action: **needs owner decision**. PRs: none found.
- Remaining: After the hold: concurrent quota-pressure test, then exact-release verification.
- AC-01 **MET** Five teacher states show a recovery action; saved library stays usable: hramatka repo main: messages in hramatka/app/src/i18n.tsx:190-194,306-320; in-place retry and catalog reopen covered in hramatka/app/e2e/teacher-flow.spec.ts:447-462,789-828.
- AC-02 **NOT MET** Quota pressure: bounded retries, accurate terminal states, content-free failure signals: hramatka/api/runner.py:511-609 has bounded provider retry and typed failure codes, but no concurrent quota-pressure test or recorded run was found.
- AC-03 **NOT MET** Exact-release behaviour verified with independent evidence after the hold is lifted: No release receipt recorded. The product hold named in the issue is still noted as in effect in the December records.
- Note: The code lives in learn-ukrainian/hramatka. AC-02 quota test is engineering work that also waits on the hold. Verdict read from code, not from a run.

#### [lu#13283](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13283) Verify the complete teacher journey on an exact release

- Action: **needs owner decision**. PRs: none found.
- Remaining: After approval: freeze one release and run the complete recorded journey.
- AC-01 **NOT MET** Exact bundle and six-block contract traceable; each held-out block independently reviewed: No release bundle, digest or block review is recorded on the issue; the hramatka repo lists no GitHub release.
- AC-02 **NOT MET** Teacher completes the normal UI journey with a qualified model, incl. restart: Only automated specs exist (hramatka/app/e2e/teacher-flow.spec.ts, real-backend.spec.ts); no recorded journey on a release.
- AC-03 **NOT MET** Browser evidence for learner outputs and privacy; digests, results and gaps recorded: No evidence comment or receipt. The issue itself says to keep the hold until release and dependency gates clear.
- Note: Triage of 2026-12-16 also moved the metrics request (#13281) into this release check.

#### [lu#13287](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13287) Complete the Movne Pytannia archive and cited word-pair table

- Action: **needs owner decision**. PRs: lu#10405 (merged).
- Remaining: Freeze the source index, reconcile each article and pair, and commit the counts.
- AC-01 **NOT MET** Every index entry has a retained article or an explicit unresolved disposition: fe0f0eef4a added scripts/ingest/usage_advice_ingest.py; docs/corpus-inventory.md:387 gives only approximate counts (~48 issues). No frozen index or disposition list is committed.
- AC-02 **NOT MET** Each word pair cites its article with a locator; counts verified against the index: The pair table schema has a url per pair (usage_advice_ingest.py:315), but no recorded counts or check against a frozen index (docs say ~200 pairs).
- Note: Acquisition is held by a lane pause. If the pause no longer applies, this is ordinary keep-open engineering work.

#### [lu#13288](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13288) Package UNLP v1 with source tags and a reproducible manifest

- Action: **needs owner decision**. PRs: none found.
- Remaining: Freeze the v1 source list, tag every record, build the artifact with a manifest and verify the subset selection.
- AC-01 **NOT MET** Every agreed source has a disposition and provenance; each record has a source tag: docs/sources/permissions-register.yaml records sources, but no v1 source denominator or per-source disposition list exists in docs/projects/open-model-data or registry/projects.
- AC-02 **NOT MET** v1 artifact and manifest reproduce the inventory and support a source-filtered subset: git ls-files shows no v1 handover artifact or manifest; the UNLP files are research notes. PLAN.md (v3.5.0) names UNLP review only as a later step.
- Note: The issue itself places this after the word-card work and after the lane resumes.

#### [lu#13642](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13642) A1 words: capture the official СУМ-20 articles and prove coverage against the upstream site

- Action: **needs owner decision**. PRs: lu#13669 (merged).
- Remaining: Run the approved capture and commit the per-headword coverage table.
- AC-01 **NOT MET** Every word has an outcome in the coverage table; staged capture validates; PR links it: No coverage table committed and no headword-lookup capture in scripts/ingest/sum20_official_ingest.py. docs/atlas/word-cards/a1-certification-path.md:429-444 still lists the check as a prerequisite.
- AC-02 **NOT MET** Cross-family APPROVE, green CI Gate, landed; closeout: No capture PR. f2095d7125 (#13669) only added the rule that will consume the table.
- Note: A comment of 2026-12-03 records a pending publisher-authorized export decision and that word-ID search cannot prove absence. #13663 was merged into this issue. The 311-word scope may need a refresh for the A1 v5 plan.

#### [lu#13662](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13662) Approve plan v3.6.0 for building C2 before E13 passes

- Action: **needs owner decision**. PRs: none found.
- Remaining: After approval: edit PLAN.md to v3.6.0 with a change log entry and land it.
- AC-01 **NOT MET** Owner approval of v3.6.0 recorded; early configuration reachable; training still gated: docs/projects/open-model-data/PLAN.md:2 is still v3.5.0 (last changed ad014b5308); line 170 keeps E14 behind the E13 pass. No approval on the issue.
- AC-02 **NOT MET** Cross-family APPROVE, green CI Gate, landed; closeout: No PR exists.
- Note: Unblocks #13661.

#### [lu#13927](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13927) Seminar tracks: find the storytelling voice with one story written three ways

- Action: **needs owner decision**. PRs: none found.
- Remaining: After the choice, write the one-page voice guide with passages from the chosen text.
- AC-01 **MET** Each of three texts is one complete story, no word target, no padding: Recorded evidence: comment 2026-12-15T10:25Z says three complete texts of the harvest-wreath story exist. The texts themselves are held outside the repo and were not read.
- AC-02 **UNKNOWN** No activity, no lecture at an imagined opponent, no invented folk line: The comment records quotation checks but not the other two points. To settle: read the blind file (Story 1, 2, 3).
- AC-03 **MET** Independent Ukrainian review reports language errors and factual misses per text: Recorded evidence: two independent checks from two model families, corrections applied, one disputed fact settled from Konopka 2016 no. 4 p. 798 (same comment).
- AC-04 **NOT MET** Owner chooses one voice; the guide shows it with passages: The comment says the choice is open; no voice guide on main (searched docs/ for voice and story guides).
- Note: Blocks #13932 and the first folk story. All text work sits outside the repo, so its content could not be checked.

#### [lu#13930](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13930) Folk track plan: correct the sources and rebuild the outline around stories

- Action: **needs owner decision**. PRs: none found.
- Remaining: Record the approval, then start the first story in the chosen voice (#13927).
- AC-01 **MET** Each required change of the review is made or answered with evidence: Recorded evidence: comment 2026-12-15T10:25Z, version 4 judged ready for decision by an independent reviewer after a list of exact corrections, which were applied.
- AC-02 **MET** Each module names its subject, central recorded texts and what is missing: Recorded evidence, same comment: 62 stories, each with teller or document and collection, page or archive number; 57 can be written, 5 wait for a named text.
- AC-03 **MET** Kyiv bylyny and riddles have a place or a reasoned refusal: Recorded evidence, same comment: two Kyiv legend stories; riddles are carried by the clever-girl tale, with the reason given.
- AC-04 **MET** One module is one complete story; big stories are a series: Recorded evidence, same comment: one story per page, series only where each part stands alone.
- AC-05 **MET** No activities, no word targets; stories set the module count: Recorded evidence, same comment: none planned; 62 stories, 31 ideas on a waiting list.
- AC-06 **NOT MET** Owner approval of the plan is recorded here: Comment 2026-12-15 says AC-06 is open; nothing recorded since.
- Note: The plan is not on main or in any PR, so AC-01 to AC-05 rest on the coordinator's comment; I could not read the plan. Put a readable copy in a PR or linked document before asking for approval.

#### [lu#14207](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14207) Operator rules and decisions waiting (single list)

- Action: **needs owner decision**. PRs: none found.
- AC-01 **NOT MET** Every rule traces to a recorded decision and the list is confirmed: The 11 rules in the body carry no link to a recorded decision, and no comment confirms the list.
- AC-02 **NOT MET** D1-D4 each have a recorded decision or a named owner and next step: D1, D3 and D4 were answered in the comments of 2026-12-21 22:38 and 22:48. D2 (A1 lesson 1) is still pending: no reasons, owner or next step are listed.
- AC-03 **NOT MET** Each new rule or decision added or linked here in the same turn: Decisions recorded on #14211 on 2026-12-21 (23:28, 23:39 and 23:42 UTC) are neither copied nor linked here.
- Note: Before asking, the driver should link each rule to its source, tick D1, D3 and D4, and link the #14211 decisions. PRs that cite this issue only refer to its freeze rule.

### machinery-infra (12, private repository: numbers only)

| Issue | MET | NOT MET | UNKNOWN | Action |
| --- | ---: | ---: | ---: | --- |
| [infra#416](https://github.com/agentic-machinery/machinery-infra/issues/416) | 1 | 8 | 0 | needs owner decision |
| [infra#695](https://github.com/agentic-machinery/machinery-infra/issues/695) | 0 | 6 | 0 | needs owner decision |
| [infra#813](https://github.com/agentic-machinery/machinery-infra/issues/813) | 0 | 3 | 0 | needs owner decision |
| [infra#951](https://github.com/agentic-machinery/machinery-infra/issues/951) | 0 | 3 | 2 | needs owner decision |
| [infra#971](https://github.com/agentic-machinery/machinery-infra/issues/971) | 0 | 7 | 0 | needs owner decision |
| [infra#1182](https://github.com/agentic-machinery/machinery-infra/issues/1182) | 0 | 1 | 1 | needs owner decision |
| [infra#1866](https://github.com/agentic-machinery/machinery-infra/issues/1866) | 0 | 2 | 0 | needs owner decision |
| [infra#1930](https://github.com/agentic-machinery/machinery-infra/issues/1930) | 0 | 3 | 0 | needs owner decision |
| [infra#1937](https://github.com/agentic-machinery/machinery-infra/issues/1937) | 1 | 1 | 0 | needs owner decision |
| [infra#2139](https://github.com/agentic-machinery/machinery-infra/issues/2139) | 0 | 4 | 0 | needs owner decision |
| [infra#2141](https://github.com/agentic-machinery/machinery-infra/issues/2141) | 0 | 4 | 0 | needs owner decision |
| [infra#2189](https://github.com/agentic-machinery/machinery-infra/issues/2189) | 4 | 2 | 0 | needs owner decision |

## 2. Work merged but issue open: ready to close as completed (25)

Every criterion is met. Read the note first: some ask for a leftover to be recorded in the closing comment.

### machinery (13)

#### [machinery#1705](https://github.com/agentic-machinery/machinery/issues/1705) Release cut proves the candidate wheel against the product tests the release changes before publishing

- Action: **close as completed**. PRs: machinery#1736 (merged), machinery#3063 (merged).
- AC-01 **MET** Replayed 0.1.87 check reports all 9 nodes before publication; a normal cut passes: release_cut.py:3501 affected_product_tests runs before the tag (aff982f08269). Recorded evidence: #1736 replay gives exactly the 9 nodes; the 0.1.124 cut passed 2524 cases.
- AC-02 **MET** Reviewed at head, green CI Gate, landed, closeout OK: #1736: APPROVED at head 5efb68d2, CI Gate success, merged as aff982f08269.
- Note: It stayed open only as the release tracking issue. bc83b5db26a8 (#3063) repointed release_issue to #3066 and closed both follow-up findings; it is in v0.1.143, which infra and lu now pin. 0.1.142 was yanked, so 0.1.143 meets the "close once installed" condition.

#### [machinery#2884](https://github.com/agentic-machinery/machinery/issues/2884) Dispatcher SSH calls notice a server that disappeared

- Action: **close as completed**. PRs: machinery#3084 (merged).
- AC-01 **MET** Every dispatcher SSH call carries the liveness options; a test fails without them: hands_ssh.py:156-157 sets ServerAliveInterval/CountMax for all calls; test_every_ssh_call_carries_the_configured_liveness_bound covers 9 verbs. hands_ssh.py is the only SSH caller in dispatcher/.
- AC-02 **MET** A read whose connection dies is retried and the task settles; test with a silent peer: tests/dispatcher/test_hands_ssh.py:1281 test_read_from_a_server_that_disappeared_is_repeated_and_the_task_settles.
- AC-03 **MET** A long but healthy call is not cut: test_hands_ssh.py:1305 (quiet read) and :1315 (slow upload) both outlive the bound; an upload raises CountMax to its own timeout.
- AC-04 **MET** Exact-head approval, green CI on the same head, merged, in a release: PR #3084 head 413ef410: APPROVED (gpt-6.2-sol) and CI Gate success; c358225f is in v0.1.143, the current full release (0.1.142 was withdrawn).
- Note: Values come from placement settings (placement.py:155-156, 15 s and 3), so a dead call ends in about a minute as asked.

#### [machinery#2907](https://github.com/agentic-machinery/machinery/issues/2907) Seat wait: one command waits for mail and workers and files routine reports

- Action: **close as completed**. PRs: machinery#2912 (merged), machinery#2965 (merged).
- AC-01 **MET** Mail that arrives while workers run ends the wait; a test fails when it does not: tests/fleet_comms/test_seat_wait.py:140 test_ac01_mail_arriving_while_workers_run_ends_wait (b8425f42).
- AC-02 **MET** A worker that ends is reported without a list, also one started after the wait began: test_seat_wait.py:173 and :226; seat_wait.py finds workers in the task store.
- AC-03 **MET** A held, unacknowledged delivery does not end the wait again and again: test_seat_wait.py:259 test_ac03_held_delivery_does_not_end_wait_repeatedly.
- AC-04 **MET** Filled need, unknown format or sender, unreadable body always reach the seat; no ack on doubt: test_seat_wait.py:696 doubt cases and :737 unreadable body and failed journal write; both check that nothing is acknowledged.
- AC-05 **MET** One setting switches filing off; the present wait commands keep working: seat_wait.file_routine_mail in lu_machinery/config/fleet_communications.yaml:119; test_seat_wait.py:848.
- AC-06 **MET** Exact-head approval, green CI, merge queue, closeout OK: PR #2912 head ee1c9fe6: APPROVED (claude-opus-5-5), CI Gate success, merged as b8425f42, remote branch gone, released in 0.1.135.
- Note: A filing and watcher defect found after release was repaired in #2965 (0.1.138). Both CTO harness files and startup.md name the command. Closeout judged from GitHub only: merged and remote branch deleted; the local worktree was not checked.

#### [machinery#2985](https://github.com/agentic-machinery/machinery/issues/2985) Recovery: an advisory continue-on-error job blocks infrastructure-failure evidence

- Action: **close as completed**. PRs: machinery#3046 (merged).
- AC-01 **MET** The #14086 shape gives valid infrastructure evidence; test fails before the fix: b2d00476: test_advisory_continue_on_error_failure_does_not_invalidate_infrastructure_evidence in tests/test_ci_recovery.py; #3046 records it failing on the merge base
- AC-02 **MET** A failed test node in any run still invalidates the evidence; test: test_failed_test_node_in_any_run_invalidates_infrastructure_evidence [required-run, advisory-run] in tests/test_ci_recovery.py
- AC-03 **MET** Exact-head cross-family APPROVE, green CI Gate, landed: gpt-6.2-sol APPROVED 62e1f98f; CI Gate green on that head (run 50606509961); merged as b2d00476, recovery.py unchanged since
- Note: The advisory job also needs its own evidence record (four, not three). Residual F2 (P3): run-rerun may still block on a still-failed advisory check; the residual policy sends it to #2862, so copy it there when closing.

#### [machinery#3039](https://github.com/agentic-machinery/machinery/issues/3039) Release reviews run before CI ends and an incomplete review blocks the head

- Action: **close as completed**. PRs: machinery#3041 (merged), machinery#3020 (merged).
- AC-01 **MET** Release review waits for green CI on the head and carries the evidence inline: release_cut.py:4275 calls release_ci_wait (release_advance.py:1422) before dispatch; the brief adds the CI Gate result and pin evidence (release_cut.py:1125) (3ead8972)
- AC-02 **MET** An incomplete reply with no findings is refused, so a later same-head review can be recorded: record_cf_verdict.py:242 _require_publishable_attempt raises IncompleteReview (3ead8972)
- AC-03 **MET** Tests for incomplete replies and for review before CI ends: test_unfinished_empty_review_cannot_veto_later_approval_on_same_head and test_pending_release_ci_never_consumes_review_dispatch (3ead8972)
- AC-04 **MET** Exact-head cross-family review, green CI Gate, merge queue, closeout: #3041 approved at its final head 9f469115 by gemini-4-neon-high for a gpt-6.3-astra author, merged as 3ead8972 (recorded evidence)
- Note: Two narrower follow-ups from the same review stay open in #3042.

#### [machinery#3045](https://github.com/agentic-machinery/machinery/issues/3045) Sandboxed reviewers can run the reviewed repository tests

- Action: **close as completed**. PRs: machinery#3075 (merged).
- AC-01 **MET** Reviewer sandboxes expose a read-only test environment; a test fails if pytest is not importable: 66e5bb1c; tests/dispatcher/test_review_tools.py runs real pytest inside the sandbox for the AGY and shared review routes
- AC-02 **MET** One real review per harness runs a named test file and cites the result: PR #3075: codex, claude and agy each ran tests/dispatcher/test_agy_canary.py at 06c8de50, 3 passed (recorded evidence)
- AC-03 **MET** Exact-head cross-family review, green CI, merged, closeout: #3075 approved at 06c8de50 by gemini-4-neon-high for a gpt-6.3-astra author, merged as 66e5bb1c (recorded evidence)
- Note: The per-harness runs were functional checks, not reviews of record; they show what the criterion asks. In v0.1.142 and later.

#### [machinery#3051](https://github.com/agentic-machinery/machinery/issues/3051) Every task reports its changes; telemetry flags any change it did not report or was not allowed

- Action: **close as completed**. PRs: machinery#3052 (merged), machinery#3061 (merged), machinery#3085 (merged), machinery#3056 (closed), machinery#3068 (closed).
- AC-01 **MET** A task without a changes block cannot settle as done; test: change_report.enforce called from change_audit.settle; test_success_without_terminal_report_refused_before_reap (ab3f3e98)
- AC-02 **MET** Actual changes are recorded per task and exported in its trace; tests for each source: change_audit.py records files, outside writes and fingerprints; telemetry/otlp.py:287 exports them (0ac26882); tests in test_core_delivery_scope.py and test_otlp_export.py
- AC-03 **MET** An injected unreported change raises the alert; a matching report raises none: test_committed_rename_and_untracked_edit_alert_only_when_omitted and test_real_fleet_delivery_for_scope_violation_is_idempotent (ab3f3e98)
- AC-04 **MET** Exact-head cross-family review, green CI, merged, closeout: #3052 approved at 3fa9e078, merged as ab3f3e98; #3085 last verdict APPROVED, merged as 0ac26882 (recorded evidence)
- Note: The trace carries counts, not file names, by design. The export (0ac26882) is on main but not yet in a release, and it is opt-in. Alerts show in the Monitor fleet table (fleet.html:307).

#### [machinery#3062](https://github.com/agentic-machinery/machinery/issues/3062) Finish retiring Monitor routes: product opsec recipes and docs, then the three POST stubs (#3016 residual)

- Action: **close as completed**. PRs: machinery#3071 (merged), lu#14130 (merged).
- AC-01 **MET** Product opsec sweep passes with and without the three recipes; docs list no removed route: bd306c23 (lu#14130); git grep for the removed routes in the product Monitor and agent-bridge docs finds nothing, only dated records still name them
- AC-02 **MET** The three stubs are gone: absent from OpenAPI, GET 404, POST 405, pinned by a contract test: 98c5f384 removed them; tests/api/test_route_contracts.py:76-79 pins 404 and 405
- AC-03 **MET** Each PR has a review of record and green checks: lu#14130 approved at 6e0acd6d and #3071 approved at d3bc3fd7, both by gpt-6.2-sol for a Claude author, both merged (recorded evidence)
- Note: One line of dated pilot evidence in agent-seat-onboarding.md still quotes the old live-activity route in both repos; left on purpose. Optional cleanup: drop RETIRING_ROUTE_KEYS in the product.

#### [machinery#3072](https://github.com/agentic-machinery/machinery/issues/3072) Dictionary lookups: cache resolve_store per store instead of per call

- Action: **close as completed**. PRs: machinery#3137 (merged), machinery#3077 (closed), lu#14133 (merged).
- AC-01 **MET** resolve_store caches locality and re-checks when path, mtime or mounts change: fd5da945 caches by resolved path, mtime, mount ID and generation in storage/topology.py; the key without store name follows the ruling in the issue body
- AC-02 **MET** Tests for no second scan on an unchanged store and no stale answer on a changed one: tests/repo_contracts/test_store_resolver.py:369 and :380
- AC-03 **MET** Paired warm benchmark of verify_word, numbers in the PR: PR #3137: median p50 0.3505 ms before, 0.2479 ms after (1.41x); 242 partition scans before, 0 after (recorded evidence)
- Note: Before closing, file the two residuals of #3137 that say "ticket pending": local store refused under constant in-place updates (P2) and stale locality docs (P3). A search found no ticket. Its own done rule asks for that.

#### [machinery#3076](https://github.com/agentic-machinery/machinery/issues/3076) Codex structured output refused: nested $defs in the dispatched output schema

- Action: **close as completed**. PRs: machinery#3079 (merged).
- AC-01 **MET** The schema sent to Codex keeps every $defs at the top level with rewritten refs: 5d7dd6cf: change_report.py and providers/codex.py move definitions to the root before strict normalization
- AC-02 **MET** A test fails on any other $ref, run over every schema the dispatcher can send: test_providers_never_send_nested_or_dangling_schema_references is parametrized over all packaged \*.schema.json files (5d7dd6cf)
- AC-03 **MET** The release contract canary passes for codex on the fixed main, and 0.1.142 is cut: v0.1.142 was cut at 5d7dd6cf; v0.1.143 release notes record the canary: agy, claude and codex PASS (recorded evidence)
- Note: 0.1.142 was later withdrawn because its adoption PR failed acceptance, not because of this canary; 0.1.143 replaced it.

#### [machinery#3096](https://github.com/agentic-machinery/machinery/issues/3096) Merge-queue review gate ejects approved PRs when GitHub replaces the candidate

- Action: **close as completed**. PRs: machinery#3100 (merged).
- AC-01 **MET** Reproduce a run whose candidate GitHub superseded during the run: PR #3100 replayed the failing run with its original commits and got the same refusal on old main (recorded evidence)
- AC-02 **MET** Superseded candidates do not fail; missing reviews still do; rule cites GitHub docs: 05ddd9bb changes ci/queue_review_gate.py; the PR cites the GitHub merge queue and merge_group documentation
- AC-03 **MET** Tests for superseded, landed, missing-review and moved head; one real two-PR group passes: tests/ci/test_queue_review_gate.py:169, :211, :282 and :326; hosted run 50668729614 passed with #3100 and #3099 queued (recorded evidence)
- Note: One non-blocking P3 note remains: a stale queue read could invert the comparison; not observed.

#### [machinery#3122](https://github.com/agentic-machinery/machinery/issues/3122) Clear the open pull request backlog across the four project repositories

- Action: **close as completed**. PRs: machinery#3123 (merged), machinery#3125 (merged), machinery#3056 (closed), machinery#3068 (closed), lu#14067 (closed), lu#14081 (closed), infra#2230 (closed), infra#2259 (closed).
- AC-01 **MET** One disposition per PR with evidence: land, finish or close: docs/research/2026-12-20-pr-backlog-machinery.md (17 PRs, e32f7847) and 2026-12-20-pr-backlog-content.md (13 PRs, 8249c9b0) give decision and evidence per PR
- AC-02 **MET** Closes through the publisher with one comment each; successors proposed with briefs: All six closed PRs read back CLOSED with a superseded comment naming #3122 or its replacement; both reports list the successor briefs for FINISH rows
- AC-03 **MET** Before and after counts per repository: Counts tables in both reports: machinery 24 to 22, private infrastructure 4 to 2, learn-ukrainian 16 to 14, kube-dojo 4 to 4
- Note: The survey and closes are done. Landing the PRs that are still open is the scope of #3163, filed a day later.

#### [machinery#3135](https://github.com/agentic-machinery/machinery/issues/3135) Catch recurring bug classes with lint before review

- Action: **close as completed**. PRs: machinery#3138 (merged), machinery#3143 (merged), machinery#3144 (merged), machinery#3145 (merged), machinery#3146 (merged).
- AC-01 **MET** Bug-oriented Ruff sets behind a shrink-only ratchet, each with a real defect on main: lu_machinery/lint/ruff_ratchet.py and ruff_baseline.json (23f13223); docs/research/2026-12-21-lint-plan.md section 2.2 lists a defect per set and the rule-by-rule S decisions
- AC-02 **MET** Test lint fails on absolute dates in relative-window parameters: lu_machinery/lint/lint_test_dates.py with test_dates_baseline.json; defect-class tests in tests/lint/test_lint_test_dates.py (a7ad3a86)
- AC-03 **MET** Review-to-lint procedure and record field; top recurring classes from 30 days: docs/runbooks/review-to-lint.md, finding_class in api/model_stats_rows.py:1852 and record_cf_verdict (14ab9e94); lint-plan.md section 1.2 ranks 13 classes
- AC-04 **MET** New checks run in the existing CI Gate lint stage and in local pre-commit: .github/workflows/ci-gate.yml:421 and :694 are steps in existing jobs; .pre-commit-config.yaml hooks ruff-ratchet and lint-test-dates (b75e6934); main CI Gate green at 229d1905
- Note: Minor known limit, documented in the runbook: reviews recorded through the placed-worker relay cannot send finding_class yet.

### kube-dojo.github.io (1)

#### [kube#4772](https://github.com/kube-dojo/kube-dojo.github.io/issues/4772) Kubestronaut CKNE date on both hubs and an isolated Ukrainian kubectl lab

- Action: **close as completed**. PRs: kube#4765 (merged).
- AC-01 **MET** Both hubs state the dated CKNE route, the FAQ and related CKA lessons: 8ecd6b11d (#4765): src/content/docs/k8s/index.md:9-11 and uk/k8s/index.md:14-16 state both dates, link the CNCF FAQ and three CKA lessons, and point to the official CKNE curriculum for full scope.
- AC-02 **MET** Ukrainian lab uses its own cluster and kubeconfig, named context, identity check: uk/prerequisites/kubernetes-basics/module-1.2-kubectl-basics.md:631-855: unique kind cluster, own kubeconfig, labctl passes --context each time, cleanup checks Docker, node and namespace IDs.
- AC-03 **MET** Ukrainian review of record on the exact head; live pages checked: Ukrainian-profile APPROVED recorded on #4765 at head f8db224dc, 2026-12-21T16:04Z. Live pages checked in this audit on 2026-12-22: both hubs show the dates and the lab shows LAB_KUBECONFIG.
- AC-04 **MET** Live before 2027-01-31: Merged 2026-12-21; the deploy run for a later main commit (470ae8e23) succeeded and the text is live on 2026-12-22.
- Note: The issue has no comments, so copy the review and live-check evidence into the closing comment. Minor: the Ukrainian lab omits the English umask 077 line; mktemp -d still makes a private directory.

### learn-ukrainian.github.io (6)

#### [lu#13928](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13928) Remove the old folk track completely

- Action: **close as completed**. PRs: lu#14081 (closed), lu#14082 (merged), lu#14118 (merged).
- AC-01 **MET** Owner has read the file list before removal: Recorded evidence: #14081 was on hold until the list was reviewed; hold lifted 2026-12-18; lexicon-manifest.pointer.json override_reason on main says "Owner-approved removal".
- AC-02 **MET** Zero-trace search returns only redirects and history notes: Re-ran the pattern of tests/test_retired_folk_zero_trace.py at 45ccad51: 0 retired paths, 0 hits outside its exclusions. Old BIO plans and dossiers still name old slugs; moved to #13929.
- AC-03 **MET** Site builds and no internal link is broken: Recorded evidence: #14081 body, 39,216 internal links, 0 broken; #14118 rebuilt the site and checked all 84 redirect pages; build-renders.test.ts:439 guards them.
- AC-04 **MET** Cross-family approval and green CI Gate on the same head; landed: PR #14118 head 6bfb38dc: outside-family APPROVED 2026-12-21T18:27Z, CI Gate SUCCESS, on main as 620d9c05.
- Note: Carry two leftovers in the closing comment: the README badge still says 1,778 modules (README.md:7; stats say 1,939), and old folk slugs in curriculum/l2-uk-en/plans/bio and docs/research/bio go with #13929. AC-01 rests on written records, not a direct statement.

#### [lu#14126](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14126) Dictionary read path: phase 0 fixes from the storage study

- Action: **close as completed**. PRs: lu#14133 (merged).
- AC-01 **MET** One connection per call path; schema probes cached per path, inode, mtime: c24e2393: get_ulif_records_with_local_copy (sources_db.py:1063) serves server.py:4387 from one reader; _generation_metadata keys on (path, inode, mtime_ns) at 1998.
- AC-02 **MET** Per-thread read-only connections with statement cache; mmap and cache pragmas: sources_db.py:2076 _thread_reader is thread-owned with CPython's statement cache; pragmas at 2053-2057. mmap applies to sealed generations only.
- AC-03 **MET** _fts_search filters on char_count, keeps bm25(5.0, 1.0) and id order; parity test: sources_db.py:3800-3813, ORDER BY rank, s.id; ordered top-k test added in c24e2393. Editable copies still use length(text) by design.
- AC-04 **MET** style_guide cached per generation; ESUM and SUM-11 lookups use indexes: sources_db.py:4217 folded_rows cache; _esum_lemma_where at 4723 and sum20_lookup.py use existing indexes instead of new folded columns (query plans in #14133).
- AC-05 **MET** Paired warm and cold benchmarks for six tools; parity for every MCP tool: Recorded evidence, #14133 body: tables for all six tools; 48 tools, 65 cases, 0 mismatches. search_esum warm median 30.75 to 2.66 ms.
- AC-06 **MET** Benchmarks record the SQLite version and repeat on 3.54; adopt only if faster: Recorded evidence, #14133 body: run on 3.53.1 and 3.54.0; 3.54 was 6.06x slower for ESUM, so 3.53.1 is kept.
- AC-07 **MET** Measured note on whether a second-server read-only copy is needed: Recorded evidence, #14133 body: 9.92 GB payload, 1.9-2.1 GB/s local reads, no copy recommended until an availability target exists. Refresh time was not measured.
- Note: Head 037454e0: code and Ukrainian-profile reviews approved, CI Gate green, merged as c24e2393. Warm verify_word got slightly slower (1.73 to 2.21 ms); its fix is machinery#3072, open. Name that residual in the closing comment.

#### [lu#14145](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14145) Danylo Romanovych biography as series reference: remove morphology table and empty family entry, settle three language points; same cleanup on all biographies

- Action: **close as completed**. PRs: lu#14155 (merged), lu#14156 (merged), lu#14162 (merged), lu#14178 (merged), lu#14184 (merged), lu#14187 (merged), lu#14190 (merged), lu#14191 (merged), lu#14199 (merged).
- AC-01 **MET** Raw morphology table gone, explanatory language notes stay: 1b659d5aaf removed the 57-row table; the language notes section (ev8) keeps its notes and the series check 'verification-dump' passes with an empty baseline.
- AC-02 **MET** No empty family entry in either edition: The Danylo node has a one-sentence note in entry.json, and the live Markdown family list has no empty item.
- AC-03 **MET** Three language points decided with ULIF or SUM-20 evidence, reason recorded: Kept with recorded reasons: ev8 notes on 'na ranok' and on Ivan/Ioann in danylo-romanovych/entry.json; the Franko case is recorded in PR #14178 (7c52d5bd1e).
- AC-04 **MET** Typographic apostrophes only, script-checked on every live biography: Series check 'straight-typography' in site/tests/unit/trail-post-bio-series.test.ts covers all 8 entries; my scan found 0 straight apostrophes.
- AC-05 **MET** Every other biography script-checked for morphology tables and empty family entries: Series checks 'verification-dump' and 'empty-family-note' run over series.json, and bio-series-baseline.json has 0 violations.
- AC-06 **MET** Cross-family Ukrainian review with Sources checks; rendered pages checked live: Recorded evidence: PR #14156 approved by gpt-6.2-sol (13 Sources calls) with a rendered-page review; live reader review in the issue comments of 2026-12-21 09:19 and 09:20.
- Note: The export defect from the comments (missing reveal-button text) was fixed for every page in #14184 with its own series check. The page was accepted and frozen on 2026-12-21 (#14207).

#### [lu#14146](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14146) Sirko biography: open questions in «Після розповіді», Хлібовська, scholarly notes instead of Wikipedia; clean note codes in Markdown export

- Action: **close as completed**. PRs: lu#14153 (merged), lu#14155 (merged), lu#14158 (merged), lu#14162 (merged), lu#14188 (merged), lu#14190 (merged), lu#14193 (merged), lu#14208 (closed).
- AC-01 **MET** Three open questions built from the text, no recall questions: ivan-sirko/entry.json exercises: 1675 in several voices, three narrators' praise, defence versus the Ruin, each ending in an open question (f5b1e40474).
- AC-02 **MET** Correct Khlibovska spelling everywhere: 0 misspelt forms in all 8 entries (10 correct ones in Sirko); trail-post-bio-sirko.test.ts:98-105 guards every biography.
- AC-03 **MET** Wikipedia notes replaced by scholarly sources or given a reason: 0 wikipedia.org links in any entry; the last three were removed in 237a120453 and wikipediaReasons in the baseline is empty.
- AC-04 **MET** Markdown export brackets or strips note codes for every biography, checked by script: 46164d4def and 5dac472896; series check 'bare-note-code-markdown' renders every entry's Markdown and has 0 baseline violations.
- AC-05 **MET** Cause of the quiz style found and fixed in the writer brief: docs/best-practices/story-sources.md:20-22 now asks for three open stops on the Danylo model and bans recall questions; the brief had no such rule before f5b1e40474.
- AC-06 **MET** Cross-family Ukrainian review with Sources checks; rendered page checked live: Recorded evidence: PR #14153 approved by gemini-4-neon-high, PRs #14188 and #14193 by claude-opus-5-5, all with Sources calls; #14188 and #14193 fix findings of the live and rendered-page reviews.
- Note: Further polish in PR #14208 was closed unmerged because the page is accepted and frozen (#14207, #14216).

#### [lu#14147](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14147) Skovoroda biography: add «Після розповіді», glossary stresses, remove verification dump; series check script for every biography

- Action: **close as completed**. PRs: lu#14155 (merged), lu#14157 (merged), lu#14175 (merged), lu#14190 (merged), lu#14200 (merged).
- AC-01 **MET** Open questions of the Danylo kind: hryhorii-skovoroda/entry.json exercises have three stops with open questions (dd672e4d3a).
- AC-02 **MET** Glossary-source dump removed, sources stay per word: Sources are only ev0, ev1, ev2 and credit; each of the 25 glossary words has its own source field.
- AC-03 **MET** Every glossary entry has a ULIF-verified stress or VERIFY mark: All words of more than one syllable carry a stress mark; the 6 without one are single-syllable. Approved in PR #14157 with 21 Sources calls.
- AC-04 **MET** Unknowns are a list; adjacent identical notes merged: The 'unknown' field is a ul list, and trail-post-bio-skovoroda.test.ts:488-518 fails on adjacent duplicate notes.
- AC-05 **MET** Series check in CI fails on the seven listed defects; all live biographies pass: trail-post-bio-series.test.ts checks 1-7 cover all seven, each with a seeded-defect test; CI runs it through test:unit:ci (ci.yml:587); the baseline has 0 violations.
- AC-06 **MET** Cross-family Ukrainian review with Sources checks; rendered page checked: Recorded evidence: PR #14157 approved by gpt-6.2-sol; PR #14200 fixed the rendered-page review findings and was approved by claude-opus-5-5 (15 Sources calls).
- Note: The series check now has 18 defect classes and covers all 8 published lives.

#### [lu#14148](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14148) Franko biography: full «Після розповіді», stale transition, duplicate photos, blanket approximate map flag; extend series check

- Action: **close as completed**. PRs: lu#14155 (merged), lu#14158 (merged), lu#14159 (merged), lu#14178 (merged), lu#14190 (merged), lu#14204 (closed).
- AC-01 **MET** Open questions: marriage in three voices; Petro and Hanna, with a question: ivan-franko/entry.json exercises hold both stops plus a narrator stop, with open questions (93f2e0562f).
- AC-02 **MET** No stale transition note, one photo block, no dangling labels or glossary dump: The live Markdown has one 'Next' heading (Olena Stepaniv), no duplicate headings, one credit block and no glossary-source block.
- AC-03 **MET** Approximate flag only where the data marks it; non-place stops fixed; exporter fixed: Franko has 55 stops at real places and 0 approximate flags; bio/markdown.ts:934 and StoryReader.astro:95 print the label only when stop.approx is true.
- AC-04 **MET** Paragraph 128 'na ranok' decided with dictionary evidence: Recorded evidence in PR #14178: SUM-20 attests the separate form and ULIF and VESUM have no fused form, so the text was kept.
- AC-05 **MET** Series check also catches stale transitions, repeated headings, all-approximate maps, HTML labels: Checks 9-12 in trail-post-bio-series.test.ts (4b2e7762cb), each with a seeded-defect test; 0 baseline violations.
- AC-06 **MET** Cross-family Ukrainian review with Sources checks; rendered page checked: Recorded evidence: PR #14159 approved by gpt-6.2-sol (345 and 13 Sources calls) with a rendered-page review; live reader review in the issue comment of 2026-12-21 09:03.
- Note: The mixed-letter and zero-width-space comment is fixed (7c52d5bd1e) and has a series check. PR #14204 was closed because the page is frozen; two repeated map stops are noted under #14144.

### machinery-infra (5, private repository: numbers only)

| Issue | MET | NOT MET | UNKNOWN | Action |
| --- | ---: | ---: | ---: | --- |
| [infra#1648](https://github.com/agentic-machinery/machinery-infra/issues/1648) | 4 | 0 | 0 | close as completed |
| [infra#1960](https://github.com/agentic-machinery/machinery-infra/issues/1960) | 4 | 0 | 0 | close as completed |
| [infra#2235](https://github.com/agentic-machinery/machinery-infra/issues/2235) | 5 | 0 | 0 | close as completed |
| [infra#2269](https://github.com/agentic-machinery/machinery-infra/issues/2269) | 3 | 0 | 0 | close as completed |
| [infra#2285](https://github.com/agentic-machinery/machinery-infra/issues/2285) | 2 | 0 | 0 | close as completed |

## 3. Work merged but issue open: a remainder is left (105)

### machinery (41)

#### [machinery#1532](https://github.com/agentic-machinery/machinery/issues/1532) [EPIC][epics] Stabilize first: machinery side

- Action: **keep open**. PRs: machinery#1533 (merged).
- Remaining: Finish #1667 and #1677 and close #1705 (complete), then close this root and drop it from issue_streams.yaml.
- D1 **MET** Machinery has one open stream root in this repository: issue_streams.yaml:31 registers 1532 and its overflow roots; registered by 2fb15ca2c5e0 (#1533).
- D2 **NOT MET** The child issues are closed: 97 of 100 sub-issues closed; #1667, #1677 and #1705 are open.
- Note: Criteria derived from Outcome and Done when. Full at the 100 sub-issue limit; new issues go to #3151. The stabilize-first exit itself is tracked in the infra repository and was not judged here.

#### [machinery#1667](https://github.com/agentic-machinery/machinery/issues/1667) Reviews: record whether each reviewer finding was real, wrong or made up

- Action: **keep open**. PRs: machinery#1773 (merged), machinery#1776 (merged), machinery#1777 (merged), machinery#1972 (merged), machinery#1982 (merged).
- Remaining: Run review.planted_defects once per reviewer seat, publish recall with set size and defect classes, and feed it to model statistics. The 2026-12-14 comment also proposes a dual first-round review trial.
- AC-01a **MET** Finding outcomes are labelled: review/findings.py FINDING_OUTCOME_LABELS (fixed, wrong, invented, no_live_trigger...); real_precision per reviewer in model_stats_router.py (8d3068d4507e, 1c58605ddec8).
- AC-01b **NOT MET** A planted-defect run is published per seat: Scorer and 12 cases exist (review/planted_defects, cases.yaml), but model_stats_router.py:983 still reports recall "unknown", and no run result is in docs, PRs or comments.
- AC-02 **MET** Reviewed at head, green CI Gate, landed: #1972 and #1982 each have APPROVED at the merged head and CI Gate success.
- Note: AC-01 split in two. The live run spends reviewer quota. The dual-review trial is a proposed extra criterion in a comment, not in the AC list; no trace that it started.

#### [machinery#1907](https://github.com/agentic-machinery/machinery/issues/1907) [EPIC][epics] Stabilize first: machinery side (overflow 2)

- Action: **keep open**. PRs: machinery#1909 (merged).
- Remaining: Finish #1966, #2040 and #2044, then close this root and drop it from issue_streams.yaml.
- outcome **NOT MET** Its child issues are closed, or the stream is retired: 97 of 100 sub-issues closed; #1966, #2040 and #2044 are open, and issue_streams.yaml:31 still registers 1907.
- Note: Criterion derived from Done when. Full at the 100 sub-issue limit; new issues go to #3151.

#### [machinery#2040](https://github.com/agentic-machinery/machinery/issues/2040) Host verify: bind the fleet and bot canaries so the daily check stops failing on unknown

- Action: **keep open**. PRs: infra#1881 (merged), infra#1941 (merged), infra#1953 (merged), infra#2063 (merged), machinery#2227 (merged).
- Remaining: Read the last two scheduled host-verify journal entries (Monitor /api/journal, project infra-private); if fleet, bot_ssh, bot_http and bot_reply are each pass or a named fail, close.
- AC-01 **UNKNOWN** Each of the four rows is bound and reports pass or a named fail; two consecutive runs prove it: All four rows are bound in infra (4af3d053b65c, 999c43335a80); infra#2126 records two 15/15 runs on 2026-12-14. No record shows two scheduled runs by row. Settle: read the last two full receipts.
- AC-02 **MET** Reviewed at head, green checks, landed: infra#1881, #1941, #1953, #2063 and machinery#2227 each have APPROVED at the merged head and no failed check.
- Note: Monitor was unreachable from this audit. The Verify section asks for scheduled runs; the two recorded passes may be on-demand. infra#1960 (open) notes fleet and bot_reply passing on 2026-12-16 and tracks the separate bot_receive row, so it is not a blocker here.

#### [machinery#2145](https://github.com/agentic-machinery/machinery/issues/2145) [EPIC][epics] Stabilize first: machinery side (overflow 3)

- Action: **keep open**. PRs: machinery#2150 (merged).
- Remaining: Finish #2256, #2358 and #2411, then close this root and drop it from issue_streams.yaml.
- outcome **NOT MET** Its child issues are closed, or the stream is retired: 97 of 100 sub-issues closed; #2256, #2358 and #2411 are open, and issue_streams.yaml:31 still registers 2145.
- Note: Criterion derived from Done when. Full at the 100 sub-issue limit; new issues go to #3151.

#### [machinery#2425](https://github.com/agentic-machinery/machinery/issues/2425) [EPIC][epics] Stabilize first: machinery side (overflow 4)

- Action: **keep open**. PRs: machinery#2430 (merged), machinery#2498 (merged), machinery#2633 (merged).
- Remaining: Finish or re-home the 6 open sub-issues, then close. The root is full, so new issues go to #3151.
- D1 **MET** Root registered for the machinery epics stream: lu_machinery/config/issue_streams.yaml:31 lists 2425 (74da7555, #2430); tests/orchestration/test_issue_streams_nested_program.py:87 pins the list
- D2 **NOT MET** All linked sub-issues are finished: GitHub sub-issue read: 100 total, 94 closed, 6 open (#2465 #2488 #2497 #2500 #2506 #2570)
- Note: No AC list; criteria derived from the body. Sub-issues: 6 open, 94 closed. The registry comment says closed roots may stay registered for traversal, as #1415 does.

#### [machinery#2500](https://github.com/agentic-machinery/machinery/issues/2500) Release acceptance and workers on Node 22.24.0 or later (security release)

- Action: **keep open**. PRs: machinery#3007 (merged), infra#2251 (merged), lu#14091 (merged).
- Remaining: Move the four KubeDojo workflows to 26.15.1 (22.23.4 is below the security release), and add a check that fails when .nvmrc, engines, workflow and provisioning pins differ. Then close.
- AC-01 **MET** Active Node version on release builder and workers read and recorded: Recorded evidence: v0.1.143 release notes state Node v26.15.1; docs/research/2026-12-20-peer-tool-parity.md:126 shows node 26.15.1 on both placements
- AC-02 **MET** Release inputs and CI at 22.24.0 or later, acceptance rerun on it: .github/workflows/pins.txt:97 and ci-gate.yml:110 pin 26.15.1 (f786032e, #3007); acceptance ran on v26.15.1 for v0.1.141 and v0.1.143
- AC-03 **MET** Release record names the Node version used for acceptance: v0.1.143 release notes: "Node v26.15.1, npm 11.21.3; prefix ... sealed and admitted"
- AC-04 **NOT MET** Both servers and every CI job that sets up Node read v26.15.1 or later: KubeDojo main still pins node-version 22.23.4 in build-check.yml:41, deploy.yml:27, supply-chain.yml:37 and vitest-check.yml:34; machinery and learn-ukrainian use 26.15.1
- AC-05 **NOT MET** Every pin names the same version and a check fails on drift: KubeDojo pins 22.23.4; machinery .nvmrc says 26 while pins.txt says 26.15.1. CI checks the running Node against its own pin, but nothing compares the pins with each other
- Note: AC-04 and AC-05 come from the 2026-12-17 scope comment, not the body. The original three criteria are met.

#### [machinery#2570](https://github.com/agentic-machinery/machinery/issues/2570) CTO seat: run in Codex on gpt-6.3-astra with full Claude/Codex handoff compatibility

- Action: **keep open**. PRs: machinery#2604 (merged), machinery#2619 (merged), machinery#2632 (merged), machinery#2679 (merged), machinery#2680 (merged), infra#2064 (merged), lu#13894 (merged).
- Remaining: Publish the capability table (AC-01). Run the round-trip drill and fill its runbook row, checking inbox, live tasks and owner waits (AC-03). In the same Codex session record the idle-wait and owner-question check (AC-06).
- AC-01 **NOT MET** Astra design published, covering every CTO capability row: No capability table (Claude mechanism, Codex mechanism or gap) in either repository or on the issue; #2604 only says design v3 was approved in a private tracker item
- AC-02 **MET** lu-start-cto starts Codex CTO on gpt-6.3-astra at the designed effort; one lease holder: lu_machinery/start-codex-cto.sh and launchers/codex.sh:13-28 (53002737); core.md:38 pins Astra at high; infra#2273 records a real preview "SMOKE OK CTO start codex"
- AC-03 **NOT MET** Round trip Claude to Codex to Claude with nothing lost: The infra driver-keeper runbook has a round-trip drill table whose only row is "pending"; #2688 used simulated providers and #2707 was closed as not planned
- AC-04 **MET** Rules and skill text bind a Codex CTO session, no unexplained Claude-only step: skills/cto/references/codex.md beside claude.md (#2794), core.md:38, model-assignment.md:278 and fleet-comms-coordination.md:189 state the Codex CTO rules
- AC-05 **MET** Each implementation PR approved cross-family with green CI, landed: Recorded evidence: #2604 #2619 #2632 #2679 #2680 and infra#2064 are merged and on main; #2632 records its reviews and the queue repair
- AC-06 **NOT MET** Live Codex CTO session: idle wait and owner question behave as the skill says: Moved here from #2792; no live result recorded on this issue (it has no comments)
- Note: The directed handover the first design used was replaced by one restart service in 3a104a34 (#2842). infra#2069 holds the same round-trip drill.

#### [machinery#2631](https://github.com/agentic-machinery/machinery/issues/2631) [EPIC][epics] Stabilize first: machinery side (overflow 5)

- Action: **keep open**. PRs: machinery#2633 (merged), machinery#2718 (merged), machinery#2740 (merged).
- Remaining: Finish or re-home the 14 open sub-issues. Record the milestone proofs or drop them explicitly. File the two residuals in the comments (false owned-path refusal of placed work, review recorder limits) as their own issues.
- D1 **MET** Root registered for the machinery epics stream: lu_machinery/config/issue_streams.yaml:31 lists 2631 (6292ded0, #2633); pinned by tests/orchestration/test_issue_streams_nested_program.py:87
- D2 **NOT MET** Milestone 1: reliable CTO handoffs, proven by three unattended handoffs in a row: The handover was replaced by one restart service (3a104a34, #2842); #2840 closed with its live proof steps dropped, "not claimed as passed"
- D3 **NOT MET** Milestone 2: under 10% allowance unused at reset in two windows in a row: The verdict landed (#2787 closed, #2793), but no two-window measurement is recorded on #2787 or here
- D4 **NOT MET** Milestone 3: settings change without a release: Group one landed (6ec01230, #2814); #2798 and #2799 are open and their criteria are not met
- D5 **NOT MET** Milestone 4: system grade A: The coordinator view #2801 is closed, but no grade is recorded; the infra 2026-12-19 retro follow-up lists "grade the system" as in progress
- D6 **NOT MET** All linked sub-issues are finished: GitHub sub-issue read: 100 total, 86 closed, 14 open
- Note: No AC list; criteria derived from the milestones. Sub-issues: 14 open, 86 closed. The "current delivery state" text dates from 2026-12-15 and is out of date.

#### [machinery#2779](https://github.com/agentic-machinery/machinery/issues/2779) Fleet: wake webhook-driven external recipients when a delivery is queued for them

- Action: **keep open**. PRs: infra#2128 (merged), infra#2262 (merged).
- Remaining: Record two consecutive daily canary passes from the live host check, and get the design approval recorded after the fact (or waived by the CTO). Then close.
- AC-01 **NOT MET** Design note has council approval recorded before the build: No design note or approval on this issue or on infra#2262, which shipped the mechanism on 2026-12-19
- AC-02 **MET** Queued delivery triggers one authenticated wake, with backoff and dedup by ID; tests: Built in infra, not fleet_comms: ceb4b74 (infra#2262) checks pending deliveries each minute, skips accepted wakes and backs off 120 s; test_bot_gateway.py:105 covers a direct publish
- AC-03 **UNKNOWN** Two daily canaries in a row after deployment show the bot receive check passing: One pass recorded on infra#2126 (2026-12-14), none since infra#2262. Settle: journalctl -u lu-host-verify.service --since "3 days ago" / grep bot_receive
- AC-04 **MET** Exact-head review, green CI, landed, closeout: Recorded evidence: infra#2262 has a cross-family APPROVED verdict (gemini-4-neon-high) at 7ad40564 and merged as ceb4b74
- Note: The infra bot gateway did the work without linking this issue. Only one bot has a webhook; Jean polls by design, so the "at least eggbot and Jean" denominator is out of date.

#### [machinery#2862](https://github.com/agentic-machinery/machinery/issues/2862) [EPIC][epics] Stabilize first: machinery side (overflow 6)

- Action: **keep open**. PRs: machinery#2863 (merged), machinery#3152 (merged).
- Remaining: Finish or re-home the 67 open sub-issues, then close. No registration work is left.
- AC-01 **MET** Registry lists this root, keeps the six earlier ones, intake comment points here: 24c91903 (#2863) registered it; issue_streams.yaml:31 still lists it. The intake comment now points to #3151 because this root is full (485abba3, #3152)
- AC-02 **MET** issue-create without --parent picks this root after the release: Recorded evidence in the body: issue-create --dry-run on 0.1.130, 2026-12-16. Superseded by #3151 since 2026-12-21
- D3 **NOT MET** All linked sub-issues are finished (the issue stays open as the stream root): GitHub sub-issue read: 100 total, 33 closed, 67 open
- Note: Both own criteria are met; D3 is derived from "This issue stays open as the stream root". Sub-issues: 67 open, 33 closed (the dossier listed only the first 50).

#### [machinery#2866](https://github.com/agentic-machinery/machinery/issues/2866) Monitor collector uses 0.9 of a processor instead of 0.25, and far more memory than planned

- Action: **keep open**. PRs: machinery#2869 (merged), machinery#2870 (merged), machinery#2885 (merged), machinery#3083 (merged), machinery#3113 (closed), machinery#3121 (open).
- Remaining: Land #3121, then cut the analytics children (own inventory, model-stats reads, Git subprocesses), and record a 30-minute whole-tree reading on the installed release. #3121 alone leaves 1.41 processors against 0.25.
- AC-01 **MET** Profile names the functions and what holds the memory, with numbers: Recorded evidence: profile of 2026-12-20 in PR #3121, for example trusted telemetry child 41-46 s per run, _load_task_store 8-9 s, report copy of the task records about 1.1 GB
- AC-02 **NOT MET** Shared reads once per cycle; unchanged task files not parsed again: The collector shares one inventory (d5fd8e79, #2870), but #3121 states each analytics child still builds its own, and the shift report parses every file again until #3121 lands
- AC-03 **NOT MET** At most 0.25 of a processor and 1 GB over 30 minutes on the installed release: Recorded: 0.268 parent only on 0.1.132; the whole tree measured 1.44 processors, 3.02 GB peak on main code on 2026-12-20 (#3121)
- AC-04 **NOT MET** Views keep fields and age; a test fails when a job does its own full scan: test_real_jobs_do_not_rescan_or_serve_replaced_task_versions (test_snapshot_collector.py:1126) exists, but it misses the shift report full scan; the test for that is only in #3121
- AC-05 **MET** Waiters released with a typed unavailable when the trusted wave ends; test: d5fd8e79 (#2870); tests/api/test_snapshot_collector.py:1030 test_ending_wave_releases_query_worker_while_loader_is_stalled
- AC-06 **NOT MET** Exact-head review, green CI, landed, closeout: Four PRs landed, but the open work (#3121) is held and unmerged
- Note: The target is far off: about 1.4 processors against 0.25, because the work moved to child processes that the earlier 0.268 reading did not count. The CTO may need to revise the target.

#### [machinery#2881](https://github.com/agentic-machinery/machinery/issues/2881) One fixed address for review requests from outside projects

- Action: **keep open**. PRs: machinery#2882 (merged), infra#2196 (merged).
- Remaining: Activate the staged consumer for the first project, show it answering one real request with no coordinator session open and again after a service restart, and add the single 'waiting, start not confirmed' notice with its test.
- AC-01 **MET** One-page design read by a reviewer of another model family before code: Recorded evidence: issue body, section Design evidence, names the outside-family second read, seven applied changes and the design digest 4ab5526b...
- AC-02 **MET** Only registered projects are served; others get a refusal with the reason: external_reviews.py consume() refuses 'Unauthorized project sender'; test_spoof_or_unregistered_sender_never_selects_contact (71837c5a).
- AC-03 **MET** At most one review per PR head; a repeat gets the existing state: external_reviews.py _review() derives the task ID from repo, PR and SHA and looks it up first; test_restart_cannot_drop_waiters_exceed_capacity_or_duplicate...
- AC-04 **MET** A stale head gets an answer naming the current head; nothing starts: _review() replies 'refused. head moved to &lt;sha&gt;'; test_refuse_unreviewable_heads asserts start is not called.
- AC-05 **MET** A failed or verdict-less review is reported to the project and the coordinator: consume() adds coordinator and CTO as recipients on state 'failure'; test_only_proven_failure_retries_and_alerts_are_compact reads all three inboxes.
- AC-06 **NOT MET** Consumer runs with no coordinating session open and restarts after a server restart: The supervised unit is only staged: infra#2196 says to leave the service inactive until cutover, its settings default to empty, and no live or restart run is recorded.
- AC-07 **MET** A second project needs only the settings file: Settings.projects is a map in external_reviews.py; the test fixture serves two projects (ink, dye) from settings alone.
- AC-08 **NOT MET** Approved head, green CI, merged, installed, one real request answered end to end: Code merged with approvals on both heads and in release 0.1.132, but no activation and no real request is recorded.
- P3 follow-up **NOT MET** One 'Waiting - start not confirmed' notice for an unconfirmed launch: No such notice in external_reviews.py or the runner on main: an unconfirmed launch raises and leaves the lease, with no message to the project.
- Note: Code for AC-02 to AC-05 and AC-07 is on main in both repositories; what is missing is the cutover, the live proof and the P3 notice.

#### [machinery#2886](https://github.com/agentic-machinery/machinery/issues/2886) Monitor: a coordinator page with goal, team, results and blockers

- Action: **keep open**. PRs: machinery#2889 (merged), machinery#2890 (merged), machinery#2887 (closed).
- Remaining: Add account, start, planned end and 24 h token use to the API; then build the Coordinators page (menu entry, cards, detail with earlier turns, waits, 24 h results, hourly report with age), shorten the brief panel to one line each, and record the live comparison with the task records.
- AC-01 **NOT MET** API: name, model, account, start, planned end, last output, goal and full worker rows; counts match: session_streams_router.py coordinator rows serve name, model, goal, team and last report, but no account label, start or planned end; no comparison with the task records is recorded.
- AC-02 **NOT MET** Last 24 h: merged PRs, finished and failed jobs per coordinator across a change of turn: Done in the API (results_24h, session_streams_router.py:574; succession tests at test_session_streams_api.py:483 and :693), but no dashboard reads results_24h.
- AC-03 **NOT MET** What it waits for, since when and on whom; missing shows unknown: Done in the API ('waits' with on, since, source and waits_state), but no dashboard uses it; the brief panel only prints Blocker and Needs text.
- AC-04 **NOT MET** Tokens per coordinator in 24 h with the share of jobs that report none: git grep usage_24h in lu_machinery/api finds only the AI accounts page; the 2026-12-17 comment records this as deferred.
- AC-05 **MET** Private repositories stay private in public responses, shown by a test: tests/api/test_session_streams_api.py:645 test_public_coordinators_only_expose_name_and_live_resting_with_synthetic_confidential_input (67893c94).
- AC-06 **NOT MET** Page works at both widths and modes, by keyboard, under one second: There is no coordinators page in lu_machinery/api/dashboards/; only the old folded table in index.html:68.
- AC-07 **NOT MET** Hourly report on the page with its age, waking no other seat: No page. The folded brief panel shows only the report's time stamp; routine reports are filed without waking the seat since #2912.
- AC-08 **NOT MET** Approval and green checks for each PR; live result compared after release: API PRs #2889 and #2890 were approved with green CI Gate, but the page PR and the live comparison do not exist.
- Note: API part landed in 0.1.132/0.1.133 and includes the criteria of #2811 and #2812 (closed into this one). The comment of 2026-12-17 lists three deferred API facts; none has landed since.

#### [machinery#2897](https://github.com/agentic-machinery/machinery/issues/2897) Errors and warnings: decided within a day, without an endless spiral

- Action: **keep open**. PRs: machinery#2901 (merged), machinery#2902 (merged), machinery#2947 (merged), machinery#3069 (merged), machinery#3070 (merged), machinery#3126 (merged), infra#2232 (merged), infra#2238 (merged), lu#14048 (merged), lu#14063 (merged), lu#14065 (merged).
- Remaining: Check the 9 alerts and 2 notes on the live Monitor; put the 15 rules on one docs page (absorbing 'Improving from the report') and link it from the coordinator and CTO skills; bring open known issues into the signals ledger with one real accepted entry; list regular work without a silence alarm; fix the slow-nightly run and its failure notice; send the learner-report proposal; record the 14-day counts.
- AC-01 **UNKNOWN** Each of the 9 alerts and 2 notes has a recorded decision, and repaired ones no longer show: Decisions are recorded in the issue table, but it says closing needs a check on the running Monitor. Settle: curl -s http://127.0.0.1:8765/api/ops/v1/alerts and compare with the table.
- AC-02 **MET** Really failed work shown apart from waiting and planned endings; test fails if a full queue counts: Telemetry page (5ed588ac, #2819) splits failed, refused and cancelled; test_telemetry_query_api.py:2158 asserts 3 failed with 4 refused tries, three of them admission_capacity.
- AC-03 **NOT MET** One readable list of known bugs with the five facts; quiet below its limit, shown on a real entry: signals accept/reopen exists (lu_machinery/signals/ledger.py:607, 8bc2fd29), but no real entry is recorded, no page shows the list, and the known-issue label was not taken over.
- AC-04 **NOT MET** The rules stand on one page that the coordinator and seat skills point to: The 15 rules exist only in this issue; git grep finds no page with them, and agent-telemetry.md:257 'Improving from the report' is still a separate section.
- AC-05 **NOT MET** After 14 days: counts of new, fixed, deleted, accepted and oldest undecided entry, seen by owner: No counts recorded; 14 days from 2026-12-17 end on 2026-12-31.
- Note: Slice 1 of signal handling (#3112, #3126) gives the mechanism for rules 4, 5 and 12, not the rules page or the decisions. The slow-nightly runs named in the issue still fail: 6 of 6 scheduled runs from 16 to 21 December ended in failure.

#### [machinery#2908](https://github.com/agentic-machinery/machinery/issues/2908) Dispatcher: hand the sealed result of one task to another task by name

- Action: **keep open**. PRs: machinery#2916 (merged), machinery#2930 (merged).
- Remaining: Record one successful live stage-result (a coordinator staging its own child's result): matching digest and mode 0400. Then close.
- AC-01 **MET** Wrong digest, wrong nonce or unfinished task is refused with a typed reason; tested: task_inputs.py raises run_nonce_mismatch, source_task_unfinished and result_digest_mismatch; test_task_inputs.py:121.
- AC-02 **MET** A caller that is neither the seat nor the starter of the source is refused: task_inputs.py check_source_authorization (caller_not_source_starter); test_task_inputs.py:208.
- AC-03 **MET** Existing limits on size, links and credential paths hold on the new way: tests/dispatcher/test_task_inputs.py:308 test_size_link_credential_checkout_and_count_limits_hold.
- AC-04 **MET** Doing the same step twice changes nothing and succeeds: test_task_inputs.py:418 test_stage_result_idempotency_and_target_guards; status 'unchanged' on repeat.
- AC-05 **MET** Exact-head approval, green CI, merge queue, closeout OK: PR #2916 (head cbf87de4) and repair #2930 (head 27c28543): both APPROVED by claude-opus-5-5 with CI Gate success, branches gone, released in 0.1.135 and 0.1.136.
- Live transfer **UNKNOWN** One standalone stage-result into an eligible running task, digest matching, read-only: The 2026-12-17 comment names this as the last acceptance step; no later record found. Settle: dispatch stage-result &lt;child&gt; --run-nonce &lt;nonce&gt; --to &lt;live-task&gt;, then compare digest and mode 0400.
- Note: --input-from-task already has a recorded live success on 0.1.136 (1,784 bytes, matching digest, mode 0400). All five listed ACs are met; the open item comes from the issue's Verify section and last comment.

#### [machinery#2915](https://github.com/agentic-machinery/machinery/issues/2915) Release: advance a cut release by itself until it is ready to install

- Action: **keep open**. PRs: machinery#2917 (merged), machinery#2990 (merged), machinery#3000 (merged), machinery#3001 (merged), machinery#2988 (closed), machinery#3041 (merged).
- Remaining: Find out why the follow-up PR for 0.1.143 was not opened (run release_cut advance and read its state and last message), fix or re-enable it, and see one full release reach 'ready to install' without help. Then close.
- AC-01 **MET** Only a settled, attested review of the present head is recorded; otherwise one stop message: release_advance.py _validate_settled_review_run; tests/test_release_advance.py:651 (stale head, missing attestation, rejection).
- AC-02 **MET** Nothing queued without recorded approval and green checks on the same head; gates are called: queue_pr calls the publisher pr-merge with --match-head; test_release_advance.py:753 and :954.
- AC-03 **MET** The follow-up never starts before the adoption is merged: test_release_advance.py:598; dafd31d4 also makes standalone post-release require the merged adoption commit.
- AC-04 **MET** A restart or two parallel runs produce no second PR, review or message: test_release_advance.py:833 test_ac04_concurrency_lock_and_crash_restart_prevent_duplicate_pr_review_or_message.
- AC-05 **MET** One setting switches it off at the next run; present commands keep working: 'enabled' in release_advance.json; test_release_advance.py:899 kill switch.
- AC-06 **MET** Exact-head approval, green CI, merge queue, closeout OK: #2917, #2990, #3000, #3001: final heads APPROVED, CI Gate success, branches gone; released in 0.1.135, 0.1.139 and 0.1.140.
- Outcome **NOT MET** After the cut a release moves by itself until only the installation is left: 0.1.141 worked (adoption merged 2026-12-20 06:17:00Z, #3038 opened 06:17:56Z). For 0.1.143 adoption merged 2026-12-21 00:02Z, yet no follow-up PR exists and main is still at version 0.1.143.
- Note: All six ACs are met; the gap is live behaviour on the newest release. It may be a deliberate stop or the off switch: that is host state. The evidence-in-brief request of 2026-12-17 landed in #3041; wheel staging is a stated non-goal here.

#### [machinery#2928](https://github.com/agentic-machinery/machinery/issues/2928) Skills: our own catch-up, so that old work is dropped or finished and not forgotten

- Action: **keep open**. PRs: machinery#2934 (merged), machinery#2932 (closed).
- Remaining: AC-05 (a): in the infra stale-PR watch, name every open PR (drafts and holds included) with no push, review or comment for three days and send the sentence given in PR #2934.
- AC-01 **MET** Own skill catch-up, at most 60 lines, own wording, credited: agents_extensions/shared/skills/catch-up/SKILL.md has 55 lines; credit in pstack-provenance.md:8 (5abda0e8).
- AC-02 **MET** DROP only with openable proof; two classes; mandated work never dropped: catch-up/SKILL.md section 2 states both classes, the proof rule and CONTINUE when in doubt.
- AC-03 **MET** CONTINUE uses modernize and ends with four lines: catch-up/SKILL.md section 3 links modernize and gives the four-line form with an example.
- AC-04 **MET** Clean-up only by recorded handle, never by pattern: catch-up/SKILL.md section 2, last paragraph: by recorded handle, never by pattern; other people's files stay.
- AC-05 **NOT MET** Runs without being remembered: (a) stale-PR watch says 'run catch-up'; (b) coordinator takeover: (b) is done: drive-epic/SKILL.md:81 and cto/references/startup.md:99. (a) is missing: the infra stale-PR watch skips drafts and recorded holds, and no catch-up text exists in that repository.
- AC-06 **MET** Morning report: decisions first, at most 100 words, one line of drops: cto/SKILL.md section 'Morning report' has this form, in one place.
- AC-07 **MET** Tried on three real old changes, with results in the PR: Recorded evidence: body of PR #2934 holds results for product PRs 13741, 13740 and 13870 (all CONTINUE).
- Note: The intake drift check (lu_machinery/intake/drift.py, 3 days) also lists stale PRs but leaves out held ones and does not mention catch-up, so it does not satisfy AC-05 (a). The issue names claude-cto as owner of this rest.

#### [machinery#2935](https://github.com/agentic-machinery/machinery/issues/2935) Short, friendly start pages for reviewers, coordinators and all dispatched agents

- Action: **keep open**. PRs: machinery#2937 (merged), machinery#2944 (merged).
- Remaining: Turn the start-pages switch on (or confirm it is on), then record one real review, coordinator and read-only start with start_page set, and one accepted verdict each for code, security and Ukrainian.
- AC-01 **UNKNOWN** A real review, coordinator and read-only start each receive their page; sizes in the PR: Sizes are in #2937/#2944 (about 49 kB to 3-8 kB), but no real start is recorded. Three review records of 2026-12-21 readable here still show rules_seat=core. Settle: read start_page in recent task records.
- AC-02 **MET** Every protected sentence is in the text each role receives; a test fails when one is missing: tests/dispatcher/test_core_delivery.py:400 (reviewer) and :516 (coordinator, worker, research) assert each protected sentence in the launch text.
- AC-03 **UNKNOWN** A review under the new page gives a recordable verdict for code, security and Ukrainian: PR #2937 leaves live verdicts open. Settle: find three recorded verdicts whose task record has start_page=reviewer, one per review kind.
- AC-04 **MET** One switch brings the old start back without a release: rules_core.start_pages_enabled() reads one 'start-pages' file; test_core_delivery.py:479 restores the old start after removing it.
- AC-05 **MET** Records show which start text a run had: rules_seat, start_page and start_page_sha256 are stored per task (start-map.md 'Reviewer rollout'); asserted in test_core_delivery.py:400 and :516.
- AC-06 **MET** Approval from another company's model, green CI Gate, landed, closeout: #2937 head f033e9fa and #2944 head 2b6d6ab5: APPROVED by claude-opus-5-5 (author OpenAI), CI Gate success, branches gone, released in 0.1.137.
- Note: The code is finished; only the rollout and live proof are open. The records readable here suggest the switch was still off on 2026-12-21, at least for those runs. #2944 also carries a P3 wording note on who may close issues.

#### [machinery#2939](https://github.com/agentic-machinery/machinery/issues/2939) Owner questions with a link to the page in the list

- Action: **keep open**. PRs: machinery#2976 (merged).
- Remaining: Read the owner-waits list on the live Monitor; if any open ask names a page without a link, add it with owner-wait link; then close.
- AC-01 **MET** owner-wait add takes links; an ask naming a page without a link is refused, with a test: driver_tracker.py: --link and OWNER_WAIT_LINK_REQUIRED; tests/test_driver_tracker.py:668 test_owner_wait_add_refuses_page_reference_without_link (b69ca05d).
- AC-02 **MET** The Monitor's waiting list shows the links on phone and desktop: machinery.js renders the links and machinery.css gives 44 px touch targets at 640 px and below; tests/api/test_journal_router.py:1199 checks the rendered links.
- AC-03 **UNKNOWN** The open asks at rollout get their links filled in: The asks live in the driver-state store and no record of the fill-in was found. Settle: curl -s http://127.0.0.1:8765/api/state/owner-waits/v1 and check that each ask naming a page has links.
- AC-04 **MET** Exact-head approval, green CI, landed, deployed, closeout: PR #2976 head 510626b7: APPROVED (claude-opus-5-5), CI Gate success, branch gone; released in 0.1.138, and the product adopted 0.1.143 (which contains it) on 2026-12-21.
- Note: The issue's Verify step (one real ask opened from the list on a phone) has no record either; it can be done in the same check.

#### [machinery#2940](https://github.com/agentic-machinery/machinery/issues/2940) Dispatcher: let coordinators run on a non-default AGY account (Neon on b)

- Action: **keep open**. PRs: machinery#2957 (merged), machinery#3026 (merged).
- Remaining: Record one dry run and one short real Neon orchestrator turn on account b that starts, reports and settles (or cite an existing one from the task records), then close.
- D1 **MET** Test: an orchestrator dispatch on b is admitted and sees only b's login (failed before): tests/dispatcher/test_orchestrator_mode.py test_pinned_neon_turn_cannot_run_or_bill_as_the_other_account (7bd43302); PR #2957 reproduced agy_account_mode_unsupported on the base.
- D2 **UNKNOWN** Live dry run picks b for a turn; one short real turn on b starts, reports and settles: PR #2957 used no real coordinator and left installed acceptance to the CTO; no live turn is recorded. Settle: check task records for a finished orchestrator turn with agy_account b.
- D3 **MET** No other account's login is copied or exposed; review/write sandbox rules for b unchanged: tests/dispatcher/test_agy_accounts.py:286 and :314 (no opt-in by pace or config, account gates hold); the orchestrator test checks that the other login is hidden.
- Note: The issue has no AC IDs, so D1 to D3 follow its three acceptance bullets. #3026 later repaired child launches and refused starts for b turns, which suggests real use, but it also calls the live provider turn a separate check.

#### [machinery#2949](https://github.com/agentic-machinery/machinery/issues/2949) Projects page: goal, done, in progress, blocked and pace for KubeDojo from one feed

- Action: **keep open**. PRs: machinery#3099 (merged), machinery#3105 (open).
- Remaining: Merge #3105 (closes AC-05 and AC-08), then check /projects on an installed release that has it against GitHub counts and record the result.
- AC-01 **MET** project-status.v1 record for KubeDojo with goal, done, in progress, blocked, pace: lu_machinery/api/project_status.py:23,206 from 124be3a0; route contract at api/route_contracts.py:750
- AC-01b **MET** Done counts issues only, from the already scheduled GraphQL read: test_goal_status_counts_issues_only_from_the_reads_already_made (tests/api/test_milestones_router.py:1626)
- AC-02 **MET** Goal selection rules with tests for zero, two, empty and incomplete: project_status.py:104-107; test_goal_is_named_only_when_exactly_one_milestone_states_it (test_milestones_router.py:1658)
- AC-03 **MET** Blocked follows planning rules; unknown when coverage is not established: test_blocked_is_unknown_unless_every_goal_issue_is_settled (test_milestones_router.py:1672)
- AC-04 **MET** Pace over 14 completed UTC days in two halves; tests: test_pace_counts_this_goals_issues_on_completed_utc_days (test_milestones_router.py:1689)
- AC-05 **NOT MET** Stale readings never shown as current, on server and on an open aging page: Expiry tests exist (:1737, :1790), but the page clock on main still trusts the Date header (projects.html:428); the F1 fix is only in open #3105
- AC-06 **MET** In progress reuses the cache-only aggregation; checked independently: Recorded evidence in the issue body: open PR count equal to GitHub at proof time; code in project_status.py (124be3a0)
- AC-07 **MET** Default milestones and planning responses unchanged; private rows expose nothing new: test_goal_status_adds_nothing_to_default_or_private_rows (test_milestones_router.py:1713)
- AC-08 **NOT MET** No new GitHub request per refresh, before and after: Issue body records 330 s instead of 360 s between reads on main; the fix (F6) is only in open #3105
- AC-09 **MET** 320, 390, 1366 px in both themes: no sideways scroll, readable without colour: Recorded evidence: Chrome check at the three widths, light and dark, in the issue body
- AC-10 **NOT MET** Live counts match GitHub; approved, green, landed; verified on the released version: Counts recorded and #3099 landed, but no check on a release is recorded. v0.1.143 now contains 124be3a0, so it can be done
- Note: #3105 is mergeable (CLEAN) with a green CI Gate; the merge queue ejected it twice on a shard time limit, not a failing test.

#### [machinery#2952](https://github.com/agentic-machinery/machinery/issues/2952) Coordinator turns hand off near 200,000 context tokens

- Action: **keep open**. PRs: machinery#2966 (merged), machinery#3013 (merged).
- Remaining: Update AC-01 to the shipped 200K Codex / 400K Claude and AGY boundaries (or restore 200K), then record live evidence of a crossing and a below-threshold control on each of the three routes.
- AC-01 **NOT MET** About 200,000-token boundary on all three harnesses; real occupancy; bad samples unknown: Measuring and unknown handling landed, but context_profiles.yaml is 200000 only for Codex; Claude and AGY are 400000 since 6b8dac32 (lines 70, 86)
- AC-02 **MET** Below/unverified never starts a turn; one handoff per crossing; children kept; unique claim: test_orchestrator_control.py:454,484,509,602; successor lease fencing test_orchestrator_mode.py:1111,1204
- AC-03 **NOT MET** Independent evidence on three real coordinator routes incl. control, duplicate, child, no telemetry: Only fixture tests; #2966 body says no live coordinator has crossed the boundary, and no later live proof is recorded on the issue or in docs
- Note: 6b8dac32 says the raise to 400K/460K for Claude and AGY was deliberate (1M windows), but the issue still says 200,000 for all three.

#### [machinery#2960](https://github.com/agentic-machinery/machinery/issues/2960) Admission: start work on real memory use and pressure, per-worker limits, coordinators on both servers

- Action: **keep open**. PRs: infra#2247 (merged), machinery#2972 (merged), machinery#2973 (merged), machinery#2979 (merged), machinery#2987 (merged), machinery#2995 (merged), machinery#3026 (merged), machinery#3057 (open), machinery#3172 (open).
- Remaining: Settle load band (#3057) versus memory-only placement (#3172) and amend AC-P1 to P4 to match; land it; add the queue; write the PSI calibration report; record the before/after proof on both servers.
- AC-01 **NOT MET** Calibration report: 7+ days of PSI shadow data against refusals, peaks and OOMs: No report in docs, reports or comments; docs/runbooks/admission-psi-shadow.md states 20/15 thresholds without the measured comparison
- AC-02 **MET** Book at typical use, refuse on memory PSI, fail closed on unknown or stale: 05c4f827: worker_class_peak_percentile 50.0 and memory_psi 20/15/5 s in admission_limits.json; fail-closed refusals per admission-psi-shadow.md. Calibration is AC-01
- AC-03 **MET** Each worker under its own kernel memory limit; hard gates stay: 6bc3f928: MemoryMax per scope (dispatch_isolation.py:159), caps 8-10 GiB in admission_limits.json, readback before provider start
- AC-04 **MET** Coordinator turns may run on the second server: dispatcher/cli.py:1287 allows AGY account b turns, relay from 11426616 and bb2ec021; the 2026-12-19 issue comment limits the scope to that route
- AC-05 **NOT MET** Proof on both servers after install: before/after concurrency, refusals, no OOM or stall: The verification recipe exists in admission-psi-shadow.md, but no before/after result is recorded anywhere readable
- AC-P5 **NOT MET** Capacity refusal is queued, shown as queued with position, not a failed task: No dispatch queue in lu_machinery/dispatcher or the jobs API; refusals still end the dispatch
- AC-P1 **NOT MET** Placement picks the server with most room in the load band; two-server test: placement.py:place prefers any eligible peer over main (fill-peer-first); band ranking is only in open #3057
- AC-P2 **NOT MET** Above the band everywhere: queue, start when load drops; test: No queue on main; only proposed in open #3057
- AC-P3 **NOT MET** CI runner CPU counts toward server load; test: No runner CPU reading in placement.py; hands_serve.py:144 names the runner slice for its reserve only
- AC-P4 **NOT MET** Sources health and repository filters apply before the band; test: The filters run before scoring in placement.py, but there is no band to apply them before, and no such test
- Note: Open #3172 (memory only, load ranks nothing) and open #3057 (CPU load band and queue) disagree; #3172 also contradicts AC-P1 and AC-P3. AC-P2/P5 overlap #2996.

#### [machinery#2982](https://github.com/agentic-machinery/machinery/issues/2982) Daily brief: weekly pace bars for every subscription account, plus a fast pace endpoint

- Action: **keep open**. PRs: machinery#2999 (merged).
- Remaining: Fix F1 (burn unknown when the reserve or 5-hour window is used up), F4 (even-pace marker after an early reset) and F5 (extra null key), and add coordinator CPU time and peak memory to the shift report.
- AC-01 **MET** Every active account on the brief with bar, projection text and pp/h; unknown never zero: 04906b98: dashboards/index.html pace section; test_daily_brief_pace_bars_render_all_statuses_accessibility_and_staleness (test_pace_endpoint.py:1014)
- AC-02 **MET** Projection matches routing-budget; tests for three classes and unknown burn: test_pace_projection_matches_routing_budget_and_classifies_all_statuses (tests/api/test_pace_endpoint.py:174)
- AC-03 **MET** Compact endpoint under 300 ms warm with the listed fields: test_pace_endpoint.py:282; recorded evidence in #2999: median 6.72 ms, max 41.82 ms over 10 warm requests
- AC-04 **UNKNOWN** Screenshots sent to claude-cto before merge: #2999 records captures at 1440x900 and 390x844 and the hold label was removed before merge, but the sending is not recorded. Settle: read claude-cto messages about #2999
- AC-05 **MET** Exact-head cross-family APPROVE, green CI Gate, landed: claude-opus-5-5 APPROVED f120956c, CI Gate SUCCESS, merged as 04906b98
- added **NOT MET** Follow-ups added in comments: F1, F4, F5, coordinator CPU time and peak memory: F1: cto_reserve returns before burn (subscriptions.py:1701); F4: state_router.py:4369-4376; F5: pool_burn_attribution.py:632; no CPU or memory in coordinator_shift_report.py
- Note: The issue is delivered apart from the queued follow-ups; the residual policy says leftovers go to #2862, so moving them there and closing is also possible.

#### [machinery#3003](https://github.com/agentic-machinery/machinery/issues/3003) Ukrainian review recorder refuses tool-backed claims (claim_not_in_captured_output)

- Action: **keep open**. PRs: machinery#3058 (closed), machinery#3074 (closed), machinery#3102 (closed), machinery#3130 (merged), machinery#3139 (merged).
- Remaining: Decide F14 (literal-excerpt matcher): fix it, accept it with a reason, or move it to its own issue; then close.
- AC-01 **MET** Matcher accepts claims found in the captured Sources output; test from rev5e reply: ef3efe7d: test_rev5e_prose_restating_its_own_sources_results_is_matched_against_its_relay_capture in tests/test_record_cf_verdict.py
- AC-02 **MET** Code, CI and count prose is kept out of language-claim matching; test: ef3efe7d: test_code_and_ci_sentences_beside_a_language_claim_are_not_language_claims; rule in review-loop/references/ukrainian.md
- AC-03 **MET** Pending status states the right number of missing approvals; google-only test: ef3efe7d: test_code_approval_of_google_authored_learner_content_counts_one_missing_seat_not_two
- F14 **NOT MET** Residual the issue body tracks here: literal-excerpt matcher finding from #3102: Body: F14 remains open and its disposition is tracked here. #3130 left the literal route as it was on main; no later commit touches it and no other issue holds it
- Note: All three ACs are met; only the F14 residual keeps it open. The original learner PR #14081 closed unmerged.

#### [machinery#3018](https://github.com/agentic-machinery/machinery/issues/3018) API adoption (4/4): audit 76 product-contributed Monitor OpenAPI paths

- Action: **keep open**. PRs: machinery#3104 (merged).
- Remaining: Add file:line citations and an owned-path split for the gap, dead and duplicate rows of the inventory (and the core.md rows #3078 passes on), post the link here and close; or fold the rest into #3081.
- AC-01 **MET** All 76 product-contributed OpenAPI paths classified, none unchecked: docs/research/2026-12-20-api-ui-inventory.md section 3 (6fbe0666) lists 78 product operations; all 78 mounted routes in scripts/project_api match a row (script check)
- AC-02 **NOT MET** Gaps and dead or duplicate routes have file and line citations and an owned-path split: The inventory names reader files but has almost no line numbers (1 file:line match), and section 6 gives an order, not a split by owned paths
- AC-03 **NOT MET** Report verified and delivered to the Machinery coordinator and claude-cto: The inventory was written for #3081 and does not name #3018; no delivery is recorded on this issue, which has no comments
- Note: Work done under #3081 without a link here. It uses move/keep/drop with live results instead of the four classes, which carries the same information.

#### [machinery#3019](https://github.com/agentic-machinery/machinery/issues/3019) CLI release watch: daily 05:30 UTC notes fetcher, Haiku impact triage, and news-store intake (agy, claude, codex)

- Action: **keep open**. PRs: machinery#3025 (merged), machinery#3043 (merged), infra#2271 (merged).
- Remaining: Confirm one timer run stored items; then do or drop the comment addenda not covered by #3014 and #3098: release feeds for the wider stack, the baseline with file:line citations, and the week-1 Helium log.
- AC-01 **MET** Code fetches new notes for agy, claude, codex plus pinned and installed versions: lu_machinery/intake/cli_watch.py (109b07ca) with specs from stack_pins.yaml via cli_health; test_cli_watch_daily_and_baseline_event_keys_for_all_tracked_clis
- AC-02 **MET** Bounded model classifies only new notes: one line, impact, pin advice: intake/triage.py: impact, one_line_summary, suggested_action on unseen items; Helium first, Haiku fallback, as the 2026-12-19 comment changed it
- AC-03 **MET** Stored idempotently per CLI and version; HIGH alerts claude-cto; tests: Key cli:&lt;cli&gt;:&lt;version&gt;; test_persist_idempotent_via_news_cli_shim_and_direct_seam, test_cto_alert_fires_once_for_high_impact_and_stays_silent_otherwise
- AC-04 **MET** 05:30 UTC user timer in IaC; reviewed, green, merged: infra 3c54298 role daily_intake (OnCalendar 05:30 UTC); #3025 APPROVED by claude-opus-5-5 at 089d9dc8, merged as 109b07ca
- AC-05 **MET** KEV and the Codex feed read within the cap; test per failure class: 78952e41: test_codex_oversized_release_list_does_not_hide_stable_versions_behind_alphas, test_kev_blocked_primary_and_oversized_mirror_never_report_clean
- AC-06 **MET** Kubernetes blog, CNCF and Linux Foundation feeds, filtered, tested: 78952e41: intake/kubedojo.py:_collect_announcements; test_kubedojo_missing_announcements_and_unrelated_news_do_not_pollute_daily_watch
- live **UNKNOWN** Remaining scope: a scheduled run stores its items: First run stored 0 of 44; a later change adds the missing setting. Settle: check the daily intake run status and GET /api/news?limit=20
- addenda **NOT MET** Scope added in comments: stack release feeds, journal events, KubeDojo issues, Helium week: Collectors fetch 4 CLIs, not Node, Python or PostgreSQL releases (stack_inventory.py only maps names); no journal writes; the timer runs without --qualify-helium
- Note: Listed ACs are met. Two addenda have their own issues: journal events #3014, KubeDojo update issues #3098. #2943 covers OpenCode and version drift.

#### [machinery#3021](https://github.com/agentic-machinery/machinery/issues/3021) Observability (OTLP 1/2): IaC Grafana Tempo store, Alloy OTLP receivers, Grafana links, and stall alert

- Action: **keep open**. PRs: infra#2274 (merged), infra#2259 (closed), machinery#3085 (merged).
- Remaining: Apply the role on both hosts, install a release with #3085 and set its exporter endpoint, record one live trace seen in Grafana, then set obs_tempo_traces_expected to true.
- AC-01 **UNKNOWN** Tempo on loopback with retention and disk budget; Alloy receivers forward to it: The configuration is merged in the private repository (9c9485b). Running state is not recorded. Settle: the smoke trace in the observability runbook there
- AC-02 **MET** Grafana Tempo datasource with links to logs and metrics: 9c9485b: observability_grafana/templates/datasources.yml.j2:18,30 (tracesToMetrics, tracesToLogsV2); tests/test_observability_grafana_iac.py:476-480
- AC-03 **NOT MET** Stall alert tested; reviewed, green; applied with a live trace visible in Grafana: Alert tests exist and gpt-6.2-sol approved 7292aa28, but obs_tempo_traces_expected is still false (tempo defaults/main.yaml:40) and no applied live trace is recorded
- Note: The author was Opus, so the review came from another family than AC-03 names. The emitter (#3085) merged after v0.1.143, so task traces need the next release.

#### [machinery#3022](https://github.com/agentic-machinery/machinery/issues/3022) Observability (OTLP 2/2): end-to-end task, review, Fleet Comms, and CI OpenTelemetry tracing

- Action: **keep open**. PRs: machinery#3085 (merged), machinery#3056 (closed), machinery#3068 (closed), machinery#3052 (merged).
- Remaining: Add PR-create, enqueue and closeout spans, trace ids in Fleet messages and PR bodies, CI job spans, and the F14/F15 parser fixes; then release, and record one end-to-end trace in Grafana.
- AC-01 **NOT MET** One trace per task from brief to closeout: telemetry/otlp.py (0ac26882) has task, admission, placement, run, settle, review, CI and merge-group spans; no PR-create, enqueue or closeout span, and merge-group results are not fed (#3129)
- AC-02 **NOT MET** trace_id in task records, Fleet messages and PR bodies; CI exports job spans: Task records and CI results carry it; no trace_id in fleet_comms messages or lu_machinery/publish, and no OTLP export in .github
- AC-03 **MET** Unreachable receiver is a silent no-op; tests: 0ac26882: 1 s timeout, loopback only, tests/telemetry/test_otlp_export.py covers refused, hung, 503, slow and redirect cases per #3085
- AC-04 **NOT MET** Opus 5.5 APPROVE, green CI Gate, live end-to-end trace in Grafana: gpt-6.2-sol approved 72600dcc and it merged, but no live Grafana trace is recorded; v0.1.143 does not contain 0ac26882
- AC-R1 **NOT MET** A test runner skipped by && is not counted as a run: #3085 body: a runner that && skipped still counts as one; tool_usage.py unchanged since 0ac26882
- AC-R2 **NOT MET** An escaped space before # is not read as a comment: telemetry/tool_usage.py:304 treats # after any space as a comment, with no check for a backslash
- Note: The CTO changed the SDK requirement to OTLP/HTTP (#3085 body). Merge-group spans are tracked in #3129.

#### [machinery#3027](https://github.com/agentic-machinery/machinery/issues/3027) Placed read-only tasks on the second server cannot save artifacts or send messages

- Action: **keep open**. PRs: machinery#3029 (merged), machinery#3067 (merged).
- Remaining: Run one placed read-only canary that saves a file and sends a question, record both results here, then close.
- AC-01 **UNKNOWN** A placed read-only canary writes an artifact and the main server reads it after settlement: Code is in v0.1.141+ (e1f51e50, placement.py:1803 promotes artifacts), but no live canary is recorded. Settle: run one placed read-only task and check that its record has artifacts.state=promoted
- AC-02 **UNKNOWN** A placed read-only canary sends an ordinary message to claude-cto and it arrives: Relay path merged (e1f51e50, write_boundary.py:1752); PR #3029 left the live run as a post-release check. Settle: have the same canary publish a question and read it in the claude-cto inbox
- AC-03 **MET** Tests fail when either path is refused again: test_placed_read_only_artifacts_survive_peer_release and test_read_only_question_reaches_coordinator_before_final_delivery (e1f51e50)
- Note: Main fix is #3029, which closed #3028 and never linked this issue. #3067 added read access to saved captures.

#### [machinery#3030](https://github.com/agentic-machinery/machinery/issues/3030) Placed worktrees lack site packages and peer Sources verification needs the tunnel

- Action: **keep open**. PRs: machinery#3031 (merged), machinery#3040 (merged), machinery#3049 (merged), machinery#3050 (merged), machinery#3117 (merged).
- Remaining: Finish infra#2292 (refresh the peer checkout when lockfiles change) and prove one placed site write; release #3117, then record one placed coordinator turn that dispatches, reviews and hands off.
- AC-01 **MET** A placed write worktree has the locked root and site packages: site_deps.py:1330 provision_placed, called at hands_serve.py:956 (efaffe64); live proof on 0.1.141 recorded in the issue body (recorded evidence)
- AC-02 **MET** Peer Sources verification checks the tunneled store and fails when tunnel or selection is wrong: efaffe64 rewrote the check in ops/verify_run.py; PR #3031 records 3 of 3 checks passed and an unavailable endpoint refused (recorded evidence)
- AC-03 **MET** Tests fail on missing site packages or a pass without a real tunneled lookup: test_placed_site_packages_at_provider_start and test_peer_sources_requires_stable_identity_and_live_lookup (efaffe64)
- AC-C1 **NOT MET** A placed coordinator turn starts a worker, records a review and hands off: Code merged in 588bff82 (#3117) with relay tests, but no release tag contains it (latest is v0.1.143) and no live turn is recorded
- AC-C2 **NOT MET** A placed learn-ukrainian write task provisions the site npm dependencies and starts: site_deps.py:1339 still refuses with placed_site_deps_invalid when the peer checkout has older lockfiles; sub-issue infra#2292 is open
- AC-R1 **MET** Read-only placed runs get the same locked packages; a test fails if they are skipped: c6768383 provisions both modes (hands_serve.py:950-958); test_placed_site_packages_at_provider_start has a read-only case
- AC-R2 **MET** A placed takeover can accept ownership of the bound PR, with a test: f158e645; test_takeover_checks_the_live_successor_and_persists_only_on_authority in tests/dispatcher/test_placed_relay.py
- AC-R3 **MET** Placed AGY runs get Sources or are not placed there, with a test: a9bbcf82; test_placed_reader_without_language_marker_gets_sources in tests/dispatcher/test_placed_sources.py
- Note: Five of five linked PRs merged. One open sub-issue (infra#2292). The first three criteria were the original scope and are done.

#### [machinery#3066](https://github.com/agentic-machinery/machinery/issues/3066) Release train tracker: one standing issue for every cut, install and adoption

- Action: **keep open**. PRs: machinery#3063 (merged).
- Remaining: Add one line each for 0.1.142 (withdrawn) and 0.1.143 to the body, and make the release tool or its checklist add the line for every later release.
- AC-01 **MET** fleet_repos.yaml release_issue points here; #1705 can close: lu_machinery/config/fleet_repos.yaml:134 and :217 name machinery#3066 (bc83b5db). #1705 is still open but no longer needed as tracker
- AC-02 **NOT MET** Each release posts version, install proof on both servers and adoption verdict here: v0.1.142 (withdrawn) and v0.1.143 were published on 20 Dec after this issue opened; the body has no release line and there are no comments
- Note: Standing tracker: it stays open by design while fleet_repos.yaml points at it, because the release tool refuses a closed tracking issue.

#### [machinery#3073](https://github.com/agentic-machinery/machinery/issues/3073) Tool readiness check: daily measured tool test for every role on both servers

- Action: **keep open**. PRs: machinery#3140 (merged), machinery#3087 (closed).
- Remaining: Release the runner, enable the timer through infra and record one full run on both servers; decide how the coordinator role is measured; build the per-role usage and missing-tool counts (AC-03).
- AC-01 **NOT MET** A scheduled job on each server runs a real task per family and role and tests each tool: Runner, config and timer are on main (4410eb88) but in no release tag, no schedule for it exists in machinery-infra, and tool_readiness.yaml:26 lists the coordinator as unmeasured
- AC-02 **MET** Results stored with history, served by an endpoint and panel with change since last run: ops_router.py:1163 serves /api/ops/v1/tool-readiness from append-only runs; panel in dashboards/index.html:1047; tests/api/test_tool_readiness_route.py
- AC-03 **NOT MET** Telemetry counts per role how often each tool is used and how often one is reported missing: 0ac26882 exports tool usage per task only; nothing on main counts per role or counts reports of a missing tool
- AC-04 **MET** A failing cell opens or updates an owned case and clears when it passes: ops/tool_readiness.py:436 replay opens and closes cases with an owner notice; mapped in config/signals.yaml:419; tests in tests/ops/test_tool_readiness.py
- AC-05 **MET** A weekly table for the retro from stored results: ops/tool_readiness.py:532 weekly and :553 weekly_markdown, command "tool_readiness weekly" (4410eb88)
- Note: PR #3140 itself says AC-03 and activation remain. The dry-run race it can hit is tracked in #3132.

#### [machinery#3080](https://github.com/agentic-machinery/machinery/issues/3080) Server disk retention: task records, temp folders and stale branches cleaned by code

- Action: **keep open**. PRs: machinery#3106 (merged), machinery#3092 (closed), machinery#3090 (open).
- Remaining: Update the two host units in infra (all four repos, report-only ownerless sweep), close or finish rival PR #3090, then record disk use below 80% for 7 days. AC-01 is done in #3095.
- AC-01 **NOT MET** Records older than N days go into compressed monthly archives; readers still find them: No packing code on main; task_log_retention.py deletes settled records after at least 30 days. Moved to #3095 by a CTO ruling
- AC-02 **NOT MET** Settled task scratch is removed; ownerless folders over 7 days are reported, then removed: Code merged (0a25ff76), narrowed to report-only for ownerless folders by the CTO, but the host copy of the sweep unit still lacks the new report-only step
- AC-03 **NOT MET** branch_sweep on a timer for all four repos; the "ambiguous" failure fixed: The ambiguous failure is fixed (0a25ff76, branch_sweep.py), but the host copy of the cleanup unit does not pass --fleet-repos, so it does not cover all four
- AC-04 **MET** Disk alert at 80% and 85% naming the largest growing directories: disk_watermark_alert.py:41 adds the 80% level and names the three fastest-growing categories (0a25ff76, in v0.1.143)
- AC-05 **MET** A dry-run report before the first apply, reviewed by the CTO: PR #3106 lists the dry-run results reported to the CTO, who then narrowed AC-02 (recorded evidence)
- AC-06 **MET** Never delete a task deliverable that is not published; keep and report it: task_log_retention.py:867 holds every non-empty artifacts folder as task_deliverable, with its size in the receipt (0a25ff76)
- Note: Overlaps with the newer #3169 (scheduled retention on both servers, target below 70%, alert when it stops). Consider moving the infra remainder and the disk target there.

#### [machinery#3091](https://github.com/agentic-machinery/machinery/issues/3091) CTO seat: unread worker mail always wakes the session; idle seat alerts the owner

- Action: **keep open**. PRs: machinery#3116 (merged), machinery#3136 (merged), machinery#3133 (closed).
- Remaining: Release #3116 and #3136, run and record the drill, and open a follow-up issue for the owner alert that #3112 left out (AC-03).
- AC-01 **MET** The CTO session cannot end a turn without an armed inbox wake; tested: driver_state.py:949 checks seat_wait_armed (seat_wait.py:773) in the Stop hook (c6085801); tests/test_driver_state_stop_hook.py
- AC-02 **MET** The idle-seat signal wakes the session through the launcher nudge path: 85c762d1: ops/context_guard.py types a wake line into the idle lead pane after two ticks with unread mail (_lead_inbox_wake, line 1037)
- AC-03 **NOT MET** Idle with unread mail over 20 minutes alerts the owner: Moved to #3112, which closed without it: its body says the detector for this state is still to be wired as follow-up, and no detector on main reads the inbox_wake state
- AC-04 **NOT MET** A drill: stop the wake, send a message, observe wake or alert in time: Both PRs say the drill runs after merge; no result is recorded, and neither merge is in a release tag yet (latest v0.1.143)
- Note: The owner alert fell between two issues: moved from here to #3112, and #3112 closed with it only proposed.

#### [machinery#3103](https://github.com/agentic-machinery/machinery/issues/3103) Route dispatches by job kind to the most unspent eligible pool

- Action: **keep open**. PRs: machinery#3115 (closed), machinery#3127 (merged), machinery#3147 (merged), machinery#3159 (merged), machinery#3097 (merged).
- Remaining: Build the enforcement slice (AC-03, EN-01..EN-03): the dispatcher picks the model from --job-kind and requires --model-reason for a pin. Add the job kind x model report to the Monitor (AC-04). Point core.md, the CTO brief and KubeDojo AGENTS.md to the table (AC-06).
- AC-01 **MET** Approved table encoded as data with per-row limits and a never-list: lu_machinery/config/job_routing.yaml has 18 job kinds, tiers, modes and a never list (229d1905, #3159); Fable is left out as the routing decisions in the issue body require
- AC-02 **MET** Pool rules are data; a pool-limited model returns when its pool is on pace: job_routing.yaml pool_limits limits Astra while over_pace; tests/dispatcher/test_job_routing.py:98 proves the return. It affects only the shadow comparison so far
- AC-03 **NOT MET** --job-kind picks the model on the pool furthest behind pace; --model needs --model-reason: dispatcher/cli.py:206 labels the shadow comparison only and still needs --agent and --model; job_routing.py:184 shadow_only=True; --model-reason is optional (cli.py:212)
- AC-04 **NOT MET** Report per job kind x model: dispatches and first-review pass rate, on the Monitor: No reader of job_shadow outside dispatcher/store.py and job_routing.py; the model-stats API and page have no job-kind view. It was only in closed PR #3115
- AC-05 **MET** Tests for the four defect classes: tests/dispatcher/test_job_routing.py:56 (pool pace), :167 (never list), :196 (own-family review), :98 (pool limit outside its job kinds)
- AC-06 **NOT MET** Core table, model-assignment, CTO brief and KubeDojo AGENTS.md point to the table: Only model-assignment.md:130 names job_routing.yaml; core.md:33 does not, and KubeDojo AGENTS.md:164-170 still names GPT-6.1 models itself
- EN-01 **NOT MET** Same repository and scope policy for every write request, however the model was chosen: No enforcement slice on main after 229d1905; the 2026-12-21 19:27 comment moves this work to a later slice
- EN-02 **NOT MET** Evaluate full job requirements at the starting revision before ranking candidates: Ranking in job_routing.py is an observer and states it never asserts that another provider would pass admission (module docstring)
- EN-03 **NOT MET** Keep the decision and reason through each pre-launch outcome: store.observe_job (store.py:855) records a shadow receipt for refusals too, but there is no enforced routing decision to preserve yet
- Note: Only the shadow trial is merged. Pacing (#3147) is also shadow for every pool in pool_pace.yaml. #3165 AC-02 overlaps AC-03 here.

#### [machinery#3110](https://github.com/agentic-machinery/machinery/issues/3110) KubeDojo coordinator slots for Gemini Neon and GPT Sol (gemini-kube-dojo, codex-kube-dojo)

- Action: **keep open**. PRs: machinery#3120 (merged).
- Remaining: After a release containing ed8fa08d is installed, the CTO seat runs dispatch --mode orchestrator --stream epic:13636 --dry-run for agy/gemini-4-neon-high and codex/gpt-6.2-sol, records both results, then closes.
- AC-01 **MET** Both slots registered with every touchpoint; claude-kube-dojo unchanged: area_assignments.yaml:128-130 lists the three slots; terminal_abandon_succession.yaml:111-116 has the epic:13636 row (ed8fa08d)
- AC-02 **MET** Dry-run dispatch for epic:13636 admitted on AGY Neon and Codex Sol, with a test: tests/dispatcher/test_orchestrator_mode.py test_kube_dojo_dry_run_admits_each_routed_coordinator_provider_on_a_free_stream_only (ed8fa08d)
- AC-03 **MET** One live coordinator per stream across providers, proven by a test: test_kube_dojo_has_one_live_coordinator_whichever_provider_holds_the_stream in test_orchestrator_mode.py (ed8fa08d)
- AC-04 **NOT MET** Live dry run on the main server admits both; result recorded in the PR: PR #3120 leaves it open for the CTO after a release; no result on the PR or issue, and ed8fa08d is not in the newest release tag v0.1.143

#### [machinery#3111](https://github.com/agentic-machinery/machinery/issues/3111) Telemetry gaps: unknown lead times up to 20%, unrecorded settlement causes, no source for ejections and rework

- Action: **keep open**. PRs: machinery#3119 (merged).
- Remaining: Give rework_after_merge a recorded source (reverts or follow-up fixes linked to a merged PR) or remove it with a reason; after a release with 03ece270 is installed, check /telemetry in a browser and record the result.
- AC-01 **MET** Cause of unknown lead times fixed; unknown share below 5.7%, with a test: process_report.py _lead_time falls back to the unique opened_prs run (03ece270); recorded evidence in PR #3119: 21 of 466 unknown (4.5%); test in tests/telemetry/test_process_report.py
- AC-02 **MET** Every settled run records its cause; current unknowns explained; a test fails otherwise: worker.py _project_placement sets a typed no_deliverable_reason; the PR explains all 10 unknowns as placed runs; test_placed_no_deliverable_settlements_always_record_settle_cause
- AC-03 **NOT MET** Ejections have a denominator and rework a source, or each is removed with a reason: Ejections removed with a reason (REMOVED_METRICS), but rework_after_merge is still listed in GAPS as no_recorded_source in lu_machinery/telemetry/process_report.py
- AC-04 **NOT MET** The /telemetry page shows the three measures live, checked in a browser: The browser check in PR #3119 used a patched local Monitor and showed rework as no_recorded_source; 03ece270 is not in release v0.1.143

#### [machinery#3151](https://github.com/agentic-machinery/machinery/issues/3151) [EPIC][epics] Stabilize first: machinery side (overflow 7)

- Action: **keep open**. PRs: machinery#3152 (merged).
- Remaining: After a release containing 485abba3 is installed, run issue-create --dry-run without --parent for a machinery issue, confirm it answers #3151 and replace the copied proof. Then leave this issue open as the stream root.
- AC-01 **MET** Registry lists this root and keeps the six earlier ones, with a registry test: issue_streams.yaml machinery epics is [1415, 1532, 1907, 2145, 2425, 2631, 2862, 3151]; tests/orchestration/test_issue_streams_nested_program.py:87 (485abba3)
- AC-02 **NOT MET** After the release, issue-create without --parent picks this root: 485abba3 is not in the newest release tag v0.1.143. The quoted proof is dated 2026-12-16, before this issue existed (2026-12-21), so it belongs to an earlier root
- Note: Stream root that must stay open even when both ACs are met. AC-02 is ticked on evidence copied from an older root. 15 sub-issues: 13 open, 2 closed.

#### [machinery#3165](https://github.com/agentic-machinery/machinery/issues/3165) Account pacing: route each job to the AI account furthest behind its weekly pace

- Action: **keep open**. PRs: machinery#3147 (merged), machinery#3159 (merged).
- Remaining: Add dated promotions and temporary limits to pool_pace.yaml and read them at dispatch; let dispatch choose across providers by pace (same work as #3103 AC-03).
- AC-01 **NOT MET** Limits, resets, dated promotions and credit routes in one config file read at dispatch: pool_pace.yaml holds reset models, credit amounts and routes, but no promotion or end date; the only promo note is a stale comment in agent_budgets.yaml:6
- AC-02 **NOT MET** Dispatch ranks eligible accounts by pace: cli.py:781 ranks only the accounts of the provider the caller named; the comparison across providers is shadow only (job_routing.py:184), and pacing modes are all shadow
- AC-03 **MET** Monitor shows each account pace and flags idle allowance: dashboards/index.html:45 weekly pace section with a leaves_unused state (:291); subscriptions.html:178 lists allowance that will be left unspent
- Note: AC-02 repeats #3103 AC-03. Suggest building it once under #3103 and keeping only the account-facts file here.

### kube-dojo.github.io (5)

#### [kube#2274](https://github.com/kube-dojo/kube-dojo.github.io/issues/2274) [Content upgrade G02] Align factual, editorial, workload and completion standards across writer/reviewer tooling

- Action: **keep open**. PRs: kube#2308 (merged), kube#2314 (merged), kube#2318 (merged), kube#2327 (merged), kube#2422 (merged), kube#2423 (merged), kube#2424 (merged), kube#3718 (merged), kube#3720 (merged), kube#3724 (merged), kube#3726 (merged), kube#3747 (merged), kube#3777 (merged), kube#3778 (merged), kube#3780 (merged), kube#3782 (merged), kube#3783 (merged), kube#3786 (merged), kube#4118 (merged), kube#4121 (merged).
- Remaining: Block or retire v2 merge_one until source acceptance passes; state one module reviewer rule in review-contract.md; fix stale text in curriculum-writer, module-templates, teaching-rewrite and dispatch_388_pilot; finish the pilot: human acceptance share and clarity check.
- AC-01 **NOT MET** Enumerate writer/reviewer/rubric conflicts with locations and reviewed dispositions: Audits in comments plus #2313, #2419, #3744 settled most. Not dispositioned: curriculum-writer/SKILL.md:15, teaching-rewrite.md 600-line floor, dispatch_388_pilot.py:448 density gate, module-templates.md counts.
- AC-02 **MET** Single evidence-backed definition of done; heuristics not called review: docs/content-upgrade/evidence-and-acceptance.md defines separate layers and closure; docs/review-contract.md says counts cannot establish coverage; acceptance guard enforced in CI (8921d1d83, #4121).
- AC-03 **MET** Word-budget or gate changes have rationale, adversarial review and behavior tests: #3744: b276f338b removed the verifier length floor, with recorded cross-family approval on #3777; 53f0b3a97 tests that concise passes and padding earns nothing (test_verify_module.py:356-370).
- AC-04 **MET** No compulsory fictional hooks, games, fact quotas or fabricated evidence in prompts: module-writer.md:63,80,136, v1_pipeline.py:1231-1234 and module-quality.md make stories optional and sourced. Template sample counts remain, but SKILL.md calls them not required quantities.
- AC-05 **NOT MET** No v2 draft reaches final acceptance or publication before claim verification: Acceptance half holds (backfill stays unverified, a6405e4b8). But merge_one in scripts/quality/stages.py still fast-forwards a draft to main and clears its banner with no source-acceptance check.
- CUR-01 **NOT MET** Align Sol, Terra, Sol, independent Opus process with writer/reviewer/book documents: Book flow done (TEAM_WORKFLOW.md, 57d57c056). For modules, review-contract.md:155 requires Opus reviews while its pool section allows any one independent family; ledger rows use Gemini reviews.
- CUR-02 **MET** Resolve the book third-family review requirement by reviewed disposition: 57d57c056 (#3720): TEAM_WORKFLOW.md Roles replaces it with two separate Opus contexts and states this is two-family, not three-family, diversity.
- CUR-03 **MET** Reconcile natural workload and chapter caps with the 5000-word verifier default: Default floor removed (b276f338b); length_attention in verify_module.py only flags both tails; chapter caps enforced in dispatch_chapter_prose.py with tests (bf492a96a).
- CUR-04 **MET** Keep review packets feasible with claim/omission accounting and exact-revision check: Bounded source batches with carry-forward (f611dc2b1, d67b063ac, c1439dd3a). Recorded evidence: 55 pages completed the flow; the networking hub row shows 46/46 supported, 0 omissions.
- CUR-05 **MET** Resolve whether recorded spot reading satisfies the book human gate: 57d57c056: TEAM_WORKFLOW.md Roles and step 8 replace the full human read with editorial direction and recorded spot reading; a pending editor referral still blocks acceptance.
- CUR-06 **MET** Encode user spot reading without a feedback platform or universal human gate: TEAM_WORKFLOW.md step 8: record chapter, revision, sections and date, mark unread material unread; Roles section says a feedback platform or digest is not a gate.
- ED-01 **MET** Editor role in book and module workflows: cuts first, requests only, never rewrites: 17351d583 (#3780): TEAM_WORKFLOW.md step 5a and the editor paragraph in docs/review-contract.md, Teaching coverage section.
- ED-02 **MET** Requested additions need confirmed sources; unconfirmed ones dropped and recorded: 17351d583: TEAM_WORKFLOW.md step 5a and docs/review-contract.md set the Haiku scout, Sol confirm, drop-and-record rule.
- ED-03 **MET** State whether the editor pass is a review of record or uses the review counter: 17351d583: both documents say it is not a review of record and does not consume the whole-page review counter, with the reason.
- ED-04 **MET** Drop 4,000-7,000 word ambition; BLOAT and UNDER-EXPLANATION equally blocking: 17351d583: Word Count Discipline labels are planning information only; both classes require NEEDS_CHANGES in TEAM_WORKFLOW.md step 7 and docs/review-contract.md.
- ED-05 **MET** Spot-read notes become a house style sheet; name where it lives: TEAM_WORKFLOW.md, House style sheet section, is the named home and is linked from docs/review-contract.md. It has no entries yet.
- ED-06 **NOT MET** Editor pilot: cut ratio, share of cuts human accepts, additions, clarity check: Recorded pilot comment (2026-11-02) gives cuts and additions for 5 pages; it has no human acceptance share and no learner-read clarity check, and says the full finding lists were not kept.
- Note: CUR ids are the 2026-10-30 checklist; ED ids are the editorial-pass criteria added in a 2026-11-02 comment (as amended). All 11 sub-issues closed. The body is stale: it still lists the 5000-word floor as unresolved, but #3744 removed it.

#### [kube#2278](https://github.com/kube-dojo/kube-dojo.github.io/issues/2278) [Content upgrade T01] Upgrade every Prerequisites section and beginner route

- Action: **keep open**. PRs: kube#2317 (merged), kube#2320 (merged), kube#2571 (merged), kube#2573 (merged), kube#2575 (merged), kube#2577 (merged), kube#2580 (merged), kube#2581 (merged), kube#2583 (merged), kube#2585 (merged), kube#2587 (merged), kube#2634 (merged), kube#2635 (merged), kube#2689 (merged), kube#2691 (merged), kube#2693 (merged), kube#3535 (merged), kube#3536 (merged), kube#3540 (merged), kube#3545 (merged), kube#3809 (merged), kube#3546 (merged), kube#4643 (closed), kube#4647 (merged), kube#4655 (merged), kube#4660 (merged), kube#4782 (merged).
- Remaining: Modern DevOps 1.3: apply the #4782 editorial notes, run the source round, smoke and lead acceptance, add its Daily pack. Then tick the finished batches, record an independent 51-page reconciliation, and post the closeout with held-out proof on #2272.
- AC-01 **MET** Path-bounded packets for every section; sound pages retained with review evidence: Batches T01-P01..P18 name 51 unique paths, equal to the 51 files under prerequisites/. docs/content-upgrade/page-reviews.json has 50 'retain' rows with reviewer and evidence refs.
- AC-02 **NOT MET** Instructions verified against official manuals and documented environment: 50 of 51 pages have technical_source=pass at current bytes. modern-devops/module-1.3-cicd-pipelines.md has no ledger row; its rewrite d8a494f4 (#4782) has had no source round.
- AC-03 **MET** Essential and optional depth, realistic time guidance, aligned practice: Recorded evidence: 50 pages have editorial_review=pass and lab pass or not_applicable; 1.3 scored 33/40 PASS with 18/18 lab statements in #4782. Module 0.1 now says 90-120 minutes.
- AC-04 **NOT MET** Hubs, next links, EN-to-UK effects checked; all source/lab/editorial gates recorded: All 7 index pages are accepted in page-reviews.json, but Modern DevOps 1.3 has no recorded source, smoke or acceptance gate at its current digest 5f07b36b.
- T01-P00 **MET** Scoped correction of three Kubernetes intro pages: Delivered in #3546; the three pages (cloud-native-101 1.3, kubernetes-basics 1.4 and hub) now have current accepted ledger rows.
- T01-P01..T01-P15 (15) **MET** Full-page batches: Zero to Terminal through Git Deep Dive: build_coverage run on snapshot 470ae8e2: every page in these batches is current, retain and accepted, 0 stale, 0 invalid. Boxes P03-P09, P11, P14, P15 are only unticked.
- T01-P16 **NOT MET** Modern DevOps hub, 1.1, 1.2, 1.3: Hub, 1.1 and 1.2 are accepted; 1.3 is 'receipt: missing' in build_coverage on snapshot 470ae8e2.
- T01-P17..T01-P18 (2) **MET** Modern DevOps 1.4-1.6 and the Prerequisites hub: All four pages are current and accepted in page-reviews.json (bd9a8382, fb0ddaa5, 3cd92abd for 1.4, 1.5, 1.6).
- AC-901 **NOT MET** 11 stale receipts dispositioned; 44/44 modules and 51 pages accepted: Coverage on snapshot 470ae8e2: 0 stale, 0 invalid, health known, but 43/44 modules and 50/51 pages accepted (Modern DevOps 1.3 missing). All 43 accepted modules have a Daily pack.
- AC-902 **NOT MET** Independent reconciliation of the ledger against the full scope: Per-page reviews exist, but no independent whole-track reconciliation is recorded in docs/content-upgrade or in the comments here or on #2272.
- AC-903 **NOT MET** Canonical results, held-out proof and open dispositions linked on #2272: The last #2272 comment (2026-12-18) gives a site total of 54 accepted pages and says work is paused; it links no track closeout and no held-out proof.
- Note: All 17 sub-issues are closed. Only one page of 51 is unaccepted. The issue does not list the 11 stale receipts by path, so that part is judged from the ledger showing 0 stale rows. The body's delivery text (18/51) is out of date. Ukrainian drift is tracked in #2291.

#### [kube#4770](https://github.com/kube-dojo/kube-dojo.github.io/issues/4770) Redirect old KubeDojo URLs and fail the build on broken internal links

- Action: **keep open**. PRs: kube#4774 (closed), kube#4795 (merged), kube#4796 (closed), kube#4797 (merged).
- Remaining: On 2026-12-27 check the /404 visit count in the site analytics, record it on the issue, then close.
- AC-01 **MET** Redirects from every retired URL shape, English and Ukrainian: 085a68a97 (#4795) adds 770 redirects to astro.config.mjs. History audit in kube#4774 (recorded evidence): 436 renamed and 39 deleted docs, 0 unresolved routes.
- AC-02 **MET** Fix the source of /module-9.9-seldon-core and similar links: module-9.9-seldon-core.md:4 now has the full slug; redirects at astro.config.mjs:128 and :131. kube#4774 records 0 slug mismatches and 0 broken links.
- AC-03 **MET** Build-time check that fails on links to missing pages: ddb937b27 (#4797): build-check.yml runs check_site_health.py --dist-only dist after the build; "Astro build" is a required check on main.
- AC-04 **MET** After deploy the old URLs return the right page: Issue comment 2026-12-20 lists ten 200 results. Re-checked 2026-12-22 on the live site: three reported paths, one /uk/ path and the Seldon path redirect correctly.
- DoD **UNKNOWN** 404 visits checked a week after deploy: Due 2026-12-27. Settle by reading the /404 count for 2026-12-20 to 2026-12-27 in the site analytics dashboard.
- Note: All four ACs are met; only the Definition of Done follow-up remains. The last issue comment is out of date: it says #4797 is unmerged. Six part0 short paths are left out because several certifications share them.

#### [kube#4773](https://github.com/kube-dojo/kube-dojo.github.io/issues/4773) Commit the approved Cloud Atlas / Kube Isles design and file its seven build steps

- Action: **keep open**. PRs: kube#4798 (merged), kube#4813 (open).
- Remaining: Record the designated approval of the design document, file the seven card issues under #2272 in order with G1-G6, and close learn-ukrainian #13904 as moved here.
- AC-01 **MET** Prototype and design document committed under docs/design/: 7431ca7a5 (#4798) adds docs/design/design.md (tokens, components, accessibility, budgets, verification commands) and the docs/design/prototype/ pages.
- AC-02 **NOT MET** Seven build steps filed as ordered issues under #2272 with G1-G6: design.md section 11 lists Cards 1-7 and section 10 lists G1-G6, but no card issue exists among issues created since 2026-12-20.
- AC-03 **NOT MET** Designated approval of the reconstructed design recorded before card 1: docs/design/design.md:5 says it "awaits designated approval"; the issue has no comments. The #4798 APPROVE is the code review, not the designated approval.
- Note: learn-ukrainian #13904 is still open. PR #4813 (design v2, preview-only rule) opened after the snapshot; settle it before or together with the approval.

#### [kube#4776](https://github.com/kube-dojo/kube-dojo.github.io/issues/4776) Teach Kubernetes 1.38 in the lessons: impact map, then page upgrades

- Action: **keep open**. PRs: kube#4778 (merged), kube#4806 (merged), kube#4807 (merged), kube#4808 (merged), kube#4809 (merged), kube#4810 (merged), kube#4811 (merged), kube#4812 (merged).
- Remaining: Land #4783-#4787 (22 exam pages), and run the labs that use a learner-supplied cluster against 1.38 or record a pin reason for each.
- AC-01 **MET** Impact map: every affected page with its upstream source line: 543fd9e74 (#4778): docs/content-upgrade/k8s-1.38-impact-map.md maps 31 page rows (M01-M31), each with a pinned changelog line or blog section.
- AC-02 **MET** One card per affected group, on the matching track; exam pages stay on 1.37: Twelve cards #4783-#4794 cover map cards C1-C12 (C1-C5 name #2280 as parent). docs/pins/kubernetes.yaml keeps the exam pin at 1.37.
- AC-03 **UNKNOWN** Labs that break on 1.38 are fixed or pinned with a reason: The map (Labs section) finds no broken lab by reading and gives pin reasons, but says no lab was run on 1.38. Settle: run the labs on a learner-supplied cluster against a 1.38 server.
- outcome **NOT MET** Every lesson 1.38 changes teaches the 1.38 behaviour: Seven cards landed (#4788-#4794). The 22 CKA, CKAD and CKS pages of #4783-#4787 are unchanged: the only cka/ckad/cks commit since the map base is 395838d8b.
- Note: Of the 12 cards, 7 are closed and 5 open. The cards name their track issue only in text; none is linked as a sub-issue. "outcome" is derived from the Outcome and Definition of Done sections.

### learn-ukrainian.github.io (33)

#### [lu#4274](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4274) [EPIC][quality] Core-track quality gate drive board - deterministic A1-B2 clean; llm_qg next

- Action: **keep open**. PRs: lu#4381 (merged), lu#4433 (merged), lu#4972 (merged), lu#5381 (merged), lu#13884 (merged).
- Remaining: Run the deterministic audit on a1-v1, a2, b1 and b2 and record the counts; run the semantic quality sweep or record that the new level plans replace it; finish #13883; rewrite the stale body, then close.
- D1 **UNKNOWN** Published A1-B2 deterministically clean (55/69/94/93 modules, 0 findings): Recorded clean in July 2026. A1 has since moved to a1-v1 and B1 needed fixes (#13854). Settle: scripts/audit/track_deterministic_audit.py --track a1-v1/a2/b1/b2 --format summary --fail-on never
- D2 **NOT MET** #4764 production llm_qg sweep over built modules: Closed citing PR #4766, which only adds a decision note that keeps the sweep active. Only one qg_evidence.json exists under the core levels (b1/aspect-in-imperatives).
- D3 **NOT MET** #4287 Surzhyk spoken-register eval harness: Not built. Closed as not planned 2026-07-28 with a reason (outside the approved benchmark scope), so not remaining work.
- D4 **NOT MET** #4288 Polonism and anglicism eval expansion: Not built. Closed as not planned 2026-07-28 with a reason, so not remaining work.
- D5 **NOT MET** #3723 folder-layout outline-drift policy or sweep: Not done. Closed as not planned 2026-12-16: the drift is invisible to learners and new level plans replace the outlines.
- D6 **MET** #5106 verbatim-gate polish: scripts/audit/verbatim_overlap_gate.py:61 has one SCOPED_CORPUS_WARNING; lines 656-679 count shingles before and after deduplication (#5381).
- D7..D23 (17) **MET** Completed rollout tree: 17 ticked baseline, cleanup and policy issues: Referenced issues closed; fixes on main, for example 96c5982c10 (#4381, B1 leakage) and e7b47c1b04 (#4433, A1 inventory). #4218 was closed as superseded by #4764, not as done.
- DoR (2) **NOT MET** Dependencies cleared; data and access available: Both boxes say "Evidence: pending"; no later comment supplies evidence.
- DOD-01..DOD-07 (7) **NOT MET** Acceptance, merge, QA, docs, cleanup, hygiene and done-check evidence: All seven rows say "Evidence: pending"; no receipt is linked in the issue.
- D24 **NOT MET** Open sub-issue #13883: one ULIF-first stress checker: Only the caching step landed (fd4780b79b, #13884). pyproject.toml:114 still depends on ukrainian-word-stress.
- Note: Standing board without its own AC list; derived from the body. Sub-issues: 1 open (#13883), 13 closed. Two active items (#4287, #4288) and the parked one were closed as not planned. #4764 looks wrongly closed as completed. The level rebuild runs under #7994.

#### [lu#4387](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4387) [EPIC][atlas] Word Atlas + Practice Hub — umbrella drive board

- Action: **keep open**. PRs: lu#5794 (merged), lu#5805 (merged), lu#5901 (merged), lu#6024 (merged), lu#5505 (merged), lu#5721 (merged), lu#6616 (merged), lu#7717 (merged), lu#7874 (merged), lu#9268 (merged), lu#9411 (merged), lu#9372 (merged), lu#9691 (merged), lu#9770 (merged), lu#11510 (merged).
- Remaining: Finish or re-home #8329, #10709, #11943, #12166, #10672 and #8579; tick or strike the 18 stale boxes; if the board is retired, move the atlas-practice stream root to #12166 in scripts/config/issue_streams.yaml.
- A-done (8) **MET** Open lexical layer: ticked plan, inventory, ADR, seed, builder and store items: docs/plans/2026-07-25-atlas-open-lexical-layer.md (b346bdfa1e); 4667b8d3a8 inventory; 61d9e6918b builder; ddf38c1904 durable store. #5790 was closed as replaced by #6022.
- A-6022 **MET** Teacher list rebuilt and admitted to Practice: site/src/data/lexicon-teacher-table-deck.json has 1190 lemma keys; lexicon-teacher-curated-membership.json has 5597 members.
- A-5792 **MET** First gold practice slice from the admitted set: Recorded evidence on #5792: 647 of 674 seed words in the practice index after PR #5979; 27 skips are listed with reasons.
- B-1 (2) **MET** Practice UX waves 1-3 (#4700, #4698): #4700 waves shipped; the A2 synonym exception mechanism is on main (e0019b23be, 0e3f2a42c2).
- B-5502 **MET** Words-of-day density and Daily call to action: 190bd670a9 (#5505); DAILY_PRACTICE_DECK_SIZE = 12 at site/src/lib/lexicon/srs.ts:39.
- B-5882 **MET** Paste-text deck builder: site/src/lib/lexicon/paste-text-vocab.ts, used in LexiconCustomDeckManager.tsx:27 (4dba213ee6).
- B-5718, B-5719 (2) **MET** Local custom decks and Drive sync: custom-decks.ts and google-drive-sync.ts under site/src/lib/lexicon, both used by LexiconPractice.tsx (27ee3a8328).
- B-4696 **MET** Pronunciation: PronunciationPlayer.tsx is used in Practice and in WordAtlasArticle.tsx:314 (2cc5a531af, 2c4ee3c54c).
- L-1 (5) **MET** #9250, #9265, #9360, #9382, #9603: d48f7f957c ULIF records; 2476814b25 hardening; 022b1a42b3 routing; #9382 fixed by PR #9770; 2e6a4e9d11 label scope.
- L-10180 **MET** Readable contrast in historical-context labels: 3024f14443 (#11510) names #10180 and is on main; the issue itself was closed as not planned.
- L-2 (4) **NOT MET** #9334, #9513, #10179, #11627: Not delivered as written. All four were closed as not planned (2026-10-12 and 2026-12-16), so they are not remaining work here.
- L-10672 **NOT MET** Practice deck regenerated and independently reviewed: #10672 is open. site/src/data/lexicon-practice-deck.pointer.json last changed 2026-10-28 (1f9751b6e5).
- D1 **NOT MET** Open child programmes finished: Open: #8329 (phase 2), #10709 (overflow list), #11943 (A1 word cards), #12166 (programme 2), plus #8579 listed in the body.
- Note: Board without its own AC list; checklist judged. Native sub-issues: 4 open, 96 closed (at the 100 limit). Work is parked since 2026-10-12. New work already goes to #8329 and #12166, so this board mostly holds history.

#### [lu#4431](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4431) [EPIC][seminars-bio] History and biographies, era by era

- Action: **keep open**. PRs: lu#14059 (merged), lu#14070 (merged), lu#14075 (merged), lu#14080 (merged), lu#14095 (merged), lu#14096 (merged), lu#14098 (merged), lu#14099 (merged), lu#14100 (merged), lu#14124 (merged), lu#14143 (merged), lu#14197 (merged), lu#14101 (merged), lu#14125 (merged), lu#14181 (closed), lu#14215 (open).
- Remaining: Write and approve the new era plan (#13931) and people list (#14211); remove the old plans and modules (#13929); publish the two history sample lessons (#14189); align the "no activities" rule with the exercises; then write era by era.
- outcome **NOT MET** History told era by era, together with the lives of its people: 8 biographies are published (site/src/data/bio/entries), but the list has 395 people and there is no history lesson (docs/hist holds only index.mdx).
- D1 **NOT MET** One plan for both tracks; owner approval: Plan PR #14181 was closed unmerged on 2026-12-21; its closing comment rejects plan v1 and starts a new plan on #13931, which is open.
- D2 **NOT MET** Old biographies and empty history plans removed: #13929 is open. Still on main: 410 files in plans/bio, 140 in plans/hist, 140 in hist/discovery and 5 old modules in curriculum/l2-uk-en/bio. Only the old pages were retired (#14059).
- D3 **NOT MET** Written era by era, after the folk track has started: Lives from several eras were published without an era order (Danylo, Skovoroda, Stus, Amelina and others); the folk track has no story yet.
- D4 **MET** Told as stories, each module complete, no word target: All 8 entry.json files have a chaptered story with an opening and sources and no word target; the method is in docs/bio-epic/how-history-and-biographies-were-made.md.
- D5 **NOT MET** No activities: All 8 entries carry an "exercises" block (optional comparison and discussion tasks, c18eecb0ef). The epic rule and the published format disagree.
- D6 **NOT MET** Each person earns a place and has one home era; hetmans of both banks: #14211 (review of all about 400 people) and #13931 are open; no approved list is on main.
- D7 **MET** Ukrainian academic, museum, archive and primary sources set the facts: Entries list numbered sources; Wikipedia citations were removed (237a120453); series check baseline 4b2e7762cb. Judged for the 8 published lives only.
- Note: No AC list; derived from Outcome, Order and Rules. Sub-issues: 18 open, 54 closed. Real progress: 8 lives went live 18-21 December. The plan and list approvals need the owner, but drafting, removal and fixes can go on without them.

#### [lu#4542](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4542) [EPIC][hramatka] Teacher lesson service — product qualification and teacher-ready release

- Action: **keep open**. PRs: lu#4867 (merged), lu#4896 (merged), lu#5448 (merged), lu#5691 (merged), lu#5702 (merged), lu#5709 (merged), lu#5722 (merged), lu#5723 (merged), infra#253 (merged), infra#265 (merged), infra#266 (merged).
- Remaining: Close the recovery gate (infra#416), run the full teacher journey on one exact release (#13283), record the release disposition, and replace the closed board link in the body with these two issues.
- AC-01 **NOT MET** Private board records the teacher-ready release disposition: The board (#349) was closed as not planned on 2026-10-31 without a teacher-ready release; its gate moved to infra#416 and, by 2026-12-16, to lu#13283.
- AC-02 **NOT MET** All mandatory evidence bound to one exact release head: lu#13283 (complete journey on an exact release) is open with 3 unticked ACs and no run recorded.
- D1 **UNKNOWN** A teacher can generate, review, correct, accept and reopen a lesson: Recorded evidence 2026-08-26 to 08-29 covers one live 45-minute lesson and sign-in, not acceptance and reopening. Settle by running the lu#13283 journey on the chosen release.
- D2 **NOT MET** Recovery from failure without a developer; recoverable operations: The recovery release gate infra#416 is still open; details stay on that private issue.
- D3 **MET** Shared schemas and widgets stay public and versioned: packages/activity-kit/src has lu.activity.v1, lu.lesson.v1 and lu.lesson-support.v1 schemas (134b935fb0, 5a6562a5da, 02c1cb3820).
- D4 **MET** Product code lives in its own repository: Public product repository learn-ukrainian/hramatka is live with its own issues; extraction recorded as landed 2026-09-10.
- Note: ACs derived from Completion and Product outcome. Sub-issues: 0 open, 1 closed. The body calls the closed private board the only execution queue, so the epic has no working queue today. Recovery target and release still need human approval.

#### [lu#4706](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4706) [EPIC][corpus] Corpus channels — acquisition & ingestion drive board (textbooks · exam · press · academic · Ohoiko-media)

- Action: **keep open**. PRs: lu#4621 (merged), lu#4624 (merged), lu#4732 (merged), lu#4849 (merged), lu#4854 (merged), lu#7681 (merged), lu#7713 (merged), lu#7714 (merged), lu#7716 (merged), lu#14101 (merged), lu#14103 (merged).
- Remaining: Acquire the official paronym list or drop it; publish one readiness report per live channel with manifest, provenance and duplicate checks; refresh docs/corpus-inventory.md; settle #9233 and #14177; tick or strike the stale boxes.
- B-4702 **MET** Exam papers and answer keys as a structured task database: scripts/ingest/zno_ingest.py (81f78bf1c2); docs/corpus-inventory.md:179 records 1,646 tasks; site/src/data/practice-zno.\*.json use them.
- B-4705 **NOT MET** Exam video transcripts: catalogue, captions, speech recognition, private reference: Only the catalogue and caption work landed (313ef4071b, a064e2fe90, d1185575fc). Dropped on 2026-09-18, so not remaining work.
- B-paronym **NOT MET** Official exam paronym list acquired: Not found: docs/atlas/paronyms.md builds registry/atlas/paronyms-v1.json from textbooks and MiyKlas pages; no exam-centre list is in registry or scripts/ingest.
- B-4593 **MET** STEM textbooks for grades 5-11: Recorded evidence on #4593: 52,070 textbook chunks and no missing STEM grades. Verifier 7f53030a50 and final sources 24f23cf73f are on main.
- B-4617 **MET** Title guard in download_textbooks.py: scripts/crawl/download_textbooks.py:612-636 checks author and grade in the page title; tests/test_download_textbooks.py:51.
- B-4625 **MET** Forced rebuild no longer fails on empty author_uk: scripts/wiki/build_sources_db.py:360 _enrich_author_uk (c1bd4bf1dd).
- B-4681 **MET** search_text subject list is no longer hardcoded: .mcp/servers/sources/server.py:230 uses CANONICAL_TEXTBOOK_SUBJECTS (64e8653908).
- B-4760 **MET** Teliha and Rylskyi recipes: scripts/rag/scrape_ukrlib.py:432 (1d5009cbcc).
- B-4850 **MET** Private teacher lessons into sources.db with neutral labels: scripts/ingest/private_teacher_lessons_ingest.py (8e50855c7d); docs/practice/teacher-deck-artifacts.md:20 documents the command.
- B-dropped (3) **NOT MET** #4851 book notes, #4648 tech press, #4595 academic register: Not built. Dropped with reasons on 2026-09-18 (#4851, #4648) and 2026-12-16 (#4595), so not remaining work.
- DoR-AC1 / DoD-1 (2) **NOT MET** Channel intake manifests verified: Manifests exist for some sources (holdings_manifest.yaml, the v3 university policy from a36cf60897), but there is no verified manifest per channel.
- DoR-AC2 / DoD-2 (2) **NOT MET** Deduplication and provenance tagging enforced: Provenance is bound by hash for university books and owned books. Duplicate checks exist only in some importers (owned_books_ingest.py:372), not for every channel.
- DoR-AC3 / DoD-3 (2) **NOT MET** Corpus channel readiness reports published: textbook_corpus_readiness.py can report on textbooks, but no report is committed. docs/corpus-inventory.md was refreshed 2026-07-31, before the December books.
- DoR-other (8) **NOT MET** Goal, scope, dependencies, access, model lane and verify plan confirmed: All boxes unticked and no confirmation in the comments.
- DoD-other (6) **NOT MET** Merged, QA, docs, hygiene and issue-specific rows: No closing evidence recorded; the inventory document is out of date.
- Note: Sub-issues: 2 open (#9233, #14177), 19 closed. The original channel work is done or dropped. Three children were dropped but are marked completed (#4705, #4851, #4648). New history books were still being added in December (#14101, #14103).

#### [lu#6321](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/6321) [EPIC][open-model-data] Open dataset for proper, decolonized modern Ukrainian

- Action: **keep open**. PRs: lu#9620 (merged), lu#9635 (merged), lu#9679 (merged), lu#9831 (merged), lu#9848 (merged), lu#9923 (merged), lu#10047 (merged), lu#11046 (merged).
- Remaining: Build C9 (#8341), seal the rulers (#9608), run and record the D3 sample reviews for each built component, train and score the proof model (D4), then assemble, rebuild twice and settle the dataset licence (D5, D6).
- D1 **NOT MET** Every component (C1-C7, C9) ships and passes the extended check on final files: review_build/components has C1, C3, C4, C5, C6a, C6b; the registry names c2 and c9 but neither module exists (C2 now runs through word cards). No final checker report on main
- D2 **NOT MET** Facet tool checks per component; unresolved records withheld and counted: Counts are recorded for C1 and C6a only (#9819: 28,447 and 472 accepted); C9 has no build, so accounting is incomplete
- D3 **NOT MET** Sample review per component by two seats, WRONG at most 2%: #9819 and #9822 close with the D3 sample review still owed under this epic; no review files or counts found in docs, registry or tests
- D4 **NOT MET** Trained model beats its baseline on every sealed final set: Rulers are not sealed (#9608 open). The only scorecard, REAL_TRAINING_RUN_SCORECARD_8338.md, is for the withdrawn old dataset and showed harm
- D5 **NOT MET** Deterministic rebuild gives identical hashes for the dataset: test_build_cli_manifest.py:42 checks synthetic rebuilds and #9819 records a byte-identical C1/C6a build; there is no complete dataset to rebuild
- D6 **NOT MET** Release-ready: licence notices, dataset card, takedown path, follow-up issue: Cards exist for word cards and the Russification subset; permissions-register.yaml:101 records the dataset licence choice as not decided
- D7 **MET** Old trainable artifacts quarantined and refused by loaders, tests kept: 0a6ff7e38e (#9635): quarantine/inventory_v1.json seals 412 ignored and 305 tracked files; test_quarantine.py has the loader refusal tests; #8140, #8330, #8331 closed
- D8 **NOT MET** Closeout: every child merged, residual count 0 or owned: #8341, #9608, #4706 and #10181 are open sub-issues
- BOX **MET** Three child boxes: #10512, #10431, #10853: All closed: #10431 completed 2026-10-18, #10853 completed 2026-10-17 (c901d9961f), #10512 closed not planned 2026-12-16
- Note: Criteria are D1-D8 of docs/projects/open-model-data/PLAN.md v3.5.0. Sub-issues: 100 (the limit), 96 closed, 4 open. The body still lists closed children as open work. Dataset licence is a later owner decision, not the current blocker.

#### [lu#7994](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/7994) [EPIC][curriculum-upgrade] Rebuild A1→C2 as 60-minute lessons (V7); canonical /a1/, archive /a1-v1/

- Action: **keep open**. PRs: lu#7999 (merged), lu#8048 (merged), lu#8216 (merged), lu#8356 (merged), lu#13320 (merged), lu#14113 (merged), lu#7991 (closed).
- Remaining: Replace the body: drop Phase 1 (upgrade mode is retired) and point to A1 plan v5 and #8397. Then deliver the lessons: 64 for A1 (0 on the site today, first is #14110), then A2-C2.
- outcome **NOT MET** Every core module A1-C2 is a set of about 60-minute lessons: No lesson pages under site content a1 (58 index.mdx, 0 others); a2 (70), b1 (95) and b2 (94) are still single-page modules
- P1-1 **NOT MET** Level manifest and config for the parallel A1 edition: Superseded: a1-v1 archive shipped in 18e6b86bae (#7999), but the upgrade edition it served was removed in f4c979f709 (#8356)
- P1-2 **NOT MET** Lesson map lessons.yaml generated and reviewed: Superseded by plan v5: plans/a1-plan-v5/lessons holds 64 lesson specifications (befe9554f7, #14113)
- P1-3 **NOT MET** Writer in upgrade mode: Superseded: v7_build.py:1649 says --upgrade is retired and always refused (4f701a0995, #13320)
- P1-4 **NOT MET** Per-lesson gates in the upgrade pipeline: lesson_gates.py is on main, but its upgrade path cannot run; the fresh engine runs its own checks (scripts/build/fresh/runner.py)
- P1-5 **NOT MET** Assembler: landing plus lesson pages, lesson navigation, counters: Superseded: /a1/ landings come from build_arc_landing.py (4c69ce9f35); no lesson pages exist to navigate
- P1-6 **NOT MET** Cross-family review per lesson; content-review gains a lesson_split dimension: grep lesson_split in agents_extensions/shared/skills returns nothing; a separate lesson-review skill was added instead
- P1-7 **MET** Docs: lesson contract v4, design doc, attribution rule, decision record: docs/lesson-contract.md:1 and :41; v7-design-and-corpus.md:24; ulp-presentation-pattern.md:16; docs/decisions/2026-09-12-curriculum-upgrade-parallel-lessons.md
- P1-8 **NOT MET** Run upgrade mode on things-have-gender, then roll out A1: Nine upgraded modules were built and then deleted from curriculum and site in f4c979f709 (#8356); the roll-out was abandoned
- Note: Registered stream root (scripts/config/issue_streams.yaml), so it should stay open although its written plan is obsolete. Sub-issues: 97, 79 closed, 18 open. Superseded items are marked NOT MET because their output was deleted.

#### [lu#8329](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8329) [EPIC][4387][atlas] Phase 2 — learners enjoy the result: deploy, scale to 250k, enrich thin pages, practice UX

- Action: **keep open**. PRs: lu#8359 (merged), lu#14020 (merged), lu#14044 (merged), lu#14056 (merged), lu#14072 (open).
- Remaining: Finish #14025 and publish a new archive; add the held-group check to getEffectiveHeteronyms with one held and one valid test; decide the 120 missing stress-pair articles; settle #8312.
- D1 **MET** Program: live site catches up with main (#8306): #8306 closed completed 2026-09-20 with a live-deployment receipt; recorded evidence
- D2 **NOT MET** Program A: Atlas at full size (#8312): #8312 is open; no off-site data and no end-to-end 410k run
- D3 **NOT MET** Program B: thin pages enriched (#6460): #6460 was merged into #9401, which closed as not planned 2026-12-16; sourced meanings are still missing and tracked in #14025 (open)
- D4 **MET** Program C: scout the Practice Hub (#8326): #8326 closed completed 2026-09-21; synthesis in docs/plans/2026-09-21-practice-scouting-synthesis.md; harness 01cca70b85 (#8359)
- D5 **MET** Program D: Practice as a first-class destination (#8328): #8328 closed completed 2026-09-21; live /practice/ returns 200
- D6 **NOT MET** Carried over: #5230 ULIF re-source, #6142 growth, #4384 backend: #5230 folded into #11943 (open), #6142 into #8312 (open); #4384 is open under the practice epic #11151
- D7 **MET** Word cards program (#8977): #8977 closed completed 2026-10-21 via 175fb6f467 (#11248)
- D8 **NOT MET** Client checks held stress groups before using pair data embedded in an entry: curated-heteronyms.ts:22204 returns record.entry.heteronyms first and never consults curated_heteronyms_held.json (196 held groups)
- D9 **NOT MET** Decide which of the 120 stress pairs without an article qualify: Published archive is still atlas-v1-90605067cb27589f; live /lexicon/важниця/ returns 404 and no decision list is on main
- D10 **NOT MET** Next Atlas archive built from sourced meanings and published: /atlas/current.json is dated 2026-09-09; #14025 is open and its PR #14072 is on hold
- Note: D1-D7 are the program table, D8-D10 the later sections of the body. Sub-issues: 10, 8 closed, 2 open (#8312, #14025). Several programs closed by folding into other issues, which the epic says does not count as done.

#### [lu#8397](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8397) [EPIC][curriculum-upgrade] Fresh lesson-based build: new plans + upgraded build engine (A1 first, then A2–B2)

- Action: **keep open**. PRs: lu#8406 (merged), lu#8472 (merged), lu#8486 (merged), lu#8471 (merged), lu#8539 (merged), lu#8543 (merged), lu#8626 (merged), lu#14113 (merged).
- Remaining: Build, review and publish the 64 A1 lessons of plan v5 (#14110 first), move the /a1/ landing from 55 modules to the 64 lessons, deliver #8407 and #8408, then write A2-B2 plans and lessons.
- C1 **MET** Requirements document: docs/epics/fresh-build-requirements.md, fe863e1bf7 (#8406)
- C2 **MET** Sources tools: speed and batch word analysis: fd5bb1f2a8 (#8401) and 0dbb02c675 (#8554, check_text); #8398 closed completed
- C3 **MET** Plan schema with lessons[] and a validator: 583c9f8ffc (#8472) and 3c6e1975cc (#8486)
- C4 **MET** Arcs for A1, A2, B1 and B2: lesson-plans/{a2,b1,b2}/_arc.yaml on main; the A1 arc was replaced by plan v5 with 64 lessons (befe9554f7, #14113)
- C5a **MET** A1 plans reviewed and approved: plans/a1-plan-v5/lessons holds 64 specifications; PROVENANCE.md records the approved manifest digest
- C5b **NOT MET** A2-B2 module plans: lesson-plans/a2, b1 and b2 hold only _arc.yaml and _decisions.yaml
- C6 **MET** Create-path build engine: scripts/build/fresh/ (079086482f, b8eba898c4, 52d6947d61, ee12f583e8)
- C7 **MET** Activity redesign of fill-in and true-false: 1d2c5badde (#8543)
- C8 **MET** /a1/ landing, old edition kept at /a1-v1/: 4c69ce9f35 (#8626); live /a1/ and /a1-v1/ both return 200. The landing still lists the old 55 modules
- outcome **NOT MET** A1, then A2-B2, published as fresh lessons: 0 lesson pages under site content a1 (only index.mdx files); lesson 1 is an unmerged held PR (#14220)
- E-DoD-1 **NOT MET** Each child closed with evidence, or the residual named: 24 of 26 sub-issues closed; #8407 and #8408 open with no code on main
- E-DoD-2 **UNKNOWN** Git and GitHub hygiene on this epic: Settle with: git ls-remote --heads origin, then grep for 8397 and match each branch to a merged PR
- E-DoD-3 **NOT MET** Close comment with outcome, denominator, SHA and owner: The epic is open and has no close comment
- DOD-01..07 (7) **NOT MET** Added closeout list: acceptance, merge, QA, docs, cleanup, hygiene, done-check: All seven rows say evidence pending, and DOD-01 needs the published lessons, which do not exist
- Note: C1-C8 are the planned children in the body. Body text on the arc, 55 modules and the position-8 pilot is outdated: A1 plan v5 governs since 2026-12-20. Its verify command points at an old plans path.

#### [lu#8809](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8809) Split data/: tracked registry/ vs untracked runtime data (prerequisite for #8804)

- Action: **keep open**. PRs: lu#8814 (merged), lu#8828 (merged), lu#8831 (merged), lu#8834 (merged), lu#8853 (merged), lu#8898 (merged), lu#8928 (merged), lu#8943 (merged), lu#8968 (merged), lu#9074 (merged).
- Remaining: P4: move the 45 K rows to registry/, untrack the 13 A rows with manifests, and classify the 5 word-cards files added after the table. P5: remove the 2 S rows, the !data/ negations and the 2 LFS lines, add one blanket data/ ignore, empty the allowlist, update the runbooks.
- D1 **NOT MET** Outcome: git ls-files data is empty: git ls-files data lists 73 files on main (43 ua_eval_harness, 8 ua_open_weight_eval, 14 datasets, 6 processed, 2 S rows); registry/artifacts/tracked-data-allowlist.txt also has 73 lines
- D2 **MET** T and P0: classification table, artifact store tooling, guards: 3c9cc434bd (#8814); registry/artifacts/classification-v1.tsv has 1,706 rows (K 1099, A 605, S 2)
- D3 **MET** P1: small registries moved, P1 artifacts untracked: 46dfc9bf72 (#8828); recorded evidence: hydrate and verify of 7 artifacts on 2026-09-25
- D4 **MET** P2: lexicon moved and artifacts untracked: d3506e3b79 (#8853); recorded evidence: 180 of 180 manifest entries have four equal hashes; no data/lexicon path is tracked now
- D5 **MET** P3: open_model_data moved, including the base split: 1480506e68 (#9074); no data/projects/open_model_data path tracked; recorded hydrate of 412 artifacts; deferred archive miners refuse (test_p3b_historical_refusal.py)
- D6 **NOT MET** P4: eval harness, open-weight eval, processed and datasets: Not started: 45 K rows are still under data/ and 13 A rows are still tracked (table compared with git ls-files); no P4 PR in the log
- D7 **NOT MET** P5 seal: S rows, ignore rules, LFS lines, empty allowlist: data/telemetry/.gitkeep and data/ubertext-freq/.gitignore tracked; .gitattributes:1-2 LFS lines remain; !data/ negations at .gitignore:390,393,543,987,989
- Note: No AC list; criteria derived from sections 1, 4 and 8. Phase records (consumers, baselines) were deliberately deleted by b47166349a. Store tooling now comes from the installed machinery release.

#### [lu#8999](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8999) [sources][compliance] Collection practices that break source terms: slovnyk.me bot-check bypass, СУМ-20 crawl rate, browser impersonation, Ukrainian Lessons crawl

- Action: **keep open**. PRs: lu#9127 (merged), lu#10185 (merged), lu#11723 (merged), lu#11724 (merged), lu#11725 (merged), lu#11735 (merged), lu#11736 (merged), lu#11737 (merged), lu#11738 (merged), lu#11739 (merged), lu#11740 (merged), lu#11758 (merged), lu#11766 (merged), lu#11779 (merged), lu#11786 (merged), lu#11794 (merged), lu#11798 (merged), lu#11801 (merged), lu#11926 (merged), lu#12570 (closed).
- Remaining: 1) Commit an inventory of every script that fetches an external dictionary or learning site. 2) Make admit_textbook_book_glossary.py stop at the first denial, or disable its fetch. 3) Add the project contact to external_resource_validation.py:79 and fetch_external_sources.py:210.
- AC-01 **NOT MET** Inventory of collectors and their compliance: No collector inventory in docs or registry (git grep collector+inventory: no hits); only a partial table in the 2026-10-28 comment
- AC-02 **NOT MET** Non-compliant behaviour fixed or disabled: admit_textbook_book_glossary.py:17-18,253-289 still uses curl because Cloudflare blocks requests, sleeps 0.3 s and retries challenges later; external_resource_validation.py:79 has no contact
- AC-03 **MET** Decision recorded for existing cached content: docs/sources/permissions-register.md, Operator decisions 1 (d1_content_stays): current content stays; comment 2026-09-28 says this answers AC-03
- Note: Done: most collectors send a project contact, the SUM-20 floor is 10 s (sum20_official.py:44), the Ukrainian Lessons website scrape is gone (9fd7fc73ae). PR #12570, which covered the bypass removal, was closed unverified.

#### [lu#9000](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9000) [4387][atlas] Correct LICENSE-CONTENT.md and record per-field citations in Atlas/practice/dataset builds (#8979)

- Action: **keep open**. PRs: lu#9127 (merged), lu#11569 (merged).
- Remaining: Record a source for practice paradigm rows and lexeme glosses and for the Atlas verb_pedagogy section, with a check that fails on an uncited field; then edit the ACs to drop AC-02 and AC-03 and close.
- AC-01 **MET** LICENSE-CONTENT.md corrected: c3c381ca2b (#11569): VESUM data CC BY-NC-SA 4.0, Kaikki CC BY-SA 4.0, SUM-11 in copyright, Balla all rights reserved
- AC-02 **NOT MET** Gate wired into all builds with tests: Superseded, not to be built: comment 2026-09-28 and permissions-register.md make the register a citation record, not a publication gate
- AC-03 **NOT MET** Excluded-fields report per build: Superseded together with AC-02 by the same recorded scope change of 2026-09-28; no build excludes fields
- D4 **NOT MET** Replacement scope: per-field citations in Atlas, practice and dataset builds: Pinned files: Atlas sections carry a source except verb_pedagogy (3,434 entries); practice paradigm (16,338) and lexeme gloss (6,214) rows carry none. Dataset export has citations
- Note: D4 is the scope that replaced AC-02 and AC-03. Counts come from the release files pinned on main (manifest 8532e465f103, deck d26500bb53ce4002). Only presence of a source field was checked, not whether each citation is right.

#### [lu#9582](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9582) [7994] A1 vocabulary from the A1 reference list: words-only inventory, plan check, sense selection

- Action: **keep open**. PRs: lu#9606 (merged), lu#9677 (merged), lu#9692 (merged), lu#9693 (merged).
- Remaining: Apply the reference check to the v5 A1 plan package and make it fail on unlisted words, or record that the approved v5 plan supersedes it. Amend AC-02 to match the later choice to store the book meanings directly (#13515).
- AC-01 **MET** Inventory covers every glossary and verb-appendix entry; sample matches; VESUM flags: ohoiko-oho-a1-reference.yaml has 2,043 entries (299 from the verb table), each marked vesum found or missing; recorded evidence: PDF proof with 0 differences
- AC-02 **NOT MET** No English, sentence or explanation from the book is committed: The inventory itself passes (tests/test_ohoiko_reference_inventory.py:21,305), but evidence/a1/_sense_bindings.yaml now commits the book meanings (meaning: we; match: book)
- AC-03 **NOT MET** Plan check flags non-inventory A1 words; only two typed exceptions: scripts/curriculum/validate/config.py:5 is still "advisory", so nothing fails; the A1 lesson plans it checked were retired by befe9554f7 and no v5 plan code uses the check
- AC-04 **MET** Sense selection emits the matching open-dictionary row; ambiguous go to worklist: fe3abb46b9 (#9677): reference_sense_v1.py and sense_cli.py; bindings committed in evidence/a1/_sense_bindings.yaml; changed later by 237369f903 (#13522)
- AC-05 **MET** PRs with cross-family approval, green CI and closeout: #9606 as feb0506412 and #9677 as fe3abb46b9; recorded evidence: Opus approval at 1e4851e790 with CI Gate green, closeout done
- AC-06 **NOT MET** Close comment with outcome, denominator, SHA, residual and owner: Issue is open; no close comment
- Note: AC-02 was changed on purpose by #13515/#13522, so its gap is a stale criterion, not a leak to fix. The issue that was to switch on enforcement (#9541) was closed as obsolete, so AC-03 has no owner now.

#### [lu#10181](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10181) [6321][lexicon] Resolve six canonical manifest membership failures blocking Atlas #9151

- Action: **keep open**. PRs: lu#10435 (merged), lu#11580 (merged), lu#11594 (merged), lu#11913 (merged).
- Remaining: Run dispose_published_records.py --action withdraw on the current pinned manifest, publish it and its pointer, and confirm the lemma_in_vesum conformance test passes. Correct the six words listed in the body to match the ledger.
- AC-01 **NOT MET** Bind canonical input; account for all six records and locators: 10181-six.yaml binds dostovirnyi, kliien, naverkhu, obied, poied, pryied; only the first is in the six words this issue lists, and nothing accounts for the other five
- AC-02 **MET** Exact source evidence and independent Ukrainian review for each disposition: registry/lexicon/published-record-dispositions/10181-six.yaml records VESUM, ULIF, heritage and review receipts per row (a3668d97f7, #10435)
- AC-03 **MET** Durable withholding that keeps provenance and prevents reappearance: 10181-six.preserved.json plus writer guards; tests/test_six_disposition_writer_guards.py and test_dispose_published_records.py; recorded evidence: 164 passed
- AC-04 **NOT MET** Zero remaining membership failures with the unchanged gate: All six ledger lemmas are still in the manifest pinned on main (8532e465f103, 27,472 entries; asset downloaded and checked)
- AC-05 **MET** Checks, cross-family review, CI, merge, merged proof, cleanup: #10435 merged as a3668d97f7; recorded evidence: approval at a8617831d3, CI Gate green, closeout exit 0
- Note: The manifest was republished on 2026-12-18 and still carries all six. Of the other five words in the body, four are normal entries in it and internet-vydannia is absent. Repaired headwords (#11913) also wait for a new Atlas build.

#### [lu#10453](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10453) [epics] EPICS coordination seat: CTO launcher wrappers, lane selector and scoped Opus escalation

- Action: **keep open**. PRs: lu#10461 (merged).
- Remaining: Record one installed dry run of each wrapper. Then either close this and keep #12239 as the stream root, or state in the body that it stays open as the standing root epic.
- D1 **MET** Two CTO wrappers with --model, --effort and --epic epics: 40d389406c (#10461); start-claude-cto.sh and start-codex-cto.sh on main pass --epic epics and default effort high; stream registered at scripts/config/issue_streams.yaml:17-19
- D2 **MET** Claude default model and Opus exception scoped to this seat: Superseded on purpose: 059cfb9fe5 (#14137) makes Opus 5.5 the default because Sonnet 5.5 was retired; --force is still refused
- D3 **MET** Merged with exact-head cross-family review and green CI Gate: Recorded evidence on #10461: two approvals at c7631926089f from other families, then merged as 40d389406c
- D4 **NOT MET** Deployed, with a dry run of each installed wrapper recorded: No dry-run record in the 12 comments here or the 5 on #10461; later comments signed by CTO seats show use, but not a dry run of each wrapper
- Note: No AC list; criteria from the definition of done. 100 sub-issues: 99 closed, 1 open (#12239, the overflow epic). The launcher work is delivered; most linked PRs are unrelated coordination work. Wrapper tests now live in the machinery repo.

#### [lu#10672](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10672) [11151][practice] Regenerate, publish and live-check the practice deck for the #8686 fix set

- Action: **keep open**. PRs: lu#11048 (merged), lu#11862 (merged), lu#11870 (merged), lu#11885 (merged), lu#11892 (merged), lu#14039 (merged), lu#14042 (merged), lu#14051 (merged).
- Remaining: Explain or replace every cell that loses over 20%, repair the private cloze and antonym batches, regenerate from main, run the per-defect probes, publish with a reviewed pointer PR, then check A1 and B1 live.
- AC-01 **NOT MET** Regenerate passes with a mode x level delta table; drops over 20% explained: Regeneration and a 55-cell table are recorded in the issue, but it states none of the 20 cells losing over 20% has a complete per-item explanation; publication was stopped.
- AC-02 **NOT MET** Per-defect probes pass for each covered issue: No probe output is recorded for a regenerated deck. Main only withdraws bad rows from the old deck (ba2ded5b38, e0caf86d0e: 4,101 rows in lexicon-practice-withdrawals.json).
- AC-03 **NOT MET** Publish through publish.py; pointer PR reviewed, green and merged: Pointer still names atlas-practice-v1-d26500bb53ce4002, last changed 2026-10-28 (1f9751b6e5), a withdrawal subset of the old deck, not a regenerated one.
- AC-04 **NOT MET** Live interaction check on the deployed site against the new deck_version: No new deck_version has been published, so no live check of it can exist; none is recorded.
- AC-05 **NOT MET** Each covered defect is closed with the receipt, or stays open with cause and owner: All eight defect issues are closed, but five of them (#8715, #8726 to #8729) were closed on 2026-12-16 by moving the missing deck release here; that receipt does not exist.
- Note: Containment is merged: the site hides 4,101 withdrawn exercises, including all dictionary cloze. Publication also waits for a separate go-ahead. The issue also absorbed the volume shortfall of #12575.

#### [lu#11151](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11151) [EPIC][practice] Practice Hub + ZNO + activities lane (split from Atlas #4387)

- Action: **keep open**. PRs: lu#11165 (merged), lu#11181 (merged).
- Remaining: Record one launcher dry run for the practice lane, then finish the six open sub-issues (#8386, #8984, #10672, #4384, #11896, #10699).
- AC-01 **MET** Area practice registered with slots claude-practice and codex-practice: machinery lu_machinery/config/area_assignments.yaml:79-83: driver_agent_type infra-orchestrator with both slots; also lu scripts/config/area_assignments.yaml:79-83.
- AC-02 **MET** driver_lanes entry and every registry file the atlas lane uses accept the lane: machinery driver_lanes.json has session practice; terminal_abandon_succession.yaml:76-79 maps epic:11151 (added by lu#11181).
- AC-03 **MET** Epic is a registered stream and in the fleet taxonomy with its children mapped: machinery issue_streams.yaml practice epics [11151]; fleet_taxonomy.yaml:65; 12 native sub-issues.
- AC-04 **MET** Launcher accepts the selector, proven by tests plus a new case: machinery tests/ops/test_driver_lanes.py test_practice_lane_uses_the_infra_claude_pattern; tests/dispatcher/test_orchestrator_mode.py:2292.
- AC-05 **UNKNOWN** Review approved, CI green, merged, agents:deploy run, one launcher dry run: Review and merge are recorded on lu#11165 (fa7eb07ed8), but no launcher dry run is recorded. Settle: LAUNCHER_DRY_RUN=1 ./start-claude-driver.sh --epic practice
- children **NOT MET** Practice Hub, ZNO and activities programme items are done: 6 of 12 sub-issues are open: #8386, #8984, #10672, #4384, #11896, #10699.
- Note: Lane set-up is complete and now lives in machinery. The issue remains as the practice programme board: 6 sub-issues open, 6 closed. The children criterion was added by this audit.

#### [lu#11943](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11943) [4387][atlas] Word cards for every A1 vocabulary lemma, each field sourced

- Action: **keep open**. PRs: lu#12160 (merged), lu#12190 (merged), lu#12221 (merged), lu#12247 (merged), lu#12281 (merged), lu#12286 (merged), lu#12297 (merged), lu#12641 (merged), lu#13381 (merged), lu#13454 (merged), lu#13457 (merged), lu#13976 (merged), lu#13986 (merged), lu#14001 (merged), lu#14009 (merged), lu#14016 (merged), lu#14046 (merged), lu#14068 (merged), lu#14180 (merged).
- Remaining: Commit the reviewed decisions for the finished cards, resolve or list the 257 open entries, run the 50-card held-out review, export all cards, and link them from A1 lessons and practice.
- AC-01 **MET** Freeze the A1 vocabulary; map every row to a card or an explicit disposition: registry/atlas/a1-v1-inventory.json has 2,144 rows (95e24ace6e); registry/atlas/a1-v9/words.json carries 1,514 entries built from it.
- AC-02 **NOT MET** A card for every agreed lemma, fully reconciled: Main holds one card decision file and one exported card (a1-v9-word-cards.json: cards 1). The issue records a trial build with 831 of 1,514 finished and 257 open.
- AC-03 **NOT MET** Every shown meaning has an exact SUM-20 or VTS receipt: Enforced by the v9 builder and exporter, but shown on main only for 1 exported card and 38 pilot records, not the A1 set.
- AC-04 **NOT MET** Stress follows ULIF, SUM-20, VTS; every form has a VESUM receipt: Implemented in scripts/atlas/a1_v9 and shown for the same 1 card and 38 pilot records only.
- AC-05 **NOT MET** Every shown example has a receipt, exact span, right sense and reviewed A1 level: Admission code exists (a1_v9/examples.py, decisions.py); only one reviewed decision file is committed (wc_ypzn1h33by3s.json).
- AC-06 **NOT MET** Unsupported fields stay empty and are in a per-card, per-field residual ledger: The v9 build writes waiting.jsonl to an output folder; no ledger for the 1,514 entries is committed or recorded with an owner per gap.
- AC-07 **NOT MET** Independent review of 50+ held-out cards: zero wrong meanings or stresses: No 50-card result is recorded; review-evidence-ledger.json has 0 approved reviews.
- AC-08 **NOT MET** Cards visible and usable in practice; A1 lessons link to them; browser proof: Only /lexicon/a1/ with one card (e810807adf); no lesson or practice code links to /lexicon/a1/.
- AC-09 **NOT MET** Review, CI, delivery and closeout recorded; gaps have named owners: Recorded for the merged slices only; the full card set is not delivered.
- Note: Very active: the end-to-end path for one card landed on 2026-12-21 (lu#14180). The first Acceptance list repeats AC-01 to AC-09. Issue also absorbed #12288, #13631, #13747, #8409 and #13906. Sub-issues: 0 open, 2 closed.

#### [lu#12166](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12166) [EPIC][atlas] Atlas program 2: nested epic for the atlas-practice stream (#4387 is at the 100 sub-issue limit)

- Action: **keep open**. PRs: lu#12168 (merged).
- Remaining: No registration work left. Keep as the Atlas programme board until its 11 open sub-issues are finished or moved.
- AC-01 **MET** Epic registered in the stream registry on main; registry tests pass: machinery and lu issue_streams.yaml both list atlas-practice epics [4387, 12166] (lu b7d43965c3).
- AC-02 **MET** Stream audit after the merge reports no atlas-practice orphans: Recorded evidence: audit output quoted on the issue on 2026-10-30 with orphans [] and membership_complete true.
- DOD-01 **MET** Registry change merged with review and green CI Gate: lu#12168 merged as b7d43965c3bc.
- DOD-02 **MET** Audit output quoted for AC-02: Recorded evidence: JSON quoted in the 2026-10-30 comment.
- children **NOT MET** Atlas programme items under this epic are done: 11 of 20 sub-issues are open, including #12268, #12596, #12658, #13448, #13742 and #13834.
- Note: All of its own criteria are met; the boxes can be ticked. The children criterion was added by this audit: closing the epic now would leave 11 open issues without a stream root. 9 sub-issues are closed.

#### [lu#12239](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12239) [EPIC][epics] Epic coordination program 2: nested epic for the epics stream (#10453 is at the 100 sub-issue limit)

- Action: **keep open**. PRs: lu#12241 (merged).
- Remaining: Move #12880, #12504 and #14207 to the current overflow root #13882 (or finish them), then close this full parent.
- AC-01 **MET** Epic registered in the stream registry on main; registry tests pass: machinery and lu issue_streams.yaml list 12239 under epics (lu 0c5ed3cab4); 112 registry tests passing is recorded on the issue.
- AC-02 **MET** Stream audit after the merge reports no orphans in the epics stream: Recorded evidence: audit output quoted 2026-10-31 with ok true, orphans [], closed_or_missing_epics [].
- DOD-01 **MET** Registry change merged with review and green CI Gate: lu#12241 merged as 0c5ed3cab458; review and CI runs are recorded on the issue.
- DOD-02 **MET** Audit output quoted for AC-02: Recorded evidence: JSON quoted in the 2026-10-31 comment.
- children **NOT MET** Sub-issues under this overflow parent are finished or moved: 3 of 100 sub-issues are open: #12880, #12504 and #14207.
- Note: All own criteria are met. The epic is at the 100 sub-issue limit and can take no new work; later overflow roots replaced it. The children criterion was added by this audit. 97 sub-issues are closed.

#### [lu#12504](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12504) [EPIC][epics] Epic coordination program 3: nested epic for the epics stream (#10453 and #12239 are at the 100 sub-issue limit)

- Action: **keep open**. PRs: lu#12505 (merged).
- Remaining: Move machinery#14 and lu#13212 to the current overflow root #13882, fix or drop the listed P3 residuals (start with the claude-account-labels.md wording), then close.
- D1 **MET** Registered as the third epic of the epics stream: machinery and lu issue_streams.yaml list 12504 under epics (lu 829ddc3ffa).
- D2 **MET** New coordination issues can take it as parent; audit sees it: Recorded evidence: audit excerpt of 2026-11-02 lists 12504; it since filled all 100 sub-issue slots.
- D3 **NOT MET** P3 residuals recorded in the body are fixed or given a disposition: At least one is untouched: docs/runbooks/claude-account-labels.md:83 still says launch guard (residual F4). The others have no recorded outcome.
- children **NOT MET** Sub-issues under this overflow parent are finished or moved: 2 of 100 sub-issues are open: machinery#14 and lu#13212.
- Note: No AC list; D1 to D3 were derived from Purpose and Residuals. The parent is full and replaced by later overflow roots. Several residuals now concern code in the machinery repo. 98 sub-issues are closed.

#### [lu#12658](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12658) Word cards: code-first certification at scale (shared assertion checker, requested-form and source-role guards, sampled residual audit)

- Action: **keep open**. PRs: lu#12665 (merged), lu#13248 (merged), lu#13251 (merged), lu#13461 (merged), lu#13540 (merged), lu#13543 (merged), lu#13547 (merged), lu#13629 (merged).
- Remaining: Either have the current certifiers call the shared checker or record on the issue that build replay replaces AC1; then run the AC6 audit on one real frozen batch and record the result.
- AC1 **NOT MET** One shared assertion checker, called by both verification and certification: check_assertion exists and a1_word_cards.py:585 calls it, but 6e03a627f6 deleted the certification caller (evaluate_a1_assertions); spec v4 replays the build instead.
- AC2 **MET** A practice request must match the exact verified paradigm slot: word_card_assertion_check.py:62 requested_slot_matches, used by generate_practice_deck.py:1454.
- AC3 **MET** Source role checked on every path; Soviet-normative source is never modern evidence: source_permission and canonical_source in word_card_assertion_check.py:73-133; test_a1_word_cards.py:1454 covers every assertion path.
- AC4 **MET** Stress priority and entry binding derived from captured sources; unclear cases unresolved: word_card_assertion_check.py:237 _stress_decision, applied at the end of check_assertion (17864fbe8c).
- AC5 **MET** Certification consumer and its specification change together to code-first: 17864fbe8c and 6e03a627f6 each change word_card_certification.py and certification-spec.md together; missing evidence yields HELD.
- AC6 **NOT MET** Sampled audit of the judgment residual per release batch: The sampler exists (word_card_human_audit.py:69: census to 299, then 299 plus 12 per class), but no batch was audited: the evidence ledger has 0 approved reviews.
- AC7 **MET** Regression tests for requested-case mismatch and Soviet-normative-as-modern: tests/test_generate_practice_deck.py:1736 and tests/atlas/test_a1_word_cards.py:1454.
- Note: AC1 was overtaken on purpose when spec v2 was retired (#13630), but the issue was not updated. A1 cards have since moved to a separate v9 certifier (scripts/atlas/a1_v9/certify.py) that does not use this checker.

#### [lu#12880](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12880) Curriculum: remove word limits; judge coverage and adequacy of explanation instead

- Action: **keep open**. PRs: lu#12259 (merged), lu#12276 (merged), lu#12278 (merged), lu#12289 (merged), lu#12296 (merged), lu#12299 (merged), lu#12319 (merged), lu#12516 (merged).
- Remaining: Delete or rewrite NON-NEGOTIABLE-RULES.md and the oes/ruth length lines; drop the length checks in check_gate.py, wiki/quality_gate.py and preflight_check.py and the level-plan minimum; settle content_gaming.py.
- AC-01 **NOT MET** Rules, prompts, skills and docs state the coverage criterion and no length target: Main rules done (8a3034e6af), but agents_extensions/shared/NON-NEGOTIABLE-RULES.md:24-35 still lists word targets, as do quick-ref/oes.md:35 and ruth.md:45.
- AC-02 **NOT MET** No schema, gate, pipeline step or score blocks or rewards a word count: Seven slices merged. Left: scripts/tools/check_gate.py:265 fails on it, scripts/wiki/quality_gate.py:147 flags SHORT, content_gaming.py:212 (kept on purpose for now).
- AC-03 **NOT MET** Plan sizing fields removed or marked ignored; no reader treats them as a target: module-plan schemas say deprecated, but level-plan.schema.json:142 has a 500 minimum and preflight_check.py:63 warns when word_target is missing. 1,916 plans keep it.
- AC-04 **MET** Tests only as approved on the issue: Recorded evidence: the slice comments for lu#12276, lu#12299 and lu#12319 state that no new tests were added.
- Note: Most gates are gone. _build_phase2_expansion_prompt is also unused (pipeline/core.py:1092) and was due for removal. content_gaming.py stays until a direct under-explanation check exists, as recorded on the issue.

#### [lu#13285](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13285) Reconcile the curriculum citation gate with the approved Anna Ohoiko scope

- Action: **keep open**. PRs: lu#13488 (merged), lu#13500 (merged), lu#13512 (merged), lu#13536 (merged).
- Remaining: Add an adjacent-excerpt check and an Atlas per-work cap; update the stale display-rule state in scripts/lexdata/rights.py; record an independent approval.
- AC-01 **MET** Admitted citations name author and work with a locator; paid works limited to 1-2 sentences: docs/l2-uk-direct/textbook-selection.yaml:5540-5700 (credit, 200-char limit, chunk and digest); scripts/atlas/a1_v9/examples.py:11,594 (chunk, span, one 3-10 word sentence); preview.py:425-442.
- AC-02 **NOT MET** Per-work cap, no adjacent excerpts, private teacher material excluded: Lessons have per-lesson/course/unit caps (scripts/curriculum/evidence/publication.py:373,857) and private prefixes are refused. No adjacency check anywhere and no per-work cap in the Atlas example path.
- AC-03 **NOT MET** Lexicon behaviour confirmed and gate reconciled with independent approval: scripts/lexdata/rights.py:22 still says internal_only_until_confirmed although docs/sources/permissions-register.yaml:1779-1785 records confirmed consent. No independent approval recorded.
- Note: The lesson-side gate was built under #10106, #13494 and #13506, which never linked this issue. The listed PRs were found by git log, not by a link.

#### [lu#13506](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13506) A1: finish owned-source credits and count activity prints against excerpt caps (follow-up of #13494)

- Action: **keep open**. PRs: lu#13512 (merged), lu#13536 (merged).
- Remaining: Item 1 writer-contract credit wording; item 2 season 1-2 section mapping for the caps; item 3 LICENSE-CONTENT.md credit line with its digest pin. Or move each to a named issue.
- AC-01 **NOT MET** Items 1-7 each done with evidence or moved to a named issue: 4,5 done in b8c4150a08; 6,7 in c3fab92bab. Item 3: LICENSE-CONTENT.md last changed 2026-10-24, before the issue. Items 1 and 2 have no commit and no named issue.
- AC-02 **NOT MET** Cross-family APPROVE, green CI Gate, landed; closeout: #13512 and #13536 are merged; items 1, 2 and 3 have no PR.
- Note: 4 of 7 items are done. The A1 v5 plan (befe9554f7) retired the promoted plans that item 1 was protecting, so its blocker may be gone.

#### [lu#13628](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13628) Port the product off trusted_core_context and remove the machinery alias

- Action: **keep open**. PRs: lu#14017 (merged), machinery#1977 (merged).
- Remaining: One machinery PR deleting the alias at render_contract.py:89-90, once no supported older product pin imports the old name.
- AC-01 **NOT MET** Product uses rules_core_context; machinery alias removed; zero old-name hits: lu: git grep trusted_core_context returns nothing (de6d089b9d). Machinery still has the alias at lu_machinery/review/render_contract.py:90 plus old mentions in docs/runbooks/secret-scanning.md.
- AC-02 **NOT MET** Cross-family APPROVE and green CI Gate for each PR; landed; closeout: Recorded for lu #14017. The machinery removal PR does not exist.
- Note: The runbook and changelog mentions are history; a strict zero-hit check would need them reworded or excluded.

#### [lu#13923](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13923) Finish the ВТС harvest (69,377 of 202,270 pending) and publish it as a Sources generation

- Action: **keep open**. PRs: lu#13623 (merged).
- Remaining: Draw 50 random headwords from the two split files (frozen positions 132,892-202,269), compare each with its source page, attach the list and result, then close.
- AC-01 **MET** Every pending headword fetched or typed as missing; counts reconcile to 202,270: docs/sources/admissions/2026-10-28-vts-acquisition.md (9e3590d1): 3 staging files cover all 202,270 positions; 202,110 mapped, 160 rejected as prefix_entry or key_mismatch.
- AC-02 **MET** A sealed Sources generation with the harvest is published with receipt and hash: Generation sources.20261202T222103Z-f08e0c616bf2; full SHA-256 in docs/atlas/word-cards/builds/a1-senses.md:9; design-v9.md:59 counts 201,891 + 228 vts rows in it.
- AC-03 **NOT MET** A random sample of 50 new headwords matches its source pages, list attached: No such sample in the admission doc, the issue, #13622 or PR #13623.
- AC-04 **MET** Cross-family approval and green CI Gate at the same head; landed: PR #13623: approved by an outside family at 88b2ba43ee, CI Gate passed, on main as 9e3590d1.
- Note: The premise was already out of date when filed 2026-12-14: split jobs fetched the pending part (34,109 + 35,269) by 2026-12-02 and it was published that day. No re-harvest is needed. The generation's own receipt file is host state and was not read.

#### [lu#14128](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14128) Store Anna Ohoiko and Yabluko source audio locally with a manifest of links

- Action: **keep open**. PRs: lu#14134 (merged).
- Remaining: Retry the 91 Yabluko tracks; store the 40 YouTube videos or record a decision to keep them link-only; regenerate the manifest; replace the 'audition only until the publisher answers' wording with the private-catalogue rule.
- AC-01 **NOT MET** Every referenced source downloaded once into a backed-up folder outside git: docs/research/a1/media-store-2026-12-20.md records 423 of 554 stored: 91 of 119 Yabluko tracks (HTTP 403) and all 40 YouTube videos are missing. Folder is under the allowlisted data/datasets tree.
- AC-02 **MET** Per-file manifest with URLs, credit, licence, sha256, bytes, duration, uses, failures: Recorded evidence (da2a320e50): the report lists these manifest fields, 423/423 sha256 re-check with 0 mismatch, and the error for each failed file. The manifest itself is outside git.
- AC-03 **NOT MET** Yabluko copies marked private catalogue copy: link and credit, no permission wait: The report still marks them 'audition only' until the publisher answers on public use (media-store-2026-12-20.md:10,37), and plans/a1-plan-v5/media-map.md says 'audition only'; the criterion rules out that wait.
- Note: The Anna Ohoiko direct files (279/279) and podcast episodes (116/116) are complete. The local store was not inspected; status comes from the committed report.

#### [lu#14131](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14131) Search indexing: verify both sites in Google Search Console and Bing, submit sitemaps

- Action: **keep open**. PRs: lu#14132 (merged), kube#4768 (merged).
- Remaining: Read the sitemap status in Search Console and record it; run URL Inspection on the three pages by 2026-12-27; repeat the external agent read test and record the result.
- AC-01 **MET** Both sites added as URL-prefix properties in Search Console: Recorded evidence: the State (2026-12-20) section says both sites are verified as URL-prefix properties by the HTML meta tag.
- AC-02 **MET** Each site has the verification meta tag, deployed and verified: lu site/src/layouts/CourseLayout.astro:134 (56cbf7158b), kube src/layouts/Homepage.astro:38 (640ec3e038); a GET of both live home pages on 2026-12-22 returned the tag.
- AC-03 **UNKNOWN** Sitemaps submitted for both; Search Console shows pages discovered: Submission is recorded, but the last recorded Google status is 'Couldn't fetch'. Settle: Search Console, Sitemaps, read status and discovered pages for both properties.
- AC-04 **MET** Optional: Bing imports both sites: Recorded evidence: the State section says both were imported from Search Console and Bing read both sitemaps with status Success.
- AC-05 **NOT MET** External agent reads a biography page and a KubeDojo module page; recorded: No such result in the issue body or its only comment.
- AC-06 **UNKNOWN** Due 2026-12-22: Google sitemap status Success for both, else diagnose: On 2026-12-22 both sitemap-index.xml and sitemap-0.xml answer 200 application/xml (1,147 and 2,280 URLs). Google's status needs Search Console, Sitemaps.
- AC-07 **UNKNOWN** Due 2026-12-27: URL Inspection shows the three pages indexed or reason recorded: Nothing recorded yet and not due. Settle: Search Console, URL Inspection on the three URLs named in the issue.
- Note: The code part is done. The rest needs the Search Console login.

#### [lu#14139](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14139) [epics] Docs census: classify every docs/ file as current, stale or obsolete

- Action: **keep open**. PRs: lu#14142 (merged).
- Remaining: Decide delete, archive, merge or refresh for the 992 stale or obsolete rows, then file and link cleanup tickets by folder.
- AC-01 **MET** Census CSV, one row per tracked docs file, plus summary: docs/knowledge/inventory/docs-census-2026-12-20.csv (c2951df22c) has 1,538 rows, equal to git ls-tree of docs at census base c24e239378; the summary .md sits beside it.
- AC-02 **NOT MET** Decision per obsolete, duplicate or stale row, grouped into cleanup tickets: The census has only a proposed_state column. No disposition exists on main or in the issue; PR #14142 says it belongs to a later task.
- AC-03 **NOT MET** Cleanup tickets filed and linked: No linked tickets in the issue, and an issue search since 2026-12-20 finds none.
- Note: PR #14142 counts: 543 current, 926 stale, 66 obsolete, 3 unknown. main now tracks 1,480 docs files, so some rows already refer to removed files. AC-03 depends on the design in #14138.

#### [lu#14144](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14144) Stepaniv biography: open questions in «Після розповіді», glossary stresses and apparatus fixes; same check for all biographies

- Action: **keep open**. PRs: lu#14151 (merged), lu#14155 (merged), lu#14173 (merged), lu#14178 (merged), lu#14194 (merged), lu#14197 (merged), lu#14206 (closed).
- Remaining: Record on the issue that the repeated map stops on the Franko and Amelina pages are waived under the freeze decision in #14207 (or approve that one small fix), then close.
- AC-01 **MET** Three open questions built from the text, no recall questions: olena-stepaniv/entry.json exercises on main hold three stops (her platoon, the narrators, the two choices), each ending in an open question (d5dd023b87); same text on the live page.
- AC-02 **MET** Routine one-line transitions merged, facts unchanged: The entry has 197 paragraphs, down from 296; PR #14151 records that all 56 quoted spans were kept.
- AC-03 **MET** Every glossary entry has a ULIF-verified stress or a VERIFY mark: 25 of 26 need no further mark. The feminine khorunzha form has no ULIF entry; it is recorded with its reason in bio-series-baseline.json stressExemptions instead of a VERIFY mark.
- AC-04 **MET** No duplicate map stop; section names and Chmola entry match the sources: Script over entry.json: 53 stops, 0 repeated town and date pairs. PR #14151 records matching section headings and Chmola in the same position in both lists.
- AC-05 **NOT MET** All other live biographies checked for the same four defects and fixed: Duplicate map stops remain: Franko lists '1914 Lviv' and '1916 Lviv' twice in a row, Amelina repeats two stops. The fixes were in PRs #14204 and #14201, closed unmerged.
- AC-06 **MET** Cross-family Ukrainian review with Sources checks; live page checked: Recorded evidence: PR #14151 approved by gemini-4-neon-high (40 Sources calls) with a page check PASS; live reader review in the issue comment of 2026-12-21 09:01.
- Note: Franko, Amelina and Stepaniv were accepted and frozen on 2026-12-21 (#14207), so only the recorded waiver is missing. The series test has no duplicate-stop check. Hordiienko follow-up is #14209.

#### [lu#14149](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14149) Stus and Amelina biographies: open «Після розповіді», remove pipeline residue and duplicates; series check covers all seven

- Action: **keep open**. PRs: lu#14160 (merged), lu#14161 (merged), lu#14182 (merged), lu#14183 (merged), lu#14186 (merged), lu#14190 (merged), lu#14201 (closed), lu#14202 (closed).
- Remaining: Add series checks for store IDs, repeated adjacent notes, a copied glossary and en dashes used as dashes, and settle the en dashes left in quoted notes on frozen pages; or record that these checks are dropped, then close.
- AC-01 **MET** Both have open questions, no Yes/No, recall or wrong template labels: vasyl-stus and viktoriia-amelina entry.json exercises: three stops each with their own titles and open questions (252e445c3e, e8c794a19d).
- AC-02 **MET** Stus sources free of pipeline notes and store IDs; punctuation decided and applied: trail-post-bio-stus.test.ts:194 guards against editorial labels and record IDs; the punctuation rule (Pravopys 2019 section 164) is recorded in PR #14178.
- AC-03 **MET** Amelina notes grouped into ranges, one prefix style, duplicate glossary gone: trail-post-bio-amelina.test.ts:270-301 enforces ranges and prefix; the source sections are ev0, ev1, ev2, geog and credit, with no glossary copy.
- AC-04 **MET** Stus reading time, glossary stresses, correct map flags: The duration field shows about 17 minutes, all 12 glossary words are stressed, and 10 of 38 stops are flagged approximate.
- AC-05 **NOT MET** Series check also fails on store IDs, repeated notes, duplicate glossary, no reading time, en dashes: Of the 18 checks only 'paragraph-rhythm' (reading time) covers this list. None catches store IDs, repeated notes, a copied glossary or en dashes; Skovoroda, Franko and Amelina notes still have spaced en dashes.
- AC-06 **MET** Cross-family review, rendered pages checked, final read of all seven against Danylo: Recorded evidence: PRs #14160 and #14161 approved by gpt-6.2-sol with page checks PASS; PR #14199 fixes shared findings of the seven rendered reviews, whose method compares with Danylo.
- Note: Both pages are accepted and frozen (#14207). Pipeline markers are caught for all pages by trail-post-bio.test.ts:51, but raw store IDs only for Stus.

#### [lu#14177](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14177) Evaluate the Slovko Ukrainian WordNet (Dec 2026) against Ukrajinet for search_synonyms

- Action: **keep open**. PRs: lu#14179 (merged).
- Remaining: Judge sense quality on the 200-lemma sample, write the replace/supplement/skip recommendation, triage the flags with a Ukrainian review seat, show the owner, then offer the report upstream.
- AC-01 **NOT MET** 200-lemma comparison: coverage, sense quality, calques, checked in ULIF and VESUM: docs/research/2026-12-slovko-validation.md compares 200 lemmas on coverage (84 vs 135), VESUM validity and shadow flags, but has no sense-quality judgement and uses ULIF only as a coverage column.
- AC-02 **NOT MET** Recommendation: replace, supplement or skip, with numbers: No recommendation on main; the report itself lists it as open (line 139).
- AC-03 **NOT MET** If adopted, ingestion with provenance and search_synonyms preferring the better source: Depends on AC-02; git grep finds no Slovko use outside the validator, its test and the report.
- AC-04 **NOT MET** Reproducible validation of all 19,034 senses, triaged by a review seat, with findings file: The script and counts are on main (15dbe83f34, 7,615 senses flagged), but the report says review-seat triage has not happened.
- AC-05 **NOT MET** Report offered to the maintainers after the owner sees it: The report states nothing has been posted to Slovko.
- Note: The automated half of AC-01 and AC-04 is merged. The issue calls this spare-capacity work.

### machinery-infra (26, private repository: numbers only)

| Issue | MET | NOT MET | UNKNOWN | Action |
| --- | ---: | ---: | ---: | --- |
| [infra#778](https://github.com/agentic-machinery/machinery-infra/issues/778) | 5 | 8 | 2 | keep open |
| [infra#1113](https://github.com/agentic-machinery/machinery-infra/issues/1113) | 3 | 2 | 0 | keep open |
| [infra#1562](https://github.com/agentic-machinery/machinery-infra/issues/1562) | 2 | 1 | 0 | keep open |
| [infra#1639](https://github.com/agentic-machinery/machinery-infra/issues/1639) | 2 | 1 | 0 | keep open |
| [infra#1649](https://github.com/agentic-machinery/machinery-infra/issues/1649) | 2 | 3 | 0 | keep open |
| [infra#1650](https://github.com/agentic-machinery/machinery-infra/issues/1650) | 2 | 3 | 0 | keep open |
| [infra#1660](https://github.com/agentic-machinery/machinery-infra/issues/1660) | 3 | 1 | 0 | keep open |
| [infra#1725](https://github.com/agentic-machinery/machinery-infra/issues/1725) | 1 | 1 | 0 | keep open |
| [infra#1763](https://github.com/agentic-machinery/machinery-infra/issues/1763) | 4 | 3 | 0 | keep open |
| [infra#1790](https://github.com/agentic-machinery/machinery-infra/issues/1790) | 3 | 1 | 1 | keep open |
| [infra#1794](https://github.com/agentic-machinery/machinery-infra/issues/1794) | 2 | 1 | 0 | keep open |
| [infra#1858](https://github.com/agentic-machinery/machinery-infra/issues/1858) | 1 | 1 | 0 | keep open |
| [infra#2046](https://github.com/agentic-machinery/machinery-infra/issues/2046) | 2 | 1 | 2 | keep open |
| [infra#2060](https://github.com/agentic-machinery/machinery-infra/issues/2060) | 3 | 2 | 0 | keep open |
| [infra#2069](https://github.com/agentic-machinery/machinery-infra/issues/2069) | 2 | 1 | 0 | keep open |
| [infra#2144](https://github.com/agentic-machinery/machinery-infra/issues/2144) | 3 | 0 | 1 | keep open |
| [infra#2148](https://github.com/agentic-machinery/machinery-infra/issues/2148) | 5 | 0 | 1 | keep open |
| [infra#2170](https://github.com/agentic-machinery/machinery-infra/issues/2170) | 5 | 1 | 1 | keep open |
| [infra#2173](https://github.com/agentic-machinery/machinery-infra/issues/2173) | 9 | 1 | 0 | keep open |
| [infra#2186](https://github.com/agentic-machinery/machinery-infra/issues/2186) | 2 | 4 | 2 | keep open |
| [infra#2194](https://github.com/agentic-machinery/machinery-infra/issues/2194) | 2 | 3 | 0 | keep open |
| [infra#2217](https://github.com/agentic-machinery/machinery-infra/issues/2217) | 2 | 2 | 0 | keep open |
| [infra#2233](https://github.com/agentic-machinery/machinery-infra/issues/2233) | 2 | 1 | 1 | keep open |
| [infra#2275](https://github.com/agentic-machinery/machinery-infra/issues/2275) | 1 | 1 | 2 | keep open |
| [infra#2277](https://github.com/agentic-machinery/machinery-infra/issues/2277) | 2 | 1 | 0 | keep open |
| [infra#2282](https://github.com/agentic-machinery/machinery-infra/issues/2282) | 4 | 1 | 1 | keep open |

## 4. Closed but criteria not met (23)

### machinery (15)

#### [machinery#1390](https://github.com/agentic-machinery/machinery/issues/1390) Post-PR helpers: steward mode in full-stop, Trivial-tier readiness, author pre-PR check

- Action: **reopen, or file the remaining work**. PRs: machinery#2090 (merged), machinery#2101 (merged).
- Remaining: (1) Run steward mode on a live PR and record labels, ownership and comments before and after. (2) Build section 5: the steward takes over stranded work, ends with one outcome and cleans up, with one live example. (3) Count stranded items by cause in the weekly retro.
- AC1 **NOT MET** Read-only steward mode leaves labels, ownership and comments unchanged, shown on a live PR: agents_extensions/shared/skills/full-stop/SKILL.md:28-33 defines the mode and says it writes nothing, but no run on a live PR is recorded; the PR #2090 body leaves that demonstration for later.
- AC2 **MET** Bare full-stop hold path unchanged: PR #2090 (fdd90870) left the hold path text untouched. 4575ec07 (#2853) later shortened the skill deliberately.
- AC3 **MET** Trivial-tier PR is ready without a verdict; a rejected one is not: lu_machinery/publish/github.py:824-829 plus the shared rules delivery.md:103 and workflow.md:214 (fdd90870, 15d63408).
- AC4 **NOT MET** Steward takes over a live stranded item, reaches one outcome, then cleans up: The mode only reports. pr_ownership.py:96 says residual PRs "await steward slice 3". No takeover run and no weekly stranded-work count by cause is on record.
- AC5 **MET** Skill metadata lint passes; review of record: PR #2090 body records "Skill metadata OK"; #2090 approved by Grok at 6d2aa310, #2101 by Opus at 48b519dd, CI Gate green on both.
- Note: Issue has no AC ids; AC1-AC5 follow its Acceptance bullets. The closing comment covers only the mode, the Trivial tier and the pre-PR pointer. No follow-up issue for section 5 was found.

#### [machinery#1615](https://github.com/agentic-machinery/machinery/issues/1615) CODEQUAL Slice 1: forward-only CI Ruff collection and dispatcher-computed per-commit attribution in /api/fleet/model-stats

- Action: **reopen, or file the remaining work**. PRs: machinery#1621 (merged).
- Remaining: Schedule import-ruff-attempts with a recorded pilot start and show one collected interval in /api/fleet/model-stats?view=full, or record a decision not to run it.
- outcome **NOT MET** The Ruff collector runs on a schedule from a frozen pilot start: import-ruff-attempts exists (lu_machinery/api/model_stats_rows.py:3390), but git grep in machinery and infra finds no timer, unit or other caller that runs it.
- AC-01 **MET** A red first head stays recorded after a later head passes: tests/api/test_model_stats.py about :4330 keeps the first head as ruff_code_failure (f3bbe7d7).
- AC-02 **MET** Forward-only collection, same-head reruns, incomplete intervals reported: import_ruff_attempts in model_stats_rows.py:3166; tests/api/test_model_stats.py:4423.
- AC-03 **MET** Proven setup failure counts as infrastructure_failure before missing data: tests/api/test_model_stats.py:4237 bucket table.
- AC-04 **MET** Lint passed but a guard failed gets its own class: tests/api/test_model_stats.py:4237 bucket table.
- AC-05 **MET** Base-only findings kept apart from unresolved attribution: tests/api/test_model_stats.py:4237 bucket table and :4355 finding attribution.
- AC-06 **MET** Pass needs positive step evidence; failure needs PR-introduced findings: tests/api/test_model_stats.py:4237 bucket table and :4355 finding attribution.
- AC-07 **MET** Stable attempt identity across incomplete, complete and replay: tests/api/test_model_stats.py:4249.
- AC-08 **MET** Commit imported from main is not credited to the task: lu_machinery/dispatcher/git.py:1167-1200; tests/dispatcher/test_git_settlement_reads.py:364.
- AC-09 **MET** Commit from another unmerged branch stays unknown: tests/dispatcher/test_git_settlement_reads.py:364; tests/api/test_model_stats.py:4275.
- AC-10 **MET** Hook-only or trailer-only observation stays unknown: tests/api/test_model_stats.py:4275.
- AC-11 **MET** Takeover does not credit predecessor commits to the successor: tests/dispatcher/test_git_settlement_reads.py:364; tests/api/test_model_stats.py:4275.
- AC-12 **MET** Copied trailer, model-only settlement and joint work are excluded: tests/api/test_model_stats.py:4275.
- AC-13 **MET** Every metric shows numerator, denominator, pilot start and excluded classes: lu_machinery/api/model_stats_router.py:2955-2996 builds the projection with separate counts.
- AC-14 **MET** The three Amendment A1 cases pass: tests/api/test_model_stats.py:4423.
- AC-15 **MET** Exact-head cross-family approval, green CI Gate, queue landing, closeout: PR #1621: APPROVED by Grok at head 397fc6ae, CI Gate success on that head, merged through the queue as f3bbe7d7, PR branch gone.
- Note: All listed ACs are met; the gap is in the Outcome text. Without the schedule the ruff_quality figures have no source of data. No deployed collector output was found in readable state.

#### [machinery#1810](https://github.com/agentic-machinery/machinery/issues/1810) Routing budget shows the Cursor Grok Bot window and we measure what it meters

- Action: **reopen, or file the remaining work**. PRs: machinery#2093 (merged).
- Remaining: Record the total, auto, api and grok_bot readings before and after one Cursor Grok run, or record that the native Grok route makes the measurement unnecessary.
- AC-01 **NOT MET** Budget shows grok_bot with its reset; PR records what one Grok run moved: Shown: lu_machinery/api/state_router.py:3425 and tests/api/test_routing_budget.py:209. Not measured: PR #2093 body says grok_bot was not served and AC-01 is "partly open".
- AC-02 **MET** Exact-head cross-family approval, green CI Gate, queue landing, closeout: PR #2093: APPROVED by Grok at head fea7e84a, CI Gate success on that head, merged through the queue as e2a30b24, PR branch gone.
- Note: The closing comment says nothing is left, but the PR left the measurement open and no later record was found. Grok moved to its native route in 4c68a92d (#2155), so the measurement may no longer matter.

#### [machinery#1989](https://github.com/agentic-machinery/machinery/issues/1989) Issue-stream registry: the kube-dojo root 12556 was transferred, so Monitor lists it as missing

- Action: **reopen, or file the remaining work**. PRs: machinery#1996 (merged).
- Remaining: Record one line on the cause for each of roots 2836, 3079, 3120 and 4431. Today 3079 and 3120 are closed but still listed at issue_streams.yaml:82.
- AC-01a **MET** The kube-dojo registry root resolves to an open epic: issue_streams.yaml:91 and fleet_taxonomy.yaml:126 name learn-ukrainian issue 13636, which GitHub reports open.
- AC-01b **NOT MET** Census of the other four closed or missing roots is in the PR body: The #1996 body and comment never mention 2836, 3079, 3120 or 4431; its census covers only the kube-dojo entries. The issue comment has none either.
- AC-02 **MET** Exact-head cross-family APPROVE, green CI Gate, landed, closeout: Merged: #1996 c8d57ad7 (author openai, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
- Note: AC-01 is split in two here. The main fix is done. The closing comment says the PR carried the evidence, but the census is missing. Roots 2836 and 4431 are open. No closeout receipt is recorded on the issue.

#### [machinery#2005](https://github.com/agentic-machinery/machinery/issues/2005) Route disposable batch outputs through dispatcher-owned scratch

- Action: **reopen, or file the remaining work**. PRs: machinery#2018 (merged), infra#1877 (merged).
- Remaining: Record the producer list from the census (141 directories: 1 regenerable, 63 evidence or live, 77 unknown or mixed) with a disposition for each, and one settlement check with disposable, live and durable output.
- AC-01a **NOT MET** Each audited producer has a recorded disposition: The issue has no comment and the #2018 body counts only wording in three documents. No list of producers or their dispositions was found on the issue, PR or parent epic.
- AC-01b **MET** Changed disposable output uses the scratch lifecycle; durable output is kept: full-send/SKILL.md:32, tmp-retention.md:252-255, write-worker-boundary.md:160 and the infra dispatch helper :1458 send it to task scratch.
- AC-02 **MET** Exact-head cross-family APPROVE, green CI Gate, landed, closeout: Merged: #2018 5b630e63 (author anthropic, APPROVED by google). Exact-head review status and CI Gate success read from GitHub.
- Note: AC-01 is split in two here. Only guidance text changed. The settlement check in the Verify section is not recorded. No closeout receipt is recorded on the issue.

#### [machinery#2138](https://github.com/agentic-machinery/machinery/issues/2138) Release cut: run candidate checks before the tag and make the dry run opt-in

- Action: **reopen, or file the remaining work**. PRs: machinery#2156 (merged).
- Remaining: Make the dry run optional in the private release wrapper and its runbook, so a normal release makes one pass.
- AC-01 **MET** Candidate checks run before the tag; --dry-run is opt-in; post-publish checks kept: lu_machinery/release_cut.py:5098-5180 runs collection, key tests and Verify Agent Deployment before publish; docs/release.md:361-372,617-625.
- outcome **NOT MET** A release cut runs once instead of a dry run followed by a cut: The wrapper named in the issue's scope still makes a dry run before every cut, so the normal path still makes two passes
- AC-02 **MET** Exact-head cross-family APPROVE and green CI Gate; landed; closeout OK: Recorded evidence: PR 2156 APPROVED by claude-opus-5-5 at head 0891b85e, CI Gate SUCCESS on that head; merge 5820d928 is on main.
- Note: AC-01 and AC-02 are met for the public command. The closing comment named the wrapper as leftover work but gave no follow-up issue, and I found none.

#### [machinery#2140](https://github.com/agentic-machinery/machinery/issues/2140) Release PRs: dispatch their reviews automatically when the release cut opens them

- Action: **reopen, or file the remaining work**. PRs: machinery#2160 (merged).
- Remaining: Call release_cut dispatch-review for the private infra repository when a rehearsal-pin PR opens, and show one pin PR reviewed that way.
- AC-01a **MET** Adopt and post-release PRs get automatic review dispatch and custody: lu_machinery/release_cut.py:1348 record_release_pr_custody and :4538 _dispatch_cut_pr_review; review tasks named relrev-machinery-pr3038 show it in use.
- AC-01b **NOT MET** Rehearsal-pin PRs (third kind in the denominator) get automatic review dispatch: "dispatch-review" appears nowhere on infra main, and recent pin PRs 2219, 2227 and 2252 were reviewed by tasks started by hand.
- AC-02 **MET** Exact-head cross-family APPROVE and green CI Gate; landed; closeout OK: Recorded evidence: PR 2160 APPROVED by claude-opus-5-5 at head 909f847c, CI Gate SUCCESS on that head; merge ee9cfc1d is on main.
- Note: The closing comment named this as leftover work but gave no follow-up issue, and I found none.

#### [machinery#2188](https://github.com/agentic-machinery/machinery/issues/2188) Git cleanup after merge covers every fleet repo and proves branch safety by PR head

- Action: **reopen, or file the remaining work**. PRs: machinery#2189 (merged), machinery#2190 (merged).
- Remaining: Pass --fleet-repos in the managed unit definition for worktree cleanup, apply it, then record the leftover counts per repo.
- D1 **NOT MET** Hourly cleanup timer covers every fleet repo with a local checkout: The packaged unit passes --fleet-repos, but the managed unit definition that overrides it was not updated
- D2 **MET** Branch at a merged PR head deleted even under another name; unclear ones only listed: lu_machinery/orchestration/scheduled_worktree_cleanup.py on main; PR 2189, merge 5ba33b23.
- D3 **MET** 7-day archive sweep runs from the same timer: archive_expired_branches at lu_machinery/orchestration/scheduled_worktree_cleanup.py:1944.
- D4 **MET** /api/git/cleanup takes ?repo= with a class column, and the PR steward reads it: lu_machinery/api/git_hygiene_router.py on main; full-send/SKILL.md:89 tells the steward to read it.
- D5 **UNKNOWN** Leftover counts per repo reach 0: No counts are recorded after the change. Settle: GET /api/git/cleanup?repo=&lt;name&gt; on the Monitor for each fleet repo.
- Note: No criteria list on the issue, so D1 to D5 come from its scope and success measure. The definition on main was read, not the live unit. The closing comment says nothing waits on an install, but the timer does.

#### [machinery#2205](https://github.com/agentic-machinery/machinery/issues/2205) Daily issue-upkeep report: duplicates, already-fixed, ownerless and stale issues across the fleet

- Action: **reopen, or file the remaining work**. PRs: machinery#2207 (merged), machinery#3002 (merged).
- Remaining: Add the issue_upkeep step to the managed unit definition for the daily issue-quality report, apply it, and show a report with a fresh generated_at.
- D1 **MET** One run over all repositories gives a report with evidence per row: lu_machinery/hygiene/issue_upkeep.py; recorded evidence: a live run covered 8 repositories and 513 issues, exit 0.
- D2 **MET** Uses the shared GitHub client and budget; no GitHub writes: lu_machinery/hygiene/issue_upkeep.py is report-only through the shared client; reviewed in PR 2207 (merge 939e3b32).
- D3a **MET** Report readable through the Monitor API: lu_machinery/api/issues_router.py:297-309 serves /api/issues/upkeep.
- D3b **NOT MET** Runs daily from an existing timer: The packaged issue-quality unit runs it, but the managed unit definition that overrides it runs only the quality report
- Note: The criteria have no ids on the issue, so these are mine. The definition on main was read, not the live unit. The closing comment relied on an installer re-run, which the managed definition would overwrite.

#### [machinery#2342](https://github.com/agentic-machinery/machinery/issues/2342) feat(telemetry): count timeouts under their own failure codes

- Action: **reopen, or file the remaining work**. PRs: machinery#2347 (merged), machinery#2348 (merged).
- Remaining: Make the dispatcher read the codex_session_start_gate_failure line (reason timeout) from hook stderr and set timeout_code=startup_gate_timeout on the task record, with a test that starts from the hook output.
- AC-01a **MET** Deadline, silence, retry and lock timeouts each have their own code in the errors query: lu_machinery/telemetry/emit.py:798-837 and query.py:367; the dispatcher still writes the matched texts (worker.py:4409, host_admission.py:1241, git.py:524).
- AC-01b **NOT MET** Startup gate timeouts have their own code in the errors query: emit.py:806 needs timeout_code on the task record, but nothing in lu_machinery writes it; only a test does (test_telemetry_query.py:357). PR 2348 only prints a JSON line on hook stderr.
- AC-02 **MET** Review APPROVE and green CI Gate on the same head; landed; closeout OK: Recorded evidence: PR 2347 APPROVED on head 1085eb56 by claude-opus-5-5, CI Gate green on that head; 350e8ca7e on main, branch deleted.
- Note: AC-01 is split in two. PR 2347 said AC-01 was pending the producer in 2343; PR 2348 for 2343 called the dispatcher capture a separate follow-up. Both cards are closed and a search found no issue for it.

#### [machinery#2436](https://github.com/agentic-machinery/machinery/issues/2436) Placed write worker cannot deliver: a refused landing drops the commit and the worker cannot message the CTO

- Action: **reopen, or file the remaining work**. PRs: machinery#2456 (merged), machinery#2562 (merged).
- Remaining: On a refused placed landing, record separate reasons for a leak finding, a scan failure and a scan timeout (lu_machinery/dispatcher/git.py:1852-1913, :2144-2146). Make that gate judge only the lines the range adds: it still scans whole touched files.
- AC-01 **NOT MET** A refused placed landing leaves an importable bundle and a typed reason in the record: Bundle kept (dispatcher/placement.py:1502-1524). Reason not typed: dispatcher/git.py:1852-1913 maps leak, timeout and scan failure to one opsec_refused; PR #2562 says classification is out of its scope
- AC-02 **MET** A peer worker's message to the CTO seat is delivered: 108a224e (#2456) lu_machinery/fleet_comms/peer_relay.py; tests/fleet_comms/test_peer_relay.py:81
- AC-03 **MET** Exact-head cross-family APPROVE, green CI on the same head, landed: PR #2562 head 4e1cb3e3: google APPROVED, checks green, merged 4d552a50
- Note: The reported string placement_landing_refused:opsec is still all the record shows. The added-lines scope came in the 12-10 comment. The closing comment cites only the bundle test. I found no follow-up issue.

#### [machinery#2649](https://github.com/agentic-machinery/machinery/issues/2649) CTO start probe: prove a provider can start before handoff or install is trusted

- Action: **reopen, or file the remaining work**. PRs: machinery#2653 (merged).
- Remaining: Extend the census test and probe() to the read-only refusals of the current start path: cto_service.py (CTO_PROFILE_INVALID, CTO_LAUNCH_POLICY_INVALID, CTO_PAUSE_UNVERIFIED, CTO_PROVIDER_INVALID, empty role) and launchers/codex.sh (CTO_CODEX_ROLE_UNVERIFIED).
- AC-01 **NOT MET** Probe covers every start refusal for both providers; census test fails on a new uncovered code: Census test (tests/orchestration/test_cto_start_probe.py:36) reads only the old sources. Since 3a104a34 starts run through ops/cto_service.py, whose new refusals are in neither the probe nor the census
- AC-02 **MET** Independent exact-head approval, green CI Gate, queue landing, closeout: PR #2653: google-family APPROVED on head fcaf4f647, merge-queue CI Gate 49049607149 green, on main as a7e9c206
- Note: AC-01 was met at a7e9c206 for the three sources it named; host match on 0.1.119 is recorded evidence. The gap came with #2842, three days later. cto/references/startup.md:16 and open machinery-infra#2069 still rely on the probe. No issue tracks the gap.

#### [machinery#2954](https://github.com/agentic-machinery/machinery/issues/2954) Report daily model tokens per coordinator shift

- Action: **reopen, or file the remaining work**. PRs: machinery#2964 (merged), machinery#2993 (merged).
- Remaining: Record one real completed shift for each of Codex, Claude and AGY, comparing the report row with the raw counters in its task record.
- AC-01 **MET** Inventory shifts per UTC day with a stable denominator: coordinator_shift_report.py:916 build_coordinator_shifts anchors on started_at and adds unreported rows for expected streams (:1217).
- AC-02 **MET** Normalize cache counters; one replay-safe report over Fleet: normalize_usage (:206) handles Codex, Claude and AGY; process_report.py:581 embeds the section and the managed daily process-report job publishes it with a day key.
- AC-03 **NOT MET** Reconcile at least one real complete shift per harness to its counters: Only fixtures and synthetic probes are recorded: the issue cites 4 fixture test suites, and both PR #2964 reviews describe synthetic stores. No real shift is named.
- Note: Code and daily delivery are in place. The gap is the real-shift reconciliation AC-03 asks for; its other parts (duplicates, UTC boundaries, missing counters) are tested.

#### [machinery#3112](https://github.com/agentic-machinery/machinery/issues/3112) Signal handling slice 1: registry, handler loop and action ledger, starting with overdue decisions and telemetry completeness

- Action: **reopen, or file the remaining work**. PRs: machinery#3126 (merged), machinery#3142 (merged).
- Remaining: Build and test the owner alert for a CTO seat idle over 20 minutes with unread mail (or return it to #3091). Also schedule `lu_machinery.signals tick`: no timer runs it in this repo or the infrastructure repo.
- AC-01 **MET** CI-enforced signal registry with coverage and runbook: config/signals.yaml (12 signals), signals/coverage.py, docs/runbooks/signals.md, tests/signals/test_registry_and_coverage.py (8bc2fd29).
- AC-02 **MET** Single bounded non-LLM loop; no automatic acts: signals/loop.py run_tick; ALLOWED_ACT_HANDLERS is empty (signals/types.py:56); tests/signals/test_loop_integration.py.
- AC-03 **MET** Append-only PostgreSQL ledger: signals/schema.sql:81-102 triggers and REVOKE; tests/signals/test_ledger_postgres.py.
- AC-04 **MET** First detectors: overdue decisions, telemetry, health, CLI signed out: signals.yaml:16, :49, :80 and :137 bind the four coded detectors in signals/detectors/.
- AC-05 **MET** Escalation by Fleet and standalone email only, clean payloads: signals/notify.py: STARTTLS email and Fleet notifier; tests/signals/test_detectors_and_notify.py.
- AC-06 **MET** Closure gate for owner problems, ack and accept: signals/ledger.py and the CLI; tested in test_ledger_postgres.py and test_loop_integration.py.
- AC-07 **MET** Dead-man heartbeat and immediate escalation: notify.py:485 ping_external_heartbeat; signals.yaml:135 operator-cli-signed-out.
- 3091-AC-03 **NOT MET** Carried in: CTO seat idle with unread mail over 20 min alerts the owner: Not built: its signal entry has detector null (signals.yaml:399-433), and context_guard.py:66-69 says no owner alert is triggered. #3091 says this issue owns it.
- Note: The body calls the detector and the timer, email and overlay setup follow-up work, but no follow-up issue was found. So the "live" part of the outcome is not shown either. 0.1.143 does not contain this code.

#### [machinery#3118](https://github.com/agentic-machinery/machinery/issues/3118) Peer placement: every agent has the same working tools as on the primary, with a repeatable check

- Action: **reopen, or file the remaining work**. PRs: machinery#3131 (merged), machinery#3124 (closed).
- Remaining: File or fix D1 (deploy drift), D2 (skill counts), S1 (zizmor pin) and S2 (no machinery venv), each with an owner. Turn the census into a committed check that compares placements and fails on drift.
- AC-01 **MET** Census table committed with commands and no private details: docs/research/2026-12-20-peer-tool-parity.md, sections 2 and 6 (8c7d080a).
- AC-02 **NOT MET** Each mismatch filed as an issue or fixed, with owner: Section 4 lists D1, D2, S1 and S2 with no issue, only private proposals. Searches of issues created since 2026-12-20 find none for them.
- AC-03 **NOT MET** Census is a repeatable check that fails on drift: The document says AC-03 is out of scope. The script exists only as text in the document; it reports values and nothing runs it.
- Note: PR #3131 said "Refs, does not close", yet its merge closed the issue. Boxes are unticked. #3140 (for #3073) adds a daily tool test per role and server, which covers part of AC-03 but not versions, skills or hooks.

### kube-dojo.github.io (3)

#### [kube#2310](https://github.com/kube-dojo/kube-dojo.github.io/issues/2310) [Content upgrade G02] Require revision-bound source evidence for acceptance

- Action: **reopen, or file the remaining work**. PRs: kube#2318 (merged), kube#2323 (merged), kube#2330 (merged), kube#2499 (merged), kube#2569 (merged), kube#2591 (merged), kube#2636 (merged), kube#3737 (merged), kube#4119 (merged), kube#4121 (merged).
- Remaining: Load docs/content-upgrade/page-reviews.json once per build_tracks_readiness call (scripts/local_api.py:2500) instead of once per module through bind_page, and keep the fail-closed results the same.
- D1 **MET** Publish a split plan after inspecting current schemas; no parallel status system: Recorded evidence: split plan comment of 2026-09-04 on the issue; receipts live inside the existing ledger docs/content-upgrade/page-reviews.json.
- D2 **MET** Schema-versioned receipt bound to page, seed, sources, verifier and completed run: scripts/quality/source_acceptance.py:21-22 schema v1; evaluate_source_acceptance checks page_digest, seed_digest, source snapshot digests, verifier family and run identity (6919fd831, d67b063ac).
- D3 **MET** Fail closed on missing, stale, empty, failed, partial or same-family receipts: source_acceptance.py:523-682 rejects each case by name (receipt_missing, page_digest_stale, coverage_empty, coverage_omitted, claim_verdict, run_status, reviewer_not_independent).
- D4 **MET** Only a complete positive receipt can accept; frontmatter or injection cannot: pipeline.py:571 leaves source_acceptance unverified; dispatch_388_pilot.py:628-640 rechecks PR-head bytes and holds; tests/test_source_acceptance.py:55 test_frontmatter_and_injection_cannot_bypass.
- D5 **MET** Evidence-bound API/status reporting and a controlled promotion operation: content_coverage.py and local_api.py:2572 report source_accepted; promotion is a reviewed ledger PR guarded by acceptance_guard.py (8921d1d83). bind_page accepted all 4 modules I re-ran.
- D6 **MET** Deterministic adversarial and valid-path fixtures, not claimed as real source proof: tests/test_source_acceptance.py:51,82,88,112,133,154 cover the valid, adversarial, stale, PR-head, held-publication and readiness cases; :51 is named "is_not_real_source_proof".
- D7 **MET** Document migration, backfill and rollback boundaries: docs/content-upgrade/evidence-and-acceptance.md:55-130 (loss, re-stamp, reclassification, rebind records) and :263-277 (failed smoke, revert, recovery PR); old rows kept as superseded_pages in the ledger.
- D8 **MET** Justified not-applicable (N/A) binding: Lab N/A is accepted only with lead justification (content_coverage.py:190, source-receipt-procedure.md:790). Source N/A is refused; 8 index pages went through normal receipts instead.
- D9 **NOT MET** Batch-load the ledger in legacy readiness before broad ledger growth (issue body queue): local_api.py:2571 calls bind_page per module and bind_page re-parses the whole ledger (source_acceptance.py:462). Ledger is now 19.7 MB: about 0.2 s per call, 832 modules, so minutes per build.
- Note: No AC list; criteria come from the body. The receipt gate itself is complete. The only gap is D9, a named speed follow-up that affects /api/tracks/readiness, not acceptance. I found no other issue that carries it. Sub-issues: 3 closed, 0 open.

#### [kube#4005](https://github.com/kube-dojo/kube-dojo.github.io/issues/4005) Kubernetes API reference links use the current kubernetes.io paths

- Action: **reopen, or file the remaining work**. PRs: kube#4041 (merged).
- Remaining: Replace the old links in 6 uk pages (CKA 3.2 and 5.6, CKAD 5.1 and 5.2, KCNA 1.7, Kubernetes Basics 1.5), in English Kubernetes Basics 1.8 line 656, and in the daily packs kubernetes-basics-module-1.7.ts:75 and 1.8.ts:68.
- AC-01 **NOT MET** Every old-path API reference link is replaced by its live-checked target: git grep kubernetes-api/service-resources/ on main returns 14 lines: 11 in 6 Ukrainian pages never converted, plus 3 English lines added later by 71bfab9e3, 87e071461 and 875f9012e.
- AC-02 **MET** Exact-head cross-family review APPROVE and green CI on the same head; landed: PR 4041: recorded APPROVED on final head e234287e; every CI check that ran succeeded; merged as e0af6de15.
- Note: Low impact: the old URLs still redirect (301). The issue scope covers all of src/content/docs and src/data; PR 4041 left the uk pages as a follow-up here, and I found no other issue for them. Editing English KB 1.8 changes an accepted page digest.

#### [kube#4100](https://github.com/kube-dojo/kube-dojo.github.io/issues/4100) [Content upgrade] Report recorded acceptance on the Quality page and retire the legacy completion routes

- Action: **reopen, or file the remaining work**. PRs: kube#4745 (merged), kube#4744 (closed).
- Remaining: Show accepted original modules and accepted hubs as separate counts on the Quality page, show book progress or a typed unavailable state, and add the fixture test; or record on the issue that the all-pages count replaces this.
- AC-01 **NOT MET** Modules and hubs shown separately on a staged-like fixture; health, route retirement, book isolation: Routes retired, module detail reads coverage. But static/quality-coverage.js shows one all-pages count: no module/hub split, no book progress state, no 0/831 plus 4 hubs fixture.
- AC-02 **MET** Independent review APPROVE, green CI, landed: Recorded evidence: PR 4745 APPROVED by a OpenAI-family reviewer on head 5fa91293, fleet/cross-family-review and all CI checks green; merged 98e16532a, on main.
- AC-03 **MET** Results linked on #2274, clean closeout: Recorded evidence: #2274 comment of 2026-12-17T05:04:20Z gives 54 of 1,092 pages accepted and names PR 4745 and the retired routes.
- Note: scripts/quality/content_coverage.py:259 computes original_modules counts, but no page shows them. The closing comment explains only the 831 total, not the hub split or book state. run_388_batch.py and the three routes are gone (404 test on main).

### learn-ukrainian.github.io (3)

#### [lu#9160](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9160) [11151][practice] Live practice glosses carry Soviet-era example quotations (e.g. «агітація і пропаганда», 1957 citations)

- Action: **reopen, or file the remaining work**. PRs: lu#11885 (merged), lu#11892 (merged).
- Remaining: Regenerate and publish the practice deck without the legacy glosses, then record the live checks (daily, Mixed, direct entry, resumed, cached). Either add this to #10672, which today lists #9160 as a non-goal, or reopen.
- AC-01 **MET** No prohibited quotations, Soviet citations or SUM-11 meanings in learner-facing gloss fields: Generator emits empty gloss fields (generate_practice_deck.py:2280); srs.ts:105 blanks both on load, also in the deployed bundle. The raw served B1 file still has 40 glosses citing 1957.
- AC-02 **MET** Every retained meaning has positive support; per-mechanism evaluation: Met by full withdrawal: zero retained meanings and zero admission mechanisms (docs/practice/meaning-source-9160.md, Accounting; srs.ts:88 MEANING_MODES_ENABLED = false).
- AC-03 **MET** Retained/withheld and mode-availability counts by level and reason: docs/practice/meaning-source-9160.md table: 6,217 of 6,217 withheld (A1 1,496, A2 1,511, B1 1,505, B2 1,040, C1 665), one stated reason.
- AC-04 **MET** Exact-head cross-family APPROVE, same-head CI, merge and cleanup: PR #11885 head f771c1663e: two Ukrainian-profile APPROVED reviews, CI Gate SUCCESS (2026-10-28); merged 1c2a48a41f; head branch gone.
- AC-05 **NOT MET** Regenerated deck published, old deck replaced, live checks incl. cache and resume: Pointer and live site still serve deck d26500bb (pointer last changed 2026-10-28, 1f9751b6e5): B1 has 1,505 raw glosses, 40 citing 1957. No live check is recorded.
- Note: Learners no longer see the old meanings. The gap is the data still served and the missing live proof; the issue said merged code alone is not enough. The closing comment moves nothing, and #10672 excludes it.

#### [lu#13562](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13562) word cards: recover the #9401 123 source cases and clear the source baseline with zero gaps

- Action: **reopen, or file the remaining work**. PRs: lu#13573 (merged), lu#13567 (closed).
- Remaining: Decide the open source gap G-KARAVANSKY: assign it to an open issue, or drop it from the required-source matrix with a reason, so the baseline can be cleared.
- AC-01 **MET** 123-case cohort rebuilt; cutoff, method, input hashes in receipt; zero gaps over the cohort: source-baseline-legacy123-rebuild.json: 123 legacy members, rebuilt_legacy123_gap_count 0, unreconstructable_count 0, cutoff, queries and input hashes recorded.
- AC-02 **MET** Independent Opus check of the accounting receipt recorded in the PR: Recorded evidence: closing comment cites two independent checks with PASS at f4db23cc, the merged head of PR #13573.
- AC-03 **MET** Exact-head cross-family APPROVE, green CI Gate on same head, landed, closeout OK: PR #13573 head f4db23ccde: cross-family APPROVED (openai, Ukrainian profile, 2026-12-01) and CI Gate SUCCESS on that head; merged eebf615fa1; head branch gone from remote.
- outcome **NOT MET** Full source baseline has zero gaps, so word-card source data is cleared for certification: Same receipt: status INCOMPLETE_DIAGNOSTIC, gap_count 1 (G-KARAVANSKY), programme_completeness UNRESOLVED, and note R3 says the data is not cleared.
- Note: Judgement call: the narrowed ACs are met, the title and outcome are not. The closing comment sends the gap to #8791, but #8791 closed on 2026-10-18 and never names Karavansky; #9401 is closed as not planned.

#### [lu#14109](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14109) Adopt A1 plan v5 and remove the superseded A1 plans

- Action: **reopen, or file the remaining work**. PRs: lu#14113 (merged).
- Remaining: Give AC-05 an owner before the old A1 pages are removed: a redirect table from every /a1/\* and /a1-v1/\* URL to its v5 lesson or the A1 index, plus a test that fails when a listed URL stops resolving. A new small issue is enough.
- AC-01 **MET** Approved v5 package in plans/a1-plan-v5 with checksums and provenance: sha256sum -c passes for all 70 files on main; 64 lesson files; PROVENANCE.md is present.
- AC-02 **MET** Old A1 plans removed; two reused JSON files kept: All named paths are gone from main; plans/a1-plan-v4-clips.json and plans/a1-sound-index.json remain.
- AC-03 **MET** No reference to a removed file remains: git grep on main for the 614 paths deleted by befe9554f7 finds nothing.
- AC-04 **MET** CI green and the published site keeps working: Recorded evidence: CI Gate and Frontend green at cca3536660, APPROVED (Google). Old A1 pages are still built from site/src/content/docs/a1 and a1-v1.
- AC-05 **NOT MET** Old A1 URLs redirect to v5 lessons or the A1 index, with table and test: site/astro.config.mjs has no A1 redirect, and no redirect table or URL test exists. Today the old pages still answer because their content was kept.
- Note: AC-05 is unticked and appears to have been added after closing (issue last edited 16 h after the merge). No open issue was found that owns it. Harm starts only when old pages are removed.

### machinery-infra (2, private repository: numbers only)

| Issue | MET | NOT MET | UNKNOWN | Action |
| --- | ---: | ---: | ---: | --- |
| [infra#1049](https://github.com/agentic-machinery/machinery-infra/issues/1049) | 1 | 1 | 1 | reopen, or file the remaining work |
| [infra#1719](https://github.com/agentic-machinery/machinery-infra/issues/1719) | 4 | 1 | 0 | reopen, or file the remaining work |

## 5. Closed, but a needed check was never recorded (13)

### machinery (10)

#### [machinery#1814](https://github.com/agentic-machinery/machinery/issues/1814) Full-access read-only AGY review attempt crashes with AgyHookConfigError

- Action: **run the missing check**. PRs: machinery#1817 (merged).
- Remaining: Run one bound read-only AGY review attempt on the installed release and check that dispatch.py status for that task reads done.
- AC-01 **UNKNOWN** A full-access read-only AGY review attempt starts and settles done: Fix and test are on main (agy_hook_config.py:560-590, tests/test_repo_root.py:532), but PR #1817 left the live run for after the release and no record of one was found.
- AC-02 **MET** Exact-head cross-family approval, green CI Gate, queue landing, closeout: PR #1817: APPROVED by GPT Sol at head 5a499af0, CI Gate success on that head, merged through the queue as a988f88d, PR branch gone.
- Note: The root cause and a test that fails without the fix are recorded in PR #1817. The merge closed the issue automatically, before the live run.

#### [machinery#1940](https://github.com/agentic-machinery/machinery/issues/1940) Process report: name the cause of every PR CI failure from the uploaded test results

- Action: **run the missing check**. PRs: machinery#1947 (merged), machinery#2080 (merged), machinery#2082 (merged).
- Remaining: Run python -m lu_machinery.telemetry.process_report --scope all on the installed release and confirm no unknown kind among PR CI failures observed after 3c54368d; record the reading.
- AC-01a **MET** Three fixtures: failed node, wrong attempt, lint beside clean XML: PR #1947 records the three fixtures failing on base and passing; process_report.py:240 _failure_kind; keeper stages JUnit at merge_queue_keeper.py:2700-2756; 3c54368d adds shard XML.
- AC-01b **UNKNOWN** After install the live report names every new failure (no unknown): No such reading found. The last recorded one, PR #2082 on 2026-12-04, shows 26 of 26 unknown. Settle: python -m lu_machinery.telemetry.process_report --scope all
- AC-02 **MET** Exact-head review APPROVE, green CI Gate, queue landing, closeout: #1947 (2e5b2eeb, claude-opus-5-5), #2080 (69972978, gemini-4-neon-high) and #2082 (c843e571, grok-4.7) each have an exact-head APPROVE and CI Gate SUCCESS; all merged.
- Note: The closing comment says no criterion waits on an install or live check, but Verify and PR #1947 both require a post-install report. Code still allows kind unknown when evidence is missing. AC-01 split here into fixtures and live result.

#### [machinery#1951](https://github.com/agentic-machinery/machinery/issues/1951) Process report: prune staged CI JUnit attempt directories older than the report window

- Action: **run the missing check**. PRs: machinery#1963 (merged).
- Remaining: On the installed release run python -m lu_machinery.maintenance.batch_state_retention (dry run, then --apply) once attempts are over 15 days old, then process_report --scope all; record that no in-window failure became unknown.
- AC-01 **MET** Retention tool lists and removes expired JUnit attempts only: maintenance/batch_state_retention.py:55 default 15 days, :699-1079 inspect/remove; tests/maintenance/test_batch_state_retention.py:904 and :1076 (c9bfabd3).
- AC-02 **UNKNOWN** Post-install dry run lists candidates; report after --apply has no new unknown: Only a dry run with an empty candidate list is recorded (2026-12-04); no report after --apply. Settle: batch_state_retention dry run, --apply, then process_report --scope all.
- Note: The closing comment replaced AC-02 with 'reviewed and landed through the queue'. A fixture test covers the same behaviour, and scheduled_worktree_cleanup.py:2521-2541 applies the prune on its runs, so evidence should now exist on the host.

#### [machinery#2114](https://github.com/agentic-machinery/machinery/issues/2114) Dispatch workers log EBUSY rename errors (x27 in one day): find the writer and fix or classify

- Action: **run the missing check**. PRs: machinery#2116 (merged).
- Remaining: Read one daily error digest dated after the release with 175c666b was installed and record that it has zero EBUSY rename kinds.
- AC-01 **MET** Source of every EBUSY rename in the 7-day window named: Recorded evidence: PR 2116 census finds 100 lines in 99 tasks, all the Cursor CLI renaming its auth.json in read-only runs.
- AC-02a **MET** Rename made safe, with a test naming the defect class: lu_machinery/dispatcher/write_boundary.py:370 and tests/dispatcher/test_write_boundary.py:882 on main.
- AC-02b **UNKNOWN** The next daily digest shows zero EBUSY kinds: No digest result is recorded on the issue, the PR or in later issue data. PR 2116 left this check for after merge and install. Settle: python -m lu_machinery.telemetry.query --scope all errors --hours 168
- AC-03 **MET** Exact-head cross-family APPROVE and green CI Gate; landed; closeout OK: Recorded evidence: PR 2116 APPROVED by grok-4.7 at head 7433d455, CI Gate SUCCESS on that head; merge 175c666b is on main.
- Note: The closing comment says no criterion waits on a release or live check, but AC-02 does.

#### [machinery#2325](https://github.com/agentic-machinery/machinery/issues/2325) fix(dispatcher): placed runs name their product checkout on the peer

- Action: **run the missing check**. PRs: machinery#2333 (merged), machinery#2365 (merged), machinery#2375 (merged).
- Remaining: Record one settled learn-ukrainian read-only task that ran on the peer after PR 2365: look up /api/telemetry/v1/tasks on the main host, or run dispatch --server &lt;peer&gt; --mode read-only for that repository.
- AC-01 **MET** Placed run of either registered repository gets its own clone as product root; others refuse: tests/dispatcher/test_hands_ssh.py:282 drives both clones without the environment variable and an unregistered one (PR 2333, f376c43c2); exec path in hands_serve.py:884.
- Outcome **UNKNOWN** A read-only task placed on the peer starts its provider, for both repositories: The card records a machinery canary pass and a learn-ukrainian failure on 0.1.103. PR 2365 fixed the cause, but no later learn-ukrainian canary is recorded. Settle: see remaining.
- AC-02 **MET** Review APPROVE and green CI Gate on the same head; landed; closeout OK: Recorded evidence: PR 2333 APPROVED on head e37453a9 by claude-opus-5-5, CI Gate green on that head; f376c43c2 on main, branch deleted. PRs 2365 and 2375 likewise.
- Note: The body said the issue stays open until learn-ukrainian passes. The bulk closing comment said nothing waits on a live check, which contradicts it, and cites only PR 2333. The code fix is on main (test_write_boundary.py:542).

#### [machinery#2341](https://github.com/agentic-machinery/machinery/issues/2341) fix(dispatcher): placed Claude runs fail on the peer with FileNotFoundError

- Action: **run the missing check**. PRs: machinery#2344 (merged).
- Remaining: Record one settled Claude read-only task that ran on the peer after PR 2344: look up /api/telemetry/v1/tasks on the main host, or run dispatch --server &lt;peer&gt; --agent claude --mode read-only.
- AC-01 **UNKNOWN** Root cause found and fixed, so a placed Claude read-only run starts its provider: Cause and fix are on main (93721fe91; tests/dispatcher/test_hands_ssh.py:361 reaches the provider start). No live placed Claude run after the fix is recorded. Settle: see remaining.
- AC-02 **MET** Failed placed exec logs a stable reason code and path category: lu_machinery/dispatcher/hands_serve.py:974-975 logs reason and path category; _path_category :1009 never returns the path.
- AC-03 **MET** Review APPROVE and green CI Gate on the same head; landed; closeout OK: Recorded evidence: PR 2344 APPROVED on head 34c84370 by gpt-6.2-sol, CI Gate green on that head; 93721fe91 on main, branch deleted.
- Note: The card asked for a Claude canary after release; the bulk closing comment says no live check was needed. PR 2344 also names a missing account binding file on the peer for one Claude account; infra PR 2206 (b2320819) later added it.

#### [machinery#2953](https://github.com/agentic-machinery/machinery/issues/2953) Wake coordinators for decisions and automate routine status

- Action: **run the missing check**. PRs: machinery#2965 (merged).
- Remaining: Check for a live schedule: `systemctl --user list-timers --all / grep -i coordinator-watch`, and look for recent Fleet messages from sender coordinator-watch. If none, schedule `fleet_comms coordinator-watch --apply`.
- AC-01 **UNKNOWN** Coordinator report for every stream at its normal cadence, without model calls: Code exists (coordinator_watch.py:878, CLI fleet_comms/cli.py:1725, dry run by default), but no timer, service or other caller runs it in this repo or the infrastructure repo.
- AC-02 **MET** Routine mail and PR/CI events summarized; one wake per real exception: coordinator_watch.py:711 classify_pr_ci_events and seat_wait routine-mail rules; end-to-end test in tests/fleet_comms/test_seat_wait.py (271a7452).
- AC-03 **MET** Independent evidence for normal, blocking, stale and replaced-owner cases: Recorded evidence in PR #2965: test matrix plus APPROVED round 3 review at head 6af5e304.
- Note: The code is complete and tested; what is unproven is that anything runs it. The outcome (routine reporting moved out of model turns) depends on that.

#### [machinery#3012](https://github.com/agentic-machinery/machinery/issues/3012) Releases: automatic batched 04:00/17:00 UTC windows with Neon adoption review and canary-first rollback

- Action: **run the missing check**. PRs: machinery#3020 (merged).
- Remaining: On the release host, confirm that scheduled_cut and rollout.enabled are true and that the advance step runs. Then record one real window release.
- AC-01 **MET** 04:00/17:00 UTC windows cut only with runtime changes and green main: release_cut.py:1675 and release_advance.py:1181; tests test_release_cut.py:7088, :7142 (docs only) and :7186 (red or pending CI).
- AC-02 **MET** Adoption review goes to Neon on AGY b: release_cut.py:121-123 and :1136 prefer gemini-4-neon-high on b when the resolver marks it eligible; otherwise the resolver seat is kept.
- AC-03 **MET** Canary first, health checks, rollback, alert on failure, one success notice: release_advance.py:1031 run_canary_rollout; tests test_release_advance.py:2160, :2209 (canary failure) and :2263 (main failure).
- AC-04 **MET** release.md and release-advance runbook updated in the same PR: 977feed4 changes docs/release.md and docs/runbooks/release-advance.md.
- AC-05 **MET** Reviewed exact head, green CI, landed: PR #3020 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
- outcome **UNKNOWN** Automatic releases actually run in the two windows: scheduled_cut defaults to false (release_advance.py:144) and no enabling configuration or run is recorded. No window release is recorded yet.
- Note: All listed criteria are met in code and tests. The code first shipped in 0.1.142; the only later release, 0.1.143, was published at 22:43 UTC, outside both windows.

#### [machinery#3044](https://github.com/agentic-machinery/machinery/issues/3044) Reviewers on server 2 can read GitHub checks and logs

- Action: **run the missing check**. PRs: machinery#3065 (merged).
- Remaining: Name one placed PR review done on release 0.1.142 or later whose text cites a check run it read, and link it on the issue.
- AC-01 **MET** Placed reviewer reads PR, checks and a failed job log; test guards the relay: de21fece allows the public read-only gh shim when --pr is set; tests/dispatcher/test_placed_github_read.py:15.
- AC-02 **UNKNOWN** One real placed review cites a check run it read: The box is ticked, but the closing comment calls it a residual for after the next install, and PR #3065 says it "remains open". No such review is recorded on the issue.
- AC-03 **MET** Reviewed exact head, green CI, landed: PR #3065 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
- Note: The fix is in releases 0.1.142 and 0.1.143. The daily tool-readiness check (#3140) tests a GitHub PR read per server, not check runs or logs.

#### [machinery#3156](https://github.com/agentic-machinery/machinery/issues/3156) Dispatched worker commits fall back to "LU Unattributed" instead of the model family identity

- Action: **run the missing check**. PRs: machinery#3157 (merged).
- Remaining: After a release newer than 0.1.143 is installed, run `git log --grep="LU Unattributed" --since=&lt;install time&gt; origin/main` in the product repo and expect no worker commits.
- AC-01 **MET** Worker commits carry the family identity for all providers: dispatcher/environment.py child_env applies git_identity_env for workspace-write runs; opencode sets it for its wire model (6f5482ac).
- AC-02 **MET** Test fails when the worker environment lacks the identity: tests/dispatcher/test_environment.py, added in 6f5482ac.
- AC-03 **UNKNOWN** A squash merge of a worker PR shows no "LU Unattributed" co-author: The only proof is 6f5482ac in machinery, where 0 of 241 commits in the week before had the trailer. In the affected product repo, 12 of 14 commits after the fix still have it.
- Note: The fix is not in the latest release (0.1.143), which probably explains the product commits. The closing evidence came from a repo that never showed the defect.

### machinery-infra (3, private repository: numbers only)

| Issue | MET | NOT MET | UNKNOWN | Action |
| --- | ---: | ---: | ---: | --- |
| [infra#1801](https://github.com/agentic-machinery/machinery-infra/issues/1801) | 2 | 0 | 2 | run the missing check |
| [infra#1837](https://github.com/agentic-machinery/machinery-infra/issues/1837) | 2 | 0 | 1 | run the missing check |
| [infra#2228](https://github.com/agentic-machinery/machinery-infra/issues/2228) | 1 | 0 | 1 | run the missing check |

## 6. Duplicates and obsolete issues (6)

### machinery (2)

#### [machinery#14](https://github.com/agentic-machinery/machinery/issues/14) [EPIC][kube-dojo] kube-dojo lane: coordinating stream for kube-dojo/kube-dojo.github.io#2272

- Action: **duplicate of lu#13636**. PRs: lu#12559 (merged), machinery#1996 (merged).
- outcome **NOT MET** kube-dojo#2272 is complete, or the lane is retired: kube#2272 is still open and the lane is active: issue_streams.yaml:91 on main registers epic 13636 for kube-dojo.
- Note: Replaced by lu#13636 (open, same purpose and done-when); its body says it replaces this issue. The registry moved to 13636 in c8d57ad7ca95. Both sub-issues are closed, so the closing condition in the 2026-12-03 comment is satisfied. Criterion derived from Done when.

#### [machinery#3094](https://github.com/agentic-machinery/machinery/issues/3094) Git hooks: skip the pre-commit framework when the checkout tracks no config

- Action: **obsolete**. PRs: machinery#3146 (merged).
- AC-01 **NOT MET** run_pre_commit skips the framework only when the checkout tracks no config: .githooks/_lib.sh:30 always calls pre-commit; no skip was added. No longer needed: the repository tracks .pre-commit-config.yaml since b75e6934
- AC-02 **NOT MET** Owned-path and commit-message gates unchanged; tests for both cases: The gates are unchanged (check_owned_paths in .githooks/_lib.sh), but the two test cases were not written because no skip exists
- Note: b75e6934 (#3146) added a tracked .pre-commit-config.yaml, so the framework has a config and the override is no longer needed. _lib.sh also falls back to the main checkout config for older branches.

### learn-ukrainian.github.io (3)

#### [lu#13904](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13904) Cloud Atlas and Kube Isles design review and delivery map

- Action: **duplicate of kube#4773**. PRs: kube#4798 (merged).
- Remaining: Tracked in kube#4773: file the seven cards and record the design approval.
- AC-01 **NOT MET** Each design change has a disposition, owner, issue reference and check: No seven build issues filed yet; kube docs/design/design.md section 10 only outlines Cards 1-7. This work is AC-02 of kube#4773.
- AC-02 **NOT MET** Final council verdict on the exact design recorded; findings resolved: kube docs/design/design.md:5 records round-3 approval of the packet, but the reconstructed design still awaits designated approval (AC-03 of kube#4773).
- AC-03 **NOT MET** Independent review, gap dispositions and links to resulting work recorded: Only the design and prototype landed (kube 7431ca7a5, #4798); cards are not filed.
- Note: kube#4773 says this issue was filed in the wrong repository and lists "#13904 closed as moved here" in its Definition of Done. Before closing, copy the learner-journey trace (first visit, resume, return from Daily Dojo) there.

#### [lu#13905](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13905) Reconcile the general curriculum plan and complete the A1 draft 4 review map

- Action: **obsolete**. PRs: lu#13948 (merged), lu#13971 (merged), lu#13973 (merged), lu#13980 (merged), lu#13984 (merged), lu#13985 (merged), lu#13996 (merged), lu#14113 (merged).
- AC-01 **NOT MET** Every general-plan section has a disposition against current authoring and review rules: Only the section 7 rule changes were disposed of (council comment 2026-12-15; dec-022). No record covers sections 1-6 and 8 of plans/general-plan-v4.md.
- AC-02 **NOT MET** Every A1 draft 4 lesson has a detail and review status: Sections 1-6 were detailed (440598a5, 063a8155); sections 7-9 never landed. befe9554 (#14113) then deleted the draft 4 plan and all its section files.
- AC-03 **NOT MET** Independent review, gap dispositions and resulting work links recorded: Review is recorded for sections 1-6 only; the packet for lessons 46-65 was never merged. The target was superseded (dec-023, docs/decisions/decisions.yaml).
- Note: Superseded 2026-12-20 by A1 plan v5 (befe9554, #14109): the draft 4 lesson rows this issue maps no longer exist on main. Only plans/general-plan-v4.md stays in force; if a map of its sections 1-6 and 8 is still wanted, open a small new card.

#### [lu#13989](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13989) Write the two A1 trial lessons: the opener and the family lesson

- Action: **obsolete**. PRs: lu#13985 (merged), lu#14002 (closed), lu#14004 (merged), lu#14006 (merged), lu#14010 (merged), lu#14014 (merged), lu#14015 (merged), lu#14022 (merged), lu#14032 (merged), lu#14060 (closed), lu#14113 (merged).
- AC-01 **NOT MET** Both lessons pass the engine checks in trial mode: The opener passed Checks 1-12 (issue body) but never landed: #14002 closed unmerged. No family lesson was built.
- AC-02 **NOT MET** Opener's first screen is the printed exchange with recordings and English help: No trial opener on main; #14002 and #14060 closed as obsolete on 2026-12-19.
- AC-03 **NOT MET** Closing task of each lesson works with no answer shown early: No trial lesson on main.
- AC-04 **NOT MET** No unresolved language finding: The issue body records an outside review with REVISE and 13 active findings on the opener; never cleared.
- AC-05 **NOT MET** Outside-family lesson review is APPROVE for each lesson: No approval recorded for either lesson.
- AC-06 **NOT MET** Preview of both lessons opens on desktop and phone: No preview of both delivered; the body says both previews remain open.
- AC-07 **NOT MET** Exact-head approval, green CI Gate, landed: Neither lesson landed; befe9554 (#14113) also removed their plans and packs.
- Note: Superseded by A1 plan v5: #14002 was closed 2026-12-19 because lessons will be rebuilt from v5, and befe9554 deleted the plan 4.1 lesson plans. Lesson 1 work continues in #14110. The engine and page fixes made on the way are merged.

### machinery-infra (1, private repository: numbers only)

| Issue | MET | NOT MET | UNKNOWN | Action |
| --- | ---: | ---: | ---: | --- |
| [infra#2254](https://github.com/agentic-machinery/machinery-infra/issues/2254) | 1 | 1 | 1 | duplicate of machinery#3021 |

## 7. Open, main work not merged (198)

### machinery (65)

#### [machinery#1422](https://github.com/agentic-machinery/machinery/issues/1422) epic: vulnerability inventory, advisory matching and a local security page

- Action: **keep open**. PRs: machinery#2925 (merged).
- Remaining: Decide whether the advisory matcher delivered by #2925 narrows the plan, then land #1431 (scanner measurement), #1432 (engine), #1433 (host wiring and alerts) and #1434 (page and API).
- AC-01 **NOT MET** Design approved with a measured tool comparison: #1431 records plan approval, but the measured comparison is #1431 itself: no "Scanner selection (Gate 0)" section in docs/runbooks/security-alerts.md.
- AC-02 **NOT MET** Inventory covers host packages, monitoring, CLIs, repositories; vulnerable fixture detected: Partial: advisory_match.py (aa08323e, #2925) matches lockfiles and OS packages and tests a planted vulnerable package; no monitoring-binary or developer-CLI matching.
- AC-03 **NOT MET** Ranked findings and fix status in page and API; one alert for exploited-and-fixable: No security_router.py or security.html in lu_machinery/api; no SecurityExploited\* rule in infra roles. /news.html lists advisories without fix states.
- AC-04 **NOT MET** Each PR reviewed at head, green gate, landed: Slices #1431, #1432, #1433 and #1434 have no PR.
- Note: Prep slices #1427, #1428, #1429 closed; #1431-#1434 open. No native sub-issues; the slices hang under closed #1415. #2905/#2925 delivered part of the matching by another route (OSV plus CISA KEV, shown on the news page).

#### [machinery#1431](https://github.com/agentic-machinery/machinery/issues/1431) chore(security): measure and select the host vulnerability scanner under the sandbox boundary (#1422 Gate 0)

- Action: **keep open**. PRs: none found.
- Remaining: Run measurements M0-M14, apply the decision rule, and land the Gate 0 decision section in docs/runbooks/security-alerts.md.
- AC-01 **NOT MET** Frozen manifest hashed before the first run; receipt carries same hash and seed: No manifest, receipt hash or verdict in docs, PRs or issue comments; git grep "Gate 0" in docs is empty.
- AC-02 **NOT MET** M0-M14 each have a recorded PASS or STOP with evidence; fetch boundary per amendment 1: No manifest, receipt hash or verdict in docs, PRs or issue comments; git grep "Gate 0" in docs is empty.
- AC-03 **NOT MET** Scan jail gets only allowlisted APT inputs; sentinel refused (amendment 2): No manifest, receipt hash or verdict in docs, PRs or issue comments; git grep "Gate 0" in docs is empty.
- AC-04 **NOT MET** Scan and fetch measured separately; M9 denominator and M11 full path (amendment 3): No manifest, receipt hash or verdict in docs, PRs or issue comments; git grep "Gate 0" in docs is empty.
- AC-05 **NOT MET** Decision rule applied; only hashes and PASS/STOP reported: No decision recorded: the issue has no comments and no commit on main names a scanner decision.
- AC-06 **NOT MET** security-alerts.md gains the Gate 0 decision record: docs/runbooks/security-alerts.md on main has no "Scanner selection (Gate 0)" section.
- AC-07 **NOT MET** Reviewed at head, green gate, landed, closeout OK: No PR exists for this slice; reviewed-and-landed cannot hold until the work is done.
- Note: Not started. Trivy is pinned for CI only (.github/workflows/pins.txt). Blocks #1432, #1433 and #1434. Check first whether #2925 (advisory matcher, merged 2026-12-17) changes what still needs a scanner.

#### [machinery#1432](https://github.com/agentic-machinery/machinery/issues/1432) feat(security): sandboxed project-zero vulnerability engine, vulns run (#1422 S1)

- Action: **keep open**. PRs: none found.
- Remaining: Build the vulns run engine (fetch, scan jail, ranks, private scan record, eight tests) after #1431 passes.
- AC-01 **NOT MET** Eight approved tests pass in CI, each failing on a seeded defect: tests/security holds only test_advisory_match.py and test_alerts.py; none of the sandbox, hop or rank tests exist.
- AC-02 **NOT MET** Fetch boundary meets amendment 1; off-list URLs refused: lu_machinery/security on main holds only __init__, __main__, advisory_match and alerts; fetch.py is missing.
- AC-03 **NOT MET** Scan jail meets amendment 2 and has no network: lu_machinery/security on main holds only __init__, __main__, advisory_match and alerts; scan_boundary.py is missing.
- AC-04 **NOT MET** channel_installable only after offline simulation; blocked candidates stay R1: config/security_ranking.yaml does not exist and git log -S security_ranking is empty.
- AC-05 **NOT MET** M7 fixture detected end to end by vulns run; typed failures; last good kept: security/__main__.py defines only the scan and brief subcommands (lines 47 and 86); no vulns command.
- AC-06 **NOT MET** Stdout is one status line; metrics carry no counts or names: No vulns command and no lu_security_vuln_\* metric on main.
- AC-07 **NOT MET** Manifest, release list, runbook and changelog entries for the new files: The new files (vulns.py, scan_boundary.py, fetch.py) do not exist on main.
- AC-08 **NOT MET** Reviewed at head, green gate, landed, closeout OK: No PR exists for this slice; reviewed-and-landed cannot hold until the work is done.
- Note: Blocked by #1431, which has not started. The separate matcher security/advisory_match.py (aa08323e) covers OSV and KEV lookup but not the sandbox, fix states, ranks or the scan record.

#### [machinery#1433](https://github.com/agentic-machinery/machinery/issues/1433) feat(infra): host wiring for the vulns scan, protected scanner and security alerts (#1422 S2)

- Action: **keep open**. PRs: none found.
- Remaining: After #1431 and #1432: install the pinned scanner by role, add the independent timer step, three alert rules, live drills and the exposure re-check.
- AC-01 **NOT MET** Role installs the pinned scanner with hash checks and fails on pin divergence: git grep -i trivy in infra finds only CI workflows and docs; no role installs a scanner.
- AC-02 **NOT MET** Timer runs vulns run and scan as independent steps with sanitized output: No "vulns" step anywhere in infra, and machinery has no vulns command to run.
- AC-03 **NOT MET** Three alert rules pass promtool and each live drill fires and clears: git grep SecurityExploited in the infra roles returns nothing.
- AC-04 **NOT MET** Fresh real scan record; forced failure keeps last good; M8 re-run agrees: No engine exists to write a scan record (#1432 not built).
- AC-05 **NOT MET** Journal grep after failure paths is clean of fixture names: No fixture run is possible: the vulns step does not exist and no result is recorded.
- AC-06 **NOT MET** M12 exposure re-check is clean; state-dir handling in place: Gate 0 M12 (#1431) was never recorded, so there is no baseline to re-check.
- AC-07 **NOT MET** Reviewed at head, green gate, landed, closeout OK: No PR exists for this slice; reviewed-and-landed cannot hold until the work is done.
- Note: Not started; blocked by #1431 and #1432.

#### [machinery#1434](https://github.com/agentic-machinery/machinery/issues/1434) feat(monitor): capability-gated local security page and API (#1422 S3)

- Action: **keep open**. PRs: none found.
- Remaining: Build the three api/security/v1 routes, the page, the capability handling and five tests once #1432 fixes the scan record schema.
- AC-01 **NOT MET** Every route needs loopback checks and the capability; five tests pass: lu_machinery/api/security_router.py does not exist; route_contracts.py has no api/security route.
- AC-02 **NOT MET** All responses and the page carry no-store; capability leaves address bar and history: lu_machinery/api/dashboards/security.html does not exist, and there is no vulns show --page-url option.
- AC-03 **NOT MET** Findings, fix states, unknown counts and enrolment render as in the fixture: No page or fixture scan record on main.
- AC-04 **NOT MET** Page excluded from exports, release snapshots and Pages: There is no page yet, so no exclusion entry exists.
- AC-05 **NOT MET** On the host, page and API agree with the real scan record; exposure check clean: Needs #1432 and #1433, neither of which is built.
- AC-06 **NOT MET** Reviewed at head, green gate, landed, closeout OK: No PR exists for this slice; reviewed-and-landed cannot hold until the work is done.
- Note: Not started; blocked by #1432. The news page (/news.html, #2905) shows advisories but is not capability-gated and has no fix states or enrolment view.

#### [machinery#1677](https://github.com/agentic-machinery/machinery/issues/1677) Move product-specific runtime names and paths into configuration

- Action: **keep open**. PRs: none found.
- Remaining: Get the rename and compatibility plan approved, take the census, accept old and new names for one release, switch defaults, and add the CI ratchet.
- AC-01 **NOT MET** Both naming schemes accepted, defaults switched, ratchet rejects new hardwiring, census zero: No second scheme, census or ratchet on main. 106 lu_machinery files still contain "learn-ukrainian", e.g. DEFAULT_REPO at ci/ci_timings.py:43.
- AC-02 **NOT MET** Reviewed at head, green gate, landed, closeout OK: No PR references this issue.
- Note: Not started. lint/state_path_literals.py ratchets only batch_state paths. #1479 moved some root consumers before this issue was filed. Its stated dependency is an approved plan; none was found.

#### [machinery#1966](https://github.com/agentic-machinery/machinery/issues/1966) Review feedback into briefs: confirmed-real first-round findings per area, with counter-metrics in the process report

- Action: **keep open**. PRs: machinery#3145 (merged).
- Remaining: Add the per-area, per-task-family generator, the bounded brief block, the counter-metrics in the weekly process report, and the held-out week check.
- AC-01 **NOT MET** Generator, brief block and report counter-metrics merged with the held-out check result: No per-area generator or brief block. telemetry/process_report.py still lists rework_after_merge as a gap with no source and has no revert or confirmed-real share. No held-out result.
- AC-02 **NOT MET** Reviewed at head, green gate, landed, closeout OK: No PR references this issue.
- Note: Partial base from another card: 14ab9e94 (#3145, for #3135) adds first_pass_report --recurring-classes, which counts confirmed classes across PRs, but not by area, not first-round only, and not into briefs.

#### [machinery#2044](https://github.com/agentic-machinery/machinery/issues/2044) CI speed: balance merge-group pytest shards (Gate p50 under 645 s)

- Action: **keep open**. PRs: machinery#2049 (merged), machinery#2068 (merged), machinery#2075 (merged), machinery#2084 (merged), machinery#3128 (merged).
- Remaining: Cut about 290 s from merge-group p50 (935 s to 645 s). Rebalancing is spent, so bring a topology or suite-cost design for approval, or reset the target to the larger suite.
- AC-01 **NOT MET** Merge-group Gate p50 &lt;= 645 s and p95 &lt;= 780 s with an identical test union: gh run list, ci-gate.yml merge_group, first-attempt successes: 7 days p50 1003 s, p95 1175 s (n=217); after #3128 p50 935 s, p95 987 s (n=26).
- AC-02 **MET** Reviewed at head, green CI Gate, landed: #2049 and #3128 have APPROVED at the merged head and CI Gate success.
- Note: #2049 weights and the #2075 eight-shard trial were both rolled back. #3128 (29755ab4d561) evened the shards, but the suite grew from about 8,750 to 13,100 test-seconds, so the Gate is slower than the 765 s baseline. Issue text has no comment after 2026-12-03.

#### [machinery#2256](https://github.com/agentic-machinery/machinery/issues/2256) Moonshot: delete maintained machinery code (run 2)

- Action: **keep open**. PRs: machinery#2260 (merged), machinery#2274 (merged), machinery#2288 (merged).
- Remaining: Post the final report: 52 net lines removed of 403,030 raw baseline lines, about 0.01%, target missed. Then close, or start another run.
- AC-01 **NOT MET** Net reduction measured and reported against the 5.0% target, with each PR delta and census: PR bodies give deltas (-25, -25, -2), censuses and held-out results, but no total against the target is reported; the issue has no comments.
- AC-02 **MET** Every landed PR reviewed at head, green CI Gate, landed: #2260, #2274 and #2288 each have APPROVED at the merged head and CI Gate success.
- Note: AC-01 accepts "missed" as a result, so only the report is lacking. No PR since 2026-12-08. lu_machinery Python has since grown from 403,030 to 488,942 raw lines (632 to 713 files). The 0.01% uses raw lines, not the baseline without generated files.

#### [machinery#2358](https://github.com/agentic-machinery/machinery/issues/2358) feat(ops): operating config for load limits, routing overrides and per-activity usage

- Action: **keep open**. PRs: machinery#2364 (merged), machinery#2454 (merged), machinery#2455 (merged), machinery#2459 (merged), machinery#2478 (merged), machinery#2814 (merged), infra#2031 (merged), infra#2037 (merged).
- Remaining: AC-02 and AC-03 through open #2798; AC-04 (activity classifier, daily per-pool usage report, Monitor panel) has no issue of its own and is unbuilt.
- AC-01 **MET** Reviewed design covering the three parts: docs/design/operating-config.md on main (249edbe9b313, #2364), APPROVED at its merged head 69801a07 with CI Gate success.
- AC-02 **NOT MET** Limits and scaler bounds read live from config; invalid config holds last good and alerts: Limits load live from admission_limits.json (534636d690af), but env values still win and an invalid override raises instead of holding the last good (dispatch_admission.py:1129, 1382).
- AC-03 **NOT MET** Pause or prefer a seat or pool with expiry, narrowing only, each use recorded: agent_runtime/model_pause.py supports model pauses with an expiry only: no prefer action, a separate file, and malformed JSON means no pauses (load_policy, line 264).
- AC-04 **NOT MET** Daily per-pool, per-activity usage report with unknown share, also on Monitor: No activity classifier or per-activity report: git grep for per-activity, usage_by and classify_activity in lu_machinery finds nothing relevant.
- AC-05 **MET** Each PR reviewed at head, green CI Gate, landed: #2364, #2454, #2455, #2459, #2478 and infra#2031, #2037 have APPROVED at the merged head and no failed check; later PRs still need theirs.
- Note: The override layer shipped (config_layer) instead of the design's ops_config apply tool. #2797 closed; #2798 and #2799 open. #2798 says it covers AC-02 and AC-03. Nothing found that tracks AC-04.

#### [machinery#2411](https://github.com/agentic-machinery/machinery/issues/2411) Design: OS write boundary for Codex write workers (primary checkouts read-only)

- Action: **keep open**. PRs: none found.
- Remaining: Choose the boundary (bubblewrap write mode with primaries read-only, or the Codex permissions profile), record the designated approval, then build it with the EROFS canary and prove commit, push and Sources still work.
- AC-01 **NOT MET** Canary: launched script writing a primary path fails with EROFS or EACCES: lu_machinery/dispatcher/providers/codex.py:411-414 on main still starts write workers without the operating-system boundary this issue asks for
- AC-02 **NOT MET** Commits, push and Sources MCP work in a confined Codex write worker, no unconfined fallback: No confined Codex write mode exists: write_boundary.py covers read-only and Savant runs; its placed branch refuses any mode except read-only (write_boundary.py:559-561)
- AC-03 **NOT MET** Designated approval before code; critical review; landed; closeout: No approval or design recorded on the issue (one comment, evidence only) and no commit on main names #2411 as its subject
- Note: No work started. #2402 (closed) only detects such writes afterwards.

#### [machinery#2465](https://github.com/agentic-machinery/machinery/issues/2465) AGY sandbox: supervisor liveness reads AGY workers as not live (pr_ownership accept), split from #2464

- Action: **keep open**. PRs: machinery#2894 (merged), machinery#3086 (open).
- Remaining: Review and land #3086 (option A via the existing broker, plus review findings F1 and F2), release it, then record one accepted pr_ownership accept from an AGY account b worker.
- AC-01 **NOT MET** Test: sandboxed caller gets live for a live successor, not live for dead or reused PID: lu_machinery/fleet/pr_identity.py:115-118 returns None (unknown) from any private PID namespace; the host-verdict broker and its test are only in open PR #3086
- AC-02 **MET** Host-side check unchanged for host callers: 11820e1f (#2894) only added the PID namespace guard; the PID, boot ID and start-tick comparison in pr_identity.py:119-134 is intact. Recheck when #3086 lands
- AC-03 **NOT MET** After release, an AGY account b worker accepts its own PR, quoted in the closing comment: No accept result recorded on the issue; the needed code is unmerged (#3086)
- Note: #2894 made the answer fail closed (unknown), it does not give the right answer. #3089 covers the read-only task store and ledger in the same sandbox and may also block AC-03.

#### [machinery#2488](https://github.com/agentic-machinery/machinery/issues/2488) Admission: per-route throughput limit for API-key routes (workers die rate_limited under TPM limits)

- Action: **keep open**. PRs: none found.
- Remaining: Add a concurrency or TPM budget for API-key routes with a typed retryable refusal, add a bounded 429 retry in the Codex adapter where the CLI allows it, and test both defect classes.
- AC-01 **NOT MET** Per-route concurrency or TPM budget for API-key routes; typed refusal with code 3: dispatch_admission.py:2980 subscription_meter maps Codex only for sub and b-sub; API-key accounts return None, so the per-meter write cap never applies. No TPM key in lu_machinery/config
- AC-02 **NOT MET** Provider 429 for TPM retried with backoff before the run settles rate_limited: Only error-pattern matching exists (codex_events.py:55-56, dispatcher/providers/codex.py:71); no retry or backoff around the Codex run
- AC-03 **NOT MET** Tests name both defect classes: git grep for tokens-per-minute, TPM and route concurrency finds nothing in lu_machinery; no such behaviour to test
- Note: No work started. Subscription pools already have a per-meter cap (max_live_write_workers_per_meter, #1130) that could be extended.

#### [machinery#2497](https://github.com/agentic-machinery/machinery/issues/2497) Write guard refuses Bash writes whose target is a shell variable it cannot resolve

- Action: **keep open**. PRs: machinery#2501 (closed), machinery#2535 (closed), machinery#2546 (closed), machinery#2555 (merged), machinery#2692 (merged).
- Remaining: Choose the route (parser redesign on machinery-shfmt, or small fixes for the three causes in the 2026-12-20 comment), then land the resolver, target-specific refusal text and tests.
- AC-01 **NOT MET** Resolve provably safe variable targets, still refuse what cannot be placed: Hook run at 229d1905 on sample commands: at least three provably safe forms are still refused, and an unknown target is refused as it should be
- AC-02 **NOT MET** Each refusal names the variable and one accepted form for the same file: agents_extensions/shared/hooks/guard-primary-checkout-write.py:3535-3539 is one fixed text; it quotes the target but gives no accepted form for it
- AC-03 **NOT MET** Tests fail for both defect classes: Unresolved targets are tested (test_guard_primary_checkout_write.py:1635), but no test covers the three safe forms that are refused today
- Note: Three fix PRs closed unmerged. Only the parser study (#2555) and unrelated hook fixes (#2692) landed; the hook does not use the shell parser yet. #2506 and #2669 touch the same code.

#### [machinery#2506](https://github.com/agentic-machinery/machinery/issues/2506) Write guard allows commands whose executable word is an unresolved variable

- Action: **keep open**. PRs: machinery#2660 (closed), machinery#2672 (closed), machinery#3108 (open), machinery#3114 (open).
- Remaining: Pick one of the two held PRs (#3108 or #3114, same design), finish its review, land it and close the other.
- AC-01 **NOT MET** Unresolved executable word with a primary-checkout argument is refused, naming the variable: Hook run at 229d1905 on sample commands of the kind the issue describes: they are still allowed
- AC-02 **MET** Documented interpreter variables keep working: Not refused on main: a command starting with "$LU_PYTHON" passes the hook. It must be proven again on the fix, which is where it can break
- AC-03 **NOT MET** Tests fail for both defect classes: No test on main for an unresolved executable word; such tests are only in open PRs #3108 and #3114
- Note: Two competing open PRs, both marked [hold], for the same fix. #2669 builds on this one.

#### [machinery#2641](https://github.com/agentic-machinery/machinery/issues/2641) Gate every Monitor dashboard on page fact coverage

- Action: **keep open**. PRs: machinery#2674 (merged).
- Remaining: Add a frozen inventory of standalone and joined pages (14 standalone today, not 13), and run the page fact checks for each page in browser CI with the wrong-value and stale-panel defects.
- AC-01 **NOT MET** Exact sets of 13 standalone and 16 joined URLs enforced; aliases, redirects, errors asserted: test_route_contracts.py:399-401 matches HTML files to PAGE_CONTRACTS (now 14 with /news), and alias and 404 cases are tested, but no test fixes the joined set or fails on an unobserved page
- AC-02 **NOT MET** Browser CI enforces facts, enums and freshness per page; two held-out defects fail: The page fact checker is opt-in (lu_machinery/ops/verify_pages.py); no workflow names it, only tests/ops/test_verify_run.py uses it, on fixtures
- AC-03 **NOT MET** Exact-head cross-family APPROVE, green CI, landed, closeout: No PR for this issue; no commit on main names #2641
- Note: The counts in AC-01 are out of date: /news was added by d8ebc0ff (#2909). The dependency #2640 landed as #2674.

#### [machinery#2655](https://github.com/agentic-machinery/machinery/issues/2655) verify_run page checker: OS-enforced loopback-only egress for the browser

- Action: **keep open**. PRs: machinery#2674 (merged), machinery#2654 (closed).
- Remaining: Start the checker browser inside an OS-enforced loopback-only boundary, fail with a typed setup error when it cannot be built, and test with the held-out egress page.
- AC-01 **NOT MET** OS boundary blocks non-loopback egress; typed setup failure when it cannot be built: lu_machinery/ops/verify_pages.py:1188-1189 relies on browser flags only (WebRTC policy, --disable-quic); no namespace, systemd, seccomp or bubblewrap code in the file
- AC-02 **NOT MET** Exact-head review, green CI, landed, closeout: No PR for this issue; no commit on main names #2655
- Note: The dependency landed (#2674, a6e250de). #3154 (page-check browser cannot start in the read-only worker sandbox) touches the same launch path.

#### [machinery#2669](https://github.com/agentic-machinery/machinery/issues/2669) Write guard: integer and arithmetic mutation can leave a stale redirection binding

- Action: **keep open**. PRs: machinery#2660 (closed), machinery#2672 (closed), machinery#3108 (open), machinery#3114 (open).
- Remaining: After #2506 lands, add the integer-placeholder check for the contexts that still pass, with one refusal test per context and the benign commands as allow tests.
- AC-01 **NOT MET** Refuse a redirect whose variable was changed by arithmetic, for every listed context: Hook run at 229d1905 on sample commands: some of the listed contexts are still allowed, others are refused
- AC-02 **MET** F7 and F8 benign commands and the benign corpus stay allowed: Three sample commands of the F7 and F8 kinds exit 0 on main and test_guard_benign_corpus.py exists. The real test is on the fix, so recheck there
- AC-03 **NOT MET** Exact-head review, green CI, landed, closeout: No PR targets this issue; #2660 and #2672 closed unmerged
- Note: Checked by running samples in a scratch directory. The benign corpus itself was not run. Depends on #2506 (PRs #3108 and #3114 are held).

#### [machinery#2705](https://github.com/agentic-machinery/machinery/issues/2705) Align secondary role guidance with Machinery author assignments after #2703

- Action: **keep open**. PRs: machinery#2703 (merged), machinery#3097 (merged).
- Remaining: Add the Astra rule for Machinery concurrency, launcher and security code to agent_fallback_substitutions.yaml, the catalog notes and the post-compact.sh reminder, and record a before/after route check.
- AC-01 **NOT MET** Each reader agrees with the canonical Machinery author rule; scope controls unchanged: Scorecard lines 124 and 158 fixed by d7a599ab, but agent_fallback_substitutions.yaml:124-129 still gives security tooling to Sol, model_catalog.yaml:531-534 too, and post-compact.sh lacks the rule
- AC-02 **NOT MET** Independent evidence of no route or reviewer privilege change: No such comparison recorded; the issue has no comments
- AC-03 **NOT MET** Exact-head review, green CI, landed, closeout: No PR for this issue; d7a599ab (#3097) fixed one reader as a side effect
- Note: One of the four reader groups (the role scorecard) is done.

#### [machinery#2764](https://github.com/agentic-machinery/machinery/issues/2764) CTO skill: file each process problem as an owned GitHub issue, not a private tracker item

- Action: **keep open**. PRs: none found.
- Remaining: Rewrite learning.md, cycle.md, handoff.md and the decisions.md self-audit, get council approval on the PR, land it, then migrate the open tracker backlog and post the counts.
- AC-01 **NOT MET** CTO skill routes each mistake to one owned GitHub issue; no ML- tracker items: agents_extensions/shared/skills/cto/references/learning.md:14-15 still says each mistake gets one private tracker item with an ML- alias
- AC-02 **NOT MET** cycle.md and handoff.md limit the tracker to session state; self-audit reads issues: cycle.md step 7 still records goals and blockers in the tracker, handoff.md:14 updates the mistakes ledger, decisions.md:119 checks "open mistakes-ledger entries"
- AC-03 **NOT MET** Council approval of the text recorded on the PR before merge: No PR exists; learning.md was last changed on 2026-12-12 (71fff334), before this issue was filed
- AC-04 **NOT MET** All 930 audited tracker items closed, linked or left with a named check; counts recorded: No migration counts on the issue (no comments). Current state: lu-driver-state list --lane cto --json
- AC-05 **NOT MET** Exact-head review, green CI, landed, closeout: No PR for this issue
- Note: No work started. #2792 reorganised the same skill but kept the private ledger.

#### [machinery#2769](https://github.com/agentic-machinery/machinery/issues/2769) Codex CTO: child tasks fail the CTO identity hook on every file read

- Action: **keep open**. PRs: none found.
- Remaining: Give child tasks of the Codex CTO either read-only access or a refusal at launch that points to Fleet dispatch, test the inherited-seat case, and document it in codex-hooks.md.
- AC-01 **NOT MET** Child of the Codex CTO gets defined behaviour, tested for inherited seat identity: lu_machinery/agent_runtime/codex_hook_entry.sh:29-48 still runs the CTO identity check for any process with the inherited seat variables and exits 2; no child case in code or tests
- AC-02 **MET** Negative test: an unverified session claiming the CTO seat is refused: tests/hooks/test_release_root_authority.py:655 test_codex_cto_outage_cannot_mask_fencing_or_reuse_past_success asserts exit 2 and CTO_CODEX_HOOK_REFUSED (line 751)
- AC-03 **NOT MET** Runbook states the child boundary and supported path: docs/runbooks/codex-hooks.md:134-143 describes the CTO session only, nothing on child tasks
- AC-04 **NOT MET** Exact-head review, green CI, landed, closeout: No PR; no commit on main names #2769; the hook was last changed on 2026-12-14 (71e922a8), before the issue
- Note: AC-02 was already covered by a test before this issue.

#### [machinery#2772](https://github.com/agentic-machinery/machinery/issues/2772) Review loop: evidence-backed author rebuttal; format-only rejections use no attempt

- Action: **keep open**. PRs: machinery#2951 (merged).
- Remaining: Write the design note (evidence types, adjudicator, ledger record, attempt accounting), record council approval, then change the recorder and the review-loop skill with the three named tests.
- AC-01 **NOT MET** Council approval of the design recorded before the build: No design note in docs and no approval on the issue (no comments)
- AC-02 **NOT MET** A format-only rejection does not use up an attempt; named test: review-loop/references/policy.md:84-90: "any completed nonempty reply charges" the round; the not-charged list (:91-93) has no format-only case
- AC-03 **NOT MET** Rebuttal needs typed evidence and an adjudicated outcome in the ledger: git grep -i rebuttal finds only docs/runbooks/model-stats.md:428, which says an accepted rebuttal cannot be told from a fix
- AC-04 **NOT MET** Exact-head review, green CI, landed, closeout: No PR for this issue
- Note: One in-run format repair already exists (dispatcher/worker.py:2664, _format_correction), so some format failures no longer cost a second dispatch. #2951 changed the round cap only.

#### [machinery#2798](https://github.com/agentic-machinery/machinery/issues/2798) Settings group two: one place for load limits and routing pauses

- Action: **keep open**. PRs: machinery#2814 (merged).
- Remaining: Move limits and pauses to one validated file with last-good fallback and an alert, give every override an expiry and a record, drop the literals in checks.py, and show the dispatcher load verdict on the Monitor.
- AC-01 **NOT MET** Each limit and pause has one source, shown with its effective value: dispatch_admission.py:1306-1396 still merges the packaged admission_limits.json, an env file and process variables; dispatcher/checks.py:1132 repeats an 8.5 GiB literal and :1140 a 90% disk literal
- AC-02 **NOT MET** A malformed file keeps the last good values and raises an alert: agent_runtime/model_pause.py docstring: "a missing or invalid policy file means no pauses"; test_model_pause.py:136 pins that an invalid policy is inert
- AC-03 **NOT MET** Overrides only narrow the catalog rules, carry an expiry and are recorded when applied: Pauses have an until date, but headroom entries and admission variables have no expiry, and no record of applying them was found in model_pause.py
- AC-04 **NOT MET** Exact-head review, green CI, landed, closeout: No PR for this group; #2814 (6ec01230) is group one, #2797
- AC-05 **NOT MET** Monitor shows the dispatcher load verdict and no longer compares rounded numbers: lu_machinery/api/runtime_router.py:821-844 _routing_admission_check still compares load_per_cpu with max_load_per_cpu itself
- Note: Only the shared configuration layer from #2797 exists.

#### [machinery#2799](https://github.com/agentic-machinery/machinery/issues/2799) Settings group three: models, accounts, pools and prices come from config

- Action: **keep open**. PRs: machinery#2814 (merged).
- Remaining: Move the account, pool and price tables to config, delete the copies in the API modules and dashboards, and prove it with a third test account and a renamed pool in the dispatcher, API and page.
- AC-01 **NOT MET** Third account and renamed pool appear in dispatcher, API and page without code change: Fixed names in code: runtime_router.py:704-712 ROUTING_POOLS, state_router.py:987-992, dispatch_admission.py:3009 (sub, b-sub), dashboards/subscriptions.html:443
- AC-02 **NOT MET** Each moved table has one source; old copies deleted: Account and pool labels are still repeated in ops_router.py:562, planning.py:69, model_stats_rows.py:151, model-stats.html:1481 and subscriptions.html:443
- AC-03 **NOT MET** Exact-head review, green CI, landed, closeout: No PR for this group; 6ec01230 (#2814) says "the two reserved Monitor readers remain open under #2799" in its first commit message
- Note: #2814 delivered only the shared configuration layer it depends on. agent_defaults.yaml:12-41 already declares account lists that can be the source.

#### [machinery#2805](https://github.com/agentic-machinery/machinery/issues/2805) Monitor: the life of every module, from plan to live page and later fixes

- Action: **keep open**. PRs: none found.
- Remaining: Build the module label on dispatch, one collector, two read routes and one Monitor page, plus a small stage map in each content repository, and check it against the ten traced modules.
- AC-01 **NOT MET** Each track shows modules planned, researched, written, in review, live, corrected, with times: No module lifecycle route or page: PAGE_CONTRACTS has 14 pages, none for modules, and no commit on main names #2805
- AC-02 **NOT MET** Stuck modules first, with a plain reason: No such view (see AC-01)
- AC-03 **NOT MET** One module shows stages, reviews, PRs, publication, fixes, time and cost: No such view (see AC-01)
- AC-04 **NOT MET** Module label set automatically on dispatch; unknown shown as unknown: No module label on dispatch; --module exists only in curriculum_coordinator.py:1660 and telemetry/cost_report.py:701
- AC-05 **NOT MET** Folk, history and biography tracks appear once their plans are approved: No collector, and no stage map file in the learn-ukrainian or KubeDojo repositories (git ls-files)
- AC-06 **NOT MET** Exact-head review, green CI, landed, closeout: No PR for this issue
- Note: No work started. Design study #2803 is closed (not planned). Open PR #3105 (KubeDojo accepted lessons per track, for #2949) covers a small part of AC-01.

#### [machinery#2837](https://github.com/agentic-machinery/machinery/issues/2837) Credential fetch test fails now and then: the fetch ends before any request reaches the server

- Action: **keep open**. PRs: machinery#2839 (merged), machinery#2913 (merged), machinery#3107 (open).
- Remaining: Release the hold on #3107 and land it (server deadline above the fetch deadline, named failures), then close.
- AC-01 **MET** Reason the fetch ended before any request is named with evidence: Recorded evidence in PR #3107: the test server ends a connection after 30 s; delaying the client handshake 31 s gave rc=128 and 0 requests. It replaces the 2026-12-15 explanation, which did not hold
- AC-02 **NOT MET** Cause repaired; test still proves ambient credentials are never sent: tests/test_sibling_git_https.py:72 still has timeout = 30 and :190 and :461 assert received requests, so the flake can recur. The credential proof is in place (:319, 38bce510)
- AC-03 **NOT MET** Exact-head review, green CI, landed, closeout: The real fix is unmerged: #3107 is open and marked [hold]; its body records an APPROVED verdict from gpt-6.2-sol
- Note: The three ticked boxes are out of date: the issue was reopened on 2026-12-17 after run 50079142072 failed the same way. Why the client stalls on a busy runner is still unknown.

#### [machinery#2876](https://github.com/agentic-machinery/machinery/issues/2876) Accounts: a daily allowance for agents instead of points per hour

- Action: **keep open**. PRs: machinery#3147 (merged), machinery#2971 (merged), machinery#3055 (merged).
- Remaining: Decide in one line whether #3103 pacing replaces the daily-allowance design. If yes, move the live-day proof and the Claude target there and close this; if no, build allowance_today/used_today. Either way: deplete_within_hours 84 is still set for both Claude pools, and enforcement is shadow only.
- AC-01 **NOT MET** Readings of 2026-12-16: pool burning 2.9 points an hour is reported over its allowance by noon: No daily allowance: git grep for allowance_today/used_today in lu_machinery is empty. burn_alert (account_watch.py:387) flags last-hour overspend, but no replay of these readings exists.
- AC-02 **NOT MET** New task over the allowance moves to the next pool or waits; reset-credit pools are never held: allowance_pacing.py is token-bucket pacing from #3103, not a daily rule, and every pool in pool_pace.yaml pacing.modes is 'shadow', so a hold still launches.
- AC-03 **NOT MET** No fresh reading does not block work and shows as unknown: There is no daily reading to show as unknown, and the new pacing does the opposite once enforced: allowance_pacing.py _reading raises meter_stale, which is a hold.
- AC-04 **NOT MET** On the last day before the reset the whole rest is available: pool_pace.py:41 puts a last-day pool first (#3055) but aims to leave 5 percent (TARGET_LEFT_PCT), and allowance_pacing.windows() protects that 5 percent.
- AC-05 **NOT MET** Exact-head approval, green CI, landed, released, closeout: No PR or commit on main names #2876; the pacing that landed (58037f41) is for #3103.
- AC-06 **NOT MET** One live day with each pool between 85 and 125 percent of its allowance, or a named reason: No live-day figures on the issue (0 comments); enforcement is still off by default.
- Note: Overlaps #3103: its 2026-12-21 design (docs/research/2026-12-21-allowance-pacing.md, 58037f41) covers the same goal differently. Not marked duplicate because #3103's own ACs do not carry the live-day proof or the used/allowed display.

#### [machinery#2883](https://github.com/agentic-machinery/machinery/issues/2883) Write tasks start only in a checkout that proves its push gate

- Action: **keep open**. PRs: none found.
- Remaining: Everything: per-repository gate contract in settings, attestation of the selected checkout at admission, typed refusal and placement skip, tests, then one refused and one accepted live task. Also the comment of 2026-12-16: check that an owned-path grant reaches the running worker's effective scope.
- AC-01 **NOT MET** Write task refused before start when the gate is missing, not executable or different: No gate check in lu_machinery/dispatcher: git grep for hook/pre-push in placement.py, admission.py, host_admission.py and hands_serve.py finds no attestation or refusal.
- AC-02 **NOT MET** Unreadable or unknown gate state refuses too: No gate state is read anywhere at admission (same grep).
- AC-03 **NOT MET** A repository with a different contract in settings is judged by that contract: lu_machinery/config/fleet_repos.yaml has no push-gate contract field.
- AC-04 **NOT MET** Automatic placement skips an unproven server; an explicit choice is refused with the reason: placement.py has no push-gate capability or refusal code.
- AC-05 **NOT MET** Read-only tasks are unaffected: Nothing to prove yet: no gate check exists, so there is no test that read-only tasks bypass it.
- AC-06 **NOT MET** One test per point that fails without the change; no private names in code: No test in tests/ names the gate at admission; docs/research/2026-12-20-peer-tool-parity.md:201 still lists the gap as open under #2883.
- AC-07 **NOT MET** Approval, CI, merged, installed, one refused and one accepted task shown: No PR or commit on main names #2883.
- Note: The private card that prepares the checkouts has landed code (infra commit fbae5a8), so the dependency is available. That prepares the gate; it does not make the dispatcher check it.

#### [machinery#2888](https://github.com/agentic-machinery/machinery/issues/2888) Remove Grok from the fleet: catalog, review ladders, rules and pool line

- Action: **keep open**. PRs: none found.
- Remaining: Mark grok-4.7 retired and drop the xai_reviewer seat from every ladder and fallback, remove Grok as an option from the rule files, hide or relabel the pool in steering and planning, and add the regression test.
- AC-01 **NOT MET** Dispatch and resolver refuse or never return Grok, with a test that fails if a route returns: model_catalog.yaml still has grok-4.7 with 'lifecycle: active' and role coding, and the xai_reviewer seat (lines 1462, 1619-1630). Only formal review is off (formal_review_eligible: false).
- AC-02 **NOT MET** No rule file names Grok as available: Rules still tell agents to run 'dispatch --agent grok --model grok-4.7': core.md:60, model-assignment.md:8, fleet-driver-routing.md:63, fleet-shared-doctrine.md:74, fleet-role-scorecard.md:28.
- AC-03 **NOT MET** The steering line no longer shows it as a pool for fleet work: subscriptions.py POOL_IDS still maps 'Grok+Cursor' to pool 'grok', and orient_steering.py _pools_section lists every active pool with no exclusion.
- Note: No PR names this issue. #2133 and #2457 text in the rules still describes Grok as a coding worker, which contradicts the 2026-12-13 policy.

#### [machinery#2914](https://github.com/agentic-machinery/machinery/issues/2914) Account watch: pass over a refused job and recover from a cut-off start

- Action: **keep open**. PRs: none found.
- Remaining: Pass over a refused entry for the current window with its reason; raise the service limit above the longest start; detect a stale 'launching' mark, send one message and go on; add a test for each and land it.
- AC-01 **NOT MET** A permanently refused entry is noted with its reason and passed over this week; test: account_watch.py:711-717: on a refusal the entry stays in the queue and only a notice is sent, so the next tick picks the same job. test_account_watch.py:818 tests one tick only.
- AC-02 **NOT MET** The service limit is longer than the longest allowed start: Packaged learn-ukrainian-quota-history.service:15 has TimeoutStartSec=2min, equal to the 120 s dispatch timeout in account_watch.py:437, with no room for the rest of the tick.
- AC-03 **NOT MET** A stale 'launching' mark gives one message and does not block: account_watch.py:489 treats any status other than 'dispatched' as running for the rest of the window, and no message is sent for a leftover 'launching' mark.
- AC-04 **NOT MET** Exact-head approval, green CI, landed, closeout OK: No PR or commit names #2914; later account_watch commits (49334379, 4e3c69dd, 58037f41) do not address F7 or F8.
- Note: Both notes from the review of #2911 can still be read directly in the code on main.

#### [machinery#2936](https://github.com/agentic-machinery/machinery/issues/2936) Preserve declared placed-write evidence before remote cleanup

- Action: **keep open**. PRs: none found.
- Remaining: Extend the read-only artifact path of #3029 to placed write runs (declared files, inventory and digest check), keep the remote worktree on any failed transfer, add tests for an interrupted and a corrupted transfer, and post the seven-day count.
- AC-01 **NOT MET** A placed write task settles with all declared evidence on the main server, digests matching: placement.export_artifacts runs only for read-only runs (worker.py:3104 'start is None') and placement.py:1716 accepts artifacts only in mode read-only. e1f51e50 (#3029) covered read-only runs only.
- AC-02 **NOT MET** An interrupted or corrupted transfer keeps the remote worktree, recoverable; tested: There is no evidence transfer for write runs, so no such disposition or test; ignored_task_output.py:1852 still records mode record_only with copied_bytes 0.
- AC-03 **NOT MET** The count of affected tasks over seven days is in the issue: The issue body has one example task and no count; it has no comments.
- AC-04 **NOT MET** Approval, green CI, landed, closeout: No PR or commit names #2936.
- Note: Evidence files of placed write tasks can still be lost at cleanup. The sealed read-only transfer from #3029 looks like a usable base.

#### [machinery#2941](https://github.com/agentic-machinery/machinery/issues/2941) Admission: seat-adjustable concurrency limits inside reviewed bounds

- Action: **keep open**. PRs: infra#2242 (merged).
- Remaining: Build the whole mechanism: bounded override file, protected writer command, read-time checks with expiry and alert, audit and receipt hash, tighten-only env for all keys, and the listed tests.
- AC-01 **NOT MET** Only listed concurrency keys are seat-adjustable, each at least 1: No override file, writer command or bounds exist: git grep for concurrency/limit overrides in lu_machinery finds only --force-admission and config overlays
- AC-02 **NOT MET** Allowlist, bounds and expiry enforced at read time; bad override ignored with an alert: config_defaults (dispatch_admission.py:1120+) reads packaged and overlay values only; no expiry, no baseline fallback: a bad overlay raises and admission fails closed
- AC-03 **NOT MET** Bounds = packaged envelope intersected with per-deployment IaC bounds: No bounds keys in lu_machinery/config/admission_limits.json; no bounds in the infra repo (git grep adjustable/concurrency_bounds: 0 hits)
- AC-04 **NOT MET** Atomic writes conditional on previous revision; protected writer identifies the active CTO seat: No writer exists on main
- AC-05 **NOT MET** Protected audit mirror; active file hash verified and stamped in each admission receipt: Admission.to_record carries no override id or file hash; no audit store for limit changes
- AC-06 **NOT MET** DISPATCH_\* overrides tighten-only for every key; baseline change invalidates overrides: Ceilings cover only orchestrators, children and review children (dispatch_admission.py:511-544); _env_number lets the other keys be raised
- AC-07 **NOT MET** Tests for tampering, concurrency, combined maximum, expiry, rollback, precedence, divergence: No such tests: nothing to test, the mechanism is absent
- Note: Not started. infra#2242 only changed one number by the old IaC route, which is what this issue wants to replace. ACs had no ids; numbered in order.

#### [machinery#2942](https://github.com/agentic-machinery/machinery/issues/2942) Logins: watch all twelve subscription sign-ins and warn the owner before expiry

- Action: **keep open**. PRs: none found.
- Remaining: Report every account on both deployments (Gemini a and b apart, plus GitHub and bot sign-ins), add sign-out, missing and 24 h / 2 h expiry alerts to the owner channel, with a test per path.
- AC-01 **NOT MET** /api/runtime/logins per account per deployment; Gemini a and b separate: account_logins.py:_probe_all probes one deployment and one AGY row; no deployment field; _public_logins (runtime_router.py:3240) knows only 6 names
- AC-02 **NOT MET** Alerts on signed out/missing at once and 24 h and 2 h before expiry, to the owner; tests: Only CliHealthSignedOut exists in infra (per CLI, no account label, CTO lane); no rule or test on login expiry (git grep in alert files: 0)
- AC-03 **MET** No credential content read or shown: runtime_router.py:3240-3280 passes only logged_in, expires_at, expiry_reported and reason_code; account_logins.py strips email, ids and directories
- AC-04 **NOT MET** Extends the existing page and endpoint, no second page: No second page exists, but the page and endpoint are not extended yet: account_logins.py last changed by ce648337, before this issue
- Note: Not started. reason_code and expires_at (Claude) already existed. ACs had no ids; numbered in order.

#### [machinery#2943](https://github.com/agentic-machinery/machinery/issues/2943) Release watch: follow Claude Code, Codex, Antigravity and OpenCode releases daily

- Action: **keep open**. PRs: machinery#3025 (merged), machinery#3043 (merged), infra#2271 (merged).
- Remaining: In the intake package: add OpenCode and make the tool list data, record versions per deployment and flag drift, make the triage quote note lines and affected code, and add the result to the CTO morning report.
- AC-01 **NOT MET** Code gathers versions per deployment, newest version and new notes; test for new and no change: intake/cli_watch.py does this in code for one deployment only; no per-deployment version is stored. New/no-change is tested in tests/intake/test_triage_and_alerts.py
- AC-02 **NOT MET** Model runs read-only on new text only and quotes the release-note lines: runner.py triages unseen items only, but the triage JSON (triage.py:build_triage_prompt) has 4 keys and no quoted lines or affected code
- AC-03 **NOT MET** Claude Code, Codex, Antigravity and OpenCode covered; a fifth is a data change: TRACKED_CLIS in cli_watch.py is agy, claude, codex, t3code: OpenCode is missing, and adding a tool means a code edit
- AC-04 **NOT MET** Result reaches the CTO morning report; version drift between deployments flagged: control_plane/cto_report.py has no release or intake section; no cross-deployment version comparison in intake/drift.py
- Note: Overlaps #3019, whose intake package delivers most of the plumbing. Not a duplicate: OpenCode, per-deployment versions, quoted lines and the morning report are only asked here. ACs numbered in order.

#### [machinery#2948](https://github.com/agentic-machinery/machinery/issues/2948) Relayed worker reviews fall back to normal main admission after late peer refusal

- Action: **keep open**. PRs: none found.
- Remaining: Retry once on main after a typed late peer refusal with the same task, model, account and head; wait when main is full without spending a round; tests; record the hello-mismatch finding on the issue.
- AC-01 **NOT MET** Typed late peer refusal with no launch leads to exactly one main attempt; test: reserve_slot raises placement_server_ineligible (placement.py:1010-1018) under host_admission.reserve, and dispatch returns it; no main retry in cli.py or peer_relay.py:_dispatch_review
- AC-02 **MET** Ambiguous or lost peer start never gives a second launch; test: Existing guard on main: test_unreachable_placed_run_never_falls_back_to_main (test_placement_dispatch.py:726) and test_sol9_b2_lost_start_reply_... (test_placement_faults.py:499)
- AC-03 **NOT MET** Main retry keeps model, account, head, round and role; test: There is no main retry, so no test
- AC-04 **NOT MET** Full main: task waits in bounded admission outside parent locks, no round spent; test: No admission wait exists in the dispatcher; the relay returns the refusal, optionally with retry_after_s (peer_relay.py:1070-1088)
- AC-05 **NOT MET** Hello-mismatch stage settled with evidence or recorded as infra residual here: The issue has no comments and nothing is recorded; hello_mismatch still only marks a peer ineligible (placement.py:838)
- Note: No PR names this issue. The open placement PRs #3057 and #3172 change the same code; #3057 proposes a wait queue.

#### [machinery#2950](https://github.com/agentic-machinery/machinery/issues/2950) Path grants for peer-placed write tasks are refused as sparse-excluded

- Action: **keep open**. PRs: none found.
- Remaining: Validate grants for placed tasks against the placed checkout or its verified scope, add the failing test, and record one real peer grant that lands in a PR.
- AC-01 **NOT MET** Placed task path validated against its own checkout, not main sparse rules; test: _grant_paths_validated (dispatcher/store.py:1193-1233) always uses the main record worktree_path and its sparse rules; no placement branch
- AC-02 **MET** Every existing refusal stays, each tested: tests/dispatcher/test_core_scope_verification.py:307,403,422,436,454 cover settling, ancestry, sealed, invalid path and sparse; test_orchestrator_mode.py:1722 covers turns
- AC-03 **MET** Peer hook sees the grant; test accepts granted and refuses ungranted edits: test_peer_relay.py:227 loads main grants into the peer hook scope; test_placement_dispatch.py:1315 runs the real push hook, allowed and refused by that scope
- AC-04 **NOT MET** End-to-end proof: grant on a real peer-placed task lands in its PR: No such proof recorded; the issue has no comments and no PR
- Note: AC-02 and AC-03 were already true before this issue. AC-03 is shown by two tests together, not one test with a grant in the hook run.

#### [machinery#2984](https://github.com/agentic-machinery/machinery/issues/2984) Dispatch and issues: start work from a complete card on the first try

- Action: **keep open**. PRs: machinery#3008 (open).
- Remaining: Rebase #3008, resolve its open review findings, get an exact-head APPROVE and land it.
- AC-01 **NOT MET** The three recorded refusals succeed with the same command and card; receipt says what was derived: brief_gate.py:228-240,315 still refuses missing Delivery and absent paths; checks.py:894 still refuses prose after None; no derived field
- AC-02 **MET** No card and no Delivery line is still refused (test): brief_gate.py:240; tests/dispatcher/test_brief_gate.py:336 asserts brief_delivery_missing
- AC-03 **NOT MET** issue-create under a full parent links to the open overflow epic and prints it: No overflow handling in lu_machinery/publish/github.py on main (git grep overflow: 0 hits)
- AC-04 **NOT MET** Cross-family APPROVE, green CI Gate, landed: #3008 is open with merge conflicts; both review rounds asked for changes, the last on 90b0894a
- added **NOT MET** issue-create refuses a new issue without a milestone, with a test (from #2997): publish/github.py:70 keeps milestone optional for issue-create; no MILESTONE_REQUIRED on main
- Note: All the work sits in #3008, untouched since 2026-12-19.

#### [machinery#2996](https://github.com/agentic-machinery/machinery/issues/2996) Admission: a waiting queue instead of refusals, with de-duplication by brief

- Action: **keep open**. PRs: none found.
- Remaining: Build the queue with brief-hash de-duplication, automatic start, Monitor view and cancel, then record a 24-hour refusal rate. First decide whether #3057 or this issue owns it.
- AC-01 **NOT MET** Capacity-refused dispatch is queued with priority, brief hash and submitter; starts by itself: No dispatch queue in lu_machinery (git grep brief_hash/dispatch_queue: 0 hits); host_admission.reserve raises Refused and the dispatch ends
- AC-02 **NOT MET** Same brief hash joins the existing entry: No brief hash or queue entry on main
- AC-03 **NOT MET** Queue visible on the Monitor with age and reason; entries can be cancelled: No queue route or page section; the only Queued view is Fleet Comms deliveries (dashboards/comms.html:700)
- AC-04 **NOT MET** Refused before start under 10% of dispatches over 24 hours: No such measurement recorded; the queue it should measure does not exist
- Note: Overlaps #2960 AC-P2 and AC-P5 and the wait queue proposed in open #3057; one of them should own the queue.

#### [machinery#3010](https://github.com/agentic-machinery/machinery/issues/3010) Host disk retention: extend 14-day session history cleanup to all agent CLIs on both hosts

- Action: **keep open**. PRs: infra#2253 (open), infra#2249 (merged), machinery#3090 (open).
- Remaining: After #3169 lands the second-host wiring, rebase infra#2253 without it, fix F1 (OpenCode events left behind) and F2 (live Claude session files), get APPROVE, land, apply on both hosts and record freed GB.
- AC-01 **NOT MET** Live-reader audit for every targeted history class, with preserved files listed: The audit table is only in open infra#2253, and its review found it omits a reader of the Claude session registry (F2)
- AC-02 **NOT MET** 14-day retention covers all agent CLIs on both hosts with keep-list and tests: On main the role runs on the primary host only (site.yaml:424-432); its session roots have no OpenCode and no second AGY account (defaults/main.yaml:62-80)
- AC-03 **NOT MET** Exact-head Opus 5.5 security APPROVE with dry-run list, green CI, merged: infra#2253 is open; its only review (62e80d89) is CHANGES_REQUESTED with two blocking findings
- AC-04 **NOT MET** Applied on both hosts: errors=0, refs_complete=true, freed GB reported: No apply or freed-GB record; the change is not merged
- Note: Codex SQLite, Claude projects, Grok, Cursor and AGY account a roots are already on main. #3169 now owns the second-host wiring; #3090 fixes related cleanup passes.

#### [machinery#3014](https://github.com/agentic-machinery/machinery/issues/3014) Monitor journal: typed tool-written outcome events (releases, site deploys, incidents, owner decisions)

- Action: **keep open**. PRs: none found.
- Remaining: Add typed outcome events, writers in the release, site deploy, incident and owner-decision tools, the raw-event exclusion with tests, then review and land.
- AC-01 **NOT MET** /api/journal stores typed one-line outcome events with links; source_key is idempotent: Storage, links and ON CONFLICT (source_key) exist (control_plane/driver_tracker.py:1382-1420), but JOURNAL_TYPES (:82) has no release, publish or resolved type
- AC-02 **NOT MET** Tools write release, publish/takedown, incident and owner-decision events: The only tool writer in machinery is ops/error_digest.py:750 (type note); release_advance, site deploy and freshness monitors write nothing to the journal
- AC-03 **NOT MET** PR merges, worker settlements and messages stay out: No exclusion guard or test on main; the type landed is still accepted by JOURNAL_TYPES
- AC-04 **NOT MET** Opus 5.5 APPROVE, green CI Gate, local proof, merged: No PR exists for this issue
- Note: Not started. The base store and de-duplication predate the issue. Its dependency #3012 (release windows) landed as 977feed4.

#### [machinery#3017](https://github.com/agentic-machinery/machinery/issues/3017) API adoption (3/4): publish authoritative Monitor URL map in rules and /api index

- Action: **keep open**. PRs: machinery#3078 (open), machinery#3047 (merged), machinery#3048 (merged), lu#14135 (merged).
- Remaining: Rebase #3078, resolve its review findings, get a cross-family APPROVE and land it.
- AC-01 **NOT MET** /api serves a grouped index checked against the live OpenAPI routes: lu_machinery/api/main.py:1592 still redirects /api to /docs with 307; the index is only in open #3078
- AC-02 **NOT MET** URL map in agents_extensions pointing to /api, with alignment tests: No URL map in rules/workflow.md; only a routes-exist test landed (4be39131, test_skill_instruction_routes.py)
- AC-03 **NOT MET** Opus 5.5 APPROVE, green CI Gate, /api proof, merged: #3078 is open with merge conflicts; its recorded review (b8fb0a10, gpt-6.2-sol) is CHANGES_REQUESTED
- Note: #3047, #3048 and lu#14135 only prepared the ground. #3078 is written by Opus, so its reviewer must come from another family than AC-03 names.

#### [machinery#3024](https://github.com/agentic-machinery/machinery/issues/3024) Directive follow-through: issue-linked lu-driver-state guards, /api/state/owner-orders/v1, and 06:30/18:30 UTC digest

- Action: **keep open**. PRs: none found.
- Remaining: Build all of it: the creation and close guards in lu-driver-state with tests, the owner-orders route with tests, the twice-daily digest timer, and the audit backfill.
- AC-01 **NOT MET** Refuse an operator_order without an issue; refuse closing without PR SHA or live-check evidence: driver_tracker.py:27-38 has no standing_rule kind and add() (line 245) checks only inflight and handoff_note; done needs only generic evidence (line 1496)
- AC-02 **NOT MET** /api/state/owner-orders/v1 lists open items over 3 days with issue state and red flags: git grep for owner-orders and owner_orders on main finds nothing
- AC-03 **NOT MET** Twice-daily timer sends one claude-cto summary and one journal entry: No owner-orders digest or timer in machinery or machinery-infra (git grep, 0 hits)
- AC-04 **NOT MET** Exact-head review approved, green CI, merged and closed out: No PR exists for this issue
- Note: No work started. Related open issue #3166 (orders reach workers) covers coordinators reading their inbox, not these guards.

#### [machinery#3037](https://github.com/agentic-machinery/machinery/issues/3037) Clarify AGY read-only Fleet delivery wording (P3 from #3036)

- Action: **keep open**. PRs: machinery#3036 (merged).
- Remaining: Reword the question hint for AGY read-only tasks as send-only, and split the wait comment into AGY account launches and AGY read-only launches with the publication broker.
- AC-01 **NOT MET** Prompt and help text say AGY read-only questions are send-only: runtime_context.py:352 still offers "Where Fleet questions are available, ask with ..." without saying that no reply can be received
- AC-02 **NOT MET** The wait comment names both AGY launch kinds correctly: The comment in worker.wait (worker.py:4917) still speaks of "the AGY sandbox" without that boundary; last changed by 3bca4826, before #3036
- Note: Small wording fix, no PR yet. #3036 is the source of the findings.

#### [machinery#3042](https://github.com/agentic-machinery/machinery/issues/3042) Review lineage and release CI wait: accept later same-head approval, judge rebound check runs

- Action: **keep open**. PRs: machinery#3041 (merged).
- Remaining: Fix both defects: accept a later same-head approval in _supersede and check_lineage, and use the rebound check rows in release_ci_wait, each with a failing-first test.
- AC-01 **NOT MET** A later same-head APPROVE after a refused incomplete attempt is accepted; test: review_lineage.py:610 still requires the later verdict to be on a different head; the file has not changed since 343d47da (16 Dec)
- AC-02 **NOT MET** release_ci_wait judges required checks on the rebound view; success then skipped is refused; test: release_advance.py:1459 still collapses the raw rollup rows after bound_rollup_judgment; no success-then-skipped test in tests/test_release_advance.py
- AC-03 **NOT MET** Exact-head review, green CI, merged, closeout: No fix PR exists
- Note: #3041 only recorded these findings; it did not fix them.

#### [machinery#3081](https://github.com/agentic-machinery/machinery/issues/3081) Retire the learn-ukrainian and kube-dojo API UIs once their features live in the machinery Monitor

- Action: **keep open**. PRs: machinery#3099 (merged), machinery#3104 (merged), machinery#3105 (open).
- Remaining: Accept or change the proposed dispositions, link the inventory here, open one issue per move (curriculum section, shared document list), finish #2949, then retire both UIs.
- AC-01 **NOT MET** Inventory table in this issue with a decision and an issue number for each move: docs/research/2026-12-20-api-ui-inventory.md (6fbe0666) lists every page and route, but its decisions are proposals, the moves have no issue numbers and this issue does not hold it
- AC-02 **NOT MET** Every move issue is merged and reachable from the Monitor home page: Only the first KubeDojo slice is merged (124be3a0); #2949 and PR #3105 are open, and no other move issue exists
- AC-03 **NOT MET** The learn-ukrainian API UI is retired: The product still has scripts/project_api/ with its routers on main
- AC-04 **NOT MET** The kube-dojo API UI is retired: scripts/local_api.py and scripts/local_api/ are still on kube-dojo main
- Note: Planned to start after #2949 ships, so only the inventory was due. The inventory recommends two moves and dropping the rest.

#### [machinery#3082](https://github.com/agentic-machinery/machinery/issues/3082) Fable 5.2 only in the last 36 hours before a Claude reset, on unspent pools, with an evaluation log

- Action: **keep open**. PRs: none found.
- Remaining: Build the guarded setting with a test per refusal reason, add the evaluation log, run it for three windows and write the note.
- AC-01 **NOT MET** A spender setting allows Fable 5.2 only under the stated conditions, with refusal tests: No such setting on main: model_catalog.yaml:679 still describes Fable 5.2 as explicit pin only, and no 36-hour or unspent-pool check for it exists
- AC-02 **NOT MET** Every Fable run is logged with rounds, findings, time and allowance next to Opus runs: git grep finds no evaluation log on main
- AC-03 **NOT MET** A short evaluation note after three windows: No evaluation note in docs
- Note: Fable runs already happened without the guard: #3116 (merged) and #3090 (open) name claude-fable-5-2 as author, and #3090 is eval A against Opus eval B (#3092). Their data could seed the log.

#### [machinery#3089](https://github.com/agentic-machinery/machinery/issues/3089) AGY account sandbox: task store and ownership ledger read-only, custody writes on the host

- Action: **keep open**. PRs: none found.
- Remaining: Write the design and get it reviewed, then make both stores read-only in the account sandbox, move accept and custody writes to the host, and prove one AGY review and takeover per server.
- AC-01 **NOT MET** Council-reviewed design: which records become read-only and which operations move to the host: No design document for this on main or in a linked PR
- AC-02 **NOT MET** Task store and ownership ledger are read-only in the AGY account sandbox; tests prove refusal: The account launcher on main has no read-only mount for the task store or ledger yet
- AC-03 **NOT MET** No regression in AGY review, takeover and queue flows on both servers: Nothing to test yet: no change has been made
- Note: Comes from review of PR #3086 (#2465), which is still open. The ordinary read-only AGY sandbox already masks the task store.

#### [machinery#3093](https://github.com/agentic-machinery/machinery/issues/3093) Dispatcher: reserve the write slot between admission dry-run and launch

- Action: **keep open**. PRs: none found.
- Remaining: Add the reservation with race and expiry tests, and stop writing failed records for capacity refusals.
- AC-01 **NOT MET** A successful dry-run takes a short reservation that the launch consumes: host_admission.py:308 check(dry_run=True) is report-only and no reservation exists between dry-run and launch
- AC-02 **NOT MET** An expired reservation frees the slot; tests for race and expiry: No reservation code or tests on main
- AC-03 **NOT MET** Refused starts never create a failed task record: record_refusal still calls store.record_admission_refusal for capacity refusals, which writes status="failed" (store.py:885)
- Note: #3132 covers the same race for the readiness probe only and would be solved by this fix; #2960 AC-P5 shares the third criterion. Fold #3132 into this issue.

#### [machinery#3095](https://github.com/agentic-machinery/machinery/issues/3095) Archived task records: compress settled records and read them back everywhere

- Action: **keep open**. PRs: none found.
- Remaining: Do the reader audit, add monthly packing with a manifest before the 30-day delete, add read-through to every reader, and test dispatcher and Monitor lookups.
- AC-01 **NOT MET** Reader audit listing every task-record reader: No audit on main; task_record_store.py only describes three reader contracts for the older uncompressed archive
- AC-02 **NOT MET** Nightly packing with a manifest; read-through for every reader: No compression or manifest code in task_record_store.py or lu_machinery/maintenance; the nightly job deletes old records instead
- AC-03 **NOT MET** Tests prove dispatcher and Monitor resolve an archived task: Readers fall back only to the plain archive folder (delegate_router.py:174); nothing covers a packed record
- Note: Split from #3080. The issue measured only about 0.4 GB saved for about 15 changed readers, so check that it is still worth doing next to #3169.

#### [machinery#3098](https://github.com/agentic-machinery/machinery/issues/3098) News that affects a site becomes a tracked update issue automatically

- Action: **keep open**. PRs: none found.
- Remaining: Add the relevance rules, the affected-page lookup, one-issue-per-item filing with updates, the coordinator card with due dates, and the replay test.
- AC-01 **NOT MET** Each intake item is matched to a project by rules on source, keywords and versions: intake/kubedojo.py tags its own feed as kube-dojo by source; no rule matches items to learn-ukrainian or to version pins and exam names in a site
- AC-02 **NOT MET** A relevant item finds affected pages and files or updates one issue in that repo: No page lookup or issue creation anywhere in lu_machinery/intake or news_store.py (git grep)
- AC-03 **NOT MET** The stream coordinator gets a card; time-bound items carry a due date: Not on main; intake only writes news items
- AC-04 **NOT MET** Replay test: CKNE and the 1.38 release give issues, a non-relevant item gives none: tests/intake/test_cli_kubedojo_drift.py:259 checks that CKNE is collected, not that an issue results
- Note: Collection of the CKNE announcement was fixed by 78952e41 (#3043), so the input exists; the step from news to site work does not.

#### [machinery#3129](https://github.com/agentic-machinery/machinery/issues/3129) Merge-group results reach task traces for failed and successful attempts

- Action: **keep open**. PRs: machinery#3085 (merged).
- Remaining: Emit merge-group results from the keeper for successful and failed attempts, bound to the attempt and its owning task, with a test that fails when the owning task gets no span.
- AC-01 **NOT MET** Keeper passes attempt-bound results with the owning task for failed and successful attempts: merge_queue_keeper.py _emit_merge_group_result is called only for a failing run (line 2449) and passes receipt=None; the keeper has no later change on main
- AC-02 **NOT MET** Test fails when a merge-group attempt produces no span for its owning task: tests/telemetry/test_otlp_export.py has no merge_group case, and no keeper test checks spans
- Note: #3085 added only the exporter side (otlp.py event_spans) and moved this finding here.

#### [machinery#3132](https://github.com/agentic-machinery/machinery/issues/3132) Tool-readiness probe leaves no refused task record when a slot is taken mid-launch

- Action: **keep open**. PRs: machinery#3087 (closed), machinery#3140 (merged).
- Remaining: Make the probe admission and launch atomic (or suppress the refused record for probes) in the dispatcher, with a test for the lost-slot race.
- AC-01 **NOT MET** Probe admission and launch are one atomic step, or a refusal writes no record: lu_machinery/ops/tool_readiness.py still runs --dry-run and then dispatches; its comment says a lost slot leaves that one record; docs/runbooks/tool-readiness.md cites #3132 as open
- AC-02 **NOT MET** Test fails when a refused probe leaves a task record: tests/ops/test_tool_readiness.py covers retry and back-off after refusals, but no test asserts that no task record remains

#### [machinery#3149](https://github.com/agentic-machinery/machinery/issues/3149) Merge-queue keeper reports a merged PR as ejected

- Action: **keep open**. PRs: none found.
- Remaining: Before the ejection alert, re-read the PR and treat MERGED as success; retry or report unknown when no merge-group run is found; add a test for a PR that leaves the queue by merging.
- AC-01 **NOT MET** Keeper re-reads PR state and treats MERGED as success before reporting an ejection: merge_queue_keeper.py:4215-4228 sends the alert on exited, queued False and comment_safe only; the fresh state read at :3824 is not used there. No such test
- AC-02 **NOT MET** Unknown merge_group runs are not reported as an ejection: _queue_cto_alert (merge_queue_keeper.py:1999) still sends the ejection text with _run_ids, which prints unknown for an empty list
- Note: No PR or commit on main names this issue.

#### [machinery#3154](https://github.com/agentic-machinery/machinery/issues/3154) Page-check browser cannot start in the read-only worker sandbox

- Action: **keep open**. PRs: none found.
- Remaining: Provide one supported sandboxed browser start for read-only workers without --no-sandbox, a canary that asserts the sandbox is on, and a runbook entry.
- AC-01 **NOT MET** Read-only sandbox has one approved way to run the browser sandboxed: dispatcher/write_boundary.py:2388 still passes --disable-userns and nothing on main adds a namespace for Chrome; no commit since the issue touches it
- AC-02 **NOT MET** Test or canary starts the browser in the read-only sandbox and fails if it cannot: The tool-readiness browser step calls chromium.launch with channel chrome and no chromiumSandbox option, so it does not prove a sandboxed start (tool_readiness.py:97)
- AC-03 **NOT MET** Page-check runbook names the supported route: No file in docs/runbooks describes a browser route for read-only workers; tool-readiness.md:16 only lists the step
- Note: Playwright leaves the Chromium sandbox off unless chromiumSandbox is set, so a green tool-readiness browser cell would not show that this is fixed.

#### [machinery#3160](https://github.com/agentic-machinery/machinery/issues/3160) Route Claude work to Opus 5.6 and admit Sonnet 5.6

- Action: **keep open**. PRs: machinery#3161 (open), machinery#3175 (open), infra#2297 (merged).
- Remaining: Land #3175 and close #3161; then the launcher, rules and prompt part and the AGY adapter part; release, install and record dry-run results.
- AC-01 **NOT MET** Resolver and dry-runs pick claude-opus-5-6 where 5.5 was picked (except the CTO seat): review/model_catalog.py:1218 on main documents claude-opus-5-6 as an unknown model and job_routing.yaml still routes claude-opus-5-5
- AC-02 **NOT MET** claude-sonnet-5-6 admitted for bounded code; Sonnet 5.5 and Fable refused: tests/agent_runtime/test_root_model_catalog.py:953 asserts claude-sonnet-5-6 resolves to None on main
- AC-03 **NOT MET** Anti-overcaution text reaches a real Claude worker prompt: PRs #3161 and #3175 both leave this to a second part that has no PR yet
- AC-04 **NOT MET** Receipts record the model that answered when a safeguard falls back: Implemented only in open PRs #3161 and #3175
- AC-05 **NOT MET** Both parts reviewed, green, merged, released and installed: Part 1 is open as #3175 (it supersedes #3161); parts 2 and 3 have no PR
- Note: The launcher-default change in the companion repository merged after the audit snapshot.

#### [machinery#3162](https://github.com/agentic-machinery/machinery/issues/3162) Server 2 runs only part of the fleet: missing model catalog and account bindings, placement does not check

- Action: **keep open**. PRs: machinery#3172 (open).
- Remaining: Land #3172 (AC-03, AC-04, AC-06). In the companion configuration: same catalog overlay, Codex and Claude bindings, repository checkouts and slice limits on every server (AC-01, 02, 05, 08, 09). Find and fix the site dependency refusal (AC-07).
- AC-01 **NOT MET** Server 2 gets the same model catalog overlay as main through configuration management: The companion configuration defines a catalog override for the main server only
- AC-02 **NOT MET** Server 2 has the same account bindings as main: Recorded comment 2026-12-22 00:16: only the Codex bindings were copied, by hand, and the next apply reverts them; nothing records the Claude ones
- AC-03 **NOT MET** Servers report models and accounts; placement refuses with the missing item named: dispatcher/placement.py on main has no model or account capability check; it is implemented only in open PR #3172
- AC-04 **NOT MET** Test fails if a task is placed on a server without its model or account: No such test on main; claimed in open PR #3172
- AC-05 **NOT MET** Server 2 has checkouts of every fleet repository and the access it needs: Reinstated by the 00:28 comment; the companion configuration registers only public repositories for the second server
- AC-06 **NOT MET** Private-repository refusal removed, with a test: dispatcher/cli.py:1279, :1502 and :1505 still raise placement_repo_private_unsupported
- AC-07 **NOT MET** Placed site work prepares its dependencies on server 2, with a test: hands_serve.py:956 provisions them and test_hands_ssh.py:277 covers refusals, but a live run failed with placed_site_deps_invalid on 2026-12-22 and nothing on main fixes it
- AC-08 **NOT MET** Configuration renders the same Codex and Claude bindings on every server: The companion role default still renders one Codex label for the second server
- AC-09 **NOT MET** resource_limits role renders the dispatch slice limits on every server: The companion playbook applies resource_limits to the main server only
- Note: AC-05..AC-09 come from comments. Adding any missing login on the second server is an operator step.

#### [machinery#3163](https://github.com/agentic-machinery/machinery/issues/3163) Open pull requests: land or close every stale PR, then cap open PRs per lane

- Action: **keep open**. PRs: lu#14192 (closed), lu#14201 (closed), lu#14202 (closed), lu#14204 (closed), lu#14206 (closed), lu#14208 (closed), infra#2296 (merged), machinery#3174 (open), machinery#3175 (open).
- Remaining: Land or close the 29 remaining PRs from before 2026-12-22 and add the two-open-PRs-per-lane refusal to dispatch.
- AC-01 **NOT MET** Each PR open on 2026-12-21 is merged or closed with its reason: gh pr list on 2026-12-22 00:55 UTC: 35 open in the four repositories (machinery 15, infra 3, kube 4, lu 13); 29 of them were opened by 2026-12-21
- AC-02 **NOT MET** Dispatch refuses a new write task for a lane with two open PRs, typed refusal: No open-PR cap or refusal code in lu_machinery/dispatcher (searched admission.py, checks.py, cli.py and store.py)
- AC-03 **MET** Open-PR count per repository shown on the Monitor page: lu_machinery/api/dashboards/pull-requests.html titles each repository with its open_total; projects.html:1740 shows it per project
- Note: AC-03 already existed before the issue was filed. Successor of #3122.

#### [machinery#3164](https://github.com/agentic-machinery/machinery/issues/3164) Clean workspace: worktrees only for live tasks, branches only for open PRs, on both servers

- Action: **keep open**. PRs: none found.
- Remaining: Remove remote branches without an open PR, clear or justify idle worktrees on both servers, include the second server in the leftovers measure and alert on daily growth.
- AC-01 **UNKNOWN** Every worktree belongs to a live task or has a recorded reason: Host state. Settle with: curl -s http://127.0.0.1:8765/api/git/cleanup and read the worktrees classes for each repository, on both servers
- AC-02 **NOT MET** Every remote branch belongs to an open PR or is removed: GitHub on 2026-12-22: 324 remote branches (machinery 129, kube 85, infra 80, lu 30) against 35 open PRs
- AC-03 **NOT MET** Scheduled check reports residue daily and alerts when it grows: The lu_fleet_git_leftovers gauge and a growth alert exist, but the alert needs three straight days of growth, and git_hygiene_router.py reads only the checkouts beside the Monitor

#### [machinery#3166](https://github.com/agentic-machinery/machinery/issues/3166) Orders reach workers: coordinators read their inbox, and the CTO verifies execution

- Action: **keep open**. PRs: none found.
- Remaining: Refuse a child dispatch while the coordinator has pending orders; alert the sender when an order is unconsumed after 15 minutes; put fixed inbox check points into the rules every worker gets.
- AC-01 **NOT MET** A coordinator consumes its inbox before each dispatch, enforced by the dispatcher: core.md:29 and the drive-epic skill ask for it in prose; the dispatcher has no pending-delivery check (its only inbox use is the worker identity, environment.py:380)
- AC-02 **NOT MET** Unconsumed order older than 15 minutes alerts the sender: signals.yaml has no such detector; an existing watcher covers only live terminal lanes and always notifies the CTO, not the sender or dispatched coordinators
- AC-03 **NOT MET** Long-running workers check their inbox at fixed points named in the worker contract: Only the full-send (SKILL.md:24) and review-loop (:27) skills name drain points; the core rule covers the live driver only

#### [machinery#3167](https://github.com/agentic-machinery/machinery/issues/3167) Task status must match delivery: a task whose PR merged is not reported as failed

- Action: **keep open**. PRs: none found.
- Remaining: Read the records of the two tasks reported failed on 2026-12-21, find which path missed the merge (for example an unrescuable cause, a dirty tree or ambiguous attribution), fix it and add a test for that path.
- AC-01 **NOT MET** A task whose PR merged is reported done with the merge SHA: worker.py:1524-1534 and :2319 do this for rescuable causes, but two such tasks were recorded as failed on 2026-12-21 and no later commit changes it
- AC-02 **MET** A test fails if a merged deliverable is reported as failed: tests/dispatcher/test_core_branch_start.py:334 test_split_delivery_preserves_provider_failure_evidence expects done when the PR merged and failed otherwise
- Note: The merged-PR rescue predates the issue, so only uncovered paths remain. The issue does not name the two task ids.

#### [machinery#3168](https://github.com/agentic-machinery/machinery/issues/3168) Issue backlog: close duplicates and obsolete issues, from 353 open to under 100

- Action: **keep open**. PRs: none found.
- Remaining: Apply the dispositions from this audit, give every kept issue an owner and bring the total below 100.
- AC-01 **NOT MET** Each open issue is kept with an owner, closed with evidence, or moved: No recorded disposition list on the issue or on main; this audit is input for it
- AC-02 **NOT MET** Under 100 open issues across the four repositories: gh issue list on 2026-12-22 00:55 UTC: 364 open (machinery 122, lu 117, infra 76, kube 49), up from 353

#### [machinery#3169](https://github.com/agentic-machinery/machinery/issues/3169) Disk retention runs on a schedule on both servers, with an alert when it stops

- Action: **keep open**. PRs: infra#2298 (open).
- Remaining: Land and apply the open companion PR (AC-01, AC-03), let the census measure root-owned directories (AC-04), then bring and record main-server disk use below 70%.
- AC-01 **NOT MET** Retention for records, scratch, caches and old releases scheduled on both servers: On the companion main branch the retention and cleanup timers apply to the main server only; the change for both servers is an open PR
- AC-02 **UNKNOWN** Main-server disk use below 70%: Host state; the issue records over four-fifths full on 2026-12-21. Settle with: df --output=pcent / on the main server
- AC-03 **NOT MET** Alert when a retention job has not succeeded for 48 hours: The companion alert rules cover expired items and a stopped census, not the last success of a retention job; the new alert is in the open PR
- AC-04 **NOT MET** Census measures root-owned directories on both servers: hygiene/disk_census.py:347 and :405 only count directories it cannot list (unreadable_dirs); their size is not measured

#### [machinery#3170](https://github.com/agentic-machinery/machinery/issues/3170) Foundation fixes before scaling the builds again (tracking)

- Action: **keep open**. PRs: none found.
- Remaining: Finish the 13 linked tickets; no work of its own.
- AC-01 **NOT MET** Every linked ticket is closed as completed with evidence, or moved with its reason: All 13 linked tickets are open: lu#14207, #14216, #14210; machinery #3162, #2960, #3163, #3164, #3169, #3165, #3166, #3167, #3168; infra#2144
- Note: Tracking issue without native sub-issues; the list is in the body.

#### [machinery#3171](https://github.com/agentic-machinery/machinery/issues/3171) Dispatch derives brief headers, card sections and repository keys itself: no hand-typed duplicates

- Action: **keep open**. PRs: none found.
- Remaining: All seven ACs. AC-07 needs the capability report from PR #3172.
- AC-01 **NOT MET** Dispatch writes the brief header; a hand-written one that disagrees is replaced: dispatcher/brief_gate.py:221 still refuses brief_identity_mismatch and :315 refuses an undeclared new path
- AC-02 **NOT MET** issue-create always writes a Dependencies section: publish/github.py never writes one; checks.py:875 still refuses a card without it
- AC-03 **NOT MET** Dispatch accepts owner/name as well as the fleet key: dispatcher/git.py:368 raises unknown repository key for anything but a registry key
- AC-04 **NOT MET** Tests fail if any of these can refuse a start that states each fact once: The behaviours do not exist, so there is no such test
- AC-05 **NOT MET** Write task based on an open PR head without --branch is refused at start: brief_gate.py:237 refuses only when --pr is passed without --branch; a base on a PR head alone is not caught
- AC-06 **NOT MET** Task that must review on a PR with a spent budget is refused at start, with advice: checks.py:1067 refuses only review dispatches; author tasks are not checked, and the advice (store.py:790) is to escalate, not to open a fresh PR
- AC-07 **NOT MET** dispatch --dry-run runs every start check, including the target server capabilities: Placement on main has no model or account capability check (see #3162 AC-03), so a dry run cannot report it
- Note: Closed as not planned on 2026-12-22 00:05 and reopened with AC-05..AC-07 added. The closing comment argued against AC-01..AC-03, so the CTO should say whether they are still wanted.

#### [machinery#3173](https://github.com/agentic-machinery/machinery/issues/3173) Move remembered rules into code, config and CI; eval or delete the rest

- Action: **keep open**. PRs: none found.
- Remaining: Write the rule inventory, file the 10 deterministic candidates, build the eval suite for kept rules and remove the delete class in one PR with byte counts.
- AC-01 **NOT MET** Inventory of every rule, each classed deterministic, judgment or delete: No such inventory in docs or agents_extensions on main
- AC-02 **NOT MET** Top 10 deterministic candidates filed as issues under #3170: #3171, #3167, #3165 and #2960 exist, but there is no list of 10 and nothing for the frozen-page flag with a CI check
- AC-03 **NOT MET** Judgment rules have a small eval suite that runs locally: No rule eval suite on main; lu_machinery/bakeoff grades reviewers, not rules
- AC-04 **NOT MET** Delete-class rules removed in one PR; core shrinks with byte counts reported: agents_extensions/shared/rules/core.md is still 39,790 bytes and no such PR exists

### kube-dojo.github.io (42)

#### [kube#2272](https://github.com/kube-dojo/kube-dojo.github.io/issues/2272) Epic: complete evidence-backed KubeDojo content upgrade

- Action: **keep open**. PRs: kube#2301 (merged), kube#2303 (merged), kube#2304 (merged), kube#2314 (merged), kube#2318 (merged), kube#2327 (merged), kube#2330 (merged), kube#2332 (merged), kube#2333 (merged), kube#2341 (merged), kube#2342 (merged), kube#3732 (merged), kube#4121 (merged), kube#4767 (merged).
- Remaining: Accept the other 1,042 English pages (1 Prerequisites, 48 Linux, 272 Kubernetes, all of Cloud/Platform/On-Prem/AI/AI-ML/shared, 73 book), then Ukrainian #2291; schedule a freshness check; restate or drop the criteria whose owners (#2292-#2295) closed as not planned.
- AC-01 **NOT MET** Every current page has an evidence-backed reviewed disposition: docs/content-upgrade/page-reviews.json at 470ae8e23 has 55 page rows (all retain, digests match) against 1,097 English and 562 Ukrainian pages in src/content/docs.
- AC-02 **NOT MET** Every demonstrated coverage gap filled or resolved; all eight portfolios and hubs accounted for: Gap review and inventory exist (docs/content-upgrade/gap-review-ai-2026-12-20.md, inventory-2026-12-20.md) but #4775 is still open and track issues #2278-#2287 are open.
- AC-03 **NOT MET** Factual and editorial checks recorded apart from structure; unsupported claims corrected: Layers are separate in the ledger (technical_source, editorial_review, structural_checks), but only 55 pages have them; #4101 still lists unsupported claims in published Chapters 50-52.
- AC-04 **NOT MET** Practical outcomes have exercises plus real execution receipts: Ledger lab_execution: 41 pass and 14 not_applicable, on 55 pages only. No current lab receipt row exists for Cloud, Platform, On-Premises, AI or AI/ML pages.
- AC-05 **NOT MET** All 73 book chapters have contracts, visible sources, source and editorial review: status.yaml: 40 accepted, 20 capacity_plan_anchored, 11 prose_ready, 1 prose_review, 1 researching. 55 of 73 chapters have no Sources text; only ch-10 has an accepted ledger row.
- AC-06 **NOT MET** Full Ukrainian edition current, faithful, reviewed, with working routes: 562 Ukrainian pages exist; 535 English pages have no Ukrainian counterpart and no uk/ page has a ledger row. #2291 is open and parked by design.
- AC-07 **NOT MET** Applied routes, accessibility, links, tests, builds, smoke pass at final revision: No final revision exists yet. Pages deploy of 470ae8e23 succeeded, but applied routes #2292 and accessibility #2293 were closed as not planned, without whole-program proof.
- AC-08 **NOT MET** Translation issues and every child issue/PR reconcile with delivery evidence: 16 of 100 direct sub-issues are open, including all track, book, Ukrainian and shared-page workstreams.
- AC-09 **NOT MET** Freshness and maintenance checks documented and operational: Release playbook, acceptance guard and smoke reporter run, but scripts/quality/watchlist_staleness.py is wired into no workflow, and EN/UK drift owner #2294 closed not planned.
- Note: Sub-issues: 84 of 100 closed. Body is slightly stale: it says 54 of 1,093 accepted, main has 55 of 1,097 (Linux networking hub added by 80f445132). #2275, #2277 and #2295 closed as duplicates of this epic, so their scope now sits here only.

#### [kube#2279](https://github.com/kube-dojo/kube-dojo.github.io/issues/2279) [Content upgrade T02] Upgrade every Linux section with verified system behavior and practical diagnosis

- Action: **keep open**. PRs: kube#2333 (merged), kube#2425 (merged), kube#2427 (merged), kube#2432 (merged), kube#2589 (merged), kube#2592 (merged), kube#2595 (merged), kube#2598 (merged), kube#2601 (merged), kube#2603 (merged), kube#2607 (merged), kube#2608 (merged), kube#2609 (merged), kube#2611 (merged), kube#2615 (merged), kube#2616 (merged), kube#2619 (merged), kube#2620 (merged), kube#2623 (merged), kube#2624 (merged), kube#2628 (merged), kube#2629 (merged), kube#2630 (merged), kube#2638 (merged), kube#2640 (merged), kube#2642 (merged), kube#2644 (merged), kube#2647 (merged), kube#2663 (merged), kube#3500 (merged), kube#3537 (merged), kube#4759 (merged), kube#4761 (merged), kube#4799 (merged).
- Remaining: Accept the other 48 pages (all 37 modules, 11 hubs) with source, editorial, lab and smoke evidence, starting with the command errors reported on 2026-12-18. Add Linux lab proofs, cleanup steps and Daily packs, settle Ukrainian counterparts, then post the closeout on #2272.
- AC-A1 **MET** Path-bounded packets and official manual/kernel/distribution sources per section: Batches P01-P21 name 49 unique paths, equal to the 49 files under linux/. All 9 sections had an evidence packet (#2613-#2627), and grep finds a Sources section with official links in 37/37 modules.
- AC-A2 **NOT MET** Privileged examples state environment and reset; outputs actually observed: No Linux proof in scripts/labs/proofs; observed runs are recorded only for the namespace labs and 6.1 Part 2 (#2333). module-4.4-seccomp.md:618-706 writes /tmp profiles and has no cleanup step.
- AC-A3 **NOT MET** Diagnosis tasks need evidence, not a supplied cause: 6.1 was fixed (#2333, #3537), but module-6.3-process-debugging.md:823 still titles its diagnosis task 'Create and Diagnose an Open Deleted File', which gives the cause away.
- AC-A4 **NOT MET** Progression, workload, assessments and translated counterparts reconciled: Time bands are done (#2589-#2611), but 8 section hubs have no Ukrainian counterpart (41 of 49 files) and only one page has a current assessment review.
- T02-P01..T02-P06 (6) **NOT MET** Everyday Use, System Essentials, Container Primitives batches: No row for any of these 16 pages in page-reviews.json. Errors reported 2026-12-18 are still there: module-0.1-cli-power-user.md:419, :694 and module-0.4-services-logs.md:210.
- T02-P07 **NOT MET** Networking hub, 3.1, 3.2: Only the hub is accepted (80f44513, #4799). Modules 3.1 and 3.2 have no ledger row.
- T02-P08..T02-P21 (14) **NOT MET** Networking 3.3-3.4, Security, Operations and the track hubs: build_coverage on snapshot 470ae8e2 gives 0 accepted among these 30 pages; 6.1 and its hub have only superseded rows from the older workflow.
- AC-01 **NOT MET** 37/37 current accepted modules, Daily eligibility, hubs and other pages: Coverage on snapshot 470ae8e2: 0/37 modules and 1/49 pages accepted. src/data/daily/registry.ts has no Linux pack.
- AC-02 **NOT MET** Independent reconciliation of the ledger against the full scope: Nothing to reconcile yet: page-reviews.json has one linux/ row, and no reconciliation is recorded.
- AC-03 **NOT MET** Canonical results, held-out proof and dispositions linked on #2272: No Linux closeout on #2272; its 2026-12-18 comment lists Linux Networking as work to resume.
- Note: All 11 sub-issues are closed; they delivered time bands and evidence notes, not page acceptance. The first four body criteria are labelled AC-A1..A4 because the later plan section reuses AC-01..03. Work is parked behind #2278.

#### [kube#2280](https://github.com/kube-dojo/kube-dojo.github.io/issues/2280) [Content upgrade T03] Upgrade all Kubernetes certification and specialty routes against verified objectives

- Action: **keep open**. PRs: kube#2376 (merged), kube#2457 (merged), kube#2458 (merged), kube#2459 (merged), kube#2460 (merged), kube#2461 (merged), kube#2462 (merged), kube#2463 (merged), kube#2464 (merged), kube#2465 (merged), kube#2466 (merged), kube#2468 (merged), kube#2473 (merged), kube#2476 (merged), kube#2484 (merged), kube#2538 (merged), kube#2539 (merged), kube#2540 (merged), kube#2541 (merged), kube#2551 (merged), kube#2552 (merged), kube#2553 (merged), kube#2556 (merged), kube#2695 (merged), kube#2697 (merged), kube#2699 (merged), kube#2701 (merged), kube#2703 (merged), kube#2971 (merged), kube#2974 (merged), kube#2977 (merged), kube#2980 (merged), kube#2983 (merged), kube#3958 (merged), kube#3960 (merged), kube#3961 (merged), kube#3962 (merged), kube#3963 (merged), kube#3965 (merged), kube#3966 (merged), kube#3969 (merged), kube#3970 (merged), kube#3971 (merged), kube#3972 (merged), kube#3973 (merged), kube#3974 (merged), kube#3976 (merged), kube#3977 (merged), kube#3978 (merged), kube#3979 (merged), kube#3980 (merged), kube#3981 (merged), kube#3982 (merged), kube#3984 (merged), kube#3985 (merged), kube#3986 (merged), kube#4000 (merged), kube#4001 (merged), kube#4002 (merged), kube#4008 (merged), kube#4009 (merged), kube#4017 (merged), kube#4018 (merged), kube#4024 (merged), kube#4025 (merged), kube#4030 (merged), kube#4031 (merged), kube#4033 (merged), kube#4036 (merged), kube#4051 (merged), kube#4064 (merged), kube#4067 (merged), kube#4072 (merged), kube#4073 (merged), kube#4095 (merged), kube#4096 (merged), kube#4113 (merged), kube#4114 (merged), kube#4150 (merged), kube#4153 (merged), kube#4163 (merged), kube#4164 (merged), kube#4172 (merged), kube#4175 (merged), kube#4179 (merged), kube#4180 (merged), kube#4185 (merged), kube#4196 (merged), kube#4199 (merged), kube#4202 (merged), kube#4209 (merged), kube#4212 (merged), kube#4645 (merged), kube#4650 (merged), kube#4654 (merged), kube#4657 (merged), kube#4664 (merged), kube#4665 (merged), kube#4668 (merged), kube#4670 (merged), kube#4672 (merged), kube#4673 (merged), kube#4675 (merged), kube#4676 (merged), kube#4678 (merged), kube#4679 (merged), kube#4680 (merged), kube#4681 (merged), kube#4684 (merged), kube#4685 (merged), kube#4687 (merged), kube#4688 (merged), kube#4691 (merged), kube#4694 (merged), kube#4695 (merged), kube#4696 (merged), kube#4697 (merged), kube#4698 (merged), kube#4700 (merged), kube#4701 (merged), kube#4702 (merged), kube#4703 (merged), kube#4704 (merged), kube#4705 (merged), kube#4706 (merged), kube#4707 (merged), kube#4708 (merged), kube#4709 (merged), kube#4711 (merged), kube#4712 (merged), kube#4713 (merged), kube#4714 (merged), kube#4716 (merged), kube#4717 (open), kube#4718 (merged), kube#4719 (merged), kube#4722 (merged), kube#4723 (merged), kube#4724 (merged), kube#4725 (merged), kube#4728 (merged), kube#4729 (merged), kube#4730 (merged), kube#4731 (merged), kube#4733 (merged), kube#4749 (merged), kube#4750 (merged), kube#4751 (merged), kube#4752 (merged), kube#4753 (merged), kube#4754 (merged), kube#4756 (merged), kube#4757 (merged), kube#4758 (merged), kube#4760 (merged), kube#4762 (merged), kube#4763 (merged).
- Remaining: Accept the other 195 modules plus hubs and quizzes (source, editorial, lab, smoke). Pin objective documents for every exam and map them to lessons and assessments. Prove the remaining labs. Decide the deferred mock exams. Finish held PR #4717 and the CKAD Part 0 and Part 5 hubs. Then reconcile the ledger and post the exit on #2272.
- A1 **NOT MET** Pin official objective documents and dates; set the version separately for each exam: Partial: docs/pins/kubernetes.yaml pins version, source and date for 7 exams (CKA CKAD CKS CKNE CNPE KCNA KCSA). No objective document is pinned there; CAPA CBA CCA CGOA CNPA ICA KCA LFCS OTCA PCA FOCP have no entry.
- A2 **NOT MET** Map every official objective to lesson content and assessment: Partial: hubs such as lfcs, cca and pca map topics to modules, but without a dated objective source or assessments. The cka, ckad, cks, kcna and kcsa hubs map only domain weights. CKNE has a map (#4777).
- A3 **NOT MET** Validate all relevant commands, manifests and failure/repair tasks in the documented environment: scripts/labs/proofs has 10 k8s files (CKA 1.1-1.7, 2.1, 2.2; CKNE 1.1), plus the CKA 5.1 script and a recorded CKA 2.6 run. k8s/ has 199 modules.
- A4 **NOT MET** Review mock exams, specialty routes, hubs and Ukrainian fidelity: cka/part6-mock-exams/index.md says "Deferred for now". No specialty route or hub has a ledger row. Ukrainian cka module-3.4-ingress.md:120 still applies the ingress-nginx manifest from a moving branch.
- T03-P01..T03-P93 (93) **NOT MET** Full-page batches: 261 listed pages accepted: No batch is complete. docs/content-upgrade/page-reviews.json accepts 3 k8s pages: CKA 2.1, 2.2, 2.6 (digests match main). Their batches P14 and P16 also list unaccepted pages. 0 of 93 boxes ticked.
- AC-01 **NOT MET** 198/198 original modules accepted, with Daily packs and currency gates: 3 of 198 accepted in page-reviews.json. src/data/daily/registry.ts registers 3 k8s packs (CKA 2.1, 2.2, 2.6); withdrawn.ts lists 38 withdrawn k8s packs.
- AC-02 **NOT MET** Independent reconciliation of the ledger against the full scope: Nothing to reconcile yet: 3 of 198 modules accepted. No reconciliation record in docs/content-upgrade or the issue comments.
- AC-03 **NOT MET** Link results, held-out proof and dispositions on #2272; clean closeout: The latest #2272 comments (to 2026-12-18) give 54 of 1,092 pages accepted and say the program is paused; no certification exit is recorded.
- Note: Epic: 73 sub-issues, all closed; parked since 2026-12-18. Many lesson repairs merged, but they are not page acceptance. CKAD 2.5, CKAD 4.7 and CKS 4.5 are on main but in no batch. The CKAD Part 0 hub still has the opening sentence its source check refused.

#### [kube#2281](https://github.com/kube-dojo/kube-dojo.github.io/issues/2281) [Content upgrade T04] Upgrade every Cloud section and provider-specific learning route

- Action: **keep open**. PRs: kube#2324 (merged), kube#2705 (merged), kube#2707 (merged), kube#2709 (merged), kube#2711 (merged), kube#2713 (merged), kube#3007 (merged), kube#3010 (merged), kube#3013 (merged), kube#3016 (merged), kube#3019 (merged), kube#3022 (merged), kube#3025 (merged), kube#3028 (merged), kube#3031 (merged), kube#3034 (merged), kube#3037 (merged), kube#3040 (merged), kube#3043 (merged), kube#3046 (merged), kube#3049 (merged), kube#3052 (merged), kube#3055 (merged), kube#3058 (merged), kube#3061 (merged), kube#3064 (merged), kube#3067 (merged), kube#3070 (merged), kube#3073 (merged), kube#3076 (merged), kube#3079 (merged), kube#3082 (merged), kube#3085 (merged), kube#3088 (merged), kube#3091 (merged), kube#3094 (merged), kube#3097 (merged), kube#3100 (merged), kube#3103 (merged), kube#3106 (merged), kube#3109 (merged), kube#3112 (merged), kube#3115 (merged), kube#3118 (merged), kube#3121 (merged), kube#3124 (merged), kube#3127 (merged), kube#3130 (merged), kube#3133 (merged), kube#3136 (merged), kube#3139 (merged), kube#3142 (merged), kube#3145 (merged), kube#3148 (merged), kube#3151 (merged), kube#3154 (merged), kube#3157 (merged), kube#3160 (merged), kube#3163 (merged), kube#3166 (merged), kube#3169 (merged), kube#3172 (merged), kube#3175 (merged), kube#3178 (merged), kube#3181 (merged), kube#3184 (merged), kube#3188 (merged), kube#3191 (merged), kube#3194 (merged), kube#3197 (merged), kube#3200 (merged), kube#3203 (merged), kube#3206 (merged), kube#3209 (merged), kube#3212 (merged), kube#3215 (merged), kube#3218 (merged), kube#3221 (merged), kube#3224 (merged), kube#3227 (merged), kube#3230 (merged), kube#3233 (merged), kube#3236 (merged), kube#3239 (merged), kube#3242 (merged), kube#3245 (merged), kube#3249 (merged), kube#3254 (merged), kube#3257 (merged), kube#3260 (merged), kube#3264 (merged), kube#3268 (merged), kube#3271 (merged), kube#3275 (merged), kube#3278 (merged), kube#3283 (merged), kube#3286 (merged), kube#3289 (merged).
- Remaining: Review the 11 hub pages. Verify sources and record acceptance for all 104 pages. Add permission and cost preflight to the provider labs and cleanup to AKS 7.2, then check the others. Cover the 14 pages with no Ukrainian file. Settle Daily packs, then reconcile the ledger and post the exit on #2272.
- A1 **NOT MET** All sections have source-backed review dispositions and bounded execution packets: Partial: all 92 modules had an audit and packet PR (#3007 to #3289) and 1d78a8b74 reworked the Rosetta page. The 11 hub index pages have none, and no Cloud page has a source receipt in page-reviews.json.
- A2 **NOT MET** Labs have permission/cost preflight, owned resources, behavior checks and cleanup: Only 4 of 92 modules have a preflight heading (AWS 1.1, 1.2, 1.3, 1.7). The AKS 7.2 lab (module-7.2-aks-networking.md:717-1115) creates a 3-node cluster and has no cleanup step.
- A3 **NOT MET** Equivalent concepts across providers are distinguished accurately: Partial: 95ed9bd22 and 1a04d2bff corrected Rosetta mappings. No source-verified review covers the other cross-provider pages; Cloud has 0 rows in page-reviews.json.
- A4 **NOT MET** Advanced design outcomes, assessments, hubs and Ukrainian parity verified: 90 of 104 pages have a Ukrainian file; 14 do not (for example AWS 1.13, Azure 3.13-3.17, 8.5-8.10). cloud/index.md was last changed 2026-07-03. No verification record for hubs or advanced design.
- T04-P01..T04-P36 (36) **NOT MET** Full-page batches: 104 listed pages accepted: 0 of 104 pages have a ledger row in docs/content-upgrade/page-reviews.json. All 104 listed paths exist on main. 0 of 36 boxes ticked.
- AC-01 **NOT MET** 92/92 modules accepted, with Daily eligibility and hub requirements: 0 of 92 accepted in page-reviews.json; src/data/daily/registry.ts has no Cloud track pack.
- AC-02 **NOT MET** Independent reconciliation of the ledger against the full scope: No Cloud rows exist to reconcile, and no reconciliation record is in docs/content-upgrade or the issue comments.
- AC-03 **NOT MET** Link results, held-out proof and dispositions on #2272; clean closeout: No Cloud exit is recorded in the latest #2272 comments. The 2026-12-18 comment here says the track is parked.
- Note: Epic: 100 sub-issues, all closed (the per-parent limit). The September packets mainly added prediction prompts and practice cards, so READY in the comments does not mean source acceptance. Labs were read, not run. Running provider labs would need spending approval.

#### [kube#2282](https://github.com/kube-dojo/kube-dojo.github.io/issues/2282) [Content upgrade T05] Upgrade all Platform Foundations with accurate mental models and applied reasoning

- Action: **keep open**. PRs: kube#2382 (merged), kube#2394 (merged), kube#2401 (merged), kube#2404 (merged), kube#2406 (merged), kube#2408 (merged), kube#2417 (merged), kube#2420 (merged), kube#2435 (merged), kube#2436 (merged), kube#2437 (merged), kube#2439 (merged), kube#2440 (merged), kube#2442 (merged), kube#2498 (merged), kube#3427 (merged), kube#3433 (merged), kube#3491 (merged), kube#3492 (merged), kube#3495 (merged), kube#3497 (merged), kube#3501 (merged), kube#3502 (merged), kube#3503 (merged), kube#3509 (merged), kube#3512 (merged), kube#3514 (merged), kube#3516 (merged), kube#3518 (merged), kube#3520 (merged), kube#3524 (merged), kube#3526 (merged), kube#3528 (merged), kube#3530 (merged), kube#3532 (merged), kube#4812 (merged).
- Remaining: Review and accept all 49 pages (39 modules plus hubs). Check the calculations independently. Source or relabel the 3.3 war story. Review the exercises outside Systems Thinking and IAM. Add onward links to the two hubs. Settle Daily packs, then reconcile the ledger and post the exit on #2272.
- A1 **NOT MET** Every foundation page has a factual, pedagogical and workload disposition with evidence: 0 of 49 pages accepted in page-reviews.json; one work row (1.5 load balancing) is awaiting_review. Topic-specific repairs since September touch 7 pages, mainly IAM 4.3 and Systems Thinking 1.3 and 1.4.
- A2 **NOT MET** Quantitative examples show assumptions and units and are independently calculated: No calculation check covering these pages in docs/content-upgrade/reviews or research. module-3.3-instrumentation-principles.md:401 gives a cost "War Story" with exact figures and no source.
- A3 **NOT MET** Exercises require justified decisions from observations and alternatives: Partial: d855542da (Systems 1.3) and the IAM 4.3 exercise changes meet this for those pages. No assessment review is recorded for the other modules.
- A4 **NOT MET** Links into disciplines and toolkits explain prior knowledge and added depth: Partial: foundations/index.md has a prerequisites check and next-step tables. The advanced-networking and engineering-leadership hubs link to no discipline or toolkit.
- T05-P01..T05-P18 (18) **NOT MET** Full-page batches: 49 listed pages accepted: 0 of 49 pages accepted in docs/content-upgrade/page-reviews.json. All 49 listed paths exist on main. 0 of 18 boxes ticked.
- AC-01 **NOT MET** 39/39 modules accepted, with Daily eligibility and hub requirements: 0 of 39 accepted in page-reviews.json; src/data/daily/registry.ts has no Platform pack.
- AC-02 **NOT MET** Independent reconciliation of the ledger against the full scope: No accepted Foundations rows exist to reconcile, and no reconciliation record is in docs/content-upgrade or the issue comments.
- AC-03 **NOT MET** Link results, held-out proof and dispositions on #2272; clean closeout: No Foundations exit is recorded in the latest #2272 comments. The issue body says the track is parked.
- Note: Epic: 4 sub-issues, all closed; other closed packets (#3426, #3428, #3508 to #3531) are not linked as children. The NLB health-check error reported 2026-10-23 is fixed by #3491 and #3492. Last comment lists IAM 5.1 claims as the next step.

#### [kube#2283](https://github.com/kube-dojo/kube-dojo.github.io/issues/2283) [Content upgrade T06] Upgrade all Platform Disciplines and operational decision workflows

- Action: **keep open**. PRs: kube#4806 (merged).
- Remaining: Review and accept all 107 pages (91 modules plus hubs), starting with incident, metric and framework claims; source or relabel the 2.6 war story. Add foundation and toolkit links to the four hubs. State the Ukrainian requirement. Settle Daily packs, then reconcile the ledger and post the exit on #2272.
- A1 **MET** Enumerate all current section paths and create bounded review/revision packets: The body lists 107 paths in 34 batches; a set comparison with platform/disciplines/ on main shows no missing or extra page. docs/content-upgrade/ticket-map.md records the same 107 and 34.
- A2 **NOT MET** Verify incident, metric and framework claims; no fabricated company anecdotes: module-2.6-platform-maturity.md:762 tells an unsourced "War Story" about an unnamed financial technology company, not marked hypothetical. No claim review for this scope is recorded.
- A3 **NOT MET** Each discipline teaches decisions, trade-offs, failure modes and observable practice: All 91 modules have a quiz and an exercise heading, but no review of them against outcomes is recorded: 0 of 107 pages in page-reviews.json.
- A4 **NOT MET** Handoffs to foundations and toolkits, and Ukrainian requirements, are explicit: Partial: disciplines/index.md links both ways. The finops, data-engineering, release-engineering and chaos-engineering hubs link to neither. 15 of 107 pages have a Ukrainian file; no per-page requirement found.
- T06-P01..T06-P34 (34) **NOT MET** Full-page batches: 107 listed pages accepted: 0 of 107 pages have a row in docs/content-upgrade/page-reviews.json. 0 of 34 boxes ticked.
- AC-01 **NOT MET** 91/91 modules accepted, with Daily eligibility and hub requirements: 0 of 91 accepted in page-reviews.json; src/data/daily/registry.ts has no Platform pack.
- AC-02 **NOT MET** Independent reconciliation of the ledger against the full scope: No Disciplines rows exist to reconcile, and no reconciliation record is in docs/content-upgrade or the issue comments.
- AC-03 **NOT MET** Link results, held-out proof and dispositions on #2272; clean closeout: No Disciplines exit is recorded in the latest #2272 comments. The issue body says the track is parked.
- Note: Epic: 0 sub-issues. The workstream has not started; only #4806 (GPU scheduling, one page, for #4791) changed content under a related issue. A1 is judged met on the batch list alone; those batches are plans, not reviews. The plan puts #2282 first.

#### [kube#2284](https://github.com/kube-dojo/kube-dojo.github.io/issues/2284) [Content upgrade T07] Upgrade all Platform Toolkits with versioned runnable examples

- Action: **keep open**. PRs: kube#3455 (merged), kube#4809 (merged).
- Remaining: Resume the track: take all 130 pages in T07-P01..P42 through source, editorial, lab, render and independent review; record each in page-reviews.json; then do AC-01..AC-03 closeout on #2272. Known defects to fix first: unsourced savings figures in module 8.5 and the unsupported vendor table in module 10.3.
- D1 **NOT MET** Every tool module has versioned source and execution evidence or explicit incomplete status: docs/content-upgrade/page-reviews.json: only module-5.4-metallb.md has a row (awaiting_review, a scoped fix that says it is not whole-page acceptance). The other 111 modules have no evidence or status row.
- D2 **NOT MET** Installation examples reproducible with resources, privileges and cleanup: No lab-execution record for any platform/toolkits page in page-reviews.json or docs/content-upgrade/reviews/. 88 of 112 modules mention any cleanup or delete step (grep).
- D3 **NOT MET** Comparisons give context; no unsupported performance/security claims: module-8.5-gitpod-codespaces.md:777,785,789 still states $1.2M, Stripe and $2.1M savings as real; module-10.3 best-fit vendor table (line 152) has 4 sources, none from the ranked vendors except Grafana.
- D4 **NOT MET** Toolkits link to principles and next work; obsolete guidance replaced via review: All 112 modules have a next-module link, but no review of principle links or obsolescence is recorded. Only spot refreshes landed (6e0d8ad00, 3b788abb8, 971654e27, 75fbd4812, 70ddfbaa9).
- AC-01 **NOT MET** 112/112 current accepted originals, Daily eligibility, hubs and other pages: docs/content-upgrade/page-reviews.json "pages" has 55 rows (50 prerequisites, 3 k8s, 1 linux, 1 ai-history); 0 of 112 modules under platform/toolkits/ are accepted. No Daily pack file is for this track.
- AC-02 **NOT MET** Independent reconciliation of the acceptance ledger against the full scope: Nothing to reconcile yet: 0 accepted rows for platform/toolkits/ in docs/content-upgrade/page-reviews.json, and no reconciliation record in docs/content-upgrade/reviews/.
- AC-03 **NOT MET** Canonical results, held-out proof and dispositions linked on #2272; clean closeout: The last #2272 comment (2026-12-18) says the upgrade is paused at 54 of 1,092 English pages; no closeout for this track is recorded there.
- T07-P01..T07-P42 (42) **NOT MET** All 42 full-page batches (130 pages) accepted: 0 of 42 ticked. The 130 listed paths equal the 130 pages on main (git ls-files compare: none missing, none gone); 0 have an acceptance row.
- Note: Epic, 0 sub-issues, parked since 2026-12-18 behind #2283. Only cross-track or single-page fixes merged. The Helm & Kustomize 2.4 split it is told to route (#4105) was closed as not planned on 2026-12-17, so that scope line is stale.

#### [kube#2285](https://github.com/kube-dojo/kube-dojo.github.io/issues/2285) [Content upgrade T08] Upgrade every On-Premises section and infrastructure readiness path

- Action: **keep open**. PRs: kube#3455 (merged), kube#4807 (merged).
- Remaining: Resume the track: take all 67 pages in T08-P01..P22 through source, editorial, lab, render and independent review; record each in page-reviews.json; then do AC-01..AC-03 closeout on #2272. Known defects to fix first: the four pages with unsourced incidents or prices listed under D2.
- D1 **NOT MET** All pages have bounded source/editorial/lab review packets: The issue body assigns all 67 pages to 22 batches, but no source, editorial or lab review packet exists: 0 on-premises rows in page-reviews.json, none in docs/content-upgrade/reviews/.
- D2 **NOT MET** Capacity, storage, availability, recovery claims show assumptions and evidence: Unsourced stories flagged on 2026-10-23 remain: planning/module-1.1:29, provisioning/module-2.1:29 ($84K outage), operations/module-7.8 ("This is not a hypothetical"), module-1.4-tco-budget.md:297.
- D3 **NOT MET** Labs name unavailable hardware; simulation not reported as hardware validation: No lab review or run is recorded for any of the 57 modules. 29 of 57 mention simulation (grep), but nobody has checked the labelling page by page.
- D4 **NOT MET** Prerequisites, troubleshooting, teardown, assessments, translation handoff complete: 35 of 57 modules mention any cleanup or teardown step; 9 Ukrainian pages exist for 67 English pages; no handoff record.
- AC-01 **NOT MET** 57/57 current accepted originals, Daily eligibility, hubs and other pages: docs/content-upgrade/page-reviews.json "pages" has 55 rows (50 prerequisites, 3 k8s, 1 linux, 1 ai-history); 0 of 57 modules under on-premises/ are accepted. No Daily pack file is for this track.
- AC-02 **NOT MET** Independent reconciliation of the acceptance ledger against the full scope: Nothing to reconcile yet: 0 accepted rows for on-premises/ in docs/content-upgrade/page-reviews.json, and no reconciliation record in docs/content-upgrade/reviews/.
- AC-03 **NOT MET** Canonical results, held-out proof and dispositions linked on #2272; clean closeout: The last #2272 comment (2026-12-18) says the upgrade is paused at 54 of 1,092 English pages; no closeout for this track is recorded there.
- T08-P01..T08-P22 (22) **NOT MET** All 22 full-page batches (67 pages) accepted: 0 of 22 ticked. The 67 listed paths equal the 67 pages on main (git ls-files compare); 0 have a row of any kind in page-reviews.json.
- Note: Epic, 0 sub-issues, parked since 2026-12-18. PRs 3929, 3941 and 3950 only mention this issue (they are CKS work). On-prem changes so far are formatting, links, version pins and the 1.38 DRA snapshot (42c230499).

#### [kube#2286](https://github.com/kube-dojo/kube-dojo.github.io/issues/2286) [Content upgrade T09] Upgrade the entire AI literacy and practical-use curriculum

- Action: **keep open**. PRs: kube#2309 (merged).
- Remaining: Resume the track: take all 44 pages in T09-P01..P16 through source, editorial, lab, render and independent review; record each in page-reviews.json; then do AC-01..AC-03 closeout on #2272. Fix first: retired model names (gap review B1) and the level jump and repository-only lab in foundations 1.2.
- D1 **NOT MET** Every page reviewed; capabilities, limits and examples current for stated versions: 0 ai/ rows in page-reviews.json. docs/content-upgrade/gap-review-ai-2026-12-20.md B1: ai-building/module-1.2:71-100,561 still uses gpt-5 mini, which it says shut down 2026-12-11.
- D2 **NOT MET** Beginner exercises do not silently assume coding/infra knowledge or paid access: foundations/module-1.2-what-are-llms.md opens with a platform-engineer incident, uses kubectl at 110 and tells the reader to run .venv/bin/python from the repository root (123-126).
- D3 **NOT MET** Assessments require checking evidence and explaining limits: 36 of 37 modules have a quiz section (grep), but no assessment review is recorded for any ai/ page, so the requirement is not shown to be met.
- D4 **NOT MET** Route overlap, optional depth, next steps and UK fidelity reconciled: Overlap is identified, not resolved: gap review C5 (merge ai-infrastructure 1.4 into local-inference 1.6) is only a proposal. 44 uk/ai files exist, with no fidelity record.
- AC-01 **NOT MET** 37/37 current accepted originals, Daily eligibility, hubs and other pages: docs/content-upgrade/page-reviews.json "pages" has 55 rows (50 prerequisites, 3 k8s, 1 linux, 1 ai-history); 0 of 37 modules under ai/ are accepted. No Daily pack file is for this track.
- AC-02 **NOT MET** Independent reconciliation of the acceptance ledger against the full scope: Nothing to reconcile yet: 0 accepted rows for ai/ in docs/content-upgrade/page-reviews.json, and no reconciliation record in docs/content-upgrade/reviews/.
- AC-03 **NOT MET** Canonical results, held-out proof and dispositions linked on #2272; clean closeout: The last #2272 comment (2026-12-18) says the upgrade is paused at 54 of 1,092 English pages; no closeout for this track is recorded there.
- T09-P01..T09-P16 (16) **NOT MET** All 16 full-page batches (44 pages) accepted: 0 of 16 ticked. The 44 listed paths equal the 44 pages on main (git ls-files compare); 0 have an acceptance row.
- Note: Epic, 1 closed sub-issue (#2307, delivered by a87be9cfd), parked since 2026-12-18. The 2026-12-20 gap review (3844aa660, #4775) is research only and changed no page. Next-lesson link defects reported in September were fixed (c28f00c18).

#### [kube#2287](https://github.com/kube-dojo/kube-dojo.github.io/issues/2287) [Content upgrade T10] Upgrade all AI/ML Engineering phases from prerequisites to production

- Action: **keep open**. PRs: kube#2513 (merged).
- Remaining: Resume the track: take all 142 pages in T10-P01..P48 through source, editorial, lab, render and independent review; record each in page-reviews.json; then do AC-01..AC-03 closeout on #2272. Fix first the failing labs and retired models in gap review B2-B9, and add the phase prerequisite and outcome map.
- D1 **NOT MET** Map phase prerequisites/outcomes; identify coverage gaps with exact evidence: Half done: gap-review-ai-2026-12-20.md (3844aa660) lists 13 gaps and 24 obsolete items with evidence. No per-phase prerequisite and outcome map was found, and it says it was not a line-by-line review.
- D2 **NOT MET** Verify equations, splits, metrics, uncertainty, baselines, experiment results: 0 ai-ml-engineering rows in page-reviews.json. The old review notes on the MLA KV formula and GroupNorm attribution (2026-09-05 comment) have no recorded disposition.
- D3 **NOT MET** Run code in documented environments; record dataset licences and compute needs: No execution record. Labs the gap review says fail are still there: mlops 1.8:1718 airflow 2.8.0, mlops 1.5:967 KServe v0.12.0, advanced-genai 1.10:682,863 trl/max_seq_length.
- D4 **NOT MET** Repair overlap with AI/Platform, align assessments, hand sections to translation: Merges C1-C6 in the gap review are proposals only; every source page still exists on main. 6 Ukrainian pages exist for 142 English pages.
- AC-01 **NOT MET** 124/124 current accepted originals, Daily eligibility, hubs and other pages: docs/content-upgrade/page-reviews.json "pages" has 55 rows (50 prerequisites, 3 k8s, 1 linux, 1 ai-history); 0 of 124 modules under ai-ml-engineering/ are accepted. No Daily pack file is for this track.
- AC-02 **NOT MET** Independent reconciliation of the acceptance ledger against the full scope: Nothing to reconcile yet: 0 accepted rows for ai-ml-engineering/ in docs/content-upgrade/page-reviews.json, and no reconciliation record in docs/content-upgrade/reviews/.
- AC-03 **NOT MET** Canonical results, held-out proof and dispositions linked on #2272; clean closeout: The last #2272 comment (2026-12-18) says the upgrade is paused at 54 of 1,092 English pages; no closeout for this track is recorded there.
- T10-P01..T10-P48 (48) **NOT MET** All 48 full-page batches (142 pages) accepted: 0 of 48 ticked. The 142 listed paths equal the 142 pages on main (git ls-files compare); 0 have an acceptance row.
- Note: Epic, 2 closed sub-issues (#2512, #2525), parked since 2026-12-18. PR 2513 covered three prerequisite pages only. The gap review of 2026-12-20 found learner-facing labs that fail as written, which may deserve cards before the parked upgrade resumes.

#### [kube#2288](https://github.com/kube-dojo/kube-dojo.github.io/issues/2288) [Content upgrade B01] Reconcile all 73 history chapter contracts, review states and roadmap

- Action: **keep open**. PRs: kube#3431 (merged), kube#3463 (merged), kube#3469 (merged), kube#3493 (merged), kube#3523 (merged), kube#3720 (merged), kube#3724 (merged).
- Remaining: 1) Write the legacy-authorship provenance and review plan. 2) Finish red triage for Ch 50-52 (#4101). 3) Add evidence_status and accepted_unverified reasons to /api/briefing/book and point epic_issue at #2290. 4) Get Ch 3, 4 and 73 accepted (#4102 for 73). 5) Sync the Ch 10 status file. 6) Reconcile the 40 accepted labels.
- L1 **NOT MET** Record family provenance and an eligible review plan for legacy/mixed material: TEAM_WORKFLOW.md:20 only says such material stays blocked under #2288 until a plan exists. No plan or per-chapter provenance record found in docs/.
- L2 **NOT MET** Reconcile historical accepted labels against their earlier definitions/evidence: 40 chapters still say status: accepted; Chapters 16-31 and 38 of them have no claim counts. No reconciliation record on main.
- D1 **NOT MET** Every chapter has a clear contract/status/review relationship; gaps explicit: 73 status files exist, but 19 have no review_state and 37 no claim counts. Chapter 10 status.yaml says source_round_pending though page-reviews.json accepted it on 2026-12-07 (8f1de8abd).
- D2 **NOT MET** Ch73 gets scope, anchors, timeline/people, open questions, readiness review: The eight contract files exist (e4695af4e), but status.yaml says researching, unreviewed_contract_draft, with null source_fidelity and gap_capacity verdicts.
- D3 **MET** Roadmap/README/reader-aid docs describe the actual 73-chapter book: 7e3769f7d; comprehensive-roadmap-72-chapters.md:1,5,121, README.md:31 and READER_AIDS.md:5 all describe 73 chapters and mark Chapter 73 as an unaccepted draft.
- D4 **MET** No prose or accepted status changed merely to make counters agree: git log -p of status.yaml since 2026-09-04: only Ch10 (to prose_review, b7c12d1ac) and the new Ch73 (researching, a287b316f) changed status; the accepted count is still 40.
- AC-01 **NOT MET** 73 chapters with current dispositions; red triage done; pilots 3, 4, 73 accepted: Chapters 50, 51, 52 still show red_claims 5 each and #4101 is open; 3 and 4 are capacity_plan_anchored, 73 researching. No accepted_unverified or evidence_status in scripts/; epic_issue is still 394.
- AC-02 **NOT MET** Independent reconciliation of the acceptance ledger against the full scope: No reconciliation record; page-reviews.json has one accepted book row (Chapter 10) of 74 pages.
- AC-03 **NOT MET** Canonical results, held-out proof and dispositions linked on #2272; clean closeout: The last #2272 comments (2026-12-17 and 12-18) record new Chapter 1 and 2 corrections and a pause; no book inventory closeout.
- Note: Epic, no sub-issues; focused work is in #4101 and #4102 (both open). Inventory wording and the draft Ch 73 contract are delivered. The parked chapter statuses are 40 accepted, 20 capacity_plan_anchored, 11 prose_ready, 1 prose_review, 1 researching.

#### [kube#2289](https://github.com/kube-dojo/kube-dojo.github.io/issues/2289) [Content upgrade B02] Fact-check every history chapter and expose reader-visible source provenance

- Action: **keep open**. PRs: kube#2334 (merged), kube#2335 (merged), kube#2341 (merged), kube#2347 (merged), kube#2349 (merged), kube#2355 (merged), kube#2359 (merged), kube#2362 (merged), kube#2365 (merged), kube#2366 (merged), kube#2377 (merged), kube#2378 (merged), kube#2388 (merged), kube#2391 (merged), kube#2396 (merged), kube#2400 (merged), kube#2402 (merged), kube#2407 (merged), kube#2415 (merged), kube#2421 (merged), kube#2429 (merged), kube#2431 (merged), kube#2433 (merged), kube#2434 (merged), kube#2446 (merged), kube#2447 (merged), kube#2448 (merged), kube#2449 (merged), kube#2520 (merged), kube#3441 (merged), kube#3469 (merged), kube#3493 (merged), kube#3523 (merged), kube#4348 (merged), kube#4370 (merged), kube#4389 (merged), kube#4392 (merged).
- Remaining: Take the remaining 32 cohort chapters (1-9, 11-15, 32-37, 39-49, 73) through the Chapter 10 process: claim records with locators, reader-visible sources, outside-family source review, ledger row. Resolve #4101. Give the 55 chapters without a sources section public references. Then do AC-02 and AC-03.
- D1 **NOT MET** Every material claim has a locator and support record tied to the prose revision: Only Chapter 10 has one: 53/53 claims supported at the current page digest (page-reviews.json, 8f1de8abd). The other 72 chapters have no digest-bound claim record.
- D2 **NOT MET** Primary sources plus corroboration; measured vs announced claims distinguished: Done for bounded passages in Chapters 1-6, 10 and 73 only. Ch 25:70-71 still labels Cybenko Theorems 1 and 2 the wrong way round, as recorded on #2290 on 2026-12-17.
- D3 **NOT MET** All chapters expose useful reader-facing references; quote limits respected: 18 of 73 chapters have a Sources or References heading (grep in src/content/docs/ai-history); 57 of 73 contain no http link at all.
- D4 **NOT MET** Unresolved conflicts stay qualified; source-fidelity cross-family review recorded: #4101 is open for unsupported published claims in Chapters 50-52. Among the 73 chapters, only Chapter 10 has a current source review record.
- AC-01 **NOT MET** 33/33 evidence-accepted on the frozen cohort (Ch 1-15, 32-37, 39-49, 73): 1 of 33: Chapter 10 has an accepted row whose digest matches the page on main (sha256:eff1c38d). Chapter 1 is awaiting_review; the other 31 have no ledger row.
- AC-02 **NOT MET** Independent reconciliation of the acceptance ledger against the full scope: No reconciliation record in docs/content-upgrade/reviews/; one accepted chapter row exists.
- AC-03 **NOT MET** Canonical results, held-out proof and dispositions linked on #2272; clean closeout: #2272 was paused on 2026-12-18 with no closeout for the book source work.
- Note: Epic, 6 sub-issues, all closed. About 35 merged PRs fix bounded claims in Ch 1-6, 10 and 73; Chapter 10 is the only full acceptance and is a working template. The body still lists #2339 and #2340 as unfinished although both are closed.

#### [kube#2290](https://github.com/kube-dojo/kube-dojo.github.io/issues/2290) [Content upgrade B03] Revise the complete history book for coherent, accurate and readable narrative

- Action: **keep open**. PRs: kube#2341 (merged), kube#2347 (merged), kube#2350 (merged), kube#2364 (merged), kube#2367 (merged), kube#2369 (merged), kube#2370 (merged), kube#2383 (merged), kube#2402 (merged), kube#2421 (merged), kube#2447 (merged), kube#2449 (merged), kube#3441 (merged), kube#3469 (merged), kube#3475 (merged), kube#3493 (merged), kube#3706 (merged), kube#3714 (merged), kube#4348 (merged), kube#4349 (merged), kube#4351 (merged), kube#4360 (merged), kube#4370 (merged).
- Remaining: Take the hub and 72 remaining chapters through source and prose review. Start with the source errors listed on 2026-12-17 (various in Ch 1, 6-9 and 11-45); no chapter file has changed since. Then: add Ch 73 to the sidebar, assess the 36 chapters without headings, decide Ch 12 pilot adoption, record human sign-off, do AC-01..03.
- P1 **NOT MET** Adoption: preserve each pilot's anchors, hedges and author-derived boundary: The pilots sit only in docs/research/ai-history/pilots/ (fa7d3f8bb, 53a6b73c4). ch-12-logic-theorist-gps.md last changed in the timeline conversion cba91429a; nothing was adopted.
- P2 **NOT MET** Adoption: verified home and budget for later references to replaced content: pilots/ch12-representation/budget-and-open-questions.md:22 says "Conditional proposal, adoption blocked (R1-F1)"; line 31 keeps the search-coverage hold.
- P3 **NOT MET** Consider the deferred pilot review nits during adoption: Adoption has not started: no commit to Chapter 12 prose since 2026-04-30 other than cba91429a.
- P4 **NOT MET** Reconcile chapter source coverage, counting contract and 4500-word cap: budget-and-open-questions.md:36 lists the full-chapter count and exclusion contract as "Open for adoption".
- P5 **NOT MET** Review the full resulting chapter at its exact revision: There is no resulting chapter; Chapter 12 has no row in page-reviews.json.
- P6 **NOT MET** Record actual user spot-reading separately: TEAM_WORKFLOW.md section 8 defines the record, but no spot-reading record was found in docs/research/ai-history or docs/content-upgrade.
- D1 **NOT MET** Every chapter has an editorial disposition; 36 unsectioned pages evaluated: Only Chapter 10 has a current disposition (retain). 36 of 73 chapters still have no H2 heading (grep), the same count as at baseline, with no evaluation recorded.
- D2 **NOT MET** Repetition and scaffolding language revised without changing supported meaning: Done only in bounded edits (Chapters 1-6, 10, 73). No revision record for the other chapters.
- D3 **NOT MET** Math/concept explanations correct and explicit about limits; activities labelled: Known errors remain: Ch 1:131 calls the factor (1-x) "the part of y outside x"; Ch 25:70-71 reverses the Cybenko theorems. Labelled exercises did land for Ch 2 and 3 (fe4bd85a9, 59c2fdf6c).
- D4 **NOT MET** Routes and part transitions work; prose and source-fidelity reviews both pass: The astro.config.mjs sidebar ends at Chapter 72; Chapter 73 has no entry. Both reviews are recorded at the current digest for Chapter 10 only.
- B03-P01..B03-P10 (10) **NOT MET** Book hub and Chapters 1-9 full-page batches accepted: page-reviews.json: hub and Chapter 1 are awaiting_review with 0 of 2 reviews spent; Chapters 2-9 have no row. Ch 1:108 still says "ten years later" and hub line 12 the "about an hour" promise.
- B03-P11 **MET** Chapter 10 full-page batch accepted: page-reviews.json row, 8f1de8abd: retain; source 53/53, editorial, structure and deployed smoke pass, lab not applicable. Digest eff1c38d matches the page on main.
- B03-P12..B03-P74 (63) **NOT MET** Chapters 11-73 full-page batches accepted: 0 of these 63 chapters have a row in page-reviews.json (counted by path); 0 boxes ticked. All 74 listed paths exist on main.
- AC-01 **NOT MET** 73 chapters evidence-accepted, 40 reconciled, human disposition, edition receipts: 1 of 73 chapters accepted in page-reviews.json. The 40 old accepted labels are unreconciled and there is no edition or human sign-off record.
- AC-02 **NOT MET** Independent reconciliation of the acceptance ledger against the full scope: No reconciliation record; one accepted book row exists.
- AC-03 **NOT MET** Canonical results, held-out proof and dispositions linked on #2272; clean closeout: #2272 was paused on 2026-12-18; no book edition closeout.
- Note: Epic, 2 closed sub-issues. Tick B03-P11. The body is stale: it calls pilot PRs 3706 and 3714 drafts to keep unmerged, but both merged 2026-10-31 as unpublished research files. I checked several, not all, of the 2026-12-17 corrections in the text; git shows no later chapter commit.

#### [kube#2291](https://github.com/kube-dojo/kube-dojo.github.io/issues/2291) [Content upgrade L01] Rebaseline Ukrainian fidelity, freshness and route coverage under the existing translation epic

- Action: **keep open**. PRs: kube#2342 (merged), kube#2353 (merged), kube#2503 (merged), kube#2505 (merged), kube#2507 (merged), kube#2509 (merged), kube#2511 (merged), kube#4765 (merged).
- Remaining: Publish the path-level UK inventory; re-sync stale mirrors (Kubernetes Basics 1.1 and 1.3-1.8, Zero to Terminal 0.9-0.11, Cloud Native 101 1.1-1.5, the 1.38 rows); remove 11 withdrawn-pack notices; translate or confirm fallbacks for 535 missing pages.
- D1 **NOT MET** Publish path-level missing/stale/diverged inventory with source revisions and owners: No such file under docs/content-upgrade; inventory-2026-12-20.csv excludes uk/. Only tools exist (scripts/uk_sync.py status, scripts/detect_uk_divergence.py) plus a September count comment.
- D2 **NOT MET** Repair semantic drift; verify intentional English fallbacks: 7 of 8 UK Kubernetes Basics pages last changed 2026-11-30, before their December English rewrites; UK 0.11 line 135 still has the old -p 8080:80 command; 11 UK pages still offer withdrawn Daily packs.
- D3 **NOT MET** Every new/revised translation preserves facts and is language-reviewed: Reviewed ones pass (#2503; #4765 has an APPROVED Ukrainian-profile review on its head), but the listed carry-forward pages and Kubernetes 1.38 differences are not yet translated or reviewed.
- D4 **MET** Coverage has one owner, with #2086 review and #2110 terminology; no duplicate lane: #1911, #2086 and #2110 are closed; the body names #2291 as the single current owner. #2086/#2110 were closed as not planned on 2026-12-17, with review routing moved elsewhere.
- Note: No AC ids in body, so D1-D4 follow its checklist. Snapshot: 1097 English pages, 562 UK, 535 without a counterpart (platform 241, ai-ml-engineering 136, ai-history 63, on-premises 58). 8 sub-issues, all closed. Parked by schedule until English is ready.

#### [kube#2300](https://github.com/kube-dojo/kube-dojo.github.io/issues/2300) [Content upgrade X05] Upgrade all shared reference pages and landing-page editorial content

- Action: **keep open**. PRs: kube#2389 (merged), kube#2390 (merged), kube#2392 (merged), kube#2393 (merged), kube#2395 (merged), kube#2397 (merged), kube#2398 (merged), kube#2399 (merged), kube#2416 (merged), kube#2483 (merged), kube#2537 (merged), kube#4771 (merged).
- Remaining: Do the source and editorial review of 404.mdx, changelog.md, glossary.md, progress.mdx and status.mdx (plus UK counterparts) and record each disposition in page-reviews.json.
- D1 **NOT MET** Every shared page and landing text has a revision-bound factual/editorial disposition: docs/content-upgrade/page-reviews.json has 55 page records; none is 404, changelog, glossary, progress or status.
- D2 **NOT MET** Definitions and learner promises are source-supported and match features: Only the SLO/SLA entries were corrected (#2537, glossary.md:72-73). Issue comments state the remaining glossary terms and changelog claims were not accepted.
- D3 **MET** EN/UK fallback, error, status and progress wording is accurate: 404.mdx EN/UK link to real routes (#2416); PublicStatusPage.astro states English-only scope (#2483, live check recorded); progress.mdx says marks are not mastery; homepage counts are computed (b282968c4).
- D4 **NOT MET** Independent review and render/build/link checks pass; no concurrent edits: Done for delivered slices (#4771 has code and Ukrainian APPROVED on its final head), but no whole-page review exists for the five shared pages.
- X05-P01 **NOT MET** 404, changelog, glossary full-page batch: No review-ledger record for any of the three pages.
- X05-P02 **NOT MET** progress, status full-page batch: No review-ledger record for either page.
- Note: No AC ids in body, so D1-D4 follow its checklist. 4 sub-issues, all closed. The homepage slice is complete; the remaining work is only the five shared pages.

#### [kube#3967](https://github.com/kube-dojo/kube-dojo.github.io/issues/3967) Site health: one link extractor for dead-link and userinfo checks, no URL text in diagnostics

- Action: **keep open**. PRs: kube#3964 (merged), kube#4797 (merged), kube#4774 (closed).
- Remaining: Extend extract_links to reference definitions, autolinks, bare URLs, hrefs with the other quote kind and balanced parentheses; stop check 3 and the newer check 20 printing the raw href; add fixtures; review and land.
- AC-01 **NOT MET** extract_links reads all five forms; checks 3 and 15 use it; check 3 prints redacted host only: Both checks share extract_links, but its regexes (check_site_health.py:386-389) read only inline links and simple hrefs, with no reference, autolink or bare-URL form; find_broken_links still prints the raw href.
- AC-02 **NOT MET** Exact-head cross-family APPROVE, green CI Gate, landed, closeout OK: No PR delivers this change. #4774 was closed unmerged, and #4797 added a different check (built HTML links).
- Note: Dependency #3964 is merged. New check 20 (ddb937b27) resolves links in built HTML, so it covers much of the dead-link half, but it also prints the raw href (line 665) and does not check userinfo.

#### [kube#4080](https://github.com/kube-dojo/kube-dojo.github.io/issues/4080) Daily Dojo: a pack for every renewed module (census, backfill, renewals ship packs)

- Action: **keep open**. PRs: kube#4088 (merged), kube#4094 (merged), kube#4122 (merged), kube#4308 (merged), kube#4755 (merged).
- Remaining: Commit a census with recorded exclusions; decide AC-03 under the current rule that a pack ships only after lesson acceptance (pack-spec G1); land #4108 and #4110; repair the 11 Ukrainian notices; link results on #2272.
- AC-01 **NOT MET** Census committed; every renewed or accepted module has a pack or a recorded reason: No census or exclusion list is committed. All 46 accepted lessons do have a pack (page-reviews.json joined to registered packs), but 38 withdrawn packs in withdrawn.ts have no per-module plan.
- AC-02 **NOT MET** Exact-head APPROVE and green CI for each batch; landed; closeout OK: #4088, #4094 and #4755 each have APPROVED on their merged head with green checks, but further batches and the closeout remain.
- AC-03 **NOT MET** Nine of nine backfilled packs valid; no uncovered accepted path; co-shipment enforced: All nine backfilled packs (CKA 3.4, 5.7; CKAD 2.5, 4.7, 5.2; CKS 1.3, 2.4, 4.5, 5.4) are in withdrawn.ts since 76254db61. No code enforces co-shipment.
- AC-04 **NOT MET** independent exact-head APPROVE + green CI for each delivery PR, landed, clean closeout: Holds for the PRs landed so far; the coverage and enforcement work (#4108, #4110) has no PR.
- AC-05 **NOT MET** Canonical results and dispositions linked on #2272; clean closeout: No comment on #2272 gives final pack-coverage results for this issue.
- Note: The nine-pack target is outdated: the green-only publication rule (76254db61) deliberately withdrew those packs, and #4109 was closed as obsolete for that reason. The current state is healthy: 46 packs for 46 accepted lessons; the other 9 accepted pages are 8 hubs and a history chapter.

#### [kube#4101](https://github.com/kube-dojo/kube-dojo.github.io/issues/4101) [AI History] Reconcile unsupported published claims in Chapters 50–52

- Action: **keep open**. PRs: none found.
- Remaining: Fix the three confirmed errors in Chapters 50, 51 and 52, settle all 15 red items with source and prose review, expose an unverified status in the book projection, and link results on #2288.
- AC-01 **NOT MET** All 15 red items corrected or removed with history; projection shows unverified status: Named defects remain: ch-50 lines 86/89 add positional encoding before embedding, ch-51:184 treats Papers with Code as current, ch-52:49 'character-level shortness'. Contracts still say status accepted, red_claims 5.
- AC-02 **NOT MET** independent exact-head APPROVE + green CI for each delivery PR, landed, clean closeout: No delivery PR exists: no main commit names this issue and the dossier links none.
- AC-03 **NOT MET** Canonical results and dispositions linked on #2288; clean closeout: No comment on #2288 mentions this issue.
- Note: The latest edit to the three chapters is a diagram conversion (cba91429a, 2026-12-07), before the 2026-12-17 findings. No evidence_status or accepted_unverified field exists in scripts/. These are small, confirmed learner-facing errors, so a good early pick.

#### [kube#4102](https://github.com/kube-dojo/kube-dojo.github.io/issues/4102) [AI History] Chapter 73 current contract and coda acceptance

- Action: **keep open**. PRs: none found.
- Remaining: Review the Chapter 73 contract and published prose independently, settle its 8 yellow and 2 red claims, decide the reader aids, run the held-out pilot, then record acceptance and link it on #2288.
- AC-01 **NOT MET** Chapter 73 accepted with source and prose review, approved aids and held-out proof: ch-73 status.yaml: unreviewed_contract_draft, 0 green, 8 yellow, 2 red claims, all review verdicts null, reader_aids none. The chapter has no record in page-reviews.json.
- AC-02 **NOT MET** independent exact-head APPROVE + green CI for each delivery PR, landed, clean closeout: No delivery PR exists: no main commit names this issue and the dossier links none.
- AC-03 **NOT MET** Canonical results and dispositions linked on #2288; clean closeout: No comment on #2288 mentions this issue.
- Note: Chapter 73 text was last corrected on 2026-10-24 (63a0363a6, 4cb7a6c88), before this issue was opened. Depends on #4101.

#### [kube#4104](https://github.com/kube-dojo/kube-dojo.github.io/issues/4104) [Lesson split] Pilot CKA 3.1 Services and prove shared compatibility

- Action: **keep open**. PRs: kube#4118 (merged), kube#4125 (merged), kube#4132 (merged), kube#4133 (merged).
- Remaining: Refresh the frozen cut table for the current page, do PR 2C (source and lab checks) and PR 2D (12 split pages), obtain the whole-candidate review and acceptance, and link results on #2280.
- AC-01 **NOT MET** All required CKA 3.1 lessons and the original-module rollup accepted: src/data/split-modules.json has an empty modules list; no lesson pages exist under part3-services-networking; CKA 3.1 has no page record in page-reviews.json, only a work entry in state preparing.
- AC-02 **NOT MET** independent exact-head APPROVE + green CI for each delivery PR, landed, clean closeout: The four landed PRs (plan, progress plumbing, coverage plumbing, rubric) are merged; planned PR 2C (source checks) and PR 2D (12 lesson pages) do not exist.
- AC-03 **NOT MET** Canonical results and dispositions linked on #2280; clean closeout: No comment on #2280 mentions this issue.
- Note: Plan and shared plumbing are on main; no learner-visible split is. The frozen plan is stale: it reserves digest 7dd4bceb at 1543 lines, while main is 26e3aca5 at 1541 lines after #4755 and #4760. The plan records 0 of 3 review rounds used.

#### [kube#4106](https://github.com/kube-dojo/kube-dojo.github.io/issues/4106) [Lesson split] Pilot Zero to Terminal 0.4 Files and Directories at renewal

- Action: **keep open**. PRs: kube#4118 (merged).
- Remaining: Wait for the CKA 3.1 pilot (#4104); then either redo the cut table for the current page and split it, or close as not planned because the unsplit page is already accepted.
- AC-01 **NOT MET** All required Zero to Terminal 0.4 lessons and the original rollup accepted: No split pages exist and split-modules.json is empty. Module 0.4 is accepted as one unsplit page (page-reviews.json, source, editorial, lab and smoke all pass).
- AC-02 **NOT MET** independent exact-head APPROVE + green CI for each delivery PR, landed, clean closeout: Only the shared pilot rubric (#4118) landed; no split PR for module 0.4 exists.
- AC-03 **NOT MET** Canonical results and dispositions linked on #2278; clean closeout: No comment on #2278 mentions this issue.
- Note: The planned cuts are obsolete: they map an 852-line page, and the accepted page is now 586 lines. Splitting it would discard a current acceptance. The dispatching lead can decide whether the pilot is still wanted.

#### [kube#4108](https://github.com/kube-dojo/kube-dojo.github.io/issues/4108) [Daily Dojo] Report revision-bound pack coverage in the content API

- Action: **keep open**. PRs: none found.
- Remaining: Generate daily/coverage.json from the pack registry with a build revision, join it in the Python coverage report with typed refusals and reviewed exclusions, add negative tests, review and land.
- AC-01 **NOT MET** Coverage reports packs (32/813, 18 exclusions fixture), refuses bad input, one revision: No daily/coverage.json route or generator in src/; scripts/quality/content_coverage.py and content_inventory.py contain no Daily Dojo pack field.
- AC-02 **NOT MET** independent exact-head APPROVE + green CI for each delivery PR, landed, clean closeout: No delivery PR exists: no main commit names this issue and the dossier links none.
- AC-03 **NOT MET** Canonical results and dispositions linked on #4080; clean closeout: #4080 has no comment or evidence from this work.
- Note: tests/daily-state.test.ts already checks one direction (a registered pack needs an accepted lesson) and packs.ts refuses duplicate ids and parents. Neither reports coverage.

#### [kube#4110](https://github.com/kube-dojo/kube-dojo.github.io/issues/4110) [Daily Dojo #4080] Record the pack requirement in renewal and acceptance briefs

- Action: **keep open**. PRs: none found.
- Remaining: Add the pack-or-reviewed-exclusion rule to the acceptance check and brief, with tests for a missing pack, a valid pack and a reading-only exclusion.
- AC-01 **NOT MET** Missing eligible pack blocks acceptance; valid pack or reviewed exclusion proceeds: No pack check in scripts/quality/acceptance_guard.py or content_coverage.py, and no pack rule in docs/content-upgrade guides. tests/daily-state.test.ts:944 checks only the reverse (pack needs acceptance).
- AC-02 **NOT MET** independent exact-head APPROVE + green CI for each delivery PR, landed, clean closeout: No delivery PR exists: no main commit names this issue and the dossier links none.
- AC-03 **NOT MET** Canonical results and dispositions linked on #4080; clean closeout: #4080 has no comment or evidence from this work.
- Note: In practice all 46 accepted lessons have packs, so the habit holds without enforcement. Conflict to settle: pack-spec G1 allows a pack only after lesson acceptance, while this issue wants the pack before acceptance; same-change landing would satisfy both.

#### [kube#4162](https://github.com/kube-dojo/kube-dojo.github.io/issues/4162) Mixed verifier families in one source round with validated per-batch provenance

- Action: **keep open**. PRs: none found.
- Remaining: Add the explicit mixed-family round format to merge-batches, receipt, check and ledger acceptance, with the listed refusal fixtures, then review and land.
- AC-01 **NOT MET** Every binding approval condition implemented and named with its test in the PR: build_source_receipt.py:1624-1625 still refuses a round whose batch verifier identities differ; no mixed-round format in scripts/, tests/ or source-receipt-procedure.md.
- AC-02 **NOT MET** Exact-head APPROVE and green CI Gate; landed; closeout OK: No delivery PR exists: no main commit names this issue and the dossier links none.
- Note: Its dependency #4161 is done (c1439dd3a, 2026-12-17), so nothing blocks it now. That change already stores verifier, task and nonce per batch, which is part of the needed provenance.

#### [kube#4417](https://github.com/kube-dojo/kube-dojo.github.io/issues/4417) Daily Dojo learning redesign: closed-book daily mix with more practice per minute

- Action: **keep open**. PRs: kube#4437 (merged), kube#4441 (merged), kube#4459 (merged), kube#4480 (merged), kube#4449 (closed).
- Remaining: Finish DD-5 variants (#4427), DD-6 daily mix (#4428), DD-7 longer intervals (#4429), DD-8 progress panel (#4430) and DD-9 ordering items (#4431), then prove the practice rate on every pack.
- AC-01 **MET** Approved phase 1 design with learning model, spec changes, migration and ordered cards: Recorded evidence: cards #4427-#4429 cite design v4 with designated approval on 2026-12-08 and its ordered cards DD-1 to DD-10; docs/daily-dojo/pack-spec.md carries the new rules.
- AC-02 **NOT MET** Closed-book shuffled reviews, daily mix, practice rate on all packs, old progress loads: Closed-book review and shuffling shipped (ad3d18f00, 789d37815). No daily mix page exists in src/pages/daily, and 32 of 46 packs still sit in PACKS_AWAITING_VARIANTS (packs.ts).
- AC-03 **NOT MET** Exact-head APPROVE and green CI for each PR; landed; closeout OK: #4437, #4441, #4459 and #4480 each have APPROVED on the merged head with green checks; PRs for the remaining cards do not exist.
- Note: Children: DD-2, DD-3, DD-4 closed as done; DD-10 closed as not planned; DD-5 to DD-9 open. DD-1 landed as #4437. The design text itself is not in the repo, so committing it would help. The page-design gate #4076 is closed; its triage note says it no longer blocks.

#### [kube#4427](https://github.com/kube-dojo/kube-dojo.github.io/issues/4427) Daily Dojo DD-5: Content: variants in batch PRs (about 158-164 at 87e071461; recomputed by DD-2's script)

- Action: **keep open**. PRs: none found.
- Remaining: Write and review variants for the 32 listed packs in batches, removing each pack from PACKS_AWAITING_VARIANTS.
- AC-01 **NOT MET** Reviewed variants on every item; rate holds on every pack; allowlist emptied in five batches: src/data/daily/packs.ts still lists 32 packs in PACKS_AWAITING_VARIANTS; those 32 pack files contain no variantOf. The other 14 packs shipped with variants.
- AC-02 **NOT MET** Exact-head APPROVE and green CI Gate; landed; closeout OK: No DD-5 batch PR exists; no main commit names this issue.
- Note: All packs added after DD-4 already carry variants, so the backlog no longer grows. Affected: CKA 2.1, 2.2, 2.6; Cloud Native 101 1.1-1.5; Kubernetes Basics 1.1-1.8; Zero to Terminal 0.1-0.11; three philosophy packs; two Git packs.

#### [kube#4428](https://github.com/kube-dojo/kube-dojo.github.io/issues/4428) Daily Dojo DD-6: Daily Mix

- Action: **keep open**. PRs: none found.
- Remaining: Record the two product decisions (item-file delivery, streak rule for re-asked items), then build the practice page, item endpoint, hub button and e2e proofs.
- AC-01 **NOT MET** Daily Mix session page with budget rules, closed fetch, privacy copy and e2e proof: src/pages/daily has only index.astro and [pack].astro; neither practice.astro nor items/[pack].json.ts exists, and no source refers to them.
- AC-02 **NOT MET** Exact-head APPROVE and green CI Gate; landed; closeout OK: No delivery PR exists: no main commit names this issue and the dossier links none.
- Note: The two pending decisions are assigned to the CTO agent, not the owner; same-origin item files are the simplest choice. The page-design gate #4076 is closed (2026-12-17). The payload targets were written for 27 packs; there are now 46.

#### [kube#4429](https://github.com/kube-dojo/kube-dojo.github.io/issues/4429) Daily Dojo DD-7: Compatibility rule, then ladder 60/120

- Action: **keep open**. PRs: none found.
- Remaining: Get the compatibility rule for pre-DD-1 saved progress approved, then ship maxRung 6 with that rule and its tests in one PR; if no rule is approved, close as not planned.
- AC-01 **NOT MET** Approved compatibility rule for old saved progress, then maxRung 4 to 6 in one PR: src/scripts/daily-state.ts:51 still has maxRung 4 (30 days). ladderDays already lists 60 and 120, but they are unreachable. No approved compatibility rule is recorded on the issue.
- AC-02 **NOT MET** Exact-head APPROVE and green CI Gate; landed; closeout OK: No delivery PR exists: no main commit names this issue and the dossier links none.
- Note: Prerequisites DD-1 (#4437) and DD-3 (#4459) are live. The rule approval is assigned to the CTO agent, so this is not an owner question.

#### [kube#4430](https://github.com/kube-dojo/kube-dojo.github.io/issues/4430) Daily Dojo DD-8: "Your progress" panel and download (section 6.2)

- Action: **keep open**. PRs: none found.
- Remaining: Build the local-only "Your progress" panel and data download on the Daily hub, prove S-3 and S-4 (stats-key corruption and reset), then review and land.
- AC-01 **NOT MET** Progress panel and data download per design section 6.2; S-3 and S-4 hold: src/components/daily/DailyHub.astro:297 has only a "Saved progress" note and reset button; no download code in src/scripts/daily-hub.ts. The only export is on /progress/ (src/scripts/progress-actions.ts:40).
- AC-02 **NOT MET** Exact-head cross-family APPROVE, green CI, landed, closeout OK: No PR exists; last commit to daily-hub.ts/DailyHub.astro is 3fb31b374 (2026-12-08, #4477), an accessibility fix.
- Note: Marked parked in the issue body. The gate #4076 is closed. The existing /progress/ export reads only the reading-progress key, so check for overlap first.

#### [kube#4431](https://github.com/kube-dojo/kube-dojo.github.io/issues/4431) Daily Dojo DD-9: Ordering items

- Action: **keep open**. PRs: none found.
- Remaining: Add the ordering item kind (type, validator, renderer, tests, pack-spec O1-O3) in one PR, land it, then add content where O1 holds.
- AC-01 **NOT MET** Ordering renderer, validator and O1-O3 in one PR, then content where O1 holds: src/data/daily/types.ts: DAILY_ITEM_KINDS = ["choice"] and "of which only choice exists today"; docs/daily-dojo/pack-spec.md has no O1-O3 rules.
- AC-02 **NOT MET** Exact-head cross-family APPROVE, green CI, landed, closeout OK: No PR exists and no commit on main adds an ordering item kind.
- Note: Marked parked in the issue body. The union type and fail-closed kind check are ready for a new kind.

#### [kube#4524](https://github.com/kube-dojo/kube-dojo.github.io/issues/4524) Credits line on accepted pages and Daily packs, and site design v1

- Action: **keep open**. PRs: kube#4798 (merged).
- Remaining: Add credits/surfaces.v1.json and the backfill rows, the CreditsLine component on pages and packs, tokens.css, the receipt identity check, the CI credits step and visual baselines; land it.
- AC-01 **NOT MET** Credits line on all accepted pages and packs; design v1 in Git; non-catalog ids refused: No credits/ directory, CreditsLine component or src/styles/tokens.css (git grep CreditsLine: 0 hits); build_source_receipt.py has no catalog identity check. Only docs/design/design.md v1 exists (7431ca7a5).
- AC-02 **NOT MET** Exact-head cross-family APPROVE, green CI, landed, closeout OK: No PR for the credits line exists; design v1 landed separately in kube#4798 for #4773.
- Note: The dependency machinery#2336 is closed, so nothing upstream blocks this. The machinery fleet registry already declares credits_map: credits/surfaces.v1.json for kube-dojo, but that file does not exist here.

#### [kube#4699](https://github.com/kube-dojo/kube-dojo.github.io/issues/4699) Source-receipt builder: enumerate fence-line and whole-page coverage gaps, and run the census per section

- Action: **keep open**. PRs: none found.
- Remaining: Implement all five builder checks (fence-line coverage, line dispositions, per-H2 census, seeded-not-candidate) with a test each, and report census counts for one 1,450-1,800 line page.
- AC-01 **NOT MET** Builder lists fenced-block lines no claim covers, with counts: build_source_receipt.py coverage_gaps (line 1064) checks only code literals and links inside existing claims; no report of uncovered fence lines.
- AC-02 **NOT MET** Builder requires a recorded disposition for every uncovered page line: No disposition file or uncovered-line check in scripts/quality/build_source_receipt.py (grep undispos/uncovered finds only the uncovered_claim_ids field).
- AC-03 **NOT MET** Census runs per H2 window, then once over the whole page: The census is one instruction in batch 1 (GUIDANCE_CENSUS, build_source_receipt.py:79); census_scope is only "page" or "changed". No H2 windows.
- AC-04 **NOT MET** A failing test for each gap class: tests/test_build_source_receipt.py and tests/test_source_acceptance.py have no uncovered-line, undisposed-line or long-page case.
- AC-05 **NOT MET** Refuse when a retained capture states a clause but is not a candidate (comment): No such check in build_source_receipt.py; the only later change to it, c1439dd3a (#4748), reuses verified batches.
- Note: AC-05 and the long-page count come from issue comments. Marked parked in the issue body.

#### [kube#4735](https://github.com/kube-dojo/kube-dojo.github.io/issues/4735) Gate every KubeDojo local view on page and route truth

- Action: **keep open**. PRs: none found.
- Remaining: Add the eight-family route inventory gate, fix the missing-timestamp fallback in setPollTs, test each state and the late-poll case in a browser, and emit the shared-contract receipt.
- AC-01 **NOT MET** Eight view families match an exact inventory; an unregistered route fails the gate: tests/test_local_api_topnav.py and _home_slim.py check several known routes and redirects, but there is no route registry and no test that an unregistered route fails (git grep unregistered/route_inventory: 0).
- AC-02 **NOT MET** Every state tested in rendered views; stale or missing data never looks fresh; receipt: scripts/local_api/routes/ui_fragments.py setPollTs still uses Date.now() when the timestamp is missing, so missing data looks fresh. No held-out fact check and no private receipt command.
- AC-03 **NOT MET** Exact-head APPROVE, green CI, landed, closeout: No PR exists for this issue.
- Note: The state-colour work it builds on landed in 98e16532a (#4745, #4734 closed). That commit removed the old Quality Board, so refresh the inventory before starting.

#### [kube#4736](https://github.com/kube-dojo/kube-dojo.github.io/issues/4736) Census of 3 carried kube-dojo residuals: file or fix what still reproduces

- Action: **keep open**. PRs: none found.
- Remaining: Reproduce the lab-helper, acceptance-guard and scan-scope residuals on main, record a verdict each, fix or file the lab one, request scan-scope approval, and raise or drop the Vite override.
- AC-01 **NOT MET** Each of the 3 residuals has a verdict with command on a stated main SHA: No verdict in the issue, its one comment or the repository.
- AC-02 **NOT MET** Lab helper defect fixed with a named test, or drafted as its own card: No fix or card found: no umask or file-mode handling or test in scripts/labs/lab_proof.py, and no commit names the residual.
- AC-03 **NOT MET** Designated-approval request for the scan-scope change recorded: No request found; .github/workflows/uk-quality-checks.yml still scans whole changed files, last changed 2026-11-24 (5fccd50d8).
- AC-04 **NOT MET** Exact-head APPROVE, green checks, landed: No PR exists for this issue.
- Note: A comment adds a fourth residual that is still true: package.json overrides vite to ^8.3.6 and the lockfile holds 8.3.8. Possible lead: English Kubernetes Basics 1.2 lab sets umask 077 (line 218); the Ukrainian lab does not.

#### [kube#4737](https://github.com/kube-dojo/kube-dojo.github.io/issues/4737) Land kube-dojo PRs only on checks run against current main (merge queue)

- Action: **keep open**. PRs: none found.
- Remaining: Add merge_group to every required workflow with a guard test, activate the merge-queue ruleset on main and record the readback, update the machinery row, and land one PR through the queue.
- AC-01 **NOT MET** Four required workflows trigger on merge_group, guarded by a test: git grep merge_group finds only python-tests.yml and security.yml; incident-dedup, link-check, build-check and vitest-check trigger on pull_request without it.
- AC-02 **NOT MET** Merge-queue ruleset active on main, readback recorded: Read-only API 2026-12-22: the repository rulesets list and the rules for main are both empty.
- AC-03 **NOT MET** First PR after activation lands through the queue: No queue is active, so no PR has landed through one.
- AC-04 **NOT MET** Machinery fleet_repos.yaml kube-dojo row declares the queue: machinery lu_machinery/config/fleet_repos.yaml:177-193 lists four workflows and no queue.
- AC-05 **NOT MET** Exact-head APPROVE, green checks, landed: No PR exists for this issue.
- Note: The issue counts four required checks, but main now requires five: "Unit tests (pytest)" was added. The fleet_repos.yaml row still lists four. Refresh both before starting.

#### [kube#4775](https://github.com/kube-dojo/kube-dojo.github.io/issues/4775) Curriculum review: missing topics and obsolete content in every track, AI/ML first

- Action: **keep open**. PRs: kube#4779 (merged), kube#4780 (merged).
- Remaining: Get the designated review of the AI/AI-ML findings, file them as cards under #2286 and #2287, then review and file Kubernetes, Platform, Cloud, Linux, On-Premises and Prerequisites.
- AC-01 **MET** Inventory of every English page: track, title, change date, versions and tools: e491582b1 (#4779): docs/content-upgrade/inventory-2026-12-20.csv has 1093 rows with track, title, dates, k8s_minors and tools_and_versions; no empty track, title or date.
- AC-02 **NOT MET** Cited gap and obsolescence review for every track: Only AI and AI/ML are done: docs/content-upgrade/gap-review-ai-2026-12-20.md (3844aa660, #4780). No review file exists for any other track.
- AC-03 **NOT MET** AI first, then Kubernetes, Platform, Cloud, Linux, On-Premises, Prerequisites: The AI step is done first as asked; the six later tracks have not started on main.
- AC-04 **NOT MET** Ranked findings filed as cards under the matching track issues: The report ranks the findings and suggests a card order, but no cards exist: no matching issue since 2026-12-20 and no mention of the review in #2286 or #2287.
- AC-05 **NOT MET** Designated review of the AI findings before cards are filed: No designated review is recorded on the issue or #4780; #4780 has only the ordinary gpt-6.2-sol code review.
- Note: The final #4780 review approved but noted that coverage claims A2, A4 and A8 may scope cards around topics already taught; settle that in the designated review. work_merged is false because one of seven track reviews is done.

#### [kube#4777](https://github.com/kube-dojo/kube-dojo.github.io/issues/4777) CKNE exam preparation track before 15 February 2027

- Action: **keep open**. PRs: kube#4781 (merged), kube#4800 (merged), kube#4801 (merged), kube#4802 (open), kube#4803 (merged), kube#4804 (open), kube#4805 (open), kube#4814 (open).
- Remaining: Land and accept Modules 0.1, 1.1 and 1.2 by the 2027-01-31 target (hard limit 2027-02-15), then Parts 2 and 3 with the mock exam, each accepted on the quality record.
- AC-01 **MET** Official curriculum and weights cited; competencies mapped; gaps listed: a6c04205f (#4781): docs/content-upgrade/ckne/curriculum-research-and-mapping.md has sources, domain weights, a 22-competency map and a ranked gap register.
- AC-02 **MET** Track design (parts, modules, labs, packs) with designated review before writing: docs/content-upgrade/ckne/track-design-proposal.md; the issue body records designated approval on 2026-12-20 by two reviewers at a6c04205f, before module 1.1 merged (recorded evidence).
- AC-03 **NOT MET** Modules written and accepted; track live on both hubs: The CKNE hub is live and both hubs link it, but only Module 1.1 of nine is on main and page-reviews.json has no CKNE entry, so none is accepted.
- AC-04 **NOT MET** First part live before 2027-02-15: Part 1 has only Module 1.1 (62021478e), "published, not yet accepted" per k8s/ckne/index.md:72. Modules 0.1 (#4805) and 1.2 (#4802) are open PRs.
- Note: #4803 (lab feasibility report) merged and #4814 (Module 2.1 draft) opened just after the snapshot. The approval conditions also require re-checking the exam version on 2027-02-10.

#### [kube#4783](https://github.com/kube-dojo/kube-dojo.github.io/issues/4783) [1.38] Pod resources and in-place resize for Kubernetes 1.38

- Action: **keep open**. PRs: none found.
- Remaining: Add the marked 1.38 notes from map rows M01-M04 to CKAD 4.3 and CKA 2.1, 2.5 and 5.2 with changelog citations, land them, and re-accept CKA 2.1.
- AC-01 **NOT MET** Pages updated with marked 1.38 differences: CKAD 4.3, CKA 2.5, 2.1, 5.2: CKA 5.2 lines 285 and 303 still call Pod-level resources and their in-place resize beta; no 1.38 graduation, preemption or LimitedSwap note in the four pages.
- AC-02 **NOT MET** Every changed claim cites the 1.38 changelog or blog anchor: No page was changed, so no 1.38 citation was added. The sources are ready in impact map rows M01-M04.
- AC-03 **MET** Ukrainian counterparts covered under #2291: #2291 comment of 2026-12-21 takes the Ukrainian counterparts of these rows into its scope (recorded evidence).
- AC-04 **NOT MET** Review of record, green CI, merged and live: No PR exists; no commit has touched the listed pages since the map base 138146e73.
- AC-05 **NOT MET** CKA 2.1 re-accepted with the change: CKA 2.1 is unchanged, so there is no new acceptance.
- Note: The pages mention 1.38 only as the kubectl client window or as a busybox tag.

#### [kube#4784](https://github.com/kube-dojo/kube-dojo.github.io/issues/4784) [1.38] StatefulSet Recreate and probe changes for Kubernetes 1.38

- Action: **keep open**. PRs: none found.
- Remaining: Mark StatefulSet Recreate as Beta in 1.38 in CKA 2.3 and CKAD 2.5, add the gRPC TLS, h2c and fail-fast note to CKAD 3.1, with citations, and land it.
- AC-01 **NOT MET** Pages updated with marked 1.38 differences: CKA 2.3, CKAD 2.5, CKAD 3.1: CKA 2.3 line 521 still says StatefulSet Recreate is "Alpha since 1.37 ... off by default"; "h2c" appears nowhere in the CKA, CKAD or CKS lessons.
- AC-02 **NOT MET** Every changed claim cites the 1.38 changelog or blog anchor: No page was changed, so no 1.38 citation was added. The sources are ready in impact map rows M05-M07.
- AC-03 **MET** Ukrainian counterparts covered under #2291: #2291 comment of 2026-12-21 takes the Ukrainian counterparts of these rows into its scope (recorded evidence).
- AC-04 **NOT MET** Review of record, green CI, merged and live: No PR exists; no commit has touched the listed pages since the map base 138146e73.
- Note: CKAD 2.5 has no Ukrainian counterpart (map row M06).

#### [kube#4785](https://github.com/kube-dojo/kube-dojo.github.io/issues/4785) [1.38] RBAC WebSocket permission change for Kubernetes 1.38

- Action: **keep open**. PRs: none found.
- Remaining: Add the marked 1.38 note to CKA 1.6 beside each gate exception (map row M08 lists the lines) with the changelog citations, and land it.
- AC-01 **NOT MET** Pages updated with marked 1.38 differences: CKA 1.6: CKA 1.6 line 703 still tells learners about an API server that turns AuthorizePodWebsocketUpgradeCreatePermission off; there is no note that 1.38 locks it on.
- AC-02 **NOT MET** Every changed claim cites the 1.38 changelog or blog anchor: No page was changed, so no 1.38 citation was added. The sources are ready in impact map rows M08.
- AC-03 **MET** Ukrainian counterparts covered under #2291: #2291 comment of 2026-12-21 takes the Ukrainian counterparts of these rows into its scope (recorded evidence).
- AC-04 **NOT MET** Review of record, green CI, merged and live: No PR exists; no commit has touched the listed pages since the map base 138146e73.

#### [kube#4786](https://github.com/kube-dojo/kube-dojo.github.io/issues/4786) [1.38] Cluster lifecycle corrections for Kubernetes 1.38

- Action: **keep open**. PRs: none found.
- Remaining: First correct the cgroupDriver claim in CKA 1.2 and 1.7, then add the etcd 3.7.3, CoreDNS 1.14.7, CKS 2.4 removed-gate and CKA 5.4 drain notes with citations; land it.
- AC-01 **NOT MET** Pages updated with marked 1.38 differences: CKA 1.1, 1.2, 1.7, 3.3, 5.3, 5.4; CKS 2.4: etcd "3.7.3" and CoreDNS "1.14.7" appear in no CKA, CKAD or CKS lesson; CKA 1.1, 1.7 and 5.3 still give etcd 3.7.0 with no 1.38 difference.
- AC-02 **NOT MET** Every changed claim cites the 1.38 changelog or blog anchor: No page was changed, so no 1.38 citation was added. The sources are ready in impact map rows M09-M15.
- AC-03 **MET** Ukrainian counterparts covered under #2291: #2291 comment of 2026-12-21 takes the Ukrainian counterparts of these rows into its scope (recorded evidence).
- AC-04 **NOT MET** Review of record, green CI, merged and live: No PR exists; no commit has touched the listed pages since the map base 138146e73.
- AC-05 **NOT MET** Correct the false cgroupDriver removal claim in CKA 1.2 and 1.7 (priority): CKA 1.2 line 204 still says removal is deferred "to 1.38", and CKA 1.7 line 115 still says the fallback "will be removed in 1.38".
- Note: Learners read a wrong statement today (AC-05), so do this first among the 1.38 cards. For CKA 3.3 the map asks for a note only if the cited CoreDNS behaviour differs.

#### [kube#4787](https://github.com/kube-dojo/kube-dojo.github.io/issues/4787) [1.38] Removed feature-gate switches in source notes for Kubernetes 1.38 (low priority)

- Action: **keep open**. PRs: none found.
- Remaining: Mark the removed 1.38 gate switches in the seven pages (map rows M16-M22) with citations, land it, and re-accept CKA 2.6.
- AC-01 **NOT MET** Pages updated with marked 1.38 differences: CKAD 4.1, 4.2, 4.4-4.6; CKA 1.5, 2.6: The lessons still list the removed gates with no 1.38 note, for example MatchLabelKeysInPodAffinity in CKA 2.6 line 262 and SupplementalGroupsPolicy in CKAD 4.4 line 1149.
- AC-02 **NOT MET** Every changed claim cites the 1.38 changelog or blog anchor: No page was changed, so no 1.38 citation was added. The sources are ready in impact map rows M16-M22.
- AC-03 **MET** Ukrainian counterparts covered under #2291: #2291 comment of 2026-12-21 takes the Ukrainian counterparts of these rows into its scope (recorded evidence).
- AC-04 **NOT MET** Review of record, green CI, merged and live: No PR exists; no commit has touched the listed pages since the map base 138146e73.
- AC-05 **NOT MET** CKA 2.6 re-accepted with the change: CKA 2.6 is unchanged, so there is no new acceptance.
- Note: Low priority by its title. A #2291 comment of 2026-12-21 says this card is in progress, but no PR was open on 2026-12-22.

### learn-ukrainian.github.io (59)

#### [lu#8341](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8341) [6321][open-model-data] C9: subject knowledge from Ukrainian school and university textbooks — verbatim sections, no rewriting

- Action: **keep open**. PRs: lu#9635 (merged), lu#9679 (merged), lu#9827 (merged).
- Remaining: Settle the design stop (limits for input receipts, crash scope, repeated edge lines), then write components/c9.py with the heading grammar, OCR and exercise screens, run the full accounting, seal the book-disjoint ruler in #9608 and pass the two-seat review.
- AC-01 **NOT MET** Every answer is byte-identical to a span of its cited section: No C9 extractor: the review_build registry maps C9 to c9, but components/c9.py does not exist (git log --all finds no such file)
- AC-02 **NOT MET** Question bound to its own section, with a must-fail fixture: The catalog has C9 lines and a heading supplier (10abe34647, #9827), but no code finds printed headings and no C9 fixture exists
- AC-03 **NOT MET** Withheld classes counted and sampled over 40,151 sections: No rejection report on main; components/textbooks in the registry holds only README.md
- AC-04 **NOT MET** Sample review by two seats and the acceptance check pass: There are no C9 records to review
- AC-05 **NOT MET** Book-disjoint ruler exists and measurement covers C9: No C9 ruler in registry/projects/open_model_data; #9608, which owns it, is open with only an unmerged branch
- WP5-1..6 **NOT MET** Heading grammar, page joining, book identity, OCR screens, allowlist, host build: None is on main: grep for C9 finds only the registry entry, catalog lines, the holdings manifest and docs
- Note: WP5-1..6 are the six criteria in the 2026-10-06 comment. The body says the design is stopped; the open points are engineering choices, so no owner decision is needed. The DoR box claiming a finished book split is not backed by a file on main.

#### [lu#8386](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8386) [11151][practice-content] Author and deploy practice card decks for Synonym and Imperative modes

- Action: **keep open**. PRs: lu#10173 (merged), lu#9156 (merged), lu#8452 (merged).
- Remaining: Regenerate the deck with the A1-B2 imperative shards, review the forms against VESUM and ULIF, publish it together with #10672 and check the tile live. Synonyms are left to #9332.
- AC-01 **NOT MET** Verified synonym cards deployed at eligible levels, none at A1: generate_practice_deck.py:279 SYNONYM_MODE_ENABLED = False (7a524d83aa); the live B1 synonym shard is empty (255 bytes). Restoration moved to #9332
- AC-02 **NOT MET** Verified imperative cards deployed: lexicon-practice-deck.pointer.json lists 55 files, none imperative; live practice-imperative.A1.json returns 404. Only the loader merged (133c067aa6)
- AC-03 **NOT MET** Neither tile shows an empty state at eligible levels: Published deck atlas-practice-v1-d26500bb53ce4002 has no imperative shards and no synonym cards, so both modes are empty
- Note: The generator and the loader for imperatives are on main; only a new published deck is missing. #9845 (CEFR levels), named as a dependency, was closed as not planned. #10672 excludes imperatives, so nobody else owns them. Labelled parked.

#### [lu#8407](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8407) [7994] Per-lesson practice deck generator (R-33)

- Action: **keep open**. PRs: none found.
- Remaining: Write the generator and its gate in the fresh engine, with tests on one letter lesson and one grammar lesson. First restate the input: A1 plan v5 lesson specifications replaced the A1 plan files whose practice block this issue reads.
- AC-1 **NOT MET** Generator with tests on a letter lesson and a grammar lesson: git grep practice_deck, lesson_deck and deck_gen in scripts/build, scripts/curriculum and their tests finds no generator; only docs mention it
- AC-2 **NOT MET** Output used unchanged by the practice components, shown on a page: No lesson deck is produced; scripts/audit/generate_practice_deck.py still builds whole-level decks only
- AC-3 **NOT MET** practice gate implemented: No practice-deck gate in scripts/build/fresh or scripts/curriculum; fresh-build-build-program.md:54 lists it as package 17, not built
- AC-4 **NOT MET** Cross-family review, green CI, merged: No PR exists; the only main commit naming R-33 is the requirements document (fe863e1bf7)
- DOD-01..07 (7) **NOT MET** Added closeout list: Nothing has been delivered; every row says evidence pending
- Note: No work started. Both named dependencies are in place (plan schema v2; ULIF word data held locally). The need stands: plans/general-plan-v4.md:83 keeps R-33.

#### [lu#8408](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8408) [7994][4387] Practice Hub feed for module and lesson decks (R-33)

- Action: **keep open**. PRs: none found.
- Remaining: Wait for #8407, then agree and document the feed format, load a fixture module feed in the Practice Hub with per-lesson unlocking, and test the level and daily modes.
- AC-1 **NOT MET** Feed contract agreed and documented: PRACTICE-HUB-SPEC.md and the plan documents define no lesson or module feed; fresh-build-requirements.md:135 records it as a gap
- AC-2 **NOT MET** Hub schedules a fixture module feed and unlocks per lesson: LexiconPractice.tsx has only level shards, custom decks and the virtual teacher deck (virtual_teacher_lesson); nothing reads lesson progress
- AC-3 **NOT MET** No regression of level-shard and daily-pool modes: There is no feed change to test yet
- AC-4 **NOT MET** Cross-family review, green CI, merged: No PR or main commit names this issue
- DOD-01..07 (7) **NOT MET** Added closeout list: Nothing has been delivered; every row says evidence pending
- Note: Not started. Blocked by #8407 and labelled parked since 2026-10-12.

#### [lu#8579](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8579) [4387][6460][atlas] Data quality: lost ВТС stress, СУМ-20 gap, ЕСУМ OCR, ULIF spacing, literary date

- Action: **keep open**. PRs: lu#10182 (merged), lu#10854 (merged), lu#11954 (merged), lu#13472 (merged).
- Remaining: Fix the space joins in slovnyk_me.py and add a split-word check, then rebuild the ВТС cards; clear or correct author-lifespan years in old literary rows; replace or re-OCR ЕСУМ cognates; fill the missing СУМ-20 words and record coverage.
- F1 **NOT MET** ВТС stress marks kept; rebuild; check that fails on split words: Live /lexicon/книга/ still shows "Бухг а лтерська кн и га". slovnyk_me.py:398 still joins inline text with spaces, and no check for split words was found
- F2 **NOT MET** СУМ-20 gap closed and coverage measured against its range: Partly done: query_sum20 now returns книга and вода from the mirror (7140dbebd0), but день has no entry; only A1 coverage is recorded (441 of 810), not the published range
- F3 **NOT MET** ЕСУМ text readable for Latin-script cognates: search_esum on книга still returns garbled forms such as "кпіЬа" and "кзі§§а"
- F4 **MET** ULIF term text without tokenizer spaces (task card AC-1 to AC-4): d4e5b27e7a (#10182), 481 changed test lines; query_ulif_phraseology on книга now gives "за сімома́ печа́тками (печа́тями)."
- F4-AC-5 **NOT MET** Item 4: review, merge, cleanup; all five findings disposed of separately: #10182 is merged, but findings 1, 2, 3 and 5 are not resolved
- F5 **NOT MET** Literary dates show the text, not the author birth year: 9ea79e143b (#10854) fixes new imports only; search_literary still returns year 1960 for the Андрухович text, and the live page shows it
- WIKI-01..04 (4) **NOT MET** Parser keeps inline text and stress marks, with 20 test cases: scripts/wiki/slovnyk_me.py:398-403 still uses " ".join on text nodes; no commit for this card on main
- Note: F1-F5 are the five findings. Newer than the last comment: the СУМ-20 mirror is now live. query_sum20 dropped the connection on both tries for хата and 2 of 3 for книга; that needs its own check. #13923 finishes the ВТС harvest but excludes stress repair.

#### [lu#8984](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8984) [11151][atlas][practice] Use ULIF to improve practice — plan and child issues (after the harvest)

- Action: **keep open**. PRs: lu#9156 (merged).
- Remaining: Deliver #9332 (synonyms) and #9128 (cloze sources), then build what was folded in here: practice eligibility and versioning, sense-bound antonyms and the idioms mode from ULIF; republish the deck.
- AC-01 **MET** ULIF harvest completion check done: Recorded evidence: body states the full harvest is local; #9265 closed completed; 74c575a17a (#11918) answers every ULIF tool from the complete local copy
- AC-02 **NOT MET** Child issues delivered: #9128 and #9332 are open; idioms, antonyms and eligibility (#8985, #8986, #8983) were folded back here on 2026-12-16 and are not built; SYNONYM_MODE_ENABLED = False at generate_practice_deck.py:279
- Note: 16 sub-issues: 14 closed, 2 open; several closed as not planned, not delivered. Parked since 2026-10-12. The pinned deck has 0 synonym items; the site withdraws 445 antonym and all cloze items.

#### [lu#9128](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9128) [11151][atlas][practice] Restore cloze coverage from level-proven sentence sources (follow-up to #8724)

- Action: **keep open**. PRs: lu#9148 (merged), lu#11870 (merged).
- Remaining: Add one sentence source with measured level fit (graded textbooks or own modules), run it through the #8724 gates with per-level counts, get the sample review (at most 2% bad), then regenerate and publish the deck with #10672 and check it live.
- AC-01 **NOT MET** At least one new source wired through the gates with per-level counts: 6a04ddb8a6 (#11870) only fixes options for already used reviewed sources (A1 0 to 55, A2 4, B1 2, B2 2, C1 2); no new sentence source added since
- AC-02 **NOT MET** Language sample review approved: No sample review of restored cloze items in the issue or its PRs; there is no restored set to sample
- AC-03 **NOT MET** Republished and live-checked: Opposite state on main: e0caf86d0e (#14051, 2026-12-17) withdraws all 3,641 dictionary cloze items; exerciseCounts.cloze is 0 at all five levels in lexicon-practice-withdrawals.json
- Note: Learners now have no cloze in the dictionary deck at any level; the teacher deck keeps its own approved cloze. Parked since 2026-10-12. #10672 (republish the deck) is open and is a dependency.

#### [lu#9332](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9332) [11151][atlas][practice] Rework Atlas synonyms (practice + word cards) on ULIF synonym groups; показник→доказ is not a ULIF synonym

- Action: **keep open**. PRs: lu#9156 (merged), lu#10173 (merged).
- Remaining: Derive card and practice synonyms only from ULIF groups (sense, register, stress), add a validator for both, add tests on the three pokaznyk groups, post survival and coverage counts, review 100 sampled groups, regenerate and publish the manifest and deck.
- AC-01 **NOT MET** Synonym pairs derived only from ULIF groups, with sense, register and stress: scripts/practice/ulif_synonym_groups.py exists, but pairs still start from synonym_pair_verdicts.yaml and the mode is off (generate_practice_deck.py:279); no test uses pokaznyk
- AC-02 **NOT MET** Practice and card rules enforced by a build validator, 0 violations: Practice has ULIF pair checks (generate_practice_deck.py:4205-4220) but cards have none: only 3,071 of 10,126 pinned synonym sections carry grouped synsets
- AC-03 **NOT MET** Survival and coverage counts reported; pokaznyk-dokaz cannot recur: No count of how many of the 2,426 pairs survive; the pinned Atlas manifest still lists dokaz as a synonym of pokaznyk, credited to a corpus relation pair
- AC-04 **NOT MET** Language sample review, code review, merge, deck and cards regenerated: No synonym rebuild PR; the pinned deck has 0 synonym items at every level (5 empty files) and the cards are not regenerated
- Note: Practice no longer serves the wrong pair because the mode was withdrawn (7a524d83aa), but the word card still shows it (checked in the pinned manifest 8532e465f103). PR #10173 did not implement synonyms.

#### [lu#9608](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9608) [6321][open-model-data] E9: sealed rulers for C1–C7/C9, author-disjoint UA-GEC split, repo-wide train/test boundary gate (absorbs #9602)

- Action: **keep open**. PRs: lu#9848 (merged).
- Remaining: Commit the split manifest; add the repo-wide boundary test; build dev and final rulers for C1-C7 and C9 with hashes and an access log; add evaluator canaries; fix the custody lock finding; then link the test on #9602 and the C2 proof (#13661).
- AC1 **NOT MET** Split manifest committed; tests prove author-disjointness and document integrity: ua_gec_split.py (c75c59fa00, #9848) computes a whole-author dev split at build time with tests, but no split manifest file is committed
- AC2 **NOT MET** Boundary test fails on injected test, dev and final items, passes on clean data: Only the review-build gate refuses test_source, dev_source and ruler_overlap (roles.py:88-89); there is no repo-wide test and no final set to inject
- AC3 **NOT MET** Evaluator canaries pass in the stated directions: No gold-high, echo-low, empty-low evaluator for the component rulers in scripts or tests; the canary tests present are for V4 and other studies
- AC4 **NOT MET** Sealed final-set hashes committed; access log works: No final-set hashes on main; the custody reader never got a PR (review asked for changes at 028f9bfa6b)
- AC5 **NOT MET** #9602 closed with a pointer to the merged test: #9602 is closed as a duplicate pointing at this issue, but there is no merged test to point to
- Note: The branch codex/impl-9608-steward-reader-synthetic, which the 2026-10-13 comment says was kept, no longer exists on GitHub (404). Commit 028f9bfa6b can still be read by SHA and should be given a branch before it is lost.

#### [lu#9860](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9860) [4387][atlas] Word cards: «Russification exposed» page section, reviewed (presentation part of #8982)

- Action: **keep open**. PRs: none found.
- Remaining: Adjudicate at least one contrast pair on a pilot card, render the section with both citations and the red flag, show it on no other card, and get the Ukrainian display review.
- AC1 **NOT MET** Section renders for every pilot card with a gated contrast pair, reviewed: No renderer: site/src/lib/lexicon/word-card-preview.ts:104 refuses russification_exposed as "Source unavailable for this view"; the A1 slices record no_paired_contrast_adjudication
- AC2 **NOT MET** SUM-11 text appears only inside the contrast object on the page: The gate exists (scripts/atlas/word_card_contrasts.py) but no page has the contrast object, and the pinned Atlas manifest still names SUM-11 as a source in 4,893 entries
- Note: The data model and gate were delivered under #8982 (closed). Parked since 2026-10-12. The 4,893 count is entries naming SUM-11 in any field; I did not check which of them show its text to learners.

#### [lu#10699](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10699) [11151][practice][PQG-005] Bind mandatory practice checks to CI and each publication path

- Action: **keep open**. PRs: none found.
- Remaining: Implement the approved Option B matrix: make CI, the publisher and the Pages build refuse the same required practice failures, with negative fixtures. Landing first needs a qualifying deck from #10672.
- AC-01 **NOT MET** Freeze paths and input classes; reproduce the gap with a failing behavioural fixture: No commit on main names #10699, and no matrix or fixture for it exists in the listed test files.
- AC-02 **NOT MET** Deliver the check matrix through the real CI, publish and deploy entry points: check_static_practice_assets.py never passes all_modes; scripts/ci/checks.sh:88 runs it without a VESUM argument; deploy-pages.yml has no practice quality check.
- AC-03 **NOT MET** Positive and negative controls verified, with run/skip/fail denominators: No such controls or denominators are recorded in the issue or in a PR.
- AC-04 **NOT MET** Checks pass, exact-head review, green CI Gate, merged, evidence on the issue: No PR exists for this issue.
- Note: machinery#100 retired its copy of the checks.sh wiring on 2026-11-20 and left the whole obligation here, so AC scope is undivided again. Blocked in practice by #10672 (deck floors).

#### [lu#10709](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10709) [atlas] Atlas-practice stream members (overflow 1): container under #4387 for members beyond the GitHub 100 sub-issue limit

- Action: **keep open**. PRs: none found.
- Remaining: Nothing to build. Move the one open member, #11361, to #12166 (20 of 100 slots used); then this container can be closed.
- AC-01 **MET** Container is a native child of #4387 and holds its listed members: GitHub parent API: #10709 -&gt; #4387, #10135 -&gt; #10709, #3797 -&gt; #10709; 15 sub-issues.
- AC-02 **MET** Stream audit maps every member to atlas-practice through this container: Recorded evidence: the audit of 2026-10-30 quoted on #12166 shows orphans [] and membership_complete true.
- terminal **NOT MET** Close when #4387 closes or the registry adopts a different structure: #4387 is still open and is a registered atlas-practice root (issue_streams.yaml, atlas-practice epics [4387, 12166]).
- Note: Container issue, no code. 14 of 15 sub-issues are closed; only #11361 is open. The terminal goal was judged as an extra criterion. #12166 has since become the registered overflow epic.

#### [lu#11361](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11361) Switch Atlas word pages to word-card release (switch gate + cutover PR)

- Action: **keep open**. PRs: lu#11385 (merged), lu#11504 (merged), lu#11525 (merged), lu#11550 (merged), lu#12163 (merged), lu#12641 (merged), lu#13419 (merged).
- Remaining: Restate the issue for the current A1 v9 cards (the 150-card pilot has been overtaken), then build the field-by-field gate report and the one-flag cutover of /lexicon/&lt;word&gt;/ with fallback and rollback proof.
- AC-01 **NOT MET** Switch-gate report compares all 150 card words with their current page, field by field: The recorded first run is incomplete: 0 of 150 pass, 35 unpaired, 8 ambiguous, fields ungraded. Only the pairing data landed (47eae848da). No full report is on main.
- AC-02 **NOT MET** Cutover PR serves cards at /lexicon/&lt;word&gt;/ behind one switch flag: site/src/pages/lexicon/[lemma].astro has no word-card or switch code; cards exist only at /lexicon-v2/, /lexicon-review/a1/ and /lexicon/a1/.
- AC-03 **NOT MET** Full build and browser proof for flag on, flag off, fallback and rollback: No switch flag exists, so there are no two states to prove.
- AC-04 **NOT MET** Cutover PR reviewed with green CI; activation only after a go-ahead: No cutover PR exists among the linked PRs or on main.
- Note: Preview groundwork is merged, the switch is not. The denominator (v0.1.0-pilot, 150 cards) predates the A1 v9 card format built under #11943, so doing it as written would certify an outdated release.

#### [lu#11896](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11896) practice deck: C1 heritage variety floor and heritage ambiguity frame class

- Action: **keep open**. PRs: lu#11892 (merged), lu#12056 (merged).
- Remaining: Add one fully sourced C1 heritage contrast; fix or withhold the whole ambiguous frame class; replace the words[-1] target choice in build_teacher_deck_cloze.py and add a regression test.
- D1 **NOT MET** C1 heritage pool reaches 2+ with a new source-bound contrast, admitted by creation review: registry/lexicon/heritage_pairs.yaml is unchanged since 2026-09-29 (039f37d64d), and no new creation-review admission was added after 2026-10-29.
- D2 **NOT MET** Ambiguous heritage frame class gets a scoped instruction or is withheld as a class: practice-creation-review.json has one FAIL receipt, for her_8039ceb9abc6 only; her_adfc8c1f6516 and the frame class are not covered.
- D3 **NOT MET** Teacher intake no longer picks a last token that is a label or affix; regression test: scripts/lexicon/build_teacher_deck_cloze.py:138 and :147 still use words[-1]; tests/test_build_teacher_deck_cloze.py has no such case.
- D4 **NOT MET** New Ukrainian content verified with Sources and two-seat review: No new contrast has been written, so nothing has been reviewed.
- Note: Criteria derived from the Acceptance bullets. lu#11892 is the PR that exposed these failures and lu#12056 is a test follow-up; neither fixes them. Linked to #10672.

#### [lu#12268](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12268) Word cards: link a word to its family (verb to derived nouns and back), from cited word-formation evidence

- Action: **keep open**. PRs: none found.
- Remaining: Write and get approval for the word-family design, naming a word-formation source; then add the link type, its producer, the card page section and the A1 coverage figure.
- AC-01 **NOT MET** Approved design note for word-family links: type, direction, roles, cited authority: No word-family or word-formation design in docs/atlas/word-cards (git grep: no match).
- AC-02 **NOT MET** Links produced only from cited evidence as canonical link records: The link type list in schemas/word-card-v1.schema.json has no word-family type; no producer in scripts/atlas.
- AC-03 **NOT MET** Card page shows the word family and linked cards are reachable: No word-family code in site/src/lib, pages or components.
- AC-04 **NOT MET** Share of A1 cards with an evidenced family link is reported: No figure is recorded; the A1 card set itself is not finished (#11943).
- AC-05 **MET** Tests only as approved on the issue: Holds so far: no commit on main names #12268, so no test was added.
- Note: Not started. Most useful after the full A1 card set from #11943 exists, because AC-04 needs that set as its denominator.

#### [lu#12272](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12272) [7994] Correctness sweep of the deployed A2: activities, module text and plan examples (repair mode)

- Action: **keep open**. PRs: lu#12287 (merged), lu#12302 (merged), lu#12306 (merged), lu#12311 (merged), lu#12314 (merged), lu#12331 (merged), lu#12343 (merged), lu#12371 (merged), lu#12401 (merged), lu#12412 (merged), lu#12494 (merged), lu#12513 (merged), lu#12661 (merged).
- Remaining: Run the deterministic pass over all 69 modules, judge every flagged, fill-in and quiz item plus module text and plans against Sources, fix what is confirmed, and publish the final coverage matrix.
- AC-01 **NOT MET** Deterministic report covers every activity and item in the 69 modules: 69 activities.yaml files exist; no 69-module report is committed or linked. The issue says this matrix is pending.
- AC-02 **NOT MET** Source-backed language judgment for all flagged items, quizzes, text and plans: Judgments are recorded only for the repaired modules; the issue lists the remaining source judgments as pending.
- AC-03 **NOT MET** Every confirmed defect fixed, merged, reviewed and verified: 13 repair PRs merged between 2026-10-31 and 2026-11-03, but the set of confirmed defects is unknown until AC-01 and AC-02 are done.
- AC-04 **NOT MET** Final matrix with the full denominator and zero pending: No matrix exists; the last commit to the A2 modules or plans is 0cd6ea90a6 (2026-11-03).
- AC-05 **MET** Tests only as approved on the issue: Recorded evidence: the repair comments report existing tests only; the merged PRs change content, plans and generated pages.
- Note: Bounded repairs are live for a minority of the 69 modules, including genitive-intro. No work since 2026-11-03, so the issue looks stalled behind the A1 rebuild.

#### [lu#13021](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13021) [9737][data] Frictionless data access in worktrees: one resolver, read-only opener, visible not-run, sealed snapshots

- Action: **keep open**. PRs: lu#9940 (merged), lu#9970 (merged), lu#10020 (merged), lu#11875 (merged), lu#12191 (merged).
- Remaining: Migrate the baselined callers to resolve_store; enforce data-tier receipts at closeout; sealed snapshot runs for worker and reviewer; one test covering all sparse CI lists.
- AC-01 **NOT MET** Every census caller uses resolver and opener; fail-closed; lint over scripts and tests: Resolver and lint landed (c306b8082c) but scripts/hygiene/store_access_baseline.json still exempts 383 store_path, 11 raw constructor and 1 test-import sites; 69 direct data/\*.db paths in scripts/.
- AC-02 **NOT MET** Data tests visibly not-run or required; closeout enforces required receipts: 3d42ac749e added the banner and --require-data (tests/data_store_fixtures.py:31,78). No closeout check of data-tier receipts found in machinery; the 2026-10-28 comment says it was excluded.
- AC-03 **NOT MET** Worker and reviewer reproduce the same sealed snapshot at an exact head: Only the nightly run binds snapshots (machinery lu_machinery/ci/data_tier.py:772). No sealed-snapshot command for workers or reviewers in either repo.
- AC-04 **MET** Slice 4 (#9934) merged; two retained worktrees released by supported path: 7d42b2cff7 (#9940) on main; recorded evidence on #9934 (2026-10-07): both cohorts released, keep_worktree false. The reaper was later replaced by c22d94cbaa.
- AC-05 **NOT MET** Coverage test for every sparse CI job: 12+ sparse checkouts in .github/workflows; tests only pin single jobs (tests/test_ci_split.py, tests/test_coverage_ref_workflow.py). No test proves every sparse list complete.
- Note: Sub-issues #9945, #9977, #9981 are closed. Baseline fell from 426 to 383 store_path entries since slice 1. Slices 3 and 5 have no issue or PR.

#### [lu#13212](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13212) Evaluate writing, research, and Ukrainian-language capability

- Action: **keep open**. PRs: none found.
- Remaining: Re-confirm the model list, freeze held-out tasks, run both evaluations with blind cross-family judging, and commit the results.
- AC-01 **NOT MET** Blind held-out writing/research results and Ukrainian-language results for the named models: No report, task set or judge verdict in lu or machinery (git log since 2026-11-19 and git grep bake-off/evaluation). machinery docs/review-eval covers code review only.
- AC-02 **NOT MET** Cross-family APPROVE, green CI Gate, landed through the queue: No PR references this issue.
- Note: The named models are partly outdated: newer models are already in the catalog, so the scope should be refreshed before any paid run.

#### [lu#13276](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13276) [EPIC][epics] Epic coordination program 4

- Action: **keep open**. PRs: machinery#1113 (merged).
- Remaining: Close or re-home the 14 open sub-issues, then close this root.
- outcome **NOT MET** Child issues closed or stream retired: gh subIssuesSummary: 99 sub-issues, 85 closed, 14 open. Root is still registered in machinery lu_machinery/config/issue_streams.yaml:35.
- Note: No AC list: criterion derived from the sibling roots (#13588). 85 closed, 14 open sub-issues (6 lu, 7 infra, 1 ukrainian-llm-eval). Full enough that new work goes to #13882.

#### [lu#13277](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13277) [EPIC][ukrainian-llm-eval] Ukrainian LLM evaluation coordination

- Action: **keep open**. PRs: machinery#1113 (merged), machinery#2782 (closed).
- Remaining: Finish or close #9178; link the open ukrainian-llm-eval issues here, or retire the stream.
- outcome **NOT MET** Coordinating root stays while eval work is open: 3 sub-issues, 2 closed; #9178 is open. Root registered in machinery lu_machinery/config/issue_streams.yaml:88.
- Note: No AC list: criterion derived from the body. 2 closed, 1 open sub-issue.

#### [lu#13291](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13291) Verify learner textbooks stay out of the corpus and dataset

- Action: **keep open**. PRs: none found.
- Remaining: Compare the learner-textbook inventory with the corpus source list and dataset manifests; post counts and exclusions.
- AC-01 **NOT MET** Scan of the full corpus and dataset reports no learner textbooks, with counts: No scan receipt or inventory comparison in the repo: git grep for "learner textbook" and git log --grep find nothing relevant.
- AC-02 **MET** Any inventory or coverage gap stays open with open-model-data: The gap (no scan yet) is held by this open issue, whose accountable driver is open-model-data.
- Note: The scan is read-only and needs no acquisition, so it can run without a lane restart. The scope must say how owned Ohoiko learner books, which are deliberately admitted for quotation, are treated.

#### [lu#13448](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13448) Word Atlas: a machine-readable form for AI clients

- Action: **keep open**. PRs: none found.
- Remaining: Write the design and get council approval with a security review; then ask the owner about ULIF before any release.
- AC-01 **NOT MET** Council including a security review approves the design before any build: No design document or council record: git ls-files shows no Atlas client API design; nothing links the issue.
- AC-02 **NOT MET** First public release waits on explicit owner confirmation about ULIF: No confirmation recorded; docs/sources/permissions-register.yaml:118-120 says verbal permission, written confirmation pending.
- AC-03 **NOT MET** Published form is versioned and does not identify hosts or internals: Nothing is published. site/src/pages/llms.txt.ts (ab5d273460) covers biographies only, not the Atlas.
- AC-04 **NOT MET** Cross-family APPROVE, green CI Gate, landed through the queue: No PR exists.
- Note: The biography Markdown twins and llms.txt (#14097) are a pattern to reuse. The owner question comes only after the design.

#### [lu#13452](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13452) [EPIC][epics] Epic coordination program 5

- Action: **keep open**. PRs: machinery#1641 (merged), infra#1728 (merged).
- Remaining: Close or re-home the 8 open sub-issues, then close this root.
- outcome **NOT MET** Child issues closed or stream retired: gh subIssuesSummary: 100 sub-issues, 92 closed, 8 open. Registered in machinery lu_machinery/config/issue_streams.yaml:35.
- Note: No AC list: criterion derived from the sibling roots. 92 closed, 8 open (1 lu, 1 kube, 6 infra). At the 100 sub-issue limit.

#### [lu#13466](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13466) Lesson review: an eligible second-seat reviewer for every Ukrainian GPT/Gemini pairing

- Action: **keep open**. PRs: machinery#1715 (merged), machinery#1740 (merged), lu#13493 (merged), machinery#1700 (closed), lu#13462 (merged).
- Remaining: Replace admission_policy.v1.json with v2 in lu, update the machinery fleet_repos.yaml pin (line 132), and correct lesson-review SKILL.md:257-261.
- AC-01 **NOT MET** Recorded decision and an eligible second seat for all four GPT/Gemini pairings: Machinery 49efa4034e supports it under a v2 policy and is in the pinned release 0.1.143, but lu still has only scripts/curriculum/admission_policy.v1.json with google and openai seats (lines 14-23).
- AC-02 **NOT MET** Cross-family APPROVE, green CI Gate, landed; closeout: Recorded for the machinery part (#1740). No product switch PR exists.
- Note: The release adoption step is done. The v2 policy pins the reviewer model claude-opus-5-5, so check that it is still the intended seat before switching.

#### [lu#13588](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13588) [EPIC][epics] Epic coordination (overflow 6)

- Action: **keep open**. PRs: none found.
- Remaining: Close or re-home the 19 open sub-issues, then close this root.
- outcome **NOT MET** Child issues closed or stream retired: gh subIssuesSummary: 98 sub-issues, 79 closed, 19 open. Registered in machinery lu_machinery/config/issue_streams.yaml:35.
- Note: Criterion is the body section "Done when". 79 closed, 19 open sub-issues.

#### [lu#13636](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13636) [EPIC][kube-dojo] kube-dojo lane: coordinating stream for kube-dojo/kube-dojo.github.io#2272

- Action: **keep open**. PRs: machinery#1996 (merged), kube#4805 (open).
- Remaining: Continue the kube-dojo lane until kube#2272 is complete.
- outcome **NOT MET** kube#2272 complete or lane retired: kube#2272 is open; 8 sub-issues, 2 closed, 6 open. Lane is registered in machinery lu_machinery/config/issue_streams.yaml:91.
- Note: Criterion is the body section "Done when". 2 closed, 6 open sub-issues. #13904 under this root is recommended as a duplicate of kube#4773.

#### [lu#13661](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13661) Build the C2 forms-and-stress configuration with a lemma-disjoint split

- Action: **keep open**. PRs: none found.
- Remaining: Build the deterministic C2 builder and split; it cannot start until plan v3.6.0 (#13662) is approved.
- AC-01 **NOT MET** C2 builder: every slot cited or omitted with reason, deterministic, overlap refused, D1/D3: No C2 forms-and-stress builder or lemma-disjoint split in scripts/projects/open_model_data or registry/projects (git grep lemma-disjoint, c2_).
- AC-02 **NOT MET** Cross-family APPROVE, green CI Gate, landed; closeout: No PR exists.
- Note: Blocked by the owner decision on #13662 and by the sealed split work in #9608 (open).

#### [lu#13668](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13668) [EPIC][epics] Epic coordination (overflow 7)

- Action: **keep open**. PRs: machinery#2020 (merged).
- Remaining: Close or re-home the 12 open sub-issues, then close this root.
- outcome **NOT MET** Child issues closed or stream retired: gh subIssuesSummary: 99 sub-issues, 87 closed, 12 open. Registered in machinery lu_machinery/config/issue_streams.yaml:35.
- Note: Criterion is the body section "Done when". 87 closed, 12 open sub-issues.

#### [lu#13671](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13671) CI speed: Frontend Playwright step under 450 s on the existing runner

- Action: **keep open**. PRs: lu#13672 (closed), lu#13673 (closed), lu#13674 (merged), lu#13675 (closed).
- Remaining: Submit a new approved design (for example sharding plus cutting the Atlas and practice browser tests), then prove both targets on 3+3 matched runs.
- AC-01 **NOT MET** Browser step p50 &lt;= 450 s and long CI p50 &lt;= 1,100 s with the same passing tests: Three merge-group runs of 2026-12-21 (50926656591, 50908132044, 50899454703): Playwright 1,338, 1,318, 1,129 s; whole CI about 1,810-2,100 s. ci.yml:613 still runs one job with 2 workers.
- AC-02 **NOT MET** Cross-family APPROVE, green CI Gate, landed; closeout: Pilots #13672, #13673 and #13675 were closed unmerged; only the race fix #13674 landed.
- Note: The step got slower than at filing (864 s). The shard pilot reached 334 s for the browser step but 1,272 s for the gate, so sharding alone misses the 1,100 s target.

#### [lu#13742](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13742) Atlas data site: set up the atlas repository as code (design v10 step O1a)

- Action: **keep open**. PRs: atlas#1 (closed), atlas#2 (open), infra#1931 (merged).
- Remaining: Land CODEOWNERS on atlas main through a reviewed PR; register the repository (machinery#2775).
- D1 **MET** GitHub settings of the atlas repository declared as code: infra commit e174cefa (#1931) on main declares repository, Actions permissions, environments, ruleset and Pages-off checks for the atlas repository.
- D2 **NOT MET** CODEOWNERS (atlas-pin.json, .github/\*\*) landed by reviewed PR in the atlas repository: atlas main holds only README.md (gh api contents); atlas#1 with CODEOWNERS was closed unmerged on GitHub.
- D3 **NOT MET** Follow-up: atlas registered in the machinery fleet repository registry: git grep learn-ukrainian/atlas finds no row in machinery lu_machinery/config/fleet_repos.yaml; machinery#2775 is open.
- Note: No AC list: D1-D3 derived from Outcome and Follow-up. Whether the declared settings were applied was not checked. atlas#2 (dry-run deploy workflow) is still open.

#### [lu#13762](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13762) [A1][reading] The story of the Ukrainian language: optional English narrative linked from the start of A1

- Action: **keep open**. PRs: none found.
- Remaining: Write the English story with a source table, get it checked and previewed, then link it from A1. The B1 version waits for the voice choice on #13927.
- AC-01 **NOT MET** Every factual claim tied to a source: No page: git grep story-of-ukrainian finds no site file, and the planned branch claude/a1-23-story is not on GitHub.
- AC-02 **NOT MET** Fact check outside the writer family with Sources; verdict recorded: No text and no verdict recorded.
- AC-03 **NOT MET** Terminology rule met: No text exists to check.
- AC-04 **NOT MET** Rendered preview with headless-browser proof; no PR: No preview recorded; site/src/content/docs/a1/index.mdx has no link to a story.
- AC-05 **NOT MET** Ukrainian B1 version in the voice chosen in #13927: #13927 is open and waits for the choice of voice.
- Note: #13926 was closed as a duplicate and its B1 part became AC-05. The English page (AC-01 to AC-04) does not depend on the voice choice.

#### [lu#13823](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13823) feat(site): A1 credits line from records, and site design v1

- Action: **keep open**. PRs: machinery#2852 (merged).
- Remaining: Add the credits surface map, footer line, reviewed Ukrainian strings, site design v1, baselines and CI check before the first rebuilt A1 lesson lands.
- AC-01 **NOT MET** Every landed /a1/ lesson shows the credits line; strings reviewed; design v1 in Git: No credits/surfaces.v1.json, docs/design/site-design.md, page_credits rows or footer code in lu (git ls-files, git grep). No rebuilt A1 lesson has landed yet (#14110 is open).
- AC-02 **NOT MET** Cross-family APPROVE, green CI Gate, landed; closeout: No PR exists in lu.
- Note: Dependency machinery#2336 is done (b4fe0975) and the fleet registry already points at credits/surfaces.v1.json, which lu does not have. The card says CourseLayout and fresh build; the page now comes through Trail Post.

#### [lu#13834](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13834) Word cards for the teacher vocabulary list (1,224 entries) for practice

- Action: **keep open**. PRs: none found.
- Remaining: Run the word-card pipeline over the 1,224 rows, record cards and residuals by reason, export privately and review a 30-card sample.
- AC-01 **NOT MET** 1,224 rows accounted for: word card or typed residual; verified stress and forms: No card run or residual list for the teacher list. scripts/lexicon/sync_teacher_table_deck.py builds a practice deck (docs/practice/teacher-deck-artifacts.md:133), not word cards.
- AC-02 **NOT MET** Private export used by the practice page; 30-card sample review passes: No export or sample review recorded.
- AC-03 **NOT MET** Pipeline changes land with cross-family APPROVE and green CI; closeout: No PR references this issue; pipeline work since then (20246edd0f, e810807adf) is for A1 cards.
- Note: #13836 and #13839 improved the teacher deck (flashcards, stress drills) under #8843, which partly serves the same practice need.

#### [lu#13855](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13855) Writer prompt shows the plan's practice-row count

- Action: **keep open**. PRs: lu#13870 (closed).
- Remaining: The CTO decides whether the A1 v5 route keeps these prompts. If yes, reopen #13870 and fix its open test finding; if not, close this as obsolete.
- AC-1 **NOT MET** Writer prompt states the row count for each plan activity that has one: scripts/build/fresh/prompts/lesson-writer.md.j2:63 prints practice without a number and line 109 prints item_kinds as a bare list.
- AC-2 **NOT MET** An existing writer-prompt test pins the count: The test and template change exist only in unmerged lu#13870.
- Note: #13870 was closed on 2026-12-19 because v5 replaced the plans it was measured on; it also had an unresolved CHANGES_REQUESTED verdict.

#### [lu#13881](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13881) Admission policy declares a Google receipt for learner-payload code that the reviewer resolver cannot seat

- Action: **keep open**. PRs: none found.
- Remaining: Fix the google-author gap in policy or catalog, add a policy-versus-resolver test, and make the review or landing gate report a missing declared receipt.
- AC-01 **NOT MET** Resolver can seat every required receipt family for each author family, or a replacement is set: Policy requires an openai receipt for google authors, but machinery model_catalog.yaml:1677 excludes google authors from Sol code/infra review. The google code seat for other authors now exists (line 1764).
- AC-02 **NOT MET** A test fails when the policy requires a receipt family that cannot be seated: No such test: tests/orchestration/test_product_policy.py checks only the policy values, not the resolver.
- AC-03 **NOT MET** Merge gate or review loop reports a missing declared receipt: required_review_receipts has no caller in lu_machinery outside its definitions (dispatch_admission.py:1124, product_policy.py:297).
- Note: The original failing case (Anthropic author, google receipt) looks solved in the catalog, but the reverse case is now unsatisfiable. #13884 only surfaced the evidence; it is not a delivery PR.

#### [lu#13882](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13882) [EPIC][epics] Epic coordination (overflow 8)

- Action: **keep open**. PRs: machinery#2498 (merged).
- Remaining: Keep as the active overflow root; close when its 30 open sub-issues are done and a later root replaces it.
- outcome **NOT MET** Child issues closed or stream retired: gh subIssuesSummary: 85 sub-issues, 55 closed, 30 open. This is the active root in machinery lu_machinery/config/issue_streams.yaml:35.
- Note: No AC list: criterion derived from the sibling roots. 55 closed, 30 open; room for 15 more.

#### [lu#13883](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13883) Stress: one deterministic ULIF-first checker for every caller, then drop the outside stress package

- Action: **keep open**. PRs: lu#13884 (merged).
- Remaining: PRs 2 to 7 in order: homonym argument, labels and same-lemma rule, parse errors and bridges, annotator, single checker, package removal; then the A1 word-store refresh (from #13602).
- AC-01 **MET** PR 1: cached source_info, indexed orthoepy query, identical output, timings reported: fd4780b79b (#13884) on main; recorded evidence in the PR: 0-byte diff on 2,152 forms; 152-form lesson 10,945 ms to 272 ms.
- AC-02 **NOT MET** PR 2: verify_stress accepts the bound ULIF homonym and the word store passes it: scripts/verification/stress.py:567 takes only word, pos, tags, lemma; scripts/curriculum/evidence/sources.py:1285-1292 passes tags and lemma.
- AC-03 **NOT MET** PR 3: 6 ULIF labels mapped and guarded same-lemma rule; coverage reported: No commit to scripts/verification/ulif_stress.py since the issue was filed; no coverage report.
- AC-04 **NOT MET** PR 4: 77 parse-error entries fixed; bounded bridge rules, Ukrainian review: 859f70b809 (#14001) repairs archived ULIF article parsing, but no count for the 77 entries and no bridge rules landed.
- AC-05 **NOT MET** PR 5: annotator keeps attested marks and reports them; its stanza code removed: scripts/pipeline/stress_annotator.py still loads stanza (_load_context_parser) and logs "ambiguity stays bare" (lines 142, 249).
- AC-06 **NOT MET** PR 6: one read-only checker used everywhere; enrich_manifest stops guessing: scripts/lexicon/enrich_manifest.py:1332-1347 still uses the Stressifier package.
- AC-07 **NOT MET** PR 7: package, marisa-trie and packed word list removed after zero-change diff: pyproject.toml:114,145,150 still list ukrainian-word-stress and marisa-trie.
- Note: 1 of 7 steps done. #13602 and #13724 were closed into this issue. The stanza dependency itself is already excluded (3a492144b5), so the annotator code for it is dead.

#### [lu#13903](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13903) Trail Post design review and A1–B2 delivery map

- Action: **keep open**. PRs: lu#13946 (merged), lu#13947 (merged), lu#13949 (merged), lu#13957 (merged), lu#13950 (merged), lu#13954 (merged).
- Remaining: Post the full 25-heading map with owner, dependency and check for each; file issues for the later parts and the four open review points.
- AC-01 **NOT MET** Each of the 25 design headings has a disposition, dependency, owner and verification: The issue maps only about 10 headings of the first slice (comment 2026-12-15); no 25-row delivery map in the issue or repo (git grep TP-).
- AC-02 **MET** Final design review recorded against the pinned revision; open decisions visible: Recorded evidence in the body: approval of 2026-12-12 on the named design digest, all seven blocking findings fixed, two open product choices listed.
- AC-03 **NOT MET** Independent review, disposition of each gap and links to resulting issues recorded: First-slice issues #13941-#13945 are linked and merged. The four open review points and the "not in this slice" headings have no issue.
- Note: The preview slice is on main (5ddd0d84ed). Biographies have since gone public in Trail Post (#14057, #14059), so the map must be updated for that. Two product choices still wait for the owner.

#### [lu#13922](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13922) Census of 8 carried product residuals: file what still reproduces, close the rest

- Action: **keep open**. PRs: none found.
- Remaining: Run the 8-member census on current main (command, excerpt, verdict each), draft cards or fold notes for those that reproduce, file them, close the tracker items and post the counts.
- AC-01 **NOT MET** All 8 members have a verdict with command and excerpt on a stated main SHA: No census table in the issue or repo and no cross-reference to it. The body spot-checks 3 members only (646e5234).
- AC-02 **NOT MET** Each reproducing member has a card draft or fold note: None recorded. Two still show at 45ccad51: 0.1.88 comments (tests/orchestration/test_product_policy.py:23) and an unused lint:md (package.json:35).
- AC-03 **NOT MET** Items filed or folded; tracker items closed with counts: No closing comment, and no issue names this one.
- AC-04 **NOT MET** Audit-only close records the census receipt: No receipt recorded.
- Note: No work has started. Title search since 2026-12-14 found no issue filed for any member.

#### [lu#13929](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13929) Remove the old biography track and the empty history plans

- Action: **keep open**. PRs: lu#14059 (merged), lu#14086 (merged).
- Remaining: After the #13931 plan is approved: census both tracks, save useful research, get the list read, then remove old bio and history plans, discovery files, wiki files, manifest entries and the two phase-4 wiki docs, with redirects.
- AC-01 **NOT MET** Useful research is saved with the new plan before removal: Only the process record landed (docs/bio-epic/how-history-and-biographies-were-made.md, 91c2237d). There is no approved new plan to save research with (#13931).
- AC-02 **NOT MET** Owner has read the file list: No census or file list recorded on the issue or in a PR.
- AC-03 **NOT MET** Zero-trace search returns only redirects and history notes; site builds: git ls-tree on main: plans/bio 410 files, bio 208, bio/discovery 187, plans/hist 140, hist/discovery 140, plus both docs/bio-epic/phase-4-wiki-\*.md files.
- AC-04 **NOT MET** Cross-family approval and green CI at the same head; landed: No removal PR exists.
- Note: Blocked by #13931 (its plans v1 and v2 were both closed unmerged on 2026-12-21). The old public biography pages are already gone (#14059); source files remain. Also carries the old folk references in BIO plans and dossiers from #13928.

#### [lu#13931](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13931) History and biographies: one plan by era, built from the list of 410 people

- Action: **keep open**. PRs: lu#14181 (closed), lu#14192 (closed), lu#14218 (open).
- Remaining: Finish the person-by-person review (#14218, #14211), build a new era map and history modules from the 410 list, have two outside-family checkers review it, then record owner approval.
- AC-01 **NOT MET** Every person and candidate has an audited recommendation; decisions recorded: PR #14218 (second opinion on the 410 people) is open on hold; list review is open in #14211. Nothing on main.
- AC-02 **NOT MET** Every hetman of both banks has a place, told honestly: No plan in force: v1 (#14181) was rejected and v2 (#14192) closed unmerged, both 2026-12-21.
- AC-03 **NOT MET** No page for agents or collaborators of Moscow: Rule recorded in #14211, but there is no plan on main that applies it.
- AC-04 **NOT MET** Each person has one home era, with links from later eras: No era map on main; the #14192 closing comment says the era map and history modules will be planned again.
- AC-05 **NOT MET** Story length follows the sources; long lives become a series: No plan on main that sets this per story.
- AC-06 **NOT MET** No activities or word targets; Realna Istoriia videos listed per module: No plan on main; curriculum/l2-uk-en/plans/hist.yaml is the old 140-module plan.
- AC-07 **NOT MET** Owner approval of the plan is recorded here: The approval noted 2026-12-21T11:10Z was withdrawn as an error two minutes later.
- AC-08 **NOT MET** Own library first; every fact shows its Ukrainian source with the exact sentence: No current plan with sources on main; docs/research/history holds only a check of design v3.
- AC-09 **NOT MET** Independent checker and a Ukrainian reader confirm each story before publication: Published lives had model reviews (e.g. #14160), but no plan records this gate or a Ukrainian reader's yes.
- Note: Many published biographies cite this issue (e.g. #14075, #14080, #14096, #14098), but its own deliverable is the plan, and none is in force. #14211 owns the list half; keep the era map and modules here.

#### [lu#13932](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13932) Seminar tracks: compare one long page with a series, on a real topic

- Action: **keep open**. PRs: none found.
- Remaining: After the voice is chosen (#13927): build the two unpublished previews of one topic, show both, and write the chosen form and rule into #2836 and #4431.
- AC-01 **NOT MET** Both previews tell the same facts and cut nothing essential: No preview exists: no PR, comment or cross-reference on the issue, and no commit names it.
- AC-02 **NOT MET** The reader can stop and return to the same place in both: No previews to test.
- AC-03 **NOT MET** Chosen form and its one-sentence rule are in the track epics: Epics #2836 and #4431 still carry only the general working rule (one module, one story; big ones a series); no choice is recorded.
- Note: Not started; blocked by #13927.

#### [lu#14025](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14025) [atlas] Give each article its meaning from a named Ukrainian source

- Action: **keep open**. PRs: lu#14029 (closed), lu#14038 (merged), lu#14044 (merged), lu#14061 (closed), lu#14067 (closed), lu#14072 (open), lu#14180 (merged).
- Remaining: Qualify and land Stage A (#14072: fresh 50-article draw, then the 100-article check); then stages B, C and D, build refusal without a source, route counts, final 200 + 50 review and a new live archive.
- AC-01 **NOT MET** Definitions use printed wording and labels with an explicit source name: Done only for 224 stress-pair groups (#14044, 25c9a23d) and one rebuilt card (#14180). Stage A for ordinary articles is in #14072, open on hold.
- AC-02 **NOT MET** Homonyms and stress pairs stay separate; partial meanings labelled: Stress pairs are separated on main (#14044, 196 groups held); ordinary articles are not. Separation by reading is in open #14072.
- AC-03 **NOT MET** Definitions screened with VESUM, named calques and Soviet wording; ВТС checked first: Stages B, C and D have no PR, so no screening of mirror or ВТС wording has run.
- AC-04 **NOT MET** A source field exists and the build refuses a Ukrainian description without one: Main only hides unsourced text at read time (site/src/lib/lexicon/unsourced-description.ts:11); refusal exists just for A1 v9 cards (scripts/atlas/a1_v9/site_export.py:152).
- AC-05 **NOT MET** Counts over all 27,124 routes, per source, with held articles by letter and reason: The issue has coverage triage only; no filled and held report.
- AC-06 **NOT MET** Each stage passes its random check; final review of 200 filled and 50 held: The only check recorded failed: 17 of the first 50 Stage A articles were held (issue body).
- Note: Unsourced descriptions are hidden from learners (#14024, closed), so the gap is missing meanings, not wrong ones. The Atlas release pin was last changed only for the folk removal (620d9c05).

#### [lu#14066](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14066) Qualify OpenCode v2 with isolated data and the active dispatch contract

- Action: **keep open**. PRs: none found.
- Remaining: Run a pinned v2 in a separate data directory and config, exercise the listed settings, record the comparison with the migration guide, and get it independently reviewed.
- AC-01 **NOT MET** Hosts stay on newest 1.x during the trial; v2 runs only with isolated data and config: No isolated v2 trial recorded in the issue, a PR or either repo. Machinery docs still describe 1.19.6 (docs/runbooks/openai-api-credits.md:49).
- AC-02 **NOT MET** Real settings exercised: JSON output, env config, permissions, Sources call, parsing: No receipt found; git log and grep for OpenCode v2 in lu and machinery give nothing.
- AC-03 **NOT MET** Every entry point, API and setting checked against the migration guide: No comparison document or comment exists.
- AC-04 **NOT MET** The proof gets an independent review before any switch is recommended: There is no proof to review.
- Note: Not started. machinery stack_pins.yaml:142 lists opencode as "pinned: unknown", so nothing in that repo keeps hosts on 1.x.

#### [lu#14078](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14078) [4431][readings] Turn /readings/ into an anthology in the Trail Post design

- Action: **keep open**. PRs: lu#14079 (merged), lu#14081 (closed), lu#14118 (merged).
- Remaining: Record that all 42 old texts were dropped (this replaces AC-01 and AC-02 or needs a short retrospective list), then build and approve one sample page and add the first new texts with Ukrainian editions.
- AC-01 **NOT MET** Audit records edition, source trail, findings and keep/replace/drop for all 42 texts: No audit on the issue or main; 620d9c05 deleted all 42 texts instead (site/src/content/readings holds only .gitkeep).
- AC-02 **NOT MET** Audit records each of the 31 linking files and its new target: No per-file record. Links to old reading addresses are gone (zero-trace pattern gives 0 hits at 45ccad51), so only the audit is missing.
- AC-03 **NOT MET** One sample anthology page in Trail Post design is approved first: site/src/pages/readings/index.astro is a short rebuild notice; no sample page.
- AC-04 **NOT MET** Every kept or new text names a Ukrainian edition: There are no texts on main yet.
- AC-05 **MET** Every old /readings/ address redirects; a test fails on a 404: site/astro.config.mjs:53 maps 43 slugs to /readings/; site/tests/unit/build-renders.test.ts:439 fails if a redirect page is missing or wrong.
- AC-06 **NOT MET** First new texts follow the biography and history work: No new text published.
- Note: The removal in #14118 overtook the planned order (audit first). AC-01 and AC-02 should be rewritten to match the full drop.

#### [lu#14085](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14085) Fetch a single YouTube video's captions through an optional proxy

- Action: **keep open**. PRs: none found.
- Remaining: Add repeatable --video and --proxy options with replace-by-video_id, add stubbed tests, and land it.
- AC-01 **NOT MET** --video fetches one video's captions and metadata; re-run replaces the record: No --video option in scripts/wiki/fetch_external_sources.py (parser at 1015-1050); last change to the file is 0134f30b, 2026-11-10.
- AC-02 **NOT MET** --proxy is passed to every yt-dlp call and disables the Tor and cookie path: The only proxy use is the fixed Tor path in _yt_dlp_base_cmd (line 418).
- AC-03 **NOT MET** Tests fail if record shape, de-duplication or proxy pass-through breaks: No such options, so no tests.
- AC-04 **NOT MET** Cross-family approval, green CI Gate, landed: No PR exists.
- Note: Not started; small and self-contained.

#### [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110) A1 v5 North Star: lesson 1 as a complete unpublished page

- Action: **keep open**. PRs: lu#14113 (merged), lu#14116 (open), lu#14214 (open), lu#14220 (open).
- Remaining: Get plan v6 approved, write revision 10 from #14214 with the judges' fixes and the three borrowed strengths, run the three blind readers and final checks, land it hidden, and close #14116 and #14220.
- AC-01 **NOT MET** Page implements the v5 lesson 1 specification fully: Not on main. Three open held drafts: #14116 (rev 8, not accepted), #14214 and #14220 (rev 9). Rev 9 leaves out the specified first-minute introduction on purpose.
- AC-02 **NOT MET** Three blind readers: median at least 9, every dimension at least 8: #14214 body: no new independent reading scores. The 2026-12-22 comparison used one judge model twice, not three reader roles.
- AC-03 **NOT MET** Every sentence fact-checked after the last rewrite; Ukrainian verified with Sources: The Ukrainian review approved #14214 at b7007cbd, but judges then listed defects and a revision 10 is ordered, so the last text is still to come.
- AC-04 **NOT MET** Rendered-page review on the exact build and side-by-side with Oho!/ULP: Author checks at desktop and phone width only; no side-by-side recorded for the current revision.
- AC-05 **NOT MET** Page is in the site hidden, with credits, provenance, tests, green CI: No lesson page file on main; all three PRs are open and on hold.
- Note: A comment of 2026-12-22T01:12Z (after the snapshot) settles the writer question in favour of #14214 and sets the order of work. AC-01 must be reworded once v6 drops the first-minute section.

#### [lu#14120](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14120) fresh build: refuse --fake-seat with --codex-account (F1 from #14119)

- Action: **keep open**. PRs: lu#14119 (merged).
- Remaining: Add a parser error when --fake-seat and --codex-account are both given, plus a test that fails if the pair is accepted, and land it.
- AC-01 **NOT MET** cli.py refuses --fake-seat with --codex-account; a refusal test exists: scripts/build/fresh/cli.py:930-933 checks only that the writer is codex; both options are then passed on at 1446-1449. No refusal test in tests/build/test_fresh_cli.py.
- AC-02 **NOT MET** Cross-family review, green CI, merged: No PR exists.
- Note: Not started; a few lines of code and one test. #14119 is the PR the finding came from.

#### [lu#14127](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14127) Dictionary storage phases 1–3: compact ULIF and VESUM, split sources.db (awaiting decision)

- Action: **keep open**. PRs: lu#14122 (merged).
- Remaining: Get the two council verdicts on the study and store layout, resolve their findings in the plan, then deliver phases 1, 2 and 3 with parity suites and measurements.
- AC-00 **NOT MET** Two outside-family council members review the study and layout; findings resolved: No council verdict on the issue. #14122 has a PR review by gpt-6.2-sol only, not the two named members.
- AC-01 **NOT MET** Each phase ships behind a full MCP parity suite via publish_generation: No phase 1-3 commit or PR; git log for #14127 is empty.
- AC-02 **NOT MET** Measured sizes and latencies per phase in its PR: No phase PR exists; the study has projections and prototypes only.
- Note: Agreed in principle subject to review, so the next step is the council review, not a new decision; "awaiting decision" in the title is out of date. Phase 0 (#14126) is done, so nothing blocks the start.

#### [lu#14129](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14129) Match Yabluko audio to A1 v5 lessons

- Action: **keep open**. PRs: none found.
- Remaining: Finish the downloads in #14128, transcribe the 119 tracks, publish the match table with times and confidence, and add the removal manifest and credit to each lesson that uses a track.
- AC-01 **NOT MET** Timestamped transcript per track, words checked against Sources: No Yabluko transcript on main: only the two source reports in docs/research/a1 cover these tracks, and l01-audio-sources-2026-12-20.md says nothing was listened to.
- AC-02 **NOT MET** Match table: lesson, track, start, end, what it practises, confidence: No match table on main. plans/a1-plan-v5/media-map.md only links whole playlists to 13 lessons, with no track or times.
- AC-03 **NOT MET** Each lesson using Yabluko keeps a removal manifest and a visible credit link: Lesson plans (e.g. plans/a1-plan-v5/lessons/lesson-06.md:89) carry the credit link, but git grep finds no removal manifest and site/src has no Yabluko use.
- Note: Blocked by #14128 (28 of 119 tracks stored). Its non-goal about waiting for the publisher conflicts with #14128 AC-03 and should be aligned.

#### [lu#14138](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14138) [epics] Docs: design a usable doc management model and migration plan

- Action: **keep open**. PRs: lu#14141 (open).
- Remaining: Run the council review on PR #14141 and apply its conditions, get operator approval, merge the proposal, and file the migration tickets.
- AC-01 **NOT MET** Research on docs-as-code practice, OpenWiki check, at least two alternatives: Written only in open held PR #14141 (docs/proposals/2026-12-20-doc-management.md); the file is not on main.
- AC-02 **NOT MET** Design proposal: structure, metadata, ownership, freshness, tooling, rollback: Same: drafted in open PR #14141, not on main.
- AC-03 **NOT MET** Migration plan in ordered waves sized as tickets: Same: four waves are described in PR #14141, not on main.
- AC-04 **NOT MET** Council review: two named reviewers approve, conditions applied: PR #14141 has 0 comments and 0 reviews, so no council verdict is recorded.
- AC-05 **NOT MET** Operator approval recorded; migration tickets filed: No approval in the issue or PR, and an issue search since 2026-12-20 finds no migration tickets.
- Note: The next step is the council review, not the operator decision.

#### [lu#14150](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14150) Reuse the biography review method for A1 and history: consistency check, reference-anchored final review, no silent drops

- Action: **keep open**. PRs: lu#14176 (merged), lu#14198 (merged).
- Remaining: Close out #14144-#14149, record the two reference pages once a first A1 lesson and history lesson exist, then add the A1 and history checks, briefs and sample review.
- AC-01 **NOT MET** Starts after #14144-#14149 are closed and the series check is green: The series check is green with an empty baseline, but #14144 to #14149 are all still open.
- AC-02 **NOT MET** Reference A1 lesson and reference history page chosen and recorded: Nothing recorded in the issue. A1 lesson 1 is still in open held PRs (#14116, #14214, #14220) and no history page exists.
- AC-03 **NOT MET** Consistency check in CI for A1 and history with their own rules: Only trail-post-bio-series.test.ts exists, and it loads biographies only; no A1 or history equivalent in site/tests.
- AC-04 **NOT MET** Reference-anchored final review brief for A1 and history: The review method is written for biographies only (docs/bio-epic/how-history-and-biographies-were-made.md); no A1 or history brief on main.
- AC-05 **NOT MET** Sample of live A1 and history pages reviewed and findings filed: No sample review or resulting issues are recorded.
- Note: The two merged PRs document the biography review only. #14207 records that A1 and history review processes are designed after their first lessons exist. The added post-publication review conflicts with #14216.

#### [lu#14189](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14189) History North Star lessons: Saint Sophia inscriptions (E02) and a modern-era lesson (E12)

- Action: **keep open**. PRs: lu#14192 (closed).
- Remaining: Build the dossiers, write and review the lessons, write the reusable brief, and hold them for reading before publication; update the criteria to the wider list of lessons recorded on 2026-12-22.
- AC-01 **NOT MET** A source dossier per lesson, sample-checked against the corpus: No dossier on main: the inscription collection appears only in registry data and the crawler, not in a lesson dossier.
- AC-02 **NOT MET** Lesson 1 written, every quotation exact and linked to its record: No history lesson in site/src or plans, and no PR is linked.
- AC-03 **NOT MET** Reader review of the rendered page: There is no page to review.
- AC-04 **NOT MET** Reusable history lesson brief written down: No history lesson brief under docs; #14150 AC-04 is also open.
- AC-05 **NOT MET** Owner reads before publication; lesson 2 follows the accepted plan: No lesson exists. The plan PR #14192 was closed unmerged.
- Note: A comment after the snapshot (2026-12-22 01:16 UTC) widens the scope from two lessons to at least four and keeps the era structure of the closed plan as reference.

#### [lu#14209](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14209) Kost Hordiienko biography: one fix round before acceptance (spelling, section order, Sirko link)

- Action: **keep open**. PRs: lu#14212 (open).
- Remaining: Merge PR #14212, deploy, check the live page at 390 and 1440 px and the Markdown, and record that finding 2 needs no change.
- AC-01 **NOT MET** Three findings fixed, with Sources evidence for the spelling: The old surname spelling is still in kost-hordiyenko/entry.json; the fix and evidence are in open PR #14212. The Sirko 'Next' link already leads to Hordiienko, and the section order matches the other lives.
- AC-02 **NOT MET** One cross-family review, green CI, merged: PR #14212 has approvals from gpt-6.2-sol and gemini-4-neon-high but is not merged; the merge queue dropped it after a cancelled test job.
- AC-03 **NOT MET** Live page at phone and desktop width and Markdown show the fixes: The live Markdown still has the old spelling (line 73).
- Note: Finding 2 is moot: since 01b155450f every life shows the questions first and then 'Next'. Acceptance of this page is a separate decision under #14207.

#### [lu#14210](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14210) Use the Claude holiday capacity: 2x until 4 January, limit reset by 25 December

- Action: **keep open**. PRs: none found.
- Remaining: Fix the ambient-login refusal in machinery, use the reset before 2026-12-25 07:59 UTC and record it, and keep a daily usage record until 2027-01-04.
- AC-01 **NOT MET** Both accounts carry priority work every day until 2027-01-04; idle time explained: The period runs to 2027-01-04, and no daily record exists yet; comments hold only rules and routing notes.
- AC-02 **NOT MET** Limit reset used before 2026-12-25 07:59 UTC or a decision explains why not: No use of the reset and no decision to skip it is recorded; the deadline has not passed.
- AC-03 **NOT MET** Coordinators can dispatch to the second account; refusal fixed at its source: machinery main (229d1905) still raises claude_account_ambient_conflict in agent_runtime/attempt_boundary.py:870-881, and no commit since 2026-12-20 changes it.
- Note: Time-critical. A comment after the snapshot (2026-12-22 01:11 UTC) sets the pacing target to the reset deadline. Related: machinery#3165 and machinery#3170.

#### [lu#14211](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14211) Biography list: record every removal and review all ~400 people

- Action: **keep open**. PRs: lu#14192 (closed), lu#14218 (open).
- Remaining: List the earlier removals and the reason for each; re-check the tiers in PR #14218 as recorded on 2026-12-22; get approval of the list and its flags; merge it as the working list.
- AC-01 **NOT MET** Every removed person listed with date and reason: The body names 5 people retired on 2026-12-18 (as in site/src/data/bio/retired.mjs) without a reason each; the earlier removal of about 10 is still not listed.
- AC-02 **NOT MET** Every remaining person reviewed and the result presented for approval: A second opinion on all 410 people is in open held PR #14218, not on main, and no approval is recorded.
- AC-03 **NOT MET** Approved list replaces the plan v2 decision table: Plan PR #14192 was closed unmerged, but no approved list exists on main.
- Note: site/src/data/bio/people.json has 395 entries. PR #14218 is approved by gemini-4-neon-high; a comment after the snapshot asks for a re-check of priority 2 and 3 lives first. The approval at the end is an owner decision.

#### [lu#14213](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14213) Opus 5.6 test write: the Olha biography as a readable draft

- Action: **keep open**. PRs: lu#14215 (open), lu#14217 (open).
- Remaining: Re-check the fixes and additions in PR #14215, run the recorded blind comparison with PR #14217 both ways round, present the readable draft, and record the writer decision here.
- AC-01 **NOT MET** Complete draft with a source note on every paragraph: Not on main. Open held PR #14215 holds a 72-paragraph draft with sources (plans/bio-drafts/olha/).
- AC-02 **NOT MET** Independent fact check of every factual sentence outside the Anthropic family: PR #14215 records a gpt-6.2-sol check of 266 sentences (50 findings: 49 fixed, 1 partly), but says the fixes and later additions, including paragraph 71, have not been read independently.
- AC-03 **NOT MET** Readable page presented and the writer decision recorded here: No page link, comparison verdict or decision is in the issue.
- Note: The second draft (PR #14217, by gpt-6.3-astra) is approved on its third review round. The final writer choice is an owner decision after the comparison.

#### [lu#14216](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14216) Accepted means frozen: remove the post-publication review loop from the biography procedure

- Action: **keep open**. PRs: lu#14201 (closed), lu#14202 (closed), lu#14204 (closed), lu#14206 (closed), lu#14208 (closed).
- Remaining: Rewrite the 'Independent reader review after publication' section to one review before acceptance plus decided factual fixes only, and add the freeze rule where dispatch briefs are written.
- AC-01 **NOT MET** Procedure runs the outside reader review once, before acceptance: docs/bio-epic/how-history-and-biographies-were-made.md on main still says to review 'every time a biography goes live or changes live' and puts findings in the next fix PR.
- AC-02 **MET** The five held rework PRs closed with a reason: PRs #14201, #14202, #14204, #14206 and #14208 are closed unmerged (2026-12-21 23:48-23:49 UTC), each with a comment citing this freeze rule.
- AC-03 **NOT MET** No dispatch targets an accepted life without a recorded decision: No guard or written rule on main: git grep finds no accepted-means-frozen rule in docs, scripts or agent files, and the procedure still asks for rework.
- Note: Part of machinery#3170. Merged PRs #14176 and #14198 added the review loop that this issue removes.

#### [lu#14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219) Run the Ukrainian language checks in CI on every content change

- Action: **keep open**. PRs: none found.
- Remaining: Add the CI job on a runner with the Sources database, the missing deterministic checks with seeded-defect tests, and trim the review briefs.
- AC-01 **NOT MET** CI job runs check_text on changed Ukrainian text and fails on firm findings: No workflow calls it: git grep for check_text in .github, scripts/ci and site/package.json finds only unit-test selection entries.
- AC-02 **NOT MET** Added checks: name registry, quotes, stress format, banned sources, immersion band: The biography series test covers quotes, apostrophes and glossary stress only. No name registry, citation check for banned sources or CI immersion-band check exists.
- AC-03 **NOT MET** Each check has a seeded-defect test: True for the existing biography checks, but the CI job and the missing checks do not exist yet.
- AC-04 **NOT MET** Model review briefs drop the items CI covers: No brief on main mentions such a CI job.
- Note: Opened 12 minutes before the snapshot. scripts/verification/check_text.py exists and is the base for the job. The Hordiienko spelling fix (PR #14212) is the case that motivated it.

### machinery-infra (32, private repository: numbers only)

| Issue | MET | NOT MET | UNKNOWN | Action |
| --- | ---: | ---: | ---: | --- |
| [infra#720](https://github.com/agentic-machinery/machinery-infra/issues/720) | 0 | 6 | 0 | keep open |
| [infra#973](https://github.com/agentic-machinery/machinery-infra/issues/973) | 2 | 14 | 0 | keep open |
| [infra#974](https://github.com/agentic-machinery/machinery-infra/issues/974) | 4 | 10 | 0 | keep open |
| [infra#975](https://github.com/agentic-machinery/machinery-infra/issues/975) | 0 | 11 | 0 | keep open |
| [infra#1558](https://github.com/agentic-machinery/machinery-infra/issues/1558) | 0 | 4 | 0 | keep open |
| [infra#1559](https://github.com/agentic-machinery/machinery-infra/issues/1559) | 0 | 3 | 0 | keep open |
| [infra#1563](https://github.com/agentic-machinery/machinery-infra/issues/1563) | 0 | 2 | 1 | keep open |
| [infra#1564](https://github.com/agentic-machinery/machinery-infra/issues/1564) | 0 | 3 | 0 | keep open |
| [infra#1637](https://github.com/agentic-machinery/machinery-infra/issues/1637) | 0 | 4 | 0 | keep open |
| [infra#1652](https://github.com/agentic-machinery/machinery-infra/issues/1652) | 3 | 1 | 0 | keep open |
| [infra#1699](https://github.com/agentic-machinery/machinery-infra/issues/1699) | 1 | 1 | 0 | keep open |
| [infra#1800](https://github.com/agentic-machinery/machinery-infra/issues/1800) | 0 | 4 | 0 | keep open |
| [infra#1868](https://github.com/agentic-machinery/machinery-infra/issues/1868) | 0 | 2 | 0 | keep open |
| [infra#2035](https://github.com/agentic-machinery/machinery-infra/issues/2035) | 0 | 3 | 0 | keep open |
| [infra#2081](https://github.com/agentic-machinery/machinery-infra/issues/2081) | 0 | 2 | 0 | keep open |
| [infra#2138](https://github.com/agentic-machinery/machinery-infra/issues/2138) | 0 | 4 | 0 | keep open |
| [infra#2143](https://github.com/agentic-machinery/machinery-infra/issues/2143) | 0 | 4 | 0 | keep open |
| [infra#2149](https://github.com/agentic-machinery/machinery-infra/issues/2149) | 0 | 6 | 0 | keep open |
| [infra#2150](https://github.com/agentic-machinery/machinery-infra/issues/2150) | 0 | 4 | 0 | keep open |
| [infra#2151](https://github.com/agentic-machinery/machinery-infra/issues/2151) | 0 | 5 | 0 | keep open |
| [infra#2154](https://github.com/agentic-machinery/machinery-infra/issues/2154) | 1 | 3 | 0 | keep open |
| [infra#2157](https://github.com/agentic-machinery/machinery-infra/issues/2157) | 0 | 4 | 0 | keep open |
| [infra#2184](https://github.com/agentic-machinery/machinery-infra/issues/2184) | 1 | 3 | 1 | keep open |
| [infra#2201](https://github.com/agentic-machinery/machinery-infra/issues/2201) | 0 | 3 | 0 | keep open |
| [infra#2225](https://github.com/agentic-machinery/machinery-infra/issues/2225) | 2 | 3 | 0 | keep open |
| [infra#2240](https://github.com/agentic-machinery/machinery-infra/issues/2240) | 0 | 5 | 0 | keep open |
| [infra#2256](https://github.com/agentic-machinery/machinery-infra/issues/2256) | 0 | 4 | 0 | keep open |
| [infra#2266](https://github.com/agentic-machinery/machinery-infra/issues/2266) | 0 | 2 | 0 | keep open |
| [infra#2278](https://github.com/agentic-machinery/machinery-infra/issues/2278) | 0 | 3 | 0 | keep open |
| [infra#2281](https://github.com/agentic-machinery/machinery-infra/issues/2281) | 0 | 5 | 0 | keep open |
| [infra#2292](https://github.com/agentic-machinery/machinery-infra/issues/2292) | 0 | 3 | 0 | keep open |
| [infra#2293](https://github.com/agentic-machinery/machinery-infra/issues/2293) | 0 | 3 | 0 | keep open |

## 8. Closed correctly (671)

Criteria are MET unless marked. A marked one was superseded, moved or immaterial; the note says which.

### machinery (366)

- [machinery#1454](https://github.com/agentic-machinery/machinery/issues/1454) Typed refusals for malformed repository and PR input in machinery readers. PRs: machinery#1457 (closed), machinery#1461 (closed), machinery#1466 (merged), machinery#1469 (merged).
  - AC-01: fleet_repos.py:342, target_resolution.py:109-121, closeout_cli.py:232 and 495, _gemini_review.py:170; tests/test_fleet_repos.py:765, tests/review/test_review_target_resolution.py:540.
  - AC-02: #1466 f13f4caf Opus -&gt; 25cbd50e; #1469 e88e316e GPT Sol -&gt; 7cf775e8: each APPROVED at head, CI Gate green, queue-merged, branch gone.
  - Note: Leftover worktree-cleanup site fixed by 078e5e60 (#1490). Newer code outside this census has unbounded issue-number captures: session_streams_router.py:63 and coordinator_watch.py:83.
- [machinery#1659](https://github.com/agentic-machinery/machinery/issues/1659) Driving turns: refuse a non-anchor stream so two drivers cannot share a lane. PRs: machinery#2891 (merged).
  - AC-01: lu_machinery/dispatcher/environment.py:106-108 returns orchestrator_stream_not_anchor; tests/dispatcher/test_environment.py:55 loops over all registry epics.
  - AC-02: PR #2891: APPROVED by Gemini Neon at head b960e646, CI Gate success on that head, merged through the queue as 4963ccc9, PR branch gone.
- [machinery#1660](https://github.com/agentic-machinery/machinery/issues/1660) Monitor Overview: one honest "as of" time and no implementation jargon. PRs: machinery#1673 (merged).
  - AC-01: lu_machinery/api/git_hygiene_router.py:1337-1340 (120 s cache, 210 s bound); periodic refresh at :1984 started from main.py:251.
  - AC-02: index.html:1306-1315 shows one header time, "Brief HH:MM (N min old)", since 5c73162c (#2834).
  - AC-03: No "pin" text or column left in index.html on main.
  - AC-04: prChips in machinery.js:1034-1057 writes open and queued counts with their age.
  - AC-05 **UNKNOWN** Re-verified on the installed release after 0.1.84: No readback is recorded. Opening the Overview on the installed release and reading the header time would settle it.
  - AC-06: PR #1673: APPROVED by Opus at head 0df77972, CI Gate success on that head, merged through the queue as 1cf45ca2, PR branch gone.
  - Note: AC-05 is immaterial now: 5c73162c (#2834) rebuilt the Overview page, so a 0.1.84 check would describe a page that no longer exists.
- [machinery#1661](https://github.com/agentic-machinery/machinery/issues/1661) Monitor: unavailable panels say why and offer Retry; PR page hides empty repos and summarizes private PRs. PRs: machinery#1899 (merged).
  - AC-01: journal.html:36 keeps filters hidden without data; :257-269 shows the reason and a Retry button (298cbde0).
  - AC-02: renderPrs in pull-requests.html (from :163) returns nothing for a repository whose open total is 0.
  - AC-03: renderPrs (pull-requests.html:212) shows a CI and review mix instead of rows; PR #1899 body records checks at 1366 and 390 px.
  - AC-04: PR #1899: APPROVED by Opus at head aba4b717, CI Gate success on that head, merged through the queue as 298cbde0, PR branch gone.
- [machinery#1662](https://github.com/agentic-machinery/machinery/issues/1662) Monitor polish: header touch targets, ages in minutes, favicon, API explorer version label. PRs: machinery#2097 (merged).
  - AC-01 **NOT MET** Header buttons at least 32-44 px on the small breakpoint: #2097 made them 44 px, but 95aa2bc3 (#2848) deliberately cut them to 24 px at 640 px and below, citing WCAG 2.2 AA (machinery.css:1381-1385). Superseded.
  - AC-02: plainAge in machinery.js:725 is the shared formatter. Small exception: index.html:1312 shows "N s ago" under one minute.
  - AC-03: lu_machinery/api/main.py:1586-1589 returns 204.
  - AC-04: lu_machinery/api/main.py:2697-2707 takes the version from the release; no operator page links to the docs.
  - AC-05 **UNKNOWN** Checked on the running page after the next release install: No readback is recorded. Opening the installed page at 390 px width would settle it.
  - AC-06: PR #2097: APPROVED by Gemini Neon at head a5ce569b, CI Gate success on that head, merged through the queue as c99577ba, PR branch gone.
  - Note: AC-01 was met by #2097 and later superseded on purpose by 95aa2bc3 (#2848, for #2598). AC-05 is immaterial because the header changed again after it.
- [machinery#1678](https://github.com/agentic-machinery/machinery/issues/1678) Add project display names and visibility controls to Monitor. PRs: machinery#2623 (merged).
  - AC-01: fleet_repos.py:165-204 reads the monitor name/visible block; tests/api/test_git_cleanup_router.py:42-74 and tests/api/test_milestones_router.py:46-81; 30 captures in PR #2623.
  - AC-02: PR #2623: APPROVED by Gemini Neon at head 21d31a33, CI Gate success on that head, merged through the queue as b1b06d35, PR branch gone.
  - Note: The registry values themselves are tracked in infra#1639.
- [machinery#1707](https://github.com/agentic-machinery/machinery/issues/1707) Release pause: workers hand off on a release and resume by takeover after the install. PRs: machinery#1720 (closed), machinery#1731 (merged), machinery#1765 (merged).
  - AC-01: Recorded 2026-12-02: worker handed off about 4 min after the pause with pushed head 3f9a6205 equal to its own; the takeover merged as lu#13594 (73933ddc, confirmed on GitHub).
  - AC-02: #1731 226b243b Opus -&gt; 62321587; #1765 6a9ea998 Opus -&gt; 980bab2f: each APPROVED at head, CI Gate green, queue-merged, branch gone.
  - Note: Verify asked for at least two workers; the cited rehearsal had one. A later pause on 2026-12-04 resumed six takeovers (machinery#2066). The gate is in dispatcher/cli.py:1165-1173. Follow-ups: #1920, #2069, #2078.
- [machinery#1712](https://github.com/agentic-machinery/machinery/issues/1712) Telemetry: correlate task events, metrics, logs and traces by one task identifier. PRs: machinery#1774 (merged), machinery#2127 (merged).
  - AC-01: lu_machinery/telemetry/query.py:673, 696-703, 839; tests/telemetry/test_telemetry_query.py:993 and 1033; census of 22 record types in PR #2127.
  - AC-02: #1774 0ee977eb Opus -&gt; 4183251a; #2127 55edc2c7 GPT Sol -&gt; 594cd22e: each APPROVED at head, CI Gate green, queue-merged, branch gone.
- [machinery#1735](https://github.com/agentic-machinery/machinery/issues/1735) Storage: writes to the published Sources generation change it in place instead of publishing a new one. PRs: machinery#1771 (merged), machinery#1825 (merged), machinery#1830 (merged), machinery#1840 (merged), machinery#1877 (merged), lu#13538 (merged), lu#13545 (merged).
  - AC-01: store_writer stages and publishes (generations.py:746-778); readonly_sqlite.py:680 refuses writable opens; PR #1877 body has the 28-row caller matrix.
  - AC-02: #1771, #1825, #1830, #1840 and #1877 each have APPROVED at the merged head, a green CI Gate there and a queue merge; last is e5883741 -&gt; 0e81c5de.
  - Note: Closing comment moves the remaining product pin to lu#13577 and a doc fix to #1890.
- [machinery#1746](https://github.com/agentic-machinery/machinery/issues/1746) usage: Cursor and prepaid readings go stale every Monitor refresh cycle (600 s window on a 720 s pass). PRs: machinery#1747 (merged).
  - AC-01: subscription_usage.py:320-332 uses the 810 s pass window; tests/api/test_codexbar_usage.py:1012-1017; live check recorded 2026-12-02 read Cursor as fresh at 325.7 s.
  - AC-02: PR #1747: APPROVED by Gemini Neon at head d3a050cc, CI Gate success on that head, merged through the queue as ff461f32, PR branch gone.
  - Note: The tests pin the window value itself; there is no explicit case for a reading aged between 600 and 810 s.
- [machinery#1756](https://github.com/agentic-machinery/machinery/issues/1756) review: record an outcome for every blocking verdict so first-pass failures can be explained. PRs: machinery#1972 (merged).
  - AC-01: record_cf_verdict.py:4570-4604 refuses with REVIEW_OUTCOME_REQUIRED, used at :5672 and :5901; first_pass_report.py:577-593 reports no_outcome_share.
  - AC-02: PR #1972: APPROVED by Gemini Neon at head 1768ec96, CI Gate success on that head, merged through the queue as 8d3068d4, PR branch gone.
  - Note: No live figure for the share of verdicts without an outcome is recorded; the proof is from tests.
- [machinery#1761](https://github.com/agentic-machinery/machinery/issues/1761) skills: describe the telemetry triggers query as locating CI runs, not proving trigger coverage. PRs: machinery#1956 (merged).
  - AC-01: git grep finds one citing line, agents_extensions/shared/skills/full-send/references/pr-watch.md:38; it uses the query to find runs and makes no coverage claim.
  - AC-02: PR #1956: APPROVED by Grok at head 7e13f0bc, CI Gate success on that head, merged through the queue as f47b48b4, PR branch gone.
  - Note: 4575ec07 (#2853) rewrote the skill and dropped the explicit caveat. docs/runbooks/agent-telemetry.md:51 still asks "Did CI observe the reviewer's trigger", but it is outside this issue's scope.
- [machinery#1767](https://github.com/agentic-machinery/machinery/issues/1767) dispatch: a release-pause refusal is non-overridable by --force-admission in host admission too. PRs: machinery#1809 (merged).
  - AC-01: lu_machinery/dispatcher/host_admission.py:204-214 allows(); tests/orchestration/test_release_pause.py:1227.
  - AC-02: PR #1809: APPROVED by Opus at head 350032ef, CI Gate success on that head, merged through the queue as 3f60906d, PR branch gone.
- [machinery#1772](https://github.com/agentic-machinery/machinery/issues/1772) skills: verify describes the 10 s API probe cap and the slow-route list. PRs: machinery#1946 (merged).
  - AC-01: agents_extensions/shared/skills/verify/SKILL.md:18 states both; verify_run.py:55 holds the matching limit.
  - AC-02: PR #1946: APPROVED by GPT Sol at head 2dd79e89, CI Gate success on that head, merged through the queue as e1e7d425, PR branch gone.
- [machinery#1775](https://github.com/agentic-machinery/machinery/issues/1775) storage: a live restore without a receipt verifies the generation name hash. PRs: machinery#1808 (merged).
  - AC-01: generations.py:1313 refuses with restore_generation_name_hash_mismatch; tests/storage_callers/test_generation_restore.py:316 and 336.
  - AC-02: PR #1808: APPROVED by Gemini Neon at head 1ab0d2e7, CI Gate success on that head, merged through the queue as 5a5d7633, PR branch gone.
- [machinery#1778](https://github.com/agentic-machinery/machinery/issues/1778) Product entry points refuse to run from dispatch worktrees on a bound host (StateRootError). PRs: machinery#1779 (merged), lu#13676 (merged).
  - AC-01: PR #1779 body shows pack-verify exit 0 from a worktree and an unregistered path refused; tests/host_context/test_host_context.py:135; follow-up lu#13676 (97b3f982).
  - AC-02: PR #1779: APPROVED by Gemini Neon at head 0ef41fe9, CI Gate success on that head, merged through the queue as d6f2ad1c, PR branch gone.
  - Note: The PR shows pack-verify and plan-validate output; plan-manifest itself is not shown.
- [machinery#1789](https://github.com/agentic-machinery/machinery/issues/1789) Stalled-work check: gone refs of settled tasks are not errors. PRs: machinery#1790 (merged), machinery#1891 (merged).
  - AC-01: PR #1891 body records zero errors across 10,331 record reads while an unreadable checkout still errors; code at stalled_work.py:671.
  - AC-02: #1790 01da6c5a Opus -&gt; 0a59b887; #1891 e46cf36d Gemini Neon -&gt; 61280b9b: each APPROVED at head, CI Gate green, queue-merged, branch gone.
- [machinery#1791](https://github.com/agentic-machinery/machinery/issues/1791) Test-slot launcher: commands under it cannot start their own sandbox (blocks release cut). PRs: machinery#1792 (merged).
  - AC-01: PR #1792 body: probe exits 1 on base and 0 on head; regression test tests/common/test_test_slots.py:967 is still on main.
  - AC-02: PR #1792: APPROVED by Grok at head 673435e8, CI Gate success on that head, merged through the queue as 8dfc4d85, PR branch gone.
- [machinery#1793](https://github.com/agentic-machinery/machinery/issues/1793) Projects page: find and fix what is wrong or misleading. PRs: machinery#1794 (merged).
  - AC-01: PR #1794 body has the ranked defect list and same-data renders; the fixes are still in projects.html:630-632 and 770-782.
  - AC-02: PR #1794: APPROVED by Gemini Neon at head ecd7c2b6, CI Gate success on that head, merged through the queue as d1e9728b, PR branch gone.
  - Note: The screenshots are private; the PR records their hashes.
- [machinery#1797](https://github.com/agentic-machinery/machinery/issues/1797) Monitor Milestones and Overview pages show known counts instead of "unknown". PRs: machinery#1799 (merged).
  - AC-01: PR #1799 body has before/after text. milestones.html was retired by b6efbb00 (#2545); projects.html:630-632 and 1276-1305 keep exact and "at least N" counts.
  - AC-02: PR #1799: APPROVED by GPT Sol at head 252df551, CI Gate success on that head, merged through the queue as 137a0236, PR branch gone.
- [machinery#1798](https://github.com/agentic-machinery/machinery/issues/1798) Reviewer resolver selects a seat with 0% allowance left. PRs: machinery#1804 (merged).
  - AC-01: lu_machinery/review/capacity.py:34-52 and 114-125; tests/review/test_review_capacity_rule.py:84; PR #1804 live probe excluded Grok at 0% and picked Neon.
  - AC-02: PR #1804: APPROVED by Opus at head e95f64c9, CI Gate success on that head, merged through the queue as c2bbfece, PR branch gone.
- [machinery#1801](https://github.com/agentic-machinery/machinery/issues/1801) CTO skill: six one-line practices from recorded CTO mistakes. PRs: machinery#1803 (merged).
  - AC-01: All six on main: recipes.md:379-380 and 403-405, decisions.md:32-33, cycle.md:23-25; the brief and redeploy ones moved to routing-and-dispatch.md:180-182 and 205-208.
  - AC-02: PR #1803: APPROVED by Gemini Neon at head 61c26414, CI Gate success on that head, merged through the queue as a98852aa, PR branch gone.
  - Note: d6910dce (#2794) moved two practices to the drive-epic skill. b8425f42 replaced the inbox watcher wording with seat-wait.
- [machinery#1802](https://github.com/agentic-machinery/machinery/issues/1802) Monitor Milestones page puts Top blockers and Ready now first. PRs: machinery#1805 (merged).
  - AC-01: PR #1805 body shows before/after order. milestones.html was retired by b6efbb00 (#2545); projects.html:70-84 now lists named projects, then Top blockers, then Ready to start.
  - AC-02: PR #1805: APPROVED by Opus at head 8ee97e12, CI Gate success on that head, merged through the queue as f3e9d2d4, PR branch gone.
  - Note: The page order was changed later on purpose by 4ac4faa5 (#2828), which puts named projects first.
- [machinery#1806](https://github.com/agentic-machinery/machinery/issues/1806) Release cut refuses at preflight when a required canary provider has no allowance. PRs: machinery#1807 (merged).
  - AC-01: release_cut.py:2394-2465 canary_allowance_refusal, called in preflight at :2921-2936; docs/release.md:556 describes it; tests in PR #1807.
  - AC-02: PR #1807: APPROVED by Gemini Neon at head f9143943, CI Gate success on that head, merged through the queue as cf93ecc1, PR branch gone.
- [machinery#1812](https://github.com/agentic-machinery/machinery/issues/1812) A worker can read its bound review attempt result through dispatch wait --reply. PRs: machinery#1815 (merged).
  - AC-01: lu_machinery/dispatcher/worker.py:4739 and 4837-4870; tests/dispatcher/test_task_store_records.py:497 and 507.
  - AC-02: PR #1815: APPROVED by Gemini Neon at head 954be4aa, CI Gate success on that head, merged through the queue as 31acc6ce, PR branch gone.
- [machinery#1818](https://github.com/agentic-machinery/machinery/issues/1818) Release cut runs the contract canary before publishing. PRs: machinery#2092 (merged).
  - AC-01: release_cut.py:5124-5150 joins the canary and raises on any non-pass before cut.publish; tests/test_release_cut.py:2304; docs/release.md steps 7-9.
  - AC-02: PR #2092: APPROVED by Gemini Neon at head 5e8f1bfd, CI Gate success on that head, merged through the queue as 1b87af87, PR branch gone.
- [machinery#1819](https://github.com/agentic-machinery/machinery/issues/1819) Stalled-work check reports a corrupt ref instead of treating it as absent. PRs: machinery#1820 (merged).
  - AC-01: stalled_work.py:234 and 649-653 emit a broken_ref row; tests/orchestration/test_stalled_work.py:465 and 405.
  - AC-02: PR #1820: APPROVED by Gemini Neon at head b192d79c, CI Gate success on that head, merged through the queue as 84b5b95a, PR branch gone.
- [machinery#1822](https://github.com/agentic-machinery/machinery/issues/1822) pytest dispatch-cap plugin resolves the root on a registered product interpreter. PRs: machinery#1823 (merged).
  - AC-01: lu_machinery/ci/pytest_dispatch_cap.py:119-134; tests/ci/test_pytest_dispatch_cap.py:29-30; census in PR #1823.
  - AC-02: PR #1823: APPROVED by Opus at head cb357155, CI Gate success on that head, merged through the queue as 25487f2d, PR branch gone.
- [machinery#1827](https://github.com/agentic-machinery/machinery/issues/1827) Dependency audit fails every PR: cross-spawn 7.0.6 in package-lock.json (GHSA-ghv9-86vm-4v8m). PRs: machinery#1828 (merged).
  - AC-01: package-lock.json:1489-1490 has cross-spawn 7.1.2; #1828 changed only that entry and records "found 0 vulnerabilities"; audit step at ci-gate.yml:956.
  - AC-02: PR #1828: APPROVED by GPT Sol at head d028116d, CI Gate success on that head, merged through the queue as 0fb99048, PR branch gone.
- [machinery#1829](https://github.com/agentic-machinery/machinery/issues/1829) Monitor API slow-request warnings mean real slowness (no sweep or planned-wait noise). PRs: machinery#1831 (merged).
  - AC-01: resilience.py:34-39 and 144-200; verify_run.py:193-197 marks sweeps; state_helpers.py:649 planned_wait; tests/api/test_slow_request_logging.py:40 and 77.
  - AC-02: PR #1831: APPROVED by Gemini Neon at head 36fc2a25, CI Gate success on that head, merged through the queue as df02d4f7, PR branch gone.
  - Note: The caller-bound warning no longer exists: 0240cc70 (#2841) removed work_router.py.
- [machinery#1832](https://github.com/agentic-machinery/machinery/issues/1832) Fleet Comms: another seat’s claim sweep applies its attempt budget to other recipients’ deliveries. PRs: machinery#1833 (merged).
  - AC-01: lu_machinery/fleet_comms/authority.py:1639, 1941 and 2700-2788 use the stored max_attempts; tests/fleet_comms/test_delivery_cli.py:614.
  - AC-02: PR #1833: APPROVED by Gemini Neon at head ea724077, CI Gate success on that head, merged through the queue as 7a8c5612, PR branch gone.
- [machinery#1834](https://github.com/agentic-machinery/machinery/issues/1834) Review recorder: workers run the worktree copy instead of the installed release. PRs: machinery#1836 (merged).
  - AC-01: Every full record_cf_verdict command in skills and runbooks uses -I, e.g. review-loop/SKILL.md:61; PR #1836 body shows the module path loaded with and without -I.
  - AC-02: PR #1836: APPROVED by Grok at head ffe73002, CI Gate success on that head, merged through the queue as 1a2d566f, PR branch gone.
- [machinery#1835](https://github.com/agentic-machinery/machinery/issues/1835) Storage rule: Sources generation section still describes WAL-only generations. PRs: machinery#1837 (merged).
  - AC-01: agents_extensions/shared/rules/storage-topology.md, Sources generations section, matches generations.py (writer lock, DELETE sealing, legacy WAL refusal, rebaseline :1712, publish :1864).
  - AC-02: PR #1837: APPROVED by Grok at head 94276d26, CI Gate success on that head, merged through the queue as d2dcf210, PR branch gone.
- [machinery#1838](https://github.com/agentic-machinery/machinery/issues/1838) verify_run: Sources area checks the store generation selection, not only the server. PRs: machinery#1839 (merged).
  - AC-01: verify_run.py:486-496 calls generations.verify_selection (:465); tests/ops/test_verify_run.py:263-367 checks each broken state, its reason and the time budget.
  - AC-02: PR #1839: APPROVED by Grok at head 37568f53, CI Gate success on that head, merged through the queue as 95670c6c, PR branch gone.
- [machinery#1842](https://github.com/agentic-machinery/machinery/issues/1842) Tests: test_timeout_kills_process_group fails when the killed grandchild is briefly a zombie. PRs: machinery#1843 (merged).
  - AC-01: tests/storage_callers/test_generation_restore.py:1005 and 1109; PR #1843 body records the scratch mutation that makes the test fail.
  - AC-02: PR #1843: APPROVED by Grok at head f8c2f1ad, CI Gate success on that head, merged through the queue as 1d035c1a, PR branch gone.
- [machinery#1844](https://github.com/agentic-machinery/machinery/issues/1844) stalled-work: settled tasks with removed Git evidence log an error every run. PRs: machinery#1845 (merged).
  - AC-01: stalled_work.py:611-613, 677 and 776-777 separate the two cases; :1018-1023 reports unknown once; tests/orchestration/test_stalled_work.py:425.
  - AC-02: PR #1845: APPROVED by Grok at head b822bc2c, CI Gate success on that head, merged through the queue as 065b2ba2, PR branch gone.
- [machinery#1846](https://github.com/agentic-machinery/machinery/issues/1846) Tests: test_acpx_pilot asserts a cancelled child is gone before it is reaped (zombie race). PRs: machinery#1849 (merged).
  - AC-01: tests/agent_runtime/test_acpx_pilot.py:634 and 711-714; PR #1849 body records the scratch mutation that makes the test fail.
  - AC-02: PR #1849: APPROVED by Opus at head 32bd4c33, CI Gate success on that head, merged through the queue as 0386efbf, PR branch gone.
- [machinery#1847](https://github.com/agentic-machinery/machinery/issues/1847) Docs: Sources generation docstrings still describe pre-M3 in-place locked writes. PRs: machinery#1848 (merged).
  - AC-01: generations.py:1-56 describes staged publishing. Comparing the parsed code of both files before and after 4dd10325, without docstrings, shows no difference.
  - AC-02: PR #1848: APPROVED by Grok at head 39f76393, CI Gate success on that head, merged through the queue as 4dd10325, PR branch gone.
- [machinery#1850](https://github.com/agentic-machinery/machinery/issues/1850) full-send: tick the card's AC boxes before enqueue (Closes auto-closes them unticked). PRs: machinery#1851 (merged).
  - AC-01: agents_extensions/shared/skills/full-send/SKILL.md:66-67, step 8: "First tick each acceptance criterion, with its evidence, on the card the PR closes".
  - AC-02: PR #1851: APPROVED by Grok at head 6b4f5605, CI Gate success on that head, merged through the queue as b6015235, PR branch gone.
- [machinery#1853](https://github.com/agentic-machinery/machinery/issues/1853) release_cut: tag push refuses on already-public history when main moves during the cut. PRs: machinery#1854 (merged).
  - AC-01: release_cut.py:3114, 3284 and 4954 call fetch_public_main right before the three pushes; tests/test_release_cut.py:983.
  - AC-02: PR #1854: APPROVED by Grok at head f6b92b8b, CI Gate success on that head, merged through the queue as 390f4d33, PR branch gone.
- [machinery#1855](https://github.com/agentic-machinery/machinery/issues/1855) Storage docstrings still name the removed scripts.storage paths. PRs: machinery#1858 (merged).
  - AC-01: git grep -E 'scripts[./]storage' -- lu_machinery/storage prints nothing; storage/__init__.py:6 and topology.py:800 name lu_machinery.storage paths that exist (16d7a7f4).
  - AC-02: #1858: recorded exact-head APPROVE by gpt-6.2-sol on b1980c76; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: Other files naming the old path were left to the parent epic by the closing comment.
- [machinery#1856](https://github.com/agentic-machinery/machinery/issues/1856) CTO skill: read the orders already sent to a task before answering its decision request. PRs: machinery#1857 (merged), machinery#1862 (merged).
  - AC-01: cto/references/cycle.md step 1 points to the inbox recipe; recipes.md 'Before deciding a worker's request, use fleet_comms fleet exchange'. Sample runs in PR #1857.
  - AC-01b: recipes.md:142-144 requires reading all of delivery.body; :171 'Acknowledge only that applied delivery'; :183 'Never acknowledge a batch'.
  - AC-01c: cycle.md step 7: 'add proof before marking done', 'Check each exit code', P0001 = refused transition; the lu-driver-state evidence example now sits in learning.md:21 and :68.
  - AC-02: #1857 approved by gemini-4-neon-high at 5f0593bd, #1862 by gemini-4-neon-high at a5b06fc4; CI Gate SUCCESS on both heads; both merged, branches gone.
  - Note: The skill text was later reorganised; the rules hold but the inbox detail and evidence example moved from cycle.md to recipes.md and learning.md.
- [machinery#1859](https://github.com/agentic-machinery/machinery/issues/1859) tmp sweep: settled-task scratch in the host temp root is never reclaimed (process probe incomplete). PRs: machinery#1860 (merged), machinery#1950 (merged), machinery#1992 (merged), machinery#2074 (merged).
  - AC-01: Recorded evidence: PR #2074 body and issue: dry run process_probe_complete=true, 936,083,456 bytes in 4 settled dirs, 0 live tasks. Code: tmp_sweep.py:2110; fixes 45be3cc1, 0ffa6980, 9117d002.
  - AC-02: docs/runbooks/tmp-retention.md:75-97 'Persistent temp ownership' table lists every class and says where no reaper exists; ownerless classes were reported to the CTO.
  - AC-03: #2074: recorded exact-head APPROVE by gpt-6.2-sol on 1b9050e5; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: Socket/FIFO trees outside a recorded task_scratch stay deliberately held (fail closed) and are documented.
- [machinery#1861](https://github.com/agentic-machinery/machinery/issues/1861) release_cut: product tests that need Git history fail on the shallow product clone. PRs: machinery#1863 (merged).
  - AC-01: release_cut.py:3525-3529 unshallows only when _needs_product_history is true; clone stays --depth 1 (:2857). Test tests/test_release_cut.py:1585 (df7ec1de).
  - AC-02: #1863: recorded exact-head APPROVE by claude-opus-5-5 on 49d22d1e; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: Boxes were left unticked; the closing comment records closeout exit 0.
- [machinery#1865](https://github.com/agentic-machinery/machinery/issues/1865) Release 0.1.90: record the release and start 0.1.91. PRs: machinery#1864 (merged).
  - AC-01: f92b1a3c on main; CHANGELOG.md:1138 has '[0.1.90] - 2026-12-01' and :1110 the following 0.1.91 entry.
  - AC-02: #1864: recorded exact-head APPROVE by grok-4.7 on d3cc7973; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1866](https://github.com/agentic-machinery/machinery/issues/1866) review: an accepted attempt after a retry grant clears the review-failure stop. PRs: machinery#1869 (merged), lu#13565 (merged).
  - AC-01: findings_db.py:699-727 clears the stop only while every later budgeted attempt is APPROVE/REVISE with no failure; tests/review/test_findings_db.py:522 and :550 cover all four cases.
  - AC-02: #1869: APPROVE by gpt-6.2-sol on 976e4101, CI Gate SUCCESS, merged 87848970; git tag --contains shows v0.1.91; head branch gone.
  - Note: No closing comment or closeout receipt on the issue; landing was checked from the PR, the tag and the removed branch.
- [machinery#1867](https://github.com/agentic-machinery/machinery/issues/1867) review: Ukrainian verdict recorder accepts correctly copied JSON-fragment excerpts. PRs: machinery#1870 (closed), machinery#1874 (merged), machinery#1932 (merged).
  - AC-01: ukrainian.md:62-77 defines the quoting rule; review_contract.py:1645 _ClaimMatcher enforces it; accepted and refused cases at tests/test_record_cf_verdict.py:4696 and :4731 (f420e8ad).
  - AC-02: #1874: APPROVE by grok-4.7 on 3f6c78a1, CI Gate SUCCESS, merged f420e8ad, in v0.1.91; closing comment records closeout exit 0.
- [machinery#1871](https://github.com/agentic-machinery/machinery/issues/1871) tmp sweep: hourly run holds a CPU core and gigabytes of memory for most of the hour. PRs: machinery#1875 (closed), machinery#1883 (merged).
  - AC-01: Recorded evidence, PR #1883: 50 CPU-s and 153 MiB versus 376 CPU-s and 2.61 GiB; classify parity 0 mismatches on 20,119 entries. Code c0cf55f2 is still in tmp_sweep.py.
  - AC-02: #1883: recorded exact-head APPROVE by gemini-4-neon-high on 8c7bb6bc; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: The closing comment left one follow-up reading (an hourly apply run after the next release) with the CTO; it is not an acceptance criterion.
- [machinery#1872](https://github.com/agentic-machinery/machinery/issues/1872) AGY saved-step export keeps the 68-byte metadata header the transcript strips. PRs: machinery#1873 (merged).
  - AC-01: agy.py:3446 _SAVED_STEP_HEADER_RE; tests/dispatcher/test_agy_readonly_inputs.py:609-630 covers header-bearing and header-free files; 173/173 real bodies byte-equal (PR #1873).
  - AC-02: #1873: recorded exact-head APPROVE by grok-4.7 on 4f1a3e3e; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: The test file named in the card does not exist; the CTO granted the existing dispatcher test instead.
- [machinery#1876](https://github.com/agentic-machinery/machinery/issues/1876) Dispatch status: a running worker's last output time never advances. PRs: machinery#1879 (merged).
  - AC-01: dispatcher/store.py:377 output_reporter writes at most once per interval and only on new output; runner.py:1699 uses it for bound runs; test tests/dispatcher/test_core.py:1281 (45229731).
  - AC-02: #1879: recorded exact-head APPROVE by grok-4.7 on 3f54d206; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1878](https://github.com/agentic-machinery/machinery/issues/1878) Usage pools: one deadline-aware target per pool, read by routing and alerts. PRs: machinery#1882 (merged), machinery#1937 (merged).
  - AC-01: api/subscriptions.py:713 target reasons and :811-850 _pool_target; read at state_router.py:1042, reviewer_resolver.py:1023, capacity.py:84-92; cases in tests/api/test_routing_budget.py:633-640.
  - AC-02 **NOT MET** Early-exhausting planned pool gets overflow verdict and no spend prompt: Superseded: #1937 (d5f1623e, #1936) removed the overflow verdict so pools with headroom keep spend; subscriptions.py:714 has no overflow. The fact stays as runs_out_before_target (:1752).
  - AC-03: #1882: recorded exact-head APPROVE by gemini-4-neon-high on 37315128; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: AC-02 was met at landing (c5da122d) and deliberately reversed the next day by #1937, so this is not a gap.
- [machinery#1881](https://github.com/agentic-machinery/machinery/issues/1881) Monitor: make the model statistics page readable for people. PRs: machinery#1884 (merged).
  - AC-01: PR #1884 has a 23-row audit table; on main model-stats.html:178 'At a glance', question titles, class=answer lines and axis-title labels (:778, :1114) remain after later redesigns.
  - AC-02: #1884: recorded exact-head APPROVE by grok-4.7 on 4dc10ea1; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: Immaterial gap: screenshots were kept private and only their hashes are in the PR.
- [machinery#1886](https://github.com/agentic-machinery/machinery/issues/1886) Routing: in-process Codex b routing facts read the published pool target. PRs: machinery#1889 (merged).
  - AC-01: state_router.py:2277-2279 applies _apply_pool_pace before _attach_routing_facts for codex:b; tests/api/test_routing_consumer_agreement.py:494 (2681e1f1).
  - AC-02: #1889: recorded exact-head APPROVE by gemini-4-neon-high on 2fd12435; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1887](https://github.com/agentic-machinery/machinery/issues/1887) Review receipts: the receipt CLI and the lifecycle ledger agree on comment URLs. PRs: machinery#1888 (merged).
  - AC-01: closeout_cli.py:994 records each comment's html_url; 8e74f474 added a CLI-receipt-to-ledger round trip in tests/test_verify_review.py; task_lifecycle.py:1878 accepts only the subject repo's comment URLs.
  - AC-02: #1888: recorded exact-head APPROVE by claude-opus-5-5 on edcfc48b; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1890](https://github.com/agentic-machinery/machinery/issues/1890) Storage rules doc: state the alias and foreign-store refusals. PRs: machinery#1892 (merged).
  - AC-01: rules/storage-topology.md:263-283 (items 7 and 8) name store_alias and candidate_is_store_file; the same codes exist in storage/generations.py, topology.py and wal_permissions.py.
  - AC-02: #1892: recorded exact-head APPROVE by grok-4.7 on ff1dbd73; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1893](https://github.com/agentic-machinery/machinery/issues/1893) Reviewer resolver: a lane reporting need_login breaks reviewer resolution. PRs: machinery#1896 (merged).
  - AC-01: reviewer_resolver.py:964 maps need_login to unhealthy and :980 still raises on unknown tokens; tests/review/test_review_capacity_rule.py:313; the 17-value table is in PR #1896.
  - AC-02: #1896: recorded exact-head APPROVE by claude-opus-5-5 on f0bd8f4d; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: Nine enum tokens (ok, fresh, stale and others) still raise; the PR table shows they are never placed in agents.&lt;route&gt;.status.
- [machinery#1894](https://github.com/agentic-machinery/machinery/issues/1894) CTO recipes: stage review inputs from the artifacts the current receipt binds. PRs: machinery#1895 (merged).
  - AC-01: recipes.md:366-368 tells the seat to stage from the current receipt, compare sha256 and never reuse an old staging directory (2e6d2681). The deploy check cannot run in this repo; CI was green.
  - AC-02: #1895: recorded exact-head APPROVE by gemini-4-neon-high on b8549196; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1898](https://github.com/agentic-machinery/machinery/issues/1898) Usage: meter the OpenAI API-credit route and alert before it runs out. PRs: machinery#1900 (merged).
  - AC-01: prepaid_status.py codex_api_credit_estimate with a dated price table (:27-36); alert at subscription_usage.py:2425; tests/api/test_routing_budget_endpoint.py:1696-1774; local Monitor run in PR #1900.
  - AC-02: #1900: recorded exact-head APPROVE by claude-opus-5-5 on 63c6d229; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1904](https://github.com/agentic-machinery/machinery/issues/1904) review: Grok 4.7 verdicts lost to the reply contract (trailing text after the JSON object). PRs: machinery#1910 (merged), machinery#2155 (merged).
  - AC-01: Recorded evidence, PR #1910: six strict refusals reproduced; the held-out Grok review settled first time with one bare APPROVE object (sha256 dd312fd5), no correction pass.
  - AC-02: #1910: recorded exact-head APPROVE by claude-opus-5-5 on 39d9a3a2; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: The launch text from 55144ce4 was later removed by 4c68a92d (#2155), when Grok moved from Cursor to its own CLI. Follow-up #1933 reported the same symptom again and was closed not planned because the Cursor Grok seat is gone.
- [machinery#1905](https://github.com/agentic-machinery/machinery/issues/1905) Monitor API: report unknown git state as unknown, bound the collected_at skew, use the framework body-size limit. PRs: machinery#1914 (merged).
  - AC-01: project_state_collect.py:369-374 returns no document when the primary state or worktree count is unknown; tests/api/test_project_state.py:463 (b9c751c3).
  - AC-02: project_state_store.py:16-21 sets COLLECTED_AT_FUTURE_TOLERANCE_S = 0 with the reason; tests/api/test_project_state.py:441.
  - AC-03: Closed with the evidence the AC allows: PR #1914 records that the locked framework versions give no equivalent JSON 413; the custom limit remains (api/main.py:2572).
  - AC-04: #1914: recorded exact-head APPROVE by gemini-4-neon-high on 637efc3c; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1906](https://github.com/agentic-machinery/machinery/issues/1906) review: Ukrainian quorum is unsatisfiable when two model families authored the PR. PRs: machinery#1911 (merged).
  - AC-01: ukrainian_seats.py:74-114: unresolved first, one seat for a two-family pair, all-three fails closed with a reason; policy table at review-loop/references/ukrainian.md:19.
  - AC-02: tests/test_record_cf_verdict.py:3865 and :3935 (publisher reader), tests/test_verify_review.py:2539 (behaviour-proof reader).
  - AC-03: #1911: recorded exact-head APPROVE by claude-opus-5-5 on 80b340af; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1908](https://github.com/agentic-machinery/machinery/issues/1908) issue streams: register overflow root #1907 for the machinery epics stream. PRs: machinery#1909 (merged).
  - AC-01: lu_machinery/config/issue_streams.yaml:30-31 lists 1907 with the sub-issue limit comment (0f248840).
  - AC-02: #1909: recorded exact-head APPROVE by gemini-4-neon-high on 336cc115; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1912](https://github.com/agentic-machinery/machinery/issues/1912) issue streams: register overflow root learn-ukrainian#13588 for the product epics stream. PRs: machinery#1913 (merged).
  - AC-01: lu_machinery/config/issue_streams.yaml:35 lists 13588 with the sub-issue limit comment (7d799b86).
  - AC-02: #1913: recorded exact-head APPROVE by grok-4.7 on 48f4c7d3; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1917](https://github.com/agentic-machinery/machinery/issues/1917) job memory scope: accept only the exact user slice and a proper lu.slice descendant. PRs: machinery#1918 (merged).
  - AC-01: lib/job_memory_scope.sh builds pool_relative from the numeric UID, requires a descendant and refuses // . .. parts before exec; tests/lib/test_job_memory_scope.py:98-132 (7bb9fce8).
  - AC-02: #1918: recorded exact-head APPROVE by claude-opus-5-5 on bf977716; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1919](https://github.com/agentic-machinery/machinery/issues/1919) Release pause: a large terminal task record must not block the pause. PRs: machinery#1920 (merged).
  - AC-01: release_pause.py:105 sets no byte limit for task records and :557-585 still fails closed; three tests in tests/orchestration/test_release_pause.py:353-400 (23bdc40c). Root cause is in the PR.
  - AC-02: #1920: recorded exact-head APPROVE by gpt-6.2-sol on 1d7e045d; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: The closing comment moved writer growth to #1922, later completed by #1927 and #1957.
- [machinery#1921](https://github.com/agentic-machinery/machinery/issues/1921) Ukrainian verdict recorder: Claude reviews lose Sources results beyond a shortened excerpt. PRs: machinery#1923 (merged), machinery#1924 (merged).
  - AC-01: 5385baef retains full relay responses; tests/test_record_cf_verdict.py:4754. The 8/8 replay was replaced by a recorded live canary: 88,583 characters, real quote accepted, absent quote refused.
  - AC-02: #1924: recorded exact-head APPROVE by claude-opus-5-5 on 1e332b55; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: The issue body records why the original 8/8 replay was dropped (the spill file no longer exists).
- [machinery#1922](https://github.com/agentic-machinery/machinery/issues/1922) Dispatcher task records grow without bound with file count. PRs: machinery#1923 (merged), machinery#1939 (merged).
  - AC-01: dispatcher/store.py:52 and :320 compact_file_rows (4 KiB inline limit), used for grants and leftovers; 10,000-file tests at test_core_branch_start.py:1251 and test_core_scope_verification.py:322.
  - AC-02: #1923: recorded exact-head APPROVE by claude-opus-5-5 on 993405ac; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: import.paths was moved to #1927 by the closing comment and landed there (b9cf722c).
- [machinery#1925](https://github.com/agentic-machinery/machinery/issues/1925) Dispatch: fetch the target repository before creating a worktree. PRs: machinery#1926 (merged).
  - AC-01: dispatcher/git.py:458-462 worktree_plan fetches the explicit main ref under a lock; tests/dispatcher/test_git_settlement_reads.py:348. PR #1926 records a canary refusal when the fetch failed.
  - AC-02: #1926: recorded exact-head APPROVE by claude-opus-5-5 on 36adac08; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1927](https://github.com/agentic-machinery/machinery/issues/1927) Write boundary: bound the per-file import record in task records. PRs: machinery#1939 (merged), machinery#1961 (merged).
  - AC-01: write_boundary.py:666-674 compacts import paths; worker.py:816 reads them through read_file_rows; tests/dispatcher/test_write_boundary.py:1960 (b9cf722c).
  - AC-02: #1939: recorded exact-head APPROVE by grok-4.7 on 193ee0d3; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1928](https://github.com/agentic-machinery/machinery/issues/1928) Ukrainian verdict recorder: also match decoded values of JSON-only Sources text blocks. PRs: machinery#1932 (merged).
  - AC-01: review_contract.py:1879 _json_text_block_values adds decoded values at :1991; the three cases are the parameters of tests/test_record_cf_verdict.py:4754 (8107c900).
  - AC-02: #1932: recorded exact-head APPROVE by grok-4.7 on 03e80f3e; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1930](https://github.com/agentic-machinery/machinery/issues/1930) Cursor dispatch: build identity must ignore cursor-agent's runtime state. PRs: machinery#1931 (merged).
  - AC-01: providers/cursor.py:104-123 skips only the top-level .running; tests/dispatcher/test_providers_c.py:998-1040. Recorded: the 0.1.94 cut canary passed for cursor; tag v0.1.94 contains 85218c46.
  - AC-02: #1931: recorded exact-head APPROVE by claude-opus-5-5 on 10754c98; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
- [machinery#1938](https://github.com/agentic-machinery/machinery/issues/1938) CTO skill: daily telemetry learn step, Sunday improvement check, and three mistake fixes. PRs: machinery#1941 (merged), machinery#1968 (merged).
  - AC-01: cycle.md:108-125 (Daily learn, Sunday summary), learning.md:50-78 (Improvement items), decisions.md:74-85 (Claude week reset, plan reset binding, seat table).
  - AC-02: #1941: recorded exact-head APPROVE by claude-opus-5-5 on 69b09d44; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: The plan binding line now allows 300 seconds of drift instead of an exact match, a later deliberate change (#1960).
- [machinery#1942](https://github.com/agentic-machinery/machinery/issues/1942) Review recorder: block only on findings the review policy allows to block (origin and trigger required). PRs: machinery#1944 (merged), machinery#1945 (closed), machinery#1964 (merged), machinery#2276 (merged), machinery#2324 (merged).
  - AC-01: record_cf_verdict.py:4312 _follow_up needs a full trigger and an origin, security and tests always block; schema has origin and trigger; tests/test_record_cf_verdict.py:2600-2665 (fc18e970).
  - AC-02: #2324: recorded exact-head APPROVE by gpt-6.2-sol on 78dcd840; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: Design changed by #2316/#2324: the fields are optional in the schema (missing means follow-up), pre_existing needs outside_obligation evidence, and a rejection with only follow-ups is published as APPROVED with residuals instead of failing with a named error.
- [machinery#1943](https://github.com/agentic-machinery/machinery/issues/1943) Authors run changed behaviour and fast gates before review; no review on a head with a failed required check. PRs: machinery#1944 (merged), machinery#1969 (merged).
  - AC-01: full-send/SKILL.md:39-44 (run every changed command, mypy ratchet, Semgrep), review-loop/SKILL.md:74; checks.py:983 called at cli.py:1785; test at tests/dispatcher/test_review_metadata.py:606.
  - AC-02: #1944: recorded exact-head APPROVE by claude-opus-5-5 on 05400ce9; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: The Semgrep line now names semgrep-check.sh (#1969). A failed check proven to be CI infrastructure is admitted since #2408, a later deliberate exception.
- [machinery#1948](https://github.com/agentic-machinery/machinery/issues/1948) Monitor: the process-report route answers within the 10 s route budget. PRs: machinery#1949 (merged), machinery#2077 (merged).
  - AC-01: Recorded evidence, PR #2077: 150/150 checks, route HTTP 200 in 0.007 s with generated_at. Code: telemetry_router.py:1095-1119 serves the last snapshot with report_stale (0f508d91).
  - AC-02: #2077: recorded exact-head APPROVE by gemini-4-neon-high on b2a3ed69; PR CI Gate SUCCESS on that head; merged to main; head branch gone from the remote.
  - Note: The live route was not reachable from this audit, so today's response time was not re-measured.
- [machinery#1952](https://github.com/agentic-machinery/machinery/issues/1952) CTO reserve: judge only on the weekly window reading, never a degraded record's remaining_pct. PRs: machinery#1975 (merged).
  - AC-01: credit_lane.py:741-751 reads only weekly_remaining_pct from the probe or project-state report; cto_reserve_held (:754-765) falls back to the cto_reserve verdict (a9291e6d).
  - AC-02: Caller census table in the PR #1975 body; on main the only caller of weekly_remaining_pct is credit_lane.py:762.
- [machinery#1953](https://github.com/agentic-machinery/machinery/issues/1953) Dispatcher settlement records merged work as no_deliverable/failed: status decided at exit, merged PR attached later without revisiting it. PRs: machinery#1962 (merged).
  - AC-01: PR #1962 body, 'Root cause, from the two records', quotes the fields: GitHub refused the merged-PR lookup for one, a failed closeout overwrote the status of the other.
  - AC-02: worker.py:2317-2334 re-applies the merged proof at reap (_answer_merged_refusal) with a bounded recheck (:1534); tests/test_merged_delivery.py:713; held-out replay gave done (PR #1962).
  - Note: The closing comment left a check of one fresh task on the installed release with the CTO; it is not an acceptance criterion.
- [machinery#1955](https://github.com/agentic-machinery/machinery/issues/1955) process_report: docstring and --help still say "Sunday retro"; the report is the daily rolling 7-day data pack. PRs: machinery#1968 (merged).
  - AC-01: process_report.py:1 and :730 say rolling 7-day report for the daily improvement loop (#1880, #1938); git grep -i 'sunday/retro' in lu_machinery/telemetry and tests/telemetry prints nothing.
- [machinery#1957](https://github.com/agentic-machinery/machinery/issues/1957) Task store: enforce a whole-record byte bound at write time with a typed refusal. PRs: machinery#1961 (merged).
  - AC-01: task_record_store.py:725-740 bounded_record_json (LU_TASK_RECORD_MAX_BYTES), used at :743 and dispatcher/store.py:572; tests test_task_store_records.py:980-1001 and test_task_record_store.py:285-293.
  - AC-02: Default 4 MiB (task_record_store.py:727) versus the largest measured record of 2,655,308 bytes in the PR #1961 census of 10,871 files.
  - Note: The closing comment left review finding F1 (an untyped error for a bad limit setting) with the CTO; not an acceptance criterion.
- [machinery#1958](https://github.com/agentic-machinery/machinery/issues/1958) One Semgrep scan-and-check script for CI and authors (full-send step 3 cannot run the baseline checker as written). PRs: machinery#1969 (merged).
  - AC-01: .github/workflows/semgrep-check.sh; called at ci-gate.yml:821 and documented in full-send/SKILL.md:44 and docs/runbooks/ci-gate.md:168.
  - AC-02: Recorded evidence in the #1969 body: exit 0 with 378 findings on the clean head (same as CI), exit 1 on a disposable commit with a new finding.
  - Note: No review criterion in the card; #1969 still has an APPROVED status and green CI Gate at its head.
- [machinery#1959](https://github.com/agentic-machinery/machinery/issues/1959) Drain plan binding: match window_resets_at within a tolerance, not to the exact second (1 s jitter makes plans plan_stale). PRs: machinery#1960 (merged).
  - AC-01: subscriptions.py:835-842 (default 300 s, 0-3599 only); tests/api/test_routing_budget.py:826 covers 1 s, -299 s and 301 s.
  - AC-02: agents_extensions/shared/skills/cto/references/decisions.md:77-82 states 300 seconds either way and the CTO_DRAIN_RESET_TOLERANCE_S setting.
- [machinery#1965](https://github.com/agentic-machinery/machinery/issues/1965) Monitor: slow routes, error noise and the API process CPU and memory share. PRs: machinery#1967 (merged), machinery#1979 (merged), machinery#2070 (merged), machinery#2175 (merged), machinery#2265 (merged), machinery#2294 (merged), machinery#2296 (merged), machinery#2299 (merged), machinery#2386 (merged), machinery#2849 (merged).
  - AC-01: Causes in #1979, #2070, #2294, #2386. #2849: max warm p95 29 ms over 42 routes. Installed readings in #2858: 2-20 ms, last slow reads 4-49 ms after #2860.
  - AC-02: monitor_process_resident_memory_bytes at lu_machinery/api/main.py:2306. #2849 body: memory 2.8-5.0 GB to 200 MB, collecting CPU 1.035 to 0.25 cores.
  - AC-03: All 10 PRs merged (#1967 18888aca to #2849 c4dcb46c); each head has an APPROVED status from another model family and CI Gate success, read from GitHub.
  - Note: After-values for CPU and memory come from an isolated run on real data, not the installed service. Installed latency is recorded as medians, not as the p95 query. The last slow reads were finished under #2858 (closed). No closeout receipt is recorded on the issue.
- [machinery#1970](https://github.com/agentic-machinery/machinery/issues/1970) Refresh the CodeQL triage row after #1961 moved the task-record write. PRs: machinery#1971 (merged).
  - AC-01: docs/runbooks/secret-scanning.md:383 lists alert 73 with four flows, their source and store.py lines; added by 949c6e3d.
  - AC-02: Merged: #1971 949c6e3d (author anthropic, APPROVED by google). Exact-head review status and CI Gate success read from GitHub.
  - Note: The cited line numbers belong to the analysis named in the row; the test source was later renamed (#1977) and the row says so. No closeout receipt is recorded on the issue.
- [machinery#1974](https://github.com/agentic-machinery/machinery/issues/1974) Rules core P2: list Grok with Claude, Codex and Gemini as security-code authors. PRs: machinery#1976 (merged).
  - AC-01: core.md:42, model-assignment.md:421-431, 478, 539, 910 and fleet-role-scorecard.md:124, 158 name all four; core.md is 39,790 bytes, under the 40,000 ceiling.
  - AC-02: Merged: #1976 db345a81 (author openai, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
  - Note: Later decisions changed the detail: Machinery launcher, concurrency and security code goes to GPT-6.3 Astra (#2699), and Grok now runs on its own CLI (#2133). No closeout receipt is recorded on the issue.
- [machinery#1980](https://github.com/agentic-machinery/machinery/issues/1980) driver-state owner-wait add fails with a check-constraint error for every input. PRs: infra#1714 (merged).
  - AC-01: Recorded evidence: the live checks predated owner_wait and blocks; schema re-applied, add and list read back. driver-state.sql:43-48 on infra main has both kinds.
  - AC-02: No new change was needed: the correct schema was already on infra main (89829550, infra#1714), whose head has an APPROVED cross-family status and green checks.
  - Note: Closed without a code change; the fault was an unapplied schema update on the live database.
- [machinery#1984](https://github.com/agentic-machinery/machinery/issues/1984) CTO skill: three one-line fixes owed by open CTO mistake entries. PRs: machinery#1985 (merged).
  - AC-01: (1) cycle.md:66-67; (3) decisions.md:121. (2) landed in 0bf38849; d6910dce (#2794) replaced it with claude.md:15, no turn ends without an armed wait, and codex.md:31-34.
  - AC-02: Merged: #1985 0bf38849 (author openai, APPROVED by anthropic). Exact-head review status and CI Gate success read from GitHub.
  - Note: The sentence naming host units is gone from main. The general wake rule covers the outcome, but the standard seat-wait watches the inbox and workers, not host units. No closeout receipt is recorded on the issue.
- [machinery#1986](https://github.com/agentic-machinery/machinery/issues/1986) Review budget-check and dispatcher admission disagree on a head charged by an unparsable reply. PRs: machinery#1991 (merged).
  - AC-01: Both use record_cf_verdict.py and review_lineage._charges_round (:689-734); checks.py:1067 calls dispatch_budget_check. Fixtures added by f58cdd11.
  - AC-02: Merged: #1991 f58cdd11 (author openai, APPROVED by anthropic). Exact-head review status and CI Gate success read from GitHub.
  - Note: The closing comment says the original incident could not be reproduced from its snapshot; it left a post-install replay with no recorded result. Not an acceptance criterion.
- [machinery#1994](https://github.com/agentic-machinery/machinery/issues/1994) Dispatcher keeps finished task scratch when test fixtures are named ssh-\* or tmux-\*. PRs: machinery#1995 (merged).
  - AC-01: scratch.py:211-214 counts sockets and FIFOs only; tests/dispatcher/test_scratch_rendezvous.py covers fixture names and real socket directories.
  - AC-02: Merged: #1995 e8102a5d (author google, APPROVED by openai). Exact-head review status and CI Gate success read from GitHub.
- [machinery#1997](https://github.com/agentic-machinery/machinery/issues/1997) Review correction relaunch: a Cursor build refusal settles as crashed instead of a typed failure. PRs: machinery#2002 (merged).
  - AC-01: worker.py:4071-4073 sets failed with provider_setup_refused; test_core_review_gate_supervision.py:415 covers it.
  - AC-02: Merged: #2002 c9096be0 (author google, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
- [machinery#1998](https://github.com/agentic-machinery/machinery/issues/1998) Review tiers rate data-deleting storage code as medium. PRs: machinery#1999 (merged).
  - AC-01: review_tiers.yaml:83-85 lists artifacts.py, cli.py and generations.py; the #1999 body has the five-path table and cites designated approval C-9290.
  - AC-02: Merged: #1999 0e317a69 (author openai, APPROVED by google). Exact-head review status and CI Gate success read from GitHub.
  - Note: A comment of 2026-12-03 asked for a post-install five-path check on this issue; no result is recorded here. The table on main is correct. No closeout receipt is recorded on the issue.
- [machinery#2000](https://github.com/agentic-machinery/machinery/issues/2000) Sources publish can be killed by SIGIO while it holds the staged-file lease. PRs: machinery#2001 (merged).
  - AC-01: generations.py:1349-1388 blocks the signal and raises stage_writable_handle_open. The #2001 body shows exit by SIGIO on base and a refusal on head.
  - AC-02: Merged: #2001 e7f3acc7 (author openai, APPROVED by anthropic). Exact-head review status and CI Gate success read from GitHub.
- [machinery#2003](https://github.com/agentic-machinery/machinery/issues/2003) Decide whether upstream structured output rejections charge a review head. PRs: machinery#2012 (merged).
  - AC-01: Recorded evidence: closing comment states the rule and conditions C1-C4; the #2012 body has the seven-class table from both accounting paths.
  - AC-02: Closing comment names proposer, approver and conditions, and hands the work to #2011, which landed as 804981da.
  - Note: Decision-only card. The per-class replay was recorded in the follow-up PR #2012, not on this issue.
- [machinery#2004](https://github.com/agentic-machinery/machinery/issues/2004) Verify the Gemini lane identity before adding formal review health for AGY. PRs: machinery#2014 (merged).
  - AC-01: Recorded evidence: the audit found the outcomes keyed under the shared agy row and invisible to the resolver; details with file lines are in the #2013 body.
  - AC-02: Recorded evidence: the #2014 reviewer (Claude, author Codex) reproduced two base failures, checked 15 producer cases and recorded APPROVED at dd8c75b3.
  - Note: Audit-only card; the fix landed under #2013.
- [machinery#2006](https://github.com/agentic-machinery/machinery/issues/2006) Make release resource packaging tests independent of inherited host task state. PRs: machinery#2008 (merged).
  - AC-01: test_release_resources.py:277-289 binds its own host context. The #2008 body records 2 failed, 5 passed before and 7 passed after; clean run in CI.
  - AC-02: Merged: #2008 5b0eb28a (author anthropic, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2011](https://github.com/agentic-machinery/machinery/issues/2011) Charge one review head when a reviewer returns a schema-rejected payload. PRs: machinery#2012 (merged).
  - AC-01: _output_schema.py:60 has_submitted_payload used by agy.py and claude.py; review_lineage.py:707-716 matches the exact reason; agent_success_metrics.py:58-59.
  - AC-02: Merged: #2012 804981da (author openai, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
- [machinery#2013](https://github.com/agentic-machinery/machinery/issues/2013) Reviewer resolver: count native AGY Gemini formal-review failures under the Gemini pool. PRs: machinery#2014 (merged).
  - AC-01: lane_health.py:272-300 counts only catalog Gemini models for AGY; state_router.py:1296-1301 publishes it; reviewer_resolver.py:2010 excludes on it.
  - AC-02: Merged: #2014 0b371194 (author openai, APPROVED by anthropic). Exact-head review status and CI Gate success read from GitHub.
- [machinery#2015](https://github.com/agentic-machinery/machinery/issues/2015) Dispatcher keeps a read-only task reply that the model split over several final messages. PRs: machinery#2019 (merged), machinery#2363 (merged).
  - AC-01: claude.py:421-424, codex.py:628-631, cursor.py:442-460; test_providers_c.py:383 runs one to three messages on each. AGY recorded as not applicable.
  - AC-02: Merged: #2019 4a309e04 (author anthropic, APPROVED by google). Exact-head review status and CI Gate success read from GitHub.
  - Note: The closing comment admits the recorded incident itself cannot be rebuilt by any join rule. The OpenCode adapter was left out; it is not in the card denominator.
- [machinery#2016](https://github.com/agentic-machinery/machinery/issues/2016) Release resource packaging tests pass under a group-writable umask. PRs: machinery#2017 (merged), machinery#2021 (merged).
  - AC-01: test_release_resources.py:27-31 pins the umask; :298 test_loader_refuses_group_writable_settings is the control.
  - AC-02: Merged: #2017 3769d621 (author anthropic, APPROVED by google); #2021 b7d426ee (author anthropic, APPROVED by openai). Exact-head review status and CI Gate success read from GitHub.
- [machinery#2022](https://github.com/agentic-machinery/machinery/issues/2022) CTO dispatch helper: CLEAN-EXIT clause points disposable output at dispatcher scratch. PRs: infra#1877 (merged).
  - AC-01: infra cto/helpers/dispatch-write.sh:1458 sends disposable output to task scratch and keeps artifacts for reading after settlement.
  - AC-02: Merged: #1877 b202144d (author anthropic, APPROVED by xai). Exact-head review status and required checks green read from GitHub.
- [machinery#2024](https://github.com/agentic-machinery/machinery/issues/2024) PR CI: select tests that run a changed file as a subprocess or provider stub. PRs: machinery#2031 (merged).
  - AC-01: pr_affected_tests.py:228 execution_tests and :1047 partition_pr_tests; tests.yml:89 plans shards. The #2031 replay selected 11 of 11 core files.
  - AC-02: Merged: #2031 831968cb (author openai, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
- [machinery#2026](https://github.com/agentic-machinery/machinery/issues/2026) Tests: make PR-oversized subprocess test files fit one PR CI shard. PRs: machinery#2034 (merged), machinery#2037 (merged), machinery#2038 (merged).
  - AC-01: pytest-file-durations.json: cap guard 200.1 s, branch guard 98.8 s, largest file 337.7 s. PR bodies: 607 and 4,185 nodes unchanged; seeded defect fails.
  - AC-02: #2034 7b9805be, #2037 bf38abf9, #2038 28aa3620 merged; each head has an APPROVED status from another model family and CI Gate success.
  - Note: The weights were later refreshed and restored (#2049, #2068); the values for these two files are unchanged on main.
- [machinery#2027](https://github.com/agentic-machinery/machinery/issues/2027) CTO card template: a measured denominator before any every/all criterion. PRs: infra#1878 (merged).
  - AC-01: infra cto/helpers/issue-card-template.md:13-14 asks for both and says an every/all criterion needs that measured denominator.
  - AC-02: Merged: #1878 f8353390 (author anthropic, APPROVED by google). Exact-head review status and required checks green read from GitHub.
- [machinery#2029](https://github.com/agentic-machinery/machinery/issues/2029) CTO skill: a brief's stop condition names a proof the worker can run. PRs: machinery#2030 (merged).
  - AC-01: Landed in b23f6390; moved by d6910dce (#2794) to drive-epic/references/routing-and-dispatch.md:188-190, which cto/SKILL.md:104 requires before every brief.
  - AC-02: Merged: #2030 b23f6390 (author anthropic, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
- [machinery#2032](https://github.com/agentic-machinery/machinery/issues/2032) Dispatcher: attest the executed model for native Claude Code runs. PRs: machinery#2035 (merged).
  - AC-01: claude.py:82 MODEL_SOURCE, :245-250 identity_failure; worker.py:4164 and :4235 apply it at settlement. The #2035 body lists tests for all five shapes.
  - AC-02: Merged: #2035 28c25b7e (author openai, APPROVED by google). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2033](https://github.com/agentic-machinery/machinery/issues/2033) CI Gate: job-name check fails good candidates on a pipefail broken pipe. PRs: machinery#2036 (merged).
  - AC-01: git grep for a pipe into grep -q or head in .github/workflows returns nothing on main. The #2036 evidence records 1000 of 1000 passes.
  - AC-02: Merged: #2036 5b101984 (author google, APPROVED by openai). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2045](https://github.com/agentic-machinery/machinery/issues/2045) Speed: dispatch CLI help and argument errors without loading execution modules. PRs: machinery#2047 (merged).
  - AC-01: Recorded evidence in #2047: 385 to 74 ms (5.2x), 31 cases identical. On main cli.py:21-31 still loads execution modules late.
  - AC-02: Merged: #2047 f40ea354 (author anthropic, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
  - Note: Speed was not measured again on main. The gain was 5.2x at the median and 4.4x at the slowest of seven runs. No closeout receipt is recorded on the issue.
- [machinery#2046](https://github.com/agentic-machinery/machinery/issues/2046) CTO startup reads the journal, firing alerts and owner promises before dispatching. PRs: machinery#2048 (merged).
  - AC-01: startup.md section 2a requires the three reads before dispatch; working commands are in recipes.md:75-107, journal example at :84.
  - AC-02: Merged: #2048 2c4e0c29 (author anthropic, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
  - Note: A later rewrite moved the commands from startup.md and cycle.md to the linked recipe. The commands were not run again in this audit. No closeout receipt is recorded on the issue.
- [machinery#2051](https://github.com/agentic-machinery/machinery/issues/2051) Speed: Fleet Comms claim cost stays flat as a recipient backlog grows. PRs: machinery#2054 (merged).
  - AC-01: Recorded evidence: 27.12 to 9.43 ms (-65%), claim order and receipts identical. The two indexes are on main in fleet_comms/migrations.py:622-623.
  - AC-02: Merged: #2054 e20488f3 (author anthropic, APPROVED by openai). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2053](https://github.com/agentic-machinery/machinery/issues/2053) CI: pytest jobs print failing node IDs as they happen, so a cancelled shard keeps its evidence. PRs: machinery#2055 (merged).
  - AC-01: tests.yml:682-787 prints each failure when its report arrives; the #2055 body shows both lines printed before SIGTERM ended the run.
  - AC-02: Merged: #2055 b67a00de (author anthropic, APPROVED by google). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2057](https://github.com/agentic-machinery/machinery/issues/2057) CI: escape pytest node IDs in tests.yml error lines (log command injection). PRs: machinery#2058 (merged).
  - AC-01: tests.yml:555 and :893 define the escape, used on every problem line with a test name; #2058 probe found 0 raw command markers.
  - AC-02: Merged: #2058 0248569f (author anthropic, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2060](https://github.com/agentic-machinery/machinery/issues/2060) Speed: make the opsec git-push scan tests faster without losing any refusal case. PRs: machinery#2063 (merged).
  - AC-01: Recorded evidence: hosted 250.5 to 117.1 s (-53%), 394 passed both times. Template cache is at tests/opsec/test_git_push_scan.py:132-233.
  - AC-02: Merged: #2063 26ee68b9 (author google, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
  - Note: The committed duration file still holds the old weight of 337.7 s for this file; the card left that refresh to its own process.
- [machinery#2061](https://github.com/agentic-machinery/machinery/issues/2061) CI: escape test names in pg_skip_guard and split_tests log output. PRs: machinery#2062 (merged).
  - AC-01: pg_skip_guard.py:80,89 and split_tests.py:415,519,522 use log_text or the same escape; #2062 has the probe table with zero leaks.
  - AC-02: Merged: #2062 f47b9313 (author anthropic, APPROVED by openai). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2064](https://github.com/agentic-machinery/machinery/issues/2064) Tests: host-binding isolation does not reach subprocesses in opsec override tests. PRs: machinery#2065 (merged).
  - AC-01: Recorded evidence in #2065: 11 failures on base, 406 of 406 pass on head; all 11 ran in the merge-group shards. No skip marks were added.
  - AC-02: Merged: #2065 4f2509fb (author openai, APPROVED by anthropic). Exact-head review status and CI Gate success read from GitHub.
  - Note: The fix is in the two test files, not in tests/conftest.py as first proposed; the card allowed for that. No closeout receipt is recorded on the issue.
- [machinery#2066](https://github.com/agentic-machinery/machinery/issues/2066) Release pause: takeovers run on the paused worker's own account, not the caller's. PRs: machinery#2069 (merged).
  - AC-01: release_pause.py:1831-1843 adds the account flag and drops ambient account variables; test_release_pause.py:1395-1462 covers both agents.
  - AC-02: Merged: #2069 984d25c8 (author xai, APPROVED by openai). Exact-head review status and CI Gate success read from GitHub.
  - Note: The issue text still says the first merge-queue run was cancelled; the PR merged later the same day. No closeout receipt is recorded on the issue.
- [machinery#2071](https://github.com/agentic-machinery/machinery/issues/2071) Fleet Comms: refuse to publish a message with an empty body. PRs: machinery#2073 (merged).
  - AC-01: fleet_comms/cli.py:1313-1318 raises message_body_empty; all five callers use it; test_fleet_comms_cli.py:471-486 covers it.
  - AC-02: Merged: #2073 7b89c994 (author anthropic, APPROVED by google). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2076](https://github.com/agentic-machinery/machinery/issues/2076) Release pause: stamp a settle-by time in the pause record, message and status. PRs: machinery#2078 (merged).
  - AC-01: release_pause.py:68-69 (900 s default), :1152 computes it, :1183 record, :631-642 message, :1383 and :1705 status; tests at :120-124.
  - AC-02: Merged: #2078 284ffca7 (author google, APPROVED by anthropic). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2081](https://github.com/agentic-machinery/machinery/issues/2081) CTO scorecard: pr_flow retries a changing PR inventory instead of going down. PRs: infra#1898 (merged).
  - AC-01: infra lu_cto_scorecard.py:97 (3 attempts), :2460-2478; tests/test_cto_scorecard_pr_flow.py:598-606. Deployment recorded in the closing comment.
  - AC-02: Merged: #1898 e2375550 (author anthropic, APPROVED by xai). Exact-head review status and required checks green read from GitHub.
  - Note: The Verify step of one busy day without the alert after deployment has no recorded result.
- [machinery#2083](https://github.com/agentic-machinery/machinery/issues/2083) PR CI selection misses tests that import a changed module with the from-package-import-submodule form. PRs: machinery#2087 (merged).
  - AC-01: pr_affected_tests.py:573 importing_tests and :679 deferred-importer admission; #2087 records the replay with all three files in run_files and a test per form.
  - AC-02: Merged: #2087 a41fdfb6 (author xai, APPROVED by openai). Exact-head review status and CI Gate success read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2086](https://github.com/agentic-machinery/machinery/issues/2086) CTO dispatch helper refuses a PR takeover that does not run on the PR head branch. PRs: infra#1901 (merged).
  - AC-01: infra dispatch-write.sh:553-830 check_pr_takeover_branch; tests/test_cto_helpers.py:2706 covers the three cases.
  - AC-02: Merged: #1901 548395ed (author anthropic/google, APPROVED by xai). Exact-head review status and required checks green read from GitHub.
  - Note: No closeout receipt is recorded on the issue.
- [machinery#2088](https://github.com/agentic-machinery/machinery/issues/2088) Reviewer resolver: one commit with several author families resolves to a reviewer outside all of them. PRs: machinery#2094 (merged).
  - AC-01: reviewer_resolver.py:1162-1195 and :2780 (named refusal). Recorded receipt on #2094: product PR 13680 resolved to a Google seat, no quorum.
  - AC-02: Merged: #2094 3663b8c4 (author openai, APPROVED by xai). Exact-head review status and CI Gate success read from GitHub.
  - Note: The closing comment left one follow-up: the resolver help text described only the Anthropic/OpenAI pair. Not checked further; not a criterion.
- [machinery#2091](https://github.com/agentic-machinery/machinery/issues/2091) Review budget counts pre-PR non-review commits on a reused branch as review rounds. PRs: machinery#2157 (merged).
  - AC-01: record_cf_verdict.py:3499-3518 keeps only PR review modes; b364b43e added the test. Used by budget-check (:3581) and dispatch (:5964).
  - AC-02: Merged: #2157 b364b43e (author openai, APPROVED by anthropic). Exact-head review status and CI Gate success read from GitHub.
- [machinery#2098](https://github.com/agentic-machinery/machinery/issues/2098) Driver-state tracker: flags that mean something (owner-based unowned, kind-aware stale, inflight needs a task). PRs: machinery#2099 (merged).
  - AC-01: driver_tracker.py:249-255 and :438-456; the one-command form is now in drive-epic/references/routing-and-dispatch.md:258 (moved by #2794).
  - AC-02: Merged: #2099 abd04037 (author openai, APPROVED by google). Exact-head review status and CI Gate success read from GitHub.
- [machinery#2100](https://github.com/agentic-machinery/machinery/issues/2100) Ukrainian reviewer quorum applies to English KubeDojo PRs (classifier ignores the PR repository). PRs: machinery#2104 (merged).
  - AC-01: integration_sweep.py:669-684; all callers pass repository=. After release, English kube-dojo PR 4411 passed review with one approval.
  - AC-02: Merged: #2104 b7960b78 (author google, APPROVED by openai). Exact-head review status and CI Gate success read from GitHub.
  - Note: kube-dojo PR 4140, named in the card, was closed unmerged and its last status still asks for two Ukrainian approvals, so PR 4411 stands in as the live proof. No closeout receipt is recorded on the issue.
- [machinery#2102](https://github.com/agentic-machinery/machinery/issues/2102) resolve-reviewer judges Claude seats on the default account, not the account the review runs on. PRs: machinery#2103 (merged).
  - AC-01: lu_machinery/review/closeout_cli.py:742-770 binds --claude-account (option at :2142); tests/review/test_review_capacity_rule.py:713 covers a near-cap default with a healthy target.
  - AC-02: Recorded evidence: PR 2103 APPROVED by claude-opus-5-5 at head 05e9b947, CI Gate SUCCESS on that head; merge ea38ddb6 is on main.
  - Note: The skill text that needed the new flag was handled in #2105.
- [machinery#2105](https://github.com/agentic-machinery/machinery/issues/2105) local-code-review: pass --claude-account to resolve-reviewer. PRs: machinery#2106 (merged).
  - AC-01: On main: local-code-review/SKILL.md:38-39 and local-code-review-checklist.md:164-180 both carry the flag.
  - AC-02: Recorded evidence: PR 2106 APPROVED by gpt-6.2-sol at head af0ac3ea, CI Gate SUCCESS on that head; merge 6a9a224f is on main.
- [machinery#2107](https://github.com/agentic-machinery/machinery/issues/2107) Dispatch admission: count every live worker against the memory pool, read-only included. PRs: machinery#2108 (merged), machinery#2110 (merged).
  - AC-01: tests/orchestration/test_dispatch_admission.py:1975 checks the exit 3 refusal and its figures for read-only and write workers.
  - AC-02: lu_machinery/orchestration/dispatch_admission.py:1007,1038 write live_workers and pool_committed_gib.
  - AC-03: Recorded evidence: PR 2108 APPROVED by grok-4.7 at head 8e4f6bed, CI Gate SUCCESS on that head; merge 20838437 is on main.
  - Note: The flat per-worker reserve was later calibrated on purpose (PRs 2129, 2193, 2979); counting all modes still holds.
- [machinery#2109](https://github.com/agentic-machinery/machinery/issues/2109) Codex workers: exec shell drops the task binding (push gate and nested dispatch fail). PRs: machinery#2112 (merged).
  - AC-01: lu_machinery/dispatcher/providers/codex.py:394 pins shell_environment_policy inherit=all; tests/dispatcher/test_providers_c.py covers both modes; the PR 2112 body has the live transcript.
  - AC-02: Recorded evidence: PR 2112 APPROVED by grok-4.7 at head c521bf55, CI Gate SUCCESS on that head; merge 5847aa7c is on main.
- [machinery#2111](https://github.com/agentic-machinery/machinery/issues/2111) Write guard refuses agent writes to $TMPDIR targets. PRs: machinery#2113 (merged).
  - AC-01: guard-primary-checkout-write.py:818 lists HOME, TMPDIR and LU_TASK_SCRATCH; tests/test_guard_primary_checkout_write.py:1784,1802 cover allowed and refused cases.
  - AC-02: Recorded evidence: PR 2113 APPROVED by grok-4.7 at head 8f924861, CI Gate SUCCESS on that head; merge e33135b5 is on main.
  - Note: Immaterial gap: I saw no mkdir case in the parametrised test.
- [machinery#2115](https://github.com/agentic-machinery/machinery/issues/2115) Codex sandbox rejects worker shell commands (CreateProcess Rejected x28) and apply_patch fails: fix at the source. PRs: machinery#2117 (merged), infra#1906 (merged).
  - AC-01: Recorded evidence: PR 2117 census lists 25 rejected commands (all forced rm) and 24 apply_patch failures with causes.
  - AC-02: lu_machinery/dispatcher/providers/codex.py:43,396 carry the shell rules; PR 2117 canary: main 3/3 rejected, head 0/3. The private error digest skips recoverable apply_patch lines, with a test.
  - AC-03: Recorded evidence: PR 2117 APPROVED by grok-4.7 at head 41ff9c96, CI Gate SUCCESS on that head; merge e2704ace is on main.
- [machinery#2118](https://github.com/agentic-machinery/machinery/issues/2118) Monitor steering data is stale or blank: pull request snapshot hours old, planning fields unknown. PRs: machinery#2122 (merged).
  - AC-01: Recorded evidence: PR 2122 table settles all six findings; lu_machinery/api/project_state_collect.py default_collection_root and the PR index reason (git_hygiene_router.py:911) are on main.
  - AC-02: lu_machinery/api/planning.py:645,662,770-810 on main; PR 2122 records 7 of 7 pools computed in two reads 12 minutes apart.
  - AC-03: Recorded evidence: PR 2122 APPROVED by grok-4.7 at head 6f7f0080, CI Gate SUCCESS on that head; merge 9dabbaa7 is on main.
  - Note: The Work API part was later removed on purpose by 0240cc70 (PR 2824), so that part is superseded.
- [machinery#2120](https://github.com/agentic-machinery/machinery/issues/2120) Worktree removal takes 75-100 s and serializes all dispatches on one repository lock: filter before parsing, scan once, narrow the lock. PRs: machinery#2125 (merged).
  - AC-01: tests/orchestration/test_worktree_claims_cli.py:885 (filter before parsing) and tests/fleet/test_ignored_task_output.py:131 (single store scan) on main.
  - AC-02: lu_machinery/dispatcher/git.py:520-545 uses a short metadata lock and a separate fetch lock; tests/test_worktree_claims_lock_identity.py:350 covers a removal and a create side by side.
  - AC-03: Recorded evidence: PR 2125 medians 0.168 to 0.588 s. Refusals: tests/orchestration/test_worktree_claims_cli.py:934 (corrupt record) and test_worktree_record_lookup.py:465 (ownership).
  - AC-04: Recorded evidence: PR 2125 APPROVED by claude-opus-5-5 at head ff16f3a8, CI Gate SUCCESS on that head; merge 59891a91 is on main.
  - Note: Two small review notes were carried to #2128, which is done.
- [machinery#2121](https://github.com/agentic-machinery/machinery/issues/2121) Host admission books a flat 2 GiB per running job and refuses work with real memory free: calibrate reserves from measured use. PRs: machinery#2129 (merged), machinery#2124 (closed).
  - AC-01: lu_machinery/config.py:69-94 has the reserve matrix and class peaks; measured_class_reserves at dispatch_admission.py:2173.
  - AC-02: tests/orchestration/test_dispatch_admission.py:2610 replays both: 27 admitted, 29 refused.
  - AC-03: Recorded evidence: PR 2129 APPROVED by claude-opus-5-5 at head 7e7b75f3, CI Gate SUCCESS on that head; merge 675c7ce9 is on main.
  - Note: PR 2124 was closed at its review cap and replaced by 2129. #2219 refined the reserves further.
- [machinery#2123](https://github.com/agentic-machinery/machinery/issues/2123) Successor turns reuse finished source-verifier batches: verified dispatcher lineage for predecessor-turn children. PRs: machinery#2126 (merged).
  - AC-01: lu_machinery/dispatcher/lineage.py; tests/dispatcher/test_lineage.py:121,153-189 cover the proof and the refusals.
  - AC-02: Recorded evidence: the closing comment records the advisor review; the design is in docs/design/dispatch-v2.md, section "Proving a completed batch".
  - AC-03: Recorded evidence: PR 2126 APPROVED by claude-opus-5-5 at head 42d24c0a, CI Gate SUCCESS on that head; merge 2b2af2cf is on main.
  - Note: Use of the verifier by its first consumer moved to kube-dojo #4161.
- [machinery#2128](https://github.com/agentic-machinery/machinery/issues/2128) known-issue: PR #2125 carried P3s (typed --cwd attach lock timeout, stale cache docstring). PRs: machinery#2130 (merged).
  - AC-01: tests/dispatcher/test_worktree_registry.py:496 covers the typed lock timeout; the docstring at lu_machinery/fleet/ignored_task_output.py:386 is corrected.
  - AC-02: Recorded evidence: PR 2130 APPROVED by claude-opus-5-5 at head eea4aff3, CI Gate SUCCESS on that head; merge 47f47f7b is on main.
- [machinery#2132](https://github.com/agentic-machinery/machinery/issues/2132) Release cut: hold new launches while the contract canary runs, instead of failing when busy. PRs: machinery#2143 (merged).
  - AC-01: lu_machinery/orchestration/dispatch_admission.py:4805-4925; default window 900 s at config/admission_limits.json:77.
  - AC-02: lu_machinery/review/contract_canary.py:350-420 retries inside the window and logs each refusal reason.
  - AC-03: ADMISSION_TIMEOUT_MARK in lu_machinery/review/contract_canary.py and the hold expiry in dispatch_admission.py; described in docs/release.md:574-606.
  - AC-04: Recorded evidence: PR 2143 APPROVED by gpt-6.2-sol at head 13e24a18, CI Gate SUCCESS on that head; merge 1a7d8f2e is on main.
- [machinery#2133](https://github.com/agentic-machinery/machinery/issues/2133) Dispatcher: route Grok 4.7 through xAI's own grok CLI (both servers). PRs: machinery#2155 (merged), machinery#2151 (closed), machinery#2326 (merged), machinery#2384 (merged).
  - AC-01: lu_machinery/dispatcher/providers/grok.py on main; PR 2155 records attestation of the binary, banner and effort.
  - AC-02: lu_machinery/review/contract_canary.py:241-265 attests model and effort. Recorded evidence: a formal Grok review ran on installed 0.1.106 on 2026-12-09 (#2345).
  - AC-03a: lu_machinery/api/subscriptions.py:161,699 and model_stats_rows.py:151 use the grok pool.
  - AC-03b **NOT MET** Contract canary includes the grok route and passes: No passing Grok canary is recorded. The route was added by PRs 2326 and 2384, then removed on purpose by #2457; superseded by 59187f1c (PR 2458).
  - AC-04: lu_machinery/config/model_catalog.yaml:216-236,1087-1107 and model-assignment.md:7-18.
  - AC-05: Recorded evidence: PR 2155 APPROVED by gemini-4-neon-high at head fc95d0c1, CI Gate SUCCESS on that head; merge 4c68a92d is on main.
  - Note: closed-ok because the one missing item (AC-03b) was superseded: formal Grok review was switched off on purpose after the Grok canary route failed a release cut (#2457, PR 2458).
- [machinery#2135](https://github.com/agentic-machinery/machinery/issues/2135) Error digest: count only real errors and report true totals. PRs: infra#1912 (merged).
  - AC-01: Private infra main has the nonce pattern, the kind totals and three tests. Recorded evidence: replay 523 shown + 18 hidden = 541 total.
  - AC-02: Recorded evidence: private infra PR 1912 APPROVED by claude-opus-5-5 at head 6baba19a, closing comment records required CI green; merge 4a428e73 is on main.
- [machinery#2136](https://github.com/agentic-machinery/machinery/issues/2136) Codex and AGY workers: classify transient transport errors and find the AGY Forbidden cause. PRs: infra#1913 (merged).
  - AC-01a: Private infra main has the transient classifier and five tests by defect class. Recorded evidence: replay over 26 hours, 526 shown + 17 hidden = 543.
  - AC-01b: Recorded evidence: the closing comment documents the refusal (grpc, code 2, not retryable) and names an owner for the provider-side check.
  - AC-02: Recorded evidence: private infra PR 1913 APPROVED by claude-opus-5-5 at head 6bf117db, closing comment records required CI green; merge 3696c02f is on main.
  - Note: Gap against the Outcome text: the provider-side cause of AGY Forbidden was never found, and I found no follow-up issue for that check. The criterion itself allows documentation with an owner.
- [machinery#2137](https://github.com/agentic-machinery/machinery/issues/2137) Dispatcher: a takeover that lands a PR without new commits settles as delivered. PRs: machinery#2149 (merged).
  - AC-01: unchanged_publish_head in lu_machinery/dispatcher/git.py (about :1595-1613); tests/test_merged_delivery.py:88.
  - AC-02: Recorded evidence: PR 2149 APPROVED by claude-opus-5-5 at head fd0e3be9, CI Gate SUCCESS on that head; merge dff03c99 is on main.
- [machinery#2139](https://github.com/agentic-machinery/machinery/issues/2139) Machinery PR CI: run the product tests a change affects, so release cuts stop meeting them first. PRs: machinery#2142 (merged).
  - AC-01: .github/workflows/ci-gate.yml:1321-1349 selects the tests, with a 15 minute limit and refusal of an incomplete selection; the pin is .github/workflows/product-consumer.pin.
  - AC-02: Recorded evidence: PR 2142 APPROVED by claude-opus-5-5 at head 3dc7240d, CI Gate SUCCESS on that head; merge cab4bd7d is on main.
  - Note: A small review note (F2) was carried to #2138 and delivered there.
- [machinery#2141](https://github.com/agentic-machinery/machinery/issues/2141) Bump filelock to 4.3.0 or later in machinery (security alerts). PRs: machinery#2144 (merged).
  - AC-01: uv.lock:607 has filelock 4.3.2; pyproject.toml:13 is a floor with no cap; the open Dependabot alert list was empty when read.
  - AC-02: Recorded evidence: PR 2144 APPROVED by grok-4.7 at head 2656fb2e, CI Gate SUCCESS on that head; merge 84fdd8ec is on main.
- [machinery#2146](https://github.com/agentic-machinery/machinery/issues/2146) Register #2145 as the overflow root of the machinery epics stream. PRs: machinery#2150 (merged).
  - AC-01: lu_machinery/config/issue_streams.yaml:31 still lists 2145.
  - AC-02: Recorded evidence: PR 2150 APPROVED by gemini-4-neon-high at head 44ddbbfd, CI Gate SUCCESS on that head; merge 67f6d561 is on main.
  - Note: The overflow root for new issues has since moved on to #3151, as intended.
- [machinery#2147](https://github.com/agentic-machinery/machinery/issues/2147) cto skill: grant a path in the same action that approves a step writing it. PRs: machinery#2148 (merged).
  - AC-01: agents_extensions/shared/skills/cto/references/recipes.md:389-392, "Path grants".
  - AC-02: Recorded evidence: PR 2148 APPROVED by gemini-4-neon-high at head 55fa8fa2, CI Gate SUCCESS on that head; merge 7276644b is on main.
- [machinery#2152](https://github.com/agentic-machinery/machinery/issues/2152) Dispatcher: a settled supervisor spins while holding the repository worktree lock. PRs: machinery#2229 (merged).
  - AC-01: Commit a14e609e names the cause (uncached per-file check, about 145 ms each); cache in lu_machinery/fleet/regenerable_output.py; 30 s lock limit and tests in tests/dispatcher/test_worktree_registry.py.
  - AC-02: Recorded evidence: PR 2229 APPROVED by gpt-6.2-sol at head d5ae18d6, CI Gate SUCCESS on that head; merge a14e609e is on main.
- [machinery#2153](https://github.com/agentic-machinery/machinery/issues/2153) Dispatcher: owned-path check blames a worker for files that arrived by merging main. PRs: machinery#2154 (merged).
  - AC-01: tests/dispatcher/test_core_ownership_walk.py:118 on main; PR 2154 also replays the kube-dojo case that was wrongly blamed.
  - AC-02: Recorded evidence: PR 2154 APPROVED by grok-4.7 at head bbd73a7a, CI Gate SUCCESS on that head; merge 4f9f2ead is on main.
- [machinery#2158](https://github.com/agentic-machinery/machinery/issues/2158) Rules and runbooks: describe the native Grok route instead of Cursor. PRs: machinery#2162 (merged).
  - AC-01: PR 2162 census: 112 matches, 78 updated, 34 kept. My search on main found only history or Cursor-driver mentions; core.md is 39,790 of 40,960 bytes.
  - AC-02: Recorded evidence: PR 2162 APPROVED by claude-opus-5-5 at head 3f27073b, CI Gate SUCCESS on that head; merge b45f2601 is on main.
- [machinery#2159](https://github.com/agentic-machinery/machinery/issues/2159) Review runner, bake-off and pool label: use the native Grok route. PRs: machinery#2161 (merged).
  - AC-01: docs/review-eval/protocol.yaml:24; planted_defects/runner.py:51-64,1194; bakeoff/review_eval.py:51,690; pool label at lu_machinery/api/dashboards/machinery.js:862.
  - AC-02: Recorded evidence: PR 2161 APPROVED by claude-opus-5-5 at head e98f87e0, CI Gate SUCCESS on that head; merge 48164606 is on main.
- [machinery#2163](https://github.com/agentic-machinery/machinery/issues/2163) Review recorder: historical Cursor-Grok verdicts keep finding outcomes and carry-over. PRs: machinery#2167 (merged).
  - AC-01: lu_machinery/review/record_cf_verdict.py:3923,4401-4413,4507; PR 2167 census covers 538 old publications.
  - AC-02: Recorded evidence: PR 2167 APPROVED by claude-opus-5-5 at head 0d90cd8c, CI Gate SUCCESS on that head; merge 9b7f9d6b is on main.
- [machinery#2164](https://github.com/agentic-machinery/machinery/issues/2164) Review checklist refuses: git shim cannot list Git commands under closeout_cli. PRs: machinery#2166 (merged).
  - AC-01: lu_machinery/review/closeout_cli.py:2314 resolves the review repository for checklist; the shim refusal is intact at lu_machinery/agent_runtime/shims/git:332-340.
  - AC-02: Recorded evidence: PR 2166 APPROVED by grok-4.7 at head 5a410a37, CI Gate SUCCESS on that head; merge cd5bcee1 is on main.
- [machinery#2165](https://github.com/agentic-machinery/machinery/issues/2165) Release cut: remove the build workdir after each cut (eight left, 21 GB). PRs: machinery#2168 (merged).
  - AC-01: lu_machinery/release_cut.py:5854-5866 archives the log, then removes the workdir; failures stay in task scratch under the state root with expiry (docs/release.md:333-335).
  - AC-02: Recorded evidence: PR 2168 APPROVED by claude-opus-5-5 at head e1ad21a2, CI Gate SUCCESS on that head; merge 7e8225fc is on main.
- [machinery#2177](https://github.com/agentic-machinery/machinery/issues/2177) Verdict recorder refuses Ukrainian-profile APPROVEs on code PRs for ordinary English summary words. PRs: machinery#2195 (merged), machinery#2180 (closed).
  - AC-1: lu_machinery/review/review_contract.py:1527-1545 holds the narrower pattern.
  - AC-2: lu_machinery/review/tiers.py:190-211 on main.
  - AC-3: review-loop/references/ukrainian.md, about :130-137.
  - AC-4: Recorded evidence: PR 2180 replay 6 of 6 pass, 2 of 2 paraphrases and the glosses refused; test_review_tiers.py keeps a pass/refuse test for this.
  - Note: PR 2180 was closed at its review cap and replaced by 2195. The six old replies were not published on the product PR, which merged on a later approval.
- [machinery#2181](https://github.com/agentic-machinery/machinery/issues/2181) Monitor shows weekly retros and how their decisions were delivered. PRs: machinery#2183 (merged).
  - D1: lu_machinery/api/cto_retros_router.py and dashboards/retros.html on main.
  - D2: Route contract at lu_machinery/api/route_contracts.py:786-801; recorded evidence in PR 2183 for the redaction tests.
  - D3: cto/references/cycle.md:93 points to recipes.md:260-270, which names /api/cto/retros and /retros.
  - Note: The criteria have no ids on the issue, so D1 to D3 are mine. PR 2183 was approved by gemini-4-neon-high at its final head with CI Gate green.
- [machinery#2184](https://github.com/agentic-machinery/machinery/issues/2184) Installed wheel consumer tests fail every PR that adds a Monitor route. PRs: machinery#2187 (merged), machinery#2185 (closed), machinery#2186 (closed).
  - D1: Refresh step in .github/workflows/ci-gate.yml (about :1397); recorded evidence: proof run 47640699107 succeeded.
  - D2: Recorded evidence: proof run 47640718225 with a tampered snapshot failed.
  - D3: lu_machinery/release_cut.py:3133,5358 still use their own snapshot step.
  - Note: The criteria have no ids on the issue, so D1 to D3 are mine. PRs 2185 and 2186 were throwaway proof PRs.
- [machinery#2191](https://github.com/agentic-machinery/machinery/issues/2191) AGY Stop hook loops forever in interactive desktop sessions when bootstrap fails. PRs: machinery#2194 (merged).
  - D1: agy_hook_config.py:103-147,371-374 and driver_state.py:852-871 on main.
  - D2: tests/hooks/test_release_root_authority.py covers the loop case.
  - D3: Recorded evidence: PR 2194 APPROVED by gemini-4-neon-high at head c8d33b97, CI Gate SUCCESS on that head; merge 95c1442a is on main.
  - Note: The criteria have no ids on the issue, so D1 to D3 are mine.
- [machinery#2192](https://github.com/agentic-machinery/machinery/issues/2192) Dispatch memory admission over-books idle write workers and starves reviews and the release canary. PRs: machinery#2193 (merged).
  - D1: tests/orchestration/test_dispatch_admission.py:2336 replays that load on main.
  - D2: tests/orchestration/test_dispatch_admission.py:2489.
  - D3: tests/test_release_cut.py:1352, test_preflight_refuses_when_canary_routes_cannot_be_admitted.
  - Note: The criteria have no ids on the issue, so D1 to D3 are mine. PR 2193 (merge 5210bf85) was approved by grok-4.7 at its final head with CI Gate green. The issue has no closing comment.
- [machinery#2196](https://github.com/agentic-machinery/machinery/issues/2196) Publisher refuses deploy-pages dispatch once it declares run_id and run_attempt inputs. PRs: machinery#2198 (merged).
  - D1: Recorded evidence: PR 2198 APPROVED by gemini-4-neon-high at head 0d1529fe, CI Gate SUCCESS on that head; merge 88eb0e89 is on main.
  - D2: lu_machinery/publish/github.py:275-276 patterns; tests/opsec/test_publish_workflow_inputs.py:364 covers each case.
  - D3: The closing comment names 88eb0e89 and "0.1.98 ... otherwise 0.1.99"; git tag --contains shows v0.1.99 is the first release with it.
  - Note: The criteria have no ids on the issue, so D1 to D3 are mine. The release was named conditionally; it is 0.1.99 (CHANGELOG.md:877).
- [machinery#2201](https://github.com/agentic-machinery/machinery/issues/2201) Release cut publishes without the product review-contract consumer guard (0.1.98 adoption PR red). PRs: machinery#2927 (merged), machinery#2160 (merged).
  - D1: lu_machinery/release_cut.py:3775-3850 runs the pinned guards before publish and names failing nodes; product-consumer.pin lists the guard; tests/test_release_cut.py:5952.
  - Note: One criterion without an id. PR 2927 (merge 5b9eed17) was approved by claude-opus-5-5 at its final head with CI Gate green and replayed the 0.1.135 failure. Other release work moved to #2915.
- [machinery#2202](https://github.com/agentic-machinery/machinery/issues/2202) Review recorder charges branch-scoped decision reviews as PR review rounds. PRs: machinery#2401 (merged).
  - D1: lu_machinery/review/record_cf_verdict.py:3512-3518 charges only PR review dispatches; tests/test_record_cf_verdict.py:1008.
  - D2: Same filter keeps PR review dispatches; recorded evidence in the closing comment: reviewed_heads=1, charged=True.
  - Note: The criteria have no ids on the issue, so D1 and D2 are mine. PR 2401 (merge 1fc6a590) was approved by gpt-6.2-sol at its final head with CI Gate green.
- [machinery#2204](https://github.com/agentic-machinery/machinery/issues/2204) Git, worktree, PR and issue counts per fleet repo as metrics with a 3-day growth alert. PRs: machinery#2209 (merged), machinery#2218 (merged), machinery#2208 (closed), infra#1938 (merged).
  - D1: lu_machinery/api/git_prometheus.py:29-31. Recorded evidence: counts matched for all 8 repos, and the growth alert was seen firing on 2026-12-16, so Prometheus has the data.
  - D2: Private infra main has the alert rule with a rule test for both series, installed by the monitoring role (merge f6e12058).
  - D3: PR 2218 (merge 0e7e454c) adds the 15-minute limit and its test.
  - Note: The criteria have no ids on the issue, so D1 to D3 are mine. The closing comment leaves out the private infra PR that carries the alert. I did not read live metrics.
- [machinery#2206](https://github.com/agentic-machinery/machinery/issues/2206) Daily host check fails since 2026-12-04: apply the three owed settings from infra PR 1881. PRs: infra#1935 (merged), infra#1941 (merged), infra#1953 (merged).
  - D1: Merges 9b03781b, 999c4333 and 4af3d053 are on private infra main, and the reply window setting is present in the timer role.
  - D2: Recorded evidence: the closing comment lists every row passing, disk included (journal entry 189).
  - Note: The criteria have no ids on the issue, so D1 and D2 are mine. The settings landed in three private infra PRs instead of one, which does not matter for the outcome.
- [machinery#2213](https://github.com/agentic-machinery/machinery/issues/2213) Release cut: automatic review dispatch picks a reviewer the recorder refuses (cursor Grok). PRs: machinery#2228 (merged), machinery#2225 (closed).
  - AC-01: lu_machinery/release_cut.py:580,799-815,1158; PR 2228 adds two tests to tests/test_release_cut.py, one for each half of this criterion.
  - AC-02: Recorded evidence: PR 2228 APPROVED by gpt-6.2-sol at head 0fc54d42, CI Gate SUCCESS on that head; merge ad8111be is on main.
- [machinery#2214](https://github.com/agentic-machinery/machinery/issues/2214) Multi-server step 0a: fault-injection harness for placing jobs on another server (disabled by default). PRs: machinery#2224 (merged), machinery#2215 (closed), machinery#2217 (closed).
  - AC-01: tests/dispatcher/test_placement_faults.py names each case (off case at :291); lu_machinery/dispatcher/placement.py:140 has enabled = False by default. PR 2224 records the broken variants.
  - AC-02: Recorded evidence: PR 2224 APPROVED by gemini-4-neon-high at head 779d8803, CI Gate SUCCESS on that head; merge 0b59b7e5 is on main.
  - Note: PRs 2215 and 2217 hit the review cap; the redesign card #2222 delivered the result through PR 2224. Trust in remote receipts was moved out of this step.
- [machinery#2216](https://github.com/agentic-machinery/machinery/issues/2216) Routing: a bound Claude account burn plan is ignored (near-cap exclusion at 10%, expired drain plan). PRs: machinery#2221 (merged).
  - AC-01: lu_machinery/review/capacity.py:67-82 and lu_machinery/fleet/credit_lane.py:405,845-899 use the 1% floor; PR 2221 has a table for each decision point.
  - AC-02: docs/runbooks/claude-account-routing.md:55 (conserve). Recorded evidence: after install the closed account showed near_cap with reason conserve.
  - AC-03: lu_machinery/fleet/credit_lane.py:110-116 defines the one value; docs/runbooks/claude-account-routing.md:6-19 lists each user of it.
  - AC-04: Recorded evidence: PR 2221 'Tests changed' section; merge 71fb36c2 changes seven existing test files and adds no new test file.
  - AC-05: Recorded evidence: PR 2221 APPROVED by gemini-4-neon-high at head 22ca86a5, CI Gate SUCCESS on that head; merge 71fb36c2 is on main.
  - Note: Small leftover, not ticketed: fleet-driver-routing.md:87 still says near_cap at 90% for any subscription lane. That fits the Codex setting but not Claude.
- [machinery#2219](https://github.com/agentic-machinery/machinery/issues/2219) Admission still refuses work with real memory free: unused worker reserves count as committed (follow-up to #2121). PRs: machinery#2220 (merged), machinery#2754 (merged).
  - AC-01: Recorded evidence: PR 2220 replay table admits both and refuses at 99% of the limit. Main keeps replay tests: tests/orchestration/test_dispatch_admission.py:2336 and :4123.
  - AC-02: docs/runbooks/admission-psi-shadow.md: recent peak ages out in 60-120 s; lu_machinery/orchestration/dispatch_admission.py:5688-5702 prints measured and unused reserve per class.
  - AC-03: Recorded evidence: PR 2220 body says existing tests were updated in place; 8de6294aa is on main.
  - AC-04: Recorded evidence: PR 2220 APPROVED on head e30b0145 by gemini-4-neon-high, CI Gate green on that head; 8de6294aa on main, branch deleted.
  - Note: The replay fixtures were rebuilt from aggregate figures because no per-worker samples existed. Later work (2754, 2979, 2995) changed the reserve model further in the same direction.
- [machinery#2222](https://github.com/agentic-machinery/machinery/issues/2222) Multi-server step 0a redesign: one locked settle-and-discard path for every terminal exit of the placement harness. PRs: machinery#2224 (merged), machinery#2217 (closed).
  - AC-01: lu_machinery/dispatcher/placement.py:1462 _close; git grep for the record status assignment gives one line, :1487. PR 2224 body has the exit census.
  - AC-02: Recorded evidence: PR 2224 "Finding, test, broken variant" section. tests/dispatcher/test_placement_faults.py is on main with 147 test functions.
  - AC-03: Recorded evidence: PR 2224 APPROVED on head 779d8803 by gemini-4-neon-high, CI Gate green on that head; 0b59b7e58 on main, branch deleted. PR 2217 is closed unmerged.
  - Note: The module was later wired into dispatch (PR 2286 onward); the single status writer still holds.
- [machinery#2232](https://github.com/agentic-machinery/machinery/issues/2232) pr-comments skill: point agents at the new pr-thread-reply and pr-thread-resolve verbs. PRs: machinery#2234 (merged).
  - AC-01: agents_extensions/shared/skills/pr-comments/SKILL.md:26 names pr-thread-reply and pr-thread-resolve; git grep under agents_extensions finds no claim that the verb is missing.
  - AC-02: Recorded evidence: PR 2234 APPROVED on head de0a1ded by claude-opus-5-5, CI Gate green on that head; eb58181e4 on main, branch deleted.
  - Note: A later trim of the skill dropped the pointer to each verb's --help, which only the Verify line asked for. Immaterial.
- [machinery#2233](https://github.com/agentic-machinery/machinery/issues/2233) CTO skill: check each owner-wait item and every missing-item claim live before listing it. PRs: machinery#2238 (merged), machinery#2761 (merged).
  - AC-01: agents_extensions/shared/skills/cto/references/recipes.md:105-106 holds both rules; startup.md section 2a and handoff.md step 3 point to that recipe.
  - AC-02: Recorded evidence: PR 2761 APPROVED on head 9c1f3481 by gemini-4-neon-high, CI Gate green on that head; 07ea6a9e0 on main, branch deleted.
  - Note: The rule from PR 2238 was partly dropped by a later rewrite (2620) and restored by 2761; it is still on main today.
- [machinery#2235](https://github.com/agentic-machinery/machinery/issues/2235) Telemetry: count settled tasks in the window they finished, not when the settlement was re-emitted. PRs: machinery#2236 (merged).
  - AC-01: lu_machinery/telemetry/query.py:120-129, used by in_window :271 and _dedupe :294; test at tests/telemetry/test_telemetry_query.py:292. PR 2236 records failures 916 to 474.
  - AC-02: Recorded evidence: PR 2236 APPROVED on head 0888a3cb by claude-opus-5-5, CI Gate green on that head; 16bee7dc4 on main, branch deleted.
- [machinery#2237](https://github.com/agentic-machinery/machinery/issues/2237) Dispatcher: orchestrator turns hand over and settle despite a crashed child, and record lease and first-dispatch times. PRs: machinery#2239 (merged).
  - AC-01: lu_machinery/dispatcher/worker.py:1156, :1284 and store.py:560 write the fields; tests/dispatcher/test_orchestrator_mode.py:3168-3241 covers the crashed child and the handoff receipt.
  - AC-02: Recorded evidence: PR 2239 APPROVED on head 1c9bc2be by claude-opus-5-5, CI Gate green on that head; e143db994 on main, branch deleted.
  - Note: The held-out check in the Verify section (next real turn record has non-null timing fields) has no recorded result; it is not an acceptance criterion.
- [machinery#2240](https://github.com/agentic-machinery/machinery/issues/2240) test-prune skill: weekly removal of low-signal tests, pilot on machinery. PRs: machinery#2244 (merged), machinery#2245 (merged), machinery#2246 (merged), machinery#2247 (merged), machinery#2249 (merged), machinery#2258 (closed), machinery#2268 (closed).
  - AC-01: agents_extensions/shared/skills/test-prune/ (SKILL.md:29-37, references/categories.md, evidence.md). Pilot PRs 2246 and 2247 carry evidence tables and before/after numbers.
  - AC-02: Recorded evidence: PRs 2245, 2246, 2247, 2249 each APPROVED at final head by gemini-4-neon-high with green CI Gate; all four merge commits are on main.
  - Note: The pilot changed 8 tests and showed no CI time gain (773 s before, 805-823 s after), so the "CI runs faster" part of the outcome was not shown. Follow-ups moved to 2253 and 2254.
- [machinery#2241](https://github.com/agentic-machinery/machinery/issues/2241) Rules: replace the 80% coverage floor with a fails-when-broken test requirement. PRs: machinery#2243 (merged).
  - AC-01: agents_extensions/shared/rules/core.md:157 has the new sentence; git grep for an 80% coverage floor under agents_extensions finds nothing.
  - AC-02: Recorded evidence: PR 2243 APPROVED on head b2d190d5 by claude-opus-5-5, CI Gate green on that head; 668bf6d68 on main, branch deleted.
  - Note: docs/runbooks/muse-workers.md:175 still asks for 80% patch coverage. It predates the card and is outside its denominator (agents_extensions), but it repeats the retired rule.
- [machinery#2242](https://github.com/agentic-machinery/machinery/issues/2242) Moonshot skills: bold-goal runs for code, Ukrainian lessons and IT lessons. PRs: machinery#2244 (merged).
  - AC-01: agents_extensions/shared/skills/moonshot-code, moonshot-it-lessons, moonshot-uk-lessons plus moonshot-code/references/moonshot-core.md; read in full, each listed proof rule is present.
  - AC-02: Recorded evidence: PR 2244 APPROVED on head 98a56dde by claude-opus-5-5, CI Gate green on that head; 543554dc3 on main, branch deleted.
  - Note: moonshot-code/references/code.md:31 still says the test-prune workflow is pending ("once it lands"); it landed the same day. Wording only.
- [machinery#2250](https://github.com/agentic-machinery/machinery/issues/2250) Dependabot #2248: ACP adapter and SDK bumps, land with an ACP smoke or close. PRs: machinery#2248 (merged).
  - AC-01: package.json:9-15 has the six bumped versions. Recorded evidence: smoke 2026-12-08 on release 0.1.101, Claude and Codex adapters both answered ok (closing comment); 509 adapter tests passed.
  - AC-02: Recorded evidence: PR 2248 APPROVED on head b8f69484 by gemini-4-neon-high, CI Gate green on that head; d702bc8ea on main, branch deleted.
  - Note: One adapter test was blocked locally by a store guard before any ACP code ran; CI Gate was green.
- [machinery#2251](https://github.com/agentic-machinery/machinery/issues/2251) Review admission and run-rerun deadlock on an incoherent all-green check row. PRs: machinery#2255 (merged).
  - AC-01: lu_machinery/dispatcher/checks.py:1053-1064 prints REVIEW_CHECK_INCOHERENT and admits; pending rows still refuse. Tests at tests/dispatcher/test_review_metadata.py:803 and :811.
  - AC-02: Recorded evidence: PR 2255 APPROVED on head 75da6e7f by claude-opus-5-5, CI Gate green on that head; d09f8e163 on main, branch deleted. Closing comment records closeout exit 0.
- [machinery#2252](https://github.com/agentic-machinery/machinery/issues/2252) Dispatcher: a task whose launcher dies between admission and spawn cannot be relaunched under its own task id. PRs: machinery#2263 (merged).
  - AC-01: lu_machinery/dispatcher/worker.py:2519-2567, cli.py:1138 and :1750; docs/design/dispatch-v2.md:6-47; tests/dispatcher/test_core_admission.py:946.
  - AC-02: Recorded evidence: PR 2263 APPROVED on head 58d6ebb0 by gpt-6.2-sol, CI Gate green on that head; 72ecac0af on main, branch deleted.
  - Note: The carried finding F5 became issue 2269, which is done.
- [machinery#2253](https://github.com/agentic-machinery/machinery/issues/2253) Publisher: allow the test-prune evidence and KubeDojo rebind smoke workflows. PRs: machinery#2257 (merged).
  - AC-01: lu_machinery/publish/github.py:210-215 lists both; pinned in tests/publish/test_slow_nightly_workflow_dispatch.py:20-21. Recorded evidence: dry requests for both were admitted (closing comment).
  - AC-02: Recorded evidence: PR 2257 APPROVED on head 49b7dea1 by gemini-4-neon-high, CI Gate green on that head; 9d51c053e on main, branch deleted. Closing comment records closeout exit 0.
- [machinery#2259](https://github.com/agentic-machinery/machinery/issues/2259) Git cleanup report: three branch and worktree misclassifications. PRs: machinery#2267 (merged).
  - AC-01: lu_machinery/api/git_hygiene_router.py:545-553, :632, :1162 still hold the fixes. Recorded evidence: 61 frozen cases, 14 intended changes, 0 unexpected (closing comment).
  - AC-02: Recorded evidence: PR 2267 APPROVED on head 81703a0c by claude-opus-5-5, CI Gate green on that head; dc18e59d2 on main, branch deleted. Closing comment records closeout exit 0.
  - Note: The closing comment names a pre-existing leftover: the per-repository report does not protect a linked checkout that serves the Monitor.
- [machinery#2261](https://github.com/agentic-machinery/machinery/issues/2261) Publisher run-rerun: recover zero-job startup_failure runs from a GitHub Actions outage. PRs: machinery#2262 (merged).
  - AC-01: lu_machinery/publish/github.py:1064, :1239-1316, help text :7512; tests/test_ci_recovery.py:705 checks one batch and one recovery record.
  - AC-02: Recorded evidence: PR 2262 APPROVED on head a4504088 by claude-opus-5-5, CI Gate green on that head; 098d395af on main, branch deleted. Closing comment records closeout exit 0.
  - Note: The runbook leftover was done in issue 2272.
- [machinery#2264](https://github.com/agentic-machinery/machinery/issues/2264) Monitor: show free rate-limit resets and their expiry for each pool. PRs: machinery#2266 (merged).
  - AC-01: lu_machinery/api/orient_steering.py:183-194 and :1036-1047; dashboards/subscriptions.html:242-256; unknown reasons are shown. Recorded evidence: all 7 pools matched the live meter (closing comment).
  - AC-02: Recorded evidence: PR 2266 APPROVED on head 99161477 by gemini-4-neon-high, CI Gate green on that head; 99e004875 on main, branch deleted. Closing comment records closeout exit 0.
  - Note: The live Monitor was not reachable during this audit; code and the recorded reading were used.
- [machinery#2269](https://github.com/agentic-machinery/machinery/issues/2269) Dispatch wait: read the archived run by nonce after a same-id relaunch. PRs: machinery#2891 (merged).
  - AC-01: lu_machinery/dispatcher/store.py:1060-1102 read_for_wait and _wait_history read the exact nonce under the archive lock; test at tests/dispatcher/test_drive_epic_review_docs.py:83.
  - AC-02: Recorded evidence: PR 2891 APPROVED on head b960e646 by gemini-4-neon-high, CI Gate green on that head; 4963ccc90 on main, branch deleted. Closing comment records closeout passed.
- [machinery#2270](https://github.com/agentic-machinery/machinery/issues/2270) Review guidance: refuse new low-signal tests of the test-prune categories. PRs: machinery#2271 (merged), lu#13799 (merged).
  - AC-01: review-loop/references/policy.md section 3 rule 6 links test-prune/references/categories.md, which names all 11; learn-ukrainian docs/best-practices/test-quality.md has the same 11 in a table.
  - AC-02: Recorded evidence: PR 2271 APPROVED on head ad134fa4 by gemini-4-neon-high, CI Gate green on that head; b8c703925 on main, branch deleted.
  - Note: The policy no longer names each category inline (trimmed by 4575ec07); it links the list. local-code-review-checklist.md:293 still says the policy names each one with an example, which is now wrong.
- [machinery#2272](https://github.com/agentic-machinery/machinery/issues/2272) CI gate runbook: document the run-rerun recovery for startup_failure PR runs. PRs: machinery#2273 (merged).
  - AC-01: docs/runbooks/ci-gate.md:690 gives evidence per run, one allowance per head and the help pointer; :691 keeps the other missing-job case and says when to use it.
  - AC-02: Recorded evidence: PR 2273 APPROVED on head 167f99e9 by gpt-6.2-sol, CI Gate green on that head; ce1665d9e on main, branch deleted.
- [machinery#2275](https://github.com/agentic-machinery/machinery/issues/2275) Review brief: block only on findings with a reachable trigger and origin; calibrate P2 versus P3. PRs: machinery#2276 (merged).
  - AC-01: agents_extensions/shared/skills/review-loop/references/policy.md section 3 rules 1-3 and the Calibration table; brief.md reply rules require trigger and origin. Security rule kept.
  - AC-02: Recorded evidence: PR 2276 APPROVED on head c2c23169 by gemini-4-neon-high, CI Gate green on that head; 252bd67dc on main, branch deleted.
  - Note: The 7-day before/after measurement named under Accountable driver has no result on this card. It is not an acceptance criterion.
- [machinery#2277](https://github.com/agentic-machinery/machinery/issues/2277) Docs: align workflow.md D-classes and ci-gate run-rerun default with merged changes. PRs: machinery#2278 (merged), machinery#2291 (merged).
  - AC-01: agents_extensions/shared/rules/workflow.md:712-746 matches learn-ukrainian test-quality.md D1-D7 in meaning; docs/runbooks/ci-gate.md:685 names the default and the exceptions.
  - AC-02: Recorded evidence: PR 2291 APPROVED on head 9d31d042 by gemini-4-neon-high, CI Gate green on that head; 99f0eeaf3 on main, branch deleted. PR 2278 likewise at 314ca894.
- [machinery#2279](https://github.com/agentic-machinery/machinery/issues/2279) Multi-server step 0b C1: SSH hands for a peer server behind the placement setting. PRs: machinery#2287 (merged), machinery#2295 (merged).
  - AC-01: tests/dispatcher/test_hands_ssh.py:535, :577, :613, :1177, :1349, :1362 cover names, seal, release, port forward, host key, private target. PR 2287 records 182 passed.
  - AC-02: Recorded evidence: PR 2287 APPROVED on head b3d492a5 by gpt-6.2-sol, CI Gate green on that head; d9a728eba on main, branch deleted. Closing comment records closeout OK.
  - Note: The fixed SSH options are at lu_machinery/dispatcher/hands_ssh.py:147-160. Carried findings F4 and F9 were moved to 2293 and fixed there.
- [machinery#2281](https://github.com/agentic-machinery/machinery/issues/2281) Test: routing consumer agreement burn assertion depends on wall-clock time and ejects queue candidates. PRs: machinery#2283 (merged).
  - AC-01: tests/api/test_routing_consumer_agreement.py:588 pins the ttl clock; all three approx() assertions in the file (:609, :610, :614) are in that pinned test.
  - AC-02: Recorded evidence: PR 2283 APPROVED on head f27f5518 by gemini-4-neon-high, CI Gate green on that head; 720305e79 on main, branch deleted.
- [machinery#2282](https://github.com/agentic-machinery/machinery/issues/2282) Test-prune evidence: keep child-process attribution, drop the completeness claim. PRs: machinery#2285 (merged), machinery#2268 (closed).
  - AC-01: test-prune/references/evidence.md and scripts/prune_evidence.py:289-296 mark child-starting tests unknown. Recorded evidence: run 47954848169, 5,445 of 34,135 attributed, 0 complete.
  - AC-02: Recorded evidence: PR 2285 APPROVED on head 9339caed by gemini-4-neon-high, CI Gate green on that head; fbc73df38 on main, branch deleted.
  - Note: One timing test that starts no child changed from fail to pass between the compared runs; the card explains it. Immaterial.
- [machinery#2289](https://github.com/agentic-machinery/machinery/issues/2289) Test-prune evidence: a test whose only child process is git runs no project code. PRs: machinery#2292 (merged).
  - AC-01: test-prune/scripts/prune_evidence.py:267-296 and prune_pytest_plugin.py:152-208; tests/agents_extensions/test_test_prune_evidence.py:93. Run 47973555924: 19,193 of 34,135 reclassified.
  - AC-02: Recorded evidence: PR 2292 APPROVED on head 48479532 by gpt-6.2-sol, CI Gate green on that head; f358d7e25 on main, branch deleted.
- [machinery#2293](https://github.com/agentic-machinery/machinery/issues/2293) SSH hands: sync before acknowledging uploads, release the requested run first, prune tombstones. PRs: machinery#2295 (merged).
  - AC-01: lu_machinery/dispatcher/hands_serve.py:538-562, :715-745, :753-765, :1103-1169; tests/dispatcher/test_hands_ssh.py:761, :839, :903, :1045.
  - AC-02: Recorded evidence: PR 2295 APPROVED on head 242fb445 by gemini-4-neon-high, CI Gate green on that head; 40dea8d6c on main, branch deleted.
- [machinery#2297](https://github.com/agentic-machinery/machinery/issues/2297) Routing budget: one stale usage source blanks every pool and fires a false critical alert. PRs: machinery#2298 (merged).
  - AC-01: lu_machinery/api/state_router.py:1659-1755, :2319-2321 (codexbar_stale_sources); tests/api/test_routing_budget.py:507. PR 2298 records the replay: Grok unknown, six pools with verdicts.
  - AC-02: Recorded evidence: PR 2298 APPROVED on head 78d9c231 by claude-opus-5-5, CI Gate green on that head; f9615905e on main, branch deleted.
- [machinery#2300](https://github.com/agentic-machinery/machinery/issues/2300) Dispatcher write boundary: select() fails for descriptors at or above 1024 and ejects merge groups. PRs: machinery#2301 (merged).
  - AC-01: git grep select.select on lu_machinery/dispatcher/write_boundary.py is empty; :1095 uses PollSelector. Recorded evidence: named test passed with descriptors at 1103 and 1115.
  - AC-02: Recorded evidence: PR 2301 APPROVED on head b960cbf9 by gpt-6.2-sol, CI Gate green on that head; 61af8733c on main, branch deleted.
- [machinery#2303](https://github.com/agentic-machinery/machinery/issues/2303) fix(dispatcher): wait with poll instead of select() at the 4 remaining sites. PRs: machinery#2306 (merged).
  - AC-01a: PollSelector at lu_machinery/common/test_slots.py:2541, dispatcher/agy_sandbox.py:2934, orchestration/dispatch_isolation.py:1050; no select.select left in those modules.
  - AC-01b **NOT MET** The census command prints nothing: It was empty at merge 2d676aa8f. Today it prints one line: lu_machinery/fleet_comms/peer_relay.py:643, added later by 108a224e0 (PR 2456).
  - AC-02: Recorded evidence: PR 2306 APPROVED on head 0c5630e8 by gpt-6.2-sol, CI Gate green on that head; 2d676aa8f on main, branch deleted.
  - Note: AC-01 is split in two. The new select.select call reads the relay's standard input (descriptor 0), so it cannot reach the 1024 limit; the gap is immaterial. No lint stops the pattern from coming back.
- [machinery#2308](https://github.com/agentic-machinery/machinery/issues/2308) feat(api): show AGY and Grok sign-in state with the Claude and Codex rows. PRs: machinery#2310 (merged).
  - AC-01: lu_machinery/api/account_logins.py:267-300, :333-334 share the existing probe runner. Recorded evidence: release 0.1.103 returned both rows as signed in (closing comment).
  - AC-02: Recorded evidence: PR 2310 APPROVED on head a25951c1 by claude-opus-5-5, CI Gate green on that head; 590608cd7 on main, branch deleted. Closing comment records closeout OK.
  - Note: Signed-out was proved only with fake CLIs. The closing comment leaves the real CLIs' signed-out exit codes to check later.
- [machinery#2311](https://github.com/agentic-machinery/machinery/issues/2311) fix(dispatcher): size admission reserves from measured worker memory. PRs: machinery#2320 (merged).
  - AC-01: dispatch_admission.py measured_class_reserves; docs/runbooks/admission-psi-shadow.md names source, 7-day window, 20-run minimum; tests/orchestration/test_dispatch_admission.py:4094, :4123, :4177.
  - AC-02: Recorded evidence: PR 2320 APPROVED on head 1ba42839 by gemini-4-neon-high, CI Gate green on that head; c9fde8bcc on main, branch deleted.
  - Note: The percentile was p95 at merge and is p50 for worker classes since 05c4f827 (PR 2979). The criterion does not fix the percentile.
- [machinery#2314](https://github.com/agentic-machinery/machinery/issues/2314) fix(tests): cap-guard test fixture waits with select() and fails above fd 1024. PRs: machinery#2318 (merged).
  - AC-01: git grep at merge 7c3f1aeaa is empty; tests/lib/test_claude_cap_guard.py:167 uses PollSelector. Recorded evidence: 210 tests passed above 1024, including the 61 cap-guard cases.
  - AC-02: Recorded evidence: PR 2318 APPROVED on head 612ab42f by claude-opus-5-5, CI Gate green on that head; 7c3f1aeaa on main, branch deleted.
  - Note: Same fault came back in a later test: tests/ci/test_semgrep_baseline.py:237 (84a87638, 2026-12-15) calls select.select on a pty descriptor and can fail above 1024. It needs its own small fix.
- [machinery#2315](https://github.com/agentic-machinery/machinery/issues/2315) feat(review): reshape code-review routing: Grok reviews, Sol not on Neon code. PRs: machinery#2326 (merged), lu#13822 (merged).
  - AC-01a: lu_machinery/config/model_catalog.yaml:1677 and :1695 exclude google for code and infra on both Sol routes. PR 2326 has the 88-row resolver table with Ukrainian rows unchanged.
  - AC-01b **NOT MET** Grok formal review is on, with the audit hook: Superseded: model_catalog.yaml:222 is false since 59187f1c (PR 2458, issue 2457). The audit setting (sample 20) is still at :226.
  - AC-02: Recorded evidence: PR 2326 APPROVED on head f255504f by gemini-4-neon-high, CI Gate green on that head; 5016783f8 on main, branch deleted.
  - Note: AC-01 is split in two. Grok review was delivered on 2026-12-08 and turned off on purpose on 2026-12-10 by issue 2457, so this is a later decision and not missing work.
- [machinery#2316](https://github.com/agentic-machinery/machinery/issues/2316) feat(review): findings block only with a reachable trigger and an origin in the change; round budget per work item. PRs: machinery#2324 (merged).
  - AC-01a: lu_machinery/review/record_cf_verdict.py:4312-4327; tests/test_record_cf_verdict.py:2609; review-loop policy.md section 3 with a Calibration table; brief.md reply rules.
  - AC-01b **NOT MET** Round budget spans the supersede chain: Superseded: 772f72ba (PR 2433, issue 2423) removed chain counting on purpose; policy.md section 4 now says each PR has its own budget.
  - AC-02: Recorded evidence: PR 2324 APPROVED on head 78dcd840 by gpt-6.2-sol, CI Gate green on that head; fc18e9705 on main, branch deleted. Closing comment records closeout OK.
  - Note: AC-01 is split in two. The chain budget shipped on 2026-12-08 and issue 2423 replaced it two days later with a one-round CTO extension on the same PR. The two sample examples were later trimmed to the calibration table.
- [machinery#2317](https://github.com/agentic-machinery/machinery/issues/2317) fix(dispatcher): placed runs fetch the pinned commit on the peer before prepare. PRs: machinery#2319 (merged).
  - AC-01: lu_machinery/dispatcher/hands_serve.py:492-508 and _fetch_commits :1193-1243; tests/dispatcher/test_hands_ssh.py:488.
  - AC-02: Recorded evidence: PR 2319 APPROVED on head 4b0d4ec6 by claude-opus-5-5, CI Gate green on that head; ba00b5587 on main, branch deleted. Closing comment records closeout OK.
- [machinery#2321](https://github.com/agentic-machinery/machinery/issues/2321) fix(tests): scratch read-only test reads its readiness marker before it is written. PRs: machinery#2323 (merged).
  - AC-01: tests/common/test_pytest_scratch_readonly.py:1109-1111, :1122-1132, :1151-1153 write a temp file then rename; :1263 asserts the marker is not empty.
  - AC-02: Recorded evidence: PR 2323 APPROVED on head 88aabca6 by claude-opus-5-5, CI Gate green on that head; b1b547323 on main, branch deleted.
- [machinery#2328](https://github.com/agentic-machinery/machinery/issues/2328) design: page credits line from an append-only contribution record (KubeDojo, Daily Dojo, A1). PRs: machinery#2335 (merged).
  - AC-01: docs/design/page-credits-line.md sections 3-10 and 13 cover schema, home, writer, backfill, rendering, Monitor, privacy, versioning, census commands and proposed cards.
  - AC-02: Recorded evidence: PR 2335 APPROVED on head c8fe4e2d by gemini-4-neon-high, CI Gate green on that head; fd30d268b on main, branch deleted. Closing comment records closeout OK.
  - Note: Follow-up cards: 2336 (closed), kube-dojo 4524 and learn-ukrainian 13823 (both open), so the credits line itself is still to be built on the sites.
- [machinery#2329](https://github.com/agentic-machinery/machinery/issues/2329) fix(dispatcher): size the admission test-burst pool from measured use. PRs: machinery#2754 (merged).
  - AC-01: docs/runbooks/admission-psi-shadow.md Calibration: p95 of 20 runs, 1.25 margin, 0.25 GiB floor; test_dispatch_admission.py:2336 and :4123. Replay table is in the PR 2754 body.
  - AC-02: Recorded evidence: PR 2754 APPROVED on head 51701f36 by claude-opus-5-5-high, CI Gate green on that head; f155505c1 on main, branch deleted.
  - Note: The replay found 0 refusals clearly fixed by the slot change and left 241 unknown, because the journal lacks the inputs. Later PRs 2987 and 2995 cut the idle burst charge to zero by default, which does meet the outcome.
- [machinery#2332](https://github.com/agentic-machinery/machinery/issues/2332) fix(state): owner questions close when answered and are never listed twice. PRs: machinery#2334 (merged), machinery#2350 (merged).
  - AC-01: lu_machinery/control_plane/driver_tracker.py:959-964, :1041-1091; tests/test_driver_tracker.py:488 and :527; cto/references/recipes.md:107-112 has the read-before-asking lines.
  - AC-02: Recorded evidence: PR 2350 APPROVED on head b0297da6 by claude-opus-5-5-high, CI Gate green on that head; 9877fb6ba on main, branch deleted. PR 2334 likewise at 853e1ed3.
  - Note: The first closure was wrong (the answer command failed on open asks); PR 2350 fixed that and main now records evidence before closing (driver_tracker.py:1061).
- [machinery#2339](https://github.com/agentic-machinery/machinery/issues/2339) experiment: measured harness trial on the KubeDojo lane (plan and telemetry baseline). PRs: machinery#2346 (merged), machinery#2340 (closed).
  - AC-01: docs/experiments/harness-trial-kubedojo.md sections 1-5 and Appendix A (collect and report commands with the script).
  - AC-02: Recorded evidence: PR 2346 APPROVED on head ba00f396 by gpt-6.2-sol, CI Gate green on that head; e1b47ca1b on main, branch deleted.
  - Note: The baseline table was not re-run here: it needs the private task store. The reviewer of record approved it. The trial itself was out of scope.
- [machinery#2343](https://github.com/agentic-machinery/machinery/issues/2343) fix(codex): session startup gate times out (rc=124) under load. PRs: machinery#2348 (merged).
  - AC-01: PR #2348 body: advisory probes ran before the gate on its deadline. agents_extensions/shared/hooks/session-setup.sh:1168-1175 now runs them after; test tests/hooks/test_session_setup_isolation.py:621
  - AC-02: PR #2348 head 5f422c7b: anthropic APPROVED, checks green, merged 3c5d2fa7
  - Note: The Verify line asked for a 3-day post-release check for rc=124; no result is recorded (not an AC). Ordering was shown with controlled inputs, not timings from the original incidents.
- [machinery#2345](https://github.com/agentic-machinery/machinery/issues/2345) fix(dispatcher): Grok formal reviews fail at setup with ValueError. PRs: machinery#2349 (merged), machinery#2354 (merged), machinery#2359 (merged), machinery#2363 (merged), machinery#2384 (merged).
  - AC-01: Release skew, reproduced in PR #2349; follow-ups ebc63ef0 and 89570a8b. Recorded evidence: a real read-only Grok review on 0.1.106 settled with a valid verdict
  - AC-02: lu_machinery/dispatcher/worker.py:2917 _provider_setup_refused, used at :4000, :4072 and :4416
  - AC-03: PR #2349 head 09e47118: google APPROVED, checks green, merged 161cfa12; PR #2384 head 550fb107: openai APPROVED, checks green, merged 87537c53
  - Note: Grok formal review was later switched off on purpose by #2457 (59187f1c), so this route is no longer in use.
- [machinery#2356](https://github.com/agentic-machinery/machinery/issues/2356) fix(routing): pause Gemini Neon formal reviews until the Gemini pool resets. PRs: machinery#2359 (merged), machinery#2489 (merged), machinery#2850 (merged).
  - AC-01: 418987e4 limited Neon to the ukrainian profile; resolver receipts are recorded in PRs #2359 and #2489
  - AC-02: APPROVED at head, CI Gate green: #2359 d060e820 openai merged 418987e4; #2489 9c3bbed4 openai merged ed5ba931; #2850 035bf04b anthropic merged 9598cbe3
  - AC-03: 9598cbe3 (#2850); lu_machinery/config/model_catalog.yaml:1764 review_profiles is [code, infra, ukrainian]
  - AC-04: ed5ba931 (#2489): model_catalog.yaml:1771-1780 pins --agy-account b; 8-cell receipt table in the PR body
  - AC-05: Recorded evidence, inferred: Neon verdict on #2562 at 4e1cb3e3 (12-12) while the account a seat was still ineligible, so only the b seat could qualify
  - Note: AC-05 is inferred: no comment names the account b seat for a verdict. The restore landed about 3 days after the reset date.
- [machinery#2368](https://github.com/agentic-machinery/machinery/issues/2368) Monitor names every alert our rules define (SecretAgeUnknown shows as unrecognized). PRs: machinery#2583 (merged).
  - AC-01: All 132 names in tests/api/fixtures/alert_rule_names.txt have entries in lu_machinery/api/ops_router.py:116ff; test tests/api/test_test_slots_route.py:163-186
  - AC-02: PR #2583 head b2b94a3e: google APPROVED, checks green, merged a3b94cb5
  - Note: Drift: 9 infra alert rules added 12-17 to 12-20, after the fix, have no text entry and would show as unrecognized. This is outside the staged-list AC, and a cross-repo guard was a non-goal.
- [machinery#2376](https://github.com/agentic-machinery/machinery/issues/2376) Code scanning alert 76: clear-text logging in the process report. PRs: machinery#2760 (merged).
  - AC-01: PR #2760 body traces source to sink; b405576d inlines the literal; code-scanning API shows alert 76 fixed at 2026-12-14T21:43:43Z
  - AC-02: PR #2760 head 9f5add41: google APPROVED, checks green, merged b405576d
- [machinery#2383](https://github.com/agentic-machinery/machinery/issues/2383) feat(dispatcher): two Gemini (AGY) accounts with per-account choice, meters and pacing. PRs: machinery#2385 (closed), machinery#2389 (merged).
  - AC-01: lu_machinery/agent_runtime/agy_accounts.py; tests/dispatcher/test_agy_accounts.py test_account_b_is_chosen_recorded_and_launched_on_its_own_login
  - AC-02: Pool agy:gemini:b covered in tests/dispatcher/test_agy_accounts.py; pool table in docs/runbooks/agy-accounts.md
  - AC-03: test_one_account_fleet_is_unchanged in tests/dispatcher/test_agy_accounts.py; PR #2389 body records an identical 50-line dry-run diff against main
  - AC-04: PR #2389 head a88348a6: openai APPROVED, checks green, merged f5ec9663
  - Note: Account b writes and its Claude/GPT pool moved to #2397, which is done.
- [machinery#2390](https://github.com/agentic-machinery/machinery/issues/2390) Advance product-consumer pin to the Grok-aware resolver test. PRs: machinery#2392 (merged).
  - AC-1: 29ac1a0c set the pin and comment; the 3 key tests exist as blobs at that lu commit
  - AC-2: Installed wheel job SUCCESS on #2392; PR #2392 head b164b1c3: openai APPROVED, checks green, merged 29ac1a0c
  - Note: The pin has since advanced, as normal.
- [machinery#2391](https://github.com/agentic-machinery/machinery/issues/2391) Rules: Neon joins the designated-approval council. PRs: machinery#2396 (merged).
  - AC-1: agents_extensions/shared/rules/core.md:22,127; operator-expectations.md:188-193; model-assignment.md:347-351; cto references/decisions.md:30
  - AC-2: core.md is 39790 bytes against the 40000 limit in tests/agent_runtime/test_runtime_rules_core_delivery.py:318; CI Gate green on #2396
  - AC-3: 38522284 changes no reviewer catalog; model-assignment.md near :351 says membership is not review of record
  - Note: The OpenAI council member was later changed by 10593a05 (#2544).
- [machinery#2393](https://github.com/agentic-machinery/machinery/issues/2393) Alert when a pool drain plan is stale. PRs: machinery#2394 (merged), infra#2016 (merged).
  - AC-1: infra 30e64c2f adds SubscriptionPoolDrainPlanStale (for 5m), labelled by pool; the annotation points to the gauges that hold the plan window and reset
  - AC-2: lu_machinery/api/subscriptions.py:842 plan_stale; lu_machinery/api/dashboards/subscriptions.html:466-473
  - AC-3: infra promtool case "stale drain plan not alerted" (30e64c2f); tests/api/test_routing_budget.py:638,826
  - Note: The alert names the gauges for the plan window and reset instead of printing their values.
- [machinery#2397](https://github.com/agentic-machinery/machinery/issues/2397) AGY account b: workspace-write and its own Claude/GPT pool. PRs: machinery#2398 (merged), machinery#2399 (merged), machinery#2453 (merged).
  - AC-1: d0d70f46: agy_sandbox.account_write_launcher reports agy_account_projection: verified; tests/dispatcher/test_agy_accounts.py runs it under bwrap
  - AC-2: lu_machinery/orchestration/dispatch_admission.py _meter_observation; docs/runbooks/agy-accounts.md
  - AC-3: PR #2399 kept agy_account_review_unsupported; fba0739f (#2453) later allowed reviews on b by policy, which the AC permits
  - AC-4: PR #2399 head 7043fec3: openai APPROVED, checks green, merged d0d70f46; runbook changed in the same PR
  - Note: The PR planned one real b write dispatch after release; I did not look for its result. The AC asks only for a canary and boundary tests.
- [machinery#2400](https://github.com/agentic-machinery/machinery/issues/2400) Review budget counts lesson-review dispatches as PR rounds. PRs: machinery#2401 (merged), machinery#2494 (merged).
  - AC-1: lu_machinery/review/record_cf_verdict.py:3473 review_dispatch_typed and :3488 is_pr_review_dispatch read typed record fields, never text
  - AC-2: tests/test_record_cf_verdict.py:1008
  - Note: The discriminator is the typed review fields, not one field called role; the closing comment accepted this.
- [machinery#2404](https://github.com/agentic-machinery/machinery/issues/2404) Landing lineage gate may count lesson-check runs on a PR as unpublished review runs. PRs: machinery#2407 (closed), machinery#2417 (merged), machinery#2879 (merged).
  - AC-01: Recorded evidence: 46 of 46 runs listed in PR #2407
  - AC-02: lu_machinery/review/review_lineage.py:635,717; tests/review/test_review_lineage_supersession.py near :336-372
  - AC-03: PR #2417 head b11a980d: openai APPROVED, checks green, merged a06d4b28
  - Note: 343d47da (#2879) later narrowed further, on purpose, which runs count as reviews.
- [machinery#2408](https://github.com/agentic-machinery/machinery/issues/2408) Review dispatch and CI rerun deadlock when required checks fail from runner loss before review. PRs: machinery#2412 (closed), machinery#2414 (merged).
  - AC-01: lu_machinery/dispatcher/checks.py:954-1053; tests/dispatcher/test_review_metadata.py test_review_admits_failed_checks_proven_ci_infrastructure_at_exact_head
  - AC-02: test_review_infra_exception_refuses_failing_test_node_or_unproven_failure, 7 cases, same test file
  - AC-03: PR #2414 head e816e5f5: openai+anthropic APPROVED, checks green, merged 502ae885
  - Note: Proven by replaying the runner-loss case; the original incident was not rerun.
- [machinery#2418](https://github.com/agentic-machinery/machinery/issues/2418) Release cut: remove the once-per-UTC-day release limit from the private release-cut helper. PRs: infra#2021 (merged), machinery#2427 (merged).
  - AC-01: infra fdf39000 removes the limit; no hotfix, daily or published_at check is left in the helper; v0.1.137, .138 and .139 share one day
  - AC-02: docs/decisions/2026-11-12-one-review-release-train.md Status line says item 2 is superseded
  - AC-03: infra#2021 head fb4a9fc7: openai APPROVED, checks green, merged fdf39000; PR #2427 head 1db61bd3: openai APPROVED, checks green, merged 2ad372b3
  - Note: Doc drift: #3012 later added automated release windows (docs/release.md:7-40), but that Status line still says there is no schedule or window.
- [machinery#2419](https://github.com/agentic-machinery/machinery/issues/2419) Admission: a hot Cursor Auto reading caps Grok write workers at 2. PRs: machinery#2432 (merged).
  - AC-01: lu_machinery/orchestration/dispatch_admission.py near :3299-3315; tests/orchestration/test_dispatch_admission.py:667 expects effective cap 8, telemetry=fresh
  - AC-02: Same test refuses Cursor at 2/2; also tests/orchestration/test_dispatch_admission.py:722
  - AC-03: PR #2432 head dc7416d3: anthropic APPROVED, checks green, merged 80242837
- [machinery#2420](https://github.com/agentic-machinery/machinery/issues/2420) Placement: read the placement settings from a default host path so --server works without an environment variable. PRs: machinery#2438 (merged).
  - AC-01: lu_machinery/dispatcher/placement.py:473-493; tests/dispatcher/test_placement_dispatch.py test_peer_dry_run_resolves_settings_from_the_selected_source
  - AC-02: Override case of the same test, and test_peer_refusal_names_missing_default_settings_file
  - AC-03: PR #2438 head 6f4e8569: xai+anthropic APPROVED, checks green, merged d75159fc
- [machinery#2421](https://github.com/agentic-machinery/machinery/issues/2421) Admission: count only live children against an orchestrator turn child cap. PRs: machinery#2431 (merged).
  - AC-01: lu_machinery/dispatcher/host_admission.py:967-1012 counts live children; tests/dispatcher/test_orchestrator_mode.py:2441 covers both cases
  - AC-02: PR #2431 head c3567ddc: xai APPROVED, checks green, merged b9ef7c70
- [machinery#2422](https://github.com/agentic-machinery/machinery/issues/2422) Rules: drop the per-test CTO approval; reviewers check that each new test names the defect class it catches. PRs: machinery#2427 (merged).
  - AC-01: git grep for that wording over agents_extensions and docs at 229d1905 returns nothing
  - AC-02: agents_extensions/shared/skills/review-loop/references/policy.md:58-62, rule 6
  - AC-03: PR #2427 head 1db61bd3: openai APPROVED, checks green, merged 2ad372b3
- [machinery#2423](https://github.com/agentic-machinery/machinery/issues/2423) Review budget: the CTO extends the same PR by one round with one recorded command. PRs: machinery#2433 (merged).
  - AC-01: tests/test_record_cf_verdict.py:1134; extend-budget command in review-loop references/policy.md:103-109
  - AC-02: tests/test_record_cf_verdict.py:1210
  - AC-03: PR #2433 head 8f65ed73: anthropic APPROVED, checks green, merged 772f72ba
  - Note: #2951 later added a separate ceiling on content rounds.
- [machinery#2424](https://github.com/agentic-machinery/machinery/issues/2424) PR issue link: a Low-tier PR can be its own card, and a missing membership audit falls back to the dispatch stream. PRs: machinery#2435 (closed), machinery#2444 (merged).
  - AC-01: lu_machinery/ci/pr_issue_link.py:200,265; tests/publish/test_pr_create_guards.py:379; tests/ci/test_pr_issue_link.py:125
  - AC-02: lu_machinery/orchestration/task_lifecycle.py:378,404; tests/orchestration/test_task_closeout.py:2568 covers unreadable, stale and missing
  - AC-03: PR #2444 head dccbf4df: openai+anthropic APPROVED, checks green, merged e3c23b1f
- [machinery#2426](https://github.com/agentic-machinery/machinery/issues/2426) chore(streams): register overflow root #2425 for the machinery epics stream. PRs: machinery#2430 (merged).
  - AC-01: lu_machinery/config/issue_streams.yaml:31; tests/orchestration/test_issue_streams_nested_program.py:87
  - AC-02: PR #2430 head 45c6b1a2: openai APPROVED, checks green, merged 74da7555
  - Note: 2425 has since filled its 100-child limit; 3151 is the newer overflow root.
- [machinery#2429](https://github.com/agentic-machinery/machinery/issues/2429) Host reboot gate notice fails on host context: primary repo root points at the product checkout. PRs: infra#2022 (merged), infra#2024 (merged).
  - AC-01: infra 4bdec1f1; infra tests/test_hramatka_iac_host_patching.py:394,450,463 checks the child environment
  - AC-02: infra#2022 head 64b1b8d7: xai APPROVED, checks green, merged 4bdec1f1; infra#2024 head e9c49eee: xai APPROVED, checks green, merged 40549686
  - Note: A successful gate run after the fix is recorded in the closing comment.
- [machinery#2434](https://github.com/agentic-machinery/machinery/issues/2434) Monitor: routing budget answers 503 "warming" for about two minutes after every restart. PRs: machinery#2442 (merged).
  - AC-01: lu_machinery/api/state_router.py:3734-3735 X-Snapshot-Restored; tests/api/test_routing_budget_warm_path.py:307
  - AC-02: Same test: stale:snapshot_expired, and the resolver withholds the seat
  - AC-03: PR #2442 head 07f36c94: anthropic+openai APPROVED, checks green, merged a8b97f7b
  - Note: The 10 s first-answer bound moved to #2446, which is done.
- [machinery#2437](https://github.com/agentic-machinery/machinery/issues/2437) Release cut: fold stray Unreleased changelog lines instead of refusing the cut. PRs: machinery#2443 (merged), machinery#2447 (merged).
  - AC-01: lu_machinery/release_cut.py:1969 fold_unreleased_notes; tests/test_release_cut.py:448 checks the line appears once in the published bodies
  - AC-02: tests/test_release_cut.py:209,238
  - AC-03: PR #2443 head 0d17104e: anthropic APPROVED, checks green, merged 9bb3f09e; PR #2447 head 4521230b: openai APPROVED, checks green, merged 280e3b0b
- [machinery#2439](https://github.com/agentic-machinery/machinery/issues/2439) Admission: a conserve plan for the grok pool does not hold Grok dispatches or reviews. PRs: machinery#2445 (merged).
  - AC-01: tests/orchestration/test_dispatch_admission.py:481 covers both modes and an unaffected codex run
  - AC-02: lu_machinery/review/reviewer_scheduler.py:270-283, lu_machinery/review/capacity.py:102; tests/review/test_review_capacity_rule.py:155-169
  - AC-03: PR #2445 head 46f71f8b: openai APPROVED, checks green, merged efdd7d18
- [machinery#2446](https://github.com/agentic-machinery/machinery/issues/2446) Monitor: first routing-budget request after restart costs 4-5 s (catalog cache reset and middleware). PRs: machinery#2791 (merged).
  - AC-01: Recorded evidence in PR #2791: 6.553, 6.043 and 6.624 s against a base of 9.4 to 10.5 s; tests/api/test_routing_budget_warm_path.py:554 guards it
  - AC-02: PR #2791 head 8808044e: anthropic APPROVED, checks green, merged 8da213c5
- [machinery#2457](https://github.com/agentic-machinery/machinery/issues/2457) Catalog: turn Grok formal review off (routing policy 2026-12-10). PRs: machinery#2458 (merged).
  - AC-01: lu_machinery/config/model_catalog.yaml:222 formal_review_eligible false; PR #2458 body records four risk levels with Grok excluded
  - AC-02: lu_machinery/review/contract_canary.py:404-408; tests/review/test_contract_canary_paths.py:209,218
  - AC-03: PR #2458 head b506650d: anthropic APPROVED, checks green, merged 59187f1c
- [machinery#2460](https://github.com/agentic-machinery/machinery/issues/2460) Release canary: choose provider accounts from runtime config (cut blocked on an exhausted account). PRs: machinery#2461 (merged).
  - AC-01: lu_machinery/config/contract_canary_accounts.yaml sets codex to b-sub; read by contract_canary.py:413 and release_cut.py:2377-2382
  - AC-02: tests/review/test_contract_canary_paths.py:442 (override and removal); tests/test_release_cut.py:1299 (preflight)
  - AC-03: PR #2461 head e7df878e: anthropic APPROVED, checks green, merged 6350a46c
- [machinery#2463](https://github.com/agentic-machinery/machinery/issues/2463) Admission: Codex account with weekly allowance used up but credits left is refused as exhausted. PRs: machinery#2467 (merged).
  - AC-01: lu_machinery/orchestration/dispatch_admission.py:3507,3516; tests/orchestration/test_dispatch_admission.py:1011
  - AC-02: tests/orchestration/test_dispatch_admission.py:1096
  - AC-03: Recorded evidence on #2511: at 0% allowance, workers sent to that account on 12-11 were admitted and ran on 0.1.112, which contains 162a614c
  - Note: The closing comment does not quote the dispatch log line that AC-03 asked for; the fact is recorded on #2511 instead.
- [machinery#2468](https://github.com/agentic-machinery/machinery/issues/2468) Read-only and AGY sandboxes: relay Monitor API reads and GitHub issue search. PRs: machinery#2567 (closed), machinery#2575 (merged).
  - AC-01: lu_machinery/dispatcher/agy_sandbox.py:2712-2714; tests/dispatcher/test_write_boundary.py:2700,2798,2946; PR #2575 records a live relay check
  - AC-02: lu_machinery/dispatcher/agy_sandbox.py:144-162; tests/dispatcher/test_write_boundary.py:2402,2462
  - AC-03: Containment tests remain in tests/dispatcher/test_write_boundary.py (e.g. :848); CI Gate green on #2575
  - Note: PR #2575 said a read-only dispatch on the released build was still due. None is recorded: the proof is boundary tests plus a live check of the relay itself.
- [machinery#2471](https://github.com/agentic-machinery/machinery/issues/2471) Prepaid API credit pools: show route and spend, alert before credit expires unspent. PRs: machinery#2474 (closed), machinery#2480 (merged).
  - AC-01: tests/api/test_routing_budget.py:1271
  - AC-02: lu_machinery/api/subscriptions.py:723,1404; tests/api/test_routing_budget.py:1399
  - AC-03: Recorded evidence: the closing comment shows route, usage and balance on 0.1.115
  - Note: Measured burn moved to #2482 and #2487. The signal is a routing-budget field; I found no alert rule for it, and the AC allows either.
- [machinery#2477](https://github.com/agentic-machinery/machinery/issues/2477) Codex adapter: classify the API-credits-benefit refusal as a typed billing refusal. PRs: machinery#2758 (merged).
  - AC-01: lu_machinery/agent_runtime/adapters/codex_events.py:47-50; tests/agent_runtime/test_codex_exec_stream.py:91-101,157; PR #2758 head 52a14d61: google APPROVED, checks green, merged 29da52ab
  - Note: It maps to the existing rate_limited code, not a new billing-specific one.
- [machinery#2490](https://github.com/agentic-machinery/machinery/issues/2490) Lane health per account: one API key out of credit marks the whole Claude lane unhealthy. PRs: machinery#2762 (merged).
  - AC-01: lu_machinery/api/lane_health.py:379,414; tests/api/test_lane_health.py:786,829
  - AC-02: tests/api/test_lane_health.py test_only_newer_positive_account_credit_reading_restores_health and test_exhausted_key_cannot_poison_shared_spawn_health_or_other_reviewers
  - AC-03: lu_machinery/dispatcher/admission.py:213; tests/dispatcher/test_admission_ports.py:170
- [machinery#2491](https://github.com/agentic-machinery/machinery/issues/2491) Show why the AGY account b Neon review seat is offered or not on each host. PRs: machinery#2489 (merged).
  - AC-01: lu_machinery/review/reviewer_resolver.py:1743-1760 (ed5ba931) excludes the seat with that code; closeout_cli.py puts the trace in the receipt
  - AC-02: tests/review/test_model_catalog_roles.py:608-627
  - Note: The reason text is fixed: "binding, login or recent rate limits". It does not say which one applied. The work landed in #2489, which was never linked to this issue.
- [machinery#2492](https://github.com/agentic-machinery/machinery/issues/2492) Admission: check reviewer-seat qualification at every review tier. PRs: machinery#2755 (merged).
  - AC-01: f834310e: lu_machinery/dispatcher/checks.py near :711 also triggers on args.require_review_verdict
  - AC-02: tests/dispatcher/test_review_metadata.py:540 expects refusal_reason review_reviewer_ineligible
- [machinery#2493](https://github.com/agentic-machinery/machinery/issues/2493) Review budget: census and editorial pins on unpushed heads consume the review-of-record budget. PRs: machinery#2494 (merged).
  - AC-01: lu_machinery/review/record_cf_verdict.py:3485-3488 SEAT_ONLY_REVIEW_FLAGS
  - AC-02: tests/review/test_capability_charge.py:530
  - AC-03: tests/review/test_capability_charge.py:587,608,644
  - Note: Skipping the gate itself for seat-only dispatches moved to #2499, which is done.
- [machinery#2495](https://github.com/agentic-machinery/machinery/issues/2495) CTO skill: check a gate claim breadth before relaying; owner bot messages only through the send helper. PRs: machinery#2496 (merged), infra#2039 (merged).
  - AC-01: agents_extensions/shared/skills/cto/references/decisions.md:110-114
  - AC-02: 2201ad8b added the rule. After a later rewrite, cto SKILL.md near :74 says to send through a bot with the CTO helper in the private operations doc
  - AC-03: The two-file diff of cd07a3c0 has neither
  - Note: Today's SKILL.md keeps the helper instruction but no longer has the explicit ban on a plain Fleet publish; 71fff334 (#2620) shortened it.
- [machinery#2499](https://github.com/agentic-machinery/machinery/issues/2499) Review budget: skip the gate for seat-only dispatches and state the charging rule in the policy. PRs: machinery#2503 (merged).
  - AC-01: lu_machinery/dispatcher/cli.py:550,1780; tests/dispatcher/test_review_attempt.py:203
  - AC-02: review-loop references/policy.md:88-90: a dispatch typed only by --review-author-model charges nothing
  - Note: The policy wording was rewritten later but keeps the same meaning.
- [machinery#2510](https://github.com/agentic-machinery/machinery/issues/2510) Codex dispatch-turn orchestrators fail lane hydration (no launcher lease). PRs: machinery#2512 (merged).
  - AC-01: lu_machinery/session_canary/shared_hydration.py:342,374; tests/session_canary/test_shared_hydration.py:245, matching-claim case
  - AC-02: The same parametrized test covers mismatched, prior-run, expired, inactive, missing-identity and monitor-unreachable cases
  - AC-03: Launcher tests remain at tests/session_canary/test_shared_hydration.py:204,435,454; CI Gate green on #2512
  - AC-04: PR #2512 head f22a4bb4: google APPROVED, checks green, merged 280e0b0e
- [machinery#2511](https://github.com/agentic-machinery/machinery/issues/2511) Reviewer resolver ignores Codex account credits that dispatch admission honours. PRs: machinery#2514 (merged).
  - AC-01: lu_machinery/fleet/credit_lane.py:1705 codex_credit_relief, called at reviewer_resolver.py:2046 and capacity.py:154; tests/orchestration/test_dispatch_admission.py:935
  - AC-02: Cases stale_fetch, missing_balance, zero_balance, negative_balance and unverified of the same test
  - AC-03: Shared function lu_machinery/fleet/credit_lane.py:1705 codex_credit_relief; the test at :935 compares both decisions
  - AC-04: PR #2514 head 2b4b52ab: google APPROVED, checks green, merged c3a21e31
- [machinery#2518](https://github.com/agentic-machinery/machinery/issues/2518) Long-running sandboxed workers lose Fleet Comms after a mid-run binding file replacement. PRs: machinery#2519 (closed), machinery#2523 (merged).
  - AC-01: PR #2523 body: an atomic replace detaches the file bind mount, so the read falls through to the host file
  - AC-02: lu_machinery/dispatcher/agy_sandbox.py:856-878; tests/dispatcher/test_agy_sandbox_host_binding.py:1071
  - AC-03: tests/dispatcher/test_agy_sandbox_host_binding.py:795,1631
  - AC-04: PR #2523 head 5b1d9427: openai APPROVED, checks green, merged 5863ae9f
- [machinery#2525](https://github.com/agentic-machinery/machinery/issues/2525) Monitor: explain the Fleet worker row with unknown freshness. PRs: machinery#2532 (merged).
  - AC-01: lu_machinery/api/fleet_workers_collect.py:928-942 sets reason observer_only or worker_report_missing; fleet.html:197-218 renders them and names Infra. Test: tests/api/test_fleet_workers_unmocked.py:161
  - AC-02a: tests/api/test_fleet_dashboard_contract.py:87 covers observer, fresh reporter and missing report; collector adds an unreported attention entry
  - AC-02b: Recorded evidence: #2532 head 79008f64: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 953ba26e; on main
  - Note: PR #2532 left the installed-Monitor check for after deployment and the closing comment cites only tests. #2596 later records a comparison of Fleet with the dispatcher list (16 of 16). The Monitor was not reachable from this audit.
- [machinery#2527](https://github.com/agentic-machinery/machinery/issues/2527) Align code-quality headline review rounds with the reviewer-author scorecard. PRs: machinery#2816 (merged).
  - AC-01: tests/api/test_model_stats.py:5273 asserts prs 1, first_round_approved 0.0, rounds_per_pr 2.0 and round_1/round_2_plus for windows and page_windows
  - AC-02: Same test: explicit-PR history gives (1, 0.0, 2.0) and the legacy authors rows keep their explicit-PR-only values; code from ee8efd73 still on main
  - AC-03: Recorded evidence: #2816 head 15759754: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged ee8efd73; on main
- [machinery#2528](https://github.com/agentic-machinery/machinery/issues/2528) Refresh product-pin provenance when release bookkeeping advances the pin. PRs: machinery#2892 (merged).
  - AC-01: lu_machinery/release_cut.py:5019 update_product_consumer_pin; release PR commit f79fec0a replaced both the Pinned line and the commit line
  - AC-02: tests/test_release_cut.py:5782 covers same-sha, no-product-commit and concurrent-edit; the function returns the text unchanged for the same SHA
  - AC-03: Recorded evidence: #2892 head ddf32837: APPROVED by gpt-6.2-sol, CI Gate SUCCESS, merged ff971445; on main
  - Note: Seen working in a later real release cut (0.1.141).
- [machinery#2529](https://github.com/agentic-machinery/machinery/issues/2529) Initialize the shared Monitor header on AI Accounts. PRs: machinery#2603 (merged).
  - AC-01: lu_machinery/api/dashboards/ai-accounts.html:8-21 loads machinery.js, topbar and theme-toggle; machinery.js:168-218 reads, applies and stores machinery-theme; initChrome runs on DOMContentLoaded
  - AC-02: machinery.js:656 initChrome mounts one owner-waits section per page. Recorded evidence: closing comment reports one request per load, three tables rendered, no exceptions
  - AC-03: Recorded evidence: #2603 head 9d05a0b5: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 8e0c0a5e; on main
  - Note: Auto is now labelled System.
- [machinery#2530](https://github.com/agentic-machinery/machinery/issues/2530) Keep AI Accounts fixture reporting fail-closed on symlink loops. PRs: machinery#2656 (merged).
  - AC-01: lu_machinery/api/ai_accounts.py:147 catches OSError, RuntimeError and ValueError and returns None; tests/api/test_ai_accounts.py:350 runs both loop forms
  - AC-02: The change is one except clause (0eaa0b98); unconfigured reporting still returns an empty dict at ai_accounts.py:125 and test_unconfigured_reporting_reads_dispatch_spend_estimate remains
  - AC-03: Recorded evidence: #2656 head 8d05fb9c: APPROVED by gpt-6.2-sol, CI Gate SUCCESS, merged 0eaa0b98; on main
- [machinery#2540](https://github.com/agentic-machinery/machinery/issues/2540) Review recorder: carry non-security P2 findings in every round (decision C-10586 part 1). PRs: machinery#2550 (merged), machinery#2543 (closed).
  - AC-01: lu_machinery/review/record_cf_verdict.py:4248-4284 (_carry_p2_profile, _carried_p2); tests/review/test_verdict_parser.py:216, 307, 360, 440 cover carry and all blocking cases
  - AC-02: review-loop references/policy.md:66-72 holds the blocks/carries table, SKILL.md:121 and brief.md:39 link to it, _dispatch_wrappers.py:405-413 tells reviewers the same
  - AC-03: Recorded evidence: #2550 head f969ae0d: APPROVED by gpt-6.2-sol, CI Gate SUCCESS, merged a78d3d17; on main
  - Note: The skill text was rewritten by 4575ec07 (#2853); the carry rule survives. First attempt #2543 closed unmerged.
- [machinery#2548](https://github.com/agentic-machinery/machinery/issues/2548) Known issue from PR #2541: Monitor request paths still resolve filesystem paths (F13). PRs: machinery#2638 (merged).
  - AC-01a: lu_machinery/api/monitor_context.py:75-77 uses resolve_path for project root and tasks dir; tests/api/test_context_cost.py has both symlink-loop tests
  - AC-01b: de261a24 moved the root and cache-key resolves. No async def in lu_machinery/api calls resolve or realpath directly (AST scan). Live file checks remain, each justified in the #2638 census
  - AC-02: Recorded evidence: #2638 head 2cd18ba9: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged de261a24; on main
  - Note: Read literally, AC-01 also covers live containment and worktree checks that still resolve per request (for example worktrees_router.py:221,240, in a worker thread). #2638 kept them with reasons and review accepted that. The closing note "only 2 resolve_path calls left" does not count them.
- [machinery#2552](https://github.com/agentic-machinery/machinery/issues/2552) fix(review): resolver reads per-account headroom and Codex credits (Codex a, Opus on AGY b). PRs: machinery#2554 (merged).
  - AC-01: tests/review/test_luna_max_routing_contract.py:2725 pins both cases; reviewer_scheduler.py and reviewer_resolver.py code from db4d58bc is still on main
  - AC-02: tests/review/test_luna_max_routing_contract.py:2831 (both directions) and tests/agent_runtime/test_model_pause.py:682
  - AC-03: Recorded evidence: #2554 body has the receipt for snapshot 2026-12-11T23:50:06Z with --codex-account sub and --agy-account b
  - AC-04: Recorded evidence: #2554 head c6cef527: APPROVED by gpt-6.2-sol, CI Gate SUCCESS, merged db4d58bc; on main
- [machinery#2553](https://github.com/agentic-machinery/machinery/issues/2553) design(guard): parser differential spike and packaging plan for the #2497 redesign. PRs: machinery#2555 (merged).
  - AC-01: docs/design/guard-parser-spike/report.md section 3.3 has 76 case rows, 3.4 has 52, 3.2 is the misparse catalog with the AST restriction for each
  - AC-02: docs/design/guard-parser-spike/report.md sections 5.2 and 5.3 cover release_cut.py, installed-wheel, clean-machine drill, wheel tags, reproducible build and the PyPI decision
  - AC-03: docs/design/guard-parser-spike/report.md section 6: shfmt v3.15.0 with a typed AST policy and a two-PR rollout
  - AC-04: Recorded evidence: #2555 head 2cf6b64b: APPROVED by gpt-6.2-sol, CI Gate SUCCESS, merged 8d073896; on main
  - Note: Packaging continued in #2621; the guard itself is still open in #2497.
- [machinery#2556](https://github.com/agentic-machinery/machinery/issues/2556) feat(credits): allow gpt-6.3-astra on the Codex credit lanes (#2544 deferred part). PRs: machinery#2557 (merged).
  - AC-01: lu_machinery/config/credit_lanes.yaml lists it on both lanes; tests/fleet/test_credit_lane.py:107 pins both lanes and the refusal of gpt-6.2-astra
  - AC-02: Recorded evidence: #2557 body gives the command and 58 passed at product commit 5b97ea85, plus the Installed wheel job pass
  - AC-03: Recorded evidence: #2557 head 9c61fed3: APPROVED by gpt-6.2-sol, CI Gate SUCCESS, merged 55eae25c; on main
- [machinery#2559](https://github.com/agentic-machinery/machinery/issues/2559) Release cut: accept --agy-account in the automatic review invocation. PRs: machinery#2561 (merged).
  - AC-01: lu_machinery/release_cut.py:440-441 allows the flag and :550 checks AGY_ACCOUNT_LABELS; the test added by fdf54bbe loops over all review_ladders candidates
  - AC-02: lu_machinery/release_cut.py:546 refuses flags outside _DISPATCH_REVIEWER_FLAGS; the same test in tests/test_release_cut.py keeps the refusal cases
  - AC-03: Recorded evidence: #2561 head 4192d765: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged fdf54bbe; on main
  - Note: AC-03 stayed unticked in the body, waiting for a settlement receipt; approval, CI Gate and merge are proven.
- [machinery#2563](https://github.com/agentic-machinery/machinery/issues/2563) guard spike harness: handle non-dict Stmts and empty shfmt --version (PR #2555 F11, F12). PRs: machinery#2637 (merged).
  - AC-01: docs/design/guard-parser-spike/test_spike_harness.py:199 and :214 test both; the fix from 3d9af674 is still in spike_harness.py
  - AC-02: Recorded evidence: #2637 head e76b68ae: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 3d9af674; on main
- [machinery#2566](https://github.com/agentic-machinery/machinery/issues/2566) Dispatcher: let an orchestrator lead read the review of its child-authored PR (review_not_of_parent_branch). PRs: machinery#2568 (merged).
  - AC-01: lu_machinery/dispatcher/worker.py:4675 _orchestrator_review_refusal; tests/dispatcher/test_task_store_records.py:1129, 1135, 1168 and 1182 cover allowed and refused cases
  - AC-02: Recorded evidence: #2568 head 098ccc96: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged fe5c5406; on main
- [machinery#2572](https://github.com/agentic-machinery/machinery/issues/2572) Work GitHub cache: one failed PR detail read can mark another PR incomplete (nondeterministic test failure). PRs: machinery#2574 (merged).
  - AC-01: tests/work/test_github_rest_cache.py:63-66 pins the adapter clock; #2574 body names the real 2 s collection deadline as the cause and reproduces it with a 3 s clock jump
  - AC-02: Recorded evidence: #2574 head 9c7b8680: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 104627e1; on main
  - Note: The defect was in the test fixture, not in the cache code.
- [machinery#2576](https://github.com/agentic-machinery/machinery/issues/2576) Stalled-work scan: a remote head with no local Git object stops routing of every other stall. PRs: machinery#2588 (merged).
  - AC-01: lu_machinery/orchestration/stalled_work.py:670-677 and :777 (needs_git_evidence); tests/orchestration/test_stalled_work.py:377 mixed scan, :336 unresolved ancestry
  - AC-02: Recorded evidence: #2588 head 70fc7173: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 0baf42bd; on main
- [machinery#2577](https://github.com/agentic-machinery/machinery/issues/2577) Error digest: keep route template and response status on slow Monitor request warnings. PRs: machinery#2587 (merged).
  - AC-01: lu_machinery/ops/error_digest.py:169-184 renders route and status class; tests/ops/test_error_digest.py:78 checks 2xx, 4xx and 5xx rows and that sensitive values are absent
  - AC-02: Recorded evidence: #2587 head ba72619f: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 8cc2ee37; on main
- [machinery#2578](https://github.com/agentic-machinery/machinery/issues/2578) Work projection refresh exceeds its wait bound (stale board or 504). PRs: machinery#2602 (merged), machinery#2686 (merged), machinery#2841 (merged).
  - AC-01: Recorded evidence: #2602 names delegate inventory (4.70 of 5.92 s), #2686 ledger decoding (8.71 to 4.41 s, 5 s bound) with typed stale, 503 and 504 results
  - AC-02: Recorded evidence: #2602 head afd3d911: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 53fdd00b; #2686 head 8d2f6e27: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 3c92d2e7; on main
  - Note: Superseded: 0240cc70 (#2841, 2026-12-15) removed the Work API routes, work_router.py and tests/work/test_work_api.py, so the fixed code is no longer on main. #2686 also recorded one 5.29 s first request with variable upstream reads.
- [machinery#2579](https://github.com/agentic-machinery/machinery/issues/2579) Monitor subscriptions: Grok usage probe fails with a masked reason. PRs: machinery#2607 (merged).
  - AC-01: #2607 records all four failures as HTTP 503; lu_machinery/api/subscriptions.py:166,579 emits grok_usage_http_503; fixture at tests/api/test_codexbar_usage.py:2710
  - AC-02: Recorded evidence: #2607 head d104723c: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged cec869aa; on main
- [machinery#2581](https://github.com/agentic-machinery/machinery/issues/2581) Delegate task cache: schema setup and writes run on the slow request path. PRs: machinery#2616 (merged), lu#13893 (merged).
  - AC-01: Recorded evidence in #2616: cold 912 to 151 ms, dirty 922 to 156 ms, 3/3 row matches each. delegate_router.py:112,378,1163 on main; test_delegate_router_cache.py:379
  - AC-02: Recorded evidence: #2616 head ab175cab: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 00bc59c4; on main
- [machinery#2582](https://github.com/agentic-machinery/machinery/issues/2582) Stalled-work scan cannot read Monitor turn lease state (RemoteUnreachableError). PRs: machinery#2605 (merged).
  - AC-01a **NOT MET** Cause of the two historical failures (timeout or connection) named from the journals: #2605 body: the historical exception subtype is unknown because the previous version discarded it. The box is ticked all the same
  - AC-01b: session_supervisor/remote.py:161 sets timeout or connection_failure; stalled_work.py:767 reports it; tests/orchestration/test_stalled_work.py:850; #2605 records a live read of 42 of 42 leases
  - AC-02: Recorded evidence: #2605 head 14a8fa24: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged e4b7952a; on main
  - Note: Immaterial gap: the old failures cannot be classified any more because the evidence was never kept. The outcome (typed reason, no action on an unread lease) is on main.
- [machinery#2584](https://github.com/agentic-machinery/machinery/issues/2584) Codex exec rejections lose their reason (CreateProcess Rejected). PRs: machinery#2612 (merged).
  - AC-01: lu_machinery/dispatcher/providers/codex.py:130 exec_rejection_reason, telemetry/emit.py:390, digest use of it; tests/ops/test_error_digest.py test_rejected_commands and test_rejection_does_not_merge
  - AC-02: Recorded evidence: #2612 head 6896b61a: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 6146cfea; on main
- [machinery#2585](https://github.com/agentic-machinery/machinery/issues/2585) Worker NOT_FOUND errors do not name the provider operation. PRs: machinery#2609 (merged).
  - AC-01: lu_machinery/dispatcher/providers/agy.py:546-557 classifies the 404 with streamGenerateContent or operation unknown; tests/dispatcher/test_agy_readonly_inputs.py:704, 789, 802
  - AC-02: Recorded evidence: #2609 head c92f3f1b: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged f6a77dd8; on main
  - Note: The original failed run kept no provider log, so the operation was confirmed from a redacted capture of the same failure kind (#2609 body). One P3 note on attribution to a different request was carried.
- [machinery#2586](https://github.com/agentic-machinery/machinery/issues/2586) known-issue(#2571 F1): AI accounts warming waits record false slow-request warnings. PRs: machinery#2628 (merged).
  - AC-01: lu_machinery/api/state_helpers.py:649 wraps the bounded wait in planned_wait; test_cold_accounts_request_does_not_wait_for_task_inventory checks both surfaces; census in #2628 body
  - AC-02: Recorded evidence: #2628 head 35c727c4: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 61d6bd16; on main
- [machinery#2589](https://github.com/agentic-machinery/machinery/issues/2589) task_closeout: bind a replacement PR after the predecessor PR closed unmerged; repository read fails from the default root. PRs: machinery#2606 (merged).
  - AC-01: task_closeout.py:212 passes the repository; task_lifecycle.py:1492 checks the closed-unmerged proof; tests/orchestration/test_task_closeout.py:1263 (byte equality) and :1631
  - AC-02: Recorded evidence: #2606 head 5757d047: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 68b7d187; on main
- [machinery#2590](https://github.com/agentic-machinery/machinery/issues/2590) Monitor home: Put the oldest owner decision and a saved theme switch on Monitor home. PRs: machinery#2603 (merged), machinery#2821 (merged).
  - AC-01: All 14 dashboard pages load machinery.js with topbar and theme-toggle; machinery.js:656 mounts one section; home reads it from the brief. Recorded live check of 13 pages in the issue body
  - AC-02: machinery.js:321-360 with the 5 s Date lag allowance from 83f385f0; tests/api/test_journal_router.py:1074, 1434, 1507; recorded live check: 20 fresh reads, none unverified
  - AC-03: machinery.js:8-9 and :168-218: auto removes the key, a storage failure shows a notice, no override follows the system colour setting
  - AC-04: Recorded evidence: #2603 head 9d05a0b5: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 8e0c0a5e; #2821 head 487c4787: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged 83f385f0; on main
  - Note: AC-02 first failed on the running Monitor and was fixed by #2821 before closing. The News page was added later and carries the same header.
- [machinery#2591](https://github.com/agentic-machinery/machinery/issues/2591) Monitor home: Configure named projects once for home, Projects and human-facing reads. PRs: machinery#2623 (merged).
  - AC-01: lu_machinery/config/fleet_repos.yaml has the lu and kd monitor blocks; orchestration/fleet_repos.py:164-204 validates fields; no project name found in machinery.js
  - AC-02: milestones, journal, git_hygiene, model_stats and delegate routers use view=monitor; tests/test_fleet_repos.py:60,67 and tests/api/test_milestones_router.py:35
  - AC-03: tests/api/test_git_cleanup_router.py:35 and tests/api/test_panel_data_hygiene.py:418 check hidden and private rows
  - AC-04: projects.html code from b1b06d35 is on main (151 of 163 added lines); recorded evidence: 30 of 30 width and theme combinations with a third project
  - AC-05: Recorded evidence: #2623 head 21d31a33: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged b1b06d35; on main
- [machinery#2592](https://github.com/agentic-machinery/machinery/issues/2592) Monitor home: Complete the daily brief and give agents the same evidence. PRs: machinery#2834 (merged), machinery#2843 (merged).
  - AC-01: lu_machinery/api/main.py:2100 before the static files, Cache-Control no-store; tests/api/test_orient_steering.py:747 (starts no collection) and :862 (local guard)
  - AC-02: lu_machinery/api/dashboards/index.html brief sections; tests/api/test_orient_steering.py:897, 1021 and tests/api/test_panel_data_hygiene.py:418
  - AC-03a: index.html:113 and :1091 fetch the 24h Journal; :669-680 disclose truncated, partial and stale; tests/api/test_orient_steering.py:1107, 1446
  - AC-04a: index.html sourceFreshness and briefSectionState expire sections in the open tab; Recorded evidence: issue body, proved on the merged code of #2834
  - AC-03b/04b **NOT MET** Catch-up marker, fixed place per project, pause control, held-back arrivals: Not built. Dropped by a recorded decision of 2026-12-15 in the issue body ("Dropped by decision") and the closing comment
  - AC-05: Recorded evidence: #2834 head d7fde10e: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged 5c73162c; #2843 head 50bb6d75: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged 69399f2c; on main
  - Note: Four extras were dropped by a recorded decision, so they are not an open gap.
- [machinery#2593](https://github.com/agentic-machinery/machinery/issues/2593) Monitor home: Show which quota or credit limit arrives first. PRs: machinery#2821 (merged).
  - AC-01a: lu_machinery/api/ai_accounts.py build_limits; tests/api/test_ai_accounts.py:442 and :541 ($18 at $2/h leaves $6, at $4/h is $6 short; stale and lower-bound refused)
  - AC-01b **NOT MET** Label the local spending control hypothetical: No spending control exists: git grep for hypothetical, scenario and range inputs in the dashboards finds nothing, and git log -S shows no such label was ever added
  - AC-02: ai_accounts.py:147 (from #2656); routing.html:265 falls back to Work description unavailable; tests/api/test_runtime_routing_window.py:251, 337
  - AC-03: subscriptions.html:97-123 renders amounts and times as text; ai-accounts.html:37 says pools are global. Recorded evidence: 30 screenshots with hashes in #2821
  - AC-04: Recorded evidence: #2821 head 487c4787: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged 83f385f0; on main
  - Note: Immaterial gap: the hypothetical spending control from the mockup was never built, so there is nothing to mislabel, but neither the issue nor #2821 says it was dropped.
- [machinery#2594](https://github.com/agentic-machinery/machinery/issues/2594) Monitor home: Separate work failures from reporting failures. PRs: machinery#2819 (merged).
  - AC-01: tests/api/test_telemetry_query_api.py:2158 and tests/telemetry/test_telemetry_query.py:1089 separate work failures, refused starts and reporting faults
  - AC-02: tests/telemetry/test_telemetry_query.py:1255 (no double count); telemetry.html:1302-1304; telemetry_router.py:912 reuses the TokenDataStale copy; tests/api/test_test_slots_route.py:207
  - AC-03: Recorded evidence: #2531 was still open when this closed on 2026-12-15; it was closed separately on 2026-12-16
  - AC-04: Recorded evidence: #2819 head e47c038a: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged 5ed588ac; on main
  - Note: The 24 h post-install series check named in AC-03 was never claimed as passed: #2531 closed on 2026-12-16 with its remaining proof steps dropped by decision.
- [machinery#2595](https://github.com/agentic-machinery/machinery/issues/2595) Monitor home: Keep current project progress usable during history gaps. PRs: machinery#2828 (merged).
  - AC-01: tests/api/test_milestones_router.py:844 replays the #2526 histories with reorder, omission and UTC rollover; projects.html:251-271 ages them separately
  - AC-02: projects.html:933-975 (Covered - no activity, Not read, Stale history, Incomplete repository coverage) and :1166 (Source not selected); redirect test test_milestones_router.py:323
  - AC-03: Recorded evidence: #2828 head bb6621f4: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged 4ac4faa5; on main
  - Note: The collector cause stayed with #2526.
- [machinery#2596](https://github.com/agentic-machinery/machinery/issues/2596) Monitor home: Lead Fleet with workers and Comms with unresolved deliveries. PRs: machinery#2830 (merged).
  - AC-01: fleet.html:197-274 names Infra and excludes missing reports from totals; tests/api/test_fleet_dashboard_contract.py:123
  - AC-02: lu_machinery/api/comms_router.py:755-802 pins event_set_version and reports event_set_changed; tests/api/test_fleet_dashboard_contract.py:187
  - AC-03: fleet.html:270-274 and comms.html render states as text; code from ec6b3365 is on main. Recorded evidence: five-minute watch with no false STALE marks
  - AC-04: Recorded evidence: #2830 head 5702ac97: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged ec6b3365; on main
- [machinery#2597](https://github.com/agentic-machinery/machinery/issues/2597) Monitor home: Make model quality agree with delivered work. PRs: machinery#2816 (merged), machinery#2822 (merged).
  - AC-01: Recorded evidence in #2816: 11,521 tasks before and after, other 161 (1.40%), with a category table
  - AC-02: tests/api/test_model_stats.py:5273 covers full and page views and the scorecard
  - AC-03: tests/api/test_model_stats.py:6688 (content acceptance and missing evidence), :6895 (leaders), :7133 (refusal labels)
  - AC-04: Recorded evidence: #2816 head 15759754: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged ee8efd73; #2822 head d5d1e571: APPROVED by claude-opus-5-5, CI Gate SUCCESS, merged e314a8ec; on main
  - Note: Findings F1 to F4 of #2816 were fixed in #2822.
- [machinery#2599](https://github.com/agentic-machinery/machinery/issues/2599) Launcher watcher-exit recovery test times out in the merge-group shard and ejects unrelated PRs. PRs: machinery#2601 (merged).
  - AC-01: #2601 body: launcher cold start used 7.76 s before the watcher ran. tests/lib/test_launcher_contract.py:2052 now starts at supervision with a FIFO and names the defect in its docstring
  - AC-02: Recorded evidence: #2601 head e9f5e61e: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged eefb2375; on main
- [machinery#2610](https://github.com/agentic-machinery/machinery/issues/2610) Billing refusals count as failed Claude reviews and block every Claude review seat. PRs: machinery#2614 (merged).
  - AC-01: lu_machinery/api/lane_health.py:192, 283, 505; tests/api/test_lane_health.py:822, 829, 847. Recorded evidence: #2614 replayed the two historical records and the other account was selected
  - AC-02: Recorded evidence: #2614 head f00badfe: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged c4bf20c6; on main
  - Note: The two old records have no typed refusal code, so they still count against their own account only.
- [machinery#2624](https://github.com/agentic-machinery/machinery/issues/2624) Steering summary: show live workers and free slots per server. PRs: machinery#2625 (merged).
  - AC-01: lu_machinery/api/orient_steering.py:291 and :1139; tests/api/test_orient_steering.py:384 covers idle peer, unknown attribution, expired reading and bad settings
  - AC-02: Recorded evidence: #2625 head 6786e373: APPROVED by gemini-4-neon-high, CI Gate SUCCESS, merged 966ffcc0; on main
  - Note: The main server always shows free=unknown because placement sets no slot limit for it.
- [machinery#2626](https://github.com/agentic-machinery/machinery/issues/2626) publish: let workflow-run start the machinery-shfmt publish workflow on main. PRs: machinery#2627 (merged).
  - AC-01: lu_machinery/publish/github.py:210-223 lists the workflow; tests/publish/test_slow_nightly_workflow_dispatch.py:61 (admitted, input refused) and :112 (unlisted refused)
  - AC-02: PR #2627: google-family APPROVED on head 891349a4b, merge-queue CI Gate 48964031259 green, on main as 3ae4f070
- [machinery#2630](https://github.com/agentic-machinery/machinery/issues/2630) routing: let GPT-6.3 Astra write complex code and content; Sol stays the everyday coder. PRs: machinery#2634 (merged), machinery#2633 (merged).
  - AC-01: lu_machinery model_catalog.yaml:407-426 (modes and roles); rules/core.md:51 and model-assignment.md:152; tests/agent_runtime/test_root_model_catalog.py:333-373 (admission, no reviewer change)
  - AC-02: PR #2634: google-family APPROVED on head 28fe6268f, merge-queue CI Gate 48973136599 green, on main as 7f3ab1c3
- [machinery#2639](https://github.com/agentic-machinery/machinery/issues/2639) Resolve adopt PR authorship before automatic release review. PRs: machinery#2892 (merged).
  - AC-01: lu_machinery/release_cut.py:1260 _resolve_pr_author_model and :4019; tests/test_release_cut.py:5494 covers three author shapes and conflict, wrong-repo and opaque refusals
  - AC-02: release_cut.py:437 RELEASE_PR_KINDS still has three kinds; tests/test_release_cut.py:5494 covers same-head retry and moved head
  - AC-03: PR #2892: openai-family APPROVED on head ddf328379, merge-queue CI Gate 49994100925 green, on main as ff971445
- [machinery#2640](https://github.com/agentic-machinery/machinery/issues/2640) Add page fact checks to verify_run. PRs: machinery#2674 (merged), machinery#2654 (closed).
  - AC-01: lu_machinery/ops/verify_pages.py; AREAS in verify_run.py:45 includes pages; tests/ops/test_verify_run.py:633 (both homes, counts, exit codes) and :1072 (defect coordinates)
  - AC-02: tests/ops/test_verify_run.py:1151, :1226, :1439 (defects), :1528 (contract gaps and full-coverage interface), :2269 (api-only unchanged)
  - AC-03: PR #2674: openai-family APPROVED on head be16a8c38, merge-queue CI Gate 49078757015 green, on main as a6e250de
  - Note: PR #2654 was replaced by #2674. OS-level network isolation of the browser is tracked separately in open #2655.
- [machinery#2643](https://github.com/agentic-machinery/machinery/issues/2643) Retire Sonnet and Hydrogen routes and restrict Haiku to helpers. PRs: lu#13900 (merged), machinery#2666 (merged), machinery#3097 (merged), lu#14137 (merged).
  - AC-01: model_catalog.yaml:791-804 claude-sonnet-5-5 retired, transports []; retired-model refusal in dispatcher/checks.py and launcher_core.sh:725-748; Hydrogen kept as fallback by the recorded scope change
  - AC-02: tests/dispatcher/test_admission_ports.py:643 (5 combinations admitted, 7 refused); roles in model_catalog.yaml near :770
  - AC-03: fleet-shared-doctrine.md:38,92, operator-expectations.md near :108, fleet-role-scorecard.md:26-30; product start wrappers default to Opus 5.5 (lu#13900, lu#14137)
  - AC-04: PR #2666 head e6aee6fa2 APPROVED (openai), queue CI Gate 49071128447 green, 4a03b0c8 on main; PR #3097 head 55f079c3f APPROVED (openai), queue CI Gate 50870063500 green, d7a599ab on main
  - Note: The issue scope was amended on 2026-12-12 to keep Hydrogen as a fallback. Remaining Sonnet mentions on main are retirement notes or history.
- [machinery#2647](https://github.com/agentic-machinery/machinery/issues/2647) Codex CTO start refused: hook inventory warns on SessionEnd timeout. PRs: machinery#2651 (merged).
  - AC-01: agent_deploy/release.v1.json:2478 SessionEnd timeout 3; tests/packaging/test_release_resources.py:435-458 pins all 6 events; zero-warning inventory is recorded evidence in the closing comment
  - AC-02: PR #2651: google-family APPROVED on head d66bcd203, merge-queue CI Gate 49049605343 green, on main as 29177b22
- [machinery#2648](https://github.com/agentic-machinery/machinery/issues/2648) Directed CTO handoff: no supported cancel when the destination never starts; resume checks the wrong checkout. PRs: machinery#2650 (merged).
  - AC-01: Delivered by c195896e with tests. Superseded by 3a104a34 (#2842), which removed directed transfers: no packet can block a start, and lu_machinery/ops/cto_service.py restarts the saved provider
  - AC-02: PR #2650: google-family APPROVED on head a1ad19e6c, merge-queue CI Gate 49021852503 green, on main as c195896e
  - Note: The cancel command itself is no longer on main (git grep finds none). 3a104a34 removed it on purpose with the transfer design it served, so the outcome holds by another route.
- [machinery#2657](https://github.com/agentic-machinery/machinery/issues/2657) Known issue from PR #2653: CTO start probe launcher check follows symlinks. PRs: machinery#2684 (merged).
  - AC-01: lu_machinery/orchestration/cto_start_probe.py probe(): not is_symlink() and resolve(strict=True) == launcher, OSError/RuntimeError means unavailable; tests/orchestration/test_cto_start_probe.py:85 (9 cases); 0e0c218c
- [machinery#2658](https://github.com/agentic-machinery/machinery/issues/2658) Known issue from PR #2638: Monitor tasks directory resolve can loop silently. PRs: machinery#2753 (merged).
  - AC-01: lu_machinery/api/monitor_context.py:77 uses resolve_path; tests/api/test_context_cost.py:27 covers the loop; 2966e74e
- [machinery#2665](https://github.com/agentic-machinery/machinery/issues/2665) Record Codex hook trust for the CTO workspace on every deploy. PRs: machinery#2667 (merged).
  - AC-01: agent_deploy/plan.py:1145 calls record_cto_codex_hook_trust; tests/agent_deploy/test_codex_hook_trust.py:177 retrusts a changed hook; live result for v0.1.130 is recorded evidence
  - AC-02: agent_runtime/codex_hook_probe.py raises cto-codex-hook-identity-mismatch before writing; tests/agent_deploy/test_codex_hook_trust.py:218 and :238
  - AC-03: PR #2667: google-family APPROVED on head 3ce5d0834, merge-queue CI Gate 49066222287 green, on main as b22da1b4
  - Note: The closing comment states the live check passed but does not print the 8-of-8 list; judged immaterial because the code path is tested.
- [machinery#2668](https://github.com/agentic-machinery/machinery/issues/2668) Dispatcher: unblock worker commands frozen by a terminal job-control stop. PRs: machinery#2671 (merged).
  - AC-01: lu_machinery/dispatcher/watchdog.py:25 (60 s) and :107 _recover_stopped_groups, wired at worker.py:3099 and :4202; tests/agent_runtime/test_stopped_descendants.py:121
  - AC-02: tests/agent_runtime/test_stopped_descendants.py:133 checks running and intentionally stopped groups are untouched
  - AC-03: PR #2671: google-family APPROVED on head 39a57f061, merge-queue CI Gate 49069306596 green, on main as 1c66c006
- [machinery#2670](https://github.com/agentic-machinery/machinery/issues/2670) Telemetry: every dispatch and review refusal carries a typed reason, stage and retryability. PRs: machinery#2673 (merged).
  - AC-01: lu_machinery/dispatcher/store.py:724 RefusalReason; used by cli.py, worker.py and review_attempt.py; per-site cases in tests/telemetry/test_refusal_reasons.py
  - AC-02: tests/telemetry/test_refusal_reasons.py test_exported_refusals_do_not_copy_diagnostics_or_accept_spoofed_fields
  - AC-03: PR #2673: google-family APPROVED on head 0f8cc2675, merge-queue CI Gate 49071365992 green, on main as d94dddf2
- [machinery#2675](https://github.com/agentic-machinery/machinery/issues/2675) verify_pages resumes a child target after a rejected setup command. PRs: machinery#2757 (merged).
  - AC-01: lu_machinery/ops/verify_pages.py handle_event sets child_setup_error and never resumes; tests/ops/test_verify_run.py:1018 has a case per command for iframe and worker
  - AC-02: PR #2757: google-family APPROVED on head 1f11f9842, merge-queue CI Gate 49385957546 green, on main as 3e26917b
- [machinery#2681](https://github.com/agentic-machinery/machinery/issues/2681) Known issue from #2679 F1 — keep plain handoff facts after named bullets. PRs: machinery#2683 (merged).
  - AC-01: lu_machinery/session_canary/recall_core.py:195 _cto_operational_facts; tests/session_canary/test_recall_core.py:205
  - AC-02: tests/session_canary/test_recall_core.py:225 and :261
  - AC-03: PR #2683: google-family APPROVED on head eb3a974d1, merge-queue CI Gate 49112124733 green, on main as 5d836b55
- [machinery#2682](https://github.com/agentic-machinery/machinery/issues/2682) CTO recovery: preserve age flags without stopping a verified continuation. PRs: machinery#2685 (merged), machinery#2697 (merged).
  - AC-01: codex_lane._check_cto_tracker; tests/session_canary/test_codex_lane_canary.py:76 (age-only findings pass, all others refuse)
  - AC-02: tests/session_canary/test_codex_lane_canary.py:217, :246, :254, :283; thread-rollover/references/health.md:77
  - AC-03: PR #2685: google-family APPROVED on head a423b141c, merge-queue CI Gate 49115407803 green, on main as 852b6faf
  - Note: the task closeout runbook (docs/runbooks) records that the original worktree observation for this issue cannot be proven after the fact. That is a historical receipt gap, not missing work.
- [machinery#2688](https://github.com/agentic-machinery/machinery/issues/2688) CTO handoff: verify one prompt supervisor-owned successor after completion. PRs: machinery#2719 (merged), infra#2091 (closed), infra#2101 (closed).
  - AC-01: Recorded evidence in PR #2719: 8 of 8 transitions, ready within 60 s, delayed cases 88-97 s. Mechanism later replaced by 3a104a34; restart test at tests/ops/test_cto_service.py:113
  - AC-02: Now held by ops/cto_service.py: tests/ops/test_cto_service.py:189 (predecessor still alive refuses) and :256 (one forced restart); original version d25dc265
  - AC-03: Recorded evidence in PR #2719 for all 8 transitions; on main tests/ops/test_cto_service.py:370 keeps a separate worker alive across a restart
  - AC-04: PR #2719: anthropic-family APPROVED on head 9a4d0f050, merge-queue CI Gate 49272739897 green, on main as d25dc265
  - Note: The directed supervisor handoff was replaced on purpose by one user service in 3a104a34 (#2842). The draft and human-activity holds of the old design went with it; one supervised successor still holds.
- [machinery#2689](https://github.com/agentic-machinery/machinery/issues/2689) CTO shell hooks: classify quoted read-only searches and local brief preparation correctly. PRs: machinery#2692 (merged).
  - AC-01: tests/publish/test_guard_pr_merge.py (quoted search text allowed) and tests/test_guard_primary_checkout_write.py (quoted-hash-anchor, status-and-quoted-syntax cases) on main; 01c98ccd
  - AC-02: Refusal cases in the same two test files are still on main; later changes #2717, #2726 and #2752 only extended them; held-out replay is recorded evidence in the review
  - AC-03: PR #2692: google-family APPROVED on head db4600880, merge-queue CI Gate 49129426696 green, on main as 01c98ccd
- [machinery#2690](https://github.com/agentic-machinery/machinery/issues/2690) CTO skill: surface strategic mandate and current decisions on both provider starts. PRs: machinery#2691 (merged).
  - AC-01: Shared cto/SKILL.md section Role names strategy, priorities, budgets, blockers, delivery proof and what workers do; the reader check is recorded evidence in the PR #2691 review
  - AC-02: cto/references/startup.md section 2 and decisions.md strategic layer (newer orders win, paused work stays parked); 6 of 6 tracker fixtures recorded in PR #2691
  - AC-03: startup.md names lu-driver-state show cto-start-here as optional; PR #2691 records 3,057 to 3,605 bytes for the entry file
  - AC-04: PR #2691: google-family APPROVED on head 1c0e23683, merge-queue CI Gate 49127104429 green, on main as f775e5ef
  - Note: #2794 later split the skill into a shared core and one file per harness; the mandate and lookup survived the split.
- [machinery#2693](https://github.com/agentic-machinery/machinery/issues/2693) CTO recall should test live work and constraints instead of tracker metadata. PRs: machinery#2695 (merged), machinery#2697 (merged).
  - AC-01: lu_machinery/session_canary/recall_core.py:183 _cto_metadata; tests/session_canary/test_recall_core.py:97 (six cases)
  - AC-02: tests/session_canary/test_recall_core.py:164 and :173; the ten-anchor contract is also pinned by tests/agents_extensions/test_skill_instruction_routes.py:105
  - AC-03: PR #2695: google-family APPROVED on head 7e7c17279, merge-queue CI Gate 49135626321 green, on main as 66cdb012
  - Note: cf7b242d (#3034) later retired the recall test for Claude seats; the Codex seat still uses it. The original worktree receipt for this issue is recorded as unprovable in the task closeout runbook (docs/runbooks).
- [machinery#2696](https://github.com/agentic-machinery/machinery/issues/2696) Keep dispatch worktree evidence available for issue closeout after clean settlement. PRs: machinery#2697 (merged).
  - AC-01: the task closeout runbook (docs/runbooks) table and full-send/references/delivery.md:61-77; tests/orchestration/test_lifecycle_observation.py:24 (capture, binding only, wrong branch, no ledger)
  - AC-02: the task closeout runbook (docs/runbooks) states what is provable for #2682 and #2693, names the owner and forbids replacement receipts; wrong_branch test case refuses
  - AC-03: PR #2697: google-family APPROVED on head 949dbd6ad, merge-queue CI Gate 49143308331 green, on main as 3ac1d3b1
- [machinery#2698](https://github.com/agentic-machinery/machinery/issues/2698) Verify closeout evidence across required workflows when a branch has no merge queue. PRs: machinery#2702 (merged).
  - AC-01: lu_machinery/orchestration/lifecycle_observation.py:807 and :874; tests/orchestration/test_merge_closeout.py:1511 (all runs kept, no merge_group in the report)
  - AC-02: tests/orchestration/test_merge_closeout.py:1547 (18 defects), :1600 (queue mode must be explicit) and :1620 (bad candidate never downgrades to a direct run)
  - AC-03: PR #2702: google-family APPROVED on head eb9ecb05b, merge-queue CI Gate 49161761420 green, on main as 4eb542be
- [machinery#2699](https://github.com/agentic-machinery/machinery/issues/2699) Align Machinery launcher and concurrency author guidance with the approved Astra and Neon assignment. PRs: machinery#2703 (merged).
  - AC-01: rules/core.md:51 with the security row and model-assignment.md:159,369 agree; census in PR #2703; secondary readers moved to open #2705
  - AC-02: tests/review/test_model_catalog_roles.py:645 test_astra_authored_machinery_security_code_needs_an_independent_critical_seat
  - AC-03: PR #2703: google-family APPROVED on head bd1700dd4, merge-queue CI Gate 49152847057 green, on main as e8a63db1
  - Note: Guidance in secondary readers is tracked in open #2705.
- [machinery#2700](https://github.com/agentic-machinery/machinery/issues/2700) Classify non-executing message text in compound shell commands without false PR landing refusals. PRs: machinery#2717 (merged).
  - AC-01: tests/publish/test_guard_pr_merge.py test_compound_literal_data_does_not_invent_a_landing (5 cases) on main; replay on both adapters is recorded evidence in the PR #2717 review
  - AC-02: tests/publish/test_guard_pr_merge.py test_compound_data_cannot_hide_executable_or_uncertain_input (12 refused cases)
  - AC-03: PR #2717: anthropic-family APPROVED on head e65a0d569, merge-queue CI Gate 49260039919 green, on main as 7b16dbc9
  - Note: The closing comment leaves one separate mixed-command case for follow-up without naming an issue; it is outside the four cases of this issue.
- [machinery#2704](https://github.com/agentic-machinery/machinery/issues/2704) Recover issue evidence when the Work API returns an empty queue after a source timeout. PRs: machinery#2728 (merged).
  - AC-01: Delivered by e69c0b50 with tests. Superseded: 0240cc70 (#2841, #2824) removed the Work API routes, so no caller can now read a misleading empty list
  - AC-02: Delivered by e69c0b50 (settled reading kept with its true age, one refresh at a time); superseded with the routes and cache by 0240cc70
  - AC-03: PR #2728: anthropic-family APPROVED on head 24cd076b5, merge-queue CI Gate 49283341132 green, on main as e69c0b50
  - Note: The code and tests of this fix are no longer on main because the whole Work API was retired on purpose in #2841. Nothing remains to do.
- [machinery#2708](https://github.com/agentic-machinery/machinery/issues/2708) Route portable Codex advice and difficult coding profiles to Astra 6.3 high. PRs: machinery#2709 (merged).
  - AC-01: lu_machinery/deploy_codex_home.py:45-46 (read-only, workspace-write) and the eight other roles at :37-44; matching profile files in the fixture tree and in the product repository
  - AC-02: tests/repo_contracts/test_deploy_codex_home.py:46, :89, :146, :234, :276, :292; product source dependency reported and closed as lu#13907
  - AC-03: PR #2709: anthropic-family APPROVED on head e7486d027, merge-queue CI Gate 49174808304 green, on main as 0ec8bc68
- [machinery#2710](https://github.com/agentic-machinery/machinery/issues/2710) Track the two Astra profile fixtures in the test support inventory. PRs: machinery#2711 (merged), machinery#2709 (merged).
  - AC-01: tests/machinery_tests.txt:826-835 lists the same ten files as the fixture directory, once each; ba2d1474 adds only the two missing lines
  - AC-02: PR #2711: google-family APPROVED on head b876399ea, merge-queue CI Gate 49211342877 green, on main as ba2d1474
- [machinery#2712](https://github.com/agentic-machinery/machinery/issues/2712) Keep the CTO working through status replies and provider-specific handoffs. PRs: machinery#2713 (merged).
  - AC-01: cto/references/codex.md (Keep the turn alive, Wait) and claude.md (How your turns work, Answer the owner); SKILL.md says a timer or live worker proves no further turn and keeps pauses
  - AC-02: codex.md measures the context window and overrides the count in the launch prompt; recipes.md Publish orders gives the literal-text path; the eight traced cases are recorded evidence
  - AC-03: PR #2713: google-family APPROVED on head 6d416ba8e, merge-queue CI Gate 49215483485 green, on main as cd252b09
  - Note: #2794 and #2842 later rewrote these files; the guidance was checked in its current form.
- [machinery#2715](https://github.com/agentic-machinery/machinery/issues/2715) CTO recipes: make routine diagnostic examples work under both command adapters. PRs: machinery#2720 (merged).
  - AC-01: cto/references/recipes.md: separate capture and projection for status, journal and PR reads; tests/agents_extensions/test_skill_instruction_routes.py:134; replay on both adapters is recorded evidence
  - AC-02: recipes.md tells readers to keep raw replies private and projects only named fields (tests :214 omit private fields); held-out checks recorded in the PR #2720 review
  - AC-03: PR #2720: anthropic-family APPROVED on head 4f8c55929, merge-queue CI Gate 49257555622 green, on main as 82c8efff
  - Note: #2794 moved the provider readiness example to startup.md:16 as a direct command with documented exit codes, so three of the four examples keep the capture form.
- [machinery#2716](https://github.com/agentic-machinery/machinery/issues/2716) Explain a directed CTO handoff to the other provider at start and in the probe. PRs: machinery#2718 (merged).
  - AC-01: Delivered by 12cfed8b with tests. Superseded by 3a104a34 (#2842): directed transfers no longer exist, so a start cannot meet a wrong destination
  - AC-02: Held-out commands are recorded evidence in the PR #2718 review; the code path was removed with the transfer design by 3a104a34
  - AC-03: PR #2718: anthropic-family APPROVED on head bbf2c6029, merge-queue CI Gate 49257334848 green, on main as 12cfed8b
  - Note: git grep on main finds neither the wrong-destination code nor its message. The cause was removed rather than the explanation lost.
- [machinery#2721](https://github.com/agentic-machinery/machinery/issues/2721) CTO examples should detect a lost diagnostic failure check. PRs: machinery#2723 (merged).
  - AC-01: tests/agents_extensions/test_skill_instruction_routes.py:161-235 runs the documented jq commands on 25+ replies, including unavailable, failed and negative-heartbeat journals and exit status
  - AC-02: PR #2723: google-family APPROVED on head e3fd63396, merge-queue CI Gate 49267233647 green, on main as 7d382543
  - Note: The fourth example (provider readiness) no longer has a projection since #2794 moved it to startup.md; the other three are pinned.
- [machinery#2722](https://github.com/agentic-machinery/machinery/issues/2722) Keep Monitor outage backoff and one notice during a directed CTO handoff. PRs: machinery#2730 (merged), machinery#2719 (merged).
  - AC-01: tests/ai_agent_bridge/test_inbox_watch.py:89 (wake and restart; sleeps 30 to 300 s, one notice per outage); _inbox_watch.py:337-375
  - AC-02: PR #2730: anthropic-family APPROVED on head 4dcc2e57e, merge-queue CI Gate 49299473197 green, on main as 500c1738
  - Note: The directed handoff action this issue names was removed by 3a104a34 (#2842). The same backoff rule now covers its replacement, the restart action.
- [machinery#2724](https://github.com/agentic-machinery/machinery/issues/2724) Prevent accidental numeric output files from inline awk status checks. PRs: machinery#2726 (merged).
  - AC-01: tests/test_guard_primary_checkout_write.py test_awk_numeric_output_uses_command_cwd_and_ignores_read_only_text (both tool shapes); refusal text gives the example
  - AC-02: tests/test_guard_primary_checkout_write.py test_awk_comparison_parentheses_change_real_file_effects; docs/runbooks/primary-checkout-dirt.md section Check status without writing
  - AC-03: PR #2726: anthropic-family APPROVED on head ede7d0bc4, merge-queue CI Gate 49278244152 green, on main as e1b61f97
  - Note: The leftover review finding moved to #2735, now closed and also verified in this batch.
- [machinery#2725](https://github.com/agentic-machinery/machinery/issues/2725) Reconcile current primary checkout cleanliness independently of historical author proof. PRs: machinery#2727 (merged).
  - AC-01: task_lifecycle.py _local_readiness uses the current primary_clean value; tests/orchestration/test_task_closeout.py:182 (prior and current states, open and merged, before and after cleanup)
  - AC-02: tests/orchestration/test_task_closeout.py:182 runs the reconcile command and checks the first receipt is unchanged; :233 has 14 gaps that still block
  - AC-03: PR #2727: google-family APPROVED on head 6718fa4f1, merge-queue CI Gate 49283337741 green, on main as 0d4f60ae
- [machinery#2729](https://github.com/agentic-machinery/machinery/issues/2729) Cover registered primary checkouts consistently in the standalone CTO audit. PRs: machinery#2731 (merged).
  - AC-01: tests/hooks/test_primary_dirt_audit_writer.py:124 runs both native adapters over every registered checkout; :148 a missing snapshot claims nothing
  - AC-02: tests/hooks/test_primary_dirt_audit_writer.py:148 (overlap refused), :172 (unrelated clone distinct), :186 and :201; 15 of 15 held-out cases are recorded evidence
  - AC-03: PR #2731: anthropic-family APPROVED on head 7f8349584, merge-queue CI Gate 49303614186 green, on main as 1c3c2cfd
- [machinery#2732](https://github.com/agentic-machinery/machinery/issues/2732) Verify direct closeout against applicable required workflows and lifecycle evidence. PRs: machinery#2736 (merged), machinery#2742 (merged).
  - AC-01: lifecycle_observation.py:745 and :807; tests/orchestration/test_merge_closeout.py:1731 (valid landing passes) and :1760 (27 defects block)
  - AC-02: tests/orchestration/test_merge_closeout.py:1731 uses collect_criterion_receipts; :1846 target job cannot stand in for a test; :1859 replay rechecks 6 tampered receipts
  - AC-03: PR #2736: anthropic-family APPROVED on head dc63217cc, merge-queue CI Gate 49292833828 green, on main as da520477
  - Note: Two minor review findings moved to #2741, closed by #2742 (22fd6b13 on main).
- [machinery#2734](https://github.com/agentic-machinery/machinery/issues/2734) Keep real fixture page checks reliable under bounded browser startup. PRs: machinery#2738 (merged).
  - AC-01: 5d05ada8 removed an undeclared 15 s startup limit and bounds startup by the declared total; tests/ops/test_verify_run.py:633 is the real-browser test and is not skipped
  - AC-02: tests/ops/test_verify_run.py:772, :827, :853 and :869 (browser_startup_timeout reported as a failure)
  - AC-03: PR #2738: openai-family APPROVED on head 30e55d939, merge-queue CI Gate 49294183792 green, on main as 5d05ada8
- [machinery#2735](https://github.com/agentic-machinery/machinery/issues/2735) Complete remaining awk diagnostic classification coverage from review 2726. PRs: machinery#2752 (merged), machinery#2739 (closed).
  - AC-01: tests/test_guard_primary_checkout_write.py _AWK_SLASH_CASES on main; fecdfa63
  - AC-02: tests/test_guard_primary_checkout_write.py test_awk_slash_classification_covers_real_numeric_files runs awk in a disposable directory
  - AC-03: PR #2752: anthropic-family APPROVED on head 4683e902b, merge-queue CI Gate 49383046394 green, on main as fecdfa63
  - Note: PR #2739 was replaced by #2752.
- [machinery#2737](https://github.com/agentic-machinery/machinery/issues/2737) Distinguish temporary Monitor failure from stale CTO authority and verify recovery. PRs: machinery#2740 (merged).
  - AC-01: lu_machinery/agent_runtime/codex_hook_entry.sh maps exit 75 and 124 to a wait-and-resubmit message; driver_state.py:1152-1157 returns 75 only when the Monitor is unavailable
  - AC-02: tests/hooks/test_release_root_authority.py:655 runs 11 steps for tool and prompt paths: stale, refused, 504, offline, timeout, then recovery; checks unchanged lease file and no private values
  - AC-03: PR #2740: anthropic-family APPROVED on head db8532f7c, merge-queue CI Gate 49312216262 green, on main as 7a7ecf8b
- [machinery#2741](https://github.com/agentic-machinery/machinery/issues/2741) Accept green conditional workflow runs and separate missing-revision refusals in closeout. PRs: machinery#2742 (merged).
  - AC-01: lu_machinery/orchestration/lifecycle_observation.py:967-972 uses the filter only if no run is recorded; tests/orchestration/test_merge_closeout.py test_green_conditional_run_is_accepted_without_filter_proof, drift cases
  - AC-02: lu_machinery/orchestration/lifecycle_observation.py:772 CLOSEOUT_CONDITIONAL_REVISION_MISSING names the git fetch; other causes keep CONDITIONAL_PATHS_UNKNOWN (:759,:802); dedicated test
  - AC-03: PR #2742: APPROVED on exact head 88fec395 by gemini-4-neon-high (comment 7703368061); PR and merge-group CI Gate SUCCESS; merged via queue as 22fd6b13; head branch gone
- [machinery#2743](https://github.com/agentic-machinery/machinery/issues/2743) Make the Codex CTO prompt hook success output independent of inbox status. PRs: machinery#2744 (merged).
  - AC-01: lu_machinery/agent_runtime/codex_hook_entry.sh:107-113 discards the inbox check stdout; tests/hooks/test_release_root_authority.py covers no inbox and unread mail (71e922a8)
  - AC-02 **UNKNOWN** Test passes in a read-only reviewer run as well as in CI: CI Gate green on 52f87958, and :108 removes the cause, but no reviewer-run output is recorded. Settle: pytest tests/hooks/test_release_root_authority.py in a read-only dispatch
  - AC-03: PR #2744: APPROVED on exact head 52f87958 by claude-opus-5-5 (comment 7704091360); PR and merge-group CI Gate SUCCESS; merged via queue as 71e922a8; head branch gone
  - Note: AC-02 gap is immaterial: the dependency on inbox state is gone in code and the test now sets both states itself; only a record of the read-only run is missing.
- [machinery#2745](https://github.com/agentic-machinery/machinery/issues/2745) Critical reviewer resolution fails while the routing snapshot is stale. PRs: machinery#2747 (merged).
  - AC-01: lu_machinery/review/reviewer_resolver.py:1335-1359 REVIEW_ROUTING_STALE retryable=true with next_refresh_attempt_at; capacity.py STALE_ROUTE; tests/review/test_review_capacity_rule.py
  - AC-02: Explained in PR #2747 body: the catalog under #2356 limits AGY account a to Ukrainian, account b covers code and infra; no catalog change needed
  - AC-03: PR #2747: APPROVED on exact head 233f4f40 by claude-opus-5-5 (comment 7705828083); PR and merge-group CI Gate SUCCESS; merged via queue as 0e601a49; head branch gone
  - Note: Delivered as the typed-refusal option of AC-01; the outcome wording (always find a reviewer) is not guaranteed, by design.
- [machinery#2748](https://github.com/agentic-machinery/machinery/issues/2748) Read-only workers can receive the coordinator reply and still send their final result. PRs: machinery#2749 (merged).
  - AC-01: lu_machinery/dispatcher/write_boundary.py:1817-1823 separate question and final attempts, reply relay; tests/dispatcher/test_write_boundary.py test_read_only_question_spends_final_or_receives_another_tasks_reply
  - AC-02: f7cc9eda: the fleet_comms/cli.py relay branches only when LU_WRITE_BOUNDARY_BROKER is set (read-only boundary); the placed-peer path stays as the else branch; suite green
  - AC-03: PR #2749: APPROVED on exact head 7aa27b96 by claude-opus-5-5 (comment 7709020535); PR and merge-group CI Gate SUCCESS; merged via queue as f7cc9eda; head branch gone
- [machinery#2750](https://github.com/agentic-machinery/machinery/issues/2750) Document the silent CTO prompt hook and the read-only worker broker verbs. PRs: machinery#2751 (merged).
  - AC-01: docs/runbooks/codex-hooks.md, UserPromptSubmit section: CTO prompt gets no inbox output, drains with fleet_comms deliveries pending/receive/ack; matches codex_hook_entry.sh:107-113
  - AC-02: docs/runbooks/write-worker-boundary.md:171-182 and :410 list github-read, fleet-publish, fleet-deliveries and the question/final rule
  - AC-03: PR #2751: APPROVED on exact head e2f2cfe7 by gemini-4-neon-high (comment 7710083207); PR and merge-group CI Gate SUCCESS; merged via queue as c4bb790e; head branch gone
- [machinery#2770](https://github.com/agentic-machinery/machinery/issues/2770) Publisher: pick the stream parent per repo; refuse completed close with open criteria. PRs: machinery#2782 (closed), machinery#2809 (merged).
  - AC-01: lu_machinery/publish/github.py:1675-1743 _parent_epic_node (PARENT_AMBIGUOUS, limit 100); tests/publish/test_pr_create_guards.py:120 test_issue_create_wrong_stream_parent
  - AC-02: lu_machinery/publish/github.py:1396 _refuse_unreadable_criteria(creating=True), called at :6564; test_pr_create_guards.py:180
  - AC-03: lu_machinery/publish/github.py:1439 ISSUE_CLOSE_OPEN_CHECKBOXES lists boxes and ways out; test_pr_create_guards.py:189,:201
  - AC-04: PR #2809: APPROVED on exact head 024a06dc by gemini-4-neon-high (comment 7729412345); PR and merge-group CI Gate SUCCESS; merged via queue as b442f849; head branch gone
  - Note: Known recorded residual: a merged PR with a closing keyword closes its issue without the checkbox check (seen in this batch on #2858, #2864, #2921).
- [machinery#2771](https://github.com/agentic-machinery/machinery/issues/2771) Admission: apply the host load limit to read-only dispatches. PRs: machinery#2788 (merged).
  - AC-01: lu_machinery/orchestration/dispatch_admission.py:4518-4535 _read_only_load, used for every non-writer at :5256; tests/orchestration/test_dispatch_admission.py:1578 test_read_only_admission_ignores_load
  - AC-02: lu_machinery/orchestration/dispatch_admission.py:4522-4526 LoadDefer.UNAVAILABLE for missing, non-finite, negative or zero-CPU samples; test_dispatch_admission.py:1627
  - AC-03: PR #2788: APPROVED on exact head 639a9a06 by gemini-4-neon-high (comment 7726801265); PR and merge-group CI Gate SUCCESS; merged via queue as 9e79f82e; head branch gone
  - Note: Review finding F2 (Monitor compares rounded load itself) was moved to open #2798 AC-05; the closing comment records it and #2798 lists it, still open.
- [machinery#2780](https://github.com/agentic-machinery/machinery/issues/2780) Placement: run AGY (Neon) workers on the second server, read-only and write. PRs: machinery#2785 (merged).
  - AC-01: lu_machinery/dispatcher/placement.py:75,:78 list agy; tests/dispatcher/test_placement_dispatch.py:1752,:1917. Recorded evidence, closing comment: 24 read-only and 6 write agy tasks done on the peer (0.1.130)
  - AC-02: PR #2785: APPROVED on exact head 40ad9925 by claude-opus-5-5 (comment 7718075019); PR and merge-group CI Gate SUCCESS; merged via queue as 9dadeb58; head branch gone
  - Note: Immaterial gap: the AC asked for canary task ids in the PR; the PR body still says live canaries pending and the closing comment gives counts without ids.
- [machinery#2781](https://github.com/agentic-machinery/machinery/issues/2781) Pilot validator: stop requiring real FOLK modules so the old track can be removed. PRs: machinery#2784 (merged).
  - AC-01: curriculum_lifecycle_pilot.py checks fixtures and generic waves only (bc15a3ca); test_load_matrix_accepts_non_folk_modules_and_generic_wave; product 620d9c056e removed folk, matrix has no folk selector
  - AC-02: PR #2784: APPROVED on exact head 48448a6f by claude-opus-5-5 (comment 7717992156); PR and merge-group CI Gate SUCCESS; merged via queue as bc15a3ca; head branch gone
  - Note: Leftover: the unenforced constant REQUIRED_SCENARIOS (folk names) still sits at curriculum_lifecycle_pilot.py:59; its comment says to remove it once the product test changed, which has happened (no product use left).
- [machinery#2787](https://github.com/agentic-machinery/machinery/issues/2787) Serve the red and amber unspent-allowance verdict to agents and drop CodexBar from CTO pacing. PRs: machinery#2793 (merged), machinery#2794 (merged).
  - AC-01: lu_machinery/api/subscriptions.py:886 unspent_headroom ports the old JS classifier with thresholds from pool_pace.yaml:19; stale returns unknown; served by ai_accounts.py:119, runtime_router.py:3192
  - AC-02: orient_steering.py:59,:247 sorts by _HEADROOM_PRIORITY; machinery.js:823 formatHeadroomCell only renders the served status; classifyHeadroom has no match in lu_machinery
  - AC-03: git grep -i codexbar -- agents_extensions: remaining hits say it is retired, or concern health, payload names and a cache parameter; cto skill has none
  - AC-04: PR #2793: APPROVED on exact head e4bc0aba by claude-opus-5-5 (comment 7726206691); PR and merge-group CI Gate SUCCESS; merged via queue as 6b645b6f; head branch gone
  - Note: Thresholds were later changed on purpose by #2911 (5% leftover, final-day rule). Outside the stated denominator, docs/runbooks/fleet-comms-open-gaps.md:177 still says to confirm provider headroom with CodexBar.
- [machinery#2792](https://github.com/agentic-machinery/machinery/issues/2792) CTO skill: shared core plus one section for Claude and one for Codex. PRs: machinery#2794 (merged).
  - AC-01: agents_extensions/shared/skills/cto/SKILL.md is 924 words on main; lines 9-11 send each harness to references/claude.md or codex.md; turn and wait rules live there
  - AC-02: d6910dce: wc -w over the skill goes 11342 -&gt; 10629 with both new files counted; removed rules listed in the PR #2794 description
  - AC-03: agents_extensions/shared/hooks/context-monitor.sh:208-216 and context-rollover-guard.sh:70-72 branch on SESSION_SEAT=cto; kept by 3a104a34
  - AC-04: PR #2794: APPROVED on exact head 23a9adca by gemini-4-neon-high (comment 7726775828); PR and merge-group CI Gate SUCCESS; merged via queue as d6910dce; head branch gone
  - AC-05 **UNKNOWN** Live idle-wait and owner-question check (moved): Moved to #2570 AC-06, which is open and lists it unticked; settle by the live Codex CTO session described there
  - Note: AC-05 was moved to open #2570 AC-06; both the body and the closing comment record the move. The skill has since grown to 11418 words through later features.
- [machinery#2797](https://github.com/agentic-machinery/machinery/issues/2797) Settings group one: every packaged config file honours its live override. PRs: machinery#2814 (merged).
  - AC-01: tests/config_layer/test_config_layer.py:702 runs each live file through its production reader; lu_machinery/config_layer/loader.py NON_LIVE_CONFIGS refuses pinned files by name (:860), as the issue decision allows
  - AC-02: Same test asserts exc.key_path, the log text with file and field, and the retained value; strict review files stop instead, per the decision recorded in the issue
  - AC-03: test_config_layer.py:955 test_no_new_raw_packaged_reads (AST census with a counted allowlist) and :984-:995 detector tests; :836 leaves no file unclassified
  - AC-04: PR #2814: APPROVED on exact head 760f28b2 by gemini-4-neon-high (comment 7739088396); PR and merge-group CI Gate SUCCESS; merged via queue as 6ec01230; head branch gone
  - Note: The decision section in the issue narrows AC-01 and AC-02 for pinned and strict review files; judged under it. Files added later (signals, stack_pins, tool_readiness, job_routing) are also covered.
- [machinery#2800](https://github.com/agentic-machinery/machinery/issues/2800) Placed Codex tasks: GPT-6.3 Astra fails at launch while Sol runs. PRs: machinery#2871 (merged).
  - AC-01: Recorded evidence in the issue body, section Cause and remaining proof: the peer served an older runtime than the client; release parity tracked in machinery-infra#2154
  - AC-02: Issue body records it as superseded; the aligned runtime accepts gpt-6.3-astra, shown by the placed runs under AC-03
  - AC-03: Recorded evidence, closing comment: placed write task cto-c6d5-visibility status done, delivering 8e364ea8 (X-Agent and branch codex/cto-c6d5-visibility); read-only run in the body
  - AC-04: PR #2871: APPROVED on exact head 673e4c16 by gemini-4-neon-high (comment 7768025031); PR and merge-group CI Gate SUCCESS; merged via queue as 8e364ea8; head branch gone
  - Note: No PR changed placement for this issue: the cause was version skew and #2871 is only the task that proved it. The original AC texts were rewritten during the work. Preventing the skew is outside this issue (machinery-infra#2154).
- [machinery#2801](https://github.com/agentic-machinery/machinery/issues/2801) Monitor: show every coordinator, its work and its health, from one API. PRs: machinery#2806 (merged).
  - AC-01: lu_machinery/api/session_streams_router.py:392-582 _build_coordinators, route at :585 returns coordinator-status.v1 with these fields; tests/api/test_session_streams_api.py:36
  - AC-02: dashboards/index.html:892-920 renders attention rows first with class bad; lu_machinery/api/session_streams_router.py:560,:580 set and sort attention; test_route_contracts.py:1266
  - AC-03: lu_machinery/api/session_streams_router.py joins leases, task store and messages; unreadable leases or tasks give state unknown; tests :190 and :204 cover aged and partial reads
  - AC-04: index.html:885-896 coordinatorLink for milestone and pull_requests; lu_machinery/api/session_streams_router.py:561,:570 supply the URLs
  - AC-05: PR #2806: APPROVED on exact head f5e7124b by claude-opus-5-5 (comment 7729067815); PR and merge-group CI Gate SUCCESS; merged via queue as 32a075c5; head branch gone
  - Note: Caveat on AC-02: a stream counts as expected only if silence_minutes is set (router:472), and the packaged coordinator_reporting.yaml sets it for none, so by default only the CTO row can turn red. Findings F6, F7 went to #2811, #2812, then #2886.
- [machinery#2804](https://github.com/agentic-machinery/machinery/issues/2804) Skills: cut our delivery skills to size and take over the best recent ideas from tstack and pstack. PRs: machinery#2853 (merged).
  - AC-01: wc -w at 4575ec07: 20609 -&gt; 10294 (49.95%, recounted); gate table in the PR #2853 body, approved by the reviewer
  - AC-02: agents_extensions/shared/skills/full-send/references/delivery.md:88 and pr-body.md:19-20
  - AC-03: agents_extensions/shared/skills/review-loop/SKILL.md:96,:126 and references/policy.md:97
  - AC-04: agents_extensions/shared/skills/full-send/SKILL.md:25-26 -&gt; references/delivery.md:116 Hold a PR
  - AC-05: agents_extensions/shared/skills/correct/SKILL.md step 3 (Turn a repeat into a check) and blast-radius/SKILL.md step 2 (Name the one fact it is safe because of)
  - AC-06: agents_extensions/shared/skills/pstack-provenance.md names tstack b4260d88 and pstack aa9d1dfe with the MIT notice
  - AC-07: PR #2853: APPROVED on exact head 414647ba by gemini-4-neon-high (comment 7755237748); PR and merge-group CI Gate SUCCESS; merged via queue as 4575ec07; head branch gone
  - Note: The three real deliveries by different models named under Verify are not recorded in the closing comment (not an AC). Later PRs added a few hundred words, so the files are slightly above half today.
- [machinery#2813](https://github.com/agentic-machinery/machinery/issues/2813) CTO handoff procedure reports every shutdown refusal, also after the record is consumed. PRs: machinery#2815 (merged).
  - AC-01: 3b556d96 changed cto/references/handoff.md plus a contract test; recorded exercise of all three cases in the issue. Later superseded by 3a104a34
  - AC-02: Recorded evidence in the issue: consumed cancel returned CTO_ROLLOVER_READY_IRREVOCABLE, unconsumed cancel succeeded (3b556d96). Later superseded by 3a104a34
  - AC-03: PR #2815: APPROVED on exact head 1b36463c by gemini-4-neon-high (comment 7733265119); PR and merge-group CI Gate SUCCESS; merged via queue as 3b556d96; head branch gone
  - Note: The ready record, holds list and cancel step no longer exist: 3a104a34 (#2842) replaced the handover with one user service on the same day. The current handoff.md still says a refusal needs its reason reported, so the outcome holds.
- [machinery#2817](https://github.com/agentic-machinery/machinery/issues/2817) Semgrep check script: cleanup must not wait for a keyboard answer. PRs: machinery#2818 (merged).
  - AC-01: .github/workflows/semgrep-check.sh:83 trap uses rm -rf; it is the only cleanup command in the script
  - AC-02: tests/ci/test_semgrep_baseline.py test_cleanup_removes_write_protected_work_dir_under_pty_without_prompting (84a87638)
  - AC-03: PR #2818: APPROVED on exact head 308024d5 by claude-opus-5-5-high (comment 7734133728); PR and merge-group CI Gate SUCCESS; merged via queue as 84a87638; head branch gone
- [machinery#2823](https://github.com/agentic-machinery/machinery/issues/2823) Switch Fleet progress and agent instructions off the Work API. PRs: machinery#2836 (merged).
  - AC-01: lu_machinery/fleet_comms/cli.py fleet progress reads only delegate endpoints; tests/fleet_comms/test_fleet_comms_fleet_progress.py:121,:162
  - AC-02: git grep api/work/v1 on main matches only tests/work/test_github_rest_cache.py; tests/agents_extensions/test_skill_instruction_routes.py:253,:269 pin it
  - AC-03: a7984a61 touches no route file and the suite was green; the routes were then removed on purpose by 0240cc70 (#2824), which the non-goals name as the follow-up
  - AC-04: PR #2836: APPROVED on exact head 75da2500 by gemini-4-neon-high (comment 7741259751); PR and merge-group CI Gate SUCCESS; merged via queue as a7984a61; head branch gone
  - Note: AC-03 was a condition for this step only; it is superseded by #2824.
- [machinery#2824](https://github.com/agentic-machinery/machinery/issues/2824) Remove the Work API routes from the Monitor. PRs: machinery#2841 (merged), machinery#2836 (merged), infra#2164 (merged), lu#13952 (merged), lu#13956 (merged).
  - AC-01: 0240cc70 deletes work_router.py and its lifecycle; not in the tree on main; tests/work/test_github_rest_cache.py:637 asserts 404 for all four and health 200
  - AC-02: lu_machinery/work/sources_public.py kept with its reasons in the docstring; tests/work/test_work_contract.py, tests/api/test_delegate_api.py and the installed-wheel job green on 54d257dc
  - AC-03: lu_machinery/work/schema/work_projection.v1.json is on main; test_github_rest_cache.py:637 checks the packaged schema
  - AC-04: git grep api/work/v1: here only the 404 test; in the companion repository only two dated plan/design documents and one terminal fixture
  - AC-05: PR #2841: APPROVED on exact head 54d257dc by claude-opus-5-5-high (comment 7749620260); PR and merge-group CI Gate SUCCESS; merged via queue as 0240cc70; head branch gone
- [machinery#2827](https://github.com/agentic-machinery/machinery/issues/2827) Let four coordinators run at the same time. PRs: machinery#2832 (merged).
  - AC-01: lu_machinery/config/admission_limits.json:6 = 4; tests/dispatcher/test_orchestrator_mode.py:2456-2468 fourth fits, fifth refused with 4/4 reached the cap
  - AC-02: lu_machinery/orchestration/dispatch_admission.py:495-512 ceiling check; tests/config_layer/test_admission_limits_config.py:115-117 (3 accepted, 5 raises ValueError)
  - AC-03: git show e7a78b53: one value changed in admission_limits.json; the rest is docs and tests
  - AC-04: PR #2832: APPROVED on exact head 08f004a7 by gemini-4-neon-high (comment 7739550425); PR and merge-group CI Gate SUCCESS; merged via queue as e7a78b53; head branch gone
- [machinery#2831](https://github.com/agentic-machinery/machinery/issues/2831) Workers that run across a release switch are recorded as crashed although they finished. PRs: machinery#2838 (merged).
  - AC-01: PR #2838 body: begin_settlement -&gt; record_path -&gt; load_host_context raised StateRootError on the added cto fields; reproduced in a two-release test
  - AC-02: lu_machinery/host_context.py _object accepts additive fields; tests/dispatcher/test_core_review_gate_supervision.py test_release_switch_keeps_provider_result (3 cases)
  - AC-03: PR #2838: APPROVED on exact head 5433c315 by gemini-4-neon-high (comment 7741810490); PR and merge-group CI Gate SUCCESS; merged via queue as 7be2fae6; head branch gone
- [machinery#2858](https://github.com/agentic-machinery/machinery/issues/2858) Monitor: the last three slow reads answer from the stored view. PRs: machinery#2860 (merged).
  - AC-01: PR #2860 body, Profiled causes: cProfile and query-plan numbers for fleet requests, orient and telemetry errors
  - AC-02: lu_machinery/api/snapshot_store.py:1052,:1164,:1278-1282 stored specs; recorded installed medians 4, 49 and 5 ms; tests/api/test_snapshot_store.py staleness and missing tests
  - AC-03: snapshot_store.py:1628-1645 maps 6, 24, 168, 336; others fall through; test_telemetry_errors_hours_steps_and_outside_fallthrough
  - AC-04: tests/api/test_monitor_read_cost.py:206 test_slow_reads_do_not_scan_sources_on_request_path
  - AC-05 **NOT MET** Monitor processor time and memory grow by at most 5 percent: #2866 body records: installed 0.1.130 used 1.34 processors against 0.87-0.90 before, memory also higher; says AC-05 of #2858 is not met and is carried there
  - AC-06: PR #2860: APPROVED on exact head 23bdc1fd by gpt-6.2-sol (comment 7760837049); PR and merge-group CI Gate SUCCESS; merged via queue as 3a13d142; head branch gone
  - Remaining: AC-05 only: collector processor and memory limit, carried by open #2866 AC-03.
  - Note: Closed by the PR keyword with AC-05 unticked. The miss is moved to open #2866, whose body names this AC, so no reopening is needed. There is no closing comment here that says so.
- [machinery#2859](https://github.com/agentic-machinery/machinery/issues/2859) Workers on 0.1.129 cannot push to the product: the push check expects the pinned release path. PRs: machinery#2861 (merged).
  - AC-01: lu_machinery/host_context.py hook_interpreter with registration_python; tests/agent_deploy/test_release_deployer.py:1020 test_pinned_push_verifies_stable_hooks_and_refuses_real_drift
  - AC-02: Same test switches the runtime link and asserts the old interpreter; tests/host_context/test_host_context.py test_worker_hooks_do_not_mix_releases_during_pointer_switch
  - AC-03: test_release_deployer.py:1020 rewrites a hook command and interpreter path and expects untracked_inputs for host and child env
  - AC-04: PR #2861: APPROVED on exact head de6fe6c1 by gemini-4-neon-high (comment 7760162935); PR and merge-group CI Gate SUCCESS; merged via queue as 863f9892; head branch gone
  - AC-05: Recorded evidence: Claude pushed 3520bbf8, green push gate attempt 50ca8aed; Codex and Gemini proofs cited. Product main has agy, claude and codex X-Agent commits since the release
  - Note: The issue gives ids only for the Claude push; the Codex and Gemini proofs are stated without ids. The reviewed head in the issue text has a typo; the real one is de6fe6c1292ac5a07642.
- [machinery#2864](https://github.com/agentic-machinery/machinery/issues/2864) Monitor: a public view must follow the newest visibility reading, not only its age. PRs: machinery#2871 (merged), machinery#2874 (merged).
  - AC-01: lu_machinery/api/snapshot_store.py:317 VisibilityProof (registry and confirmed pairs, observed_at); snapshot_collector.py:247 _capture_visibility; 59e7dbeb extends it to task and statistics views
  - AC-02: tests/api/test_snapshot_collector.py:1513 test_new_private_reading_revokes_every_stored_public_view_before_rebuild; test_snapshot_store.py:579 fail-closed cases
  - AC-03: lu_machinery/api/snapshot_store.py:310 compute_registry_visibility_digest returns None on any failure; tests/api/test_snapshot_store.py:966
  - AC-04: Recorded evidence, issue section Verification for #2871: old defects reproduced before repair and four targeted mutations each tripped the test
  - AC-06: lu_machinery/api/snapshot_store.py:338 visibility_is_current checks build, proof and current proof only; tests/api/test_snapshot_store.py:985 test_data_age_cannot_expire_visibility_or_renew_a_view
  - AC-05: PR #2871: APPROVED on exact head 673e4c16 by gemini-4-neon-high (comment 7768025031); PR and merge-group CI Gate SUCCESS; merged via queue as 8e364ea8; head branch gone
  - Note: AC-05 is unticked only because the PR keyword closed the issue; landing and clean closeout are recorded on #2800. #2874 (59e7dbeb) added the same check to further public views.
- [machinery#2895](https://github.com/agentic-machinery/machinery/issues/2895) Rules: one order of the Ukrainian sources, ULIF and VESUM first. PRs: machinery#2896 (merged), lu#14030 (merged).
  - AC-01: agents_extensions/shared/rules/core.md:97-100 and rows :109-:112 (VESUM/ULIF, then SUM-20, then VTS by name); SUM-11 never a source at :121; 39,790 bytes on main
  - AC-02: Case-insensitive git grep for sum20 and the Cyrillic dictionary names over rules, skills, docs, code: verify-ukrainian, coordinator, reviewer, short-rules and start all follow the P5 order
  - AC-03: 7c7d61d3 is an ancestor of v0.1.134; recorded evidence in the issue: the installed endpoint returned the new text (39,844 bytes) with matching hash
  - Note: Review APPROVED on exact head 0b529529 (comment 7804606618), gates green.
- [machinery#2905](https://github.com/agentic-machinery/machinery/issues/2905) News store and security matcher: advisories and project news in one table, read through the Monitor. PRs: machinery#2909 (merged), machinery#2919 (closed), machinery#2920 (closed), machinery#2925 (merged), infra#2218 (merged).
  - AC-01: lu_machinery/control_plane/news_store.py (add, judge, list, clean), api/news_router.py mounted at main.py:2770; tests/control_plane/test_news_store.py:171; table DDL landed in the companion repository
  - AC-02: lu_machinery/security/advisory_match.py; tests/security/test_advisory_match.py:35 (planted and fixed), :172 and :250 (unreadable feed is unknown, exit 3)
  - AC-03: dashboards/news.html:36 untrusted banner and escapeHtml on every field; API sets untrusted_external_data; tests/api/test_news_router.py:167
  - AC-04: news_store.py:388-403 clean_news 14/180/90 days on unprotected rows; tests/control_plane/test_news_store.py:243
  - AC-05: PR #2909 APPROVED on 40d62f6f (7812062228), merged d8ebc0ff; PR #2925 APPROVED on 3ec8e2f8 (7817691484), merged aa08323e; PR and merge-group CI Gate SUCCESS on both
  - Note: Terminal goal was deploy: the live migration and the KEV reachability check were left as post-merge work for the CTO seat, and no receipt for them is on the issue. The branch of #2909 (agy/cto-3161-news) still exists.
- [machinery#2906](https://github.com/agentic-machinery/machinery/issues/2906) Account watch: spend expiring allowance on prepared work, choose the account that ends first. PRs: machinery#2911 (merged), machinery#2967 (merged), machinery#3055 (merged).
  - AC-01: lu_machinery/review/reviewer_scheduler.py bind_agy_review_account ranks last day, pace deficit, earliest reset, then room; tests/review/test_luna_max_routing_contract.py:1315
  - AC-02: tests/fleet/test_account_watch.py:103 (owner and CTO reserve, conserve, stale) and :175 (paid credits refused without a rule)
  - AC-03: tests/fleet/test_account_watch.py:199 test_account_watch_dispatches_nothing_and_alerts_when_queue_empty; :728 no repeat on reset jitter
  - AC-04: tests/fleet/test_account_watch.py:234 read-only and window idempotency, :471 next job only after the last ended, :818 reservation kept on dispatch timeout
  - AC-05: lu_machinery/config/pool_pace.yaml account_watch.enabled; tests/fleet/test_account_watch.py:286 kill switch test
  - AC-06: PR #2911 APPROVED on c25bb93b (7810254849), #2967 on 9995f878, #3055 on 99e1c8ac (7886127944); CI Gate SUCCESS; merged 001ec3d1, 68e631cf, 4e3c69dd
  - Note: #3055 deliberately replaced the original 12-hour/2-percent start rule with the last-24-hours rule; the ACs still hold. Some test names quoted in the issue were renamed since. No live automatic start is recorded on the issue.
- [machinery#2921](https://github.com/agentic-machinery/machinery/issues/2921) Known issue from PR #2917 F4: release advance cannot resume with a replacement release PR. PRs: machinery#2990 (merged).
  - AC-01: lu_machinery/release_advance.py allow_pr_replacement and cleared pr key on resume (2dae77f4); tests/test_release_advance.py test_resume_adopts_replacement_release_pr_and_stops_when_no_open_pr_exists
  - AC-02: Same test covers closed-only and absent PRs; the PR #2990 body lists this case as failing closed
  - AC-03: PR #2990: APPROVED on exact head 22cf19e5 by claude-opus-5-5 (comment 7855980369); PR and merge-group CI Gate SUCCESS; merged via queue as 2dae77f4; head branch gone
  - Note: The three boxes are still unticked because the PR keyword closed the issue; all are met. The CLI replay asked for under Verify is recorded in the PR body.
- [machinery#2922](https://github.com/agentic-machinery/machinery/issues/2922) Known issue from PR #2917 F5: a repeated identical release stop is not delivered. PRs: machinery#2990 (merged).
  - AC-01: release_advance.py:925 adds the resume generation to the key; test_release_advance.py:1519 uses a fake that dedupes by key and refuses a changed body.
  - AC-02: PR #2990 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
- [machinery#2929](https://github.com/agentic-machinery/machinery/issues/2929) Dispatch admission counts writers on the other server against the write limit of this one. PRs: machinery#2931 (merged).
  - AC-01: dispatch_admission.py:4500 counts placed writers separately; tests at test_dispatch_admission.py:77 and :107 (18f714f3).
  - AC-02: dispatch_admission.py:4465 on_meter includes placed records; the :77 test keeps the meter count. PR #2931 records the refusal at the destination limit.
  - AC-03: dispatch_admission.py:929 "N writers here, M placed elsewhere"; to_record has placed_write_workers (:1006).
  - AC-04: test_placed_writers_use_their_meter_but_not_local_write_slots, parametrized on the local count with 5 placed.
  - AC-05: PR #2931 body, section "AC-05 consumer audit", lists admission, scaler, capacity pick, Monitor, keeper and account checks.
- [machinery#2955](https://github.com/agentic-machinery/machinery/issues/2955) Telemetry: burn per pool in pp/h with per-task token attribution, panel and alerts. PRs: machinery#2971 (merged).
  - AC-01: pool_burn_attribution.py:704 monitor_pool_burn_\*; test_stale_or_missing_readings_are_exported_as_unknown_never_zero.
  - AC-02: monitor_task_tokens and monitor_task_usage_state (pool_burn_attribution.py:731-735); test_running_tasks_report_incremental_usage_or_say_why_not.
  - AC-03: subscriptions.html:581 "Burn now, and what causes it"; test_pool_burn_names_consumers_on_the_page_without_private_detail.
  - AC-04: account_watch.py:387 burn_alert, sent to claude-cto with top consumers (:630-647); test_burn_alerts_fire_both_ways_once_and_name_the_consumers.
  - AC-05: test_routing_budget.py:1810 and :1841, test_snapshot_collector.py:2291 (per-task series reach only the loopback scrape).
- [machinery#2958](https://github.com/agentic-machinery/machinery/issues/2958) CI: timed-traceback coverage test depends on runner timing and ejects queue PRs. PRs: machinery#2959 (merged).
  - AC-01: test_coverage_ref.py:254-256 asserts exit 0, the survival line and an ast.py unparse frame in the trace.
  - AC-02: The literal __repr__ waits on an event set by the first real dump before unparse can return (test_coverage_ref.py:217-232).
  - AC-03: 64b76099 touches only tests/ci/test_coverage_ref.py.
- [machinery#2961](https://github.com/agentic-machinery/machinery/issues/2961) CI: telemetry page test depends on headless Chrome speed and ejects queue PRs. PRs: machinery#2962 (merged).
  - AC-01: test_telemetry_query_api.py:1144 is present on main; the PR records 4 of 4 mutation probes caught.
  - AC-02: The probe waits for /probe-result or /probe-error (:1052-1055); virtual-time-budget and dump-dom are gone. Only a 90 s stall watchdog remains (:861).
  - AC-03: 16b8b4f4 touches only tests/api/test_telemetry_query_api.py.
- [machinery#2981](https://github.com/agentic-machinery/machinery/issues/2981) Stop prompting the Claude CTO seat for the recall test after compaction. PRs: machinery#3034 (merged).
  - AC-01: claude_lane.py:104-110 prints reread steps and the 200K line only; context-monitor.sh:216 has no recall text.
  - AC-02: claude_lane.py keeps only the compact command (cf7b242d); tests test_claude_lane.py:62 and test_session_setup_isolation.py:674, :700 cover CTO and coordinator seats.
  - AC-03: thread-rollover/references/health.md:37 and :43 name lease and live workers.
  - AC-04: PR #3034 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
  - Note: Recall text left on main serves Codex, Gemini and Muse seats, which the issue excludes. AC-04 box unticked, but its evidence exists.
- [machinery#2983](https://github.com/agentic-machinery/machinery/issues/2983) Admission: reviews get their own slots so a busy coordinator can still review. PRs: machinery#3005 (merged).
  - AC-01: host_admission.py check_turn_child_cap counts reviews separately; dry-run and live cases in test_orchestrator_mode.py (62ac6521).
  - AC-02: admission_limits.json: max_review_children_per_turn 3; store.py:735 turn_review_child_cap; tested at test_orchestrator_mode.py:3572.
  - AC-03: The change alters only the turn cap; test_orchestrator_mode.py:3332 names skipped memory, meter and release-hold checks as its defect class.
  - AC-04: PR #3005 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
  - Note: Two non-blocking review residuals are recorded on #2862.
- [machinery#2986](https://github.com/agentic-machinery/machinery/issues/2986) GitHub API: conditional requests and per-caller budget for snapshot_collector, backoff in stalled_work under pool_exhausted. PRs: machinery#2992 (merged).
  - AC-01: github_client.py:2045 sends the ETag; github_rest_cache.py:115 accepts 304; test_snapshot_collector.py:2437.
  - AC-02: snapshot_collector.py:146 builds the budget and floor, applied by caller_budget_scope; tests test_snapshot_collector.py:2550 and :2649.
  - AC-03: stalled_work.py:424 bounded backoff, checkpointed as github_backoff_until; test_stalled_work.py:1200.
  - AC-04: PR #2992 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
- [machinery#2991](https://github.com/agentic-machinery/machinery/issues/2991) Coordinator shift report key trips the OPSEC host-port sweep (blocks 0.1.139). PRs: machinery#2993 (merged), lu#14089 (merged).
  - AC-01: coordinator_shift_report.py:160 returns "coordinator-shift-report-&lt;date&gt;" (104f7fca).
  - AC-02: test_process_report.py:1047 imports scan_body and scan_text from api/opsec_scan and expects no finding.
  - AC-03: lu 58fda28c adopted 0.1.139 (PR #14089, merged); lu known_leaks.toml has no coordinator or process-report entry.
- [machinery#3009](https://github.com/agentic-machinery/machinery/issues/3009) Pace and credits: per-pool spend_down setting for codex:a and 'credits left' on weekly pace view. PRs: machinery#3011 (merged), lu#14092 (merged).
  - AC-01: pool_pace.yaml:64 spend_down true; subscriptions.py:1073 defaults to false; tests test_routing_budget.py:1982 and :2002 cover both kinds of pool.
  - AC-02: credit_lane.py:1734 spend_down_admission_defer; tests test_dispatch_admission.py:1170 and :1326 (fail closed).
  - AC-03: state_router.py:4220 _pace_credits_left; index.html:412-414; tests test_pace_endpoint.py:1180 and :1263.
  - AC-04: PR #3011 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
  - Note: All boxes are unticked in the body, but every criterion is met on main.
- [machinery#3015](https://github.com/agentic-machinery/machinery/issues/3015) API adoption (1/4): point skills, rules, and briefs at existing Monitor API endpoints. PRs: machinery#3048 (merged).
  - AC-01: 4be39131 updates 14 skill, prompt and rule files. The closeout note moves the rows in core.md and three rules files to #3017 and #3018.
  - AC-02: test_skill_instruction_routes.py:273 checks named routes against the live API; the remaining gh pr list and df lines are per-branch or fallback checks.
  - AC-03: PR #3048 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
  - Note: #3017 and #3018 are both still open, and neither lists the moved rows as criteria (model-assignment.md:855 still says df -h), so those rows could get lost.
- [machinery#3016](https://github.com/agentic-machinery/machinery/issues/3016) API adoption (2/4): remove dead 410 Gone routes and duplicate aliases with tests and docs. PRs: machinery#3047 (merged), machinery#3071 (merged).
  - AC-01: ad1c9947 removes 12 routes and 98c5f384 the last three POST stubs. The other kept routes have a reason each in the PR #3047 body.
  - AC-02: test_route_contracts.py:48 fails on any duplicate alias or returned stub and asserts 404 for each removed route.
  - AC-03: PR #3047 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
  - Note: Reviewed by GPT-6.2 Sol, not Opus 5.5 as written, because Opus was the author. Product docs and recipes residue is in #3062 (open).
- [machinery#3023](https://github.com/agentic-machinery/machinery/issues/3023) Host hardening: enable auditd via IaC with bounded log size and drift alert. PRs: infra#2257 (merged).
  - AC-01: infra 60eafaff applies the audit role to all inventory hosts; the role checks the file size and count bounds and rotates.
  - AC-02: AuditdServiceInactive rule plus promtool unit tests and an all-hosts coverage test (infra 60eafaff).
  - AC-03: Recorded evidence: closing comment of 2026-12-19 reports is-active "active" and is-enabled "enabled" on both hosts after the apply.
- [machinery#3028](https://github.com/agentic-machinery/machinery/issues/3028) Placed read-only tasks lose their artifacts and coordinator messages. PRs: machinery#3029 (merged).
  - AC-01: placement.py:697 export_artifacts and :1776 _prepare_artifacts; test_placement_dispatch.py:1053 test_placed_read_only_artifacts_survive_peer_release.
  - AC-02: tests/fleet_comms/test_peer_relay.py:119 test_read_only_question_reaches_coordinator_before_final_delivery (e1f51e50).
  - AC-03: test_write_boundary.py:100 test_placed_artifacts_writable_only_inside_own_directory; the PR records that the base failed it.
- [machinery#3032](https://github.com/agentic-machinery/machinery/issues/3032) Sources prune keeps only the live release once older ones are in the offsite backup. PRs: machinery#3033 (merged).
  - AC-01: generation_backups.py:180 verify reads back size and SHA-256; test_generation_restore.py:2038 covers it.
  - AC-02: Reason code backup_unverified, tested in test_generation_restore.py (2bc0be9f).
  - AC-03: test_generation_restore.py:2038 test_prune_lost_rollback_copy_or_disk_exhaustion and :2016 (stalled readback).
  - AC-04: agents_extensions/shared/rules/storage-topology.md:157-186, rule 5.
- [machinery#3035](https://github.com/agentic-machinery/machinery/issues/3035) AGY read-only tasks cannot deliver results through Fleet (interpreter missing in sandbox). PRs: machinery#3036 (merged).
  - AC-01: 4f836409 changes agy_sandbox.py and write_boundary.py; the issue records a live child message received and acknowledged by its parent.
  - AC-02: worker.py:4723 returns the sealed reply to the parent run only; test_agy_readonly_inputs.py:449.
  - AC-03: test_agy_readonly_inputs.py:478 test_agy_unreachable_delivery_tool_in_sandbox.
  - Note: A wording follow-up is open as #3037.
- [machinery#3053](https://github.com/agentic-machinery/machinery/issues/3053) Two-strike gate: a third PR for an issue needs a written diagnosis; same-title retries refused. PRs: machinery#3060 (merged).
  - AC-01: publish/github.py:1818 marker and retry gate; test_pr_create_guards.py:619.
  - AC-02: test_pr_create_guards.py:627 test_pr_create_refuses_same_title_retry_until_a_diagnosis_follows_that_pr.
  - AC-03: docs/runbooks/pr-retries.md documents the refusal, marker and time rule.
  - AC-04: PR #3060 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
  - Note: In release 0.1.142 and later. Release PRs are exempt on purpose.
- [machinery#3054](https://github.com/agentic-machinery/machinery/issues/3054) CI enforces the review of record: run queue_review_gate on the merge group. PRs: machinery#3059 (merged), machinery#3100 (merged).
  - AC-01: machinery ci-gate.yml:1772 and product ci.yml:1395 run queue_review_gate; test_queue_review_gate.py:577 covers unreviewed and reviewed PRs.
  - AC-02: Filed and linked as infra#2278, which is still open; the infra check itself does not exist yet.
  - AC-03: docs/runbooks/ci-gate.md:304-353 describes the gate.
  - AC-04: PR #3059 merged with CI Gate and fleet/cross-family-review both SUCCESS on its head; merge commit is on main.
  - Note: Trivial members pass without a review status by design. #3096 (gate ejects approved PRs when the candidate is replaced) is still open, though #3100 merged a fix.
- [machinery#3141](https://github.com/agentic-machinery/machinery/issues/3141) Signal loop holds a read transaction across file I/O and gets killed by the idle timeout. PRs: machinery#3142 (merged).
  - AC-01: 073a915f moves conn.commit() ahead of both in signals/loop.py; test_loop_integration.py:1253 fails if a transaction is open.
  - AC-02: Recorded evidence: merge-group run 50727237201, 8 of 8 passed in test_loop_integration.py; merged as 073a915f.
- [machinery#3148](https://github.com/agentic-machinery/machinery/issues/3148) Pre-commit in a dispatch worktree reads lint config from the primary checkout. PRs: machinery#3153 (merged).
  - AC-01: boundary_ratchet.py:1084 _default_root prefers the current checkout; test_boundary_ratchet.py:367 runs a real git commit hook.
  - AC-02: The same _default_root is in lint_raw_rm_rf, lint_control_plane_sqlite, lint_tmp_paths and subprocess_timeout_guard; test_path_safety.py:384.
  - Note: Criteria are written as results, so they were judged as stated. The fix is newer than release 0.1.143 and reaches the product hooks with the next release.
- [machinery#3150](https://github.com/agentic-machinery/machinery/issues/3150) Contribute to external repositories through a private host overlay. PRs: machinery#3155 (merged).
  - AC-01: Schema in fleet_repos.py and config_layer/schemas.py; tests/dispatcher/test_external_repositories.py:66 and :275.
  - AC-02: publish/github.py:6410 _external_target; test_external_repositories.py:195 maintainer actions never reach transport.
  - AC-03: test_external_repositories.py:128 test_sibling_dispatch_review_and_settlement_use_same_checkout.
  - AC-04: Defaults documented in the fleet_repos.yaml header; publish/github.py:6445 _external_ready; test_external_repositories.py:248.
  - AC-05: docs/runbooks/external-repositories.md.

### kube-dojo.github.io (77)

- [kube#3628](https://github.com/kube-dojo/kube-dojo.github.io/issues/3628) [Content upgrade T01-P14] Full-send Git Troubleshooting and Search with whole-page evidence. PRs: kube#3653 (merged), kube#3661 (merged), kube#3663 (merged), kube#3666 (merged), kube#3675 (merged), kube#4510 (merged), kube#4521 (merged), kube#4525 (merged), kube#4526 (merged).
  - D1: Page sha256 d77d2c54 equals its ledger row; bind_page returns accepted=True. Verifier 139/139 supported, 0 omitted, family anthropic (docs/content-upgrade/reviews/2026-12-08-git-deep-dive-module-6-fix-round-2-record.md).
  - D2: Recorded evidence: ledger row gives lesson 36/40, lab 22/25, 35/35 guidance entries, reviewer family google (2026-12-08-git-deep-dive-module-6-fix-1-guidance-editorial.json).
  - D3: scripts/labs/proofs/gdd-6-troubleshooting.json; hosted lab run 48081495310 on a main push succeeded.
  - D4: Recorded evidence: 2026-12-08-git-deep-dive-module-6-fix-round-2-deployed-smoke.json, HTTP 200 and 5/5 text and next-link checks, Pages run 48118244592.
  - D5: page-reviews.json row: disposition retain, all six layers pass, acceptance_refs set 2026-12-08 for digest d77d2c54; landed in 759d5c7cc (PR 4526).
  - Note: No AC list; criteria derived from the body. The live check on the current bytes is HTTP text, not a browser walkthrough; the later acceptance contract (evidence-and-acceptance.md) requires no separate GUI demonstration.
- [kube#3662](https://github.com/kube-dojo/kube-dojo.github.io/issues/3662) quality: complete ConfigMaps and Secrets module evidence. PRs: kube#3667 (merged), kube#3671 (merged), kube#3674 (merged), kube#3678 (merged), kube#3682 (merged), kube#3686 (merged), kube#3696 (merged), kube#4375 (merged), kube#4395 (merged), kube#4398 (merged).
  - D1: Page sha256 2bf3d7fd equals its ledger row; bind_page returns accepted=True. Verifier 111/111 SUPPORTED, 0 omissions (2026-12-07-kubernetes-basics-module-1.6-fix1-source-acceptance.json).
  - D2: Recorded evidence: ledger work row gives lesson 34/40, lab 21/25 and 25/25 guidance claims at this digest.
  - D3: scripts/labs/proofs/kb-1.6-configmaps-secrets.json; hosted lab run 47871562983 on a main push succeeded.
  - D4: Recorded evidence: 2026-12-07-kubernetes-basics-module-1.6-fix1-deployed-smoke.json, five live checks, Pages run 47909654413.
  - D5: page-reviews.json row: disposition retain, all six layers pass, acceptance_refs set 2026-12-07 for digest 2bf3d7fd; landed in 12b18d49f (PR 4398).
  - Note: No AC list; criteria derived from the body. The open findings in the October audits were superseded by the December review rounds. The live check is HTTP text, not a browser walkthrough.
- [kube#3680](https://github.com/kube-dojo/kube-dojo.github.io/issues/3680) quality: complete Namespaces and Labels module evidence. PRs: kube#3681 (merged), kube#3684 (merged), kube#3697 (merged), kube#3729 (merged), kube#3730 (merged), kube#3731 (merged), kube#3739 (merged), kube#4404 (merged), kube#4408 (merged), kube#4410 (merged).
  - D1: Page sha256 b3665040 equals its ledger row; bind_page returns accepted=True. Verifier 155/155 SUPPORTED, 0 omissions (2026-12-07-kubernetes-basics-module-1.7-fix-round3-source-receipt.json).
  - D2: Recorded evidence: ledger work row gives lesson 35/40, lab 21/25 and 13/13 guidance claims at this digest.
  - D3: scripts/labs/proofs/kb-1.7-namespaces-labels.json; hosted lab run 47933393590 on a main push succeeded.
  - D4: Recorded evidence: 2026-12-07-kubernetes-basics-module-1.7-fix-round3-deployed-smoke.json, nine live checks, Pages run 47933393675.
  - D5: page-reviews.json row: disposition retain, all six layers pass, acceptance_refs set 2026-12-07 for digest b3665040; landed in 40b52993f (PR 4410).
  - Note: No AC list; criteria derived from the body. The October "final review pending" state was superseded by the December rounds. The live check is HTTP text, not a browser walkthrough.
- [kube#3685](https://github.com/kube-dojo/kube-dojo.github.io/issues/3685) quality: complete YAML and Kubernetes module evidence. PRs: kube#3688 (merged), kube#3694 (merged), kube#3704 (merged), kube#3715 (merged), kube#3716 (merged), kube#3717 (merged), kube#4407 (merged), kube#4518 (merged), kube#4546 (merged).
  - D1: Page sha256 22bff291 equals its ledger row; bind_page returns accepted=True. Verifier 127/127 SUPPORTED, 0 uncovered (2026-12-08-kubernetes-basics-module-1.8-link-round-1-source-acceptance.json).
  - D2: Recorded evidence: teaching 35/40, practice 23/25 on digest 9a3a79dd; re-reviewed after the one-link change in 2026-12-08-kubernetes-basics-module-1.8-link-editorial-round-1.json.
  - D3: scripts/labs/proofs/kb-1.8-yaml-kubernetes.json; hosted lab run 48110972307 on the PR 4518 head succeeded.
  - D4: Recorded evidence: reviews/rebind-smoke/.../module-1.8-yaml-kubernetes.md/4518.json, live next-lesson link check, Pages run 48189428509.
  - D5: page-reviews.json row: disposition retain, all six layers pass, acceptance_refs set 2026-12-08; landed in de5ea07ce (PR 4518) and 4ad0a92cb (PR 4546).
  - Note: No AC list; criteria derived from the body. Immaterial: the separate "work" row for this page still carries the older digest 9a3a79dd, so its progress note is stale. The acceptance row is current.
- [kube#3879](https://github.com/kube-dojo/kube-dojo.github.io/issues/3879) local UI: remove remaining agent-machinery leftovers and add a pre-push secret check. PRs: kube#4747 (merged), kube#3909 (merged), kube#3901 (merged).
  - AC-01: No activity route or bridge text in local_api.py; :2882-2914 drops session and brief dirs and excludes 21 agent docs; no Operator panel line; .clawpatch gone; agent_telemetry.py has only record-build.
  - AC-01b: Recorded evidence: closing comment shows a planted secret refused by the agent git shim; machinery has lu_machinery/agent_runtime/shims/git and opsec/git_push.py. .githooks/pre-push is unchanged by decision.
  - AC-02: PR 4747: APPROVED at head f4ae553c after five change-request rounds; 19 checks succeeded and 2 skipped; merged as 538b5c957, on main.
  - Note: All seven residuals checked on main. /operator remains only as a redirect to the leases view (local_api.py:4783), which the PR lists as kept.
- [kube#3952](https://github.com/kube-dojo/kube-dojo.github.io/issues/3952) Live broken links: /404 is the most-visited path (581 visitors), and the required link check does not catch them. PRs: kube#3955 (merged), kube#3957 (merged), kube#3959 (merged), kube#3964 (merged).
  - D1: I ran scripts/check_site_health.py on main: 0 errors over 8477 links.
  - D2: No link to /platform/disciplines/data-ai/ remains in src; developer-experience redirects at astro.config.mjs:1564 and :2445.
  - D3: astro.config.mjs:2654-2659; a live /v1.36/ path answers 200 through its redirect.
  - D4: src/content/docs/404.mdx:19-25.
  - D5: scripts/check_site_health.py source and built-output link checks; .github/workflows/link-check.yml, and build-check.yml runs it with --dist-only dist.
  - D6: PR 3959 (79c1db5de): 88 retargeted, 25 archived, 82 removed (recorded evidence). Remaining hits I sampled are web.archive.org links.
  - Note: No AC list; criteria derived from the body. The optional /404/ canonical suggestion was not done: that path still answers 404 live. Issue 4770 is open for further built-link work.
- [kube#3968](https://github.com/kube-dojo/kube-dojo.github.io/issues/3968) Crash-loop logs exercise: lengthen the crash run in CKAD 3.2 and the Ukrainian CKA 5.1 page. PRs: kube#4746 (merged), kube#3963 (merged).
  - AC-01: k8s/ckad module-3.2-logging.md:553,683,724 and uk/k8s/cka module-5.1-methodology.md:500,1162 use sleep 30 with the explanation.
  - AC-02: PR 4746: recorded APPROVED on final head 4a060030; every CI check that ran succeeded; merged as c9ff8b5c1.
  - Note: The CKAD 3.2 blocks were not themselves run on a cluster; this is recorded.
- [kube#3991](https://github.com/kube-dojo/kube-dojo.github.io/issues/3991) Daily Dojo: tool modules may cite their official tool documentation. PRs: kube#3993 (merged).
  - AC-01: tests/daily-state.test.ts:391-399,783,895-909: host and prefix allowlist with planted bad hosts.
  - AC-02: PR 3993: recorded APPROVED on final head 6fb5688f; every CI check that ran succeeded; merged as 17740ae5a.
  - Note: The CKA 1.3 and 1.4 packs that prompted this were later withdrawn by 76254db61 (PR 4308); the host rule stays.
- [kube#3992](https://github.com/kube-dojo/kube-dojo.github.io/issues/3992) Dependency updates: review and land the three open Dependabot PRs (2026-12-02). PRs: kube#3987 (merged), kube#3988 (merged), kube#3990 (merged).
  - AC-01: All three landed and are on main: 50a668747, 10aba30e8, 7d64fa7eb.
  - AC-02: PRs 3987, 3988 and 3990 each have a recorded APPROVED on the final head and green CI.
- [kube#3994](https://github.com/kube-dojo/kube-dojo.github.io/issues/3994) Kustomize: stop teaching commonLabels as current outside the CKA track. PRs: kube#3995 (merged).
  - AC-01: git grep on main: remaining mentions are deprecation notes, e.g. module-3.6-multi-cluster.md:559, module-2.4-helm-kustomize.md:543,760,1357, module-2-advanced-merging.md:248,959.
  - AC-02: PR 3995: recorded APPROVED on final head 465da649; every CI check that ran succeeded; merged as d80333063.
- [kube#3996](https://github.com/kube-dojo/kube-dojo.github.io/issues/3996) Security: lock ws at 8.23.0 or later (CVE-2026-140009). PRs: kube#3997 (merged).
  - AC-01: package-lock.json:10282 locks ws 8.23.1, the only ws entry; package.json:47 has the override.
  - AC-02: PR 3997: recorded APPROVED on final head 2a493a66; every CI check that ran succeeded; merged as cf77e85d0. The Trivy dependency scan succeeded.
- [kube#3998](https://github.com/kube-dojo/kube-dojo.github.io/issues/3998) CKA source citations and uk Kustomize wording residuals from PRs 3993 and 3995. PRs: kube#3999 (merged).
  - AC-01: F1: prefix allowlist, tests/daily-state.test.ts:391-399. F3: uk module-1.4-kustomize.md:373,815. F2 was fixed in the CKA 1.3 pack, which 76254db61 later withdrew.
  - AC-02: PR 3999: recorded APPROVED on final head a98b688d; every CI check that ran succeeded; merged as 0e08ad725.
- [kube#4003](https://github.com/kube-dojo/kube-dojo.github.io/issues/4003) Ukrainian mirrors of CKA 3.1, 3.2 and 3.3 match the renewed English modules. PRs: kube#4007 (merged).
  - AC-01: No ETCDCTL_API left in uk; English and uk have equal fence counts (116, 78, 78) and equal H2 counts (15, 17, 16).
  - AC-02: PR 4007: recorded APPROVED on final head 4d913b5f; every CI check that ran succeeded; merged as 0f49af522.
  - Note: The English pages changed again after this work; the Ukrainian mirrors have not been re-synced since. That is later drift under the open umbrella 2291, not a gap in this delivery.
- [kube#4004](https://github.com/kube-dojo/kube-dojo.github.io/issues/4004) Killercoda scenarios for CKA 3.1, 3.2 and 3.3 match the renewed modules. PRs: kubedojo-labs#114 (merged).
  - AC-01: Labs scripts/ci/scenarios.py:13 lists them; labs main run 50765548538 (2026-12-21) ran cka-3.1, 3.2 and 3.3 successfully.
  - AC-02: Labs PR 114: recorded APPROVED on final head 9a462c6f; CI green; merged as 22668456d, on labs main.
  - Note: An interactive check on the hosted lab site was not done; the closing comment records that.
- [kube#4006](https://github.com/kube-dojo/kube-dojo.github.io/issues/4006) CKA 5.6 traffic-policy wording and CKA 3.3 lab expectation fixes. PRs: kube#4027 (merged), kube#4022 (closed).
  - AC-01: module-5.6-services.md:277 names the terminating fallback; module-3.3-dns.md:1137,1165 checks every CoreDNS Pod; the uk 3.3 page matches at :1132,1160.
  - AC-02: PR 4027: recorded APPROVED on final head 87a9e7a7; every CI check that ran succeeded; merged as dccf51755.
  - Note: PR 4022 was closed and replaced by PR 4027.
- [kube#4010](https://github.com/kube-dojo/kube-dojo.github.io/issues/4010) Ukrainian mirrors of CKA 3.5, 3.6, 3.7 and 3.8 match the renewed English modules. PRs: kube#4019 (merged).
  - AC-01: Equal fence counts (86, 98, 70, 76) and H2 counts (20, 18, 16, 15); site health is clean on main.
  - AC-02: Recorded evidence: the dictionary checks are listed on PR 4019 and in its Ukrainian review.
  - AC-99: PR 4019: recorded APPROVED on final head 5be37167; every CI check that ran succeeded; merged as a1d1fb690.
  - Note: The English pages changed again after this work; the Ukrainian mirrors have not been re-synced since. That is later drift under the open umbrella 2291, not a gap in this delivery.
- [kube#4011](https://github.com/kube-dojo/kube-dojo.github.io/issues/4011) Killercoda scenarios for CKA 3.5, 3.6, 3.7 and 3.8 run the renewed 1.37 labs. PRs: kubedojo-labs#115 (merged).
  - AC-01: Labs scripts/ci/scenarios.py:14-15; labs main run 50765548538 (2026-12-21) ran cka-3.5, 3.6, 3.7 and 3.8 successfully.
  - AC-99: Labs PR 115: recorded APPROVED on final head 50cd0fcd; CI green; merged as bcb1b9a96, on labs main.
- [kube#4013](https://github.com/kube-dojo/kube-dojo.github.io/issues/4013) CKA 5.5 Task 4 proves network policy enforcement with a traffic test. PRs: kube#4043 (merged), kube#4042 (merged).
  - AC-01: CKA module-5.5-networking.md:936-966 and :1042-1047; kind run 46975697136 is recorded evidence.
  - AC-99: PR 4043: recorded APPROVED on final head c860261e; every CI check that ran succeeded; merged as 2c04f155f.
- [kube#4014](https://github.com/kube-dojo/kube-dojo.github.io/issues/4014) CKA 3.4 lab follows the current lab rules. PRs: kube#4044 (merged).
  - AC-01: CKA module-3.4-ingress.md:807-923 (Setup) and :1648-1693 (Cleanup); site health checks 17-19 clean; run 46979745038 recorded.
  - AC-99: PR 4044: recorded APPROVED on final head aed9138d; every CI check that ran succeeded; merged as 9946f7860.
- [kube#4016](https://github.com/kube-dojo/kube-dojo.github.io/issues/4016) Daily Dojo test checks that the "Short on time?" banner count matches its pack. PRs: kube#4028 (merged).
  - AC-01: tests/daily-state.test.ts:790-804 and :1016-1056; the planted-mismatch failure is recorded evidence.
  - AC-99: PR 4028: recorded APPROVED on final head 5fb66ef7; every CI check that ran succeeded; merged as 48e787055.
- [kube#4020](https://github.com/kube-dojo/kube-dojo.github.io/issues/4020) Renewed kind labs: bind Cleanup to the Setup Docker daemon and guard expected refusals. PRs: kube#4032 (merged).
  - AC-01: scripts/check_site_health.py:1797-1862 (check 18) is clean in my run on main; tests/test_check_site_health.py:256 plants the failing copy.
  - AC-02: PR 4032: recorded APPROVED on final head f9a9a601; every CI check that ran succeeded; merged as e1d7bc53f.
- [kube#4026](https://github.com/kube-dojo/kube-dojo.github.io/issues/4026) CKAD 4.1 ConfigMaps: correct which envFrom keys older kubelets skipped. PRs: kube#4746 (merged), kube#4029 (merged).
  - AC-01: CKAD module-4.1-configmaps.md:212,518,603 and uk :168; KCNA 2.4:193 and uk :201; uk CKAD 4.2:253. The live uk page shows the corrected key.
  - AC-02: PR 4746: recorded APPROVED on final head 4a060030; every CI check that ran succeeded; merged as c9ff8b5c1.
  - AC-03: Recorded evidence: both reviewers of PR 4746 checked the English page against the upstream source.
  - AC-04: PR 4029 (07d2a5598) and PR 4746 (c9ff8b5c1) both have a recorded APPROVED on the final head and green CI.
  - AC-05: Comment on 2280 dated 2026-12-17 links it.
- [kube#4034](https://github.com/kube-dojo/kube-dojo.github.io/issues/4034) Citation allowlist: admit Apple, Intel and Sandisk vendor docs and the Computer History Museum. PRs: kube#4037 (merged).
  - AC-01: docs/citation-trusted-domains.yaml:102,105,106 (vendor tier) and :156 (general tier).
  - AC-02: PR 4037: recorded APPROVED on final head b8ef3a7b; every CI check that ran succeeded; merged as fac83e175.
- [kube#4035](https://github.com/kube-dojo/kube-dojo.github.io/issues/4035) English kind labs: specific refusal matchers and recorded Docker daemon on 29 pages. PRs: kube#4046 (merged), kube#4040 (merged), kube#4042 (merged), kube#4043 (merged), kube#4044 (merged).
  - AC-01: scripts/check_site_health.py:1880 and :2654-2719 (check 19) is clean on 37 pages in my run; test at tests/test_check_site_health.py:307.
  - AC-02: PR 4046: recorded APPROVED on final head c5514a4a; every CI check that ran succeeded; merged as 1192b0524. PRs 4040, 4042, 4043 and 4044 likewise.
  - Note: The CKA 5.5 leftover was fixed later by PR 4061.
- [kube#4038](https://github.com/kube-dojo/kube-dojo.github.io/issues/4038) Labs: cka-3.3-dns step 5 check fails on CoreDNS reload timing. PRs: kubedojo-labs#117 (merged).
  - AC-01: Root cause is in the PR body; run 46938343219 on the fix head; cka-3.3-dns also succeeded in labs main run 50765548538 (2026-12-21).
  - AC-02: Labs PR 117: recorded APPROVED on final head f12adde9; CI green; merged as 2017d40b6, on labs main.
- [kube#4045](https://github.com/kube-dojo/kube-dojo.github.io/issues/4045) CKA 3.4 timed drills: state expected results and run them on kind. PRs: kube#4047 (merged).
  - AC-01: CKA module-3.4-ingress.md:1312,1355,1403,1453,1469,1507,1544,1644; run 46995272068 is recorded evidence.
  - AC-02: PR 4047: recorded APPROVED on final head ebc4c0ce; every CI check that ran succeeded; merged as dfd0b326b.
- [kube#4048](https://github.com/kube-dojo/kube-dojo.github.io/issues/4048) Kind labs keep the Docker daemon record until cleanup finishes; check 19 selects pages by content. PRs: kube#4061 (merged).
  - AC-01: No scope lists left; lab_pages_with_daemon_record at scripts/check_site_health.py:2654 selects 37 pages, equal to my git grep census, 0 errors; test :792.
  - AC-02: PR 4061: recorded APPROVED on final head 68e0a011; every CI check that ran succeeded; merged as a0c71037c.
  - Note: Cleanup retry was proven with fake commands, not on a real kind cluster; the PR says so.
- [kube#4049](https://github.com/kube-dojo/kube-dojo.github.io/issues/4049) CKA 5.2: name the Pod restart-all-containers condition that Kubernetes 1.37 sets. PRs: kube#4743 (merged).
  - AC-01: module-5.2-application-failures.md:223,230 name AllContainersRestarting with the source link; the live page shows it.
  - AC-02: PR 4743: recorded APPROVED on final head 0e3cc27f; every CI check that ran succeeded; merged as ef49fa87d.
  - AC-03: Recorded evidence: reviews on PR 4743 checked the v1.37.0 source.
  - AC-04: Same evidence as AC-02; ef49fa87d is on main.
  - AC-05 **NOT MET** Link results and outstanding dispositions on 2280: No mention of issue 4049 or PR 4743 in the 2280 body or comments.
  - Note: The AC asking for a link on umbrella 2280 is not done (nothing there mentions this issue or its PR). Immaterial bookkeeping: the content fix is complete.
- [kube#4052](https://github.com/kube-dojo/kube-dojo.github.io/issues/4052) Source capture decodes gzip bodies and names refusals (sandisk.com, intel.com). PRs: kube#4060 (merged).
  - AC-01: scripts/fetch_citation.py:336-380; tests/test_fetch_citation.py:82,97,100. Recorded evidence: sandisk.com captured, intel.com named http_403.
  - AC-02: PR 4060: recorded APPROVED on final head 1f684ebf; every CI check that ran succeeded; merged as f94100c2c.
- [kube#4054](https://github.com/kube-dojo/kube-dojo.github.io/issues/4054) Kind lab Cleanup in CKA 2.1 and CKAD 4.6 deletes a supplied cluster name without checking it; check 19 selects such pages by content. PRs: kube#4062 (merged).
  - AC-01: CKA module-2.1-pods.md:1209,1219 and CKAD module-4.6-crds.md:1175,1185 use the derived name.
  - AC-02: My run of scripts/check_site_health.py on main reports no kind delete that trusts a supplied cluster name.
  - AC-03: Recorded evidence: kind runs 47053307821 and 47055860502 passed both labs.
  - AC-04: PR 4062: recorded APPROVED on final head bfae8419; every CI check that ran succeeded; merged as c4308c70d.
- [kube#4055](https://github.com/kube-dojo/kube-dojo.github.io/issues/4055) Check 19 flags value assertions as refusal guards (false errors on CKA 2.1, CKAD 4.6, CKA 5.5). PRs: kube#4061 (merged).
  - AC-01: tests/test_check_site_health.py:307 pins these forms as accepted.
  - AC-02: tests/test_check_site_health.py:307 pins the flagged forms in the same test.
  - AC-03: My run on main: both pages are selected (37 in total), 0 errors from check 19.
  - AC-04: PR 4061: recorded APPROVED on final head 68e0a011; every CI check that ran succeeded; merged as a0c71037c.
- [kube#4056](https://github.com/kube-dojo/kube-dojo.github.io/issues/4056) Local traffic policy wording omits the terminating-endpoint fallback and misstates the failure as an immediate refusal. PRs: kube#4063 (merged).
  - AC-01: CKAD 5.1:97, KCNA 1.7:414, CKA 3.1:1445, MetalLB 5.4:770 and load balancing 1.5:817; a census re-run on main found no uncorrected member.
  - AC-02: part3-cumulative-quiz.md:91 and module-1.5-load-balancing.md:817,821.
  - AC-03: docs/content-upgrade/reviews/2026-12-03-local-traffic-policy-wording-editorial.md lists six digests.
  - AC-04: PR 4063: recorded APPROVED on final head 79774860; every CI check that ran succeeded; merged as 38003e93b.
  - Note: The PR review carried one finding outside the six pages: similar unconditional drop wording in CKA 3.8, Transit Hubs and GKE Fleet.
- [kube#4057](https://github.com/kube-dojo/kube-dojo.github.io/issues/4057) ServiceAccount token pages omit that clusters upgraded from before 1.24 can keep legacy token Secrets. PRs: kube#4068 (merged).
  - AC-01: CKAD part4-cumulative-quiz.md:152 and module-4.5-serviceaccounts.md:419; the live quiz page shows it.
  - AC-02: docs/content-upgrade/reviews/2026-12-03-serviceaccount-legacy-token-wording-editorial.md.
  - AC-03: PR 4068: recorded APPROVED on final head d679a88f; every CI check that ran succeeded; merged as cf3d85094.
  - AC-04: Recorded evidence: the editorial receipt and the PR 4068 review.
  - AC-05: Same evidence as AC-03; cf3d85094 is on main.
  - AC-06 **NOT MET** Link results and outstanding dispositions on 2280: No mention of issue 4057 or PR 4068 in the 2280 body or comments.
  - Note: The AC asking for a link on umbrella 2280 is not done (nothing there mentions this issue or its PR). Immaterial bookkeeping: the content fix is complete.
- [kube#4066](https://github.com/kube-dojo/kube-dojo.github.io/issues/4066) Preserve Deployment revision 1 across CKA 2.2 Tasks 6 and 7. PRs: kube#4150 (merged).
  - AC-01: CKA module-2.2-deployments.md:886-975 adds env before the image and looks up the original template revision; page digest 8cec52da equals the ledger.
  - AC-02: PR 4150: recorded APPROVED on final head 02a5a200; every CI check that ran succeeded; merged as 86498185e.
  - AC-03: Recorded evidence: the ledger row has lab_execution pass for this digest, hosted run 47508721886.
  - AC-04: Same evidence as AC-02; 86498185e is on main.
  - AC-05 **NOT MET** Link results and outstanding dispositions on 2280: No mention of issue 4066 or PR 4150 in the 2280 body or comments.
  - Note: The AC asking for a link on umbrella 2280 is not done (nothing there mentions this issue or its PR). Immaterial bookkeeping: the content fix is complete. The fixing PR 4150 is not linked on the issue either.
- [kube#4075](https://github.com/kube-dojo/kube-dojo.github.io/issues/4075) What's New: announce Daily Dojo. PRs: kube#4077 (merged).
  - AC-01: changelog.md:15, live. It was first at delivery (recorded, run 47135386690); a newer entry now sits above it.
  - AC-02: PR 4077: recorded APPROVED on final head 3bb4d0ec; every CI check that ran succeeded; merged as 743eabb9c.
- [kube#4078](https://github.com/kube-dojo/kube-dojo.github.io/issues/4078) Daily Dojo: a wrong answer marks the unit done and the date shows tomorrow. PRs: kube#4081 (merged).
  - AC-01: src/scripts/daily-state.ts:67,104,366; tests/daily-state.test.ts:175,1336. Recorded evidence: live check in two time zones, run 47138115691.
  - AC-02: PR 4081: recorded APPROVED on final head d989a434; every CI check that ran succeeded; merged as b5210385c.
- [kube#4079](https://github.com/kube-dojo/kube-dojo.github.io/issues/4079) Acceptance chain: reliable source verification so renewed pages turn green. PRs: kube#4082 (merged).
  - AC-01: scripts/quality/build_source_receipt.py:74 (batch schema); source-receipt-procedure.md:331-370 (parent binding and retry).
  - AC-02: verify_module.py:1263,1850. I ran the function: the page at fd1fd4352 is flagged at line 440, the current page gives no finding.
  - AC-03: PR 4082: recorded APPROVED on final head d808e5ed; every CI check that ran succeeded; merged as f611dc2b1.
- [kube#4085](https://github.com/kube-dojo/kube-dojo.github.io/issues/4085) Zero to Terminal 0.1 lab evidence cites the wrong page line for iostat (PR 4083 F1). PRs: kube#4097 (merged).
  - AC-01: The 0.1 c5 lab record :37 cites page line 103, and line 103 named iostat at 6c192780d.
  - AC-02: PR 4097: recorded APPROVED on final head b1bba99d; every CI check that ran succeeded; merged as 6c192780d.
  - Note: The page was rewritten later (762f28508), so line 103 no longer names iostat today. The record is historical and bound to its own page digest.
- [kube#4089](https://github.com/kube-dojo/kube-dojo.github.io/issues/4089) Daily Dojo landing page: modern, intuitive redesign that scales to every module. PRs: kube#4093 (merged).
  - AC-01: Recorded evidence: the approval is recorded on the issue and PR 4093.
  - AC-02: src/scripts/daily-hub.ts:494-525 (continue card), plus search and browse disclosure; /daily/ answers 200 live.
  - AC-03: tests/daily-e2e.mjs:554-563 runs axe at 360 and 1280 px, light and dark. Recorded evidence: 94.17 KB at 831 packs.
  - AC-04: PR 4093: recorded APPROVED on final head f561e0de; every CI check that ran succeeded; merged as c84a8b37b. Pages run 47226402654.
  - Note: The 831-pack size check is no longer in the end-to-end test after the later rework 76254db61, so nothing guards that budget now.
- [kube#4090](https://github.com/kube-dojo/kube-dojo.github.io/issues/4090) CI speed: profile the Astro build and remove its dominant cost (PR build under 360 s). PRs: kube#4091 (merged).
  - AC-01: astro.config.mjs:91-94. Recorded evidence: matched p50 294 s against 398 s before, 3,996 HTML files byte-identical (run 47226308029).
  - AC-02: PR 4091: recorded APPROVED on final head 1450e6be; every CI check that ran succeeded; merged as 4a8967e68.
  - Note: Met at delivery. Today the 12 latest successful build jobs take 441-673 s (median about 485 s) because later CI steps were added; the build step alone takes 205-363 s.
- [kube#4103](https://github.com/kube-dojo/kube-dojo.github.io/issues/4103) [Lesson split] Establish the pilot rubric, review budget and compatibility contract. PRs: kube#4118 (merged).
  - AC-01: 434f284fd; docs/quality-rubric.md:367, docs/review-contract.md:115-221 (ceiling 3 per pilot stream); tests/test_content_inventory.py:288, :399 and :479 cover the three failures.
  - AC-02: Recorded evidence: PR 4118 APPROVED by a cross-family reviewer on head 209ed5fb, fleet/cross-family-review and all CI checks green; merged 434f284fd, on main.
  - AC-03: Recorded evidence: #2274 comment of 2026-12-04T05:21:05Z records PR 4118, the exact policy patch and the ceilings.
  - Note: Checkboxes unticked, but all artifacts are on main. The pilots themselves are separate issues (#4104, #4105, #4106).
- [kube#4115](https://github.com/kube-dojo/kube-dojo.github.io/issues/4115) Security: fix the HIGH DOMPurify finding that fails Security checks on main. PRs: kube#4116 (merged).
  - AC-01: package-lock.json:5355 resolves dompurify 3.5.0; Security checks run 47258753825 on main push b27f895be concluded success.
  - AC-02: Recorded evidence: PR 4116 APPROVED by a Google-family reviewer on head 6df90cd3, fleet/cross-family-review and all CI checks green; merged b27f895be, on main.
- [kube#4142](https://github.com/kube-dojo/kube-dojo.github.io/issues/4142) Timelines unreadable: Mermaid timeline text shrinks to 4-6 px; remove the empty milestone chart. PRs: kube#4159 (merged), kube#4351 (merged), kube#4360 (merged).
  - AC-01: tests/timeline-render-e2e.mjs checks 14 px, 4.5:1, 1366/390 px, both themes in build-check.yml:85. All 72 chapters use timeline blocks; no gantt in the English page.
  - AC-02: Recorded evidence: PR 4159 APPROVED by a Google-family reviewer on head 4f5f1232, fleet/cross-family-review and all CI checks green; merged 50b354a70, on main.
  - Note: The Mermaid list rendering was later replaced in the 72 chapters by a timeline component (5d3f7c3ae, cba91429a) with the same checks. The Ukrainian module 1.1 still has its Gantt chart; it was outside the denominator and recorded as a residual.
- [kube#4143](https://github.com/kube-dojo/kube-dojo.github.io/issues/4143) Take Daily Dojo off the live site until it is rebuilt (notice page, links removed, data kept). PRs: kube#4144 (merged), kube#4308 (merged).
  - AC-01: Recorded evidence: live check on 2026-12-04T13:19Z after 895802f2f. Superseded as planned: 76254db61 (PR 4308) published the rebuilt Daily Dojo, so links are back on main.
  - AC-02: Recorded evidence: PR 4144 APPROVED by a cross-family reviewer on head 82229777, fleet/cross-family-review and all CI checks green; merged 895802f2f, on main.
  - Note: The takedown was temporary by design ("until it is rebuilt"). The rebuild shipped on 2026-12-07, so main no longer shows the notice.
- [kube#4145](https://github.com/kube-dojo/kube-dojo.github.io/issues/4145) Split registry: a duplicated parent must deny every member in either entry order (R5-F1 from #4133). PRs: kube#4149 (merged).
  - AC-01: 4d98e9d40; scripts/quality/content_inventory.py:528-586 (duplicate members denied, not reserved); src/scripts/progress-catalog.ts:42-44 rejects unknown keys; tests in both suites.
  - AC-02: Recorded evidence: PR 4149 APPROVED by a cross-family reviewer on head 7e634432, fleet/cross-family-review and all CI checks green; merged 4d98e9d40, on main.
- [kube#4154](https://github.com/kube-dojo/kube-dojo.github.io/issues/4154) Citation allowlist: add the DEC VT100 manual (vt100.net) and upstream ncurses manuals (invisible-island.net) for ZTT source checks. PRs: kube#4156 (merged).
  - AC-01: docs/citation-trusted-domains.yaml:65-66; docs/content-upgrade/reviews/2026-12-05-ztt-manual-domains.md. Recorded evidence in PR 4156: both captures HTTP 200, six lookalikes rejected.
  - AC-02: Recorded evidence: PR 4156 APPROVED by a Anthropic-family reviewer on head b802854b, fleet/cross-family-review and all CI checks green; merged bdc049804, on main.
- [kube#4155](https://github.com/kube-dojo/kube-dojo.github.io/issues/4155) KubeDojo labs: one reviewed per-block lab-proof harness that fails on masked block failures. PRs: kube#4157 (merged).
  - AC-01: scripts/labs/lab_proof.py:1-36 and its proof schema (page_sha256, blocks, statements); tests/test_lab_proof.py:34, :50, :72, :139.
  - AC-02: Checked with gh run view: 47441623592 failure, 47441808471 failure, 47441921132 success; main push 47445917751 success.
  - AC-03: docs/labs/README.md:50 "Do not add a temporary workflow file to prove a lab"; source-receipt-procedure.md:829.
  - AC-04: Recorded evidence: PR 4157 APPROVED by a xAI-family reviewer on head 5f379222, fleet/cross-family-review and all CI checks green; merged f362ff0dd, on main.
  - Note: The harness is still in use: 48 proofs under scripts/labs/proofs, and the last 15 main runs of the lab workflow succeeded.
- [kube#4160](https://github.com/kube-dojo/kube-dojo.github.io/issues/4160) Land Dependabot PR #4158 (minimatch 11.0.10) and close Dependabot alert 109. PRs: kube#4158 (merged).
  - AC-01: Recorded evidence: PR 4158 body identifies the lockfile-integrity check, verifies the bump against the npm registry and adds the override floor; package.json:48 has minimatch ^11.0.10.
  - AC-02: PR 4158 APPROVED on 4356cc7d, checks green, merged 01e81cc3a; package-lock.json:8264 is 11.0.10; Dependabot alert 109 state is fixed (2026-12-05T00:38:27Z).
- [kube#4161](https://github.com/kube-dojo/kube-dojo.github.io/issues/4161) Reuse verified predecessor batches in resumed KubeDojo source rounds (lineage verifier consumer). PRs: kube#4748 (merged).
  - AC-01: c1439dd3a; scripts/quality/build_source_receipt.py:1457-1494 calls the verifier with result-sha256, :1529-1534 checks the original parent, :1581 stores the proof; test at tests/test_build_source_receipt.py:1268.
  - AC-02: lineage_refused paths at build_source_receipt.py:1461-1493; tests/test_build_source_receipt.py:1331. Recorded evidence: PR 4748 lists refusals by the installed verifier.
  - AC-03: Recorded evidence: PR 4748 APPROVED by a Google-family reviewer on head 011daab4, fleet/cross-family-review and all CI checks green; merged c1439dd3a, on main.
  - Note: A 2026-12-14 comment proposed closing only after one real resumed round. No committed record on main shows a dispatch_lineage entry yet, so only fixture and verifier proof exist. It was a proposal, not an AC.
- [kube#4166](https://github.com/kube-dojo/kube-dojo.github.io/issues/4166) Selector kubectl describe hides Events since 1.36: fix pages that rely on them. PRs: kube#4743 (merged).
  - AC-01: ef49fa87d; census rerun on main: every remaining match without --show-events is a single-replica pod, an EndpointSlice or non-Event read, or the rule itself. PR 4743 has the per-line table.
  - AC-02: Recorded evidence: PR 4743 APPROVED by a OpenAI-family reviewer on head 0e3cc27f, fleet/cross-family-review and all CI checks green; merged ef49fa87d, on main.
  - Note: Selectors that match exactly one pod (for example CKAD 1.1 lines 577 and 766) were left unchanged on purpose, because kubectl still prints Events for one object.
- [kube#4167](https://github.com/kube-dojo/kube-dojo.github.io/issues/4167) Triage code-scanning alert 54 (test-only CDP socket) in a security runbook. PRs: kube#4168 (merged).
  - AC-01: 2334b9caf; docs/runbooks/secret-scanning.md has the fix-first policy and row 54 with its evidence lines. Alert 54 state is dismissed, reason used in tests.
  - AC-02: Recorded evidence: PR 4168 APPROVED by a cross-family reviewer on head 46c18fe7, fleet/cross-family-review and all CI checks green; merged 2334b9caf, on main.
  - Note: Unrelated: code-scanning alert 61 (tests/homepage-counts.test.ts:142, opened 2026-12-20) is open today and has no triage row.
- [kube#4169](https://github.com/kube-dojo/kube-dojo.github.io/issues/4169) Seed builder: redact example credentials in captured upstream text, refuse what it cannot clean. PRs: kube#4173 (merged).
  - AC-01: ef8e716c0; build_source_receipt.py:274-315 (marker, detector, offset, length, +redact-v1) and :1729-1747 (re-derivation).
  - AC-02: scan_seed at build_source_receipt.py:334-351; tests/test_build_source_receipt.py:889, :911, and :934 for old labels.
  - AC-03: tests/test_build_source_receipt.py:839, :865 (forged redaction with edited text), :889, :911, :934.
  - AC-04: PR 4173 body, section "Census (AC-04): redacted, refused or out of scope", lists 8 cases with evidence.
  - AC-05: Recorded evidence: PR 4173 APPROVED by a Google-family reviewer on head 16b2cdb4, fleet/cross-family-review and all CI checks green; merged ef8e716c0, on main.
- [kube#4177](https://github.com/kube-dojo/kube-dojo.github.io/issues/4177) Source packets: refuse a claim whose candidate sources lack the literals it states. PRs: kube#4184 (merged).
  - AC-01: 4a69509e5; build_source_receipt.py:864-881 and :1064-1110; source-receipt-procedure.md:237-310; test :1705. Replay refused 5 of the 8 named claims; see notes.
  - AC-02: Recorded evidence: PR 4184 APPROVED by a Google-family reviewer on head 3a0c02ea, fleet/cross-family-review and all CI checks green; merged 4a69509e5, on main.
  - Note: Immaterial gap: C055, C163 and C221 are not refused by this check because they state no code literal. The closing comment records this as a drafting error against the denominator; C221 moved to #4203, which refuses it.
- [kube#4183](https://github.com/kube-dojo/kube-dojo.github.io/issues/4183) Source rounds: state the redaction-marker quote rule and the own-branch verifier pin. PRs: kube#4748 (merged).
  - AC-01: build_source_receipt.py:77 REDACTION_QUOTE_RULE, used at :1425 and :1448; source-receipt-procedure.md:339-343 (section 2) and :686-688 (section 3).
  - AC-02: Recorded evidence: PR 4748 APPROVED by a Google-family reviewer on head 011daab4, fleet/cross-family-review and all CI checks green; merged c1439dd3a, on main.
- [kube#4203](https://github.com/kube-dojo/kube-dojo.github.io/issues/4203) Source packets: refuse a claim whose cited link is not among its candidate sources. PRs: kube#4205 (merged).
  - AC-01: 334c99bdb; build_source_receipt.py:1010-1110 (kind link); source-receipt-procedure.md:237-310; test :1732. Recorded evidence: PR 4205 replay refused C221, C227, FC3-180, FC3-185, FC3-186.
  - AC-02: Recorded evidence: PR 4205 APPROVED by a Anthropic-family reviewer on head b8b1734e, fleet/cross-family-review and all CI checks green; merged 334c99bdb, on main.
  - Note: The test name says a gap "reaches the verifier", but its body asserts the refusal, so the behaviour is right and only the name misleads.
- [kube#4266](https://github.com/kube-dojo/kube-dojo.github.io/issues/4266) Point the ZTT 0.10 hybrid Daily Dojo unit at the lesson section that explains hybrid deployment. PRs: kube#4277 (merged).
  - D1: 65d21ffd7 fixed it. Commit 76254db61 later rewrote the pack; its hybrid unit links to "The Cloud Is Rented Infrastructure, Not Weather", which explains hybrid cloud (module-0.10 line 45).
  - D2: Recorded evidence: PR 4277 APPROVED by a cross-family reviewer on head 86cf4c10, fleet/cross-family-review and all CI checks green; merged 65d21ffd7, on main.
  - Note: The Acceptance section has no numbered boxes, so ids D1 and D2 are derived from it.
- [kube#4310](https://github.com/kube-dojo/kube-dojo.github.io/issues/4310) feat(quality): author_guidance claim class in the source receipt, with premise evidence and editorial binding. PRs: kube#4319 (merged).
  - AC-01: 292759219; build_source_receipt.py:745, :780-831, :1411-1425. Recorded evidence: PR 4319 compared packets byte for byte.
  - AC-02: source_acceptance.py:329-418 with a named reason per missing element; tests/test_build_source_receipt.py:1079, :1103, :1134.
  - AC-03: build_source_receipt.py:1559-1562 and :1717; tests/test_build_source_receipt.py:1113.
  - AC-04: build_source_receipt.py:1281-1333 and :1779-1795; tests/test_build_source_receipt.py:1358.
  - AC-05: source_acceptance.py:581-613; tests/test_acceptance_guard.py:1420.
  - AC-06: Recorded evidence: PR 4319 replayed 43/43 receipts (24 active, 19 superseded) with command and output.
  - AC-07: docs/content-upgrade/source-receipt-procedure.md:496 "Worked example for lesson advice", :56-62, :656.
  - AC-08: Recorded evidence: PR 4319 APPROVED by a cross-family reviewer on head 95a3be39, fleet/cross-family-review and all CI checks green; merged 292759219, on main.
  - Note: The closing comment carries one P3 follow-up: the advice label is verified at its line but not linked to its claim. The measurement over the next three rounds is outside the ACs.
- [kube#4312](https://github.com/kube-dojo/kube-dojo.github.io/issues/4312) fix(tests): escape every ampersand in the Daily Dojo end-to-end test (CodeQL alert 55). PRs: kube#4314 (merged).
  - AC-01: 0a07499a0; tests/daily-e2e.mjs:80 escapeHtml uses one global regex; the string-pattern replace is gone.
  - AC-02: daily-e2e runs at build-check.yml:79 and CI was green; alert 55 state is fixed (2026-12-07T02:50:18Z).
  - AC-03: Recorded evidence: PR 4314 APPROVED by a cross-family reviewer on head b3dc8a05, fleet/cross-family-review and all CI checks green; merged 0a07499a0, on main.
- [kube#4321](https://github.com/kube-dojo/kube-dojo.github.io/issues/4321) feat(quality): lab_run evidence in the source receipt from a trusted hosted lab record (#2278). PRs: kube#4325 (merged), kube#4692 (merged).
  - AC-01: lab-pilot.yml steps "Run the lab proofs", "Seal the lab observation manifest", "Upload lab observations"; tests/test_lab_proof.py:155; zizmor clean recorded in PR 4325.
  - AC-02: build_source_receipt.py:94, :650-696, :1426; procedure lines 156-223.
  - AC-03: verify_lab_runs at build_source_receipt.py:553-600; tests :228, :254, :271. Recorded evidence: main run 47754596964 accepted, PR artifact refused.
  - AC-04: source_acceptance.py:211 scope check; tests/test_build_source_receipt.py:389.
  - AC-05: tests/test_build_source_receipt.py:420; refusal lab_run_proof_spec_candidate in the procedure table.
  - AC-06: source_acceptance.py:660-681; tests/test_acceptance_guard.py:1486. Recorded evidence: 45/45 receipts replayed in PR 4325.
  - AC-07: source-receipt-procedure.md:156-235, with the CN101 Docker Fundamentals example.
  - AC-08: Recorded evidence: PR 4325 APPROVED by a Google-family reviewer on head d565838a, fleet/cross-family-review and all CI checks green; merged 7c0cc89b3, on main.
  - Note: The reader was later extended for sharded jobs (7aa56662c) and a first-parent check (c1439dd3a); the behaviour holds.
- [kube#4386](https://github.com/kube-dojo/kube-dojo.github.io/issues/4386) Rebind smoke reporter: resume from the newest report by creation order, not update time. PRs: kube#4748 (merged).
  - AC-01: record_deployed_smoke.py:347-350 sorts by created_at then id; tests/test_acceptance_guard.py:1144. Lab check confirmed and fixed at build_source_receipt.py:565-576, test :209.
  - AC-02: Recorded evidence: PR 4748 APPROVED by a Google-family reviewer on head 011daab4, fleet/cross-family-review and all CI checks green; merged c1439dd3a, on main.
- [kube#4424](https://github.com/kube-dojo/kube-dojo.github.io/issues/4424) Daily Dojo DD-2: Stem and pair audit. PRs: kube#4441 (merged).
  - AC-01: bad6f043f; docs/daily-dojo/pack-spec.md:71; stem-and-pair-audit.md (165 stems, 4 rewritten, 20 units, estimate 163); lint at tests/daily-state.test.ts:916.
  - AC-02: Recorded evidence: PR 4441 APPROVED by a Google-family reviewer on head 87c84e63, fleet/cross-family-review and all CI checks green; merged bad6f043f, on main.
  - Note: The rewritten item nodes-for-the-test-q2 was rewritten again when its pack was rebuilt (148286bfc). The Q7a lint still covers every registered pack.
- [kube#4425](https://github.com/kube-dojo/kube-dojo.github.io/issues/4425) Daily Dojo DD-3: Closed-book review on pack pages. PRs: kube#4459 (merged), kube#4449 (closed).
  - AC-01: ad3d18f00; DailyDojo.astro:480-482 and :1208 gate; daily-state.ts:60 deadline 6000 ms, :422, :440 stats; daily-session.ts:283 shuffle; daily-e2e.mjs Part 3; deadline measurements in PR 4459.
  - AC-02: Recorded evidence: PR 4459 APPROVED by a Google-family reviewer on head d3078514, fleet/cross-family-review and all CI checks green; merged ad3d18f00, on main.
  - Note: R14 (streak) is unchanged and waits for a product decision on #4428, which is open; the closing comment records that. The DD-0 gate (#4076) closed later, on 2026-12-17, with its remaining proof steps dropped.
- [kube#4426](https://github.com/kube-dojo/kube-dojo.github.io/issues/4426) Daily Dojo DD-4: Variant groups and code blocks. PRs: kube#4480 (merged), kube#4487 (merged), kube#4532 (merged).
  - AC-01: 789d37815; packs.ts:25 allowlist, :61-98 validation; types.ts:40, :132; daily-session.ts:154 rotation; 14 packs use variantOf; rotation and axe cases recorded in PR 4480.
  - AC-02: Recorded evidence: PR 4480 APPROVED by a Anthropic-family reviewer on head 1d1ca616, fleet/cross-family-review and all CI checks green; merged 789d37815, on main.
- [kube#4682](https://github.com/kube-dojo/kube-dojo.github.io/issues/4682) Lab proofs: split the proof run so wall time stops growing with each lesson. PRs: kube#4692 (merged), kube#4683 (merged).
  - AC-01: 7aa56662c; lab-pilot.yml matrix shard [1,2,3,4]; reader table in PR 4692; build_source_receipt.py accepts "shard i of N" job names.
  - AC-02: Recorded evidence: PR 4692 comment for run 48711481188: 46 of 46 proofs in exactly one artifact; tests/test_build_source_receipt.py:290-364.
  - AC-03: Recorded: 33.4 min (run 48698166037) to 14.5 min (run 48711481188); I confirmed the second run and its four shard times. Later main runs take 13-16 min.
- [kube#4689](https://github.com/kube-dojo/kube-dojo.github.io/issues/4689) css-what security advisories (Dependabot 110-112): resolve a patched release. PRs: kube#4690 (merged).
  - AC-01: package-lock.json:4610 has css-what 8.1.0 and package.json:37 has ^8.1.0; CI green on PR 4690.
  - AC-02: PR 4690 APPROVED on 3d3e2029, merged ad5ef02ba; Dependabot alerts 110, 111 and 112 read fixed (2026-12-11T03:40Z).
- [kube#4720](https://github.com/kube-dojo/kube-dojo.github.io/issues/4720) fix(cka-1.3): Cleanup section states what the Helm lab actually creates and removes. PRs: kube#4721 (merged).
  - AC-01: c66bd6fc1; module-1.3-helm.md:1265 and :1267 describe removal, the top-level check and the HELMLAB_CREATED guard, and no longer claim original creation.
  - AC-02: c66bd6fc1 changed only page_sha256 in the proof; hosted run 48907365732 success. Today the proof digest still equals the page SHA-256.
  - AC-03: Recorded evidence: PR 4721 APPROVED by a Google-family reviewer on head d13cf32b, fleet/cross-family-review and all CI checks green; merged c66bd6fc1, on main.
- [kube#4726](https://github.com/kube-dojo/kube-dojo.github.io/issues/4726) License split: MIT for code, CC BY-SA 4.0 for course content. PRs: kube#4727 (merged), kube#4514 (closed).
  - AC-01: git diff a1290c5a 61a430e7e over the four files is empty; LICENSE is MIT, LICENSE-CONTENT.md is CC BY-SA 4.0; src/i18n/homepage.ts:342 and :480.
  - AC-02: Recorded evidence: PR 4727 APPROVED by a Google-family reviewer on head fd77d02f, fleet/cross-family-review and all CI checks green; merged 61a430e7e, on main. PR 4514 closed.
- [kube#4734](https://github.com/kube-dojo/kube-dojo.github.io/issues/4734) local API: lesson statuses other than green are not shown. PRs: kube#4745 (merged), kube#4744 (closed).
  - AC-01: static/content-coverage.js:2-48 state tables; test_every_source_state_has_plain_name_and_unique_colour in tests/test_local_api_quality.py. Browser check recorded; see notes on screenshots.
  - AC-03: 98e16532a removed the board; scripts/local_api.py:4239-4262 reads canonical coverage for the module page.
  - AC-04: tests/test_local_api_quality.py: the unique-colour test and test_retired_quality_and_enqueue_routes_return_404.
  - AC-02: Recorded evidence: PR 4745 APPROVED by a OpenAI-family reviewer on head 5fa91293, fleet/cross-family-review and all CI checks green; merged 98e16532a, on main.
  - Note: Immaterial gap: no screenshots are attached to the issue or to PR 4744 or 4745. The closing comment records a phone and desktop browser check instead.
- [kube#4741](https://github.com/kube-dojo/kube-dojo.github.io/issues/4741) Update the shared security workflow to the current reviewed version. PRs: kube#4742 (merged).
  - AC-01: .github/workflows/security.yml:22 is the only pin, dbbe6af81; git merge-base confirms it is on machinery main.
  - AC-02: PR 4742 head 02c6ef27: 20 checks success, 2 skipped. The workflow turns on actionlint, shellcheck, zizmor, secret scan and Trivy.
- [kube#4764](https://github.com/kube-dojo/kube-dojo.github.io/issues/4764) Make the Kubernetes Release Radar easy to find. PRs: kube#4769 (merged).
  - AC-01: 138146e73; src/components/Header.astro:54 and Sidebar.astro:177.
  - AC-02: src/layouts/Homepage.astro:200 (English); src/components/PageTitle.astro:70 adds the link to every certification index; 17 indexes checked in PR 4769.
  - AC-03: src/content/docs/k8s/releases/index.md:10 and :12 use placeholders filled from docs/pins/kubernetes.yaml.
  - AC-04: tests/release-radar-e2e.mjs is on main; both screenshots are in the PR 4769 body.
  - Note: Immaterial gaps, both in the closing comment: the built-site test is not run by any workflow, and Ukrainian hub body links are left to #2291.
- [kube#4788](https://github.com/kube-dojo/kube-dojo.github.io/issues/4788) [1.38] OIDC issuer RSA key limit in Kubernetes 1.38. PRs: kube#4810 (merged).
  - AC-01: 395838d8b; the caution block "Kubernetes 1.38 difference" in module-2.5-restricting-api-access.md uses the exam-version placeholder and keeps the literal marker.
  - AC-02: The block links CHANGELOG-1.38 L233 and pull 143657, as impact map row M23 asks.
  - AC-03: Recorded evidence: #2291 comment 7928574441 lists the uk page(s) under this card. #2291 is open and the uk text is not updated yet.
  - AC-04: PR 4810 APPROVED on c9faaf01, checks green; Pages deploy of 395838d8b succeeded; the live page shows the 1.38 text.
- [kube#4789](https://github.com/kube-dojo/kube-dojo.github.io/issues/4789) [1.38] Extending Kubernetes lessons taught as 1.38. PRs: kube#4808 (merged).
  - AC-01: 8c448b8fa changes all three pages: v3-only kubectl reads, v2-to-v3 conversion, metrics.k8s.io/v1, streaming informer sync. They are not exam pages.
  - AC-02: Links to CHANGELOG-1.38 L367, L465, L742, L760 and blog anchors. The 1.35 Beta default cites the feature-gates reference instead.
  - AC-03: Recorded evidence: #2291 comment 7928574441 lists the uk page(s) under this card. #2291 is open and the uk text is not updated yet.
  - AC-04: PR 4808 APPROVED on ba83305f, checks green; Pages deploy of 8c448b8fa succeeded; the three live pages show the 1.38 text.
- [kube#4790](https://github.com/kube-dojo/kube-dojo.github.io/issues/4790) [1.38] DRA Stable features in Kubernetes 1.38 (On-Premises 9.1). PRs: kube#4807 (merged).
  - AC-01: 42c230499 adds a dated v1.38 DRA snapshot table with four rows to module-9.1-gpu-nodes-accelerated.md. Not an exam page.
  - AC-02: Each row links CHANGELOG-1.38 (L365, L472, L459, L333) and a release blog anchor.
  - AC-03: Impact map row M26 has uk = no, and no Ukrainian page exists at that path on main, so nothing is needed.
  - AC-04: PR 4807 APPROVED on f3e95df1, checks green, merged 42c230499; its own Pages run was cancelled but the next deploy, 70ddfbaa9, includes it; the live page shows the 1.38 text.
- [kube#4791](https://github.com/kube-dojo/kube-dojo.github.io/issues/4791) [1.38] DRA Stable features in Kubernetes 1.38 (Platform Disciplines AI infrastructure 1.2). PRs: kube#4806 (merged).
  - AC-01: 5a9f7c77b updates the three places named in row M27 of module-1.2-gpu-scheduling.md. Not an exam page.
  - AC-02: Links to CHANGELOG-1.38 L365, L472, L459, L333 and the blog anchor dra-features-graduating-to-stable.
  - AC-03: Impact map row M27 has uk = no, and no Ukrainian page exists at that path on main, so nothing is needed.
  - AC-04: PR 4806 APPROVED on cd5fe54d, checks green, merged 5a9f7c77b; Pages deploy succeeded; the live page shows the 1.38 text.
- [kube#4792](https://github.com/kube-dojo/kube-dojo.github.io/issues/4792) [1.38] DRA Stable features in Kubernetes 1.38 (Platform Toolkits ML platforms 9.7). PRs: kube#4809 (merged).
  - AC-01: 70ddfbaa9 rewrites the DRA status row of module-9.7-gpu-scheduling.md for v1.38. Not an exam page.
  - AC-02: The row links CHANGELOG-1.38 L365, L472, L459 and L333.
  - AC-03: Impact map row M28 has uk = no, and no Ukrainian page exists at that path on main, so nothing is needed.
  - AC-04: PR 4809 APPROVED on d505a3fa, checks green, merged 70ddfbaa9; Pages deploy succeeded; the live page shows the 1.38 text.
- [kube#4793](https://github.com/kube-dojo/kube-dojo.github.io/issues/4793) [1.38] Pod-level resources Stable in Kubernetes 1.38 (Cloud FinOps 10.10). PRs: kube#4811 (merged).
  - AC-01: 470ae8e23; src/content/docs/cloud/enterprise-hybrid/module-10.10-enterprise-finops.md:564 says Pod-level resources and in-place Pod-level resize are Stable in 1.38. Not an exam page.
  - AC-02: Line 564 links changelog L474, L476 and the blog anchor; I read both sources and they support the text. Line 562 history cites the 1.35 GA blog instead.
  - AC-03: Recorded evidence: #2291 comment 7928574441 lists the uk 10.10 page as card C11. The uk page itself is not updated yet; #2291 is open.
  - AC-04: Recorded evidence: PR 4811 APPROVED on head 82fadbcf, checks green; merge 470ae8e23 on main; Pages deploy run 50921113904 succeeded.
  - Note: Gaps, immaterial: the 1.35 history claim cites a 1.35 source. The uk page has no resize section at all, and the #2291 body does not mention 1.38 (only a comment does), so the handoff is easy to miss. Live page not fetched in this audit.
- [kube#4794](https://github.com/kube-dojo/kube-dojo.github.io/issues/4794) [1.38] Strict IP and CIDR validation in Kubernetes 1.38 (Platform Foundations 1.9). PRs: kube#4812 (merged).
  - AC-01: 9638cf889; src/content/docs/platform/foundations/advanced-networking/module-1.9-ipv6-only-k8s.md:361-365 adds the API-field validation rule. Not an exam page.
  - AC-02: Line 363 links changelog L451 and the blog IP/CIDR anchor; I read both sources and they support the text. Line 365 has no link of its own; its claims come from the same blog section.
  - AC-03: Not applicable: docs/content-upgrade/k8s-1.38-impact-map.md:78 (M30) has uk = no, and find under src/content/docs/uk shows no module-1.9-ipv6 page.
  - AC-04: Recorded evidence: PR 4812 APPROVED on head be7e4df8, checks green; merge 9638cf889 on main; Pages deploy run 50913499484 succeeded.
  - Note: Gap, immaterial: the upgrade-behaviour paragraph (line 365) carries no inline citation. Live page not fetched in this audit.

### learn-ukrainian.github.io (121)

- [lu#8724](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8724) [11151][practice-content] Cloze decks include source fragments, UI debris and advanced prose as learner prompts. PRs: lu#9148 (merged), lu#11870 (merged).
  - AC-01: scripts/audit/practice_linguistic.py:857 inventory_prompt_defect, used at :954; per-level report generate_practice_deck.py:8405; issue examples pinned in tests/test_practice_linguistic.py:516-526.
  - AC-02: scripts/audit/generate_practice_deck.py:1622 and :2403 level gate, :2536 check_inventory_prompt_level (10d8a86ccb).
  - AC-03 **NOT MET** Regenerated deck, language sample and live check (moved to #10672): Moved to open #10672, as the closing comment records. Published deck d26500bb still holds the bad rows, but e0caf86d0e (#14051) withdraws all its cloze exercises on the site.
  - Note: Closed on the generator gates; the only open part is tracked in open #10672. Learners see no dictionary cloze cards today because all 3,641 are withdrawn.
- [lu#8964](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8964) [atlas] Re-source curated heteronyms without СУМ-11 (learner-facing; 1,442 СУМ-11 references). PRs: lu#14044 (merged), lu#14021 (merged), lu#9150 (merged), lu#11596 (merged), lu#14029 (closed), lu#14019 (closed).
  - AC-01: curated_heteronyms.json has 224 groups (448 sides: 444 ULIF, 4 SUM-20 meanings), curated_heteronyms_held.json 196 with reasons; no overlap, total 420 (counted on main).
  - AC-02: 25c9a23dcb replaces 13 batch files with source_heteronyms.py plus JSON; no SUM-11 match in the generator, data or curated-heteronyms.ts (git grep empty).
  - AC-03: tests/test_sum11_source_guard.py:527 pins whole-file exemptions to two display modules only; no heteronym file is exempt.
  - AC-04: Recorded evidence: CI Gate SUCCESS on PR #14044 head 4225439c96 (2026-12-17); tests/test_enrich_heteronyms.py updated in the same commit.
  - AC-05: Recorded on PR #14044 at 4225439c96: code APPROVED (openai) and two Ukrainian-profile APPROVED reviews, 17 Sources calls each; author anthropic.
  - AC-06: Recorded evidence: closing comment gives merge-group run 50103998630 and the behavior-proof digest; merged 25c9a23dcb; head branch gone.
  - Note: Follow-up named at closure is still open work: getEffectiveHeteronyms (curated-heteronyms.ts:22204) reads embedded entries without checking held words. Recorded as owned by #8329; no displayed case was known.
- [lu#13413](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13413) ci: finish moving product CI to Ubuntu 26.04. PRs: lu#13412 (merged), lu#14045 (merged).
  - AC-01: git grep on main: 43 fixed ubuntu-26.04 labels; only coverage-ref.yml:111 names 24.04; one setup-uv step (python-ci-env/action.yml:74); ci-gate.md:409 and stack_pins.yaml:67 say PostgreSQL 18.
  - AC-02: PR #14045 head 83b47dbfb4: cross-family APPROVED (anthropic, 2026-12-17) and CI Gate SUCCESS on that head; merged 9086c7b3a0; head branch gone from remote.
  - Note: No workflow label regressed after the merge (only an actions version bump, ac41522a56).
- [lu#13446](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13446) Artifacts page: paged default list, no UNKNOWN badge, fits 390 px, locale-neutral date. PRs: lu#14013 (merged).
  - AC-01: scripts/project_api/static/artifacts.html:123 PAGE_SIZE = 100, :268 "newest first"; the shared collector sorts by date descending.
  - AC-02: artifacts.html:329-331 sends limit, offset and q; artifacts_router.py:125-219 filters, then slices the page.
  - AC-03: artifacts.html:65-76 has narrow layouts and :34 min(290px, 100%) cards; recorded evidence: closing comment reports no sideways scroll at 390 px on live data.
  - AC-04: artifacts.html:175 formatDate uses the ISO date or formatUtc ("YYYY-MM-DD HH:MM UTC", product-nav.js:34).
  - AC-05: artifacts.html:164-166 statusPill returns nothing for empty or "unknown"; the status filter drops it too.
  - AC-06: PR #14013 head e5d95316f8: cross-family APPROVED (openai, 2026-12-17) and CI Gate SUCCESS on that head; merged 473a99fc4e; head branch gone from remote.
- [lu#13447](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13447) Product home and curriculum dashboard: plain track names, theme toggle, skip link, zone on times. PRs: lu#14013 (merged).
  - AC-01: curriculum-dashboard.html:190 TRACK_TITLES, rendered as plain-title beside the code in renderTreemap.
  - AC-02: index.html:40 and :47, curriculum-dashboard.html:99 and :105; toggle built in product-nav.js:56-80.
  - AC-03: product-nav.js:31-49 formatUtc and plainAge ("N min old"), used in index.html:102-107 and curriculum-dashboard.html:213-220.
  - AC-04: PR #14013 head e5d95316f8: cross-family APPROVED (openai, 2026-12-17) and CI Gate SUCCESS on that head; merged 473a99fc4e; head branch gone from remote.
- [lu#13470](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13470) Word-card certification command: keep the receipt exit code when the summary print fails after the rename. PRs: lu#13535 (merged).
  - AC-01: scripts/atlas/word_card_certification.py:1540 and the block around it catch OSError and ValueError, print to stderr and return the code; test at tests/test_word_card_certification.py:747.
  - AC-02: PR #13535 head 160ecf82fe: cross-family APPROVED (openai, 2026-12-01) and CI Gate SUCCESS on that head; merged c4ecfd92be; head branch gone from remote.
- [lu#13497](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13497) Dependency upkeep: land or close this week's Dependabot pull requests. PRs: lu#13477 (merged), lu#13478 (merged), lu#13480 (merged), lu#13482 (merged), lu#13484 (merged), lu#13485 (merged), lu#13487 (merged), lu#13505 (merged).
  - AC-01: All seven are MERGED with CI Gate SUCCESS on their final heads (gh pr view); lockfiles on main hold these versions or newer (ts-fsrs 6.0.1, jest-dom 8.0.0, puppeteer 26.0.0).
  - AC-02: Each of the seven PRs has an APPROVED review naming its final head and CI Gate SUCCESS on it (2026-11-30); all head branches are gone.
  - Note: The two boxes were left unticked; the evidence supports both.
- [lu#13501](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13501) practice: scheduler parameters are site constants, never read from storage. PRs: lu#14012 (merged), lu#13482 (merged).
  - AC-01: site/src/lib/lexicon/srs.ts:944-966 loadSettings always returns defaultSettings(); regression test site/tests/unit/lexicon-srs.test.ts:1016.
  - AC-02: PR #14012 head 0910f0e41e: cross-family APPROVED (openai, 2026-12-17) and CI Gate SUCCESS on that head; merged 178ff3966f; head branch gone from remote.
- [lu#13508](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13508) Rules: align the product Ukrainian review rule (section 8) with the evidence policy of machinery #1773. PRs: lu#13510 (merged).
  - AC-01: ukrainian-linguistics.md:60-66 carries the changed text (77c8d5418a); recorded evidence: PR #13510 has the side-by-side table and census, and round 2 approved it.
  - AC-02: PR #13510 head 8a11ab9b6d: cross-family APPROVED (xai, 2026-12-01) and CI Gate SUCCESS on that head; merged 77c8d5418a; head branch gone from remote.
  - Note: Two later commits touch the file (32e7a742b6, fbdf06575c); the section 8 evidence rule from this issue is still there.
- [lu#13530](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13530) Review recorder attests an unquoted exact prompt-hash placeholder. PRs: lu#13532 (merged).
  - AC-01: scripts/review/record.py attest_prompt_sha256 (line 321 span check); tests/review/test_record.py:2233 bare placeholder accepted, :2322 held-out set refused.
  - AC-02: PR #13532 head 68327da055: cross-family APPROVED (openai, 2026-12-01) and CI Gate SUCCESS on that head; merged d285b1b43f; head branch gone from remote.
  - Note: The two boxes were left unticked; the evidence supports both.
- [lu#13531](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13531) An approved one-more-attempt decision lifts the review-failure stop exactly once. PRs: lu#13565 (merged), machinery#1816 (merged).
  - AC-01: scripts/review/fixloop.py:717-770 (grant spent by the next attempt), CLI --budget review_failures at :1399; tests/review/test_fixloop.py:1259 covers lesson and plan.
  - AC-02: PR #13565 head c810218c54: cross-family APPROVED (google, 2026-12-01) and CI Gate SUCCESS on that head; merged 15812ee9ca; head branch gone from remote.
  - Note: The two boxes were left unticked; the evidence supports both.
- [lu#13533](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13533) Review recorder attests the placeholder in CRLF, BOM or comment-prefixed returns. PRs: lu#13534 (merged).
  - AC-01: record.py locates the parsed scalar span (:314-322); tests/review/test_record.py:2347 covers crlf, cr, utf8-bom and column-zero-comment; :2322 keeps the refusals.
  - AC-02: PR #13534 head 50a8e8dfb0: cross-family APPROVED (anthropic, 2026-12-01) and CI Gate SUCCESS on that head; merged cca2a8d196; head branch gone from remote.
- [lu#13537](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13537) A1 word store: a verified route to correct a formula gloss (W-294 Бувай shows "cheers"). PRs: lu#13544 (merged), lu#13527 (closed).
  - AC-01: scripts/curriculum/evidence/formulas.py:58-128 handles vts, balla and textbook rows; tests/curriculum/evidence/test_formulas.py:151; census of 311 words in PR #13544 body.
  - AC-02: PR #13544 head f5fbd09012: cross-family APPROVED (anthropic, 2026-12-01) and CI Gate SUCCESS on that head; merged 40b37bc248; head branch gone from remote.
  - Note: The data fix also landed, through d5d5a50cfc (#13681) after #13527 was closed: W-294 now reads "bye" (vts:472) and W-298 is bound to a textbook row.
- [lu#13541](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13541) Ukrainian-profile reviews run the three required Sources operations, and the recorder enforces it. PRs: lu#13542 (merged).
  - AC-01: plan-review.md.j2:138, lesson-review.md.j2:189, lesson-rereview.md.j2:202; record.py:137-138 and :1050 required_source_missing_&lt;tool&gt;; tests/review/test_record.py:526.
  - AC-02: PR #13542 head 832528aa40: cross-family APPROVED (google, 2026-12-01) and CI Gate SUCCESS on that head; merged 4e476b4a02; head branch gone from remote.
  - Note: The two boxes were left unticked; the evidence supports both.
- [lu#13546](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13546) deps: bump cross-spawn in package-lock.json for the critical advisory blocking every PR. PRs: lu#13548 (merged).
  - AC-01: package-lock.json has one cross-spawn entry, 7.1.2; 1e4f145ed8 changed only its three lines; CI Gate, which requires Fleet security, passed on the PR head.
  - AC-02: PR #13548 head 2eadf03b5e: cross-family APPROVED (xai, 2026-12-01) and CI Gate SUCCESS on that head; merged 1e4f145ed8; head branch gone from remote.
  - Note: The two boxes were left unticked; the evidence supports both.
- [lu#13549](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13549) Sources: register Мій клас letter videos (YouTube) for A1 letter teaching. PRs: lu#13553 (merged), lu#13554 (merged).
  - AC-01: docs/resources/primary-letter-videos.yaml: 33 covered letters, the apostrophe as the only gap, selected source and rejected candidates recorded (7f68d6d620).
  - AC-02: PR #13554 head 2bc76e53c4: cross-family APPROVED (google, 2026-12-01) and CI Gate SUCCESS on that head; merged 7f68d6d620; head branch gone from remote.
  - Note: The title no longer describes the result: the criterion was amended on 2026-12-01 to use the Ukrainian Lessons videos and reject the other channels.
- [lu#13550](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13550) Retrieval: rerun the April embedder benchmark with current models (FTS5 vs dense vs hybrid). PRs: lu#13559 (merged).
  - AC-01: docs/architecture/research/2026-04-embedder-survey.md:191 onward: scores, coverage and ceilings, pinned revisions, keep-FTS5 recommendation; benchmark_results.json key "2026-12-01".
  - AC-02: PR #13559 head b181a6da9c: cross-family APPROVED (google, 2026-12-01) and CI Gate SUCCESS on that head; merged 8165e692f2; head branch gone from remote.
  - Note: Immaterial, disclosed gap: 384 sampled passages per tier were scored, not the 1,000 named in the denominator, because of a runtime limit.
- [lu#13551](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13551) Cleanup: remove dead Qdrant leftovers (retired by ADR-005). PRs: lu#13552 (merged), lu#13556 (merged).
  - AC-01: git grep -i qdrant on main finds only history docs, "no Qdrant" notes and backup exclusions; .gitignore is clean (7c4b92d3bb, remainder in 11561dca8d for #13555).
  - AC-02: PR #13552 head cbe8994d6b: cross-family APPROVED (xai, 2026-12-01) and CI Gate SUCCESS on that head; merged 7c4b92d3bb; head branch gone from remote.
  - Note: The lookup map itself was kept because it has callers; only its Qdrant comment changed.
- [lu#13555](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13555) Cleanup: remove the remaining unused Qdrant dependency, broken fallback path and stale docs. PRs: lu#13556 (merged).
  - AC-01: git grep -i qdrant finds nothing in pyproject.toml, uv.lock or any import on main (11561dca8d).
  - AC-02: No match in rag_batch_verify.py, audit_module.sh, pipeline/core.py, scrape_wikisource.py, trusted_sources.yaml or the listed docs; the rest is history or backup exclusions.
  - AC-03: PR #13556 head 4c6be10ded: cross-family APPROVED (xai, 2026-12-01) and CI Gate SUCCESS on that head; merged 11561dca8d; head branch gone from remote.
  - Note: A dated endpoint map (docs/api-endpoint-consumer-map-2026-05-06.md:10) still lists a Qdrant backup route; it is a historical record, not in this scope.
- [lu#13558](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13558) Release 0.1.90: adopt lu-machinery 0.1.90 in the product. PRs: lu#13557 (merged).
  - AC-01: 9892d0c243 moved both files from 0.1.88 to 0.1.90 with sha256 4d5b817a..., the digest in the issue; later releases replaced it (main pins 0.1.143).
  - AC-02: PR #13557 head 88d28dfc64: cross-family APPROVED (xai, 2026-12-01) and CI Gate SUCCESS on that head; merged 9892d0c243; head branch gone from remote.
- [lu#13566](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13566) review: Sources evidence counts only lookups that ran; unknown filters are invalid input. PRs: lu#13475 (merged).
  - AC-01: server.py:2676 refuses unknown filters as invalid_input; receipts/outcomes.py rewritten (137bf3e2e4); tests/review/test_invalid_input_receipts.py:76-347; tables regenerated in PR #13475.
  - AC-02: PR #13475 head 5b9405e18a: cross-family APPROVED (openai, 2026-12-01) and CI Gate SUCCESS on that head; merged 137bf3e2e4; head branch gone from remote.
- [lu#13569](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13569) word cards W2: generate the A1 selection by code from the fresh-build word store (311 records). PRs: lu#13572 (merged).
  - AC-01: registry/atlas/a1/selection.json: 311 words, 279 selected, 32 held with reasons; store hash equals _words.yaml at 7040ebe25f; recorded --check pass in the closing comment.
  - AC-02: PR #13572 head a7db58a0ac: cross-family APPROVED (xai, plus Ukrainian profile, 2026-12-01) and CI Gate SUCCESS on that head; merged 7040ebe25f; head branch gone from remote.
  - Note: Stale since: the word store now has 370 records, 59 are not in the selection, and --check compares the store hash, so it would refuse on main. The v9 list registry/atlas/a1-v9/words.json (20246edd0f) is now the A1 list.
- [lu#13571](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13571) Word cards W3: builder fills glosses, examples and frequency from pinned stores and emits the decision queue. PRs: lu#13574 (merged).
  - AC-01: word_card_assembly.py:1940 judgment_expected_text_mismatch, :1898 judgment_pending, :1006 offline frequency; tests/test_word_card_assembly.py:1007-1080; PR body: 143 of 143 files identical.
  - AC-02: PR #13574 head 9ca9d6639f: cross-family APPROVED (openai, 2026-12-01) and CI Gate SUCCESS on that head; merged 74bde1eca5; head branch gone from remote.
  - Note: The two boxes were left unticked; the evidence supports both. Leftovers were moved to #13579, which landed.
- [lu#13575](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13575) Word cards: bind the legacy123 source-baseline receipt to its builder. PRs: lu#13576 (merged).
  - AC-01: Receipt names build_source_baseline.py with sha256 52d69694..., equal to the file at 3f6d24b790; assert_distinct_casefolded_lemmas at :61, called at :393; PR body records the receipt diff.
  - AC-02: PR #13576 head b329823604: cross-family APPROVED (anthropic, 2026-12-01) and CI Gate SUCCESS on that head; merged 3f6d24b790; head branch gone from remote.
  - Note: Expected drift: e67f08bbab (#14115, 2026-12-20) changed the builder, so its current hash no longer equals the one in the receipt. The bound version is still in git history.
- [lu#13577](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13577) Sources writers: product adopts the machinery alias and foreign-store refusal. PRs: lu#13596 (merged).
  - AC-01: Main pins 0.1.143, which contains 0e81c5de (merge-base check); migrate_ulif_raw.py:195-196 refuses any kind but "other"; tests/test_migrate_ulif_raw.py:275; caller matrix in PR #13596.
  - AC-02: PR #13596 head d656354026: cross-family APPROVED (openai, 2026-12-02) and CI Gate SUCCESS on that head; merged 9a2c7f23d4; head branch gone from remote.
  - Note: The two boxes were left unticked; the evidence supports both.
- [lu#13579](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13579) Word cards: fix or close the W3 and builder-binding leftovers. PRs: lu#13583 (merged).
  - AC-01: fdbaf3a905 refreshed batch1_manifest.json; word_card_assembly.py:2348 checks "is None" instead of "or default"; PR #13583 body records five dispositions and the real-store pass.
  - AC-02: PR #13583 head f3cb693602: cross-family APPROVED (xai, plus Ukrainian profile, 2026-12-02) and CI Gate SUCCESS on that head; merged fdbaf3a905; head branch gone from remote.
- [lu#13580](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13580) Word cards W4: reviewed A1 judgment batch for glosses and examples. PRs: lu#13612 (merged).
  - AC-01: registry/atlas/judgments/a1.json on main: 265 rows (256 select, 9 abstain), sha256 323c9af0 as recorded; PR 13612 body: queue 265 to 0, mismatch refused, 265/265 approved with 1,510 Sources calls.
  - AC-02: Recorded evidence: lu#13612 APPROVE by gpt-6.2-sol at exact head e29ba60b; CI Gate SUCCESS on that head; merged as 8ab7078026, on main; head branch gone.
  - Note: Batch still replays: PR 13670 later verified 6,860/6,860 locators with these judgments. A separate v9 card design has since been added; it did not remove this file.
- [lu#13581](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13581) Word cards W5: compare the code-built A1 cards with the 236 recovered cards and explain every difference. PRs: lu#13613 (merged).
  - AC-01: c28f308662; docs/atlas/word-cards/builds/a1-w5-parity.md lists 71 remaining differences by class, 0 builder bugs; 3 bugs fixed with checks in tests/test_word_card_{sources,assembly,parity}.py.
  - AC-02: Recorded evidence: lu#13613 APPROVE by claude-opus-5-5 at exact head 3e08eb86; CI Gate SUCCESS on that head; merged as c28f308662, on main; head branch gone.
  - Note: Of the 236 recovered cards only 64 could be compared: 5 are ambiguous mappings and 167 have no word-store entry. The report accounts for all 236. Two P3 findings moved to #13618, now closed.
- [lu#13582](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13582) Word cards W3b: build the A1 selection and give unsensed selected cards their senses. PRs: lu#13592 (merged).
  - AC-01: 0921c86f57; word_card_assembly.py accepts the A1 selection via --manifest; PR 13592 body: two builds byte-identical (283 files), 5 of 220 sensed, 215 held by named reason, unknown field refused.
  - AC-02: Recorded evidence: lu#13592 APPROVE by claude-opus-5-5 and gemini-4-neon-high at exact head be1d4124; CI Gate SUCCESS on that head; merged as 0921c86f57, on main; head branch gone.
  - Note: Senses were later widened by #13624 and #13664 (165 cards in registry/atlas/identity/a1-selection-senses.json).
- [lu#13585](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13585) Security: lock ws at 8.23.0 or later in site/ (CVE-2026-140009). PRs: lu#13586 (merged).
  - AC-01: site/package-lock.json on main has one node_modules/ws entry, version 8.23.0 (0ad9f91e93); before/after npm ls output is in PR 13586.
  - AC-02: Recorded evidence: lu#13586 APPROVE by gpt-6.2-sol at exact head 4d4df98c; CI Gate SUCCESS on that head; merged as 0ad9f91e93, on main; head branch gone.
  - Note: The open Dependabot alert list was empty when checked during this audit.
- [lu#13587](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13587) review: refuse a lesson review whose attempt ledger holds no Sources call (finish or close PR 13469). PRs: lu#13469 (closed), lu#13542 (merged).
  - AC-01: 4e476b4a02; scripts/review/record.py:1024 _missing_approval_sources rejects an APPROVE without this attempt's successful verify_words, query_cefr_level and check_russian_shadow receipts.
  - AC-02: Not applicable: AC-01 took the superseded branch, so nothing had to land. PR 13469 is closed unmerged with a 6-case evidence table in its last comment.
  - Note: Delivered by PR 13542, not by the PR this issue tracked. The recorder gate is stricter than the ledger_empty code first proposed.
- [lu#13590](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13590) product policy test: Ukrainian quorum for two-family authorship follows the approved rule (unblocks the 0.1.92 cut). PRs: lu#13591 (merged).
  - AC-01: tests/orchestration/test_product_policy.py:196-201 asserts contributing == ("anthropic",), no author family, remaining in (0, 1), with both citations. PR 13591 records 139 passed on each release.
  - AC-02: Recorded evidence: lu#13591 APPROVE by gemini-4-neon-high at exact head 0a44677d; CI Gate SUCCESS on that head; merged as 24c33b2c58, on main; head branch gone.
  - Note: main now installs a much later machinery release, so the 0/1 tolerance is wider than needed. Harmless.
- [lu#13595](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13595) Pre-push gate: bind shared test-slot scope UIDs to the running user. PRs: lu#13598 (merged).
  - AC-01: .githooks/pre_push_gate.py:697-703 matches user-{uid}.slice/user@{uid}.service with uid = geteuid; tests/test_pre_push_gate.py:3089-3095 has 1 accept and 3 refuse cases. Second member already bound both.
  - AC-02: Recorded evidence: lu#13598 APPROVE by claude-opus-5-5 at exact head 6b76ca31; CI Gate SUCCESS on that head; merged as e08b71b274, on main; head branch gone.
- [lu#13599](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13599) PocketBase dev image: BusyBox CVE-2026-140044 fails the image scan on every PR. PRs: lu#13600 (merged).
  - AC-01: d4abb2af55; recorded trivy zero HIGH/CRITICAL on head and merge. pocketbase/Dockerfile today: base images pinned by digest, source zip checked with sha256sum, busybox&gt;=1.38.0-r12.
  - AC-02: Recorded evidence: lu#13600 APPROVE by grok-4.7 at exact head 1fcf8e8b; CI Gate SUCCESS on that head; merged as d4abb2af55, on main; head branch gone.
  - Note: The Dockerfile was reworked later: #13991 builds PocketBase from a verified source zip and #14065 raises BusyBox for a newer CVE. The outcome still holds.
- [lu#13601](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13601) Fresh-build preflight: check stress of every printed form, not only core vocabulary. PRs: lu#13603 (merged).
  - AC-01: scripts/build/fresh/preflight.py:439-490 covers core, incidental, activity targets, recycled, stress practice, dialogue names and formula parts; test_fresh_preflight.py:409-446; PR 13603 lists the A1 results.
  - AC-02: Recorded evidence: lu#13603 APPROVE by gemini-4-neon-high at exact head efcfefb0; CI Gate SUCCESS on that head; merged as 5fc5cb67d1, on main; head branch gone.
  - Note: Newly failing A1 lessons were handed to #13602 and #13527 in the closing comment.
- [lu#13605](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13605) Tests: isolate the ULIF raw cache override in every test that reaches it. PRs: lu#13608 (merged).
  - AC-01: tests/conftest.py:4236-4243 autouse fixture deletes the variable. PR 13608 records 23 files, sentinel absent, 1615 passed, 1 failed on a schema missing from the sparse checkout; full CI passed.
  - AC-02: Recorded evidence: lu#13608 APPROVE by grok-4.7 at exact head c6029405; CI Gate SUCCESS on that head; merged as d3eda5b038, on main; head branch gone.
  - Note: Immaterial gap: the in-scope removal of duplicate per-file delenv fixtures was not done; tests/lexicon/test_ulif_raw_cache_store_dir.py:20 and tests/test_migrate_ulif_raw.py:23 still have them.
- [lu#13606](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13606) ULIF homonyms parse: publish through the Sources generation writer. PRs: lu#13610 (merged).
  - AC-01: scripts/lexicon/runner/fetch_ulif_homonyms.py:5709-5789 uses store_writer and prints named refusals; tests/test_fetch_ulif_homonyms.py:3354-3448 covers all four cases; matrix output is in PR 13610.
  - AC-02: Recorded evidence: lu#13610 APPROVE by claude-opus-5-5 at exact head 0f6b4c55; CI Gate SUCCESS on that head; merged as 64f9e994f5, on main; head branch gone.
  - Note: Residuals moved to #13614 and #13615, both closed.
- [lu#13607](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13607) Known issue from PR 13594: remove the uncalled launcher-wrapper test helper. PRs: lu#13609 (merged).
  - AC-01: git grep tracked_launcher_wrappers on main returns nothing (d77139c710). PR 13609 records 389 passed, 5 skipped.
  - AC-02: Recorded evidence: lu#13609 APPROVE by grok-4.7 at exact head 454c06fa; CI Gate SUCCESS on that head; merged as d77139c710, on main; head branch gone.
- [lu#13614](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13614) Sources writer scripts: refuse a staging or shadow write without an explicit --db. PRs: lu#13617 (merged).
  - AC-01: 4b3dd5246c; all sites on main with a None target carry the guard (read each); tests/storage_callers/test_writer_callers.py:290 runs every site per role; 29-row table in PR 13617.
  - AC-02: Recorded evidence: lu#13617 APPROVE by grok-4.7 at exact head c605ba8f; CI Gate SUCCESS on that head; merged as 4b3dd5246c, on main; head branch gone.
  - Note: Carried findings moved to #13619, closed.
- [lu#13615](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13615) Sources storage docs: describe the generation writer and journal modes as built. PRs: lu#13616 (merged).
  - AC-01: fde36d804f; grep of docs/corpus-inventory.md and docs/runbooks/storage-topology.md finds no prepare_database and describes DELETE-sealed generations via store_writer; table in PR 13616.
  - AC-02: Recorded evidence: lu#13616 APPROVE by claude-opus-5-5 at exact head 4d4bcb9a; CI Gate SUCCESS on that head; merged as fde36d804f, on main; head branch gone.
- [lu#13618](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13618) Word-card builder: pin the A1 wiring and separate slot-key-only paradigm differences (carried from PR 13613). PRs: lu#13626 (merged).
  - AC-01: tests/test_word_card_assembly.py:2687 pins both call sites; scripts/atlas/word_card_parity.py:186-211 classes slot_key_only, tested at line 2844. PR 13626 records 49 slot_key_only and 22 unresolved.
  - AC-02: Recorded evidence: lu#13626 APPROVE by gemini-4-neon-high at exact head e2bd6e09; CI Gate SUCCESS on that head; merged as 64135354af, on main; head branch gone.
- [lu#13619](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13619) Sources writer scripts: refuse check mode without --db too, fix --db-role help, find new sites by pattern (carried from PR 13617). PRs: lu#13620 (merged).
  - AC-01: sum20_quarantine_unverified.py:104 guards before the apply branch; all --db-role help strings require an explicit location; test_writer_callers.py:135 discovers sites by AST. Failing probe is in PR 13620.
  - AC-02: Recorded evidence: lu#13620 APPROVE by grok-4.7 at exact head 01406394; CI Gate SUCCESS on that head; merged as df5455e333, on main; head branch gone.
- [lu#13621](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13621) build_sources_db: generation publish message says journal_mode=wal but generations are sealed in DELETE mode. PRs: lu#14017 (merged).
  - AC-01: scripts/wiki/build_sources_db.py:1261 prints journal_mode=delete and line 899 prints wal; tests/test_build_sources_db_safety.py:787 asserts the first (de6d089b9d).
  - Note: Only one AC. PR 14017 also had a cross-family approval at its exact head and a green CI Gate.
- [lu#13622](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13622) ВТС import: store split-file rows under their frozen-manifest positions. PRs: lu#13623 (merged).
  - AC-01: scripts/ingest/slovnyk_me_ingest.py:433-522 places rows by headword and rejects not_in_manifest; PR 13623 and the admission doc record 202,110 rows at 202,110 distinct positions, 0 shared.
  - AC-02: Recorded evidence: lu#13623 APPROVE by gpt-6.2-sol at exact head 88b2ba43; CI Gate SUCCESS on that head; merged as 9e3590d100, on main; head branch gone.
  - Note: Publishing the corrected store generation was a stated non-goal. #13624 later built on a newer generation, but this audit did not check the live store for shared positions.
- [lu#13624](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13624) A1 word cards: seed Ukrainian meanings from ULIF, then СУМ-20, then ВТС. PRs: lu#13633 (merged), lu#13637 (merged).
  - AC-01: docs/atlas/word-cards/builds/a1-senses.md: 164 cited, 115 held by named reason, no VTS assertion on any of the 51 Roman-marked articles; PR 13637 records byte-identical builds, 0 verify errors.
  - AC-02: Recorded evidence: lu#13637 APPROVE by gpt-6.2-sol and gemini-4-neon-high at exact head 5e8e818a; CI Gate SUCCESS on that head; merged as 879d18c0b8, on main; head branch gone.
  - Note: At closing the split was 162 cited and 117 held; #13664 added two. 115 of 279 A1 cards still have no cited sense, which the AC allows.
- [lu#13625](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13625) Word cards: certification route for the A1 selection build (retire the 236-card cohort path). PRs: lu#13627 (closed), lu#13629 (merged).
  - AC-01: d12f80e9c4; docs/atlas/word-cards/a1-certification-path.md:10-60 has the decision and the #12638 disposition; the closing comment records the designated approval and its confirmation at the merged head.
  - AC-02: Recorded evidence: lu#13629 APPROVE by grok-4.7 at exact head 3e36b4fd; CI Gate SUCCESS on that head; merged as d12f80e9c4, on main; head branch gone.
  - Note: PR 13627 hit its review cap and was replaced by 13629. Follow-ups #13630 and #13631 are closed.
- [lu#13630](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13630) Word cards: certifier accepts the A1 selection build (spec v4) and retires spec v2. PRs: lu#13632 (merged).
  - AC-01: word_card_certification.py:86-87,1044 has spec v4; git grep finds no v2 names; test_word_card_certification.py:768-963 covers the design's listed cases including line 883; v2 reason is in 6e03a627f6.
  - AC-02: Recorded evidence: lu#13632 APPROVE by gemini-4-neon-high at exact head 6a8f742e; CI Gate SUCCESS on that head; merged as 6e03a627f6, on main; head branch gone.
  - Note: No real A1 batch has been certified under v4; the freeze was a non-goal. The human-audit renderer residual became #13634, closed.
- [lu#13634](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13634) Word-card human audit renders only v1 certification packets. PRs: lu#13635 (merged).
  - AC-01: scripts/atlas/word_card_human_audit.py:21-29,309-401 handles three packet schemas and refuses unsupported_human_packet_version; tested at test_word_card_certification.py:787-793; excerpt in PR 13635.
  - AC-02: Recorded evidence: lu#13635 APPROVE by grok-4.7 at exact head 81cf6004; CI Gate SUCCESS on that head; merged as 161e447416, on main; head branch gone.
  - Note: The PR shows a redacted excerpt of the v4 render because card content is private.
- [lu#13638](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13638) Word-card dataset projection rejects every A1 selection card. PRs: lu#13641 (merged).
  - AC-01: cd917c198f; dataset_projection.py:174-195 adds the card-bound source set; tests in test_dataset_projection.py:48,75. PR 13641 records 279 of 279 CANDIDATE and 34 tests passed.
  - AC-02: Recorded evidence: lu#13641 APPROVE by claude-opus-5-5 at exact head 532b4f12; CI Gate SUCCESS on that head; merged as cd917c198f, on main; head branch gone.
- [lu#13639](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13639) Word cards: decide the certification prerequisites the A1 selection batch can meet. PRs: lu#13640 (merged).
  - AC-01: docs/atlas/word-cards/a1-certification-path.md:99-480 has R1-R6 with evidence, the designated approval of R1-R3, the operator answers, and a table of every v4 hold and who clears it (6d374461c2).
  - AC-02: Recorded evidence: lu#13640 APPROVE by grok-4.7 at exact head e2803d4a; CI Gate SUCCESS on that head; merged as 6d374461c2, on main; head branch gone.
  - Note: Implemented by #13650, closed.
- [lu#13643](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13643) Release blocker: product latency test asserts a private machinery cache key. PRs: lu#13644 (merged).
  - AC-01: tests/api/test_status_endpoint_latency.py:608 test_delegate_list_reuses_snapshot_across_task_generations checks total, age and scan count only. PR 13644 records 15 passed on each runtime.
  - AC-02: Recorded evidence: lu#13644 APPROVE by grok-4.7 at exact head 6edf98e8; CI Gate SUCCESS on that head; merged as 33310ae6ea, on main; head branch gone.
  - Note: Later machinery releases are installed on main, so the release this blocked went ahead.
- [lu#13645](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13645) Bring the word-card pilot receipt check up to date in the worker environment. PRs: lu#13666 (merged).
  - AC-01: scripts/atlas/word_card_batch1.py:1-13 documents producer and identity, lines 116 and 138-140 refuse missing or stale receipts; test_word_card_batch1.py:173-240 covers current, stale and missing cases.
  - AC-02: Recorded evidence: lu#13666 APPROVE by claude-opus-5-5 at exact head 1b18d231; CI Gate SUCCESS on that head; merged as 1cb956e507, on main; head branch gone.
  - Note: The committed pilot receipt was fresh at merge. The tests no longer compare it with live stores, so it can go stale again without a failure; --check would report it.
- [lu#13646](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13646) Decide how A1 certification treats ULIF entries with no definition text. PRs: lu#13670 (merged).
  - AC-01: Closing comment records the rule and conditions C1-C4 and files #13664; docs/atlas/word-cards/builds/a1-senses.md (rule 1, third mint) shows two cards given a fallback and one still held.
  - AC-02: Recorded evidence: closing comment names proposer and approver from two model families; the independent source check is in PR 13670, whose reviewer matched all eight cited spans in Sources.
  - Note: Decision-only issue; no PR of its own. The rule was implemented by #13664 through PR 13670.
- [lu#13647](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13647) Refresh the Ukrainian behaviour freeze manifest before baseline admission. PRs: lu#13667 (merged).
  - AC-01: Manifest pin af6bbb04 equals sha256 of scripts/atlas/word_card_assembly.py on main (re-pinned by 23c2fae60b); PR 13667 records exit 1 on both former digests; scripts/eval/uk_behaviour/pins.py:67-74.
  - D1: Recorded evidence for the one-time refresh: PR 13667 shows verify-pins exit 0 and prove 97/97. No longer true today: 11 of the 45 asset pins differ from the files on main.
  - AC-02: Recorded evidence: lu#13667 APPROVE by grok-4.7 at exact head 13ff1926; CI Gate SUCCESS on that head; merged as 339fa8be40, on main; head branch gone.
  - Note: Drift since closing: 11 of 45 pins (writer.py, lesson-writer template, ledger.py and others) no longer match, so verify-pins would fail today. Found no open issue for it; a new refresh is needed before baseline admission.
- [lu#13650](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13650) Implement the approved A1 v4 certification prerequisites. PRs: lu#13669 (merged).
  - AC-01: f2095d7125; test_word_card_certification.py:768 reaches CERTIFIED, 866-1049 hold or refuse the falsifiers, 1055 covers gloss-only cards; audit_fields includes the judgment fields.
  - AC-02: Recorded evidence: lu#13669 APPROVE by gpt-6.2-sol at exact head dba2d63b; CI Gate SUCCESS on that head; merged as f2095d7125, on main; head branch gone.
  - Note: Proved on synthetic fixtures, as the AC evidence says. A real A1 batch stays HELD because only one producer route is accepted (word_card_certification.py:512-513). Upstream response parsing is on #13642, open.
- [lu#13652](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13652) Prove Codex Sources evidence can support A1 held-out inspection. PRs: none found.
  - AC-01: Recorded evidence: closing comment covers 148 calls and names the missing executed-model field. Codex stays blocked on main: UNPROVEN_PRODUCER_ROUTES, word_card_certification.py:513,665.
  - AC-02: Recorded evidence: closing comment reports a second-family reproduction (REPRODUCED WITH CORRECTIONS), its report hash, and the disposition that Codex admission stays blocked.
  - Note: Audit-only issue with no PR of its own. The two reports are private task artifacts cited by hash; this audit did not read them. Next steps were recorded under #13651, now closed.
- [lu#13660](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13660) Emit stressed ULIF slot forms on A1 word cards. PRs: lu#13665 (merged).
  - AC-01: a15d89a789; word_card_assembly.py:970-1002 emits or holds each slot and 2813 re-checks it; a1-senses.md:256-270: 1,716 slots on 146 cards, 431 held; PR 13665 records 6,568 locators, 0 errors.
  - AC-02: Recorded evidence: lu#13665 APPROVE by gemini-4-neon-high at exact head deb579e7; CI Gate SUCCESS on that head; merged as a15d89a789, on main; head branch gone.
  - Note: All 279 cards are accounted for: 146 emit slots, 56 have no inflected slot, 28 are unauthenticated and 49 are unbound.
- [lu#13664](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13664) A1 word cards: source-backed fallback for ULIF entries with no definition text. PRs: lu#13670 (merged).
  - AC-01: 23c2fae60b; a1-senses.md result tables show mirror 110 (was 108) and ulif_seeded_inventory 1; assembler id is v2; PR 13670 records 6,860/6,860 locators and two changed cards.
  - AC-02: Recorded evidence: lu#13670 APPROVE by claude-opus-5-5 at exact head 5a67ea29; CI Gate SUCCESS on that head; merged as 23c2fae60b, on main; head branch gone.
- [lu#13689](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13689) Known issue (PR #13685 F1): canary review admits a draft while another draft's writer record is in the campaign directory. PRs: lu#13690 (merged).
  - AC-01: scripts/review/prompts/eligibility.py:519-532 globs \*/\*/lesson-\*.writer.yaml including dangling links; tests/review/test_record.py:442-506 covers recording, render, check and admission.
  - AC-02: Recorded evidence: lu#13690 APPROVE by claude-opus-5-5 at exact head 7a97c98b; CI Gate SUCCESS on that head; merged as 45a25d2565, on main; head branch gone.
- [lu#13691](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13691) Fresh-build plan reviews: pin the shared context the reviewer saw (schema-2 manifests) so unrelated word and grammar additions stop restaling reviewed A1 plans. PRs: lu#13694 (merged).
  - AC-01: plan_manifest.py:112-113 PROJECTED_INPUTS removes them from SCOPED_INPUT_NAMES; schemas/plan-review-manifest-v2.schema.json requires shared_context and requirements and allows no other pins.
  - AC-02: scripts/review/prompts/render.py:486-509 takes words, grammar, decisions and arc text from snapshot_sections; the byte comparison is in tests/review/test_prompts.py from line 1915.
  - AC-03: plan_context.py:265 differences names record ids; test_fresh_plan_review.py:1050 expects "shared_context_changed: W-001" and 1123 expects G-a1-002.
  - AC-04: tests/build/test_fresh_plan_review.py:1020-1130 has a test for each: uncited additions stay reviewed; a cited word, earlier grammar and requirements edit each stale it.
  - AC-05: Recorded evidence: PR 13694 shows an identical 33,231-byte prompt from the old and new renderer; the schema-1 branches remain at render.py:462-484 and plan_manifest.py:1059-1097.
  - AC-06: scripts/review/prompts/eligibility.py:570-571 compares through shared_context_problems; tests/review/test_prompts.py:1947 expects pin_shared_context_mismatch.
  - AC-07: plan_manifest.py:494-527 recomputes the projection and refuses bad paths, hashes or inputs; the reviewed copy is used only after the receipt proof (1046-1090).
  - AC-08: test_fresh_plan_review.py:1133 removes report dependencies and expects refusal; line 1101 expects a changed outcome to stale the review; validate_outcome is a snapshot section.
  - AC-09: plan_context.py:139-190 refuses missing and duplicate ids; test_fresh_plan_review.py:1073 covers unresolved grammar; per-field citation tests were added in tests/curriculum/test_plan_validate.py.
  - AC-10: Recorded evidence: lu#13694 APPROVE by claude-opus-5-5 at exact head 156d6c1f; CI Gate SUCCESS on that head; merged as bdda677658, on main; head branch gone.
  - Note: The AC-10 text also asked for risk high; the recorded review ran at critical. The A1 plans that motivated this were later retired by #14113, but the schema-2 code is still in use.
- [lu#13697](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13697) Merge-group flake: test_the_death_of_the_calling_process_kills_the_child_and_its_grandchild leaves the supervisor alive. PRs: lu#13698 (merged).
  - AC-01: tests/test_process_group_child.py:50-78 counts states Z and X as exited and judges the snapshot that ended the wait; PR 13698 names the cause and a mutant without the death signal still fails.
  - AC-02: Recorded evidence: lu#13698 APPROVE by gemini-4-neon-high at exact head 2823170f; CI Gate SUCCESS on that head; merged as d54243de19, on main; head branch gone.
- [lu#13703](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13703) Bump filelock to 4.3.0 or later (security alerts after the 0.1.97 adoption). PRs: lu#13704 (merged).
  - AC-01: uv.lock:893-894 has filelock 4.3.2; 2a9ddba6d0 changes only uv.lock. The open Dependabot alert list for the repo was empty when read during this audit.
  - AC-02: Recorded evidence: lu#13704 APPROVE by grok-4.7 at exact head 660b74ae; CI Gate SUCCESS on that head; merged as 2a9ddba6d0, on main; head branch gone.
  - Note: pyproject.toml:62 still allows filelock&gt;=3.32.2; only the lock file holds the fixed version.
- [lu#13705](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13705) Reviewer-resolver consumer tests: accept the native Grok review route. PRs: lu#13706 (merged).
  - AC-01: tests/test_review_reviewer_resolver.py:378-397 selects the seat from REVIEW_CANDIDATES; PR 13706 records 332 passed on the adopted release and on the wheels built from the machinery PR.
  - AC-02: Recorded evidence: lu#13706 APPROVE by claude-opus-5-5 at exact head 416bfbb5; CI Gate SUCCESS on that head; merged as 173651c004, on main; head branch gone.
  - Note: The file has been changed by later catalog follow-ups; the branch on NATIVE_GROK is still there.
- [lu#13707](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13707) Reviewer language-lane tests: bind to the catalog xAI candidate (native Grok rename). PRs: lu#13708 (merged).
  - AC-01: tests/review/test_reviewer_language_lanes.py:38 picks the xai candidate from REVIEW_CANDIDATES and 106-109 still assert exclusion; no cursor-fallback literal remains in it. PR 13708: 23 passed on each wheel.
  - AC-02: Recorded evidence: lu#13708 APPROVE by claude-opus-5-5 at exact head 7479f576; CI Gate SUCCESS on that head; merged as 5319f7b928, on main; head branch gone.
- [lu#13723](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13723) Fresh build: writer dispatch timeout is a hard-coded 60 s and writers take no account selector. PRs: lu#14040 (merged), lu#14119 (merged).
  - AC-1: dispatch_startup_timeout (writer.py:75, default 180) is used at writer.py:500,552 and runner.py:1825; docs/runbooks/fresh-build-writer-harness.md:13-19 documents it (700eb7f372).
  - AC-2: scripts/build/fresh/cli.py:246,381 add --codex-account and writer.py:549-550 passes it on; tests/build/test_fresh_writer_dispatch.py:46-74 (9417d806dd).
  - AC-3: tests/build/test_fresh_writer_harness.py:227-247 simulates a 121-second startup and fails any shorter timeout; the default is 180 seconds.
  - Note: Both PRs have exact-head approvals and a green CI Gate. Finding F1 moved to #14120, open. A live writer run on a second account was never tried, as the closing comment says.
- [lu#13731](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13731) Verdict recorder refuses Ukrainian-profile APPROVEs on code PRs for ordinary English summary words. PRs: lu#13735 (merged), machinery#2180 (closed), machinery#2195 (merged).
  - AC-1: machinery review_contract.py:1428-1545 drops bare cite, tag and dictionary triggers, exempts CLI flag values and needs "p. N"; test_review_tiers.py:551 passes such a summary.
  - AC-2: machinery tiers.py:211 skips METADATA_ONLY_RELEASE_MANIFESTS, which lists the four _decisions.yaml files and the curriculum manifest; the test expects tier medium.
  - AC-3: machinery skills/review-loop/references/ukrainian.md:51-61 lists it; drive-epic references/review-merge-cleanup.md:113 tells brief writers to include it.
  - AC-4: Recorded evidence: machinery#2180 body, held-out replay 6/6 pass; its diff is carried in machinery#2195. test_review_tiers.py:636-667 refuses invented glosses.
  - Note: Work is in the machinery repo (05d8ad30). Summary clauses that name VESUM, PULS and similar sources are still checked, on purpose. The six real replies are not in the test suite.
- [lu#13733](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13733) Dispatcher: bound lesson reviews should judge independence by the lesson writer, not every branch commit author. PRs: machinery#2179 (merged).
  - AC-1: machinery lu_machinery/dispatcher/checks.py:528,694-722 judges by lesson-&lt;n&gt;.writer.yaml and returns before the branch-author check; other reviews still use it (f2c4ffc9).
  - AC-2: The new test in tests/dispatcher/test_review_metadata.py admits Opus on a Sol lesson with anthropic and google commits, and refuses Opus on an Opus lesson.
  - AC-3: f2c4ffc9 adds test_bound_lesson_review_judges_independence_by_writer_not_branch_commits. The approval of the test itself was not found on GitHub.
  - Note: Work is in the machinery repo. Writer-canary lesson reviews keep the branch-author rule by design. Immaterial gap: no public record of the CTO approval for the new test.
- [lu#13746](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13746) A1 word cards: land homonym split and blocked-card reasons from #13744 without textbook examples. PRs: lu#13749 (merged).
  - AC-01: registry/atlas/a1-v9/records.jsonl on main has 38 records, with separate cards for коса (4), кава (3), стіл (2) and зв'язок (2) (91a85aa005).
  - AC-02: example-admissions.json has an empty admissions map and says #13746 withdrew every textbook example; re-admission is #13747.
  - AC-03: Recorded evidence: PR #13749 has an APPROVED review at head 7dd1a666d6 (Google and OpenAI) and CI Gate SUCCESS on that head; merged to main.
  - Note: The three criteria have no ids in the issue. The certify count (31 ready, 3 held, 4 blocked) is recorded evidence and was not re-run.
- [lu#13753](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13753) [atlas] Atlas thin-entry page test fails in one width/theme variant (data-atlas-client-article not visible). PRs: lu#13754 (merged).
  - AC-01: Article waited for the full link catalog; site/src/lexicon/WordAtlasClientShell.tsx:454 now renders it with a catalog status. site/e2e/atlas-thin-entry.spec.ts covers all variants.
  - AC-02: Recorded evidence: PR #13754 has an APPROVED review at head bc78a2d3a9 (Google) and CI Gate SUCCESS on that head; merged to main.
  - Note: The large background download of the link catalog that slowed the page is still there; it was left to the Atlas backlog.
- [lu#13757](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13757) [A1][review] Contract 2 validator rejects verbatim quotes that cross a term-span boundary (quote_not_in_unit). PRs: lu#13758 (merged).
  - AC-01: scripts/review/validate/validate.py:397-430 joins inline text per block; QUOTE_NOT_IN_UNIT is still raised at :685. Test: tests/review/test_r1_schema_ledger.py:1857.
  - AC-02: Recorded evidence: PR #13758 has an APPROVED review at head 1950d18204 (Google) and CI Gate SUCCESS on that head; merged to main.
- [lu#13759](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13759) [A1][render] Learner pages credit each public audio clip where it plays. PRs: lu#13763 (merged).
  - AC-01: site Quiz.tsx AudioCredit (:18, :116) is fed by scripts/build/fresh/assemble.py:3329 _audio_credit. Recorded evidence: 157 of 157 clips credited.
  - AC-02: Recorded evidence in PR #13763: page without audio byte-identical; the credit is rendered only when data is present.
  - AC-03: Recorded evidence: approval and test changes listed in PR #13763 and accepted by its exact-head review.
  - AC-04: Recorded evidence: PR #13763 has an APPROVED review at head 9601cadd2d (Google) and CI Gate SUCCESS on that head; merged to main.
  - Note: Closing comment moves credits for inline audio to #13687 and the credit fields of the existing evidence packs to #13761.
- [lu#13760](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13760) [A1][render] Activity buttons and labels follow the learner language toggle on A1 pages. PRs: lu#13764 (merged).
  - AC-01: site/src/lib/i18n/useChromeLocale.ts useBakedActivityIsUkrainian; scripts/generate_mdx/core.py:532 leaves the A1 locale unset. Browser proof for 20 types is recorded.
  - AC-02: Recorded evidence in PR #13764: A2 and B1 fixtures and 72 serializer cases byte-identical.
  - AC-03: Recorded evidence: tests updated in bd20956588; approval listed in PR #13764.
  - AC-04: Recorded evidence: PR #13764 has an APPROVED review at head 9bf537eb4a (Google) and CI Gate SUCCESS on that head; merged to main.
- [lu#13777](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13777) Dependency upkeep: land or close the 2026-12-07 Dependabot pull requests. PRs: lu#13766 (merged), lu#13767 (merged), lu#13768 (merged), lu#13769 (merged), lu#13770 (merged), lu#13771 (merged), lu#13772 (merged), lu#13773 (merged), lu#13774 (merged), lu#13775 (merged), lu#13776 (merged).
  - AC-01: All eleven (#13766-#13776) have a squash commit on main, first 1e9b332c4b, last a7fcdf41ae; lockfiles hold those versions or newer.
  - AC-02: Recorded evidence: closing comment lists the reviews and gates per PR; all eleven merges are on main. The individual review comments were not opened.
- [lu#13779](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13779) [A1][engine] Adapt mode: build an A1 lesson from its cut-map entry with earlier-course blocks as labelled input. PRs: lu#13783 (merged), lu#13784 (merged).
  - AC-01: docs/epics/fresh-build-a1-adapt-mode.md:44 has the section "Independent design critique".
  - AC-02: scripts/build/fresh/adapt.py and schemas/a1-adapt-selection-v1.schema.json (d726d29ea5).
  - AC-03: scripts/build/fresh/adapt.py:258 untaught_print, called page-wide in assemble.py:4260-4302 (code UNTAUGHT_LETTER).
  - AC-04: Recorded evidence: L1.1 build through the CLI, in PR #13784.
  - AC-05: Recorded evidence: PR #13784 has an APPROVED review at head fec493914c (Anthropic) and CI Gate SUCCESS on that head; merged to main. Rules PR #13783 landed first.
  - Note: AC-04 was amended in the issue on 2026-12-07; judged against the amended text. The code is still on main after A1 plan v5.
- [lu#13780](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13780) [A1][render] Core lesson pages: drop the Learner Path box, label lessons "Lesson N", fix 390 px tables. PRs: lu#13781 (merged).
  - AC-01: site/src/pages/[...slug].astro:456 builds the "Lesson N" / "Урок N" chip and :720 hides the companion box for fresh lessons.
  - AC-02: Table rule in course.css:908-915 (49a362daa8). Recorded evidence: 340 px table in a 340 px container.
  - AC-03: Recorded evidence in PR #13781.
  - AC-04: Recorded evidence: PR #13781 has an APPROVED review at head 83dad1c17f (Google) and CI Gate SUCCESS on that head; merged to main.
- [lu#13785](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13785) A1 lesson pages: fix placeholder chrome, duplicate video rows and missing stress marks in adapt-mode lessons. PRs: lu#13789 (merged).
  - AC-01: All seven are in the code on main, e.g. assemble.py:2902 (ear words), :3452 (Observe stress), generate_mdx/core.py:662-694 (wording). Rebuilt preview is recorded.
  - AC-02: Recorded evidence: PR #13789 has an APPROVED review at head 054ab7b790 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
- [lu#13790](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13790) Fresh lessons: re-render accepted lessons as reviewed so they can be learner-visible. PRs: lu#13791 (merged).
  - AC-01: scripts/build/fresh/cli.py:397-425 "publish"; :799 refuses module_verdict_missing, _stale and _not_approved. Production build of three routes is recorded.
  - AC-02: Recorded evidence: PR #13791 has an APPROVED review at head 71afb9963e (Google) and CI Gate SUCCESS on that head; merged to main.
  - Note: Small documentation gap: only docs/SCRIPTS.md describes the publish step; the build program text does not name it yet (deferred in the closing comment).
- [lu#13792](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13792) Fresh-build reviews: findings recorded in a task-local store are lost at settlement, silently resetting review budgets. PRs: lu#13796 (merged).
  - AC-01: Closing comment: review findings were written to a task-local store that is removed at settlement. Which copy the a1-24 findings went to can no longer be known.
  - AC-02: scripts/review/record.py:134 and :1384 refuse with findings_db_not_shared; test tests/review/test_record.py:1541. Approved at cba4f3ffe1, CI Gate green (recorded).
- [lu#13793](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13793) Fresh A1 lessons: stress marks missing on inline glosses and meaning-choice options; clip labels out of order after shuffle. PRs: lu#13794 (merged).
  - AC-01: scripts/build/fresh/record_choices.py:427 stresses options; site Quiz.tsx:95-97 numbers clips in display order. Census and rebuilt L1.1-L1.3 proof are recorded in PR #13794.
  - AC-02: Recorded evidence: PR #13794 has an APPROVED review at head 63fde230dc (Google) and CI Gate SUCCESS on that head; merged to main.
- [lu#13798](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13798) Test-quality best practice: name every test-prune category as a do-not-write class. PRs: lu#13799 (merged).
  - AC-01: docs/best-practices/test-quality.md on main has the table with all eleven categories, one class each, and one approval rule.
  - AC-02: Recorded evidence: PR #13799 has an APPROVED review at head 1fb08d862e (OpenAI) and CI Gate SUCCESS on that head; merged to main.
- [lu#13804](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13804) Fresh build: plan validation must refuse step IDs the draft schema refuses; recap prompts render item_kinds. PRs: lu#13807 (merged).
  - AC-01: scripts/curriculum/validate/validate.py:327 (closing shape) and :762 (step id from the draft schema); lesson-recap-writer.md.j2:85 lists the item kinds. Tests are on main.
  - AC-02: Recorded evidence: PR #13807 has an APPROVED review at head cd2ed2be9f (Google) and CI Gate SUCCESS on that head; merged to main.
- [lu#13811](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13811) fix(tests): pytest leaves the GitHub client cache in the checkout and fails the SQLite census. PRs: lu#13812 (merged).
  - AC-01: Writer: the milestone refresh in the lifespan test of tests/api/test_app_factory.py; stubbed at :87-90 on main. Recorded probe: 0 SQLite files left.
  - AC-02: Recorded evidence: PR #13812 has an APPROVED review at head 8edeb30bdc (Anthropic) and CI Gate SUCCESS on that head; merged to main.
- [lu#13828](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13828) fix(resolver): contextual stress after a preposition in lesson formulas. PRs: lu#13830 (merged).
  - AC-01: scripts/curriculum/resolver/ambiguity.py:157-223 PrepositionStress, used in stream.py:261. Denominator was one frame (у мене); evidence rows are in PR #13830.
  - AC-02: Recorded evidence: PR #13830 has an APPROVED review at head 5090e28833 (Google and OpenAI) and CI Gate SUCCESS on that head; merged to main.
  - Note: The A1 lesson plan that raised this was later removed on purpose by befe9554f7 (plan v5); the resolver fix stays.
- [lu#13842](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13842) test(fresh-build): runner known_letters wiring has no failing test (PR 13841 F1). PRs: lu#13843 (merged).
  - AC-01: tests/build/test_fresh_runner.py:844; wiring in runner.py:2099 and :2313. The table of removed-wiring runs is recorded in PR #13843.
  - AC-02: Recorded evidence: PR #13843 has an APPROVED review at head 53c603eb3a (OpenAI) and CI Gate SUCCESS on that head; merged to main.
- [lu#13844](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13844) fix(deploy): authenticate the deck download in the Pages build. PRs: lu#13845 (merged).
  - AC-01: .github/workflows/deploy-pages.yml:149 contents: read; the token is passed only to the download steps (:216-388). Forced-miss run 48379295587 is recorded.
  - AC-02: Recorded evidence: PR #13845 has an APPROVED review at head 0e8adb8548 (OpenAI) and CI Gate SUCCESS on that head; merged to main.
- [lu#13846](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13846) fix(deploy): one list of hydrate steps for the credentialed Pages step. PRs: lu#13847 (merged).
  - AC-01: site/package.json hydrate:release-assets is the only list; deploy-pages.yml:315 runs it (89f1f9d310).
  - AC-02: Recorded evidence: PR #13847 has an APPROVED review at head d736fdba86 (OpenAI) and CI Gate SUCCESS on that head; merged to main.
- [lu#13848](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13848) fix(ci): CI hydrates release assets from the single hydrate list. PRs: lu#13849 (merged).
  - AC-01: No hydrate-\*.mjs name in .github on main (git grep); .github/workflows/ci.yml:309 runs npm run hydrate:release-assets.
  - AC-02: Recorded evidence: PR #13849 has an APPROVED review at head 992797cabc (OpenAI) and CI Gate SUCCESS on that head; merged to main.
- [lu#13851](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13851) Reviewer-resolver consumer test follows the Grok formal-review switch. PRs: lu#13852 (merged), machinery#2392 (merged).
  - AC-1: tests/test_review_reviewer_resolver.py:1726-1759 reads formal_review_eligible from the catalog.
  - AC-2: Recorded evidence: both pytest outputs in PR #13852; APPROVED at f4f9cf5754, CI Gate green.
  - AC-3: machinery#2392 (29ac1a0c) moved it; the pin on machinery main is now 059cfb9fe5, which contains 7fbedfc871 (checked with git).
- [lu#13854](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13854) B1 translate questions carry empty options and no answer key. PRs: lu#13858 (merged).
  - AC-1: Counted on main: 4 modules x 12 = 48 items, each with options and exactly one correct answer; the options are also in the published MDX (affbc25476).
  - AC-2: scripts/yaml_activities.py:2459 raises "requires translation options"; test tests/test_yaml_activities.py:683.
  - Note: Deploy run 48505087124 is recorded.
- [lu#13859](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13859) CI caches the whole hydrated asset set and fails on anonymous Frontend downloads. PRs: lu#13860 (merged).
  - AC-1: .github/workflows/ci.yml:286-333, one archive keyed on the list digest. Recorded run 48455930993 restored it and downloaded nothing.
  - AC-2: ci.yml:576-580 runs the hydrate step without network, so a download fails. Recorded forced-miss run 48455123202 failed as expected.
  - AC-3: In ci.yml the token appears only at the credentialed step (:308), not in the Frontend steps.
  - Note: PR #13860 approved at 5dfd952bff (Anthropic), CI Gate green.
- [lu#13861](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13861) Site dependency css-what &gt;= 8.1.0 (Dependabot 440-442). PRs: lu#13862 (merged).
  - AC-1: site/package-lock.json holds css-what 8.1.0; override ^8.1.0 in site/package.json (137919cb72).
  - AC-2: Recorded evidence: local results in PR #13862; CI Gate SUCCESS at f63eab58b2.
  - AC-3: Dependabot alert 440 is in state fixed since 2026-12-10 (read through the API); 441 and 442 are recorded as fixed in the closing comment.
- [lu#13865](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13865) Strict plan validation unbinds an approved promoted plan after a later attempt on another candidate (review_unbound). PRs: lu#13866 (merged).
  - AC-01: Recorded evidence: exit 0 in PR #13866. scripts/build/fresh/review_binding.py binds by manifest digest.
  - AC-02: Covered by tests/curriculum/test_plan_validate_review_of_record.py on main (3e40f52646).
  - AC-03: Recorded evidence: PR #13866 has an APPROVED review at head 2d18de2c8b (OpenAI) and CI Gate SUCCESS on that head; merged to main.
  - Note: The plan named in AC-01 was later removed on purpose by befe9554f7 (plan v5); the validator rule stays.
- [lu#13887](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13887) test(orchestration): read the codex credit allowlist from policy, not a literal. PRs: lu#13888 (merged).
  - AC-01: tests/orchestration/test_curriculum_coordinator.py:405-442 uses _codex_allowed_models() from the credit lane policy; no literal copy is left there.
  - AC-02: Recorded evidence: PR #13888 has an APPROVED review at head ab5b0cb437 (OpenAI) and CI Gate SUCCESS on that head; merged to main.
- [lu#13892](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13892) Site deployments view: workflow-run list fails with github_http_error (70 a day). PRs: lu#14013 (merged).
  - AC-01: Status 404 (old workflow name) is recorded; scripts/project_api/site_router.py:122 uses deploy-pages.yml and :126 returns a typed reason. Tests in tests/test_artifacts_site_api.py.
  - AC-02: Recorded evidence: PR #14013 has an APPROVED review at head e5d95316f8 (OpenAI) and CI Gate SUCCESS on that head; merged to main.
- [lu#13933](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13933) Dependency upkeep: land or close the 2026-12-14 Dependabot pull requests. PRs: lu#13935 (merged).
  - AC-01: #13910-#13920 are all closed with "Superseded by #13935"; that PR (b3ad35421e) carries the updates and the lockfiles hold those versions or newer.
  - AC-02: Recorded evidence: PR #13935 has an APPROVED review at head df5cfd2032 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
- [lu#13936](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13936) Site: move Vite to a patched version that Astro supports (CVE-2026-140097). PRs: lu#13972 (merged).
  - AC-01: site/package-lock.json has one vite, 8.4.2; astro 7.5.1 asks for ^8.4.2; site/package.json has no vite override.
  - AC-02: Recorded evidence: npm ls output and Frontend SUCCESS on PR #13972 head 25bb09439b.
  - AC-03: Recorded evidence: PR #13972 has an APPROVED review at head 25bb09439b (Anthropic) and CI Gate SUCCESS on that head; merged to main.
- [lu#13940](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13940) Make the draft 4 A1 plan and the general plan the plans in force. PRs: lu#13948 (merged).
  - AC-01 **NOT MET** Both plan files in plans/ byte for byte with the approved hashes: Superseded: both hashes matched at c20ab9acda (checked with git). plans/a1-plan-v4.md was later removed on purpose by befe9554f7 (#14113, A1 plan v5); plans/general-plan-v4.md is on main, revised since.
  - AC-02: dec-022 supersedes dec-021 in docs/decisions/decisions.yaml. The old plan file itself is gone since befe9554f7.
  - AC-03: Comment 7736078333 on #13905 lists each rule change with its approver.
  - AC-04: Recorded evidence: PR #13948 has an APPROVED review at head 5ff7288b5a (Anthropic) and CI Gate SUCCESS on that head; merged to main.
  - Note: No work remains: the A1 plan was delivered as asked and later replaced by the approved plan v5.
- [lu#13941](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13941) Add an off-by-default build switch for the new design. PRs: lu#13947 (merged).
  - AC-01: Recorded evidence: 820 of 820 files identical in PR #13947.
  - AC-02: .github/workflows/deploy-pages.yml:22, :324 and :412 pin "off" and refuse preview output; tests/test_deploy_pages_workflow.py:270-385.
  - AC-03: site/package.json has build:trail-post and preview:trail-post. Recorded: 491 noindex pages.
  - AC-04: Recorded evidence: PR #13947 has an APPROVED review at head f7ea504cb9 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
- [lu#13942](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13942) Reviewed Ukrainian and English button texts for the first preview of the new design. PRs: lu#13946 (merged).
  - AC-01: site/src/trail-post/strings.ts, a typed table with uk, en and where; unit test trail-post-strings.test.ts.
  - AC-02: Recorded evidence: 41 of 41 texts checked against dictionaries in PR #13946, plus an APPROVED Ukrainian review.
  - AC-03: True for that PR. Later preview code has one literal, the tab label at site/src/trail-post/reader/tabs-model.ts:107.
  - AC-04: Recorded evidence: PR #13946 has an APPROVED review at head eee2095307 (Anthropic, two reviews) and CI Gate SUCCESS on that head; merged to main.
  - Note: Immaterial gap: one Ukrainian tab label added later by #13944 is written in reader/tabs-model.ts instead of the text table.
- [lu#13943](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13943) A1 course home in the new design, preview only. PRs: lu#13949 (merged).
  - AC-01: site/src/trail-post/home; site/e2e/trail-post-home.spec.ts checks 8 groups and 55 lesson links.
  - AC-02: The same spec covers widths, themes, keyboard, no-script and accessibility checks; pass is recorded.
  - AC-03: Recorded evidence: 820 of 820 files identical with the switch off, PR #13949.
  - AC-04: Recorded evidence: PR #13949 has an APPROVED review at head 61a241ecd6 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
- [lu#13944](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13944) A1 lesson page in the new design, preview only. PRs: lu#13950 (merged).
  - AC-01: site/src/trail-post/reader/tabs-model.ts and controller.ts; site/e2e/trail-post-reader.spec.ts:43-381.
  - AC-02: Scripts-off case in site/e2e/trail-post-reader.spec.ts; pass is recorded.
  - AC-03: site/src/trail-post/reader/a1-band.ts takes the boundary from the a1-m35-54 band of the pedagogy config.
  - AC-04: Recorded evidence: 820 of 820 files identical with the switch off, PR #13950.
  - AC-05: Recorded evidence: PR #13950 has an APPROVED review at head 6fc9f9735b (Anthropic, two reviews) and CI Gate SUCCESS on that head; merged to main.
- [lu#13945](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13945) Leave an A1 lesson and return to the same place, preview only. PRs: lu#13957 (merged), lu#13963 (merged).
  - AC-01: site/src/trail-post/place/store.ts (:280, :334); site/e2e/trail-post-place.spec.ts:158-443.
  - AC-02: store.ts:354 clears the record; switch-off and clear cases are in the same spec.
  - AC-03: Storage failure, damaged data and two-tab cases are in the unit and browser tests; pass is recorded.
  - AC-04: The place code only uses localStorage; no fetch or sendBeacon in site/src/trail-post/place (git grep).
  - AC-05: Recorded evidence: PR #13957 has an APPROVED review at head 7483716985 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
  - Note: Follow-up #13963 (8c7c3831d7) is also on main.
- [lu#13951](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13951) Sources search returns Russian-language works without saying so. PRs: lu#13955 (merged).
  - AC-01: scripts/wiki/russian_language_works.yaml; class counts add up to 137,723 passages.
  - AC-02: include_russian option with a notice on the Sources server readers; tests/test_sources_russian_exclusion.py:301-678.
  - AC-03: Recorded evidence: 10,202 of 10,202 passages kept in PR #13955; covered in the same test file.
  - AC-04: Notice in scripts/wiki/sources_db.py:112, added to results at :4383, :4397 and :5508.
  - AC-05: Recorded evidence: PR #13955 has an APPROVED review at head 9f2bd56867 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
  - Note: Review leftovers F1-F4 were fixed in #13958.
- [lu#13958](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13958) Sources: sort the last Russian and Ukrainian passages into the right place. PRs: lu#13960 (merged), lu#13964 (merged).
  - AC-01: 1,956 judged = 449 excluded + 1,487 kept + 20 unsure; list in scripts/wiki/russian_language_works.yaml (7a4032a30b).
  - AC-02: tests/test_sources_russian_exclusion.py:737 and :785 (33759eca9c).
  - AC-03: Recorded evidence: PR #13964 has an APPROVED review at head e5fa47b5e5 (Anthropic) and CI Gate SUCCESS on that head; merged to main. #13960 likewise.
  - Note: The 20 unsure passages stay visible by documented choice. Known limit in the PR: 39 anthology passages.
- [lu#13965](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13965) A1 dialogues: a play button on every line. PRs: lu#13968 (merged).
  - AC-01: audio_ref in the lesson-draft schemas; site DialogueBox.tsx:107-377. Browser proof is recorded.
  - AC-02: Playback control in DialogueBox.tsx (5737fc38f4); browser proof is recorded.
  - AC-03: scripts/build/fresh/assemble.py:2836 raises the errors; tests/build/test_fresh_assemble.py:3533 and :3718.
  - AC-04: assemble.py:2806 dialogue_lines_without_audio; test at tests/build/test_fresh_assemble.py:3793.
  - AC-05: Recorded evidence in PR #13968; buttons render only when audio_ref is set.
  - AC-06: Recorded evidence: PR #13968 has an APPROVED review at head 874bffd294 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
  - Note: Left over in the closing comment: contrast and focus rings in dark mode.
- [lu#13966](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13966) A1 trial: one switch for the four approved rule changes. PRs: lu#13969 (merged).
  - AC-01: scripts/build/fresh/a1_trial.yaml (expires_at a1-lesson-8-review); tests/build/test_fresh_a1_trial.py:199 and :222.
  - AC-02: scripts/build/fresh/a1_trial.py; cases in tests/build/test_fresh_a1_trial.py from :122.
  - AC-03: Stop codes at a1_trial.py:39-57, tested at test_fresh_a1_trial.py:505, :533, :618 and :1144.
  - AC-04: tests/build/test_fresh_a1_trial.py:739.
  - AC-05: tests/build/test_fresh_a1_trial.py:1207 and :1316.
  - AC-06: Recorded evidence: PR #13969 has an APPROVED review at head cc251c8da1 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
  - Note: The switch is still on main, but the two trial lesson plans it names were removed on purpose by befe9554f7 (plan v5), so nothing uses it now.
- [lu#13975](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13975) A1 order file follows plan 4.1, with the histories the two trial lessons need. PRs: lu#13980 (merged).
  - AC-01 **NOT MET** Order file lists the 65 lessons of plan 4.1, checked by a test: Superseded: 65 unique positions at c1e6c92614 (checked with git); the file was removed on purpose by befe9554f7 (#14113, A1 plan v5), which has 64 lessons.
  - AC-02 **NOT MET** Known letters and words before lessons 1-13 readable, with word marks: Superseded: histories were in the same order file at c1e6c92614. befe9554f7 replaced it; scripts/curriculum/arc/a1.py now reads the word marks from plan v5.
  - AC-03: Published landing data still has 55 positions (site/src/data/arc-a1.json, test_real_arc_generates_55_positions).
  - AC-04: Recorded evidence: PR #13980 has an APPROVED review at head bc500dd645 (Anthropic, two reviews) and CI Gate SUCCESS on that head; merged to main.
  - Note: No work remains: delivered as asked, then replaced by the approved A1 plan v5.
- [lu#13982](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13982) Plans of the two A1 trial lessons: the opener and the family lesson. PRs: lu#13985 (merged).
  - AC-01 **NOT MET** Each plan fixes outcome, task, help and inventory; steps left to writer: Superseded: both plans landed at 6ca4d8f9e2 and were removed on purpose by befe9554f7 (#14113, A1 plan v5).
  - AC-02: Recorded evidence at the merge: strict validation and Ukrainian review in PR #13985. Plans later removed with befe9554f7.
  - AC-03: Recorded evidence at the merge in PR #13985. Plans later removed with befe9554f7.
  - AC-04: Recorded evidence at the merge: evidence packs and Ukrainian review in PR #13985.
  - AC-05: Recorded evidence at the merge: review of PR #13985.
  - AC-06: Recorded evidence: PR #13985 has an APPROVED review at head 9cbef987f0 (OpenAI) and CI Gate SUCCESS on that head; merged to main.
  - Note: No work remains here: the two plans were delivered and then retired with plan 4.1. Writing the lessons was #13989.
- [lu#13983](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13983) A1 trial: plan checks read the new histories and leave the published page alone. PRs: lu#13984 (merged).
  - AC-01: cumulative_arc_history in scripts/curriculum/validate/cross.py:163; tests/build/test_fresh_a1_trial.py:897.
  - AC-02: tests/build/test_fresh_a1_trial.py:885.
  - AC-03: tests/build/test_build_arc_landing.py:140; guard in build_arc_landing.py:283.
  - AC-04: tests/build/test_fresh_a1_trial.py:897 also checks that a lesson outside the trial still fails.
  - AC-05: Recorded evidence: PR #13984 has an APPROVED review at head 10325738ff (Google) and CI Gate SUCCESS on that head; merged to main.
- [lu#13990](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13990) PocketBase dev image: 7 new high findings fail the image scan on every pull request. PRs: lu#13991 (merged).
  - AC-01: Recorded evidence: table in the body of PR #13991.
  - AC-02: pocketbase/Dockerfile uses alpine:3.25.1 by digest. BusyBox pins came back on purpose for a newer CVE in 1ab4cd5986 (#14065).
  - AC-03: pocketbase/.trivyignore.yaml has an empty vulnerabilities list.
  - AC-04: Recorded evidence: PR #13991 has an APPROVED review at head c0db0008d7 (Google) and CI Gate SUCCESS on that head; merged to main.
- [lu#13992](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13992) A1 trial lessons: no tab and no printed task shows an answer before the first try. PRs: lu#13993 (merged).
  - AC-01: closing_reading in listening.py and held-out recordings in assemble.py:1974, :2567 and :2618.
  - AC-02: tests/build/test_fresh_a1_trial.py:798-852.
  - AC-03: Check in the plan validator (7ef1fd696a), tested in tests/build/test_fresh_recap_contract.py.
  - AC-04: docs/epics/fresh-build-a1-adapt-mode.md:80-82.
  - AC-05: Recorded evidence in PR #13993; byte-identity tests at test_fresh_a1_trial.py:1207 and :1316.
  - AC-06: Recorded evidence: PR #13993 has an APPROVED review at head 7b0fa1d37f (Google) and CI Gate SUCCESS on that head; merged to main.
- [lu#13994](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13994) A1 lessons: one tag with several forms prints and checks the wrong one (нього for його). PRs: lu#13995 (merged).
  - AC-01: scripts/curriculum/evidence/word_records.py:51 form_for_tag, used in assemble.py:1315 and :2493 and preflight.py:392 and :474.
  - AC-02: tests/build/test_fresh_preflight.py:688.
  - AC-03: tests/build/test_fresh_assemble.py:1501 and tests/curriculum/evidence/test_word_records.py.
  - AC-04: Recorded evidence: audit list in PR #13995.
  - AC-05: Recorded evidence: PR #13995 has an APPROVED review at head ce6cb21fbb (OpenAI) and CI Gate SUCCESS on that head; merged to main.
- [lu#14024](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14024) [atlas] Do not show Ukrainian word descriptions without a named source (17,933 published articles). PRs: lu#14026 (merged).
  - AC-01: site/src/lib/lexicon/unsourced-description.ts, used by the entry data sources, full index, practice and search data.
  - AC-02: Recorded evidence: PR #14026 table, 17,900 entries to 0 and 388,711 search rows to 0.
  - AC-03: Recorded evidence: phone and desktop checks in PR #14026.
  - AC-04: Recorded counts: daily 0 of 300, practice 956 withheld; practice and pasted-text code use the shared filter.
  - AC-05: Recorded evidence: live check in the closing comment after Pages run 50066417077.
  - Note: PR #14026 approved at 1cfe47eee8 (Google), CI Gate green.
- [lu#14028](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14028) Ukrainian data: one order of the sources, an overview of our data, and a way to treat a reported error. PRs: lu#14031 (merged), lu#14033 (merged), lu#14035 (merged), lu#14036 (merged), lu#14038 (merged), lu#14030 (merged), lu#14034 (merged).
  - AC-01: Facet table in agents_extensions/shared/rules/ukrainian-linguistics.md:18-26; same order in the memory page, the other rule pages and the server hints (git grep).
  - AC-02: docs/atlas/ukrainian-data-overview.md:112 and :183 name the command (scripts.audit.ukrainian_data_overview).
  - AC-03: docs/atlas/source-error-corrections.md, with a real incident (брат, син, раз).
  - Note: docs/atlas/word-cards/schema.md:98 still seeds card senses from SUM-20 first. That is the card build design (order marked as an open decision), not guidance, so not counted as a gap.
- [lu#14053](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14053) Publish lab proofs whose cluster addresses come byte-identical from a public hosted run. PRs: lu#14069 (merged).
  - AC-01: scripts/audit/lint_opsec_leaks.py:345 _verify_lab_stream. Recorded replay on the held seed: 99 findings became 98.
  - AC-02: tests/test_opsec_linter.py (177371e17a): altered or partial stream, address outside, other or private repository, missing or expired artifact.
  - AC-03: Recorded evidence: PR #14069 has an APPROVED review at head d9bc6980a4 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
  - Note: The other 12 texts of the held seed stay refused; their handling was left to the KubeDojo lane, as the corrected AC-01 says.
- [lu#14057](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14057) Biographies: public Trail Post section, Danylo first, old pages removed. PRs: lu#14059 (merged).
  - AC-01: site/src/pages/bio/index.astro uses TrailPostShell. Recorded comparison: 485 files outside the section match.
  - AC-02: Entry is content under site/src/data/bio/entries/danylo-romanovych; browser tests in site/e2e/trail-post-bio.spec.ts. Inspection is recorded.
  - AC-03: site/src/trail-post/bio/build-fixture.mjs builds a second entry for the browser tests; eight people are now published as content entries.
  - AC-04: site/src/trail-post/bio/catalog.ts:42 skips unpublished entries; leak tests at trail-post-bio.spec.ts:83 and :127.
  - AC-05 **NOT MET** Timeline shows every listed person with years and source: Moved to open #13931, as the closing comment says. Code and 395 dated rows are on main, but timeline.json has published: false, so /bio/ shows no timeline.
  - AC-06: site/src/data/bio/retired.mjs and site/astro.config.mjs:52 redirect all five; test at trail-post-bio.spec.ts:32.
  - AC-07: Test at trail-post-bio.spec.ts:28 forbids embedded images. Recorded size checks for the WebP files.
  - Note: Loose end: the acceptance list of #13931 has no line for switching the timeline on, so it could be forgotten.
- [lu#14064](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14064) Restore the PocketBase image security gate with fixed Alpine BusyBox packages. PRs: lu#14065 (merged).
  - AC-01: Recorded evidence in PR #14065.
  - AC-02: pocketbase/Dockerfile adds busybox, busybox-binsh and ssl_client at 1.38.0-r12 or newer and keeps the base digest (1ab4cd5986).
  - AC-03: Recorded evidence: merge-group run 50248831439 green; APPROVED at b4e432b861 (Google).
  - AC-04: The commit changes only the Dockerfile and its README; .trivyignore.yaml is still empty.
- [lu#14084](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14084) Document how the history lessons and biographies were made, 2025 to now. PRs: lu#14086 (merged).
  - AC-01: docs/bio-epic/how-history-and-biographies-were-made.md:18-117, history first, biographies later.
  - AC-02: Same page: "Short Version" at :11, process from :120; the snapshot date is now 2026-12-19 after an update.
  - AC-03: All 31 cited commits resolve on main (git cat-file -e); no private path or address found in the page.
  - AC-04: Recorded evidence: PR #14086 has an APPROVED review at head 939140ace6 (Anthropic) and CI Gate SUCCESS on that head; merged to main.
- [lu#14114](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14114) Store the raw ULIF page cache compressed (12 GB to about 1.2 GB). PRs: lu#14115 (merged).
  - AC-01: scripts/lexicon/ulif_raw_cache.py:117 decode_body; tests/test_migrate_ulif_raw.py:301. Recorded sample: 2,852 rows identical.
  - AC-02: scripts/lexicon/tools/migrate_ulif_raw.py; tests/test_migrate_ulif_raw.py:333 and :357.
  - AC-03: ulif_raw_cache.py:94-134 raises on hash, id or missing dictionary; test at test_migrate_ulif_raw.py:381.
  - AC-04: Recorded evidence: offline commands in the body of PR #14115, tried on the sample.
  - Note: The outcome (12 GB saved on the live store) needs the live swap, which the issue leaves as a separate step. No record of that swap and no issue tracking it was seen in this batch.
- [lu#14136](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14136) [epics] Product compatibility for machinery Sonnet retirement (machinery #2643 / PR #3097). PRs: lu#14137 (merged), machinery#3097 (merged).
  - AC-01: No SONNET_5_5 import is left in tests (git grep). Recorded runs with both wheels in PR #14137, with a stated exception for two Haiku cases.
  - AC-02: start-claude-cto.sh:27 and agents_extensions/shared/settings.json:985 use claude-opus-5-5; asserted in tests/test_launcher_interactive_scope.py:78.
  - AC-03: Merged as 059cfb9fe5 after APPROVED at c4c17ed0ea; machinery#3097 (d7a599ab) pins that commit in product-consumer.pin.
  - Note: Outside this scope: scripts/audit/russianism_eval.py:35 still lists claude-sonnet-5-5 in its default model list.
- [lu#14203](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14203) [epics] Product compatibility for machinery 5.6 routing (machinery #3160 / PR #3161). PRs: lu#14205 (merged).
  - AC-01: No literal Claude key into REVIEW_CANDIDATES is left; scripts/audit/llm_reviewer_dispatch.py:54 reads the catalog role. Runs with both wheels are recorded.
  - AC-02: 45ccad51f6 touches no wrapper, launcher or settings file; start-claude-cto.sh:27 still uses claude-opus-5-5.
  - AC-03: Recorded evidence: PR #14205 has an APPROVED review at head 56e8f0cf62 (Google) and CI Gate SUCCESS on that head; merged to main.
  - Note: Recorded leftover: the frozen Ukrainian evaluation protocol keeps its 5.5 seat until it is frozen again. The machinery change it serves (machinery#3161, also #3175) is still open.

### machinery-infra (107, private repository: numbers only)

| Issue | MET | NOT MET | UNKNOWN | Action |
| --- | ---: | ---: | ---: | --- |
| [infra#902](https://github.com/agentic-machinery/machinery-infra/issues/902) | 6 | 0 | 0 | none (closing was right) |
| [infra#1033](https://github.com/agentic-machinery/machinery-infra/issues/1033) | 5 | 0 | 0 | none (closing was right) |
| [infra#1047](https://github.com/agentic-machinery/machinery-infra/issues/1047) | 2 | 1 | 0 | none (closing was right) |
| [infra#1309](https://github.com/agentic-machinery/machinery-infra/issues/1309) | 3 | 0 | 0 | none (closing was right) |
| [infra#1557](https://github.com/agentic-machinery/machinery-infra/issues/1557) | 3 | 0 | 0 | none (closing was right) |
| [infra#1573](https://github.com/agentic-machinery/machinery-infra/issues/1573) | 3 | 0 | 0 | none (closing was right) |
| [infra#1588](https://github.com/agentic-machinery/machinery-infra/issues/1588) | 2 | 0 | 0 | none (closing was right) |
| [infra#1619](https://github.com/agentic-machinery/machinery-infra/issues/1619) | 2 | 0 | 0 | none (closing was right) |
| [infra#1661](https://github.com/agentic-machinery/machinery-infra/issues/1661) | 5 | 0 | 0 | none (closing was right) |
| [infra#1672](https://github.com/agentic-machinery/machinery-infra/issues/1672) | 2 | 0 | 0 | none (closing was right) |
| [infra#1703](https://github.com/agentic-machinery/machinery-infra/issues/1703) | 2 | 0 | 0 | none (closing was right) |
| [infra#1707](https://github.com/agentic-machinery/machinery-infra/issues/1707) | 2 | 0 | 0 | none (closing was right) |
| [infra#1716](https://github.com/agentic-machinery/machinery-infra/issues/1716) | 2 | 0 | 0 | none (closing was right) |
| [infra#1724](https://github.com/agentic-machinery/machinery-infra/issues/1724) | 2 | 0 | 0 | none (closing was right) |
| [infra#1727](https://github.com/agentic-machinery/machinery-infra/issues/1727) | 2 | 0 | 0 | none (closing was right) |
| [infra#1730](https://github.com/agentic-machinery/machinery-infra/issues/1730) | 2 | 0 | 0 | none (closing was right) |
| [infra#1732](https://github.com/agentic-machinery/machinery-infra/issues/1732) | 2 | 0 | 0 | none (closing was right) |
| [infra#1734](https://github.com/agentic-machinery/machinery-infra/issues/1734) | 2 | 0 | 0 | none (closing was right) |
| [infra#1737](https://github.com/agentic-machinery/machinery-infra/issues/1737) | 2 | 0 | 0 | none (closing was right) |
| [infra#1738](https://github.com/agentic-machinery/machinery-infra/issues/1738) | 2 | 0 | 0 | none (closing was right) |
| [infra#1741](https://github.com/agentic-machinery/machinery-infra/issues/1741) | 2 | 0 | 0 | none (closing was right) |
| [infra#1743](https://github.com/agentic-machinery/machinery-infra/issues/1743) | 2 | 0 | 0 | none (closing was right) |
| [infra#1745](https://github.com/agentic-machinery/machinery-infra/issues/1745) | 2 | 0 | 0 | none (closing was right) |
| [infra#1747](https://github.com/agentic-machinery/machinery-infra/issues/1747) | 2 | 0 | 0 | none (closing was right) |
| [infra#1748](https://github.com/agentic-machinery/machinery-infra/issues/1748) | 2 | 0 | 0 | none (closing was right) |
| [infra#1751](https://github.com/agentic-machinery/machinery-infra/issues/1751) | 4 | 0 | 0 | none (closing was right) |
| [infra#1753](https://github.com/agentic-machinery/machinery-infra/issues/1753) | 3 | 0 | 0 | none (closing was right) |
| [infra#1759](https://github.com/agentic-machinery/machinery-infra/issues/1759) | 2 | 0 | 0 | none (closing was right) |
| [infra#1765](https://github.com/agentic-machinery/machinery-infra/issues/1765) | 3 | 0 | 0 | none (closing was right) |
| [infra#1767](https://github.com/agentic-machinery/machinery-infra/issues/1767) | 2 | 0 | 0 | none (closing was right) |
| [infra#1770](https://github.com/agentic-machinery/machinery-infra/issues/1770) | 2 | 0 | 0 | none (closing was right) |
| [infra#1771](https://github.com/agentic-machinery/machinery-infra/issues/1771) | 2 | 0 | 0 | none (closing was right) |
| [infra#1775](https://github.com/agentic-machinery/machinery-infra/issues/1775) | 3 | 0 | 0 | none (closing was right) |
| [infra#1781](https://github.com/agentic-machinery/machinery-infra/issues/1781) | 2 | 0 | 0 | none (closing was right) |
| [infra#1782](https://github.com/agentic-machinery/machinery-infra/issues/1782) | 3 | 0 | 0 | none (closing was right) |
| [infra#1792](https://github.com/agentic-machinery/machinery-infra/issues/1792) | 3 | 0 | 0 | none (closing was right) |
| [infra#1796](https://github.com/agentic-machinery/machinery-infra/issues/1796) | 2 | 0 | 0 | none (closing was right) |
| [infra#1799](https://github.com/agentic-machinery/machinery-infra/issues/1799) | 2 | 0 | 0 | none (closing was right) |
| [infra#1808](https://github.com/agentic-machinery/machinery-infra/issues/1808) | 2 | 0 | 0 | none (closing was right) |
| [infra#1811](https://github.com/agentic-machinery/machinery-infra/issues/1811) | 2 | 0 | 0 | none (closing was right) |
| [infra#1816](https://github.com/agentic-machinery/machinery-infra/issues/1816) | 2 | 0 | 0 | none (closing was right) |
| [infra#1817](https://github.com/agentic-machinery/machinery-infra/issues/1817) | 2 | 0 | 0 | none (closing was right) |
| [infra#1820](https://github.com/agentic-machinery/machinery-infra/issues/1820) | 2 | 0 | 0 | none (closing was right) |
| [infra#1822](https://github.com/agentic-machinery/machinery-infra/issues/1822) | 2 | 0 | 0 | none (closing was right) |
| [infra#1824](https://github.com/agentic-machinery/machinery-infra/issues/1824) | 2 | 0 | 0 | none (closing was right) |
| [infra#1825](https://github.com/agentic-machinery/machinery-infra/issues/1825) | 2 | 0 | 0 | none (closing was right) |
| [infra#1829](https://github.com/agentic-machinery/machinery-infra/issues/1829) | 4 | 0 | 0 | none (closing was right) |
| [infra#1831](https://github.com/agentic-machinery/machinery-infra/issues/1831) | 1 | 1 | 0 | none (closing was right) |
| [infra#1834](https://github.com/agentic-machinery/machinery-infra/issues/1834) | 2 | 0 | 0 | none (closing was right) |
| [infra#1839](https://github.com/agentic-machinery/machinery-infra/issues/1839) | 3 | 0 | 0 | none (closing was right) |
| [infra#1841](https://github.com/agentic-machinery/machinery-infra/issues/1841) | 2 | 0 | 0 | none (closing was right) |
| [infra#1844](https://github.com/agentic-machinery/machinery-infra/issues/1844) | 2 | 0 | 0 | none (closing was right) |
| [infra#1845](https://github.com/agentic-machinery/machinery-infra/issues/1845) | 2 | 0 | 0 | none (closing was right) |
| [infra#1851](https://github.com/agentic-machinery/machinery-infra/issues/1851) | 3 | 0 | 0 | none (closing was right) |
| [infra#1854](https://github.com/agentic-machinery/machinery-infra/issues/1854) | 2 | 0 | 0 | none (closing was right) |
| [infra#1856](https://github.com/agentic-machinery/machinery-infra/issues/1856) | 2 | 0 | 0 | none (closing was right) |
| [infra#1860](https://github.com/agentic-machinery/machinery-infra/issues/1860) | 2 | 0 | 0 | none (closing was right) |
| [infra#1863](https://github.com/agentic-machinery/machinery-infra/issues/1863) | 2 | 0 | 0 | none (closing was right) |
| [infra#1865](https://github.com/agentic-machinery/machinery-infra/issues/1865) | 2 | 0 | 0 | none (closing was right) |
| [infra#1870](https://github.com/agentic-machinery/machinery-infra/issues/1870) | 2 | 0 | 0 | none (closing was right) |
| [infra#1873](https://github.com/agentic-machinery/machinery-infra/issues/1873) | 2 | 0 | 0 | none (closing was right) |
| [infra#1874](https://github.com/agentic-machinery/machinery-infra/issues/1874) | 2 | 0 | 0 | none (closing was right) |
| [infra#1884](https://github.com/agentic-machinery/machinery-infra/issues/1884) | 2 | 0 | 0 | none (closing was right) |
| [infra#1890](https://github.com/agentic-machinery/machinery-infra/issues/1890) | 2 | 0 | 0 | none (closing was right) |
| [infra#1893](https://github.com/agentic-machinery/machinery-infra/issues/1893) | 2 | 0 | 0 | none (closing was right) |
| [infra#1896](https://github.com/agentic-machinery/machinery-infra/issues/1896) | 2 | 0 | 0 | none (closing was right) |
| [infra#1903](https://github.com/agentic-machinery/machinery-infra/issues/1903) | 2 | 0 | 0 | none (closing was right) |
| [infra#1914](https://github.com/agentic-machinery/machinery-infra/issues/1914) | 2 | 0 | 0 | none (closing was right) |
| [infra#1916](https://github.com/agentic-machinery/machinery-infra/issues/1916) | 2 | 0 | 0 | none (closing was right) |
| [infra#1918](https://github.com/agentic-machinery/machinery-infra/issues/1918) | 2 | 0 | 0 | none (closing was right) |
| [infra#1944](https://github.com/agentic-machinery/machinery-infra/issues/1944) | 2 | 0 | 0 | none (closing was right) |
| [infra#1961](https://github.com/agentic-machinery/machinery-infra/issues/1961) | 1 | 0 | 0 | none (closing was right) |
| [infra#1968](https://github.com/agentic-machinery/machinery-infra/issues/1968) | 2 | 0 | 0 | none (closing was right) |
| [infra#1982](https://github.com/agentic-machinery/machinery-infra/issues/1982) | 2 | 0 | 0 | none (closing was right) |
| [infra#1988](https://github.com/agentic-machinery/machinery-infra/issues/1988) | 2 | 0 | 0 | none (closing was right) |
| [infra#1997](https://github.com/agentic-machinery/machinery-infra/issues/1997) | 2 | 0 | 0 | none (closing was right) |
| [infra#1999](https://github.com/agentic-machinery/machinery-infra/issues/1999) | 2 | 0 | 0 | none (closing was right) |
| [infra#2001](https://github.com/agentic-machinery/machinery-infra/issues/2001) | 2 | 0 | 0 | none (closing was right) |
| [infra#2014](https://github.com/agentic-machinery/machinery-infra/issues/2014) | 3 | 0 | 0 | none (closing was right) |
| [infra#2044](https://github.com/agentic-machinery/machinery-infra/issues/2044) | 5 | 0 | 0 | none (closing was right) |
| [infra#2053](https://github.com/agentic-machinery/machinery-infra/issues/2053) | 5 | 0 | 0 | none (closing was right) |
| [infra#2057](https://github.com/agentic-machinery/machinery-infra/issues/2057) | 2 | 0 | 0 | none (closing was right) |
| [infra#2061](https://github.com/agentic-machinery/machinery-infra/issues/2061) | 2 | 0 | 0 | none (closing was right) |
| [infra#2072](https://github.com/agentic-machinery/machinery-infra/issues/2072) | 2 | 0 | 0 | none (closing was right) |
| [infra#2077](https://github.com/agentic-machinery/machinery-infra/issues/2077) | 2 | 0 | 0 | none (closing was right) |
| [infra#2079](https://github.com/agentic-machinery/machinery-infra/issues/2079) | 2 | 1 | 0 | none (closing was right) |
| [infra#2088](https://github.com/agentic-machinery/machinery-infra/issues/2088) | 3 | 0 | 0 | none (closing was right) |
| [infra#2093](https://github.com/agentic-machinery/machinery-infra/issues/2093) | 3 | 0 | 0 | none (closing was right) |
| [infra#2099](https://github.com/agentic-machinery/machinery-infra/issues/2099) | 3 | 0 | 0 | none (closing was right) |
| [infra#2100](https://github.com/agentic-machinery/machinery-infra/issues/2100) | 1 | 2 | 0 | none (closing was right) |
| [infra#2105](https://github.com/agentic-machinery/machinery-infra/issues/2105) | 3 | 0 | 0 | none (closing was right) |
| [infra#2111](https://github.com/agentic-machinery/machinery-infra/issues/2111) | 3 | 0 | 0 | none (closing was right) |
| [infra#2117](https://github.com/agentic-machinery/machinery-infra/issues/2117) | 3 | 0 | 0 | none (closing was right) |
| [infra#2119](https://github.com/agentic-machinery/machinery-infra/issues/2119) | 3 | 0 | 0 | none (closing was right) |
| [infra#2121](https://github.com/agentic-machinery/machinery-infra/issues/2121) | 3 | 0 | 0 | none (closing was right) |
| [infra#2122](https://github.com/agentic-machinery/machinery-infra/issues/2122) | 3 | 0 | 0 | none (closing was right) |
| [infra#2125](https://github.com/agentic-machinery/machinery-infra/issues/2125) | 3 | 0 | 0 | none (closing was right) |
| [infra#2126](https://github.com/agentic-machinery/machinery-infra/issues/2126) | 3 | 0 | 0 | none (closing was right) |
| [infra#2129](https://github.com/agentic-machinery/machinery-infra/issues/2129) | 3 | 0 | 0 | none (closing was right) |
| [infra#2136](https://github.com/agentic-machinery/machinery-infra/issues/2136) | 2 | 0 | 0 | none (closing was right) |
| [infra#2156](https://github.com/agentic-machinery/machinery-infra/issues/2156) | 5 | 0 | 0 | none (closing was right) |
| [infra#2169](https://github.com/agentic-machinery/machinery-infra/issues/2169) | 5 | 0 | 0 | none (closing was right) |
| [infra#2214](https://github.com/agentic-machinery/machinery-infra/issues/2214) | 4 | 0 | 0 | none (closing was right) |
| [infra#2220](https://github.com/agentic-machinery/machinery-infra/issues/2220) | 4 | 0 | 0 | none (closing was right) |
| [infra#2246](https://github.com/agentic-machinery/machinery-infra/issues/2246) | 3 | 0 | 0 | none (closing was right) |
| [infra#2255](https://github.com/agentic-machinery/machinery-infra/issues/2255) | 3 | 0 | 0 | none (closing was right) |
| [infra#2283](https://github.com/agentic-machinery/machinery-infra/issues/2283) | 3 | 0 | 0 | none (closing was right) |

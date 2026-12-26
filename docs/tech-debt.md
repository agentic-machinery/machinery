# Technical debt

**Start on 25 December 2026, 12:43 UTC: 416 = 229 tickets and 187 review findings without a ticket.** Card: [M3170](https://github.com/agentic-machinery/machinery/issues/3170). Owner: the debt lead, for the CTO seat.

| Day, 20:00 UTC | Original tickets | Original findings | Original debt left | Tickets finished with proof | Tickets moved | New since the start | Including new |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Start | 229 | 187 | **416** | 0 | 0 | 0 | 416 |
| 25 December | 178 | 26 | **204** | 38 | 13 | 14 | 218 |
| 26 December | 167 | 26 | **193** | 49 | 13 | 40 | 233 |

- **What counts:** something we have that is wrong, half finished, doubled or unused. New lessons, pages and functions are planned work and do not count. On the start day 379 tickets were open in four repositories; 150 of them are planned work, stream roots or this card.
- **Original debt left** counts the same 416 entries every day. On 26 December, 79 M, 21 L, 10 K and 57 I tickets remained. The previous total of 218 included 14 later entries. Of those 218, 207 remain on the list. The 26 additions below bring the combined count to 233.
- **An item leaves the list** when its ticket is closed with proof, or when its open points move into another ticket. A line keeps its number. A fault that keeps coming back leaves after three days without it.
- **Letters:** M is machinery (111 at the start), L is learn-ukrainian (37), K is kube-dojo (22), I is the private repository (59, described only there).
- **Size and risk:** S is one small pull request, M is a few, L needs a plan. Risk is the damage a wrong repair can do.
- **Costs** use the 25 December measurements unless dated otherwise. The digest incident occurred on 26 December.
- **Who** records the last assignment or the next check. “Free” means unassigned at the last count. The debt lead owns follow-up where no worker is named.
- **First priority** stays with incident [M3535](https://github.com/agentic-machinery/machinery/issues/3535). Page history, publication checks, versions and approved pull requests stay with their assigned leads.

## Hurts readers or loses work

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 1 | Finished work is recorded as failed, or its result is not taken over | [M3494](https://github.com/agentic-machinery/machinery/issues/3494) [M3325](https://github.com/agentic-machinery/machinery/issues/3325) [M3167](https://github.com/agentic-machinery/machinery/issues/3167) [M3362](https://github.com/agentic-machinery/machinery/issues/3362) [M2936](https://github.com/agentic-machinery/machinery/issues/2936) [M2948](https://github.com/agentic-machinery/machinery/issues/2948) | 122 results in 4 days, 11 on 25 Dec; 46 of 263 coordinator turns in 7 days recorded without a result; files of 9 of 91 placed runs not copied in 3 days | M, high | `lu_machinery/dispatcher/placement.py`, `lu_machinery/orchestration/orchestrator_control.py` | Debt lead with claude-cto. Verify a failed run for M3362 and seven days of transfers for M2936 after #3546 and #3695. M2948 still needs a safe retry when a review loses its slot. |
| 2 | A finished review or pull request cannot be taken over by the next worker | [M3414](https://github.com/agentic-machinery/machinery/issues/3414) [M2465](https://github.com/agentic-machinery/machinery/issues/2465) [M3319](https://github.com/agentic-machinery/machinery/issues/3319) | one lost evening for four workers on 23 Dec | M, high | `lu_machinery/orchestration/pr_ownership.py`, `lu_machinery/fleet_comms/peer_relay.py` | debt lead to check a live review transfer and a carried approval with claude-cto |
| 4 | The order digest sent too many messages | [M3024](https://github.com/agentic-machinery/machinery/issues/3024) | The first run split 4,177 records into 418 messages | S, high | order digest | claude-cto to verify one scheduled summary after #3758, merged after the cutoff |
| 7 | History of AI, chapters 50 to 52 and 73: claims without support | [K4101](https://github.com/kube-dojo/kube-dojo.github.io/issues/4101) [K4102](https://github.com/kube-dojo/kube-dojo.github.io/issues/4102) | 3 errors repaired and live on 25 Dec; the other flagged claims of chapters 50 to 52 are checked against their sources now | M, low | chapter pages | `cto-debthistory2`; chapter 73 free |
| 8 | Accepted pages still change in review. Biography fixes need a live check | [L14216](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14216) [L14150](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14150) [L14144](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14144) | five rework requests in one week before the rule | S, low | biography procedure | the page workflow ([M2805](https://github.com/agentic-machinery/machinery/issues/2805)) |
| 9 | Deep pages need indexing and old addresses need redirects | [L14131](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14131) [K4770](https://github.com/kube-dojo/kube-dojo.github.io/issues/4770) | three pages to inspect on 27 Dec | S, low | search consoles | claude-cto on 27 Dec for indexing. KubeDojo lead to check redirects and a week of 404s. |
| 10 | Starts are refused for lack of room, or workers die for lack of memory | [M3199](https://github.com/agentic-machinery/machinery/issues/3199) [M2996](https://github.com/agentic-machinery/machinery/issues/2996) [M2960](https://github.com/agentic-machinery/machinery/issues/2960) [M3093](https://github.com/agentic-machinery/machinery/issues/3093) [M2488](https://github.com/agentic-machinery/machinery/issues/2488) | 5,134 of 14,598 starts in 14 days found no free place; 67 on 24 Dec, 26 on 25 Dec. Workers also died for lack of memory: 24 Dec many, 25 Dec one. AGY helper support merged in #3683 | L, high | `lu_machinery/dispatcher/admission.py` | free; count again after three days |

## Comes back every day

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 11 | Reviews are ordered too early or with a missing answer | [M1966](https://github.com/agentic-machinery/machinery/issues/1966) [M1667](https://github.com/agentic-machinery/machinery/issues/1667) [M2772](https://github.com/agentic-machinery/machinery/issues/2772) | 247 refused in 4 days, 18 on 25 Dec; causes: an answer to the last findings is missing, or a check is red that also runs locally; 2.06 rounds per pull request, 49.6% pass the first | M, mid | `lu_machinery/dispatcher/checks.py`, `lu_machinery/dispatcher/review_attempt.py`, worker brief | free |
| 12 | A browser test throws approved pull requests out of the queue | [M2044](https://github.com/agentic-machinery/machinery/issues/2044) [M3485](https://github.com/agentic-machinery/machinery/issues/3485) | 4 of the last 60 queue runs failed; 7.8% enter the queue twice | S, mid | `tests/ops/test_page_browser.py` | debt lead to check three full days on 28 Dec |
| 13 | Workers wait for paths that their order should have named | [M3322](https://github.com/agentic-machinery/machinery/issues/3322) | 391 grants by hand in 4 days, 0 by the rule; only 9 would fit it, so the orders name too few paths | S, mid | start of an order, `lu_machinery/config/path_grants.yaml` | claude-cto |
| 14 | Alerts and incidents stay open without an owner | [M2897](https://github.com/agentic-machinery/machinery/issues/2897) [M3229](https://github.com/agentic-machinery/machinery/issues/3229) | open rows whose cause is over; incidents without an owner | M, mid | `lu_machinery/ops`, alert rules | free |
| 15 | The daily tool version check needs proof of storage | [M3019](https://github.com/agentic-machinery/machinery/issues/3019) | first real run on 25 Dec: 25 entries; OpenCode, the versions of each server and the quoted lines were added on 25 Dec (3576) | S, low | `lu_machinery/intake` | claude-cto to verify the scheduled run and stored results |
| 16 | External helpers miss their wake-up | [M2779](https://github.com/agentic-machinery/machinery/issues/2779) | 4 of the last 6 daily checks failed (23 Dec) | M, mid | `lu_machinery/fleet_comms` | claude-cto to check deployment of #3649 and three daily receipts |

## Requested more than once

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 17 | Account pace: some accounts have no reading, use is steered by hand | [M3192](https://github.com/agentic-machinery/machinery/issues/3192) [M3103](https://github.com/agentic-machinery/machinery/issues/3103) [M3408](https://github.com/agentic-machinery/machinery/issues/3408) [M3160](https://github.com/agentic-machinery/machinery/issues/3160) [M2982](https://github.com/agentic-machinery/machinery/issues/2982) [M2942](https://github.com/agentic-machinery/machinery/issues/2942) [L14210](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14210) | the pace page has gaps | M, mid | `lu_machinery/credits`, `lu_machinery/fleet` | claude-cto to check sign-in alerts and daily use through 4 Jan |
| 18 | Disks fill up and the count of files is incomplete | [M3169](https://github.com/agentic-machinery/machinery/issues/3169) [M3198](https://github.com/agentic-machinery/machinery/issues/3198) [M3095](https://github.com/agentic-machinery/machinery/issues/3095) | disk of the main server 90% at its peak on 25 Dec, 81% after the first cleaning; a dead socket kept the whole scratch folder of finished tasks; the task list took 25 seconds and 2.9 GB, repaired (3572), live with 0.1.152 | M, high | `lu_machinery/hygiene` | `cto-debtdisk`, `cto-debtbatch3` |
| 19 | Second server: parts still run only on the first | [M3193](https://github.com/agentic-machinery/machinery/issues/3193) [M3162](https://github.com/agentic-machinery/machinery/issues/3162) [M2950](https://github.com/agentic-machinery/machinery/issues/2950) | 17 runs lost the second server on 24 Dec; workers could not label findings or message each other | M, high | placement, account routes | debt lead to verify both changes after #3626 and #3632 |
| 20 | Settings are written into the code; a change needs a release | [M3196](https://github.com/agentic-machinery/machinery/issues/3196) [M2798](https://github.com/agentic-machinery/machinery/issues/2798) | 5,294 fixed values in the baseline, 19 of 22 slices open | L, mid | `docs/refactor/slices.md` | free, one slice each |
| 21 | Progress of all projects on one simple page | [M3197](https://github.com/agentic-machinery/machinery/issues/3197) [M2949](https://github.com/agentic-machinery/machinery/issues/2949) [K4958](https://github.com/kube-dojo/kube-dojo.github.io/issues/4958) [M3388](https://github.com/agentic-machinery/machinery/issues/3388) | two KubeDojo pages with different numbers | M, low | Monitor pages | free, after the page workflow ([M2805](https://github.com/agentic-machinery/machinery/issues/2805)) |
| 22 | Coordinator idles, reads its mail late or hands over late | [M3195](https://github.com/agentic-machinery/machinery/issues/3195) [M3179](https://github.com/agentic-machinery/machinery/issues/3179) [M3194](https://github.com/agentic-machinery/machinery/issues/3194) [M3166](https://github.com/agentic-machinery/machinery/issues/3166) | wake-up and hand-off drills not recorded | M, mid | CTO keeper, inbox | pull requests 3543, 3566 and 3595 merged 25 Dec, proof after their release; rest free |
| 23 | Retired models still stand in the catalog | [M2888](https://github.com/agentic-machinery/machinery/issues/2888) [M3082](https://github.com/agentic-machinery/machinery/issues/3082) | one retired route is still offered | S, mid | model catalog | Grok: pull request [M3534](https://github.com/agentic-machinery/machinery/issues/3534); Fable: owner |
| 24 | Helper programs, recipes and old orders only in private notes | [M3539](https://github.com/agentic-machinery/machinery/issues/3539) | 14 programs, 599 orders | M, low | private repository | claude-cto |
| 25 | Open pull requests and old branches without an owner | [M3409](https://github.com/agentic-machinery/machinery/issues/3409) [M3164](https://github.com/agentic-machinery/machinery/issues/3164) | 28 open pull requests, 25 in Learn Ukrainian; KubeDojo and the private repository had no daily removal of old branches | S, mid | branch sweep | `cto-debtbatch3` |

## Slows every task

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 26 | Checks and watchers use the processor that workers need | [M3475](https://github.com/agentic-machinery/machinery/issues/3475) [M3219](https://github.com/agentic-machinery/machinery/issues/3219) [M2866](https://github.com/agentic-machinery/machinery/issues/2866) | one dictionary server per worker, 123 to 441 MB of its own memory each; 31 of 5,677 endings took over 30 minutes in 7 days | M, mid | Sources server, hooks, collector | [M3475](https://github.com/agentic-machinery/machinery/issues/3475): `cto-debtsources`; rest free |
| 27 | Dictionary lookups reopen the store and some pages download too much data | [L14127](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14127) [L13021](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13021) [L8809](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8809) [L14387](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14387) | 383 recorded exceptions; reading paths repaired 20 Dec (L14126); smaller files wait for a decision | M, mid | Sources server | claude-cto to recheck L14387 after publication. Only 39 of 42 public pages were below 1.5 MB. |
| 28 | A release still needs hands | [M3191](https://github.com/agentic-machinery/machinery/issues/3191) [M3066](https://github.com/agentic-machinery/machinery/issues/3066) | 8 releases in 4 days | M, high | `lu_machinery/release_*.py` | infra lead to verify two consecutive scheduled releases after #3589 and #3596 |
| 29 | Frozen lint and type findings | M3170 | ruff 2,191, mypy 1,311, fixed waits 52 (75 in the morning), dates 6 (24) | L, low | `lu_machinery/lint/*_baseline.json` | free, one kind each |
| 30 | Rules live in prose instead of checks | [M3173](https://github.com/agentic-machinery/machinery/issues/3173) [M3220](https://github.com/agentic-machinery/machinery/issues/3220) [M3221](https://github.com/agentic-machinery/machinery/issues/3221) [M3335](https://github.com/agentic-machinery/machinery/issues/3335) [M2764](https://github.com/agentic-machinery/machinery/issues/2764) [M2935](https://github.com/agentic-machinery/machinery/issues/2935) | 22 decisions past their date (23 Dec) | M, mid | rules, skills | free, after the documents plan ([L14138](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14138)) |
| 31 | Checks that run by hand: Ukrainian text, stress, second reviewer | [L14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219) [L13883](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13883) [L13466](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13466) [L13881](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13881) | stress check 1 of 7 steps done; KubeDojo checks merged in #5004 and #5019 | M, mid | CI, Sources | [L14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219): `cto-debtseriescheck2`; rest free |
| 32 | KubeDojo: lesson requests collide, no queue | [K4737](https://github.com/kube-dojo/kube-dojo.github.io/issues/4737) [K4699](https://github.com/kube-dojo/kube-dojo.github.io/issues/4699) | collisions ended 23 Dec: 35 lesson pull requests since, one merge of `main`; no queue yet | M, mid | workflows, source receipts | [K4162](https://github.com/kube-dojo/kube-dojo.github.io/issues/4162) finished (5005); rest free |

## The rest

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 33 | Tools and pages nobody opens | [M3334](https://github.com/agentic-machinery/machinery/issues/3334) [M3081](https://github.com/agentic-machinery/machinery/issues/3081) [M3073](https://github.com/agentic-machinery/machinery/issues/3073) | 67 of 183 addresses removed; ten names stay, each with a reason | M, mid | Monitor, `lu_machinery` | unused names removed 25 Dec; rest free |
| 34 | Telemetry has holes | [M3111](https://github.com/agentic-machinery/machinery/issues/3111) [M3021](https://github.com/agentic-machinery/machinery/issues/3021) [M3022](https://github.com/agentic-machinery/machinery/issues/3022) [M3014](https://github.com/agentic-machinery/machinery/issues/3014) | 55.9% of merged pull requests have complete stage times; M3111 records the live report on 25 Dec and still needs the eight unknown outcomes explained | M, low | `lu_machinery/telemetry` | free |
| 35 | Pages that do not prove their numbers | [M2641](https://github.com/agentic-machinery/machinery/issues/2641) [K4735](https://github.com/kube-dojo/kube-dojo.github.io/issues/4735) | not measured | M, low | Monitor, site checks | [K3967](https://github.com/kube-dojo/kube-dojo.github.io/issues/3967) finished (5003); rest free |
| 36 | Limits of the write guard and worker rooms | [M2506](https://github.com/agentic-machinery/machinery/issues/2506) [M3207](https://github.com/agentic-machinery/machinery/issues/3207) [M2411](https://github.com/agentic-machinery/machinery/issues/2411) [M3089](https://github.com/agentic-machinery/machinery/issues/3089) | three designs ended unmerged | L, high | guards | needs an approved design first |
| 37 | Small repairs with one step left | [M2883](https://github.com/agentic-machinery/machinery/issues/2883) [M2500](https://github.com/agentic-machinery/machinery/issues/2500) [M2928](https://github.com/agentic-machinery/machinery/issues/2928) [M3410](https://github.com/agentic-machinery/machinery/issues/3410) [M2775](https://github.com/agentic-machinery/machinery/issues/2775) | one step each, see ticket | S, low | see ticket | free, in bundles |
| 38 | Old plans, scripts and rules to remove | [L13929](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13929) [L12880](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12880) | 550 old plan files | S, mid | `plans/`, renderer | after the documents plan ([L14138](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14138)) |
| 39 | Sources and rights records | [L8999](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8999) [L9471](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9471) [L13285](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13285) | five programs without contact data | S, low | collectors | free |
| 40 | Practice checks and the old A2 course | [L12272](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12272) | Seven merged changes cover the 21 activity files in held [PR 14645](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14645) | M, low | practice, A2 | claude-cto to compare the 55 fixes with the merged changes before deciding the hold |
| 41 | Leftovers and decisions in lists | [L14207](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14207) [L13742](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13742) [K4736](https://github.com/kube-dojo/kube-dojo.github.io/issues/4736) [K2274](https://github.com/kube-dojo/kube-dojo.github.io/issues/2274) [K2288](https://github.com/kube-dojo/kube-dojo.github.io/issues/2288) | 8 and 3 old findings; 40 old labels | S, low | see ticket | [L13922](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13922) finished, two small leftovers below; rest free |

## Review findings without a ticket

Reviews of 11 to 25 December marked these "carried, ticket pending", and no ticket followed. Each is checked against `main`: repaired ones leave, real ones are fixed in bundles or get a line above.

| Repository | Findings | Where most of them are |
| --- | ---: | --- |
| M | 12 | Monitor pages, failure counts, review and release tools, runbooks |
| I | 7 | described there |
| L | 4 | page checks, source filters, reading state |
| K | 3 | lab texts, page checks |

## Found since the start

The 26 December count adds nine defects from open tickets and 17 findings marked “carried, ticket pending” in the bodies of 266 pull requests merged between the cutoffs. Each defect counts once across its repair tickets. The review of M3724 led to M3727, counted only as a ticket. The debt lead tracks the checks below with claude-cto.

| Entries | What | Who |
| ---: | --- | --- |
| 2 | Finding labels and messages from placed workers | debt lead to verify both changes after #3626 and #3632 |
| 3 | A cancelled task cannot be started again with one command; a name used again can inherit an old stop order; a worker could not start a read-only helper | debt lead to check the helper after #3683 and both restart cases |
| 1 | Old message cleanup blocked delivery | debt lead to verify scheduled cleanup after #3613 |
| 2 | Learn Ukrainian: some programs do not name the project's Python; nobody reads the size report of the site before the limit is reached | free |
| 6 | Small review notes: machinery 3552, 3565, 3582; Learn Ukrainian 14581, 14584; private 2421 | debt lead |
| 9 | 26 Dec. Lost traces, false alerts, blocked publication and slow starts (M3688, M3727, M3733, M3759). Exercises and checkout timeouts (L14692 including L14731, L14702 including L14732, L14744). Lesson commands (K5020). I2456. | Existing ticket owners. Check M3759 and L14744 over three days. |
| 17 | 26 Dec. Review findings in M3619 (2), M3639, M3648, M3754 (2), L14585, L14740, L14745, K5008, K5015, K5021, K5033 and four private findings. | claude-cto and debt lead to check against main |

**The 11 closed tickets** were [M2914](https://github.com/agentic-machinery/machinery/issues/2914), [M3003](https://github.com/agentic-machinery/machinery/issues/3003), [M3098](https://github.com/agentic-machinery/machinery/issues/3098), [M3222](https://github.com/agentic-machinery/machinery/issues/3222), [M3321](https://github.com/agentic-machinery/machinery/issues/3321), [M3323](https://github.com/agentic-machinery/machinery/issues/3323), [M3481](https://github.com/agentic-machinery/machinery/issues/3481), [L13291](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13291), [L13628](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13628), [L13923](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13923), [K4882](https://github.com/kube-dojo/kube-dojo.github.io/issues/4882).

## Private repository

| Part | Tickets |
| --- | --- |
| A | I971 I973 I974 I975 I951 I1182 I695 I1649 I1650 I1660 I2141 I2189 I2278 I1637 I2217 I1790 I1800 I1937 I1725 I1558 I1559 I416 I778 |
| B | I2344 I2275 I1763 I1960 I2069 I2148 I2149 I1562 I1563 I1564 I2138 I2139 I2046 I1866 I2035 |
| C | I2306 I2357 I2157 I1652 I2292 I2354 I2293 I2194 I1930 I1858 I720 I2143 I2364 |
| Awaiting proof | I2392 I2386 I2313 I2277 I2266 I1639 |

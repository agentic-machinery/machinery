# Technical debt

**Start on 25 December 2026, 12:43 UTC: 416 = 229 tickets and 187 review findings without a ticket.** Card: [M3170](https://github.com/agentic-machinery/machinery/issues/3170). Owner: the debt lead, for the CTO seat.

| Day, 20:00 UTC | Tickets | Findings | Number | New since the start |
| --- | ---: | ---: | ---: | ---: |
| Start | 229 | 187 | **416** | 0 |
| 25 December, so far | 225 | 187 | **412** | 0 |

- **What counts:** something we have that is wrong, half finished, doubled or unused. New lessons, pages and functions are planned work and do not count. On the start day 379 tickets were open in four repositories; 150 of them are planned work, stream roots or this card.
- **The number can only go down.** The tickets and findings of the start day are fixed. Debt found later gets a line and is counted under "New since the start".
- **An item leaves the list** when its ticket is closed with proof. A fault that keeps coming back leaves after three days without it.
- **Letters:** M is machinery (111 at the start), L is learn-ukrainian (37), K is kube-dojo (22), I is the private repository (59, described only there).
- **Size and risk:** S is one small pull request, M is a few, L needs a plan. Risk is the damage a wrong repair can do.
- **Costs** were measured on 25 December, over the days named. Paths in `dispatcher/` and `fleet_comms` are under `lu_machinery/`.
- **Work of today's priority plan goes first:** incident [M3535](https://github.com/agentic-machinery/machinery/issues/3535). No repair here touches its files.

## Hurts readers or loses work

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 1 | Finished work is recorded as failed, or its result is not taken over | [M3494](https://github.com/agentic-machinery/machinery/issues/3494) [M3325](https://github.com/agentic-machinery/machinery/issues/3325) [M3167](https://github.com/agentic-machinery/machinery/issues/3167) [M3362](https://github.com/agentic-machinery/machinery/issues/3362) [M2936](https://github.com/agentic-machinery/machinery/issues/2936) [M2948](https://github.com/agentic-machinery/machinery/issues/2948) | 122 results in 4 days, 11 on 25 Dec; 46 of 263 coordinator turns in 7 days recorded without a result; files of 9 of 91 placed runs not copied in 3 days | M, high | `dispatcher/placement.py`, `dispatcher/orchestrator.py` | free |
| 2 | A finished review or pull request cannot be taken over by the next worker | [M3414](https://github.com/agentic-machinery/machinery/issues/3414) [M2465](https://github.com/agentic-machinery/machinery/issues/2465) | one lost evening for four workers on 23 Dec | M, high | `dispatcher/custody`, relay | free |
| 3 | A release that is installed stops the pushes of running workers | [M3370](https://github.com/agentic-machinery/machinery/issues/3370) [M3481](https://github.com/agentic-machinery/machinery/issues/3481) | 5 of 14 running workers on 24 Dec; 8 releases in 4 days | S, high | `.githooks/pre_push_gate.py` | free |
| 4 | Owner orders: two findings open before the next release | [M3024](https://github.com/agentic-machinery/machinery/issues/3024) | 599 of 790 open orders name no ticket | S, high | `fleet_comms`, driver state | cto-debtorders |
| 5 | Word pages show wrong data: six records, one synonym pair, broken stress and meanings | [L10181](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10181) [L9332](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9332) [L8579](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8579) | six wrong records and one wrong pair public | M, mid | Atlas builders | free, needs the Atlas lane |
| 6 | The public dictionary and the practice deck are older than `main` | [L12596](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12596) [L10672](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10672) [L11361](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11361) [L9000](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9000) | 340 articles missing; deck from 28 Oct | M, mid | Atlas release | owner: approve the upload |
| 7 | History of AI, chapters 50 to 52 and 73: claims without support | [K4101](https://github.com/kube-dojo/kube-dojo.github.io/issues/4101) [K4102](https://github.com/kube-dojo/kube-dojo.github.io/issues/4102) | 3 confirmed errors, 15 unsettled claims public | M, low | chapter pages | free |
| 8 | Accepted pages are still changed by review rounds | [L14216](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14216) [L14150](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14150) | five rework requests in one week before the rule | S, low | biography procedure | waits for the documents plan |
| 9 | Search engines do not know our deeper pages | [L14131](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14131) | three pages to inspect on 27 Dec | S, low | search consoles | claude-cto, 27 Dec |

## Comes back every day

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 10 | Starts are refused for lack of room and tried again | [M3199](https://github.com/agentic-machinery/machinery/issues/3199) [M2996](https://github.com/agentic-machinery/machinery/issues/2996) [M2960](https://github.com/agentic-machinery/machinery/issues/2960) [M3093](https://github.com/agentic-machinery/machinery/issues/3093) [M2488](https://github.com/agentic-machinery/machinery/issues/2488) [M2984](https://github.com/agentic-machinery/machinery/issues/2984) [M3171](https://github.com/agentic-machinery/machinery/issues/3171) | 1,292 in 4 days, 26 on 25 Dec, 9 of them on an occupied coordinator lock | L, high | `dispatcher/admission` | free; count again after three days |
| 11 | Reviews are ordered too early or with a missing answer | [M3200](https://github.com/agentic-machinery/machinery/issues/3200) [M1966](https://github.com/agentic-machinery/machinery/issues/1966) [M1667](https://github.com/agentic-machinery/machinery/issues/1667) [M2772](https://github.com/agentic-machinery/machinery/issues/2772) | 247 refused in 4 days, 18 on 25 Dec; 2.06 rounds per pull request, 49.6% pass the first | M, mid | `dispatcher/review_*`, worker brief | free |
| 12 | A browser test throws approved pull requests out of the queue | [M2044](https://github.com/agentic-machinery/machinery/issues/2044) [M3485](https://github.com/agentic-machinery/machinery/issues/3485) | 4 of the last 60 queue runs failed; 7.8% enter the queue twice | S, mid | `tests/monitor` | cto-debtbrowser |
| 13 | Workers wait for harmless extra paths | [M3322](https://github.com/agentic-machinery/machinery/issues/3322) | 359 grants by hand in 4 days, 0 by the rule | S, high | `dispatcher/write_boundary.py:141` | free |
| 14 | Alerts and incidents stay open without an owner | [M3424](https://github.com/agentic-machinery/machinery/issues/3424) [M2897](https://github.com/agentic-machinery/machinery/issues/2897) [M3229](https://github.com/agentic-machinery/machinery/issues/3229) | open rows whose cause is over; incidents without an owner | M, mid | `lu_machinery/ops`, alert rules | free |
| 15 | The watch for new tool versions stores nothing | [M3019](https://github.com/agentic-machinery/machinery/issues/3019) [M2943](https://github.com/agentic-machinery/machinery/issues/2943) | 0 entries in 7 days | S, low | `lu_machinery/news` | free |
| 16 | External helpers miss their wake-up | [M2779](https://github.com/agentic-machinery/machinery/issues/2779) | 4 of the last 6 daily checks failed (23 Dec) | M, mid | `fleet_comms` | free |

## Requested more than once

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 17 | Account pace: some accounts have no reading, use is steered by hand | [M3192](https://github.com/agentic-machinery/machinery/issues/3192) [M3103](https://github.com/agentic-machinery/machinery/issues/3103) [M3408](https://github.com/agentic-machinery/machinery/issues/3408) [M3160](https://github.com/agentic-machinery/machinery/issues/3160) [M2982](https://github.com/agentic-machinery/machinery/issues/2982) [M2942](https://github.com/agentic-machinery/machinery/issues/2942) [M2914](https://github.com/agentic-machinery/machinery/issues/2914) | the pace page has gaps | M, mid | `lu_machinery/credits`, `fleet` | free |
| 18 | Disks fill up and the count of files is incomplete | [M3169](https://github.com/agentic-machinery/machinery/issues/3169) [M3198](https://github.com/agentic-machinery/machinery/issues/3198) [M3095](https://github.com/agentic-machinery/machinery/issues/3095) | above the target; the count of files is incomplete | M, high | `lu_machinery/hygiene` | free |
| 19 | Second server: parts still run only on the first | [M3193](https://github.com/agentic-machinery/machinery/issues/3193) [M3162](https://github.com/agentic-machinery/machinery/issues/3162) [M2950](https://github.com/agentic-machinery/machinery/issues/2950) | 17 runs lost the second server on 24 Dec | M, high | placement, account routes | free |
| 20 | Settings are written into the code; a change needs a release | [M3196](https://github.com/agentic-machinery/machinery/issues/3196) [M2798](https://github.com/agentic-machinery/machinery/issues/2798) [M2941](https://github.com/agentic-machinery/machinery/issues/2941) | 5,294 fixed values in the baseline, 19 of 22 slices open | L, mid | `docs/refactor/slices.md` | free, one slice each |
| 21 | Progress of all projects on one simple page | [M3197](https://github.com/agentic-machinery/machinery/issues/3197) [M2949](https://github.com/agentic-machinery/machinery/issues/2949) [K4958](https://github.com/kube-dojo/kube-dojo.github.io/issues/4958) [M3388](https://github.com/agentic-machinery/machinery/issues/3388) | two KubeDojo pages with different numbers | M, low | Monitor pages | free, after the life-of-a-page work |
| 22 | Coordinator idles, reads its mail late or hands over late | [M3195](https://github.com/agentic-machinery/machinery/issues/3195) [M3179](https://github.com/agentic-machinery/machinery/issues/3179) [M3194](https://github.com/agentic-machinery/machinery/issues/3194) [M3166](https://github.com/agentic-machinery/machinery/issues/3166) [M2952](https://github.com/agentic-machinery/machinery/issues/2952) | wake-up and hand-off drills not recorded | M, mid | CTO keeper, inbox | cto-debtstop (M3166); rest free |
| 23 | Retired models still stand in the catalog | [M2888](https://github.com/agentic-machinery/machinery/issues/2888) [M3082](https://github.com/agentic-machinery/machinery/issues/3082) | one retired route is still offered | S, mid | model catalog | Grok: M3534; Fable: owner |
| 24 | Helper programs, recipes and old orders only in private notes | [M3539](https://github.com/agentic-machinery/machinery/issues/3539) | 14 programs, 599 orders | M, low | private repository | claude-cto |
| 25 | Open pull requests and old branches without an owner | [M3409](https://github.com/agentic-machinery/machinery/issues/3409) [M3164](https://github.com/agentic-machinery/machinery/issues/3164) | 28 open pull requests, 25 in Learn Ukrainian; 424 branches in the three public repositories | S, mid | branch sweep | free |

## Slows every task

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 26 | Checks and watchers use the processor that workers need | [M3475](https://github.com/agentic-machinery/machinery/issues/3475) [M3219](https://github.com/agentic-machinery/machinery/issues/3219) [M3227](https://github.com/agentic-machinery/machinery/issues/3227) [M3233](https://github.com/agentic-machinery/machinery/issues/3233) [M2866](https://github.com/agentic-machinery/machinery/issues/2866) [M3474](https://github.com/agentic-machinery/machinery/issues/3474) | one dictionary server per worker; 31 of 5,677 endings took over 30 minutes in 7 days | M, mid | Sources server, hooks, collector | free |
| 27 | Dictionary lookups open the store again for each question | [L14126](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14126) [L14127](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14127) [L13021](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13021) [L8809](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8809) | 383 recorded exceptions; time per lookup not measured | M, mid | Sources server | free |
| 28 | A release still needs hands | [M3191](https://github.com/agentic-machinery/machinery/issues/3191) [M3066](https://github.com/agentic-machinery/machinery/issues/3066) [M3400](https://github.com/agentic-machinery/machinery/issues/3400) | five notes from 0.1.146 open; 8 releases in 4 days | M, high | `release_*` | free |
| 29 | Frozen lint and type findings | M3170 | ruff 2,200, mypy 1,324, fixed waits 75, dates 24 | L, low | `lu_machinery/lint/*_baseline.json` | free, one kind each |
| 30 | Rules live in prose instead of checks | [M3173](https://github.com/agentic-machinery/machinery/issues/3173) [M3220](https://github.com/agentic-machinery/machinery/issues/3220) [M3221](https://github.com/agentic-machinery/machinery/issues/3221) [M3335](https://github.com/agentic-machinery/machinery/issues/3335) [M2764](https://github.com/agentic-machinery/machinery/issues/2764) [M2935](https://github.com/agentic-machinery/machinery/issues/2935) | 22 decisions past their date (23 Dec) | M, mid | rules, skills | free, after the documents plan |
| 31 | Checks that run by hand: Ukrainian text, stress, second reviewer | [L14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219) [L13883](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13883) [L13466](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13466) [L13881](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13881) [K4882](https://github.com/kube-dojo/kube-dojo.github.io/issues/4882) | stress check 1 of 7 steps done | M, mid | CI, Sources | free |
| 32 | KubeDojo: lesson requests collide, no queue | [K4925](https://github.com/kube-dojo/kube-dojo.github.io/issues/4925) [K4737](https://github.com/kube-dojo/kube-dojo.github.io/issues/4737) [K4162](https://github.com/kube-dojo/kube-dojo.github.io/issues/4162) [K4699](https://github.com/kube-dojo/kube-dojo.github.io/issues/4699) | five collisions on 23 Dec, up to one hour of CI each | M, mid | lab index, workflows | free |

## The rest

| No. | Debt | Tickets | Cost today | Size, risk | Place | Who |
| ---: | --- | --- | --- | --- | --- | --- |
| 33 | Tools and pages nobody opens | [M3334](https://github.com/agentic-machinery/machinery/issues/3334) [M3222](https://github.com/agentic-machinery/machinery/issues/3222) [M3081](https://github.com/agentic-machinery/machinery/issues/3081) [M3073](https://github.com/agentic-machinery/machinery/issues/3073) | 67 of 183 addresses removed; 71 unused names left | M, mid | Monitor, `lu_machinery` | free |
| 34 | Telemetry has holes | [M3111](https://github.com/agentic-machinery/machinery/issues/3111) [M3021](https://github.com/agentic-machinery/machinery/issues/3021) [M3022](https://github.com/agentic-machinery/machinery/issues/3022) [M3014](https://github.com/agentic-machinery/machinery/issues/3014) | 55.9% of merged pull requests have complete stage times; later repairs are not counted | M, low | `lu_machinery/telemetry` | after M3538 |
| 35 | Pages that do not prove their numbers | [M2641](https://github.com/agentic-machinery/machinery/issues/2641) [K4735](https://github.com/kube-dojo/kube-dojo.github.io/issues/4735) [K3967](https://github.com/kube-dojo/kube-dojo.github.io/issues/3967) | not measured | M, low | Monitor, site checks | free |
| 36 | Limits of the write guard and worker rooms | [M2506](https://github.com/agentic-machinery/machinery/issues/2506) [M3207](https://github.com/agentic-machinery/machinery/issues/3207) [M2411](https://github.com/agentic-machinery/machinery/issues/2411) [M3089](https://github.com/agentic-machinery/machinery/issues/3089) | three designs ended unmerged | L, high | guards | needs an approved design first |
| 37 | Small repairs with one step left | [M3003](https://github.com/agentic-machinery/machinery/issues/3003) [M2883](https://github.com/agentic-machinery/machinery/issues/2883) [M2500](https://github.com/agentic-machinery/machinery/issues/2500) [M2928](https://github.com/agentic-machinery/machinery/issues/2928) [M3037](https://github.com/agentic-machinery/machinery/issues/3037) [M3410](https://github.com/agentic-machinery/machinery/issues/3410) [M3110](https://github.com/agentic-machinery/machinery/issues/3110) [M2908](https://github.com/agentic-machinery/machinery/issues/2908) [M2775](https://github.com/agentic-machinery/machinery/issues/2775) | one step each, see ticket | S, low | see ticket | free, in bundles |
| 38 | Old plans, scripts and rules to remove | [L13929](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13929) [L12880](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12880) [L13628](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13628) | 550 old plan files | S, mid | `plans/`, renderer | after the documents plan |
| 39 | Sources and rights records | [L8999](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8999) [L9471](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9471) [L13285](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13285) [L13291](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13291) | two collectors without contact data | S, low | collectors | free |
| 40 | Practice checks and the old A2 course | [L10699](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10699) [L12272](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12272) | no work since 3 Nov | M, low | practice, A2 | free |
| 41 | Leftovers and decisions in lists | [L14207](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14207) [L13922](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13922) [L13742](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13742) [K4736](https://github.com/kube-dojo/kube-dojo.github.io/issues/4736) [K2274](https://github.com/kube-dojo/kube-dojo.github.io/issues/2274) [K2288](https://github.com/kube-dojo/kube-dojo.github.io/issues/2288) | 8 and 3 old findings; 40 old labels | S, low | see ticket | free |

## Review findings without a ticket

Reviews of 11 to 25 December marked these "carried, ticket pending", and no ticket followed. Each is checked against `main`: repaired ones leave, real ones are fixed in bundles or get a line above.

| Repository | Findings | Where most of them are |
| --- | ---: | --- |
| M | 104 | Monitor pages, failure counts, review and release tools, runbooks |
| I | 36 | described there |
| L | 31 | page checks, source filters, reading state |
| K | 16 | lab texts, page checks |

## Finished or nearly finished: close with proof

| Repository | Tickets |
| --- | --- |
| machinery | [M3357](https://github.com/agentic-machinery/machinery/issues/3357) [M3098](https://github.com/agentic-machinery/machinery/issues/3098) [M3253](https://github.com/agentic-machinery/machinery/issues/3253) [M3255](https://github.com/agentic-machinery/machinery/issues/3255) [M3319](https://github.com/agentic-machinery/machinery/issues/3319) [M3320](https://github.com/agentic-machinery/machinery/issues/3320) [M3321](https://github.com/agentic-machinery/machinery/issues/3321) [M3323](https://github.com/agentic-machinery/machinery/issues/3323) [M2940](https://github.com/agentic-machinery/machinery/issues/2940) [M3431](https://github.com/agentic-machinery/machinery/issues/3431) |
| Learn Ukrainian | [L14285](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14285) [L14256](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14256) [L14387](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14387) [L14144](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14144) [L13671](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13671) [L14210](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14210) [L13923](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13923) |
| KubeDojo | [K4770](https://github.com/kube-dojo/kube-dojo.github.io/issues/4770) [K4826](https://github.com/kube-dojo/kube-dojo.github.io/issues/4826) [K4833](https://github.com/kube-dojo/kube-dojo.github.io/issues/4833) [K4834](https://github.com/kube-dojo/kube-dojo.github.io/issues/4834) [K4835](https://github.com/kube-dojo/kube-dojo.github.io/issues/4835) [K4858](https://github.com/kube-dojo/kube-dojo.github.io/issues/4858) [K4859](https://github.com/kube-dojo/kube-dojo.github.io/issues/4859) [K4865](https://github.com/kube-dojo/kube-dojo.github.io/issues/4865) [K4866](https://github.com/kube-dojo/kube-dojo.github.io/issues/4866) |

## Private repository

| Part | Tickets |
| --- | --- |
| A | I971 I973 I974 I975 I951 I1182 I695 I1649 I1650 I1660 I2141 I2189 I2278 I1637 I2217 I1790 I1800 I1937 I1725 I1558 I1559 I416 I778 |
| B | I2344 I2275 I1763 I1960 I2069 I2148 I2149 I1562 I1563 I1564 I2138 I2139 I2046 I1866 |
| C | I2306 I2357 I2157 I1652 I2292 I2354 I2293 I2194 I1930 I1858 I720 I2143 I2364 |
| finished | I2392 I2386 I2313 I2277 I2266 I2060 I2035 I1794 I1639 |

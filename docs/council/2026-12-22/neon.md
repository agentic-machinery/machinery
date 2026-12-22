# Council Assessment: Foundation Failures, Capacity Loss, and Recovery Plan

- **Seat:** Gemini 4 Neon High (designated-approval council, independent assessment)
- **Card:** `agentic-machinery/machinery#3170`
- **Snapshot:** `2026-12-22 12:19–12:22 UTC`, `machinery` `main` at `a7877f254` (live runtime `v0.1.143`, `6fbe0666d`)
- **Verified live:** GitHub issues, PRs, and releases (`machinery`, `learn-ukrainian`, `kube-dojo`, plus private-infra counts); Monitor API (`health`, `ai-accounts/v1`, `state/pace/v1`, `state/routing-budget`, `telemetry/v1/{servers,capacity,errors,tasks,process-report}`, `fleet/{seats,projects/v1,workers/v1}`, `session-streams/v1/coordinators`, `ops/v1/{alerts,incidents,disk}`, `releases/v1`, `worktrees`, `milestones`, `state/summary`); `machinery` code and open PRs (`#3176`, `#3185`, `#3186`, `#3182`, `#3175`, `#3161`, `#3105`, `#3090`, `#3057`).
- **NOT CHECKED:** Server-2 shell state, private host configs, private infra code, legacy LU progress API code, and any unpushed local release build (`v0.1.144` has no GitHub tag at `12:19 UTC`).

---

## (a) Ten Problems Costing the Most Capacity or Trust (Ranked)

### 1. Admission and Execution Failure Storm (37.8% Die Before Starting)
- **Evidence:** In 24h to `12:19Z` (`capacity`, `errors`), **351 of 929** settlements (**37.8%**) failed at admission: **267** `admission_capacity`, **41** `review_setup_refusal`, **37** `route_eligibility`, **3** `boundary_refusal`, **2** `account_check`, **1** `headroom`. This council round failed first try (`cto-council-neon`: `admission_capacity`; `cto-council-astra`: `route_eligibility`). Of **578** admitted runs, **133 (23.0%)** failed (`98` `run:failed`, `14` `no_commits_or_unknown`, `11` `cancelled`, `4` timeout, `2` `outside_owned_paths`, `2` `rate_limited`, `1` crash, `1` handoff), plus **25** `ci:failure` and **1** `merge_group:failure`.
- **Root cause:** Server 1 takes **81.4%** (`756/929`) and rejects starts on load spikes instead of queuing briefly or spilling to server 2; pre-flight and review setup fail closed with no retry.

### 2. Server 2 Is Asymmetric, Half-Wired, and Invisible in Monitor
- **Evidence:** At `12:18Z` (`servers`), server 1 (16 CPUs) used 33.1% RAM and **81.7% disk (58.9 GiB free)**; identical server 2 used **12.4% RAM (28.8 GiB free)** and **31.7% disk (220.1 GiB free)**, yet ran only **173/929 (18.6%)** settlements, with **27** `run:failed`. Per `#3162` and code, server 2 lacks the model overlay and full account bindings (`CodexAccountRefused`, `ValueError`), refuses machinery repos (`repositories_unreported`, `placement.py:788`) and site builds (`placed_site_deps_invalid`, `hands_serve.py:1148`), and placed workers cannot launch or wait for reviews (`relay_review_child_not_owned` / `relay_review_branch_mismatch`, `peer_relay.py:682,762,787`). Monitor `fleet/projects/v1` and `workers/v1` report server 2 as **`unknown`** (`collected_at: null`), and `ops/v1/incidents` logs server-2 failures as `unit: null, area: "unmapped"`.
- **Root cause:** Two identical hosts are operated as one primary plus an under-provisioned helper; overlays, bindings, telemetry reporters, and review-relay checks drifted out of parity.

### 3. Release Pipeline Paralysis (34 Merged Commits Unshipped for 38+ Hours)
- **Evidence:** Live runtime is `v0.1.143` (`2026-12-20T22:43:33Z`, `6fbe0666d`). `git log v0.1.143..HEAD` counts **34 unshipped commits**: `#3172` (placement/private repos), `#3180` (idle CTO wake), `#3181` (peer capability check), `#3117` (placed coordinator relay), `#3119` (telemetry gaps), `#3136`/`#3116` (CTO wake guards), and `#3147` (pacing). `v0.1.142` cut failed, `v0.1.143`'s `infra_pin_pr` is `unknown`, and `PR #3177` stays open.
- **Root cause:** Manual multi-repo release chain (cut PR, review, tag, wheel, infra pin, product adopt, two-host install, where `machinery-infra#2269` notes installs left placement on the old wheel).

### 4. Contradictory Pacing Math + `shadow` Mode (Wasting the Claude Promotion)
- **Evidence:** At `12:19–12:22Z`, `routing-budget` honors `target_at = 2026-12-25T07:59:00Z` and reports **`claude:a`** behind (`+0.30 pp/h`, **`20.3%` projected wasted**) and **`claude:b`** far behind (`+0.71 pp/h`, **`48.0%` wasted**); `codex:b` projects `19.1%` unused; `agy:gemini` `9.0%`; `agy:claude_gpt` is `unknown` (`SubscriptionPoolStatusUnknown`). Yet `state/pace/v1` and `ai-accounts/v1` (which drive dashboards) report `claude:a` (24.0% used) as **`runs_dry, headroom_workers: -3`** and `claude:b` (9.0%) as **`runs_dry, headroom_workers: -1`** (`projected_unused_pct: 0.0%`), computing against `resets_at` (Dec 28) while ignoring `target_at` (Dec 25) in the same payload. `pool_pace.yaml` keeps all 14 pools in `shadow`.
- **Root cause:** Two pace calculators disagree on `target_at` vs `resets_at`, and pacing never left `shadow`. Dashboards tell everyone to drop Claude workers during a holiday reset.

### 5. Single-Threaded CTO Bottleneck and Broken Alerting
- **Evidence:** `#3179` postmortem records a **5 h 34 min** idle CTO outage today (`02:19–07:54Z`): 17 settled tasks waited up to **322 min**, 102 deliveries piled up (45 needing decisions), and `cto-opus56-seat56` failed with `no_deliverable` after three unanswered blockers. At `12:19Z` (`fleet/seats`), `cto` has **20 queued messages** (oldest waiting **46 min**). Alerting failed silently (`#3179`): SRE watch posted to CTO's own channel (`published: []`), the general webhook dir is empty, and the overseer outbox holds **1,423 unforwarded alerts** untouched since `2026-11-19`. `ops/v1/alerts` and `incidents` show an open critical ops alert (17h), 9-day-old warnings, `DiskCensusIncomplete` (37h), and **207 failures** of the epic-roster check in 17h (`owner: null`).
- **Root cause:** One interactive session acts as strategist, dispatcher, path-grant clerk, review launcher, and incident responder, with broken external alerts and no active SRE closing incidents.

### 6. Parameters Hardcoded in Code (5,672 Literals in Machinery + 2,297 in Infra)
- **Evidence:** `docs/refactor/hardcoded-parameters.md` (`#3184`) maps **5,672 literals** in 616 files (**1,194** duplicated in config, **1,118** high risk, **242** `high:gate` comparisons rejecting config edits), plus **2,297 literals** in 378 private infra files. `claude-opus-5-5` appears **1,653 times** in 137 test files. Switching to Claude 5.6 spawned **four overlapping PRs** (`#3161`, `#3175`, `#3182`, `#3186`) plus `machinery-infra#2293`—none merged.
- **Root cause:** `config_layer` supports overlays, but code kept literal `fallback=` defaults, launchers kept hardcoded `case` lists, `validate_override_authority` pins `lanes`, and tests pin live model IDs.

### 7. Blind Coordinator Context Checks and `children_unsettled` Deadlock
- **Evidence:** `session-streams/v1/coordinators` (`12:20Z`) reports `context_percent: null` for **all 19 coordinators** (CTO and KubeDojo included). KubeDojo (`epic:13636`) crossed its context limit unnoticed and handed off (`state: missing`), while **6 workers keep running** (up to **13,408 s / 3.7 h**, two `liveness: unknown`). Its successor is blocked by `children_unsettled` (`worker.py:1270,1393`, `host_admission.py:932,975`), leaving KubeDojo headless while Monitor shows `attention: false`.
- **Root cause:** `turn_occupancy()` (`coordinator_handoff.py:135–165`) fails to read live occupancy across native sessions, and `_release_stream()` (`worker.py:1318–1386`) blocks handoff until every child exits instead of letting a successor adopt live children.

### 8. Backlog Rot, Unbounded PR Pile-Up, and Falling Review Quality
- **Evidence:** Live GitHub (`12:20Z`): **384 open issues** (**214 >= 7d [55.7%]**, **112 untouched >= 7d**; `machinery` 125, infra 76, `learn-ukrainian` 116 [56 >= 30d, max 197d], `kube-dojo` 67 [max 108d]) and **55 open PRs** (`machinery` 19 [7 `hold`, 4 `DIRTY`], infra 2 [1 `DIRTY`, 1 `hold`], `learn-ukrainian` **28 [all 28 `hold`**, 3 `DIRTY`, max 16d], `kube-dojo` 6 [1 `hold` 10.7d, 4 `UNSTABLE`]). `PR #3176` audited 364 open + 707 closed issues: 25 open are done, **105** lack small residuals, **30** wait on owner decisions, and **36 closed** had unmet (23) or unproven (13) criteria. `process-report` worsened week-over-week: first-pass approval **64.4% -> 55.6%**, review rounds/PR **1.54 -> 1.83**, median lead time **54 m -> 61 m** (p95 **2.9 h**), unknown lead time **9.8% -> 23.8%**.
- **Root cause:** Zero WIP caps, unbounded `[hold]` eval/comparison PRs, duplicate takeovers leaving predecessors open, and no batched owner-decision flow.

### 9. No Project-Agnostic Progress View in Monitor
- **Evidence:** `/api/state/summary` is hardwired to Learn Ukrainian's `curriculum.yaml`. `git_hygiene_router.py:1353` hardcodes `GOAL_STATUS_KEYS = ("kube-dojo",)`, live `/api/milestones` returns `"project_status": null`, and `PR #3105` (open since Dec 20) pulls counts from KubeDojo's own service. `fleet/projects/v1` reports LU's `api` as `serving_mode: unknown (cwd_not_git_repo)`.
- **Root cause:** Project-specific endpoints were grafted into Machinery instead of reading one uniform config-listed progress file per project.

### 10. Disk Pressure, Workspace Pollution, and O(N) CLI Bloat
- **Evidence:** Server 1 disk is **81.7% full (58.9 GiB free)**; disk census is incomplete (`unmeasured_share: 27.7%` on server 2); retention cleanup has open incidents (`inc-2fc77e1bc6ec`), while both retention fixes (`#3090` on `[eval A]` hold, `machinery-infra#2253`) sit unmerged and `DIRTY`. `/api/worktrees` shows **18 worktrees** in LU (dirty primary, broken Nov 9 worktree); `machinery` holds **85 local** and **227 remote branches**. Per `PR #3185`, `dispatch list --status running` scans 25,000+ JSON files (**19.6 s, 1.61 GiB RSS**), `resolve_reviewer()` scans 150,532 JSONL lines (**2.84 s**), `fleet_comms` takes **~1.0 s/call**, `task_index` SQLite is unbuilt (`cluster/readiness`), telemetry dropped **282** public `reserve` events (`log_complete: false`), and **384** 24h tasks have ambiguous coordinator attribution.
- **Root cause:** Retention fixes stayed parked as evals, cleanup skips abandoned worktrees, and flat-file stores outgrew full scans.

---

## (b) Fix, Owner, and Proof of Fix

1. **Admission storm (`Machinery / gpt-6.3-astra`):** Ship `#3172`/`#3181`; land `#3057` load-ranked queueing; retry capacity refusals across hosts. **Proof:** 24h `admission_capacity` < 2%, admission failure < 5%, `run:failed` < 8%.
2. **Server-2 parity (`Local SRE gpt-6.2-sol + Operator creds + Machinery`):** Sync model overlay and account bindings (`#3162`); fix `placed_site_deps_invalid`, `peer_relay.py`, and peer Monitor reporters. **Proof:** Server 2 runs >= 40% of eligible settlements over 48h; Monitor shows `fresh`; placed edit -> PR -> relayed review -> merge passes.
3. **Release pipeline (`Local SRE gpt-6.2-sol`):** Cut/install `v0.1.144` on both hosts today; automate single-command two-host install with parity proof (`machinery-infra#2138`, `#2154`, `#2269`) and daily window. **Proof:** Identical `machinery_version` within 30 min of tag; zero `unknown` release stages; `main` lag <= 24h.
4. **Pacing & holiday window (`Machinery / claude-opus-5-6 or gpt-6.2-sol`):** Compute `pace/v1` and `ai-accounts/v1` against `target_at`; exit `shadow` in `pool_pace.yaml`; fix `agy:claude_gpt` meter. **Proof:** `pace/v1` matches `routing-budget`; Claude a & b projected Dec 25 waste < 10%; zero pool-unknown alerts.
5. **CTO bottleneck & alerting (`Local SRE gpt-6.2-sol + eggbot`):** Ship `#3180`/`#3136`/`#3116`; wire webhooks to `eggbot` + local SRE (`#3179`); drain 1,423 outbox alerts; remove CTO review waits via peer relay. **Proof:** Zero CTO idle gaps > 20 min with unread mail over 7d; median inbox wait < 5 min; external alert drill < 15 min; critical/roster alerts at 0.
6. **Hardcoded config (`Council D1–D5 -> Machinery claude-opus-5-6 + gemini-4-neon-high`):** Approve `config-design.md` D1–D5; merge `#3186` today; run high-risk slices first (`S01–S04`, `S07–S08`, `S13`), deferring `S15–S20`. **Proof:** Live override drill changes seat model, account, and limit via one edit + restart, zero PRs, zero releases.
7. **Coordinator lifecycle (`Machinery / gpt-6.3-astra`):** Fix `turn_occupancy()` (alert if `unknown` > 5 min); let verified handoff successor adopt live children; set `attention: true` on headless workers. **Proof:** Every live coordinator reports finite `context_percent`; handoff drill with 2 live workers starts successor in < 60 s.
8. **Backlog & PR hygiene (`CTO + Operator`):** Cap WIP (max 3 PRs/lane, max 72h `hold`); triage 55 PRs in 48h; close 31 verified `#3176` issues; batch 30 owner decisions. **Proof:** Open PRs <= 12 across 4 repos; zero `hold` PRs > 72h; first-pass approval >= 65%; unknown lead time < 5%.
9. **Project-agnostic progress (`Machinery / gemini-4-neon-high`):** Replace `GOAL_STATUS_KEYS` with `fleet_repos.yaml` entries pointing to uniform `progress.json` (`updated_at`, `tracks`); render on `projects.html`; retire legacy APIs. **Proof:** `projects.html` renders live LU and KubeDojo progress from config with zero project-specific routes; new project = 3-line config entry.
10. **Disk, cleanup & CLI speed (`Local SRE + Machinery gemini-4-neon-high`):** Rebase/merge `#3090` and `machinery-infra#2253`; sweep worktrees/branches on both hosts; land `PR #3185` #1–#4. **Proof:** Server 1 disk < 65%; `DiskCensusIncomplete` cleared; remote branches match open PRs; `dispatch list` < 0.3 s / < 60 MiB; `resolve_reviewer()` < 100 ms.

---

## (c) What the CTO and the Setup Do Wrong, Bluntly

1. **Side quests outrank fires.** While server 2 stayed broken, 351 dispatches/day died at admission, and server 1 hit 81.7% disk, the fleet built **28 held LU PRs** (prototypes, comparisons, bold-ideas essays) and **four competing Claude 5.6 PRs** without shipping `v0.1.144` or landing two ready retention fixes.
2. **Urgent fixes get chained behind refactors and eval holds.** Opus 5.6 waited on a routing rewrite; disk retention rotted under `[eval A]` until `DIRTY`; 34 commits waited 38h for a release.
3. **Process theater replaces closing loops.** Rather than closing stale PRs or fixing alerts, the setup spawns audits (`#3176`, 6,081 lines) and meta-trackers (`#3170`, `#3151`, `#3122`, `#3168`, `infra#2151`, `infra#2201`).
4. **Fail-closed gates lack recovery paths.** `children_unsettled` leaves KubeDojo headless for 3.7h; `admission_capacity` drops 267 tasks instead of queuing; `change_capture` raises false alarms whenever `machinery-pull` fast-forwards `main` (`#3170` `09:41Z`); `peer_relay` blocks placed reviews and dumps 50-minute waits onto the CTO.
5. **Single point of failure with silent outages.** Today's 5.5-hour CTO stall froze 17 tasks and 102 messages with zero external alerts.

---

## (d) Critique of the CTO's Draft Plan

- **Release now & 48h server-2 test (#1, #10): Ship now, reject the rigged test.** Shipping `v0.1.144` is mandatory, **yet releasing alone will not fill server 2** while `#3162` bindings, `peer_relay`, `placed_site_deps_invalid`, and peer Monitor reporters stay broken. **Reject the 48h keep-or-cancel countdown until server 2 reaches parity**—judging a misconfigured host yields a false verdict.
- **Opus 5.6 via `#3186` (#2): Agree.** Land `#3186` fast and close superseded `#3161`/`#3175` today; keep rule-doc edits out if they delay release.
- **Config without rebuilds (#4): Approve D1–D5, narrow scope.** `config-design.md` is sound—**I vote APPROVE on D1–D5.** Run `S01–S04`, `S07–S08`, `S13` first; defer `S15–S20` (3,100+ timeout/depth edits) until operations stabilize.
- **New ready-brief scheduler (#5): Do not build a new daemon yet.** Feeding briefs into 37.8% admission failures, `shadow` pacing, broken `pace/v1` math, and broken server-2 relays only amplifies spam. Fix `pace/v1`, activate pacing, land `#3057` queueing, and fix `peer_relay` first; add a thin ready-queue loop only once dispatch success exceeds 95%.
- **One problems ledger (#6): Risk of tracker #5.** Replace `#3170` with one **capped top-15 board**, not another sprawling document.
- **48h decision on >7d items (#7): Split PRs from issues.** Enforce 48h on **all 55 PRs** and the **30 owner decisions** from `#3176`. Do **not** force a 48h sweep of **214 old issues**—that wastes Opus capacity and invites bad closures (`#3176` caught 36 premature/unproven closures). Close 31 verified `#3176` issues today, cap WIP, and burn the rest at 20/week.
- **Project-agnostic Monitor page (#8): Agree—keep it tiny.** One config-driven `progress.json` in `fleet_repos.yaml` + `project_status.py`, parity-checked on LU and KubeDojo, then retire legacy APIs.
- **Daily numbers report (#9): Agree only if code-generated** from live Monitor APIs.
- **Five live fires omitted:** (1) `pace/v1` `runs_dry` vs `target_at` bug; (2) server 1's 81.7% disk + unmerged retention PRs; (3) KubeDojo `children_unsettled` / blind context deadlock; (4) placed-worker `peer_relay` failures; (5) broken SRE webhooks, open critical/roster alerts, and the 1.61 GiB / 19.6 s `dispatch list` defect (`#3185`).

---

## (e) The First Three Things to Do Today

1. **Ship `v0.1.144` to both hosts, merge `#3186` + disk retention (`#3090`, `machinery-infra#2253`), and complete server-2 parity (`#3162`).** Unblocks 34 commits, moves CTO to Opus 5.6 (closing `#3161`/`#3175`), protects server 1's 58.9 GiB disk, and gets server 2's bindings/overlay provisioned and canary-tested.
2. **Fix the two holiday capacity-killers: `pace/v1` (`target_at`) + active pacing, and `peer_relay` + `children_unsettled` adoption.** Stop dashboards from marking Claude a & b `runs_dry` while projecting **20.3%** and **48.0%** Dec 25 waste; activate `pool_pace.yaml` (`claude:b` first); unblock placed reviews; let a successor adopt KubeDojo's 6 live workers.
3. **Freeze new `[hold]` side quests, clear the 55-PR backlog, approve D1–D5, and launch S01 + `dispatch list` perf (`#3185` #1) + local SRE triage.** Land or close 28 held LU PRs and 7 held machinery PRs in 48h; close 31 verified `#3176` issues; start `S01` and the 1.61 GiB RSS fix; put local SRE (`gpt-6.2-sol`) on alert webhooks, the critical ops alert, and the 207-failure roster loop.

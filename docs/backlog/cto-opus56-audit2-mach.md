# Open issues of the machinery repository, 23 December 2026

**47 of the 147 open issues can close now: 17 are finished, 1 is a duplicate, 1 is obsolete and 28 fit into another issue. That leaves 100.** Each open issue has one verdict below, and each issue to close has a comment that is ready to post ([machinery#3168](https://github.com/agentic-machinery/machinery/issues/3168)).

This is a snapshot of 23 December 2026, 03:17 UTC, checked against `main` at `cb758aa43` and release 0.1.144. No issue was changed to make it.

| Verdict | Issues | What happens |
| --- | ---: | --- |
| Completed | 17 | Close. [Proof per criterion](#proof-for-the-completed-issues) |
| Duplicate | 1 | Close as a duplicate |
| Obsolete | 1 | Close as not planned |
| Merge into | 28 | Move what is left to the named issue first, then close as a duplicate |
| Keep, now | 43 | Work that is running, or that the council plan asks for first |
| Keep, next | 35 | Ready to start after that |
| Keep, later | 22 | Stays open, no start planned |
| **Total** | **147** | |

## What to do first

1. **Close the 19 completed, duplicate and obsolete issues.** Before [#2985] and [#3072] close, write their two residuals each on [#2862]. They are named in the list of [closing comments](#closing-comments).
2. **Merge the other 28.** Copy the open criteria to the target, then post the comment and close. For the four full stream roots, first give their open sub-issues [#3151] as parent. The stream registry may keep a closed root.
3. **Finish the 12 that need one more step.** That would leave 88:
   - a merge: [#2837] (PR [#3285]), [#3003] (PR [#3295]), [#3253] (PRs [#3277], [#3281] and [#3294]);
   - the next release and one live check: [#2949], [#2950], [#3255], [#3259];
   - one live check today: [#2908], [#2940], [#3110];
   - a decision: [#3222] (accept the report), [#3178] (one issue per picked idea).

**The next release matters most.** 0.1.144 is older than the fixes for [#3017], [#3219], [#3227], [#3229], [#3233], [#3255] and [#3259], so none of them runs on the servers yet.

**The target of [#3168], under 100 open issues in all four repositories, is out of reach with closing alone.** On 23 December the four have 412 open issues together, and this repository holds 147 of them.

## How the verdicts were made

- Every row starts from the live issue, its comments and its linked pull requests. An earlier study of 22 December was used only as a list of places to look; each of its close proposals was checked again.
- "Completed" needs a merged change, the named test or file on `main`, and an approval of the merged head. The named tests were not run again here. They run in CI, and the full suite passed on this `main` ([run 51231257939](https://github.com/agentic-machinery/machinery/actions/runs/51231257939)).
- Age is never a reason to close. Work on hold stays on hold.
- "Live" means read on the Monitor on 23 December. Where nothing could be read, the row says what is still to be shown.

## All open issues

| Issue | Title | Verdict | Reason, or what is left |
| --- | --- | --- | --- |
| [#14] | [EPIC][kube-dojo] kube-dojo lane: coordinating stream for … | **Duplicate** | Duplicate of [learn-ukrainian#13636](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13636), which is open, says that it replaces this issue, and is the registered root of the stream. |
| [#1422] | epic: vulnerability inventory, advisory matching and a local security page | Keep, later | Security page plan. First step [#1431]; takes over [#1432], [#1433] and [#1434]. |
| [#1431] | chore(security): measure and select the host vulnerability scanner under the … | Keep, later | Run the scanner measurements and record the decision. Nothing is measured yet. |
| [#1432] | feat(security): sandboxed project-zero vulnerability engine, vulns run (#1422 … | **Merge into** [#1422] | First build slice of the scanner plan; not started. Move AC-01 to AC-08 as one checklist. |
| [#1433] | feat(infra): host wiring for the vulns scan, protected scanner and security … | **Merge into** [#1422] | Second slice, blocked by the first; not started. Move AC-01 to AC-07. |
| [#1434] | feat(monitor): capability-gated local security page and API (#1422 S3) | **Merge into** [#1422] | Third slice, blocked by the first; not started. Move AC-01 to AC-06. |
| [#1532] | [EPIC][epics] Stabilize first: machinery side | **Merge into** [#3151] | Full stream root. Re-home [#1667] (and [#1677] if it is not merged by then). |
| [#1667] | Reviews: record whether each reviewer finding was real, wrong or made up | Keep, later | Run the planted-defects test once per reviewer seat and publish the recall. |
| [#1677] | Move product-specific runtime names and paths into configuration | **Merge into** [#3196] | Same work as slices S09 to S12 of the configuration plan; S10 finished in [#3212]. Move the rename compatibility rule and the CI ratchet. |
| [#1705] | Release cut proves the candidate wheel against the product tests the release … | **Completed** | All criteria met ([#1736]). It stayed open only as the release tracking issue; that role moved to [#3066] in [#3063]. |
| [#1907] | [EPIC][epics] Stabilize first: machinery side (overflow 2) | **Merge into** [#3151] | Full stream root. Re-home [#1966] and [#2044]. |
| [#1966] | Review feedback into briefs: confirmed-real first-round findings per area … | Keep, later | Put confirmed review findings per area into briefs, with a counter-check on a held-out week. |
| [#2040] | Host verify: bind the fleet and bot canaries so the daily check stops failing … | **Completed** | All criteria met: every scheduled daily run from 17 to 22 December gave pass or a named fail on all four rows. |
| [#2044] | CI speed: balance merge-group pytest shards (Gate p50 under 645 s) | Keep, now | Bring the merge-group median from 935 s to 645 s. [#3282] (ten test shards) is open; measure after it lands. |
| [#2145] | [EPIC][epics] Stabilize first: machinery side (overflow 3) | **Merge into** [#3151] | Full stream root. Re-home [#2411] (and [#2358] if it is not merged by then). |
| [#2256] | Moonshot: delete maintained machinery code (run 2) | **Completed** | All criteria met. The result is a miss: 52 net lines removed, about 0.013% against a target of 5%. [#3222] later removed about 3,600. |
| [#2358] | feat(ops): operating config for load limits, routing overrides and … | **Merge into** [#2798] | AC-02 and AC-03 are the same limits and overrides. Move AC-04 (daily use per pool and activity) to [#3103], whose AC-04 is that report. |
| [#2411] | Design: OS write boundary for Codex write workers (primary checkouts read-only) | Keep, later | Choose the read-only boundary for primary checkouts, get it approved, then build it. |
| [#2425] | [EPIC][epics] Stabilize first: machinery side (overflow 4) | **Merge into** [#3151] | Full stream root. Re-home [#2465], [#2488], [#2500], [#2506] and [#2570] (and [#2497] if it is not merged by then). |
| [#2465] | AGY sandbox: supervisor liveness reads AGY workers as not live (pr_ownership … | Keep, now | Land [#3277], release it, and record one accepted ownership change from an AGY account b worker. |
| [#2488] | Admission: per-route throughput limit for API-key routes (workers die … | Keep, later | A limit per API-key route and a bounded retry after a rate-limit answer. |
| [#2497] | Write guard refuses Bash writes whose target is a shell variable it cannot … | **Merge into** [#2506] | Same guard and same resolver. Move the three false-refusal causes and their allow tests. |
| [#2500] | Release acceptance and workers on Node 22.24.0 or later (security release) | Keep, next | Four KubeDojo workflows still pin Node 22.23.4. Move them, and add a check that fails when the pins differ. |
| [#2506] | Write guard allows commands whose executable word is an unresolved variable | Keep, next | Three guard PRs ([#3108], [#3114], [#3279]) ended unmerged. It needs a different design, approved first; [#2497] and [#2669] join it. |
| [#2570] | CTO seat: run in Codex on gpt-6.3-astra with full Claude/Codex handoff … | Keep, later | Publish the capability table, run the round-trip drill and record the idle-wait check. Opt-in until then. |
| [#2631] | [EPIC][epics] Stabilize first: machinery side (overflow 5) | Keep, later | Stream root that also holds milestone proofs. Record or drop those, re-home the open children, then close. |
| [#2641] | Gate every Monitor dashboard on page fact coverage | Keep, later | A frozen list of dashboard pages and a fact check for each page in browser CI. |
| [#2655] | verify_run page checker: OS-enforced loopback-only egress for the browser | **Merge into** [#3154] | Same browser start in the same sandbox. Move the loopback-only rule and the held-out egress page. |
| [#2669] | Write guard: integer and arithmetic mutation can leave a stale redirection … | **Merge into** [#2506] | Depends on the same new guard design. Move the refusal test for each arithmetic context. |
| [#2705] | Align secondary role guidance with Machinery author assignments after #2703 | **Merge into** [#3220] | The author rule it copies was overtaken by the move to Opus 5.6. Move the check that the fallback table, catalog notes and compaction reminder name the same author. |
| [#2764] | CTO skill: file each process problem as an owned GitHub issue, not a private … | Keep, next | Rewrite the four CTO skill pages that still send process problems to a private list, then move the open items. |
| [#2769] | Codex CTO: child tasks fail the CTO identity hook on every file read | Keep, later | Child tasks of a Codex CTO need read access, or a refusal at launch that names the right way. |
| [#2772] | Review loop: evidence-backed author rebuttal; format-only rejections use no … | Keep, later | A design note for rebuttals with evidence, council approval, then the recorder and the skill. |
| [#2775] | Register learn-ukrainian/atlas in the fleet repository registry | Keep, next | Owner decision: register the atlas repository or not. The work after that is small. |
| [#2779] | Fleet: wake webhook-driven external recipients when a delivery is queued for … | Keep, next | Two daily canary passes in a row. The last six runs were pass, fail, fail, fail, pass, fail. |
| [#2798] | Settings group two: one place for load limits and routing pauses | Keep, now | Limits and routing pauses in one checked file, an expiry for every override, and the load verdict on the Monitor. [#3296] (keep the last good limits) is open. |
| [#2799] | Settings group three: models, accounts, pools and prices come from config | **Merge into** [#3196] | Same work as slices S02 to S08 (models, prices, accounts, pools). Move the proof with a third test account and a renamed pool. |
| [#2805] | Monitor: the life of every module, from plan to live page and later fixes | Keep, later | The life of every module, from plan to live page. Nothing is built; it needs a stage map in each content repository. |
| [#2837] | Credential fetch test fails now and then: the fetch ends before any request … | Keep, now | [#3107] landed the fix and brought one flaky test. Land [#3285], then close. |
| [#2862] | [EPIC][epics] Stabilize first: machinery side (overflow 6) | Keep, later | Stream root with most of the open issues. It closes when they are finished or re-homed. |
| [#2866] | Monitor collector uses 0.9 of a processor instead of 0.25, and far more … | Keep, now | The collector still uses far more processor time than its target of 0.25. [#3300] is open; then a 30-minute reading on the installed release. |
| [#2876] | Accounts: a daily allowance for agents instead of points per hour | **Merge into** [#3192] | The pace deadline in [#3190] took the place of the daily allowance. Move the proof on one live day and the Claude target. |
| [#2881] | One fixed address for review requests from outside projects | Keep, later | Switch on the staged consumer for the first project and show one answered request, also after a restart. |
| [#2883] | Write tasks start only in a checkout that proves its push gate | Keep, now | All seven criteria. [#3298] is the first part and is open. |
| [#2884] | Dispatcher SSH calls notice a server that disappeared | **Completed** | All criteria met ([#3084], released in 0.1.143). |
| [#2886] | Monitor: a coordinator page with goal, team, results and blockers | Keep, next | The coordinator page is not built. [#3194] must supply the context numbers first. |
| [#2888] | Remove Grok from the fleet: catalog, review ladders, rules and pool line | Keep, now | Land [#3273] (close Grok for the whole fleet), then prove that no resolver or page still offers it. |
| [#2897] | Errors and warnings: decided within a day, without an endless spiral | Keep, next | One page of alert rules, known issues in the signals record, and the 14-day counts. [#3210] delivered the stall alarms. |
| [#2907] | Seat wait: one command waits for mail and workers and files routine reports | **Completed** | All criteria met ([#2912], repaired in [#2965], released). |
| [#2908] | Dispatcher: hand the sealed result of one task to another task by name | Keep, next | One successful live `stage-result` by a coordinator, then close. |
| [#2914] | Account watch: pass over a refused job and recover from a cut-off start | Keep, next | Pass over a refused entry, recover from a cut-off start, and a longer service limit, each with a test. |
| [#2915] | Release: advance a cut release by itself until it is ready to install | **Merge into** [#3191] | Its six criteria are met; the outcome is not. [#3191] asks for the same result: two scheduled releases with no manual step. |
| [#2928] | Skills: our own catch-up, so that old work is dropped or finished and not … | Keep, next | Only AC-05(a) is left: the stale-PR watch names every PR, drafts and held ones included, that is quiet for three days. |
| [#2935] | Short, friendly start pages for reviewers, coordinators and all dispatched … | Keep, next | Confirm that start pages are on, then record one real review, one coordinator start and one read-only start with them. |
| [#2936] | Preserve declared placed-write evidence before remote cleanup | Keep, now | Declared files of a placed write task must survive cleanup. Two hand-offs were lost on 22 December (recorded on [#3162]). Then the seven-day count. |
| [#2939] | Owner questions with a link to the page in the list | **Completed** | All criteria met ([#2976], released). Read live on 23 December: three open asks, and none names a page. |
| [#2940] | Dispatcher: let coordinators run on a non-default AGY account (Neon on b) | Keep, next | One short real coordinator turn with Gemini Neon on AGY account b, then close. |
| [#2941] | Admission: seat-adjustable concurrency limits inside reviewed bounds | **Merge into** [#2798] | Adjustable limits belong in the same settings file. Move the reviewed bounds, the expiry, the audit record and the tighten-only rule. |
| [#2942] | Logins: watch all twelve subscription sign-ins and warn the owner before expiry | Keep, next | Report every subscription sign-in of both deployments, with alerts before expiry. Today the Monitor shows one deployment. |
| [#2943] | Release watch: follow Claude Code, Codex, Antigravity and OpenCode releases … | **Merge into** [#3019] | Same watch, second issue. Move OpenCode, versions per server, quoted note lines and the line in the morning report. |
| [#2948] | Relayed worker reviews fall back to normal main admission after late peer … | Keep, next | One retry on the main server when the other server refuses late. No such retry was found on main. |
| [#2949] | Projects page: goal, done, in progress, blocked and pace for KubeDojo from … | Keep, now | Only AC-10 is left: compare the live page with GitHub counts after the next release. |
| [#2950] | Path grants for peer-placed write tasks are refused as sparse-excluded | Keep, now | Only AC-04 is left: one real path grant to a placed task, after the release that has [#3293]. |
| [#2952] | Coordinator turns hand off near 200,000 context tokens | Keep, next | Write the shipped limits into AC-01 or restore 200,000, then record one live hand-off per route. |
| [#2960] | Admission: start work on real memory use and pressure, per-worker limits … | Keep, now | Choose between eligible servers by measured load (text kept from [#3057]), the pressure calibration report, and the before and after proof. |
| [#2982] | Daily brief: weekly pace bars for every subscription account, plus a fast … | Keep, next | Three wrong readings in the pace bars (F1, F4, F5), and coordinator processor and memory use in the shift report. |
| [#2984] | Dispatch and issues: start work from a complete card on the first try | Keep, now | Land [#3281] (link an issue under a full epic) and [#3294] (plain "None." under Dependencies), then measure first-try starts. |
| [#2985] | Recovery: an advisory continue-on-error job blocks infrastructure-failure … | **Completed** | All criteria met ([#3046]). Two residuals move to [#2862]. |
| [#2996] | Admission: a waiting queue instead of refusals, with de-duplication by brief | Keep, now | The queue exists but is off by default ([#3218]). Land [#3265], switch it on, and record refusals over 24 hours (target under 10%). |
| [#3003] | Ukrainian review recorder refuses tool-backed claims … | Keep, now | One defect is left (F14): [#3295] is open. Land it, then close. |
| [#3010] | Host disk retention: extend 14-day session history cleanup to all agent CLIs … | **Merge into** [#3169] | The rules for all agent CLIs are merged; the rest is one retention apply. Move the dry run, the live run and the freed space per server. |
| [#3014] | Monitor journal: typed tool-written outcome events (releases, site deploys … | Keep, next | Typed outcome events from the release, deploy, incident and owner-decision tools. Not started. |
| [#3017] | API adoption (3/4): publish authoritative Monitor URL map in rules and /api … | **Completed** | All criteria met ([#3274]). On main; live with the next release. |
| [#3018] | API adoption (4/4): audit 76 product-contributed Monitor OpenAPI paths | **Merge into** [#3081] | The inventory exists. Move the missing file and line citations and the split of the gap, dead and duplicate rows. |
| [#3019] | CLI release watch: daily 05:30 UTC notes fetcher, Haiku impact triage, and … | Keep, next | No entry was stored in the last seven days: find out why. Then the items from [#2943]. |
| [#3021] | Observability (OTLP 1/2): IaC Grafana Tempo store, Alloy OTLP receivers … | Keep, next | Switch trace export on, record one live trace in Grafana, then arm the missing-trace alert. |
| [#3022] | Observability (OTLP 2/2): end-to-end task, review, Fleet Comms, and CI … | Keep, next | Spans for PR creation, queue, closeout and CI jobs, and one end-to-end trace. Needs [#3021]. Takes over [#3129]. |
| [#3024] | Directive follow-through: issue-linked lu-driver-state guards … | Keep, later | Guards for issue-linked owner orders, the owner-orders route, the digest twice a day and the backfill. Nothing is built. |
| [#3027] | Placed read-only tasks on the second server cannot save artifacts or send … | **Merge into** [#3162] | Code is released. Move one read-only canary on the second server that saves a file and sends a question. |
| [#3030] | Placed worktrees lack site packages and peer Sources verification needs the … | **Merge into** [#3162] | Code is released. Move one placed coordinator turn and one placed site write. |
| [#3037] | Clarify AGY read-only Fleet delivery wording (P3 from #3036) | Keep, later | Two wording fixes for AGY read-only tasks. Small enough to join the next change in that file. |
| [#3039] | Release reviews run before CI ends and an incomplete review blocks the head | **Completed** | All criteria met ([#3041]). Two narrower follow-ups are in [#3042]. |
| [#3042] | Review lineage and release CI wait: accept later same-head approval, judge … | Keep, next | Both defects are open: accept a later approval on the same head, and use the rebound check rows. |
| [#3045] | Sandboxed reviewers can run the reviewed repository tests | **Completed** | All criteria met ([#3075], released). |
| [#3051] | Every task reports its changes; telemetry flags any change it did not report … | **Completed** | Met, with AC-01 deliberately changed by [#3202]: a missing report is now a warning, not a refusal. |
| [#3062] | Finish retiring Monitor routes: product opsec recipes and docs, then the … | **Completed** | All criteria met ([#3071] and [learn-ukrainian#14130](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14130), released). |
| [#3066] | Release train tracker: one standing issue for every cut, install and adoption | Keep, next | Standing release tracker. Add the lines for 0.1.142 (withdrawn), 0.1.143 and 0.1.144, and let the release tool write them. |
| [#3072] | Dictionary lookups: cache resolve_store per store instead of per call | **Completed** | All criteria met ([#3137], released). Record its two residuals before closing. |
| [#3073] | Tool readiness check: daily measured tool test for every role on both servers | Keep, next | The Monitor has no recorded run. Switch the timer on, record one run on both servers, and count tools per role. |
| [#3076] | Codex structured output refused: nested $defs in the dispatched output schema | **Completed** | All criteria met ([#3079], released). |
| [#3080] | Server disk retention: task records, temp folders and stale branches cleaned … | **Merge into** [#3169] | Same goal: disk kept low by a schedule. Move the seven days below the disk limit and the sweep over all four repositories. |
| [#3081] | Retire the learn-ukrainian and kube-dojo API UIs once their features live in … | Keep, next | Decide the proposed dispositions, open one issue per move, then retire both pages. Takes over [#3018]. |
| [#3082] | Fable 5.2 only in the last 36 hours before a Claude reset, on unspent pools … | Keep, later | A guarded setting with one test per refusal reason, then a log over three windows. |
| [#3089] | AGY account sandbox: task store and ownership ledger read-only, custody … | Keep, later | A reviewed design first, then both stores read-only in the account sandbox. |
| [#3091] | CTO seat: unread worker mail always wakes the session; idle seat alerts the … | **Merge into** [#3179] | Same wake-up, already released. Move the drill; the owner alert (AC-03) belongs to the external alert drill in [#3195]. |
| [#3093] | Dispatcher: reserve the write slot between admission dry-run and launch | Keep, next | A reservation between check and launch, with race and expiry tests. Takes over [#3132]. |
| [#3094] | Git hooks: skip the pre-commit framework when the checkout tracks no config | **Obsolete** | The repository tracks `.pre-commit-config.yaml` since [#3146], so the case this issue handles no longer occurs. |
| [#3095] | Archived task records: compress settled records and read them back everywhere | Keep, later | Audit the readers, then compress old task records and read them back everywhere. |
| [#3096] | Merge-queue review gate ejects approved PRs when GitHub replaces the candidate | **Completed** | All criteria met ([#3100]). The separate false report by the keeper is [#3149]. |
| [#3098] | News that affects a site becomes a tracked update issue automatically | Keep, later | Relevance rules, the affected-page lookup, and one issue per news item. [#3019] must work first. |
| [#3103] | Route dispatches by job kind to the most unspent eligible pool | Keep, next | The dispatcher picks the model from the job kind and asks for a reason for a pin; then the report per job kind and model. |
| [#3110] | KubeDojo coordinator slots for Gemini Neon and GPT Sol (gemini-kube-dojo … | Keep, next | The code is in 0.1.144. The CTO seat runs the two dry runs and records them, then close. |
| [#3111] | Telemetry gaps: unknown lead times up to 20%, unrecorded settlement causes … | Keep, next | `rework_after_merge` still has no recorded source: give it one or drop it. Then check the telemetry page live. |
| [#3122] | Clear the open pull request backlog across the four project repositories | **Completed** | All criteria met ([#3123], [#3125]). Landing the PRs was [#3163] and [#3253]. |
| [#3129] | Merge-group results reach task traces for failed and successful attempts | **Merge into** [#3022] | Merge-group results are one of the spans [#3022] lists. Move the test that fails when the owning task gets no span. |
| [#3132] | Tool-readiness probe leaves no refused task record when a slot is taken … | **Merge into** [#3093] | The slot reservation in [#3093] removes this race. Move the test for a slot lost in mid-launch. |
| [#3135] | Catch recurring bug classes with lint before review | **Completed** | All criteria met ([#3138], [#3143], [#3144], [#3145], [#3146]). |
| [#3149] | Merge-queue keeper reports a merged PR as ejected | Keep, now | [#3292] stops the false report for merged PRs. AC-02 is left: an unknown merge-group run must be reported as unknown. |
| [#3151] | [EPIC][epics] Stabilize first: machinery side (overflow 7) | Keep, later | Open root of the stream. Both criteria are met; it stays open so that new issues have a parent. |
| [#3154] | Page-check browser cannot start in the read-only worker sandbox | Keep, later | One supported sandboxed browser start for read-only workers, with a canary. Takes over [#2655]. |
| [#3160] | Route Claude work to Opus 5.6 and admit Sonnet 5.6 | Keep, now | Land [#3249] (review seat to Opus 5.6), then release, install and record the dry runs. |
| [#3162] | Server 2 runs only part of the fleet: missing model catalog and account … | Keep, now | The second server must run every model and account the first one runs, including AGY tasks that need Sources, and site dependencies. |
| [#3163] | Open pull requests: land or close every stale PR, then cap open PRs per lane | **Merge into** [#3200] | The old PRs were settled in [#3253]. Move the cap of open PRs per lane. |
| [#3164] | Clean workspace: worktrees only for live tasks, branches only for open PRs … | Keep, next | Remote branches only for open PRs (142 branches and 20 open PRs on 23 December), and the second server in the count. |
| [#3165] | Account pacing: route each job to the AI account furthest behind its weekly pace | **Merge into** [#3103] | AC-02 (choose across providers by pace) is the enforcement part of [#3103]. Move AC-01, the dated file of account facts. |
| [#3166] | Orders reach workers: coordinators read their inbox, and the CTO verifies … | Keep, next | Refuse a child start while orders wait, alert the sender after 15 minutes, and fixed inbox check points. |
| [#3167] | Task status must match delivery: a task whose PR merged is not reported as … | Keep, now | Land [#3299] (a placed worker whose PRs merged is done), then check a day of task records. |
| [#3168] | Issue backlog: close duplicates and obsolete issues, from 353 open to under 100 | Keep, now | This table. Apply the verdicts, give each kept issue an owner, and count again. |
| [#3169] | Disk retention runs on a schedule on both servers, with an alert when it stops | Keep, now | Schedules, the 48-hour alert, the count of root-owned folders, and main-server disk use below 70%. [#3297] is open. |
| [#3170] | Foundation fixes before scaling the builds again (tracking) | Keep, now | Tracking issue of the council plan. It closes when [#3191] to [#3200] close. |
| [#3171] | Dispatch derives brief headers, card sections and repository keys itself: no … | Keep, next | All seven criteria: the dispatcher derives headers, card sections and repository keys itself. |
| [#3173] | Move remembered rules into code, config and CI; eval or delete the rest | Keep, next | The rule inventory, ten rule checks as code, an eval for the rules that stay, and one deletion PR. |
| [#3178] | Ideas round: three models propose bold improvements for our projects | Keep, next | The three proposals and the comparison are in. Give each picked idea its own issue, then close. |
| [#3179] | CTO seat wakes itself when work is waiting (no more idle hours) | Keep, now | Confirm the timer is on and the start script arms it, run the drill (wake within 20 minutes; none when nothing waits), and finish the runbook. |
| [#3183] | Claude capacity after the promotion: measure the cost of one accepted lesson … | Keep, next | Measure the Claude cost of one accepted biography, A1 lesson and history lesson, then one page for the owner. Due before 4 January 2027. |
| [#3191] | Council P1: Finished fixes do not reach the servers | Keep, now | Two scheduled releases in a row reach both servers with no manual step. |
| [#3192] | Council N4: Pacing & holiday window | Keep, now | Projected waste below 10% for both Claude accounts by 25 December. Read on 23 December: 12.2% and 21.4%. |
| [#3193] | Council N2: Server-2 parity | Keep, now | The second server does at least 40% of eligible work over 48 hours, and one placed edit goes through review to merge. |
| [#3194] | Council N7: Coordinator lifecycle | Keep, now | Every live coordinator reports its context use; on 23 December most reported none. Then the hand-off drill in under 60 seconds. |
| [#3195] | Council N5: CTO bottleneck & alerting | Keep, now | Seven days without a long idle gap, median inbox wait under 5 minutes, an outside alert drill. Inbox-wait alerts still fired on 23 December. |
| [#3196] | Council N6: Hardcoded config | Keep, now | Slices S01, S10 and S14 of `docs/refactor/slices.md` are finished. Next are the slices for models, accounts, pools and hosts, then the live drill. |
| [#3197] | Council N9: Project-agnostic progress | Keep, now | One progress page for every project from configuration. It builds on [#2949]. |
| [#3198] | Council N10: Disk, cleanup & CLI speed | Keep, now | Main-server disk below 65%, a complete disk count, branches that match open PRs, and faster `dispatch list` and reviewer choice. |
| [#3199] | Council N1: Admission storm | Keep, now | Refused starts for capacity under 2%, failed admissions under 5% and failed runs under 8%, over 24 hours. Depends on [#2996]. |
| [#3200] | Council N8: Backlog & PR hygiene | Keep, now | No approved, green and unheld PR waits longer than 24 hours, and at least 65% of PRs pass their first review. |
| [#3207] | Security: protect the fleet against the five compromise routes for agent hosts | Keep, now | A threat model and fixes per attack route. Not checked further here: the evidence is not public. |
| [#3219] | Run all Bash guards in one process: each agent command costs about 2 CPU … | Keep, now | Claude runs one guard process ([#3232], [#3258]). Land [#3286] (Codex) and [#3288] (AGY), then measure processor time on both servers. |
| [#3220] | CTO seat housekeeping: smaller context, current rules, no leftovers | Keep, now | The rules core is 11.7% shorter and the CTO skill 18.7%; the target is 30%. Decide the conflicting rules listed there, then finish or accept the miss. |
| [#3221] | Agent housekeeping: one clear, current set of prompts and skills for every lane | Keep, now | Land [#3269] and [#3270]. The result is then 27.8% less text against a target of 30%; accept it or cut more. |
| [#3222] | Codebase housekeeping: remove dead machinery code, with proof per deletion | Keep, now | All deletions are merged. Report the PR test time before and after, or accept the report, then close. |
| [#3227] | Worker test runs bypass the test-slot pool: the second server reached load 79 | Keep, now | Slots for every worker test run are merged ([#3240], [#3260]). Land [#3246] (Monitor), release, and report one hour of load. |
| [#3229] | False drift alarm: a scheduled fast-forward of a checkout is reported as an … | Keep, now | The fix is merged ([#3261]). Left: release it and see seven days without a false alert. |
| [#3233] | Checking a placed worker every second uses more CPU than the worker | Keep, now | The code is merged ([#3238], [#3245]). Left: measure ten placed runs after the release (under 2% of the processor). |
| [#3253] | Land, replace or close every machinery pull request older than a day | Keep, now | All 20 PRs are settled. Close when [#3277], [#3281] and [#3294] have merged and the old branches are gone. |
| [#3255] | Publisher: allow the KubeDojo design preview workflow | Keep, now | Only AC-04 is left: one real preview run through the publisher after the next release ([#3268]). |
| [#3259] | Placed workers can only have one PR reviewed at a time … | Keep, now | Only AC-04 is left: one worker on the second server gets two open PRs reviewed after the next release ([#3267]). |
| [#3283] | Move large test runs to GitHub CI and Claude cloud sessions | Keep, next | The trial is done. Left: the setup script, one command, the worker instructions, a site build and the before and after share. |

## Proof for the completed issues

| Issue | Criterion | Proof |
| --- | --- | --- |
| [#1705] | AC-01 | The replay in [#1736] reports the nine product test nodes before publication, and a normal cut passes. `affected_product_tests` runs in `lu_machinery/release_cut.py` before the tag. |
| [#1705] | AC-02 | [#1736] was approved at head `5efb68d2` with a green CI Gate and merged as `aff982f08`. |
| [#2040] | AC-01 | The scheduled daily runs from 17 to 22 December each report pass or a named fail for the fleet, SSH, HTTP and reply rows. None reports unknown. |
| [#2040] | AC-02 | [#2227] and its companion changes were approved at the merged heads, with no failed check. |
| [#2256] | AC-01 | Net lines: [#2260] −25, [#2274] −25, [#2288] −2. Together 52 of 403,030 raw lines, about 0.013% against 5%: missed. Each PR body has its delta, census and held-out result. |
| [#2256] | AC-02 | All three PRs have an approval at the merged head and a green CI Gate. |
| [#2884] | AC-01 | `test_every_ssh_call_carries_the_configured_liveness_bound` in `tests/dispatcher/test_hands_ssh.py`. |
| [#2884] | AC-02 | `test_read_from_a_server_that_disappeared_is_repeated_and_the_task_settles` in the same file, with a peer that stops answering. |
| [#2884] | AC-03 | The quiet-read and slow-upload tests in the same file outlive the bound without a cut. |
| [#2884] | AC-04 | [#3084] was approved at head `413ef410` with a green CI Gate; merge `c358225f7` is in v0.1.143. |
| [#2907] | AC-01 | `test_ac01_mail_arriving_while_workers_run_ends_wait` in `tests/fleet_comms/test_seat_wait.py`. |
| [#2907] | AC-02 | The same file tests workers found without a list, also one started after the wait began. |
| [#2907] | AC-03 | `test_ac03_held_delivery_does_not_end_wait_repeatedly` in the same file. |
| [#2907] | AC-04 | The doubt, unreadable-body and failed-journal cases in the same file all reach the seat and acknowledge nothing. |
| [#2907] | AC-05 | `seat_wait.file_routine_mail` in `lu_machinery/config/fleet_communications.yaml`, with a test. |
| [#2907] | AC-06 | [#2912] was approved at head `ee1c9fe6` with a green CI Gate and merged as `b8425f429`. |
| [#2939] | AC-01 | `test_owner_wait_add_refuses_page_reference_without_link` in `tests/test_driver_tracker.py`. |
| [#2939] | AC-02 | The Monitor list renders the links; `tests/api/test_journal_router.py` checks them, and the phone layout has full-size touch targets. |
| [#2939] | AC-03 | Read live on 23 December: three open asks, none names a page, so no link is missing. |
| [#2939] | AC-04 | [#2976] was approved at head `510626b7` with a green CI Gate, merged as `b69ca05de` and released in 0.1.138. |
| [#2985] | AC-01 | `test_advisory_continue_on_error_failure_does_not_invalidate_infrastructure_evidence` in `tests/test_ci_recovery.py`; [#3046] shows it failing before the fix. |
| [#2985] | AC-02 | `test_failed_test_node_in_any_run_invalidates_infrastructure_evidence` in the same file. |
| [#2985] | AC-03 | [#3046] was approved at head `62e1f98f` with a green CI Gate and merged as `b2d004762`. |
| [#3017] | AC-01 | `GET /api` serves the grouped index. `test_index_lists_exactly_the_active_routes_the_app_serves` in `tests/api/test_route_contracts.py` fails when a route drifts. |
| [#3017] | AC-02 | The URL map is in `agents_extensions/shared/rules/workflow.md`; `test_url_map_names_served_operations_and_covers_every_route_group` keeps it aligned. |
| [#3017] | AC-03 | [#3274] was approved at head `39d4fc5f` with a green CI Gate and merged as `9cb41e826`. The reviewer was gpt-6.2-sol, not Claude as the criterion says, because Claude wrote the change. |
| [#3039] | AC-01 | `lu_machinery/release_cut.py` waits for green CI on the head and puts the results in the review brief ([#3041]). |
| [#3039] | AC-02 | An incomplete reply without findings is refused by `lu_machinery/review/record_cf_verdict.py`, so a later review of the same head can be recorded. |
| [#3039] | AC-03 | `test_unfinished_empty_review_cannot_veto_later_approval_on_same_head` and `test_pending_release_ci_never_consumes_review_dispatch`. |
| [#3039] | AC-04 | [#3041] was approved at head `9f469115` and merged through the queue as `3ead89721`. |
| [#3045] | AC-01 | `tests/dispatcher/test_review_tools.py` runs a real pytest inside the reviewer sandbox. |
| [#3045] | AC-02 | [#3075] records one run each for Codex, Claude and AGY of a named test file, three passed each. They were functional runs, not reviews of record. |
| [#3045] | AC-03 | [#3075] was approved at head `06c8de50` and merged as `66e5bb1ca`. |
| [#3051] | AC-01 | Replaced on purpose. [#3052] refused a task without a report; [#3202] and [#3291] made that a warning, because finished work was being marked as failed. `test_bad_change_report_never_fails_a_verified_deliverable` pins the new rule. |
| [#3051] | AC-02 | Files, outside writes and protected-path fingerprints are recorded per task and exported in the trace ([#3052], [#3085]), with tests per source. The trace carries counts, not file names. |
| [#3051] | AC-03 | `tests/dispatcher/test_core_delivery_scope.py` raises the alert for an undeclared change and none for a matching report. |
| [#3051] | AC-04 | [#3052] and [#3085] were approved and merged; the export is in v0.1.144. |
| [#3062] | AC-01 | [learn-ukrainian#14130](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14130) merged; a search of the product Monitor pages finds none of the removed routes. |
| [#3062] | AC-02 | [#3071] removed the three stubs; `tests/api/test_route_contracts.py` pins 404 for GET and 405 for POST. |
| [#3062] | AC-03 | Both PRs were approved at the merged heads with green checks. |
| [#3072] | AC-01 | `lu_machinery/storage/topology.py` caches by path, change time and mount, as the ruling in the issue allows ([#3137]). |
| [#3072] | AC-02 | Two tests in `tests/repo_contracts/test_store_resolver.py`: no second partition scan, and no stale answer for a changed path. |
| [#3072] | AC-03 | The benchmark in [#3137]: median 0.35 ms before and 0.25 ms after; 242 partition scans before and none after. |
| [#3076] | AC-01 | [#3079] moves every definition to the top level and rewrites the references. |
| [#3076] | AC-02 | `test_providers_never_send_nested_or_dangling_schema_references` runs over every packaged schema. |
| [#3076] | AC-03 | 0.1.142 was cut with the fix and later withdrawn for another reason. The 0.1.143 notes record a passed canary for Codex, Claude and AGY. |
| [#3096] | AC-01 | [#3100] replayed the failing run with its original commits and got the same refusal on the old code. |
| [#3096] | AC-02 | `lu_machinery/ci/queue_review_gate.py` lets a replaced candidate pass and still refuses a missing review ([#3100]). |
| [#3096] | AC-03 | `tests/ci/test_queue_review_gate.py` covers the four cases, and hosted run 50668729614 passed with two queued PRs. Since the fix, 106 gate runs passed and none failed on the review step. |
| [#3122] | AC-01 | `docs/research/2026-12-20-pr-backlog-machinery.md` (17 PRs) and `docs/research/2026-12-20-pr-backlog-content.md` (13 PRs) give each PR a decision and its evidence. |
| [#3122] | AC-02 | The closed PRs carry a comment that names the reason or the successor; both reports hold the successor briefs. |
| [#3122] | AC-03 | Both reports have a table of counts per repository, before and after. |
| [#3135] | AC-01 | `lu_machinery/lint/ruff_ratchet.py` with a baseline that may only shrink; `docs/research/2026-12-21-lint-plan.md` lists one real defect per rule set. |
| [#3135] | AC-02 | `lu_machinery/lint/lint_test_dates.py`, with tests that name the defect class. |
| [#3135] | AC-03 | `docs/runbooks/review-to-lint.md`, the `finding_class` record field, and the ranked classes in the lint plan. |
| [#3135] | AC-04 | The checks are steps in the existing jobs of `.github/workflows/ci-gate.yml` and hooks in `.pre-commit-config.yaml`. |

## Closing comments

Post each one as it stands; GitHub turns the numbers into links. The words "merged there" and "are now" are true only after the open criteria have been moved, so move them first.

### Completed

**[#1705]**

> Completed. The release cut now runs the product tests that a release changes before it publishes, and the replay of 0.1.87 reports all nine nodes (#1736). This issue stayed open as the release tracker; that is now #3066.

**[#2040]**

> Completed. All four rows are bound, and each scheduled daily run from 17 to 22 December reported pass or a named fail, never unknown (#2227 and its companion changes). The separate row for received messages is still unsteady and stays with #2779.

**[#2256]**

> Completed, with the target missed. The run removed 52 net lines of 403,030, about 0.013% against a goal of 5% (#2260, #2274, #2288). Dead-code removal went on in #3222, which took out about 3,600 lines.

**[#2884]**

> Completed. Every SSH call of the dispatcher now notices a server that disappeared, a read is repeated, and a slow but healthy call is not cut (#3084). It is in release 0.1.143.

**[#2907]**

> Completed. One command waits for mail and workers and files routine reports, and anything doubtful still reaches the seat (#2912, repaired in #2965). Both are released.

**[#2939]**

> Completed. A question that names a page is refused without a link, and the Monitor shows the links (#2976, released in 0.1.138). On 23 December none of the three open questions named a page, so no link was left to fill in.

**[#2985]**

> Completed. A failed advisory job no longer blocks the evidence for an infrastructure failure, and a failed test still does (#3046). Two things left are recorded on #2862: whether one recovery may cover all broken runs of a head, and a rerun that an advisory check may still block.

Before closing, write on [#2862]: (1) may one recovery allowance cover all broken runs of a head; (2) `run-rerun` may still refuse because of an advisory check that is still red.

**[#3017]**

> Completed. `GET /api` lists every active route, and the rules carry a short URL map that a test keeps in line with the live routes (#3274). It reaches the servers with the next release.

**[#3039]**

> Completed. A release review now starts only after green CI, and an unfinished reply without findings no longer blocks the head (#3041). Two narrower defects from the same review are in #3042.

**[#3045]**

> Completed. Reviewers in the sandbox can run the tests of the reviewed repository, shown once each for Codex, Claude and AGY (#3075). It is released.

**[#3051]**

> Completed. Each task's real changes are recorded and exported, and a change that the task did not report raises an alert (#3052, #3085). One rule changed on purpose: a missing report is now a warning, because refusing it marked finished work as failed (#3202, #3291).

**[#3062]**

> Completed. The product recipes and pages no longer name the retired routes, and the three stubs are gone, with a test for the 404 and 405 answers (learn-ukrainian/learn-ukrainian.github.io#14130, #3071).

**[#3072]**

> Completed. A repeated dictionary lookup no longer scans the disk partitions, and the median lookup fell from 0.35 ms to 0.25 ms (#3137). Its two small residuals are recorded on #2862.

Before closing, write on [#2862]: (1) a local store that changes all the time can be refused; (2) the pages on store location are out of date.

**[#3076]**

> Completed. The schemas sent to Codex keep all definitions at the top level, and a test covers every packaged schema (#3079). The release canary passed for Codex in 0.1.143.

**[#3096]**

> Completed. The queue gate no longer ejects an approved PR when GitHub replaces the candidate: since #3100, 106 gate runs passed and none failed on the review step. The false report by the keeper is separate and stays in #3149.

**[#3122]**

> Completed. Each PR open on 20 December got one decision with evidence, and the closes were made with a comment (#3123, #3125). Landing the rest continued in #3163 and #3253.

**[#3135]**

> Completed. The new lint rules run in the CI Gate and before each commit, with baselines that may only shrink, and a short procedure turns a repeated review finding into a rule (#3138, #3143, #3144, #3145, #3146).

### Duplicate

**[#14]**

> Duplicate of learn-ukrainian/learn-ukrainian.github.io#13636. That issue has the same purpose, is the registered root of the KubeDojo stream, and says that it replaces this one. No open sub-issue is left here.

### Obsolete (close as not planned)

**[#3094]**

> Obsolete. The repository has tracked its own `.pre-commit-config.yaml` since #3146, so the framework always finds a configuration and there is nothing to skip.

### Merge into another issue

**[#1432]**

> Duplicate of #1422, merged there. This slice has not started and cannot start before the scanner is measured in #1431. Its criteria are now a checklist in #1422.

**[#1433]**

> Duplicate of #1422, merged there. This slice depends on two earlier ones and has not started. Its criteria are now a checklist in #1422.

**[#1434]**

> Duplicate of #1422, merged there. The page needs the scan record from an earlier slice and has not started. Its criteria are now a checklist in #1422.

**[#1532]**

> Duplicate of #3151, merged there. This root holds GitHub's maximum of 100 sub-issues, so nothing new can be linked here. Its open sub-issues are now under #3151.

**[#1677]**

> Duplicate of #3196, merged there. The names and paths are slices S09 to S12 of the configuration plan in `docs/refactor/slices.md`, and one of them finished in #3212. The compatibility rule and the CI check moved with it.

**[#1907]**

> Duplicate of #3151, merged there. This root holds GitHub's maximum of 100 sub-issues. Its open sub-issues, #1966 and #2044, are now under #3151.

**[#2145]**

> Duplicate of #3151, merged there. This root holds GitHub's maximum of 100 sub-issues. Its last open sub-issue, #2411, is now under #3151.

**[#2358]**

> Duplicate of #2798, merged there. It has the same work on load limits and routing overrides. The daily report of use per pool and activity moved to #3103.

**[#2425]**

> Duplicate of #3151, merged there. This root holds GitHub's maximum of 100 sub-issues. Its open sub-issues are now under #3151.

**[#2497]**

> Duplicate of #2506, merged there. The false refusals and the missed variable come from the same part of the guard, and three separate attempts ended unmerged (#3108, #3114, #3279). The three causes and their tests are now criteria of #2506.

**[#2655]**

> Duplicate of #3154, merged there. Both need one safe browser start inside the worker sandbox. The loopback-only rule and its test page are now criteria of #3154.

**[#2669]**

> Duplicate of #2506, merged there. This gap depends on the new guard design there. One refusal test for each arithmetic context is now a criterion of #2506.

**[#2705]**

> Duplicate of #3220, merged there. The author rule this issue wanted to copy has been overtaken by the move to Opus 5.6. #3220 now checks that all secondary pages name the same author.

**[#2799]**

> Duplicate of #3196, merged there. Models, prices, accounts and pools are slices S02 to S08 of the configuration plan in `docs/refactor/slices.md`. The proof with a third test account and a renamed pool moved with them.

**[#2876]**

> Duplicate of #3192, merged there. The pace that counts to a deadline (#3190) took the place of the daily allowance. The proof on one live day and the Claude target are now in #3192.

**[#2915]**

> Duplicate of #3191, merged there. The code criteria are met, but a release still needed a manual step. #3191 asks for exactly that result: two scheduled releases in a row with no manual step.

**[#2941]**

> Duplicate of #2798, merged there. Limits that a seat can adjust belong in the same checked settings file. The bounds, the expiry and the audit record are now criteria of #2798.

**[#2943]**

> Duplicate of #3019, merged there. Both describe the same daily watch of CLI releases. OpenCode, the versions per server, the quoted note lines and the morning report line are now in #3019.

**[#3010]**

> Duplicate of #3169, merged there. The retention rules for all agent CLIs are merged. The dry run, the live run and the freed space per server are now part of #3169.

**[#3018]**

> Duplicate of #3081, merged there. The inventory of the 76 routes exists, and #3081 decides what happens to them. The missing file and line citations moved there.

**[#3027]**

> Duplicate of #3162, merged there. The code is released. The one live check on the second server, saving a file and sending a question, is now part of #3162.

**[#3030]**

> Duplicate of #3162, merged there. The code is released. The two live checks, a placed coordinator turn and a placed site write, are now part of #3162.

**[#3080]**

> Duplicate of #3169, merged there. Both keep the disks low with a schedule. The seven-day disk check and the sweep over all four repositories are now part of #3169.

**[#3091]**

> Duplicate of #3179, merged there. The wake-up for unread mail is released and uses the same mechanism. The drill is now in #3179, and the alert to the owner is in #3195.

**[#3129]**

> Duplicate of #3022, merged there. Results of the merge queue are one of the spans that #3022 adds to the task trace. The test for a missing span moved there.

**[#3132]**

> Duplicate of #3093, merged there. A reserved slot between the check and the launch removes this race. The test for a slot lost in mid-launch moved there.

**[#3163]**

> Duplicate of #3200, merged there. The old PRs were settled in #3253. The cap of open PRs per lane is now a criterion of #3200.

**[#3165]**

> Duplicate of #3103, merged there. Choosing across providers by pace is the enforcement part of #3103. The dated file of promotions and temporary limits moved there.

[#14]: https://github.com/agentic-machinery/machinery/issues/14
[#1422]: https://github.com/agentic-machinery/machinery/issues/1422
[#1431]: https://github.com/agentic-machinery/machinery/issues/1431
[#1432]: https://github.com/agentic-machinery/machinery/issues/1432
[#1433]: https://github.com/agentic-machinery/machinery/issues/1433
[#1434]: https://github.com/agentic-machinery/machinery/issues/1434
[#1532]: https://github.com/agentic-machinery/machinery/issues/1532
[#1667]: https://github.com/agentic-machinery/machinery/issues/1667
[#1677]: https://github.com/agentic-machinery/machinery/issues/1677
[#1705]: https://github.com/agentic-machinery/machinery/issues/1705
[#1736]: https://github.com/agentic-machinery/machinery/issues/1736
[#1907]: https://github.com/agentic-machinery/machinery/issues/1907
[#1966]: https://github.com/agentic-machinery/machinery/issues/1966
[#2040]: https://github.com/agentic-machinery/machinery/issues/2040
[#2044]: https://github.com/agentic-machinery/machinery/issues/2044
[#2145]: https://github.com/agentic-machinery/machinery/issues/2145
[#2227]: https://github.com/agentic-machinery/machinery/issues/2227
[#2256]: https://github.com/agentic-machinery/machinery/issues/2256
[#2260]: https://github.com/agentic-machinery/machinery/issues/2260
[#2274]: https://github.com/agentic-machinery/machinery/issues/2274
[#2288]: https://github.com/agentic-machinery/machinery/issues/2288
[#2358]: https://github.com/agentic-machinery/machinery/issues/2358
[#2411]: https://github.com/agentic-machinery/machinery/issues/2411
[#2425]: https://github.com/agentic-machinery/machinery/issues/2425
[#2465]: https://github.com/agentic-machinery/machinery/issues/2465
[#2488]: https://github.com/agentic-machinery/machinery/issues/2488
[#2497]: https://github.com/agentic-machinery/machinery/issues/2497
[#2500]: https://github.com/agentic-machinery/machinery/issues/2500
[#2506]: https://github.com/agentic-machinery/machinery/issues/2506
[#2570]: https://github.com/agentic-machinery/machinery/issues/2570
[#2631]: https://github.com/agentic-machinery/machinery/issues/2631
[#2641]: https://github.com/agentic-machinery/machinery/issues/2641
[#2655]: https://github.com/agentic-machinery/machinery/issues/2655
[#2669]: https://github.com/agentic-machinery/machinery/issues/2669
[#2705]: https://github.com/agentic-machinery/machinery/issues/2705
[#2764]: https://github.com/agentic-machinery/machinery/issues/2764
[#2769]: https://github.com/agentic-machinery/machinery/issues/2769
[#2772]: https://github.com/agentic-machinery/machinery/issues/2772
[#2775]: https://github.com/agentic-machinery/machinery/issues/2775
[#2779]: https://github.com/agentic-machinery/machinery/issues/2779
[#2798]: https://github.com/agentic-machinery/machinery/issues/2798
[#2799]: https://github.com/agentic-machinery/machinery/issues/2799
[#2805]: https://github.com/agentic-machinery/machinery/issues/2805
[#2837]: https://github.com/agentic-machinery/machinery/issues/2837
[#2862]: https://github.com/agentic-machinery/machinery/issues/2862
[#2866]: https://github.com/agentic-machinery/machinery/issues/2866
[#2876]: https://github.com/agentic-machinery/machinery/issues/2876
[#2881]: https://github.com/agentic-machinery/machinery/issues/2881
[#2883]: https://github.com/agentic-machinery/machinery/issues/2883
[#2884]: https://github.com/agentic-machinery/machinery/issues/2884
[#2886]: https://github.com/agentic-machinery/machinery/issues/2886
[#2888]: https://github.com/agentic-machinery/machinery/issues/2888
[#2897]: https://github.com/agentic-machinery/machinery/issues/2897
[#2907]: https://github.com/agentic-machinery/machinery/issues/2907
[#2908]: https://github.com/agentic-machinery/machinery/issues/2908
[#2912]: https://github.com/agentic-machinery/machinery/issues/2912
[#2914]: https://github.com/agentic-machinery/machinery/issues/2914
[#2915]: https://github.com/agentic-machinery/machinery/issues/2915
[#2928]: https://github.com/agentic-machinery/machinery/issues/2928
[#2935]: https://github.com/agentic-machinery/machinery/issues/2935
[#2936]: https://github.com/agentic-machinery/machinery/issues/2936
[#2939]: https://github.com/agentic-machinery/machinery/issues/2939
[#2940]: https://github.com/agentic-machinery/machinery/issues/2940
[#2941]: https://github.com/agentic-machinery/machinery/issues/2941
[#2942]: https://github.com/agentic-machinery/machinery/issues/2942
[#2943]: https://github.com/agentic-machinery/machinery/issues/2943
[#2948]: https://github.com/agentic-machinery/machinery/issues/2948
[#2949]: https://github.com/agentic-machinery/machinery/issues/2949
[#2950]: https://github.com/agentic-machinery/machinery/issues/2950
[#2952]: https://github.com/agentic-machinery/machinery/issues/2952
[#2960]: https://github.com/agentic-machinery/machinery/issues/2960
[#2965]: https://github.com/agentic-machinery/machinery/issues/2965
[#2976]: https://github.com/agentic-machinery/machinery/issues/2976
[#2982]: https://github.com/agentic-machinery/machinery/issues/2982
[#2984]: https://github.com/agentic-machinery/machinery/issues/2984
[#2985]: https://github.com/agentic-machinery/machinery/issues/2985
[#2996]: https://github.com/agentic-machinery/machinery/issues/2996
[#3003]: https://github.com/agentic-machinery/machinery/issues/3003
[#3010]: https://github.com/agentic-machinery/machinery/issues/3010
[#3014]: https://github.com/agentic-machinery/machinery/issues/3014
[#3017]: https://github.com/agentic-machinery/machinery/issues/3017
[#3018]: https://github.com/agentic-machinery/machinery/issues/3018
[#3019]: https://github.com/agentic-machinery/machinery/issues/3019
[#3021]: https://github.com/agentic-machinery/machinery/issues/3021
[#3022]: https://github.com/agentic-machinery/machinery/issues/3022
[#3024]: https://github.com/agentic-machinery/machinery/issues/3024
[#3027]: https://github.com/agentic-machinery/machinery/issues/3027
[#3030]: https://github.com/agentic-machinery/machinery/issues/3030
[#3037]: https://github.com/agentic-machinery/machinery/issues/3037
[#3039]: https://github.com/agentic-machinery/machinery/issues/3039
[#3041]: https://github.com/agentic-machinery/machinery/issues/3041
[#3042]: https://github.com/agentic-machinery/machinery/issues/3042
[#3045]: https://github.com/agentic-machinery/machinery/issues/3045
[#3046]: https://github.com/agentic-machinery/machinery/issues/3046
[#3051]: https://github.com/agentic-machinery/machinery/issues/3051
[#3052]: https://github.com/agentic-machinery/machinery/issues/3052
[#3057]: https://github.com/agentic-machinery/machinery/issues/3057
[#3062]: https://github.com/agentic-machinery/machinery/issues/3062
[#3063]: https://github.com/agentic-machinery/machinery/issues/3063
[#3066]: https://github.com/agentic-machinery/machinery/issues/3066
[#3071]: https://github.com/agentic-machinery/machinery/issues/3071
[#3072]: https://github.com/agentic-machinery/machinery/issues/3072
[#3073]: https://github.com/agentic-machinery/machinery/issues/3073
[#3075]: https://github.com/agentic-machinery/machinery/issues/3075
[#3076]: https://github.com/agentic-machinery/machinery/issues/3076
[#3079]: https://github.com/agentic-machinery/machinery/issues/3079
[#3080]: https://github.com/agentic-machinery/machinery/issues/3080
[#3081]: https://github.com/agentic-machinery/machinery/issues/3081
[#3082]: https://github.com/agentic-machinery/machinery/issues/3082
[#3084]: https://github.com/agentic-machinery/machinery/issues/3084
[#3085]: https://github.com/agentic-machinery/machinery/issues/3085
[#3089]: https://github.com/agentic-machinery/machinery/issues/3089
[#3091]: https://github.com/agentic-machinery/machinery/issues/3091
[#3093]: https://github.com/agentic-machinery/machinery/issues/3093
[#3094]: https://github.com/agentic-machinery/machinery/issues/3094
[#3095]: https://github.com/agentic-machinery/machinery/issues/3095
[#3096]: https://github.com/agentic-machinery/machinery/issues/3096
[#3098]: https://github.com/agentic-machinery/machinery/issues/3098
[#3100]: https://github.com/agentic-machinery/machinery/issues/3100
[#3103]: https://github.com/agentic-machinery/machinery/issues/3103
[#3107]: https://github.com/agentic-machinery/machinery/issues/3107
[#3108]: https://github.com/agentic-machinery/machinery/issues/3108
[#3110]: https://github.com/agentic-machinery/machinery/issues/3110
[#3111]: https://github.com/agentic-machinery/machinery/issues/3111
[#3114]: https://github.com/agentic-machinery/machinery/issues/3114
[#3122]: https://github.com/agentic-machinery/machinery/issues/3122
[#3123]: https://github.com/agentic-machinery/machinery/issues/3123
[#3125]: https://github.com/agentic-machinery/machinery/issues/3125
[#3129]: https://github.com/agentic-machinery/machinery/issues/3129
[#3132]: https://github.com/agentic-machinery/machinery/issues/3132
[#3135]: https://github.com/agentic-machinery/machinery/issues/3135
[#3137]: https://github.com/agentic-machinery/machinery/issues/3137
[#3138]: https://github.com/agentic-machinery/machinery/issues/3138
[#3143]: https://github.com/agentic-machinery/machinery/issues/3143
[#3144]: https://github.com/agentic-machinery/machinery/issues/3144
[#3145]: https://github.com/agentic-machinery/machinery/issues/3145
[#3146]: https://github.com/agentic-machinery/machinery/issues/3146
[#3149]: https://github.com/agentic-machinery/machinery/issues/3149
[#3151]: https://github.com/agentic-machinery/machinery/issues/3151
[#3154]: https://github.com/agentic-machinery/machinery/issues/3154
[#3160]: https://github.com/agentic-machinery/machinery/issues/3160
[#3162]: https://github.com/agentic-machinery/machinery/issues/3162
[#3163]: https://github.com/agentic-machinery/machinery/issues/3163
[#3164]: https://github.com/agentic-machinery/machinery/issues/3164
[#3165]: https://github.com/agentic-machinery/machinery/issues/3165
[#3166]: https://github.com/agentic-machinery/machinery/issues/3166
[#3167]: https://github.com/agentic-machinery/machinery/issues/3167
[#3168]: https://github.com/agentic-machinery/machinery/issues/3168
[#3169]: https://github.com/agentic-machinery/machinery/issues/3169
[#3170]: https://github.com/agentic-machinery/machinery/issues/3170
[#3171]: https://github.com/agentic-machinery/machinery/issues/3171
[#3173]: https://github.com/agentic-machinery/machinery/issues/3173
[#3178]: https://github.com/agentic-machinery/machinery/issues/3178
[#3179]: https://github.com/agentic-machinery/machinery/issues/3179
[#3183]: https://github.com/agentic-machinery/machinery/issues/3183
[#3190]: https://github.com/agentic-machinery/machinery/issues/3190
[#3191]: https://github.com/agentic-machinery/machinery/issues/3191
[#3192]: https://github.com/agentic-machinery/machinery/issues/3192
[#3193]: https://github.com/agentic-machinery/machinery/issues/3193
[#3194]: https://github.com/agentic-machinery/machinery/issues/3194
[#3195]: https://github.com/agentic-machinery/machinery/issues/3195
[#3196]: https://github.com/agentic-machinery/machinery/issues/3196
[#3197]: https://github.com/agentic-machinery/machinery/issues/3197
[#3198]: https://github.com/agentic-machinery/machinery/issues/3198
[#3199]: https://github.com/agentic-machinery/machinery/issues/3199
[#3200]: https://github.com/agentic-machinery/machinery/issues/3200
[#3202]: https://github.com/agentic-machinery/machinery/issues/3202
[#3207]: https://github.com/agentic-machinery/machinery/issues/3207
[#3210]: https://github.com/agentic-machinery/machinery/issues/3210
[#3212]: https://github.com/agentic-machinery/machinery/issues/3212
[#3218]: https://github.com/agentic-machinery/machinery/issues/3218
[#3219]: https://github.com/agentic-machinery/machinery/issues/3219
[#3220]: https://github.com/agentic-machinery/machinery/issues/3220
[#3221]: https://github.com/agentic-machinery/machinery/issues/3221
[#3222]: https://github.com/agentic-machinery/machinery/issues/3222
[#3227]: https://github.com/agentic-machinery/machinery/issues/3227
[#3229]: https://github.com/agentic-machinery/machinery/issues/3229
[#3232]: https://github.com/agentic-machinery/machinery/issues/3232
[#3233]: https://github.com/agentic-machinery/machinery/issues/3233
[#3238]: https://github.com/agentic-machinery/machinery/issues/3238
[#3240]: https://github.com/agentic-machinery/machinery/issues/3240
[#3245]: https://github.com/agentic-machinery/machinery/issues/3245
[#3246]: https://github.com/agentic-machinery/machinery/issues/3246
[#3249]: https://github.com/agentic-machinery/machinery/issues/3249
[#3253]: https://github.com/agentic-machinery/machinery/issues/3253
[#3255]: https://github.com/agentic-machinery/machinery/issues/3255
[#3258]: https://github.com/agentic-machinery/machinery/issues/3258
[#3259]: https://github.com/agentic-machinery/machinery/issues/3259
[#3260]: https://github.com/agentic-machinery/machinery/issues/3260
[#3261]: https://github.com/agentic-machinery/machinery/issues/3261
[#3265]: https://github.com/agentic-machinery/machinery/issues/3265
[#3267]: https://github.com/agentic-machinery/machinery/issues/3267
[#3268]: https://github.com/agentic-machinery/machinery/issues/3268
[#3269]: https://github.com/agentic-machinery/machinery/issues/3269
[#3270]: https://github.com/agentic-machinery/machinery/issues/3270
[#3273]: https://github.com/agentic-machinery/machinery/issues/3273
[#3274]: https://github.com/agentic-machinery/machinery/issues/3274
[#3277]: https://github.com/agentic-machinery/machinery/issues/3277
[#3279]: https://github.com/agentic-machinery/machinery/issues/3279
[#3281]: https://github.com/agentic-machinery/machinery/issues/3281
[#3282]: https://github.com/agentic-machinery/machinery/issues/3282
[#3283]: https://github.com/agentic-machinery/machinery/issues/3283
[#3285]: https://github.com/agentic-machinery/machinery/issues/3285
[#3286]: https://github.com/agentic-machinery/machinery/issues/3286
[#3288]: https://github.com/agentic-machinery/machinery/issues/3288
[#3291]: https://github.com/agentic-machinery/machinery/issues/3291
[#3292]: https://github.com/agentic-machinery/machinery/issues/3292
[#3293]: https://github.com/agentic-machinery/machinery/issues/3293
[#3294]: https://github.com/agentic-machinery/machinery/issues/3294
[#3295]: https://github.com/agentic-machinery/machinery/issues/3295
[#3296]: https://github.com/agentic-machinery/machinery/issues/3296
[#3297]: https://github.com/agentic-machinery/machinery/issues/3297
[#3298]: https://github.com/agentic-machinery/machinery/issues/3298
[#3299]: https://github.com/agentic-machinery/machinery/issues/3299
[#3300]: https://github.com/agentic-machinery/machinery/issues/3300

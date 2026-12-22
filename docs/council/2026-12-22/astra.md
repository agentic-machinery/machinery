# Stop losing work between assignment and acceptance

**Astra’s advice on #3170 · 22 December 2026**

**Change the order.** Protect work already in progress, prove a job can finish wherever it starts, then increase starts. The CTO has made personal attention a dependency for routine work and proposes to feed that dependency faster. The setup rewards visible activity even when the same page comes back for another pass. Both failures waste scarce reviewer time.

## First three actions today

1. **The CTO and project leads should clear decisions first.** Give every waiting worker a decision owner and a deadline. Account for the KubeDojo workers through the existing supervisor. Stop new reviews of already accepted biographies and decide the five holds cited in [LU #14216](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14216) against their acceptance records. Preserve unrelated work and deliberate holds.
2. **The release lead should finish the placement release independently of the model change.** Trace #3177 through #3066. After authorized installation, prove one eligible job per affected repository and work type through review and settlement. Publish the failures by stage. Keep a failing combination out of rotation.
3. **The integration lead should turn #3170 into the working index today.** Link the ten rows below to existing tickets, assign one named person or seat per decision and set the next check. Use that list to finish the oldest blocked deliverables before opening more competing changes. Start the measurement window only when the checks in step 2 pass.

## What the evidence covers

I ranked failures by how much downstream work they can block or invalidate. Lost hours remain unknown. Proposed deadlines and tests below are targets.

At about 12:20 UTC I queried open issues and PRs separately with GitHub CLI, including drafts, with a limit of 1,000 per list. The public comparison uses Machinery, Learn Ukrainian and KubeDojo’s main site. I checked the infrastructure queue separately and excluded private data and the separate labs repository from this table. “Quiet” means no GitHub update since 15 December at 12:20 UTC. An update can be administrative.

| Public repository | Open issues | Over 7 days | Quiet issues | Open PRs | Held PRs | PRs over 7 days |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Machinery | 125 | 38 | 22 | 19 | 7 | 0 |
| Learn Ukrainian | 116 | 86 | 53 | 28 | 28 | 2 |
| KubeDojo site | 67 | 38 | 0 | 6 | 1 | 1 |
| Total | 308 | 162 | 75 | 53 | 36 | 3 |

Monitor’s capacity report for the 24 hours ending 12:19:31 UTC recorded 929 settled attempts. Of those, 578 were admitted and 351 had a recorded reason for never starting. The log flagged itself incomplete. These are observations of attempts. Retries can count twice and admission says nothing about acceptance. See `capacity()` in `lu_machinery/telemetry/query.py`.

I inspected my own dispatch record and aggregate Monitor data. **NOT CHECKED** against individual runs were the reported six-worker handoff, the longest wait of 50 minutes and the specific relay failures today. **NOT CHECKED** were promotion terms, sustained idle time, and the financial return on additional capacity. Issues and PR descriptions below document reports unless a separate check is given.

## Ten problems in order of impact

### 1. Ready work can disappear at admission

Capacity accounted for 267 of the 351 recorded constraints, versus two account checks. That difference makes admission the first place to investigate. It cannot tell us which resource was binding. #2996 describes callers having to resubmit. An empty slot does little good when the original request is gone.

**Dispatcher lead.** Reconcile #3057 with #2996 and #2960 before building another scheduler. Retain one request per approved brief and revision, with priority, expiry and a visible reason for waiting. Reserve capacity for reviews and recovery. **Proof** comes when a burst of duplicate requests survives a restart, a freed slot starts the oldest eligible request exactly once, and cancelled or superseded work never starts. Report wait time and unique completions by work type.

### 2. Routine decisions wait for the CTO

#3091 records a lost wake after compaction. #3180 reports nine settled tasks and 103 messages waiting. #3166 documents orders that went unread. A wake can get attention but cannot assign authority or prove action.

**CTO.** Delegate routine decisions within existing grants. Route exceptions to a named backup with authority, measure request to decision and require evidence of action. **Proof** requires a compaction drill with pending mail and a completed worker. Both reach an owner, every unanswered request escalates within 15 minutes, and a receipt alone cannot clear it.

### 3. Accepted work generates more work

LU #14216 reports roughly 40 tasks for one biography and 20 for another. Publication triggered a review, and fixes triggered publication again. All 28 open LU PRs carried a hold. The evidence ties only five cited PRs to this particular problem.

**LU lead.** Enforce the agreed acceptance record before scheduling. A newly evidenced defect needs an explicit reopening decision. **Proof** requires replaying publication and a cosmetic edit without another review, then tracing a genuine correction through exactly one authorized cycle. Report newly accepted items and reopens separately.

### 4. A merged fix earns credit before it works

The latest GitHub release and Monitor health both showed 0.1.143. Git history places #3172, #3180 and #3181 after that tag. #3177 was still open. #3180 concerns wake-ups. #3181 can divert unsuitable jobs, which by itself adds no usable capacity.

**Release lead.** Keep one owner through publication, adoption and observed behavior under #3066. **Proof** requires the running revision, a successful wake, a representative checkout and completed work on each eligible runner. A deliberately unsupported checkout must be declined before launch. Track merge-to-working time and retain a tested rollback.

### 5. A worker can start without a way to finish review

There were 41 review setup constraints. Their individual causes are **NOT CHECKED**. #2948 describes a late placement refusal. Separately, `fleet_comms/peer_relay.py` checks child ownership, branch and current head. A start check cannot guarantee those identities survive the round trip.

**Review infrastructure lead.** Carry the original assignment through launch, wait and verdict recording. Retry elsewhere only on proof nothing launched. **Proof** requires a placed writer to obtain one recorded verdict on the pushed head without CTO help. A lost reply must recover the same review. A foreign child or moved head must still fail.

### 6. Handoff can leave active work without a decision maker

#2952 asks for current context occupancy. In `dispatcher/host_admission.py`, an unsettled child can keep a predecessor’s claim held. That prevents two supervisors but leaves a gap if the first stops taking decisions too early.

**Supervisor lead.** Treat unknown occupancy as a warning, stop new starts early and drain outstanding decisions under the current owner. Escalate a stranded turn through the existing recovery procedure. **Proof** requires a drill with unknown context, running children and a delayed result. Every result is consumed once, every wait has an owner and exactly one successor takes over after verified settlement.

### 7. The queue measures age and activity instead of unresolved decisions

Only three of 53 public PRs exceeded a week, yet 36 were held. All 38 older KubeDojo site issues had recent updates. A seven-day sweep misses fresh holds and can consume two days classifying active work. #3167 also reports failed runs whose work had landed.

**Integration lead.** Use #3170 as an index, with one linked issue per cause, impact, owner, next decision, due time, blocker and proof of recovery. Keep execution, merge, adoption and acceptance separate. **Proof** means every hold has a reason and decision date, every overdue decision escalates, and a failed cleanup after merge shows both facts without restarting the work. Reject daily closure quotas and the raw count target in #3168.

### 8. Switching a model mixes operations with policy

The [inventory](../../refactor/hardcoded-parameters.md) found 5,672 literals and 1,194 matches to configured values. A match alone proves no defect. #3185 counts 2,501 under different rules. #3186 and #3182 both touch the catalog. At this base, `validate_override_authority` in `config_layer/schemas.py` pins the entire lane list. #3186 changes packaged defaults and leaves that check untouched.

**Configuration lead.** Reconcile both PRs. Use the [existing configuration layer](../../refactor/config-design.md) for certified choices, validate the merged settings, expose the effective revision and retain the last good one. Keep eligibility and council membership separately governed. **Proof** requires a reversible switch on the same installed build, rejection of an uncertified choice and unchanged historical review attribution.

### 9. The progress bar answers the wrong question

The live `/projects` page returned HTTP 200. Its milestones feed listed both learning projects. Its `renderGoalProgress` divides closed issues by total issues. That cannot tell a reader how many lessons passed. #3105 proposes KubeDojo coverage. The [UI inventory](../../research/2026-12-20-api-ui-inventory.md) records conflicting readiness measures.

**Monitor lead.** Extend that page under #2949 and #3081. Each configured project supplies units, eligible total, accepted, published, blocked, revision, timestamp and evidence links. **Proof** requires matching independent samples from both projects, showing stale or missing inputs as unknown and adding a fixture project through config alone. Retire each old view only after checking its consumers and reconciling discrepancies.

### 10. Monitoring work can itself consume too much capacity

#3185 reports 19.64 seconds and 1,607 MiB for a running-task listing. Independent reproduction is **NOT CHECKED**. In `dispatcher/cli.py`, the list command observes every returned record before filtering by status. History therefore adds work to a question about current activity.

**Dispatcher lead.** Reuse the active inventory where complete and preserve reconciliation of crashed runs. **Proof** requires identical results on a fixed corpus including stale and crashed tasks, lower elapsed time and peak memory, and bounded cost as archived history grows.

## What I would change in the draft

Keep the release, a single problems index and a daily report. Reject a blanket preference for one runner. Rank eligible destinations by expected completion time, including review capacity. Compare comparable work over 48 hours with eligible demand, refusals, completed outcomes and cost per accepted unit. If there was no suitable demand, the trial is inconclusive.

Separate the seat upgrade from any change to council membership. A new model can require certification and a release. Choosing among certified models should be routine.

Monitor’s routing budget showed weekly Claude headroom at 12:24 UTC, with short-window readings missing. Use the promotion to clear work that has a reviewer and a clear finish. Under #3165, prefer the eligible account furthest behind pace after reserving review capacity. Keep offer expiry and reset times distinct. Compare accepted lessons per unit of usage before and after the offer under #3183.

Report accepted output, reopened work, oldest unanswered decision, time waiting for capacity and missing evidence alongside usage. The CTO owes an explanation and a corrective action when those numbers diverge.

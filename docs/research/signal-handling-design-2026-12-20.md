# Signal handling: design for council review, 2026-12-20

**For:** the council (`gpt-6.3-astra`, `gemini-4-neon-high`). **Status:** proposal; nothing here is built or approved.
**Input:** the signal inventory of 2026-12-20, [PR #3064](https://github.com/agentic-machinery/machinery/pull/3064) at
head `13d2b04b32b3`. That PR is open and its last head is unreviewed, so this document re-checked the facts it relies on.

This repository is public. Host names, addresses, alert routing, rule thresholds and live
readings of alerts, load or worker placement are left out on purpose; the CTO holds them.

## 1. Recommendation

Build one small control loop with three parts, and route everything through it:

1. **A signal registry** (`lu_machinery/config/signals.yaml`). Each signal has an owner, a handler in code, a runbook, a
   check that proves the repair worked, and an escalation time. CI fails when a signal has no entry.
2. **A handler loop** (one timer, every five minutes, no model calls). It reads the signals, runs the registered handler
   within fixed limits, checks the result and escalates what it could not fix.
3. **An append-only action ledger** (one Postgres table beside the project journal). It records what was seen, decided,
   done, checked and sent. The retro and audits read it.

Alerts go to **Fleet Comms and email**. Add **Discord** as the phone push for the "act now" level only, carrying a case
number and no detail. Add one **outside heartbeat**, because nothing on a dead server can report its death.

An owner-raised problem closes only when its cause is fixed **and** a registered detector and handler are shown to catch
the same state again.

Start with the eight problems in the inventory. One has a proven code defect (section 8, row 4), and one can be handled
by calling a command we already have (row 1).

## 2. The problem

Signals exist, but nothing is bound to act on them. Three measurements from today show it:

| Measurement | Result | Source |
| --- | --- | --- |
| Firing alerts | Several have been firing for days with no recorded decision (#2897 found the same on 17 December) | `GET /api/ops/v1/alerts` |
| Alert rules that name an owner and an action | 132 of the 133 rules that could be parsed have an `action` text; 132 have a specific owner | private rule files, parsed today; 4 of 22 files did not parse |
| Finished formal reviews, 18 December 21:20Z to 20 December 12:17Z | 136 finished. 126 have a row in the publication ledger: median delay 1.9 minutes, 90th percentile 2.5, maximum 111.6, four above 30. Ten have no row. Of those, **five have no verdict on the pull request for the reviewed commit**, four have one that this check could not tie to the task, and one was posted and only its row is missing | Monitor task API joined to `batch_state/model-stats/publications.jsonl`, then the ten pull requests |

The second row corrects an impression the inventory can leave. It reports 129 rules without a runbook reference, but
those rules do name an owner and an action. What is missing is anything that **performs** the action, **checks** it or
**records** it. More alert text will not help.

The third row shows the typical failure. The normal path works within three minutes, and the exceptions wait until a
person notices. One review named by the owner finished at 08:55:21Z and was recorded at 10:04:18Z, 69 minutes later. The
other finished at 08:56:11Z; at 12:17Z it had no ledger row, and its pull request had no comment or review.

### Inventory summary

| Surface | Count | Today |
| --- | ---: | --- |
| Monitor routes that report health, alerts, pace, backlog or errors | 56 | Mostly read by pages. Several have no reader in code |
| Alert rules | 142 definitions, 139 names | Owner and action as text; 7 names have no display text |
| Timers that are not operating-system maintenance | 90 | 34 act on state, 16 notify, 40 only write a report |
| Delivery paths | 5 | Fleet Comms messages and pages that someone must open |
| Owner-raised problems | 8 | Section 8 |

The timer row adds up the inventory's three timer tables. It is a count of surfaces, not of distinct problems: one
generic "this job did not run" signal covers most timers.

### What already works and stays

- `lu_machinery/fleet/account_watch.py` forecasts unspent allowance, starts prepared work and sends each notice once.
- `lu_machinery/fleet_comms/coordinator_watch.py` and `bottleneck_alerts.py` deduplicate, re-arm, and treat an unreadable
  source as unknown instead of clear.
- `lu_machinery/orchestration/stalled_work.py` returns stranded work to its lane.
- The project journal (`driver_state.journal_entries`) is append-only in the database.

Each keeps its own state and its own idea of "sent". None records whether the problem went away. The design gives them a
shared registry and ledger; it does not rewrite them.

## 3. Established practice, and what we take from it

| Practice | What the source says | What we take |
| --- | --- | --- |
| Google SRE, [Monitoring Distributed Systems](https://sre.google/sre-book/monitoring-distributed-systems/) | Every page should be actionable and need intelligence; a page that merits only a robotic response should not be a page. Signals that no dashboard or alert uses are candidates for removal | A robotic response becomes a handler. A person is alerted only when the handler cannot finish. Unused signals are deleted, not registered |
| Google SRE, [Being On-Call](https://sre.google/workbook/on-call/) | A playbook entry is usually created with each alert, and playbooks go out of date as fast as production changes | `runbook` is a required field. The handler is the executable part, and the runbook covers what it cannot do |
| Google SRE, [Evolution of Automation](https://sre.google/sre-book/automation-at-google/) | Automation matures from manual steps to systems that need no intervention. The better design is the one that needs neither operator nor script | Fix the cause first. A handler is a backstop, not a licence to keep the defect |
| Google SRE, [Postmortem Culture](https://sre.google/workbook/postmortem-culture/) | Action items have a type (such as detect or mitigate), a priority, an owner and a tracking bug | An owner-raised problem needs a detect item and a repair item, each with an owner |
| Prometheus, [Alerting practices](https://prometheus.io/docs/practices/alerting/) | Keep alerting simple, alert on symptoms, and avoid pages where there is nothing to do | Few "act now" signals; causes stay as detail on the case |
| [Alertmanager](https://prometheus.io/docs/alerting/latest/alertmanager/) | Groups, deduplicates, silences, inhibits and routes alerts | We keep it for metric alerts and copy grouping and inhibition into the loop for the rest |
| Kubernetes [controllers](https://kubernetes.io/docs/concepts/architecture/controller/) and Kubebuilder [good practices](https://book.kubebuilder.io/reference/good-practices) | A control loop compares current with desired state and moves toward it; reconciliation must be idempotent | The loop reads state again on every tick, so a missed event or a restart loses nothing |
| PagerDuty, [automated incident handling](https://www.pagerduty.com/resources/automation/learn/best-practices-automated-incident-handling/) (vendor guidance) | Use access control per action, approval gates for destructive steps, circuit breakers, staging tests and a log of every automated action | The limits in section 5 |
| Certificate Transparency, [RFC 9162](https://www.rfc-editor.org/rfc/rfc9162.txt), and [Transparent Logs](https://research.swtch.com/tlog) | An append-only log does not prevent misuse; it makes misuse detectable by others | A hash chain, with its head sent outside the database every day |

We do not need a full transparency log. It solves mutual distrust between many parties; we have one operator and a
cooperative model in which deliberate acts are attributed, not blocked.

## 4. The signal registry

One file, `lu_machinery/config/signals.yaml`, schema `signal-registry.v1`. Example:

```yaml
- id: review-verdict-unrecorded
  source: {kind: ledger, ref: "task store + verdicts posted on the PR"}
  detector: lu_machinery.signals.detectors.reviews:unrecorded
  level: this-week            # act-now | this-week | record-only
  owner: cto                  # a registered lane
  handler: lu_machinery.signals.handlers.reviews:record_finished
  mode: act                   # observe | propose | act
  limits: {max_actions_per_hour: 10, cooldown_s: 600, attempts: 2}
  verify: {clears_within_s: 600}
  escalate_after_s: 1800
  runbook: docs/runbooks/review-verdicts.md#unrecorded-verdict
  review_by: 2027-03-20
```

- **`level`** uses the three levels of #2897. A record-only signal never notifies anyone.
- **`handler`** may be `manual`, with a reason and a `review_by` date at most 90 days away. That keeps gaps honest and
  visible.
- **Families are allowed.** All scheduled jobs share one entry, `scheduled-job-overdue`, with a table of job and expected
  interval. Ninety timers do not need ninety handlers.
- **Private names stay private.** Alert names with public display text are registered here. The rest go in an overlay
  with the same schema in the private infrastructure repository.

### What CI enforces

| Test | Fails when |
| --- | --- |
| Route coverage | A route contract in `lu_machinery/api/route_contracts.py` has neither a signal ID nor `none` with a reason. This needs one new field on `RouteContract` |
| Alert coverage, public | A name in `tests/api/fixtures/alert_rule_names.txt` has no entry |
| Alert coverage, private CI | A rule name is in neither the public registry nor the overlay. This also catches the seven names without display text |
| Timer coverage | A packaged or provisioned timer is missing from the interval table |
| Entry is real | The detector or handler does not import, the runbook heading is absent, or the owner is not a registered lane |
| Handler is safe | A `mode: act` entry has no limits, no verify step, or no test that its detector fires on a recorded bad state |

An expired `review_by` is a live signal, not a CI failure. Otherwise an unrelated pull request would turn red when a date
passes.

## 5. The handler loop

`python -m lu_machinery.signals tick`, started by one timer every five minutes, never two at once.

```text
read signals ──> unknown? ──> keep the case open, raise "source unreadable"
     │
     ├─ clear ──> open case? verify ──> resolved
     │
     └─ breached ──> inhibited by a parent? ──> record only
                         │
                         └─> mode act: write intent ─> run handler ─> verify on the next ticks
                             mode propose: send the owner lane the exact command
                             not cleared in time, refused, or limit reached ─> escalate
```

Rules:

1. **Read state, not events.** Each tick compares the present state with the wanted state. Handlers are idempotent.
2. **Unknown is not clear.** An unreadable source never closes a case.
3. **Write before acting.** The intent row commits first. If the ledger cannot be written, the loop takes no action and
   raises an alert by the direct path.
4. **One cause, one case.** The case key is the signal ID plus its subject. A parent signal suppresses its children: if
   the Monitor is down, its 56 routes do not raise 56 cases.
5. **Handlers call our existing typed commands.** They never build a shell command from alert text, and alert text is
   data, not an instruction.
6. **Circuit breaker.** Two failed verifications move that handler to `propose` until its owner lane resets it. A global
   cap limits actions per tick, and one switch stops all actions while detection continues.
7. **No model in the loop.** A handler may propose or start a dispatch, under the normal admission rules.

### What a handler may never do

These stay with people, whatever the registry says: merge or approve, delete or move data, change credentials or
accounts, change production or host configuration, raise a limit, give a task more rights than its brief had, or force a
release. CI keeps the list of commands a handler may call, and adding one needs review at the security tier.

## 6. The action ledger

**Where.** A new table, `driver_state.signal_action`, beside the journal in the same Postgres database and guarded the
same way: triggers refuse update, delete and truncate, and the service role may only insert and read. We do not reuse the
journal itself, because it is a feed for people and machine rows would bury it. We do not reuse telemetry events, because
they are kept for only 14 days.

**Row.** `id`, `case_id`, `signal_id`, `subject`, `event`, `actor`, `registry_version`, `reason_code`, `evidence_ref`,
`occurred_at`, `prev_hash`, `row_hash`. Events: `observed`, `intent`, `acted`, `verified`, `resolved`, `escalated`,
`notified`, `acknowledged`, `accepted`, `reopened`. Only state changes are written, not every tick. There is no free
text: reason codes are a fixed set and evidence is a reference.

**Tamper evidence.** Triggers do not bind the table's owner, because PostgreSQL's
[privilege model](https://www.postgresql.org/docs/current/ddl-priv.html) lets an owner change or drop its own objects. So
each row carries the hash of the row before it, and the daily email carries the newest hash and row count. Rewriting
history would then contradict a copy that the database cannot reach. `signals verify-ledger` recomputes the chain each
day and raises a signal if it breaks.

**Readers.**

- `GET /api/signals/v1`: open cases with owner, age, last action and next step. The current state is computed from the
  ledger, so there is no second status store.
- `GET /api/signals/v1/actions?since=`: the rows, for audits.
- The weekly process report and the retro get six numbers: cases opened, closed by code, closed by hand, escalated,
  median time to resolve, and causes seen again within 30 days.

## 7. Escalation and alert delivery

| Level | First | Not cleared or acknowledged | Then |
| --- | --- | --- | --- |
| act now | Handler, plus Fleet Comms to the owner lane | 10 minutes: the CTO seat | 30 minutes: owner by email and push, repeated at 45. Still unacknowledged at 60 minutes: recorded as a missed target, and repeated every hour |
| this week | Handler | `escalate_after_s`: owner lane through Fleet Comms | One day without a decision: the CTO seat, then the owner's daily email |
| record only | Ledger | nothing | Weekly count |

The owner is contacted directly only for things on the operator-only list, such as an expired sign-in, or when both
earlier steps failed. Rule 14 of #2897 wants "act now" seen within an hour, so the last step starts at
minute 30 and leaves half an hour for delivery and an answer.

**"Sent" is not "seen".** The ledger records the provider's acceptance as `notified`. Only a reply, an acknowledgement in
the Monitor or the signal clearing ends the escalation.

### Channels compared

Every option can reach a phone. Sources were read today; no service's uptime was measured, so reliability is a judgment
from how each one works.

| Channel | Reliability | Cost | OPSEC | Phone push | Setup |
| --- | --- | --- | --- | --- | --- |
| **Email** | Store-and-forward with retries; delay varies | Existing mailbox, or a small sending service | Readable by the mail provider | Yes, easy to miss | Low: one sending credential |
| **Fleet Comms** | Durable, with receipts, but on our own server | None | Internal | No | None |
| **Discord webhook** | Large hosted service; [limits change, so the sender must read the response headers](https://docs.discord.com/developers/topics/rate-limits) | Free | The URL contains a [secret token](https://docs.discord.com/developers/resources/webhook). Text messages are [not end-to-end encrypted](https://discord.com/blog/every-voice-and-video-call-on-discord-is-now-end-to-end-encrypted) | Yes | Lowest: one URL; Alertmanager has a [native receiver](https://prometheus.io/docs/alerting/latest/configuration/) |
| **ntfy** | Built for alerts, with [five priorities](https://docs.ntfy.sh/publish/). The project lists [iOS delivery problems](https://docs.ntfy.sh/known-issues/) | Free if we run it; hosted prices not checked | Good if we run it: the iOS relay gets only [a message ID and a hash of the topic address](https://docs.ntfy.sh/config/) | Yes; an iPhone must be able to reach the service | Medium: a new service open to the internet |
| **Matrix** | Depends on the chosen provider | Free if we run it | Best: encrypted rooms, and [push can carry only an event ID](https://spec.matrix.org/latest/push-gateway-api/) | Yes, through a push gateway | Highest: an account and a bot that handles encryption keys |
| **Telegram** | Large hosted service | Free at our volume | **Excluded.** Ukraine [banned it on official devices](https://www.securityweek.com/ukraine-bans-telegram-messenger-app-on-state-issued-devices-because-of-russian-security-threat/) in September 2024, after military intelligence reported that Russian services can read messages | Yes | Low |
| **Slack** | Large hosted service; [one webhook message per second](https://docs.slack.dev/apis/web-api/rate-limits) | Free plan shows [90 days of history](https://slack.com/help/articles/27204752526611-Feature-limitations-on-the-free-version-of-Slack) | Readable by the provider | Yes | Low, but a whole workspace for one reader |

**Recommendation: email plus Fleet Comms for everything the owner must see, and Discord for "act now" only.** Discord's
weakness is confidentiality, and we remove it by sending nothing confidential. Its strengths, phone push and almost no
setup, are what the second channel is for. ntfy is the better tool on paper, but self-hosting puts a new public service
on our servers, and its known iOS problems affect exactly the message that must arrive. Choose it if Discord proves
unreliable; the sender is one small adapter.

### What a message may contain

- **Discord:** level, case number, time in UTC. Example: `ACT NOW · case 142 · 10:02 UTC · open the Monitor`. No signal
  name, because "backup failed" tells an enemy when to strike.
- **Email:** the same, plus the public title and next step that the Monitor already shows. Security signals keep the
  short form.
- **Never:** server names, addresses, paths, account names, counts of security findings or log lines. The sender builds
  each message from fixed templates and runs `lu_machinery/api/opsec_scan.py` on it. On a finding it sends the short form.

### Two requirements on the sender

1. **Email must not depend on what it reports.** It may not need a model call, an agent session or a subscription
   sign-in. An expired sign-in has already stopped a seat (#2942); an alert that needed that sign-in would have
   failed with it.
2. **Something outside must notice silence.** After each successful tick, the loop pings an outside dead-man service,
   which alerts when the ping [does not arrive on time](https://healthchecks.io/docs/). Healthchecks.io offers
   [20 jobs free](https://healthchecks.io/pricing/). The ping is a random address with no content.

## 8. First slice: today's problems

The request names seven problems; the inventory lists eight. All eight are covered, so nothing depends on which seven
were meant. "Cause fix" comes first in every row; the handler is the backstop.

| # | Problem | What we found | Cause fix | Detector | Handler and mode |
| --- | --- | --- | --- | --- | --- |
| 1 | Finished reviews recorded late | The recorder posts the verdict on the pull request. Only reviews of record go to `batch_state/model-stats/publications.jsonl`. Recording is a separate command someone must run | Later: record at settlement, in the dispatcher | Formal review `done` for 10 minutes (four times the 90th percentile) with no trusted verdict on the pull request for that task and commit. A missing row alone proves nothing. Second reviews, voided chunks and carried approvals go to `verdict-receipts.jsonl` | **act:** run `record_cf_verdict`, which checks the head. For a posted verdict, run the recorder's one-PR import only if `publication_of` accepts its marker and the publication row is missing. A `BLOCKED` reply or a refusal goes to the author lane; policy forbids recording a `BLOCKED` that only waits for CI |
| 2 | Unspent allowance | Account Watch already forecasts, starts queued read-only work and notifies once per window. If its queue is empty, nothing follows the notice | Coordinators keep the queue filled | Existing forecast; queue empty with allowance expiring | **act** (existing): start queued work. New: escalate an empty queue after two hours and verify that the forecast falls |
| 3 | Host overloaded | A CPU-pressure rule exists. Admission already refuses work on memory pressure; CPU pressure is only observed (`docs/runbooks/admission-psi-shadow.md`) | Decide on CPU admission under #2960, with data | Existing rule, plus `GET /api/ops/v1/load-samples` | **propose:** name the largest consumers and their owners. Never kill a task |
| 4 | Idle host not noticed | **Proven defect: the reading cannot tell idle from busy.** `_atlas_load_is_active` (`lu_machinery/api/occupancy.py:383`) counts any load average of 1.0 or more as work, and `occupancy.py` never counts workers placed on a peer host. Example with made-up values: a host with load 1.2 and nothing to do reads `active`, and so does a host with three placed workers, shown with no occupants | Count placed workers and named jobs, then stop using load. In that order: dropping load first would mark a busy host idle | Existing empty-host item, once corrected | **propose:** tell the coordinators there is room. Placement already prefers a peer with headroom |
| 5 | Errors in the service journal | A burst rule exists. Slow, steady errors may stay below it; the rate was not measured | Per error, in its own lane | Daily count by unit and error fingerprint; new or doubled | **propose:** one case per fingerprint to the owning lane, reusing `lu_machinery/ops/error_digest.py` |
| 6 | Daily news intake not scheduled | Scheduling landed today; `GET /api/news` had no items yet when read | Finish #3019 | `scheduled-job-overdue`: no run in 26 hours that reported `ok` or `degraded`. The status comes from the run's own report (`lu_machinery/intake/runner.py`), never from the item count: a healthy run may find nothing | **act:** start the job once, then escalate. A `degraded` run is not overdue; it opens a this-week case of its own |
| 7 | Research started read-only | `--mode read-only` without a review or coordinator role becomes `research` (`lu_machinery/dispatcher/cli.py:921`). It cannot write the file its brief asks for, yet it settles as `done` if it replies at all, because delivery is not enforced for read-only work (`lu_machinery/dispatcher/worker.py:1442`) | Refuse at dispatch when a read-only task declares a file or pull request to deliver | The same declaration, checked at admission and again at settlement. The final status cannot be the signal: `no_deliverable` there only means an empty reply | **propose:** send the dispatcher the corrected command. Never restart with write access automatically |
| 8 | Retro follow-ups not done | `retro_ledger validate --as-of <date>` already exits 1 when rows are due. In this repository only a CTO recipe mentions it. Four of the five decisions of 13 December are open and unchanged since that day | None: the check exists and needs a scheduled reader | That command, daily | **propose:** one case per due decision to its owner, then the CTO seat |

Three of the eight (1, 2 and 6) can act by themselves from the start. The other five propose, because the right action
needs judgment or would widen a task's rights.

**Acceptance for the slice**

- Each detector is replayed against a recorded copy of the state that was missed, and fires.
- Each handler runs once for real, and its ledger rows show intent, action and verification.
- An injected failure of the ledger, the Monitor and the email sender each produces an alert and no unrecorded action.
- The owner receives one test alert on each channel and confirms it.
- After 14 days: cases opened, closed by code, escalated, and wrong alerts. Any handler with more than one wrong action
  goes back to `propose`.

## 9. From an owner-raised problem to a detector

1. The CTO seat opens a case, `signals problem add`, with a neutral one-line summary. The owner's own words are never
   stored, because the repository and its messages are public.
2. Within a day the case has an owner lane and an answer to one question: which existing signal should have caught this,
   and why did it not? The answer is one of `no signal`, `signal wrong`, `nobody acted` or `not delivered`.
3. The case closes only with all four:
   - the cause fix, merged and seen working where it was wrong;
   - a registry entry for the detector and handler;
   - a replay test: the recorded bad state makes the detector fire;
   - ledger rows from one real or injected run.
4. **Exception.** The CTO seat may close a one-off without a detector, with a reason. If the same cause returns, the
   exception is void and the case needs a redesign, as #2897 rule 9 says.

The retro reports two numbers: owner-raised problems this week, and how many a signal should already have caught. The
goal for the second is zero.

## 10. Fit with the rules in #2897

#2897 already sets approved rules for errors and warnings. This design is the mechanism for them, not a second
process. Three points need an explicit decision:

| #2897 says | Conflict | Proposed resolution |
| --- | --- | --- |
| No second store, no new bus | The ledger is a new table | Allow it. The rules require a decision, a limit and a date for each entry, and no present store holds them for good. Known bugs stay under the `known-issue` label. No new bus is added |
| New alert rules are a non-goal | Closing an owner-raised problem may add a detector | Allow only a detector tied to a real missed problem, and prefer correcting an existing signal, as in row 4 |
| A repair removes the cause and adds no further check | The closing rule requires a detector | Both hold: the cause fix is mandatory, and the detector proves it stays fixed. Retire it once code makes the state impossible and a test proves that |

Related work to reuse: #2941 (limits adjustable within bounds), #2942 (sign-in warnings), #3051 (reporting what a task
changed).

## 11. Migration

Each step is one pull request and is useful without the next.

1. **Fix the proven defect** in `occupancy.py`, with two tests: a host with a placed worker is busy, and a host with
   load but no worker and no named job is idle.
2. **Registry and CI tests.** Unhandled signals enter as `manual` with a review date. This gives the first true count.
3. **Ledger**: table, writer, chain check and the two routes. The schema change goes through the infrastructure lane.
4. **Loop in observe mode** for one week. It writes cases and takes no action; compare them with what people did.
5. **Delivery**: email, outside heartbeat, then Discord. This waits for the operator items in section 13.
6. **Turn on the three `act` handlers**, one at a time, starting with review recording.
7. **The five `propose` handlers**, and the owner-raised problem command.
8. **Connect the existing watchers** to the ledger, one per pull request, removing their private "sent" state when the
   ledger replaces it.
9. **Work down the `manual` list**: automate, keep with a fresh reason, or delete the signal.

Rollback at any step: set the switch to observe. The existing watchers and alerts keep working until step 8 replaces
them.

## 12. Risks

| Risk | Control |
| --- | --- |
| A handler makes things worse | Idempotent commands only, rate limits, circuit breaker, a week in observe mode, and the list in section 5 |
| Alert fatigue moves to a new channel | Push is for "act now" only. A warning that led to no action in 30 days is deleted (#2897 rule 10) |
| The registry becomes paperwork | CI checks that the code exists and fires, not that a text was written. Family entries keep it short |
| `manual` becomes a permanent excuse | Review date of at most 90 days; the count is in the retro |
| The loop dies silently | Outside heartbeat |
| The loop hides a defect by cleaning up after it | Repeated causes are counted, and the third time forces a redesign (#2897 rule 9) |
| Automatic recording publishes a wrong verdict | The recorder's own head and attestation checks stay in force, `BLOCKED` is excluded, and the loop never approves anything |
| A message leaks our weak moment | Fixed templates, case numbers only on Discord, and a scan before sending |
| The database owner rewrites the ledger | Detectable from the daily hash in the email, not prevented |

## 13. What stays manual

- Everything in section 5's "never" list, and all decisions about money, accounts, production and policy.
- Judging whether an error matters, choosing between cause fixes, and accepting a known bug.
- **Operator only, needed before step 5:** a sending credential for email, the Discord server and its webhook address,
  and the outside heartbeat account.

## 14. Questions for the council

Each has a recommendation; please approve, change or reject it.

1. **Ledger in Postgres beside the journal, or an append-only file?** Postgres. The file pattern exists
   (`lu_machinery/hygiene/tmp_sweep_ledger.py`), but a database adds restricted write rights and queries.
2. **One loop, or a handler inside each watcher?** One loop for new signals. Existing watchers join in step 8.
3. **May the loop record review verdicts by itself?** Yes for `APPROVED` and for rejections with findings; never for
   `BLOCKED`. It publishes the reviewer's verdict and adds no approval of its own.
4. **Amend #2897 as section 10 proposes?** Yes.
5. **Discord for "act now", with case numbers only?** Yes.
6. **Are 10 and 30 minutes right for "act now"?** Start there and adjust from the 14-day numbers.

**Alternatives rejected.** *Alertmanager alone:* it routes messages but neither repairs nor records, and most of the eight
problems are not metrics. *Rundeck, StackStorm or PagerDuty:* they bring the limits we want, but also another service or
vendor with rights on our servers, for one reader. *An agent that reads every signal:* it costs allowance, stops when a
sign-in expires, and is hard to audit. Agents belong behind the loop, for cases that need judgment.

## 15. Not established

- Whether the seven or the eight problems are the owner's list; all eight are covered.
- Why five finished reviews have no posted verdict. Three belong to one pull request whose head moved before recording, so
  for those the handler escalates instead of recording.
- The past host load and the journal error rate. Observe mode measures both before any threshold is set.
- Which phone system the owner uses. It matters only if ntfy replaces Discord.

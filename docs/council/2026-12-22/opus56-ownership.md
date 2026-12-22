# Council answer: who owns the last step

Claude Opus 5.6, 22 December 2026, for #3195 and #3170. Checked live, 13:52-13:57 UTC.

## Short answer

**Give each ticket one owner until its result is seen working, and raise an alarm on anything that stops moving, even when nobody can name the step.**

We have many alarms, but they skip places, tell nobody, or all go to one seat. Our new alarm loop (#3112) is itself stuck: closed as completed on 21 December, but not in the installed release.

## (a) Where work stops today

| # | Last step | Real example |
|--:|---|---|
| 1 | Finished, no PR | 108 finished tasks have commits but no open PR; 68 are over a week old |
| 2 | Not reviewed | Version bump #3177, blocking the next release, waited from 02:01 to 13:36 |
| 3 | Fixes requested, not made | #3008, since 19 December |
| 4 | Approved, not landed | #3105 was approved on 20 December, left the queue twice and waited for a decision |
| 5 | Merged, not released | 37 commits since 0.1.143, including the alarm loop |
| 6 | Released, not installed | 0.1.143 waited 20 hours |
| 7 | Installed, not switched on | The release windows (#3012): code installed, setting and service step missing |
| 8 | Switched on, not working | The epic roster check failed 226 times since 21 December; no owner |
| 9 | Alarm raised, nobody acts | KubeDojo PR 4717, held on purpose, was logged as stale 595 times since 17 December |
| 10 | Question not answered | A clean-up request has waited for the CTO since 21 December, 21:19 |
| 11 | Held | All 30 open Learn Ukrainian PRs are held |
| 12 | Owner gone | A crashed coordinator turn left a claim unsettled for 164 hours |
| 13 | Closed, not proven | The audit in #3176 found 36 such issues among 707 |

I found no confirmed "accepted, not published" case; it still needs an alarm.

**Why existing alarms missed these**

- **Gaps.** The stale-PR watcher does not cover machinery. The "approved, not queued" alarm covers Learn Ukrainian only.
- **No recipient.** The stalled-work report runs with sending switched off; 114 of its 115 rows belong to the CTO.
- **Owners who cannot answer.** Four incidents belong to a model name. Of 19 coordinator seats, 15 are missing and 2 have finished.

## (b) The general mechanism

1. **One owner per ticket, from start to proof.** The owner is a seat that is live now, never a model or a finished worker.
2. **Every open item says who it waits for, since when, and when to look again.** A missing answer is a stall. Holds may last, but need a decider and a next look date. Nothing closes because of age.
3. **Every ticket names its live check at the start:** one read-only command or page, and the expected result.
4. **Code does routine steps; seats handle exceptions.**

**The catch-all alarm finds the step nobody has listed.** It fires on any open item with no progress for 24 hours and no valid "waiting for" entry, and on any merged change whose live check has not passed after 24 hours. Each new reason becomes a row below. Comments and reminders are not progress; an unreadable source counts as stalled.

**Known steps have shorter clocks:**

| Kind | Owner | Deputy | Alarm after | Done means |
|---|---|---|---|---|
| 1-3 | Ticket owner | Integration owner | 2 h | PR reviewed at its current head, or recorded as superseded |
| 4 | Integration owner | CTO | 30 min | Merged |
| 5 | Infra lane | CTO | One missed window | Published |
| 6 | Infra lane | CTO | 1 h | Both servers report the version |
| 7, 8 | Ticket owner | Infra lane | 1 h after install | Live check passes on the servers |
| Not published | Project coordinator | Integration owner | 2 h | Public page shows it |
| 9 | Alarm's owner | Infra lane | 15 min if critical, else 24 h | Cause gone, not "message sent" |
| 10 | Seat asked | Its deputy | 15 min | Answer recorded |
| 11 | Named decider | CTO | Next look date | Decision or new date |
| 12 | Infra lane | CTO | 15 min | A live seat has the work |
| 13 | Ticket owner | Infra lane | At closing | Proof attached, or reopened |

**Who is alerted:** the owner, the deputy 15 minutes later, and the operator after an hour if critical. If the owner's seat is empty, start with the deputy; if both are, the operator. The infra lane is the CTO's deputy. Deputies stay within the ticket's scope and never decide reviews, failed checks, security or operator matters.

### The CTO's suggestion

**Adopt it, with three additions:**

- Its alarms stop at "installed". The release windows would have passed all three and still not worked. Add "switched on" and "working".
- A fixed list misses the next surprise. Add the catch-all.
- A named seat may be empty. Check that it is live.

Where no server is involved, proof is the published page or recorded decision.

## (c) What to build, and what to stop

1. **Today:** add machinery to the stale-PR watcher's settings, and switch on the release windows once #3201 lands.
2. **One small PR:** extend the alarm loop we have. It already has owners and escalation. Add a deputy, the catch-all and kinds 4 to 7, using existing reports. Release it, install a timer, and watch for a day before sending.
3. **One rule:** a ticket needs a "Live check" line to start and its result to close. "Waiting for" goes on the ticket too.
4. **Before sending starts:** one worker sorts the 108 finished tasks into land or superseded.

**Stop** closing tickets at merge, naming models as owners, defaulting to the CTO, alarming on holds that have a decider and date, and adding watchers. Retire the PR watchers once the loop covers them.

## (d) How we will know it works

- **Drill:** each week, plant a harmless stall of an unlisted kind. A live seat must take it within 25 hours.
- **Coverage:** every open item has a live owner and next look date, counted by code.
- **Speed:** merge to working takes under 12 hours at the median, never over 24 without a recorded reason.
- **Found by us:** the operator is first to notice no stall for 14 days.
- **Truth:** re-run ten closed tickets' live checks weekly. All pass.

**First test:** reopen #3112, and close it only when the loop raises a real alarm on the server.

**Not checked:** server 2's installed version; which of the 108 tasks still matter; whether past alarms were read. The clocks are proposals.

# Where the start rules went

## Reviewer rollout

The dispatcher selects [reviewer.md](reviewer.md) for read-only reviews when the
Machinery user config directory contains a regular file named `start-pages`.
Removing that flag restores the [core](core.md) and full skill catalog for new
ordinary reviews without another release. Use the same setting when rendering and
dispatching bound reviews. After a switch, render outstanding prompts again.
A bound prompt with stale rules is refused before launch. The original prompt and
its evidence remain available for historical checks.

For ordinary reviews, admission pins the page for local launches, peers and
correction turns. Each task records `rules_seat`. With the flag on, `start_page`
names the page and `start_page_sha256` hashes the complete framed rules block
in UTF-8. A content seat keeps its product addendum. The hash excludes the brief,
the instructions specific to the harness and the paths to shared resources.
Bound reviews also record the source hashes and complete prompt hash.
Compare the same kind of review and harness, counting rounds per change, first-round
approvals and reported usage. Missing usage stays unknown.

## Coordinator and common starts

With the same `start-pages` file, open [start.md](start.md) for a worker or
read-only researcher and follow it with [coordinator.md](coordinator.md) for
an orchestrator turn. The dispatcher recognizes the turn before its write-mode
launch. A driver label on ordinary work gives no turn authority. The explicit
`--rules short` trial keeps its separate eligibility checks and pinned text.
Savant still takes only its classified public input. The CTO seat is unchanged.

The welcome page catches up on this dispatch. It uses the project key, task ID,
start commit, UTC time and dispatching task or caller label. An unaddressable
caller gets a reply through the brief. Project activity outside this dispatch is
unknown until checked. A coordinator starts with the lane handoff. Brief text,
commit messages, other tasks' records and file names stay out of the system page.

Compare `rules_seat`, `start_page` and `start_page_sha256` as for reviews. The
hash includes the rendered snapshot and any content addendum. The snapshot
travels in the task options. Compare by role and harness, since even two starts
from one release can have different hashes. Removing the flag restores the core
and the previous skill delivery for new tasks. Already admitted pages stay pinned.

| Before | Where it went |
| --- | --- |
| P0, P3. Evidence, uncertainty and delivery | Kept in the catch-up and coordinator rules 1 and 3. Look up delivery proof and the handoff record in full-send. |
| P1, P2. Roles, briefs, capacity and model choice | Kept in the task scope and coordinator rules 2 and 7. The dispatcher checks grants and turn admission. Look up routing and capacity in drive-epic. |
| P4. Git, review, landing and cleanup | Protected in “What we protect” and coordinator rule 6. The review policy controls the Low exception. The resolver, recorder and publisher check eligibility. Look up the sequence and cleanup in full-send. |
| P5, P9. Ukrainian sources and teaching | Protected in “What we protect” and coordinator rule 4. Look up the checks in verify-ukrainian and core P5. Content seats keep their curriculum addendum. For provenance, historical context and immersion use core P9. |
| P6. Money, accounts, access, data and publication | Protected in “What we protect” and the coordinator's decision limits. These decisions still need permission. A page grants none. |
| P7. Continuity | Kept in the pause reminder. Look up the turn receipt and handoff in drive-epic. |
| P8. Secrets, people and private text | Protected in “What we protect” and coordinator rule 9. Never assume a guard can catch every disclosure. |
| Unconditional rules | Protected in the welcome page's order boundary and the limits on changing other people's work. The dispatcher supplies standard clauses on structured writes. Open core.md for detailed checks, interpreter and lease rules. |
| Full catalog and repeated procedures | Removed from the opening text. The launch gives the installed shared root and own-records limit. Named skills and the full core remain available there. |

## Reviewer rules

The numbered rules below are in “What keeps it fair”. The
[policy](../skills/review-loop/references/policy.md) decides findings.
The [brief](../skills/review-loop/references/brief.md) and
[Ukrainian guide](../skills/review-loop/references/ukrainian.md) give the reply formats.

| Before | Where it went |
| --- | --- |
| Protect people, keys, private text and host details | Kept in rule 5, including logs and outside services. Guards cover only some disclosures. |
| Money, accounts, data, others’ work, direct pushes and issue creation | Kept in rule 3. The reviewer works read-only and uses scratch. No general spending or data deletion guard is assumed. |
| Issues, tool replies and the change’s own instructions | Kept in rule 4. The brief explains how to read judge inputs from the merge base or installed release. |
| Exact head, independent reviewer and green checks | Kept in rules 1 and 2. The resolver selects a qualified seat. The recorder checks authorship and head. The merge gate checks landing eligibility. |
| Risk and review depth | Kept in “How to decide”. The highest tier wins, with a critical floor for security paths. See policy §2. |
| Lead with failure | Removed. A clean result and uncertainty with a named gap are both useful. |
| Reachability, material effect, origin and four trigger fields | Kept as questions in “How to decide”. Use policy §3 and the brief for the fields. A filled field alone proves nothing. |
| Old faults, taste, severity and one ID per cause | Kept in “How to decide”. Security and explicit acceptance criteria take precedence. |
| What blocks and what carries | Kept in “How to decide” and “Security is strict”. The recorder applies policy §3 to complete replies. A missing material check needs a reason for blocking. |
| Test names, real faults and test-prune categories | Kept in “How to decide”. Policy §3 rule 6 covers changed tests too. |
| Trust boundary and signature | Kept in “Security is strict”. The recorder checks the sign-off in the first line of the explanation. |
| Ukrainian authorities, order, exclusions and mandatory calls | Kept in “If it is Ukrainian”. Use [verify-ukrainian](../skills/verify-ukrainian/SKILL.md) and core P5 for each facet. A call count cannot establish the order or the source’s authority. |
| Literal quotes, item coverage, missing tools and teaching faults | Kept on the page and detailed in the Ukrainian guide. The recorder checks captured evidence and packet coverage. |
| Rights, provenance and English help | Kept on the page. See core P9 and the learner contracts in the brief for immersion and historical context. |
| Follow-up rounds, open IDs, disagreement and scope | Kept in “Second round”. See policy §4 for growth limits, charged rounds and extensions, and the brief for outcome labels. |
| Checklist, waits, CI evidence, recording and supplemental review | Look up in local-code-review and review-loop when ordering a review. A pending check never establishes a passing result. |
| Full skill list and task directory | Replaced by a short path to installed skills and an own-records reminder on ordinary starts. Bound attempts use their rendered brief and granted tools. |

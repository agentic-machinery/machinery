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

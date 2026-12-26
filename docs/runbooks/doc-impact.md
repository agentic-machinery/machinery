# Documents beside the code: advice to drop the merge check

Measured on 2026-12-26 for [#3535](https://github.com/agentic-machinery/machinery/issues/3535), measure 1.

**Advice: do not connect a check that compares code with documents before a merge.** The one we have would refuse
135 of 156 merges. The smallest useful one found one stale name in more than three weeks. Neither finds the kind of
fault that cost us work. Use the three cheaper means below.

This is advice. The [plan](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14138) was approved, so
dropping a part of it needs the same approval.

## What is there and what is missing

#3550 was closed after six review rounds. Every round left the same question open: when does an edit count as a real
change of a document, and not only a new date? Its successors #3567 and #3578 merged on 25 December, so the check exists.

| Part of the plan | State |
| --- | --- |
| Steps of a page in one file, protected against removal | Works in the lesson repository: `plans/workflow/*.json`, enforced by `scripts/review/teacher_read.py` |
| Record of what was done for a page | Works: the page history |
| Step tables made from the workflow files; `docs.find --file` | Built and callable. Neither this repository nor the lesson repository lists a table yet |
| Comparison of a change with its base: documents, mappings, decisions (`docs.policy --base`) | Built and tested. **Nothing runs it**, and the lesson repository has no settings file for it |
| Protection of decisions that are not steps of a page | Missing. Only the comparison above would give it |

The fault behind the postmortem is covered by the first row: a page step now stands in a file that CI reads, and
removing one needs the owner's decision.

## Three real cases from December

| Document | Merge that made it wrong, at the latest | Wrong for | Comparison (`docs.policy`) | Search for dropped names |
| --- | --- | --- | --- | --- |
| `_load-via-api.md` said that dispatch gives its rules only to read-only Claude runs | #2937, 17 December: reviewers get a start page | 6 days, until #3447 | Refuses, but does not name this document | Missed |
| `orchestrator-turn.md` told workers to send every message as `status` | #2912, 17 December: start notices got their own kind | 8 days, until #3547 | Refuses, but does not name this document | Missed |
| `docs/release.md` names a test that pins the hook commands | #3258, 22 December: the test was replaced | Still wrong on 26 December | Refuses, but does not name this document | **Caught** |

The comparison ran on each of these merges with today's settings added to both sides. It answers "document the changed
part or give a reason", the same sentence it gives to almost every merge. In the third case the author did
change `docs/release.md` in that merge, in another place, so even an exact mapping would have been satisfied.

## Measured on real merges

| Check | Merges | Result |
| --- | --- | --- |
| `docs.policy --base` as merged | 156, all since #3567 | Refuses 135 (87%). The plan's own limit for wrong stops is 5% |
| Ask for an update of every living document that names a changed file | 575, the last ten days | Fires on 322 merges, for 1,219 documents |
| Report a name that the code dropped and a living document still uses | 575, the last ten days | 4 reports: 1 right, 3 false alarms. Missed the two other cases above |
| The same, on days not used to build it | 557, 1 to 16 December | No report |

Limits of these numbers:

- The 135 refusals were not judged one by one. They show that the check asks almost everybody, not that all were wrong.
- "Missed" counts only the cases we know. Nobody has read every document after every merge.
- "Living" leaves out research, backlog, design and other dated records. The false alarms were two entries in a list
  of past security findings and one parameter of an outside API.

To repeat the first row, for each merge commit:

```bash
"$LU_PYTHON" -m lu_machinery.docs.policy --base "$MERGE^" --head "$MERGE" --json
```

## Why a check does not find it

In the first two cases the names stayed and the behaviour changed. A program sees that a file changed, not that
a sentence about it became false. To be safe it has to ask everybody, and an author who is asked every time writes
"no change needed" every time.

## The cheaper means

1. **What must not be lost stands in a file that a program reads**, not in prose. This is done for page steps. Do the same
   for the next decided step that gets dropped.
2. **The author searches the documents for what the change touches, and reads those places.** The clause `CLASS-FIRST` in
   every brief already asks for every other reader and copy. Add the word "document" to it. The search
   `git grep -n -e <changed file or name> -- '*.md'` leads to the first and third case, not to the second. Whether authors
   then do it is not measured.
3. **A wrong text is a finding, and it is deleted the same day.** This rule is in
   [agent-telemetry.md](agent-telemetry.md) since #3447.

## Left for the coordinator

- Correct the test name in `docs/release.md`: it is now
  `test_release_requires_the_combined_bash_guards_as_native_commands`.
- Add "document" to `CLASS-FIRST` in `lu_machinery/config/brief_clauses.yaml`.
- Decide with the council: remove the comparison from `lu_machinery/docs/policy.py` with its tests, and keep the step tables
  and the lookup, which have callers. The look back on 8 January then no longer covers this rule.

Open the question again if two wrong texts in one month cost work and a search for dropped names would have found
both. Then build that search as a report, not as a stop.

# Documents beside the code: advice to drop the merge check

Measured on 2026-12-26 for [#3535](https://github.com/agentic-machinery/machinery/issues/3535), measure 1.

**Advice: do not connect a check that compares code with documents before a merge.** The one we have would refuse
135 of 156 merges. It can name the right document only if somebody linked file and document beforehand, and then it
asks at every change of that file. The smallest check without links found one stale name in more than three weeks.
Use the three cheaper means below.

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

Each document gave a false statement after a merge that did not correct it.

| Document | Merge that made it wrong, at the latest | Wrong for |
| --- | --- | --- |
| `_load-via-api.md`: dispatch puts the rules only into read-only Claude runs | #2937, 17 December: reviewers get a start page when that switch is on | 6 days, until #3447 |
| `docs/release.md`: commands that set the old variable for the main folder to the product folder | #1639, 28 November: the release tool refuses that value where a host binding exists | 20 days, until #3006 on 19 December |
| `docs/release.md`: names the test that pins the hook commands | #3258, 22 December: the test was replaced | Still wrong on 26 December |

Would a check have caught them?

| Case | Comparison, today's settings | Comparison, if the changed file had been linked to the document | Search for dropped names |
| --- | --- | --- | --- |
| #2937 | Refuses, does not name the document | Names it, asks for an update or a reason | Missed |
| #1639 | Refuses, does not name the document | Names it, asks for an update or a reason | Missed |
| #3258 | Refuses, does not name the document | Names it, asks for an explanation of the edit | **Caught**, with the stale name |

The comparison is `docs.policy`. It ran on each merge with the settings added to both sides. With today's settings it says
"document the changed part or give a reason", as it does for almost every merge.

A link makes it ask the right question, but nobody had linked these files, and the price is known: the three links
(`rules_core.py`, `release.v1.json`, `release_cut.py`) would have asked at least 23 times in the last ten days, for two
wrong places. It never says which sentence is wrong, and any reason in one line satisfies it: the reviewer has to judge the reason.

## Measured on real merges

| Check | Merges | Result |
| --- | --- | --- |
| `docs.policy --base` as merged | 156, all since #3567 | Refuses 135 (87%). The plan's own limit for wrong stops is 5% |
| Ask for an update of every living document that names a changed file | 575, the last ten days | Fires on 322 merges, for 1,219 documents |
| Report a name that the code dropped and a living document still uses | 575, the last ten days | 4 reports: 1 right (#3258), 3 false alarms. Missed #2937 |
| The same, on days not used to build it | 557, 1 to 16 December | No report |

Limits of these numbers:

- The 135 refusals were not judged one by one. They show that the check asks almost everybody, not that all were wrong.
- "Missed" counts only the cases we know. Nobody has read every document after every merge.
- "Living" leaves out research, backlog, design and other dated records. The false alarms were two entries in a list
  of past security findings and one parameter of an outside API.
- The search for dropped names does not see an address or an option that the code puts together from parts.

To repeat the first row, for each merge commit:

```bash
"$LU_PYTHON" -m lu_machinery.docs.policy --base "$MERGE^" --head "$MERGE" --json
```

## Why a check does not find it

In the first two cases the names stayed and the behaviour changed. A program sees that a file changed, not that
a sentence about it became false. So it can only ask, and it has to ask often. We expect that an author who is asked
at every change soon answers "no change needed" without looking. That is a judgement, not a measurement.

## The cheaper means

1. **What must not be lost stands in a file that a program reads**, not in prose. This is done for page steps. Do the same
   for the next decided step that gets dropped.
2. **The author searches the documents for what the change touches, and reads those places.** The clause `CLASS-FIRST` in
   every brief already asks for every other reader and copy. Add the word "document" to it. The search
   `git grep -n -e <changed file or name> -- '*.md'` leads to the document in all three cases, without a list of links to
   keep. Whether authors then do it is not measured.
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

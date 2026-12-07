# Category PR body

One PR per category. Title: `test(prune): <category> - remove <n>, merge <m> tests (#<card>)`.
Fill every cell from a tool output of this run; write `unknown` with the reason for anything
not measured, never a guess.

```markdown
## Outcome
<n> tests deleted and <m> merged in category <slug>; merge-group pytest <before> -> <after>.

## Before / after
| Measure | Before | After | Source |
| --- | --- | --- | --- |
| Collected tests | <n> | <n> | evidence run <id> meta.json; PR collection |
| Merge-group pytest wall time | <median of 3> (runs <ids>) | <s> (run <id>) | CI Gate merge-group runs |
| Flaky reruns (window) | <k> (history over <runs>) | next weekly run | prune_evidence.py history |
| Fixed-sample mutation score | <killed>/<run> | <killed>/<run> | evidence run <id> compare.json |
| Focus mutants killed | <killed>/<run> | <killed>/<run> | compare.json; lost kills: <0> |

## Evidence table
| Test id | Category | Coverage | Mutation | History | Reason |
| --- | --- | --- | --- | --- | --- |
| tests/x/test_y.py::test_z | <slug> | dominated by `<id>` / no measured arc | <k> focus mutants, 0 unique kills | <failures>/<attempts>, <flaky> flaky | one line naming the concrete assertion |

## Kept after measurement
Tests proposed but kept (unique kill, unknown evidence, protected), each with its reason.

## Residuals
What the next weekly run picks up, with owner.
```

Add the `test-prune-evidence` label after the first push; cite the run id of the run on the
final head. A moved head needs a new evidence run before the numbers are quoted, except a head
that only restores deleted tests (SKILL.md step 6): cite the measured run and list the restored
tests.

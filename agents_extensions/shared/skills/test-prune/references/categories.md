# Categories

Each category names a test smell with a known cost and no matching bug-catching power. The
evidence each needs is in [evidence](evidence.md#decision-rules); the sources in
[research](research.md#test-smells).

| Slug | What it looks like | Why it carries little signal |
| --- | --- | --- |
| subsumed-by-coverage | measured arcs are a subset of one other passing test's | another test already runs the same code; mutation confirms it catches the same faults |
| config-echo | asserts a constant, default or config value equals its own literal | fails only when someone changes the value on purpose |
| lint-duplicate | checks imports, types, syntax or schema-required fields | Ruff, mypy or schema validation already fail on the same defect in CI |
| prose-pinning | asserts exact words, headings or line counts of Markdown, rules, skills, help or messages | a change-detector test: it fails on every edit and catches no behaviour fault |
| mock-tautology | asserts what a fake was told to return, or that a mock got the arguments the test passed | exercises the test's own setup, not the code's decisions |
| library-behaviour | tests Python, pytest or a third-party library | the library's own suite owns that behaviour |
| structure-pinning | pins DOM, HTML, JSON key order or snapshot text that no consumer reads | brittle to harmless refactors |
| duplicate-parametrization | cases or sibling tests that take the same path with no new branch or boundary | same arcs, same kills; keep one case per boundary |
| dead-code | tests a symbol no production path calls | protects nothing; remove with the code |
| slow-duplicate-integration | a slow end-to-end test whose assertions a unit test already makes | pays wall time for no extra kill |
| timing-flaky | depends on sleeps, wall-clock time or ordering races | fails without a defect; erodes trust in red CI |

Review rule: a new or changed test in any of these categories is a review finding the author
fixes or drops ([review policy §3, rule 6](../../review-loop/references/policy.md#3-findings)).
PR review judges from the diff and the checkout; the evidence in
[evidence](evidence.md#decision-rules) governs deleting existing tests.

## Protected

Never in a category PR without a named stronger replacement and evidence that it kills every
mutant the protected test killed:

- security guards: hooks, admission, credentials, sandbox and bubblewrap, launchers, write
  boundary and publisher, redaction and secret scanning;
- tests tied to a real bug: the test reproduces a defect named by an issue, autopsy, incident or
  fix commit (`git log --follow` on the test, `gh issue view`); a `#N` that names a feature or
  design issue is not a bug link;
- data-integrity: stores, ledgers, migrations, atomic writes, locks, idempotency;
- Ukrainian-correctness: forms, stress, Russianism checks, immersion bands;
- contracts between systems: schemas, exit codes, file formats or CLI output another component
  or repository reads.

## Merging

Merging weak tests into one stronger test is allowed when the merged test meets the same
evidence bar: it kills every focus mutant the inputs killed (`compare.json` shows no lost
kill), and one failure message still names the broken case (parametrize rather than loop).

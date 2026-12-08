# Research

What established practice says, and which rule of this skill each source supports.

## Mutation testing measures fault detection

- DeMillo, Lipton and Sayward, "Hints on Test Data Selection: Help for the Practicing
  Programmer", IEEE Computer 11(4), 1978: the mutation idea (competent programmer, coupling
  effect). Basis for "a test that kills no mutant of its target adds no fault detection".
- Jia and Harman, "An Analysis and Survey of the Development of Mutation Testing", IEEE TSE
  37(5), 2011; Papadakis et al., "Mutation Testing Advances: An Analysis and Survey", Advances
  in Computers 112, 2019: operator sets, equivalent mutants, cost reduction by sampling.
  Basis for the small operator set and the seeded sample.
- Just et al., "Are Mutants a Valid Substitute for Real Faults in Software Testing?", FSE 2014:
  mutant detection correlates with real-fault detection, independently of coverage. Basis for
  using kills, not coverage, as the deciding evidence.
- Ammann, Delamaro and Offutt, "Establishing Theoretical Minimal Sets of Mutants", ICST 2014:
  mutant subsumption. Basis for counting a deleted test's kill as lost only when no kept test
  kills the same mutant (unique kills).
- Petrović and Ivanković, "State of Mutation Testing at Google", ICSE-SEIP 2018; Petrović,
  Ivanković, Fraser and Just, "Practical Mutation Testing at Scale: A view from Google", IEEE
  TSE 48(10), 2022: mutation run per change on covered lines only, few mutants per line, results
  read by people in review. Basis for running only the tests that cover a mutant's line and for
  a per-PR focus sample.

## Coverage is not enough

- Inozemtseva and Holmes, "Coverage Is Not Strongly Correlated with Test Suite
  Effectiveness", ICSE 2014: once suite size is controlled, coverage predicts fault detection
  poorly. Coverage nominates; it never decides alone.
- Rothermel, Harrold, Ostrin and Hong, "An Empirical Study of the Effects of Minimization on the
  Fault Detection Capabilities of Test Suites", ICSM 1998: coverage-preserving minimization can
  lose much fault detection. Basis for the mutation gate on every coverage-based removal.
- Shi, Gyori, Gligoric, Zaytsev and Marinov, "Balancing Trade-Offs in Test-Suite Reduction",
  FSE 2014; Yoo and Harman, "Regression Testing Minimization, Selection and Prioritization: A
  Survey", STVR 22(2), 2012: reduction by one criterion loses detection that a second criterion
  (mutants) keeps. Basis for requiring both dominance and zero unique kills.
- Ivanković, Petrović, Just and Fraser, "Code Coverage at Google", ESEC/FSE 2019: per-change
  coverage is useful as a signal for reviewers, not as a target. Basis for reporting coverage
  without a coverage gate.
- coverage.py documentation, "Measurement contexts" (dynamic contexts per test, static contexts
  per process) and the `[run] core` setting: the recording method of `prune_pytest_plugin.py`.
- coverage.py documentation, "Measuring subprocesses" (a `.pth` file starts measurement in every
  Python process; `[run] patch = subprocess, fork, _exit, execv`): the start-up and exit points of
  the child hook. pytest-xdist runs each worker as its own process, so the worker that started a
  child is found through the child's parent chain.

## Test smells

- van Deursen, Moonen, van den Bergh and Kok, "Refactoring Test Code", XP 2001; Meszaros,
  "xUnit Test Patterns: Refactoring Test Code", Addison-Wesley 2007; Garousi and Küçük, "Smells in
  software test code: A survey of knowledge in industry and academia", JSS 138, 2018: the
  catalogue behind the categories (assertion roulette, eager and duplicated tests, fragile and
  over-specified tests, mystery guest).
- Google Testing Blog, "Change-Detector Tests Considered Harmful" (2015): tests that restate the
  implementation fail on every intended change and catch nothing. Basis for prose-pinning,
  config-echo and structure-pinning.
- Winters, Manshreck and Wright, "Software Engineering at Google", O'Reilly 2020, chapters 12
  ("Unit Testing": test behaviour through public APIs, avoid brittle tests) and 13 ("Test
  Doubles": prefer real implementations and state over interaction checks). Basis for
  mock-tautology and library-behaviour.

## Flaky tests

- Luo, Hariri, Eloussi and Marinov, "An Empirical Analysis of Flaky Tests", FSE 2014: async
  waits, concurrency and test order dominate root causes. Basis for the timing-flaky category
  and for fixing, not deleting, a flaky test that still has unique kills.
- Micco, "Flaky Tests at Google and How We Mitigate Them", Google Testing Blog, 2016: flaky
  results cost trust and engineer time. Basis for counting fail-then-pass runs as evidence.

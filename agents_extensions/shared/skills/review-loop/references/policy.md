# Review policy v2.2 (single source)

Approved plan REVIEW-GO-1128 (superseding C-4836 / v2.1). Rules and skills that mention
review tiers, findings or rounds point here; do not restate them.

## 1. Decide whether to build it

Before a brief: would the operator miss this if it never landed? If not, do not dispatch. A
simpler manual procedure beats new tooling.

## 2. Risk tier is set by the change

| Tier | Changes | Review before merge |
| --- | --- | --- |
| Trivial | Root documentation for people (README, CHANGELOG, LICENSE, SECURITY); the product's lock bump adopting a new lu-machinery release | Required CI green only; no review of record, no review-loop |
| Low | Deletions of unused code, test-only, data, `docs/**` | Required CI green + one quick red-team pass: one exact-head APPROVE from a qualified non-author reviewer (any family), `--risk low` |
| Medium | Ordinary code changes | Required CI + one cross-family review |
| High | CI workflows, launchers, publishing/merge gates, secrets/credential handling, security tooling, installers, dependency files, code that deletes or renames durable stored data | Required CI + one exact-head cross-family review. Resolve at `--risk high`. Security paths raise the risk to `critical`. |
| Ukrainian content | Learner-facing Ukrainian text | Independent reviewers with Sources, seated by the [Ukrainian profile](ukrainian.md); deletions of learner-facing content keep this tier |

The tier comes from the files changed, never from the author. The path-to-tier table lives in
one place, `lu_machinery/config/review_tiers.yaml`, and `lu_machinery/review/tiers.py` applies
it for the publisher's merge gate, the merge-queue keeper, the integration sweep, the queue's CI
review gate and the recorder's Low rule (`python -m lu_machinery.review.tiers` prints it). A PR spanning tiers takes the highest tier it touches, so one non-Trivial file makes the
whole PR non-Trivial. Deleting a High-tier path, learner-facing content or a Trivial doc keeps
that path's tier; only deletions of other unused code are Low.

**Trivial, exactly.** Every file is one of:

- a root `README`, `CHANGELOG.md`, `LICENSE` or `SECURITY.md` (the table's `trivial` list).
  Everything under `docs/` and every other text keeps its tier: code and agents read it as input
  or procedure (the review protocol, session handoffs, epics, the release procedure, the
  workstream registry, rules, skills and prompts), so no list of model-facing docs is complete;
- `requirements-machinery.lock` whose patch is one hunk from line 1 that replaces only the
  `lu-machinery==` line and its hashes, with a raised version. Any other line, a lowered version
  or a missing patch keeps the path's tier. CI installing the hash-pinned wheel proves the
  release exists. Machinery's post-release version bump (`pyproject.toml`, `package*.json`) is
  not Trivial: a patch cannot prove TOML or JSON scope.

Code comments are not Trivial; they keep their file's tier. A line that reads as a comment can
sit inside a string or a prompt, and only a full-file tokenizer could tell them apart. A recorded
rejection still blocks a Trivial head. A security-sensitive path, or anything the product deploy
policy calls learner content, is never Trivial.

**Low is one quick red-team pass.** The reviewer reports only break-it findings that meet
[§3](#3-findings), plus §3 rule 6 test findings. When §3's approval conditions hold, the reviewer gives APPROVE. Landing requires a recorded
APPROVE and the other merge gates.

The reviewer's risk is the `--risk` passed to the resolver: `high` or `critical` for a High-tier
change. Seat order and eligibility follow the review rotation in
[model-assignment](../../../rules/model-assignment.md). The rotation includes Sol, Opus, native
AGY Neon at every risk, including critical and security sign-off. Attested native
Grok joins that rotation when `review_scheduler.endpoints.grok.formal_review_eligible` is enabled.
The switch is currently false (#2133). For `code` and `infra` reviews the
security-path classifier (`lu_machinery/review/security_paths.py`) is a floor: a change touching
one of its paths, either name of a rename or a deletion included, is reviewed at `critical`
whatever risk was passed. Nothing lowers that floor.

One exact-head cross-family review per change (owner decision C-5345, 2026-11-12).

## 3. Findings

1. A finding blocks only when the reviewer shows at the reviewed head who or what reaches the trigger through a supported entry point in normal use and what material consequence follows. Normal use includes evidenced retries, interrupted writes, concurrency and recovery. Trace the supported producer to the failure. A location or a hand-built value alone cannot show reachability for malformed state written only by our own writers, values the upstream API never sends, or a hostile environment no actor can influence. Sub-millisecond display-only races, wider but successful reruns and wrong diagnostic text alone are immaterial. A supported operation that fails or reports the wrong outcome, a false CI pass and a red real job are material. Every P0-P2 finding states that trace as its `trigger`: the `actor`, the `entry_point` (an existing caller, config or data path; for learner content, the page's own instructions on its stated setup), the `producer` of the concrete input or state, and the `consequence`. Judge the trigger, not the fields: a finding with no reachable trigger is P3, a note that does not block, even with every field filled. So is a finding whose trigger is a hand-built value, a future author or caller, or an unnamed concurrent writer, unless the card is about that threat. When the card is about a feature that is off by default, that feature's own fault model is reachable. Security findings (rule 2), language blockers (rule 5) and test findings (rule 6) keep their own rules.
2. P0, P1 and security findings meet rule 1 too. A demonstrated security defect on untrusted data, ordering or state crossing a trust boundary blocks at any priority. Cite the less-trusted actor, input, consumer, failed control and impact. Only for these security findings must an author claiming exclusion cite the contract and the exact-head control that prevents the actor from influencing the input. Scope labels and assertions cannot prove exclusion. The critical review floor and independent review of material threat-model changes still apply.
3. Tag findings New or Pre-existing. Every P0-P2 finding states its `origin`: `new`, `exposed` or `worsened` when this diff introduces, exposes or worsens the defect, else `pre_existing`. An evidenced pre-existing defect outside the frozen obligation becomes an owned follow-up when the PR does not change its code and neither exposes nor worsens it: unless it is a security finding, rate it P3 and give the evidence as `outside_obligation`. A pre-existing defect blocks only when a frozen acceptance criterion requires its fix: leave `outside_obligation` null and name the criterion in `why_wrong`. Style advice stays out of findings. A frozen-scope breach goes to the coordinator for escalation to `claude-cto`. Name the boundary in the explanation, outside the defect list. A demonstrated regression from the same edit still qualifies.
4. Start the sweep from a demonstrated defect, trace its affected paths and group every evidenced occurrence under one stable ID for its root cause and violated invariant.
5. Approve when the acceptance criteria are verified and only eligible follow-ups or [carried findings](#4-convergence) remain. If required evidence is unavailable for a demonstrated path and potentially material consequence, name the evidence gap in a `BLOCKED` reply. A language blocker cites the Sources evidence for a learner-visible error or the applicable binding pedagogy contract and its demonstrated breach.
6. **Test findings.** A test the PR adds that does not name, in its name or docstring, the
   defect class it can fail for (`docs/best-practices/test-quality.md`) is a New P2 finding. So is a test the PR adds or changes that falls in a
   [test-prune category](../../test-prune/references/categories.md). Both apply in every round
   and at every tier, Low included. The missing class or the category is the evidence: rule 1's
   reachability trace does not apply. Cite the test and the missing class or the category slug.
   The author names the class, drops the test or rewrites it to assert behaviour; it is never carried. A test the PR leaves untouched is
   out of scope (the weekly test-prune run owns it). The categories, each with an example:
   - `subsumed-by-coverage`: a test that runs only code and assertions an existing test already covers. Cite that test.
   - `config-echo`: `assert DEFAULT_TIMEOUT == 30`.
   - `lint-duplicate`: asserting an import works, a type, or a field the schema already requires.
   - `prose-pinning`: asserting the exact words, headings or line count of a Markdown file, skill, rule or message.
   - `mock-tautology`: asserting a fake returns what the test told it to return, or that a mock got the arguments the test passed.
   - `library-behaviour`: testing that `json.loads` or a pytest feature works.
   - `structure-pinning`: pinning HTML, JSON key order or snapshot text that no consumer reads.
   - `duplicate-parametrization`: extra cases that take the same path with no new branch or boundary.
   - `dead-code`: a test of a symbol no production path calls. Cite the `git grep`.
   - `slow-duplicate-integration`: a slow end-to-end test whose assertions a unit test already makes. Name that unit test.
   - `timing-flaky`: a test that depends on a sleep, the wall clock or an ordering race.

   PR review judges from the diff and the checkout: cite the covering test, the `git grep` or the
   quoted line. A category you cannot show that way is not a finding; the measured evidence in
   [evidence](../../test-prune/references/evidence.md#decision-rules) governs deleting existing
   tests, not this rule.

**Severity calibration.** Every reviewer model applies the same rules. List the findings that
block first, then the carried P2s, follow-ups, and P3 notes. For code and infra reviews
(decision C-10586 part 1), only P0, P1, security findings (rule 2, at any priority), test
findings (rule 6, category `tests`, without a trigger), and P2 findings on `security_paths.py`
paths block. Non-security, non-rule-6 P2 findings outside `security_paths.py` carry in every
round and become follow-up tickets filed by `claude-cto`. The recorder also enforces rules 1
and 3: a blocking-rated P0-P2 finding blocks only when it gives all four `trigger` fields and
an `origin`, and that origin is not `pre_existing` with `outside_obligation` evidence; any
other P0-P2 finding is a follow-up that blocks nothing. A complete code or infra rejection
whose findings are all carried P2s, follow-ups, or non-security P3s is published as an
approval with them as residuals when the approval gates pass.

- P1 or `security_paths.py` P2, blocks: a supported command fails on state our own writer leaves after an interrupted
  write. P3: the same reader fails on a record built by hand with a field our writer never emits.
- P1, blocks: a gate passes when GitHub reports a required check as `cancelled`. P3: the gate mishandles
  a status value the GitHub API never sends.
- P2 outside `security_paths.py`, carries in any round: a reachable non-security medium defect in ordinary code
  (including one the diff exposes) is listed in the approval's residuals and ticketed by `claude-cto`. P3: an old
  defect elsewhere in a touched file whose code the diff does not change, reach or worsen, and that no criterion
  covers (`pre_existing`).
- P1 or `security_paths.py` P2, blocks: two writers that exist in the code update the same file without a lock.
  P3: a race that needs a second writer nothing starts.
- P2 outside `security_paths.py`, carries (P1 if it breaks a gate): a rule or skill tells the agent that loads
  it to run a wrong command. P3: hardening for an input that no existing caller, config or data path produces
  ("fails if a future caller passes `None`").
- Two follow-ups from real reviews, each first raised as a blocker. A request reader should
  classify a GraphQL rate-limit reply, but no caller of that reader sends GraphQL (machinery
  #2042 F1). A release-pause reader should validate the types of every task-record field and
  refuse an empty `run_nonce`, but only the dispatcher writes those records and it never writes
  such values (machinery #1720 F10). Neither names a real actor, entry point and producer.

## 4. Convergence

The default cap is three charged rounds per PR at every tier that requires review.
Repository overrides live in `review_budget_policy.yaml`. Only a review of record charges a
round: a dispatch that names its PR or review settings (`--pr`, `--review-profile`, `--risk`,
`--review-mode`, `--require-review-verdict` and the like) reserves a round at its head. A dispatch
typed only by `--review-author-model`, as an editorial or audit pin that picks a cross-family
reader, charges and reserves none and the budget never refuses it. A recognized
verdict charges that head before publication. A completed review with a nonempty reply also charges its head, including
when its verdict cannot be parsed. A settled attempt releases its reservation when the record
shows it yielded no verdict or completed review. Active attempts and unverifiable results keep
their reservation. The clean base merge, the repair round and the capability failure under
[Recording the verdict](#recording-the-verdict) do not count against the cap.
Scope closes after round 1. Later rounds check only open finding IDs, `not_applicable` evidence,
and fix-diff regressions against the frozen contract; newly noticed pre-existing findings that
the PR and fix neither introduce, expose, nor worsen become owned follow-ups, while P0, P1,
security findings, §3 rule 6 test findings (including on tests the fix adds or changes), and
P2 findings on `security_paths.py` paths still block. In every round, if every acceptance
criterion is verified and no P0, P1, security finding (current or inherited), §3 rule 6 test
finding, P2 finding on a `security_paths.py` path, or blocking P0/P1/security uncertainty
([§3](#3-findings)) remains open, the reviewer issues APPROVE and names each carried P2 ID
(and the recorder publishes a complete code or infra rejection containing only carried P2s,
follow-ups, or P3s as APPROVED with them as residuals); on `security_paths.py` PRs, approval
still requires an explicit exact-head `SECURITY_VERDICT: PASS` line from the qualified critical
reviewer. Escalate to `claude-cto` if any P0, P1, security finding, rule 6 test finding,
`security_paths.py` P2, blocking uncertainty, or unmet acceptance criterion remains at the cap.
When the cap prevents the next required round, send the findings ledger, rounds used, and full
PR head SHA to `claude-cto`. Name every unresolved blocker and its owner. The CTO may grant one
additional charged round on that open PR. From the CTO launcher session, run

```bash
"$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict extend-budget \
  --repository owner/name --pr 42 --reason 'Verify the fix for F2'
```

The command records the actor, time, reason, and one additional round in a PR comment. Repeating
the command with the same reason returns the original receipt. The worker reruns `budget-check`
on the same PR and carries the grant receipt and open findings into the next delta review. If
that round also reaches the cap with open blockers, the CTO records what the work is waiting for
or why it ends on the parent issue or ordered brief.

Each PR starts with its own budget. A `Supersedes #N` reference preserves history. If the CTO
orders a successor for another reason, carry forward its unresolved findings and require review
and CI on the successor's own head.

## 5. Recovery over gates

After a mistake: revert or fix forward and fix the cause at the source (code, test, lint rule or
one line in a skill). Do not add a new refusal check, wrapper or ritual for a single slip. The
mistake ledger's "escalate the control" ladder is retired.

## 6. Measures (weekly, CTO)

Rounds to pass (mean, share at 1 round), cost per landed PR by pool, revert rate. If reverts
rise, tighten the tier for that path; otherwise loosen with evidence.

## Recording the verdict

Resolve `PY` with the [review-loop setup](../SKILL.md#review-loop). Use `-I` to
keep the worktree off Python's import path and load the installed recorder.

- **The verdict of record** is the reviewer's reply at the exact pushed head, recorded on the
  PR with `"$PY" -I -m lu_machinery.review.record_cf_verdict --task-id "$REVIEW_TASK" --pr "$PR"`. The live resolver picks the
  reviewer. A moved head voids the verdict. For a separable mixed-family pair (#10712), both
  scoped seats must APPROVE the same head. The pair counts as one round. If complete attribution
  shows that a commit has multiple author families and prevents that partition (#2088), one
  qualified reviewer outside all author families reviews the whole diff. The recorder attests
  the shared commit on the unscoped approval. That approval satisfies the pair gate even when
  legacy pair tokens are present. A trusted same-head rejection still blocks.
- **Ask before each round:** The recorder's `budget-check` subcommand admits or refuses it
  and writes nothing. Use the command in [review-loop step 6](../SKILL.md#steps). The dispatcher and the recorder refuse a
  round past the budget. A head that only merges the base cleanly costs no round, and one CI
  fix or conflict resolution after approval gets one repair round, whose APPROVE carries
  `REPAIR_VERIFIED: <delta_sha256>`. A repository with its own budget declares `review_rounds`
  in `lu_machinery/config/review_budget_policy.yaml`.
- **Findings** use the `code-review-findings.v1` object. Each keeps a stable id (`F1`, `F2`, …)
  across rounds; the PR body ledger lists id, New or Pre-existing, blocking or not, and state.
  Blocking thresholds follow [§3](#3-findings). The recorder preserves the sealed reply. A
  complete code or infra rejection whose findings are all eligible carried P2s, follow-ups, or
  non-security P3s ([severity calibration](#3-findings)) is published as an approval with those
  IDs and priorities as residuals when the reply clears the approval gates. Otherwise the
  rejection stands, and its outcome requirement lists only the findings that block. Open P0,
  P1, security findings, §3 rule 6 test findings, P2 findings on `security_paths.py` paths, or
  a blocked review prevent approval.
- **Carried findings.** In every round, an APPROVE (including an upgraded code or infra reply
  above) carries eligible non-security P3s and eligible non-security P2s outside
  `security_paths.py` ([§3](#3-findings), [§4](#4-convergence)), never a security finding, a
  §3 rule 6 test finding, or a P2 on a `security_paths.py` path. Set each carried
  ID's state in the PR ledger for the approved head to `carried, ticket pending (claude-cto)`.
  The PR can land as soon as it meets the other landing gates. In its cycle after merge,
  and before the next release, `claude-cto` files an owned `known-issue` ticket for each
  carried ID and names the PR and ID in the ticket.
- **A recorded rejection** (`CHANGES_REQUESTED` or `BLOCKED`) is cleared only by an APPROVE at
  a new head.
- **Pending CI is not a verdict.** Review runs in parallel with PR CI. A `BLOCKED` reply with no
  findings whose only reason is a named check still pending on the reviewed head is never
  recorded: a recorded `BLOCKED` could not be cleared at that head. Wait for those checks to
  finish on the head (`gh pr checks`), then use the one same-head rerun below, with the finished
  CI evidence inlined in the brief. The `BLOCKED` verdict still counts against the round budget.
  A second such reply escalates to the CTO.
- **A failed execution** (timeout, error, malformed reply, `BLOCKED`) is never approval. Rerun
  it once at the same head; a second failure escalates to the CTO. When a `BLOCKED` reply has
  zero findings and only a missing capability caused it, the CTO may record a capability
  failure instead of a verdict, which charges no round once per lineage:

  ```bash
  "$PY" -I -m lu_machinery.review.record_cf_verdict capability-failure --task-id "$REVIEW_TASK" --pr "$PR" \
    --capability <sources-mcp|test-execution|shell|browser|checkout-data|ci-logs> --authority claude-cto
  ```

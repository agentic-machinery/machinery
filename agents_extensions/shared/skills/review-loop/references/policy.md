# Review policy v2.2 (single source)

Approved plan REVIEW-GO-1128. Other files point here and do not restate it.

## 1. Decide whether to build it

If the operator would not miss it, do not dispatch it. A simple manual procedure beats new tooling.

## 2. Risk tier is set by the change

| Tier | Changes | Review before merge, besides green required CI |
| --- | --- | --- |
| Trivial | Root documentation for people and reproduced release changes | None |
| Low | Deleted unused code, test-only, data, `docs/**` | One quick red-team pass: an exact-head APPROVE from any qualified non-author, any family, `--risk low`, reporting only break-it findings that meet §3 and rule 6 test findings |
| Medium | Ordinary code | One exact-head cross-family review |
| High | CI workflows, launchers, publishing and merge gates, credentials, security tooling, installers, dependency files, code that deletes or renames durable data | One exact-head cross-family review at `--risk high` |
| Ukrainian content | Learner-facing Ukrainian, deletions included | The [Ukrainian seats](ukrainian.md), with Sources |

- The files set the tier, never the author, and the highest tier touched wins
  (`lu_machinery/config/review_tiers.yaml`, applied at every gate). Deleting a High-tier path, learner content or
  a Trivial document keeps that path's tier.
- **Trivial** covers a root `README`, `CHANGELOG.md`, `LICENSE` or `SECURITY.md`. The only release
  exceptions are the exact machinery post-release record and product adoption described below.
  Security-sensitive paths and learner content always require review. A recorded rejection still blocks.
- **Security floor:** a code or infra change touching a `lu_machinery/review/security_paths.py` path
  (renames and deletions included) is reviewed at `critical`, whatever risk was passed. Nothing lowers it.
- The resolver seats reviewers under [model-assignment](../../../rules/model-assignment.md).

### Release replay and audit (#3908)

Use the installed trusted classifier with `--repository owner/name --pr N`. A patch, title, label or
saved tier cannot establish a release exemption. Require a same-repository PR against `main`, green CI
and a fresh replay on the queue parent and squash. Any missing proof leaves the normal review in place.

- Machinery `chore(release)` advances the package versions by one patch, replays the changelog from
  published notes and optionally advances `.github/product-consumer.pin` to the verified merged
  adoption. Only the dated provenance and commit may change in that pin.
- Product `chore(deps): adopt lu-machinery` changes only `pyproject.toml` and `uv.lock` to a higher
  published machinery wheel with its exact address and SHA-256. This requires the product's trusted
  main runtime described in the [release runbook](../../../../../docs/runbooks/release-advance.md#release-replay).
- Page indexes, extra files, renames, formatting, generated data, baselines, allowlists, dependency
  updates outside the machinery pin and the old requirements lock receive no release exemption.

Starting at activation, the integration owner orders exempt merges by UTC merge time, repository and
PR number. In each successive group of ten, audit the first, including the first of a partial group.
Within 24 hours of merge, the owner assigns a qualified reviewer from another family to read the
merged diff against its first parent, compare it with the original release, and record findings on
the PR. If an audit is overdue, proof cannot be reconstructed, or a material fault is found, stop
using the exemption, require normal reviews and notify the CTO immediately. The CTO owns a reviewed
revert of the exemption and any necessary repair before resumption. At 14 days compare both cohorts
with the runbook baseline. Any increase in either repair or revert rate also restores normal review.

## 3. Findings

1. **A finding needs a reachable trigger.** It blocks only when the reviewer shows, at the reviewed head,
   who or what reaches it through a supported entry point in normal use, and what material consequence
   follows. Normal use includes evidenced retries, interrupted writes, concurrency and recovery. Every P0-P2
   finding states this as its `trigger`: the `actor`; the `entry_point` (an existing caller, config or data
   path, or a learner page's own instructions on its stated setup); the `producer` of the concrete input
   or state; and the `consequence`. Judge the trigger, not the filled-in fields.
   - Without a reachable trigger it is a P3 note: a hand-built value, a future caller, a second writer nothing
     starts, malformed state our own writers never produce, a value the upstream API never sends, or an
     environment no actor can influence. Exception: the card is about that threat, or about an off-by-default
     feature with that fault model.
   - Material: a supported operation fails or reports the wrong outcome, a false CI pass, a red real job.
     Immaterial: sub-millisecond display races, wider reruns that succeed, wrong diagnostic text alone.
2. **Security.** These findings need a real trigger too. A demonstrated security defect on untrusted data,
   ordering or state that crosses a trust boundary blocks at any priority: cite the less-trusted actor, input,
   consumer, failed control and impact. To exclude one, the author cites the contract and the exact-head control
   that stops the actor, not labels or assertions. A material threat-model change
   ([what we defend against](../../../../../docs/security/what-we-defend-against.md)) still needs independent review.
3. **Origin.** Every P0-P2 finding states its `origin`: `new`, `exposed` or `worsened` by this diff, else
   `pre_existing`. A pre-existing defect blocks only when a frozen acceptance criterion requires its fix:
   name the criterion in `why_wrong` and leave `outside_obligation` null. Any other, unless it is a security
   finding, is a P3 follow-up with an owner and its evidence in `outside_obligation`. Style advice is not a
   finding. A frozen-scope breach goes in the explanation and to `claude-cto`.
4. **One root cause, one ID.** Start from a demonstrated defect, trace its affected paths and group every
   occurrence under one stable ID.
5. **Approve** when the criteria are verified and only follow-ups or carried findings remain. If evidence
   for a demonstrated, potentially material path is missing, reply `BLOCKED` and name the gap. A language blocker
   cites Sources evidence, or the binding pedagogy contract and its breach.
6. **Test findings.** A New P2, at every tier and in every round, with no trigger needed: a test the PR adds
   that does not name, in its name or docstring, the defect class it can fail for; or one it adds or changes
   in a [test-prune category](../../test-prune/references/categories.md). Cite the test and the missing class or
   the category slug, with the covering test, `git grep` or quoted line that shows it. The author names the
   class, rewrites the test or drops it; it is never carried. Untouched tests are out of scope.
7. **Size finding `split`** (round 1). Judge the PR's size from its `PR size` CI annotation, whose limits are in
   `lu_machinery/config/review_size_budget.yaml`. Above `block_code_lines`, a PR whose `Size justification` is
   missing or does not show one self-contained change gets a New P1 titled `split`. Its trigger: the PR author
   (`actor`), this PR (`entry_point`), its diff (`producer`), and a change no single round can read fully
   (`consequence`). `smallest_fix` names the parts to land separately. Between `warn_code_lines` and that limit
   it is a P3 note. Learner content never counts: a lesson is one self-contained change of any length.

**What blocks and what carries** (code and infra, every round):

| Blocks | Carries: listed in the approval, ticketed by `claude-cto` | Note or follow-up |
| --- | --- | --- |
| P0, P1, any security finding, rule 6 test findings, P2 on a `security_paths.py` path | Any other P2 | P3; a P0-P2 without all four trigger fields or an origin; `pre_existing` with `outside_obligation` evidence |

The recorder applies this table, and publishes a complete rejection holding only the last two columns as an
APPROVE with those residuals when the approval gates pass. Security and test findings block without the
fields. List findings in column order.

**Calibration:**

| Finding | Same area, only a P3 |
| --- | --- |
| P1: a command fails on state our own writer leaves after an interrupted write | It fails on a hand-built record our writer never emits |
| P1: a gate passes when GitHub reports a required check as `cancelled` | It mishandles a status GitHub never sends |
| P2, carries: a skill gives a wrong command (P1 if that breaks a gate) | Hardening for an input no caller produces |

## 4. Convergence

- **Three charged rounds per PR by default.** `review_budget_policy.yaml` holds repository-wide overrides.
  Learn Ukrainian allows up to **six charged rounds** for `--review-profile ukrainian` when the pinned PR
  diff proves learner content and the scope permits Ukrainian review. Code, infra, missing or unverified
  profiles keep three. All profiles share the PR's charged heads. Stop once the required reviews approve.
  A dispatch with the PR or review settings reserves a round at its head. A recognized verdict or any
  completed nonempty reply charges it, and an attempt that settles with neither releases it. A dispatch typed only
  by `--review-author-model` charges nothing.
- **Not charged:** a carried approval; a clean base merge onto a reviewed, approved head; one repair round per lineage for a CI fix or conflict resolution after
  approval, whose APPROVE carries `REPAIR_VERIFIED: <delta_sha256>`; and one
  [capability failure](#recording-the-verdict).
- **Scope closes after round 1.** Later rounds check open finding IDs, `not_applicable` evidence and
  regressions in the fix diff. A newly noticed defect the PR neither introduces, exposes nor worsens is an owned
  follow-up. Anything else in the Blocks column still blocks.
- **Fixes must not grow the change.** When they clearly do (a new mechanism or helper layer, files outside the
  card's change, a diff well beyond round 1), stop before the next push and
  [ask the CTO](../../full-send/SKILL.md#ask-the-cto-and-wait-for-the-answer), with the finding, both diff
  sizes and the smallest fix inside scope.
- **At the cap** with an open blocker, blocking uncertainty or unmet criterion, send `claude-cto` the ledger,
  rounds used, full head SHA and each blocker with its owner. The CTO may add one round on that PR, from the
  CTO session, and another with the next `--grant` number each time the last granted round is spent. A review
  that still runs, or one that the CTO can still record as the PR's free
  [capability failure](#recording-the-verdict), has not spent its round. Each grant names the open blocker as
  its reason and is numbered on the PR; repeating a number returns its receipt and adds nothing. No PR gets
  more than six rounds in total, whatever its budget and grants, so learner content, which starts with six,
  gets none:

  ```bash
  "$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict extend-budget \
    --repository owner/name --pr 42 --grant 1 --reason 'Verify the fix for F2'
  ```

  The worker then reruns `budget-check`. If blockers stay open and the CTO grants no further round, the CTO
  records on the parent issue what the work waits for or why it ends.
- Each PR has its own budget, so a capped PR continues as that PR. Only a CTO order opens a successor, which
  carries the open findings (`Supersedes #N`), not the rounds.

## 5. Recovery over gates

After a mistake, revert or fix forward, and fix the cause at its source. Do not add a refusal check, wrapper or
ritual for a single slip.

## 6. Measures (weekly, CTO)

Rounds to pass (mean, share at one round), cost per landed PR by pool, and revert rate. If reverts rise,
tighten that path's tier; otherwise loosen with evidence.

## Recording the verdict

- **The verdict of record** is the reviewer's reply at the exact pushed head, published by
  `record_cf_verdict`. A moved head voids it, except as
  [below](#carry-an-approval-over-a-clean-update). On `security_paths.py` PRs, approval needs
  `SECURITY_VERDICT: PASS` from the qualified critical reviewer. Put that line first in
  `overall.explanation` and give it once. Mentioning the security verdict in a sentence
  supplies no sign-off. Conflicting declarations and open security findings still block.
- **Source evidence.** Follow the [draft check](ukrainian.md#check-the-draft-during-the-review)
  during a Ukrainian review. The recorder verifies excerpts independently. It never uses the
  wording of a summary or finding as a source citation.
- **Mixed author families.** If the resolver returns a scoped pair, both seats APPROVE the same head, as one
  round. If one commit has several families, one qualified reviewer outside all of them reviews the whole diff. A
  trusted same-head rejection still blocks.
- **A recorded rejection** (`CHANGES_REQUESTED` or `BLOCKED`) is cleared only by an APPROVE at a new head.
- **The PR ledger** lists each finding's stable ID (`F1`, `F2`, …), origin, blocking or not, and state.
- **Carried findings** are marked `carried, ticket pending (claude-cto)` for the approved head, and the PR may
  land. An approval with open notes states them right below the collapsed reply toggle (withheld comments keep
  their finding count only) and sends the author's task (or its lead if ended) one message with the full notes
  before publishing. Before the next release each open note has an owner: `claude-cto` files one owned
  `known-issue` ticket per ID, naming the PR.
- **Pending CI is not a verdict.** Never record a `BLOCKED` reply without findings whose only reason is a check
  still running. Wait for the check, then rerun once at the same head with its result in the brief. The reply
  still counts as a round, and a second one goes to the CTO.
- **A failed execution** (timeout, error, malformed reply, `BLOCKED`) is never approval. Rerun it once at the
  same head; a second failure goes to the CTO. If only a missing capability caused a `BLOCKED` without
  findings, the CTO may record that instead of a verdict, free once per lineage and only while the reply is
  unpublished; the same seat then reruns with the missing evidence inline:

  ```bash
  "$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict capability-failure --task-id "$REVIEW_TASK" --pr "$PR" \
    --capability <sources-mcp|test-execution|shell|browser|checkout-data|ci-logs> --authority claude-cto
  ```

### Carry an approval over a clean update

After a clean update from the default branch, repeat the record command for the approving review:

```bash
"$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict --task-id "$REVIEW_TASK" --pr "$PR"
```

The recorder posts the approval at the new head, names the reviewed head (`Carried from:`) and charges no round.
It does so only when all of this holds; otherwise the new head needs a review:

- The head is one conflict-free merge of the default branch directly onto the reviewed head, and the PR's own
  diff is the one that was reviewed. For this the brief declares its target on a line of its own,
  `Review target: <merge base>..<head>` with full SHAs. That was the merge base at dispatch too, and every other
  range in the brief that ends in the head starts there.
- The merged part of the default branch touches no file of the PR.
- The tier at the new head is below High, and the review is neither high-risk, critical nor Ukrainian, nor the
  change learner content.
- The approval stands at the reviewed head, and every review run of the PR is finished and recorded, with no
  unanswered rejection.

A carried approval is never carried again and is no base for a repair round or for a further free merge. For a
later update, merge the newer default branch onto the reviewed head, or get a review. CI always runs again on the
new head. A mixed pair repeats the command for each review.

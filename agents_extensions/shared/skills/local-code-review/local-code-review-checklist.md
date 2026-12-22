# Closeout review checklist

For a change that is already made. `"$PY"` is the
[bound interpreter](../full-send/references/delivery.md#interpreter). All state for one review lives in one file:

```bash
STATE_FILE=.agent/review-closeout/<short-slug>.json
closeout() { "$PY" -P -m lu_machinery.review.closeout_cli --state-file "$STATE_FILE" "$@"; }
```

`closeout` below is that command; a worker that may not define functions writes it out. `<subcommand> --help`
lists every flag.

## Step 1: Resolve the target

```bash
closeout target --mode local --repo-root .                                    # staged, unstaged, untracked
closeout target --mode commit --commit <sha> --repo-root .                    # against its parent
closeout target --mode branch --branch <branch> --base <base-ref> --repo-root .   # from the merge base
closeout target --mode pr --pr <number> --repo-root .                         # from the PR's real base
```

- **A clean tree does not prove that a commit or PR was reviewed.** `local` on a clean tree returns
  `clean_tree: true` with null SHAs. Resolve the mode you were asked for.
- `--repo <fleet-key>` keeps `--repo-root` only if its `origin` is that repository. Otherwise `HEAD`, relative
  forms and `--mode local` are refused; a full SHA, branch name or PR number resolves in the catalog checkout.
- `pr` mode may fetch the two SHAs it needs. Nothing here pushes.

## Step 2: Freeze the scope before the first review

```bash
closeout freeze --issue "<reference>" --intended-behavior "<what it should do>" \
  --non-goals "<what it does not do>" --owner-boundary "<paths it owns>" \
  --review-profile "<code|infra>" --risk "<low|medium|high|critical>"
```

Show the printed baseline verbatim. It counts every changed path, shell, YAML, config, schemas and docs
included. `target` and `freeze` run once per state file; a new target or scope needs a new `$STATE_FILE`.

**The round-1 brief freezes three things**, and later rounds reuse them:

1. the outcome: intended behavior, acceptance criteria, non-goals;
2. the input contract: what executes, on which data, who controls the input, and the input classes in scope
   (classes, never lists of spellings to try);
3. the Step 5 dispositions. A brief without a heading for them gets the warning `review_brief_no_dispositions`.

The author ships one reproducer per class, the residuals left on purpose and the checks already run, with CI run
IDs. Changing any of the three after round 1 is a contract change (Step 6). Use the
[brief template](../drive-epic/references/review-merge-cleanup.md#review-brief-template-10665); round 2 onwards
follows [delta rounds](../review-loop/references/brief.md#delta-rounds-round-2-and-later).

## Step 3: Static checks that change nothing

- Run checks in report mode only: no `--fix`, formatter, generator, migration or package install. A fix is a
  finding, applied in Step 6 by the accountable agent.
- Python: `.venv/bin/ruff check {files}`.
- TypeScript and JavaScript: `node_modules/.bin/tsc --noEmit` and `node_modules/.bin/eslint {files}` from the
  directory that owns `package-lock.json`. If a binary is missing, report the check as not run. Never guess a
  package name, pass `-y`, `--yes` or `--package`, or fetch a tool.
- Credential, identity, transport or hook changes: confirm that the author ran
  `scripts/audit/secret_scan_local.py tree` (product checkout, offline) or run it. Quote only totals and
  per-detector counts. Read the report only through `show-keys` and `count`, never `jq`, `cat` or `grep`, and
  never quote a value, path, commit or line (`docs/runbooks/secret-scanning.md`).
- The author reads the trusted charter, `git show <base>:agents_extensions/shared/rules/design-charter.md`, and
  runs the installed reliability checklist on the exact diff. The brief carries the proof for each triggered
  check. A failed check or unreadable checklist goes to the CTO.

  ```bash
  closeout checklist --base "$BASE_REF" --head "$HEAD_SHA" --repo-root .
  ```

## Step 4: Resolve the reviewer

Use the command in [review-loop step 2](../review-loop/SKILL.md#steps), with the profile and risk of Step 2. It
walks the candidates and records why each was selected, excluded or advisory.

- **Health is fail-open, egress is fail-closed.** To judge live health, save `lane_health` from
  `/api/state/routing-budget` to a file and pass `--routing-snapshot-file`. Leave `--data-egress-policy` unset
  unless the run is truly local-interactive.
- **A change that governs a seat** (its adapter in `lu_machinery/agent_runtime/adapters/`, or its reviewer
  hooks) passes each path as `--owned-path`, so that seat is excluded. For a shared file (`acpx.py`, `base.py`,
  `guard-reviewer-publish.py`) name the seat with `--subject-seat` or `--subject-family`; never guess.
- **A harness is not a family.** Give `--author-model "cursor:<concrete-model>"`, or `cursor` with
  `--author-family` taken from session logs.
- **`selected: null` never means that no review is needed.** Read `fail_closed_reason` and supply better input.
- An `advisory` candidate only advises. Quote `trace` in the report so no substitution is silent.
- A refusal of the profile or domain is a routing boundary, not leave to seat a semantic reviewer by hand.

`verify_review.py` binds its digest to the whole reply. It checks an unchanged-file `follow_up` that has a
runner rationale against a regular file at the exact head, and refuses blocking findings outside the diff,
missing files and symlinks (`docs/review-protocol.md` in the product repository).

## Step 5: Record and adjudicate every finding

```bash
closeout finding raise --id F1 --summary "<one line>" --source "reviewer:<concrete_model>"
closeout finding adjudicate --id F1 --rationale "<why>" \
  --disposition "<in_scope_blocker|follow_up|stop_and_escalate>"
closeout finding apply --id F1      # or: finding skip --id F1 --rationale "<why>"
closeout finding report
```

- **`in_scope_blocker`** blocks under [policy §3](../review-loop/references/policy.md#3-findings), within
  [§4](../review-loop/references/policy.md#4-convergence).
- **`follow_up`** does not block under the same rules. It gets an owner.
- **`stop_and_escalate`**: the fix would trip a Step 6 breaker, change the public or task contract, cross an
  owner boundary or need a design decision; or the contract is materially ambiguous.

Only an adjudicated `in_scope_blocker` can be applied, and the ledger only records the fix you made. If the
reviewer is unavailable, raise the finding and leave it unadjudicated: never invent a disposition. The report
shows every finding, `UNADJUDICATED` ones included.

- A blocker states a reproducible failure, its impact and the corrected behavior required. A code-level fix is
  only a suggestion.
- The author may answer `not_applicable` with proof. The priority stays, and the reviewer confirms or contests
  it in the next round.
- **Exact-head CI is execution evidence** when it answers the question; cite the run ID. "Could not run X
  locally" is then a capability note, not a finding, and the reviewer still gives a verdict.
- **Tests in the diff** follow policy §3 rule 6. Before calling a test mock-only, recognise `pytest.raises`,
  helper, validator and awaited assertions, and `assert_not_called` refusal guards as real assertions. An
  assertion that a value equals itself is reported and does not block.

## Step 6: Check the scope after every fix

```bash
closeout check-expansion --repo-root . --current-head HEAD   # omit --current-head for mode=local
closeout record-cycle --outstanding-count <N>
```

Fixes to a commit, branch or PR land as commits, so a clean tree proves nothing: pass the reviewed head. Stop and
treat the work as `stop_and_escalate` when:

- the [review budget](../review-loop/references/policy.md#4-convergence) requires a split, a new approach or
  escalation;
- `check-expansion` triggers: files or non-test lines added by review exceed twice the frozen baseline;
- `record-cycle` triggers: two patch cycles in a row did not shrink the number of open findings;
- the fix changes the contract or crosses the owner boundary of Step 2, or needs a design decision.

Only active data loss, a crash, a broken install or upgrade, a release blocker or a concrete security exposure
justifies going on past the expansion and finding-count breakers. Nothing overrides the review budget, and
nothing lands on a security FAIL. Security code also follows the
[security brief rules](../drive-epic/references/routing-and-dispatch.md#4-dispatch).

## Step 7: Behavior proof, apart from code review

Report three layers: the static checks, the reviewer's verdict, and source-blind proof, which drives the change
as a user would, without the diff. **A change to a CLI, API, UI or generated artifact is never done on code
review alone.**

| Surface | Drive it with |
| --- | --- |
| Monitor API, Sources server, pinned host units | [verify](../verify/SKILL.md), and record the receipt |
| Python CLI | The real entry point with real arguments; read stdout, stderr and exit code |
| Other HTTP endpoint | `curl` the route; read status and body |
| Browser UI | An available browser tool or the repository's E2E command; else reproducible manual steps |
| Generated artifact | The real generator or deploy script; read its output and exit code |
| Anything else | Say that no tool exists, then give the exact steps, inputs and observations |

If the change has no runtime surface, say so. Record each surface in the state file; never hand-write
`--behavior-proof-json`:

```bash
closeout behavior-proof record --surface <source_aware|source_blind> --status pass \
  --command '<actual command>' --cwd . --exit-code 0 \
  --observation '<what happened>' --evidence-ref '<durable reference>'
```

Then pass `--behavior-proof-state-file "$STATE_FILE"` to `scripts/verify_review.py`, which rejects unversioned
proof. A `source_blind` pass is recorded as `declared-blind/unenforced`. `--blind-enforced` needs a target-bound
isolation attestation, and `n/a` needs a reason. `behavior-proof receipt` writes the receipt of a `ukrainian`
carrier from the live PR comments.

## Step 8: Report

```text
## Closeout Review Report
### Scope baseline        {frozen block, verbatim}
### Static checks         {results; failures are never fixed here}
### Reviewer              {selected model or "none"; advisory; full trace}
### Findings              {`finding report`, verbatim, unadjudicated ones included}
### Scope breakers        {expansion and cycle results; any stop_and_escalate and why}
### Behavior proof        {what was driven end to end, or "no runtime surface changed"}
### Summary               {closed out | stop_and_escalate: reason | blocked on X}
```

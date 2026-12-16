# Delivery: interpreter, hand-off, proof, gate and pause

## Interpreter

A target checkout's `.venv` may lack `lu_machinery`, so every recipe uses the bound runtime:

```bash
if [[ "${LU_PYTHON:-}" != /* || ! -f "$LU_PYTHON" || ! -x "$LU_PYTHON" ]]; then
  printf '%s\n' 'Error: missing_interpreter_binding: LU_PYTHON must name an absolute executable.' >&2
  exit 1
fi
PY="$LU_PYTHON"
```

A dispatched worker's allowlist matches the literal command word: write the resolved absolute path
for `"$PY"`, with no assignment prefix and no `eval`. After a denial, retry once in literal form; a
second denial is `BLOCKED`.

## Hand-off record

`takeover`, `modernize` or a brief ends in this block in the task result. Fill a missing field from the
task record, issue or PR, or send the work back; never guess.

```yaml
handoff:
  target: {kind: pr|branch|issue|task|area, id: ""}
  repository: owner/name
  issue_or_brief: "" # issue number or ordered brief ID
  authority: "" # the order that authorizes the work
  driver: {name: "", stream: "epic:N"}
  authoring: {task_id: "", run_nonce: ""}
  reviewers: [{task_id: "", run_nonce: ""}]
  terminal: merge|ready
  base: {ref: main, merge_base: ""}
  head: {ref: "", observed: ""}
  worktree: ""
  lifecycle: {state_file: "", ac_hash: "", receipt: ""} # only with a ledger
  scope:
    outcome: "" # user-visible
    open_prs: [] # for the same issue, after checking
    owned_paths: []
    non_goals: []
    denominator: "" # what counts as all of it
    acceptance: [] # criterion IDs
    verify_commands: []
    held_out_proof: "" # not produced by the author
  stop_conditions: []
  residual_owner: "" # or none
  authors: {models: [], credit: []}
  review: {catalog_risk: "", profile: "", rounds_used: 0, ledger: [], extension: ""}
  landing_state: {hold: false, queued: false, auto_merge: false}
```

**Public-safe subset.** Only target, acceptance IDs with proof, risk, rounds, finding ledger, public
predecessor PRs and credit go into a PR body.

**What a successor inherits.** The finding ledger, the rounds used and the head's CI rerun allowance stay
with the PR across owners and sessions. A successor PR carries each unresolved finding by source PR and ID,
and gets its own CI and review.

**Lifecycle ledger.** If the brief names one, resolve it (`task_closeout locate --identity-file`) and check
its repository, issue, identity, stream, author family, required checks and AC hash. Run `init` only when
told to. Report a missing or conflicting ledger; never infer, overwrite or move one. The contract covers
[wrong evidence types](../../../contracts/task-lifecycle-closeout.md#correcting-frozen-required-evidence-types),
[a successor identity](../../../contracts/task-lifecycle-closeout.md#binding-a-successor-identity) and
[transferred scope](../../../contracts/task-lifecycle-closeout.md#remaining-scope).

## Capture the worktree

With a ledger, run this from the author worktree after every push with an open PR; settlement removes
the worktree, and nothing can supply the observation later. Read `PR_BRANCH` and the head from
`gh pr view`, and stop unless they match the hand-off's branch and the checkout's `HEAD`.

```bash
"$PY" -I -m lu_machinery.orchestration.task_closeout --repo-root "$WORKTREE" bind-pr \
  --state-file "$LEDGER" --pr "$PR"
"$PY" -I -m lu_machinery.orchestration.task_closeout --repo-root "$WORKTREE" reconcile \
  --state-file "$LEDGER" --branch "$PR_BRANCH" --worktree "$WORKTREE"
```

Exit 0 is not enough. In `receipt.observation`, `github.pr` must name this PR, branch and pushed SHA;
in `local`, `dispatch_worktree_used`, `worktree_present` and `worktree_branch_matches` must be true and
`commits` hold the head. Report blockers and contradictions, and keep `receipt.id` with the SHA.

## Proof

- Reproduce the failure, fix it, and watch the same check pass, in this session.
- **The proof need not be a permanent test.** A temporary test or script may prove a fix: delete it
  before the commit, and say so in the PR body with its output. Keep a test when it can fail for a real
  defect class no existing test covers, and always for critical-path code (rules core). A kept test
  names that class, fails on the unfixed code if it reproduces the defect, and stays out of the
  [test-prune categories](../../test-prune/references/categories.md).
- A user-visible API or UI change needs source-blind behaviour proof on the running artifact
  (`local-code-review` checklist Step 7). Green mocked tests are not that.
- What you cannot prove is not ready. Say what is unverified.

## The gate

Every item holds on the **current** head; a moved head voids the verdict and the CI.

1. Proof covers every change in the diff.
2. A recorded exact-head APPROVE from the reviewer of record, with no open blocker. A
   Trivial-tier PR needs none, but a recorded rejection or unreadable review evidence blocks any
   tier. An inherited blocker needs exact-head evidence and the reviewer's confirmation.
3. Same-head PR CI is green: no blocking check pending, red or cancelled, the `CI Gate` included
   where the repository runs one. If later CI evidence undermines the verdict, the reviewer
   dispositions it first.
4. Each [carried finding](../../review-loop/references/policy.md#recording-the-verdict) is marked
   `carried, ticket pending (claude-cto)` in the PR ledger.
5. The PR is open, not a draft, mergeable, and neither BEHIND nor DIRTY.
6. With a ledger, each criterion's test evidence is recorded on this head, with job and step names.

PR CI runs only the affected tests. With a merge queue, landing also needs the merge-group
`CI Gate`, which runs the full suite on the real candidate.

## Hold a PR

```bash
"$PY" -m lu_machinery.publish pr-edit --number "$PR" --add-labels hold
"$PY" -m lu_machinery.publish pr-disarm --number "$PR"
gh pr view "$PR" --json id,labels,autoMergeRequest
"$PY" -m lu_machinery.publish read queue-status --repo "$REPO" --number "$PR" --branch "$BASE"
"$PY" -m lu_machinery.publish pr-dequeue --node-id "$PR_NODE_ID"   # only if isInMergeQueue is true
```

`PR_NODE_ID` is that `id`. Held means the label is present, `autoMergeRequest` is null and
`isInMergeQueue` is `false`. Note whether the label was there before: remove only a hold you added.

**Push-back comes first.** When the person who ordered the work, or the CTO, questions an open PR,
disagrees with it or asks for a change, hold it before you investigate, answer or edit. If it already
merged or closed, stop and report that. Release the hold once the point is settled, pushed and back
through the gate; `full-stop` keeps it.

## Release pause

For a release install the CTO sends every live write task a `RELEASE-PAUSE` message. Drain your inbox
before and after each commit or push, before a review round, and at every wait: repeat
[`deliveries receive`](../SKILL.md#ask-the-cto-and-wait-for-the-answer) until `"delivery": null`,
applying and acknowledging unrelated messages, so none hides a pause.

**Verify before you obey.** The sender field is not authenticated:

```bash
"$PY" -m lu_machinery.orchestration.release_pause verify \
  --pause-id "$PAUSE_ID" --token "$PAUSE_TOKEN" \
  --task-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --sender "$SENDER"
```

Non-zero: do not obey; note the refusal, acknowledge it and keep draining. Exit 0: stop edits, reviews
and CI waits at once, and settle within 15 minutes:

1. Commit what you have (`X-Verified: none (release-pause handoff)` if partial) so the tree is clean.
   Push to the record's `publish_branch`, else `worktree_branch`, and check the remote tip:

   ```bash
   git push -u origin "HEAD:refs/heads/$BRANCH"
   git ls-remote origin "refs/heads/$BRANCH"
   ```
2. Write the hand-off record, with the step, branch, head and work left, to
   `$LU_TASKS_DIR/$LEARN_UKRAINIAN_DISPATCH_TASK_ID.artifacts/release-pause-handoff.md`. Take its SHA-256.
3. Put the public-safe subset on a PR. With none open, run
   `"$PY" -m lu_machinery.publish pr-create --draft --title "[release-pause] $TITLE" --body-file "$BODY" --base "$BASE" --head "$BRANCH"`
   and confirm `isDraft: true`. Otherwise update the body with `pr-edit`. A draft is
   `PR_STATE=draft`. [Hold](#hold-a-pr) a ready PR: `PR_STATE=ready_held`.
4. Record it. `TERMINAL` is `merge` for `full-send`, `ready` for `full-stop`. Add `--added-hold`
   only if this pause added the label.

   ```bash
   "$PY" -m lu_machinery.orchestration.release_pause record-handoff \
     --pause-id "$PAUSE_ID" --token "$PAUSE_TOKEN" \
     --task-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" \
     --branch "$BRANCH" --head "$HEAD_SHA" --pr "$PR" \
     --terminal "$TERMINAL" --pr-state "$PR_STATE" \
     --handoff-path "$HANDOFF_FILE" --handoff-sha256 "$HANDOFF_SHA"
   ```
5. Send `claude-cto` one `RELEASE-PAUSE-HANDOFF` message on channel `cto` with these values. Then
   acknowledge the pause; if its fence expired, `receive` again and use the current one.
6. With a clean tree, exit as `PAUSED_HANDOFF`.

## Terminal states

`full-send` ends as `MERGED` with a clean closeout receipt, `QUEUED_UNDER_CUSTODY`
([custody](pr-watch.md#queue-custody)), `PAUSED_HANDOFF` or `BLOCKED <reason>`; `full-stop` in one of
[its own states](../../full-stop/SKILL.md#stop-at-the-gate). Neither ends on "Next:".

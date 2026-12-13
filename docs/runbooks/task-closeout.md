# Keep implementation evidence through dispatch settlement

Follow the [delivery recipe](../../agents_extensions/shared/skills/full-send/references/delivery.md#capture-the-worktree)
while the author worktree is registered. The author needs the ledger locator in the
brief because dispatch v2 does not forward the ledger. Ordinary settlement can remove
a clean worktree before `merge_closeout` runs. The cleanup receipt proves which
worktrees and branches remain. It cannot establish earlier Git registration.

| What the driver finds | Next action |
| --- | --- |
| No lifecycle expected | Leave ordinary delivery and cleanup unchanged. |
| An expected ledger is absent | Verify the supplied identity and locator with the author. Report the missing ledger. Never substitute another task. |
| Ledger exists with no PR binding | Verify the delivery PR and bind it. Binding alone records no local observation. |
| PR already bound, no matching local observation | Capture while the original checkout and head are live. After removal, check the original records below. |
| Observation retained | Compare the original task, branch, revision and worktree with the delivery and check cleanup separately. Reconcile again against current authority. |

For #2682 (PR #2685) and #2693 (PR #2695), the CTO verified delivery and clean
settlement. Both issue ledgers have typed evidence but lack the original Git observation.
Neither dispatch supplied a lifecycle carrier, preserved inventory or reap proof.
The CTO owns both unresolved cases. Without the original association and preserved
evidence, the implementation worktree, registration and branch match remain unproved.
Do not reconstruct a checkout or issue a replacement historical receipt.

## Recover preserved historical task evidence

Use `lu_machinery.orchestration.task_closeout recover-local` after a merged task's
dispatch worktree has been removed. Recovery appends a local observation to the
existing lifecycle ledger. It preserves the original task, identity, acceptance
snapshot and evidence files.

Supply the original task JSON, preservation manifest and push receipt. Recovery
verifies the complete preserved inventory, its digests and task/run/worktree
binding, then checks the commit ancestry. A helper's later report or checkout
head cannot replace the original implementation's evidence.

The supported push formats are:

- `head`, `remote_head`, `cwd`, `status: pushed_exact_head`, and a successful
  `push` step with integer `exit_code: 0`.
- Historical `local_head`, `remote_head`, `cwd`, `branch` and integer
  `push_exit_code: 0`. The exact receipt must be listed in the verified original
  task/run's preservation inventory. Mixed formats, conflicting identity fields,
  failed pushes and unequal heads are refused.

If the original task lacks `worktree_reap_proof`, supply `--closeout-record`
with the JSON output of the existing applied common `merge_closeout` command.
The record's exact path and digest must appear in the original task/run's
byte-verified preservation inventory. It must report success, no errors, a
merged PR with the exact branch and head, and removal of both branch refs.
Current closeout removes nothing and must report an empty `matched_worktrees`
list with no `reap_results` field. For older records with `reap_results`, the
matched worktrees must include the original worktree and a successful `removed`
or `preserved_then_removed` row must name that worktree and branch. All reaper
rows must report successful removal without errors. Neither format replaces
the original task association, verified inventory or push evidence.
The recovery append function reads that PR from the ledger's repository on
GitHub and binds its number, URL, head, branch and merge SHA. A caller-supplied
PR object cannot replace that read; acquisition failure refuses recovery.
The source task head must be an ancestor of the PR head, and the merge commit
must be an ancestor of `origin/main`. Failed or dry-run cleanup cannot supply
this proof. An absent original preserved record stays unmet; a later success
wrapper cannot fill the gap. Recovery itself performs no cleanup or GitHub mutation.

```sh
.venv/bin/python -m lu_machinery.orchestration.task_closeout recover-local \
  --state-file ledger.json \
  --task-record original-task.json \
  --preserved-manifest batch_state/preserved/task/attempt.manifest.json \
  --push-record batch_state/preserved/task/attempt/push.json \
  --closeout-record batch_state/preserved/task/attempt/common-closeout.json
```

Recovery receipts retain hashed source locators and recheck their bytes when
used. Repeating the command with the same sources returns the existing receipt.
The closeout-record path also reacquires the forge PR before replay and refuses
changed authority. Relocated custody copies must retain the complete internal
preservation layout and original manifest bytes. Inventory membership resolves
within that verified copy for both historical push and closeout records.
Child association still requires the original merged cohort proof; a closeout
record does not establish an earlier carrier's child membership.

Record original independent review through the existing `add-evidence` path.
Keep review approval separate from behavioral proof: historical prose or a
single execution surface does not establish missing canonical behavior facts.
Do not wrap an older artifact in a fabricated review receipt or re-review an
unchanged approved head to change its format. Missing facts remain blockers.
This adapter does not amend author families or acceptance snapshots and does
not change the trusted publication destination used by dispatch finalization.

## Verify execution after merge

Reconcile the bound ledger with the original required check names.
Both `task_closeout reconcile` and `merge_closeout` first read the merged
PR and look for merge-group runs on its merge SHA during its lifetime.

- A queue candidate must prove a successful `merge_group` execution for this
  PR on its queue branch and the single registered workflow. An incomplete
  search or invalid candidate blocks closeout. Never retry as a direct merge.
- An empty search alone proves nothing. With complete PR identity, closeout
  reads the base branch's queue setting afresh. Only an explicit `false` for
  the same merged PR and head permits direct execution proof, even for one
  workflow. Use the latest `pull_request` run on the reviewed head
  for each registered workflow. The head branch must identify this PR
  exclusively during its lifetime. Each required check must match the
  successful job URL and workflow identity in the latest head checks.
  The receipt lists the runs under `execution.runs`. The merge SHA identifies
  the landed commit and stays separate from the tested head.

For each criterion requiring test evidence, use `task_closeout add-evidence`
with the PR head, the exact job URL from `execution.jobs` and
`details.step_names` naming the successful steps. Reconcile again. Inspect
`criteria`, `blockers` and `cleanup_residual` before following the reported
next action. Independent review, the original worktree observation and
cleanup still apply in both modes. The enqueue mutation remains queue-only.

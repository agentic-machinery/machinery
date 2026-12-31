# Remote branch cleanup

## What runs

In `agentic-machinery/machinery`, the daily schedule and **Run workflow**
both run `stale-branch-cleanup.yml` from the default branch. Both are
**report only**, even with the compatibility checkbox cleared. The checked-out
`python -m lu_machinery.hygiene.remote_branch_cleanup` helper has no deletion
operation. Omitting `--dry-run` also produces a preview.

The JSON and job summary keep `deleted` empty. The `would_delete` list
contains heads that passed the remote checks. It cannot authorize removal.
The shallow Actions checkout cannot inspect the fleet's task holds and
worktrees or keep durable recovery bundles. Only the
[control-plane branch sweep](worktree-cleanup.md#branch-sweep-evidence-9909)
can remove closed unmerged heads. Keep Actions read-only pending proof
of the safeguards and explicit CTO confirmation.

The other three repositories, `learn-ukrainian/learn-ukrainian.github.io`,
`agentic-machinery/machinery-infra` and `kube-dojo/kube-dojo.github.io`,
install pinned release wheels. Changes here leave their workflows and
pins untouched. Older helpers can delete branches. Check each repository's
workflow, permissions and installed version before using its controls.

A preview reports the REST protection flag on the default branch in
`default_protection.rest`. The `reads` count includes each API request and
Git listing. The `candidates` count covers heads that passed the batch
checks, before individual protection and final checks. See `retained` for
each reason and `deferred` for heads left unchecked.

The machinery job grants only `contents: read` and `pull-requests: read`. Checkout pins
the event SHA and does not persist credentials. The helper verifies the
repository identity, canonical GitHub origin URL and current default-branch
HEAD before reporting candidates. Private repositories are refused by default and
require `--allow-private` in their workflow; private workflows also follow
`PRIVATE_CI_RUNNER` (self-hosted when configured) and keep `LU_GITHUB_CACHE_DIR`
and Python virtual environments inside `RUNNER_TEMP`. A queued run whose source
is no longer the current default head fails closed. The keep file is read
through the API at the verified default commit and its Git blob digest is
checked. Keep entries are exact names, one per line; empty lines and lines
starting with `#` are ignored. Use the keep file for exact branch names that
must be retained outside the built-in rules, including `codex/` or `claude/`
branches named in open issues and explicit holds such as the head of
`agentic-machinery/machinery-infra#2393`. An inaccessible or malformed file
stops the report.

## Which heads appear

Machinery passes `--require-closed-pr`. The unique latest PR for a name
must have closed unmerged **more than 14 days ago** at the current tip
in the same repository. The clock starts at the latest close, including
a close after reopening. A tie, unknown repository, fork, newer merge,
different tip or missing date cannot qualify. The commit date orders
candidates and a future commit is refused. It cannot establish the age
of the closure. Without the PR flag the legacy inventory lists commits
at least 48 hours old, with no claim about PR eligibility.

The helper excludes `main`, the default branch, protected branches, keep
entries, `rescue/*`, `salvage/*`, `claude/cto-opus56-seat*`, merge queue
branches and both ends of open PRs, including drafts and reopens.
A fork head with the same name does not hold a local branch open.
An unreadable open PR identity stops the report. A branch that disappears
between listing and reading is recorded as `gone before read`.

## Discovery and request budget

One Git protocol v0 ref advertisement supplies branch names and head SHAs.
Duplicate names, malformed refs or a default head that disagrees with the
REST branch read stop the run. The helper lists open PRs in creation order
through GraphQL, following cursors in groups of up to 100. Duplicate PR
numbers, inconsistent totals and missing or repeated continuation cursors
stop the run. A new inventory starts with a fresh advertisement and PR query.

The default branch, keep entries and other excluded names consume no
discovery batch slots. For up to 50 remaining names per GraphQL request,
the helper reads each exact ref, its head SHA and committer date.
Protection comes from the REST branch endpoint. The workflow token could
not establish it through the GraphQL protection fields in
[preview 52667493353](https://github.com/agentic-machinery/machinery/actions/runs/52667493353).
With `--require-closed-pr` the batch also requests closed and merged PRs by
head name, checks the head repository and SHA, and follows additional
cursors for reused names. A null ref means the branch is gone
(`gone before read`). A changed SHA retains the branch
(`head changed before read`). Missing aliases, GraphQL errors and
contradictory results stop discovery.

With one open-PR page, only the default branch excluded and at most 100
closed PRs per name, the first pass costs the following.

| Branches | Repository, default, keep | Git listing | Open PRs | GraphQL batches | Total reads |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 149 | 3 | 1 | 1 | 3 | 8 |
| 300 | 3 | 1 | 1 | 6 | 11 |

After batching, each candidate needs one REST branch read for protection
and at least seven reads for final checks, or eight for final checks with
`--require-closed-pr`. The helper reserves the minimum of eight or nine
reads before starting a candidate. Every additional PR page counts. It limits
a run to 500 reads including Git listings and reduces the available budget
when REST rate headers show less room above the shared client's reserve.
It processes the oldest eligible heads first. If another final check cannot fit, even during
pagination, the helper discards partial evidence and reports the number
of unchecked candidates in `deferred` in JSON and the Actions summary.
This is a successful pause. Each daily run takes a fresh inventory. No eligibility
decision carries forward. A failed request or incomplete discovery still fails
the job.

## Final checks

The helper first checks the REST branch name, SHA and protection. A moved
head, or any protection value other than the boolean `false`, including a
missing flag, retains the branch. The final REST branch read must independently
return `false` on that same head.

Before listing a head the helper repeats the Git listing, GraphQL open-PR
query and REST reads of the repository, default branch and keep file.
It checks the candidate's head, protection and commit date again through
REST. When required, it independently checks the closed PRs through REST
with the same repository, head name and SHA. A full final page of 100
requires an empty page to confirm completion. A changed default branch,
revision or default protection stops the run. Changed candidate, keep or
open-PR evidence retains the candidate. A different latest PR number
also retains it. Unknown evidence stops the run. The report includes the
source SHA, UTC clock and Git version.

## Restore a branch

For a swept PR head, find the branch, PR number, tip, checksum and bundle
location in `batch_state/branch-archive/stale-local-receipts.jsonl`. Follow
[the bundle restore instructions](worktree-cleanup.md#branch-sweep-evidence-9909).
Verify the recovered tip in an empty repository before republishing.

For a historical deletion by an older workflow, use its successful deletion
summary. If a checkout still has the exact commit, the recovery command is

```bash
git push origin <sha>:refs/heads/<branch>
```

Confirm that the branch has not been recreated before restoring. Do not force
an update over another writer's branch. For an eligible closed PR, open the PR
and use **Restore branch** when GitHub offers it. Confirm the restored head.
A missing action or unavailable commit object means recovery is unverified;
escalate to codex-infra. Git SHA recoverability is temporary: unreachable objects
may be garbage-collected. A SHA alone cannot guarantee recovery.

The separate owner-approved `publish branch-delete` operation has no tip
lease. Never use it to remove closed unmerged PR heads or `rescue/*`.

## Validate and land

Author tests use deterministic API fixtures and owned disposable local Git
remotes, including real matching-SHA deletion and moved-SHA refusal. The local
Git version is recorded as the oracle. No destructive live test is authorized.
Independent critical review freezes an unseen case against the exact source SHA
before execution. Prompt critique, author tests and Git mechanism proof do not
replace that held-out case or exact-head cross-family approval.

Check that both workflow triggers keep read-only permissions, the same
preview arguments and an empty `deleted` field. A skipped job or a zero
deletion count alone cannot establish that the preview ran. Use disposable
local remotes for positive recovery and refusal checks.

References: [Git push lease semantics](https://git-scm.com/docs/git-push),
[branch API](https://docs.github.com/en/rest/branches/branches),
[closed PR API](https://docs.github.com/en/rest/pulls/pulls),
[workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows),
[Restore branch](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-branches-in-your-repository/deleting-and-restoring-branches-in-a-pull-request).

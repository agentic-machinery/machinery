# Remote branch cleanup

Fleet repositories (`learn-ukrainian/learn-ukrainian.github.io`,
`agentic-machinery/machinery`, `agentic-machinery/machinery-infra` and
`kube-dojo/kube-dojo.github.io`) run `stale-branch-cleanup.yml` daily and
through **Run workflow**. Both events run the same standard-library helper
(`python -m lu_machinery.hygiene.remote_branch_cleanup`).
HTTP reads use `lu_machinery.common.github_client` with fresh, uncached responses
and the helper's redirect refusal policy. In `agentic-machinery/machinery`, the
workflow runs the checked-out `lu_machinery` package directly; the other
repositories install the hash-pinned `lu-machinery` release wheel (in an
isolated temporary venv on self-hosted runners).
Select the default branch for manual runs. Branch and tag selections elsewhere
are refused. There is no local apply mode, host timer or local worktree purge.

In machinery, **Run workflow** defaults to a dry run. Leave `dry_run`
checked to run the same eligibility checks without calling Git push.
The JSON and job summary list proposed removals in `would_delete` and
leave `deleted` empty. Clearing the checkbox enables deletion. Scheduled
runs still delete eligible branches. The other repositories have their
own workflows. Check their inputs before starting a manual run.

A preview reports the REST protection flag on the default branch in
`default_protection.rest`. The `reads` count includes each API request and
Git listing. The `candidates` count covers old heads that passed the batch
checks, before individual protection and final checks. See `retained` for
each reason and `deferred` for heads left unchecked.

The job grants only `contents: write` and `pull-requests: read`. Checkout pins
the event SHA and does not persist credentials. The helper verifies the
repository identity, canonical GitHub origin URL and current default-branch
HEAD before deleting anything. Private repositories are refused by default and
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
stops deletion.

A branch qualifies only when its verified HEAD commit's **committer date** is
at least 48 hours old against the run's explicit UTC clock. The helper always
retains `main`, the default branch, protected branches, keep entries,
`salvage/` branches, `claude/cto-opus56-seat*` branches, and all open PR heads
(and bases) belonging to this repository, including draft and reopened PRs.
GitHub merge-queue branches under `gh-readonly-queue/` are skipped before any
per-branch read and recorded as `merge queue branch`; any other listed branch
that returns HTTP 404 when read is recorded as `gone before read` without
failing the run, while all other API errors still fail closed.
With `--require-closed-pr`, a branch also qualifies only when at least one
closed pull request in the same repository has `head.ref` equal to the branch
name and `head.sha` equal to the branch's current HEAD SHA, so branches without
any pull request and branches with commits pushed after their pull request
closed are retained and every deleted branch stays restorable on GitHub.
Fork heads are repository-qualified, so an unrelated fork/name collision does
not exclude a local branch. Unknown PR repository identity fails closed.
Future or malformed timestamps never qualify.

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
contradictory results stop discovery before any deletion.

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
This is a successful pause. The next daily run inventories the remaining
refs again. Deleted refs have left that list, and no eligibility decision
is carried forward. A failed request or incomplete discovery still fails
the job.

## Final checks

The helper first checks the REST branch name, SHA and protection. A moved
head, or any protection value other than the boolean `false`, including a
missing flag, retains the branch. The final REST branch read must independently
return `false` on that same head.

Before each deletion the helper repeats the Git listing, GraphQL open-PR
query and REST reads of the repository, default branch and keep file.
It checks the candidate's head, protection and commit date again through
REST. When required, it independently checks the closed PRs through REST
with the same repository, head name and SHA. A full final page of 100
requires an empty page to confirm completion. A changed default branch,
revision or default protection stops the run. Changed candidate, keep or
open-PR evidence retains the candidate. Unknown evidence stops the run. Git
receives an argument array with an explicit expected-SHA condition:

```bash
git push --force-with-lease=refs/heads/<branch>:<sha> origin :refs/heads/<branch>
```

The implementation also requests porcelain receipts and disables follow-tags
and remote mirror behavior. Git atomically refuses a moved ref. It does not
transactionally bind GitHub metadata to that ref update. A PR, keep entry or
protection change arriving after the final eligibility check and before the
conditional delete is an accepted residual race, with the restore path below.
Do not describe this race as prevented. Include this statement neutrally in the
PR description.

The JSON log and Actions step summary name each actually deleted branch and its
exact SHA. A successful Git deletion receipt is required. A refusal, timeout,
API failure or later absence never counts as a deletion; failures make the job
fail. Summaries include the source SHA, UTC clock and actual Git version.

## Restore a branch

Use the exact name and SHA from the successful deletion summary. In a checkout
that still has the commit object, restore with the existing Git operation:

```bash
git push origin <sha>:refs/heads/<branch>
```

Confirm that the branch has not been recreated before restoring. Do not force
an update over another writer's branch. For an eligible closed PR, open the PR
and use **Restore branch** when GitHub offers it. Confirm the restored head.
A missing action or unavailable commit object means recovery is unverified;
escalate to codex-infra. Git SHA recoverability is temporary: unreachable objects
may be garbage-collected, and a SHA alone is not a permanent backup. This unit
adds no retention system or recovery guarantee.

## Delete one exact branch

For an owner-approved deletion that the daily helper does not cover, use the
closed publisher verb; raw `gh api` writes stay refused:

```sh
.venv/bin/python -m lu_machinery.publish branch-delete \
  --repo OWNER/REPO --branch salvage/old-attempt
```

The name is used exactly: no pattern, no prefix, and no issue number is read
from it. Before the DELETE the verb refuses the default branch, a branch GitHub
reports as protected, a branch any ruleset rule applies to, and a branch that is
the head (in this repository, or with unknown head repository) or the base of
an open PR. Success is a read-back 404 and a JSON receipt with the deleted SHA
for the restore step above. GitHub's reference DELETE takes no expected SHA, so
a push or PR that arrives between those reads and the DELETE is an accepted
residual race, as for the helper. Exit 3 means the DELETE may have landed and
is unverified: read the branch before doing anything else. Exit 75 means a
rate limit refused a request, locally or by GitHub at the DELETE; nothing was
deleted, and a rerun after the reset repeats every check.

## Validate and land

Author tests use deterministic API fixtures and owned disposable local Git
remotes, including real matching-SHA deletion and moved-SHA refusal. The local
Git version is recorded as the oracle. No destructive live test is authorized.
Independent critical review freezes an unseen case against the exact source SHA
before execution. Prompt critique, author tests and Git mechanism proof do not
replace that held-out case or exact-head cross-family approval.

The driver obtains separate workflow code-owner/delegated approval, same-head
branch and merge-group CI, confirms merge and performs common cleanup. After
merge, record a scheduled and a manual run's ID, event and source SHA, confirm
that the real helper executed, and inspect safe actual behavior. A skipped job
or zero deletions alone proves neither trigger nor helper behavior. Pair this
proof with the local positive deletion/refusal oracle before closing #10945.

References: [Git push lease semantics](https://git-scm.com/docs/git-push),
[branch API](https://docs.github.com/en/rest/branches/branches),
[closed PR API](https://docs.github.com/en/rest/pulls/pulls),
[workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows),
[Restore branch](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-branches-in-your-repository/deleting-and-restoring-branches-in-a-pull-request).

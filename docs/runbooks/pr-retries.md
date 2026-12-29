# Retrying a change after closed pull requests

`lu_machinery.publish pr-create` refuses a new pull request with `PR_RETRY_REFUSED` after two
attempts at the same deliverable have closed without merging. Put corrections into the open
pull request when there is one. The refusal names matching open pull requests visible on the
issue timeline.

The retry gate matches pull requests in the same repository whose bodies link the same issue
with `Closes`, `Fixes`, `Resolves` or `Refs` and whose titles match. It ignores case, spacing,
final punctuation, a leading `[hold]` and trailing counters such as `(attempt 3)` or `(retry 3)`.
Use a stable title for each deliverable. For example, two lesson units on one issue can each
have their own title. Rewording a title can make the gate miss a retry.

A merged PR from an owner, member or collaborator can remove the PR it replaced from the
failure count. Its body must link the issue and include both `Supersedes #N` and a
`Replacement reason:` line of at least 20 visible characters. An ordinary retry can use
the same lines to meet the separate duplicate check. Its earlier failures still count
until there is a diagnosis or a documented, merged successor.

The configured `release_issue` in `lu_machinery/config/fleet_repos.yaml` is exempt.

## Write the diagnosis

The refusal names the pull requests and the time the comment must follow. Comment on the issue, starting
with the marker:

```markdown
<!-- retry-diagnosis -->
#31 and #32 failed because <cause>. The next attempt <what changes>.
```

```bash
"$LU_PYTHON" -I -m lu_machinery.publish issue-comment --repo <owner/name> --number <issue> --body-file <file>
```

Then run `pr-create` again. Use a new comment after each further pair of failures. A comment
counts when it meets all three conditions.

- an owner, member or collaborator posted it;
- it has at least 20 visible characters besides the marker;
- it was posted strictly after the closure time in the refusal. Editing an older comment
  keeps its original posting time.

`PR_RETRY_UNVERIFIABLE` means GitHub did not return a readable issue timeline. Nothing was created; run the
command again.

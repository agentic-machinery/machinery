# Retrying a change after closed pull requests

`lu_machinery.publish pr-create` refuses with `PR_RETRY_REFUSED` when pull requests for the linked issue
were closed without being merged and the issue does not say why:

- **Third attempt:** two such pull requests already exist.
- **Same title:** one such pull request has the title of the new one. Case, spacing and final punctuation
  do not make a title different.

A pull request counts when it is in the same repository and its body links the issue with `Closes`, `Fixes`,
`Resolves` or `Refs`. Age does not matter. The `release_issue` in `lu_machinery/config/fleet_repos.yaml` is
exempt, because every release pull request links it.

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

Then run `pr-create` again. The comment counts when:

- an owner, member or collaborator posted it;
- it has at least 20 visible characters besides the marker;
- it is newer than the second closure and, for a repeated title, newer than that pull request's closure.
  Editing an older comment does not change its time, so post a new one.

One diagnosis covers later attempts with new titles, so an epic that many pull requests link needs only one.
The `Supersedes #N` and `Replacement reason:` lines for recent duplicates are a separate check and stay
required.

`PR_RETRY_UNVERIFIABLE` means GitHub did not return a readable issue timeline. Nothing was created; run the
command again.

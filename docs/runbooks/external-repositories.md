# Contribute to an external repository

A host administrator registers a repository only after confirming the account has write access and checking GitHub's exact owner, repository name, and visibility. Keep those details in private host state. The examples below use a fictitious repository.

## Add a target

1. Have the administrator provision a durable primary Git checkout named `example-project` beside the other fleet checkouts under `LU_REPOS_ROOT`. Use a real directory with its own `.git` directory and one canonical origin, such as `https://github.com/example/project.git`. Do not use a linked worktree, URL rewrite, push URL override, or symlink. Agents never need a clone exception.
2. On the dispatch host, atomically install the following document as `external-repos.yaml` beside the **default** machinery host binding, outside all checkouts. Preserve any other registered rows. Use a root-owned regular file with mode `0640` and a group limited to the required service readers. Keep the parent and ancestors root-owned and unwritable by workers. The selector reader rejects symlinks, writable paths and files over 64 KiB. No profile or environment variable selects this file.
3. Restart long-running registry consumers after each change. In a new process, use the normal dispatch command with `--repo example --worktree --owned-path src --dry-run` and a valid brief. Check the planned checkout and base before removing `--dry-run`. For a different default branch, refresh the checkout's remote tracking refs and `origin/HEAD` first, then specify the base, for example `--base origin/trunk`.

```yaml
version: 1
repos:
  example:
    external: true
    github: example/project
    local_name: example-project
    visibility: private
    transport: https
```

Use `visibility: public` for a public upstream. Keys, checkout names, repository IDs and GitHub slugs must be unique, including transfer aliases. A malformed overlay blocks loading. A missing file leaves the packaged catalogue alone.

## Send the contribution

Push only the checked-out task branch at its current tip through the normal guarded Git path. Updates must fast-forward. Both visibilities use the public OPSEC scan. Use the typed publisher's `pr-create --draft` with that branch as the head. Update the title or body with `pr-edit` and discuss it with `pr-comment`. Keep the same issue link and review evidence as for other work. Labels, milestones, administrative writes and merge operations remain with the maintainer.

Dispatch the resolver-selected reviewer against the same key, PR and pinned head. Record the review with `lu_machinery.review.record_cf_verdict`. Check the recorded verdict and SHA. The receipt reports `external-comment-only` because upstream owns its status checks. Use `pr-ready` only after approval. A changed head requires fresh review. Leave merging and queueing to the maintainer. Normal dispatch settlement protects unpublished work and removes clean worktrees. Public Monitor views hide these targets and fleet security alerts stay off.

## Remove a target

Stop new dispatches and wait for existing work, reviews and settlement to finish. Confirm the maintainer's disposition and account for retained worktrees before removing the row. Have the administrator atomically replace the file, or remove it when deleting its last row. Restart registry consumers and confirm a new dry run rejects the old key. Keep the checkout and unpublished work intact.

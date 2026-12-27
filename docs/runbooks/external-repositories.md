# Contribute to an external repository

## Register the checkout

1. Confirm write access, the exact GitHub slug, visibility and default branch. Provision a durable primary checkout under the configured repositories root beside the other fleet checkouts. Use one canonical GitHub origin, with no symlink, linked checkout, URL rewrite or separate push URL. Fetch the base and refresh `origin/HEAD`.
2. Add one row under `repos` in `lu_machinery/config/fleet_repos.yaml`. The fictional example uses the key as its checkout directory. Set `local_name` when the sibling directory has a different name. The key, directory and slug must be unique.

   ```yaml
   example:
     external: true
     github: example/project
     visibility: public
   ```

3. Review and release the registry change through the usual process. Restart long-running consumers to refresh their cached registry. Run a normal dispatch with a valid brief and `--repo example --worktree --owned-path src --dry-run`. Check the planned directory and base before dropping `--dry-run`. Pass the actual base, for example `--base origin/trunk`, when it differs from `origin/main`.

## A private repository

For a fleet-owned project, keep the row outside Git in `.fleet_repos.private.yaml` in the installation's trusted `config_dir`. Use the same checkout preparation as above. Only the installed configuration can grant the private publication exemption. The fictional example uses a private role and keeps review recording enabled.

```yaml
version: 1
repos:
  fernkey:
    github: example/moonfern
    local_name: fern-tree
    transport: https
    role: private-project
    visibility: private
    verdict_recorder: true
    withheld_paths: [records/raw]
```

Omit the file when there are no additions. A duplicate key, checkout, slug, alias or repository ID stops loading. Restart registry consumers after changes and check a dry run with the new key. Keep project names out of public text and Monitor labels.

`withheld_paths` lists literal repository-relative paths. Tasks use fresh local worktrees and omit those paths even with `--full-checkout` or `--sparse-include`. Push checks reject any introduced commit that touches them, including a change later reverted. Sparse checkout controls which files Git writes. Anyone with access to Git objects can still read history, so keep secrets outside the repository.

## Send a contribution

Run the following from the assigned worktree, substituting the registered slug, checked-out branch, base, title and issue reference. Both public and private upstreams use the public publication checks.

```sh
"$LU_PYTHON" -I -m lu_machinery.publish push-branch --repo example/project --branch codex/change
"$LU_PYTHON" -I -m lu_machinery.publish pr-create --repo example/project --base trunk --head codex/change --draft --title "Update the example" --body "Refs #42"
```

Use `pr-edit` for the title or body and `pr-comment` for discussion. Run the normal review loop on the pushed SHA with the same repository key. Pass the slug to the resolver and use its resolved risk for dispatch. Record the verdict with `lu_machinery.review.record_cf_verdict`. By default the receipt says `external-comment-only` and the typed PR comment carries the decision. After the recorded approval, run `"$LU_PYTHON" -I -m lu_machinery.publish pr-ready --repo example/project --number 7` with the actual PR number. A new head needs fresh approval. The maintainer handles labels, milestones, queueing and merging.

The registry header documents each setting. To restrict a row to discussion, set `publisher_verbs: [pr-comment, issue-comment]`. To display a public project, provide a complete `monitor` block with its key, name, accent, sources and `visible: true`. Display settings never authorize private data disclosure.

## Remove a target

Stop new dispatches. Wait for in-flight contributions and reviews to settle, confirm the maintainer's disposition, and account for retained worktrees and unpublished changes. Remove the row through the same review and release process. Restart registry consumers and confirm the dry run rejects the old key. Keep the durable checkout intact.

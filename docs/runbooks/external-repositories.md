# Contribute to an external repository

The fleet can push a contribution branch and open a draft. The upstream maintainer controls checks, labels, queueing and merging.

## Add a target

1. Confirm write access, the exact GitHub slug, visibility and default branch. Add an ordinary row under `repos` in `lu_machinery/config/fleet_repos.yaml`. Choose a unique key and sibling directory. Use `private-external` with `visibility: private` or `public-external` with `visibility: public`. The two registered examples are `nadir-geoai` (dmarton42/NADIR_geoai) and `slovko` (lang-uk/slovko-website).
2. Follow the example below. Record `{landing: maintainer}` in `tests/review/fixtures/fleet_repo_workflows.yaml` and update the transport inventory in `tests/test_sibling_git_https.py`. Run those registry checks and `tests/dispatcher/test_external_repositories.py`. Ship the registry change and restart long-running registry readers.
3. Have the operator provide a durable primary checkout named by `local_name` beside the fleet checkouts. It needs its own Git directory and one canonical origin, such as `https://github.com/lang-uk/slovko-website.git`. Avoid symlinks, linked worktrees, URL rewrites and push overrides. Refresh remote refs and `origin/HEAD`. Use the usual dispatch brief with `--repo slovko --worktree --owned-path src --dry-run` and check the planned checkout. Specify `--base origin/trunk` if the default branch is trunk.

```yaml
  slovko:
    github: lang-uk/slovko-website
    local_name: slovko-website
    transport: https
    role: public-external
    visibility: public
    external: true
    verdict_recorder: false
    security_alerts: false
    monitor: {visible: false}
```

## Send a contribution

Push only the current task branch through the guarded Git path. Updates must fast-forward. Both visibilities use the public OPSEC scan. Use the typed publisher with the upstream slug and `pr-create --draft`. Keep the usual issue link, update the title or body with `pr-edit` and discuss it with `pr-comment`.

Dispatch the resolver-selected reviewer against the same key, PR and pinned head. Record the review with `lu_machinery.review.record_cf_verdict`. Check the typed PR comment and SHA. The receipt reports `external-comment-only` and the recorder posts no commit status. Use `pr-ready` after approval. A changed head requires fresh review. Leave landing to the maintainer. Normal dispatch settlement protects unpublished work and removes clean worktrees. Monitor hides these targets by default and fleet security alerts stay off.

## Remove a target

Stop new dispatches and wait for open work, review and settlement. Confirm the maintainer's disposition and account for retained worktrees. Remove the registry row and corresponding test inventory entries together. Ship the change, restart registry readers and confirm a dry run rejects the old key. Preserve the checkout and unpublished work.

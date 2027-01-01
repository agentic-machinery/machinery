# Process-scoped Git durability for isolated writers

Hosts configure `core.fsync=all` and `core.fsyncMethod=batch` in system Git
configuration so commits, fetches, worktree metadata, and reference updates
survive power loss on XFS and ext4 filesystems. Isolated Git subprocesses in
`lu_machinery` disable system configuration through `GIT_CONFIG_NOSYSTEM` or
`GIT_CONFIG_SYSTEM` to block untrusted hooks, helpers, and URL rewrites.

Any isolated Git helper that writes to a persistent repository must re-inject
the two durability settings at process command scope through
`lu_machinery.git_durability` rather than copying key strings or writing into
repository configuration files.

## Shared helpers

- `apply_git_durability_env(env)` preserves valid leading `GIT_CONFIG_COUNT`
  pairs, removes `GIT_CONFIG_PARAMETERS` and stale or malformed
  `GIT_CONFIG_KEY_*` / `GIT_CONFIG_VALUE_*` entries, and appends
  `core.fsync=all` and `core.fsyncMethod=batch` at command scope.
- `preserve_git_durability_env(env)` calls `apply_git_durability_env(env)`
  whenever `GIT_CONFIG_NOSYSTEM` or `GIT_CONFIG_SYSTEM` is present in `env`,
  so durability survives callers that strip `GIT_CONFIG_COUNT` while keeping
  config-file isolation.
- `git_durability_args()` returns the matching `-c` option tuple for callers
  that assemble a fixed command-line option list.

## Scope

Only paths that write to a persistent repository apply these helpers. Callers
that only read repository metadata or write into throwaway temporary
directories that are removed on exit keep their existing minimal isolation.
Git removes `GIT_CONFIG_COUNT` before it starts the receiving side of a push to
a local path, so that repository is not protected by the pair (measured with
strace).

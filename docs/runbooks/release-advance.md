# Release Advance Runbook

`lu_machinery.release_cut advance` (implemented in `lu_machinery/release_advance.py`) advances the
newest promoted `lu-machinery` release after the cut until both its product adoption pull request
and its machinery post-release pull request are merged and ready to install.

It runs every five minutes from the existing `learn-ukrainian-reconcile.timer` as an
`ExecStartPost` step on `learn-ukrainian-reconcile.service`, so a stopped advancement never fails
reconciliation.

## What one run does

Each invocation acquires a non-blocking exclusive lock, skips while `release_cut` holds its own
lock, and performs at most one due step on the newest promoted release:

1. **Product adoption PR (`release/lu-machinery-<version>`):**
   - Waits while an exact-head review task is spawning or running.
   - Records a settled, attested review of the exact present head through
     `lu_machinery.review.record_cf_verdict` from the primary product checkout.
   - Once exact-head approval is recorded and CI checks are green on that same head, queues the PR
     through `lu_machinery.publish pr-merge --match-head <sha> --expect-queue <bool>`.
   - Waits while the PR is in the merge queue.
   - Never starts or touches the post-release PR until the adoption PR is `MERGED`.
2. **Machinery post-release PR (`release/start-<next>`):**
   - Starts `lu_machinery.release_cut post-release --x-agent <trailer> --no-alert` once when no
     post-release PR exists yet, taking the `X-Agent` trailer from `--x-agent`, configuration, or
     the merged adoption PR commit.
   - Advances an existing open post-release PR through the same review recording, CI check, and
     `publish pr-merge` sequence without opening a duplicate PR or dispatching a second review.
3. **Messages (two only, sent once to `claude-cto`):**
   - **Ready to install:** sent once after both PRs are `MERGED`, carrying the version, release
     commit SHA, and verified wheel, sdist, and `SHA256SUMS` SHA-256 digests.
   - **Stopped:** sent once on any blocking failure (rejected, unreadable, unattested, or stale-head
     review; red CI check; moved head; queue ejection; draft/held/closed PR; missing or mismatched
     digests).

## Kill switch

Set `enabled` to `false` in `~/.config/machinery/release_advance.json` (or the file named by
`LU_RELEASE_ADVANCE_CONFIG`) to stop advancement on the next run with no service restart:

```json
{"enabled": false}
```

Existing `release_cut` subcommands (`cut`, `post-release`, `dispatch-review`, `check-changelog`)
keep working unchanged.

## Manual commands

```bash
.venv/bin/python -I -m lu_machinery.release_cut advance --json
.venv/bin/python -I -m lu_machinery.release_cut advance --resume --json
```

Use `--resume` only after resolving a stopped condition manually.

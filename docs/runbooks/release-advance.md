# Release Advance Runbook

`lu_machinery.release_cut advance` (implemented in `lu_machinery/release_advance.py`) advances the
newest promoted `lu-machinery` release after the cut until both its product adoption pull request
and its machinery post-release pull request are merged and ready to install.

It runs every five minutes from the existing `learn-ukrainian-reconcile.timer` as an
`ExecStartPost` step on `learn-ukrainian-reconcile.service`, so a stopped advancement never fails
reconciliation.

## What one run does

`release_cut cut` releases `release-cut.lock` as soon as the release is promoted, the adoption PR
is marked ready, and its adoption review is dispatched or waiting for CI. It exits without waiting for
`complete_adoption_review()`, without opening a premature post-release PR before adoption merges,
and without sending a duplicate happy-path `claude-cto` notice.

Each `release_cut advance` invocation acquires a non-blocking exclusive lock, skips while
`release_cut` holds its own lock, and performs at most one due step on the newest promoted release:

1. **Product adoption PR (`release/lu-machinery-<version>`):**
   - Before dispatch, waits for the required CI Gate to succeed on the current head and for
     all other CI checks to settle without failures. The reviewer receives the CI result and
     published wheel URL and digest inline.
   - Waits while an exact-head review task is spawning or running. A finding-free reply
     with `overall.review_complete: false` publishes no verdict. One retry can run on the
     same green head. A second incomplete attempt stops advancement.
   - Records a settled, attested review of the exact present head through
     `lu_machinery.review.record_cf_verdict` from a real Git checkout (anchoring to the target
     repository checkout even if `primary_root` is a non-repo working directory).
   - Once exact-head approval is recorded and CI checks are green on that same head, queues the PR
     through `lu_machinery.publish pr-merge --match-head <sha> --expect-queue <bool>`.
   - Waits while the PR is in the merge queue.
   - Never starts or touches the post-release PR until the adoption PR is `MERGED`.
2. **Machinery post-release PR (`release/start-<next>`):**
   - Once the adoption PR is `MERGED`, verifies its GitHub `mergeCommit` SHA against release
     provenance (checking that `uv.lock` at that exact commit pins the released wheel URL and
     SHA-256) and fails closed if missing or mismatched.
   - Starts
     `lu_machinery.release_cut post-release --x-agent <trailer> --product-commit <sha> --adopt-pr <number> --no-alert`
     from the same trusted package that runs `advance` once when no post-release PR exists yet,
     taking the `X-Agent` trailer from `--x-agent`, configuration, or the merged adoption PR
     commit. Passing `--product-commit` and `--adopt-pr` updates
     `.github/workflows/product-consumer.pin` to the merged adoption commit whose `uv.lock` was
     verified against the release (while still retaining any concurrent pin update merged to
     machinery `main` after the release tag). Standalone `post-release` enforces the same
     merged-adoption and `uv.lock` proof before writing a promoted release's post-release PR.
   - Applies the same CI check before review dispatch. When the product pin changes,
     the brief includes the merged adoption PR number and commit.
   - Advances an existing open post-release PR through the same review recording, CI check, and
     `publish pr-merge` sequence without opening a duplicate PR or duplicating an active review.
3. **Messages (two only, sent once to `claude-cto`):**
   - **Ready to install:** sent once after both PRs are `MERGED`, carrying the version, release
     commit SHA, and verified wheel, sdist, and `SHA256SUMS` SHA-256 digests.
   - **Stopped:** sent once on any blocking failure (rejected, unreadable, unattested, or stale-head
     review; red CI check; moved head; queue ejection; draft/held/closed PR; missing or mismatched
     digests).

## Kill switch and transition cut

Set `enabled` to `false` in `~/.config/machinery/release_advance.json` (or the file named by
`LU_RELEASE_ADVANCE_CONFIG`) to stop advancement on the next run with no service restart:

```json
{"enabled": false}
```

For the first transition cut before a release containing new `post-release` flags is installed on
the host, set `{"enabled": false}` in `~/.config/machinery/release_advance.json` so the older
installed timer cannot race Stage 2 without `--product-commit`. Run both `cut` and `advance` from
the candidate source checkout (`PYTHONPATH="$MACHINERY" ... -P`, overriding
`LU_RELEASE_ADVANCE_CONFIG` to an enabled config path); `advance` launches `dispatch-review` and `post-release` from
that same source package rather than the stale installed `-I` wheel. Re-enable
`~/.config/machinery/release_advance.json` after installing the new wheel.

Existing `release_cut` subcommands (`cut`, `post-release`, `dispatch-review`, `check-changelog`)
keep working unchanged.

## Manual commands

```bash
.venv/bin/python -I -m lu_machinery.release_cut advance --json
.venv/bin/python -I -m lu_machinery.release_cut advance --resume --json
```

Use `--resume` only after resolving a stopped condition manually.

# Release Advance Runbook

`lu_machinery.release_cut advance` (implemented in `lu_machinery/release_advance.py`) runs the
batched `lu-machinery` release pipeline end to end: evaluating the scheduled **04:00 UTC** and
**17:00 UTC** release windows, advancing the newest promoted release through product adoption and
machinery post-release pull requests, executing canary-first rollout with live health + version
checks and automatic rollback, and reporting concise outcomes to `claude-cto`.

It runs every five minutes from the existing `learn-ukrainian-reconcile.timer` as an
`ExecStartPost` step on `learn-ukrainian-reconcile.service`, so a stopped advancement never fails
reconciliation.

## Scheduled release windows and cut gate

Automated batched cuts replace the prior single daily 06:00 UTC release train and run in two UTC
windows each day: **04:00 UTC** and **17:00 UTC** (30-minute default trigger grace window).

When `scheduled_cut` is enabled (via `release_advance.json` or `--scheduled-cut`) and no earlier
promoted release is waiting to install, `release_cut advance` checks `main` in each active window
using the same gate as `release_cut cut --scheduled`:

1. **Runtime-affecting changes:** non-bump commits merged to `main` since the last full release
   must touch at least one runtime-affecting path (`lu_machinery/` excluding the `MANIFEST.in`
   CI-census/lint baselines, `agents_extensions/shared/`, `packaging/`, `pyproject.toml`,
   `uv.lock`, `MANIFEST.in`, `package.json`, `package-lock.json`, `.nvmrc`, `.python-version`,
   or `.github/workflows/pins.txt`). Doc-only, test-only, or workflow-only changes skip silently
   with zero cuts and zero notifications.
2. **Green `main` `CI Gate`:** the newest `CI Gate` push run on `main`'s HEAD must be `completed`
   with `success` (and a valid attempt-specific CI evidence receipt inside `release_cut cut`).
   Pending CI waits for the next tick within the window without cutting; failing or cancelled CI
   halts that window and alerts `claude-cto` once (`step: scheduled_cut_gate`).
3. **At most once per window:** each UTC window slot (`YYYY-MM-DDTHH:MMZ`) is persisted in
   `state.json`, preventing duplicate cuts in the same window.

`advance` starts the cut pinned to the window it admitted
(`cut --scheduled --now <slot start> --windows-utc <slot HH:MM>`), so configured `windows_utc` or
`window_grace_minutes`, or a clone that finishes after the grace ends, cannot make the cut skip a
window `advance` already approved. If the cut's own preflight still skips (for example, `main` was
already released), the slot is recorded as `cut_skipped`, not as a started cut, and nothing is
sent.

**Capacity checks run before cloning.** At the start of `cut` and `pre-cut`, the runner first
checks the managed scratch leases for earlier cuts. It reclaims only preserved `lu-release-cut`
leases whose newest write is more than an hour old, with an exclusive lock and proof that the owner
and any recorded child group are gone. Live, locked, recent and uncertain leases stay in place.

The runner budgets 4 GiB for the cut's clones, build and acceptance checks. A live canary adds its
own checkout, image and environment estimate. When home and work share a filesystem the runner
checks their combined peak against the dispatch refusal threshold. On separate filesystems it
checks each where the bytes will land. It also checks the canary routes' shared memory and load
admission before cloning. The early check reserves for a live canary before the candidate head is
known, so it can defer a cut that would later reuse verified receipts. Preflight checks the
candidate's actual route plan before building.

**A preflight refused for a passing reason waits.** If the projected disk use reaches the refusal
threshold, or dispatch admission defers the canary for load, memory pressure, shared pool capacity
or another release's hold, the cut exits 4. Nothing is built, no version is used and managed work
is removed.
`advance` records the slot as `waiting` with the reason and the number of tries, sends nothing, and tries
again on every run until the window closes. Then the window stops with one alert that names both. If that
version is released by hand meanwhile, the slot becomes `cut_skipped` and nothing is sent. A work
directory that cannot be removed ends the window at once.

**Failure evidence.** After a failure or a test-slot deferral, look under
`lu-release-cut/evidence/<invocation>/` in the configured machinery state root, or under
`<work>/evidence/` with `--work`. The cut prints the directory and retains `cut.log`,
`markers.log`, the product JUnit reports and the CI, GitHub proof and review receipts that exist.
For post-release recovery it also keeps the exact PR body as `post-release-body.md`.
It removes the remaining scratch after saving the evidence. A caller's pre-existing `home` in
`--work` is kept. Recovery of an old preserved cut uses the same evidence selection. If export or
removal fails, the cut reports the error and returns 1.

Any other cut that fails, or is stopped at its one-hour limit, halts the window at once and alerts
`claude-cto` once (`step: scheduled_cut_start`); the state and the alert keep the cut's exit code,
failed step and failed tests. The state keeps the newest 60 windows. An unpublished alert is resent
on a later tick, even after its window has closed.

**Manual blocker cuts:** for genuine blockers that cannot wait for 04:00 or 17:00 UTC, `claude-cto`
may authorize and run a manual cut directly (`release_cut cut --x-agent <trailer>`, without
`--scheduled`).

## Release replay

The [review policy](../../agents_extensions/shared/skills/review-loop/references/policy.md#release-replay-and-audit-3908)
defines the release exceptions, sampling and rollback. Use the classifier from the installed trusted
release or the trusted main checkout. Never execute a proposed checker. A successful replay skips
only review dispatch and the approval requirement. CI, rejection checks, custody, merge eligibility
and the queue's independent replay still apply. The steps below describe review when it is required.

Merge the pin move only when the latest promoted release already has its post-release PR merged.
The new reader needs the pin at its new path in the tagged commit, so finish any pending record
with the old reader first. For the first cut after the pin moves, use the transition procedure under
[Configuration and kill switch](#configuration-and-kill-switch). Older wheels look under
`.github/workflows/` and cannot read the new pin. Do not copy it back. A missing pin stops the cut.

Product adoption remains reviewed until a separate reviewed product change installs the gate and
its dependencies (including PyYAML and packaging) from trusted main in an isolated environment,
keeps the candidate as data only, and sets `LU_REVIEW_RUNTIME: trusted-main` on the step running
`-m lu_machinery.ci.queue_review_gate` in the `ci-gate` job in `.github/workflows/ci.yml`. Both the
PR and queue check this declaration on main. The queue also requires the live step setting.
The first adoption that installs support for this protocol still needs a review.

### Before activation

The last 14 complete UTC days before the change were 2026-12-14 through 2026-12-27 inclusive.
Compare the same measures after 14 days of operation. Refresh this table before activation if
the release window moves.

| Repository | Merged PRs | Reviewed heads | Heads per PR | Repaired PRs | Reverted PRs |
| --- | ---: | ---: | ---: | ---: | ---: |
| Machinery | 805 | 1,484 | 1.843 | 4 | 0 |
| Product | 507 | 914 | 1.803 | 0 | 0 |

Count distinct heads per PR in cross-family and red-team verdict comments. Use the GitHub merged
PR list, then match named repairs and reverts in subsequent main commit messages within the same
window using `telemetry.process_report._links`. Count each affected PR once per measure. Machinery
repairs named #3499, #3501, #3505 and #3519. This window misses unlinked repairs and later events.

For replay, filter each merged change by its complete file count, names and statuses, then apply
the structural checks to whole before/after blobs and published release metadata. Five machinery
changes passed unchanged. Replaying the historical pin under its new name admitted 26 more.
The other 17 of 48 records lacked the current provenance or a reproducible release. Of 46 product
adoptions, 29 passed the file and wheel checks and 17 included other files. None qualified for
activation on the old product workflow. No page index qualifies.

## What one run does

`release_cut cut` releases `release-cut.lock` as soon as the release is promoted, the adoption PR
is marked ready, and its review is handed off. A `waiting_ci` receipt leaves the first dispatch
to `advance` without holding the cut lock. Standalone `dispatch-review` exits 3 on
`waiting_ci`. The next `advance` run checks again, including when a previous version
returned that receipt with exit 0. The cut exits without waiting for
`complete_adoption_review()`, without opening a premature post-release PR before adoption merges,
and without sending a duplicate happy-path `claude-cto` notice.

**Adoption review seat:** automated product adoption reviews route to Neon (`gemini-4-neon-high`
via `--agent agy --agy-account b`) instead of Sol (`codex:b`) whenever the review resolver marks
that seat eligible. All cross-family, risk-floor, health, and recordability gates remain enforced;
if Neon on AGY account `b` is excluded (e.g. same-family authorship or an account outage),
dispatch falls back cleanly to the resolver's top eligible cross-family seat.

Each `release_cut advance` invocation acquires a non-blocking exclusive lock, skips while
`release_cut` holds its own lock, and performs at most one due step on the newest promoted release:

1. **Product adoption PR (`release/lu-machinery-<version>`):**
   - A missing or pending CI Gate defers dispatch until it succeeds on the current head.
     The review's own pending status does not block dispatch. A failed check, a changed
     head or an unverifiable rollup stops dispatch. The brief supplies the CI result
     and published wheel URL and digest. Enqueue checks the full rollup again.
   - After a CI failure, a green replacement commit on the same PR gets its own
     review. The previous approval cannot authorize enqueue. The saved `red_ci_head`
     identifies the superseded run across retries. A recorded rejection still stops the release.
   - Waits while an exact-head review task is spawning or running. A finding-free reply
     with `overall.review_complete: false` publishes no verdict. The next run on the same
     green head starts one automatic retry. A second incomplete attempt stops advancement
     and sends one notice identifying the PR and head.
   - Records a settled, attested review of the exact present head through
     `lu_machinery.review.record_cf_verdict` from a real Git checkout (anchoring to the target
     repository checkout even if `primary_root` is a non-repo working directory).
   - Once any required approval is recorded and CI checks are green on that same head, queues the PR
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
     `.github/product-consumer.pin` to the merged adoption commit whose `uv.lock` was
     verified against the release (while still retaining any concurrent pin update merged to
     machinery `main` after the release tag). Standalone `post-release` enforces the same
     merged-adoption and `uv.lock` proof before writing a promoted release's post-release PR.
   - Applies the same CI check before review dispatch. When the product pin changes,
     the brief includes the merged adoption PR number and commit.
   - Advances an existing open post-release PR through the same review recording, CI check, and
     `publish pr-merge` sequence without opening a duplicate PR or duplicating an active review.
   - A review start that dispatch admission defers (host load, launch interval, no free slot), for
     either PR, reports `waiting` and the next run tries again. After `admission.release_wait_s`
     (`admission_limits.json`, one hour) of deferrals the release stops and reports.
   - A review checkout that cannot be read also reports `waiting`. It is tried once more on the next
     run, then the release stops. Any other refusal stops at once.
   - The recorder finds the reviewed repository's checkout from any fleet checkout it starts in: the
     product's through `LU_PRODUCT_ROOT`, any other as a sibling. The review's own worktree is not
     needed; it is removed when the review ends.
   - A stop for red CI (`adopt_ci`, `post_release_ci`) clears itself once the same pull request has a
     new head with green checks: the next run goes on as after `--resume`. Green CI on the same head, a
     closed or replaced pull request and every other stop stay until `--resume`.
3. **Canary-first rollout and automatic rollback (Stage 3):**
   - Requires release provenance and verified `uv.lock` pin on product `main`.
   - When `rollout.enabled` is `true`, verifies a valid previous release exists for rollback, then:
     1. Installs the new release on the **canary** target first (`canary_install`).
     2. Verifies live health **and** exact observed runtime version on the canary target
        (`canary_verify`). On failure or version mismatch, automatically rolls back the canary
        target to the previous verified release, verifies rollback restoration, never touches the
        primary/main target, and halts.
     3. Only after canary passes, installs the new release on the **primary (main)** target
        (`main_install`) and verifies live health **and** exact observed runtime version
        (`main_verify`). On failure or version mismatch, automatically rolls back both **main**
        and **canary** targets to the previous verified release, verifies restoration, and halts.
   - Before it modifies each target, `advance` records the rollout (stage and previous release) in
     `state.json`. Main is the runtime `advance` itself runs from, so once main is installed the
     installed version no longer proves the rollout finished: while a recorded rollout has not
     sent its success notice, `advance` never reports `already_installed` and never starts a
     window cut. A halted rollout keeps reporting `stopped` (retrying an undelivered alert) until
     `--resume`; a rollout interrupted before verification is re-run on the next tick from the
     recorded previous release; a rollout verified on both targets whose notice failed only
     retries the notice. Once a rollout has reached main, the record keeps the main stage, and a
     canary failure on a later attempt rolls back main as well as canary. If `rollout.enabled` is
     turned off while a recorded rollout is unverified, `advance` stops at `rollout_resume` instead
     of sending `ready to install`; re-enable rollout and run `--resume` to verify or roll back.
   - When `rollout.enabled` is `false` (default when unconfigured), emits one `ready to install`
     message with the release digests (version, release commit SHA, and verified wheel, sdist,
     and `SHA256SUMS` SHA-256 digests) after both PRs are `MERGED`.
4. **Notification discipline (sent once to `claude-cto`):**
   - **Failure alert:** sent once on any blocking failure (`scheduled_cut_gate`, a rejected,
     unreadable, unattested, or stale-head review, red CI check, moved head, queue ejection,
     draft/held/closed PR, `canary_install`, `canary_verify`, `main_install`, `main_verify`, or
     missing or mismatched digests), explicitly naming the stopped `step:` and, for rollout
     failures, the `rollback:` status (previous version, targets restored, and whether rollback
     verification succeeded or failed).
   - **Summary success notice:** sent **once** when the release window completes cleanly (either
     after canary + main rollout verification succeeds, or `ready to install` when rollout is
     unconfigured). No intermediate chatter is sent for PR merges, canary pass, or doc-only skips.

## When a whole-wheel guard stops the cut

The "Whole-wheel consumer invariants" in `.github/product-consumer.pin` are product guards
that walk the installed `lu_machinery` package. A new or changed module can fail one without any
product test importing it. The cut runs them as product key tests before the tag. A failing node
stops the cut by node ID. Nothing is published and no version is consumed. The next window retries.

If the candidate is right and the guard needs to learn the change (for example, a handling row for a
new module), clear it in this order:

1. **Land a product change that accepts both wheels.** Product `main` still installs the previous
   release, so the guard must hold with that installed wheel and with the candidate. Run the guard
   files with the candidate wheel from the failing cut's `dist/` as well, and record both runs in the
   product PR (learn-ukrainian #13695 shows the pattern).
2. **Then advance the pin.** Open a machinery PR that moves `commit` in
   `.github/product-consumer.pin` to the green product `main` commit holding that change.
   Its `Installed wheel` CI job runs the pinned files with the wheel built from the PR merge
   candidate. That proves the guard passes with the candidate.

Do not advance the pin first. Until the product change lands, the pinned guard fails every machinery
wheel that carries the change, and machinery CI turns red. Do not remove the guard from the pin or
skip it to let a cut through. A pinned node that skips is not proven. The cut names every skipped
key-test node in `cut.log` and in the release's Acceptance notes ("Product key tests (… skipped: …)"),
so a both-wheel guard that skips on one wheel stays visible.

## Configuration and kill switch

Configure `release_advance` in `~/.config/machinery/release_advance.json` (or the file named by
`LU_RELEASE_ADVANCE_CONFIG`). Malformed JSON, unknown keys, missing canary/main targets when
`rollout.enabled` is `true`, or unknown command placeholders fail closed.

Set `enabled` to `false` to stop advancement on the next run with no service restart:

```json
{"enabled": false}
```

Example configuration enabling the 04:00 / 17:00 UTC scheduled windows and canary-first rollout
using generic target roles (supply host-specific target executables in local private host config).
Commands execute as argv arrays with no shell interpolation. `install_command` accepts `{version}`,
`{previous_version}`, `{wheel_sha256}` and `{commit_sha}`; `health_command`, `version_command` and
`rollback_command` accept only `{version}` and `{previous_version}`. Any other placeholder fails
closed when the configuration loads, before a target is modified:

```json
{
  "enabled": true,
  "x_agent": "claude/claude-opus-5-6",
  "scheduled_cut": true,
  "windows_utc": ["04:00", "17:00"],
  "window_grace_minutes": 30,
  "rollout": {
    "enabled": true,
    "canary": {
      "name": "canary",
      "install_command": ["/path/to/release-target", "install", "canary", "{version}", "{wheel_sha256}"],
      "health_command": ["/path/to/release-target", "health", "canary"],
      "version_command": ["/path/to/release-target", "version", "canary"],
      "rollback_command": ["/path/to/release-target", "rollback", "canary", "{previous_version}"]
    },
    "main": {
      "name": "primary",
      "install_command": ["/path/to/release-target", "install", "primary", "{version}", "{wheel_sha256}"],
      "health_command": ["/path/to/release-target", "health", "primary"],
      "version_command": ["/path/to/release-target", "version", "primary"],
      "rollback_command": ["/path/to/release-target", "rollback", "primary", "{previous_version}"]
    }
  }
}
```

For a transition cut before a release containing new `post-release` or `--scheduled` flags is
installed on the host, set `{"enabled": false}` in `~/.config/machinery/release_advance.json` so
the older installed timer cannot race Stage 2. Run `cut` and `advance` from the candidate source
checkout (`PYTHONPATH="$MACHINERY" ... -P`, overriding `LU_RELEASE_ADVANCE_CONFIG` to an enabled
config path); `advance` launches `cut`, `dispatch-review` and `post-release` from that same source
package rather than the stale installed `-I` wheel. Re-enable
`~/.config/machinery/release_advance.json` after installing the new wheel.

Existing `release_cut` subcommands (`cut`, `post-release`, `dispatch-review`, `check-changelog`)
keep working unchanged.

## Manual commands

```bash
.venv/bin/python -I -m lu_machinery.release_cut cut --scheduled --x-agent claude/claude-opus-5-6
.venv/bin/python -I -m lu_machinery.release_cut advance --json
.venv/bin/python -I -m lu_machinery.release_cut advance --scheduled-cut --json
.venv/bin/python -I -m lu_machinery.release_cut advance --resume --json
```

Use `--resume` only after resolving a stopped condition manually. A repaired red-CI stop needs none.

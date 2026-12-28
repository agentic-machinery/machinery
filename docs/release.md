# Releasing lu-machinery

Consumers install a released `lu-machinery` wheel pinned by version and
SHA-256. The product pins the wheel in `uv.lock`. Kube-dojo pins it in
`requirements-machinery.lock`.

## Batched release windows (04:00 and 17:00 UTC)

Approved 2026-12-19 (`agentic-machinery/machinery#3012`). It replaces the
prior single daily 06:00 UTC release train and ad-hoc release-when-ready
policy ([historical record](decisions/2026-11-21-release-when-ready.md)).

Automated `lu-machinery` releases run in two scheduled UTC windows each day:
**04:00 UTC** and **17:00 UTC** (each with a 30-minute default trigger grace
window). An automated window cuts a release **only when both gates pass**:

1. **Runtime-affecting changes since the last full release (`v<full>`):**
   non-bump commits merged to `main` after `v<full>` must touch at least one
   runtime-affecting path (`lu_machinery/` excluding the `MANIFEST.in`
   CI-census/lint baselines, `agents_extensions/shared/`, `packaging/`,
   `pyproject.toml`, `uv.lock`, `MANIFEST.in`, `package.json`,
   `package-lock.json`, `.nvmrc`, `.python-version`, or
   `.github/workflows/pins.txt`). Post-release version-bump commits are
   excluded from this path scan so a doc-only, test-only, or workflow-only PR
   merged after a bump never triggers an empty churn cut. When no
   runtime-affecting change exists, the scheduled window skips silently
   (exit 0, `unchanged`).
2. **Green `main` `CI Gate`:** the newest `CI Gate` push run on `main`'s HEAD
   must have completed with `success` and a valid attempt-specific CI evidence
   receipt. Pending, cancelled, or failing `main` `CI Gate` runs never cut a
   release.

The complete precondition list is the preflight in Cut a release (step 1),
which `release_cut cut --scheduled` and `release_cut advance` enforce using
the same gate logic.

**Manual blocker cuts** remain supported whenever a genuine blocker cannot
wait for the next scheduled UTC window. `claude-cto` authorizes and runs a
manual cut directly (`release_cut cut --x-agent <trailer>`, without
`--scheduled`) once the fix is on a green `main` and carried findings are
[reconciled](#changelog). `release-cut.lock` guarantees two cuts never
overlap. Do not rebuild or replace a version that was already published, and
do not move a tag.

**Automated adoption review** routes product adoption PRs to Neon
(`gemini-4-neon-high` via `--agent agy --agy-account b`) instead of Sol
(`codex:b`) whenever the review resolver marks that seat eligible, falling
back cleanly to the resolver's top eligible cross-family seat only if Neon
on AGY account `b` is excluded (for example, same-family authorship or an
account outage).

**Canary-first rollout and automatic rollback** (when rollout targets are
configured in `release_advance.json`): once both release PRs are `MERGED` and
product `main`'s `uv.lock` pins the verified wheel, `release_cut advance`
installs and verifies live health + exact runtime version on the **canary**
target first before promoting to the **primary (main)** target, then verifies
live health + runtime version on the primary target as well. On any failed
install, health check, or version mismatch at either stage, automation
automatically rolls back all modified targets to the previous verified release
and halts progression (fail closed).

**Notification discipline:**
- On any failure (red `main` CI in a scheduled window, review/CI/queue stop,
  or canary/main rollout failure), automation alerts `claude-cto` once via
  Fleet Comms, explicitly naming the stopped step and (for rollout failures)
  the rollback status.
- When a release window completes cleanly, automation sends **exactly one**
  concise summary success notice to `claude-cto` (no intermediate chatter).
- No-op windows (outside 04:00/17:00 UTC or no runtime-affecting changes) emit
  no notifications.

**One infra pin PR per window.** A window ships at most one release, and that
release gets exactly one `infra-private` pin PR, titled
`chore(release): pin lu-machinery <version> for rehearsal, runtime and CI`,
which moves the rehearsal, runtime and CI pins together. The Monitor
Releases page finds the PR by this exact title. If an earlier release's pin
PR is still open when the next one is cut (for example after a manual blocker
cut), move that PR to the newer version instead of opening a second one.

## Rollout gate drill

Record the passing clean-machine drill for the exact release selected for the v0.7.0
rollout gate in a comment on [issue #866](https://github.com/learn-ukrainian/machinery/issues/866).
Include the release identity and complete drill results.

## Rollback

Rollback is to the previous pin. Restore the previous consumer lock, wheel,
configuration, the matching Node prefix and generated deployments, then
verify behaviour, including the ACP known-answer checks. Reverting the lock
alone is not a rollback. The host wheelhouse keeps the previous release's
wheel and dependencies so that restore can be done offline. The steps are
under Consumers.

## Identity

A release is identified by its exact version, the machinery `main` commit it
was built from, and the SHA-256 of its wheel. The annotated tag `v<version>`
points at that commit. Each version is built once. A defect in a published
release is fixed by a new version, never by rebuilding or replacing assets.

The cut needs only the registered machinery checkout's `user.name` and
`user.email` (no environment variables). It passes that identity on the
annotated tag and on every commit. A checkout without both fails in
preflight, before the wheel build.

## Changelog

`CHANGELOG.md` at the repository root follows
[Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/). It has one
section per release and an `Unreleased` section on top. The release command is
the only writer; worker PRs do not edit `CHANGELOG.md` (`check-changelog` in
CI Gate checks that `Unreleased` is empty). If `Unreleased` holds stray lines
when a release is cut, preflight and the post-release PR do not refuse the cut:
the cut deterministically folds unique lines under the new release heading
(dropping duplicates of generated PR titles), prints what changed, and clears
`Unreleased` in the post-release PR. If that release is withdrawn (`[YANKED]`),
the next cut carries any non-generated entries from contiguous `[YANKED]`
sections above `v<full>` into the replacing release's notes so they ship once.

Each section is generated from the squash titles of the PRs merged in
`v<full>..v<version>` (`git log --first-parent --format=%s`), oldest first,
each ending with its PR link. `feat` titles go under Added, `fix` under Fixed,
other titles whose description starts with remove, retire, delete or drop under
Removed, and the rest under Changed. The post-release PR is left out. The
section is the start of the GitHub release notes, and the post-release PR adds
it under `## [$V] - YYYY-MM-DD` (the UTC release date) with the
`<a id="v$V"></a>` anchor line above it, leaves `Unreleased` empty and adds the
`[$V]` compare link (`compare/v<full>...v$V`; `Unreleased` compares
`v$V...HEAD`). A withdrawn version's heading ends with `[YANKED]`.
`<full>` is the last full release before `v$V`: the newest earlier tag whose
GitHub release is not a pre-release. A withdrawn pre-release, or a tag with no
release, shipped nothing, so the PRs it held are listed again under the next
version. `<full>` is the previous tag unless that tag was withdrawn.

CI Gate runs `check-changelog`, which fails on a non-empty `Unreleased`, on
pull requests, merge groups and manual runs, but not on a push to `main`, so
lines already there do not turn that head's push run red.

Before cutting the release, reconcile every carried ID in the PR ledger for
each PR merged after `v<full>` through the candidate commit against an owned
`known-issue` ticket that names the PR and ID. Use the recorder's
`Residuals:` comment only to cross-check the ledger. The recorder omits that
line when a review carries a P2. If a ticket is missing, wait for `claude-cto`
to file it before cutting the release. List every `known-issue` ticket the
release fixed or that is still open.

The `/machinery` page links the installed version to
`CHANGELOG.md#v<version>` on `main`, so the anchor line is required.

## What a release holds

- One wheel and one sdist, built once from the tagged commit.
- `SHA256SUMS` listing both (`sha256sum` format).
- The GitHub release `v<version>` with those three files as assets.
- The host wheelhouse (its location is host configuration in infra-private)
  holds the same wheel bytes plus every wheel of this commit's runtime closure
  (the `uv.lock` export under Dependency lock). It keeps the previous release's wheel and
  dependencies, so a consumer can roll back offline.
- The machinery-owned `package.json`, `package-lock.json` and `.nvmrc` ship
  with the wheel at `share/lu-machinery/node-contract` under its environment.
  Retain the release's npm cache and provisioned Node prefix alongside its
  wheelhouse, with the same current/previous-release retention policy. The
  prefix includes lock-verified package archives for offline integrity checks.
- The wheel installs `.github/workflows/pins.txt` at `share/lu-machinery/ci/pins.txt`
  under its environment.

## Dependency lock

`uv.lock` records core, runtime extras, and development groups from
`pyproject.toml` with the SHA-256 of each locked wheel and sdist.
`pyproject.toml` `[tool.uv] required-version` names the one uv release that
writes and reads it (`UV_VERSION` in `.github/workflows/pins.txt`), and
`.python-version` names the CPython that machinery CI runs;
`requires-python` stays the supported floor. Change a dependency in
`pyproject.toml`, then run `uv lock` (or `uv lock --upgrade-package NAME`);
CI's `uv sync --locked` fails when the lock no longer matches, and refuses
any wheel whose hash differs from the lock. Semgrep runs in its own
environment. The opt-in permission test gets MCP from the `test`
dependency group. The release build tools come from the locked `build`
dependency group in `pyproject.toml` and `uv.lock`, exported with hashes and
installed with `pip install --require-hashes --only-binary=:all: --no-deps`. The
product consumer check uses the job's checksum-verified `UV_VERSION`.

uv gives third-party distributions a seven-day cooldown. A temporary third-party
override inside that window is allowed only through a dated entry for the
affected package in `[tool.uv].exclude-newer-package`; open-ended third-party
exceptions are not allowed. Choose a UTC cutoff just after the upload of the
last distribution needed for the fix, record the advisory or reason and a
removal date in a comment, and regenerate the lock with
`uv lock --upgrade-package NAME`. Remove the entry and regenerate the lock once
the last required distribution is seven days old. The first-party
`lu-machinery = false` entry lets the release cut adopt a newly published
machinery wheel in the product.
See [uv's package cutoff settings](https://docs.astral.sh/uv/reference/settings/#exclude-newer-package).

`.github/dependabot.yml` schedules weekly grouped updates for npm and GitHub Actions
with a seven-day cooldown (`cooldown.default-days: 7`) on version updates. Security
updates are eligible immediately. The config leaves out uv until Dependabot bundles
uv 0.13.9 or newer. Update actions coupled to `.github/workflows/pins.txt` together
with their pin records. Adopt the latest eligible releases and fix compatibility in
machinery. Lockfiles record the exact resolved versions. Every dependency PR requires
exact-head review and a green `CI Gate`.

Open a manual PR for an urgent uv fix inside the cooldown or for a coordinated pin update.

- Inside the seven-day uv cooldown window, add the dated `[tool.uv].exclude-newer-package`
  override above (naming the advisory or reason and a removal date; no open-ended
  third-party exceptions).
- For a `pins.txt`-coupled tool or action, bump `.github/workflows/pins.txt` and its matching
  workflow, gate, and baseline pins together.
- When a `pins.txt`-coupled uv tool needs an urgent fix inside the seven-day window, apply
  both the dated `[tool.uv].exclude-newer-package` override and the coordinated pin bump.

The release wheelhouse includes core and the `api`, `postgres`, and
`pytest` extras. This export excludes the project, development groups, and
the `test` extra:

```bash
uv export --locked --quiet --format requirements.txt --no-emit-project --no-default-groups --all-extras --no-extra test
```

The `Dependency audit` job audits this export. The `Installed wheel` job uses
pip `--require-hashes` to install the wheel offline in separate core and
per-extra environments. It checks those imports on the pinned Python. Core
still includes FastAPI, Prometheus and their
dependency floors because routing and verification commands call into the API
package. The wheel job calls those entry points in the core environment.

The cut runs pip and uv with a scratch home. It passes the release runner's
Python interpreter to uv and disables interpreter downloads. The
post-release version bump refreshes `uv.lock` against the registry from that
same environment.

## Install and action inventory

The inventory for [#1144](https://github.com/learn-ukrainian/machinery/issues/1144)
covers production workflows, composite actions, release and test tooling, and
current setup instructions. Historical examples and test fixtures are outside
the inventory.

| Install path | Dependency and execution controls |
| --- | --- |
| [CI Gate](../.github/workflows/ci-gate.yml) and [pytest](../.github/workflows/tests.yml) Python jobs | Locked, wheel-only syncs into runner scratch for lint, mypy, Semgrep, dependency audit, attribution and test dependencies. CI Gate's `installed-wheel` job exports the locked `build` group from `uv.lock` and installs wheels with `pip --require-hashes --only-binary=:all: --no-deps`; `tests.yml` still builds with explicit wheel hashes. Built machinery wheels install offline with a hash of the artifact built in the job. |
| [Native CI bootstrap](../lu_machinery/ci/setup_bubblewrap.sh), also used by the product | The GitHub-hosted Ubuntu 26.04 image provides PostgreSQL 18 and the AppArmor parser. The bootstrap verifies the bubblewrap archive against [`pins.txt`](../.github/workflows/pins.txt) on every run, including cache hits. On a cache miss, it fetches the pinned archive from the Ubuntu snapshot or its security archive. It installs the executable at `/usr/local/bin/bwrap` with a CI-specific AppArmor profile. |
| CI Gate product consumer | The pinned product checkout supplies `uv.lock`. A wheel-only sync installs the locked build tools first. The second sync builds the Git-pinned `ipa-uk` and the checkout's `learn-ukrainian-v4-runtime` using those tools in the product scratch venv. The candidate machinery wheel installs offline in a separate venv. |
| [Release cut](../lu_machinery/release_cut.py) and [contract canary](../lu_machinery/review/contract_canary.py) | Locked `build`-group export from `uv.lock` (`pip install --require-hashes --only-binary=:all: --no-deps`) builds the release artifacts, and the locked runtime wheel export covers the wheelhouse. The cut installs the candidate offline in a scratch venv. The canary installs the candidate's locked runtime export (`uv export --no-emit-project`, `pip --require-hashes --only-binary=:all:`) into its own venv and loads `lu_machinery` from a sealed read-only checkout of the candidate head; it reads neither the built nor the published wheel. |
| ACPX release prefix and CI pytest provisioning | `npm ci --ignore-scripts` reads the packaged `package-lock.json` in a separate prefix. Sealing verifies cached archives against the lock. The documented offline restore uses the retained cache and the same lock. |
| [Dispatched site dependencies](../lu_machinery/dispatcher/site_deps.py) | `npm ci` reads the target checkout's site lock into a staging directory with a fresh home. The lock determines reuse of the resulting tree. |
| [Clean-machine drill](../drill/clean-machine/README.md), [filesystem parity probe](../lu_machinery/ci/linux_fs_parity.sh), [attribution](runbooks/agent-attribution.md) and [venv repair](../lu_machinery/hygiene/check_venv_integrity.py) | The drill checks the published wheel against `SHA256SUMS` and installs from the hashed consumer lock. The parity probe verifies its uv archive and installs from a hashed lock export in a container. Attribution and venv repair use hashed pip requirements. |
| [CI scanner and uv downloads](../.github/workflows/pins.txt) | CI checks scanner and uv archive SHA-256 values before use, including scanner cache hits. The fleet security jobs run scanners with a cleared environment and a temporary home. |
| [Claude adapter](../lu_machinery/agent_runtime/adapters/claude.py) | The provider CLI (`claude`) is provisioned natively before dispatch, with no automatic install or package-runner fallback. Ordinary dispatch refuses missing or incompatible binaries with a typed error; isolated review selects its trusted binary separately. |

Every external `uses` reference in the workflows and composite actions pins
a full commit SHA. The five workflows start with
`permissions: {}`. CodeQL's SARIF upload has the sole write grant
(`security-events: write` on its analysis job). The install jobs use
read-scoped tokens and disable persisted checkout credentials.

`uv lock --check` and `uv sync --locked` reject stale locks. The current
`uv.lock` records a seven-day cutoff, with the first-party release wheel
exception described above. `npm ci` rejects manifest and lock mismatches.
Dependabot applies the seven-day cooldown to grouped npm and Actions version
updates. Under the pinned npm 10 release, runtime installs use the committed
lock, and the cooldown applies at update time through Dependabot.

Documented native-toolchain exception on
[#1144](https://github.com/learn-ukrainian/machinery/issues/1144) (row 13):
hosted runner OS packages and managed runtime distribution (upstream Python
and Node toolchain distribution paths) are inherited trust roots, kept with
official provenance, exact steady versions, explicit compatibility lanes and
reviewed updates. Separate open implementation rows on
[#1144](https://github.com/learn-ukrainian/machinery/issues/1144) track
tightening steady-job runtime version selectors alongside
explicit compatibility lanes. The filesystem parity probe uses a digest-pinned
container image.

## Cut a release

Run one command on the host, outside a dispatched worker. It needs `gh` and
Git push credentials for both repositories, and the provider credentials and
user bus that the review-contract canary uses. `$MACHINERY` is the primary
machinery checkout and `$PRIMARY` is the primary product checkout (do not set
`LEARN_UKRAINIAN_PRIMARY_REPO_ROOT` to `$PRIMARY`: on a host with a
`machinery.host.v1` binding, `LU_PRIMARY_REPO_ROOT` and its legacy alias must
match `repos.machinery` or host-context validation refuses with
`legacy_conflict`):

```bash
LU_PRIMARY_REPO_ROOT="$MACHINERY" LU_PRODUCT_ROOT="$PRIMARY" \
  "$PRIMARY/.venv/bin/python" -I -m lu_machinery.release_cut cut \
  --x-agent claude/claude-opus-5-5
```

The first live cut or dry run after moving the release build tools into the
locked `build` dependency group (removing the `build-requirements.txt` heredoc
from `.github/workflows/ci-gate.yml`) needs the updated release tool. Earlier
installed releases (through `v0.1.67`) still parse that heredoc from
`ci-gate.yml` and fail at the build step with `CutError`. Until a release
containing the updated `release_cut` is installed on the host, run live cuts
and dry runs from the release-candidate checkout of machinery `main` as
`$MACHINERY` with the uv version from `.github/workflows/pins.txt` on `PATH`:

```bash
PYTHONPATH="$MACHINERY" LU_PRIMARY_REPO_ROOT="$MACHINERY" LU_PRODUCT_ROOT="$PRIMARY" \
  "$PRIMARY/.venv/bin/python" -P -m lu_machinery.release_cut cut \
  --x-agent claude/claude-opus-5-5

PYTHONPATH="$MACHINERY" LU_PRIMARY_REPO_ROOT="$MACHINERY" LU_PRODUCT_ROOT="$PRIMARY" \
  "$PRIMARY/.venv/bin/python" -P -m lu_machinery.release_cut cut --dry-run \
  --x-agent claude/claude-opus-5-5
```

Run the transition cut (and any dry runs before it is adopted on the host) this
way before returning to the installed `-I` command. The source invocation also
covers installed releases that predate `lu_machinery.release_cut`. When running
the matching `contract_canary` directly during the transition, use the same
`PYTHONPATH` and `-P` so it loads the candidate's `uv.lock` export logic.

Use the same source invocation for the first cut after the canary accounts
move to runtime config. It lets preflight check the candidate's configured
account before the build. The canary and preflight read the accounts when
they start, so make account changes between cuts.

Use the source invocation also for the first cut after `v0.1.145`. The release tools
through `v0.1.145` have no release switch check, so they would publish the wheel
without it. Keep the scheduled release service stopped until a release that contains
`lu_machinery.release_switch_check` is installed on the host that cuts releases.

Exit 0 means released, or skipped as unchanged. Exit 1 means refused or failed:
the command stops at that step and sends a Fleet alert to `claude-cto` that
names the step. The alert is published from `$PRIMARY`, so it reaches the
primary checkout's Fleet plane. By default, the command creates a managed work
directory under `task-scratch/` in the configured machinery state root. On
success, it removes that directory after copying `cut.log` to
`${XDG_STATE_HOME:-~/.local/state}/lu-release-cut/<version-or-head>-<UTC>.log`.
This includes successful dry runs and post-release runs. With `--work`, success
keeps the caller's outputs after removing named rebuildable scratch. On failure
or test-slot deferral, the cut keeps only the log, markers, product test reports
and receipts in `lu-release-cut/evidence/<invocation>/` under the machinery state
root, or in `<work>/evidence/` with `--work`. It preserves a caller's existing
`home` directory. A capacity refusal exits 4 before the build and removes work.
The [advance runbook](runbooks/release-advance.md) covers capacity checks and
recovery of old preserved cuts. If archiving or removal fails, the command
reports the work path and returns 1. The command adds
022 to the caller's umask for the whole run, so nothing it creates is group- or
other-writable and Node admission accepts the prefix it provisions. `cut` and
`post-release` require `--x-agent <agent>/<task-or-seat>`. The value is the
`X-Agent` trailer on the adopt commit and the post-release commit. The review
recorder must resolve its author family to verify reviewer independence. The
CLI checks the trailer against each destination repository during argument
parsing.

```bash
"$PRIMARY/.venv/bin/python" -I -m lu_machinery.release_cut pre-cut --if-runtime-changes
"$PRIMARY/.venv/bin/python" -I -m lu_machinery.release_cut cut --scheduled --x-agent claude/claude-opus-5-5
"$PRIMARY/.venv/bin/python" -I -m lu_machinery.release_cut cut --dry-run --x-agent claude/claude-opus-5-5
"$PRIMARY/.venv/bin/python" -I -m lu_machinery.release_cut post-release --x-agent claude/claude-opus-5-5 \
  [--product-commit <40-hex> --adopt-pr <number>]
"$PRIMARY/.venv/bin/python" -I -m lu_machinery.release_cut dispatch-review --repo infra-private --pr 42
```

`pre-cut` runs on green `main` HEAD before a cut begins (holding its own
`release-pre-cut.lock` and yielding immediately when `release-cut.lock` is
held). It builds the deterministic candidate wheel, dispatches or verifies
`.github/workflows/release-proof.yml` and runs the 3-route review-contract
canary in parallel, writing a private local hint under
`batch_state/release-pre-cut/<head>.json`. When `cut` runs, it never trusts the
local hint as proof: it verifies the GitHub proof receipt live against GitHub
API metadata and host-computed `(commit_sha, baseline_tag, product_commit,
wheel_sha256, selected_files)` with attempt-1 and freshness bounds (aligning to
the proven first-parent `product_commit` only when `pyproject.toml` and
`uv.lock` are unchanged), and re-verifies pre-cut canary receipts through the
installed candidate wheel's `contract_canary check`. Pass `--no-reuse-pre-cut`
to run both fresh; without pre-cut receipts, `cut` starts the contract canary
immediately alongside the GitHub proof and local checks. Downloaded wheels and
npm archives are cached under `batch_state/release-cache/` (download-only,
never environments: every venv installs offline with `--require-hashes` and
every Node prefix is sealed and SHA-512 verified against `package-lock.json`);
Node refusals, Node isolation, module import, agent deploy, and release-switch
checks run side by side; and adoption snapshots plus GitHub's parallel
`consumer-acceptance` job (40,527 test collection, pinned key tests, Verify
Agent Deployment) are reused only when every binding (`commit_sha`,
`wheel_sha256`, `product_commit`, `snapshot_sha256`) matches byte-for-byte.

`cut --scheduled` enforces the 04:00 / 17:00 UTC batched window (or the
windows named by `--windows-utc HH:MM[,HH:MM]`; `release_cut advance` passes
the window it admitted) and the runtime-affecting change gate before cloning
or tagging (use plain `cut`
without `--scheduled` only for CTO-authorized manual blocker cuts).
`cut --dry-run` runs the same pre-tag steps as a live cut up to publication,
omitting the tag, the publish, the two PRs and the live canary (it prints the
canary's plan and verifies/reports the configured release PR milestones). It is
an opt-in diagnostic for the build and acceptance steps, never a readiness check
and never a step before every cut: every candidate check runs before the tag in
one live cut, while `--dry-run` can still proceed to build after preflight would
have refused the live cut on the release state (though never past the canary
allowance check). See
[Batched release windows (04:00 and 17:00 UTC)](#batched-release-windows-0400-and-1700-utc). Each repository's optional `release_milestone` key in
`lu_machinery/config/fleet_repos.yaml` sets the milestone attached to its
release PRs (the adopt PR in the product repository and the post-release PR in
machinery). An invalid, closed, or ambiguous milestone is refused before
publication; omitting the key leaves the PR without a milestone. The command
does these steps in order:

1. **Preflight**, on a fresh clone of machinery `main`, whose HEAD is `$SHA`
   and whose last tag is `v<previous>`. It skips (exit 0, `unchanged`) when
   `$SHA` is that tag's commit, or when only post-release PRs merged since the
   last full release `v<full>` (see Changelog). It refuses when it cannot read
   the release state of a tag it must check. Otherwise preflight checks these
   conditions.

   - `pyproject.toml`, `package.json` and both versions in
     `package-lock.json` hold `$V`, the next patch version after `<previous>`.
   - The tag `v$V` is absent.
   - `CHANGELOG.md` at `$SHA` has one `## [Unreleased]` heading (any stray
     lines under `Unreleased` are folded into the new release notes, dropping
     duplicates of generated titles, and cleared by the post-release PR).
   - The newest `CI Gate` push run on `$SHA`
     (`gh run list --commit "$SHA" --workflow "CI Gate"`) has completed with
     `success`.
   - That run attempt's CI evidence receipt (the artifact
     `ci-gate-evidence-<attempt>`) is present and valid.
   - The uv on `PATH` satisfies `[tool.uv] required-version` in the machinery
     candidate and in the product `main` checkout used for adoption and test
     collection. The product checkout must include `uv.lock`. These checks
     also apply to dry runs that proceed to a build.
   - No usage window that the review-contract canary (step 7) needs reads a
     fresh 0% left. Preflight reads `$SHA`'s model map and merges its
     packaged `contract_canary_accounts.yaml` with the operator override.
     It prints the selected account labels. The check reads the routing
     budget the reviewer resolver reads. Each route's windows come from
     a fresh probe only, whatever pace status the route shows:
     - the Claude route's account row (weekly and five-hour);
     - the Codex account's windows;
     - the Gemini windows for AGY;
     - for a Grok model on Cursor, the `total` and `auto` (Cursor Models)
       provider windows. The Other Models pool and the Grok Bot meter do not
       refuse.

     Each window is judged with its own reset, so a window whose reset has
     passed counts as unknown. The check refuses a cut and a dry run alike, before CI-receipt
     reads, uv checks and any build, naming the route, model, window and
     reset time. Some readings refuse nothing, and the canary itself still
     decides:
     - a Monitor that does not answer;
     - an unreadable plan;
     - a stale or unknown reading;
     - an AGY route on a Claude model.
2. **Release notes**, generated as described under Changelog.
3. **Build** once from `git archive "$SHA"`, outside any checkout: export the
   locked `build` dependency group from `pyproject.toml`/`uv.lock` at `$SHA`
   (`uv export --locked --quiet --format requirements.txt --no-emit-project --only-group build --no-python-downloads`),
   install those wheels into a scratch `build-venv` with
   `pip install --require-hashes --only-binary=:all: --no-deps`, then run
   `python -I -m build --sdist --wheel --no-isolation` with `SOURCE_DATE_EPOCH`
   set to `$SHA`'s commit timestamp, `PYTHONHASHSEED=0`, `LC_ALL=C.UTF-8`, and
   `umask 022` so the built wheel is bit-for-bit reproducible across the release
   host and GitHub Actions runners. It writes `SHA256SUMS` for the wheel and sdist.
4. **Wheelhouse and consumer lock.** The wheelhouse is the wheel plus
   `pip download --require-hashes --only-binary=:all: --no-deps -r <export>`,
   where `<export>` is the runtime closure above, exported from `uv.lock` at
   `$SHA` with `uv` (`UV_VERSION`) on `PATH`. The consumer lock is the release
   line followed by that export:

   ```text
   lu-machinery==$V \
       --hash=sha256:<wheel sha256>
   <the uv.lock runtime export at $SHA>
   ```

5. **Clean install** into a new machinery-only environment created from the
   consumer's interpreter, outside any checkout. This proves the lock installs
   and imports without consumer packages. `$P` is that environment's
   interpreter:

   ```bash
   "$P" -m pip install --force-reinstall --no-index --find-links "$WHEELHOUSE" --require-hashes -r "$CANDIDATE_LOCK"
   "$P" -m pip check
   env -u PYTHONPATH "$P" -I -c 'import importlib.metadata as m, lu_machinery; print(m.version("lu-machinery")); print(lu_machinery.__file__)'
   ```

   The version must be `$V`, imported from that environment. Once verified, every
   subsequent `lu_machinery.publish` call in the cut (`release-create`, adopt
   `pr-create`, `release-edit`, `pr-ready`, `pr-close`, and post-release
   `pr-create`) runs `"$P" -I -m lu_machinery.publish` from this clean wheel
   environment with full OPSEC scanning, never the consumer's installed
   interpreter. Before clean install (preflight CI-receipt reads) and in
   standalone `post-release`, `release_cut` runs the `lu_machinery.publish`
   shipped alongside the running `release_cut` module (with `-I` when installed
   in a venv, or `-P -s` and `PYTHONPATH` pinned to that package root when
   invoked from a source checkout).
6. **Product tests the release changes**, before the tag, so a failure
   publishes nothing and consumes no version. The changed files are the wheel
   files that `git diff v<full> $SHA` touches (the notes' range): a path the
   built wheel ships, or a path deleted from a package the wheel ships. The
   selection is product PR CI's rule (`lu_machinery.ci.pr_affected_tests`)
   applied to one import scan of the product `main` checkout together with
   the built wheel's Python sources, so `import lu_machinery.x` resolves to
   the wheel's `lu_machinery/x.py`; a deleted module joins the scan with its
   source at `v<full>`. It selects every product test file that imports a
   changed file itself, or names its path or dotted module in a string
   literal. Tests reached only through a `conftest.py` or a second import edge
   are not selected: the product's root conftest imports the package, so that
   tier is the whole suite, which the adopt PR's product CI runs.

   The selected files run by default (`--product-tests auto`) in parallel shards
   on GitHub's free standard `ubuntu-26.04` runners via
   `.github/workflows/release-proof.yml` (`lu_machinery/release_proofs.py`),
   with automatic fallback to the local sandboxed run below only when GitHub
   cannot start any test shard within 60 seconds and the cancelled run is
   confirmed to have started zero shards (`--product-tests local` forces local;
   `--product-tests github` disables fallback). Each fallback writes one plain
   sentence to `cut.log` and the release Acceptance notes and alerts `claude-cto`.
   The typed publisher accepts `release-proof.yml` only on the active machinery
   repository's `main` branch. It requires the machinery and product commits,
   baseline tag, wheel digest, shard count and proof nonce as six strings.
   A missing repository selector or a rejected dispatch leaves no usable proof.
   The automatic mode runs the local tests and the GitHub-only mode stops.
   Nothing is tagged or published before the proof passes: the workflow runs
   only from `refs/heads/main`, checks out protected `main` without passing
   inputs into `actions/checkout`, verifies both `commit_sha` and
   `product_commit` belong to first-parent `main` history, rebuilds the wheel
   deterministically from `git archive "$COMMIT_SHA"` using `SOURCE_DATE_EPOCH`,
   fails closed unless its SHA-256 equals the local candidate wheel's SHA-256,
   shares it only inside the run via a 1-day authenticated Actions artifact
   (`permissions: {}`, job-level `contents: read` only, zero secrets, no
   default-branch cache save), verifies the wheel digest and adoption snapshot
   SHA-256 on every shard, and aggregates every shard's JUnit outcome into
   `release-proof-receipt.json`. `release_cut` verifies the receipt's run ID,
   `run_attempt == 1` (reruns never clear a failure), workflow path,
   `workflow_dispatch` event, `run_head_sha`, commit SHA, baseline tag, product
   commit, wheel SHA-256, consistent snapshot SHA-256, random proof nonce, exact
   selected file set, and zero failures, and records the run ID and free
   runner-minutes in the Acceptance notes. Once any test shard starts, any
   outcome except attempt-1 success stops the cut without falling back.

   When falling back locally (or with `--product-tests local`), the selected
   files run as product CI runs them. The checkout is a primary
   checkout with the adoption snapshot of step 8 measured from the candidate.
   The candidate wheelhouse is installed offline into its `.venv`, with the
   `.pth` overlay of step 8's collection, so the candidate comes first and
   product-only packages after it; no interpreter variable is set, so the
   project interpreter is `.venv/bin/python` (`$C`). `LU_PRODUCT_ROOT` and
   `LEARN_UKRAINIAN_PRIMARY_REPO_ROOT` name the checkout. The run uses the
   product runtime sandbox (below), with product PR CI's flags:

   ```bash
   "$C" -m pytest -q -p no:cacheprovider -n 2 --dist=worksteal --max-worker-restart=0 \
     --timeout=120 --timeout-method=thread \
     -m '(not atlas_release and not slow and not site_toolchain) and not repo_wide' \
     --strict-markers --junitxml="$WORK/product-affected.xml" <selected files>
   ```

   The run first takes two host test slots outside the sandbox
   (`python -m lu_machinery.common.test_slots run --slots 2 -- <bwrap ...>`,
   with the running machinery interpreter), so it queues with every other
   test run on the host, and the sandbox process holds the slots until it
   ends. The holder marker (`LU_TEST_SLOTS_HOLDER`, `LU_TEST_SLOTS_SESSION`)
   is unset at the boundary, because the pool is read-only inside and a test
   run there could not join the hold. A refusal (exit 75) stops the cut. Afterwards `git reset --hard` and `git clean -ffdx`
   return the checkout to the cloned commit, so adoption starts from product
   `main` as cloned. The run has 1800 seconds, any wait for slots included;
   running out of time stops the cut. A failed or
   erroring node stops the cut, and the failure names the node ids (the first
   50; the JUnit report in `$WORK` holds the rest). A non-zero exit, a
   missing report or a report with no case also stops it, pytest's exit 5
   included: crashed xdist workers end in "no tests ran". The Acceptance notes record the
   selection and the passed case count. Each of the product failures that
   0.1.87's adoption first surfaced imported a changed module directly, and
   so is in this selection.

   The **product runtime sandbox** runs this step and step 8's product key
   tests and Verify Agent Deployment under bubblewrap. It keeps bubblewrap's
   own root, binds each top-level host entry into it read-only, mounts a
   private `/dev` and private 0700 memory at `/dev/shm` and `/tmp` (`TMPDIR`),
   binds `$WORK` writable last, gives the caller's `/run/user/<uid>` private
   memory, runs in its own network namespace, and masks the host binding
   directory (`/etc/machinery`). Product commands so start unbound as in
   product CI, and reach neither the host's loopback services (the Monitor)
   nor its user sockets (agents, session bus). The
   root and `/tmp` belong to the caller, as a CI runner's temp belongs to its
   user. Binding the host `/` instead shows it as the overflow user inside the
   user namespace, and the product's pytest scratch then trusts no `TMPDIR`
   and falls back to `/dev/shm`, a path the Monitor's path redaction does not
   cover. Its scratch environment (`scratch_env`) strips the agents' shim
   directories (`agent_runtime/shims`, `dispatcher/npm_shims`) from `PATH`,
   while publishing commands (tags, releases, pull requests and comments) keep
   the caller's `PATH` and publication guards intact.
7. **Acceptance before the tag.** The review-contract canary starts once step 6
   passes and runs alongside these checks; the cut joins it and reads its
   result before step 8:
   - **Node dependencies:** the install-and-seal block below, then admission
     of the sealed prefix.
   - **Refusals:** each case runs in its own restored copy of the environment,
     with registry access disabled. A removed package, an incompatible version
     and a tampered executable must each be refused by admission, which runs
     before any provider is spawned. An unchanged copy must still be admitted.
   - **Isolation:** the command plants a marker package, which records its own
     execution, for every lock peer name and every lock package absent from the
     prefix. The markers go in the prefix's parent `node_modules` and in a
     `NODE_PATH` directory. As positive controls, each marker must run when
     required from outside the prefix. Then the command runs the lazy require
     sites from the prefix: `debug` with colours enabled (which reads
     `supports-color`), `@modelcontextprotocol/sdk/validation/cfworker` in both
     CommonJS and ESM, and `b4a`, `bare-events`, `bare-stream` and `express`.
     It also runs the prefix's ACPX shim with `--version` under
     `PATH=/usr/bin:/bin`. Each must succeed and execute zero markers. A direct
     `node` run that loads `b4a` with `NODE_OPTIONS=--conditions=react-native`
     must execute the `react-native-b4a` marker. The markers are then removed,
     and the prefix must still validate.
   - **Packaged resources:** the `Installed wheel` job's import-every-module
     script at `$SHA` runs against the installed wheel. Then the agent deployer
     applies to a scratch consumer, and `--check` must verify it. Import alone
     is not acceptance.
   - **Release switch:** `python -I -m lu_machinery.release_switch_check` runs on the
     installed wheel. It admits a machinery, a product and a KubeDojo worker, then
     moves the release pointer and changes the host binding as an install does, in
     both orders. Between and after the two updates each worker must keep its shell,
     file tools and Git commits, with hooks that run on its admitted release. This
     includes workers of releases through `v0.1.145`, which recorded no admission.
     A projection changed after admission must be refused. A failure stops the cut
     before the tag. It needs Git and no network, so a rehearsal on another host
     can run the same command. Workers without a recorded admission survive an
     install, which changes only the runtime and the canary tools. Change another
     host setting only when no such worker is running.
   - **Review-contract canary** once on `$SHA`, regardless of which paths
     changed. This replaces the per-PR canary gate; independent PR review and
     CI remain required. It is the candidate's own orchestration (the
     candidate source on `PYTHONPATH`):
     `"$HOST_PYTHON" -m lu_machinery.review.contract_canary run --repo machinery --head "$SHA"`.
     Every required route must pass, and the final receipt check, which uses
     the sealed candidate's gate and catalog, must succeed. The packaged
     configuration uses Codex `b-sub` and Claude `b`. An account without
     allowance fails its route and blocks the release. The preflight refuses
     first when the routing budget already reads a route's allowance as a
     fresh 0% (step 1). The Codex unit unsets `CODEX_HOME` and the Codex and
     OpenAI key variables to protect the selected login. The installed gate
     originally matched the keeper's runtime when canaries gated PR admission.
     At cut time, the candidate gate validates the models and catalog that this
     release installs together. A failing route or an incomplete run
     stops the cut before the tag. PR merge does not require these receipts.
   - **Shared test pool (#2862, #2947).** Already-running 0.1.136 callers
     can still claim all eight slots during the hold. Run the stock canary
     unchanged. On the candidate checkout expect the legacy burst reservation
     and no growth debit, including on read-only admission and settlement.
     On an activated host, changed accounting code retires the current approval,
     so repeat the installed transition even if the cut is abandoned.
     Stop if an extra claim can spend an earlier debit. Never activate from
     a cut, a staged install, a canary nonce or an empty queue. Each host
     needs its own [paused transition and installed verification](runbooks/test-slots.md#installed-transition)
     after installation. Keep the release open until both hosts have evidence.
   - **Release hold (#2132).** A busy fleet must not fail the canary. When
     the canary starts, it writes one release hold (`release-hold.state` in
     the task store, under the dispatch admission lock). The hold carries a
     per-run nonce, the head and an expiry `DISPATCH_RELEASE_HOLD_S` seconds
     ahead (default 900, at most 3600; set it in the dispatch admission
     environment file, so the cut and the canary resolve the same value). While the hold is active, dispatch admission refuses
     every new launch that does not name the hold's nonce with exit 3 and
     `release_hold_active`. Running workers are not touched, so they free
     memory reserves for the canary. `--force-admission` still overrides the
     hold, attributed like any other override. The canary's route units
     carry the nonce, so the hold never refuses them. They still pass the
     ordinary admission checks.

     A route is retried, with backoff from 5 s up to 60 s, only when the
     dispatcher exits 3 with its admission refusal line and no task record
     holds the route's task id. That combination is a refusal before
     launch. Any other outcome is handled as before; this includes a
     missing completion record, which may mean a run started. No retry
     starts at or after the hold's expiry. A route still refused then fails
     with `admission_wait_timed_out`, not `route completion unknown`. Each
     route's refusal reasons reach the cut log, including for a route that
     later passes. The cut gives the canary 2400 s plus
     `DISPATCH_RELEASE_HOLD_S` before it stops it. The canary removes its
     own hold when it returns. Every dispatcher honours the hold until
     its recorded `expires_at`, at most 3600 s after `created_at`. The
     record decides, not each dispatcher's own setting. The hold ends
     earlier, at the next start, when the process that wrote it is proven
     dead: the record names that process with its start time and process
     namespace, and the process is gone or its number now belongs to
     another one. When that cannot be known, the hold lasts until its
     expiry: a record from an older release without `owner_identity`, a
     dispatcher in another process namespace, or unreadable process data.
     An unreadable hold file has no expiry to trust: it refuses launches
     (`release_hold_unreadable`) only until it is `DISPATCH_RELEASE_HOLD_S` old. A second canary cannot
     replace another run's hold while that run's process is alive and the
     hold has not expired; it stops with `release_hold_active`. It replaces
     the hold of an owner proven dead at once. If only the process number is
     missing, without that proof, it can replace the hold once it is
     `DISPATCH_RELEASE_HOLD_S` old by the new canary's setting. The hold
     only works when the host's installed dispatcher includes this admission check: fleet launches go through
     the installed release, not the candidate.

   Every outcome of this step except a pass stops the cut before the tag, so
   nothing is published and no version is consumed: a failing check, a
   failing canary route or receipt check, a canary that did not run (an
   exception before it returned) and the canary's own refusals, such as too
   little free disk space for its sealed checkout. The adopt commit (step 10)
   is made only after this step and step 8 pass, so its `X-Verified` line names
   the canary and consumer acceptance.
8. **Consumer acceptance before the tag.** The cut prepares the equivalent local
   adoption tree in the scratch product checkout — measuring any configured
   adoption snapshot from the candidate wheel and updating `pyproject.toml` to
   the target release pin — and then runs test collection, the product key tests
   and Verify Agent Deployment in the product runtime sandbox (step 6). Any
   failure here stops the cut before the tag: nothing is published, no adoption
   branch is pushed and no version is consumed. On a dry run (`--dry-run`), the
   command writes `notes-dry-run.md` and exits 0 here; on a live cut, it runs
   `git reset --hard` and `git clean -ffdx` so publication and adoption start
   from the clean cloned product commit.
   - **Adoption snapshot.** To include a generated JSON snapshot in the
     adoption commit, add this table to the product's `pyproject.toml` and track
     both files in product main.

     ```toml
     [tool.lu-machinery.adoption-snapshot]
     module = "checks.route_snapshot"
     output = "checks/route_snapshot.json"
     ```

     The cut runs the module from the clean scratch product checkout with the
     verified candidate wheel first and the product's dependencies after it. The
     module prints one JSON object to stdout and leaves the checkout untouched.
     The cut writes that stdout to the tracked output before consumer acceptance
     and commits those exact verified bytes with the pin in step 10. A failure
     stops the cut before any tag or adoption commit.

     The `Installed wheel` job of CI Gate runs the same refresh, through
     `release_cut adopt-snapshot` with the wheel built from
     the tested head, before its consumer collection, key tests and affected
     consumer tests. Its overlay comes from the job's wheelhouse and consumer
     lock. So a change that adds or removes a Monitor route reaches the product
     tests with the snapshot its adoption would commit, not the one frozen at
     the product pin, and a snapshot defect the refresh cannot fix still fails.
   - **Consumer test collection** from the scratch product checkout.
     During a release cut, the command installs the candidate wheelhouse into a
     fresh disposable environment under `$WORK/tmp/collection-*` (`$C` is its
     interpreter) — never reusing `product/.venv` and never mutating
     `$WORK/accept` (`$P`), so `$WORK/accept` stays machinery-only for
     publication, promotion, post-release publishing, and failure rollback
     (standalone `release_cut consumer-collection` writes the overlay into the
     given `--python` venv; in CI the collection and the key tests are separate
     parts of the `Installed wheel` job, and each writes its own overlay). It adds one `.pth` file to
     `$C`'s site-packages that runs `site.addsitedir` on the product
     environment's site-packages, so the candidate's own packages come first
     and product-only packages come from the product environment. The command
     checks that `lu-machinery` resolves to the candidate, then runs
     `env -u PYTHONPATH LU_PRODUCT_ROOT="$WORK/product" LEARN_UKRAINIAN_PYTHON="$C" "$C" -m pytest --collect-only -q tests`.
     A non-zero exit or any collection error stops the cut before the tag.

     The same step already runs on every PR and merge group, so a change that
     breaks it fails before merge. The `Installed wheel` job of CI Gate runs
     `release_cut consumer-collection` with the wheel built from the tested
     head, against the product commit in `.github/product-consumer.pin`.
     Using the job's single checksum-verified `UV_VERSION`, it installs the
     product pin's `.python-version` CPython via `uv python install --no-bin`
     and syncs from that commit's `uv.lock` with the
     product CI exclusions (skipping `torch`, `torchvision`, `open-clip-torch`,
     `stanza`, and `lu-machinery`). The wheel-only pass installs the locked
     build tools. The second locked pass uses them to build the source
     dependencies. The job then builds v4 runtime assets and creates the
     candidate wheel venv on the same Python so the overlay matches the release
     cut's ABI and runtime. `LEARN_UKRAINIAN_PYTHON` names the candidate
     interpreter. The job then runs the pin's key consumer tests and reports
     the pin and the wheel's SHA-256. The pin never follows product `main`.
     Bump it in its own PR to a product commit whose CI Gate passed, and update
     its test list there.
9. **Tag and publish a pre-release.** The command pushes the annotated tag
   `v$V` on `$SHA`. Then it runs `lu_machinery.publish release-create --prerelease`
   with the wheel, the sdist and `SHA256SUMS` in one call. The notes are the
   changelog section, then the build commit, the CI Gate run, the Identity
   section (`SHA256SUMS` and the consumer lock) and a pending Acceptance
   section. The command downloads the published assets and compares them with
   `SHA256SUMS` and with the built files.
10. **Draft adopt PR** in the product. The cut writes the verified adoption
    snapshot from step 8 (if configured), changes the wheel pin in
    `pyproject.toml`, runs `uv lock --upgrade-package lu-machinery` to refresh
    `uv.lock`, and verifies that the lock pins the downloaded published wheel's
    SHA-256. It records coordinator decision custody (`claude-cto`) in
    `pr_ownership` at creation without dispatching a review while the PR is
    still a draft. Product CI runs on drafts. The merge-queue keeper refuses
    drafts.
11. **Promote.** `release-edit --no-prerelease --latest` writes the final
    Acceptance notes and sets the full release as Latest. The cut marks the
    adopt PR ready for review only after GitHub's `releases/latest` returns
    the new tag. The [release replay](runbooks/release-advance.md#release-replay) determines
    whether a review is required. Required reviews start only after CI Gate
    succeeds on the current head. A failed check, an unreadable check result
    or a changed head stops dispatch. A pending or missing gate defers both
    the first attempt and any retry. The review's own pending status cannot
    block its start. Enqueue still checks the full rollup. For
    product adoption PRs, `start_release_pr_review` routes to Neon
    (`gemini-4-neon-high` via `--agent agy --agy-account b`) instead of Sol
    (`codex:b`) whenever the resolver marks that seat eligible, preserving
    all cross-family, risk-floor, health, and recordability gates (falling
    back to the resolver's top eligible cross-family seat only if Neon on
    AGY account `b` is excluded). For each release PR, an explicit account
    pin carries a fixed reason identifying the review resolver as the source
    of the selection.
12. **Hand off to `release_cut advance`.** Once the release is promoted, the
    adopt PR is marked ready, and its review is waiting for CI, dispatched,
    reused or unnecessary (approved or trivial), `release_cut cut` removes
    rebuildable scratch, exits 0, and releases `release-cut.lock` immediately.
    It does not block on `complete_adoption_review()`, does not open a
    post-release PR before adoption merges, and sends no duplicate happy-path
    inbox notice to `claude-cto`. If adoption review dispatch itself fails
    after promotion, `cut` alerts `claude-cto` and exits 1 without withdrawing
    the promoted release.
13. **Advance adoption, post-release PR, and canary-first rollout.**
    `release_cut advance` ([runbook](runbooks/release-advance.md)) owns Stage
    1 -> Stage 2 -> Stage 3 progression: it dispatches any deferred review
    once CI succeeds on that head, records the settled adoption
    review, queues the adoption PR once any required approval is recorded and
    CI Gate is green, and waits for it to merge. Only after the adoption PR is
    `MERGED` does `release_cut advance` verify the merged adoption commit's
    `uv.lock` against the release digests and invoke
    `release_cut post-release --x-agent <trailer> --product-commit <sha> --adopt-pr <number> --no-alert`.
    That machinery PR (`chore(release): record $V and start <next>`) records
    the changelog section, moves the version files to the next patch version,
    updates `.github/product-consumer.pin` to the verified merged
    adoption commit whose `uv.lock` pins the release wheel (unless machinery
    `main` moved the pin since the release tag), refreshes `uv.lock`, records
    `claude-cto` decision custody in `pr_ownership`, and follows the same
    review sequence as adoption. For either PR, a finding-free reply with
    `overall.review_complete: false` publishes no verdict. On the same green
    head, `advance` orders one more review automatically. A second incomplete
    attempt stops advancement and sends one notice identifying the PR and head.
    The brief gives the exact head and CI result and includes the published
    wheel URL and SHA-256 for adoption, and the merged adoption PR and
    commit when the product pin changes. Once both PRs are
    `MERGED` and product `main`'s `uv.lock` pins the verified wheel:
    - When `rollout.enabled` is configured in `release_advance.json`,
      `release_cut advance` installs and verifies live health + exact runtime
      version on the **canary** target first, then promotes to and verifies
      the **primary (main)** target, automatically rolling back modified
      targets to the previous verified release on any failure (alerting
      `claude-cto` with the stopped step and rollback status), and emits
      **one** concise summary success notice on green completion.
    - When rollout targets are not configured, `release_cut advance` sends one
      `ready to install` Fleet message to `claude-cto`.
    Standalone `release_cut post-release` enforces the same merged-adoption
    and `uv.lock` proof before opening a promoted release's post-release PR
    (withdrawn pre-releases still use `clean_up`'s internal yanked path).
    Landing still requires the applicable review gate and a green CI Gate.

    For the first transition cut before this wheel is installed on the host,
    disable the older installed timer via `~/.config/machinery/release_advance.json`
    (`{"enabled": false}`) so it cannot race Stage 2 without `--product-commit`,
    cut and advance from the candidate source checkout (`PYTHONPATH="$MACHINERY" ... -P`
    with `LU_RELEASE_ADVANCE_CONFIG` pointing to an enabled config), and
    re-enable the timer config once the new wheel is installed. `release_cut advance`
    invokes `dispatch-review` and `post-release` from the same trusted package that runs `advance`.

`dispatch-review` exposes the same owner-custody and review-dispatch path for
rehearsal-pin PRs (`infra-private`), retries, and moved heads across all three
release PR kinds (`adopt`, `post-release`, `rehearsal-pin`):

```bash
"$PRIMARY/.venv/bin/python" -I -m lu_machinery.release_cut dispatch-review \
  --repo infra-private --pr 42
```

It fails closed on closed, draft, fork or unreadable PRs, budget refusals,
resolver failures, and unexpected invocation flags; never passes
`--force-admission` or modifies review tiers or landing gates; deduplicates
per immutable head (re-invoking on an unchanged head with an active or
recordable review dispatches nothing); and starts a fresh review with updated
custody when the PR head moves. Without `--x-agent`, it derives the author
model from the PR's committed branch facts. It prints one JSON receipt on
stdout. It exits 0 on success, 1 on refusal, 2 on invalid input, 3 for
`waiting_ci` and 75 for deferred admission. Exit 3 or 75 means no reviewer
started. For adoption and post-release PRs, leave the next check to
`advance`. A rehearsal pin can still start its first review alongside CI.
Use `--expected-head <sha>` to refuse a moved head.

To finish an interrupted adoption review, use the task ID and run nonce
from the original dispatch in `cut.log` or the dispatch receipt. Run the
release's version of the command, as for `post-release` below.

```bash
"$PRIMARY/.venv/bin/python" -I -m lu_machinery.release_cut dispatch-review \
  --repo public --pr "$ADOPT_PR" --resume "$TASK" "$NONCE"
```

`--resume` waits for that exact run on the current head and records its
verdict. The recorder reuses an existing comment if publication was
interrupted. A recorded non-approval prints its JSON receipt and exits 1.
A stale nonce, moved head or unavailable result also exits 1. Resume never
dispatches a replacement. Use plain `dispatch-review` for an authorized retry
or a new head.

If a step fails before the tag push, nothing is published. If a step fails
after the tag push, the command first reads what GitHub holds: the tag, the
release and the open adopt PRs. It never trusts its own record of which calls
succeeded, because a lost reply can hide an applied change. A full release, or
any state it cannot read, is never withdrawn; the alert names the remaining
steps instead. When the tag is on the remote and its release is absent or
still a pre-release, the version is consumed. In that case the command marks
the pre-release **Withdrawn** (it keeps its files), closes the open adopt PRs
and opens the post-release PR, which records `[$V] [YANKED]` and moves `main`
on so the next release can be cut as soon as it is ready. Each of these steps runs even if
an earlier one fails. The host installs only versions the product has adopted.

The annotated tag and every commit in the command's fresh clones pass the
`user.name` and `user.email` of the registered machinery checkout. The cut
does not need environment variables to supply that identity. Each commit
ends with the `--x-agent` trailer.

`post-release` opens the post-release PR for the newest tag on `main`. It
keeps a changelog section that already exists, which covers a release cut by
hand. After confirming adoption merged, resume `post-release` with a verified
interpreter for the released version outside the cut's work directory, or from
the machinery checkout at the released head. For a custom interpreter on an
unbound host, set `LU_PYTHON` to the product interpreter. On a bound host,
omit it unless it matches the bound machinery runtime interpreter.

```bash
LU_PRIMARY_REPO_ROOT="$MACHINERY" LU_PRODUCT_ROOT="$PRIMARY" \
  "$RELEASE_PYTHON" -I -m lu_machinery.release_cut post-release \
  --x-agent claude/claude-opus-5-5

PYTHONPATH="$MACHINERY" LU_PRIMARY_REPO_ROOT="$MACHINERY" LU_PRODUCT_ROOT="$PRIMARY" \
  "$PRIMARY/.venv/bin/python" -P -m lu_machinery.release_cut post-release \
  --x-agent claude/claude-opus-5-5
```

If `post-release` fails on `git push` (for example, because an earlier failed
cut already pushed `release/start-<next>` before `pr-create` failed), it fails
closed without reusing or force-updating the remote branch and preserves the PR
body as the recovery receipt `post-release-body.md` in the printed evidence
directory. Verify the pushed commit on `release/start-<next>` and confirm no
open PR exists before opening one manually.

- From an installed venv outside the cut's work directory, it
  prints the exact isolated `lu_machinery.publish pr-create` command to open
  the PR manually after verifying the already pushed commit and confirming no
  open PR exists.
- From a source checkout or a disposable cut environment, it prints the branch
  name, preserved body path, and manual arguments (`--repo`, `--title`,
  `--body-file`, `--base main`, `--head`, and `--milestone` when configured).
  Verify the pushed commit on `release/start-<next>`, confirm no open PR exists,
  and run `lu_machinery.publish pr-create` with those arguments from an isolated
  interpreter holding the verified released `lu-machinery` wheel. If needed, install the
  verified released wheelhouse offline (`pip install --no-index --require-hashes`)
  into a fresh temporary venv and run `<temp-venv>/bin/python -I -m lu_machinery.publish pr-create`
  with `LU_PRIMARY_REPO_ROOT="$MACHINERY"` and `LU_PRODUCT_ROOT="$PRIMARY"` set.

Installing the wheelhouse files on the host is a host operation, outside this
repository.

### Provenance checks before install

`release_cut advance` lands the two release PRs and reports "ready to install"
([runbook](runbooks/release-advance.md)). On every run that can act on a
release, before it dispatches a review or enqueues a PR, it proves where the
release came from:

- It fetches `main` and the exact tag into a temporary bare repository and
  peels the tag, annotated or lightweight. The commit must appear in
  `git rev-list --first-parent` of `main`. Plain ancestry is not enough: it
  would also accept a commit from a merged PR branch that was never `main`.
- The release notes must name that commit in their one `- Commit:` line, and
  their Identity section must hold the digests of the uploaded wheel and sdist.

Before the "ready to install" message, the `lu-machinery` entry in `uv.lock` on
product `main` must pin the release's version, wheel URL and wheel SHA-256.
This pin is independent of the release page: it went through the adopt PR.

A mismatch or missing evidence stops the release with one message and needs
`--resume` after the repair. A failed fetch or GitHub read changes nothing, and
the next scheduled run tries again.

These checks detect a moved or forged tag; they do not prevent one. A GitHub
ruleset that restricts who can create, move or delete `v*` tags is a
repository security setting that only the owner can change.

### Residual hand checks

Owner: `claude-cto`. These checks are not yet in the command. They stay
required until a designated approval removes them; until then, run them before
the adopt PR's review of record.

For every enabled ACP route, including the text server, complete
initialization, session creation, a known-answer prompt and a terminal
response with deterministic peers. Then run a bounded authenticated canary for
each enabled provider. The review-contract canary covers every enabled formal
review route. OpenCode keeps its short known-answer check. Authenticated provider
canaries run with the account HOME (the runtime user's real HOME). A scratch
HOME is used only for the deterministic, tamper and marker-static steps. The
deterministic Claude run is in the host namespace, not a synthetic root. Run
the Claude canary in the host PID namespace, not a synthetic-root one, while
the caller has same-account processes whose `/proc` entries it cannot read. It
must return the known answer with `ok` true and leave no new launcher copy.
Agent CLI lookup without an explicit search path (such as codex and grok) uses
only `$HOME/.local/bin` and `$HOME/.opencode/bin`, not `PATH`. Claude is
looked up on `PATH` first, then `$HOME/.local/bin/claude`; control `PATH` so
the intended Claude is the one tested. The Claude launcher refuses any
world-writable ancestor, so the canary venv and scratch `$HOME` must live
outside `/tmp`. With the isolation markers planted, run every enabled route
through a terminal response. Repeat the routes with
`NODE_OPTIONS=--conditions=react-native` and `NODE_PATH` set in the caller's
environment. ACP Node processes never receive either variable, so the markers
stay at zero.

### Node dependencies

The wheel's Node dependencies are provisioned under the runtime user and umask
022, with `$NPM_CACHE` an absolute, empty, release-owned cache for the first
install. The release prepares its version-and-lock-derived prefix, selects
Node matching that prefix's `.nvmrc`, and resolves the npm CLI inside that Node
installation. Python never executes npm. Selection takes the highest
matching-major Node among `PATH`, `/opt/homebrew/bin` and `/usr/local/bin`;
`PATH` order breaks only ties. A minimal `PATH` that omits the host's pinned
Node selects a distro Node of the same major. Put the pinned Node's directory
on `PATH`, make sure no higher matching-major Node is also there, and check
that `node --version` prints the pinned version. The command records the
`"$NODE" --version` and `"$NPM" --version` it used; if they are not the pinned
versions, discard that prefix and cache and rerun with a corrected `PATH`. The
command runs this block after the wheel install:

```bash
set -eu
umask 022
PREFIX="$(env -u PYTHONPATH "$P" -I -c 'from lu_machinery.agent_runtime.adapters.acpx import prepare_node_dependencies; print(prepare_node_dependencies() or "")')"
if [ -n "$PREFIX" ]; then
  NODE="$(env -u PYTHONPATH "$P" -I -c 'from lu_machinery.agent_runtime.adapters.acpx import node_toolchain; print(node_toolchain()[0])')"
  NPM="$(env -u PYTHONPATH "$P" -I -c 'from lu_machinery.agent_runtime.adapters.acpx import node_toolchain; print(node_toolchain()[1])')"
  PATH="$(dirname "$NODE"):$PATH" "$NODE" "$NPM" ci --ignore-scripts --no-audit --no-fund --prefix="$PREFIX" --cache="$NPM_CACHE"
  env -u PYTHONPATH "$P" -I -c 'from pathlib import Path; import sys; from lu_machinery.agent_runtime.adapters.acpx import seal_node_dependencies; print(seal_node_dependencies(cache=Path(sys.argv[1])))' "$NPM_CACHE"
fi
```

The prefix is `$VENV/share/lu-machinery/node/<version>-<lock-sha256>`.
Its version must match the wheel, and the full lock digest distinguishes
dependency sets. Sealing retains integrity-addressed archives from npm's
cache. Runtime admission verifies the copied contract, package versions,
archive integrity, installed bytes, executable targets, owners and writable
modes before any provider is spawned. The seal requires every applicable
optional package and rejects packages for another platform. On Linux, it
reads libc from the selected Node executable's diagnostic report. Unknown
platform targets refuse admission.
Every peer a present package declares, including names listed only under
`peerDependenciesMeta`, must resolve from that package's own location to
the nearest lock entry, and that entry must apply to the host. Otherwise
Node would search ancestor and global module directories that admission
does not authenticate. The one exemption is `b4a`'s `react-native-b4a`,
which Node selects only under the `react-native` export condition. It is
pinned to the exact lock entry in `acpx.py`, and any change to that entry
refuses admission until the exemption is reviewed again.
Python and Node must use the same host architecture. A missing, mismatched or unsealed
prefix refuses and names this install-and-seal step. An ACP request never
installs or repairs dependencies.

An intact existing prefix is validated and reused: preparation prints an
empty value, so the block skips npm. A failed or partial installation is
retained for diagnosis and refuses reuse. Restore it from the retained
release set before retrying; never run npm against an active prefix.

Installed releases share their Node files. After its own check, the seal replaces
each package file and archive that another release in the same `.releases` folder
holds (same package version, SHA-256, size, mode and owner) with a hard link to
it. One stderr line gives the files linked, the bytes saved and the first reason
for an own copy; a failed link never fails the install. **Never change a file of
an installed release in place, not even its mode: every release that shares it
changes too.** Reinstall instead. Removing a release leaves the others complete.
Linking and removing change a shared file's ctime, so an ACP request that is
checking that file at that moment can refuse once with `changed during admission`.

The command provisions in its clean environment, with no product checkout,
ancestor `node_modules`, global ACP packages or npm cache.

## Consumers

### State configuration for packaged services

Before you install a release that requires an explicit state binding, verify
the effective configuration of every packaged service that uses durable state.
Provide a valid machinery host context or set `LU_STATE_ROOT` in the service's
environment. If you supply both, they must resolve to the same directory.
Configure state independently of the checkout, including for the Monitor API,
context guard, and lane relaunch services.

### Product agent deployment

An enrolled consumer runs the installed deployer with an explicit checkout:

```bash
"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.agent_deploy --project-root "$LU_PRODUCT_ROOT"
"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.agent_deploy --project-root "$LU_PRODUCT_ROOT" --check
```

The interpreter variable above must name the configured absolute executable.
The descriptor is `agents_extensions/deployment.v1.json`. Its `sources` select
product resources; fleet resources come from the installed wheel. A declared
provider replacement suppresses shared product defaults only when that provider
actually supplies a source in the replacement subtree. Without a Codex memory
overlay, shared `memory/MEMORY.md` therefore remains deployed.

Parity fixtures must include the product's
`curriculum/l2-uk-en/curriculum.yaml` marker so they exercise curriculum prompt
linting. The deployer honors each existing prompt rule's filename filter;
research-only rules do not apply to ordinary content templates.

`--check` is the named replacement for both legacy `deploy_prompts.sh --dry-run`
and `check_rules_deployment.sh --tracked-mirrors-only`. It writes nothing and
verifies every enabled target, including bytes, modes, ownership and retirement.
It exits 1 for drift, 2 for invalid input, and 0 for a verified deployment.
Legacy dry-run returned 0 while merely displaying proposed changes; the tracked
check ignored untracked outputs. Those narrower semantics are not aliases.
The caller must enroll, apply, then check the complete composed tree. A fresh
checkout with no ownership manifest cannot pass check before apply. Runtime
subtrees belong in the descriptor's explicit `preserve` list, which cannot
overlap planned outputs.

#### Agent source contract

Each fleet prompt, rule, skill, contract and hook has one tracked source: its
file under `agents_extensions/shared/`. Change its content only in that file. The
wheel ships it
byte for byte, and its `release.v1.json` entry names the provider paths, if any,
that the deployer copies it to.

- A PR that adds, renames or deletes a source also updates its `include` line
  in `MANIFEST.in` and its `files` key in `lu_machinery/agent_deploy/release.v1.json`.
  `tests/packaging/test_release_resources.py::test_wheel_omission_or_product_leakage`
  fails when the tracked files under `agents_extensions/shared/`, the inventory
  keys and the wheel's entries under that directory differ. It also fails when a
  shipped file's bytes differ from its source. A stale `include` line for a
  deleted file only produces a setuptools warning, so check those lines by hand.
- The deployer reads fleet sources from the package it runs from
  (`release_inputs`), never from the consumer checkout. Three kinds of output
  are generated rather than copied:
  - the AGY core parts `.agent/rules/core-part-NN.md`, split from `rules/core.md`;
  - `.agent/rules.json`, an exclusion list fixed in
    `lu_machinery/agent_deploy/plan.py`;
  - the ownership manifest `.deploy-state/agent-deploy.v1.json`.
- Provider outputs go only into the roots of the providers the consumer
  enables: `.claude`, `.codex`, `.agent` and `.cursor`, plus the shared `.agents`
  tree when Codex, AGY or Cursor is enabled. `--check` compares the deployment on disk with the
  recomposed plan and the ownership manifest. It does not read the Git index,
  so a tracked output still passes. Consumers keep these roots ignored and out
  of Git.
- Mandatory hook commands apply only to enabled providers; see Mandatory hook
  settings below. For Claude, the `/bin/bash` bootstrap commands in
  `required_hooks` must be the set that `agy_hook_config.native_hook_command`
  produces for the Claude guard modes and the dirt audit.
  `tests/agent_deploy/test_release_deployer.py::test_release_requires_each_claude_python_guard_as_its_native_command`
  pins that set. The other `required_hooks` commands are maintained by hand.
- The deployer refuses a product source file whose path within its source group
  equals a fleet source path.
- Machinery is not a deployment consumer: it has no
  `agents_extensions/deployment.v1.json`. Its `.gitignore` still ignores these
  output roots, the ownership state and the retired `.gemini` root, so ordinary
  staging leaves an untracked runtime copy out of a commit.

Intentional exceptions: `lu_machinery.agent_deploy` never deploys these agent
files. The package reads each from its single tracked copy under
`lu_machinery/` at run time:
- the ACPX Grok profiles `lu_machinery/agent_runtime/profiles/*.md`, read by
  `agent_runtime/adapters/acpx.py`;
- the AGY hook scripts `lu_machinery/agy_hooks/*.sh` and
  `lu_machinery/agent_runtime/codex_hook_entry.sh`, run from the package through
  the hook bootstrap in `agent_runtime/agy_hook_config.py`;
- `lu_machinery/agent_runtime/claude_acp_exec.sh`, which the ACP launcher reads
  from the package and executes from a private copy it makes for each launch.

The product workflow `rules-deployment-check.yml` and its tracked-mirror test in
`tests/test_deploy_script_idempotency.py` must switch from the old option to
apply followed by `--check` on an enrolled scratch consumer. The legacy deploy
script declares `--dry-run`, but no executable product caller uses that option.
Consumer migration owns those edits.

#### Mandatory hook settings

The primary dirt audit was introduced by product issue #11253 and merged in
[product PR #11323](https://github.com/learn-ukrainian/learn-ukrainian/pull/11323),
commit `6f1b96c669d4d46847cec427af799dc9e0483461`. It brackets shell calls with
snapshots so writes hidden inside a script can be attributed. Its original
fail-open audit semantics are unchanged. The release deployer's mandatory
delegator validation was introduced by
[machinery PR #133](https://github.com/learn-ukrainian/machinery/pull/133),
commit `4dc5c36d02403d24abf363a558ebbe7442474f64`. Missing delegators still
refuse the entire deploy before any output is written.

The mandatory delegators are the exact commands under `required_hooks` in the
release inventory, `lu_machinery/agent_deploy/release.v1.json`. Copy them
unchanged into the product source `agents_extensions/shared/settings.json` (the
dirt audit goes in `hooks.PostToolUse` and `hooks.PostToolUseFailure`), retaining all existing groups.

One `PreToolUse` Bash entry, `lu-machinery-hook-v2 claude-bash-guards`, runs
`enforce-venv.sh`, every Python guard and the audit's pre-call snapshot in one
process (`lu_machinery/agent_runtime/guard_runner.py`). Its timeout covers the sum
of the guards' own deadlines. Settings that still hold the complete set of separate
entries from an earlier release need no edit: the deploy writes the one entry in
their place. It refuses an incomplete or edited set. The Python guards
and the dirt audit run as modules of the installed release through that
command's bootstrap (`"$LEARN_UKRAINIAN_PYTHON" -I -m
agents_extensions.shared.hooks.<hook>`).

AGY works the same way: `lu-machinery-hook-v2 agy-bash-guards` on `run_command`
runs the secret-print and the primary-write guard in one process, and
`agy-primary-write` covers `write_file|edit_file`. The deploy writes this pair in
place of the documented `agy-secret-print` and `agy-primary-write` entries. It
leaves an edited pair as written.

AGY's own outcome at its hook timeout is unknown, so each entry denies two seconds
before the shortest timeout it may be registered with: 20 seconds for
`agy-bash-guards`, 10 for the other two. The time counts from the start of the hook
process and includes a worker's re-entry on its admitted release.

The deploy copies no Python hook module into a consumer: a copy in the product
tree could be imported in place of the pinned release. A consumer command that
names `$CLAUDE_PROJECT_DIR/.claude/hooks/<hook>.py`, or the same path under
`.codex`, `.agent` or `.cursor`, names a file that does not exist. Claude Code
treats that failure (exit 127) as a non-blocking error, so the hook silently
stops running; use the bootstrap command instead. A deployed `hooks/`
directory holds only the release's shell hooks, which consumer settings invoke
by path; each finds the installed release (`MACHINERY_DIR`) and runs its Python
from there. After an upgrade from a release that copied the modules, the next
apply removes those copies like any other output the plan no longer holds. A
copy edited after its deploy is not removed: apply reports it as a modified
retirement candidate and exits 1.

Codex's required SessionStart, compact SessionStart, Stop and SessionEnd
commands use the configured primary with a missing-variable refusal and
`|| exit 2`. This preserves the product's approved authority contract from
[product PR #13000](https://github.com/learn-ukrainian/learn-ukrainian/pull/13000),
commit `634791134ee45cbf06335734ea61c255565c0815`, instead of requiring the
older `git rev-parse --show-toplevel` spelling. Existing product Codex hooks
already meet that requirement; no Codex settings edit is needed.

#### Accepted differences from the legacy mirrors

Product parity compares every legacy provider output and every installed-only
provider output for presence, bytes and mode. The per-file receipt for #552
also retains each reason and the complete text differences. These differences
are intentional:

- Nineteen schemas moved unchanged to `lu_machinery/schemas` with their readers
  in [#86](https://github.com/learn-ukrainian/machinery/pull/86), commit
  `8aacc521744832fda8af0fcabd4029609a985181`. Twenty-one session-stream files
  moved to `lu_machinery/session_streams` and their callers migrated in
  [#120](https://github.com/learn-ukrainian/machinery/pull/120), commit
  `00d92c96e1f5fd041543eb85ac1bba2262d3ffa8`. Their 120 obsolete provider
  mirrors are not restored. The wheel supplies the canonical resources.
- Fleet hooks, rules, contracts and skills use current release bytes, including
  installed-module references. AGY core parts derive from that release core.
  The two additional fleet rule sources are release-owned, not product overrides.
- The existing release contract normalizes regular files to 0644 and executable
  files to 0755. Parity must prove the execute bit is retained for every file;
  losing an execute bit on a directly invoked file is a regression.
- The release ownership manifest replaces the legacy shared-to-agent manifest.
  These control files are recorded separately from the provider-output census.

The release cut opens the product's adoption PR with the wheel URL in
`pyproject.toml` and its verified SHA-256 in `uv.lock`.

Kube-dojo adopts a release by replacing `requirements-machinery.lock` with
the consumer lock from the release notes. Its extensions sync downloads the
exact release wheel into a temporary wheelhouse and installs with
`uv pip install --require-hashes -r requirements-machinery.lock`.

Rolling back restores the previous pin, wheel, configuration, matching Node
prefix and generated deployments, then verifies behaviour, including the ACP
known-answer checks.

A consumer Codex session sets `LU_PRODUCT_ROOT` to the absolute product checkout.
The guards shipped in #137 already require that root; they do not infer the
product from the directory the hook file lives in. The interpreter is one rule:
`LEARN_UKRAINIAN_PYTHON` when that variable is an absolute path to an executable
file, and a refusal with no fallback when it is set to anything else; otherwise
the validated primary checkout's `.venv/bin/python`; otherwise a refusal. A
worktree-local `.venv` is not the interpreter, and nothing is discovered on
`PATH`.

A consumer that writes `sources.db` or `vesum.db` declares its own writers in
`scripts/config/sqlite_reference_allowlist.json` in the product checkout. The
file uses the format of machinery's `lu_machinery/hygiene/sqlite_reference_allowlist.json`:
a JSON list of objects, each with a checkout-relative `path` and a `kind`; rows
of kind `writer` are the declared writers. The release's corpus write guard
(`refuse_writable_corpus_database`) judges each stack frame by its real path,
with symlinks resolved. A frame inside the installed package counts only when
machinery's file lists it. Any other frame counts only when it lies inside the
product root that `LU_PRODUCT_ROOT` selects, which must be the checkout whose
code runs, and when the product's file lists it. A missing, unreadable or
malformed product file, or an unset product root, authorizes no product writer.
The guard then raises `ProductWriterDeclarationRefused`, with a path-free
`reason`. The guard reads the product file through descriptors that do not
follow symlinks (`O_PATH`). Product corpus writers are therefore supported on
Linux only, where the corpus store lives in the host checkout's local `data/`.
On a platform without `os.O_PATH` the reason is
`product_declaration_platform_unsupported`. Machinery's own writers are not
affected. The Sources store writer lock and selected-generation checks still
apply after the declaration check.

Offline reinstall uses the retained wheelhouse and npm cache. Restore the
wheel first, set `$P` to its absolute interpreter and `$NPM_CACHE` to the
retained absolute cache path, then run this offline variant:

```bash
set -eu
umask 022
PREFIX="$(env -u PYTHONPATH "$P" -I -c 'from lu_machinery.agent_runtime.adapters.acpx import prepare_node_dependencies; print(prepare_node_dependencies() or "")')"
if [ -n "$PREFIX" ]; then
  NODE="$(env -u PYTHONPATH "$P" -I -c 'from lu_machinery.agent_runtime.adapters.acpx import node_toolchain; print(node_toolchain()[0])')"
  NPM="$(env -u PYTHONPATH "$P" -I -c 'from lu_machinery.agent_runtime.adapters.acpx import node_toolchain; print(node_toolchain()[1])')"
  PATH="$(dirname "$NODE"):$PATH" "$NODE" "$NPM" ci --ignore-scripts --no-audit --no-fund --offline --prefix="$PREFIX" --cache="$NPM_CACHE"
  env -u PYTHONPATH "$P" -I -c 'from pathlib import Path; import sys; from lu_machinery.agent_runtime.adapters.acpx import seal_node_dependencies; print(seal_node_dependencies(cache=Path(sys.argv[1])))' "$NPM_CACHE"
fi
```

An intact retained prefix is validated and reused without npm or network
access. Never mix a previous wheel with the current release's prefix. Product
dependency removal is residual `R83-product`, owned by claude-cto for v0.2.0
after the release drill; this release does not remove product packages.

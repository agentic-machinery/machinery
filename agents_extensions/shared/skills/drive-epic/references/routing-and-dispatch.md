# Route, dispatch, settle (drive-epic §3, §3-routing, §3a, §4, CTO rules, §5)

Read before every implement dispatch and while a worker runs. The §4a and §5a inbox drains are
stated once in the core `SKILL.md` loop.

## §3. Route by model × harness fit

Decide the lane from `/api/rules` and `model_catalog.yaml`, **never** from the provider name.
Respect the live caps (in-flight ceilings), the language-lane restriction (Ukrainian authoring,
linguistic and content review route only to the sanctioned language lanes), folk carve-outs
(cross-family only) and the judge-seat rules. At a limit, note the substitution and reroute per
the fallback table; never block on one lane.

Every agent that commits to a branch adds its model family to the branch's author families, and
`check_branch_author_families` (`lu_machinery/dispatcher/checks.py`) and the resolver decide which
reviewers stay eligible for code and infra on a mixed branch; never pick one yourself. The Ukrainian review profile
(`agents_extensions/shared/skills/review-loop/references/ukrainian.md`) uses Sources-enabled Gemini, Sol and native Opus 5.5. Keep a single author family on a Ukrainian content branch so the required independent approvals remain available.

### Live capacity (binding every implement dispatch and review settle)

Before picking a seat, read fresh tool output from all of these:

```bash
curl -sS --max-time 3 "http://127.0.0.1:8765/api/state/routing-budget"
curl -sS --max-time 3 "http://127.0.0.1:8765/api/state/pace/v1"   # pace per account
.venv/bin/python -m lu_machinery.fleet.capacity_pick
```

Prefer cooler, higher-headroom seats; do not habit-route to a hot, `near_cap` or in-flight-saturated
lane while a cooler eligible seat exists. A `credit_balance_present` lane is usable after the
plan-backed seats, only with the models in its `credit` row, and only while no `rate_limited`
outcome in the last 60 minutes contradicts it (`credit_use_unconfirmed`). Dispatch admission is a
separate gate: it refuses other models whenever the plan window is at or below the threshold and a
fresh positive balance exists, even when the router no longer recommends the lane. A **deficit**
lane (projected to run out before reset, more than 2 points ahead of pace) is not a target while a
cool lane has reserve. If the budget API and usage are both empty or stale, probe, record
`NOTE: routing_budget_empty` in the ROUTING_CARD, and use the `/api/rules` fallback tables. Never
invent burn percentages from memory.

## §3-routing. Mandatory ROUTING_CARD_V1 + breadth (operator GO 2026-08-06)

Binding text: `agents_extensions/shared/rules/fleet-driver-routing.md` (served at `/api/rules`).

Before **every** implement `dispatch`:

1. Emit a **ROUTING_CARD_V1** (handoff, issue or `batch_state/` receipt) with `tier`
   (authority|practical|heap) · `model_x_harness` · `why_this_tier` · `advisor_packet` (required if
   tier=heap) · `owned_paths` · `acceptance_cmd` · at least two `alternatives_considered` ·
   `parallel_free_seats` · quoted `routing_budget_primary` and `capacity_pick_order` (tool
   evidence).
2. **No card, no dispatch.** Do not launch the worker and write the card later; dispatch v2 does
   not run the retired DoR preflight, so the driver checks the card before launch.
3. Default eligible code worker, advisory path, Luna and Flash admission (including the bounded
   read-only and bounded-implementation exceptions and the advisory envelope bound through
   `--advisory-task`), and Cursor and Gemini overflow: rules core P2, `fleet-driver-routing.md`
   §2 and `model-assignment.md`. Do not spend an advisory seat on lockfile, pointer or smoke jobs.
4. After three or more implement dispatches this session, use at least two agents and two tiers,
   or write `NOTE: fleet_breadth` with tool-backed blockers.
5. Before handoff, run and attach:
   ```bash
   .venv/bin/python -m lu_machinery.fleet.driver_breadth_report --initiator "$SESSION_HANDOFF_AGENT" --since-hours 24
   # optional hard check: add --enforce
   ```

Fixation on one seat while free lanes sit idle is a utilization failure (§2c).

## §3a. Pre-dispatch outcome adequacy (before substantive phase or epic kickoff)

Freeze the exact prompt before presenting or routing it. Record its SHA-256, the user-visible
outcome, the real-world or source denominator, non-goals, role map, independent held-out
evaluation, stop and residual policy, and the completion vocabulary. A non-goal that shrinks the
actual mission needs designated approval or the operator (rules core P6). Discovery, seeds, prototypes, schemas,
transport checks and self-authored canaries prove research or engine readiness, never product
completion. On handback, name the verified user-visible outcome, denominator, held-out proof and
residual gap. For normative language evidence, establish the source's pedagogical or evidential
role before consuming an occurrence.

## §4. Dispatch

Dispatch only when the task card and the dispatch preflight are both green (DoR); chat "ready" is
not DoR (`docs/best-practices/task-quality.md`, `operator-expectations.md` §3b). Every brief names
**one outcome for one PR**; apply the review-size signal in
`agents_extensions/shared/rules/workflow.md` § Merge policy.

The complete worker dispatch recipe (capacity read, then an explicit eligible provider and model
with a prompt file and `--worktree`) is in `fleet-driver-routing.md` §1b; §2 of that file holds
bounded-work admission and advisory envelopes, and `model-assignment.md` holds seat eligibility. A
write dispatch adds `--mode workspace-write`, `--task-id`, `--branch` and repeatable
`--owned-path`, and `--dry-run` prints the plan without creating a task record.

A takeover, or any worker pushing to an existing PR branch, is dispatched with
`--branch <PR head branch>`, `--base origin/main` and the PR's files as `--owned-path`. A `--base`
that settlement cannot verify (including a commit SHA) or that equals `--branch` is refused at
dispatch; read-only dispatches still accept a SHA base. If frozen inputs require a tree before
dispatch, create it with `create_worktree` from `lu_machinery.dispatcher.git` (it writes the
creator receipt; tasks launched with `--cwd` borrow it) and remove it afterwards as the helper cleanup runbook
(`docs/runbooks/worktree-cleanup.md`, "Remove helper-created trees") says: `.venv/bin/python -m lu_machinery.orchestration.worktree_claims remove PATH`, preceded for
trees that predate receipts by
`.venv/bin/python -m lu_machinery.orchestration.worktree_claims attribute-helper PATH --actor ACTOR --reason REASON`.

Dispatch v2 has no budget substitution guard: choose the lane from live capacity evidence, record
substitutions, and verify the task record's actual agent and model before attributing work. Before
launch, verify the brief's worktree path and owned paths against the dispatch target, and
reconcile queued instructions through the §4a inbox drain; unknown queue state stays unresolved,
and a packet superseded by a queued instruction is never launched.

Dispatch with a numbered brief (worktree → work → tests → ruff → conventional commit → push → PR;
the worker runs `full-send` to MERGED and never arms auto-merge) and the evidence preamble (each
claim, its deterministic tool and quoted raw evidence). Pass the research flags
(`--research-role`, `--research-task-family`, `--research-track`) and repeatable `--owned-path`
for write dispatches. Workers commit and push their own work; dispatch v2 has no auto-finalize.
A brief whose work needs fleet state names the Monitor read that answers it
([Monitor reads](../../cto/references/recipes.md#which-monitor-read-answers-which-question)), so
the worker does not measure it with hand-run `gh`.
Stagger same-lane spawns by about 10 seconds.

**Security-code briefs (#10665).** An author brief for security code (hooks, launchers,
credentials, admission, sandbox, guards) states the trust boundary, the allowed inputs, the
refusal behaviour and the attack classes in scope. The default design is fail-closed: an
allowlist of known-good forms, with everything else refused; a design that is not an
allowlist says why. The author ships the entry-point matrix, one concrete case per class and the
untested boundaries that the review brief freezes
([review-merge-cleanup](review-merge-cleanup.md) §6). Where compatibility with real Bash or a
real CLI is intended, evidence for each attack class uses the real tool as the oracle, with
its version pinned.
Reviewers keep their own independent adversarial cases; the author's matrix does not replace
review. After a rejected review round the author continues only within the
[review policy](../../review-loop/references/policy.md#4-convergence). A contested decision
or a fragile or high-risk fix escalates per the rules core P6.

Write every brief so pytest basetemp, probe copies and report copies go to the managed
scratch directory outside the worktree (`$TMPDIR`). A write-capable round ends with an empty
`git status --porcelain`; the pre-push `untracked_inputs` refusal covers untracked or ignored
Python and config overlays, and tracked dirt is `dirty_tree`.

The brief's test step names only the existing test files that cover the changed files (including
tests of code that imports a changed shared helper); a new test names the defect class it can
fail for. Never collect the whole `tests/` tree or use `-n auto` or `-n` above 2; run those
tests in the foreground. PR CI runs the affected tests and the merge-group CI Gate runs the full
suite on the real candidate (rules core r2-root); those runs are the proof, so trigger no extra
full runs. Use `.venv/bin/python -m lu_machinery.publish workflow-run --workflow ci.yml --ref <branch>`
only when the brief explicitly asks for it.

## CTO brief and dispatch rules

The owner's rules for the CTO seat's briefs and dispatches. Lanes follow them too where they apply.

### Before you dispatch

- Read the issue's latest comments for holds and decisions, not only the body. Before writing a brief
  from a tracker item, read its full history with `lu-driver-state show <id>`: amendments are notes.
- Pin main once and use it for every read below: `git fetch origin`, then
  `BASE_SHA="$(git rev-parse origin/main)"`. `--base` stays `origin/main`; a commit SHA is refused.
- Run `git log "$BASE_SHA" --oneline --grep='#<N>'` and read the issue's linked and referencing PRs. If
  fixes already landed, verify the acceptance criteria on main and close or narrow the issue instead.
  List the open PRs for the same issue, or record that a successful lookup found none, and say in the
  brief how it relates to any overlapping work.
- Read pace from routing-budget `pools` before choosing a provider. `pace_deficit_pct_per_hour` above 0
  means the pool is behind its target, and `extra_workers` is how many more workers it can take.
  `target_source` and `window_start_source` say where its target and window start come from (reset
  models in `lu_machinery/config/pool_pace.yaml`). `credit_pools` lists the prepaid credits; API credits
  there are reported only, never routed to agent dispatches.
- Before putting an author on an existing branch or PR, work out at the change's risk the full review
  plan the branch will need once that author's family has committed to it, including both seats of a
  mixed-family pair. Pick an author only when every seat of that plan is eligible. A resolver preview
  that only adds the new author's family can return a different plan, so it does not settle this.
- Before briefing a fix for a refusal or a fail-closed check, confirm that policy allows the state after
  the fix (attested model and variant, operator keep-list, honest provenance). A census or residual that
  names such a blocker stops the dispatch; record the item as blocked.
- Read the provider's full docs (`llms-full.txt` or equivalent) before the first paid call, and put its
  request and response rules in the brief.
- For a GitHub rate census, read `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.common.github_usage pools`
  (sends, cache hits and refusals per pool) and `limits` (GitHub's limit responses, oldest first), both
  `--hours` up to 6; `top` names the heaviest core callers.

### What the brief says

- The reader-facing outcome, the expected eligible PR lines and files, and a one-line size justification
  above the `workflow.md` small-batch threshold, including data files.
- The open issue card its PR closes. The publisher refuses any other PR (`PR_ISSUE_LINK_REQUIRED`),
  unless the change is Trivial tier, or Low tier with a top-level `## Card` section in the PR body whose
  visible prose states the outcome and acceptance criteria.
- A MAIN-PROBE line, the evidence for a claimed defect: the output of the authoritative check for that
  defect, run on current main or the live host. Examples are
  `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.agent_deploy --check --project-root <affected root>` (plus
  `--workspace` for the CTO workspace) for config drift, the merged-PR search for a stale card, or the
  live endpoint for a runtime claim. A symptom message or an issue's line numbers alone are not evidence.
- A stop or proof condition the worker can run. Check that a tool or CI path produces that proof for this
  change, and rewrite any condition that has none (a census nobody measured, a hosted replay of a check
  that CI loads from the base commit).
- Every binding fact and ruling. Workers may never read a mid-task message, so later rulings go in a
  successor task, unless they answer a question the worker asked.
- The follow-up cap: how many follow-up tasks the worker may start and in which owned paths (rules core
  P1).
- For a question or a blocked tool: report to claude-cto and wait for the reply as `full-send` describes.
  Never only "stop and report": a worker reads that as the end of its task.
- For a Haiku 5.5 workspace-write worker dispatched with `--advisor opus`: it has an
  Opus advisor and may consult it at most twice per task, before committing to an approach and before
  declaring done. The brief is the only limit (`model-assignment.md`, Claude headless advisor).
- Worker-local checks: Ruff and explicitly named test files for the changed module, under a 10-minute
  timeout. Never expand to all importers.
- Never "bring current main into the branch" before review. The merge queue tests the PR against main, so
  a worker refreshes only when GitHub reports a conflict or a required check fails because of a change on
  main. Each refresh restarts exact-head CI.
- Never make regenerated or deployed gitignored copies (for example from `npm run agents:deploy`) a
  deliverable. Before writing a criterion about generated files, check `.gitignore` and whether they
  belong in the PR. A worker that edits `agents_extensions` sources still redeploys in its worktree when
  the pre-push gate reports deploy drift, and never commits or deletes the deployed copies.
- Retained evidence, evaluation material and anything a later session needs goes under
  `<durable-state-root>/<topic>/` (mode 0700 when private), never a session scratchpad, and the brief
  names that path.
- For an issue with a lifecycle ledger: its canonical locator, repository, issue, identity and frozen AC
  hash. Dispatch v2 does not forward the ledger. If the worker must initialize it with its own fresh
  thread ID, supply the remaining identity fields, AC policy, author family and required checks. Ask for
  the [worktree observation](../../full-send/references/delivery.md#capture-the-worktree) receipt ID and
  head in the hand-off, and check them against the ledger before relying on post-settlement
  reconciliation.

### Owned paths

- Use exact file paths. Never claim a shared subtree for an optional edit. Check every owned path in the
  brief and the `--owned-path` flags with `git ls-files --error-unmatch <path>`, or mark it as a new file
  the worker creates.
- `git grep` the changed modules' names in `tests/`, including the root `tests/*.py` files, and own every
  matching file, so the worker can update the tests that pin the changed behaviour.
- A change that adds or renames tracked files under `registry/` or `docs/` also owns
  `docs/knowledge/catalogue.yaml` and `docs/README.md`: the docs catalogue check requires a family glob
  for every tracked file there, and the family table in `docs/README.md` regenerated when the catalogue
  changes (`"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.docs.catalogue readme`).

### The dispatch command

- Run every dispatch through the scratch table helper. It builds each `dispatch.py dispatch` argv from a
  table and logs stdout and stderr per task. Grep the log for `run_nonce=`, `SUBSTITUTE` and
  `queued behind`, and record the actual substituted identity.
- Before every dispatch read both servers' `load_1m`, `cpus` and memory (`/api/telemetry/v1/servers`) and
  live workers per server (`/api/fleet/workers/v1`). Omit `--server`: the dispatcher prefers an eligible
  peer and refuses an overloaded one (`lu_machinery/dispatcher/placement.py`). Pin a host only when the job
  needs it and name the reason in the brief; main-only today are orchestrator turns, `--branch`/`--pr`
  takeovers, private-repository work and host operations on main. Never copy `--server` from an old task's
  options. Start heavy workers (site builds, test suites) at least 90 seconds apart, and only while the
  target host's `load_1m` is below its `cpus` (unknown: wait).
- Omit `--claude-account` and `--codex-account` unless a current order names an exception; then also pass
  `--account-reason`. Unpinned, the dispatcher runs on the eligible account furthest behind pace
  (`lu_machinery/dispatcher/pool_pace.py`) and records its inputs as the task's `account_choice`. When
  pace is unknown, or the dispatch is a review, it keeps the saved default account.
- Run every Claude dispatch from the seat as
  `env -u CLAUDE_CONFIG_DIR "$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.dispatch dispatch ...`. The
  launcher exports `CLAUDE_CONFIG_DIR`, and while it is set the dispatcher refuses an explicit account
  (`claude_account_ambient_conflict`) and leaves only the default account eligible.
- A takeover that continues a PR passes `--branch <the PR's head branch>` with `--base origin/main`, never
  the PR branch as base. Without `--branch`, `lu_machinery.orchestration.pr_ownership accept` refuses it
  (`publish_branch_required`). With the PR branch as base, the ownership check can count newer main
  commits as the worker's changes and refuse the push. Read the branch and head with the
  [PR metadata recipe](../../cto/references/recipes.md#read-only-pr-metadata).
- That successor's owned paths cover the PR's full diff against `$BASE_SHA`, not only its own fixes,
  because `delivered_paths` (`lu_machinery/dispatcher/ownership.py`) counts the PR's inherited commits.
- A task that includes review rounds, the merge queue or long authoring passes sets
  `--hard-timeout 14400`: the default is 7200 seconds (`lu_machinery/dispatcher/cli.py`), and a running
  task's deadline cannot be extended. `--silence-timeout` (default 3600 seconds) applies separately.

### Record it

Record each new in-flight task with
`lu-driver-state add --lane cto --kind inflight --task-id <task-id> --statement "<work>" --owner <owner> --done-when "<condition>"`,
and its full run nonce with `lu-driver-state note <id> "<run-nonce>"`, so the next session can re-arm its
wait. Use `next_action` for work without a dispatch and `handoff_note` for session handoffs.

## §5. Settle loop (never poll by hand)

Timers, keeper nudges and reminders are wakeups, not stop conditions: continue authorized work
until its terminal goal, a real blocker, an explicit operator pause or the seat's handoff signal.
A dispatch returning is not a settle. Arm
`.venv/bin/python -m lu_machinery.dispatch wait <task-id> --run-nonce <nonce>` in the same turn (or watch
the task's `batch_state/tasks/<id>.json` `status` with the Monitor tool); ending a turn with a
live worker and no wait is a driver defect. When it returns, read the result and act. The wait
is a §2c fill window, not an idle period.

Dispatch v2 terminal statuses: **`done` = success**; `failed | timeout | rate_limited | cancelled |
crashed | no_deliverable` are not. `--dry-run` creates no task record. Emit on any status not in
`{spawning, running, ""}`. The task file is truth (`/api/delegate/active` can omit live tasks).
**Before declaring a dispatch dead:** look for its PR with `gh pr list --state all --head <branch>`
(`/api/git/pull-requests` is cached and names no branch, so a missing row proves nothing), then check the worktree for
finished-but-unpushed work. After a terminal status, read `worktree_disposition` and its reason;
resolve a `retained` or `error` tree as the [SKILL.md](../SKILL.md#delivery-and-done) checklist says.

**Wait-loop hygiene.** Before arming a wait on a tool's output, grep the tool's source or one real
output for the exact string; a loop on text the tool never prints waits forever. Never
`pkill -f` a pattern that also appears in your own command line.

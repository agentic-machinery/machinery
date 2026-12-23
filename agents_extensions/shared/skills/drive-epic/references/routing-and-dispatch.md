# Route, dispatch, settle (drive-epic §3, §3-routing, §3a, §4, CTO rules, §5)

Read before every implement dispatch and while a worker runs. The inbox drains are in the
[SKILL.md](../SKILL.md) loop.

## §3. Route by model × harness fit

Decide the lane from `/api/rules` and `model_catalog.yaml`, **never** from the provider name. Respect the
in-flight caps, the language lanes for Ukrainian work, the folk carve-outs (cross-family only) and the
judge-seat rules. At a limit, record the substitution and reroute by the fallback table.

Every agent that commits to a branch adds its family to the branch's authors
(`check_branch_author_families`, `lu_machinery/dispatcher/checks.py`). The resolver then decides which reviewers
stay eligible; never pick one yourself. Keep one author family on a Ukrainian content branch, so that its
[required approvals](../../review-loop/references/ukrainian.md#seats) stay available.

### Live capacity (binding every implement dispatch and review settle)

```bash
curl -sS --max-time 3 "http://127.0.0.1:8765/api/state/routing-budget"
curl -sS --max-time 3 "http://127.0.0.1:8765/api/state/pace/v1"   # pace per account
.venv/bin/python -m lu_machinery.fleet.capacity_pick
```

- Prefer the cooler seat with more headroom. A **deficit** lane (projected to run out before its reset, more than 2
  points ahead of pace) is not a target while a cool lane has reserve. In routing-budget `pools`,
  `pace_deficit_pct_per_hour` above 0 is behind target and `extra_workers` is how many more workers the pool can take
  (`lu_machinery/config/pool_pace.yaml`). `credit_pools` lists prepaid credits; API credits there never take agents.
- A `credit_balance_present` lane comes after the plan-backed seats, only with the models in its `credit` row,
  and only while no `rate_limited` outcome of the last 60 minutes contradicts it (`credit_use_unconfirmed`).
  Dispatch admission is a separate gate and may still refuse other models there.
- If both sources are empty or stale, probe, record `NOTE: routing_budget_empty` on the card and use the
  `/api/rules` fallback tables. Never give burn percentages from memory.

## §3-routing. Mandatory ROUTING_CARD_V1 + breadth (operator GO 2026-08-06)

Binding text: `agents_extensions/shared/rules/fleet-driver-routing.md`.

1. **No card, no dispatch.** Before every implement dispatch, write a **ROUTING_CARD_V1** in the handoff, issue
   or a `batch_state/` receipt: `tier` (authority|practical|heap), `model_x_harness`, `why_this_tier`,
   `advisor_packet` (if heap), `owned_paths`, `acceptance_cmd`, at least two `alternatives_considered`,
   `parallel_free_seats`, and `routing_budget_primary` and `capacity_pick_order` quoted from tools. Dispatch does
   not check the card; you do.
2. Worker, advisory, Luna and Flash admission and the Cursor and Gemini overflow follow rules core P2,
   `fleet-driver-routing.md` §2 and `model-assignment.md`.
3. After three implement dispatches in a session, use at least two agents and two tiers, or write
   `NOTE: fleet_breadth` with tool-backed blockers.
4. Before handoff, run and attach (`--enforce` makes it a hard check):

   ```bash
   .venv/bin/python -m lu_machinery.fleet.driver_breadth_report --initiator "$SESSION_HANDOFF_AGENT" --since-hours 24
   ```

## §3a. Pre-dispatch outcome adequacy (before substantive phase or epic kickoff)

Freeze the exact prompt before you present or route it, with what the rules core (`r2-prompts`) lists: SHA-256,
outcome, denominator, non-goals, roles, held-out evaluation, stop and residual policy, completion terms. A
non-goal that shrinks the mission needs designated approval (P6). Discovery, seeds, prototypes, schemas,
transport checks and self-authored canaries prove readiness, never product completion. For normative language
evidence, establish the source's role before you use an occurrence.

## §4. Dispatch

Dispatch only when the task card and the preflight are both green (`docs/best-practices/task-quality.md`,
`operator-expectations.md` §3b); chat "ready" is not DoR. One outcome lands as one small self-contained PR
or a sequence of them (`workflow.md` § Merge policy, Small PRs).

- **Command.** The recipe is `fleet-driver-routing.md` §1b. A write dispatch adds `--mode workspace-write`,
  `--task-id`, `--branch`, repeatable `--owned-path` and the research flags (`--research-role`,
  `--research-task-family`, `--research-track`). `--dry-run` prints the plan and creates no record.
- **A full host** queues the start instead of dropping it: dispatch exits 0 and prints the task id and the run nonce,
  and on stderr the queue position. `wait` on that task and do not submit the brief again
  (`docs/runbooks/placement.md` § Starts that wait for capacity).
- **An existing PR branch**, a takeover included, takes `--branch <PR head branch>` (read branch and head with
  the [PR metadata recipe](../../cto/references/recipes.md#read-only-pr-metadata)) and `--base origin/main`. Without `--branch`,
  `pr_ownership accept` refuses (`publish_branch_required`). Its owned paths cover the PR's full diff against the pinned
  main, because `delivered_paths` (`lu_machinery/dispatcher/ownership.py`) counts inherited commits. Dispatch refuses a
  write `--base` that settlement cannot verify, a commit SHA included, or that equals `--branch`; read-only dispatches
  accept a SHA.
- **Frozen inputs that need a tree first:** create it with `create_worktree` from `lu_machinery.dispatcher.git`,
  launch with `--cwd`, and remove it as `docs/runbooks/worktree-cleanup.md` ("Remove helper-created trees") says.
- **Before launch**, check the brief's worktree and owned paths against the target. Never launch a packet that a
  queued instruction superseded; an unknown queue state stays unresolved.
- **After launch**, check the record's actual agent and model before you attribute work; dispatch v2 has no budget
  substitution guard and no auto-finalize. Stagger spawns on one lane by about 10 seconds.
- **The brief** numbers the steps (worktree, work, tests, Ruff, conventional commit, push, PR, `full-send` to
  MERGED, never arming auto-merge) and asks for each claim with its tool and quoted raw evidence. Work that needs
  fleet state names the
  [Monitor read](../../cto/references/recipes.md#which-monitor-read-answers-which-question) that answers it.

**Security-code briefs (#10665).** For hooks, launchers, credentials, admission, sandbox and guards, the brief
states the trust boundary, the allowed inputs, the refusal behaviour and the attack classes in scope. The default
design is fail-closed: an allowlist of known-good forms, everything else refused; any other design says why. The
author ships the entry-point matrix, one concrete case per class and the untested boundaries, which the review
brief freezes ([template](review-merge-cleanup.md#review-brief-template-10665)). Where the code must match real
Bash or a real CLI, the evidence for each class uses that tool, version pinned, as the oracle. Reviewers keep
their own adversarial cases. After a rejected review round the author continues only within the
[review policy](../../review-loop/references/policy.md#4-convergence); a contested decision or a fragile or
high-risk fix escalates (rules core P6).

Write every brief so pytest basetemp, probe copies and report copies go to the managed scratch directory
(`$TMPDIR`), outside the worktree. A write round ends with an empty `git status --porcelain`; pre-push refuses
untracked or ignored Python and config files (`untracked_inputs`) and tracked dirt (`dirty_tree`).

The test step names only the existing test files that cover the changed files, tests of code that imports a changed
shared helper included. A new test names the defect class it can fail for. Together they
take under 10 minutes. Never collect the whole `tests/` tree or all importers, never use `-n auto` or more than `-n 2`,
and run in the foreground. PR and merge-group CI are the proof; start an extra
`publish workflow-run` only when the brief asks for it.

## CTO brief and dispatch rules

The owner's rules for the CTO seat. Lanes follow them where they apply.

### Before you dispatch

- Read the issue's latest comments for holds and decisions, and a tracker item's full history
  (`lu-driver-state show <id>`): amendments are notes.
- Pin main once for every read: `git fetch origin`, then `BASE_SHA="$(git rev-parse origin/main)"`. `--base` stays
  `origin/main`.
- Run `git log "$BASE_SHA" --oneline --grep='#<N>'` and read the linked PRs. If the fix already landed, verify the
  criteria on main and close or narrow the issue. List the open PRs for the issue, or record that a successful
  lookup found none, and say how the brief relates to overlapping work.
- Before you put an author on an existing branch, work out the full review plan the branch will need at its risk
  once that family has committed, both seats of a mixed pair included. Pick the author only if every seat stays
  eligible. A resolver preview that only adds the family can return a different plan.
- Before you brief a fix for a refusal or a fail-closed check, confirm that policy allows the state after the fix
  (attested model and variant, operator keep-list, honest provenance). A census or residual that names such a blocker
  stops the dispatch: record the item as blocked.
- Read the provider's full docs (`llms-full.txt` or equivalent) before the first paid call, and put its request and
  response rules in the brief.
- For a GitHub rate census, run `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.common.github_usage` with `pools`,
  `limits` or `top` (`--help` explains them).

### What the brief says

- The reader-facing outcome, the expected changed code lines and files, and the split into small PRs when it is above the
  limits in `lu_machinery/config/review_size_budget.yaml`. A size justification is only for one self-contained change.
- The open issue card. The publisher refuses any other PR (`PR_ISSUE_LINK_REQUIRED`), unless it is Trivial tier, or
  Low tier with a top-level `## Card` section whose visible prose states the outcome and acceptance criteria.
- A MAIN-PROBE line: the output of the authoritative check for the claimed defect, on current main or the live
  host. For config drift that is `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.agent_deploy --check --project-root
  <affected root>` (plus `--workspace` for the CTO workspace), for a stale card the merged-PR search, for a runtime
  claim the live endpoint. A symptom or an issue's line numbers are not evidence.
- A stop or proof condition the worker can run. Check that some tool or CI path produces that proof for this
  change, and rewrite a condition that has none.
- Every binding fact and ruling. A worker may never read a mid-task message, so later rulings go in a successor
  task, unless they answer its question.
- The follow-up cap: how many tasks, in which owned paths (rules core P1).
- For a question or blocked tool: report to claude-cto and wait for the reply as `full-send` describes. Never only
  "stop and report": a worker reads that as the end of its task.
- For a Haiku 5.5 workspace-write worker with `--advisor opus`: it may consult the Opus advisor at most twice,
  before it commits to an approach and before it declares done. Only the brief sets this limit.
- Never "bring current main into the branch" before review: the merge queue tests against main. A worker refreshes
  only on a reported conflict, or a required check that a change on main broke. Each refresh restarts CI.
- Never make a deployed or regenerated gitignored copy a deliverable; check `.gitignore` before you write a
  criterion about generated files. A worker that edits `agents_extensions` redeploys in its worktree when pre-push
  reports deploy drift, and never commits or deletes the copies.
- Evidence a later session needs goes under `<durable-state-root>/<topic>/` (mode 0700 when private), never a
  session scratchpad, and the brief names that path.
- For an issue with a lifecycle ledger: its canonical locator, repository, issue, identity and frozen AC hash,
  because dispatch does not forward it. If the worker must initialize it with its own thread ID, add the remaining
  identity fields, AC policy, author family and required checks. Ask for the
  [worktree observation](../../full-send/references/delivery.md#capture-the-worktree) receipt ID and head, and
  check them against the ledger.

### Owned paths

- Use exact file paths, never a shared subtree for an optional edit. Check each path in the brief and the flags with
  `git ls-files --error-unmatch <path>`, or mark it as new.
- `git grep` the changed modules' names in `tests/`, root `tests/*.py` included, and own every match.
- New or renamed tracked files under `registry/` or `docs/` also own `docs/knowledge/catalogue.yaml` and
  `docs/README.md`: the catalogue check needs a family glob for each file, and the README table is regenerated with
  `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.docs.catalogue readme`.

### The dispatch command

- Dispatch through the scratch table helper, which builds each argv from a table and logs stdout and stderr per
  task. Grep the log for `run_nonce=`, `SUBSTITUTE` and `queued behind`, and record the actual identity.
- Omit `--claude-account` and `--codex-account` unless a current order names an exception; then add
  `--account-reason`. Unpinned, the dispatcher takes the eligible account furthest behind pace
  (`lu_machinery/dispatcher/pool_pace.py`, recorded as `account_choice`), or the saved default when pace is unknown
  or the dispatch is a review.
- Run every Claude dispatch from the seat as
  `env -u CLAUDE_CONFIG_DIR "$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.dispatch dispatch ...`. While the launcher's
  `CLAUDE_CONFIG_DIR` is set, an explicit account is refused (`claude_account_ambient_conflict`) and only the
  default account is eligible.
- A task with review rounds, the merge queue or long authoring sets `--hard-timeout 14400`. The default is 7200
  seconds and a running task's deadline cannot be extended. `--silence-timeout` (default 3600) is separate.

### Record it

```bash
lu-driver-state add --lane cto --kind inflight --task-id <task-id> --statement "<work>" --owner <owner> --done-when "<condition>"
lu-driver-state note <id> "<run-nonce>"
```

The full nonce lets the next session re-arm the wait. Use `next_action` for work without a dispatch and
`handoff_note` for session handoffs.

## §5. Settle loop (never poll by hand)

- **Arm the wait in the turn that dispatched**:
  `.venv/bin/python -m lu_machinery.dispatch wait <task-id> --run-nonce <nonce>`, or watch the record's `status` with
  the Monitor tool. A live worker without a wait is a driver defect. The wait is a §2c fill window.
- Only **`done`** is success; the other terminal statuses are in rules core P0. The task file is truth:
  `/api/delegate/active` can omit live tasks.
- **Before you call a dispatch dead**, look for its PR (`gh pr list --state all --head <branch>`; the cached
  `/api/git/pull-requests` names no branch), then for finished but unpushed work in its worktree.
- After a terminal status, read `worktree_disposition` and its reason, and resolve a `retained` or `error` tree as
  [SKILL.md](../SKILL.md#delivery-and-done) says.
- Timers, keeper nudges and reminders are wakeups. Continue until the terminal goal, a real blocker, an operator pause
  or your seat's handoff signal.
- Before you wait on a tool's output, find the exact string in its source or a real output; a loop on text that never
  comes waits forever. Never `pkill -f` a pattern that is also in your own command line.

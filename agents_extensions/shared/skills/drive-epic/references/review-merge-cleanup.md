# Review, merge, rollout, cleanup (drive-epic §6, §7, §7-rollout, §7a)

Read before launching a review, on red CI or a merge-queue kick, and when a rollout needs
authority. The ordered steps are the `full-send` and `full-stop` skills, `review-loop` owns review
rounds, the budget and the ledger ([policy](../../review-loop/references/policy.md)), and the
dispatcher, the merge-queue keeper and `merge_closeout` own settlement, enqueue cleanup and
post-merge cleanup. This file keeps only what a driver still needs and no other skill states.

## §6. Review of record

Every PR above the review policy's Trivial tier needs a review of record, and a Trivial PR needs none.
Landing needs a green same-head CI Gate and, above the Trivial tier, the recorded exact-head APPROVE or APPROVEs its tier requires (a recorded `CHANGES_REQUESTED` blocks until a new head is approved); a Trivial PR needs no review, but a recorded rejection on its head still blocks it. `workflow.md` § Merge policy defines every exception. The tier and the branch's author families set how many reviews of record a PR needs: the resolver
returns them for code and infra changes, and the Ukrainian profile (`review-loop/references/ukrainian.md`,
Seats) seats learner-facing Ukrainian content, which the resolver does not. Each is independent, outside the author's model family (at the review policy's
[Low tier](../../review-loop/references/policy.md#2-risk-tier-is-set-by-the-change) any qualified
non-author reviewer), toolful and **exact-head**: attested `resolved_model`, a verdict, and an
attested SHA equal to the current PR head. A moved head makes it stale. Discussion on a thread,
ACP asks and council panels are not review; never record an APPROVE over a pipeline
`CHANGES_REQUESTED`. A review `ask-<lane> --review` or `--type review` runs a toolful native CLI
with synchronous dispatch and wait; its legacy `--background` flag is rejected. About 1000 changed
lines excluding tests is a review-size signal, not a finding
(`agents_extensions/shared/rules/workflow.md` § Merge policy).

For a code or infra change, resolve the reviewer with the recipe in `review-loop` step 2, which first
initializes the target and then resolves with the exact author model, review profile and risk; for
Ukrainian content, seat it from the Ukrainian profile. Pass the same profile to the dispatch. `requires_silence_timeout` is boolean: when true, pass `--silence-timeout <seconds>` explicitly
(default 3600) and confirm `silence_timeout` in the task record. Dispatch v2 resolves the locally
available branch or the explicit `--pinned-head` SHA and does not fetch or freeze the remote
branch: verify the pushed tip before launch and before publishing the verdict. After settlement,
the recorder uses the task's `worktree_base_sha`. Publishing the verdict is `review-loop` step 7.
Formal review launches follow `review-loop` step 3: the dispatch with `--pr` and `--review-mode`, a
Low-tier pass with `--risk low` as the tier note at the top of that skill says, and bound Contract 1
plan or Contract 2 lesson attempts by the bound-attempt procedure in that step. The fence below is
only an ordinary cross-family code or infra launch-and-wait example, kept because the offline tests
execute it verbatim:

```bash
set -euo pipefail
if [[ "${LU_PYTHON:-}" != /* || ! -f "$LU_PYTHON" || ! -x "$LU_PYTHON" ]]; then
  printf '%s\n' 'Error: missing_interpreter_binding: LU_PYTHON must name an absolute executable.' >&2
  exit 1
fi
PY="$LU_PYTHON"

# If requires_silence_timeout is true, set SILENCE_TIMEOUT_SECONDS from current
# seat/runtime guidance and add --silence-timeout "$SILENCE_TIMEOUT_SECONDS".
dispatch_result="$("$PY" -m lu_machinery.dispatch dispatch \
  --agent "$REVIEW_AGENT" --model "$REVIEW_MODEL" --effort high \
  --mode read-only --worktree --task-id "$REVIEW_TASK" \
  --prompt-file "$REVIEW_BRIEF" --branch "$AUTHOR_BRANCH" \
  --pinned-head "$HEAD_SHA" --require-review-verdict \
  --review-profile "$REVIEW_PROFILE" --review-author-model "$AUTHOR_MODEL" \
  --risk "$REVIEW_RISK")"
mapfile -t dispatch_lines < <(printf '%s\n' "$dispatch_result")
REVIEW_TASK="${dispatch_lines[0]}"
REVIEW_NONCE="${dispatch_lines[1]}"
# Arm in a yielding tool session. Re-arm ONLY wait on client expiry.
while true; do
  wait_rc=0
  wait_result="$("$PY" -m lu_machinery.dispatch wait "$REVIEW_TASK" \
    --run-nonce "$REVIEW_NONCE" --timeout 1800)" || wait_rc=$?
  if (( wait_rc == 0 )); then printf '%s\n' "$wait_result"; break; fi
  if (( wait_rc == 124 )); then
    state="$("$PY" -m lu_machinery.dispatch status "$REVIEW_TASK" --run-nonce "$REVIEW_NONCE")"
    if "$PY" -c 'import json,sys; sys.exit(json.load(sys.stdin).get("status") not in ("running", "spawning", "done"))' < <(printf '%s\n' "$state"); then continue; fi
    # A terminal state raced expiry: read its same-nonce settlement/exit code.
    "$PY" -m lu_machinery.dispatch wait "$REVIEW_TASK" --run-nonce "$REVIEW_NONCE" --timeout 1
    exit $?
  fi
  printf '%s\n' "$wait_result"
  exit "$wait_rc"
done
```

**Synchronous ask expiry:** its wait omits `--run-nonce`; wait rc 124 returns the active task record
and becomes wrapper `ok=false`, empty `response`, and `ask-<lane> review dispatch did not complete: status='running'`
or `status='spawning'`.
The outer subprocess timeout instead reports `dispatch.py wait timed out at process level`
while the original review may still be live. Either signal requires the same lookup and
original-task wait recovery below; neither is a terminal task-record `timeout`.
Ask itself does not expose the dispatch nonce (or rc 124 for client expiry). Set `REVIEW_TASK` to the original ask's task ID
and `PY` as above; query the live task record via `"$PY" -m lu_machinery.dispatch status`:

```bash
set -euo pipefail
state="$("$PY" -m lu_machinery.dispatch status "$REVIEW_TASK")"
REVIEW_NONCE="$("$PY" -c 'import json,sys; s=json.load(sys.stdin); n=s.get("run_nonce"); (s.get("task_id")==sys.argv[1] and isinstance(n,str) and n.strip()) or sys.exit("invalid task identity/nonce"); print(n)' "$REVIEW_TASK" <<<"$state")"
```

Resume **only** the `while true` wait loop above, even for `done`; never rerun dispatch.
Missing/invalid lookup or nonce drift refuses continuation, not a new review.

Keep task ID and nonce. Wait rc 124 with a `running`/`spawning` stdout record means client expiry: re-arm only wait.
Status rejects nonce drift; `done` racing expiry gets one settlement read.
Only terminal task-record `timeout` is settled failure, with exit code 1. Settlement requires `done`, matching
identity, attested model/family, unchanged branch/SHA, and complete reply; failure, missing/malformed
evidence, unknown identity, or moved head is not approval.


### Review brief template (#10665)

Freeze sections 2 to 4 in round 1. Later rounds update the target and include the
prior head, fix diff, finding dispositions and the delta scope from
[policy §4](../../review-loop/references/policy.md#4-convergence).
Use [read-only wording](../../review-loop/references/brief.md#wording-that-read-only-admission-accepts).

1. **Target** includes the exact head, merge-base, branch, issue, profile, risk and round.
2. **Outcome** gives the frozen behaviour, acceptance criteria and non-goals.
3. **Input contract** names the invocation, supported inputs, actors and exact-head check evidence. For security, include the trust boundary and controls. For Ukrainian, name the learning goals, level, applicable contracts and required Sources evidence.
4. **Dispositions** use the heading `## Dispositions`. State `in_scope_blocker`, `follow_up` and `stop_and_escalate` under [policy §3](../../review-loop/references/policy.md#3-findings), with the relevant [§4](../../review-loop/references/policy.md#4-convergence) limits in the brief.
5. **Reviewer duties** point to policy §3 at the trusted merge-base or installed release. The reviewer states the verdict and supporting evidence in the reply. Use specific existing checks and exact-head CI evidence for verification.
6. **Breakers** name the applicable scope and budget limits in the brief.
7. **Reply format** uses the applicable [reply contract](../../review-loop/references/brief.md#reply-format) and names its schema. For a `ukrainian`-profile brief, note the cited-fact trigger vocabulary so reviewers keep literal source excerpts in `sources` and avoid unquoted source terms in `summary`/`finding`: source acronyms (`VESUM`, `ULIF`, `PULS`, `SUM-<N>`, `ESUM`, `GRAC`, `CEFR`, matched case-insensitively outside lowercase CLI flag arguments), named authorities (`Pravopys`, `Zabolotnyi`, `Bolshakova`, `Prystinska`, `Antonenko`, `Grinchenko`, `Wikipedia`, `slovnyk`, and Cyrillic equivalents), Sources tool names, structured POS tags (`noun:anim:...`), `rule <N>`, `§ <N>`, page citations (`page <N>`, `p. <N>`, `pp. <N>`, `с. <N>`, `стор. <N>`), `soft-group`/`hard-group`, `source:`/`citation:`/`reference:` markers, Cyrillic dictionary/rule/tag terms, and Ukrainian words paired with a gloss ([ukrainian reply contract](../../review-loop/references/ukrainian.md)).

Retrieve any required artifact before the reviewer settles. Dispatch v2 does not
preserve worktree artifacts automatically.

## §7. Landing

The gates are `workflow.md` § Merge policy; the delivery steps are `full-send` and `full-stop`,
and the briefed worker enqueues its own PR once the Merge policy gates hold. Landing needs a green same-head CI Gate and, above the Trivial tier, the recorded exact-head APPROVE or APPROVEs its tier requires (a recorded `CHANGES_REQUESTED` blocks until a new head is approved); a Trivial PR needs no review, but a recorded rejection on its head still blocks it. `workflow.md` § Merge policy defines every exception. You land only a PR no brief owns, and flag another
lane's PR with `needs=merge` instead of merging it. Run the core inbox drain immediately before an
enqueue and reconcile its messages with the approved head.

- **Queue kicks, failing CI and a moved base** follow `full-send`'s
  [pr-watch](../../full-send/references/pr-watch.md) (Failing CI, Merge-queue kicks, The base
  moves): the evidence requirement, the one-recovery limit and the stop on an uncertain diagnosis
  are stated there. The driver's part is timing and escalation: a queue kick is same-hour work,
  never left overnight, and a second failure or an uncertain cause is reported to the CTO.
- **Diagnose pytest failures from JUnit first** (`pr-watch` points here for the command). Ask
  `/api/telemetry/v1/tests?repo=<key>&run_id=<run>&run_attempt=<failed attempt>`. Without the attempt it
  answers for the newest recorded one. Only `exact_attempt_junit` for that attempt is evidence. On a 404,
  `missing_junit` or `unbound_attempt`, never read zero failures: download that attempt's artifacts to a scratch
  directory (never the primary checkout) and parse `<failure>`. A failed test there is a test failure,
  never infrastructure. GitHub lists a run's artifacts across attempts under the same names, so
  `gh run download <run>` can return another attempt's result: take only those created while the failed
  attempt ran, as below. The live log truncates and stalls, which has read as a silent shard death; use
  `gh run view <run> --attempt <failed attempt> --log-failed` only for jobs without that artifact. If
  neither covers the failed job in that attempt, the cause is unknown.

  ```bash
  R=repos/<owner>/<repo>/actions; OUT="$(mktemp -d)"
  read -r FROM TO < <(gh api "$R/runs/<run>/attempts/<failed attempt>" --jq '[.run_started_at, .updated_at] | @tsv')
  gh api --paginate "$R/runs/<run>/artifacts?per_page=100" --jq ".artifacts[]
    | select((.name | startswith(\"pytest-junit-\")) and .created_at >= \"$FROM\" and .created_at <= \"$TO\")
    | [.id, .name] | @tsv" |
    while read -r ID NAME; do gh api "$R/artifacts/$ID/zip" > "$OUT/$NAME.zip"; done
  ```
- **Main red: fix main first.** Find the breaking commit and fix main, or delete the test with the
  reason, before re-enqueueing anything (rules core P4).
- **Launchers and hooks.** Before opening a PR that touches them, run the launcher tests that
  cover the change (`tests/lib/test_launcher_contract.py` and its siblings). Most call the shared
  `run_launcher` helper rather than `subprocess`, so select on launcher names and that helper.

## §7-rollout. Local and production proof (when the epic requires it)

Epic drivers are not standing release owners. Gate rollout by charter:

| Kind | Driver owns? |
| --- | --- |
| **Local or service proof** after a change (restart Monitor API, smoke `/api/…`, UI check) | **Yes**, part of verifying the artifact |
| **Routine host maintenance** (pull merged `main`; restart an updated or broken service after checking no active dispatch depends on it; install or enable a reviewed repo systemd user unit or timer; clean agent-generated caches, logs and worktrees; install OS packages a reviewed repo change needs), including sudo where the host needs it | **Yes**: do it, then report. Never ask the operator |
| **Production, Pages or public cutover** | **Only on a present-tense operator GO**; listing it in the epic is scope, not a green light |
| **HA or a new server** (Patroni, new VPS, fenced cutover) | **Operator only**: needs the operator's present-tense GO; drive the checklist, never solo mutate |
| **Host access and security configuration** (sshd, sudoers, user accounts, SSH keys and other credentials, firewall changes that could cut off operator access) | **Operator only** (lock-out risk) |

Missing local proof on a user-visible API or UI change is incomplete closeout. Issue or PR wording
never authorizes a cutover.

## §7a. Closeout

The publisher's enqueue, the dispatcher's settlement removal of each task's own worktree
(`worktree_disposition`) and the post-merge `merge_closeout` own cleanup and its receipts:
`workflow.md` § Post-merge cleanup is the single recipe, and `full-send` runs it. Queue success
proves no cleanup. Before the next large dispatch you need the worker's exit, `MERGED` with the
merge SHA, and `merge_closeout` exit 0 with a residue-free receipt; a non-zero exit or any
residual blocks closeout, and nothing is forced. You remove a retained worktree only after its
content is published (checklist in [SKILL.md](../SKILL.md#delivery-and-done)). Stream leases are
launcher-owned: never open, resume, claim, renew, release or replace one.

**After a suspected secret leak:** from the product checkout, run
`.venv/bin/python scripts/audit/secret_scan_local.py --repo <checkout> tree` and `history`
(offline; the script is absent from this repository); triage only through its `show-keys` and `count` subcommands (never `jq`, `cat` or
`grep` over the report); tell the operator privately that a report needs inspection and where it
is on the host, with counts only; delete the report directory when triage ends; never rotate,
revoke or rewrite history yourself. Runbook: `docs/runbooks/secret-scanning.md`.

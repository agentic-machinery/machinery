# Review, merge, rollout, cleanup (drive-epic §6, §7, §7-rollout, §7a)

Read before launching a review, on red CI or a merge-queue kick, and when a rollout needs authority. The steps are
in `full-send` and `full-stop`; `review-loop` and its [policy](../../review-loop/references/policy.md) own rounds,
budget and ledger. This file keeps what a driver needs and no other skill states.

## §6. Review of record

The tier and the branch's author families set how many reviews a PR needs: the resolver returns them for code and
infra, and the [Ukrainian seats](../../review-loop/references/ukrainian.md#seats) for learner-facing Ukrainian. Each
is independent, outside the author's family (any qualified non-author at the
[Low tier](../../review-loop/references/policy.md#2-risk-tier-is-set-by-the-change)), toolful and **exact-head**: an
attested `resolved_model`, a verdict, and an attested SHA equal to the PR head. A moved head makes it stale. Thread
discussion, ACP asks and council panels are not review. Never record an APPROVE over a pipeline
`CHANGES_REQUESTED`. An oversized diff is a finding, `split`
([policy §3](../../review-loop/references/policy.md#3-findings)).

Resolve, dispatch, settle and record with `review-loop` steps 2 to 7. Dispatch v2 resolves the local branch or the
`--pinned-head` SHA and does not fetch or freeze the remote branch: verify the pushed tip before launch and before you
publish the verdict. An `ask-<lane> --review` (or `--type review`) runs a toolful native CLI with synchronous dispatch
and wait; its legacy `--background` flag is rejected.

The fence below is only an ordinary cross-family launch-and-wait example. The offline tests run it verbatim. When
`requires_silence_timeout` is true, confirm `silence_timeout` in the task record.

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

**Synchronous ask expiry:** the ask wait has no `--run-nonce`, and the ask never shows the nonce. On client expiry it
reports `ask-<lane> review dispatch did not complete: status='running'` (or `status='spawning'`) with an empty
`response`; the outer subprocess timeout reports `dispatch.py wait timed out at process level`. In both cases the
review may still be live, and neither is a terminal `timeout`. Set `REVIEW_TASK` to the ask's task ID and `PY` as
above, and look the task up:

```bash
set -euo pipefail
state="$("$PY" -m lu_machinery.dispatch status "$REVIEW_TASK")"
REVIEW_NONCE="$("$PY" -c 'import json,sys; s=json.load(sys.stdin); n=s.get("run_nonce"); (s.get("task_id")==sys.argv[1] and isinstance(n,str) and n.strip()) or sys.exit("invalid task identity/nonce"); print(n)' "$REVIEW_TASK" <<<"$state")"
```

Then resume **only** the `while true` loop above, even for `done`; never dispatch again. A missing or invalid lookup,
or a changed nonce, refuses continuation. It does not start a new review.

Wait exit code 124 with a `running` or `spawning` record means client expiry: re-arm the wait. Only terminal task-record
`timeout` is a settled failure (exit code 1). Settlement needs `done`, the same identity, the attested model and
family, an unchanged branch and SHA, and a complete reply. Anything else is not approval.

### Review brief template (#10665)

Freeze sections 2 to 4 in round 1. Later rounds follow
[delta rounds](../../review-loop/references/brief.md#delta-rounds-round-2-and-later). Use
[read-only wording](../../review-loop/references/brief.md#wording-that-read-only-admission-accepts).

1. **Target**: exact head, merge base, branch, issue, profile, risk and round.
2. **Outcome**: the frozen behaviour, acceptance criteria and non-goals.
3. **Input contract**: the invocation, supported inputs, actors and exact-head check evidence. For security, the trust
   boundary and controls. For Ukrainian, the learning goals, level, contracts and required Sources evidence.
4. **Dispositions**, under the heading `## Dispositions`: `in_scope_blocker`, `follow_up` and `stop_and_escalate` as in
   [policy §3](../../review-loop/references/policy.md#3-findings), with the
   [§4](../../review-loop/references/policy.md#4-convergence) limits that apply.
5. **Reviewer duties**: policy §3 at the trusted merge base or installed release, a verdict with its evidence in the
   reply, and the specific checks and exact-head CI evidence to use.
6. **Breakers**: the scope and budget limits.
7. **Reply format**: the [reply contract](../../review-loop/references/brief.md#reply-format) and its schema. For
   `ukrainian`, literal source excerpts go in `sources`, and `summary` and `finding` name a source only as its
   [reply rules](../../review-loop/references/ukrainian.md#ukrainian-review-with-a-frozen-item-packet) allow, because the
   recorder checks unquoted source terms.

Retrieve any artifact you need before the reviewer settles; dispatch v2 does not keep worktree artifacts.

## §7. Landing

`workflow.md` § Merge policy holds the gates and every exception, and the briefed worker enqueues its own PR. You land
only a PR no brief owns, and flag another lane's PR with `needs=merge`. Drain the inbox right before an enqueue and
reconcile it with the approved head.

- **Queue kicks, failing CI and a moved base** follow [pr-watch](../../full-send/references/pr-watch.md). Your part is
  timing: a queue kick is same-hour work, never left overnight, and a second failure or an uncertain cause goes to the
  CTO.
- **Diagnose pytest failures from JUnit first.** Ask
  `/api/telemetry/v1/tests?repo=<key>&run_id=<run>&run_attempt=<failed attempt>`; without the attempt it answers for the
  newest recorded one. Only `exact_attempt_junit` for that attempt is evidence. On a 404, `missing_junit` or
  `unbound_attempt`, never read zero failures: download that attempt's artifacts to scratch and parse `<failure>`. A failed test there is never infrastructure. GitHub
  lists artifacts of all attempts under the same names, so take only those created while the failed attempt ran. The live
  log truncates; use `gh run view <run> --attempt <failed attempt> --log-failed` only for jobs without that artifact. If
  neither covers the job, the cause is unknown.

  ```bash
  R=repos/<owner>/<repo>/actions; OUT="$(mktemp -d)"
  read -r FROM TO < <(gh api "$R/runs/<run>/attempts/<failed attempt>" --jq '[.run_started_at, .updated_at] | @tsv')
  gh api --paginate "$R/runs/<run>/artifacts?per_page=100" --jq ".artifacts[]
    | select((.name | startswith(\"pytest-junit-\")) and .created_at >= \"$FROM\" and .created_at <= \"$TO\")
    | [.id, .name] | @tsv" |
    while read -r ID NAME; do gh api "$R/artifacts/$ID/zip" > "$OUT/$NAME.zip"; done
  ```
- **Main red: fix main first**, or delete the test with the reason, before you re-enqueue anything (rules core P4).
- **Launchers and hooks:** before the PR, run the launcher tests that cover the change
  (`tests/lib/test_launcher_contract.py` and its siblings). Most call the shared `run_launcher` helper, so select on
  launcher names and that helper.

## §7-rollout. Local and production proof (when the epic requires it)

| Kind | Driver owns it? |
| --- | --- |
| **Local or service proof** after a change (restart the Monitor API, smoke a route, check the UI) | **Yes**, part of verifying the artifact |
| **Routine host maintenance**: pull merged `main`; restart an updated or broken service once no active dispatch depends on it; install or enable a reviewed systemd user unit or timer; clean agent-made caches, logs and worktrees; install OS packages a reviewed change needs, with sudo where the host needs it | **Yes**: do it, then report. Never ask the operator |
| **Production, Pages or public cutover** | **Only on a present-tense operator GO**. An issue or PR text is scope, never a green light |
| **HA or a new server** | **Operator only**, with a present-tense GO; drive the checklist, never change it alone |
| **Host access and security configuration** (sshd, sudoers, accounts, SSH keys, other credentials, firewall changes that could cut off the operator) | **Operator only** (lock-out risk) |

A user-visible API or UI change without local proof is not closed out.

## §7a. Closeout

`workflow.md` § Post-merge cleanup is the single recipe, and `full-send` runs it. Queue success proves no cleanup. Before
the next large dispatch you need the worker's exit, `MERGED` with the merge SHA, and `merge_closeout` exit 0 with a
residue-free receipt. Anything else blocks closeout, and nothing is forced. Remove a retained worktree only after its
content is published ([SKILL.md](../SKILL.md#delivery-and-done)). Stream leases are launcher-owned: never open, resume,
claim, renew, release or replace one.

**After a suspected secret leak** (`docs/runbooks/secret-scanning.md`): from the product checkout, run
`.venv/bin/python scripts/audit/secret_scan_local.py --repo <checkout> tree` and `history` (offline). Triage only through
its `show-keys` and `count` subcommands, never `jq`, `cat` or `grep` over the report. Tell the operator privately that a
report needs inspection and where it is, with counts only. Delete the report directory when triage ends. Never rotate,
revoke or rewrite history yourself.

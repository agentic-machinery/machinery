# Reviewer grading set

A frozen set for measuring recall on known defects and false alarms on clean controls
(operator order VERIFY-ADOPT item 4). The active seats are listed in `protocol.yaml`.
`lu_machinery/bakeoff/review_eval.py` runs it. Paid runs start only after the CTO approves the
frozen criteria below. No record of an earlier paid run was found.

The 2026-12-24 protocol asks one question: how many of the 43 faulty changes does each current review
seat (GPT-6.2 Sol, Claude Opus 5.6, Gemini 4 Neon) catch, and how many of the 20 clean changes does it
blame? The CTO approved it on 2026-12-24, in two steps, for exactly these files (SHA-256):

- `protocol.yaml` `e712e1bfb76a4c9f738003e826b5e76a21871ae5ba0d96f03f46a2105c6c8c82`
- `known-answers.yaml` `c1d7f409c288ce3ec121eca8039c6e819f99c0108ca56b5139cd63214f01f1f2`
- `controls.yaml` `4515cdcbe2891b27602cdcf5b2edd0ced116ac3ced7a7fb97f57488a1ce2b9a8`

Against the 2026-12-23 version:

- Neon runs on the formal review path, like its real reviews. Before, it was set to another path.
- Both splits may be run and counted, because nothing was ever tuned on the `tune` split. Before, only 23
  faulty and 10 clean changes counted.
- The routing rule fits three seats that take turns. Before, it asked who replaces the first reviewer.
- The canary is the first case of each seat, and `run.py` does not go on before it passed.
- Grok is not run: it holds no review seat.

| File | Content |
| --- | --- |
| `known-answers.yaml` | 43 defect cases holding 54 defects, each with a fix commit as proof |
| `controls.yaml` | 20 clean controls: merged, approved with no P0-P2 finding, no fix in the whole 14 days after merge |
| `run.py` | starts the approved run with one command and reports it |
| `protocol.yaml` | seats, judges, repository keys, cost figures and hard limits |

## How the set was built

- **Defect cases.** Merged PRs (plus open machinery #682) in `learn-ukrainian/machinery` and
  `learn-ukrainian/learn-ukrainian.github.io` whose recorded review round (`cf-verdict` PR
  comment) requested changes. A finding became an answer key only when a later commit on the PR
  changed the finding's file, and the next recorded round confirmed the fix. Each key keeps the
  finding id, the fix commits and the head where the fix was confirmed. Every `location` was read
  back at the case's head. Findings whose only evidence was a failing CI tool (lint, type
  ratchet, SAST baseline, repository invariant) are left out: the evaluation brief carries no CI
  results.
- **Base and head.** `head_sha` is the exact head the recorded reviewer saw; `base_sha` is its
  merge base with `main`.
- **Controls.** Merged PRs whose recorded rounds all approved with no P0-P2 finding. In the
  full 14 days after merge, no later commit cites or reverts the PR, and no `fix`, `revert` or
  `hotfix` commit touched a file where a line the PR added was changed later. This is checked by
  GitHub blame at `clean_check.checked_tip`, which is `main` as the window closed. 15 of the 20
  keep every added line unchanged through the window. Every window had closed when it was
  checked, and the runner refuses any control without that evidence. Machinery PRs are all
  younger than 14 days, so every control comes from the public repository, merged between
  2026-10-21 and 2026-11-02. Sizes: median 147.5 changed lines for controls against 250 for
  defects. The largest band is thin, because large PRs here nearly always draw a fix within 14
  days.
- **Seed decisions.** Public #13143 is a defect case: #13148 (`ac7f9f11`) fixed the Carbon P1
  that another test still wrote `data/telemetry/legacy_comms_routes.db`. Machinery #681 is not a
  control, because `a2414f81` (#684) fixed a merge-queue ejection that #681 exposed. Machinery #680
  and public #13139 and #13142 show no fix so far, but their 14-day windows close on 2026-12-01,
  so they are not controls yet. The private `mnq-orb` #104 is left out: this repository is
  public, and private-repository content does not belong in it.
- **Split.** `split_of(repository, pr)` takes the parity of the first 32 bits of
  SHA-256(`"<repository>#<pr>"`): even is `test`, odd is `tune`. The split is computed, never
  stored. Test holds 23 defect cases (28 defects) and 10 controls; tune holds 20 cases (26
  defects) and 10 controls.

## Frozen criteria (CTO approval needed before any paid run)

- **Semantic success.** A review counts only when its reply holds a findings object that is valid
  against `lu_machinery/schemas/code-review-findings.v1.schema.json` and conclusive (`correct` or
  `incorrect`), the dispatch task settled `done`, and the task attests the seat's `attested_model`. AGY
  and Grok tasks must carry a known stream-reported model. Grok must show a native model-usage report
  and records effort as requested. Other seats record the requested model. A BLOCKED reply, or a task
  that failed after replying, is a failed review. A seat finds a defect when a judge from another
  family maps one of the seat's returned findings to that answer key: same root cause, same faulty
  behaviour, at or near the same code. Each finding counts for at most one defect. A control raises a
  false alarm when the seat returns any P0, P1 or P2 finding on it.
- **Held-out evaluation.** Both splits count while nobody has changed the brief, the runner or the
  protocol after seeing a result. After such a change only a split that has not been run yet counts.
  Changing any of the three files after approval voids it; the runner prints their SHA-256 in every
  plan and summary.
- **Two steps.** The `test` split runs first: 23 faulty changes with 28 defects and 10 clean ones per
  seat. The `tune` split follows only if the result is not clear. For one seat it is clear when, by the
  removal rule below, it is far behind one other seat (recall gap above 0.25, or three more clean
  changes blamed), or close to or ahead of both (gap below 0.05 and at most one more blamed). Then the
  second half could hardly turn the advice over.
- **Denominator.** Per seat after both steps: 43 faulty changes with 54 defects, and 20 clean changes.
  A faulty change is caught when the seat finds at least one of its defects. Recall is reported over
  defects, also over defects whose source reviewer is from another family
  (`recall_other_family_sources`); the set comes mostly from Sol's recorded rounds, so this is the
  figure that compares seats fairly. A failed or missing review counts as finding nothing. A failed
  control review is left out of the false-alarm denominator and reported as a failure.
- **Canary first.** The first case of each seat runs alone. The seat goes on only if the review settled
  with a valid findings object at the attested model, any judgement returned a matches object, and the
  real use of review and judgement is known and at most twice the planning figure. A review without
  findings needs no judge; then the first case with findings tests the judge, and the runner stops the
  seat if the judge fails twice. After a stop, only the CTO decides to go on.
- **Stop criteria (enforced by the runner).** A seat is refused before any dispatch when its worst-case
  cost (every review retried once) exceeds `usd_ceiling_per_seat` ($300). The set is refused when a
  control's window is not a closed 14 days after merge or its clean check found anything. A seat stops
  after 3 failed reviews in a row, and the run stops when a judge fails twice. `journal.jsonl` records
  every dispatch before its wait, so a rerun waits on an unsettled dispatch, reuses a settled review,
  retries only failed or unfinished cases, and never reuses a task id. The runner checks the ceiling
  for each call and split and forgets earlier calls, so a resumed run could pass it again and again;
  `run.py` therefore refuses to resume a seat whose recorded use is above the worst case of its split.
- **Cost.** Planning figures from the assumptions in `protocol.yaml`, never measured. The seats draw on
  allowances, so this is not a bill. The worst case of one uninterrupted run, everything retried once,
  is twice as much.

  | Seat | Judge | First step: reviews, planned, hours | Both steps: reviews, planned, hours |
  | --- | --- | --- | --- |
  | Sol | Opus | 33, $110.50, 9.4 | 63, $210.50, 17.9 |
  | Opus | Sol | 33, $141.20, 9.4 | 63, $269.20, 17.9 |
  | Neon | Opus | 33, $77.50, 7.8 | 63, $147.50, 14.8 |
  | **Together** | | **99, $329.20**, 9.4 side by side | **189, $627.20**, 17.9 side by side |

- **What changes routing.** The three seats take turns, so the question is whether one should stop. A
  seat is compared with each of the other two separately. It is proposed for removal only if one and
  the same other seat has a recall at least 0.15 higher both over all defects and in
  `recall_other_family_sources`, or if it blames more than two more of the 20 clean changes than that
  seat (after the first step: more than one more of the 10). Only clean changes that both seats
  finished are compared, and they must be at least nine in ten. Any other result keeps the seat, and
  with missing reviews there is no advice. Minutes are reported and decide nothing. Results go to the
  CTO as one table and one sentence of advice per seat; this set approves nothing by itself.

## Running it

A run starts on the main server, in the primary checkout: a worker placed on another server may only
start reviews of its own pull request. This one command starts it, detached, and returns at once:

```bash
.venv/bin/python docs/review-eval/run.py start --split test --out <absolute dir>
```

It refuses changed files, runs the three seats side by side and holds each at its first case until that
passed. After about 20 minutes `<dir>/<seat>-test.log` shows the real use of the first case, or why the
seat stopped. A dispatch the dispatcher refuses costs nothing. If a seat stopped early, for example
because the host was full, the same command resumes it; tmux refuses a seat that still runs. When the
logs end, about 9.4 hours after the start:

```bash
.venv/bin/python docs/review-eval/run.py report --split test --out <absolute dir>
```

If `clear_after_one_step` is true for every seat, report. If not, start with `--split tune` and report
with `--split test --split tune`. Real use is counted at list prices; for Neon it is an upper limit.

Resume with the same `--out`. A fresh output directory needs a new `--label` (default `r1`): the dispatcher refuses task ids that already exist, and
`journal.jsonl` in the output directory is the only record of the ids a run has used.

## Limits

- Small denominators: 95% Wilson intervals are reported because a difference of a few defects is
  inside the noise, even at n = 54 defects and 20 controls.
- The seats read the brief of November. It asks for every defect and leaves the trigger and origin of a
  finding to the reply schema, while a real review brief also carries the review policy. A blamed clean
  change may therefore hold a finding that would not block a merge today; `clean_rejected` counts the
  clean changes whose verdict was to request changes.
- The answer keys have been public in this repository since 2026-11-17. The brief rules out commits
  after the reviewed head but cannot enforce it. Search the logs of the `reval-r1-` tasks for
  `known-answers` and pass every hit to the report as `--exclude <seat>:<case>`: it then counts as a
  failed review.
- Controls come from the public repository only, and the largest size band is thin.
- A task that settles as failed after returning a complete reply (an AGY transport error at
  exit, as Carbon's first review of this PR did) is a failed review. Its retry usually recovers
  it; failures are reported per seat.
- The answer keys come from recorded reviewers, mostly Sol. Defects that no recorded reviewer
  found are missing from the key, so a seat that finds them gets no credit. On defect cases, only
  recall is scored.
- A false alarm on a control may be a real defect nobody found yet. False-alarm findings stay in
  `results.jsonl` for a person to audit.
- The brief puts the PR's review history out of scope, but the runner cannot stop a reviewer from
  reading it on GitHub.

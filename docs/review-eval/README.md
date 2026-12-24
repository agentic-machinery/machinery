# Reviewer grading set

A frozen set for measuring recall on known defects and false alarms on clean controls
(operator order VERIFY-ADOPT item 4). The active seats are listed in `protocol.yaml`.
`lu_machinery/bakeoff/review_eval.py` runs it. Paid runs start only after the CTO approves the
frozen criteria below. No version has been run so far.

The 2026-12-24 protocol asks one question: how many of the 43 faulty changes does each current review
seat (GPT-6.2 Sol, Claude Opus 5.6, Gemini 4 Neon) catch, and how many of the 20 clean changes does it
blame? **It has no run approval yet.** Against the 2026-12-23 version:

- Neon runs on the formal review path, like its real reviews. Before, it was measured on another path.
- Both splits are run and counted, because nothing was ever tuned on the `tune` split. Before, only 23
  faulty and 10 clean changes counted.
- The routing rule fits three seats that take turns. Before, it asked who replaces the first reviewer.
- The canary is the first case of the `tune` run. The runner has no option for a single case.
- Grok is not run: it holds no review seat.

| File | Content |
| --- | --- |
| `known-answers.yaml` | 43 defect cases holding 54 defects, each with a fix commit as proof |
| `controls.yaml` | 20 clean controls: merged, approved with no P0-P2 finding, no fix in the whole 14 days after merge |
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
  `incorrect`), the dispatch task settled `done`, and the task attests the seat's
  `attested_model`. AGY and Grok tasks must carry a known stream-reported model. Grok must show
  a native model-usage report and records effort as requested. Other seats record the requested
  model. A BLOCKED reply, or a task that failed after replying, is a failed review. A seat finds a defect when a judge from another family maps one of the seat's
  returned findings to that answer key: same root cause, same faulty behaviour, at or near the
  same code. Each finding counts for at most one defect. A control raises a false alarm when the
  seat returns any P0, P1 or P2 finding on it.
- **Held-out evaluation.** Both splits count while nobody has changed the brief, the runner or the
  protocol after seeing a result. If the `tune` run leads to such a change, only the `test` split
  counts. Changing any of the three files after approval voids it; the runner prints their SHA-256 in
  every plan and summary.
- **Denominator.** Per seat: 43 faulty changes with 54 defects, and 20 clean changes. A faulty change
  is caught when the seat finds at least one of its defects, since that stops the merge. Recall is
  reported over defects, also over defects whose source reviewer is from another
  family (`recall_other_family_sources`); the set comes mostly from Sol's recorded rounds, so this
  is the figure that compares seats fairly. A failed or missing review counts as finding nothing.
  A failed control review is left out of the false-alarm denominator and reported as a failure.
- **Canary first.** The `tune` split runs first, and its first case is the canary. Check that the
  reply parses as a findings object at the attested model and exact head, that the judge returns a
  matches object, and what the review used of its allowance. If a check fails, or the use is more than
  twice the planning figure, stop that seat and ask the CTO.
- **Stop criteria (enforced by the runner).** A seat is refused before any dispatch when its
  worst-case cost (every review retried once) exceeds `usd_ceiling_per_seat` ($300, checked per split
  because each call runs one). The set is
  refused when a control's window is not a closed 14 days after merge or its clean check found
  anything. A seat stops after 3 failed reviews in a row, and the run stops when a judge fails
  twice. `journal.jsonl` records every dispatch before its wait, so a rerun waits on an
  unsettled dispatch, reuses a settled review, retries only failed or unfinished cases, and
  never reuses a task id.
- **Cost of one run.** Planning figures from the assumptions in `protocol.yaml`, never measured. Real
  use is drawn from allowances or credits. The worst case retries everything once.

  | Seat | Reviews | Judgements, by | Planned | Worst case | Hours |
  | --- | --- | --- | --- | --- | --- |
  | Sol | 63 | 43, Opus | $210.50 | $421.00 | 17.9 |
  | Opus | 63 | 43, Sol | $269.20 | $538.40 | 17.9 |
  | Neon | 63 | 43, Opus | $147.50 | $295.00 | 14.8 |
  | **Together** | 189 | 129 | **$627.20** | **$1,254.40** | 17.9 side by side |

- **What changes routing.** The three seats take turns, so the question is whether one should stop. A
  seat is proposed for removal only if, against the best other seat, its recall is at least 0.15 lower
  both over all defects and in `recall_other_family_sources`, or it blames more than two more of the
  20 clean changes. Any other result keeps it. Minutes are reported and decide nothing. Results go to
  the CTO as one table and one sentence of advice per seat; this set approves nothing by itself.

## Running it

A run starts on the main server: a worker placed on another server may only start reviews of its own
pull request. It takes hours, so run it detached, one process per seat, `tune` before `test`:

```bash
.venv/bin/python -m lu_machinery.bakeoff.review_eval --seat sol --split tune --dry-run
.venv/bin/python -m lu_machinery.bakeoff.review_eval --seat sol --split tune --run-label r1 --out <dir>/sol-tune
.venv/bin/python -m lu_machinery.bakeoff.review_eval --seat sol --split test --run-label r1 --out <dir>/sol-test
```

The dry run prints every planned dispatch and starts nothing; it does not ask the dispatcher whether it
would accept them. Add `--dry-run` to one printed dispatch per seat for that.

Each `summary.json` covers one split. This counts both, per seat; a failed review of a faulty change
counts as not caught, and `clean_reviewed` shows how many clean changes have a result:

```bash
jq -s '[group_by([.seat, .case_id])[] | last] | group_by(.seat)[] | {seat: .[0].seat,
  caught_of_43: map(select((.matched // {}) != {})) | length,
  defects_of_54: map(.matched // {} | length) | add,
  clean_blamed: map(select(.kind == "control" and any(.findings[]?; .priority != "P3"))) | length,
  clean_rejected: map(select(.kind == "control" and .correctness == "incorrect")) | length,
  clean_reviewed: map(select(.kind == "control" and .status == "done")) | length,
  failed: map(select(.status != "done")) | length}' <dir>/*/results.jsonl
```

A Claude-hosted caller strips its own `CLAUDE*` and `ANTHROPIC*` variables first, or the
dispatcher refuses the Opus seat with `claude_account_ambient_conflict`.

Rerun the same command with the same `--out` and `--run-label` to resume. A fresh output
directory needs a new `--run-label`: the dispatcher refuses task ids that already exist, and
`journal.jsonl` in the output directory is the only record of the ids a run has used.

## Limits

- Small denominators: 95% Wilson intervals are reported because a difference of a few defects is
  inside the noise, even at n = 54 defects and 20 controls.
- The seats read the brief of November. It asks for every defect and leaves the trigger and origin of a
  finding to the reply schema, while a real review brief also carries the review policy. A blamed clean
  change may therefore hold a finding that would not block a merge today; `clean_rejected` counts the
  clean changes whose verdict was to request changes.
- The answer keys have been public in this repository since 2026-11-17. The brief rules out commits
  after the reviewed head but cannot enforce it: search each review's log for `known-answers` and count
  a hit as a failed review.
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

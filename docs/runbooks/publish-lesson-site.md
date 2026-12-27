# Publish the lesson site

Before publication, run page proof on the main server with the product checkout set to the lesson site.

```sh
.venv/bin/python -I -m lu_machinery.ops.page_proof --page a1/lesson-05
.venv/bin/python -I -m lu_machinery.ops.page_proof --pr 14689
```

Exit 0 means the checks that apply passed. Hidden pages and unchanged public pages getting their first 0.9 index
do not owe fresh readings. Exit 1 names missing work. Exit 2 means evidence could not be verified.
Neither diagnostic command publishes or records a release decision.

Before enqueue, `pr-merge` checks changed A1 lessons, lives, history lessons and their records at the reviewed head.
It runs the site's teacher conditions on the PR, linked tickets, comments and reviews and requires the same proof as `--pr`.
The queue keeper and recovery enqueue use this check too. No page history is written.
To withdraw a life or history lesson, keep its record and set `"published": false` for `hidden, not checked`.
Resolve each reported point, restore any unreadable evidence marked `unknown`, and retry with the reviewed head.

Keep one answer per line with the matching task ID or ordered list. Older records use answer hashes.
Include page, step and fingerprint in review briefs. Post the exact reply and keep the link and time.
For sound, use the dispatch task ID as runner and its nonce as run ID. Include `Sound run: <run_id> <sound_sha256>` on a line
in the sound answer and final verdict. Record independent Ukrainian approval on the final PR head.

When a repair changes the plan, save its exact original text in `before_plan`. Only the leading answers
for `before_fingerprint` use that digest. The rereading must match the current text and plan.

An independent Ukrainian approval on the exact PR head can serve as the final reading if the record claims
neither a final link nor a final timestamp. After merge the publisher verifies the corresponding merged PR
and checks for later changes. A supplied link must still pass its own checks. The separate Ukrainian check
remains required where the workflow calls for it.

## What counts as a reading

- **Time.** `teacher_read` (or `recorded_at`), `teacher_reread` and `source_check` are the time of a run, from its start to ten
  minutes after its end. A refusal names the real end. Correct the time in the record. The time of a verdict or an
  owner reading is the creation time of its GitHub comment. An owner reading requires the owner’s own comment,
  matching page and text, and the same recordings when the approval names them.
- **Source readings of lives and history lessons.** Send the output of the site's `source:order` as the brief, unchanged. The
  page line and sentence numbers in it bind the run to the page and its text. Record the answer on the day the run ends
  or the next. Every sentence of the page needs an answer from a finished run by the named model. Each whole reading needs one too.
  The answer of a failed or cancelled run does not count. Record all lines of an answer, with
  `--at <commit>` when the page has changed since. A check that lists its sentences in `ids` may hold the answers of
  several runs, in any order. Every listed sentence must stand in a finished run of the named model with the recorded
  faults, word for word. One answer that stands in no run fails the whole check. Never edit an answer after the run.
  A whole reading must hold every sentence that its runs were asked.
  An older partial check without `ids` must be one run with that number of sentences, and each run counts for one such
  check. When more runs fit than checks name them, a sentence that is not in all of them needs one repeated reading.
- **Text of the last publication.** Its recorded sentences and whole readings stay accepted. Only new or changed sentences need a run.

## Pages from before these records

On 26 December 2026 none of the 56 public lives and history lessons has a teacher record. For 42 of them the server holds no
complete order for the recorded whole source readings: all 31 public lives and 11 public history lessons with a file in
`site/src/data/source-checks/`. The other 14 have no source record yet: `bio/danylo-romanovych`,
`bio/hryhorii-skovoroda`, `bio/ivan-franko`, `bio/ivan-sirko`, `bio/kost-hordiyenko`, `bio/kryshtof-kosynskyi`,
`bio/monomakh`, `bio/roksolana`, `bio/vasyl-stus`, `bio/viktoriia-amelina`, `hist/dignity-2014`, `hist/kyiv-1240`,
`hist/orange-2004` and `hist/sofia-walls`. They stay public. When one changes:

1. Have the present page read once by the teacher and write a new record with this answer only. A page
   published before the day in `required_since` of `teacher_reread` needs no second one unless a finding was repaired.
2. Have the changed sentences compared with their sources and record the answer. The older readings need no repetition.
   A page without a source record needs none for this publication.
3. Get the final review of the present text.

A page that was never public gets no exception. If a recorded source reading has no finished run, print the whole page with
`source:order -- <page> --all`, have it read and record the answer. The earlier entry can stay. It neither counts nor blocks.

## Reading the result

The Monitor and publisher check the version index against all inputs to the selected edition, including audio.
A missing, unreadable, stale or malformed index cannot establish a release. A step that depends on a run for a new
edition stays unconfirmed until the publisher checks the same revision. A saved verdict cannot repair a damaged
local receipt. The Monitor keeps the live check visible after publication. It is never a prerequisite for release.

A draft can collect proof for promotion. Promote it in the lesson repository before deployment. An index-only
change does not schedule readers. If the comparison is unavailable because the checkout lags main, synchronize
the checkout and check the same revision again.

## Publish

After site checks and operator approval, use the lesson site publisher with
`workflow-run --workflow deploy-pages.yml --ref main`. It checks pages changed since the last
successful Pages deployment, records proof in page history and refuses missing or unreadable proof.
The publisher supplies the checked commit as the required `sha` input. Do not pass it on the command line.
The site workflow must require that input and compare it with `GITHUB_SHA` before building a manual dispatch.
If main moved, repeat the publication checks on the new commit. An older workflow without this input cannot
be used with this publisher.
A code-only difference needs no page records. A changed record alone does not stop a publication, because readers see
no record and the late record of a public page would close the whole site. `--pr` does check it. Verify the live site separately.

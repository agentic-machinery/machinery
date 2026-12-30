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

Keep every JSON answer from a teacher reply on its own line, unchanged and in order.
Keep consecutive answers from one run together and on one page version. Name the run
once in `task`, or list run IDs in order. Older lists can repeat an ID for each answer.
If the check names missing answer digests, match each against the original reply
and restore the missing lines. Keep prose notes separate from JSON answers.

For an A1, life or history lesson, one finished run by an independent, eligible teacher proves
`teacher_read`, `teacher_repairs` and `teacher_reread` if it answers every named part
for the current fingerprint, every answer has an empty `must` list and the record
has no `before_fingerprint`. Leave the two extra times out. For A1 you may also
give both steps the time of the first reading. The separate final reading must
come after the teacher finishes. If the text changes or the teacher raises even
one MUST, including one you decline, an A1 lesson needs a second reading.

For a sentence in the teacher’s `must` list, copy the sentence exactly into the
corresponding repair’s `issue`. For a structured finding, match both `place` and
`issue`.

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
  Writing steps (`sources` to `hidden_page`) take the time of their commit, so two of them may have the same time. Every
  check, repair, publication and owner reading must be later than the step it needs.
- **Source readings of lives and history lessons.** Send the output of the site's `source:order` as the brief, unchanged. The
  page line and sentence numbers in it bind the run to the page and its text. Record the answer on the day the run ends
  or the next. Every sentence of the page needs an answer from a finished run by the named model. Each whole reading needs one too.
  The answer of a failed or cancelled run does not count. Record all lines of an answer, with
  `--at <commit>` when the page has changed since. A check that lists its sentences in `ids` may hold the answers of
  several runs, in any order. Every listed sentence must stand in a finished run of the named model with the recorded
  faults, word for word. One answer that stands in no run fails the whole check. Never edit an answer after the run.
  A whole reading must hold every sentence that its runs were asked.
  The order may also be an attached file (`--input`) if the brief names its SHA-256. Keep the file unchanged, best as
  `page-proof-packets/<sha256>.md` in the batch state. Without a copy that has this hash the run does not count.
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

A corrected B1 or B2 page needs a teacher record and the final review, but no workflow file, if the deployed site already
shows the page. A new B1 or B2 page is refused with `no plan`.

A page that was never public gets no exception. If a recorded source reading has no finished run, print the whole page with
`source:order -- <page> --all`, have it read and record the answer. The earlier entry can stay. It neither counts nor blocks.

## Outside-link-only repairs

A dead or hijacked outside link on an already-public page can be repaired without a new teacher reading or a new
version by appending an entry to `plans/link-repairs/<kind>/<slug>.json` (`link-repairs.v1`). Each entry records
`date` (`YYYY-MM-DD`), `before_sha256` and `after_sha256` (the `selected.sha256` input digests from
`site/page-versions/<page>/index.json` before and after the edit, or the page input fingerprint for unversioned
pages), and `links` (`old`, `new`, `reason`):

```json
{
  "schema": "link-repairs.v1",
  "page": "bio/hryhorii-skovoroda",
  "repairs": [
    {
      "date": "2026-12-28",
      "before_sha256": "<64-hex digest before edit>",
      "after_sha256": "<64-hex digest after edit>",
      "links": [
        {"old": "https://old.example.org/a", "new": "https://web.archive.org/web/20230501120000/https://old.example.org/a", "reason": "Original domain hijacked; archived snapshot."}
      ]
    }
  ]
}
```

Write `old` and `new` exactly as the page source spells them: an address with `&` in story HTML is listed with
`&amp;`. The built page is compared after one HTML decoding, so another address, or a literal `&amp;` in the address
itself, still differs.

Before running any build, `page_proof` verifies at source level that the input file list is unchanged, no binary
or non-text input changed, and only receipt-listed outside URLs in link contexts changed (refusing live source
characters such as `$`, `{`, `}`, `*`, backticks, or `---`). It then builds both the deployed public page and the candidate
page with the deployed commit's build code, extracts visible text through `scripts/review/teacher_read.py`, and
compares the built `<main>` DOM, page title and description, local images, audio files, and inside links. Any
other change, added or removed link, unlisted URL change, or unreadable page fails closed; if a PR also has full
readings and review for a text edit, `prove()` falls back to normal full proof instead of blocking on an earlier
undeployed link repair.

Each `new` URL must either answer an HTTP check over a public address or be a recognized archive copy (a dated
Wayback Machine snapshot, `archive.org` item, `archive.today` mirror, or `perma.cc` snapshot). When the check
passes, the page keeps its version number, previously proved steps remain valid in `page_life` and `page_history`,
and the Monitor history shows the repair entry with its date.

## A few judged mistakes in an old life

A life in `before-check.json` can go public with judged sentences repaired and nothing else changed. Append an entry to
`plans/text-repairs/bio/<slug>.json` with the fields of a link repair, but `sentences` (at most ten) for `links`:

    {"old": "<whole sentence>", "new": "<whole sentence>", "point": "<judged point>", "authority": "<Правопис 2019, § and words>",
     "comparison": {"task": "<finished run>", "sha256": "<digest of its answer>"}, "reading": {"task": "…", "sha256": "…"}}

Another company runs both. For one page, the order holds `## The page: bio/<slug>`, then each new sentence alone on a line
`- [<8 hex>] …`, then its whole new paragraph on one line. Each number gets a JSON line: `id` with `verdict`, `id` with `must`.
To delete, set `new` to `""`, omit `comparison` and write the old text as `- [<8 hex>] (deleted) …`.
One pull request adds one entry and holds no link repair. Publish it before the next one. An old sentence that stands twice in
the page data waits for the new edition, as do headings, pictures, links, new items and any new markup.

## Reading the result

The Monitor and publisher check the version index against all inputs to the selected edition, including audio.
A missing, unreadable, stale or malformed index cannot establish a release. A step that depends on a run for a new
edition stays unconfirmed until the publisher checks it. For the edition online the Monitor shows the publisher’s
step results across unrelated merges. If the public A1 footer shows 1.0 while the first index still says 0.9,
the Monitor uses the footer number after matching its date and change. Owner reading and the live check remain
visible after publication and do not hold up release readiness.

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
no record and the late record of a public page would close the whole site. `--pr` does check it.

After the changed pages pass, the publisher checks proof-only corrections to A1 lessons, lives and history lessons
with a saved publication receipt. It compares each saved commit with main, even when the correction has already
gone live. If local Git lacks the commit, the publisher uses GitHub's comparison. A truncated file list needs local Git.

The required workflow steps name the inputs, including alternate sources and the source file for each A1 unit.
A correction triggers a fresh check of the affected page. Only a successful check of the whole page, including its
readings and edition, can replace the receipt. Previously accepted readings come from the last proved receipt's
commit. A deployed correction cannot serve as its own evidence. If one page's history or comparison is unavailable,
the publisher keeps its earlier receipt and continues with the other pages.
Check its commit before promoting the edition. Verify the live site separately.

## Comparing the two record checks

On an A1 lesson the text readings and sound run may overlap. The receipt dates the sound run. The final
reading must follow it and name the run and full measurement digest. An extra numeric measurement such
as `fall_ms` stays in that digest. A word listed as `no recording` in `voices.tsv` has no clip to attest.
When the letter model hears nothing, leave `said` empty only if the lesson commit has a row in
`MISHEARD_SOUND` in `scripts/a1_course/vowels.py` for that recording's full SHA-256. The row must give
the same word in plain letters and an empty heard string. A missing or unreadable table, a different
word or file, or a nonempty heard string leaves the sound check unproved.

The checker reads the literal table at the commit under review without running the script.
It only needs the table when a recording has an empty transcript.

The lesson site's built-page check still enforces the reasons, count and absence of playback for such words.
It also checks that a repair recorded as `added` is visible to the reader. Both counts in `added_before` must be zero.

The model in the Ukrainian check's verdict header must match its run and be outside the writer's family.
After a repair the check must approve the repaired text. The final reader must be outside both the writer's
and the editor's families. So must at least one reviewer of record who approved the exact PR head. When the
commits need two approvals, the second can come from the writer's or the editor's family. It is additional: it
needs its own finished run and cannot serve as the final reading, and its objection still blocks. Before
publication the last automatic checks must have passed, even when the build ran after the final reading.

<details>
<summary>Reproduce the record comparison for learn-ukrainian/learn-ukrainian.github.io#14753</summary>

Run in a machinery checkout. Set `LESSONS` to a lesson clone containing the commits below, `PY` to the project
interpreter with the lesson dependencies, and `LU_TASK_SCRATCH` to disposable storage. The checks come from
the pinned revision of #14816. Only data comes from the candidate branches. The command needs read access to
the linked public verdicts. It prints each side's refusals, including missing records, for every page.

This comparison covers record validation, story inputs, receipt provenance and order. The empty task store and
empty review list make missing runs and head reviews explicit. Owner comments and rendered HTML are outside
this comparison. Run the site's build checks and the publisher with its own evidence before release.

```bash
set -euo pipefail
checks=$(mktemp -d "$LU_TASK_SCRATCH/checks.XXXXXXXX")
git -C "$LESSONS" archive 4a21ab88570ab3808386c0fd9cf75861de1aad89 scripts | tar -x -C "$checks"
PYTHONPATH="$PWD:$checks:${PYTHONPATH:-}" "$PY" - "$LESSONS" <<'PY'
"""Run from machinery, with the lesson checkout and trusted check scripts on the local disk."""
import base64
from datetime import UTC, datetime
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from functools import cache
from pathlib import Path
from unittest.mock import patch

from lu_machinery.ops import page_proof as proof
from scripts.a1_course import check
from scripts.review import teacher_read as teacher

repo = Path(sys.argv[1]).resolve()
main = "c382ab91e88"
cases = {"c382ab91e88": 1, "c20133bca02": 2, "215fcb3c6f7": 3, "0343197e79e": 4, "0beaf68bd27": 6,
         "d0fa64f6": 14809, "77812ba7": 14781, "24f49041": 14780, "b313d542": 14756, "b51f3dc9": 14757}


def git(*args):
    return subprocess.check_output(["git", "-C", repo, *args])


def blob(ref, path):
    return subprocess.run(["git", "-C", repo, "show", f"{ref}:{path}"], capture_output=True, check=False).stdout or None


@cache
def comment(url):
    match = re.fullmatch(r"https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/\d+#issuecomment-(\d+)", url)
    if not match:
        raise ValueError("unexpected verdict URL")
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{proof.SITE}/issues/comments/{match[1]}"]))


def lesson(page, root, read):
    kind, slug = page.split("/")
    rec = read(f"plans/teacher-reads/{page}.json")
    content = teacher.extract_page_content(page, root=root) if kind != "a1" else None
    if rec is None:
        baseline = read(proof.BEFORE_CHECK).get(page)
        if content and baseline:
            previous = base(proof.SWITCH[kind].format(slug))
            if content.fingerprint == baseline or teacher._matches_story_baseline(content, baseline, previous):
                return ["before-check baseline (no teacher record)"]
        return ["missing teacher record"]
    wf = read(teacher.workflow_path_for_page(page, root).relative_to(root).as_posix())
    faults = teacher.validate_record_data(page, rec) + teacher._check_answers(page, rec, root, content)
    if content:
        if teacher.normalize_fingerprint(rec["fingerprint"]) != teacher.normalize_fingerprint(content.fingerprint):
            faults.append("changed story")
        wf, err = teacher._due_workflow(page, wf, root=root, base_ref=main, now=datetime.now(UTC))
        if err:
            faults.append(err)
        if not wf:
            return faults
    times = dict(rec.get("step_timestamps", {}))
    times.setdefault("teacher_read", rec.get("recorded_at"))
    owner = read(f"plans/teacher-reads/owner-reads/{page}.json")
    if owner:
        times["owner_read"] = owner["recorded_at"]
    if kind == "a1":
        receipt = read(f"plans/a1-course/lessons/{slug}/receipt.json") or {}
        times["sound"] = receipt.get("sound_recorded_at") or receipt.get("recorded_at")
        faults += teacher.validate_a1_sound_section(receipt, label=page, require_new_format=True)
        faults += [str(f) for f in check._sound_check_run_faults(int(slug[-2:]), receipt, "", ignore_waiting=True)]
        if (rec.get("sound_sha256") != check.sound_section_sha256(receipt.get("sound"))
                or rec.get("sound_check_run") != {k: receipt["sound_check_run"][k] for k in ("runner", "run_id")}):
            faults.append("sound receipt does not match")
    faults += teacher._check_verdicts(page, rec, wf, comment)
    faults += teacher.validate_step_order(
        wf, times, page=page, root=root, needs_owner=teacher._page_requires_owner_read(page, wf, rec),
        text_repaired=teacher._changed_after_reading(rec), nothing_repaired=teacher._nothing_repaired(page, rec),
        approval_counts=teacher._approval_still_counts(page, owner, rec, root=root, base_ref=main))
    return faults


def compare(ref, number, root):
    head = git("rev-parse", ref).decode().strip()
    if number < 100:
        pages = [f"a1/lesson-{number:02}"]
        inputs = ["plans/a1-course", "site/src/data/a1/lessons", "site/public/audio/a1"]
    else:
        kind, folder, drafts = ("bio", "bio/entries", "bio-drafts") if number >= 14780 else ("hist", "history/lessons", "history-drafts")
        paths = git("diff", "--name-only", f"{main}...{ref}", "--", f"site/src/data/{folder}").decode()
        pages = sorted({f"{kind}/{slug}" for slug in re.findall(r"/([^/]+)/(?:entry|lesson)\.json$", paths, re.M)})
        inputs = [f"site/src/data/{folder}", f"plans/{drafts}", "site/src/data/language-checks", "site/src/data/source-checks"]
    assert pages, ref
    raw = git("archive", "--format=zip", "-0", head, "plans/workflow", "plans/teacher-reads", "site/page-versions",
              "docs/workflow/tutor.sha256", *inputs)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        archive.extractall(root)
    read = proof.Reader(lambda p: (root / p).read_bytes() if (root / p).is_file() else None)

    def get(endpoint):
        if endpoint.startswith("commits?"):
            path = endpoint.split("&path=")[1].split("&")[0]
            return [{"sha": git("log", "-1", "--format=%H", head, "--", path).decode().strip()}]
        if endpoint.startswith("contents/"):
            path, sha = endpoint[9:].split("?ref=")
            return {"content": base64.b64encode(blob(sha, path)).decode()}
        return comments.get(endpoint)

    for page in pages:
        faults = lesson(page, root, read)
        rec = read(f"plans/teacher-reads/{page}.json") or {}
        comments = {f"issues/comments/{url.split('-')[-1]}": comment(url) for url in rec.get("verdicts", {}).values()}
        rows = list(proof.prove(page, read, get, pr=(number, head), target_sha=head, public=base, review_data=([], "")))
        print(ref, page, "lesson", faults, "publisher", sorted({(s.step, s.reason) for s in rows if s.code}), flush=True)


base = proof.Reader(lambda p: blob(main, p))
with tempfile.TemporaryDirectory(dir=os.environ["LU_TASK_SCRATCH"]) as scratch:
    state = Path(scratch)
    (state / "tasks").mkdir()
    git_json = teacher._git_json_at_ref
    with (patch.object(proof, "batch_state_dir", return_value=state),
          patch.object(proof, "product_root", return_value=repo),
          patch.object(teacher, "_git_json_at_ref", lambda _, ref, p: git_json(repo, ref, p))):
        for ref, number in cases.items():
            compare(ref, number, state / ref)
PY
```

</details>

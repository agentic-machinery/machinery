# Page credits line

Version: 2 (2026-12-15; F7–F9 resolved in agentic-machinery/machinery#2336). Original design: Version 1 (2026-12-08), card agentic-machinery/machinery#2328.

Every published KubeDojo accepted page, Daily Dojo pack and A1 lesson shows one line that names the
models that wrote, revised and checked it. The line is generated from durable records. It never
names people, accounts, hosts or pools, and nobody types it by hand. This document defines the
record, its single writer, the backfill, the rendering, the Monitor read, the privacy rules and
how each site starts versioning its design. The census in section 10 measured what exists today.

## 1. Recommendation

Add one shared writer in machinery, `python -m lu_machinery.credits sync --repo <slug>`. It
appends one JSON line per contribution to an append-only file per page or pack, inside the
product repository, after the change has merged. The same run regenerates a small summary that
the site build reads. The writer only reads records that already exist:

- the verdict recorder's publications and the per-commit author attribution it already
  resolves;
- task records;
- KubeDojo source-acceptance receipts;
- A1 writer metadata and the A1 review findings database.

Backfill uses the same code path over history, plus one adapter per legacy record. When a record
is missing, the role stays unknown and the line says so.

The simpler options fail, as follows. This document rejects them with evidence and does not
adopt them.

| Option | Why it fails |
| --- | --- |
| S0. No new record: the site build reads today's records. | The Daily Dojo checker exists only in PR comments on GitHub (0 of 34 packs have an in-repository model record). A1 lesson reviews exist only in the machinery findings database. KubeDojo receipts name only the latest round. A static build cannot read any of these offline (section 10). |
| S1. The content PR carries its own credits rows. | Rows written before review cannot name the reviewer of record. Rows added after the APPROVE move the head, which voids the approval and CI (rules core P4, "a moved head voids approval and CI"). |
| S2 (chosen). One writer appends rows after merge and lands them in a batched credits PR. | Lag: a page is credited when the next sync lands. The line says so instead of hiding it (section 5.3). |

Two more options were rejected:

- **Credits carried in the squash commit message.** This depends on a repository merge setting
  that only the operator can change. Every site build would also need full Git history.
- **Credits fetched from the GitHub API at deploy time.** The deploy cannot see the A1 findings
  database, and the result is neither append-only nor reproducible offline.

## 2. Established practice adopted

| Source | What this design adopts |
| --- | --- |
| W3C PROV-O, Recommendation 2013-04-30 (<https://www.w3.org/TR/prov-o/>) | The record is an attribution of an entity (one page version) to an agent (a model) with a role, the PROV *qualified association / hadRole* pattern. Each later version is a revision of the earlier one, so one page's history is a chain of contributions, not one author field. |
| C2PA actions assertion and implementation guidance (<https://opensource.contentauthenticity.org/docs/manifest/assertions-actions>, <https://c2pa.org/specifications/specifications/2.2/guidance/Guidance.html>) | One entry per action (*created*, *edited*), each naming the software agent that did it. A creation action is mandatory, so a missing creator is stated, never implied. Writer and reviser rows map to created and edited. |
| CRediT, ANSI/NISO Z39.104-2022 (<https://credit.niso.org/contributor-roles-defined/>) | A fixed, small role vocabulary: "Writing – original draft" is the writer, "Writing – review & editing" is the reviser, and "Validation" is the reviewer and verifier. Roles are attributed per contributor, several per role allowed. |
| Wikipedia page history (<https://en.wikipedia.org/wiki/Help:Page_history>) | An append-only revision log per page, each revision attributed. Credits are derived from the log, never edited in place. |
| Starlight `lastUpdated` and Docusaurus `showLastUpdateAuthor` (<https://starlight.astro.build/reference/configuration/#lastupdated>, <https://docusaurus.io/docs/api/plugins/@docusaurus/plugin-content-docs>) | The footer line is generated at build time from committed data. This design does not adopt their source, Git author names: those name people, and the census shows commit trailers are not reliable model records (section 10.1). |

## 3. The record

### 3.1 Home and layout

- **Machinery** owns the schema, the derivation, the writer, the append-only check and the
  summary builder, in a new package `lu_machinery/credits/`. The roles come from machinery-owned
  records (verdicts, task records, findings database), and two products share them.
- **Each product** owns three things:
  - its surface map, `credits/surfaces.v1.json`;
  - the record files under `credits/`;
  - the rendering component.
- The product's `fleet_repos.yaml` row declares the surface map path in a new optional key,
  `credits_map`, the same pattern as `sources_server` and `admission_policy`. Machinery never
  embeds product paths (design charter rule 3); a row without the key has no credits, and sync
  refuses it with `credits_not_configured`.
- The surface map lists each surface with:
  - `surface` id (`kubedojo-page`, `daily-pack`, `a1-lesson`, `a1-v1-lesson`);
  - the Git path pattern of its page files;
  - the rule that turns a path into a page id;
  - `record_paths`: the other Git paths whose changes carry credit for existing pages, each
    with a named resolver that maps a change to the page ids it affects;
  - the record directory.

  For example, `src/content/docs/<id>.md` gives page id `<id>` in `credits/pages/`, and
  `src/data/daily/<id>.ts` gives `<id>` in `credits/daily/`. The A1 entries are:

  - `site/src/content/docs/a1/<slug>/<n>.mdx` gives `<slug>/<n>` in `credits/a1/`;
  - `site/src/content/docs/a1-v1/<slug>.mdx` gives `<slug>` in `credits/a1-v1/`.

  The record paths are:

  - KubeDojo: `docs/content-upgrade/page-reviews.json`, with resolver `kubedojo_ledger`. It
    affects every page whose ledger row changed. For example, PR 4504 recorded an acceptance
    while touching only this file.
  - KubeDojo: `docs/content-upgrade/rebinds/<page>.json`, with resolver `kubedojo_rebind`.
  - A1: `curriculum/l2-uk-en/evidence/a1/_state/<slug>/lesson-<n>.*`, with resolver
    `a1_lesson_state`.
  - Daily Dojo: none. A pack's only credit-bearing Git record is the pack file.
- One file per page or pack: `credits/<surface dir>/<page id>.jsonl`, UTF-8, one canonical JSON
  object per line, with sorted keys and no spaces. Canonical form makes duplicate detection a line
  comparison.

### 3.2 Row schema `page_credits.v1`

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | `"page_credits.v1"` | |
| `surface`, `page` | string | From the surface map. |
| `role` | `writer` · `reviser` · `reviewer` · `verifier` | `writer`: the author of the change that created the page file. `reviser`: the author of a later change to the page bytes, or a second author inside one change (takeover). `reviewer`: a recorded review-of-record round on a change. `verifier`: a content check bound to the page bytes (KubeDojo source verification or editorial review, A1 lesson review). |
| `model` | catalog id or `null` | Resolved by `canonical_model_id`. `null` only together with `unknown_reason`. |
| `family` | catalog family or `unknown` | From the catalog entry, never from free text. |
| `unknown_reason` | string, only when `model` is null | Typed: `not_recorded`, `model_not_in_catalog`, `identity_not_a_model`, `ambiguous_record` (the record names several models and nothing ties one of them to the page bytes). |
| `verdict` | string or null | For reviewer and verifier rows, as recorded: `APPROVED`, `CHANGES_REQUESTED`, `APPROVE`, `REVISE`, `REJECTED`, `SUPPORTED` and so on. |
| `round` | integer | Review or verification round within the change; `0` for writer and reviser rows. |
| `task` | string or null | The task id that did the work (`[a-z0-9._-]{1,120}`; anything else is refused). |
| `pr` | integer or null | |
| `commit` | 40-hex or null | The merged commit on the default branch. |
| `date` | `YYYY-MM-DD` | The merge date, or the record date for verifier rows. |
| `page_sha256` | 64-hex or null | The landed page bytes at `commit`. |
| `checked_head` | 40-hex, 64-hex or null | Reviewer and verifier rows only: the commit (40-hex Git SHA) or manifest (64-hex SHA-256 digest) the check saw (F7). |
| `checked_sha256` | 64-hex or null | Reviewer and verifier rows only: the page bytes that check saw. This is the page blob at `checked_head`, a KubeDojo receipt's `page_digest`, or an A1 manifest's lesson pin. When no record binds the bytes (as with archived A1 reviews or gone head objects), `checked_sha256` is `null` and `checked_unknown_reason` explains why (F8). |
| `checked_unknown_reason` | string, only when `role` is `reviewer` or `verifier` and `checked_sha256` is null | Typed reason for unknown checked bytes, kept separate from `unknown_reason` (which applies only when `model` is null, F8): `not_recorded`, `object_unavailable`, `manifest_unavailable`. |
| `evidence` | object | A typed reference, one of the kinds below. |

`evidence` is a typed, public-safe reference with one of four kinds:

- `{"kind": "git", "path": "<repository-relative path>", "commit": "<40-hex>"}` for receipts,
  writer metadata and archived dispatch metadata;
- `{"kind": "pr_comment", "url": "https://github.com/<owner>/<repo>/pull/<n>#issuecomment-<id>"}`;
- `{"kind": "verdict", "repository": "<owner/repo>", "pr": <n>, "head": "<40-hex>", "task": "<task id>"}`,
  for a publications-ledger row, keyed as the ledger keys it;
- `{"kind": "store", "store": "findings_db" | "task_record", "key": "<stable key>", "sha256": "<digest of the canonical record>"}`.

The `store` kind serves host-only records. A findings-database key is
`<level>/<review_id>/<attempt_id>`; a task-record key is the task id. The digest lets the Monitor
(section 7) show that a record still matches without naming where it lives. No reference holds a
host path, an account or a person.

Sample rows (the Daily Dojo pack `philosophy-design-module-1.2`, PR 4506). Round 1 requested
changes on bytes that differ from the landed pack; round 2 approved the landed bytes, so only
round 2 counts as a checker of the current version (section 5.1).

```json
{"checked_head":"540c779e74376beab710937fee28e7a1192a7430","checked_sha256":"751f780869e0d0a8d2071874a242ae8e4834dcb8f78985e34491aabb41c0ddd3","commit":"3d6a275b460e17422b551ce8874d62961ead8476","date":"2026-12-08","evidence":{"head":"540c779e74376beab710937fee28e7a1192a7430","kind":"verdict","pr":4506,"repository":"kube-dojo/kube-dojo.github.io","task":"turn-kd-36-ledgerpack-rv4506-r1"},"family":"google","model":"gemini-4-neon","page":"philosophy-design-module-1.2","page_sha256":"adab387904ed7ae9e21e096b828cc1200014b9bbb9959f563bb79fc117b96a07","pr":4506,"role":"reviewer","round":1,"schema":"page_credits.v1","surface":"daily-pack","task":"turn-kd-36-ledgerpack-rv4506-r1","verdict":"CHANGES_REQUESTED"}
{"checked_head":"9d9cc276d6cd0049acb2bc19e483720e2ebae5f3","checked_sha256":"adab387904ed7ae9e21e096b828cc1200014b9bbb9959f563bb79fc117b96a07","commit":"3d6a275b460e17422b551ce8874d62961ead8476","date":"2026-12-08","evidence":{"head":"9d9cc276d6cd0049acb2bc19e483720e2ebae5f3","kind":"verdict","pr":4506,"repository":"kube-dojo/kube-dojo.github.io","task":"turn-kd-36-ledgerpack-rv4506-r2"},"family":"google","model":"gemini-4-neon","page":"philosophy-design-module-1.2","page_sha256":"adab387904ed7ae9e21e096b828cc1200014b9bbb9959f563bb79fc117b96a07","pr":4506,"role":"reviewer","round":2,"schema":"page_credits.v1","surface":"daily-pack","task":"turn-kd-36-ledgerpack-rv4506-r2","verdict":"APPROVED"}
```

The values come from:

- the repository at kube-dojo `main` 435cace88a52 (merge commit and landed digest);
- the recorder's PR comments (heads, verdicts, models, task ids);
- the pack file at each reviewed head, read through the GitHub contents API.

### 3.3 Rules

- **Append-only.** A credits file changes only by appending lines. Two exceptions, each allowed only
  when the page file is renamed or deleted in the same change: a `git mv` of the credits file to
  the new page id, and deletion of the credits file. The product CI runs
  `python -m lu_machinery.credits check --base <sha> --head <sha>`, which refuses any other edit
  with `credits_rewritten`, `credits_reordered` or `credits_orphaned`.
- **Idempotent.** Sync derives rows, canonicalises them and skips any line already present. Running
  it twice appends nothing.
- **Fail closed.** These are refused, never written:
  - a row with a field outside the schema;
  - a model string that is not a catalog id;
  - a family not in `lu_machinery.model_families`;
  - an evidence reference of an unknown kind;
  - a `git` path outside the repository;
  - a `store` reference with a store name outside the two listed.

  A known contribution whose model cannot be resolved gets a row with `model: null` and a typed
  `unknown_reason`. It is never dropped, and its model is never guessed.

## 4. The writer

`python -m lu_machinery.credits sync --repo <slug> [--since <commit>] [--dry-run]` reads the
surface map and finds the newest `commit` already recorded for that repository. It then walks the
first-parent merged commits after it that touch a page path or a record path. Each record-path
change is mapped to its pages by that path's resolver. Without records, it walks from the start
of history (the backfill, section 6).

Two sources live outside Git and change without any commit:

- the A1 findings database;
- the publications ledger, which can gain a late import after a failed publication.

Sync walks these by their own watermark: the database's `attempts.seq` and the ledger's line
offset. Watermarks are host-local sync state stored outside the product repository (under
`batch_state/credits/<repo>.watermarks.json`, never in `credits/summary.json`, F9) so that
`credits/summary.json` remains a pure, offline-recomputable projection of the committed row files.
Each new off-Git record maps to its pages through the manifest pin or the PR it names.

For each merged PR or new record and each page it affects, sync derives:

1. **Writer or reviser rows.** Authors come from the verdict recorder's existing per-commit
   attribution: `X-Agent` trailers resolved through task records, as
   `record_cf_verdict._attribute_commit_authors` does today. The shared-writer card exposes that
   attribution as a public function instead of copying it.

   Attribution is per commit of the PR. The author of the commit that adds the page file is the
   writer. Authors of the PR's commits that change the page afterwards are revisers. A commit that
   declares several `X-Agent` authors, which the recorder accepts, ties none of them to the page
   bytes. If that commit adds the page, the writer row gets `model: null` with
   `ambiguous_record`; if it changes the page, each declared author is a reviser.
2. **Reviewer rows.** One row per recorded verdict round on the PR. The source is the publications
   ledger written by `record_cf_verdict.py`. The ledger row has head, PR, verdict and task id, but
   no model fields today, so the recorder gains `reviewer_model`, `reviewer_family` and
   `author_models` on new rows (an additive change). Older rounds are read from the recorder's own
   "Cross-family review" PR comment (evidence kind `pr_comment`).

   Each row records the verdict's head as `checked_head`, and the page blob at that head as
   `checked_sha256`. Intermediate heads stay readable through `refs/pull/<n>/head` and the GitHub
   contents API. When the head's objects are gone, `checked_sha256` is `null` with
   `checked_unknown_reason: not_recorded`, and the row never counts as a check of the current version.
3. **Verifier rows,** per surface:
   - KubeDojo pages: from the page's row in `docs/content-upgrade/page-reviews.json` at the merged
     commit: `source_acceptance.verifier` and `source_acceptance.editorial.reviewer`. Their
     `identity` must be a catalog id. `checked_sha256` is the receipt's `page_digest`.
   - A1 lessons: from the A1 findings database (`lu_machinery.review.findings_db`, table
     `attempts`, kind `lesson`): one row per attempt, with `reviewer_model` and `verdict`.
     `checked_head` is the attempt's `manifest_sha256`, and `checked_sha256` is that manifest's
     lesson pin (`inputs.lesson.sha256`).
   - A1 writer rows come from the committed `lesson-<n>.writer.yaml` (`model`, `task_id`), which
     the fresh build already writes and does not ignore.

The same run rewrites `credits/summary.json` (section 5.1). It then opens one PR per repository
through the publisher, with title `chore(credits): record contributions through <short sha>`.

The review tier comes from the path classifier, `lu_machinery.review.tiers`, never from this
document. Today `credits/**` takes the Medium default in both products (`python -m
lu_machinery.review.tiers --rows-file` prints tier `medium` for `credits/summary.json` against
both repositories), so each credits PR needs one cross-family review. The stream driver of each
site runs sync as a `routine_mechanical` dispatch after landings, at most once a day. A run with
nothing new opens nothing.

## 5. Rendering

### 5.1 Summary

Sync regenerates `credits/summary.json`, keyed by surface and page. The sites only render it, and
the reduction lives once, in machinery:

```json
{"schema": "page_credits_summary.v1",
 "pages": {"daily-pack/ztt-module-0.1": {"writer": "gpt-6.2-sol", "revisers": ["claude-opus-5-5"],
   "checkers": ["gpt-6.2-sol"], "incomplete": false, "page_sha256": "<hex>"}}}
```

This is the census result for `ztt-module-0.1`:

- PR 4135 created the pack. `gpt-6.2-sol` wrote it, and `claude-opus-5-5` approved it.
- PR 4308 revised it. `claude-opus-5-5` wrote the revision, and `gpt-6.2-sol` approved the
  landed bytes.

So only `gpt-6.2-sol` is a checker of the current version. The approval from PR 4135 checked
the earlier bytes.

The reduction works as follows:

- **writer:** the model of the writer row, or `null`. A creation whose record names several
  models with nothing tying one to the page bytes gets a `model: null` row with
  `ambiguous_record`, never the earliest or the latest of them.
- **revisers:** distinct reviser models in first-appearance order.
- **checkers:** distinct models of reviewer rows with an approving verdict and verifier rows with a
  passing verdict, whose `checked_sha256` equals the current `page_sha256`, in first-appearance
  order. Checks of earlier or unknown bytes stay in the rows and the Monitor, but are not shown as
  "Checked by".
- **incomplete:** true when any row has `model: null`, or when a merged change to the page has no
  resolvable author.
- **page_sha256:** the landed bytes of the newest page change.

The product CI runs `python -m lu_machinery.credits check`, which also recomputes the summary
from the row files and refuses a mismatch (`summary_stale`).

### 5.2 Text

The line uses catalog ids exactly as recorded (`claude-opus-5-5`), with no display-name table, so
there is no second source of truth. The English templates are:

- **Writer known:** "Written by W. Revised by R1, R2. Checked by C1, C2."
- **Writer not recorded:** "Original version: author not recorded. Revised by R1. Checked by C1, C2."
- **No reviser rows:** the "Revised by" clause is omitted.
- **No checker of the current version:** "This version is not yet checked." This cannot happen
  on an accepted KubeDojo page, whose receipt binds the current digest, or on a registered pack.
  It does happen on 3 of the 55 `/a1-v1/` pages (section 10).
- **`incomplete`:** the line ends with "Some contributions are not recorded."

Ukrainian chrome strings (KubeDojo `/uk/`, Learn Ukrainian chrome locales) are authored and
reviewed in the site cards under the Ukrainian authoring and review rules. This document fixes
no Ukrainian wording.

### 5.3 Staleness

At build time the component hashes the page's source bytes. When the hash differs from the
summary's `page_sha256`, the component appends "Latest changes not yet credited." This happens
when a change landed after the last sync. The lag is stated, never hidden.

### 5.4 Placement

| Site | Where |
| --- | --- |
| KubeDojo lesson pages | A `CreditsLine.astro` component rendered from the Starlight `Footer` override `src/components/Footer.astro`, only for pages that have a summary entry. |
| Daily Dojo packs | The same component at the end of `src/components/daily/DailyPackView.astro`. Credits are chrome, not pack data, so pack-spec rule V4 (no meta-commentary in learner-visible units) is untouched. |
| A1 lessons | The footer of `site/src/layouts/CourseLayout.astro`, for `a1/<slug>/<n>` and `a1-v1/<slug>` pages, with strings through `ChromeText`. |

## 6. Backfill

Backfill is `sync` from the start of history, plus one read-only adapter per legacy record. An
adapter writes rows only with its own typed evidence reference (section 3.2). It never reads
commit author names or `Co-Authored-By` trailers.

| Surface | Adapter and rule | Expected result (section 10) |
| --- | --- | --- |
| KubeDojo pages | Each historical revision of the page's ledger row (`git log -p` of `page-reviews.json`) gives `source_acceptance.author` as a reviser and `verifier` and `editorial.reviewer` as verifiers, for that round, with `checked_sha256` set to that revision's `page_digest`. PR review comments give reviewer and author rows, and they exist on 40 of the 42 pages' PRs. Pages created before task records existed get no writer row. | Reviser named on 42 of 42 accepted pages, and checker of the current version on 42 of 42; writer on 0 of 42 ("Original version: author not recorded"). |
| Daily Dojo packs | PR comments of the PR that added the current pack file (writer) and of every later PR (revisers, reviewers). | Writer, reviser (when revised) and checker of the current version on 34 of 34 packs. |
| A1 rebuild lessons | None needed: lessons are not on `main` yet. The first landing is credited by the normal sync from `lesson-<n>.writer.yaml`, the findings database and the PR verdicts. | 0 lessons today; 42 lessons locked in 9 module plans. |
| A1 previous edition (`/a1-v1/`) | `archived_dispatch`: the 2026-04-08 archive under `curriculum/l2-uk-en/_archive/a1-backup-2026-04-08/orchestration/<slug>/dispatch/*-meta.json`. Rows are written as follows:<br>• Successful `write` phases give the writer only when every successful write for the slug is by one model. The metadata names no output digest, so several models give `ambiguous_record`.<br>• `write-fix` and `section-rewrite` give revisers.<br>• `review` gives verifiers with `checked_sha256: null` and `checked_unknown_reason: not_recorded`. They checked an archived draft, not the published bytes, so they never show as "Checked by".<br>• Later PR comments give revisers and reviewers.<br>• PRs with no recorded verdict set `incomplete`. | Writer on 51 of 55 once the catalog resolves `claude-opus-4-6` (0 today), and `ambiguous_record` on 4. Reviser after the archive on 52 of 55. Checker of the current version on 52 of 55. Every page is `incomplete`. |

## 7. Monitor read

The Monitor gains one read-only route, `GET /api/credits?repo=<slug>[&page=<surface>/<id>]`. It
reads `credits/summary.json` and the row files from the product's primary checkout, through the
`credits_map` key. Without `page`, the route returns the per-surface counts of section 10 as live
gauges:

- total pages;
- writer, reviser and checker named;
- `incomplete`;
- stale against the checkout.

With `page`, it returns that page's rows. For each `store` reference it adds `present` (the
record exists and its canonical digest matches) and the record's public fields (model, verdict,
task, time), never its storage location. The route never writes, and returns
`credits_not_configured` for a repository without the key. Adding the route also adds its entry
to the Monitor's existing route OPSEC snapshot, as every new served route does.

## 8. Privacy

- Rows hold only the fields in section 3.2. Model and family come from the catalog. A task id must
  match the task-id pattern. Evidence is one of the four typed references: a repository path, a
  GitHub PR comment URL, a verdict key, or a logical store key with a digest. None of them names
  a storage location.
- The writer never reads Git author or committer names, GitHub logins, `Co-Authored-By` trailers,
  account, pool, effort, harness or host fields. A forbidden field or a non-catalog model string is
  refused before writing, never redacted after.
- Rendered text holds model ids and fixed words only.

## 9. Design versioning (starts with this change on both sites)

Each site gets a versioned design document and tokens in Git. Screenshots exist only as
automated visual-regression baselines inside the site's existing browser tests.

| Site | Start | Baseline |
| --- | --- | --- |
| KubeDojo | New `docs/design/site-design.md` at `Version: 1` with a changelog, and new `src/styles/tokens.css` with CSS custom properties. The colours `Footer.astro` hard-codes today move to tokens, and the credits line uses them. | The existing headless-Chrome walkthrough `tests/daily-e2e.mjs` captures the credits region of one accepted lesson and one pack at a fixed viewport, and compares it with committed PNG baselines under `tests/visual-baselines/`. |
| Learn Ukrainian | New `docs/design/site-design.md` at `Version: 1`, adopting `docs/best-practices/dual-mode-design-tokens.md` as its token table (defined in `site/src/styles/course.css` and `site/src/css/custom.css`). The credits line uses `--lu-text-muted`. | The Playwright suite in `site/e2e/` gains `toHaveScreenshot` checks of one A1 lesson footer, in light and dark mode. |

On both sites, a change that alters a baseline image must raise the design document's version
and add a changelog line, and a test enforces this. Baselines are generated on the CI runner image
and updated only in a reviewed PR.

## 10. Census of today's records

Measured on 2026-12-08 at kube-dojo `main` 435cace88a52 and learn-ukrainian `main` 3ffff6003539,
both read-only. A role counts as nameable only when its record field resolves to one catalog id
through `canonical_model_id`. Free text, task ids and family-only names do not count.

Two checker columns are reported:

- **Checker, current version:** an approving final record on the newest merged PR that changed
  the page (that PR produced the current bytes), or a KubeDojo receipt whose `page_digest`
  equals the current page bytes. This is true of all 42 receipts.
- **Checker, any version:** includes checks of earlier bytes.

| Surface | Denominator | Writer named | Reviser named | Checker, current version | Checker, any version | Record source |
| --- | --- | --- | --- | --- | --- | --- |
| KubeDojo accepted pages | 42 (EN `acceptance_recorded`; UK has 0) | 0 | 42 | 42 | 42 | Receipts: `source_acceptance.author` (38 of 42 resolve), `verifier` (41 of 42) and editorial reviewer (6 of 42). PR review comments alone: reviser 40, checker 40. |
| Daily Dojo packs | 34 registered in `src/data/daily/registry.ts` | 34 | 20 of the 20 changed after creation | 34 | 34 | PR review comments only. Nothing in the repository names a model. |
| A1 lessons, rebuild (`/a1/`) | 0 built on `main` | – | – | – | – | 42 lessons in `lessons.lock.yaml` of 9 promoted module plans; 0 `lesson-<n>.writer.yaml` on `main`. Host store, outside Git: the A1 findings database holds lesson-review attempts for 8 lessons, 6 approved. |
| A1 lessons, previous edition (`/a1-v1/`) | 55 published | 0 (51 single-model but unresolvable; 4 with several models) | 52 | 52 | 55 (53 resolvable; archived checks of drafts) | Archived build dispatch metadata, plus PR review comments after 2026-04-08. Every page also had at least one change without a recorded verdict. |

Sample record per surface:

- **KubeDojo:** in `docs/content-upgrade/page-reviews.json`, page
  `ai-history/ch-10-the-imitation-game.md` records:

  ```yaml
  source_acceptance.author: {identity: gpt-6.2-sol, family: openai}
  source_acceptance.verifier: {identity: gemini-4-neon-high, family: google}
  ```
- **Daily Dojo:** PR 4506, comment "### Cross-family review":

  ```yaml
  head: 9d9cc276d6cd
  VERDICT: APPROVED
  Reviewer model: gemini-4-neon-high
  Authored by: claude-opus-5-5
  Task id: turn-kd-36-ledgerpack-rv4506-r2
  ```
- **A1 rebuild:**
  - `curriculum/l2-uk-en/evidence/a1/_state/who-am-i/plan-review.cto-87f6-a1clean7-who-am-i-a5.yaml`
    has `reviewer: {resolved_model: claude-opus-5-5, family: anthropic}` (a plan review).
  - A build branch's `lesson-<n>.writer.yaml` has `model: gpt-6.2-sol`, `task_id: …`.
  - Findings database `attempts` rows hold `reviewer_model`, `verdict`, `task_id` and
    `writer_family` (family only).
- **A1 previous edition:** `curriculum/l2-uk-en/_archive/a1-backup-2026-04-08/orchestration/who-am-i/dispatch/02-write-20260329-230935-meta.json`
  has `{"phase": "write", "agent": "claude-tools (claude-opus-4-6)", "ok": true}`.

### 10.1 Findings the census turned up

- **Commit trailers are not a writer record.** For the 42 accepted KubeDojo pages, the commit
  that first added each page (following renames) carries:
  - `Co-Authored-By: Claude` (family only) on 21;
  - `Claude Opus 4.6` on 20;
  - nothing on 1.

  Rename following is a similarity heuristic, and the adding commits are bulk imports. CKA 2.1
  resolves to a 2025-12-02 commit with `--follow`, but to a 2026-03-25 site scaffold commit
  without it. The writer stays "not recorded".
- **KubeDojo receipt identities are free text in some rows:**
  - 4 `author.identity` values, for example `"Anthropic/Claude Code claude-opus-5-5; turn-kd-35-kbhub"`;
  - 1 `verifier.identity`;
  - 9 of the 15 recorded `editorial.reviewer.identity` values: 7 are bare task ids and 2 are
    free text.

  Section 10.2 prints the editorial values. The receipt builder should refuse a non-catalog
  identity on new receipts. Old receipts stay as
  they are, because rewriting them re-stamps accepted pages.
- **Legacy model ids the catalog cannot resolve:** `claude-opus-4-6`, which appears as a
  successful writer on all 55 `/a1-v1/` pages and is the only one on 51, and
  `gemini-3-flash-preview`. Resolving them needs retired catalog aliases,
  which is a model-catalog change under `model-assignment.md`. Until then the rows record
  `model_not_in_catalog`.
- **The verdict ledger lacks model fields.** `publications.jsonl` rows carry head, PR, verdict and
  task id. The models appear only in the PR comment, hence the recorder change in section 4.

### 10.2 Commands

Each command runs read-only against a clone at the stated revision.

```sh
# KubeDojo accepted pages (needs a clone with history: without it the landed-rebind check
# denies 4 and prints 38). Run inside the clone with the kube-dojo project interpreter:
git checkout --detach 435cace88a52
python -I -B -c 'import json, sys; from pathlib import Path; sys.path.insert(0, "scripts")
from quality.content_coverage import build_coverage
c = build_coverage(Path("."))
print(json.dumps(sorted(p["path"] for p in c["pages"] if p["acceptance_recorded"])))' > accepted.json
# -> 42 paths

# KubeDojo editorial reviewer identities on accepted pages (machinery interpreter; prints 15 6
# and the 9 values that do not resolve)
git show 435cace88a52:docs/content-upgrade/page-reviews.json | python -I -c '
import json, sys
from lu_machinery.review.model_catalog import canonical_model_id
accepted = set(json.load(open("accepted.json")))
rows = [p for p in json.load(sys.stdin)["pages"] if p["path"] in accepted]
ids = [((p["source_acceptance"].get("editorial") or {}).get("reviewer") or {}).get("identity") for p in rows]
ids = [i for i in ids if i]
print(len(ids), sum(bool(canonical_model_id(i)) for i in ids))
print([i for i in ids if not canonical_model_id(i)])'

# CKA 2.1: the adding commit with and without rename following (-> 72c4d21d0 2025-12-02, 800195225 2026-03-25)
P=src/content/docs/k8s/cka/part2-workloads-scheduling/module-2.1-pods.md
git log --follow --diff-filter=A --format='%h %cs' 435cace88a52 -- "$P" | tail -1
git log --diff-filter=A --format='%h %cs' 435cace88a52 -- "$P" | tail -1

# Daily Dojo registered packs
git show 435cace88a52:src/data/daily/registry.ts | grep -c '^export {'            # -> 34

# A1 rebuild lessons built on main, and locked lessons
git ls-tree -r --name-only 3ffff6003539 | grep -cE '^site/src/content/docs/a1/[^/]+/[0-9]+\.mdx$'  # -> 0
for f in $(git ls-tree -r --name-only 3ffff6003539 | grep -E 'evidence/a1/_state/[^/]+/lessons\.lock\.yaml$'); do
  git show 3ffff6003539:$f | grep -c '^- entry_sha256:'; done | awk '{s += $1} END {print s}'  # -> 42

# A1 findings database (host state, machinery interpreter; read-only)
python -I - <<'EOF'   # -> 8 6
import sqlite3
from lu_machinery.review.findings_db import db_path
c = sqlite3.connect(f"file:{db_path('a1')}?mode=ro", uri=True)
q = "select count(distinct slug || '/' || lesson_n) from attempts where kind = 'lesson'"
print(c.execute(q).fetchone()[0], c.execute(q + " and verdict = 'APPROVE'").fetchone()[0])
EOF
```

The nameable counts, the PR-only subtotals and the trailer tally come from the census script in
the appendix, run with the machinery interpreter. `--as-of` ignores review comments created after
the census time, so the dated numbers stay reproducible:

```sh
python -I credits_census.py --kd <kube-dojo clone> --kd-rev 435cace88a528953ce5750b27851d5ac788f807c \
  --kd-accepted accepted.json --lu <learn-ukrainian clone> \
  --lu-rev 3ffff600353904c16abc77dee6cbc4b94e03223a --as-of 2026-12-08T16:00:00Z --cache <empty dir>
```

Its output:

```text
{"surface": "kubedojo_accepted_pages", "total": 42, "receipt_reviser": 38, "receipt_verifier": 41, "receipt_editorial": 6, "pr_only_reviser": 40, "pr_only_checker": 40, "reviser": 42, "checker_any_version": 42, "checker_current_version": 42, "writer": 0, "first_add_trailer:NONE": 1, "first_add_trailer:Claude": 21, "first_add_trailer:Claude Opus 4.6 (1M context)": 20}
{"surface": "daily_dojo_packs", "total": 34, "writer": 34, "changed_after_add": 20, "reviser_when_changed": 20, "checker_any_version": 34, "checker_current_version": 34}
{"surface": "a1_rebuild_lessons_built_on_main", "total": 0, "modules_with_lessons_lock": 9, "lessons_locked": 42, "writer_meta_on_main": 0}
{"surface": "a1_v1_published_lessons", "total": 55, "archived_writer_one_model": 51, "archived_writer_several_models": 4, "archived_writer_catalog_resolvable": 0, "archived_checker": 55, "archived_checker_catalog_resolvable": 53, "reviser_post_archive": 52, "checker_post_archive": 52, "checker_current_version": 52, "has_unrecorded_pr": 55}
```

## 11. Failure modes

| Failure | Behaviour |
| --- | --- |
| A record is missing or unreadable (task record archived away, findings database absent) | No row is written for the source, and the page gets `incomplete`. A run whose configured source cannot be opened exits non-zero with `source_unavailable: <class>` and appends nothing for that PR. |
| A model string is not a catalog id | The row is written with `model: null` and `unknown_reason`. |
| A creation record names several models and nothing ties one to the page bytes | The writer row is written with `model: null` and `ambiguous_record`. |
| A credit-bearing change touches only a record path, such as a KubeDojo acceptance recorded in `page-reviews.json` alone (PR 4504) | The record path's resolver maps the change to its pages, and sync derives their rows. |
| A review saw bytes other than the landed ones, or bytes no record binds | The row keeps its `checked_sha256`, or `null`, and is not shown as "Checked by" for the current version. |
| A credits PR is still open when the next sync runs | Sync refuses with `credits_pr_open`; one credits PR per repository at a time. |
| A page is renamed | The credits file moves with it in the same change. `check` refuses an orphaned credits file. |
| A bulk mechanical change touches many pages | Its author is credited as a reviser on each page it changed. This is honest, and distinct models keep the line short. |

## 12. Design charter

- **Rule 1 (settings, not constants):** product paths come from the product's surface map, which
  the `credits_map` settings key declares.
- **Rule 2 (tests own their data):** the writer's tests use fixture repositories and a fixture
  findings database.
- **Rule 3 (clean boundaries):** machinery reads product files only through the declared map, and
  the products call machinery only through `python -m lu_machinery.credits`.
- **Rule 4 (runs on a clean machine):** site builds read committed files only.
- **Rule 6 (delete before adding):** one reduction in machinery instead of two TypeScript copies.
  No display-name table, no new store; the verdict ledger gains three fields.
- **Rule 7 (fail closed and say why):** typed refusals throughout.

## 13. Implementation cards (proposed, not filed)

1. **Shared credits writer (machinery).**
   - **Outcome:** `python -m lu_machinery.credits sync|check` writes and verifies `page_credits.v1`
     rows and the summary for a configured repository.
   - **Scope:**
     - the package and its CLI;
     - `fleet_repos.yaml` `credits_map`;
     - recorder fields `reviewer_model`, `reviewer_family` and `author_models` on new publications;
     - a public author-attribution function;
     - the Monitor route `/api/credits`.
   - **Acceptance criteria:**
     - sync on fixture repositories derives writer, reviser, reviewer and verifier rows, and a
       second run appends nothing;
     - a change that touches only a record path (a receipt-only acceptance) yields the affected
       pages' rows;
     - a new findings-database attempt with no commit yields its rows through the off-Git
       watermark;
     - each reviewer and verifier row carries `checked_head` and `checked_sha256`, and the summary
       counts as checkers of the current version only rows whose `checked_sha256` matches it;
     - several candidate writers give `ambiguous_record`;
     - every evidence reference is one of the four typed kinds, and a `store` reference resolves
       in the Monitor without a storage location;
     - `check` refuses a rewritten, reordered or orphaned file and a stale summary;
     - a non-catalog model gives `model: null` plus a reason;
     - a forbidden field is refused;
     - the Monitor route serves the counts and refuses an unconfigured repository.
   - **Owned paths:**
     - `lu_machinery/credits/**`;
     - `lu_machinery/config/fleet_repos.yaml`;
     - `lu_machinery/review/record_cf_verdict.py`;
     - the Monitor credits router;
     - their tests.
   - **Decision needed first:** whether to add retired catalog aliases for `claude-opus-4-6` and
     `gemini-3-flash-preview` (`model-assignment.md` approval).
2. **KubeDojo credits line, backfill and design v1.**
   - **Outcome:** every accepted page and registered pack shows the credits line.
   - **Scope:**
     - `credits/surfaces.v1.json`;
     - the backfill sync PR, reviewed at the tier the path classifier prints (Medium today);
     - `CreditsLine.astro` in `Footer.astro` and `DailyPackView.astro`;
     - `docs/design/site-design.md` v1 and `src/styles/tokens.css`;
     - visual baselines in `tests/daily-e2e.mjs`;
     - catalog-id validation of new receipt identities in `scripts/quality`;
     - the product CI step running `lu_machinery.credits check`.
   - **Acceptance criteria:**
     - 42 of 42 accepted pages and 34 of 34 packs render a line matching section 10, including a
       current-version checker;
     - the original pages read "Original version: author not recorded";
     - the baseline test fails on a changed credits region unless the design version rises;
     - `check` runs in CI.
   - **Owned paths:** the files above.
3. **Learn Ukrainian A1 credits line, backfill and design v1.**
   - **Outcome:** every `/a1-v1/` page and every landed `/a1/` lesson shows the credits line.
   - **Scope:**
     - `credits/surfaces.v1.json`;
     - the `/a1-v1/` backfill (archived dispatch adapter);
     - the `CourseLayout.astro` footer line with `ChromeText` keys, whose Ukrainian strings go
       through the Ukrainian authoring and review rules;
     - `docs/design/site-design.md` v1;
     - Playwright `toHaveScreenshot` baselines;
     - confirming the fresh build commits `lesson-<n>.writer.yaml` with each lesson;
     - the CI `check` step.
   - **Acceptance criteria:**
     - 55 of 55 `/a1-v1/` pages render a line, ending "Some contributions are not recorded." where
       `incomplete`;
     - the 4 pages with several archived writers read "Original version: author not recorded";
     - the 3 pages with no current-version checker read "This version is not yet checked.";
     - the first landed `/a1/` lesson is credited with writer, lesson reviewers and the reviewer
       of record;
     - the light and dark baselines are enforced.
   - **Owned paths:** the files above.

## Appendix: census script

`credits_census.py`, run as shown in section 10.2. It only reads Git objects and GitHub PR comments.

```python
"""Credits census: which durable record names the writer, revisers and checkers of each page.

Run with an interpreter that imports lu_machinery, from any directory:
  python -I credits_census.py --kd <kube-dojo clone> --kd-rev <sha> --kd-accepted <accepted.json>
      --lu <learn-ukrainian clone> --lu-rev <sha> --as-of <ISO-8601 UTC> --cache <empty dir>
<accepted.json> is the JSON list printed by step 1 (the KubeDojo coverage builder).
A role is nameable only when its record field resolves to one catalog model id
(lu_machinery.review.model_catalog.canonical_model_id); free text and task ids do not count.
Review comments created after --as-of are ignored, so a dated census stays reproducible.
A checker of the current version is an APPROVED final record on the newest merged PR that changed
the page (that PR produced the current bytes), or, for KubeDojo, a receipt bound to the current
page digest.
"""

import argparse
import collections
import json
import re
import subprocess
import time
from pathlib import Path

from lu_machinery.review.model_catalog import canonical_model_id

KD_REPO = "kube-dojo/kube-dojo.github.io"
LU_REPO = "learn-ukrainian/learn-ukrainian.github.io"
PR_SUFFIX = re.compile(r"\(#(\d+)\)$")
AS_OF = None
FIELDS = {"verdict": r"^VERDICT: (\S+)", "reviewer": r"^Reviewer model: (\S+)", "author": r"^Authored by: (\S+)"}


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def review_records(repo, pr, cache):
    """Parsed '### Cross-family review' comments the verdict recorder posted on one PR."""
    path = Path(cache) / f"{repo.replace('/', '_')}-{pr}.jsonl"
    if not path.exists():
        for _attempt in range(6):  # bounded: the GitHub relay may answer a short secondary-rate hold
            proc = subprocess.run(
                ["gh", "api", "--paginate", f"repos/{repo}/issues/{pr}/comments",
                 "--jq", '.[] | select(.body | startswith("### Cross-family review")) | [.created_at, .body] | @json'],
                capture_output=True, text=True)
            if proc.returncode == 0:
                break
            hold = re.search(r'"reset_at": (\d+)', proc.stdout + proc.stderr)
            if not hold:
                proc.check_returncode()
            time.sleep(min(max(int(hold.group(1)) - time.time() + 2, 1), 120))
        else:
            proc.check_returncode()
        path.write_text(proc.stdout)
        time.sleep(0.5)
    bodies = [body for created, body in map(json.loads, filter(None, path.read_text().splitlines()))
              if created <= AS_OF]
    head = [b.split("<details>", 1)[0] for b in bodies]
    return [{k: (m.group(1) if (m := re.search(p, h, re.M)) else None) for k, p in FIELDS.items()} for h in head]


def pr_history(repo, rev, path, since=None):
    """(PR number or None) for every first-parent commit touching path, newest first."""
    args = ["log", "--first-parent", "--format=%s", rev]
    if since:
        args.insert(1, f"--since={since}")
    subjects = git(repo, *args, "--", path).splitlines()
    return [(m.group(1) if (m := PR_SUFFIX.search(s)) else None) for s in subjects]


def final_approved(records, key="reviewer"):
    """The model of the PR's last recorded round when it is an approval (the approved final head)."""
    return {canonical_model_id(records[-1][key])} - {None} if records and records[-1]["verdict"] == "APPROVED" else set()


def first_add_trailer(repo, rev, path):
    """Co-Authored-By names on the commit that first added path, following renames (a heuristic)."""
    commit = git(repo, "log", "--follow", "--diff-filter=A", "--format=%H", rev, "--", path).split()[-1]
    names = re.findall(r"(?mi)^co-authored-by: *([^<\n]*?) *<", git(repo, "show", "-s", "--format=%B", commit))
    return ";".join(names) or "NONE"


def models(records, key, approved_only=False):
    return {canonical_model_id(r[key]) for r in records if not approved_only or r["verdict"] == "APPROVED"} - {None}


def kubedojo_pages(a):
    accepted = json.loads(Path(a.kd_accepted).read_text())
    ledger = json.loads(git(a.kd, "show", f"{a.kd_rev}:docs/content-upgrade/page-reviews.json"))
    rows = {p["path"]: p for p in ledger["pages"]} if isinstance(ledger["pages"], list) else ledger["pages"]
    c = collections.Counter()
    for path in accepted:
        sa = rows[path]["source_acceptance"]
        history = pr_history(a.kd, a.kd_rev, f"src/content/docs/{path}")
        recs = [r for pr in history if pr for r in review_records(KD_REPO, pr, a.cache)]
        newest = review_records(KD_REPO, history[0], a.cache) if history[0] else []
        receipt_reviser = canonical_model_id((sa.get("author") or {}).get("identity"))
        receipt_checkers = {canonical_model_id((sa.get("verifier") or {}).get("identity")),
                            canonical_model_id(((sa.get("editorial") or {}).get("reviewer") or {}).get("identity"))} - {None}
        revisers = models(recs, "author") | ({receipt_reviser} - {None})
        checkers = models(recs, "reviewer", approved_only=True) | receipt_checkers
        c["receipt_reviser"] += bool(receipt_reviser)
        c["receipt_verifier"] += bool(canonical_model_id((sa.get("verifier") or {}).get("identity")))
        c["receipt_editorial"] += bool(canonical_model_id(((sa.get("editorial") or {}).get("reviewer") or {}).get("identity")))
        c["pr_only_reviser"] += bool(models(recs, "author"))
        c["pr_only_checker"] += bool(models(recs, "reviewer", approved_only=True))
        c["reviser"] += bool(revisers)
        c["checker_any_version"] += bool(checkers)
        c["checker_current_version"] += bool(receipt_checkers or final_approved(newest))
        c["writer"] += 0  # no task, receipt or review record names the original writer (see the census notes)
        c["first_add_trailer:" + first_add_trailer(a.kd, a.kd_rev, f"src/content/docs/{path}")] += 1
    return len(accepted), dict(c)


def daily_packs(a):
    registry = git(a.kd, "show", f"{a.kd_rev}:src/data/daily/registry.ts")
    packs = re.findall(r"^export \{ \w+ \} from '\./([^']+)';", registry, re.M)
    c = collections.Counter()
    for pack in packs:
        path = f"src/data/daily/{pack}.ts"
        added = git(a.kd, "log", "--diff-filter=A", "--format=%H", "-1", a.kd_rev, "--", path).strip()
        prs = [pr for pr in pr_history(a.kd, f"{added}^..{a.kd_rev}", path) if pr]
        writer = models(review_records(KD_REPO, prs[-1], a.cache), "author")
        later = [r for pr in prs[:-1] for r in review_records(KD_REPO, pr, a.cache)]
        checkers = models([r for pr in prs for r in review_records(KD_REPO, pr, a.cache)], "reviewer", approved_only=True)
        c["writer"] += len(writer) == 1
        c["changed_after_add"] += len(prs) > 1
        c["reviser_when_changed"] += bool(len(prs) > 1 and models(later, "author"))
        c["checker_any_version"] += bool(checkers)
        c["checker_current_version"] += bool(final_approved(review_records(KD_REPO, prs[0], a.cache)))
    return len(packs), dict(c)


def a1_rebuild(a):
    files = git(a.lu, "ls-tree", "-r", "--name-only", a.lu_rev).splitlines()
    built = [f for f in files if re.fullmatch(r"site/src/content/docs/a1/[^/]+/\d+\.mdx", f)]
    locks = [f for f in files if re.fullmatch(r"curriculum/l2-uk-en/evidence/a1/_state/[^/]+/lessons\.lock\.yaml", f)]
    locked = sum(len(re.findall(r"^- entry_sha256:", git(a.lu, "show", f"{a.lu_rev}:{f}"), re.M)) for f in locks)
    writer_meta = [f for f in files if re.fullmatch(r"curriculum/l2-uk-en/evidence/a1/_state/[^/]+/lesson-\d+\.writer\.yaml", f)]
    return len(built), {"modules_with_lessons_lock": len(locks), "lessons_locked": locked, "writer_meta_on_main": len(writer_meta)}


def a1_v1(a):
    archive = "curriculum/l2-uk-en/_archive/a1-backup-2026-04-08/orchestration"
    pages = [Path(f).stem for f in git(a.lu, "ls-tree", "--name-only", a.lu_rev, "site/src/content/docs/a1-v1/").splitlines()]
    pages = [p for p in pages if p != "index"]
    c = collections.Counter()
    for slug in pages:
        phases = collections.defaultdict(set)
        for f in git(a.lu, "ls-tree", "--name-only", a.lu_rev, f"{archive}/{slug}/dispatch/").splitlines():
            meta = json.loads(git(a.lu, "show", f"{a.lu_rev}:{f}"))
            m = re.search(r"\(([^)]+)\)", meta.get("agent") or "")
            if meta.get("ok") and m and m.group(1) != "auto":
                phases[meta.get("phase")].add(m.group(1))
        prs = pr_history(a.lu, a.lu_rev, f"site/src/content/docs/a1-v1/{slug}.mdx", since="2026-04-08")
        recs = [r for pr in prs if pr for r in review_records(LU_REPO, pr, a.cache)]
        newest = review_records(LU_REPO, prs[0], a.cache) if prs and prs[0] else []
        c["archived_writer_one_model"] += len(phases["write"]) == 1
        c["archived_writer_several_models"] += len(phases["write"]) > 1
        c["archived_writer_catalog_resolvable"] += bool(phases["write"]) and all(canonical_model_id(m) for m in phases["write"])
        c["archived_checker"] += bool(phases["review"])
        c["archived_checker_catalog_resolvable"] += bool({canonical_model_id(m) for m in phases["review"]} - {None})
        c["reviser_post_archive"] += bool(models(recs, "author"))
        c["checker_post_archive"] += bool(models(recs, "reviewer", approved_only=True))
        c["checker_current_version"] += bool(final_approved(newest))
        c["has_unrecorded_pr"] += any(pr is None or not review_records(LU_REPO, pr, a.cache) for pr in prs)
    return len(pages), dict(c)


def main():
    p = argparse.ArgumentParser()
    for flag in ("--kd", "--kd-rev", "--kd-accepted", "--lu", "--lu-rev", "--as-of", "--cache"):
        p.add_argument(flag, required=True)
    a = p.parse_args()
    global AS_OF
    AS_OF = a.as_of
    for name, fn in (("kubedojo_accepted_pages", kubedojo_pages), ("daily_dojo_packs", daily_packs),
                     ("a1_rebuild_lessons_built_on_main", a1_rebuild), ("a1_v1_published_lessons", a1_v1)):
        total, counts = fn(a)
        print(json.dumps({"surface": name, "total": total, **counts}))


if __name__ == "__main__":
    main()
```

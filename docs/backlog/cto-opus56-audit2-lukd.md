# Issue audit: learn-ukrainian and kube-dojo, 23 December 2026

This file gives every open issue in the two repositories one verdict with evidence, for [machinery#3168](https://github.com/agentic-machinery/machinery/issues/3168). No issue was closed, edited or commented on. State of issues and `main`: 23 December 2026, 03:12 UTC (learn-ukrainian `c951ec684`, kube-dojo `39d432e00`).

`lu`, `kube` and `eval` stand for learn-ukrainian/learn-ukrainian.github.io, kube-dojo/kube-dojo.github.io and learn-ukrainian/ukrainian-llm-eval.

## Result

| Verdict | learn-ukrainian | kube-dojo | Total |
| --- | ---: | ---: | ---: |
| Completed | 6 | 3 | 9 |
| Duplicate | 1 | 0 | 1 |
| Obsolete | 3 | 0 | 3 |
| Merge into another issue | 9 | 3 | 12 |
| Keep: now | 17 | 14 | 31 |
| Keep: next | 38 | 24 | 62 |
| Keep: later | 44 | 25 | 69 |
| **Open on 23 December** | **118** | **69** | **187** |

- **Closing and merging all 25 leaves 162 open.** Evidence alone does not reach the target of fewer than 100 across four repositories. That needs decisions not to do some work; the [last section](#going-lower-needs-decisions) recommends nine.
- **The first A1 plan is gone.** Since 22 December A1 is a new course of 114 lessons ([lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110)). Issues written for the 64 lessons of plan v5 need new wording or close.
- **One gap has no owner.** Nothing redirects the old A1 addresses, and [lu#14109](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14109), which asked for it, is closed. Add it to [lu#8397](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8397) before any old A1 page goes.
- **Eight kube issues that stay open have no parent issue:** [kube#4775](https://github.com/kube-dojo/kube-dojo.github.io/issues/4775), [kube#4776](https://github.com/kube-dojo/kube-dojo.github.io/issues/4776), [kube#4783](https://github.com/kube-dojo/kube-dojo.github.io/issues/4783), [kube#4787](https://github.com/kube-dojo/kube-dojo.github.io/issues/4787), [kube#4880](https://github.com/kube-dojo/kube-dojo.github.io/issues/4880), [kube#4882](https://github.com/kube-dojo/kube-dojo.github.io/issues/4882), [kube#4905](https://github.com/kube-dojo/kube-dojo.github.io/issues/4905) and [kube#4906](https://github.com/kube-dojo/kube-dojo.github.io/issues/4906). Link them under [lu#13636](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13636), which has room.

## How it was checked

1. A full audit read each criterion of 159 of these issues against `main` on 22 December, 00:51 UTC ([machinery#3176](https://github.com/agentic-machinery/machinery/issues/3176), closed unmerged). It is the base for issues that did not change.
2. All 9 learn-ukrainian and 46 kube-dojo commits since then, and all later comments, were matched to the issues. The verdicts below include them.
3. The 28 issues opened after that audit were read in full or by their criteria, with their pull requests.
4. Every close and merge was checked again on today's `main`, on the live issue and, where it matters, on the live site.

Not done: no lab, test suite or build was run again, and the Search Console and site analytics were not readable. For unchanged "keep" issues, only a sample of the base audit's evidence was probed again.

## Completed: 9

### [lu#13928](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13928): remove the old folk track

- **AC-01, owner read the list:** the hold on [lu#14081](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14081) was lifted on 18 December, and the release record on `main` names the approved removal. This rests on written records.
- **AC-02, no traces:** 0 files under the old folk plan and wiki folders on today's `main`; a test guards it.
- **AC-03, no broken links:** 39,216 internal links with 0 broken ([lu#14081](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14081)), and 84 redirect pages checked ([lu#14118](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14118)).
- **AC-04, review and landing:** [lu#14118](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14118) was approved by another model family with green CI and is on `main` as `620d9c05`.

### [lu#14126](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14126): dictionary read path, phase 0

- **AC-01, one connection per call:** `get_ulif_records_with_local_copy` serves the server from one reader.
- **AC-02, read-only connections per thread:** `_thread_reader`, with cache settings for sealed data.
- **AC-03, search filter and order:** `_fts_search` filters on `char_count`; an ordered parity test landed with it.
- **AC-04, caching and indexes:** style guide rows are cached; the two dictionary lookups use existing indexes.
- **AC-05, benchmarks and parity:** six tools measured; 48 tools and 65 cases with 0 mismatches ([lu#14133](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14133)).
- **AC-06, SQLite version:** 3.54.0 was 6 times slower for one lookup, so 3.53.1 stays ([lu#14133](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14133)).
- **AC-07, second copy:** measured, not recommended ([lu#14133](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14133)). The change is on `main` as `c24e2393`.

### [lu#14145](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14145): Danylo Romanovych biography

- **AC-01, morphology table:** removed in [lu#14156](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14156); the language notes stay.
- **AC-02, empty family entry:** the entry has a note, and the exported list has no empty item.
- **AC-03, three language points:** decided with dictionary evidence, reasons in the entry and in [lu#14178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14178).
- **AC-04 and AC-05, other biographies:** the series test checks apostrophes, dictionary tables and empty family notes. Its list of known violations is empty on today's `main`.
- **AC-06, review:** [lu#14156](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14156) approved by another model family with Sources checks; the live page was read on 21 December.

### [lu#14146](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14146): Ivan Sirko biography

- **AC-01, open questions:** three, built from the text ([lu#14153](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14153)).
- **AC-02, spelling of Khlibovska:** 0 wrong forms, guarded for every biography by a test.
- **AC-03, Wikipedia notes:** the last three were removed in [lu#14188](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14188).
- **AC-04, note codes in Markdown:** the series test covers every biography, with 0 violations.
- **AC-05, cause of the quiz style:** the writer guide now asks for open questions ([lu#14153](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14153)).
- **AC-06, review:** [lu#14153](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14153), [lu#14188](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14188) and [lu#14193](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14193) approved by other model families with Sources checks.

### [lu#14147](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14147): Hryhorii Skovoroda biography

- **AC-01, open questions:** three stops ([lu#14157](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14157)).
- **AC-02, dictionary dump:** gone; each of the 25 words names its own source.
- **AC-03, stresses:** every word of more than one syllable has a stress mark ([lu#14157](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14157)).
- **AC-04, unknowns and repeated notes:** a list, with a test against repeated notes.
- **AC-05, series check in CI:** it covers the seven listed defects; the Frontend job is green on today's `main`.
- **AC-06, review:** [lu#14157](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14157) and [lu#14200](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14200) approved by other model families with Sources checks.

### [lu#14148](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14148): Ivan Franko biography

- **AC-01, open questions:** both stops are in the entry ([lu#14159](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14159)).
- **AC-02, leftovers:** one closing section, one photo block, no dictionary dump.
- **AC-03, map flags:** 55 stops at real places; the label shows only where the data asks for it.
- **AC-04, paragraph 128:** kept, because СУМ-20 attests the form ([lu#14178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14178)).
- **AC-05, series check:** it covers these defects too, each with a planted error.
- **AC-06, review:** [lu#14159](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14159) approved by another model family with Sources checks; the live page was read on 21 December.

### [kube#4827](https://github.com/kube-dojo/kube-dojo.github.io/issues/4827): CKNE Module 3.1

- **AC-01, page:** published by [kube#4849](https://github.com/kube-dojo/kube-dojo.github.io/issues/4849); the live page answers HTTP 200.
- **AC-02, lab proof:** 27 of 27 blocks, 0 skipped. The unstable step was fixed at its cause in [kube#4856](https://github.com/kube-dojo/kube-dojo.github.io/issues/4856), and the proof passed again in run 51178466669 of [kube#4860](https://github.com/kube-dojo/kube-dojo.github.io/issues/4860).
- **AC-03, source check:** four rounds by Gemini 4 Neon; the last three passed. Two adversarial passes, all findings fixed.
- **AC-04, review and landing:** approved at the final head `9d2b57984`, CI green, branch gone.
- **AC-05, links:** the Part 3 index exists, and the hub links the page four times.

### [kube#4830](https://github.com/kube-dojo/kube-dojo.github.io/issues/4830): CKNE Module 3.2

- **AC-01, page:** published by [kube#4860](https://github.com/kube-dojo/kube-dojo.github.io/issues/4860); the live page answers HTTP 200.
- **AC-02, lab proof:** 39 of 39 blocks and 199 of 199 statements at the final head, 0 skipped.
- **AC-03, source check:** 34 claims, 0 without support. Two adversarial passes, all findings fixed.
- **AC-04, review and landing:** approved at the final head `d1d6d68e5`, CI green, branch gone.
- **AC-05, links:** the Part 3 index and three rows of the hub link the page.

### [kube#4883](https://github.com/kube-dojo/kube-dojo.github.io/issues/4883): accepted lessons on the status page

- **AC-01, numbers per section:** the live page shows 47 of 937 lessons upgraded, 47 accepted and 46 with a pack, built from the two registries ([kube#4886](https://github.com/kube-dojo/kube-dojo.github.io/issues/4886)).
- **AC-02, the rule:** one sentence on the live page, with the six Daily Dojo tracks.
- **AC-03, flags:** a note under the table; they no longer look like progress.
- **AC-04, changed lessons:** a test fails if a lesson that changed after acceptance is still counted.
- **AC-05, views:** both languages checked live at 390 and 1280 px, light and dark (comment of 22 December). One older contrast fault of the site-wide link colour in dark mode is not part of this change.

## Duplicate: 1

| Issue | Same as | Proof | First |
| --- | --- | --- | --- |
| [lu#9178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9178) | [eval#102](https://github.com/learn-ukrainian/ukrainian-llm-eval/issues/102) | Its three criteria are the 36-cell Sources study, which [eval#102](https://github.com/learn-ukrainian/ukrainian-llm-eval/issues/102) holds with the same 36 cells. Claude Sonnet 5.5, named in its title, is retired | Move the 96-attempt writing pilot to [lu#13212](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13212) |

## Obsolete: 3

| Issue | Proof |
| --- | --- |
| [lu#13905](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13905) | A review map for A1 draft 4. [lu#14113](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14113) deleted that plan on 20 December |
| [lu#13989](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13989) | Two trial lessons of the same old plan. [lu#14113](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14113) removed their plans, and [lu#14002](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14002) and [lu#14060](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14060) closed unmerged. Lesson 1 is in [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110) |
| [lu#13855](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13855) | The writer prompt should print row counts from lesson plans. No lesson plan is left to count: the folder holds only level outlines for A2 to B2. The fix [lu#13870](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13870) closed unmerged |

## Merge into another issue: 12

| Issue | Into | Why | First |
| --- | --- | --- | --- |
| [lu#4387](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4387) | [lu#12166](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12166) | Full at 100 children; 96 are closed and the board is history. [lu#12166](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12166) has 80 free places | Move [lu#8329](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8329) and [lu#11943](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11943); mark the epic as closed in the stream registry |
| [lu#10709](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10709) | [lu#12166](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12166) | A container with one open child | Move [lu#11361](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11361) |
| [lu#12239](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12239) | [lu#13882](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13882) | Full at 100 children; its own criteria are met | Move [lu#12880](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12880) and [lu#14207](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14207); update the stream registry |
| [lu#12504](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12504) | [lu#13882](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13882) | Full at 100 children | Move [machinery#14](https://github.com/agentic-machinery/machinery/issues/14), [lu#13212](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13212) and the open leftovers in its text; update the stream registry |
| [lu#13506](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13506) | [lu#13285](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13285) | Both finish credits and excerpt limits for owned sources. Items 4 to 7 landed in [lu#13512](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13512) and [lu#13536](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13536) | Copy items 1 to 3 |
| [lu#14139](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14139) | [lu#14138](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14138) | The census is done ([lu#14142](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14142)). Its cleanup tickets need the design in [lu#14138](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14138) | Copy AC-02 and AC-03 |
| [lu#9582](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9582) | [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110) | The word inventory and sense selection landed. The plan it should check is gone; the new course has its own checked word list in [lu#14263](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14263) | Add "a lesson may use only listed words, or a named exception" to [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110) |
| [lu#14149](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14149) | [lu#14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219) | Five of six criteria are met. Only four series checks are left | Copy the four checks: record IDs, repeated notes, a copied word list, wrong dashes |
| [lu#14258](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14258) | [lu#14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219) | Five of six criteria are met by [lu#14259](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14259) and [lu#14262](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14262). [lu#14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219) extends the same check | Move the KubeDojo command to [kube#4882](https://github.com/kube-dojo/kube-dojo.github.io/issues/4882) and the other leftovers to [lu#14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219) |
| [kube#4106](https://github.com/kube-dojo/kube-dojo.github.io/issues/4106) | [kube#4104](https://github.com/kube-dojo/kube-dojo.github.io/issues/4104) | Module 0.4 is accepted as one page of 586 lines; the planned cuts map an old page of 852 lines | Add "split Module 0.4 or not" to [kube#4104](https://github.com/kube-dojo/kube-dojo.github.io/issues/4104) |
| [kube#4108](https://github.com/kube-dojo/kube-dojo.github.io/issues/4108) | [kube#4080](https://github.com/kube-dojo/kube-dojo.github.io/issues/4080) | A pack coverage report is the census that [kube#4080](https://github.com/kube-dojo/kube-dojo.github.io/issues/4080) asks for | Copy its criteria |
| [kube#4110](https://github.com/kube-dojo/kube-dojo.github.io/issues/4110) | [kube#4080](https://github.com/kube-dojo/kube-dojo.github.io/issues/4080) | The rule was decided on [kube#4080](https://github.com/kube-dojo/kube-dojo.github.io/issues/4080) on 22 December. Only its enforcement is left | Copy its criteria |

## Keep: learn-ukrainian

### Now: 17

| Issue | Topic | What is left |
| --- | --- | --- |
| [lu#4431](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4431) | Epic: history and biographies | 18 open children; 4 are completed and 1 merges. Era plan ([lu#13931](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13931)), people list ([lu#14211](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14211)), writer choice, first history lesson |
| [lu#7994](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/7994) | Epic: curriculum | Replace the text, which still describes the retired upgrade mode. Then decide the two exercise fixes [lu#14055](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14055) (conflict) and [lu#14052](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14052) |
| [lu#8397](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8397) | Epic: fresh lesson build | Restate it for 114 lessons. Add the redirects from old A1 addresses, which nobody owns. No new A1 lesson is published |
| [lu#11943](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11943) | A1 word cards | Commit the reviewed cards, settle 257 entries, review 50 held-out cards. Compare its word list with the new one in [lu#14263](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14263) |
| [lu#13927](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13927) | Storytelling voice | **Owner:** choose one of three voices. Then a one-page guide. It blocks [lu#13932](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13932) and the first folk story |
| [lu#13931](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13931) | Era plan for history and lives | Plans v1 and v2 closed unmerged. Write the new era map, have it checked, get approval |
| [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110) | A1 lesson 1 and new course | Order and size of 114 lessons are accepted. Finish the word list ([lu#14263](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14263)), correct the outline against the State Standard, then write lesson 1. Close the older drafts [lu#14116](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14116), [lu#14214](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14214), [lu#14220](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14220) and [lu#14221](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14221) |
| [lu#14131](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14131) | Search indexing | Record the sitemap status and inspect three pages by 27 December. Repeat the outside agent's read test |
| [lu#14144](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14144) | Olena Stepaniv biography | One decision. Franko's map still shows Lviv twice in a row for 1914 and for 1916, and that page is frozen. Leave it or fix it, record it, then close |
| [lu#14189](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14189) | First history lessons | Five topics are drafted and held: [lu#14224](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14224), [lu#14226](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14226), [lu#14228](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14228), [lu#14231](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14231) and [lu#14232](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14232). Finish review and reading; publishing needs the owner |
| [lu#14207](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14207) | Rules and decisions list | **Owner:** confirm the 11 rules. The list is behind: rule 5 and decisions D1 to D3 predate the orders of 22 December |
| [lu#14210](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14210) | Claude holiday capacity | Use the reset of both accounts before 25 December, 07:59 UTC, and record it. The login refusal is still in the code |
| [lu#14211](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14211) | List of about 400 people | [lu#14230](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14230) has the re-check and replaces [lu#14218](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14218). Record earlier removals with reasons, then approve |
| [lu#14213](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14213) | Olha biography, writer choice | Four versions exist: [lu#14229](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14229), [lu#14233](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14233), [lu#14241](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14241) and [lu#14254](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14254). Finish their reviews, run the blind reading, record the choice |
| [lu#14216](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14216) | Accepted means frozen | The procedure still has its section on reader review after publication. Move that review before acceptance and add the rule to the briefs |
| [lu#14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219) | Ukrainian checks in CI | The mechanical check runs since [lu#14262](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14262). Left: dictionary checks, one spelling per name, banned sources, A1 immersion, plus the items from [lu#14149](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14149) and [lu#14258](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14258) |
| [lu#14239](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14239) | Who writes history lessons | Four versions of the Saint Sophia lesson: [lu#14231](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14231), [lu#14251](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14251), [lu#14255](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14255) and [lu#14257](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14257). Finish reviews, blind reading, record the choice |

### Next: 38

| Issue | Topic | What is left |
| --- | --- | --- |
| [lu#2836](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/2836) | Epic: folk track | **Owner:** the voice ([lu#13927](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13927)) and the plan ([lu#13930](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13930)). No story is published |
| [lu#8386](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8386) | Imperative practice cards | Build and publish the A1 to B2 cards after [lu#10672](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10672), which requires them to be absent from its own release. Synonyms belong to [lu#9332](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9332) |
| [lu#8407](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8407) | Practice deck per lesson | Not started. Restate its input for the new A1 course |
| [lu#8579](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8579) | Dictionary data quality | Split words in ВТС, СУМ-20 gaps, unreadable ЕСУМ text, wrong dates of literary works |
| [lu#9471](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9471) | Resource link checks | **Owner:** approve publishing the re-checked catalogue |
| [lu#10181](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10181) | Six wrong Atlas records | Withdraw them from the published manifest; correct the word list in the text |
| [lu#10453](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10453) | Epic: coordination seat | Record one dry run of each launcher. Once [lu#12239](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12239) closes, it has no open child and can close |
| [lu#10672](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10672) | Practice deck release | Explain cells that lose over 20%, rebuild, publish, check live. The published deck dates from 28 October |
| [lu#11151](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11151) | Epic: practice | One launcher dry run; six children open |
| [lu#12166](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12166) | Epic: Atlas | Its own criteria are met. Keep as the one Atlas root |
| [lu#12596](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12596) | Atlas deploy behind `main` | **Owner:** approve the upload. The site serves 340 fewer articles than the source |
| [lu#12658](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12658) | Word card certification | Record that build replay replaces AC1; run the sampled audit on one batch |
| [lu#12880](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12880) | No word limits | Remove the remaining length rules and checks |
| [lu#13285](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13285) | Owned-source citations | Check for adjacent excerpts, a limit per work in the Atlas, plus items 1 to 3 of [lu#13506](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13506) |
| [lu#13291](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13291) | Learner textbooks stay out | Compare the inventory with the corpus list; post counts |
| [lu#13466](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13466) | Second reviewer for lessons | The policy file is still v1. Adopt v2 after checking the reviewer it names |
| [lu#13628](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13628) | Remove an old alias | One line in machinery (`render_contract.py:90`), once no supported product version imports it |
| [lu#13636](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13636) | Epic: KubeDojo lane | 24 open children; keep until [kube#2272](https://github.com/kube-dojo/kube-dojo.github.io/issues/2272) is done |
| [lu#13642](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13642) | СУМ-20 articles for A1 words | **Owner:** approve the paced lookup. Replace its 311 words with the new list first |
| [lu#13671](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13671) | Faster browser tests in CI | New design; sharding alone missed the target |
| [lu#13762](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13762) | Story of the language, in English | Not started; it does not wait for the voice choice |
| [lu#13823](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13823) | A1 credits line and design v1 | The credits map does not exist yet. Land it before the first new A1 lesson |
| [lu#13881](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13881) | Review receipts for lesson code | Fix the policy or the catalog so that every declared receipt can be obtained; add a test |
| [lu#13882](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13882) | Epic: active overflow root | 13 free places; the merges above use 4 |
| [lu#13883](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13883) | One stress checker | 1 of 7 steps done; the outside package is still a dependency |
| [lu#13903](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13903) | Trail Post delivery map | Post the map of 25 headings; file the open points |
| [lu#13923](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13923) | ВТС harvest | Compare 50 random words with their source pages, then close |
| [lu#13929](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13929) | Remove old lives and history plans | 410 and 140 plan files remain. Waits for [lu#13931](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13931) |
| [lu#13930](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13930) | Folk plan v4 | **Owner:** approve it. Put a readable copy in a pull request first |
| [lu#13932](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13932) | One long page or a series | Two previews of one topic, after [lu#13927](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13927) |
| [lu#14025](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14025) | Article meanings with a source | Land stage A ([lu#14072](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14072): conflict, held), then stages B to D |
| [lu#14078](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14078) | Readings anthology | Record that all 42 old texts were dropped; build one sample page |
| [lu#14120](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14120) | Refuse two options together | Not started: one check and one test |
| [lu#14127](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14127) | Smaller dictionary storage | Council review of the study, then phases 1 to 3 |
| [lu#14128](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14128) | Source audio | Fetch 91 missing tracks; decide on 40 videos; align it with the audio decision of 22 December on [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110) |
| [lu#14138](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14138) | Docs model | Council review of [lu#14141](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14141), then approval, then the [lu#14139](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14139) tickets |
| [lu#14150](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14150) | Review method for A1 and history | Starts when the biography series closes. Its added review after publication contradicts [lu#14216](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14216); remove it |
| [lu#14256](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14256) | Code checks before review | Not started: Ruff and date checks from machinery, with a baseline |

### Later: 44

| Issue | Topic | What is left |
| --- | --- | --- |
| [lu#4274](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4274) | Epic: A1 to B2 quality | Run the audit again, finish [lu#13883](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13883), rewrite the text |
| [lu#4384](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4384) | Accounts and sync for practice | **Owner:** host it or drop it |
| [lu#4542](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4542) | Epic: teacher lessons | Run the journey in [lu#13283](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13283) on one release; replace the outdated text about its work queue |
| [lu#4706](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4706) | Epic: corpus channels | Readiness reports, fresh inventory, [lu#9233](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9233) and [lu#14177](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14177) |
| [lu#6321](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/6321) | Epic: open dataset | Subject knowledge, sealed tests, proof model, licence |
| [lu#8312](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8312) | Atlas at full dictionary size | **Owner:** run it or stay parked; [lu#13740](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13740) and [lu#13741](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13741) wait for it |
| [lu#8329](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8329) | Epic: Atlas phase 2 | [lu#14025](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14025), the held-group check, 120 missing articles |
| [lu#8341](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8341) | Dataset: subject knowledge | Settle the design points, then build it |
| [lu#8408](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8408) | Practice feed for lesson decks | Waits for [lu#8407](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8407) |
| [lu#8809](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8809) | Split `data/` | 73 tracked files left; phases 4 and 5 |
| [lu#8984](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8984) | ULIF in practice | Two children open, then antonyms and idioms |
| [lu#8999](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8999) | Polite collection | List every collector, stop at the first refusal in one script, add contact details in two |
| [lu#9000](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9000) | Source of each Atlas field | Sources for practice forms, short meanings and verb notes; drop two replaced criteria |
| [lu#9128](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9128) | Sentences for gap exercises | One sentence source with a proven level |
| [lu#9233](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9233) | Search comparison | **Owner:** finish it or stop at keyword search |
| [lu#9332](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9332) | Synonyms | Build them from ULIF groups. One wrong pair is still on a word card |
| [lu#9608](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9608) | Sealed test sets | Split manifest, boundary test, test sets |
| [lu#9860](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9860) | Russification section on cards | Not started |
| [lu#10699](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10699) | Practice checks everywhere | CI, publisher and site build refuse the same failures; after [lu#10672](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10672) |
| [lu#11361](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11361) | Atlas pages use word cards | Restate it for the present card format, then build the switch |
| [lu#11896](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11896) | C1 heritage exercises | One more contrast; fix the ambiguous group |
| [lu#12268](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12268) | Word families on cards | Design, after [lu#11943](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11943) |
| [lu#12272](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12272) | A2 correctness sweep | Full report over 69 modules; no work since 3 November |
| [lu#13021](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13021) | One way to reach data | 383 recorded exceptions left to move |
| [lu#13212](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13212) | Compare models | Refresh the model list, then run both evaluations; add the pilot from [lu#9178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9178) |
| [lu#13276](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13276) | Epic: overflow 4 | Children still open; close when they are done or moved |
| [lu#13277](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13277) | Epic: evaluation | Its only open child is [lu#9178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9178). Link the open evaluation issues, or retire it |
| [lu#13282](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13282) | Teacher error messages | **Owner:** product hold, then a quota test |
| [lu#13283](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13283) | Full teacher journey | **Owner:** same hold, then one recorded journey |
| [lu#13287](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13287) | Movne Pytannia archive | **Owner:** resume the lane, then freeze the index and post counts |
| [lu#13288](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13288) | UNLP dataset v1 | **Owner:** resume the lane, then build it |
| [lu#13448](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13448) | Atlas for AI clients | Design and security review |
| [lu#13452](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13452) | Epic: overflow 5 | Children still open; close when they are done or moved |
| [lu#13588](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13588) | Epic: overflow 6 | Children still open; three close with the merges above |
| [lu#13661](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13661) | Forms and stress dataset | Blocked by [lu#13662](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13662) and [lu#9608](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9608) |
| [lu#13662](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13662) | Dataset plan v3.6.0 | **Owner:** approve it |
| [lu#13668](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13668) | Epic: overflow 7 | Children still open; close when they are done or moved |
| [lu#13742](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13742) | Atlas repository setup | Code owners file; registration is [machinery#2775](https://github.com/agentic-machinery/machinery/issues/2775) |
| [lu#13834](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13834) | Cards for the teacher list | Run the pipeline over 1,224 entries |
| [lu#13922](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13922) | Eight carried leftovers | Test each on `main`, file or drop |
| [lu#14066](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14066) | OpenCode v2 trial | Not started |
| [lu#14085](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14085) | Captions of one video | Two options and tests; not started |
| [lu#14129](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14129) | Match audio to A1 lessons | Waits for [lu#14128](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14128). Restate it for the new course |
| [lu#14177](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14177) | Slovko word net | Judge 200 words, then adopt or skip |

## Keep: kube-dojo

### Now: 14

| Issue | Topic | What is left |
| --- | --- | --- |
| [kube#4770](https://github.com/kube-dojo/kube-dojo.github.io/issues/4770) | Old addresses redirect | All four criteria are met. Record the number of 404 visits on 27 December, then close |
| [kube#4777](https://github.com/kube-dojo/kube-dojo.github.io/issues/4777) | CKNE track | Hard date 15 February 2027. All modules and the mock exam are published. 2 of the pages are accepted; accept Wave 1 by 31 January and re-check the exam version on 10 February |
| [kube#4823](https://github.com/kube-dojo/kube-dojo.github.io/issues/4823) | Accept six CKNE pages | Two indexes accepted. Hub, 0.1, 1.1 and 1.2 are left; the source check of 0.1 could not start. [kube#4907](https://github.com/kube-dojo/kube-dojo.github.io/issues/4907) is open |
| [kube#4826](https://github.com/kube-dojo/kube-dojo.github.io/issues/4826) | CKNE Module 2.3 | One sentence that names the settings the lab does not run, then close |
| [kube#4833](https://github.com/kube-dojo/kube-dojo.github.io/issues/4833) | Design preview, base | Built by [kube#4848](https://github.com/kube-dojo/kube-dojo.github.io/issues/4848). Left: one manual preview build with its size, and two evidence links |
| [kube#4834](https://github.com/kube-dojo/kube-dojo.github.io/issues/4834) | Preview: lab counts | Data files landed ([kube#4887](https://github.com/kube-dojo/kube-dojo.github.io/issues/4887)). Land [kube#4890](https://github.com/kube-dojo/kube-dojo.github.io/issues/4890) and [kube#4899](https://github.com/kube-dojo/kube-dojo.github.io/issues/4899) |
| [kube#4835](https://github.com/kube-dojo/kube-dojo.github.io/issues/4835) | Preview: undo a lab | Land [kube#4888](https://github.com/kube-dojo/kube-dojo.github.io/issues/4888) and [kube#4895](https://github.com/kube-dojo/kube-dojo.github.io/issues/4895), then mount the banner |
| [kube#4858](https://github.com/kube-dojo/kube-dojo.github.io/issues/4858) | Linux 0.1 and 0.2 | 0.1 landed ([kube#4867](https://github.com/kube-dojo/kube-dojo.github.io/issues/4867)). Land 0.2 ([kube#4879](https://github.com/kube-dojo/kube-dojo.github.io/issues/4879), held) |
| [kube#4859](https://github.com/kube-dojo/kube-dojo.github.io/issues/4859) | Linux 0.3 to 0.5 | 0.3 landed ([kube#4862](https://github.com/kube-dojo/kube-dojo.github.io/issues/4862)). Land 0.4 ([kube#4893](https://github.com/kube-dojo/kube-dojo.github.io/issues/4893)) and 0.5 ([kube#4901](https://github.com/kube-dojo/kube-dojo.github.io/issues/4901)) |
| [kube#4865](https://github.com/kube-dojo/kube-dojo.github.io/issues/4865) | Linux 1.1 and 1.2 | 1.1 landed ([kube#4875](https://github.com/kube-dojo/kube-dojo.github.io/issues/4875)). Finish 1.2 ([kube#4909](https://github.com/kube-dojo/kube-dojo.github.io/issues/4909), draft) |
| [kube#4866](https://github.com/kube-dojo/kube-dojo.github.io/issues/4866) | Linux 1.3 and 1.4 | Land 1.3 ([kube#4878](https://github.com/kube-dojo/kube-dojo.github.io/issues/4878), held) and 1.4 ([kube#4904](https://github.com/kube-dojo/kube-dojo.github.io/issues/4904)) |
| [kube#4880](https://github.com/kube-dojo/kube-dojo.github.io/issues/4880) | What Daily Dojo leaves out | The review is ready in [kube#4885](https://github.com/kube-dojo/kube-dojo.github.io/issues/4885): 297 missing units. **Decide** the size rule and the daily minutes |
| [kube#4905](https://github.com/kube-dojo/kube-dojo.github.io/issues/4905) | Linux 2.1 to 2.4 | 2.1 and 2.2 are in work ([kube#4910](https://github.com/kube-dojo/kube-dojo.github.io/issues/4910), [kube#4908](https://github.com/kube-dojo/kube-dojo.github.io/issues/4908)); then 2.3 and 2.4 |
| [kube#4906](https://github.com/kube-dojo/kube-dojo.github.io/issues/4906) | Linux 3.1 to 3.4 | 3.1 and 3.2 are in work ([kube#4911](https://github.com/kube-dojo/kube-dojo.github.io/issues/4911), [kube#4912](https://github.com/kube-dojo/kube-dojo.github.io/issues/4912)); then 3.3 and 3.4 |

### Next: 24

| Issue | Topic | What is left |
| --- | --- | --- |
| [kube#2272](https://github.com/kube-dojo/kube-dojo.github.io/issues/2272) | Epic: content upgrade | 57 English pages accepted at their present text, 47 of 937 lessons |
| [kube#2274](https://github.com/kube-dojo/kube-dojo.github.io/issues/2274) | One standard for writers | Block the old merge route until sources pass; one reviewer rule; finish the editor pilot |
| [kube#2278](https://github.com/kube-dojo/kube-dojo.github.io/issues/2278) | Prerequisites | One page of 51 left: Modern DevOps 1.3, with its pack |
| [kube#2279](https://github.com/kube-dojo/kube-dojo.github.io/issues/2279) | Linux track | The six cards from [kube#4858](https://github.com/kube-dojo/kube-dojo.github.io/issues/4858) to [kube#4906](https://github.com/kube-dojo/kube-dojo.github.io/issues/4906), then acceptance of 48 pages |
| [kube#3967](https://github.com/kube-dojo/kube-dojo.github.io/issues/3967) | One link checker | Five link forms are missed; messages print raw addresses |
| [kube#4080](https://github.com/kube-dojo/kube-dojo.github.io/issues/4080) | A pack for every lesson | Tracks were decided on 22 December. Census, enforcement and 11 Ukrainian notices; new packs wait for [kube#4880](https://github.com/kube-dojo/kube-dojo.github.io/issues/4880) |
| [kube#4101](https://github.com/kube-dojo/kube-dojo.github.io/issues/4101) | History Chapters 50 to 52 | Fix three confirmed errors; settle 15 red claims. The chapters are unchanged |
| [kube#4524](https://github.com/kube-dojo/kube-dojo.github.io/issues/4524) | Credits line | Not started; the map file does not exist |
| [kube#4735](https://github.com/kube-dojo/kube-dojo.github.io/issues/4735) | Local views tell the truth | Route check; missing times still look fresh |
| [kube#4736](https://github.com/kube-dojo/kube-dojo.github.io/issues/4736) | Four carried leftovers | A verdict for each. The Vite override is still in `package.json` |
| [kube#4737](https://github.com/kube-dojo/kube-dojo.github.io/issues/4737) | Merge queue | No queue on `main`. Five checks are required, not the four the issue names |
| [kube#4775](https://github.com/kube-dojo/kube-dojo.github.io/issues/4775) | Curriculum gaps | Review the AI findings, file cards, then six more tracks |
| [kube#4776](https://github.com/kube-dojo/kube-dojo.github.io/issues/4776) | Kubernetes 1.38 | Two cards open. Correct two errors in the impact map: the resize state (M01, M02) and the CoreDNS version (M13). Run the labs on 1.38 |
| [kube#4783](https://github.com/kube-dojo/kube-dojo.github.io/issues/4783) | 1.38: Pod resources | Three of four pages landed ([kube#4854](https://github.com/kube-dojo/kube-dojo.github.io/issues/4854)). **Decide** whether to change CKA 2.1, which is accepted and frozen |
| [kube#4787](https://github.com/kube-dojo/kube-dojo.github.io/issues/4787) | 1.38: removed switches | Seven pages, low priority. CKA 2.6 is frozen too and needs the same decision |
| [kube#4836](https://github.com/kube-dojo/kube-dojo.github.io/issues/4836) | Preview: two looks | Not started; needs [kube#4833](https://github.com/kube-dojo/kube-dojo.github.io/issues/4833) |
| [kube#4837](https://github.com/kube-dojo/kube-dojo.github.io/issues/4837) | Preview: part pages | Not started |
| [kube#4838](https://github.com/kube-dojo/kube-dojo.github.io/issues/4838) | Preview: sidebar | Not started |
| [kube#4839](https://github.com/kube-dojo/kube-dojo.github.io/issues/4839) | Preview: home page | Not started |
| [kube#4840](https://github.com/kube-dojo/kube-dojo.github.io/issues/4840) | Preview: lesson page | Not started |
| [kube#4841](https://github.com/kube-dojo/kube-dojo.github.io/issues/4841) | Preview: way back from Daily Dojo | Not started |
| [kube#4842](https://github.com/kube-dojo/kube-dojo.github.io/issues/4842) | Preview: due reviews | Not started |
| [kube#4843](https://github.com/kube-dojo/kube-dojo.github.io/issues/4843) | Preview: islands | Not started |
| [kube#4882](https://github.com/kube-dojo/kube-dojo.github.io/issues/4882) | Code checks before review | Not started. Add the lesson text command from [lu#14258](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14258) |

### Later: 25

| Issue | Topic | What is left |
| --- | --- | --- |
| [kube#2280](https://github.com/kube-dojo/kube-dojo.github.io/issues/2280) | Kubernetes tracks | 195 modules to accept; [kube#4717](https://github.com/kube-dojo/kube-dojo.github.io/issues/4717) is held |
| [kube#2281](https://github.com/kube-dojo/kube-dojo.github.io/issues/2281) | Cloud | All 104 pages; add costs, permissions and cleanup to labs |
| [kube#2282](https://github.com/kube-dojo/kube-dojo.github.io/issues/2282) | Platform Foundations | All 49 pages |
| [kube#2283](https://github.com/kube-dojo/kube-dojo.github.io/issues/2283) | Platform Disciplines | All 107 pages |
| [kube#2284](https://github.com/kube-dojo/kube-dojo.github.io/issues/2284) | Platform Toolkits | All 130 pages; savings figures without a source |
| [kube#2285](https://github.com/kube-dojo/kube-dojo.github.io/issues/2285) | On-Premises | All 67 pages; incidents without a source |
| [kube#2286](https://github.com/kube-dojo/kube-dojo.github.io/issues/2286) | AI | All 44 pages; retired model names |
| [kube#2287](https://github.com/kube-dojo/kube-dojo.github.io/issues/2287) | AI/ML | All 142 pages; labs that fail as written |
| [kube#2288](https://github.com/kube-dojo/kube-dojo.github.io/issues/2288) | History book: status | Reconcile 40 old "accepted" labels |
| [kube#2289](https://github.com/kube-dojo/kube-dojo.github.io/issues/2289) | History book: sources | 32 chapters left |
| [kube#2290](https://github.com/kube-dojo/kube-dojo.github.io/issues/2290) | History book: text | 72 chapters and the hub |
| [kube#2291](https://github.com/kube-dojo/kube-dojo.github.io/issues/2291) | Ukrainian pages | 535 pages without a counterpart; stale copies |
| [kube#2300](https://github.com/kube-dojo/kube-dojo.github.io/issues/2300) | Shared pages | Five pages to review |
| [kube#4102](https://github.com/kube-dojo/kube-dojo.github.io/issues/4102) | History Chapter 73 | After [kube#4101](https://github.com/kube-dojo/kube-dojo.github.io/issues/4101) |
| [kube#4104](https://github.com/kube-dojo/kube-dojo.github.io/issues/4104) | Split CKA 3.1 | Refresh the cut table, then the pilot. No split page exists |
| [kube#4120](https://github.com/kube-dojo/kube-dojo.github.io/issues/4120) | Simulated learner test | **Owner:** approve at most $2.00, or close |
| [kube#4162](https://github.com/kube-dojo/kube-dojo.github.io/issues/4162) | Mixed reviewers in one round | Nothing blocks it; not started |
| [kube#4417](https://github.com/kube-dojo/kube-dojo.github.io/issues/4417) | Daily Dojo redesign | Five cards left |
| [kube#4427](https://github.com/kube-dojo/kube-dojo.github.io/issues/4427) | Question variants | 32 packs; wait for the size rule in [kube#4880](https://github.com/kube-dojo/kube-dojo.github.io/issues/4880) |
| [kube#4428](https://github.com/kube-dojo/kube-dojo.github.io/issues/4428) | Daily Mix | Two product decisions first |
| [kube#4429](https://github.com/kube-dojo/kube-dojo.github.io/issues/4429) | Longer review intervals | Needs an approved rule for old saved progress |
| [kube#4430](https://github.com/kube-dojo/kube-dojo.github.io/issues/4430) | Progress panel | Not started; check the overlap with the present export |
| [kube#4431](https://github.com/kube-dojo/kube-dojo.github.io/issues/4431) | Ordering questions | Not started |
| [kube#4699](https://github.com/kube-dojo/kube-dojo.github.io/issues/4699) | Source receipt checks | Five checks, not started |
| [kube#4844](https://github.com/kube-dojo/kube-dojo.github.io/issues/4844) | Publish the new design | **Owner:** GO at the end, after the preview cards |

## Closing comments

For a merge or a duplicate, do the step under "First" before posting. The two reasons on GitHub are "completed" and "not planned".

**[lu#13928](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13928)** (completed)
> The old folk track is gone: [lu#14118](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14118) removed it, old addresses redirect, and a test fails if a trace returns. Two small leftovers remain: the module count in the README is out of date, and old folk names in the biography plans go with [lu#13929](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13929).

**[lu#14126](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14126)** (completed)
> [lu#14133](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14133) landed all seven fixes and measurements. 48 dictionary tools were compared in 65 cases without a difference. Warm `verify_word` became slightly slower, which is tracked in [machinery#3072](https://github.com/agentic-machinery/machinery/issues/3072); phases 1 to 3 are in [lu#14127](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14127).

**[lu#14145](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14145)** (completed)
> The word-form table and the empty family entry are gone, and the three language points are settled with reasons ([lu#14156](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14156), [lu#14178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14178)). The series check covers every biography and finds nothing.

**[lu#14146](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14146)** (completed)
> The page has three open questions, the correct spelling of Khlibovska and no Wikipedia notes ([lu#14153](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14153), [lu#14188](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14188), [lu#14193](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14193)). Note codes in the Markdown export are fixed for every biography and checked in CI.

**[lu#14147](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14147)** (completed)
> The page has open questions, stressed words with a source each, and no dictionary dump ([lu#14157](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14157), [lu#14200](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14200)). The series check runs in CI and passes for every biography.

**[lu#14148](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14148)** (completed)
> The closing section is complete, and the repeated photos and wrong map labels are gone ([lu#14159](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14159), [lu#14178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14178)). The series check now finds these defects. Two repeated map stops are left for the decision in [lu#14144](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14144).

**[kube#4827](https://github.com/kube-dojo/kube-dojo.github.io/issues/4827)** (completed)
> Module 3.1 is live since [kube#4849](https://github.com/kube-dojo/kube-dojo.github.io/issues/4849), with a lab proof of 27 blocks and none skipped. An unstable step was fixed in [kube#4856](https://github.com/kube-dojo/kube-dojo.github.io/issues/4856). Its acceptance on the quality record is separate and belongs to [kube#4777](https://github.com/kube-dojo/kube-dojo.github.io/issues/4777).

**[kube#4830](https://github.com/kube-dojo/kube-dojo.github.io/issues/4830)** (completed)
> Module 3.2 is live since [kube#4860](https://github.com/kube-dojo/kube-dojo.github.io/issues/4860). The lab proof passed all 39 blocks, and the source check found no unsupported claim in 34. Its acceptance on the quality record is separate and belongs to [kube#4777](https://github.com/kube-dojo/kube-dojo.github.io/issues/4777).

**[kube#4883](https://github.com/kube-dojo/kube-dojo.github.io/issues/4883)** (completed)
> The status page now shows upgraded and accepted lessons and Daily Dojo packs for each section ([kube#4886](https://github.com/kube-dojo/kube-dojo.github.io/issues/4886)). The numbers come from the records, and a lesson that changes after acceptance stops counting. The page description still mentions flags and will be corrected with the next change to that page.

**[lu#9178](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9178)** (not planned)
> Duplicate of [eval#102](https://github.com/learn-ukrainian/ukrainian-llm-eval/issues/102), which holds the same 36-cell comparison. The writing pilot moved to [lu#13212](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13212). Claude Sonnet 5.5, named in the title, is retired.

**[lu#13905](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13905)** (not planned)
> Obsolete: this map described the lessons of A1 draft 4, which [lu#14113](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14113) replaced. The new A1 course is built in [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110).

**[lu#13989](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13989)** (not planned)
> Obsolete: [lu#14113](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14113) removed the plans of both trial lessons, and [lu#14002](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14002) and [lu#14060](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14060) closed without a merge. Lesson 1 continues in [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110).

**[lu#13855](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13855)** (not planned)
> Obsolete: the A1 lesson plans whose row counts the prompt should show were removed in [lu#14113](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14113). The proposed fix, [lu#13870](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13870), closed without a merge. A new lesson plan format would need its own card.

**[lu#4387](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4387)** (not planned)
> Merged into [lu#12166](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12166), which is now the only Atlas epic. This one reached the limit of 100 child issues. The open children [lu#8329](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8329) and [lu#11943](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11943) moved there.

**[lu#10709](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/10709)** (not planned)
> Merged into [lu#12166](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12166). This was a container for extra Atlas issues, and its last open one, [lu#11361](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/11361), moved there.

**[lu#12239](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12239)** (not planned)
> Merged into [lu#13882](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13882). This epic reached the limit of 100 child issues; [lu#12880](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12880) and [lu#14207](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14207) moved there.

**[lu#12504](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/12504)** (not planned)
> Merged into [lu#13882](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13882). This epic reached the limit of 100 child issues; [machinery#14](https://github.com/agentic-machinery/machinery/issues/14), [lu#13212](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13212) and the open leftovers from its text moved there.

**[lu#13506](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13506)** (not planned)
> Merged into [lu#13285](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13285). Items 4 to 7 landed in [lu#13512](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13512) and [lu#13536](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13536); items 1 to 3 moved there.

**[lu#14139](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14139)** (not planned)
> Merged into [lu#14138](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14138). The census landed in [lu#14142](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14142) with 1,538 files. The decisions on outdated files moved there, because they need the new docs model.

**[lu#9582](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9582)** (not planned)
> Merged into [lu#14110](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14110). The word inventory and the choice of meanings landed ([lu#9677](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9677)). The new A1 course has its own checked word list, and the rule that a lesson uses only listed words moved there.

**[lu#14149](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14149)** (not planned)
> Merged into [lu#14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219). Both biographies are finished and accepted ([lu#14160](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14160), [lu#14161](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14161)). Four further checks for the whole series moved there.

**[lu#14258](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14258)** (not planned)
> Merged into [lu#14219](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14219). The study and the check for changed lesson text landed in [lu#14259](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14259) and [lu#14262](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14262). The KubeDojo command moved to [kube#4882](https://github.com/kube-dojo/kube-dojo.github.io/issues/4882).

**[kube#4106](https://github.com/kube-dojo/kube-dojo.github.io/issues/4106)** (not planned)
> Merged into [kube#4104](https://github.com/kube-dojo/kube-dojo.github.io/issues/4104). Module 0.4 is already accepted as one page, and the planned cuts no longer fit it. The result of that pilot decides whether it is split.

**[kube#4108](https://github.com/kube-dojo/kube-dojo.github.io/issues/4108)** (not planned)
> Merged into [kube#4080](https://github.com/kube-dojo/kube-dojo.github.io/issues/4080). The pack coverage report is part of the census there.

**[kube#4110](https://github.com/kube-dojo/kube-dojo.github.io/issues/4110)** (not planned)
> Merged into [kube#4080](https://github.com/kube-dojo/kube-dojo.github.io/issues/4080). The rule was decided there on 22 December, and the check that enforces it moved there.

## Going lower needs decisions

My recommendation is to answer "not now" to these nine, which would leave 153 open. Each can be opened again when it is needed.

| Issue | Why not now |
| --- | --- |
| [lu#4384](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/4384) | Parked since 12 October. Nothing can start without a decision to host accounts; the merged sync code stays unused and harmless |
| [lu#8312](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/8312) | Parked since 12 October. Sourced meanings ([lu#14025](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14025)) help learners more than more thin pages. Close [lu#13740](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13740) and [lu#13741](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13741) with it |
| [lu#9233](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9233) | Keyword search by base form found the right passage for 79% of 19 inflected queries, exact search for 5%. Open one small issue to build that instead |
| [lu#14066](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14066) | Not started, and no lesson or page waits for it. Pin the 1.x version first: machinery records it as unknown |
| [lu#14177](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14177) | Spare-capacity work by its own text. The report on `main` shows less coverage than the present source: 84 of 200 words against 135 |
| [kube#4120](https://github.com/kube-dojo/kube-dojo.github.io/issues/4120) | Asked on 4 December without an answer. It only makes sense once three pilot pages are reserved |
| [kube#4429](https://github.com/kube-dojo/kube-dojo.github.io/issues/4429) | Parked by its own text, and no rule for old saved progress has been proposed |
| [kube#4430](https://github.com/kube-dojo/kube-dojo.github.io/issues/4430) | Parked. The site already exports reading progress, though not Daily Dojo results |
| [kube#4431](https://github.com/kube-dojo/kube-dojo.github.io/issues/4431) | Parked. The 297 missing units in [kube#4880](https://github.com/kube-dojo/kube-dojo.github.io/issues/4880) matter more than a new question type |

Six closed issues had an unmet criterion on 22 December: [lu#9160](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/9160), [lu#13562](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/13562), [lu#14109](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14109), [kube#2310](https://github.com/kube-dojo/kube-dojo.github.io/issues/2310), [kube#4005](https://github.com/kube-dojo/kube-dojo.github.io/issues/4005) and [kube#4100](https://github.com/kube-dojo/kube-dojo.github.io/issues/4100). Only [lu#14109](https://github.com/learn-ukrainian/learn-ukrainian.github.io/issues/14109), the old A1 addresses, was checked again today; it still has no owner.

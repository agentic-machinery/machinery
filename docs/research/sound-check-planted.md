# Does the sound check notice a wrong recording?

Date: 2026-12-26 (UTC). For `claude-cto`, for [#3535](https://github.com/agentic-machinery/machinery/issues/3535), measure 3 of the postmortem. Measured on `learn-ukrainian.github.io` at `91c94926d51`. Nothing in the lesson, its page or the check was changed.

**Result:** mostly yes. Of 81 recordings with a planted fault, the check of a lesson stopped 71 and let 10 through. Another word, one changed sound, silence, two words and a very low volume were always stopped. It misses two things:

- **An end that is cut and then faded out:** 6 of 10 got through. Of the 10 hard cuts the models themselves noticed 3; the other 7 were stopped only because the file ends loudly.
- **A wrong stress:** 4 of 17 got through.

Of 43 good recordings it questioned 2 and called none wrong. A person had already settled both.

**Recommendation:** add the ending rule (repair 1) now. It stops all 44 planted cut ends in two sets; today's check stops 22. It also points at three recordings prepared for lesson 3 that a person should hear. Do not decide on the stress rule (repair 2) yet. First a person must confirm that the ten missed stress cases sound wrong. Even then its fair test is small: on natural words it found 3 of the 6 wrong stresses that today's check missed.

## How the check works

There are two ways in:

| | Lesson check | List check |
| --- | --- | --- |
| Command | `scripts.a1_course.check N --receipts` | `scripts.a1_course.vowels list.tsv` |
| Used for | the finished lesson; its answers go into `receipt.json` | choosing a replacement ([repair-page.md](https://github.com/learn-ukrainian/learn-ukrainian.github.io/blob/main/docs/runbooks/repair-page.md)) |
| Listens with the two models | yes | yes |
| Measures silence, volume, a late start and a hard cut | yes | **no** |

Both models are free and run without a paid service:

- `Yehor/w2v-xls-r-uk` writes letters and knows no words. The check compares the recording with the word and with each spelling one sound away. It also measures и and і.
- `mouseyy/uk_wav2vec2_with_stress_mark` compares the marked stress with the same word stressed elsewhere.

**Wrong** stops the lesson. **Doubtful** stops it until a person has listened. Both count as stopped here.

## The planted set

I made 124 cases from the 71 recordings of lesson 1: 81 with a fault, 30 untouched originals and 13 with a harmless edit. The harmless edits show whether the editing itself causes alarms. The expected answers were written down and frozen at 21:34:20 UTC, before the check heard anything (`expected.tsv`, SHA-256 `03e5e9c671a2…5133e`). Every planted file was saved again, so the check could not recognize it as a copy of another file.

Then the unchanged code listened and judged. Each case took the place of its recording in a stand-in page with all 71 recordings.

| Kind of fault | Cases | Wrong | Doubtful | **Missed** | Missed by the list check |
| --- | ---: | ---: | ---: | ---: | ---: |
| Another word | 8 | 8 | 0 | **0** | 0 |
| Similar word, one sound changed | 16 | 14 | 2 | **0** | 0 |
| End cut off, hard | 10 | 10 | 0 | **0** | 7 |
| End cut off, then faded out | 10 | 2 | 2 | **6** | 6 |
| Wrong stress, sound changed | 11 | 1 | 6 | **4** | 4 |
| Wrong stress, mark moved on the page | 6 | 0 | 6 | **0** | 0 |
| Silence, hiss, or a second of silence first | 5 | 5 | 0 | **0** | 1 |
| Two words, or the word twice | 10 | 7 | 3 | **0** | 0 |
| Very low volume, 10 to 40 dB down | 5 | 5 | 0 | **0** | 5 |
| **All faults** | **81** | **52** | **19** | **10** | **23** |

| Good recordings | Cases | Wrong | Doubtful (false alarm) |
| --- | ---: | ---: | ---: |
| Untouched | 30 | 0 | 2 |
| Harmless edit | 13 | 0 | 0 |

- **The two false alarms** are `таксі́` (stress) and `Ду́же приє́мно!` (no measured і for this speaker).
- **Ten of the 16 similar words are real recordings,** such as `кит` for `кіт`, `син` for `сир` and `вона` for `вода`. In the other six I replaced a vowel.
- **`вода`/`вона` is only doubtful,** in both directions. The list of near sounds has no д/н, so only the general comparison catches it.
- **One wrong stress was stopped for another reason:** the check read `та́то` as two words. The stress rule itself found 12 of the 17.

**Time and cost.** 124 recordings took 111 seconds in three parallel parts, with 444 seconds of processor time. Once the models are loaded, one part needs about 2 seconds for a recording. The second set of 34 took 31 seconds. No paid model was used: 0 euros.

## Repairs, each with its measured effect

To avoid fitting a rule to one set, I froze a second set of 34 cases on mostly other words (24 faded cuts, 10 wrong stresses; SHA-256 `2da804673748…a6fe`). It was harder: today's check stopped only 12 of the 34. I also used good recordings that neither set contains: 77 from the unpublished lessons 2 to 4 and 274 raw downloads.

### 1. Listen to how the word ends (for faded cuts): do it

A voice dies away; a cut does not. For words that end in a vowel or in в, й, л, м, н, р, measure the time from the last moment within 20 dB of the loudest one to the first moment 45 dB below it. If it is 40 ms or less, the recording is **doubtful**. This is one more number in `measure()` and one rule. No model is needed.

| | Today | With the rule |
| --- | ---: | ---: |
| Cut ends stopped, first set | 14 of 20 | **20 of 20** |
| Cut ends stopped, second set | 8 of 24 | **24 of 24** |
| New alarms, 43 good cases of the first set | | 0 |
| New alarms, raw downloads with such an ending | | 1 of 220 |
| New alarms, lessons 2 to 4 with such an ending | | 3 of 60 |

- **The three from lessons 2 to 4 may be real faults.** `odne.mp3`, `dvi.mp3` and `odna.mp3`, on the branch of lesson 3, stop only 33 to 46 dB below their loudest moment, while the voice is still fading. A person should hear them.
- **The limit moved once.** I fixed 50 ms before making the second set. It caught the same cuts but also raised 10 of 220 and 9 of 60 alarms, so I propose 40 ms. The alarm counts in the table are therefore not an independent test of 40 ms: six of the 60 recordings from lessons 2 to 4 lie just above it, at 50 ms.
- **Limit of the rule:** it weakens with long fades. In eight test words it caught 7 fades of 150 ms, 5 of 200 ms and 2 of 300 ms.

### 2. Compare the strength of the vowels (for stress): promising, hear the cases first

The stress model knows many words and tends to hear the usual stress. In the second set its rule found only 2 of 10 wrong stresses. The addition: if another vowel carries over 5 dB more energy (loudness times length) than the marked one, the recording is **doubtful**. The first model already gives the place of each letter.

| | Today | Lower limit of the model (−10) | With the vowel rule |
| --- | ---: | ---: | ---: |
| Wrong stress stopped, first set | 13 of 17 | 16 of 17 | **17 of 17** |
| Wrong stress stopped, second set | 4 of 10 | 5 of 10 | **10 of 10** |
| Natural words, mark moved to another vowel | 81 of 87 | 83 of 87 | **84 of 87** |
| Natural words, right mark, questioned | 5 of 66 | 11 of 66 | **5 of 66** |

**Do not read the first two rows as proof.** I planted those stresses by changing length and loudness, which is what the rule measures. The natural words are the fair test: the rule found 3 of the 6 that the model missed, without a new alarm. Alone it finds only 34 of 87, so it can only support the model. Lowering the limit of the model instead doubles the false alarms. The raw downloads could not test this rule, because nobody has marked their stress.

### 3. Measure in the list check too

The list check never calls `measure()`, so 23 faults look good there. The lesson check stops 13 of them later, so they cost time but do not reach a reader.

| Added to the list check | Missed, of 81 |
| --- | ---: |
| Today | 23 |
| Hard cut and late start | 15 |
| Also repair 1 | 9 |

Neither adds an alarm on the 43 good cases. The 9 are four wrong stresses and the five quiet files.

**Print the volume only as a note,** "level this file first". It would point at all five quiet files, but also at 115 of the 274 raw downloads, which are not levelled yet. As a reason to stop it would be wrong there.

### What both rules change in the receipts

Both add a number for each recording. Old receipts do not have it, so the lessons need one new run with `--receipts`. Another word, one changed sound, silence and two words need no repair: nothing was missed.

## What this does not prove

- **No person has listened to the planted files.** I built them by measured cuts and edits. Some missed cases may not sound wrong, above all the changed stresses. `missed-to-hear.html` plays the 32 cases missed in both sets, with one question each.
- **The numbers are small.** With 5 to 16 cases of a kind, "none missed" does not mean "never misses".
- **Only recordings of this course were tested,** most of them by one speaker. The check still does not hear an unnatural tune or a strange voice.
- **The pair rule** (`кіт`/`кит` in one exercise) was not needed: each swapped file was already wrong by itself.

## Where the material is

In the artifacts folder of task `cto-pmsound1`, outside Git: all planted files, both frozen lists, what the models heard, the verdicts, the scripts and the listening page. The recordings belong to their speakers and are not published again here.

# Evidence for a Ukrainian lesson moonshot

## Define the goal and protect the curriculum

For a goal such as "write a better module", state what the learner should do better. For
example, target a 20 percentage-point gain on the same frozen set of held-out transfer tasks
with the same scoring rule. If the goal is editorial preference, use a frozen rubric and a
target such as four candidate wins out of five lesson pairs. Report preference as preference.

Protect the approved plan, outcomes, progression, target CEFR, required activities, and
immersion rules. Preserve A1 English support and the applicable lesson-band prohibitions.
Apply the project curriculum checks to the candidate revision. For A1, run the target
repository's executable checks for its A1 policy, including the applicable immersion band and
prohibitions from `IMMERSION_POLICIES` and `compute_immersion_band()` where that policy lives.
Keep command output and the revision checked. If an applicable rule lacks an executable check,
surface that gap in the needs list and block A1 completion until it can be verified by code.

## Prove the whole page and compare

1. Author in Ukrainian using Sources MCP as the authority. Look up forms and any facts about
   usage, stress, spelling, or meanings before using them. Apply the facet-specific authorities
   from [verify-ukrainian](../../verify-ukrainian/SKILL.md) and rules core P5 and P9. Save the
   lookup evidence and mark unresolved items `<!-- VERIFY -->`.
2. Check the exact final page, including examples, headings, glosses, feedback, and exercises.
   Inventory its word forms, target vocabulary, and phrases needing review. Run page-wide
   VESUM, Russian-shadow, and applicable phrase checks, and resolve suspicions with the
   Russianism, calque, and surzhyk procedures in `verify-ukrainian`. Record checked and total
   items and the exact revision. An unresolved required check blocks approval.
3. Gate both author and required reviewers on a positive recorded `sources_mcp_call_count`
   from their runs and receipts that show item coverage and the required lookups. Stop on an
   unknown or zero count. The count proves tool use. The captured results support the language
   judgments. Model knowledge and a web fallback cannot satisfy the Sources gate.
4. Have the curriculum owner judge the first baseline/candidate comparison against the frozen
   rubric on the same learner task before extending the method to more lessons. Record their
   preference and reasons, including ties. Keep the owner judgment separate from the
   held-out result and the formal Ukrainian review. If the owner cannot judge, stop the rollout.

## Route the work

Use rules core P2 for authoring. Route fresh-build lessons to Gemini 4 Neon High through
native AGY with Sol review per the fresh-build rule. For other Ukrainian writing use an
eligible P2 seat with Sources on a supported harness and level.

Resolve the exact-head independent reviewers through the
[Ukrainian review profile](../../review-loop/references/ukrainian.md). Use its quorum and
author-family exclusions. The eligible models are Gemini through native AGY, GPT via the
qualified Sol route, and native Opus 5.5 with Sources. Each qualified reviewer must have working
Sources MCP and run `verify_words`, `query_cefr_level`, and `check_russian_shadow`, plus the
applicable facet and seminar checks. Preserve the tool receipts and the formal verdict for each
required seat.

# `ukrainian` review profile

For every change to learner-facing Ukrainian (lessons, modules, plans, practice decks, word
cards, dataset rows). Reviewers apply [policy §3](policy.md#3-findings) with the applicable
learner contracts stated in the brief. The author identifies those contracts from
`agents_extensions/shared/rules/ukrainian-linguistics.md` §8.

## Seats

- **Reviewers are independent and outside the author's family.**
  Each named seat reviews the same exact head from the same frozen brief without another seat's findings.

| Author families | Required approvals |
| --- | --- |
| Missing or unresolved attribution (evaluated first) | Gemini and Sol, with any attested author family excluded (historical pair rule) |
| OpenAI alone | One from Gemini or native Opus 5.5 |
| Google alone | One from Sol or native Opus 5.5 |
| Anthropic alone | Gemini and Sol |
| Two-family authorship (any pair of OpenAI, Google, Anthropic) | The one remaining eligible family (OpenAI+Google: native Opus 5.5; OpenAI+Anthropic: Gemini; Google+Anthropic: Sol), approving the entire exact head with Sources MCP evidence and full item coverage |
| All three (OpenAI, Google, Anthropic) | Fails closed (`no-independent-ukrainian-seat`): no eligible independent Ukrainian review seat remains |
| Other attested author families | Two independent eligible reviewer families |

- Seat eligibility comes from the policy seat roster (`google`, `openai`, `anthropic`), never from live route health.

- Every seat uses the Sources MCP and `verify-ukrainian`. Call `verify_words`,
  `query_cefr_level` and `check_russian_shadow`, plus the facet tools as applicable.
- A sampled second seat excludes both the writer's and first reviewer's families.
  Resolve it with `--review-profile ukrainian --first-seat-model <model>`.
- A reply too long for one answer is split into chunks of at most 250 answer rows, never splitting an activity. The seat's verdict is the union of its chunks. Further chunks of a head that was already dispatched open no new budget round.
- When the brief declares an item denominator, build each chunk with `split_item_chunks` and `build_item_packet` (`lu_machinery.review.review_contract`) and put the output of `render_item_packet` in the brief. The packet supplies the frozen item text, character offsets, pointers, state counts and coverage set. The recorder stores coverage and the denominator with each verdict. Only a Ukrainian-profile chunk adds coverage toward a seat. The gate approves the head only when every required seat's recorded APPROVE coverage equals the denominator and no non-void rejection is recorded at that head.
- The Ukrainian profile excludes Grok and Cursor.
- Use `closeout_cli resolve-reviewer --review-profile ukrainian` to select an eligible seat. The table sets the approval count.
  Dispatch each seat with `--review-profile ukrainian` and record each verdict.
  `freeze --review-profile ukrainian` only stores a behavior-proof carrier.
  `closeout_cli behavior-proof receipt` then writes the receipt from the live
  pull-request comments. The receipt copies the contributing recorded cross-family
  chunks; it does not select a reviewer and it is not the review of record. A
  seat is complete only when its chunk union equals the denominator. The
  receipt target SHA is the PR head. Learner-page execution on a local merge of
  that head is recorded separately.

## Ukrainian review with a frozen item packet

Return one fenced `ukrainian-item-judgments` block and leave the rest of the reply empty.
The recorder derives the verdict from the item rows. The block contains a JSON object
with `"schema": "ukrainian-item-judgments.v1"` and an `items` array. Include one row for
each id in the packet's coverage set. Each row has four string fields.

- `id` is the exact id from the packet.
- `verdict` is `APPROVE`, `REQUEST_CHANGES`, `BLOCKED` or `UNKNOWN`. An `UNKNOWN` row adds no coverage.
- `finding` states the finding, or `none` when there is none. A semicolon-separated
  `finding` clause naming a source term — source acronyms (`VESUM`, `ULIF`, `PULS`, `SUM-<N>`,
  `ESUM`, `GRAC`, `CEFR`, matched case-insensitively outside lowercase CLI flag arguments),
  named authorities (`Pravopys`, `Zabolotnyi`, `Bolshakova`, `Prystinska`,
  `Antonenko`, `Grinchenko`, `Wikipedia`, `slovnyk`, or Cyrillic equivalents), a Sources tool name,
  structured POS tags (`noun:anim:...`), `rule <N>`, `§ <N>`, page citations (`page <N>`, `p. <N>`,
  `pp. <N>`, `с. <N>`, `стор. <N>`), `soft-group`/`hard-group`, `source:`/`citation:`/`reference:`
  markers, Cyrillic dictionary/rule/tag terms, or a Ukrainian word paired with a gloss — must be a
  literal excerpt of captured output. Put source excerpts in `sources`.
- `sources` contains semicolon-separated excerpts, or `none`. Keep words, punctuation, quote marks,
  Markdown emphasis marks and backticks as captured. For an approval, each excerpt must be literal
  captured Sources output.

The recorder trims each semicolon-separated clause; an evidence `quote` or `expected` text is used
whole. The excerpt must then occur in the captured output as written, with one allowance. On both
sides, a line break with the spaces and tabs around it counts as one space. A captured line break and
its indentation may therefore be written as one space. Copy JSON with its spacing as captured, for
example `"lemma": "щодня", "pos": "adv"` from indented output.

Two edge rules apply to the excerpt. First, a `sources` clause, a source-naming clause, and a `quote`
or `expected` that names a source term cannot have a Unicode alphanumeric character or underscore
beside it in the output: `CEFR` does not match inside `xCEFRx`. Second, when the excerpt starts or ends
with a digit character (Python `str.isdigit()`, which includes superscript digits), the output cannot
have a decimal digit next to that end, directly or across one point or comma: `0` and `8` do not
match inside `0.8`. The recorder parses neither signs nor exponents and applies only these adjacency
rules. Any other change inside the excerpt, such as a different word, tag, number or mark, or a space
added or removed away from a line break, fails.

Prose outside `sources` is checked by semicolon clause. A clause that names a source term is one
claim, supported when the whole clause occurs literally in captured output, or else when every one of
its sentences, paragraphs and list items (a list marker is not part of a claim) uses a result form
below. A literal excerpt is never matched in parts. A note on code, CI or tests is not a claim when its
paragraph or list item starts with `Code: `, `CI: ` or `Tests: `, it names no source term, contains no
Ukrainian word, and each of its sentences is one operational fact: a count in a state
(`12 tests passed, 0 failed`, `1 commit added since <sha>`), or the status of a code span (a single
token in backticks), run, job, CI Gate, head or commit (`` `x.py` was changed ``, `run 123 passed`,
`the CI Gate passed on <sha>`). Any other labelled paragraph stays part of its clause. A split never
falls inside a source citation, a word-gloss pairing or a quoted `check_text` scope.

A result-form sentence reports results in one of these forms only, joined by `, and`, with nothing
before the first tool name. Each form is checked against every captured call
of the review, not only the receipts a row cites:

- `verify_words found <word>, <word> and <word>`: some call found each word, and no call that
  checked it failed to find it.
- `check_russian_shadow returned no Russian match for <words>`, or `for any of them` to mean the words
  named earlier in the sentence: each word has a call, and every call for it returned
  `matches_russian: false`.
- `check_text returned no problems` or `check_text returned no problems or suspicions`, with nothing
  after it. It covers every `check_text` call in the review: each must have returned an empty
  `problems` list (and `suspicions` list), and its summary must count none (`problems_per_check` all
  zero, and `suspicions_count` zero), because the lists are capped together.
- The same `check_text` form followed by `for "<text>"` (or `“<text>”`, `«<text>»`) covers only the calls
  whose checked text contains that quoted text as written (whitespace runs count as one space; the
  quote may span lines): each must have returned the empty lists and zero counts, and at least one
  must show its whole text. Every `check_text` call must show its text; a call without one, or a text
  the capture cut short whose kept part lacks the quote, refuses the claim, and a cut text never
  supports it alone. Use it when another call returned a problem.

Words are compared in composed form and without stress marks, case or apostrophe differences,
against each call's own JSON result (its `structuredContent` or a text block that is one JSON object),
whichever seat captured the call. Any other wording needs a literal excerpt, and `sources` excerpts are always literal.

For a bound attempt, include an `evidence` array on the row. Every item `evidence` entry must
have a receipt id (`receipt_id`) and a non-empty `quote`. The `quote` inside an item `evidence`
entry quotes captured Sources output from that receipt. For an unbound review, omit
`evidence` unless you know the captured receipt id. Query text, call counts, uncaptured
outputs and paraphrases do not support claims. Source-claim checks also apply to UNKNOWN
rows in an APPROVED mixed reply. In that case, an unsupported source claim in an UNKNOWN
row refuses the whole reply (`UKRAINIAN_CLAIMS_UNSUPPORTED`).

The row-level `quote` and `quotes` fields quote the frozen item. Quoted or backtick-delimited
spans in a finding must also occur literally in that item. A mismatch voids an approval's
coverage (`quote-mismatch`). On an APPROVE verdict, validated Ukrainian `sources` excerpts
are checked against captured output instead.
Offsets, counts, pointers, tables or a coverage set in the reply void the chunk
(`reviewer-bookkeeping`) and do not count.

## Ukrainian review without a frozen item packet

Start with one standalone verdict line. Use `VERDICT: APPROVE`, `VERDICT: REQUEST_CHANGES`
or `VERDICT: BLOCKED`. Follow it with one fenced `json` object. Put findings and their
repository-relative citations, or the reason the review is blocked, in the `summary` string.
Put literal captured Sources excerpts, separated by semicolons, in the `sources` string.
Use `none` for that string when the reply makes no source claim. Keep source excerpts in
`sources` and retain their punctuation. Any semicolon-separated clause in `summary`
that names a source term from the trigger list above (source acronyms outside lowercase CLI flag
arguments, named authorities, Sources tool names, structured POS tags, `rule <N>`, `§ <N>`, page
citations, `soft-group`/`hard-group`, `source:`/`citation:`/`reference:` markers, Cyrillic
dictionary/rule/tag terms, or a Ukrainian word paired with a gloss) is checked by sentence as for
item-packet findings above: each claim clause occurs literally in captured output, or each of its
sentences uses one of the result forms.
A bound attempt can cite the captured receipt in an `evidence` array. Each entry contains
`receipt_id` and a literal `quote` from that receipt's output.
The verdict line and this object are the entire reply.

## Findings

Put the applicable bindings and facet-specific Sources tools in the brief.
A language defect blocks with the citation that verifies it. A pedagogy blocker
cites the binding clause and the learner-facing evidence of its breach.
If a required Sources check is unavailable, name the missing check in `BLOCKED`.
An allegation unconfirmed by available tools has no blocking finding.

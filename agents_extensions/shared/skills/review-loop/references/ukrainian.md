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
| Missing or unresolved attribution (evaluated first) | Gemini 4 Neon and native Opus 5.6, with any attested author family excluded |
| Google alone | Native Opus 5.6 (1 approval; neither Astra nor Grok 5 judges Ukrainian) |
| Anthropic alone | Gemini 4 Neon (1 approval) |
| OpenAI alone or other single concrete family | Gemini 4 Neon (1 approval; native Opus 5.6 is the reserve when Neon is unavailable) |
| Two-family authorship with one eligible seat remaining (OpenAI+Google: native Opus 5.6; OpenAI+Anthropic: Gemini 4 Neon) | That one remaining eligible family, approving the entire exact head with Sources MCP evidence and full item coverage |
| Google + Anthropic (or all three: OpenAI, Google, Anthropic) | Fails closed (`no-independent-ukrainian-seat`): no eligible independent Ukrainian review seat remains |

- Seat eligibility comes from the policy seat roster (`google`, `anthropic`), never from live route health. GPT-6.2 Sol reviews nothing any more (#4322); old Sol verdicts stay readable and valid for what is merged. Neither GPT-6.3 Astra nor Grok 5 judges Ukrainian.

- Every seat makes the Sources calls of rules core P2, plus the facet tools as applicable.
- A sampled second seat excludes both the writer's and first reviewer's families.
  Resolve it with `--review-profile ukrainian --first-seat-model <model>`.
- A reply too long for one answer is split into chunks of at most 250 answer rows, never splitting an activity. The seat's verdict is the union of its chunks. Further chunks of a head that was already dispatched open no new budget round.
- When the brief declares an item denominator, build each chunk with `split_item_chunks` and `build_item_packet` (`lu_machinery.review.review_contract`) and put the output of `render_item_packet` in the brief. The packet supplies the frozen item text, character offsets, pointers, state counts and coverage set. The recorder stores coverage and the denominator with each verdict. Only a Ukrainian-profile chunk adds coverage toward a seat. The gate approves the head only when every required seat's recorded APPROVE coverage equals the denominator and no non-void rejection is recorded at that head.
- The Ukrainian profile excludes Grok and Cursor.
- The table sets the approval count. Resolve and dispatch each seat with `--review-profile ukrainian`, and record each verdict.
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
- `finding` is prose. State the finding or write `none`. Use the separate fields below for evidence.
- `sources` contains semicolon-separated excerpts, or `none`. Keep words, punctuation, quote marks,
  Markdown emphasis marks and backticks as captured. For an approval, each excerpt must be literal
  captured Sources output.

The recorder trims each semicolon-separated clause; an evidence `quote` or `expected` text is used
whole. The excerpt must then occur in the captured output as written, with two narrow allowances.
First, on both sides, a line break with the spaces and tabs around it counts as one space, so a
captured line break and its indentation may be written as one space. Copy JSON with its spacing as
captured, for example `"lemma": "щодня", "pos": "adv"` from indented output. Second, when captured
Sources output is JSON-serialized with escapes (`\uXXXX`, `\"`, `\\`), Unicode escapes inside JSON
string literals are decoded without changing JSON structure, spacing or syntax escapes, and a
non-member verbatim excerpt may match inside a single decoded JSON string value without joining
across fields, words or calls. A JSON member fragment (such as `"pos": "noun"`) still matches only
actual JSON structure, never text hidden inside a string value.

Two edge rules apply to the excerpt. First, a `sources` clause, a source-naming clause, and a `quote`
or `expected` that names a source term cannot have a Unicode alphanumeric character or underscore
beside it in the output: `CEFR` does not match inside `xCEFRx`. Second, when the excerpt starts or ends
with a digit character (Python `str.isdigit()`, which includes superscript digits), the output cannot
have a decimal digit next to that end, directly or across one point or comma: `0` and `8` do not
match inside `0.8`. The recorder parses neither signs nor exponents and applies only these adjacency
rules. Any other change inside the excerpt, such as a different word, tag, number or mark, or a space
added or removed away from a line break, fails.

Explain the decision in `summary` or `finding`. Page numbers, tool names and other references
in the explanation neither supply evidence nor require a verbatim match. For existing reviews with
an explicit `claim` field, the recorder still checks its source assertions against captured output
or the following result forms. Inside that legacy field, a note is separate when it starts with
`Code: `, `CI: ` or `Tests: `, has no source term or Ukrainian word, and each of its sentences is
one operational fact such as a test count. No such labels are needed in summaries or findings.

A result-form sentence reports results in one of these forms only, joined by `, and`, with nothing
before the first tool name. Each form is checked against every captured call
of the review, not only the receipts a row cites:

- `verify_words found <word>, <word> and <word>`: some call found each word, and no call that
  checked it failed to find it.
- `check_russian_shadow returned no Russian match for <words>`, or `for any of them` to mean the words
  named earlier in the sentence: each word has a call, and every call for it returned
  `matches_russian: false`.
- `check_text returned no problems` or `check_text returned no problems or suspicions`, with nothing
  after it. It takes no scope: it covers every `check_text` call in the review. Each must have returned
  an empty `problems` list (and `suspicions` list), and its summary must count none
  (`problems_per_check` all zero, and `suspicions_count` zero), because the lists are capped together.

Words are compared in composed form and without stress marks, case or apostrophe differences,
against each call's own JSON result (its `structuredContent` or a text block that is one JSON object),
whichever seat captured the call. Any other wording needs a literal excerpt, and `sources` excerpts are always literal.
When a provider writes a long Sources reply to a file and leaves only a shortened preview in its
stream, the recorder reads the full reply only from this review run's verified relay capture, its
retained `.tool-results.json` export, or its own host-owned per-task capture directory (within a
bounded size limit, never reading reviewer-writable artifacts, shared `logs/`, symlinks, or
arbitrary host paths). If a required Sources reply is truncated, unreadable, oversized, or outside
those bounds, the recorder fails closed with `captured_output_truncated_or_offloaded` rather than
accepting a partial preview.

For a bound attempt, include an `evidence` array on the row. Every item `evidence` entry must
have a receipt id (`receipt_id`) and a non-empty `quote`. The `quote` inside an item `evidence`
entry quotes captured Sources output from that receipt. For an unbound review, omit
`evidence` unless you know the captured receipt id. Query text, call counts, uncaptured
outputs and free-form paraphrases outside the fixed result forms above do not support claims;
`sources` excerpts and `evidence` `quote` strings are always literal. Source-claim checks also apply to UNKNOWN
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
`sources` and retain their punctuation. The summary is prose and contributes no source evidence.
Leave out the item fields `quote` and `quotes`: without a frozen packet nothing can check them.
A bound attempt can cite the captured receipt in an `evidence` array. Each entry contains
`receipt_id` and a literal `quote` from that receipt's output.
The verdict line and this object are the entire reply.

## Check the draft during the review

Before replying, run `check_ukrainian_draft` in the same review. Give it the complete draft and
the original results visible from this review’s Sources calls. For an item review, pass the frozen
packet from the brief as `packet` after reading it with `parse_item_packet`. Use receipt IDs
from the calls when available. For unbound calls with no receipt IDs, number the results locally
and omit `evidence` from the draft. Here is a shell example with illustrative values.

````bash
.venv/bin/python -I - <<'CHECK'
import json
from lu_machinery.review.review_contract import check_ukrainian_draft
fields = {"summary": "The index refers to pages 17 and 274.", "sources": "Contents, page 17"}
draft = "VERDICT: APPROVE\n```json\n" + json.dumps(fields) + "\n```"
events = [{"receipt_id": "1", "tool": "search_text", "arguments": {"query": "index"},
           "result": "Contents, page 17"}]
print(check_ukrainian_draft(draft, events))
CHECK
````

An empty tuple means the draft passed. A rejected copy identifies the excerpt and the reason.
Correct the copy from the original output and check the same draft again before replying.
Keep the verdict and findings intact. When evidence is unavailable, state the gap in a blocked
review. The local result grants no approval. The recorder independently checks the sealed reply
against the runtime’s own captures, including the receipt and attempt binding.

## Findings

Put the applicable bindings and facet-specific Sources tools in the brief.
A pedagogy blocker cites the binding clause and the learner-facing evidence of its breach.
If a required Sources check is unavailable, name the missing check in `BLOCKED`.
An allegation unconfirmed by available tools has no blocking finding.

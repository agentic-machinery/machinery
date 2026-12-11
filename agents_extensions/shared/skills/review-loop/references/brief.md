# Review brief for a review-loop round

Use the [brief template](../../drive-epic/references/review-merge-cleanup.md#review-brief-template-10665).
The reviewer receives the completed brief, policy §3 and the applicable reply schema.

## Required brief contents (round 1)

State the exact head and merge-base, profile, catalog risk, branch author models,
round and admission's `final_round` flag. Freeze the acceptance criteria, scope,
non-goals and dispositions. For an authorized successor PR, include its predecessor, scope,
and any unresolved finding IDs.

Name the supported invocation, data and who can influence inputs. Include the
targeted exact-head results or relevant CI excerpts with run IDs and name any
checks still pending. Name the tests the diff adds or changes, so the reviewer checks that each
new test names its defect class and that none is low-signal
([policy §3 rule 6](policy.md#3-findings)). The Ukrainian
brief identifies the binding learner contracts and applicable exceptions from the
merge-base's Ukrainian rules.

## Judge inputs

A reviewer reads policy §3 with `git show <merge-base>:<path>`. Use the installed
release when the policy is absent from the merge-base. For code and infra replies,
the installed dispatcher release supplies the findings schema. A proposed change
to a judge input is review evidence.

The author runs the installed `closeout_cli checklist` on the exact diff for the
owner map and triggered checks, including judge changes. Keep the checklist as
author preflight. Carry relevant evidence in the brief and escalate failed preflight
to the CTO. The [author checklist](../../local-code-review/local-code-review-checklist.md)
has the command.

## Reply format

For Ukrainian, use the relevant reply contract from the profile in the brief.
Use [the frozen-item reply](ukrainian.md#ukrainian-review-with-a-frozen-item-packet) for
a brief with a frozen item packet and [the generic reply](ukrainian.md#ukrainian-review-without-a-frozen-item-packet)
otherwise.

### Code or infra

The reply is one object matching the [review findings schema](../../../../../lu_machinery/schemas/code-review-findings.v1.schema.json)
from the installed dispatcher release. Set `overall.correctness` to `correct`
for approval (including a reply with only carried non-security P2s outside `security_paths.py`,
follow-ups, or P3s), `incorrect` for blocking findings, or `uncertain` for `BLOCKED`.
Approval requires `overall.review_complete: true` as a JSON boolean.
A new test that does not name the defect class it can fail for, or a new or changed test in a
test-prune category, is a New P2 finding that names the missing class or the category slug
([policy §3 rule 6](policy.md#3-findings)); it is never carried.
For code and infra reviews, only P0, P1, security findings (rule 2), test findings (rule 6), and P2 findings on `security_paths.py` paths block; non-security, non-rule-6 P2 findings outside `security_paths.py` carry in every round (do not hold a PR for extra rounds) and are filed as follow-up tickets by `claude-cto`. A blocking-rated finding still blocks only when it names a real trigger in our system and an origin in this change. Each P0-P2 finding states its `trigger` (actor, entry point, producer, consequence) and its `origin` in those schema fields under [policy §3](policy.md#3-findings) rules 1 and 3; a field without evidence is `null`, never a placeholder. The recorder enforces both rules: any P0-P2 finding without all four trigger fields or without an origin, or with a `pre_existing` origin and `outside_obligation` evidence, is a follow-up that blocks nothing; any non-security, non-rule-6 P2 outside `security_paths.py` carries in every round; and a complete code or infra rejection whose findings are all carried P2s, follow-ups, or P3s is published as APPROVE with them listed as residuals. Security (rule 2) and test (rule 6) findings keep their own rules and block without them. Judge reachability, do not only fill the fields: a finding with no reachable trigger is a P3 note. A location or hand-built value alone does not show reachability for malformed state only our own writers produce, values the upstream API never sends, or a hostile environment no actor can influence (rule 1). List the findings that block first, then the carried P2s, follow-ups, and P3 notes, as the [severity calibration](policy.md#3-findings) shows.

For a critical review or an approval after a security finding, a qualified
`critical_review` seat opens `overall.explanation` with `SECURITY_VERDICT: PASS`
on its own line. That is the only security sign-off declaration in the reply.

If required evidence or a capability is unavailable, use `uncertain`, an empty
findings list and an explanation that names the gap. Use `missing_capabilities`
only where the bound schema permits it. Pending CI evidence needed for a finding
produces an unrecorded reply under [policy](policy.md#recording-the-verdict).

## Delta rounds (round 2 and later)

Keep the frozen outcome, input contract and dispositions. Name both heads, the
fix diff, criteria affected, same-head evidence, budget, `final_round` flag, any
CTO extension receipt, and each earlier ID's disposition and proof.
The reviewer marks each earlier ID resolved or still open and confirms or
contests `not_applicable` with evidence. To contest an outcome label, include
`CONTEST <finding-id>: <reason>` in `overall.explanation`. The brief states the
delta scope and any carry conditions from [policy §4](policy.md#4-convergence).

## Commands a read-only reviewer can run

The dispatcher checks out the exact head and provides the base ref. Use
`git show <merge-base>:<path>` to read judge files and `git diff <merge-base>..HEAD` to inspect
the change. The read-only checkout and Git metadata prevent fetches and other Git writes.
Use one command per call so a denied command does not obscure the result of another.

| Read-only dispatch route | Execution available to the brief |
| --- | --- |
| Native Claude Code | Bash inside the whole-process read-only boundary. Claude's tool policy also denies file edits and selected Git and GitHub writes. |
| Native Codex | Shell inside the whole-process read-only boundary, which provides the filesystem sandbox. |
| Cursor | Shell and file reads inside the whole-process read-only boundary. Cursor denies file writes, selected Git and GitHub write commands, and Sources tools that persist data. |
| Native Grok | Shell and file reads inside the whole-process read-only boundary. Formal review is controlled by `review_scheduler.endpoints.grok.formal_review_eligible`. |
| Native AGY | Shell inside AGY's own bubblewrap boundary, with a read-only checkout and writable scratch. |
| OpenCode (DeepSeek direct or OpenRouter) | Bash and `.venv/bin/python` inside the whole-process read-only boundary. Sources reader tools use the boundary relay, and native `webfetch` uses the public HTTPS proxy. OpenCode denies edit and task tools. |

For Claude, Codex, Cursor, AGY, and OpenCode, name the probes, scripts, or test files the reviewer needs
and ask for their actual output. The boundary makes the project interpreter available at
`.venv/bin/python`. When a test needs the shared pool, check the boundary receipt if pytest
refuses to start. A targeted test command can use
`.venv/bin/python -m pytest -q -p no:cacheprovider tests/x.py`, with temporary output in scratch.

Shell HTTPS goes through the boundary's public egress proxy. The proxy blocks direct GitHub,
host, loopback, and private access. Use admitted GitHub reads through the relay, such as
`gh pr view`, `gh pr diff`, and `gh pr checks`. Inline exact-head CI log excerpts when the
reviewer's relay cannot retrieve them. After a denial, retry once with a literal permitted form
if one exists. If required evidence is still unavailable, name the missing capability.

## Wording that read-only admission accepts

A read-only dispatch refuses a brief in which a sentence or list item starts with a write verb
(#8703). Phrase asks as questions or statements, and quote any brief under review inside a
fenced or `>`-quoted block. Include the verdict and supporting evidence in the result text,
as the template says.

# Review brief for a review-loop round

Fill the [template](../../drive-epic/references/review-merge-cleanup.md#review-brief-template-10665). The
reviewer gets the brief, [policy §3](policy.md#3-findings) and the reply schema.

With [reviewer starts](../../../rules/start-map.md) enabled, the dispatcher supplies
[the reviewer page](../../../rules/reviewer.md). Keep the brief focused on this change and its reply format.

## Required brief contents (round 1)

The template sets the sections. Make sure they hold:

- every author model, the round and `final_round`, and for a successor PR its predecessor and open finding IDs;
- who can influence the input;
- for a machinery change, the page [what we defend against](../../../../../docs/security/what-we-defend-against.md),
  to open before judging a security finding;
- the `PR size` annotation, and the PR's `Size justification` if it has one;
- evidence at this head: run IDs, results and checks still pending. A reviewer that cannot read CI logs, such as
  Codex, needs the output inline;
- tests added or changed, and any temporary proof that was removed, with its output;
- for Ukrainian, the binding learner contracts and exceptions at the merge-base.

## Judge inputs

The reviewer reads policy §3 with `git show <merge-base>:<path>`, else from the installed release, which also
holds the schema. A PR's own edit to a judge input is evidence under review, never the rule. First run the
installed `closeout_cli checklist` ([author checklist](../../local-code-review/local-code-review-checklist.md));
a failed preflight goes to the CTO.

## Reply format

Ukrainian: [with an item packet](ukrainian.md#ukrainian-review-with-a-frozen-item-packet), or
[without](ukrainian.md#ukrainian-review-without-a-frozen-item-packet).

### Code or infra

Include these reply rules in the brief sent to the reviewer.

One object matching the
[review findings schema](../../../../../lu_machinery/schemas/code-review-findings.v1.schema.json):

- `overall.correctness` is `correct` to approve (carried findings allowed), `incorrect` for blocking findings,
  `uncertain` for `BLOCKED`. Approval also needs `overall.review_complete: true`.
- Each P0-P2 finding fills `trigger` and `origin`. A field without evidence is `null`, never a placeholder.
- Approval of a critical review or approval after a security finding requires a security sign-off.
  Only when giving that sign-off, put `SECURITY_VERDICT: PASS` exactly once, alone on the first line
  of `overall.explanation`. Never repeat or mention the label elsewhere in the reply, even in quotes
  or parentheses or with spaces or hyphens in place of the underscore.
- A `BLOCKED` reply omits the label entirely. Use `uncertain` with no findings and name the missing
  capability or evidence in `overall.explanation`. If the schema lists the missing capability, include
  its name in `missing_capabilities`.

## Delta rounds (round 2 and later)

Keep the frozen sections and `Review target: <merge-base>..<head>`. Generate the repeat-review packet with the
installed CLI:

```bash
"$PY" -P -m lu_machinery.review.closeout_cli --state-file "$STATE" repeat-packet \
  --base "origin/$BASE" --prev-head "$PREV_HEAD" --head "$HEAD_SHA" \
  --prev-reply-file "$PREV_REPLY" --repo-root . --brief-only
```

Pass `--dispositions-file "$DISPOSITIONS"` for author labels and evidence (or `--pr "$PR"` when the earlier
reply is published in full on GitHub), and add `--protection-boundary-changed` if the repair alters a
protection boundary.

- **Use `git range-diff`, never a plain `git diff <prev-head>..<head>`.** Always include: the full PR file
  manifest (`git diff --stat`), diff-growth delta (previous vs current shortstat), every open or contested
  finding in full (`id`, priority, `body`, `why_wrong`, `verbatim`, `smallest_fix`, author disposition and
  evidence) with the complete enclosing function at `HEAD`, and callers plus data sources/direct collaborators
  of every changed production function.
- **Keep full checkout access.** Never strip shell or file-read tools; the reviewer keeps the right to open
  any collaborator or the full diff, and the verdict stays bound to the full head.
- **Fall back to the full PR diff** (`mode: full`) when: the earlier round was not `review_complete: true`
  (or its reply/findings are missing or withheld), the base branch touched any file of the change or a
  conflict merge occurred, the repair added files outside the earlier file set or exceeded half of the earlier
  round's changed lines, or the repair altered a protection boundary (any non-comment code change on a
  `security_paths.py` path or explicit `--protection-boundary-changed`).
- Also include exact-head CI and test output, affected criteria, and admission receipts. The reviewer marks
  every earlier ID resolved or still open, confirms or contests each `not_applicable`, and contests an outcome
  label with `CONTEST <finding-id>: <reason>` in `overall.explanation`. A repair round's APPROVE says
  `REPAIR_VERIFIED: <delta_sha256>` once the whole delta is only the repair.

## Commands a read-only reviewer can run

Every route has the exact head, the base ref, a read-only checkout and scratch. Git writes and fetches fail.

| Route | What it can run |
| --- | --- |
| Native Claude Code, Codex, Grok | Shell |
| Cursor | Shell and file reads; no Sources tool that persists data |
| Native AGY | Shell in its own bubblewrap boundary |
| OpenCode (DeepSeek direct or OpenRouter) | Bash and `.venv/bin/python`, Sources readers, `webfetch` over public HTTPS |

Name the probes and test files you want run and ask for their output, for example
`.venv/bin/python -m pytest -q -p no:cacheprovider tests/x.py`. If pytest refuses to start, check the boundary
receipt. Use `git show <merge-base>:<path>`, `git diff <merge-base>..HEAD` and the relayed `gh pr view`,
`gh pr diff` and `gh pr checks`; direct GitHub, host and private access are blocked. One command per call; after
a denial, retry once in literal form.

## Wording that read-only admission accepts

Dispatch refuses a read-only brief in which a sentence or list item starts with a write verb. Ask questions or
make statements, and quote a brief under review in a fenced or `>` block.

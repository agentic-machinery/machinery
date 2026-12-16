---
name: pr-comments
description: Post an agent-authored comment or reply on GitHub safely and with honest attribution. Use before any PR or issue comment, review reply or written dismissal of a finding.
---

# PR comments

Post only a comment someone needs; it is not a status report. The verdict of record goes through
`record_cf_verdict` ([review-loop](../review-loop/SKILL.md)), and titles and bodies through
[pr-body](../full-send/references/pr-body.md).

1. **First line: who wrote it.** The model and harness, as the harness reports them, or the harness alone
   if it names no model. Never guess, and never call AI review human review.
2. **Then the conclusion, then the evidence**: a repository-relative `file:line`, a check, a run ID or a
   reproduction. Keep facts apart from judgement. No thanks, filler or narration.
3. **Check it for private detail** (rules core P8), quoted text included.
4. **Post through the publisher** ([interpreter](../full-send/references/delivery.md#interpreter)), never
   raw `gh` writes:

   ```bash
   "$PY" -m lu_machinery.publish pr-comment --number "$PR" --body-file "$BODY"
   "$PY" -m lu_machinery.publish issue-comment --number "$ISSUE" --body-file "$BODY"
   ```
5. **Check that it exited 0 and is visible** (`gh pr view "$PR" --comments`).

On a review thread, use `pr-thread-reply` and cite the fixing commit. Run `pr-thread-resolve` only after
the reply is confirmed as posted.

[Credit](../pstack-provenance.md).

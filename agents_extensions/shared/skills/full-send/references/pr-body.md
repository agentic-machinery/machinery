# PR title and body

Publish through the typed publisher ([interpreter](delivery.md#interpreter)); it scans every field.
Never put host paths, deployment details, private task metadata, transcripts or the operator's
words in a title or body (rules core P8).

## Before creating

- One PR per branch: `gh pr list --head "$BRANCH" --state all`, and `pr-edit` an existing one.
- [Retrying after closed pull requests](../../../../../docs/runbooks/pr-retries.md)
- Read the diff against the base: it holds the outcome and nothing else.
- Title: `type(scope): what the change achieves`, not which functions moved.

## Body

1. **The problem**, in one or two plain sentences: what was wrong, for whom.
2. **The change**, briefly. No file-by-file inventory.
3. **Proof**: the check or reproduction and its run ID. If a temporary test proved the fix, write
   `Tests kept: none` (or name those kept), what the temporary test showed, and that it was removed.
4. `After the merge:` — either `nothing` or what is restarted, installed or applied, by whom, and the
   one command or page that shows that it works (for example, `After the merge: restart the Monitor API
   (driver); check /api/health returns HTTP 200.`). Keep it public-safe (P8); a missing line is a P3
   note, not a blocker.
5. The [public-safe subset](delivery.md#hand-off-record) of the hand-off record. A successor names each
   superseded PR and its head, and lists every inherited blocker by source PR and finding ID with owner,
   disposition and evidence from this head, or the public work item where it stays open. Keep its rounds
   apart from yours, and cite a CTO round extension.
6. `Size justification: <reason>` above the size limit, only for one self-contained change
   (`workflow.md` § Merge policy, Small PRs).
7. `Fixes #N` only when every acceptance criterion is delivered; it closes the issue. Otherwise
   `Refs #N`.
8. **Credit**: the original contributors, then the model and harness that wrote the change, as the
   harness reports them.

## Agent-facing capabilities

A PR that adds a CLI, endpoint, page or report for agents also changes the skill or rule line that tells
them when to use it, and quotes that line with its file. A missing line is a review finding.

## Commands

```bash
"$PY" -m lu_machinery.publish pr-create --title "$TITLE" --body-file "$BODY" \
  --base main --head "$BRANCH"
"$PY" -m lu_machinery.publish pr-edit --number "$PR" --body-file "$BODY"
```

Open it ready for review so CI and bots run. Exceptions: `full-stop` uses a `[hold]` title, and a
release pause a draft.

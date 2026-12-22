# Task change audit

## Reporting contract

At the end of a dispatch, account for persistent effects of the task. Include committed,
staged, unstaged and new non-ignored files. For a rename include both paths. Use
checkout-relative file names. Include changes outside the task checkout even if the
brief permits them. Use opaque resource identifiers for host data, other checkouts,
agent settings and services. Never include a private path, command, credential or file
contents. Task scratch and dispatcher bookkeeping are excluded.

The last line of a text reply with changes looks like this.

```text
changes: {"files":["docs/example.md"],"outside":[]}
```

If there were no changes, finish with this line.

```text
changes: "none"
```

A structured reply carries the same value in a required `changes` field alongside
the original payload. A missing or malformed declaration prevents successful settlement.
Reporting a change does not authorize it.

## Triage

Compare the declaration to the recorded checkout delta, outside writes and protected
resource deltas. Review unreported changes and scope violations separately. An edit
can be both. Check collection gaps and the run identity before drawing conclusions.
A shared resource fingerprint can change during concurrent work. Treat that signal
as a reason to investigate and look for task-specific write evidence before assigning
responsibility. A clean checkout alone cannot establish that no host state changed.

The dispatcher strips the declaration before validating and sealing the reply.
For digest-bound review attempts the isolated review runtime supplies the declaration in
the task envelope and records `changes_report_source=bound_review_runtime`. The bound
prompt and verdict stay intact.

## Reading an alert

Find the run in Monitor's Fleet table and open the task record using its task ID and run
nonce. The Changes column shows **Audit alert**, **No alert**, or **Unknown** for a
record without a decision. Inspect `change_audit` in the task detail.

- `reported` is the declaration, or null if absent or invalid. Both lists are empty for
  `"none"`. An outside file ID is `outside:` plus the first 24 lowercase hexadecimal
  digits of SHA-256 over the normalized absolute path bytes. Use stable resource
  identifiers for other effects.
- `actual.files` includes the Git delta, verified delivery paths and private drafts.
  Both endpoints of renames count. Unchanged setup files do not. Large lists can be
  stored as task artifacts identified by count and digest.
- `actual.outside` covers boundary observations and completed file edits visible in
  supported provider streams. A checkout grant gives no authority over host resources.
  `actual.protected` names resources whose metadata fingerprint changed, except a
  checkout that was clean before and after and only fast-forwarded its `main` branch to
  a commit on its `origin/main`. Inspect `fingerprints` for the before and after digests.
- `unreported` and `out_of_scope` name the discrepancies. The dispatcher sends one
  Fleet message per affected run to the CTO and deduplicates shared drift by resource
  and resulting fingerprint. Check `notification_error` if delivery failed.

## Limits

Check `gaps` even when there is no alert. Unrestricted jobs have partial visibility
outside the checkout. Native Claude and Codex edit records cannot establish all shell
writes, and snapshots can miss temporary changes. The probes check the configured
product stores, tracked live checkout state, agent settings and persistent service
units. A probe that exceeds its budget or cannot inspect a resource leaves a gap.
The record binds the audit to the task, run, Git evidence and result digest. These
digests do not authenticate the writer.

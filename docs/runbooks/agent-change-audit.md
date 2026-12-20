# Task change audit

## Proposed reporting contract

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

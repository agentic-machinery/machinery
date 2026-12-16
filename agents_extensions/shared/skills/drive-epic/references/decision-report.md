# Decision report template

For a proposal that needs approval, and for a new multi-PR brief. Keep only what changes the reader's decision.
Every claim cites a command, file:line, run ID, SHA or tracker item, or says NOT CHECKED with its command.

- **How it was made:** who drafted independently (model, family, harness) and why the losing drafts lost.
- **What it is:** the outcome in one paragraph, then its parts, owners and paths, and how they fit what exists.
- **What keeps it safe:** assume it failed and list why. Each credible cause becomes a check, a stop condition or a
  change of order.
- **One source per procedure:** its file, and the files and copies it replaces.
- **Rollout and proof of use:** the PR order and why, the deploy step, and evidence that agents use it.
- **Decisions:** each with its approver. Rules core P6 defines designated approval and the operator-only list;
  panel voices only advise. An operator-only item is a residual with a workaround and the output that shows it is
  operator-only; other work goes on.
- **Sources:** each with its link or path.

## Council: optional independent panel

Call one only for:

1. a consequential, unresolved choice between materially different approaches;
2. a new critical-risk design or changed safety assumptions, not routine work on an approved design, or a named
   critical risk that stays unresolved;
3. after two review rounds, an unresolved blocking defect class or a material disagreement with the reviewer;
4. conflicting evidence on a Ukrainian language, culture or heritage question. Model agreement never establishes a
   norm, and missing attestation stays unresolved;
5. an operator request, which overrides the next line.

Never for routine low- or medium-risk PRs or dependency bumps.

- **Members** are live routes from `model-assignment.md`, recorded by exact model ID. Report an unavailable
  member; never substitute one or call that panel complete. The author's family may sit on it, and Grok may
  advise on Ukrainian questions there.
- **Freeze** the question, context, roles and stop condition, then dispatch each member with
  `--mode read-only`. Each answers alone. At most one ACP `discuss` round with 2 to 4 seats then takes up the
  points where they differ.
- **Each member returns** findings under [review policy §3](../../review-loop/references/policy.md#3-findings)
  and `SCORE n/10` with one line of reason: 10 no findings; 7-9 only P3; 4-6 an open P1 or P2; 1-3 a P0 or the
  wrong approach. A score gates nothing.
- **Check each result as it arrives**, but edit no file while a member still reads that checkout. A late blocking
  finding counts like any other.
- **On a PR**, the council shares the [review budget](../../review-loop/references/policy.md#4-convergence): all
  members on one head are one round. After round 2 it reads that unchanged head, and the third head is kept for
  the fixes and the reviewer of record. Otherwise bring the head up to date first. It never replaces the review of
  record or clears a recorded rejection. Put round, member, verdict, score and key finding in the PR body.
- **Record** dissent, dispositions, owners, what the reviewer of record missed, cost and rework avoided.

[Credit](../../pstack-provenance.md).

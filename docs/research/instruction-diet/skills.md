# Decisions in shared skills and briefs

These are decision groups, each keyed to its source under [shared skills](../../../agents_extensions/shared/skills). References inherit the nearest group unless listed separately. A row can cover several instructions. This is a first pass at #3173, with no claim that every sentence in every reference has been adjudicated.

K, S and C mean keep, shorten and turn into a program check. D means the indicated part is deterministic, J means it needs judgment. A dash means no automatic check verified. The [core index](core.md#what-the-checks-cover) locates the programs. All frequencies are unknown except the explicitly linked [event counts](README.md#what-recurred). No row authorizes an edit.

## Leadership and delivery

| Skill and section or reference | Failure | Action | Class | Existing check or gap |
|---|---|---|---|---|
| cto · harness choice, claude and codex | A turn ends while work is still running | K | J | — |
| cto · role, startup 1 and 4 | Two sessions claim one seat | K | D | Admission checks claims |
| cto · state, startup 2–3 and 5 | A restart loses work or replays an old order | K | J | — |
| cto · inbox, cycle 1, recipes on deliveries | A stop disappears before it is applied | K | J | Fleet checks delivery identity |
| cto · evidence, recipes on reading slots | Unsupported numbers reach the reader | K | J | Rendering cannot verify the claim |
| cto · owner and morning report | A question or failed item is buried | K | J | — |
| cto · decisions, strategic and tactical references | New policy or a costly commitment lacks authority | K | J | — |
| cto · cycle 0, 2–3 and allowance | Work is admitted into a full pool | K | D | Admission, see capacity and headroom counts |
| cto · cycle 4, 6, 9 | A blocked PR or unresolved criterion is forgotten | K | J | Closeout covers recorded criteria |
| cto · cycle 5 | A child has no supervisor | K | D | 2 orchestrator orphan events, partial settlement check |
| cto · cycle 7–8, results and daily learn | Priorities drift from the evidence | K | J | — |
| cto · reading map, recipes, learning 1–4 | Recurrences lead to another checklist instead of a repair | K | J | — |
| cto · handoff | A successor starts from stale state | K | J | 2 missing receipts, contents unverified |
| drive-epic · orient, turn, handoff, lane report | The wrong lead acts on an old assignment | K | J | Admission checks identity |
| drive-epic · routing, model deltas, capacity | A request names a retired route | C | D | Compare examples with Catalog when routes change |
| drive-epic · epic-specific and decision report | A local instruction overrides designated approval | K | J | — |
| drive-epic · review-merge-cleanup §6 | Two dispatch examples drift apart | S | D | Preserve the executable example until callers move |
| full-send · 0–1, delivery record | A worker pushes to an unrelated branch | K | D | Git and scope checks |
| full-send · 2, interpreter | An unbound executable or wrong checkout is used | K | D | Environment hook is partial |
| full-send · 3, proof | A passing mock hides a broken feature | K | J | — |
| full-send · 4, PR body and capture | A branch has no PR or evidence | K | D | Git and Closeout, 47 unpushed or unknown |
| full-send · 5, optional pre-check | Advice is mistaken for approval | K | D | Review |
| full-send · 6, PR watch | A failed test is retried as infrastructure | K | J | — |
| full-send · 7–9, gate | A stale head lands or a queued PR is called merged | K | D | Queue and Review |
| full-send · 10–11 | Residue is deleted early or an incomplete issue closes | K | J | Cleanup and Closeout cover recorded state |
| full-send · escalation, questions and report | A worker widens scope without a grant | K | D | Git, 13 outside scope |
| full-stop · protection, pause and gate | An unapproved change lands during handoff | K | D | Publisher reads hold and queue state |
| full-stop · steward and report | A read-only audit alters a PR or misstates readiness | K | J | — |
| review-loop · 0–1, brief | Review scope grows between rounds | K | J | — |
| review-loop · 2, eligibility and Ukrainian profile | The reviewer is unqualified or dependent | K | D | Review, setup refusals cover several causes |
| review-loop · 3–4 | A refused or delayed attempt is dispatched again | K | D | Review caps rounds, not all duplicate waits |
| review-loop · 5, policy §3 | A finding goes unanswered | K | D | Outcome check, 29 refusals in the four-day sample |
| review-loop · 6, policy §4 | The review budget is exceeded | K | D | Budget check, 10 refusals in the four-day sample |
| review-loop · 7, recording and carry | A stale verdict is reused | K | D | Review and Queue |
| review-loop · policy §§1, 5–6 | Review adds friction without evidence of benefit | K | J | — |

## Remaining shared skill entry points

| Skill | Failure | Action | Class | Existing check or gap |
|---|---|---|---|---|
| benchmark-checklist | Workloads differ between measurements | K | J | — |
| blast-radius | A second reader breaks unnoticed | K | J | — |
| build-monitoring | A build is reported from stale state | K | J | — |
| catch-up | Old work is dropped without proof | K | J | — |
| caveman | Brevity loses necessary meaning | K | J | — |
| correct | A patch misses the identified fault | K | J | — |
| local-code-review | An author substitutes self-review | K | D | Review |
| modernize | A branch carries obsolete behavior forward | K | J | — |
| moonshot | A claimed improvement lacks a baseline | K | J | — |
| pr-comments | Public text leaks private information | K | J | Publication scan is partial |
| takeover | An earlier contributor loses credit or scope | K | J | Git identifies commits only |
| task-family-manager | The wrong resources are archived | K | J | — |
| test-prune | Useful coverage disappears | K | J | — |
| thread-rollover | A successor loses context | K | J | — |
| verify | A service change lacks a runtime check | K | D | `lu_machinery/ops/verify_run.py` when invoked |
| verify-ukrainian | A language claim lacks authoritative evidence | K | J | — |

## Structured worker clauses

[Brief clauses](../../../lu_machinery/config/brief_clauses.yaml) are a separate layer. Presence in a brief is different from compliance.

| Clause | Failure | Action | Class | Check or gap |
|---|---|---|---|---|
| SIMPLEST-FIRST | Extra design obscures the fix | S | J | Also r2-simple |
| BOUNDARY-FACTS | A brief is mistaken for a grant | K | D | Git checks paths |
| NO-TMUX | Unmanaged work outlives the worker | K | J | Clarify p1-brief instead |
| HOST-CHANGE-BAN | Local configuration changes during a task | K | J | — |
| LOCAL-TESTS | A full suite exhausts shared capacity | K | J | — |
| NEW-FILE-REGISTRIES | New files never ship | K | J | — |
| SECRET-SCAN | An unchecked change ships | K | D | CI, detection is partial |
| CLASS-FIRST | A stale copy keeps the defect | K | J | — |
| TEST-PROOF | A test passes with the fault present | K | J | — |
| REVIEW-PARALLEL | Concurrent work is mistaken for green checks | K | D | Queue |
| CLEAN-EXIT | A worktree holds unreported edits | K | D | Git, 9 dirty or unknown |
| QUIET-MESSAGES | Repeated status mail obscures a decision | K | J | — |
| HANDOFF-AT-DEADLINE | A timeout loses the last result | K | J | — |

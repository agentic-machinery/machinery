# Which failures the core addresses

The unit here is a named rule in the [core](../../../agents_extensions/shared/rules/core.md) or the Learn Ukrainian curriculum addendum. The [manifest](../../../agents_extensions/shared/rules/core-manifest.yaml) maps 321 core and 24 curriculum IDs onto these 86 rows. IDs sharing a row inherit its disposition. The original separate wording is unavailable. The [coverage test](../../../tests/agents_extensions/test_rules_core_structural_coverage.py) checks the mapping, not the meaning.

**Read each row as a proposal.** K means keep, S means shorten, C means turn a specific repeatable step into a program check. No deletions. J denotes judgment and D denotes a deterministic decision under #3173. D can be a candidate even where coverage is partial. Keep all existing protections. No score or approval follows from a classification.

The last column names an existing check for at least one part of the rule. A dash means no verified automatic check for the decision itself. It also means the frequency is unknown unless a number appears in the preceding column. Counts refer to the [observation window](README.md#what-recurred). A question mark means no reliable count. Multiple rows can explain the same event. Do not sum them.

| Anchor | Failure the rule addresses | Action | Class | Observed in 30 days | Check or limit |
|---|---|---|---|---|---|
| p0-tool | Unsupported claims look verified | K | J | ? | — |
| p0-live | A stale dashboard leads to duplicate work | K | J | ? | — |
| p0-honest | Failed or missing checks appear green | K | J | ? | — |
| p0-report | A handoff conceals the remaining work | K | J | ? | — |
| p0-residual | Unresolved cases disappear at handoff | K | J | ? | Closeout checks recorded criteria only |
| p0-gates | CI substitutes for independent approval | K | D | ? | Queue |
| p0-thorough-brave | A superficial recommendation hides a better option | K | J | ? | Exact wording test only |
| p0-challenge | A harmful decision goes unchallenged | K | J | ? | — |
| p1-role | A label substitutes for assigned authority | K | D | ? | Admission |
| p1-advisors | Consultation is mistaken for authorization | K | J | ? | — |
| p1-driver | Two leads make competing integration decisions | K | J | ? | — |
| p1-worker | The worker abandons delivery or expands scope | K | J | 13 outside scope | Git checks paths only |
| p1-review | The author approves their own change | K | D | ? | Review |
| p1-brief | A worker launches an unmanaged job or loses its child | S | J | 7 orphaned child events | Admission covers the brief only |
| p1-acp | Advice becomes a formal review | K | D | ? | Review requires evidence |
| p1-inbox | An unread stop is acknowledged | K | J | ? | Fleet checks the receipt only |
| p2-select | An eligible route is skipped | K | J | 355 route refusals | Admission |
| p2-table | A copied model choice goes stale | C | D | ? | Catalog and resolver cover selected routes |
| p2-review | An ineligible reviewer is requested | K | D | 502 setup refusals | Review |
| p2-lang | Language work goes to an unqualified seat | K | D | ? | Review checks eligibility only |
| p2-agy | A restricted provider route is chosen | K | D | ? | Admission |
| p2-kimi | A retired or related model is used | K | D | ? | Catalog |
| p2-glm | A narrow model permission is treated as general | K | D | ? | Catalog |
| p2-others | Private inputs go to a restricted model | K | J | ? | Admission cannot classify all text |
| p2-cursor | An unbounded write or unqualified review starts | K | D | ? | Admission |
| p2-retired | A disallowed role starts work | K | D | ? | Catalog |
| p2-capacity | A quota limit causes an unsafe substitution | K | J | 29 headroom refusals | Admission |
| p3-dor | A task starts without a testable target | K | J | ? | Closeout checks structured criteria |
| p3-recheck | Work starts after capacity changes | K | D | 5,948 capacity refusals | Admission |
| p3-outcome | A green branch is reported as delivered | K | J | ? | Closeout checks receipts |
| p3-ac | A stale result is reused as proof | K | D | ? | Closeout |
| p3-terminal | Merge is confused with deployment | K | D | ? | Closeout |
| p3-residual | Missing acceptance evidence is silently waived | K | J | ? | Closeout |
| p4-worktree | A write affects a shared checkout | K | D | ? | Git and primary checkout guard |
| p4-deliver | An unpublished change counts as success | K | D | 47 unpushed or unknown | Git |
| p4-order | A change lands without both gates | K | D | ? | Queue |
| p4-head | A new revision inherits stale checks | K | D | ? | Review and Queue |
| p4-closeout | Cleanup destroys unpublished work | K | D | ? | Cleanup |
| p4-issues | A duplicate or unfinished issue is closed incorrectly | K | J | ? | Closeout checks recorded scope |
| p4-next | A ready change remains idle | K | J | ? | — |
| p4-reap | A child loses supervision or leaves residue | K | D | 2 orchestrator orphan events | Cleanup covers worktrees |
| p4-sweep | A live branch is pruned | K | D | ? | Branch sweep |
| p4-skip | Skipped cleanup is recorded as successful | K | D | ? | Cleanup |
| p4-log | Issue discussion becomes a second state store | K | J | ? | — |
| p4-stream | Work goes to the wrong lead | K | D | ? | — |
| p5-verify | An unattested form is taught | K | J | ? | Lookup alone cannot prove use |
| p5-table | A source answers the wrong question | K | J | ? | — |
| p5-scope | Morphology is treated as cultural evidence | K | J | ? | — |
| p5-soviet | Historical bias becomes a modern norm | K | J | ? | — |
| p6-alone | Approved work stalls for redundant permission | K | J | ? | — |
| p6-orders | An agent substitutes a different task | K | J | ? | — |
| p6-approval | A new policy is adopted without authority | K | J | ? | — |
| p6-operator | An irreversible action proceeds without consent | K | J | ? | — |
| p6-escalate | A disputed decision is settled by its author | K | J | ? | — |
| p7-start | Pending work is lost on restart | K | J | ? | — |
| p7-health | A session continues after losing context | K | J | ? | Context hooks cover some launches |
| p7-end | A successor lacks a usable handoff | K | J | 2 missing receipts | Receipt presence only |
| p8-public | Sensitive details appear in public | K | J | ? | Publication scan covers patterns |
| p8-egress | Private data leaves its allowed route | K | J | ? | — |
| p8-secrets | Diagnostic output exposes a secret | K | J | ? | Secret print guard covers patterns |
| p9-mission | Work undermines the curriculum mission | K | J | ? | — |
| p9-sources | A source is used outside its authority | K | J | ? | — |
| p9-ukrainian | Teaching relies on an unsuitable linguistic frame | K | J | ? | — |
| p9-russianism | A valid form is falsely rejected | K | J | ? | — |
| p9-immersion | A learner loses appropriate language support | K | J | ? | Product band calculation only |
| p9-rights | A resolved question blocks work or provenance is lost | K | J | ? | — |
| r2-quality | Throughput displaces a required check | K | J | ? | — |
| r2-root | A patch treats symptoms and leaves regressions | K | J | ? | — |
| r2-simple | A narrow fix grows unnecessary machinery | K | J | ? | — |
| r2-findings | Review blocks on preferences | K | J | ? | Review checks format |
| r2-outcome | A successful call masks unusable output | K | J | ? | — |
| r2-prompts | The target changes after evaluation starts | K | J | ? | Replay checks its own inputs |
| r2-exec | The wrong interpreter or config copy is used | K | D | ? | Environment hook on covered launches |
| r2-protect | A failure is hidden by weakening checks | K | J | ? | — |
| r2-trailer | A commit loses attribution | K | D | ? | Git checks attribution |
| r2-data | Untrusted text becomes an instruction | K | J | ? | — |
| r2-lease | A stale observation triggers takeover | K | D | ? | Admission covers claims |
| r2-fleet | A partial response triggers duplicate work | K | J | ? | — |
| r2-research | Unrelated work earns research credit | K | J | ? | Registry tracks use only |
| r2-blocker | A capability is declared lost without a probe | K | J | ? | — |
| ca-gates | A lesson passes with unresolved audit failures | K | J | ? | — |
| ca-targets | A planned learning objective is missed | K | J | ? | — |
| ca-review | Combining review dimensions hides weak coverage | K | J | ? | — |
| ca-language | Unnatural language reaches learners | K | J | ? | — |
| ca-activities | A learner can guess without reading | K | J | ? | — |
| ca-proof | A request overlooks existing teaching sources | K | J | ? | — |

## What the checks cover

Resolve names under `lu_machinery/` at the [snapshot](README.md#snapshot). These are code references, not attestations that every route invoked them.

- Admission includes `dispatcher/admission.py`, `dispatcher/brief_gate.py` and `dispatcher/runtime_context.py`. Catalog means `config/model_catalog.yaml` and `review/model_catalog.py`. Review includes `review/reviewer_resolver.py` and `review/record_cf_verdict.py`. Queue uses `ci/queue_review_gate.py`.
- Git refers to `dispatcher/git.py` and `dispatcher/scope.py`. Cleanup uses `orchestration/merge_closeout.py`, branch sweep uses `hygiene/branch_sweep.py` and Closeout uses `orchestration/task_closeout.py`. Fleet and Registry point to `fleet_comms/cli.py` and `research/consumption.py`.
- Publication uses `opsec/prepublish.py`. Look under `agents_extensions/shared/hooks/` for `guard-primary-checkout-write.py`, `guard-secret-print.py`, `context-rollover-guard.sh` and `enforce-venv.sh`. The wording assertion lives in `tests/agents_extensions/test_operator_contract_wiring.py`. The curriculum band function lives in Learn Ukrainian's `scripts/curriculum/pedagogy_config.py`.

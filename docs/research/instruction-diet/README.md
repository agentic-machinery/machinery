# Instruction Diet · December 2026

**Test a shorter skill catalog first. Keep the rules in place.** One shared directory plus relative file names saved 2,363 bytes in a local reconstruction of the catalog. Each of the 21 entries still identified the same file. Whether an agent follows those references as reliably remains open.

The core stayed at **35,400 bytes**. This report changes no instruction, hook, setting or deployment. There is no comparable new score. An earlier compression experiment gained three passes overall and lost one on held-out cases. Its runner has since changed. Treat the proposals below as separate experiments.

The [core index](core.md) classifies all 86 named rules including the curriculum addendum. The [skill index](skills.md) covers shared procedures by decision and all 13 standard brief clauses. File coverage is broader than semantic review. A file count includes references and supporting code. It does not tell us how much any one agent read.

## Five findings to challenge

1. **The full catalog repeats a directory.** [The dispatcher](../../../lu_machinery/dispatcher/runtime_context.py) builds one path per skill even when the parent is common. For the catalog fragment alone, the current representation took 7,820 UTF-8 bytes and the proposed one took 5,457. Start-page launches already use a shared root and get no such saving. Keep descriptions, order, scope, read-only limits and fallback instructions. Test native discovery disabled, a placed worker and a missing skill. Reject any wrong or unreadable resolution. This extends [the earlier sample](../prompt-audit-2026-12.md) with a reversible path check. It makes no claim about token savings.
2. **The short review rule is stricter than the gate.** [Short rule 7](../../../agents_extensions/shared/rules/short-rules.md) requires a different company. [Policy §2](../../../agents_extensions/shared/skills/review-loop/references/policy.md) admits a qualified non-author at Low risk. The [recorder and landing test](../../../tests/review/test_review_tiers.py) accepts that case. The short trial is for eligible code authors, never reviewers. This is a risk of unnecessary escalation by an author. No misrouted review was established. Refer to the policy tier in the trial, with the independence requirement intact. The pinned short digest would need updating and testing.
3. **A product startup link fails in a clean tree.** [Learn Ukrainian's entry page](https://github.com/learn-ukrainian/learn-ukrainian.github.io/blob/c382ab91e88f3cee2540a4ba08e6be9cfa18a4c2/AGENTS.md#L7-L17) names three shared paths. The local link to the reading map and the two literal paths for core and operator expectations resolve in Machinery only at these revisions. Injection and API alternatives can still work. Point to installed sources in one place and check resolution without generated copies. KubeDojo's entry pages already distinguish the release from the project overlay.
4. **Long jobs have competing instructions.** Core `p1-brief` describes detached work, while the [worker clause](../../../lu_machinery/config/brief_clauses.yaml) forbids starting a session or service. The core assigns launch and monitoring to drivers. A worker can follow both by leaving long jobs with the driver. Name the actor first and keep the worker restriction. This is a scope ambiguity, with no measured violation.
5. **Two review steps were repeatedly missed.** Missing finding labels and exceeded budgets recurred on several days. Keep the checks and the recovery steps. Before adding any more prose, replay the current refusal instructions and measure the next action. A refusal can mean a program stopped a mistake successfully.

## What recurred

The 720-hour aggregate ending 2026-12-27 07:37:08 UTC covered 24,969 recorded events. The log reported incomplete coverage. These are counts of recorded symptoms, including retries, across the reporting population. They cannot establish a full incident rate for the four repositories or show which prompt a worker saw.

| Recorded code | Events | Interpretation |
|---|---:|---|
| admission:admission_capacity | 5,948 | Resource checks fired. No conclusion about compliance. |
| admission:review_setup_refusal | 502 | Multiple review failure modes, including setup problems |
| admission:route_eligibility | 355 | A route was refused |
| admission:headroom | 29 | A reserve check fired |
| run:outside_owned_paths | 13 | Scope check reported unexpected paths |
| run:work_not_pushed_or_unknown | 47 | Publication missing or uncertain |
| run:worktree_dirty_or_unknown | 9 | Checkout state dirty or uncertain |
| run:orphaned_child_tasks | 7 | A run left children behind |
| run:orchestrator_orphaned_children | 2 | Orchestrator settlement reported children |
| run:orchestrator_handoff_receipt_missing | 2 | Handoff receipt missing |

For specific behavior use [#3494, detailed refusal rows](https://github.com/agentic-machinery/machinery/issues/3494). On December 21–24, missing finding labels accounted for **0 + 2 + 24 + 3 = 29** refusals. Budget exhaustion accounted for **1 + 0 + 3 + 6 = 10**. These are a shorter sample, never an extrapolation or an addition to 502. The issue's overview and detailed totals disagree. The [recorder](../../../lu_machinery/review/record_cf_verdict.py) has explicit refusal paths for both. The issue attributes these cases to missing outcomes and skipped checks. It does not show intent.

## Snapshot

| Public tree | Revision | Selected files | Source bytes | Skill entries |
|---|---|---:|---:|---:|
| Machinery | `60256a2a6e` | 146 | 1,869,983 | 21 |
| Learn Ukrainian | `c382ab91e8` | 306 | 2,221,274 | 16 |
| KubeDojo | `09ba50ac14` | 48 | 364,695 | 6 |

The separate restricted inventory stays private. Count regular Git blobs once per path. Include root agent pages, agent extensions, Git hooks, project prompt directories and the Machinery launch sources. Exclude examples of private data, consultation queues, placeholders, test fixtures and historical audits. The tree inventory includes tracked memory, role definitions, template sources, hook libraries, settings and deployment metadata. It cannot certify hidden provider prompts, personal memory, dynamically generated task content or which copies a live agent opened.

For Machinery, trace `lib/launcher_core.sh`, `lib/rules_core.py` and `dispatcher/runtime_context.py` under `lu_machinery/`. Separate core and curriculum, worker and coordinator starts, reviewer starts and the pinned short trial. [The start map](../../../agents_extensions/shared/rules/start-map.md) describes the switch. Count an applicable skill when loaded, separately from its catalog entry. Raw template sizes for start, coordinator, reviewer and short rules were 2,013, 4,741, 4,938 and 1,844 bytes. Rendered context varies by role.

## Monthly checks

- Freeze current revisions and the set of sources before measuring. Compare the [manifest](../../../agents_extensions/shared/rules/core-manifest.yaml) and lifecycle keys with the index. Reclassify changed groups. Repeat the 720-hour errors query described in [telemetry](../../runbooks/agent-telemetry.md), retaining window, completeness, denominator and typed counts only.
- To reproduce the catalog calculation, collect the ordered name, description and path triples as in `runtime_context.prompt`. Serialize just the object with the `skills` key using Python JSON defaults with `ensure_ascii=False`. In a copy add `skills_dir` for the common parent of the skill folders and make each path relative to it. Rejoin each path and require equality of the ordered triples. Compare encoded byte lengths. The installed directory length affects the result. No production reader was changed.
- For the product link check, run `git ls-tree -r --name-only REV -- agents_extensions/shared/rules/{core.md,task-scoped-reading.md,operator-expectations.md}` in Bash with the table revision in each of the first two trees. Expect three paths in Machinery and none in Learn Ukrainian.
- Follow the [failure replay procedure](../../../evals/agents/README.md) with a frozen runner. Validate the 48 fixtures offline first. For an approved experiment, establish the unchanged baseline, tune on 32 training cases and compare the selected variant once on the 16 held-out cases. Keep the confirmed cohort, inspect controls, and report failures and invalid trials separately. The console does not exercise real skill discovery. Add a discovery check before claiming a catalog win.
- [Closed experiment #3706](https://github.com/agentic-machinery/machinery/pull/3706) reported 203/240 unchanged and 206/240 compressed, with held-out results of 70/80 and 69/80. Its combined edit scored 235/240 but violated the wording contract. [The runner changed](https://github.com/agentic-machinery/machinery/pull/3831). The engine digest at the experiment tip starts with `1442ca83`, here with `c652e187`. The current reader rejects a mismatched baseline. No historical score clears a new change.
- Keep safety requirements. Any shortening needs prior approval. A lower score, a failed control, missing evidence or a conflicting change ends the experiment without removal. Review each change separately.

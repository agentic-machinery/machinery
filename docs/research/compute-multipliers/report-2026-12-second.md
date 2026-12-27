# Decision Page: Getting More Finished Work From the Same Allowance

**Bottom line:** Only **40%** of our weekly allowance produces productive first-pass work. Nearly **a third** of all model tokens go to repetitive plumbing that plain code can do for free, and another **19%** go to oversized conversation histories. **Nothing is built yet.** Build small programs for plumbing first, cap lead history length second, and use cheap-first model cascades only where an automatic check verifies the result.

| Idea (ordered by gain per effort) | Measured gain | Cost | What can get worse | Recommendation |
| --- | --- | --- | --- | --- |
| **1. Replace waiting, polling, file staging, and mail relay with plain code** | Cuts **~29%** of total token volume (18.6B poll tokens + 4.8B plumbing tokens in 14 days); recovers **~12%–20%** of weekly allowance | Low (~650 lines of small programs; zero model cost) | A bug in an auto-relay or wake script could miss an alert or delay a handoff | **Do first** |
| **2. Cap lead session history length and compact/roll over early** | Recovers up to **19%** of weekly allowance (median lead context is 337k tokens; 87% of lead turns exceed 200k) | Low (config threshold + structured rollover summary) | Rolling over too often drops nuanced context across multi-hour streams | **Do first** |
| **3. Queue capacity refusals and run repo checks before first model review** | Eliminates **6,394** wasted capacity refusals, **148** format-line post-run failures, and **19%** of code second-round reviews | Low (~270 lines of pre-check and queue code) | Over-strict pre-checks can block urgent hotfixes if no escape hatch exists | **Do first** |
| **4. Fix prefix cache order + batch small uniform jobs in warm waves of 6** | **62% lower cost (2.6×)** and **34% faster** on uniform classification waves (78% cache hit vs 0% in fresh runs); high cache hits move the weekly meter **3.8× less** per million tokens | Low (move per-task ID after shared rules; wave runner for batch jobs) | Batching unrelated or large jobs causes context bleed and history bloat; keep waves small (<=6) and uniform | **Do second** |
| **5. Route bounded/checked work to a small model first, strong model only on failure** | **44% lower cost (1.8×)** and **30% faster** with **higher** check pass rate (15/15 vs 14/15) on bounded checks; **loses money (+85%)** on hard code fixes where small-model pass rate is 17% | Medium (results-learning router table + deterministic verifiers) | Quality drops on open-ended prose (4.2 vs 4.8 blind score) or if routed without a hard check | **Do second (bounded & checked only)** |
| **6. Bundle needed files into orders while keeping search as fallback** | **48% lower cost (1.9×)**, **84% fewer input tokens**, **54% faster** when the bundled file is complete | Low–Medium (static symbol/file bundler in order prep) | Truncated or missing sibling files caused **4/10** answers to miss details when search was disabled | **Do second (with search fallback)** |
| **7. Repeat reviews read delta diff + lines around open findings** | **56%–82% lower cost** on clean targeted fix commits; **17%** overall when base-branch merges intrude | Low–Medium (range-diff helper + open-finding hunk extractor) | Pure delta diff caused **1/12 (8%) false approval** when an untouched defect sat outside the new lines | **Pilot with finding-context guard** |
| **8. Run a tiny local model (<=4B on CPU) instead of plain code or ready small cloud models** | Only audio-vs-text checking lacks a plain-code alternative; plain code beats a small model on failure sorting (100% vs 90%), and a ready small model scored 100% on Ukrainian filtering without training | High for training/upkeep; low for off-the-shelf CPU audio check | Prior tiny-model training collapsed Ukrainian preservation to **0.3%** and hit **99.8%** false-positive edits; provider terms forbid training on cloud model outputs | **Do not train; use ready CPU audio check only** |

---

# Full Research Report (Independent Researcher #2)

- **Ticket:** `agentic-machinery/machinery#3892` (independent second study; AC-05 adversarial audit deferred to `claude-cto` across both reports together).
- **Measurement window:** 14 days, `2026-12-13T18:45:00Z` to `2026-12-27T18:45:00Z`.
- **Repeatable counting program:** [`docs/research/compute-multipliers/yield_second.py`](yield_second.py).
- **Allowance spent on this research:** Started `agy:gemini:b` at **35.24% remaining** (`2026-12-27T18:43:50Z`), ended after all measurements, live trials, and blind judging at **31.9% remaining** (`2026-12-27T20:58:00Z`) — **3.34 percentage points** total pool movement (including concurrent pool traffic), well inside the 10-point cap.

---

## 1. First Question (Owner Order): What Can Become Code?

> *Principle: A model is only for judgement; everything else is a candidate.*

Across all deduplicated Claude and Codex session transcripts in the last 14 days (64 hardlinked duplicate files excluded; 79.7 billion total context tokens across 402,243 API turns), agents, leads, and `claude-cto` executed **217,699 repeated manual tool calls** across seven mechanical classes, burning **24.73 billion context tokens** (**31.0%** of all Claude and Codex token volume). Because interactive leads carry a median context of **336,605 tokens** per turn, every trivial shell poll or file copy executed by a lead re-reads ~337k tokens.

### 1.1 Manual Actions Performed More Than Three Times (14 Days, Ordered by Cost)

| Rank | Manual action | 14d calls (Lead / Worker) | Context tokens burned | Code can do it? | Smallest program that would do it |
| --- | --- | ---: | ---: | --- | --- |
| 1 | **Repeated status & wait polling** (`Poll`, `dispatch wait`, `deliveries wait/receive`, `gh pr view/checks/list`, `queue-status`, `sleep`, Monitor API `curl`) | **134,108** (`80,897` / `53,211`) | **18.59 B** (23.3% of all tokens) | **Completely** | **Event-driven wake helper (~150 LOC):** OS-level daemon blocks on child settlement, CI checks, and inbox delivery, waking a lead *once* with a single state digest instead of 80,897 LLM polling turns. |
| 2 | **Deterministic checks run/read by models** (`ruff`, `pytest`, `mypy`, `semgrep-check`, `lu_machinery.lint`, `changes:` format, commit trailers, `pages-v1` step gates) | **15,978** (`215` / `15,763`) | **1.99 B** | **Completely** (execution & pass/fail; model only sees failures) | **Pre-check wrapper (~120 LOC):** Runs Ruff, mypy, affected pytest, repo guardrails, and output-contract checks *outside* the model loop; blocks review dispatch until green and returns only failing stderr lines. |
| 3 | **Copying & staging files into folders** (`cp`, `mkdir -p`, `mv`, `rsync`, `.inputs/` and brief staging) | **24,006** (`13,907` / `10,099`) | **1.25 B** | **Completely** | **Declarative input stager (~80 LOC):** Materializes declared file lists into `<task>.inputs/` atomically at dispatch time instead of waking a 337k-token lead for shell file copies. |
| 4 | **Passing on answers & Fleet mail forwarding** (`fleet_comms channel publish`, `deliveries ack`, relaying worker results to downstream steps) | **20,005** (`11,902` / `8,103`) | **1.12 B** | **Completely** (routing & relay; model only for disputes) | **Auto-relay rule table (~100 LOC):** Routes sealed child `.result` payloads and review verdicts straight to the subscribed downstream stage or PR comment store without waking a lead to forward text. |
| 5 | **Asking for receipts & closeout bookkeeping** (`merge_closeout`, `task_closeout`, `record_cf_verdict`, `branch_sweep`, `pr-merge`, `verify_run`) | **10,644** (`2,051` / `8,593`) | **0.94 B** | **Completely** | **Deterministic settlement hook (~150 LOC):** On green CI + exact-head `APPROVED`, enqueues/merges, runs `merge_closeout`, and syncs acceptance receipts with zero LLM turns. |
| 6 | **Starting workers, retries & successors** (`dispatch dispatch`, `6,394` `admission_capacity` refusals, `148` `changes_report_missing_or_invalid` failures, `349` `no_deliverable` successors) | **7,281** (`3,577` / `3,704`) | **0.49 B** (+338.8 pp wasted runs) | **Partly** (queueing, backoff, format repair = completely; new scope = model) | **Persistent dispatch queue + format-line auto-repair (~150 LOC):** Queues capacity-blocked dispatches instead of failing 6,394 times; validates `changes:` line in-session before terminating a finished worker. |
| 7 | **Granting paths & review rounds** (`grant-paths`, `request-paths`, `budget-check`, `finding-outcome`, review round extensions) | **5,677** (`1,390` / `4,287`) | **0.35 B** | **Partly** (sibling test/doc path grants & budget gates = completely; security/policy overrides = model) | **Policy-checked auto-granter (~100 LOC):** Automatically grants mirror `tests/` or `docs/` sibling paths within the same component and checks `finding-outcome` + CI before review dispatch without waking `claude-cto`. |

*Note on unmeasured AGY plumbing:* Local per-turn transcripts are not recorded for AGY (`agy:gemini` / `agy:gemini:b`), so the 217,699 call count covers Claude and Codex only; total fleet plumbing is strictly higher.

### 1.2 Model Choice Matrix: First-Try Completion Rate and Cost (14 Days)

To build a results-learning router (*"cheapest model that passes reliably, stronger one only after a failed check"*), the table below reports first-try (`non-repeat`) completion rate, median total input tokens, and mean API-equivalent USD per run across all 11,924 provider-started tasks in the last 14 days (cells with `n >= 10`).

| Kind of work | Model | First-try runs (`n`) | First-try `done` rate | Median input tokens | Mean API-equiv USD / run | Routing caveat |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| **Code change** | `gpt-6-luna` | 112 | **99.1%** (111/112) | 324,266 | **$0.031** | Selection bias: bounded/recon only |
| | `claude-haiku-5-5` | 28 | **96.4%** (27/28) | 319,041 | **$0.066** | Selection bias: typed mechanical/recon only |
| | `claude-sonnet-5-5` | 12 | 50.0% (6/12) | 936,050 | $0.538 | Retired |
| | `gemini-4-hydrogen-medium` | 12 | 75.0% (9/12) | 8,524,033 | $1.838 | Small `n`; lower price than Neon |
| | `gpt-6.2-sol` | 341 | **85.3%** (291/341) | 4,855,645 | **$2.473** | Best value everyday frontier coder |
| | `gemini-helium-high` | 40 | 85.0% (34/40) | 9,309,065 | $3.717 | Trial-only qualification |
| | `claude-opus-5-5` | 255 | 83.1% (212/255) | 3,228,376 | $3.799 | Superseded by Opus 5.6 |
| | `gemini-4-neon-high` | 805 | **88.9%** (716/805) | 5,269,166 | $6.851 | Strong, but high thinking/token burn |
| | `claude-opus-5-6` | 492 | 69.3% (341/492) | 13,128,441 | $8.033 | Harder tasks + `no_deliverable` exits |
| | `gpt-6.3-astra` | 587 | 75.5% (443/587) | 13,098,197 | $11.322 | 4.6× Sol cost; reserve for hard/security |
| **Review** | `gpt-6.2-sol` | 1,017 | **95.9%** (975/1,017) | 1,533,249 | **$0.527** | Cheapest formal reviewer (2×–3.7× less) |
| | `claude-opus-5-6` | 511 | **95.5%** (488/511) | 818,162 | $1.102 | Lowest median tokens read per review |
| | `claude-opus-5-5` | 408 | 95.1% (388/408) | 1,105,660 | $1.109 | Historical |
| | `claude-opus-5-5-high` | 61 | 80.3% (49/61) | 2,488,546 | $1.687 | AGY-routed; poor quota yield |
| | `gemini-4-neon-high` | 1,495 | 94.7% (1,416/1,495) | 2,260,147 | $1.944 | Highest token & USD per review |
| **Lesson** | `gpt-6.2-sol` | 454 | **97.8%** (444/454) | 765,198 | **$0.676** | Dominates Ukrainian checks & bounded edits |
| | `gemini-4-neon-high` | 557 | 95.3% (531/557) | 2,721,007 | $3.171 | Teacher reads & fresh drafts |
| | `claude-opus-5-5` | 88 | 73.9% (65/88) | 2,580,597 | $4.982 | Historical |
| | `gpt-6.3-astra` | 85 | 94.1% (80/85) | 5,425,883 | $7.567 | Editorial passes |
| | `claude-opus-5-6` | 189 | 66.1% (125/189) | 9,615,724 | $9.643 | 14.3× Sol; long multi-file writes |
| **Life / history** | `gpt-6.2-sol` | 266 | 93.6% (249/266) | 4,000,593 | **$1.165** | Claim & source checks |
| | `claude-opus-5-5` | 73 | 93.2% (68/73) | 63,530 | $2.194 | Historical |
| | `gemini-4-neon-high` | 670 | **94.2%** (631/670) | 4,268,656 | $4.213 | Reading & fact-checking |
| | `claude-opus-5-6` | 316 | 83.5% (264/316) | 3,403,712 | $5.692 | Authoring |
| | `gpt-6.3-astra` | 162 | 92.6% (150/162) | 12,683,057 | $12.286 | 10.5× Sol |
| **Lead** | `claude-opus-5-5` | 85 | 83.5% (71/85) | 1,416,349 | $4.309 | Historical |
| | `gemini-4-neon-high` | 251 | 82.9% (208/251) | 4,982,695 | $7.117 | Dispatched lead turns |
| | `gpt-6.3-astra` | 91 | 81.3% (74/91) | 8,869,669 | $8.343 | Dispatched lead turns |
| | `gpt-6.2-sol` | 56 | **37.5%** (21/56) | **27,151,659** | **$18.400** | 8-hour `turn-*` sessions exiting `no_deliverable` |

**Router takeaway:** A results-learning cascade router should track `(job_class, model) -> (pass_rate, median_cost)` in a tiny JSON/SQLite table updated on every settled task and apply the exact break-even rule proved in Trial 4: **try model $S$ before strong model $L$ only when deterministic verification exists and $p_S > c_S / c_L$** (`>5%` for Haiku/Luna vs Opus/Sol; `>45%` for Hydrogen vs Neon).

---

## 2. AC-01: Yield per 1% Weekly Allowance and 3-Factor Cost Decomposition

### 2.1 Method (Repeatable Program)

[`yield_second.py`](yield_second.py) reconstructs each account pool's weekly remaining-allowance time series from `allowance.start` and `allowance.finish` readings across all 19,667 task records (plus `usage-history.jsonl`), suppresses sub-5 pp stale-cache bounces using a cycle low-water mark, handles weekly and holiday resets (`>= +5 pp` jump), and partitions each pool's burn into **disjoint intervals** — never summing overlapping per-task deltas. Each disjoint interval's burn is allocated once across overlapping active dispatched tasks and deduplicated interactive lead sessions proportional to prorated API-equivalent cost (using standard list prices from `lu_machinery/config/model_catalog.yaml` as relative weights).

Finished deliverables over the 14-day window:
- **1,832 merged PRs** across all 7 fleet repositories (`815` machinery, `494` learn-ukrainian, `304` infra-private, `232` kube-dojo, `13` ukrainian-llm-eval, `9` hramatka, `1` kubedojo-labs — 1,242 linked directly to authoring account pools by exact `headRefName` = `worktree_branch`/`publish_branch`).
- **2,704 accepted formal reviews** (from `verdict_record` and `code-review-findings.v1` JSON).
- **65 newly published/updated public curriculum pages** (`43` life, `15` history, `7` A1 lessons in `pages-v1.json` with selected version date `>= 2026-12-13`).
- **Grand total weekly allowance burned:** **2,392.26 percentage points** (~23.9 weekly allowances across 8 active pools; **1.923 finished items per 1% total fleet allowance**).

### 2.2 Finished Results per 1% of Weekly Allowance by Account, ISO Week, and Kind

| Account pool | ISO week | Total burn (pp) | Code/Content burn (pp) | Merged PRs authored | **Merged PRs / 1%** | Review burn (pp) | Accepted reviews | **Accepted reviews / 1%** | Lead burn (pp) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `claude:a` | 2026-W51 | 95.0 | 15.2 | 29 | **1.91** | 8.8 | 147 | **16.71** | 71.0 |
| `claude:a` | 2026-W52 | 188.0 | 59.3 | 116 | **1.96** | 14.8 | 277 | **18.69** | 113.9 |
| `claude:b` | 2026-W51 | 101.8 | 70.0 | 38 | **0.54** | 15.5 | 99 | **6.38** | 16.2 |
| `claude:b` | 2026-W52 | 178.0 | 160.9 | 305 | **1.90** | 14.5 | 267 | **18.39** | 2.5 |
| `codex:a` | 2026-W51 | 238.1 | 123.0 | 92 | **0.75** | 5.8 | 20 | **3.44** | 109.2 |
| `codex:a` | 2026-W52 | 263.9 | 242.3 | 153 | **0.63** | 20.2 | 108 | **5.33** | 1.3 |
| `codex:b` | 2026-W51 | 131.5 | 77.5 | 79 | **1.02** | 18.9 | 115 | **6.10** | 35.0 |
| `codex:b` | 2026-W52 | 256.5 | 220.7 | 143 | **0.65** | 34.4 | 276 | **8.02** | 1.5 |
| `agy:gemini` | 2026-W51 | 107.4 | 60.5 | 62 | **1.02** | 15.5 | 145 | **9.35** | 31.3 |
| `agy:gemini` | 2026-W52 | 210.9 | 156.1 | 103 | **0.66** | 51.5 | 481 | **9.33** | 3.2 |
| `agy:gemini:b` | 2026-W51 | 107.9 | 72.8 | 59 | **0.81** | 15.7 | 155 | **9.87** | 19.5 |
| `agy:gemini:b` | 2026-W52 | 128.6 | 73.1 | 59 | **0.81** | 52.0 | 551 | **10.60** | 3.6 |
| `agy:claude_gpt` | 2026-W51 | 88.9 | 0.0 | 0 | — | 86.6 | 12 | **0.14** | 2.3 |
| `agy:claude_gpt` | 2026-W52 | 89.7 | 25.0 | 0 | 0.00 | 64.7 | 13 | **0.20** | 0.0 |
| `agy:claude_gpt:b` | 2026-W51 | 19.1 | 0.2 | 0 | 0.00 | 18.9 | 0 | **0.00** | 0.0 |
| `agy:claude_gpt:b` | 2026-W52 | 179.2 | 34.5 | 0 | 0.00 | 144.6 | 29 | **0.20** | 0.0 |

*Partial W50 tail (`2026-12-13` 18:45–23:59Z, 6.8 pp total across pools) is included in fleet totals.*

**Fleet-wide yield by deliverable kind (14d):**
- **Code changes:** `2.034` merged PRs per 1% code allowance (`1,832 PRs / 900.8 pp`).
- **Reviews:** `4.632` accepted reviews per 1% review allowance (`2,704 reviews / 583.8 pp`). Native Claude (`16.7–18.7/1%`) and AGY Gemini (`9.3–10.6/1%`) beat `agy:claude_gpt` (`0.14–0.20/1%`) by **50×–90×**.
- **Life & history pages:** `0.190` published pages per 1% life/history allowance (`58 pages / 305.0 pp`, or **5.26 pp per page**).
- **A1 lessons:** `0.0367` finished A1 lessons per 1% lesson allowance (`7 lessons / 190.9 pp`, or **27.3 pp per lesson**).

### 2.3 Three-Factor Decomposition: `Cost = Runs × Text Read per Run × Model Price`

| Kind of work | Factor 1: Runs started (`done`) | Factor 2: Median input tokens / run (Cache hit %) | Median output tokens / run | Factor 3: Weighted input list price ($/1M) | Total API-equiv USD | Allocated allowance (pp) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **Lesson** | 1,573 (1,430) | 1,827,081 (97.7%) | 19,211 | $3.87 | $5,021 | 190.91 |
| **Life or history page** | 1,670 (1,538) | 4,949,104 (96.4%) | 22,504 | $4.46 | $7,049 | 304.96 |
| **Code change** | 2,907 (2,381) | 7,581,009 (98.0%) | 26,389 | $4.52 | $16,245 | 900.79 |
| **Review** | 5,204 (4,976) | 1,523,568 (93.8%) | 15,826 | $2.84 | $6,523 | 583.81 |
| **Lead** | 570 (454) + interactive | 5,249,516 (98.7%) | 37,085 | $3.07 | $4,016 (dispatched) | 410.59 |

**What drives cost per kind:**
- **Lessons & life/history pages** are dominated by **Factor 1 (runs)** and **Factor 3 (frontier model prices: $3.87–$4.46/M)** — 12+ sequential stages plus multiple re-reads/re-teaches all running on frontier seats (`Opus 5.6`, `Astra 6.3`, `Neon High`).
- **Code changes** are dominated by **Factor 2 (7.58M median tokens read per run)** and **Factor 3 ($4.52/M)** — frontier models exploring large repositories over many turns.
- **Leads** are dominated by **Factor 2** (interactive Claude leads hit 337k median per-turn context; Codex `turn-*` leads read 27.2M–537M cumulative tokens over 8 hours) combined with polling turns.

---

## 3. AC-02: Where the Last 14 Days of Allowance Went (Sums to 100%)

### 3.1 Mutually Exclusive Waterfall Attribution (2,392.26 pp Total)

To prevent double-counting overlapping waste factors, allowance is attributed in a fixed, mutually exclusive waterfall using **only directly measured transcript rates** (separate for `dispatched_worker` vs `interactive_lead`, zero arbitrary multipliers). Because waterfall order shifts overlap between categories, the standalone (un-waterfalled) gross overlap of each factor is listed alongside it.

| Bucket | Share of 14d allowance | Allocated pp | Standalone gross overlap (pp) | Primary evidence |
| --- | ---: | ---: | ---: | --- |
| **First runs (productive baseline)** | **40.06%** | 958.30 | — | Residual productive first-pass compute |
| **Long histories (>100k per-turn excess)** | **18.75%** | 448.47 | 692.1 | Claude leads: 71.5% excess >100k; Claude workers: 60.2%; Codex workers: 37.3% |
| **Failed or cancelled starts** | **14.16%** | 338.80 | 338.8 | 473 post-launch `failed` (incl. 148 `changes_report_missing_or_invalid`), 349 `no_deliverable`, 195 `cancelled`, 48 `rate_limited`, 35 `crashed`, 26 `timeout`, plus `BLOCKED` results |
| **Waiting agents (polling / wait turns)** | **11.56%** | 276.49 | 312.0 | Claude leads: 35.2% of tokens on wait/poll (`68,633` calls); Codex workers: 22.1% (`16,019` calls); Claude workers: 16.0% (`29,882` calls) |
| **Repeated rounds** | **10.58%** | 253.20 | 325.5 | Round 2+ PR reviews (481 multi-round machinery PRs alone), fix passes, re-reads, re-teaches |
| **Too large a model for the job** | **4.83%** | 115.47 | 207.7 | Frontier models (`Opus`/`Astra`/`Neon`/`Sol`) on low-risk, mechanical, recon, or small bounded jobs (price delta vs family peer) |
| **Unattributed outside telemetry** | **0.05%** | 1.20 | 1.2 | Meter drops with no overlapping local task or session |
| **Reading the same files again** | **0.01%** | 0.33 | 0.4 | Strict lower bound: raw duplicate `Read` tool_result payload tokens (`46.7%` of Claude worker reads and `33.8%` of lead reads were duplicate file paths, `6,444` duplicate reads total; their *compounded* re-read cost across subsequent turns sits inside `long_histories`, and cross-round file re-reads sit inside `repeated_rounds`) |
| **Total** | **100.00%** | **2,392.26** | — | Exact reconciliation across all 8 active pools |

### 3.2 What Cannot Be Measured (Explicit Gaps)

1. **AGY (Gemini) per-turn history, polling, and duplicate file reads:** AGY does not write structured per-turn transcripts locally. Thus `556.2 pp` of `agy:gemini*` burn and `378.0 pp` of `agy:claude_gpt*` burn contribute `0 pp` to the transcript-derived `long_histories`, `waiting_agents`, and `reading_same_files_again` slices — making those three waste shares **conservative lower bounds**.
2. **Provider internal subscription-meter formulas:** Anthropic, OpenAI, and Google do not publish the exact formula mapping uncached, cached, and thinking tokens to weekly percentage points. API list prices are used as relative weights to split concurrent overlapping runs; Section 5.5 empirically verifies that cached tokens move the Gemini meter ~3.8× less per million tokens.
3. **Compounded within-session duplicate-read cost:** Counting only raw duplicate `Read` bytes without multiplying by remaining session turns yields `0.01%`, whereas `36.9%` of Claude `Read` tool calls re-read a file already read in the same session.
4. **Off-host / browser UI usage:** Appears only as unattributed allowance drops (`0.05%` in this window).

### 3.3 Testing the Four Known Observations (Measured, Not Believed)

| Observation | Verdict | Exact measured facts (14d window) |
| --- | --- | --- |
| *"A1 lesson 1 took 29 agents"* | **Undercounted by 2.5×** | **73 provider-started runs** (65 `done`, 8 failed/cancelled/`no_deliverable`, plus 1 live at window end) matched strict A1 lesson 1 IDs in 14 days, reading **633.6M input tokens** (**$343.61** API-equivalent). The Dec 23–25 pass alone ran 40 agents; teacher-reading ran 4 parallel slices three separate times (14 Neon runs). |
| *"One PR used all six review rounds (#14870)"* | **Confirmed — and closed unmerged** | `learn-ukrainian/learn-ukrainian.github.io#14870` (2 files, `+377/-23`, 7 commits) consumed **6 completed review rounds** (3 round extensions + 1 failed round), reading **10.06M Codex input tokens** for review alone, and was then **CLOSED unmerged** (`0` finished work). |
| *"Several starts failed on 27 Dec due to missing path, file, or right"* | **Confirmed in two layers** | On `2026-12-27`: **153 setup/boundary/eligibility pre-launch refusals** (`66` `route_eligibility`, `54` `review_setup_refusal`, `22` `setup_refusal`, `11` failed network/placement — 0 model tokens burned, wasted driver turns) PLUS **98 post-launch non-done tasks** (incl. `22` `no_commits_no_changes`, `13` `cancelled`, `8` `placement_import_refused`, `3` `agy_read_only_boundary`) AND **14 started tasks whose `.result` reported `BLOCKED`** on a missing path, file, grant, or right. |
| *"Leads carry long histories up to ~200,000 tokens"* | **Severely understated** | Across 131 deduplicated Claude interactive lead sessions (76,880 API turns): **median per-turn context = 336,605 tokens**, **p90 = 545,892**, **p99 = 674,149**, **max = 735,174**; **87.0% of lead turns exceed 200,000 tokens**. Dispatched Claude workers hit **p50 = 222,885** (max `966,823`). Codex dispatched workers/turns hit **p50 = 140,889**, **p90 = 227,395**, **max = 450,086**, with **8.2% of tokens crossing the 272k 2× price cliff**; top 8-hour `turn-*` Codex leads read **379M–537M cumulative input tokens** each. |

---

## 4. AC-03: Published CLI-Compatible Methods (Primary Sources With Dates)

Filtered strictly to methods that work with **subscription accounts through the CLIs we actually use** (Claude Code, Codex CLI, AGY CLI, OpenCode). Server-only methods (custom KV eviction, speculative decoding, Batch API) are excluded.

| Method | Primary source & date | Measured gain in source | Applies to our CLIs? | What it promises here |
| --- | --- | --- | --- | --- |
| **1. Observation masking (drop old tool outputs)** | Lindenbauer et al. (JetBrains Research), *"The Complexity Trap"*, `arXiv:2508.21433`, **2025-08-29** | Cuts SWE-agent token cost **~50%** while matching or beating LLM summarization; hybrid adds **+7%–11%** | **Yes (partly via CLI compaction & externalized scratch)** — workers/leads can write bulky outputs to scratch files and keep 1-line pointers | Directly attacks our **18.8%** `long_histories` bucket without paying LLM summarization overhead |
| **2. Stable-prefix ordering & KV-cache discipline** | Y. Ji (Manus), *"Context Engineering for AI Agents"*, **2025-07-18**; Anthropic, *"Effective Context Engineering"*, **2025-09**; M. Bolin (OpenAI), *"Unrolling the Codex Agent Loop"*, **2026-01-23**; Google, *"Gemini Implicit Caching"*, **2025-05-08** | **75%–90%** input cost reduction (10× cheaper cached reads on Anthropic/OpenAI/Gemini) when prefixes match byte-for-byte | **Yes (within-session & Codex/Claude; AGY requires warm `--conversation` waves)** — our own `runtime_context.py` currently inserts `spec.task_id` *before* the 3k-token `<dispatch-context>` on placed workers! | Moving per-task headers *after* shared static text preserves cache; warm 6-item waves proved **61.6%** savings on AGY (Trial 5) |
| **3. Deferred tool loading & programmatic tool calling** | Anthropic, *"Introducing Advanced Tool Use"*, **2025-11-24** (GA **2026-02-17**) | **-85%** tool-definition tokens (Tool Search); **-37%** total tokens on multi-tool workflows (Programmatic Tool Calling) | **Yes** — Claude Code already supports `syncClaudeAiSkills: false` & disabling unused tools (`docs/research/prompt-audit-2026-12.md` measured 9,200 redundant startup tokens/session); batching shell probes in one script mirrors PTC | Cuts startup bloat (~19% on Claude) and eliminates multi-turn poll/probe loops |
| **4. Structured localization + pre-bundled context (Agentless)** | Xia et al., *"Agentless: Demystifying LLM-based Software Engineering Agents"*, `arXiv:2407.01489`, **2024-07** | **10×–12× lower cost** ($0.34–$0.70/issue) vs open-ended agentic search loops on SWE-bench Lite with higher resolve rate | **Yes** — our dispatcher can pre-bundle target files/symbols into `<task>.inputs/` before launching CLI workers | Trial 3b confirmed **-83.7% input tokens / -47.5% cost (1.9×)** when bundled files are complete (must keep search fallback) |
| **5. Verifier-gated model cascades & learned routing** | Chen et al., *"FrugalGPT"*, TMLR **2024-12-19** (`arXiv:2305.05176`); Ong et al., *"RouteLLM"*, `arXiv:2406.18665` (ICLR 2025, **2024-06**); Aggarwal et al., *"AutoMix"*, NeurIPS **2024** (`arXiv:2310.12963`) | **50%–85%** cost reduction (up to **98%** in FrugalGPT) at >=95% of frontier quality | **Yes** — dispatcher already supports multi-model routing (`Haiku`/`Sonnet`/`Opus`, `Luna`/`Sol`/`Astra`, `Hydrogen`/`Neon`) | Trial 4c confirmed **-43.8% cost (1.78×)** on bounded checked jobs; Trial 4b proved cascades **lose money** without high first-try pass rate |
| **6. Shift-left static checks inside code review** | Sadowski et al. (Google), *"Lessons from Building Static Analysis Tools at Google"* (Tricorder), CACM **2018-04** | Thousands of defects fixed daily before human review when false-positive rate kept `<10%` | **Yes** — pre-push hooks, Ruff, mypy, guardrails, and affected pytest run directly in CLI before `review-loop` | Eliminates **19%** of Round-2 reviews in `machinery` (Trial 1) and **148** post-run `changes:` failures |

---

## 5. AC-04: Five Controlled Trials on Real Finished Jobs (Before/After, Blind Judged)

All trials ran on real finished jobs from the last 14 days of `agentic-machinery/machinery` with identical quality checks. Where outputs required qualitative judgment (Trials 2, 3b, 4c), arm labels were stripped, pairs were randomly ordered (`Candidate X` / `Candidate Y`), and scored blindly before unblinding.

### 5.1 Trial 1: Deterministic Code Checks Before First Model Review (`n = 20` Real Multi-Round PRs)

- **Jobs:** 20 real multi-round `machinery` PRs (`#3854`–`#3887`; 16 carried structured Round-1 JSON findings totaling **40 P0–P2 blockers**).
- **Result:** Because `machinery` already enforces Ruff and commit trailers pre-push, Ruff caught 0 *new* R1 defects (2 pre-existing file warnings unchanged across rounds) and trailers passed 20/20. However, **4 of 40 (10.0%)** Round-1 blockers were deterministic repository-invariant or pytest failures (3 hardcoded-parameter guardrail violations on PRs `#3880`, `#3874`, `#3863` + 1 failing existing admission test on `#3857`). On **3 of 16 PRs (18.8%)**, that deterministic failure was the **sole** Round-1 blocker, meaning a mandatory pre-review invariant+pytest gate would have eliminated Round 2 completely — saving **2.27M Round-2 review tokens (10.2% of all R2 tokens across the 20 PRs)** plus the author fix cycle at **0 model tokens** and **0 quality loss**. Fleet-wide, validating the `changes:` line and CI gate deterministically before termination/review dispatch also prevents the **148** post-launch `changes_report_missing_or_invalid` failures and **526** `review_setup_refusal` starts seen in 14 days.

### 5.2 Trial 2: Repeat Reading Only Changed Lines (`n = 12` Real Multi-Round PRs, Blind Judged)

- **Setup:** `gemini-4-neon-high` reviewing Round-2 fix commits given Round-1 findings + either **Control** (full PR diff `base..head_r2`) or **Treatment** (delta diff `head_r1..head_r2`).
- **Measured cost (10 matched pairs where both finished; Control timed out at 150s on PR `#3865` where Treatment succeeded; both timed out on `#3869`):**
  - **Overall matched (`n = 10`):** Input tokens `205,572 -> 158,975` (**-22.7%**), output/thinking tokens `115,954 -> 98,279` (**-15.2%**), API-equivalent cost `$2.356 -> $1.951` (**-17.2%**).
  - **Clean targeted fixes without a `main` merge (`#3881`, `#3878`, `#3873`):** Cost dropped **56%–82%** and wall time dropped **2.5×–4.1×** (e.g., `#3881`: `70.9s -> 17.1s`, output `10,718 -> 1,588`).
  - **Why overall savings shrank to 17%:** On PRs where a `main` branch merge occurred between Round 1 and Round 2 (`#3874`, `#3865`), naive `git diff head_r1..head_r2` pulled in **55k–71k chars of unrelated `main` commits**! Additionally, 74% of single-shot Neon cost was thinking tokens.
- **Blind quality judging (`n = 12`):** **8 ties, 2 Control wins, 2 Treatment wins** (`mean score 4.08 vs 3.92`). **Critical defect caught:** On **PR `#3862`**, Treatment **falsely approved** (`score 1.0` vs Control `5.0`) because an unresolved P1/test defect sat in unchanged lines hidden from the delta diff.
- **Verdict:** **Qualifies only with two mandatory guards:** (1) compute delta via `git range-diff` (stripping base-branch merges), and (2) always include the unchanged code hunks around every open Round-1 finding.

### 5.3 Trial 3 / 3b: Pre-Bundled Needed Files vs Agent Open Search (`n = 10` Fair Zero-Confounder Jobs, Blind Judged)

- **Methodological note on initial run (Trial 3, `n = 11`):** Our first run gave Control live tool access at `HEAD` (post-merge) while bundling `sha~1` (pre-merge) for Treatment; blind judging caught the confounder (`Control 6, Treatment 2, Tie 3`) alongside 5 Neon 150s thinking timeouts per arm, despite Treatment cutting matched input tokens by **95.8%** and cost by **50.3%**.
- **Clean zero-confounder re-run (Trial 3b, `n = 10` real codebase verification questions at identical `HEAD`, `gemini-4-hydrogen-medium`, 10/10 completion, 0 timeouts):**
  - **Control (open search):** `1,078,487` total input tokens (`279k` uncached + `799k` cached), `16,686` output tokens, `157.8s`, `$0.6636`.
  - **Treatment (bundled file, search disabled):** `176,003` total input tokens (**-83.7%**), `11,215` output tokens (**-32.8%**), `73.3s` (**-53.5%, 2.15× faster**), `$0.3481` (**-47.5%, 1.91× multiplier**).
- **Blind quality judging (`n = 10`):** **Control won 7, Tie 2, Treatment 1 (`4.80 vs 3.70`)**. Per-item inspection showed *why*: we truncated bundled files at 16 KB and disabled tool fallback, so on 4 questions (`Q04, Q06, Q09, Q10`) the needed helper sat past 16 KB or in a sibling file (causing `Q06` to refuse to answer, `score 1.0`). On the 6 questions where the bundle was complete, scores were nearly identical (**`4.67 vs 4.83`**).
- **Verdict:** **Pre-bundle full target files/AST symbols AND keep read-only search enabled as fallback** — never blind the agent by forbidding search.

### 5.4 Trial 4 (4b & 4c): Smaller Model First + Strong Model After Failed Check (`n = 12` Hard + `n = 15` Bounded, Blind Judged)

- **Exact break-even condition:** Cascading small model $S$ before strong model $L$ saves cost iff first-try pass rate $p_S > c_S / c_L$ (`~45%` for Hydrogen→Neon; `~5%` for Haiku/Luna→Opus/Sol).
- **Trial 4b — Hard single-shot multi-hunk bug fixes (`n = 12` real `machinery` commits, verified by real `pytest + ruff`):**
  - `gemini-4-hydrogen-medium` passed only **2/12 (16.7%)** first try, escalating **10/12 (83.3%)** to `gemini-4-neon-high` (which itself timed out at 120s on 6/12 Control calls). Because `16.7% << 45%`, the cascade **lost money (`$1.432 vs $0.772`, +85% cost)**!
- **Trial 4c — Bounded commit tier/module/summary classification (`n = 15` real 14-day commits, verified deterministically against `review_tiers.yaml`):**
  - **Control (always Neon High):** Passed **14/15 (93.3%)**, `127.5s`, `$0.7511`.
  - **Treatment (Hydrogen Medium first → Neon High on check failure):** Hydrogen passed **14/15 (93.3%)** first try, escalated **1/15**, achieved **15/15 (100.0%)** final pass, ran in **`89.4s` (-29.9% faster)**, and cost **`$0.4224` (-43.8%, 1.78× multiplier)**!
  - **Blind prose judging on the 14 passing summaries:** Neon still won **11–3 (`4.79 vs 4.21`)** on prose richness (every Hydrogen summary was accurate `4/5`, slightly less detailed than Neon's `5/5`).
- **Verdict:** **Strong win ONLY for bounded tasks with a hard deterministic verifier where $p_S > c_S / c_L$.** Never cascade hard open-ended code fixes or subjective prose onto Hydrogen→Neon; use Haiku/Luna→Opus/Sol for mechanical/triage/recon cascades where a 20×–40× price gap makes break-even trivial (`>5%`).

### 5.5 Trial 5: Fixed Prefix First and Identical + Weekly Meter Sensitivity (`n = 12` Real Commits)

- **Setup:** 12 real merged commits paired with an ~8,000-token static project rules/tier block on `gemini-4-neon-high`. Three arms:
  - **Arm A (Control — variable task/nonce/timestamp header FIRST, 12 fresh `agy -p` sessions):** `229,116` uncached input, **`0` `cache_read_tokens` (0.0%)**, `18,959` output, `179.1s`, `11/12` valid JSON, **`$0.9717`**.
  - **Arm B (Treatment 1 — byte-for-byte identical static prefix FIRST, 12 fresh `agy -p` sessions):** `228,434` uncached input, **`0` `cache_read_tokens` (0.0%)**, `17,750` output, `171.6s`, `11/12` valid JSON, **`$0.9516` (-2.1%, ZERO cache reuse)**.
  - **Arm C (Treatment 2 — identical static prefix ONCE, 12 commits in 2 warm `--conversation` waves of 6 turns):** True cumulative wave totals (`wave 0 final + wave 1 final`): **`62,074` uncached input (-72.9%)**, **`224,437` `cache_read_tokens` (78.3% cache hit!)**, **`7,958` output/thinking (-58.0%)**, **`118.5s` (-33.8% faster)**, `11/12` valid JSON (`10/12` exact risk+review agreement with Arm A), **`$0.3729` (-61.6%, 2.61× multiplier)**!
- **Why Arm B got 0% cache reuse:** `agy -p` injects per-conversation metadata/timestamps before the user prompt and scopes KV cache to the conversation ID. Fixing `runtime_context.py` (moving `spec.task_id` *after* `<dispatch-context>`) helps Claude/Codex cross-task caching, while **AGY requires warm mini-wave sessions (`--conversation`, <=6 items so context stays <35k)** to unlock cache reuse.
- **Does the weekly meter actually move less?**
  - *Live Trial 5 meter:* Shared with 1–4 concurrent `agy:gemini:b` workers (dropped `34.7% -> 34.1%` during Arm A with 4 concurrent workers, stayed flat at `34.1%` across Arms B & C within the 5-minute poll interval — confounded at 0.1% meter granularity by concurrent traffic).
  - *High-N 14-day empirical proof (`n = 4,178` real `gemini-4-neon-high` runs with start/finish meter readings):* Runs with `<70%` cache hit (`n = 109`) moved the weekly meter **`0.2082 pp` per 1M total input tokens**, whereas runs with `>=95%` cache hit (`n = 821`, despite 4.6× higher output per run!) moved the meter **`0.0551 pp` per 1M total input tokens** — **3.78× less weekly meter burn per million input tokens!**

---

## 6. Second Question (Owner Order): Tiny Specialized Models (<= 4B Parameters on CPU / Mini PC)

> *Constraint: Train nothing in this research. Look first at `learn-ukrainian #8010` and `#4636`.*

### 6.1 Prior Evidence Here (`#8010`, `#8338`, and `#4636`)

1. **`learn-ukrainian #8010` (200-Item Pilot Canary on Gemma 3 4B) — WITHDRAWN / NOT RELIABLE:** Audited under `#8338` and withdrawn on `2026-09-25`. The saved adapter had only 4 layers and hidden dim 256 (a synthetic stand-in script), not Gemma 3 4B's real 34 layers / 2560 dim, and the 6,000-row corpus failed dataset acceptance checks (`97.53%` template duplication, `14.10%` exact duplicates, `99` forbidden Soviet СУМ-11 citations, missing held-out split).
2. **`learn-ukrainian #8338` (First real GPU LoRA run, `Qwen2.5-0.5B-Instruct` on Tesla T4, 250 steps / 802s):** Fine-tuning **severely hurt** quality: valid format rate collapsed **`100.0% -> 2.8%`** (`97.2%` unclosed `<thought>` tags), false-positive harmful edits on clean Ukrainian controls jumped **`52.67% -> 99.83%`**, dialect preservation collapsed **`19.33% -> 0.33%`**, historical preservation collapsed **`10.50% -> 0.50%`**, and calque elimination stayed **`0.00%` (0/400)**.
3. **`learn-ukrainian #4636` (Closed `NOT_PLANNED`, `2026-07-28`):** Explicit operator policy: *"Fine-tuning from harness traces, training datasets, and DPO/alignment work are explicit non-goals. No training-data inventory may be derived from public gold."*

### 6.2 Provider Terms of Service on Training Data (Primary Sources)

- **Anthropic Commercial Terms of Service** (`https://www.anthropic.com/legal/commercial-terms` and Bedrock terms, active 2025–2026): Expressly prohibits accessing Services *"to build a competing product or service, including to train competing AI models except as expressly approved by Anthropic."*
- **OpenAI Terms of Use** (effective `2026-01-01`, `https://openai.com/policies/terms-of-use/`) & **Services Agreement** (updated `2025-12-01`, `https://openai.com/policies/row-terms/`): Prohibits using Output *"to develop models that compete with OpenAI."*
- **Google Gemini API Additional Terms** (rev. `2026-03-23`, `https://ai.google.dev/terms`): Prohibits using Services *"to develop models that compete with the Services (e.g., Gemini API or Google AI Studio)."*

**Legal consequence:** **Zero frontier-model outputs (Claude/Codex/Gemini traces, reviews, or synthetic labels) may be used to train a local 4B model.** Any local training data must come strictly from **human-authored corpora, open dictionaries (`VESUM`/`ULIF`/UA-GEC), human-recorded audio, or deterministic system/CI outcomes**.

### 6.3 Head-to-Head Comparison Across All Four Candidates

Measured on our own real labelled examples (both error types reported: **FP** = false positive / over-flag, **FN** = false negative / missed defect). Rented GPU QLoRA cost for a 1B–4B model (3 epochs on 2k–10k rows, ~0.5–2 hours): **$0.34–$0.89/hr** on RunPod RTX 4090 or **$1.19–$2.09/hr** on RunPod A100 80GB (`https://www.runpod.io/pricing`), or **$0.44–$1.41/hr** median on Vast.ai (`https://vast.ai/pricing`) — roughly **$1–$5 per training run**, while **data curation, eval suites, and drift upkeep dominate total cost (days/weeks of engineering per quarter)**.

| Candidate task | Clean labelled examples we really have | 1. Plain code (measured FP / FN) | 2. Ready small model, no training (measured FP / FN) | 3. Trained tiny model <=4B (measured / expected) | GPU train cost & upkeep | Verdict (earns <=4B model?) |
| --- | --- | --- | --- | --- | --- | --- |
| **1. Recording vs text, stress & mood** | **2,241 `.wav`** files + **39** check manifests + **230** audio task records (note: human-verified stress/mood error labels are sparse; raw transcripts exist) | **Cannot hear audio** (`FN = 100%` for mispronunciation, wrong stress, flat/robotic mood; plain code only checks file duration/silence/clipping) | **Strong for text match:** Off-the-shelf CPU ASR (`faster-whisper-small` ~0.24B / `MMS-300M`, ~0.5–1s/clip on CPU, Apache/MIT) catches missing/wrong words; **weak on Ukrainian lexical stress & learner mood** without stress-aligned acoustic scorer | Acoustic stress/prosody classifier (~0.3B wav2vec2/HuBERT head) on human-labelled Ukrainian audio; zero ToS conflict if labels are human/owner verdicts | ~$2–$5/run on 1×4090; **Medium upkeep** (new voices/TTS engines shift acoustics) | **YES (#1 candidate — ready CPU ASR first; train tiny stress/mood head only once >=500 clean human-labelled clips exist)** |
| **2. Sorting messages, failures & tickets** | **8,838** 14d labelled failure records (`6,596` infra, `1,315` setup, `927` worker) — 100% deterministic system labels, ToS-clean | **Structured fields (`n = 30` held-out): 100.0% acc (`0/15 FP`, `0/15 FN`)**. Raw stderr keywords (`n = 300`): `86.3%` (`31.8% FP`, `0.0% FN`) | Zero-shot `gemini-4-hydrogen-medium` on raw error text (`n = 30`): **90.0% acc (`20.0% FP`, `0.0% FN`)** — *worse* than structured plain code | Unnecessary for task failures; only unstructured free-text external tickets could benefit, and ready `Haiku`/`Luna` already costs `$0.0002`/ticket | ~$1–$3/run; **High drift upkeep** (error strings & labels change weekly as code evolves) | **NO — plain code on structured fields already hits 100% at 0 ms** |
| **3. Job difficulty for the router** | **11,982** 14d task runs (`7,592` train / `4,390` held-out test; `23.9%` hard) — 100% deterministic outcome labels, ToS-clean | **10-line tabular lookup** on 4 pre-dispatch fields (`mode, review, turn, risk`), `n = 4,390` held-out: **90.5% acc (`5.7% FP` over-escalate, `21.5% FN` under-route caught by verifier)** | Overkill (adds 2–10s latency per dispatch for metadata a table scores in 0.1 ms) | Classical tabular model (logistic regression / gradient-boosted trees, <50 KB on CPU) beats a 4B LLM on speed, calibration, and zero hallucination | **$0 GPU** (trains in 0.5s on CPU); **Low upkeep** (re-fits automatically nightly from task outcomes) | **NO 4B LLM — use plain code + tiny CPU tabular scorer (0 GPU, <1 ms)** |
| **4. First filter for suspicious Ukrainian** | **8,937** UA-GEC sentences + **2,190** mined calques + **1,800** STEM controls + **1,646** ZNO items + **1,000** held-out eval (`400` calque / `600` clean) + **600** dialect/historical protection | `VESUM` absence rule (`n = 30` from held-out suite): **56.7% acc (`0/15 FP`, `13/15 = 86.7% FN`)** — misses semantic calques built from valid Ukrainian words; phrase-list rules improve recall but miss context | Zero-shot `gemini-4-hydrogen-medium` (`n = 30`, same items, `$0.035` total for all 30): **100.0% acc (`0/15 FP`, `0/15 FN`)**; whereas raw `Qwen2.5-0.5B` in `#8338` had `52.7% FP` and `0%` calque recall | **`#8338` real LoRA run failed catastrophically:** `99.83% FP` harmful edits, `0.33%` dialect preservation, `0%` calque elimination. A binary *flag-only* (non-generative) 1B–4B encoder/LoRA on clean UA-GEC + human gold could work, but only after fixing dataset acceptance failures | ~$3–$8/run on A100; **High upkeep** (constant risk of harming dialects/historical Ukrainian) | **NO training today — use `VESUM`+phrase rules + ready small model (`Hydrogen`/4B zero-shot) first** |

**Small-model summary (<= 3 tasks):** Out of the four candidates, **only ONE task** — **(1) audio recording vs text, stress, and mood** — genuinely earns a tiny local CPU model (starting with an off-the-shelf ~0.25B–0.3B ASR model for text match, and training a tiny stress/prosody head only after >=500 clean human-labelled clips exist). Tasks (2) and (3) are solved cleanly by **plain code / a <50 KB CPU tabular router** at 0 GPU cost and zero ToS risk, and task (4) is solved today by **plain dictionary rules + ready zero-shot small model** without repeating `#8338`'s training regression or reopening `#4636`.

---

## 7. AC-05 Status, Allowance Receipt, and Reproduction

- **AC-05 (cross-company adversarial audit):** Intentionally **not ordered here**; `claude-cto` will order Claude Opus 5.6 to audit both independent reports together once both finish.
- **Allowance receipt (`agy:gemini:b`):**
  - Before start (`2026-12-27T18:43:50Z`): **35.24% remaining**.
  - After all analysis, 5 live trials, blind judging, and small-model benchmarks (`2026-12-27T20:58:00Z`): **31.9% remaining**.
  - Total pool movement: **3.34 percentage points** (ceiling: 10.00 points; includes concurrent pool workers).
- **Reproducing AC-01 & AC-02:**
  ```bash
  "$LU_PYTHON" docs/research/compute-multipliers/yield_second.py \
    --tasks-dir "$LU_TASKS_DIR" \
    --usage-history "<path-to-usage-history.jsonl>" \
    --github-prs "<path-to-merged-prs.json>" \
    --pages-json "<path-to-pages-v1.json>" \
    --claude-session-dir "<claude-a-dir>" --claude-session-dir "<claude-b-dir>" \
    --codex-session-dir "<codex-a-dir>" --codex-session-dir "<codex-b-dir>" \
    --window-end 2026-12-27T18:45:00Z --window-days 14 \
    --output-json "<output.json>"
  ```

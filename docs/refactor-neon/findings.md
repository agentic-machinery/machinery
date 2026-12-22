# Machinery Refactor & Optimisation Findings (Gemini Neon Independent Audit)

- **Repository:** `agentic-machinery/machinery`
- **Audited base commit:** `8fc970915` (`main`, 2026-12-22 UTC)
- **Scope:** `lu_machinery/`, `agents_extensions/shared/hooks/`, `.githooks/`, `packaging/` (read-only audit; zero product code modified)
- **Card / authority:** `agentic-machinery/machinery#3170` (independent parallel map alongside `cto-opus56-hardcode`)
- **Reproducible scripts:** [`docs/refactor-neon/scripts/`](scripts/)
  - [`audit_hardcoded.py`](scripts/audit_hardcoded.py) — AST + shell/unit scan for hardcoded parameters across 6 families
  - [`audit_structure.py`](scripts/audit_structure.py) — module LOC, function LOC/McCabe CC/depth, exact AST clones, near-duplicate modules
  - [`audit_dead_code.py`](scripts/audit_dead_code.py) — AST import graph + repo-wide CLI/CI/systemd/skill reference scan
  - [`profile_hotpaths.py`](scripts/profile_hotpaths.py) — clean wall-clock import latency, separate `tracemalloc`/RSS memory pass, real read-only CLI timings, YAML loader benchmark, and `dispatch`/`review`/`fleet_comms`/`config_layer` operation profiling

## Executive Summary (Measured Headline Numbers)

| Dimension | Measured Result | Worst Hotspot |
| --- | --- | --- |
| **Hardcoded parameters** | **2,501** occurrences across **825** files (`limits` 1,280, `intervals` 467, `recipients` 351, `model_ids` 295, `hosts_urls` 77, `paths` 31) | `lu_machinery/release_cut.py` (74), `publish/github.py` (57), `adapters/agy.py` (45 model IDs), `lib/launcher_core.sh` (47) |
| **Slowest / highest-RAM paths** | `dispatch list --status running`: **19.64 s, 1,607 MiB RSS**; `dispatch worktrees`: **13.78 s, 1,209 MiB RSS**; `resolve_reviewer()`: **2.84 s** (5.98 s profiled, 150,532 JSONL lines); `fleet_comms` CLI import tax: **930 ms** | `dispatcher/cli.py:2475`, `dispatcher/store.py:1960`, `review/reviewer_resolver.py:214`, `fleet_comms/cli.py:55`, `config_layer/loader.py:130` |
| **YAML / config-layer tax** | Pure-Python `SafeLoader`: **127.96 ms** on `model_catalog.yaml` vs `StrictCSafeLoader`: **8.79 ms (14.6x faster)**; `config_layer check`: **1,660 ms** | `config_layer/loader.py:130`, `config_layer/schemas.py:1641`, 62 `yaml.safe_load` call sites |
| **Duplicated code** | **27** exact AST function clone groups (>=12 LOC); **9** systemd/launchd installers (**2,180 LOC**, Jaccard up to **0.912**); **35** `_git`/`_run_git` helpers; **44** `_JSON_MAX_DEPTH` constants | `orchestration/install_*_{timer,launchd}.py`, `adapters/glm.py` vs `deepseek.py` (J=0.667), `check_rules_deployment.sh` vs `deploy_prompts.sh` (J=0.875) |
| **Verified dead code** | **7** confirmed dead/retired Python/shell modules (**679 LOC**) + **2** unreferenced packaged configs + **1** retired provider adapter (`glm.py`) with test-only baggage | `fleet_comms/external_reviews.py` (152L), `agent_runtime/adapters/glm.py` (211L), `session_end.sh` (111L), `agent_runtime/json_parse.py` (89L), `config/agents.yaml` |
| **Oversized modules & functions** | **795** modules / **512,659 LOC**; **148** modules >= 1,000 LOC (**301** >= 500 LOC); **219** functions >= 150 LOC; **684** functions CC >= 30 | `publish/github.py` (**8,463 LOC**); `dispatcher/cli.py:826 _dispatch` (**CC=498, 1,148L**); `merge_queue_keeper.py:3057 run` (**CC=441, 1,340L**) |

Size scale used below: **XS** (<0.5d, <100 LOC diff), **S** (0.5–1d, single area), **M** (1–2d, multi-file cohesive PR), **L** (3–5d, staged or multi-PR decomposition).

---

## 1. Hardcoded Parameters

Reproducible command:

```bash
.venv/bin/python docs/refactor-neon/scripts/audit_hardcoded.py
```

Verbatim summary output:

```text
Files scanned: 825
Total hardcoded parameter occurrences: 2501

Category counts (occurrences / unique files):
  hosts_urls    :    77 occurrences across   45 files
  intervals     :   467 occurrences across  198 files
  limits        :  1280 occurrences across  374 files
  model_ids     :   295 occurrences across   67 files
  paths         :    31 occurrences across   26 files
  recipients    :   351 occurrences across  115 files
```

Note: `lu_machinery/config/` and `lu_machinery/config_layer/` already provide a validated, stat-cached, live-overridable configuration layer (`lu_machinery/config/admission_limits.json`, `model_catalog.yaml`, `agent_defaults.yaml`, etc.). Every finding below represents operational parameters that bypass `config_layer` and require code releases to change.

### HC-01 — Model IDs, legacy display labels, and seat defaults duplicated across 67 files

- **Locations:**
  - `lu_machinery/agent_runtime/adapters/agy.py:768-850` (45 model slugs and legacy display labels: `_AGY_ARGON_SLUGS`, `_AGY_CARBON_SLUGS`, `_AGY_NEON_SLUGS`, `_AGY_HYDROGEN_SLUGS`, `_AGY_HELIUM_SLUGS`, `_AGY_RETIRED_CLAUDE_SLUGS`, `_AGY_MODEL_LEGACY_LABELS`)
  - `lu_machinery/lib/launcher_core.sh:115-190` and throughout (24 model IDs, including hardcoded driver/interactive defaults and lane selectors)
  - `lu_machinery/agent_runtime/registry.py:48-360` (20 hardcoded `default_model` / `cost_tier` / `capabilities` entries in `AGENTS = {...}`, including retired `glm-shadow`)
  - `lu_machinery/agent_runtime/adapters/acpx.py:180-209` (17 model IDs: `AGY_ACP_MODEL`, `CLAUDE_ACP_MODEL`, `CLAUDE_ACP_MIN_CLAUDE_CODE_VERSIONS`, `CURSOR_ACP_MODEL`, `CURSOR_ACP_ARGV_MODELS`, retired `GLM_ACP_MODEL`, `DEEPSEEK_ACP_MODEL`, `GEMMA_ACP_MODEL`)
  - `lu_machinery/deploy_codex_home.py:28-47` (12 model IDs: `EXPECTED["model"] = "gpt-6.1-terra"` and 10 `PROFILE_ROLES` tuples)
  - `lu_machinery/launchers/codex.sh:148-159` (6 hardcoded `gpt-6.2-sol` / `gpt-6-luna` branches)
  - `lu_machinery/ai_agent_bridge/_cli.py` (10 model IDs), `lu_machinery/ai_agent_bridge/routing_guard.py` (8), `lu_machinery/review/subject_seat.py` (7)
- **Evidence:** `audit_hardcoded.py` reports 295 model-ID literals across 67 files outside `lu_machinery/config/` (`claude-opus-5-5`: 34x, `gpt-6.2-sol`: 34x, `grok-4.7`: 20x, `qwen`: 12x, `gpt-6.3-astra`: 12x, `gemini-4-hydrogen-medium`: 11x, `gpt-6-luna`: 11x, `gemini-4-neon-high`: 9x, `deepseek-v4.1-flash`: 9x, `glm-5.3`: 7x). Direct file inspection confirms `deploy_codex_home.py:29` still defaults to `gpt-6.1-terra` and `launcher_core.sh:140` still documents `claude-opus-5-5[1m]` directly in shell rather than reading `agent_defaults.yaml`.
- **Proposed change:** Make `lu_machinery/config/model_catalog.yaml` + `agent_defaults.yaml` the sole source of model slugs, legacy alias maps, ACPX defaults/CLI-version floors, and Codex profile roles; expose one cached query helper (`lu_machinery/config_layer/agent_defaults.py` + `review/model_catalog.py`) and one shell JSON/TSV lookup helper for `launcher_core.sh` and `launchers/codex.sh`.
- **Risk:** Medium (model routing and launchers sit on critical dispatch paths; preserve exact refusal semantics for retired models).
- **Size:** M (split cleanly into adapter/registry PR + launcher PR).

### HC-02 — Provider token pricing and billing thresholds hardcoded in Python `Decimal` tables

- **Locations:** `lu_machinery/fleet/prepaid_status.py:24-56,495-520` (`DEFAULT_NEAR_CAP_USD=5.0`, `DEFAULT_WARM_USD=20.0`, `CODEX_API_PRICE_DATE`, `_CODEX_API_PRICES`, `_OPENAI_STEP_PRICES`, `_OPENAI_LONG_CONTEXT_TIERS` at `272_000` tokens, `_GEMINI_API_PRICES`, `_GEMINI_API_ALERT_FRACTION=Decimal("0.8")`, and Claude model price tables).
- **Evidence:** `audit_hardcoded.py` reports 15 model IDs + 1 threshold constant in `lu_machinery/fleet/prepaid_status.py`; lines 32–56 hardcode USD-per-million rates directly in Python.
- **Proposed change:** Move all token pricing tables, long-context thresholds, and alert fractions into a new `lu_machinery/config/model_pricing.yaml` validated by `config_layer/schemas.py`, preserving `Decimal` parsing so price updates require zero code releases.
- **Risk:** Low (pure data externalization; fail closed on missing/invalid pricing entries).
- **Size:** S.

### HC-03 — Loopback Monitor URL (`127.0.0.1:8765` / `localhost:8765`) and upstream URLs scattered across 45 files

- **Locations:**
  - `agents_extensions/shared/hooks/session-setup.sh:725,727,911` (`http://localhost:8765` and `http://127.0.0.1:8765` mixed in the same hook)
  - `lu_machinery/ops/verify_run.py` (`127.0.0.1:8765`, `127.0.0.1:8766`)
  - `lu_machinery/lib/codex_cc_route.sh` (`127.0.0.1:8317`, `localhost:8317`)
  - `lu_machinery/fleet/account_watch.py:540`, `lu_machinery/fleet/usage.py`, `lu_machinery/fleet_comms/cli.py`, `lu_machinery/fleet_comms/fleet_overview.py`, `lu_machinery/orchestration/thread_handoff.py`, `lu_machinery/orchestration/observer_heartbeat.py`, `lu_machinery/session_supervisor/remote.py`, `lu_machinery/ai_agent_bridge/monitor_client.py`
  - `lu_machinery/intake/kubedojo.py` (10 hardcoded GitHub release API URLs) and `lu_machinery/intake/cli_watch.py` (4 release API URLs)
- **Evidence:** `audit_hardcoded.py` found 77 host/URL literals across 45 files (`http://127.0.0.1:8765`: 29x, `http://localhost:8765`: 12x, `http://127.0.0.1:8766`: 4x, `http://127.0.0.1:8317`: 2x); `git grep -n "127\.0\.0\.1:8765\|localhost:8765" lu_machinery/ agents_extensions/shared/hooks/ | wc -l` = **48**.
- **Proposed change:** Add `lu_machinery/config/runtime_endpoints.yaml` (monitor loopback URL, auxiliary service ports, intake upstream release feeds) read via a tiny stdlib-only helper `lu_machinery/common/endpoints.py` (with `LU_MONITOR_LOOPBACK` env override) and one shell helper in `lu_machinery/lib/`.
- **Risk:** Low–Medium (must remain stdlib-only for hook callers and fail closed on invalid URLs).
- **Size:** M.

### HC-04 — Operational intervals, cooldowns, and alert thresholds hardcoded in `ops/context_guard.py`, `release_cut.py`, and `orchestration/`

- **Locations:**
  - `lu_machinery/ops/context_guard.py:175-210` (`ANCHOR_MAX_SENDBACKS=3`, `RELAUNCH_SETTLE_SECONDS=900`, `PREDECESSOR_EXIT_SECONDS=60`, `UNKNOWN_SCOPE_ALERT_SECONDS=600`, `LEAD_MISSING_ALERT_SECONDS=900`, `LEAD_MISSING_REALERT_SECONDS=3600`, `CTO_INBOX_RECIPIENT="claude-cto"`, `INBOX_WAKE_TICKS=2`, `INBOX_WAKE_COOLDOWN_SECONDS=900`, `INBOX_WAKE_STALE_TICK_SECONDS=900`, `WORK_WAKE_IDLE_SECONDS=840`)
  - `lu_machinery/release_cut.py:70-81` (`PRODUCT_TESTS_EXEC_TIMEOUT_S=1800`, `SLOT_WAIT_ATTEMPT_TIMEOUT_S=300.0`, `SLOT_WAIT_MAX_ATTEMPTS=3`, `SLOT_WAIT_BACKOFF_BASE_S=15.0`, `SLOT_WAIT_BACKOFF_CAP_S=60.0`, `_EXEC_TIMEOUT_GRACE_S=60`)
  - `lu_machinery/dispatcher/cli.py:40-41` (`_SILENCE_TIMEOUT_S=3600`, `_INITIAL_RESPONSE_TIMEOUT_S=600`)
  - `lu_machinery/orchestration/stalled_work.py` (17 interval/recipient/limit literals)
  - `lu_machinery/publish/github.py:49,657-1815` (54 hardcoded `timeout=15/30` and `_GITHUB_SUB_ISSUE_LIMIT=100`, `_MAX_PR_CLOSING_ISSUES=20`, `_DUPLICATE_CLOSED_WINDOW_DAYS=14`)
  - `agents_extensions/shared/hooks/session-setup.sh:62,364,366,504,940` (`SESSION_START_BUDGET_SECONDS=12`, `LEARN_UKRAINIAN_LOCK_TIMEOUT_SECONDS=1`, `THREAD_ROLLOVER_COMMAND_TIMEOUT_SECONDS=3`, `--timeout 2`, `--max-time 2`)
- **Evidence:** `audit_hardcoded.py` reports 467 interval literals across 198 files and 1,280 limit/timeout literals across 374 files (`timeout=30`: 164x, `timeout=60`: 66x, `timeout=5`: 38x, `timeout=120`: 37x, `timeout=10`: 33x, `timeout=15`: 29x, `timeout=300`: 16x; `_GIT_TIMEOUT_SECONDS=30`: 11x, `DEFAULT_GIT_TIMEOUT_SECONDS=30.0`: 5x).
- **Proposed change:** Group operational guard/supervisor timers into `lu_machinery/config/ops_intervals.yaml` (live-overridable via `config_layer`, just like `admission_limits.json`) and centralize subprocess timeout profiles (`git`, `gh`, `http`, `probe`) in `lu_machinery/config/timeouts.yaml` consumed by shared `git_exec` / `github_client` helpers.
- **Risk:** Medium (timeout/cooldown changes affect liveliness detectors; validate strict positive bounds in `config_layer/schemas.py`).
- **Size:** M.

### HC-05 — Recipients, channels, and account labels hardcoded across 115 files

- **Locations:**
  - `lu_machinery/release_cut.py` (26 occurrences: `claude-cto`, `cto`, `infra`, `machinery`)
  - `lu_machinery/fleet/account_watch.py:66,447,551,578,580` (17 occurrences: `gemini-a`, `gemini-b`, `claude-cto`, `cto`, `learn-ukrainian`)
  - `lu_machinery/lib/launcher_core.sh:99-126` (16 occurrences: `claude-cto`, `codex-cto`)
  - `lu_machinery/ops/context_guard.py:202` (12 occurrences: `claude-cto`, `cto`, `learn-ukrainian`)
  - `lu_machinery/api/planning.py`, `lu_machinery/api/ops_router.py` (hardcoded `claude-a`, `claude-b`, `codex-a`, `codex-b`, `agy-b`)
  - `lu_machinery/orchestration/stalled_work.py` (7 occurrences of `claude-cto`), `lu_machinery/signals/notify.py` (7 occurrences of `cto`/`epics`)
- **Evidence:** `audit_hardcoded.py` reports 351 recipient/channel/repo-slug literals across 115 files (`cto`: 80x, `machinery`: 80x, `claude-cto`: 73x, `epics`: 41x, `infra`: 28x, `learn-ukrainian`: 22x, `codex-cto`: 13x).
- **Proposed change:** Read canonical coordinator recipient (`cto_recipient`), alert channels (`cto`, `epics`), and account labels (`claude`, `codex`, `gemini`, `agy`) from `lu_machinery/config/fleet_communications.yaml` and `driver_lanes.json` / `contract_canary_accounts.yaml` via `config_layer` instead of scattering literal strings.
- **Risk:** Low–Medium (critical for clean CTO cutover between `claude-cto` and `codex-cto` per #2570 and #3165).
- **Size:** M.

### HC-06 — Hardcoded user/state paths outside `state_paths.py` and `host_context.py`

- **Locations:**
  - `lu_machinery/hygiene/lane_disk_retention.py` (`~/.claude`, `~/.codex`, `~/.cursor`)
  - `lu_machinery/agent_runtime/tool_config.py`, `lu_machinery/dispatcher/providers/__init__.py`, `providers/agy.py`, `providers/cursor.py` (`~/.gemini/config/mcp_config.json`, `~/.cursor/mcp.json`, `~/.gemini/antigravity-cli`)
  - `lu_machinery/agent_runtime/adapters/cursor.py` & `lu_machinery/fleet/usage.py` (`~/.config/cursor/auth.json`)
  - `lu_machinery/common/test_slots.py` & `lu_machinery/common/scratch.py` & `lu_machinery/ci/pytest_dispatch_cap.py` (`/var/tmp/lu`, `/var/tmp/lu/learn-ukrainian`, `/etc/machinery/host.v1.json`)
  - `lu_machinery/orchestration/install_*_timer.py` (`~/.config/systemd/user` repeated across 5 files)
- **Evidence:** `audit_hardcoded.py` reports 31 path literals across 26 files outside `lu_machinery/config/`.
- **Proposed change:** Route all provider config/auth paths and scratch/state roots through `lu_machinery/state_paths.py` and `lu_machinery/common/scratch.py` backed by `host_context` / `config_layer`.
- **Risk:** Low (ensure existing env overrides and sandbox path-confinement invariants stay intact).
- **Size:** S.

---

## 2. Performance & Memory Hotspots (`dispatch`, `review`, `fleet_comms`, `config_layer`)

Reproducible command:

```bash
.venv/bin/python docs/refactor-neon/scripts/profile_hotpaths.py
```

Clean wall-clock and separate-`tracemalloc` measurements (single-threaded, read-only, no load testing):

```text
=== IMPORT LATENCY (CLEAN WALL-CLOCK) & MEMORY (SEPARATE TRACEMALLOC) ===
    929.9 ms | peak  32485.6 KiB | RSS  52.1 MiB | lu_machinery.fleet_comms.cli (top self: reviewer_resolver 434.22ms)
    823.5 ms | peak  27843.7 KiB | RSS  46.8 MiB | lu_machinery.review.record_cf_verdict (top self: reviewer_resolver 461.42ms)
    760.6 ms | peak  22297.3 KiB | RSS  40.9 MiB | lu_machinery.review.reviewer_resolver
    760.6 ms | peak  28144.0 KiB | RSS  47.1 MiB | lu_machinery.review.closeout_cli (top self: reviewer_resolver 422.75ms)
    395.0 ms | peak  28689.0 KiB | RSS  46.6 MiB | lu_machinery.dispatcher.worker
    206.1 ms | peak  15550.8 KiB | RSS  32.7 MiB | lu_machinery.dispatcher.git
     24.5 ms | peak   3150.1 KiB | RSS  19.5 MiB | lu_machinery.dispatcher.cli
     22.1 ms | peak   2712.8 KiB | RSS  19.5 MiB | lu_machinery.dispatch

=== REAL READ-ONLY CLI PROBES ===
  19641.2 ms | rc=0 | RSS 1607.0 MiB | out=397759B | dispatch list --status running
  13784.2 ms | rc=0 | RSS 1208.9 MiB | out=  7875B | dispatch worktrees
   1660.2 ms | rc=0 | RSS  71.2 MiB | out=  1846B | config_layer check
   1262.3 ms | rc=0 | RSS  63.3 MiB | out=   910B | fleet_comms plane-status
    979.6 ms | rc=0 | RSS  51.9 MiB | out=  3344B | fleet_comms --help
    964.5 ms | rc=0 | RSS  47.0 MiB | out=  3643B | review.record_cf_verdict --help
    854.4 ms | rc=0 | RSS  47.0 MiB | out=  3491B | review.closeout_cli --help
     75.4 ms | rc=0 | RSS  18.3 MiB | out=  2182B | dispatch --help

=== YAML LOADER BENCHMARK ===
  lu_machinery/config/model_catalog.yaml: SafeLoader=127.96ms | CSafeLoader=9.78ms (13.1x) | StrictCSafeLoader=8.79ms (14.6x)
  lu_machinery/config/signals.yaml:       SafeLoader=73.89ms  | CSafeLoader=10.89ms (6.8x) | StrictCSafeLoader=10.61ms (7.0x)
  lu_machinery/config/pool_pace.yaml:     SafeLoader=22.08ms  | CSafeLoader=2.28ms (9.7x)  | StrictCSafeLoader=1.88ms (11.8x)
```

### PERF-01 — `dispatch list` and `dispatch worktrees` load 27,227 JSON files (684 MiB) into 1.05–1.61 GiB RAM and take 13.8–19.6 s

- **Locations:**
  - `lu_machinery/dispatcher/cli.py:2474-2477` (`dispatch list`) and `cli.py:2535-2559` (`_observe_listed`)
  - `lu_machinery/dispatcher/cli.py:507-542` (`_worktrees`) and `cli.py:495-504` (`_tree_size`)
  - `lu_machinery/dispatcher/store.py:1960-2039` (`list_tasks`)
- **Evidence:**
  - `profile_hotpaths.py`:
    - `dispatch list --status running`: **19,641.2 ms**, **1,607.0 MiB RSS** (unfiltered `dispatch list` timed out past **20,000 ms**).
    - `dispatch worktrees`: **13,784.2 ms**, **1,208.9 MiB RSS** to emit 7,875 bytes.
    - `store.list_tasks(include_archive=False)`: **8,553.2 ms** clean wall-clock over **109,573** directory entries (**27,227** JSON files, **683.85 MiB** on disk -> **24,847** parsed records).
  - Dedicated `cProfile` + `tracemalloc` on `store.list_tasks(include_archive=False)`:
    - Peak Python heap: **1,055.05 MiB** (`cur=1,053.07 MiB`, `5.06M` calls; `json/decoder.py:raw_decode` 13.98 s under profiler, `parse_task_record` 19.80 s, `classify_task_object` 2.70 s).
  - Root cause in `dispatcher/cli.py:2475`:
    ```python
    elif args.command == "list":
        result = [_observe_listed(record) for record in store.list_tasks(include_archive=args.all)]
        if args.status is not None:
            result = [record for record in result if record.get("status") == args.status]
    ```
    Even when `--status running` is passed, `cli.py` ignores `store.list_tasks(active_only=True)`, parses all 24,847 hot records into 1.05 GiB RAM, and calls `_observe_listed` (`worker._observe(copy.deepcopy(record))`) on **every single terminal record** (doubling RSS to **1.61 GiB**) before finally filtering by `args.status`! Similarly, `_worktrees()` parses all 684 MiB of full task JSON records (including large artifact/evidence blobs) solely to extract 5 small fields (`task_id`, `worktree_path`, `status`, `worktree_disposition`, `started_at`) and then runs sequential `du -s -B1 -x` subprocesses.
- **Proposed change:**
  1. In `dispatcher/cli.py:2474`, pass `active_only=True` when `args.status in {"spawning", "running"}` and `not args.all`; pass `statuses=frozenset({args.status})` when eligible; skip `copy.deepcopy` + `worker._observe` when `record["status"]` is already in `store.TERMINAL`.
  2. Add a streaming field-projected reader for `_worktrees()` (reading only worktree-bearing metadata or indexing worktree->task_id via a lightweight SQLite sidecar / active-plus-linked index) and support optional `--no-size`.
  3. Investigate/tighten hot-store archival cadence (separate hygiene task: 24,847 completed records in the hot directory should be archived).
- **Risk:** Medium (must preserve strict fail-closed semantics on unreadable records in `_worktrees()` and non-finite JSON handling in `_observe_listed`).
- **Size:** M.

### PERF-02 — `reviewer_resolver.resolve_reviewer()` linearly parses 150,532 historical JSONL lines (113.6 MiB) on every call (2.84–5.98 s per call)

- **Locations:**
  - `lu_machinery/review/reviewer_resolver.py:214-295` (`_published_review_rows`), `reviewer_resolver.py:139-151` (`_load_ledger_line`), `reviewer_resolver.py:108-112` (`_reject_duplicate_members`), `reviewer_resolver.py:346-375` (`read_recent_review_counts`).
- **Evidence:**
  - `profile_hotpaths.py`: single `resolve_reviewer()` call took **2,844.61 ms** clean wall-clock, **8,521.1 KiB** peak traced memory.
  - `cProfile` on single `resolve_reviewer()` call: **5,984.23 ms** total (`8,838,151` function calls):
    - `read_recent_review_counts`: **5.424 s** (90.6% of total)
    - `_published_review_rows`: **5.381 s**
    - `_load_ledger_line`: **150,527 calls**, **3.874 s**
    - `json_depth.loads`: **150,607 calls**, **3.662 s**
    - `_reject_duplicate_members`: **643,733 calls**, **0.678 s**
  - Ledger sizes: `publications.jsonl` = **10,324 lines (3.01 MiB)**; `rows.jsonl` = **140,208 lines (110.60 MiB)**.
  - Also corroborated by `lu_machinery/ci/pytest-file-durations.json`: 3 review catalog/resolver test files consume **385.0 s** out of **499.8 s** (77% of `tests/review/`): `test_review_cursor_grok_reviewer.py` (**149.58 s** for 18 parametrized functions, 0 subprocesses), `test_model_catalog_roles.py` (**141.94 s**), `test_luna_max_routing_contract.py` (**93.50 s**).
- **Proposed change:**
  1. For append-only `publications.jsonl` and `rows.jsonl`, read backward in fixed chunks from EOF (stopping once timestamps pass `cutoff - safety_slack`) OR pre-filter `rows.jsonl` lines by byte-substring match against the small set of in-window `published` task IDs before invoking strict `json_depth.loads()` (for `rows.jsonl`, 140,208 lines are parsed just to match the ~50–200 task IDs in `published`!).
  2. Cache parsed recent counts per `(dir_inode, pubs_stat, rows_stat, cutoff_minute)` in memory for multi-call callers and tests.
- **Risk:** Medium (preserve exact fail-closed validation on matched in-window rows and handle out-of-order/rewritten files via stat-key invalidation).
- **Size:** M.

### PERF-03 — Every `fleet_comms` CLI invocation pays a ~930 ms import tax from one eager import in `fleet_comms/cli.py:55`

- **Locations:**
  - `lu_machinery/fleet_comms/cli.py:55` (`from lu_machinery.fleet_comms.github_pr_metrics import collect_github_pr_metrics`)
  - Transitive chain verified via `python -X importtime`: `fleet_comms.cli` -> `fleet_comms.github_pr_metrics` (610.4 ms) -> `review.record_cf_verdict` (495.7 ms) -> `review.reviewer_resolver` (484.7 ms) -> eager import-time load of `model_catalog.yaml` + `agent_defaults.yaml`.
  - `lu_machinery/review/reviewer_resolver.py` (top-level eager `REVIEW_CANDIDATES` / `REVIEW_LADDERS` build).
- **Evidence:**
  - `profile_hotpaths.py`:
    - `import lu_machinery.fleet_comms.cli`: **929.9 ms**, **52.1 MiB RSS** (`reviewer_resolver` alone = **434.2 ms** self).
    - `fleet_comms --help`: **979.6 ms**, **51.9 MiB RSS**.
    - `fleet_comms plane-status`: **1,262.3 ms**, **63.3 MiB RSS** — even though `read_plane_status()` itself takes only **78.26 ms**!
    - Real CLI probes: `backlog` **1,144.6 ms**, `dead-letters` **1,161.1 ms**, `metrics` **1,192.0 ms**.
  - Compare with `lu_machinery.fleet_comms.message_plane`: **120.0 ms**, **25.6 MiB RSS**; `lu_machinery.dispatcher.cli`: **24.5 ms**, **19.5 MiB RSS**.
- **Proposed change:**
  1. Move `collect_github_pr_metrics` import inside the `github-metrics` subcommand branch in `lu_machinery/fleet_comms/cli.py` (and audit other single-subcommand imports in `cli.py` such as `efficiency_metrics`, `peer_relay`).
  2. Convert `REVIEW_CANDIDATES` / `REVIEW_LADDERS` in `lu_machinery/review/reviewer_resolver.py` to lazy module `__getattr__` (matching `lu_machinery/config.py:258-267`) so importing `record_cf_verdict` or `closeout_cli --help` does not parse `model_catalog.yaml` until needed.
- **Risk:** Low (module-level `__getattr__` preserves exact public attribute compatibility).
- **Size:** S.

### PERF-04 — Pure-Python `yaml.SafeLoader` in `config_layer/loader.py:130` (14.6x slower than `CSafeLoader`) + uncached catalog re-parse in `schemas.py:1641`

- **Locations:**
  - `lu_machinery/config_layer/loader.py:130` (`class _StrictSafeLoader(yaml.SafeLoader)` instead of `getattr(yaml, "CSafeLoader", yaml.SafeLoader)`)
  - `lu_machinery/config_layer/schemas.py:1641-1655` (`_active_packaged_catalog_models()` calls `yaml.safe_load(cat_path.read_text(...))` uncached on every `agent_defaults.yaml` load)
  - `lu_machinery/config_layer/loader.py:755,773` (`copy.deepcopy(result.data)` on every warm `load_runtime_config()` / `read_runtime_yaml()` call: **3.59 ms** per warm call on `model_catalog.yaml`)
  - 62 `yaml.safe_load` / `yaml.load` call sites across `lu_machinery/` using pure-Python `SafeLoader`.
- **Evidence:**
  - `profile_hotpaths.py`:
    - `model_catalog.yaml` (92.9 KB): `SafeLoader` = **127.96 ms** vs `CSafeLoader` = **9.78 ms (13.1x)** vs `StrictCSafeLoader` (with identical duplicate-key `ConstructorError`) = **8.79 ms (14.6x)**!
    - `signals.yaml` (35.2 KB): `SafeLoader` = **73.89 ms** vs `StrictCSafeLoader` = **10.61 ms (7.0x)**.
    - `pool_pace.yaml` (12.0 KB): `SafeLoader` = **22.08 ms** vs `StrictCSafeLoader` = **1.88 ms (11.8x)**.
    - `config_layer check`: **1,660.2 ms**, **71.2 MiB RSS**; cold load of all 32 configs = **1,454.4 ms** (with `model_catalog.yaml`, `agent_defaults.yaml`, and `area_assignments.yaml` each triggering 2 `yaml.load` calls).
    - `yaml.load` spy during `import fleet_comms.cli`: `model_catalog.yaml` (90,203 B) was parsed **TWICE** (`115.85 ms` via `_StrictSafeLoader` + `123.71 ms` via `schemas.py:1650` `SafeLoader`!).
- **Proposed change:**
  1. Subclass `getattr(yaml, "CSafeLoader", yaml.SafeLoader)` in `config_layer/loader.py:130` (preserving strict duplicate-key & scalar-error handling).
  2. Stat-cache `_active_packaged_catalog_models()` in `config_layer/schemas.py:1641` using `config_cache_key("model_catalog.yaml")` (or reuse the already-loaded `model_catalog.yaml` snapshot).
  3. Add a tiny `lu_machinery/common/yaml_fast.py` (`safe_load` using `CSafeLoader` with `SafeLoader` fallback) and switch high-frequency callers (`review/model_catalog.py`, `signals/`, `api/`).
  4. Offer a read-only `load_runtime_config_view()` (returning immutable proxy or opting out of `copy.deepcopy`) for read-only consumers of `model_catalog.yaml`.
- **Risk:** Low (`CSafeLoader` is shipped with the pinned `PyYAML` wheel; keep fallback to `SafeLoader` if ever absent).
- **Size:** S.

### PERF-05 — CI test suite duration concentration in `tests/dispatcher/` (1,938 s) and `tests/review/` (500 s)

- **Locations:** Recorded in `lu_machinery/ci/pytest-file-durations.json`:
  - `tests/dispatcher/` (30 files, **1,938.3 s** total): `test_write_boundary.py` (**324.20 s**, 60 tests, 43 subprocesses), `test_core_review_gate_supervision.py` (**223.64 s**), `test_core_branch_start.py` (**215.56 s**), `test_core_scope_verification.py` (**207.22 s**), `test_core_delivery_scope.py` (**122.41 s**), `test_core_admission.py` (**115.98 s**), `test_core_ownership_walk.py` (**115.56 s**).
  - `tests/review/` (28 files, **499.8 s** total): `test_review_cursor_grok_reviewer.py` (**149.58 s**), `test_model_catalog_roles.py` (**141.94 s**), `test_luna_max_routing_contract.py` (**93.50 s**).
  - `tests/fleet_comms/` (29 files, **48.0 s** total): `test_inbox_pending.py` (**17.47 s**, 36% of the entire `fleet_comms` suite; 7 subprocesses each paying the 930 ms `fleet_comms.cli` import tax!).
- **Evidence:** Direct query of `lu_machinery/ci/pytest-file-durations.json` + test file inspection.
- **Proposed change:** Fixing PERF-02, PERF-03, and PERF-04 directly eliminates the dominant review and `fleet_comms` test bottlenecks; for `tests/dispatcher/test_write_boundary.py` (324 s), share git-repo/worktree template fixtures via `copytree`/git-clone-local instead of re-initializing fresh repos and spawning 43 full Python/git subprocesses per run.
- **Risk:** Low.
- **Size:** S–M.

---

## 3. Duplicated Logic & Near-Duplicate Modules

Reproducible command:

```bash
.venv/bin/python docs/refactor-neon/scripts/audit_structure.py
```

### DUP-01 — 9 copy-pasted systemd/launchd installer modules (2,180 LOC) + split `systemd/` directories

- **Locations:**
  - 5 systemd timer installers (**811 LOC**):
    - `lu_machinery/orchestration/install_issue_quality_report_timer.py` (147L)
    - `lu_machinery/orchestration/install_tmp_sweep_timer.py` (158L)
    - `lu_machinery/orchestration/install_data_tier_timer.py` (170L)
    - `lu_machinery/orchestration/install_preserved_retention_timer.py` (112L)
    - `lu_machinery/orchestration/install_backup_timer.py` (224L)
  - 4 launchd installers (**1,369 LOC**):
    - `lu_machinery/orchestration/install_archived_thread_cleanup_launchd.py` (445L)
    - `lu_machinery/orchestration/install_worktree_cleanup_launchd.py` (414L)
    - `lu_machinery/orchestration/install_mac_observer_launchd.py` (372L)
    - `lu_machinery/orchestration/install_mac_project_state_launchd.py` (138L)
  - Split unit directories: `packaging/systemd/` (23 unit/slice files) vs `lu_machinery/packaging/systemd/` (11 unit files — zero filename overlap, two separate places to hunt for timers).
- **Evidence:** `audit_structure.py` measured AST shingle Jaccard similarities:
  - `install_issue_quality_report_timer.py` <-> `install_tmp_sweep_timer.py`: **J=0.912** (653 shared shingles)
  - `install_data_tier_timer.py` <-> `install_tmp_sweep_timer.py`: **J=0.731** (643 shared)
  - `install_data_tier_timer.py` <-> `install_issue_quality_report_timer.py`: **J=0.675** (607 shared)
  - `install_mac_observer_launchd.py` <-> `install_worktree_cleanup_launchd.py`: **J=0.621** (954 shared)
  - Exact AST clones: 3x `apply()` (18L), 3x `check()` (13L), 3x `_launchctl()` (15L), 2x `build_parser()` (45L).
- **Proposed change:** Extract one parameterized `lu_machinery/orchestration/_timer_installer.py` + `lu_machinery/config/scheduled_jobs.yaml` defining each timer's unit name, calendar schedule, and command; shrink each existing CLI module to a 10-line shim delegating to the shared installer. Consolidate systemd unit templates into one canonical packaged directory.
- **Risk:** Low–Medium (preserve CLI flags and `--dry-run`/`--check`/`--apply` behavior).
- **Size:** M.

### DUP-02 — Near-identical shell wrappers (`check_rules_deployment.sh` vs `deploy_prompts.sh`; 4 `run_*.sh` runners)

- **Locations:**
  - `lu_machinery/check_rules_deployment.sh` (33L) <-> `lu_machinery/deploy_prompts.sh` (33L): **J=0.875** — literally byte-for-byte identical except `--check` on line 33!
  - `lu_machinery/orchestration/run_mac_observer_heartbeat.sh` (35L), `run_scheduled_worktree_cleanup.sh` (35L), `run_archived_thread_cleanup.sh` (35L), `lu_machinery/api/run_monitor_api_supervisor.sh` (36L): **J=0.520–0.586** across all 6 pairs.
  - `agents_extensions/shared/hooks/goal-driver-stop.sh` <-> `release-thread-lease.sh`: **J=0.424**.
- **Evidence:** `audit_structure.py` shell shingle output + direct read of `check_rules_deployment.sh:1-33` and `deploy_prompts.sh:1-33`.
- **Proposed change:** Have `check_rules_deployment.sh` exec `deploy_prompts.sh --check "$@"` (or share one helper function in `lu_machinery/lib/`); extract a single `lu_machinery/lib/run_scheduled_job.sh` sourced by the 4 scheduled runner scripts.
- **Risk:** Low.
- **Size:** XS.

### DUP-03 — `agent_runtime/adapters/glm.py` <-> `deepseek.py` (J=0.667, exact 54-line `parse_response` clone)

- **Locations:** `lu_machinery/agent_runtime/adapters/glm.py:150-204` and `lu_machinery/agent_runtime/adapters/deepseek.py:194-248`.
- **Evidence:** `audit_structure.py` flags **J=0.667** (684 shared shingles) and an **exact 54-line AST clone** of `parse_response()`. Furthermore, GLM is retired per operator order 2026-10-23 (`rules/core.md` P2).
- **Proposed change:** Delete retired `glm.py` (see DEAD-05 below); if any OpenCode-backed adapters remain (`deepseek.py`, future providers), keep shared OpenCode stdout/event parsing in `adapters/_opencode_common.py`.
- **Risk:** Low.
- **Size:** S.

### DUP-04 — Cross-cutting micro-duplication: 35 `_git`/`_run_git` helpers, 44 `_JSON_MAX_DEPTH` constants, and 27 exact AST clone groups

- **Locations:**
  - **35** separate `def _git` / `def _run_git` wrappers across `lu_machinery/` (`21` `_git` = 378L, `13` `_run_git` = 255L, plus variants) with inconsistent `timeout=15/30/60`, env sanitization, and error formatting.
  - **44** separate `_JSON_MAX_DEPTH = ...` definitions (`15x = 512`, `15x = 128`, plus ad-hoc values) instead of named profiles in `lu_machinery/common/json_depth.py`.
  - **2x 58L exact AST clone**: `agents_extensions/shared/hooks/guard-primary-checkout-write.py:586` and `guard-secret-print.py:286` (`_strip_shell_comments`).
  - **5x 14L exact AST clone**: `_default_root` across `ci/subprocess_timeout_guard.py:287`, `hygiene/lint_control_plane_sqlite.py:104`, `hygiene/lint_raw_rm_rf.py:73`, `hygiene/lint_tmp_paths.py:2669`.
  - **3x 12L exact AST clone**: `_parse_iso_dt` across `intake/cli_watch.py:68`, `intake/drift.py:170`, `intake/kubedojo.py:123`.
  - **2x 45L exact AST clone**: `_gates_module_name` across `orchestration/curriculum_readiness.py:57` and `orchestration/sources_watchdog.py:77`.
  - **2x 24L exact AST clone**: `_response_registry_text` across `api/epics_router.py:105` and `fleet_comms/fleet_overview.py:67`.
  - **Near-duplicate modules:**
    - `lu_machinery/ci/dependency_change_scope.py` <-> `frontend_change_scope.py` (**J=0.542**, exact 21L `git_merge_base` clone)
    - `lu_machinery/lint/lint_test_dates.py` <-> `lint_test_waits.py` (**J=0.376**, 2,280 shared shingles; exact 35L `_python_tests` and 22L `shrink_violations` clones)
    - `lu_machinery/session_canary/codex_lane.py` <-> `gemini_lane.py` (**J=0.356**, 751 shared shingles)
    - `lu_machinery/ai_agent_bridge/_ui_agy.py` <-> `_ui_codex.py` (**J=0.356**, 568 shared shingles)
    - `lu_machinery/fleet_comms/migrations.py` (830L) <-> `lu_machinery/pg_schema.py` (341L) (**J=0.378**, 367 shared shingles)
- **Evidence:** `audit_structure.py` + `git grep -c "def _git(\|def _run_git(" lu_machinery/ | wc -l` (= 35) + `git grep -n "_JSON_MAX_DEPTH\s*=" lu_machinery/ | wc -l` (= 44).
- **Proposed change:** Consolidate into `lu_machinery/common/git_exec.py` (backed by `config/timeouts.yaml`), named depth constants (`DEPTH_RECORD`, `DEPTH_PROVIDER_STREAM`) in `lu_machinery/common/json_depth.py`, and move `_strip_shell_comments` into `agents_extensions/shared/hooks/shell_shlex.py`. Deduplicate the lint/CI/canary pairs via shared base helpers.
- **Risk:** Low.
- **Size:** M.

---

## 4. Dead Code & Unreferenced Artifacts

Reproducible command:

```bash
.venv/bin/python docs/refactor-neon/scripts/audit_dead_code.py
```

Every candidate below was cross-checked with `git grep` across `lu_machinery/`, `agents_extensions/`, `.github/`, `packaging/`, `.githooks/`, `pyproject.toml`, `MANIFEST.in`, `docs/`, and `tests/`.

### Confirmed Dead / Retired Code (Safe Removal Candidates)

| ID | File (LOC / Size) | Evidence (`audit_dead_code.py` + `git grep`) | Proposed Change | Risk | Size |
| --- | --- | --- | --- | --- | --- |
| **DEAD-01** | `lu_machinery/fleet_comms/external_reviews.py` (152L) | Zero production, CLI, CI, systemd, or skill callers. Only imported by `tests/fleet_comms/test_external_reviews.py` (1.73 s in CI). | Delete module and its test-only unit test; update `tests/machinery_tests.txt` & `ruff_baseline.json`. | Low | XS |
| **DEAD-02** | `lu_machinery/agent_runtime/json_parse.py` (89L) | Zero production importers anywhere in `lu_machinery/`. Only imported by `tests/agent_runtime/test_agent_runtime_json_parse.py`. | Delete module and test (verify no doc reference still requires it). | Low | XS |
| **DEAD-03** | `lu_machinery/ai_llm/codex_call.py` (52L) & `lu_machinery/ai_llm/claude_call.py` (45L) | Zero production importers. Only imported by `tests/ai_llm/test_ai_llm_{codex,claude}_call.py` (superseded by `agent_runtime` adapters). | Delete both modules and their two test files. | Low | XS |
| **DEAD-04** | `lu_machinery/core_bare_watchdog.sh` (19L) & `lu_machinery/session_end.sh` (111L) | `core_bare_watchdog.sh`: **0 references** repo-wide (no code, systemd, test, or doc). `session_end.sh`: **0 production or test references**; only cited in `docs/research/2026-12-20-api-ui-inventory.md` as a legacy script calling deprecated `/api/state/summary` and `/api/batch/active`. | Delete both scripts (confirm no host cron/unit invokes `core_bare_watchdog.sh` outside repo before merge). | Low | XS |
| **DEAD-05** | `lu_machinery/agent_runtime/adapters/glm.py` (211L) + `registry.py:221` entry | GLM is retired (operator 2026-10-23, `core.md` P2: "no executable routes"). `build_invocation` calls `retired_model_refusal` which always refuses; zero production callers import `GlmAdapter` (only 5 unit test files). Also eliminates DUP-03 (`J=0.667` clone of `deepseek.py`). | Remove `glm.py`, its `registry.py` entry, and GLM adapter unit tests; retain retired-model refusal in `model_catalog.yaml` (tested by `test_model_catalog.py`). | Low | S |
| **DEAD-06** | `lu_machinery/config/agents.yaml` (519 B) + `_validate_agents_yaml` (`schemas.py:1095`), `lu_machinery/config/retention-plan.plist.example` (1,587 B) | `config_layer/loader.py:59` explicitly states: `"agents.yaml": "legacy watcher registry has no production reader"`. `retention-plan.plist.example`: 0 code/test refs (excluded in `loader.py:53`). | Delete `agents.yaml`, `_validate_agents_yaml`, its `NON_LIVE_CONFIGS` entry, and `retention-plan.plist.example`. | Low | XS |

### Explicitly Verified Non-Dead Candidates (Excluded From Deletion)

To avoid false-positive deletions, the audit verified that the following zero-internal-importer modules **are** external/manual entrypoints or dynamically invoked and must **not** be deleted blindly:

- `lu_machinery/ci/metadata_commit.py` (64L): invoked by product-repo CI workflows (`tests/fixtures/product_tree/.github/workflows/ci.yml:77`).
- `lu_machinery/pre_commit/regen_lexicon_fingerprint.py` (39L) & `regen_lesson_schema.py` (34L): packaged pre-commit entrypoints for product repo (`learn-ukrainian`) — verify in `learn-ukrainian/.pre-commit-config.yaml` before deprecating.
- `lu_machinery/agent_deploy/update_agent_deploy_status.py` (100L): invoked dynamically via `$PROJECT_PACKAGE.agent_deploy.update_agent_deploy_status` in `lu_machinery/lib/deploy_extensions.sh:95,117`.
- `lu_machinery/ops/clear_stale_git_lock.py` (142L): documented manual operator recovery CLI (`docs/runbooks/clear-stale-git-lock.md:8`).
- `lu_machinery/ci/subprocess_timeout_guard.py` (482L), `lu_machinery/hygiene/lint_control_plane_sqlite.py` (337L), `lu_machinery/fleet/agent_success.py` (86L): invoked via CI test backstops (`tests/machinery_tests.txt`); keep unless their guard tests are intentionally retired.
- `lu_machinery/orchestration/install_issue_quality_report_timer.py` (147L) & `install_mac_project_state_launchd.py` (138L): manual installer CLIs — fold into DUP-01's declarative installer rather than deleting their CLI capability.

---

## 5. Oversized Modules & High-Complexity Functions

Reproducible command:

```bash
.venv/bin/python docs/refactor-neon/scripts/audit_structure.py
```

Headline metrics: **795 modules** (723 `.py`, 72 `.sh`), **512,659 total lines**; **148 modules >= 1,000 LOC** (**301 >= 500 LOC**); **219 functions >= 150 LOC**; **684 functions with McCabe CC >= 30**.

### Top 15 Largest Modules

| Rank | Module | Total LOC | Code LOC | Functions | Max Func CC | Primary Decomposition Seam | Risk | Size |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |
| 1 | `lu_machinery/publish/github.py` | 8,463 | 7,726 | 175 | 267 | Split into `pr_ops.py`, `issue_ops.py`, `queue_ops.py`, `recovery.py`, `preflight.py` (shared transport with `github_client.py`) | High | L |
| 2 | `lu_machinery/review/record_cf_verdict.py` | 6,332 | 5,560 | 183 | 201 | Split into `verdict_budget.py`, `verdict_publish.py`, `finding_ledger.py`, `verdict_cli.py` | High | L |
| 3 | `lu_machinery/release_cut.py` | 5,910 | 5,339 | 175 | 112 | Split into `release/build.py`, `release/verify.py`, `release/install.py`, `release/canary.py` + externalize 74 hardcoded params | High | L |
| 4 | `lu_machinery/orchestration/dispatch_admission.py` | 5,731 | 5,117 | 176 | 71 | Split host/cgroup/PSI probes (`admission_probes.py`), class-peak math (`admission_peaks.py`), and decision gate | High | L |
| 5 | `lu_machinery/common/github_client.py` | 5,625 | 4,963 | 170 | 189 | Split REST/GraphQL transport, caching/ETag, and typed read subcommands (`_read_command` CC=189) | Medium | L |
| 6 | `lu_machinery/orchestration/thread_handoff.py` | 5,441 | 4,904 | 151 | 78 | Split state persistence, lease checks, and handoff rendering | Medium | L |
| 7 | `lu_machinery/dispatcher/worker.py` | 5,008 | 4,274 | 140 | 324 | Extract `_supervise` (829L, CC=324) into spawn, liveness/timeout watch, and settlement/closeout phases | High | L |
| 8 | `lu_machinery/api/state_router.py` | 4,675 | 4,130 | 97 | 222 | Extract `_compute_dispatch_routing_budget` (974L, CC=222) into a dedicated pure service module | Medium | M |
| 9 | `lu_machinery/orchestration/merge_queue_keeper.py` | 4,608 | 4,217 | 129 | 441 | Decompose `run()` (1,340L, CC=441, depth=13) into candidate discovery, gate verification, and enqueue/kick state machine | High | L |
| 10 | `lu_machinery/agent_runtime/runner.py` | 4,519 | 3,961 | 79 | 129 | Split invocation assembly, process supervision, and telemetry/evidence emission | High | L |
| 11 | `lu_machinery/agent_runtime/adapters/acpx.py` | 4,511 | 3,787 | 146 | 92 | Split per-provider ACPX specs (reading models from catalog) from generic JSON-RPC transport | Medium | L |
| 12 | `lu_machinery/review/isolation.py` | 4,277 | 3,816 | 77 | 98 | Split worktree/sandbox isolation from review schema & prompt assembly | High | L |
| 13 | `agents_extensions/shared/hooks/guard-primary-checkout-write.py` | 4,066 | 3,458 | 99 | 109 | Extract shell AST/redirect parser into shared hook lib (eliminating 58L `_strip_shell_comments` clone) | High | M |
| 14 | `lu_machinery/agent_runtime/adapters/agy.py` | 3,623 | 3,058 | 81 | 99 | Move 45 model slugs/aliases to `model_catalog.yaml`; split stream JSON parser from invocation builder | Medium | M |
| 15 | `lu_machinery/fleet_comms/authority.py` | 3,546 | 3,213 | 133 | 72 | Split recipient roster/admission, channel/delivery SQLite store, and lease/fence state transitions | Medium | L |

Also note two oversized shell monoliths: `lu_machinery/lib/launcher_core.sh` (**1,939 LOC**, 47 hardcoded params) and `agents_extensions/shared/hooks/session-setup.sh` (**~1,100+ LOC**, 14 hardcoded params).

### Top 10 Most Complex Functions (by McCabe Cyclomatic Complexity)

| Rank | Function | Location | LOC | CC | Max Depth | Why It Hurts |
| --- | --- | --- | ---: | ---: | ---: | --- |
| 1 | `_dispatch` | `lu_machinery/dispatcher/cli.py:826` | 1,148 | **498** | 7 | Single monolithic entrypoint mixing CLI validation, review typing, admission, placement, worktree prep, and launch; highest CC in the repo. |
| 2 | `run` | `lu_machinery/orchestration/merge_queue_keeper.py:3057` | 1,340 | **441** | 13 | Deeply nested (depth 13) state machine governing automatic landing; hardest function in the codebase to reason about safely. |
| 3 | `_supervise` | `lu_machinery/dispatcher/worker.py:3774` | 829 | **324** | 7 | Mixes subprocess I/O, silence/hard timeouts, cgroup/OOM classification, and settlement ledger writes in one loop. |
| 4 | `_build_coordinators` | `lu_machinery/api/session_streams_router.py:392` | 191 | **323** | 7 | Extreme branch density (~1.7 branches per line) in API coordinator aggregation. |
| 5 | `_Boundary.run` | `lu_machinery/dispatcher/write_boundary.py:2024` | 640 | **304** | 5 | Enforces owned-path boundaries; paired with the single slowest test file in CI (`test_write_boundary.py`, 324.2 s). |
| 6 | `publish` | `lu_machinery/publish/github.py:6471` | 768 | **267** | 22 | Nesting depth **22** in the single GitHub write gate. |
| 7 | `sync_repo` | `lu_machinery/credits/sync.py:1131` | 793 | **258** | 10 | Monolithic credits synchronization loop. |
| 8 | `_dismiss_preflight` / `_prepare_recovery` | `lu_machinery/publish/github.py:5025,907` | 474 / 454 | **231** | 6 / 5 | Two more CC=231 monsters inside `publish/github.py`. |
| 9 | `_compute_dispatch_routing_budget` | `lu_machinery/api/state_router.py:1372` | 974 | **222** | 6 | Nearly 1,000-line API handler computing live routing budgets directly inside the FastAPI router module. |
| 10 | `record` | `lu_machinery/review/record_cf_verdict.py:5369` | 472 | **201** | 5 | Monolithic verdict recording path; also note `reviewer_resolver.py:2210 resolve_reviewer` (588L, **CC=184**) and `fleet_comms/coordinator_watch.py:878 run_coordinator_watch_cycle` (705L, **CC=189**). |

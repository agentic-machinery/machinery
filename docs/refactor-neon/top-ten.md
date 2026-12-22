# Top Ten Machinery Refactors & Optimisations (Ranked by Value for Effort)

- **Source audit:** [`docs/refactor-neon/findings.md`](findings.md) (audited base commit `8fc970915`, 2026-12-22 UTC)
- **Ranking criteria:** Verified runtime/memory impact + configuration-layer alignment (`#3170`) + maintainability gain divided by engineering effort and blast-radius risk.
- **Execution design:** Each item is scoped as **one whole, shippable PR for one worker**, with disjoint owned paths wherever possible so the CTO can run items 1–8 in parallel waves.

## Summary Ranking

| Rank | Refactor | Finding Refs | Effort | Risk | Primary Win |
| --- | --- | --- | --- | --- | --- |
| **1** | Fast-path `dispatch list` & `dispatch worktrees` (eliminate 1.6 GiB RAM spike & 19.6 s scan) | PERF-01 | M | Medium | Cuts `dispatch list --status running` from **19.6 s / 1.61 GiB RSS** to **<0.3 s / <60 MiB**; stops CLI OOMs under worker memory caps |
| **2** | Switch `config_layer` to `StrictCSafeLoader`, cache catalog schema checks & wrap hot `yaml.safe_load` | PERF-04 | S | Low | **14.6x faster** `model_catalog.yaml` parsing (128 ms -> 8.8 ms); cuts `config_layer check` and every CLI/test startup |
| **3** | Lazy-import `github_pr_metrics` in `fleet_comms/cli.py` & lazy-load catalog in `reviewer_resolver.py` | PERF-03 | S | Low | Cuts every `fleet_comms` CLI call from **~1,000–1,260 ms** to **~150–200 ms** (~80% startup reduction across thousands of daily calls) |
| **4** | Bound / pre-filter the 7-day rotation ledger scan in `reviewer_resolver._published_review_rows` | PERF-02, PERF-05 | M | Medium | Cuts `resolve_reviewer()` from **2.84 s** (150,532 JSONL lines) to **<50 ms** (>50x speedup); slashes 385 s of `tests/review/` CI time |
| **5** | Externalize hardcoded model IDs, legacy aliases & token pricing into `config_layer` | HC-01, HC-02 | M | Medium | Removes ~110 hardcoded model/pricing entries from `agy.py`, `acpx.py`, `registry.py`, `prepaid_status.py`, `deploy_codex_home.py` |
| **6** | Externalize hardcoded Monitor URLs (`127.0.0.1:8765`), ops timers & recipients into `config_layer` | HC-03, HC-04, HC-05, HC-06 | M | Medium | Eliminates 48 hardcoded loopback URLs + `context_guard.py` / `account_watch.py` / `session-setup.sh` hardcoded timers & recipients |
| **7** | Delete verified dead modules, retired `GlmAdapter`, orphaned scripts & `config/agents.yaml` | DEAD-01..06, DUP-03 | S | Low | Removes **~679 LOC** dead prod code + ~500 LOC test-only baggage + retired GLM adapter (`J=0.667` clone of `deepseek.py`) |
| **8** | Collapse 9 systemd/launchd installers (2,180 LOC) + 4 shell runners into declarative config | DUP-01, DUP-02 | M | Low–Med | Deletes ~1,400 LOC of Jaccard 0.52–0.91 boilerplate and puts timer schedules in `config/scheduled_jobs.yaml` |
| **9** | Decompose `dispatcher/cli.py:_dispatch` (1,148 LOC, CC=498) into typed phase modules | §5 (#1 CC) | M | Medium | Breaks apart the highest-complexity function in the repo (CC=498) into isolated validation, admission, prep, and launch units |
| **10** | Unify shared git exec (`35x`), JSON depth profiles (`44x`) & hook shell-comment parser (`58L` clone) | DUP-04, HC-04 | M | Low | Single timeout-configured git wrapper, canonical JSON depth constants, and zero duplicated hook shell parsers |

---

## Detailed PR Briefs (One PR per Worker)

### 1. Fast-path `dispatch list` & `dispatch worktrees` (eliminate 1.6 GiB RAM spike and 19.6 s latency)

- **Outcome:** `dispatch list --status running` and `dispatch worktrees` return identical JSON results in sub-second time and <100 MiB RSS even when the hot tasks directory holds 25,000+ historical JSON files.
- **Owned paths:** `lu_machinery/dispatcher/cli.py`, `lu_machinery/dispatcher/store.py`, `tests/dispatcher/test_task_store_records.py`, `tests/dispatcher/test_worktree_links.py` (plus a new focused regression test file `tests/dispatcher/test_list_worktrees_perf.py`).
- **Scope:**
  1. In `dispatcher/cli.py:2474`, route `--status running` / `--status spawning` (without `--all`) through `store.list_tasks(active_only=True)` and eligible terminal status filters through `statuses=frozenset(...)` before `_observe_listed`.
  2. In `_observe_listed` (`cli.py:2535`), skip `copy.deepcopy` and `worker._observe` when `record["status"]` is already in `store.TERMINAL` (preserving `clear_non_finite_fields` and stderr diagnostics).
  3. Add a lightweight, streaming field-projected scan for `_worktrees()` (`cli.py:507`) that extracts only `task_id`, `worktree_path`, `status`, `worktree_disposition`, `worktree_disposition_reason`, `started_at`, `options.cwd` while retaining strict unreadable-record refusal, plus an optional `--no-size` flag to skip `du`.
- **Non-goals:** Changing task record schema, modifying hot-store archival retention policy, or altering `dispatch wait` semantics.
- **Acceptance criteria:**
  - AC-01: `dispatch list --status running` on a synthetic store of 2,000 terminal JSON files + 2 active records executes in <500 ms and does not call `worker._observe` on terminal records (verified by a unit test naming the defect class `terminal_record_full_deepcopy_on_active_list`).
  - AC-02: On the live read-only task store, `profile_hotpaths.py` measures `dispatch list --status running` <1,000 ms and RSS <150 MiB (down from 19,641 ms / 1,607 MiB).
  - AC-03: `dispatch worktrees` preserves strict refusal on unreadable/corrupt task records and drops peak RSS by >=50% on a multi-thousand-record store.
- **Verify commands:** Affected `tests/dispatcher/` suites + `docs/refactor-neon/scripts/profile_hotpaths.py` + Ruff + `mypy_ratchet.py`.
- **Risk / Size:** Medium / M.

---

### 2. Switch `config_layer` to `StrictCSafeLoader`, cache catalog schema checks & wrap hot `yaml.safe_load`

- **Outcome:** All `config_layer` YAML loads and hot `yaml.safe_load` consumers use libyaml's `CSafeLoader` (keeping strict duplicate-key and scalar rejection) and avoid redundant uncached re-reads of `model_catalog.yaml`.
- **Owned paths:** `lu_machinery/config_layer/loader.py`, `lu_machinery/config_layer/schemas.py`, `lu_machinery/common/yaml_fast.py` (new), `lu_machinery/review/model_catalog.py`, `tests/config_layer/`.
- **Scope:**
  1. In `config_layer/loader.py:130`, base `_StrictSafeLoader` on `getattr(yaml, "CSafeLoader", yaml.SafeLoader)` and verify duplicate mapping keys and malformed scalars still raise `ConfigOverrideError` with line numbers.
  2. In `config_layer/schemas.py:1641`, cache `_active_packaged_catalog_models()` keyed by `config_cache_key("model_catalog.yaml")` so validating `agent_defaults.yaml` does not re-parse 92 KB from disk with pure-Python YAML.
  3. Add `lu_machinery/common/yaml_fast.py` (`safe_load` using `CSafeLoader` fallback `SafeLoader`) and migrate `review/model_catalog.py` and `config_layer/loader.py:780`.
- **Non-goals:** Changing any config schema or relaxing duplicate-key/non-finite/depth checks.
- **Acceptance criteria:**
  - AC-01: Duplicate YAML keys, malformed tagged scalars, and nesting depth > `MAX_DEPTH` still fail with `ConfigOverrideError` (proven by existing + new regression test).
  - AC-02: `profile_hotpaths.py` shows `model_catalog.yaml` cold load drops from ~305 ms to <60 ms, `agent_defaults.yaml` drops from 2 `yaml.load` calls to 1, and `config_layer check` drops from 1,660 ms to <500 ms.
  - AC-03: All `tests/config_layer/` and `tests/review/test_model_catalog.py` pass cleanly.
- **Verify commands:** `tests/config_layer/`, `tests/review/test_model_catalog.py`, `profile_hotpaths.py`, Ruff, `mypy_ratchet.py`.
- **Risk / Size:** Low / S.

---

### 3. Lazy-import `github_pr_metrics` in `fleet_comms/cli.py` & lazy-load catalog in `reviewer_resolver.py`

- **Outcome:** `fleet_comms` CLI commands (`--help`, `plane-status`, `deliveries receive`, `channel publish`, `backlog`, `metrics`) no longer import `reviewer_resolver` or parse `model_catalog.yaml`, cutting startup latency by ~75–80%.
- **Owned paths:** `lu_machinery/fleet_comms/cli.py`, `lu_machinery/review/reviewer_resolver.py`, `tests/fleet_comms/test_fleet_comms_cli.py`, `tests/review/test_model_catalog.py`.
- **Scope:**
  1. Move `from lu_machinery.fleet_comms.github_pr_metrics import collect_github_pr_metrics` (`fleet_comms/cli.py:55`) inside the `github-metrics` subcommand handler; audit other single-subcommand imports at top of `fleet_comms/cli.py`.
  2. Convert eager module-level `REVIEW_CANDIDATES` / `REVIEW_LADDERS` initialization in `review/reviewer_resolver.py` to lazy `__getattr__` + cached loader (mirroring `lu_machinery/config.py:258-267`) so importing `record_cf_verdict` or `closeout_cli` stays fast until resolution runs.
- **Non-goals:** Changing `fleet_comms` CLI output formats or reviewer selection policy.
- **Acceptance criteria:**
  - AC-01: Clean-subprocess test asserts `"lu_machinery.review.reviewer_resolver" not in sys.modules` after `import lu_machinery.fleet_comms.cli`.
  - AC-02: `profile_hotpaths.py` measures `import lu_machinery.fleet_comms.cli` <250 ms (down from 929.9 ms) and `fleet_comms --help` <300 ms (down from 979.6 ms).
  - AC-03: `from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES, REVIEW_LADDERS` continues to return identical objects for all existing callers and tests.
- **Verify commands:** `tests/fleet_comms/test_fleet_comms_cli.py`, `tests/fleet_comms/test_delivery_cli.py`, `tests/review/test_model_catalog.py`, `profile_hotpaths.py`, Ruff, `mypy_ratchet.py`.
- **Risk / Size:** Low / S.

---

### 4. Bound & pre-filter the 7-day rotation ledger scan in `reviewer_resolver._published_review_rows`

- **Outcome:** `resolve_reviewer()` completes in <50 ms (down from 2,845 ms) even when `rows.jsonl` exceeds 140,000 lines / 110 MiB, while returning byte-for-byte identical rotation counts.
- **Owned paths:** `lu_machinery/review/reviewer_resolver.py`, `tests/review/test_review_cursor_grok_reviewer.py`, `tests/review/test_model_catalog_roles.py` (plus a new focused unit test for backward/prefiltered ledger equivalence).
- **Scope:**
  1. In `reviewer_resolver.py:214-295`, keep full strict `json_depth.loads()` on every candidate line, but before strict JSON decoding of `rows.jsonl` (140,208 lines), fast-skip lines that cannot contain any task ID present in `published` (UTF-8 byte substring check against the small in-window task-ID set, after bounding line length via `_bounded_ledger_lines`).
  2. Add an inode/mtime/size-keyed in-process cache for `_published_review_rows` keyed by `(dir_stat, pubs_stat, rows_stat, window_days, reference_now_bucket)` (bypassed when `now` varies or files change), plus backward-chunk reading for `publications.jsonl` when monotonic.
- **Non-goals:** Changing `publications.jsonl` or `rows.jsonl` schemas, loosening strict duplicate-member/depth validation on matched rows, or changing rotation math.
- **Acceptance criteria:**
  - AC-01: Equivalence test proves new `_published_review_rows()` produces identical counts to the baseline full-scan algorithm on fixtures with malformed JSON lines, duplicate keys, non-UTF-8 lines, >1 MiB lines, and out-of-order timestamps.
  - AC-02: `profile_hotpaths.py` measures `resolve_reviewer()` <100 ms wall-clock (down from 2,844.6 ms) on the live 150k-line ledger.
  - AC-03: `tests/review/test_review_cursor_grok_reviewer.py` runtime drops by >=50% (baseline 149.58 s in `pytest-file-durations.json`).
- **Verify commands:** `tests/review/test_review_cursor_grok_reviewer.py`, `tests/review/test_model_catalog_roles.py`, `profile_hotpaths.py`, Ruff, `mypy_ratchet.py`.
- **Risk / Size:** Medium / M.

---

### 5. Externalize hardcoded model IDs, legacy aliases & token pricing into `config_layer`

- **Outcome:** Adding, renaming, or repricing a model requires editing YAML under `lu_machinery/config/` only — never editing `agy.py`, `acpx.py`, `registry.py`, `prepaid_status.py`, or `deploy_codex_home.py`.
- **Owned paths:** `lu_machinery/config/model_catalog.yaml`, `lu_machinery/config/model_pricing.yaml` (new), `lu_machinery/config/codex_profiles.yaml` (new), `lu_machinery/config_layer/schemas.py`, `lu_machinery/agent_runtime/adapters/agy.py`, `lu_machinery/agent_runtime/adapters/acpx.py`, `lu_machinery/agent_runtime/registry.py`, `lu_machinery/fleet/prepaid_status.py`, `lu_machinery/deploy_codex_home.py`, plus corresponding tests.
- **Scope:**
  1. Move AGY model slug lists and legacy display-label normalization tables (`agy.py:768-850`) into `model_catalog.yaml` (provider metadata section) and load via `config_layer`.
  2. Derive `acpx.py:180-209` default seat models and CLI version floors (`CLAUDE_ACP_MIN_CLAUDE_CODE_VERSIONS`) and `agent_runtime/registry.py` default models from `model_catalog.yaml` / `agent_defaults.yaml`.
  3. Move USD token pricing tables and long-context thresholds from `fleet/prepaid_status.py:24-56,495-520` into `lu_machinery/config/model_pricing.yaml` (validated with `Decimal` bounds in `schemas.py`).
  4. Move `deploy_codex_home.py:28-47` `EXPECTED` / `PROFILE_ROLES` into `lu_machinery/config/codex_profiles.yaml` (replacing stale `gpt-6.1-terra` default).
- **Non-goals:** Changing routing policy, active/retired model eligibility, or shell launchers (handled in PR #6).
- **Acceptance criteria:**
  - AC-01: `audit_hardcoded.py` reports **0** hardcoded model IDs in `agy.py`, `acpx.py`, `registry.py`, `prepaid_status.py`, and `deploy_codex_home.py` (down from 109 combined).
  - AC-02: `lu_machinery.config_layer check` validates all new/updated config files and rejects malformed pricing/profile overrides with `ConfigOverrideError`.
  - AC-03: Existing adapter, prepaid-status, and `deploy_codex_home` unit tests pass with identical behavior on packaged defaults.
- **Verify commands:** `tests/config_layer/`, `tests/agent_runtime/`, `tests/fleet/`, `audit_hardcoded.py`, Ruff, `mypy_ratchet.py`.
- **Risk / Size:** Medium / M.

---

### 6. Externalize hardcoded Monitor URLs (`127.0.0.1:8765`), ops timers & recipients into `config_layer`

- **Outcome:** Monitor loopback URLs, operational guard intervals, and default coordinator/channel recipients live in `lu_machinery/config/` and take effect live via `config_layer` overrides without code releases.
- **Owned paths:** `lu_machinery/config/runtime_endpoints.yaml` (new), `lu_machinery/config/ops_intervals.yaml` (new), `lu_machinery/config_layer/schemas.py`, `lu_machinery/common/endpoints.py` (new), `lu_machinery/ops/context_guard.py`, `lu_machinery/fleet/account_watch.py`, `lu_machinery/fleet/usage.py`, `lu_machinery/fleet_comms/fleet_overview.py`, `agents_extensions/shared/hooks/session-setup.sh`, `lu_machinery/lib/launcher_core.sh`, plus affected tests.
- **Scope:**
  1. Add `runtime_endpoints.yaml` (default Monitor loopback base URL, auxiliary local ports, intake release feed URLs) and stdlib-only `lu_machinery/common/endpoints.py` (`monitor_base_url()` respecting `LU_MONITOR_LOOPBACK`).
  2. Add `ops_intervals.yaml` covering `context_guard.py:175-210` (10 timing/cooldown/sendback constants + `cto_inbox_recipient`) and `account_watch.py` timeouts/recipients; read live via `config_layer`.
  3. Replace hardcoded `http://localhost:8765` / `http://127.0.0.1:8765` in `session-setup.sh:725,727,911` and hardcoded model/recipient defaults in `launcher_core.sh` with a single config/env lookup helper.
- **Non-goals:** Changing systemd unit network bindings or `host_context` trust boundaries.
- **Acceptance criteria:**
  - AC-01: `audit_hardcoded.py` reports a >=60% drop in `hosts_urls` (`127.0.0.1:8765` / `localhost:8765`) across Python/hooks and **0** hardcoded interval/recipient constants in `ops/context_guard.py` and `fleet/account_watch.py`.
  - AC-02: Overriding `ops_intervals.yaml` in a temp `LU_CONFIG_DIR` changes `context_guard` thresholds on the next tick without restart (proven by unit test).
  - AC-03: `lu_machinery/common/endpoints.py` satisfies the stdlib-only import-time contract for hooks.
- **Verify commands:** `tests/config_layer/`, `tests/ops/`, `tests/fleet/`, `audit_hardcoded.py`, Ruff, `mypy_ratchet.py`.
- **Risk / Size:** Medium / M.

---

### 7. Delete verified dead modules, retired `GlmAdapter`, orphaned scripts & `config/agents.yaml`

- **Outcome:** Removes 679 LOC of verified dead/retired production code, 2 unreferenced packaged configs, and their test-only unit tests without breaking any live workflow or contract.
- **Owned paths:** `lu_machinery/fleet_comms/external_reviews.py`, `lu_machinery/agent_runtime/json_parse.py`, `lu_machinery/ai_llm/codex_call.py`, `lu_machinery/ai_llm/claude_call.py`, `lu_machinery/agent_runtime/adapters/glm.py`, `lu_machinery/agent_runtime/registry.py`, `lu_machinery/core_bare_watchdog.sh`, `lu_machinery/session_end.sh`, `lu_machinery/config/agents.yaml`, `lu_machinery/config/retention-plan.plist.example`, `lu_machinery/config_layer/loader.py`, `lu_machinery/config_layer/schemas.py`, `tests/machinery_tests.txt`, `lu_machinery/lint/ruff_baseline.json`, and the corresponding dead unit test files.
- **Scope:** Delete DEAD-01 through DEAD-06 (see [`findings.md` §4](findings.md#4-dead-code--unreferenced-artifacts)), remove the `glm` entry in `registry.py:221` and `_validate_agents_yaml` in `schemas.py:1095`, and remove the dead test entries from `tests/machinery_tests.txt` and `ruff_baseline.json`. Keep retired-model refusal for `glm-*` in `model_catalog.yaml`.
- **Non-goals:** Touching external product-repo entrypoints (`ci/metadata_commit.py`, `pre_commit/regen_*.py`, `ops/clear_stale_git_lock.py`, `agent_deploy/update_agent_deploy_status.py`).
- **Acceptance criteria:**
  - AC-01: `git grep` confirms zero dangling imports or broken references across the entire repo (`lu_machinery/`, `tests/`, `agents_extensions/`, `packaging/`, `.github/`).
  - AC-02: `audit_dead_code.py` reports 0 confirmed dead test-only modules in the deleted set, and `config_layer check` passes with `agents.yaml` removed.
  - AC-03: `test_model_catalog.py` still passes retired-model refusal checks for `glm-5.3` / `glm-5.3-flash`.
- **Verify commands:** `tests/config_layer/`, `tests/agent_runtime/`, `tests/review/test_model_catalog.py`, `audit_dead_code.py`, Ruff.
- **Risk / Size:** Low / S.

---

### 8. Collapse 9 systemd/launchd installers (2,180 LOC) + 4 shell runners into declarative config

- **Outcome:** One shared installer engine + `lu_machinery/config/scheduled_jobs.yaml` replaces ~1,400 LOC of copy-pasted systemd/launchd boilerplate (Jaccard 0.52–0.91) and consolidates the 4 duplicated `run_*.sh` wrappers plus `check_rules_deployment.sh` / `deploy_prompts.sh`.
- **Owned paths:** `lu_machinery/config/scheduled_jobs.yaml` (new), `lu_machinery/config_layer/schemas.py`, `lu_machinery/orchestration/_timer_installer.py` (new), `lu_machinery/orchestration/install_*_{timer,launchd}.py`, `lu_machinery/lib/run_scheduled_job.sh` (new), `lu_machinery/orchestration/run_*.sh`, `lu_machinery/api/run_monitor_api_supervisor.sh`, `lu_machinery/check_rules_deployment.sh`, `tests/orchestration/`.
- **Scope:**
  1. Extract shared `check()` / `apply()` / `build_parser()` / `_launchctl()` logic into `lu_machinery/orchestration/_timer_installer.py` driven by `lu_machinery/config/scheduled_jobs.yaml`.
  2. Reduce the 5 systemd timer installers (811L) and 4 launchd installers (1,369L) to thin CLI shims preserving every existing flag and exit code.
  3. Extract shared interpreter/env/exec boilerplate from the 4 `run_*.sh` scripts into `lu_machinery/lib/run_scheduled_job.sh`, and have `check_rules_deployment.sh` delegate directly to `deploy_prompts.sh --check "$@"`.
- **Non-goals:** Changing live host systemd/launchd installations (unit tests use isolated temp directories only).
- **Acceptance criteria:**
  - AC-01: Net deletion of >=1,000 LOC across `lu_machinery/orchestration/install_*.py` and `run_*.sh`.
  - AC-02: `audit_structure.py` reports 0 near-duplicate module pairs with Jaccard >=0.50 among `install_*_{timer,launchd}.py`, `run_*.sh`, and `check_rules_deployment.sh` / `deploy_prompts.sh`.
  - AC-03: All existing installer unit tests pass unchanged against the thin shims, producing byte-identical rendered unit/plist files.
- **Verify commands:** `tests/orchestration/`, `audit_structure.py`, Ruff, `shellcheck` (if installed).
- **Risk / Size:** Low–Medium / M.

---

### 9. Decompose `dispatcher/cli.py:_dispatch` (1,148 LOC, CC=498) into typed phase modules

- **Outcome:** Breaks apart the single most complex function in the repository (`lu_machinery/dispatcher/cli.py:826`, 1,148 LOC, McCabe CC=498) into testable, single-responsibility phase functions without changing any CLI flag, exit code, or refusal contract.
- **Owned paths:** `lu_machinery/dispatcher/cli.py`, `lu_machinery/dispatcher/_dispatch_validate.py` (new), `lu_machinery/dispatcher/_dispatch_prepare.py` (new), `lu_machinery/dispatcher/_dispatch_launch.py` (new), `tests/dispatcher/`.
- **Scope:** Extract `_dispatch` into four explicit, typed stages: (1) CLI/mode/orchestrator/review-flag validation (`_dispatch_validate.py`), (2) review-budget & placement/admission checks, (3) worktree/prompt/input staging (`_dispatch_prepare.py`), and (4) provider launch + record creation (`_dispatch_launch.py`). Keep `_dispatch()` in `cli.py` as a <=100-line coordinator calling those stages.
- **Non-goals:** Changing dispatch semantics, exit codes (0/1/2/3/4/124), admission policy, or `dispatcher/worker.py`.
- **Acceptance criteria:**
  - AC-01: `audit_structure.py` reports `_dispatch` <=120 LOC and CC <=25, and no extracted helper exceeds 150 LOC or CC 40.
  - AC-02: All `tests/dispatcher/test_core*.py`, `test_orchestrator_mode.py`, and `test_placement_dispatch.py` pass unchanged.
  - AC-03: `lu_machinery.dispatcher.cli` clean import latency stays <=30 ms (`profile_hotpaths.py`).
- **Verify commands:** Affected `tests/dispatcher/` suites, `audit_structure.py`, `profile_hotpaths.py`, Ruff, `mypy_ratchet.py`.
- **Risk / Size:** Medium / M.

---

### 10. Unify shared git exec (`35x`), JSON depth profiles (`44x`) & hook shell-comment parser (`58L` clone)

- **Outcome:** Eliminates the most widespread cross-module helper duplication in the codebase — 35 bespoke `_git`/`_run_git` subprocess wrappers, 44 scattered `_JSON_MAX_DEPTH` literals, and exact AST clones across hooks and linters — while moving git/subprocess timeouts into `config_layer`.
- **Owned paths:** `lu_machinery/config/timeouts.yaml` (new), `lu_machinery/config_layer/schemas.py`, `lu_machinery/common/git_exec.py` (new), `lu_machinery/common/json_depth.py`, `agents_extensions/shared/hooks/shell_shlex.py`, `agents_extensions/shared/hooks/guard-primary-checkout-write.py`, `agents_extensions/shared/hooks/guard-secret-print.py`, plus migrated callers in `lu_machinery/{api,ci,hygiene,intake,orchestration}/`.
- **Scope:**
  1. Add `lu_machinery/common/git_exec.py` with a single `run_git()` helper reading default timeouts from `lu_machinery/config/timeouts.yaml` (stdlib-only fallback for hook/bootstrap callers) and migrate the 35 duplicated `_git`/`_run_git` wrappers (starting with `ci/`, `hygiene/`, `api/`, `intake/`).
  2. Define canonical named depth constants (`DEPTH_STATE_RECORD = 128`, `DEPTH_PROVIDER_OUTPUT = 512`, `DEPTH_LEDGER_LINE = 16`) in `lu_machinery/common/json_depth.py` and replace the 44 duplicate `_JSON_MAX_DEPTH` literals.
  3. Move the exact 58-line `_strip_shell_comments` clone (`guard-primary-checkout-write.py:586` & `guard-secret-print.py:286`) into `agents_extensions/shared/hooks/shell_shlex.py` and move the 3x `_parse_iso_dt` clone in `lu_machinery/intake/` into `intake/_time.py`.
- **Non-goals:** Changing git safety checks in `dispatcher/git.py` or `publish/github.py` (only unify generic read/exec helpers).
- **Acceptance criteria:**
  - AC-01: `git grep -c "def _git(\|def _run_git(" lu_machinery/ | wc -l` drops from 35 to <=5 (documented exceptions only), and duplicate `_JSON_MAX_DEPTH =` declarations drop from 44 to <=5.
  - AC-02: `audit_structure.py` reports 0 copies of `_strip_shell_comments` and `_parse_iso_dt` in exact AST clones.
  - AC-03: Affected hook, hygiene, intake, and common unit tests pass cleanly, and `guard-*.py` still honors the stdlib-only import contract.
- **Verify commands:** `tests/common/`, `tests/hygiene/`, `tests/intake/`, `tests/test_guard_primary_checkout_write.py`, `tests/test_secret_print_hook.py`, `audit_structure.py`, Ruff.
- **Risk / Size:** Low / M.

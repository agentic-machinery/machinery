# Runtime Config Override Layer

Card: `agentic-machinery/machinery#2358`.

Operational configuration shipped in `lu_machinery/config/` can be adjusted at runtime through an operator-owned override directory outside the installed package, without a rebuild, release, or restart. When no override directory or override file exists, packaged defaults apply unchanged.

## Directory Resolution

`lu_machinery.config_layer.resolve_override_dir()` checks, in order:

1. `LU_CONFIG_DIR` environment variable (must be an absolute normalized path to an existing, trusted directory outside every Git work tree; fails closed if invalid or missing).
2. Optional `config_dir` field in `machinery.host.v1` (`lu_machinery/host_context.py`).
3. `<host-binding-dir>/config` beside the default host binding, when present. If absent, packaged defaults apply with no overrides.

## Trust and Worker Write-Boundary Rules

- Default override directories and files must be owned by `root`, not group- or world-writable (`mode & 0o022 == 0`), regular files (no symlinks; opened with `O_NOFOLLOW`), outside every Git checkout, and at most 256 KiB.
- Explicit `LU_CONFIG_DIR` overrides accept `{root, current euid}` ownership with the same non-group/world-writable, no-symlink, non-Git checks (used by tests and operator staging).
- `lu_machinery/dispatcher/write_boundary.py` refuses any declared writable output that overlaps the override directory, restores masked override directories read-only (`--ro-bind`), and adds a canary `EROFS` write probe.
- `lu_machinery/dispatcher/agy_sandbox.py` projects root-owned override files read-only inside the user namespace.
- No worker CLI mutates the override directory.

## Merge and Replace Semantics

- **YAML and JSON mappings (default `merge_mode: merge`):** nested mappings deep-merge over the packaged file in `lu_machinery/config/`; scalars and lists replace; explicit `null` clears optional keys.
- **Full-file replacement:** include top-level `merge_mode: replace` in a YAML/JSON override (stripped before schema validation), or place a TSV/text override file (e.g. `launcher_stream_aliases.tsv`).
- **Loud validation:** every merged document is validated against its schema before use. Malformed syntax, duplicate keys, non-finite numbers, wrong types, out-of-range values, or unknown keys raise `ConfigOverrideError` naming the exact file and dotted key path. Malformed overrides never silently fall back to defaults.
- **Roles that lag a seat move:** a `roles` list in a `model_catalog.yaml` override replaces the packaged list. If it lacks `ukrainian_review` for the model that holds a Ukrainian review seat, the catalog still loads. That seat then takes no Ukrainian review, and each load and `check` logs a warning that names the block to remove. Only the missing role is excused: any other fault in the override gets the same refusal as with complete roles, and the same gap in the packaged catalog is refused.
- **Live reads:** files are read fresh from disk on each call so edits take effect immediately.

## What changes on the next decision

The operating reader checks trust again on every load. It keeps the last validated document in memory for the same package and override directory. A malformed edit logs the file and field and leaves that document in use. Removing the override restores the package. A cold reader with no valid snapshot reports the error. `admission_limits.json` also keeps its last good limits in batch state, because a dispatcher lives for one decision: a malformed edit leaves them in force for every start and sends one Fleet Comms alert per rejected version. A trust failure always blocks reuse. Review tiers, review budgets and review parameters retain their stricter refusal rules below.

The launcher alias table replaces the whole TSV. Supply three tab-separated values per row (selector, stream key and lane). Selectors must be unique. External registries supplied explicitly keep their own validation and do not inherit package overrides.

The repository registry exposes Monitor presentation settings. Repository identity, credentials and transport stay pinned. Driver thresholds, credit timing and endpoint limits are live. A settings file cannot change launcher commands, endpoint eligibility or CLI probe commands.

A lane's `model`, `effort` and `account` in `driver_lanes.json` are settings. The model must be active, have the `orchestration` role and belong to the provider's family in `model_catalog.yaml`. The effort must be one the model offers. The account must be listed in `agent_defaults.yaml`. Launchers and the compaction check use the same rule. Every other lane field stays pinned. Lists replace whole, so an override of `lanes` repeats every lane in the packaged order. The next launch of the lane uses the change. A running session keeps its model. No launcher reads `account` yet.

Monitor reads `agent_budgets.yaml` and `pool_pace.yaml` on each budget or pace computation. The existing HTTP snapshot refresh interval still applies. An explicit external YAML file keeps its own values.

Monitor reloads project names and visibility on each read while keeping the selected repositories pinned. Model Stats reports the current catalog as unavailable when a catalog edit fails validation. Operating decisions continue using the last validated catalog.

In `driver_lanes.json`, `cto_note_max_chars` sets the CTO handoff note limit in Unicode characters. The packaged default is 4,000. Use a positive integer. The tracker checks this setting on `lu-driver-state add --lane cto --kind handoff_note` before replacing a note. Refusing a note never prevents a service restart. Move background and parked work to an issue.

`list` distinguishes packaged values, effective overrides, settings with no live reader and refused files. Inspect a refusal with `check` or `show`. These commands always diagnose the current file on disk. They never report an invalid edit as active.

- `code_owners.yaml` and `reliability_checklist.yaml` are review inputs from the merge base or trusted package.
- `backup-allowlist.json`, `npm-audit-ignore.yaml`, `pip-audit-ignore.yaml` and `red-ci-known-failures.yaml` have no default packaged runtime reader. Their repository, index or explicit-file consumers retain their own inputs.

## Inspection CLI

```bash
.venv/bin/python -m lu_machinery.config_layer list
.venv/bin/python -m lu_machinery.config_layer show credit_lanes.yaml
.venv/bin/python -m lu_machinery.config_layer show --overrides-only --json
.venv/bin/python -m lu_machinery.config_layer get driver_lanes.json lanes.cto.model lanes.cto.effort
.venv/bin/python -m lu_machinery.config_layer check
```

`get` prints one bare value per line for scripts. A step into a list is the item's `name`. A key without a single value prints nothing and exits `1`.

Exit codes: `0` valid, `1` invalid override, trust error or unknown key, `2` CLI syntax error.

## Live Model, Route, and Account Defaults

The fleet model, routing, and default-account configs are read live through `config_layer` (with content and file identity checks where needed so edits and deletions take effect immediately with no rebuild, release, or restart):

- `model_catalog.yaml`: model metadata, `routing_wire_ids`, `seats`, `roles`, `review_candidates`, `review_ladders`, `review_scheduler.endpoints`, and `orchestrator_seats` (`lu_machinery/review/model_catalog.py`, `lu_machinery/review/reviewer_resolver.py`, `lu_machinery/dispatcher/checks.py`, `lu_machinery/dispatcher/providers/agy.py`).
- `agent_defaults.yaml`: default subscription accounts (`accounts.{claude,codex,agy}.default` — API-key accounts are never permitted as fleet defaults), per-agent `default_model` / `default_effort` / `allowed_models` / `wire_models`, `opencode`, `ukrainian_seats.anthropic_model`, `ai_llm`, `bridge` (effort defaults of bridge commands), `codex_home` (the settings and profile roles that `deploy_codex_home.py` accepts; the product's `agents_extensions/codex-home` must match them), and `agent_aliases`.
- `routing_defaults.yaml`, `agent_fallback_substitutions.yaml`, and `agent_runtime_failover.yaml`: role/pair/handoff defaults, dispatch fallback map, and runner failover chains.

## Live Review Tiers, Budgets, and Parameters

The review classification, round-budget, and review-loop parameter configs are read live through `config_layer` with stat-validated caching:

- `review_tiers.yaml`: path-to-tier lists (`high`, `ukrainian-content`, `trivial`, `low`), unmatched `default` tier (`medium` or `high`; never `low` or `trivial`), and `release_version_files` (`lu_machinery/review/tiers.py`, consumed by `merge_queue_keeper.py`, `integration_sweep.py`, `record_cf_verdict.py`, and `publish/github.py`). Overrides are strictly narrow-only: `high` and `ukrainian-content` must be supersets of the packaged lists, `trivial` and `low` must be subsets of the packaged lists, and `release_version_files` must match the packaged map. Widening or malformed overrides fail loudly in `config_layer check` and fail closed to `high` in the classifier.
- `review_budget_policy.yaml`: `default_review_rounds` (bounded `1..5`), per-repository `repositories.<slug>.review_rounds` overrides (`1..5`), and `recent_review_window_days` (`1..90`) for reviewer rotation (`lu_machinery/review/record_cf_verdict.py`, `lu_machinery/review/reviewer_resolver.py`).
- `review_parameters.yaml`: second-seat sampling divisor, revise/regeneration/failure limits, settle call budget, seeded-defect measurement parameters, and nullable `admission_threshold` (`lu_machinery/review/findings_db.py`, `lu_machinery/review/second_seat.py`, `lu_machinery/review/seeds/score.py`).

## No-Restart Reload in Long-Running Processes

Derived caches that depend on file identity use `config_layer.config_cache_key()` (device, inode, mode, uid, size, `mtime_ns`, and `ctime_ns` for the packaged file, resolved override directory, and override file):

- **Monitor API service:** `panel_values._catalog`, `runtime_router` (`list_runtime_agents` / `_ADAPTER_ROSTER_CACHE`), `model_stats_rows` (`model_catalog_reading`, `retired_subscription_model`, `_public_data_classes`), and `model_stats_router` (`_catalog_models`, `_known_models`, `_model_runtime_levels`) automatically reload on override edits and removals without restarting the API process.
- **Merge-queue keeper & dispatch admission:** `merge_queue_keeper.classify_pr_files` reads `review_tiers.yaml` via its stat-validated cache, and `dispatch_admission.load_thresholds` reads `admission_limits.json` live per decision.
- **Reviewer resolver:** `_current_derived_views` validates against both `model_catalog.yaml` and `agent_defaults.yaml` so default Codex account changes refresh candidate buckets immediately.

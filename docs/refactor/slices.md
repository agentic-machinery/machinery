# Refactor slices

Card: agentic-machinery/machinery#3170. Evidence: [hardcoded-parameters.md](hardcoded-parameters.md). Design: [config-design.md](config-design.md).

**22 slices, each one PR for one worker. Start with S01.** Every literal in the inventory belongs to
exactly one slice. [slices.tsv](slices.tsv) holds the assignment as rules, so the counts below come from
a command:

```bash
.venv/bin/python docs/refactor/hardcoded_parameters.py slices            # this table, for today's tree
.venv/bin/python docs/refactor/hardcoded_parameters.py tsv --slice S01   # one slice's rows
.venv/bin/python docs/refactor/hardcoded_parameters.py done --slice S01  # exit 0 when none is left
```

## Rules for every slice

**Owned paths:** the files that `tsv --slice Sxx` lists, the configuration files named in the slice,
their part of `lu_machinery/config_layer/schemas.py`, the tests of those files, and
`docs/refactor/hardcoded_parameters_baseline.json`.

**Acceptance criteria**, besides the slice's own:

1. `done --slice Sxx` exits 0. Each row has moved to configuration, been deleted, or been marked
   `# not-a-parameter: <reason>`. The PR states the three counts, and the reviewer reads every mark.
2. Changing the value in an override directory changes what the code does, shown by a test that uses
   invented values.
3. A missing key is an error. No literal fallback remains.
4. Effective values are unchanged. The PR lists any exception with its old and new value.
5. The baseline is regenerated with `baseline` and shrinks.

**Verify command:** `done --slice Sxx`, then the listed tests, then
`pytest tests/guards/test_no_hardcoded_parameters.py tests/config_layer`.

**Conflicts:** two slices may run together when their files do not overlap. If the baseline
conflicts, merge `main` and run `baseline` again. Never edit it by hand.

## Order

| Slice | Outcome | Literals | Files | High risk | After | Decision |
| --- | --- | --: | --: | --: | --- | --- |
| **S01** | Seat models and efforts come from `driver_lanes.json` | 60 | 13 | 60 | | D1 |
| **S02** | Adapters and the agent registry have no model of their own | 148 | 14 | 137 | S01 | |
| **S03** | Dispatcher and bridge take models from the catalog | 94 | 21 | 69 | S01 | |
| **S04** | Review, orchestration and reports take models from the catalog | 83 | 25 | 60 | S01 | |
| **S05** | Tests stop naming live models | 0 | 137 | | S02, S03, S04 | |
| S06 | One price file | 48 | 3 | 32 | S02 | |
| S07 | Account labels come from `agent_defaults.yaml` | 263 | 57 | 252 | S02, S03 | D4 |
| S08 | Pool ids come from `pool_pace.yaml` | 342 | 31 | 328 | S07 | |
| S09 | Code names a role, configuration names the recipient | 178 | 60 | 124 | S01 | |
| S10 | Repositories and tracker issues come from `fleet_repos.yaml` | 51 | 25 | 20 | | |
| S11 | Hosts and ports come from the host file | 189 | 77 | 36 | S01 | |
| S12 | Paths come from the host file | 184 | 59 | 0 | S11 | |
| S13 | One admission policy file (#2798) | 68 | 8 | 0 | | D2, D3 |
| S14 | One Monitor refresh schedule | 213 | 3 | 0 | | |
| S15 | Limits in the rest of the Monitor API | 513 | 67 | 0 | S14, S16 | |
| S16 | `process_limits.yaml`, first used by dispatcher and runtime | 640 | 138 | 0 | S13 | |
| S17 | Limits in orchestration, hygiene, operations and storage | 598 | 119 | 0 | S16 | |
| S18 | Limits in communications, fleet, research, review and telemetry | 558 | 90 | 0 | S16 | |
| S19 | Limits in CI, publishing, release, security and shared code | 528 | 85 | 0 | S16 | |
| S20 | JSON depth has one default | 862 | 349 | 0 | S15 to S19 | |
| S21 | Systemd units are a configuration home | 52 | 26 | 0 | | D5 |
| S22 | The guard becomes absolute | 0 | 2 | | all | D5 |
| **Total** | | **5,672** | **616** | **1,118** | | |

Files overlap between slices, so the file column does not add up to the total. S05 rows are counted in
tests, which the inventory does not scan.

#2799 covers models, accounts, pools and prices, which are S02 to S04 and S06 to S08 here. #2798 covers S13.
The coordinator should fold the new work into those issues. #3182 changes models in files of S02 to S04
and is open; those slices should start after it lands.

## Seats and models first

### S01: seats

- **Build:** the `config_layer get` command, the certified-model check in the catalog, and the narrower
  pin on `lanes`. This slice comes first because later shell work uses the command.
- **Owned paths:** also `lu_machinery/config_layer/cli.py`, `config/driver_lanes.json`,
  `config/model_catalog.yaml`.
- **Accept:** with an override that gives the `cto` lane another certified model, the launcher starts that
  model and the lane check accepts it. An uncertified model is refused by both, with the same message.
  `get` with an unknown key exits non-zero and prints nothing to standard output. A launcher starts no
  more interpreters than today, plus one.
- **Without D1:** everything except the live override can land.
- **Tests:** `tests/lib/test_launcher_contract.py tests/lib/test_start_cto_wrappers.py tests/session_canary tests/ops/test_context_guard.py`

### S02: adapters and registry

- **Owned paths:** also `config/agent_defaults.yaml`, `config/model_catalog.yaml`.
- **Accept:** `registry.py` has no default model or effort; `fallback=` arguments are gone; an agent
  missing from `agent_defaults.yaml` fails with the key's name. Aliases such as the AGY display names come
  from the catalog. The unused `config/agents.yaml` is deleted.
- **Tests:** `tests/config_layer/test_model_and_account_overrides.py tests/test_agent_runtime.py tests/agent_runtime/adapters`

### S03: dispatcher and bridge

- **Owned paths:** also `config/model_catalog.yaml`, `config/job_routing.yaml`.
- **Accept:** the comparisons in `dispatcher/admission.py`, `cli.py` and `placement.py` ask the catalog
  for a role or property instead of an id. Help text prints the configured default.
- **Tests:** `tests/ai_agent_bridge tests/repo_contracts/test_deploy_codex_home.py tests/dispatcher/test_core_admission.py`

### S04: review, orchestration and reports

- **Owned paths:** as S03, also `config/tool_readiness.yaml` and `config/code_owners.yaml`. Do not run it together with S03.
- **Accept:** reviewer selection for every profile and risk is the same before and after, shown by the
  resolver's golden test. Model lists repeated between configuration files become references where
  their meaning is the same.
- **Tests:** `tests/review tests/agent_runtime/test_root_model_catalog.py tests/api/test_model_stats.py`

### S05: tests

- **Owned paths:** `tests/` and the new `config_override` fixture.
- **Accept:** `git grep -l claude-opus-5-5 -- tests` lists only provider id parser tests, against 137 files at the
  scanned commit; the same holds for every other live id. In a trial, replacing one model in the catalog and lanes needs no test edit.
  No test is deleted or weakened.
- **Verify:** the grep, then the full suite in CI. `done --slice S05` has nothing to count.

## Names: prices, accounts, pools, recipients, repositories

| Slice | Also owns | Accept | Tests |
| --- | --- | --- | --- |
| S06 | `config/model_prices.yaml` (new) | Every active priced model has a price with a date and source; an unknown model gives "unknown", never zero; both old tables are gone | `tests/dispatcher/test_opencode_provider.py tests/api/test_routing_budget_endpoint.py tests/api/test_ai_accounts.py` |
| S07 | `config/agent_defaults.yaml` | An override that adds an account makes it selectable with no code change; the schema lists no members; no credential enters a configuration file | `tests/dispatcher/test_agy_accounts.py tests/config_layer tests/common/test_user_config.py` |
| S08 | `config/pool_pace.yaml` | An override that adds a pool shows it in the API and dashboards; pages take pool names from the API | `tests/fleet/test_account_watch.py tests/api/test_pace_endpoint.py tests/api/test_ai_accounts.py` |
| S09 | `config/fleet_communications.yaml` | Renaming a lane in an override moves its messages; a role with no lane is an error | `tests/fleet_comms/test_seat_wait.py tests/fleet_comms/test_notify.py tests/lint/test_lint_fleet_roster.py` |
| S10 | `config/fleet_repos.yaml` | Tracker issue numbers and slugs come from the registry | `tests/test_fleet_repos.py tests/intake` |

## Places: hosts and paths

| Slice | Also owns | Accept | Tests |
| --- | --- | --- | --- |
| S11 | the host file schema in `host_context.py` | One name for the Monitor address; a different port in the host file reaches launchers, hooks and clients | `tests/host_context tests/api/test_monitor_client_failover.py tests/hooks` |
| S12 | the host file schema in `host_context.py` | A host with another state root works with no environment variables; sandbox paths fixed by the kernel are marked | `tests/host_context tests/test_repo_root.py tests/dispatcher/test_agy_sandbox_host_binding.py` |

## Numbers: limits, intervals, thresholds

| Slice | Also owns | Accept | Tests |
| --- | --- | --- | --- |
| S13 | `config/admission_limits.json`, `lu_machinery/config.py` | One file states admission limits and pauses; the environment can only lower a limit; the `DISPATCH_*` copies are gone; a change applies to the next decision without a restart | `tests/dispatcher/test_core_admission.py tests/orchestration/test_dispatch_admission.py tests/common/test_test_slots.py` |
| S14 | `config/monitor_schedule.yaml` (new) | Each snapshot has one row; the schema requires stale-after to be greater than the interval | `tests/api/test_snapshot_store.py tests/api/test_snapshot_collector.py` |
| S15 | `config/process_limits.yaml` | Page size and stale-after shown in a page come from its API response | `tests/api` |
| S16 | `config/process_limits.yaml` (new) | Fewer than 40 keys; each class says in one line when to use it | `tests/dispatcher tests/agent_runtime` |
| S17 | `config/process_limits.yaml` | Retention periods have their own keys, because operators change them | `tests/orchestration tests/hygiene tests/storage` |
| S18 | `config/process_limits.yaml` | Message retry and wait limits have their own keys | `tests/fleet_comms tests/fleet tests/research tests/telemetry` |
| S19 | `config/process_limits.yaml` | Release and CI scripts that run before installation read the packaged file | `tests/ci tests/publish tests/test_release_cut.py` |
| S20 | `common/json_depth.py`, `lint/json_readers.py` | `max_depth` is optional and defaults to the ceiling; the lint rule accepts its absence; smaller limits on untrusted input keep an explicit, named value | `tests/common/test_json_depth.py tests/lint/test_json_readers.py` |

S20 is large in files but mechanical: 628 of its call sites pass the value that becomes the default, so a
codemod deletes the argument. It runs after the other number slices to avoid conflicts.

## Closing

- **S21, systemd units.** Mark `packaging/systemd/` as a configuration home in the script. **Accept:** no
  unit repeats a value that a configuration file also holds. **Tests:** `tests/packaging`.
- **S22, close.** Delete the baseline, the ratchet test and the expected-failure mark, so that any new
  literal fails. **Accept:** the end-state test passes unmarked, and a planted literal of each kind fails it. **Owned
  paths:** `docs/refactor`, `tests/guards/test_no_hardcoded_parameters.py`.

The private infrastructure repository has eight slices of its own (2,297 literals), held by the
coordinator. Its seat and model slice depends on S01, and the rest depend on the home that this repository
defines first.

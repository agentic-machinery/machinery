# Hardcoded parameters: the inventory

Card: agentic-machinery/machinery#3170. Scanned commit: `8fc970915`. Design: [config-design.md](config-design.md). Work: [slices.md](slices.md).

**5,672 parameter literals sit in 616 files outside configuration. A configuration file already holds
the value of 1,194 of them.** Those copies are the urgent part: editing the configuration does not
change what the code does.

Every row is in [hardcoded-parameters.tsv](hardcoded-parameters.tsv): file, line, kind, name, value,
use, the configuration keys that already hold the value, and risk. The table is a snapshot of the scanned commit.
For today's tree, run the script:

```bash
.venv/bin/python docs/refactor/hardcoded_parameters.py summary             # counts by kind
.venv/bin/python docs/refactor/hardcoded_parameters.py tsv --kind model_id # rows
.venv/bin/python docs/refactor/hardcoded_parameters.py check               # growth against the baseline
```

## Counts

| Kind | Literals | Files | Value also in config | High risk | Medium | Low |
| --- | --: | --: | --: | --: | --: | --: |
| Model id (`model_id`) | 288 | 67 | 259 | 226 | 5 | 57 |
| Reasoning effort (`effort`) | 119 | 31 | 116 | 116 | 3 | 0 |
| Provider, account or pool (`provider_account`) | 621 | 89 | 587 | 596 | 21 | 4 |
| Recipient or channel (`recipient_channel`) | 178 | 60 | 114 | 124 | 26 | 28 |
| Repository or tracker issue (`repository`) | 51 | 25 | 49 | 20 | 2 | 29 |
| Host or port (`host_port`) | 189 | 77 | 5 | 36 | 102 | 51 |
| Filesystem path (`path`) | 184 | 59 | 0 | 0 | 129 | 55 |
| Interval or timeout (`interval_timeout`) | 1,957 | 452 | 38 | 0 | 885 | 1,072 |
| Threshold (`threshold`) | 115 | 57 | 1 | 0 | 3 | 112 |
| Limit or cap (`limit`) | 1,970 | 457 | 25 | 0 | 1,023 | 947 |
| **Total** | **5,672** | **616** | **1,194** | **1,118** | **2,199** | **2,355** |

The private infrastructure repository was scanned with the same script: 2,297 literals in 378 files, 799
of them with a value that configuration also holds. By kind: model id 34, effort 4, provider or account
161, recipient 102, repository 28, host or port 215, path 581, interval or timeout 853, threshold
22, limit 297. Its rows and slices describe a deployment, so they are not published here. The coordinator
has them.

## Risk codes

| Code | Meaning | Literals |
| --- | --- | --: |
| `high:gate` | Code compares against the literal, so after a configuration change it refuses or misroutes | 242 |
| `high:shadow`, `medium:shadow` | Configuration holds the same value, so the two can disagree | 876 + 64 |
| `medium:split` | The same name and value appear in several files and in no configuration | 2,135 |
| `low:pinned` | One copy, in no configuration; changing it needs a release | 2,266 |
| `low:text` | The value is inside a help text or message, which goes stale | 89 |

A shared value does not prove a shared meaning. The `config` column names the keys so that a worker can
check. For numbers, the script requires the names to agree as well.

## What matters most

1. **Seat models are repeated in the launchers and lane checks.** `driver_lanes.json` states the model of
   each lane. `session_canary/claude_lane.py:66` still refuses any model but one literal, and
   `start-claude-cto.sh:38`, `start-kube-dojo-driver.sh:30`, `lib/launcher_core.sh`,
   `launchers/codex.sh`, `launchers/muse.sh` and `session_canary/muse_lane.py` carry their own copies.
   `validate_override_authority` also pins `lanes`, so a host override cannot change a seat's model
   today. (Slice S01)
2. **Model gates in dispatch and review** compare against literals: `dispatcher/admission.py:138`,
   `dispatcher/cli.py:985`, `dispatcher/placement.py:1246`, `orchestration/integration_sweep.py:336`
   and `review/model_catalog.py:180`. (S03, S04)
3. **Adapters carry fallback models.** `agent_runtime/adapters/agy.py` alone has 46 model literals. The
   `default_model` and `default_effort` values in `agent_runtime/registry.py` are overwritten from
   `agent_defaults.yaml`, so they are dead copies. (S02)
4. **Account labels are configured but not used.** `agent_defaults.yaml` lists labels, bound accounts and
   aliases that no runtime code reads. `agent_runtime/codex_accounts.py`, `agent_runtime/agy_accounts.py`
   and the schema itself hold the lists that count. (S07)
5. **Pool ids are declared again** in `api/subscriptions.py` (`POOL_IDS`), `api/state_router.py`
   (`_CODEX_ACCOUNT_POOLS`, `_ROUTING_CONTAINERS`) and `fleet/account_watch.py`
   (`POOL_HISTORY_SLOT`). (S08)
6. **Prices have two homes, and one is stale.** `fleet/prepaid_status.py` has four price tables in code.
   `telemetry/cost_rates.yaml` was last updated on 2026-04-24 and lists none of the current models. (S06)
7. **The Monitor address** appears in about 37 files under five environment names, although the host
   file already has `monitor_url`. (S11)
8. **Two families make up a third of the numbers.** About 860 are explicit JSON depth arguments, and
   628 of those pass 512, which is already the parser's ceiling. Another 693 are named `timeout`, most
   often 30 seconds. (S14 to S20)
9. **Tests name live models too.** `claude-opus-5-5` occurs 1,653 times in 137 test files. A partial
   model change under review (#3182) edits 61 test files. (S05)
10. **Configuration repeats itself.** `claude-opus-5-5` appears at 34 key paths in 6 configuration files.
    The scan does not count these; the design does deal with them.

## Method and limits

- Python is read through its syntax tree, and YAML and JSON through a parser. Shell, systemd units, HTML,
  JavaScript, PowerShell, SQL and templates are read line by line without their comments.
- Scanned: `lu_machinery/`, `agents_extensions/` and `packaging/systemd/`. This repository has no top-level
  `scripts/`, and must not get one: `product_tree_path` would then read the CI baselines from it. The
  script therefore lives beside these documents.
- Not scanned: `lu_machinery/config/` (the configuration), tests, wire schemas, generated data, the
  inventory itself, CI workflows, and Markdown. Eleven Markdown lines in prompts and skills name a model
  id. They belong to #3173.
- Numbers 0 and 1 and values without a parameter-like name are not reported. A bare `sleep(5)` is.
- **Precision.** The author read 100 rows drawn at random (seed 3170). All 100 had the kind the script
  gave them. Eight are facts of the implementation rather than something an operator would change, such as
  `timedelta(days=1)` in calendar arithmetic or a read buffer size. Expect to mark about one row in
  twelve instead of moving it.
- **Recall.** A separate token search for model ids, addresses and paths found three real misses. The
  script now reports them, and the guard test pins those forms. Numbers with an unusual name can still
  be missed.

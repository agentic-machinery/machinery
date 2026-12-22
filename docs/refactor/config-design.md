# Configuration design: one home for every parameter

Card: agentic-machinery/machinery#3170. Evidence: [hardcoded-parameters.md](hardcoded-parameters.md). Work: [slices.md](slices.md).

**Recommendation: keep the existing configuration layer as the only store, add one shell reader and three
files, and delete every copy in code, including fallback values.** No new service, store or library is
needed. `lu_machinery/config_layer` already merges packaged files with a protected host directory,
validates the result, reads it live and keeps the last good version.

Five points need designated approval before the slices that depend on them. They are in
[Decisions](#decisions).

## What is a parameter

Ask: **would an operator change this value without changing the code around it?**

- Yes: it belongs in configuration.
- No: it stays in the code. If the guard reports it, mark the line `# not-a-parameter: <reason>`. Examples are a protocol
  field size, one day in calendar arithmetic, and a kernel path.

## Where each kind lives

Files are in `lu_machinery/config/` unless the table says otherwise. Each fact has one home; other files
refer to it by key.

| Kind | Home | Change needed |
| --- | --- | --- |
| Model facts: ids, aliases, supported efforts, retirement, which seats a model is certified for | `model_catalog.yaml` | Add the certified driver models that launchers now list in `case` arms |
| Model, effort and account of a seat | `driver_lanes.json` | Allow a host override of these three fields (D1) |
| Default model and effort of a dispatched agent | `agent_defaults.yaml` | Remove the `fallback=` arguments in code |
| Job routing and review order | `job_routing.yaml`, `model_catalog.yaml` | Refer to a catalog role where a list repeats another list |
| Accounts, labels, aliases | `agent_defaults.yaml` | Make the code read the lists it already has (D4) |
| Pools and pacing | `pool_pace.yaml` | Add display name and history slot per pool |
| Prices | `model_prices.yaml` (new) | Replaces the code tables and `telemetry/cost_rates.yaml` |
| Recipients and channels | `fleet_communications.yaml` | Add a role map, for example `cto` to a lane; code names the role |
| Repositories and tracker issues | `fleet_repos.yaml` | Add tracker numbers |
| Hosts, ports, filesystem paths | the host file `machinery.host.v1` | Add the missing fields; `monitor_url` and `state_root` exist |
| Admission limits, load limits, pauses | `admission_limits.json` | Also covers #2798 |
| Monitor refresh schedule | `monitor_schedule.yaml` (new) | One row per snapshot: interval, stale-after, timeout |
| Other timeouts, page sizes, retention periods, JSON depth | `process_limits.yaml` (new) | Named classes, below |
| Timer and memory settings of systemd units | the unit files | They are configuration already (D5) |

`process_limits.yaml` must not become 3,000 keys. It holds a few **classes**, and a call site names its
class:

```yaml
timeouts_s: {local_command: 30, git_network: 120, http_loopback: 5, http_external: 30}
page_sizes: {github: 100, default: 500}
json_depth: {default: 512, wire: 32}
```

A value gets its own key only when an operator has a reason to tune it alone. A slice may not change a
value silently: if a call moves to a class with a different number, the PR lists the old and new number.

## Precedence

Lowest to highest:

1. The packaged file: complete, valid and usable on a clean machine.
2. The host override directory, which infrastructure code renders. It states only what differs.
3. An environment variable, only where one is documented. For a limit it may lower the value, never
   raise it (D2). `LAUNCHER_MODEL` and `LAUNCHER_EFFORT` remain as choices for a single launch.
4. A command-line flag, for that command only.

**There is no fifth level in code.** `get("model", "claude-…")` hides a missing key and becomes the next
stale copy. A missing key is an error that names the file and the key.

## Validation

- `schemas.py` checks shape, type and range. It must not list members: the account sets
  hard-coded there move to `agent_defaults.yaml`.
- Cross-file checks run on the merged result. Every model named in any file exists in the catalog and is not
  retired; every seat's model is certified for that seat and supports its effort; every account and pool
  that is referred to exists.
- `python -m lu_machinery.config_layer check` runs all of this. CI runs it on the packaged files and the
  deployment runs it on the rendered override before installing it.
- A bad override keeps the last good version and raises the existing alarm. A process with no good
  version refuses to start.

## Shell launchers

Launchers already start the project's Python, for example to refuse a retired model, so they can read
configuration the same way. Add one command:

```bash
python -m lu_machinery.config_layer get driver_lanes.json lanes.cto.model lanes.cto.effort
```

It prints one value per line, in the order asked. Where the file holds a list, as `lanes` does, a
key step selects the item with that `name`. An unknown key, a value that is not a scalar, an empty value, or a value
containing a line break prints nothing to standard output and exits non-zero. The launcher reads it like this:

```bash
values="$("$PYTHON" -I -m lu_machinery.config_layer get driver_lanes.json lanes.cto.model lanes.cto.effort)" || exit 78
mapfile -t seat <<<"$values"
```

The command never emits shell code, so nothing is passed to `eval`. Assigning first keeps the exit status, which
`mapfile < <(…)` would lose. A launcher makes one call for all its values, because each call starts an
interpreter. Lists of allowed models, now `case` arms, become a catalog check of the requested model.

Hooks use the same command. Dashboards get values from the Monitor API that serves them. Systemd units
cannot call it, so they keep their own settings.

## Tests

- A test of **behaviour** builds a small override directory with invented names (`vendor-model-1`,
  `account-x`) and checks what the code does. It then survives every model change.
- A test of the **packaged files** loads them and checks relations, for example that every seat's
  model is certified. It does not repeat the value.
- No test names a live model id, except the tests of the parser for a provider's own id format.

One fixture, `config_override(files)`, writes the directory, sets `LU_CONFIG_DIR` and clears the runtime
cache.

## The guard

`tests/guards/test_no_hardcoded_parameters.py` runs the inventory script in CI. It has two parts:

- **A ratchet that passes today.** `docs/refactor/hardcoded_parameters_baseline.json` holds the number
  of literals per file and kind. A higher number fails and names the line. The author then moves the value
  to configuration or marks it with a reason. A lower number passes, so parallel slices do not block
  each other.
- **The end state, marked as a strict expected failure** with today's count, 5,672. When the count reaches
  zero this test passes, the strict mark turns that into a failure, and the last slice deletes the mark and
  the baseline.

Limits: the guard counts, so replacing one literal with another of the same kind in the same file passes.
Moving code to a new file fails until the baseline is regenerated. Regenerating the baseline to
accept growth is visible in the diff, and a reviewer should ask why.

## What to delete

| Delete | Because |
| --- | --- |
| Model comparison in `session_canary/claude_lane.py`, and model defaults in the launchers | `driver_lanes.json` |
| `default_model` and `default_effort` in `agent_runtime/registry.py` | Already overwritten from `agent_defaults.yaml` |
| Every literal `fallback=` in `config_layer/agent_defaults.py` and the adapters | A missing key must be an error |
| Account lists in `codex_accounts.py`, `agy_accounts.py` and `schemas.py` | `agent_defaults.yaml` |
| `POOL_IDS`, `_CODEX_ACCOUNT_POOLS`, `_ROUTING_CONTAINERS`, `POOL_HISTORY_SLOT` | `pool_pace.yaml` |
| `lu_machinery/config/agents.yaml` | No production code reads it |
| `telemetry/cost_rates.yaml` and the four tables in `prepaid_status.py` | `model_prices.yaml` |
| The `DISPATCH_*` mirror in `lu_machinery/config.py` | Read `admission_limits.json` directly |
| Four of the five names for the Monitor address | `monitor_url` in the host file |
| JSON depth arguments equal to the parser's ceiling | The ceiling becomes the default |

## Decisions

Each needs designated approval. The recommendation is the first sentence.

| | Decision | Blocks |
| --- | --- | --- |
| D1 | **Allow a host override of a lane's model, effort and account, limited to models the catalog certifies for that seat.** Today `validate_override_authority` pins all of `lanes`, so changing a seat's model needs a release. Lane names, owners and `guard_sender` stay pinned. | S01, live change only |
| D2 | **An environment variable may lower a limit but not raise it.** Today the environment wins outright, so a seat's stale variable can override host policy. | S13 |
| D3 | **Use the configuration layer as the single store.** This replaces the separate `ops_config` store proposed in `docs/design/operating-config.md`, which was never built. Its audit log and expiry for pauses would be fields in `admission_limits.json`, with the history kept by the infrastructure repository. | S13 |
| D4 | **Take account membership from configuration and drop the fixed sets in the schema.** Credentials stay in the host's own bindings and never enter these files. | S07 |
| D5 | **Treat systemd unit files as a configuration home and allow marked exceptions with a reason.** The alternative, generating units from configuration, adds a build step for 52 values. | S21, S22 |

Rejected: a new configuration service or a settings library. Either would add a second precedence system
beside the working one, and neither would remove a single copy from the code.

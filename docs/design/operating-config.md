# Operating config: load limits, routing overrides and usage by activity

Version: 1 (2026-12-09). Card: agentic-machinery/machinery#2358. Parent: agentic-machinery/machinery#2145.

The CTO changes load limits, scaler bounds, pacing targets and routing overrides in one file, without
a code change, a release or a restart. Every dispatch and review attempt is counted under one
activity, and a daily report shows how much of each pool every activity uses. This document settles
where the file lives, its schema and validation, how admission and the reviewer resolver read it,
what happens when it is invalid, how changes are audited, how it feeds the #2355 scaler and the
pool pace data, how work is classified into activities, what the usage report shows, and how the
implementation splits into PRs.

## 1. Recommendation

1. **Use one host-side operating config with one writer.** The CTO edits a working copy, then runs
   `python -m lu_machinery.ops_config apply --file <copy> --reason <text>`. `apply` validates the
   copy, records it in the audit log and then installs it atomically as the active snapshot. It
   keeps every installed version. Admission, the reviewer resolver, the account chooser and the
   Monitor read the active snapshot at every decision. Nothing caches it, so a change applies to
   the next decision with no restart. When no verified snapshot can be read, they refuse with a
   typed reason; they never fall back to packaged values on an installed host.
2. **Delete the sources it replaces in the same PRs** (design charter rule 6). Today the same
   operating choices live in five places:
   - the admission env file;
   - the seats' process environment, which overrides that file;
   - the model pause file;
   - the CTO drain-plan file;
   - the `deplete_within_hours` lines of the packaged `pool_pace.yaml`.

   The #2355 scaler adds a sixth. After the migration the operating config is the only runtime
   source for all of them.
3. **Overrides can only narrow.** The schema has two actions:
   - `pause` removes a model, seat, route or pool from selection for the named activities until
     an expiry;
   - `prefer` reorders candidates that already have equal fit and are already eligible.

   No action adds eligibility, and every override must expire within 14 days. Each applied
   override is written into the decision's existing receipt. Today's plan-headroom stops are
   standing guards on measured usage, not toggles. They move unchanged into their own `headroom`
   section (section 4.2), with today's format and today's evaluator.
4. **Classify activity with one pure function over fields that already exist.** The inputs are:
   - mode;
   - review typing and review profile;
   - research task family and role;
   - owned paths;
   - the repository's registry role and its declared content paths.

   A partial-classifier census over five days (section 8.3) leaves 6.8% of attempts unknown, all
   in the learn-ukrainian monorepo. The full classifier's share is unmeasured until PR 2 runs it.
   Task ids shaped like orchestrator turns (an id proxy that misses `turn-<uuid>` ids) are 0.8%
   of attempts but 11.7% of worker-hours. Launcher seats (the CTO and
   lane drivers) are outside the task store.
5. **Report measured quantities only.** For each pool, activity and day the report shows tasks,
   worker-hours and token counts, and next to them the pool's measured drop. It does not allocate
   a pool percentage by priced tokens, because subscription quotas publish no token rate
   (section 9.3). The report is a new section of the existing daily process report and a panel on
   the existing model-stats page.

### 1.1 Simplest option first

| Option | Verdict | Evidence |
| --- | --- | --- |
| S0. Change nothing: edit the admission env file, the model pause file and the drain file. | Fails | The process environment wins over the env file (`dispatch_admission.py:1045-1056`). For example, a seat started with `DISPATCH_MAX_LIVE_WRITE_WORKERS=6` in its environment keeps 6 when the file is edited to 4, while another seat follows the file: one host, two caps. An invalid model pause file means "no pauses" (`model_pause.py:229-234`, docstring "a missing or invalid policy file means no pauses"), so a typo silently lifts every pause, against charter rule 7. Pauses match model patterns only, with no activity scope, so #2356 could not pause Neon reviews without also pausing Neon coding and had to edit the catalog. None of the three files is audited. |
| S1. Read one file directly at decision time, with an in-memory last-good copy. | Fails | Admission runs in short-lived dispatcher processes, so an in-memory last-good copy does not survive between decisions. Every reader that saw a new hash would have to write the audit row and the last-good copy, which gives several writers and no record of who changed what. |
| **S2 (chosen). One `apply` writer installs validated snapshots; readers read the active snapshot.** | Chosen | One writer, one validation path and one audit row per change. Readers stay simple: open, check, parse. A rejected change never becomes active, so the last good values stay in force. The `kubectl apply` and Envoy runtime models (section 2) work the same way. |
| S3. A service with an API, or a feature-flag product. | Rejected | It adds a daemon and its availability becomes a dispatch dependency, for a single-host fleet with one editor. |

## 2. Established practice adopted

| Source | What this design adopts |
| --- | --- |
| Kubernetes Horizontal Pod Autoscaler (<https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/>) | The scaler acts only inside operator bounds: a configured minimum and maximum. The bounds are configuration and the controller owns the current value. Scale-down is stabilized (default window 300 seconds) and scaling policies limit the rate of change. Here, `floor`, `ceiling` and `cadence_s` come from the operating config, and the #2355 scaler keeps its own state. A new bound clamps the current value at the next decision. |
| RFC 5681 §3.1, TCP congestion control, updated by RFC 9438 (<https://www.rfc-editor.org/rfc/rfc5681>) | The #2355 rule, halve on pressure and add one after headroom, is additive increase and multiplicative decrease. The design keeps it and configures only its bounds and cadence. |
| OpenFeature flag evaluation and resolution reasons (<https://openfeature.dev/specification/sections/flag-evaluation>, <https://openfeature.dev/specification/types>) | Detailed evaluation returns the value with evaluation details. On abnormal execution it returns the default with a mandatory error code, and the reason should indicate an error. This design makes a stronger contract of its own: every decision records `ops_config.state` (`active`, `previous`, `unavailable`, `uninitialized`), the snapshot hash and a reason, so no fallback or refusal is invisible. Unlike OpenFeature, it never substitutes a default after installation (section 4.4). |
| Envoy runtime (<https://www.envoyproxy.io/docs/envoy/latest/configuration/operations/runtime>) | "The runtime directory should be immutable and symlink changes should be used to orchestrate updates." Envoy reloads when the symlink root changes, so values change while it runs. Here, `apply` writes an immutable, content-addressed snapshot and swaps the `active` pointer atomically. |
| Feature toggles, "Ops toggles" and "Managing the carrying cost" (<https://martinfowler.com/articles/feature-toggles.html>) | Operational toggles control system behaviour, and long-lived toggles carry a cost, so limit the inventory and give toggles expiry dates. Here, every override has a mandatory `until` no more than 14 days ahead, and expired entries are inert. Plan-headroom stops are standing guards on measured usage, not toggles, so they keep their own section with no expiry, as today. |
| Google SRE Workbook, ch. 14 "Configuration Design and Best Practices" (<https://sre.google/workbook/configuration-design/>) | Validate configuration semantically "to the maximum extent possible" before it applies. Here, `apply` runs the full schema, range and cross-field validation before install, with typed refusals. |
| Kubernetes auditing (<https://kubernetes.io/docs/tasks/debug/debug-cluster/audit/>) | Audit is a chronological record of who did what and when. Here, each `apply` appends actor, time, reason, previous and new hash, and changed keys. |
| FinOps Foundation, Allocation capability (<https://www.finops.org/framework/capabilities/allocation/>) | Allocate by consistent metadata, keep a shared-cost strategy, and "surface the percentage of cost that cannot be categorized". Here, the activity label is the allocation tag and is derived, never typed by hand. The `unknown` activity and the unattributed pool residual are always shown with their share. |

## 3. What exists today (origin/main 074dee20c, which includes #2357)

| Area | Fact |
| --- | --- |
| Admission limits | Defaults are constants in `lu_machinery/config.py:13-142`. `dispatch_admission.load_thresholds` (`:1045`) merges the env file (`dispatch-admission.env` in the machinery user config directory, `admission_env_file`, `:981`) under the process environment. It re-reads both on every call with no cache. An invalid value raises `ValueError` and the dispatch fails closed. There is no last-good copy and no audit. `evaluate()` (`:3593`) applies the write cap at `:3798`. `host_admission.reserve` re-runs it under the admission lock with the limits already read (`host_admission.py:955-963`). |
| #2355 scaler | PR #2357 (merged as `074dee20c` from head `84ec0b1d8`) adds `DISPATCH_WRITE_SCALER_FLOOR`, `_CEILING` and `_CADENCE_S` to the same env channel, plus a `WriteScalerConfig` on `Thresholds`. The scaler is off whenever `DISPATCH_MAX_LIVE_WRITE_WORKERS` is set. Its signals are host-only: load, memory, the memory pool, disk and CPU PSI. `_effective_write_limit` already clamps the stored limit to `[floor, ceiling]` on every read. The read-only path returns `reason: current_limit`. A sampled step whose clamp changed the limit records `reason: bounds_changed` in the receipt it stores as `last_change`. As merged, growth by one needed two cadences of observed headroom with the live write workers at the limit; below the limit the condition is `capacity_available`. Pressure halves the limit at most once per cadence. #2355's follow-up (PR #2381) replaced the observed recovery window: a sample at the limit rises by one when it shows headroom, with the kernel's 5-minute load average and CPU PSI avg300 in band too, and at least two cadences have passed since the last change on the monotonic clock. No headroom evidence is carried between samples, so sparse dispatch attempts neither block nor fake recovery. Disk between the alert and refuse watermarks no longer blocks a rise. |
| Model pauses | `model_pause.py` reads `model-pause.json` (`LU_MODEL_PAUSE_FILE`). Pauses are fnmatch on model ids with an `until` field; headroom stops are keyed on lane usage. Readers: resolver `_hard_exclusion_reason` (`reviewer_resolver.py:1188`), dispatch v2 `headroom.check_plan` (`headroom.py:15`) and `target_admission._refuse_paused` (`:574`). An invalid file means no pauses. |
| Role policy | `model-roles.json` holds bans and trials. It fails closed when malformed (`model_pause.py:93-104`). It is not an operating toggle: entries carry decision references and review dates (section 4.6). |
| Drain plans | `subscriptions.read_drain_plans` reads the file named by `CTO_CODEX_DRAIN_FILE` (`subscriptions.py:679`). A plan is per pool: `deadline`, `after`, `conserve`, `cto_reserve_pct`, bound to `window_resets_at`. An early reset seen in that window ends `deadline`, unless `after` is not before that reset; `conserve` and `cto_reserve_pct` stay. An invalid entry marks that pool's plan invalid. A `conserve` entry holds new write-capable dispatches on the pool's meter (`dispatch_admission.meter_pool`; Grok and Cursor share pool `grok`), on pool `grok` read-only ones too (`READ_ONLY_CONSERVE_METERS`), and the reviewer resolver excludes the pool's seats. |
| Pool pace | `pool_pace.yaml` holds the provider facts (`reset_model`, `window_hours`, `route`) and one operating choice, `deplete_within_hours: 84` for `claude:a` and `claude:b` (an operator order of 2026-12-05). The verdicts come from `subscriptions.pool_status` (`:1151-1285`): `target_verdict` is `behind`, `on_target`, `exhausted` or `unknown`. The served view adds `extra_workers` (`state_router.py:950-961`). `dispatcher/pool_pace.choose` (`:83`) runs unpinned work on the account furthest behind pace and takes a `refusal(label)` callback. |
| Reviewer resolver | The catalog is loaded once at import (`reviewer_resolver.py:613`, `model_catalog.py:1097`, `lru_cache`), so an override cannot live in catalog data. The rotation is `selection_score=(recent review count, rung, index)` (`:2185`). Fit is `fit_key` (`:2207`). The receipt carries a per-candidate trace with `status` and `reason` (`closeout_cli.py:687-706`). |
| Usage records | The model-stats rows (`batch_state/model-stats/rows.jsonl`, `model-stats-row.v1`, one row per settled task) carry harness, model, `role` (`write` or `review`), `class` (research family, or review `profile/risk`), repo, tokens (fresh input, cached input, output), `allowance.pool` and duration. Telemetry `task.settled` carries `mode`. An orchestrator turn is stored with `mode: workspace-write` (`dispatcher/cli.py:706`) and an `orchestrator` field (`cli.py:1318`). Model-stats reads keep the latest row per `task_id` (`model_stats_rows.read_rows`, `:1983`), although a task id can be reused after a never-spawned run. There are four pool vocabularies: `subscriptions.POOL_IDS`, the allowance pools, the quota-history slots and the runtime routing pools. |
| Daily delivery | A host timer runs `lu_machinery.telemetry.process_report` at 06:00 UTC and publishes it to `claude-cto` (`docs/runbooks/agent-telemetry.md:227-229`). |

## 4. The operating config

### 4.1 Home, format and writer

- **Home:** `<state root>/batch_state/ops-config/`, next to the other machinery state
  (`lu_machinery/state_paths.py`). It holds:
  - `snapshots/<sha256>.json`: immutable installed versions, mode 0600, named by the SHA-256 of
    their bytes;
  - `active`: a symbolic link to one snapshot, swapped with `rename(2)`;
  - `audit.jsonl`: append-only, one row per `init`, `apply`, `rollback` or `recover`. It is the
    commit log;
  - `apply.lock`: the `flock` that serializes writers.

  The directory exists only after `init` (below). Readers treat a missing directory as
  `uninitialized` and refuse (section 4.4). That makes loss of the whole directory fail closed
  too.

  This directory is outside every Git checkout and every release, so a change needs neither.
  `LU_OPS_CONFIG_DIR` names another directory; tests use it.
- **Format:** JSON parsed by `json_depth.loads`, with duplicate keys rejected and non-finite
  numbers rejected. These are the same rules as the drain-plan and profile readers. JSON has no
  comments, so every override carries a `reason` field instead. A structured field is better than
  a comment here because the audit and the Monitor can show it.
- **Writer:** `python -m lu_machinery.ops_config apply --file <copy> --reason <text> [--dry-run]`.
  The package has a `__main__.py` for this entry point.
  1. It refuses to run inside a dispatched task (`ops_config_refused: dispatched_worker`, from
     the dispatch task-id environment). Operating decisions belong to the CTO and the operator
     (rules core P6). The fleet's model is cooperative: one OS user, so an accident is prevented
     and a deliberate act is attributed, not blocked.
  2. It validates (section 4.3) and prints the changed keys and the overrides that become active.
  3. Under `apply.lock` it commits in three steps, in this order:
     1. **Snapshot.** It writes `snapshots/<sha256>.json` through a temporary file: `fsync` the
        file, `rename` it, then `fsync` the `snapshots/` directory, so the name is durable
        before anything refers to it. If that name already exists (a retry, or a rollback to an
        earlier version), it verifies that the existing bytes hash to the name and reuses the
        file. A mismatch refuses with `ops_config_snapshot_corrupt`.
     2. **Commit point.** It appends one audit row, a single JSON line that carries its own
        `row_sha256`, and `fsync`s the file. From here the change is committed. Every reader of
        the audit log takes `apply.lock` shared (`flock LOCK_SH`): `read` in its `previous`
        walk, `show`, `history` and `recover`. The writer holds the lock exclusively from step 1
        through step 3, so no reader ever sees an append that is not yet durable. A last line
        that is incomplete, or whose `row_sha256` does not match (a crash in the middle of an
        append), is not a commit. Readers skip it, and the next writer truncates it under the
        exclusive lock and records the truncation in its own row.
     3. **Activate.** It swaps `active` with `rename(2)` and `fsync`s the directory.

     An interruption before step 2 leaves at most an unreferenced snapshot, and the retry reuses
     it. An interruption between steps 2 and 3 leaves a committed row whose hash is not yet
     active. `show` reports this as `pending_activation`, and the next `apply`, `rollback` or
     `recover` completes the swap first (roll forward). The invariant is that `active` only ever
     names a snapshot whose audit row is durable. `show` checks this invariant, and the Monitor
     status reports it.
  4. `--dry-run` stops after validation (step 2).

  The other writing commands (`rollback`, `init`, `recover`) use the same lock and commit
  order; `show` and `history` only read:
  - `show` prints the active snapshot, its hash, its state and the invariant check.
  - `history` lists the audit rows.
  - `rollback --to <sha256> --reason <text>` re-applies an earlier snapshot.
  - `init --file <copy> --reason <text>` creates the directory with its first snapshot and
    refuses if the directory exists.
  - `recover --reason <text>` completes a `pending_activation` swap, or re-points `active` at
    the newest audited snapshot that passes the checks. It never writes new content.
  - `import-legacy --out <copy>` writes a working copy from today's sources (section 10, the
    cutover) for the CTO to read and apply.
- **Who edits:** the CTO. That is the card's outcome, approved by the operator on 2026-12-09.
  New policy still needs approval under rules core P6; the config holds the values that policy
  leaves to the CTO.

### 4.2 Schema (`operating-config.v1`)

```json
{
  "schema": "operating-config.v1",
  "admission": {
    "write_workers": {"scaled": {"floor": 4, "ceiling": 13, "cadence_s": 300}},
    "max_live_orchestrators": 4,
    "max_children_per_turn": 4,
    "max_live_write_workers_per_meter": 8,
    "max_live_write_workers_per_meter_unknown": 2,
    "min_meter_launch_interval_s": 30,
    "min_mem_available_gib": 8.5,
    "max_load_per_cpu": 1.0,
    "disk": {"alert_pct": 75, "reap_pct": 85, "refuse_pct": 90}
  },
  "pacing": {
    "pools": {"claude:a": {"deplete_within_hours": 84}, "claude:b": {"deplete_within_hours": 84}},
    "plans": {
      "codex:a": {"window_resets_at": "2026-12-12T00:00:00Z", "deadline": "2026-12-11T12:00:00Z",
                  "conserve": false}
    }
  },
  "headroom": [
    {"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 87}
  ],
  "overrides": [
    {"id": "neon-review-pause", "action": "pause",
     "target": {"model": "gemini-4-neon*"}, "activities": ["code_review"],
     "until": "2026-12-12T21:51:00Z", "reason": "agy:gemini runs out before reset",
     "decided_by": "agentic-machinery/machinery#2356"}
  ]
}
```

- **`admission`** maps every name in `_THRESHOLD_ENV_NAMES` (`dispatch_admission.py:297-321`, 23
  names today) to one key: the name without its `DISPATCH_` prefix, in snake case. Two groups are
  nested. The three disk percentages are `disk.{alert_pct, reap_pct, refuse_pct}`. The write cap
  and the three scaler settings are `write_workers`. The example shows a subset. PR 1a's schema
  lists every key, and its proposed tests check the mapping against `_THRESHOLD_ENV_NAMES`.
  - `write_workers` takes exactly one of two forms: `{"fixed": n}` or
    `{"scaled": {floor, ceiling, cadence_s}}`. This makes #2357's rule that "the scaler is off when
    a fixed cap is set" structural: both forms at once cannot be written.
  - An omitted key takes the documented default in `config.py` (charter rule 7 allows an explicit
    default for an omitted optional input). The `show` output prints the effective value and
    marks each one `set` or `default`.
- **`pacing.pools.<pool>.deplete_within_hours`** replaces the same field in the packaged
  `pool_pace.yaml`. The provider facts stay packaged: `reset_model`, `window_hours` and `route`.
  **`pacing.plans`** replaces the drain-plan file entry for entry, with today's fields and rules
  (`subscriptions._parse_drain_plan`).
- **`headroom`** replaces the `headroom` list of `model-pause.json` entry for entry, in today's
  format `{lane, pattern, max_weekly_used_pct}`. Today's evaluator stays as it is
  (`model_pause.policy_for_seat` and `headroom_stop`, `model_pause.py:665-720`); only the source
  of the entries changes. It therefore keeps every rule it applies today:
  - the lane binds an entry to the seat and account that lane funds (`claude` to the account the
    Claude seat runs as, `codex:a` and `codex:b` to that Codex account);
  - entries on non-Claude lanes do not apply to reviews;
  - a Claude seat on an API-key account skips the `claude` lane;
  - structural checks (`check_headroom=False`) skip headroom and keep pauses;
  - the built-in AGY Claude-window stop stays in code;
  - unknown or stale usage refuses.

  Headroom entries have no expiry, as today. The Monitor lists them next to the overrides.
- **`overrides`** are described in section 6.
- **Pool ids** are `subscriptions.POOL_IDS` values: `claude:a`, `claude:b`, `codex:a`, `codex:b`,
  `agy:gemini`, `agy:claude_gpt` and `grok`.

There is deliberately **no per-seat limit**. Admission protects one shared host. A limit raised for
one seat's dispatches lets two seats see different caps on the same memory and CPU. That
inconsistency is what this card found, so the schema cannot express it.

### 4.3 Validation

Each check fails with a typed reason (`ops_config_invalid:<code>:<json path>`). There are two
sets of checks:

- **Snapshot checks:** integrity, schema, types and ranges. They depend on neither the clock nor
  the catalog. `apply` runs them and every read runs them again.
- **Apply-time checks:** these depend on the moment of the change or on the installed catalog,
  so only `apply` runs them:
  - the `until` bounds;
  - target resolution against the catalog and `POOL_IDS`.

At read time an override is in force, expired, or unresolved (section 4.4). None of these
invalidates a snapshot, its other overrides or its limits.

A release that tightens a snapshot-check range could invalidate the live snapshot. The install
step of every release therefore runs `show` from the new release first. That command validates
the live snapshot with the new code, and an invalid result stops the install.

- Size and file:
  - at most 64 KiB;
  - `active` is read with `readlink` and must name `snapshots/<64 hex>.json` inside the
    directory. The snapshot itself is opened `O_NOFOLLOW`, must be a regular file, and its bytes
    must hash to its name. A hand edit or corruption of a snapshot fails this check;
  - not group- or world-writable;
  - owned by the service user, with the same checks as `PlacementConfiguration.load`
    (`dispatcher/placement.py:375`).
- Keys and types:
  - unknown keys at any level are refused (typo protection);
  - `schema` must match exactly;
  - integers and floats are checked by type, and booleans are refused where a number is expected.
- Ranges:
  - `1 <= floor <= ceiling <= 64`, and `1 <= fixed <= 64`;
  - `1 <= cadence_s <= 3600` (#2357's rule);
  - percentages are in `0..100`, with `alert_pct < reap_pct < refuse_pct`;
  - every other limit keeps the range `load_thresholds` enforces today.
- Pacing: plans keep today's per-plan rules (`_parse_drain_plan`): `cto_reserve_pct` is allowed
  only for `claude:a` and `claude:b`, and the deadline must come before the reset. One change:
  **an invalid plan now refuses the whole apply**, where today it marks only that pool invalid.
- Overrides:
  - `id` is unique and matches `[a-z0-9][a-z0-9-]{0,47}`;
  - `action` is `pause` or `prefer`;
  - `target` has exactly one kind (section 6.1; snapshot check). Its value resolves: a pattern
    must match at least one catalog model, and a seat, route or pool must exist in the catalog
    or `POOL_IDS` (apply-time check only);
  - `activities` is a non-empty subset of the vocabulary in section 8.1, or the field is absent,
    which means all activities;
  - `until` is an explicit-UTC ISO time (snapshot check). It is later than now and at most 14
    days ahead (apply-time check only);
  - `reason` and `decided_by` are non-empty, and `decided_by` is an issue or decision reference.
- Headroom:
  - each entry has exactly `lane`, `pattern` and `max_weekly_used_pct`, and the percentage is a
    number in `0..100` (snapshot check);
  - `pattern` matches at least one catalog model, and `lane` is `claude` or a lane key that the
    Monitor routing-budget view serves (apply-time check only);
  - today a malformed entry is skipped silently (`model_pause.py:711-713`). Here it refuses the
    apply.
- Cross-field warning, not a refusal: the `apply` output names every review ladder risk and
  every catalog role a pause leaves with no unpaused route. It uses the PR 1a evaluators
  (section 10). The resolver and admission then fail
  closed with the override id, which is the intended effect of an emergency pause.

### 4.4 Reading at decision time, fallback and alerting

`ops_config.read()` returns `OpsConfig(values, sha256, state, reason)`. It runs on every call, with
no cache: one `readlink`, one open, one hash and a parse of at most 64 KiB. That is the same order
of cost as today's per-decision env-file read.

| Condition | `state` | Values used | Alert |
| --- | --- | --- | --- |
| `active` resolves to a snapshot that passes the snapshot checks | `active` | active | none |
| `active` is missing, unreadable or invalid (corruption or a hand edit of a snapshot) | `previous` | the newest audited snapshot that passes the snapshot checks. The walk runs newest first, under the shared `apply.lock`, over complete rows whose `row_sha256` matches. Every one of them was a verified, committed state. | telemetry `ops_config.fallback` (unique per hash per hour) and Monitor status `degraded` |
| the directory exists but no audited snapshot passes the checks | `unavailable` | none: admission refuses new dispatches with `ops_config_unavailable`, and the resolver and account chooser fail closed with the same code | the same event, plus Monitor status `unavailable` |
| the directory does not exist (before `init`) | `uninitialized` | none: the same refusals, with `ops_config_uninitialized: run python -m lu_machinery.ops_config init` | Monitor status `uninitialized` |

- **Fail closed, and say why** (charter rule 7). Every decision receipt carries
  `ops_config: {sha256, state, reason}`.
  - `previous` reuses only a verified state that was committed. It never uses a value no one
    installed.
  - When no verified state exists, operating limits and restrictions are unknown. Admission,
    the resolver and the account chooser then refuse with a typed reason instead of granting
    permission. Packaged values never replace an installed configuration. Without this rule, a
    pause or a lowered cap could silently stop applying.
  - Running workers are not affected. The CTO repairs the state with `rollback`, `apply` or
    `recover`, none of which needs a dispatch.
  - A fresh host or a test fixture starts with `init`. The package ships `seed.v1.json`, an
    empty config with every default and no overrides, for the clean-machine drill and for tests
    (charter rule 4).
  - An omitted optional key inside a valid snapshot still takes its documented default from
    `config.py`. That is an explicit default for omitted input, which charter rule 7 allows.
- **Expiry and resolution are evaluated at decision time, after the snapshot checks.** An
  expired override is inert. So is an override whose target no longer exists after a catalog
  change: the thing it paused is gone under that name. `show` and the Monitor list it as
  `unresolved_target`. The snapshot keeps its hash, its other overrides and its limits. The `show` output and
  the Monitor list overrides that expire within 24 hours. The next `apply` drops expired
  overrides from the snapshot it installs and reports them, so the inventory does not grow.
- **Consistency within a decision:** the admission check and its locked reserve use the same
  `OpsConfig`, as they share `Thresholds` today. The decision record carries its hash.

### 4.5 Audit record

`audit.jsonl` holds one row per `init`, `apply`, `rollback` or `recover`, schema
`ops-config-audit.v1`:

- `at`, `actor` (the seat identity the launcher exports, or `operator` when none is set);
- `action`, `previous_sha256`, `sha256`;
- `changed`: JSON pointers with old and new values; override bodies are referenced by id;
- `reason`.

Applied decisions are recorded where they happen:

- admission decisions carry the hash in `hold.admission.ops_config`;
- resolver receipts carry it in `routing_snapshot.ops_config`;
- each override that changed an outcome appears in the per-candidate trace (section 6.3).

**OPSEC (rules core P8):** the audit file, snapshots and reasons are host-only state. Public
receipts carry only the override `id`, the hash and a public-safe code. This follows
`model_pause.refusal_reason`, which keeps reasons private today.

### 4.6 What it replaces, and what stays out

| Source today | Disposition |
| --- | --- |
| Admission env file and `DISPATCH_*` threshold variables in the process environment | Replaced by `admission`. `load_thresholds` stops reading the environment and the env file for these names. Tests pass `Thresholds` directly or point `LU_OPS_CONFIG_DIR` at a temporary directory initialized from the seed. Any deployment tooling that still writes these names is retired at cutover (section 10). |
| #2357 scaler env variables | Replaced by `admission.write_workers.scaled`. |
| `model-pause.json` `pauses` | Replaced by `overrides` with `action: pause`. |
| `model-pause.json` `headroom` | Replaced by `headroom`, entry for entry, with today's format and evaluator (section 4.2). The rule that unknown or stale usage refuses carries over unchanged. |
| `CTO_CODEX_DRAIN_FILE` | Replaced by `pacing.plans`. |
| `pool_pace.yaml` `deplete_within_hours` | Moves to `pacing.pools`; the provider facts stay packaged. |
| `model-roles.json` (bans and trials) | **Stays.** It is role policy with decision references and review dates under designated approval, not an operating toggle. Folding it in would let an operating edit change policy. |
| Placement settings, `budget_pools.json` (shadow selector) | Out of scope. |

## 5. Load limits and the #2355 scaler

- `load_thresholds()` becomes `thresholds_from(ops_config.read())`. Every key keeps its current
  meaning, range and default.
- The scaler from #2357 (merged as `074dee20c`) keeps its algorithm, its state file and its
  receipt shape unchanged. PR 1b changes only where `floor`, `ceiling` and `cadence_s` come from:
  `admission.write_workers.scaled`. The existing code already applies a new bound as HPA applies
  a new maximum:
  - every read clamps the stored limit to `[floor, ceiling]`. The read-only path reports
    `reason: current_limit`;
  - a sampled step whose clamp changed the limit stores `reason: bounds_changed` in its
    `last_change` receipt;
  - `cadence_s` is read on each decision, so a new cadence governs the next step.
- **The scaler responds to host pressure only, and pacing does not drive it.** Pool pace decides
  *which* pool work runs on (section 7), not how many workers the host runs. A pool behind its
  target is a reason to steer work to it. If the host has headroom, the scaler already grows to
  `ceiling`. Coupling the host cap to pace would turn a slow pool into idle CPU, or a fast pool
  into a held host, and owner order #1936 forbids holding a pool that has headroom however fast it
  burns (`subscriptions.py:603`).
- Order: #2357 has landed with its env variables. PR 1b switches its source
  to the operating config in the same change that switches every other threshold.

## 6. Routing overrides

### 6.1 Targets and scope

`target` takes exactly one of:

- `model`: an fnmatch pattern on the requested and catalog model ids, the same matching as
  `model_pause._matches`;
- `seat`: a catalog seat name, for example `google_bounded`;
- `route`: `claude`, `codex`, `agy`, `grok`, `cursor`, `muse` or `deepseek`;
- `pool`: a `POOL_IDS` value. It matches a candidate or dispatch whose pool, from
  `dispatch_admission.subscription_meter`, is that pool. One normalization applies:
  `grok+cursor` is `grok`.

`activities` restricts the override to work classified into those activities (section 8). For
example, the #2356 pause is `{"model": "gemini-4-neon*"}` with `activities: ["code_review"]`:
it removes Neon from code and infra review only, and Neon coding continues. The catalog cannot
express this today.

### 6.2 Actions and the narrow-only guarantee

- **`pause`** is a hard exclusion.
  - In the resolver it runs inside `_hard_exclusion_reason`, next to today's model-pause check
    (`reviewer_resolver.py:1188`). Every review path therefore gets it, including explicit pins,
    custom ladders and the admission paths that call `evaluate_candidate` (`target_admission.py:825`,
    `dispatcher/checks.py:141`).
  - In dispatch it runs in `headroom.check_plan` and `target_admission._refuse_paused`, which are
    today's model-pause readers.
  - In account choice it applies to the final label, not only to paced candidates.
    `pool_pace.choose` keeps the default without calling `refusal(label)` when the budget is
    unreadable, stale or malformed, has no paced route, has an unknown pace, or has no account
    behind pace (`pool_pace.py:105-147`). So `dispatcher/cli.choose_account` (`cli.py:616`)
    checks the chosen label after `choose` returns:
    1. If the label is not paused, it is kept.
    2. Otherwise it takes the first label that is unpaused and that `admission.account_refusal`
       accepts: by largest positive deficit when the record has deficits, then in sorted label
       order. The record notes `source: "override"` and the override id.
    3. If no account of the agent qualifies, the dispatch is refused with
       `OPS_OVERRIDE_PAUSED:<id>` before launch.

    `refusal(label)` also gets the check, so a paced choice never lands on a paused label. A
    pinned `--claude-account` or `--codex-account` on a paused pool is refused, the same rule
    as a pinned reviewer. A review whose invocation names an account is such a pin: the resolver
    judged the seat on that account, so its pause decides. An unpinned review takes the same
    paced choice as other work, with the same check of the final label.
  - The refusal code is `OPS_OVERRIDE_PAUSED:<id>`.
- **`prefer`** reorders and never admits. In the resolver it adds a leading term to
  `selection_score`: 0 for a preferred candidate, 1 otherwise. It acts only among candidates with
  the same `fit_key`, so it can never outrank a better fit or a higher quality tier (rules core P2,
  "never lower quality for cost"). In `pool_pace.choose` it breaks a tie only between accounts with
  positive deficit.
- **Why nothing can widen:**
  1. No action exists that adds a candidate, lifts a catalog or policy exclusion, raises a cap or
     overrides a `formal_review_eligible: false`.
  2. Both readers apply overrides after every catalog and policy filter for `prefer`, and as one
     more exclusion for `pause`.
  3. Validation refuses unknown actions and unknown keys.

  The PR 3 test plan includes a property test: for any catalog fixture and any override set, the
  eligible set with overrides is a subset of the set without them.

### 6.3 Recording

- Resolver: a candidate excluded by an override gets trace `status: "excluded"` and
  `reason: "OPS_OVERRIDE_PAUSED:<id>"`. A `prefer` that changed the winner adds
  `ops_override_preferred: <id>` to `selected`.
- Dispatch: the refusal goes through `admission.record_refusal` (the existing path), with the
  override id.
- Telemetry: `ops_config.override_applied {override_id, sha256, decision: resolver|admission|account, task_id, outcome}`
  and `ops_config.fallback {state, sha256, reason}`, through `telemetry.emit.append_event`. That
  writer accepts only the event types in its fixed registry (`telemetry/emit.py:189`, checked at
  `:279`). The producer PR of each event therefore adds the event type, its validation and its
  scope (public: ids, hashes and codes only) to `telemetry/emit.py`, with tests that the event is
  emitted and read back. PR 1a adds `ops_config.fallback` and PR 3 adds
  `ops_config.override_applied`. The daily report counts the override events per override.

## 7. Pacing

- **The pacing target is to use each pool up close to its reset.** Today's pace data already
  measures this:
  - `target_verdict` is `behind` when more than 5% is projected unspent at the target
    (`subscriptions.py:620`) and `exhausted` at the cap;
  - `pace_reason` `runs_out_before_target` flags a pool burning ahead of the target.

  The operating config changes no verdict logic. It owns the two operating inputs: the per-pool
  target (`pacing.pools`) and the plans (`pacing.plans`).
- **Omission keeps today's meaning.** Without `deplete_within_hours`, the pool's target is its
  reset (`subscriptions._model_target`, `:983`). A configured value keeps today's bound: it must
  be greater than zero and at most the pool's packaged `window_hours`
  (`subscriptions.py:861-870`). PR 4 removes the field from `pool_pace.yaml`. Before that, the
  cutover's `import-legacy` copies today's two values (84 hours for `claude:a` and `claude:b`)
  into `pacing.pools`, so installing PR 4 changes no target.
- **Steering, not holding.** Pace acts through routing:
  - unpinned dispatches already go to the account furthest behind (`pool_pace.choose`);
  - a pool that runs out early is handled by a `pause` or `prefer` override for the activities
    that spend it. The usage report shows those activities. #2356 was exactly this case;
  - automatic holds stay off, per #1936.
- **Decision for the operator (section 12, D1):** `claude:a` and `claude:b` are set to deplete
  within 84 hours of a 168-hour window, by the order of 2026-12-05. This means they run out half
  way by design. That fits "used up close to its reset" only if the 84-hour target exists to catch
  provider early resets (#1936). If the target is the reset itself, remove the two
  `deplete_within_hours` entries with one `apply` after the cutover. Omission means the reset, so
  this is a one-line operating change either way.

## 8. Activity classification

### 8.1 Vocabulary

| Activity | Meaning |
| --- | --- |
| `coding` | Authoring or repairing code, infra, tests or machinery docs. |
| `code_review` | Review of record or advisory review of a code or infra change. |
| `writing` | Authoring or repairing lessons and pages (KubeDojo pages and packs, learn-ukrainian lessons). |
| `writing_review` | Content, source and editorial rounds on lessons and pages: Ukrainian review, source verification and receipts, editorial and adjudication rounds. |
| `coordination` | Orchestrator turns and driver or CTO seats. |
| `other` | Read-only recon, classification, triage and advisory work that is neither review nor authoring. |
| `unknown` | The rules below did not decide. Always reported, with its share. |

### 8.2 Rules

One pure function, `classify(record) -> (activity, rule_id)`, in
`lu_machinery/telemetry/activity.py`, returns the first rule that matches. It reads only existing
task-record fields:

1. `R-orch`: the record has an `orchestrator` field → `coordination`. Dispatch rewrites an
   orchestrator turn's mode to `workspace-write` (`dispatcher/cli.py:706`) and stores
   `orchestrator: {"stream": ...}` (`cli.py:1318`), so the rule reads that field, never `mode`.
2. `R-review`: the record is review-typed (`REVIEW_TASK_FLAG_FIELDS`,
   `task_record_store.py:49`):
   - `language_lane.is_ukrainian_review(record)` (`review/language_lane.py:14`: the `ukrainian`
     profile, a language lane, or a Ukrainian task family) → `writing_review`;
   - otherwise, the repository's registry `role` is `public-content` (kube-dojo) → `writing_review`;
   - otherwise → `code_review`.
3. `R-family`: `research_task_family`, after normalization (lowercase, `_` becomes `-`), maps
   through one table:
   - `writing`: `curriculum`, `content-upgrade`, `ukrainian-authoring`, `daily-dojo-pack`,
     `editorial`, `curriculum-editorial`, `audio-qualification`;
   - `writing_review`: `source-verification`, `curriculum-source-verification`, `source-receipt`,
     `ukrainian-review`, `editorial-review`;
   - `code_review`: `code-review`, `review-routing`;
   - `coding` in a write mode, `other` read-only: `code`, `infra`, `implementation`;
   - `other`: `readonly-recon`, `recon`, `mechanical-classification`, `classification`, `triage`.

   The table is packaged with the module. A family not in the table falls through.
4. `R-role`: `research_role` after `model_pause.normalize_role` (`model_pause.py:68-75`). The
   rule matches that function's canonical outputs: it maps `driver` to `driving`,
   `implementation` to `authoring`, `advisory` to `advice` and `reviewer` to `review`, and passes
   other values through.
   - `driving` → `coordination`;
   - `review` (untyped) → as in `R-review`;
   - `advice`, `recon`, `classification` or `triage` → `other`;
   - `writer` → `writing`;
   - `authoring` or any other value decides nothing and falls through.

   Admission and settlement call the same function on the same record fields, so both see the
   same activity. At dispatch, `cli.py` holds the orchestrator payload in a local variable
   (`_orchestrator_entry`, `:713`). It reaches the record only later (`:1318`), after
   `choose_account` (`:814`) and `headroom.check_plan` (`:973`) have run. PR 3 therefore builds
   the classifier input once, before the first scoped check: the record fields plus the
   `orchestrator` payload and the normalized role. It passes that one input to every scoped
   check. The input also needs the repository and the owned paths, so PR 3 moves
   `git.resolve_repo` (`:830`) and `scope.with_generated_outputs` (`:834`) ahead of
   `choose_account`. PR 2's tests classify a turn that also carries a research family (for example
   `code`) at admission and at settlement, and both must give `coordination`. The other
   pre-record pause reader is `target_admission.resolve_and_admit` (`:212`), on the bridge and
   Fleet Comms request path. It calls `_refuse_paused` (`:574`) and builds the input from its own
   arguments: `mode`, `review_dispatch`, `review_profile`, `task_family`, `task_role` and
   `review_owned_paths`. Its
   limit is in section 8.4.
5. `R-paths`: write mode with `owned_paths` in a repository that declares content globs
   (`review_scheduler.lesson_content_paths`; after PR 2, kube-dojo and the learn-ukrainian
   monorepo):
   - all paths inside → `writing`;
   - none inside → `coding`;
   - mixed → `unknown`. This precedes `R-repo`, so a kube-dojo write with mixed paths is
     `unknown`, not `writing`.
6. `R-repo`, by repository:
   - a `public-content` repository (kube-dojo) → `writing` in a write mode, `writing_review`
     read-only. Read-only non-review work there is a check round of the KubeDojo pipeline;
   - a repository that declares no content globs (machinery, infra, labs, hramatka) → `coding`
     in a write mode, `other` read-only;
   - a repository that declares content globs but is not `public-content` (the monorepo) decides
     nothing.
7. Otherwise → `unknown`.

The same function runs at admission, where it gives the activity that override scopes match, and
in the resolver. The resolver builds a review-shaped record from its inputs: repository, review
profile and language lane.

### 8.3 Census: a partial-classifier observation

**Data.** The census was measured on this host on 2026-12-09, against the registry and catalog
at `origin/main` 219e54af6. It joins two sources on (`task_id`, `run_nonce`):

- the telemetry `task.settled` events, for `mode` and duration;
- the model-stats rows, for `role`, `class`, repo and tokens.

It covers 2026-12-04 to 2026-12-08: 4,055 attempts that started a provider, all of which
joined. Earlier days lack `provider_started_at`.

**Rules, and how they differ from section 8.2.** The data carries neither `research_role`,
`owned_paths` nor the `orchestrator` field. This task may not read other tasks' records.

The predicates actually applied to the joined columns were:

- **Coordination:** the task id matches `^turn-[a-z0-9]+-[0-9]+$`. This is an id-shape proxy,
  not `R-orch`. The dispatcher can also mint `turn-<uuid>` ids, which the proxy misses, so the
  coordination row counts proxy matches only.
- **Review:** the model-stats `role` is `review`. That field merges typed reviews and reviews
  with a validated reply. Within reviews, `class` starting with `ukrainian/` gives
  `writing_review`; the repo `kube-dojo` gives `writing_review`; anything else gives
  `code_review`. The language-lane flags and research family that `is_ukrainian_review` also
  reads are not in the joined data.
- **Family:** the normalized `class` of non-review rows, through the `R-family` table.
- **Repository:** `kube-dojo` defaults as in `R-repo`. The monorepo (`public`) decides nothing,
  as if PR 2's content globs existed. Every other repo key takes the no-content-globs default.
- **Not applied:** `R-role`, `R-paths` and the real `R-orch`.

**Results.**

| Activity | Attempts | Share | Worker-hours | Share | Output tokens share |
| --- | ---: | ---: | ---: | ---: | ---: |
| writing_review | 2,182 | 53.8% | 220.1 | 15.0% | 44.7% |
| code_review | 745 | 18.4% | 71.7 | 4.9% | 10.2% |
| writing | 448 | 11.0% | 552.6 | 37.7% | 22.7% |
| **unknown** | **275** | **6.8%** | **142.2** | **9.7%** | **5.8%** |
| coding | 239 | 5.9% | 295.8 | 20.2% | 11.7% |
| other | 135 | 3.3% | 11.5 | 0.8% | 2.0% |
| coordination (id proxy) | 31 | 0.8% | 171.6 | 11.7% | 2.9% |

- Per day, the unknown share of attempts was 10.7%, 5.6%, 13.5%, 5.9% and 3.3%.
- Every unknown attempt is in the learn-ukrainian monorepo: 172 read-only and 103
  workspace-write.
- Without `R-repo`, field-only rules left 58.4% unknown. Almost all of that was KubeDojo pipeline
  rounds (task ids `turn-kd-*` with suffixes), which carry no family.

**What it does not show.** The full classifier's unknown share is **unmeasured**, and the
figure above is not a bound on it in either direction:

- `R-role` and `R-paths` decide many monorepo tasks;
- `R-paths` also sends mixed-path kube-dojo writes to `unknown` before `R-repo` can decide them.

PR 2 runs the full classifier on the task records of its first full day and reports the
measured share in its body. That figure is the baseline for the card's denominator week.

### 8.4 Known limits (stated, not hidden)

- **Launcher seats are outside the task store.** Orchestrator turns are dispatched tasks.
  In the census the id proxy matched 31 attempts and 171.6 worker-hours, and it misses
  `turn-<uuid>` ids (section 8.3). The CTO and lane drivers run as launcher
  seats, and their usage appears in no task record. The report therefore shows `coordination`
  from orchestrator turns, plus an **unattributed pool residual**: the pool's measured drop in
  hours when no dispatched task ran on it, which includes the seats. Attributing seat sessions
  directly is residual R1 (section 11).
- **KubeDojo site-code reviews count as `writing_review`** under `R-review`, because KubeDojo
  reviews use the `code` profile for page PRs too. Bound: it affects only kube-dojo PRs outside the
  content globs. PR 5 counts them from the reviewed PR's paths, recorded by the verdict recorder,
  and reports the count; above 2% of kube-dojo reviews, that PR switches `R-review` to paths for
  kube-dojo.
- **The request path has no repository.** `resolve_and_admit` receives no repository, so
  `R-repo` and the repository part of `R-paths` decide nothing there. Work that only those rules
  decide is `unknown` at that reader, and an `unknown` activity matches only overrides with no
  `activities` scope, and a KubeDojo review falls to `code_review` instead of `writing_review`.
  An activity-scoped pause can therefore miss, or wrongly catch, such a request on that path.
  Dispatch v2 (`dispatcher/cli.py`) has the repository and is not affected. PR 3 writes the
  admission-time activity and rule into that path's admission receipt, and the daily report
  counts the request-path decisions that ran without a repository.
- **Family spellings drift** (`code-review` and `code_review`; `source_verification` and
  `source-verification`). `R-family` normalizes them, and the daily report lists unmapped families
  so the table is extended by reviewed PRs, never by guesswork.

## 9. Usage report

### 9.1 Unit and sources

- **Unit.** The unit is one settled task attempt, keyed by (`task_id`, `run_nonce`). Reviews and
  bound formal review attempts are dispatched tasks with their own records (`review-loop`,
  `dispatcher/review_attempt.py`), so one source covers both dispatches and review attempts.
- **Derived fields.** The model-stats recorder (`model_stats_rows.record_settled`, the rows'
  only writer) adds four derived fields when it writes a row: `activity`, `activity_rule`,
  `activity_rules_version` and `pool`. It already holds the full task record at that point.
  Task records are pruned later, so deriving there keeps the report independent of record
  retention.
- **Attempt-keyed reads.** `read_rows` keeps the latest row per `task_id` (`:1983`) and stays
  as it is for its callers. The report reads through a new `read_attempt_rows`, which keeps the
  latest row per (`task_id`, `run_nonce`). That keeps an attempt that a reused task id would
  otherwise hide (a never-spawned run that settles and is relaunched under the same id).
- **Backfill.** `backfill` works by attempt identity from source to row. Today its source
  enumeration (`_settled_records`, `model_stats_rows.py:2009`) keeps one record per `task_id`
  and suppresses a superseded record with the same id. PR 2 makes it enumerate every settled
  record, including superseded ones, by (`task_id`, `run_nonce`), so that a relaunched task's
  first attempt gets its row even if its first summary write failed. `read_rows` keeps the
  last line per `task_id` (`:1983`), so backfill appends one task id's rows in attempt order:
  superseded records first and the hot record last, by `source_mtime_ns`. Refresh rewrites a row whose
  `activity_rules_version` differs from the module's when its source record still exists.
  A retained row whose record has been pruned keeps its stored fields and is marked
  `activity_source: stored`. If it has no stored activity, it is reported as
  `activity: unknown` with `activity_rule: R-pruned`. The report shows both counts. A legacy row
  without a `run_nonce` is counted once under `attempt_identity: unknown`, and its count is
  shown.
- **Pool attribution.** Every attempt lands in exactly one pool bucket, and every bucket stays in
  the denominator:
  - a `POOL_IDS` value, when `subscription_meter(agent, model, account)` resolves (with
    `grok+cursor` normalized to `grok`);
  - `api:<agent>`, when the record names an API-key account (Claude or Codex API keys and other
    accounts with no plan meter). `subscription_meter` returns `None` for these
    (`dispatch_admission.py:2185-2213`). They have no plan meter, so their measured-drop columns
    are `null`;
  - `unresolved`, when the agent, model or account cannot be resolved. These are counted and
    listed, never dropped.
- The pool's measured drop per day comes from the hourly pool readings (`fleet/quota_history.py`),
  mapped to `POOL_IDS` by one table. That table also retires the allowance-pool and slot spellings
  in readers. The four vocabularies in section 3 shrink to one in the report.

### 9.2 Contents

For each UTC day, each pool and each activity:

- `tasks`, `worker_hours`, `tokens{fresh_input, cached_input, output}`;
- `usage_unknown_tasks`: tasks whose provider reported no usage;
- the share of the pool's tasks, worker-hours and each token kind.

For each pool and day:

- `measured_drop_pct_points`, or `null` across a reset and for the `api:*` and `unresolved`
  buckets;
- `unattributed_drop_pct_points`: the measured drop during hours in which no dispatched task ran
  on that pool. It is a lower bound on seat use (section 8.4), because seats also spend during
  busy hours;
- `unknown_activity_share`;
- the top 5 unmapped families.

For each active override: its id, expiry and how many decisions it changed. For each headroom
entry: its lane, pattern and cap.

### 9.3 No priced allocation in version 1

Splitting a pool's percentage drop across activities needs either:

- per-task allowance deltas, which overlap. Model-stats already marks overlapping clusters as
  unknown rather than guess (`model_stats_router._clusters`); or
- a conversion from token kinds to quota.

Subscription pools publish no token rate, and API prices are a different contract. Any weighting
would be an unverified model, which the quality rules forbid when the measured quantities are
available. The report puts the measured drop next to the measured token shares, so the CTO reads
both.

If a calibration later shows a stable fit, a priced allocation can be added as a separate reviewed
change. The calibration would be a least-squares fit of the daily pool drop on the token kinds,
with held-out days.

### 9.4 Delivery and view

- **Daily to `claude-cto`:** a new "Usage by activity" section in
  `lu_machinery/telemetry/process_report.py`. The existing 06:00 UTC host run already publishes
  that report to `claude-cto`, so no new timer and no new message are needed.
- **Monitor:** `GET /api/fleet/model-stats?view=activity&days=N`, through the existing route and
  its cache contract (`route_contracts.py`), and an "Activity" panel on the existing page
  `lu_machinery/api/dashboards/model-stats.html`. The routing page gets one status line:
  `ops_config` state, hash, active overrides with their expiries, and the headroom entries,
  served from
  `/api/state/routing-budget` under a new top-level `ops_config` key.

## 10. Implementation PRs

Every PR needs an exact-head cross-family APPROVE and a green CI Gate, and lands through the queue
(AC-05). Each test listed below names the defect class it can catch. Each PR deletes the
source it replaces in the same change.

| # | PR | Owned paths | Risk | Depends on |
| --- | --- | --- | --- | --- |
| 1a | Operating config store, CLI and pure evaluators, inert: no reader uses them yet | `lu_machinery/ops_config/` (new: `__init__.py`, `__main__.py`, `schema.py`, `store.py`, `cli.py`, `legacy.py`, `evaluate.py`, `seed.v1.json`); `lu_machinery/state_paths.py`; `lu_machinery/telemetry/emit.py` (`ops_config.fallback` event type); `docs/runbooks/operating-config.md` (new); `MANIFEST.in`; `lu_machinery/agent_deploy/release.v1.json`; `tests/ops_config/` (new); `tests/telemetry/` emit tests | high | none |
| 1b | Admission limits and scaler bounds read from the config; env channel deleted (AC-02) | `lu_machinery/orchestration/dispatch_admission.py`; `lu_machinery/dispatcher/host_admission.py`; `lu_machinery/config.py` (defaults comment); `docs/runbooks/admission-psi-shadow.md`; `docs/runbooks/operating-config.md`; the existing admission tests under `tests/dispatcher/` | critical | 1a installed |
| 2 | Activity classifier, attempt-keyed model-stats fields and backfill | `lu_machinery/telemetry/activity.py` (new); `lu_machinery/api/model_stats_rows.py`; `lu_machinery/config/model_catalog.yaml` (`lesson_content_paths` row for the monorepo); `MANIFEST.in`; `lu_machinery/agent_deploy/release.v1.json`; `tests/telemetry/` and `tests/api/` model-stats tests | medium | none |
| 3 | Routing overrides in resolver, dispatch and account choice; model-pause file reader retired (AC-03) | `lu_machinery/review/reviewer_resolver.py`; `lu_machinery/agent_runtime/model_pause.py`; `lu_machinery/dispatcher/headroom.py`; `lu_machinery/agent_runtime/target_admission.py`; `lu_machinery/dispatcher/pool_pace.py`; `lu_machinery/dispatcher/cli.py`; `lu_machinery/telemetry/emit.py` (`ops_config.override_applied` event type); `docs/runbooks/operating-config.md`; `MANIFEST.in`; `lu_machinery/agent_deploy/release.v1.json`; `tests/review/`, `tests/agent_runtime/`, `tests/dispatcher/` and `tests/telemetry/` tests of those modules | critical | 1a, 2 |
| 4 | Pacing inputs: plans and targets read from the config; drain-file reader retired | `lu_machinery/api/subscriptions.py`; `lu_machinery/config/pool_pace.yaml`; `lu_machinery/api/state_router.py` (`ops_config` status key); `docs/runbooks/operating-config.md`; `tests/api/` subscriptions and routing-budget tests | high | 1a |
| 5 | Usage report, daily section and Monitor panel (AC-04) | `lu_machinery/telemetry/process_report.py`; `lu_machinery/api/model_stats_router.py`; `lu_machinery/api/route_contracts.py`; `lu_machinery/api/dashboards/model-stats.html`; `lu_machinery/fleet/quota_history.py` (pool-id table); `docs/runbooks/model-stats.md`; `tests/telemetry/` and `tests/api/` tests of those modules | medium | 2, 3 |

**The evaluators ship in PR 1a.** `ops_config/evaluate.py` holds the pure functions that turn a
snapshot into decisions:

- `thresholds_from`, which gives the `Thresholds` that admission uses;
- override evaluation for an explicit activity label;
- the headroom policy in today's `model-pause.json` shape, for `policy_for_seat`;
- the pacing plans and targets.

PR 1a ships them inert. At cutover step 3, the installed release therefore holds both the legacy
readers and the exact evaluators that PRs 1b, 3 and 4 wire in. Those PRs wire the call sites and
delete the legacy readers, and they leave `evaluate.py` unchanged. A needed change to it ships in
its own release, installed before the cutover, so that the comparison runs against the code that
will decide.

**Release and cutover order.** This order keeps every decision governed either by the legacy
sources or by a verified snapshot that holds the same values. There is never a gap.

1. Install a release containing 1a. The CLI exists, and no reader uses it.
2. Land 1b, 3 and 4. They should ship in one release, so that one import covers every switched
   section. If they ship in separate releases, repeat steps 3 to 5 for each, for the sections
   it switches.
3. Before installing that release, seed the config from the live legacy sources:
   1. Run `import-legacy --out <copy>`. It reads the drain file that `--drain-file` names.
      Without the flag, it reads `CTO_CODEX_DRAIN_FILE` from the Monitor service's process
      environment, because the Monitor reads that file today
      (`docs/runbooks/claude-account-routing.md:34`). With neither, it reports that no drain
      file was found. Besides the copy, it writes a conflict report, and it exits non-zero
      while any conflict lacks a disposition. Headroom entries copy one for one and are never
      conflicts. Pauses that are already inert today (expired, or with a missing or invalid
      `until`) are listed and not copied. Conflicts are the legacy states the new schema cannot
      reproduce exactly:
      - a `DISPATCH_*` value in a running seat's environment that differs from the env file.
        The seats' environments are read from their processes on this host, the same user's
        `/proc/<pid>/environ`. A single host cap must replace per-seat values, so the CTO
        chooses one with `--resolve <name>=<value>`;
      - a model pause whose `until` is more than 14 days ahead. It needs `--resolve` with an
        earlier expiry, or it is dropped explicitly;
      - a model pause with no decision reference, which `decided_by` requires. The CTO supplies
        one with `--resolve`. Each copied pause gets an `id` derived from its pattern, and no
        `activities` field, so it covers every activity, as today;
      - a drain plan the new validation refuses.
   2. Compare effective values before activation. `import-legacy --compare <copy>` evaluates
      each switched reader both ways on the same inputs:
      - `load_thresholds()` from the legacy sources against `thresholds_from` on the copy;
      - `refusal_reason` from the legacy pause file against the override and headroom
        evaluation of the copy, for every catalog model and activity, on each seat, account
        kind, review flag and structural flag that `policy_for_seat` distinguishes;
      - `read_drain_plans()` against the copy's `pacing.plans`;
      - each pool's target from the packaged `pool_pace.yaml` (`read_pace_config`,
        `subscriptions.py:893`) against the copy's `pacing.pools`.

      It prints every difference, and only differences that carry a recorded disposition pass.
   3. Run `init --file <copy> --reason "<cutover reference>"` (or `apply --file <copy>
      --reason ...`), and confirm that `show` reports `active` with the invariant intact.
   4. Make no legacy edit between this step and step 4.
4. Install the release, then verify each reader: the admission receipt carries the snapshot
   hash; `resolve-reviewer` and an account choice carry it too.
   - Installing out of order fails visibly. The readers refuse with `ops_config_uninitialized`
     and name the command to run. They never run on packaged values.
5. Stop and roll back if a reader refuses, or a value differs from its legacy source.
   - A config fault is fixed with `apply` or `rollback`.
   - A code fault means reinstalling the previous release. That is safe because the legacy
     sources are still in place.
6. After one verified day, the infra lane retires the legacy sources: any deployment tooling
   that writes the admission environment names, the model pause file and the drain file.

**Test plans.** Each is a proposed test; review checks it. Existing tests that pin changed
behaviour are updated in the same PR.

- **PR 1a**
  - Validation refuses each invalid class with its typed code: unknown key, duplicate key, both
    `write_workers` forms, out-of-range values, wrong type, oversize, symlinked or mismatched
    snapshot, group-writable file, malformed headroom entry. Defect class: invalid config
    accepted.
  - A torn or hash-mismatched last audit row is skipped by every reader and truncated by the next
    writer. Defect class: an uncommitted change treated as committed.
  - An override whose `until` has passed leaves the snapshot valid. Its hash, other overrides
    and limits are unchanged. Defect class: expiry invalidates config.
  - The commit order holds under interruption:
    - a crash before the audit append leaves the old `active` and a reusable snapshot;
    - a crash after the append reports `pending_activation`, and the next writer rolls it
      forward;
    - a rollback to an existing hash reuses the verified file.

    Defect class: an unaudited active config.
  - `read()` returns `active`, `previous`, `unavailable` and `uninitialized` in their conditions.
    Packaged values are never used once the directory exists. Defect class: silent fallback.
  - `apply` refuses inside a dispatched task.
  - `python -m lu_machinery.ops_config show` runs from the installed wheel. Defect class: a
    missing entry point.
  - An `ops_config.fallback` event is emitted and read back with public-only fields.
  - `import-legacy` reproduces today's values from fixture legacy files, and
    `import-legacy --compare` reports no difference on them and reports each seeded
    difference. Defect class: migration drift.
- **PR 1b**
  - A changed snapshot changes the next `evaluate()` in the same process with no restart.
    Defect class: stale cache.
  - The process environment no longer overrides the config. Defect class: dual source.
  - With an uninitialized or unavailable config, admission refuses with the typed code.
  - New bounds produce the scaler's existing receipts (`current_limit` on read, `bounds_changed`
    on a sampled clamp). Defect class: bounds ignored.
  - Proof by running the change:
    1. in a temporary state root, call `host_admission.check` from a scratch script;
    2. `apply` a new `fixed` cap;
    3. call it again in the same process, and show that the limit and the receipt hash changed.
- **PR 2**
  - A table-driven test of every rule, with fixture records produced by the dispatcher's own
    record writer. It includes an orchestrator turn (`orchestrator` field,
    `mode: workspace-write`) and each `normalize_role` alias. Defect class: misclassified
    activity.
  - Normalized family spellings are handled.
  - The `pool` bucket is derived for every route and account, including `api:<agent>` and
    `unresolved`. Defect class: an attempt dropped from the denominator.
  - A refused run followed by reuse of its task id yields two attempt rows in
    `read_attempt_rows`, including when the first attempt's summary write failed and backfill
    must recover it from the superseded record. Defect class: attempt lost.
  - A row whose source record is pruned keeps its stored activity and is marked
    `activity_source: stored`.
  - An orchestrator turn with a research family classifies as `coordination` at admission and
    at settlement.
  - Backfill rewrites rows with an old `activity_rules_version`, and derives the same fields as
    the live recorder.
  - Proof: the full classifier's unknown share on the first full day, reported in the PR body.
- **PR 3**
  - The subset property in section 6.2. Defect class: an override widens eligibility.
  - A pause scoped to `code_review` leaves the same model eligible for `coding`. Defect class:
    scope leak.
  - At dispatch, a pause scoped to `coordination` refuses an orchestrator turn that also carries
    a research family, at `choose_account` and at `headroom.check_plan`, before the record
    exists. On the request path, a pause scoped to `code_review` refuses a request with
    `review_profile: code` in `resolve_and_admit`. Defect class: scope leak at admission.
  - `prefer` never crosses `fit_key`. Defect class: quality lowered by preference.
  - Account choice with the default paused picks the alternate under every `keep_default`
    reason. With all accounts paused it refuses. A paused pinned account is refused. Defect
    class: a pause bypassed on a fallback path.
  - An expired override is inert.
  - The trace, the refusal codes and an emitted `ops_config.override_applied` event carry the
    override id.
  - Headroom entries from the config give the same refusals as the same entries in today's
    file, for each seat, account kind, review flag and structural check. Unknown usage still
    refuses. Defect class: migration drift.
  - Proof: `closeout_cli resolve-reviewer` with the #2356 override returns the next seat, and
    without it returns Neon (a receipt pair).
- **PR 4**
  - Plans from the config produce the same `pool_status` as the same plans from today's file,
    on a recorded fixture. Defect class: migration drift.
  - An invalid plan refuses `apply`.
  - An omitted `deplete_within_hours` targets the reset. A value above `window_hours` refuses.
  - After `import-legacy`, the targets match today's. Defect class: target change at install.
- **PR 5**
  - Every attempt in a fixture day lands in exactly one activity and one pool bucket, and the
    shares sum to 100%. Defect class: a double or missing count.
  - The unknown share, the `api:*` and `unresolved` buckets, and the residual are always
    present.
  - The report renders with zero rows.
  - Proof: the report for 2026-12-08, set against this document's census.

## 11. Residuals and owners

| Id | Residual | Owner |
| --- | --- | --- |
| R1 | Direct attribution of launcher seat sessions (CTO, drivers) to `coordination`. Today they appear only in the pool residual. Needs a seat usage source, for example per-session usage from the seat transcripts. | claude-cto (new card if wanted) |
| R2 | Retire the legacy sources at cutover step 6: deployment tooling that writes the admission environment names, the model pause file and the drain file. Once 1b is installed, stale `DISPATCH_*` values in a seat's environment are ignored. | infra lane, via claude-cto |
| R3 | Content globs for the learn-ukrainian monorepo live in the machinery catalog (`lesson_content_paths`), as kube-dojo's already do. Charter rule 3 prefers product-declared paths. When the credits surface map (#2328) lands, the classifier and the resolver both read that map and the catalog row is deleted. | claude-cto |
| R4 | KubeDojo site-code reviews counted as `writing_review` (section 8.4), measured by PR 5. | PR 5 worker |

## 12. Decisions needed

| Id | Decision | Recommendation |
| --- | --- | --- |
| D1 | Keep `deplete_within_hours: 84` for the Claude pools, or target the reset? | Operator call. The design supports both with one `apply`. |
| D2 | Drop process-environment precedence for admission thresholds (a reversal of today's documented precedence). | Drop it. It is the root cause of the per-seat cap drift. |
| D3 | When an installed host has no verified snapshot: refuse new dispatch and review decisions (this design), or run on packaged defaults? | Refuse, with a typed reason. Defaults would silently drop installed pauses and lowered caps (charter rule 7). Running workers continue, and the repair (`rollback`, `apply`, `recover`) needs no dispatch. |
| D4 | Fold `model-pause.json` and the drain file into the config, deleting both readers. | Fold. Two fewer sources, and it fixes the model-pause fail-open. |

New process or policy among these needs approval under rules core P6; claude-cto routes it.

## 13. Design charter

| Rule | How this design meets it |
| --- | --- |
| 1. Settings, not constants | Operating limits move from constants and env channels into one host-side config. Code keeps only documented defaults. No host path is named: the location derives from the state root. |
| 2. Tests own their data | Tests point `LU_OPS_CONFIG_DIR` at `tmp_path` and pass fixtures. Nothing reads the live config. |
| 3. Clean boundaries | Product content globs stay declared data, never code. R3 records the remaining catalog row. |
| 4. Runs on a clean machine | A fresh host runs `init` with the packaged seed, and the clean-machine drill does the same. Before that, readers refuse with a typed reason that names the command. The package declares no new dependency (JSON plus `json_depth`). |
| 5. A failing test is blocking evidence | No sleeps or retries. Readers are synchronous. |
| 6. Delete before adding | Five sources and #2357's env channel collapse into one file, and each PR deletes its predecessor reader. |
| 7. Fail closed and say why | `apply` refuses with typed codes. A fallback uses only a verified, committed snapshot, and is stated in the receipt and on the Monitor. With no verified snapshot, decisions refuse instead of using packaged values. Unknown or stale usage still refuses under a headroom entry. No override can widen eligibility. |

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
   copy and installs it atomically as the active snapshot. It keeps every installed version and
   appends one audit row. Admission, the reviewer resolver, the account chooser and the Monitor
   read the active snapshot at every decision. Nothing caches it, so a change applies to the next
   decision with no restart.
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

   No action adds eligibility, and every override must expire. Each applied override is written
   into the decision's existing receipt.
4. **Classify activity with one pure function over fields that already exist.** The inputs are:
   - mode;
   - review typing and review profile;
   - research task family and role;
   - owned paths;
   - the repository's registry role and its declared content paths.

   The census in section 8.3 puts the unknown share at 7.1% of tasks over five days, all of it in
   the learn-ukrainian monorepo. It also found that orchestrator coordination seats do not appear
   in the task store at all.
5. **Report measured quantities only.** For each pool, activity and day the report shows tasks,
   worker-hours and token counts, and next to them the pool's measured drop. It does not allocate
   a pool percentage by priced tokens, because subscription quotas publish no token rate
   (section 9.3). The report is a new section of the existing daily process report and a panel on
   the existing model-stats page.

### 1.1 Simplest option first

| Option | Verdict | Evidence |
| --- | --- | --- |
| S0. Change nothing: edit the admission env file, the model pause file and the drain file. | Fails | The process environment wins over the env file (`dispatch_admission.py:1012-1023`). The private deployment role exports the same names into every seat's session environment, so editing the file changes nothing for a running seat, and a value exported for one seat beats the file (the card's one-seat raise to 13 while the file said 10). An invalid model pause file means "no pauses" (`model_pause.py:229-234`, docstring "a missing or invalid policy file means no pauses"), so a typo silently lifts every pause, against charter rule 7. Pauses match model patterns only, with no activity scope, so #2356 could not pause Neon reviews without also pausing Neon coding and had to edit the catalog. None of the three files is audited. |
| S1. Read one file directly at decision time, with an in-memory last-good copy. | Fails | Admission runs in short-lived dispatcher processes, so an in-memory last-good copy does not survive between decisions. Every reader that saw a new hash would have to write the audit row and the last-good copy, which gives several writers and no record of who changed what. |
| **S2 (chosen). One `apply` writer installs validated snapshots; readers read the active snapshot.** | Chosen | One writer, one validation path and one audit row per change. Readers stay simple: open, check, parse. A rejected change never becomes active, so the last good values stay in force. The `kubectl apply` and Envoy runtime models (section 2) work the same way. |
| S3. A service with an API, or a feature-flag product. | Rejected | It adds a daemon and its availability becomes a dispatch dependency, for a single-host fleet with one editor. |

## 2. Established practice adopted

| Source | What this design adopts |
| --- | --- |
| Kubernetes Horizontal Pod Autoscaler (<https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/>) | The scaler acts only inside operator bounds: a configured minimum and maximum. The bounds are configuration and the controller owns the current value. Scale-down is stabilized (default window 300 seconds) and scaling policies limit the rate of change. Here, `floor`, `ceiling` and `cadence_s` come from the operating config, and the #2355 scaler keeps its own state. A new bound clamps the current value at the next decision. |
| RFC 5681 §3.1, TCP congestion control, updated by RFC 9438 (<https://www.rfc-editor.org/rfc/rfc5681>) | The #2355 rule, halve on pressure and add one after headroom, is additive increase and multiplicative decrease. The design keeps it and configures only its bounds and cadence. |
| OpenFeature flag evaluation and resolution reasons (<https://openfeature.dev/specification/sections/flag-evaluation>, <https://openfeature.dev/specification/types>) | Every evaluation returns a value together with a reason, and an abnormal evaluation returns the default with an error reason. Here, each decision records `ops_config.state` (`active`, `previous`, `defaults`) and the snapshot hash, so a fallback is always visible in the receipt. |
| Envoy runtime (<https://www.envoyproxy.io/docs/envoy/latest/configuration/operations/runtime>) | "The runtime directory should be immutable and symlink changes should be used to orchestrate updates." Envoy reloads on an atomic swap without a restart. Here, `apply` writes an immutable, content-addressed snapshot and swaps the `active` pointer atomically. |
| Feature toggles, "Ops toggles" and "Managing the carrying cost" (<https://martinfowler.com/articles/feature-toggles.html>) | Operational toggles control system behaviour, and long-lived toggles carry a cost, so limit the inventory and give toggles expiry dates. Here, every override has a mandatory `until` no more than 14 days ahead, and expired entries are inert. |
| Google SRE Workbook, ch. 14 "Configuration Design and Best Practices" (<https://sre.google/workbook/configuration-design/>) | Validate configuration semantically "to the maximum extent possible" before it applies. Here, `apply` runs the full schema, range and cross-field validation before install, with typed refusals. |
| Kubernetes auditing (<https://kubernetes.io/docs/tasks/debug/debug-cluster/audit/>) | Audit is a chronological record of who did what and when. Here, each `apply` appends actor, time, reason, previous and new hash, and changed keys. |
| FinOps Foundation, Allocation capability (<https://www.finops.org/framework/capabilities/allocation/>) and AWS cost allocation tags (<https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/cost-alloc-tags.html>) | Allocate by consistent metadata, keep a shared-cost strategy, and "surface the percentage of cost that cannot be categorized". Untagged resources still appear in the report. Here, the activity label is the allocation tag and is derived, never typed by hand. The `unknown` activity and the unattributed pool residual are always shown with their share. |

## 3. What exists today (measured on origin/main 219e54af6)

| Area | Fact |
| --- | --- |
| Admission limits | Defaults are constants in `lu_machinery/config.py:13-142`. `dispatch_admission.load_thresholds` (`:1012`) merges the env file (`$XDG_CONFIG_HOME/learn-ukrainian/dispatch-admission.env`, `:977`) under the process environment. It re-reads both on every call with no cache. An invalid value raises `ValueError` and the dispatch fails closed. There is no last-good copy and no audit. `evaluate()` (`:3430`) applies the write cap at `:3543`. `host_admission.reserve` re-runs it under the admission lock with the limits already read (`host_admission.py:935-943`). |
| #2355 scaler | PR #2357 (open, head `37fd31d9e`) adds `DISPATCH_WRITE_SCALER_FLOOR`, `_CEILING` and `_CADENCE_S` to the same env channel, plus a `WriteScalerConfig` on `Thresholds`. The scaler is off whenever `DISPATCH_MAX_LIVE_WRITE_WORKERS` is set. Its pressure signals are host-only: load, memory, the memory pool, disk and CPU PSI. |
| Model pauses | `model_pause.py` reads `model-pause.json` (`LU_MODEL_PAUSE_FILE`). Pauses are fnmatch on model ids with an `until` field; headroom stops are keyed on lane usage. Readers: resolver `_hard_exclusion_reason` (`reviewer_resolver.py:1188`), dispatch v2 `headroom.check_plan` (`headroom.py:15`) and `target_admission._refuse_paused` (`:574`). An invalid file means no pauses. |
| Role policy | `model-roles.json` holds bans and trials. It fails closed when malformed (`model_pause.py:93-104`). It is not an operating toggle: entries carry decision references and review dates (section 4.6). |
| Drain plans | `subscriptions.read_drain_plans` reads the file named by `CTO_CODEX_DRAIN_FILE` (`subscriptions.py:679`). A plan is per pool: `deadline`, `after`, `conserve`, `cto_reserve_pct`, bound to `window_resets_at`. An invalid entry marks that pool's plan invalid. |
| Pool pace | `pool_pace.yaml` holds the provider facts (`reset_model`, `window_hours`, `route`) and one operating choice, `deplete_within_hours: 84` for `claude:a` and `claude:b` (an operator order of 2026-12-05). The verdicts come from `subscriptions.pool_status` (`:1151-1285`): `target_verdict` is `behind`, `on_target`, `exhausted` or `unknown`. The served view adds `extra_workers` (`state_router.py:950-961`). `dispatcher/pool_pace.choose` (`:83`) runs unpinned work on the account furthest behind pace and takes a `refusal(label)` callback. |
| Reviewer resolver | The catalog is loaded once at import (`reviewer_resolver.py:613`, `model_catalog.py:1097`, `lru_cache`), so an override cannot live in catalog data. The rotation is `selection_score=(recent review count, rung, index)` (`:2185`). Fit is `fit_key` (`:2207`). The receipt carries a per-candidate trace with `status` and `reason` (`closeout_cli.py:687-706`). |
| Usage records | The model-stats rows (`batch_state/model-stats/rows.jsonl`, `model-stats-row.v1`, one row per settled task) carry harness, model, `role` (`write` or `review`), `class` (research family, or review `profile/risk`), repo, tokens (fresh input, cached input, output), `allowance.pool` and duration. Telemetry `task.settled` carries `mode`. There are four pool vocabularies: `subscriptions.POOL_IDS`, the allowance pools, the quota-history slots and the runtime routing pools. |
| Daily delivery | A host timer runs `lu_machinery.telemetry.process_report` at 06:00 UTC and publishes it to `claude-cto` (`docs/runbooks/agent-telemetry.md:227-229`). |

## 4. The operating config

### 4.1 Home, format and writer

- **Home:** `<state root>/batch_state/ops-config/`, next to the other machinery state
  (`lu_machinery/state_paths.py`). It holds:
  - `snapshots/<sha256>.json`: immutable installed versions, mode 0600, named by the SHA-256 of
    their bytes;
  - `active`: a symbolic link to one snapshot, swapped with `rename(2)`;
  - `audit.jsonl`: append-only, one row per `apply`;
  - `apply.lock`: the `flock` that serializes writers.

  This directory is outside every Git checkout and every release, so a change needs neither.
  `LU_OPS_CONFIG_DIR` names another directory; tests use it.
- **Format:** JSON parsed by `json_depth.loads`, with duplicate keys rejected and non-finite
  numbers rejected. These are the same rules as the drain-plan and profile readers. JSON has no
  comments, so every override carries a `reason` field instead. A structured field is better than
  a comment here because the audit and the Monitor can show it.
- **Writer:** `python -m lu_machinery.ops_config apply --file <copy> --reason <text> [--dry-run]`.
  1. It refuses to run inside a dispatched task (`ops_config_refused: dispatched_worker`, from
     the dispatch task-id environment). Operating decisions belong to the CTO and the operator
     (rules core P6). The fleet's model is cooperative: one OS user, so an accident is prevented
     and a deliberate act is attributed, not blocked.
  2. It validates (section 4.3) and prints the changed keys and the overrides that become active.
  3. Under `apply.lock`, it writes the snapshot with `O_EXCL`, fsyncs it, swaps `active`, and
     appends the audit row. A second `apply` waits for the lock and records the first one's hash
     as its `previous_sha256`.
  4. `--dry-run` stops after step 2.

  `show` prints the active snapshot, its hash and its state. `history` lists the audit rows.
  `rollback --to <sha256> --reason <text>` re-applies a previous snapshot through the same path.
- **Who edits:** the CTO. That is the card's outcome, approved by the operator on 2026-12-09.
  New policy still needs approval under rules core P6; the config holds the values that policy
  leaves to the CTO.

### 4.2 Schema (`operating-config.v1`)

```json
{
  "schema": "operating-config.v1",
  "admission": {
    "write_workers": {"scaled": {"floor": 4, "ceiling": 13, "cadence_s": 300}},
    "max_live_orchestrators": 2,
    "max_children_per_turn": 4,
    "max_live_per_meter": 8,
    "max_live_per_meter_unknown": 2,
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
  "overrides": [
    {"id": "neon-review-pause", "action": "pause",
     "target": {"model": "gemini-4-neon*"}, "activities": ["code_review"],
     "until": "2026-12-12T21:51:00Z", "reason": "agy:gemini runs out before reset",
     "decided_by": "agentic-machinery/machinery#2356"}
  ]
}
```

- **`admission`** has one key per threshold that `load_thresholds` reads today, named after
  today's environment names in snake case.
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
- **`overrides`** are described in section 6.
- **Pool ids** are `subscriptions.POOL_IDS` values: `claude:a`, `claude:b`, `codex:a`, `codex:b`,
  `agy:gemini`, `agy:claude_gpt` and `grok`.

There is deliberately **no per-seat limit**. Admission protects one shared host. A limit raised for
one seat's dispatches lets two seats see different caps on the same memory and CPU. That
inconsistency is what this card found, so the schema cannot express it.

### 4.3 Validation (all at `apply`; the same checks at every read)

Each check fails with a typed reason (`ops_config_invalid:<code>:<json path>`):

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
  - `target` has exactly one kind (section 6.1) and its value resolves: a pattern must match at
    least one catalog model, and a seat, route or pool must exist in the catalog or `POOL_IDS`;
  - `activities` is a non-empty subset of the vocabulary in section 8.1, or the field is absent,
    which means all activities;
  - `until` is an explicit-UTC ISO time, later than now at apply, and at most 14 days ahead;
  - `when` is optional and only on `pause`: `{"pool": <POOL_IDS value>, "used_pct_at_least": 0..100}`
    (the migrated headroom stop, section 4.6);
  - `reason` and `decided_by` are non-empty, and `decided_by` is an issue or decision reference.
- Cross-field warning, not a refusal: the `apply` output names every review ladder risk and
  every catalog role a pause leaves with no unpaused route. The resolver and admission then fail
  closed with the override id, which is the intended effect of an emergency pause.

### 4.4 Reading at decision time, fallback and alerting

`ops_config.read()` returns `OpsConfig(values, sha256, state, reason)`. It runs on every call, with
no cache: one `readlink`, one open, one hash and a parse of at most 64 KiB. That is the same order
of cost as today's per-decision env-file read.

| Condition | `state` | Values used | Alert |
| --- | --- | --- | --- |
| `active` resolves to a snapshot that passes validation | `active` | active | none |
| `active` is missing, unreadable or invalid (corruption or a hand edit of a snapshot) | `previous` | the first snapshot that validates, walking the audit rows newest first | telemetry `ops_config.fallback` (unique per hash per hour) and Monitor status `degraded` |
| no snapshot validates, or the directory does not exist (a fresh host) | `defaults` | `config.py` defaults; no overrides; packaged pace targets; no plans | the same event, plus Monitor status `defaults` |

- **Fail closed, and say why** (charter rule 7). Every fallback is reported in the decision
  receipt: `ops_config: {sha256, state, reason}`. Nothing falls back silently.
  - The defaults are the conservative packaged values. For example, the write cap is 2, below any
    configured value.
  - The `defaults` row drops overrides, which are narrowing, so losing them widens selection back
    to the catalog. That widening is bounded by the catalog and policy. It is always visible as
    `state: defaults`, and it happens only when every installed snapshot is unreadable. `apply`
    keeps all snapshots, so that needs storage loss.
  - The alternative is to refuse all dispatch and review while the config is unreadable. That
    turns a storage fault into a fleet stop, and the CTO's repair does not need a dispatch.
    Recorded as a decision (section 12, D3).
- **Expiry is evaluated at read time.** An expired override is inert. The `show` output and the
  Monitor list overrides that expire within 24 hours. `apply` drops expired overrides from the
  installed snapshot and reports them, so the inventory does not grow.
- **Consistency within a decision:** the admission check and its locked reserve use the same
  `OpsConfig`, as they share `Thresholds` today. The decision record carries its hash.

### 4.5 Audit record

`audit.jsonl` holds one row per apply or rollback, schema `ops-config-audit.v1`:

- `at`, `actor` (the seat identity the launcher exports, or `operator` when none is set);
- `action` (`apply` or `rollback`), `previous_sha256`, `sha256`;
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
| Admission env file and `DISPATCH_*` threshold variables in the process environment | Replaced by `admission`. `load_thresholds` stops reading the environment and the env file for these names. Tests pass `Thresholds` directly or point `LU_OPS_CONFIG_DIR` at a temporary directory. The private deployment role that writes the env file and the session environment is retired at cutover (section 10, step 6). |
| #2357 scaler env variables | Replaced by `admission.write_workers.scaled`. |
| `model-pause.json` `pauses` | Replaced by `overrides` with `action: pause`. |
| `model-pause.json` `headroom` | Replaced by `overrides` with `action: pause` and `when: {"pool": <id>, "used_pct_at_least": n}`. The existing rule that unknown or stale usage refuses carries over unchanged. |
| `CTO_CODEX_DRAIN_FILE` | Replaced by `pacing.plans`. |
| `pool_pace.yaml` `deplete_within_hours` | Moves to `pacing.pools`; the provider facts stay packaged. |
| `model-roles.json` (bans and trials) | **Stays.** It is role policy with decision references and review dates under designated approval, not an operating toggle. Folding it in would let an operating edit change policy. |
| Placement settings, `budget_pools.json` (shadow selector) | Out of scope. |

## 5. Load limits and the #2355 scaler

- `load_thresholds()` becomes `thresholds_from(ops_config.read())`. Every key keeps its current
  meaning, range and default.
- The scaler from #2357 keeps its algorithm and its state file, and reads only its bounds from
  `admission.write_workers.scaled`. On each decision under the admission lock:
  - the limit in effect is `clamp(state.limit, floor, ceiling)`, so a lowered ceiling applies at
    the next decision, as HPA applies a lowered maximum;
  - a raised floor applies the same way;
  - the clamp is recorded as `last_change.cause: "bounds"` in the scaler's existing receipt;
  - `cadence_s` is read on each decision, so a new cadence governs the next step.
- **The scaler responds to host pressure only, and pacing does not drive it.** Pool pace decides
  *which* pool work runs on (section 7), not how many workers the host runs. A pool behind its
  target is a reason to steer work to it. If the host has headroom, the scaler already grows to
  `ceiling`. Coupling the host cap to pace would turn a slow pool into idle CPU, or a fast pool
  into a held host, and owner order #1936 forbids holding a pool that has headroom however fast it
  burns (`subscriptions.py:603`).
- Order: #2357 lands first with its env variables (it is in flight). PR 1 here switches its source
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
  - In account choice it runs as the `refusal(label)` callback of `pool_pace.choose`: a paused
    pool's account is not chosen for unpinned work.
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
- Telemetry: `ops_config.override_applied {override_id, sha256, decision: resolver|admission|account, task_id, outcome}`,
  through `telemetry.emit.append_event`. The daily report counts these events per override.

## 7. Pacing

- **The pacing target is to use each pool up close to its reset.** Today's pace data already
  measures this:
  - `target_verdict` is `behind` when more than 5% is projected unspent at the target
    (`subscriptions.py:620`) and `exhausted` at the cap;
  - `pace_reason` `runs_out_before_target` flags a pool burning ahead of the target.

  The operating config changes no verdict logic. It owns the two operating inputs: the per-pool
  target (`pacing.pools`) and the plans (`pacing.plans`).
- **Steering, not holding.** Pace acts through routing:
  - unpinned dispatches already go to the account furthest behind (`pool_pace.choose`);
  - a pool that runs out early is handled by a `pause` or `prefer` override for the activities
    that spend it. The usage report shows those activities. #2356 was exactly this case;
  - automatic holds stay off, per #1936.
- **Decision for the operator (section 12, D1):** `claude:a` and `claude:b` are set to deplete
  within 84 hours of a 168-hour window, by the order of 2026-12-05. This means they run out half
  way by design. That fits "used up close to its reset" only if the 84-hour target exists to catch
  provider early resets (#1936). If the target is the reset itself, drop the two
  `deplete_within_hours` entries in the first `apply` after PR 4. The design makes this a
  one-line operating change either way.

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

1. `R-orch`: `mode == "orchestrator"` → `coordination`.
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
4. `R-role`: `research_role`, normalized by `model_pause.normalize_role`:
   - `review` (untyped) → as in `R-review`;
   - `writer` → `writing`;
   - `implementation` in a write mode → `R-paths`, then `coding`;
   - `advisory` or `recon` → `other`;
   - `driver` → `coordination`.
5. `R-paths`: write mode with `owned_paths`, matched against the repository's declared content
   globs (`review_scheduler.lesson_content_paths`):
   - all paths inside → `writing`;
   - none inside → `coding`;
   - mixed → `unknown`.
6. `R-repo`: the repository declares no content paths and its role is not `public-content`
   (machinery, infra, labs, hramatka) → `coding` in a write mode, `other` read-only.
   A `public-content` repository → `writing` in a write mode, `writing_review` read-only. Read-only
   non-review work there is a check round in the KubeDojo pipeline.
7. Otherwise → `unknown`.

The same function runs at admission, where it gives the activity that override scopes match, and
in the resolver. The resolver builds a review-shaped record from its inputs: repository, review
profile and language lane.

### 8.3 Census and the expected unknown share

The census was measured on this host on 2026-12-09 at about 07:35Z, over the settled tasks that started a
provider. The data joins telemetry `task.settled` events (for `mode`) with the model-stats rows (for
role, class, repo and tokens). It covers 2026-12-04 to 2026-12-08, 4,055 tasks. The days before that
lack `provider_started_at`.

It applied rules `R-orch`, `R-review`, `R-family` and `R-repo` only. The model-stats rows do not
carry `research_role` or `owned_paths`, and this task may not read other tasks' records. `R-role`
and `R-paths` can only move tasks out of `unknown`, so the figures are an upper bound on it.

| Activity | Tasks | Share | Worker-hours | Share | Output tokens share |
| --- | ---: | ---: | ---: | ---: | ---: |
| writing_review | 2,182 | 53.8% | 220.1 | 15.0% | 44.7% |
| code_review | 745 | 18.4% | 71.7 | 4.9% | 10.2% |
| writing | 465 | 11.5% | 648.4 | 44.2% | 24.7% |
| **unknown** | **289** | **7.1%** | **218.1** | **14.9%** | **6.7%** |
| coding | 239 | 5.9% | 295.8 | 20.2% | 11.7% |
| other | 135 | 3.3% | 11.5 | 0.8% | 2.0% |
| coordination | 0 | 0% | 0 | 0% | 0% |

Per day, the unknown share of tasks was 11.1%, 5.8%, 14.1%, 6.2% and 3.7%. **Every unknown task is
in the learn-ukrainian monorepo** (`public`). It has no `lesson_content_paths` entry, and most of
its writes have no research family. Expected after PR 2 adds the monorepo's content globs and
`R-paths`: below 5% of tasks. PR 2 measures the actual figure on the first full day.

Without `R-repo`, field-only rules left 58.4% unknown. Almost all of that was KubeDojo pipeline
rounds (task ids `turn-kd-*`), which carry no family. `R-repo` is what makes the classification
usable.

### 8.4 Known limits (stated, not hidden)

- **Coordination is outside the task store.** No task in the census ran in `orchestrator` mode.
  The CTO and lane drivers run as launcher seats, and their usage appears in no task record. The
  report therefore shows coordination from orchestrator tasks plus the **unattributed pool
  residual**: the pool's measured drop that no task's allowance window covers. The residual
  includes the seats. Attributing seat sessions directly is residual R1 (section 11).
- **KubeDojo site-code reviews count as `writing_review`** under `R-review`, because KubeDojo
  reviews use the `code` profile for page PRs too. Bound: it affects only kube-dojo PRs outside the
  content globs. PR 5 counts them from the reviewed PR's paths, recorded by the verdict recorder,
  and reports the count; above 2% of kube-dojo reviews, that PR switches `R-review` to paths for
  kube-dojo.
- **Family spellings drift** (`code-review` and `code_review`; `source_verification` and
  `source-verification`). `R-family` normalizes them, and the daily report lists unmapped families
  so the table is extended by reviewed PRs, never by guesswork.

## 9. Usage report

### 9.1 Unit and sources

- The unit is one settled task attempt (`task_id`, `run_nonce`). Reviews and bound formal review
  attempts are dispatched tasks with their own records (`review-loop`, `dispatcher/review_attempt.py`),
  so one source covers dispatches and review attempts.
- The model-stats recorder (`model_stats_rows.record_settled`, its one writer) adds three derived
  fields when it writes a row: `activity`, `activity_rule` and `pool`. `pool` is the canonical
  `POOL_IDS` value from `subscription_meter(agent, model, account)`. The recorder already holds
  the full task record at that point, and task records are pruned later, so deriving there keeps
  the report independent of record retention. The existing `backfill` path fills old rows. These
  are derived fields, never inputs: changing a rule re-derives them.
- The pool's measured drop per day comes from the hourly pool readings (`fleet/quota_history.py`),
  mapped to `POOL_IDS` by one table. That table also retires the allowance-pool and slot spellings
  in readers. The four vocabularies in section 3 shrink to one in the report.

### 9.2 Contents

For each UTC day, each pool and each activity:

- `tasks`, `worker_hours`, `tokens{fresh_input, cached_input, output}`;
- `usage_unknown_tasks`: tasks whose provider reported no usage;
- the share of the pool's tasks, worker-hours and each token kind.

For each pool and day:

- `measured_drop_pct_points`, or `null` across a reset;
- `unattributed_drop_pct_points`: the measured drop during hours in which no dispatched task ran
  on that pool. It is a lower bound on seat use (section 8.4), because seats also spend during
  busy hours;
- `unknown_activity_share`;
- the top 5 unmapped families.

For each active override: its id, expiry and how many decisions it changed.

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
  `ops_config` state, hash and active overrides with their expiries, served from
  `/api/state/routing-budget` under a new top-level `ops_config` key.

## 10. Implementation PRs

Every PR needs an exact-head cross-family APPROVE and a green CI Gate, and lands through the queue
(AC-05). Under the rules, every new test listed below needs the CTO's approval of that specific
test before it is added. Each listed test names the defect class it can catch. Each PR deletes the
source it replaces in the same change.

| # | PR | Owned paths | Risk | Depends on |
| --- | --- | --- | --- | --- |
| 1 | Operating config core plus admission limits and scaler bounds (AC-02) | `lu_machinery/ops_config/` (new: `__init__.py`, `schema.py`, `store.py`, `cli.py`); `lu_machinery/orchestration/dispatch_admission.py`; `lu_machinery/dispatcher/host_admission.py`; `lu_machinery/config.py` (defaults comment); `lu_machinery/state_paths.py`; `docs/runbooks/operating-config.md` (new); `docs/runbooks/admission-psi-shadow.md`; `MANIFEST.in`; `lu_machinery/agent_deploy/release.v1.json`; `tests/ops_config/` (new) and the existing admission tests under `tests/dispatcher/` | critical | #2357 merged |
| 2 | Activity classifier and model-stats derived fields | `lu_machinery/telemetry/activity.py` (new); `lu_machinery/api/model_stats_rows.py`; `lu_machinery/config/model_catalog.yaml` (`lesson_content_paths` row for the monorepo); `MANIFEST.in`; `lu_machinery/agent_deploy/release.v1.json`; `tests/telemetry/` and `tests/api/` model-stats tests | medium | none |
| 3 | Routing overrides in resolver, dispatch and account choice; model-pause file retired (AC-03) | `lu_machinery/ops_config/overrides.py` (new); `lu_machinery/review/reviewer_resolver.py`; `lu_machinery/agent_runtime/model_pause.py`; `lu_machinery/dispatcher/headroom.py`; `lu_machinery/agent_runtime/target_admission.py`; `lu_machinery/dispatcher/pool_pace.py`; `lu_machinery/dispatcher/cli.py`; `docs/runbooks/operating-config.md`; `tests/review/`, `tests/agent_runtime/` and `tests/dispatcher/` tests of those modules | critical | 1, 2 |
| 4 | Pacing inputs: plans and targets move into the config; drain file retired | `lu_machinery/api/subscriptions.py`; `lu_machinery/config/pool_pace.yaml`; `lu_machinery/api/state_router.py` (`ops_config` status key); `docs/runbooks/operating-config.md`; `tests/api/` subscriptions and routing-budget tests | high | 1 |
| 5 | Usage report, daily section and Monitor panel (AC-04) | `lu_machinery/telemetry/process_report.py`; `lu_machinery/api/model_stats_router.py`; `lu_machinery/api/route_contracts.py`; `lu_machinery/api/dashboards/model-stats.html`; `lu_machinery/fleet/quota_history.py` (pool-id table); `docs/runbooks/model-stats.md`; `tests/telemetry/` and `tests/api/` tests of those modules | medium | 2 |
| 6 | Cutover (host, not a PR here): `apply` today's values; retire the private deployment role's admission env outputs, the model pause file and the drain file; verify | private deployment repository and host state | operator or infra lane | 1, 3, 4 installed |

**Test plans** (each a proposed test, pending CTO approval; existing tests that pin changed
behaviour are updated in the same PR):

- **PR 1**
  - Validation refuses each invalid class with its typed code: unknown key, duplicate key, both
    `write_workers` forms, out-of-range values, wrong type, oversize, symlink, group-writable.
    Defect class: invalid config accepted.
  - `read()` falls back `active` → `previous` → `defaults`, and the receipt states which.
    Defect class: silent fallback.
  - A changed snapshot changes the next `evaluate()` in the same process with no restart.
    Defect class: stale cache.
  - The process environment no longer overrides the config. Defect class: dual source.
  - A lowered ceiling clamps the scaler state at the next decision. Defect class: bounds ignored.
  - `apply` refuses inside a dispatched task.
  - Proof by running the change: in a temporary state root, call the admission entry point
    (`host_admission.check`) from a scratch script, `apply` a new `fixed` cap, call it again in the
    same process, and show the limit and the receipt hash change.
- **PR 2**
  - A table-driven test of every rule, with one fixture record per rule id.
    Defect class: misclassified activity.
  - Normalized family spellings.
  - `pool` derivation for every route and account. Defect class: pool vocabulary drift.
  - Backfill derives the same fields as the live recorder.
  - Census proof: the first full day's unknown share, reported in the PR.
- **PR 3**
  - The subset property in section 6.2. Defect class: an override widens eligibility.
  - A pause scoped to `code_review` leaves the same model eligible for `coding`.
    Defect class: scope leak.
  - `prefer` never crosses `fit_key`. Defect class: quality lowered by preference.
  - An expired override is inert.
  - The trace and refusal codes carry the override id.
  - A migrated headroom entry with unknown usage still refuses.
  - Proof: `closeout_cli resolve-reviewer` with the #2356 override returns the next seat, and
    without it returns Neon (receipt pair).
- **PR 4**
  - Plans from the config produce the same `pool_status` as the same plans from today's file,
    using a recorded fixture. Defect class: migration drift.
  - An invalid plan refuses `apply`.
  - Without `pacing.pools`, the packaged target holds.
- **PR 5**
  - Every task in a fixture day lands in exactly one activity and one pool, and the shares sum to
    100%. Defect class: double or missing count.
  - The unknown share and the residual are always present.
  - The report renders with zero rows.
  - Proof: the report for 2026-12-08 against this document's census.

## 11. Residuals and owners

| Id | Residual | Owner |
| --- | --- | --- |
| R1 | Direct attribution of launcher seat sessions (CTO, drivers) to `coordination`. Today they appear only in the pool residual. Needs a seat usage source, for example per-session usage from the seat transcripts. | claude-cto (new card if wanted) |
| R2 | Retire the private deployment role's admission env outputs at cutover (PR 6). Until then, stale `DISPATCH_*` values in seats' environments are ignored once PR 1 is installed. | infra lane, via claude-cto |
| R3 | Content globs for the learn-ukrainian monorepo live in the machinery catalog (`lesson_content_paths`), as kube-dojo's already do. Charter rule 3 prefers product-declared paths. When the credits surface map (#2328) lands, the classifier and the resolver both read that map and the catalog row is deleted. | claude-cto |
| R4 | KubeDojo site-code reviews counted as `writing_review` (section 8.4), measured by PR 5. | PR 5 worker |

## 12. Decisions needed

| Id | Decision | Recommendation |
| --- | --- | --- |
| D1 | Keep `deplete_within_hours: 84` for the Claude pools, or target the reset? | Operator call. The design supports both with one `apply`. |
| D2 | Drop process-environment precedence for admission thresholds (a reversal of today's documented precedence). | Drop it. It is the root cause of the per-seat cap drift. |
| D3 | When no snapshot is readable: packaged defaults (this design), or refuse all dispatch? | Defaults. They are conservative, visible and bounded by the catalog, and refusing all dispatch would turn a storage fault into a fleet stop. |
| D4 | Fold `model-pause.json` and the drain file into the config, deleting both readers. | Fold. Two fewer sources, and it fixes the model-pause fail-open. |

New process or policy among these needs approval under rules core P6; claude-cto routes it.

## 13. Design charter

| Rule | How this design meets it |
| --- | --- |
| 1. Settings, not constants | Operating limits move from constants and env channels into one host-side config. Code keeps only documented defaults. No host path is named: the location derives from the state root. |
| 2. Tests own their data | Tests point `LU_OPS_CONFIG_DIR` at `tmp_path` and pass fixtures. Nothing reads the live config. |
| 3. Clean boundaries | Product content globs stay declared data, never code. R3 records the remaining catalog row. |
| 4. Runs on a clean machine | A fresh host has no snapshot and runs on visible packaged defaults. The package declares no new dependency (JSON plus `json_depth`). |
| 5. A failing test is blocking evidence | No sleeps or retries. Readers are synchronous. |
| 6. Delete before adding | Five sources and #2357's env channel collapse into one file, and each PR deletes its predecessor reader. |
| 7. Fail closed and say why | Typed refusals at `apply`. Every fallback is stated in the receipt and the Monitor. Unknown or stale usage still refuses under a migrated headroom pause. No override can widen eligibility. |

# Dispatch placement settings

With `LU_PLACEMENT_SETTINGS` unset, the dispatcher reads `placement.json` from the state
root in the host binding. Without a host binding, it uses the state root configured by
`LU_STATE_ROOT`. Set `LU_PLACEMENT_SETTINGS` to an absolute path to select another file.
An explicitly empty variable keeps placement off.
Coordinator turns and local write workers inherit this override, including an empty
value, so their child dispatches and reviews use the same setting. Set the override
in the environment of each top-level dispatcher, including the ready queue.

The settings file must be a regular file owned by the dispatcher user or root, with
group and world write permissions disabled. When the default file is absent, ordinary
dispatch stays on main and an explicit peer request fails with `placement_disabled`
and the path checked. An invalid settings file or an override pointing to a missing
file fails with `placement_settings_invalid`.

After the first `check` sees a live cgroup, supervisors sharing a placement directory and
SSH destination use one `follow` session. A nonblocking file lock elects the supervisor
that opens it. The holder atomically replaces a private `.follow-*.snapshot` file with
live unit names and optional output and silence timestamps. Readers wake on writes or
closes of the companion lock file. When the holder exits, another supervisor can take over. Each session
ends after `systemd_timeout_s` (default 60 seconds) and renews while needed. This uses
one SSH session slot and one waiting Python process on the peer, regardless of worker count.

The peer checks cgroup directories every 50 ms without taking the host lock. It refreshes the list on a disappearance,
when a start updates the host lock timestamp, and every three seconds even if no change
was detected. Main uses inotify for local wakeups.
A missing unit wakes its supervisor for an immediate ordinary `check`. At each `settings.retry_interval_s`
(default 15 seconds), only a fresh observation of that launch can save a check. After
the first frame, six seconds of silence ends the stream. The ordinary SSH deadline
applies throughout. After a lost stream or premature exit hint, a supervisor retries
on a scheduled check while the worker remains active.
An older peer refuses `follow`, so main uses the per-launch `watch` and regular checks.
An older main still uses both unchanged. A stop or cancel makes a check due immediately
and limits subsequent delays to `settings.stop_check_interval_s` (default 1 second).

For the first hour after both releases, count accepted SSH connections from main per
minute against the number of running placements. Separate launch, import and unrelated
traffic. Expect at most ten new monitoring connections per minute with 30 steady workers.
Compare CPU seconds per minute on both hosts, peak peer memory and concurrent forced
commands with the preceding hour. Compare exit-to-check and exit-to-import delays,
check cancellation latency, and investigate repeated reconnects, missing results,
unconfirmed stops or new quarantines. Include only supervisors started on the new
release when judging the improvement.

When diagnosing a slow finish, separate the wait for the next check from the time spent
importing files. Main must confirm that the unit is quiet and its cgroup is gone, then
verify the gate, seal and output digests before it can commit a successful result.
Import has its own `settings.import_seconds` budget. The first lost read reply in that
import gets a retry after at most one second. Later retries use `settings.retry_interval_s`.
Neither delay extends the budget.

Two optional settings bound how long a call waits for a server that disappeared.
`settings.ssh_alive_interval_s` (default 15) is the silence in seconds after which ssh asks
the server for a sign of life. `settings.ssh_alive_count_max` (default 3) is how many of
these requests may stay unanswered before ssh ends the call, about a minute with the
defaults. An interrupted read is then retried within its transfer budget. A live server
answers these requests however long a call takes, so a long call is not cut. An upload keeps
its own timeout as the bound, because its data can delay the answers on a slow link.

A worker on a bound AGY account needs more: no part of the `LU_PLACEMENT_SETTINGS` path,
parent directories included, may be a symbolic link. Otherwise its launch fails with
`placement_settings_invalid`. Set the variable to the resolved path.

Each ordinary check and each renewal starts a Python process on the peer.
The peer's Python therefore needs compiled bytecode for its standard library. An
installation without it, in a directory the worker's user cannot write, compiles the same
modules again in every check, which costs several times the check itself. Count what is compiled
with the release's Python; the first number must not be near zero:

```bash
"$PY" -I -c 'import importlib.util as u, os, sysconfig; d = sysconfig.get_path("stdlib")
n = [f for f in os.listdir(d) if f.endswith(".py")]
print(sum(os.path.exists(u.cache_from_source(os.path.join(d, f))) for f in n), "of", len(n))'
```

The owner of that Python installation compiles it once after each install or upgrade, with
`"$PY" -I -m compileall -q "$("$PY" -I -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')"`.

With `settings.enabled` set to `true`, add `--server <peer> --dry-run` to a dispatch command
to verify that the peer is eligible.
A successful plan shows the peer in `placement.server`. The dry run creates no task or
worker reservation.

**Provider time limits.** The version 1 launch request carries `hard_timeout`,
`silence_timeout` and `initial_response_timeout` in seconds at the top level. The peer
copies all three into the provider options and uses the same values for its watchdog.
Zero disables that limit. The peer refuses a missing or invalid value with
`placement_invalid_<field>` and a lost or changed provider option with
`placement_provider_<field>_mismatch` before starting the provider.

| Provider | Before the repair | After the repair |
| --- | --- | --- |
| AGY | Watchdog enforced all three. AGY used a 7,260 s print deadline for every order. | Watchdog enforces all three. AGY uses the hard limit rounded up plus 60 s, or `0s` when disabled. |
| Claude, Codex, Cursor, Grok, OpenCode | Watchdog enforced all three. Provider options omitted all three. | Watchdog enforces all three. Each provider receives all three options and needs no additional CLI flag. |

For a six-hour order, check for `--print-timeout 21660s` in the AGY arguments.
The peer builds those arguments at launch. A peer running the older dispatcher
can still use `7260s` even when main shows `hard_timeout=21600`. The updated
peer can read existing version 1 requests. Running processes keep their arguments.
If AGY reaches its own print deadline, the task records `status=timeout` and
`kill_reason=print_timeout`. A message about terminating background tasks alone
does not establish that the deadline expired.

A lead's turn runs on the main server because it needs main's records, disk and sign-ins and uses little CPU.
The workers it starts run on both servers.
The dispatcher can place a Gemini lead's turn using sign-in `b` on the second server as an exception.

Automatic placement keeps workspace writes with `--branch` or `--pr` on main.
For an explicit takeover, dispatch with `--server <peer> --branch <PR head branch>`.
Use `--expected-head <SHA>` to check the remote branch tip. A write with
`--pinned-head` skips remote branch discovery and cannot use this relay for takeover.
A write with only `--pr` lacks the publish branch and still needs main. Before
changing the branch, the successor runs
`"$LU_PYTHON" -I -m lu_machinery.orchestration.pr_ownership accept --repo OWNER/NAME --pr N`.
Main verifies the open PR, its repository, publish branch and exact head,
then checks the successor and competing owners against its live task records
and writes the shared handoff. A refusal stops the takeover. After a coordinator's
`pr_ownership move` on main, the task it names may accept, push and review that PR
although its dispatch named another branch. A dispatch with `--pr-scope` allows the
same for each PR it names, without a move. Coordinator and
queue custody do not use this relay. A read-only review can still name its
branch and PR.

For eligible work, stage files before dispatch in the task store under
`<task-id>.inputs/`. Refer to them in the brief as
`$LU_TASKS_DIR/<task-id>.inputs/path`. On the peer, this variable and the dispatch
context point to this launch's private directory. A write worker can read its
original owned paths in `$LU_TASKS_DIR/task.json`. This file is a launch snapshot.
Use `"$LU_PYTHON" -I -m lu_machinery.dispatch status "$LEARN_UKRAINIAN_DISPATCH_TASK_ID"`
to read the live run nonce and grants. Match the grant ID, task ID, nonce and paths
before editing. Commit and push checks consult the same authority.

Placement accepts up to 128 readable, single-link regular files and 256 directories.
Use normalized relative paths up to 32 components and 3072 UTF-8 bytes. Links,
special files, unsafe names and unreadable entries keep the task on main. The
upload budget covers all files, the prompt, specification, manifest, output schema
and bound AGY inputs together. An unsafe or oversized tree makes an explicit peer
request fail with `placement_requires_main`. An empty directory leaves placement
unchanged. A change to staged files after admission stops the launch. The peer
checks each file's size and digest before exposing read-only copies.

The peer reports its available memory and memory pressure (PSI). Placement subtracts the
unused runner memory reserve and the memory floor (`admission.min_mem_available_gib`), and
the rest must hold the class's `memory_bytes`. The refusals are `below_memory_floor`,
`does_not_fit`, `memory_pressure_high` and `pressure_unknown`. The number of workers refuses
nothing, because agent workers mostly wait on model APIs. The peer still reports
`available_cpu` for information. In `placement.json`, `worker_limit` and a class's
`cpu` are accepted keys with no effect. Each worker keeps its own memory cap.

**Task limit.** Each worker, on main or on a peer, may hold at most `admission.worker_tasks_max`
processes and threads together (`admission_limits.json`, packaged value 2048, systemd
`TasksMax`). At the limit the kernel refuses the new one to the command that asked for it
(`Resource temporarily unavailable`). Nothing is killed and the worker goes on. The task record
holds `worker_tasks` (`limit`, `peak`, `refused`), and `worker_tasks_warning` names the limit when
it was reached. Each server reads its own settings at the next start.

Why 2048? In 4,482 completed workers over 4.5 days, the median peak was 69, 95% were below
266 and 99% below 639. Page builds and tests reached 1,853. A ceiling of 512 would have
affected 63 workers, 768 would have affected 30, 1024 would have affected 15 and 1536
would have affected three. None reached 2048. A runaway command stayed near 1,900.

**Repeated memory kills.** Only eight workers in that sample lost any processes to memory
pressure, at most 14 each. The provider watchdog on main and on a peer checks the worker's
own `memory.events` about once a second. At `admission.worker_oom_kill_limit` (default 100)
additional `oom_kill` events since startup, it stops the worker and its descendants. Look
for `failed` with `kill_reason` set to `worker_runaway`. The `worker_runaway` fields give the
kill count, the process and thread count at the stop (`tasks_current`) and the limit.
An unreadable sample is skipped. A plain fallback launch has no dedicated cgroup.

Dispatches that plan on the same memory reading share its room. When the slot is reserved
under the admission lock, workers admitted since that reading count against it, and a
dispatch that no longer fits is refused with `does_not_fit`.

**Load aim.** `admission.max_load_per_cpu` in `admission_limits.json` is the aim for every
server: the one-minute load average per processor (packaged value `1.0`, one per processor
thread). Main reads it for itself and for each peer, so set it on main only. A peer above it
gets no new start (`load_above_aim`), and neither does one that does not report its load
(`load_unknown`). Automatic work then goes to main when main is below the aim, and otherwise
[waits](#starts-that-wait-for-capacity) for whichever server falls below it first. The load is
judged once, at placement: it can rise before the start launches. A start pinned to one peer keeps its place
while that peer does not answer, omits its load or remains quarantined. It can start only after
a full placement check admits it.
Running work is never stopped.
`--force-admission "<reason>"` lets one start pass the aim on either server; the reason is in
the task record under `admission.force_reason`, with `admission.forced` true when the start
needed it (`placement.overridden` names the peer's load refusal). The load counts everything on
the server, CI jobs included. When both main and an eligible peer have headroom (memory, PSI, disk
below `disk_refuse_used_percent`, and load at or below the aim), automatic placement compares
effective load (`load_per_cpu + recent_starts * 0.30` for starts launched in the last 60 seconds)
with a 0.25 anti-flapping margin preferring the peer near equal load, so bursts spread evenly
across both servers before the one-minute load average reacts while main-only repositories stay on
main.

The peer also reports the model IDs in its own model catalog, runtime overlay included and
retired models left out, and the account labels bound to a directory it has. It sends labels only, never a
path, identity or secret. Placement refuses a peer that cannot run the task and names what is
missing, for example `placement_server_ineligible: <peer>: account_binding_missing:codex:api`
or `model_missing:<model id>`. The default labels `claude:a` and `agy:a` need no
binding file, so the peer always reports them without checking their login. A Codex subscription
(`codex:sub`, `codex:b-sub`) is reported only while its login has not ended and the provider's last answer
accepted it ([Codex sign-ins](account-watch.md#codex-sign-ins)). The report reads the
same default configuration files as the workers. If the peer's units override those locations
through environment variables, set the same variables for the SSH session.

Before main reserves anything, it asks the chosen peer whether it can prepare the exact
start commit (`can_run`). The peer answers from a transient user unit, so the check sees the
environment a worker gets, and it runs the code that prepares a placed run:

- For a repository with `site/package-lock.json`, the peer checks both the root and site npm
  manifests and locks against trusted inputs (`placed_site_deps_invalid`).
- For a read-only run, the repository's test environment must be available
  (`review_test_environment_unavailable: <cause>` or `review_test_environment_stale: <cause>`).
  For machinery, this installs the locked test packages into a directory that is then removed.
  They always come from main's `uv.lock`. When the reviewed lock differs, the reviewer's prompt names
  the packages that differ, and nothing from the change is installed. A bound attempt sends an exact
  prompt that cannot hold this notice, so it is still refused, as `full_review_interpreter_unavailable`.
- The peer checks its object store and then tries to fetch the commit from the registered origin.
  For a reader, `commit_missing` or `origin_fetch_unsupported` lets main send the pinned history
  directly from its object store. The Git pack excludes ancestors of the fork from `origin/main`
  when available. It must fit both `upload_budget_bytes` and the peer's `put_quota_bytes`.
  The peer can fetch a missing fork commit from origin. It checks the pack and commit type,
  then repeats `can_run` before admission. This also applies to a dry run. The transfer updates
  no refs. An older peer can refuse `import_head` with `verb_unknown` and the usual fallback applies.

For a pinned older head, the peer first checks its registered clone’s installed packages.
If needed, it searches the first-parent history of main for a revision matching both
projects’ manifests and locks. It can reuse a cached install or install from the reviewed
files and vendored archives with npm scripts disabled. A checksum refusal means the
inputs need correcting before retrying that head.

When the peer refuses, automatic work runs on main if main has room. The task record shows
`placement.reason` as `main fallback` and the peer's reason under `placement.refused`. A peer
that does not answer the commit check in time reports `can_run_timeout` or `can_run_unknown`.
An explicit `--server <peer>` [waits](#starts-that-wait-for-capacity) for a temporary refusal.
For a permanent refusal, read `placement_server_ineligible: <peer>: <reason>` and correct the
named cause before submitting again. For example, `placed_site_deps_invalid` means the peer
could not verify the required install against trusted inputs. Check the manifests, locks, package
checksums and installed versions. A new reading of server load cannot validate those inputs.

A placed run that ends with `hands_serve: exec_failed: ValueError` names the check that refused it:
`code=` is the check's own code, and `check=` is the function when it has none. For example,
`code=UKRAINIAN_REVIEW_SEAT_REFUSED` means that the peer has no review route for that model with the
`ukrainian` profile. Look in the peer's `model_catalog.yaml` override: a list there replaces the whole
packaged list, so an older one can lack `ukrainian_review` in the model's `roles` or `ukrainian` in the
route's `review_profiles`.

The machinery test environment needs the uv version that `pyproject.toml` requires. The
launcher tries the user's and the system's uv, then any uv on the unit's `PATH` whose file and
parent directories only root can write. A user copy of another version therefore does not hide a pinned one.

A private repository places like a public one. The peer needs a checkout of the repository
under `repositories` in its Hands settings, and it reports the origins it has. A peer
without it is refused with `repository_missing`, and automatic work then stays on main. The
peer fetches commits it lacks anonymously, except for a registered private repository, where
it uses its own GitHub login through `gh`. Three kinds of private work stay on main:

- A run that stages a private task's result (`placement_private_input_unsupported`).
- A run with a private `--data-class`.
- A read-only `--pr` run on a private repository, because placed read-only runs can read only
  public pull requests.

A busy main does not apply its local worker load or memory checks to a peer run. Main still
enforces the release controls and the account and meter checks.

Each placed task records the absolute settings path selected during admission. The
supervisor and recovery commands use the recorded path even if the override is unset
in the shell running them. Keep that file available while any task that uses it can
still need recovery.

## Where a reader's checkout lives

A read-only task placed on a peer has one linked checkout, on that peer. The dry-run plan
shows `worktree: null`. Main checks the proposed name for collisions and records the branch,
start commit and review pins. It omits `worktree_path` and `cwd`. If admission falls back
to main, even at slot reservation, main creates the checkout before launching the reader.
After a peer start, a lost reply still requires reconciliation and cannot start another worker.

The peer must report a linked checkout with the expected branch, origin, head and base
before launch. The placement record keeps the verified head and base under `prepared`.
Settlement uses that evidence for `head_sha` and records `worktree_disposition: absent`
with reason `peer_only`. The peer's sealed audit still determines dirty state.
A record that names a checkout keeps the original inspection and removal rules across a release
change. A missing directory for such a record still requires investigation. Placed writers
keep their main checkout for landing, ownership verification and recovery.

## Artifact files of a placed run

A worker on a peer writes its artifact files (a hand-off, a patch, a PR body) to
`$LU_TASKS_DIR/<task-id>.artifacts/`, which is inside the run directory on that peer. Main
records the answer and settles the verdict before fetching the files, including on cancellation.
After reading the manifest it requests one `artifacts` stream. Either older endpoint works
with `get` per file. A retry rechecks staged files and requests only missing or damaged ones.
Main installs the verified tree in one rename. Check the task's `placement.artifacts` after copying.

| `state` | Meaning |
| --- | --- |
| `promoted` | The files are on main. After a successful read-only run they are directly in `<task-id>.artifacts/`. After any other run they are in the directory that `path` names, `<task-id>.artifacts/placed-<run nonce>/`. |
| `none` | The worker left no file. |
| `kept` | The copy was incomplete at settlement. The peer retains the files under `trash/<run>` and main notifies `claude-cto`. See the placement record for the latest copy outcome. |

Under a host binding `tasks_dir()` names the peer's own task store, `batch_state/tasks` in its state
root, also inside a launch. While a placed writer runs, `<task-id>.artifacts` in that store is therefore
a link to the launch's folder, so files written there come home too. The link goes when the worker ends.
The next launch of the task replaces a link that a crash left behind. A real folder or any other link
of that name stays as it is, and the peer's task record says `artifacts_not_linked`. Files that the
worker wrote there stay on the peer. `not-collected.json` in the collected folder gives their number
and up to 200 names, and main sends one alert for the run. Fetch them by hand from the peer's store.

If main cannot read the charge, task record, recorded settings or placement record, it leaves
the run and its files on the peer. The charge still counts. Settlement sends one copy alert
per run to `claude-cto` naming the unreadable record and continues with the other runs.

| Alert reason | What to check on main |
| --- | --- |
| `placement_charge_invalid` | Check the charge against its filename, task ID, nonce and run hash. |
| `task_record_invalid` | Check the task record in the active store or archive. |
| `placement_settings_invalid` | Check the settings file named by `placement_settings_file` and its entry for this peer. |
| `placement_record_invalid` | Check the per-run `.placement.json` record and launch history. |

Restore the affected record from a trusted copy for that task and nonce before retrying.
Keep the charge in place until the peer confirms release. The existing
[worktree and scratch cleanup rules](worktree-cleanup.md) still apply.

Before retention, the peer checks the final launch's recovery export even for successful and
read-only runs. The peer drops the checkout only with a clean recovery manifest or a verified
bundle covering all unfinished work. Unbundled files keep the checkout. The identity, seal and
outputs stay until main confirms the copy.

Reviewers should unpack repositories, builds and downloads under `$TMPDIR`. Keep only
files the recipient needs in the artifact directory. Main sends one alert for each distinct
copy refusal per run.

Main writes a `.kept` retry record beside the charge before asking the peer to retain the run.
It survives removal of the charge without occupying a worker slot. Settlement claims a due
attempt before copying. A crash leaves the next attempt scheduled. Starts skip retries.
The pause starts at `retry_interval_s` and doubles up to `import_seconds`. A different
configured placement wheel digest, including the first digest for an older journal,
makes the next settlement eligible immediately and resets the pause.

Read `reason`, `attempted` and `due` in the journal for the latest outcome and Unix times.
An older journal can show only the initial reason until its first new attempt.
Repeated file, directory, byte or recovery size limits at the maximum pause set `waiting_for_release`.
A missing or invalid placement record, missing retained source, unbundled work, final
omissions or persistent digest mismatch at the maximum pause can set `stopped`. A final gap in
the files does not end the attempts while the recovery bundle can still arrive, or the reverse. Both
states have a null `due`. Stopped runs require operator investigation even after an upgrade.
Keep the original and the journal. Identify the unique files, links and unfinished work
for the hygiene owner before considering any removal. A deferred transfer still needs
the explicit fetch below.

Main accepts a previously refused tree with no deliverables only with a positive manifest
of excluded test folders. Recovery must also be verified. Main retries a lost release
reply after recording success.
The hourly cleanup reports `kept_runs` with count, decimal GB and unknown sizes. On apply it
notifies the active hygiene owner once per run older than a day, falling back to `claude-cto`
(naming the fallback reason) when no hygiene owner is active. Each run uses one Fleet
idempotency key (`lu-kept-run-<h>`): if a pass stops after Fleet commits the notice and
before `sent` is written, a later retry treats Fleet's key-reuse conflict as already sent,
marks the journal `sent`, and sends no second notice. It never expires results.

Main automatically copies trees up to 1,200 files and 64 MiB. Both cover the observed
1,039 files and 37 MB. Above either limit the whole tree stays together on the peer.
The receipt has `deferred: true`, `count`, `bytes`, `server` and `run`. To fetch it on main
with the same safety checks, use the task ID and run nonce from the terminal record.

```bash
"$LU_PYTHON" -I -c 'import sys; from lu_machinery.dispatcher.worker import fetch_placed_artifacts as fetch; print(fetch(*sys.argv[1:]))' "$TASK" "$NONCE"
```

**A copy of a published repository.** When a tree is above the automatic or the hard limits, the
peer leaves out each regular file whose Git blob is in a commit on `origin/main` of one of its
clones. A list, `published-files-<digest>.json`, travels with the other files. Each row has the
path, mode, blob, size, repository and one commit that brought the blob in. Only the files and
folders that travel count toward the limits. A file with one changed byte, or a blob known only
from another branch or a tag, travels. A tree inside the automatic limits travels whole.

Main accepts the list only if its own clone, as last fetched, has each blob with that size in
that commit of `origin/main`. Otherwise it installs nothing, the peer keeps the run and main
tries again later. `placement_import_refused:published_unproven` means that main's clone is missing,
unreadable or older than the peer's: fetch it. `published_invalid` means a malformed list.
The receipt names the list in `published`. An older main refuses such a manifest and keeps the run.

To make the whole tree again, give the list and a new directory. The command checks every row
and every file, and leaves no directory after a failure. Files that travelled have no execute bit.

```bash
"$LU_PYTHON" -I -c 'import sys; from pathlib import Path; from lu_machinery.dispatcher.placement import restore_published as restore; print(restore(*map(Path, sys.argv[1:])))' "$LIST" "$NEW_DIRECTORY"
```

For today's longest start lock check in seconds and largest promoted copy, use main's UTC
dispatcher events. A null value means no sample. The lock check includes reading the receipt.

```bash
jq -s '{max_wait_s: ([.[] | select(.event_type=="placement_start").collect_wait_s] | max),
        largest: ([.[] | select(.event_type=="placement_copy" and .state=="promoted")] |
                  max_by(.count) | if . then {count,bytes,seconds,connections} else null end)}' \
  "$("$LU_PYTHON" -I -c 'from lu_machinery.telemetry.emit import _event_file; print(_event_file())')"
```

Artifacts allow 2,048 regular single-link files and 1,024 directories, with depth 32 and
the same 512 MiB import budget. Staged inputs still allow 128 files and 256 directories.
During upgrades, newer main accepts older exports. An older main refuses a newer export
above its limits and keeps the run on the peer. Upgrade main first.
A file count, directory count or byte budget refusal keeps the whole tree and reports
`file_count`, `directory_count` or `byte_budget` in the error. A changed file stops the copy.
Older errors ending at `placement_artifacts_invalid` contain no rule.

A link, special file, unsafe name, excessive depth, foreign-owned file or unreadable entry
can leave a partial copy. Main verifies and installs the safe files and records `kept` so
the peer retains the original tree. Check `count`, `bytes` and, for a nonempty copy, `path`.
The alert names the rules. In the record, `omitted` groups SHA-256 digests of the raw relative
path bytes by rule. A skipped directory stands for its entire subtree. More than 3,072 omissions
stops the export with `omission_count`. No skipped name or link target enters the alert.

A start skips busy or incomplete copies and releases runs with all files on main or none to copy.
Settlement waits for its own copies and leaves a busy copy of another run to its holder or a later pass.
The next placed run's settlement copies outstanding files. Hourly cleanup copies them when it
recovers a run whose supervisor died. If the peer did not answer, the task record predates the
copy and has no `placement.artifacts`: look in `<task-id>.artifacts/placed-<run nonce>/`.

### Recover retained artifacts after upgrading

If only the retry journal is missing, an operator on main can schedule an authorized run
by calling `lu_machinery.dispatcher.worker.restore_placed_retry(task, nonce)` in the bound
Python. This requires a terminal task, a matching placement record with a kept artifact
receipt, no charge and peer confirmation of the last retained launch via `get kept-launch`.
It creates the journal exclusively. The next settlement handles the copy. A refusal leaves
the run alone. Older peers cannot confirm this request.

Without a retained tombstone, Hands `get` answers `released`.
Only an operator with access to those files can recover them. Do not manually retry `release`,
move the run or edit the record.
Use the upgraded peer's bound Python as the file owner. Set `TRASH` to the retention directory,
`RUNS` to a private file with one authorized `run-hash launch-number` pair per line from the
placement records, and `BATCH` to a new private destination outside the runs. Keep diagnostics
private. This uses the same bounded walk as collection. A hard refusal leaves the original
in place and prints its rule and line number for investigation.

```bash
set -eu
umask 077
"$LU_PYTHON" -I - "${TRASH:?}" "${RUNS:?}" "${BATCH:?}" <<'PY'
import json, re, sys
from pathlib import Path
from lu_machinery.dispatcher import placement as p

trash, runs, batch = map(Path, sys.argv[1:])
batch.mkdir(mode=0o700)
for i, line in enumerate(runs.read_text().splitlines(), 1):
    h, n = line.split()
    if not re.fullmatch("[a-f0-9]{24}", h) or not re.fullmatch("[1-9][0-9]*", n):
        raise SystemExit(f"invalid selection on line {i}")
    run = trash / h
    meta = p._read_json(run / "run.json")
    task = meta["task_id"]
    if not p._ID.fullmatch(task) or p.run_hash(task, meta["nonce"]) != h:
        raise SystemExit(f"identity mismatch on line {i}")
    source = run / "launches" / n / "out" / ".task" / f"{task}.artifacts"
    omitted = {}
    try:
        files = p._staged_files(source, p.PlacementSettings.import_budget_bytes, artifacts=True, omitted=omitted)
    except p.PlacementError as exc:
        print(i, exc.code)
        continue
    if not files:
        print(i, "no files copied", sorted(omitted))
        continue
    target = batch / f"{h}-{n}"
    target.mkdir()
    with target.with_suffix(".sha256").open("x", encoding="utf-8") as sums:
        for name, data in files.items():
            dest = target / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            print(p._sha256(data), " " + name, file=sums)
    target.with_suffix(".json").write_text(json.dumps(omitted))
    print(i, len(files), "copied", sorted(omitted))
    del files, data
PY
```

On main, set `SOURCE` to that private batch using an authorized rsync source and `RECOVERED`
to a new private absolute directory. Check the number of verified trees against the selection
and inspect the adjacent omission reports before using the files. Keep both originals and copies.

```bash
set -eu
umask 077
mkdir -- "${RECOVERED:?}"
rsync -r -- "${SOURCE:?}/" "$RECOVERED/"
for sums in "$RECOVERED"/*.sha256; do
    (cd "${sums%.sha256}" && sha256sum --strict --status -c "$sums")
    echo verified
done
```

## Recovery bundle for unfinished work on a peer

When a placed write run ends unsuccessfully (failed, timed out, cancelled, crashed, or
`no_deliverable`), any non-ignored modified or untracked files left in the peer checkout travel
back to main inside the recovery bundle at `<task-id>.artifacts/placed-<run nonce>.bundle`
(recorded under `placement.recovery_bundle`) as one extra commit on `refs/placed/unfinished`
marked with `X-Placed-Unfinished: true`. `git.land_placed_commits` never lands or pushes
`refs/placed/unfinished` or any commit carrying that trailer.

- **Exclusions and size limit:** Git-ignored files, private/credential file names (`.env*`,
  `.ssh`, keys, certificates, `auth.json`, etc.) and files matching secret token/key patterns are
  never copied. Whenever any changed non-ignored file cannot be bundled (excluded private/secret
  content, nested repository, or hidden edit), or the bundle exceeds `import_budget_bytes` (512 MiB)
  or fails copy/verification, main still links any safe recovery bundle it fetched, marks
  `placement.recovery_bundle.state` as `kept`, leaves the run directory on the peer as `trash/<run>`,
  and sends one notice to `claude-cto`.
- **Peer tree state:** For placed runs, `worktree_dirty_on_exit` and
  `worktree_disposition_reason` report the peer checkout's state: never `"clean"` when files
  were left (`placed_dirty_recovered`, `placed_dirty_kept`, or `placed_dirty`), and `"unknown"`
  when the peer tree state could not be read.
- **Inspecting or continuing from a recovery bundle:**
  `git fetch <task-id>.artifacts/placed-<run nonce>.bundle refs/placed/unfinished && git show --stat FETCH_HEAD`.

## A finished result for a running placed task

`dispatch stage-result <task-id> --run-nonce <nonce> --to <live-task-id>` works the same for a task on a peer. Main
checks the source and sends its bytes over the SSH connection that also fetches artifact files. The peer checks the
SHA-256 again and writes the file, read-only, only into the running worker of that exact task and run nonce. The worker
reads it at `$LU_TASKS_DIR/<task-id>.inputs/<source>.<nonce>.result`, the `path` in the receipt. A coordinator turn on
a peer gets a receipt without `path`: its `relative_path` is the file name in that folder.

On a live peer the total size of files in the mounted inputs directory, including nested launch inputs,
is bounded by the peer's `put_quota_bytes`. Each result still has the individual input size limit.
A ninth result can fit, and an identical retry uses no extra bytes. The launch manifest and its file
limits stay unchanged.

Refusals (`task_input_refused: <code>`) that only a placed target gives:

| Code | Meaning |
| --- | --- |
| `staged_inputs_too_large` | Adding this result would exceed the live input byte budget. |
| `target_task_not_started` | The peer still sets up the checkout. Repeat the call once the worker runs. |
| `target_server_unreachable`, `target_server_no_answer` | Main got no answer. Repeat the call: a file that is already there stays unchanged. |
| `target_server_release_too_old` | The peer's release does not know the request. Install the release of main there. |
| `private_source_unsupported` | A private result never goes to a peer. |

A target that finished, was cancelled or was replaced is refused with `target_task_not_running`, as on main.

## Fleet Comms from a peer

The Fleet Comms authority store and the task store live on main. A write worker placed on a
peer reaches them through `lu_machinery.fleet_comms.peer_relay`, an SSH forced command on main.
The peer's key is authorized on main with one `authorized_keys` line:

```text
restrict,from="<peer address>",command="<main python> -I -m lu_machinery.fleet_comms.peer_relay --server <peer name>" <peer public key>
```

`<peer name>` is the peer's name in `placement.json`. On the peer, set `LU_FLEET_COMMS_RELAY`
to the ssh host alias that reaches main with that key, in the environment the peer's units start
with. The alias's per-user ssh configuration holds the key, `IdentitiesOnly` and main's pinned
host key. When that file exists (`LU_FLEET_COMMS_SSH_CONFIG` if set, otherwise `<pw_dir>/.ssh/config`
from the user's passwd entry so a sandbox changing `HOME` still finds it), `peer_relay` verifies
OpenSSH's owner and mode rules (regular file, owned by the caller or root, not group- or
world-writable, because `ssh -F` skips that check on the top-level file) and passes `-F <config>`
so `ssh` ignores `/etc/ssh/ssh_config` (which fails owner checks inside unprivileged user
namespaces where root-owned files appear as `nobody`). When the default file is absent, `ssh`
runs without `-F`; a config file with bad owner/permissions or an invalid/missing explicit
`LU_FLEET_COMMS_SSH_CONFIG` override fails closed with `relay_ssh_config_invalid` or
`relay_ssh_config_missing`.
A placed write launch refuses to start its provider with `placement_write_relay_missing` when the
variable is unset, and with `placement_write_push_guard_missing` when the first `git` on the
provider's `PATH` is not the agent git shim (`lu_machinery/agent_runtime/shims/git`), which runs
the pre-push privacy scan. The launch passes the alias to the worker, so these Fleet Comms
commands on the peer go to main instead of the peer's own store:

- `channel publish`, as a message or a question (`--kind question`, read before other mail; no `--deadline-at`)
  to `claude-cto` or the task's own dispatcher;
- `deliveries receive`, with `--recipient` and `--worker-id` both the task id and the default
  lease and attempts;
- `deliveries ack`, of a delivery addressed to the task, without `--acknowledgment-artifact-id`.

### Connection reuse and recovery

An ordinary placed worker reuses one OpenSSH login between commands. Each command still
opens a channel and runs the same forced command. Main reads the live placement and checks
the request under the task lock. For receive, ack and review waits the peer can take the
nonce from its private launch record when it matches the launch hash. Grants, stops and
worker mail support still come from main. A missing, invalid or stale launch record leaves
the original scope lookup and one-shot transport in place. Either server can upgrade first.

The client uses the launch's private `.task` directory as its working directory so the
control socket has a short relative name. Use absolute paths in the relay SSH configuration.
OpenSSH retires an idle login after 120 seconds. Each request still has its own 120-second
timeout. A disconnect can leave a claim on main. The relay reports the failure without
replaying the request. Receive again as the same worker to resume the lease. Acknowledge
the returned delivery ID and fence once. Reuse the original idempotency key for a publish
whose outcome is unknown.

For the first busy hour after rollout, compare new authenticated connections from the peer
with the number of placed launches and gaps longer than two minutes. Count logins separately
from forced-command starts. Check time to the next inbox poll, CPU on both hosts and peak
memory on main. The target is at most 300 new logins per comparable hour with no increase
in mail delay. A login per poll warrants checking the launch record, directory permissions
and whether the SSH configuration changed.

In the first hour, from the deployed revision’s checkout with `LU_TASK_SCRATCH`
set to a private scratch directory, run `"$LU_PYTHON" -I tests/fleet_comms/relay_cpu.py`.
Read `known_59_cpu_s` against 17 seconds for 42 empty receives, 13 running review
waits and four review dispatch plans. The original sample did not identify 11
other requests. `with_11_scope_cpu_s` estimates the 70-call total against 20
seconds if those were scope queries. Each row averages 20 fresh processes and
includes waited children. This offline check replaces the forge and launch,
so compare actual dispatch CPU separately. The default relayed mail poll interval
remains 30 seconds when waiting only for mail and 45 seconds with a PR or review.

### Read-only helpers of a placed writer

Use `dispatch --mode read-only --worktree` with the helper's agent, model, task ID and brief.
Main checks the writer's run and the follow-up cap in its order, registers the helper in the
same repository and sends the start to the writer's peer. A queued helper counts against the cap.
The helper uses its own task ID for both inbox arguments and as its sender. Its launch broker
can relay a question to the parent, receive the answer and acknowledge that delivery. The final
message travels with the sealed result.

The writer gets the helper ID and run nonce on separate lines. Use `status ID --run-nonce NONCE`,
`wait ID --run-nonce NONCE --reply` or `cancel ID --run-nonce NONCE` through the usual dispatcher.
Main checks the parent ID and run on the queue ticket and again on the task record after admission.
A queued start requires a live parent when its turn arrives. Only a verified digest yields a reply.
An older authority that lacks helper dispatch refuses the request. Upgrade both releases before use.

At the start and end of a placed run, use `"$LU_PYTHON" -I -m lu_machinery.fleet.usage json`.
Main selects the live task's account and returns only the numeric weekly `remaining_pct`.
Subtract the end reading from the start reading to measure percentage points spent.
Read-only helpers use their launcher's broker. The default, `show` and `refresh` print just the number.
Even with `--fresh`, the relay reads the current meter on main. A missing reading or older relay
leaves capacity unknown and the command exits with an error. Placed runs cannot use `doctor` or `qa`.

### Writer scope and reviews

The worker's pre-push owned-path check reads the task's owned paths and grants from main through
the same relay (`LU_PLACED_WORKTREE` binds it to the worker's checkout on the peer). Its review
tooling resolves its own commits the same way. Main evaluates the PR's whole
history, including predecessor authors, without sending other task records to
the peer. Use the same `code`, `infra` or `ukrainian` profile for reviewer
selection, budget and dispatch. A Ukrainian second seat can supply
`--first-seat-model`. Use `dispatch wait TASK --run-nonce NONCE` for the
review status and add `--reply` to read the sealed result. The dispatch prints
the task ID and nonce as soon as the task record exists, before the launch ends;
a launch that then fails prints its refusal after them. If the shell ended before
you read the nonce, never dispatch again: `dispatch wait TASK` without a nonce
finds the current run, for the run that dispatched it only.

Main's ownership ledger (`pr_ownership`) decides which task may act on a PR, whatever the PR's branch is
called. When it names no task, the PR belongs to the writer of its branch. Every other task is refused with
`relay_review_branch_mismatch`, also the previous owner on its own branch; it can still read a review it
ordered.

A worker can also finish a review of its own PR that another session dispatched: record the sealed
verdict, or label a finding `fixed`. The verdict always comes from the sealed reply. The owner in the ledger
can also wait for that review and give the other labels; without that entry they stay with the session that
ordered the review (`relay_review_label_not_owned`). A `BLOCKED` reply without findings always does
(`relay_review_blocked_without_findings`), because the CTO may classify it as a capability failure.

For review, the relay verifies the live task, repository and PR on main before
loading the checkout settings from main's host binding. This covers the default
product and registered sibling checkouts even when the command starts without
shell settings. A binding that fails validation returns
`relay_review_host_context_unavailable`. If the worker pushed a commit main has not seen yet,
the pinned budget check can fetch that exact PR head without moving refs.
The recorder still compares local history with the forge's commit list.

`--root` keeps a command on the store it names. A publish body is at most 64 KiB and must arrive
within 60 seconds. Main then takes the task's state lock, the lock settlement takes, and accepts
the request only for a task that is live (`spawning` or `running`), not yet settling, and placed
on that peer. The request runs while the lock is held, so nothing relayed lands after settlement
begins; its reply is sent after the lock is released. The task id is the sender of a publish and the recipient and worker id of a receive or
ack. A refusal prints `{"error": <code>, "content_included": false}` and exits 3:
`relay_task_not_placed_here`, `relay_task_unreadable`, `relay_request_invalid`,
`relay_recipient_refused`, `relay_delivery_not_owned`, `relay_body_too_large`,
`relay_body_timeout` or `relay_body_invalid`. An invalid or missing explicit `LU_FLEET_COMMS_SSH_CONFIG`
override fails closed with `relay_ssh_config_invalid` or `relay_ssh_config_missing`. A failed ssh
connection is `relay_unreachable` (or `relay_review_unreachable` for review verbs), keeping ssh's
own message. When main refuses a relayed review dispatch, the reply carries the dispatcher's
registered reason (and `defer` / `retry_after_s` in whole seconds for deferrals such as meter
cadence or release holds) without unchecked text, host paths or account labels. Every other answer
is the ordinary command's output and exit status.

## Push gates

The optional key `push_gates` in the settings file names, for each repository, the Git hooks
a push there must run. With it, a write task starts only where these hooks are installed:

```json
"push_gates": {
  "machinery": {"pre-push": "<SHA-256 of the hook file>"},
  "ukrainian-llm-eval": {}
}
```

The keys are those of `fleet_repos.yaml`. The digest is that of the file Git runs, which
`sha256sum "$(git rev-parse --git-path hooks)/pre-push"` prints in a prepared checkout. `{}`
declares that a repository needs no hook. Every server is judged by the same digests. A
`post-*` hook cannot be declared: it runs too late to stop a push.

The gate is checked twice: when a server is chosen, and in the task's own checkout right
before its provider starts. The second check ends the task with the same reason.

| Refusal | Meaning |
| --- | --- |
| `push_gate_undeclared` | The key exists and the repository has no entry. |
| `push_gate_missing: <hook>` | Git would run no such hook there. `hooks path` in place of a hook: `core.hooksPath` is empty. |
| `push_gate_not_executable: <hook>` | Git would skip the file. |
| `push_gate_differs: <hook>` | The file is not the declared one. |
| `push_gate_unreadable: <hook>` | The state cannot be read, or an external Git filter would produce the hook. |

Automatic placement leaves a peer with such a refusal for main, and main is then checked too.
An explicit `--server` is refused with the reason. Read-only tasks are not checked. A hook's
own tools, such as Git LFS or a scanner, are not checked either: the hook refuses the push
without them.

Without the key nothing is checked. Install a release that knows the key on every server
first, because an older one refuses the whole settings file. Then install the hooks, and add
an entry for every repository that takes write tasks. Verify each with a write
`dispatch --dry-run`, once with `--server main` and once with `--server <peer>`.

## Starts that wait for capacity

A start that main or a pinned peer refuses for host capacity is not dropped. `dispatch` queues it, exits 0, prints the
usual two lines (task id and run nonce) on stdout and its place on stderr:

```text
dispatcher: queued at position 2 (limit hit: load); <task-id> starts by itself when capacity frees; `dispatch cancel <task-id>` drops it
```

- **What waits:** a refusal for load (a peer's: `load_above_aim`), host memory, memory pressure, the worker memory pool,
  the write-worker cap or test slots, also when a subscription limit is hit at the same time, and a pinned peer without
  room. A pinned start also waits for a fresh, compatible peer reading, a missing inventory or a reply
  to a commit check. For example, `repositories_unreported` waits, but `repository_missing` ends the start.
  A start waiting for its own commit check keeps its place without blocking other commits on that peer.
  The same rules apply when a queued start reaches its turn. A start can also wait for its turn on a
  subscription (`limit hit: subscription_pace`) because of the launch interval, the cap on live writers
  or an account ahead of its even line (next section).
- **Temporary reading or planned closure.** Stale or unknown readings, a release mismatch, missing
  inventory reports, capacity limits and a planned closure keep the start queued without expiry.
  After an hour with the same reason the submitter gets one Fleet notice. This also covers
  `queue_order` on either server. A new reason starts a new hour.
- **No reply from an open peer.** An existing waiter gets ten minutes for `placement_unreachable`,
  `can_run_unknown` or `can_run_timeout`. Repeated silence never extends the deadline. A reply
  resets it, even if the reading is stale. After ten minutes the start fails and the submitter gets
  the reason immediately. A new order without a ticket gets the refusal directly.
- **GitHub address ranges.** When admission prices a peer upload, a rate limit, timeout or server
  error reading `gh api meta` puts even a new order in the queue. It keeps its name, nonce and
  place under `placement_github_networks_unavailable` for the same ten-minute outage window.
  The waiter tries again on its usual ticks, never before a named reset. If the reset is still
  ahead at expiry, it ends the start without another request. A reply with missing or invalid
  ranges still fails validation. Every launch needs a fresh, complete list.
- **Queue status.** `limits` shows the reason and `limits_since` when it began (the original `queued_at`
  for older tickets). A permanent or unrecognized peer refusal ends a queued start immediately and
  sends its reason to the submitter. If that seat has ended, the usual item handover route applies.
- **What does not:** a full disk, a release pause, host state that cannot be read (`host_reading`), any other
  subscription limit or a release hold alone, and a writer cap of zero. If the subscription closes or is used up while a
  start waits only for its turn, that start ends as refused. Dry runs, orchestrator turns and direct in-process calls
  without process initialization never wait. The orchestrator launcher retries a refused turn.
  Relayed coordinator turn dispatches and relayed helper dispatches wait in the host queue unless `--no-queue` is given.
- **Continuing a branch** with `--expected-head <SHA>` follows the same order. When the start gets its turn, dispatch
  checks the remote branch tip again. If it moved, the start ends with `expected_head_mismatch` before a worker runs.
- **Same job twice:** the key is the brief's SHA-256 with every option that says what runs: agent, model, effort, mode,
  repository, PR, branch, expected or pinned head, pinned account, server, owned paths, time limits and the rest.
  A second submission joins the queued one and prints the same task id and nonce. A relayed writer or coordinator turn
  joins only a queued start of that exact run/turn (while still checking unscoped prepared work). Task id, initiator,
  the reasons for a pin, `--no-queue` and `--force-admission` do not count.
- **Order:** owner-priority starts (`--priority owner --priority-reason "<reason>"`) first, then reviews, then the oldest,
  among starts that wait for the same capacity on the same server. Load, memory and a peer's room are shared by readers
  and writers; the write cap and test slots concern writers only. A new start that would pass an earlier one waits too
  (`limit hit: queue_order`). Starts that wait only for their turn go in the same order on each subscription and hold
  back no other subscription. A start that another limit stops at a later try keeps its place and leaves its turn to the
  next.
- **Owner priority:** only the CTO seat (never a dispatched worker; extra seats such as a future family seat are
  registered in one constant in `lu_machinery/dispatcher/queue.py`) may pass `--priority owner` with a non-empty
  `--priority-reason`; at most four top-level owner-priority starts may be live or queued at once
  (`priority_cap_reached`). A direct order's reviews and helpers inherit owner priority without taking another place.
  A verified coordinator turn uses no place and keeps its priority to itself. Its children join the ordinary queue
  and their reviews join the review queue. This also applies to retries of older inherited starts, which keep their
  original queue time. Owner priority passes an account's even-line
  pace hold while keeping hard limits (allowance used up, memory, disk). `dispatch status`, `/api/delegate/active` and
  the Monitor's Fleet page show `priority: "owner"` (and `dispatch status` also records `priority_reason`). Submitting
  the same job at `--priority owner` while an ordinary or review copy waits is refused (`start_already_queued`); cancel
  the waiting copy first.
- **Where it runs:** placement runs again on every try, so a queued start goes to any server that has room by then. It
  passes over a peer that an earlier start waits for.
- **Following it:** `dispatch status`, `wait` and `cancel` accept the task id while it is queued. The Monitor's Fleet
  page and the `queued` field of `/api/delegate/active` list position, age and limit, for local reads only.
- **A placed worker's review** waits on main like main's own starts. `dispatch wait` on the worker's server prints the
  limit and the position while it waits (`queued`, exit 124), and the reason if it never starts. Only the run that asked
  for the review can follow it, and the review starts only while that run is live (`queued_review_writer_ended`).
- **Cancelling:** `cancel` works until the start is over. While a try is preparing the worktree it shows
  `"cancelling": true`; the start then ends before a worker runs. The same job can be submitted again once it ended.
- **Order on one subscription:** a helper, a review or an override passes the starts that wait there for the even line,
  not those that wait for the launch interval or the cap.
- **At once or not at all:** `--no-queue` and `--force-admission` refuse instead of waiting, also while the same job is
  queued: cancel that one first. `--no-queue` keeps the order; `--force-admission` passes it.
  A release-pause resume uses `--no-queue` because it checks the started task's record immediately.
  Only a resume that matches a reserved takeover receipt for the active pause may pass waiting orders this way.
  It continues work interrupted by the release. If there is no room, it gets an immediate refusal.

### Other GitHub reads before the provider starts

The queue itself makes no GitHub request. A full attempt repeats the applicable checks below.
An unresolved refusal ends the attempt and any queued start unless the row says otherwise.

| Read | What happens when unavailable |
| --- | --- |
| `cli._write_plan` checks for an open PR on a base or borrowed branch. Structured writes verify the publish PR head. | An unverified base or publish PR stops the write. A borrowed branch gets a warning. |
| `checks.check_task_card` reads the issue body and each dependency's state. | An unreadable card stops the start. Only an explicit dependency override permits an unreadable dependency. |
| Git advertises branch tips and fetches the published SHA, review SHA or default branch for checkout and authorship. | A required fetch or lookup failure stops the start. The separate write attribution snapshot of remote refs can fail with a warning and no commit credit. |
| The peer checks and fetches the requested commit. | Automatic placement can use main. A pinned start waits for `git_timeout` or `commit_fetch_failed`. A missing commit after any permitted import still refuses. |
| Review admission reads the PR branch and head, changed files for tier, and rechecks a Low head. It can read a commit to verify an app author. | Unreadable files withhold Low eligibility. An unverified head or unresolved author refuses the review. |
| Review budgets resolve the open PR, head, creation time, commit list, files, authenticated identity and verdict comments as needed. | A required budget lookup failure stops a review. A write warns and continues on unavailable evidence. A proven spent budget refuses both. |
| Required checks read the PR head and rollup. Duplicate checks or infrastructure exceptions can require check runs, Actions runs, jobs, comments and identity. | Unverifiable checks or missing proof of an infrastructure failure refuse review. Pending checks alone allow it. |
| The supervisor packs the actual peer launch. Local read-only boundaries and the AGY sandbox also request address ranges where needed. | These reads occur after the queue hands off the run. Failure stops launch. A peer job without admission upload pricing may first request the list here. |

### Waiting for the account's even line

New work keeps every subscription account to its pace (operator order 2026-12-24). The even line spreads the week's
allowance evenly from the account's last real reset to its next one. While an account has used more than one point above
that line, a new write or reading task on it waits in the queue. It starts by itself once the line has caught up. An
unpinned task goes to an account that is not ahead of its line, if the seat has one.

| Not held | Why |
| --- | --- |
| A review | A landing needs it. |
| A helper dispatched by a running worker | The worker needs it. A coordinator's new work follows the line. |
| A direct owner order (`--priority owner`) and its reviews and helpers | An order of the owner goes first. |
| An orchestrator turn | A turn cannot queue; it would be refused. |
| `--pace-override "<reason>"` | The reason is in the task record as `pace_override`. Every other limit still applies. |
| An account in its last 24 hours with more than 5 % left | What is left is lost at the reset. |
| An account whose verdict is `too_slow`: at the use of the last three hours, more than 8 % would expire | The same. Without a measured recent use the line still holds. |
| An account that spends down bought credits (`spend_down`) | It has no weekly pace. |

New work that an orchestrator turn dispatches is held too, and still starts if the turn has ended meanwhile. From a turn
on another server, or behind the AGY broker, it cannot queue: the refusal (`ahead_of_line`) names the wait in
`retry_after_s`, a day at most, and the turn asks again then. `turn-dispatch` also takes `--pace-override`.

A valid drain plan's `deadline` ends the line instead of the reset; once it has passed, the line holds nobody on that
account until the reset. An account whose line cannot be computed holds nobody. The queue then shows the reason, for
example `stale_reading`, or `no_window` for a pool without a reset model in `pool_pace.yaml` (AGY's Claude and GPT
pools, Cursor).

`dispatch status` shows `line` while a start is queued: the account (`meter`), `used_pct`, `line_pct` and `starts_at`. The
time holds if nothing more is spent meanwhile. The Fleet page shows the same. Such a start looks again every five
minutes or at the predicted opening, whichever comes first, subject to the normal retry interval. To start a waiting
job now, cancel it and dispatch it again with `--pace-override`.

### Behind the queue

One watcher scans the line for each release and admission configuration. Its sleeping spare holds the same anonymous
Linux memory file. Only a possible start gets a fresh process. The private command, brief and environment remain
in memory. A ticket in `admission-queue/` identifies its byte range and its two holders. Neither the brief nor an
environment value goes into that directory. Prepared work still has its own private submission record.

The retry interval is unchanged. Before and after the switch, the next capacity check is due within the larger of
the packaged `min_meter_launch_interval_s` and `memory_psi.max_sample_age_s` (30 seconds with these defaults,
five seconds with a five-second interval and sample age). Runtime overrides do not change that clock. The watcher
also checks for newly prepared work and completed tries within a second. Pinned peer probes run separately.

Before running dispatch again, the waiter checks for earlier starts using the same capacity. It reads the current
placement settings so a newly available peer can take the job. For a pinned peer only the first
start in line checks its hello. The same temporary reading can postpone another full try.
A change or a check that depends on the exact commit goes back to dispatch. On main, the waiter can skip
a try while load, available memory, memory pressure or a fixed writer cap still blocks the start.
A writer waiting only for a slot checks that it still fits the shared memory pool before skipping
a try. If a writer now needs capacity it shares with readers, a full try records that change so later
readers wait their turn. With the optional write scaler, the first writer still makes a full try so the locked check can
lower the cap under pressure. A full disk goes to dispatch for a final refusal. A pinned account can wait for an earlier
turn or a fresh reading that still holds it. Dispatch chooses an unpinned account again.

These checks only postpone a try. They leave the try count alone. A newly unknown reading falls back to
dispatch. Each full try still runs placement and admission, including the final order check under the queue lock.

A malformed `admission_limits.json` leaves the last good limits in force. Without them, or while the file is untrusted, nothing starts and nothing is lost: waiting starts go on once it is mended.

An old single-ticket waiter can remain for hours across a release switch. Leave it running. Both releases use the
same ticket order, run nonce and locked publication check. Cancellation still ends a waiting ticket immediately.
During a reservation it marks the ticket for the dispatcher and supervisor. If a tree exists, the setup refusal
records the cancellation and keeps the tree's owner. Once a supervisor answers, cancel the task as usual.

Previously a killed waiter lost its private input. Now the spare takes over on lock release, replaces the spare
and keeps the rank of every ticket. A try already running keeps its claim. After a reboot, losing both holders,
or killing a legacy waiter, the next submission, `status` or `wait` records `queue_waiter_lost` for an unanswered
start. Resubmit that failed order. While the store cannot be written the ticket stays for the next look.

In the first hour the servers lead samples a stable waiting line with the release interpreter. At 130 tickets,
look for at most 300 MB and 0.1 processors combined. Count both holders and the allocated request pages once.
Legacy waiters count until they drain. If a holder exits during the minute, repeat the sample.

```bash
"$LU_PYTHON" -I - <<'PY'
import os, time, psutil
from lu_machinery.dispatcher import queue
def sample():
    line = queue.tickets()
    people = {m["pid"]: m["process_start"] for t in line for m in (t, t.get("spare", t))}
    assert line and all(queue._alive({"pid": p, "process_start": s}) for p, s in people.items())
    watchers = [psutil.Process(p) for p in people]
    shared = {t["group"]: t["pid"] for t in line if "group" in t}
    size = sum(p.memory_info().rss for p in watchers)
    size += sum(os.stat(f"/proc/{p}/fd/0").st_blocks * 512 for p in shared.values())
    cpu = sum(sum(p.cpu_times()[:2]) for p in watchers)
    return len(line), people, time.monotonic(), size, cpu
n, ids, start, size, cpu = sample()
time.sleep(60)
m, other, stop, end, used = sample()
assert (m, other) == (n, ids), "repeat with a stable line"
print(n, "tickets", max(size, end) / 1e6, "MB", (used - cpu) / (stop - start), "processors")
PY
```

### What survives the ordering turn

The initial dispatch reads the caller's inputs while the caller waits. The following rules apply
when it hands a start to the queue, whether the next try chooses main or a peer.

| Input | What the waiter uses |
| --- | --- |
| Command and brief | Keeps argument values and submitted bytes in memory. An ordinary brief file can disappear. Its original path still identifies private input. Bound reviews and reserved resumes still require their files. The dispatcher anchors caller-relative paths at submission and rechecks explicit inputs, cards, manifests and requested trees on retry. Repository-relative options still use the selected repository. |
| Working directory | Replaces it with the task store for the waiter and every retry, even if the old directory still exists. Drops shell directory variables and Git repository redirects. The supervisor starts from the state root. |
| Temporary files and hooks | Drops `TMPDIR`, `TMP`, `TEMP`, scratch settings, the worker hook projection, shell startup and Python path overrides before starting or joining the watcher. Probes use the host's default temporary storage. A write worker gets its own scratch. |
| Other environment | Keeps host binding, tool search path, account settings, placement and admission settings as values. Drops the parent's projected Claude login, SSH agent socket, test slot lease and systemd activation and notification variables. Keeps caller identity, turn nonce and trace values for authorization and linkage. A relayed writer's helper or review still requires that writer to be live. Prepared work drops the releasing process's identity too. |
| Open files | The watcher and spare read the shared memory file on stdin. Each try receives a separate memory file with its own request. Both outputs go to the null device. Other caller descriptors close on exec. The scope handshake uses a short-lived descriptor. Dispatch gets new pipes. |
| Process and unit | The watcher, spare and each try get separate sessions and transient scopes. A retry launches a separately checked supervisor. A placed run also gets its own unit on the peer. Managed hosts refuse an unscoped fallback. |

If an ordinary queued start fails before the provider runs, Fleet tells the current owner the task ID
and a diagnostic code. The ordering turn's successor can receive it. The waiter, recovery sweep and
first ownership handover share one event key per run. A later provider failure follows ordinary task
settlement. Cancellation and prepared work retain their own handling.

To turn the queue off, set `{"admission": {"queue_starts": false}}` in the `admission_limits.json` override; no restart
is needed. New starts are then refused as before. Those that already wait still run; `dispatch cancel` drops one.

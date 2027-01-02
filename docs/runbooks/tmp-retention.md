# Temp scratch retention and batch_state staleness

Operator retention decision, 2026-10-06 (#9737). An hourly user timer
(#11297) removes agent scratch from the system temp area that no task owns and
that has gone quiet. It also deletes inactive pytest scratch (see
[Inactive pytest scratch](#inactive-pytest-scratch)) and prints a report of
stale `batch_state/` directories. The report never deletes anything.

The sweep records system-temp scratch in an append-only ledger before moving
it into quarantine (#9887). By default it waits 24 hours on tmpfs and 7 days
elsewhere, then repeats the safety checks before deletion. It copies confirmed
tmpfs holds to disk under `/var/tmp` and keeps the original deadline. The next
hourly run can delete a settled task's recorded scratch without this wait (see
[Dispatched task scratch](#dispatched-task-scratch)). Until then
`tmp_sweep restore <ledger-id>` puts it back. See
[Deletion ledger and quarantine](#deletion-ledger-and-quarantine). Inactive
pytest scratch is deleted directly, without quarantine.

## What runs

Read the packaged timer and service from the revision you are checking.
The timer supplies the schedule. The service lists every command in execution order.

```sh
git show HEAD:lu_machinery/packaging/systemd/learn-ukrainian-tmp-sweep.timer
git show HEAD:lu_machinery/packaging/systemd/learn-ukrainian-tmp-sweep.service | grep '^ExecStart='
```

- The [task retention pass](#dispatch-stdout-and-stderr-log-expiry-1206) checks
  its own schedule. For a nonempty `<task-id>.artifacts/` directory, expiry
  also needs proof that every file is published or reproducible, or (when
  explicitly enabled) proof from a COMPLETE weekly backup manifest kept at
  least 28 more days. One unique file or a failed check keeps the directory.
  Inspect the dry-run reasons before deciding what still needs publication.
- The batch state report measures staleness. Only the separate
  `--batch-state` sweep expires explicitly covered scratch.
- The system temp sweep purges expired quarantine entries, quarantines newly
  proven candidates and removes inactive, unheld pytest run folders. Look in
  the ledger for the names of quarantined entries.
- The `--settled-task-only` pass skips pytest scratch. Look for
  `collected_files` in its summary to find tasks awaiting a decision.
  The separate unattributed scratch report for the same root counts quiet
  output. It does not establish publication or remove that output.

Every pass except the last is prefixed `-`, so a pass that exits with a
failure is logged and the later passes still run. The `-` prefix covers only
a pass's own exit status. If systemd stops the unit while a pass runs (for
example when that pass exceeds its own `TimeoutStartSec=3600` timer, which
records the result `timeout`), do not assume the later passes ran. Read each
pass's own lines in the journal to see how it ended.

The optional combined command runs the four temp passes after the log check
and the batch state report. Use it only with a unit that handles one JSON
summary per line. The individual commands remain available.

```sh
python -m lu_machinery.hygiene.tmp_sweep scheduled          # preview all four
python -m lu_machinery.hygiene.tmp_sweep scheduled --apply
```

Read each line as it arrives. Its `part` is `temp`, `worker-scratch`,
`worker-scratch-preview` or `batch-scratch`, in that order. The preview
always stays read-only and reports the seven-day thresholds. Skip its mark.
For the other three, pass the part name to `lu-cleanup-mark` only when
`errors` is zero and both `process_probe_complete` and
`task_inventory_complete` are true on that line of an apply run.

For a unit that already applies the unattributed worker policy with both
thresholds set to 23 hours, preview its three passes together with
`python -m lu_machinery.hygiene.tmp_sweep scheduled --worker-scratch-hours 23`.
Add `--apply` only for the scheduled cleanup. This option replaces the
settled-only worker pass and the seven-day preview with one worker pass.
It sets the age and quiet thresholds for unattributed worker scratch.
The task age, quarantine windows and system temp policy stay unchanged.
The deployment records each of the three parts as successful only after
the command exits 0. This mode exits 1 if any part reports errors or
either completeness flag is missing or false. Each JSON line identifies
its part and reports both flags. To roll back, resume the three separate
commands with their existing thresholds and success checks.

The passes share the watched task inventory. A changed record and its
session log trigger one refresh together. A lost task watch forces a full
scan. Path aliases are still resolved afresh.

A scheduled preview reads a quiet ledger once. Each pass still opens it
and checks its identity, size and timestamps against the directory watch.
A change, a lost watch or an unavailable watch restores full verification.
Every apply run checks the SHA-256 of the entire previous prefix on each
open, including under the writer lock. A mismatch forces a fresh parse.

The hourly pass checks a first collected file per tree in one offline
batch per root. An unproven file keeps the tree. A proven file triggers a
full scan of that folder, including its other files. Settlement, purge
and inspection still enumerate all collected files.

For a provisional hold the pass can recognize ordinary Git directories
from HEAD, config and the local objects and refs directories. A linked
worktree, shared metadata or an unfamiliar layout still needs Git.
A symbolic HEAD covers an unborn branch. A detached HEAD still needs
revision verification. Every eligible Git tree gets the full Git and
worktree checks before a positive preview or rename. Discovering
borrowers still checks alternates even outside recognizable repositories.

One run walks each root set at most once per ten-minute window and re-reads
discovered `objects/info/alternates` files (including initially empty ones),
host `alternates` files, and any directory in the scanned tree whose signature
changed right before quarantine rename, purge deletion, or offload source
removal (after durable intent writes and final copy verification).

An unreadable own-user mode-0000 directory with link count 2 on `ext4`, `xfs`
or `tmpfs` (outside `objects`/`info` and not the scan root) proves it holds no
subdirectories and cannot be traversed by Git, so it does not spoil
completeness. Searchable unlistable directories (such as mode `0111`) and all
other unreadable or non-regular paths still fail closed
(`borrowed_objects_unknown` / `purge_borrowed_objects_unknown`, including for
standalone object directories) and are listed under
`borrowed_objects_unreadable` in the report and summary.

When `held_trees_skipped` is true the command stops at the first sufficient
reason to keep a directory. Its `bytes_by_reason` counts only measured
entries. The 03 UTC run and standalone commands inventory held trees too.
A second reason such as collected files in a young task directory may
appear up to 23 hours later. Candidate counts and reclaimable bytes still
cover all eligible entries every hour.

A failed pass still emits a summary and later passes run. The command exits
with status 1 if any pass fails. A missing line earns no mark. Keep the
hourly schedule and allow enough time for all selected passes under the unit's
start timeout.

The unit does not set `RestrictAddressFamilies=`. In a user manager every
seccomp setting forces `NoNewPrivileges=yes`, and sudo then refuses to run.
The holder-probe assignment is one quoted line,
`Environment="LU_TMP_SWEEP_HOLDER_PROBE=sudo -n /usr/local/libexec/lu-tmp-holders"`,
because systemd splits an unquoted `Environment=` value at spaces. This
package's sweep reads `/proc` as the invoking user and also runs the
configured helper. See [Process coverage](#process-coverage) for the
summary fields that distinguish an unavailable helper from a complete scan.
`PrivateNetwork=` is not set: a user manager accepts it without isolating
anything. `IPAddressDeny=any` is set, and a user manager does not enforce it
either.

Install the units after merge, from the primary checkout:

```bash
.venv/bin/python -m lu_machinery.orchestration.install_tmp_sweep_timer --check
.venv/bin/python -m lu_machinery.orchestration.install_tmp_sweep_timer --apply --enable
journalctl --user -u learn-ukrainian-tmp-sweep.service -n 50
```

The installer refuses a symlinked unit file, and a symlink in any directory
from the home directory down to the unit directory; the error names the
component.

## Persistent temp ownership

The settled-task pass inventories direct children of the persistent temp
root. The managed `lu/` subtree has separate owners. Use
`systemd-tmpfiles --cat-config` to check the host's age-based rules. Those
rules use filesystem ages and their own exclusions.

| Entry class | Cleanup owner |
| --- | --- |
| Dispatch task scratch | The dispatch supervisor owns settlement cleanup. The settled-task pass quarantines attributed residue once its checks pass and purges it after the quarantine window; a recorded `task_scratch` is purged by the next run instead. When a settled directory matches its task record's recorded `task_scratch` path, device and inode, fixture `.git` metadata and hard-linked files inside it do not block quarantine or purge; a FIFO or a socket no process has bound does not either. Registered worktrees, mounts, foreign owners, live processes, task references and bound sockets still preserve it. |
| Registered Git worktree | Worktree closeout and scheduled worktree cleanup. |
| Unregistered Git tree or directory with hard-linked content (outside a recorded `task_scratch`) | Ended worker scratch saves and verifies unpublished Git work under `<state-root>/batch_state/cto-scratch-saved/<YYYYMMDD>/` before quarantine, checks external worktrees and `objects/info/alternates` borrowers, and allows directory hard links while keeping outside links intact; top-level hard-linked files stay preserved. An empty regular `.git` file inside a uv sdist cache (`<cache>/sdists-v<N>/.git` beside a valid `CACHEDIR.TAG`) does not count as Git metadata, while every other `.git` (directory, link, non-empty file, or outside a uv cache) keeps its existing rule. |
| Tree containing live or unknown sockets, FIFOs or device nodes | The producer owns held endpoints and devices. The sweep keeps any tree with a bound/connected socket (`live_socket`/`special_file`), a held FIFO (`live_process`), an unreadable process or `/proc/net/unix` table, or a device node; a single-linked dead socket or idle FIFO in ended scratch no longer keeps it. |
| `.lu-tmp-sweep-transfer-*` | The original root's ledger owns verified disk copies and incomplete transfers. |
| `.lu-tmp-sweep-quarantine-*` | The sweep's ledger owns reconciliation, restore and scheduled purge. |
| Other quarantine or recovery staging | The recovery job or staging owner. An entry with unknown provenance has no task-aware cleanup job. |
| `systemd-private-*` | systemd owns service-private temp directories. Its tmpfiles rules cover orphaned private paths. |
| Reserved harness and session names, including `claude-*`, `codex-*`, `tmux-*` and `ssh-*` | The runtime or session owner handles its own files. The settled-task pass keeps reserved names. |
| Unattributed directories, loose files, symlinks and other unclassified entries | The producer owns cleanup. The hourly unit counts directories and loose files that were quiet for seven days and never removes them. Only general host aging applies where configured when the producer is unknown. |
| `lu/pytest-runs/runs` and `lu/pytest-runs/task-scratch` | Pytest removes each managed invocation when it exits. The hourly pytest retention pass handles inactive managed directories. Legacy folders outside the two namespaces have no dedicated reaper. |
| `lu/pre-push-gate-<uid>` | The former hook removed its own pytest base temp. The hook no longer runs pytest. No dedicated reaper owns these legacy directories. |
| `lu/task-scratch` | Invocation owners remove their own scratch. Scheduled worktree cleanup runs task-scratch recovery for proven orphans. |
| `lu/test-slots-<uid>` | The slot governor owns the pool. It reaps inert tickets when admitting a waiter. |
| Other `lu/` scratch and loose files | The producer owns its scratch. No general machinery sweep descends into `lu/`. Legacy residue with no identified producer has no dedicated reaper. |

## The temp-scratch rule

### Inactive pytest scratch

Operator retention decisions for #11297 and DISK-1109. Test scratch is deleted
once it is no longer needed.

**At session end.** Ordinary repository pytest sessions allocate an invocation
with `lease.json` and a lifetime-held `lease.lock` using
`lu_machinery.common.task_scratch`. The session points `TMPDIR` and Python's cached
temp directory at the invocation's payload, so ordinary temporary files and
pytest fixtures share one containment root; teardown restores both. When the
session ends, whatever its outcome (passed, failed, interrupted or aborted by a
hook), it removes its own run through the scratch owner's descriptor-safe
remover. Failure evidence is pytest's report and junit, not the run's
checkouts and virtual environments. Set `LU_KEEP_PYTEST_SCRATCH=1` to keep the
run for inspection. A refused removal leaves the run for the sweep and never
fails the session.

New invocations use the neutral `runs` component so emitted fixture paths do
not contain secret-token prefixes. Pytest folders directly below a scratch
root, outside the two namespaces, are reported as `legacy_ownership_unknown`
and never touched. An explicit `--basetemp` keeps its caller's ownership,
except that one inside `.agent`, `.claude`, `batch_state` or `data` of a
checkout (a directory that holds a `.git` directory, so a linked worktree does
not count) is refused: pytest exits 4 before creating anything, because the
nightly data backup refuses the absolute symlinks a base temp holds
([data backup](https://github.com/learn-ukrainian/learn-ukrainian.github.io/blob/main/docs/runbooks/data-backup.md)). The former pre-push pytest hook owned its base temp.
Other managed scratch is untouched.

**The sweep.** A killed session, or one kept on request, is reclaimed by the
hourly sweep. It looks only inside the two managed pytest namespaces,
`pytest-runs/runs` and the legacy `pytest-runs/task-scratch`, below the
existing scratch scan roots, and honors `LU_SCRATCH_SCAN_ROOT`. A run folder is
deleted outright when all of these hold:

- Its newest change anywhere inside is more than two hours old. A change is a
  write or an inode change, so a folder whose files were extracted recently
  with old preserved mtimes stays young. Exactly two hours is still young.
- Its lease owner is provably dead: the lease names this run (directory
  identity, invocation id and uid) and records an earlier kernel boot, or
  records this boot and the recorded pid is absent or now reports a different
  start time.
- Its run lock (`lease.lock`), when present, is acquired exclusively by the
  sweep. The owner holds it shared for its lifetime, and so does every xdist
  worker or nested pytest session that inherits the run's payload as `TMPDIR`,
  so a run whose owner was killed is kept as `in_use` while any of them
  lives. A session that cannot join the run it inherited stops with a usage
  error rather than work unprotected. A lock the sweep cannot open keeps the
  run as `lock_unknown`.

A folder with no `lease.json`, or a malformed one, records no owner. The lease
is written before anything else exists, so such a folder is the residue of an
interrupted removal; it goes once idle, when its lock (if any) is free.

A test can leave a directory its owner cannot list (mode 000), which no scan
can see into, so the run reads as `tree_unknown`. With `--apply`, once the
owner is proven gone and the sweep holds the lock, the sweep gives such
directories owner rwx back, each through a descriptor proven to be that
directory on the run's device and mount, and keeps the run in that sweep
(`permissions_repaired`). The change makes the run young, so a later sweep
judges its whole tree; a dry run only reports `tree_unknown`.

No snapshot of other processes is taken. On this host an unprivileged user can
never read every process, so requiring one kept every run (see
[Process coverage](#process-coverage)). A run's contents are pytest's own
scratch: `.git` metadata, hard links (virtual environments) and sockets or
FIFOs inside it keep nothing.

The run is still kept, with its reason in the report, when:

- its lease is unreadable (`lease_unreadable`), names another run
  (`owner_liveness_unknown`), its owner is alive (`live_owner`) or the owner's
  liveness cannot be read;
- a parsed lease exists but its lock is missing (`lock_missing`);
- the tree has a mount point or a foreign owner, or cannot be read;
- it is a registered worktree, or the worktree probe failed;
- the entry is a symlink or not a directory;
- its namespace is a symlink, not owned by the agent user or not private
  (`namespace_untrusted`, counted as an error).

With `--apply`, every proven folder is first renamed, never replacing
anything, into a locked holding directory inside its namespace. The held
folder must still be the same inode in the same directories, and its tree must
equal the fingerprint taken before the rename. Otherwise it is renamed back
under its own name. If the checks pass, the common descriptor-safe remover
deletes it. It refuses mount points and identity changes, gives a directory
owner rwx before emptying it, and renames back whatever a refused deletion
leaves. If the original name was taken meanwhile,
the folder stays in the holding directory as `restore_blocked`. A crash leaves
it there too. The next run returns it to its name, where it waits two more
hours.

A dry run reports the same decisions as `would_delete` and changes nothing.
Under `pytest_retention`, the `--summary` output includes
`would_delete_entries` and `would_delete_bytes` (dry run), `deleted_entries`
and `deleted_bytes` (allocated bytes actually removed), protected bytes and
counts by reason. It never includes entry names. Entries an earlier policy
left in the ledger quarantine keep their recorded recovery and purge path.
Invalid `LU_SCRATCH_SCAN_ROOT` configuration reports `scan_root_invalid` and a
nonzero exit while preserving the summary of any general temp-sweep actions
already applied. It never falls back to host roots. General temporary
directories keep top-level hard-link protection and save unpublished Git work
before quarantine; older entries without `git_checked` keep `purge_git_metadata`.

### Antigravity session scratch

The hourly default-root pass also checks each configured AGY home's `brain/<session>/scratch`.
Run `tmp_sweep --unattributed-scratch --summary` without `--apply` for `agy_scratch.count` and `gb`.
Allow 12 quiet hours after settled work, 24 without attribution. Conversation and transcript
activity protects the session. Their seven-day rule stays unchanged. Loose and Git-ignored
files join the verified 14-day recovery above with a member list. Purge follows next run.
For disk census add `{"name":"worker_scratch","paths":[],"retention_days":1}` on the homes' filesystem.
The census adds these folders itself, on the disk that holds them: a `worker_scratch` category on
another disk does not count them, also when its path contains theirs by name (`/` and `/home`).
On XFS and Btrfs copies can share blocks, so the categories can add up to more than the disk has in
use. The census then stays complete and reports the difference as `shared_excess_bytes`; on ext4 the
same sum is an error (`categories_exceed_used`).

### Other scratch

`tmp_sweep` considers only direct children of the temp root. With
`--unattributed-scratch`, an entry that no task owns is removed only when all
of these hold:

- It is a regular file or a real directory. Top-level symlinks, sockets, FIFOs and
  devices are kept, as are directories holding a device node, a bound or connected socket (`live_socket` / `special_file`), a held FIFO (`live_process`), or an unknown endpoint probe; a single-linked dead socket or idle FIFO proven unheld from kernel records (`/proc/net/unix`, `connect`, and a complete `/proc` holder scan) no longer keeps an ended scratch directory (see
  [Listening sockets](#listening-sockets)).
- The agent user owns the entry and everything inside it.
- The entry itself is older than `--scratch-age-hours` (default 24), and
  nothing inside it was written for `--scratch-quiet-hours` (default 24).
  Inode change time counts as a write. An archive extracted an hour ago
  therefore stays young, even though its files keep their old mtimes.
- Every live process could be inspected, and none has its working directory,
  an open file or a memory-mapped file at or below the entry.
- Every current task record could be read. No unsettled task names the entry,
  a path inside it, or the temp root itself in any path value, such as
  `runtime_tmp_root`, `worktree_path`, `cwd` or an environment value.
- The name does not start with `.`, `claude-`, `tmux-`, `ssh-` or
  `systemd-`, and it is not a harness runtime name (`codex-`, `gemini-` and
  the like).
- The entry is not managed scratch (`LU_SCRATCH_ROOT`, the runtime temp base,
  `TMPDIR`), not an external/registered worktree, has no `alternates` borrowers,
  no top-level hard link, no collected files, and is not a mount point; any Git
  repos inside have unpublished work saved and verified before quarantine.

An entry whose name maps to a dispatch task still follows the task rules from
#8755: it goes only once that task has settled. The scratch rule never
overrides a task that is still unsettled.

### Dispatched task scratch

Every dispatched worker gets `LU_TASK_SCRATCH=/var/tmp/<task-id>` in its
environment. For a workspace-write worker it is also `TMPDIR`, so Python's
`tempfile`, uv, Git and Node put their temp files there. Managed pytest
scratch keeps its own root and removal ([Inactive pytest
scratch](#inactive-pytest-scratch)). The supervisor creates
the directory before any launch check runs a provider command with it, and
records its identity as `task_scratch` (path, device, inode). Creation is
exclusive: an entry already at the name is never adopted, and the launch fails
as `task_scratch_unavailable`. The directory held after creation must be
empty, private (mode 0700), owned by the agent user and on its base's mount,
or the launch fails the same way. Read-only routes keep their boundary's
private `TMPDIR`, and seats and hooks outside a task keep their own. A path a
worker hard-codes, such as `/tmp/<name>`, is outside this scratch.

For a workspace-write task this scratch (`dispatcher/scratch.py`) is the place
for a worker's disposable output: scratch files, logs and saved command output. A task's
`batch_state/tasks/<task-id>.artifacts/` directory survives settlement for later readers.
The [retention pass](#what-runs) can reclaim it once the proof and age checks pass.

Settlement removes exactly the recorded directory, directly and without
quarantine, whatever the task's terminal status and even when the worktree is
kept. It needs fresh proof, from the run's own launch identity, that the
provider's whole process tree is gone. For a scope launch that is an empty
scope cgroup, which covers every descendant. The recorded unit must be the one
named for the task and its run nonce before either cgroup lookup, and a
recorded cgroup counts only as that unit's canonical path; anything else is
unknown and keeps the scratch. Another scope named for the same task and run
nonce (a re-dispatch that reuses the nonce gets a fresh unit token) that still
holds a process keeps it too. A fallback (non-scope) launch's tree is never
proven gone, so settlement never releases its scratch: it is kept for good
(`kept`) and left to `tmp_sweep`'s settled-task rule. The hourly unit also runs
`tmp_sweep --temp-root /var/tmp --settled-task-only`. This pass quarantines
and purges only settled-task scratch. When a settled task's directory matches
the exact canonical path, device and inode recorded in its `task_scratch`
field, in-tree test-fixture `.git` metadata, hard-linked files, FIFOs and dead
sockets do not block quarantine or purge, while registered worktrees, mounts,
foreign owners, bound sockets (`live_socket` / `special_file`), live processes
and task references still keep it. A socket is dead when the kernel refuses a
datagram `connect` to it, which it does only when no process in any network
namespace has it bound; every other answer keeps the tree. Directory hard links
do not block reclamation (outside links stay intact; top-level hard-linked files
stay kept). Git repos in ended scratch check external worktrees and `alternates`
borrowers, save and verify unpublished work under `<state-root>/batch_state/cto-scratch-saved/<YYYYMMDD>/` (`--recovery-dir`), re-verify before purge, set `purge_next_run` after twelve quiet hours under `/var/tmp` (outside `/var/tmp/lu`), protect collected files, and expire verified dated recovery dirs after fourteen days.

Rule of 2026-12-25 (operator decision, #3169): scratch, sockets, unpacked copies
and worktrees of a settled task go at its end, in the same step. What cannot go
then is named with its reason and tried again every hour. For the recorded
scratch this means:

- Settlement deletes it. A reason that can end (`retained`, `in_use`, `failed`)
  is recorded and asked again every hour.
- The sweep takes what settlement left once nothing in it changed for 12 hours:
  settlement may still be at work, or could not prove the provider or one of its
  services gone. One run moves the folder into quarantine and the next run
  repeats every check before deleting it. Entries from an older sweep or a
  manual run with a shorter `--min-age-hours` still wait for the usual
  quarantine window on their filesystem.
- Audio, PDFs and e-books of 1 KiB or more, outside package and build cache
  directories (`site-packages`, `node_modules`, `.git`, `.astro`, `__pycache__`,
  `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `.npm`, `npm-cache`,
  `pip-cache`), count as collected files unless their exact Git blob object
  (`blob <size>\0<bytes>`) is proven present in a local clone of one of our
  repositories without using the network (`tmp_sweep.unbacked_collected_files`,
  #3198). Unknown (an unreadable file or clone) keeps the file. At settlement,
  what can be made again goes immediately even when unbacked collected files
  remain: only the unbacked collected files stay at their path inside the
  scratch folder, while the rest of the folder is pruned. Whole-folder guards
  (a live process, bound socket, FIFO, mount point or changed folder identity)
  still keep everything untouched. Settlement records how many unbacked
  collected files stay; `tmp_sweep` keeps a folder with unbacked collected
  files as `collected_files` (`purge_collected_files` in quarantine) and names
  the task in its summary. Move the files to their store or commit them to Git.
  Settlement then deletes the remaining empty path in its next hourly run.
  Where settlement does not ask again (`kept`, `refused`), the sweep does:
  12 quiet hours after the move, then the two runs above.
- Placed write runs on peer servers record their `task_scratch` identity in
  the peer launch record before starting the provider, and settle their scratch
  on the peer by the same rule (checked against the peer's configured local
  clones) only after the peer unit and cgroup are proven gone and main has
  taken over declared artifacts (`hands_serve` `scratch-settle`, #3198). Main
  records the real disposition, reason and bytes on its task record. A lost
  connection or busy peer keeps the disposition retried (never `removed`) for
  the next hourly pass; the peer preserves scratch identity across run release
  in its tombstone and caches final outcomes for idempotent retry.

The pass leaves existing unattributed quarantine in place and skips
pytest retention. The common sweep protects the managed `lu` scratch
directory. Pytest retention checks Git worktree registrations against the
configured Git checkout root rather than a non-Git state root.
A recorded disposition is never taken as proof. Once
the provider is proven gone, when no task process is left to register another
service, settlement stops and checks every service the record and the
scratch's `task-services.txt` name, and a service not proven stopped keeps the
scratch.

The checks before removal keep the tree whole (`in_use`) when it holds a FIFO
or a socket that some process may have bound (including one in a `tmux-*` or
`ssh-*` directory; plain files and directories with those prefixes do not
count). A dead socket, by the same kernel check as in the hourly pass above,
keeps nothing: ended browsers and Python workers leave them behind. The tree
is also kept when
another process that `/proc` lets the agent user read holds any part of it as
its working directory, root, executable, open descriptor or mapping. Holders are matched by device and inode through the
process's view and each of its threads', never by name. A file also linked
from outside the scratch, such as a package cache's link, counts only when the
reference is not proven to come through an outside name. Once removal has
started, an I/O error can leave part of the tree: that pass records `failed`,
and the next pass checks and removes what remains.

The task record shows the result next to the worktree disposition:
`task_scratch_disposition`, `task_scratch_disposition_reason` and
`task_scratch_bytes`: the allocated bytes of the directories and of the files
whose every name lies in the scratch, measured before removal for `removed`,
`in_use` and `failed`, or the remaining allocated bytes when `retained` after
pruning regenerable files (none when that pass did not measure). The
dispositions are `removed`, `absent`, `retained` (the provider is not proven
gone, a service is not proven stopped, unbacked collected files stay, or a
placed peer could not be reached), `in_use`, `failed`, `kept` and
`refused`. The hourly settlement sweep retries `retained`, `in_use` and
`failed`, and a scratch a dead supervisor never settled; only the walk before
removal can refuse for good. Only the seven terminal statuses read as
finished, and a record whose fields are malformed is left as it is and never
stops the sweep. A directory the run did not record is refused, and so is a
changed identity, a symlink, a non-directory, an entry another user owns, one
on another filesystem or one with a mount below it. Removal never follows a
symlink, never leaves the scratch's device or mount, and makes unreadable or
unsearchable directories accessible to their owner before emptying them. A
scratch path longer than 72 bytes refuses the launch, since a Unix socket
below `TMPDIR` must fit the kernel's 107-byte limit. A refusal or failure is
recorded and never fails settlement.

Each running task has a fixed 2 GiB storage limit (`task_storage.limit_bytes` in `lu_machinery/config/task_log_retention.yaml`) across scratch, artifacts and logs on either host. `scheduled_worktree_cleanup.py` measures live tasks read-only (deduplicating hardlinks, excluding shared storage, exposing incomplete measurements) and in `--apply` alerts the active hygiene owner on overruns without touching live output or recovery.

Run `"$LU_PYTHON" -m lu_machinery.orchestration.scheduled_worktree_cleanup --task-storage-only`
on each host to preview local inbox recipients without publishing or writing state.
The hourly pass sends the task its three largest immediate subfolder names and
repeats only after usage doubles or three hours pass since the last notice.
Check the private receipt for unverified deliveries and incomplete measurements.

### Listening sockets

A listening Unix socket never appears as a path in `/proc/<pid>/fd`, only as
`socket:[inode]`, so the process scan cannot tell that a server still serves
from a directory. Deleting that directory strands the server: it keeps
running with no way for a client to connect. This is how a swept
`/tmp/tmux-<uid>` left the CTO seat unrestartable.

`tmp_sweep` therefore reads `/proc/net/unix` and treats every directory that
contains, at any depth the sweep would remove, a socket node bound by a
listener (flags word `00010000`, path column) as held. The bound path is
compared as written and as resolved. Any other bound path, a relative one or
an abstract `@name`, matches every socket node with the same final name,
because the table does not say which directory it is relative to; this can
hold a tree needlessly, never release one.

- A live listener is reported as `live_socket`, while a single-linked socket or named pipe proven unheld from `/proc/net/unix`, a kernel datagram `connect` probe, and a complete `/proc` holder scan (re-checked directly before quarantine and purge) no longer keeps an ended scratch directory.
- If `/proc/net/unix` cannot be read, its header is not the expected one, it
  has no row or does not end in a newline (a truncated read; a live host
  always has Unix sockets), or any row does not parse, the answer is unknown
  and a socket tree stays `special_file`. Hosts without `/proc/net/unix`, such
  as macOS, remove nothing here.
- The name exclusions above stay: `tmux-*`, `ssh-*`, `claude-*`, `systemd-*`
  and dot entries are never candidates, listener or not.

A socket bound without listening (stream, seqpacket or datagram) or still named
in `/proc/net/unix` is kept as `special_file`, as is any device node or an
unreadable process scan (`liveness_unknown`).

### Process coverage

For the general temp scratch above, the sweep reads `/proc/<pid>/cwd`,
`/proc/<pid>/fd` and `/proc/<pid>/maps` for every process. Pytest scratch does
not use this probe; its owner is proven dead from its lease instead.
The kernel refuses some of these reads. Examples are other users' processes,
such as root daemons, and non-dumpable processes of the agent user, such as
its systemd manager or SSH sessions. A process that cannot be read could hold
any entry. Any refusal therefore makes the probe incomplete, and every
candidate in those classes is kept as `liveness_unknown`. Zombies and processes that exit during the scan hold
nothing.

The installed timer configures the read-only holder helper through
`LU_TMP_SWEEP_HOLDER_PROBE`. A successful helper run augments the sweep's
process view. The output is a stream of NUL-terminated PID, kind and path
records, and the sweep validates the whole stream. The first helper version
printed only paths in `/tmp`, `/var/tmp` and `/dev/shm`; the current one prints
every held path, including process roots and executables. For a location
outside those three areas, such as `--batch-state`, the sweep accepts the run
only when the output holds at least one path outside them. Otherwise it reports
`out_of_scope` / `location_outside_probe_areas`.

An interactive dry run needs the same helper binding (`LU_TMP_SWEEP_HOLDER_PROBE`)
to reproduce the timer's coverage. Without it, `holder_probe.outcome` is `unset`
and `process_probe_complete` stays `false` on any host with other users' or
non-dumpable processes. Check `process_probe_complete` and `holder_probe.reason`
in the summary. A failed helper run, malformed records or a location outside
the helper's coverage leaves the sweep dependent on the invoking user's process
view.

If `process_probe_complete` is `true` and `bytes_reclaimable` is zero, check
`by_reason` and `bytes_by_reason` for the retention decisions. `unattributed`
means the sweep found no matching task record. `git_metadata` and
`hardlinked_content` protect unrecorded or inode-mismatched trees, while
`live_socket` and `special_file` protect held or unclear socket/FIFO trees and device nodes. Use the ownership table to route those entries. See
[Persistent temp ownership](#persistent-temp-ownership).

**`partial_clone_incomplete`.** A bare partial Git copy (`--filter`) in
scratch has commits that no local clone of ours can prove as published, and
whose promised objects were never downloaded. The folder is kept untouched,
nothing is deleted, and the run stays green. After 14 days without a change,
`tmp_sweep` marks it `overdue` and counts it as an error so the alarm rings.
To handle it, find the folder by the `device` and `inode` in the summary's
`partial_clone_incomplete` list (`find /var/tmp -maxdepth 1 -xdev -inum INODE`),
and ask the listed `task` whether it is needed. To let the clean-up finish by
itself, fetch the missing objects in that copy once: `git -C COPY rev-list
--objects --missing=print --all | sed -n 's/^?//p' | git -C COPY cat-file
--batch-check` (`git -C COPY fetch` alone does not bring them). The next run
then saves the commits as a bundle and clears the folder (31 December 2026).

### Task coverage

The sweep reads every `*.json` record in the task directory. Superseded
`<task>.<stamp>.archived.json` runs claim nothing. If the directory is
missing or unreadable, or a current record is unreadable, malformed,
symlinked or names a different task, the inventory is incomplete. An
otherwise removable entry is then kept as `task_inventory_unknown`. An entry
that an unsettled task references by path is kept as `task_reference`.

### Safety mechanics

- The sweep never follows symlinks and never crosses a device or mount point.
  It refuses a temp root outside `/tmp`, `/private/tmp` or `/var/tmp`.
- Final deletion, at purge time, goes through the common reaper,
  `retention_engine.reap_attributed_temp`. That function removes directories
  with the descriptor-safe task-scratch remover. It unlinks files by
  descriptor after it rechecks device/inode identity, owner, hard-link count
  and mount state.
- Before any removal, `--apply` records a snapshot of every node in the entry
  (identity, type, links, owner, size, mtime and ctime), then reclassifies the
  entry; any difference keeps it as `proof_changed`.

### Consistency boundary: quarantine, verify, then delete

Removal crosses one defined boundary: a rename.

1. The sweep renames the proven entry, atomically and without replacing
   anything (`renameat2` with `RENAME_NOREPLACE`), into this run's quarantine
   directory: `.lu-tmp-sweep-quarantine-<random>` inside the same temp root,
   owner-only and locked for the run. The leading dot keeps it out of the
   sweep's own candidates. If the rename fails (`EXDEV`, `EBUSY`, `ENOENT`,
   permission), the entry stays where it is as `quarantine_failed`, with the
   error code.
2. After the rename, opening the old path fails with `ENOENT`. This is the
   standard behaviour of a temp cleaner: a process that still wants the entry
   by its old name finds it gone, just as if it had been deleted. No process
   can newly reach the entry by that name. The sweep then re-checks the
   quarantined entry in a fixed order:
   - the task inventory: complete, attribution unchanged, and no unsettled
     task names the old or the new path;
   - every process: working directory, open files and memory maps. A holder
     that opened the entry before the rename is found at its new path. Any
     process that cannot be inspected makes the result unknown;
   - the tree: the snapshot taken again must equal the one taken before the
     rename, node by node. Any write, truncate, create, delete or metadata
     change sets a node's ctime, so this is the recent-write check against
     the pre-rename state. Only the top-level ctime is left out, because the
     rename itself sets it. In its place the snapshot records the top-level
     entry's extended attributes and, for a regular file, a SHA-256 digest of
     its bytes, read without touching atime. A same-size rewrite with the
     mtime put back, through a descriptor opened before the rename, therefore
     still differs, whether it lands just before the rename or during the
     final process scan. A directory's contents are its descendants, whose
     ctimes are kept. An entry that cannot be read is unknown and kept.

   The order matters. A process that holds the entry during the process scan
   is found. A process that does not hold it at that point can no longer
   reach it, so any write it made happened before the scan and shows in the
   tree comparison that follows.
3. If anything is found or unknown, the entry is renamed back to its
   original name and kept with a `quarantine_*` reason. If that name has been
   taken in the meantime, the entry stays in the quarantine as
   `restore_blocked` and counts as an error; it is never deleted. Otherwise
   the entry stays in the quarantine (`quarantined`) for the retention
   window; nothing is deleted in this step.
4. At start, a quarantined entry with no ledger record (a run from before the
   ledger, or a lost ledger) is not deleted. There is nothing to re-verify it
   against, so it is renamed back to its original name (`quarantine_restored`
   in the report) and meets every check again as an ordinary candidate. A
   quarantine still locked by a live run is left alone. A dry run only lists
   such leftovers as `quarantine_leftover`. Ledgered entries follow the
   reconciliation rules below.

### Moving quarantine off tmpfs

For a system temp root on tmpfs, the sweep uses the rename above to close
the original path before copying. It checks free space before quarantine and
again before committing each copy. If the estimated allocation would leave
less than 15% free on disk, the entry stays put with `disk_space_low`.
An unknown, remote or memory-backed destination gives `disk_unavailable`.
The original root's sweep handles both new and older holds. The worker pass
over `/var/tmp` skips the private `.lu-tmp-sweep-transfer-*` directories,
even if its own ledger is empty.

A `copy` record names the private destination. GNU `cp -a` preserves links,
permissions and times. The sweep syncs files and directories and compares
both trees, including extended attributes, ownership, internal hard links and
SHA-256 of every regular file regardless of the ledger digest limit. It also
checks the source fingerprint again. The initial scan reports `copy_unsupported`
for sockets, files without owner read permission and hard links outside the
tree. This avoids repeating a doomed transfer every hour. A failed transfer
keeps an existing hold in place or returns a new candidate to its original
name if free. Only after a durable `copied` record can the common reaper
remove the source. The `relocated` record supplies the new path, device,
inode and change-time baseline under the same ledger ID.

Age alone never authorizes deletion. For example, an expired directory
containing unbacked collected files stays under `purge_collected_files`.
The sweep can transfer that directory intact after the other checks pass.
The next purge checks for collected files again. Use the dry run's
`rows` keyed by `ledger_id` alongside `quarantine --json` to distinguish a
hold from a deadline that has yet to pass.

Residuals outside the boundary: after the re-check, a process of the same
user could still open the entry by deliberately listing the temp root and
entering the sweep's own quarantine directory. A descriptor in flight inside
a Unix socket message belongs to no process and is invisible to any `/proc`
scan. Both are outside what the boundary observes, and stay residuals.

### Deletion ledger and quarantine

Code: `lu_machinery/hygiene/tmp_sweep_ledger.py` (ledger, manifest) and
`lu_machinery/hygiene/tmp_sweep.py` (passes and CLI).

**Where.** `$XDG_STATE_HOME/learn-ukrainian/tmp-sweep/ledger.jsonl`, or
`~/.local/state/learn-ukrainian/tmp-sweep/ledger.jsonl` when
`XDG_STATE_HOME` is unset (`--state-dir` overrides). The sweep refuses a
ledger directory under the temp root or inside the repository, so cleaning
the temp area never removes the record. Directory mode 0700, file mode 0600.
The summary shows the location as `ledger_path`.

**How it is written.** One JSON object per line, schema
`tmp-sweep-ledger.v1`. Each write opens the file with `O_APPEND`, writes one
whole record and calls `fsync`. Normal appends never rewrite prior records.
When an apply sweep releases its exclusive lock cleanly and at least 1 MiB can
be reclaimed from terminal entries (`purged`, `restored`, `returned`,
`missing`, `at_origin`), the ledger compacts each terminal entry into one
short `quarantine` line (`compacted: true`, `outcome`, path, owner, task,
timestamps, sizes, file count, reason) without its `manifest` or `xattr_paths`.
Held entries and relocated entries carrying copy residue stay byte-identical; damaged lines are kept verbatim and all their line numbers are named on stderr. Compaction writes a mode-0600 temporary file
in the ledger directory, calls `fsync`, replaces `ledger.jsonl` atomically via
`os.replace`, and syncs the directory. If a crash left
a torn last line, the next write first ends it with a newline, so it stays
one malformed line (`ledger_malformed_lines`) and never merges with a new
record. Apply runs and restores hold `ledger.lock`, so only one writer runs
at a time; a restore during a sweep is refused with exit code 1.

**How it is read.** The sweep reads the ledger line by line. It validates
large manifests in batches and keeps them compressed in memory. Each
verification can replay the full sequence of nodes. No cache survives
the command. Restore and the quarantine listing use the same compact
reader. Ledger inspection reads the original JSON lines. An unreadable ledger stops the pass. If a scheduled preview loses
its directory watch, later passes verify the previous bytes again. The
writer lock always disables preview reuse, even when the file looks
unchanged.

**Durability.** `fsync` on a file does not persist the directory entry that
names it, so every change to a directory entry is followed by an `fsync` of
the directory before any record says it happened: each newly created ledger
directory or ancestor (its parent is synced), the ledger file on creation,
each new quarantine directory (the temp root), every rename (its source
directory, then its destination), and every purge (the quarantine directory).
If a sync fails, the run stops with exit code 1 and the step stays
unconfirmed in the ledger; the next run reconciles it as below.

**What a removal records.** The `quarantine` record is written and synced
before the rename. It holds:

| Field | Meaning |
| --- | --- |
| `ledger_id`, `run_id`, `at` | Entry id (12 hex), the sweep run, UTC time |
| `original_path`, `quarantine_path` | Original and initial holding paths. A later `relocated` record gives the current holding path. |
| `owner_uid`, `identity` | Owner, and device and inode (a rename keeps them) |
| `kind`, `reason`, `task` | File or directory, why it was proven removable, owning task if any |
| `recorded_task_scratch`, `purge_next_run` | Present for a settled task's recorded scratch; the second one, that the next run deletes it |
| `allocated_bytes`, `total_bytes`, `file_count` | Disk use, sum of file sizes, number of regular files |
| `newest_mtime`, `newest_ctime` | Latest write and change anywhere inside (UTC) |
| `digest_limit_bytes`, `digest_skipped_files`, `manifest` | Per node: relative path (`.` is the entry), type, mode, mtime (ns); files add size and SHA-256, `digest_skipped_size` above the limit (default 64 MiB, `--digest-limit-mib`), or `digest_skipped_unreadable` for owner-owned regular files without read permission inside recorded task scratch (both counted in `digest_skipped_files` and reported as `unverified_digest_skipped` on restore); symlinks add their target |

Every later step appends a short record with the same `ledger_id`:
`quarantined` (re-verified after the rename, retained), `returned` (the
re-check found something; renamed back), `return_blocked`,
`quarantine_failed`, `purge` then `purged`, `purge_vetoed` or `purge_failed`,
`purge_kept_ambiguous`, `restore` then `restored` (or `restore_failed`), and
`reconciled` with an `outcome`.

**Reconciliation after a crash.** At the start of each apply run, every
entry whose last record leaves its location open is resolved by where its
inode actually is, and the result is appended. A step that stopped at a
directory sync looks exactly like one that finished, so before any record
that confirms a step the run syncs both directories involved again (the
quarantine directory, if it still exists, then the original's directory);
a failed sync stops the run with nothing recorded. Likewise the first record
of every run or restore is preceded by syncing the ledger directory and the
parent of each of its ancestors owned by this user on the same filesystem,
so a directory created by an earlier run whose sync failed is made durable
before anything is written into it.

- `quarantine` record but the inode is still at its original path: the
  rename never happened, `reconciled` / `at_origin`.
- `quarantine` record and the inode is in quarantine: it was never
  re-verified after the rename, so it is renamed back, `reconciled` /
  `returned` (or `return_blocked` while the name is taken; retried each run).
- `purge` record and the inode is gone: `reconciled` / `purged`. If it is
  still there, the purge pass retries it (see Purge).
- `restore` record: `restored` (verified now) if it is back at its path,
  otherwise `restore_failed`.
- Interrupted transfer before removal. With the source intact the sweep
  discards its private staging copy and retries normally. After removal it
  uses the proven destination. A partial source stays as `copy_residue`
  for inspection and the complete disk copy remains restorable. Conflicting
  evidence gives `copy_unresolved` and blocks automatic removal.
- A retained entry that vanished (for example, a reboot cleared a tmpfs
  `/tmp`): `reconciled` / `missing`.

A dry run changes nothing and lists such entries as `ledger_unreconciled`.

**Purge.** Before scanning for new candidates, each apply run checks entries
whose quarantine window has elapsed. The sweep and the `quarantine` listing
use the original ledger timestamp, including for entries already held. The
default window is 24 hours when the original temp root is on tmpfs and 7 days
on disk or when the filesystem type is unknown. An explicit
`--quarantine-days` overrides that default. An entry marked `purge_next_run`
skips the wait. The separate 14-day retention of saved Git work is unchanged.

If a manifest check outlasts the batch, the sweep repeats the borrower and
holder checks and verifies the content again before deletion. It refreshes
once. If this final verification also takes more than ten minutes, the
holder snapshot can be older than ten minutes when deletion starts.

Each entry must pass the same checks at its quarantine location. These include
a complete task inventory naming neither path, a complete process
scan with no holder, the tree safety facts, and every node still there
equal to its recorded manifest with no change time after the `quarantined`
record. The system's own temp cleaner also ages files out of the quarantine:
it deletes them and puts their directory's mtime back. So a missing node, and
a later change time on an unchanged directory that lost a child, do not count
as a write. Nor does a later change time on a file whose bytes still hash to
its record: `uv` links its cache files into environments, and each link added
or removed elsewhere moves the change time of the shared file. The manifest
records no extended attributes, so such a directory or file that has any is
kept, and so is a changed file without a recorded hash. Only then is
a `purge` record written, the common reaper deletes it, and a `purged`
record follows. Anything else keeps it with a typed reason
(`purge_live_process`, `purge_liveness_unknown`, `purge_task_reference`,
`purge_task_inventory_unknown`, `purge_recent_write`,
`purge_manifest_changed`, `purge_collected_files`, `purge_<tree reason>`,
`purge_refused`). A dry
run reports what would go as `would_purge`. Files above the digest limit
pass the manifest check on size and mtime; together with the change-time
check that is the purge's evidence for them.

If the final Git borrower check stops a purge before deletion starts, the
sweep records `purge_vetoed`. A confirmed borrower (`purge_borrowed_git_objects`)
returns the entry to `quarantined` only when it was in that state before
the immediately preceding `purge` for this entry and both records have the
same nonempty run ID. Once the borrower leaves, the next sweep repeats
the normal checks, even if the system cleaner has removed some files.
An incomplete borrower scan, a previously interrupted purge or an older
`purge_failed` record still requires the full proof below.

A purge that stopped part-way (`purge_failed`, or a crash after the `purge`
record) is retried under the same holder and task checks, and only if its
tree is provably untouched: every recorded node still present, equal to its
record, with no change time after the `quarantined` record, and nothing new.
That holds when the purge failed before deleting anything. Once it deleted
part of the tree, the directories that lost children changed, and the sweep
does not try to tell that change from anyone else's (an extended attribute,
say, is not recorded). The safe default wins: the survivors are kept, never
deleted on a guess.

**`purge_kept_ambiguous`.** Such an entry (also one whose tree cannot be
read) gets a `purge_kept_ambiguous` record and stays in quarantine with that
state. It is never purged automatically. Every apply run lists it as
`purge_kept_ambiguous`, counts it in `errors` (exit 1) and in
`quarantine_kept_ambiguous_entries`, until a person disposes of it, in
either of two ways:

1. Restore it (preferred): `.venv/bin/python -m lu_machinery.hygiene.tmp_sweep
   restore <ledger-id>` renames what survives back to the original path; the
   result reports `mismatch` and lists what is missing or changed (exit 1 is
   expected here). Inspect it there. Anything left becomes an ordinary
   candidate again, and a later run quarantines it with a fresh manifest and
   purges it after the window.
2. Remove it by hand, after inspecting it: delete the `quarantine_path`
   shown by `tmp_sweep quarantine`. The next apply run records the entry as
   `reconciled` / `missing`.

**Restore.** `restore <ledger-id>` works for a retained entry. It refuses if
anything exists at the original path. For a disk copy it first copies into
a private directory on the original filesystem, verifies and syncs it, and
records `restore_ready`. It publishes the verified copy or local entry with
`renameat2(RENAME_NOREPLACE)`, so a path created in between is never
replaced (`restore_failed`, `EEXIST`). It then compares the restored tree
with the manifest and reports `verification`, which the `restored` ledger
record carries too:

| `verification` | Meaning | Exit code |
| --- | --- | --- |
| `verified` | Every node matches and every file was hashed: byte-identical | 0 |
| `unverified_digest_skipped` | Every node matches, but files above the digest limit matched by size and mtime only, which cannot prove their bytes (`digest_unverified` lists them); `verified` is false | 3 |
| `mismatch` | Restored, but different (`mismatches` lists the paths) | 1 |
| `unreadable` | Restored, but the tree could not be read | 1 |

A refused or failed restore also exits 1; an unknown ledger id exits 2.

**Report fields.** `ledger_path`, `quarantined_entries` and
`bytes_quarantined` (this run), `quarantine_held_entries` and
`quarantine_held_bytes` (all retained entries for this temp root),
`quarantine_kept_ambiguous_entries` (retained entries waiting for a person,
see above), `purgeable_entries` and `bytes_purgeable` (dry run), `purged_entries` and
`bytes_reclaimed` (bytes actually freed this run). `projected_free_bytes`
includes only purges that free space on the original filesystem and the
estimated allocated bytes moving off tmpfs. `bytes_to_disk` sums those
transfers in preview or completed transfers on apply. The matching rows
carry `to_disk`. A dry run performs no copy, so a later copy failure or a
new hold can reduce the actual savings.

**Residuals.** A reboot can empty entries still on tmpfs. The ledger survives
and records missing entries. Confirmed disk copies survive a tmpfs reset.
A rewrite with identical bytes and the mtime put back, within one kernel clock tick after the `quarantined` record,
leaves no trace, but by definition it leaves the content unchanged. Above the
digest limit, a same-size rewrite with the mtime put back is not detected by
the manifest; the purge still sees its change time, and a restore reports
such files as unverified rather than identical.
Terminal entries drop their per-file manifests once compacted; rolling back to a release without `compacted` support fails closed on compacted lines during sweep reconciliation while still allowing held-entry restores.

### Run it by hand

```bash
# Dry run reproducing the timer's process coverage (counts, bytes, ledger, quarantine, pytest):
LU_TMP_SWEEP_HOLDER_PROBE="sudo -n /usr/local/libexec/lu-tmp-holders" \
  .venv/bin/python -m lu_machinery.hygiene.tmp_sweep --unattributed-scratch --summary
# Dry run of the persistent-temp settled-task pass:
LU_TMP_SWEEP_HOLDER_PROBE="sudo -n /usr/local/libexec/lu-tmp-holders" \
  .venv/bin/python -m lu_machinery.hygiene.tmp_sweep --temp-root /var/tmp --settled-task-only --summary
# Full local inventory (contains entry names; keep it out of public issues)
LU_TMP_SWEEP_HOLDER_PROBE="sudo -n /usr/local/libexec/lu-tmp-holders" \
  .venv/bin/python -m lu_machinery.hygiene.tmp_sweep --unattributed-scratch --json
# What was removed: by path substring, date or run
.venv/bin/python -m lu_machinery.hygiene.tmp_sweep ledger --path my-scratch --since 2026-10-01
.venv/bin/python -m lu_machinery.hygiene.tmp_sweep ledger --run-id <run-id> --json
# What is held now, with age, size and purge date
.venv/bin/python -m lu_machinery.hygiene.tmp_sweep quarantine
# Put one entry back
.venv/bin/python -m lu_machinery.hygiene.tmp_sweep restore <ledger-id>
```

### Hold a temp path

There is no hold list for temp scratch. Anything worth keeping does not
belong in the system temp area. To keep a path, do one of the following:

- Move it under `batch_state/` and, if it is evidence, add it to the
  retention list (see below).
- Keep a process attached to it, for example a shell whose working directory
  is inside it.
- Give it an excluded name prefix only when it really is harness or session
  state.

## The batch_state staleness report

`lu_machinery.hygiene.batch_state_retention` lists every top-level `batch_state/`
directory with no write for 7 days (`--stale-days`). For each one it shows the
allocated size and the date of the newest write. It skips `tasks/`,
`preserved/`, `reports/` and `branch-archive/`. It never deletes anything.
Unclassified state is retained. Explicitly declared disposable scratch can
expire through the existing sweep as described below. Quarantine directories
are excluded from this staleness report; the sweep ledger owns them.

### Explicit batch_state scratch expiry (#11365)

The scheduled tmp-sweep service runs a final
`lu_machinery.hygiene.tmp_sweep --batch-state --apply --summary` pass, including
through the data-volume guard dropin. An earlier pass that exits with a
failure is logged and does not stop this pass. If systemd stops the unit first
(see [What runs](#what-runs)), this pass may not run. Inspect without changing
anything:

```bash
.venv/bin/python -m lu_machinery.hygiene.tmp_sweep --batch-state --summary
```

This mode accepts only the repository's shared `batch_state` root. It cannot
be combined with `--temp-root` or `--unattributed-scratch`. New producers can
call `lu_machinery.hygiene.batch_state_retention.write_scratch_expiry(directory,
owner=canonical_task_id, purpose="disposable output")` before writing payloads.
The helper exclusively creates `.scratch-expiry.json` with a seven-day UTC
expiry by default. An explicit timezone-aware UTC `delete_after` is supported.
It never replaces an existing marker. Its record has this shape:

```json
{"schema":"batch-state-scratch.v1","owner":"exact-task-id","purpose":"disposable output","delete_after":"2026-11-04T00:00:00+00:00"}
```

Missing, malformed, symlinked or future metadata never authorizes removal.
The declared owner must match a current canonical task record in a reapable
terminal state with a valid completion time. Directory names confer no
authority. Unknown task/process/Git/mount state retains the entry. Holds,
tracked files, Git metadata, live processes, active task references and the
existing hard exclusions protect it. Writes or metadata changes after expiry
also retain it. A malformed hold list refuses the entire batch pass.

Eligible scratch enters recoverable quarantine and waits for the window on
that filesystem. Current holds, exact owner record, expiry
metadata, tracked files, liveness and tree integrity are checked again before
deletion through the existing guarded remover. The existing ledger commands
support inspection and restoration. Reports count allocated bytes, not file
lengths; unknown measurements remain null in item rows. The summary omits
item names and metadata. This pass does not run pytest cleanup a second time.

No existing producer is migrated by this change, and legacy directories are
not retroactively marked. The delivered scope is the expiry mechanism and its
fixture proof. #11365 remains open for producer adoption, archive rotation,
size/copy alerts, preserved-artifact corrections, recovery-input selection,
reviewed-unit rollout and operational evidence, owned by DevOps. The separate
branch-archive retention rule remains in force.

### Hold evidence in batch_state

Add an entry to `lu_machinery/hygiene/batch_state_retention.json`. Land it with a PR
that cites the issue the evidence serves:

```json
{
  "path": "batch_state/<dir>/<subpath>/",
  "reason": "Evidence for #NNNN.",
  "until": "#NNNN closes"
}
```

A hold anywhere below a top-level directory makes the report show that whole
directory as `held`, not `stale`. When the condition in `until` is met,
remove the entry. A malformed list makes the report exit with code 2, so a
hold is never ignored without notice.

### Dispatch stdout and stderr log expiry (#1206)

The [service](#what-runs) invokes task retention with `--scheduled`. Outside
the configured UTC hour the command exits without sweeping. During that hour
it reports only unless `LU_TASK_RETENTION_APPLY=1`. Preview the counts
and reasons without deleting anything.

```bash
.venv/bin/python -m lu_machinery.maintenance.task_log_retention
```

The command counts every entry in `logs`. It expires regular files named
`<task-id>.stdout.log`, `<task-id>.stderr.log`, their `.gz` compressed forms,
and `<task-id>.<run-nonce>.sources.jsonl` once the task family is past its
seven-day payload floor (`--min-age-days`, minimum 7) and unheld.

#### Refused starts and idle locks (#3198)

The report previews eligible removals. `refused_entries` counts records and locks
for refusals stored under a fresh random ID. A record and its eligible lock
count as two entries. `orphan_locks` counts idle locks with no record in
either store. Both counts are included in `eligible_entries`. The setting
`refused_age_days` in `task_log_retention.yaml` defaults to one day from
`finished_at` for records and from modification time for locks.

Early expiry requires a typed pre-start refusal, proof of settlement and a
model-stats row. `requested_task_id` must be null or a valid task name
different from the stored ID. A missing field, a record under its own name,
launch evidence, other runs or sidecars keep the usual rules.

A hold, active handoff or open pull request for either ID protects the
refusal even past the normal record age. The sweep checks the locked history,
removes the record first and keeps fresh, busy, nonempty or linked locks.
A later pass can finish an interrupted unlink.

The packaged `task_log_retention.yaml` sets `retire_refusals: true`. Apply mode
(`--apply`, or `LU_TASK_RETENTION_APPLY=1` with `--scheduled`) retires eligible
random-ID refusals and orphan locks. Before installing a release with this
setting, verify on every host that no process from a release older than
`0.1.169` still writes to the task store. That release added the lock-inode
recheck (#3874). An older writer waiting on a retired inode could race a writer
on its replacement.

To switch retirement off, set `retire_refusals: false` in `task_log_retention.yaml`
in the [runtime config override directory](runtime-config-layer.md). Verify the
override with `lu_machinery.config_layer check`.

#### Test folders in settled artifacts (#3198)

Settlement removes test folders inside `<task-id>.artifacts` once the provider
has stopped. Peer exports skip the same folders before applying transfer limits.
The existing retention pass checks older results under the task and archive
locks, even within the seven-day payload window. It checks every run of a
reused ID and respects retention holds. Missing settlement evidence, an
unverified result digest or an unreadable handoff defers cleanup.

The exact names are `site-packages`, `node_modules`, `__pycache__` and
`pytest-of-<user>`. A virtual environment must contain a regular
`pyvenv.cfg`. A name like `.venv` alone is insufficient. Loose wheels stay.
Links with matching names are unlinked without following them. Name a folder
or a file inside it in the final answer or the receiving task's handoff
to preserve the folder. Use the full path relative to the artifact root.

The task record's `test_artifacts` counts outermost folders and logical bytes
of their files and links. Nested matches count once. Missing counts mean no
receipt was recorded. The retention preview above reports `test_folders`,
`test_bytes`, `test_by_kind` and `test_deferred`. The field
`test_deferred_by_reason` breaks down deferrals by the check that stopped
cleanup, including missing or invalid answers and pending worktree cleanup.
The private dry-run receipt also lists bytes by kind and the ten largest
affected tasks. Keep it private.
These totals are separate from whole-entry expiry. Apply uses the existing
retention switch and also runs normal expiry. Removed test folders have no
recovery copy.

#### Backed-up results folders (#3198)

An off-by-default second rule lets `<task-id>.artifacts/` leave when a local
COMPLETE weekly backup manifest proves the folder can still be fetched back for
at least 28 more days. With the switch off, retention behaves identically to
the existing publication-only rule.

**Switch (off by default).** Opt in manually with
`--expire-backed-up-artifacts --backup-manifest <path>` (or
`LU_TASK_RESULTS_BACKUP_MANIFEST`). Scheduled runs (`--scheduled`) opt in only
when both `LU_TASK_RETENTION_APPLY=1` and
`LU_TASK_RETENTION_BACKUP_ARTIFACTS=1` (default `0`). Only the debt lead with
`claude-cto`'s yes switches it on.

```bash
.venv/bin/python -m lu_machinery.maintenance.task_log_retention \
  --expire-backed-up-artifacts --backup-manifest <path-to-manifest.json>
```

**Checks.** The sweep reads only the local manifest (`lu.offsite_backup.task_results.v1`,
no backup login, `O_NOFOLLOW`) and requires `complete: true`, `status: "COMPLETE"`,
`folders_pending: 0`, `incomplete_reason: null`, `folders_listed == folders_total == len(folders)`,
matching `tasks_root`, and a Sunday weekly snapshot at most eight days old,
measured from `snapshot_started`. Regenerating the list never resets this age.
Other manifests retain their 72-hour limit and cannot prove a weekly slot. Any
missing, unreadable, incomplete, wrong-root, invalid or stale manifest releases
nothing, exits `1`, and reports why in `backup_manifest=` and `held_by_reason=`.
A folder leaves as `backed_up_weekly` only when:

- Every task record is settled and present (`task_record_missing` keeps orphans).
  Whoever is not clearly a worker (`mode` in `read-only`/`workspace-write`,
  `rules_seat` absent or `"worker"`, no lead signs — never by task-name pattern)
  counts as a lead (183 days, `lead_too_recent`). Media use the same 7-day floor.
- Only `.artifacts/` waives mere tracker mentions; purposeful links
  (`driver_state.link`, `kind='task'`) still hold `.artifacts/`, and mere
  mentions still hold the record, order, answer and logs. Any living task
  order/record naming `<task-id>.artifacts` (`living_task_reference`) or
  unreadable/publishing handoff (`handoff_unreadable`) holds the folder.
  Under the task and archive locks, apply performs only the final verification
  and a non-replacing rename into `.backup-retire.<name>.<hex12>`; outside the
  lock it rescans living handoffs after the rename and again right before
  deletion, restoring the folder on conflict (`named_meanwhile` /
  `handoff_unreadable`, never overwriting if the original name was taken again
  meanwhile). Leftover staged folders after a crash are restored before
  inventory and re-judged like new candidates, never deleted unseen. Every scan
  reads every hot record and order again and asks again whether each worker that
  names the folder has ended; it remembers only what the same bytes said. An
  ended record whose order has already expired holds every folder if its worker
  is no longer proven gone. The last scan before a deletion asks about each such
  record; the earlier scans ask about one. On 2027-01-01 (45,000 files) a scan
  took about 2 s and the last one about 12 s, so plan about 17 s per folder. A
  retained record with compacted file rows inside `.artifacts/` also holds the
  folder (`record_evidence_in_artifacts`).
- The trusted writer checks the closed week's Restic slot and refuses ties.
  The manifest and folder must both have `weekly: true`, the same snapshot ID
  and identical Sunday start time (local offset), strictly after task completion
  and the newest file change. At least seven weekly slots must cover the daily
  policy. Both `kept_until` values must agree, fit that guarantee and leave 28
  full days from the sweep through the inclusive UTC date (`YYYY-MM-DD`).
  Only when both are absent does the computed policy date apply.
- With `excluded_entries_recorded: false`, the writer omits `excluded`. Otherwise
  an empty array is required. Malformed or nonempty arrays always hold the folder.
- Its `lu.dir_tree_sha256.v1` digest (UTF-8 byte order of relative POSIX paths),
  file count and bytes match, and are re-verified under the task/archive locks
  right before deletion. A mismatch counts once per folder as
  `backup_digest_mismatch` in `backup_artifacts.artifacts_held_by_reason`.
- Tasks ended before `2026-12-31T00:00:00Z` with >5 MB of film, sound, pictures,
  PDF (signature first, then extension) or unknown binaries stay
  (`media_lead_approval_required`) unless named in `--media-release-list` /
  `LU_TASK_RESULTS_MEDIA_RELEASE_LIST` (`task-results-media-releases.v1`) and
  free of `batch_state_retention.json` holds.
- With the switch on, the `.json` record stays at least as long as `.artifacts/`
  (`results_folder_present`).

**Private deletion log.** Before deleting a backed-up folder, `--apply` appends
and fsyncs mode `0600` JSONL (`event`: `"before"`, then `"released"` or `"failed"`)
to `<batch_state>/task_results_backup_deletions.jsonl` (`--backup-deletion-log` /
`LU_TASK_RESULTS_BACKUP_DELETION_LOG`) with `task`, `path`, `snapshot`, `time`,
`files`, `size` and `sha256`. Nothing cleans this log, and private task names
never enter the public journal line.

#### Lossless compression of settled logs (#3169)

[Check the settlement result](worktree-cleanup.md#logs-at-settlement) first.
A task can already have compressed logs before the maintenance pass.

An open tracker entry (`driver_state`) alone allows the sweep to compress
settled stdout and stderr logs under the usual age, size and checksum checks.
Any other hold keeps them raw. The tracker blocks expiry and keeps artifacts
loose. The one exception is
staged `.inputs`, which still expire on their own schedule. The
`task-retention-tracker` line and the private receipt count eligible logs
and their allocated bytes before compression. A log can qualify even if gzip
saves no space or verification fails. A withheld sweep reports `unknown`.
`compression.compress_tracker_logs` defaults to `true` when omitted. Set it
to `false` in `task_log_retention.yaml` to keep these logs raw on future sweeps.

The maintenance command separately handles older raw logs. It checks expiry
holds, settlement time and file modification time before compression. See
`.venv/bin/python -m lu_machinery.maintenance.task_log_retention --help` for the age
options. These switches control only the maintenance pass. Compression there
is **off by default** in manual runs (opt in with
`--apply --compress-logs`) and `--scheduled` runs (`LU_TASK_LOG_COMPRESS=0` by
default; requires both `LU_TASK_RETENTION_APPLY=1` and
`LU_TASK_LOG_COMPRESS=1`). Do not enable `LU_TASK_LOG_COMPRESS=1` in
production until every raw-log reader across `machinery`, `machinery-infra`,
and `learn-ukrainian` has been updated to read `.gz` via
`lu_machinery.common.task_log_io` (or an equivalent raw-first `.gz` fallback)
and deployed on both hosts.

Under `task_state_lock` and `task_archive_lock`, compression streams in 64 KiB
chunks into an exclusive `.compress.<task-id>.<pid>.<rand>.tmp` file (mode
`0600`), computes the raw SHA-256, verifies the complete `.gz` stream back to
EOF, preserves original timestamps, rechecks raw identity and records, and
publishes via atomic `os.link` (never overwriting a preexisting `.gz`). If a
different preexisting `.gz` exists (ID reuse), both raw and `.gz` stay intact
(`compressed_exists`); if an identical `.gz` exists from a crash after
`os.link` and before raw unlink, the next compression pass cleans any orphan
`.compress.*.tmp` links under lock, verifies the full `.gz` digest against raw,
and finishes unlinking raw.

Shared reader contract (`lu_machinery.common.task_log_io`): every lookup opens
raw `<name>` first via `safe_open_below` and falls back to `<name>.gz` only on
`FileNotFoundError` (never on `UnsafeEntryError` or permission errors).
Malformed, empty, truncated, or trailing-garbage `.gz` files raise
`CorruptTaskLogError(OSError)`; over-limit reads with truncation disallowed
raise `TaskLogTooLargeError(OSError)` (never `FileNotFoundError`); bounded
prefix reads (`allow_truncate=True`) preserve existing oversized-log
truncation semantics; optional `not_before` rejects stale prior-run `.gz`
files on ID reuse with `StaleTaskLogError(OSError)`.

Task IDs can share one pair of log names across runs. The sweep checks current
and archived records, including stamped copies, under the dispatcher locks.
Every matching run must be settled, free of retention holds, and proven to have
no live supervisor or provider. A batch-state evidence hold under `tasks/`
also keeps the logs. Missing or unreadable records, uncertain liveness, and
held tasks are counted by reason. Launched tasks without a scope lack proof
that their detached descendants exited. The default dry run and `--summary` both print a public
summary. For individual paths, use `--receipt` with a new private file and
`--code-sha` with the full commit of the running code. The receipt is available
only on an unscheduled dry run. Keep it private. An apply run unlinks eligible
files directly.

Each run first reads every keep source: open pull requests, the driver-state
tracker, open-issue lifecycle ledgers, release pauses, review receipts, the
batch_state hold list and the model-stats ledger. If one cannot be read, the
run deletes nothing and its journal line says `status=withheld` with
`withheld_source=<source>` and `withheld_error=<code>`. The code is a leading
`CODE:` token of the error (for example `DRIVER_STATE_DSN_UNSET`) or else the
error's class name, never its message. A withheld run every hour means the
store only grows: fix the named source. The driver-state source needs
`LU_DRIVER_STATE_DSN` in the unit's environment (host configuration, never
committed).

An entry a keep source never reads is skipped, not refused: a regular file in
the review receipts root or the lifecycle root, and a model-stats row that does
not parse (a torn line included). Skipping cannot free a task. A task is
deleted only when its model-stats row is present and, for a task that records a
review attempt, its review receipt too, so a skipped receipt or row keeps that
task (`review_receipt_missing`, `model_stats_missing`). Lifecycle ledgers are
read only from repository directories. A link or another file type in either
root still withholds the run.

#### Daily packing of settled `.artifacts` folders (infra #2484)

Once a day, at the configured nightly UTC hour when
`learn-ukrainian-tmp-sweep.service` invokes
`lu_machinery.maintenance.task_log_retention --scheduled`, it runs
`lu_machinery.maintenance.task_folder_pack` after the retention sweep
(applying when `LU_TASK_RETENTION_APPLY=1` unless `LU_TASK_FOLDER_PACK=0`;
default manual runs are read-only reports, pass `--apply` to pack). Daily
scheduling avoids repeating the ~615 MiB issue-lifecycle keep-set preparation
every hour while files age by whole days.

```bash
.venv/bin/python -m lu_machinery.maintenance.task_folder_pack
.venv/bin/python -m lu_machinery.maintenance.task_folder_pack --apply
```

- **Folder eligibility.** Only `<task-id>.artifacts` folders of settled jobs
  whose task records prove a terminal state ended at least 2 days ago (including
  `core`, `reviewer`, `research`, and `worker` seats). Coordinator and lead
  tasks (`turn-*`, `rules_seat: "coordinator"`, `start_page` starting with
  `"coordinator"`, `mode: "orchestrator"`, or any lead marker in
  `task_log_retention`'s `_LEAD_PRESENCE_KEYS`, `_LEAD_VALUE_KEYS`,
  `_LEAD_OPTION_KEYS`, `_LEAD_ROLES`), live or unsettled jobs, orphan
  folders, published-duplicate folders proven reclaimable by
  `regenerable_output.prove_reclaimable_artifacts` (left intact for nightly
  retention expiry), and held or kept families (`worktree_retention_hold`,
  `batch_state_retention.json`, open PRs, `driver_state`, open issue
  lifecycles, active release pauses) stay untouched using
  `task_log_retention._keep_set(..., include_stats=False)` (skipping
  `model_stats` backfill because packing deletes no records).
- **File packing.** Only own-user regular files with valid UTF-8 names of at
  least 32 KiB, single-linked, non-executable, not open (proven via Linux
  `F_SETLEASE`), outside `.git` and bare repositories, unchanged for 2 days,
  and not referenced by retained `compact_file_rows` / handoff readers. Each
  candidate is compressed with Python 3.14 `compression.zstd` to an exclusive
  temporary file (checking the 10-minute cap and backup window per chunk),
  checked for packed size at most 85 %, decompressed back and compared by
  SHA-256, given the original mode and timestamps, fsynced, placed beside the
  original as `NAME.zst` without overwriting an existing `.zst`, recorded in
  the folder's `PACKED.tsv` (`zstd -d NAME.zst` on line 1, then `name`, `size`,
  `sha256`), and only then unlinked. If a crash left both `NAME` and `NAME.zst`
  without a `PACKED.tsv` row, the next `--apply` run compares the unpacked
  SHA-256 against `NAME`, writes the row and removes `NAME` under the same
  locks and checks when identical, or leaves both untouched (`zst_exists`) when
  they differ. Incompressible files stay plain and are
  recorded by identity in `<batch_state>/task_folder_pack_skip.tsv` so later
  runs do not retry them unless modified. Readers needing transparent `.zst`
  fallback (such as `lu_machinery.ops.page_proof`, which reads packed order
  attachments via `read_artifact_bytes` and `PACKED.tsv`) can call
  `lu_machinery.maintenance.task_folder_pack.read_artifact_bytes`. Backup-expiry
  media detection (`lu_machinery.fleet.regenerable_output.dir_tree_digest`)
  inspects `.zst` files (including zstd streams without a `.zst` suffix, whether
  beginning with a standard or skippable frame) by their inner name, unpacked
  header bytes, and unpacked size (failing closed as media if a stream cannot be
  read), so the pre-rule >5 MB media hold remains active on packed WAV/media
  files.
- **Self-stopping and priority.** Runs count the 10-minute cap from program
  start (including preparation), do not run during the 23:15–01:00 UTC backup
  window, and lower themselves to nice 19 and Linux idle I/O priority.

## Claude worker transcripts (#3198)

Preview candidate files, `min_age_days`, and decimal GB with `.venv/bin/python -m lu_machinery.maintenance.session_transcripts`. Scheduled cleanup requires apply mode and `LU_SESSION_TRANSCRIPT_COMPRESS=1` (off by default).
The dispatcher must have started the Claude worker, and its own log must identify the session in an init event. The run must have ended at least `LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS` days ago (default `7`; whole numbers `2`–`30`; any other value changes no files and counts as an error with a message in stderr and JSON), and the transcript's last modification must fall within that run. Workers qualify with or without a parent task. Orchestrator sessions stay plain. Open files and files that cannot shrink may count in preview but stay plain.
Compression preserves mtime and verifies the archive before unlinking. If interrupted, plain takes precedence. Expiry settings stay unchanged.
Before resuming, set `archive` to the absolute `.jsonl.gz` path. With no existing plain copy, run `gzip -dk -- "$archive"` and wait for success. This keeps the archive.

| Reader | Older sessions and missing or stale input |
| --- | --- |
| Telemetry tokens, occupancy and session record compactions | Historical reads use the original name with gzip fallback on absence. Unreadable data gives unknown. Occupancy still checks sample age. |
| Context cost freeze and report | Seven-day scan and existing manifests use logical filenames, original byte counts and mtime. Changed or unreadable sessions are skipped. |
| Auto mode report | Scans older sessions once across both forms. Read errors propagate. Subagent files stay plain. |
| Context guard, CTO service, driver state, stop and start hooks, session canary | Live or resumable lanes stay plain even after long idle periods. No archive lookup for missing live identities. |
| Claude and ACPX adapters | Inspect their own run before settlement. Missing evidence stays unavailable. ACP sessions lack the native dispatch init record. |
| Codex adapter, dispatcher, watchdog, digest and native resume | Older rollouts stay plain. Native Codex 0.180.0 dropped a synthetic gzip-only session from thread/list and refused thread/read while the database retained its plain path. |

## uv cache size and growth (#10827)

The repository tool prints a status row for the private `lu-driver-status`
consumer. It measures allocated bytes with `du -skH`, shows growth against the
oldest sample inside the last 24 hours, and warns above configurable thresholds.
It never deletes cache content. Symlinks below the cache are not followed;
a symlink at the cache root is measured where it points.

### Keeper and status consumer contract

Host wiring is a follow-up owned by the keeper's owner, Infra. This PR supplies
the tool and contract only. It does not install a keeper callback or status row.
The installed keeper uses its configured `state_dir` for `state.json`; the
status consumer already reads that file. Use that same configured directory
for the uv history. Do not embed history in `state.json` or change its schema.

Set `KEEPER_STATE_DIR` to that configured directory and `PROJECT_PYTHON` to the
project interpreter. Run these commands from the repository root, or use the
absolute path to `lu_machinery/hygiene/uv_cache_status.py` with the same arguments.
These variable names are integration placeholders, not additional tool settings.

Exactly one owner, the keeper, records history on its own cadence, at most once
per tick and preferably every 10 minutes. It runs:

```bash
"$PROJECT_PYTHON" -m lu_machinery.hygiene.uv_cache_status --record-history --state-dir "$KEEPER_STATE_DIR"
```

The status script captures and prints the output of the read-only command:

```bash
"$PROJECT_PYTHON" -m lu_machinery.hygiene.uv_cache_status --state-dir "$KEEPER_STATE_DIR"
# For a structured consumer:
"$PROJECT_PYTHON" -m lu_machinery.hygiene.uv_cache_status --state-dir "$KEEPER_STATE_DIR" --json
```

Both invocations must use the same cache configuration. `UV_CACHE_DIR` selects
it explicitly; otherwise `XDG_CACHE_HOME` and uv's default cache rule apply.
`LU_DRIVER_STATUS_STATE_DIR` can replace `--state-dir`. The option takes
precedence. There is no implicit state directory. Recording without one refuses
with exit 2; an unconfigured reader shows `history unavailable`.

Default invocation and `--no-record` never create a directory, history sample,
lock or temporary file. Only `--record-history` writes. The keeper must not pass
that flag to status readers. Overlapping cooperative keeper invocations share
an exclusive lock, so they cannot lose each other's samples. The lock stays
in place between invocations and must not be removed while writers are active.

The keeper owns the directory's location and contents. Keep it and its ancestors
outside the configured cache, including directory aliases. Do not retarget,
move, hard-link or unlink them during an update. Preconfigured cache-relative
paths, symlinked state directories, and symlinked, multiply linked or nonregular
history and lock files refuse before writing. All operations use one opened
directory; temporary files are created exclusively beside history, independent
of `TMPDIR`. New directories use mode 0700 and files use 0600. Updates write and
sync a temporary file, atomically replace `uv-cache-size.jsonl`, then sync the
directory. Readers see a complete old or new history file.

### Output and limits

For example, `UV CACHE: 7.23 GiB, +0.40 GiB over 24h` reports the measured size
and growth. A shorter baseline names its actual span. Until a valid sample is
at least an hour old, output says `growth n/a (history building)`. Missing,
unreadable or unusable history says `growth n/a (history unavailable)` instead
of zero growth. The first successful keeper recording starts history-building.
Samples are at least 10 minutes apart; updates retain a week of history.
Malformed rows are ignored when other valid samples remain.

`LU_UV_CACHE_WARN_GB` defaults to 10 and `LU_UV_CACHE_GROWTH_WARN_GB` to 2.
Values are in GiB despite the setting names. Warnings apply strictly above the
threshold, including size warnings while history is unavailable or busy. Growth
warnings compare the measured delta over the displayed span, without
extrapolating a shorter baseline to a full day. No warning triggers deletion.

`LU_UV_CACHE_SCAN_TIMEOUT_S` defaults to 8 seconds. On timeout the tool kills
the scan process group and prints `UV CACHE: size unavailable (scan exceeded
8s)`. A failed measurement prints `UV CACHE: measurement failed (...)`.
Neither records a sample. `LU_UV_CACHE_LOCK_TIMEOUT_S` defaults to 2 seconds;
one deadline covers opening the lock, retries and acquisition. A busy writer
prints its measurement and `history busy (...); no sample recorded`.
Status states exit 0; unsafe configuration exits 2. A synchronous filesystem
call may outlast its deadline. Uninterruptible kernel I/O is not certified.

### Threat model and recorded race dispositions

The approved threat model is accidental misconfiguration and cooperative
concurrent writers. Restrictive permissions, directory descriptors and atomic
rename do not stop hostile same-user processes from relocating or aliasing
files. There is no guarantee against such mutation during recording. Hostile
same-user isolation needs a separate decision.

The four recorded race classes have these dispositions:

| Recorded reproducer | Disposition under the approved model |
| --- | --- |
| Retarget a parent symlink after directory validation | Operations stay relative to the directory already opened. A configured alias into the cache refuses at startup. Arbitrary same-user mutation remains outside the contract. |
| Move the open state directory into the cache during measurement, serialization or a resumed write | The descriptor follows the moved directory. This can still put writes into the cache and is excluded by the keeper ownership contract. Repeated location checks are removed. |
| Hard-link a lock or temporary file into the cache, including after a short write | Preconfigured history and lock hard links refuse. Adding aliases during recording can still expose a lock or further writes inside the cache and is outside the contract. |
| Hard-link and unlink the original name, including a decoy replacement | A single remaining link is no proof of safe location. Such mutation can still lock or write a cache inode, fail replacement, or publish a decoy. It is outside the contract. |

Dynamic tests cover configured aliases, atomic updates, cooperative writers,
concurrent read-only consumers, all four race classes during status reads, and
short-write alias reproducers that demonstrate the writer's excluded threat.
Those tests do not certify hostile same-user isolation. Exact-head review and
CI remain separate gates. The keeper's owner must wire the two invocations,
verify the real status row and cadence, and retain that host-side evidence.

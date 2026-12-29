# Primary-checkout dirt: audit and self-cleanup (#11253)

Dispatch v2 does not refuse a dirty primary checkout. Agents must still keep
the primary checkout read-only. The command-text
guard `guard-primary-checkout-write.py` blocks the writes it can read in a
shell command, but not what a launched script does: a script that `cd`s into
the primary checkout and then redirects to a relative path writes there unseen.

## What the write guard does not catch (#3910)

The guard refuses a command that it cannot decide only when the command can reach a
main folder. It can when it runs in one, or when its text names one: literally, with `~`,
through an environment variable or through `git-common-dir`. The folders between a main
folder and its worktrees count when the command uses Git, which works on the main folder
there. A read-only seat, and a session whose own folder is a main folder, keep every
refusal. So a write target that
comes only from a file or from the output of a program is no longer caught:
`for f in $(cat list); do rm "$f"; done`, run in a dispatch worktree, passes even when
`list` names a file of a main folder. In a driver session the audit hook below
(`audit-primary-checkout-dirt.py`) still reports such a write afterwards, if that main
folder is one it samples and Git does not ignore the path. It does not run in a dispatched
Claude worker; a write from there shows only as a dirty path in the main folder's
`git status`. The file rights of #3910 (main folders without write permission) close
this gap for good. They are merged but not switched on yet.

## Check status without writing

Run `git --no-optional-locks status --porcelain=v1 --untracked-files=all`.
On success, empty stdout means Git reported no changes. The command lists
individual untracked files and skips the optional index refresh. See
[git status](https://git-scm.com/docs/git-status#_background_refresh).

If you need a Boolean in awk, parenthesize the comparison. For example,
`awk '{print (index($0, "?") > 0)}'` prints `1` for a line containing `?`
and `0` otherwise. Without those parentheses, `print index($0, "?") > 0`
redirects the result to a file named `0` in awk's working directory.
The same ambiguity applies to `printf`. Quoting the program for the shell
still leaves awk to interpret `>`.

The source guard checks inline `print` and `printf` output to bare decimal
integers (`>` and `>>`) against the command's effective working directory.
It does not evaluate arbitrary destination expressions or load `-f` scripts.
Check the installed hook separately before relying on this protection.

## The audit hook

`agents_extensions/shared/hooks/audit-primary-checkout-dirt.py` wraps every
shell call:

- **Before the call** (PreToolUse) it records the `git status
  --porcelain=v1 -z --untracked-files=all` entries of each protected primary
  checkout that owns the call's cwd or the project directory.
- **After the call** (PostToolUse; on Claude also PostToolUseFailure, where a
  non-zero exit goes) it compares again. A path that is dirty now and was not
  dirty before is attributed to the call. The hook writes an attribution
  record and exits 2, so the agent sees the new paths, the command, the
  record id and the exact cleanup command.

Each record names its writer and the kind of checkout:

- `task_id` and `agent` come from the dispatcher's binding
  (`LEARN_UKRAINIAN_DISPATCH_TASK_ID`, `LEARN_UKRAINIAN_DISPATCH_AGENT`), and
  `x_agent` is `<agent>/<task id>`. Outside a dispatch they are `null`, and
  `x_agent` falls back to `LU_X_AGENT_TRAILER`. The report prints a `writer:`
  line when the task is known.
- `configured_primary` is `true` for the configured primary checkout or the
  product's primary checkout. It is `false` for any other checkout on a
  protected branch, such as a scratch clone a worker made, and `null` when the
  configuration cannot be read. A `false` record is reported as
  `MAIN-BRANCH CHECKOUT DIRTIED … not a configured primary checkout` instead of
  `PRIMARY CHECKOUT DIRTIED`. Triage only the second heading as dirt in a
  protected primary.

What it does not do:

- The audit chooses roots before the call. If the command changes into a
  different checkout outside that set, the audit has no before/after pair
  for it. A `cd` within a sampled checkout stays covered. A synthetic replay
  can explain a numeric file but cannot establish who wrote an existing one.
- It blocks nothing. The call has already run, and a failing snapshot never
  stalls a session. An internal error after the call exits 1, which the
  harness shows as a hook error.
- Paths that were already dirty before the call are never attributed to it.
- Git-ignored paths never appear, because `git status` omits them.
- The probe sets `GIT_OPTIONAL_LOCKS=0`, so it never rewrites the primary
  index.

## A late look on a busy server

A look is late when `git status` exceeds its 3 s deadline or the hook is ended
first. A late look refuses no call: the write guard has already answered, and
the audit can only name a write that has happened. It is not lost either:

- **Late before the call:** the comparison after the call names every dirty path
  and says that it may have been dirty before.
- **Late after the call:** the snapshot stays in the state directory. The next
  call in the same session that looks at that checkout names the paths that
  became dirty since, with the command of the late call.
- **No comparison at all** (the hook was ended before it started, the session
  ended or the call was refused): after 15 minutes, the next call of any session
  that looks at that checkout does the same.

The report is headed `PRIMARY CHECKOUT DIRTY after a late look`. It writes no
attribution record, only a `primary_dirt_named_late` line in `audit.jsonl`,
because the longer window does not prove which call wrote the file. The cleanup
command therefore refuses such a path. Check who wrote it before you remove it.

A snapshot older than 6 hours is deleted, and with it a comparison that nobody
made. If the hook is ended before it has read the host binding both before and
after the same call, nothing is on disk and a write by that call is not named.

## Wiring

- Claude: the `Bash` matcher in the deployed `.claude/settings.json`. Before the
  call, the snapshot is the last step of `claude-bash-guards` and runs only after
  every guard allowed the call. If it exceeds 10 s, the call runs; if it crashes, the
  call is refused.
  PostToolUse and PostToolUseFailure run `claude-audit-hook`, which is fail-open
  (no `onFailure`).
- Codex: `lu_machinery/agent_runtime/codex_hook_policy.py` takes the snapshot
  only after every PreToolUse guard has allowed the call.
  `lu_machinery/agent_runtime/codex_hook_entry.sh post-tool-use` runs the
  comparison for `Bash`. Codex runs PostToolUse after non-zero exits too, and
  its exit 2 replaces the tool result with the report.
- Dispatched Claude workers are not wired: their settings carry PreToolUse
  guards only, and they write in their own worktree.

## Cost

Each shell call runs two status probes for each checkout. The checkouts are
probed side by side. On the full repository (about 33,000
tracked files, clean tree), one probe measured 0.13–0.15 s and about 16 MB
RSS. The whole hook, interpreter start-up included, measured a median of
274 ms (max 329 ms) before the call and 198 ms (max 235 ms) after it, over 20
calls at load average 10 on 16 CPUs. On Claude the pre-call phase shares one
process with the PreToolUse guards. Each git probe has a 3 s deadline. A status listing more than 20,000
entries makes the call unauditable rather than slow. On 2026-12-24 at load 42 on
16 CPUs, one probe took 0.17–0.30 s on 29,319 tracked files, and 0.6–1.8 s at the
lowest CPU priority (`nice -n 19`): the wait is for a CPU, not for Git. The
untracked cache and the file system monitor are not used, because both need
changes to the primary's index or configuration and save at most about 0.1 s. Only new untracked files
are fingerprinted: at most 200 per call, and files are hashed only up to
8 MiB.

## Removing your own files

The report prints the command. Run the dry run first, then apply:

```bash
.venv/bin/python -m lu_machinery.hygiene.primary_dirt_cleanup --session '<session>' --record '<record>'
.venv/bin/python -m lu_machinery.hygiene.primary_dirt_cleanup --session '<session>' --record '<record>' --apply
```

The command removes a file only when all of these hold:

- the session's record exists and names a root that is still a protected
  primary checkout;
- the file was untracked when recorded and is untracked now;
- its path is relative, contains no `..` or `.git` component and passes
  through no symlink (`O_NOFOLLOW` at every step);
- it is a regular file whose device, inode, size, mtime and SHA-256 match the
  record;
- no other session's record claims the same file.

Everything else is refused and reported in the JSON output:

| Outcome | Meaning |
| --- | --- |
| `refused:tracked_entry` | a tracked change, which this command never touches |
| `refused:tracked` | the file became tracked after it was recorded |
| `refused:modified_since_attribution` | the file changed after it was recorded |
| `refused:claimed_by_other_session` | another session's record claims the file |
| `refused:symlink`, `refused:symlink_or_non_directory_in_path` | a symlink on the path |
| `refused:invalid_path`, `refused:primary_root_invalid` | a forged or out-of-root record |
| `refused:not_untracked`, `refused:not_a_fingerprinted_regular_file` | not plain untracked file content |

Exit codes: 0 means every entry was removable, removed or already absent; 1
means there is no matching record and nothing was done; 2 means at least one
entry was refused.

With `--apply`, the command appends one receipt per entry to `cleanup.jsonl`.
It never removes directories: Git does not report empty directories, so they
do not dirty the checkout.

Tracked changes need a deliberate restore, for example `git checkout --
<path>`; the primary-checkout guard allows that rescue form. Make sure nobody
else made the change first. Anything the command refuses still needs the
operator, as before.

## State

Records, snapshots, the `audit.jsonl` log and `cleanup.jsonl` receipts live under
`.agent/primary-dirt-audit/` in the configured runtime state root. Use
`LU_STATE_ROOT` for detached state. The `LEARN_UKRAINIAN_STATE_ROOT` alias can
name the primary checkout. When both settings are unset, the audit uses
`$XDG_STATE_HOME/learn-ukrainian/primary-dirt-audit/`, with
`~/.local/state` as the default base directory.

Directories are mode `0700` and files `0600`. The audit deletes snapshots
without a finished comparison after 6 hours and keeps records as the audit trail.

## Threat model

This is a safety net for honest-agent mistakes, plus attribution. A process
running as the same user can bypass it. It can skip the hooks, write between
two snapshots, or edit the state directory. Session binding is by knowledge of
the session id printed only to that session. It is not authentication.
Attribution is temporal: a path that appears while two calls overlap is
recorded for both, so the cleanup command refuses a file that another
session's record also claims.

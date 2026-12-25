# Cleaning old Fleet Comms message bodies (#12530, #2897)

The cleaning removes the body files of finished messages older than 30 days.
Every message row stays, with the digest and size of its body. A body stays
while anything still needs it: a younger message, an unread or expired
delivery, an open request or discussion, a job, a receipt or a review. The
full rule is the docstring of `_retention_candidate_sql` in
`lu_machinery/fleet_comms/artifacts.py`.

```bash
# Dry run: counts only, writes nothing
.venv/bin/python -m lu_machinery.fleet_comms retention
# Remove the bodies
.venv/bin/python -m lu_machinery.fleet_comms retention --apply
```

It can run while the message service works. It takes the store's write lock for
one batch of at most 50 bodies at a time and pauses between two locks, so other
seats keep sending and reading. The first run with `--apply` also builds two
indexes, once; senders wait for less than a second then, and readers do not wait.

The run starts no new batch after 15 minutes. Read these fields of its report:

| Field | Meaning |
| --- | --- |
| `removed`, `removed_bytes` | What this run removed |
| `skipped_recent_use`, `skipped_changed` | Bodies used in the last hour, or needed again since the run listed them |
| `stopped_at_limit` | `true`: the time limit ended the run. The next run continues; nothing needs repair |
| `longest_lock_seconds` | Longest time one batch held the write lock. Report a value above 0.2 to the machinery coordinator |
| `index_build_seconds` | Time for the two indexes, waiting for the lock included. Close to 0 after the first run |

A run that was killed needs no repair either: start it again. Exit code 0 means
the run ended normally, at the limit too. `retention refused: database is
locked` means another program held the store for more than five seconds; the
next run continues.

`--backup-dir <directory>` first copies every body to a directory outside the
store. The copies take the same space again, so use it only when the bodies may
be needed later.

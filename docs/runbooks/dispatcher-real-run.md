# Real run of the dispatcher

```bash
.venv/bin/python -m pytest -q tests/dispatcher/test_real_run.py
```

Run it after every change to the dispatcher and before review. It takes about 15 seconds. Use the environment of the
checkout you changed: the check fails if the interpreter would run another checkout's code.

## What it does

`tests/dispatcher/test_real_run.py` builds a throwaway host in the test's own directory: state, home, a small repository
and its origin. It then uses the real command line, twice:

1. A write task goes from order to settled result. The supervisor starts, the provider commits, pushes and replies, and
   settlement records the delivery and removes the worktree. Only the `claude` program is a stand-in.
2. A read-only order that names a file to write is refused, and leaves no task, branch or worktree.

Every command runs in bubblewrap without network. The host is read-only there, its binding under `/etc/machinery` is
hidden, and `/var/tmp` and `/tmp` are private. No login is visible to the stand-in through its home directory or
environment. The check also fails if a process of the task stays alive.

## When it fails

- `this interpreter runs another checkout's dispatcher`: use the environment of the checkout you changed.
- `bwrap: No permissions to create a new namespace`: you are already inside a sandbox. Run it outside, or name the
  merge-group run of this file as your evidence. A run that could not start is not a pass.
- Any other failure is a fault in the change until you have shown otherwise. The message holds the dispatcher's own
  error text or the field of the task record that is wrong.

## What it leaves out

The other providers, placement on a second server, reviews and pull requests, coordinator turns, the systemd scope of a
worker, and the read-only boundary, which cannot start inside another sandbox. The tests beside it cover those parts.

## Does it still find faults?

Undo an old repair in your worktree, run the check, see it fail, and restore the file. It was accepted on four:

| Repair undone | How the check failed |
| --- | --- |
| #1926: fetch `main` before the worktree is made | the task started from an old `main` |
| #2019: keep a reply sent as several messages | only the second part arrived |
| #3215: start an absent worktree registry empty | the order was refused with `FileNotFoundError` |
| #3291: accept any name of an outside resource | the change report was lost |

When a repair fixes a fault that this run could have met, extend the stand-in or the repository so that it does.

---
name: verify
description: Run verify_run for the api, sources, or host area, or one real task through the dispatcher, before commit and before enqueue when a change touches that area.
---

# Verify

One command checks the area a change can break. Run it from a machinery checkout. Repeat `--area` to check several at once:

```bash
.venv/bin/python -m lu_machinery.ops.verify_run --area api
```

| Area | Run when the diff touches | What must hold |
| --- | --- | --- |
| `api` | `lu_machinery/api/`, Monitor route or page contracts, dashboard HTML | every page-contract URL, concrete HTTP route-contract path and parameter-free GET answers in under 10 s with no 5xx; passing routes of 1 s or longer appear in the receipt's `slow` list |
| `sources` | the Sources server, its unit, or a caller of `verify_word` | the running server's `/health` answers within 1 s and one `verify_word` returns a VESUM match; no second process is started |
| `host` | `packaging/systemd/`, the loopback target, or a long-running unit | every unit in `Requires=` of `lu_machinery/packaging/systemd/learn-ukrainian-loopback.target` is `active` |

Pass means exit 0 and `"ok": true`. The JSON on stdout is the receipt (`--receipt PATH` also writes it). Do not commit it.

## Dispatcher

When the diff touches `lu_machinery/dispatcher/`, or code it calls to start, supervise or settle a task, run one real
task before you ask for review:

```bash
.venv/bin/python -m pytest -q tests/dispatcher/test_real_run.py
```

It takes a task from order to settled result with a stand-in provider, offline, and sees a bad order refused. Pass means
exit 0 with nothing skipped. Name the command and its result in the PR body and in `X-Verified`. What it leaves out, and
how to read a failure: [runbook](../../../../docs/runbooks/dispatcher-real-run.md).

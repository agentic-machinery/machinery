---
name: thread-rollover
description: Prepare or resume a durable task rollover, verify continuity, and archive a confirmed predecessor.
---

# Thread Rollover

Use the exact deployed `--agent` and `--harness` for the active runtime. Never
fork, continue, copy provider history, or select a task by title. The repository
owns the fleet-wide `task-identity.v1` envelope, transition plan, and receipts.
An app-capable adapter owns native create/title/archive calls; an unsupported
adapter records the shared carrier fallback and never claims a native rename.
Repo-local Python never writes provider state directly.

For the native CTO seat, use the workspace-exported `$LEARN_UKRAINIAN_PYTHON`
and the CTO procedures in the references below. Use the same DB lane `cto`
and registry stream `epics` from Claude and Codex. Provider handoff slots and
thread leases belong to their native harnesses.

## Choose the current phase

Read the relevant procedure before its commands; use repository-root command
paths. Do not load preparation mechanics merely to inspect or resume a packet.

| Current request/state | Read |
| --- | --- |
| Detect, inspect health, or resolve ambiguous packets | [Health and exact detection](references/health.md) |
| Prepare a replacement or repair an interrupted native intent | [Prepare and bind](references/prepare.md) |
| Read the handoff, resume and confirm the exact replacement | [Resume and confirm](references/resume.md) |
| Mint or score the native Codex CTO canary | [Codex CTO recall](references/health.md#codex-cto-recall) |
| Archive a confirmed predecessor or reconcile final cleanup | [Archive proof](references/archive.md) |

Preparation never authorizes cleanup. Exact replacement binding, lease confirmation and native identity/title readback
must pass before predecessor cleanup. Missing support,
unknown pin state, running tasks, or ambiguous evidence preserve the predecessor.
Never delete leases or infer completion from age, names, or a missing process.

---
name: "task-family-manager"
description: Inspect, rename, archive, restore, or clean an exact Codex task family using native tools and verified resource proofs.
---

# Task Family Manager

Identity comes only from exact task UUIDs and typed relations; titles are display text. The repository package plans and verifies, and the Codex
app tools make every task change. Never write Codex SQLite, call private app APIs, infer membership from similar titles, or treat an archive as
cancellation or proof of completion.

## Native tools

`list_threads` (with `pinnedThreads`), `read_thread` and `list_archived_threads` read state. `set_thread_title` renames one task and
`set_thread_archived` archives or restores one. Use `handoff_thread` and `get_handoff_status` only for requested handoff work, and
`navigate_to_codex_page` only when the user asks to open a task. Check the live tool schema before you claim a capability, page through inventories,
and use the returned IDs. An inventory proves neither family membership nor a batch receipt, so the local bridge reads SQLite back after every
change (`--db auto` finds a compatible database or fails closed; an explicit path also works). A missing tool is an unknown capability: say which
one and preserve the resources.

## Order of work

1. Read [manifest and inspection](references/manifest.md): exact family, planner preconditions, shared arguments.
2. Read only the operation you need: [rename](references/rename.md), [archive or finish-and-clean](references/archive-cleanup.md), or
   [restore and receipts](references/restore-receipts.md) (also for the final receipt).
3. Run commands from the repository root. Show the concrete preview before any change. Go one task at a time and stop on the first mismatch.

An existing user authorization stays valid; an unresolved identity, scope or proof stops only the action that depends on it. Never remove a resource
without the executor's exact ownership, lifecycle and cleanup proof.

**Preserved locally:** runtime packets, rollover leases and automations. Finish-and-clean needs a tool-backed terminal task `status`. A selected rollover
endpoint also needs `rollover_cleanup_eligible: "true"` and `rollover_cleanup_proof`; an `automation_id` needs `automation_cleanup_eligible: "true"` and
`automation_cleanup_proof`. Missing proof blocks cleanup. Even with proof the local executor records the retirement as deferred, because it does not
implement native retirement; live tool support does not bypass these gates.

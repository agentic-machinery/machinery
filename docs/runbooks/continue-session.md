# Inspect an ended agent

Use `dispatch session TASK` to investigate where a Gemini, Codex or Claude task stopped.
Run it on the dispatcher that holds the task record, including for a run placed on a peer.
Use the nonce from the original dispatch when the task name might have been reused.

```bash
"$LU_PYTHON" -I -m lu_machinery.dispatch session "$TASK"
"$LU_PYTHON" -I -m lu_machinery.dispatch session "$TASK" --run-nonce "$NONCE"
```

The first line gives the provider and final task status. The numbered lines follow the
saved events in order. For example, a file change that started just before a timeout
might have no completion event. Check the delivered files before relying on that change.
A provider can report a result even if the dispatcher later refused the delivery.

The task record must name its own stdout log. The command can read its compressed copy or the log
imported from a peer. A bound review has only its recorded tool calls. The log can
cover just the last launch after a retry. A missing event does not prove that an
action never happened. Unknown tools get a generic label. The timeline omits prompts,
replies, reasoning, paths, command arguments, tool output and account details.

Exit 2 means there is no trustworthy timeline to print. Check the task ID, nonce and
terminal status. An interrupted last line can be skipped. A missing or unreadable log,
a conflicting session ID, or a stream over 128 MiB, 4 MiB per event or 20,000 steps
prevents display. The command never opens a provider home or starts an agent.
A readable timeline alone cannot establish that the session can still resume.

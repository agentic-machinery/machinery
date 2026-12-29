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

## Ask an ended agent one more question

Use `session` to read the recorded steps. To send a follow-up, the CTO or
the live run that started the task can supply one UTF-8 message file.
Use the task ID and run nonce printed on separate lines by `continue` for the wait.

```bash
"$LU_PYTHON" -I -m lu_machinery.dispatch continue "$TASK" --message question.md
"$LU_PYTHON" -I -m lu_machinery.dispatch wait "$NEW_TASK" --run-nonce "$NEW_NONCE" --timeout 600
"$LU_PYTHON" -I -m lu_machinery.dispatch status "$NEW_TASK"
```

The new task has its own output and a `continued_from` link. It uses the original
program, model, account, server and permissions in a fresh checkout. A branch
review checks the current head again. Sealed review attempts cannot be reused.
For another question, use the latest ended task ID.

A running task, a missing or expired session, an unavailable account or server,
unknown context size, or more than 400,000 context tokens prevents launch.
Wait for a running task or restore the original account or server before retrying.
Each source run allows one follow-up. If the new task fails during setup before
it can answer, or the conversation is gone or too large, start a new dispatch
with a summary.

### CTO check after release

Repeat the commands above for one ended task each from Gemini, Codex and Claude.
Choose tasks with a harmless detail known only from the conversation. Ask for
that detail without giving the answer or allowing tools. Check the reply and
steps, compare both records' session ID, account, server, mode and paths,
and confirm the original result is unchanged. Record the three outcomes
without publishing the conversations.

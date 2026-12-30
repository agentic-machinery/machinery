# Move a driver seat to another CLI

Use this guide for an authorized change of CLI on the same stream. Start with
the approved successor command, expected stream and inbox slot, and the
predecessor's shell pane. Check the [current work rules](../../agents_extensions/shared/rules/core.md)
for routing, continuity and lease ownership. The launcher owns the stream
lease. A delivery fence covers one message.

## 1. Save the predecessor's durable handoff

Drain the driver's own inbox. Follow the [handoff procedure](../../agents_extensions/shared/skills/thread-rollover/SKILL.md)
for the current seat. Verify the durable lane note before quitting. Record
what was applied, each unfinished order's original ID, the workers and their
waits, review and CI state, blockers and the next action. Keep the handoff
receipts with the stream identity. If the handoff is incomplete, keep the
seat open until the missing work is recorded.

## 2. Quit natively and wait for the predecessor's fenced exit

Use the current CLI's native quit command. Wait for the shell prompt and
`DRIVER_SCOPE_EXIT` with `rc=0`. Match the exit to the predecessor's launcher
and exact lease using its receipts. The marker identifies the lane and exit
status but carries no lease identity. Confirm release through the stream
authority before continuing.

## 3. Verify the successor dry run before a real launch

Check the approved driver launcher's `--help`. In the same shell, prefix the
approved command with `LAUNCHER_DRY_RUN=1` for this invocation only. Require
exit status zero. Compare the reported stream, harness, slot and proposed
arguments with the authorized move. A dry run previews the route without
claiming a lease. Check health and authorization separately.

On a primary checkout, the real launcher verifies the installed agent
extensions before it starts a provider. The dry run only previews this
check. If verification fails, keep the successor stopped. Reconcile any
missing or changed files with the release owner. The owner can then run
the deployment command printed by the launcher. On a locked checkout
the command restores the lock even if deployment fails. Retry the launch
after a successful repair.

## 4. Type the real launcher into the existing shell pane

Run the same command without the dry-run prefix, in the foreground. Keep the
shell alive for the next handoff. Let the launcher establish the new session
and lease. Use only its identity and transcript. Stop if startup or handoff
loading fails.

## 5. Restore open orders to the new authority inbox slot

Read the lane note first. Match the launcher's registered slot to the dry run
and confirm the new holder. The authorized sender checks each unfinished
order against its recorded outcome before sending it again.

Use the bound project interpreter for the current command syntax and
delivery examples.

```bash
"$LU_PYTHON" -I -m lu_machinery.fleet_comms channel publish --help
"$LU_PYTHON" -I -m lu_machinery.fleet_comms deliveries --help
```

For ordinary orders, publish to the exact new slot on the original channel.
Preserve the kind, body, references, conversation, correlation and deadline.
Use a fresh idempotency key for each new delivery. If the receipt is lost,
retry only the identical publication with that key. Confirm the receipt and
record the returned message and delivery IDs beside the original ID and
remaining criteria before acknowledging the source.

Follow the [supervisory procedure](session-supervisor.md#supervisory-event-integration)
for wake or restart requests. Keep their original recipient and generation.
Leave consumption to the supervisor. Stop if the supported path would drop
a reference.

The successor uses its own launcher worker identity to receive from the new
slot. Check the returned delivery before acting. A successful single
`deliveries receive` with `"delivery": null` means there is no delivery to claim now. It
needs no acknowledgment. If the command fails, keep the order open and
check the recipient and worker identity before trying again.

For each delivery, check prior effects, apply only the
remaining authorized work and record the verified outcome. Acknowledge that
delivery with its returned fence. Follow the
[delivery rules](../../agents_extensions/shared/rules/fleet-comms-coordination.md)
for batch handling.

## 6. Check the Grok model-table syntax

In a [Grok model table](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-shell/README.md#model-configuration),
[TOML quoting](https://toml.io/en/v1.0.0#keys) keeps a dotted name in one key.
`[model."grok-4.7"]` illustrates syntax only. Leave settings untouched.

## 7. Stop conditions

Stop at the first missing or conflicting check. A failed handoff, unknown
health, unconfirmed release, occupied lease or mismatched preview blocks
launch. A missing body or reference, unknown prior effect, stale fence or
unsupported supervisory request blocks delivery. Keep unresolved work in the
handoff with its owner and next action.

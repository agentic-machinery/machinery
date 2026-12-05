# Dispatch v2

## Proving a completed batch across orchestrator turns

A consumer that already has the batch reply and its expected bindings can call
`lu_machinery.dispatcher.lineage.prove` or run the CLI. Run it under a caller
authorized to read the dispatcher task store.

```bash
.venv/bin/python -m lu_machinery.dispatcher.lineage \
  --task-id "$BATCH_TASK" --run-nonce "$BATCH_NONCE" \
  --adopting-turn "$CURRENT_TURN" --adopting-run-nonce "$CURRENT_NONCE" \
  --stream "$EXPECTED_STREAM" --repository "$EXPECTED_REPOSITORY" \
  --target-sha "$EXPECTED_TARGET" --prompt-sha256 "$EXPECTED_PROMPT_DIGEST" \
  --result-sha256 "$REPLY_DIGEST"
```

To resume a round, the CTO puts this header on the LF-terminated first line of
the successor turn's launch brief. Copy the predecessor identity and receipt ID
from the dispatcher record for that run.

```text
Successor-of: <predecessor-task-id> <predecessor-run-nonce> <handoff-receipt-id>
```

The verifier hashes the stored launch prompt before reading each link and
matches the linked receipt against the predecessor's identity. It checks every
turn's stream and repository and requires a verified settlement before each
successor. The predecessor must have settled `done` with its matching receipt
or reached the dispatcher's verified `orchestrator_handoff` or
`orchestrator_blocked` disposition. A timeout cannot prove that settlement
verified the receipt. For a batch dispatched by the adopting turn, the proof
has an empty list of handoffs.

Pass the target and prompt digests from the expected batch and compute the
result digest from the reply the consumer will actually use. The CLI confirms
that the dispatcher settled the batch as `done`, checks its original parent
and target bindings, and hashes the stored prompt and result. It emits
`lu.dispatch.lineage-proof.v1` with the original parent, adopting turn, child,
handoffs and checked digests. The handoffs are ordered from the original
parent toward the adopting turn. Keep the existing reply schema, coverage,
verifier identity and round checks in the consumer.

See the [orchestrator turn runbook](../../agents_extensions/shared/skills/drive-epic/references/orchestrator-turn.md)
for how the dispatcher writes and verifies a turn's handoff receipt.

# ACP capability refusals

Ordinary `ask-*` calls use ACP shadow adapters. Native implementation dispatch
and toolful review calls use separate adapters. A failed ACP prerequisite does
not establish that native dispatch is unavailable.

Before choosing an ordinary ask lane, request the ACP routing snapshot:

```bash
curl -fsS 'http://localhost:8765/api/state/routing-budget?transport=acp'
.venv/bin/python -m lu_machinery.fleet.capacity_pick --transport acp --strict
```

The default routing snapshot and capacity picker remain scoped to native
`dispatch`; responses identify their `transport`. The ACP snapshot runs only
version/help checks, preserves native health as `dispatch_health`, and exposes
`health.scope=acp_cli_compatibility`. `eligible=false` excludes a lane from ACP
recommendations and numbered picks, including when every ACP lane is excluded.
An unavailable probe is unknown and ineligible. A successful compatibility
probe proves command compatibility, not provider authentication or quota.

Diagnose the first prerequisite error, not just the final missing command:

- `node_runtime_unavailable`: no installed Node runtime matches the repository
  `.nvmrc` contract. The adapter preserves this refusal instead of misreporting
  missing `root help`, `codex exec`, or provider `acp` capabilities.
- `cli_incompatible`: the resolved project-local ACPX or provider command does
  not expose the required flags. ACPX requires `json-one-shot-v1`; AGY requires
  `text-plan-sandbox-v1`; OpenCode-backed seats require `native-acp-pure-v1`.
- `adapter_refused`: another adapter prerequisite, such as a missing binary or
  pinned wrapper, failed. The ask command supplies the actionable stderr.

Inspect the resolved project-local dependency, not a global `acpx` on PATH.
Versions are telemetry; admission still requires the actual command surface.
Provisioning the required runtime or compatible CLI is an operator environment
action. Do not relax confinement flags or switch transports to conceal failure.
Each ACP snapshot probes again, so repaired dependencies can recover without
waiting for historical failure records to expire. Verify recovery with a bounded
ordinary ask and inspect its response before claiming the provider works.

## What a text-only discussion can do, by seat

A text-only ask or discussion gives the asked model no command, no web page and
no file. A seat that cannot be started that way is refused before the prompt is
sent. A seat without a row has no proof yet: do not rely on it being tool-free.

| Seat | Text-only ask or discussion | Test |
| --- | --- | --- |
| `codex` | Refused (`acp_adapter_incompatible`) | `test_codex_ordinary_ask_or_discussion_never_delivers_prompt_to_toolful_bridge` |

### Codex

**Ordinary Codex ACP is unavailable.** Asks, discussion legs and legacy shadow
calls are refused before launch. Even with passing CLI help checks, ACP routing
reports `eligible=false` and `acp_adapter_incompatible`. Do not retry through
another transport. Native Codex dispatch is unaffected.

The default discussion pair is Codex and Claude. Claude may still answer,
but the refused Codex leg prevents a complete discussion. Even if the
separate native Codex synthesis succeeds, the result is `PARTIAL_COMPLETE`.
Treat the available replies as partial evidence only.

ACPX permission and client capability flags cannot remove Codex shell, file
read or web tools, including tools from inherited configuration. The installed
CLI's experimental `ThreadStartParams` schema defines `isolatedDynamicTools`
at the top level. The pinned `codex-acp` bridge omits it in `newSession`.
`CODEX_CONFIG` supplies nested configuration and cannot set this field.
Keep ordinary calls closed until the bridge and CLI demonstrably enforce
tool isolation before any prompt, including on helper threads.

For a runner-authorized sealed review with a validated MCP configuration,
the Codex ACP adapter resolves the installed `codex` executable and passes it
to `codex-acp` through `CODEX_PATH`. Without that selector, `codex-acp` launches
its bundled Codex, which can lag native dispatch's model support. Invocation
metadata records the installed CLI version without pinning a release. For the
ACPX one-shot interface, supported Codex effort values are the default only:
omit `--effort`. Explicit values are refused instead of silently ignored.

Provider failures are classified from JSON-RPC error envelopes and structured
session metadata, including Codex `threadStatus: systemError` and terminal
`sessionFailure` errors. They produce a failed durable ask and a non-zero exit
even when the process exits zero or reports `stopReason: end_turn`. Assistant
text quoting the same error JSON or refusal remains an answer; its wording
does not establish a provider failure. Related: #9273.

Related: #7812. Ask parser option consistency is tracked separately in #7814.

# ACP capability refusals

Ordinary `ask-*` calls use ACP shadow adapters, except `ask-codex` and
`ask-agy`: ACP cannot start those seats without tools, so the command sends the
question as a read-only dispatch, says so in one line on stderr and prints the
answer. The same question under the same `--task-id` returns the answer of its
first run. `ask-cursor` is refused, because Cursor has no open model for
questions. Native implementation dispatch and toolful review calls use separate
adapters. A failed ACP prerequisite does not establish that native dispatch is
unavailable.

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

A text-only ask or discussion should give the asked model no command, no web
page and no file. The ACPX flags (`--deny-all --no-fs --no-terminal`) limit only
what the client offers; they do not remove the provider's own tools. A seat that
cannot be started without them is refused before the prompt is sent. A seat
without a row is not proven: do not rely on it being tool-free.

Without any tool, Claude Code still reads a file named as `@path` in the prompt
and runs its own commands from a prompt that starts with `/`. The launcher turns
both off for text-only talk.

A discussion that names a refused seat is refused before it starts, with the
reason. Name other seats with `--with`.

| Seat | What the asked model gets | Test |
| --- | --- | --- |
| `agy` | Nothing: refused before the prompt is sent, because AGY runs its web search even when its settings deny every tool (checked with 1.6.3). `ask-agy` uses a read-only dispatch instead. | `test_text_only_talk_with_a_seat_that_keeps_its_tools_is_refused_before_the_prompt` |
| `cursor`, `pool` | Nothing: refused before the prompt is sent, because no way to start these CLIs without their tools is proven. `ask-cursor` is refused too, because Cursor has no open model for questions. | `test_text_only_talk_with_a_seat_that_keeps_its_tools_is_refused_before_the_prompt` |
| `claude` | No tool: the launcher starts Claude Code with an empty tool list and without MCP servers, neither from the user's Claude settings nor from an ACPX config file. Only a sealed review keeps its read tools. | `test_claude_text_only_talk_cannot_run_a_command_read_a_file_or_open_a_page` |
| `deepseek`, `gemma`, `glm` | No tool: OpenCode runs the ask as its own agent, which denies every tool and has a new name for each launch, and reads no settings from the working folder. So neither the user's settings nor an MCP server gives a tool back. A fixed first line keeps a prompt that starts with `/` from running as an OpenCode command, which could run shell lines and read files without any tool. | `test_opencode_text_only_talk_reaches_nothing_whatever_the_user_allows` |
| `codex` | Nothing: refused before the prompt is sent. `ask-codex` uses a read-only dispatch instead. | `test_codex_ordinary_ask_or_discussion_never_delivers_prompt_to_toolful_bridge` |

A refusal has the code `acp_adapter_incompatible` in the adapter and in the
runner's telemetry. The seat shows as `eligible: false` in the ACP routing
snapshot, with that code when the shared ACP checks (Node, ACPX) pass.

## Codex adapter

**Ordinary Codex ACP is unavailable.** ACP asks, discussion legs and legacy shadow
calls are refused before launch, even when the CLI help checks pass. Native
Codex dispatch is unaffected.

The default pair of `fleet_comms acp-discuss` is Codex and Claude, so this
command needs another pair, for example `--with claude,deepseek`.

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

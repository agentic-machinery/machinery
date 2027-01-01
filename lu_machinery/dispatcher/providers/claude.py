"""Claude print-mode flags and terminal result events."""

import json
import os
import platform
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from lu_machinery.agent_runtime.sources_read_only import sources_server_path, sources_tool_sets
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.common.repo_root import product_root
from lu_machinery.dispatcher import store
from lu_machinery.dispatcher.environment import PLACED_BOUNDARY_KEY_ENV, write_boundary_scratch_tmp
from lu_machinery.dispatcher.providers import is_ukrainian_content_task, load_product_sources_server
from lu_machinery.dispatcher.providers.stream_json import SOURCES_SERVER, one_model
from lu_machinery.dispatcher.types import ClaudeProviderRefusal, Invocation, ParsedResult, TaskSpec, mcp_failure_counts
from lu_machinery.dispatcher.write_boundary import PLACEMENT_HOST_CONTEXT_ENV, sources_command
from lu_machinery.lib import rules_core

# Static permission profile from adapters/claude.py; account env belongs to core.
# Read-only Bash stays inside the whole-process write boundary. The supervisor sets
# LU_WRITE_BOUNDARY_BROKER before every provider build, including correction launches, and the
# launcher wraps the process before it starts. A nested per-shell bubblewrap cannot start, so
# every read-only build strips CLAUDE_CODE_SHELL_PREFIX and LU_REVIEW_SHELL_* whether or not the
# marker is already present (a dry-run prints argv only and never launches). The command denies
# below remain as defense in depth.
# Claude Code's own OS sandbox would do the same, but it needs socat on Linux and refuses to start without it.
# dontAsk still runs anything a loaded settings file pre-approves, and a worktree loads the main
# checkout's local settings file, so read-only runs --restricted: Claude Code then reads no
# user, project or local settings file (managed settings and --settings still apply) and drops every
# code-running tool and WebFetch that --tools does not name (https://code.claude.com/docs/en/cli-reference,
# "--restricted"; settings, "Lists merge instead of overriding"). The rules below are the whole policy
# once ``managed_policy`` finds no managed source. --restricted also skips CLAUDE.md, so the rules
# core that ``require_core`` checks is appended to the system prompt instead.
_READ_TOOLSET = "Read,Grep,Glob,Bash,WebFetch,WebSearch"
_MCP_SERVER_NAME = re.compile(r"[\w.-]{1,64}")
_READ_TOOLS = "Read,Grep,Glob,LS,WebFetch,WebSearch,Bash"
# Every run, read-only or workspace-write, gets the Sources MCP server explicitly, never from an MCP file of
# the task's worktree, whose change could turn it into a command: a read-only run, inside the boundary, names
# its fixed stdio command to the Sources relay (``write_boundary.sources_command``); a workspace-write run,
# on the host, takes the product checkout's own ``sources`` entry. Alone, as --strict-mcp-config drops every
# other server (#10074);
# --restricted would skip the project settings that approve .mcp.json servers anyway. Only the tools the
# server annotates read-only are allowed, so authors, judges and fixers can check their own words; the
# ones that persist fetched entries (sources_read_only.sources_tool_sets) are denied by name.
_SOURCES_SERVER = SOURCES_SERVER
# A placed read-only run whose product declares no Sources server loads no MCP server at all.
_NO_MCP_CONFIG = json.dumps({"mcpServers": {}}, separators=(",", ":"))
# Deepest JSON this module reads (json_depth): free-form provider output.
_JSON_MAX_DEPTH = 512
_WRITE_TOOLS = "Bash,Read,Edit,Write,Grep,Glob,LS,WebFetch,WebSearch"
_READ_DENIES = (
    "Edit,Write,NotebookEdit,Bash(git push *),Bash(git commit *),Bash(git merge *),"
    "Bash(git rebase *),Bash(git reset *),Bash(git tag *),Bash(git branch -D *),"
    "Bash(gh pr merge *),Bash(gh pr create *),Bash(gh pr comment *),Bash(gh pr review *),"
    "Bash(gh pr edit *),Bash(gh pr close *),Bash(gh pr reopen *),Bash(gh issue create *),"
    "Bash(gh issue comment *),Bash(gh issue edit *),Bash(gh issue close *),Bash(gh issue reopen *),"
    "Bash(gh api -X *),Bash(gh api --method *),Bash(gh release *),Bash(gh api -f *),"
    "Bash(gh api -F *),Bash(gh api --field *),Bash(gh api --raw-field *),Bash(gh api --input *),"
    "Bash(gh workflow run *)"
)
# Print mode ends with its final turn; no work may remain scheduled after it.
_BACKGROUND_DENIES = "Monitor,ScheduleWakeup,CronCreate,Workflow"
# A non-default account loads none of its login directory's user settings (hooks, permission rules,
# MCP servers, plugins; #10619): adapters/claude.py LABELLED_ACCOUNT_SETTING_SOURCES. The launch
# guard and ``claude auth status`` read the run's ``--settings``, so a labelled run always carries one.
_LABELLED_SETTING_SOURCES = "project,local"
_LABELLED_SETTINGS = json.dumps({"permissions": {"deny": _BACKGROUND_DENIES.split(",")}}, separators=(",", ":"))
# What a write worker's first request leaves out (docs/runbooks/claude-worker-start.md): a findings tool no
# dispatched session called, and the skills copied from the claude.ai account. A labelled run gets no copied
# skills, because its setting sources omit ``user``. A read-only run has neither, and a coordinator turn keeps both.
_UNUSED_TOOL_DENIES = "ReportFindings"
_NO_SYNCED_SKILLS_SETTINGS = json.dumps({"syncClaudeAiSkills": False}, separators=(",", ":"))
_BACKGROUND_ENV = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
_ADVISOR_OFF_ENV = {"CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1"}
# Opus 5.6 advises headless workspace-write workers on Haiku 5.5 only when the dispatch
# asks with --advisor opus (#12094, operator decision 2026-10-30). Every other run, read-only reviews and
# Opus included, keeps the advisor disabled. The advisor needs Claude Code's feature-flag fetch: the child
# environment is an allowlist that carries no telemetry opt-out, and the flag is silently inert if
# DISABLE_TELEMETRY is set (https://code.claude.com/docs/en/advisor). Claude Code has no call cap, so
# the worker brief limits consultations to two.
_ADVISOR_MODEL = "opus"
MODEL_SOURCE = "claude-stream-json"
# The managed sources --restricted keeps (https://code.claude.com/docs/en/managed-settings, "Where each
# mechanism stores the policy"): on Linux the files under /etc/claude-code, which env_sanitize checks
# as one root, and server-managed settings, cached in the config directory and fetched at start
# (https://code.claude.com/docs/en/server-managed-settings). ``claude doctor`` reports that fetch for
# the run's own credentials; only these outcomes mean no server policy can reach the run. The
# dispatcher is the run's parent and passes it no parent settings.
_REMOTE_NOT_FETCHED = (
    "not fetched — requires an Enterprise or Team subscription",
    "not fetched — no usable credentials",
)


def managed_policy(env: Mapping[str, str]) -> str | None:
    """Why managed policy could widen a read-only run in ``env``, or None when no managed source exists.

    Presence decides, not what a policy holds; a source whose state cannot be read counts as present,
    and an empty server-managed cache (``{}``) delivers no policy key.
    """
    from lu_machinery.agent_runtime.attempt_boundary import _claude_host_is_wsl
    from lu_machinery.agent_runtime.env_sanitize import claude_machine_policy_state

    if platform.system() != "Linux" or _claude_host_is_wsl(env):
        return "managed policy sources are checked on Linux only, not on this host"
    if (state := claude_machine_policy_state()) != "absent":
        return f"managed policy in /etc/claude-code is {state}"
    config = Path(env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME") or Path.home()) / ".claude")
    try:
        cached = json_depth.loads((config / "remote-settings.json").read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    except FileNotFoundError:
        cached = {}
    except (OSError, ValueError, RecursionError):
        return "the server-managed settings cache cannot be read"
    if cached != {}:
        return "the server-managed settings cache holds a policy"
    try:
        doctor = subprocess.run(["claude", "doctor"], env=dict(env), stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        doctor = ""
    remote = next((line.partition(":")[2].strip() for line in doctor.splitlines()
                   if line.startswith("Managed settings (remote):")), None)
    if remote is None:
        return "claude doctor did not report server-managed settings"
    if not remote.startswith(_REMOTE_NOT_FETCHED):
        return f"server-managed settings are {remote!r}"
    return None


def _sources_mcp_config(mode: str) -> str:
    """The strict MCP map: one Sources server, or none when the product declares none (the run goes on)."""
    if mode == "read-only":
        command, *args = sources_command()
        server = {"type": "stdio", "command": command, "args": args}
    else:
        try:
            servers = json_depth.loads((product_root() / ".mcp.json").read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)["mcpServers"]
        except FileNotFoundError:
            servers = {}
        server = servers.get(_SOURCES_SERVER)
    return json.dumps({"mcpServers": {_SOURCES_SERVER: server} if server else {}}, separators=(",", ":"))


def model_id(model: str) -> str | None:
    """The catalog id a ``--model`` value runs: a native alias (``opus``, ``haiku[1m]``) is its family's newest model."""
    from lu_machinery.agent_runtime.model_pause import _newest_claude
    from lu_machinery.review.model_catalog import canonical_model_id

    alias = model.strip().casefold().split("[", 1)[0].strip()
    if alias in {"haiku", "opus", "sonnet", "fable"}:
        return _newest_claude(alias)
    return canonical_model_id(model)


def advisor_eligible(model: str, mode: str) -> bool:
    """Apply the same native worker pin to option admission and provider launch."""
    from lu_machinery.review.model_catalog import routing_model

    return mode == "workspace-write" and model_id(model) == routing_model("execution_routing", "claude_advised")


def advisor_enabled(spec: TaskSpec) -> bool:
    """Whether this run gets the Opus advisor: a mechanical worker that asked for it.

    No settings file is read: a settings remap of the model is caught after the run, by ``identity_failure``.
    """
    return spec.options.get("advisor") == _ADVISOR_MODEL and advisor_eligible(spec.model, spec.mode)


def _advised_model_arg(model: str) -> str:
    """The ``--model`` value of an advised run: the approved catalog id, never a native alias.

    Claude Code maps an alias such as ``haiku`` through the project's ``ANTHROPIC_DEFAULT_HAIKU_MODEL``,
    so it may run another model than the one that earned the advisor; the id keeps its context suffix.
    """
    return model_id(model) + model[model.index("["):] if "[" in model else model_id(model)


@cache
def _claude_model_ids() -> frozenset[str]:
    """Catalog names safe to record, including historical models a fallback can report."""
    from lu_machinery.review.model_catalog import load_model_catalog

    return frozenset(
        name
        for model, spec in load_model_catalog()["models"].items()
        if spec["family"] == "anthropic"
        for name in (model, *spec.get("aliases", []), *spec.get("runtime_model_ids", []),
                     spec.get("routing_wire_ids", {}).get("native_claude"))
        if isinstance(name, str) and name
    )


def _reported_model(value: object) -> str:
    model = value.split("[", 1)[0] if isinstance(value, str) else ""
    return model if model in _claude_model_ids() else ""


def _usage_models(result: dict) -> set[str]:
    usage = result.get("modelUsage")
    if not isinstance(usage, dict):
        return set()
    return {
        _reported_model(entry.get("canonicalModel", name))
        for name, entry in usage.items()
        if isinstance(entry, dict)
    }


def _accounting_model_usage(entry: dict) -> dict:
    usage = {key: entry[key] for key in (
        "inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens",
        "webSearchRequests", "costUSD",
    ) if type(entry.get(key)) in (int, float) and 0 <= entry[key] < 2**53}
    if model := _reported_model(entry.get("canonicalModel")):
        usage["canonicalModel"] = model
    capacity = entry.get("contextWindow")
    if type(capacity) is int and 0 < capacity < 2**31:
        usage["contextWindow"] = capacity
    return usage


def _accounting_usage(result: dict, *, trustworthy: bool) -> dict | None:
    """Keep CLI totals and per-model usage alongside the aggregate token counters."""
    aggregate = result.get("usage")
    usage = dict(aggregate) if isinstance(aggregate, dict) else {}
    for key in ("total_cost_usd", "modelUsage", "claude_usage_unknown_reason"):
        usage.pop(key, None)  # Only the result envelope can supply accounting metadata.
    if not trustworthy:
        return {**usage, "claude_usage_unknown_reason": "unverified_terminal_result"} if usage else None
    cost = result.get("total_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 2**53:
        usage["total_cost_usd"] = cost
    models = result.get("modelUsage")
    if isinstance(models, dict) and models and all(
        re.fullmatch(r"claude-[a-zA-Z0-9._-]{1,80}(?:\[[a-z0-9]{1,8}\])?", name) and isinstance(entry, dict)
        for name, entry in models.items()
    ):
        # Keep each model even when some of its usage fields are absent.
        usage["modelUsage"] = {name: _accounting_model_usage(entry) for name, entry in models.items()}
    if usage and (result.get("is_error") or result.get("subtype") != "success"):
        usage["claude_usage_unknown_reason"] = "unsuccessful_terminal_result"
    elif ("total_cost_usd" in result or "modelUsage" in result) and not {"total_cost_usd", "modelUsage"} & usage.keys():
        usage["claude_usage_unknown_reason"] = "malformed_cost_report"
    return usage or None


def identity_failure(requested: str, attested: str | None) -> str | None:
    """Refuse missing evidence and execution on a different model, including same-family fallbacks."""
    expected = model_id(requested)
    if attested is not None and expected is not None and model_id(attested) == expected:
        return None
    return f"claude_model_identity_unverified: expected {expected or 'unknown'}, attested {attested or 'none'}"


def schema_argument(options: dict) -> str | None:
    """Check the digest-bound schema before putting its JSON in one argv entry.

    Claude Code refuses a top-level draft 2020-12 ``$schema`` meta-schema reference, so the
    argument is a copy without it. The canonical document, its digest and validation are unchanged.
    """
    from lu_machinery.dispatcher.output_schema import load

    schema = load(options)
    if schema is None:
        return None
    schema = {key: value for key, value in schema.items() if key != "$schema"}
    try:
        argument = json.dumps(schema, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise ValueError("claude_output_schema_unsupported: schema must contain finite JSON values") from exc
    # Linux permits at most 128 KiB including the NUL in one argument. Refuse before spawn.
    if len(argument.encode("utf-8")) >= 128 * 1024:
        raise ValueError("claude_output_schema_unsupported: schema exceeds the inline argument limit")
    return argument


def _coordinator_compact_window(spec: TaskSpec) -> int | None:
    """Return the per-turn autoCompactWindow for a dispatched Claude coordinator turn, else None."""
    if not spec.options.get("orchestrator_stream"):
        return None
    from lu_machinery.lib.context_profiles import resolve_coordinator_profile

    profile = resolve_coordinator_profile(spec.agent, spec.model)
    window = profile.get("coordinator_auto_compact_tokens") if profile else None
    return window if type(window) is int and window > 0 else None


def build(spec: TaskSpec, env: dict[str, str]) -> Invocation:
    from lu_machinery.agent_runtime.attempt_boundary import DEFAULT_CLAUDE_ACCOUNT, resolve_claude_budget_usd

    argv = ["claude", "-p", "--model", spec.model]
    if spec.effort is not None:
        argv += ["--effort", spec.effort]
    argv += ["--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk"]
    if spec.mode == "read-only":
        allowed_tools, denies = _READ_TOOLS, f"{_READ_DENIES},{_BACKGROUND_DENIES}"
    elif spec.mode == "workspace-write":
        allowed_tools, denies = _WRITE_TOOLS, _BACKGROUND_DENIES
    else:
        raise ValueError(f"claude: unsupported mode {spec.mode!r}")
    if spec.mode == "read-only":
        core = rules_core.source_path(rules_core.CORE_REL)
        argv += ["--restricted", "--tools", _READ_TOOLSET, "--append-system-prompt-file", str(core)]
        # Unconditional: the per-shell prefix is removed. Strip a planted one so Bash cannot
        # nest a second bubblewrap. The whole-process boundary is the supervisor's launcher.
        env = {
            key: value for key, value in env.items()
            if key != "CLAUDE_CODE_SHELL_PREFIX" and not key.startswith("LU_REVIEW_SHELL_")
        }
    slim_start = spec.mode == "workspace-write" and not spec.options.get("orchestrator_stream")
    if slim_start:
        denies += f",{_UNUSED_TOOL_DENIES}"
    prompt = spec.prompt_file.read_bytes()
    readers: tuple[str, ...] = ()
    writers: tuple[str, ...] = ()
    # A placed write uses the bound product's configuration. Never start a required run with an empty map.
    if (spec.mode == "workspace-write" and os.environ.get(PLACEMENT_HOST_CONTEXT_ENV)
            and is_ukrainian_content_task(spec.options) and load_product_sources_server("claude") is None):
        raise ValueError("claude_sources_mcp_unavailable: the product declares no active Sources MCP server")
    if spec.mode == "read-only" and os.environ.get(PLACEMENT_HOST_CONTEXT_ENV) and sources_server_path() is None:
        if is_ukrainian_content_task(spec.options) or b"mcp__sources__" in prompt:
            raise ValueError("claude_sources_undeclared: mcp__sources__ tools are unavailable")
        mcp_config = _NO_MCP_CONFIG
    else:
        mcp_config = _sources_mcp_config(spec.mode)
        readers, writers = sources_tool_sets()
    argv += ["--mcp-config", mcp_config, "--strict-mcp-config"]
    # runtime_context adds the existing .inputs directory. The result lives in the
    # launch's own task view, even on a peer where LU_TASKS_DIR is set only later.
    artifacts = spec.final_file.with_name(f"{spec.task_id}.artifacts")
    if spec.mode == "workspace-write":
        inputs = spec.final_file.with_name(f"{spec.task_id}.inputs")
        if inputs.is_dir():
            # Claude's Edit rule also covers Write. Absolute patterns start with //.
            denies += f",Edit(/{inputs}/**)"
        if spec.options.get("dry_run") != "True":
            with store._record_artifact_directory(artifacts, create=True):
                pass
    allowed_tools = ",".join([allowed_tools, *(f"mcp__{_SOURCES_SERVER}__{name}" for name in readers)])
    denies = ",".join([denies, *(f"mcp__{_SOURCES_SERVER}__{name}" for name in writers)])
    argv += ["--allowedTools", allowed_tools]
    argv += ["--disallowedTools", denies]
    if spec.mode == "read-only":
        # The boundary binds this ephemeral TMPDIR writable and deletes it on exit.
        # --restricted confines Read/Glob/Grep to --add-dir, so granting scratch lets
        # reviewers inspect captures, diffs and probes without touching <task>.artifacts/.
        placed_key = env.get(PLACED_BOUNDARY_KEY_ENV) or None
        argv += ["--add-dir", str(write_boundary_scratch_tmp(spec.task_id, placed_key=placed_key))]
        if spec.options.get("require_review_verdict") not in (True, "True"):
            # Non-verdict read-only runs (recon/audits) also inspect saved deliverables here.
            argv += ["--add-dir", str(artifacts)]
    else:
        argv += ["--add-dir", str(artifacts)]
    compact_window = _coordinator_compact_window(spec)
    if spec.claude_account not in (None, DEFAULT_CLAUDE_ACCOUNT):
        settings = _LABELLED_SETTINGS
        if compact_window is not None:
            settings = json.dumps(
                {
                    "modelSettings": {spec.model: {"autoCompactWindow": compact_window}},
                    "permissions": {"deny": _BACKGROUND_DENIES.split(",")},
                },
                separators=(",", ":"),
            )
        argv += ["--settings", settings, "--setting-sources", _LABELLED_SETTING_SOURCES]
    elif compact_window is not None:
        argv += [
            "--settings",
            json.dumps({"modelSettings": {spec.model: {"autoCompactWindow": compact_window}}}, separators=(",", ":")),
        ]
    elif slim_start:
        argv += ["--settings", _NO_SYNCED_SKILLS_SETTINGS]
    env = {key: value for key, value in env.items() if key != PLACED_BOUNDARY_KEY_ENV}
    env.update(_BACKGROUND_ENV)
    if advisor_enabled(spec):
        argv += ["--advisor", _ADVISOR_MODEL]
        argv[argv.index("--model") + 1] = _advised_model_arg(spec.model)
        env.pop("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", None)
    else:
        env.update(_ADVISOR_OFF_ENV)
    if (budget := resolve_claude_budget_usd(spec.claude_account, spec.options.get("max_budget_usd"))) is not None:
        # An API-key run is billed per token: cap it, and keep its cache for an hour, since a test run
        # between two requests can outlast the 5 minute default that print mode gives an API key
        # (https://code.claude.com/docs/en/prompt-caching). A read-only run is short, so it keeps the default.
        argv += ["--max-budget-usd", f"{budget:.2f}"]
        if spec.mode == "workspace-write":
            env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = "1h"
    if (argument := schema_argument(spec.options)) is not None:
        argv += ["--json-schema", argument]
    return Invocation(argv, prompt, env, None)


_EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"


@dataclass(frozen=True)
class ClaudeParsedResult(ParsedResult):
    retry_login: bool = False


def _unused(usage: object) -> bool:
    """Reject malformed accounting and any evidence of model or tool work."""
    if isinstance(usage, dict):
        for key, value in usage.items():
            if key in {"service_tier", "inference_geo", "speed"} and (value is None or isinstance(value, str)):
                continue
            if key == "iterations" and value in (None, []):
                continue
            if not _unused(value):
                return False
        return True
    return type(usage) in (float, int) and usage == 0


def parse(
    stdout: str, stderr: str, returncode: int, final_text: str | None, output_schema: dict | None = None,
) -> ParsedResult:
    result, error, overloaded = {}, None, False
    stream_clean, terminals = True, 0
    synthetic_billing_error = False
    saw_model_activity = False
    prework = True
    synthetic_expiry = False
    models: set[str] = set()
    answered: dict[str, None] = {}  # main-thread models by last answer, so the final one answered last
    final: list[tuple[object, list[str]]] = []  # (message id, text blocks) of each message after the last tool call
    # Runtime evidence for Ukrainian reviews: Sources tool calls whose result came back without error.
    sources_calls, completed = set(), set()
    mcp_failures: list[tuple[str, str, str]] = []
    for line in jsonl_lines(stdout):
        if not line.strip():
            continue
        try:
            event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            error = "claude: invalid JSON stream"
            stream_clean = False
            continue
        if terminals:
            # Anything after the terminal result (another result, an event) makes the stream untrustworthy.
            stream_clean = False
        if isinstance(event, dict) and event.get("type") not in ("system", "assistant", "result", "rate_limit_event"):
            prework = False
        if isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") != "init":
            prework = False
        if not isinstance(event, dict):
            error = "claude: invalid event"
            stream_clean = False
        elif event.get("type") == "result":
            terminals += 1
            result = event
            if event.get("is_error") or event.get("subtype") != "success":
                error = "claude: terminal result unsuccessful"
            # The structured HTTP status of the API failure, as in the 529 Overloaded result stream.
            overloaded = event.get("is_error") is True and event.get("api_error_status") == 529
        elif event.get("type") == "error":
            error = "claude: terminal error"
        elif event.get("type") == "system" and event.get("subtype") == "init":
            # The CLI reports each MCP server's start status; a failed server is an MCP start failure (#2466).
            servers = event.get("mcp_servers")
            for server in servers if isinstance(servers, list) else ():
                if isinstance(server, dict) and server.get("status") == "failed":
                    name = server.get("name")
                    if isinstance(name, str) and _MCP_SERVER_NAME.fullmatch(name):
                        mcp_failures.append((name, "initialize", "line"))
                    else:
                        mcp_failures.append(("unknown", "initialize", "unnamed"))
        elif event.get("type") in ("stream_event", "tool_progress"):
            saw_model_activity = True
        elif event.get("type") in ("assistant", "user"):
            if event["type"] == "assistant":
                message = event.get("message")
                model = message.get("model") if isinstance(message, dict) else None
                saw_model_activity |= model != "<synthetic>"
                if model == "<synthetic>":
                    synthetic_expiry = any(isinstance(item.get("text"), str) and _EXPIRED in item["text"]
                                           for item in _content(event))
                if "parent_tool_use_id" in event and event["parent_tool_use_id"] is None:
                    if model != "<synthetic>":
                        models.add(reported := _reported_model(model))
                        answered.pop(reported, None)
                        answered[reported] = None
                    synthetic_billing_error = (
                        model == "<synthetic>" and event.get("error") == ClaudeProviderRefusal.BILLING
                    )
            _final_turn(event, final)
            for item in _content(event):
                name, call_id, result_id = item.get("name"), item.get("id"), item.get("tool_use_id")
                saw_model_activity |= item.get("type") in ("tool_use", "tool_result")
                if item.get("type") == "tool_use" and isinstance(name, str) and isinstance(call_id, str):
                    if name.startswith(f"mcp__{_SOURCES_SERVER}__"):
                        sources_calls.add(call_id)
                elif item.get("type") == "tool_result" and isinstance(result_id, str) and item.get("is_error") is not True:
                    completed.add(result_id)
    text = result.get("result")
    text = text if isinstance(text, str) and text.strip() else None
    if text is not None and len(final) > 1 and "".join(final[-1][1]) == text:
        # The result holds only the last message. At the output limit the CLI has the main thread resume where
        # it stopped, so the reply is every message after the last tool call, as streamed (#2015).
        text = "".join("".join(parts) for _, parts in final)
    usage = _accounting_usage(result, trustworthy=stream_clean and terminals == 1)
    if (stream_clean and terminals == 1 and result.get("is_error") is True
            and (synthetic_expiry or (text is not None and _EXPIRED in text))):
        # Only a fixed diagnostic leaves the provider. A terminal refusal can follow real work.
        retry = (returncode in (0, 1) and prework and not saw_model_activity and not final_text
                 and result.get("modelUsage", {}) == {} and _unused(result.get("total_cost_usd", 0))
                 and _unused(result.get("usage", {})) and not result.get("structured_output")
                 and type(result.get("num_turns", 0)) is int and result.get("num_turns", 0) in (0, 1))
        return ClaudeParsedResult(None, usage, f"claude: {_EXPIRED}", retry_login=retry,
                                  mcp_failures=mcp_failure_counts(mcp_failures))
    switched = tuple(model or "unknown" for model in answered) if len(answered) > 1 else ()
    if overloaded and stream_clean and terminals == 1 and error == "claude: terminal result unsuccessful" and isinstance(result.get("result"), str):
        return ParsedResult(None, usage, f"claude: {result['result']}", rate_limited=True,
                            mcp_failures=mcp_failure_counts(mcp_failures), switched_models=switched)
    # A schema-bound run returns the receipt on structured_output. The result
    # string can be empty or a preamble; neither one is the receipt.
    if output_schema is not None and not stream_clean:
        error = error or "claude: event after terminal result"
    receipt = output_schema is not None and error is None and result.get("subtype") == "success" and result.get("is_error") is not True
    if returncode:
        error = f"claude: exited with status {returncode}"
        if output_schema is not None:
            # The exit error stays; the reply is still the receipt, never the result string, because a
            # workspace-write run's merged-delivery rescue checks this reply's content alone (#374).
            text = _structured_text(result) if receipt else None
    elif receipt:
        text = _structured_text(result)
        if text is None:
            error = "claude: missing structured output"
    # Terminal usage includes auxiliary calls. It corroborates the main thread only.
    resolved_model = one_model(models) if stream_clean and terminals == 1 else None
    if not resolved_model or resolved_model not in _usage_models(result):
        resolved_model = None
    error_code = None
    # Check the raw accounting fields before normalization can discard malformed values.
    raw_cost = result.get("total_cost_usd")
    api_error_status = result.get("api_error_status")
    if (
        stream_clean and terminals == 1 and result.get("is_error") is True
        and type(api_error_status) is int
        and not saw_model_activity and result.get("modelUsage", {}) == {}
        and (raw_cost is None or (type(raw_cost) in (int, float) and raw_cost == 0))
    ):
        match api_error_status:
            case 400 if synthetic_billing_error:
                error_code = ClaudeProviderRefusal.BILLING
            case 429:
                error_code = ClaudeProviderRefusal.RATE_LIMIT
            case 529:
                error_code = ClaudeProviderRefusal.OVERLOADED
    return ParsedResult(
        text, usage, error or (None if text else "claude: missing final text"),
        resolved_model=resolved_model, sources_mcp_call_count=len(sources_calls & completed),
        provider_terminal_error_code=error_code, mcp_failures=mcp_failure_counts(mcp_failures),
        switched_models=switched,
    )


def _structured_text(result: dict) -> str | None:
    """The terminal result's structured_output as reply text; None when it carries none."""
    from lu_machinery.agent_runtime.adapters._output_schema import has_submitted_payload

    structured = result.get("structured_output")
    if not has_submitted_payload(structured):
        return None
    return structured if isinstance(structured, str) else json.dumps(structured)


def _final_turn(event: dict, final: list[tuple[object, list[str]]]) -> None:
    """Keep the text of each assistant message after the last tool call, in stream order.

    The CLI streams one event per content block, so blocks of one message share its id. A tool call or
    tool result starts the reply again; the CLI's synthetic messages (API errors) are not the model's reply.
    """
    items = _content(event)
    if any(item.get("type") in ("tool_use", "tool_result") for item in items):
        final.clear()
        return
    message = event.get("message")
    if event.get("type") != "assistant" or not isinstance(message, dict) or message.get("model") == "<synthetic>":
        return
    texts = [item["text"] for item in items if item.get("type") == "text" and isinstance(item.get("text"), str)]
    if not texts:
        return
    if not final or final[-1][0] is None or final[-1][0] != message.get("id"):
        final.append((message.get("id"), []))
    final[-1][1].extend(texts)


def _content(event: dict) -> list[dict]:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [item for item in content if isinstance(item, dict)] if isinstance(content, list) else []

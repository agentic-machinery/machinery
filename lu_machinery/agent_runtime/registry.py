"""Agent registry — catalog of all agents known to the runtime.

Each entry describes how to reach an agent's adapter, its default model, cost
tier (for budgeting), capability tags (informational only; benchmark harness
will populate real scores later), and its resume_policy.

Resume policy is data-driven (see docs/design/agent-runtime.md § 6.3):

- ``bridge_only`` — Session resume allowed ONLY when caller is the bridge
  (multi-turn task_id messaging). Forbidden for delegate/dispatch. Claude
  and Gemini use it for cache warmth; Codex uses it to preserve its native
  conversation reasoning and compaction without exposing sessions to worktrees.
- ``never`` — No resume ever. Use this for agents whose sessions cannot be
  safely continued by the runtime.
- The runner enforces resume policy at its invocation boundary. This keeps
  bridge-only continuity out of delegate, dispatch, and consult worktrees.

Issue: #1184
"""

from __future__ import annotations

from pathlib import Path
from typing import NotRequired, TypedDict

from lu_machinery.config_layer import agent_defaults

# The machinery package's canonical import name is the (unresolved) name of the package
# directory this file is in. Adapter targets are always named under it, even when this
# registry is reached through the historical top-level ``agent_runtime`` alias, so every
# caller loads one module object.
MACHINERY_PACKAGE = Path(__file__).absolute().parents[1].name
_ADAPTERS = f"{MACHINERY_PACKAGE}.agent_runtime.adapters"


class _AgentMetadata(TypedDict):
    """Registry row shape."""

    adapter: str  # fully-qualified "module:ClassName" import path
    cost_tier: str  # "low" | "medium" | "high" | "unknown"
    capabilities: frozenset[str]
    cli_available: bool
    bridge_spawnable: NotRequired[bool]
    direct_only: NotRequired[bool]
    resume_policy: str  # "bridge_only" | "never"


class AgentEntry(_AgentMetadata):
    default_model: str | None
    default_effort: NotRequired[str | None]


_METADATA: dict[str, _AgentMetadata] = {
    "codex": {
        "adapter": f"{_ADAPTERS}.codex:CodexAdapter",
        "cost_tier": "medium",
        "capabilities": frozenset(
            {
                "code_writing",
                "code_review",
                "debugging",
                "adversarial_review",
            }
        ),
        "cli_available": True,
        "resume_policy": "bridge_only",
    },
    "codex-desktop": {
        "adapter": f"{_ADAPTERS}.codex:CodexAdapter",
        "cost_tier": "high",
        "capabilities": frozenset(
            {
                "frontend_design",
                "ui_review",
                "multimodal",
                "visual_inspection",
            }
        ),
        "cli_available": False,
        "resume_policy": "never",
    },
    "claude": {
        "adapter": f"{_ADAPTERS}.claude:ClaudeAdapter",
        "cost_tier": "high",
        "capabilities": frozenset(
            {
                "architecture",
                "review",
                "content_a1",
                "planning",
            }
        ),
        "cli_available": True,
        "resume_policy": "bridge_only",
    },
    "claude-desktop": {
        "adapter": f"{_ADAPTERS}.claude:ClaudeAdapter",
        "cost_tier": "high",
        "capabilities": frozenset(
            {
                "frontend_design",
                "ui_review",
                "multimodal",
                "visual_inspection",
            }
        ),
        "cli_available": False,
        "resume_policy": "never",
    },
    "claude-infra": {
        "adapter": f"{_ADAPTERS}.claude:ClaudeAdapter",
        "cost_tier": "high",
        "capabilities": frozenset(
            {
                "architecture",
                "review",
                "planning",
            }
        ),
        "cli_available": False,
        "resume_policy": "never",
    },
    "claude-monitor": {
        "adapter": f"{_ADAPTERS}.claude:ClaudeAdapter",
        "cost_tier": "high",
        "capabilities": frozenset(
            {
                "architecture",
                "review",
                "planning",
            }
        ),
        "cli_available": False,
        "resume_policy": "never",
    },
    "gemini": {
        "adapter": f"{_ADAPTERS}.gemini:GeminiAdapter",
        "cost_tier": "low",
        "capabilities": frozenset(
            {
                "content_writing",
                "content_review",
                "adversarial_review",
            }
        ),
        # V7 batch runner still invokes gemini-tools via runner; bridge discuss/inbox
        # routes gemini-family work through agy (model-assignment.md).
        "cli_available": True,
        "bridge_spawnable": False,
        "resume_policy": "bridge_only",
    },
    "grok": {
        # Native `grok` CLI seat (preferred Grok transport). Named by role
        # (native CLI), not model version — model is a swappable attribute
        # (currently grok-4.7, operator order 2026-09-22 / #8464). Historical
        # alias: "grok-build" (see agent_identity.SEAT_ALIASES); dual-READ
        # only, prefer-WRITE "grok".
        "adapter": f"{_ADAPTERS}.grok_build:GrokBuildAdapter",
        "cost_tier": "medium",
        "capabilities": frozenset(
            {
                "code_writing",
                "code_review",
                "debugging",
            }
        ),
        "cli_available": True,
        "resume_policy": "never",
    },
    "grok-build": {
        # PERMANENT alias for the native "grok" seat. Keep forever so old
        # X-Agent trailers, inbox rows, budget usage, and `--agent grok-build`
        # keep resolving. Prefer-WRITE is "grok"; this entry exists so bare
        # registry lookups of the historical key still succeed without every
        # caller remembering to normalize first.
        "adapter": f"{_ADAPTERS}.grok_build:GrokBuildAdapter",
        "cost_tier": "medium",
        "capabilities": frozenset(
            {
                "code_writing",
                "code_review",
                "debugging",
            }
        ),
        "cli_available": True,
        "resume_policy": "never",
    },
    "deepseek": {
        # OpenCode → first-party api.deepseek.com (deepseek-direct/*) is the
        # dispatch default (operator 2026-08-13): Flash default, --variant high.
        # Retired Pro model requests are refused.
        # Bridge asks (`ask-deepseek`) ride the acpx-deepseek-shadow ACP
        # seat on the same first-party opencode route. First-party DeepSeek is China-hosted →
        # CI runs are refused by the adapter.
        "adapter": f"{_ADAPTERS}.deepseek:DeepSeekAdapter",
        "cost_tier": "low",
        "capabilities": frozenset(
            {
                "code_writing",
                "code_review",
                "content_writing",
                "content_review",
                "adversarial_review",
            }
        ),
        "cli_available": True,
        "resume_policy": "never",
    },
    "glm": {
        "adapter": f"{_ADAPTERS}.glm:GlmAdapter",
        # Catalog model id; provider pin (Flash API vs Coding Plan) is applied
        # at invocation time by the adapter (wire_models).
        "cost_tier": "low",
        "capabilities": frozenset(
            {
                "code_writing",
                "code_review",
                "adversarial_review",
            }
        ),
        "cli_available": True,
        "resume_policy": "never",
    },
    "cursor": {
        "adapter": f"{_ADAPTERS}.cursor:CursorAdapter",
        "cost_tier": "low",
        "capabilities": frozenset(
            {
                "content_writing",
                "content_review",
                "adversarial_review",
            }
        ),
        "cli_available": True,
        "resume_policy": "bridge_only",
    },
    "acpx-codex-shadow": {
        # Direct-only ACP transport (#6027): never returned by
        # ``available_agents()`` and never a general dispatch or failover
        # candidate. Only the runner-owned communication controller and its
        # parent-sealed formal-review executable may invoke this seat.
        "adapter": f"{_ADAPTERS}.acpx:AcpxAdapter",
        # ACPX resolves its own agent default when no --model is supplied;
        # this direct-only seat must not advertise an invented catalog model.
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "acpx-grok-shadow": {
        # Direct-only ACP transport (#6043): never returned by
        # ``available_agents()`` and never a general dispatch or failover
        # candidate. Only the runner-owned communication controller and its
        # hash-pinned, parent-sealed formal-review executable may invoke it.
        # Fixed effective model/effort live inside the custom --agent command;
        # do not advertise a catalog model here. Native Grok remains the
        # provider authority; this registry name is not a coordination plane.
        "adapter": f"{_ADAPTERS}.acpx:AcpxGrokShadowAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "acpx-claude-shadow": {
        "adapter": f"{_ADAPTERS}.acpx:AcpxClaudeShadowAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "acpx-cursor-shadow": {
        "adapter": f"{_ADAPTERS}.acpx:AcpxCursorShadowAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "acpx-pool-shadow": {
        "adapter": f"{_ADAPTERS}.acpx:AcpxPoolShadowAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "acpx-agy-shadow": {
        "adapter": f"{_ADAPTERS}.acpx:AcpxAgyShadowAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "acpx-glm-shadow": {
        "adapter": f"{_ADAPTERS}.acpx:AcpxGlmShadowAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "acpx-deepseek-shadow": {
        # Native opencode ACP transport (``opencode acp --pure``, deny-all)
        # pinned to first-party deepseek-direct — the standing route.
        "adapter": f"{_ADAPTERS}.acpx:AcpxDeepSeekShadowAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "acpx-gemma-shadow": {
        # $0 toolless AIS-direct Gemma ACP participant (#6805).
        "adapter": f"{_ADAPTERS}.acpx:AcpxGemmaShadowAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset(),
        "cli_available": False,
        "direct_only": True,
        "resume_policy": "never",
    },
    "agy": {
        # Antigravity CLI shipping Gemini 4 Hydrogen (work default; was 3.8 Flash) on a separate meter from
        # gemini-cli. Added 2026-05-20 for the seminar-writer ADR bakeoff
        # (`docs/decisions/pending/2026-05-20-seminar-track-writer-assignment.md`).
        # MCP plugin wiring is a Phase-2 follow-up — until then `-tools`
        # writer mode will trip MCP_TOOLS_NEVER_INVOKED, which is the
        # expected signal in the bakeoff.
        "adapter": f"{_ADAPTERS}.agy:AgyAdapter",
        "cost_tier": "low",
        "capabilities": frozenset(
            {
                "content_writing",
                "content_review",
            }
        ),
        "cli_available": True,
        "resume_policy": "bridge_only",
    },
    "muse": {
        "adapter": f"{_ADAPTERS}.muse:MuseAdapter",
        "cost_tier": "unknown",
        "capabilities": frozenset({"code_writing"}),
        "cli_available": True,
        "bridge_spawnable": False,
        "resume_policy": "never",
    },
}


def _configured_entry(metadata: _AgentMetadata, settings: dict) -> AgentEntry:
    entry: AgentEntry = {**metadata, "default_model": settings["default_model"]}
    if "default_effort" in settings:
        entry["default_effort"] = settings["default_effort"]
    else:
        entry.pop("default_effort", None)
    return entry


def _snapshot() -> dict[str, AgentEntry]:
    # The runtime roster loads this module in isolation and consumes a plain dict.
    agents = agent_defaults.configured_agents()
    return {name: _configured_entry(row, agents[name]) for name, row in _METADATA.items()}


AGENTS = _snapshot()


def get_agent_entry(name: str) -> AgentEntry:
    """Look up an agent entry by name, overlaying live ``agent_defaults.yaml`` overrides.

    Permanent aliases (e.g. ``grok-build`` → ``grok``) resolve to the
    canonical seat when the alias key is absent, but both keys are kept in
    ``AGENTS`` so historical callers that look up the alias string directly
    still succeed.

    Raises:
        KeyError: If ``name`` is not in AGENTS. Runner catches this and
            converts to AgentUnavailableError with a friendlier message.
    """
    from .agent_identity import normalize_seat

    key = name if name in AGENTS else normalize_seat(name)
    if key is None or key not in AGENTS:
        raise KeyError(name)
    # Callers can register a complete runtime entry outside the packaged roster.
    # A declared agent always requires configuration, even if its snapshot is present.
    if key not in _METADATA:
        return AGENTS[key].copy()
    return _configured_entry(AGENTS[key], agent_defaults.agent_settings(key))


def available_agents() -> list[str]:
    """Return names of agents whose cli_available is True.

    Used by consult.py (future) and introspection / debugging. Does not
    check whether the CLI is actually installed on PATH — that's the
    adapter's responsibility at invocation time.
    """
    return [name for name, entry in AGENTS.items() if entry["cli_available"]]

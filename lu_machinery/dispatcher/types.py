"""Shared types for the minimal dispatcher (frozen interface; identical in every PR)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal, TypedDict

from lu_machinery.agent_runtime.redacted_env import RedactedEnv

ReviewAccess = Literal["isolated", "full"]
NEVER_STARTED = "never_started"


class StartRefusal(StrEnum):
    """Value-free causes safe to copy from a task record into model stats."""

    ACCOUNT = "account_check"
    BOUNDARY = "boundary_refusal"
    CAPACITY = "admission_capacity"
    ELIGIBILITY = "route_eligibility"
    HEADROOM = "headroom"
    PLACEMENT = "worker_placement"
    SETUP = "setup_refusal"
    REVIEW_SETUP = "review_setup_refusal"
    MODEL_UNAVAILABLE = "model_unavailable"


class ClaudeProviderRefusal(StrEnum):
    BILLING = "billing_error"
    RATE_LIMIT = "rate_limit_error"
    OVERLOADED = "overloaded_error"


@dataclass(frozen=True)
class SafetyFilterRefusal:
    """Closed cause and provider for a safety-filter refusal; never stores withheld text."""

    cause: str
    provider: str

    def to_record(self) -> dict[str, str]:
        return {"cause": self.cause, "provider": self.provider}


class ReviewAttempt(TypedDict):
    review_id: str
    attempt_id: str
    manifest_sha256: str


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    agent: str  # provider module: codex|claude|cursor|agy|muse|opencode
    model: str
    effort: str | None
    mode: str  # "read-only" | "workspace-write"
    worktree: Path
    prompt_file: Path
    final_file: Path  # where the final message ends up
    claude_account: str | None = None  # "a" | "b" | "kk" | "szb" for agent claude
    provider: str | None = None  # explicit upstream such as openrouter; never a fallback
    options: dict[str, str] = field(default_factory=dict)  # provider extras, e.g. {"contributor_mode": "on"}
    codex_account: str | None = None  # "sub" | "api" | "b-sub" | "b-api" for agent codex
    agy_account: str | None = None  # "a" | "b" for agent agy, only while agy_accounts.json exists


@dataclass(frozen=True)
class Invocation:
    argv: list[str]
    stdin: bytes | None
    env: dict[str, str]
    final_file: Path | None  # file the CLI writes its final message to, if it does

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", RedactedEnv(self.env))


def mcp_failure_counts(failures: Iterable[tuple[str, str, str]]) -> tuple[dict[str, str | int], ...]:
    """Count ``(server, phase, attribution)`` MCP failures into ``ParsedResult.mcp_failures`` entries."""
    counts = Counter(failures)
    return tuple(
        {"server": server, "phase": phase, "attribution": attribution, "count": count}
        for (server, phase, attribution), count in sorted(counts.items())
    )


@dataclass(frozen=True)
class ParsedResult:
    text: str | None
    usage: dict | None
    error: str | None  # set when the run must not count as success
    resolved_model: str | None = None  # runtime observation only; None includes conflicting reports
    rate_limited: bool = False  # the provider's own terminal event says it is out of capacity; error holds its message
    sources_mcp_call_count: int | None = None  # completed Sources MCP calls; None when the provider cannot tell
    # Merged work is not this run's result: its work was still open at the end, or a model ran that never may.
    incomplete: bool = False
    start_refusal: StartRefusal | None = None
    step_usage: tuple[dict, ...] | None = None  # per-request token counts when a provider emits step events
    provider_terminal_error_code: ClaudeProviderRefusal | None = None
    # MCP client start or transport failures: one entry per server, phase and attribution, with its count (#2466).
    mcp_failures: tuple[dict[str, str | int], ...] = ()
    # The main thread's models when a safeguard or an outage switched it mid-run; the last one gave the final answer.
    switched_models: tuple[str, ...] = ()
    # Closed cause and provider when the provider's safety filter ended the run (never withheld text).
    safety_refusal: SafetyFilterRefusal | None = None

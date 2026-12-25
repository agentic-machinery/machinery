"""Compatibility module for canonical runtime identity, ``lu_machinery.agent_identity``.

It stays a module of its own and forwards every attribute it does not define to the
canonical implementation. Patch the implementation module, never this one: a value set
here is not seen there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from lu_machinery import agent_identity as _implementation

if TYPE_CHECKING:
    from lu_machinery.agent_identity import ASSIGNMENTS_PATH as ASSIGNMENTS_PATH
    from lu_machinery.agent_identity import LEGACY_NATIVE_GROK_ALIAS as LEGACY_NATIVE_GROK_ALIAS
    from lu_machinery.agent_identity import NATIVE_GROK_SEAT as NATIVE_GROK_SEAT
    from lu_machinery.agent_identity import RETIRED_AGENT_ALIASES as RETIRED_AGENT_ALIASES
    from lu_machinery.agent_identity import SEAT_ALIASES as SEAT_ALIASES
    from lu_machinery.agent_identity import STATIC_VALID_AGENTS as STATIC_VALID_AGENTS
    from lu_machinery.agent_identity import default_assignments_path as default_assignments_path
    from lu_machinery.agent_identity import get_valid_agents as get_valid_agents
    from lu_machinery.agent_identity import get_valid_recipient_agents as get_valid_recipient_agents
    from lu_machinery.agent_identity import is_native_grok_seat as is_native_grok_seat
    from lu_machinery.agent_identity import normalize_seat as normalize_seat
    from lu_machinery.agent_identity import resolve_recipient_alias as resolve_recipient_alias
    from lu_machinery.agent_identity import resolve_retired_agent_alias as resolve_retired_agent_alias
    from lu_machinery.agent_identity import seat_read_aliases as seat_read_aliases
    from lu_machinery.agent_identity import tools_writer_runtime_agent as tools_writer_runtime_agent
else:
    # Forward attributes dynamically at runtime so patching the implementation module
    # stays visible through this compatibility shim.

    def __getattr__(name: str) -> Any:
        return getattr(_implementation, name)

    def __dir__() -> list[str]:
        return sorted({*globals(), *dir(_implementation)})

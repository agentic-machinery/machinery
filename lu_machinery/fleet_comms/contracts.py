"""Compatibility module for shared runtime contracts, ``lu_machinery.contracts``.

It stays a module of its own and forwards every attribute it does not define to the
canonical implementation. Patch the implementation module, never this one: a value set
here is not seen there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from lu_machinery import contracts as _implementation

if TYPE_CHECKING:
    from lu_machinery.contracts import AssistantSegment as AssistantSegment
    from lu_machinery.contracts import CompletionState as CompletionState
    from lu_machinery.contracts import ResponseEnvelope as ResponseEnvelope
    from lu_machinery.contracts import new_id as new_id
else:
    # Forward attributes dynamically at runtime so patching the implementation module
    # stays visible through this compatibility shim.

    def __getattr__(name: str) -> Any:
        return getattr(_implementation, name)

    def __dir__() -> list[str]:
        return sorted({*globals(), *dir(_implementation)})

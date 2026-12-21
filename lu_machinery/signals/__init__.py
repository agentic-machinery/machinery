"""Signal handling slice 1: registry, coverage audit, append-only ledger, bounded loop, and OPSEC-safe egress (#3112)."""

from lu_machinery.signals.coverage import audit_coverage
from lu_machinery.signals.loop import TickSummary, run_tick
from lu_machinery.signals.registry import load_registry, validate_registry_data

__all__ = [
    "TickSummary",
    "audit_coverage",
    "load_registry",
    "run_tick",
    "validate_registry_data",
]

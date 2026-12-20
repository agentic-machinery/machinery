"""Unified daily on-server intake package (`lu_machinery.intake`, #3019)."""

from __future__ import annotations

from lu_machinery.intake.models import (
    COLLECTOR_NAMES,
    COVERAGE_SCHEMA_VERSION,
    INTAKE_SCHEMA_VERSION,
    CollectorResult,
    ComponentRecord,
    IntakeItem,
    TriageVerdict,
)
from lu_machinery.intake.runner import main, run_intake
from lu_machinery.intake.stack_inventory import build_coverage_report, collect_stack_inventory

__all__ = [
    "COLLECTOR_NAMES",
    "COVERAGE_SCHEMA_VERSION",
    "INTAKE_SCHEMA_VERSION",
    "CollectorResult",
    "ComponentRecord",
    "IntakeItem",
    "TriageVerdict",
    "build_coverage_report",
    "collect_stack_inventory",
    "main",
    "run_intake",
]

"""Planted-defect evaluation set and single-seat reviewer scorer (#1667)."""

from .runner import (
    CASES_PATH,
    TASK_FAMILIES,
    ExpectedFinding,
    PlantedCase,
    PlantedDefectError,
    SeatConfig,
    load_cases,
    main,
    match_case_findings,
    resolve_seat,
    review_brief,
    run_seat,
    score_results,
)

__all__ = [
    "CASES_PATH",
    "TASK_FAMILIES",
    "ExpectedFinding",
    "PlantedCase",
    "PlantedDefectError",
    "SeatConfig",
    "load_cases",
    "main",
    "match_case_findings",
    "resolve_seat",
    "review_brief",
    "run_seat",
    "score_results",
]

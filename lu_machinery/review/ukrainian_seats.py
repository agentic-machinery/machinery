"""The Ukrainian review seats. Every gate reads this module and no other copy.

CLAUDE-UK-REVIEW-1129 adds native Opus to the independent Sources-backed seats.
A single OpenAI or Google author needs one approval. Other heads need two.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

GEMINI = "google"
SOL = "openai"
ANTHROPIC = "anthropic"
OPUS = "claude-opus-5-5"
UKRAINIAN_SEAT_FAMILIES = frozenset({GEMINI, SOL, ANTHROPIC})
UKRAINIAN_SEAT_ROUTES = frozenset({("agy", GEMINI), ("codex", SOL), ("claude", ANTHROPIC)})


def eligible_ukrainian_seat(route: str, family: str, model: str) -> bool:
    """Check the dispatch route and canonical model for a Ukrainian seat."""
    return (route, family) in UKRAINIAN_SEAT_ROUTES and (family != ANTHROPIC or model == OPUS)


def ukrainian_quorum(
    author_families: Iterable[str], approving_families: Iterable[str]
) -> tuple[tuple[str, ...], int]:
    """Return the contributing families and remaining approvals needed for this head."""
    authors = frozenset(author_families)
    required = 1 if authors in (frozenset({SOL}), frozenset({GEMINI})) else 2
    available = frozenset(approving_families) - authors
    # Prefer the previously required seats when more families approved than needed.
    contributing = tuple(family for family in (GEMINI, SOL, ANTHROPIC) if family in available)[:required]
    return contributing, required - len(contributing)


def attested_author_families(markers: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Author families named on these verdict markers.

    A missing, malformed or unresolved author is unattested, which requires both
    seats. The markers are the recorder's own comments, so the names are the
    models it wrote on ``Authored by``.

    The identity import stays inside this function. Catalog validation imports
    this module, and the freshness check does not install the runtime package.
    """
    from lu_machinery.identity import (
        _VALID_CONCRETE_FAMILIES,
        UNKNOWN_AUTHOR_FAMILY,
        UNRESOLVED_AUTHOR_FAMILIES,
        resolve_author_family,
    )

    models: list[str] = []
    for marker in markers:
        # A missing or empty attestation is not "no extra authors". One blank
        # marker beside an attested one would otherwise drop the blank and
        # approve on a single seat.
        if "author_models" not in marker:
            return frozenset({UNKNOWN_AUTHOR_FAMILY})
        recorded = marker["author_models"]
        if not isinstance(recorded, (tuple, list)) or not recorded:
            return frozenset({UNKNOWN_AUTHOR_FAMILY})
        if not all(isinstance(model, str) and model for model in recorded):
            return frozenset({UNKNOWN_AUTHOR_FAMILY})
        models.extend(recorded)
    if not models:
        return frozenset({UNKNOWN_AUTHOR_FAMILY})
    families: set[str] = set()
    for model in models:
        family = resolve_author_family(model)
        if family in UNRESOLVED_AUTHOR_FAMILIES or family not in _VALID_CONCRETE_FAMILIES:
            return frozenset({UNKNOWN_AUTHOR_FAMILY})
        families.add(family)
    return frozenset(families)

"""The Ukrainian review seats. Every gate reads this module and no other copy.

CLAUDE-UK-REVIEW-1129 adds native Opus to the independent Sources-backed seats.
UKQUORUM-MULTIFAMILY-1202 (C-9148) adds two-family authorship quorum: missing or
unresolved attribution keeps the historical Gemini+Sol pair rule and is evaluated
first; single-family rules are unchanged; any two of the three eligible seat
families need the one remaining eligible seat family; all-three authorship fails
closed with ``NO_INDEPENDENT_UKRAINIAN_SEAT``. Eligibility comes strictly from
``UKRAINIAN_SEAT_FAMILIES``, never from live health.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from lu_machinery.review.family_exclusions import GEMINI_API_ROUTE

GEMINI = "google"
SOL = "openai"
ANTHROPIC = "anthropic"
UKRAINIAN_SEAT_FAMILIES = frozenset({GEMINI, SOL, ANTHROPIC})
UKRAINIAN_SEAT_ROUTES = frozenset({("agy", GEMINI), (GEMINI_API_ROUTE, GEMINI), ("codex", SOL), ("claude", ANTHROPIC)})
NO_INDEPENDENT_UKRAINIAN_SEAT = "no-independent-ukrainian-seat"


def anthropic_ukrainian_model() -> str:
    """Return the active Anthropic Ukrainian review model ID from ``agent_defaults.yaml``."""
    from lu_machinery.config_layer.agent_defaults import ukrainian_anthropic_model

    return ukrainian_anthropic_model()


def __getattr__(name: str) -> str:
    """Keep the product's OPUS import bound to the configured Ukrainian seat."""
    if name == "OPUS":
        return anthropic_ukrainian_model()
    raise AttributeError(name)


def eligible_ukrainian_seat(route: str, family: str, model: str) -> bool:
    """Check the dispatch route and canonical model for a Ukrainian seat."""
    return (route, family) in UKRAINIAN_SEAT_ROUTES and (
        family != ANTHROPIC or model == anthropic_ukrainian_model()
    )


def eligible_ukrainian_marker(marker: Mapping[str, Any]) -> bool:
    """Whether a recorded Ukrainian approval counts for its seat family.

    A Claude marker also counts after the seat moves on, while its model keeps a review role in the catalog.
    """
    from lu_machinery.identity import resolve_author_family
    from lu_machinery.review.language_lane import is_ukrainian_review
    from lu_machinery.review.model_catalog import REVIEW_ACTIVITY, activity_role_refusal

    model, family = marker.get("model"), marker.get("family")
    return (
        isinstance(model, str)
        and isinstance(family, str)
        and family in UKRAINIAN_SEAT_FAMILIES
        and resolve_author_family(model) == family
        and (family != ANTHROPIC or activity_role_refusal(model, REVIEW_ACTIVITY) is None)
        and marker.get("review_mode", "cross_family") == "cross_family"
        and is_ukrainian_review(marker)
    )


def _has_unresolved_attribution(authors: frozenset[str]) -> bool:
    """Return True when authorship is missing, unresolved or contains non-concrete tokens.

    The identity import stays inside this function. Catalog validation imports
    this module, and the freshness check does not install the runtime package.
    """
    from lu_machinery.identity import _VALID_CONCRETE_FAMILIES, UNRESOLVED_AUTHOR_FAMILIES

    return not authors or bool(authors & UNRESOLVED_AUTHOR_FAMILIES) or not (authors <= _VALID_CONCRETE_FAMILIES)


def ukrainian_quorum_refusal(author_families: Iterable[str]) -> str | None:
    """Return the stated fail-closed reason when all three eligible seat families authored the head.

    Missing or unresolved attribution is evaluated first and stays on the
    historical pair rule rather than this refusal.
    """
    authors = frozenset(author_families)
    if _has_unresolved_attribution(authors):
        return None
    if not (UKRAINIAN_SEAT_FAMILIES - authors):
        return NO_INDEPENDENT_UKRAINIAN_SEAT
    return None


def ukrainian_quorum(
    author_families: Iterable[str], approving_families: Iterable[str]
) -> tuple[tuple[str, ...], int]:
    """Return the contributing families and remaining approvals needed for this head."""
    authors = frozenset(author_families)
    available = (frozenset(approving_families) & UKRAINIAN_SEAT_FAMILIES) - authors
    if _has_unresolved_attribution(authors):
        # Missing or unresolved attribution is evaluated first and requires the
        # historical pair. It cannot establish the independence needed for an
        # Opus substitution.
        required = 2
        available &= {GEMINI, SOL}
    else:
        eligible = UKRAINIAN_SEAT_FAMILIES - authors
        if not eligible:
            # All three eligible seat families authored this head: no independent
            # Ukrainian seat remains, so quorum fails closed.
            return (), 1
        if authors in (frozenset({SOL}), frozenset({GEMINI})) or (
            len(authors) == 2 and len(eligible) == 1
        ):
            required = 1
        else:
            required = 2
    # Prefer the previously required seats when more families approved than needed.
    contributing = tuple(family for family in (GEMINI, SOL, ANTHROPIC) if family in available)[:required]
    return contributing, required - len(contributing)


def attested_author_families(markers: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Author families named on these verdict markers.

    A missing, malformed or unresolved author adds unknown attribution alongside
    the attested author families. The markers are the recorder's own comments, so the names are the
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

    families: set[str] = set()
    for marker in markers:
        recorded = marker.get("author_models")
        if not isinstance(recorded, (tuple, list)) or not recorded:
            families.add(UNKNOWN_AUTHOR_FAMILY)
            continue
        for model in recorded:
            family = resolve_author_family(model) if isinstance(model, str) and model else UNKNOWN_AUTHOR_FAMILY
            families.add(family if family in _VALID_CONCRETE_FAMILIES and family not in UNRESOLVED_AUTHOR_FAMILIES
                         else UNKNOWN_AUTHOR_FAMILY)
    return frozenset(families or {UNKNOWN_AUTHOR_FAMILY})

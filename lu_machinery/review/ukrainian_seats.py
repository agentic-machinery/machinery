"""The Ukrainian review seats. Every gate reads this module and no other copy.

Owner decision 2027-01-02 (#4322): GPT-6.2 Sol reviews nothing any more, Ukrainian
included; neither GPT-6.3 Astra nor Grok 5 judges Ukrainian. Active Ukrainian seat
families are strictly ``google`` (Gemini 4 Neon) and ``anthropic`` (native Opus 5.6).
Missing or unresolved attribution requires both eligible seats; any concrete author set
leaving at least one eligible seat requires 1 approval; authorship by both ``google``
and ``anthropic`` fails closed with ``NO_INDEPENDENT_UKRAINIAN_SEAT``. Eligibility comes
strictly from ``UKRAINIAN_SEAT_FAMILIES``, never from live health.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any

from lu_machinery.review.family_exclusions import GEMINI_API_ROUTE

GEMINI = "google"
SOL = "openai"
ANTHROPIC = "anthropic"
UKRAINIAN_SEAT_FAMILIES = frozenset({GEMINI, ANTHROPIC})
UKRAINIAN_SEAT_ROUTES = frozenset({("agy", GEMINI), (GEMINI_API_ROUTE, GEMINI), ("claude", ANTHROPIC)})
_RECORDED_UKRAINIAN_SEAT_FAMILIES = UKRAINIAN_SEAT_FAMILIES | frozenset({SOL})
_HISTORICAL_UKRAINIAN_SOL_MODELS = frozenset({"gpt-5.6-sol", "gpt-6-sol", "gpt-6.1-sol", "gpt-6.2-sol"})  # not-a-parameter: pre-#4322 published Ukrainian verdicts only
NO_INDEPENDENT_UKRAINIAN_SEAT = "no-independent-ukrainian-seat"


def ukrainian_receipt_floor() -> tuple[Mapping[str, frozenset[str]], frozenset[str]]:
    """Minimum review-receipt families per author and for unknown authors (#4322).

    Derived from ``UKRAINIAN_SEAT_FAMILIES`` so product admission policy floors
    and the Ukrainian quorum share one seat definition:
    - Google author -> Anthropic
    - Anthropic or OpenAI author -> Google
    - Unknown / other -> Google and Anthropic
    """
    return (
        MappingProxyType({
            GEMINI: UKRAINIAN_SEAT_FAMILIES - {GEMINI},
            ANTHROPIC: UKRAINIAN_SEAT_FAMILIES - {ANTHROPIC},
            SOL: frozenset({GEMINI}),
        }),
        UKRAINIAN_SEAT_FAMILIES,
    )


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

    Active seats are Google and Anthropic (a Claude marker also counts after the seat
    moves on, while its model keeps a review role in the catalog). Pre-#4322 published
    Sol approvals remain valid as recorded markers; Astra and other OpenAI models never do.
    """
    from lu_machinery.identity import resolve_author_family
    from lu_machinery.review.language_lane import is_ukrainian_review
    from lu_machinery.review.model_catalog import (
        REVIEW_ACTIVITY,
        activity_role_refusal,
        resolve_catalog_model_id,
    )

    model, family = marker.get("model"), marker.get("family")
    if not (
        isinstance(model, str)
        and isinstance(family, str)
        and resolve_author_family(model) == family
        and marker.get("review_mode", "cross_family") == "cross_family"
        and is_ukrainian_review(marker)
    ):
        return False
    if family in UKRAINIAN_SEAT_FAMILIES:
        return family != ANTHROPIC or activity_role_refusal(model, REVIEW_ACTIVITY) is None
    if family == SOL:
        return resolve_catalog_model_id(model) in _HISTORICAL_UKRAINIAN_SOL_MODELS
    return False


def _has_unresolved_attribution(authors: frozenset[str]) -> bool:
    """Return True when authorship is missing, unresolved or contains non-concrete tokens.

    The identity import stays inside this function. Catalog validation imports
    this module, and the freshness check does not install the runtime package.
    """
    from lu_machinery.identity import _VALID_CONCRETE_FAMILIES, UNRESOLVED_AUTHOR_FAMILIES

    return not authors or bool(authors & UNRESOLVED_AUTHOR_FAMILIES) or not (authors <= _VALID_CONCRETE_FAMILIES)


def ukrainian_quorum_refusal(author_families: Iterable[str]) -> str | None:
    """Return the stated fail-closed reason when all eligible seat families authored the head.

    Missing or unresolved attribution is evaluated first and requires both eligible
    seats rather than this refusal.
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
    """Return the contributing families and remaining approvals needed for this head.

    Active Ukrainian seats are strictly ``UKRAINIAN_SEAT_FAMILIES`` (Google and
    Anthropic). Already-admitted pre-#4322 ``openai`` (Sol) approvals passed by
    recorded-marker readers after ``eligible_ukrainian_marker`` still satisfy
    historical verdicts so merged Sol Ukrainian approvals stay valid.
    """
    authors = frozenset(author_families)
    available = (frozenset(approving_families) & _RECORDED_UKRAINIAN_SEAT_FAMILIES) - authors
    if _has_unresolved_attribution(authors):
        required = 2
    elif not (UKRAINIAN_SEAT_FAMILIES - authors) and SOL not in available:
        # All active Ukrainian seat families authored this head and no historical Sol approval stands.
        return (), 1
    else:
        required = 1
    contributing = tuple(family for family in (GEMINI, ANTHROPIC, SOL) if family in available)[:required]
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

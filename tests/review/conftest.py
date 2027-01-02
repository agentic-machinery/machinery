"""Fixture-only speedups for review tests that do not exercise crash durability."""

import os
from pathlib import Path

import pytest


@pytest.fixture
def without_disk_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep atomic replacements and integrity checks, but skip physical flushes."""
    monkeypatch.setattr(os, "fsync", lambda _fd: None)


@pytest.fixture(scope="session")
def review_world_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Immutable starting files shared by the record and fix-loop cases."""
    from tests.review.test_record import World

    root = tmp_path_factory.mktemp("review-world-template")
    patcher = pytest.MonkeyPatch()
    try:
        World(root, patcher)
    finally:
        patcher.undo()
    return root


def _set_grok_review(monkeypatch: pytest.MonkeyPatch, *, on: bool) -> None:
    """Set the catalog's one Grok review switch (``review_scheduler.endpoints.grok.formal_review_eligible``).

    Review candidates are built at import, so the switch is set in the grok candidate and in every ladder that
    holds it. The catalog keeps the closed seat off every ladder; ``on`` puts it back last in each first rung.
    """
    from dataclasses import replace

    from lu_machinery.review import model_catalog, reviewer_resolver

    reason = "" if on else "native Grok formal review is switched off"
    _replace_review_candidate(monkeypatch, replace(reviewer_resolver.REVIEW_CANDIDATES["grok-4.7-native"],
                                                   formal_review_eligible=on, formal_review_exclusion_reason=reason))
    if on:
        orig_mode_refusal = reviewer_resolver.mode_refusal

        def _grok47_open_mode_refusal(model, mode, catalog=None):
            if mode == "read-only" and model_catalog.resolve_catalog_model_id(str(model or "").strip(), catalog) == "grok-4.7":
                return None
            return orig_mode_refusal(model, mode, catalog)

        monkeypatch.setattr(reviewer_resolver, "mode_refusal", _grok47_open_mode_refusal)
        seat = reviewer_resolver.REVIEW_CANDIDATES["grok-4.7-native"]
        for risk, (first, *rest) in list(reviewer_resolver.REVIEW_LADDERS.items()):
            if seat not in first:
                monkeypatch.setitem(reviewer_resolver.REVIEW_LADDERS, risk, ((*first, seat), *rest))


def _replace_review_candidate(monkeypatch: pytest.MonkeyPatch, seat) -> None:
    """Put ``seat`` in place of its namesake in the resolver's candidates and in every ladder that holds it."""
    from lu_machinery.review import reviewer_resolver

    monkeypatch.setitem(reviewer_resolver.REVIEW_CANDIDATES, seat.name, seat)
    for risk, ladder in list(reviewer_resolver.REVIEW_LADDERS.items()):
        patched = tuple(tuple(seat if candidate.name == seat.name else candidate for candidate in rung) for rung in ladder)
        monkeypatch.setitem(reviewer_resolver.REVIEW_LADDERS, risk, patched)


@pytest.fixture
def neon_code_review_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the original single-seat rotation and frozen receipts independent of live routing.

    Give the unpinned seat both review profiles and remove the second seat from every ladder.
    """
    from dataclasses import replace

    from lu_machinery.review import reviewer_resolver

    neon = reviewer_resolver.REVIEW_CANDIDATES["gemini-4-neon-high"]
    _replace_review_candidate(monkeypatch, replace(neon, review_profiles=neon.review_profiles | {"code", "infra"}))
    monkeypatch.delitem(reviewer_resolver.REVIEW_CANDIDATES, NEON_ACCOUNT_B_SEAT)
    for risk, ladder in list(reviewer_resolver.REVIEW_LADDERS.items()):
        kept = tuple(tuple(seat for seat in rung if seat.name != NEON_ACCOUNT_B_SEAT) for rung in ladder)
        monkeypatch.setitem(reviewer_resolver.REVIEW_LADDERS, risk, kept)


NEON_ACCOUNT_B_SEAT = "gemini-4-neon-high-b"


@pytest.fixture
def grok_review_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the resolver to the Grok review eligibility approved in C-10094 (#2315)."""
    _set_grok_review(monkeypatch, on=True)


@pytest.fixture
def grok_review_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver with the Grok review switch off: what every consumer must honour if it is turned off."""
    _set_grok_review(monkeypatch, on=False)

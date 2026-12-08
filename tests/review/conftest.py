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
    holds it.
    """
    from dataclasses import replace

    from lu_machinery.review import reviewer_resolver

    name = "grok-4.7-native"
    reason = "" if on else "native Grok formal review is switched off"
    seat = replace(reviewer_resolver.REVIEW_CANDIDATES[name], formal_review_eligible=on,
                   formal_review_exclusion_reason=reason)
    monkeypatch.setitem(reviewer_resolver.REVIEW_CANDIDATES, name, seat)
    for risk, ladder in list(reviewer_resolver.REVIEW_LADDERS.items()):
        patched = tuple(tuple(seat if candidate.name == name else candidate for candidate in rung) for rung in ladder)
        monkeypatch.setitem(reviewer_resolver.REVIEW_LADDERS, risk, patched)


@pytest.fixture
def grok_review_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver with the Grok review switch on, as the catalog ships it since C-10094 (#2315).

    Pinned, so these tests keep their meaning if the operator switches Grok review off again.
    """
    _set_grok_review(monkeypatch, on=True)


@pytest.fixture
def grok_review_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver with the Grok review switch off: what every consumer must honour if it is turned off."""
    _set_grok_review(monkeypatch, on=False)

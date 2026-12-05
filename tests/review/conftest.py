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


@pytest.fixture
def grok_review_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver as it runs once the catalog's one Grok review switch is on.

    The shipped catalog keeps ``review_scheduler.endpoints.grok.formal_review_eligible`` false until designated
    approval of the requested-effort attestation (#2133). Its review candidates are built at import, so the switch
    is turned on in the grok candidate and in every ladder that holds it.
    """
    from dataclasses import replace

    from lu_machinery.review import reviewer_resolver

    name = "grok-4.7-native"
    on = replace(reviewer_resolver.REVIEW_CANDIDATES[name], formal_review_eligible=True,
                 formal_review_exclusion_reason="")
    monkeypatch.setitem(reviewer_resolver.REVIEW_CANDIDATES, name, on)
    for risk, ladder in list(reviewer_resolver.REVIEW_LADDERS.items()):
        patched = tuple(tuple(on if candidate.name == name else candidate for candidate in rung) for rung in ladder)
        monkeypatch.setitem(reviewer_resolver.REVIEW_LADDERS, risk, patched)

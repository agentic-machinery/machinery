"""Contract tests for retained lu_machinery.work modules: repository identity, fleet reviews, and packaged schema."""

from __future__ import annotations

import hashlib

import pytest

from lu_machinery.work.schema import (
    SCHEMA_VERSION,
    SchemaValidationError,
    load_schema,
    parse_saved_view_params,
    schema_digest_sha256,
    schema_path,
    validate_projection,
)
from lu_machinery.work.sources_public import (
    DEFAULT_PUBLIC_REPOSITORY,
    SectionResult,
    admit_public_repository_id,
    fetch_fleet_reviews,
    public_repository_id,
)

pytestmark = pytest.mark.usefixtures("monitor_roots")

REPO = DEFAULT_PUBLIC_REPOSITORY


def test_public_repository_identity_ignores_env_override(monkeypatch):
    """Defect class: WORK_PUBLIC_REPOSITORY env poison repoints repository identity, schema admission, or fleet reviews."""
    foreign = "evil-org/private-infra-must-not-project"
    monkeypatch.setenv("WORK_PUBLIC_REPOSITORY", foreign)

    assert public_repository_id() == REPO
    assert admit_public_repository_id() == REPO
    assert admit_public_repository_id(REPO) == REPO
    with pytest.raises(ValueError, match="public repository_id must be exactly"):
        admit_public_repository_id(foreign)

    ok = parse_saved_view_params({"repository_id": REPO})
    assert ok["repository_id"] == [REPO]
    with pytest.raises(SchemaValidationError, match="invalid repository_id"):
        parse_saved_view_params({"repository_id": foreign})

    def fleet_loader(limit: int, offset: int, repository: str) -> dict:
        rows = [
            {
                "review_id": "rev-public",
                "repository": REPO,
                "pr_number": 1,
                "state": "running",
                "sealed_verdict_available": False,
            },
            {
                "review_id": "rev-foreign",
                "repository": foreign,
                "pr_number": 2,
                "state": "running",
                "sealed_verdict_available": True,
            },
        ]
        scoped = [r for r in rows if r["repository"] == repository]
        if offset:
            return {"total": len(scoped), "reviews": [], "filters": {"repository": repository}}
        return {"total": len(scoped), "reviews": scoped[offset : offset + limit], "filters": {"repository": repository}}

    section = fetch_fleet_reviews(loader=fleet_loader)
    assert section.status == "ok"
    assert section.count == 1
    assert section.payload["reviews"][0]["repository"] == REPO
    with pytest.raises(ValueError, match="public repository_id must be exactly"):
        fetch_fleet_reviews(loader=fleet_loader, repository_id=foreign)


def test_public_repository_admit_and_fleet_reviews_fail_closed_before_loader():
    """Defect class: foreign, cased, suffixed, or whitespace-padded repository IDs bypass admission or invoke the loader."""
    adversarial_ids = [
        "evil-org/private-infra-must-not-project",
        "LEARN-UKRAINIAN/learn-ukrainian.github.io",
        "learn-ukrainian/learn-ukrainian.github.io-evil",
        "learn-ukrainian/learn-ukrainian.github.io ",
        " learn-ukrainian/learn-ukrainian.github.io",
        "other-owner/learn-ukrainian.github.io",
        "learn-ukrainian/learn-ukrainian.github.io/extra",
        "..",
        "not-a-repo",
        " ",
        "\t",
    ]
    loader_calls: list[str] = []

    def tracking_fleet(limit: int, offset: int, repository: str) -> dict:
        loader_calls.append(repository)
        return {"total": 0, "reviews": [], "filters": {"repository": repository}}

    assert admit_public_repository_id() == REPO
    assert admit_public_repository_id(None) == REPO
    assert admit_public_repository_id("") == REPO
    assert admit_public_repository_id(REPO) == REPO

    for bad in adversarial_ids:
        with pytest.raises(ValueError, match="public repository_id must be exactly"):
            admit_public_repository_id(bad)
        with pytest.raises(ValueError, match="public repository_id must be exactly"):
            fetch_fleet_reviews(loader=tracking_fleet, repository_id=bad)

    assert loader_calls == [], "foreign repository_id must never invoke loader"


def test_fleet_reviews_rejects_mixed_repositories():
    """Defect class: a misbehaving fleet_reviews loader leaks foreign-repo rows or sealed verdict blobs."""
    private_repo = "other-org/other-private-repo"
    suffix_cousin = "evil-org/learn-ukrainian.github.io"

    def loader(limit: int, offset: int, repository: str) -> dict:
        rows = [
            {
                "review_id": "rev-public",
                "repository": REPO,
                "pr_number": 10,
                "head_sha": "a" * 40,
                "gate_kind": "code",
                "state": "completed",
                "sealed_verdict_available": True,
                "sealed_blob": "SECRET_MUST_NOT_PASS",
            },
            {
                "review_id": "rev-private",
                "repository": private_repo,
                "pr_number": 11,
                "state": "completed",
            },
            {
                "review_id": "rev-suffix",
                "repository": suffix_cousin,
                "pr_number": 12,
                "state": "completed",
            },
        ]
        return {"total": len(rows), "reviews": rows if offset == 0 else []}

    section = fetch_fleet_reviews(loader=loader, repository_id=REPO)
    assert section.status == "ok"
    assert section.count == 1
    row = section.payload["reviews"][0]
    assert row["review_id"] == "rev-public"
    assert row["repository"] == REPO
    assert "sealed_blob" not in row


def test_fetch_fleet_reviews_production_default_loader():
    """Defect class: default loader in fetch_fleet_reviews raises AttributeError on FastAPI Query sentinels (#6849)."""
    section = fetch_fleet_reviews(loader=None, repository_id=REPO)
    assert isinstance(section, SectionResult)
    assert section.status in {"ok", "truncated"}
    assert section.reason is None
    assert isinstance(section.payload, dict)
    assert "reviews" in section.payload
    assert all(r["repository"] == REPO for r in section.payload["reviews"])


def test_packaged_work_schema_loads_and_validates():
    """Defect class: removing Work API routes breaks packaged schema hashing or projection schema validation."""
    digest = hashlib.sha256(schema_path().read_bytes()).hexdigest()
    assert schema_digest_sha256() == digest
    assert load_schema()["$id"].endswith("/work_projection.v1.json")
    with pytest.raises(SchemaValidationError, match="missing required fields"):
        validate_projection({"schema_version": SCHEMA_VERSION})

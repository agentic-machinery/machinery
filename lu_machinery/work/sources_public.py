"""Public repository identity and public fleet-review reader.

Kept after the Work API route removal (#2824) for:
- canonical public repository identity in ``delegate_router`` and ``dispatch_settle``
- the isolated wheel review smoke (``fetch_fleet_reviews``, ``public_repository_id``)
- repository admission in ``lu_machinery.work.schema``
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

FLEET_REVIEW_PAGE = 100
FLEET_REVIEW_HARD_CAP = 2000
# Sole public repository identity. Closed identity: not overridable
# by environment, config, or free-form caller input (privacy boundary).
DEFAULT_PUBLIC_REPOSITORY = "learn-ukrainian/learn-ukrainian.github.io"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_now() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def public_repository_id() -> str:
    """Return the sole public repository identity.

    Closed and non-overridable in production. Environment variables (including
    any historical ``WORK_PUBLIC_REPOSITORY``) and free-form configuration must
    never repoint callers at another repository.
    """
    return DEFAULT_PUBLIC_REPOSITORY


def admit_public_repository_id(repository_id: str | None = None) -> str:
    """Admit only the canonical public repository; fail closed on any other id.

    Returns the sole public repository when *repository_id* is omitted or
    exactly matches. Raises ``ValueError`` for any other value so callers cannot
    silently repoint fleet-review filters or schema admission at a private
    repository.
    """
    allowed = public_repository_id()
    if repository_id is None or repository_id == "":
        return allowed
    if repository_id != allowed:
        raise ValueError(f"public repository_id must be exactly {allowed!r}; got {repository_id!r}")
    return allowed


@dataclass
class SectionResult:
    name: str
    status: str
    payload: Any = None
    reason: str | None = None
    age_s: float | None = 0.0
    observed_at: str | None = field(default_factory=_iso_now)
    count: int = 0
    truncated: bool = False


def fetch_fleet_reviews(
    loader: Callable[[int, int, str], dict[str, Any]] | None = None,
    *,
    repository_id: str | None = None,
) -> SectionResult:
    """Page fleet review summaries for the exact public repository only.

    The admitted public repository is passed into the loader so filtering,
    COUNT, and pagination happen *before* the hard scan cap. Injectable
    loaders must honor ``repository`` the same way (pre-pagination filter).

    Never open sealed verdict blobs. Rows whose ``repository`` is missing or
    not exactly the canonical public repository are dropped (defense in depth;
    no suffix match).
    """
    allowed = admit_public_repository_id(repository_id)

    def _default_page(limit: int, offset: int, repository: str) -> dict[str, Any]:
        from lu_machinery.api.fleet_router import fleet_reviews

        # SQL WHERE + count + limit all see the exact public singleton.
        return fleet_reviews(limit=limit, offset=offset, repository=repository)

    page_fn = loader or _default_page
    items: list[dict[str, Any]] = []
    total = 0
    offset = 0
    raw_seen = 0
    try:
        while offset < FLEET_REVIEW_HARD_CAP:
            page = page_fn(FLEET_REVIEW_PAGE, offset, allowed)
            if not isinstance(page, dict):
                return SectionResult("fleet_reviews", "degraded", reason="fleet_reviews_shape")
            batch = page.get("reviews") or page.get("items") or []
            if not isinstance(batch, list):
                return SectionResult("fleet_reviews", "degraded", reason="fleet_reviews_items")
            # Prefer the repository-scoped total from the loader / SQL count.
            total = int(page.get("total") or total or len(batch))
            for row in batch:
                if not isinstance(row, dict):
                    continue
                raw_seen += 1
                if str(row.get("repository") or "") != allowed:
                    # Defense in depth: a misbehaving loader must not leak foreign rows.
                    continue
                # Explicit allowlist — sealed blobs never enter public summaries.
                items.append(
                    {
                        "review_id": row.get("review_id"),
                        "repository": allowed,
                        "pr_number": row.get("pr_number"),
                        "head_sha": row.get("head_sha"),
                        "gate_kind": row.get("gate_kind"),
                        "state": row.get("state"),
                        "created_at": row.get("created_at"),
                        "attempt_count": row.get("attempt_count"),
                        "latest_attempt_state": row.get("latest_attempt_state"),
                        "publication_count": row.get("publication_count"),
                        "sealed_verdict_available": bool(row.get("sealed_verdict_available")),
                    }
                )
            if not batch or raw_seen >= total or len(batch) < FLEET_REVIEW_PAGE:
                break
            offset += FLEET_REVIEW_PAGE
    except Exception as exc:
        return SectionResult(
            "fleet_reviews",
            "unavailable",
            reason=f"fleet_reviews_error:{type(exc).__name__}",
        )
    # Truncation is relative to the repository-filtered total / scan budget.
    # Private volume must not appear in total or force truncated=true.
    truncated = total > raw_seen
    return SectionResult(
        "fleet_reviews",
        "truncated" if truncated else "ok",
        payload={"total": len(items), "reviews": items},
        count=len(items),
        truncated=truncated,
    )

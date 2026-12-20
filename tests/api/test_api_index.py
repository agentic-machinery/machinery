"""``GET /api`` lists every active route the Monitor serves, grouped by purpose (#3017)."""

from pathlib import Path

from fastapi import APIRouter
from fastapi.testclient import TestClient

from lu_machinery.api.api_index import GROUPS, PRODUCT_GROUP, group_of
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY, ProductContribution, RouterMount

# Retired stubs that answer 410 (#3062 removes them); they stay in OpenAPI only as deprecated.
RETIRED = {
    ("POST", "/api/comms/cleanup"),
    ("POST", "/api/comms/acknowledge/{message_id}"),
    ("POST", "/api/comms/channels/{name}/post"),
}


def _listed(index: dict) -> set[tuple[str, str]]:
    return {(route["method"], route["path"]) for group in index["groups"] for route in group["routes"]}


def _active(openapi: dict) -> set[tuple[str, str]]:
    return {
        (method.upper(), path)
        for path, operations in openapi["paths"].items()
        if path == "/api" or path.startswith("/api/")
        for method, operation in operations.items()
        if not operation.get("deprecated")
    }


def test_index_lists_exactly_the_active_routes_the_app_serves(tmp_path: Path) -> None:
    """Defect class: the index drops a served route, lists an unserved one, or advertises a retired stub."""
    client = TestClient(create_app(fixture_context(tmp_path), product=EMPTY))
    response = client.get("/api", follow_redirects=False)

    assert response.status_code == 200
    index = response.json()
    assert index["schema_version"] == "api-index.v1"
    listed = _listed(index)
    assert listed == _active(client.get("/openapi.json").json())
    assert len(listed) > 90
    assert ("GET", "/api/git/pull-requests") in listed
    assert not listed & RETIRED
    assert all(route["summary"] for group in index["groups"] for route in group["routes"])


def test_every_machinery_route_has_a_named_purpose_group(tmp_path: Path) -> None:
    """Defect class: a new machinery route prefix falls into the product catch-all, or a group names a dead prefix."""
    index = TestClient(create_app(fixture_context(tmp_path), product=EMPTY)).get("/api").json()

    names = [group["name"] for group in index["groups"]]
    assert PRODUCT_GROUP not in names
    assert names == [name for name, _, _ in GROUPS]
    served_segments = {path.removeprefix("/api").lstrip("/").split("/")[0] for _, path in _listed(index)}
    named_segments = [segment for _, _, segments in GROUPS for segment in segments]
    assert sorted(named_segments) == sorted(served_segments)


def test_product_routes_join_the_index_of_the_app_that_serves_them(tmp_path: Path) -> None:
    """Defect class: the index is a fixed list that misses routes the product adds to the live app."""
    state, site = APIRouter(), APIRouter()

    @state.get("/module/{track}/slug/{slug}")
    def module_state(track: str, slug: str) -> dict[str, str]:
        """One module's live state."""
        return {"track": track, "slug": slug}

    @site.get("/deployments")
    def deployments() -> list[str]:
        """Recent site deployments."""
        return []

    product = ProductContribution(routers=(RouterMount(state, prefix="/api/state"), RouterMount(site, prefix="/api/site")))
    index = TestClient(create_app(fixture_context(tmp_path), product=product)).get("/api").json()

    groups = {group["name"]: group["routes"] for group in index["groups"]}
    assert {"method": "GET", "path": "/api/state/module/{track}/slug/{slug}",
            "summary": "One module's live state."} in groups["runtime"]
    assert [route["path"] for route in groups[PRODUCT_GROUP]] == ["/api/site/deployments"]
    assert index["groups"][-1]["name"] == PRODUCT_GROUP
    assert group_of("/api/site/deployments") == PRODUCT_GROUP

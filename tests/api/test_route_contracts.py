"""Fleet-comms observer routes keep their observer contract."""

import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter
from starlette.requests import Request

from lu_machinery.api.api_index import GROUPS, PRODUCT_GROUP, group_of
from lu_machinery.api.route_contracts import contract_for_route


@pytest.mark.parametrize("path", ["/api/fleet", "/api/fleet/health", "/api/fleet/v10/now"])
def test_fleet_comms_routes_keep_observer_contract(path: str) -> None:
    contract = contract_for_route(path)

    assert contract is not None
    assert contract.pattern == "/api/fleet"
    assert contract.locality == "cluster_authoritative"
    assert contract.response_schema_version == "comms.v2"


@pytest.mark.parametrize("path", [
    "/api/fleet/seats", "/api/fleet/deliveries",
    "/api/fleet/messages/{message_id}/body", "/api/fleet/messages/{message_id}/thread",
])
def test_fleet_panels_have_exact_read_only_contracts(path: str) -> None:
    """Defect class: a Fleet panel inherits the umbrella contract instead of its own read policy."""
    contract = contract_for_route(path)

    assert contract is not None
    assert contract.pattern == path
    assert contract.match == "exact"
    assert contract.locality == "cluster_authoritative"
    assert contract.mutates is False


def test_credits_route_has_exact_read_only_contract() -> None:
    """Defect class: /api/credits misses its read-only route contract or mutates flag."""
    contract = contract_for_route("/api/credits")
    assert contract is not None
    assert contract.pattern == "/api/credits"
    assert contract.match == "exact"
    assert contract.mutates is False
    assert contract.response_schema_version == "credits_api.v1"


def test_api_publishes_no_retired_stub_or_duplicate_alias(tmp_path) -> None:
    """Defect class: the OpenAPI schema advertises a retired stub, or one handler under two paths."""
    from fastapi.testclient import TestClient

    from lu_machinery.api import main
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    client = TestClient(main.create_app(fixture_context(tmp_path), product=EMPTY))
    operations: dict[tuple[str, str], list[str]] = {}
    for path, methods in client.get("/openapi.json").json()["paths"].items():
        if not path.startswith("/api/"):
            continue  # /files is the documented artifact alias of /artifacts
        for method, operation in methods.items():
            slug = re.sub(r"\W", "_", path)
            handler = operation["operationId"].removesuffix(f"{slug}_{method}")
            operations.setdefault((path.split("/")[2], handler), []).append(f"{method} {path}")
    assert len(operations) > 50
    assert {key: paths for key, paths in operations.items() if len(paths) > 1} == {}

    for path in (
        "/api/comms/channels/sample", "/api/comms/channels/sample/messages",
        "/api/comms/channels/sample/deliveries", "/api/comms/channels/sample/threads/t1",
        "/api/comms/by-module/a1/sample", "/api/comms/live-activity",
        "/api/fleet/endpoints", "/api/fleet/agents", "/api/fleet/activity", "/api/fleet/migrations",
        "/api/ops/v1/retention/plan-dir", "/api/session-streams/v1/plane-continuity",
    ):
        assert client.get(path).status_code == 404, path
    for path in ("/api/comms/cleanup", "/api/comms/acknowledge/1", "/api/comms/channels/sample/post"):
        assert client.get(path).status_code == 404, path
        # The GET-only page catch-all matches every path, so an unknown POST is a 405, not a 404.
        assert client.post(path, json={"body": "sample"}).status_code == 405, path
    assert client.post("/api/never-existed", json={"body": "sample"}).status_code == 405


def test_product_home_replaces_machinery_index_and_contract(tmp_path, monkeypatch):
    """Defect class: a packaged fallback shadows a declared product home and duplicates its contract."""
    from lu_machinery.api import main, route_contracts
    from lu_machinery.api.product_contribution import EMPTY, ProductContribution

    monkeypatch.setattr(main.config, "PRODUCT_ROOT", tmp_path)
    product_index = tmp_path / "product.html"
    product_index.write_text("product home")
    machinery_index = tmp_path / "index.html"
    machinery_index.write_text("machinery home")
    page = replace(route_contracts.PAGE_CONTRACTS[0], url="/", purpose="Product home")
    product = ProductContribution(static_files={"index.html": product_index}, page_contracts=(page,))
    request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(product=product))})
    context = SimpleNamespace(roots=SimpleNamespace(dashboards_dir=tmp_path))
    for path in ("", "index.html"):
        response = main.serve_static(path, request, context)
        assert response.path == product_index
    contracts = [c for c in route_contracts.all_page_contracts(product) if c.file == "index.html"]
    # The product home replaces nothing at /machinery; a product contract for the same URL would.
    assert contracts == [route_contracts.PAGE_CONTRACTS[0], page]
    same_url = replace(page, url="/machinery")
    assert [c for c in route_contracts.all_page_contracts(
        ProductContribution(static_files={}, page_contracts=(same_url,))) if c.file == "index.html"] == [same_url]
    request.app.state.product = EMPTY
    assert main.serve_static("", request, context).body == b"machinery home"


def test_machinery_path_serves_machinery_home_when_product_owns_root(tmp_path, monkeypatch):
    """Defect class: a product that declares its own home at ``/`` hides the machinery page."""
    from lu_machinery.api import main
    from lu_machinery.api.product_contribution import ProductContribution

    monkeypatch.setattr(main.config, "PRODUCT_ROOT", tmp_path)
    product_index = tmp_path / "product.html"
    product_index.write_text("product home")
    machinery_index = tmp_path / "index.html"
    machinery_index.write_text("machinery home")
    product = ProductContribution(static_files={"index.html": product_index})
    request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(product=product))})
    context = SimpleNamespace(roots=SimpleNamespace(dashboards_dir=tmp_path))
    assert main.serve_static("", request, context).path == product_index
    assert main.serve_static("machinery", request, context).body == b"machinery home"

    # A path the machinery dashboards do not hold still reaches the product's declared file.
    empty_dashboards = tmp_path / "empty"
    empty_dashboards.mkdir()
    bare = SimpleNamespace(roots=SimpleNamespace(dashboards_dir=empty_dashboards))
    declared_product = ProductContribution(static_files={"index": product_index})
    declared_request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(product=declared_product))})
    assert main.serve_static("index", declared_request, bare).path == product_index


def test_unknown_browser_path_gets_html_404_with_nav(tmp_path):
    """Defect class: a browser dead-ends on raw JSON for an unknown or trailing-slash page path,
    or an /api/ client stops getting JSON."""
    import re

    from fastapi.testclient import TestClient

    from lu_machinery.api import main, route_contracts
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    (tmp_path / "dashboards").mkdir()
    for page in route_contracts.PAGE_CONTRACTS:
        (tmp_path / "dashboards" / page.file).write_text(f"<p>{page.file}</p>")
    client = TestClient(main.create_app(fixture_context(tmp_path), product=EMPTY))
    browser = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    assert client.get("/fleet", headers=browser).text == "<p>fleet.html</p>"
    by_file = {page.file: page for page in route_contracts.PAGE_CONTRACTS}
    links = [by_file[lead_file].url for _, _, lead_file in route_contracts.NAV_GROUPS] + ["https://claude.ai/code", "/"]
    for path in ("/not-a-monitor-page", "/a/b/", "/fleet/", "/fleet.html/", "/machinery/", "/index.html/", "/apix", "/files-x"):
        response = client.get(path, headers=browser)
        assert (response.status_code, response.headers["content-type"]) == (404, "text/html; charset=utf-8"), path
        assert re.findall(r'<a href="([^"]*)"', response.text) == links, path
        assert "not-a-monitor-page" not in response.text
    # The API and the /files alias, at their root or under it, keep the JSON error whatever the client accepts.
    for path in ("/api/not-a-route", "/api/fleet/not-a-route/", "/files", "/files?format=json"):
        for headers in (browser, {"accept": "application/json"}):
            response = client.get(path, headers=headers)
            assert (response.status_code, response.json()["error"]) == (404, "http_error"), path


def test_monitor_navigation_lists_the_pages_the_product_declares(tmp_path, monkeypatch):
    """Defect class: a product page label appears in the shared machinery Monitor navigation."""
    import html
    import re

    from lu_machinery.api import main, route_contracts
    from lu_machinery.api.product_contribution import ProductContribution, checked_product

    monkeypatch.setattr(main.config, "PRODUCT_ROOT", tmp_path)
    for contract in route_contracts.PAGE_CONTRACTS:
        (tmp_path / contract.file).write_text('<nav id="machinery-nav">__MACHINERY_NAV__</nav>')
    product_home = tmp_path / "product-home.html"
    product_home.write_text("product home")
    base = replace(route_contracts.PAGE_CONTRACTS[0], label="")
    # The Monitor serves a product only as checked at load (create_app, load_product).
    product = checked_product(ProductContribution(
        static_files={"index.html": product_home},
        page_contracts=(
            replace(base, file="index.html", url="/"),
            replace(base, file="curriculum-dashboard.html", url="/curriculum-dashboard.html"),
            replace(base, file="labelled.html", url="/labelled", label='Q&A "x"'),
            replace(base, file="again.html", url="/labelled", label="Repeated URL"),
            replace(base, file="blank.html", url="/blank", label="  \t "),
            replace(base, file="bidi.html", url="/bidi", label="a\u202eb\n  c\x00"),
            # Contracts that reuse a machinery URL or alias replace the contract, never the machinery page.
            replace(base, file="product-fleet.html", url="/fleet", label="Product fleet"),
            replace(base, file="fleet.html", url="/fleet", label="Second fleet"),
            replace(base, file="alias.html", url="/fleet.html"),
            replace(base, file="overview.html", url="/index"),
            replace(base, file="elsewhere.html", url="//example.invalid/x"),
            replace(base, file="relative.html", url="relative"),
            replace(base, file="backslash.html", url="/\\example.invalid"),
            replace(base, file="space.html", url="/a b"),
            # F3: the route's own lookup decides, on the path a browser requests; URLs it answers with a
            # machinery page are not product links, and a product page the route leaves to it is one.
            replace(base, file="slash.html", url="/fleet.html/"),
            replace(base, file="home-slash.html", url="/index.html/"),
            replace(base, file="encoded.html", url="/fleet%2Ehtml?tab=x#y"),
            replace(base, file="dots.html", url="/x/../fleet"),
            replace(base, file="machinery.html", url="/machinery.html"),
            replace(base, file="reports.html", url="/a/%2e/%2E%2e/reports"),
            replace(base, file="notes.html", url="/notes?folder=a\\b#s one"),
            replace(base, file="again-notes.html", url="/x/../notes"),
            # The page is parsed as HTML first: a NUL in the attribute becomes U+FFFD.
            replace(base, file="nul.html", url="/fleet\x00"),
            replace(base, file="lead-nul.html", url="\x00/reports"),
            # Distinct declared URLs stay distinct links: the product may tell them apart.
            replace(base, file="tab.html", url="/reports?tab=second"),
            replace(base, file="dup-notes.html", url="/y/../notes?folder=a\\b#s one"),
            # F4: a file name or URL with nothing visible falls back to the next visible name.
            replace(base, file="----.html", url="/dashes"),
            replace(base, file="\u2067\u3164.html", url="/--"),
        ),
    ))
    request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(product=product))})
    context = SimpleNamespace(roots=SimpleNamespace(dashboards_dir=tmp_path))
    by_file = {c.file: c for c in route_contracts.PAGE_CONTRACTS}
    lead_files = {lead_file for _, _, lead_file in route_contracts.NAV_GROUPS}
    companions_by_group: dict[str, list[route_contracts.PageContract]] = {}
    for page in route_contracts.PAGE_CONTRACTS:
        if page.file not in lead_files:
            companions_by_group.setdefault(page.nav_group, []).append(page)
    for contract in route_contracts.PAGE_CONTRACTS:
        # The shared nav lists the ten primary entries in order, active group's companion links, and Talk to the CTO.
        expected: list[tuple[str, str]] = []
        for group_key, group_label, lead_file in route_contracts.NAV_GROUPS:
            expected.append((by_file[lead_file].url, html.escape(group_label)))
            if group_key == contract.nav_group:
                for comp in companions_by_group.get(group_key, []):
                    expected.append((comp.url, html.escape(comp.label)))
        expected.append(("https://claude.ai/code", "Talk to the CTO"))
        for path in (contract.url.lstrip("/"), "index" if contract.file == "index.html" else contract.file):
            body = main.serve_static(path, request, context).body.decode("utf-8")
            links = re.findall(r'<a href="([^"]*)"([^>]*)>(.*?)</a>', body)
            stripped = [(href, re.sub(r"<[^>]+>", "", inner).replace(" (current page)", "")) for href, _, inner in links]
            assert stripped == expected, path
            # Declared product pages are served, and none of their labels is a navigation entry.
            assert not any(label in {
                "Curriculum dashboard", "Q&amp;A &quot;x&quot;", "Blank", "ab c", "Space",
                "Machinery", "Reports", "Notes", "Again notes", "Nul", "Tab", "Dup notes", "Dashes", "/--",
            } for _, label in stripped), path
            assert [href for href, attrs, _ in links if 'aria-current="page"' in attrs] == [contract.url], path
            assert [href for href, _, inner in links if "(current page)" in inner] == [contract.url], path


def test_unusable_static_declaration_is_rejected_at_load_not_linked(tmp_path, monkeypatch):
    """Defect class: a product declaration the Monitor cannot serve or read is linked instead of refused at load.

    A declared static file that is missing, a directory, outside the product root or a symlink loop
    got a navigation link its route answered with 404 (F8); a page contract whose fields are not plain
    strings reached the navigation (F7). Both now refuse the product, naming the entry.
    """
    from lu_machinery.api import main, route_contracts
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import ProductContribution, ProductEntryError, checked_product

    root = tmp_path / "product"
    root.mkdir()
    monkeypatch.setattr(main.config, "PRODUCT_ROOT", root)
    (root / "reports.html").write_text("reports")
    (root / "folder").mkdir()
    (tmp_path / "outside.html").write_text("outside")
    (root / "escape.html").symlink_to(tmp_path / "outside.html")
    (root / "loop.html").symlink_to(root / "loop.html")
    page = replace(route_contracts.PAGE_CONTRACTS[0], file="reports.html", url="/reports", label="Reports")
    context = fixture_context(tmp_path)

    # A usable declaration loads. Its page label is not a navigation entry.
    static = {"reports.html": root / "reports.html"}
    good = checked_product(ProductContribution(static_files=static, page_contracts=(page,)))
    assert good.page_contracts[0].nav_label == "Reports"
    assert '<a href="/reports" class="product first">Reports</a>' not in main._machinery_nav_html(None)

    popped = replace(page)
    del vars(popped)["url"]
    unusable = {
        "static_files['reports.html']": {"reports.html": root / "missing.html"},
        "static_files['folder.html']": {"folder.html": root / "folder"},
        "static_files['escape.html']": {"escape.html": root / "escape.html"},
        "static_files['loop.html']": {"loop.html": root / "loop.html"},
        "static_files['text.html']": {"text.html": "reports.html"},
    }
    for entry, static_files in unusable.items():
        product = ProductContribution(static_files=static_files, page_contracts=(page,))
        with pytest.raises(ProductEntryError) as refused:
            main.create_app(context, product=product)
        assert str(refused.value).startswith(entry), refused.value
    malformed = {
        "page_contracts[0]": (None,),
        "page_contracts[0].label": (replace(page, label=None),),
        "page_contracts[0].url": (replace(page, url=type("Url", (str,), {})("/reports")),),
        "page_contracts[1].url": (page, popped),
        "page_contracts is list": [page],
    }
    for entry, pages in malformed.items():
        with pytest.raises(ProductEntryError) as refused:
            main.create_app(context, product=ProductContribution(page_contracts=pages))
        assert str(refused.value).startswith(entry), refused.value


def test_navigation_and_route_agree_on_a_broken_tree(tmp_path, monkeypatch):
    """Defect class: interpreter-dependent path resolution.

    Python's ``realpath`` and ``Path.is_file`` answer a broken tree (a symlink loop, ``..`` after a
    missing or non-directory component, a denied directory, an overlong name, a dangling link)
    differently on 3.12 and 3.13+, so a lookup through them gave the route, and the navigation that
    must match it, a different answer on each interpreter. The lookup now asks the kernel first, so
    each answer below is the same on every supported interpreter. The navigation lists no
    product page.
    """
    import os
    import re

    from fastapi import HTTPException

    from lu_machinery.api import main, route_contracts
    from lu_machinery.api.product_contribution import ProductContribution, checked_product

    dashboards = tmp_path / "dashboards"
    outside = tmp_path / "outside"
    product_root = tmp_path / "product"
    for directory in (dashboards, outside, product_root, dashboards / "denied"):
        directory.mkdir()
    monkeypatch.setattr(main.config, "PRODUCT_ROOT", product_root)
    (outside / "real.html").write_text("outside")
    (dashboards / "file.txt").write_text("file")
    (dashboards / "denied" / "x.html").write_text("denied")
    long_name = "l" * 300
    links = {
        "loop.html": "loop.html",
        "missing-cut.html": "missing/../loop.html/../leaf.html",
        "file-cut.html": "file.txt/../loop.html/../leaf.html",
        "leaf.html": str(outside / "real.html"),
        "denied-alias.html": "denied/x.html",
        "long.html": str(outside / f"{long_name}.html"),
        "dangling.html": str(outside / "missing.html"),
    }
    for index in range(41):  # one more link than the kernel follows
        links[f"chain{index}.html"] = f"chain{index + 1}.html"
    (dashboards / "chain41.html").write_text("chain end")
    for name, target in links.items():
        (dashboards / name).symlink_to(target)
    expected = {
        "/loop": 404,
        "/missing-cut": "product",
        "/file-cut": "product",
        "/denied/x": 404,
        "/denied-alias": 404,
        "/long": 404,
        f"/{long_name}": 404,
        "/dangling.html": "product",
        "/chain0": 404,
        "/leaf.html": 403,
    }
    (dashboards / "denied").chmod(0)
    try:
        if os.access(dashboards / "denied", os.X_OK):  # privileged: a mode cannot deny a lookup
            for url in ("/denied/x", "/denied-alias"):
                del expected[url]
        # The product declares a page at every path, so a path the route leaves to it is served from it.
        static = {}
        for index, url in enumerate(expected):
            (product_root / f"{index}.html").write_text(url)
            static[url.lstrip("/")] = product_root / f"{index}.html"
        base = route_contracts.PAGE_CONTRACTS[0]
        product = checked_product(ProductContribution(
            static_files=static,
            page_contracts=tuple(replace(base, file=f"{i}.html", url=url, label=url) for i, url in enumerate(expected)),
        ))
        request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(product=product))})
        context = SimpleNamespace(roots=SimpleNamespace(dashboards_dir=dashboards))
        answers: dict[str, int | str] = {}
        for url in expected:
            try:
                response = main.serve_static(url.lstrip("/"), request, context)
            except HTTPException as refused:
                answers[url] = refused.status_code
            else:
                answers[url] = "product" if response.path.is_relative_to(product_root) else str(response.path)
        listed = re.findall(r'<a href="([^"]*)" class="product', main._machinery_nav_html(None))
    finally:
        (dashboards / "denied").chmod(0o700)
    assert answers == expected
    assert listed == []


@pytest.mark.parametrize("asset", ["machinery.css", "machinery.js"])
def test_shared_asset_revalidation_drops_repeat_bytes_without_hiding_same_stat_releases(tmp_path, asset):
    import mimetypes
    import os

    from fastapi.testclient import TestClient

    from lu_machinery.api import main
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    context = fixture_context(tmp_path)
    path = context.roots.dashboards_dir / asset
    path.parent.mkdir()
    path.write_bytes(b"/*old*/")
    stamp = path.stat().st_mtime_ns
    client = TestClient(main.create_app(context, product=EMPTY))
    url = "/" + asset
    first = client.get(url)
    assert (first.status_code, first.content) == (200, b"/*old*/")
    assert first.headers["content-type"].split(";")[0] == mimetypes.guess_type(asset)[0]
    tag = first.headers["etag"]
    for value in (tag, "*", f'"other,opaque", W/{tag}'):
        hit = client.get(url, headers={"If-None-Match": value})
        assert (hit.status_code, hit.content) == (304, b"")
        assert "content-length" not in hit.headers
        assert hit.headers["etag"] == tag
        assert hit.headers["cache-control"] == first.headers["cache-control"] == "no-cache"
    path.write_bytes(b"/*new*/")
    os.utime(path, ns=(stamp, stamp))
    stale = {"If-None-Match": tag, "If-Modified-Since": first.headers["last-modified"]}
    changed = client.get(url, headers=stale)
    assert (changed.status_code, changed.content) == (200, b"/*new*/")
    assert changed.headers["etag"] != tag
    assert client.get(url, headers={"If-Modified-Since": stale["If-Modified-Since"]}).content == changed.content


def test_asset_hit_cannot_override_failed_preconditions_or_corrupt_ranges(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lu_machinery.api import main
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    context = fixture_context(tmp_path)
    dashboards = context.roots.dashboards_dir
    dashboards.mkdir()
    (dashboards / "machinery.js").write_bytes(b"abcdefgh")
    client = TestClient(main.create_app(context, product=EMPTY))

    def get(**headers):
        return client.get("/machinery.js", headers=headers)

    tag = get().headers["etag"]
    old = "Sun, 06 Nov 1994 08:49:37 GMT"
    for condition in ({"If-Match": f"W/{tag}"}, {"If-Match": '"old"'}, {"If-Unmodified-Since": old}):
        failed = get(**condition, **{"If-None-Match": tag})
        assert failed.status_code == 412
        assert failed.headers["cache-control"] == "no-store"
    assert get(**{"If-Match": tag, "If-Unmodified-Since": old, "If-None-Match": tag}).status_code == 304
    assert get(**{"If-None-Match": '"old", *'}).status_code == 200
    repeated = [("If-None-Match", '"old"'), ("If-None-Match", tag)]
    assert client.get("/machinery.js", headers=repeated).status_code == 304
    # Monitor's sanitizer suppresses ranges for non-API GETs. The bare router
    # retains Starlette's single and multipart responses.
    assert get(Range="bytes=2-4").content == b"abcdefgh"
    router = FastAPI()
    router.state.ctx = context
    router.include_router(main.core_router)
    client = TestClient(router)
    partial = get(Range="bytes=2-4", **{"If-Range": tag})
    assert (partial.status_code, partial.content, partial.headers["content-range"]) == (206, b"cde", "bytes 2-4/8")
    assert partial.headers["etag"] == tag
    assert get(Range="bytes=2-4", **{"If-Range": '"old"'}).content == b"abcdefgh"
    assert get(Range="bytes=2-4", **{"If-None-Match": tag}).status_code == 304
    assert get(Range="bytes=99-").status_code == 416
    assert get(Range="bad").status_code == 400
    multi = get(Range="bytes=0-1,5-6")
    assert multi.status_code == 206 and b"\r\nab\r\n" in multi.content and b"\r\nfg\r\n" in multi.content


def test_machinery_split_pages_contracts_shared_assets_and_scoped_reads():
    """Defect class: a split dashboard page misses its contract, shared nav/assets, or fetches another area's API."""
    import re
    import subprocess

    from lu_machinery.api import main, route_contracts
    from lu_machinery.api.product_contribution import EMPTY
    from lu_machinery.common.repo_root import machinery_path

    dashboards = machinery_path("api/dashboards")
    html_files = sorted(path.name for path in dashboards.glob("*.html"))
    contract_files = sorted(page.file for page in route_contracts.PAGE_CONTRACTS)
    assert html_files == contract_files
    assert route_contracts.PAGE_CONTRACTS[0].file == "index.html"
    assert route_contracts.PAGE_CONTRACTS[0].url == "/machinery"

    request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(product=EMPTY))})
    context = SimpleNamespace(roots=SimpleNamespace(dashboards_dir=dashboards))

    # Every contracted page and shared asset serves directly from dashboards_dir.
    for asset in ("machinery.css", "machinery.js"):
        response = main.serve_static(asset, request, context)
        assert response.path == dashboards / asset
    expected_primary_nav = [
        ("/machinery", "Home"),
        ("/pages", "Lessons and results"),
        ("/projects", "Projects"),
        ("/subscriptions", "Accounts"),
        ("/fleet", "Agents"),
        ("/model-stats", "Model statistics and efficiency"),
        ("/telemetry", "Servers and problems"),
        ("/news", "News"),
        ("/journal", "Journal"),
        ("/retros", "Decisions"),
    ]
    expected_companions: dict[str, list[tuple[str, str]]] = {
        "/projects": [("/pull-requests", "Pull requests")],
        "/subscriptions": [("/ai-accounts", "AI Accounts")],
        "/fleet": [("/prompts", "Regular prompts")],
        "/telemetry": [("/routing", "Routing"), ("/comms", "Comms"), ("/releases", "Releases")],
    }
    parent_by_url = {
        comp_url: lead_url
        for lead_url, comps in expected_companions.items()
        for comp_url, _ in comps
    }
    for page in route_contracts.PAGE_CONTRACTS:
        slug = page.url.lstrip("/")
        response = main.serve_static(slug, request, context)
        body = response.body.decode("utf-8")
        assert "__MACHINERY_" not in body, page.file
        if page.file == "index.html":
            assert "/machinery.css" in body
            assert "/machinery.js" in body
            root_response = main.serve_static("", request, context)
            assert b"/machinery.css" in root_response.body
            # /index is the same page with the same fill-ins.
            assert main.serve_static("index", request, context).body == response.body
        else:
            assert main.serve_static(page.file, request, context).body == response.body
        # The shared navigation is in the served HTML (no script needed): ten primary entries in order,
        # companion links under their active parent, and Talk to the CTO below.
        nav = re.search(r'<nav class="pages" id="machinery-nav"[^>]*>(.*?)</nav>', body, re.S)
        assert nav, page.file
        links = re.findall(r'<a href="([^"]*)"([^>]*)>(.*?)</a>', nav.group(1))
        active_parent = parent_by_url.get(page.url, page.url)
        expected_links: list[tuple[str, str]] = []
        for lead_url, lead_label in expected_primary_nav:
            expected_links.append((lead_url, lead_label))
            if lead_url == active_parent:
                expected_links.extend(expected_companions.get(lead_url, []))
        expected_links.append(("https://claude.ai/code", "Talk to the CTO"))
        rendered_links = [
            (href, re.sub(r"<[^>]+>", "", re.sub(r'<span class="visually-hidden">.*?</span>', "", inner)).strip())
            for href, _, inner in links
        ]
        assert rendered_links == expected_links, page.file
        assert [href for href, attrs, _ in links if 'aria-current="page"' in attrs] == [page.url], page.file
        assert [href for href, _, inner in links if '<span class="visually-hidden"> (current page)</span>' in inner] == [page.url], page.file
        in_group_links = [href for href, attrs, _ in links if 'class="in-group"' in attrs]
        if page.url in parent_by_url:
            assert in_group_links == [parent_by_url[page.url]], page.file
        else:
            assert in_group_links == [], page.file
        assert not any("product" in attrs for _, attrs, _ in links)
        # Acceptance B: no page duplicates the shared palette tokens from machinery.css.
        assert not re.search(r"--(?:bg|card|fg|muted|link|warn|unknown|focus)\s*:", body), page.file

    # Every page loads the shared stylesheet, script, landmarks, and only its own API endpoints.
    milestones_contract = route_contracts.contract_for_route("/api/milestones")
    assert milestones_contract is not None
    assert "projects.html" in milestones_contract.consumers
    assert "history" in milestones_contract.purpose
    assert any(page.file == "projects.html" and page.url == "/projects" for page in route_contracts.PAGE_CONTRACTS)

    expected_apis = {
        "index.html": {"/api/monitor/brief/v1"},
        "projects.html": {"/api/milestones", "/api/fleet/model-stats/planning", "/api/git/pull-requests", "/api/journal"},
        "subscriptions.html": {
            "/api/state/pace/v1",
            "/api/state/routing-budget",
            "/api/runtime/logins",
            "/api/ai-accounts/v1",
            "/api/fleet/seats",
            "/api/provider-limits/v1",
        },
        "ai-accounts.html": {"/api/ai-accounts/v1"},
        "fleet.html": {
            "/api/monitor/brief/v1",
            "/api/session-streams/v1/coordinators",
            "/api/fleet/workers/v1",
            "/api/delegate/active",
            "/api/delegate/recent",
            "/api/comms/v1/metrics",
            "/api/git/pull-requests",
            "/api/fleet/seats",
            "/api/fleet/acp/conversations",
            "/api/runtime/acp/conversations",
        },
        "comms.html": {
            "/api/comms/v1/metrics",
            "/api/comms/v1/dead-letters",
            "/api/fleet/seats",
            "/api/fleet/deliveries",
            "/api/fleet/messages",
        },
        "pull-requests.html": {"/api/git/pull-requests"},
        "pages.html": {
            "/api/state/pages/v1", "/api/state/page/v1", "/api/state/page-live/v1", "/api/state/page-requests/v1",
        },
        "prompts.html": {"/api/state/prompts/v1"},
        "routing.html": {"/api/runtime/routing"},
        "model-stats.html": {"/api/fleet/model-stats"},
        "journal.html": {"/api/journal"},
        "news.html": {"/api/news"},
        "retros.html": {"/api/cto/retros"},
        "releases.html": {"/api/releases/v1"},
        "telemetry.html": {
            "/api/telemetry/v1/tasks",
            "/api/telemetry/v1/trace",
            "/api/telemetry/v1/errors",
            "/api/telemetry/v1/triggers",
            "/api/telemetry/v1/tests",
            "/api/telemetry/v1/deploy-check",
            "/api/telemetry/v1/capacity",
            "/api/telemetry/v1/servers",
            "/api/telemetry/v1/process-report",
        },
    }
    assert set(expected_apis) == set(html_files)
    for filename, allowed in expected_apis.items():
        text = (dashboards / filename).read_text(encoding="utf-8")
        assert '<link rel="stylesheet" href="/machinery.css">' in text, filename
        chrome_script = '<script src="/machinery.js"></script>'
        assert text.count(chrome_script) == 1, filename
        assert text.index(chrome_script) < text.index('<link rel="stylesheet" href="/machinery.css">'), filename
        assert 'class="skip" href="#main"' in text, filename
        assert '<main id="main" tabindex="-1">' in text, filename
        assert 'id="machinery-nav"' in text, filename
        assert 'id="machinery-sites"' in text, filename
        assert 'id="theme-toggle"' in text, filename
        found_apis = set(re.findall(r"/api/[a-z0-9/_-]+", text))
        assert found_apis == allowed, (filename, found_apis, allowed)

    # The shared script rejects unsafe URLs, and its panel and rendering regressions stay fixed.
    node_script = r"""
const assert = require('node:assert/strict');
const M = require(process.argv[1]);
assert.equal(M.safeHttpUrl('https://github.com/learn-ukrainian/machinery/pull/1'), 'https://github.com/learn-ukrainian/machinery/pull/1');
assert.equal(M.safeHttpUrl('javascript:alert(1)'), null);
assert.equal(M.safeHttpUrl('data:text/html,x'), null);
assert.equal(M.prLink('machinery', {number: 9, url: 'javascript:alert(1)'}), 'machinery#9');
assert.equal(M.ageSpan('not-a-date'), null);
assert.equal(M.ageSpan(null), null);

// Regression checks for F1 (Fleet PR enrichment clears on failure), F2 (Overview keeps unknown reset forecast
// in attention list), and F3 (Overview qualifies merge queue when PR coverage is unreadable or truncated).
const fs = require('node:fs');
const path = require('node:path');
const dashboardsDir = path.dirname(process.argv[1]);
const extractScript = (file, until) => {
  const html = fs.readFileSync(path.join(dashboardsDir, file), 'utf8');
  const marker = '<script src="/machinery.js"></script>';
  const after = html.slice(html.indexOf(marker) + marker.length);
  const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
  return inline.slice(0, inline.indexOf(until));
};

// Home renderers (index.html)
const overviewBody = extractScript('index.html', '\nstartBrief();');
const overview = new Function('Machinery', overviewBody + '\nreturn {renderNeeds, renderStandsStill, renderRuns, renderNewSinceYesterday, renderAccounts, renderProblems, briefSectionState};')(M);

const staleReading = {receivedAt: Date.parse('2030-01-01T00:05:00Z')};
const unknownProblems = overview.renderProblems({
  machinery: {alerts: {source: 'alerts', state: 'unknown', age_s: null, bound_s: 60}, failures: {source: 'telemetry', state: 'unknown', age_s: null, bound_s: 60}},
  blocked: {sources: {coordinators: {state: 'unknown'}, pull_requests: {state: 'unknown'}, planning: {state: 'unknown'}}, items: []},
});
assert.match(unknownProblems.html, /Nothing we measure is down\. Not measured:/);
assert.doesNotMatch(unknownProblems.html, /Nothing you use is down/);
const healthyProblems = overview.renderProblems({
  machinery: {alerts: {source: 'alerts', state: 'fresh', age_s: 5, bound_s: 60, firing: 0, heartbeat: true, public_site_measured: true, items: []},
    failures: {source: 'telemetry', state: 'fresh', age_s: 5, bound_s: 60, failed_work: 0}},
  blocked: {sources: {coordinators: {state: 'fresh', age_s: 5, bound_s: 60}, pull_requests: {state: 'fresh', age_s: 5, bound_s: 60}, planning: {state: 'fresh', age_s: 5, bound_s: 60}}, items: []},
});
assert.match(healthyProblems.html, /Nothing you use is down\./);

const unknownLimits = overview.renderAccounts({running_out: {source: 'ai_accounts', state: 'unknown', age_s: null, bound_s: 900, reason: 'no_limit_reading', items: [], unknown_count: 2}});
assert.match(unknownLimits.html, /Could not read accounts/);
assert.doesNotMatch(unknownLimits.html, /enough/);
const healthyLimits = overview.renderAccounts({
  pace: {state: 'fresh', age_s: 10, bound_s: 900, accounts: [{pool: 'claude:a', account: 'Claude a', reading_status: 'fresh', used_pct: 20, verdict: 'ok'}]},
  running_out: {source: 'ai_accounts', state: 'fresh', age_s: 10, bound_s: 900, reason: null, items: [], unknown_count: 0},
});
assert.match(healthyLimits.html, /Claude a.*80%.*enough/);

const unreadableRepoPrs = {
  status: 'ok',
  repositories: [
    {name: 'machinery', status: 'ok', open_total: 1, pull_requests: [{number: 1, ci: 'success', review: 'success', queue: null}]},
    {name: 'infra-private', status: 'unknown', reason: 'not_readable', open_total: null, pull_requests: []},
  ],
};
assert.match(M.prChips(unreadableRepoPrs).join(''), /1<\/b> open PR, 0 queued \(a repository is unknown\)/);
const fiftyPrs = Array.from({length: 50}, (_, i) => ({number: i + 1, ci: 'success', review: 'success', queue: null}));
const truncatedRepoPrs = {
  status: 'ok',
  repositories: [{name: 'machinery', status: 'ok', open_total: 51, pull_requests: fiftyPrs}],
};
assert.match(M.prChips(truncatedRepoPrs).join(''), /51<\/b> open PRs, 0 queued \(not all PRs listed\)/);
const unknownTotalPrs = {
  status: 'ok',
  repositories: [
    {name: 'machinery', status: 'ok', open_total: null, pull_requests: [{number: 7, url: 'https://github.com/learn-ukrainian/machinery/pull/7', ci: 'success', review: 'success', queue: {position: 1, state: 'queued'}}]},
    {name: 'learn-ukrainian', status: 'ok', open_total: 0, pull_requests: []},
  ],
};
assert.match(M.prChips(unknownTotalPrs).join(''), /<b>1<\/b> open PR, 1 queued \(not all PRs listed\)/);
void staleReading;

// F1 + F4 against Fleet (fleet.html):
// 1. Fresh 30s snapshot with readable repo + unreadable sibling (X-Snapshot-State: stale) preserves CI green & queued 1 (F4).
// 2. Expired HTTP 200 cached snapshot (240s old, 210s bound, X-Snapshot-State: stale) clears CI green & queued 1 (F1).
// 3. Browser clock offsets (-120s behind / +240s ahead) honor X-Snapshot-Age-S over observed_at (F1).
// 4. HTTP 503 clears CI green & queued 1 and falls back to delivery_pr #42 (F1).
(async () => {
  const elements = new Map();
  globalThis.document = {
    querySelectorAll() { return []; },
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, {
        textContent: '', innerHTML: '', className: '', hidden: true, value: '', options: [],
        childElementCount: 0, dataset: {},
        setAttribute() {}, addEventListener() {}, querySelector() { return null; },
      });
      return elements.get(id);
    },
  };
  const fleetWorkersResponse = () => ({
    ok: true, status: 200,
    headers: {get: name => ({'X-Snapshot-Age-S': '1', 'X-Snapshot-Stale-After-S': '30'})[name] ?? null},
    text: async () => JSON.stringify({
      hosts: [{
        host_id: 'host-a', freshness: 'fresh', workers_status: 'reported',
        workers: [{id: 't1', agent: 'codex', source: 'delegate', kind: 'delegate', state: 'live', age_s: 10}],
      }],
    }),
  });
  let mode = 'fresh_partial';
  globalThis.fetch = async (url) => {
    if (String(url).includes('/api/git/pull-requests')) {
      if (mode === 'http_503') return {ok: false, status: 503, text: async () => '{}', headers: {get: () => null}};
      const ageS = mode === 'expired_200' || mode === 'clock_behind_expired' ? 240 : 30;
      const clockOffsetS = mode === 'clock_behind_expired' ? -120 : mode === 'clock_ahead_fresh' ? 240 : 0;
      const observedAt = new Date(Date.now() - (ageS + clockOffsetS) * 1000).toISOString();
      const repos = [
        {
          name: 'machinery',
          status: 'ok',
          open_total: 1,
          pull_requests: [{number: 42, url: 'https://github.com/learn-ukrainian/machinery/pull/42', ci: 'success', queue: {position: 1}, task_reference: 't1'}],
        },
        ...(mode === 'fresh_partial'
          ? [{name: 'infra-private', status: 'unknown', reason: 'not_readable', open_total: null, pull_requests: []}]
          : []),
      ];
      const headers = {
        'X-Snapshot-Age-S': String(ageS),
        'X-Snapshot-Stale-After-S': '210',
        'X-Snapshot-State': 'stale',
      };
      return {
        ok: true,
        status: 200,
        headers: {get: name => headers[name] ?? null},
        text: async () => JSON.stringify({status: 'ok', observed_at: observedAt, repositories: repos}),
      };
    }
    if (url === '/api/fleet/workers/v1') return fleetWorkersResponse();
    return {
      ok: true,
      status: 200,
      headers: {get: () => null},
      text: async () => JSON.stringify({
        tasks: [{task_id: 't1', agent: 'codex', model: 'gpt-6.2-sol', age_s: 10, delivery_pr: '#42'}],
        deliveries: {queued: 0},
        jobs: {queued: 0},
        store: {reachable: true},
      }),
    };
  };
  const fleetBody = extractScript('fleet.html', '\nrunner.start();');
  const {runner: fleetRunner, prSnapshotFresh, renderRecent} = new Function('Machinery', fleetBody + '\nreturn {runner, prSnapshotFresh, renderRecent};')(M);
  // A finished task's audit alert must be visible even when the outcome is successful.
  const row = {task_id: 'changed', result: 'finished', change_audit_alert: true};
  const brief = item => ({ended: {state: 'fresh', age_s: 1, bound_s: 90, window_hours: 12, total: 1, failed: 0, items: [item]}});
  assert.match(renderRecent(brief(row)), /Audit alert/);
  assert.doesNotMatch(renderRecent(brief({...row, change_audit_alert: false})), /Audit alert/);
  await fleetRunner.refreshAll();
  await new Promise(resolve => setImmediate(resolve));
  const partialHtml = document.getElementById('workers-content').innerHTML;
  assert.match(partialHtml, /CI green/, 'F4: readable repo preserves CI green despite unreadable sibling');
  assert.match(partialHtml, /queued 1/, 'F4: readable repo preserves queued 1 despite unreadable sibling');

  mode = 'expired_200';
  await fleetRunner.refreshAll();
  await new Promise(resolve => setImmediate(resolve));
  const expiredHtml = document.getElementById('workers-content').innerHTML;
  assert.doesNotMatch(expiredHtml, /CI green/, 'F1: expired HTTP 200 snapshot clears CI green');
  assert.doesNotMatch(expiredHtml, /queued 1/, 'F1: expired HTTP 200 snapshot clears queued 1');
  assert.match(expiredHtml, /#42/);

  mode = 'clock_behind_expired';
  await fleetRunner.refreshAll();
  await new Promise(resolve => setImmediate(resolve));
  const behindHtml = document.getElementById('workers-content').innerHTML;
  assert.doesNotMatch(behindHtml, /CI green/, 'F1: -120s browser clock offset still expires 240s server snapshot');
  assert.doesNotMatch(behindHtml, /queued 1/, 'F1: -120s browser clock offset still clears queued 1');
  assert.match(behindHtml, /#42/);

  mode = 'clock_ahead_fresh';
  await fleetRunner.refreshAll();
  await new Promise(resolve => setImmediate(resolve));
  const aheadHtml = document.getElementById('workers-content').innerHTML;
  assert.match(aheadHtml, /CI green/, 'F1: +240s browser clock offset still trusts 30s server snapshot');
  assert.match(aheadHtml, /queued 1/, 'F1: +240s browser clock offset still keeps queued 1');

  const now = Date.now();
  const readable = {status: 'ok', repositories: [{name: 'machinery', status: 'ok', open_total: 0, pull_requests: []}]};
  const skewed = new Date(now + 90000).toISOString();
  // A missing, empty, or non-numeric age header is unknown. observed_at does not fill it in, and Number('') is not 0.
  for (const ageHeader of [null, '', ' ', 'unknown']) {
    const reading = {data: {...readable, observed_at: skewed}, ageHeader, boundHeader: '210', state: 'fresh', receivedAt: now};
    assert.equal(M.panelAgeSeconds(reading, now), null, `age header ${JSON.stringify(ageHeader)}`);
    assert.equal(prSnapshotFresh(reading, now), false);
    assert.equal(M.prSnapshotExpired(reading, now), false);
    assert.match(M.headingAge([reading], false, now, undefined, now).text, /source age unknown/);
    assert.doesNotMatch(M.headingAge([reading], false, now, undefined, now).text, /< 1 min old/);
  }
  assert.equal(prSnapshotFresh({data: {...readable, observed_at: skewed}, ageHeader: '30', boundHeader: '210', state: 'fresh', receivedAt: now}, now), true);
  assert.equal(prSnapshotFresh({data: {...readable, observed_at: new Date(now).toISOString()}, ageHeader: '200', bound: 210, state: 'fresh', receivedAt: now - 20000}, now), false);

  mode = 'fresh_partial';
  await fleetRunner.refreshAll();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(document.getElementById('workers-content').innerHTML, /CI green/);

  mode = 'http_503';
  await fleetRunner.refreshAll();
  await new Promise(resolve => setImmediate(resolve));
  const afterFailure = document.getElementById('workers-content').innerHTML;
  assert.doesNotMatch(afterFailure, /CI green/);
  assert.doesNotMatch(afterFailure, /queued 1/);
  assert.match(afterFailure, /#42/);

  // Defect classes: request on page load or poll, stale selection, and body content interpreted as HTML (comms.html).
  {
    const listeners = new Map();
    const pending = new Map();
    const requests = [];
    const timers = [];
    const firstId = 'message_00000000000000000000000000000001';
    const secondId = 'message_00000000000000000000000000000002';
    const makeFakeEl = tag => ({
      tag, children: [], dataset: {}, style: {}, textContent: '', attributes: {},
      set innerHTML(_) { assert.fail('Message reader inserted HTML'); },
      appendChild(child) { this.children.push(child); return child; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      removeAttribute(k) { delete this.attributes[k]; },
      addEventListener(type, listener) { this[type] = listener; },
    });
    document.createElement = makeFakeEl;
    for (const id of ['message-body', 'message-thread']) {
      document.getElementById(id).replaceChildren = function (...nodes) { this.children = nodes; };
    }
    document.getElementById('comms-workspace').classList = {toggle() {}};
    document.getElementById('message-reader').focus = () => {};
    document.addEventListener = (type, handler) => listeners.set(type, [...(listeners.get(type) || []), handler]);
    const commsBody = extractScript('comms.html', '\nrunner.start();');
    const fetchPanel = globalThis.fetch;
    globalThis.fetch = (url, options) => {
      requests.push(url);
      if (!url.startsWith('/api/fleet/messages/')) return fetchPanel(url);
      assert.equal(options.cache, 'no-store');
      return new Promise(resolve => pending.set(url, resolve));
    };
    const originalInterval = globalThis.setInterval;
    globalThis.setInterval = callback => timers.push(callback);
    try {
      document._commsBound = false;
      new Function('Machinery', commsBody + '\nrunner.start();')(M);
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(pending.size, 0);
      assert.ok(requests.some(url => url.startsWith('/api/fleet/deliveries')));
      await timers[0]();
      assert.equal(pending.size, 0);
      const select = id => listeners.get('click').forEach(listener => listener({
        target: {closest: selector => selector === 'button[data-open-message]' ? {dataset: {openMessage: id}} : null},
      }));
      const bodyUrl = id => `/api/fleet/messages/${id}/body`;
      const threadUrl = id => `/api/fleet/messages/${id}/thread?limit=25&offset=0`;
      const resolve = (url, payload) => {
        pending.get(url)({ok: true, status: 200, text: async () => JSON.stringify(payload)});
        pending.delete(url);
      };
      select(firstId);
      select(secondId);
      assert.deepEqual([...pending.keys()], [
        bodyUrl(firstId), threadUrl(firstId), bodyUrl(secondId), threadUrl(secondId),
      ]);
      assert.equal(document.getElementById('message-thread-section').hidden, false);
      const literalBody = '<img src=x onerror="window.executed=true">';
      resolve(bodyUrl(secondId), {state: 'ok', message_id: secondId, body: literalBody});
      resolve(threadUrl(secondId), {
        state: 'ok',
        messages: [{message_id: firstId, kind: 'message', created_at: '2026-11-26T11:00:01Z'}],
        limit: 25,
        offset: 0,
        next_offset: 25,
      });
      await new Promise(resolve => setImmediate(resolve));
      resolve(bodyUrl(firstId), {state: 'ok', message_id: firstId, body: 'late body'});
      resolve(threadUrl(firstId), {state: 'ok', messages: [], limit: 25, offset: 0, next_offset: null});
      await new Promise(resolve => setImmediate(resolve));
      const bodyNode = document.getElementById('message-body').children[1];
      assert.equal(bodyNode.tag, 'pre');
      assert.equal(bodyNode.textContent, literalBody);
      assert.equal(document.getElementById('reader-status').textContent, 'Message loaded.');
      await timers[0]();
      assert.equal(pending.size, 0, 'A poll while the reader is open requests zero bodies and threads');
      const [members, pager] = document.getElementById('message-thread').children;
      members.children[0].children[0].click();
      assert.deepEqual([...pending.keys()], [bodyUrl(firstId)], 'A thread member loads only its own body');
      pager.children[0].click();
      const nextPage = `/api/fleet/messages/${secondId}/thread?limit=25&offset=25`;
      assert.deepEqual([...pending.keys()], [bodyUrl(firstId), nextPage]);
      resolve(bodyUrl(firstId), {state: 'ok', message_id: firstId, body: 'first body'});
      resolve(nextPage, {state: 'ok', messages: [], limit: 25, offset: 25, next_offset: null});
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(document.getElementById('message-body').children[1].textContent, 'first body');
    } finally {
      globalThis.setInterval = originalInterval;
      globalThis.fetch = fetchPanel;
    }

    // F1 regression: filter change while /api/fleet/deliveries is in flight must not drop the reload or snap dropdowns back.
    const savedLoc = globalThis.location;
    const savedHist = globalThis.history;
    const savedFetch2 = globalThis.fetch;
    const savedInterval2 = globalThis.setInterval;
    try {
      const makeSelect = (opts, initial = '') => ({
        options: opts.map(([value, textContent]) => ({value, textContent})),
        value: initial,
        add() {},
        append(opt) { this.options.push(opt); },
        replaceChildren() { this.options = []; },
      });
      const fakeLoc = {origin: 'http://127.0.0.1:8765', pathname: '/comms', search: '', hash: ''};
      globalThis.location = fakeLoc;
      globalThis.history = {
        pushState(_state, _title, url) {
          const parsed = new URL(url, fakeLoc.origin);
          fakeLoc.pathname = parsed.pathname;
          fakeLoc.search = parsed.search;
          fakeLoc.hash = parsed.hash;
        },
      };
      elements.set('filter-seat', makeSelect([['', 'All agents']], ''));
      elements.set('filter-state', makeSelect([['', 'Any state'], ['dead_lettered', 'Dead-lettered'], ['queued', 'Queued']], ''));
      elements.set('filter-since', makeSelect([['24h', 'Last 24 hours'], ['7d', 'Last 7 days'], ['all', 'All time']], '7d'));
      elements.set('deliveries-content', {innerHTML: '', textContent: ''});
      const held = new Map();
      const deliveryFetches = [];
      const countFetches = [];
      globalThis.fetch = (url) => {
        const u = String(url);
        // The section counts above the list read the same route; they are recorded apart from the list's reads.
        if (u.startsWith('/api/fleet/deliveries?limit=1&')) {
          countFetches.push(u);
          return new Promise(() => {});
        }
        if (u.startsWith('/api/fleet/deliveries')) {
          deliveryFetches.push(u);
          return new Promise(resolve => held.set(u, resolve));
        }
        return Promise.resolve({
          ok: true, status: 200, headers: {get: () => null},
          text: async () => JSON.stringify({driver_roster: 'available', external_roster: 'available', availability: 'available', seats: []}),
        });
      };
      globalThis.setInterval = () => 1;
      document._commsBound = false;
      const raceApi = new Function('Machinery', commsBody + '\nrunner.start();\nreturn {navigateFilters};')(M);
      await new Promise(resolve => setImmediate(resolve));
      assert.deepEqual(deliveryFetches, ['/api/fleet/deliveries?limit=25']);
      assert.deepEqual(countFetches, ['queued&since=all', 'running&since=all']
        .map(query => `/api/fleet/deliveries?limit=1&state=${query}`));
      // Change filter while initial deliveries GET is still pending.
      raceApi.navigateFilters('?state=dead_lettered');
      assert.equal(fakeLoc.search, '?state=dead_lettered');
      assert.equal(document.getElementById('filter-state').value, 'dead_lettered');
      // Resolve the stale initial GET (ignoring AbortController, simulating a slow/in-flight response arriving right at change).
      held.get('/api/fleet/deliveries?limit=25')({
        ok: true, status: 200, headers: {get: () => null},
        text: async () => JSON.stringify({
          availability: 'available', driver_roster: 'available', external_roster: 'available',
          filters: {seat: null, state: null, since: '7d'}, total: 1, limit: 25, offset: 0, next_offset: null,
          deliveries: [{message_id: firstId, sender: 'cto', recipient: 'cto', kind: 'message', state: 'acknowledged', attempt_count: 1, created_at: '2026-11-26T11:00:00Z', completed_at: null, waited_s: 1}],
        }),
      });
      await new Promise(resolve => setImmediate(resolve));
      await new Promise(resolve => setImmediate(resolve));
      // Stale row must NOT be painted, dropdown must NOT snap back, and the follow-up dead_lettered GET must have started.
      assert.equal(document.getElementById('filter-state').value, 'dead_lettered');
      assert.doesNotMatch(document.getElementById('deliveries-content').innerHTML, /Delivered · acknowledged/);
      assert.deepEqual(deliveryFetches, ['/api/fleet/deliveries?limit=25', '/api/fleet/deliveries?state=dead_lettered&limit=25']);
      held.get('/api/fleet/deliveries?state=dead_lettered&limit=25')({
        ok: true, status: 200, headers: {get: () => null},
        text: async () => JSON.stringify({
          availability: 'available', driver_roster: 'available', external_roster: 'available',
          filters: {seat: null, state: 'dead_lettered', since: '7d'}, total: 1, limit: 25, offset: 0, next_offset: null,
          deliveries: [{message_id: secondId, sender: 'cto', recipient: 'cto', kind: 'delivery-error', state: 'dead_lettered', attempt_count: 3, created_at: '2026-11-26T11:05:00Z', completed_at: null, waited_s: 5}],
        }),
      });
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(document.getElementById('filter-state').value, 'dead_lettered');
      assert.match(document.getElementById('deliveries-content').innerHTML, /Dead-lettered/);
      assert.equal(deliveryFetches.length, 2, 'No duplicate fetch after follow-up settles');

      // F2 regression: clicking the already-active filter while a load for the same URL is in flight must not abort it as timed out.
      let thirdSignal = null;
      globalThis.fetch = (url, opts) => {
        const u = String(url);
        if (u.startsWith('/api/fleet/deliveries')) {
          deliveryFetches.push(u);
          thirdSignal = opts && opts.signal ? opts.signal : null;
          return new Promise((resolve, reject) => {
            held.set(u + '#3', resolve);
            if (thirdSignal) thirdSignal.addEventListener('abort', () => {
              const err = new Error('aborted'); err.name = 'AbortError'; reject(err);
            });
          });
        }
        return Promise.resolve({
          ok: true, status: 200, headers: {get: () => null},
          text: async () => JSON.stringify({driver_roster: 'available', external_roster: 'available', availability: 'available', seats: []}),
        });
      };
      raceApi.navigateFilters('?state=dead_lettered');
      assert.equal(deliveryFetches.length, 3);
      assert.equal(thirdSignal && thirdSignal.aborted, false);
      // Same-URL reload while #3 is in flight must not abort #3 or show a timeout error.
      raceApi.navigateFilters('?state=dead_lettered');
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(thirdSignal && thirdSignal.aborted, false);
      assert.doesNotMatch(document.getElementById('deliveries-content').innerHTML, /timed out/i);
      held.get('/api/fleet/deliveries?state=dead_lettered&limit=25#3')({
        ok: true, status: 200, headers: {get: () => null},
        text: async () => JSON.stringify({
          availability: 'available', driver_roster: 'available', external_roster: 'available',
          filters: {seat: null, state: 'dead_lettered', since: '7d'}, total: 1, limit: 25, offset: 0, next_offset: null,
          deliveries: [{message_id: secondId, sender: 'cto', recipient: 'cto', kind: 'delivery-error', state: 'dead_lettered', attempt_count: 3, created_at: '2026-11-26T11:05:00Z', completed_at: null, waited_s: 5}],
        }),
      });
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(deliveryFetches.length, 3);
      assert.match(document.getElementById('deliveries-content').innerHTML, /Dead-lettered/);
    } finally {
      globalThis.location = savedLoc;
      globalThis.history = savedHist;
      globalThis.fetch = savedFetch2;
      globalThis.setInterval = savedInterval2;
    }
  }

  // F1 local-clock expiry + F6 on Overview and Pull requests (no extra API request on tick).
  let fakeNow = Date.now();
  const realDateNow = Date.now;
  const realPerfNow = performance.now.bind(performance);
  // A whole-millisecond start: a fractional one makes exact minute boundaries round below them.
  let monoNow = Math.floor(realPerfNow());
  let prFetchCount = 0;
  let queuedInResponse = true;
  let customAgeS = 200;
  let customOffsetS = 0;
  let customPartial = false;
  Date.now = () => fakeNow;
  performance.now = () => monoNow;
  try {
    globalThis.fetch = async (url) => {
      if (url === '/api/fleet/workers/v1') return fleetWorkersResponse();
      if (String(url).includes('/api/git/pull-requests')) {
        prFetchCount += 1;
        const observedAt = new Date(fakeNow - (customAgeS + customOffsetS) * 1000).toISOString();
        const repos = [
          {
            name: 'machinery',
            private: false,
            status: 'ok',
            open_total: 1,
            pull_requests: [{number: 42, url: 'https://github.com/learn-ukrainian/machinery/pull/42', ci: 'success', review: 'success', queue: queuedInResponse ? {position: 1, state: 'queued'} : null, task_reference: 't1'}],
          },
          ...(customPartial ? [{name: 'infra-private', status: 'unknown', reason: 'not_readable', open_total: null, pull_requests: []}] : []),
        ];
        const headers = {'X-Snapshot-Age-S': String(customAgeS), 'X-Snapshot-Stale-After-S': '210', 'X-Snapshot-State': customAgeS > 210 || customPartial ? 'stale' : 'fresh'};
        return {ok: true, status: 200, headers: {get: name => headers[name] ?? null}, text: async () => JSON.stringify({status: 'ok', observed_at: observedAt, repositories: repos})};
      }
      return {ok: true, status: 200, headers: {get: () => null}, text: async () => JSON.stringify({
        status: 'ok', heartbeat: true, alerts: [], providers: [],
        tasks: [{task_id: 't1', agent: 'codex', model: 'gpt-6.2-sol', age_s: 10, delivery_pr: '#42'}],
        deliveries: {queued: 0}, jobs: {queued: 0}, store: {reachable: true},
      })};
    };

    const fleetClock = new Function('Machinery', fleetBody + '\nreturn {runner, PANELS};')(M);
    await fleetClock.runner.refreshAll();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(prFetchCount, 1);
    assert.match(document.getElementById('workers-content').innerHTML, /CI green/);
    fakeNow += 11000;
    const workersPanel = fleetClock.PANELS.find(p => p.id === 'workers');
    workersPanel.onTick();
    assert.equal(prFetchCount, 1, 'F1: a wall-clock step makes no API request');
    assert.match(document.getElementById('workers-content').innerHTML, /CI green/, 'F1: a wall-clock step does not expire the snapshot');
    monoNow += 11000;
    workersPanel.onTick();
    assert.equal(prFetchCount, 1, 'F1: monotonic expiry makes no API request');
    const tickedFleet = document.getElementById('workers-content').innerHTML;
    assert.doesNotMatch(tickedFleet, /CI green/, 'F1: monotonic elapsed clears CI green once 210s bound passes');
    assert.doesNotMatch(tickedFleet, /queued 1/, 'F1: monotonic elapsed clears queued 1 once 210s bound passes');
    assert.match(tickedFleet, /#42/);
    monoNow -= 20000;
    workersPanel.onTick();
    const rolledFleet = document.getElementById('workers-content').innerHTML;
    assert.doesNotMatch(rolledFleet, /CI green/, 'F1: rolling the monotonic clock back does not freshen an expired snapshot');
    assert.doesNotMatch(rolledFleet, /queued 1/);

    // F6 Home brief: monotonic expiry flips a fresh brief section to stale without a reload, and rolling back never re-freshens.
    const briefApi = new Function('Machinery', extractScript('index.html', '\nstartBrief();') + '\nreturn {briefSectionState, renderProblems};')(M);
    const briefRead = {receivedAt: fakeNow, receivedMono: monoNow};
    const freshBrief = {
      machinery: {alerts: {source: 'alerts', state: 'fresh', age_s: 5, bound_s: 60, firing: 0, heartbeat: true, public_site_measured: true, items: []},
        failures: {source: 'telemetry', state: 'fresh', age_s: 5, bound_s: 60, failed_work: 0}},
      blocked: {source: 'coordinators,pull_requests', state: 'fresh', age_s: 55, bound_s: 60, reason: null, items: [], total: 0, private_count: 0,
        sources: {coordinators: {source: 'coordinators', state: 'fresh', age_s: 55, bound_s: 60, reason: null},
          pull_requests: {source: 'pull_requests', state: 'fresh', age_s: 10, bound_s: 210, reason: null},
          planning: {source: 'planning', state: 'fresh', age_s: 10, bound_s: 210, reason: null}}},
    };
    assert.equal(briefApi.briefSectionState(freshBrief.blocked, briefRead, fakeNow).state, 'fresh');
    assert.match(briefApi.renderProblems(freshBrief, briefRead, fakeNow).html, /Nothing you use is down/);
    monoNow += 10000;
    assert.equal(briefApi.briefSectionState(freshBrief.blocked, briefRead, fakeNow).state, 'stale');
    assert.match(briefApi.renderProblems(freshBrief, briefRead, fakeNow).html, /New numbers come in about half a minute/);
    monoNow -= 20000;
    assert.equal(briefApi.briefSectionState(freshBrief.blocked, briefRead, fakeNow).state, 'stale');

    // F6 Pull requests: 240s server age with -120s browser clock qualifies queued rows as cached.
    customAgeS = 240; customOffsetS = -120; customPartial = false;
    queuedInResponse = true;
    const prsClock = new Function('Machinery', extractScript('pull-requests.html', '\nrunner.start();') + '\nreturn {runner, PANELS};')(M);
    await prsClock.runner.refreshAll();
    assert.match(document.getElementById('prs-age').textContent, /STALE · 4 min old · bound 3 min 30 s/);
    const prExpiredHtml = document.getElementById('prs-content').innerHTML;
    assert.match(prExpiredHtml, /PR snapshot is expired; showing cached observations/);
    assert.match(prExpiredHtml, /position 1 · queued \(cached\)/);
    assert.match(document.getElementById('chips').innerHTML, /stale/);

    // F6 Coverage separation: 30s snapshot with +240s clock offset and unreadable sibling still shows readable rows as non-expired.
    customAgeS = 30; customOffsetS = 240; customPartial = true;
    await prsClock.runner.refreshAll();
    assert.doesNotMatch(document.getElementById('prs-content').innerHTML, /snapshot is expired/);
    assert.match(document.getElementById('prs-content').innerHTML, /<td class="ok">position 1 · queued<\/td>/);

    // A non-finite tick repaints a fresh PR body to age unknown.
    customAgeS = 30; customOffsetS = 0; queuedInResponse = false; customPartial = false;
    await prsClock.runner.refreshAll();
    prsClock.PANELS[0].onTick(prsClock.PANELS[0], prsClock.runner.latest, () => {}, Number.NaN);
    assert.equal(prsClock.runner.latest.prsStatus, 'unknown');
    assert.match(document.getElementById('prs-content').innerHTML, /Snapshot age unknown/);

    // Missing and empty X-Snapshot-Age-S stay unknown. A skewed observed_at must not expire or freshen them.
    for (const ageHeader of [null, '']) {
      globalThis.fetch = async () => ({
        ok: true,
        status: 200,
        headers: {get: name => {
          if (name === 'X-Snapshot-Age-S') return ageHeader;
          return {'X-Snapshot-Stale-After-S': '210', 'X-Snapshot-State': 'stale'}[name] ?? null;
        }},
        text: async () => JSON.stringify({
          status: 'ok',
          observed_at: new Date(fakeNow + 90000).toISOString(),
          repositories: [{name: 'machinery', status: 'ok', open_total: 0, pull_requests: []}],
        }),
      });
      const reading = await M.fetchJson('/api/git/pull-requests');
      const state = M.prSnapshotState(reading, fakeNow);
      assert.equal(state.status, 'unknown', `header ${JSON.stringify(ageHeader)}`);
      assert.equal(state.expired, false);
      assert.equal(M.panelAgeSeconds(reading, fakeNow), null);
      assert.match(M.headingAge([reading], false, fakeNow, undefined, fakeNow).text, /freshness unknown · source age unknown/);
      assert.doesNotMatch(M.headingAge([reading], false, fakeNow, undefined, fakeNow).text, /< 1 min old/);
      const prHtml = new Function('Machinery', extractScript('pull-requests.html', '\nrunner.start();') + '\nreturn renderPrs;')(M)(reading.data, state.status);
      assert.match(prHtml, /Snapshot age unknown/);
      assert.doesNotMatch(prHtml, /cached/);
    }

    // F8: status: ok with every repository unknown and X-Snapshot-State: unavailable renders unknown counts (never cached zeros) while retaining repo failures.
    const f8Reading = {
      url: '/api/git/pull-requests', age: null, bound: 210, state: 'unavailable', receivedAt: fakeNow,
      data: {status: 'ok', observed_at: new Date(fakeNow).toISOString(), repositories: [
        {name: 'machinery', status: 'unknown', reason: 'github_unavailable', open_total: null, pull_requests: []},
        {name: 'learn-ukrainian', status: 'unknown', reason: 'github_timeout', open_total: null, pull_requests: []},
      ]},
    };
    const f8State = M.prSnapshotState(f8Reading, fakeNow);
    assert.deepEqual(f8State, {status: 'unavailable', expired: false, unavailable: true});
    assert.match(M.headingAge([f8Reading], false, fakeNow, undefined, fakeNow).text, /unavailable/);
    assert.match(M.prChips(f8Reading.data, '/pull-requests', f8State.status).join(''), /\?.*PRs unknown/);
    assert.doesNotMatch(M.prChips(f8Reading.data, '/pull-requests', f8State.status).join(''), /cached/);
    const prF8 = new Function('Machinery', extractScript('pull-requests.html', '\nrunner.start();') + '\nreturn renderPrs;')(M)(f8Reading.data, f8State.status);
    assert.match(prF8, /All repositories are unavailable/);
    assert.match(prF8, /github timeout/);
    assert.doesNotMatch(prF8, /cached/);

    // Unavailable snapshot state keeps a retained ok row from showing a numeric zero.
    const retained = {
      url: '/api/git/pull-requests', state: 'unavailable', receivedAt: fakeNow,
      data: {status: 'ok', repositories: [{name: 'machinery', status: 'ok', open_total: 0, pull_requests: [{number: 9, queue: {position: 1, state: 'queued'}}]}]},
    };
    const retainedPr = new Function('Machinery', extractScript('pull-requests.html', '\nrunner.start();') + '\nreturn renderPrs;')(M)(retained.data, 'unavailable');
    assert.match(retainedPr, /snapshot unavailable/);
    assert.doesNotMatch(retainedPr, /0 open|position 1/);

    // A known age with a missing, empty, or zero bound is freshness unknown, not age unknown.
    for (const boundHeader of [null, '', '0']) {
      const reading = {
        url: '/api/git/pull-requests', ageHeader: '30', boundHeader, state: 'fresh', receivedAt: fakeNow,
        data: {status: 'ok', repositories: [{name: 'machinery', status: 'ok', open_total: 0, pull_requests: []}]},
      };
      const state = M.prSnapshotState(reading, fakeNow);
      assert.equal(state.status, 'unbounded', `bound ${JSON.stringify(boundHeader)}`);
      assert.match(M.headingAge([reading], false, fakeNow, undefined, fakeNow).text, /freshness unknown · < 1 min old · bound unknown/);
      const prHtml = new Function('Machinery', extractScript('pull-requests.html', '\nrunner.start();') + '\nreturn renderPrs;')(M)(reading.data, state.status);
      assert.match(prHtml, /Freshness unknown/);
      assert.doesNotMatch(prHtml, /Snapshot age unknown/);
      assert.match(M.prChips(reading.data, '/pull-requests', state.status).join(''), /freshness unknown/);
      assert.doesNotMatch(M.prChips(reading.data, '/pull-requests', state.status).join(''), /age unknown/);
    }

    // A monotonic clock that returns a non-finite stamp stays unknown. It is not treated as a missing clock.
    const finitePerf = performance.now;
    performance.now = () => Number.NaN;
    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      headers: {get: name => name === 'X-Snapshot-Age-S' ? '0' : (name === 'X-Snapshot-Stale-After-S' ? '10' : 'fresh')},
      text: async () => JSON.stringify({status: 'ok', repositories: [{name: 'machinery', status: 'ok', open_total: 0, pull_requests: []}]}),
    });
    const badStamp = await M.fetchJson('/api/git/pull-requests');
    performance.now = finitePerf;
    assert.equal(Number.isNaN(badStamp.receivedMono), true);
    assert.equal(M.panelAgeSeconds(badStamp, fakeNow), null);
    assert.equal(M.prSnapshotState(badStamp, fakeNow).status, 'unknown');

    // Model statistics stamps the age when the response arrives, then keeps the sentence moving.
    const savedInterval = globalThis.setInterval;
    const clocks = [];
    globalThis.setInterval = (fn) => { clocks.push(fn); return clocks.length; };
    try {
      const statsScript = extractScript('model-stats.html', '\n$("window").addEventListener');
      const stats = new Function('Machinery', statsScript + '\nreturn {load};')(M);
      const wallBefore = fakeNow;
      const monoBefore = monoNow;
      globalThis.fetch = async (url) => {
        const page = String(url).includes('view=page');
        if (page) { fakeNow += 5000; monoNow += 5000; }
        return {
          ok: true,
          status: 200,
          headers: {get: name => page && name === 'X-Snapshot-Age-S' ? '0.000' : null},
          json: async () => page
            ? {status: 'ok', records: 3, window: {since: '2026-01-01T00:00:00Z', name: '24h', until: '2026-01-02T00:00:00Z'}, models: [], review_levels: [], charts: {}, authors: [], author_risks: [], allowance: []}
            : {status: 'ok', models: []},
        };
      };
      let statsError = null;
      try { await stats.load(); } catch (err) { statsError = err; }
      assert.match(document.getElementById('age').textContent, /snapshot is < 1 min old/, statsError && statsError.stack);
      assert.ok(fakeNow > wallBefore && monoNow > monoBefore);
      monoNow += 240000;
      assert.equal(clocks.length > 0, true);
      clocks[clocks.length - 1]();
      assert.match(document.getElementById('age').textContent, /snapshot is 4 min old/);
      // A window change that has not returned keeps the displayed snapshot's age moving.
      let releaseSecond;
      const secondGate = new Promise(resolve => { releaseSecond = resolve; });
      const shown = clocks[clocks.length - 1];
      globalThis.fetch = async (url) => {
        const page = String(url).includes('view=page');
        if (page) await secondGate;
        return {
          ok: true,
          status: 200,
          headers: {get: name => page && name === 'X-Snapshot-Age-S' ? '0.000' : null},
          json: async () => page
            ? {status: 'ok', records: 4, window: {since: '2026-01-01T00:00:00Z', name: '24h', until: '2026-01-02T00:00:00Z'}, models: [], review_levels: [], charts: {}, authors: [], author_risks: [], allowance: []}
            : {status: 'ok', models: []},
        };
      };
      const second = stats.load();
      monoNow += 300000;
      shown();
      assert.match(document.getElementById('age').textContent, /snapshot is 9 min old/);
      releaseSecond();
      try { await second; } catch { /* the page render is outside this age check */ }
      assert.match(document.getElementById('age').textContent, /snapshot is < 1 min old/);
    } finally {
      globalThis.setInterval = savedInterval;
    }
  } finally {
    Date.now = realDateNow;
    performance.now = realPerfNow;
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    ran = subprocess.run(
        ["node", "-e", node_script, str(dashboards / "machinery.js")],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert ran.returncode == 0, ran.stderr


def test_overview_pr_wording_uses_plain_age_without_observed_or_cached_jargon():
    """Defect class: Overview PR chip and merge-queue summary alternate between 'observed (cached)' jargon and unaged counts instead of plain wording like '16 open PRs, 0 queued (2 min old)'."""
    import subprocess

    from lu_machinery.common.repo_root import machinery_path

    dashboards = machinery_path("api/dashboards")
    node_script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require(process.argv[1]);
const html = fs.readFileSync(path.join(path.dirname(process.argv[1]), 'index.html'), 'utf8');
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('</script>'));
const body = inline.slice(0, inline.indexOf('\nstartBrief();'));
const {renderNewSinceYesterday} = new Function('Machinery', body + '\nreturn {renderNewSinceYesterday};')(M);

const sixteenPrs = {
  status: 'ok',
  repositories: [
    {
      name: 'machinery',
      status: 'ok',
      open_total: 16,
      pull_requests: Array.from({length: 16}, (_, i) => ({number: i + 1, ci: 'success', review: 'success', queue: null})),
    },
  ],
};

// Fresh 2-minute-old reading renders the exact plain wording for both chip and new-since-yesterday card.
const freshChip = M.prChips(sixteenPrs, '/pull-requests', 'fresh', 125).join('');
assert.match(freshChip, /<b>16<\/b> open PRs, 0 queued \(2 min old\)/);
assert.doesNotMatch(freshChip, /observed|cached/);
const nowMs = Date.parse('2026-12-30T14:00:00Z');
const freshNew = renderNewSinceYesterday({
  new_since_yesterday: {
    source: 'page_history,journal', state: 'fresh', age_s: 125, bound_s: 5400, total: 1,
    sources: {pages: {state: 'fresh', age_s: 125, bound_s: 5400}, journal: {state: 'fresh', age_s: 125, bound_s: 5400}},
    items: [{kind: 'page', title: 'Lesson 1', what_changed: 'Added audio', version: '1.1', at: '2026-12-30T13:00:00Z', url: 'https://learn-ukrainian.github.io/a1/lesson-01/'}],
  },
  unread_lessons: {state: 'fresh', age_s: 125, bound_s: 5400, total: 0, url: '/pages'},
}, null, nowMs);
assert.equal(freshNew.heading, 'New since yesterday: 1');
assert.doesNotMatch(freshNew.html, /observed|cached/);

// Stale reading uses plain reader-clock old-reading wording, never 'observed', 'cached', or 'stale'.
const staleChip = M.prChips(sixteenPrs, '/pull-requests', 'expired', 441).join('');
assert.match(staleChip, /<b>16<\/b> open PRs, 0 queued \(7 min old, stale\)/);
assert.doesNotMatch(staleChip, /observed|cached/);
const staleNew = renderNewSinceYesterday({
  new_since_yesterday: {
    source: 'page_history,journal', state: 'stale', age_s: 441, bound_s: 300, total: 1,
    sources: {pages: {state: 'stale', age_s: 441, bound_s: 300, observed_at: '2026-12-30T13:52:00Z'}, journal: {state: 'fresh', age_s: 10, bound_s: 300}},
    items: [{kind: 'page', title: 'Lesson 1', what_changed: 'Added audio', version: '1.1', at: '2026-12-30T13:00:00Z', url: 'https://learn-ukrainian.github.io/a1/lesson-01/'}],
  },
  unread_lessons: {state: 'fresh', age_s: 10, bound_s: 5400, total: 0, url: '/pages'},
}, null, nowMs);
assert.match(staleNew.html, /Counted .*New numbers come in about half a minute/);
assert.doesNotMatch(staleNew.html, /observed|cached|snapshot is expired|stale/i);

// A healthy collector cannot establish zero after the Monitor configuration removed its rows.
const unreadable = {status: 'ok', repositories: [], coverage_partial: true,
  monitor: {status: 'configuration_error', reason: 'invalid_monitor_accent'}};
assert.match(M.prChips(unreadable, '/pull-requests', 'fresh', 0).join(''), /PRs unknown/);
const partial = {...sixteenPrs, coverage_partial: true};
assert.match(M.prChips(partial, '/pull-requests', 'fresh', 125).join(''), /coverage incomplete/);
"""
    ran = subprocess.run(
        ["node", "-e", node_script, str(dashboards / "machinery.js")],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert ran.returncode == 0, ran.stderr


def test_overview_coordinators_put_attention_first_and_escape_status_text():
    """Defect class (#3853): Brief keeps folded Coordinators instead of a one-line link to /fleet#owners, or Fleet Owners hides missing/silent seats or injects HTML."""
    import subprocess

    from lu_machinery.common.repo_root import machinery_path

    dashboards = machinery_path("api/dashboards")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const M = require(process.argv[1]);
const indexPage = fs.readFileSync(process.argv[2], 'utf8');
assert.match(indexPage, /id="home-problems"/);
assert.doesNotMatch(indexPage, /id="coordinators-content"/);
const idxInline = indexPage.split('<script>')[1].split('</script>')[0];
const idxFns = idxInline.slice(0, idxInline.indexOf('\nstartBrief();'));
const {renderProblems, renderRuns} = new Function('Machinery', idxFns + '\nreturn {renderProblems, renderRuns};')(M);
const probOut = renderProblems({
  machinery: {alerts: {state: 'fresh', age_s: 5, bound_s: 60, firing: 0, heartbeat: true, items: []},
    failures: {state: 'fresh', age_s: 5, bound_s: 60, failed_work: 0}},
  blocked: {sources: {coordinators: {state: 'fresh', age_s: 5, bound_s: 60}, pull_requests: {state: 'fresh', age_s: 5, bound_s: 60}, planning: {state: 'fresh', age_s: 5, bound_s: 60}},
    items: [{kind: 'coordinator', title: 'Our films', detail: 'ended without a successor', who: 'CTO / launcher'}]},
});
assert.match(probOut.html, /1 small problem waits/);
assert.match(probOut.html, /href="\/telemetry#errors"/);
const nowMs = Date.parse('2026-12-30T10:00:00Z');
const runsOut = renderRuns({
  running: {state: 'fresh', age_s: 5, bound_s: 60, total: 0, items: []},
  blocked: {sources: {coordinators: {state: 'fresh', age_s: 5, bound_s: 60, planned_starts: [{name: 'A1 lessons', at: '2026-12-30T09:02:00Z'}]}}},
}, null, nowMs);
assert.match(runsOut.html, /A1 lessons starts today, \d\d:\d\d/);

const fleetPage = fs.readFileSync(process.argv[3], 'utf8');
assert.match(fleetPage, /id="owners-content"/);
assert.match(fleetPage, /\/api\/session-streams\/v1\/coordinators/);
const fleetInline = fleetPage.split('<script src="/machinery.js"></script>')[1].split('<script>')[1].split('</script>')[0];
const fleetFns = fleetInline.slice(0, fleetInline.indexOf('\nconst runner ='));
const renderOwners = new Function('Machinery', fleetFns + '\nreturn renderOwners;')(M);
const markup = renderOwners({registry_available: true, coordinators: [
  {id: 'epic:1', name: 'Active stream', owner_state: 'works', state: 'running', need: '<img src=x>',
   workers: [{agent: 'codex', state: 'running'}],
   goal: {title: 'Launch', ticket: 'example/project#1', url: 'https://github.com/example/project/issues/1'}},
  {id: 'epic:2', name: 'Resting stream', owner_state: 'resting', resting: true, state: 'missing', roster_state: 'resting',
   pull_requests_complete: false, pull_requests: [{name: 'PR #8', url: 'javascript:alert(1)'}]},
  {id: 'epic:3', name: 'Missing stream', owner_state: 'ended_without_successor', state: 'missing',
   attention: true, attention_reason: 'ended_without_successor', report_state: 'none'},
]});
// Worker and PR disclosures are inside the active table. The resting group follows it.
const visible = markup.slice(0, markup.indexOf('</table>'));
const resting = markup.slice(markup.indexOf('</table>'));
assert.ok(visible.indexOf('Missing stream') < visible.indexOf('Active stream'));
assert.match(visible, /Needs attention/);
assert.match(visible, /class="owner-state is-ended_without_successor bad".*Ended without a successor/);
assert.match(visible, /&lt;img src=x&gt;/);
assert.match(visible, /href="https:\/\/github\.com\/example\/project\/issues\/1"/);
assert.doesNotMatch(visible, /Resting stream/);
assert.match(resting, /Resting stream/);
assert.doesNotMatch(markup, /<img|javascript:/);
assert.match(renderOwners({registry_available: false, coordinators: []}), /unavailable/i);
"""
    ran = subprocess.run(
        ["node", "-e", script, str(dashboards / "machinery.js"), str(dashboards / "index.html"), str(dashboards / "fleet.html")],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert ran.returncode == 0, ran.stderr

# /api index (#3017). Retired stubs that answer 410 (#3062 removes them); they stay in OpenAPI only as deprecated.
RETIRED_STUBS = {
    ("POST", "/api/comms/cleanup"),
    ("POST", "/api/comms/acknowledge/{message_id}"),
    ("POST", "/api/comms/channels/{name}/post"),
}


def _index_client(tmp_path: Path, product=None):
    """A test client for a fresh app; ``main`` is imported per test, as elsewhere in this file."""
    from fastapi.testclient import TestClient

    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    return TestClient(create_app(fixture_context(tmp_path), product=EMPTY if product is None else product))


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
    client = _index_client(tmp_path)
    response = client.get("/api", follow_redirects=False)

    assert response.status_code == 200
    index = response.json()
    assert index["schema_version"] == "api-index.v1"
    listed = _listed(index)
    assert listed == _active(client.get("/openapi.json").json())
    assert len(listed) > 50  # two empty lists would be equal too; removing an address is no fault
    assert ("GET", "/api/git/pull-requests") in listed
    assert not listed & RETIRED_STUBS
    assert all(route["summary"] for group in index["groups"] for route in group["routes"])


def test_every_machinery_route_has_a_named_purpose_group(tmp_path: Path) -> None:
    """Defect class: a new machinery route prefix falls into the product catch-all, or a group names a dead prefix."""
    index = _index_client(tmp_path).get("/api").json()

    names = [group["name"] for group in index["groups"]]
    assert PRODUCT_GROUP not in names
    assert names == [name for name, _, _ in GROUPS]
    served_segments = {path.removeprefix("/api").lstrip("/").split("/")[0] for _, path in _listed(index)}
    named_segments = [segment for _, _, segments in GROUPS for segment in segments]
    assert sorted(named_segments) == sorted(served_segments)


def test_product_routes_join_the_index_of_the_app_that_serves_them(tmp_path: Path) -> None:
    """Defect class: the index is a fixed list that misses routes the product adds to the live app."""
    from lu_machinery.api.product_contribution import ProductContribution, RouterMount

    state, hramatka = APIRouter(), APIRouter()

    @state.get("/module/{track}/slug/{slug}")
    def module_state(track: str, slug: str) -> dict[str, str]:
        """One module's live state."""
        return {"track": track, "slug": slug}

    @hramatka.get("/cards")
    def cards() -> list[str]:
        """Hramatka cards."""
        return []

    product = ProductContribution(
        routers=(RouterMount(state, prefix="/api/state"), RouterMount(hramatka, prefix="/api/hramatka"))
    )
    index = _index_client(tmp_path, product).get("/api").json()

    groups = {group["name"]: group["routes"] for group in index["groups"]}
    assert {"method": "GET", "path": "/api/state/module/{track}/slug/{slug}",
            "summary": "One module's live state."} in groups["runtime"]
    assert [route["path"] for route in groups[PRODUCT_GROUP]] == ["/api/hramatka/cards"]
    assert index["groups"][-1]["name"] == PRODUCT_GROUP
    assert group_of("/api/hramatka/cards") == PRODUCT_GROUP


def test_index_never_publishes_a_docstring_line_the_opsec_scanner_flags(tmp_path: Path) -> None:
    """Defect class: the index republishes a handler docstring that names a transcript file or host path."""
    from lu_machinery.api import opsec_scan
    from lu_machinery.api.product_contribution import ProductContribution, RouterMount

    router = APIRouter()

    @router.get("/build-stats")
    def build_stats() -> dict[str, str]:
        """Totals read from build-stats.jsonl in the build directory."""
        return {}

    index = _index_client(tmp_path, ProductContribution(routers=(RouterMount(router, prefix="/api/builds"),))).get(
        "/api").json()

    product_routes = next(group["routes"] for group in index["groups"] if group["name"] == PRODUCT_GROUP)
    assert product_routes == [{"method": "GET", "path": "/api/builds/build-stats", "summary": "Build Stats"}]
    assert opsec_scan.scan_body(index, operation="GET /api") == []


def test_owner_page_reads_stay_warm_without_waking_analytics():
    """The first visit after a quiet night must not depend on a previous visitor to these four pages."""
    from lu_machinery.api import snapshot_collector, snapshot_store

    dashboards = Path(snapshot_store.__file__).parent / "dashboards"
    # Coordinator detail appends an id at runtime. All other stored URLs are literals.
    targets = {"/api/session-streams/v1/coordinators/cto"}
    for file in ("index.html", "fleet.html", "projects.html", "subscriptions.html", "machinery.js"):
        source = (dashboards / file).read_text(encoding="utf-8")
        source = re.sub(r"const DEFAULT_OPTIONAL = .*", "", source)  # Optional URL policy is not a request.
        targets.update(re.findall(r"""["'`](/api/[^"'`$ ]+)["'`]""", source))
    reads = set()
    for url in targets:
        path, _, query = url.partition("?")
        request = Request({"type": "http", "path": path, "query_string": query.encode(), "headers": []})
        if matched := snapshot_store.resolve_request_snapshot(request):
            reads.add(matched[0].key)
    assert reads <= snapshot_collector.OWNER_PAGE_READS
    assert "monitor:brief:v1" in reads
    assert not any(snapshot_collector._event_window(key) or snapshot_collector._model_window(key) for key in reads)

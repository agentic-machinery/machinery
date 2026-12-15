"""Milestone completion and private text exclusion at the HTTP boundary."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import git_hygiene_router, state_helpers
from lu_machinery.api import milestones_router as milestones
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.common import git_credentials, github_client
from lu_machinery.github_rest_cache import (
    GitHubRestCache,
    GitHubRestError,
    GitHubRestRateLimited,
    GitHubRestTimeout,
    RestResult,
)
from lu_machinery.orchestration.fleet_repos import FleetRepo


def _observed_now() -> str:
    """A PR reading taken now: public evidence is fresh only by its own observation time."""
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def test_monitor_projects_are_listed_before_any_milestone_read(tmp_path, monkeypatch):
    """A missing source or hidden repository must not erase the public catalog or expose hidden goals."""
    from lu_machinery.orchestration import fleet_repos

    registry = tmp_path / "fleet.yaml"
    registry.write_text("""
repos:
  sample-internal-key:
    default: true
    role: public-labs
    local_name: Previous name
    github: fixture/visible
    monitor: {key: nv, name: North View, accent: "#345abc", sources: [milestones]}
  hidden-internal-key:
    role: public-labs
    local_name: Hidden project
    github: fixture/hidden
    monitor: {visible: false}
""", encoding="utf-8")
    monkeypatch.setattr(fleet_repos, "_CONFIG_PATH", registry)
    raw: dict = {"status": "pending", "repositories": [], "history": {"repositories": []}}
    monkeypatch.setattr(milestones, "stored_milestones", lambda _: raw)
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(milestones.router, prefix="/api/milestones")
    client = TestClient(app)
    url = "/api/milestones?view=monitor"
    pending = client.get(url).json()
    assert pending["status"] == "pending"
    assert pending["monitor"]["projects"] == [
        {"key": "nv", "name": "North View", "accent": "#345abc", "sources": ["milestones"]},
    ]
    assert pending["repositories"][0]["status"] == "unknown"
    assert pending["repositories"][0]["monitor_key"] == "nv"
    assert client.get("/api/milestones").json() == raw

    visible = {"key": "sample-internal-key", "repository": "fixture/visible", "name": "Previous name",
               "private": False, "status": "ok", "milestones": []}
    hidden = {"key": "hidden-internal-key", "repository": "fixture/hidden", "name": "Hidden project",
              "private": False, "status": "ok", "milestones": [{"title": "Secret fixture milestone"}]}
    raw.update(status="ok", age_seconds=0, stale=False, repositories=[hidden, visible],
               history={"repositories": [visible, hidden]})
    response = client.get(url)
    data = response.json()
    assert response.headers["x-snapshot-state"] == "fresh"
    assert data["repositories"] == [
        {**visible, "key": "nv", "name": "North View", "monitor_key": "nv", "project_key": "nv"},
    ]
    assert data["history"]["repositories"] == data["repositories"]
    for text in ("Previous name", "Hidden project", "hidden-internal-key", "Secret fixture milestone",
                 "sample-internal-key"):
        assert text not in response.text
    assert client.get("/api/milestones").json() == raw


@pytest.mark.parametrize("active", ["learn-ukrainian/machinery", "agentic-machinery/machinery"])
def test_machinery_page_renders_the_active_changelog_repository(tmp_path, monkeypatch, active):
    """Defect class: the dashboard links to the baked repository after a selector flip."""
    from lu_machinery.api import main
    from lu_machinery.api.product_contribution import ProductContribution

    root = tmp_path / "dashboards"
    root.mkdir()
    shutil.copyfile(Path(main.__file__).with_name("dashboards") / "index.html", root / "index.html")
    monkeypatch.setattr(
        git_credentials, "load_selector",
        lambda **_kwargs: git_credentials.SelectorState({"machinery": active}, "d" * 64),
    )
    app = main.create_app(fixture_context(tmp_path), product=ProductContribution())
    response = TestClient(app).get("/machinery")
    assert response.status_code == 200
    assert f'data-repository="{active}"' in response.text


@pytest.mark.parametrize("public_slug", ["fixture/public", "new-owner/public"])
def test_milestone_percent_and_private_counts_only(tmp_path, monkeypatch, public_slug):
    """Milestone lookups and issue links follow the selector while private details stay withheld."""
    repos = {
        "public": FleetRepo(
            "public", "fixture/public", "public", "public-content", True,
            alternate_github="new-owner/public", repository_id=42, visibility="public",
        ),
        "private": FleetRepo("private", "fixture/private", "private", "private-infra"),
    }
    monkeypatch.setattr(
        git_credentials, "load_selector",
        lambda **_kwargs: git_credentials.SelectorState({"public": public_slug}, "d" * 64),
    )
    calls = []
    milestone = {
        "number": 1, "state": "open", "title": "Ship <progress>", "description": "First line\nSecond line",
        "due_on": "2030-01-01T00:00:00Z", "open_issues": 2, "closed_issues": 6,
    }

    def transport(method, path, headers, body, timeout):
        assert method == "GET"
        calls.append((path, headers.get("If-None-Match")))
        if headers.get("If-None-Match") == '"fixture"':
            return github_client.Response(304, {}, b"")
        if "/milestones?" in path:
            row = {**milestone}
            if "fixture/private/" in path:
                row.update(title="private-title", description="private-description", html_url="private-link")
            body = [row]
        elif "state=closed" in path:
            body = []
        else:
            assert "fixture/private" not in path
            body = [
                {"number": number, "state": "open", "title": f"Work {number}", "milestone": {"number": 1},
                 "html_url": "javascript:untrusted", "labels": [{"name": "bug"}]}
                for number in (7, 8)
            ]
            # GitHub's issues collection also returns pull requests.
            body.append({**body[0], "number": 9, "pull_request": {}})
        return github_client.Response(200, {"etag": '"fixture"'}, json.dumps(body).encode())

    cache = GitHubRestCache(
        github_client.GitHubClient(
            cache_dir=tmp_path / "github",
            env={"GH_CONFIG_DIR": str(tmp_path)},
            transport=transport,
        )
    )
    monkeypatch.setattr(milestones, "shared_cache", lambda: cache)
    monkeypatch.setattr(milestones, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(milestones, "schedule_cache_refresh",
                        lambda key, ttl, compute: state_helpers.cache_set(key, compute()))
    app = FastAPI()
    ctx = fixture_context(tmp_path)
    app.state.ctx = ctx
    pr_key = state_helpers.ctx_scoped_ttl_key(ctx, "git", "pull-requests", (ctx.roots.batch_state_dir / "tasks").resolve())
    state_helpers.cache_set(pr_key, {
        "status": "ok", "observed_at": _observed_now(),
        "repositories": [
            {"key": "public", "status": "ok", "private": False, "repository": public_slug},
            {"key": "private", "status": "ok", "private": True, "repository": "fixture/private"},
        ],
    })
    app.include_router(milestones.router, prefix="/api/milestones")
    with TestClient(app) as client:
        assert client.get("/api/milestones").json()["status"] == "pending"
        response = client.get("/api/milestones")
        data = response.json()
        assert response.status_code == 200
        assert data["status"] == "ok"
        assert data["refresh_seconds"] == 300
        assert float(response.headers["X-Snapshot-Age-S"]) >= 0
        public, private = data["repositories"]
        assert public["repository"] == public_slug
        item = public["milestones"][0]
        assert (item["open_issues"], item["closed_issues"], item["percent_complete"]) == (2, 6, 75.0)
        assert item["description_first_line"] == "First line"
        assert item["due_on"] == "2030-01-01T00:00:00Z"
        assert [issue["number"] for issue in item["issues"]] == [7, 8]
        assert item["issues"][0] == {"number": 7, "title": "Work 7", "labels": ["bug"],
                                     "url": f"https://github.com/{public_slug}/issues/7"}
        assert private["milestones"] == [{
            "number": None, "title": None, "description_first_line": None, "due_on": None,
            "open_issues": 2, "closed_issues": 6, "percent_complete": 75.0, "issues_status": "withheld", "issues": [],
        }]
        assert private["repository"] is None
        assert private["name"] is None
        assert "private-title" not in response.text
        assert "private-description" not in response.text
        assert "private-link" not in response.text
        # Two milestone lists + one public open-issues list + two closed-issues history lists (one per repo).
        assert len(calls) == 5
        assert {path.split("?", 1)[0] for path, _ in calls} == {
            f"repos/{public_slug}/milestones",
            f"repos/{public_slug}/issues",
            "repos/fixture/private/milestones",
            "repos/fixture/private/issues",
        }
        assert data["history"]["status"] == "ok"
        assert data["history"]["refresh_seconds"] == 3600
        warm = client.get("/api/milestones").json()["repositories"]
        for original, refreshed in zip(data["repositories"], warm, strict=True):
            assert original["age_seconds"] >= 0
            assert refreshed.pop("age_seconds") >= 0
            assert refreshed == {key: value for key, value in original.items() if key != "age_seconds"}
        assert len(calls) == 5  # Warm page polls never reach GitHub.

    # The same representative artifact proves validators are reused on the next collection.
    assert milestones.collect_milestones(confirmed=frozenset({("public", public_slug)}))["status"] == "ok"
    assert len(calls) == 8
    assert all(etag == '"fixture"' for _, etag in calls[5:])



def _run_projects_node(body: str) -> str:
    dashboards = Path(milestones.__file__).with_name("dashboards")
    page = dashboards.joinpath("projects.html").read_text()
    marker = '<script src="/machinery.js"></script>'
    after = page.split(marker, 1)[1]
    script = after.split("<script>", 1)[1].split("const PANELS = [", 1)[0]
    code = (
        'const assert = require("node:assert/strict");\n'
        'global.document = {querySelectorAll: () => [], querySelector: () => null, getElementById: () => null};\n'
        f'global.Machinery = require({json.dumps(str(dashboards / "machinery.js"))});\n'
        + script
        + "\n"
        + body
    )
    return subprocess.run(
        ["node", "-e", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout


def test_history_interruptions_are_typed_without_changing_current_milestones(tmp_path, monkeypatch) -> None:
    """Defect class: upstream history failures lose their reasons or appear as empty current milestones."""
    scenarios = {
        "covered": (RestResult(200, [], None, None, False), None),
        "held": (GitHubRestRateLimited(None, "fixture"), "github_rate_limited"),
        "auth": (GitHubRestError("internal detail", status=401), "github_authentication_failed"),
        "missing": (RestResult(404, None, None, None, False), "github_not_found"),
        "timeout": (GitHubRestTimeout(5), "github_timeout"),
        "invalid": (None, "invalid_history_source"),
        "page-cap": (RestResult(200, [], None, "repos/fixture/page-cap/issues?page=2", False), "history_page_limit"),
        "stale": (RestResult(200, [], None, None, False, stale=True), "github_stale_snapshot"),
    }
    repos = {
        key: FleetRepo(key, f"fixture/{key}", key, "private" if key == "missing" else "public-sibling")
        for key in scenarios
    }
    confirmed = frozenset((key, f"fixture/{key}") for key in scenarios if key != "missing")
    invalid_json_cache = GitHubRestCache(github_client.GitHubClient(
        cache_dir=tmp_path / "github", env={"GH_CONFIG_DIR": str(tmp_path)},
        transport=lambda *_args: github_client.Response(200, {}, b"{invalid history"),
    ))

    class FixtureCache:
        def get_json(self, path, *, timeout):
            key = path.split("/")[2]
            if "state=closed" in path:
                reading = scenarios[key][0]
                if key == "invalid":
                    return invalid_json_cache.get_json(path, timeout=timeout)
                if isinstance(reading, Exception):
                    raise reading
                return reading
            rows = []
            if "/milestones?" in path:
                rows = [{"number": 1, "state": "open", "title": f"Milestone {key}",
                         "open_issues": list(scenarios).index(key) + 1, "closed_issues": 2}]
            return RestResult(200, rows, None, None, False)

    monkeypatch.setattr(milestones, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(milestones, "_confirmed", lambda ctx: confirmed)
    monkeypatch.setattr(milestones, "shared_cache", FixtureCache)
    monkeypatch.setattr(milestones, "HISTORY_MAX_PAGES", 1)
    monkeypatch.setattr(milestones, "schedule_cache_refresh", lambda key, ttl, compute: state_helpers.cache_set(key, compute()))
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(milestones.router, prefix="/api/milestones")
    client = TestClient(app)
    client.get("/api/milestones")  # The first response schedules the history snapshot.
    response = client.get("/api/milestones")
    assert response.status_code == 200
    data = response.json()
    history = data["history"]["repositories"]
    assert [(row["key"], row["reason"]) for row in history] == [(key, reason) for key, (_, reason) in scenarios.items()]
    assert [row["covered"] for row in history] == [True] + [False] * 7
    assert all(day["issues_closed"] is None and day["prs_merged"] is None for row in history[1:] for day in row["days"])
    assert [(row["status"], row["milestones"][0]["open_issues"]) for row in data["repositories"]] == [
        ("ok", number) for number in range(1, 9)
    ]
    assert data["repositories"][3]["milestones"][0]["issues_status"] == "withheld"
    assert history[3]["repository"] is None and history[3]["landed_status"] == "withheld"
    assert "internal detail" not in response.text

    fixture = "const data = " + json.dumps(data) + "; const clock = Date.parse(data.observed_at);\n"
    projects_html = _run_projects_node(
        fixture + "process.stdout.write(renderProjectsOverview(data, analyzePlanning(null), clock).html);"
    )
    assert "github rate limited" in projects_html
    assert "github authentication failed" in projects_html
    assert "github not found" in projects_html
    assert "github timeout" in projects_html
    assert data["history"]["window_start"] in projects_html and data["history"]["window_end"] in projects_html
    assert "Milestone missing" not in projects_html


def test_milestones_redirects_308_to_projects_and_fleet_hygiene_is_removed(tmp_path):
    """Defect class: removed milestones.html breaks /milestones bookmarks instead of 308-redirecting
    to /projects, trailing-slash /milestones/ redirects instead of 404, removed fleet-hygiene.html still
    serves, or /api/milestones and /api/git/cleanup disappear with the pages."""
    from dataclasses import replace

    from lu_machinery.api.main import create_app
    from lu_machinery.api.product_contribution import ProductContribution
    from lu_machinery.common.repo_root import machinery_path

    dashboards = machinery_path("api/dashboards")
    assert not (dashboards / "milestones.html").exists()
    assert not (dashboards / "fleet-hygiene.html").exists()
    assert 'href="/milestones"' not in (dashboards / "projects.html").read_text(encoding="utf-8")

    ctx = replace(fixture_context(tmp_path), roots=replace(fixture_context(tmp_path).roots, dashboards_dir=dashboards))
    app = create_app(ctx, product=ProductContribution())
    client = TestClient(app)

    r1 = client.get("/milestones", follow_redirects=False)
    assert r1.status_code == 308
    assert r1.headers["location"] == "/projects"

    r2 = client.get("/milestones?repo=machinery", follow_redirects=False)
    assert r2.status_code == 308
    assert r2.headers["location"] == "/projects?repo=machinery"

    r3 = client.get("/milestones.html", follow_redirects=False)
    assert r3.status_code == 308
    assert r3.headers["location"] == "/projects"

    r4 = client.get("/milestones.html?repo=machinery", follow_redirects=False)
    assert r4.status_code == 308
    assert r4.headers["location"] == "/projects?repo=machinery"

    assert client.get("/milestones/", follow_redirects=False).status_code == 404
    assert client.get("/fleet-hygiene", follow_redirects=False).status_code == 404
    assert client.get("/fleet-hygiene.html", follow_redirects=False).status_code == 404

    paths = set(app.openapi()["paths"])
    assert "/api/milestones" in paths
    assert "/api/git/cleanup" in paths


def test_private_repository_titles_or_numbers_do_not_leak_into_history_key(tmp_path, monkeypatch):
    """Defect class (control case for new history key): a private repository's titles, numbers, URLs, or timestamps
    leak into the /api/milestones history key under either privacy test (registry role or PR-snapshot isPrivate/error).

    Also checks Proposal C invariants: one bounded closed-issues read per repository, closed-unmerged PR exclusion,
    hourly / UTC-day-rollover refresh isolation from the 300s milestone cadence, and earned day coverage on truncation.
    """
    from datetime import UTC, datetime

    now_box = [datetime(2030, 1, 15, 10, 0, 0, tzinfo=UTC)]
    ttl_clock = [1000.0]
    monkeypatch.setattr(milestones, "_utc_now", lambda: now_box[0])
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: ttl_clock[0])

    repos = {
        "public": FleetRepo("public", "fixture/public", "learn-ukrainian", "public-monorepo", True),
        "infra-private": FleetRepo("infra-private", "fixture/secret-infra", "secret-infra", "private-infra"),
        "flipped": FleetRepo("flipped", "fixture/flipped-private", "flipped-private", "public-content"),
        "errored-privacy": FleetRepo("errored-privacy", "fixture/err-privacy", "err-privacy", "public-content"),
    }
    calls: list[str] = []
    truncate_public = [False]

    def transport(method, path, headers, body, timeout):
        assert method == "GET"
        calls.append(path)
        if "/milestones?" in path:
            return github_client.Response(200, {}, json.dumps([]).encode())
        if "state=closed" not in path:
            return github_client.Response(200, {}, json.dumps([]).encode())
        if "fixture/public/" in path:
            if truncate_public[0]:
                # Simulate hitting HISTORY_MAX_PAGES with a remaining rel="next" link.
                return github_client.Response(
                    200,
                    {"link": f'<https://api.github.com/{path}&page=2>; rel="next"'},
                    json.dumps([
                        {"number": 500, "state": "closed", "title": "Truncated issue", "closed_at": "2030-01-14T12:00:00Z"},
                    ]).encode(),
                )
            rows = [
                # Closed issue on 2030-01-14 (within last 14 completed UTC days: 2030-01-01..2030-01-14).
                {"number": 101, "state": "closed", "title": "Fix bug", "closed_at": "2030-01-14T08:00:00Z"},
                # Closed issue on 2030-01-15 (current incomplete UTC day: excluded from 14 completed days).
                {"number": 102, "state": "closed", "title": "Today issue", "closed_at": "2030-01-15T01:00:00Z"},
                # Closed-unmerged PR: must be excluded from both daily series and landed_recently.
                {"number": 201, "state": "closed", "title": "Unmerged draft", "closed_at": "2030-01-14T09:00:00Z",
                 "pull_request": {"merged_at": None}},
                # Four merged PRs: top 3 by merged_at desc should appear in landed_recently.
                {"number": 202, "state": "closed", "title": "Oldest merge", "closed_at": "2030-01-02T10:00:00Z",
                 "pull_request": {"merged_at": "2030-01-02T10:00:00Z"}},
                {"number": 203, "state": "closed", "title": "Merge two", "closed_at": "2030-01-13T11:00:00Z",
                 "pull_request": {"merged_at": "2030-01-13T11:00:00Z"}},
                {"number": 204, "state": "closed", "title": "Merge three", "closed_at": "2030-01-14T15:30:00Z",
                 "pull_request": {"merged_at": "2030-01-14T15:30:00Z"}},
                {"number": 205, "state": "closed", "title": "Latest today merge", "closed_at": "2030-01-15T09:15:00Z",
                 "pull_request": {"merged_at": "2030-01-15T09:15:00Z"}},
            ]
            return github_client.Response(200, {}, json.dumps(rows).encode())
        if "fixture/secret-infra/" in path:
            rows = [
                {"number": 98765, "state": "closed", "title": "SECRET_INFRA_ISSUE_TITLE",
                 "closed_at": "2030-01-14T14:22:33Z"},
                {"number": 98766, "state": "closed", "title": "SECRET_INFRA_PR_TITLE",
                 "closed_at": "2030-01-14T16:44:55Z",
                 "pull_request": {"merged_at": "2030-01-14T16:44:55Z"}},
            ]
            return github_client.Response(200, {}, json.dumps(rows).encode())
        if "fixture/flipped-private/" in path:
            rows = [
                {"number": 87654, "state": "closed", "title": "SECRET_FLIPPED_PR_TITLE",
                 "closed_at": "2030-01-14T17:11:22Z",
                 "pull_request": {"merged_at": "2030-01-14T17:11:22Z"}},
            ]
            return github_client.Response(200, {}, json.dumps(rows).encode())
        if "fixture/err-privacy/" in path:
            rows = [
                {"number": 76543, "state": "closed", "title": "SECRET_ERRORED_PRIVACY_TITLE",
                 "closed_at": "2030-01-14T18:33:44Z",
                 "pull_request": {"merged_at": "2030-01-14T18:33:44Z"}},
            ]
            return github_client.Response(200, {}, json.dumps(rows).encode())
        raise AssertionError(f"unexpected path: {path}")

    cache = GitHubRestCache(
        github_client.GitHubClient(
            cache_dir=tmp_path / "github",
            env={"GH_CONFIG_DIR": str(tmp_path)},
            transport=transport,
        )
    )
    monkeypatch.setattr(milestones, "shared_cache", lambda: cache)
    monkeypatch.setattr(milestones, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(milestones, "HISTORY_MAX_PAGES", 2)
    monkeypatch.setattr(
        milestones,
        "schedule_cache_refresh",
        lambda key, ttl, compute: state_helpers.cache_set(key, compute()),
    )

    ctx = fixture_context(tmp_path)
    # Seed the cached PR snapshot with GraphQL privacy findings:
    # - public: confirmed public (status=ok, private=False)
    # - infra-private: private by both role and isPrivate
    # - flipped: role starts with public-, but GitHub isPrivate=True -> must be private!
    # - errored-privacy: role starts with public-, but PR snapshot errored (status=unknown, private=None) -> must fail closed as private!
    pr_key = state_helpers.ctx_scoped_ttl_key(ctx, "git", "pull-requests", (ctx.roots.batch_state_dir / "tasks").resolve())
    state_helpers.cache_set(pr_key, {
        "status": "ok", "observed_at": _observed_now(),
        "repositories": [
            {"key": "public", "status": "ok", "private": False, "repository": "fixture/public"},
            {"key": "infra-private", "status": "ok", "private": True, "repository": "fixture/secret-infra"},
            {"key": "flipped", "status": "ok", "private": True, "repository": "fixture/flipped-private"},
            {"key": "errored-privacy", "status": "unknown", "private": None, "repository": "fixture/err-privacy"},
        ],
    })

    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(milestones.router, prefix="/api/milestones")
    with TestClient(app) as client:
        assert client.get("/api/milestones").json()["status"] == "pending"
        resp = client.get("/api/milestones")
        assert resp.status_code == 200
        payload = resp.json()
        raw_text = resp.text

        # Zero private titles, PR/issue numbers, slugs, URLs, or fine-grained timestamps may appear anywhere.
        for forbidden in (
            "SECRET_INFRA_ISSUE_TITLE",
            "SECRET_INFRA_PR_TITLE",
            "SECRET_FLIPPED_PR_TITLE",
            "SECRET_ERRORED_PRIVACY_TITLE",
            "98765", "98766", "87654", "76543",
            "fixture/secret-infra", "fixture/flipped-private", "fixture/err-privacy",
            "14:22:33", "16:44:55", "17:11:22", "18:33:44",
        ):
            assert forbidden not in raw_text, f"private detail leaked: {forbidden}"

        hist = payload["history"]
        assert hist["status"] == "ok"
        assert hist["utc_day"] == "2030-01-15"
        assert hist["window_days"] == 14
        assert (hist["window_start"], hist["window_end"]) == ("2030-01-01", "2030-01-14")
        by_key = {row["key"]: row for row in hist["repositories"]}

        # Public repo: 14 completed days, covered zeros, unmerged PR excluded, top 3 merges newest-first.
        pub = by_key["public"]
        assert pub["private"] is False
        assert pub["covered"] is True
        assert len(pub["days"]) == 14
        day14 = next(d for d in pub["days"] if d["date"] == "2030-01-14")
        day13 = next(d for d in pub["days"] if d["date"] == "2030-01-13")
        day01 = next(d for d in pub["days"] if d["date"] == "2030-01-01")
        assert day14 == {"date": "2030-01-14", "covered": True, "issues_closed": 1, "prs_merged": 1}
        assert day13 == {"date": "2030-01-13", "covered": True, "issues_closed": 0, "prs_merged": 1}
        assert day01 == {"date": "2030-01-01", "covered": True, "issues_closed": 0, "prs_merged": 0}
        assert pub["landed_status"] == "ok"
        assert [item["number"] for item in pub["landed_recently"]] == [205, 204, 203]
        assert pub["landed_recently"][0]["url"] == "https://github.com/fixture/public/pull/205"

        # All three private repos keep aggregate daily integer counts only, with landed_recently withheld.
        for priv_key, expected_issues, expected_prs in (
            ("infra-private", 1, 1),
            ("flipped", 0, 1),
            ("errored-privacy", 0, 1),
        ):
            prow = by_key[priv_key]
            assert prow["private"] is True
            assert prow["repository"] is None
            assert prow["name"] is None
            assert prow["landed_status"] == "withheld"
            assert prow["landed_recently"] == []
            pday14 = next(d for d in prow["days"] if d["date"] == "2030-01-14")
            assert pday14 == {
                "date": "2030-01-14",
                "covered": True,
                "issues_closed": expected_issues,
                "prs_merged": expected_prs,
            }

        # Refresh isolation: 300s refreshes milestones only, NEVER history.
        history_calls_before = sum(1 for p in calls if "state=closed" in p)
        assert history_calls_before == 4
        ttl_clock[0] += 301.0
        client.get("/api/milestones")
        assert sum(1 for p in calls if "state=closed" in p) == 4

        # Serve-time privacy redaction: if public flips to private in PR snapshot while history is cached,
        # public's landed_recently is redacted immediately without waiting for the hourly refresh.
        state_helpers.cache_set(pr_key, {
            "status": "ok", "observed_at": _observed_now(),
            "repositories": [
                {"key": "public", "status": "ok", "private": True, "repository": "fixture/public"},
                {"key": "infra-private", "status": "ok", "private": True, "repository": "fixture/secret-infra"},
                {"key": "flipped", "status": "ok", "private": True, "repository": "fixture/flipped-private"},
                {"key": "errored-privacy", "status": "unknown", "private": None, "repository": "fixture/err-privacy"},
            ],
        })
        flipped_resp = client.get("/api/milestones")
        assert "Latest today merge" not in flipped_resp.text
        flipped_pub = next(r for r in flipped_resp.json()["history"]["repositories"] if r["key"] == "public")
        assert flipped_pub["private"] is True
        assert flipped_pub["landed_status"] == "withheld"
        assert flipped_pub["landed_recently"] == []

        # F3: an expired PR snapshot (> 210s freshness bound) fails closed immediately at serve time
        # even when cached milestone/history payloads are still within their own TTLs.
        ttl_clock[0] += 211.0
        expired_pr_resp = client.get("/api/milestones")
        assert "Latest today merge" not in expired_pr_resp.text
        assert "Milestone 1" not in expired_pr_resp.text
        expired_pub_ms = next(r for r in expired_pr_resp.json()["repositories"] if r["key"] == "public")
        expired_pub_hist = next(r for r in expired_pr_resp.json()["history"]["repositories"] if r["key"] == "public")
        assert expired_pub_ms["private"] is True
        assert expired_pub_ms["repository"] is None
        assert expired_pub_hist["private"] is True
        assert expired_pub_hist["landed_status"] == "withheld"
        assert expired_pub_hist["landed_recently"] == []

        # Restore public visibility and verify UTC day rollover triggers history refresh + page-cap truncation marks days unknown.
        state_helpers.cache_set(pr_key, {
            "status": "ok", "observed_at": _observed_now(),
            "repositories": [
                {"key": "public", "status": "ok", "private": False, "repository": "fixture/public"},
                {"key": "infra-private", "status": "ok", "private": True, "repository": "fixture/secret-infra"},
                {"key": "flipped", "status": "ok", "private": True, "repository": "fixture/flipped-private"},
                {"key": "errored-privacy", "status": "unknown", "private": None, "repository": "fixture/err-privacy"},
            ],
        })
        truncate_public[0] = True
        now_box[0] = datetime(2030, 1, 16, 0, 5, 0, tzinfo=UTC)
        client.get("/api/milestones")  # schedules refresh on UTC day change
        assert sum(1 for p in calls if "state=closed" in p) > 4
        after_rollover = client.get("/api/milestones").json()["history"]
        assert after_rollover["utc_day"] == "2030-01-16"
        trunc_pub = next(r for r in after_rollover["repositories"] if r["key"] == "public")
        assert trunc_pub["status"] == "partial"
        assert trunc_pub["reason"] == "history_page_limit"
        assert trunc_pub["covered"] is False
        assert trunc_pub["landed_recently"] == []
        assert all(
            d["covered"] is False and d["issues_closed"] is None and d["prs_merged"] is None
            for d in trunc_pub["days"]
        )

    # F3 cold cache + symlink-loop safety: when no PR privacy snapshot is cached yet (or tasks_dir.resolve()
    # raises RuntimeError/OSError), milestones and history fail closed to counts-only, and auto-refresh once
    # a fresh PR snapshot arrives.
    cold_ctx = fixture_context(tmp_path / "cold")
    cold_app = FastAPI()
    cold_app.state.ctx = cold_ctx
    cold_app.include_router(milestones.router, prefix="/api/milestones")
    truncate_public[0] = False
    now_box[0] = datetime(2030, 1, 15, 12, 0, 0, tzinfo=UTC)
    with TestClient(cold_app) as cold_client:
        assert cold_client.get("/api/milestones").json()["status"] == "pending"
        cold_resp = cold_client.get("/api/milestones")
        assert "Milestone 1" not in cold_resp.text
        assert "Latest today merge" not in cold_resp.text
        cold_pub = next(r for r in cold_resp.json()["history"]["repositories"] if r["key"] == "public")
        assert cold_pub["private"] is True
        assert cold_pub["landed_status"] == "withheld"
        assert cold_pub["landed_recently"] == []

        cold_pr_key = state_helpers.ctx_scoped_ttl_key(
            cold_ctx, "git", "pull-requests", (cold_ctx.roots.batch_state_dir / "tasks").resolve()
        )
        state_helpers.cache_set(cold_pr_key, {
            "status": "ok", "observed_at": _observed_now(),
            "repositories": [{"key": "public", "status": "ok", "private": False, "repository": "fixture/public"}],
        })
        cold_client.get("/api/milestones")  # triggers one-shot refresh for newly confirmed public repo
        warmed_pub = next(r for r in cold_client.get("/api/milestones").json()["history"]["repositories"] if r["key"] == "public")
        assert warmed_pub["private"] is False
        assert warmed_pub["landed_status"] == "ok"
        assert [item["number"] for item in warmed_pub["landed_recently"]] == [205, 204, 203]

    loop_dir = tmp_path / "loop_ctx"
    loop_ctx = fixture_context(loop_dir)
    loop_tasks = loop_ctx.roots.batch_state_dir / "tasks"
    loop_tasks.parent.mkdir(parents=True, exist_ok=True)
    loop_tasks.symlink_to(loop_tasks)
    assert milestones._confirmed(loop_ctx) == frozenset()

    # F2: PR rows whose pull_request omits merged_at OR has pull_request: null must fail closed (never covered zeros).
    for malformed_row in (
        {"number": 301, "state": "closed", "title": "No merged_at key",
         "closed_at": "2030-01-14T01:00:00Z", "pull_request": {"url": "u"}},
        {"number": 302, "state": "closed", "title": "Null pull_request value",
         "closed_at": "2030-01-14T01:00:00Z", "pull_request": None},
    ):
        malformed_cache = GitHubRestCache(
            github_client.GitHubClient(
                cache_dir=tmp_path / f"github-malformed-{malformed_row['number']}",
                env={"GH_CONFIG_DIR": str(tmp_path)},
                transport=lambda method, path, headers, body, timeout, row=malformed_row: github_client.Response(
                    200, {}, json.dumps([row]).encode(),
                ),
            )
        )
        monkeypatch.setattr(milestones, "shared_cache", lambda c=malformed_cache: c)
        monkeypatch.setattr(milestones, "load_fleet_repos", lambda: {"public": repos["public"]})
        malformed_hist = milestones.collect_history(
            confirmed=frozenset({("public", "fixture/public")}))["repositories"][0]
        assert malformed_hist["status"] == "unknown"
        assert malformed_hist["reason"] == "invalid_history_source"
        assert malformed_hist["covered"] is False
        assert all(
            d["covered"] is False and d["issues_closed"] is None and d["prs_merged"] is None
            for d in malformed_hist["days"]
        )


def test_history_landed_24h_total_and_landed_recently_bounds(tmp_path, monkeypatch) -> None:
    """Defect class: landed_recently caps at 3 during active 24h windows, overflows past 20,
    drops below 3 when older PRs exist, double-counts pagination duplicates, leaks private PR
    details, or reports 0 instead of null when history is uncovered."""
    from datetime import UTC, datetime, timedelta

    now = datetime(2030, 1, 15, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(milestones, "_utc_now", lambda: now)

    def pr(num: int, hours_ago: float, title: str | None = None, merged: bool = True) -> dict:
        stamp = (now - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
        return {
            "number": num,
            "state": "closed",
            "title": title or f"PR {num}",
            "closed_at": stamp,
            "pull_request": {"merged_at": stamp if merged else None},
        }

    # 25 merged in last 24h + 2 older + 1 closed-unmerged + 1 pagination duplicate of PR 101
    busy_rows = [pr(100 + i, 0.5 + i * 0.8) for i in range(25)] + [
        pr(101, 1.3),  # duplicate row across pages
        pr(50, 48.0),
        pr(49, 72.0),
        pr(999, 1.0, "Unmerged draft", merged=False),
    ]
    mid_rows = [pr(200 + i, 1.0 + i * 2.0) for i in range(5)] + [pr(150, 30.0), pr(149, 50.0)]
    few_rows = [pr(301, 2.0)] + [pr(250 + i, 30.0 + i * 10.0) for i in range(4)]
    older_only_rows = [pr(401, 36.0), pr(402, 60.0)]
    priv_rows = [pr(800 + i, 1.0 + i, f"SECRET_PR_{i}") for i in range(4)]

    repos = {
        "busy": FleetRepo("busy", "fixture/busy", "busy", "public-labs"),
        "mid": FleetRepo("mid", "fixture/mid", "mid", "public-labs"),
        "few": FleetRepo("few", "fixture/few", "few", "public-labs"),
        "older": FleetRepo("older", "fixture/older", "older", "public-labs"),
        "quiet": FleetRepo("quiet", "fixture/quiet", "quiet", "public-labs"),
        "priv": FleetRepo("priv", "fixture/priv", "priv", "private-infra"),
        "gap": FleetRepo("gap", "fixture/gap", "gap", "public-labs"),
    }
    confirmed = frozenset((k, f"fixture/{k}") for k in repos if k != "priv")
    payloads = {
        "busy": busy_rows, "mid": mid_rows, "few": few_rows,
        "older": older_only_rows, "quiet": [], "priv": priv_rows,
    }
    calls: list[str] = []

    class FixtureCache:
        def get_json(self, path, *, timeout):
            calls.append(path)
            key = path.split("/")[2]
            if key == "gap":
                raise GitHubRestTimeout(5)
            return RestResult(200, payloads[key], None, None, False)

    monkeypatch.setattr(milestones, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(milestones, "shared_cache", FixtureCache)

    hist = milestones.collect_history(confirmed=confirmed)
    assert len(calls) == len(repos)  # Zero extra GitHub calls beyond one closed-issues read per repo.
    by_key = {row["key"]: row for row in hist["repositories"]}

    # Busy: 25 in 24h -> landed_24h_total == 25, landed_recently capped at 20 newest-first with exact keys.
    assert by_key["busy"]["landed_24h_total"] == 25
    assert len(by_key["busy"]["landed_recently"]) == 20
    assert by_key["busy"]["landed_recently"][0]["number"] == 100
    assert by_key["busy"]["landed_recently"][-1]["number"] == 119
    assert set(by_key["busy"]["landed_recently"][0].keys()) == {"number", "title", "url", "merged_at"}

    # Mid: 5 in 24h -> all 5 listed (no older PRs appended).
    assert by_key["mid"]["landed_24h_total"] == 5
    assert [r["number"] for r in by_key["mid"]["landed_recently"]] == [200, 201, 202, 203, 204]

    # Few: 1 in 24h + 4 older -> padded to 3 latest.
    assert by_key["few"]["landed_24h_total"] == 1
    assert [r["number"] for r in by_key["few"]["landed_recently"]] == [301, 250, 251]

    # Older only: 0 in 24h + 2 older -> 2 listed.
    assert by_key["older"]["landed_24h_total"] == 0
    assert [r["number"] for r in by_key["older"]["landed_recently"]] == [401, 402]

    # Quiet: genuine 0.
    assert by_key["quiet"]["landed_24h_total"] == 0
    assert by_key["quiet"]["landed_recently"] == []

    # Private: integer count only, empty list, no titles leaked.
    assert by_key["priv"]["landed_24h_total"] == 4
    assert by_key["priv"]["landed_recently"] == []
    assert by_key["priv"]["landed_status"] == "withheld"
    assert "SECRET_PR_" not in json.dumps(hist["repositories"])

    # Serve-time redaction keeps landed_24h_total while clearing landed_recently.
    redacted = milestones._redact_history_row(by_key["mid"], confirmed=frozenset())
    assert redacted["private"] is True
    assert redacted["landed_24h_total"] == 5
    assert redacted["landed_recently"] == []
    assert redacted["landed_status"] == "withheld"

    # Uncovered history: landed_24h_total is null, never 0.
    assert by_key["gap"]["covered"] is False
    assert by_key["gap"]["landed_24h_total"] is None
    assert by_key["gap"]["landed_recently"] == []


def test_planning_monitor_view_adds_public_titles_and_repo_coverage_without_leaking_private(tmp_path, monkeypatch) -> None:
    """Defect class: planning?view=monitor omits issue titles or per-repository dependency-unknown counts,
    leaks private or hidden issue titles, or alters the default agent payload."""
    from lu_machinery.api import planning
    from lu_machinery.api.config import MonitorProjects
    from lu_machinery.orchestration.fleet_repos import MonitorProject

    ctx = fixture_context(tmp_path)
    pub, hidden, priv = "fixture/pub", "fixture/hidden", "fixture/priv"
    snap = planning.IssueSnapshot(
        public=frozenset({pub, hidden}),
        aliases={"pub": pub, pub: pub, "hidden": hidden, hidden: hidden, "priv": priv, priv: priv},
        issues={
            (pub, 10): planning.Issue("Public blocker title", "## In scope\nsrc/a.py\n"),
            (pub, 11): planning.Issue("Public blocked issue", "## In scope\nsrc/b.py\n"),
            (pub, 12): planning.Issue("Public unresolved issue", "no deps line"),
            (hidden, 20): planning.Issue("HIDDEN_REPO_SECRET_TITLE", "## In scope\nsrc/h.py\n"),
            (priv, 30): planning.Issue("PRIVATE_REPO_SECRET_TITLE", "## In scope\nsrc/p.py\n"),
        },
        dependencies={(pub, 11): frozenset({(pub, 10)}), (hidden, 20): frozenset({(priv, 30)})},
        unresolved=frozenset({(pub, 12)}),
        repositories_read=3,
        key_by_slug={pub: "pub", hidden: "hidden", priv: "priv"},
        observed_at="2030-01-15T12:00:00Z",
        complete_repos=frozenset({pub, hidden, priv}),
    )
    key = state_helpers.ctx_scoped_ttl_key(ctx, "planning", "issues", ctx.roots)
    state_helpers.cache_set(key, snap)
    monkeypatch.setattr(planning, "confirmed_public_by_key", lambda _ctx: frozenset({("pub", pub), ("hidden", hidden)}))
    monkeypatch.setattr(planning, "_workers", lambda *_a, **_k: {})

    # Default view: agent contract untouched (no title, no repository_coverage).
    default_issues = planning.stored_payload(ctx, {}, cache_only=True)["issues"]
    assert "title" not in default_issues["blockers"][0]
    assert "repository_coverage" not in default_issues

    # Monitor view: public titles and repository_coverage present; hidden and private stripped.
    projection = MonitorProjects(
        {"pub": MonitorProject("pb", "Public App", "#4198db", ("planning",), 0)},
        frozenset({"hidden"}), frozenset({hidden}), {"pub": pub}, {"pub": "private-1"},
    )
    mon_issues = planning.stored_payload(ctx, {}, cache_only=True, monitor=projection)["issues"]
    raw_mon = json.dumps(mon_issues)
    assert "HIDDEN_REPO_SECRET_TITLE" not in raw_mon
    assert "PRIVATE_REPO_SECRET_TITLE" not in raw_mon
    assert hidden not in raw_mon
    assert priv not in raw_mon
    priv_blocker = next(r for r in mon_issues["blockers"] if r["private"])
    pub_blocker = next(r for r in mon_issues["blockers"] if r["ref"] == f"{pub}#10")
    assert priv_blocker["ref"] is None and "title" not in priv_blocker
    assert pub_blocker["title"] == "Public blocker title"
    assert mon_issues["ready"][0]["title"] == "Public blocker title"
    assert "title" not in mon_issues["blocked"][0]
    assert mon_issues["repository_coverage"] == {
        pub: {"open_issues": 3, "dependency_unknown": 1, "complete": True, "project_key": "pb"},
    }


def test_projects_page_acceptance_a_to_f_and_2526_replay() -> None:
    """Defect class: Projects page orders blockers ahead of named projects, repeats dependency gaps
    per goal, withholds ready issues when workers are unknown, collapses the five gap states into one
    text, misattributes counts after repository reorder/omission, or ignores UTC day rollover."""
    node_code = r"""
const now = Date.parse("2030-01-15T23:59:30Z");
const makeDays = (closed, merged, covered = true) => Array.from({length: 14}, (_, i) => ({
  date: `2030-01-${String(i + 1).padStart(2, "0")}`,
  covered,
  issues_closed: covered ? (i === 13 ? closed : 0) : null,
  prs_merged: covered ? (i === 13 ? merged : 0) : null,
}));
const issue = (slug, number, title) => ({
  number, title, url: `https://github.com/${slug}/issues/${number}`, labels: [],
});

const msData = {
  status: "ok", age_seconds: 60, stale: false, observed_at: "2030-01-15T23:58:30Z",
  monitor: {
    status: "ok", reason: null,
    projects: [
      {key: "kd", name: "KubeDojo", accent: "#4198db", sources: ["pull_requests", "journal"], legacy_anchor: "project-kube-dojo"},
      {key: "lu", name: "Learn Ukrainian", accent: "#e7ac32", sources: ["owner_waits", "journal"], legacy_anchor: "project-public"},
    ],
  },
  repositories: [
    {key: "kd", monitor_key: "kd", name: "KubeDojo", repository: "ex/kd", private: false, status: "ok", stale: false, age_seconds: 60,
     milestones: [
       {number: 1, title: "KD Urgent Goal", due_on: "2030-01-10T00:00:00Z", open_issues: 2, closed_issues: 8, issues_status: "ok",
        issues: [issue("ex/kd", 10, "Blocked KD task"), issue("ex/kd", 11, "KD blocker from milestones")]},
       {number: 2, title: "KD Secondary Goal", due_on: null, open_issues: 1, closed_issues: 1, issues_status: "ok",
        issues: [issue("ex/kd", 12, "Unresolved KD task")]},
     ]},
    {key: "lu", monitor_key: "lu", name: "Learn Ukrainian", repository: "ex/lu", private: false, status: "ok", stale: false, age_seconds: 60,
     milestones: [{number: 3, title: "LU Goal", due_on: null, open_issues: 1, closed_issues: 4, issues_status: "ok", issues: [issue("ex/lu", 20, "LU ready item")]}]},
    {key: "infra-private", name: "Private infrastructure", repository: null, private: true, status: "ok", stale: false, age_seconds: 60,
     milestones: [{number: null, title: null, due_on: null, open_issues: 3, closed_issues: 7, issues_status: "withheld", issues: []}]},
    {key: "private-4", name: "Private project", repository: null, private: true, status: "ok", stale: false, age_seconds: 60,
     milestones: [{number: null, title: null, due_on: null, open_issues: 4, closed_issues: 6, issues_status: "withheld", issues: []}]},
    {key: "quiet-repo", name: "quiet-repo", repository: "ex/quiet", private: false, status: "ok", stale: false, age_seconds: 60,
     milestones: [{number: 5, title: "Quiet Goal", due_on: null, open_issues: 5, closed_issues: 5, issues_status: "ok", issues: []}]},
    {key: "gap-repo", name: "gap-repo", repository: "ex/gap", private: false, status: "ok", stale: false, age_seconds: 60,
     milestones: [{number: 6, title: "Gap Goal", due_on: null, open_issues: 6, closed_issues: 4, issues_status: "ok", issues: []}]},
    {key: "partial-repo", name: "partial-repo", repository: "ex/partial", private: false, status: "partial", reason: "milestone_page_limit", stale: false, age_seconds: 60,
     milestones: [{number: 7, title: "Partial Goal", due_on: null, open_issues: 7, closed_issues: 3, issues_status: "ok", issues: []}]},
    {key: "extra-repo", name: "extra-repo", repository: "ex/extra", private: false, status: "ok", stale: false, age_seconds: 60,
     milestones: [{number: 8, title: "Extra Goal", due_on: null, open_issues: 8, closed_issues: 2, issues_status: "ok", issues: []}]},
  ],
  history: {
    status: "partial", age_seconds: 120, stale: false, stale_after_seconds: 5400, utc_day: "2030-01-15",
    window_start: "2030-01-01", window_end: "2030-01-14",
    repositories: [
      {key: "kd", monitor_key: "kd", repository: "ex/kd", private: false, status: "ok", covered: true, reason: null, stale: false,
       days: makeDays(11, 21), landed_status: "ok", landed_24h_total: 2,
       landed_recently: [{number: 501, title: "KD shipped feature", url: "https://github.com/ex/kd/pull/501", merged_at: "2030-01-15T20:00:00Z"}]},
      {key: "lu", monitor_key: "lu", repository: "ex/lu", private: false, status: "ok", covered: true, reason: null, stale: false,
       days: makeDays(12, 22), landed_status: "ok", landed_24h_total: 0, landed_recently: []},
      {key: "infra-private", repository: null, private: true, status: "ok", covered: true, reason: null, stale: false,
       days: makeDays(13, 23), landed_status: "withheld", landed_24h_total: 3, landed_recently: []},
      {key: "private-4", repository: null, private: true, status: "ok", covered: true, reason: null, stale: false,
       days: makeDays(14, 24), landed_status: "withheld", landed_24h_total: 0, landed_recently: []},
      {key: "quiet-repo", repository: "ex/quiet", private: false, status: "ok", covered: true, reason: null, stale: false,
       days: makeDays(0, 0), landed_status: "ok", landed_24h_total: 0, landed_recently: []},
      // #2526 interrupted history #1: github_unavailable
      {key: "gap-repo", repository: "ex/gap", private: false, status: "unknown", covered: false, reason: "github_unavailable", stale: false,
       days: makeDays(0, 0, false), landed_status: "unknown", landed_24h_total: null, landed_recently: []},
      // #2526 interrupted history #2: history_page_limit (incomplete repository)
      {key: "partial-repo", repository: "ex/partial", private: false, status: "partial", covered: false, reason: "history_page_limit", stale: false,
       days: makeDays(0, 0, false), landed_status: "unknown", landed_24h_total: null, landed_recently: []},
      {key: "extra-repo", repository: "ex/extra", private: false, status: "ok", covered: true, reason: null, stale: false,
       days: makeDays(18, 28), landed_status: "ok", landed_24h_total: 1,
       landed_recently: [{number: 801, title: "Extra shipped", url: "https://github.com/ex/extra/pull/801", merged_at: "2030-01-15T18:00:00Z"}]},
    ],
  },
};

const planning = {
  issues: {
    status: "ok", workers: "unknown", age_s: 30,
    coverage: {repositories_read: 8, repositories_total: 8, open_issues: 50, dependency_unknown: 9, private_open_issues: 7, ready: 3, blocked: 1},
    repository_coverage: {
      "ex/kd": {open_issues: 10, dependency_unknown: 4, complete: true},
      "ex/lu": {open_issues: 5, dependency_unknown: 0, complete: true},
    },
    blockers: [
      {ref: "ex/kd#11", private: false, direct: 3, total: 5, created_at: "2030-01-10T00:00:00Z"},
      {ref: "ex/extra#99", private: false, direct: 2, total: 4, created_at: "2030-01-11T00:00:00Z"},
      {ref: "ex/lu#21", title: "LU blocker from planning", private: false, direct: 1, total: 3, created_at: "2030-01-12T00:00:00Z"},
      {ref: "ex/lu#22", private: false, direct: 1, total: 2, created_at: "2030-01-13T00:00:00Z"},
      {ref: "ex/lu#23", private: false, direct: 1, total: 1, created_at: "2030-01-14T00:00:00Z"},
      {ref: "ex/lu#24", private: false, direct: 1, total: 1, created_at: "2030-01-15T00:00:00Z"},
    ],
    blocked: [{ref: "ex/kd#10", blocked_by: ["ex/kd#11"], private_blockers: 0}],
    ready: [
      {ref: "ex/lu#20", path_status: "worker_scope_unknown"},
      {ref: "ex/kd#15", title: "Colliding KD task", path_status: "path_conflicts"},
      {ref: "ex/extra#30", title: "Extra ready task", path_status: "scope_unknown"},
    ],
    ready_now: [],
  },
};

const plan = analyzePlanning(planning, null, now);
const overview = renderProjectsOverview(msData, plan, now).html;

// A: Named projects lead, 3 opening lines, most urgent goal shown and rest folded.
assert(overview.indexOf("KubeDojo") < overview.indexOf("Learn Ukrainian"));
assert(overview.indexOf("Learn Ukrainian") < overview.indexOf("Other repositories"));
assert.match(overview, /<dt>Delivered<\/dt><dd><strong>2 PRs merged in 24h<\/strong>.*KD shipped feature/);
assert.match(overview, /<dt>Blocked<\/dt><dd><span class="bad">At least 1 issue blocked<\/span> by KD blocker from milestones/);
assert.match(overview, /<dt>Can start<\/dt><dd><strong>At least 1 issue ready<\/strong>/);
assert.match(overview, /More goals \(1\)/);

// B: Blockers in words, titles from milestones + planning, missing title falls back to number, >5 behind "and 1 more".
const blockersHtml = renderTopBlockers(plan, msData, now);
assert.match(blockersHtml, /KD blocker from milestones \(<a[^>]+>#11<\/a>\)/);
assert.match(blockersHtml, /LU blocker from planning \(<a[^>]+>#21<\/a>\)/);
assert.match(blockersHtml, /<a[^>]+>ex\/extra#99<\/a>/);
assert.match(blockersHtml, /and 1 more/);

// C: Say the dependency gap once per project with its number, not repeated on every goal.
assert.equal((overview.match(/4 open issues have unresolved dependencies/g) || []).length, 1);
assert.doesNotMatch(overview, /open issues? (?:has|have) no planning verdict|other blockers unknown/);
assert.match(overview, /at least 1 blocked/);

// D: Ready work stays visible when workers === "unknown", separating collisions from unchecked.
const readyHtml = renderReadyNow(plan, msData);
assert.match(readyHtml, /collision checks are withheld, but the ready list below stays visible/);
assert.match(readyHtml, /LU ready item \(<a[^>]+>#20<\/a>\)/);
assert.match(readyHtml, /May collide with a running worker \(1\)/);
assert.match(readyHtml, /Colliding KD task/);

// E: All 5 distinct texts + current counts preserved during #2526 history gaps.
assert.match(overview, /Covered — no activity/);
assert.match(overview, /Not read \(github unavailable\)/);
assert.match(overview, /Source not selected for this project/);
assert.match(overview, /Incomplete repository coverage \(history page limit\)/);
// All 8 current milestone counts remain usable despite 2 interrupted histories.
assert.match(overview, /4 of 10 issues closed\./); // gap-repo: 6 open + 4 closed
assert.match(overview, /3 of 10 issues closed\./); // partial-repo: 7 open + 3 closed

// E (reorder + omit): reverse history rows and omit extra-repo; no figure moves to another project.
const reordered = JSON.parse(JSON.stringify(msData));
reordered.history.repositories = reordered.history.repositories.filter(r => r.key !== "extra-repo").reverse();
const reorderedHtml = renderProjectsOverview(reordered, plan, now).html;
const sliceCard = (html, id) => html.slice(html.indexOf(`id="${id}"`), html.indexOf("</article>", html.indexOf(`id="${id}"`)));
assert.match(sliceCard(reorderedHtml, "project-kd"), /11 issues closed, 21 PRs merged/);
assert.match(sliceCard(reorderedHtml, "project-lu"), /12 issues closed, 22 PRs merged/);
assert.match(sliceCard(reorderedHtml, "project-quiet-repo"), /Covered — no activity: 0 issues closed, 0 PRs merged/);
assert.match(sliceCard(reorderedHtml, "project-extra-repo"), /Not read/);
assert.match(sliceCard(reorderedHtml, "project-extra-repo"), /2 of 10 issues closed\./); // current counts untouched!
assert.doesNotMatch(sliceCard(reorderedHtml, "project-extra-repo"), /18 issues closed/);

// E (UTC day rollover): 23:59:30Z -> 00:00:30Z next day makes history stale while current counts stay fresh.
const afterMidnight = Date.parse("2030-01-16T00:00:30Z");
const freshBefore = milestoneFreshness(msData, null, afterMidnight);
assert.equal(freshBefore.stale, false);
assert.equal(historyFreshness(msData.history, freshBefore, afterMidnight).stale, true);
const midnightHtml = renderProjectsOverview(msData, plan, afterMidnight).html;
assert.match(midnightHtml, /Stale history/);
assert.match(sliceCard(midnightHtml, "project-kd"), /8 of 10 issues closed\./); // current counts stay usable!

// F: Legacy anchors and short keys select the right named project.
assert.equal(selectedMonitorProject(msData.monitor, "project-kube-dojo")?.key, "kd");
assert.equal(selectedMonitorProject(msData.monitor, "project-kd")?.key, "kd");
assert.equal(selectedMonitorProject(msData.monitor, "project-public")?.key, "lu");
assert.equal(selectedMonitorProject(msData.monitor, "project-lu")?.key, "lu");
"""
    _run_projects_node(node_code)


def test_projects_sources_note_guides_to_monitor_sources_and_refresh_preserves_focus_and_details() -> None:
    """Defect class: Projects' unselected-sources note fails to lead to Monitor sources, or a refresh
    (no-op or updating another card) replaces the focused card and drops keyboard focus or open details."""
    import http.server
    import os
    import shutil
    import tempfile
    import threading

    from lu_machinery.common.repo_root import machinery_path

    dashboards = machinery_path("api/dashboards")
    chrome = (
        shutil.which("google-chrome")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or ("/opt/google/chrome/chrome" if Path("/opt/google/chrome/chrome").is_file() else None)
    )
    assert chrome is not None, "headless Chrome required for real DOM focus preservation proof"

    projects_bytes = (dashboards / "projects.html").read_text(encoding="utf-8").replace("__MACHINERY_NAV__", "").encode("utf-8")
    css_bytes = (dashboards / "machinery.css").read_bytes()
    js_bytes = (dashboards / "machinery.js").read_bytes()
    version_state = {"rev": 0}

    def ms_payload(rev: int) -> bytes:
        lu_closed = 4 if rev == 0 else 5
        return json.dumps({
            "status": "ok", "age_seconds": 30 + rev * 10, "stale": False, "observed_at": "2030-01-15T12:00:00Z",
            "monitor": {
                "status": "ok", "reason": None,
                "projects": [
                    {"key": "kd", "name": "KubeDojo", "accent": "#4198db", "sources": ["pull_requests", "journal"]},
                    {"key": "lu", "name": "Learn Ukrainian", "accent": "#e7ac32", "sources": ["owner_waits", "journal"]},
                ],
            },
            "repositories": [
                {"key": "kd", "monitor_key": "kd", "name": "KubeDojo", "repository": "ex/kd", "private": False,
                 "status": "ok", "stale": False, "age_seconds": 30,
                 "milestones": [{"number": 1, "title": "KD Goal", "due_on": None, "open_issues": 1, "closed_issues": 2,
                                 "issues_status": "ok", "issues": [{"number": 10, "title": "KD item", "url": "https://github.com/ex/kd/issues/10", "labels": []}]}]},
                {"key": "lu", "monitor_key": "lu", "name": "Learn Ukrainian", "repository": "ex/lu", "private": False,
                 "status": "ok", "stale": False, "age_seconds": 30,
                 "milestones": [{"number": 2, "title": "LU Goal", "due_on": None, "open_issues": 1, "closed_issues": lu_closed,
                                 "issues_status": "ok", "issues": [{"number": 20, "title": "LU item", "url": "https://github.com/ex/lu/issues/20", "labels": []}]}]},
            ],
            "history": {"status": "ok", "age_seconds": 60, "stale": False, "stale_after_seconds": 5400, "utc_day": "2030-01-15", "repositories": []},
        }).encode("utf-8")

    planning_bytes = json.dumps({"issues": {"status": "ok", "workers": "ok", "age_s": 20, "coverage": {"dependency_unknown": 0}, "blockers": [], "ready": [], "ready_now": [], "blocked": []}}).encode("utf-8")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/set-rev":
                version_state["rev"] = int(self.path.split("=", 1)[1])
                body, ctype = b'{"ok":true}', "application/json"
            elif path == "/projects":
                body, ctype = projects_bytes, "text/html; charset=utf-8"
            elif path == "/machinery.css":
                body, ctype = css_bytes, "text/css; charset=utf-8"
            elif path == "/machinery.js":
                body, ctype = js_bytes, "application/javascript; charset=utf-8"
            elif path == "/api/milestones":
                body, ctype = ms_payload(version_state["rev"]), "application/json"
            elif path == "/api/fleet/model-stats/planning":
                body, ctype = planning_bytes, "application/json"
            elif path in {"/api/ops/v1/owner-waits", "/api/meta", "/api/git/pull-requests", "/api/journal"}:
                body, ctype = b"{}", "application/json"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if ctype == "application/json":
                self.send_header("X-Snapshot-Age-S", "30")
                self.send_header("X-Snapshot-Stale-After-S", "420")
                self.send_header("X-Snapshot-State", "fresh")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cdp_check = r"""
const {spawn} = require("node:child_process");
const assert = require("node:assert/strict");
const [chromeBin, userDir, port] = process.argv.slice(1);
const proc = spawn(chromeBin, ["--headless=new", "--no-sandbox", "--disable-gpu", "--remote-debugging-port=0", `--user-data-dir=${userDir}`, "about:blank"], {stdio: ["ignore", "pipe", "pipe"]});
let stderr = "", wsUrl = null;
const ready = new Promise((res, rej) => {
  const t = setTimeout(() => rej(new Error("cdp timeout: " + stderr)), 15000);
  proc.stderr.on("data", c => { stderr += c; const m = stderr.match(/DevTools listening on (ws:\/\/[^\s]+)/); if (m && !wsUrl) { wsUrl = m[1]; clearTimeout(t); res(wsUrl); } });
});
(async () => {
  const bws = await ready;
  const target = (await (await fetch(bws.replace(/^ws:/, "http:").replace(/\/devtools\/browser\/.*$/, "/json/list"))).json()).find(t => t.type === "page");
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let seq = 0; const pending = new Map();
  let onLoadFired = null;
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.method === "Page.loadEventFired" && onLoadFired) { const fn = onLoadFired; onLoadFired = null; fn(); }
    if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.rej(new Error(m.error.message)) : p.res(m.result); }
  };
  const send = (method, params = {}) => new Promise((res, rej) => { const id = ++seq; pending.set(id, {res, rej}); ws.send(JSON.stringify({id, method, params})); });
  await send("Page.enable"); await send("Runtime.enable");
  const loaded = new Promise((res, rej) => {
    const t = setTimeout(() => rej(new Error("page load timeout")), 15000);
    onLoadFired = () => { clearTimeout(t); res(); };
  });
  await send("Page.navigate", {url: `http://127.0.0.1:${port}/projects`});
  await loaded;
  const ev = async expr => (await send("Runtime.evaluate", {expression: expr, awaitPromise: true, returnByValue: true})).result.value;
  // Wait deterministically for initial refreshAll() AND loadPlanning(false) to finish and paint cards + chips (no fixed sleep).
  const initialReady = await ev(`new Promise((resolve, reject) => {
    const ready = () => Boolean(
      typeof runner === 'object' && runner && runner.latest && runner.latest.projects && runner.latest.planning
      && !/Loading/.test(document.getElementById('last-refresh')?.textContent || 'Loading')
      && document.querySelector('#project-kd .project-sources-note a')
      && document.querySelector('#project-lu details.goal-details')
      && document.querySelector('#chips a[href="#ready-now"]')
    );
    if (ready()) return resolve(true);
    let settled = false;
    const obs = new MutationObserver(() => {
      if (!settled && ready()) { settled = true; clearTimeout(timer); obs.disconnect(); resolve(true); }
    });
    const timer = setTimeout(() => {
      if (!settled) { settled = true; obs.disconnect(); reject(new Error('timed out waiting for projects initial render')); }
    }, 10000);
    obs.observe(document.body, {childList: true, subtree: true, attributes: true, characterData: true});
  })`);
  assert.equal(initialReady, true);
  // 1. All-projects unselected-sources note links to #project-kd for Monitor sources.
  const noteHref = await ev(`document.querySelector('#project-kd .project-sources-note a')?.getAttribute('href')`);
  assert.equal(noteHref, "#project-kd");
  // 2. No-op refresh keeps exact DOM focus node on a header chip link (no unconditional chips rebuild).
  const chipFocusKept = await ev(`(async () => {
    const chip = document.querySelector('#chips a');
    chip.focus();
    window.__chipTarget = chip;
    await runner.refreshAll();
    return document.activeElement === window.__chipTarget;
  })()`);
  assert.equal(chipFocusKept, true);
  // 3. Open details on both cards and focus the summary inside #project-kd.
  const okSetup = await ev(`(() => {
    const kdDet = document.querySelector('#project-kd details.goal-details');
    const luDet = document.querySelector('#project-lu details.goal-details');
    kdDet.open = true; luDet.open = true;
    const sum = kdDet.querySelector('summary');
    sum.focus();
    window.__focusTarget = sum;
    return document.activeElement === sum && kdDet.open && luDet.open;
  })()`);
  assert.equal(okSetup, true);
  // 3. No-op refresh keeps exact DOM focus node and open details.
  const afterNoop = await ev(`(async () => {
    await runner.refreshAll();
    return {
      sameNode: document.activeElement === window.__focusTarget,
      kdOpen: document.querySelector('#project-kd details.goal-details')?.open,
      luOpen: document.querySelector('#project-lu details.goal-details')?.open,
    };
  })()`);
  assert.deepEqual(afterNoop, {sameNode: true, kdOpen: true, luOpen: true});
  // 4. Refresh changing ONLY #project-lu keeps #project-kd focus node untouched AND preserves open details on BOTH cards.
  const afterOtherCard = await ev(`(async () => {
    await fetch('/set-rev?rev=1');
    await runner.refreshAll();
    return {
      sameNode: document.activeElement === window.__focusTarget,
      kdOpen: document.querySelector('#project-kd details.goal-details')?.open,
      luOpen: document.querySelector('#project-lu details.goal-details')?.open,
      luText: document.querySelector('#project-lu .goal-count-text')?.textContent || '',
    };
  })()`);
  assert.equal(afterOtherCard.sameNode, true);
  assert.equal(afterOtherCard.kdOpen, true);
  assert.equal(afterOtherCard.luOpen, true);
  assert.match(afterOtherCard.luText, /5 of 6 issues closed/);
  // 5. Selecting #project-kd shows the Monitor sources button which opens #project-sources without dropping #project-kd.
  const afterGuide = await ev(`(() => {
    window.location.hash = '#project-kd';
    repaintProjects();
    const btn = document.querySelector('#project-kd button[data-open-monitor-sources]');
    btn?.click();
    return {
      hasBtn: Boolean(btn),
      sourcesOpen: document.getElementById('project-sources')?.open,
      hash: window.location.hash,
      focusedId: document.activeElement?.id || '',
    };
  })()`);
  assert.deepEqual(afterGuide, {hasBtn: true, sourcesOpen: true, hash: "#project-kd", focusedId: "project-sources-label"});
  ws.close(); proc.kill();
})().catch(err => { console.error(err); proc.kill(); process.exit(1); });
"""
    try:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="pj_") as short_dir:
            env = {**os.environ, "TMPDIR": short_dir, "XDG_CONFIG_HOME": short_dir, "XDG_CACHE_HOME": short_dir}
            ran = subprocess.run(["node", "-e", cdp_check, chrome, f"{short_dir}/u", str(port)],
                                 capture_output=True, text=True, env=env, check=False, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert ran.returncode == 0, ran.stdout + ran.stderr


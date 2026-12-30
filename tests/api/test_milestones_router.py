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
    assert response.headers["x-snapshot-served-at"] >= data["project_status"]["generated_at"]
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
    script = after.split("<script>", 1)[1].split('if (typeof document === "object"', 1)[0]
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
        fixture
        + "const sources = {milestones: {data, reading: null, error: null, refused: false, settled: true}, "
        + "coordinators: {data: null, reading: null, error: null, refused: false, settled: false}, "
        + "pullRequests: {data: null, reading: null, error: null, refused: false, settled: false}, "
        + "brief: {data: null, reading: null, error: null, refused: false, settled: false}, "
        + "planning: {data: null, reading: null, error: null, refused: false, settled: false}};\n"
        + "const model = buildPageModel(sources, clock);\n"
        + "const out = [renderProjectsTableHtml(model, 0), ...model.projects.map(p => {\n"
        + "  const spec = renderProjectDetail([p.key], {data: model});\n"
        + "  return (spec.summary || '') + (spec.bodyHtml || '') + (spec.technicalHtml || '');\n"
        + "})].join('\\n');\n"
        + "process.stdout.write(out);"
    )
    assert "GitHub rate limit reached" in projects_html
    assert "GitHub sign-in failed" in projects_html
    assert "GitHub timed out" in projects_html
    assert "Private project — only its name is shown here." in projects_html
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


def test_projects_page_overview_areas_changes_and_unreadable_sources() -> None:
    """Defect class: Projects overview fails to show project progress, nobody working, areas without a lead
    (with recorded reason or 'no reason recorded'), planned starts as not stuck, grouped changes in plain words,
    project/area/change details (including AC-07 waits and AC-08 24h results), private-project redaction,
    unreadable-source handling without zeros, or leaks forbidden internal jargon."""
    node_code = r"""
const now = Date.parse("2030-01-15T14:00:00Z");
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
  status: "ok", age_seconds: 30, stale: false, observed_at: "2030-01-15T13:59:30Z",
  monitor: {
    status: "ok", reason: null,
    projects: [
      {key: "kd", name: "KubeDojo", accent: "#4198db", sources: ["pull_requests", "journal"], legacy_anchor: "project-kube-dojo"},
      {key: "lu", name: "Learn Ukrainian", accent: "#e7ac32", sources: ["owner_waits", "journal"], legacy_anchor: "project-public"},
    ],
  },
  repositories: [
    {key: "kd", monitor_key: "kd", name: "KubeDojo", repository: "ex/kd", private: false, status: "ok", stale: false, age_seconds: 30,
     milestones: [{number: 1, title: "KD Goal", open_issues: 2, closed_issues: 8, issues_status: "ok", issues: [issue("ex/kd", 10, "Fix lab")]}]},
    {key: "lu", monitor_key: "lu", name: "Learn Ukrainian", repository: "ex/lu", private: false, status: "ok", stale: false, age_seconds: 30,
     milestones: [{number: 2, title: "A1 Rebuild", open_issues: 18, closed_issues: 42, issues_status: "ok", issues: [issue("ex/lu", 20, "Lesson 20")]}]},
    {key: "machinery", name: "Machinery", repository: "ex/machinery", private: false, status: "ok", stale: false, age_seconds: 30,
     milestones: [{number: 3, title: "Monitor rebuild", open_issues: 4, closed_issues: 6, issues_status: "ok", issues: []}]},
    {key: "infra-private", name: "Private infrastructure", repository: null, private: true, status: "ok", stale: false, age_seconds: 30,
     milestones: [{number: null, title: null, open_issues: 3, closed_issues: 7, issues_status: "withheld", issues: []}]},
  ],
  project_status: {
    schema_version: "project-status.v1",
    generated_at: "2030-01-15T13:59:30Z",
    projects: [
      {
        project_key: "kd", name: "KubeDojo",
        goal: {state: "ok", value: {number: 1, title: "KD Goal", text: "Ship K8s labs", url: "https://github.com/ex/kd/milestone/1"}, observed_at: "2030-01-15T13:59:30Z", expires_at: "2030-01-15T14:06:30Z"},
        done: {state: "ok", value: {closed: 8, total: 10}, observed_at: "2030-01-15T13:59:30Z", expires_at: "2030-01-15T14:06:30Z"},
        blocked: {state: "ok", value: 1, observed_at: "2030-01-15T13:59:30Z", expires_at: "2030-01-15T14:06:30Z"},
        pace: {state: "ok", value: {closed: 5, earlier: 2, recent: 3, window_start: "2030-01-01", window_end: "2030-01-14"}, observed_at: "2030-01-15T13:59:30Z", expires_at: "2030-01-15T14:06:30Z"},
        in_progress: {scope: "project", open_pull_requests: {state: "ok", value: 1}, live_workers: {state: "ok", value: 0}},
        lessons: {state: "ok", value: {locale: "en", accepted: 3, total: 276, tracks: [{track: "k8s", accepted: 3, total: 271}], parked_locales: ["uk"]}, observed_at: "2030-01-15T13:59:30Z", expires_at: "2030-01-15T14:06:30Z"},
      },
    ],
  },
  history: {
    status: "ok", age_seconds: 60, stale: false, stale_after_seconds: 5400, utc_day: "2030-01-15",
    window_start: "2030-01-01", window_end: "2030-01-14",
    repositories: [
      {key: "kd", monitor_key: "kd", repository: "ex/kd", private: false, status: "ok", covered: true, stale: false, days: makeDays(2, 1)},
      {key: "lu", monitor_key: "lu", repository: "ex/lu", private: false, status: "ok", covered: true, stale: false, days: makeDays(5, 4)},
      {key: "machinery", repository: "ex/machinery", private: false, status: "ok", covered: true, stale: false, days: makeDays(3, 3)},
    ],
  },
};

const areasData = {
  schema_version: "coordinator-status.v1",
  registry_available: true,
  reporting_policy_available: true,
  coordinators: [
    {
      id: "epic:13636", name: "KubeDojo", answers_for: "KubeDojo labs and site",
      owner_label: null, owner_kind: "none", state: "missing", owner_state: "unowned",
      blocker: null, need: null, waits: [], waits_state: "none", workers: [], workers_complete: true,
      results_24h: {status: "ok", complete: true, finished_jobs: 0, failed_jobs: 0, merged_prs_count: 0, merged_prs: []},
    },
    {
      id: "epic:7994", name: "A1 lessons", answers_for: "A1 lesson builds and reviews",
      owner_label: "claude", owner_kind: "turn", model: "claude-opus-4-6", state: "running", owner_state: "works",
      since_at: "2030-01-15T12:00:00Z", blocker: "None reported", need: null,
      waits: [], waits_state: "none",
      workers: [{agent: "codex", model: "gpt-5.4", role: "implementer", job: "implementer (ex/lu#20)", liveness: "alive"}],
      workers_complete: true,
      pull_requests: [{name: "PR #101", url: "https://github.com/ex/lu/pull/101"}],
      results_24h: {status: "ok", complete: true, finished_jobs: 4, failed_jobs: 0, merged_prs_count: 2,
        merged_prs: [{name: "PR #99", url: "https://github.com/ex/lu/pull/99"}]},
    },
    {
      id: "epic:4431", name: "History and lives", answers_for: "History and biography lessons",
      owner_label: null, owner_kind: "none", state: "missing", owner_state: "ended_without_successor",
      blocker: "Waiting for source verification", need: null,
      waits: [{on: "owner", since: "2030-01-15T10:00:00Z", source: "owner_wait", summary: "Waiting for source verification"}],
      waits_state: "waiting", workers: [], workers_complete: true,
      results_24h: {status: "unknown", complete: false, finished_jobs: null, failed_jobs: null, merged_prs_count: null, merged_prs: null},
    },
    {
      id: "epic:7919", name: "Monitor: API and pages", answers_for: "Monitor pages",
      owner_label: "agy", owner_kind: "turn", model: "gemini-4-neon-high", state: "finished", owner_state: "planned",
      next_start: "2030-01-15T15:30:00Z", ended_at: "2030-01-15T13:00:00Z",
      blocker: null, need: null, waits: [], waits_state: "none", workers: [], workers_complete: true,
      results_24h: {status: "ok", complete: true, finished_jobs: 2, failed_jobs: 0, merged_prs_count: 1, merged_prs: []},
    },
  ],
};

const prsData = {
  status: "ok", observed_at: "2030-01-15T13:59:00Z", coverage_partial: false,
  repositories: [
    {
      key: "lu", monitor_key: "lu", name: "Learn Ukrainian", repository: "ex/lu", private: false, status: "ok", open_total: 4,
      pull_requests: [
        {number: 101, title: "[hold] feat(a1): apply the course immersion ramp", url: "https://github.com/ex/lu/pull/101",
         task_reference: "t-ramp", draft: false, held: true, created_at: "2030-01-13T10:00:00Z", merge_state: "clean", ci: "success", review: "pending", queue: null},
        {number: 102, title: "A1 lesson 5, edition 1.2: two whole conversations", url: "https://github.com/ex/lu/pull/102",
         task_reference: null, draft: false, held: false, created_at: "2030-01-14T09:00:00Z", merge_state: "clean", ci: "failure", review: "pending", queue: null},
        {number: 103, title: "[hold] docs(bio): collect independent sources for Olha", url: "https://github.com/ex/lu/pull/103",
         task_reference: null, draft: true, held: true, created_at: "2030-01-12T08:00:00Z", merge_state: "draft", ci: "success", review: "pending", queue: null},
        {number: 104, title: "fix(ci): compare merge checks with base", url: "https://github.com/ex/lu/pull/104",
         task_reference: null, draft: false, held: false, created_at: "2030-01-15T11:00:00Z", merge_state: "dirty", ci: "failure", review: "pending", queue: null},
      ],
    },
    {
      key: "kd", monitor_key: "kd", name: "KubeDojo", repository: "ex/kd", private: false, status: "ok", open_total: 1,
      pull_requests: [
        {number: 50, title: "build(deps): Bump mermaid from 12 to 13", url: "https://github.com/ex/kd/pull/50",
         task_reference: null, draft: false, held: false, created_at: "2030-01-15T06:00:00Z", merge_state: "clean", ci: "success", review: "pending", queue: null},
      ],
    },
  ],
};

const briefData = {
  schema_version: "monitor-brief.v1",
  generated_at: "2030-01-15T13:59:50Z",
  running: {
    source: "task_store", state: "fresh", age_s: 10, bound_s: 60, total: 2, waiting: 0,
    items: [
      {task_id: "t-ramp", agent: "codex", model: "gpt-5.4", project: "Learn Ukrainian", repository: "lu",
       title: "feat(a1): apply the course immersion ramp", private: false, state: "running", started_at: "2030-01-15T13:10:00Z"},
      {task_id: "t-mon", agent: "agy", model: "gemini-4-neon-high", project: "Machinery", repository: "machinery",
       title: "Rebuild projects page", private: false, state: "running", started_at: "2030-01-15T13:45:00Z"},
    ],
  },
};

const planningData = {
  issues: {
    status: "ok", workers: "ok", age_s: 20,
    coverage: {dependency_unknown: 0},
    blockers: [{ref: "ex/kd#10", title: "Fix lab", direct: 2, total: 3}],
    ready: [{ref: "ex/lu#20", title: "Lesson 20", path_status: "ready_now"}],
    blocked: [],
  },
};

const mkReading = (url, data, age = "10", bound = "420") => ({
  url, data, state: "fresh", ageHeader: age, boundHeader: bound,
  requestedAt: now, receivedAt: now, servedAt: "2030-01-15T13:59:30Z",
});

const fullSources = () => ({
  milestones: {url: MILESTONES_URL, reading: mkReading(MILESTONES_URL, msData, "30", "420"), data: msData, error: null, refused: false, settled: true},
  coordinators: {url: AREAS_URL, reading: mkReading(AREAS_URL, areasData, "10", "60"), data: areasData, error: null, refused: false, settled: true},
  pullRequests: {url: PRS_URL, reading: mkReading(PRS_URL, prsData, "20", "210"), data: prsData, error: null, refused: false, settled: true},
  brief: {url: BRIEF_URL, reading: mkReading(BRIEF_URL, briefData, "10", "60"), data: briefData, error: null, refused: false, settled: true},
  planning: {url: PLANNING_URL, reading: mkReading(PLANNING_URL, planningData, "20", "420"), data: planningData, error: null, refused: false, settled: true},
});

const stripTags = html => String(html || "").replace(/<[^>]+>/g, " ").replace(/\s+:/g, ":").replace(/\s+/g, " ").trim();

// 1. Overview table: progress, nobody works on KubeDojo, no lead with and without recorded reason, planned start NOT stuck, private name only.
const model = buildPageModel(fullSources(), now);
const tableHtml = renderProjectsTableHtml(model);
const tableText = stripTags(tableHtml);
assert.match(tableText, /KubeDojo.*Ship K8s labs.*8 of 10 done.*3 of 276 lessons accepted.*nobody.*KubeDojo: no lead — no reason recorded/);
assert.match(tableText, /Learn Ukrainian.*A1 Rebuild.*42 of 60 done.*1 agent.*History and lives: no lead — Waiting for source verification/);
assert.match(tableText, /Machinery.*Monitor rebuild.*6 of 10 done.*1 agent.*Monitor: API and pages starts at \d{2}:\d{2}/);
assert.doesNotMatch(tableText, /Monitor: API and pages.*stands still|Monitor: API and pages.*no lead/);
assert.match(tableText, /Private infrastructure/);
assert.doesNotMatch(tableHtml, /#project\/infra-private/);

// 2. Changes section: exact counts, grouped by what they are & by project, red-check and held counts.
const ch = renderChangesSection(model);
assert.equal(ch.heading, "5 changes are written and not landed");
assert.match(stripTags(ch.meta), /2 red check.*2 held/);
const chText = stripTags(ch.body);
assert.match(chText, /New lessons.*Learn Ukrainian/);
assert.match(chText, /Better editions.*Learn Ukrainian/);
assert.match(chText, /Lives and history.*Learn Ukrainian/);
assert.match(chText, /Repairs.*Learn Ukrainian/);
assert.match(chText, /Repairs.*KubeDojo/);
assert.match(chText, /Codex/);

// 3. Project detail: areas with AC-07 (waits for / waits for nothing) & AC-08 (24h results / not known), planned start, planning & 14-day activity ONLY here.
const luSpec = renderProjectDetail(["lu"], {data: model});
const luText = stripTags(luSpec.bodyHtml + " " + luSpec.technicalHtml);
assert.match(luText, /A1 lessons.*Claude.*works.*1 agent.*Waits for nothing.*2 changes merged.*4 pieces of work finished/);
assert.match(luText, /History and lives.*No lead.*stands still.*Waiting for source verification.*Not known/);
assert.match(luText, /Last 14 days.*Items closed.*Changes landed/);
assert.match(luText, /Ready to start \(1\).*Lesson 20/);
assert.doesNotMatch(tableText, /Last 14 days|Ready to start|Items others wait for/);

// 4. Area detail: exact model shown ONLY on detail view, AC-07 and AC-08 preserved.
const areaSpec = renderAreaDetail(["epic:7994"], {data: model});
const areaText = stripTags(areaSpec.bodyHtml);
assert.match(areaText, /Claude \(claude-opus-4-6\)/);
assert.match(areaText, /Waits for nothing/);
assert.match(areaText, /2 changes merged/);
assert.match(areaText, /Codex \(gpt-5\.4\) — Writing code/);
assert.doesNotMatch(tableText, /claude-opus-4-6|gpt-5\.4|gemini-4-neon-high/);

// 5. Group of changes detail: commit prefix & [hold] turned into plain words, waits for, who has it, since when, GitHub link.
const grpSpec = renderChangeGroupDetail(["lu--lessons"], {data: model});
const grpText = stripTags(grpSpec.bodyHtml);
assert.match(grpText, /A1: Apply the course immersion ramp/);
assert.match(grpText, /Held/);
assert.match(grpText, /Codex/);
assert.match(grpSpec.bodyHtml, /https:\/\/github\.com\/ex\/lu\/pull\/101/);
assert.doesNotMatch(grpText, /feat\(a1\):|\[hold\]|2030-01-/);

// 6. Unreadable sources: never show 0, never say 'nobody' or 'Nothing stands still'.
const broken = fullSources();
broken.brief = {url: BRIEF_URL, reading: null, data: null, error: "Could not read", refused: false, settled: true};
broken.coordinators = {url: AREAS_URL, reading: null, data: null, error: "Could not read", refused: false, settled: true};
broken.pullRequests = {url: PRS_URL, reading: null, data: null, error: "Could not read", refused: false, settled: true};
const brokenModel = buildPageModel(broken, now);
const brokenTable = stripTags(renderProjectsTableHtml(brokenModel));
assert.doesNotMatch(brokenTable, /\bnobody\b|Nothing stands still/);
assert.match(brokenTable, /not known/);
const brokenCh = renderChangesSection(brokenModel);
assert.equal(brokenCh.heading, "Changes waiting to land could not be read");
assert.doesNotMatch(brokenCh.heading + " " + stripTags(brokenCh.body), /\b0\b/);
assert.ok(brokenModel.notices.some(n => /Areas and leads could not be read/.test(n)));
assert.ok(brokenModel.notices.some(n => /Running agents could not be read/.test(n)));

// 7. Old reading: never a bare 'stale', uses 'Counted ... New numbers come in about half a minute.'
const oldSources = fullSources();
oldSources.milestones.reading = mkReading(MILESTONES_URL, {...msData, stale: true, age_seconds: 900}, "900", "420");
const oldModel = buildPageModel(oldSources, now);
const oldJoined = oldModel.notices.join(" ") + " " + stripTags(renderProjectsTableHtml(oldModel));
assert.match(oldJoined, /Counted .*\. New numbers come in about half a minute\./);
assert.doesNotMatch(oldJoined, /\bstale\b/i);

// 8. Forbidden words audit on overview visible text.
const overviewAll = tableText + " " + ch.heading + " " + stripTags(ch.meta) + " " + chText;
assert.doesNotMatch(overviewAll, /\b(?:task|dispatch|lane|seat|pool|epic|stale|degraded|bound|UTC)\b/i);
assert.doesNotMatch(overviewAll, /\b2030-01-\d{2}\b/);
assert.doesNotMatch(overviewAll, /feat\(a1\):|docs\(bio\):|fix\(ci\):|\[hold\]/);
"""
    _run_projects_node(node_code)


_MONITOR_DOM = r"""
const VOID = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"]);
const ATTR_RE = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;

function parseAttrs(raw) {
  const attrs = new Map();
  let m;
  ATTR_RE.lastIndex = 0;
  while ((m = ATTR_RE.exec(raw))) attrs.set(m[1].toLowerCase(), m[2] ?? m[3] ?? m[4] ?? "");
  return attrs;
}

function matchSimple(el, sel) {
  const parts = sel.match(/(?:^[a-zA-Z0-9_-]+)|(?:#[a-zA-Z0-9_-]+)|(?:\.[a-zA-Z0-9_-]+)|(?:\[[^\]]+\])/g) || [];
  for (const p of parts) {
    if (p[0] === "#") { if (el.id !== p.slice(1)) return false; }
    else if (p[0] === ".") { if (!el.className.split(/\s+/).includes(p.slice(1))) return false; }
    else if (p[0] === "[") {
      const m = p.match(/^\[([a-zA-Z0-9_:-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]$/);
      if (!m) return false;
      const k = m[1].toLowerCase();
      if (!el.hasAttribute(k)) return false;
      if (m[2] !== undefined || m[3] !== undefined || m[4] !== undefined) {
        if (el.getAttribute(k) !== (m[2] ?? m[3] ?? m[4])) return false;
      }
    } else if (el.tagName !== p.toLowerCase()) return false;
  }
  return parts.length > 0;
}

function matches(el, selector) {
  const chains = selector.split(",").map(s => s.trim()).filter(Boolean);
  return chains.some(chain => {
    const tokens = chain.split(/\s+/);
    if (!matchSimple(el, tokens[tokens.length - 1])) return false;
    let cur = el.parentNode;
    for (let i = tokens.length - 2; i >= 0; i -= 1) {
      while (cur && !matchSimple(cur, tokens[i])) cur = cur.parentNode;
      if (!cur) return false;
      cur = cur.parentNode;
    }
    return true;
  });
}

function makeDom() {
  const docListeners = new Map();
  const doc = {
    activeElement: null,
    body: null,
    createElement(tag) { return new El(tag, doc); },
    getElementById(id) { return doc.body.querySelector(`#${id}`); },
    querySelector(sel) { return doc.body.querySelector(sel); },
    querySelectorAll(sel) { return doc.body.querySelectorAll(sel); },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    _dispatch(type, target) {
      for (const fn of docListeners.get(type) || []) fn({target});
    },
  };

  class El {
    constructor(tag, owner, attrs = new Map()) {
      this.tagName = tag.toLowerCase();
      this.ownerDocument = owner;
      this.attrs = new Map(attrs);
      this.nodes = [];
      this.parentNode = null;
      this._writes = 0;
      this.dataset = new Proxy({}, {
        get: (_, prop) => this.attrs.get("data-" + String(prop).replace(/[A-Z]/g, c => "-" + c.toLowerCase())),
        set: (_, prop, val) => { this.attrs.set("data-" + String(prop).replace(/[A-Z]/g, c => "-" + c.toLowerCase()), String(val)); return true; },
      });
    }
    get parentElement() { return this.parentNode; }
    get id() { return this.attrs.get("id") || ""; }
    set id(v) { if (v) this.attrs.set("id", String(v)); else this.attrs.delete("id"); }
    get className() { return this.attrs.get("class") || ""; }
    set className(v) { if (v) this.attrs.set("class", String(v)); else this.attrs.delete("class"); }
    get hidden() { return this.attrs.has("hidden"); }
    set hidden(v) { if (v) this.attrs.set("hidden", ""); else this.attrs.delete("hidden"); }
    get open() { return this.attrs.has("open"); }
    set open(v) { if (v) this.attrs.set("open", ""); else this.attrs.delete("open"); }
    get children() { return this.nodes.filter(n => n instanceof El); }
    get childElementCount() { return this.children.length; }
    get textContent() { return this.nodes.map(n => (typeof n === "string" ? n : n.textContent)).join(""); }
    set textContent(v) {
      if (this.contains(this.ownerDocument.activeElement)) this.ownerDocument.activeElement = this.ownerDocument.body;
      this.nodes = v === "" || v === null || v === undefined ? [] : [String(v)];
    }
    getAttribute(name) { const k = name.toLowerCase(); return this.attrs.has(k) ? this.attrs.get(k) : null; }
    hasAttribute(name) { return this.attrs.has(name.toLowerCase()); }
    setAttribute(name, val) { this.attrs.set(name.toLowerCase(), String(val)); }
    appendChild(node) {
      if (node instanceof El) node.parentNode = this;
      this.nodes.push(node);
      return node;
    }
    contains(other) {
      let cur = other;
      while (cur) { if (cur === this) return true; cur = cur.parentNode; }
      return false;
    }
    closest(sel) {
      let cur = this;
      while (cur) { if (matches(cur, sel)) return cur; cur = cur.parentNode; }
      return null;
    }
    focus() { this.ownerDocument.activeElement = this; }
    scrollIntoView() {}
    click() { this.ownerDocument._dispatch("click", this); }
    addEventListener() {}
    querySelectorAll(sel) {
      const out = [];
      const walk = node => {
        for (const child of node.children) {
          if (matches(child, sel)) out.push(child);
          walk(child);
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    // Reserialize boolean attributes with ="" like browsers so naive innerHTML === html fails.
    get innerHTML() { return this.nodes.map(n => (typeof n === "string" ? n : n.outerHTML)).join(""); }
    get outerHTML() {
      const attrStr = [...this.attrs.entries()].map(([k, v]) => ` ${k}="${v}"`).join("");
      return VOID.has(this.tagName) ? `<${this.tagName}${attrStr}>` : `<${this.tagName}${attrStr}>${this.innerHTML}</${this.tagName}>`;
    }
    set innerHTML(html) {
      this._writes += 1;
      if (this.contains(this.ownerDocument.activeElement)) this.ownerDocument.activeElement = this.ownerDocument.body;
      this.nodes = [];
      const stack = [this];
      const tagRe = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9_-]+)\s*>|<([a-zA-Z0-9_-]+)((?:\s+[a-zA-Z0-9_:-]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*)\/?>|([^<]+)/g;
      let m;
      while ((m = tagRe.exec(String(html || "")))) {
        const cur = stack[stack.length - 1];
        if (m[4] !== undefined) {
          cur.appendChild(m[4]);
        } else if (m[1]) {
          const close = m[1].toLowerCase();
          for (let i = stack.length - 1; i > 0; i -= 1) {
            if (stack[i].tagName === close) { stack.length = i; break; }
          }
        } else if (m[2]) {
          const tag = m[2].toLowerCase();
          const el = new El(tag, this.ownerDocument, parseAttrs(m[3] || ""));
          cur.appendChild(el);
          if (!VOID.has(tag) && !m[0].endsWith("/>")) stack.push(el);
        }
      }
    }
  }

  doc.body = new El("body", doc);
  doc.activeElement = doc.body;
  doc.body.innerHTML = [
    '<header><div id="chips"></div><span id="last-refresh">Loading…</span><button id="refresh-retry" hidden></button></header>',
    '<main id="main"><section id="projects"><span id="projects-age"></span><p id="projects-status"></p>',
    '<nav id="project-picker" hidden></nav>',
    '<details id="project-sources" hidden><summary id="project-sources-label">Monitor sources</summary><div id="project-source-readings"></div></details>',
    '<div id="projects-live">Loading…</div><div id="projects-content" hidden></div></section>',
    '<section id="blockers"><div id="planning-top-blockers"></div>',
    '<details id="ready-now" hidden><summary id="ready-now-summary"></summary><div id="ready-now-body"></div></details>',
    '<details id="blocked-issues" hidden><summary id="blocked-issues-summary"></summary><div id="blocked-issues-body"></div></details>',
    '<details id="other-repos" hidden><summary id="other-repos-summary"></summary><div id="other-repos-body"></div></details>',
    '</section></main>',
  ].join("");
  return doc;
}

"""


def test_repeated_dashboard_links_need_distinct_focus_keys_on_refresh():
    """Unkeyed links, or keys that change with the reading, lose focus on redraw or hand it to another row."""
    from lu_machinery.common.repo_root import machinery_path

    harness = _MONITOR_DOM + r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require("./machinery.js");
const doc = global.document = makeDom(), box = doc.getElementById("projects-live");
const url = "https://github.com/ex/kd/issues/5";
const rows = [1, 2].map(id => ({id, link: url,
  links: [{url, label: "Issue"}, {url, label: "Context"}],
  issues: [{url, ref: "#5", repo: "ex/kd", number: 5, name: "Goal"}], evidence: [{url, text: "Proof"}],
  ref: "ex/kd#" + id, blocked_by: ["ex/kd#5"],
  task_id: "job-" + id, ticket: "ex/kd#5", stage: "run", drill: {task_id: "job-" + id}, work_link: {url, label: "#5"}}));
const samples = {
  prompts: () => [surprise({title: "A walk", project: "shop", link: "https://example.org/a", status: "finished", models: []}),
    surprise({title: "A map", project: "shop", link: "https://example.org/b", status: "finished", models: []})],
  journal: () => [renderChips({journal: {availability: "available", total: 2, entries: rows}}, 1),
    rows.map(r => renderEntry(r, new Map(), false)).join("")],
  news: () => [renderChips({news: {availability: "available", total: 2, entries: [{urgency: "urgent"}]}}),
    rows.map(r => renderEntry(r, new Map())).join("")],
  routing: () => {
    state.data = {recent: {status: "ok", as_of: new Date().toISOString(), counts: {brief: {substitutions: 1}}}};
    return [chips(), rows.map(workCell).join(""), rows.map(r => laneRow(r.task_id, "", {substitutions: 1})).join("")];
  },
  comms: () => [renderChips({broken: {}})],
  telemetry: () => {
    state.errorsDoc = {result: {monitor: {}}, denominators: {log_complete: false}};
    const health = renderChips();
    state.errorsDoc = {result: {failures: []}};
    state.capacityDoc = {result: {state: "unknown"}};
    return [health, renderChips(), rows.map(r => renderWorkRow(r) + renderRefusedRow(r)
      + renderWorkRow({...r, stage: "ci", drill: {pr: 5, head_sha: r.task_id}})
      + renderWorkRow({...r, stage: "merge_group", drill: {pr: 5, task_id: "job", run_id: r.id, run_attempt: 1}})).join("")];
  },
  subscriptions: () => [subscriptionChips({providers: [{accounts: [{unspent_headroom: {status: "runs_out"}}]}]},
    {accounts: [{logged_in: false}]}).join("")],
  projects: () => {
    const model = buildPageModel({
      milestones: {data: {status: "ok", age_seconds: 10, repositories: [
        {key: "kd", name: "KubeDojo", repository: "ex/kd", private: false, status: "ok", milestones: []},
        {key: "lu", name: "Learn Ukrainian", repository: "ex/lu", private: false, status: "ok", milestones: []},
      ]}, reading: null, error: null, refused: false, settled: true},
      coordinators: {data: {registry_available: true, coordinators: []}, reading: null, error: null, refused: false, settled: true},
      pullRequests: {data: {status: "ok", repositories: [{key: "lu", name: "Learn Ukrainian", private: false, status: "ok", open_total: 1,
        pull_requests: [{number: 1, title: "feat(a1): lesson 1", url: "https://github.com/ex/lu/pull/1", created_at: "2030-01-15T10:00:00Z"}]}]},
        reading: {url: "/api/git/pull-requests?view=monitor", data: {status: "ok", repositories: [{status: "ok"}]}, ageHeader: "10", boundHeader: "210"},
        error: null, refused: false, settled: true},
      brief: {data: null, reading: null, error: null, refused: false, settled: false},
      planning: {data: null, reading: null, error: null, refused: false, settled: false},
    }, Date.parse("2030-01-15T12:00:00Z"));
    return [renderProjectsTableHtml(model), renderChangesSection(model).body];
  },
  retros: () => [renderDecisionRows(rows), renderDocuments({documents: rows.map(r => ({url: r.link, name: r.task_id}))})],
  index: () => [renderChips({running: {total: 1, state: "fresh"}, blocked: {total: 1}}),
    rows.map(r => Machinery.renderOwnerWait({...r, blocks: {public: r.issues}})).join(""),
    renderBriefMachinery({failures: {reporting_faults: 1, log_complete: false}}),
    renderBriefOwnerOrders({age_s: 0, total_unproven: 2, items: rows.map(r => ({...r, issues: {public: r.issues}}))})],
  fleet: () => [renderChips({owners: {}, workers: {}, comms: {}, seats: {}}),
    renderOwners({registry_available: true, coordinators: rows.map(r => ({id: r.task_id, name: r.task_id, milestone: r.issues[0]}))})],
  "pull-requests": () => [prChips({status: "ok"}).join("")],
  pages: () => {
    useRepository("ex/kd");
    // One page is public at the address that its steps give as proof, and one change is named by both steps.
    const steps = rows.map(r => ({id: r.task_id, status: "done", who: ["m"],
      proof: {url: "https://ex.org/p", path: "p.md", commit: "abcdef1", pr_number: 5}}));
    const pages = rows.map(r => ({kind: "a1", slug: r.task_id, title: "Page", steps, pull_requests: [{number: 5}],
      places: {public_site: {state: "public", public: true, url: "https://ex.org/p"}}}));
    const kinds = [{kind: "a1", title: "A1", plan_comparison: {merged_not_public_count: 1}}];
    return [renderList({pages}, {kind: "", state: "", text: ""}), renderPage({page: pages[0]}), renderPlan({kinds})];
  },
};
// The same links after their reading changed: planning gets partial, then unavailable; a run attempt is reported
// again, the last one with its outcome known.
const plan = {usable: true, complete: true, status: "ok", coverage: {}, blockedList: rows, readyList: rows};
const states = {
  telemetry: () => ["unknown", "failed"].map((last, ts) => ["failed", "cancelled", "unknown", last].map((variant, i) =>
    renderWorkRow({...rows[0], ts, stage: "merge_group", drill: {pr: 5, run_id: i + 1, run_attempt: 1}}, {variant})).join("")
    + renderWorkRow({...rows[0], ts, stage: "ci", drill: {pr: 5, head_sha: "head"}}, {variant: "unknown"})),
};
const lost = [];
for (const file of fs.readdirSync(".").filter(f => f.endsWith(".html"))) {
  const script = fs.readFileSync(file, "utf8").split("<script>")[1].split("</script>")[0];
  const sample = samples[file.slice(0, -5)];
  // New auto-refreshing pages must exercise their link renderers too.
  if (!sample) {
    assert.doesNotMatch(script, /createPanelRunner|replaceHtmlPreservingFocus/, file);
    continue;
  }
  const definitions = script.split(/\n(?:const runner =|const PANELS =|if \(DATA\)|bindTelemetryPage\(|startBrief\(|if \(typeof document === "object")/)[0];
  const run = fn => new Function("Machinery", "rows", "plan", definitions + "\nreturn (" + fn + ")()")(Machinery, rows, plan);
  const paint = value => Machinery.replaceHtmlPreservingFocus(box, value);
  const [first, ...later] = states[file.slice(0, -5)] ? run(states[file.slice(0, -5)]) : [];
  for (const html of later) {
    paint(html);
    for (const i of box.querySelectorAll("a").keys()) {
      paint(first);
      box.querySelectorAll("a")[i].focus();
      paint(html);
      const link = box.querySelectorAll("a")[i];
      if (doc.activeElement !== link) lost.push(file + " " + link.textContent + " when its reading changed");
    }
  }
  for (const html of run(sample)) {
    paint(html);
    const hrefs = box.querySelectorAll("a").map(a => a.getAttribute("href"));
    assert.ok(hrefs.length, file + " fixture rendered no links");
    for (const [i, href] of hrefs.entries()) {
      if (hrefs.indexOf(href) === hrefs.lastIndexOf(href)) continue;
      paint(html);
      const link = box.querySelectorAll("a")[i];
      link.focus();
      paint(html);
      assert.ok(doc.activeElement === link, file + " rewrote unchanged content");
      // Even one missing key is a bug. Prepend an unkeyed twin and let the real matcher decide.
      paint('<a href="' + href + '">New</a>' + html);
      if (doc.activeElement !== box.querySelectorAll("a")[i + 1]) lost.push(file + " " + link.textContent);
    }
  }
}
assert.deepEqual(lost, []);
"""
    result = subprocess.run(
        ["node", "-e", harness], cwd=machinery_path("api/dashboards"), text=True,
        capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("page", ["journal", "routing"])
def test_refresh_does_not_move_focus_to_another_row_with_the_same_link(page):
    from lu_machinery.common.repo_root import machinery_path

    dashboards = machinery_path("api/dashboards")
    script = (dashboards / f"{page}.html").read_text().split("<script>", 1)[1]
    script = script.split("function renderJournal" if page == "journal" else "function fillPoolFilter", 1)[0]
    harness = _MONITOR_DOM + r"""
const assert = require("node:assert/strict");
const [machineryPath, page] = process.argv.slice(1);
const Machinery = require(machineryPath);
const doc = global.document = makeDom();
const section = doc.getElementById("projects-live").parentElement;
section.innerHTML = '<h2>Rows</h2><div id="rows"></div>';
const box = doc.getElementById("rows");
const render = new Function("Machinery", require("node:fs").readFileSync(0, "utf8")
  + (page === "journal" ? "\nreturn renderEntry;" : "\nreturn decisionRow;"))(Machinery);
function row(id) {
  const started = "2030-01-15T12:00:00Z";
  if (page === "journal") return render({id, occurred_at: started, type: "note",
    links: [{url: "https://github.com/ex/kd/issues/5", label: "Ticket"}]}, new Map(), false);
  return "<tr>" + render({task_id: "job-" + id, started_at: started, ticket: "ex/kd#5"}).join("") + "</tr>";
}
const refresh = ids => Machinery.replaceHtmlPreservingFocus(box, ids.map(row).join(""));
refresh([2, 1]);
box.querySelectorAll("a")[1].focus();
refresh([3, 2, 1]);
assert.ok(doc.activeElement === box.querySelectorAll("a")[2], "focus moved on prepend");
refresh([4, 3, 2]);
assert.ok(doc.activeElement === section.querySelector("h2"), "removing a row lost the section");
"""
    result = subprocess.run(
        ["node", "-e", harness, str(dashboards / "machinery.js"), page],
        input=script, text=True, capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_ambiguous_links_cannot_steal_focus_when_a_row_appears_or_disappears():
    from lu_machinery.common.repo_root import machinery_path

    harness = _MONITOR_DOM + r"""
const assert = require("node:assert/strict");
const Machinery = require(process.argv[1]);
const doc = global.document = makeDom(), box = doc.getElementById("projects-live");
const link = '<a href="/projects">Details</a>';
const refresh = count => Machinery.replaceHtmlPreservingFocus(box, link.repeat(count));
refresh(1);
box.querySelector("a").focus();
refresh(2);
assert.ok(doc.activeElement === doc.body, "an ambiguous new link took focus");
box.querySelector("a").focus();
refresh(1);
assert.ok(doc.activeElement === doc.body, "the only remaining link took focus");
"""
    subprocess.run(["node", "-e", harness, str(machinery_path("api/dashboards/machinery.js"))], check=True, timeout=15)


def test_projects_detail_navigation_way_back_reload_and_live_refresh() -> None:
    """Defect class: clicking a project, area, or change group fails to open its detail view, the way back
    fails to restore overview/scroll/focus, reloading directly on a detail view breaks before or after fetches
    settle, a live 30s refresh rewrites unchanged DOM or drops focus, or a 1s clock tick fails to transition
    an old reading without reload."""
    from lu_machinery.common.repo_root import machinery_path

    dashboards = machinery_path("api/dashboards")
    page = (dashboards / "projects.html").read_text(encoding="utf-8")
    script = page.split('<script src="/machinery.js"></script>', 1)[1].split("<script>", 1)[1].split("</script>", 1)[0]
    machinery_js = str(dashboards / "machinery.js")

    harness = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const [machineryPath] = process.argv.slice(1);
const pageScript = fs.readFileSync(0, "utf8");
const Machinery = require(machineryPath);

""" + _MONITOR_DOM + r"""
function makeProjectsDom() {
  const doc = makeDom();
  doc.body.innerHTML = [
    '<header class="machinery-topbar"><nav id="machinery-nav"></nav><span id="last-refresh">Loading…</span><button id="refresh-retry" hidden>Retry</button></header>',
    '<main id="main">',
    '  <div id="projects-overview">',
    '    <div id="projects-notice" hidden></div>',
    '    <section id="projects"><h2 id="projects-heading">Projects</h2><p id="projects-status"></p><div id="projects-table-content">Loading…</div></section>',
    '    <section id="changes"><h2 id="changes-heading">Changes</h2><div id="changes-meta"></div><div id="changes-content">Loading…</div></section>',
    '  </div>',
    '  <div id="projects-detail" hidden></div>',
    '</main>',
  ].join("");
  // Enhance Element.addEventListener / removeEventListener / closest for createDetailRouter.
  const proto = Object.getPrototypeOf(doc.body);
  if (!proto.closest) {
    proto.closest = function closest(sel) {
      let cur = this;
      while (cur) {
        if (matches(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    };
  }
  const origAdd = proto.addEventListener;
  proto.addEventListener = function addEventListener(type, fn) {
    this._listeners = this._listeners || new Map();
    if (!this._listeners.has(type)) this._listeners.set(type, new Set());
    this._listeners.get(type).add(fn);
    if (origAdd) origAdd.call(this, type, fn);
  };
  proto.removeEventListener = function removeEventListener(type, fn) {
    this._listeners?.get(type)?.delete(fn);
  };
  proto.dispatchClick = function dispatchClick() {
    const ev = {target: this, prevented: false, preventDefault() { this.prevented = true; }};
    let cur = this;
    const chain = [];
    while (cur) { chain.push(cur); cur = cur.parentNode; }
    for (const fn of doc._listeners?.get("click") || []) fn(ev);
    for (const node of chain) {
      for (const fn of node._listeners?.get("click") || []) fn(ev);
    }
    return ev;
  };
  doc._listeners = new Map();
  doc.addEventListener = (type, fn) => {
    if (!doc._listeners.has(type)) doc._listeners.set(type, new Set());
    doc._listeners.get(type).add(fn);
  };
  doc.removeEventListener = (type, fn) => { doc._listeners.get(type)?.delete(fn); };
  doc.contains = node => {
    let cur = node;
    while (cur) { if (cur === doc.body) return true; cur = cur.parentNode; }
    return false;
  };
  return doc;
}

const msPayload = {
  status: "ok", age_seconds: 30, stale: false, observed_at: "2030-01-15T13:59:30Z",
  monitor: {status: "ok", reason: null, projects: [
    {key: "kd", name: "KubeDojo", accent: "#4198db", sources: ["pull_requests"]},
    {key: "lu", name: "Learn Ukrainian", accent: "#e7ac32", sources: ["owner_waits"]},
  ]},
  repositories: [
    {key: "kd", monitor_key: "kd", name: "KubeDojo", repository: "ex/kd", private: false, status: "ok", stale: false, age_seconds: 30,
     milestones: [{number: 1, title: "KD Goal", open_issues: 1, closed_issues: 2, issues_status: "ok", issues: []}]},
    {key: "lu", monitor_key: "lu", name: "Learn Ukrainian", repository: "ex/lu", private: false, status: "ok", stale: false, age_seconds: 30,
     milestones: [{number: 2, title: "LU Goal", open_issues: 2, closed_issues: 4, issues_status: "ok", issues: []}]},
  ],
  history: {status: "ok", age_seconds: 60, stale: false, stale_after_seconds: 5400, utc_day: "2030-01-15", repositories: []},
};
const areasPayload = {
  schema_version: "coordinator-status.v1", registry_available: true, reporting_policy_available: true,
  coordinators: [
    {id: "epic:7994", name: "A1 lessons", answers_for: "A1 lesson builds", owner_label: "claude", model: "claude-opus-4-6",
     state: "running", owner_state: "works", waits: [], waits_state: "none", workers: [], workers_complete: true,
     results_24h: {status: "ok", complete: true, finished_jobs: 3, failed_jobs: 0, merged_prs_count: 1, merged_prs: []}},
  ],
};
const prsPayload = {
  status: "ok", observed_at: "2030-01-15T13:59:00Z", coverage_partial: false,
  repositories: [
    {key: "lu", monitor_key: "lu", name: "Learn Ukrainian", repository: "ex/lu", private: false, status: "ok", open_total: 1,
     pull_requests: [{number: 101, title: "[hold] feat(a1): ramp", url: "https://github.com/ex/lu/pull/101",
       task_reference: null, draft: false, held: true, created_at: "2030-01-14T10:00:00Z", merge_state: "clean", ci: "success", review: "pending", queue: null}]},
  ],
};
const briefPayload = {
  schema_version: "monitor-brief.v1", generated_at: "2030-01-15T13:59:50Z",
  running: {source: "task_store", state: "fresh", age_s: 10, bound_s: 60, total: 1, waiting: 0,
    items: [{task_id: "t1", agent: "codex", project: "Learn Ukrainian", repository: "lu", title: "Write lesson 10", private: false, state: "running", started_at: "2030-01-15T13:30:00Z"}]},
};
const planningPayload = {issues: {status: "ok", workers: "ok", age_s: 20, coverage: {dependency_unknown: 0}, blockers: [], ready: [], blocked: []}};

async function flush() { for (let i = 0; i < 12; i += 1) await Promise.resolve(); }
function resp(obj, age = "30", bound = "420") {
  const hdrs = new Map([["x-snapshot-age-s", age], ["x-snapshot-stale-after-s", bound], ["x-snapshot-state", "fresh"], ["x-snapshot-served-at", "2030-01-15T13:59:30Z"]]);
  return {ok: true, status: 200, headers: {get: k => hdrs.get(String(k).toLowerCase()) ?? null}, async text() { return JSON.stringify(obj); }};
}

function makeWin(initialHash = "") {
  const listeners = new Map();
  const historyStack = [initialHash];
  let idx = 0;
  let scrollY = 0;
  const win = {
    scrollY: 0,
    scrollTo(_x, y) { scrollY = y; win.scrollY = y; },
    location: {
      pathname: "/projects", search: "",
      get hash() { return historyStack[idx] || ""; },
      set hash(v) {
        const next = v ? (v.startsWith("#") ? v : "#" + v) : "";
        historyStack.splice(idx + 1);
        historyStack.push(next);
        idx = historyStack.length - 1;
        for (const fn of listeners.get("hashchange") || []) fn();
      },
    },
    history: {
      get length() { return historyStack.length; },
      replaceState(_s, _t, url) {
        const h = String(url).includes("#") ? String(url).slice(String(url).indexOf("#")) : "";
        historyStack[idx] = h;
      },
      back() {
        if (idx > 0) {
          idx -= 1;
          for (const fn of listeners.get("hashchange") || []) fn();
        }
      },
    },
    addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); },
    removeEventListener(type, fn) { listeners.get(type)?.delete(fn); },
  };
  return win;
}

async function boot(initialHash = "", failUrl = null) {
  const doc = makeProjectsDom();
  const win = makeWin(initialHash);
  const store = new Map();
  global.sessionStorage = {
    getItem: k => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: k => store.delete(k),
  };
  const pending = [];
  const fakeFetch = url => new Promise((resolve, reject) => pending.push({url: String(url), resolve, reject}));
  const resolveAll = async () => {
    while (pending.length) {
      const req = pending.shift();
      if (failUrl && req.url.startsWith(failUrl)) { req.reject(new Error("HTTP 503")); continue; }
      if (req.url.startsWith("/api/milestones")) req.resolve(resp(msPayload, "30", "420"));
      else if (req.url.startsWith("/api/session-streams/v1/coordinators")) req.resolve(resp(areasPayload, "10", "60"));
      else if (req.url.startsWith("/api/git/pull-requests")) req.resolve(resp(prsPayload, "20", "210"));
      else if (req.url.startsWith("/api/monitor/brief")) req.resolve(resp(briefPayload, "10", "60"));
      else if (req.url.startsWith("/api/fleet/model-stats/planning")) req.resolve(resp(planningPayload, "20", "420"));
      else req.resolve(resp({}));
    }
    await flush();
  };
  global.document = doc; global.window = win; global.location = win.location; global.fetch = fakeFetch;
  const api = new Function("Machinery", "document", "window", "location", "fetch", "setInterval", "setTimeout",
    pageScript + "\nreturn {detailRouter, refreshAllSources, tickClock, sourcesState};")(
    Machinery, doc, win, win.location, fakeFetch, () => 0, () => 0,
  );
  await flush();
  return {doc, win, api, resolveAll};
}

(async () => {
  // 1. Overview -> project detail -> area detail -> Back -> project detail -> Back -> overview (restoring scrollY & focus).
  const s1 = await boot("");
  await s1.resolveAll();
  const overview = s1.doc.getElementById("projects-overview");
  const detail = s1.doc.getElementById("projects-detail");
  assert.equal(overview.hidden, false);
  assert.equal(detail.hidden, true);

  s1.win.scrollY = 240;
  const luLink = s1.doc.querySelector('a[href="/projects#project/lu"]');
  assert.ok(luLink, "Learn Ukrainian project link rendered; got: " + s1.doc.getElementById("projects-table-content").innerHTML);
  luLink.dispatchClick();
  s1.win.location.hash = "#project/lu";
  assert.equal(overview.hidden, true);
  assert.equal(detail.hidden, false);
  assert.match(detail.innerHTML, /Learn Ukrainian/);
  assert.match(detail.innerHTML, /A1 lessons/);

  // Navigate deeper into area detail
  const areaLink = detail.querySelector('a[href="/projects#area/epic%3A7994"]');
  assert.ok(areaLink, "Area link rendered in project detail");
  s1.win.location.hash = "#area/epic%3A7994";
  assert.match(detail.innerHTML, /claude-opus-4-6/);

  // Way back #1: area -> project
  detail.querySelector("[data-detail-back]").dispatchClick();
  assert.equal(s1.win.location.hash, "#project/lu");
  assert.match(detail.innerHTML, /Learn Ukrainian/);

  // Way back #2: project -> overview, restoring scrollY and focus
  detail.querySelector("[data-detail-back]").dispatchClick();
  assert.equal(s1.win.location.hash, "");
  assert.equal(overview.hidden, false);
  assert.equal(detail.hidden, true);
  assert.equal(s1.win.scrollY, 240);
  assert.equal(s1.doc.activeElement, luLink);

  // 2. Reload directly on a project detail, area detail, and change-group detail.
  for (const [hash, expected] of [
    ["#project/lu", /Learn Ukrainian/],
    ["#area/epic%3A7994", /claude-opus-4-6/],
    ["#change/lu--lessons", /A1: Ramp/],
  ]) {
    const r = await boot(hash);
    const det = r.doc.getElementById("projects-detail");
    assert.equal(det.hidden, false, `detail visible while loading ${hash}`);
    assert.match(det.innerHTML, /Loading/, `loading state shown before fetch settles for ${hash}`);
    await r.resolveAll();
    assert.match(det.innerHTML, expected, `detail rendered after reload on ${hash}`);
    det.querySelector("[data-detail-back]").dispatchClick();
    assert.equal(r.doc.getElementById("projects-overview").hidden, false, `back from reloaded ${hash} returns to overview`);
  }

  // 3. Reload directly on detail when its source is unreadable shows explicit error, never "not found".
  const failRun = await boot("#change/lu--lessons", "/api/git/pull-requests");
  await failRun.resolveAll();
  assert.match(failRun.doc.getElementById("projects-detail").innerHTML, /Waiting changes could not be read/);

  // 4. Live 1-second clock tick transitions fresh -> old reading without reload, never showing bare "stale".
  let fakeMono = 1000;
  Object.defineProperty(global, "performance", {configurable: true, value: {now: () => fakeMono}});
  const s4 = await boot("");
  await s4.resolveAll();
  assert.equal(s4.doc.getElementById("projects-notice").hidden, true);
  fakeMono += 500 * 1000;
  const futureNow = Date.now() + 500 * 1000;
  s4.api.tickClock(futureNow);
  assert.equal(s4.doc.getElementById("projects-notice").hidden, false);
  const noticeHtml = s4.doc.getElementById("projects-notice").innerHTML;
  assert.match(noticeHtml, /Counted .*\. New numbers come in about half a minute\./);
  assert.doesNotMatch(noticeHtml, /\bstale\b/i);

  console.log("Projects navigation, reload, and live clock checks passed");
})().catch(err => { console.error(err); process.exit(1); });
"""
    ran = subprocess.run(
        ["node", "-e", harness, machinery_js],
        input=script, capture_output=True, text=True, check=False, timeout=15,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert ran.stdout.strip() == "Projects navigation, reload, and live clock checks passed", ran.stdout + ran.stderr


def test_warm_milestones_refreshes_hourly_history_and_respects_hourly_guard(tmp_path, monkeypatch) -> None:
    """Defect class: warm_milestones skips hourly history so home-only brief Delivered goes stale/unknown,
    or ignores _history_needs_refresh and over-polls GitHub within the hour."""
    from datetime import UTC, datetime

    from lu_machinery.api import state_helpers

    ctx = fixture_context(tmp_path)
    state_helpers.cache_invalidate()
    now = datetime(2030, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(milestones, "_utc_now", lambda: now)
    monkeypatch.setattr(milestones, "confirmed_public_by_key", lambda _ctx: frozenset({("pub", "fixture/pub")}))

    scheduled: list[tuple[str, float]] = []
    monkeypatch.setattr(
        milestones,
        "schedule_cache_refresh",
        lambda key, ttl, _fn: scheduled.append((str(key), float(ttl))),
    )

    # Empty caches: warm_milestones schedules both milestones and hourly history.
    milestones.warm_milestones(ctx)
    assert any("milestones" in k and "history" not in k for k, _ in scheduled)
    assert any("milestones_history" in k and ttl == milestones.HISTORY_REFRESH_SECONDS for k, ttl in scheduled)

    # Seed fresh same-day history and fresh milestones: warm_milestones schedules neither.
    ms_key = state_helpers.ctx_scoped_ttl_key(ctx, "milestones")
    hist_key = state_helpers.ctx_scoped_ttl_key(ctx, "milestones_history")
    confirmed = frozenset({("pub", "fixture/pub")})
    state_helpers.cache_get_or_compute(
        ms_key, milestones.REFRESH_SECONDS,
        lambda: {"status": "ok", "observed_at": now.isoformat(), "repositories": [], "_confirmed_public_pairs": confirmed},
    )
    state_helpers.cache_get_or_compute(
        hist_key, milestones.HISTORY_REFRESH_SECONDS,
        lambda: {"status": "ok", "observed_at": now.isoformat(), "utc_day": "2030-06-15", "repositories": [], "_confirmed_public_pairs": confirmed},
    )
    scheduled.clear()
    milestones.warm_milestones(ctx)
    assert scheduled == []

    # UTC day rollover triggers hourly history refresh even within the TTL window.
    monkeypatch.setattr(milestones, "_utc_now", lambda: datetime(2030, 6, 16, 0, 1, tzinfo=UTC))
    milestones.warm_milestones(ctx)
    assert len(scheduled) == 1 and "milestones_history" in scheduled[0][0]
    state_helpers.cache_invalidate()


def test_history_limits_finish_busy_repo_and_isolate_slow_repo(monkeypatch) -> None:
    """Defect class (#2526 / #2598 B3): a 12-page repository at 2s/page (24s total) hits the old 20s repo
    timeout, a >20-page repository hits the old 20-page cap, the history page timeout falls back to 5s,
    extra page reads occur, or a slow repository timing out holds up sibling repositories or current goals."""
    import threading
    from datetime import UTC, datetime

    now = datetime(2030, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(milestones, "_utc_now", lambda: now)
    local_clock = threading.local()

    def fake_monotonic() -> float:
        if not hasattr(local_clock, "t"):
            local_clock.t = 1000.0
        return local_clock.t

    monkeypatch.setattr(milestones.time, "monotonic", fake_monotonic)

    repos = {
        "machinery": FleetRepo("machinery", "fixture/machinery", "machinery", "public-sibling"),
        "high-volume": FleetRepo("high-volume", "fixture/high-volume", "high-volume", "public-sibling"),
        "slow-repo": FleetRepo("slow-repo", "fixture/slow-repo", "slow-repo", "public-sibling"),
        "small-repo": FleetRepo("small-repo", "fixture/small-repo", "small-repo", "public-sibling"),
    }
    confirmed = frozenset((k, f"fixture/{k}") for k in repos)
    seen_timeouts: dict[str, list[float]] = {k: [] for k in repos}

    class PagedCache:
        def get_json(self, path, *, timeout):
            key = path.split("/")[2]
            seen_timeouts[key].append(timeout)
            if "state=closed" not in path:
                rows = [{"number": 1, "state": "open", "title": f"Goal {key}", "open_issues": 2, "closed_issues": 3}] if "/milestones?" in path else []
                return RestResult(200, rows, None, None, False)
            if key == "slow-repo":
                # Exceed per-repository history deadline on page 1 so _read_pages itself times out.
                local_clock.t = fake_monotonic() + 200.0
                return RestResult(200, [], None, "repos/fixture/slow-repo/issues?state=closed&page=2", False)
            if key == "small-repo":
                local_clock.t = fake_monotonic() + 1.0
                return RestResult(200, [
                    {"number": 10, "state": "closed", "title": "Small PR", "closed_at": "2030-06-15T10:00:00Z",
                     "pull_request": {"merged_at": "2030-06-15T10:00:00Z"}},
                ], None, None, False)
            page = int(path.split("&page=")[-1]) if "&page=" in path else 1
            if key == "machinery":
                # Case 1: 12 pages at 2s/page (24s total > old 20s deadline, <= old 20-page cap).
                local_clock.t = fake_monotonic() + 2.0
                limit = 12
            else:
                # Case 2 (high-volume): 24 pages at 0.5s/page (12s total <= old 20s deadline, > old 20-page cap).
                local_clock.t = fake_monotonic() + 0.5
                limit = 24
            next_link = f"repos/fixture/{key}/issues?state=closed&page={page + 1}" if page < limit else None
            row = {
                "number": 1000 + page, "state": "closed", "title": f"{key} PR {page}",
                "closed_at": "2030-06-15T11:00:00Z" if page == 1 else "2030-06-10T11:00:00Z",
                "pull_request": {"merged_at": "2030-06-15T11:00:00Z" if page == 1 else "2030-06-10T11:00:00Z"},
            }
            return RestResult(200, [row], None, next_link, False)

    monkeypatch.setattr(milestones, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(milestones, "shared_cache", PagedCache)

    hist = milestones.collect_history(confirmed=confirmed)
    by_key = {row["key"]: row for row in hist["repositories"]}
    assert by_key["machinery"]["status"] == "ok"
    assert by_key["machinery"]["covered"] is True
    assert by_key["machinery"]["rest_reads"] == 12
    assert by_key["machinery"]["landed_24h_total"] == 1
    assert len(seen_timeouts["machinery"]) == 12
    # Proves history page timeout actually reaches get_json (not the 5.0s default).
    assert seen_timeouts["machinery"][0] == milestones.HISTORY_PAGE_TIMEOUT_SECONDS
    assert seen_timeouts["machinery"][0] > 5.0

    assert by_key["high-volume"]["status"] == "ok"
    assert by_key["high-volume"]["covered"] is True
    assert by_key["high-volume"]["rest_reads"] == 24
    assert by_key["high-volume"]["landed_24h_total"] == 1
    assert len(seen_timeouts["high-volume"]) == 24

    assert by_key["small-repo"]["status"] == "ok"
    assert by_key["small-repo"]["covered"] is True
    assert by_key["small-repo"]["landed_24h_total"] == 1

    assert by_key["slow-repo"]["status"] == "unknown"
    assert by_key["slow-repo"]["reason"] == "github_timeout"
    assert by_key["slow-repo"]["covered"] is False

    # Current goals are collected independently and succeed even when slow-repo timed out on history.
    cur = milestones.collect_milestones(confirmed=confirmed)
    assert cur["status"] == "ok"
    assert all(row["status"] == "ok" and row["milestones"][0]["open_issues"] == 2 for row in cur["repositories"])



_GOAL_SLUG = "fixture/goal"


class _GoalFleet:
    """The stored collections of one project with a marked goal, each filled by its real collector."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from lu_machinery.api import planning
        from lu_machinery.orchestration import fleet_repos

        self.monkeypatch, self.ctx, self.planning = monkeypatch, fixture_context(tmp_path), planning
        self.now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
        self.milestones = [self.milestone(16, "Goal: Ship the routes"), self.milestone(17, "Later work")]
        # GitHub's own milestone counters include pull requests: 37 of 38 here against 2 of 4 issues.
        self.open_issues = [self.issue(1, 16), self.issue(2, 16), self.issue(3, 17)]
        self.closed: list[dict] = []
        self.totals = {16: (2, 2), 17: (1, 0)}
        self.dependencies: dict = {}
        self.unresolved: set = set()
        self.planned = {1, 2, 3}
        self.rest_paths: list[str] = []
        self.queries: list[str] = []
        self.milestones_complete = self.issues_complete = True
        self.registry = tmp_path / "fleet.yaml"
        self.registry.write_text("""
repos:
  kube-dojo:
    default: true
    role: public-content
    local_name: goal-project
    github: fixture/goal
    goal_status: true
    monitor: {key: kd, name: KubeDojo, accent: "#4198db", sources: [pull_requests]}
  secret:
    role: private-infra
    local_name: secret
    github: fixture/secret
    goal_status: true
    monitor: {key: pv, name: SECRET, accent: "#4198db", sources: [milestones]}
""", encoding="utf-8")
        monkeypatch.setattr(fleet_repos, "_CONFIG_PATH", self.registry)
        monkeypatch.setattr(milestones, "_utc_now", lambda: self.now)
        monkeypatch.setattr(milestones, "_read_pages", self._pages)
        monkeypatch.setattr(git_hygiene_router.github_client, "run", self._graphql)
        self.workers = ({_GOAL_SLUG: 2, "fixture/secret": 5}, 4.0)
        monkeypatch.setattr(git_hygiene_router, "active_snapshot", lambda _ctx: SimpleNamespace(
            read_stored=lambda **_k: ({"live_by_repository": self.workers[0]}, self.workers[1])))

    @staticmethod
    def milestone(number: int, description: str) -> dict:
        return {"number": number, "state": "open", "title": f"M{number}", "description": description,
                "open_issues": 1, "closed_issues": 37}

    @staticmethod
    def issue(number: int, milestone: int | None, **extra) -> dict:
        return {"number": number, "state": "open", "title": f"Work {number}",
                "milestone": None if milestone is None else {"number": milestone}, **extra}

    def close(self, number: int, milestone: int | None, days_ago: int, clock: str = "12:00:00", **extra) -> None:
        from datetime import timedelta

        day = (self.now - timedelta(days=days_ago)).date().isoformat()
        self.closed.append(self.issue(number, milestone, **{"state": "closed", "closed_at": f"{day}T{clock}Z", **extra}))

    def _pages(self, path, *, stats, **_kwargs):
        stats["rest_reads"] += 1
        self.rest_paths.append(path)
        if "fixture/secret" in path:
            return ([{**self.milestone(9, "Goal: SECRET"), "title": "SECRET"}] if "/milestones?" in path
                    else [self.issue(90, 9, state="closed", closed_at=self.now.isoformat())]), True
        if "/milestones?" in path:
            return self.milestones, self.milestones_complete
        return (self.closed, True) if "state=closed" in path else (self.open_issues, self.issues_complete)

    def _graphql(self, args, **_kwargs):
        from types import SimpleNamespace

        query = args[-1]
        self.queries.append(query)

        def total(state: str, issues: int) -> dict:
            # Answers what the query asks for: any other connection also counts this goal's 34 pull requests.
            return {"totalCount": issues if f"{state}: issues(states: {state.upper()})" in query else issues + 34}

        nodes = [{"number": number, "open": total("open", opened), "closed": total("closed", closed)}
                 for number, (opened, closed) in self.totals.items()]
        # The second query asks for merge states by number, using the first page's landing candidates.
        prs = [
            {"number": n, "title": f"PR {n}", "isDraft": False, "createdAt": "2026-01-01T00:00:00Z",
             "headRefName": f"pr-{n}", "isCrossRepository": False, "mergeQueueEntry": None,
             "headRefOid": "abc", "headRef": None}
            for n in range(1, 4)
        ]
        if "mergeStateStatus" in query:
            states = {f"p{n}": {"number": n, "mergeStateStatus": "CLEAN"} for n in range(1, 4)}
            return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"r0": states, "r1": states}}))
        pulls = {"pullRequests": {"totalCount": len(prs), "nodes": prs}}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {
            "r0": {"nameWithOwner": _GOAL_SLUG, "isPrivate": False, **pulls,
                   "milestoneIssues": {"totalCount": len(nodes), "nodes": nodes}},
            "r1": {"nameWithOwner": "fixture/secret", "isPrivate": True, **pulls}}}))

    def collect(self) -> None:
        planning = self.planning
        fleet = git_hygiene_router.compute_pull_requests(self.ctx.roots.project_root, tasks_dir=self.ctx.roots.resolved_tasks_dir)
        state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(self.ctx), fleet)
        # One clock: the fleet reading stamps the real time, which the confirmation check compares with now.
        fleet["observed_at"] = self.now.isoformat()
        self.monkeypatch.setattr(git_hygiene_router.panel_values, "observation_age_s", lambda _value: 0.0)
        confirmed = git_hygiene_router.confirmed_public_by_key(self.ctx)
        snap = planning.IssueSnapshot(
            public=frozenset({_GOAL_SLUG}), aliases={_GOAL_SLUG: _GOAL_SLUG},
            issues={(_GOAL_SLUG, n): planning.Issue(f"Work {n}", "") for n in self.planned},
            dependencies={(_GOAL_SLUG, n): frozenset({(_GOAL_SLUG, d)}) for n, d in self.dependencies.items()},
            unresolved=frozenset((_GOAL_SLUG, n) for n in self.unresolved), repositories_read=1,
            key_by_slug={_GOAL_SLUG: "kube-dojo"}, observed_at=self.now.isoformat(), complete_repos=frozenset({_GOAL_SLUG}))
        for name, value in (
            (("milestones",), milestones.collect_milestones(confirmed=confirmed)),
            (("milestones_history",), milestones.collect_history(confirmed=confirmed)),
            (("planning", "issues", self.ctx.roots), snap),
        ):
            state_helpers.cache_set(state_helpers.ctx_scoped_ttl_key(self.ctx, *name), value)

    def payload(self) -> dict:
        stored = milestones.stored_milestones(self.ctx, schedule_refresh=False)
        return milestones.monitor_view(self.ctx, stored)

    def status(self) -> dict:
        self.collect()
        (project,) = self.payload()["project_status"]["projects"]
        return project


@pytest.fixture
def goal_fleet(tmp_path, monkeypatch):
    state_helpers.cache_invalidate()
    yield _GoalFleet(tmp_path, monkeypatch)
    state_helpers.cache_invalidate()


@pytest.mark.parametrize("flag", ["false", '"true"'])
def test_goal_status_requires_boolean_opt_in_even_for_kubedojo(goal_fleet, flag) -> None:
    """A disabled or malformed flag must not fetch or display the former hard-coded project."""
    fleet = goal_fleet
    settings = fleet.registry.read_text(encoding="utf-8").replace("goal_status: true", f"goal_status: {flag}", 1)
    fleet.registry.write_text(settings, encoding="utf-8")
    fleet.collect()
    assert fleet.payload()["project_status"]["projects"] == []
    assert all("milestoneIssues" not in query for query in fleet.queries)


def test_goal_status_omits_a_project_that_github_reports_private(goal_fleet) -> None:
    """A named project with a cached goal must disappear from goal status when GitHub reports it private."""
    fleet = goal_fleet
    fleet.collect()
    stored = state_helpers.cache_get_stored(git_hygiene_router._pull_requests_cache_key(fleet.ctx))
    assert stored is not None and isinstance(stored[0], dict)
    stored[0]["repositories"][0]["private"] = True
    assert fleet.payload()["project_status"]["projects"] == []


@pytest.mark.parametrize(("description", "reason"), [
    ("Later", "goal_not_marked"),
    (None, "github_unavailable"),
])
def test_goal_status_is_per_public_project_even_when_one_read_fails(goal_fleet, description, reason) -> None:
    """A second opt-in disappears, shows false zeros, or costs another request when its goal is unavailable."""
    fleet = goal_fleet
    fleet.registry.write_text(fleet.registry.read_text(encoding="utf-8") + """
  north:
    github: fixture/north
    local_name: north
    role: public-labs
    goal_status: true
    monitor: {key: nv, name: North, accent: "#123456", sources: [journal]}
  other:
    github: fixture/other
    local_name: other
    role: public-labs
    monitor: {key: ot, name: Other, accent: "#123456", sources: [milestones]}
""", encoding="utf-8")

    def pages(path, **kwargs):
        if "fixture/north" in path and "/milestones?" in path:
            kwargs["stats"]["rest_reads"] += 1
            fleet.rest_paths.append(path)
            if description is None:
                raise GitHubRestError("unavailable")
            return [fleet.milestone(16, description)], True
        return fleet._pages(path, **kwargs)

    def graphql(args, **kwargs):
        response = fleet._graphql(args, **kwargs)
        data = json.loads(response.stdout)["data"]
        for index, name in enumerate(("north", "other"), start=2):
            data[f"r{index}"] = {"nameWithOwner": f"fixture/{name}", "isPrivate": False,
                                 "pullRequests": {"totalCount": 1, "nodes": []}}
        response.stdout = json.dumps({"data": data})
        return response

    fleet.monkeypatch.setattr(milestones, "_read_pages", pages)
    fleet.monkeypatch.setattr(git_hygiene_router.github_client, "run", graphql)
    fleet.collect()
    view = fleet.payload()
    first, second = view["project_status"]["projects"]
    assert first["project_key"] == "kd" and first["done"]["value"] == {"closed": 2, "total": 4}
    assert second["project_key"] == "nv" and second["goal"]["reason"] == reason
    assert all(second[field]["value"] is None for field in ("goal", "done", "blocked", "pace"))
    assert "SECRET" not in json.dumps(view)
    query, merge_query = fleet.queries
    assert query.count("milestoneIssues:") == 2 and "milestoneIssues" not in merge_query
    assert "milestoneIssues" in query.split("r2:")[1].split("r3:")[0]
    assert "milestoneIssues" not in query.split("r1:")[1].split("r2:")[0]
    assert "milestoneIssues" not in query.split("r3:")[1]


def test_goal_status_counts_issues_only_from_the_reads_already_made(goal_fleet) -> None:
    """Defect class: done counts pull requests, a reading loses its source or clock, or the status costs a request."""
    for number, (milestone, days_ago) in enumerate([(16, 1), (16, 7), (16, 8), (16, 14)], start=40):
        goal_fleet.close(number, milestone, days_ago)
    status = goal_fleet.status()
    assert status["project_key"] == "kd"
    assert status["goal"]["value"] == {"number": 16, "title": "M16", "text": "Ship the routes",
                                       "url": f"https://github.com/{_GOAL_SLUG}/milestone/16"}
    assert status["done"]["value"] == {"closed": 2, "total": 4}
    assert status["blocked"]["value"] == 0  # A real zero is a number, not a gap.
    assert {k: status["pace"]["value"][k] for k in ("closed", "earlier", "recent")} == {"closed": 4, "earlier": 2, "recent": 2}
    assert status["in_progress"]["scope"] == "project"
    assert status["in_progress"]["open_pull_requests"]["value"] == 3
    assert status["in_progress"]["live_workers"]["value"] == 2
    readings = [status[k] for k in ("goal", "done", "blocked", "pace")] + [
        status["in_progress"][k] for k in ("open_pull_requests", "live_workers")]
    for reading in readings:
        assert reading["state"] == "ok" and reading["reason"] is None
        assert reading["observed_at"] and reading["expires_at"] and reading["source"]
    # Two milestone lists, one open-issue list, two history lists, and the fleet's own two GraphQL calls (the
    # repositories, then the merge states). The status adds none: its totals travel in the first.
    assert len(goal_fleet.rest_paths) == 5
    assert ["milestoneIssues" in query for query in goal_fleet.queries] == [True, False]
    goal_fleet.payload()
    assert len(goal_fleet.rest_paths) == 5 and len(goal_fleet.queries) == 2


@pytest.mark.parametrize(("descriptions", "complete", "state", "reason"), [
    (["Later", "goal: lower case"], True, "unknown", "goal_not_marked"),
    (["Goal: one", "  Goal: two"], True, "unknown", "goal_ambiguous"),
    (["Goal:   \nsecond line", "Later"], True, "unknown", "goal_text_empty"),
    (["Goal: one", "Later"], False, "partial", "milestone_page_limit"),
    (["Later", "Later"], False, "partial", "milestone_page_limit"),
])
def test_goal_is_named_only_when_exactly_one_milestone_states_it(goal_fleet, descriptions, complete, state, reason) -> None:
    """Defect class: a missing, second, empty or possibly unread marker still yields a goal and its numbers."""
    goal_fleet.milestones = [goal_fleet.milestone(16 + i, text) for i, text in enumerate(descriptions)]
    goal_fleet.milestones_complete = complete
    status = goal_fleet.status()
    assert (status["goal"]["value"], status["goal"]["state"], status["goal"]["reason"]) == (None, state, reason)
    for name in ("done", "blocked", "pace"):
        assert (status[name]["value"], status[name]["reason"]) == (None, "goal_unknown")
    if not complete:  # The issue list's own limit replaces the reason, not the gap.
        goal_fleet.issues_complete = False
        goal = goal_fleet.status()["goal"]
        assert (goal["value"], goal["state"], goal["reason"]) == (None, "partial", "issue_page_limit")


def test_blocked_is_unknown_unless_every_goal_issue_is_settled(goal_fleet) -> None:
    """Defect class: an unread dependency or sources that saw different issues are reported as zero blocked."""
    goal_fleet.dependencies = {1: 3}
    assert goal_fleet.status()["blocked"]["value"] == 1
    goal_fleet.unresolved = {2}  # Planning as a whole still reports ok.
    blocked = goal_fleet.status()["blocked"]
    assert (blocked["value"], blocked["reason"]) == (None, "goal_dependencies_unresolved")
    assert not any(type(part) is int for part in blocked.values())  # A gap carries no count: nothing ages it.
    goal_fleet.unresolved, goal_fleet.planned = set(), {1, 3}
    assert goal_fleet.status()["blocked"]["reason"] == "source_snapshots_differ"
    goal_fleet.planned, goal_fleet.totals = {1, 2, 3}, {16: (3, 2)}
    assert goal_fleet.status()["blocked"]["reason"] == "source_snapshots_differ"
    goal_fleet.totals = {17: (1, 0)}  # The goal moved after the fleet read.
    status = goal_fleet.status()
    assert (status["done"]["value"], status["done"]["reason"]) == (None, "goal_issue_totals_unavailable")


def test_pace_counts_this_goals_issues_on_completed_utc_days(goal_fleet, monkeypatch) -> None:
    """Defect class: pace counts pull requests, other goals, today or a fifteenth day, or fills an unread day with zero."""
    goal_fleet.close(50, 16, 1, "23:59:59")
    goal_fleet.close(51, 16, 14, "00:00:00")
    goal_fleet.close(52, 16, 0, "00:00:00")
    goal_fleet.close(53, 16, 15, "23:59:59")
    goal_fleet.close(54, 17, 2)
    goal_fleet.close(55, None, 2)
    goal_fleet.close(56, 16, 2, pull_request={"merged_at": None})
    pace = goal_fleet.status()["pace"]["value"]
    assert (pace["closed"], pace["earlier"], pace["recent"]) == (2, 1, 1)
    goal_fleet.closed[4]["milestone"] = {"number": 16}  # Reassigned: an issue counts where it is now.
    assert goal_fleet.status()["pace"]["value"]["closed"] == 3
    goal_fleet.closed[4]["milestone"] = {"title": "no number"}
    assert goal_fleet.status()["pace"]["reason"] == "closed_issue_milestones_unreadable"
    goal_fleet.closed[4]["milestone"] = None

    goal_fleet.collect()
    stored = state_helpers.cache_get_stored(state_helpers.ctx_scoped_ttl_key(goal_fleet.ctx, "milestones_history"))
    stored[0]["repositories"][0]["days"][3]["covered"] = False
    (project,) = goal_fleet.payload()["project_status"]["projects"]
    assert (project["pace"]["value"], project["pace"]["reason"]) == (None, "history_days_uncovered")


def test_goal_status_adds_nothing_to_default_or_private_rows(goal_fleet) -> None:
    """Defect class: internal counts or private goals reach a served payload, or an unconfirmed project shows numbers."""
    goal_fleet.close(60, 16, 1)
    goal_fleet.collect()
    default = milestones.stored_milestones(goal_fleet.ctx, schedule_refresh=False)
    view = goal_fleet.payload()
    assert "project_status" not in default
    for payload in (default, view):
        text = json.dumps(payload)
        assert '"_milestone' not in text and "SECRET" not in text
    app = FastAPI()
    app.state.ctx = goal_fleet.ctx
    app.include_router(git_hygiene_router.router, prefix="/api/git")
    from types import SimpleNamespace
    goal_fleet.monkeypatch.setattr(git_hygiene_router, "active_snapshot", lambda _ctx: SimpleNamespace(read=lambda: ({}, 0.0)))
    assert '"_milestone' not in TestClient(app).get("/api/git/pull-requests").text
    goal_fleet.monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _ctx: frozenset())
    goal_fleet.monkeypatch.setattr(milestones, "confirmed_public_by_key", lambda _ctx: frozenset())
    (project,) = goal_fleet.payload()["project_status"]["projects"]
    parts = [project[k] for k in ("goal", "done", "blocked", "pace")] + [
        project["in_progress"][k] for k in ("open_pull_requests", "live_workers")]
    assert {(part["state"], part["value"]) for part in parts} == {("withheld", None)}


def test_goal_status_expires_on_the_server_and_on_an_open_page(goal_fleet) -> None:
    """Defect class: a reading past its own clock keeps showing its number, or a real zero shows as unknown."""
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from lu_machinery.api import snapshot_store

    goal_fleet.workers = ({_GOAL_SLUG: 0}, 40.0)
    goal_fleet.collect()
    payload = goal_fleet.payload()
    now = goal_fleet.now
    (project,) = payload["project_status"]["projects"]
    workers = project["in_progress"]["live_workers"]
    assert datetime.fromisoformat(workers["expires_at"]) == now + timedelta(seconds=20)  # A worker count is live for 60 s.
    assert datetime.fromisoformat(project["goal"]["expires_at"]) == now + timedelta(seconds=210)

    spec = snapshot_store.SNAPSHOT_SPECS_BY_KEY["milestones:monitor"]
    record = SimpleNamespace(body=json.dumps(payload).encode(), etag='"e"')

    def served(age_s: float) -> tuple[dict, str, bool]:
        body, etag, stale = snapshot_store._apply_dynamic_aging(spec, record, age_s, {}, now.timestamp() + age_s)
        return json.loads(body)["project_status"]["projects"][0], etag, stale

    assert served(19)[1:] == ('"e"', False)
    aged, etag, stale = served(21)
    assert (aged["in_progress"]["live_workers"]["value"], aged["in_progress"]["live_workers"]["state"]) == (None, "stale")
    assert aged["done"]["value"] == {"closed": 2, "total": 4} and etag != '"e"' and stale is False
    aged, _, stale = served(211)
    assert not stale and all(aged[k]["state"] == "stale" and aged[k]["value"] is None for k in ("goal", "done", "blocked", "pace"))

    page = _run_projects_node(
        f"const data = {json.dumps(payload)};\n"
        # A partial response has no snapshot age. The HTTP Date can lag even when both browser clocks agree.
        "const reading = {state: 'unavailable', ageHeader: null, boundHeader: '210', requestedAt: 5e6, receivedAt: 5e6,\n"
        "  servedAt: data.project_status.generated_at, dateHeader: new Date(data.project_status.generated_at).toUTCString()};\n"
        "const emptySlot = {reading: null, data: null, error: null, refused: false, settled: false};\n"
        "const modelAt = ageS => buildPageModel({milestones: {reading: {...reading}, data, error: null, refused: false, settled: true}, coordinators: emptySlot, pullRequests: emptySlot, brief: emptySlot, planning: emptySlot}, 5e6 + ageS * 1000);\n"
        "const at = ageS => renderProjectDetail(['kd'], {data: modelAt(ageS)}).bodyHtml;\n"
        "const text = html => html.replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ');\n"
        "const fresh = text(at(14)), old = text(at(211));\n"
        "assert.match(fresh, /Ship the routes/); assert.match(fresh, /2 of 4 done/);\n"
        "assert.match(fresh, /0 blocked/); assert.match(fresh, /0 finished in 14 days/);\n"
        "assert.doesNotMatch(old, /2 of 4|Ship the routes/);\n"
        "assert.match(old, /Counted .*\\. New numbers come in about half a minute\\./);\n"
        "assert.notEqual(computeFreshnessMask(modelAt(14)), computeFreshnessMask(modelAt(211)));\n"
        "assert.equal(milestonesFreshness(data, {...reading, servedAt: null}, 5e6).serverNow, null);\n"
        "assert.equal(serverClock({...reading, servedAt: 'bad'}, 5e6), null);\n"
        # Sleep pauses the monotonic clock, and a correction can also move the wall clock back: then the age is unknown.
        "let mono = 100; Object.defineProperty(global, 'performance', {configurable: true, value: {now: () => mono}});\n"
        "const slept = {...reading, requestedMono: 100}; mono += 10e3;\n"
        "assert.ok(serverClock(slept, 5e6 + 10e3));\n"
        "mono += 1000; assert.equal(serverClock(slept, 5e6 + 30e3), null);\n"  # 70 s passed; the clocks say 30 s and 11 s.
        "mono += 19e3; assert.equal(serverClock(slept, 5e6 + 30e3), null);\n"  # Agreeing again proves nothing for this response.
        "const rolled = {...reading}; assert.ok(serverClock(rolled, 5e6 + 10e3)); assert.equal(serverClock(rolled, 5e6), null);\n"
        "console.log('ok');\n")
    assert page.strip() == "ok"


@pytest.mark.parametrize("key", ["milestones:default", "milestones:monitor"])
def test_milestones_are_stale_only_past_their_own_bound(key) -> None:
    """Defect class: a healthy collection is called stale for part of each refresh cycle, or an old one never is."""
    from types import SimpleNamespace

    from lu_machinery.api import snapshot_store

    spec = snapshot_store.SNAPSHOT_SPECS_BY_KEY[key]
    record = SimpleNamespace(body=b'{"status":"ok","stale":false}', etag='"e"')

    def stale(age_s: float) -> bool:
        return snapshot_store._apply_dynamic_aging(spec, record, age_s, {}, 1e9)[2]

    # The default record's 120 s tick can refresh a 300 s source up to one tick late.
    assert not stale(milestones.REFRESH_SECONDS + snapshot_store.SNAPSHOT_SPECS_BY_KEY["milestones:default"].interval_s - 1)
    assert not stale(milestones.FRESHNESS_BOUND_SECONDS) and stale(milestones.FRESHNESS_BOUND_SECONDS + 1)


def test_figures_about_the_goal_expire_with_the_goal(goal_fleet) -> None:
    """Defect class: done, blocked or pace outlives the milestone reading that says which goal it counts."""
    from datetime import datetime, timedelta

    goal_fleet.collect()
    stored = state_helpers.cache_get_stored(state_helpers.ctx_scoped_ttl_key(goal_fleet.ctx, "milestones"))
    stored[0]["repositories"][0]["observed_at"] = (
        goal_fleet.now - timedelta(seconds=milestones.FRESHNESS_BOUND_SECONDS - 30)).isoformat()
    (project,) = goal_fleet.payload()["project_status"]["projects"]
    for name in ("goal", "done", "blocked", "pace"):
        assert project[name]["state"] == "ok"
        assert datetime.fromisoformat(project[name]["expires_at"]) == goal_fleet.now + timedelta(seconds=30)


_LESSON_REPORT = {
    "schema": "kubedojo.content_coverage.v1", "coverage_health": "known", "parked_locales": ["uk"],
    "tracks": {"en": {"k8s": {"acceptance_recorded": 3, "total": 271}, "shared": {"acceptance_recorded": 0, "total": 5}},
               "uk": {"k8s": {"acceptance_recorded": 9, "total": 9}}},
}


def test_lesson_report_is_read_from_the_project_service(monkeypatch) -> None:
    """Defect class: a parked language is counted as accepted lessons, or a track is lost on the way."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from lu_machinery.api import lesson_acceptance

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200 if self.path == "/api/content/coverage" else 404)
            self.end_headers()
            self.wfile.write(json.dumps(_LESSON_REPORT).encode())

        def log_message(self, *_args) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        source = {**lesson_acceptance.settings(), "port": server.server_port}
        monkeypatch.setattr(lesson_acceptance, "settings", lambda: source)
        reading = lesson_acceptance.collect()
        server.shutdown()
    assert reading["reason"] is None
    assert reading["value"] == {
        "locale": "en", "accepted": 3, "total": 276, "parked_locales": ["uk"],
        "tracks": [{"track": "k8s", "accepted": 3, "total": 271}, {"track": "shared", "accepted": 0, "total": 5}]}
    assert lesson_acceptance.collect()["reason"] == "lesson_report_unreachable"  # The service is gone now.


@pytest.mark.parametrize(("change", "reason"), [
    ({"schema": "kubedojo.content_coverage.v2"}, "lesson_report_unreadable"),
    ({"tracks": {"en": {}}}, "lesson_report_unreadable"),
    ({"tracks": {"en": {"k8s": {"acceptance_recorded": 3}}}}, "lesson_report_unreadable"),
    ({"tracks": {"en": {"k8s": {"acceptance_recorded": 4, "total": 3}}}}, "lesson_report_unreadable"),
    ({"coverage_health": "unknown"}, "lesson_report_incomplete"),
])
def test_a_lesson_report_that_is_not_whole_gives_no_number(monkeypatch, change, reason) -> None:
    """Defect class: a changed, empty or failed report is shown as zero or partial acceptance."""
    from lu_machinery.api import lesson_acceptance

    monkeypatch.setattr(lesson_acceptance, "_fetch", lambda: json.dumps({**_LESSON_REPORT, **change}).encode())
    reading = lesson_acceptance.collect()
    assert (reading["value"], reading["reason"]) == (None, reason)


def test_lessons_show_per_track_and_expire(goal_fleet, monkeypatch) -> None:
    """Defect class: an unread or old lesson report shows a number, or a failed read is kept until the next full interval."""
    from datetime import timedelta

    from lu_machinery.api import lesson_acceptance

    def lessons() -> dict:
        return goal_fleet.payload()["project_status"]["projects"][0]["lessons"]

    goal_fleet.collect()
    assert (lessons()["value"], lessons()["reason"]) == (None, "lesson_report_not_read")
    bodies = [None, json.dumps(_LESSON_REPORT).encode()]
    monkeypatch.setattr(lesson_acceptance, "_fetch", lambda: bodies.pop(0))
    lesson_acceptance.refresh_if_due(goal_fleet.ctx)
    assert (lessons()["value"], lessons()["reason"]) == (None, "lesson_report_unreachable")
    lesson_acceptance.refresh_if_due(goal_fleet.ctx)  # A failed read is tried again at once.
    lesson_acceptance.refresh_if_due(goal_fleet.ctx)  # A good one is not: a third fetch would fail here.
    stored = lesson_acceptance.stored(goal_fleet.ctx)
    stored["observed_at"] = goal_fleet.now.isoformat()
    payload = goal_fleet.payload()
    assert lessons()["state"] == "ok" and lessons()["value"]["accepted"] == 3
    stored["observed_at"] = (goal_fleet.now - timedelta(seconds=421)).isoformat()
    assert (lessons()["value"], lessons()["state"]) == (None, "stale")

    page = _run_projects_node(
        f"const data = {json.dumps(payload)};\n"
        "const end = Date.parse(data.project_status.projects[0].lessons.expires_at);\n"
        "const emptySlot = {reading: null, data: null, error: null, refused: false, settled: false};\n"
        "const atClock = clock => {\n"
        "  const reading = {state: 'fresh', ageHeader: '0', boundHeader: '420', requestedAt: clock, receivedAt: clock, servedAt: new Date(clock).toISOString()};\n"
        "  const model = buildPageModel({milestones: {reading, data, error: null, refused: false, settled: true}, coordinators: emptySlot, pullRequests: emptySlot, brief: emptySlot, planning: emptySlot}, clock);\n"
        "  return renderProjectDetail(['kd'], {data: model}).bodyHtml.replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ');\n"
        "};\n"
        "assert.match(atClock(end), /3 of 276 English lessons accepted k8s: 3 of 271 shared: 0 of 5/);\n"
        "assert.match(atClock(end + 1), /Counted .*\\. New numbers come in about half a minute\\./);\n"
        "assert.doesNotMatch(atClock(end + 1), /3 of 276/);\n"
        "console.log('ok');\n")
    assert page.strip() == "ok"

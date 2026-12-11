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

    dashboards = Path(milestones.__file__).with_name("dashboards")
    page = dashboards.joinpath("milestones.html").read_text()
    marker = '<script src="/machinery.js"></script>'
    after = page.split(marker, 1)[1]
    script = after.split("<script>", 1)[1].split("const PANELS = [", 1)[0]
    rendered = subprocess.run(
        ["node", "-e",
         'global.document = {querySelectorAll: () => []};\n'
         f'global.Machinery = require({json.dumps(str(dashboards / "machinery.js"))});\n'
         + script
         + '\nprocess.stdout.write(renderMilestones(' + json.dumps(data) + '));'],
        capture_output=True, text=True, check=True, timeout=10,
    ).stdout
    assert "6 of 8 closed" in rendered
    assert "<progress" not in rendered
    assert "75%" not in rendered
    assert "Ship &lt;progress&gt;" in rendered
    assert "Work 7" in rendered
    assert "private-title" not in rendered
    assert "Private milestone" in rendered
    assert "withheld" in rendered
    assert "unknown" in rendered


def _run_milestones_node(body: str, *, dashboard: str = "milestones") -> str:
    dashboards = Path(milestones.__file__).with_name("dashboards")
    page = dashboards.joinpath(f"{dashboard}.html").read_text()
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
    milestone_html = _run_milestones_node(fixture + "process.stdout.write(renderMilestones(data, null, clock));")
    projects_html = _run_milestones_node(
        fixture + "process.stdout.write(renderProjectsOverview(data, analyzePlanning(null), clock).html);",
        dashboard="projects",
    )
    for html in (milestone_html, projects_html):
        assert "github rate limited" in html
        assert "github authentication failed" in html
        assert "github not found" in html
        assert "github timeout" in html
        assert data["history"]["window_start"] in html and data["history"]["window_end"] in html
        assert "Milestone missing" not in html


def test_milestones_page_sorts_overdue_first_and_joins_blockers():
    """Defect class: wrong order or a blocked issue missing its blockers."""
    now_iso = "2030-01-10T00:00:00Z"
    milestones_fixture = {
        "status": "ok",
        "age_seconds": 120.0,
        "stale": False,
        "repositories": [
            {
                "repository": "Fixture/Machinery",
                "private": False,
                "status": "ok",
                "stale": False,
                "milestones": [
                    {
                        "number": 10,
                        "title": "No due open",
                        "description_first_line": "",
                        "due_on": None,
                        "open_issues": 6,
                        "closed_issues": 4,
                        "percent_complete": 40.0,
                        "issues_status": "ok",
                        "issues": [],
                    },
                    {
                        "number": 2,
                        "title": "v0.4.0",
                        "description_first_line": "Next release",
                        "due_on": "2030-01-17T00:00:00Z",
                        "open_issues": 4,
                        "closed_issues": 16,
                        "percent_complete": 80.0,
                        "issues_status": "ok",
                        "issues": [
                            {
                                "number": 100,
                                "title": "Ready feature",
                                "url": "https://github.com/Fixture/Machinery/issues/100",
                                "labels": ["feature"],
                            },
                            {
                                "number": 101,
                                "title": "Blocked migration",
                                "url": "https://github.com/Fixture/Machinery/issues/101",
                                "labels": ["infra"],
                            },
                            {
                                "number": 102,
                                "title": "Label only not dep-blocked",
                                "url": "https://github.com/Fixture/Machinery/issues/102",
                                "labels": ["blocked"],
                            },
                            {
                                "number": 103,
                                "title": "Scope missing",
                                "url": "https://github.com/Fixture/Machinery/issues/103",
                                "labels": [],
                            },
                        ],
                    },
                    {
                        "number": 1,
                        "title": "v0.3.9",
                        "description_first_line": "Patch release",
                        "due_on": "2030-01-07T00:00:00Z",
                        "open_issues": 1,
                        "closed_issues": 9,
                        "percent_complete": 90.0,
                        "issues_status": "ok",
                        "issues": [
                            {
                                "number": 88,
                                "title": "Blocker root",
                                "url": "https://github.com/Fixture/Machinery/issues/88",
                                "labels": ["p0"],
                            },
                        ],
                    },
                    {
                        "number": 3,
                        "title": "Overdue later",
                        "description_first_line": "",
                        "due_on": "2030-01-09T00:00:00Z",
                        "open_issues": 1,
                        "closed_issues": 1,
                        "percent_complete": 50.0,
                        "issues_status": "ok",
                        "issues": [],
                    },
                    {
                        "number": 11,
                        "title": "No due blocked",
                        "description_first_line": "",
                        "due_on": None,
                        "open_issues": 1,
                        "closed_issues": 9,
                        "percent_complete": 90.0,
                        "issues_status": "ok",
                        "issues": [
                            {
                                "number": 110,
                                "title": "Undated blocked work",
                                "url": "https://github.com/Fixture/Machinery/issues/110",
                                "labels": [],
                            },
                        ],
                    },
                ],
            },
            {
                "repository": "fixture/private",
                "private": True,
                "status": "ok",
                "stale": False,
                "milestones": [
                    {
                        "number": None,
                        "title": None,
                        "description_first_line": None,
                        "due_on": None,
                        "open_issues": 4,
                        "closed_issues": 6,
                        "percent_complete": 60.0,
                        "issues_status": "withheld",
                        "issues": [],
                    },
                ],
            },
        ],
    }
    planning_fixture = {
        "schema_version": "model-planning.v1",
        "issues": {
            "status": "ok",
            "age_s": 240.0,
            "workers": "ok",
            "coverage": {
                "repositories_read": 2,
                "repositories_total": 2,
                "open_issues": 7,
                "dependency_unknown": 0,
                "private_open_issues": 1,
            },
            "blockers": [
                {"ref": "fixture/machinery#88", "direct": 2, "total": 2},
                {"ref": None, "direct": 1, "total": 1},
            ],
            "ready": [
                {"ref": "fixture/machinery#88", "path_status": "ready_now"},
                {"ref": "fixture/machinery#100", "path_status": "ready_now"},
                {"ref": "fixture/machinery#102", "path_status": "path_conflicts"},
                {"ref": "fixture/machinery#103", "path_status": "scope_unknown"},
            ],
            "ready_now": [
                {"ref": "fixture/machinery#88"},
                {"ref": "fixture/machinery#100"},
            ],
            "blocked": [
                {
                    "ref": "fixture/machinery#101",
                    "blocked_by": ["fixture/machinery#88", "fixture/other#9"],
                    "private_blockers": 1,
                },
                {
                    "ref": "fixture/machinery#110",
                    "blocked_by": ["fixture/machinery#88"],
                    "private_blockers": 0,
                },
            ],
        },
        "capacity": [],
    }

    body = f"""
const now = Date.parse({json.dumps(now_iso)});
const data = {json.dumps(milestones_fixture)};
const planning = {json.dumps(planning_fixture)};
const html = renderMilestones(data, planning, now);
const chips = renderMilestoneChips({{milestones: data, planning}}, now);

// Owner direction: no progress bars and no percentages anywhere on the page.
assert.doesNotMatch(html, /<progress\\b/i, "progress bar must not be rendered");
assert.doesNotMatch(html, /\\d+%/, "percentages must not be rendered");

// Top-level order: Top blockers -> Ready now -> At-a-glance summary -> Milestone details.
const topBlockersPos = html.indexOf('<h2 id="top-blockers">Top blockers</h2>');
const readyNowPos = html.indexOf('<h2 id="ready-now">Ready now</h2>');
const detailsPos = html.indexOf("<h2>Milestone details</h2>");
const beforeDetails = html.slice(0, detailsPos);
const summaryPos = beforeDetails.lastIndexOf("<table");
assert.ok(topBlockersPos >= 0 && readyNowPos > topBlockersPos, "Top blockers precedes Ready now");
assert.ok(summaryPos > readyNowPos, "Ready now precedes At-a-glance summary");
assert.ok(detailsPos > summaryPos, "At-a-glance summary precedes Milestone details");

// At-a-glance summary table leads with Blocked and Overdue counts after Milestone.
const summary = beforeDetails.slice(summaryPos);
const headers = [...summary.matchAll(/<th scope="col"[^>]*>(.*?)<\\/th>/gs)].map(m => m[1]);
assert.deepEqual(headers, ["Milestone", "Blocked", "Overdue", "Due", "Open", "Closed", "Repo"]);

// Order in At-a-glance summary table: overdue earliest -> overdue later -> due soonest -> undated blocked -> undated open desc.
const expectedOrder = ["v0.3.9", "Overdue later", "v0.4.0", "No due blocked", "No due open", "Private milestone"];
const positions = expectedOrder.map(name => summary.indexOf(name));
assert.ok(positions.every(pos => pos >= 0), "every milestone appears in summary: " + JSON.stringify(positions));
for (let i = 1; i < positions.length; i++) {{
  assert.ok(positions[i - 1] < positions[i], `order mismatch: ${{expectedOrder[i - 1]}} before ${{expectedOrder[i]}}`);
}}

// Overdue text, anchors, plain-text closed count, closed issues link, freshness strip.
assert.match(summary, /OVERDUE 3 d/);
assert.match(summary, /16 of 20 closed/);
assert.match(summary, /href="#ms-machinery-2"/);
assert.match(html, /id="ms-machinery-2"/);
assert.match(html, /https:\\/\\/github\\.com\\/Fixture\\/Machinery\\/milestone\\/2\\?closed=1/);
assert.match(html, /data 2m, planning 4m/);

// Inside overdue v0.3.9: Overdue section holds unblocked overdue issue #88 with Ready now badge.
const overdueStart = html.indexOf('id="ms-machinery-1"');
const overdueEnd = html.indexOf("</article>", overdueStart);
const overdueCard = html.slice(overdueStart, overdueEnd);
assert.match(overdueCard, /9 of 10 closed/);
assert.match(overdueCard, /<h4>Overdue \\(1\\)<\\/h4>/);
assert.match(overdueCard, /#88 Blocker root/);
assert.match(overdueCard, /Ready now/);

// Inside non-overdue v0.4.0: Blocked -> Ready now -> Other open, plain-text "16 of 20 closed".
const cardStart = html.indexOf('id="ms-machinery-2"');
const cardEnd = html.indexOf("</article>", cardStart);
const card = html.slice(cardStart, cardEnd);
assert.match(card, /16 of 20 closed/);
assert.match(card, /<h4>Blocked \\(1\\)<\\/h4>/);
assert.match(card, /<h4>Ready now \\(1\\)<\\/h4>/);
assert.match(card, /<h4>Other open \\(2\\)<\\/h4>/);
assert.ok(card.indexOf("<h4>Blocked (1)</h4>") < card.indexOf("<h4>Ready now (1)</h4>"));
assert.ok(card.indexOf("<h4>Ready now (1)</h4>") < card.indexOf("<h4>Other open (2)</h4>"));
assert.ok(card.indexOf("#101 Blocked migration") < card.indexOf("#100 Ready feature"), "blocked issue appears first");
assert.ok(card.indexOf("#100 Ready feature") < card.indexOf("#102 Label only not dep-blocked"), "ready now appears before other open");
assert.match(card, /Blocked<\\/span> by <a href="https:\\/\\/github\\.com\\/fixture\\/machinery\\/issues\\/88">#88<\\/a>, <a href="https:\\/\\/github\\.com\\/fixture\\/other\\/issues\\/9">fixture\\/other#9<\\/a>, \\+1 private/);

// Label "blocked" on #102 does NOT make it a blocker (stays in Other open, badge shows Path conflict, label shown as label).
const blockedSection = card.slice(card.indexOf("<h4>Blocked (1)</h4>"), card.indexOf("<h4>Ready now (1)</h4>"));
const otherSection = card.slice(card.indexOf("<h4>Other open (2)</h4>"));
assert.doesNotMatch(blockedSection, /#102/);
assert.match(otherSection, /#102 Label only not dep-blocked/);
assert.match(otherSection, /Path conflict/);
assert.match(otherSection, /Scope unknown/);

// Top blockers and Ready now moved from model-stats.
assert.match(html, /<h2 id="top-blockers">Top blockers<\\/h2>/);
assert.match(html, /2 dependent issues \\(2 direct\\)/);
assert.match(html, /Private issue/);
assert.match(html, /<h2 id="ready-now">Ready now<\\/h2>/);

// Header chips lead with blocked and overdue, then ready now and open.
assert.match(chips, /<b>2<\\/b> blocked \\(public\\)/);
assert.match(chips, /<b>2<\\/b> overdue \\(public\\)/);
assert.match(chips, /<b>2<\\/b> ready now \\(public\\)/);
assert.match(chips, /<b>6<\\/b> open/);
assert.ok(chips.indexOf("blocked") < chips.indexOf("overdue"));
assert.ok(chips.indexOf("overdue") < chips.indexOf("open"));
"""
    _run_milestones_node(body)
    page = Path(milestones.__file__).with_name("dashboards").joinpath("milestones.html").read_text()
    main = page.split('<main id="main" tabindex="-1">', 1)[1].split("</main>", 1)[0]
    assert (
        main.index('id="planning-sections"')
        < main.index('id="planning-top-blockers"')
        < main.index('id="planning-ready-now"')
        < main.index('id="other-blocked"')
        < main.index('id="unknown-milestone-blocked"')
        < main.index('id="milestones"')
    )


def test_milestones_page_shows_unknown_or_withheld_never_zero():
    """Defect class: blocked count reads 0 when planning is down or the milestone is private."""
    now_iso = "2030-01-10T00:00:00Z"
    milestones_fixture = {
        "status": "ok",
        "age_seconds": 60.0,
        "stale": False,
        "repositories": [
            {
                "repository": "fixture/machinery",
                "private": False,
                "status": "ok",
                "stale": False,
                "milestones": [
                    {
                        "number": 4,
                        "title": "v0.4.0",
                        "description_first_line": "Release",
                        "due_on": "2030-01-20T00:00:00Z",
                        "open_issues": 2,
                        "closed_issues": 8,
                        "percent_complete": 80.0,
                        "issues_status": "ok",
                        "issues": [
                            {
                                "number": 10,
                                "title": "Task A",
                                "url": "https://github.com/fixture/machinery/issues/10",
                                "labels": [],
                            },
                        ],
                    },
                ],
            },
            {
                "repository": "fixture/private",
                "private": True,
                "status": "ok",
                "stale": False,
                "milestones": [
                    {
                        "number": None,
                        "title": None,
                        "description_first_line": None,
                        "due_on": None,
                        "open_issues": 3,
                        "closed_issues": 7,
                        "percent_complete": 70.0,
                        "issues_status": "withheld",
                        "issues": [],
                    },
                ],
            },
        ],
    }

    body = f"""
const now = Date.parse({json.dumps(now_iso)});
const data = {json.dumps(milestones_fixture)};

function summaryCellsFor(html, rowMarker) {{
  const beforeDetails = html.split("<h2>Milestone details</h2>")[0];
  const tableStart = beforeDetails.lastIndexOf("<table");
  assert.ok(tableStart >= 0, "summary table missing");
  const summary = beforeDetails.slice(tableStart);
  const rows = [...summary.matchAll(/<tr>(.*?)<\\/tr>/gs)].map(m => m[1]);
  const row = rows.find(r => r.includes(rowMarker));
  assert.ok(row, "row missing for " + rowMarker);
  return [...row.matchAll(/<td[^>]*>(.*?)<\\/td>/gs)].map(m => m[1]);
}}

const unusableCases = [
  ["null/errored", null],
  ["status unknown", {{issues: {{status: "unknown", blocked: [], ready: [], ready_now: [], blockers: []}}}}],
  ["status stale", {{issues: {{status: "stale", age_s: 500, blocked: [], ready: [], ready_now: [], blockers: []}}}}],
  ["expired age_s", {{issues: {{status: "ok", age_s: 421, blocked: [], ready: [], ready_now: [], blockers: []}}}}],
  ["missing age_s", {{issues: {{status: "ok", blocked: [], ready: [], ready_now: [], blockers: []}}}}],
  ["status pending", {{issues: {{status: "pending"}}}}],
];
for (const [name, planning] of unusableCases) {{
  const html = renderMilestones(data, planning, now);
  const pubCells = summaryCellsFor(html, "v0.4.0");
  const privCells = summaryCellsFor(html, "Private milestone");
  assert.equal(pubCells[1], "unknown", `${{name}}: public blocked must be unknown, never 0`);
  assert.equal(privCells[1], "withheld", `${{name}}: private blocked must be withheld`);
  assert.equal(privCells[2], "withheld", `${{name}}: private overdue must be withheld, never 0`);
  const chips = renderMilestoneChips({{milestones: data, planning}}, now);
  assert.match(chips, /<b>unknown<\\/b> blocked/, `${{name}}: blocked chip must be unknown`);
  assert.match(chips, /<b>unknown<\\/b> ready now/, `${{name}}: ready now chip must be unknown`);
}}

// All-private snapshot: overdue chip fails closed as withheld, never 0.
const privateOnly = {{
  ...data,
  repositories: [data.repositories[1]],
}};
const privateChips = renderMilestoneChips({{milestones: privateOnly, planning: null}}, now);
assert.match(privateChips, /<b>withheld<\\/b> overdue/);

// Partial planning keeps a milestone's Planning-derived counts exact when every listed issue has a
// verdict (each verdict is final on its own), beside "partial: N of M repos" and milestone-only counts.
const partialPlanning = {{
  issues: {{
    status: "partial",
    age_s: 90,
    workers: "unknown",
    coverage: {{repositories_read: 2, repositories_total: 3, open_issues: 5, dependency_unknown: 0, private_open_issues: 0}},
    blockers: [],
    ready: [],
    ready_now: [],
    blocked: [{{ref: "fixture/machinery#10", blocked_by: ["fixture/machinery#1"], private_blockers: 0}}],
  }},
}};
const partialHtml = renderMilestones(data, partialPlanning, now);
assert.match(partialHtml, /partial: 2 of 3 repos/);
assert.equal(summaryCellsFor(partialHtml, "v0.4.0")[1], "1");
assert.equal(summaryCellsFor(partialHtml, "v0.4.0")[4], "2");
assert.match(partialHtml, /<h4>Blocked \\(1\\)<\\/h4>/);
assert.match(partialHtml, /#10/);
assert.equal(summaryCellsFor(partialHtml, "Private milestone")[1], "withheld");
assert.equal(summaryCellsFor(partialHtml, "Private milestone")[2], "withheld");
// Workers unknown -> ready-now fails closed (never 0 ready now).
const partialChips = renderMilestoneChips({{milestones: data, planning: partialPlanning}}, now);
assert.match(partialChips, /<b>unknown<\\/b> ready now/);
assert.match(partialHtml, /Worker paths are unavailable; ready-now results are withheld/);
// Same rule for ok Planning with unresolved dependencies elsewhere in the fleet: a milestone whose
// listed issues all have verdicts keeps exact Blocked and Overdue remainder headings.
const overdueIncomplete = JSON.parse(JSON.stringify(data));
overdueIncomplete.repositories[0].milestones[0].due_on = "2030-01-05T00:00:00Z";
overdueIncomplete.repositories[0].milestones[0].issues.push({{
  number: 11, title: "Task B", url: "https://github.com/fixture/machinery/issues/11", labels: [],
}});
const partialBoth = {{
  issues: {{
    status: "partial", age_s: 30, workers: "ok",
    coverage: {{repositories_read: 1, repositories_total: 2, open_issues: 2, dependency_unknown: 0, private_open_issues: 0}},
    blockers: [],
    ready: [{{ref: "fixture/machinery#11", path_status: "ready_now"}}],
    ready_now: [{{ref: "fixture/machinery#11"}}],
    blocked: [{{ref: "fixture/machinery#10", blocked_by: ["fixture/machinery#1"], private_blockers: 0}}],
  }},
}};
const partialCardHtml = renderMilestones(data, partialBoth, now);
assert.equal(summaryCellsFor(partialCardHtml, "v0.4.0")[1], "1");
assert.match(partialCardHtml, /<h4>Blocked \\(1\\)<\\/h4>/);
const partialOverdueHtml = renderMilestones(overdueIncomplete, partialBoth, now);
assert.equal(summaryCellsFor(partialOverdueHtml, "v0.4.0")[1], "1");
assert.equal(summaryCellsFor(partialOverdueHtml, "v0.4.0")[2], "2");
assert.match(partialOverdueHtml, /<h4>Overdue \\(1\\)<\\/h4>/);
const depUnknownBoth = JSON.parse(JSON.stringify(partialBoth));
depUnknownBoth.issues.status = "ok";
depUnknownBoth.issues.coverage.dependency_unknown = 1;
const depUnknownHtml = renderMilestones(overdueIncomplete, depUnknownBoth, now);
assert.equal(summaryCellsFor(depUnknownHtml, "v0.4.0")[1], "1");
assert.match(depUnknownHtml, /<h4>Blocked \\(1\\)<\\/h4>/);
assert.match(depUnknownHtml, /<h4>Overdue \\(1\\)<\\/h4>/);

// F1: When planning misses a milestone issue (unaccounted in both blocked and ready),
// 0 known blockers renders "unknown" (never "0"), and >0 known renders the floor "<n>+".
const missedPlanning = {{
  issues: {{
    status: "partial",
    age_s: 60,
    workers: "ok",
    coverage: {{repositories_read: 2, repositories_total: 3, open_issues: 5, dependency_unknown: 0, private_open_issues: 0}},
    blockers: [],
    ready: [],
    ready_now: [],
    blocked: [],
  }},
}};
const missedHtml = renderMilestones(data, missedPlanning, now);
assert.equal(summaryCellsFor(missedHtml, "v0.4.0")[1], "unknown", "unaccounted milestone issue must never report 0 blocked");
assert.match(missedHtml, /1 open issue has no planning verdict \\(dependencies not fully resolved, or not read\\); the blocked and ready counts are lower bounds\\./);
const missedChips = renderMilestoneChips({{milestones: data, planning: missedPlanning}}, now);
assert.match(missedChips, /<b>unknown<\\/b> blocked \\(partial\\)/);
assert.match(missedChips, /<b>unknown<\\/b> ready now \\(partial\\)/, "partial planning with an unaccounted issue never reports 0 ready now");

// F1 sibling: even when Planning status is "ok" with 0 dependency_unknown, an open milestone issue
// missing from Planning withholds the fleet 0 blocked chip (shows unknown blocked (incomplete), never 0).
const okEmptyPlanning = {{
  issues: {{
    status: "ok",
    age_s: 60,
    workers: "ok",
    coverage: {{repositories_read: 2, repositories_total: 2, open_issues: 0, dependency_unknown: 0, private_open_issues: 0}},
    blockers: [],
    ready: [],
    ready_now: [],
    blocked: [],
  }},
}};
const okMissedHtml = renderMilestones(data, okEmptyPlanning, now);
assert.equal(summaryCellsFor(okMissedHtml, "v0.4.0")[1], "unknown");
const okMissedChips = renderMilestoneChips({{milestones: data, planning: okEmptyPlanning}}, now);
assert.match(okMissedChips, /<b>unknown<\\/b> blocked \\(incomplete\\)/);
assert.doesNotMatch(okMissedChips, /<b>0<\\/b> blocked/);

const twoIssueData = JSON.parse(JSON.stringify(data));
twoIssueData.repositories[0].milestones[0].issues.push({{
  number: 11,
  title: "Task B missing from planning",
  url: "https://github.com/fixture/machinery/issues/11",
  labels: [],
}});
const observedHtml = renderMilestones(twoIssueData, partialPlanning, now);
assert.equal(summaryCellsFor(observedHtml, "v0.4.0")[1], "1+", "a count with an unclassified issue is a floor, never exact");
assert.match(observedHtml, /<h4>Blocked \\(1 known\\)<\\/h4>/);
assert.match(observedHtml, /<h4>Other open \\(1 listed\\)<\\/h4>/);

// F2: Unmatched blockers are classified outside open milestones ONLY when repo milestone & issue coverage is complete and fresh.
const completeWithOutside = {{
  issues: {{
    status: "ok", age_s: 30, workers: "ok",
    coverage: {{repositories_read: 2, repositories_total: 2, open_issues: 3, dependency_unknown: 0, private_open_issues: 0}},
    blockers: [],
    ready: [{{ref: "fixture/machinery#10", path_status: "ready_now"}}],
    ready_now: [{{ref: "fixture/machinery#10"}}],
    blocked: [{{ref: "fixture/machinery#99", blocked_by: ["fixture/machinery#1"], private_blockers: 0}}],
  }},
}};
const outsideHtml = renderMilestones(data, completeWithOutside, now);
assert.match(outsideHtml, /Blocked issues outside open milestones \\(1\\)/);
assert.doesNotMatch(outsideHtml, /milestone membership unknown/);

// F2 expiry: once the milestone reading's elapsed age crosses the 420s freshness bound,
// unmatched blockers immediately move from outside-open-milestones to milestone-membership-unknown.
const freshReading = {{
  data,
  ageHeader: "419.5",
  boundHeader: "420",
  state: "fresh",
  receivedAt: now,
}};
const beforeExpiryHtml = renderMilestones(data, completeWithOutside, now + 200, null, freshReading);
assert.match(beforeExpiryHtml, /Blocked issues outside open milestones \\(1\\)/);
const afterExpiryHtml = renderMilestones(data, completeWithOutside, now + 1000, null, freshReading);
assert.doesNotMatch(afterExpiryHtml, /Blocked issues outside open milestones/);
assert.match(afterExpiryHtml, /Blocked issues \\(milestone membership unknown: 1\\)/);
assert.match(afterExpiryHtml, /STALE/);

const partialListData = JSON.parse(JSON.stringify(data));
partialListData.repositories[0].milestones[0].issues_status = "partial";
const unknownMembershipHtml = renderMilestones(partialListData, completeWithOutside, now);
assert.doesNotMatch(unknownMembershipHtml, /Blocked issues outside open milestones/);
assert.match(unknownMembershipHtml, /Blocked issues \\(milestone membership unknown: 1\\)/);

// F3: Planning sections (Top blockers, Ready now, membership-unknown blockers) still render when milestones are pending or unavailable.
const pendingWithPlanning = renderMilestones({{status: "pending", repositories: []}}, completeWithOutside, now);
assert.match(pendingWithPlanning, /<h2 id="top-blockers">Top blockers<\\/h2>/);
assert.match(pendingWithPlanning, /<h2 id="ready-now">Ready now<\\/h2>/);
assert.match(pendingWithPlanning, /fixture\\/machinery#10/);
assert.match(pendingWithPlanning, /Blocked issues \\(milestone membership unknown: 1\\)/);
const outageWithPlanning = renderMilestones(null, completeWithOutside, now);
assert.match(outageWithPlanning, /<h2 id="top-blockers">Top blockers<\\/h2>/);
assert.match(outageWithPlanning, /<h2 id="ready-now">Ready now<\\/h2>/);
assert.match(outageWithPlanning, /Blocked issues \\(milestone membership unknown: 1\\)/);

// Incomplete milestone issue list with open_issues > 0 never reports 0 blocked even when planning is ok.
const incompleteData = JSON.parse(JSON.stringify(data));
incompleteData.repositories[0].milestones[0].issues_status = "unknown";
incompleteData.repositories[0].milestones[0].issues = [];
const okPlanning = {{
  issues: {{
    status: "ok", age_s: 30, workers: "ok",
    coverage: {{repositories_read: 2, repositories_total: 2, open_issues: 2, dependency_unknown: 0, private_open_issues: 0}},
    blockers: [], ready: [], ready_now: [], blocked: [],
  }},
}};
const incompleteHtml = renderMilestones(incompleteData, okPlanning, now);
assert.equal(summaryCellsFor(incompleteHtml, "v0.4.0")[1], "unknown");
assert.match(incompleteHtml, /Open issue list is incomplete or unavailable/);
// The header takes the same incomplete issue list as the card: never 0 blocked or 0 ready now.
const incompleteChips = renderMilestoneChips({{milestones: incompleteData, planning: okPlanning}}, now);
assert.match(incompleteChips, /<b>unknown<\\/b> blocked \\(incomplete\\)/);
assert.match(incompleteChips, /<b>unknown<\\/b> ready now \\(incomplete\\)/);
assert.doesNotMatch(incompleteChips, /<b>0<\\/b> (blocked|ready now)/);

// A missing open count reads unknown in the Open and Overdue cells, never 0 or "?".
const noCountData = JSON.parse(JSON.stringify(data));
noCountData.repositories[0].milestones[0].open_issues = null;
noCountData.repositories[0].milestones[0].due_on = "2030-01-05T00:00:00Z";
const noCountCells = summaryCellsFor(renderMilestones(noCountData, okPlanning, now), "v0.4.0");
assert.equal(noCountCells[2], "unknown");
assert.equal(noCountCells[4], "unknown");

// F2: a fresh partial snapshot (one complete public repo, one failed repo, X-Snapshot-State
// "unavailable") keeps the complete repo's membership and is never labelled STALE.
const partialSnapshot = JSON.parse(JSON.stringify(data));
partialSnapshot.status = "partial";
partialSnapshot.age_seconds = 30.0;
partialSnapshot.repositories.push({{
  repository: "fixture/broken", private: false, status: "unknown", reason: "github_unavailable",
  stale: false, age_seconds: 30.0, milestones: [],
}});
const partialReading = {{
  data: partialSnapshot, ageHeader: "30.000", boundHeader: "420", state: "unavailable", receivedAt: now,
}};
const partialSnapshotHtml = renderMilestones(partialSnapshot, completeWithOutside, now, null, partialReading);
assert.match(partialSnapshotHtml, /Blocked issues outside open milestones \\(1\\)/);
assert.doesNotMatch(partialSnapshotHtml, /milestone membership unknown/);
assert.doesNotMatch(partialSnapshotHtml, /STALE/);
assert.match(partialSnapshotHtml, /data (?:&lt;|<) 1 min \\(partial\\)/);
assert.match(partialSnapshotHtml, /broken: github unavailable/);
// The failed repo's blocker still has unknown membership; the snapshot expires on elapsed age only.
const brokenBlocker = JSON.parse(JSON.stringify(completeWithOutside));
brokenBlocker.issues.blocked.push({{ref: "fixture/broken#5", blocked_by: ["fixture/broken#4"], private_blockers: 0}});
const mixedHtml = renderMilestones(partialSnapshot, brokenBlocker, now, null, partialReading);
// An issue of unknown membership may also lie outside open milestones: the outside count is a floor.
assert.match(mixedHtml, /Blocked issues outside open milestones \\(1 known\\)/);
assert.match(mixedHtml, /Blocked issues \\(milestone membership unknown: 1\\)/);
const expiredPartialHtml = renderMilestones(partialSnapshot, completeWithOutside, now + 391000, null, partialReading);
assert.match(expiredPartialHtml, /STALE/);
assert.match(expiredPartialHtml, /Blocked issues \\(milestone membership unknown: 1\\)/);
// Partial repo coverage makes the overdue and open chips unknown at 0, never "0 observed".
const partialNoneOverdue = JSON.parse(JSON.stringify(partialSnapshot));
partialNoneOverdue.repositories = [partialNoneOverdue.repositories[2]];
partialNoneOverdue.repositories.unshift({{
  repository: "fixture/machinery", private: false, status: "ok", stale: false, age_seconds: 30.0, milestones: [],
}});
const partialChipsOverdue = renderMilestoneChips({{milestones: partialNoneOverdue, planning: completeWithOutside}}, now);
assert.match(partialChipsOverdue, /<b>unknown<\\/b> overdue \\(partial\\)/);
assert.match(partialChipsOverdue, /<b>unknown<\\/b> open \\(partial\\)/);
assert.doesNotMatch(partialChipsOverdue, /<b>0<\\/b> (overdue|open)/);

// Expired milestone data is never current: an empty complete snapshot read at 419.5 s shows known
// zeros, and once it crosses the bound the chips and the empty state read unknown.
const emptyData = {{status: "ok", age_seconds: 419.5, stale: false, repositories: [
  {{repository: "fixture/machinery", private: false, status: "ok", stale: false, age_seconds: 419.5, milestones: []}},
]}};
const emptyReading = {{data: emptyData, ageHeader: "419.5", boundHeader: "420", state: "fresh", receivedAt: now}};
const emptyFreshChips = renderMilestoneChips({{milestones: emptyData, planning: okPlanning}}, now, null, emptyReading);
assert.match(emptyFreshChips, /<b>0<\\/b> overdue/);
assert.match(renderMilestones(emptyData, okPlanning, now, null, emptyReading), /No open milestones\\./);
const emptyExpiredChips = renderMilestoneChips({{milestones: emptyData, planning: okPlanning}}, now + 1000, null, emptyReading);
assert.match(emptyExpiredChips, /<b>unknown<\\/b> overdue \\(stale\\)/);
assert.match(emptyExpiredChips, /<b>unknown<\\/b> open \\(stale\\)/);
const emptyExpiredHtml = renderMilestones(emptyData, okPlanning, now + 1000, null, emptyReading);
assert.doesNotMatch(emptyExpiredHtml, /No open milestones\\./);
assert.match(emptyExpiredHtml, /Open milestones unknown: the milestone snapshot is stale/);
// Planning zeros are proven only by complete, current milestone coverage: fresh and complete they
// stay 0; expired, missing or failed coverage makes them unknown.
assert.match(emptyFreshChips, /<b>0<\\/b> blocked<\\/a>/);
assert.match(emptyFreshChips, /<b>0<\\/b> ready now<\\/a>/);
assert.match(emptyExpiredChips, /<b>unknown<\\/b> blocked \\(incomplete\\)/);
assert.match(emptyExpiredChips, /<b>unknown<\\/b> ready now \\(incomplete\\)/);
for (const absent of [null, {{status: "pending", repositories: []}},
  {{status: "unknown", reason: "registry_unavailable", repositories: []}}, {{status: "ok"}}]) {{
  const absentChips = renderMilestoneChips({{milestones: absent, planning: okPlanning}}, now);
  assert.match(absentChips, /<b>unknown<\\/b> blocked \\(incomplete\\)/);
  assert.match(absentChips, /<b>unknown<\\/b> ready now \\(incomplete\\)/);
}}
const failedRepoChips = renderMilestoneChips({{milestones: {{...emptyData, status: "partial", repositories: [
  ...emptyData.repositories, {{repository: "fixture/broken", private: false, status: "unknown", stale: false, milestones: []}},
]}}, planning: okPlanning}}, now);
assert.match(failedRepoChips, /<b>unknown<\\/b> blocked \\(incomplete\\)/);
// A listed open issue beside a cached zero count keeps the gap after expiry (no flip to 0).
const raceData = JSON.parse(JSON.stringify(data));
raceData.repositories[0].milestones[0].open_issues = 0;
const raceReading = {{data: raceData, ageHeader: "418", boundHeader: "420", state: "fresh", receivedAt: now}};
const raceFresh = renderMilestoneChips({{milestones: raceData, planning: okPlanning}}, now, null, raceReading);
assert.match(raceFresh, /<b>unknown<\\/b> blocked \\(incomplete\\)/);
const raceExpired = renderMilestoneChips({{milestones: raceData, planning: okPlanning}}, now + 5000, null, raceReading);
assert.match(raceExpired, /<b>unknown<\\/b> blocked \\(incomplete\\)/);
assert.match(raceExpired, /<b>unknown<\\/b> ready now \\(incomplete\\)/);
// The contradicted zero count itself reads unknown in the Open and Overdue cells.
const raceOverdue = JSON.parse(JSON.stringify(raceData));
raceOverdue.repositories[0].milestones[0].due_on = "2030-01-05T00:00:00Z";
const raceCells = summaryCellsFor(renderMilestones(raceOverdue, okPlanning, now), "v0.4.0");
assert.equal(raceCells[2], "unknown");
assert.equal(raceCells[4], "unknown");
// An expired card says its empty list and counts are last known.
const emptyCardData = JSON.parse(JSON.stringify(data));
emptyCardData.repositories[0].milestones[0].issues = [];
emptyCardData.repositories[0].milestones[0].open_issues = 0;
const emptyCardReading = {{data: emptyCardData, ageHeader: "60", boundHeader: "420", state: "fresh", receivedAt: now}};
const emptyCardExpired = renderMilestones(emptyCardData, okPlanning, now + 400000, null, emptyCardReading);
assert.match(emptyCardExpired, /Open issues unknown: the milestone snapshot is stale\\./);
assert.match(emptyCardExpired, /<p class="milestone-counts">unknown<\\/p>/);
assert.doesNotMatch(emptyCardExpired, /8 of 8 closed/);
assert.deepEqual(summaryCellsFor(emptyCardExpired, "v0.4.0").slice(1, 6), ["unknown", "unknown", "unknown", "unknown", "unknown"]);
assert.doesNotMatch(emptyCardExpired, /<p class="muted">No open issues\\.<\\/p>/);

// A live Planning match never stays under expired membership: fresh, the blocked issue sits in its
// milestone; expired, the card and the Blocked cell say unknown and the issue joins membership unknown.
const matchedPlanning = JSON.parse(JSON.stringify(completeWithOutside));
matchedPlanning.issues.blocked.push({{ref: "fixture/machinery#10", blocked_by: ["fixture/machinery#2"], private_blockers: 0}});
matchedPlanning.issues.ready = [];
matchedPlanning.issues.ready_now = [];
const matchReading = {{data, ageHeader: "60", boundHeader: "420", state: "fresh", receivedAt: now}};
const matchFreshHtml = renderMilestones(data, matchedPlanning, now, null, matchReading);
assert.equal(summaryCellsFor(matchFreshHtml, "v0.4.0")[1], "1");
assert.match(matchFreshHtml, /<h4>Blocked \\(1\\)<\\/h4>/);
assert.match(matchFreshHtml, /Blocked issues outside open milestones \\(1\\)/);
const matchExpiredHtml = renderMilestones(data, matchedPlanning, now + 400000, null, matchReading);
assert.equal(summaryCellsFor(matchExpiredHtml, "v0.4.0")[1], "unknown");
assert.doesNotMatch(matchExpiredHtml, /<h4>Blocked \\(1\\)<\\/h4>/);
assert.match(matchExpiredHtml, /milestone snapshot is stale; issues below are last known/);
assert.match(matchExpiredHtml, /Blocked issues \\(milestone membership unknown: 2\\)/);
assert.match(matchExpiredHtml, /<caption class="warn">Last known milestones: the milestone snapshot is STALE, so their counts and due dates are unknown\\.<\\/caption>/);
const matchExpiredChips = renderMilestoneChips({{milestones: data, planning: matchedPlanning}}, now + 400000, null, matchReading);
assert.match(matchExpiredChips, /<b>2\\+<\\/b> blocked \\(incomplete\\)/, "a positive count over a coverage gap is a floor");
assert.match(matchExpiredChips, /<b>unknown<\\/b> ready now \\(incomplete\\)/);
assert.match(matchExpiredChips, /<b>unknown<\\/b> open \\(stale\\)/);
// A fresh partial snapshot keeps the positive match from its fresh repository.
// (A new reading object: panelAgeSeconds holds the largest elapsed time seen on a reading.)
const freshPartialReading = {{
  data: partialSnapshot, ageHeader: "30.000", boundHeader: "420", state: "unavailable", receivedAt: now,
}};
const matchPartialHtml = renderMilestones(partialSnapshot, matchedPlanning, now, null, freshPartialReading);
assert.match(matchPartialHtml, /<h4>Blocked \\(1\\)<\\/h4>/);
assert.doesNotMatch(matchPartialHtml, /milestone membership unknown/);
assert.match(matchPartialHtml, /Blocked issues outside open milestones \\(1\\)/);

// #1573-r3-F1: an unknown or partial issue list beside a cached zero open count never reads 0 blocked,
// even when Planning blocks an issue of that milestone.
const blocksTen = JSON.parse(JSON.stringify(okPlanning));
blocksTen.issues.blocked = [{{ref: "fixture/machinery#10", blocked_by: ["fixture/machinery#1"], private_blockers: 0}}];
for (const listState of ["unknown", "partial"]) {{
  const cachedZero = JSON.parse(JSON.stringify(data));
  Object.assign(cachedZero.repositories[0].milestones[0], {{issues_status: listState, open_issues: 0, issues: []}});
  assert.equal(summaryCellsFor(renderMilestones(cachedZero, blocksTen, now), "v0.4.0")[1], "unknown", listState);
}}

// An unreadable due date is unknown, never "no due date" with 0 overdue; a mixed public and private
// snapshot scopes the overdue count to public milestones.
const badDue = JSON.parse(JSON.stringify(data));
badDue.repositories[0].milestones[0].due_on = "not-a-date";
const badDueCells = summaryCellsFor(renderMilestones(badDue, okPlanning, now), "v0.4.0");
assert.equal(badDueCells[2], "unknown");
assert.equal(badDueCells[3], "unknown");
assert.match(renderMilestoneChips({{milestones: badDue, planning: okPlanning}}, now), /<b>unknown<\\/b> overdue \\(public, incomplete\\)/);
assert.match(renderMilestoneChips({{milestones: data, planning: okPlanning}}, now), /<b>0<\\/b> overdue \\(public\\)/);

// Partial Planning: every partial number is a floor. Chips, rankings, card counts, disclosure counts
// and coverage notes show the known count as a lower bound; empty lists do not claim none.
const partialRich = JSON.parse(JSON.stringify(completeWithOutside));
Object.assign(partialRich.issues, {{
  status: "partial", workers: "partial",
  coverage: {{repositories_read: 1, repositories_total: 2, open_issues: 3, dependency_unknown: 2,
    private_open_issues: 0, path_conflicts: 3, scope_unknown: 4}},
  blockers: [{{ref: "fixture/machinery#1", direct: 1, total: 1}}],
}});
const partialRichHtml = renderMilestones(data, partialRich, now);
const partialRichChips = renderMilestoneChips({{milestones: data, planning: partialRich}}, now);
assert.match(partialRichChips, /<b>1\\+<\\/b> blocked \\(partial\\)/, "a positive partial count is a floor");
assert.match(partialRichHtml, /at least 1 dependent issue \\(at least 1 direct\\)/);
assert.match(partialRichHtml, /Blocked issues outside open milestones \\(1 known\\)/);
assert.match(partialRichHtml, /<h4>Ready now \\(1 known\\)<\\/h4>/);
assert.match(partialRichHtml, /2 open issues in the repositories read have unresolved dependencies\\./);
assert.match(partialRichHtml, /3 ready cards overlap a live worker\\. 4 ready cards have no comparable scope paths, so they cannot be checked against live workers\\. 2 open issues have dependencies that could not be fully resolved, so they cannot be marked ready\\./);
assert.doesNotMatch(partialRichHtml, /count unknown|the rest are unknown|Some ready cards/);
const partialEmpty = JSON.parse(JSON.stringify(partialRich));
Object.assign(partialEmpty.issues, {{blockers: [], ready_now: []}});
const partialEmptyHtml = renderMilestones(data, partialEmpty, now);
assert.match(partialEmptyHtml, /No ranked blockers in the repositories read\\. 2 open issues have dependencies that could not be fully resolved\\./);
assert.match(partialEmptyHtml, /No public issue is ready now among the issues that could be checked\\./);
assert.doesNotMatch(partialEmptyHtml, /in the current snapshot\\./);

// Planning "ok" with unresolved dependencies (or no dependency tally) is not complete: graph-derived
// numbers are floors, and the header gap holds even when the tally field is missing.
const unresolved = JSON.parse(JSON.stringify(completeWithOutside));
unresolved.issues.coverage.dependency_unknown = 2;
unresolved.issues.blockers = [{{ref: "fixture/machinery#1", direct: 2, total: 2}}];
unresolved.issues.blocked[0].private_blockers = 1;
const unresolvedHtml = renderMilestones(data, unresolved, now);
assert.match(unresolvedHtml, /at least 2 dependent issues \\(at least 2 direct\\)/);
assert.match(unresolvedHtml, /2 open issues have dependencies that could not be fully resolved, so dependent counts are lower bounds\\./);
assert.match(unresolvedHtml, /Blocked issues outside open milestones \\(1 known\\)/);
assert.match(unresolvedHtml, /\\+1 private, other blockers unknown/);
const unresolvedZero = JSON.parse(JSON.stringify(unresolved));
unresolvedZero.issues.blocked[0].private_blockers = 0;
assert.match(renderMilestones(data, unresolvedZero, now), /other blockers unknown/, "zero known private blockers is no proof");
assert.match(renderMilestoneChips({{milestones: data, planning: unresolved}}, now), /<b>1\\+<\\/b> blocked \\(incomplete\\)/);
const noTally = JSON.parse(JSON.stringify(completeWithOutside));
delete noTally.issues.coverage.dependency_unknown;
assert.match(renderMilestoneChips({{milestones: data, planning: noTally}}, now), /<b>1\\+<\\/b> blocked \\(incomplete\\)/);
const unresolvedEmpty = JSON.parse(JSON.stringify(unresolved));
Object.assign(unresolvedEmpty.issues, {{blockers: [], ready_now: [], ready: []}});
const unresolvedEmptyHtml = renderMilestones(data, unresolvedEmpty, now);
assert.match(unresolvedEmptyHtml, /No ranked blockers in the repositories read\\. 2 open issues have dependencies that could not be fully resolved\\./);
assert.match(unresolvedEmptyHtml, /No public issue is ready now among the issues that could be checked\\./);
const badPrivate = JSON.parse(JSON.stringify(completeWithOutside));
badPrivate.issues.blocked[0].private_blockers = "1";
assert.match(renderMilestones(data, badPrivate, now), /private blockers unknown/);

// Unknown worker paths can move an issue between Ready now and the rest: both counts are floors.
const splitData = JSON.parse(JSON.stringify(data));
splitData.repositories[0].milestones[0].issues.push({{
  number: 11, title: "Task B", url: "https://github.com/fixture/machinery/issues/11", labels: [],
}});
const splitPlanning = JSON.parse(JSON.stringify(completeWithOutside));
splitPlanning.issues.workers = "partial";
splitPlanning.issues.ready.push({{ref: "fixture/machinery#11", path_status: "worker_scope_unknown"}});
const splitHtml = renderMilestones(splitData, splitPlanning, now);
assert.match(splitHtml, /<h4>Ready now \\(1 known\\)<\\/h4>/);
assert.match(splitHtml, /<h4>Other open \\(1 listed\\)<\\/h4>/);
splitPlanning.issues.workers = "ok";
splitPlanning.issues.ready[1].path_status = "path_conflicts";
assert.match(renderMilestones(splitData, splitPlanning, now), /<h4>Other open \\(1\\)<\\/h4>/);

// A repository row that expires before the snapshot changes the time key, so the tick repaints.
const rowRace = JSON.parse(JSON.stringify(data));
rowRace.age_seconds = 300;
rowRace.repositories[0].age_seconds = 419.9;
const rowRaceReading = {{data: rowRace, ageHeader: "300", boundHeader: "420", state: "fresh", receivedAt: now}};
assert.equal(milestoneFreshness(rowRace, rowRaceReading, now + 150).stale, false);
// The tick itself repaints the rendered page: the row's counts read unknown 150 ms later, and an
// empty registry-unavailable snapshot gains its STALE label once it expires.
const els = {{}};
document.getElementById = id => (els[id] ??= {{innerHTML: "", textContent: "", hidden: false}});
const runner = {{latest: {{milestones: rowRace, planning: okPlanning}}}};
// (A new reading object: panelAgeSeconds holds the largest elapsed time seen on a reading.)
latestMilestoneReading = {{data: rowRace, ageHeader: "300", boundHeader: "420", state: "fresh", receivedAt: now}};
repaintMilestones(now);
assert.equal(summaryCellsFor(els["milestones-content"].innerHTML, "v0.4.0")[4], "2");
expireSnapshotsIfStale(null, runner.latest, null, now + 150);
assert.equal(summaryCellsFor(els["milestones-content"].innerHTML, "v0.4.0")[4], "unknown");
const noRows = {{status: "unknown", reason: "registry_unavailable", age_seconds: 400, stale: false, repositories: []}};
runner.latest.milestones = noRows;
latestMilestoneReading = {{data: noRows, ageHeader: "400", boundHeader: "420", state: "unavailable", receivedAt: now}};
repaintMilestones(now);
assert.doesNotMatch(els["milestones-content"].innerHTML, /STALE/);
expireSnapshotsIfStale(null, runner.latest, null, now + 30000);
assert.match(els["milestones-content"].innerHTML, /STALE/);

// Monotonic clock advancing between reads in one repaint never splits overview/cards from chips or Planning.
const origPerfNow = performance.now.bind(performance);
try {{
  let monoTick = 1000.0;
  performance.now = () => {{ const current = monoTick; monoTick += 0.6; return current; }};
  const edgeMs = JSON.parse(JSON.stringify(data));
  edgeMs.age_seconds = 419.999;
  edgeMs.repositories[0].age_seconds = 419.999;
  runner.latest.milestones = edgeMs;
  runner.latest.planning = completeWithOutside;
  latestMilestoneReading = {{data: edgeMs, ageHeader: "419.999", boundHeader: "420", state: "fresh", receivedAt: now, receivedMono: 1000.0}};
  latestPlanningReading = {{data: completeWithOutside, receivedAt: now, receivedMono: 1000.0}};
  repaintMilestones(now);
  const contentStale = /STALE/.test(els["milestones-content"].innerHTML);
  const chipsStale = /open \\(stale\\)/.test(els["chips"].innerHTML);
  assert.equal(contentStale, chipsStale, "milestones overview and header chips share one freshness sample");

  monoTick = 2000.0;
  const edgePlan = JSON.parse(JSON.stringify(completeWithOutside));
  edgePlan.issues.age_s = 419.9995;
  runner.latest.milestones = data;
  runner.latest.planning = edgePlan;
  latestMilestoneReading = {{data, ageHeader: "30", boundHeader: "420", state: "fresh", receivedAt: now, receivedMono: 2000.0}};
  latestPlanningReading = {{data: edgePlan, receivedAt: now, receivedMono: 2000.0}};
  repaintMilestones(now);
  const cardReady = /Ready now \\(1\\)/.test(els["milestones-content"].innerHTML);
  const readyStale = /Planning data is stale/.test(els["planning-ready-now"].innerHTML);
  const chipReady = /<b>1<\\/b> ready now/.test(els["chips"].innerHTML);
  assert.notEqual(cardReady, readyStale, "cards and Ready now section share one Planning sample");
  assert.equal(cardReady, chipReady, "cards and header chips share one Planning sample");
}} finally {{
  performance.now = origPerfNow;
}}
"""
    _run_milestones_node(body)
    # Full runner load + 1s tick boundary check: no separate #milestones-age label competes with the
    # dashboard's captured freshness strip, so the visible label, summary counts, and chips agree.
    page = Path(milestones.__file__).with_name("dashboards").joinpath("milestones.html").read_text()
    assert 'id="milestones-age"' not in page
    dashboards = Path(milestones.__file__).with_name("dashboards")
    full_script = page.split('<script src="/machinery.js"></script>', 1)[1].split("<script>", 1)[1].split("runner.start();", 1)[0]
    runner_probe = (
        'const assert = require("node:assert/strict");\n'
        'const els = {};\n'
        'global.document = {querySelectorAll: () => [], querySelector: () => null, '
        'getElementById: id => id === "milestones-age" ? null : (els[id] ??= {innerHTML: "", textContent: "", hidden: false})};\n'
        f'global.Machinery = require({json.dumps(str(dashboards / "machinery.js"))});\n'
        + full_script
        + r"""
(async () => {
  const now = Date.parse("2030-01-10T00:00:00Z");
  const mData = {status: "ok", age_seconds: 419.9, stale: false, repositories: [{
    repository: "fixture/machinery", private: false, status: "ok", stale: false, age_seconds: 419.9,
    milestones: [{number: 1, title: "v0.4.0", url: "https://github.com/fixture/machinery/milestone/1",
      due_on: "2030-01-05T00:00:00Z", open_issues: 1, closed_issues: 0, issues_status: "ok",
      issues: [{number: 10, title: "T", url: "https://github.com/fixture/machinery/issues/10", labels: []}]}]
  }]};
  const pData = {issues: {status: "ok", age_s: 10, workers: "ok",
    coverage: {repositories_read: 1, repositories_total: 1, open_issues: 1, dependency_unknown: 0, private_open_issues: 0},
    blockers: [], ready: [], ready_now: [],
    blocked: [{ref: "fixture/machinery#10", blocked_by: ["fixture/machinery#1"], private_blockers: 0}]}};
  let mono = 1000.0;
  const stamps = [1000.0, 1099.5, 1099.5, 1100.1, 1100.1];
  let idx = 0;
  const origPerf = performance.now.bind(performance);
  performance.now = () => (idx < stamps.length ? stamps[idx++] : mono);
  global.fetch = async () => ({
    ok: true, status: 200,
    headers: {get: k => ({"X-Snapshot-Age-S": "419.9", "X-Snapshot-Stale-After-S": "420", "X-Snapshot-State": "fresh"}[k] ?? null)},
    text: async () => JSON.stringify(mData),
  });
  try {
    runner.latest.planning = pData;
    latestPlanningReading = {data: pData, receivedAt: now, receivedMono: 1000.0};
    await runner.refreshAll();
    const loadContent = els["milestones-content"].innerHTML;
    const loadChips = els["chips"].innerHTML;
    assert.equal(/STALE/.test(loadContent), /open \(stale\)/.test(loadChips), "load: freshness strip and chips agree");
    assert.equal(/STALE/.test(loadContent), /blocked \(incomplete\)/.test(loadChips), "load: freshness strip and blocked chip agree");
    // Simulate 1s runner tick: updatePanelAge + onTick across expiry boundary.
    mono = 1100.2;
    Machinery.updatePanelAge(PANELS[0], now);
    PANELS[0].onTick(PANELS[0], runner.latest, () => {}, now);
    const tickContent = els["milestones-content"].innerHTML;
    const tickChips = els["chips"].innerHTML;
    assert.match(tickContent, /STALE/, "tick flips freshness strip to STALE");
    assert.match(tickChips, /open \(stale\)/, "tick flips open chip to stale");
    assert.match(tickChips, /<b>1\+<\/b> blocked \(incomplete\)/, "tick flips blocked chip to a floor");
    assert.doesNotMatch(tickContent, /<td[^>]*>1<\/td>/, "tick withholds numeric summary counts");
  } finally {
    performance.now = origPerf;
  }
})().catch(err => { console.error(err); process.exit(1); });
"""
    )
    subprocess.run(["node", "-e", runner_probe], capture_output=True, text=True, check=True, timeout=10)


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

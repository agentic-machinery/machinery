from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import releases_router
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.github_rest_cache import GitHubRestTimeout, RestResult
from lu_machinery.review import contract_canary

VERSION = "0.1.112"
HEAD = "a" * 40
DIGEST = "b" * 64
PUBLISHED = "2026-12-10T22:35:57Z"
MERGED = "2026-12-10T22:38:31Z"
REPOS = {"machinery": "example/machinery", "public": "example/product", "infra-private": "example/private"}
UNKNOWN = {"state": "unknown", "time": None, "link": None}


def release(version=VERSION, digest=DIGEST, **overrides):
    return {
        "tag_name": f"v{version}", "draft": False, "prerelease": False, "published_at": PUBLISHED,
        "target_commitish": "main",
        "body": f"## Build\n\n- Commit: `{HEAD}`\n\n## Acceptance\n\nReceipt checked.\n",
        "assets": [{"name": f"lu_machinery-{version}-py3-none-any.whl", "state": "uploaded",
                    "digest": f"sha256:{digest}"}],
        **overrides,
    }


def metric(name, value, **labels):
    return {
        "metric": {"__name__": f"lu_release_rehearsal_{name}", "job": "node_remote",
                   "instance": "private-instance.example", "trigger": "manual", **labels},
        "value": [1796942500, str(value)],
    }


def pr(title, number, **fields):
    return {"title": title, "number": number, "state": "closed", "draft": False, "updated_at": MERGED,
            "pull_request": {"merged_at": MERGED}, **fields}


@pytest.fixture
def release_monitor(tmp_path, monkeypatch):
    entries = [release(), release("0.1.111", "c" * 64), release("0.1.113", draft=True)]
    searches = {
        "infra-private": [pr("chore(iac): pin lu-machinery 0.1.112 for rehearsal, runtime and CI", 8)],
        "public": [pr("chore(deps): adopt lu-machinery 0.1.112", 10, state="open", draft=True,
                      pull_request={"merged_at": None})],
        "machinery": [pr("chore(release): record 0.1.112 and start 0.1.113", 22)],
    }
    vector = [metric("last_success", 1, version=VERSION, wheel_sha256=DIGEST),
              metric("last_attempt_unixtime", 1796942400, wheel_sha256=DIGEST)]

    def github(path, *, timeout):
        parts = urlsplit(path)
        query = parse_qs(parts.query)
        if parts.path == "search/issues":
            terms = query["q"][0]
            key = next(key for key, repo in REPOS.items() if terms.startswith(f"repo:{repo} "))
            if searches[key] is None:
                raise GitHubRestTimeout(timeout)
            body = {"incomplete_results": False, "items": searches[key]}
        elif parts.path == "repos/example/machinery/releases":
            body = entries if query["page"] == ["1"] else []
        else:
            body = next((entry for entry in entries if parts.path.endswith(f"/tags/{entry['tag_name']}")), None)
        return RestResult(200 if body is not None else 404, body, None, None, False)

    monkeypatch.setattr(releases_router, "shared_cache", lambda: SimpleNamespace(get_json=github))
    monkeypatch.setattr(releases_router, "_repo", REPOS.get)
    monkeypatch.setattr(releases_router, "confirmed_public_by_key", lambda ctx: frozenset(REPOS.items()))
    monkeypatch.setattr(releases_router, "distribution_version", lambda name: VERSION)
    monkeypatch.setattr(releases_router, "_prometheus_vector", lambda query: vector)
    monkeypatch.setattr(contract_canary, "required_routes", lambda: ("agy", "claude", "codex"))
    context = fixture_context(tmp_path)
    context = replace(context, roots=replace(context.roots, dashboards_dir=machinery_path("api/dashboards")))
    receipt_dir = contract_canary.receipt_root(tmp_path) / HEAD
    receipt_dir.mkdir(parents=True)
    receipt = {"schema": contract_canary.SCHEMA, "eligible_as_review": False, "head": HEAD,
               "dispatcher_head": HEAD, "route": "codex", "result_sha256": "d" * 64,
               "task_id": "private-task-reference"}
    (receipt_dir / "codex.json").write_text(json.dumps(receipt), encoding="utf-8")
    (receipt_dir / "agy.json").write_text("{unreadable", encoding="utf-8")
    (receipt_dir / "claude.json").write_text(json.dumps({**receipt, "route": "claude", "head": "e" * 40}),
                                            encoding="utf-8")
    app = create_app(context, product=EMPTY)
    monkeypatch.setattr(releases_router, "_release_repository", lambda ctx: REPOS["machinery"])
    return TestClient(app), searches, entries, vector


def test_isolated_release_context_cannot_contact_live_sources(tmp_path, monkeypatch):
    """Defect class: a fixture-context release GET reaches the live GitHub client or rehearsal metrics."""
    def deny(*args, **kwargs):
        pytest.fail("isolated release context attempted a live source read")

    monkeypatch.setattr(releases_router, "_repo", deny)
    monkeypatch.setattr(releases_router, "shared_cache", deny)
    monkeypatch.setattr(releases_router, "_prometheus_vector", deny)
    client = TestClient(create_app(fixture_context(tmp_path), product=EMPTY))
    assert client.get("/api/releases/v1").json() == {"availability": "unknown", "releases": [], "next_page": None}
    assert client.get(f"/api/releases/v1/{VERSION}").json() == {"availability": "unknown", "release": None}
    assert client.get("/api/releases/v1?page=1001").status_code == 422
    assert client.get("/api/releases/v1/00.1.112").status_code == 404


def test_release_api_does_not_promote_unreadable_or_mismatched_evidence(release_monitor):
    """Defect class: stale PR data, corrupt receipts or wrong wheel evidence yielding a completed stage."""
    client, searches, _, vector = release_monitor
    searches["public"] = None
    vector[1]["metric"]["wheel_sha256"] = "c" * 64
    response = client.get("/api/releases/v1")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    latest, previous = response.json()["releases"]
    assert latest["version"] == VERSION
    assert latest["source_commit"] == HEAD
    assert latest["published_at"] == PUBLISHED
    assert latest["wheel_sha256"] == DIGEST
    assert latest["contract_canary"] == {"agy": "unknown", "claude": "unknown", "codex": "pass"}
    assert latest["stages"] == {
        "cut": {"state": "done", "time": PUBLISHED, "link": "https://github.com/example/machinery/releases/tag/v0.1.112"},
        "infra_pin_pr": {"state": "done", "time": MERGED, "link": None},
        "product_adopt_pr": UNKNOWN,
        "post_release_pr": {"state": "done", "time": MERGED, "link": "https://github.com/example/machinery/pull/22"},
        "rehearsal_accepted": UNKNOWN,
        "rehearsal_run": UNKNOWN,
        "installed": {"state": "done", "time": None, "link": None},
    }
    assert previous["stages"]["installed"] == UNKNOWN
    assert previous["stages"]["rehearsal_run"] == UNKNOWN
    assert all(text not in response.text for text in ("private-instance", "example/private", "private-task-reference"))


def test_detail_tracks_exact_version_attempt_and_replacement_pr(release_monitor):
    """Defect class: a closed predecessor or older successful rehearsal masks the newest result."""
    client, searches, entries, vector = release_monitor
    searches["public"].insert(0, pr("chore(deps): adopt lu-machinery 0.1.112", 9, closed_at=MERGED,
                                   pull_request={"merged_at": None}))
    entries[0]["body"] += f"- Review-contract canary at `{HEAD}`: historical: PASS (exit 0); receipt check passed.\n"
    initial = client.get(f"/api/releases/v1/{VERSION}").json()["release"]
    assert initial["contract_canary"] == {"historical": "pass"}
    assert initial["stages"]["product_adopt_pr"] == {
        "state": "pending", "time": MERGED, "link": "https://github.com/example/product/pull/10",
    }
    assert initial["stages"]["rehearsal_accepted"] == {"state": "done", "time": None, "link": None}
    assert initial["stages"]["rehearsal_run"] == {"state": "done", "time": "2026-12-10T22:40:00Z", "link": None}
    vector.extend([metric("last_success", 0, version=VERSION, wheel_sha256=DIGEST, trigger="nightly"),
                   metric("last_attempt_unixtime", 1796942401, trigger="nightly")])
    stages = client.get(f"/api/releases/v1/{VERSION}").json()["release"]["stages"]
    assert stages["rehearsal_accepted"] == {"state": "done", "time": None, "link": None}
    assert stages["rehearsal_run"] == {"state": "failed", "time": "2026-12-10T22:40:01Z", "link": None}
    assert client.get("/api/releases/v1/0.1.113").status_code == 404
    assert client.get("/api/releases/v1/0.1.99").status_code == 404


def test_monitor_switches_pipeline_to_selected_release(release_monitor):
    """Defect class: the dashboard renders bare row text or keeps the previous release's pipeline."""
    client, _, _, _ = release_monitor
    page = client.get("/releases")
    assert page.status_code == 200
    assert '<a href="/releases" aria-current="page">Releases<span class="visually-hidden"> (current page)</span></a>' in page.text
    shared_script = '<script src="/machinery.js"></script>'
    assert page.text.count(shared_script) == 1
    assert page.text.index(shared_script) < page.text.index('<link rel="stylesheet" href="/machinery.css">')
    data = client.get("/api/releases/v1").json()
    browser_test = subprocess.run(
        ["node", "-e", r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const machinery = require("./machinery.js");
const {html, data} = JSON.parse(fs.readFileSync(0, "utf8"));
const elements = Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map(([, id]) => [id, {
  dataset: {},
  addEventListener(event, callback) { this[event] = callback; },
}]));
elements["release-picker"] = {
  value: "0.1.112",
  addEventListener(event, callback) { this[event] = callback; },
  dispatchEvent(ev) { if (ev.type === "change" && this.change) this.change(); },
};
const scripts = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("</script>")[0];
const requested = [];
const fetchJson = async url => { requested.push(url); return {data}; };
async function checkPage() {
  const run = new Function("Machinery", "document", scripts);
  run({...machinery, fetchJson}, {getElementById: id => elements[id]});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requested, ["/api/releases/v1?page=1"]);
  const row112 = elements["release-list"].innerHTML.match(/<tr\b([^>]*)><td>v0\.1\.112<\/td><td[^>]*>2026-12-10T22:35:57Z<\/td>/);
  assert.ok(row112, "expected 0.1.112 release row");
  assert.match(row112[1], /\btabindex="0"/);
  assert.match(row112[1], /\bdata-release-version="0\.1\.112"/);
  assert.match(elements["release-list"].innerHTML, /<tr\b[^>]*><td>v0\.1\.111<\/td>/);
  assert.match(elements["release-age"].textContent, /Live read · checked/);
  assert.match(elements.pipeline.innerHTML, /v0\.1\.112/);
  assert.match(elements.pipeline.innerHTML, /Gemini: Unknown/);
  assert.match(elements.pipeline.innerHTML, /<tr><td>Installed on the main host<\/td><td[^>]*>Done<\/td>/);
  // Keyboard selection on a release row switches the inspected release.
  const fakeRow = {dataset: {releaseVersion: "0.1.111"}};
  elements["release-list"].keydown({key: "Enter", preventDefault() {}, target: {closest: sel => (sel === "tbody tr" ? fakeRow : null)}});
  assert.equal(elements["release-picker"].value, "0.1.111");
  assert.match(elements.pipeline.innerHTML, /v0\.1\.111/);
  assert.match(elements.pipeline.innerHTML, /<tr><td>Installed on the main host<\/td><td[^>]*>Unknown<\/td>/);
}
checkPage().catch(error => { process.stderr.write(String(error)); process.exitCode = 1; });
"""],
        cwd=machinery_path("api/dashboards"), input=json.dumps({"html": page.text, "data": data}),
        capture_output=True, check=False, text=True, timeout=10,
    )
    assert browser_test.returncode == 0, browser_test.stderr


def test_releases_page_plain_words_distinguishes_done_rehearsed_only_and_unknown() -> None:
    """Defect class: Releases hides whether a release is installed, rehearsed only, or unknown,
    orders older releases first, or displays unknown stages as done."""
    html = (machinery_path("api/dashboards") / "releases.html").read_text(encoding="utf-8")
    out = subprocess.run(
        ["node", "-e", r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync(0, "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\nbyId(\"refresh-releases\")")[0];
const api = new Function("Machinery", "document", script + "\nreturn {sortReleasesNewestFirst, summarizeRelease, showReleases, showPipeline};")(
  machinery, {getElementById: () => null},
);
const stage = state => ({state, time: null, link: null});
const releases = api.sortReleasesNewestFirst([
  {version: "0.1.110", published_at: "2026-12-08T10:00:00Z", contract_canary: {}, stages: {
    cut: stage("done"), infra_pin_pr: stage("unknown"), product_adopt_pr: stage("done"), post_release_pr: stage("done"),
    rehearsal_accepted: stage("unknown"), rehearsal_run: stage("unknown"), installed: stage("unknown"),
  }},
  {version: "0.1.112", published_at: "2026-12-10T10:00:00Z", contract_canary: {}, stages: {
    cut: stage("done"), infra_pin_pr: stage("unknown"), product_adopt_pr: stage("done"), post_release_pr: stage("done"),
    rehearsal_accepted: stage("done"), rehearsal_run: stage("done"), installed: stage("done"),
  }},
  {version: "0.1.111", published_at: "2026-12-09T10:00:00Z", contract_canary: {}, stages: {
    cut: stage("done"), infra_pin_pr: stage("unknown"), product_adopt_pr: stage("done"), post_release_pr: stage("done"),
    rehearsal_accepted: stage("done"), rehearsal_run: stage("done"), installed: stage("unknown"),
  }},
]);
assert.deepEqual(releases.map(r => r.version), ["0.1.112", "0.1.111", "0.1.110"]);
const listHtml = api.showReleases(releases, 1);
assert.match(listHtml, /Newest release v0\.1\.112: Installed on main host\./);
assert.match(listHtml, /Rehearsed only \(install not known\)/);
assert.match(listHtml, /Published \(rehearsal and install not known\)/);
assert.match(listHtml, /Not known:.*Installed/);
const page2Html = api.showReleases(releases, 2);
assert.match(page2Html, /Newest on page 2 \(v0\.1\.112\): Installed on main host\./);
assert.doesNotMatch(page2Html, /Newest release v0\.1\.112/);
assert.ok(listHtml.indexOf("v0.1.112") < listHtml.indexOf("v0.1.111"));
assert.ok(listHtml.indexOf("v0.1.111") < listHtml.indexOf("v0.1.110"));
const failedInstall = api.summarizeRelease({version: "0.1.2", stages: {cut: stage("done"), rehearsal_run: stage("done"), installed: stage("failed")}});
assert.equal(failedInstall.status, "Install failed on main host");
assert.equal(failedInstall.tone, "bad");
const bogus = api.summarizeRelease({version: "0.1.1", stages: {cut: {state: "bogus"}}});
assert.equal(bogus.status, "Publication not known");
assert.equal(bogus.tone, "warn");
assert.doesNotMatch(api.showPipeline(releases[1]), /Installed on the main host<\/td><td[^>]*class="ok"/);
"""],
        cwd=machinery_path("api/dashboards"), input=html,
        capture_output=True, check=False, text=True, timeout=10,
    )
    assert out.returncode == 0, out.stderr

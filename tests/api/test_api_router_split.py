"""
Tests for the Blue/Gold API router split.

Validates:
  1. All Blue endpoints return 200
  2. All Gold endpoints return 200
  3. All shared endpoints return 200
  4. Old Blue paths at /api/batch/ are gone (404)
  5. Static dashboard serving rejects path traversal
"""

from fastapi.testclient import TestClient

from lu_machinery.api.main import app, create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY

client = TestClient(app)

# ==================== Endpoint existence ====================


# ==================== Old paths are gone ====================


# ==================== Static file serving ====================

class TestStaticServing:
    """Dashboard HTML should be servable."""

    def test_stored_files_cannot_execute_with_monitor_origin(self, tmp_path):
        """Defect class: a stored response executes in the Monitor origin."""
        reports = tmp_path / "docs" / "reports"
        reports.mkdir(parents=True)
        files = {
            "report.html": ("<p>Report</p>", "text/html"),
            "report.svg": ('<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml"),
            "report.js": ("document.title = 'Report';", "text/plain"),
            "report.txt": ("Report", "text/plain"),
        }
        for name, (body, _) in files.items():
            (reports / name).write_text(body, encoding="utf-8")
        local = TestClient(create_app(fixture_context(tmp_path), product=EMPTY))

        for prefix in ("artifacts", "files"):
            for name, (body, media_type) in files.items():
                url = f"/{prefix}/reports/{name}"
                response = local.get(url)
                assert response.status_code == 200, url
                assert response.text == body, url
                assert response.headers["content-type"].split(";")[0] == media_type, url
                assert response.headers["content-security-policy"] == "sandbox; frame-ancestors 'none'", url
                assert response.headers["x-content-type-options"] == "nosniff", url

    def test_monitor_dashboards_keep_scripts(self, tmp_path):
        """Defect class: the stored-file sandbox disables Monitor dashboards."""
        dashboards = tmp_path / "dashboards"
        dashboards.mkdir()
        page = '<main>Monitor</main><script src="/monitor.js"></script>'
        script = "document.title = 'Monitor';"
        (dashboards / "index.html").write_text(page, encoding="utf-8")
        (dashboards / "artifacts.html").write_text(page, encoding="utf-8")
        (dashboards / "monitor.js").write_text(script, encoding="utf-8")
        (tmp_path / "docs" / "reports").mkdir(parents=True)
        local = TestClient(create_app(fixture_context(tmp_path), product=EMPTY))

        for url in ("/machinery", "/artifacts/", "/artifacts/reports"):
            response = local.get(url)
            assert response.status_code == 200, url
            assert response.text == page, url
            assert "sandbox" not in response.headers.get("content-security-policy", ""), url

        asset = local.get("/monitor.js")
        assert asset.status_code == 200
        assert asset.text == script
        assert asset.headers["content-type"].split(";")[0] in {"application/javascript", "text/javascript"}

    def test_machinery_pages_refuse_framing_and_type_sniffing(self, tmp_path, monkeypatch):
        """Defect class: a Monitor response (page, asset, 404 page, stored artifact, unhandled 500) can be framed or type-sniffed."""
        dashboards = tmp_path / "dashboards"
        dashboards.mkdir()
        (dashboards / "index.html").write_text("<main>Monitor</main>", encoding="utf-8")
        (dashboards / "artifacts.html").write_text("<main>Artifacts</main>", encoding="utf-8")
        (dashboards / "monitor.js").write_text("document.title = 'Monitor';", encoding="utf-8")
        (tmp_path / "docs" / "reports").mkdir(parents=True)
        (tmp_path / "docs" / "reports" / "note.md").write_text("# Note\n", encoding="utf-8")
        local = TestClient(create_app(fixture_context(tmp_path), product=EMPTY))
        expected = {
            "/machinery": 200, "/artifacts/": 200, "/monitor.js": 200, "/no-such-page": 404,
            "/artifacts/reports/note.md": 200, "/api/health": 200,
        }

        responses = {url: local.get(url) for url in expected}

        assert {url: r.status_code for url, r in responses.items()} == expected
        for url, response in responses.items():
            assert response.headers["x-frame-options"] == "DENY", url
            assert response.headers["x-content-type-options"] == "nosniff", url
        assert responses["/machinery"].headers["content-security-policy"] == "frame-ancestors 'none'"
        # A route's own policy is kept, with the framing refusal added.
        assert responses["/artifacts/reports/note.md"].headers["content-security-policy"] == "sandbox; frame-ancestors 'none'"

        # Starlette answers an unhandled exception outside every app middleware.
        import lu_machinery.api.main as api_main

        def broken(*_args, **_kwargs):
            raise RuntimeError("probe failed")

        monkeypatch.setattr(api_main, "_health_instance_identity", broken)
        failed = TestClient(create_app(fixture_context(tmp_path), product=EMPTY), raise_server_exceptions=False).get(
            "/api/health"
        )
        assert failed.status_code == 500
        assert failed.headers["x-frame-options"] == "DENY"
        assert failed.headers["x-content-type-options"] == "nosniff"
        assert failed.headers["content-security-policy"] == "frame-ancestors 'none'"

    def test_static_path_traversal_is_rejected(self, tmp_path, monkeypatch):

        import lu_machinery.api.main as api_main

        dashboards_dir = tmp_path / "dashboards"
        dashboards_dir.mkdir()
        (dashboards_dir / "index.html").write_text("ok", "utf-8")
        outside_file = tmp_path / "secret.txt"
        outside_file.write_text("secret", "utf-8")

        base_ctx = api_main.app.state.ctx
        patched_ctx = base_ctx.with_roots(dashboards_dir=dashboards_dir)
        monkeypatch.setattr(api_main.app.state, "ctx", patched_ctx)

        r = client.get("/%2e%2e/secret.txt")

        assert r.status_code == 403
        assert r.json()["detail"] == "Path traversal not allowed"

    def test_artifacts_page_that_no_one_ships_is_not_found(self, tmp_path, monkeypatch):
        """Defect class: with no artifacts.html in the dashboards directory and none declared by
        the product, /artifacts/ handed a missing file to FileResponse and answered HTTP 500 (#722)."""

        import lu_machinery.api.main as api_main

        dashboards_dir = tmp_path / "dashboards"
        dashboards_dir.mkdir()
        patched_ctx = api_main.app.state.ctx.with_roots(dashboards_dir=dashboards_dir)
        monkeypatch.setattr(api_main.app.state, "ctx", patched_ctx)
        monkeypatch.setattr(api_main.app.state, "product", None, raising=False)

        r = TestClient(app, raise_server_exceptions=False).get("/artifacts/")

        assert r.status_code == 404

    def test_health_caches_git_checkout_sha_until_head_moves(self, tmp_path, monkeypatch):
        """Defect class: repeated git rev-parse HEAD subprocess on unchanged repo HEAD, or stale SHA after commit."""
        import subprocess

        from fastapi import FastAPI

        import lu_machinery.api.main as api_main

        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, timeout=30)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, timeout=30)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, timeout=30)
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, timeout=30)
        subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "first"], cwd=repo, check=True, timeout=30)
        sha1 = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True, timeout=30
        ).stdout.strip()

        ctx = fixture_context(tmp_path).with_roots(live_repo_root=repo)
        api_main._HEALTH_GIT_SHA_CACHE.clear()
        git_runs = 0
        real_subproc = subprocess.run

        def spy_run(args, *a, **kw):
            nonlocal git_runs
            if args == ["git", "--no-optional-locks", "rev-parse", "HEAD"]:
                git_runs += 1
            return real_subproc(args, *a, **kw)

        monkeypatch.setattr(api_main.subprocess, "run", spy_run)
        health_app = FastAPI()
        health_app.state.ctx = ctx
        health_app.include_router(api_main.core_router)

        with TestClient(health_app, base_url="http://127.0.0.1:8765") as local:
            assert local.get("/api/health").json()["instance"]["checkout_sha"] == sha1
            assert local.get("/api/health").json()["instance"]["checkout_sha"] == sha1
            assert git_runs == 1

            (repo / "a.txt").write_text("two\n", encoding="utf-8")
            real_subproc(["git", "add", "a.txt"], cwd=repo, check=True, timeout=30)
            real_subproc(["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "second"], cwd=repo, check=True, timeout=30)
            sha2 = real_subproc(
                ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True, timeout=30
            ).stdout.strip()
            assert sha2 != sha1

            assert local.get("/api/health").json()["instance"]["checkout_sha"] == sha2
            assert git_runs == 2

"""Tests for per-host project state routes and drift semantics (#7188)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import project_state_router as router_mod
from lu_machinery.api.main import app
from lu_machinery.api.project_state_collect import collect_local_document
from lu_machinery.api.project_state_sanitize import ProjectStateValidationError, validate_report_document
from lu_machinery.api.project_state_store import REPORT_TTL_SECONDS, reset_project_state_store, upsert_report
from tests import _host_path_guard as guard

loop_client = TestClient(
    app,
    base_url="http://127.0.0.1",
    client=("127.0.0.1", 50000),
    raise_server_exceptions=False,
)
client = TestClient(app, raise_server_exceptions=False)

_PLACEHOLDER_MAP = "teach-box=host-teacher,worker-box=host-worker"
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_ALIAS_LEAKS = guard.HOST_ALIASES

SHA_MAIN = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
SHA_OLD = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
SHA_HEAD = "cccccccccccccccccccccccccccccccccccccccc"


def _primary(
    *,
    origin_main_sha: str = SHA_MAIN,
    head_sha: str = SHA_HEAD,
    origin_main_age_s: float = 120.0,
    dirty_count: int = 0,
) -> dict[str, Any]:
    return {
        "head_sha": head_sha,
        "origin_main_sha": origin_main_sha,
        "origin_main_age_s": origin_main_age_s,
        "ahead": 1,
        "behind": 0,
        "dirty_count": dirty_count,
    }


def _service(
    name: str,
    *,
    state: str = "running",
    repo: str = "learn-ukrainian",
    serving_mode: str = "release",
    serving_sha: str | None = SHA_MAIN,
    checkout_sha: str | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "state": state,
        "repo": repo,
        "serving_mode": serving_mode,
        "serving_sha": serving_sha,
        "checkout_sha": checkout_sha,
    }


def _document(
    host_id: str = "host-worker",
    *,
    primary: dict[str, Any] | None = None,
    services: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "host_id": host_id,
        "primary": primary or _primary(),
        "worktrees": {"count": 2},
        "services": services or [_service("api")],
        "collected_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


@pytest.fixture(autouse=True)
def _clear_store() -> None:
    reset_project_state_store()
    router_mod.reset_local_document_cache()
    yield
    reset_project_state_store()
    router_mod.reset_local_document_cache()


def _post_report(document: dict[str, Any]) -> Any:
    return loop_client.post("/api/fleet/projects/v1/report", json=document)


def test_get_projects_schema_and_unknown_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MONITOR_OCCUPANCY_HOST_IDS", raising=False)
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())
    # Unmapped host-job is not a default glance / queryable id.
    denied = client.get("/api/fleet/projects/v1?host_id=host-job")
    assert denied.status_code == 400
    assert denied.json()["detail"] == "unknown host_id"

    response = client.get("/api/fleet/projects/v1?host_id=host-teacher")
    assert response.status_code == 200
    data = response.json()
    assert data["schema"] == "monitor-project-state.v1"
    host = data["hosts"]["host-teacher"]
    assert host["freshness"] == "unknown"
    assert host["primary"] is None
    assert host["services"] == []


def test_mapped_host_job_stays_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    # A leftover prod env can still map a canonical alias at host-job. The
    # mapping must not resurrect it as a glance row, a queryable id, or an
    # allowed reporter.
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "atlas-runner=host-job,hramatka=host-teacher")
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())

    default_glance = client.get("/api/fleet/projects/v1")
    assert default_glance.status_code == 200
    assert sorted(default_glance.json()["hosts"].keys()) == ["host-teacher", "mac-operator"]

    denied = client.get("/api/fleet/projects/v1?host_id=host-job")
    assert denied.status_code == 400
    assert denied.json()["detail"] == "unknown host_id"

    posted = _post_report(_document("host-job"))
    assert posted.status_code == 400
    assert posted.json()["detail"] == "unknown host_id"


def test_post_report_loopback_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    posted = _post_report(_document())
    assert posted.status_code == 200
    remote = client.post("/api/fleet/projects/v1/report", json=_document())
    assert remote.status_code == 403

    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())
    live = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]
    assert live["freshness"] == "fresh"
    assert live["services"][0]["drift"] is False

    upsert_report(
        _document(),
        now_mono=time.monotonic() - REPORT_TTL_SECONDS - 1,
    )
    expired = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]
    assert expired["freshness"] == "unknown"


def test_oversized_body_is_refused_before_a_route_without_its_own_bound_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a route that names no body limit parses a body of any size, declared or streamed."""
    from lu_machinery.api import epics_router

    reached: list[str] = []
    monkeypatch.setattr(epics_router, "_check_mutation_peer", lambda _request: reached.append("route"))
    url = "/api/epics/v1/epic:1/claim"
    headers = {"Content-Type": "application/json"}
    oversized = json.dumps({"note": "x" * (300 * 1024)}).encode()  # past the 256 KiB bound
    declared = loop_client.post(url, content=oversized, headers=headers)
    streamed = loop_client.post(url, content=iter([oversized[:4096], oversized[4096:]]), headers=headers)
    assert (declared.status_code, streamed.status_code) == (413, 413)
    assert declared.json()["detail"] == streamed.json()["detail"] == "request body too large"
    assert reached == []


def test_post_report_bounds_body_and_stored_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a report parsed before its peer and size are checked, or stored with unbounded or foreign members."""
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    url = "/api/fleet/projects/v1/report"
    # A remote peer is refused before the body is parsed: invalid JSON still gets 403, not 422.
    remote = client.post(url, content=b"not json", headers={"Content-Type": "application/json"})
    assert remote.status_code == 403
    huge = b"x" * (router_mod.MAX_REPORT_BODY_BYTES + 1)
    assert loop_client.post(url, content=huge, headers={"Content-Type": "application/json"}).status_code == 413
    # Nesting inside the byte limit is refused with a 422, never a parser stack overflow (500).
    nested = b"[" * 50_000 + b"]" * 50_000
    assert loop_client.post(url, content=nested, headers={"Content-Type": "application/json"}).status_code == 422

    too_many_services = _document(services=[_service(f"svc{n}") for n in range(router_mod.MAX_REPORT_SERVICES + 1)])
    assert _post_report(too_many_services).status_code == 422
    too_many_lanes = {**_document(), "lane_usage": [{}] * (router_mod.MAX_REPORT_LANE_USAGE + 1)}
    assert _post_report(too_many_lanes).status_code == 422
    for foreign in (
        {**_document(), "primary": {**_primary(), "note": "x" * 1000}},
        {**_document(), "worktrees": {"count": 2, "paths": ["/srv/x"]}},
    ):
        refused = _post_report(foreign)
        assert (refused.status_code, refused.json()["detail"]) == (400, "invalid project state report")
    assert _post_report(_document()).status_code == 200


def test_drift_matrix_release_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())
    doc = _document(services=[_service("api", serving_sha=SHA_OLD)])
    _post_report(doc)
    host = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]
    assert host["services"][0]["drift"] is True
    assert "drift:api" in host["attention"]


def test_drift_matrix_checkout_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())
    doc = _document(
        services=[
            _service(
                "sources",
                serving_mode="checkout",
                serving_sha=None,
                checkout_sha=SHA_OLD,
            )
        ]
    )
    _post_report(doc)
    service = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]["services"][0]
    assert service["serving_mode"] == "checkout"
    assert service["drift"] is True


def test_drift_matrix_stopped_and_sibling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())
    doc = _document(
        services=[
            _service("api", state="stopped", serving_sha=None),
            _service("work", repo="sibling", serving_mode="checkout", checkout_sha=SHA_OLD),
        ]
    )
    _post_report(doc)
    services = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]["services"]
    assert services[0]["drift"] == "unknown"
    assert services[1]["drift"] == "not_applicable"


def test_drift_matrix_stale_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())
    doc = _document(
        primary=_primary(origin_main_age_s=4000.0),
        services=[_service("api", serving_sha=SHA_OLD)],
    )
    _post_report(doc)
    host = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]
    assert host["services"][0]["drift"] == "unknown"
    assert "stale_upstream" in host["attention"]


def test_report_validation_rejects_forbidden_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    # Construct the RFC1918 probe so the OPSEC staged-file scanner does not
    # treat this rejection fixture as a leak.
    forbidden_ip = ".".join(("10", "0", "0", "1"))
    assert _post_report({**_document(), "host_id": forbidden_ip}).status_code == 400
    for alias in _ALIAS_LEAKS:
        assert _post_report({**_document(), "host_id": alias}).status_code == 400
    bad_doc = _document()
    bad_doc["services"] = [
        {
            "name": "api",
            "state": "running",
            "repo": "learn-ukrainian",
            "serving_mode": "release",
            "serving_sha": "/Users/foo/aaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "checkout_sha": None,
        }
    ]
    assert _post_report(bad_doc).status_code == 400


def _unknown_service(name: str = "api", **overrides: Any) -> dict[str, Any]:
    row = {
        **_service(name, serving_mode="unknown", serving_sha=None),
        "unresolved_reason": "cwd_not_git_repo",
    }
    row.update(overrides)
    return row


def test_unresolved_running_service_is_stored_and_rendered_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """#8591: one unresolvable service is reported explicitly, never failing the report."""
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())
    posted = _post_report(_document(services=[_unknown_service(), _service("sources")]))
    assert posted.status_code == 200, posted.text
    host = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]
    unresolved, resolved = host["services"]
    assert unresolved["serving_mode"] == "unknown"
    assert unresolved["unresolved_reason"] == "cwd_not_git_repo"
    assert unresolved["drift"] == "unknown"
    assert "drift:api" not in host["attention"]
    assert resolved["unresolved_reason"] is None
    assert resolved["drift"] is False


@pytest.mark.parametrize(
    ("service", "message"),
    [
        (
            _service("api", serving_mode="checkout", serving_sha=None, checkout_sha=None),
            "checkout mode requires checkout_sha when running",
        ),
        (_unknown_service(serving_sha=SHA_MAIN), "unknown mode must not carry a sha"),
        (_unknown_service(checkout_sha=SHA_MAIN), "unknown mode must not carry a sha"),
        (_unknown_service(unresolved_reason="lsof_exploded"), "invalid unresolved_reason"),
        (_unknown_service(unresolved_reason=None), "invalid unresolved_reason"),
        (_unknown_service(unresolved_reason=["cwd_unreadable"]), "invalid unresolved_reason"),
        (_unknown_service(state="stopped"), "unknown mode is only valid when running"),
        (
            {**_service("api"), "unresolved_reason": "no_listener_pid"},
            "unresolved_reason requires unknown mode",
        ),
        (_service("api", serving_mode="guessed"), "invalid serving_mode"),
        ({**_service("api"), "serving_mode": ["release"]}, "invalid serving_mode"),
    ],
)
def test_malformed_serving_identity_is_still_rejected(
    monkeypatch: pytest.MonkeyPatch, service: dict[str, Any], message: str
) -> None:
    with pytest.raises(ProjectStateValidationError, match=message):
        validate_report_document(_document(services=[service]))
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    assert _post_report(_document(services=[service])).status_code == 400


def test_projects_opsec_no_paths_or_hostnames(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: set())
    _post_report(_document())
    text = json.dumps(client.get("/api/fleet/projects/v1").json()).lower()
    assert _IP.findall(text) == []
    for alias in _ALIAS_LEAKS:
        assert alias not in text
    assert "/users/" not in text


def test_health_serving_fields_and_opaque_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-worker")
    data = client.get("/api/health").json()["instance"]
    assert data["host"] == "host-worker"
    assert data["checkout_sha"] == data["git_sha"]
    assert data["serving_mode"] in {"release", "checkout"}
    hostname = __import__("socket").gethostname()
    assert data["host"] != hostname


def test_health_release_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    release_sha = SHA_MAIN
    release_dir = tmp_path / ".runtime" / "api" / "releases" / release_sha
    release_dir.mkdir(parents=True)
    (release_dir / ".release-manifest.json").write_text(
        json.dumps({"sha": release_sha, "tree_sha256": "a" * 64}),
        encoding="utf-8",
    )
    base_ctx = app.state.ctx
    patched_ctx = base_ctx.with_roots(project_root=release_dir)
    monkeypatch.setattr(app.state, "ctx", patched_ctx)
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-worker")
    instance = client.get("/api/health").json()["instance"]
    assert instance["serving_mode"] == "release"
    assert instance["serving_sha"] == release_sha


def test_in_process_self_host_is_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-worker")
    monkeypatch.setattr(router_mod, "_live_local_document", lambda host_id: _document(host_id))
    host = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]
    assert host["freshness"] == "fresh"
    assert host["age_s"] == 0.0


def test_self_host_reads_the_product_checkout_not_the_process_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Defect class: the in-process self-host collector read the API process's working directory.

    The Monitor runs from its state directory, which is not a checkout, so its own host was
    always unknown while the reporter unit posted every five minutes (#2118). It reads the
    configured product checkout, and with no readable checkout it serves the reporter's
    stored report with that report's own age.
    """
    from lu_machinery.api import project_state_collect

    repo = tmp_path / "product"
    repo.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    for command in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
    ):
        subprocess.run(["git", "-C", str(repo), *command], check=True, capture_output=True, env=env, timeout=30)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.chdir(state)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(repo))
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-worker")
    monkeypatch.setattr(router_mod, "_self_host_ids", lambda: {"host-worker"})
    monkeypatch.setattr(project_state_collect, "collect_service_row", lambda definition, **_: _service("api"))
    monkeypatch.setattr(project_state_collect, "collect_local_workers_for_reporter", lambda: None)

    host = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]
    assert host["freshness"] == "fresh"
    assert host["primary"] is not None and host["worktrees"] == {"count": 1}

    router_mod.reset_local_document_cache()
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(state))
    reported = _document("host-worker")
    assert _post_report(reported).status_code == 200
    host = client.get("/api/fleet/projects/v1?host_id=host-worker").json()["hosts"]["host-worker"]
    assert host["freshness"] == "fresh" and host["collected_at"] == reported["collected_at"]
    assert host["age_s"] is not None and host["primary"] is not None


def test_never_fetched_checkout_serves_unknown_upstream_age(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Defect class: a checkout with origin/main but no FETCH_HEAD (every fresh clone) made the
    collector report origin_main_age_s as inf, which JSON cannot encode, so the projects read
    answered HTTP 500 (#722). The unknown age is null, counts as stale, and still validates."""
    repo = tmp_path / "fresh clone"
    repo.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    for command in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
    ):
        subprocess.run(["git", "-C", str(repo), *command], check=True, capture_output=True, env=env, timeout=30)
    assert not (repo / ".git" / "FETCH_HEAD").exists()
    document = collect_local_document("host-worker", repo_root=repo, service_state=lambda name: "stopped")
    assert document is not None
    validate_report_document(document)

    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", _PLACEHOLDER_MAP)
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-worker")
    monkeypatch.setattr(router_mod, "_live_local_document", lambda host_id: document)
    response = client.get("/api/fleet/projects/v1?host_id=host-worker")
    assert response.status_code == 200, response.text
    host = response.json()["hosts"]["host-worker"]
    assert host["primary"]["origin_main_age_s"] is None
    assert "stale_upstream" in host["attention"]


def test_future_collected_at_cannot_be_admitted():
    """Defect class: a collected_at past the stated future tolerance was stored.

    A stamp inside the retired 60s window must be rejected. Anything past the
    named allowance is rejected, and a stamp exactly at the allowance is kept.
    """
    from lu_machinery.api.project_state_store import (
        COLLECTED_AT_FUTURE_TOLERANCE_S,
        CollectedAtError,
        parse_collected_at,
    )

    now = datetime(2026, 1, 1, tzinfo=UTC)
    within = now + timedelta(seconds=COLLECTED_AT_FUTURE_TOLERANCE_S)
    assert parse_collected_at(within.strftime("%Y-%m-%dT%H:%M:%SZ"), now=now) == within
    beyond = within + timedelta(seconds=1)
    with pytest.raises(CollectedAtError, match="in the future"):
        parse_collected_at(beyond.strftime("%Y-%m-%dT%H:%M:%SZ"), now=now)
    with pytest.raises(CollectedAtError, match="in the future"):
        parse_collected_at("2026-01-01T00:01:00Z", now=now)


def test_failed_git_status_cannot_publish_clean_primary(tmp_path, monkeypatch):
    """Defect class: a failed primary git read was published as a healthy number.

    ``git status`` failure must not yield dirty_count 0, and ``git worktree list``
    failure must not yield worktrees.count 0. Both withhold the report.
    """
    from lu_machinery.api import project_state_collect

    real_git = project_state_collect._git

    def git(_root, command, *_args):
        if command == "status":
            return None
        if command == "rev-list":
            return "0 0"
        return "a" * 40

    monkeypatch.setattr(project_state_collect, "_git", git)
    monkeypatch.setattr(project_state_collect, "origin_main_age_s", lambda _: None)
    assert project_state_collect.collect_primary_state(tmp_path) is None
    assert (
        project_state_collect.collect_local_document(
            "host-worker", repo_root=tmp_path, service_state=lambda name: "stopped"
        )
        is None
    )

    repo = tmp_path / "primary"
    repo.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    for command in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
    ):
        subprocess.run(["git", "-C", str(repo), *command], check=True, capture_output=True, env=env, timeout=30)
    (repo / ".git" / "FETCH_HEAD").write_text("", encoding="utf-8")

    def fail_worktree(cwd, *args):
        if args[:1] == ("worktree",):
            return None
        return real_git(cwd, *args)

    monkeypatch.setattr(project_state_collect, "_git", fail_worktree)
    assert project_state_collect.collect_worktree_count(repo) is None
    assert (
        project_state_collect.collect_local_document(
            "host-worker", repo_root=repo, service_state=lambda name: "stopped"
        )
        is None
    )

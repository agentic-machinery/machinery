"""Unmocked TestClient probe for /api/fleet/workers/v1 (#7187, #7265)."""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import json
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from lu_machinery.api import fleet_workers_collect as workers_collect
from lu_machinery.api import fleet_workers_router
from lu_machinery.api.fleet_workers_collect import UNATTRIBUTED_HOST_ID, workers_payload
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.occupancy_local import write_marker
from lu_machinery.api.project_state_store import upsert_report
from lu_machinery.dispatcher import placement


@contextmanager
def _snapshot_client(ctx):
    snapshot_app = FastAPI()
    snapshot_app.state.ctx = ctx
    snapshot_app.include_router(fleet_workers_router.router, prefix="/api/fleet")
    with TestClient(snapshot_app) as running:
        deadline = time.monotonic() + 5
        while True:
            try:
                fleet_workers_router.workers_snapshot(snapshot_app.state.ctx).read()
                break
            except HTTPException as exc:
                assert exc.status_code == 503
                assert time.monotonic() < deadline, "initial snapshot did not become ready"
                time.sleep(0.01)
        yield running


def _workers_get(path, ctx):
    with _snapshot_client(ctx) as running:
        return running.get(path)


def _host_by_id(payload: dict, host_id: str) -> dict:
    hosts = payload["hosts"]
    assert isinstance(hosts, list)
    for host in hosts:
        if host.get("host_id") == host_id:
            return host
    raise AssertionError(f"host {host_id!r} not in {hosts!r}")


def test_unmocked_workers_route_with_fixture_stores(tmp_path: Path, monkeypatch) -> None:
    """A stale project report must not hide a fresh dispatch and marker or double-count their driver."""
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    started = datetime.now(UTC).isoformat()
    (tasks / "live-task.json").write_text(
        json.dumps(
            {
                "task_id": "live-task",
                "schema_version": 2,
                "agent": "cursor",
                "status": "running",
                "pid": os.getpid(),
                "started_at": started,
                "run_nonce": "probe-nonce-1234",
            }
        ),
        encoding="utf-8",
    )

    markers = tmp_path / "markers"
    write_marker(kind="service", task_id="svc-1", host_id="host-worker", agent="codex", path=markers)

    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture-a=host-teacher,fixture-b=host-worker")
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-worker")
    monkeypatch.setenv("MONITOR_OCCUPANCY_MARKERS", str(markers))
    monkeypatch.setattr(
        fleet_workers_router, "get_cached_local_document",
        lambda host_id: SimpleNamespace(freshness="stale", age_s=600.0),
    )
    upsert_report({
        "host_id": "host-teacher", "collected_at": started.replace("+00:00", "Z"),
        "workers": [{"kind": "job", "agent": "codex", "id": "remote-job", "state": "live", "age_s": 2}],
    }, store=ctx.stores.report_store)
    _seed_local_driver_lease(ctx.roots.session_streams_db_path)
    with sqlite3.connect(ctx.roots.session_streams_db_path) as db:
        db.execute(
            "UPDATE stream_leases SET holder_harness = ?, holder_agent = ?, holder_task_id = ?, holder_instance_id = ?",
            ("dispatch-turn", "cursor", "live-task", "probe-nonce-1234"),
        )
        db.execute("INSERT INTO sessions VALUES ('epic:7300', 'sess-other', 'open')")
        db.execute(
            """INSERT INTO stream_leases
               SELECT 'epic:7300', 'sess-other', state, 'claude', 'claude-code',
                      'inst-other', 'task-other', 'unmapped-fixture', heartbeat_at, expires_at
               FROM stream_leases""",
        )

    response = _workers_get("/api/fleet/workers/v1?host_id=host-worker", ctx)
    assert response.status_code == 200
    payload = response.json()
    assert payload["schema"] == "monitor-fleet-workers.v1"
    assert isinstance(payload["hosts"], list)
    host = _host_by_id(payload, "host-worker")
    assert host["workers_status"] == "reported"
    assert (host["freshness"], host["age_s"]) == ("stale", 600.0)
    assert host["worker_freshness"] == "fresh"
    assert payload["counts"]["live"] == 2
    assert payload["counts"]["hosts_unknown"] == 0
    kinds = {row["kind"] for row in host["workers"]}
    assert "delegate" in kinds
    delegate = next(row for row in host["workers"] if row["kind"] == "delegate")
    assert delegate["state"] == "live"
    assert delegate["harness"] is None and delegate["epic"] is None
    driver = next(row for row in host["workers"] if row["kind"] == "driver")
    assert driver["id"] == f"turn-{delegate['run_id']}"
    assert driver["task_id"] == "live-task"
    assert driver["represented_by_dispatch"] is True
    assert "probe-nonce-1234" not in response.text
    local = workers_payload(
        host_id="host-worker", tasks_dir=tasks, session_db=ctx.roots.session_streams_db_path, markers_root=markers,
    )
    assert local["counts"]["live"] == 2  # One dispatch and one marker.

    combined = _workers_get("/api/fleet/workers/v1", ctx).json()
    assert combined["counts"]["live"] == 3
    assert UNATTRIBUTED_HOST_ID not in {host["host_id"] for host in combined["hosts"]}
    assert [row["task_id"] for row in combined["unmapped_workers"]] == ["task-other"]
    assert "unmapped-fixture" not in json.dumps(combined)
    remote = _host_by_id(combined, "host-teacher")
    assert remote["freshness"] == "fresh"
    assert {(row["kind"], row["task_id"]) for row in remote["workers"]} == {("job", "remote-job")}

    print(
        "UNMOCKED_WORKERS_PROBE_OK",
        json.dumps({"delegate_kinds": sorted(kinds)}),
    )


def test_stale_worker_scan_is_unknown_even_with_fresh_projects() -> None:
    """A fresh project report cannot certify a retained live row from a stale worker scan."""
    payload = {"counts": {}, "hosts": [{
        "host_id": "host-worker", "freshness": "fresh", "worker_freshness": "stale",
        "workers_status": "reported", "workers": [{"state": "live"}],
    }]}
    workers_collect.reconcile_worker_counts(payload)
    assert payload["counts"]["live"] == 0
    assert payload["counts"]["hosts_unknown"] == 1


def _placement_settings(path: Path, servers: tuple[str, ...]) -> None:
    path.write_text(json.dumps({
        "settings": {"enabled": True}, "protocol_version": 1, "wheel_sha256": "0" * 64,
        "bind_address": "10.20.30.1", "private_network_subnet_cidr": "10.20.30.0/24",
        "servers": {name: {"address": "10.20.30.2", "host_key_alias": "fixture", "identity_file": str(path),
                           "known_hosts_file": str(path), "weight": "manual_only", "worker_limit": 1,
                           "classes": ["codex:read-only"], "runner_reserve_bytes": 16} for name in servers},
        "classes": {"codex:read-only": {"memory_bytes": 64, "cpu": 1}},
    }), encoding="utf-8")
    path.chmod(0o600)


def test_worker_freshness_explains_missing_reports(tmp_path: Path, monkeypatch) -> None:
    """Defect class: the same unknown freshness hides missing worker evidence."""
    ctx = fixture_context(tmp_path)
    (ctx.roots.batch_state_dir / "tasks").mkdir(parents=True)
    settings = tmp_path / "placement.json"
    _placement_settings(settings, ())
    monkeypatch.setenv(placement.SETTINGS_ENV, str(settings))
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture-a=host-reported,fixture-b=host-missing")
    upsert_report({
        "host_id": "host-reported",
        "collected_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "workers": [{"kind": "job", "agent": "codex", "id": "report-job", "state": "live", "age_s": 2}],
    }, store=ctx.stores.report_store)

    with _snapshot_client(ctx) as running:
        response = running.get("/api/fleet/workers/v1")
        missing_only = running.get("/api/fleet/workers/v1?host_id=host-missing")
    assert response.status_code == missing_only.status_code == 200
    payload = response.json()
    reporter = _host_by_id(payload, "host-reported")
    assert (reporter["worker_freshness"], reporter["workers_status"], reporter["reason"]) == ("fresh", "reported", None)
    missing = _host_by_id(payload, "host-missing")
    assert (missing["worker_freshness"], missing["workers_status"], missing["reason"]) == (
        "unknown", "unreported", "worker_report_missing",
    )
    assert payload["counts"]["live"] == 1
    assert missing_only.json()["attention"] == ["unreported:host-missing"]


def test_workers_view_lists_every_configured_placement_server(tmp_path: Path, monkeypatch) -> None:
    """Defect class: a configured placement server is missing from ``hosts`` (its placed runs read as main's, or
    vanish), or unreadable placement settings silently read as no placement servers."""
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    started = datetime.now(UTC).isoformat()
    for task_id, server in (("main-task", "main"), ("placed-task", "host-delta")):
        (tasks / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "schema_version": 2, "agent": "codex", "status": "running", "pid": os.getpid(),
            "started_at": started, "run_nonce": f"{task_id}-nonce", "server": server,
            "placement": {"server": server},
        }), encoding="utf-8")
    settings = tmp_path / "placement.json"
    _placement_settings(settings, ("host-delta", "host-idle"))
    monkeypatch.setenv(placement.SETTINGS_ENV, str(settings))
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture-a=host-teacher")
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-teacher")
    stores = {"tasks_dir": tasks, "session_db": ctx.roots.session_streams_db_path, "markers_root": tmp_path / "m"}

    payload = workers_payload(**stores)
    delegates = {host["host_id"]: [row["id"] for row in host["workers"] if row["kind"] == "delegate"]
                 for host in payload["hosts"]}
    assert (delegates["host-teacher"], delegates["host-delta"], delegates["host-idle"]) == (
        ["main-task"], ["placed-task"], [])
    assert _host_by_id(payload, "host-delta")["workers_status"] == "reported"
    assert "placement_settings_unreadable" not in payload["attention"]
    only_peer = workers_payload(host_id="host-delta", **stores)
    assert [(host["host_id"], [row["id"] for row in host["workers"]]) for host in only_peer["hosts"]] == [
        ("host-delta", ["placed-task"])]

    settings.write_text("{", encoding="utf-8")
    assert "placement_settings_unreadable" in workers_payload(**stores)["attention"]


def test_placed_runs_join_every_host_kind_and_inventory_problems_reach_every_projection(
    tmp_path: Path, monkeypatch,
) -> None:
    """Defect class: a placed run vanishes or is published under a non-opaque name, a reporting host's own rows are
    replaced by its placed runs, a run placed through a dispatch-time settings override has no host, or a host
    filter hides that the placement inventory is unreadable."""
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    started = datetime.now(UTC).isoformat()
    for task_id, server in (("on-reporter", "host-worker"), ("on-self", "host-teacher"),
                            ("on-override", "host-epsilon"), ("on-dotted", "peer.example")):
        (tasks / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "schema_version": 2, "agent": "codex", "status": "running", "pid": os.getpid(),
            "started_at": started, "run_nonce": f"{task_id}-nonce", "placement": {"server": server},
        }), encoding="utf-8")
    settings = tmp_path / "placement.json"
    _placement_settings(settings, ("host-worker", "host-teacher", "peer.example"))
    monkeypatch.setenv(placement.SETTINGS_ENV, str(settings))
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture-a=host-teacher,fixture-b=host-worker")
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-teacher")
    upsert_report({
        "host_id": "host-worker", "collected_at": started.replace("+00:00", "Z"),
        "workers": [{"kind": "job", "agent": "codex", "id": "remote-job", "state": "live", "age_s": 2}],
    }, store=ctx.stores.report_store)
    stores = {"tasks_dir": tasks, "session_db": ctx.roots.session_streams_db_path, "markers_root": tmp_path / "m",
              "report_store": ctx.stores.report_store}

    payload = workers_payload(**stores)
    rows = {host["host_id"]: sorted(row["id"] for row in host["workers"]) for host in payload["hosts"]}
    assert rows["host-worker"] == ["on-reporter", "remote-job"]
    assert rows["host-teacher"] == ["on-self"]
    assert rows["host-epsilon"] == ["on-override"]
    assert "peer.example" not in json.dumps(payload)
    assert [row["id"] for row in payload["unmapped_workers"]] == ["on-dotted"]
    assert "placement_server_not_opaque" in payload["attention"]

    settings.write_text("{", encoding="utf-8")
    projections: dict = {}
    workers_collect._build_workers_payload(host_payloads=projections, **stores)
    assert {key: "placement_settings_unreadable" in value["attention"] for key, value in projections.items()} == (
        dict.fromkeys(projections, True))
    assert [row["id"] for row in _host_by_id(projections["host-epsilon"], "host-epsilon")["workers"]] == [
        "on-override"]


def test_placed_runs_need_no_local_claim_or_peer_report_and_reserved_names_stay_unpublished(
    tmp_path: Path, monkeypatch,
) -> None:
    """Defect class: a Monitor that claims no local host drops the runs it placed, a mapped placement server with no
    current report of its own loses its live placed runs from the count, or a reserved name (``local``,
    ``unattributed``) is published as a host or silently drops its runs."""
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    started = datetime.now(UTC).isoformat()
    for task_id, server in (("on-peer", "host-worker"), ("on-local", "local"), ("on-unattributed", "unattributed")):
        (tasks / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "schema_version": 2, "agent": "codex", "status": "running", "pid": os.getpid(),
            "started_at": started, "run_nonce": f"{task_id}-nonce", "placement": {"server": server},
        }), encoding="utf-8")
    settings = tmp_path / "placement.json"
    _placement_settings(settings, ("host-worker", "local", "unattributed"))
    monkeypatch.setenv(placement.SETTINGS_ENV, str(settings))
    # Remote only, with a reserved ID mapped too: no local claim, and the map never makes a reserved name a host.
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture-b=host-worker,fixture-c=unattributed")
    monkeypatch.delenv("LU_MONITOR_HOST_ID", raising=False)
    monkeypatch.setattr(workers_collect, "_self_host_ids", set)
    stores = {"tasks_dir": tasks, "session_db": ctx.roots.session_streams_db_path, "markers_root": tmp_path / "m",
              "report_store": ctx.stores.report_store}

    payload = workers_payload(**stores)
    peer = _host_by_id(payload, "host-worker")
    assert ([row["id"] for row in peer["workers"]], peer["workers_status"]) == (["on-peer"], "reported")
    assert payload["counts"]["live"] >= 1
    assert {"local", "unattributed"}.isdisjoint(host["host_id"] for host in payload["hosts"])
    assert sorted(row["id"] for row in payload["unmapped_workers"]) == ["on-local", "on-unattributed"]
    assert "placement_server_not_opaque" in payload["attention"]

    # A live report of its own (here without a worker block) keeps its age and coverage; placed rows are added.
    upsert_report({"host_id": "host-worker", "collected_at": started.replace("+00:00", "Z")},
                  store=ctx.stores.report_store)
    peer = _host_by_id(workers_payload(**stores), "host-worker")
    assert ([row["id"] for row in peer["workers"]], peer["workers_status"]) == (["on-peer"], "unreported")


def _seed_local_driver_lease(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            stream_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            state TEXT NOT NULL,
            PRIMARY KEY (stream_id, session_id)
        );
        CREATE TABLE IF NOT EXISTS stream_leases (
            stream_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            state TEXT NOT NULL,
            holder_agent TEXT,
            holder_harness TEXT,
            holder_instance_id TEXT,
            holder_task_id TEXT,
            holder_host_id TEXT,
            heartbeat_at TEXT,
            expires_at TEXT
        );
        """
    )
    expires = (datetime.now(UTC) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    heartbeat = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    conn.execute("INSERT OR REPLACE INTO sessions VALUES ('epic:7265', 'sess-local', 'open')")
    conn.execute(
        """
        INSERT INTO stream_leases VALUES (
            'epic:7265', 'sess-local', 'active', 'grok', 'grok-tools',
            'inst-local-7265', 'task-local', 'local', ?, ?
        )
        """,
        (heartbeat, expires),
    )
    conn.commit()
    conn.close()


def test_unmocked_local_host_driver_lease_in_unattributed_bucket(tmp_path: Path, monkeypatch) -> None:
    """Driver lease with holder_host_id local must surface under unattributed, not vanish."""
    ctx = fixture_context(tmp_path)
    _seed_local_driver_lease(ctx.roots.session_streams_db_path)
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture-a=host-teacher,fixture-b=host-worker")
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-teacher")

    response = _workers_get("/api/fleet/workers/v1", ctx)
    assert response.status_code == 200
    payload = response.json()
    unattributed = _host_by_id(payload, UNATTRIBUTED_HOST_ID)
    assert unattributed["reason"] == "lease has no host claim"
    worker_ids = {row["id"] for row in unattributed["workers"]}
    assert worker_ids == {"inst-local-7265"}
    assert unattributed["freshness"] == "unknown"
    filtered_response = _workers_get("/api/fleet/workers/v1?host_id=unattributed", ctx)
    assert filtered_response.status_code == 200
    filtered = filtered_response.json()
    assert [host["host_id"] for host in filtered["hosts"]] == [UNATTRIBUTED_HOST_ID]
    assert {row["id"] for row in filtered["hosts"][0]["workers"]} == {"inst-local-7265"}
    assert filtered["counts"] == {
        "live": 0,
        "hosts_unknown": 1,
        "workers_total": 1,
        "attention": 0,
        "skipped": 0,
    }
    teacher = _host_by_id(payload, "host-teacher")
    assert not any(row.get("id") == "inst-local-7265" for row in teacher["workers"])

    print(
        "UNMOCKED_LOCAL_LEASE_PROBE_OK",
        json.dumps({"live": payload["counts"]["live"], "worker_ids": sorted(worker_ids)}),
    )


def test_workers_snapshot_never_collects_on_requests(tmp_path, monkeypatch):
    """First and expired filtered GETs must not collect workers or local reports."""
    from lu_machinery.api import fleet_workers_collect, occupancy_local, state_helpers
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "fixture-task.json").write_text(json.dumps({
        "task_id": "fixture-task", "schema_version": 2, "agent": "codex", "status": "spawning",
    }))
    _seed_local_driver_lease(ctx.roots.session_streams_db_path)
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-teacher")
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture=host-teacher")
    with _snapshot_client(ctx) as running:
        expected, _ = fleet_workers_router.workers_snapshot(ctx).read()
        ids = {row["id"] for host in expected[None]["hosts"] for row in host["workers"]}
        assert {"fixture-task", "inst-local-7265"} <= ids
        def forbidden(*args, **kwargs):
            raise AssertionError("request collected workers")
        with monkeypatch.context() as reads:
            reads.setattr(fleet_workers_collect, "_build_workers_payload", forbidden)
            reads.setattr(fleet_workers_router, "get_cached_local_document", forbidden)
            reads.setattr(state_helpers, "_ttl_clock", lambda: 1e12)
            for host_id in (None, "host-teacher", "unattributed", "unknown-host"):
                query = "" if host_id is None else f"?host_id={host_id}"
                response = running.get("/api/fleet/workers/v1" + query)
                assert response.status_code == 200
                assert response.json() == expected.get(host_id, expected[""])

    # A single-host filter can resolve driver affinity that is ambiguous in
    # the all-host view. An unreadable store must retain that cold diagnostic.
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture=host-teacher,alias=host-worker")
    monkeypatch.delenv(occupancy_local.ENV_DRIVER_HOST_ID, raising=False)
    monkeypatch.setattr(fleet_workers_collect, "_self_host_ids", lambda: {"host-teacher", "host-worker"})
    monkeypatch.setattr(occupancy_local, "self_host_opaque_ids", lambda mapping: {"host-teacher", "host-worker"})
    missing = ctx.with_roots(session_streams_db_path=tmp_path / "missing.db")
    with _snapshot_client(missing) as running:
        for host_id in ("host-teacher", "host-worker"):
            response = running.get(f"/api/fleet/workers/v1?host_id={host_id}")
            assert response.status_code == 200
            host = _host_by_id(response.json(), host_id)
            assert host["unattributed_burn"] == {
                "driver": {"state": "unknown", "count": 0, "reason": "session stream store unreadable"},
            }


def test_collect_delegate_workers_skips_unchanged_settled_records_and_invalidates_on_rewrite(
    tmp_path: Path, monkeypatch
) -> None:
    """Defect class: repeated recomputation and _record_cache retention bloat on settled Unicode task records, or missing invalidation on in-place rewrite."""
    import os
    from collections import OrderedDict

    from lu_machinery.api import delegate_router, fleet_workers_collect
    from lu_machinery.common import task_store_paths

    monkeypatch.setattr(delegate_router, "_TASK_STATE_CACHE", {})
    monkeypatch.setattr(task_store_paths, "_record_cache", OrderedDict())
    monkeypatch.setattr(task_store_paths, "_record_cache_bytes", 0)
    fleet_workers_collect.reset_workers_payload_cache()

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    settled = tasks / "done-unicode.json"
    settled.write_text(
        json.dumps({"schema_version": 2, "task_id": "done-unicode", "agent": "codex", "status": "done", "notes": "note \u2014 detail"}, ensure_ascii=True),
        encoding="utf-8",
    )

    reads: list[str] = []
    real_read = delegate_router._read_task_state

    def spy_read(path: str, *args, **kwargs):
        reads.append(path)
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(delegate_router, "_read_task_state", spy_read)

    assert fleet_workers_collect.collect_delegate_workers(tasks) == []
    assert reads == [str(settled)]
    assert len(task_store_paths._record_cache) == 0
    assert task_store_paths._record_cache_bytes == 0

    reads.clear()
    assert fleet_workers_collect.collect_delegate_workers(tasks) == []
    assert reads == []

    # In-place rewrite with restored mtime must invalidate the settled-stamp cache immediately.
    before = settled.stat()
    settled.write_text(
        json.dumps({"schema_version": 2, "task_id": "done-unicode", "agent": "codex", "status": "spawning", "notes": "note \u2014 detail"}, ensure_ascii=True),
        encoding="utf-8",
    )
    os.utime(settled, ns=(before.st_atime_ns, before.st_mtime_ns))

    workers = fleet_workers_collect.collect_delegate_workers(tasks)
    assert [(w.row.id, w.row.state) for w in workers] == [("done-unicode", "starting")]
    assert reads == [str(settled)]


@pytest.fixture
def work_store(tmp_path: Path, monkeypatch):
    """A task store beside one placement server, with ``add`` for a record and ``wait`` for a queued start.

    ``issue`` is the title of the open issue on the task's card; ``card`` stores one alone.
    """
    from lu_machinery.api import delegate_router, git_hygiene_router, planning
    from lu_machinery.dispatcher import queue
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos

    repos = load_fleet_repos()
    monkeypatch.setattr(delegate_router, "_fleet_catalog", lambda: repos)
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _ctx: frozenset({(public, "own/name")}))
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    (tasks / queue.DIRECTORY).mkdir(parents=True)
    _placement_settings(tmp_path / "placement.json", ("host-peer",))
    monkeypatch.setenv(placement.SETTINGS_ENV, str(tmp_path / "placement.json"))
    public = next(key for key, repo in repos.items() if repo.authorized_visibility == "public")
    issues: dict[tuple[str, int], planning.Issue] = {}
    slugs = {key: repo.github.lower() for key, repo in repos.items()}
    monkeypatch.setattr(planning, "stored_issues", lambda _ctx: (planning.IssueSnapshot(
        public=frozenset({slugs[public]}), aliases={}, issues=issues, dependencies={}, unresolved=frozenset(),
        repositories_read=1, key_by_slug={slug: key for key, slug in slugs.items()}), 0.0))

    def card(issue: str, repo: str = public) -> str:
        issues[(slugs[repo], len(issues) + 1)] = planning.Issue(issue, "")
        return f"{slugs[repo]}#{len(issues)}"

    def add(task_id: str, minute: int, issue: str | None = None, **fields: object) -> None:
        (tasks / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "schema_version": 2, "agent": "claude", "model": "claude-opus-5-6", "claude_account": "a",
            "status": "running", "pid": os.getpid(), "run_nonce": task_id, "repo": public, "server": "main",
            "started_at": f"2026-12-25T00:{minute:02}:00+00:00",
            "ticket": "none" if issue is None else card(issue, str(fields.get("repo", public))), **fields,
        }), encoding="utf-8")
        (tasks / f"{task_id}.prompt").write_text("# How you work\n", encoding="utf-8")

    def wait(task_id: str, minute: int, /, **fields: object) -> None:
        (tasks / queue.DIRECTORY / f"{task_id}.json").write_text(json.dumps({
            "file": f"{task_id}.json", "task_id": task_id, "run_nonce": task_id, "agent": "codex", "model": "gpt-6.2-sol",
            "mode": "read-only", "repo": public, "server": None, "submitter": None, "brief_sha256": "0",
            "queued_at": f"2026-12-25T00:{minute:02}:00+00:00", "limits": ["host_memory"], "waits_for": ["host_memory"],
            "tries": 1, "cancelling": False, "review": True, "write": False, "servers": ["main"], "holds_back": True,
            "pid": os.getpid(), "process_start": "1", **fields,
        }), encoding="utf-8")

    monkeypatch.setattr(queue, "_alive", lambda ticket: ticket["process_start"] is not None)
    hidden = next(key for key, repo in repos.items() if repo.authorized_visibility != "public")
    unconfirmed = next(key for key, repo in repos.items() if repo.authorized_visibility == "public" and key != public)
    return SimpleNamespace(ctx=ctx, tasks=tasks, add=add, wait=wait, card=card, public=public, hidden=hidden, unconfirmed=unconfirmed)


def _own_report(store, monkeypatch) -> dict:
    """What this store's server would report of it, as the main server receives it."""
    from lu_machinery.api import config

    monkeypatch.setattr(config, "BATCH_STATE_DIR", store.tasks.parent)
    return json.loads(json.dumps(workers_collect.own_work()))


def test_own_work_skips_only_verified_inactive_files(work_store, monkeypatch) -> None:
    """Reopening the whole store wastes a timer tick, but stale rows must not hide starts or damage."""
    from lu_machinery.orchestration import task_record_store

    for n in range(task_record_store._TASK_INDEX_MIN_FILES):
        work_store.add(f"old-{n}", 1, status="done")
        os.utime(work_store.tasks / f"old-{n}.json", (1, 1))
    work_store.add("live", 2)
    work_store.wait("queued", 3)
    cold = _own_report(work_store, monkeypatch)
    assert cold["complete"] and [item["id"] for item in cold["items"]] == ["live", "queued"]

    opened = []
    real_open = os.open

    def track(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and Path(path).parent == work_store.tasks:
            opened.append(Path(path).name)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", track)
    assert _own_report(work_store, monkeypatch) == cold
    assert opened == ["live.json"]

    work_store.add("old-1", 4, status="spawning")
    os.utime(work_store.tasks / "old-1.json", (1, 1))
    for raw in ('{"task_id":"old-2"}', '{"task_id":"old-2","status":[]}', "{"):
        (work_store.tasks / "old-2.json").write_text(raw, encoding="utf-8")
        report = _own_report(work_store, monkeypatch)
        assert not report["complete"]
        assert [item["id"] for item in report["items"]] == ["live", "old-1", "queued"]


def test_own_work_does_not_follow_a_link_swapped_in_after_stat(work_store, monkeypatch) -> None:
    """A task replaced with a link during a cache miss must not expose an outside record."""
    path = work_store.tasks / "swapped.json"
    outside = work_store.tasks.parent / "outside.json"
    work_store.add("swapped", 1)
    path.rename(outside)
    work_store.add("swapped", 2, status="done")
    real_open = os.open

    def swap(candidate, *args, **kwargs):
        if candidate == path and not path.is_symlink():
            path.unlink()
            path.symlink_to(outside)
        return real_open(candidate, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    report = _own_report(work_store, monkeypatch)
    assert path.is_symlink()
    assert report["complete"] and report["items"] == []


def _peer_report(store, running_work: object) -> None:
    upsert_report({
        "host_id": "host-peer", "collected_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "workers": [], "running_work": running_work,
    }, store=store.ctx.stores.report_store)


def test_running_work_names_every_active_record_below_its_starter(work_store) -> None:
    """Defect class: a running task is missing from the list or its count (an id too long for a worker row, a helper,
    a queued start), has no plain title, is given a server or an
    account that no record names, or shows or stores a title that is private or not confirmed as public; a process that
    is gone counts as running."""
    long_id = "writer-" + "x" * 90
    work_store.add(long_id, 1, "Repair the queue")
    work_store.add("reviewer", 9, "The issue of its writer", parent_task_id=long_id, pr=77, server="host-peer")
    work_store.add("second", 5, status="spawning", pid=None, server=None,
                   agent="codex", claude_account=None)
    work_store.add("secret", 6, "Rotate the vault", repo=work_store.hidden, agent="opencode", provider="openai-b", claude_account=None)
    work_store.add("lost", 7, "Lost work", pid=2**31 - 1)
    work_store.add("marked", 18, "Marked as private", ticket_source_private=True)
    work_store.add("ended", 8, "Ended work", status="done")
    work_store.wait("queued", 10, submitter=long_id)
    work_store.wait("queued-secret", 11, repo=work_store.hidden)
    work_store.wait("queued-lost", 12, process_start=None)
    work_store.wait("queued-writer", 13, review=False, ticket=work_store.card("Sort the shelves"))
    work_store.wait("queued-old", 14, review=False, title="Words of a brief")  # as an older release wrote it
    work_store.wait("queued-odd", 15, review=False, ticket={"not": "a card"})
    work_store.add("unconfirmed", 16, pr=78, repo=work_store.unconfirmed)
    work_store.add("elsewhere", 19, ticket=work_store.card("Not yet confirmed", work_store.unconfirmed))
    work_store.add("closed", 20, ticket=work_store.card("Closed since").partition("#")[0] + "#999")

    with _snapshot_client(work_store.ctx) as running:
        stored = fleet_workers_router.stored_work(work_store.ctx, fleet_workers_router.RUNNING_WORK)
        public_text = running.get("/api/fleet/workers/v1").text
    assert stored is not None
    work = stored[0]
    assert (work["readable"], work["complete"], work["queue_readable"], work["unseen_servers"]) == (True, True, True, ["host-peer"])
    assert (work["total"], work["waiting"]) == (8, 5)
    assert [(row["title"], row["private"], row["state"], row["server"], row["depth"]) for row in work["items"]] == [
        ("Repair the queue", False, "in_review", "main", 0),
        ("Review of pull request #77", False, "working", "host-peer", 1),
        ("Review", False, "waiting", None, 1),
        (None, False, "starting", None, 0),
        (None, True, "working", "main", 0),
        ("Lost work", False, "gone", "main", 0),
        (None, True, "waiting", None, 0),
        ("Review", False, "waiting_gone", None, 0),
        ("Sort the shelves", False, "waiting", None, 0),
        (None, False, "waiting", None, 0),
        (None, False, "waiting", None, 0),
        (None, False, "working", "main", 0),
        (None, True, "working", "main", 0),
        (None, False, "working", "main", 0),
        (None, False, "working", "main", 0),
    ]
    rows = {row["task_id"]: row for row in work["items"]}
    assert rows["queued"]["limits"] == ["host_memory"] and rows["queued"]["project"] is not None
    assert [name for name, row in rows.items() if row["title_withheld"]] == ["unconfirmed"]
    # The key goes with the name of a public repository, also for private work in it; the name is withdrawn by that key.
    assert (rows["secret"]["repository"], rows["marked"]["repository"], rows["marked"]["private"]) == (None, work_store.public, True)
    assert rows["secret"]["project"].startswith("Private ") and not rows["marked"]["project"].startswith("Private ")
    assert (rows["second"]["codex_account"], rows["secret"]["endpoint"]) == (None, "openai-b")
    for title in ("Repair the queue", "Rotate the vault", "Lost work"):
        assert title not in public_text


@pytest.mark.parametrize("collector", [False, True])
def test_ended_work_has_one_row_for_each_task_with_the_recorded_code(work_store, collector: bool) -> None:
    """Defect class: a failure is missing or shown without the code that the dispatcher recorded, the text of an error
    (a file name, a program's words) is shown, an old, running or private task is told as a fresh result, or a stop on
    request or a hand-over counts as a failure."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex

    now = datetime.now(UTC)

    def end(task_id: str, hours: float, status: str, brief: str | None = None, **fields: object) -> None:
        work_store.add(task_id, 1, brief, status=status, finished_at=(now - timedelta(hours=hours)).isoformat(), **fields)

    end("good", 1, "done", "Repair the queue")
    end("halted", 1.5, "cancelled", "Sort the shelves")
    end("secret", 1.7, "done", "Rotate the vault", repo=work_store.hidden)
    end("handed-over", 1.8, "no_deliverable", "Lead the work", no_deliverable_reason="orchestrator_handoff: turn handed off",
        orchestrator={"stream": "epic:1"}, orphaned_child_tasks=["busy"])
    end("again", 2, "failed", "Second try", error="claude: exited with status 1: vault_key")
    end("again-old", 3, "failed", "First try", error="claude: exited with status 1: vault_key")
    end("refused", 4, "failed", pid=None, never_started_reason="admission_capacity", refusal_reason="disk_pressure")
    end("not-eligible", 5, "failed", pid=None, never_started_reason="route_eligibility", error="route_eligibility: vault_key")
    end("late", 6, "timeout", kill_reason="hard_timeout", error="vault_key")
    end("no-start", 6.2, "failed", timeout_code="startup_gate_timeout", error="vault_key")
    end("late-other", 6.5, "timeout", error="vault_key")
    end("outside", 7, "no_deliverable", no_deliverable_reason="outside_owned_paths: docs/vault_key.md")
    end("not-landed", 8, "failed", error="placement_landing_refused: vault_key")
    end("spent", 9, "rate_limited", error="codex: vault_key")
    end("words", 10, "no_deliverable", no_deliverable_reason="Words of vault_key: more")
    end("yesterday", 30, "failed", error="old news")
    work_store.add("busy", 1, "Still at work")
    receipt = {"schema": "a-receipt.v1", "task_id": "good", "status": "ran", "finished_at": now.isoformat()}
    (work_store.tasks / "good.sandbox.json").write_text(json.dumps(receipt), encoding="utf-8")  # no task

    batch = CollectorTaskBatch(CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task))
    with batch.use() if collector else contextlib.nullcontext():
        work = workers_collect.ended_work(work_store.ctx)
    assert (work["readable"], work["complete"], work["total"], work["failed"], work["other_servers"]) == (True, True, 4, 9, ["host-peer"])
    assert [(row["task_id"], row["title"], row["result"], row["code"]) for row in work["items"]] == [
        ("good", "Repair the queue", "finished", None),
        ("halted", "Sort the shelves", "stopped", None),
        ("secret", None, "finished", None),
        ("handed-over", "Lead the work", "finished", None),
        ("again", "Second try", "failed", "other"),
        ("again-old", "First try", "failed", "other"),
        ("refused", None, "not_started", "disk_pressure"),
        ("not-eligible", None, "not_started", "route_eligibility"),
        ("late", None, "failed", "process_deadline_timeout"),
        ("no-start", None, "failed", "startup_gate_timeout"),
        ("late-other", None, "failed", "timeout"),
        ("outside", None, "failed", "outside_owned_paths"),
        ("not-landed", None, "failed", "placement_landing_refused"),
        ("spent", None, "failed", "rate_limited"),
        ("words", None, "failed", "no_deliverable"),
    ]
    assert work["items"][2]["private"] is True and "vault" not in json.dumps(work)


def test_ended_work_says_what_it_could_not_read(work_store) -> None:
    """Defect class: a damaged or foreign record, or an unreadable store, passes for hours without a failure."""
    assert workers_collect.ended_work(work_store.ctx)["complete"] is True
    work_store.add("later", 1, status="a_status_of_a_newer_release")
    assert workers_collect.ended_work(work_store.ctx)["complete"] is False
    (work_store.tasks / "later.json").write_text('{"status": "fai', encoding="utf-8")
    assert workers_collect.ended_work(work_store.ctx)["complete"] is False
    (work_store.tasks / "later.json").unlink()
    work_store.add("failed", 1, status="failed")
    now = datetime.now(UTC).isoformat()
    for wrong in ({"repo": ["not", "text"]}, {"finished_at": "yesterday"},
                  {"finished_at": 20261225}, {"finished_at": now[:10]},
                  {"finished_at": ["not", "text"]}, {"finished_at": "0001-01-01T00:00:00+14:00"}):  # beside a healthy one
        work_store.add("strange", 1, status="failed", **wrong)
        work = workers_collect.ended_work(work_store.ctx)
        assert (work["complete"], [row["task_id"] for row in work["items"]]) == (False, ["failed"])
    missing = work_store.ctx.with_roots(batch_state_dir=work_store.tasks / "missing")
    assert workers_collect.ended_work(missing)["readable"] is False


@pytest.mark.parametrize("collector", [False, True])
def test_a_task_store_that_cannot_be_listed_is_not_told_as_hours_without_a_failure(work_store, monkeypatch, collector: bool) -> None:
    """Defect class: a directory that passes the permission check but cannot be listed gives the counts 0 and 0."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common import task_store_paths
    from lu_machinery.orchestration import task_record_store

    def unreadable(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EIO, "input/output error")

    work_store.add("failed", 1, status="failed")
    if collector:
        batch = task_store_paths.CollectorTaskBatch(task_store_paths.CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task))
        monkeypatch.setattr(task_store_paths.CollectorTaskIndex, "_scan", unreadable)
        with batch.use():
            work = workers_collect.ended_work(work_store.ctx)
    else:
        monkeypatch.setattr(task_record_store.os, "scandir", unreadable)
        work = workers_collect.ended_work(work_store.ctx)
    assert work["readable"] is False


@pytest.mark.parametrize("collector", [False, True])
def test_ended_work_keeps_a_result_that_was_archived_a_moment_ago_and_counts_it_once(work_store, collector: bool) -> None:
    """Defect class: archiving a record takes a fresh failure off the page and out of its count, or takes its title, or
    counts it twice while it is in both directories."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex

    finished = datetime.now(UTC).isoformat()
    for name in ("moved", "moving"):
        work_store.add(name, 1, f"Work of {name}", status="failed", finished_at=finished, error=f"claude: {name}", claude_account=name)
    archive = work_store.tasks / "archive"
    archive.mkdir()
    (work_store.tasks / "moved.json").rename(archive / "moved.json")
    os.link(work_store.tasks / "moving.json", archive / "moving.json")
    batch = CollectorTaskBatch(CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task))
    with batch.use() if collector else contextlib.nullcontext():
        work = workers_collect.ended_work(work_store.ctx)
    assert (work["complete"], work["failed"], sorted(row["title"] for row in work["items"])) == (True, 2, ["Work of moved", "Work of moving"])


@pytest.mark.parametrize("collector", [False, True])
def test_an_archive_move_neither_hides_a_failure_nor_waits_for_the_page(work_store, monkeypatch, collector: bool) -> None:
    """Defect class: a reading in the middle of the move, when the record has only the archiver's private name, or one
    whose listing it left before it was read (its name gone, or taken by a retry), tells hours without a failure and
    calls itself new; the reading waits for the archiver, or keeps it waiting while it reads the records."""
    from lu_machinery.api import delegate_router, snapshot_collector
    from lu_machinery.common import task_store_paths
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration import stale_task_records

    index = task_store_paths.CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task)
    snapshot = fleet_workers_router.workers_snapshot(work_store.ctx)

    def reading() -> dict | None:
        with task_store_paths.CollectorTaskBatch(index).use() if collector else contextlib.nullcontext():
            snapshot.refresh()
        stored = fleet_workers_router.stored_work(work_store.ctx, fleet_workers_router.ENDED_WORK)
        return None if stored is None else stored[0]

    def archive() -> None:
        assert stale_task_records.archive_terminal(work_store.tasks, min_age_days=0, apply=True)["actions"] == {"archived": 1}

    def fail(name: str) -> None:
        work_store.add(name, 1, status="failed", finished_at=datetime.now(UTC).isoformat(), claude_account=name)

    during: list[dict | None] = []
    place = stale_task_records._place

    def place_while_read(*args: object) -> Path:
        during.append(reading())
        return place(*args)

    fail("first")
    with monkeypatch.context() as patch:
        patch.setattr(stale_task_records, "_place", place_while_read)
        archive()
        before = reading()
        fail("second")
        archive()
    after = reading()
    assert before is not None and after is not None
    assert (during, before["failed"], after["failed"]) == ([None, before], 1, 2)

    # What another process does between the listing and the first read. It gets the archive lock at once.
    owner = task_store_paths if collector else delegate_router
    listed_task_store = task_store_paths.listed_task_store

    def reading_while(change: Callable[[], object]) -> dict | None:
        @contextmanager
        def listed(root: Path, *, include_archive: bool = True):
            with listed_task_store(root, include_archive=include_archive) as listing:
                if not include_archive:  # the queue recheck runs after the move
                    yield listing
                    return
                anchor = os.open(root, os.O_RDONLY)
                try:
                    fcntl.flock(anchor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise AssertionError("the reading holds the archive lock while it reads records") from None
                finally:
                    os.close(anchor)
                contextvars.Context().run(change)  # without this reading's inventory
                yield listing

        with monkeypatch.context() as patch:
            patch.setattr(owner, "listed_task_store", listed)
            return reading()

    def retry() -> None:
        store.archive_superseded(work_store.tasks / "third.json")
        work_store.add("third", 1, run_nonce="third-again")

    def rewrite() -> None:
        (work_store.tasks / "third.new").write_bytes((work_store.tasks / "third.json").read_bytes())
        (work_store.tasks / "third.new").replace(work_store.tasks / "third.json")

    fail("second-b")
    assert reading_while(archive) == after
    fail("third")
    before = reading()
    assert before is not None and (before["complete"], before["failed"]) == (True, 4)
    assert reading_while(retry) == before
    latest = reading()
    assert latest is not None and (latest["complete"], latest["failed"]) == (True, 4)
    if collector:  # a running task writes its record again and again; that holds nothing back
        assert reading_while(rewrite) != latest


@pytest.mark.parametrize("collector", [False, True])
@pytest.mark.parametrize("step", ["_place", "_move_no_replace"])
def test_a_failure_that_a_killed_archive_run_left_stays_in_the_list(work_store, monkeypatch, collector: bool, step: str) -> None:
    """Defect class: an archive run is killed in the middle of a move, or can put the record nowhere, its only copy
    keeps a private name, and every later reading misses that failure, or passes over a copy that it cannot read."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex
    from lu_machinery.orchestration import stale_task_records

    def killed(*_args: object) -> Path:
        raise SystemExit

    def taken(staged: Path, dest: Path) -> None:
        if ".unplaced-" not in dest.name:
            raise FileExistsError(dest)
        staged.rename(dest)

    index = CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task)

    def reading() -> dict:
        with CollectorTaskBatch(index).use() if collector else contextlib.nullcontext():
            return workers_collect.ended_work(work_store.ctx)

    for name, hours in (("old", 30), ("failed", 1)):
        ended = datetime.now(UTC) - timedelta(hours=hours)
        work_store.add(name, 1, status="failed", finished_at=ended.isoformat())
        os.utime(work_store.tasks / f"{name}.json", (ended.timestamp(),) * 2)
        with monkeypatch.context() as patch, contextlib.suppress(SystemExit):
            patch.setattr(stale_task_records, step, killed if step == "_place" else taken)
            if step == "_place":  # a killed process puts nothing back
                patch.setattr(stale_task_records, "_unstage", killed)
            stale_task_records.archive_terminal(work_store.tasks, min_age_days=0, apply=True)
        assert not list(work_store.tasks.rglob("*.json"))
        work = reading()
        assert (work["complete"], [row["task_id"] for row in work["items"]]) == (True, ["failed"] if name == "failed" else [])
    for left in (work_store.tasks / "archive").iterdir():
        left.write_text('{"status": "fai', encoding="utf-8")
    assert reading()["complete"] is False


def test_ended_work_lists_every_finished_task_that_it_counts(work_store) -> None:
    """Defect class: a busy day has more finished tasks than the list holds, and the rest cannot be looked up."""
    count = workers_collect.delegate_router.RECENT_FINISHED_LIMIT + 5
    for number in range(count):
        work_store.add(f"done-{number}", 1, status="done", finished_at=datetime.now(UTC).isoformat())
    work = workers_collect.ended_work(work_store.ctx)
    assert (work["total"], len(work["items"])) == (count, count)


def test_running_work_has_the_tasks_that_another_server_started_itself(work_store, monkeypatch) -> None:
    """Defect class: a helper or a waiting start in the other server's own store is missing, has no title, stands on the
    wrong server or not below its starter; its report carries the card of private work or words of a brief, or the page
    shows a title that GitHub has not confirmed; a public route serves the list; a task that this server knows is shown
    twice or as still running."""
    long_id = "helper-" + "x" * 90
    work_store.add(long_id, 2, "Find the slow test", parent_task_id="starter", server=None)
    work_store.add("their-review", 3, parent_task_id="starter", pr=78, server=None)
    hidden_card = work_store.card("Rotate the vault", work_store.hidden)
    work_store.add("secret", 4, repo=work_store.hidden, ticket=hidden_card)
    work_store.add("unconfirmed", 5, pr=79, repo=work_store.unconfirmed)
    work_store.add("ended", 6, "Ended meanwhile")
    work_store.add("starter", 7, "The other copy")
    work_store.wait("next", 8, review=False, ticket=work_store.card("Sort the shelves"), submitter=long_id)
    report = _own_report(work_store, monkeypatch)
    assert (report["complete"], report["queue_readable"], len(report["items"])) == (True, True, 7)
    assert not any(words in json.dumps(report) for words in (hidden_card, "Rotate the vault", "How you work"))
    for path in work_store.tasks.rglob("*.*"):
        path.unlink()
    work_store.add("starter", 1, "Repair the queue")
    work_store.add("ended", 6, status="done")
    _peer_report(work_store, report)

    with _snapshot_client(work_store.ctx) as running:
        stored = fleet_workers_router.stored_work(work_store.ctx, fleet_workers_router.RUNNING_WORK)
        public_text = running.get("/api/fleet/workers/v1").text + running.get("/api/fleet/projects/v1").text
    assert stored is not None
    work = stored[0]
    assert (work["complete"], work["queue_readable"], work["unseen_servers"]) == (True, True, [])
    assert (work["total"], work["waiting"], [report["server"] for report in work["server_reports"]]) == (5, 1, ["host-peer"])
    assert [(row["title"], row["private"], row["title_withheld"], row["state"], row["server"], row["depth"]) for row in work["items"]] == [
        ("Repair the queue", False, False, "in_review", "main", 0),
        ("Find the slow test", False, False, "working", "host-peer", 1),
        ("Sort the shelves", False, False, "waiting", None, 2),
        ("Review of pull request #78", False, False, "working", "host-peer", 1),
        (None, True, False, "working", "host-peer", 0),
        (None, False, True, "working", "host-peer", 0),
    ]
    assert (work["items"][1]["claude_account"], work["items"][1]["model"]) == ("a", "claude-opus-5-6")
    assert all("card" not in row for row in work["items"])
    assert "host-peer" in public_text
    assert not any(title in public_text for title in ("Repair the queue", "Find the slow test", "Sort the shelves", "running_work"))


def test_a_damaged_list_of_another_server_is_told_and_costs_only_its_own_rows(work_store, monkeypatch) -> None:
    """Defect class: a malformed or partly read list of another server passes for complete, or hides its healthy rows,
    or puts words of its own where a title belongs."""
    work_store.add("helper", 2, "Find the slow test")
    report = _own_report(work_store, monkeypatch)
    (work_store.tasks / "helper.json").unlink()
    good = report["items"][0]
    for change, whole in (
        ({}, True), ({"complete": False}, False), ({"queue_readable": None}, False),
        ({"items": [good, {**good, "id": "../helper"}]}, False), ({"items": [good, {**good, "id": "b", "limits": "disk"}]}, False),
        ({"items": [good, {**good, "id": "b", "title": "Words of a brief"}]}, False),
        ({"items": [good, None]}, False), ({"items": [{**good, "of_a_newer_release": 1}]}, True),
    ):
        _peer_report(work_store, {**report, **change})
        work = workers_collect.running_work(work_store.ctx)
        assert (work["complete"], work["queue_readable"], work["total"], work["unseen_servers"]) == (True, True, 1, []), change
        assert [(entry["server"], entry["complete"]) for entry in work["server_reports"]] == [("host-peer", whole)], change
    _peer_report(work_store, {**report, "items": "none"})
    assert workers_collect.running_work(work_store.ctx)["server_reports"][0]["complete"] is False
    _peer_report(work_store, None)  # an older release, or a store that it could not read
    assert workers_collect.running_work(work_store.ctx)["unseen_servers"] == ["host-peer"]


def test_cloud_agents_are_told_by_their_last_sign_and_never_as_running(work_store, monkeypatch) -> None:
    """Defect class: a cloud agent is called running, or idle although it pushed; the commit that its branch began with
    counts as its work; a merged one whose branch is gone stays on the page as if it had pushed nothing, or an old pull
    request of a branch with the same name takes a working one off the page; an unread
    branch passes for an empty one or for a late agent; an unconfirmed title is shown."""
    from lu_machinery.api import git_hygiene_router
    from lu_machinery.ci import cloud_agents

    monkeypatch.setenv("LU_SCRATCH_ROOT", str(work_store.tasks.parent / "scratch"))
    assert workers_collect.cloud_work(work_store.ctx) == {"readable": True, "unreadable": 0, "branches_age_s": None, "items": []}
    now = datetime.now(UTC)

    def begin(name: str, hours: float = 1, repository: str = work_store.public) -> None:
        cloud_agents.start({"task_id": name, "branch": f"claude/cloud-{name}", "session": "session_1", "model": "claude-opus-5-6",
                            "account": "a", "title": f"Work of {name}", "repository": repository}, now=now - timedelta(hours=hours), hours=6)

    for number, name in enumerate(("quiet", "begun", "pushed", "review", "merged")):
        begin(name, 2 - number / 10)
    begin("late", 7)
    begin("unread", 0.5, work_store.unconfirmed)
    pushed = (now - timedelta(minutes=8)).isoformat()
    branches = [{"name": f"claude/cloud-{name}", "last_commit_at": at} for name, at in (
        ("begun", (now - timedelta(days=1)).isoformat()), ("pushed", pushed), ("review", pushed), ("late", (now - timedelta(hours=5)).isoformat()))]
    reports = {work_store.public: ({"repository": "Own/Name", "remote_branches": branches}, 60.0)}
    monkeypatch.setattr(git_hygiene_router, "stored_repo_leftovers", lambda _ctx, key: reports.get(key))
    index = git_hygiene_router._PrIndex(ready=True, complete=True, rows={
        number: {"number": number, "state": state, "head_ref": f"claude/cloud-{name}", "updated_at": f"{now - timedelta(hours=ago):%Y-%m-%dT%H:%M:%SZ}"}
        for number, state, name, ago in ((1, "closed", "review", 1), (2, "open", "review", 9), (3, "merged", "merged", 1), (4, "merged", "pushed", 9))})
    monkeypatch.setattr(git_hygiene_router, "_pr_indexes", {"own/name": index})

    work = workers_collect.cloud_work(work_store.ctx)
    assert [(row["task_id"], row["state"], row["pr"], row["seen_at"] is not None) for row in work["items"]] == [
        ("late", "overdue", None, True), ("quiet", "started", None, False), ("begun", "started", None, False),
        ("pushed", "pushed", None, True), ("review", "in_review", 2, True), ("unread", "unread", None, False),
    ]
    assert (work["items"][1]["title"], work["items"][1]["claude_account"], work["items"][1]["model"]) == ("Work of quiet", "a", "claude-opus-5-6")
    assert (work["items"][-1]["title"], work["items"][-1]["title_withheld"]) == (None, True)
    assert work["branches_age_s"] == 60.0 + 15 * 60
    for index.ready, index.complete, index.failure in ((True, False, None), (False, True, None), (True, True, "pr_refresh_failed:x")):
        unread = workers_collect.cloud_work(work_store.ctx)["items"]  # not all read, so nobody knows which one is open or merged
        assert ({row["state"] for row in unread}, {row["pr"] for row in unread}, len(unread)) == ({"unread"}, {None}, 7)
    index.ready, index.complete, index.failure = True, True, None
    reports.clear()  # nor were the branches, right after a start
    assert {row["state"] for row in workers_collect.cloud_work(work_store.ctx)["items"]} == {"unread"}


@pytest.mark.parametrize("ticket_gone", [True, False])
def test_running_work_sees_a_start_that_left_the_queue_after_the_pinned_scan(work_store, ticket_gone: bool) -> None:
    """Defect class: a start that gets its place after the collector pinned its inventory is in neither list, also while
    its ticket still lies in an unchanged queue."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex
    from lu_machinery.dispatcher import queue

    work_store.wait("next", 1)
    os.utime(work_store.tasks / queue.DIRECTORY, (1, 1))
    batch = CollectorTaskBatch(CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task))
    with batch.use():
        batch.directories()
        work_store.add("next", 2, "Started a moment ago")
        if ticket_gone:
            (work_store.tasks / queue.DIRECTORY / "next.json").unlink()
        work = workers_collect.running_work(work_store.ctx)
    assert (work["total"], work["waiting"], [row["title"] for row in work["items"]]) == (1, 0, ["Started a moment ago"])


def test_running_work_says_what_it_could_not_read(work_store) -> None:
    """Defect class: a damaged record or ticket, or a server that reports nothing, passes for a complete idle reading."""
    from lu_machinery.dispatcher import queue

    first = workers_collect.running_work(work_store.ctx)
    assert (first["complete"], first["queue_readable"], first["unseen_servers"]) == (True, True, ["host-peer"])
    assert workers_collect.collect_local_workers_for_reporter(tasks_dir=work_store.tasks) == []
    assert workers_collect.collect_local_workers_for_reporter(tasks_dir=work_store.tasks / "missing") is None
    for name in ("a", "b"):  # names that dispatch accepts and that differ only behind the width of a row
        work_store.add("writer-" + "x" * 90 + name, 1)
    reported = {row["id"] for row in workers_collect.collect_local_workers_for_reporter(tasks_dir=work_store.tasks)}
    assert len(reported) == 2 and all(name.startswith("writer-xxx") for name in reported)
    assert workers_collect._build_workers_payload(tasks_dir=work_store.tasks)["counts"]["skipped"] == 2  # the public route's contract
    (work_store.tasks / "damaged.json").write_text('{"task_id": "damaged", "status": "runn', encoding="utf-8")
    for _again in range(2):  # a second look at the same damaged file still says so
        assert workers_collect.running_work(work_store.ctx)["complete"] is False
    (work_store.tasks / "damaged.json").unlink()
    work_store.add("odd", 2, repo=["not", "text"])
    odd = workers_collect.running_work(work_store.ctx)
    assert (odd["complete"], odd["total"]) == (False, 2)
    work_store.wait("healthy", 3)
    for wrong in ({"task_id": ["not", "text"]}, {"repo": ["not", "text"]}, {"limits": [None]}, {"limits": "disk"}, {"limits": {"disk": 1}}):
        work_store.wait("strange", 4, **wrong)
        odd = workers_collect.running_work(work_store.ctx)
        assert (odd["queue_readable"], odd["waiting"]) == (False, 1)
    work_store.wait("strange", 4, queued_at=["not", "a time"])
    assert workers_collect.running_work(work_store.ctx)["waiting"] == 2
    work_store.wait("strange", 4)
    (work_store.tasks / "strange.json").write_text("{", encoding="utf-8")
    odd = workers_collect.running_work(work_store.ctx)
    assert (odd["queue_readable"], odd["waiting"]) == (False, 1)
    (work_store.tasks / "strange.json").unlink()
    (work_store.tasks / queue.DIRECTORY / "strange.json").unlink()
    (work_store.tasks / queue.DIRECTORY / "damaged.json").write_text("{", encoding="utf-8")
    assert workers_collect.running_work(work_store.ctx)["queue_readable"] is False


def test_running_work_keeps_tasks_that_name_each_other_as_starter() -> None:
    """Defect class: two records that name each other as their starter both vanish from the list."""
    row = {"started_at": "2026-12-25T00:00:00Z"}
    ordered = workers_collect._below_their_starter({"a": {**row, "task_id": "a", "parent": "b"}, "b": {**row, "task_id": "b", "parent": "a"}})
    assert sorted(item["task_id"] for item in ordered) == ["a", "b"]


@pytest.mark.parametrize("collector", [False, True])
def test_ended_work_partitions_readable_runs_and_excludes_unreadable_records(
    work_store, collector: bool, monkeypatch,
) -> None:
    """A refusal inflates failures, launch evidence is lost, or an unreadable record counts as finished."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex

    now = datetime.now(UTC)
    work_store.add("done", 1, status="done")
    work_store.add("handoff", 1, status="no_deliverable", no_deliverable_reason="orchestrator_handoff: successor")
    work_store.add("stopped", 1, status="cancelled")
    work_store.add("failed", 1, status="failed", returncode=1, duration_s=60)
    work_store.add("launched", 1, status="failed", never_started_reason="setup_refusal", duration_s=10)
    work_store.add("crashed", 1, status="crashed", pid=None)
    work_store.add("route", 1, status="failed", pid=None, never_started_reason="route_eligibility")
    work_store.add("memory", 1, status="rate_limited", pid=None, never_started_reason="headroom")
    work_store.add("damaged", 1, status="failed", never_started_reason=["vault_key"])
    (work_store.tasks / "truncated.json").write_text('{"status":"done"', encoding="utf-8")
    work_store.add(
        "deferred-cadence",
        1,
        status="failed",
        pid=None,
        finished_at=(now - timedelta(hours=1)).isoformat(),
        never_started_reason="admission_capacity",
        admission_class="deferred",
        refusal_reason="subscription_capacity",
    )
    work_store.add(
        "hard-disk-refusal",
        2,
        status="failed",
        pid=None,
        finished_at=(now - timedelta(hours=2)).isoformat(),
        never_started_reason="admission_capacity",
        refusal_reason="disk_pressure",
    )

    batch = CollectorTaskBatch(CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task))
    with batch.use() if collector else contextlib.nullcontext():
        work = workers_collect.ended_work(work_store.ctx)

    assert work["readable"] and not work["complete"]
    by_id = {row["task_id"]: row for row in work["items"]}
    assert {name: row["result"] for name, row in by_id.items()} == {
        "done": "finished", "handoff": "finished", "stopped": "stopped", "failed": "failed",
        "launched": "failed", "crashed": "failed",
        "route": "not_started", "memory": "not_started", "hard-disk-refusal": "not_started",
        "deferred-cadence": "deferred",
    }
    assert (work["total"], work["failed"], work["deferred"], work["not_started"]) == (3, 3, 1, 3)
    assert sum(work[key] for key in ("total", "failed", "deferred", "not_started")) == len(work["items"])
    assert (by_id["deferred-cadence"]["result"], by_id["deferred-cadence"]["code"]) == ("deferred", "subscription_capacity")
    assert by_id["hard-disk-refusal"]["code"] == "disk_pressure"

    from lu_machinery.api import orient_steering

    monkeypatch.setattr(fleet_workers_router, "stored_work", lambda _ctx, which: (
        (work, 0.0) if which == fleet_workers_router.ENDED_WORK else None
    ))
    ended = orient_steering.build_brief(work_store.ctx)["ended"]
    assert ended["state"] == "partial"
    assert ended["start_reasons"] == {
        "deferred": {"subscription_capacity": 1},
        "not_started": {"disk_pressure": 1, "headroom": 1, "route_eligibility": 1},
    }
    assert (ended["total"], ended["stopped"], ended["failed"], ended["deferred"], ended["not_started"]) == (3, 1, 3, 1, 3)
    assert sum(ended[key] for key in ("total", "failed", "deferred", "not_started")) == len(work["items"])
    assert ended["items"] == [row for row in work["items"] if row["result"] in {"finished", "stopped", "failed"}]


def test_monitor_brief_wire_size_for_a_busy_window(work_store, monkeypatch) -> None:
    """Refused starts push the brief past 150,000 bytes, or trimming it drops a failure or recent task."""
    from lu_machinery.api.main import create_app

    now = datetime.now(UTC)
    for i in range(992):
        finished_at = now - timedelta(seconds=40 * i)
        title = "Check the queue before the next dispatch"
        fields = {"status": "done", "duration_s": 180, "returncode": 0}
        if i < 500:
            fields = {"status": "failed", "pid": None, "never_started_reason": "route_eligibility"}
        elif i < 600:
            fields = {"status": "failed", "pid": None, "never_started_reason": "admission_capacity",
                      "admission_class": "deferred", "refusal_reason": "subscription_capacity"}
        elif i < 640:
            fields = {"status": "failed", "duration_s": 90, "returncode": 1}
        elif i < 652:
            fields = {"status": "cancelled"}
        if i < 600:
            title = None
            started_at = None
        else:
            started_at = (finished_at - timedelta(minutes=3)).isoformat()
        work_store.add(f"monitor-queue-review-{i:04d}", 1, title, mode="workspace-write",
                       started_at=started_at, finished_at=finished_at.isoformat(), **fields)
    for i in range(100):
        work_store.add(f"monitor-running-{i:04d}", 1, "Inspect the worker queue and report the next available slot",
                       mode="read-only", started_at=(now - timedelta(minutes=i)).isoformat())
    ended = workers_collect.ended_work(work_store.ctx)
    running = workers_collect.running_work(work_store.ctx)
    readings = {fleet_workers_router.ENDED_WORK: ended, fleet_workers_router.RUNNING_WORK: running}
    monkeypatch.setattr(fleet_workers_router, "stored_work", lambda _ctx, which: (
        (readings[which], 0.0) if which in readings else None
    ))
    app = create_app(work_store.ctx, snapshot_mode="legacy", disable_background_loops=True)
    response = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)).get("/api/monitor/brief/v1")
    response.raise_for_status()
    brief = response.json()
    sizes = {k: len(json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode()) for k, v in brief.items()}
    print("Brief bytes", len(response.content), "by section", sizes)
    assert len(ended["items"]) == 992
    assert (ended["not_started"], ended["deferred"], ended["failed"], ended["total"]) == (500, 100, 40, 352)
    assert len(response.content) <= 150_000
    assert brief["ended"]["items"] == ended["items"][600:660]


def test_queue_recheck_reuses_unchanged_records_and_sees_changes(work_store, monkeypatch) -> None:
    """A queue change must not make the worker view reopen the whole hot store or keep obsolete rows."""
    from lu_machinery.api import delegate_router, snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch
    from lu_machinery.dispatcher import queue
    from lu_machinery.orchestration import task_record_store

    root = work_store.tasks
    index = snapshot_collector._SnapshotTaskIndex(root)
    work_store.add("stable", 1)
    work_store.add("changed", 2, status="timeout")
    work_store.add("gone", 3)
    work_store.add("damaged", 4)
    archive = root / task_record_store.ARCHIVE_DIR_NAME
    archive.mkdir()
    (archive / "old.json").write_text('{"task_id":"old","status":"done"}')
    with CollectorTaskBatch(index).use():
        delegate_router._active_snapshot_tasks(work_store.ctx)

    parsed = []
    parse = task_record_store.parse_task_record

    def counted(path, *args, **kwargs):
        parsed.append(path.name)
        return parse(path, *args, **kwargs)

    scan = index._scan

    def recheck(directory, *args):
        assert directory == root
        return scan(directory, *args)

    monkeypatch.setattr(task_record_store, "parse_task_record", counted)
    for change in (False, True):
        batch = CollectorTaskBatch(index)
        with batch.use():
            pinned = delegate_router._active_snapshot_tasks(work_store.ctx)
            assert parsed == []
            if change:
                changed = root / "changed.json"
                before = changed.stat()
                changed.write_text(changed.read_text().replace('"timeout"', '"running"'))
                os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
                assert changed.stat().st_size == before.st_size
                work_store.add("new", 6)
                (root / "gone.json").unlink()
                (root / "damaged.json").write_text("{")
            # A start has left the queue since the other job pinned its view.
            assert batch.started_at is not None
            os.utime(root / queue.DIRECTORY, (batch.started_at + 1, batch.started_at + 1))
            with monkeypatch.context() as patch:
                patch.setattr(index, "_scan", recheck)
                work = workers_collect.running_work(work_store.ctx)
            assert delegate_router._active_snapshot_tasks(work_store.ctx)["active_records"] == pinned["active_records"]
        assert sorted(parsed) == (["changed.json", "damaged.json", "new.json"] if change else [])
        assert work["complete"] is not change
        assert {item["task_id"] for item in work["items"]} == (
            {"stable", "changed", "new"} if change else {"stable", "gone", "damaged"}
        )


def test_ended_work_keeps_typed_refusals_stored_as_crashed(work_store) -> None:
    """The launch control classifier rejected a historical refusal that reports can safely show."""
    work_store.add("no-place", 1, status="crashed", pid=None, never_started_reason="worker_placement")
    work = workers_collect.ended_work(work_store.ctx)
    assert work["complete"] and work["not_started"] == 1 and work["failed"] == 0
    assert work["items"][0]["code"] == "worker_placement"


def _write_bound_prompt(work_store, task_id: str, prompt_text: str) -> None:
    """Write ``<task_id>.prompt`` and bind its SHA-256 into ``<task_id>.json`` as the dispatcher does."""
    import hashlib

    raw = prompt_text.encode("utf-8")
    (work_store.tasks / f"{task_id}.prompt").write_bytes(raw)
    record_path = work_store.tasks / f"{task_id}.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["prompt_sha256"] = hashlib.sha256(raw).hexdigest()
    record_path.write_text(json.dumps(record), encoding="utf-8")


def test_order_title_extraction_skips_shared_rules_sections_and_odd_headings(work_store) -> None:
    """Defect class: running/ended rows pick up shared rules, section headings, appended docs, inline HTML comments,
    body prose, or unsanitized/overlong headings instead of the order's own H1 title (or ticket fallback)."""
    long_heading = (
        "# " + "Repair the background worker queue cleanly so every waiting task starts on time "
        "without dropping a single valid record or re-reading megabytes of old files across rounds "
        "even when multiple servers report together at the same second"
    )
    cases = {
        "rules-tagged": (
            '<rules-core seat="worker">\n# Welcome\n## What we protect\n</rules-core>\n\n'
            "## Dependencies\n- none\n\n# Fix the brief cache\n## Outcome\nWorks.\n",
            "Ticket fallback",
            "Fix the brief cache",
        ),
        "rules-unwrapped": (
            "# Rules core — always loaded\n## P0 — Tool-backed claims\n# How you work\n\n"
            "# Tighten the collector gate\n",
            "Ticket fallback",
            "Tighten the collector gate",
        ),
        "rules-unclosed": (
            '<rules-core seat="worker">\n# Welcome\n# Still inside unclosed rules block\n',
            "Ticket fallback",
            "Ticket fallback",
        ),
        "section-h2-only": (
            "## Outcome\nDo the work.\n## Acceptance criteria\n- green\n",
            "Ticket fallback",
            "Ticket fallback",
        ),
        "section-h1-only": (
            "# Outcome\nDo the work.\n# Cleanup\n- clean\n",
            "Ticket fallback",
            "Ticket fallback",
        ),
        "appended-docs-only": (
            "X-Agent: agy/appended-docs-only\n\nFix the thing.\n\n---\n"
            "## Delivered Onboarding and Runbooks (from `module README`)\n\n"
            "### Module README: `lu_machinery/storage/windows/README.md`\n\n# Windows Storage README\n",
            "Ticket fallback",
            "Ticket fallback",
        ),
        "commented-h1": (
            "# Repair the queue <!-- internal comment --> cleanly\n",
            "Ticket fallback",
            "Repair the queue cleanly",
        ),
        "fenced-shell-only": (
            "X-Agent: agy/fenced-shell-only\n\n```bash\n# shell comment not a heading\necho ok\n```\n",
            "Ticket fallback",
            "Ticket fallback",
        ),
        "fenced-then-heading": (
            "```bash\n# shell comment inside fence\n```\n\n# Real heading after fence\n",
            "Ticket fallback",
            "Real heading after fence",
        ),
        "unclosed-fence-only": (
            "~~~sh\n# unclosed shell comment\necho ok\n",
            "Ticket fallback",
            "Ticket fallback",
        ),
        "no-heading": (
            "X-Agent: agy/no-heading\n\nPlease fix the queue right away.\n",
            "Ticket fallback",
            "Ticket fallback",
        ),
        "no-heading-no-ticket": (
            "X-Agent: agy/no-heading-no-ticket\n\nBody text must never become a title.\n",
            None,
            None,
        ),
        "long-heading": (long_heading + "\n", "Ticket fallback", None),
        "odd-heading": (
            "# \x00\u202eRepair   /home/ops/secret.txt   queue ###\n",
            "Ticket fallback",
            "Repair [redacted-path] queue",
        ),
        "punct-only": ("# ---\n# ???\n", "Ticket fallback", "Ticket fallback"),
    }
    for idx, (task_id, (prompt_text, ticket_title, _expected)) in enumerate(cases.items(), 1):
        work_store.add(task_id, idx, ticket_title)
        _write_bound_prompt(work_store, task_id, prompt_text)

    # Unbound prompt (missing prompt_sha256) and mismatched prompt_sha256 (reused task_id) must fall back to ticket (F1).
    work_store.add("unbound-prompt", 18, "Unbound ticket")
    (work_store.tasks / "unbound-prompt.prompt").write_text("# Private successor heading\n", encoding="utf-8")
    work_store.add("reused-id", 19, "Older public ticket", prompt_sha256="a" * 64)
    (work_store.tasks / "reused-id.prompt").write_text("# Private successor heading\n", encoding="utf-8")

    # Area lead gets its area name from the registry of area owners, not its prompt H1 or ticket.
    work_store.add("lead-monitor", 20, "Monitor epic ticket", orchestrator={"stream": "epic:7919"})
    _write_bound_prompt(work_store, "lead-monitor", "# You own the Monitor: its API and pages\n")
    # Secondary epic in a multi-epic stream maps to the same area name.
    work_store.add("lead-debt", 21, "Debt epic ticket", orchestrator={"stream": "epic:6943"})
    _write_bound_prompt(work_store, "lead-debt", "# You keep the house in order\n")
    # Review keeps its review title even when its prompt has an H1.
    work_store.add("rev-pr", 22, "Writer ticket", pr=91)
    _write_bound_prompt(work_store, "rev-pr", "# Independent review of PR 91\n")

    work = workers_collect.running_work(work_store.ctx)
    by_id = {row["task_id"]: row for row in work["items"]}
    for task_id, (_prompt_text, _ticket, expected) in cases.items():
        if task_id == "long-heading":
            title = by_id[task_id]["title"]
            assert isinstance(title, str) and len(title) <= 160 and title.endswith("…")
            assert title.startswith("Repair the background worker queue")
        else:
            assert by_id[task_id]["title"] == expected, task_id
    assert by_id["unbound-prompt"]["title"] == "Unbound ticket"
    assert by_id["reused-id"]["title"] == "Older public ticket"
    assert by_id["lead-monitor"]["title"] == "Monitor: API and pages"
    assert by_id["lead-debt"]["title"] == "Technical debt and hygiene"
    assert by_id["rev-pr"]["title"] == "Review of pull request #91"
    assert "\x00" not in (by_id["odd-heading"]["title"] or "") and "\u202e" not in (by_id["odd-heading"]["title"] or "")
    assert "/home/ops" not in (by_id["odd-heading"]["title"] or "")


def test_private_tasks_and_unconfirmed_repos_withhold_title_progress_and_results(work_store, monkeypatch) -> None:
    """Defect class: private tasks or unconfirmed repositories leak order headings, progress or results, or
    LOCAL_BRIEF_TITLE_REPOS leaks outside the local brief, to peer reports, or to other private repositories."""
    from lu_machinery.api import git_hygiene_router, snapshot_store
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos

    repos = load_fleet_repos()
    public_slug = repos[work_store.public].github
    unconfirmed_slug = repos[work_store.unconfirmed].github
    other_private = next(k for k, r in repos.items() if r.authorized_visibility != "public" and k != "infra-private")
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _ctx: frozenset({(work_store.public, public_slug.lower())}))
    monkeypatch.setattr(git_hygiene_router, "stored_pull_requests", lambda _ctx, **_kw: ({
        "status": "ok",
        "repositories": [
            {
                "key": work_store.public, "repository": public_slug, "status": "ok", "private": False,
                "pull_requests": [{
                    "number": 55, "url": f"https://github.com/{public_slug}/pull/55",
                    "task_reference": "priv-marked", "_head_branch": "agy/priv-marked",
                    "ci": "success", "review": "success",
                }],
            },
            {
                "key": work_store.unconfirmed, "repository": unconfirmed_slug, "status": "ok", "private": False,
                "pull_requests": [{
                    "number": 66, "url": f"https://github.com/{unconfirmed_slug}/pull/66",
                    "task_reference": "unconf-task", "_head_branch": "agy/unconf-task",
                    "ci": "success", "review": "success",
                }],
            },
        ],
    }, 1.0))

    work_store.add("infra-task", 1, repo="infra-private", worktree_branch="agy/infra-task", page="a1/lesson-01")
    _write_bound_prompt(work_store, "infra-task", "# Rotate infra backups\n")
    work_store.add("infra-placed", 2, repo="infra-private", server="host-peer")
    _write_bound_prompt(work_store, "infra-placed", "# Placed infra task from main prompt\n")
    work_store.add("infra-placed-noprompt", 3, repo="infra-private", server="host-peer")
    work_store.add("other-priv", 4, repo=other_private, worktree_branch="agy/other-priv", page="a1/lesson-01")
    _write_bound_prompt(work_store, "other-priv", "# Secret other private heading\n")
    work_store.add("priv-marked", 5, ticket_source_private=True, worktree_branch="agy/priv-marked", page="a1/lesson-02")
    _write_bound_prompt(work_store, "priv-marked", "# Private marked heading\n")
    work_store.add("unconf-task", 6, repo=work_store.unconfirmed, worktree_branch="agy/unconf-task", page="a1/lesson-03")
    _write_bound_prompt(work_store, "unconf-task", "# Unconfirmed public heading\n")

    # Default: ONLY infra-private is opted in for the local brief title line (claude-cto decision, 30 Dec 2026);
    # every other private repo stays unopened and empty, and infra-private never exposes progress/results or leaves main.
    assert set(snapshot_store.LOCAL_BRIEF_TITLE_REPOS) == {"infra-private"}
    opened: list[str] = []
    real_open = os.open

    def spy_open(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and str(path).endswith(".prompt"):
            opened.append(Path(path).name)
        return real_open(path, *args, **kwargs)

    workers_collect.reset_workers_payload_cache()
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", spy_open)
        work = workers_collect.running_work(work_store.ctx)
    rows = {row["task_id"]: row for row in work["items"]}
    assert "other-priv.prompt" not in opened and "priv-marked.prompt" not in opened
    assert (rows["infra-task"]["title"], rows["infra-task"]["private"], rows["infra-task"]["progress"], rows["infra-task"]["results"]) == (
        "Rotate infra backups", True, None, [],
    )
    assert (rows["infra-placed"]["title"], rows["infra-placed"]["server"], rows["infra-placed"]["progress"], rows["infra-placed"]["results"]) == (
        "Placed infra task from main prompt", "host-peer", None, [],
    )
    assert (rows["infra-placed-noprompt"]["title"], rows["infra-placed-noprompt"]["repository"], rows["infra-placed-noprompt"]["progress"], rows["infra-placed-noprompt"]["results"]) == (
        None, None, None, [],
    )
    assert (rows["other-priv"]["title"], rows["other-priv"]["progress"], rows["other-priv"]["results"]) == (None, None, [])
    assert (rows["priv-marked"]["title"], rows["priv-marked"]["progress"], rows["priv-marked"]["results"]) == (None, None, [])
    assert (rows["unconf-task"]["title"], rows["unconf-task"]["title_withheld"], rows["unconf-task"]["progress"], rows["unconf-task"]["results"]) == (None, True, None, [])

    with _snapshot_client(work_store.ctx) as client:
        public_text = client.get("/api/fleet/workers/v1").text
    for secret in ("Rotate infra backups", "Placed infra task from main prompt", "Secret other private heading", "Private marked heading"):
        assert secret not in public_text
    peer_report = _own_report(work_store, monkeypatch)
    for secret in ("Rotate infra backups", "Placed infra task from main prompt", "Secret other private heading", "Private marked heading"):
        assert secret not in json.dumps(peer_report)

    # With an empty allowlist, even infra-private prompts are never opened and stay empty.
    monkeypatch.setattr(snapshot_store, "LOCAL_BRIEF_TITLE_REPOS", frozenset())
    opened.clear()
    workers_collect.reset_workers_payload_cache()
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", spy_open)
        empty_rows = {row["task_id"]: row for row in workers_collect.running_work(work_store.ctx)["items"]}
    assert "infra-task.prompt" not in opened and "infra-placed.prompt" not in opened
    assert (empty_rows["infra-task"]["title"], empty_rows["infra-task"]["repository"], empty_rows["infra-task"]["progress"], empty_rows["infra-task"]["results"]) == (
        None, None, None, [],
    )


def test_progress_and_results_cover_all_states_and_read_prompt_head_once(work_store, monkeypatch) -> None:
    """Defect class: progress guesses or misclassifies PR/review/merge states (including attributing an earlier branch
    merge from _pr_indexes to a later task), results omit PR/page links, or a prompt file is re-read on every round."""
    from lu_machinery.api import git_hygiene_router
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos

    repos = load_fleet_repos()
    slug = repos[work_store.public].github
    now = datetime.now(UTC)
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _ctx: frozenset({(work_store.public, slug.lower())}))
    # Explicit --branch publish_branch whose suffix differs from task_id (no matching task_reference) still matches
    # via git_hygiene_router._pull_request_row's internal _same_repo_branch, while forks/private/redacted/HTTP strip it (F7).
    slugs = frozenset({slug.lower()})
    explicit_node = {
        "number": 108, "title": "Custom branch PR", "isDraft": False, "createdAt": now.isoformat().replace("+00:00", "Z"),
        "mergeStateStatus": "UNSTABLE", "headRefName": "claude/custom-explicit-branch", "headRefOid": "c" * 40,
        "isCrossRepository": False,
        "headRef": {"target": {"oid": "c" * 40, "statusCheckRollup": {"state": "FAILURE"}, "status": {"context": None}}},
    }
    explicit_pr_row = git_hygiene_router._pull_request_row(
        explicit_node, private=False, repository=slug, slugs=slugs, tasks_dir=work_store.tasks,
    )
    fork_pr_row = git_hygiene_router._pull_request_row(
        {**explicit_node, "number": 109, "isCrossRepository": True}, private=False, repository=slug, slugs=slugs, tasks_dir=work_store.tasks,
    )
    priv_pr_row = git_hygiene_router._pull_request_row(
        {**explicit_node, "number": 110}, private=True, repository=slug, slugs=slugs, tasks_dir=work_store.tasks,
    )
    assert explicit_pr_row["task_reference"] is None and "_head_branch" not in explicit_pr_row
    assert explicit_pr_row["_same_repo_branch"] == "claude/custom-explicit-branch"
    assert "_same_repo_branch" not in fork_pr_row and "_same_repo_branch" not in priv_pr_row
    redacted_payload = git_hygiene_router.redact_unconfirmed(
        {"repositories": [{"key": work_store.public, "repository": slug, "private": False, "pull_requests": [explicit_pr_row]}]},
        frozenset(),
    )
    assert "_same_repo_branch" not in redacted_payload["repositories"][0]["pull_requests"][0]

    pr_payload = {
        "status": "ok",
        "repositories": [{
            "key": work_store.public, "repository": slug, "status": "ok", "private": False,
            "pull_requests": [
                {"number": 101, "url": f"https://github.com/{slug}/pull/101", "task_reference": "pr-open", "_head_branch": "agy/pr-open", "ci": "pending", "review": None},
                {"number": 102, "url": f"https://github.com/{slug}/pull/102", "task_reference": "pr-red", "_head_branch": "agy/pr-red", "ci": "failure", "review": None},
                {"number": 103, "url": f"https://github.com/{slug}/pull/103", "task_reference": "pr-rev", "_head_branch": "agy/pr-rev", "ci": "success", "review": "pending"},
                {"number": 104, "url": f"https://github.com/{slug}/pull/104", "task_reference": "pr-ok", "_head_branch": "agy/pr-ok", "ci": "success", "review": "success"},
                {"number": 105, "url": f"https://github.com/{slug}/pull/105", "task_reference": "pr-pub-base", "_head_branch": "claude/pr-pub-base", "ci": "success", "review": "success"},
                explicit_pr_row,
            ],
        }],
    }
    monkeypatch.setattr(git_hygiene_router, "stored_pull_requests", lambda _ctx, **_kw: (pr_payload, 1.0))
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    pr_app = FastAPI()
    pr_app.state.ctx = work_store.ctx
    pr_app.include_router(git_hygiene_router.router, prefix="/api/git")
    monkeypatch.setattr(git_hygiene_router, "cache_get_stored", lambda _k: (pr_payload, 1.0))
    monkeypatch.setattr(git_hygiene_router, "_live_workers", lambda _ctx: {})
    pr_http = TestClient(pr_app).get("/api/git/pull-requests")
    assert pr_http.status_code == 200
    assert "_same_repo_branch" not in pr_http.text and "custom-explicit-branch" not in pr_http.text
    # Earlier merged PR on a reused branch updated after a later task started must NOT attribute merged to the later task (F5).
    monkeypatch.setattr(git_hygiene_router, "_pr_indexes", {
        slug.lower(): git_hygiene_router._PrIndex(ready=True, complete=True, rows={
            90: {"number": 90, "state": "merged", "head_ref": "agy/w-plain", "updated_at": now.isoformat().replace("+00:00", "Z")},
        }),
    })

    work_store.wait("q-wait", 1, review=False, ticket=work_store.card("Waiting task"))
    work_store.add("w-plain", 2, worktree_branch="agy/w-plain")
    _write_bound_prompt(work_store, "w-plain", "# Plain working task\n" + ("x" * (48 * 1024)))
    work_store.add("w-pr-open", 3, worktree_branch="agy/pr-open", page="a1/lesson-01")
    work_store.add("w-pr-red", 4, worktree_branch="agy/pr-red")
    work_store.add("w-pr-rev", 5, worktree_branch="agy/pr-rev")
    work_store.add("w-pr-ok", 6, worktree_branch="agy/pr-ok")
    work_store.add("w-pub-cont", 7, worktree_branch="claude/w-pub-cont", publish_branch="claude/pr-pub-base")
    work_store.add("w-custom-branch", 16, worktree_branch="claude/w-custom-branch", publish_branch="claude/custom-explicit-branch")
    work_store.add("w-child-rev", 8, worktree_branch="agy/w-child-rev")
    work_store.add("w-child-reviewer", 9, parent_task_id="w-child-rev", pr=200)
    work_store.add("w-gone", 10, pid=2**31 - 1)
    work_store.add("w-merged-run", 11, delivery_pr=f"{slug}#106", delivery_merge_sha="a" * 40)

    # Ended tasks: merged via record, open PR, plain finished without PR (even with an older merged PR on same branch), deferred.
    work_store.add("e-merged", 12, status="done", finished_at=now.isoformat(),
                   delivery_pr=f"{slug}#107", delivery_merge_sha="b" * 40, page="bio/monomakh")
    work_store.add("e-open", 13, status="done", finished_at=now.isoformat(), worktree_branch="agy/pr-ok")
    work_store.add("e-plain", 14, status="done", finished_at=now.isoformat(), worktree_branch="agy/w-plain")
    work_store.add("e-deferred", 15, status="failed", pid=None, finished_at=now.isoformat(),
                   never_started_reason="admission_capacity", admission_class="deferred", refusal_reason="subscription_capacity")

    # Verify each prompt is opened at most once across repeated collector rounds, including >32 KiB prompts.
    workers_collect.reset_workers_payload_cache()
    prompt_opens: list[str] = []
    real_open = os.open

    def spy_open(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and str(path).endswith(".prompt"):
            prompt_opens.append(Path(path).name)
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", spy_open)
        running_1 = workers_collect.running_work(work_store.ctx)
        opens_after_first = len(prompt_opens)
        running_2 = workers_collect.running_work(work_store.ctx)
    assert opens_after_first == 1 and len(prompt_opens) == opens_after_first
    assert running_1["items"] == running_2["items"]

    run_by_id = {row["task_id"]: row for row in running_1["items"]}
    assert run_by_id["q-wait"]["progress"] == "waiting"
    assert (run_by_id["w-plain"]["title"], run_by_id["w-plain"]["progress"], run_by_id["w-plain"]["results"]) == ("Plain working task", "working", [])
    assert run_by_id["w-pr-open"]["progress"] == "pull_request_open"
    assert run_by_id["w-pr-open"]["results"] == [
        {"kind": "pull_request", "url": f"https://github.com/{slug}/pull/101", "label": "PR #101"},
        {"kind": "page", "url": "/pages?page=a1/lesson-01", "label": "a1/lesson-01"},
    ]
    assert run_by_id["w-pr-red"]["progress"] == "checks_failed"
    assert run_by_id["w-pr-rev"]["progress"] == "in_review"
    assert run_by_id["w-pr-ok"]["progress"] == "approved"
    assert (run_by_id["w-pub-cont"]["progress"], run_by_id["w-pub-cont"]["results"]) == (
        "approved", [{"kind": "pull_request", "url": f"https://github.com/{slug}/pull/105", "label": "PR #105"}],
    )
    assert (run_by_id["w-custom-branch"]["progress"], run_by_id["w-custom-branch"]["results"]) == (
        "checks_failed", [{"kind": "pull_request", "url": f"https://github.com/{slug}/pull/108", "label": "PR #108"}],
    )
    assert run_by_id["w-child-rev"]["progress"] == "in_review"
    assert (run_by_id["w-child-reviewer"]["progress"], run_by_id["w-child-reviewer"]["results"]) == ("working", [])
    assert run_by_id["w-gone"]["progress"] is None
    assert (run_by_id["w-merged-run"]["progress"], run_by_id["w-merged-run"]["results"]) == (
        "merged", [{"kind": "pull_request", "url": f"https://github.com/{slug}/pull/106", "label": "PR #106"}],
    )

    ended = workers_collect.ended_work(work_store.ctx)
    end_by_id = {row["task_id"]: row for row in ended["items"]}
    assert (end_by_id["e-merged"]["progress"], end_by_id["e-merged"]["results"]) == (
        "merged",
        [
            {"kind": "pull_request", "url": f"https://github.com/{slug}/pull/107", "label": "PR #107"},
            {"kind": "page", "url": "/pages?page=bio/monomakh", "label": "bio/monomakh"},
        ],
    )
    assert end_by_id["e-open"]["progress"] == "approved"
    assert (end_by_id["e-plain"]["progress"], end_by_id["e-plain"]["results"]) == (None, [])
    assert (end_by_id["e-deferred"]["progress"], end_by_id["e-deferred"]["results"]) == (None, [])


def test_peer_reports_support_older_releases_multiple_servers_and_reject_private_words(work_store, monkeypatch) -> None:
    """Defect class: an older peer release without order_title/stream fails validation, a third server is ignored, an
    unconfirmed peer sends prompt words across hosts (F2), or a peer report carries private words into main."""
    from lu_machinery.api import config as api_config

    settings = work_store.tasks.parent / "placement-three.json"
    _placement_settings(settings, ("host-peer", "host-third"))
    monkeypatch.setenv(placement.SETTINGS_ENV, str(settings))

    # Generate reports from host-third: without public confirmation no prompt heading leaves the peer (F2);
    # with public confirmation only confirmed-public work includes order_title, never private or unconfirmed work.
    work_store.add("third-pub", 2, "Third ticket", server=None)
    _write_bound_prompt(work_store, "third-pub", "# Clean the third server cache\n")
    work_store.add("third-unconf", 3, repo=work_store.unconfirmed, server=None)
    _write_bound_prompt(work_store, "third-unconf", "# Unconfirmed third heading\n")
    work_store.add("third-priv", 4, repo=work_store.hidden, server=None)
    _write_bound_prompt(work_store, "third-priv", "# Top secret third work\n")
    unconfirmed_report = _own_report(work_store, monkeypatch)
    assert not any(
        words in json.dumps(unconfirmed_report)
        for words in ("Clean the third server cache", "Unconfirmed third heading", "Top secret third work")
    )
    monkeypatch.setattr(api_config, "BATCH_STATE_DIR", work_store.tasks.parent)
    newer_report = json.loads(json.dumps(workers_collect.own_work(confirmed_public={work_store.public})))
    assert "Top secret third work" not in json.dumps(newer_report)
    assert "Unconfirmed third heading" not in json.dumps(newer_report)
    assert "Clean the third server cache" in json.dumps(newer_report)

    # Clear local store and synthesize an older-release report from host-peer (no order_title or stream keys).
    for path in work_store.tasks.rglob("*.*"):
        path.unlink()
    newer_by_id = {row["id"]: row for row in newer_report["items"]}
    older_row = {
        k: v for k, v in newer_by_id["third-pub"].items() if k not in {"order_title", "stream"}
    }
    older_row.update(id="old-peer-task", task_id="old-peer-task", card=work_store.card("Older release ticket"))
    older_report = {"complete": True, "queue_readable": True, "items": [older_row]}

    now = datetime.now(UTC)
    first_iso = (now - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
    upsert_report({"host_id": "host-peer", "collected_at": first_iso, "workers": [], "running_work": older_report},
                  store=work_store.ctx.stores.report_store)
    upsert_report({"host_id": "host-third", "collected_at": first_iso, "workers": [], "running_work": newer_report},
                  store=work_store.ctx.stores.report_store)

    work = workers_collect.running_work(work_store.ctx)
    assert work["unseen_servers"] == []
    assert sorted(r["server"] for r in work["server_reports"]) == ["host-peer", "host-third"]
    assert all(r["complete"] is True for r in work["server_reports"])
    rows = {row["task_id"]: row for row in work["items"]}
    assert (rows["old-peer-task"]["title"], rows["old-peer-task"]["server"], rows["old-peer-task"]["progress"]) == (
        "Older release ticket", "host-peer", "working",
    )
    assert (rows["third-pub"]["title"], rows["third-pub"]["server"], rows["third-pub"]["progress"]) == (
        "Clean the third server cache", "host-third", "working",
    )
    assert (rows["third-priv"]["title"], rows["third-priv"]["private"], rows["third-priv"]["progress"], rows["third-priv"]["results"]) == (
        None, True, None, [],
    )

    # A rogue peer sending order_title on a private row is rejected by PeerWork validation.
    rogue_priv = {**newer_by_id["third-priv"], "order_title": "Smuggled private title"}
    later_iso = now.isoformat().replace("+00:00", "Z")
    upsert_report({"host_id": "host-third", "collected_at": later_iso, "workers": [],
                   "running_work": {**newer_report, "items": [newer_by_id["third-pub"], rogue_priv]}},
                  store=work_store.ctx.stores.report_store)
    rogue_work = workers_collect.running_work(work_store.ctx)
    third_report = next(r for r in rogue_work["server_reports"] if r["server"] == "host-third")
    assert third_report["complete"] is False
    assert "Smuggled private title" not in json.dumps(rogue_work)

"""Unmocked TestClient probe for /api/fleet/workers/v1 (#7187, #7265)."""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import hashlib
import json
import os
import sqlite3
import time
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
    """Exercise real adapters on fixture stores without monkeypatching the collector."""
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
    assert host["worker_freshness"] == "fresh"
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
    """A task store beside one placement server, with ``add`` for a record and ``wait`` for a queued start."""
    from lu_machinery.api import delegate_router, git_hygiene_router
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

    def add(task_id: str, minute: int, brief: str | None = None, **fields: object) -> None:
        (tasks / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "schema_version": 2, "agent": "claude", "model": "claude-opus-5-6", "claude_account": "a",
            "status": "running", "pid": os.getpid(), "run_nonce": task_id, "repo": public, "server": "main",
            "started_at": f"2026-12-25T00:{minute:02}:00+00:00",
            "prompt_sha256": hashlib.sha256((brief or "").encode()).hexdigest(), **fields,
        }), encoding="utf-8")
        if brief is not None:
            (tasks / f"{task_id}.prompt").write_text(brief, encoding="utf-8")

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
    return SimpleNamespace(ctx=ctx, tasks=tasks, add=add, wait=wait, public=public, hidden=hidden, unconfirmed=unconfirmed)


def _own_report(store, monkeypatch) -> dict:
    """What this store's server would report of it, as the main server receives it."""
    from lu_machinery.api import config

    monkeypatch.setattr(config, "BATCH_STATE_DIR", store.tasks.parent)
    return json.loads(json.dumps(workers_collect.own_work()))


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
    work_store.add(long_id, 1, "Card: none\n```\n# a shell comment\n```\n\n## Repair the queue\n\nMore words.\n")
    work_store.add("reviewer", 9, "Rendered review text", parent_task_id=long_id, pr=77, server="host-peer")
    work_store.add("second", 5, "Card: none\n\nFind the slow test. Then stop.\n", status="spawning", pid=None, server=None,
                   agent="codex", claude_account=None)
    work_store.add("secret", 6, "# Rotate the vault\n", repo=work_store.hidden, agent="opencode", provider="openai-b", claude_account=None)
    work_store.add("lost", 7, "# Lost work\n", pid=2**31 - 1)
    work_store.add("ended", 8, "# Ended work\n", status="done")
    work_store.wait("queued", 10, submitter=long_id)
    work_store.wait("queued-secret", 11, repo=work_store.hidden)
    work_store.wait("queued-lost", 12, process_start=None)
    work_store.wait("queued-writer", 13, review=False, title="Sort the shelves")
    work_store.wait("queued-old", 14, review=False)  # an older release wrote no title
    work_store.wait("queued-odd", 15, review=False, title={"not": "a title"})
    work_store.add("unconfirmed", 16, "# Not yet confirmed\n", repo=work_store.unconfirmed)

    with _snapshot_client(work_store.ctx) as running:
        stored = fleet_workers_router.stored_work(work_store.ctx, fleet_workers_router.RUNNING_WORK)
        public_text = running.get("/api/fleet/workers/v1").text
    assert stored is not None
    work = stored[0]
    assert (work["readable"], work["complete"], work["queue_readable"], work["unseen_servers"]) == (True, True, True, ["host-peer"])
    assert (work["total"], work["waiting"]) == (5, 5)
    assert [(row["title"], row["private"], row["state"], row["server"], row["depth"]) for row in work["items"]] == [
        ("Repair the queue", False, "in_review", "main", 0),
        ("Review of pull request #77", False, "working", "host-peer", 1),
        ("Review", False, "waiting", None, 1),
        ("Find the slow test. Then stop.", False, "starting", None, 0),
        (None, True, "working", "main", 0),
        ("Lost work", False, "gone", "main", 0),
        (None, True, "waiting", None, 0),
        ("Review", False, "waiting_gone", None, 0),
        ("Sort the shelves", False, "waiting", None, 0),
        (None, False, "waiting", None, 0),
        (None, False, "waiting", None, 0),
        (None, False, "working", "main", 0),
    ]
    rows = {row["task_id"]: row for row in work["items"]}
    assert rows["queued"]["limits"] == ["host_memory"] and rows["queued"]["project"] is not None
    assert [name for name, row in rows.items() if row["title_withheld"]] == ["unconfirmed"]
    assert (rows["second"]["codex_account"], rows["secret"]["endpoint"]) == (None, "openai-b")
    for title in ("Repair the queue", "Rotate the vault", "Lost work"):
        assert title not in public_text


@pytest.mark.parametrize("collector", [False, True])
def test_ended_work_puts_failures_with_one_cause_together_and_names_the_cause(work_store, collector: bool) -> None:
    """Defect class: the same failure fills the list once per task, a cause is guessed or left out (a full provider told
    or a plan without Codex told as a spent account, a word in a program's output taken for a code), two causes that the dispatcher tells apart, two accounts, or two that no record names, share one failure, an old, running or private task is told as a fresh result, or a stop on request counts as a failure."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex

    now = datetime.now(UTC)

    def end(task_id: str, hours: float, status: str, brief: str | None = None, **fields: object) -> None:
        work_store.add(task_id, 1, brief, status=status, finished_at=(now - timedelta(hours=hours)).isoformat(), **fields)

    signed_out = "codex: exited with status 1: [stderr excerpt withheld] [stderr_cause=auth]"
    end("auth-old", 3, "failed", "# First try\n", error=signed_out, claude_account=None, codex_account="b-sub", agent="codex")
    end("auth-new", 2, "failed", "# Second try\n", error=signed_out, claude_account=None, codex_account="b-sub", agent="codex")
    end("auth-other", 4, "failed", error=signed_out, claude_account=None, codex_account="sub", agent="codex")
    end("refused", 5, "failed", never_started_reason="admission_capacity", refusal_reason="disk_pressure")
    end("no-balance", 5.5, "failed", never_started_reason="route_eligibility",
        error="route_eligibility: opencode_endpoint_balance_unknown: the estimate could not be read")
    full = {"claude_account": None, "codex_account": "sub", "agent": "codex"}
    end("odd", 6, "failed", error="claude: exited with status 1")
    end("noisy", 6.5, "failed", error="codex: exited with status 1: placement_x supervisor [stderr_cause=auth] rate_limit", **full)
    end("late", 7, "timeout", error="process deadline exceeded")
    end("spent", 7.1, "rate_limited", error="codex: You've hit your usage limit. Try again later.", **full)
    end("busy-codex", 7.2, "rate_limited", error="codex: Selected model is at capacity. Please try a different model.", **full)
    end("busy-claude", 7.3, "rate_limited", error="claude: API Error: Repeated 529 Overloaded errors")
    end("either", 7.4, "rate_limited", error="agy: quota or capacity limit (exhausted)", claude_account=None, agent="agy")
    unnamed = {"claude_account": None, "never_started_reason": "route_eligibility", "error": "route_eligibility: opencode_endpoint_below_floor: the estimate is 1 USD"}
    end("poor-1", 7.5, "failed", **unnamed)
    end("poor-2", 7.6, "failed", **unnamed)
    end("empty", 8, "no_deliverable")
    end("empty-too", 8.1, "no_deliverable")
    end("dirty", 8.2, "no_deliverable", error="worktree_dirty_or_unknown", no_deliverable_reason="worktree_dirty_or_unknown")
    end("outside-1", 8.3, "no_deliverable", no_deliverable_reason="outside_owned_paths: docs/a.md")
    end("outside-2", 8.4, "no_deliverable", no_deliverable_reason="outside_owned_paths: docs/b.md")
    end("newer", 8.5, "no_deliverable", no_deliverable_reason="a_newer_cause: words of a program")
    refused_plan = "This organization cannot be used for Codex usage because it is enrolled in the monthly API Credits benefit"
    end("no-plan", 8.6, "rate_limited", error=f"codex: {refused_plan}", **full)
    end("no-plan-raw", 8.7, "rate_limited", error='codex: {"type":"error","error":{"message":"' + refused_plan, **full)
    end("no-plus", 8.8, "rate_limited", error="codex: To use Codex with your ChatGPT plan, upgrade to Plus: (a page).", **full)
    end("handed-over", 8.9, "no_deliverable", "# Lead the work\n", no_deliverable_reason="orchestrator_handoff: turn handed off (handoff_ref=1)")
    end("money", 9, "failed", error="claude: terminal error", provider_terminal_error_code="billing_error")
    end("good", 1, "done", "# Repair the queue\n")
    end("halted", 1.5, "cancelled", "# Sort the shelves\n")
    end("secret", 1.7, "done", "# Rotate the vault\n", repo=work_store.hidden)
    end("yesterday", 30, "failed", error="old news")
    work_store.add("busy", 1, "# Still at work\n")
    receipt = {"schema": "a-receipt.v1", "task_id": "good", "status": "ran", "finished_at": now.isoformat()}
    (work_store.tasks / "good.sandbox.json").write_text(json.dumps(receipt), encoding="utf-8")  # no task

    if collector:
        with CollectorTaskBatch(CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task)).use():
            work = workers_collect.ended_work(work_store.ctx)
    else:
        work = workers_collect.ended_work(work_store.ctx)
    assert (work["readable"], work["complete"], work["total"], work["failed"], work["other_servers"]) == (True, True, 4, 24, ["host-peer"])
    assert [(row["title"], row["private"], row["stopped"]) for row in work["items"]] == [
        ("Repair the queue", False, False), ("Sort the shelves", False, True), (None, True, False), ("Lead the work", False, False),
    ]
    assert [(row["task_id"], row["count"], row["reason"]) for row in work["failures"]] == [
        ("auth-new", 2, "The account is not signed in"),
        ("auth-other", 1, "The account is not signed in"),
        ("refused", 1, "Did not start: the server could not take it then (disk pressure)"),
        ("no-balance", 1, "Did not start: the balance of the paid account could not be read"),
        ("odd", 1, "It stopped with an error; the cause is not known"),
        ("noisy", 1, "It stopped with an error; the cause is not known"),
        ("late", 1, "It hit a time limit"),
        ("spent", 1, "The account reached its limit or has no credit"),
        ("busy-codex", 1, "The provider was overloaded"),
        ("busy-claude", 1, "The provider was overloaded"),
        ("either", 1, "The provider turned it away: the account's limit or its own load, the record does not say which"),
        ("poor-1", 1, "Did not start: the paid account has too little money left"),
        ("poor-2", 1, "Did not start: the paid account has too little money left"),
        ("empty", 1, "It ended without delivering its work"),
        ("empty-too", 1, "It ended without delivering its work"),
        ("dirty", 1, "It left work that was not committed, or its files could not be read"),
        ("outside-1", 2, "It changed files that were not part of its task"),
        ("newer", 1, "It ended without delivering its work (a newer cause)"),
        ("no-plan", 3, "This account may not be used for Codex"),
        ("money", 1, "The account cannot pay for the work"),
    ]
    assert work["failures"][0]["title"] == "Second try"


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
    for wrong in ({"repo": ["not", "text"]}, {"never_started_reason": ["not", "text"]}, {"finished_at": "yesterday"},
                  {"finished_at": 20261225}, {"finished_at": now[:10]},
                  {"finished_at": ["not", "text"]}, {"finished_at": "0001-01-01T00:00:00+14:00"}):  # beside a healthy one
        work_store.add("strange", 1, status="failed", **wrong)
        work = workers_collect.ended_work(work_store.ctx)
        assert (work["complete"], [row["task_id"] for row in work["failures"]]) == (False, ["failed"])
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
        work_store.add(name, 1, f"# Work of {name}\n", status="failed", finished_at=finished, error=f"claude: {name}", claude_account=name)
    archive = work_store.tasks / "archive"
    archive.mkdir()
    (work_store.tasks / "moved.json").rename(archive / "moved.json")
    os.link(work_store.tasks / "moving.json", archive / "moving.json")
    batch = CollectorTaskBatch(CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task))
    with batch.use() if collector else contextlib.nullcontext():
        work = workers_collect.ended_work(work_store.ctx)
    assert (work["complete"], work["failed"], sorted(row["title"] for row in work["failures"])) == (True, 2, ["Work of moved", "Work of moving"])


@pytest.mark.parametrize("collector", [False, True])
def test_an_archive_move_neither_hides_a_failure_nor_waits_for_the_page(work_store, monkeypatch, collector: bool) -> None:
    """Defect class: a reading in the middle of the move, when the record has only the archiver's private name, or one
    whose listing it left before it was read, tells hours without a failure and calls itself new; the reading waits
    for the archiver, or keeps it waiting while it reads the records."""
    from lu_machinery.api import delegate_router, snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex
    from lu_machinery.orchestration import stale_task_records

    index = CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task)
    snapshot = fleet_workers_router.workers_snapshot(work_store.ctx)

    def reading() -> dict | None:
        with CollectorTaskBatch(index).use() if collector else contextlib.nullcontext():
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

    # The archiver takes a record that was listed and not yet read. It gets its lock at once.
    fail("third")
    owner, name = (CollectorTaskIndex, "_read_version") if collector else (delegate_router, "_read_task_state")
    read, since = getattr(owner, name), delegate_router.records_since
    listing_for_ended = collector

    def records_since(*args: object, **kwargs: object) -> object:
        nonlocal listing_for_ended
        listing_for_ended = True
        return since(*args, **kwargs)

    def read_after_move(*args: object, **kwargs: object) -> object:
        if listing_for_ended and (work_store.tasks / "third.json").exists():
            anchor = os.open(work_store.tasks, os.O_RDONLY)
            try:
                fcntl.flock(anchor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AssertionError("the reading holds the archive lock while it reads records") from None
            finally:
                os.close(anchor)
            contextvars.Context().run(archive)  # another process: it does not see this reading's inventory
        return read(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(delegate_router, "records_since", records_since)
        patch.setattr(owner, name, read_after_move)
        assert reading() == after
    latest = reading()
    assert latest is not None and (latest["complete"], latest["failed"]) == (True, 3)


def test_ended_work_lists_every_finished_task_that_it_counts(work_store) -> None:
    """Defect class: a busy day has more finished tasks than the list holds, and the rest cannot be looked up."""
    count = workers_collect.delegate_router.RECENT_FINISHED_LIMIT + 5
    for number in range(count):
        work_store.add(f"done-{number}", 1, status="done", finished_at=datetime.now(UTC).isoformat())
    work = workers_collect.ended_work(work_store.ctx)
    assert (work["total"], len(work["items"])) == (count, count)


def test_a_reused_task_id_does_not_lend_its_new_title_to_the_old_run(work_store) -> None:
    """Defect class: a task id is used again for private work, and the page still holds the old public record and shows
    the new brief's title with it."""
    from lu_machinery.api import snapshot_collector
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex

    finished = datetime.now(UTC).isoformat()
    work_store.add("again", 1, "# Repair the queue\n", status="crashed", finished_at=finished)
    work_store.add("next", 1, "# Sort the shelves\n")
    batch = CollectorTaskBatch(CollectorTaskIndex(work_store.tasks, snapshot_collector._project_task))
    with batch.use():
        batch.directories()
        assert workers_collect.ended_work(work_store.ctx)["failures"][0]["title"] == "Repair the queue"
        for name in ("again", "next"):
            (work_store.tasks / f"{name}.prompt").write_text("# Rotate the vault\n", encoding="utf-8")
        ended, running = workers_collect.ended_work(work_store.ctx), workers_collect.running_work(work_store.ctx)
    assert [(row["task_id"], row["title"]) for row in (*ended["failures"], *running["items"])] == [("again", None), ("next", None)]


def test_running_work_has_the_tasks_that_another_server_started_itself(work_store, monkeypatch) -> None:
    """Defect class: a helper or a waiting start in the other server's own store is missing, has no title, stands on the
    wrong server or not below its starter; its report carries a private title, or the page shows one that GitHub has not
    confirmed; a public route serves the list; a task that this server knows is shown twice or as still running."""
    long_id = "helper-" + "x" * 90
    work_store.add(long_id, 2, "# Find the slow test\n", parent_task_id="starter", server=None)
    work_store.add("their-review", 3, parent_task_id="starter", pr=78, server=None)
    work_store.add("secret", 4, "# Rotate the vault\n", repo=work_store.hidden)
    work_store.add("unconfirmed", 5, "# Not yet confirmed\n", repo=work_store.unconfirmed)
    work_store.add("ended", 6, "# Ended meanwhile\n")
    work_store.add("starter", 7, "# The other copy\n")
    work_store.wait("next", 8, review=False, title="Sort the shelves", submitter=long_id)
    report = _own_report(work_store, monkeypatch)
    assert (report["complete"], report["queue_readable"], len(report["items"])) == (True, True, 7)
    assert "Rotate the vault" not in json.dumps(report)
    for path in work_store.tasks.rglob("*.*"):
        path.unlink()
    work_store.add("starter", 1, "# Repair the queue\n")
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
    assert "host-peer" in public_text
    assert not any(title in public_text for title in ("Repair the queue", "Find the slow test", "Sort the shelves", "running_work"))


def test_a_damaged_list_of_another_server_is_told_and_costs_only_its_own_rows(work_store, monkeypatch) -> None:
    """Defect class: a malformed or partly read list of another server passes for complete, or hides its healthy rows."""
    work_store.add("helper", 2, "# Find the slow test\n")
    report = _own_report(work_store, monkeypatch)
    (work_store.tasks / "helper.json").unlink()
    good = report["items"][0]
    for change, whole, tickets in (
        ({}, True, True), ({"complete": False}, False, True), ({"queue_readable": None}, True, False),
        ({"items": [good, {**good, "id": "../helper"}]}, False, True), ({"items": [good, {**good, "id": "b", "limits": "disk"}]}, False, True),
        ({"items": [good, None]}, False, True), ({"items": [{**good, "of_a_newer_release": 1}]}, True, True),
    ):
        _peer_report(work_store, {**report, **change})
        work = workers_collect.running_work(work_store.ctx)
        assert (work["complete"], work["queue_readable"], work["total"], work["unseen_servers"]) == (whole, tickets, 1, []), change
    _peer_report(work_store, {**report, "items": "none"})
    assert workers_collect.running_work(work_store.ctx)["complete"] is False
    _peer_report(work_store, None)  # an older release, or a store that it could not read
    assert workers_collect.running_work(work_store.ctx)["unseen_servers"] == ["host-peer"]


def test_cloud_agents_are_told_by_their_last_sign_and_never_as_running(work_store, monkeypatch) -> None:
    """Defect class: a cloud agent is called running, or idle although it pushed; the commit that its branch began with
    counts as its work; a merged one whose branch is gone stays on the page as if it had pushed nothing; an unread
    branch passes for an empty one; an unconfirmed title is shown."""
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
    begin("silent", 7)
    begin("unread", 0.5, work_store.unconfirmed)
    pushed = (now - timedelta(minutes=8)).isoformat()
    branches = [{"name": f"claude/cloud-{name}", "last_commit_at": at} for name, at in (
        ("begun", (now - timedelta(days=1)).isoformat()), ("pushed", pushed), ("review", pushed), ("silent", (now - timedelta(hours=5)).isoformat()))]
    reports = {work_store.public: ({"repository": "Own/Name", "remote_branches": branches}, 60.0)}
    monkeypatch.setattr(git_hygiene_router, "stored_repo_leftovers", lambda _ctx, key: reports.get(key))
    index = git_hygiene_router._PrIndex(ready=True, rows={
        number: {"number": number, "state": state, "head_ref": f"claude/cloud-{name}"}
        for number, state, name in ((1, "closed", "review"), (2, "open", "review"), (3, "merged", "merged"))})
    monkeypatch.setattr(git_hygiene_router, "_pr_indexes", {"own/name": index})

    work = workers_collect.cloud_work(work_store.ctx)
    assert [(row["task_id"], row["state"], row["pr"], row["seen_at"] is not None) for row in work["items"]] == [
        ("silent", "silent", None, True), ("quiet", "started", None, False), ("begun", "started", None, False),
        ("pushed", "pushed", None, True), ("review", "in_review", 2, True), ("unread", "unread", None, False),
    ]
    assert (work["items"][1]["title"], work["items"][1]["claude_account"], work["items"][1]["model"]) == ("Work of quiet", "a", "claude-opus-5-6")
    assert (work["items"][-1]["title"], work["items"][-1]["title_withheld"]) == (None, True)
    assert work["branches_age_s"] == 60.0 + 15 * 60
    index.ready, index.rows = False, {}  # the pull requests are not read yet, so nobody knows whether one was merged
    assert {row["state"] for row in workers_collect.cloud_work(work_store.ctx)["items"]} == {"silent", "unread"}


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
        work_store.add("next", 2, "# Started a moment ago\n")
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
    (work_store.tasks / "damaged.json").write_text('{"task_id": "damaged", "status": "runn', encoding="utf-8")
    for _again in range(2):  # a second look at the same damaged file still says so
        assert workers_collect.running_work(work_store.ctx)["complete"] is False
    (work_store.tasks / "damaged.json").unlink()
    work_store.add("healthy", 1)
    work_store.add("odd", 2, repo=["not", "text"])
    odd = workers_collect.running_work(work_store.ctx)
    assert (odd["complete"], odd["total"]) == (False, 1)
    work_store.wait("next", 3)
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

"""Tests for the Routing page's recent-decisions window (``runtime_router.routing_decisions``).

The window is the last 24 hours of hot task records. A record is skipped by its
mtime before it is read, then kept only when its own ``started_at`` is inside the
window. A missing task store is unknown, never an empty day.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import lu_machinery.api.runtime_router as runtime_router
from lu_machinery.agent_runtime import codex_accounts
from lu_machinery.api import panel_values, snapshot_collector
from lu_machinery.api.main import app
from lu_machinery.api.state_helpers import cache_invalidate
from lu_machinery.common.task_store_paths import CollectorTaskBatch

_NOW = datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _ctx(batch_state_dir: Path):
    return app.state.ctx.with_roots(batch_state_dir=batch_state_dir)


def _write_record(tasks_dir: Path, name: str, record: dict, *, mtime: datetime | None = None) -> None:
    tasks_dir.mkdir(parents=True, exist_ok=True)
    path = tasks_dir / f"{name}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))


def _write_task(task_id: str, *, started: datetime, **fields) -> dict:
    return {
        "schema_version": 2, "task_id": task_id, "agent": "codex", "model": "gpt-6.2-sol", "effort": "high",
        "mode": "workspace-write", "codex_account": "sub", "status": "done", "started_at": _iso(started),
        "run_nonce": "0" * 32, "options": {"codex_account": "sub"},
        "admission": {"admitted": True, "forced": False, "failures": [], "meter": "codex:a"}, **fields,
    }


def test_window_boundary_keeps_the_last_day_and_never_leaks_older_starts(tmp_path):
    """Defect class: window boundary leak or drop (started_at against the mtime prefilter).

    A record started an hour ago is a decision. One started 30 hours ago is
    outside the window both when its file was rewritten since (fresh mtime, old
    start) and when it was not (old mtime): neither is counted, whatever its
    status. A start hours in the future is no decision either: it is counted as
    unreadable.
    """
    tasks = tmp_path / "batch_state" / "tasks"
    _write_record(tasks, "recent-write", _write_task("recent-write", started=_NOW - timedelta(hours=1)))
    old = _NOW - timedelta(hours=30)
    _write_record(tasks, "old-rewritten", _write_task("old-rewritten", started=old))
    _write_record(tasks, "old-untouched", _write_task("old-untouched", started=old), mtime=old)
    _write_record(tasks, "old-running", _write_task("old-running", started=old, mode="read-only", status="running",
                                                    pid=os.getpid(), process_start="00000000-0000-4000-8000-000000000000:1"), mtime=old)
    _write_record(tasks, "from-the-future", _write_task("from-the-future", started=_NOW + timedelta(hours=2)))

    result = runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))

    assert result["status"] == "partial"
    assert [row["task_id"] for row in result["decisions"]] == ["recent-write"]
    (row,) = result["decisions"]
    # Dispatch records the default Codex account even when none was asked for, so the chooser is not recorded.
    assert (row["kind"], row["pool"], row["model_by"], row["account_by"]) == ("write", "codex:a", "brief", "not_recorded")
    assert row["admission"] == {"state": "admitted", "reason": None}
    assert result["counts"]["brief"]["total"] == 1
    assert result["counts"]["resolver"]["total"] == 0
    assert result["unreadable"] == 1


def test_warm_sweep_reuses_catalog_resolution_and_sees_catalog_changes(tmp_path, monkeypatch):
    """Unchanged collector records with a shared model need one catalog read and alias resolution per sweep."""
    ctx = _ctx(tmp_path / "batch_state")
    tasks = tmp_path / "batch_state" / "tasks"
    index = snapshot_collector._SnapshotTaskIndex(tasks)
    for name in ("third", "first", "second"):
        _write_record(tasks, name, _write_task(name, started=_NOW, model="fixture-alias"))

    loads = 0
    resolutions = 0
    canonical = panel_values.canonical_model_id
    model = "gpt-6.2-sol"

    def read_catalog():
        nonlocal loads
        loads += 1
        return {"models": {model: {"aliases": ["fixture-alias"]}}}

    def resolve_model(value, catalog):
        nonlocal resolutions
        resolutions += 1
        return canonical(value, catalog)

    monkeypatch.setattr(panel_values, "load_model_catalog", read_catalog)
    monkeypatch.setattr(panel_values, "canonical_model_id", resolve_model)
    with CollectorTaskBatch(index).use():
        assert runtime_router.routing_decisions(ctx)["total"] == 3

    loads = resolutions = 0
    model = "gemini-4-neon"
    with CollectorTaskBatch(index).use():
        rows = runtime_router.routing_decisions(ctx)["decisions"]
    assert [(row["task_id"], row["model"]) for row in rows] == [
        ("first", model), ("second", model), ("third", model),
    ]
    assert (loads, resolutions) == (1, 1)


def test_warm_sweep_reuses_codex_account_lookup_and_sees_replacements(tmp_path, monkeypatch):
    """A repeated Codex alias needs one defaults lookup per sweep, with no labels reused across sweeps."""
    ctx = _ctx(tmp_path / "batch_state")
    tasks = tmp_path / "batch_state" / "tasks"
    index = snapshot_collector._SnapshotTaskIndex(tasks)
    for name in ("first", "second", "third"):
        _write_record(tasks, name, _write_task(name, started=_NOW, codex_account="legacy-a"))

    loads = 0
    alias_target = "sub"

    def read_defaults(*, env=None):
        nonlocal loads
        loads += 1
        return {"accounts": {"codex": {"aliases": {"legacy-a": alias_target}, "bound_accounts": ["b-sub"]}}}

    monkeypatch.setattr(codex_accounts, "load_agent_defaults", read_defaults)
    with CollectorTaskBatch(index).use():
        assert [row["account_by"] for row in runtime_router.routing_decisions(ctx)["decisions"]] == ["not_recorded"] * 3

    target = tasks / "third.json"
    before = target.stat()
    replacement = tmp_path / "replacement.json"
    replacement.write_text(target.read_text(encoding="utf-8").replace("legacy-a", "legacy-b"), encoding="utf-8")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert replacement.stat().st_size == before.st_size
    replacement.replace(target)

    alias_target = "b-sub"
    loads = 0
    with CollectorTaskBatch(index).use():
        rows = runtime_router.routing_decisions(ctx)["decisions"]
    assert [(row["task_id"], row["account_by"]) for row in rows] == [
        ("first", "helper"), ("second", "helper"), ("third", None),
    ]
    assert loads == 2  # one per alias, including a refused label


def test_refused_start_shows_requested_id_and_plain_reason_not_the_raw_clause(tmp_path):
    """Defect class: a refused start shown under its refusal id, its raw admission text or the wrong pool.

    Dispatch records a refused start under a fresh id and keeps the id it asked
    for in ``requested_task_id``. The row uses the asked-for id, the pool admission
    recorded (here Codex b, although the record's own account field says a), and
    a reason built from the typed meter fields only: free text in ``failures`` is
    never shown.
    """
    tasks = tmp_path / "batch_state" / "tasks"
    snapshot = {
        "admitted": False, "forced": False, "meter": "codex:b", "meter_defer": "cadence",
        "failures": ["meter codex:b: subscription_meter_defer=cadence (retry in 2.88s) SECRET-MARKER"],
    }
    refusal = _write_task(
        "f" * 32, started=_NOW - timedelta(minutes=3), status="failed", requested_task_id="wanted-task",
        never_started_reason="admission_capacity", admission=snapshot,
    )
    _write_record(tasks, "f" * 32, refusal)

    (row,) = runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))["decisions"]

    assert row["task_id"] == "wanted-task"
    assert row["pool"] == "codex:b"
    assert row["admission"] == {
        "state": "deferred",
        "reason": "admission deferred it: Codex b: another write had just started on this pool (launches are spaced out)",
    }
    assert "SECRET-MARKER" not in str(row)

    # A refusal written before any meter existed records no account choice: its pool is unknown, not the default.
    account_refusal = _write_task(
        "e" * 32, started=_NOW - timedelta(minutes=2), status="failed", requested_task_id="account-refused",
        never_started_reason="account_check", admission=None,
    )
    _write_record(tasks, "e" * 32, account_refusal)
    rows = {row["task_id"]: row for row in runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))["decisions"]}
    assert rows["account-refused"]["pool"] is None
    assert rows["account-refused"]["admission"] == {"state": "refused", "reason": "refused: the account check failed"}

    # A marker that proves no refusal keeps the row's own id, and its outcome and pool are unknown: one admission's
    # own classification rejects (malformed, contradicting the lifecycle), a code dispatch never writes, a capacity
    # deferral whose admission snapshot admitted it, or one with launch evidence (written only before launch).
    for name, marker in (("d" * 32, False), ("c" * 32, ""), ("b" * 32, {"code": "x"}), ("a" * 32, "not_a_refusal")):
        _write_record(tasks, name, _write_task(name, started=_NOW - timedelta(minutes=1), status="failed",
                                               requested_task_id="other-task", never_started_reason=marker))
    _write_record(tasks, "9" * 32, _write_task("9" * 32, started=_NOW - timedelta(minutes=1), status="done",
                                               requested_task_id="other-task", never_started_reason="admission_capacity"))
    _write_record(tasks, "8" * 32, _write_task("8" * 32, started=_NOW - timedelta(minutes=1), status="failed",
                                               requested_task_id="other-task", never_started_reason="admission_capacity"))
    _write_record(tasks, "7" * 32, _write_task("7" * 32, started=_NOW - timedelta(minutes=1), status="failed", pid=4242,
                                               requested_task_id="other-task", never_started_reason="admission_capacity",
                                               admission={**snapshot, "failures": []}))
    rows = {row["task_id"]: row for row in runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))["decisions"]}
    assert "other-task" not in rows
    for name in ("d" * 32, "c" * 32, "b" * 32, "a" * 32, "9" * 32, "8" * 32, "7" * 32):
        assert (rows[name]["pool"], rows[name]["admission"]["state"]) == (None, "unknown")
    # Any refused record but the CLI's (a fresh id naming the id asked for) is the task's own record, launched or
    # not: its own id, the refusal, and the pool its own account fields name.
    _write_record(tasks, "launched", _write_task("launched", started=_NOW - timedelta(minutes=1), status="failed",
                                                 pid=4242, requested_task_id="other-task",
                                                 never_started_reason="boundary_refusal"))
    _write_record(tasks, "unplaced", _write_task("unplaced", started=_NOW - timedelta(minutes=1), status="failed",
                                                 never_started_reason="worker_placement", admission=None,
                                                 codex_account="b-sub"))
    _write_record(tasks, "agentless", _write_task("agentless", started=_NOW - timedelta(minutes=1), status="failed",
                                                  never_started_reason="setup_refusal", admission=None, agent=[]))
    scan = runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))
    rows = {row["task_id"]: row for row in scan["decisions"]}
    # A wrongly typed agent names no pool; the refusal row stays readable.
    assert (rows["agentless"]["pool"], rows["agentless"]["admission"]["state"], scan["unreadable"]) == (None, "refused", 0)
    assert (rows["launched"]["pool"], rows["launched"]["admission"]) == (
        "codex:a", {"state": "refused", "reason": "refused by the write boundary"})
    assert (rows["unplaced"]["pool"], rows["unplaced"]["admission"]) == (
        "codex:b", {"state": "refused", "reason": "refused: no worker placement"})


def test_missing_task_store_is_unknown_not_an_empty_day(tmp_path, monkeypatch):
    """Defect class: unknown or unreadable task data read as a known, complete or current value.

    A missing store is unknown with no counts. A record in the window whose
    fields cannot be used (an unhashable, empty or unsupported ``mode``, an
    unreadable start time) never fails the scan and never vanishes: it makes the
    result partial. A store that stops being listable is unknown at once,
    although an earlier scan is cached, and the scan's age counts from its own
    ``as_of``. That age is the elapsed time rounded to the nearest millisecond, so
    it may sit up to half a millisecond above the true elapsed time.
    """
    result = runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))

    assert result["status"] == "unknown"
    assert result["reason"] == "task_records_missing"
    assert "counts" not in result
    assert "decisions" not in result

    tasks = tmp_path / "batch_state" / "tasks"
    recent = _NOW - timedelta(minutes=5)
    _write_record(tasks, "good", _write_task("good", started=recent))
    _write_record(tasks, "bad-mode", _write_task("bad-mode", started=recent, mode=[]))
    _write_record(tasks, "empty-mode", _write_task("empty-mode", started=recent, mode=""))
    _write_record(tasks, "other-mode", _write_task("other-mode", started=recent, mode="turbo"))
    _write_record(tasks, "bad-start", _write_task("bad-start", started=recent) | {"started_at": "9999-12-31T23:59:59-23:59"})
    partial = runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))
    assert partial["status"] == "partial"
    assert partial["unreadable"] == 4
    assert [row["task_id"] for row in partial["decisions"]] == ["good"]

    cache_invalidate()  # the route scans the store afresh
    # The route answers "pending" past its wall-clock deadline. This test checks the status a
    # finished scan yields, so the deadline is lifted for its reads instead of racing runner load.
    monkeypatch.setattr(runtime_router, "ROUTING_WAIT_S", 60.0)
    api = FastAPI()
    api.include_router(runtime_router.router, prefix="/api/runtime")
    api.dependency_overrides[runtime_router.get_ctx] = lambda: _ctx(tmp_path / "batch_state")
    with TestClient(api) as client:
        payload = client.get("/api/runtime/routing").json()
        assert payload["recent"]["status"] == "partial"
        last_reading = payload["recent"]["as_of"]
        scanned = datetime.fromisoformat(payload["recent"]["as_of"].replace("Z", "+00:00"))
        elapsed_s = (datetime.now(UTC) - scanned).total_seconds()
        # round(..., 3) in runtime_router: at most half a millisecond above elapsed_s.
        assert 0 <= payload["recent"]["age_s"] <= elapsed_s + 0.0005

        def listing_fault(_directory):
            raise PermissionError("listing refused")

        monkeypatch.setattr(runtime_router.dispatch_admission, "scan_record_candidates", listing_fault)
        monkeypatch.setattr(runtime_router.os, "scandir", listing_fault)
        unlistable = runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))
        assert unlistable["status"] == "unknown"
        assert unlistable["reason"] == "task_records_unreadable"
        assert "decisions" not in unlistable
        # The scan is cached, but the store is listed on every read.
        warm = client.get("/api/runtime/routing").json()
        assert (warm["recent"]["status"], warm["recent"]["reason"]) == ("unknown", "task_records_unreadable")
        assert warm["recent"]["age_s"] is None
        assert "counts" not in warm["recent"]
        # Unknown since the last reading, never since this attempt.
        assert warm["recent"]["as_of"] == last_reading


def test_private_ticket_never_projected_in_routing_row(tmp_path, monkeypatch):
    """Defect class: a private ticket reference exposed in a public routing row.

    Only a public record naming a ticket in a registered public repository projects it. A
    ``ticket_source_private`` record, the ``none`` marker, a missing ticket and an unreadable
    registry all project no ticket text.
    """
    from types import SimpleNamespace

    repos = {"machinery": SimpleNamespace(slugs=("agentic-machinery/machinery",), authorized_visibility="public")}
    monkeypatch.setattr(runtime_router.emit, "load_fleet_repos", lambda: repos)
    tasks = tmp_path / "batch_state" / "tasks"
    ticket = "agentic-machinery/machinery#1663"
    started = _NOW - timedelta(minutes=5)
    for name, extra in {"public": {"ticket": ticket}, "private": {"ticket": ticket, "ticket_source_private": True},
                        "marker": {"ticket": "none"}, "absent": {}}.items():
        _write_record(tasks, name, _write_task(name, started=started, repo="machinery", **extra))

    rows = {row["task_id"]: row for row in runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))["decisions"]}
    assert {name: row["ticket"] for name, row in rows.items()} == {"public": ticket, "private": None, "marker": None, "absent": None}

    def unreadable():
        raise OSError("registry unreadable")

    monkeypatch.setattr(runtime_router.emit, "load_fleet_repos", unreadable)
    rows = runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))["decisions"]
    assert [row["ticket"] for row in rows] == [None] * 4


def test_routing_keeps_last_good_reading_while_refresh_runs_within_90s_bound(tmp_path, monkeypatch):
    """Defect class: a slow refresh scan blanks Routing to pending while a <=90s reading exists, or serves >90s as fresh."""
    import asyncio
    from threading import Event

    from lu_machinery.api import state_helpers

    fixed_now = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    real_scan = runtime_router.routing_decisions
    active_entered = Event()
    release = Event()
    scan_done = Event()

    def slow_scan(scan_ctx):
        active_entered.set()
        try:
            # Stay blocked until run_case captures the response and signals release in finally;
            # never fall through to publish a scan on timeout.
            if not release.wait(30.0):
                raise RuntimeError("slow_scan release timed out")
            return real_scan(scan_ctx)
        finally:
            scan_done.set()

    async def timeout_after_scan_starts(awaitable, _timeout):
        # Deterministic boundary: wait until slow_scan enters (proving _routing_store_fault finished
        # and store_ok is True) while release stays unset so slow_scan cannot publish before the timeout.
        await asyncio.to_thread(active_entered.wait)
        raise TimeoutError

    def run_case(name: str, age_seconds: int) -> dict:
        nonlocal active_entered, release, scan_done
        cache_invalidate()
        base = tmp_path / name
        _write_record(
            base / "tasks", "good-task",
            _write_task("good-task", started=fixed_now - timedelta(minutes=5)),
            mtime=fixed_now - timedelta(minutes=5),
        )
        ctx = _ctx(base)
        key = f"runtime-routing-decisions{state_helpers.ctx_cache_scope(ctx)}"
        seeded = real_scan(ctx)
        seeded["as_of"] = _iso(fixed_now - timedelta(seconds=age_seconds))
        state_helpers.cache_set(key, seeded)
        with state_helpers._ttl_cache_lock:
            ts, val = state_helpers._ttl_cache[key]
            state_helpers._ttl_cache[key] = (ts - 200.0, val)
        active_entered, release, scan_done = Event(), Event(), Event()
        api = FastAPI()
        api.include_router(runtime_router.router, prefix="/api/runtime")
        api.dependency_overrides[runtime_router.get_ctx] = lambda: ctx
        try:
            with TestClient(api) as client:
                resp = client.get("/api/runtime/routing")
                assert resp.status_code == 200
                return {"recent": resp.json()["recent"], "seeded_as_of": seeded["as_of"]}
        finally:
            release.set()
            if active_entered.is_set():
                assert scan_done.wait(30.0)

    cache_invalidate()
    monkeypatch.setattr(runtime_router, "datetime", _FixedDatetime)
    monkeypatch.setattr(runtime_router, "routing_decisions", slow_scan)
    monkeypatch.setattr(runtime_router.asyncio, "wait_for", timeout_after_scan_starts)
    try:
        fresh = run_case("within-bound", 45)["recent"]
        assert fresh["status"] == "ok"
        assert fresh["total"] == 1
        assert fresh["age_s"] == 45.0

        expired = run_case("past-bound", 105)
        assert expired["recent"]["status"] == "pending"
        assert "counts" not in expired["recent"]
        assert expired["recent"]["as_of"] == expired["seeded_as_of"]
    finally:
        release.set()
        cache_invalidate()


def test_routing_work_description_uses_safe_words_confirmed_projects_or_unavailable(tmp_path, monkeypatch):
    """Defect class: Routing exposes private/hidden project names or omits 'Work description unavailable'."""
    from types import SimpleNamespace

    from lu_machinery.api.config import MonitorProjects
    from lu_machinery.orchestration.fleet_repos import MonitorProject

    repos = {
        "public": SimpleNamespace(slugs=("learn-ukrainian/learn-ukrainian.github.io",), authorized_visibility="public"),
        "hidden-repo": SimpleNamespace(slugs=("example/hidden",), authorized_visibility="public"),
        "private-repo": SimpleNamespace(slugs=("example/private",), authorized_visibility="private"),
    }
    monitor = MonitorProjects(
        named={"public": MonitorProject(key="lu", name="Learn Ukrainian", accent="#e7ac32", sources=("journal",), order=1)},
        hidden=frozenset({"hidden-repo"}),
        hidden_slugs=frozenset({"example/hidden"}),
        active_slugs={"public": "learn-ukrainian/learn-ukrainian.github.io"},
        aggregate_keys={"public": "private-1", "hidden-repo": "private-2", "private-repo": "private-3"},
    )
    monkeypatch.setattr(runtime_router.emit, "load_fleet_repos", lambda: repos)
    monkeypatch.setattr(runtime_router, "monitor_projects", lambda: monitor)

    tasks = tmp_path / "batch_state" / "tasks"
    started = _NOW - timedelta(minutes=5)
    _write_record(tasks, "confirmed", _write_task(
        "confirmed", started=started, repo="public", research_role="author",
        ticket="learn-ukrainian/learn-ukrainian.github.io#42",
    ))
    _write_record(tasks, "hidden-task", _write_task(
        "hidden-task", started=started, repo="hidden-repo", ticket="example/hidden#7",
    ))
    _write_record(tasks, "private-task", _write_task(
        "private-task", started=started, repo="private-repo", ticket="example/private#9",
    ))
    _write_record(tasks, "bare-task", _write_task(
        "bare-task", started=started, mode="read-only",
    ))

    rows = {row["task_id"]: row for row in runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))["decisions"]}
    assert rows["confirmed"]["project_name"] == "Learn Ukrainian"
    assert rows["confirmed"]["work_description"] == "Author (write) on Learn Ukrainian"
    assert rows["hidden-task"]["project_name"] is None
    assert rows["hidden-task"]["ticket"] is None
    assert rows["hidden-task"]["work_description"] == "Work description unavailable"
    assert rows["private-task"]["project_name"] is None
    assert rows["private-task"]["work_description"] == "Work description unavailable"
    assert rows["bare-task"]["work_description"] == "Work description unavailable"


def test_pre_limits_hit_writer_keeps_unreadable_load_verdict(tmp_path):
    """Defect class: pre-#3218 writer records without limits_hit drop the recorded unreadable CPU load verdict.

    Before #3218, AdmissionDecision.to_record() wrote proc_available and nullable
    load_per_cpu without limits_hit. Because unreadable CPU load never blocks a
    writer, an explicit null load_per_cpu with a boolean proc_available proves
    the unreadable-load verdict for deferred, forced and admitted writers on both
    live and snapshot-projected records, while rounded numeric loads, missing
    probes, missing load_per_cpu keys and non-writer records stay conservative.
    """
    from lu_machinery.api import snapshot_collector

    tasks = tmp_path / "batch_state" / "tasks"
    started = _NOW - timedelta(minutes=5)
    unreadable_msg = "host CPU load could not be read, which does not stop a writer"

    def pre_3218(**admission_fields) -> dict:
        return {"admitted": False, "forced": False, "failures": ["live write workers 2/2"], **admission_fields}

    records = {
        "def-no-proc": _write_task(
            "def-no-proc", started=started, status="failed", requested_task_id="def-no-proc-req",
            never_started_reason="admission_capacity",
            admission=pre_3218(proc_available=False, load_per_cpu=None, load_defer=None),
        ),
        "def-proc-null-load": _write_task(
            "def-proc-null-load", started=started, status="failed", requested_task_id="def-proc-null-load-req",
            never_started_reason="admission_capacity",
            admission=pre_3218(proc_available=True, load_per_cpu=None, load_defer=None, meter="codex:a", meter_defer="cap"),
        ),
        "forced-unreadable": _write_task(
            "forced-unreadable", started=started,
            admission=pre_3218(forced=True, proc_available=False, load_per_cpu=None, load_defer=None),
        ),
        "admitted-unreadable": _write_task(
            "admitted-unreadable", started=started,
            admission=pre_3218(admitted=True, failures=[], proc_available=False, load_per_cpu=None, load_defer=None),
        ),
        "def-numeric-load": _write_task(
            "def-numeric-load", started=started, status="failed", requested_task_id="def-numeric-load-req",
            never_started_reason="admission_capacity",
            admission=pre_3218(proc_available=True, load_per_cpu=1.5, load_defer=None),
        ),
        "def-no-probe": _write_task(
            "def-no-probe", started=started, status="failed", requested_task_id="def-no-probe-req",
            never_started_reason="admission_capacity",
            admission=pre_3218(proc_available=None, load_per_cpu=None, load_defer=None),
        ),
        "def-missing-load-key": _write_task(
            "def-missing-load-key", started=started, status="failed", requested_task_id="def-missing-load-key-req",
            never_started_reason="admission_capacity",
            admission=pre_3218(proc_available=True, load_defer=None),
        ),
        "ro-null-no-defer": _write_task(
            "ro-null-no-defer", started=started, mode="read-only",
            admission=pre_3218(admitted=True, failures=[], proc_available=False, load_per_cpu=None, load_defer=None),
        ),
        "ro-load-defer": _write_task(
            "ro-load-defer", started=started, mode="read-only", status="failed", requested_task_id="ro-load-defer-req",
            never_started_reason="admission_capacity",
            admission=pre_3218(proc_available=False, load_per_cpu=None, load_defer="unavailable"),
        ),
    }

    for name, rec in records.items():
        _write_record(tasks, name, rec)

    live_rows = {row["task_id"]: row for row in runtime_router.routing_decisions(_ctx(tmp_path / "batch_state"))["decisions"]}

    # Snapshot projection must keep the exact same admission verdicts.
    projected_tasks = tmp_path / "projected_state" / "tasks"
    for name, rec in records.items():
        _write_record(projected_tasks, name, snapshot_collector._project_task(rec))
    projected_rows = {
        row["task_id"]: row for row in runtime_router.routing_decisions(_ctx(tmp_path / "projected_state"))["decisions"]
    }
    assert live_rows == projected_rows

    assert live_rows["def-no-proc-req"]["admission"] == {
        "state": "deferred",
        "reason": f"admission deferred it: another admission check ({unreadable_msg})",
    }
    assert live_rows["def-proc-null-load-req"]["admission"] == {
        "state": "deferred",
        "reason": f"admission deferred it: Codex a: the pool's write-worker cap was reached ({unreadable_msg})",
    }
    assert live_rows["forced-unreadable"]["admission"] == {
        "state": "forced",
        "reason": f"started by an admission override: another admission check ({unreadable_msg})",
    }
    assert live_rows["admitted-unreadable"]["admission"] == {
        "state": "admitted",
        "reason": unreadable_msg,
    }
    # Controls: rounded numeric load without limits_hit, unprobed host, omitted load_per_cpu key, and read-only.
    assert live_rows["def-numeric-load-req"]["admission"] == {
        "state": "deferred",
        "reason": "admission deferred it: another admission check",
    }
    assert live_rows["def-no-probe-req"]["admission"] == {
        "state": "deferred",
        "reason": "admission deferred it: another admission check",
    }
    assert live_rows["def-missing-load-key-req"]["admission"] == {
        "state": "deferred",
        "reason": "admission deferred it: another admission check",
    }
    assert live_rows["ro-null-no-defer"]["admission"] == {"state": "admitted", "reason": None}
    assert live_rows["ro-load-defer-req"]["admission"] == {
        "state": "deferred",
        "reason": "admission deferred it: host CPU load could not be read",
    }

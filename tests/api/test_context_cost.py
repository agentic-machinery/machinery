"""Regression coverage for Monitor context construction and shutdown costs."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import main as api_main
from lu_machinery.api import work_router
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.state_helpers import ctx_scoped_ttl_key


def test_monitor_roots_rejects_project_root_symlink_loop(tmp_path: Path) -> None:
    """Direct MonitorRoots construction must reject a looping project root."""
    roots = fixture_context(tmp_path).roots
    loop = tmp_path / "loop"
    loop.symlink_to(loop.name)

    with pytest.raises(RuntimeError, match="Symlink loop"):
        replace(roots, project_root=loop)


def test_monitor_roots_rejects_tasks_dir_symlink_loop(tmp_path: Path) -> None:
    """A looping tasks directory must fail closed, not resolve silently on Python 3.13+."""
    roots = fixture_context(tmp_path).roots
    batch_state = tmp_path / "looping-batch-state"
    batch_state.mkdir()
    (batch_state / "tasks").symlink_to("tasks")

    with pytest.raises(RuntimeError, match="Symlink loop"):
        replace(roots, batch_state_dir=batch_state)


def test_ttl_key_uses_project_root_canonicalized_at_context_setup(tmp_path: Path) -> None:
    """Resolving the root again makes a live context's cache key change when its alias disappears."""
    project = tmp_path / "project"
    project.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    context = fixture_context(tmp_path).with_roots(project_root=alias)
    alias.unlink()

    assert ctx_scoped_ttl_key(context, "panel", 1) == f"{project}:panel:1"


def test_lifespan_closes_context_resources_for_repeated_apps(monkeypatch, tmp_path: Path) -> None:
    for name in ("preload_all", "install_signal_logging", "seed_manifest_inventory"):
        monkeypatch.setattr(api_main, name, Mock())
    monkeypatch.setattr(api_main.isa, "schedule_refresh", Mock())
    # CF finding (PR #7571): a bare Mock left _WORKER_LOOP unexercised across
    # repeated lifecycles. Start the real worker loop (without queueing a
    # build) so each lifespan exit must actually drain and stop it.
    monkeypatch.setattr(
        api_main,
        "warm_projection_cache",
        lambda *_a, **_k: work_router._ensure_worker_loop(),
    )
    monkeypatch.setattr(api_main, "start_periodic_refresh", Mock())
    monkeypatch.setattr(api_main, "stop_periodic_refresh", Mock())

    resources: list[AsyncMock] = []
    for index in range(2):
        context = fixture_context(tmp_path / f"app-{index}")
        resource = AsyncMock()
        context.runtime.register_resource(resource)
        resources.append(resource)
        app = api_main.create_app(context)
        with TestClient(app):
            pass

    for resource in resources:
        resource.close.assert_awaited_once_with()


def test_lifespan_drains_projection_work_and_stops_worker_thread(monkeypatch, tmp_path: Path) -> None:
    work_router.shutdown_worker_loop()
    context = fixture_context(tmp_path)

    async def completed_build(*_args, **_kwargs):
        return {"items": []}

    monkeypatch.setattr(work_router, "_run_build_job", completed_build)
    handle = work_router._ensure_in_flight("ctx-cost-test", {}, context)

    start = time.monotonic()
    asyncio.run(work_router.drain_context_background_work(context, timeout_s=5.0))
    elapsed = time.monotonic() - start

    assert handle.done()
    # CF finding (PR #7571): the generous timeout_s previously absorbed a
    # shutdown hang. With completed in-flight work, drain must be fast.
    assert elapsed < 1.0, f"drain took {elapsed:.2f}s — shutdown stall regressed"
    assert not any(
        thread.name == "work-proj-loop" and thread.is_alive()
        for thread in threading.enumerate()
    )

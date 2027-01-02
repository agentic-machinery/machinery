"""#7494: /api/orient threads the app's own context — no production bleed."""

from __future__ import annotations

import asyncio
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import lu_machinery.api.main as api_main
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import OrientSection, ProductContribution
from lu_machinery.api.repository_authority import RepositoryAuthorityError
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.guardrails import worktree_containment


def _local_client(app) -> TestClient:
    """A client the shared local guard accepts, which ``?fresh=true`` requires: loopback peer and Host."""
    return TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))



def _product(collector, *, ttl=0.0):
    return ProductContribution(orient_sections=lambda: {
        "pipeline": OrientSection(collector, {"summary": {}}, True, ttl, "test-product", after="idle_prs"),
    })


def _join_refresh(ctx):
    thread = api_main._orient_state(ctx).refresh_threads.get("pipeline")
    if thread is not None:
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_fixture_app_orient_git_is_not_production(tmp_path: Path) -> None:
    """A create_app() instance must report ITS root's git state (here: a
    non-repo tmp dir → error/degraded), never the production checkout's."""
    app = api_main.create_app(fixture_context(tmp_path))
    data = _local_client(app).get("/api/orient?sections=git&fresh=true").json()
    git = data.get("git") or {}
    production_head = None
    try:
        import subprocess

        production_head = subprocess.run(
            ["git", "rev-parse", "--short=9", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except Exception:
        pass
    if production_head:
        assert git.get("head") != production_head


def test_fresh_orient_timeout_reports_unknown_delegate(monkeypatch, tmp_path):
    """A timed-out delegate scan must not report a measured zero."""
    entered, release = threading.Event(), threading.Event()

    def collect(_ctx):
        entered.set()
        assert release.wait(5)
        return {"active_count": 2, "recent": []}

    monkeypatch.setattr(api_main, "_collect_delegate_orient_data", collect)
    ctx = fixture_context(tmp_path)
    client = _local_client(api_main.create_app(ctx, product=ProductContribution()))
    try:
        response = client.get("/api/orient?sections=delegate&fresh=true")
        assert response.status_code == 200
        assert entered.wait(5)
        data = response.json()
        assert data["meta"]["delegate"]["error"] == "section_timeout_0.4s"
        assert data["delegate"] is None
    finally:
        release.set()
        api_main.reset_detached_orient_state_for_tests(ctx)


def test_orient_collectors_outliving_a_request_cannot_take_another_contexts_slots(monkeypatch, tmp_path):
    """Both permits in one context may stay busy after a timeout. A new context still collects."""
    delegate_entered, capacity_entered, release = (threading.Event() for _ in range(3))
    ctx = fixture_context(tmp_path)

    def collect_delegate(context):
        if context is ctx:
            delegate_entered.set()
            assert release.wait(5)
            raise RuntimeError("delegate scan failed")
        return {"active_count": 2, "recent": []}

    def collect_capacity(_ctx):
        capacity_entered.set()
        assert release.wait(5)
        return {"lanes": {}, "primary_recommendation": None}

    monkeypatch.setattr(api_main, "_collect_delegate_orient_data", collect_delegate)
    monkeypatch.setattr(api_main, "_collect_capacity_orient_data", collect_capacity)
    first = _local_client(api_main.create_app(ctx, product=ProductContribution()))
    second_ctx = ctx.with_roots(batch_state_dir=tmp_path / "other-batch-state")
    second = _local_client(api_main.create_app(second_ctx, product=ProductContribution()))
    try:
        saturated = first.get("/api/orient?sections=delegate,capacity&fresh=true").json()
        assert delegate_entered.wait(5)
        assert capacity_entered.wait(5)
        for key in ("delegate", "capacity"):
            assert saturated["meta"][key]["error"] == "section_timeout_0.4s"
        first.close()

        measured = second.get("/api/orient?sections=delegate&fresh=true").json()
        assert measured["delegate"] == {"active_count": 2, "recent": []}
        assert "error" not in measured["meta"]["delegate"]

        release.set()
        api_main.reset_detached_orient_state_for_tests(ctx)
        first = _local_client(api_main.create_app(ctx, product=ProductContribution()))
        recovered = first.get("/api/orient?sections=delegate,capacity&fresh=true").json()
        assert recovered["delegate"] is None
        assert recovered["meta"]["delegate"]["error"] == "delegate scan failed"
        assert recovered["capacity"] == {"lanes": {}, "primary_recommendation": None}
    finally:
        release.set()
        api_main.reset_detached_orient_state_for_tests(ctx)
        api_main.reset_detached_orient_state_for_tests(second_ctx)


def test_orient_omits_retired_rollovers_section_and_rejects_it_as_unknown(tmp_path):
    """Defect class: /api/orient still serves the retired rollovers section, accepts ?sections=rollovers,
    or fails to compose a product section anchored after rollovers."""
    product = ProductContribution(
        orient_sections=lambda: {
            "wiki": OrientSection(lambda _ctx: {"by_track": {}}, {"by_track": {}}, False, 60.0, "fs", after="rollovers"),
            "governance": OrientSection(
                lambda _ctx: {"decisions_total": 0}, {"decisions_total": 0}, False, 60.0, "fs", after="wiki", lean=True,
            ),
        },
    )
    ctx = fixture_context(tmp_path)
    client = _local_client(api_main.create_app(ctx, product=product))
    try:
        full = client.get("/api/orient")
        assert full.status_code == 200
        full_body = full.json()
        assert "rollovers" not in full_body
        assert "rollovers" not in full_body["meta"]
        assert full_body["wiki"] == {"by_track": {}}
        assert full_body["governance"] == {"decisions_total": 0}
        keys = list(full_body)
        assert keys.index("capacity") < keys.index("wiki") < keys.index("governance") < keys.index("health")

        lean = client.get("/api/orient?lean=true")
        assert lean.status_code == 200
        lean_body = lean.json()
        assert "rollovers" not in lean_body
        assert "rollovers" not in lean_body["meta"]
        assert lean_body["governance"] == {"decisions_total": 0}

        unknown_rollovers = client.get("/api/orient?sections=rollovers")
        unknown_other = client.get("/api/orient?sections=no_such_section")
        assert unknown_rollovers.status_code == unknown_other.status_code == 400
        assert unknown_rollovers.json()["error"] == unknown_other.json()["error"]
        assert unknown_rollovers.json()["detail"].replace("rollovers", "no_such_section") == (
            unknown_other.json()["detail"]
        )
    finally:
        api_main.reset_detached_orient_state_for_tests(ctx)


def test_no_router_owns_a_private_resolve_context_copy() -> None:
    """#7496: byte-identical per-router _resolve_context copies are gone."""
    import importlib
    import pkgutil

    import lu_machinery.api as api_pkg

    offenders: list[str] = []
    for mod in pkgutil.iter_modules(api_pkg.__path__, api_pkg.__name__ + "."):
        if mod.name.endswith(".monitor_context"):
            continue
        try:
            module = importlib.import_module(mod.name)
        except Exception:
            continue
        if hasattr(module, "_resolve_context"):
            offenders.append(mod.name)
    assert offenders == []


def test_blocked_async_product_refresh_returns_without_waiting_and_is_single_flight(monkeypatch, tmp_path):
    """A blocked async product scan must not hold an orient request or spawn duplicate scans."""
    entered, release = threading.Event(), threading.Event()
    calls = []
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(api_main, "DETACHED_ORIENT_INLINE_WAIT_S", 0.0)

    async def collect(context):
        calls.append(context)
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return {"summary": {"total": 123}}

    client = _local_client(api_main.create_app(ctx, product=_product(collect)))
    try:
        cold = client.get("/api/orient?sections=pipeline").json()
        assert entered.wait(5)
        assert cold["pipeline"] is None
        assert cold["meta"]["pipeline"]["error"] == "refreshing"
        assert cold["meta"]["pipeline"]["refreshing"] is True
        again = client.get("/api/orient?sections=pipeline").json()
        assert again["pipeline"] is None
        assert again["meta"]["pipeline"]["error"] == "refreshing"
        assert calls == [ctx]
    finally:
        release.set()
        _join_refresh(ctx)


def test_product_zero_ttl_refreshes_without_a_second_cache_and_isolates_roots(tmp_path):
    """A product's downstream cache must not gain an extra TTL or cross-context values."""
    from lu_machinery.api.state_helpers import cache_get_stored

    calls = {}
    release = threading.Event()

    async def collect(context):
        root = context.roots.project_root.name
        calls[root] = calls.get(root, 0) + 1
        mine = calls[root]
        if mine > 1:
            assert await asyncio.to_thread(release.wait, 5)
        return {"summary": {"root": root, "revision": mine}}

    first, second = fixture_context(tmp_path / "first"), fixture_context(tmp_path / "second")
    a = _local_client(api_main.create_app(first, product=_product(collect)))
    b = _local_client(api_main.create_app(second, product=_product(collect)))
    try:
        cold = a.get("/api/orient?sections=pipeline").json()
        assert cold["pipeline"]["summary"] == {"root": "first", "revision": 1}
        assert cold["meta"]["pipeline"]["stale"] is False
        # A zero TTL gives the stored value no freshness window: the next read
        # gets it labelled stale with its own generated_at, and refreshes it.
        data = a.get("/api/orient?sections=pipeline").json()
        assert data["pipeline"]["summary"] == {"root": "first", "revision": 1}
        assert data["meta"]["pipeline"]["stale_after_s"] == 0
        assert data["meta"]["pipeline"]["source"] == "test-product"
        assert data["meta"]["pipeline"]["stale"] is True
        assert data["meta"]["pipeline"]["generated_at"] == cold["meta"]["pipeline"]["generated_at"]
        assert data["meta"]["pipeline"]["refreshing"] is True
        release.set()
        _join_refresh(first)
        release.clear()
        assert a.get("/api/orient?sections=pipeline").json()["pipeline"]["summary"] == {
            "root": "first", "revision": 2,
        }
        assert cache_get_stored(f"orient_pipeline{api_main._ctx_cache_scope(first)}") is None
        assert b.get("/api/orient?sections=pipeline").json()["pipeline"]["summary"] == {
            "root": "second", "revision": 1,
        }
    finally:
        release.set()
        _join_refresh(first)
        _join_refresh(second)


def test_expired_product_snapshot_is_stale_during_refresh_however_old(monkeypatch, tmp_path):
    """Expiry must refresh real data, never label an old value as fresh, and never drop it for an empty fallback."""
    from lu_machinery.api import state_helpers as cache

    now = [0.0]
    monkeypatch.setattr(cache, "_ttl_clock", lambda: now[0])
    monkeypatch.setattr(api_main, "_orient_clock", lambda: now[0])
    entered, release = threading.Event(), threading.Event()
    ctx = fixture_context(tmp_path)
    revision = [1]

    async def collect(context):
        if revision[0] > 1:
            entered.set()
            assert await asyncio.to_thread(release.wait, 5)
        return {"summary": {"revision": revision[0]}}

    client = _local_client(api_main.create_app(ctx, product=_product(collect, ttl=10.0)))
    try:
        original = client.get("/api/orient?sections=pipeline").json()
        assert original["pipeline"]["summary"] == {"revision": 1}
        assert client.get("/api/orient?sections=pipeline").json()["meta"]["pipeline"]["cache"] == "hit"
        now[0] = 11
        revision[0] = 2
        monkeypatch.setattr(api_main, "DETACHED_ORIENT_INLINE_WAIT_S", 0.0)
        stale = client.get("/api/orient?sections=pipeline").json()
        assert entered.wait(5)
        assert stale["pipeline"]["summary"] == {"revision": 1}
        assert stale["meta"]["pipeline"]["stale"] is True
        assert stale["meta"]["pipeline"]["generated_at"] == original["meta"]["pipeline"]["generated_at"]
        release.set()
        _join_refresh(ctx)
        refreshed = client.get("/api/orient?sections=pipeline").json()
        assert refreshed["pipeline"]["summary"] == {"revision": 2}

        # Minutes later, past every TTL: a sparse reader still gets the last
        # value with its own generated_at, labelled stale, not an empty fallback.
        now[0] = 1000
        release.clear()
        entered.clear()
        expired = client.get("/api/orient?sections=pipeline").json()
        assert entered.wait(5)
        assert expired["pipeline"] == {"summary": {"revision": 2}}
        assert expired["meta"]["pipeline"]["stale"] is True
        assert expired["meta"]["pipeline"]["refreshing"] is True
        assert expired["meta"]["pipeline"]["generated_at"] == refreshed["meta"]["pipeline"]["generated_at"]
    finally:
        release.set()
        _join_refresh(ctx)


@pytest.mark.parametrize("separator", ["\r\n", "\u2028"])
def test_session_hint_stops_before_reading_large_body(monkeypatch, tmp_path, separator):
    note = tmp_path / "note.md"
    note.write_bytes((" \t\r\n\u0085  Synthetic heading  " + separator).encode() + b"body " * (1 << 19))
    bytes_read = []
    open_path = Path.open

    @contextmanager
    def track_read(path, *args, **kwargs):
        with open_path(path, *args, **kwargs) as handle:
            yield handle
            bytes_read.append(handle.buffer.raw.tell())

    monkeypatch.setattr(Path, "open", track_read)

    assert api_main._first_non_empty_line(note) == "Synthetic heading"
    assert 0 < sum(bytes_read) < note.stat().st_size // 8


def test_session_hints_use_the_isolated_project_and_newest_ten_names(monkeypatch, tmp_path):
    project = tmp_path / "project"
    notes = project / "docs" / "session-state"
    notes.mkdir(parents=True)
    for day in range(1, 10):
        (notes / f"day-{day:02d}.md").write_bytes(f"  Heading {day}  ".encode())
    (notes / "day-10.md").touch()
    (notes / "day-11.md").symlink_to("missing.md")
    unreadable = notes / "day-12.md"
    unreadable.touch()
    (notes / "day-13.txt").touch()
    open_path = Path.open

    def deny_read(path, *args, **kwargs):
        if path == unreadable:
            raise PermissionError
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_read)

    app = api_main.create_app(fixture_context(project), product=ProductContribution(), disable_background_loops=True)
    with _local_client(app) as client:
        response = client.get("/api/orient?sections=session_hints&fresh=true")
    assert response.status_code == 200
    assert response.json()["session_hints"] == [
        {"file": f"docs/session-state/day-{day:02d}.md", "first_line": first_line}
        for day, first_line in [
            (12, ""), (11, ""), (10, ""),
            (9, "Heading 9"), (8, "Heading 8"), (7, "Heading 7"), (6, "Heading 6"),
            (5, "Heading 5"), (4, "Heading 4"), (3, "Heading 3"),
        ]
    ]

    empty_app = api_main.create_app(
        fixture_context(tmp_path / "empty"), product=ProductContribution(), disable_background_loops=True,
    )
    with _local_client(empty_app) as client:
        response = client.get("/api/orient?sections=session_hints&fresh=true")
    assert response.status_code == 200
    assert response.json()["session_hints"] == []


def test_session_hint_rejects_invalid_utf8_before_heading(tmp_path):
    note = tmp_path / "note.md"
    note.write_bytes(b" \r\n\xff\nSynthetic heading\n")

    with pytest.raises(UnicodeDecodeError):
        api_main._first_non_empty_line(note)


def test_sparse_reader_gets_an_inline_section_at_once_and_fresh_still_collects_it(monkeypatch, tmp_path):
    """Defect class: a reader minutes apart paid an inline collection (or a join) on every read.

    An inline section with a last value is served at once, labelled stale, while
    one worker refreshes it; ``fresh=true`` still waits for a new collection.
    """
    from lu_machinery.api import state_helpers as cache

    now = [0.0]
    monkeypatch.setattr(cache, "_ttl_clock", lambda: now[0])
    monkeypatch.setattr(api_main, "_orient_clock", lambda: now[0])
    # A request that joined the refresh would outlive the blocked collector.
    monkeypatch.setattr(api_main, "DETACHED_ORIENT_INLINE_WAIT_S", 30.0)
    monkeypatch.setattr(api_main, "ORIENT_SECTION_HARD_TIMEOUT_S", 30.0)
    entered, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def collect(context):
        calls.append(threading.current_thread().name)
        if len(calls) == 2:
            entered.set()
            assert release.wait(10)
        return {"revision": len(calls)}

    monkeypatch.setattr(api_main, "_collect_session_hints_orient_data", collect)
    ctx = fixture_context(tmp_path)
    refresh_threads = api_main._orient_state(ctx).refresh_threads
    client = _local_client(api_main.create_app(ctx))
    try:
        first = client.get("/api/orient?sections=session_hints").json()
        assert first["session_hints"] == {"revision": 1}
        assert first["meta"]["session_hints"]["stale"] is False

        now[0] = 1000
        sparse = client.get("/api/orient?sections=session_hints").json()
        assert entered.wait(5)
        assert refresh_threads["session_hints"].is_alive()
        assert sparse["session_hints"] == {"revision": 1}
        assert sparse["meta"]["session_hints"]["stale"] is True
        assert sparse["meta"]["session_hints"]["refreshing"] is True
        assert sparse["meta"]["session_hints"]["generated_at"] == first["meta"]["session_hints"]["generated_at"]
        release.set()
        refresh_threads["session_hints"].join(timeout=5)
        assert client.get("/api/orient?sections=session_hints").json()["session_hints"] == {"revision": 2}

        now[0] = 2000
        fresh = client.get("/api/orient?sections=session_hints&fresh=true").json()
        assert fresh["session_hints"] == {"revision": 3}
        assert fresh["meta"]["session_hints"]["stale"] is False
        assert len(calls) == 3
    finally:
        release.set()
        thread = refresh_threads.get("session_hints")
        if thread is not None:
            thread.join(timeout=5)


def test_a_refresh_that_finishes_after_a_newer_fresh_read_never_replaces_its_value(monkeypatch, tmp_path):
    """Defect class: an older collection that finished last replaced a newer value, so the section went backwards.

    A fresh read collects for itself while an older background refresh is still
    running, and neither waits for nor cancels the other. When the older refresh
    finishes last it publishes nothing, and later reads keep the fresh value.
    A later background failure also cannot mask a fresh measurement.
    """
    from lu_machinery.api import state_helpers as cache

    now = [0.0]
    monkeypatch.setattr(cache, "_ttl_clock", lambda: now[0])
    monkeypatch.setattr(api_main, "_orient_clock", lambda: now[0])
    monkeypatch.setattr(api_main, "DETACHED_ORIENT_INLINE_WAIT_S", 10.0)
    entered, release = threading.Event(), threading.Event()
    fresh_entered, release_fresh = threading.Event(), threading.Event()
    revision = [0]

    async def collect(context):
        revision[0] += 1
        mine = revision[0]
        if mine == 2:
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)
        if mine == 4:
            fresh_entered.set()
            assert await asyncio.to_thread(release_fresh.wait, 10)
        if mine == 5:
            raise RuntimeError("background scan failed")
        return {"summary": {"revision": mine}}

    ctx = fixture_context(tmp_path)
    client = _local_client(api_main.create_app(ctx, product=_product(collect, ttl=10.0)))
    refresh_threads = api_main._orient_state(ctx).refresh_threads
    try:
        assert client.get("/api/orient?sections=pipeline").json()["pipeline"]["summary"] == {"revision": 1}

        now[0] = 11
        stale = client.get("/api/orient?sections=pipeline").json()
        assert entered.wait(5)
        assert stale["pipeline"]["summary"] == {"revision": 1}
        assert stale["meta"]["pipeline"]["stale"] is True

        now[0] = 12
        fresh = client.get("/api/orient?sections=pipeline&fresh=true").json()
        assert fresh["pipeline"]["summary"] == {"revision": 3}
        assert fresh["meta"]["pipeline"]["stale"] is False
        assert refresh_threads["pipeline"].is_alive(), "the fresh read waited for the older refresh"

        release.set()
        _join_refresh(ctx)
        later = client.get("/api/orient?sections=pipeline").json()
        assert later["pipeline"]["summary"] == {"revision": 3}
        assert later["meta"]["pipeline"]["generated_at"] == fresh["meta"]["pipeline"]["generated_at"]

        now[0] = 100
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.get, "/api/orient?sections=pipeline&fresh=true")
            try:
                assert fresh_entered.wait(5)
                now[0] = 101
                stale = client.get("/api/orient?sections=pipeline").json()
                assert stale["pipeline"] == {"summary": {"revision": 3}}
                _join_refresh(ctx)
            finally:
                release_fresh.set()
            fresh = pending.result(timeout=5).json()
        assert fresh["pipeline"] == {"summary": {"revision": 4}}
        assert fresh["meta"]["pipeline"]["error"] == "background scan failed"
    finally:
        release.set()
        _join_refresh(ctx)


def test_orient_lifespan_warms_shared_sections_and_cancels_timer(monkeypatch, tmp_path):
    """A warmer must use this app's collectors and stop when the app shuts down."""
    from unittest.mock import Mock

    entered, cancelled = threading.Event(), threading.Event()
    ctx = fixture_context(tmp_path)
    seen = []

    async def collect(context):
        seen.append(context)
        return {"summary": {"revision": 4}}

    product = _product(collect)
    original_collect = api_main._collect_orient_sections

    async def observe(context, layout, selected, **_options):
        # Use the actual collector path while avoiding unrelated machinery probes.
        result = await original_collect(context, layout, ["pipeline"])
        assert "pipeline" in selected
        entered.set()
        return result

    async def wait_for_cancellation(context, contribution):
        try:
            await original_refresh(context, contribution)
        finally:
            cancelled.set()

    original_refresh = api_main.refresh_orient_periodically
    monkeypatch.setattr(api_main, "_collect_orient_sections", observe)
    monkeypatch.setattr(api_main, "refresh_orient_periodically", wait_for_cancellation)
    for name in ("preload_all", "install_signal_logging", "seed_manifest_inventory",
                 "schedule_state_scan_warmup", "start_periodic_refresh", "stop_periodic_refresh"):
        monkeypatch.setattr(api_main, name, Mock())
    monkeypatch.setattr(api_main.isa, "schedule_refresh", Mock())
    try:
        with _local_client(api_main.create_app(ctx, product=product)) as client:
            assert entered.wait(5)
            assert seen == [ctx]
            data = client.get("/api/orient?sections=pipeline").json()
            assert data["pipeline"]["summary"] == {"revision": 4}
        assert cancelled.is_set()
    finally:
        _join_refresh(ctx)


def test_orient_warmer_skips_sections_without_recent_reads(monkeypatch, tmp_path):
    """Defect class: one orient kept every section it named warm forever, so an unread API ran scans nonstop.

    The warmer refreshes the product scans once at startup and, after that, only
    sections an /api/orient request read within the demand window.
    """
    from lu_machinery.api import state_helpers

    now = [0.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now[0])
    ctx = fixture_context(tmp_path)
    product = _product(lambda context: {"summary": {}})
    warmer: list[list[str]] = []
    updated: asyncio.Condition | None = None

    async def collect(context, layout, selected, **_options):
        task = asyncio.current_task()
        if task is not None and task.get_name() == "warmer":
            if updated is not None:
                async with updated:
                    warmer.append(list(selected))
                    updated.notify_all()
            else:
                warmer.append(list(selected))
        return [({}, {"generated_at": "2026-01-01T00:00:00Z"}) for _ in selected]

    monkeypatch.setattr(api_main, "_collect_orient_sections", collect)
    monkeypatch.setattr(api_main, "ORIENT_REFRESH_INTERVAL_S", 0.01)
    client = _local_client(api_main.create_app(ctx, product=product))

    assert client.get("/api/orient?sections=runtime").status_code == 200

    async def scenario():
        nonlocal updated
        updated = asyncio.Condition()

        async def wait_for(predicate):
            assert updated is not None
            async with updated:
                try:
                    await asyncio.wait_for(updated.wait_for(predicate), timeout=5.0)
                except TimeoutError as exc:
                    raise AssertionError(f"warmer selections: {warmer}") from exc

        task = asyncio.create_task(api_main.refresh_orient_periodically(ctx, product), name="warmer")
        try:
            await wait_for(lambda: len(warmer) >= 3)
            assert sorted(warmer[0]) == ["pipeline", "runtime"]  # startup product warm + the read section
            assert warmer[1] == ["runtime"]  # product scans are not re-warmed unread

            now[0] += state_helpers.DEMAND_WINDOW_S  # nobody orients for a whole window
            await wait_for(lambda: warmer[-1] == [])
            unread = len(warmer)
            await wait_for(lambda: len(warmer) >= unread + 3)
            assert all(selected == [] for selected in warmer[unread:]), "an unread section was refreshed"

            response = await asyncio.to_thread(client.get, "/api/orient?sections=runtime")
            assert response.status_code == 200
            await wait_for(lambda: warmer[-1] == ["runtime"])  # a new read resumes warming
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, env=sanitized_git_env(), timeout=30,
    ).stdout.strip()


def _git_checkout(tmp_path: Path, layout: str) -> tuple[Path, Path]:
    """A throwaway primary (with an owner/name origin) and the live root the orient reads.

    ``bare_primary`` drifts the primary's ``core.bare`` to true; ``linked_worktree``
    does the same and reads a linked worktree of it.
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")
    _git(primary, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
         "commit", "-q", "--allow-empty", "-m", "init")
    _git(primary, "remote", "add", "origin", "https://github.com/example/checkout.git")
    live = primary
    if layout == "linked_worktree":
        live = tmp_path / "linked"
        _git(primary, "worktree", "add", "-q", "-b", "linked", str(live))
    if layout != "work_tree":
        _git(primary, "config", "core.bare", "true")
    return primary, live


@pytest.mark.parametrize("layout", ["work_tree", "bare_primary", "linked_worktree"])
def test_orient_git_read_never_writes_git_configuration(monkeypatch, tmp_path, layout):
    """Defect class: a read of orientation heals a bare-drifted primary, writing Git configuration.

    The heal belongs to the explicit repair tools; the orient read asks the status
    read not to heal, keeps the status read ahead of the authority read, and leaves
    every configuration value as it found it. A bare primary then fails the
    authority read instead of being changed under the request.
    """
    primary, live = _git_checkout(tmp_path, layout)
    config_before = _git(primary, "config", "--local", "--list")
    events: list[str] = []
    real_status = worktree_containment.primary_checkout_dirty_status
    real_authority = api_main.build_repository_authority

    def status(root, **kwargs):
        events.append(f"status heal={kwargs.get('heal')}")
        return real_status(root, **kwargs)

    def authority(**kwargs):
        events.append("authority")
        return real_authority(**kwargs)

    monkeypatch.setattr(worktree_containment, "primary_checkout_dirty_status", status)
    monkeypatch.setattr(api_main, "build_repository_authority", authority)

    if layout == "bare_primary":
        with pytest.raises(RepositoryAuthorityError):
            api_main._collect_git_orient_data(fixture_context(live))
    else:
        data = api_main._collect_git_orient_data(fixture_context(live))
        assert data["branch"] == ("linked" if layout == "linked_worktree" else "main")
        assert data["authority"]["repository"] == "example/checkout"
        assert data["authority"]["primary_checkout"]["dirty_count"] == 0
        # A bare-drifted primary cannot be read without a heal, so its state is unknown, never clean.
        expected_dirty = None if layout == "linked_worktree" else False
        assert data["primary_checkout_dirty"] is expected_dirty
        assert data["primary_checkout"]["dirty_count"] == (None if expected_dirty is None else 0)

    assert events == ["status heal=False", "authority"]
    assert _git(primary, "config", "--local", "--list") == config_before


def test_monitor_reads_report_unknown_on_probe_error_and_never_repair(monkeypatch, tmp_path):
    """Defect class: a Monitor read turns a failed probe into healthy, repairs or creates state, or lets any caller force work.

    Every health canary that cannot run reports ``None`` (unknown); the core.bare
    canary only checks and never asks for a fix; the epics health read does not
    create its store; and each ``?fresh=true`` read refuses a non-local caller
    before it starts any collection.
    """
    from lu_machinery.hygiene import (
        check_core_bare,
        check_node_modules_integrity,
        check_primary_integrity,
        check_self_symlinks,
        check_tmp_usability,
        check_venv_integrity,
        check_worktree_cleanup_integrity,
    )
    from lu_machinery.orchestration import issue_stream_audit

    fixes: list[bool] = []

    def core_bare(_repo, *, fix):
        fixes.append(fix)
        raise OSError("probe failed")

    def broken(*_args, **_kwargs):
        raise OSError("probe failed")

    monkeypatch.setattr(check_core_bare, "check_core_bare", core_bare)
    for module, name in (
        (check_self_symlinks, "check_self_symlinks"),
        (check_primary_integrity, "check_primary_integrity"),
        (check_node_modules_integrity, "check_node_modules_integrity"),
        (check_venv_integrity, "check_venv_integrity"),
        (check_worktree_cleanup_integrity, "check_worktree_cleanup_integrity"),
        (check_tmp_usability, "probe_tmp_usability"),
    ):
        monkeypatch.setattr(module, name, broken)
    monkeypatch.setattr(api_main, "_integrity_verdicts", {})
    monkeypatch.setattr(api_main, "_port_open", lambda *_args: False)
    ctx = fixture_context(tmp_path)

    health = api_main._collect_health_orient_data(ctx)

    unknown = (
        "git_core_bare_ok", "node_modules_symlinks_ok", "primary_integrity_ok", "node_modules_integrity_ok",
        "venv_integrity_ok", "worktree_cleanup_integrity_ok", "tmp_usability_ok",
    )
    assert {key: health[key] for key in unknown} == dict.fromkeys(unknown)
    assert fixes == [False]

    scheduled: list[bool] = []
    monkeypatch.setattr(issue_stream_audit, "schedule_refresh", lambda *, force: scheduled.append(force) or {})
    store_path = ctx.roots.session_streams_db_path
    assert not store_path.exists()
    remote = TestClient(api_main.create_app(ctx, product=ProductContribution()))

    assert remote.get("/api/epics/v1/health").status_code == 503
    assert not store_path.exists()
    for url in (
        "/api/orient?sections=git&fresh=true",
        "/api/epics/graph/v1?fresh=true",
        "/api/issues/streams?fresh=true",
        "/api/occupancy?fresh=true",
    ):
        response = remote.get(url)
        assert response.status_code == 403, url
        assert response.json()["detail"] == "Forbidden", url
    assert scheduled == []

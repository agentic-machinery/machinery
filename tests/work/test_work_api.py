"""API integration tests for the public Work projection."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import lu_machinery.api.work_router as work_router
from lu_machinery.api.state_helpers import cache_invalidate
from lu_machinery.work.normalize import build_projection
from lu_machinery.work.sources_public import SectionResult

pytestmark = pytest.mark.usefixtures("monitor_roots")


class _Lazy:
    """Build the Monitor app on first use, after configured_roots has set the primary."""

    def __init__(self, load):
        self._load = load
        self._value = None

    def _get(self):
        if self._value is None:
            self._value = self._load()
        return self._value

    def __getattr__(self, name):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return getattr(self._get(), name)


def _load_app():
    """Build the app for this product, not the process-global import-time app.

    An earlier file can import ``lu_machinery.api.main`` while its own product
    is configured, which binds ``app`` once and defines no ``__getattr__``.
    The cache key is scoped to the app's project root, so a request on that
    leftover app misses the entry this test just wrote for the current product.
    """
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import production_context

    return create_app(production_context())


app = _Lazy(_load_app)
client = _Lazy(lambda: TestClient(app._get(), raise_server_exceptions=False))
# ``?fresh=true`` needs a caller the shared local guard accepts: loopback peer and Host.
local_client = _Lazy(
    lambda: TestClient(
        app._get(), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000), raise_server_exceptions=False
    )
)
REPO = "learn-ukrainian/learn-ukrainian.github.io"


def _reset_work_state():
    """Settle cache writers before invalidating shared state (#7768)."""
    ctx = app.state.ctx
    for key in list(ctx.stores.work_in_flight):
        work_router.wait_for_in_flight_build(key, ctx=ctx)
    ctx.stores.work_in_flight.clear()
    cache_invalidate("work:v1:projection")
    cache_invalidate("work:v1:delegate-inventory:")


@pytest.fixture(autouse=True)
def _isolate_work_refreshes(monkeypatch, monitor_roots):
    # Depend on monkeypatch so teardown drains while each test's fakes remain
    # installed. The dedicated worker loop survives TestClient requests.
    _reset_work_state()
    yield
    _reset_work_state()


def _sections_with_canary() -> dict[str, SectionResult]:
    return {
        "issues": SectionResult(
            "issues",
            "ok",
            payload=[
                {
                    "number": 5921,
                    "title": "Public issue",
                    "labels": [{"name": "infrastructure"}],
                    "assignees": [{"login": "operator"}],
                    "body": "fx07-private-body-NEVER-PUBLIC-9f3c2a blocked by #1",
                    "createdAt": "2026-08-01T00:00:00Z",
                    "updatedAt": "2026-08-02T00:00:00Z",
                    "url": f"https://github.com/{REPO}/issues/5921",
                    "state": "OPEN",
                }
            ],
            count=1,
        ),
        "prs": SectionResult(
            "prs",
            "ok",
            payload=[
                {
                    "number": 100,
                    "title": "Public PR",
                    "state": "OPEN",
                    "isDraft": False,
                    "reviewDecision": "REVIEW_REQUIRED",
                    "statusCheckRollup": [{"state": "SUCCESS"}],
                    "mergeStateStatus": "BLOCKED",
                    "labels": [],
                    "assignees": [],
                    "url": f"https://github.com/{REPO}/pull/100",
                    "createdAt": "2026-08-01T00:00:00Z",
                    "updatedAt": "2026-08-02T00:00:00Z",
                    "headRefOid": "deadbeef",
                    "headRefName": "feat/work",
                }
            ],
            count=1,
        ),
        "streams": SectionResult(
            "streams",
            "ok",
            payload={
                "generated_at": 1,
                "open_total": 1,
                "orphans": [{"number": 5921, "title": "Public issue"}],
                "multi_homed": [],
                "pending_native_link": [],
                "ok": False,
                # Inject private keys that public streams API must strip — Work must not reintroduce them.
                "effective_membership": {"5921": {"private": True}},
                "open_issue_numbers": [5921],
                "open_issue_titles": {"5921": "Private title should be stripped"},
            },
            count=1,
        ),
        "delegate_active": SectionResult(
            "delegate_active",
            "ok",
            payload={"total": 0, "tasks": []},
            count=0,
        ),
        "delegate_tasks": SectionResult(
            "delegate_tasks",
            "ok",
            payload={
                "total": 1,
                "tasks": [
                    {
                        "task_id": "task-issue-5921",
                        "agent": "grok",
                        "status": "running",
                        "started_at": "2026-08-16T00:00:00Z",
                        "result": "fx07-secret-token-NEVER-PUBLIC-b71e44",
                        "result_file": "/Users/private-opsec/infra-private/secret-runbook.md",
                    }
                ],
            },
            count=1,
        ),
        "fleet_reviews": SectionResult(
            "fleet_reviews",
            "ok",
            payload={
                "total": 1,
                "reviews": [
                    {
                        "review_id": "rev-100",
                        "repository": REPO,
                        "pr_number": 100,
                        "head_sha": "deadbeef",
                        "gate_kind": "code",
                        "state": "pending",
                        "sealed_verdict_available": True,
                        "sealed_verdict_blob": "SHOULD-NOT-APPEAR",
                    }
                ],
            },
            count=1,
        ),
    }


def test_projection_endpoint_with_injected_sources(monkeypatch):
    """A cold board keeps its live issue data if delegate authority expires during validation."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery.work import normalize, sources_public

    cache_invalidate("work:v1:projection")
    sections = _sections_with_canary()
    monkeypatch.setattr(normalize, "collect_public_sections", lambda **kwargs: sections)
    monkeypatch.setattr(normalize, "fetch_issue_states_batched", lambda *args, **kwargs: {})

    response = client.get("/api/work/v1/projection?health=AT_RISK&kind=issue&stream=infra-harness")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["schema_version"] == "work-projection.v1"
    assert data["foundation_status"] == "FOUNDATION_COMPLETE"
    assert data["capabilities"]["mutation"] is False
    assert data["cache_age_s"] == 0.0
    assert data["denominator"]["class4"]["fleet_reviews"] is True
    assert any(s["source_id"] == "private-local-adapter" and s["status"] == "unavailable" for s in data["sources"])
    assert all(item["source_id"] == "public-monitor" for item in data["items"])
    # Filters applied
    assert data.get("filters_applied", {}).get("health") == ["AT_RISK"]

    blob = json.dumps(data)
    assert "fx07-private-body-NEVER-PUBLIC-9f3c2a" not in blob
    assert "fx07-secret-token-NEVER-PUBLIC-b71e44" not in blob
    assert "/Users/private-opsec/" not in blob
    assert "SHOULD-NOT-APPEAR" not in blob
    assert "effective_membership" not in blob
    assert "open_issue_numbers" not in blob
    assert "open_issue_titles" not in blob
    assert "sealed_verdict_blob" not in blob

    sections = _next_sections()
    sections["prs"] = SectionResult("prs", "ok", payload=[])
    now = datetime(2026, 8, 2, tzinfo=UTC)
    observed_at = (now - timedelta(seconds=sources_public.WORK_PROJECTION_FRESHNESS_S - 1)).isoformat()
    for name in ("delegate_active", "delegate_tasks"):
        sections[name].observed_at = observed_at
    monkeypatch.setattr(sources_public, "_utc_now", lambda: now)
    validate = work_router.validate_projection

    def cross_delegate_expiry(payload):
        nonlocal now
        now += timedelta(seconds=2)
        return validate(payload)

    monkeypatch.setattr(work_router, "validate_projection", cross_delegate_expiry)
    response = local_client.get("/api/work/v1/projection?fresh=true&stream=infra-harness")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["cache_age_s"] == 0.0
    assert data["denominator"]["streams_complete"] is True
    assert any(item["work_id"] == _wid(6004) and item["health"] == "OFF_TRACK" for item in data["items"])
    assert data["sources"][0]["sections"]["delegate_tasks"]["reason"] == sources_public.DELEGATE_SNAPSHOT_EXPIRED


def test_projection_overlaps_ledger_scan_with_issues_and_keeps_late_result(monkeypatch):
    """Serial ledger reads blow the budget. A timed-out reader must not free the shared slot."""
    import threading

    from lu_machinery.work import normalize, sources_public

    url = "/api/work/v1/projection?stream=infra-harness"
    key = work_router.projection_cache_key({}, app.state.ctx)
    ledger_started = threading.Event()
    release = threading.Event()
    reads = []
    sections = _next_sections()

    def read_ledgers(repo, **kwargs):
        reads.append((repo, kwargs.get("open_numbers")))
        ledger_started.set()
        assert release.wait(10), "ledger was never released"
        return []

    def github(args, timeout):
        if args[1] == "api":
            return 0, '{"state":"closed"}', ""
        if args[1] == "issue":
            # The issue list cannot settle until the independent read starts.
            if not ledger_started.wait(timeout):
                return 124, "", "serial collection"
            return 0, json.dumps(sections["issues"].payload), ""
        return 0, "[]" if "merged" in args else '[{"number":42,"state":"OPEN"}]', ""

    monkeypatch.setattr(normalize, "load_persisted_lifecycle_ledgers", read_ledgers)
    monkeypatch.setattr(
        normalize,
        "collect_public_sections",
        lambda **kw: sources_public.collect_public_sections(
            **kw,
            gh_runner=github,
            streams_loader=lambda: sections["streams"].payload.copy(),
            delegate_active_loader=lambda repo: {"tasks": []},
            delegate_tasks_loader=lambda repo: {"tasks": []},
            fleet_reviews_loader=lambda *args: {"reviews": []},
        ),
    )
    release.set()
    response = client.get(url)
    assert response.status_code == 200, response.text
    board = response.json()
    assert board["cache_age_s"] == 0
    assert board["sources"][0]["sections"]["issues"]["status"] == "ok"
    assert any(item["work_id"] == _wid(6004) for item in board["items"])
    assert reads == [(REPO, {42})]

    cache_invalidate(work_router.CACHE_KEY)
    ledger_started.clear()
    release.clear()
    try:
        with monkeypatch.context() as caller:
            caller.setattr(work_router, "TIMEOUT_S", 0.01)
            first = client.get(url)
            assert ledger_started.wait(5)
            flight = app.state.ctx.stores.work_in_flight[key]
            second = client.get(url)
            assert app.state.ctx.stores.work_in_flight[key] is flight
            for result in (first, second):
                assert result.status_code == 504
                assert result.json()["detail"]["error"] == "work_projection_timeout"
    finally:
        release.set()
    work_router.wait_for_in_flight_build(key, ctx=app.state.ctx)
    assert client.get(url).json()["generated_at"] == flight.result()["generated_at"]
    assert reads == [(REPO, {42}), (REPO, {42})]


def test_projection_rejects_private_filter_keys(monkeypatch):
    """FX-09: public projection rejects private_endpoint and free-text saved-view keys."""
    cache_invalidate("work:v1:projection")

    def fake_build(**_kwargs):
        return build_projection(_sections_with_canary(), repository_id=REPO)

    monkeypatch.setattr(work_router, "build_public_projection", fake_build)
    bad = client.get("/api/work/v1/projection?q=secret&private_endpoint=http://127.0.0.1:9&stream=infra-harness")
    assert bad.status_code == 400
    assert bad.json()["detail"]["error"] == "invalid_saved_view"


def test_projection_rejects_oversized_repeated_filters(monkeypatch):
    """Endpoint 400 when raw multivalue exceeds the finite per-key domain bound."""
    from lu_machinery.work.schema import FILTER_MAX_RAW_ITEMS

    cache_invalidate("work:v1:projection")

    def fake_build(**_kwargs):
        raise AssertionError("build must not run after oversized filter rejection")

    monkeypatch.setattr(work_router, "build_public_projection", fake_build)
    qs = "&".join(["health=ON_TRACK"] * (FILTER_MAX_RAW_ITEMS["health"] + 1))
    response = client.get(f"/api/work/v1/projection?{qs}&stream=infra-harness")
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["error"] == "invalid_saved_view"
    assert "exceeds max" in detail["message"]

    # Singleton repository_id also 400s on raw repetition.
    dup_repo = client.get(f"/api/work/v1/projection?repository_id={REPO}&repository_id={REPO}&stream=infra-harness")
    assert dup_repo.status_code == 400
    assert dup_repo.json()["detail"]["error"] == "invalid_saved_view"


def test_independent_degradation_when_one_section_fails(monkeypatch):
    """FX-02 adjacent: optional section failure degrades the public envelope, not unavailable."""
    cache_invalidate("work:v1:projection")
    sections = _sections_with_canary()
    sections["fleet_reviews"] = SectionResult("fleet_reviews", "timeout", reason="fleet_reviews_timeout")
    sections["streams"] = SectionResult(
        "streams",
        "stale",
        payload={"stale": True, "orphans": [], "multi_homed": [], "pending_native_link": [], "open_total": 0},
        reason="stale",
    )

    def fake_build(*, filters=None, cache_age_s=0.0, **_kwargs):
        return build_projection(sections, repository_id=REPO, filters=filters, cache_age_s=cache_age_s)

    monkeypatch.setattr(work_router, "build_public_projection", fake_build)
    response = client.get("/api/work/v1/projection?stream=infra-harness")
    assert response.status_code == 200
    data = response.json()
    # Healthy GH issues still present
    assert data["denominator"]["issues_open"] == 1
    assert data["denominator"]["class4"]["fleet_reviews"] is False
    assert any(o["class"] == "fleet_reviews" for o in data["denominator"]["omissions"])
    assert any(o["class"] == "streams" for o in data["denominator"]["omissions"])
    # Source status must be degraded (NOT unavailable) when core enumerations succeed
    public_source = next(s for s in data["sources"] if s["source_id"] == "public-monitor")
    assert public_source["status"] == "degraded"
    assert public_source["sections"]["fleet_reviews"]["status"] == "timeout"
    assert public_source["sections"]["streams"]["status"] == "stale"
    assert public_source["sections"]["issues"]["status"] == "ok"
    assert public_source["sections"]["prs"]["status"] == "ok"


# ---------------------------------------------------------------------------
# GET /api/work/v1/next — stream-scoped pick list (#6880)
# ---------------------------------------------------------------------------

NEXT_STREAMS = ["atlas-practice", "devops", "infra-harness"]


def _wid(number: int) -> str:
    from lu_machinery.work.relations import issue_work_id

    return issue_work_id(REPO, number)


def _next_sections() -> dict[str, SectionResult]:
    """Fixture with in-stream, other-stream, unscoped, epic, and non-actionable rows."""

    def issue(number: int, title: str, *, body: str = "") -> dict:
        return {
            "number": number,
            "title": title,
            "labels": [],
            "assignees": [],
            "body": body,
            "createdAt": "2026-08-01T00:00:00Z",
            "updatedAt": "2026-08-02T00:00:00Z",
            "url": f"https://github.com/{REPO}/issues/{number}",
            "state": "OPEN",
        }

    return {
        "issues": SectionResult(
            "issues",
            "ok",
            payload=[
                issue(6001, "Blocked infra work", body="blocked by #1"),
                issue(6002, "Blocked atlas work", body="blocked by #2"),
                issue(6003, "Orphan issue"),
                issue(6004, "Multi-homed issue"),
                issue(6005, "Healthy homed infra issue"),
                issue(6900, "Infra epic"),
            ],
            count=6,
        ),
        "prs": SectionResult(
            "prs",
            "ok",
            payload=[
                {
                    "number": 100,
                    "title": "Reviewable PR",
                    "state": "OPEN",
                    "isDraft": False,
                    "reviewDecision": "REVIEW_REQUIRED",
                    "statusCheckRollup": [{"state": "SUCCESS"}],
                    "mergeStateStatus": "BLOCKED",
                    "labels": [],
                    "assignees": [],
                    "url": f"https://github.com/{REPO}/pull/100",
                    "createdAt": "2026-08-01T00:00:00Z",
                    "updatedAt": "2026-08-02T00:00:00Z",
                    "headRefOid": "deadbeef",
                    "headRefName": "feat/next",
                }
            ],
            count=1,
        ),
        "streams": SectionResult(
            "streams",
            "ok",
            payload={
                "generated_at": 1,
                "open_total": 6,
                "streams": {
                    "infra-harness": [6900],
                    "atlas-practice": [6901],
                    "devops": [6902],
                },
                "orphans": [{"number": 6003, "title": "Orphan issue"}],
                "multi_homed": [
                    {
                        "number": 6004,
                        "title": "Multi-homed issue",
                        "streams": ["atlas-practice", "infra-harness"],
                    }
                ],
                "pending_native_link": [],
                "open_stream_membership": {
                    "6001": ["infra-harness"],
                    "6002": ["atlas-practice"],
                    "6005": ["infra-harness"],
                },
                "ok": False,
            },
            count=6,
        ),
        "delegate_active": SectionResult("delegate_active", "ok", payload={"total": 0, "tasks": []}, count=0),
        "delegate_tasks": SectionResult("delegate_tasks", "ok", payload={"total": 0, "tasks": []}, count=0),
        "fleet_reviews": SectionResult("fleet_reviews", "ok", payload={"total": 0, "reviews": []}, count=0),
    }


def _warm_next_cache(target_lifecycle_lookup: dict[str | int, str] | None = None) -> dict:
    """Build the fixture projection and install it as the unfiltered warm cache."""
    from lu_machinery.api.state_helpers import cache_set
    from lu_machinery.api.work_router import projection_cache_key

    cache_invalidate("work:v1:projection")
    payload = build_projection(
        _next_sections(),
        repository_id=REPO,
        target_lifecycle_lookup=target_lifecycle_lookup if target_lifecycle_lookup is not None else {},
    )
    cache_set(projection_cache_key({}), payload)
    return payload


def _patch_known_streams(monkeypatch):
    monkeypatch.setattr(work_router, "_known_streams", lambda *_a, **_k: list(NEXT_STREAMS))


def test_lane_reader_avoids_copying_unrelated_rows_but_preserves_global_ranks(monkeypatch):
    """Concurrent lane readers must not each copy every historical row or re-rank the subset."""
    from copy import deepcopy

    _patch_known_streams(monkeypatch)
    board = _warm_next_cache()
    before = deepcopy(board)
    copied = []
    qualify = work_router.qualify_pr_snapshot_age

    def observe(payload):
        copied.append([item["work_id"] for item in payload["items"]])
        return qualify(payload)

    monkeypatch.setattr(work_router, "qualify_pr_snapshot_age", observe)
    response = client.get("/api/work/v1/projection?stream=atlas-practice")
    assert response.status_code == 200
    data = response.json()
    ranks = {row["work_id"]: row["attention_rank"] for row in before["attention"]}
    assert len(copied) == 1
    assert set(copied[0]) == {_wid(6002), _wid(6004)}
    assert {row["work_id"] for row in data["items"]} == set(copied[0])
    assert all(row["attention_rank"] == ranks[row["work_id"]] for row in data["attention"])
    assert data["denominator"]["omissions"][-1]["reason"] == "pr_stream_unassigned"
    assert board == before


def test_next_stream_scoped_queue_and_digest(monkeypatch):
    """Pick list is in-stream only; everything else is digest counts (#6880 point 1/2/6)."""
    _patch_known_streams(monkeypatch)
    _warm_next_cache()

    response = client.get("/api/work/v1/next?stream=infra-harness")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["stream"] == "infra-harness"
    assert data["capabilities"]["mutation"] is False

    queue_ids = [row["work_id"] for row in data["queue"]]
    # In-stream actionable only: the multi-homed OFF_TRACK row ranks first,
    # then the blocked homed infra issue.
    assert queue_ids == [_wid(6004), _wid(6001)]
    for row in data["queue"]:
        assert row["url"], row
        assert row["safe_next_action"]["code"] not in {"NONE", "OPEN_GITHUB", "INSPECT_UNKNOWN"}
    # Never other-stream, unscoped, non-actionable, or epic rows.
    remote_ids = {row["remote_id"] for row in data["queue"]}
    assert remote_ids.isdisjoint({"6002", "6003", "6005", "6900", "100"})

    digest = data["digest"]
    # atlas-practice: blocked atlas issue + the multi-homed row; devops: zero.
    assert digest["other_streams"]["actionable_counts_by_stream"] == {
        "atlas-practice": 2,
        "devops": 0,
    }
    # Orphan issue + PR have no stream membership: counted, never picked.
    assert digest["unscoped_actionable_count"] == 2
    blockers = digest["other_streams"]["top_blockers"]
    assert len(blockers) == 1
    assert blockers[0]["work_id"] == _wid(6004)
    assert blockers[0]["health"] == "OFF_TRACK"
    assert blockers[0]["action_code"] == "RESOLVE_MULTI_HOME"


def test_closed_blockers_do_not_remain_live():
    """Closed targets clear blocker flags while preserving relationship evidence."""
    projection = build_projection(
        _next_sections(),
        repository_id=REPO,
        target_lifecycle_lookup={1: "closed", 2: "closed"},
    )
    issues = {item["remote_id"]: item for item in projection["items"] if item["resource_kind"] == "issue"}

    assert issues["6001"]["flags"]["has_blocker"] is False
    assert issues["6002"]["flags"]["has_blocker"] is False
    assert any(rel["type"] == "blocked_by" for rel in issues["6001"]["relationships"])


def test_pr_snapshot_http_cold_refresh_and_warm_stale(monkeypatch):
    """HTTP callers cannot join a slow refresh or re-age its PR evidence."""
    import threading
    import time
    from datetime import timedelta

    from lu_machinery import github_rest_cache
    from lu_machinery.work import normalize, sources_public

    started = threading.Event()
    release = threading.Event()
    snapshot = sources_public._PRSnapshot(REPO, 1000)
    rows = [
        {"number": number, "statusCheckRollup": [{"name": "CI Gate", "conclusion": "SUCCESS"}]}
        for number in range(1, 41)
    ]

    def slow_prs(*args, **kwargs):
        started.set()
        assert release.wait(timeout=10)
        return rows

    monkeypatch.setattr(github_rest_cache, "list_open_prs", slow_prs)
    monkeypatch.setattr(sources_public, "_pr_snapshot", lambda *_args: snapshot)

    def build(**kwargs):
        sections = _qualify_sections(prs=sources_public.fetch_open_prs())
        return build_projection(sections, lifecycle_ledgers=[])

    monkeypatch.setattr(work_router, "build_public_projection", build)
    _patch_known_streams(monkeypatch)
    try:
        before = time.perf_counter()
        response = local_client.get("/api/work/v1/projection?fresh=true&stream=infra-harness")
        assert time.perf_counter() - before < work_router.TIMEOUT_S
        assert response.status_code == 200
        cold = response.json()
        assert cold["sources"][0]["sections"]["prs"]["status"] == "unavailable"
        assert any(o["reason"] == "gh_pr_snapshot_missing" for o in cold["denominator"]["omissions"])
        assert started.wait(timeout=2)
    finally:
        release.set()
        snapshot._thread.join(timeout=10)
        assert not snapshot._thread.is_alive()

    warm = local_client.get("/api/work/v1/projection?fresh=true&stream=infra-harness")
    assert warm.status_code == 200
    assert warm.json()["denominator"]["prs_open"] == 40
    from lu_machinery.api.state_helpers import cache_get_with_age

    warm_cached, _age = cache_get_with_age(work_router.projection_cache_key({}), float("inf"))
    assert {i["safe_next_action"]["code"] for i in warm_cached["items"]} == {"REQUEST_CF_REVIEW"}
    observed = sources_public.datetime.fromisoformat(warm.json()["sources"][0]["sections"]["prs"]["observed_at"])

    class Clock:
        @staticmethod
        def now(tz):
            return observed + timedelta(seconds=31)

        fromisoformat = staticmethod(sources_public.datetime.fromisoformat)

    monkeypatch.setattr(normalize, "datetime", Clock)
    # Keep refresh pending while inspecting the independently aged warm cache.
    monkeypatch.setattr(work_router, "_get_or_create_build_task", lambda *a, **kw: None)
    stale = client.get("/api/work/v1/projection?stream=infra-harness")
    assert stale.status_code == 200
    assert stale.json()["cache_age_s"] < work_router.CACHE_TTL_S
    assert stale.json()["sources"][0]["sections"]["prs"]["age_s"] == 31
    # PRs have no lane membership, so the lane body does not carry them.
    # The route still qualifies the cached copy before that filter.
    qualified = normalize.qualify_pr_snapshot_age(warm_cached)
    assert all(i["health"] == "UNKNOWN" for i in qualified["items"])
    assert all(i["projections"]["verification"]["ci_state"] == "unknown" for i in qualified["items"])
    nxt = client.get("/api/work/v1/next?stream=infra-harness")
    assert nxt.status_code == 200
    assert nxt.json()["queue"] == []
    assert nxt.json()["sources"][0]["sections"]["prs"]["status"] == "stale"


def test_next_cold_cache_503_never_builds(monkeypatch):
    """Cold cache → 503 building + retry_after_s; /next never triggers a build."""
    _patch_known_streams(monkeypatch)
    cache_invalidate("work:v1:projection")

    def forbidden_build(**_kwargs):
        raise AssertionError("/next must never build the projection")

    monkeypatch.setattr(work_router, "build_public_projection", forbidden_build)
    scheduled: list[str] = []
    monkeypatch.setattr(
        work_router,
        "_get_or_create_build_task",
        lambda key, filters, ctx=None: scheduled.append(key),
    )
    response = client.get("/api/work/v1/next?stream=infra-harness")
    assert response.status_code == 503, response.text
    # Wire body is the documented inner object (no FastAPI detail wrapper).
    body = response.json()
    assert body["error"] == "building"
    assert body["retry_after_s"] > 0
    assert "detail" not in body
    assert response.headers.get("retry-after") == "3"
    assert scheduled == []
    assert app.state.ctx.stores.work_in_flight == {}


def test_next_stale_cache_served_with_background_refresh(monkeypatch):
    """An expired delegate observation must leave the actionable issue queue intact."""
    import time
    from datetime import UTC, datetime, timedelta

    from lu_machinery.api.state_helpers import _ttl_cache
    from lu_machinery.api.work_router import projection_cache_key
    from lu_machinery.work import sources_public

    _patch_known_streams(monkeypatch)
    payload = _warm_next_cache()
    now = datetime(2026, 8, 2, tzinfo=UTC)
    observed_at = (now - timedelta(seconds=sources_public.WORK_PROJECTION_FRESHNESS_S + 1)).isoformat()
    monkeypatch.setattr(sources_public, "_utc_now", lambda: now)
    for name in ("delegate_active", "delegate_tasks"):
        payload["sources"][0]["sections"][name]["observed_at"] = observed_at
    key = projection_cache_key({})
    _ttl_cache[key] = (time.monotonic() - 1.0, payload)

    called = []

    def fake_build(*, filters=None, cache_age_s=0.0, **_kwargs):
        called.append(True)
        return build_projection(_next_sections(), repository_id=REPO, filters=filters, cache_age_s=cache_age_s)

    monkeypatch.setattr(work_router, "build_public_projection", fake_build)
    response = client.get("/api/work/v1/next?stream=infra-harness")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["cache_age_s"] < 30.0
    assert [r["work_id"] for r in data["queue"]] == [_wid(6004), _wid(6001)]
    assert data["denominator"]["streams_complete"] is True
    expired = [row["class"] for row in data["denominator"]["omissions"]
               if row["reason"] == sources_public.DELEGATE_SNAPSHOT_EXPIRED]
    assert sorted(expired) == ["delegate_active", "delegate_tasks"]
    # The shared single-flight refresh was scheduled (it may or may not have
    # completed and popped itself by the time the response returns).
    assert called or key in app.state.ctx.stores.work_in_flight


def test_next_max_stale_503_when_refresh_never_finishes(monkeypatch):
    """Cache older than NEXT_MAX_STALE_S fails closed with 503 stale (#6890 #3)."""
    import time

    from lu_machinery.api.state_helpers import _ttl_cache
    from lu_machinery.api.work_router import projection_cache_key

    _patch_known_streams(monkeypatch)
    payload = _warm_next_cache()
    key = projection_cache_key({})
    age = work_router.NEXT_MAX_STALE_S + 15.0

    scheduled: list[str] = []
    monkeypatch.setattr(
        work_router,
        "_get_or_create_build_task",
        lambda k, filters, ctx=None: scheduled.append(k),
    )
    _ttl_cache[key] = (time.monotonic() - age, payload)
    response = client.get("/api/work/v1/next?stream=infra-harness")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["error"] == "stale"
    assert body["max_stale_s"] == work_router.NEXT_MAX_STALE_S
    assert body["cache_age_s"] >= work_router.NEXT_MAX_STALE_S
    assert body["retry_after_s"] > 0
    assert "detail" not in body
    assert response.headers.get("retry-after") == "3"
    assert scheduled == [key]


@pytest.mark.parametrize("drain_before_reset", [False, True])
def test_next_refresh_completion_after_registry_clear(monkeypatch, drain_before_reset):
    """A cleared slot still writes; draining before reset protects the next case."""
    import threading
    import time

    from lu_machinery.api.state_helpers import _ttl_cache

    _patch_known_streams(monkeypatch)
    payload = _warm_next_cache()
    key = work_router.projection_cache_key({})
    started = threading.Event()
    release = threading.Event()

    def blocked_build(**_kwargs):
        started.set()
        assert release.wait(timeout=5.0), "test did not release the refresh"
        return build_projection(_next_sections(), repository_id=REPO)

    monkeypatch.setattr(work_router, "build_public_projection", blocked_build)
    _ttl_cache[key] = (time.monotonic() - 45.0, payload)
    handle = None
    try:
        first = client.get("/api/work/v1/next?stream=infra-harness")
        assert first.status_code == 200, first.text
        assert started.wait(timeout=5.0), "refresh did not start"
        handle = app.state.ctx.stores.work_in_flight[key]
        assert not handle.done()

        if drain_before_reset:
            wait_for_build = work_router.wait_for_in_flight_build

            def release_then_wait(*args, **kwargs):
                # Only the drain may release this job. Removing the drain
                # must fail even if the worker happens to run immediately.
                release.set()
                return wait_for_build(*args, **kwargs)

            with monkeypatch.context() as drain_patch:
                drain_patch.setattr(work_router, "wait_for_in_flight_build", release_then_wait)
                _reset_work_state()
            assert handle.done()
        else:
            # Reproduce the old isolation bug: forget the job while it is
            # blocked, then seed the next test's deliberately old entry.
            app.state.ctx.stores.work_in_flight.clear()
            assert not handle.done()

        age = work_router.NEXT_MAX_STALE_S + 15.0
        _ttl_cache[key] = (time.monotonic() - age, payload)
        release.set()
        handle.result(timeout=5.0)
        # Model the next test's refresh never completing.
        monkeypatch.setattr(work_router, "_get_or_create_build_task", lambda *args, **kwargs: None)
        response = client.get("/api/work/v1/next?stream=infra-harness")
        body = response.json()
        if drain_before_reset:
            assert response.status_code == 503, response.text
            assert body["error"] == "stale"
            assert body["max_stale_s"] == work_router.NEXT_MAX_STALE_S
            assert body["cache_age_s"] >= work_router.NEXT_MAX_STALE_S
        else:
            assert response.status_code == 200, response.text
            assert body["cache_age_s"] < work_router.NEXT_MAX_STALE_S
    finally:
        release.set()
        if handle is not None:
            handle.result(timeout=5.0)
        else:
            work_router.wait_for_in_flight_build(key, ctx=app.state.ctx)


def test_next_rejects_unknown_and_missing_stream(monkeypatch):
    _patch_known_streams(monkeypatch)
    _warm_next_cache()

    bad = client.get("/api/work/v1/next?stream=not-a-stream")
    assert bad.status_code == 400
    body = bad.json()
    assert body["error"] == "unknown_stream"
    assert body["valid_streams"] == NEXT_STREAMS
    assert "detail" not in body

    assert client.get("/api/work/v1/next").status_code == 422


def test_next_registry_unavailable_503(monkeypatch):
    """Unreadable registry → 503 registry_unavailable, never 200 empty (#6890 #5)."""
    _warm_next_cache()
    monkeypatch.setattr(work_router, "_known_streams", lambda *_a, **_k: None)
    response = client.get("/api/work/v1/next?stream=infra-harness")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["error"] == "registry_unavailable"
    assert body["retry_after_s"] > 0
    assert "detail" not in body
    assert "queue" not in body
    assert response.headers.get("retry-after") == "3"


def test_next_unreadable_fleet_taxonomy_is_registry_unavailable_503(monkeypatch, tmp_path):
    """Defect class: an alias registry that cannot be parsed reported as an unknown stream, a 500 or its stale content."""
    from lu_machinery.orchestration import fleet_taxonomy

    _warm_next_cache()
    _patch_known_streams(monkeypatch)
    taxonomy = tmp_path / "fleet_taxonomy.yaml"
    monkeypatch.setattr(fleet_taxonomy, "DEFAULT_TAXONOMY_PATH", taxonomy)
    # A readable registry that lacks the name: the stream is unknown (and the parse is cached).
    taxonomy.write_text("schema_version: 1\nareas:\n  atlas:\n    id: atlas\n    aliases: []\n    epics: []\n", encoding="utf-8")
    response = client.get("/api/work/v1/next?stream=atlas-intake")
    assert response.status_code == 400
    assert response.json()["error"] == "unknown_stream"

    # The same file made malformed is read again and refused on both routes.
    taxonomy.write_text("schema_version: 1\nareas:\n  atlas:\n    id: atlas\n    aliases: null\n    epics: []\n", encoding="utf-8")
    response = client.get("/api/work/v1/next?stream=atlas-intake")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["error"] == "registry_unavailable"
    assert "fleet_taxonomy.yaml" in body["diagnostic"]
    assert body["retry_after_s"] > 0
    assert response.headers.get("retry-after") == "3"
    projection = client.get("/api/work/v1/projection?stream=atlas-intake")
    assert projection.status_code == 503, projection.text
    assert "registry_unavailable" in projection.text


def test_next_and_projection_refuse_taxonomy_area_key_id_mismatch_503(monkeypatch, tmp_path):
    """Defect class (F4 variant): runtime taxonomy loader ignores inner area id mismatch accepted as 200 while validator rejects it."""
    from lu_machinery.orchestration import fleet_taxonomy

    _warm_next_cache()
    _patch_known_streams(monkeypatch)
    taxonomy = tmp_path / "fleet_taxonomy.yaml"
    monkeypatch.setattr(fleet_taxonomy, "DEFAULT_TAXONOMY_PATH", taxonomy)
    taxonomy.write_text(
        "schema_version: 1\nareas:\n  atlas:\n    id: atlas\n    aliases: [review-alias]\n    epics: []\n",
        encoding="utf-8",
    )
    assert fleet_taxonomy.resolve_area("review-alias").id == "atlas"

    # Replace the same file with a mismatched inner id: both Work API routes must refuse with 503.
    taxonomy.write_text(
        "schema_version: 1\nareas:\n  atlas:\n    id: other\n    aliases: [review-alias]\n    epics: []\n",
        encoding="utf-8",
    )
    response = client.get("/api/work/v1/next?stream=review-alias")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["error"] == "registry_unavailable"
    assert "fleet_taxonomy.yaml" in body["diagnostic"]
    assert response.headers.get("retry-after") == "3"
    projection = client.get("/api/work/v1/projection?stream=review-alias")
    assert projection.status_code == 503, projection.text
    assert "registry_unavailable" in projection.text

    # Duplicate YAML area key hiding an earlier invalid entry is also refused on both routes.
    taxonomy.write_text(
        "schema_version: 1\nareas:\n"
        "  atlas:\n    id: other\n    aliases: [review-alias]\n    epics: []\n"
        "  atlas:\n    id: atlas\n    aliases: [review-alias]\n    epics: []\n",
        encoding="utf-8",
    )
    assert client.get("/api/work/v1/next?stream=review-alias").status_code == 503
    assert client.get("/api/work/v1/projection?stream=review-alias").status_code == 503


def test_projection_membership_and_epic_status():
    """Homed issues carry public-safe stream membership; epics get status=epic."""
    projection = build_projection(_next_sections(), repository_id=REPO)
    by_id = {i["work_id"]: i for i in projection["items"]}

    homed = by_id[_wid(6001)]["projections"]["stream"]
    assert homed["status"] == "homed"
    assert homed["streams"] == ["infra-harness"]

    epic = by_id[_wid(6900)]["projections"]["stream"]
    assert epic["status"] == "epic"
    assert epic["streams"] == ["infra-harness"]

    orphan = by_id[_wid(6003)]["projections"]["stream"]
    assert orphan["status"] == "orphan"
    assert orphan["streams"] == []


def test_streams_loader_derives_public_membership_and_strips_private_index():
    """fetch_streams_projection derives open-issue→stream names, drops the raw index."""
    from lu_machinery.work.sources_public import fetch_streams_projection

    def loader():
        return {
            "_status": "ok",
            "generated_at": 1,
            "open_total": 1,
            "streams": {"infra-harness": [6900]},
            "orphans": [],
            "multi_homed": [],
            "pending_native_link": [],
            "ok": True,
            "membership_complete": True,
            "incomplete_nodes": [],
            "effective_membership": {
                "6001": {
                    "epics": [6900],
                    "streams": ["infra-harness"],
                    "via": "native",
                    "unique_stream": True,
                },
                "5000": {
                    "epics": [6900],
                    "streams": ["infra-harness"],
                    "via": "body",
                    "unique_stream": True,
                },
            },
            "open_issue_numbers": [6001],
            "open_issue_titles": {"6001": "Title 6001"},
        }

    section = fetch_streams_projection(loader=loader)
    assert section.status == "ok"
    assert section.payload["open_stream_membership"] == {"6001": ["infra-harness"]}
    # Closed issue 5000 never surfaces; the private index keys are stripped.
    assert "effective_membership" not in section.payload
    assert "open_issue_numbers" not in section.payload
    assert "open_issue_titles" not in section.payload
    blob = json.dumps(section.payload)
    assert "5000" not in blob
    assert "unique_stream" not in blob
    assert "via" not in blob


def test_streams_loader_allowlists_derived_and_preset_membership():
    """Unknown stream names are dropped at derive time and on pre-set maps (#6890)."""
    from lu_machinery.work.sources_public import fetch_streams_projection

    def loader_with_typo():
        return {
            "_status": "ok",
            "generated_at": 1,
            "open_total": 2,
            "streams": {"infra-harness": [6900]},
            "orphans": [],
            "multi_homed": [
                {
                    "number": 6004,
                    "title": "Multi",
                    "streams": ["infra-harness", "not-a-real-stream"],
                }
            ],
            "pending_native_link": [],
            "ok": True,
            "membership_complete": True,
            "incomplete_nodes": [],
            "effective_membership": {
                "6001": {
                    "epics": [6900],
                    "streams": ["infra-harness", "ghost-lane"],
                    "via": "native",
                    "unique_stream": False,
                },
            },
            "open_issue_numbers": [6001, 6004],
            "open_issue_titles": {"6001": "Title 6001", "6004": "Title 6004"},
            # Pre-set map with a typo — must be re-validated, not trusted.
            "open_stream_membership": {
                "6009": ["infra-harness", "typo-stream"],
                "6010": ["only-typo"],
            },
        }

    section = fetch_streams_projection(loader=loader_with_typo)
    assert section.status == "ok"
    # Derived from effective_membership wins and is allowlisted.
    assert section.payload["open_stream_membership"] == {"6001": ["infra-harness"]}
    assert "ghost-lane" not in json.dumps(section.payload["open_stream_membership"])

    def loader_preset_only():
        return {
            "_status": "ok",
            "generated_at": 1,
            "open_total": 1,
            "streams": {"infra-harness": [6900], "devops": [6902]},
            "orphans": [],
            "multi_homed": [],
            "pending_native_link": [],
            "ok": True,
            "open_stream_membership": {
                "6001": ["infra-harness", "not-registered"],
                "6002": ["not-registered"],
            },
        }

    preset = fetch_streams_projection(loader=loader_preset_only)
    assert preset.payload["open_stream_membership"] == {"6001": ["infra-harness"]}

    projection = build_projection(
        {
            **_next_sections(),
            "streams": SectionResult(
                "streams",
                "ok",
                payload={
                    "generated_at": 1,
                    "open_total": 1,
                    "streams": {"infra-harness": [6900]},
                    "orphans": [],
                    "multi_homed": [
                        {
                            "number": 6004,
                            "title": "Multi",
                            "streams": ["infra-harness", "bogus-stream"],
                        }
                    ],
                    "pending_native_link": [],
                    "open_stream_membership": {
                        "6001": ["infra-harness", "bogus-stream"],
                    },
                    "ok": False,
                },
                count=1,
            ),
        },
        repository_id=REPO,
    )
    by_id = {i["work_id"]: i for i in projection["items"]}
    assert by_id[_wid(6001)]["projections"]["stream"]["streams"] == ["infra-harness"]
    assert by_id[_wid(6004)]["projections"]["stream"]["streams"] == ["infra-harness"]
    assert "bogus-stream" not in json.dumps(projection)


def test_streams_default_loader_drops_membership_from_incomplete_or_unflagged_audit(monkeypatch):
    """An incomplete or pre-flag audit keeps ``ok`` visible and publishes no membership map."""
    from lu_machinery.orchestration import issue_stream_audit as audit
    from lu_machinery.work.sources_public import fetch_streams_projection

    incomplete = {
        "generated_at": 1,
        "open_total": 2,
        "ok": False,
        "streams": {"infra-harness": [10]},
        "orphans": [],
        "multi_homed": [],
        "pending_native_link": [],
        "membership_complete": False,
        "incomplete_nodes": [20],
        "warnings": [{"code": "traversal_incomplete", "issue": 20}],
        "effective_membership": {
            "500": {
                "epics": [10],
                "streams": ["infra-harness"],
                "via": "body",
                "unique_stream": True,
            }
        },
        "open_issue_numbers": [10, 500],
        "open_stream_membership": {"500": ["infra-harness"]},
    }
    monkeypatch.setattr(audit, "read_cache", lambda max_age_s: incomplete)
    monkeypatch.setattr(audit, "read_refresh_state", audit._default_refresh_state)

    section = fetch_streams_projection()
    assert section.payload["ok"] is False
    assert "open_stream_membership" not in section.payload
    assert "effective_membership" not in section.payload
    assert "500" not in json.dumps(section.payload)

    unflagged = {
        key: value
        for key, value in incomplete.items()
        if key not in {"membership_complete", "incomplete_nodes", "warnings"}
    }
    unflagged["ok"] = True
    monkeypatch.setattr(audit, "read_cache", lambda max_age_s: unflagged)
    unflagged_section = fetch_streams_projection()
    assert "open_stream_membership" not in unflagged_section.payload
    assert "500" not in json.dumps(unflagged_section.payload)


# ---------------------------------------------------------------------------
# /next — pending_native membership, stream aliases, refresh liveness (#6984)
# ---------------------------------------------------------------------------


def _pending_issue(number: int, title: str) -> dict:
    return {
        "number": number,
        "title": title,
        "labels": [{"name": "area:infra"}],
        "assignees": [],
        "body": "",
        "createdAt": "2026-08-01T00:00:00Z",
        "updatedAt": "2026-08-02T00:00:00Z",
        "url": f"https://github.com/{REPO}/issues/{number}",
        "state": "OPEN",
    }


def _next_sections_pending(*, membership: bool) -> dict[str, SectionResult]:
    """Fixture with an AT_RISK pending_native (body-homed) infra ticket.

    With ``membership=True`` the streams authority knows the owning lane via
    the epic-body reference (open_stream_membership); with ``False`` the
    ticket is pending with no derivable lane.
    """
    sections = _next_sections()
    issues = list(sections["issues"].payload)
    issues.append(_pending_issue(6006, "Body-homed infra ticket (migration pending)"))
    sections["issues"] = SectionResult("issues", "ok", payload=issues, count=len(issues))
    streams_payload = dict(sections["streams"].payload)
    streams_payload["pending_native_link"] = [6006]
    membership_map = dict(streams_payload.get("open_stream_membership") or {})
    if membership:
        membership_map["6006"] = ["infra-harness"]
    streams_payload["open_stream_membership"] = membership_map
    sections["streams"] = SectionResult("streams", "ok", payload=streams_payload, count=len(issues))
    return sections


def _warm_cache_from(sections: dict[str, SectionResult]) -> dict:
    from lu_machinery.api.state_helpers import cache_set
    from lu_machinery.api.work_router import projection_cache_key

    cache_invalidate("work:v1:projection")
    payload = build_projection(sections, repository_id=REPO)
    cache_set(projection_cache_key({}), payload)
    return payload


def test_next_includes_pending_native_with_body_membership(monkeypatch):
    """#6984: a body-homed pending_native ticket is visible to its owning lane.

    Native sub-issue migration can lag (5 infra tickets resisted --migrate);
    while pending, the epic-body reference IS membership per the registry
    rule. The item keeps status ``pending_native`` (no fake ``homed``) and
    appears in the lane queue with LINK_PENDING_NATIVE.
    """
    _patch_known_streams(monkeypatch)
    _warm_cache_from(_next_sections_pending(membership=True))

    response = client.get("/api/work/v1/next?stream=infra-harness")
    assert response.status_code == 200, response.text
    data = response.json()
    queue_ids = [row["work_id"] for row in data["queue"]]
    assert _wid(6006) in queue_ids
    row = next(r for r in data["queue"] if r["work_id"] == _wid(6006))
    assert row["health"] == "AT_RISK"
    assert row["safe_next_action"]["code"] == "LINK_PENDING_NATIVE"
    # Scoped, not silently dumped into the unscoped count.
    assert data["digest"]["unscoped_actionable_count"] == 2
    excluded = data["digest"]["excluded_pending_native"]
    assert all(e["work_id"] != _wid(6006) for e in excluded["items"])
    assert excluded["count"] == 0


def test_next_pending_native_without_membership_is_named_in_digest(monkeypatch):
    """#6984: an unscoped pending_native ticket is listed with a reason, never silent."""
    _patch_known_streams(monkeypatch)
    _warm_cache_from(_next_sections_pending(membership=False))

    response = client.get("/api/work/v1/next?stream=infra-harness")
    assert response.status_code == 200, response.text
    data = response.json()
    assert _wid(6006) not in [row["work_id"] for row in data["queue"]]
    excluded = data["digest"]["excluded_pending_native"]
    assert excluded["count"] == 1
    entry = next(e for e in excluded["items"] if e["work_id"] == _wid(6006))
    assert entry["reason"] == "no_stream_membership"
    assert entry["streams"] == []
    assert entry["title"] == "Body-homed infra ticket (migration pending)"
    # Still honestly counted as unscoped.
    assert data["digest"]["unscoped_actionable_count"] == 3


def test_next_stream_alias_resolves_via_fleet_taxonomy(monkeypatch):
    """Launcher selectors select the same stream in /next, including harness."""
    from lu_machinery.orchestration.issue_stream_audit import load_registry

    monkeypatch.setattr(work_router, "_known_streams", lambda *_a, **_k: list(load_registry()))
    _warm_next_cache()

    aliases = {
        "infra": "infra-harness",
        "harness": "infra-harness",
        "infra.fleet-comms": "infra-harness",
        "infra.devops": "devops",
        "infra.monitor": "monitor",
        "ops-api": "monitor",
        "ops.api": "monitor",
        "operator-api": "monitor",
        "atlas": "atlas-practice",
        "practice": "practice",
        "practice-hub": "atlas-practice",
        "atlas.practice": "atlas-practice",
        "hramatka.lessons": "hramatka",
        "folk": "seminars-folk",
        "bio": "seminars-bio",
        "corpus": "corpus-channels",
    }
    for selector, expected_stream in aliases.items():
        response = client.get(f"/api/work/v1/next?stream={selector}")
        assert response.status_code == 200, (selector, response.text)
        data = response.json()
        assert data["stream"] == expected_stream, selector
        if selector == expected_stream:
            assert "requested_stream" not in data
        else:
            assert data["requested_stream"] == selector
        if expected_stream == "infra-harness":
            assert [r["work_id"] for r in data["queue"]] == [_wid(6004), _wid(6001)]

    # Generic infra.<registry-key> selectors are launcher-mintable too.
    for key in load_registry():
        response = client.get(f"/api/work/v1/next?stream=infra.{key}")
        assert response.status_code == 200, (key, response.text)
        assert response.json()["stream"] == key
        assert response.json()["requested_stream"] == f"infra.{key}"

    # Canonical names still pass through without a requested_stream echo.
    canonical = client.get("/api/work/v1/next?stream=infra-harness")
    assert canonical.status_code == 200
    assert "requested_stream" not in canonical.json()

    # curriculum-upgrade is a registry key (the alias row points at that same key).
    upgrade = client.get("/api/work/v1/next?stream=curriculum-upgrade")
    assert upgrade.status_code == 200, upgrade.text
    assert upgrade.json()["stream"] == "curriculum-upgrade"
    assert "requested_stream" not in upgrade.json()

    # Unknown selectors still fail closed with the valid stream list.
    bad = client.get("/api/work/v1/next?stream=not-a-stream")
    assert bad.status_code == 400
    assert bad.json()["error"] == "unknown_stream"


@pytest.mark.parametrize("alias_file_state", ["missing", "malformed"])
def test_next_diagnoses_broken_launcher_alias_file(monkeypatch, tmp_path, request, caplog, alias_file_state):
    from lu_machinery.orchestration import launcher_aliases

    alias_file = tmp_path / "launcher_stream_aliases.tsv"
    if alias_file_state == "malformed":
        alias_file.write_text("infra\ttoo-few-fields\n", encoding="utf-8")
    monkeypatch.setattr(launcher_aliases, "ALIASES_PATH", alias_file)
    launcher_aliases.load_launcher_aliases.cache_clear()
    request.addfinalizer(launcher_aliases.load_launcher_aliases.cache_clear)
    _patch_known_streams(monkeypatch)

    response = client.get("/api/work/v1/next?stream=infra")

    assert response.status_code == 503
    body = response.json()
    assert body["error"] == "registry_unavailable"
    assert response.headers.get("retry-after") == "3"
    assert "launcher_stream_aliases.tsv" in body["diagnostic"]
    assert caplog.records
    warning = next(record for record in caplog.records if record.levelname == "WARNING")
    assert "launcher_stream_aliases.tsv" in warning.message
    if alias_file_state == "missing":
        assert "FileNotFoundError" in body["diagnostic"]
        assert "No such file" in warning.message
    else:
        assert "ValueError" in body["diagnostic"]
        assert "invalid launcher alias row 1" in warning.message


def test_next_successful_background_refresh_resets_age(monkeypatch):
    """#6984: a kicked refresh that finishes re-warms the cache; the retry is 200."""
    import time

    from lu_machinery.api.state_helpers import _ttl_cache
    from lu_machinery.api.work_router import projection_cache_key

    _patch_known_streams(monkeypatch)
    payload = _warm_next_cache()
    key = projection_cache_key({})
    _ttl_cache[key] = (time.monotonic() - (work_router.NEXT_MAX_STALE_S + 15.0), payload)

    def fake_build(*, filters=None, cache_age_s=0.0, **_kwargs):
        return build_projection(_next_sections(), repository_id=REPO, filters=filters, cache_age_s=cache_age_s)

    monkeypatch.setattr(work_router, "build_public_projection", fake_build)

    first = client.get("/api/work/v1/next?stream=infra-harness")
    assert first.status_code == 503, first.text
    assert first.json()["error"] == "stale"

    # Sync TestClient does not pump request-loop create_task work; wait on the
    # worker-loop future so the 503 stale contract stays and the retry is 200.
    work_router.wait_for_in_flight_build(key)
    second = client.get("/api/work/v1/next?stream=infra-harness")
    assert second.status_code == 200, "refresh never re-warmed the cache"
    assert second.json()["cache_age_s"] < work_router.NEXT_MAX_STALE_S
    assert [r["work_id"] for r in second.json()["queue"]] == [_wid(6004), _wid(6001)]


def test_next_hung_refresh_keeps_single_flight_until_the_thread_finishes(monkeypatch):
    """A second kick does not start a build while the first thread runs.

    The single-flight slot stays until that thread returns, and that build's
    result is the one that re-warms the cache (#12649). The old bound freed
    the slot at NEXT_BUILD_TIMEOUT_S and the retry built again underneath it.
    """
    import threading
    import time

    from lu_machinery.api.state_helpers import _ttl_cache
    from lu_machinery.api.work_router import projection_cache_key

    _patch_known_streams(monkeypatch)
    payload = _warm_next_cache()
    key = projection_cache_key({})
    _ttl_cache[key] = (time.monotonic() - (work_router.NEXT_MAX_STALE_S + 15.0), payload)

    release_hung = threading.Event()
    hung_started = threading.Event()
    hung_exited = threading.Event()
    builds: list[int] = []

    def hanging_build(**_kwargs):
        builds.append(1)
        hung_started.set()
        try:
            assert release_hung.wait(15.0), "test did not release the hung build"
            return build_projection(_next_sections(), repository_id=REPO)
        finally:
            hung_exited.set()

    monkeypatch.setattr(work_router, "build_public_projection", hanging_build)
    try:
        first = client.get("/api/work/v1/next?stream=infra-harness")
        assert first.status_code == 503, first.text
        assert first.json()["error"] == "stale"
        assert hung_started.wait(5.0), "hung build never started"
        assert len(builds) == 1
        assert key in app.state.ctx.stores.work_in_flight

        retry = client.get("/api/work/v1/next?stream=infra-harness")
        assert retry.status_code == 503, retry.text
        assert retry.json()["error"] == "stale"
        assert len(builds) == 1, "second kick started an overlapping build"
        assert key in app.state.ctx.stores.work_in_flight

        release_hung.set()
        assert hung_exited.wait(10.0), "hung build never finished"
        work_router.wait_for_in_flight_build(key)
        assert key not in app.state.ctx.stores.work_in_flight
        assert len(builds) == 1

        second = client.get("/api/work/v1/next?stream=infra-harness")
        assert second.status_code == 200, second.text
        assert second.json()["cache_age_s"] < work_router.NEXT_MAX_STALE_S
        assert [row["work_id"] for row in second.json()["queue"]] == [_wid(6004), _wid(6001)]
    finally:
        release_hung.set()
        if hung_started.is_set():
            assert hung_exited.wait(10.0), "abandoned hung build never exited"


def test_overlapping_rebuild_after_wait_timeout_discards_late_result(monkeypatch):
    """A build past the caller bound keeps the slot, and its result is cached.

    Defect class: overlapping projection rebuild after wait timeout discards
    the late result. The old bound freed the slot at NEXT_BUILD_TIMEOUT_S,
    the next kick started a second build, and the first thread's payload
    never reached the cache.
    """
    import threading
    import time

    from lu_machinery.api.state_helpers import cache_get_with_age

    ctx = app.state.ctx
    key = work_router.projection_cache_key({}, ctx)
    monkeypatch.setattr(work_router, "NEXT_BUILD_TIMEOUT_S", 0.2)
    release = threading.Event()
    started = threading.Event()
    calls: list[str] = []

    def slow_build(_filters, *, cache_age_s=0.0):
        calls.append("run")
        started.set()
        assert release.wait(10.0), "test did not release the slow build"
        return {"marker": "late-result", "cache_age_s": cache_age_s}

    monkeypatch.setattr(work_router, "_build_sync", slow_build)
    try:
        handle = work_router._ensure_in_flight(key, {}, ctx)
        assert started.wait(5.0), "build never started"
        time.sleep(0.6)
        assert key in ctx.stores.work_in_flight, "caller timeout freed the slot"
        assert not handle.done(), "caller timeout settled the build before the thread returned"
        assert calls == ["run"]

        second = work_router._ensure_in_flight(key, {}, ctx)
        assert second is handle
        time.sleep(0.4)
        assert calls == ["run"], "second kick started an overlapping build"

        release.set()
        payload = handle.result(timeout=5.0)
        assert payload["marker"] == "late-result"
        cached = cache_get_with_age(key, 30.0)
        assert cached is not None, "late result was not cached"
        assert cached[0]["marker"] == "late-result"
        assert calls == ["run"]
    finally:
        release.set()


@pytest.mark.parametrize("hung_first_build", [False, True])
def test_periodic_refresh_keeps_idle_next_warm(monkeypatch, tmp_path, hung_first_build):
    """#7697: lifespan timer rebuilds after TTL between a reader's HTTP calls.

    The timer works only while Work is read (``DEMAND_WINDOW_S``); one read
    at the start keeps it running for the whole test.

    A caller timeout does not start a second build. The hung build's own
    completion is the cache stamp, and lifespan exit must cancel the timer
    before draining background work.

    Cache time is driven by an injected manual clock (#8583): the test ages
    the entry explicitly and waits on stamp/build completion signals, so a
    loaded runner's scheduler stalls cannot spend the max-stale window the
    way wall-clock assertions did (a >1s stall between two stamps turned a
    correct 200 into a 503 stale).
    """
    import threading
    import time
    from unittest.mock import Mock

    import lu_machinery.api.main as api_main
    import lu_machinery.api.state_helpers as state_helpers
    from lu_machinery.api.monitor_context import fixture_context

    class ManualClock:
        def __init__(self) -> None:
            self._now = 0.0
            self._lock = threading.Lock()

        def __call__(self) -> float:
            with self._lock:
                return self._now

        def advance(self, delta: float) -> None:
            with self._lock:
                self._now += delta

    clock = ManualClock()
    monkeypatch.setattr(state_helpers, "_ttl_clock", clock)

    ctx = fixture_context(tmp_path)
    work_router._work_demand(ctx).touch()  # a reader polled Work at cache time 0
    key = work_router.projection_cache_key({}, ctx)
    payload = build_projection(_next_sections(), repository_id=REPO)
    # Seeded under the manual clock, so the entry is exactly 0s old.
    state_helpers.cache_set(key, payload)
    assert work_router.cache_get_with_age(key, float("inf"))[1] == 0.0
    _patch_known_streams(monkeypatch)
    monkeypatch.setattr(work_router, "CACHE_TTL_S", 0.1)
    production_timeout = work_router.NEXT_BUILD_TIMEOUT_S
    monkeypatch.setattr(work_router, "NEXT_BUILD_TIMEOUT_S", 0.2)
    monkeypatch.setattr(work_router, "NEXT_MAX_STALE_S", 1.0)
    for name in (
        "preload_all",
        "install_signal_logging",
        "seed_manifest_inventory",
        "warm_projection_cache",
        "start_periodic_refresh",
        "stop_periodic_refresh",
    ):
        monkeypatch.setattr(api_main, name, Mock())
    monkeypatch.setattr(api_main.isa, "schedule_refresh", Mock())

    release_hung = threading.Event()
    timer_stopped = threading.Event()
    stamps = 0
    stamps_cond = threading.Condition()
    builds = []
    started = time.monotonic()
    real_cache_set = state_helpers.cache_set
    real_refresh = work_router.refresh_projection_cache_periodically
    refresh_prs = Mock()
    monkeypatch.setattr(work_router, "fetch_open_prs", refresh_prs)
    refresh_delegate = Mock()
    monkeypatch.setattr(work_router, "fetch_delegate_inventory", refresh_delegate)

    def build(**_kwargs):
        builds.append(time.monotonic())
        if len(builds) == 1:
            # Later ticks read the caller wait when they start waiting.
            # Restore the production bound so the rest of the window is not
            # a 0.2s spin. The in-flight build is not cancelled.
            monkeypatch.setattr(work_router, "NEXT_BUILD_TIMEOUT_S", production_timeout)
        if hung_first_build and len(builds) == 1:
            assert release_hung.wait(15.0), "test did not release the hung build"
        return payload.copy()

    def record_cache_set(cache_key, value):
        nonlocal stamps
        real_cache_set(cache_key, value)
        if cache_key == key:
            with stamps_cond:
                stamps += 1
                stamps_cond.notify_all()

    def wait_for_stamps(count: int) -> None:
        with stamps_cond:
            assert stamps_cond.wait_for(lambda: stamps >= count, timeout=10.0), (
                f"idle timer produced only {stamps}/{count} refreshes"
            )

    async def refresh(context):
        try:
            await real_refresh(context)
        finally:
            timer_stopped.set()

    monkeypatch.setattr(work_router, "build_public_projection", build)
    monkeypatch.setattr(work_router, "cache_set", record_cache_set)
    monkeypatch.setattr(api_main, "refresh_projection_cache_periodically", refresh)
    try:
        with TestClient(api_main.create_app(ctx)) as idle_client:
            # While the entry is fresh the timer must not rebuild; builds can
            # only start once the manual clock ages the entry past the TTL.
            time.sleep(3 * work_router.CACHE_TTL_S)
            assert builds == [], "timer rebuilt a fresh cache"

            # Age the entry well past the TTL: the next tick kicks build #1.
            # Steps are 2x the TTL so float dust can never leave the age a
            # hair below the staleness threshold (0.1+0.1+0.1 != 0.3 in
            # binary floating point). A hung first build keeps the slot
            # through the caller wait; releasing it is what stamps the cache.
            step = 2 * work_router.CACHE_TTL_S
            clock.advance(step)
            if hung_first_build:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and len(builds) < 1:
                    time.sleep(0.01)
                assert builds, "hung refresh never started"
                time.sleep(0.8)
                assert len(builds) == 1, "timed-out caller started an overlapping build"
                assert key in ctx.stores.work_in_flight, "caller timeout freed the single-flight slot"
                release_hung.set()
            wait_for_stamps(1)
            if hung_first_build:
                assert len(builds) == 1, "late completion must be the build that was already running"

            # Multiple successful refreshes over a whole max-stale window
            # prove that this is recurring maintenance, rather than another
            # one-shot warmup. Each step must trigger exactly one more
            # stamp; the loop total spans NEXT_MAX_STALE_S of cache time.
            steps = int(work_router.NEXT_MAX_STALE_S / step) + 1
            for i in range(steps):
                clock.advance(step)
                wait_for_stamps(2 + i)

            assert len(builds) >= 2
            assert builds[0] - started >= work_router.CACHE_TTL_S
            work_router.wait_for_in_flight_build(key, ctx=ctx)
            assert key not in ctx.stores.work_in_flight
            # The clock has not moved since the last stamp, so the served age
            # is deterministic regardless of scheduler load.
            response = idle_client.get("/api/work/v1/next?stream=infra-harness")
            assert response.status_code == 200, response.text
            assert response.json()["cache_age_s"] == 0.0
            assert response.json()["cache_age_s"] < work_router.NEXT_MAX_STALE_S
            assert [row["work_id"] for row in response.json()["queue"]] == [_wid(6004), _wid(6001)]
            release_hung.set()
    finally:
        release_hung.set()
        cache_invalidate(key)
    assert timer_stopped.is_set(), "lifespan leaked the refresh timer"
    assert refresh_prs.call_count > 0
    assert refresh_delegate.call_count > 0
    assert all(call.kwargs == {"wait": False} for call in refresh_delegate.call_args_list)


def _issue_row(number: int, title: str, *, body: str = "") -> dict:
    return {
        "number": number,
        "title": title,
        "labels": [],
        "assignees": [],
        "body": body,
        "createdAt": "2026-08-01T00:00:00Z",
        "updatedAt": "2026-08-02T00:00:00Z",
        "url": f"https://github.com/{REPO}/issues/{number}",
        "state": "OPEN",
    }


def _task_row(task_id: str, status: str, *, alive: bool | None, age_s: float = 10) -> dict:
    row = {
        "task_id": task_id,
        "agent": "grok",
        "status": status,
        "age_s": age_s,
        "repository": REPO,
        "linked_issues": [],
    }
    if alive is not None:
        row["alive"] = alive
    return row


def _qualify_sections(**overrides) -> dict[str, SectionResult]:
    sections = {
        "issues": SectionResult("issues", "ok", payload=[], count=0),
        "prs": SectionResult("prs", "ok", payload=[], count=0),
        "streams": SectionResult(
            "streams",
            "ok",
            payload={"streams": {"infra-harness": [10]}, "orphans": [], "open_stream_membership": {}},
            count=0,
        ),
        "delegate_active": SectionResult("delegate_active", "ok", payload={"total": 0, "tasks": []}, count=0),
        "delegate_tasks": SectionResult("delegate_tasks", "ok", payload={"total": 0, "tasks": []}, count=0),
        "fleet_reviews": SectionResult("fleet_reviews", "ok", payload={"total": 0, "reviews": []}, count=0),
    }
    sections.update(overrides)
    return sections


def _serve(monkeypatch, sections: dict[str, SectionResult], **build_kwargs) -> dict:
    """Install one projection as the warm cache and as the builder result."""
    from lu_machinery.api.state_helpers import cache_set

    payload = build_projection(sections, repository_id=REPO, lifecycle_ledgers=[], **build_kwargs)
    cache_set(work_router.projection_cache_key({}), payload)

    def fake_build(*, filters=None, cache_age_s=0.0, **_kwargs):
        return build_projection(
            sections,
            repository_id=REPO,
            filters=filters,
            cache_age_s=cache_age_s,
            lifecycle_ledgers=[],
            **build_kwargs,
        )

    monkeypatch.setattr(work_router, "build_public_projection", fake_build)
    return payload


def _projection_and_next(monkeypatch, sections, **build_kwargs):
    _patch_known_streams(monkeypatch)
    payload = _serve(monkeypatch, sections, **build_kwargs)
    projection = client.get("/api/work/v1/projection?stream=infra-harness")
    assert projection.status_code == 200, projection.text
    nxt = client.get("/api/work/v1/next?stream=infra-harness")
    assert nxt.status_code == 200, nxt.text
    return payload, projection.json(), nxt.json()


def test_state_ready_names_next_action_without_admission(monkeypatch):
    """A live task names CONTINUE_DISPATCH. That is not admission."""
    from lu_machinery.fleet.idle_settle import items_from_work_next_queue

    sections = _qualify_sections(
        delegate_tasks=SectionResult(
            "delegate_tasks",
            "ok",
            payload={"total": 1, "tasks": [_task_row("live-ready", "running", alive=True, age_s=100000)]},
            count=1,
        )
    )
    _local, projection, nxt = _projection_and_next(monkeypatch, sections)
    row = next(item for item in _local["items"] if item["remote_id"] == "live-ready")
    assert all(item.get("remote_id") != "live-ready" for item in projection["items"])
    assert row["safe_next_action"]["code"] == "CONTINUE_DISPATCH"
    assert row["safe_next_action"]["state"] == "ready"
    assert row["health"] == "AT_RISK"
    assert row["projections"]["dispatch"]["accountable_owner"] == "unknown"
    assert all(item["remote_id"] != "live-ready" for item in nxt["queue"])
    assert nxt["digest"]["unscoped_actionable_count"] >= 1
    settled = items_from_work_next_queue([row])
    assert settled[0].is_fillable() is False
    assert settled[0].ready is False


def test_state_dependency_waiting_until_confirmed_closure(monkeypatch):
    sections = _qualify_sections(
        issues=SectionResult(
            "issues",
            "ok",
            payload=[_issue_row(6001, "Blocked", body="blocked by #9")],
            count=1,
        ),
        streams=SectionResult(
            "streams",
            "ok",
            payload={
                "streams": {"infra-harness": [10]},
                "orphans": [],
                "open_stream_membership": {"6001": ["infra-harness"]},
            },
            count=1,
        ),
    )
    _local, projection, nxt = _projection_and_next(
        monkeypatch,
        sections,
        target_lifecycle_lookup={_wid(9): "open"},
    )
    row = next(item for item in projection["items"] if item["remote_id"] == "6001")
    assert row["safe_next_action"]["code"] == "RESOLVE_BLOCKER"
    assert row["safe_next_action"]["state"] == "waiting"
    assert row["safe_next_action"]["reason_codes"] == ["blocked_by"]
    assert row["health"] == "AT_RISK"
    assert [item["remote_id"] for item in nxt["queue"]] == ["6001"]
    from lu_machinery.fleet.idle_settle import items_from_work_next_queue

    settled = items_from_work_next_queue(nxt["queue"])
    assert settled[0].dependency_blocked is True
    assert settled[0].is_fillable() is False


def test_state_missing_owner_stays_unknown(monkeypatch):
    sections = _qualify_sections(
        issues=SectionResult("issues", "ok", payload=[_issue_row(6005, "Homed")], count=1),
        streams=SectionResult(
            "streams",
            "ok",
            payload={
                "streams": {"infra-harness": [10]},
                "orphans": [],
                "open_stream_membership": {"6005": ["infra-harness"]},
            },
            count=1,
        ),
    )
    _local, projection, nxt = _projection_and_next(monkeypatch, sections)
    row = next(item for item in projection["items"] if item["remote_id"] == "6005")
    dispatch = row["projections"]["dispatch"]
    assert dispatch["accountable_owner"] == "unknown"
    assert dispatch["owner_reason"] == "owner_unknown"
    assert row["health"] == "ON_TRACK"
    assert row["safe_next_action"]["code"] == "OPEN_GITHUB"
    assert row["safe_next_action"]["state"] == "none"
    assert nxt["queue"] == []
    from lu_machinery.fleet.idle_settle import items_from_work_next_queue

    assert items_from_work_next_queue([row])[0].is_fillable() is False


def test_state_stale_membership_is_unknown(monkeypatch):
    sections = _qualify_sections(
        issues=SectionResult("issues", "ok", payload=[_issue_row(6003, "Stale orphan")], count=1),
        streams=SectionResult(
            "streams",
            "stale",
            payload={
                "stale": True,
                "orphans": [{"number": 6003, "title": "Stale orphan"}],
                "open_stream_membership": {"6003": ["infra-harness"]},
                "streams": {"infra-harness": [10]},
            },
            reason="stale",
            count=1,
        ),
    )
    _local, projection, nxt = _projection_and_next(monkeypatch, sections)
    row = next(item for item in _local["items"] if item["remote_id"] == "6003")
    assert all(item.get("remote_id") != "6003" for item in projection["items"])
    assert row["projections"]["stream"]["status"] == "unknown"
    assert row["projections"]["stream"]["streams"] == []
    assert row["projections"]["stream"]["membership_reason"] == "membership_stale"
    assert row["projections"]["stream"]["historical_status"] == "orphan"
    assert row["health"] == "UNKNOWN"
    assert row["safe_next_action"]["state"] == "unknown"
    assert projection["denominator"]["streams_complete"] is False
    assert nxt["queue"] == []
    assert nxt["digest"]["unscoped_unknown"]["count"] >= 1
    assert nxt["digest"]["unscoped_unknown"]["reason_counts"].get("membership_stale", 0) >= 1


def test_state_terminal_done_is_not_delivered(monkeypatch):
    sections = _qualify_sections(
        delegate_tasks=SectionResult(
            "delegate_tasks",
            "ok",
            payload={"total": 1, "tasks": [_task_row("finished", "done", alive=False)]},
            count=1,
        )
    )
    _local, projection, nxt = _projection_and_next(monkeypatch, sections)
    row = next(item for item in _local["items"] if item["remote_id"] == "finished")
    assert all(item.get("remote_id") != "finished" for item in projection["items"])
    assert row["lifecycle"] == "done"
    assert row["health"] == "UNKNOWN"
    assert row["safe_next_action"]["code"] == "NONE"
    assert row["safe_next_action"]["reason_codes"] == ["task_done_not_delivered"]
    assert row["flags"]["attention"] is False
    assert nxt["queue"] == []
    assert nxt["digest"]["unscoped_unknown"]["reason_counts"].get("task_done_not_delivered") == 1


def test_work_next_counts_in_stream_unknown_source(monkeypatch):
    """An unqualified issue that still names the lane is counted, not dropped."""
    sections = _qualify_sections(
        issues=SectionResult(
            "issues",
            "unavailable",
            payload=[_issue_row(6010, "Source down")],
            count=0,
            reason="issues_down",
        ),
        streams=SectionResult(
            "streams",
            "ok",
            payload={
                "streams": {"infra-harness": [10]},
                "orphans": [],
                "open_stream_membership": {"6010": ["infra-harness"]},
            },
            count=1,
        ),
    )
    _local, projection, nxt = _projection_and_next(monkeypatch, sections)
    row = next(item for item in projection["items"] if item["remote_id"] == "6010")
    assert row["flags"]["source_ok"] is False
    assert "infra-harness" in row["projections"]["stream"]["streams"]
    assert row["health"] == "UNKNOWN"
    assert row["safe_next_action"]["code"] == "INSPECT_UNKNOWN"
    assert row["safe_next_action"]["reason_codes"] == ["source_unavailable"]
    assert nxt["queue"] == []
    assert nxt["digest"]["unscoped_unknown"]["count"] == 1
    assert nxt["digest"]["unscoped_unknown"]["reason_counts"] == {"source_unavailable": 1}


def test_projection_timeout_fallback_downgrades_decision_fields(monkeypatch):
    """A delayed collector keeps its build slot and the caller sees typed stale data."""
    import threading
    from datetime import UTC, datetime, timedelta

    import lu_machinery.api.delegate_router as delegate_router
    from lu_machinery.api import state_helpers
    from lu_machinery.api.state_helpers import cache_set
    from lu_machinery.work import normalize, sources_public

    key = work_router.projection_cache_key({})
    stored = {
        "schema_version": "work-projection.v1",
        "generated_at": "2026-08-16T00:00:00Z",
        "cache_age_s": 0.0,
        "budget": {"warm_target_s": 2, "timeout_s": 5},
        "sources": [],
        "items": [
            {
                "work_id": "wp1:pr:77",
                "health": "ON_TRACK",
                "safe_next_action": {
                    "code": "MERGE_WHEN_READY",
                    "reason_codes": ["ci_passed_current_head"],
                    "state": "ready",
                },
                "flags": {"attention": True},
                "projections": {
                    "stream": {"status": "homed", "streams": ["infra-harness"], "fresh": True},
                    "dispatch": {"alive": [True]},
                    "review": {"review_decision": "APPROVED"},
                    "verification": {
                        "kind": "gh_checks",
                        "state": "passing",
                        "ci_state": "passing",
                        "merge_evidence": {"state": "ready", "reason": "ci_passed_current_head"},
                    },
                },
                "authority": [{"domain": "github", "observed_at": "2026-08-16T00:00:00Z", "age_s": 1, "stale": False}],
            }
        ],
        "attention": [
            {
                "work_id": "wp1:pr:77",
                "health": "ON_TRACK",
                "safe_next_action": {
                    "code": "MERGE_WHEN_READY",
                    "reason_codes": ["ci_passed_current_head"],
                    "state": "ready",
                },
            }
        ],
        "denominator": {"issues_open": 0, "prs_open": 1, "streams_complete": True, "omissions": []},
        "capabilities": {"mutation": False},
        "foundation_status": "FOUNDATION_COMPLETE",
    }
    cache_set(key, stored)

    def aged(cache_key, max_age):
        if max_age <= work_router.CACHE_TTL_S:
            return None
        return stored, 301.0

    started = threading.Event()
    release = threading.Event()
    snapshot_ready = threading.Event()
    issues_started = threading.Event()
    release_issues = threading.Event()
    now = datetime(2026, 8, 2, tzinfo=UTC)
    monkeypatch.setattr(sources_public, "_utc_now", lambda: now)
    monkeypatch.setattr(state_helpers, "DORMANT_READ_WAIT_S", 0.01)

    def held_delegate_inventory(*, repository, limit, ctx):
        started.set()
        assert release.wait(10.0), "test did not release the delegate collector"
        empty_page = {"total": 0, "tasks": []}
        return empty_page, empty_page

    def observe_snapshot(key, value):
        cache_set(key, value)
        if key.startswith("work:v1:delegate-inventory:"):
            snapshot_ready.set()

    def held_github(*args):
        issues_started.set()
        assert release_issues.wait(10.0), "test did not release GitHub"
        return 0, "[]", ""

    monkeypatch.setattr(state_helpers, "cache_set", observe_snapshot)
    monkeypatch.setattr(delegate_router, "work_delegate_inventory", held_delegate_inventory)
    monkeypatch.setattr(
        normalize,
        "collect_public_sections",
        lambda **kwargs: sources_public.collect_public_sections(
            **kwargs,
            gh_runner=held_github,
            streams_loader=lambda: {},
            fleet_reviews_loader=lambda *args: {"reviews": [], "total": 0},
        ),
    )
    monkeypatch.setattr(normalize, "load_persisted_lifecycle_ledgers", lambda repo, **kwargs: [])
    try:
        with monkeypatch.context() as caller:
            caller.setattr(work_router, "cache_get_with_age", aged)
            caller.setattr(work_router, "TIMEOUT_S", 0.01)
            response = client.get("/api/work/v1/projection?stream=infra-harness")
            assert issues_started.wait(5.0)
            assert not app.state.ctx.stores.work_in_flight[key].done()

        release_issues.set()
        assert started.wait(5.0)
        pending = local_client.get("/api/work/v1/projection?fresh=true&stream=infra-harness")
        assert pending.status_code == 200, pending.text
        pending_sections = pending.json()["sources"][0]["sections"]
        for name in ("delegate_active", "delegate_tasks"):
            assert pending_sections[name]["status"] == "unavailable"
            assert pending_sections[name]["reason"] == sources_public.DELEGATE_SNAPSHOT_MISSING
            assert pending_sections[name]["observed_at"] is None
    finally:
        release_issues.set()
        release.set()
    assert snapshot_ready.wait(5.0)
    now += timedelta(seconds=3)
    recovered = client.get("/api/work/v1/projection?stream=infra-harness")
    assert recovered.status_code == 200, recovered.text
    recovered_sections = recovered.json()["sources"][0]["sections"]
    assert recovered_sections["delegate_active"]["status"] == "ok"
    assert recovered_sections["delegate_tasks"]["status"] == "ok"
    assert recovered_sections["delegate_active"]["age_s"] == 3.0
    assert recovered_sections["delegate_active"]["observed_at"] == recovered_sections["delegate_tasks"]["observed_at"]

    # Age the snapshot without ageing the board itself. A stuck refresh
    # cannot give those older rows a new timestamp or leave them usable.
    observed_at = recovered_sections["delegate_active"]["observed_at"]
    overdue_age = sources_public.WORK_PROJECTION_FRESHNESS_S + 1
    overdue_at = datetime.fromisoformat(observed_at) + timedelta(seconds=overdue_age)
    release.clear()
    started.clear()
    snapshot_ready.clear()
    now = overdue_at
    try:
        aged_board = client.get("/api/work/v1/projection?stream=infra-harness")
        assert started.wait(5.0)
        assert aged_board.status_code == 200, aged_board.text
        aged_section = aged_board.json()["sources"][0]["sections"]["delegate_active"]
        assert aged_section["status"] == "unavailable"
        assert aged_section["reason"] == sources_public.DELEGATE_SNAPSHOT_EXPIRED
        assert aged_section["age_s"] == overdue_age
        assert aged_section["observed_at"] == observed_at
    finally:
        release.set()
    assert snapshot_ready.wait(5.0)

    assert response.status_code == 200, response.text
    data = response.json()
    item = data["items"][0]
    assert data["cache_age_s"] == 301.0
    assert item["health"] == "UNKNOWN"
    assert item["safe_next_action"]["code"] == "INSPECT_UNKNOWN"
    assert item["safe_next_action"]["reason_codes"] == ["projection_cache_past_freshness"]
    assert item["safe_next_action"]["state"] == "unknown"
    assert item["flags"]["attention"] is False
    assert item["projections"]["stream"]["status"] == "unknown"
    assert item["projections"]["stream"]["streams"] == []
    assert item["projections"]["verification"]["ci_state"] == "unknown"
    assert item["projections"]["verification"]["merge_evidence"]["state"] == "unknown"
    assert item["projections"]["review"]["review_decision"] == "UNKNOWN"
    assert item["projections"]["dispatch"]["alive"] == [None]
    assert data["denominator"]["streams_complete"] is False
    assert data["attention"][0]["health"] == "UNKNOWN"
    # The cached object itself is not poisoned.
    assert stored["items"][0]["health"] == "ON_TRACK"
    assert stored["denominator"]["streams_complete"] is True


def test_forced_work_refresh_timeout_keeps_warm_next_and_waits_for_one_refresh(monkeypatch):
    """A forced caller timing out can't erase validated evidence or spawn a second build."""
    import threading

    _patch_known_streams(monkeypatch)
    stored = _warm_next_cache()
    ctx = app.state.ctx
    key = work_router.projection_cache_key({}, ctx)
    started = threading.Event()
    release = threading.Event()
    builds = []

    def held_build(**_kwargs):
        builds.append(True)
        started.set()
        assert release.wait(5)
        return build_projection(
            _qualify_sections(), repository_id=REPO, lifecycle_ledgers=[]
        )

    monkeypatch.setattr(work_router, "build_public_projection", held_build)
    monkeypatch.setattr(work_router, "TIMEOUT_S", 0.1)
    try:
        for _ in range(2):
            fallback = local_client.get("/api/work/v1/projection?fresh=true&stream=infra-harness")
            assert started.is_set()
            assert fallback.status_code == 200, fallback.text
            issue = fallback.json()["sources"][0]["sections"]["issues"]
            assert issue["status"] == "stale"
            assert issue["reason"] == "work_projection_timeout"
            assert issue["observed_at"] == stored["sources"][0]["sections"]["issues"]["observed_at"]

        concurrent = client.get("/api/work/v1/next?stream=infra-harness")
        assert concurrent.status_code == 200, concurrent.text
        assert [row["work_id"] for row in concurrent.json()["queue"]] == [_wid(6004), _wid(6001)]
        assert builds == [True]
    finally:
        release.set()
        work_router.wait_for_in_flight_build(key, ctx=ctx)
    recovered = client.get("/api/work/v1/next?stream=infra-harness").json()
    assert recovered["sources"][0]["sections"]["issues"]["status"] == "ok"
    assert recovered["denominator"]["issues_open"] == 0
    assert recovered["queue"] == []


def test_ledger_contents_never_reach_projection_or_next(monkeypatch):
    from datetime import UTC, datetime

    from tests.work.test_work_contract import _ci_passed_ledger, _empty_sections_9741, _pr_raw_9741

    canary = "LEDGER_BODY_CANARY_9741"
    path_canary = "local-ledger-path-canary"
    observed = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    ledger = _ci_passed_ledger(observed, canary=f"{canary} {path_canary}")
    sections = _empty_sections_9741(prs=SectionResult("prs", "ok", payload=[_pr_raw_9741()], count=1))
    payload = build_projection(sections, repository_id=REPO, lifecycle_ledgers=[ledger])
    blob = json.dumps(payload)
    assert canary not in blob
    assert path_canary not in blob
    assert "observation_receipts" not in blob
    assert "/repo/" not in blob

    from lu_machinery.api.state_helpers import cache_set

    cache_set(work_router.projection_cache_key({}), payload)
    _patch_known_streams(monkeypatch)
    projection = client.get("/api/work/v1/projection?stream=infra-harness")
    nxt = client.get("/api/work/v1/next?stream=infra-harness")
    assert projection.status_code == 200, projection.text
    assert nxt.status_code == 200, nxt.text
    for body in (projection.text, nxt.text):
        assert canary not in body
        assert path_canary not in body
        assert "primary_checkout" not in body


def test_merge_qualification_adds_no_network_and_keeps_timeouts(monkeypatch):
    import socket
    from datetime import UTC, datetime

    from tests.work.test_work_contract import _ci_passed_ledger, _empty_sections_9741, _pr_raw_9741

    observed = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    ledger = _ci_passed_ledger(observed)

    def boom(*_args, **_kwargs):
        raise AssertionError("refresh opened a network or observer seam")

    from lu_machinery.orchestration.task_closeout import GhGitHubAdapter

    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr("lu_machinery.orchestration.task_lifecycle.observe_local_git", boom)
    monkeypatch.setattr("lu_machinery.orchestration.task_lifecycle.reconcile", boom)
    monkeypatch.setattr("lu_machinery.orchestration.task_lifecycle.write_lifecycle", boom)
    monkeypatch.setattr(GhGitHubAdapter, "observe", boom)
    projection = build_projection(
        _empty_sections_9741(prs=SectionResult("prs", "ok", payload=[_pr_raw_9741()], count=1)),
        repository_id=REPO,
        lifecycle_ledgers=[ledger],
    )
    assert projection["items"][0]["safe_next_action"]["code"] == "MERGE_WHEN_READY"
    assert work_router.TIMEOUT_S == 5.0
    assert work_router.NEXT_BUILD_TIMEOUT_S == 20.0
    assert projection["budget"]["timeout_s"] == 5


def test_work_sources_and_relations_refuse_non_ascii_slugs_and_digits():
    """Defect class: NBSP-padded delegate repos or Unicode issue digits bypass work projection and relation parsers."""
    from lu_machinery.work import relations, sources_public

    assert sources_public._authoritative_delegate_repository({"repository_id": "\u00a0learn-ukrainian/machinery"}) is None
    assert sources_public._authoritative_delegate_repository({"repository": "learn-u\u212arainian/machinery"}) is None
    # F1: present non-ASCII claims must be refused even under trusted_scoped=True (never stamped as public).
    assert sources_public.admit_delegate_task_row(
        {"task_id": "t1", "repository_id": "\u00a0other-org/private-repo"},
        trusted_scoped=True,
    ) is None
    assert sources_public.admit_delegate_task_row(
        {"task_id": "t2", "repository": "learn-u\u212arainian/machinery"},
        trusted_scoped=True,
    ) is None
    assert sources_public.admit_delegate_task_row(
        {"task_id": "t3", "repository_id": "\u00a0"},
        trusted_scoped=True,
    ) is None
    assert sources_public.admit_delegate_task_row({"task_id": "t4"}, trusted_scoped=True) is not None

    assert relations._BLOCKED_BY_RE.findall("blocked by #42 blocked by #\u0664\u0662 blocked by #4\u0662") == ["42"]
    valid_wid = relations.issue_work_id("learn-ukrainian/machinery", 42)
    assert relations.parse_issue_work_id(valid_wid) == ("learn-ukrainian/machinery", 42)
    assert relations.parse_issue_work_id(relations.issue_work_id("learn-ukrainian/machinery", "\u0664\u0662")) is None
    assert relations.parse_issue_work_id(relations.issue_work_id("learn-u\u212arainian/machinery", 42)) is None

    items = [{
        "work_id": relations.issue_work_id("learn-ukrainian/machinery", 10),
        "resource_kind": "issue",
        "lifecycle": "open",
        "relationships": [{"type": "blocked_by", "target_id": valid_wid}],
        "has_blocker": True,
    }]
    relations.resolve_live_blockers(items, target_lifecycle_by_id={"\u0664\u0662": "closed"})
    assert items[0]["has_blocker"] is True

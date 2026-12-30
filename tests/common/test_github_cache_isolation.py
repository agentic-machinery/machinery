"""Regression tests for the shared GitHub cache: isolation, reset clamp, and the sweep."""

import json
import logging
import math
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery.common import github_client as gh
from tests.common.github_cache_isolation import isolate_github_client_cache, production_github_cache_directory


@pytest.fixture(autouse=True)
def _isolate_github_client_cache(tmp_path, monkeypatch):
    yield from isolate_github_client_cache(tmp_path, monkeypatch)


def _client(tmp_path, now):
    calls = []

    def transport(method, endpoint, headers, body, timeout):
        calls.append(endpoint)
        return gh.Response(
            200,
            {"X-RateLimit-Remaining": "5000", "X-RateLimit-Reset": str(now + 30)},
            b'{"ok":true}',
        )

    store = gh.GitHubClient(
        cache_dir=tmp_path / "cache",
        env={"GH_TOKEN": "unit-token"},
        clock=lambda: now,
        transport=transport,
    )
    return store, calls


def _rows(store):
    with store._db() as db:
        return db.execute(
            "SELECT resource, remaining, reset FROM budget WHERE scope=? ORDER BY resource",
            (store.scope,),
        ).fetchall()


@pytest.mark.parametrize("legacy", [False, True])
def test_client_without_cache_dir_stays_on_the_test_override(legacy):
    store = gh.GitHubClient(env={"GH_REPO": "o/r", "PATH": os.environ.get("PATH", "")})
    assert store.cache_dir.resolve() == Path(os.environ["LU_GITHUB_CACHE_DIR"]).resolve()
    production = production_github_cache_directory()
    assert production is None or store.cache_dir.resolve() != Path(production).resolve()
    store.cache_dir.mkdir(parents=True, exist_ok=True)
    if legacy:
        with sqlite3.connect(store.cache_dir / "cache.sqlite3") as db:
            db.execute("CREATE TABLE usage (at REAL, caller TEXT, endpoint TEXT, status INTEGER, landing INTEGER)")
    store.transport = lambda *_args: gh.Response(200, {}, b"{}")
    assert store.request("GET", "user").error is None
    result = gh.run(
        ["gh", "pr", "status"],
        client=store,
        runner=lambda args, **kwargs: subprocess.CompletedProcess(args, 0, b"{}", b""),
        capture_output=True,
    )
    assert result.returncode == 0
    rows = gh.github_usage.top(store.cache_dir)
    assert sum(row["requests"] for row in rows) == 2
    assert sum(row["charged"] for row in rows) == 2
    # A table from before the attribution columns gains them on its next count.
    assert {row["pool"]: row["sent"] for row in gh.github_usage.pools(store.cache_dir)} == {"core": 1, "native": 1}


def _production_cache_writable(production):
    """True when the production cache directory, or its parent, can be written.

    ``_cache_directory`` returns ``None`` when that directory is not writable.
    A cache path that does not exist yet is writable when its parent is.
    """
    if production is None:
        return False
    path = Path(production)
    target = path if path.exists() else path.parent
    return target.is_dir() and os.access(target, os.W_OK)


def test_production_cache_connect_is_refused():
    """The guard raises before sqlite opens the shared cache.

    Reverting the autouse fixture removes ``guards_production_github_cache``,
    so this assertion fails before ``connect`` is called. A read-only sandbox
    has no writable production cache; that is a skip, not a failed guard.
    """
    assert getattr(gh.sqlite3.connect, "guards_production_github_cache", False)
    production = production_github_cache_directory()
    if not _production_cache_writable(production):
        pytest.skip("production GitHub cache directory is not writable")
    with pytest.raises(AssertionError, match="production GitHub cache"):
        gh.sqlite3.connect(Path(production) / "cache.sqlite3")


@pytest.mark.parametrize(
    "reset",
    [4_000_000_000, math.nan, math.inf, "4000000000", -5, 0, True],
)
def test_store_budget_refuses_implausible_resets(tmp_path, reset):
    """Reverting the write clamp stores these values and this assertion fails."""
    now = 1_700_000_000
    store, _calls = _client(tmp_path, now)
    with store._db() as db:
        gh._store_budget(db, store.scope, "core", 77, reset, now=now)
    assert _rows(store) == []


@pytest.mark.parametrize("reset", [math.nan, math.inf, "not-a-reset", -5, 0])
def test_implausible_reset_already_stored_does_not_refuse(tmp_path, reset, caplog):
    """Reverting the read clamp refuses, raises, or admits without the debug log."""
    now = 1_700_000_000
    store, calls = _client(tmp_path, now)
    gh._IMPLAUSIBLE_RESET_LOGGED = False
    with store._db() as db:
        db.execute("INSERT INTO budget VALUES (?,?,?,?)", (store.scope, "core", 77, reset))
    with caplog.at_level(logging.DEBUG, logger="lu_machinery.common.github_client"):
        result = store.request("GET", "user")
    assert result.error is None and calls == ["user"]
    assert any("ignoring implausible GitHub budget reset" in record.message for record in caplog.records)


def test_past_reset_is_stored_and_does_not_refuse(tmp_path):
    now = 1_700_000_000
    past = now - 50
    store, calls = _client(tmp_path, now)
    with store._db() as db:
        gh._store_budget(db, store.scope, "core", 0, past, now=now)
    assert _rows(store) == [("core", 0, past)]
    assert store.request("GET", "user").error is None and calls == ["user"]


def test_reset_exactly_at_horizon_still_keeps_the_landing_reserve(tmp_path):
    """A reset two hours out is still a window. Dropping it would admit this call."""
    now = 1_700_000_000
    horizon = now + gh.BUDGET_RESET_HORIZON_SECONDS
    store, calls = _client(tmp_path, now)
    with store._db() as db:
        gh._store_budget(db, store.scope, "core", 77, horizon, now=now)
    result = store.request("GET", "user")
    assert result.error == "github_rate_limited" and result.reason == "core_below_landing_reserve"
    assert result.reset_at == horizon and calls == []


def test_primary_reset_one_second_past_the_horizon_is_ignored(tmp_path):
    """now+7201 is not a primary window, on write or when a row is already stored."""
    now = 1_700_000_000
    reset = now + gh.BUDGET_RESET_HORIZON_SECONDS + 1
    store, calls = _client(tmp_path, now)
    with store._db() as db:
        gh._store_budget(db, store.scope, "core", 0, reset, now=now)
    assert _rows(store) == []
    with store._db() as db:
        db.execute("INSERT INTO budget VALUES (?,?,?,?)", (store.scope, "core", 0, reset))
    assert store.request("GET", "user").error is None and calls == ["user"]


def test_healthy_low_core_budget_still_refuses(tmp_path):
    now = 1_700_000_000
    reset = now + 60
    store, calls = _client(tmp_path, now)
    with store._db() as db:
        gh._store_budget(db, store.scope, "core", 77, reset, now=now)
    result = store.request("GET", "user")
    assert _rows(store) == [("core", 77, reset)]
    assert result.error == "github_rate_limited" and result.reason == "core_below_landing_reserve"
    assert result.reset_at == reset and calls == []


def test_implausible_budget_rows_lists_reset_and_remaining_only(tmp_path):
    """Reverting the sweep (or its bounds) changes this exact list."""
    now = 1_700_000_000
    horizon = now + gh.BUDGET_RESET_HORIZON_SECONDS
    path = tmp_path / "cache.sqlite3"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE budget (scope TEXT, resource TEXT, remaining INTEGER, reset INTEGER,"
        " PRIMARY KEY(scope, resource))"
    )
    db.executemany(
        "INSERT INTO budget VALUES (?,?,?,?)",
        [
            ("scope", "far", 77, 4_000_000_000),
            ("scope", "negative-remaining", -1, now + 10),
            ("scope", "above-limit", gh.MAX_BUDGET_REMAINING + 1, now + 10),
            ("scope", "at-limit", gh.MAX_BUDGET_REMAINING, horizon),
            ("scope", "healthy", 77, now + 60),
            ("scope", "past", 10, now - 5),
            ("scope", "zero", 10, 0),
            ("scope", "text", 10, "not-a-reset"),
        ],
    )
    db.commit()
    before = db.execute("SELECT COUNT(*) FROM budget").fetchone()
    found = gh.implausible_budget_rows(db, now=now)
    after = db.execute("SELECT COUNT(*) FROM budget").fetchone()
    db.close()
    assert before == after == (8,)
    assert [(row["resource"], row["reasons"]) for row in found] == [
        ("above-limit", ("remaining",)),
        ("far", ("reset",)),
        ("negative-remaining", ("remaining",)),
        ("text", ("reset",)),
        ("zero", ("reset",)),
    ]
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert gh.implausible_budget_rows(ro, now=now) == found
    finally:
        ro.close()


@pytest.mark.parametrize(
    ("resource", "method", "endpoint", "reason"),
    [
        ("core", "GET", "user", "core_below_landing_reserve"),
        ("graphql", "POST", "graphql", "pool_exhausted"),
        ("search", "GET", "search/issues", "pool_exhausted"),
    ],
)
def test_healthy_observation_replaces_a_poisoned_reset(tmp_path, resource, method, endpoint, reason):
    """A year-2096 reset must not outlive a later remaining-0 window.

    The read clamp ignores the poisoned row. Requiring ``excluded.reset >=
    budget.reset`` then drops the healthy window, and the next call reaches
    transport. Without the poison that next call is refused.
    """
    now = 1_700_000_000
    healthy = now + 3599
    calls = []

    def transport(verb, path, headers, body, timeout):
        calls.append(path)
        return gh.Response(
            200,
            {
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(healthy),
                "X-RateLimit-Resource": resource,
            },
            b'{"data":{"ok":true}}' if resource == "graphql" else b'{"ok":true}',
        )

    store = gh.GitHubClient(
        cache_dir=tmp_path / "cache",
        env={"GH_TOKEN": "unit-token"},
        clock=lambda: now,
        transport=transport,
    )
    with store._db() as db:
        db.execute("INSERT INTO budget VALUES (?,?,?,?)", (store.scope, resource, 0, 4_000_000_000))
    observed = store.request(method, endpoint)
    assert observed.error is None and calls == [endpoint]
    assert _rows(store) == [(resource, 0, healthy)]
    refused = store.request(method, endpoint)
    assert (refused.error, refused.reason, refused.reset_at) == ("github_rate_limited", reason, healthy)
    assert calls == [endpoint]


def test_retry_after_longer_than_the_primary_window_holds_landing(tmp_path):
    """HTTP 429 ``Retry-After: 10800`` refuses the next landing call until that expiry.

    The primary-window clamp used to drop this hold on write and on read.
    ``now + 7199`` stays inside the clamp; this hold is three hours and is not.
    """
    now = 1_700_000_000
    expiry = now + 10_800
    clock = {"now": now}
    calls = []

    def transport(verb, path, headers, body, timeout):
        calls.append((verb, path))
        if len(calls) == 1:
            return gh.Response(429, {"Retry-After": "10800"}, b'{"message":"slow down"}')
        return gh.Response(
            200,
            {"X-RateLimit-Remaining": "5000", "X-RateLimit-Reset": str(clock["now"] + 60)},
            b'{"ok":true}',
        )

    store = gh.GitHubClient(
        cache_dir=tmp_path / "cache",
        env={"GH_TOKEN": "unit-token"},
        clock=lambda: clock["now"],
        transport=transport,
    )
    limited = store.request("GET", "user")
    assert (limited.error, limited.reason, limited.reset_at) == ("github_rate_limited", "retry_after", expiry)
    assert _rows(store) == [("retry_after", 0, expiry)]
    with store._db() as db:
        assert gh.implausible_budget_rows(db, now=now) == []

    landing = ("PUT", "repos/o/r/pulls/1/merge")
    refused = store.request(*landing, payload={"merge_method": "squash"})
    assert (refused.error, refused.reason, refused.reset_at) == ("github_rate_limited", "retry_after", expiry)
    assert calls == [("GET", "user")]

    clock["now"] = expiry - 1
    still = store.request(*landing, payload={"merge_method": "squash"})
    assert (still.error, still.reason, still.reset_at) == ("github_rate_limited", "retry_after", expiry)
    assert calls == [("GET", "user")]

    clock["now"] = expiry
    admitted = store.request(*landing, payload={"merge_method": "squash"})
    assert admitted.error is None and calls == [("GET", "user"), landing]


def test_near_cap_multiprocess_304s_keep_shared_cache_and_observe_persisted_budget(
    tmp_path,
):
    store = gh.GitHubClient(
        cache_dir=tmp_path,
        env={"GH_CONFIG_DIR": str(tmp_path / "no-config")},
        clock=lambda: 1000,
    )
    with store._db() as db:
        db.executemany(
            "INSERT INTO cache VALUES(?,?,?,?,?)",
            [
                (
                    f"s{i % 7}",
                    f"k{i}",
                    b'{"x":"' + b"y" * 1990 + b'"}',
                    '{"etag": "z"}',
                    900,
                )
                for i in range(31000)
            ],
        )
        gh._store_budget(db, "sentinel", "core", 7, 2000, now=1000)
    script = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from lu_machinery.common import github_client as gh
directory, index = Path(sys.argv[1]), int(sys.argv[2])
calls = []
def transport(method, endpoint, headers, body, timeout):
    status = 304 if "If-None-Match" in headers else 200
    calls.append(status)
    return gh.Response(status, {"etag": "fixture", "x-ratelimit-remaining": "4000",
                              "x-ratelimit-reset": "2000"},
                       b"" if status == 304 else json.dumps({"p": index, "pad": "q" * 20000}).encode())
client = gh.GitHubClient(cache_dir=directory, env={"GH_CONFIG_DIR": str(directory / "no-config")},
                         clock=lambda: 1000, transport=transport)
for i in range(15):
    result = client.request("GET", f"repos/o/r/issues/{index}-{i % 5}")
    assert result.error is None and result.value["p"] == index, result
print(json.dumps({"disk": client.cache_dir is not None, "statuses": calls}), flush=True)
assert sys.stdin.readline() == "budget stored\n"
stale = client.request("GET", f"repos/o/r/issues/{index}-0", allow_stale=True)
fresh = client.request("GET", f"repos/o/r/issues/{index}-0", fresh=True)
assert stale.stale and stale.value["p"] == index, stale
assert fresh.error == "github_rate_limited" and fresh.reset_at == 2000, fresh
assert len(calls) == 15, calls
print(json.dumps({"disk": client.cache_dir is not None, "shared_budget_observed": True}), flush=True)
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path), str(index), str(Path(gh.__file__).resolve().parents[2])],
            env={**os.environ, gh.github_usage.TASK_ENV: f"cache-reader-{index}"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for index in range(8)
    ]
    try:
        for process in processes:
            line = process.stdout.readline()
            assert line, process.stderr.read()
            assert json.loads(line) == {
                "disk": True,
                "statuses": [200] * 5 + [304] * 10,
            }
        with sqlite3.connect(tmp_path / "cache.sqlite3") as db:
            assert db.execute("SELECT remaining FROM budget WHERE scope=?", (store.scope,)).fetchone() == (4000,)
            gh._store_budget(db, store.scope, "core", 0, 2000, now=1000)
        for process in processes:
            output, error = process.communicate("budget stored\n", timeout=30)
            assert process.returncode == 0, error
            assert json.loads(output) == {"disk": True, "shared_budget_observed": True}
        with sqlite3.connect(tmp_path / "cache.sqlite3") as db:
            assert db.execute("SELECT remaining,reset FROM budget WHERE scope='sentinel'").fetchone() == (7, 2000)
            total, count = db.execute(
                "SELECT sum(length(CAST(body AS BLOB))+length(CAST(headers AS BLOB))),count(*) FROM cache"
            ).fetchone()
            assert 62_000_000 < total <= 67_108_864
            assert count == 31040
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=30)


def test_busy_timeout_returns_finalized_cached_304_without_abandoning_disk(tmp_path, monkeypatch):
    """Persistence failure must not expose the preliminary HTTP error or discard shared etags."""
    blocker = None
    locked = False

    def transport(*_args):
        nonlocal blocker
        if not locked:
            return gh.Response(200, {"etag": "one"}, b'{"x":1}')
        blocker = sqlite3.connect(tmp_path / "cache.sqlite3")
        blocker.execute("BEGIN IMMEDIATE")
        return gh.Response(304, {"x-ratelimit-remaining": "4000", "x-ratelimit-reset": "2000"}, b"")

    store = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=lambda: 1000, transport=transport)
    assert store.request("GET", "repos/o/r/issues/1").value == {"x": 1}
    # A real SQLite lock timeout, shortened only for the regression probe.
    monkeypatch.setattr(gh, "_open_cache", lambda path: sqlite3.connect(path, timeout=0.02))
    locked = True
    try:
        result = store.request("GET", "repos/o/r/issues/1")
        assert result.status == 304 and result.error is None and result.value == {"x": 1}
        assert result.headers["etag"] == "one" and result.headers["x-ratelimit-remaining"] == "4000"
        assert store.cache_dir == tmp_path
    finally:
        if blocker is not None:
            blocker.rollback()
            blocker.close()


def test_post_response_pruning_commits_before_connection_close(tmp_path, monkeypatch):
    """An oversized response must be pruned durably after its own transaction commits."""
    maintenance = gh._maintain_cache
    transactions = []

    def observe(db, *args):
        transactions.append(db.in_transaction)
        return maintenance(db, *args)

    monkeypatch.setattr(gh, "_maintain_cache", observe)
    store = gh.GitHubClient(
        cache_dir=tmp_path,
        env={},
        clock=lambda: 1000,
        cache_max_bytes=6,
        transport=lambda *_args: gh.Response(200, {}, b'{"data":{}}'),
    )
    # No later counting transaction may commit or prune the response and hide the missing commit.
    monkeypatch.setattr(store, "_count", lambda *_args, **_kwargs: None)
    result = store.request("POST", "graphql", payload={"query": "query { viewer { login } }"})
    assert result.value == {"data": {}} and result.error is None
    assert transactions and not any(transactions)
    with sqlite3.connect(tmp_path / "cache.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM cache").fetchone() == (0,)


def test_large_response_never_evicts_small_conditional_entry(tmp_path):
    """Responses above the body limit must not replace or evict useful ETags."""
    limit = gh.CACHE_MAX_BODY_BYTES
    seen = []
    bodies = [b'{"small":true}', b'"' + b'x' * (limit - 2) + b'"', b'"' + b'x' * (limit - 1) + b'"']

    def transport(method, endpoint, headers, body, timeout):
        seen.append((endpoint, headers.get("If-None-Match")))
        if endpoint == "small" and len(seen) > 3:
            return gh.Response(304, {}, b"")
        return gh.Response(200, {"etag": endpoint}, bodies[len(seen) - 1])

    client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=lambda: 1000,
                             cache_max_bytes=limit + 1000, transport=transport)
    assert client.request("GET", "small").value == {"small": True}
    with sqlite3.connect(tmp_path / "cache.sqlite3") as db:
        db.execute("INSERT INTO cache VALUES(?,?,?,?,?)", (client.scope, "legacy", b"x" * (limit + 1), "{}", 999))
    assert len(client.request("GET", "boundary").value) == limit - 2
    assert len(client.request("GET", "large").value) == limit - 1
    assert client.request("GET", "small").status == 304
    assert seen[-1] == ("small", "small")
    with sqlite3.connect(tmp_path / "cache.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM cache").fetchone() == (2,)

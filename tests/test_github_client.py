"""One exhausted GraphQL window must never stop unrelated requests."""

import json
import subprocess
import threading
from datetime import UTC, datetime

import pytest

from lu_machinery.common import github_client as gh
from tests.common.github_cache_isolation import isolate_github_client_cache

START = int(datetime(2026, 12, 29, 17, 5, 6, tzinfo=UTC).timestamp())
RESET = START + 311
PRIMARY = b"GraphQL: API rate limit already exceeded for user ID 1.\n"
SECONDARY = b"GraphQL: You have exceeded a secondary rate limit. Please wait a few minutes before you try again.\n"
VIEW = ["gh", "pr", "view", "1"]
READ = {"query": "{viewer{login}}"}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    yield from isolate_github_client_cache(tmp_path, monkeypatch)


def reply(remaining, reset):
    headers = {"X-RateLimit-Remaining": str(remaining), "X-RateLimit-Reset": str(reset)}
    return gh.Response(200, headers, b'{"data":{}}')


@pytest.mark.parametrize("message", [PRIMARY, b"GraphQL: API rate limit exceeded for user ID 1.\n"])
def test_five_minutes_of_rest_and_one_graphql_probe(tmp_path, message):
    calls = []

    def native(argv, **kwargs):
        calls.append("view")
        return subprocess.CompletedProcess(argv, int(now < RESET), b"", message if now < RESET else b"")

    def send(method, endpoint, headers, body, timeout):
        calls.append(endpoint)
        if endpoint == "graphql":
            assert "rateLimit" in json.loads(body)["query"]
            return gh.Response(200, {}, b'{"data":{"rateLimit":{"remaining":0,"resetAt":"2026-12-29T17:10:17Z"}}}')
        return reply(4300, START + 1800)

    for offset in (0, 135, 198, 265, 310, 311):
        now = START + offset
        client = gh.GitHubClient(cache_dir=tmp_path, env={}, runner=native, transport=send, clock=lambda now=now: now)
        view = gh.run(VIEW, client=client, capture_output=True)
        assert client.request("GET", "repos/o/r/issues").error is None
        if now < RESET:
            assert view.returncode == 75
            assert (view.github_result.reason, view.github_result.reset_at) == ("pool_exhausted", RESET)
            assert client.request("POST", "graphql", payload=READ).reset_at == RESET
        else:
            assert view.returncode == 0
    assert calls == ["view", "graphql", *(["repos/o/r/issues"] * 5), "view", "repos/o/r/issues"]


@pytest.mark.parametrize("other", [RESET - 120, RESET + 120])
def test_overlapping_windows_survive_landing_and_rest_updates(tmp_path, other):
    answers = iter(
        [
            reply(3973, other),
            reply(0, RESET),
            reply(3900, other),
            gh.Response(
                200, {}, json.dumps({"resources": {"graphql": {"remaining": 0, "reset": RESET + 1800}}}).encode()
            ),
            reply(4000, RESET + 3600),
        ]
    )
    now = START
    client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=lambda: now, transport=lambda *_: next(answers))
    enqueue = {"query": 'mutation { enqueuePullRequest(input:{pullRequestId:"PR_1"}){clientMutationId} }'}
    for payload in (READ, READ, enqueue):
        assert client.request("POST", "graphql", payload=payload).error is None
    assert client.request("GET", "rate_limit").error is None
    limited = client.request("POST", "graphql", payload=READ)
    assert (limited.reason, limited.reset_at) == ("pool_exhausted", RESET)
    now = RESET
    assert client.request("POST", "graphql", payload=READ).error is None


@pytest.mark.parametrize("message", [PRIMARY, SECONDARY, b"gh: rate limit error"])
def test_only_primary_graphql_diagnostics_probe_and_spare_rest(tmp_path, message):
    sent = []

    def send(method, endpoint, headers, body, timeout):
        sent.append(endpoint)
        return reply(3900, START + 1800)

    def native(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, b"", message)

    client = gh.GitHubClient(cache_dir=tmp_path, env={}, runner=native, transport=send, clock=lambda: START)
    failure = gh.run(VIEW, client=client, capture_output=True).github_result
    rest = client.request("GET", "repos/o/r")
    if message == PRIMARY:
        # The probe reached a different, healthy counter. Never attribute the failure to its reset.
        assert (failure.reason, failure.reset_at) == ("pool_exhausted", START + 60)
        assert rest.error is None and sent == ["graphql", "repos/o/r"]
    else:
        assert (failure.reason, rest.reason, sent) == ("secondary_hold", "secondary_hold", [])


def test_retry_after_on_probe_still_binds_landing(tmp_path):
    def native(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, b"", PRIMARY)

    def send(method, endpoint, headers, body, timeout):
        assert endpoint == "graphql"
        return gh.Response(429, {"Retry-After": "123"}, b'{"message":"You have exceeded a secondary rate limit."}')

    client = gh.GitHubClient(cache_dir=tmp_path, env={}, runner=native, transport=send, clock=lambda: START)
    failure = gh.run(VIEW, client=client, capture_output=True).github_result
    assert (failure.reason, failure.reset_at) == ("retry_after", START + 123)
    assert client.request("PUT", "repos/o/r/pulls/1/merge").reason == "retry_after"


@pytest.mark.parametrize("include", [True, False])
def test_native_api_graphql_primary_stops_only_its_window(tmp_path, include):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["api", "--include"]:
            return subprocess.CompletedProcess(argv, 0, framed, b"")
        return subprocess.CompletedProcess(argv, 1, framed if include else b"", PRIMARY.replace(b"GraphQL:", b"gh:"))

    framed = (
        f"HTTP/2.0 200 OK\nX-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: {RESET}\r\n\r\n".encode() + b'{"data":{}}'
    )
    client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=lambda: START)
    args = ["gh", "api", "graphql", "-f", "query={viewer{login}}"]
    if include:
        args.append("--include")
    failed = gh.run(args, native=True, client=client, runner=runner, capture_output=True)
    assert failed.returncode == 75
    assert (failed.github_result.reason, failed.github_result.reset_at) == ("pool_exhausted", RESET)
    assert gh.run(VIEW, client=client, runner=runner, capture_output=True).returncode == 75
    assert len(calls) == (1 if include else 2)


class Minute:
    def __init__(self, monkeypatch):
        self.now = START
        self.waits = []
        monkeypatch.setattr(gh, "time", self)
        monkeypatch.setattr(gh.github_usage, "time", self)

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        assert 0 < seconds <= 60
        self.waits.append(seconds)
        self.now += seconds


@pytest.mark.parametrize(("burst", "background"), [(134, 0), (92, 60)])
def test_incident_minute_preserves_starts_reviews_and_ordinary_reads(tmp_path, monkeypatch, burst, background):
    """Replay the two bursts. A refusal on the last unpaced call would hold the whole server."""
    clock = Minute(monkeypatch)
    arrivals = []
    limit = burst + background - 1

    def accepted():
        arrivals.append(clock.now)
        return sum(at > clock.now - 60 for at in arrivals) <= limit

    def native(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, b"", b"") if accepted() else subprocess.CompletedProcess(
            argv, 1, b"", SECONDARY
        )

    def send(*args):
        if not accepted():
            return gh.Response(403, {"Retry-After": "60"}, b'{"message":"secondary rate limit"}')
        return gh.Response(200, {}, b'{"data":{}}')

    def client():
        return gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send, runner=native)

    for index in range(background):
        monkeypatch.setenv(gh.github_usage.TASK_ENV, f"background-{index % 4}")
        assert client().request("POST", "graphql", payload=READ).error is None
    monkeypatch.setenv(gh.github_usage.TASK_ENV, "hot")

    advance = clock.sleep

    def during_wait(seconds):
        monkeypatch.setattr(clock, "sleep", advance)
        assert not clock.waits and len(arrivals) == background + 60
        before = clock.now
        assert client().request("PUT", "repos/o/r/pulls/1/merge").error is None
        assert gh.run(["gh", "pr", "review", "1"], client=client(), native=True, capture_output=True).returncode == 0
        with monkeypatch.context() as patch:
            patch.setenv(gh.github_usage.TASK_ENV, "dispatch")
            assert client().request("GET", "repos/o/r").error is None
            assert clock.now - before < 2
            patch.setenv(gh.github_usage.TASK_ENV, "ordinary")
            for _ in range(19):
                assert client().request("GET", "user").error is None
            assert clock.now == before
        advance(seconds)

    monkeypatch.setattr(clock, "sleep", during_wait)
    for _ in range(burst):
        if background:
            assert gh.run(VIEW, client=client(), native=True, timeout=None, capture_output=True).returncode == 0
        else:
            assert client().request("POST", "graphql", payload=READ, timeout=None).error is None
    assert clock.waits == ([60] if background else [60, 60])
    assert len(arrivals) == burst + background + 22


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("release", [True, False], ids=["last-slot-commits", "writer-stays-busy"])
def test_busy_writer_never_allows_an_unreserved_send(tmp_path, monkeypatch, native, release):
    """A competing 60th reservation must commit before we can find the next opening or defer."""
    clock = Minute(monkeypatch)
    sent = []

    def observe(timeout):
        sent.append((clock.now, timeout))
        with client._db() as reader:
            assert reader.execute(
                "SELECT count(*) FROM usage WHERE at=? AND status IS NULL AND outcome='sent'", (clock.now,)
            ).fetchone() == (1,)

    def send(method, endpoint, headers, body, timeout):
        observe(timeout)
        return gh.Response(200, {}, b"{}")

    def runner(argv, **kwargs):
        observe(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send, runner=runner)
    with client._db() as db:
        for _ in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 57)

    with client._db() as writer:
        writer.execute("BEGIN IMMEDIATE")
        gh.github_usage.record(writer, endpoint="GET user", status=None, now=START)
        advance = clock.sleep

        def during_retry(seconds):
            assert not sent
            if release:
                writer.commit()
            advance(seconds)

        monkeypatch.setattr(clock, "sleep", during_retry)
        with gh.time_limit(5 if release else 0.5):
            if native:
                result = gh.run(VIEW, client=client, native=True, timeout=30, capture_output=True)
            else:
                result = client.request("GET", "user", timeout=30, fresh=True)

    if release:
        assert (result.returncode == 0 if native else result.error is None)
        assert sent == [(START + 3, 2)]
    else:
        assert not sent and clock.now <= START + 0.5
        if native:
            assert result.returncode == 75
            result = result.github_result
        assert (result.error, result.reason) == ("github_rate_limited", "pacing")
        assert result.reset_at > clock.now


@pytest.mark.parametrize("native", [True, False])
def test_last_slot_is_reserved_before_io_and_wait_honours_total_deadline(tmp_path, monkeypatch, native):
    """A second client can't spend a slot in flight; waiting keeps the call timeout and honours time_limit."""
    clock = Minute(monkeypatch)
    sent = []
    with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
        for index in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=304, now=START - 57 + index / 2)
        for outcome in ("refused", "cache_hit"):
            gh.github_usage.record(db, endpoint="GET user", status=None, outcome=outcome)

    def runner(argv, **kwargs):
        sent.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    def transport(method, endpoint, headers, body, timeout):
        sent.append(timeout)
        return gh.Response(200, {}, b'{"data":{}}')

    other = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, runner=runner, transport=transport)

    def call(timeout):
        if native:
            return gh.run(VIEW, client=other, native=True, timeout=timeout, capture_output=True)
        return other.request("POST", "graphql", payload=READ, timeout=timeout)

    def in_flight(*args):
        with gh.time_limit(2):
            refused = call(None)
        if native:
            assert refused.returncode == 75
            refused = refused.github_result
        assert (refused.error, refused.reason, refused.reset_at) == ("github_rate_limited", "pacing", START + 3)
        assert not sent and not clock.waits
        return gh.Response(200, {}, b"{}")

    first = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=in_flight)
    assert first.request("GET", "user").error is None
    result = call(5)
    assert (result.returncode == 0 if native else result.error is None)
    assert clock.waits == [3] and sent == [5]
    totals = gh.github_usage.pools(tmp_path)
    assert sum(row["sent"] for row in totals) == 61
    assert sum(row["refused"] for row in totals) == 2


@pytest.mark.parametrize("native", [False, True])
def test_burst_of_110_reads_with_30s_timeout_all_arrive(tmp_path, monkeypatch, native):
    """AC-01: 110 reads with a 30s per-call timeout all wait for slots and arrive with full timeout."""
    clock = Minute(monkeypatch)
    arrivals = []
    timeouts = []

    def send(method, endpoint, headers, body, timeout):
        arrivals.append(clock.now)
        timeouts.append(timeout)
        return gh.Response(200, {}, b"{}")

    def runner(argv, **kwargs):
        arrivals.append(clock.now)
        timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send, runner=runner)
    for index in range(110):
        if native:
            res = gh.run(VIEW, client=client, native=True, timeout=30, capture_output=True)
            assert res.returncode == 0, (index, res.stderr)
        else:
            res = client.request("GET", f"repos/o/r/git/commits/{index:040x}", timeout=30, fresh=True)
            assert res.error is None, (index, res.error, res.reason)
    assert len(arrivals) == 110
    assert timeouts == [30] * 110
    assert clock.waits == [60]
    assert all(sum(t > at - 60 and t <= at for t in arrivals) <= 60 for at in arrivals)


@pytest.mark.parametrize("native", [False, True])
def test_total_deadline_fits_wait_plus_read_or_refuses_immediately(tmp_path, monkeypatch, native):
    """AC-02: time_limit bounds wait + read when wait fits and refuses immediately with pacing when it cannot."""
    clock = Minute(monkeypatch)
    sent = []

    def send(method, endpoint, headers, body, timeout):
        sent.append((clock.now, timeout))
        return gh.Response(200, {}, b"{}")

    def runner(argv, **kwargs):
        sent.append((clock.now, kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send, runner=runner)
    with client._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 50)

    def call(timeout=30):
        if native:
            return gh.run(VIEW, client=client, native=True, timeout=timeout, capture_output=True)
        return client.request("GET", "user", timeout=timeout, fresh=True)

    # Wait needed is 10s; a 5s total deadline cannot fit it -> immediate pacing refusal with reset_at = START + 10.
    with gh.time_limit(5):
        refused = call(30)
    obs = refused.github_result if native else refused
    assert (obs.error, obs.reason, obs.reset_at) == ("github_rate_limited", "pacing", START + 10)
    assert not sent and not clock.waits

    # Exact boundary (10s total deadline leaves 0s for the read) -> immediate refusal.
    with gh.time_limit(10):
        boundary = call(30)
    b_obs = boundary.github_result if native else boundary
    assert (b_obs.error, b_obs.reason, b_obs.reset_at) == ("github_rate_limited", "pacing", START + 10)
    assert not sent and not clock.waits

    # Wait fits inside 15s total deadline -> waits 10s, read gets remaining 5s (wait + read = 15s).
    with gh.time_limit(15):
        ok = call(30)
    assert (ok.returncode == 0 if native else ok.error is None)
    assert clock.waits == [10] and sent == [(START + 10, 5)]


@pytest.mark.parametrize("native", [False, True])
def test_two_same_caller_waiters_both_arrive_and_stay_within_60_per_minute(tmp_path, monkeypatch, native):
    """AC-03: two callers with the same name contend for one slot; loser waits again and both arrive <= 60/min."""
    midnight_start = int(datetime(2026, 12, 30, 23, 59, 30, tzinfo=UTC).timestamp())

    class ContendedClock:
        def __init__(self):
            self.now = float(midnight_start)
            self.waits = []
            self._lock = threading.Lock()
            self._arrived = 0
            self._first_wave = threading.Event()
            monkeypatch.setattr(gh, "time", self)
            monkeypatch.setattr(gh.github_usage, "time", self)

        def time(self):
            with self._lock:
                return self.now

        monotonic = time

        def sleep(self, seconds):
            assert 0 < seconds <= 60
            with self._lock:
                self.waits.append(seconds)
                self._arrived += 1
                if self._arrived == 2:
                    self.now += seconds
                    self._first_wave.set()
                    return
                if self._arrived > 2:
                    self.now += seconds
                    return
            assert self._first_wave.wait(timeout=5), "second contender never reached sleep"

    clock = ContendedClock()
    arrivals = [midnight_start - 58.0, *([midnight_start - 10.0] * 59)]
    timeouts = []
    arrival_lock = threading.Lock()
    with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
        for at in arrivals:
            gh.github_usage.record(db, endpoint="GET user", status=200, now=at)

    def send(method, endpoint, headers, body, timeout):
        with arrival_lock:
            arrivals.append(clock.time())
            timeouts.append(timeout)
        return gh.Response(200, {}, b"{}")

    def runner(argv, **kwargs):
        with arrival_lock:
            arrivals.append(clock.time())
            timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    start_barrier = threading.Barrier(2, timeout=5)
    results = []

    def worker(idx):
        c = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send, runner=runner)
        start_barrier.wait()
        if native:
            r = gh.run(VIEW, client=c, native=True, timeout=30, capture_output=True)
            results.append((idx, r.returncode == 0, getattr(r, "github_result", None)))
        else:
            r = c.request("GET", f"repos/o/r/issues/{idx}", timeout=30, fresh=True)
            results.append((idx, r.error is None, r))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()

    assert len(results) == 2 and all(ok for _, ok, _ in results), results
    assert timeouts == [30, 30]
    assert sorted(clock.waits) == [2, 2, 48]
    # Crossed midnight UTC (23:59:30 -> 00:00:20) and never exceeded 60 sends in any 60s window.
    assert clock.now == midnight_start + 50
    assert all(sum(at - 60 < t <= at for t in arrivals) <= 60 for at in arrivals)


def test_pacing_wait_cap_and_oversleep_release_slot(tmp_path, monkeypatch):
    """Pacing refuses with reason='pacing' once total wait exceeds its cap, and releases provisional slot on oversleep."""
    clock = Minute(monkeypatch)
    sent = []

    def send(method, endpoint, headers, body, timeout):
        sent.append(timeout)
        return gh.Response(200, {}, b"{}")

    client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
    # 1) Loser whose next wait would exceed PACE_WAIT_SECONDS (900s) is refused with reason='pacing' and free time.
    with client._db() as db:
        gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 50)
        for _ in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    advance = clock.sleep

    def steal_slot(seconds):
        advance(seconds)
        # Another caller takes each opening minute until total wait reaches 910s (> 900s cap).
        with client._db() as db:
            for _ in range(60):
                gh.github_usage.record(db, endpoint="GET user", status=200, now=clock.now)

    monkeypatch.setattr(clock, "sleep", steal_slot)
    refused = client.request("GET", "user", timeout=30, fresh=True)
    assert (refused.error, refused.reason, refused.reset_at) == ("github_rate_limited", "pacing", START + 910)
    assert clock.waits == [10, *([60] * 14)] and not sent

    # 2) Oversleeping past a total deadline deletes the provisional slot and refuses with reason='pacing'.
    clock.waits.clear()
    monkeypatch.setattr(clock, "sleep", lambda s: (clock.waits.append(s), setattr(clock, "now", clock.now + s + 10)))
    with gh.time_limit(65):
        overslept = client.request("GET", "user", timeout=30, fresh=True)
    assert (overslept.error, overslept.reason) == ("github_rate_limited", "pacing")
    assert overslept.reset_at == clock.now + 1
    assert not sent
    # Provisional slot was deleted, not left as a sent row at clock.now.
    with client._db() as db:
        provisional = db.execute("SELECT count(*) FROM usage WHERE at=? AND outcome='sent'", (clock.now,)).fetchone()[0]
    assert provisional == 0


def test_forty_pages_in_many_threads_zero_lost_and_other_caller_unblocked(tmp_path, monkeypatch):
    """AC-02/AC-04: 40 waiting pages (600 reads) in many threads lose 0 reads at <=60/min while another caller waits 0s."""
    local = threading.local()
    other_waits: list[float] = []
    other_sent_at: list[float] = []
    other_result: list[gh.Result] = []
    page_send_times: list[float] = []
    send_lock = threading.Lock()
    db_lock = threading.Lock()

    pages, reads_per_page, pool_workers = 40, 15, 7
    total_reads = pages * reads_per_page

    class CoordinatedClock:
        """Advance fake time only when every active page_proof worker is parked in sleep (no in-flight send)."""

        def __init__(self, active_workers: int):
            self.now = float(START)
            self.cond = threading.Condition()
            self.active = active_workers
            self.sleeping = 0
            self.pending_targets: list[float] = []
            self.minute1_full = False
            self.overtaken_sleeping = False
            self.other_done = False
            self.minute2_full = False
            monkeypatch.setattr(gh, "time", self)
            monkeypatch.setattr(gh.github_usage, "time", self)

        def time(self):
            with self.cond:
                local.last_wall = self.now
                return self.now

        def monotonic(self):
            with self.cond:
                return self.now

        def _maybe_advance(self):
            if self.active == 0 or self.sleeping < self.active:
                return
            if self.now == START and not self.other_done:
                return
            if self.now == START + 60 and not self.minute2_full:
                self.minute2_full = True
                self.cond.notify_all()
                return
            if self.pending_targets:
                next_now = min(self.pending_targets)
                if next_now > self.now:
                    self.now = next_now
                    self.cond.notify_all()

        def worker_done(self, *, is_overtaken: bool = False):
            with self.cond:
                self.active -= 1
                if is_overtaken:
                    self.overtaken_sleeping = True
                self._maybe_advance()
                self.cond.notify_all()

        def mark_other_done(self):
            with self.cond:
                self.other_done = True
                self._maybe_advance()
                self.cond.notify_all()

        def sleep(self, seconds):
            assert 0 < seconds <= 60
            who = getattr(local, "role", "pool")
            wall = getattr(local, "last_wall", self.now)
            target = wall + seconds
            with self.cond:
                if who == "other":
                    other_waits.append(seconds)
                    # Unblock clock advance so a broken shared-bucket query fails assertions instead of deadlocking.
                    self.other_done = True
                    self._maybe_advance()
                    assert self.cond.wait_for(lambda: self.now >= target, timeout=10), "other caller sleep stalled"
                    return
                if who == "overtaken":
                    sleeps = getattr(local, "sleeps", 0) + 1
                    local.sleeps = sleeps
                    if sleeps == 1:
                        self.sleeping += 1
                        self.overtaken_sleeping = True
                        self._maybe_advance()
                        self.cond.notify_all()
                        assert self.cond.wait_for(lambda: self.minute2_full, timeout=10), "minute 2 never filled"
                        self.sleeping -= 1
                        return
                elif wall == START and not self.minute1_full:
                    self.minute1_full = True
                    self.cond.notify_all()
                self.sleeping += 1
                self.pending_targets.append(target)
                self._maybe_advance()
                assert self.cond.wait_for(lambda: self.now >= target, timeout=10), f"sleep until {target} stalled"
                self.pending_targets.remove(target)
                self.sleeping -= 1

    clock = CoordinatedClock(active_workers=pool_workers + 1)
    monkeypatch.setattr(
        gh.github_usage,
        "caller",
        lambda: "other_program" if getattr(local, "role", "") == "other" else "page_proof",
    )
    # Serialize fixture SQLite transactions so OS scheduling delays cannot trip the 250ms best-effort fallback.
    orig_db = gh.GitHubClient._db

    @gh.contextmanager
    def _serialized_fixture_db(self, *, quick=False):
        with db_lock, orig_db(self, quick=quick) as db:
            yield db

    monkeypatch.setattr(gh.GitHubClient, "_db", _serialized_fixture_db)

    def send(method, endpoint, headers, body, timeout):
        now = clock.time()
        with send_lock:
            if getattr(local, "role", "") == "other":
                other_sent_at.append(now)
            else:
                page_send_times.append(now)
        return gh.Response(200, {}, b"{}")

    def run_other():
        local.role = "other"
        try:
            with clock.cond:
                assert clock.cond.wait_for(lambda: clock.overtaken_sleeping, timeout=10), "burst never entered pacing"
            client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
            other_result.append(client.request("GET", "repos/o/r/issues/999", timeout=30, fresh=True))
        finally:
            clock.mark_other_done()

    results: list[gh.Result] = []
    results_lock = threading.Lock()
    next_idx = iter(range(1, total_reads))
    idx_lock = threading.Lock()

    def run_overtaken():
        local.role = "overtaken"
        local.sleeps = 0
        try:
            with clock.cond:
                assert clock.cond.wait_for(lambda: clock.minute1_full, timeout=10), "minute 1 never filled"
            client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
            res = client.request("GET", "repos/o/r/commits/c0", timeout=30, fresh=True)
            with results_lock:
                results.append(res)
        finally:
            clock.worker_done(is_overtaken=True)

    def pool_worker():
        local.role = "pool"
        client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
        try:
            while True:
                with idx_lock:
                    idx = next(next_idx, None)
                if idx is None:
                    return
                res = client.request("GET", f"repos/o/r/commits/c{idx}", timeout=30, fresh=True)
                with results_lock:
                    results.append(res)
        finally:
            clock.worker_done()

    other_thread = threading.Thread(target=run_other)
    overtaken_thread = threading.Thread(target=run_overtaken)
    workers = [threading.Thread(target=pool_worker) for _ in range(pool_workers)]
    other_thread.start()
    overtaken_thread.start()
    for t in workers:
        t.start()
    for t in [*workers, overtaken_thread, other_thread]:
        t.join(timeout=30)
        assert not t.is_alive()

    lost = [r for r in results if r.error is not None]
    assert len(results) == total_reads
    assert not lost, f"lost {len(lost)} reads; first: {lost[0].error}/{lost[0].reason}"
    assert len(page_send_times) == total_reads
    assert all(sum(at - 60 < t <= at for t in page_send_times) <= gh.CALLS_PER_MINUTE for at in page_send_times)
    assert clock.now - START >= 540
    assert other_result and other_result[0].error is None
    assert other_sent_at == [START]
    assert other_waits == []


def test_caller_time_limit_still_bounds_wait_below_900s_cap(tmp_path, monkeypatch):
    """AC-03: raising PACE_WAIT_SECONDS to 900 keeps caller time_limit refusals and timeouts unchanged."""
    clock = Minute(monkeypatch)
    sent: list[tuple[float, float | None]] = []

    def send(method, endpoint, headers, body, timeout):
        sent.append((clock.now, timeout))
        return gh.Response(200, {}, b"{}")

    client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
    with client._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    # 1) Short caller limit (5s) refuses immediately when next slot is 60s away.
    with gh.time_limit(5):
        refused_short = client.request("GET", "user", timeout=30, fresh=True)
    assert (refused_short.error, refused_short.reason, refused_short.reset_at) == (
        "github_rate_limited",
        "pacing",
        START + 60,
    )
    assert clock.waits == [] and not sent

    # 2) 65s caller limit sleeps once for 60s, then refuses if slot is stolen instead of waiting up to 900s.
    advance = clock.sleep

    def steal_at_minute_two(seconds):
        advance(seconds)
        with client._db() as db:
            for _ in range(60):
                gh.github_usage.record(db, endpoint="GET user", status=200, now=clock.now)

    monkeypatch.setattr(clock, "sleep", steal_at_minute_two)
    with gh.time_limit(65):
        refused_limit = client.request("GET", "user", timeout=30, fresh=True)
    assert (refused_limit.error, refused_limit.reason, refused_limit.reset_at) == (
        "github_rate_limited",
        "pacing",
        START + 120,
    )
    assert clock.waits == [60] and not sent

    # 3) Caller limit (75s) that fits a 60s wait sends with the remaining 15s timeout.
    clock.waits.clear()
    monkeypatch.setattr(clock, "sleep", advance)
    with gh.time_limit(75):
        ok = client.request("GET", "user", timeout=30, fresh=True)
    assert ok.error is None
    assert clock.waits == [60] and sent == [(START + 120, 15)]

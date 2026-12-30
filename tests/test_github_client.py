"""One exhausted GraphQL window must never stop unrelated requests."""

import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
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
                self.now += seconds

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
    assert sorted(clock.waits) == [2, 48]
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
    # 1) Loser whose second wait would exceed PACE_STALL_SECONDS (65s) without queue progress is refused with pacing.
    with client._db() as db:
        gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 50)
        for _ in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    advance = clock.sleep

    def steal_slot(seconds):
        advance(seconds)
        # Another caller takes the slot that just opened at START + 10; next slot is START + 60 (+50s, total 60s).
        # Fill 60 rows at START + 10 so the next slot is START + 70 (total wait 70s > 65s cap).
        with client._db() as db:
            for _ in range(60):
                gh.github_usage.record(db, endpoint="GET user", status=200, now=clock.now)

    monkeypatch.setattr(clock, "sleep", steal_slot)
    refused = client.request("GET", "user", timeout=30, fresh=True)
    assert (refused.error, refused.reason, refused.reset_at) == ("github_rate_limited", "pacing", START + 70)
    assert clock.waits == [10] and not sent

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
    """AC-01/AC-02/AC-04: 40 pages in 8x4 threads lose 0 reads over many minutes; another caller waits 0s."""
    local_caller = threading.local()
    monkeypatch.setattr(gh.github_usage, "caller", lambda: getattr(local_caller, "name", "page_proof"))
    pace_started = threading.Event()
    other_done = threading.Event()
    other_waits: list[float] = []
    other_results: list[gh.Result] = []

    class SharedFakeClock:
        def __init__(self):
            self.now = float(START)
            self._lock = threading.Lock()
            monkeypatch.setattr(gh, "time", self)
            monkeypatch.setattr(gh.github_usage, "time", self)

        def time(self):
            with self._lock:
                return self.now

        monotonic = time

        def sleep(self, seconds):
            assert 0 < seconds <= 60
            start = self.time()
            who = getattr(local_caller, "name", "page_proof")
            if who == "other_program":
                other_waits.append(seconds)
            elif not pace_started.is_set():
                pace_started.set()
                assert other_done.wait(timeout=5), "other caller did not finish while page_proof waited"
            self.advance_to(start + seconds)

        def advance_to(self, target):
            with self._lock:
                if target > self.now:
                    self.now = target

    clock = SharedFakeClock()
    arrivals: list[float] = []
    timeouts: list[float | None] = []
    lock = threading.Lock()

    def send(method, endpoint, headers, body, timeout):
        if getattr(local_caller, "name", "page_proof") == "page_proof":
            with lock:
                arrivals.append(clock.time())
                timeouts.append(timeout)
                clock.advance_to(clock.time() + 0.05)
        return gh.Response(200, {}, b"{}")

    def other_reader():
        local_caller.name = "other_program"
        assert pace_started.wait(timeout=5), "page_proof never entered pacing wait"
        before = clock.time()
        other_client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
        res = other_client.request("GET", "repos/o/r/issues/1", timeout=30, fresh=True)
        other_results.append((res, clock.time() - before))
        other_done.set()

    other_thread = threading.Thread(target=other_reader)
    other_thread.start()

    reads_per_page = 15
    total_pages = 40

    def check_page(page_idx):
        local_caller.name = "page_proof"
        client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)

        def fetch_file(file_idx):
            local_caller.name = "page_proof"
            return client.request(
                "GET", f"repos/o/r/contents/p{page_idx}/f{file_idx}?ref={'a' * 40}", timeout=30, fresh=True
            )

        with ThreadPoolExecutor(max_workers=2) as file_pool:
            return list(file_pool.map(fetch_file, range(reads_per_page)))

    with ThreadPoolExecutor(max_workers=40) as page_pool:
        all_results = [res for page_res in page_pool.map(check_page, range(total_pages)) for res in page_res]

    pace_started.set()
    other_thread.join(timeout=10)
    assert not other_thread.is_alive()

    lost = [r for r in all_results if r.error is not None]
    assert lost == [], f"lost {len(lost)} of {len(all_results)} reads, first={lost[0]}"
    assert len(arrivals) == total_pages * reads_per_page
    assert timeouts == [30] * (total_pages * reads_per_page)
    with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
        recorded = [
            row[0]
            for row in db.execute(
                "SELECT at FROM usage WHERE caller='page_proof' AND outcome='sent' ORDER BY at"
            ).fetchall()
        ]
    assert len(recorded) == total_pages * reads_per_page
    assert all(sum(at - 60 < t <= at for t in recorded) <= 60 for at in recorded)
    assert len(other_results) == 1
    other_res, other_elapsed = other_results[0]
    assert other_res.error is None
    assert other_waits == [] and other_elapsed == 0.0


def test_fifo_order_prevents_indefinite_overtaking(tmp_path, monkeypatch):
    """AC-01: a queued waiter is served first-come, first-served and cannot be overtaken by later arrivals."""
    head_sleeping = threading.Event()
    release_head = threading.Event()

    class GateClock:
        def __init__(self):
            self.now = float(START)
            self._lock = threading.Lock()
            monkeypatch.setattr(gh, "time", self)
            monkeypatch.setattr(gh.github_usage, "time", self)

        def time(self):
            with self._lock:
                return self.now

        monotonic = time

        def sleep(self, seconds):
            assert 0 < seconds <= 60
            if not head_sleeping.is_set():
                head_sleeping.set()
                assert release_head.wait(timeout=5), "head sleep was never released"
            with self._lock:
                self.now += seconds

    clock = GateClock()
    with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    granted: list[tuple[str, float]] = []
    grant_lock = threading.Lock()

    def send(method, endpoint, headers, body, timeout):
        with grant_lock:
            granted.append((endpoint.rsplit("/", 1)[-1], clock.time()))
        return gh.Response(200, {}, b"{}")

    def run_call(label):
        client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
        res = client.request("GET", f"repos/o/r/issues/{label}", timeout=30, fresh=True)
        assert res.error is None, (label, res.error, res.reason)

    head = threading.Thread(target=run_call, args=("head",))
    head.start()
    assert head_sleeping.wait(timeout=5)

    # Enqueue early_waiter directly behind head, wait until it is registered in the queue, then flood 65 later arrivals.
    early = threading.Thread(target=run_call, args=("early",))
    early.start()
    key = (str(tmp_path.resolve()), gh.github_usage.caller())
    deadline = threading.Event()
    for _ in range(500):
        with gh._PACE_LOCK:
            q = gh._PACE_QUEUES.get(key)
            if q is not None and len(q.waiters) >= 2:
                break
        deadline.wait(0.002)
    else:
        pytest.fail("early waiter did not enter FIFO queue behind head")

    later_threads = [threading.Thread(target=run_call, args=(f"late-{i}",)) for i in range(65)]
    for t in later_threads:
        t.start()
    for _ in range(500):
        with gh._PACE_LOCK:
            q = gh._PACE_QUEUES.get(key)
            if q is not None and len(q.waiters) >= 67:
                break
        deadline.wait(0.002)

    release_head.set()
    for t in (head, early, *later_threads):
        t.join(timeout=10)
        assert not t.is_alive()

    names = [name for name, _ in granted]
    times = dict(granted)
    assert len(granted) == 67
    assert names[0] == "head"
    assert names[1] == "early"
    # Early waiter got a minute-2 slot (START + 60) rather than being pushed to minute 3 (START + 120).
    assert times["early"] == START + 60


def test_queued_waiters_honour_time_limit_stall_github_hold_and_landing_bypass(tmp_path, monkeypatch):
    """AC-01: wait ends on caller time_limit, stalled queue, or GitHub hold; lazy landing bypasses queue."""
    head_sleeping = threading.Event()
    release_head = threading.Event()
    inject_hold = threading.Event()

    class HoldClock:
        def __init__(self):
            self.now = float(START)
            self._lock = threading.Lock()
            monkeypatch.setattr(gh, "time", self)
            monkeypatch.setattr(gh.github_usage, "time", self)

        def time(self):
            with self._lock:
                return self.now

        monotonic = time

        def sleep(self, seconds):
            if not head_sleeping.is_set():
                head_sleeping.set()
                assert release_head.wait(timeout=5)
            with self._lock:
                self.now += seconds
            if inject_hold.is_set():
                with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
                    gh._store_budget(db, gh.GitHubClient(cache_dir=tmp_path, env={}).scope, "retry_after", 0, int(self.now) + 120, now=self.now)

    clock = HoldClock()
    with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    sent: list[str] = []

    def send(method, endpoint, headers, body, timeout):
        sent.append(endpoint)
        return gh.Response(200, {}, b'{"data":{}}')

    head_res: list[gh.Result] = []
    follower_res: list[gh.Result] = []

    def run_into(target, path):
        c = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
        target.append(c.request("GET", path, timeout=30, fresh=True))

    head = threading.Thread(target=run_into, args=(head_res, "repos/o/r/issues/1"))
    head.start()
    assert head_sleeping.wait(timeout=5)

    # 1) Caller with tight time_limit refuses immediately without blocking behind head.
    tight_client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
    with gh.time_limit(5):
        tight = tight_client.request("GET", "repos/o/r/issues/2", timeout=30, fresh=True)
    assert (tight.error, tight.reason, tight.reset_at) == ("github_rate_limited", "pacing", START + 60)

    # 2) Lazy landing GraphQL mutation bypasses the queue immediately without waiting.
    enqueue = b'{"query":"mutation { enqueuePullRequest(input:{pullRequestId:\\"PR_1\\"}){clientMutationId} }"}'
    landing = tight_client.request("POST", "graphql", payload=gh._DeferredBody(enqueue), timeout=30)
    assert landing.error is None
    assert sent == ["graphql"]

    # 3) Queue a follower behind head, inject a GitHub Retry-After hold when head wakes -> both stop with retry_after.
    follower = threading.Thread(target=run_into, args=(follower_res, "repos/o/r/issues/3"))
    follower.start()
    key = (str(tmp_path.resolve()), gh.github_usage.caller())
    wait_ev = threading.Event()
    for _ in range(500):
        with gh._PACE_LOCK:
            q = gh._PACE_QUEUES.get(key)
            if q is not None and len(q.waiters) >= 2:
                break
        wait_ev.wait(0.002)

    inject_hold.set()
    release_head.set()
    head.join(timeout=10)
    follower.join(timeout=10)
    assert not head.is_alive() and not follower.is_alive()
    assert (head_res[0].error, head_res[0].reason) == ("github_rate_limited", "retry_after")
    assert (follower_res[0].error, follower_res[0].reason) == ("github_rate_limited", "retry_after")
    assert sent == ["graphql"]

    # 4) Stalled queue (no progress for >= PACE_STALL_SECONDS): head and queued follower both refuse without a second 65s wait.
    stalled_dir = tmp_path / "stalled"
    stall_head_sleeping = threading.Event()
    stall_release = threading.Event()
    stall_waits: list[float] = []

    class StallClock:
        def __init__(self):
            self.now = float(START)
            self._lock = threading.Lock()
            monkeypatch.setattr(gh, "time", self)
            monkeypatch.setattr(gh.github_usage, "time", self)

        def time(self):
            with self._lock:
                return self.now

        monotonic = time

        def sleep(self, seconds):
            stall_waits.append(seconds)
            if not stall_head_sleeping.is_set():
                stall_head_sleeping.set()
                assert stall_release.wait(timeout=5)
            with self._lock:
                self.now += seconds
                now = self.now
            # Another process fills all 60 slots at START + 10 so this queue makes zero progress for 70s >= 65s.
            with gh.GitHubClient(cache_dir=stalled_dir)._db() as db:
                for _ in range(60):
                    gh.github_usage.record(db, endpoint="GET user", status=200, now=now)

    stall_clock = StallClock()
    with gh.GitHubClient(cache_dir=stalled_dir)._db() as db:
        gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 50)
        for _ in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    stall_head_res: list[gh.Result] = []
    stall_follower_res: list[gh.Result] = []

    def run_stall(target, path):
        c = gh.GitHubClient(cache_dir=stalled_dir, env={}, clock=stall_clock.time, transport=send)
        target.append(c.request("GET", path, timeout=30, fresh=True))

    s_head = threading.Thread(target=run_stall, args=(stall_head_res, "repos/o/r/issues/10"))
    s_head.start()
    assert stall_head_sleeping.wait(timeout=5)

    s_follower = threading.Thread(target=run_stall, args=(stall_follower_res, "repos/o/r/issues/11"))
    s_follower.start()
    stall_key = (str(stalled_dir.resolve()), gh.github_usage.caller())
    for _ in range(500):
        with gh._PACE_LOCK:
            q = gh._PACE_QUEUES.get(stall_key)
            if q is not None and len(q.waiters) >= 2:
                break
        wait_ev.wait(0.002)

    stall_release.set()
    s_head.join(timeout=10)
    s_follower.join(timeout=10)
    assert not s_head.is_alive() and not s_follower.is_alive()
    assert (stall_head_res[0].error, stall_head_res[0].reason, stall_head_res[0].reset_at) == (
        "github_rate_limited", "pacing", START + 70
    )
    assert (stall_follower_res[0].error, stall_follower_res[0].reason, stall_follower_res[0].reset_at) == (
        "github_rate_limited", "pacing", START + 70
    )
    assert stall_waits == [10]

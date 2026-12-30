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

    both_sleeping = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()
    first_sent = threading.Event()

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

        def set_now(self, value):
            with self._lock:
                self.now = float(value)

        def sleep(self, seconds):
            assert 0 < seconds <= 60
            with self._lock:
                self.waits.append(seconds)
                if len(self.waits) == 2:
                    both_sleeping.set()
            gate = release_first if seconds <= 2 else release_second
            assert gate.wait(timeout=5), f"sleep({seconds}) gate was never released"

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
            first_sent.set()
        return gh.Response(200, {}, b"{}")

    def runner(argv, **kwargs):
        with arrival_lock:
            arrivals.append(clock.time())
            timeouts.append(kwargs["timeout"])
            first_sent.set()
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
    assert both_sleeping.wait(timeout=5)
    clock.set_now(midnight_start + 2)
    release_first.set()
    assert first_sent.wait(timeout=5)
    clock.set_now(midnight_start + 50)
    release_second.set()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()

    assert len(results) == 2 and all(ok for _, ok, _ in results), results
    assert timeouts == [30, 30]
    assert sorted(clock.waits) == [2, 50]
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
            who = getattr(local_caller, "name", "page_proof")
            if who == "other_program":
                other_waits.append(seconds)
            elif not other_done.is_set():
                pace_started.set()
                assert other_done.wait(timeout=5), "other caller did not finish while page_proof waited"
            with self._lock:
                target = self.now + seconds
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
    """AC-01: earlier queued waiters reserve slots before later arrivals across burst and staggered openings."""
    head_sleeping = threading.Event()
    early_sleeping = threading.Event()
    all_late_sleeping = threading.Event()
    all_min3_sleeping = threading.Event()
    s2_sleeping = threading.Event()
    release_late = threading.Event()
    release_early = threading.Event()
    release_min3 = threading.Event()
    local_role = threading.local()

    class GateClock:
        def __init__(self):
            self.now = float(START)
            self._lock = threading.Lock()
            self.late_first_sleeps = 0
            self.late_second_sleeps = 0
            monkeypatch.setattr(gh, "time", self)
            monkeypatch.setattr(gh.github_usage, "time", self)

        def time(self):
            with self._lock:
                return self.now

        monotonic = time

        def set_now(self, value):
            with self._lock:
                self.now = float(value)

        def sleep(self, seconds):
            assert 0 < seconds <= 60
            role = getattr(local_role, "name", "late")
            sleeps = getattr(local_role, "sleeps", 0) + 1
            local_role.sleeps = sleeps
            if role == "head":
                head_sleeping.set()
                assert release_early.wait(timeout=5), "head sleep was never released"
            elif role == "early":
                early_sleeping.set()
                assert release_early.wait(timeout=5), "early sleep was never released"
            elif role == "stagger_second":
                s2_sleeping.set()
                assert release_late.wait(timeout=5), "stagger second sleep was never released"
            elif sleeps == 1:
                with self._lock:
                    self.late_first_sleeps += 1
                    if self.late_first_sleeps == 65:
                        all_late_sleeping.set()
                assert release_late.wait(timeout=5), "late minute-2 sleep was never released"
            else:
                with self._lock:
                    self.late_second_sleeps += 1
                    if self.late_second_sleeps == 7:
                        all_min3_sleeping.set()
                assert release_min3.wait(timeout=5), "late minute-3 sleep was never released"

    clock = GateClock()
    # 1) Burst opening: 60 slots full at START; head + early queue before 65 later arrivals.
    with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    def send(method, endpoint, headers, body, timeout):
        return gh.Response(200, {}, b"{}")

    def run_call(role, label, path_prefix="repos/o/r/issues"):
        local_role.name = role
        local_role.sleeps = 0
        client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
        res = client.request("GET", f"{path_prefix}/{label}", timeout=30, fresh=True)
        assert res.error is None, (role, label, res.error, res.reason)

    head = threading.Thread(target=run_call, args=("head", "1", "repos/o/r/issues"))
    head.start()
    assert head_sleeping.wait(timeout=5)

    early = threading.Thread(target=run_call, args=("early", "1", "repos/o/r/pulls"))
    early.start()
    assert early_sleeping.wait(timeout=5)

    later_threads = [threading.Thread(target=run_call, args=("late", f"b{i}", "repos/o/r/branches")) for i in range(65)]
    for t in later_threads:
        t.start()
    # Wait until all 65 late readers have actually entered their first sleep gate before opening minute 2.
    assert all_late_sleeping.wait(timeout=5)

    # Minute 2 opens: release all 65 late threads FIRST while head & early stay parked.
    # At most 58 late threads can take minute-2 slots; the other 7 must reach their minute-3 sleep gate.
    clock.set_now(START + 60)
    release_late.set()
    assert all_min3_sleeping.wait(timeout=5)

    # Now wake head and early at START + 60: both immediately claim their 2 reserved minute-2 slots.
    release_early.set()
    head.join(timeout=10)
    early.join(timeout=10)
    assert not head.is_alive() and not early.is_alive()

    # Minute 3 opens: remaining 7 late threads finish at START + 120.
    clock.set_now(START + 120)
    release_min3.set()
    for t in later_threads:
        t.join(timeout=10)
        assert not t.is_alive()

    # Verify directly from SQLite usage reservations (independent of transport scheduling after _pace returns).
    with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
        rows = db.execute(
            "SELECT endpoint, at FROM usage WHERE endpoint!='GET user' AND outcome='sent' ORDER BY rowid"
        ).fetchall()
    assert len(rows) == 67
    by_endpoint = {}
    for ep, at in rows:
        by_endpoint.setdefault(ep, []).append(at)
    assert by_endpoint["GET repos/:repo/issues/:n"] == [START + 60]
    assert by_endpoint["GET repos/:repo/pulls/:n"] == [START + 60]
    branch_times = by_endpoint["GET repos/:repo/branches/:ref"]
    assert len(branch_times) == 65
    assert sum(t == START + 60 for t in branch_times) == 58
    assert sum(t == START + 120 for t in branch_times) == 7

    # 2) Staggered 1-slot opening: head reserves the single START + 2 slot; follower reserves START + 50.
    stagger_dir = tmp_path / "stagger"
    head_sleeping.clear()
    s2_sleeping.clear()
    release_early.clear()
    release_late.clear()
    clock.set_now(START)
    with gh.GitHubClient(cache_dir=stagger_dir)._db() as db:
        gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 58)
        for _ in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 10)

    def run_stagger(role, ep):
        local_role.name = role
        local_role.sleeps = 0
        c = gh.GitHubClient(cache_dir=stagger_dir, env={}, clock=clock.time, transport=send)
        assert c.request("GET", ep, timeout=30, fresh=True).error is None

    s1 = threading.Thread(target=run_stagger, args=("head", "repos/o/r/issues/1"))
    s1.start()
    assert head_sleeping.wait(timeout=5)
    s2 = threading.Thread(target=run_stagger, args=("stagger_second", "repos/o/r/pulls/1"))
    s2.start()
    assert s2_sleeping.wait(timeout=5)
    clock.set_now(START + 2)
    release_early.set()
    s1.join(timeout=10)
    assert not s1.is_alive()
    clock.set_now(START + 50)
    release_late.set()
    s2.join(timeout=10)
    assert not s2.is_alive()
    with gh.GitHubClient(cache_dir=stagger_dir)._db() as db:
        stagger_rows = db.execute(
            "SELECT endpoint, at FROM usage WHERE endpoint!='GET user' AND outcome='sent' ORDER BY rowid"
        ).fetchall()
    assert stagger_rows == [
        ("GET repos/:repo/issues/:n", START + 2),
        ("GET repos/:repo/pulls/:n", START + 50),
    ]


def test_cross_process_fifo_prevents_second_process_starving_earlier_waiter(tmp_path, monkeypatch):
    """F1 / AC-01: two separate processes with the same caller share FIFO order in SQLite cache."""
    import sys

    clock_file = tmp_path / "clock.txt"
    clock_file.write_text(str(float(START)), encoding="utf-8")
    env = {**gh.os.environ, gh.github_usage.TASK_ENV: "shared-caller-proc"}
    monkeypatch.setenv(gh.github_usage.TASK_ENV, "shared-caller-proc")

    # Helper executed in a real second OS process using the same cache_dir, caller, and shared fake clock file.
    child_code = """
import json, sys
from pathlib import Path
from lu_machinery.common import github_client as gh

cache_dir, clock_path, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
gh.github_usage.caller = lambda: "shared-caller-proc"

class FileClock:
    def time(self):
        return float(clock_path.read_text(encoding="utf-8").strip())
    monotonic = time
    def sleep(self, seconds):
        now = self.time()
        clock_path.write_text(str(now + seconds), encoding="utf-8")

fc = FileClock()
gh.time = fc
gh.github_usage.time = fc
sent = []
def send(method, endpoint, headers, body, timeout):
    sent.append((endpoint, fc.time()))
    return gh.Response(200, {}, b"{}")

client = gh.GitHubClient(cache_dir=cache_dir, env={}, clock=fc.time, transport=send)
if mode == "one_read":
    res = client.request("GET", "repos/o/r/pulls/1", timeout=30, fresh=True)
    print(json.dumps({"error": res.error, "reason": res.reason, "sent": sent}))
elif mode == "flood60":
    errors = []
    for i in range(60):
        res = client.request("GET", f"repos/o/r/branches/b{i}", timeout=30, fresh=True)
        if res.error is not None:
            errors.append((i, res.error, res.reason))
    print(json.dumps({"errors": errors, "count": len(sent), "times": [t for _, t in sent]}))
"""
    monkeypatch.setattr(gh.github_usage, "caller", lambda: "shared-caller-proc")

    # 1) Single slot opens at START + 2: Process A queues first, Process B runs at START + 2 and cannot steal it.
    dir1 = tmp_path / "single"
    with gh.GitHubClient(cache_dir=dir1)._db() as db:
        gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 58)
        for _ in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 10)

    a_sleeping = threading.Event()
    a_release = threading.Event()

    class ProcAClock:
        def time(self):
            return float(clock_file.read_text(encoding="utf-8").strip())

        monotonic = time

        def sleep(self, seconds):
            start = self.time()
            if not a_sleeping.is_set():
                a_sleeping.set()
                assert a_release.wait(timeout=10)
            cur = self.time()
            if start + seconds > cur:
                clock_file.write_text(str(start + seconds), encoding="utf-8")

    p_clock = ProcAClock()
    monkeypatch.setattr(gh, "time", p_clock)
    monkeypatch.setattr(gh.github_usage, "time", p_clock)
    a_res: list[gh.Result] = []
    a_sent: list[float] = []

    def send_a(*_args):
        a_sent.append(p_clock.time())
        return gh.Response(200, {}, b"{}")

    t_a = threading.Thread(
        target=lambda: a_res.append(
            gh.GitHubClient(cache_dir=dir1, env={}, clock=p_clock.time, transport=send_a).request(
                "GET", "repos/o/r/issues/1", timeout=30, fresh=True
            )
        )
    )
    t_a.start()
    assert a_sleeping.wait(timeout=5)

    # Advance fake clock to START + 2; launch real second OS process BEFORE Process A wakes.
    clock_file.write_text(str(float(START + 2)), encoding="utf-8")
    proc_b = subprocess.run(
        [sys.executable, "-c", child_code, str(dir1), str(clock_file), "one_read"],
        env=env, capture_output=True, text=True, check=True, timeout=15,
    )
    b_out = json.loads(proc_b.stdout)
    assert b_out["error"] is None
    # Process B could not steal Process A's START + 2 slot; Process B slept until START + 50.
    assert b_out["sent"] == [["repos/o/r/pulls/1", START + 50]]

    # Process A wakes and takes its slot (even after clock advanced, Process A is never refused).
    a_release.set()
    t_a.join(timeout=10)
    assert not t_a.is_alive()
    assert a_res[0].error is None

    # 2) Full 60-read flood from second OS process at START + 60 cannot starve earlier Process A waiter.
    dir2 = tmp_path / "flood"
    clock_file.write_text(str(float(START)), encoding="utf-8")
    with gh.GitHubClient(cache_dir=dir2)._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)
    a_sleeping.clear()
    a_release.clear()
    a_res.clear()
    a_sent.clear()

    t_a2 = threading.Thread(
        target=lambda: a_res.append(
            gh.GitHubClient(cache_dir=dir2, env={}, clock=p_clock.time, transport=send_a).request(
                "GET", "repos/o/r/issues/2", timeout=30, fresh=True
            )
        )
    )
    t_a2.start()
    assert a_sleeping.wait(timeout=5)

    # Advance fake clock to START + 60; real second OS process floods 60 reads before Process A wakes.
    clock_file.write_text(str(float(START + 60)), encoding="utf-8")
    proc_b2 = subprocess.run(
        [sys.executable, "-c", child_code, str(dir2), str(clock_file), "flood60"],
        env=env, capture_output=True, text=True, check=True, timeout=15,
    )
    b2_out = json.loads(proc_b2.stdout)
    assert b2_out["errors"] == [] and b2_out["count"] == 60
    # Second process could only take 59 slots at START + 60; its 60th read had to wait until START + 120.
    assert sum(t == START + 60 for t in b2_out["times"]) == 59
    assert sum(t >= START + 120 for t in b2_out["times"]) == 1

    # Reset clock to START + 60 and wake Process A: Process A immediately gets the 60th slot of minute 2!
    clock_file.write_text(str(float(START + 60)), encoding="utf-8")
    a_release.set()
    t_a2.join(timeout=10)
    assert not t_a2.is_alive()
    assert a_res[0].error is None and a_sent == [START + 60]


def test_released_reservations_admit_timed_follower_immediately(tmp_path, monkeypatch):
    """F4 / AC-03: releasing failed reservations admits a short time_limit follower without stale refusal."""
    head_sleeping = threading.Event()
    release_head = threading.Event()

    class ParkClock:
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
            start = self.time()
            if not head_sleeping.is_set():
                head_sleeping.set()
                assert release_head.wait(timeout=5)
            with self._lock:
                if start + seconds > self.now:
                    self.now = start + seconds

    clock = ParkClock()
    seed_client = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time)
    slots = []
    with seed_client._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=None, now=START)
            slots.append((db.execute("SELECT last_insert_rowid()").fetchone()[0], START))

    sent = []

    def send(method, endpoint, headers, body, timeout):
        sent.append((endpoint, timeout))
        return gh.Response(200, {}, b"{}")

    head_res: list[gh.Result] = []
    head = threading.Thread(
        target=lambda: head_res.append(
            gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send).request(
                "GET", "repos/o/r/issues/1", timeout=30, fresh=True
            )
        )
    )
    head.start()
    assert head_sleeping.wait(timeout=5)

    # Release 1 reservation (59 active): a fresh short time_limit caller uses live free capacity immediately (F6),
    # whereas a second short time_limit caller sees 60 active again and refuses immediately.
    seed_client._count("GET user", 599, pool="core", slot=slots[0])
    follower = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=send)
    with gh.time_limit(5):
        ok_one = follower.request("GET", "repos/o/r/issues/2", timeout=30, fresh=True)
    assert ok_one.error is None
    with gh.time_limit(5):
        refused = follower.request("GET", "repos/o/r/issues/3", timeout=30, fresh=True)
    assert (refused.error, refused.reason, refused.reset_at) == ("github_rate_limited", "pacing", START + 60)

    # Release 2 more reservations (58 active): room exists for both head and timed follower -> succeeds immediately (F4).
    seed_client._count("GET user", 599, pool="core", slot=slots[1])
    seed_client._count("GET user", 599, pool="core", slot=slots[2])
    with gh.time_limit(5):
        ok_two = follower.request("GET", "repos/o/r/issues/4", timeout=30, fresh=True)
    assert ok_two.error is None
    assert sent == [("repos/o/r/issues/2", 30), ("repos/o/r/issues/4", 30)]

    release_head.set()
    head.join(timeout=10)
    assert not head.is_alive()
    assert head_res[0].error is None


def test_pace_queue_keeps_cache_sqlite_schema_exact_for_maintenance(tmp_path, monkeypatch):
    """F9: pacing uses sibling pace.sqlite3, preserves cache.sqlite3 schema, and isolates cache corruption."""
    from lu_machinery.maintenance import github_cache

    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(gh, "_cache_directory", lambda: cache_dir)
    clock = Minute(monkeypatch)
    client = gh.GitHubClient(
        cache_dir=cache_dir,
        env={},
        clock=clock.time,
        transport=lambda *_: gh.Response(200, {"X-RateLimit-Remaining": "499", "X-RateLimit-Reset": str(START + 3600)}, b'{"ok":true}'),
    )
    assert client.request("GET", "repos/o/r/issues/1").value == {"ok": True}
    with client._db() as db:
        github_cache._schema(db)
        db.execute("INSERT INTO cache VALUES('deleted','payload',zeroblob(2097152),'invalid',NULL)")
        db.execute("DELETE FROM cache WHERE scope='deleted'")
    assert (cache_dir / "pace.sqlite3").is_file()
    result = github_cache.maintain(apply=True)
    assert result.get("reason") != "wrong_schema", result

    # F9: corrupting cache.sqlite3 while pace.sqlite3 holds a live ticket must NOT set aside pace.sqlite3.
    with client._pace_db() as pace_db:
        pace_db.execute("INSERT INTO pace_queue(caller, expires) VALUES(?, ?)", (gh.github_usage.caller(), START + 120))
    (cache_dir / "cache.sqlite3").write_bytes(b"not a sqlite database" * 32)
    recovery_client = gh.GitHubClient(
        cache_dir=cache_dir,
        env={},
        clock=clock.time,
        transport=lambda *_: gh.Response(200, {}, b"{}"),
    )
    assert recovery_client.request("GET", "repos/o/r/issues/2", fresh=True).error is None
    assert not (cache_dir / "pace.sqlite3.corrupt").exists()
    with gh._open_cache(cache_dir / "pace.sqlite3") as pace_db:
        assert pace_db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert pace_db.execute("SELECT count(*) FROM pace_queue").fetchone()[0] == 1


def test_long_deadline_respects_fifo_and_short_deadline_uses_live_slot_timing(tmp_path, monkeypatch):
    """F7/F8: time_limit>=100s cannot steal a queued reader's reserved slot; time_limit<100s uses live slot timing."""
    # 1) F7: 60 sends at START; earlier untimed reader queues. At START + 60, 59 later reads take unreserved slots,
    # and a later read under time_limit(170) cannot take the 60th reserved slot; earlier reader claims it at START + 60.
    f7_dir = tmp_path / "f7"
    early_sleeping = threading.Event()
    long_sleeping = threading.Event()
    release_early = threading.Event()
    release_long = threading.Event()
    role = threading.local()

    class F7Clock:
        def __init__(self):
            self.now = float(START)
            self._lock = threading.Lock()
            monkeypatch.setattr(gh, "time", self)
            monkeypatch.setattr(gh.github_usage, "time", self)

        def time(self):
            with self._lock:
                return self.now

        monotonic = time

        def set_now(self, value):
            with self._lock:
                self.now = float(value)

        def sleep(self, seconds):
            assert 0 < seconds <= 60
            who = getattr(role, "name", "")
            if who == "early":
                early_sleeping.set()
                assert release_early.wait(timeout=5)
            elif who == "long":
                long_sleeping.set()
                assert release_long.wait(timeout=5)

    clock = F7Clock()
    with gh.GitHubClient(cache_dir=f7_dir)._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    def send(method, endpoint, headers, body, timeout):
        return gh.Response(200, {}, b"{}")

    early_res: list[gh.Result] = []
    long_res: list[gh.Result] = []

    def run_early():
        role.name = "early"
        c = gh.GitHubClient(cache_dir=f7_dir, env={}, clock=clock.time, transport=send)
        early_res.append(c.request("GET", "repos/o/r/issues/1", timeout=30, fresh=True))

    t_early = threading.Thread(target=run_early)
    t_early.start()
    assert early_sleeping.wait(timeout=5)

    # Minute 2 opens: 59 later ordinary reads take the 59 unreserved slots.
    clock.set_now(START + 60)
    later = gh.GitHubClient(cache_dir=f7_dir, env={}, clock=clock.time, transport=send)
    for i in range(59):
        assert later.request("GET", f"repos/o/r/branches/b{i}", timeout=30, fresh=True).error is None

    # Now a later reader with time_limit(170) arrives: it must NOT steal the 60th slot reserved for early.
    def run_long():
        role.name = "long"
        c = gh.GitHubClient(cache_dir=f7_dir, env={}, clock=clock.time, transport=send)
        with gh.time_limit(170):
            long_res.append(c.request("GET", "repos/o/r/pulls/1", timeout=30, fresh=True))

    t_long = threading.Thread(target=run_long)
    t_long.start()
    assert long_sleeping.wait(timeout=5)

    # Wake early at START + 60: early immediately gets its reserved 60th slot of minute 2.
    release_early.set()
    t_early.join(timeout=10)
    assert not t_early.is_alive()
    assert early_res[0].error is None

    # Minute 3 opens at START + 120: long-deadline reader succeeds within its 170s limit.
    clock.set_now(START + 120)
    release_long.set()
    t_long.join(timeout=10)
    assert not t_long.is_alive()
    assert long_res[0].error is None

    # 2) F8: 60 staggered sends (1st opens in 2s, 2nd in 50s) with an earlier queued ticket.
    # A fresh time_limit(5) reader uses live slot timing: sleeps 2s and sends with 3s left.
    f8_dir = tmp_path / "f8"
    f8_clock = Minute(monkeypatch)
    f8_sent: list[tuple[float, float | None]] = []

    def f8_send(method, endpoint, headers, body, timeout):
        f8_sent.append((f8_clock.now, timeout))
        return gh.Response(200, {}, b"{}")

    f8_client = gh.GitHubClient(cache_dir=f8_dir, env={}, clock=f8_clock.time, transport=f8_send)
    with f8_client._db() as db:
        gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 58)
        for _ in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 10)
    with f8_client._pace_db() as pace_db:
        pace_db.execute("CREATE TABLE IF NOT EXISTS pace_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, caller TEXT, expires REAL)")
        pace_db.execute("INSERT INTO pace_queue(caller, expires) VALUES(?, ?)", (gh.github_usage.caller(), START + 120))

    with gh.time_limit(5):
        ok_short = f8_client.request("GET", "repos/o/r/issues/99", timeout=30, fresh=True)
    assert ok_short.error is None
    assert f8_clock.waits == [2]
    assert f8_sent == [(START + 2, 3)]


def test_queued_waiters_honour_time_limit_stall_github_hold_and_landing_bypass(tmp_path, monkeypatch):
    """AC-01: wait ends on caller time_limit, stalled queue, or GitHub hold; lazy landing bypasses queue."""
    head_sleeping = threading.Event()
    follower_sleeping = threading.Event()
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
            start = self.time()
            if not head_sleeping.is_set():
                head_sleeping.set()
                assert release_head.wait(timeout=5)
            elif not follower_sleeping.is_set():
                follower_sleeping.set()
                assert release_head.wait(timeout=5)
            with self._lock:
                if start + seconds > self.now:
                    self.now = start + seconds
                now = self.now
            if inject_hold.is_set():
                with gh.GitHubClient(cache_dir=tmp_path)._db() as db:
                    gh._store_budget(
                        db, gh.GitHubClient(cache_dir=tmp_path, env={}).scope, "retry_after", 0, int(now) + 120, now=now
                    )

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
    assert follower_sleeping.wait(timeout=5)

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
    stall_follower_sleeping = threading.Event()
    release_stall_head = threading.Event()
    release_stall_follower = threading.Event()
    stall_waits: list[float] = []
    stall_role = threading.local()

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

        def set_now(self, value):
            with self._lock:
                self.now = float(value)

        def sleep(self, seconds):
            with self._lock:
                stall_waits.append(seconds)
            if getattr(stall_role, "name", "") == "head":
                stall_head_sleeping.set()
                assert release_stall_head.wait(timeout=5)
            else:
                stall_follower_sleeping.set()
                assert release_stall_follower.wait(timeout=5)

    stall_clock = StallClock()
    with gh.GitHubClient(cache_dir=stalled_dir)._db() as db:
        gh.github_usage.record(db, endpoint="GET user", status=200, now=START - 50)
        for _ in range(59):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START)

    stall_head_res: list[gh.Result] = []
    stall_follower_res: list[gh.Result] = []

    def run_stall(role, target, path):
        stall_role.name = role
        c = gh.GitHubClient(cache_dir=stalled_dir, env={}, clock=stall_clock.time, transport=send)
        target.append(c.request("GET", path, timeout=30, fresh=True))

    s_head = threading.Thread(target=run_stall, args=("head", stall_head_res, "repos/o/r/issues/10"))
    s_head.start()
    assert stall_head_sleeping.wait(timeout=5)

    s_follower = threading.Thread(target=run_stall, args=("follower", stall_follower_res, "repos/o/r/issues/11"))
    s_follower.start()
    assert stall_follower_sleeping.wait(timeout=5)

    # External writes fill all 60 slots at START + 10 so this queue makes zero progress for 70s >= 65s.
    with gh.GitHubClient(cache_dir=stalled_dir)._db() as db:
        for _ in range(60):
            gh.github_usage.record(db, endpoint="GET user", status=200, now=START + 10)
    stall_clock.set_now(START + 10)
    release_stall_head.set()
    s_head.join(timeout=10)
    assert not s_head.is_alive()
    assert (stall_head_res[0].error, stall_head_res[0].reason, stall_head_res[0].reset_at) == (
        "github_rate_limited", "pacing", START + 70
    )

    stall_clock.set_now(START + 60)
    release_stall_follower.set()
    s_follower.join(timeout=10)
    assert not s_follower.is_alive()
    assert (stall_follower_res[0].error, stall_follower_res[0].reason, stall_follower_res[0].reset_at) == (
        "github_rate_limited", "pacing", START + 70
    )
    assert sorted(stall_waits) == [10, 60]

"""One exhausted GraphQL window must never stop unrelated requests."""

import json
import subprocess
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
def test_last_slot_is_reserved_before_io_and_wait_spends_the_deadline(tmp_path, monkeypatch, native):
    """A second client can't spend a slot in flight, or give the transport the whole timeout after waiting."""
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
        assert (refused.error, refused.reset_at) == ("github_rate_limited", START + 3)
        assert not sent and not clock.waits
        return gh.Response(200, {}, b"{}")

    first = gh.GitHubClient(cache_dir=tmp_path, env={}, clock=clock.time, transport=in_flight)
    assert first.request("GET", "user").error is None
    result = call(5)
    assert (result.returncode == 0 if native else result.error is None)
    assert clock.waits == [3] and sent == [2]
    totals = gh.github_usage.pools(tmp_path)
    assert sum(row["sent"] for row in totals) == 61
    assert sum(row["refused"] for row in totals) == 2

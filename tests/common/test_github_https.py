"""Loopback HTTPS exercises the production transport, including the credential boundary."""

import json
import multiprocessing
import os
import select
import signal
import socket
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lu_machinery.common import github_client as gh

TOKEN = "fixture-" + "credential"


@pytest.fixture
def api(tmp_path):
    cert, key = tmp_path / "cert", tmp_path / "key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1,DNS:api.fixture.ghe.com,DNS:enterprise.test",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        capture_output=True,
        check=True,
        timeout=10,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    # Use a binary as the pinned CLI. The shell opens the command by
    # name in the isolated working directory, e.g. /bin/sh auth token.
    (tmp_path / "auth").write_text('[ "$1" = token ] || exit 1\nprintf "fixture-%s\\n" credential\n')

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            server.calls.append((self.client_address, self.path, self.headers, body))
            reply = server.reply(self)
            if reply is None:
                self.close_connection = True
                return
            status, headers, data = reply
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_PATCH = do_DELETE = do_PUT = do_GET

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        proxy = False

        def get_request(self):
            sock, address = super().get_request()
            sock.settimeout(5)
            if self.proxy:
                with sock.makefile("rb") as stream:
                    self.tunnels.append(stream.readline())
                    while line := stream.readline().strip():
                        self.tunnels.append(line)
                sock.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            return context.wrap_socket(sock, server_side=True), address

    with Server(("127.0.0.1", 0), Handler) as server:
        server.tunnels = []
        server.calls = []
        server.reply = lambda request: (200, {}, b"{}")
        server.env = {
            "GH_HOST": f"127.0.0.1:{server.server_port}",
            "GH_CONFIG_DIR": str(tmp_path),
            "AGENT_REAL_GH": "/bin/sh",
            "SSL_CERT_FILE": str(cert),
        }
        server.client = lambda **kw: gh.GitHubClient(env=server.env, **{"cwd": tmp_path, **kw})
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def test_twenty_fresh_clients_share_one_auth_lookup_and_socket(api, monkeypatch):
    commands = []
    popen = subprocess.Popen

    def observe(command, **kwargs):
        commands.append(command)
        return popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    for _ in range(20):
        assert api.client().request("GET", "user").value == {}
    assert len(commands) == 1 and commands[0][1:] == ["auth", "token", "--hostname", api.env["GH_HOST"]]
    assert len(api.calls) == 20 and len({call[0] for call in api.calls}) == 1
    assert all(c[1] == "/api/v3/user" and c[2]["Authorization"].split()[-1] == TOKEN for c in api.calls)


def test_close_between_reads_and_lost_reply_allow_just_one_retry(api):
    def reply(request):
        if request.path.endswith("drop"):
            return None
        request.close_connection = True  # no Connection: close header
        return 200, {}, b"{}"

    api.reply = reply
    client = api.client()
    for _ in range(2):
        assert client.request("GET", "user").status == 200
    assert api.calls[0][0] != api.calls[1][0]
    # Make the next request on a fresh socket to count both attempts at
    # the server, including the first one.
    assert api.client(max_response_bytes=1).request("GET", "user").status == 413
    assert client.request("GET", "drop").status == 599
    assert sum(c[1].endswith("drop") for c in api.calls) == 2


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_lost_mutation_reply_never_resends(api, method):
    client = api.client()
    assert client.request("GET", "user").status == 200
    api.reply = lambda request: None
    result = client.request(method, "repos/o/r/issues", payload={"title": "once"})
    assert result.status == 599 and result.error == "github_http_error"
    assert [json.loads(c[3]) for c in api.calls if c[3]] == [{"title": "once"}]


def test_304_releases_reservation_and_primary_403_blocks_next_read(api):
    reset = int(time.time()) + 600
    replies = iter(
        [
            (200, {"ETag": '"v1"'}, b"[1]"),
            (304, {}, b""),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)}, b"{}"),
        ]
    )
    api.reply = lambda request: next(replies)
    budget = gh.CallerBudget(max_core_calls=5)
    client = api.client(caller_budget=budget)
    assert client.request("GET", "user").value == [1]
    result = client.request("GET", "user")
    assert result.status == 304 and result.value == [1] and budget.charged_count() == 1
    assert api.calls[1][2]["If-None-Match"] == '"v1"'
    for _ in range(2):
        limited = client.request("GET", "user")
        assert limited.error == "github_rate_limited" and limited.reset_at == reset
    assert len(api.calls) == 3


def test_redirect_keeps_auth_only_on_original_origin_and_never_replays_write(api):
    replies = iter(
        [
            (301, {"Location": "../moved?q=1"}, b""),
            (302, {"Location": f"https://localhost:{api.server_port}/asset"}, b""),
            (200, {}, b"[1]"),
            (307, {"Location": "/other"}, b""),
        ]
    )
    api.reply = lambda request: next(replies)
    client = api.client()
    assert client.request("GET", "user").value == [1]
    assert api.calls[1][1] == "/api/moved?q=1" and api.calls[1][2]["Authorization"]
    assert api.calls[2][1] == "/asset" and "Authorization" not in api.calls[2][2]
    assert client.request("POST", "issue", payload={}).status == 307
    assert len(api.calls) == 4


def test_oversize_keeps_budget_headers_and_discards_socket(api):
    replies = iter([(200, {"X-RateLimit-Remaining": "3000"}, b"x" * 100000), (200, {}, b"{}")])
    api.reply = lambda request: next(replies)
    client = api.client(max_response_bytes=2)
    result = client.request("GET", "user")
    assert result.status == 413 and result.headers["x-ratelimit-remaining"] == "3000"
    assert client.request("GET", "user").value == {}
    assert api.calls[0][0] != api.calls[1][0]


def test_time_limit_interrupts_in_flight_and_refuses_later_send(api):
    release = threading.Event()
    api.reply = lambda request: release.wait(5) and None
    client = api.client()
    try:
        with gh.time_limit(0.5):
            with pytest.raises(subprocess.TimeoutExpired):
                client.request("GET", "slow", timeout=10)
            with pytest.raises(subprocess.TimeoutExpired):
                client.request("POST", "later", payload={})
    finally:
        release.set()
    assert [call[1] for call in api.calls] == ["/api/v3/slow"]


def test_two_threads_have_independent_in_flight_responses(api):
    barrier = threading.Barrier(2, timeout=4)

    def reply(request):
        barrier.wait()
        return 200, {}, json.dumps(request.path).encode()

    api.reply = reply
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda name: api.client().request("GET", name).value, ["a", "b"]))
    assert results == ["/api/v3/a", "/api/v3/b"]
    assert api.calls[0][0] != api.calls[1][0]


@pytest.mark.filterwarnings("ignore:.*multi-threaded.*fork:DeprecationWarning")
def test_fork_drops_inherited_socket_and_parent_can_reuse_it(api):
    client = api.client()

    def read():
        assert client.request("GET", "user", timeout=4).status == 200

    read()
    child = multiprocessing.get_context("fork").Process(target=read)
    child.start()
    child.join(8)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 0
    read()
    assert api.calls[0][0] == api.calls[2][0] != api.calls[1][0]


def test_key_in_neither_children_nor_diagnostics_or_cache(api, monkeypatch, caplog, capsys, tmp_path):
    popen = subprocess.Popen
    children = []

    def observe(command, **kwargs):
        children.append((command, kwargs.get("env")))
        return popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    api.env["GH_TOKEN"] = "unrelated-account"
    api.reply = lambda request: (400, {"X-Echo": TOKEN}, json.dumps({"message": TOKEN}).encode())
    for source in ({}, {"GH_ENTERPRISE_TOKEN": TOKEN}):
        api.env.update(source)
        result = api.client().request("GET", "user")
        assert result.status == 400
        with pytest.raises(RuntimeError) as failure:
            result.require_fresh()
        assert TOKEN not in repr((result, failure.value, caplog.text, capsys.readouterr()))
    assert len(children) == 1 and "unrelated-account" not in repr(children) and TOKEN not in repr(children)
    assert all(TOKEN.encode() not in p.read_bytes() for p in tmp_path.rglob("*.sqlite3*"))


def test_rollback_uses_gh_api_only_when_enabled(api, tmp_path):
    (tmp_path / "auth").write_text("exit 1\n")
    (tmp_path / "api").write_text('printf "HTTP/2 200 OK\\n\\n[42]"\n')
    assert api.client().request("GET", "user").status == 599
    api.env["LU_GITHUB_USE_GH"] = "1"
    assert api.client().request("GET", "user").value == [42]


@pytest.mark.parametrize("cancel_at", ["before", "during", "after"])
def test_signal_cancels_wait_without_dropping_tls_and_restores_handler(api, monkeypatch, cancel_at):
    paused = threading.Event()
    release = threading.Event()
    tls_attached = []
    phase = "handshake"

    def trace(sock, direction, version, kind, message, data):
        nonlocal phase
        if direction == "write" and message is ssl._TLSMessageType.FINISHED:
            phase = "before"
        elif message is ssl._TLSMessageType.NEWSESSION_TICKET:
            phase = "during"
        elif phase == "during":
            phase = "after"
        if direction == "read" and phase == cancel_at:
            paused.set()
            release.wait(5)

    def connect(*args, original=gh._connect):
        connection = original(*args)
        connection._context._msg_callback = trace
        return connection

    def observe(sock, how, shutdown=socket.socket.shutdown):
        if how == socket.SHUT_RDWR:
            # version() can be None during a ticket read. Clearing _sslobj makes send() use plaintext.
            tls_attached.append(isinstance(sock, ssl.SSLSocket) and sock._sslobj is not None)
        shutdown(sock, how)

    def cancel(request):
        request.wfile.write(b"H")  # Ensure a record follows the ticket without completing the response.
        if paused.wait(2) and not release.is_set():
            os.kill(os.getpid(), signal.SIGHUP)
        release.wait(5)

    monkeypatch.setattr(gh, "_connect", connect)
    monkeypatch.setattr(socket.socket, "shutdown", observe)
    api.reply = cancel
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        assert api.client().request("GET", "wait", timeout=2).status == 599
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
        assert len(api.calls) == 1 and tls_attached == [True]
    finally:
        release.set()
        signal.signal(signal.SIGHUP, previous)


def test_cli_account_rotation_and_401_invalidate_cached_token(api, tmp_path):
    helper = tmp_path / "auth"
    config = tmp_path / "hosts.yml"
    helper.write_text('#!/bin/sh\ncat "$GH_CONFIG_DIR/hosts.yml"\n')
    config.write_text("first")
    client = api.client()
    assert client.request("GET", "user").status == 200
    config.write_text("second")
    assert client.request("GET", "user").status == 200
    api.reply = lambda request: (401, {}, b"{}")
    assert client.request("POST", "issue", payload={}).status == 401
    helper.write_text("#!/bin/sh\necho third\n")
    assert client.request("GET", "user").status == 401
    assert [c[2]["Authorization"].split()[-1] for c in api.calls] == ["first", "second", "second", "third"]


@pytest.mark.parametrize("legacy", [False, True])
def test_native_and_rollback_preserve_gh_environment(api, legacy, tmp_path):
    api.env["GH_ENTERPRISE_TOKEN"] = TOKEN
    if legacy:
        api.env["LU_GITHUB_USE_GH"] = "1"
    with (tmp_path / "api").open("w") as helper:
        helper.write(
            "#!/bin/sh\n"
            'test "$GH_CONFIG_DIR" = "$PWD" || exit 1\n'
            'sh -c \'test "$GH_ENTERPRISE_TOKEN" = fixture-credential\' || exit 2\n'
            'printf "HTTP/2 200 OK\\n\\n{}"\n'
        )
    result = gh.run(["gh", "api", "user"], client=api.client(), native=not legacy, capture_output=True)
    assert result.returncode == 0 and result.stdout.endswith(b"{}")


def test_signal_during_cleanup_preserves_reply_and_restores_handler(api, monkeypatch):
    shutdown = ThreadPoolExecutor.shutdown

    def interrupt(*args, **kwargs):
        shutdown(*args, **kwargs)
        signal.raise_signal(signal.SIGHUP)

    monkeypatch.setattr(ThreadPoolExecutor, "shutdown", interrupt)
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        assert api.client().request("GET", "user").status == 200
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_executor_shutdown_returns_unavailable_without_sending(api, monkeypatch):
    def stopped(*args, **kwargs):
        raise RuntimeError("interpreter shutdown")

    monkeypatch.setattr(ThreadPoolExecutor, "submit", stopped)
    assert api.client().request("GET", "user").status == 599
    assert not api.calls


def test_proxy_bypass_respects_subdomain_wildcard_and_port():
    from urllib.parse import urlsplit

    env = {"HTTPS_PROXY": "proxy.test:8080", "NO_PROXY": "*.example.com,other.test:443,192.0.2.0/24"}
    for host in ("api.example.com", "other.test", "localhost:8443", "192.0.2.1"):
        assert gh._https_proxy(env, urlsplit(f"https://{host}")) is None
    for host in ("example.com", "other.test:8443", "example.com.test"):
        assert gh._https_proxy(env, urlsplit(f"https://{host}")) == "http://proxy.test:8080"


def test_connect_proxy_and_absolute_next_link_use_the_same_account(api):
    api.proxy = True
    api.env.update(
        GH_HOST="fixture.ghe.com",
        HTTPS_PROXY=f"http://proxy@127.0.0.1:{api.server_port}",
        GH_TOKEN=TOKEN,
        GH_ENTERPRISE_TOKEN="other",
    )
    link = '<https://api.fixture.ghe.com/repos/o/r/issues?page=2>; rel="next"'
    replies = iter([(200, {"Link": link}, b"[1]"), (200, {}, b"[2]")])
    api.reply = lambda request: next(replies)
    result = gh.run(["gh", "api", "repos/o/r/issues", "--paginate"], client=api.client(), capture_output=True)
    assert result.returncode == 0 and json.loads(result.stdout) == [1, 2]
    assert [call[1] for call in api.calls] == ["/repos/o/r/issues", "/repos/o/r/issues?page=2"]
    assert all(call[2]["Authorization"].endswith(TOKEN) and not call[2]["Proxy-Authorization"] for call in api.calls)
    assert api.tunnels[0].startswith(b"CONNECT api.fixture.ghe.com:443 ")
    assert len([line for line in api.tunnels if line.startswith(b"Proxy-Authorization: Basic ")]) == 1
    assert TOKEN not in repr(api.tunnels)


def test_ca_directory_and_graphql_path_then_untrusted_certificate(api, tmp_path):
    api.proxy = True
    api.env.pop("SSL_CERT_FILE")
    api.env.update(
        GH_HOST="enterprise.test",
        SSL_CERT_DIR=str(tmp_path),
        https_proxy=f"127.0.0.1:{api.server_port}",
        GH_ENTERPRISE_TOKEN=TOKEN,
    )
    api.reply = lambda request: (200, {}, b'{"data":{}}')
    result = api.client().request("POST", "graphql", payload={"query": "{viewer{login}}"})
    assert result.value == {"data": {}} and api.calls[0][1] == "/api/graphql"
    api.env["SSL_CERT_DIR"] = str(tmp_path / "empty")
    assert api.client().request("GET", "user").status == 599
    assert len(api.calls) == 1


def test_repository_lookup_does_not_inherit_the_key(api, monkeypatch, tmp_path):
    api.env["GH_ENTERPRISE_TOKEN"] = TOKEN
    observed = []
    popen = subprocess.Popen

    def observe(command, **kwargs):
        observed.append((command, kwargs.get("env")))
        return popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    # The directory has no origin. Resolution fails before any GitHub I/O.
    result = gh.run(["gh", "pr", "view", "1", "--json", "title"], client=api.client(cwd=tmp_path), capture_output=True)
    assert result.returncode and not api.calls
    assert len(observed) == 1 and observed[0][0][:2] == ["git", "remote"]
    assert not any(TOKEN in repr(child) for child in observed)


def test_query_spaces_are_encoded_without_escaping_percent_twice(api):
    result = api.client().request("GET", "search/issues?q=is:open repo:o%2Fr")
    assert result.status == 200
    assert api.calls[0][1] == "/api/v3/search/issues?q=is:open%20repo:o%2Fr"


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_idle_close_before_write_reconnects_and_sends_once(api, method):
    def close_after_reply(request):
        request.close_connection = True  # Simulate an unannounced idle timeout.
        return 200, {}, b"{}"

    api.reply = close_after_reply
    client = api.client()
    assert client.request("GET", "user").status == 200
    # Wait until EOF is observable before starting the write. A close
    # during the write is ambiguous and must not trigger a retry.
    closed = select.poll()
    closed.register(gh._HTTPS.idle[1].sock, select.POLLIN)
    assert closed.poll(5000)
    endpoint = "graphql" if method == "POST" else "repos/o/r/issues/1"
    result = client.request(method, endpoint, payload={"query": "{viewer{login}}"})
    assert result.status == 200
    assert len(api.calls) == 2 and api.calls[0][0] != api.calls[1][0]
    assert api.calls[1][1].endswith(endpoint) and api.calls[1][3]

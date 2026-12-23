"""Synthetic HTTPS transport boundary proof (#9399)."""

from __future__ import annotations

import base64
import dataclasses
import ipaddress
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from threading import Thread
from urllib.parse import urlsplit

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from lu_machinery.agent_runtime import agent_github_identity as identity
from lu_machinery.fleet import sibling_git as sg
from lu_machinery.orchestration.fleet_repos import FleetRepo, load_fleet_repos
from tests.test_sibling_git import advance, git, snapshot
from tests.test_sibling_git import world as world_fixture

world = world_fixture

_REAL_INIT = sg.Git.__init__
_REAL_REGISTRY = sg._REGISTRY_PATH
INTENDED_PRIVATE_SLUG = "agentic-machinery/machinery-infra"
INTENDED_PRIVATE_URL = "https://github.com/agentic-machinery/machinery-infra.git"
TOKEN = "synthetic-credential"
HEADER = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()


@pytest.fixture
def https_world(world, tmp_path, monkeypatch):
    primary, sibling, _upstream = world
    catalog = {
        "public": FleetRepo("public", "org/public", primary.name, "public", True),
        "test": FleetRepo("test", "org/repo", sibling.name, "sibling"),
    }
    registry = tmp_path / "registry.yaml"
    registry.write_text("repos:\n  test:\n    transport: https\n")
    monkeypatch.setattr(sg, "_REGISTRY_PATH", registry)
    monkeypatch.setattr(sg, "load_fleet_repos", lambda: catalog)
    def isolated_init(self, hooks, **kwargs):
        _REAL_INIT(self, hooks, **kwargs)
        self.env["GIT_CONFIG_SYSTEM"] = os.devnull

    monkeypatch.setattr(sg.Git, "__init__", isolated_init)
    monkeypatch.setenv("LU_AGENT_GITHUB_APP_ID", "fixture")
    monkeypatch.setattr(sg, "resolve_agent_github_identity", lambda **kw: identity.GitHubIdentity(TOKEN, "app"))
    monkeypatch.setattr(sg, "revoke_installation_token", lambda *_a, **_kw: None)
    git(sibling, "remote", "set-url", "origin", "https://github.com/org/repo.git")
    return world


def certificate(tmp_path, address, suffix):
    """Write a self-signed certificate for ``address`` and its key; return both paths."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]), False)
        .sign(key, hashes.SHA256())
    )
    cert_file = tmp_path / f"certificate-{suffix}"
    key_file = tmp_path / f"material-{suffix}"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_file, key_file


@contextmanager
def tls_server(tmp_path, respond, *, family=socket.AF_INET):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        # The fixture must never end a connection its client may still use. A shorter
        # deadline turned a slow Git client into a fetch with no request (#2837): its TLS
        # handshake timed out here and Git reported "The TLS connection was non-properly
        # terminated". The fetch's own deadline bounds every Git client.
        timeout = sg._HTTPS_FETCH_TIMEOUT_SECONDS + 60

        def handle(self):
            try:
                self.connection.do_handshake()
            except (ssl.SSLError, ConnectionError, TimeoutError) as exc:
                # A peer may reject the test certificate or disconnect before HTTP.
                # pytest shows this line only when the test fails.
                print(f"fixture TLS handshake failed: {exc!r}", file=sys.stderr)
                return
            super().handle()

        def do_GET(self):
            # A second field must not hide an unexpected credential behind the first.
            requests.extend((self.path, value) for value in self.headers.get_all("Authorization") or [None])
            respond(self)

        def do_DELETE(self):
            requests.append((self.path, self.headers.get("Authorization")))
            respond(self)

        def do_POST(self):
            self.body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.body, self.headers.get("Authorization")))
            respond(self)

        def log_message(self, *_args):
            pass

        def log_error(self, format, *args):
            # A request that ends before do_GET (read timeout, malformed line) names itself
            # when a test fails. Successful requests stay quiet.
            print(f"fixture HTTP error: {format % args}", file=sys.stderr)

    address = socket.getaddrinfo(None, 0, family, socket.SOCK_STREAM)[0][4][0]
    server_type = type("FixtureServer", (ThreadingHTTPServer,), {"address_family": family})
    with server_type((address, 0), Handler) as server:
        cert_file, key_file = certificate(tmp_path, address, server.server_port)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert_file, key_file)
        # An idle peer must not hold the accept loop while the next Git client connects.
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host = f"[{address}]" if family == socket.AF_INET6 else address
            yield f"https://{host}:{server.server_port}", cert_file, requests
        finally:
            server.shutdown()
            thread.join(timeout=5)
        assert not thread.is_alive()


def static_response(upstream, *, accepted=HEADER):
    def respond(handler):
        if handler.headers.get("Authorization") != accepted:
            handler.send_response(401)
            handler.send_header("WWW-Authenticate", 'Basic realm="fixture"')
            handler.end_headers()
            return
        path = upstream / urlsplit(handler.path).path.removeprefix("/org/repo.git/").removeprefix("/org/repo/")
        if not path.is_file():
            handler.send_response(404)
            handler.end_headers()
            return
        data = path.read_bytes()
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    return respond


def runner(tmp_path, url, ca):
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    return sg.Git(scratch, https_base_url=url, ca_file=ca)


def resolved(world, runner):
    return sg.resolve_repository("test", world[0], runner)


def test_https_authenticated_fast_forward_and_credential_containment(https_world, tmp_path, monkeypatch, capsys):
    sha = advance(https_world, tmp_path)
    git(https_world[2], "update-server-info")
    captured = []
    original = subprocess.run

    def capture(args, **kwargs):
        result = original(args, **kwargs)
        captured.append((args, kwargs["env"].copy(), result.stdout, result.stderr))
        return result

    with tls_server(tmp_path, static_response(https_world[2])) as (url, ca, requests):
        client = runner(tmp_path, url, ca)
        repo = resolved(https_world, client)
        monkeypatch.setattr(sg.subprocess, "run", capture)
        assert sg.sync_main(repo, https_world[0], client)["head"] == sha
        assert sg.status(repo, client)["clean"] is True
        assert requests and all(header == HEADER for _, header in requests)
    assert git(https_world[1], "rev-parse", "HEAD") == sha
    assert (https_world[1] / "file.txt").read_text() == "fetched\n"
    fetches = [entry for entry in captured if "fetch" in entry[0]]
    assert len(fetches) == 1
    header_environment = fetches[0][1]
    assert HEADER in header_environment.values() or f"Authorization: {HEADER}" in header_environment.values()
    for args, env, out, err in captured:
        out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        err = err.decode("utf-8", "replace") if isinstance(err, bytes) else err
        assert TOKEN not in str(args) + out + err
        assert HEADER not in str(args) + out + err
        if "fetch" not in args:
            assert TOKEN not in str(env) and HEADER not in str(env)
    for file in (https_world[1] / ".git/config", https_world[1] / ".git/FETCH_HEAD"):
        assert TOKEN not in file.read_text() and HEADER not in file.read_text()
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err and HEADER not in output.out + output.err


def test_redirect_fails_without_delivering_credential(https_world, tmp_path):
    def target(handler):
        handler.send_response(200)
        handler.end_headers()

    with tls_server(tmp_path, target, family=socket.AF_INET6) as (target_url, target_ca, target_requests):

        def redirect(handler):
            handler.send_response(302)
            handler.send_header("Location", target_url + "/other")
            handler.end_headers()

        with tls_server(tmp_path, redirect) as (url, ca, source_requests):
            ca.write_bytes(ca.read_bytes() + target_ca.read_bytes())
            client = runner(tmp_path, url, ca)
            before = git(https_world[1], "rev-parse", "HEAD")
            with pytest.raises(sg.Refusal, match="HTTPS fetch failed"):
                sg.sync_main(resolved(https_world, client), https_world[0], client)
            assert source_requests == [("/org/repo.git/info/refs?service=git-upload-pack", HEADER)]
            assert target_requests == []
            assert git(https_world[1], "rev-parse", "HEAD") == before


@pytest.mark.parametrize(
    "key",
    [
        "url.https://github.com/.insteadOf",
        "http.proxy",
        "http.extraHeader",
        "include.path",
        "credential.helper",
        "credential.username",
        "credential.useHttpPath",
        "credential.interactive",
        "credential.https://github.com.username",
    ],
)
@pytest.mark.parametrize("scope", ["local", "worktree", "command"])
def test_config_refused_before_mint_or_network(https_world, tmp_path, monkeypatch, key, scope):
    calls = []
    monkeypatch.setattr(sg, "resolve_agent_github_identity", lambda **kw: calls.append(kw))
    with tls_server(tmp_path, static_response(https_world[2])) as (url, ca, requests):
        client = runner(tmp_path, url, ca)
        included = tmp_path / "included"
        included.write_text("")
        value = str(included) if key == "include.path" else "unsafe"
        if scope == "command":
            client.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=key, GIT_CONFIG_VALUE_0=value)
        else:
            if scope == "worktree":
                git(https_world[1], "config", "extensions.worktreeConfig", "true")
            git(https_world[1], "config", "--" + scope, key, value)
        before = snapshot(https_world[1])
        with pytest.raises(sg.Refusal, match="unsupported redirect"):
            sg.sync_main(resolved(https_world, client), https_world[0], client)
        assert calls == [] and requests == []
        assert snapshot(https_world[1]) == before


def test_hostile_environment_is_excluded(https_world, tmp_path, monkeypatch):
    hostile = {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "GIT_SSL_NO_VERIFY",
        "GIT_SSL_CAINFO",
        "GIT_SSL_CAPATH",
        "SSL_CERT_FILE",
        "CURL_CA_BUNDLE",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "GIT_TRACE",
        "GIT_TRACE_CURL",
        "GIT_TRACE_PACKET",
        "GIT_TRACE2_EVENT",
    }
    original = subprocess.run
    captured = []

    def capture(args, **kwargs):
        if "fetch" in args:
            captured.append(kwargs["env"].copy())
        return original(args, **kwargs)

    with tls_server(tmp_path, static_response(https_world[2])) as (url, ca, _):
        git(https_world[2], "update-server-info")
        client = runner(tmp_path, url, ca)
        repo = resolved(https_world, client)
        for key in hostile:
            monkeypatch.setenv(key, "hostile-value")
        monkeypatch.setattr(sg.subprocess, "run", capture)
        sg.sync_main(repo, https_world[0], client)
    assert len(captured) == 1
    assert all(captured[0].get(key) != "hostile-value" for key in hostile)
    assert captured[0]["GIT_ALLOW_PROTOCOL"] == "https"
    assert captured[0]["HOME"] == str(client.scratch)


def test_ambient_credentials_never_reach_git(https_world, tmp_path, monkeypatch):
    """Defect class: the fetch inherits a home, variable or setting that lets Git find an ambient credential.

    Git finds .netrc through HOME, so its exact inputs are the proof. A live server cannot show this leak:
    with the ambient HOME passed through, curl still sends only the explicit App header.
    """
    home = tmp_path / "ambient-home"
    home.mkdir()
    (home / ".netrc").write_text("machine github.com login fixture password ambient\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NETRC", str(home / ".netrc"))
    client = runner(tmp_path, None, None)
    repo = resolved(https_world, client)
    calls = []
    original = subprocess.run

    def capture(args, **kwargs):
        if "fetch" not in args:
            return original(args, **kwargs)
        calls.append((args, dict(kwargs["env"]), list(client.scratch.iterdir())))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(sg.subprocess, "run", capture)
    client.fetch(repo)
    [(args, env, home_files)] = calls
    assert home_files == []
    settings = [
        (env.pop(f"GIT_CONFIG_KEY_{index}"), env.pop(f"GIT_CONFIG_VALUE_{index}"))
        for index in range(int(env.pop("GIT_CONFIG_COUNT")))
    ]
    assert env == {
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "LC_ALL": "C",
        "HOME": str(client.scratch),
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_PROTOCOL_FROM_USER": "0",
    }
    url = "https://github.com/org/repo.git"
    assert sorted(settings) == sorted([
        ("remote.sibling-git-canonical.url", url),
        ("protocol.https.allow", "always"),
        ("transfer.credentialsInUrl", "die"),
        ("credential.helper", ""),
        ("credential.useHttpPath", "true"),
        ("credential.interactive", "false"),
        (f"http.{url}.extraHeader", f"Authorization: {HEADER}"),
        *(
            (f"{scope}.{key}", value)
            for scope in ("http", f"http.{url}")
            for key, value in (("followRedirects", "false"), ("proxy", ""), ("sslVerify", "true"))
        ),
    ])
    options = [value for flag, value in pairwise(args) if flag == "-c"]
    assert [value for value in options if value.startswith(("credential.", "http.", "url.", "remote."))] == [
        "credential.helper=",
        "credential.interactive=false",
    ]


@pytest.mark.parametrize(
    "stderr, reason",
    [
        ("GnuTLS, handshake failed: The TLS connection was non-properly terminated.", "TLS handshake failed"),
        ("GnuTLS, handshake failed: An unexpected TLS packet was received.", "TLS handshake failed"),
        ("Failed to connect to host port 443 after 0 ms: Couldn't connect to server", "connection failed"),
        ("Recv failure: Connection reset by peer", "connection reset"),
        ("Send failure: Connection reset by peer", "connection reset"),
        ("GnuTLS recv error (-110): The TLS connection was non-properly terminated.", "connection closed before a complete response"),
        ("Empty reply from server", "connection closed before a complete response"),
        ("end of response with 45 bytes missing", "connection closed before a complete response"),
        ("transfer closed with 45 bytes remaining to read", "connection closed before a complete response"),
        ("SSL connection timeout", "connection timed out"),
        ("Connection timeout after 300001 ms", "connection timed out"),
        ("The requested URL returned error: 500", "HTTP error status"),
        ("Some wording a later curl release introduces", "transport error"),
    ],
)
def test_dropped_connection_is_named(stderr, reason):
    """Defect class: a failed HTTPS fetch, before or at its first response, is reported as an unclassified error."""
    assert sg._https_failure_reason(f"fatal: unable to access 'https://host/': {stderr}") == reason


def _read_request(connection):
    data = b""
    while b"\r\n\r\n" not in data and (chunk := connection.recv(65536)):
        data += chunk


def _reset(connection):
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    connection.close()


def _truncated(connection, *, close_notify=False):
    _read_request(connection)
    connection.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 50\r\n\r\nshort")
    (connection.unwrap() if close_notify else connection).close()


# How a server can end a connection before Git has a complete HTTP response, with the
# labels Git's wording may earn. Each was observed with the host's Git and libcurl.
_PRE_RESPONSE_ENDINGS = {
    # Closing with a ClientHello already received but unread makes the kernel send a reset,
    # so whether Git sees a close or a reset depends on scheduling; both are named.
    "close-before-handshake": (False, lambda raw, tls: raw.close(), {"TLS handshake failed", "connection reset"}),
    # The ClientHello proves that curl's connect is over, so the reset can only end the handshake.
    "reset-during-handshake": (False, lambda raw, tls: (raw.recv(65536), _reset(raw)), {"connection reset"}),
    "plain-http-peer": (
        False,
        lambda raw, tls: (raw.recv(65536), raw.sendall(b"HTTP/1.0 400 Bad\r\n\r\n"), raw.close()),
        {"TLS handshake failed"},
    ),
    "close-after-request": (
        True, lambda raw, tls: (_read_request(tls), tls.close()), {"connection closed before a complete response"},
    ),
    "close-notify-after-request": (
        True, lambda raw, tls: (_read_request(tls), tls.unwrap().close()), {"connection closed before a complete response"},
    ),
    "reset-after-request": (True, lambda raw, tls: (_read_request(tls), _reset(tls)), {"connection reset"}),
    "truncated-response": (True, lambda raw, tls: _truncated(tls), {"connection closed before a complete response"}),
    "truncated-response-close-notify": (
        True, lambda raw, tls: _truncated(tls, close_notify=True), {"connection closed before a complete response"},
    ),
}


@pytest.mark.parametrize("ending", sorted(_PRE_RESPONSE_ENDINGS))
def test_fetch_that_ends_before_a_response_names_why(https_world, tmp_path, ending):
    """Defect class: Git's real wording for a connection that ends before a response is reported as unclassified."""
    handshake, behave, expected = _PRE_RESPONSE_ENDINGS[ending]
    cert_file, key_file = certificate(tmp_path, "127.0.0.1", "peer")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    connections = []

    def serve(listener):
        while True:
            try:
                raw, _ = listener.accept()
            except OSError:
                return  # the listener was shut down
            connections.append(ending)
            # Like the fixture, the peer never gives up before the fetch's own deadline.
            raw.settimeout(sg._HTTPS_FETCH_TIMEOUT_SECONDS + 60)
            try:
                behave(raw, context.wrap_socket(raw, server_side=True) if handshake else None)
            except (OSError, ssl.SSLError):
                raw.close()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        thread = Thread(target=serve, args=(listener,), daemon=True)
        thread.start()
        try:
            client = runner(tmp_path, f"https://127.0.0.1:{listener.getsockname()[1]}", cert_file)
            with pytest.raises(sg.Refusal, match=r"HTTPS fetch failed \(exit 128, ") as error:
                client.fetch(resolved(https_world, client))
        finally:
            listener.shutdown(socket.SHUT_RDWR)
            thread.join(timeout=5)
    assert connections, "Git never reached the peer"
    reason = str(error.value).removeprefix("HTTPS fetch failed (exit 128, ").removesuffix("); maintenance stopped")
    assert reason in expected


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/org/other.git",
        "https://github.com/org/repo.git/extra",
        "https://github.com/org/repo.git?query",
        "https://github.com/org/repo.git#fragment",
        "https://userinfo@github.com/org/repo.git",
        "http://github.com/org/repo.git",
        "https://api.github.com/org/repo.git",
        "https://github.com:443/org/repo.git",
    ],
)
def test_wrong_credential_destination_refused_before_resolution(https_world, tmp_path, monkeypatch, url):
    calls = []
    monkeypatch.setattr(sg, "resolve_agent_github_identity", lambda **kw: calls.append(kw))
    client = runner(tmp_path, None, None)
    repo = sg.Repository(
        "test", https_world[1], https_world[1] / ".git", https_world[1] / ".git", url, "https", "org/repo"
    )
    with pytest.raises(sg.Refusal, match="canonical HTTPS"):
        client.fetch(repo)
    assert calls == []


@pytest.mark.parametrize("source", ["token", "legacy", None])
def test_non_app_identity_refused(https_world, tmp_path, monkeypatch, source):
    monkeypatch.setattr(sg, "resolve_agent_github_identity", lambda **kw: identity.GitHubIdentity(TOKEN, source))
    client = runner(tmp_path, None, None)
    before = snapshot(https_world[1])
    with pytest.raises(sg.Refusal, match="App installation identity") as error:
        sg.sync_main(resolved(https_world, client), https_world[0], client)
    assert TOKEN not in str(error.value)
    assert snapshot(https_world[1]) == before


@pytest.mark.parametrize("variable, value", [
    ("LU_AGENT_GITHUB_TOKEN", TOKEN), ("GH_TOKEN", TOKEN), ("GITHUB_TOKEN", TOKEN),
    ("LU_AGENT_GITHUB_APP_UNRELATED", TOKEN), ("LU_AGENT_GITHUB_APP_ID", ""),
])
def test_broad_environment_identity_never_resolved(https_world, tmp_path, monkeypatch, variable, value):
    monkeypatch.delenv("LU_AGENT_GITHUB_APP_ID")
    for name in list(os.environ):
        if name.startswith("LU_AGENT_GITHUB_APP_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv(variable, value)
    calls = []
    monkeypatch.setattr(sg, "resolve_agent_github_identity", lambda **kw: calls.append(kw))
    client = runner(tmp_path, None, None)
    with pytest.raises(sg.Refusal, match="App installation identity"):
        sg.sync_main(resolved(https_world, client), https_world[0], client)
    assert calls == []


def test_revoked_credential_fails_closed_and_hides_diagnostics(https_world, tmp_path, capsys):
    def revoked(handler):
        handler.send_response(401)
        handler.send_header("WWW-Authenticate", 'Basic realm="fixture"')
        handler.end_headers()
        handler.wfile.write(TOKEN.encode())

    with tls_server(tmp_path, revoked) as (url, ca, requests):
        client = runner(tmp_path, url, ca)
        before = git(https_world[1], "rev-parse", "HEAD")
        with pytest.raises(sg.Refusal, match="HTTPS fetch failed") as error:
            sg.sync_main(resolved(https_world, client), https_world[0], client)
        assert requests and all(header == HEADER for _, header in requests)
        assert TOKEN not in str(error.value) and HEADER not in str(error.value)
        assert git(https_world[1], "rev-parse", "HEAD") == before
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err


@pytest.mark.parametrize("state", ["dirty", "diverged"])
def test_https_preserves_dirty_and_diverged_checkouts(https_world, tmp_path, state):
    advance(https_world, tmp_path)
    git(https_world[2], "update-server-info")
    if state == "dirty":
        (https_world[1] / "file.txt").write_text("local work\n")
    else:
        from tests.test_sibling_git import commit

        commit(https_world[1], "local.txt", "local work\n")
    with tls_server(tmp_path, static_response(https_world[2])) as (url, ca, requests):
        client = runner(tmp_path, url, ca)
        before = git(https_world[1], "rev-parse", "HEAD")
        with pytest.raises(sg.Refusal, match=r"dirty|diverged"):
            sg.sync_main(resolved(https_world, client), https_world[0], client)
        assert git(https_world[1], "rev-parse", "HEAD") == before
        if state == "dirty":
            assert requests == []
            assert (https_world[1] / "file.txt").read_text() == "local work\n"
        else:
            assert requests
            assert (https_world[1] / "local.txt").read_text() == "local work\n"


@pytest.mark.parametrize("suffix", ["", ".git"])
def test_exact_origin_spellings(https_world, tmp_path, suffix):
    git(https_world[1], "remote", "set-url", "origin", "https://github.com/org/repo" + suffix)
    git(https_world[2], "update-server-info")
    with tls_server(tmp_path, static_response(https_world[2])) as (url, ca, requests):
        client = runner(tmp_path, url, ca)
        repo = resolved(https_world, client)
        assert repo.remote == "https://github.com/org/repo" + suffix
        assert sg.sync_main(repo, https_world[0], client)["changed"] is False
        assert requests and all(path.startswith("/org/repo" + suffix + "/") for path, _ in requests)
        assert all(header == HEADER for _, header in requests)


def test_transport_default_and_invalid_value(tmp_path, monkeypatch):
    registry = tmp_path / "registry.yaml"
    monkeypatch.setattr(sg, "_REGISTRY_PATH", registry)
    registry.write_text("repos:\n  test: {}\n")
    assert sg._registry_transport("test") == "ssh"
    registry.write_text("repos:\n  test:\n    transport: other\n")
    with pytest.raises(sg.Refusal, match="unsupported registered transport"):
        sg._registry_transport("test")


def test_registry_opts_in_exactly_the_private_sibling(https_world, tmp_path, monkeypatch):
    """Pin the shipped registry: one https entry, and its derived canonical URL."""
    real_registry = yaml.safe_load(_REAL_REGISTRY.read_text(encoding="utf-8"))["repos"]
    assert {key for key, body in real_registry.items() if body.get("transport") == "https"} == {
        "infra-private",
        "kube-dojo",
        "kubedojo-labs",
        "machinery",
        "mnq-orb",
        "ukrainian-llm-eval",
        "willow",
    }
    assert {key: body.get("transport") for key, body in real_registry.items()} == {
        "public": "ssh",
        "infra-private": "https",
        "hramatka": "ssh",
        "kube-dojo": "https",
        "kubedojo-labs": "https",
        "machinery": "https",
        "mnq-orb": "https",
        "ukrainian-llm-eval": "https",
        "willow": "https",
    }
    shipped = load_fleet_repos()["infra-private"]
    monkeypatch.setattr(sg, "_REGISTRY_PATH", _REAL_REGISTRY)
    monkeypatch.setattr(
        sg,
        "load_fleet_repos",
        lambda: {
            "public": FleetRepo("public", "org/public", https_world[0].name, "public", True),
            "infra-private": dataclasses.replace(shipped, local_name=https_world[1].name),
        },
    )
    # The intended slug and URL are pinned as literals, independent of the registry value.
    assert shipped.github == INTENDED_PRIVATE_SLUG
    assert shipped.alternate_github == "learn-ukrainian/learn-ukrainian-infra-private"
    assert shipped.repository_id == 1282510453
    assert shipped.visibility == "private"
    sel_dir = tmp_path / "host-selector"
    sel_dir.mkdir(mode=0o700)
    sel_file = sel_dir / "selector.yaml"
    sel_file.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "active_slugs": {
                    "machinery": "learn-ukrainian/machinery",
                    "infra-private": INTENDED_PRIVATE_SLUG,
                },
            }
        ),
        encoding="utf-8",
    )
    sel_file.chmod(0o400)
    sel_dir.chmod(0o500)
    from lu_machinery.common import git_credentials

    monkeypatch.setattr(git_credentials, "_is_readonly_mount", lambda _fd: True)
    monkeypatch.setenv("LU_FLEET_REPO_SELECTOR_FILE", str(sel_file))
    try:
        git(https_world[1], "remote", "set-url", "origin", INTENDED_PRIVATE_URL)
        repo = sg.resolve_repository("infra-private", https_world[0], runner(tmp_path, "https://unused.invalid", None))
        assert (repo.transport, repo.remote, repo.github) == ("https", INTENDED_PRIVATE_URL, INTENDED_PRIVATE_SLUG)
        assert (repo.repository_id, repo.visibility) == (1282510453, "private")
        assert repo.selector_value == INTENDED_PRIVATE_SLUG
        assert isinstance(repo.selector_digest, str) and len(repo.selector_digest) == 64
    finally:
        sel_dir.chmod(0o700)
        sel_file.chmod(0o600)


@pytest.mark.parametrize("credential_state", ["valid", "wrong-repository", "expired"])
def test_generated_app_credential_end_to_end(https_world, tmp_path, monkeypatch, credential_state):
    from tests.test_agent_github_identity import restricted_payload

    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    configured_file = tmp_path / "material"
    configured_file.write_bytes(
        signing_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    configured_file.chmod(0o600)
    monkeypatch.setenv("LU_AGENT_GITHUB_APP_PRIVATE_KEY_FILE", str(configured_file))
    monkeypatch.setenv("LU_AGENT_GITHUB_APP_INSTALLATION_ID", "fixture")
    monkeypatch.delenv("LU_AGENT_GITHUB_APP_PRIVATE_KEY", raising=False)
    monkeypatch.setattr(sg, "resolve_agent_github_identity", identity.resolve_agent_github_identity)
    payload = restricted_payload()
    if credential_state == "wrong-repository":
        payload["repositories"] = [{"full_name": "org/other"}]
    elif credential_state == "expired":
        payload["expires_at"] = "2000-01-01T00:00:00Z"

    monkeypatch.setattr(sg, "revoke_installation_token", identity.revoke_installation_token)

    def mint_response(handler):
        if handler.command == "DELETE":
            handler.send_response(204)
            handler.end_headers()
            return
        assertion = handler.headers["Authorization"].removeprefix("Bearer ")
        claims = identity.jwt.decode(assertion, signing_key.public_key(), algorithms=["RS256"])
        assert claims["iss"] == "fixture"
        if handler.command == "GET":
            assert handler.path == "/repos/org/repo/installation"
            handler.send_response(200)
            handler.end_headers()
            handler.wfile.write(
                json.dumps(
                    {"id": 4242, "app_id": 123, "client_id": "fixture", "account": {"login": "org"}, "suspended_at": None}
                ).encode()
            )
            return
        assert handler.path == "/app/installations/4242/access_tokens"
        handler.send_response(201)
        handler.end_headers()
        handler.wfile.write(json.dumps(payload).encode())

    identity.clear_installation_cache()
    sha = advance(https_world, tmp_path)
    git(https_world[2], "update-server-info")
    with (
        tls_server(tmp_path, mint_response) as (api_url, api_ca, api_requests),
        tls_server(tmp_path, static_response(https_world[2])) as (url, ca, fetch_requests),
    ):
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        client = sg.Git(
            scratch,
            https_base_url=url,
            ca_file=ca,
            api_base_url=api_url,
            ssl_context=ssl.create_default_context(cafile=str(api_ca)),
        )
        repo = resolved(https_world, client)
        if credential_state == "valid":
            assert sg.sync_main(repo, https_world[0], client)["head"] == sha
            assert git(https_world[1], "rev-parse", "HEAD") == sha
            assert fetch_requests and all(header == HEADER for _, header in fetch_requests)
        else:
            before = snapshot(https_world[1])
            with pytest.raises(sg.Refusal, match="restricted installation credential unavailable") as error:
                sg.sync_main(repo, https_world[0], client)
            assert fetch_requests == []
            assert snapshot(https_world[1]) == before
            assert TOKEN not in str(error.value)
        assert len(api_requests) == (3 if credential_state == "valid" else 2)
        assert api_requests[0][0] == "/repos/org/repo/installation"
        if credential_state == "valid":
            assert api_requests[2] == ("/installation/token", f"Bearer {TOKEN}")
        assert api_requests[1][0] == {"repositories": ["repo"], "permissions": {"contents": "read"}}


def test_untrusted_tls_certificate_fails_closed(https_world, tmp_path):
    with tls_server(tmp_path, static_response(https_world[2])) as (url, _, requests):
        client = runner(tmp_path, url, None)
        repo = resolved(https_world, client)
        before = git(https_world[1], "rev-parse", "HEAD")
        with pytest.raises(sg.Refusal, match=r"HTTPS fetch failed .*TLS certificate error"):
            sg.sync_main(repo, https_world[0], client)
        assert requests == []
        assert git(https_world[1], "rev-parse", "HEAD") == before


def test_signing_failure_is_a_safe_typed_refusal(https_world, tmp_path, monkeypatch):
    monkeypatch.setenv("LU_AGENT_GITHUB_APP_PRIVATE_KEY", "synthetic")
    monkeypatch.setenv("LU_AGENT_GITHUB_APP_INSTALLATION_ID", "fixture")
    monkeypatch.setattr(sg, "resolve_agent_github_identity", identity.resolve_agent_github_identity)

    def signing_failure(**_kwargs):
        raise identity.jwt.InvalidKeyError(TOKEN)

    monkeypatch.setattr(identity, "mint_installation_token", signing_failure)
    client = runner(tmp_path, None, None)
    before = snapshot(https_world[1])
    with pytest.raises(sg.Refusal, match="restricted installation credential unavailable") as error:
        sg.sync_main(resolved(https_world, client), https_world[0], client)
    assert TOKEN not in str(error.value)
    assert error.value.__suppress_context__ is True
    assert snapshot(https_world[1]) == before


@pytest.mark.parametrize("setting", ["sslVerify", "proxy", "followRedirects", "sslCAInfo"])
def test_url_scoped_transport_settings_win_after_probe(https_world, tmp_path, monkeypatch, setting):
    git(https_world[2], "update-server-info")

    def respond(handler):
        if setting == "followRedirects":
            handler.send_response(302)
            handler.send_header("Location", "/other")
            handler.end_headers()
        else:
            static_response(https_world[2])(handler)

    with tls_server(tmp_path, respond) as (url, ca, requests):
        client = runner(tmp_path, url, None if setting == "sslVerify" else ca)
        repo = resolved(https_world, client)
        value = {
            "sslVerify": "false", "proxy": "http://unreachable.invalid:1",
            "followRedirects": "true", "sslCAInfo": str(tmp_path / "absent-ca"),
        }[setting]

        def mint(**_kwargs):
            # Simulate a config write after both probes but before the child.
            git(https_world[1], "config", f"http.{url}/org/repo.git.{setting}", value)
            return identity.GitHubIdentity(TOKEN, "app")

        monkeypatch.setattr(sg, "resolve_agent_github_identity", mint)
        if setting in {"sslVerify", "followRedirects"}:
            with pytest.raises(sg.Refusal, match="HTTPS fetch failed"):
                client.fetch(repo)
            assert requests == ([] if setting == "sslVerify" else [
                ("/org/repo.git/info/refs?service=git-upload-pack", HEADER)
            ])
        else:
            client.fetch(repo)
            assert requests and all(header == HEADER for _, header in requests)


@pytest.mark.parametrize("fetch_state", ["success", "failure", "timeout"])
@pytest.mark.parametrize("revoke_fails", [False, True])
def test_fetch_revokes_same_token_once_without_changing_outcome(
    https_world, tmp_path, monkeypatch, capsys, fetch_state, revoke_fails,
):
    client = runner(tmp_path, None, None)
    repo = resolved(https_world, client)
    events = []
    original = sg.subprocess.run

    def fetch(args, **kwargs):
        if "fetch" not in args:
            return original(args, **kwargs)
        events.append("fetch")
        if fetch_state == "timeout":
            raise subprocess.TimeoutExpired(args, 120, output=TOKEN, stderr=TOKEN)
        return subprocess.CompletedProcess(args, 0 if fetch_state == "success" else 1, TOKEN, f"{HEADER}\n{TOKEN}")

    def revoke(token, **kwargs):
        events.append("revoke")
        assert token == TOKEN
        assert kwargs == {"api_base_url": client.api_base_url, "ssl_context": client.ssl_context}
        if revoke_fails:
            raise RuntimeError(TOKEN)

    monkeypatch.setattr(sg.subprocess, "run", fetch)
    monkeypatch.setattr(sg, "revoke_installation_token", revoke)
    if fetch_state == "success":
        assert client.fetch(repo) is None
    else:
        with pytest.raises(sg.Refusal, match="HTTPS fetch failed") as error:
            client.fetch(repo)
        expected = "timed out" if fetch_state == "timeout" else "exit 1, unclassified Git error"
        assert expected in str(error.value)
        assert TOKEN not in str(error.value) and HEADER not in str(error.value)
        assert error.value.__suppress_context__ is True or fetch_state == "failure"
    assert events == ["fetch", "revoke"]
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == ("Installation credential revocation failed\n" if revoke_fails else "")
    assert TOKEN not in output.out + output.err


@pytest.mark.parametrize("active_choice", ["old", "new"])
@pytest.mark.parametrize("auth_case", ["valid", "wrong-id", "wrong-visibility", "contradictory-private", "missing-id"])
def test_credentials_and_sibling_fetch_refuse_inactive_slug_and_wrong_authenticated_identity(
    https_world, tmp_path, monkeypatch, active_choice, auth_case
):
    """Defect class: credential minted or configured for the inactive slug, or authenticated App token response with wrong repository id or visibility accepted."""
    from lu_machinery.common import git_credentials
    from tests.test_agent_github_identity import restricted_payload

    old_slug = "learn-ukrainian/learn-ukrainian-infra-private"
    new_slug = "agentic-machinery/machinery-infra"
    selected_slug = old_slug if active_choice == "old" else new_slug
    inactive_slug = new_slug if active_choice == "old" else old_slug
    selected_url = f"https://github.com/{selected_slug}.git"
    inactive_url = f"https://github.com/{inactive_slug}.git"

    sel_dir = tmp_path / f"selector-{active_choice}-{auth_case}"
    sel_dir.mkdir(mode=0o700)
    sel_file = sel_dir / "selector.yaml"
    sel_file.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "active_slugs": {
                    "machinery": "learn-ukrainian/machinery",
                    "infra-private": selected_slug,
                },
            }
        ),
        encoding="utf-8",
    )
    sel_file.chmod(0o400)
    sel_dir.chmod(0o500)

    shipped = load_fleet_repos()["infra-private"]
    monkeypatch.setattr(sg, "_REGISTRY_PATH", _REAL_REGISTRY)
    monkeypatch.setattr(
        sg,
        "load_fleet_repos",
        lambda: {
            "public": FleetRepo("public", "org/public", https_world[0].name, "public", True),
            "infra-private": dataclasses.replace(shipped, local_name=https_world[1].name),
        },
    )
    monkeypatch.setattr(git_credentials, "real_gh", lambda _env: "/usr/bin/false")

    try:
        # Missing selector refuses credentials and sibling resolution before any network call.
        monkeypatch.delenv("LU_FLEET_REPO_SELECTOR_FILE", raising=False)
        with pytest.raises(git_credentials.SelectorError):
            git_credentials.verification_credentials(selected_url)
        with pytest.raises(sg.Refusal, match="selector unavailable"):
            sg.resolve_repository("infra-private", https_world[0], runner(tmp_path, "https://unused.invalid", None))

        # With a valid selector on a read-only mount, ONLY the active slug gets credentials and canonical origins.
        monkeypatch.setattr(git_credentials, "_is_readonly_mount", lambda _fd: True)
        monkeypatch.setenv("LU_FLEET_REPO_SELECTOR_FILE", str(sel_file))
        active_settings = git_credentials.verification_credentials(selected_url)
        assert active_settings
        assert "http.followRedirects=false" in active_settings
        assert f"http.{selected_url}.followRedirects=false" in active_settings
        assert git_credentials.verification_credentials(inactive_url) == []

        # Expected repository_id / visibility refuses non-App token fallbacks (normal and rescue).
        with pytest.raises(identity.GitHubIdentityError, match="GitHub App installation token"):
            identity.resolve_agent_github_identity(
                environment={"LU_AGENT_GITHUB_TOKEN": TOKEN},
                repository=selected_slug,
                expected_repository_id=1282510453,
                expected_visibility="private",
            )
        with pytest.raises(identity.RescueIdentityError, match="app-directory:missing"):
            identity.resolve_agent_github_identity(
                environment={"HOME": str(tmp_path / "no-app"), "LU_AGENT_GITHUB_TOKEN": TOKEN},
                repository=selected_slug,
                rescue=True,
                expected_repository_id=1282510453,
            )

        # Inactive slug origin is refused by sibling_git before any credential mint or network call.
        mint_calls = []
        monkeypatch.setattr(sg, "resolve_agent_github_identity", lambda **kw: mint_calls.append(kw))
        git(https_world[1], "remote", "set-url", "origin", inactive_url)
        with pytest.raises(sg.Refusal, match="canonical HTTPS"):
            sg.resolve_repository("infra-private", https_world[0], runner(tmp_path, "https://unused.invalid", None))
        assert mint_calls == []

        # Active slug origin resolves and enforces authenticated id, full_name, and visibility on fetch.
        git(https_world[1], "remote", "set-url", "origin", selected_url)
        signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key_file = tmp_path / f"key-{active_choice}-{auth_case}"
        key_file.write_bytes(
            signing_key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        key_file.chmod(0o600)
        monkeypatch.setenv("LU_AGENT_GITHUB_APP_PRIVATE_KEY_FILE", str(key_file))
        monkeypatch.delenv("LU_AGENT_GITHUB_APP_PRIVATE_KEY", raising=False)
        monkeypatch.setattr(sg, "resolve_agent_github_identity", identity.resolve_agent_github_identity)
        monkeypatch.setattr(sg, "revoke_installation_token", identity.revoke_installation_token)

        repo_obj: dict[str, object] = {
            "id": 1282510453,
            "full_name": selected_slug,
            "visibility": "private",
            "private": True,
        }
        if auth_case == "wrong-id":
            repo_obj["id"] = 999999999
        elif auth_case == "wrong-visibility":
            repo_obj["visibility"] = "public"
            repo_obj["private"] = False
        elif auth_case == "contradictory-private":
            repo_obj["private"] = False
        elif auth_case == "missing-id":
            repo_obj.pop("id")

        payload = restricted_payload()
        payload["repositories"] = [repo_obj]
        expected_owner, expected_name = selected_slug.split("/", 1)

        def mint_response(handler):
            if handler.command == "DELETE":
                handler.send_response(204)
                handler.end_headers()
                return
            if handler.command == "GET":
                assert handler.path == f"/repos/{selected_slug}/installation"
                handler.send_response(200)
                handler.end_headers()
                handler.wfile.write(
                    json.dumps(
                        {
                            "id": 4242,
                            "app_id": 123,
                            "client_id": "fixture",
                            "account": {"login": expected_owner},
                            "suspended_at": None,
                        }
                    ).encode()
                )
                return
            assert handler.path == "/app/installations/4242/access_tokens"
            handler.send_response(201)
            handler.end_headers()
            handler.wfile.write(json.dumps(payload).encode())

        def slug_static_response(handler):
            if handler.headers.get("Authorization") != HEADER:
                handler.send_response(401)
                handler.send_header("WWW-Authenticate", 'Basic realm="fixture"')
                handler.end_headers()
                return
            rel = urlsplit(handler.path).path.removeprefix(f"/{selected_slug}.git/").removeprefix(f"/{selected_slug}/")
            target = https_world[2] / rel
            if not target.is_file():
                handler.send_response(404)
                handler.end_headers()
                return
            data = target.read_bytes()
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)

        identity.clear_installation_cache()
        sha = advance(https_world, tmp_path)
        git(https_world[2], "update-server-info")
        with (
            tls_server(tmp_path, mint_response) as (api_url, api_ca, api_requests),
            tls_server(tmp_path, slug_static_response) as (url, ca, fetch_requests),
        ):
            scratch = tmp_path / f"scratch-{active_choice}-{auth_case}"
            scratch.mkdir()
            client = sg.Git(
                scratch,
                https_base_url=url,
                ca_file=ca,
                api_base_url=api_url,
                ssl_context=ssl.create_default_context(cafile=str(api_ca)),
            )
            repo = sg.resolve_repository("infra-private", https_world[0], client)
            assert repo.github == selected_slug
            assert repo.repository_id == 1282510453
            assert repo.visibility == "private"
            if auth_case == "valid":
                assert sg.sync_main(repo, https_world[0], client)["head"] == sha
                assert git(https_world[1], "rev-parse", "HEAD") == sha
                assert fetch_requests and all(header == HEADER for _, header in fetch_requests)
                assert api_requests[1][0] == {"repositories": [expected_name], "permissions": {"contents": "read"}}
            else:
                before = snapshot(https_world[1])
                with pytest.raises(sg.Refusal, match="restricted installation credential unavailable"):
                    sg.sync_main(repo, https_world[0], client)
                assert fetch_requests == []
                assert snapshot(https_world[1]) == before
    finally:
        sel_dir.chmod(0o700)
        sel_file.chmod(0o600)

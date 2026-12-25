"""The Gemini API relay of read-only OpenCode runs (#3162): what it sends, what it returns and what it proves."""

import asyncio
import datetime
import hashlib
import http.server
import ipaddress
import json
import os
import shlex
import socket
import ssl
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.dispatcher import gemini_api_relay as relay
from lu_machinery.dispatcher import write_boundary
from tests.dispatcher.test_placement_dispatch import protocol_server as protocol_server
from tests.dispatcher.test_write_boundary import _run
from tests.dispatcher.test_write_boundary import primary as primary
from tests.helpers.product_tree import configured_roots as configured_roots

KEY = "fixture-relay-credential-0123456789"
BODY = json.dumps({"contents": [{"role": "user", "parts": [{"text": "PROMPT-CONTENT"}]}]}).encode()
NEON = "gemini-4-neon"


def _event(text: str = "ANSWER-CONTENT", version: object = NEON, **extra) -> bytes:
    answer = {"candidates": [{"content": {"parts": [{"text": text}], "role": "model"}}], **extra}
    if version is not None:
        answer["modelVersion"] = version
    return b"data: " + json.dumps(answer).encode() + b"\r\n\r\n"


def _request(target: str = "", *, method: str = "POST", body: bytes = BODY, headers: str | None = None) -> bytes:
    target = target or f"{relay.BASE_URL}/models/{NEON}:streamGenerateContent?alt=sse"
    headers = f"Content-Length: {len(body)}\r\n" if headers is None else headers
    return (f"{method} {target} HTTP/1.1\r\nHost: {relay.RELAY_HOST}\r\nx-goog-api-key: {relay.PLACEHOLDER_KEY}\r\n"
            f"Cookie: worker=1\r\n{headers}\r\n").encode() + body


@pytest.fixture
def google(monkeypatch):
    """A local server standing in for Google: it records each request and plays ``reply(handler)``."""
    seen: list[dict] = []
    fake = SimpleNamespace(seen=seen, status=200, headers={}, chunks=[_event()], play=None)

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            (fake.play or play)(self)

        def begin(self):
            self.send_response(fake.status)
            for name, value in {"Content-Type": "text/event-stream", "Transfer-Encoding": "chunked",
                                **fake.headers}.items():
                self.send_header(name, value)
            self.end_headers()

        def chunk(self, data: bytes):
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")

        def log_message(self, *_args):
            pass

    def play(handler):
        handler.begin()
        for data in (*fake.chunks, b""):
            handler.chunk(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def upstream(_self):
        return await asyncio.open_connection("127.0.0.1", fake.port)

    fake.real_upstream = relay.GeminiApiEgress._upstream
    monkeypatch.setattr(relay.GeminiApiEgress, "_upstream", upstream)
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
        thread.join(30)


@pytest.fixture
def egress(tmp_path, google):
    proxy = relay.GeminiApiEgress(tmp_path / "egress.sock", api_key=KEY, monitor=False)
    try:
        yield proxy
    finally:
        proxy.cleanup()


def _connect(egress) -> socket.socket:
    directory = os.open(egress.endpoint.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        client = socket.socket(socket.AF_UNIX)
        client.settimeout(30)
        client.connect(f"/proc/self/fd/{directory}/{egress.endpoint.name}")  # below the sockaddr_un limit
        return client
    finally:
        os.close(directory)


def _ask(egress, request: bytes) -> bytes:
    with _connect(egress) as client:
        client.sendall(request)
        return b"".join(iter(lambda: client.recv(65536), b""))


def _until(client: socket.socket, marker: bytes) -> bytes:
    data = b""
    while marker not in data:
        received = client.recv(65536)
        assert received, data
        data += received
    return data


def _dechunk(raw: bytes) -> tuple[bytes, bool]:
    """The chunked body's content and whether its final chunk arrived."""
    content = b""
    while raw:
        size, _, raw = raw.partition(b"\r\n")
        if int(size, 16) == 0:
            return content, True
        content, raw = content + raw[:int(size, 16)], raw[int(size, 16) + 2:]
    return content, False


def test_the_relay_adds_the_key_on_the_host_and_proves_the_served_model(egress, google):
    """Defect classes: the worker's own headers or placeholder key reach Google, the request body or an event is
    altered, or the key, a prompt or an answer is kept in the run's evidence."""
    google.chunks = [_event("one"), _event("two")]
    head, _, body = _ask(egress, _request()).partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200 ") and b"text/event-stream" in head
    assert _dechunk(body) == (_event("one") + _event("two"), True)
    [sent] = google.seen
    assert sent["path"] == f"/v1beta/models/{NEON}:streamGenerateContent?alt=sse" and sent["body"] == BODY
    assert sent["headers"] == {"host": relay.UPSTREAM_HOST, "content-type": "application/json",
                               "accept-encoding": "identity", "connection": "close",
                               "content-length": str(len(BODY)), "x-goog-api-key": KEY}
    evidence = egress.gemini_evidence()
    assert evidence == {"model": NEON, "requests": 1, "refused": 0, "answered": 1, "attested": 1, "interrupted": 0,
                        "statuses": {"200": 1}, "model_versions": [NEON]}
    assert relay.refusal(evidence) is None


@pytest.mark.parametrize("request_bytes", [
    _request(f"{relay.BASE_URL}/models/gemini-4-hydrogen:streamGenerateContent?alt=sse"),
    _request(f"{relay.BASE_URL}/models/{NEON}:generateContent"),
    _request(f"{relay.BASE_URL}/models/{NEON}:streamGenerateContent?alt=sse&key=worker"),
    _request(f"{relay.BASE_URL}/cachedContents"),
    _request(f"{relay.BASE_URL}/models/{NEON}:streamGenerateContent?alt=sse", method="GET"),
    _request(f"http://{relay.RELAY_HOST}.attacker.example/v1beta/models/{NEON}:streamGenerateContent?alt=sse"),
    _request(headers="Transfer-Encoding: chunked\r\n"),
    _request(headers="Content-Length: 5\r\nContent-Length: 6\r\n"),
    _request(headers=f"Content-Length: {relay._MAX_REQUEST_BYTES + 1}\r\n", body=b""),
])
def test_the_relay_sends_nothing_but_streaming_neon_requests(egress, google, request_bytes):
    """Defect class: a worker spends the account's credit on another model or method, or reaches another host."""
    assert _ask(egress, request_bytes).startswith(b"HTTP/1.1 403 ")
    assert google.seen == []
    assert (egress.gemini_evidence()["refused"], egress.gemini_evidence()["requests"]) == (1, 0)


def test_requests_for_other_hosts_keep_the_base_proxys_rules(egress, google):
    """Defect class: the relay widens the sandbox's egress for anything but its own host name."""
    assert _ask(egress, b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 403 ")
    assert _ask(egress, b"GET http://127.0.0.1:8765/api/journal HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 403 ")
    assert len(egress.monitor_evidence()["reads"]) == 1  # answered by the Monitor relay's own refusal
    assert google.seen == [] and egress.gemini_evidence()["refused"] == 0


def test_a_thinking_model_keeps_the_connection_alive_without_breaking_an_event(egress, google, monkeypatch):
    """Defect class: the in-sandbox forwarder drops a connection silent for 60 seconds, so a long think before the
    answer or in the middle of an event fails the review, or a keep-alive lands inside an event and corrupts it."""
    monkeypatch.setattr(relay, "_KEEPALIVE_SECONDS", 0.05)
    headers_due, rest_due = threading.Event(), threading.Event()
    event = _event()

    def play(handler):
        assert headers_due.wait(30)
        handler.begin()
        handler.chunk(event[:40])
        assert rest_due.wait(30)
        handler.chunk(event[40:])
        handler.chunk(b"")

    google.play = play
    with _connect(egress) as client:
        client.sendall(_request())
        _until(client, b"HTTP/1.1 102 Processing\r\n\r\n")
        headers_due.set()
        received = _until(client, b": waiting")
        rest_due.set()
        received += b"".join(iter(lambda: client.recv(65536), b""))
    body, complete = _dechunk(received.partition(b"HTTP/1.1 200 OK")[2].partition(b"\r\n\r\n")[2])
    assert complete and body.endswith(event)
    assert set(body.removesuffix(event).split(b"\r\n\r\n")) == {b": waiting", b""}
    assert relay.refusal(egress.gemini_evidence()) is None


@pytest.mark.parametrize(("chunks", "code"), [
    ([_event(version=None)], "gemini_api_unattested"),
    ([_event(version="gemini-4-hydrogen")], "gemini_api_model_mismatch"),
    ([_event(version=f"{NEON}-lite")], "gemini_api_model_mismatch"),
    ([_event(version=7)], "gemini_api_model_mismatch"),
    ([_event(), _event(version="gemini-4-hydrogen")], "gemini_api_model_mismatch"),
    ([b"data: {not json}\r\n\r\n"], "gemini_api_unattested"),
    ([b'data: {"promptFeedback": {"blockReason": "OTHER"}}\r\n\r\n'], "gemini_api_unattested"),
    ([_event(version=f"{NEON}-001")], None),
    ([_event()[:-1], b"\n", _event(version=None)], None),
])
def test_an_answer_whose_model_is_unknown_or_other_fails_the_run(egress, google, chunks, code):
    """Defect class: Google serves another model, or names none, and the run still counts as Neon's."""
    google.chunks = chunks
    _ask(egress, _request())
    refusal = relay.refusal(egress.gemini_evidence())
    assert (refusal and refusal.partition(":")[0]) == code


def test_one_unattested_answer_among_attested_ones_fails_the_run(egress, google):
    """Defect class: one proven answer vouches for another whose model nobody named."""
    _ask(egress, _request())
    google.chunks = [_event(version=None)]
    _ask(egress, _request())
    assert relay.refusal(egress.gemini_evidence()) == (
        "gemini_api_unattested: 1 of 2 answers named no model version")


@pytest.mark.parametrize("evidence", [None, {}, {"model": NEON}, {"model": NEON, "answered": True, "attested": True,
                                                                "model_versions": [NEON]}])
def test_missing_or_malformed_evidence_is_no_proof(evidence):
    """Defect class: a receipt without the relay's evidence passes as proof."""
    assert relay.refusal(evidence).startswith("gemini_api_unattested:")


def test_googles_refusal_reaches_the_run_without_the_key(egress, google):
    """Defect classes: a quota refusal loses its status and retry hint, so OpenCode cannot back off, or an error
    that repeats the key brings it into the sandbox."""
    error = b'{"error": {"code": 429, "message": "quota for ' + KEY.encode() + b'"}}'
    google.status, google.chunks = 429, [error]
    google.headers = {"Content-Type": "application/json", "Retry-After": "7"}
    head, _, body = _ask(egress, _request()).partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 429 ") and b"Retry-After: 7" in head and b"application/json" in head
    assert body == error.replace(KEY.encode(), b"[redacted]")
    assert relay.refusal(egress.gemini_evidence()) == (
        "gemini_api_unattested: the Gemini API gave no complete answer (HTTP 429: 1)")


@pytest.mark.parametrize("cut", [
    b"", b"ffff\r\ndata: {",  # between two chunks, inside one
    b"0\r\n", b"0\r\nX-Trailer: 1\r\n",  # before the empty line that ends the body
])
def test_an_answer_google_cut_off_is_not_handed_on_as_complete(egress, google, cut):
    """Defect class: a stream that breaks off ends cleanly for OpenCode, which takes the part as the whole, or the
    receipt counts it as an answer whose model is proved."""
    def play(handler):
        handler.begin()
        handler.chunk(_event())
        handler.wfile.write(cut)
        handler.wfile.flush()
        handler.connection.shutdown(socket.SHUT_RDWR)

    google.play = play
    _head, _, body = _ask(egress, _request()).partition(b"\r\n\r\n")
    assert _dechunk(body) == (_event(), False)
    assert relay.refusal(egress.gemini_evidence()) == (
        "gemini_api_unattested: the Gemini API gave no complete answer (HTTP 200: 1)")
    google.play = None  # the run asks again
    _ask(egress, _request())
    evidence = egress.gemini_evidence()
    assert (evidence["interrupted"], evidence["answered"], relay.refusal(evidence)) == (1, 1, None)


@pytest.mark.parametrize(("framing", "tail", "complete"), [
    ("chunked", b"\r\n0;name=value\r\nX-Trailer: 1\r\n\r\n", True), ("chunked", b"??0\r\n\r\n", False),
    ("chunked", b"\r\n-1\r\n" + _event("unbounded"), False), (None, b"", False),
])
def test_only_an_answer_proved_whole_ends_cleanly(egress, google, framing, tail, complete):
    """Defect classes: an answer with trailers is refused; one with a broken chunk, or with no length at all, is
    taken as whole; or a negative chunk size reads on without a bound."""
    def play(handler):
        handler.send_response(200)
        if framing:
            handler.send_header("Transfer-Encoding", framing)
        handler.end_headers()
        size = f"{len(_event()):x}\r\n".encode() if framing else b""
        handler.wfile.write(size + _event() + tail)
        handler.wfile.flush()
        handler.connection.shutdown(socket.SHUT_RDWR)

    google.play = play
    _head, _, body = _ask(egress, _request()).partition(b"\r\n\r\n")
    assert _dechunk(body) == (_event(), complete)
    assert (relay.refusal(egress.gemini_evidence()) is None) is complete


def test_an_answer_whose_end_never_reached_the_run_is_not_counted(egress):
    """Defect class: the run hangs up before the answer's end is sent, and the receipt still counts it as proved."""
    class Writer:
        def write(self, data):
            self.last = data

        async def drain(self):
            if self.last == b"0\r\n\r\n":
                raise ConnectionResetError

    async def body():
        yield _event()

    async def stream():
        with pytest.raises(ConnectionResetError):
            await egress._stream(body(), Writer())

    asyncio.run(stream())
    evidence = egress.gemini_evidence()
    assert (evidence["interrupted"], evidence["answered"], evidence["attested"]) == (1, 0, 0)
    assert relay.refusal(evidence).startswith("gemini_api_unattested:")


def test_googles_status_reaches_the_run_when_its_text_is_cut_off(egress, google):
    """Defect class: a quota refusal whose text breaks off loses its status, so OpenCode retries at once."""
    def play(handler):
        handler.send_response(429)
        handler.send_header("Content-Length", "100")
        handler.end_headers()
        handler.wfile.write(b"quota")
        handler.wfile.flush()
        handler.connection.shutdown(socket.SHUT_RDWR)

    google.play = play
    head, _, body = _ask(egress, _request()).partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 429 ") and body == b"quota"


def test_the_key_goes_only_to_a_server_that_proves_it_is_google(egress, google, tmp_path, monkeypatch):
    """Defect class: a redirected name or intercepted connection receives the account's key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, relay.UPSTREAM_HOST)])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(now + datetime.timedelta(days=1))
                   .add_extension(x509.SubjectAlternativeName([x509.DNSName(relay.UPSTREAM_HOST)]), critical=False)
                   .sign(key, hashes.SHA256()))
    pem = tmp_path / "impostor.pem"
    pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    listener = socket.create_server(("127.0.0.1", 0))
    received: list[bytes] = []

    def impostor():
        connection, _ = listener.accept()
        with connection:
            try:
                with context.wrap_socket(connection, server_side=True) as tls:
                    received.append(tls.recv(65536))
            except OSError:
                pass

    thread = threading.Thread(target=impostor, daemon=True)
    thread.start()
    asked: list[str] = []

    async def resolve(_self, host):
        asked.append(host)
        return ["8.8.8.8"]

    async def connect(_self, addresses):
        assert addresses == [ipaddress.ip_address("8.8.8.8")]
        return await asyncio.open_connection(*listener.getsockname())

    monkeypatch.setattr(relay.GeminiApiEgress, "_upstream", google.real_upstream)
    monkeypatch.setattr(relay.GeminiApiEgress, "_resolve", resolve)
    monkeypatch.setattr(relay.GeminiApiEgress, "_connect", connect)
    try:
        assert _ask(egress, _request()).startswith(b"HTTP/1.1 502 ")
    finally:
        thread.join(30)
        listener.close()
    assert asked == ["generativelanguage.googleapis.com"]
    assert received in ([], [b""])


# -- the real boundary ------------------------------------------------------------------------------------------------

_INSIDE = """
import json, os, pathlib, sys, urllib.request
key_file, url, body = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3].encode()
request = urllib.request.Request(url, body, {"Content-Type": "application/json", "x-goog-api-key": "host-relay"})
answer = urllib.request.urlopen(request, timeout=60).read().decode()
told = []
for path in [*pathlib.Path("/run/lu-write-boundary").rglob("*"), pathlib.Path("/proc/self/mountinfo")]:
    if path.is_file() and key_file.parent.name.encode() in path.read_bytes():
        told.append(str(path))
print(json.dumps({"answer": answer, "key_file": key_file.exists(), "parent": key_file.parent.exists(),
                  "told": told, "environment": dict(os.environ)}))
"""


def _key_file(directory: Path) -> Path:
    directory.mkdir(mode=0o700)
    path = directory / "account.key"
    path.write_text(KEY + "\n", encoding="ascii")
    path.chmod(0o600)
    path.with_name("accounts.json").write_text(json.dumps({"key_file": str(path)}))
    return path


def _relay_flags(key_file: Path, accounts: Path | None = None) -> tuple[str, ...]:
    return ("--sources-mcp", "opencode", "--gemini-api-key-file", str(key_file),
            "--gemini-api-accounts-file", str(accounts or key_file.with_name("accounts.json")))


def _inside(primary, google, tmp_path, capfd, key_file):
    probe = tmp_path / "relay_probe.py"
    probe.write_text(_INSIDE)
    url = f"{relay.BASE_URL}/models/{NEON}:streamGenerateContent?alt=sse"
    code, receipt = _run(primary, f"python3 -I {probe} {key_file} '{url}' '{BODY.decode()}'",
                         *_relay_flags(key_file))
    captured = capfd.readouterr()
    assert code == 0 and receipt["status"] == "ran", (receipt, captured.err[-2000:])
    return receipt, json.loads(captured.out.splitlines()[-1]), captured


def test_a_read_only_run_reaches_neon_and_never_holds_the_key(primary, google, tmp_path, monkeypatch, capfd):
    """Defect class (#3162): inside the real read-only boundary the key file, its directory, its content or its
    place is readable, the model is unreachable, or the receipt keeps the key, its place or what was said."""
    key_file = _key_file(Path(os.environ["HOME"]) / ".gemini-fixture")
    monkeypatch.setenv("LU_GEMINI_API_ACCOUNTS_FILE", str(key_file.with_name("accounts.json")))
    receipt, inside, captured = _inside(primary, google, tmp_path, capfd, key_file)
    assert "LU_GEMINI_API_ACCOUNTS_FILE" not in inside["environment"]
    assert inside["answer"].encode() == _event() and google.seen[0]["headers"]["x-goog-api-key"] == KEY
    assert not inside["key_file"] and not inside["parent"] and inside["told"] == []
    everything = json.dumps(receipt) + captured.out + captured.err
    assert KEY not in everything
    assert "PROMPT-CONTENT" not in json.dumps(receipt) and "ANSWER-CONTENT" not in json.dumps(receipt)
    assert str(key_file) not in json.dumps(receipt)
    assert "accounts.json" not in json.dumps(receipt)
    for label in ("<gemini-api-key-file>", "<gemini-api-accounts-file>"):
        assert {"op": "stat", "path": label, "expect_any": ["ENOENT"], "outcome": "ENOENT"} in (
            receipt["canary"]["probes"])


def test_a_failed_key_probe_does_not_say_where_the_key_lies(primary, google, tmp_path, monkeypatch):
    """Defect class: the canary finds the key file inside, and its refusal puts the file's path in the receipt and
    from there in the task record."""
    key_file = _key_file(Path(os.environ["HOME"]) / ".gemini-fixture")
    report = write_boundary._Boundary._report

    def key_seen(self, descriptor):
        outcomes = report(self, descriptor)
        next(row for row in outcomes if row["path"] == str(key_file))["outcome"] = "OK"
        return outcomes

    monkeypatch.setattr(write_boundary._Boundary, "_report", key_seen)
    code, receipt = _run(primary, "true", *_relay_flags(key_file))
    assert code == write_boundary.REFUSED
    assert "stat <gemini-api-key-file> gave OK" in receipt["reason"]
    assert str(key_file) not in json.dumps(receipt)


@pytest.mark.parametrize(("version", "code"), [(NEON, None), ("gemini-4-hydrogen", "gemini_api_model_mismatch")])
def test_the_run_settles_on_the_relays_evidence(primary, google, tmp_path, capfd, version, code):
    """Defect class: the receipt holds the served model but settlement ignores it, so a run another model
    answered is recorded as Neon's."""
    google.chunks = [_event(version=version)]
    _inside(primary, google, tmp_path, capfd, _key_file(Path(os.environ["HOME"]) / ".gemini-fixture"))
    task_file = tmp_path / "wb-test.json"
    write_boundary.receipt_file(task_file).write_text(primary[2].read_text())
    summary, refusal = write_boundary.verify(task_file, "wb-test")
    assert summary["gemini_api"]["model_versions"] == [version]
    assert (refusal and refusal.partition(":")[0]) == code


@pytest.mark.parametrize(("profile", "kept"), [("ukrainian", True), ("code", False)])
def test_a_ukrainian_reviews_sources_calls_are_captured_on_the_host(
    primary, google, tmp_path, monkeypatch, configured_roots, protocol_server, profile, kept,
):
    """Defect class: a Ukrainian review on this route leaves only a count of its Sources calls, so no claim in its
    verdict can be checked against what Sources answered."""
    from lu_machinery.dispatcher import agy_sandbox, store

    nonce, sources_relay = "a" * 32, agy_sandbox.SourcesRelay
    record = {"task_id": "wb-test", "agent": "opencode", "run_nonce": nonce, "review_profile": profile}
    monkeypatch.setattr(store, "read", lambda task_id, **_: record)
    # The stand-in Sources server answers over HTTP, as the peer tunnel does.
    monkeypatch.setattr(agy_sandbox, "SourcesRelay", lambda *args, **kw: sources_relay(*args, **{**kw, "placed": True}))
    capture = write_boundary.sources_capture_path(primary[2].parent, "wb-test", nonce)
    capture.parent.mkdir(exist_ok=True)
    calls = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "opencode", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "verify_word", "arguments": {"word": "щодня"}}},
    ]
    script = f"printf '%s\\n' {shlex.join(map(json.dumps, calls))} | {shlex.join(write_boundary.sources_command())}"
    code, receipt = _run(primary, script, *_relay_flags(_key_file(Path(os.environ["HOME"]) / ".gemini-fixture")))
    assert code == 0 and receipt["sources"]["tools"] == {"verify_word": 1}, receipt
    if not kept:
        assert "capture_sha256" not in receipt["sources"] and not capture.exists()
        return
    kept_calls = capture.read_bytes()
    assert hashlib.sha256(kept_calls).hexdigest() == receipt["sources"]["capture_sha256"]
    [call] = map(json.loads, kept_calls.splitlines())
    assert (call["tool"], call["arguments"]) == ("verify_word", {"word": "щодня"})


@pytest.mark.parametrize("place", ["worktree", "primary", "loose", "missing", "visible", "visible-binding"])
def test_the_boundary_refuses_a_key_the_run_could_read(primary, tmp_path, place):
    """Defect class: the run starts although its key, or the binding that names the keys, lies in a checkout or
    another visible place, or the key is not private to its owner, or the refusal, which the task record keeps,
    names the place."""
    repo, worktree, _ = primary
    root = {"worktree": worktree, "primary": repo, "visible": tmp_path}.get(place, Path(os.environ["HOME"]))
    key_file = _key_file(root / "keys")
    if place == "loose":
        key_file.chmod(0o644)
    elif place == "missing":
        key_file.unlink()
    accounts = tmp_path / "accounts.json" if place == "visible-binding" else None
    if accounts is not None:
        accounts.write_text(json.dumps({"key_file": str(key_file)}))
    marker = tmp_path / "started"
    code, receipt = _run(primary, f"echo started; touch {marker}", *_relay_flags(key_file, accounts))
    assert code == write_boundary.REFUSED and receipt["status"] == "refused", receipt
    assert not marker.exists() and KEY not in json.dumps(receipt) and str(key_file) not in receipt["reason"]
    assert "accounts.json" not in receipt["reason"]
    if place == "visible-binding":
        assert receipt["reason"] == "<gemini-api-accounts-file> lies where the run's view would show it"
    if place in ("worktree", "primary"):
        assert "outside the primary and worktree" in receipt["reason"]


def test_the_relay_flag_is_refused_without_the_binding_to_hide(primary):
    """Defect class: a launcher that forgets the binding starts the run with nobody checking that it is hidden."""
    with pytest.raises(SystemExit) as refused:
        _run(primary, "exit 0", "--sources-mcp", "opencode", "--gemini-api-key-file", "/fixture/account.key")
    assert refused.value.code == 2


@pytest.mark.parametrize("extra", [
    (), ("--sources-mcp", "claude"), ("--sources-mcp", "opencode", "--credential", "/fixture/login"),
    ("--sources-mcp", "opencode", "--snapshot-bytes", "1024"),
])
def test_the_relay_flag_is_refused_beside_another_credential_or_route(primary, extra):
    """Defect class: a run on the relay also receives a saved login, or another provider's run gets the relay."""
    with pytest.raises(SystemExit) as refused:
        _run(primary, "exit 0", "--gemini-api-key-file", "/fixture/account.key",
             "--gemini-api-accounts-file", "/fixture/accounts.json", *extra)
    assert refused.value.code == 2

"""The page-check browser reaches the site under test and nothing else, by the operating system's rule (#3154)."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lu_machinery.ops import page_browser, verify_pages
from tests.wait_helpers import wait_until


def _host_address() -> str:
    """An address of this host that is not loopback; connecting a datagram socket sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]


@pytest.fixture
def outside() -> Iterator[tuple[str, int, list[str]]]:
    """A TCP and a UDP listener on one port of the host's own address, and what reached them."""
    address, hits, done = _host_address(), [], threading.Event()
    with socket.create_server((address, 0)) as tcp, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        port = tcp.getsockname()[1]
        udp.bind((address, port))

        def watch(listener: socket.socket, name: str) -> None:
            listener.settimeout(0.1)
            while not done.is_set():
                try:
                    listener.accept()[0].close() if name == "tcp" else listener.recvfrom(2048)
                    hits.append(name)
                except TimeoutError:
                    continue

        threads = [threading.Thread(target=watch, args=pair) for pair in ((tcp, "tcp"), (udp, "udp"))]
        for thread in threads:
            thread.start()
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):  # the listeners do hear this host
            with socket.socket(socket.AF_INET, kind) as control:
                control.connect((address, port))
                control.send(b"control")
        wait_until(lambda: set(hits) == {"tcp", "udp"}, timeout=10, message="both listeners hear this host")
        hits.clear()
        yield address, port, hits
        done.set()
        for thread in threads:
            thread.join()


@pytest.fixture
def site() -> Iterator[int]:
    class _Page(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"<!doctype html><title>site</title><p>built page</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), _Page) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_port
        server.shutdown()


# Every way a page can open a connection: HTTP, WebSocket, WebRTC (UDP), QUIC and a name lookup.
_LEAVE = """(async (address, port, other) => {
  const settled = (promise) => Promise.race([promise.then(() => "reached", () => "refused"),
                                             new Promise(r => setTimeout(r, 1500, "silent"))]);
  const peer = new RTCPeerConnection({iceServers: [{urls: `stun:${address}:${port}`}]});
  peer.createDataChannel("probe");
  await peer.setLocalDescription(await peer.createOffer());
  const socket = new WebSocket(`ws://${address}:${port}/`);
  const quic = (() => { try { return new WebTransport(`https://${address}:${port}/`).ready; }
                        catch (error) { return Promise.reject(error); } })();
  return {
    title: document.title,
    http: await settled(fetch(`http://${address}:${port}/`, {mode: "no-cors"})),
    socket: await settled(new Promise((yes, no) => { socket.onopen = yes; socket.onerror = no; })),
    quic: await settled(quic),
    name: await settled(fetch("http://example.com/", {mode: "no-cors"})),
    loopback: await settled(fetch(`http://127.0.0.1:${other}/`, {mode: "no-cors"})),
  };
})"""


@pytest.mark.live_network  # this host's own address, never another machine
def test_the_browser_loads_the_site_and_nothing_it_tries_leaves_the_namespace(
    monkeypatch: pytest.MonkeyPatch, site: int, outside: tuple[str, int, list[str]]
) -> None:
    """Defect class: only Chrome's flags keep a page from the network, so a transport they miss gets out (#2655)."""
    address, port, hits = outside
    monkeypatch.setattr(page_browser, "_EGRESS_FLAGS", ())  # the operating system's rule alone has to hold
    monkeypatch.setattr(verify_pages, "_is_allowed_browser_url", lambda url: True)
    deadline = time.monotonic() + 60
    with socket.create_server(("127.0.0.1", 0)) as other:  # a second service on the host's loopback
        other.setblocking(False)
        with verify_pages.ChromeCdpAdapter(deadline=deadline, base_url=f"http://127.0.0.1:{site}") as browser:
            target = browser._send("Target.createTarget", {"url": f"http://127.0.0.1:{site}/"}, deadline=deadline)
            session = browser._send("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True},
                                    deadline=deadline)["sessionId"]

            def evaluate(expression: str) -> object:
                reply = browser._send("Runtime.evaluate", {
                    "expression": expression, "returnByValue": True, "awaitPromise": True,
                }, session_id=session, deadline=deadline)
                return reply["result"].get("value")

            wait_until(lambda: evaluate("document.title") == "site", interval=0.05, message="the site is loaded")
            seen = evaluate(f"{_LEAVE}({json.dumps(address)}, {port}, {other.getsockname()[1]})")
            host = browser._browser._host
            assert host is not None and host.holder is not None
            interfaces = (_descendants(host.holder.pid)[0] / "net/dev").read_text().splitlines()[2:]
        with pytest.raises(BlockingIOError):
            other.accept()
    assert isinstance(seen, dict) and seen.pop("title") == "site"
    assert "reached" not in seen.values()
    assert hits == []
    assert [line.split(":")[0].strip() for line in interfaces] == ["lo"]


def _descendants(root: int) -> list[Path]:
    parents: dict[int, list[int]] = {}
    for process in Path("/proc").glob("[0-9]*"):
        try:
            parent = int((process / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except OSError:
            continue
        parents.setdefault(parent, []).append(int(process.name))
    found, queue = [], [root]
    while queue:
        for child in parents.get(queue.pop(), []):
            found.append(Path("/proc", str(child)))
            queue.append(child)
    return found


def test_the_browser_keeps_its_own_sandbox_and_is_gone_after_stop(site: int) -> None:
    """Defect class: Chrome starts without its sandbox, or a finished check leaves its processes on the host."""
    browser = page_browser.PageBrowser("127.0.0.1", site)
    browser.start(time.monotonic() + 60)
    try:
        assert browser._host is not None and browser._host.browser is not None and browser._host.holder is not None
        holders = _descendants(browser._host.holder.pid)
        launched, commands = browser._host.browser.pid, {}

        def rendering() -> bool:
            commands.update({process: (process / "cmdline").read_bytes()
                             for process in _descendants(launched) if process.exists()})
            return any(b"--type=renderer" in command for command in commands.values())

        wait_until(rendering, timeout=30, message="Chrome starts a renderer")  # after it announces DevTools
        renderers = [process for process, command in commands.items() if b"--type=renderer" in command]
        assert not [command for command in commands.values() if b"--no-sandbox" in command]
        for renderer in renderers:
            assert "Seccomp:\t2" in (renderer / "status").read_text()
            # Chrome's own namespaces, below the ones the browser itself runs in.
            for name in ("user", "net", "pid"):
                assert (renderer / "ns" / name).stat().st_ino != (holders[0] / "ns" / name).stat().st_ino
    finally:
        browser.stop()
    assert not [process for process in (*commands, *holders) if process.exists()]


def test_a_host_that_cannot_isolate_the_browser_gets_a_typed_failure(
    monkeypatch: pytest.MonkeyPatch, site: int, tmp_path: Path
) -> None:
    """Defect class: a failed boundary falls back to a browser on the host's own network."""
    started = tmp_path / "started"
    fake = tmp_path / "browser"
    fake.write_text(f"#!/bin/sh\ntouch {started}\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv(page_browser.BROWSER_BIN_ENV, str(fake))
    real = page_browser._system
    monkeypatch.setattr(page_browser, "_system", lambda name: Path("/bin/false") if name == "bwrap" else real(name))
    with pytest.raises(verify_pages.PageVerifyError) as failure:
        verify_pages.ChromeCdpAdapter(
            deadline=time.monotonic() + 30, base_url=f"http://127.0.0.1:{site}"
        ).__enter__()
    assert failure.value.reason_code == "browser_sandbox_unavailable"
    assert not started.exists()

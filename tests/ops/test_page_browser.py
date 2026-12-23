"""The page-check browser reaches the site under test and nothing else, by the operating system's rule (#3154)."""

from __future__ import annotations

import contextlib
import json
import signal
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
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


@pytest.fixture(params=["127.0.0.1"])
def site(request: pytest.FixtureRequest) -> Iterator[int]:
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

    class _Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if request.param == "::1" else socket.AF_INET

    with _Server((request.param, 0), _Page) as server:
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
        # A renderer has its command line first and turns its system call filter on a moment later.
        wait_until(lambda: all("Seccomp:\t2" in (renderer / "status").read_text() for renderer in renderers),
                   timeout=30, message="every renderer filters its system calls")
        for renderer in renderers:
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


@pytest.mark.parametrize("site", ["::1"], indirect=True)
def test_a_site_on_ipv6_loopback_loads(site: int) -> None:
    """Defect class: verify_run accepts a loopback address that the browser's namespace does not serve."""
    deadline = time.monotonic() + 60
    with verify_pages.ChromeCdpAdapter(deadline=deadline, base_url=f"http://[::1]:{site}") as browser:
        browser._send("Target.createTarget", {"url": f"http://[::1]:{site}/"}, deadline=deadline)
        wait_until(lambda: "site" in [target["title"] for target in browser._send(
            "Target.getTargets", {}, deadline=deadline)["targetInfos"]], interval=0.05, message="the site is loaded")


def test_a_start_that_times_out_leaves_no_namespace_behind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Defect class: the boundary's processes outlive a start that ran out of time."""
    stalled = tmp_path / "stalled.py"
    stalled.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    monkeypatch.setattr(page_browser, "machinery_path", lambda _name: stalled)
    with pytest.raises(page_browser.PageBrowserError) as failure:
        page_browser.HostBrowser(tmp_path, 4321).start(time.monotonic() + 2)
    assert failure.value.reason_code == "browser_startup_timeout"
    left = []
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            if bytes(stalled) in (process / "cmdline").read_bytes():  # bubblewrap's, its init's included
                left.append(process)
    assert not left


@contextlib.contextmanager
def calling(exchange: Path, name: str = "page") -> Iterator[Callable[[], None]]:
    """The page check's side of the exchange, for a ``HostBrowser`` on its own. It yields what ends the check."""
    relay = page_browser._relay([f"unix:{name}.caller=hold"], [], str(page_browser.machinery_path("ops/page_relay.py")),
                                cwd=exchange)  # a short name, for the socket path limit
    try:
        page_browser._ports(relay, time.monotonic() + 30, "the relay did not start")
        yield lambda: page_browser._end(relay, 5)
    finally:
        page_browser._end(relay, 5)


def test_the_browser_ends_with_its_page_check(site: int) -> None:
    """Defect class: a cancelled page check leaves Chrome running on the host."""
    browser = page_browser.PageBrowser("127.0.0.1", site)
    browser.start(time.monotonic() + 60)
    try:
        assert isinstance(browser._host, page_browser.HostBrowser) and browser._host.holder is not None
        assert browser._host.browser is not None and browser._relay is not None and browser._relay.stdin is not None
        left = [process for root in (browser._host.holder, browser._host.browser) for process in _descendants(root.pid)]
        browser._relay.stdin.close()  # as when the check's process ends
        assert left
        wait_until(lambda: not [process for process in left if process.exists()], timeout=10, message="nothing runs")
    finally:
        browser.stop()


def test_the_browser_never_joins_a_namespace_that_took_over_the_process_number(tmp_path: Path) -> None:
    """Defect class: the holder ends, its number is reused, and Chrome joins another sandbox."""
    ended, other = (page_browser.HostBrowser(tmp_path / name, 4321) for name in ("ended", "other"))
    deadline, calls = time.monotonic() + 60, contextlib.ExitStack()
    try:
        for host in (ended, other):
            host.exchange.mkdir()
            calls.enter_context(calling(host.exchange))
            pid = host._hold(Path("/usr/bin/true"), deadline)
        assert ended.init is not None
        signal.pidfd_send_signal(ended.init, signal.SIGKILL)
        wait_until(lambda: page_browser._ended(ended.init), timeout=10, message="the first holder ended")
        with pytest.raises(page_browser.PageBrowserError, match="ended before the browser joined it"):
            ended._launch(Path("/usr/bin/true"), page_browser._system("nsenter"), pid, deadline)
    finally:
        ended.stop()
        other.stop()
        calls.close()


def test_a_reset_by_the_site_closes_the_browsers_connection() -> None:
    """Defect class: a relay hides a crash or a reset, and the check waits for its whole budget instead."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        relay = page_browser._relay([f"tcp:127.0.0.1:0=tcp:127.0.0.1:{server.getsockname()[1]}"], [],
                                    str(page_browser.machinery_path("ops/page_relay.py")))
        try:
            port = page_browser._ports(relay, time.monotonic() + 30, "the relay did not start")[0]
            with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
                client.sendall(b"request")
                far = server.accept()[0]
                assert far.recv(16) == b"request"
                far.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                far.close()  # a reset, not an orderly end
                assert client.recv(1) == b""
        finally:
            page_browser._end(relay, 5)


_READ_TITLE = """
import json, os, time
from lu_machinery.ops.verify_pages import _LoopbackWebSocket

deadline = time.monotonic() + 30
socket = _LoopbackWebSocket(os.environ["LU_PAGE_BROWSER_CDP"], deadline=deadline)

def call(method, params):
    socket.send_text(json.dumps({"id": 1, "method": method, "params": params}), deadline=deadline)
    while (reply := json.loads(socket.recv_text(deadline=deadline))).get("id") != 1:
        pass
    return reply["result"]

call("Target.createTarget", {"url": os.environ["LU_PAGE_BROWSER_URL"]})
while "site" not in [target["title"] for target in call("Target.getTargets", {})["targetInfos"]]:
    pass
"""


@pytest.mark.parametrize("site", ["::1"], indirect=True)
def test_the_command_checks_a_server_that_took_only_ipv6_loopback(site: int) -> None:
    """Defect class: a dev server on the other loopback address looks like a broken page."""
    assert page_browser.main(["--port", str(site), "--", sys.executable, "-c", _READ_TITLE]) == 0


def test_a_relay_that_cannot_start_is_a_typed_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Defect class: a full or broken host crashes the page check instead of giving its reason."""
    monkeypatch.setattr(page_browser.sys, "executable", str(tmp_path / "missing"))
    with pytest.raises(page_browser.PageBrowserError) as failure:
        page_browser.PageBrowser("127.0.0.1", 4321).start(time.monotonic() + 30)
    assert failure.value.reason_code == "browser_sandbox_unavailable"

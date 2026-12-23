"""The page-check browser: Chrome with its own sandbox, in a namespace that reaches one loopback port (#3154).

Chrome's sandbox needs a user namespace of its own. Below bubblewrap it cannot have one: AppArmor takes the
capabilities from everything bubblewrap starts. So bubblewrap only holds the namespaces open, and Chrome joins
them from outside, where its own profile lets it build its sandbox. ``--no-sandbox`` is never an option here.

The namespace has a loopback interface and nothing else. Two relays (``page_relay``) cross it over Unix sockets
in one exchange directory: the site under test goes in on its own port, DevTools comes out. The browser sees
system files read-only and a private, empty home; it sees no user files, no checkout and no host environment.
A step that cannot be set up raises ``PageBrowserError``. Nothing falls back to an unconfined browser.
A read-only worker may create no namespace, so its launcher's broker starts the browser for it.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import html
import http.server
import os
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import IO

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path

BROWSER_BIN_ENV = "LU_VERIFY_BROWSER_BIN"
# Suffixes of a start's own ID: checks of one worker share the directory, and none may take another's socket.
_SITE_SOCKET = ".site"
_DEVTOOLS_SOCKET = ".devtools"
_CALLER_SOCKET = ".caller"
_INSIDE = "/run/page"  # not-a-parameter: a mount point inside the namespace
_HOME_INSIDE = "/run/browser-home"  # not-a-parameter: a mount point inside the namespace
_RELAY_INSIDE = "/run/page-relay.py"  # not-a-parameter: a mount point inside the namespace
_SHARED_PREFIXES = (Path("/usr"), Path("/usr/local"))  # not-a-parameter: installation roots, never shown whole
_LOOPBACK = "127.0.0.1"  # not-a-parameter: the only interface the browser has
_SITE_HOSTS = f"{_LOOPBACK},::1"  # not-a-parameter: a page's address may name either loopback
_DEVTOOLS_PORTS = (9222, 9223)  # not-a-parameter: private to the namespace; the second if the site has the first
_NAMESPACES = ("user", "net", "mnt", "pid", "ipc")
_STOP_GRACE_S = 5.0  # not-a-parameter: bounds a wait for processes already killed
_CANCEL_POLL_S = 0.1  # not-a-parameter: how soon a waiting start notices that it was stopped
_START_S = 60.0  # not-a-parameter: longer than the broker's own bound, so its reason arrives
_ANNOUNCEMENT = re.compile(rb"DevTools listening on ws://127\.0\.0\.1:\d+(/devtools/browser/\S+)")
# Second layer only. The namespace is what keeps the browser on the site's port.
_EGRESS_FLAGS = (
    f"--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE {_LOOPBACK} , EXCLUDE localhost , EXCLUDE ::1",  # not-a-parameter: loopback names
    f"--proxy-server=http://{_LOOPBACK}:0",
    f"--proxy-bypass-list={_LOOPBACK};localhost;[::1]",  # not-a-parameter: loopback names
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-quic",
)


class PageBrowserError(RuntimeError):
    """The browser could not start: a closed ``reason_code`` and a detail without host paths."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(detail)
        self.reason_code, self.detail = reason_code, detail


def _refused(detail: str) -> PageBrowserError:
    return PageBrowserError("browser_sandbox_unavailable", detail)


def _browser_binary() -> Path:
    configured = os.environ.get(BROWSER_BIN_ENV, "").strip()
    names = (configured,) if configured else ("google-chrome", "chromium", "chromium-browser")
    for name in names:
        if found := shutil.which(name):
            return Path(found).resolve()
    raise PageBrowserError("browser_unavailable", "headless browser binary not found")


def _system(name: str) -> Path:
    from lu_machinery.review.isolation import ReviewIsolationError, _resolve_fixed_system_executable

    try:
        return _resolve_fixed_system_executable(name, reject_roots=())
    except ReviewIsolationError:
        raise _refused(f"{name} is not installed") from None


def _system_reads() -> list[Path]:
    """The system files every review sandbox may read. A worker reads through this browser, so it shows no more."""
    from lu_machinery.review.isolation import _SYSTEM_READ_SUBPATHS

    return [Path(path) for path in _SYSTEM_READ_SUBPATHS if path.startswith("/usr/")]


def _font_rules() -> str:
    """The host's packaged font rules, by name and in its order, without anything written on the host itself."""
    packaged = Path("/usr/share/fontconfig")  # not-a-parameter: fontconfig's own path
    host = sorted(Path("/etc/fonts/conf.d").glob("*.conf"))  # not-a-parameter: fontconfig's own path
    rules = [rule for path in host if (rule := path.resolve()).is_relative_to(packaged)]
    return ('<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd"><fontconfig>'
            f"<dir>/usr/share/fonts</dir><cachedir>{_HOME_INSIDE}/fonts</cachedir>"
            + "".join(f"<include ignore_missing=\"yes\">{html.escape(str(rule))}</include>" for rule in rules) + "</fontconfig>")


def _read_until(stream: IO[bytes] | None, done: re.Pattern[bytes], deadline: float,
                cancelled: threading.Event | None = None) -> tuple[bytes, re.Match[bytes] | None]:
    """What the stream sent up to the first match. No match means it ended; ``TimeoutError`` means it did not."""
    if stream is None:
        raise _refused("the browser's output is not piped")
    buffer = b""
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while (match := done.search(buffer)) is None:
            if cancelled is not None and cancelled.is_set():
                raise _refused("the browser was stopped while it started")
            if (remaining := deadline - time.monotonic()) <= 0:
                raise TimeoutError
            if not selector.select(min(remaining, _CANCEL_POLL_S)):
                continue
            if not (chunk := os.read(stream.fileno(), 4096)):
                break
            buffer += chunk
    return buffer, match


def _ended(pidfd: int) -> bool:
    with selectors.DefaultSelector() as selector:  # select() takes no descriptor above 1023
        selector.register(pidfd, selectors.EVENT_READ)
        return bool(selector.select(0))


def _drain(stream: IO[bytes] | None) -> None:
    with contextlib.suppress(OSError, ValueError):
        while stream is not None and stream.read(4096):
            pass


def _relay(routes: list[str], prefix: list[str], script: str, **options) -> subprocess.Popen[bytes]:
    interpreter = str(Path(sys.executable).resolve())
    return subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [*prefix, interpreter, "-I", script, *routes], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True, **options)


def _answer(stream: IO[bytes] | None, done: re.Pattern[bytes], deadline: float, detail: str,
            cancelled: threading.Event | None = None) -> bytes:
    try:
        output, match = _read_until(stream, done, deadline, cancelled)
    except TimeoutError:
        raise PageBrowserError("browser_startup_timeout", f"{detail} in time") from None
    if match is None:
        raise _refused(detail)
    return output


def _ports(relay: subprocess.Popen[bytes], deadline: float, detail: str,
           cancelled: threading.Event | None = None) -> list[int | None]:
    line = _answer(relay.stdout, re.compile(rb"\n"), deadline, detail, cancelled)
    ports: list[int | None] = json_depth.loads(line, max_depth=4)  # not-a-parameter: our own relay's flat list
    return ports


def _end(process: subprocess.Popen[bytes] | None, grace: float) -> None:
    if process is None:
        return
    if process.stdin is not None:
        with contextlib.suppress(OSError):
            process.stdin.close()
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()


class HostBrowser:
    """Chrome and its namespaces, on the side of the boundary that may create them. One object is one start.

    ``stop`` may come from another thread while ``start`` still waits. The start then gives up, and ``stop``
    returns once nothing of it runs.
    """

    def __init__(self, exchange: Path, port: int, name: str = "page") -> None:
        self.exchange, self.port, self.name = exchange, port, name
        self.devtools_port = next(own for own in _DEVTOOLS_PORTS if own != port)
        self.holder: subprocess.Popen[bytes] | None = None
        self.browser: subprocess.Popen[bytes] | None = None
        self.init: int | None = None
        self.cancelled, self.turn = threading.Event(), threading.RLock()

    def start(self, deadline: float) -> str:
        """Start the browser and return its DevTools path once it answers there."""
        with self.turn:
            try:
                if self.cancelled.is_set():
                    raise _refused("the browser was stopped before it started")
                binary, nsenter = _browser_binary(), _system("nsenter")
                pid = self._hold(binary, deadline)
                return self._launch(binary, nsenter, pid, deadline)
            except OSError as exc:
                self.stop()
                raise _refused(f"the browser namespaces failed: {type(exc).__name__}") from exc
            except BaseException:
                self.stop()
                raise

    def _hold(self, binary: Path, deadline: float) -> int:
        """Start bubblewrap around the inner relay and return the pid of the namespaces' init."""
        # The relay is process 1, so the kernel ends everything else with it. Bubblewrap's own would wait for orphans.
        argv = [str(_system("bwrap")), "--as-pid-1", "--unshare-user", "--unshare-net", "--unshare-pid", "--unshare-ipc",
                "--unshare-uts", "--new-session", "--clearenv", "--cap-drop", "ALL"]
        system = [path for path in _system_reads() if path.is_dir()]
        for path in system:
            argv += ["--ro-bind", str(path), str(path)]
        for name in ("bin", "sbin", "lib", "lib64"):
            if (path := Path("/", name)).is_symlink():
                argv += ["--symlink", os.readlink(path), str(path)]
            elif path.is_dir():
                argv += ["--ro-bind", str(path), str(path)]
        argv += ["--proc", "/proc", "--tmpfs", _HOME_INSIDE]
        # Not ``--dev``: its devpts adds a second user namespace, and nobody outside can then join the others.
        for name in ("null", "zero", "full", "random", "urandom"):
            argv += ["--dev-bind", f"/dev/{name}", f"/dev/{name}"]
        argv += ["--symlink", "/proc/self/fd", "/dev/fd"]
        for path in (binary.parent, Path(sys.base_prefix).resolve()):
            # An installation directly in /usr or /usr/local has no directory of its own to show.
            if path not in _SHARED_PREFIXES and not any(path.is_relative_to(root) for root in system):
                argv += ["--ro-bind", str(path), str(path)]
        argv += ["--ro-bind", str(machinery_path("ops/page_relay.py")), _RELAY_INSIDE,
                 "--ro-bind", str(self.exchange), _INSIDE]
        info_read, info_write = os.pipe()
        with os.fdopen(info_read, "rb") as info, socket.socket(socket.AF_UNIX) as devtools, \
                tempfile.TemporaryFile() as fonts:
            try:
                fonts.write(_font_rules().encode())
                fonts.seek(0)
                directory = os.open(self.exchange, os.O_RDONLY | os.O_DIRECTORY)
                try:  # the descriptor path avoids the sockaddr_un length limit
                    devtools.bind(f"/proc/self/fd/{directory}/{self.name}{_DEVTOOLS_SOCKET}")
                finally:
                    os.close(directory)
                devtools.listen(16)
                site = f"unix:{_INSIDE}/{self.name}{_SITE_SOCKET}"
                self.holder = _relay(
                    [f"tcp:{_SITE_HOSTS}:{self.port}={site}", f"fd:{devtools.fileno()}=tcp:{_LOOPBACK}:{self.devtools_port}",
                     f"until=unix:{_INSIDE}/{self.name}{_CALLER_SOCKET}"],  # the namespace ends with its caller
                    [*argv, "--ro-bind-data", str(fonts.fileno()), "/etc/fonts/fonts.conf",  # not-a-parameter: fontconfig's own path
                     "--info-fd", str(info_write), "--"], _RELAY_INSIDE,
                    pass_fds=(info_write, devtools.fileno(), fonts.fileno()), cwd="/")
            finally:
                os.close(info_write)
            detail = "bubblewrap did not start the browser's namespace"
            report = _answer(info, re.compile(rb"\}"), deadline, detail, self.cancelled)
        pid: int = json_depth.loads(report, max_depth=4)["child-pid"]  # not-a-parameter: bubblewrap's flat report
        self.init = os.pidfd_open(pid)  # before anything else can fail: stop() ends the namespace through it
        # Checked after the pidfd is open, so a reused number is refused.
        if int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1]) != self.holder.pid:
            os.close(self.init)
            self.init = None
            raise _refused("the browser's namespace is not bubblewrap's child")
        _ports(self.holder, deadline, detail, self.cancelled)
        return pid

    def _launch(self, binary: Path, nsenter: Path, pid: int, deadline: float) -> str:
        joined: list[int] = []
        try:
            options = []
            for name in _NAMESPACES:
                joined.append(os.open(f"/proc/{pid}/ns/{name}", os.O_RDONLY))
                if os.fstat(joined[-1]).st_ino == os.stat(f"/proc/self/ns/{name}").st_ino:
                    raise _refused(f"the browser would share the host's {name} namespace")
                options.append(f"--{ {'mnt': 'mount'}.get(name, name) }=/proc/self/fd/{joined[-1]}")
            # A pidfd is readable once its process ends. This one still runs, so the number was its own at every open.
            if self.init is None or _ended(self.init):
                raise _refused("the browser's namespace ended before the browser joined it")
            self.browser = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                [str(nsenter), *options, "--preserve-credentials", "--", str(binary),
                 "--headless=new", "--disable-gpu", "--disable-dev-shm-usage",
                 "--disable-background-networking", "--disable-component-update", "--disable-sync",
                 "--no-first-run", "--no-default-browser-check", *_EGRESS_FLAGS,
                 f"--user-data-dir={_HOME_INSIDE}/profile", f"--remote-debugging-port={self.devtools_port}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd="/",
                env={"PATH": "/usr/bin:/bin", "HOME": _HOME_INSIDE, "TMPDIR": _HOME_INSIDE, "LANG": "C.UTF-8"},
                pass_fds=joined, start_new_session=True)
        finally:
            for descriptor in joined:
                os.close(descriptor)
        try:
            _output, match = _read_until(self.browser.stderr, _ANNOUNCEMENT, deadline, self.cancelled)
        except TimeoutError:
            raise PageBrowserError(
                "browser_startup_timeout", "total budget expired waiting for the browser DevTools announcement") from None
        if match is None:
            raise PageBrowserError("browser_unavailable", "sandboxed headless browser exited before exposing DevTools")
        threading.Thread(target=_drain, args=(self.browser.stderr,), daemon=True).start()
        return match.group(1).decode("ascii")

    def stop(self) -> None:
        """End every process in the namespace. Its init takes the browser with it."""
        self.cancelled.set()
        with self.turn:
            init, holder, browser = self.init, self.holder, self.browser
            self.init = self.holder = self.browser = None
            with contextlib.suppress(OSError):  # a read-only worker may have put a directory there
                (self.exchange / (self.name + _DEVTOOLS_SOCKET)).unlink()
            with contextlib.ExitStack() as steps:  # last added runs first, and each runs even if another fails
                steps.callback(_end, browser, _STOP_GRACE_S)
                steps.callback(_end, holder, _STOP_GRACE_S)
                if init is not None:
                    steps.callback(os.close, init)
                    with contextlib.suppress(OSError):
                        signal.pidfd_send_signal(init, signal.SIGKILL)


class _BrokerBrowser:
    """The same browser for a read-only worker: its launcher's broker owns it outside the worker's sandbox."""

    def __init__(self, port: int, name: str) -> None:
        self.port, self.name, self.stop_wait = port, name, _STOP_GRACE_S

    def _call(self, payload: dict[str, object], timeout: float) -> dict[str, str]:
        from lu_machinery.dispatcher.write_boundary import broker_call

        reply = broker_call("page-browser", payload, timeout=timeout)
        try:
            answer: dict[str, str] = json_depth.loads(reply["stdout"], max_depth=4)  # not-a-parameter: the broker's flat answer
        except ValueError:
            raise _refused(f"the read-only boundary gave no browser: {str(reply['stderr']).strip()[:200]}") from None
        if reply["returncode"] != 0:
            raise PageBrowserError(answer["reason_code"], answer["detail"])
        return answer

    def start(self, deadline: float) -> str:
        # The monotonic clock is the host's, so the broker keeps the same deadline, time in its queue included.
        try:
            if (remaining := deadline - time.monotonic()) <= 0:
                raise TimeoutError
            return self._call({"action": "start", "browser": self.name, "port": self.port, "deadline": deadline},
                              remaining)["devtools"]
        except TimeoutError:
            self.stop_wait = _CANCEL_POLL_S  # no time is left to wait for the broker's queue
            raise PageBrowserError("browser_startup_timeout", "the launcher did not start the browser in time") from None

    def stop(self) -> None:
        with contextlib.suppress(OSError, PageBrowserError):  # the broker runs it even if nobody waits for the answer
            self._call({"action": "stop", "browser": self.name}, self.stop_wait)


class PageBrowser:
    """A sandboxed browser for one loopback site, used from the process that checks the page."""

    def __init__(self, host: str, port: int) -> None:
        self.site = f"tcp:{host}:{port}"
        self.port, self.name = port, uuid.uuid4().hex
        self._scratch: tempfile.TemporaryDirectory[str] | None = None
        self._relay: subprocess.Popen[bytes] | None = None
        self._host: HostBrowser | _BrokerBrowser | None = None

    def start(self, deadline: float) -> str:
        """Start the browser and return its DevTools WebSocket URL on this side's loopback."""
        from lu_machinery.dispatcher.write_boundary import PAGE_BROWSER_INSIDE, broker_path

        try:
            if broker_path() is None:
                self._scratch = tempfile.TemporaryDirectory(dir="/tmp", prefix="lu_vp_")  # not-a-parameter: short, for the socket path limit
            exchange = PAGE_BROWSER_INSIDE if self._scratch is None else Path(self._scratch.name)
            self._relay = _relay(
                [f"unix:{exchange / self.name}{_SITE_SOCKET}={self.site}",
                 f"tcp:{_LOOPBACK}:0=unix:{exchange / self.name}{_DEVTOOLS_SOCKET}",
                 f"unix:{exchange / self.name}{_CALLER_SOCKET}=hold"],
                [], str(machinery_path("ops/page_relay.py")))
            port = _ports(self._relay, deadline, "the page relay did not start")[1]
            self._host = (_BrokerBrowser(self.port, self.name) if self._scratch is None
                          else HostBrowser(exchange, self.port, self.name))
            return f"ws://{_LOOPBACK}:{port}{self._host.start(deadline)}"
        except OSError as exc:
            self.stop()
            raise _refused(f"the browser could not be set up: {type(exc).__name__}") from exc
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        host, relay, scratch = self._host, self._relay, self._scratch
        self._host = self._relay = self._scratch = None
        with contextlib.ExitStack() as steps:  # last added runs first, and each runs even if another fails
            if scratch is not None:
                steps.callback(scratch.cleanup)
            steps.callback(_end, relay, _STOP_GRACE_S)
            if host is not None:
                steps.callback(host.stop)


class _Files(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.page_browser",
        description="Run a page-check command with a sandboxed Chrome that reaches one local site and nothing else.\n"
                    "Works on the host and inside a read-only worker. Use it instead of launching a browser.",
        epilog="Example:\n  python -m lu_machinery.ops.page_browser --directory site/dist -- node check.mjs\n"
               "The command gets LU_PAGE_BROWSER_CDP (for Playwright's chromium.connectOverCDP) and LU_PAGE_BROWSER_URL.\n"
               "Outputs: the command's own output.\n"
               "Exit codes: the command's status, or 3 with a reason on stderr when the browser cannot start.\n"
               "Related: docs/runbooks/page-browser.md",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    site = parser.add_mutually_exclusive_group(required=True)
    site.add_argument("--directory", type=Path, help="Serve this built site while the command runs")
    site.add_argument("--port", type=int, help="Use the site already served on this loopback port")
    parser.add_argument("command", nargs="+", help="The page check, after --")
    args = parser.parse_args(argv)
    with contextlib.ExitStack() as cleanup:
        port = args.port
        if args.directory is not None:
            if not args.directory.is_dir():
                parser.error("--directory is not a directory")
            server = cleanup.enter_context(http.server.ThreadingHTTPServer(
                (_LOOPBACK, 0), functools.partial(_Files, directory=args.directory)))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cleanup.callback(server.shutdown)
            port = server.server_port
        # A server already running may listen on either loopback address; the name finds both.
        browser = PageBrowser(_LOOPBACK if args.directory else "localhost", port)  # not-a-parameter: loopback's name
        try:
            devtools = browser.start(time.monotonic() + _START_S)
        except PageBrowserError as exc:
            print(f"page browser: {exc.reason_code}: {exc.detail}", file=sys.stderr)
            return 3
        cleanup.callback(browser.stop)
        env = {**os.environ, "LU_PAGE_BROWSER_CDP": devtools, "LU_PAGE_BROWSER_URL": f"http://{_LOOPBACK}:{port}/",
               "NO_PROXY": _LOOPBACK, "no_proxy": _LOOPBACK}  # a read-only worker's proxy refuses loopback
        return subprocess.run(args.command, env=env, check=False).returncode  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit


if __name__ == "__main__":
    raise SystemExit(main())

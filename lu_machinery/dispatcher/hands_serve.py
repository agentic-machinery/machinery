"""The peer server's half of the placement ``Hands`` protocol: one verb per SSH session, behind a forced command.

Main reaches a peer server through one key whose ``authorized_keys`` line is ``authorized_key_line``: ``restrict``
(no port, agent or X11 forwarding, no PTY, no ``~/.ssh/rc``), ``from=`` main's private address, and ``command=``
this module with its settings file. sshd then runs that command whatever the client asked for and passes the
client's text in ``SSH_ORIGINAL_COMMAND`` (sshd(8), "AUTHORIZED_KEYS FILE FORMAT").

That text is one bounded JSON request checked against a strict per-verb schema. Data travels on stdin (``put``'s
chunk, ``stage``'s file, ``import_head``'s Git pack) and stdout (``follow`` hints, one JSON header line,
then ``get`` or ``artifacts`` bytes).
No shell runs and nothing calls ``sudo``. Every child is an argv list (``systemd-run --user``, ``systemctl --user``, ``git``).

Each launch is the transient user unit ``placement.unit_name(h, n)``, started with ``systemd-run --user --collect``.
Its ``ExecStartPre`` is the gate: no fence, and the launch digest recomputed from the run's identity, this server's
name and the committed inputs. Its ``ExecStopPost``, which systemd runs after the service is stopped
(systemd.service(5)), writes the seal from the main process's ``$EXIT_CODE`` and ``$EXIT_STATUS`` and the unit's
``$SERVICE_RESULT`` (systemd.exec(5)); it seals nothing while ``$MAINPID`` is set, since systemd unsets it once the
main process has exited. Main addresses every launch by that unit name and never needs a process ID.

The unit's main process (``exec``) launches the provider after verifying the gate and the uploaded inputs: a
read-only run inside the write boundary, or a write run as main launches a write worker, which publishes its own
branch and pull request; its commits also leave as a bundle main lands when the worker did not publish them. Main
publishes a read-only run's deferred Fleet delivery after import and settlement.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit

# Main starts a new process for each check or follow request. Only what these two verbs need is
# imported at the top; a verb that needs more of the package imports it itself (#3233).
from lu_machinery.common import json_depth
from lu_machinery.dispatcher import placement_base
from lu_machinery.dispatcher.placement_base import input_manifest_digest as inputs_digest

PROTOCOL = 1
# One byte on the existing channel. An older peer ignores stdin for hello, and an older main sends EOF.
PRESSURE_REQUEST = b"P"
PRESSURE_FIELDS = ("cpu_avg10", "cpu_avg60", "io_full_avg60", "sample_age_s")
REQUEST_MAX_BYTES = 4096
_LIST_REPLY_MAX_BYTES = 1024 * 1024  # not-a-parameter: matches SshHands default reply_max_bytes ceiling
MAX_LAUNCH = 9999
MAX_SIZE = 2**53
MONITOR_HOST_ID_ENV = "LU_MONITOR_HOST_ID"  # the Fleet server identity telemetry emitters read
# Far beyond the life of any request: main's client timeout and every server timeout are minutes.
TOMBSTONE_RETENTION_MIN_S = 24 * 3600.0
_H = re.compile(r"[0-9a-f]{24}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_INVOCATION = re.compile(r"[0-9a-f]{32}")
# One absolute path as one word of a systemd unit command line, an authorized_keys command or an ssh option: no
# token or specifier (%), variable ($), tilde, quote, backslash, space or control character can reach the parser
# of systemd, sshd or ssh, so the path is read as exactly this one file.
SAFE_PATH = re.compile(r"/[A-Za-z0-9/._+-]*")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*")
_URL = re.compile(r"[\x21-\x7e]{1,512}")
_PUBLIC_KEY = re.compile(r"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5[A-Za-z0-9+/]{48,52}={0,2}")
_SLICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.slice")
_UNIT_SELF = "lu_machinery.dispatcher.hands_serve"
_ACTIVE_STATES_QUIET = frozenset({"inactive", "failed"})
_LOCAL_POLL_S = 0.05
FOLLOW_INTERVAL_S = 3.0  # not-a-parameter: v1 follow heartbeat, well inside the normal check interval
_PROBE_STALE_S = 3600.0
# Output names the protocol owns: ``get`` serves "seal" from the launch, "scratch-settle" settles task scratch,
# and main rebuilds "task.json" itself.
_RESERVED_OUTPUTS = frozenset({"seal", "task.json", "scratch-settle"})


def sources_available() -> bool:
    """Cheap hello hint only. The bound Ukrainian launch must also negotiate the actual protocol."""
    from lu_machinery.ops import verify_run

    status, _, elapsed, _ = verify_run._exchange(
        verify_run.DEFAULT_SOURCES + "/health", method="GET", timeout=2.0, guarded=True,
    )
    return status == 200 and elapsed < 2.0


def runnable_models() -> list[str] | None:
    """The model IDs a worker here admits: this server's own catalog, its overlay included, without retired models.
    ``None`` when the catalog cannot be read."""
    from lu_machinery.review.model_catalog import load_model_catalog

    try:
        models = load_model_catalog()["models"]
    except (OSError, ValueError):
        return None
    return sorted(name for name, entry in models.items() if entry["lifecycle"] != "retired")


def runnable_accounts() -> list[str]:
    """``<agent>:<label>`` for every account a worker here can bind: labels only, never a path, identity or secret.

    Claude's and AGY's default label needs no binding and is always listed; its login is not probed. Any other label
    is listed only when this server's private binding file binds it to a private directory that exists. A Codex
    subscription, the default one included, is listed only while its login is usable (``require_usable_codex_login``).
    """
    from lu_machinery.agent_runtime import agy_accounts, attempt_boundary, codex_accounts

    def claude_home(label: str) -> None:
        with attempt_boundary._open_claude_directory(attempt_boundary.load_claude_account_binding(label).config_dir):
            pass

    def codex_login(label: str) -> None:
        if label in codex_accounts.CODEX_SUBSCRIPTION_ACCOUNTS:
            codex_accounts.require_usable_codex_login(label)
        else:
            codex_accounts.codex_account_home(label)

    found = [f"agy:{agy_accounts.DEFAULT_AGY_ACCOUNT}", f"claude:{attempt_boundary.DEFAULT_CLAUDE_ACCOUNT}"]
    bound: tuple[tuple[str, tuple[str, ...], Callable[[str], object]], ...] = (
        ("agy", agy_accounts.AGY_BOUND_ACCOUNTS, agy_accounts.agy_account_home),
        ("claude", tuple(label for label in attempt_boundary.CLAUDE_ACCOUNT_LABELS
                         if label != attempt_boundary.DEFAULT_CLAUDE_ACCOUNT),
         claude_home),
        ("codex", codex_accounts.CODEX_ACCOUNT_LABELS, codex_login),
    )
    for agent, labels, binding in bound:
        for label in labels:
            with suppress(OSError, ValueError):  # each reader's typed refusal is a ValueError
                binding(label)
                found.append(f"{agent}:{label}")
    return sorted(found)


def memory_pressure(proc_root: Path = Path("/proc")) -> dict[str, float | int | None]:
    """Read peer ``/proc/pressure/memory`` for ``hello``; any failure reports unknown (``None``) fields (#2960)."""
    from lu_machinery.orchestration import dispatch_admission

    sample = dispatch_admission.read_memory_pressure(proc_root)
    if (
        sample.error is not None
        or sample.avg10 is None
        or sample.avg60 is None
        or sample.avg300 is None
        or sample.total is None
    ):
        return {
            "memory_psi_some_avg10": None,
            "memory_psi_some_avg60": None,
            "memory_psi_some_avg300": None,
            "memory_psi_some_total": None,
            "memory_psi_age_s": None,
        }
    return {
        "memory_psi_some_avg10": sample.avg10,
        "memory_psi_some_avg60": sample.avg60,
        "memory_psi_some_avg300": sample.avg300,
        "memory_psi_some_total": sample.total,
        "memory_psi_age_s": 0.0,
    }


class Refusal(Exception):
    """A typed refusal; the client sees ``{"ok": false, "code": <code>}``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class NoAnswer(Exception):
    """A passing condition about which this server proves nothing: the host lock held too long, a systemd or git
    call that timed out, a user manager out of reach, a start or stop whose outcome is unknown, or an interrupted
    stream. The command exits without a complete reply so main can ask again."""


# --------------------------------------------------------------------------------------------------- settings


@dataclass(frozen=True)
class ServeSettings:
    """The peer server's settings file. ``server`` is the name main uses for this host (it enters every launch
    digest); ``repositories`` maps a registered origin URL to the primary checkout ``prepare`` adds worktrees to."""

    server: str
    state_root: Path
    wheel_sha256: str
    repositories: Mapping[str, Path] = field(default_factory=dict)
    cgroup_root: Path = Path("/sys/fs/cgroup")
    runner_slice: str = "actions-runners.slice"
    put_quota_bytes: int = 64 * 1024 * 1024
    chunk_bytes: int = 8 * 1024 * 1024
    stop_timeout_s: int = 20
    lock_timeout_s: float = 30.0
    systemd_timeout_s: float = 60.0
    git_timeout_s: float = 300.0
    # How long a released run's tombstone outlives its last release. Until then a late prepare, put or start for
    # that run is refused ``released``. At least ``TOMBSTONE_RETENTION_MIN_S``.
    tombstone_retention_s: float = 7 * 24 * 3600.0

    def __post_init__(self) -> None:
        if not placement_base._ID.fullmatch(self.server) or self.server == placement_base.MAIN:
            raise ValueError("server must be a server name other than main")
        if not placement_base._SHA256.fullmatch(self.wheel_sha256):
            raise ValueError("wheel_sha256 must be 64 lowercase hex digits")
        for name in ("state_root", "cgroup_root"):
            if not isinstance(getattr(self, name), Path) or not getattr(self, name).is_absolute():
                raise ValueError(f"{name} must be an absolute path")
        for url, path in self.repositories.items():
            if (not isinstance(url, str) or not _URL.fullmatch(url) or not isinstance(path, Path)
                    or not path.is_absolute()):
                raise ValueError("repositories maps an origin URL to an absolute checkout path")
        if not _SLICE.fullmatch(self.runner_slice) or "" in self.runner_slice.removesuffix(".slice").split("-"):
            # systemd.unit(5): a dash in a slice name is a nesting step, never doubled, leading or trailing.
            raise ValueError("runner_slice must name a slice unit")
        for name in ("put_quota_bytes", "chunk_bytes", "stop_timeout_s", "lock_timeout_s", "systemd_timeout_s",
                     "git_timeout_s", "tombstone_retention_s"):
            value = getattr(self, name)
            if (isinstance(value, bool) or not isinstance(value, int | float) or value <= 0
                    or (isinstance(value, float) and not math.isfinite(value))):
                raise ValueError(f"{name} must be a positive number")
        if self.tombstone_retention_s < max(TOMBSTONE_RETENTION_MIN_S, self.lock_timeout_s + self.git_timeout_s
                                            + self.systemd_timeout_s):
            # A request sent before a release answered must still find its tombstone: it may be in flight for the
            # client's timeout, then wait for the lock and behind a slow git or systemd call.
            raise ValueError("tombstone_retention_s must be at least a day and exceed the request timeouts")
        if not isinstance(self.stop_timeout_s, int) or 3 * self.stop_timeout_s > self.systemd_timeout_s:
            # A blocking stop waits for SIGTERM, then SIGKILL, then ExecStopPost, each up to TimeoutStopSec.
            raise ValueError("stop_timeout_s must be whole seconds, at most a third of systemd_timeout_s")

    @classmethod
    def from_mapping(cls, raw: object) -> ServeSettings:
        """Validate a settings document; an unknown key or a wrong type is refused, never ignored."""
        if not isinstance(raw, dict):
            raise ValueError("settings must be an object")
        known = {item.name for item in fields(cls)}
        if set(raw) - known:
            raise ValueError(f"unknown keys {sorted(set(raw) - known)}")
        values: dict[str, Any] = dict(raw)
        for name in ("state_root", "cgroup_root"):
            if name in values:
                if not isinstance(values[name], str):
                    raise ValueError(f"{name} must be a path string")
                values[name] = Path(values[name])
        if "repositories" in values:
            repositories = values["repositories"]
            if not isinstance(repositories, dict) or not all(isinstance(p, str) for p in repositories.values()):
                raise ValueError("repositories must map origin URLs to path strings")
            values["repositories"] = {url: Path(path) for url, path in repositories.items()}
        for name in ("server", "wheel_sha256", "runner_slice"):
            if name in values and not isinstance(values[name], str):
                raise ValueError(f"{name} must be a string")
        try:
            return cls(**values)
        except TypeError as exc:
            raise ValueError(f"missing keys: {exc}") from None

    @classmethod
    def load(cls, path: Path) -> ServeSettings:
        return cls.from_mapping(json_depth.loads(path.read_text(encoding="utf-8"), max_depth=8,
                                                 object_pairs_hook=_unique_keys))


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError("duplicate key")
    return doc


def authorized_key_line(public_key: str, *, python: str, settings: str, main_address: str) -> str:
    """The one ``authorized_keys`` line for main's key: every forwarding off, main's address only, this command."""
    if not _PUBLIC_KEY.fullmatch(public_key):
        raise ValueError("public_key must be one ssh-ed25519 key without a comment")
    for name, value in (("python", python), ("settings", settings)):
        if not SAFE_PATH.fullmatch(value):
            raise ValueError(f"{name} must be an absolute path of safe characters")
    address = ipaddress.ip_address(main_address)
    # ``is_private`` is an ipaddress property, not a method.
    if str(address) != main_address or not address.is_private:  # nosemgrep: python.lang.maintainability.is-function-without-parentheses
        raise ValueError("main_address must be a canonical private IP address")
    return f'restrict,from="{address}",command="{python} -I -m {_UNIT_SELF} --settings {settings}" {public_key}'


# ------------------------------------------------------------------------------------------------- requests


def _is_size(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_SIZE


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_mode(value: object) -> bool:
    return isinstance(value, str) and value in placement_base.PLACED_MODES


def _is_push_gate(value: object) -> bool:
    return value is None or placement_base.is_push_gate(value)


def _is_launch(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_LAUNCH


def _is_branch(value: object) -> bool:
    return (isinstance(value, str) and bool(_BRANCH.fullmatch(value)) and len(value) <= 200
            and ".." not in value and not value.endswith((".lock", ".")))


def _is_optional_branch(value: object) -> bool:
    return value is None or _is_branch(value)


def _is_optional_commit(value: object) -> bool:
    return value is None or (isinstance(value, str) and bool(_COMMIT.fullmatch(value)))


def _is_spec(value: object) -> bool:
    return (isinstance(value, dict) and set(value) == {"branch", "origin_url", "head", "base"}
            and all(isinstance(item, str) for item in value.values())
            and _is_branch(value["branch"])
            and bool(_URL.fullmatch(value["origin_url"]))
            and bool(_COMMIT.fullmatch(value["head"])) and bool(_COMMIT.fullmatch(value["base"])))


def _matches(pattern: re.Pattern[str]) -> Callable[[object], bool]:
    return lambda value: isinstance(value, str) and bool(pattern.fullmatch(value))


_FIELD: dict[str, Callable[[object], bool]] = {
    "h": _matches(_H), "task_id": _matches(placement_base._ID), "nonce": _matches(placement_base._NONCE),
    "selected": _matches(re.compile("[01]{1,2048}")),  # one bit per numbered artifact, within REQUEST_MAX_BYTES
    "name": _matches(placement_base._BLOB), "sha256": _matches(placement_base._SHA256),
    "launch_digest": _matches(placement_base._SHA256), "total": _is_size, "offset": _is_size, "length": _is_size,
    "limit": _is_size, "n": _is_launch, "linger": _is_bool, "spec": _is_spec,
    "origin_url": _matches(_URL), "head": _matches(_COMMIT), "base": _is_optional_commit,
    "source_task_id": _matches(placement_base._ID), "source_nonce": _matches(placement_base._NONCE),
    "continuation": _matches(re.compile(r"\{[^{}]+\}")),
    "mode": _is_mode, "push_gate": _is_push_gate, "branch": _is_optional_branch,
}
SCHEMA: dict[str, frozenset[str]] = {
    "probe_session": frozenset({"continuation"}),
    "hello": frozenset(),
    "test_slots": frozenset(),
    "logins": frozenset(),
    "codex_logins": frozenset(),  # asked by a main that does not know ``logins`` yet; it refuses rows of other accounts
    "can_run": frozenset({"origin_url", "head", "mode", "push_gate", "branch"}),
    "import_head": frozenset({"origin_url", "head", "base", "length"}),
    "prepare": frozenset({"h", "task_id", "nonce", "spec"}),
    "put": frozenset({"h", "name", "sha256", "total", "offset", "length"}),
    "stage": frozenset({"h", "source_task_id", "source_nonce", "sha256", "length"}),
    "start": frozenset({"h", "n", "launch_digest"}),
    "check": frozenset({"h"}),
    "watch": frozenset({"h", "n"}),
    "follow": frozenset(),
    "stop": frozenset({"h", "linger"}),
    "artifacts": frozenset({"h", "n", "selected"}),
    "get": frozenset({"h", "n", "name", "offset", "limit"}),
    "release": frozenset({"h"}),
    "retain": frozenset({"h"}),  # a release that leaves the run's files in trash/<h>
    "list": frozenset(),
}


def parse_request(raw: str | None) -> dict[str, Any]:
    """One request: ``{"v": 1, "verb": <verb>, ...}`` with exactly that verb's fields, each of its exact type."""
    if raw is None:
        raise Refusal("request_missing")
    if len(raw.encode("utf-8", "surrogateescape")) > REQUEST_MAX_BYTES:
        raise Refusal("request_too_large")
    try:
        doc = json_depth.loads(raw, max_depth=3, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise Refusal("request_invalid") from None
    if not isinstance(doc, dict) or type(doc.get("v")) is not int or doc["v"] != PROTOCOL:
        raise Refusal("request_invalid")
    verb = doc.get("verb")
    if not isinstance(verb, str) or verb not in SCHEMA:
        raise Refusal("verb_unknown")
    if set(doc) != SCHEMA[verb] | {"v", "verb"} or not all(_FIELD[key](doc[key]) for key in SCHEMA[verb]):
        raise Refusal("request_invalid")
    return doc


def _no_constant(name: str) -> object:
    raise ValueError(name)


# ----------------------------------------------------------------------------------------------- the host


def _refusing_function(exc: BaseException) -> str:
    """The innermost function of this package that ``exc`` passed through, as ``module.function``: names from the
    code only, never a file path or a value."""
    name, trace = "unknown", exc.__traceback__
    while trace is not None:
        # The spec keeps the module's own name when ``python -m`` runs it as ``__main__``.
        module = str(getattr(trace.tb_frame.f_globals.get("__spec__"), "name", ""))
        if module.startswith("lu_machinery."):
            name = f"{module.removeprefix('lu_machinery.')}.{trace.tb_frame.f_code.co_name}"
        trace = trace.tb_next
    return name


class Host:
    """The peer server's state: ``<state_root>/runs/<h>/`` per run, ``tombstones/<h>`` per released run, and one
    lock that makes prepare, put, stage, start, check, stop, get, release and list one step each. A run directory
    enters ``runs/`` from ``staging/`` and leaves it for ``trash/``, each by one rename.

    A verb answers only for state that is on disk. What an interrupted call may have left unsynced (a renamed run, a
    published blob, an input record, a partial file, a moved run, any name a verb reports or refuses on) is synced
    before the answer, never trusting that the interrupted call's sync happened; a checkout git wrote is synced
    with its whole filesystem."""

    def __init__(self, settings: ServeSettings, settings_path: Path) -> None:
        self.settings = settings
        self.settings_path = settings_path
        self.root = settings.state_root

    # -- layout

    def run_dir(self, h: str) -> Path:
        return self.root / "runs" / h

    def tombstone(self, h: str) -> Path:
        return self.root / "tombstones" / h

    def launch_dir(self, h: str, n: int) -> Path:
        return self.run_dir(h) / "launches" / str(n)

    def launches(self, h: str, *, sync: bool = True) -> list[int]:
        """The run's launch numbers, by default synced first (an interrupted start may have left one unsynced)."""
        names = _names(self.run_dir(h) / "launches")
        if sync and names:
            placement_base._fsync_dir(self.run_dir(h) / "launches")
        return sorted(int(name) for name in names if name.isdigit() and str(int(name)) == name)

    def _open_lock(self) -> int:
        try:
            info = os.lstat(self.root)
        except FileNotFoundError:
            raise Refusal("state_root_unsafe") from None
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise Refusal("state_root_unsafe")
        return os.open(self.root / "lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """The host lock, bounded: a holder that never lets go makes the next request ``busy``, never a hang."""
        fd = self._open_lock()
        try:
            deadline = time.monotonic() + self.settings.lock_timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise NoAnswer("busy") from None
                    # A bounded lock poll: flock has no timeout of its own.
                    time.sleep(_LOCAL_POLL_S)  # nosemgrep: python.lang.best-practice.arbitrary-sleep
            yield
        finally:
            os.close(fd)

    def _open_run(self, h: str) -> Path:
        """The run directory a mutating verb may act on: never a released (tombstoned) or fenced run."""
        run = self.run_dir(h)
        if self._tombstoned(h) or not run.is_dir():
            raise Refusal("released")
        if self._fenced(h):
            raise Refusal("fenced")
        return run

    def _tombstoned(self, h: str) -> bool:
        return _synced(self.tombstone(h))

    def _fenced(self, h: str) -> bool:
        return _synced(self.run_dir(h) / "fence")

    # -- systemd

    def _systemd(self, *argv: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        tool = shutil.which(argv[0])
        if tool is None:
            raise Refusal("systemd_unavailable")
        try:
            # A fixed argv list; no shell. ``--user``: this server's own manager, never the system one.
            return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                [tool, "--user", *argv[1:]], capture_output=True, text=True, check=False,
                timeout=self.settings.systemd_timeout_s, input=stdin)
        except subprocess.TimeoutExpired:
            raise NoAnswer("systemd_timeout") from None

    def unit_active(self, unit: str) -> bool:
        """True while systemd holds the unit in a state that can run code: not collected, inactive or failed.

        An inactive or failed unit has run its ``ExecStopPost`` and has no main process; ``--collect`` removes it
        soon after. A stop answered before that removal therefore reads quiet once its cgroup is gone too.
        """
        return self._unit_state(unit) not in _ACTIVE_STATES_QUIET

    def _unit_state(self, unit: str) -> str:
        """The unit's ``ActiveState``; ``inactive`` for a unit that systemd no longer holds."""
        done = self._systemd("systemctl", "show", "--property=LoadState,ActiveState", unit)
        if done.returncode != 0:
            # The user manager can be briefly out of reach (a restart, or a peer still booting): that passes, so
            # it is no answer, never a refusal that would keep the peer quarantined after the manager is back.
            raise NoAnswer("systemd_unavailable")
        props: dict[str, str] = {}
        for line in done.stdout.splitlines():
            name, sep, value = line.partition("=")
            if sep:
                props[name] = value
        if set(props) != {"LoadState", "ActiveState"}:
            raise Refusal("systemd_unavailable")
        return "inactive" if props["LoadState"] == "not-found" else props["ActiveState"]

    def cgroup_present(self, h: str, n: int) -> bool:
        """The cgroup the gate recorded from inside the unit still exists; no record means the gate never ran."""
        path = self._launch_cgroup(h, n)
        return path is not None and path.exists()

    def _launch_cgroup(self, h: str, n: int) -> Path | None:
        gate = _read_doc(self.launch_dir(h, n) / "gate.json")
        if gate is None:
            return None
        path = gate.get("cgroup")
        if not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/"):
            raise Refusal("gate_record_invalid")
        return self.settings.cgroup_root / path.lstrip("/")

    def _launch_busy(self, h: str, n: int) -> bool:
        return self.unit_active(placement_base.unit_name(h, n)) or self.cgroup_present(h, n)

    # -- verbs

    def hello(self) -> dict[str, Any]:
        """The C3 contract's ``hello`` (``hands_ssh.HELLO_FIELDS``) and this server's name.

        ``load_per_cpu`` is the one-minute load average per processor, which main holds against its load aim (#2798).
        ``available_cpu`` is informational: the protocol requires the field, and placement does not read it.
        ``models``, ``accounts`` and ``repositories`` (the origins with a checkout here) name what a worker here can
        run, so main never places a task this server lacks the model, account binding or checkout for (#3162).
        ``runner_slice`` is read at its nested cgroup path (``slice_cgroup``). A slice with no cgroup is inactive
        and uses no memory: it reads 0 bytes, and main then deducts the whole runner reservation, never less.
        """
        ops_slice = self._memory_current(f"user.slice/user-{os.getuid()}.slice")
        if ops_slice is None:
            raise Refusal("cgroup_unavailable")
        return {
            "protocol_version": PROTOCOL, "server": self.settings.server, "wheel_sha256": self.settings.wheel_sha256,
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
            "available_memory_bytes": _meminfo("MemAvailable"),
            "available_cpu": max(0.0, len(os.sched_getaffinity(0)) - os.getloadavg()[0]),
            "load_per_cpu": os.getloadavg()[0] / (os.cpu_count() or 1),
            "ops_slice_memory_bytes": ops_slice,
            "runner_slice_memory_bytes": self._memory_current(slice_cgroup(self.settings.runner_slice)) or 0,
            "sources_available": sources_available(),
            "models": runnable_models(), "accounts": runnable_accounts(),
            "repositories": sorted(url for url, path in self.settings.repositories.items() if path.is_dir()),
            **memory_pressure(),
        }

    def test_slots(self) -> dict[str, Any]:
        """This server's test-slot pool for the Monitor (#3227): counts only, never a holder or a path.

        A request of its own, because an older main refuses a ``hello`` with a field it does not know.
        """
        from lu_machinery.common import test_slots

        report = test_slots.status()
        if report["error"] is not None:
            raise Refusal("test_slots_unavailable")
        return {name: report[name] for name in placement_base.SLOT_COUNTS}

    def _memory_current(self, cgroup: str) -> int | None:
        """``memory.current`` of a cgroup, or ``None`` when the cgroup does not exist."""
        try:
            return int((self.settings.cgroup_root / cgroup / "memory.current").read_text(encoding="ascii"))
        except FileNotFoundError:
            return None

    def can_run(self, origin_url: str, head: str, mode: str,
                push_gate: Mapping[str, str] | None = None, branch: str | None = None) -> dict[str, Any]:
        """Whether a worker here could prepare commit ``head`` of ``origin_url``: ``reason`` is ``None`` or the
        refusal ``exec`` would end with (#3162).

        The checks run in a transient unit, as ``exec`` does: a unit's environment differs from this session's.
        """
        if origin_url not in self.settings.repositories:
            raise Refusal("origin_unknown")
        python = sys.executable
        if not SAFE_PATH.fullmatch(python):
            raise Refusal("interpreter_path_unsafe")
        # The unit's limit holds for every step in it. It ends before this call gives up, so main always gets an answer.
        limit, started = int(self.settings.systemd_timeout_s * 11 / 12), time.monotonic()
        try:
            done = self._systemd(
                "systemd-run", "--collect", "--quiet", "--wait", "--pipe", f"--property=RuntimeMaxSec={limit}",
                "--", python, "-I", "-m", _UNIT_SELF, "--settings", str(self.settings_path), "can_run",
                stdin=json.dumps({"origin_url": origin_url, "head": head, "mode": mode, "push_gate": push_gate,
                                  "branch": branch}))
        except NoAnswer:  # systemd took longer to stop the unit than this call may wait
            return {"reason": "can_run_timeout"}
        try:
            reply = json_depth.loads(done.stdout, max_depth=2) if done.returncode == 0 else None
        except (ValueError, RecursionError):
            reply = None
        if not isinstance(reply, dict) or set(reply) != {"reason"}:
            if time.monotonic() - started >= limit:
                return {"reason": "can_run_timeout"}
            raise NoAnswer("can_run_unconfirmed")
        return reply

    def import_head(self, origin_url: str, head: str, base: str | None, pack: bytes) -> dict[str, str]:
        """Accept a bounded pack only into the registered object store. No branch or checkout is updated."""
        primary = self.settings.repositories.get(origin_url)
        if primary is None:
            raise Refusal("origin_unknown")
        timeout = self.settings.git_timeout_s
        if base and not _has_commit(primary, base, timeout):
            result = _fetch_commits(primary, origin_url, [base], timeout)
            if result != "fetched":
                raise Refusal(result)
        done = _git(primary, "--no-replace-objects", "index-pack", "--stdin", "--strict",
                    "--threads=1", timeout=timeout, data=pack)
        if done.returncode or not _has_commit(primary, head, timeout):
            raise Refusal("commit_import_failed")
        return {"head": head}

    def prepare(self, h: str, task_id: str, nonce: str, spec: Mapping[str, str]) -> dict[str, Any]:
        if placement_base.run_hash(task_id, nonce) != h:
            raise Refusal("identity_mismatch")
        primary = self.settings.repositories.get(spec["origin_url"])
        if primary is None:
            raise Refusal("origin_unknown")
        from lu_machinery.dispatcher import shared_checkout

        use_shared = False
        with self.locked():
            run = self.run_dir(h)
            if self._tombstoned(h):
                raise Refusal("released")
            if self._fenced(h):
                raise Refusal("fenced")
            identity = {"task_id": task_id, "nonce": nonce, "origin_url": spec["origin_url"]}
            if run.is_dir():
                if _read_doc(run / "run.json") != identity:
                    raise Refusal("identity_mismatch")
                placement_base._fsync_dir(run.parent)  # an interrupted prepare may have renamed it and not synced
            else:
                # The run appears in runs/ only with its identity already durable: built in staging, then renamed.
                self._purge_staging()
                staged = self.root / "staging" / h
                placement_base._write_json(staged / "run.json", identity, root=self.root, exclusive=True)
                self._move_durable(staged, run)
            checkout = run / "checkout"
            if not checkout.exists():
                timeout = self.settings.git_timeout_s
                if _git(primary, "check-ref-format", "--branch", spec["branch"], timeout=timeout).returncode != 0:
                    raise Refusal("request_invalid")
                fetch_record = run / "prepare-fetch.json"
                missing = [commit for commit in dict.fromkeys((spec["head"], spec["base"]))
                           if not _has_commit(primary, commit, timeout)]
                if missing:
                    # The objects can survive an interrupted transfer or outcome write. A retry must
                    # retain evidence of that attempt even when it finds both commits locally.
                    placement_base._write_json(fetch_record, {"commits": missing, "result": "pending"}, root=self.root)
                    result = _fetch_commits(primary, spec["origin_url"], missing, timeout)
                    if result == "fetched" and not all(_has_commit(primary, commit, timeout) for commit in missing):
                        result = "commit_fetch_failed"
                    placement_base._write_json(fetch_record, {"commits": missing, "result": result}, root=self.root)
                    if result == "git_timeout":
                        raise NoAnswer(result)
                    if result != "fetched":
                        raise Refusal(result)
                elif (attempt := _read_doc(fetch_record)) is not None and attempt.get("result") == "pending":
                    placement_base._write_json(fetch_record, {**attempt, "result": "interrupted"}, root=self.root)
                if shared_checkout.can_share(self.root / "seeds", run):
                    use_shared = True
                else:
                    # A released run's checkout left runs/ but git still lists it and holds its branch until a prune:
                    # forget every checkout whose directory is gone, so only a live checkout can refuse this one.
                    _git(primary, "worktree", "prune", timeout=timeout)
                    added = shared_checkout.finish_placed_checkout(
                        primary, checkout, spec["branch"], spec["head"],
                        seed=None, timeout=timeout, run_git=_git, fallback_errors=(NoAnswer,),
                    )
                    if added.returncode:
                        raise Refusal("worktree_refused")
            if not use_shared:
                # Git writes the checkout, its registration and its branch without syncing them, also before a crash
                # that a retry finds: the report is answered only once both filesystems are synced.
                for tree in (checkout, primary):
                    _sync_filesystem(tree, self.settings.git_timeout_s)
                return {"report": _checkout_report(checkout, spec["base"], self.settings.git_timeout_s)}
        # Build or verify the shared seed outside the host lock so peer requests do not wait on seed builds.
        timeout = self.settings.git_timeout_s
        with shared_checkout.acquire_placed_seed(
            primary, self.root / "seeds", spec["head"], timeout=timeout, fallback_errors=(NoAnswer,),
        ) as seed, self.locked():
            if self._tombstoned(h) or not run.is_dir():
                raise Refusal("released")
            if self._fenced(h):
                raise Refusal("fenced")
            if _read_doc(run / "run.json") != identity:
                raise Refusal("identity_mismatch")
            if not checkout.exists():
                _git(primary, "worktree", "prune", timeout=timeout)
                added = shared_checkout.finish_placed_checkout(
                    primary, checkout, spec["branch"], spec["head"],
                    seed=seed, timeout=timeout, run_git=_git, fallback_errors=(NoAnswer,),
                )
                if added.returncode:
                    raise Refusal("worktree_refused")
            for tree in (checkout, primary):
                _sync_filesystem(tree, timeout)
            return {"report": _checkout_report(checkout, spec["base"], timeout)}

    def put(self, h: str, name: str, sha256: str, total: int, offset: int, chunk: bytes) -> dict[str, Any]:
        """Append one chunk at the committed offset; a resend at any other offset answers the committed length."""
        if total > self.settings.put_quota_bytes:
            raise Refusal("quota")
        with self.locked():
            inputs = self._open_run(h) / "inputs"
            meta_path, part, final = inputs / "meta" / f"{name}.json", inputs / "partial" / name, inputs / "data" / name
            meta = _read_doc(meta_path)
            if meta is None:
                reserved = sum(doc["total"] for doc in self._input_metas(h).values())
                if reserved + total > self.settings.put_quota_bytes:
                    raise Refusal("quota")
                placement_base._write_json(meta_path, {"sha256": sha256, "total": total}, root=self.root, exclusive=True)
            elif meta != {"sha256": sha256, "total": total}:
                raise Refusal("digest")
            else:
                placement_base._fsync_dir(meta_path.parent)
            if final.exists():
                placement_base._fsync_dir(final.parent)
                return {"committed": total}
            committed = _synced_length(part)
            if committed < total or not part.exists():
                if offset != committed:
                    return {"committed": committed}
                if committed + len(chunk) > total:
                    self._drop_input(meta_path, part)
                    raise Refusal("digest")
                placement_base._mkdir_durable(part.parent, self.root)
                with open(part, "ab", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600)) as stream:
                    stream.write(chunk)
                    stream.flush()
                    committed = _sync_partial(stream.fileno(), part)
            # A whole partial file is checked and published here, also on a resend after a crash that came after
            # its last write: "committed == total" is never answered for a blob not durably published.
            if committed == total:
                if _file_sha256(part) != sha256:
                    self._drop_input(meta_path, part)
                    raise Refusal("digest")
                placement_base._mkdir_durable(final.parent, self.root)
                os.replace(part, final)
                placement_base._fsync_dir(final.parent)
            return {"committed": committed}

    def stage(self, h: str, source_task_id: str, source_nonce: str, sha256: str, data: bytes) -> dict[str, Any]:
        """Put a finished task's result, read-only, into the ``.inputs`` folder of run ``h`` while its worker runs.

        ``h`` names one task and nonce, so a finished or replaced run never receives it. The inputs the launch digest
        covers stay as they are: this file goes only where the worker reads its staged inputs."""
        from lu_machinery.dispatcher import task_inputs

        if hashlib.sha256(data).hexdigest() != sha256:
            raise Refusal("digest")
        with self.locked():
            run = self._open_run(h)
            launches = self.launches(h)
            if not launches:
                raise Refusal("target_task_not_running")
            tasks = self.launch_dir(h, launches[-1]) / "out" / ".task"
            record = self._live_worker(h, launches[-1])
            identity = _read_doc(run / "run.json") or {}
            if (record.get("task_id"), record.get("run_nonce")) != (identity.get("task_id"), identity.get("nonce")):
                raise Refusal("identity_mismatch")
            item = task_inputs.VerifiedTaskResult(source_task_id, source_nonce, sha256, data, {})
            try:
                rows, created = task_inputs.stage_into_inputs(
                    record["task_id"], [item], tasks_root=tasks, create_dir=record.get("mode") != "read-only",
                    live_quota=(self.settings.put_quota_bytes, run / "inputs" / "data" / "spec"))
            except ValueError as exc:
                raise Refusal(task_inputs.refusal_code(exc)) from None
            try:
                self._live_worker(h, launches[-1])
            except Refusal:  # it ended during the write: take back what this call wrote
                task_inputs.rollback_staged(record["task_id"], rows, created_dir=created, tasks_root=tasks)
                raise Refusal("target_task_not_running") from None
            return {"status": rows[0][2]}

    def _live_worker(self, h: str, n: int) -> dict[str, Any]:
        """The task record of launch ``n`` while its provider runs. As on main, ``settling_at`` ends that time."""
        # ``deactivating``: the worker has exited and the unit only runs its ``ExecStopPost``.
        if self._unit_state(placement_base.unit_name(h, n)) not in ("activating", "active"):
            raise Refusal("target_task_not_running")
        record = _read_doc(self.launch_dir(h, n) / "out" / ".task" / "task.json")
        if record is None:
            raise Refusal("target_task_not_started")  # the checkout is still being set up
        if record.get("settling_at"):
            raise Refusal("target_task_not_running")
        return record

    def _drop_input(self, meta_path: Path, part: Path) -> None:
        placement_base._unlink_durable(part)
        placement_base._unlink_durable(meta_path)

    def _input_metas(self, h: str) -> dict[str, dict[str, Any]]:
        directory = self.run_dir(h) / "inputs" / "meta"
        try:
            names = sorted(os.listdir(directory))
        except FileNotFoundError:
            return {}
        metas = {}
        for item in names:
            doc = _read_doc(directory / item)
            if not item.endswith(".json") or doc is None or not _is_size(doc.get("total")):
                raise Refusal("input_record_invalid")
            metas[item.removesuffix(".json")] = doc
        return metas

    def _spec_mode(self, run: Path) -> str:
        """Read the uploaded launch spec's dispatch mode for memory capping, defaulting conservatively to read-only."""
        from lu_machinery.dispatcher import admission

        spec_path = run / "inputs" / "data" / "spec"
        try:
            fd = _open_regular(spec_path.parent, spec_path.name)
        except (OSError, Refusal):
            return "read-only"
        try:
            raw = os.read(fd, self.settings.put_quota_bytes + 1)
        except OSError:
            return "read-only"
        finally:
            os.close(fd)
        if len(raw) > self.settings.put_quota_bytes:
            return "read-only"
        try:
            doc = json_depth.loads(raw.decode("utf-8"), max_depth=8)
        except (ValueError, RecursionError, UnicodeDecodeError):
            return "read-only"
        if isinstance(doc, dict) and doc.get("orchestrator"):
            return "orchestrator"
        mode = doc.get("mode") if isinstance(doc, dict) else None
        if isinstance(mode, str) and mode in admission.WORKER_MEM_CAP_MODES:
            return mode
        return "read-only"

    def start(self, h: str, n: int, digest: str) -> dict[str, Any]:
        """Register and start launch ``n`` as one step under the host lock; a stop or release waits for it."""
        from lu_machinery.dispatcher import admission

        with self.locked():
            run = self._open_run(h)
            launch = self.launch_dir(h, n)
            if _synced(launch):
                raise Refusal("launch_exists")
            try:
                memory_limits = admission.worker_scope_memory_limits(self._spec_mode(run))
            except (OSError, ValueError):
                raise Refusal("worker_memory_cap_unverified") from None
            placement_base._write_json(
                launch / "launch.json",
                {
                    "launch_digest": digest,
                    "memory_cap_bytes": memory_limits.memory_max_bytes,
                    "memory_swap_max_bytes": memory_limits.memory_swap_max_bytes,
                },
                root=self.root,
                exclusive=True,
            )
            placement_base._mkdir_durable(launch / "out", self.root)
            python, settings = sys.executable, str(self.settings_path)
            if not SAFE_PATH.fullmatch(python):
                raise Refusal("interpreter_path_unsafe")

            def command(verb: str) -> str:
                return f"{python} -I -m {_UNIT_SELF} --settings {settings} {verb} {h} {n}"

            done = self._systemd(
                "systemd-run", "--collect", "--quiet", f"--unit={placement_base.unit_name(h, n)}",
                f"--working-directory={run}", f"--property=TimeoutStopSec={self.settings.stop_timeout_s}",
                *memory_limits.systemd_properties(),
                f"--property=ExecStartPre={command('gate')}", f"--property=ExecStopPost={command('seal')}",
                "--", python, "-I", "-m", _UNIT_SELF, "--settings", settings, "exec", h, str(n))
            gate = _read_doc(launch / "gate.json") if _synced(launch / "gate.json") else None
            if gate is not None and gate.get("gate") == "refused":
                raise Refusal("gate_refused")
            if done.returncode != 0:
                # systemd-run waits for the start job; a failure here (the user manager may have dropped the call)
                # leaves whether the unit runs unknown, so it is no answer, never a definite refusal.
                raise NoAnswer("start_unconfirmed")
            if gate is None or gate.get("gate") != "passed":
                raise Refusal("start_failed")
            # Wake an existing follow scan even if this launch ends before its next heartbeat.
            # The timestamp is advisory only. A failed hint cannot change a successful start.
            with suppress(OSError):
                os.utime(self.root / "lock", follow_symlinks=False)
            return {"invocation_id": gate["invocation_id"]}

    def check(self, h: str) -> dict[str, Any]:
        with self.locked():
            launches = {}
            output = {}
            for n in self.launches(h):
                # Active first, then the cgroup, then the seal: each later read can only find the launch quieter.
                active = self.unit_active(placement_base.unit_name(h, n))
                cgroup = self.cgroup_present(h, n)
                record = self.launch_dir(h, n) / "gate.json"
                gate = _read_doc(record) if _synced(record) else None
                launches[str(n)] = {
                    "loaded": active, "cgroup_present": cgroup, "gate": None if gate is None else gate.get("gate"),
                    "seal_present": _synced(self.launch_dir(h, n) / "seal"),
                }
                if sample := _output_sample(self.launch_dir(h, n), h):
                    output[str(n)] = sample
            return {"fence": self._tombstoned(h) or self._fenced(h), "launches": launches,
                    **({"output": output} if output else {})}

    def watch(self, h: str, n: int) -> dict[str, bool]:
        """Main saw a live cgroup. Wait for it to disappear without holding the lock needed by stop.

        A missing gate or a concurrent release can wake main too. Only check can establish quiet.
        """
        with self.locked():
            path = self._launch_cgroup(h, n)
        end = time.monotonic() + self.settings.systemd_timeout_s
        while path is not None and path.exists():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return {"changed": False}
            # Use the same local filesystem polling cadence as lock acquisition.
            time.sleep(min(remaining, _LOCAL_POLL_S))  # nosemgrep: python.lang.best-practice.arbitrary-sleep
        return {"changed": True}

    def follow(self, stdout: BinaryIO) -> None:
        """One bounded watch for every live launch. Only check can establish quiet or authorize import."""
        # Check the root and ensure the start marker exists. Advisory reads can race a release
        # (missing entries just wake check) and must never queue behind prepare or stop.
        os.close(self._open_lock())
        marker = self.root / "lock"
        end = time.monotonic() + self.settings.systemd_timeout_s
        while time.monotonic() < end:
            live: dict[str, tuple[str, str | None] | None] = {}
            paths = []
            last_start = marker.stat().st_mtime_ns
            for h in _names(self.root / "runs"):
                if not _is_run_name(h) or (self.run_dir(h) / "fence").exists() or self.tombstone(h).exists():
                    continue
                for n in self.launches(h, sync=False):
                    path = self._launch_cgroup(h, n)
                    if path is not None and path.exists():
                        paths.append(path)
                        unit = placement_base.unit_name(h, n)
                        launch = self.launch_dir(h, n)
                        sample = _output_sample(launch, h)
                        if sample and sample[1] is not None:
                            # Keep check's stronger requirements for a silence notification.
                            gate = _read_doc(launch / "gate.json") or {}
                            if gate.get("gate") != "passed" or not self.unit_active(unit) or (launch / "seal").exists():
                                sample = (sample[0], None)
                        live[unit] = sample
            stdout.write(json.dumps({"live": live}, separators=(",", ":")).encode() + b"\n")
            stdout.flush()
            if not live:
                return
            refresh = min(end, time.monotonic() + FOLLOW_INTERVAL_S)
            while (remaining := refresh - time.monotonic()) > 0:
                time.sleep(min(remaining, _LOCAL_POLL_S))  # nosemgrep: python.lang.best-practice.arbitrary-sleep
                if marker.stat().st_mtime_ns != last_start or any(not path.exists() for path in paths):
                    break

    def stop(self, h: str, linger: bool) -> dict[str, Any]:
        """Fence (unless ``linger``), then stop every active launch by unit name and wait for each stop job."""
        with self.locked():
            run = self.run_dir(h)
            if self._tombstoned(h) or not run.is_dir():
                return {}
            if not linger:
                placement_base._write_json(run / "fence", {"fenced": True}, root=self.root)
            for n in self.launches(h):
                unit = placement_base.unit_name(h, n)
                stopped = not self.unit_active(unit) or self._systemd("systemctl", "stop", unit).returncode == 0
                if not stopped and self.unit_active(unit):
                    # A failed stop that leaves the unit active proves nothing about why (the user manager may have
                    # dropped the call): no answer, so main asks again. A stop that failed because the unit just
                    # went is fine.
                    raise NoAnswer("stop_unconfirmed")
            return {}

    @contextmanager
    def _quiet_launch(self, h: str, n: int, name: str) -> Iterator[Path]:
        with self.locked():
            kept = self.root / "trash" / h
            released = self._tombstoned(h) or not self.run_dir(h).is_dir()
            launch = self.launch_dir(h, n)
            if released:
                if not kept.is_dir() or (_read_doc(self.tombstone(h)) or {}).get("kept") is not True:
                    raise Refusal("released")
                identity = _read_doc(kept / "run.json") or {}
                task, nonce = identity.get("task_id"), identity.get("nonce")
                if not isinstance(task, str) or not isinstance(nonce, str) or placement_base.run_hash(task, nonce) != h:
                    raise Refusal("identity_mismatch")
                if name != "kept-size" and not re.fullmatch(r"artifact-(manifest|[0-9]+)|recovery-(manifest|bundle)", name):
                    raise Refusal("released")
                if name == "kept-size":
                    yield kept
                    return
                launch = kept / "launches" / str(n)
            if not launch.is_dir():
                raise Refusal("not_listed")
            if not released and self._launch_busy(h, n):
                raise Refusal("not_collected")
            if name == "kept-size":
                raise Refusal("not_listed")
            yield launch

    def get(self, h: str, n: int, name: str, offset: int, limit: int) -> tuple[dict[str, Any], bytes]:
        if name == "scratch-settle":
            with self.locked():
                if offset != 0:
                    raise Refusal("request_invalid")
                payload = json.dumps(self._settle_scratch(h), sort_keys=True, separators=(",", ":")).encode("utf-8")
                data = payload[:min(limit, self.settings.chunk_bytes)]
                return {"len": len(data)}, data
        if name == "kept-launch":
            with self._quiet_launch(h, n, "kept-size") as kept:
                launches = kept / "launches"
                if (self.run_dir(h).exists() or not (launches / str(n)).is_dir()
                        or any(name.isdigit() and int(name) > n for name in _names(launches))):
                    raise Refusal("identity_mismatch")
                data = str(n).encode()[offset:offset + min(limit, self.settings.chunk_bytes)]
                return {"len": len(data)}, data
        if name == "kept-size":
            from lu_machinery.dispatcher import scratch

            with self._quiet_launch(h, n, name) as launch:
                kept = launch
            # This is an estimate only. A concurrent release can invalidate it.
            census = scratch._StorageCensus(scratch.task_scratch.mount_points())
            census.measure(kept, "artifacts", expect_dir=True)
            if census.incomplete or not kept.is_dir():
                raise Refusal("size_unknown")
            size = str(census.totals()["total_bytes"]).encode()
            data = size[offset:offset + min(limit, self.settings.chunk_bytes)]
            return {"len": len(data)}, data
        with self._quiet_launch(h, n, name) as launch:
            seal_path = launch / "seal"
            if name == "seal":
                if not _synced(seal_path):
                    raise Refusal("absent")
                fd = _open_regular(launch, name)
            else:
                # Output bytes are served as written: main checks each against the seal's digest on import.
                seal = _read_doc(seal_path) if _synced(seal_path) else None
                files = seal.get("files") if seal is not None else None
                if isinstance(files, dict) and name in files:
                    try:
                        fd = _open_regular(launch / "out", name)
                    except Refusal:  # a power loss can take a sealed file: never "this launch has no such file"
                        raise Refusal("sealed_file_missing") from None
                elif name.startswith("artifact-") or name in {"recovery-manifest", "recovery-bundle"}:
                    fd = None  # the first manifest request can require a large export
                else:
                    raise Refusal("not_listed")
        if fd is None:
            # Serialize only exports of this launch. The caller has already fenced it and waits for
            # the copy before release. A disappearing launch is never permission to recreate it.
            directory = os.open(launch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX)
                export = self._exported_artifacts if name.startswith("artifact-") else self._exported_recovery
                fd = _open_regular(export(h, launch), name)
            finally:
                os.close(directory)
        try:
            data = os.pread(fd, min(limit, self.settings.chunk_bytes), offset)
        finally:
            os.close(fd)
        return {"len": len(data)}, data

    def artifacts(self, h: str, n: int, selected: str, stdout: BinaryIO) -> None:
        """One ordered stream. Neither the directory walk nor a slow reader holds the host lock."""
        with self._quiet_launch(h, n, "artifact-manifest") as launch:
            seal = _read_doc(launch / "seal") or {}
            files = seal.get("files")
        sealed = isinstance(files, dict) and "artifact-manifest" in files
        root = launch / "out" if sealed else launch / "artifacts"
        started = False
        try:
            for index, bit in enumerate(selected):
                if bit == "0":
                    continue
                name = f"artifact-{index}"
                if sealed and isinstance(files, dict) and name not in files:
                    raise Refusal("not_listed")
                with os.fdopen(_open_regular(root, name), "rb") as source:
                    info = os.fstat(source.fileno())
                    if info.st_nlink != 1 or info.st_uid != os.geteuid():
                        raise Refusal("artifact_changed")
                    if not started:
                        stdout.write(b'{"ok":true}\n')
                        started = True
                    stdout.write(info.st_size.to_bytes(8))
                    shutil.copyfileobj(source, stdout)
        except Refusal as exc:
            if started:
                raise NoAnswer(exc.code) from exc  # a second header would be read as a frame length
            raise
        if not started:
            raise Refusal("request_invalid")
        stdout.flush()

    def _exported_artifacts(self, h: str, launch: Path) -> Path:
        """The quiet launch's own artifact files as blobs and their manifest, made once when main first asks.

        Asked for, not sealed: a run that was stopped, killed or left without a seal has them too (#3362)."""
        from lu_machinery.dispatcher import placement

        exported, staged = launch / "artifacts", launch / "artifacts.partial"
        if not _synced(exported):
            identity = _read_doc(launch.parents[1] / "run.json") or {}
            task_id, nonce = identity.get("task_id"), identity.get("nonce")
            if (not isinstance(task_id, str) or not placement_base._ID.fullmatch(task_id)
                    or not isinstance(nonce, str) or placement_base.run_hash(task_id, nonce) != h):
                raise Refusal("identity_mismatch")
            source = launch / "out" / ".task" / f"{task_id}.artifacts"
            try:
                _remove_durable(staged)
                staged.mkdir(mode=0o700)
                placement.export_artifacts(source, staged, collect=True, repositories=self.settings.repositories)
                for name in os.listdir(staged):  # durable before the name is: a missing manifest means "no file"
                    fd = os.open(staged / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                placement_base._fsync_dir(staged)
                os.rename(staged, exported)
                placement_base._fsync_dir(launch)
            except placement_base.PlacementError as exc:
                raise Refusal(exc.code) from None
            except OSError:
                raise Refusal("placement_artifacts_unwritable") from None
        return exported

    def _exported_recovery(self, h: str, launch: Path) -> Path:
        """Build the quiet write launch's recovery manifest and bundle once when main first asks (#3492).

        Covers cancelled, killed, timed-out and failed write runs alike: uncommitted non-ignored files
        travel as one marked, never-landing commit on ``refs/placed/unfinished`` inside the bundle.
        """
        from lu_machinery.dispatcher import git, placement

        exported, staged = launch / "recovery", launch / "recovery.partial"
        if not _synced(exported):
            checkout = launch.parents[1] / "checkout"
            audit_before = launch / "audit-before"
            task_record = launch / "out" / ".task" / "task.json"
            if not os.path.lexists(audit_before) and not os.path.lexists(task_record):
                # Launch ended before the provider ever started (#3492 R2-F5): nothing was written.
                manifest: dict[str, Any] = {
                    "dirty": False,
                    "untracked_only": False,
                    "has_commits": False,
                    "has_unfinished": False,
                    "unbundled_count": 0,
                    "bundle": None,
                }
                try:
                    _remove_durable(staged)
                    staged.mkdir(mode=0o700)
                    placement_base._write_json(staged / placement.RECOVERY_META_BLOB, manifest, root=self.root)
                    fd = os.open(staged / placement.RECOVERY_META_BLOB, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    placement_base._fsync_dir(staged)
                    os.rename(staged, exported)
                    placement_base._fsync_dir(launch)
                except OSError:
                    raise Refusal("placement_recovery_unwritable") from None
                return exported
            before = _read_doc(audit_before) or {}
            start = before.get("head")
            if not checkout.is_dir() or not isinstance(start, str) or not start:
                raise Refusal("placement_recovery_failed")
            try:
                _remove_durable(staged)
                staged.mkdir(mode=0o700)
                bundle_path = staged / placement.RECOVERY_BUNDLE_BLOB
                summary = git.bundle_placed_work(
                    checkout, start, bundle_path,
                    max_bytes=placement.PlacementSettings.import_budget_bytes,
                    include_unfinished=True,
                )
                bundle_meta: dict[str, Any] | None = None
                if summary["bundled"]:
                    fd = _open_regular(staged, placement.RECOVERY_BUNDLE_BLOB)
                    try:
                        bundle_meta = _fd_digest(fd)
                    finally:
                        os.close(fd)
                manifest = {
                    "dirty": summary["dirty"],
                    "untracked_only": summary["untracked_only"],
                    "has_commits": summary["has_commits"],
                    "has_unfinished": summary["has_unfinished"],
                    "unbundled_count": summary["unbundled_count"],
                    "bundle": bundle_meta,
                }
                placement_base._write_json(staged / placement.RECOVERY_META_BLOB, manifest, root=self.root)
                for name in os.listdir(staged):
                    fd = os.open(staged / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                placement_base._fsync_dir(staged)
                os.rename(staged, exported)
                placement_base._fsync_dir(launch)
            except git.PlacedRecoveryError as exc:
                raise Refusal(exc.code) from None
            except Refusal:
                raise
            except (OSError, ValueError, subprocess.SubprocessError):
                raise Refusal("placement_recovery_failed") from None
        return exported

    def _run_scratch_metadata(self, tree: Path) -> tuple[str | None, str | None, dict[str, Any] | None]:
        """Extract ``(task_id, nonce, task_scratch)`` from a run or trash directory."""
        identity = _read_doc(tree / "run.json") or {}
        task_id, nonce = identity.get("task_id"), identity.get("nonce")
        if not isinstance(task_id, str) or not isinstance(nonce, str):
            return None, None, None
        task_scratch: dict[str, Any] | None = None
        launches_dir = tree / "launches"
        nums = sorted((int(name) for name in _names(launches_dir) if name.isdigit() and str(int(name)) == name), reverse=True)
        for num in nums:
            task_doc = _read_doc(launches_dir / str(num) / "out" / ".task" / "task.json")
            if isinstance(task_doc, dict) and isinstance(task_doc.get("task_scratch"), dict):
                task_scratch = task_doc["task_scratch"]
                break
        return task_id, nonce, task_scratch

    def _settle_peer_scratch(self, task_id: str, task_scratch: dict[str, Any] | None) -> dict[str, Any]:
        """Settle ``task_id``'s scratch on this peer using the same rule as main and this server's local clones."""
        from lu_machinery.dispatcher import scratch
        from lu_machinery.orchestration import dispatch_isolation

        rec: dict[str, Any] = {"task_id": task_id, "status": "done"}
        if task_scratch is not None:
            rec["task_scratch"] = task_scratch

        def services_running() -> str | None:
            try:
                dispatch_isolation.stop_task_services(rec)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                return "task services not proven stopped"
            stops = rec.get("task_service_stops")
            unstopped = stops is not None and (not isinstance(stops, list) or any(
                not isinstance(row, dict) or row.get("postcondition") != "true" for row in stops))
            return "task services not proven stopped" if unstopped else None

        clones = tuple(self.settings.repositories.values())
        scratch.settle(rec, lambda: True, hold=services_running, clones=clones)
        return {
            "disposition": rec["task_scratch_disposition"],
            "reason": rec["task_scratch_disposition_reason"],
            "bytes": rec["task_scratch_bytes"],
        }

    def _settle_scratch(self, h: str) -> dict[str, Any]:
        """Settle run ``h``'s scratch once every launch of ``h`` is proven quiet; cache final outcomes (#3198)."""
        from lu_machinery.dispatcher import scratch

        run = self.run_dir(h)
        released = self._tombstoned(h) or not run.is_dir()
        if not released:
            for launch_n in self.launches(h):
                if self._launch_busy(h, launch_n):
                    return {"disposition": "retained", "reason": "the provider is not proven gone", "bytes": None}
            cached = _read_doc(run / "scratch-outcome.json")
            if (
                isinstance(cached, dict)
                and isinstance(cached.get("disposition"), str)
                and cached["disposition"] not in scratch.RETRY
            ):
                return cached
            task_id, nonce, task_scratch = self._run_scratch_metadata(run)
            if not isinstance(task_id, str) or not isinstance(nonce, str) or placement_base.run_hash(task_id, nonce) != h:
                raise Refusal("identity_mismatch")
            outcome = self._settle_peer_scratch(task_id, task_scratch)
            if outcome["disposition"] not in scratch.RETRY:
                placement_base._write_json(run / "scratch-outcome.json", outcome, root=self.root)
            return outcome

        tomb_path = self.tombstone(h)
        tomb = _read_doc(tomb_path)
        if tomb is None:
            raise Refusal("released")
        cached = tomb.get("scratch_outcome")
        if (
            isinstance(cached, dict)
            and isinstance(cached.get("disposition"), str)
            and cached["disposition"] not in scratch.RETRY
        ):
            return cached
        kept = self.root / "trash" / h
        if kept.is_dir():
            for name in _names(kept / "launches"):
                if name.isdigit() and str(int(name)) == name and self._launch_busy(h, int(name)):
                    return {"disposition": "retained", "reason": "the provider is not proven gone", "bytes": None}
        task_id = tomb.get("task_id")
        nonce = tomb.get("nonce")
        task_scratch = tomb.get("task_scratch")
        if (not isinstance(task_id, str) or not isinstance(nonce, str)) and kept.is_dir():
            task_id, nonce, kept_scratch = self._run_scratch_metadata(kept)
            if task_scratch is None:
                task_scratch = kept_scratch
        if not isinstance(task_id, str) or not isinstance(nonce, str) or placement_base.run_hash(task_id, nonce) != h:
            raise Refusal("released")
        outcome = self._settle_peer_scratch(
            task_id, task_scratch if isinstance(task_scratch, dict) else None
        )
        if outcome["disposition"] not in scratch.RETRY:
            updated = {k: v for k, v in tomb.items() if k != "task_scratch"}
            updated.update(task_id=task_id, nonce=nonce, scratch_outcome=outcome)
            placement_base._write_json(tomb_path, updated, root=self.root)
        return outcome

    def release(self, h: str, *, keep: bool = False) -> dict[str, Any]:
        """Refused while any launch's unit is active or its cgroup exists; otherwise tombstone first, then delete.

        The run leaves ``runs/`` in one rename (to ``trash/``) before anything in it is deleted, so ``list`` never
        sees a half-deleted run, whatever a crash interrupts. The answer covers this run only: no git call (``prepare``
        prunes the checkouts git still lists) and no other run's state. An interrupted release leaves its own
        ``trash/<h>``, which main's next release of the same run deletes; ``list`` expires tombstones.
        With ``keep`` only a checkout covered by the final launch's durable recovery export may go.
        """
        with self.locked():
            run = self.run_dir(h)
            if run.is_dir():
                launches_before_release = self.launches(h)
                for n in launches_before_release:
                    if self._launch_busy(h, n):
                        raise Refusal("not_collected")
                if keep and launches_before_release:
                    # Read-only settlement does not fetch recovery. A failed export keeps the checkout.
                    with suppress(Refusal, OSError):
                        self._exported_recovery(h, self.launch_dir(h, launches_before_release[-1]))
            existing_tomb = _read_doc(self.tombstone(h)) or {}
            tomb_doc: dict[str, Any] = {"released": True, "kept": keep}
            for key in ("task_id", "nonce", "task_scratch", "scratch_outcome"):
                if key in existing_tomb:
                    tomb_doc[key] = existing_tomb[key]
            source_tree = run if run.is_dir() else (self.root / "trash" / h if (self.root / "trash" / h).is_dir() else None)
            if source_tree is not None:
                task_id, nonce, task_scratch = self._run_scratch_metadata(source_tree)
                if isinstance(task_id, str) and isinstance(nonce, str) and placement_base.run_hash(task_id, nonce) == h:
                    tomb_doc["task_id"] = task_id
                    tomb_doc["nonce"] = nonce
                    scratch_outcome = _read_doc(source_tree / "scratch-outcome.json")
                    if isinstance(scratch_outcome, dict):
                        tomb_doc["scratch_outcome"] = scratch_outcome
                        tomb_doc.pop("task_scratch", None)
                    elif task_scratch is not None and "scratch_outcome" not in tomb_doc:
                        tomb_doc["task_scratch"] = task_scratch
            placement_base._write_json(self.tombstone(h), tomb_doc, root=self.root)
            trash = self.root / "trash" / h
            if run.is_dir():
                _remove_durable(trash)  # this run's own leftover from an interrupted release: the target is free
                self._move_durable(run, trash)
            if keep and (trash / "checkout").is_dir():
                launches = trash / "launches"
                last = max((int(n) for n in _names(launches) if n.isdigit()), default=0)
                recovery = launches / str(last) / "recovery"
                meta = _read_doc(recovery / "recovery-manifest") or {}
                if meta.get("unbundled_count") == 0 and (recovery.parent / "audit-before").is_file():
                    saved = meta.get("dirty") is False and meta.get("has_commits") is False
                    if meta.get("bundle") and (not meta.get("dirty") or meta.get("has_unfinished")):
                        with os.fdopen(_open_regular(recovery, "recovery-bundle"), "rb") as bundle:
                            saved = _fd_digest(bundle.fileno()) == meta["bundle"]
                    if saved:
                        _remove_durable(trash / "checkout")
            for area in (run.parent, trash.parent):
                if area.is_dir():
                    placement_base._fsync_dir(area)  # an interrupted release may have moved or deleted it, not synced
        # The tombstone and rename are durable. Concurrent releases can finish the same
        # deletion, and a crash leaves the same target for the next release.
        if not keep:
            _remove_durable(trash)
        return {}

    def _move_durable(self, source: Path, target: Path) -> None:
        """Rename a whole run directory between areas of the state root, both directories synced after."""
        placement_base._mkdir_durable(target.parent, self.root)
        os.rename(source, target)
        placement_base._fsync_dir(target.parent)
        placement_base._fsync_dir(source.parent)

    def _purge_staging(self) -> None:
        """Delete every entry in ``staging``: under the host lock nothing else uses it, so each entry is what an
        interrupted prepare left."""
        for name in _names(self.root / "staging"):
            _remove_durable(self.root / "staging" / name)

    def _expire_tombstones(self, warnings: list[str]) -> None:
        """Best effort: delete tombstones older than ``tombstone_retention_s`` whose run has no directory left in
        ``runs/`` or ``trash/`` and no pending ``task_scratch`` awaiting settlement. A failure is reported on stderr
        and retried by the next ``list``; it never decides an answer."""
        try:
            expired = time.time() - self.settings.tombstone_retention_s
            for name in _names(self.root / "tombstones"):
                if not _is_run_name(name):
                    warnings.append(f"skipped stray tombstones entry: {name!r}")
                    continue
                tombstone = self.root / "tombstones" / name
                if (tombstone.lstat().st_mtime < expired and not self.run_dir(name).exists()
                        and not (self.root / "trash" / name).exists()):
                    doc = _read_doc(tombstone)
                    if isinstance(doc, dict) and isinstance(doc.get("task_scratch"), dict):
                        continue
                    _remove_durable(tombstone)
        except OSError as exc:
            print(f"hands_serve: tombstone expiry stopped: {type(exc).__name__}", file=sys.stderr)

    def _expire_kept_sessions(self) -> None:
        """Best effort: remove peer kept-sessions directories past their 48-hour expiry window (#3975)."""
        try:
            from lu_machinery.dispatcher import session_retention

            session_retention.expire_kept_sessions_dir(self.root, apply=True)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"hands_serve: kept-sessions expiry stopped: {type(exc).__name__}", file=sys.stderr)

    def list(self) -> dict[str, Any]:
        """Every run in ``runs/``, that directory synced first. Main lists on every reconcile pass, so this is also
        where expired tombstones and expired kept sessions go."""
        with self.locked():
            warnings: list[str] = []
            self._expire_tombstones(warnings)
            self._expire_kept_sessions()
            names = _names(self.root / "runs")
            if names:
                placement_base._fsync_dir(self.root / "runs")  # an interrupted prepare may have moved a run in, unsynced
            rows = {}
            for h in names:
                if not _is_run_name(h):
                    warnings.append(f"skipped stray runs entry: {h!r}")
                    continue
                identity = _read_doc(self.root / "runs" / h / "run.json") or {}
                rows[h] = {
                    "task_id": identity.get("task_id"), "nonce": identity.get("nonce"), "units": self.launches(h),
                    "run_dir": True, "fence": self._fenced(h),
                }
            return {"runs": rows, **({"warnings": kept} if warnings and (kept := _bound_list_warnings(rows, warnings)) else {})}

    # -- inside the unit

    def check_can_run(self, origin_url: str, head: str, mode: str,
                      push_gate: Mapping[str, str] | None = None, branch: str | None = None) -> str | None:
        """``can_run``'s unit: apply the checks of ``exec`` and the write boundary to the manifests of ``head``, and
        look for the push gate a write needs in a checkout of ``branch`` like the one ``prepare`` makes (#2883)."""
        from lu_machinery.dispatcher import agy_sandbox, git, site_deps

        # The downloads share this time. What is left of the unit's limit is for the local checks between them.
        deadline = time.monotonic() + self.settings.systemd_timeout_s * 5 / 6
        primary, timeout = self.settings.repositories[origin_url].resolve(strict=True), self.settings.git_timeout_s
        if not _has_commit(primary, head, timeout):
            result = _fetch_commits(primary, origin_url, [head], min(timeout, deadline - time.monotonic()))
            if result != "fetched":
                return result
        if push_gate is not None and (refusal := git.push_gate_refusal(primary, push_gate, head, branch)):
            return refusal
        probes = self.root / "probes"
        probes.mkdir(mode=0o700, exist_ok=True)
        for name in _names(probes):  # a probe systemd stopped at its time limit leaves its directory
            with suppress(OSError):
                if time.time() - (probes / name).lstat().st_mtime > max(
                        _PROBE_STALE_S, 2 * self.settings.systemd_timeout_s):
                    shutil.rmtree(probes / name)
        with tempfile.TemporaryDirectory(dir=probes) as temp:
            checkout, scratch = Path(temp) / "checkout", Path(temp) / "scratch"
            checkout.mkdir()
            scratch.mkdir()
            try:
                _export_manifests(primary, head, checkout)
            except (OSError, ValueError, subprocess.SubprocessError, agy_sandbox.Refused):
                return "commit_unreadable"
            try:
                self._site_dependencies(site_deps.check_placed, primary, origin_url, checkout, deadline)
                if mode == "read-only":  # a write run gets its environment in ``exec``, which has the time for it
                    self._repository_environment(primary, origin_url, checkout, deadline)
                    agy_sandbox._review_reads(
                        agy_sandbox._review_venv(
                            primary, checkout, scratch, deadline, told_main="refs/remotes/origin/main"))
            except Refusal as exc:
                return exc.code
            except agy_sandbox.Refused as exc:
                return str(exc)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                return "review_test_environment_unavailable"  # the boundary hides these details too
        return None

    @property
    def _refresh_budget_s(self) -> float:
        """The share of ``can_run``'s unit time that one refresh of main may take."""
        return self.settings.systemd_timeout_s / 4

    def _refresh_main(self, primary: Path, origin: str, deadline: float | None = None) -> str | None:
        """The origin's main commit, with ``refs/remotes/origin/main`` moved to it: nothing else updates this clone.

        When the origin does not answer in time, the main commit fetched last stays the trusted one. One refresh runs
        at a time, so one that saw an older main never replaces a newer one."""
        from lu_machinery.dispatcher.git import lock_until

        ref, timeout = "refs/remotes/origin/main", self.settings.git_timeout_s
        limit = time.monotonic() + min(timeout, self._refresh_budget_s)
        deadline = limit if deadline is None else min(limit, deadline)
        tips: list[str] = []
        with suppress(NoAnswer, OSError), (primary / ".git/lu-main.lock").open("ab") as lock:
            for _ in range(2 if lock_until(lock, deadline) else 0):  # one retry: a brief failure must refuse nothing
                if ((left := deadline - time.monotonic()) > 0 and _fetch_commits(
                        primary, origin, ["+refs/heads/main:refs/heads/main"], left, tips=tips) == "fetched" and tips):
                    _git(primary, "update-ref", ref, tips[0], timeout=timeout)
                    break
        try:
            done = _git(primary, "rev-parse", "--verify", f"{ref}^{{commit}}", timeout=timeout)
        except NoAnswer:
            return None
        return done.stdout.decode("ascii").strip() if done.returncode == 0 else None

    def _repository_environment(self, primary: Path, origin: str, checkout: Path,
                                deadline: float | None = None) -> None:
        """Give a Python checkout the inputs its environment comes from: a current main and, once, its ``.venv``.

        Machinery needs only the first: each of its reviews builds its own environment from main's lock.
        Best effort: a review whose environment is still missing gets the write boundary's own typed refusal."""
        from lu_machinery.dispatcher import agy_sandbox
        from lu_machinery.orchestration.fleet_repos import FleetRepoError, resolve_fleet_repo_by_slug

        try:
            row = resolve_fleet_repo_by_slug(urlsplit(origin).path.strip("/").removesuffix(".git"))
            machinery = row.key == "machinery"
        except FleetRepoError:
            machinery = False
        if not (checkout / "uv.lock").is_file() or (os.path.lexists(primary / ".venv") and not machinery):
            return
        self._refresh_main(primary, origin, deadline)
        if machinery:
            return
        try:
            agy_sandbox.provision_primary_venv(primary, deadline)
        except (OSError, ValueError, subprocess.SubprocessError, agy_sandbox.Refused) as exc:
            print(f"hands_serve: primary_venv_not_created: {type(exc).__name__}", file=sys.stderr)

    def _site_dependencies(self, step: Callable[[Path, Path, Path | None], None], primary: Path, origin: str,
                           checkout: Path, deadline: float | None = None) -> None:
        """Run one ``site_deps`` step for a checkout that has a site; its refusals are ``placed_site_deps_invalid``.

        After the clone's own install, use reviewed manifests from main (#3193), including a previous
        revision for a branch pinned before the latest site lock change (#3170)."""
        from lu_machinery.dispatcher import site_deps

        if not (checkout / site_deps.SITE / "package-lock.json").is_file():
            return
        invalid = (site_deps.NotCacheable, OSError, ValueError, RecursionError)
        try:
            step(primary, checkout, None)
            return
        except invalid as exc:
            head = self._refresh_main(primary, origin, deadline)
            if head is None:
                raise Refusal("placed_site_deps_invalid") from exc
        from lu_machinery.dispatcher import agy_sandbox

        try:
            with tempfile.TemporaryDirectory(prefix="hands-main-") as temp:
                source = _site_install_commit(primary, head, checkout)
                _export_manifests(primary, source, Path(temp), vendored=True)
                step(primary, checkout, Path(temp))
        except site_deps.LockMismatch as exc:
            raise Refusal(f"placed_site_deps_invalid: {exc}. Do not retry this head") from exc
        except (*invalid, subprocess.SubprocessError, agy_sandbox.Refused) as exc:
            raise Refusal("placed_site_deps_invalid") from exc

    def gate(self, h: str, n: int) -> int:
        """``ExecStartPre``: record this invocation and its cgroup, then pass only an unfenced launch whose digest
        this server recomputes from the run's identity, its own name and the committed input bytes."""
        invocation = os.environ.get("INVOCATION_ID", "")
        launch = self.launch_dir(h, n)
        if not _INVOCATION.fullmatch(invocation) or self._tombstoned(h) or not launch.is_dir():
            return 2  # a released run's directories are never made again
        passed = False
        try:
            run = self._open_run(h)
            identity = _read_doc(run / "run.json") or {}
            recorded = _read_doc(launch / "launch.json") or {}
            blobs = {}
            for name, meta in self._input_metas(h).items():
                data = run / "inputs" / "data" / name
                if not data.exists() or _file_sha256(data) != meta.get("sha256"):
                    raise Refusal("inputs_incomplete")
                blobs[name] = str(meta["sha256"])
            expected = placement_base.launch_digest(str(identity.get("task_id")), str(identity.get("nonce")),
                                               self.settings.server, n, inputs_digest(blobs))
            passed = recorded.get("launch_digest") == expected
        except Refusal:
            passed = False
        placement_base._write_json(launch / "gate.json", {
            "gate": "passed" if passed else "refused", "invocation_id": invocation, "cgroup": _own_cgroup(),
        }, root=self.root, exclusive=True)
        return 0 if passed else 1

    def seal(self, h: str, n: int) -> int:
        """``ExecStopPost``: seal a launch whose gate passed, only once its main process has exited."""
        from lu_machinery.orchestration import dispatch_isolation

        launch = self.launch_dir(h, n)
        if self._tombstoned(h) or not launch.is_dir():
            return 0
        gate = _read_doc(launch / "gate.json")
        invocation = os.environ.get("INVOCATION_ID")
        if gate is None or gate.get("gate") != "passed" or gate.get("invocation_id") != invocation:
            return 0  # the provider never ran on this invocation's word: there is nothing to seal
        exit_status = _main_exit_status(os.environ)
        if exit_status is None:
            return 1  # the main process has not exited (or systemd said nothing proving it did): no seal
        recorded = _read_doc(launch / "launch.json") or {}
        files = {}
        out = launch / "out"
        before = _read_doc(launch / "audit-before")
        if before is not None:
            from lu_machinery.dispatcher import change_capture, git, placement

            checkout = self.run_dir(h) / "checkout"
            capture = change_capture.observe(checkout, before)
            try:
                hidden = set(git._hidden_paths(checkout))
                for field in ("dirty", "files"):
                    capture[field] = sorted(hidden.union(capture[field]))
            except (OSError, ValueError, subprocess.SubprocessError):
                capture["gaps"].append("checkout_inventory_incomplete")
            if before.get("agent") in ("claude", "codex"):
                try:
                    with os.fdopen(_open_regular(out, "stdout"), "rb") as stream:
                        data = stream.read(placement.PlacementSettings().parser_input_bytes + 1)
                    capture["outside"] = sorted(change_capture.tool_writes(
                        before["agent"], data.decode(errors="replace"), checkout))
                except (Refusal, OSError):
                    capture["gaps"].append("tool_stream_unavailable")
            change_capture.bound_peer(capture, placement.PlacementSettings().control_doc_bytes)
            placement_base._write_json(out / placement.AUDIT_BLOB, capture, root=self.root)
        for name in sorted(os.listdir(out)):
            if not placement_base._BLOB.fullmatch(name) or name.endswith(".part") or name in _RESERVED_OUTPUTS:
                continue
            try:
                fd = _open_regular(out, name)
            except Refusal:
                continue  # a symlink, FIFO or directory is never a result file
            try:
                files[name] = _fd_digest(fd)
            finally:
                os.close(fd)
        cgroup_path = gate.get("cgroup")
        tasks: dict[str, int | None] | None = None
        mem_stats: dict[str, int | None] = {
            "oom_kill": None,
            "memory_peak_bytes": None,
            "memory_max_bytes": recorded.get("memory_cap_bytes")
            if type(recorded.get("memory_cap_bytes")) is int
            else None,
        }
        if isinstance(cgroup_path, str) and cgroup_path.startswith("/") and ".." not in cgroup_path.split("/"):
            cg_dir = self.settings.cgroup_root / cgroup_path.lstrip("/")
            live_stats = dispatch_isolation.read_cgroup_memory_stats(cg_dir)
            mem_stats["oom_kill"] = live_stats["oom_kill"]
            mem_stats["memory_peak_bytes"] = live_stats["memory_peak_bytes"]
            if live_stats["memory_max_bytes"] is not None:
                mem_stats["memory_max_bytes"] = live_stats["memory_max_bytes"]
            tasks = dispatch_isolation.read_cgroup_task_stats(cg_dir)
        placement_base._write_json(launch / "seal", {
            "launch_digest": recorded.get("launch_digest"), "invocation_id": invocation,
            "service_result": os.environ.get("SERVICE_RESULT"), "exit_code": os.environ.get("EXIT_CODE"),
            "exit_status": exit_status, "files": files, "memory": mem_stats, "tasks": tasks,
        }, root=self.root, exclusive=True)
        from lu_machinery.dispatcher import write_boundary

        write_boundary.discard_placed(f"{h}-{n}")
        return 0

    def exec(self, h: str, n: int) -> int:
        """Launch the provider (read-only, or a write run that publishes its own work) for the run and unit
        invocation that passed the gate."""
        from lu_machinery import host_context
        from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV
        from lu_machinery.dispatcher import admission, placement, site_deps, worker, write_boundary
        from lu_machinery.orchestration import dispatch_isolation

        try:
            run = self._open_run(h)
            launch = self.launch_dir(h, n)
            invocation = os.environ.get("INVOCATION_ID", "")
            gate = _read_doc(launch / "gate.json") or {}
            if (not _INVOCATION.fullmatch(invocation) or gate.get("gate") != "passed"
                    or gate.get("invocation_id") != invocation or gate.get("cgroup") != _own_cgroup()):
                raise Refusal("exec_gate_mismatch")
            identity = _read_doc(run / "run.json") or {}
            task_id, nonce = identity.get("task_id"), identity.get("nonce")
            if not isinstance(task_id, str) or not isinstance(nonce, str) or placement_base.run_hash(task_id, nonce) != h:
                raise Refusal("identity_mismatch")
            blobs = {}
            remaining = self.settings.put_quota_bytes
            for name, meta in self._input_metas(h).items():
                size = meta["total"]
                if size > remaining or not placement_base._BLOB.fullmatch(name):
                    raise Refusal("input_record_invalid")
                with os.fdopen(_open_regular(run / "inputs" / "data", name), "rb") as stream:
                    content = stream.read(size + 1)
                if len(content) != size:
                    raise Refusal("inputs_incomplete")
                blobs[name] = content
                remaining -= size
            recorded = _read_doc(launch / "launch.json") or {}
            expected = placement_base.launch_digest(task_id, nonce, self.settings.server, n, placement_base.inputs_digest(blobs))
            if recorded.get("launch_digest") != expected:
                raise Refusal("exec_input_digest_mismatch")
            expected_cap = recorded.get("memory_cap_bytes")
            expected_swap = recorded.get("memory_swap_max_bytes", 0)
            if admission.is_managed_host() and type(expected_cap) is int and expected_cap > 0:
                cg_rel = gate.get("cgroup")
                cg_dir = (
                    self.settings.cgroup_root / cg_rel.lstrip("/")
                    if isinstance(cg_rel, str) and cg_rel.startswith("/") and ".." not in cg_rel.split("/")
                    else None
                )
                if type(expected_swap) is not int or expected_swap < 0:
                    raise Refusal("worker_memory_cap_unverified")
                if dispatch_isolation.verify_cgroup_memory_cap(
                    cg_dir, expected_max_bytes=expected_cap, expected_swap_max_bytes=expected_swap
                ) is not None:
                    raise Refusal("worker_memory_cap_unverified")
            origin = identity.get("origin_url")
            primary = self.settings.repositories.get(origin) if isinstance(origin, str) else None
            if not isinstance(origin, str) or primary is None:
                raise Refusal("origin_unknown")
            request = placement._load_json(blobs["spec"], "placement_request_invalid") if "spec" in blobs else {}
            if not isinstance(request, dict):
                raise Refusal("placement_request_invalid")
            no_admin = dispatch_isolation.restrict_worker(request, origin=origin)
            self._open_run(h)
            from lu_machinery.dispatcher import change_capture

            # ExecStopPost sees the unit's original binding, not this worker's product projection.
            protected = change_capture.protected_paths()
            # Validate the original host binding before selecting a product for this unit.
            # The state projection keeps the host's durable state independent of the selected clone.
            context_source = os.environ.get(host_context.CONTEXT_ENV, str(host_context.DEFAULT_PATH))
            if binding := host_context.project_sandbox_state(launch):
                os.environ[host_context.CONTEXT_ENV] = str(binding.path)
            os.environ[write_boundary.PLACEMENT_HOST_CONTEXT_ENV] = context_source
            # Telemetry from this placed run names this server, never main's identity fallback.
            os.environ[MONITOR_HOST_ID_ENV] = self.settings.server
            os.environ[PRODUCT_ROOT_ENV] = str(primary)
            # Seed both modes after upload validation, outside the host lock and before
            # the worker applies the provider's write boundary.
            checkout = run / "checkout"
            if (checkout / site_deps.SITE / "package-lock.json").is_file():
                placement.validate_request(blobs, task_id, nonce, put_quota_bytes=self.settings.put_quota_bytes)
            self._repository_environment(primary, origin, checkout)
            self._site_dependencies(site_deps.provision_placed, primary, origin, checkout)
            before = change_capture.snapshot(checkout, protected)
            # A missing input belongs to validate_request's typed refusal, not a KeyError here.
            if "spec" in blobs:
                before["agent"] = request.get("agent")
            placement_base._write_json(launch / "audit-before", before, root=self.root)
            return worker.run_placed_provider(task_id=task_id, run_nonce=nonce, launch_number=n,
                                              worktree=checkout, run_dir=launch / "out",
                                              peer_state=self.root, blobs=blobs,
                                              no_admin=no_admin,
                                              put_quota_bytes=self.settings.put_quota_bytes)
        except dispatch_isolation.NoAdminRefused as exc:
            self._exec_failed(h, n, str(exc))
        except (Refusal, placement_base.PlacementError) as exc:
            self._exec_failed(h, n, f"hands_serve: {exc.code}")
        except OSError as exc:
            reason = errno.errorcode.get(exc.errno, "unknown") if isinstance(exc.errno, int) else "unknown"
            self._exec_failed(h, n, f"hands_serve: exec_failed: {type(exc).__name__} reason={reason} "
                                    f"path={self._path_category(h, exc.filename)}")
        except ValueError as exc:
            # Only the leading typed code of the message (worker's provider-setup rule), or without one the function
            # that refused; the message's detail can name paths.
            message = exc.args[0] if len(exc.args) == 1 and type(exc.args[0]) is str else ""
            code = worker._MESSAGE_REFUSAL_CODE.match(message)
            suffix = (f" code={code.group(1)}" if code is not None and "_" in code.group(1)
                      else f" check={_refusing_function(exc)}")
            # claude_launch wraps a value-free refusal. A label verified on main still needs its own peer binding.
            if message.startswith("CLAUDE_ACCOUNT_REFUSED: "):
                from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_ACCOUNT_REFUSAL_CODES

                reason = message.removeprefix("CLAUDE_ACCOUNT_REFUSED: ")
                if reason in CLAUDE_ACCOUNT_REFUSAL_CODES:
                    suffix = f" code={reason}"
            self._exec_failed(h, n, f"hands_serve: exec_failed: {type(exc).__name__}{suffix}")
        return 2

    def _exec_failed(self, h: str, n: int, line: str) -> None:
        """Log why exec ended before its provider, to the peer's journal and to the launch's sealed ``stderr``.

        The seal then lists ``stderr`` without a receipt, and main records this line as the run's error instead of
        a bare ``seal_invalid``. Best effort: a launch directory that is gone or not a plain directory keeps the
        journal line only.
        """
        print(line, file=sys.stderr)
        with suppress(OSError):
            out = os.open(self.launch_dir(h, n) / "out", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                fd = os.open("stderr", flags, 0o600, dir_fd=out)
            finally:
                os.close(out)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(line + "\n")

    def _path_category(self, h: str, filename: object) -> str:
        """Which kind of path an exec ``OSError`` names, never the path itself: the journal is the peer's log.

        A bare name is a command looked up on ``PATH``; an absolute path is placed under the first root that holds
        it, most specific first.
        """
        if isinstance(filename, os.PathLike):
            filename = os.fspath(filename)  # Popen keeps a Path cwd or executable as the error's filename
        if isinstance(filename, bytes):
            filename = os.fsdecode(filename)
        if not isinstance(filename, str) or not filename:
            return "none"
        if not os.path.isabs(filename):
            return "command" if os.sep not in filename else "relative"
        path = Path(os.path.normpath(filename))
        roots = [("run_checkout", self.run_dir(h) / "checkout"), ("peer_state", self.root),
                 *(("product_clone", clone) for clone in self.settings.repositories.values()),
                 ("runtime", Path(sys.prefix)), ("home", Path(os.path.expanduser("~")))]
        return next((name for name, root in roots if root.is_absolute() and path.is_relative_to(root)), "other")


def _site_install_commit(primary: Path, main: str, checkout: Path) -> str:
    """Find a reviewed snapshot of both projects. Root and site locks can change independently."""
    from lu_machinery.dispatcher import site_deps, write_boundary

    paths = [(project / name).as_posix() for project in (Path(), Path(site_deps.SITE))
             for name in site_deps.INSTALL_INPUTS[:2]]
    if (checkout / site_deps.SITE).is_symlink() or any((checkout / path).is_symlink() for path in paths):
        raise site_deps.NotCacheable("linked npm input")
    git = write_boundary._plain_git
    env = write_boundary._NO_LAZY_FETCH
    wanted = git(primary, "hash-object", "--no-filters", "--", *(str(checkout / p) for p in paths),
                 env=env).splitlines()

    def match(commits: list[str]) -> str | None:
        requests = "".join(f"{commit}:{path}\n" for commit in commits for path in paths)
        blobs = git(primary, "cat-file", "--batch-check=%(objectname)", data=requests.encode(), env=env).splitlines()
        for index, commit in enumerate(commits):
            if blobs[index * len(paths):(index + 1) * len(paths)] == wanted:
                return commit
        return None

    if match([main]):
        return main
    # Ask only about commits touching these four files. No branch code, npm config or archives
    # enter the install. On a miss retain the original per-project clone/main checks and refusal.
    changes = git(primary, "rev-list", "--first-parent", main, "--", *paths, env=env)
    return match(changes.decode("ascii").splitlines()) or main


def _export_manifests(primary: Path, head: str, target: Path, *, vendored: bool = False) -> None:
    """Write what the dependency checks read of commit ``head``: its top-level files and every npm manifest, and
    with ``vendored`` the package archives in the tree that its npm locks install (``file:``).

    The commit is unreviewed: its blobs are copied raw, because a Git checkout would run the filters its
    ``.gitattributes`` names. Links stay links. No exported name may repeat or lie below another, so every parent
    directory is one this made and nothing is written through a link."""
    from lu_machinery.dispatcher import site_deps, write_boundary

    refusal = "commit_unreadable"
    listing = write_boundary._plain_git(primary, "ls-tree", "-r", "-z", "--full-tree", head,
                                        env=write_boundary._NO_LAZY_FETCH, refusal=refusal)
    records = []
    for record in filter(None, os.fsdecode(listing).split("\0")):
        meta, _, name = record.partition("\t")
        records.append((*meta.split(), name))
    archives = set()
    if vendored:
        locks = [(oid, name) for _, kind, oid, name in records if kind == "blob" and name.split("/")[-1] == "package-lock.json"]
        for (_, name), data in zip(locks, write_boundary._cat_blobs(primary, [oid for oid, _ in locks], refusal), strict=True):
            packages = json_depth.loads(data, max_depth=json_depth.MAX_DEPTH_CEILING)["packages"]
            archives |= {os.path.normpath(Path(name).parent / entry["resolved"].removeprefix("file:"))
                         for entry in packages.values() if str(entry.get("resolved", "")).startswith("file:")}
    entries: list[tuple[bool, str, str]] = []
    for mode, kind, oid, name in records:
        parts = name.split("/")
        if kind != "blob" or (len(parts) > 1 and parts[-1] not in site_deps.INSTALL_INPUTS and name not in archives):
            continue
        if any(part.lower() in {"", ".", "..", ".git"} for part in parts):
            raise ValueError("the tree names a path outside itself")
        entries.append((mode == "120000", name, oid))
    names = {name for _, name, _ in entries}
    if len(names) != len(entries) or any(str(parent) in names for name in names for parent in Path(name).parents):
        raise ValueError("the tree names one path twice")
    for (link, name, _), data in zip(
            entries, write_boundary._cat_blobs(primary, [oid for *_, oid in entries], refusal), strict=True):
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if link:
            path.symlink_to(os.fsdecode(data))
        else:
            path.write_bytes(data)


def slice_cgroup(name: str) -> str:
    """The cgroup path of slice unit ``name`` below the cgroup root: each dash is a nesting step, so
    ``a-b.slice`` is ``a.slice/a-b.slice`` (systemd.slice(5), systemd.unit(5) "Slice units")."""
    parts = name.removesuffix(".slice").split("-")
    return "/".join("-".join(parts[:depth]) + ".slice" for depth in range(1, len(parts) + 1))


def _main_exit_status(env: Mapping[str, str]) -> int | None:
    """The main process's exit as ``Popen.returncode`` reads it, from the variables systemd passes to stop commands
    (systemd.exec(5)); ``None`` unless they prove that process exited: ``$MAINPID`` set means it may still run."""
    code, status = env.get("EXIT_CODE"), env.get("EXIT_STATUS", "")
    if not env.get("SERVICE_RESULT") or env.get("MAINPID"):
        return None
    if code == "exited" and status.isdigit():
        return int(status)
    if code in ("killed", "dumped"):
        try:
            return -signal.Signals[f"SIG{status}"].value
        except KeyError:
            return None
    return None


def _own_cgroup() -> str:
    """This process's cgroup v2 path, read from inside the unit."""
    for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines():
        if line.startswith("0::/"):
            return line[3:]
    raise Refusal("cgroup_unknown")


def _meminfo(key: str) -> int:
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        name, _, value = line.partition(":")
        if name == key:
            return int(value.split()[0]) * 1024
    raise Refusal("meminfo_unavailable")


def _read_doc(path: Path) -> dict[str, Any] | None:
    try:
        return placement_base._read_json(path)
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError, placement_base.PlacementError):
        raise Refusal("record_invalid") from None


def _open_regular(directory: Path, name: str) -> int:
    """A descriptor for regular file ``name`` in ``directory``, following no symlink at either level and never
    blocking on a FIFO; anything else is ``not_listed``."""
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        raise Refusal("not_listed") from None
    finally:
        os.close(dir_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refusal("not_listed")
    return fd


def output_time(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?\+00:00", value,
    ) else None


def _output_sample(launch: Path, h: str) -> tuple[str, str | None] | None:
    """Only two UTC times may travel before seal. A damaged or old record cannot fail check."""
    try:
        with os.fdopen(_open_regular(launch / "out" / ".task", "task.json"), "rb") as stream:
            record = json_depth.loads(stream.read(256 * 1024), max_depth=placement_base._JSON_MAX_DEPTH)
        if not isinstance(record, dict):
            return None
        task, nonce = record.get("task_id"), record.get("run_nonce")
        if not isinstance(task, str) or not isinstance(nonce, str) or placement_base.run_hash(task, nonce) != h:
            return None
        if at := output_time(record.get("last_output_at")):
            live = record.get("status") == "running" and not record.get("settling_at")
            return at, output_time(record.get("silent_checked_at")) if live else None
    except (OSError, ValueError, RecursionError, Refusal):
        pass
    return None


def _fd_digest(fd: int) -> dict[str, Any]:
    """Size and sha256 of one open file, both read through the same descriptor."""
    digest, size = hashlib.sha256(), 0
    while block := os.read(fd, 1 << 20):
        digest.update(block)
        size += len(block)
    return {"size": size, "sha256": digest.hexdigest()}


def _synced(path: Path) -> bool:
    """``path`` exists, its name synced first: an interrupted call may have published it and died before syncing its
    directory, and a verb answers for a name only once it survives a power loss."""
    if not path.exists():
        return False
    placement_base._fsync_dir(path.parent)
    return True


def _sync_filesystem(path: Path, timeout: float) -> None:
    """Sync the whole filesystem that holds ``path`` (``sync -f``, syncfs(2)); a failure is a typed refusal."""
    try:
        # A fixed argv list; no shell.
        done = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            ["sync", "-f", str(path)], capture_output=True, check=False, stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise NoAnswer("sync_timeout") from None
    if done.returncode != 0:
        raise Refusal("sync_failed")


def _is_run_name(name: str) -> bool:
    return bool(_H.fullmatch(name))


def _bound_list_warnings(rows: dict[str, Any], warnings: list[str]) -> list[str]:
    base = len(json.dumps({"ok": True, "runs": rows}, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()) + 1
    left = _LIST_REPLY_MAX_BYTES - base - len(b',"warnings":[]')
    kept: list[str] = []
    for index, item in enumerate(warnings):
        need, omitted = len(json.dumps(item).encode()) + bool(kept), len(warnings) - index
        reserve = len(json.dumps(f"omitted {omitted - 1} stray entries").encode()) + 1 if omitted > 1 else 0
        if need + reserve <= left:
            kept.append(item)
            left -= need
            continue
        if len(json.dumps(tail := f"omitted {omitted} stray entries").encode()) + bool(kept) <= left:
            kept.append(tail)
        break
    return kept


def _names(directory: Path) -> list[str]:
    try:
        return sorted(os.listdir(directory))
    except FileNotFoundError:
        return []


def _remove_durable(entry: Path) -> None:
    """Delete ``entry`` (a run directory, or any other file left in its place) and sync its directory."""
    if entry.is_symlink() or (entry.exists() and not entry.is_dir()):
        placement_base._unlink_durable(entry)
    elif entry.exists():
        shutil.rmtree(entry)
        placement_base._fsync_dir(entry.parent)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _synced_length(part: Path) -> int:
    """The length of partial file ``part`` once its bytes and its name are on disk; 0 when there is none.

    A failed sync deletes the file before the error propagates: after a failed fsync, Linux can report a later one
    clean although the bytes never reached the disk, so bytes whose sync once failed are never credited.
    """
    try:
        fd = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return 0
    try:
        return _sync_partial(fd, part)
    finally:
        os.close(fd)


def _sync_partial(fd: int, part: Path) -> int:
    """Sync open partial file ``fd`` and its name, then return its length; a failed sync deletes it first."""
    try:
        os.fsync(fd)
        placement_base._fsync_dir(part.parent)
    except OSError:
        placement_base._unlink_durable(part)
        raise
    return os.fstat(fd).st_size


def _git(repository: Path, *args: str, timeout: float, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    """Git with no inherited ``GIT_*`` redirection; a fixed argv list, no shell. A call past ``timeout`` may have
    changed the checkout, so it is ``NoAnswer``: main reads a lost reply, never a refusal."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            ["git", "--no-lazy-fetch", "-C", str(repository), *args], capture_output=True, check=False, env=env,
            stdin=subprocess.DEVNULL if data is None else None, input=data, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise NoAnswer("git_timeout") from None


def _has_commit(repository: Path, commit: str, timeout: float) -> bool:
    done = _git(repository, "cat-file", "-t", commit, timeout=timeout)
    return done.returncode == 0 and done.stdout == b"commit\n"


def _private_fetch_login(origin: str, path: str) -> tuple[list[str], dict[str, str]]:
    """Git settings and environment that let one fetch read a registered private repository; empty for any other.

    The settings name ``gh`` as the helper for this one URL. The token is never read, copied or recorded here."""
    from lu_machinery.common.git_credentials import verification_credentials
    from lu_machinery.dispatcher import agy_sandbox

    if not agy_sandbox.private_repository(path.strip("/").removesuffix(".git")):
        return [], {}
    try:
        settings = verification_credentials(origin)
    except (OSError, ValueError):
        settings = []
    if not settings:
        return [], {}
    # The fetch has a temporary HOME, so gh is told where this server's login is.
    config = os.environ.get("GH_CONFIG_DIR") or str(
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "gh")
    return settings, {"GH_CONFIG_DIR": config}


def _fetch_commits(primary: Path, origin: str, commits: list[str], timeout: float, *,
                   tips: list[str] | None = None) -> str:
    """Fetch only the requested object IDs over HTTPS, with no ref updates: anonymously, or with this server's own
    GitHub login for a registered private repository (#3162). ``tips`` receives the commits of requested branches."""
    try:
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or not url.path or url.query or url.fragment):
            return "origin_fetch_unsupported"
    except ValueError:
        return "origin_fetch_unsupported"
    credentials, login = _private_fetch_login(origin, url.path)

    objects = _git(primary, "rev-parse", "--path-format=absolute", "--git-path", "objects", timeout=timeout)
    if objects.returncode:
        return "commit_fetch_failed"
    # The peer's checkout can stay weeks behind the last main it fetched.
    negotiation: list[str] = []
    for ref in ("HEAD", "refs/remotes/origin/main"):
        known = _git(primary, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", timeout=timeout)
        tip = known.stdout.decode("ascii", "replace").strip()
        if known.returncode == 0 and _COMMIT.fullmatch(tip) and f"--negotiation-tip={tip}" not in negotiation:
            negotiation.append(f"--negotiation-tip={tip}")

    # Only the object directory is shared. The temporary Git directory and home have no local config,
    # credentials, URL rewrites, hooks or other remotes that could affect the transfer.
    try:
        with tempfile.TemporaryDirectory(prefix="hands-fetch-") as temp:
            from lu_machinery.git_durability import apply_git_durability_env

            env = apply_git_durability_env({
                "PATH": os.defpath, "HOME": temp, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "https", "GIT_TERMINAL_PROMPT": "0", **login,
            })
            subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                ["git", "init", "--quiet", "--bare", "--template="], cwd=temp, env=env, check=True,
                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
            env["GIT_OBJECT_DIRECTORY"] = os.fsdecode(objects.stdout.removesuffix(b"\n"))
            with subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                ["git", "--no-lazy-fetch", "-c", "http.followRedirects=false", "-c", "credential.interactive=false",
                 "-c", "fetch.fsckObjects=true", *(arg for setting in credentials for arg in ("-c", setting)), "fetch", "--no-tags", "--no-recurse-submodules", "--no-prune",
                 "--no-write-fetch-head", "--no-auto-maintenance", *negotiation, "--", origin, *commits],
                cwd=temp, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                start_new_session=True,
            ) as child:
                try:
                    _, stderr = child.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    raise
                if child.returncode == 0:
                    if tips is not None:
                        tips += subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                            ["git", "for-each-ref", "--format=%(objectname)"], cwd=temp, env=env, check=True, text=True,
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout).stdout.split()
                    return "fetched"
    except subprocess.TimeoutExpired:
        return "git_timeout"
    except (OSError, subprocess.CalledProcessError):
        return "commit_fetch_failed"
    if any(b"fatal: remote error: upload-pack: not our ref " + commit.encode("ascii") in stderr.splitlines()
           for commit in commits):
        return "commit_missing"
    return "commit_fetch_failed"


def _checkout_report(checkout: Path, base: str, timeout: float) -> dict[str, Any]:
    """What ``placement.check_prepare`` compares: is it a linked worktree, and its branch, origin, head and base."""
    def out(*args: str) -> str | None:
        done = _git(checkout, *args, timeout=timeout)
        return done.stdout.decode("utf-8", "replace").strip() if done.returncode == 0 else None

    git_dir, common = out("rev-parse", "--path-format=absolute", "--git-dir"), out(
        "rev-parse", "--path-format=absolute", "--git-common-dir")
    return {
        "linked_worktree": git_dir is not None and common is not None and git_dir != common,
        "branch": out("symbolic-ref", "--short", "-q", "HEAD"), "origin_url": out("remote", "get-url", "origin"),
        "head": out("rev-parse", "HEAD"), "base": out("rev-parse", "--verify", "-q", f"{base}^{{commit}}"),
    }


# ------------------------------------------------------------------------------------------------- serving


def serve(host: Host, raw: str | None, stdin: BinaryIO, stdout: BinaryIO) -> int:
    """Answer one request: a JSON header line, then ``get`` or ``artifacts`` bytes. A typed refusal is an answer (exit 0)."""
    data = b""
    try:
        request = parse_request(raw)
        verb = request["verb"]
        if verb == "hello":
            extended = stdin.read(1) == PRESSURE_REQUEST
            started = time.monotonic()
            header = host.hello()
            if extended:
                from lu_machinery.orchestration import admission_shadow

                pressure = admission_shadow._read_pressure_resources(Path("/proc"), ("cpu", "io"))
                header.update(cpu_avg10=pressure["cpu.some"]["avg10"], cpu_avg60=pressure["cpu.some"]["avg60"],
                              io_full_avg60=pressure["io.full"]["avg60"], sample_age_s=time.monotonic() - started)
        elif verb == "probe_session":
            from lu_machinery.dispatcher.session_continue import probe

            header = probe(request["continuation"], host.root)
        elif verb == "test_slots":
            header = host.test_slots()
        elif verb == "logins":
            from lu_machinery.api.account_logins import placed_logins

            header = {"accounts": placed_logins()}
        elif verb == "codex_logins":
            from lu_machinery.agent_runtime import codex_accounts
            from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS

            header = {"accounts": [
                *(row for label in codex_accounts.CODEX_SUBSCRIPTION_ACCOUNTS for row in codex_accounts.login_report(label)),
                *(row for label in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS for row in codex_accounts.claude_login_report(label)),
            ]}
        elif verb == "can_run":
            header = host.can_run(request["origin_url"], request["head"], request["mode"], request["push_gate"],
                                  request["branch"])
        elif verb == "prepare":
            header = host.prepare(request["h"], request["task_id"], request["nonce"], request["spec"])
        elif verb in ("put", "stage", "import_head"):
            limit = host.settings.put_quota_bytes if verb == "import_head" else host.settings.chunk_bytes
            if verb == "stage":  # one whole file, so main's limit for an input applies, not the size of a chunk
                from lu_machinery.dispatcher import agy_sandbox

                limit = agy_sandbox.MAX_INPUT_BYTES
            if request["length"] > limit:
                raise Refusal("chunk_too_large")
            chunk = stdin.read(request["length"] + 1)  # one byte more proves nothing follows the chunk
            if len(chunk) != request["length"]:
                raise Refusal("request_invalid")
            if verb == "import_head":
                header = host.import_head(request["origin_url"], request["head"], request["base"], chunk)
            elif verb == "stage":
                header = host.stage(request["h"], request["source_task_id"], request["source_nonce"],
                                    request["sha256"], chunk)
            else:
                header = host.put(request["h"], request["name"], request["sha256"], request["total"],
                                  request["offset"], chunk)
        elif verb == "start":
            header = host.start(request["h"], request["n"], request["launch_digest"])
        elif verb == "check":
            header = host.check(request["h"])
        elif verb == "watch":
            header = host.watch(request["h"], request["n"])
        elif verb == "follow":
            host.follow(stdout)
            header = {}
        elif verb == "stop":
            header = host.stop(request["h"], request["linger"])
        elif verb == "artifacts":
            host.artifacts(request["h"], request["n"], request["selected"], stdout)
            return 0
        elif verb == "get":
            header, data = host.get(request["h"], request["n"], request["name"], request["offset"], request["limit"])
        elif verb in ("release", "retain"):
            header = host.release(request["h"], keep=verb == "retain")
        else:
            header = host.list()
        reply = {"ok": True, **header}
    except Refusal as exc:
        reply, data = {"ok": False, "code": exc.code}, b""
    stdout.write(json.dumps(reply, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n")
    stdout.write(data)
    stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=_UNIT_SELF, description=__doc__.splitlines()[0])
    parser.add_argument("--settings", required=True)
    parser.add_argument("unit_verb", nargs="?", choices=("gate", "seal", "exec", "can_run"))
    parser.add_argument("h", nargs="?")
    parser.add_argument("n", nargs="?")
    args = parser.parse_args(argv)
    if not SAFE_PATH.fullmatch(args.settings):
        print("hands_serve: --settings must be an absolute path of safe characters", file=sys.stderr)
        return 2
    try:
        settings = ServeSettings.load(Path(args.settings))
    except (OSError, ValueError, RecursionError) as exc:
        print(f"hands_serve: settings_invalid: {type(exc).__name__}", file=sys.stderr)
        if args.unit_verb is None:  # main reads a typed refusal an operator must clear, not a lost reply
            sys.stdout.buffer.write(b'{"code":"settings_invalid","ok":false}\n')
            sys.stdout.buffer.flush()
            return 0
        return 2
    host = Host(settings, Path(args.settings))
    if args.unit_verb is None:
        if args.h is not None:
            return 2
        try:
            return serve(host, os.environ.get("SSH_ORIGINAL_COMMAND"), sys.stdin.buffer, sys.stdout.buffer)
        except NoAnswer as exc:
            print(f"hands_serve: no answer: {exc}", file=sys.stderr)
            return 3
        except Exception as exc:  # an error that proves nothing about what happened: no reply, exit 1
            print(f"hands_serve: internal error {type(exc).__name__}", file=sys.stderr)
            return 1
    if args.unit_verb == "can_run":
        if args.h is not None:
            return 2
        from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV

        os.environ.pop(PRODUCT_ROOT_ENV, None)  # exec validates the host's own binding without it, too
        print(json.dumps({"reason": host.check_can_run(**json_depth.loads(sys.stdin.read(), max_depth=2))}))
        return 0
    if (args.h is None or not _H.fullmatch(args.h) or args.n is None or not args.n.isdigit()
            or str(int(args.n)) != args.n):
        return 2
    verb = {"gate": host.gate, "seal": host.seal, "exec": host.exec}[args.unit_verb]
    return verb(args.h, int(args.n))


if __name__ == "__main__":
    raise SystemExit(main())

"""Main's SSH client for the placement ``Hands`` protocol; ``hands_serve`` is the peer server's end.

``SshHands`` implements ``placement.Hands`` plus ``hello``. Every call is one ``ssh`` process with a fixed argv
(ssh_config(5)): no configuration file is read (``-F none``), the one identity is offered (``IdentitiesOnly``), the
host key must match the pinned known-hosts file under its alias (``StrictHostKeyChecking=yes`` with
``UpdateHostKeys=no``, so nothing is learned or rewritten), the connection leaves from main's private address
(``BindAddress``), and no forwarding or connection sharing is set up. The peer's ``authorized_keys`` line
(``hands_serve.authorized_key_line``) refuses forwarding again on its side. ssh's own keepalive
(``ServerAliveInterval``, ``ServerAliveCountMax``) ends a call whose server disappeared, long before its timeout; an
upload is bounded by its timeout alone.

The target is a private IP address from main's placement configuration. A hostname, or an address outside
``private_network_subnet_cidr``, is refused as ``placement_address_not_private`` when ``SshHands`` is built, so no
``ssh`` process (and no socket) is ever started for it.

Errors map onto the protocol: ``ssh``'s own failure with no reply before authentication succeeded (exit 255:
connect, host key or authentication) is ``HandsUnreachable``; a reply that is missing, cut, late or malformed after the request may have run is
``HandsReplyLost``; the server's typed refusal is ``HandsRefused``. Reply values pass to ``placement`` as the
server sent them, so its own validation, not this client, decides whether a ``check`` or ``list`` reply is usable.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import re
import selectors
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.dispatcher import placement, placement_base
from lu_machinery.dispatcher.hands_serve import (
    FOLLOW_INTERVAL_S,
    PRESSURE_FIELDS,
    PRESSURE_REQUEST,
    PROTOCOL,
    REQUEST_MAX_BYTES,
    SAFE_PATH,
    output_time,
)
from lu_machinery.dispatcher.placement import (
    CheckReply,
    HandsRefused,
    HandsReplyLost,
    HandsUnreachable,
    Inventory,
    LaunchState,
    PlacementError,
)

_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LOGIN_ROWS_MAX = 8  # not-a-parameter: two Codex logins with at most two problems each, two of Claude and two of AGY
# What a server's own sign-in probe (``api.account_logins``) says when the provider's CLI gave no answer.
_PROBE_CODES = frozenset({"probe_failed", "probe_timeout", "unreadable_status", "claude_cli_not_found", "agy_cli_not_found"})
# Every code that ``codex_accounts`` can give, beside those of an unreadable binding file. A reply with any other code is
# lost as a whole.
_CODEX_LOGIN_CODES = frozenset(f"codex_account_{reason}" for reason in (
    "ambient_conflict", "binding_shared", "default_not_subscription", "home_not_private", "home_unavailable",
    "login_changed", "login_expired", "login_rejected", "login_unreadable", "login_unverified", "not_logged_in",
    "renewal_busy", "renewal_failed", "renewal_late", "renewal_refused", "renewal_unknown", "unbound", "unknown"))
_REASON = re.compile(_CODE.pattern + r"(?:: [A-Za-z0-9 ._/-]{1,120})?")
_BOOT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SSH_FAILED = 255  # ssh(1): "exits with 255 if an error occurred"
_FOLLOW_DEPTH = 3  # not-a-parameter: both frame and snapshot nest the timestamp pair inside the live map
# ssh logs this at ``LogLevel=VERBOSE`` once user authentication succeeded: from then on the request is on its way,
# so a later failure may follow a request the server ran. Text that could carry it before authentication (an sshd
# banner) can only make an unreachable peer read as a lost reply, the cautious direction.
_AUTHENTICATED = b"Authenticated to "
# The ``hello`` mapping of the C3 placement contract (card #2279, #2960): main compares protocol and wheel with its
# configuration, deducts the runner reservation, and checks peer kernel memory PSI before placement.
_PRESSURE_HELLO_FIELDS = (
    "memory_psi_some_avg10",
    "memory_psi_some_avg60",
    "memory_psi_some_avg300",
    "memory_psi_some_total",
    "memory_psi_age_s",
)
# What the peer can run (#3162): model IDs, account labels and the origins it has a checkout of. None: it did not say.
_CAPABILITY_HELLO_FIELDS = ("models", "accounts", "repositories")
_LOAD_HELLO_FIELD = "load_per_cpu"  # the one-minute load average per processor (#2798). None: it did not say.
LEGACY_HELLO_FIELDS = (
    "protocol_version", "wheel_sha256", "boot_id", "available_memory_bytes", "available_cpu",
    "ops_slice_memory_bytes", "runner_slice_memory_bytes", "sources_available",
    *_PRESSURE_HELLO_FIELDS, *_CAPABILITY_HELLO_FIELDS, _LOAD_HELLO_FIELD,
)
HELLO_FIELDS = (*LEGACY_HELLO_FIELDS, *PRESSURE_FIELDS)


def _network(cidr: object) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    try:
        network = ipaddress.ip_network(cidr, strict=True) if isinstance(cidr, str) else None
    except ValueError:
        network = None
    # ``is_private`` is an ipaddress property, not a method.
    if network is None or not network.is_private:  # nosemgrep: python.lang.maintainability.is-function-without-parentheses
        raise PlacementError("placement_settings_invalid", "private_network_subnet_cidr must be a private network")
    return network


def _private_address(value: object, network: ipaddress.IPv4Network | ipaddress.IPv6Network) -> str:
    """An IP literal in canonical form inside the private network; a hostname is never resolved."""
    try:
        address = ipaddress.ip_address(value) if isinstance(value, str) else None
    except ValueError:
        address = None
    # ``is_private`` is an ipaddress property: a private network can hold globally reachable exceptions.
    if (address is None or str(address) != value or address not in network
            or not address.is_private):  # nosemgrep: python.lang.maintainability.is-function-without-parentheses
        raise PlacementError("placement_address_not_private", repr(value))
    return value


def _absolute(value: object, name: str) -> Path:
    """An absolute path ssh reads as this one file: ``UserKnownHostsFile`` takes a list split at spaces, and
    ``IdentityFile`` and ``UserKnownHostsFile`` expand ``%`` tokens, ``~`` and ``${...}``."""
    if not isinstance(value, str | Path) or not SAFE_PATH.fullmatch(str(value)):
        raise PlacementError("placement_settings_invalid", f"{name} must be an absolute path of plain characters")
    return Path(value)


def _positive(value: object, name: str, *, whole: bool) -> Any:
    if isinstance(value, bool) or not isinstance(value, int if whole else int | float) or value <= 0:
        raise PlacementError("placement_settings_invalid", f"{name} must be a positive number")
    return value


def _is_login_row(row: object) -> bool:
    """Whether ``row`` has the form of ``codex_accounts.login_report``. Main shows and sends what is in it."""
    from lu_machinery.agent_runtime.agy_accounts import AGY_ACCOUNT_LABELS, AGY_LOGIN_CODES
    from lu_machinery.agent_runtime.attempt_boundary import (
        CLAUDE_ACCOUNT_REFUSAL_CODES,
        CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS,
    )
    from lu_machinery.agent_runtime.codex_accounts import CODEX_SUBSCRIPTION_ACCOUNTS

    if not isinstance(row, dict) or set(row) != {"account", "ends_at", "code", "since"}:
        return False
    end, code, since = row["ends_at"], row["code"], row["since"]
    try:
        dated = end is None or (isinstance(end, str) and datetime.fromisoformat(end).strftime("%Y-%m-%dT%H:%M:%SZ") == end)
    except ValueError:
        return False
    if row["account"] in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
        codes = CLAUDE_ACCOUNT_REFUSAL_CODES | _PROBE_CODES
    elif row["account"] in [f"agy:{label}" for label in AGY_ACCOUNT_LABELS]:
        codes = AGY_LOGIN_CODES | _PROBE_CODES
    elif row["account"] in CODEX_SUBSCRIPTION_ACCOUNTS:
        codes = _CODEX_LOGIN_CODES | {code.replace("claude_account", "codex_account") for code in CLAUDE_ACCOUNT_REFUSAL_CODES
                                      if code.startswith("claude_account_binding_")}
    else:
        return False
    return (dated
            and (code is None or (isinstance(code, str) and code in codes))
            and (since is None or (type(since) is int and 0 <= since < 10**11)))


class SshHands:
    """``placement.Hands`` over one forced-command SSH key; every call is one session and one verb.

    Every value is checked here, before any call: the addresses must be private (see the module docstring), and a
    wrong value of any other kind is ``placement_settings_invalid``. The keyword defaults are this protocol's
    documented settings; the peer's port defaults to the SSH port and the login to main's own user name.
    """

    def __init__(self, server: str, *, address: str, host_key_alias: str, identity_file: str | Path,
                 known_hosts_file: str | Path, bind_address: str, private_network_subnet_cidr: str,
                 port: int = 22, ssh: str | Path = "/usr/bin/ssh", connect_timeout_s: int = 10,
                 timeout_s: float = 120.0, reply_max_bytes: int = 1024 * 1024,
                 alive_interval_s: int = placement.PlacementSettings.ssh_alive_interval_s,
                 alive_count_max: int = placement.PlacementSettings.ssh_alive_count_max) -> None:
        network = _network(private_network_subnet_cidr)
        self.address = _private_address(address, network)
        self.bind_address = _private_address(bind_address, network)
        if not isinstance(server, str) or not placement._ID.fullmatch(server) or server == placement.MAIN:
            raise PlacementError("placement_settings_invalid", "server")
        if not isinstance(host_key_alias, str) or not placement._ID.fullmatch(host_key_alias):
            raise PlacementError("placement_settings_invalid", "host_key_alias")
        self.server = server
        self.host_key_alias = host_key_alias
        self.identity_file = _absolute(identity_file, "identity_file")
        self.known_hosts_file = _absolute(known_hosts_file, "known_hosts_file")
        self.ssh = _absolute(ssh, "ssh")
        self.port = _positive(port, "port", whole=True)
        if self.port > 65535:
            raise PlacementError("placement_settings_invalid", "port")
        self.connect_timeout_s = _positive(connect_timeout_s, "connect_timeout_s", whole=True)
        self.timeout_s = float(_positive(timeout_s, "timeout_s", whole=False))
        self.reply_max_bytes = _positive(reply_max_bytes, "reply_max_bytes", whole=True)
        self.alive_interval_s = _positive(alive_interval_s, "alive_interval_s", whole=True)
        self.alive_count_max = _positive(alive_count_max, "alive_count_max", whole=True)

    def argv(self, request: str, *, alive_count_max: int | None = None) -> list[str]:
        return [
            str(self.ssh), "-F", "none", "-T",
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-i", str(self.identity_file),
            "-o", f"UserKnownHostsFile={self.known_hosts_file}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no", "-o", f"HostKeyAlias={self.host_key_alias}",
            "-o", f"BindAddress={self.bind_address}",
            "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ControlMaster=no",
            "-o", f"ConnectTimeout={self.connect_timeout_s}", "-o", "LogLevel=VERBOSE",
            "-o", f"ServerAliveInterval={self.alive_interval_s}",
            "-o", f"ServerAliveCountMax={alive_count_max or self.alive_count_max}",
            "-p", str(self.port), "--", self.address, request,
        ]

    def _call(self, verb: str, fields: Mapping[str, object] | None = None, *, stdin: bytes = b"",
              timeout: float | None = None, data_max: int = 0,
              on_data: Callable[[bytes], None] | None = None,
              cancel: threading.Event | None = None) -> tuple[dict[str, Any], bytes]:
        request = json.dumps({"v": PROTOCOL, "verb": verb, **(fields or {})}, sort_keys=True, separators=(",", ":"))
        if len(request.encode()) > REQUEST_MAX_BYTES:
            raise PlacementError("placement_request_too_large", verb)
        limit = self.reply_max_bytes + data_max
        seconds = self.timeout_s if timeout is None else timeout
        # ssh's request for a sign of life waits behind the data of an upload, so a slow link delays the answer of a
        # live server: an upload is bounded by its own timeout instead.
        alive = max(self.alive_count_max, math.ceil(seconds / self.alive_interval_s)) if stdin else None
        if verb == "hello":
            stdin = PRESSURE_REQUEST
        argv = self.argv(request, alive_count_max=alive)
        if on_data is not None:
            returncode, out, authenticated = _run(argv, stdin, seconds, limit, on_data=on_data)
        elif cancel is None:
            returncode, out, authenticated = _run(argv, stdin, seconds, limit)
        else:
            returncode, out, authenticated = _run(argv, stdin, seconds, limit, cancel)
        if returncode is None:
            raise HandsReplyLost(verb)  # late or oversize: the request may have run
        if returncode == _SSH_FAILED and not out and not authenticated:
            raise HandsUnreachable(verb)  # connect, host key or authentication: the request never left
        line, newline, rest = out.partition(b"\n")
        if returncode != 0 or not newline or len(line) > self.reply_max_bytes:
            raise HandsReplyLost(verb)
        try:
            header = json_depth.loads(line.decode("utf-8"), max_depth=8, object_pairs_hook=_unique_fields)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise HandsReplyLost(verb) from None
        if not isinstance(header, dict) or not isinstance(header.get("ok"), bool):
            raise HandsReplyLost(verb)
        if header["ok"] is False:
            code = header.get("code")
            if set(header) != {"ok", "code"} or not isinstance(code, str) or not _CODE.fullmatch(code) or rest:
                raise HandsReplyLost(verb)
            raise HandsRefused(code)
        expected = header.get("len", 0) if data_max else 0
        if isinstance(expected, bool) or not isinstance(expected, int) or len(rest) != expected or expected > data_max:
            raise HandsReplyLost(verb)
        return header, rest

    # -- Hands

    def probe_session(self, continuation: str) -> str | None:
        from lu_machinery.dispatcher.session_continue import REFUSALS

        reply, _ = self._call("probe_session", {"continuation": continuation})
        if set(reply) != {"ok", "reason"} or reply["reason"] not in (None, *REFUSALS):
            raise HandsReplyLost("probe_session")
        return cast("str | None", reply["reason"])

    def hello(self) -> Mapping[str, object]:
        """The peer's protocol, wheel, boot and capacity (``HELLO_FIELDS``), every value of its contract type.

        The peer must name itself as this server. Main compares the protocol and wheel with its configuration and
        refuses a mismatch; a reply of any other shape is ``placement_hello_invalid``.
        """
        from lu_machinery.orchestration import server_full

        reply, _ = self._call("hello")
        # Only the extension may degrade to unknown. Keep all v1 shape and value checks.
        reply = {**reply, **{key: server_full.number(reply.get(key), percent=key != "sample_age_s")
                            for key in PRESSURE_FIELDS}}
        if reply.get("server") != self.server:
            raise PlacementError("placement_hello_mismatch", "server")
        # Older peers omit sources_available, memory PSI pressure, capability and load fields.
        # An explicit null for sources_available is malformed; a null in one of the others means unknown.
        optional = (*_PRESSURE_HELLO_FIELDS, *_CAPABILITY_HELLO_FIELDS, _LOAD_HELLO_FIELD)
        reply = {"sources_available": False, **dict.fromkeys(optional), **reply}
        hello: dict[str, Any] = {name: reply.get(name) for name in HELLO_FIELDS}
        counts = [hello[name] for name in ("protocol_version", "available_memory_bytes", "ops_slice_memory_bytes",
                                           "runner_slice_memory_bytes")]
        cpu = hello["available_cpu"]
        if (set(reply) != {"ok", "server", *HELLO_FIELDS}
                or type(hello["sources_available"]) is not bool
                or not all(type(value) is int and value >= 0 for value in counts)
                or not isinstance(hello["wheel_sha256"], str) or not placement._SHA256.fullmatch(hello["wheel_sha256"])
                or not isinstance(hello["boot_id"], str) or not _BOOT_ID.fullmatch(hello["boot_id"])
                or type(cpu) not in (int, float) or not 0 <= cpu < float("inf")):
            raise PlacementError("placement_hello_invalid")
        for avg_field in ("memory_psi_some_avg10", "memory_psi_some_avg60", "memory_psi_some_avg300"):
            val = hello[avg_field]
            if val is not None:
                if type(val) not in (int, float) or not math.isfinite(val) or not 0.0 <= val <= 100.0:
                    raise PlacementError("placement_hello_invalid")
                hello[avg_field] = float(val)
        load = hello[_LOAD_HELLO_FIELD]
        if load is not None and (type(load) not in (int, float) or not 0 <= load < float("inf")):
            raise PlacementError("placement_hello_invalid")
        total_val = hello["memory_psi_some_total"]
        if total_val is not None and (type(total_val) is not int or total_val < 0):
            raise PlacementError("placement_hello_invalid")
        age_val = hello["memory_psi_age_s"]
        if age_val is not None:
            if type(age_val) not in (int, float) or not math.isfinite(age_val) or age_val < 0.0:
                raise PlacementError("placement_hello_invalid")
            hello["memory_psi_age_s"] = float(age_val)
        for name in _CAPABILITY_HELLO_FIELDS:
            names = hello[name]
            if names is not None and not (isinstance(names, list) and all(isinstance(item, str) for item in names)):
                raise PlacementError("placement_hello_invalid")
        hello["available_cpu"] = float(cpu)
        return hello

    def import_head(self, repo: Path, origin_url: str, head: str, *, limit: int) -> None:
        """Send just the requested history since its fork from published main, without writing a ref or file."""
        from lu_machinery.common.commit_id import is_commit_id
        from lu_machinery.dispatcher import git

        if not is_commit_id(head):
            raise HandsRefused("commit_export_failed")
        base = None
        try:
            # A new repository may have no origin/main yet. Even then the pipe has a hard output ceiling.
            with contextlib.suppress(subprocess.CalledProcessError):
                base = git._verification_git(repo, "merge-base", head, "refs/remotes/origin/main")
            revisions = head + "\n" + (f"^{base}\n" if base else "")
            code, pack, _ = _run(
                [git.EXECUTION_SAFE_GIT, "--no-lazy-fetch", "--no-replace-objects", "-C", str(repo),
                 "-c", "core.hooksPath=/dev/null", "-c", "core.alternateRefsCommand=", "pack-objects",
                 "--stdout", "--revs", "--threads=1"], revisions.encode("ascii"), self.timeout_s, limit)
        except (OSError, ValueError, subprocess.SubprocessError, HandsUnreachable):
            raise HandsRefused("commit_export_failed") from None
        if code != 0:
            raise HandsRefused("commit_export_failed")
        reply, _ = self._call("import_head", {"origin_url": origin_url, "head": head, "base": base,
                                              "length": len(pack)}, stdin=pack)
        if reply != {"ok": True, "head": head}:
            raise HandsReplyLost("import_head")

    def can_run(self, origin_url: str, head: str, mode: str, push_gate: Mapping[str, str] | None = None,
                branch: str | None = None) -> str | None:
        """Why the peer could not prepare this commit for a worker, or ``None`` when it can.

        ``push_gate`` is what a write on ``branch`` needs there (``git.push_gate_refusal``); ``None`` checks none."""
        reply, _ = self._call("can_run", {"origin_url": origin_url, "head": head, "mode": mode,
                                        "push_gate": push_gate, "branch": branch})
        reason = reply.get("reason")
        if set(reply) != {"ok", "reason"} or not (
                reason is None or (isinstance(reason, str) and _REASON.fullmatch(reason))):
            raise HandsReplyLost("can_run")
        return reason

    def test_slots(self, *, timeout: float) -> Mapping[str, int]:
        """The peer's test-slot counts (``placement_base.SLOT_COUNTS``). An older peer refuses the request."""
        reply, _ = self._call("test_slots", timeout=timeout)
        counts = {name: reply.get(name) for name in placement_base.SLOT_COUNTS}
        if set(reply) != {"ok", *counts} or not all(type(count) is int and count >= 0 for count in counts.values()):
            raise HandsReplyLost("test_slots")
        return cast(Mapping[str, int], counts)

    def logins(self, *, timeout: float) -> list[dict[str, Any]]:
        """The peer's sign-ins (``account_logins.placed_logins``): labels, dates and codes.

        An older peer refuses the question and is asked the one it knows, about Codex and Claude only. There a Claude
        row names the end of the eight-hour access, which the peer's timer renews, and not that of the sign-in.
        """
        from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS

        try:
            return self._login_rows("logins", timeout)
        except HandsRefused as exc:
            if exc.code != "verb_unknown":
                raise
        return [{**row, "ends_at": None} if row["account"] in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS and row["code"] is None else row
                for row in self._login_rows("codex_logins", timeout)]

    def _login_rows(self, verb: str, timeout: float) -> list[dict[str, Any]]:
        reply, _ = self._call(verb, timeout=timeout)
        rows = reply.get("accounts")
        if (set(reply) != {"ok", "accounts"} or not isinstance(rows, list) or len(rows) > _LOGIN_ROWS_MAX
                or not all(_is_login_row(row) for row in rows)):
            raise HandsReplyLost(verb)
        return rows

    def prepare(self, h: str, task_id: str, nonce: str, spec: Mapping[str, str]) -> Mapping[str, object]:
        reply, _ = self._call("prepare", {"h": h, "task_id": task_id, "nonce": nonce, "spec": dict(spec)})
        report = reply.get("report")
        return report if isinstance(report, dict) else {}

    def put(self, h: str, name: str, sha256: str, total: int, offset: int, chunk: bytes, *,
            timeout: float) -> int:
        reply, _ = self._call("put", {"h": h, "name": name, "sha256": sha256, "total": total, "offset": offset,
                                      "length": len(chunk)}, stdin=chunk, timeout=timeout)
        return cast(int, reply.get("committed"))  # placement.upload checks its type

    def stage(self, h: str, source_task_id: str, source_nonce: str, sha256: str,
              data: bytes) -> Literal["staged", "unchanged"]:
        """Put one finished task's result into the running run's ``.inputs``. A repeat is safe. An older peer refuses
        the request as ``verb_unknown``. A coordinator on a peer waits for this call through the relay, so it ends
        well before the relay's own deadline and the caller gets this answer."""
        from lu_machinery.fleet_comms import peer_relay

        reply, _ = self._call("stage", {"h": h, "source_task_id": source_task_id, "source_nonce": source_nonce,
                                        "sha256": sha256, "length": len(data)}, stdin=data,
                              timeout=min(self.timeout_s, peer_relay.SSH_TIMEOUT_S / 2))
        status = reply.get("status")
        if set(reply) != {"ok", "status"} or status not in ("staged", "unchanged"):
            raise HandsReplyLost("stage")
        return cast(Literal["staged", "unchanged"], status)

    def start(self, h: str, n: int, launch_digest: str) -> str:
        reply, _ = self._call("start", {"h": h, "n": n, "launch_digest": launch_digest})
        return cast(str, reply.get("invocation_id"))  # PlacementRun.start checks it

    def check(self, h: str) -> CheckReply:
        reply, _ = self._call("check", {"h": h})
        launches: Any = reply.get("launches")
        if isinstance(launches, dict):
            launches = {_launch_key(key): _launch_state(value) for key, value in launches.items()}
        fence: Any = reply.get("fence")
        output = {}
        # Separate from the strict launch schema so older clients can ignore this evidence.
        samples = reply.get("output")
        if isinstance(samples, dict) and isinstance(launches, dict):
            for n in launches:
                row = samples.get(str(n))
                if (isinstance(row, list) and len(row) == 2 and isinstance(row[0], str)
                        and (row[1] is None or isinstance(row[1], str))):
                    output[n] = (row[0], row[1])
        shown = reply.get("conversations")
        # placement._check_reply_valid checks launch state
        return CheckReply(fence, launches, output,
                          frozenset(n for n in shown if type(n) is int) if isinstance(shown, list) else frozenset())

    def watch_shared(self, h: str, n: int, directory: Path) -> placement.LaunchWatch:
        return self.watch(h, n, directory=directory)

    def watch(self, h: str, n: int, *, directory: Path | None = None) -> placement.LaunchWatch:
        """Share a bounded stream when possible. Old peers keep their per-launch exit hint."""
        signal = placement.LaunchWatch(fresh_for_s=2 * FOLLOW_INTERVAL_S)
        started = time.monotonic()

        def listen() -> None:
            if directory is not None:
                try:
                    self._follow(directory, placement_base.unit_name(h, n), signal, started)
                    return
                except HandsRefused as exc:
                    if exc.code != "verb_unknown":
                        return
                except (HandsReplyLost, HandsUnreachable, OSError, ValueError, RecursionError):
                    if not signal.cancel.is_set():
                        signal.observation = None
                        signal.expired.set()  # retry on the next scheduled check, never spin on a lost peer
                    return
            try:
                reply, _ = self._call("watch", {"h": h, "n": n}, cancel=signal.cancel)
            except (HandsRefused, HandsReplyLost, HandsUnreachable, OSError):
                return  # includes verb_unknown from older peers
            if set(reply) == {"ok", "changed"} and type(reply["changed"]) is bool:
                if reply["changed"]:
                    signal.wake.set()
                else:
                    signal.expired.set()

        with contextlib.suppress(RuntimeError):  # no thread available: the scheduled check still runs
            threading.Thread(target=listen, name="placement-watch", daemon=True).start()
        return signal

    def _follow(self, directory: Path, unit: str, watch: placement.LaunchWatch, started: float) -> None:
        """One supervisor per peer streams hints. Others read its snapshots until the lock is free."""
        argv = self.argv(json.dumps({"v": PROTOCOL, "verb": "follow"}))
        key = hashlib.sha256(json.dumps(argv).encode()).hexdigest()
        name = f".follow-{key}"
        seen = started
        finished = False

        def observe(at: float, live: dict[str, tuple[str, str | None] | None]) -> None:
            nonlocal seen
            seen = at
            if unit in live:
                watch.observation = (at, live[unit])
            elif not watch.cancel.is_set():
                watch.observation = None
                watch.cancel.set()
                watch.wake.set()

        def publish(line: bytes) -> None:
            nonlocal finished
            if finished:
                raise HandsReplyLost("follow")
            frame = json_depth.loads(line.decode(), max_depth=_FOLLOW_DEPTH, object_pairs_hook=_unique_fields)
            if frame == {"ok": False, "code": "verb_unknown"}:
                raise HandsRefused("verb_unknown")
            if frame == {"ok": True} and frame["ok"] is True:
                finished = True
                return
            live = _live_units(frame)
            at = time.monotonic()
            # Publish a whole inode before waking readers. They can finish reading the old one.
            placement_base._write_json(directory / snapshot, {"at": at, "live": live}, root=directory)
            os.pwrite(fd, b".", 0)
            observe(at, live)

        snapshot = name + ".snapshot"
        with contextlib.ExitStack() as files:
            parent = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
            files.callback(os.close, parent)
            fd = safe_open_below(parent, name, os.O_CREAT | os.O_RDWR)
            files.callback(os.close, fd)
            with contextlib.ExitStack() as stack:
                updates = None
                while not watch.cancel.is_set():
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        pass
                    if updates is None:
                        updates = stack.enter_context(_updates(fd))
                        continue  # recheck ownership after subscribing
                    with contextlib.suppress(FileNotFoundError):
                        with os.fdopen(safe_open_below(parent, snapshot, os.O_RDONLY), "rb") as stream:
                            raw = stream.read(self.reply_max_bytes + 1)
                        if len(raw) > self.reply_max_bytes:
                            raise HandsReplyLost("follow")
                        row = json_depth.loads(raw.decode(), max_depth=_FOLLOW_DEPTH, object_pairs_hook=_unique_fields)
                        at = row.pop("at", None) if isinstance(row, dict) else None
                        if type(at) is float and seen < at <= time.monotonic():
                            observe(at, _live_units(row))
                    if not watch.cancel.is_set():
                        for event, _ in updates.select(FOLLOW_INTERVAL_S):
                            os.read(event.fd, 65536)
            while not watch.cancel.is_set():
                before, finished = seen, False
                code, out, _ = _run(argv, b"", self.timeout_s, self.reply_max_bytes, watch.cancel, on_line=publish)
                if watch.cancel.is_set():
                    return
                if code != 0 or seen == before or not finished or not out.endswith(b"\n"):
                    raise HandsReplyLost("follow")

    def stop(self, h: str, *, linger: bool = False) -> None:
        self._call("stop", {"h": h, "linger": linger})

    def stream_artifacts(self, h: str, n: int, selected: str, receive: Callable[[bytes], None], *, timeout: float) -> None:
        header, _ = self._call("artifacts", {"h": h, "n": n, "selected": selected}, timeout=timeout, on_data=receive)
        if header != {"ok": True}:
            raise HandsReplyLost("artifacts")

    def get(self, h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        _, data = self._call("get", {"h": h, "n": n, "name": name, "offset": offset, "limit": limit},
                             timeout=timeout, data_max=limit)
        return data

    def release(self, h: str, *, keep: bool = False) -> None:
        self._call("retain" if keep else "release", {"h": h})

    def list(self) -> Mapping[str, Inventory]:
        reply, _ = self._call("list")
        runs = reply.get("runs")
        if not isinstance(runs, dict):
            return cast("Mapping[str, Inventory]", runs)  # placement._inventory refuses a non-mapping
        return {h: _inventory_row(row) for h, row in runs.items()}


@contextlib.contextmanager
def _updates(fd: int) -> Iterator[selectors.BaseSelector]:
    """Wake on a snapshot write or the holder closing its descriptor. No per-worker polling loop."""
    libc = ctypes.CDLL(None, use_errno=True)
    events = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if events < 0:
        raise OSError(ctypes.get_errno(), "inotify_init1")
    try:
        # Watch the opened inode. IN_MODIFY | IN_CLOSE_WRITE, as in hygiene.tmp_sweep.
        if libc.inotify_add_watch(events, os.fsencode(f"/proc/self/fd/{fd}"), 0x02 | 0x08) < 0:
            raise OSError(ctypes.get_errno(), "inotify_add_watch")
        with selectors.DefaultSelector() as selector:
            selector.register(events, selectors.EVENT_READ)
            yield selector
    finally:
        os.close(events)


def _live_units(frame: object) -> dict[str, tuple[str, str | None] | None]:
    if not isinstance(frame, dict) or set(frame) != {"live"} or not isinstance(frame["live"], dict):
        raise HandsReplyLost("follow")
    live: dict[str, tuple[str, str | None] | None] = {}
    for unit, row in frame["live"].items():
        if not re.fullmatch(r"lu-hand-r[0-9a-f]{24}-[0-9]{1,4}", unit):
            raise HandsReplyLost("follow")
        if row is None:
            live[unit] = None
        elif (isinstance(row, list) and len(row) == 2 and output_time(row[0])
              and (row[1] is None or output_time(row[1]))):
            live[unit] = (row[0], row[1])
        else:
            raise HandsReplyLost("follow")
    return live


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse a reply that names one field twice: only the last value would be checked."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def _launch_key(key: str) -> int | str:
    """A launch number in canonical decimal; anything else stays a string, which placement refuses."""
    return int(key) if key.isdigit() and str(int(key)) == key else key


def _launch_state(value: object) -> Any:
    keys = {"loaded", "cgroup_present", "gate", "seal_present"}
    if not isinstance(value, dict) or set(value) != keys:
        return value
    return LaunchState(value["loaded"], value["cgroup_present"], value["gate"], value["seal_present"])


def _inventory_row(row: object) -> Any:
    keys = {"task_id", "nonce", "units", "run_dir", "fence"}
    if not isinstance(row, dict) or set(row) != keys:
        return row
    units = tuple(row["units"]) if isinstance(row["units"], list) else row["units"]
    return Inventory(row["task_id"], row["nonce"], units, row["run_dir"], row["fence"])


def _run(argv: list[str], stdin: bytes, timeout: float, limit: int,
         cancel: threading.Event | None = None, *,
         on_data: Callable[[bytes], None] | None = None,
         on_line: Callable[[bytes], None] | None = None) -> tuple[int | None, bytes, bool]:
    """Run SSH or Git with one deadline over writing, reading and exit. Return status (None on timeout
    or excessive output), stdout and the SSH authentication flag. Kill the group before reaping it."""
    deadline = time.monotonic() + timeout
    idle = deadline  # allow the full connection timeout before the first frame
    offset = 0
    try:
        proc = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={"LC_ALL": "C"}, start_new_session=True, close_fds=True)
    except OSError:
        raise HandsUnreachable("process could not start") from None  # nothing reached the server
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    out = bytearray()
    pending = memoryview(stdin)
    # stderr is scanned as it streams, however much comes before the marker (an sshd banner has no size limit):
    # only the marker's length less one byte is carried from one read to the next.
    authenticated, carry = False, b""

    def result(returncode: int | None) -> tuple[int | None, bytes, bool]:
        return returncode, bytes(out), authenticated

    try:
        with selectors.DefaultSelector() as selector:
            for stream in (proc.stdout, proc.stderr):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ)
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            else:
                proc.stdin.close()
            while selector.get_map():
                remaining = min(deadline, idle) - time.monotonic()
                if remaining <= 0 or (cancel is not None and cancel.is_set()):
                    return result(None)
                for key, _ in selector.select(remaining if cancel is None else min(remaining, 0.1)):
                    if key.fileobj is proc.stdin:
                        if proc.stdin.closed:
                            continue  # closed by the stdout end earlier in this same batch of events
                        try:
                            written = os.write(proc.stdin.fileno(), pending[:65536])
                        except BrokenPipeError:
                            written = len(pending)
                        pending = pending[written:]
                        if not pending:
                            selector.unregister(proc.stdin)
                            proc.stdin.close()
                        continue
                    stream = proc.stdout if key.fileobj is proc.stdout else proc.stderr
                    block = os.read(stream.fileno(), 65536)
                    if not block:
                        selector.unregister(stream)
                        if stream is proc.stdout and not proc.stdin.closed:
                            # The reply ended: whatever stdin still holds is never read.
                            selector.unregister(proc.stdin)
                            pending = pending[len(pending):]
                            proc.stdin.close()
                        continue
                    if stream is proc.stderr:
                        window = carry + block
                        authenticated = authenticated or _AUTHENTICATED in window
                        carry = window[-(len(_AUTHENTICATED) - 1):]
                        continue
                    if on_data is not None:
                        # Only this verb has a fixed success header. The receiver bounds each frame
                        # against the checked manifest as it arrives, even if SSH subsequently fails.
                        header = b'{"ok":true}\n'
                        if len(out) < len(header):
                            prefix = min(len(block), len(header) - len(out))
                            out += block[:prefix]
                            block = block[prefix:]
                        if out == header:
                            if block:
                                on_data(block)
                            continue
                    out += block
                    if len(out) > limit:
                        return result(None)
                    if on_line is not None:
                        while (end := out.find(b"\n", offset)) >= 0:
                            on_line(bytes(out[offset:end]))
                            offset = end + 1
                            idle = time.monotonic() + 2 * FOLLOW_INTERVAL_S
        try:
            return result(proc.wait(max(0.0, min(deadline, idle) - time.monotonic())))
        except subprocess.TimeoutExpired:
            return result(None)
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if not stream.closed:
                stream.close()

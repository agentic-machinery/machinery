"""Fleet Comms for a write worker placed on a peer server, which reaches the authority on main over SSH.

The authority store lives on main. A peer reaches it through one key whose ``authorized_keys`` line on main is
``restrict,from="<peer address>",command="<python> -I -m lu_machinery.fleet_comms.peer_relay --server <name>"``,
where ``<name>`` is the peer's placement name. sshd runs that command whatever the client asked for and passes the
client's text in ``SSH_ORIGINAL_COMMAND`` (sshd(8), "AUTHORIZED_KEYS FILE FORMAT"); no shell parses it.

That text is one bounded JSON request with a ``verb`` and a ``task``:

- ``publish``: ``channel``, ``recipients``, ``idempotency_key``, and optionally ``source``, ``kind``,
  ``conversation_id``, ``in_reply_to``, ``correlation_id``; the body comes on stdin;
- ``receive``: nothing more;
- ``ack``: ``delivery_id`` and ``fence_token``.

The task must be live (spawning or running) in main's task store, and placed on ``--server``. Every identity the
verb carries is that task id: the sender of a publish, and the recipient and worker id of a receive or ack. The
relay then runs the ordinary Fleet Comms command in this process, so the peer sees that command's output and
exit status unchanged. A refusal prints ``{"error": <code>, "content_included": false}`` and exits 3.

The peer half is :func:`forward`. The Fleet Comms CLI calls it for those three commands when
``LU_FLEET_COMMS_RELAY`` names the ssh host alias of main; the peer's ssh configuration holds the key and main's
pinned host key under that alias.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import Any, BinaryIO

from lu_machinery.common import json_depth

RELAY_ENV = "LU_FLEET_COMMS_RELAY"
REQUEST_MAX_BYTES = 4096
BODY_MAX_BYTES = 64 << 10
MAX_RECIPIENTS = 16
SSH_TIMEOUT_S = 120.0
EXIT_REFUSED = 3
_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_CHANNEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
# Names, keys and identifiers: never a leading dash, so none can read as an option.
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,199}")
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SERVER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")  # placement's server names
_OPTIONAL = ("source", "kind", "conversation_id", "in_reply_to", "correlation_id")
_FIELDS = {
    "publish": frozenset({"verb", "task", "channel", "recipients", "idempotency_key", *_OPTIONAL}),
    "receive": frozenset({"verb", "task"}),
    "ack": frozenset({"verb", "task", "delivery_id", "fence_token"}),
}


class Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _token(value: object, pattern: re.Pattern[str] = _TOKEN) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value) or ".." in value:
        raise Refused("relay_request_invalid")
    return value


def parse_request(raw: str | None) -> dict[str, Any]:
    """The one request ``SSH_ORIGINAL_COMMAND`` carries, checked against its verb's fields."""
    if raw is None or len(raw.encode("utf-8", "surrogatepass")) > REQUEST_MAX_BYTES:
        raise Refused("relay_request_invalid")
    try:
        request = json_depth.loads(raw, max_depth=8)
    except (ValueError, RecursionError):
        raise Refused("relay_request_invalid") from None
    if not isinstance(request, dict) or request.get("verb") not in _FIELDS:
        raise Refused("relay_request_invalid")
    verb = request["verb"]
    if not set(request) <= _FIELDS[verb] or not {"verb", "task"} <= set(request):
        raise Refused("relay_request_invalid")
    _token(request["task"], _TASK)
    if verb == "publish":
        _token(request.get("channel"), _CHANNEL)
        _token(request.get("idempotency_key"))
        recipients = request.get("recipients")
        if not isinstance(recipients, list) or not 0 < len(recipients) <= MAX_RECIPIENTS:
            raise Refused("relay_request_invalid")
        for value in (*recipients, *(request[name] for name in _OPTIONAL if name in request)):
            _token(value)
    elif verb == "ack":
        _token(request.get("delivery_id"))
        fence = request.get("fence_token")
        if type(fence) is not int or not 0 < fence < 2**53:
            raise Refused("relay_request_invalid")
    return request


def _placed_live_task(task: str, server: str) -> None:
    """Refuse unless ``task`` is live in main's task store and placed on ``server``."""
    from lu_machinery.dispatcher import store

    try:
        record = store.read(task, missing_ok=True)
    except (OSError, ValueError):
        raise Refused("relay_task_unreadable") from None
    placement = record.get("placement") if isinstance(record, dict) else None
    if (not isinstance(record, dict) or record.get("status") not in store.ACTIVE
            or not isinstance(placement, dict) or placement.get("server") != server):
        raise Refused("relay_task_not_placed_here")


def _command(request: Mapping[str, Any]) -> list[str]:
    """The Fleet Comms command line for a checked request; every identity is the task id."""
    task = request["task"]
    if request["verb"] == "receive":
        return ["deliveries", "receive", f"--recipient={task}", f"--worker-id={task}"]
    if request["verb"] == "ack":
        return ["deliveries", "ack", request["delivery_id"], f"--worker-id={task}",
                f"--fence-token={request['fence_token']}"]
    argv = ["channel", "publish", request["channel"], "-", f"--sender={task}",
            f"--idempotency-key={request['idempotency_key']}"]
    argv += [f"--recipient={name}" for name in request["recipients"]]
    argv += [f"--{name.replace('_', '-')}={request[name]}" for name in _OPTIONAL if name in request]
    return argv


def _read_body(stdin: BinaryIO) -> str:
    data = stdin.read(BODY_MAX_BYTES + 1)
    if len(data) > BODY_MAX_BYTES:
        raise Refused("relay_body_too_large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("relay_body_invalid") from None


def serve(server: str, raw: str | None, stdin: BinaryIO) -> int:
    """Main's half: check one request and run its Fleet Comms command for the placed task."""
    from lu_machinery.fleet_comms import cli

    try:
        request = parse_request(raw)
        _placed_live_task(request["task"], server)
        body = _read_body(stdin) if request["verb"] == "publish" else ""
    except Refused as exc:
        sys.stdout.write(json.dumps({"error": exc.code, "content_included": False}) + "\n")
        return EXIT_REFUSED
    os.environ.pop(RELAY_ENV, None)  # this process is the authority's side: it never forwards again
    sys.stdin = io.StringIO(body)
    try:
        return cli.main(_command(request))
    except SystemExit as exc:  # an argument the CLI's own parser refused
        return exc.code if isinstance(exc.code, int) else EXIT_REFUSED


def forward(alias: str, request: Mapping[str, Any], body: str | None = None) -> int:
    """The peer's half: send one request to main's relay over ``ssh <alias>`` and pass its reply through."""
    if not _ALIAS.fullmatch(alias):
        sys.stderr.write(f"{RELAY_ENV} must name an ssh host alias\n")
        return EXIT_REFUSED
    text = json.dumps(dict(request), separators=(",", ":"), sort_keys=True)
    # One argument after "--": ssh sends it as the session's command, which main's forced command receives as
    # SSH_ORIGINAL_COMMAND; "-n" keeps a reply-only verb from reading the caller's stdin.
    argv = ["ssh", "-T", "-o", "BatchMode=yes", *(() if body is not None else ("-n",)), "--", alias, text]
    try:
        done = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            argv, input=body.encode("utf-8") if body is not None else None, capture_output=True,
            timeout=SSH_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stdout.write(json.dumps({"error": "relay_unreachable", "reason": type(exc).__name__,
                                     "content_included": False}) + "\n")
        return EXIT_REFUSED
    sys.stdout.write(done.stdout.decode("utf-8", "replace"))
    sys.stderr.write(done.stderr.decode("utf-8", "replace"))
    if done.returncode == 255:  # ssh's own failure: connection, authentication or host key
        if not done.stdout:
            sys.stdout.write(json.dumps({"error": "relay_unreachable", "content_included": False}) + "\n")
        return EXIT_REFUSED
    return done.returncode


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="peer_relay", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--server", required=True, help="The peer's placement name, e.g. review-peer")
    args = parser.parse_args(argv)
    if not _SERVER.fullmatch(args.server) or args.server == "main":
        parser.error("--server must name a peer placement server")
    return serve(args.server, os.environ.get("SSH_ORIGINAL_COMMAND"), sys.stdin.buffer)


if __name__ == "__main__":
    raise SystemExit(main())

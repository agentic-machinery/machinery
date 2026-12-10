"""Fleet Comms for a write worker placed on a peer server, which reaches the authority on main over SSH.

The authority store and the task store live on main. A peer reaches them through one key whose ``authorized_keys``
line on main is
``restrict,from="<peer address>",command="<python> -I -m lu_machinery.fleet_comms.peer_relay --server <name>"``,
where ``<name>`` is the peer's placement name. sshd runs that command whatever the client asked for and passes the
client's text in ``SSH_ORIGINAL_COMMAND`` (sshd(8), "AUTHORIZED_KEYS FILE FORMAT"); no shell parses it.

That text is one bounded JSON request with a ``verb`` and a ``task``:

- ``publish``: ``channel``, ``recipients``, ``idempotency_key``, and optionally ``source``, ``kind``
  (``message`` only), ``conversation_id``, ``in_reply_to``, ``correlation_id``; the body comes on stdin. Each
  recipient is ``claude-cto`` or the task's own dispatcher;
- ``receive``: nothing more;
- ``ack``: ``delivery_id`` and ``fence_token``, for a delivery addressed to the task;
- ``scope``: nothing more; the reply is the task's owned paths, grants, pinned worktree commits and author
  provenance (repository, agent, model), and the provenance of the tasks named on the commits its branch held at
  dispatch, which the peer's pre-push owned-path check (``ownership._load_record``) and its review tooling's
  commit attribution read.

A publish body is read first, within a deadline. Then, under the task's state lock (the lock settlement takes
before it closes the run), the task must be live (spawning or running, not settling) in main's task store and
placed on ``--server``, and the request runs while the lock is held: no relayed operation lands after settlement
begins. Its reply is sent after the lock is released. Every identity the verb carries is that task id: the sender of a publish, and the recipient and worker id
of a receive or ack. ``publish``, ``receive`` and ``ack`` run the ordinary Fleet Comms command in this process, so
the peer sees that command's output and exit status unchanged. A refusal prints
``{"error": <code>, "content_included": false}`` and exits 3.

The peer half is :func:`forward` (and :func:`task_scope`). The Fleet Comms CLI calls it for ``channel publish``,
``deliveries receive`` and ``deliveries ack`` when ``LU_FLEET_COMMS_RELAY`` names the ssh host alias of main; the
peer's ssh configuration holds the key and main's pinned host key under that alias.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import select
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from typing import Any, BinaryIO

from lu_machinery.common import json_depth

RELAY_ENV = "LU_FLEET_COMMS_RELAY"
REQUEST_MAX_BYTES = 4096
BODY_MAX_BYTES = 64 << 10
BODY_READ_TIMEOUT_S = 60.0
REPLY_MAX_BYTES = 1 << 20
MAX_RECIPIENTS = 16
SSH_TIMEOUT_S = 120.0
EXIT_REFUSED = 3
CTO_RECIPIENT = "claude-cto"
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
    "scope": frozenset({"verb", "task"}),
}
# What commit attribution (``record_cf_verdict._attribute_trailer``) reads from an author task's record.
PROVENANCE_FIELDS = ("task_id", "repository", "agent", "model", "resolved_model", "resolved_model_known")
# What the owned-path check (``ownership._task_record``, ``ownership._pushed_paths``) reads from the task's record,
# its provenance, and ``prior_authors``: the provenance of every task an X-Agent trailer names on the commits the
# task's branch already held at dispatch (its start head, not the base branch's advertised tip).
SCOPE_FIELDS = (*PROVENANCE_FIELDS, "run_nonce", "mode", "owned_paths", "owned_path_grants", "worktree_base_sha",
                "worktree_start_sha", "worktree_base_ref", "worktree_remote_url", "prior_authors")
_GRANT_FIELDS = ("grant_id", "task_id", "run_nonce", "owned_paths")  # what ``ownership.effective_scope`` reads
MAX_PRIOR_AUTHORS = 64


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
    verb = request.get("verb") if isinstance(request, dict) else None
    if not isinstance(verb, str) or verb not in _FIELDS:
        raise Refused("relay_request_invalid")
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
        if request.get("kind", "message") != "message":  # supervisory kinds stay with supervisors
            raise Refused("relay_request_invalid")
    elif verb == "ack":
        _token(request.get("delivery_id"))
        fence = request.get("fence_token")
        if type(fence) is not int or not 0 < fence < 2**53:
            raise Refused("relay_request_invalid")
    return dict(request)


def _placed_record(task: str, server: str) -> dict[str, Any]:
    """``task``'s record when it is live, not settling and placed on ``server``; else a refusal."""
    from lu_machinery.dispatcher import store

    try:
        record = store.read(task, missing_ok=True)
    except (OSError, ValueError):
        raise Refused("relay_task_unreadable") from None
    placement = record.get("placement") if isinstance(record, dict) else None
    if (not isinstance(record, dict) or record.get("status") not in store.ACTIVE or record.get("settling_at")
            or not isinstance(placement, dict) or placement.get("server") != server):
        raise Refused("relay_task_not_placed_here")
    return record


def _dispatcher(record: Mapping[str, Any]) -> str | None:
    """The task's own dispatcher, as its final delivery names it (``write_boundary._final_delivery``)."""
    value = record.get("parent_task_id", record.get("initiator"))
    return value if isinstance(value, str) and _TASK.fullmatch(value) and value != record.get("task_id") else None


def _authorize(request: Mapping[str, Any], record: Mapping[str, Any]) -> None:
    """Refuse a publish to anyone but the CTO or the task's dispatcher, and an ack of another recipient's delivery."""
    task = request["task"]
    if request["verb"] == "publish":
        allowed = {CTO_RECIPIENT, *filter(None, (_dispatcher(record),))}
        if not set(request["recipients"]) <= allowed:
            raise Refused("relay_recipient_refused")
    elif request["verb"] == "ack":
        from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

        try:
            with AuthorityService() as service:
                recipient = service.get_delivery(request["delivery_id"]).recipient
        except AuthorityServiceError:
            recipient = None
        if recipient != task:  # unknown and foreign deliveries answer alike: nothing about others leaks
            raise Refused("relay_delivery_not_owned")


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


def _prior_authors(record: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Main's provenance for the tasks the X-Agent trailers name on the commits the task's branch held at dispatch.

    Only a task dispatched on an existing branch (``publish_branch``, ``--branch``) has such commits: the ones its
    start head reaches and the base branch's tip does not. That tip is the one the remote advertises now, never
    a local tracking ref that may lag the remote; its commit is fetched into the task's own worktree on main when
    absent. Only those task ids, and only records of the task's own repository, are served: no other record is
    reachable through the relay. Anything unreadable yields no entry, so attribution of that commit stays
    unresolved and review fails closed.
    """
    from pathlib import Path

    from lu_machinery.dispatcher import git, store

    start, tree, remote, base = (record.get(name) for name in (
        "worktree_start_sha", "worktree_path", "worktree_remote_url", "worktree_base_ref"))
    if not (record.get("publish_branch") and isinstance(start, str) and isinstance(tree, str)
            and isinstance(remote, str) and isinstance(base, str) and start and tree and remote):
        return {}
    try:
        ref = "refs/heads/" + git.verifiable_origin_base(base).removeprefix("origin/")
        run = partial(git._verification_git, Path(tree), timeout=git.VERIFICATION_FETCH_TIMEOUT)
        run("check-ref-format", ref)
        advertised = [line.split() for line in run("ls-remote", "--", remote, ref, credential_remote=remote)
                      .splitlines()]
        tips = [sha for sha, name in advertised if name == ref]
        if len(tips) != 1 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tips[0]):
            return {}
        try:
            run("cat-file", "-e", f"{tips[0]}^{{commit}}")
        except subprocess.CalledProcessError:
            run("fetch", "--no-tags", "--no-write-fetch-head", "--", remote, tips[0], credential_remote=remote)
        log = run("log", "--format=%(trailers:key=X-Agent,valueonly,separator=%x1f)%x1e", "--end-of-options",
                  start, f"^{tips[0]}", strip=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    names = {value.strip().partition("/")[2] for entry in log.split("\x1e") for value in entry.split("\x1f")}
    authors: dict[str, dict[str, Any]] = {}
    for name in sorted(names - {"", record.get("task_id")})[:MAX_PRIOR_AUTHORS]:
        if not _TASK.fullmatch(name) or ".." in name:
            continue
        try:
            author = store.read(name, missing_ok=True)
        except (OSError, ValueError):
            continue
        if isinstance(author, dict) and author.get("task_id") == name and author.get("repository") == record.get(
                "repository"):
            authors[name] = {field: author.get(field) for field in PROVENANCE_FIELDS}
    return authors


def _scope(record: Mapping[str, Any], prior_authors: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The ``scope`` reply: the fields the peer's hook and attribution read, grants cut to what the hook uses."""
    scope = {name: record.get(name) for name in SCOPE_FIELDS}
    grants = record.get("owned_path_grants", [])  # a fresh task has none until a coordinator grants a path
    scope["owned_path_grants"] = ([{field: grant.get(field) for field in _GRANT_FIELDS} if isinstance(grant, dict)
                                   else grant for grant in grants] if isinstance(grants, list) else grants)
    scope["prior_authors"] = prior_authors
    return scope


def _read_body(stdin: BinaryIO, timeout: float = BODY_READ_TIMEOUT_S) -> str:
    """At most ``BODY_MAX_BYTES`` of UTF-8 from ``stdin``, which must reach end of file within ``timeout``."""
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, io.UnsupportedOperation):
        data = stdin.read(BODY_MAX_BYTES + 1)
    else:
        deadline, chunks, size = time.monotonic() + timeout, [], 0
        while size <= BODY_MAX_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise Refused("relay_body_timeout")
            chunk = os.read(fd, BODY_MAX_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        data = b"".join(chunks)
    if len(data) > BODY_MAX_BYTES:
        raise Refused("relay_body_too_large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("relay_body_invalid") from None


def _refusal(code: str) -> int:
    sys.stdout.write(json.dumps({"error": code, "content_included": False}) + "\n")
    return EXIT_REFUSED


def serve(server: str, raw: str | None, stdin: BinaryIO) -> int:
    """Main's half: check one request and run it for the placed task, fenced against the task's settlement."""
    from lu_machinery.dispatcher import store
    from lu_machinery.fleet_comms import cli

    try:
        request = parse_request(raw)
        body = _read_body(stdin) if request["verb"] == "publish" else ""
        unlocked = _placed_record(request["task"], server)  # an unknown task never creates a lock file
    except Refused as exc:
        return _refusal(exc.code)
    # Network reads stay outside the lock settlement waits on; the fields they use never change after dispatch.
    prior = _prior_authors(unlocked) if request["verb"] == "scope" else {}
    os.environ.pop(RELAY_ENV, None)  # this process is the authority's side: it never forwards again
    # The reply is collected under the lock and sent after it is released: a peer that stops reading must not
    # hold the lock settlement waits on.
    out, err = io.StringIO(), io.StringIO()
    with store.task_state_lock(store.record_path(request["task"])), redirect_stdout(out), redirect_stderr(err):
        try:
            record = _placed_record(request["task"], server)
            _authorize(request, record)
        except Refused as exc:
            code = _refusal(exc.code)
        else:
            if request["verb"] == "scope":
                sys.stdout.write(json.dumps({"scope": _scope(record, prior), "content_included": False}) + "\n")
                code = 0
            else:
                sys.stdin = io.StringIO(body)
                try:
                    code = cli.main(_command(request))
                except SystemExit as exc:  # an argument the CLI's own parser refused
                    code = exc.code if isinstance(exc.code, int) else EXIT_REFUSED
    sys.stdout.write(out.getvalue())
    sys.stderr.write(err.getvalue())
    return code


def _ssh(alias: str, request: Mapping[str, Any], body: str | None) -> subprocess.CompletedProcess[bytes]:
    """One request to main's relay over ``ssh <alias>``; raises ``OSError`` or ``TimeoutExpired``."""
    if not _ALIAS.fullmatch(alias):
        raise ValueError(f"{RELAY_ENV} must name an ssh host alias")
    text = json.dumps(dict(request), separators=(",", ":"), sort_keys=True)
    # One argument after "--": ssh sends it as the session's command, which main's forced command receives as
    # SSH_ORIGINAL_COMMAND; "-n" keeps a reply-only verb from reading the caller's stdin.
    argv = ["ssh", "-T", "-o", "BatchMode=yes", *(() if body is not None else ("-n",)), "--", alias, text]
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        argv, input=body.encode("utf-8") if body is not None else None, capture_output=True,
        timeout=SSH_TIMEOUT_S, check=False)


def forward(alias: str, request: Mapping[str, Any], body: str | None = None) -> int:
    """The peer's half: send one request to main's relay and pass its reply and exit status through."""
    try:
        done = _ssh(alias, request, body)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return EXIT_REFUSED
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


def task_scope(alias: str, task: str) -> dict[str, Any]:
    """The peer's half of ``scope``: main's ownership fields for ``task``. Any failure is a ``ValueError``."""
    try:
        done = _ssh(alias, {"verb": "scope", "task": task}, None)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"relay_unreachable: {type(exc).__name__}") from None
    if done.returncode != 0 or len(done.stdout) > REPLY_MAX_BYTES:
        raise ValueError("relay_scope_refused")
    reply = json_depth.loads(done.stdout, max_depth=16)
    scope = reply.get("scope") if isinstance(reply, dict) else None
    if not isinstance(scope, dict) or set(scope) != set(SCOPE_FIELDS) or scope.get("task_id") != task:
        raise ValueError("relay_scope_invalid")
    prior = scope["prior_authors"]
    if not isinstance(prior, dict) or any(
            not isinstance(author, dict) or set(author) != set(PROVENANCE_FIELDS) or author.get("task_id") != name
            for name, author in prior.items()):
        raise ValueError("relay_scope_invalid")
    return dict(scope)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="peer_relay", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--server", required=True, help="The peer's placement name, e.g. review-peer")
    args = parser.parse_args(argv)
    if not _SERVER.fullmatch(args.server) or args.server == "main":
        parser.error("--server must name a peer placement server")
    return serve(args.server, os.environ.get("SSH_ORIGINAL_COMMAND"), sys.stdin.buffer)


if __name__ == "__main__":
    raise SystemExit(main())

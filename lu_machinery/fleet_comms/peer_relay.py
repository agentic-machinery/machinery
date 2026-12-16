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
- ``scope``: nothing more; the reply is the task's owned paths, grants, pinned worktree commits and its own
  author provenance (repository, agent, model), which the peer's pre-push owned-path check
  (``ownership._load_record``) and its review tooling's commit attribution read. No other task's record is
  served.
- ``review-*``: a live placed writer's own exact-head PR review. Main binds the selectors to the writer
  and GitHub, applies its normal review tooling and keeps a receipt in the writer's artifacts.

A publish body is read first, within a deadline. Then, under the task's state lock (the lock settlement takes
before it closes the run), the task must be live (spawning or running, not settling) in main's task store and
placed on ``--server``, and the request runs while the lock is held: no relayed operation lands after settlement
begins. Its reply is sent after the lock is released. Every identity the verb carries is that task id: the sender of a publish, and the recipient and worker id
of a receive or ack. ``publish``, ``receive`` and ``ack`` run the ordinary Fleet Comms command in this process, so
the peer sees that command's output and exit status unchanged. A refusal prints
``{"error": <code>, "content_included": false}`` and exits 3.

The peer half is :func:`forward` (and :func:`task_scope`). The Fleet Comms CLI calls it for ``channel publish``,
``deliveries receive`` and ``deliveries ack`` when ``LU_FLEET_COMMS_RELAY`` names the ssh host alias of main; the
peer's per-user ssh configuration (``LU_FLEET_COMMS_SSH_CONFIG``, else ``<pw_dir>/.ssh/config``, passed via ``-F``
so system-wide ``/etc/ssh/ssh_config`` is ignored inside user namespaces) holds the key and main's pinned host key
under that alias.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import pwd
import re
import select
import shlex
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, BinaryIO

from lu_machinery.common import json_depth

RELAY_ENV = "LU_FLEET_COMMS_RELAY"
SSH_CONFIG_ENV = "LU_FLEET_COMMS_SSH_CONFIG"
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
_NONCE = re.compile(r"[0-9a-f]{32}")
_HEAD = re.compile(r"[0-9a-f]{40}")
_REVIEW_TARGET = frozenset({"repo", "pr", "branch", "head"})
_REVIEW_POLICY = frozenset({"profile", "risk", "author_model", "owned_path", "subject_seat", "subject_family"})
_ACCOUNT_FLAGS = ("claude_account", "codex_account", "agy_account")
_REVIEW_FIELDS = {
    "review-resolve": _REVIEW_TARGET | _REVIEW_POLICY | {"domain", "claude_account", "required_capability"},
    "review-dispatch": _REVIEW_TARGET | _REVIEW_POLICY | {
        "agent", "model", "effort", "review_task", "dry_run", "hard_timeout", "silence_timeout", *_ACCOUNT_FLAGS,
    },
    "review-budget": _REVIEW_TARGET,
    "review-wait": frozenset({"review_task", "review_nonce", "timeout"}),
    "review-record": frozenset({"review_task", "pr"}),
    "review-finding": frozenset({"review_task", "pr", "finding", "label"}),
}
_FIELDS = {
    "publish": frozenset({"verb", "task", "channel", "recipients", "idempotency_key", *_OPTIONAL}),
    "receive": frozenset({"verb", "task"}),
    "ack": frozenset({"verb", "task", "delivery_id", "fence_token"}),
    "scope": frozenset({"verb", "task"}),
    **{verb: fields | {"verb", "task", "nonce"} for verb, fields in _REVIEW_FIELDS.items()},
}
# What commit attribution (``record_cf_verdict._attribute_trailer``) reads from an author task's record.
PROVENANCE_FIELDS = ("task_id", "repository", "agent", "model", "resolved_model", "resolved_model_known")
# What the owned-path check (``ownership._task_record``, ``ownership._pushed_paths``) reads from the task's record,
# and its provenance.
SCOPE_FIELDS = (*PROVENANCE_FIELDS, "run_nonce", "mode", "owned_paths", "owned_path_grants", "worktree_base_sha",
                "worktree_start_sha", "worktree_base_ref", "worktree_remote_url")
_GRANT_FIELDS = ("grant_id", "task_id", "run_nonce", "owned_paths")  # what ``ownership.effective_scope`` reads


class Refused(Exception):
    def __init__(self, code: str, **details: Any) -> None:
        super().__init__(code)
        self.code = code
        self.details = {key: value for key, value in details.items() if value is not None}


class _ConfigRefused(ValueError):
    """Peer-side SSH configuration refusal with a typed code for structured JSON and ValueError callers."""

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
    elif verb in _REVIEW_FIELDS:
        _validate_review_fields(request)
    return dict(request)


def _validate_review_fields(request: Mapping[str, Any]) -> None:
    verb = request["verb"]
    _token(request.get("nonce"), _NONCE)
    if "head" in _REVIEW_FIELDS[verb]:
        _token(request.get("head"), _HEAD)
    if "pr" in request and (type(request["pr"]) is not int or not 0 < request["pr"] < 2**31):
        raise Refused("relay_request_invalid")
    if verb == "review-dispatch":
        for key in ("repo", "branch", "pr", "agent", "model", "effort", "profile", "risk"):
            if key not in request:
                raise Refused("relay_request_invalid")
    if verb in {"review-wait", "review-record", "review-finding"}:
        _token(request.get("review_task"), _TASK)
    if verb == "review-wait":
        _token(request.get("review_nonce"), _NONCE)
    if verb == "review-finding":
        _token(request.get("label"))
    for key in ("agent", "model", "effort", "review_task", "finding", "label", "author_model", *_ACCOUNT_FLAGS):
        if key in request:
            _token(request[key])
    for key in ("repo", "branch"):
        if key in request:
            value = request[key]
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}", value):
                raise Refused("relay_request_invalid")
    for key, values in (
        ("profile", ("code", "infra")), ("domain", ("code", "infra")),
        ("risk", ("low", "medium", "high", "critical")),
    ):
        if key in request and request[key] not in values:
            raise Refused("relay_review_policy_unsupported")
    for key in ("owned_path", "subject_seat", "subject_family"):
        if key in request:
            items = request[key]
            if (not isinstance(items, list) or not all(isinstance(item, str) and item.isprintable()
                                                      and 0 < len(item) <= 256 for item in items)):
                raise Refused("relay_request_invalid")
    if "required_capability" in request:
        capabilities = request["required_capability"]
        if not isinstance(capabilities, list):
            raise Refused("relay_request_invalid")
        for item in capabilities:
            _token(item)
    if "dry_run" in request and type(request["dry_run"]) is not bool:
        raise Refused("relay_request_invalid")
    for key in ("timeout", "silence_timeout"):
        if key in request and (type(request[key]) is not int or not 0 <= request[key] <= 86_400):
            raise Refused("relay_request_invalid")
    if "hard_timeout" in request and (type(request["hard_timeout"]) not in (int, float)
                                      or not 0 < request["hard_timeout"] <= 86_400):
        raise Refused("relay_request_invalid")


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


def _scope(record: Mapping[str, Any]) -> dict[str, Any]:
    """The ``scope`` reply: the fields the peer's hook and attribution read, grants cut to what the hook uses."""
    scope = {name: record.get(name) for name in SCOPE_FIELDS}
    grants = record.get("owned_path_grants", [])  # a fresh task has none until a coordinator grants a path
    scope["owned_path_grants"] = ([{field: grant.get(field) for field in _GRANT_FIELDS} if isinstance(grant, dict)
                                   else grant for grant in grants] if isinstance(grants, list) else grants)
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


def _refusal(code: str, **details: Any) -> int:
    payload: dict[str, Any] = {"error": code, "content_included": False}
    payload.update({key: value for key, value in details.items() if value is not None})
    sys.stdout.write(json.dumps(payload) + "\n")
    return EXIT_REFUSED


def _review_child(request: Mapping[str, Any], parent: Mapping[str, Any], branch: str) -> dict[str, Any]:
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration.fleet_repos import same_repository

    try:
        child = store.read(request["review_task"], request.get("review_nonce"))
    except (OSError, ValueError):
        child = None
    if (child is None or child.get("schema_version") != 2 or child.get("mode") != "read-only"
            or child.get("require_review_verdict") is not True
            or child.get("review_mode", "cross_family") != "cross_family"
            or child.get("task_id") != request["review_task"]
            or child.get("parent_task_id") != parent["task_id"]
            or child.get("parent_run_nonce") != parent["run_nonce"]
            or not same_repository(child.get("repository"), parent.get("repository"))
            or child.get("review_branch") != branch):
        raise Refused("relay_review_child_not_owned")
    return child


def _review_receipt(record: Mapping[str, Any], verb: str, pr: int, head: str, **evidence: Any) -> None:
    """Persist the authorized request before running it, including a request the forge later refuses."""
    from lu_machinery.common.safe_open import safe_open_below
    from lu_machinery.dispatcher import store

    path = store.record_path(record["task_id"])
    row = {"at": store.now(), "task": record["task_id"], "nonce": record["run_nonce"], "verb": verb, "pr": pr, "head": head,
           **evidence}
    try:
        with store._record_artifact_directory(path, create=True) as directory:
            fd = safe_open_below(directory, "peer-review.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(row) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory)
    except OSError:
        raise Refused("relay_review_receipt_unavailable") from None


def _review_operation(request: dict[str, Any], record: dict[str, Any], body: str, *,
                      local_brief: tuple[str, str] | None = None) -> int:
    from lu_machinery.dispatcher import store, worker
    from lu_machinery.orchestration import pr_ownership
    from lu_machinery.orchestration.fleet_repos import (
        FleetRepoError,
        ascii_repo_slug,
        resolve_active_fleet_repo,
        same_repository,
    )
    from lu_machinery.review import record_cf_verdict as recorder

    verb = request["verb"]
    repo = record.get("repo")
    repository = ascii_repo_slug(record.get("repository"), strip=False)
    branch = record.get("publish_branch") or record.get("worktree_branch")
    if (record.get("mode") != "workspace-write" or request["nonce"] != record.get("run_nonce")
            or request["task"] != record.get("task_id")):
        raise Refused("relay_review_parent_mismatch")
    if not repository or not isinstance(repo, str) or not repo or not isinstance(branch, str) or not branch:
        raise Refused("relay_review_parent_unbound")
    child = None
    if verb in {"review-wait", "review-record", "review-finding"}:
        child = _review_child(request, record, branch)
    number, head = (child.get("pr"), child.get("pinned_head")) if child else (request.get("pr"), request["head"])
    if number is None and child is None and verb == "review-resolve":
        try:
            number = recorder._pr(repository, branch, None)["number"]
        except (OSError, ValueError, KeyError, recorder.RecordError):
            raise Refused("relay_review_pr_unavailable") from None
    if type(number) is not int or number <= 0 or request.get("pr", number) != number:
        raise Refused("relay_review_pr_mismatch")
    if record.get("pr") is not None and record["pr"] != number:
        raise Refused("relay_review_pr_mismatch")
    if not isinstance(head, str) or not _HEAD.fullmatch(head):
        raise Refused("relay_review_head_unavailable")
    _review_receipt(record, verb, number, head)
    if "repo" in request and request["repo"] != repo and not same_repository(request["repo"], repository):
        raise Refused("relay_review_cross_repository")
    if request.get("branch", branch) != branch:
        raise Refused("relay_review_branch_mismatch")
    try:
        active = resolve_active_fleet_repo(repo).active_github
    except (OSError, FleetRepoError):
        raise Refused("relay_review_repository_unavailable") from None
    if not same_repository(active, repository):
        raise Refused("relay_review_cross_repository")
    # A reply is authorized against the forge head after the wait, so a
    # worker finishing during a push cannot expose a stale result.
    if child is not None and verb == "review-wait" and child["status"] in store.ACTIVE and request.get("timeout"):
        child, _ = worker.wait(child["task_id"], child["run_nonce"], min(request["timeout"], 15))
    try:
        pr = pr_ownership._gh_pr(repository, number, fields="number,state,headRefOid,headRefName,isCrossRepository")
    except (OSError, subprocess.SubprocessError, pr_ownership.OwnershipError):
        raise Refused("relay_review_pr_unavailable") from None
    if pr.get("number") != number:
        raise Refused("relay_review_pr_mismatch")
    if pr.get("isCrossRepository") is not False:
        raise Refused("relay_review_cross_repository")
    if pr.get("state") != "OPEN":
        raise Refused("relay_review_pr_not_open")
    if pr.get("headRefName") != branch:
        raise Refused("relay_review_branch_mismatch")
    # A finding labels the child's published rejection on its reviewed head.
    # The recorder verifies that prior publication when the PR advances.
    if verb != "review-finding" and pr.get("headRefOid") != head:
        raise Refused("relay_review_head_moved")

    if local_brief is None and verb != "review-wait":
        from lu_machinery import host_context
        from lu_machinery.common.repo_root import configure_native_hook_roots

        # SSH can read task state without a shell's product and sibling checkout settings.
        # Only the authority's binding supplies those roots, after verifying the task and PR.
        if host_context.CONTEXT_ENV in os.environ or os.path.lexists(host_context.DEFAULT_PATH):
            try:
                configure_native_hook_roots(Path.cwd())
            except (OSError, ValueError):
                raise Refused("relay_review_host_context_unavailable") from None

    if verb == "review-wait":
        if child is None:
            raise Refused("relay_review_child_not_owned")
        return _review_reply(child)

    from lu_machinery.dispatcher import git

    root, _ = git.resolve_repo(repo)
    with chdir(root):
        if verb == "review-resolve":
            from lu_machinery.review import closeout_cli

            model = _review_author(request, record)
            try:
                code, result = closeout_cli.resolve_placed_pr(repo, repository, number, head, model, request)
            except closeout_cli.CloseoutStateError:
                raise Refused("relay_review_resolution_unavailable") from None
            print(json.dumps(result))
            return code
        if verb == "review-dispatch":
            if local_brief is not None:
                name, digest = local_brief
                data = review_brief_bytes(record["task_id"], name)
                if hashlib.sha256(data).hexdigest() != digest:
                    raise Refused("relay_review_brief_changed")
                try:
                    body = data.decode("utf-8")
                except UnicodeDecodeError:
                    raise Refused("relay_review_brief_invalid") from None
                _resolve_local_dispatch(request, record, repo, repository, number, head, digest)
            return _dispatch_review(request, record, body, repo, number, head, branch)
        if verb == "review-budget":
            return recorder.budget_check_main(["--repository", repository, "--pr", str(number)], head=head)
        if child is None:
            raise Refused("relay_review_child_not_owned")
        args = [f"--task-id={child['task_id']}", f"--pr={number}"]
        if verb == "review-finding":
            args = ["finding-outcome", *args, f"--label={request['label']}"]
            if "finding" in request:
                args.append(f"--finding={request['finding']}")
            if body:
                args.append(f"--evidence={body}")
            return int(recorder.main(args))
        if child.get("status") != "done" or not _has_sealed_digest(child):
            raise Refused("relay_review_reply_unsealed")
        return int(recorder.main([*args, "--review-mode=cross_family"]))


def _review_author(request: Mapping[str, Any], record: Mapping[str, Any]) -> str:
    model = record.get("model")
    if not isinstance(model, str) or not model or request.get("author_model", model) != model:
        raise Refused("relay_review_author_mismatch")
    return model


def review_brief_bytes(task: str, name: str) -> bytes:
    """Return the bounded snapshot of one regular file directly in this task's artifacts."""
    from lu_machinery.common.safe_open import safe_open_below
    from lu_machinery.dispatcher import store

    _token(name)
    try:
        with store._record_artifact_directory(store.record_path(task), create=False) as directory:
            fd = safe_open_below(directory, name, os.O_RDONLY)
            with os.fdopen(fd, "rb") as stream:
                if os.fstat(stream.fileno()).st_nlink != 1:
                    raise Refused("relay_review_brief_unavailable")
                data = stream.read(BODY_MAX_BYTES + 1)
    except (OSError, ValueError):
        raise Refused("relay_review_brief_unavailable") from None
    if not data.strip():
        raise Refused("relay_review_brief_missing")
    if len(data) > BODY_MAX_BYTES:
        raise Refused("relay_body_too_large")
    return data


def _resolve_local_dispatch(request: Mapping[str, Any], record: Mapping[str, Any], repo: str, repository: str,
                            pr: int, head: str, brief_sha256: str) -> None:
    """Use the same resolver as direct review-loop and fence dispatch to its exact route."""
    from lu_machinery.dispatcher import cli
    from lu_machinery.review import closeout_cli

    try:
        code, receipt = closeout_cli.resolve_placed_pr(
            repo, repository, pr, head, _review_author(request, record), {**request, "domain": request["profile"]},
        )
    except closeout_cli.CloseoutStateError:
        raise Refused("relay_review_resolution_unavailable") from None
    selected = receipt.get("selected")
    if code or not isinstance(selected, dict) or not isinstance(invocation := selected.get("invocation"), str):
        raise Refused("relay_review_resolution_unavailable")
    words = shlex.split(invocation)
    if "dispatch" not in words:
        raise Refused("relay_review_resolution_unavailable")
    picked = vars(cli.build_parser().parse_args(words[words.index("dispatch"):]))
    if any(picked[key] != request.get(key) for key in ("agent", "model", "effort", "codex_account", "agy_account")):
        raise Refused("relay_review_route_changed")
    # Claude's resolver judges the account in the request, even when the catalog invocation omits that flag.
    if picked["claude_account"] is not None and picked["claude_account"] != request.get("claude_account"):
        raise Refused("relay_review_route_changed")
    _review_receipt(record, "review-resolved", pr, head, brief_sha256=brief_sha256, resolver=receipt)


def local_review_main(argv: Sequence[str]) -> int:
    """Run one request from the launch-bound local AGY broker in its own host process."""
    from lu_machinery.dispatcher import ownership, placement, store
    from lu_machinery.telemetry import emit

    task, nonce, verb = argv
    try:
        if verb not in {"review-dispatch", "review-wait"} or os.environ.get(ownership.TASK_ID_ENV) != task:
            raise Refused("relay_review_parent_mismatch")
        payload = json_depth.loads(sys.stdin.buffer.read(REQUEST_MAX_BYTES + 1), max_depth=8)
        if not isinstance(payload, dict) or {"task", "nonce", "verb"} & payload.keys():
            raise Refused("relay_request_invalid")
        local_brief = None
        if verb == "review-dispatch":
            name, digest = payload.pop("brief", None), payload.pop("brief_sha256", None)
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise Refused("relay_review_brief_invalid")
            local_brief = (_token(name), digest)
        request = parse_request(json.dumps({**payload, "task": task, "nonce": nonce, "verb": verb}))
        with store.task_state_lock(store.record_path(task)):
            record = store.read(task, nonce)
            if (record is None or record.get("status") not in store.ACTIVE or record.get("settling_at")
                    or record.get("agent") != "agy" or record.get("mode") != "workspace-write"
                    or not placement.is_local_task(record)):
                raise Refused("relay_review_parent_mismatch")
            emit.check_traceparent(os.environ, record)
            return _review_operation(request, record, "", local_brief=local_brief)
    except Refused as exc:
        return _refusal(exc.code, **exc.details)
    except (OSError, ValueError, subprocess.SubprocessError, SystemExit):
        return _refusal("relay_review_operation_unavailable")


def _dispatch_review(
    request: Mapping[str, Any], record: Mapping[str, Any], body: str, repo: str, pr: int, head: str, branch: str,
) -> int:
    from lu_machinery.dispatcher import cli

    if not body.strip() or body == "-":
        raise Refused("relay_review_brief_missing")
    model = _review_author(request, record)
    argv = ["dispatch", "--mode=read-only", "--worktree", "--require-review-verdict", "--review-mode=cross_family",
            f"--repo={repo}", f"--pr={pr}", f"--pinned-head={head}", f"--branch={branch}", f"--review-author-model={model}",
            f"--review-profile={request['profile']}", f"--prompt={body}"]
    for key in ("agent", "model", "effort", "risk", "hard_timeout", "silence_timeout", *_ACCOUNT_FLAGS):
        if key in request:
            argv.append(f"--{key.replace('_', '-')}={request[key]}")
    for key in ("owned_path", "subject_seat", "subject_family"):
        argv.extend(f"--{key.replace('_', '-')}={item}" for item in request.get(key, ()))
    if "review_task" in request:
        argv.append(f"--task-id={request['review_task']}")
    if request.get("dry_run"):
        argv.append("--dry-run")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, initialize_process=True)
    if code != 0:
        reason, details = _classify_dispatch_refusal(code, err.getvalue())
        raise Refused(reason, **details)
    if request.get("dry_run"):
        plan = json_depth.loads(out.getvalue(), max_depth=32)
        if not isinstance(plan, dict) or plan.get("start_sha") != head:
            raise Refused("relay_review_plan_invalid")
        print(json.dumps({"admitted": True, "start_sha": head, "pr": pr}))
    else:
        print(out.getvalue(), end="")
    return 0


_MAX_RETRY_AFTER_S = 86_400
_UPPER_DISPATCH_REFUSALS = re.compile(
    r"\b("
    r"MODEL_(?:HEADROOM_MONITOR_UNAVAILABLE|HEADROOM_USAGE_UNKNOWN|HEADROOM|PAUSED"
    r"|ROLE_(?:POLICY_INVALID|REQUIRED|BANNED|TRIAL_SHADOW_REQUIRED|TRIAL_REFUSED))"
    r"|REVIEW_BUDGET_EXHAUSTED"
    r"|UKRAINIAN_REVIEW_SEAT_REFUSED"
    r")\b"
)
_REGISTERED_DISPATCH_REFUSALS = frozenset({
    "agy_account_ambient_conflict",
    "agy_account_mode_unsupported",
    "agy_account_not_logged_in",
    "agy_account_pool_held",
    "agy_account_projected_state",
    "agy_account_review_unsupported",
    "agy_account_seat_unsupported",
    "agy_account_unbound",
    "agy_account_unknown",
    "agy_account_write_unavailable",
    "codex_account_ambient_conflict",
    "codex_account_seat_unsupported",
    "codex_account_unbound",
    "codex_account_unknown",
    "placement_class_unsupported",
    "placement_disabled",
    "placement_repo_private_unsupported",
    "placement_requires_main",
    "placement_server_ineligible",
    "placement_settings_invalid",
})


def _bounded_wait_seconds(raw: str) -> int | None:
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0 or value > _MAX_RETRY_AFTER_S:
        return None
    return max(1, math.ceil(value))


def _classify_dispatch_refusal(code: int, stderr: str) -> tuple[str, dict[str, Any]]:
    """Map main's dispatcher refusal onto registered reason codes and deferral waits only.

    Never echoes unchecked stderr text, host paths or account labels.
    """
    from lu_machinery.agent_runtime import usage
    from lu_machinery.dispatcher.store import REFUSAL_REASONS_BY_CODE, RefusalReason
    from lu_machinery.orchestration import dispatch_admission

    if code == 4:
        return RefusalReason.DISK_PRESSURE.value, {}
    if code == 3:
        if re.search(r"\brelease_pause_(?:active|unreadable)\b", stderr):
            return RefusalReason.RELEASE_PAUSED.value, {}
        hold_match = re.search(
            rf"\b({re.escape(dispatch_admission.RELEASE_HOLD_ACTIVE)}"
            rf"|{re.escape(dispatch_admission.RELEASE_HOLD_UNREADABLE)})\b",
            stderr,
        )
        if hold_match is not None:
            details: dict[str, Any] = {}
            wait_match = re.search(r"\bfor ([0-9]+(?:\.[0-9]+)?)s more\b", stderr)
            if wait_match is not None and (wait := _bounded_wait_seconds(wait_match.group(1))) is not None:
                details["retry_after_s"] = wait
            return hold_match.group(1), details
        meter_match = re.search(r"\bsubscription_meter_defer=([a-z_]+)\b", stderr)
        if meter_match is not None and meter_match.group(1) in {m.value for m in dispatch_admission.MeterDefer}:
            defer = meter_match.group(1)
            details = {"defer": defer}
            if defer == dispatch_admission.MeterDefer.CADENCE.value:
                retry_match = re.search(r"\(retry in ([0-9]+(?:\.[0-9]+)?)s\)", stderr)
                if retry_match is not None and (wait := _bounded_wait_seconds(retry_match.group(1))) is not None:
                    details["retry_after_s"] = wait
            return RefusalReason.SUBSCRIPTION_CAPACITY.value, details
        load_match = re.search(r"\bload_defer=([a-z_]+)\b", stderr)
        if load_match is not None and load_match.group(1) in {d.value for d in dispatch_admission.LoadDefer}:
            return RefusalReason.HOST_CAPACITY.value, {"defer": load_match.group(1)}
        if re.search(r"\brate limited\b", stderr):
            age_match = re.search(r"\brate_limited ([0-9]+)s ago\b", stderr)
            details = {}
            if age_match is not None:
                remaining = usage._RECENCY_BLOCK_THRESHOLD_S - int(age_match.group(1))
                if 0 < remaining <= _MAX_RETRY_AFTER_S:
                    details["retry_after_s"] = max(1, remaining)
            return "rate_limited", details
        if "dispatch admission lock unavailable" in stderr:
            return RefusalReason.ADMISSION_LOCK.value, {}
        if "dispatch admission deferred" in stderr or "dispatch admission refused" in stderr:
            return RefusalReason.HOST_CAPACITY.value, {}
    if (upper := _UPPER_DISPATCH_REFUSALS.search(stderr)) is not None:
        return upper.group(1), {}
    if "REVIEW_REQUIRED_CHECK_FAILED" in stderr:
        return RefusalReason.REVIEW_CI_FAILED.value, {}
    if "REVIEW_REQUIRED_CHECK_UNVERIFIABLE" in stderr:
        if "other checks still running" in stderr:
            return RefusalReason.REVIEW_CI_INCOHERENT.value, {}
        if "could not read checks" in stderr:
            return RefusalReason.REVIEW_CI_UNAVAILABLE.value, {}
        return RefusalReason.REVIEW_CI_UNVERIFIABLE.value, {}
    if "SELF_REVIEW_DETECTED" in stderr:
        return RefusalReason.REVIEW_SELF.value, {}
    if "AUTHOR_IDENTITY_UNRESOLVED" in stderr or "AUTHOR_UNRESOLVED" in stderr:
        return RefusalReason.REVIEW_AUTHORSHIP_UNAVAILABLE.value, {}
    if "RED_TEAM_REFUSED" in stderr:
        return RefusalReason.REVIEW_REVIEWER_INELIGIBLE.value, {}
    if "invalid dispatch admission threshold" in stderr:
        return RefusalReason.ADMISSION_CONFIG.value, {}
    if "could not publish the admission hold" in stderr:
        return RefusalReason.SLOT_RESERVATION.value, {}
    if (claude := re.search(r"\bCLAUDE_ACCOUNT_REFUSED:\s*([a-z][a-z0-9_]{1,63})\b", stderr)) is not None:
        token = claude.group(1)
        return (token if token in REFUSAL_REASONS_BY_CODE else "claude_account_refused"), {}
    if "CLAUDE_ACCOUNT_REFUSED" in stderr:
        return "claude_account_refused", {}
    for line in stderr.splitlines():
        lead = re.match(r"^\s*(?:dispatcher:\s*|❌\s*)?([a-z][a-z0-9_]{1,63})(?:$|\s|:)", line)
        if lead is not None:
            token = lead.group(1)
            if token in REFUSAL_REASONS_BY_CODE or token in _REGISTERED_DISPATCH_REFUSALS:
                return token, {}
    if "review independence" in stderr:
        return RefusalReason.REVIEW_INDEPENDENCE.value, {}
    if "review admission:" in stderr:
        return RefusalReason.REVIEW_REVIEWER_INELIGIBLE.value, {}
    if "subject exclusion" in stderr:
        return RefusalReason.REVIEW_SUBJECT_INVALID.value, {}
    if "review dispatch refused:" in stderr:
        return RefusalReason.REVIEW_BUDGET_UNAVAILABLE.value, {}
    return "relay_review_dispatch_refused", {}


def _review_reply(child: dict[str, Any]) -> int:
    from lu_machinery.dispatcher import store
    from lu_machinery.review import record_cf_verdict as recorder

    task, nonce = child["task_id"], child["run_nonce"]
    fields = ("task_id", "run_nonce", "status", "agent", "model", "resolved_model", "resolved_model_known",
              "pinned_head", "pr", "result_sha256")
    reply = {key: child.get(key) for key in fields}
    code = 124 if child["status"] in store.ACTIVE else 1
    if child["status"] == "done":
        try:
            sealed, result = recorder._task(task, store.tasks_dir())
        except (OSError, ValueError, recorder.RecordError):
            raise Refused("relay_review_reply_unavailable") from None
        if (sealed.get("run_nonce") != nonce or sealed.get("result_sha256") != child.get("result_sha256")
                or not _has_sealed_digest(sealed)):
            raise Refused("relay_review_reply_unsealed")
        reply["result"] = result
        code = 0
    if len((output := json.dumps(reply)).encode()) > REPLY_MAX_BYTES:
        raise Refused("relay_review_reply_too_large")
    print(output)
    return code


def _has_sealed_digest(record: Mapping[str, Any]) -> bool:
    digest = record.get("result_sha256")
    return isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) is not None


def serve(server: str, raw: str | None, stdin: BinaryIO) -> int:
    """Main's half: check one request and run it for the placed task, fenced against the task's settlement."""
    from lu_machinery.dispatcher import store
    from lu_machinery.fleet_comms import cli

    try:
        request = parse_request(raw)
        body = _read_body(stdin) if request["verb"] in {"publish", "review-dispatch", "review-finding"} else ""
        _placed_record(request["task"], server)  # an unknown task never creates a lock file
    except Refused as exc:
        return _refusal(exc.code, **exc.details)
    os.environ.pop(RELAY_ENV, None)  # this process is the authority's side: it never forwards again
    # The reply is collected under the lock and sent after it is released: a peer that stops reading must not
    # hold the lock settlement waits on.
    out, err = io.StringIO(), io.StringIO()
    with store.task_state_lock(store.record_path(request["task"])), redirect_stdout(out), redirect_stderr(err):
        try:
            record = _placed_record(request["task"], server)
            _authorize(request, record)
        except Refused as exc:
            code = _refusal(exc.code, **exc.details)
        else:
            if request["verb"] == "scope":
                sys.stdout.write(json.dumps({"scope": _scope(record), "content_included": False}) + "\n")
                code = 0
            elif request["verb"] in _REVIEW_FIELDS:
                from lu_machinery.dispatcher.ownership import TASK_ID_ENV

                previous = os.environ.get(TASK_ID_ENV)
                os.environ[TASK_ID_ENV] = request["task"]
                try:
                    code = _review_operation(request, record, body)
                except Refused as exc:
                    code = _refusal(exc.code, **exc.details)
                except (OSError, ValueError, subprocess.SubprocessError, SystemExit):
                    code = _refusal("relay_review_operation_unavailable")
                finally:
                    if previous is None:
                        os.environ.pop(TASK_ID_ENV, None)
                    else:
                        os.environ[TASK_ID_ENV] = previous
            else:
                sys.stdin = io.StringIO(body)
                try:
                    code = cli.main(_command(request))
                except SystemExit as exc:  # an argument the CLI's own parser refused
                    code = exc.code if isinstance(exc.code, int) else EXIT_REFUSED
    sys.stdout.write(out.getvalue())
    sys.stderr.write(err.getvalue())
    return code


def _validate_ssh_config(path: Path, *, required: bool) -> Path | None:
    """Enforce OpenSSH's own ~/.ssh/config owner/mode check before passing ``-F``.

    OpenSSH skips its ``SSHCONF_CHECKPERM`` check on a top-level ``-F`` file, so we keep the
    exact same boundary here: regular file, owned by the caller or root, and neither group- nor
    world-writable. When ``required`` is False, a missing default file returns ``None``.
    """
    try:
        info = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        if required:
            raise _ConfigRefused("relay_ssh_config_missing") from None
        return None
    except OSError:
        raise _ConfigRefused("relay_ssh_config_invalid") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid())
            or (info.st_mode & 0o022) != 0):
        raise _ConfigRefused("relay_ssh_config_invalid")
    return path


def _ssh_config_path() -> Path | None:
    """The per-user ssh configuration file holding the relay alias, or ``None`` when absent.

    When ``LU_FLEET_COMMS_SSH_CONFIG`` is set, that explicit absolute path is used exclusively
    (failing closed if invalid, missing, or writable by group/others). Otherwise, resolve
    ``<pw_dir>/.ssh/config`` from the user's passwd entry (matching ssh(1)) rather than ``$HOME``,
    so a sandbox that changes ``HOME`` still finds the user's relay config; if that default file
    does not exist, return ``None`` and let ``ssh`` run without ``-F``.
    """
    raw = os.environ.get(SSH_CONFIG_ENV)
    if raw is not None:
        if not raw or not raw.startswith("/") or "\x00" in raw or any(not ch.isprintable() for ch in raw):
            raise _ConfigRefused("relay_ssh_config_invalid")
        return _validate_ssh_config(Path(raw), required=True)
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return None
    if not pw_dir or not pw_dir.startswith("/"):
        return None
    return _validate_ssh_config(Path(pw_dir) / ".ssh" / "config", required=False)


def _ssh_stderr_summary(stderr: bytes) -> str:
    lines = [line.strip() for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    return "; ".join(lines)


def _ssh(alias: str, request: Mapping[str, Any], body: str | None) -> subprocess.CompletedProcess[bytes]:
    """One request to main's relay over ``ssh [-F <config>] <alias>``; raises ``OSError`` or ``TimeoutExpired``."""
    if not _ALIAS.fullmatch(alias):
        raise ValueError(f"{RELAY_ENV} must name an ssh host alias")
    config = _ssh_config_path()
    text = json.dumps(dict(request), separators=(",", ":"), sort_keys=True)
    # When the per-user config exists, "-F <config>" skips /etc/ssh/ssh_config (ssh(1)), which fails permission
    # checks inside user namespaces where root-owned files appear as nobody. One argument after "--": ssh sends
    # it as SSH_ORIGINAL_COMMAND; "-n" keeps a reply-only verb from reading the caller's stdin.
    argv = [
        "ssh", *(() if config is None else ("-F", str(config))), "-T", "-o", "BatchMode=yes",
        *(() if body is not None else ("-n",)), "--", alias, text,
    ]
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        argv, input=body.encode("utf-8") if body is not None else None, capture_output=True,
        timeout=SSH_TIMEOUT_S, check=False)


def forward(alias: str, request: Mapping[str, Any], body: str | None = None) -> int:
    """The peer's half: send one request to main's relay and pass its reply and exit status through."""
    try:
        done = _ssh(alias, request, body)
    except _ConfigRefused as exc:
        sys.stdout.write(json.dumps({"error": exc.code, "content_included": False}) + "\n")
        sys.stderr.write(f"{exc.code}\n")
        return EXIT_REFUSED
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
    if done.returncode == 255:
        detail = _ssh_stderr_summary(done.stderr)
        raise ValueError(f"relay_unreachable: {detail}" if detail else "relay_unreachable")
    if done.returncode != 0 or len(done.stdout) > REPLY_MAX_BYTES:
        raise ValueError("relay_scope_refused")
    reply = json_depth.loads(done.stdout, max_depth=16)
    scope = reply.get("scope") if isinstance(reply, dict) else None
    if not isinstance(scope, dict) or set(scope) != set(SCOPE_FIELDS) or scope.get("task_id") != task:
        raise ValueError("relay_scope_invalid")
    return dict(scope)


def placed_review() -> bool:
    from lu_machinery.dispatcher.ownership import PLACED_WORKTREE_ENV

    return bool(os.environ.get(PLACED_WORKTREE_ENV))


def placed_head() -> str:
    from lu_machinery.dispatcher import git, ownership

    try:
        return git._git(Path(os.environ[ownership.PLACED_WORKTREE_ENV]), "rev-parse", "--verify", "HEAD", isolate=True)
    except (OSError, KeyError, subprocess.SubprocessError):
        raise ValueError("relay_review_head_unavailable") from None


def review_call(verb: str, fields: Mapping[str, Any], body: str | None = None, *,
                wait_seconds: float | None = None, broker: str | None = None) -> tuple[int, str]:
    """Run a bounded request, retrying only a confirmed still-running wait."""
    from lu_machinery.dispatcher.ownership import TASK_ID_ENV

    alias = os.environ.get(RELAY_ENV, "")
    request = {key: val for key, val in fields.items() if val is not None}
    if broker is None:
        task = os.environ.get(TASK_ID_ENV, "")
        if not _ALIAS.fullmatch(alias) or not _TASK.fullmatch(task):
            raise ValueError("relay_review_identity_unavailable")
        nonce = task_scope(alias, task).get("run_nonce")
        if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            raise ValueError("relay_review_identity_unavailable")
        request.update(verb=verb, task=task, nonce=nonce)
    deadline = None if not wait_seconds else time.monotonic() + wait_seconds
    while True:
        if verb == "review-wait":
            request["timeout"] = min(15, max(1, int(deadline - time.monotonic()))) if deadline else 15
        if broker is not None:
            from lu_machinery.dispatcher.write_boundary import broker_call

            try:
                result = broker_call(verb, request, path=broker)
            except OSError:
                raise ValueError("relay_review_unreachable") from None
            code, output = result["returncode"], result["stdout"].encode("utf-8")
            if code == 124 and result["stderr"]:
                raise ValueError("relay_review_unreachable")
            if not output and result["stderr"]:
                raise ValueError(result["stderr"].strip())
        else:
            try:
                response = _ssh(alias, request, body)
            except (OSError, subprocess.TimeoutExpired):
                raise ValueError("relay_review_unreachable") from None
            code, output = response.returncode, response.stdout
            if code == 255:
                detail = _ssh_stderr_summary(response.stderr)
                raise ValueError(f"relay_review_unreachable: {detail}" if detail else "relay_review_unreachable")
        if len(output) > REPLY_MAX_BYTES:
            raise ValueError("relay_review_reply_too_large")
        if verb != "review-wait" or code != 124 or (deadline is not None and time.monotonic() >= deadline):
            return code, output.decode("utf-8")


def print_review_call(verb: str, fields: Mapping[str, Any], body: str | None = None, *,
                      wait_seconds: float | None = None, broker: str | None = None) -> int:
    code, output = review_call(verb, fields, body, wait_seconds=wait_seconds, broker=broker)
    sys.stdout.write(output)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="peer_relay", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--server", required=True, help="The peer's placement name, e.g. review-peer")
    args = parser.parse_args(argv)
    if not _SERVER.fullmatch(args.server) or args.server == "main":
        parser.error("--server must name a peer placement server")
    return serve(args.server, os.environ.get("SSH_ORIGINAL_COMMAND"), sys.stdin.buffer)


if __name__ == "__main__":
    raise SystemExit(main())

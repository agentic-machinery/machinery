"""Fleet Comms for a write worker placed on a peer server, which reaches the authority on main over SSH.

The authority store and the task store live on main. A peer reaches them through one key whose ``authorized_keys``
line on main is
``restrict,from="<peer address>",command="<python> -I -m lu_machinery.fleet_comms.peer_relay --server <name>"``,
where ``<name>`` is the peer's placement name. sshd runs that command whatever the client asked for and passes the
client's text in ``SSH_ORIGINAL_COMMAND`` (sshd(8), "AUTHORIZED_KEYS FILE FORMAT"); no shell parses it.

That text is one bounded JSON request with a ``verb`` and a ``task``:

- ``publish``: ``channel``, ``recipients``, ``idempotency_key``, and optionally ``source``, ``kind``
  (``message`` or ``question``; ``status`` from a coordinator turn), ``conversation_id``, ``in_reply_to``,
  ``correlation_id``; the body comes on stdin. Beyond ``claude-cto`` and the task's dispatcher, a writer
  needs its run nonce and a live or queued worker or a running orchestrator turn as recipient.
  An ended turn's refusal names the recipient and, when known, its live successor. Both releases must support worker mail.
  A retry after the recipient ends is refused even if the original send was already stored.
- ``helper-dispatch``: a bounded read-only helper on this writer's peer, with the brief on stdin.
  ``helper-status`` and ``helper-cancel`` follow this run's own helper. Wait shares the review wait transport.
- ``usage``: this launch's weekly remaining percentage only.
- ``receive``: the run nonce for a placed child;
- ``ack``: ``delivery_id`` and ``fence_token``, for a delivery addressed to the task;
- ``scope``: nothing more; the reply is the task's owned paths, grants, pinned worktree commits and its own
  author provenance (repository, agent, model), which the peer's pre-push owned-path check
  (``ownership._load_record``) and its review tooling's commit attribution read. No other task's record is
  served.
- ``request-paths``: ``nonce``, ``paths`` and ``reason``; main applies the automatic path-grant rule
  (``store.auto_grant_paths``) to the task's own request and records the grant;
- ``review-*``: an exact-head review of any open PR of a live placed writer: the one on its recorded branch, or
  another that :func:`_owns_branch` proves is its own. Main binds the selectors to the writer and GitHub,
  applies its normal review tooling and keeps a receipt in the writer's artifacts.
- ``pr-accept``: the same writer and PR binding, for an ordinary takeover of the recorded publish branch.
  Only main checks competing owners and records the handoff.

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
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout, suppress
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO, TextIO

from lu_machinery.common import json_depth
from lu_machinery.dispatcher.types import NEVER_STARTED
from lu_machinery.orchestration.task_record_store import display_status, with_display_status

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
_LIVE_TASK = "live_task"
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
    "pr-accept": frozenset({"repo", "pr", "head"}),
    "review-resolve": _REVIEW_TARGET | _REVIEW_POLICY | {
        "domain", "claude_account", "required_capability", "first_seat_model",
    },
    "review-dispatch": _REVIEW_TARGET | _REVIEW_POLICY | {
        "agent", "model", "effort", "job_kind", "review_task", "dry_run", "no_queue", "hard_timeout",
        "silence_timeout", *_ACCOUNT_FLAGS, "provider", "app_shows",
    },
    "review-budget": _REVIEW_TARGET | {"profile"},
    "helper-status": frozenset({"review_task", "review_nonce"}),
    "helper-cancel": frozenset({"review_task", "review_nonce"}),
    "review-wait": frozenset({"review_task", "review_nonce", "timeout", "reply"}),
    "review-record": frozenset({"review_task", "pr"}),
    "review-finding": frozenset({"review_task", "pr", "finding", "label", "finding_class"}),
}
TURN_WAIT_MAX_TIMEOUT_S = 15
_COORDINATOR_DISPATCH_MODES = frozenset({"read-only", "workspace-write"})
_COORDINATOR_DATA_CLASSES = frozenset({"public-code", "public-docs", "private-code", "private-docs"})
_STREAM = re.compile(r"epic:[0-9]{1,12}")
_GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}")
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_TASK_CARD_REF = re.compile(r"(?:[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)?#[0-9]{1,10}")
_DRIVER_STATE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_SAFE_LOWER_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")
_HANDOFF_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:#/-]{0,255}")
_COORDINATOR_DISPATCH_FIELDS = frozenset({
    "continue_task",
    "idempotency_key", "agent", "model", "mode", "job_kind", "task_id", "effort", "repo", "base", "branch",
    "pinned_head", "expected_head", "pr", "owned_path", "research_owned_path", "sparse_include",
    "full_checkout", "refuse_on_overlap", "dry_run", "no_queue",
    "hard_timeout", "silence_timeout", "initial_response_timeout",
    *_ACCOUNT_FLAGS, "account_reason", "pace_override", "provider", "data_class", "max_budget_usd", "max_tokens",
    "research_role", "research_task_family", "research_track", "language_lane",
    "review_profile", "risk", "review_author_model", "review_mode", "require_review_verdict",
    "subject_seat", "subject_family",
    "task_card", "allow_open_dependency", "input_from_task", "read_path",
    "advisory_task", "advisory_role", "advisory_binding", "trial_role", "trial_qualified_task",
    "advisor", "contributor_mode", "server", "rules", "app_shows",
})
_COORDINATOR_FIELDS = {
    "turn-dispatch": _COORDINATOR_DISPATCH_FIELDS,
    "turn-wait": frozenset({"child_task", "child_nonce", "timeout", "reply"}),
    "turn-status": frozenset({"child_task", "child_nonce"}),
    "turn-cancel": frozenset({"child_task", "child_nonce"}),
    "stage-result": frozenset({"child_task", "child_nonce", "target_task"}),
    "turn-context": frozenset({"context_tokens", "unknown", "reason", "observed_at", "window_tokens"}),
    "handoff-receipt": frozenset({"stream", "handoff_ref", "outcome"}),
    "driver-state-show": frozenset({"item_id"}),
    "driver-state-note": frozenset({"item_id"}),
    "driver-state-render": frozenset({"lane", "all", "verbose"}),
    "driver-state-handoff": frozenset({"lane", "done_when", "alias", "source"}),
    "turn-review-resolve": frozenset({
        "repo", "pr", "head", "author_model", "profile", "domain", "risk",
        "claude_account", "owned_path", "subject_seat", "subject_family",
        "required_capability", "first_seat_model",
    }),
    "turn-review-budget": frozenset({"repo", "pr", "profile"}),
    "turn-review-record": frozenset({"review_task", "pr"}),
    "turn-review-finding": frozenset({"review_task", "pr", "finding", "label"}),
    "seat-receive": frozenset({"recipient"}),
    "seat-ack": frozenset({"delivery_id", "fence_token", "recipient"}),
}
# A local AGY writer's read-only helper (#3170): the only options its sandbox may set. Every other option is refused,
# so one that the dispatcher gains later stays refused until it is added here.
_HELPER_FIELDS = frozenset({
    "agent", "model", "mode", "effort", "job_kind", "task_id", "repo", "research_role", "research_task_family",
    "research_track", "dry_run", "app_shows",
})
_HELPER_REFUSED = {
    "stream": "relay_helper_orchestrator_forbidden",
    "server": "relay_helper_server_forbidden",
    **dict.fromkeys((*_ACCOUNT_FLAGS, "account_reason", "provider"), "relay_helper_account_forbidden"),
    **dict.fromkeys(("hard_timeout", "silence_timeout", "initial_response_timeout", "max_budget_usd", "max_tokens"),
                    "relay_helper_limit_forbidden"),
    **dict.fromkeys(("cwd", "worktree", "input", "input_from_task", "read_path", "output_schema"),
                    "relay_helper_input_forbidden"),
    **dict.fromkeys(("force_admission", "pace_override", "priority", "priority_reason", "allow_open_dependency",
                     "initiator", "advisory_task", "advisory_role", "advisory_binding", "trial_role",
                     "trial_qualified_task"), "relay_helper_bypass_forbidden"),
    **dict.fromkeys(("pr", "branch", "pinned_head", "require_review_verdict", "review_profile", "review_author_model",
                     "review_mode", "risk", "subject_seat", "subject_family", "review_id", "attempt_id",
                     "review_attempt", "review_access"), "relay_helper_review_forbidden"),
}
# The cap an order states as a line or sentence of its own, e.g. "Follow-up cap: N." or "- **Follow-up cap:** N".
# Every other mention ("no follow-up cap: N", "Follow-up cap: N-M") makes the order unclear, never a number.
_CAP_MENTION = re.compile(r"follow-up\s+cap\**\s*:", re.IGNORECASE)
_FOLLOW_UP_CAP = re.compile(
    r"(?:^ {0,3}(?:[-*] +)?|[.;]\**\s+)\**follow-up\s+cap\**:\**[ \t]*([0-9]{1,2})"
    r"(?=\**(?:[.;]\**(?:\s|\Z)|[ \t\r]*$))", re.IGNORECASE | re.MULTILINE)
# ``order_docs.deliver`` appends repository pages to the order under this heading. They state no cap for it.
_DELIVERED_DOCS = "\n---\n## Delivered Onboarding and Runbooks (from `"
_BODY_VERBS = frozenset({
    "publish", "helper-dispatch", "review-dispatch", "review-finding", "turn-dispatch",
    "driver-state-note", "driver-state-handoff", "turn-review-finding",
})
_FIELDS = {
    "publish": frozenset({"verb", "task", "nonce", "channel", "recipients", "idempotency_key", *_OPTIONAL}),
    "receive": frozenset({"verb", "task", "nonce"}),
    "ack": frozenset({"verb", "task", "nonce", "delivery_id", "fence_token"}),
    "helper-dispatch": frozenset({"verb", "task", "nonce", "fields"}),
    "scope": frozenset({"verb", "task"}),
    "usage": frozenset({"verb", "task", "nonce"}),
    "request-paths": frozenset({"verb", "task", "nonce", "paths", "reason"}),
    **{verb: fields | {"verb", "task", "nonce"} for verb, fields in _REVIEW_FIELDS.items()},
    **{verb: fields | {"verb", "task", "nonce"} for verb, fields in _COORDINATOR_FIELDS.items()},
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
        # Supervisory kinds stay with supervisors; status requires the coordinator's run nonce.
        kind = request.get("kind", "message")
        if kind not in ("message", "question", "status"):
            raise Refused("relay_request_invalid")
        if kind == "status" or "nonce" in request:
            _token(request.get("nonce"), _NONCE)
    elif verb == "receive":
        if "nonce" in request:
            _token(request["nonce"], _NONCE)
    elif verb == "ack":
        if "nonce" in request:
            _token(request["nonce"], _NONCE)
        _token(request.get("delivery_id"))
        fence = request.get("fence_token")
        if type(fence) is not int or not 0 < fence < 2**53:
            raise Refused("relay_request_invalid")
    elif verb == "usage":
        _token(request.get("nonce"), _NONCE)
    elif verb == "helper-dispatch":
        _token(request.get("nonce"), _NONCE)
        if not isinstance(request.get("fields"), dict):
            raise Refused("relay_request_invalid")
    elif verb == "request-paths":
        _token(request.get("nonce"), _NONCE)
        paths = request.get("paths")
        if (not isinstance(paths, list) or not paths or not all(isinstance(path, str) for path in paths)
                or not isinstance(request.get("reason"), str)):
            raise Refused("relay_request_invalid")
    elif verb in _REVIEW_FIELDS:
        _validate_review_fields(request)
    elif verb in _COORDINATOR_FIELDS:
        _validate_coordinator_fields(request)
    return dict(request)


def _validate_relative_path(value: object) -> str:
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > 256
            or value.startswith(("/", "~", "-")) or "\\" in value or PureWindowsPath(value).drive
            or not value.isprintable()
            or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in value)
            or any(part in {"", ".", ".."} for part in value.rstrip("/").split("/"))):
        raise Refused("relay_dispatch_path_forbidden")
    return value


def _validate_coordinator_fields(request: Mapping[str, Any]) -> None:
    verb = request["verb"]
    _token(request.get("nonce"), _NONCE)
    if verb == "turn-dispatch":
        _token(request.get("idempotency_key"))
        if "continue_task" in request:
            _token(request["continue_task"], _TASK)
            if (set(request) - {"app_shows"} != {"verb", "task", "nonce", "idempotency_key", "continue_task"}
                    or request.get("app_shows", "state") != "state"):
                raise Refused("relay_request_invalid")
            return
        _token(request.get("agent"))
        _token(request.get("model"))
        mode = request.get("mode")
        if not isinstance(mode, str) or mode not in _COORDINATOR_DISPATCH_MODES:
            raise Refused("relay_dispatch_mode_forbidden")
        if "task_id" in request:
            child_id = _token(request["task_id"], _TASK)
            if child_id == request["task"]:
                raise Refused("relay_request_invalid")
            from lu_machinery.dispatcher import store
            from lu_machinery.orchestration import task_record_store

            try:
                if task_record_store._is_dispatcher_sidecar(store.record_path(child_id)):
                    raise Refused("relay_request_invalid")
            except ValueError:
                raise Refused("relay_request_invalid") from None
        for key in ("owned_path", "research_owned_path", "sparse_include", "read_path"):
            if key in request:
                items = request[key]
                if not isinstance(items, list) or len(items) > 64:
                    raise Refused("relay_request_invalid")
                for item in items:
                    _validate_relative_path(item)
        for key in ("repo", "base", "branch"):
            if key in request:
                value = request[key]
                if not isinstance(value, str) or not _GIT_REF.fullmatch(value) or ".." in value:
                    raise Refused("relay_dispatch_path_forbidden")
        for key in ("pinned_head", "expected_head"):
            if key in request:
                _token(request[key], _COMMIT_SHA)
        if "pr" in request and (type(request["pr"]) is not int or not 0 < request["pr"] < 2**31):
            raise Refused("relay_request_invalid")
        for key in ("full_checkout", "refuse_on_overlap", "dry_run", "require_review_verdict", "no_queue"):
            if key in request and type(request[key]) is not bool:
                raise Refused("relay_request_invalid")
        if "hard_timeout" in request:
            ht = request["hard_timeout"]
            if type(ht) not in (int, float) or not math.isfinite(ht) or not 0 < ht <= 86_400:
                raise Refused("relay_request_invalid")
        for key in ("silence_timeout", "initial_response_timeout"):
            if key in request and (type(request[key]) is not int or not 0 <= request[key] <= 86_400):
                raise Refused("relay_request_invalid")
        if "max_budget_usd" in request:
            budget = request["max_budget_usd"]
            if type(budget) not in (int, float) or not math.isfinite(budget) or not 0 < budget <= 10_000:
                raise Refused("relay_request_invalid")
        if "max_tokens" in request and (type(request["max_tokens"]) is not int or not 0 < request["max_tokens"] <= 10_000_000):
            raise Refused("relay_request_invalid")
        if "data_class" in request and request["data_class"] not in _COORDINATOR_DATA_CLASSES:
            raise Refused("relay_request_invalid")
        if "review_profile" in request and request["review_profile"] not in ("code", "infra", "ukrainian"):
            raise Refused("relay_request_invalid")
        if "risk" in request and request["risk"] not in ("low", "medium", "high", "critical"):
            raise Refused("relay_request_invalid")
        if "advisor" in request and request["advisor"] != "opus":
            raise Refused("relay_request_invalid")
        if "contributor_mode" in request and request["contributor_mode"] not in ("on", "off"):
            raise Refused("relay_request_invalid")
        if "rules" in request and request["rules"] != "short":
            raise Refused("relay_request_invalid")
        if request.get("app_shows", "state") != "state":
            raise Refused("relay_request_invalid")
        if "server" in request:
            _token(request["server"], _SERVER)
        if "task_card" in request:
            card = request["task_card"]
            if not isinstance(card, str) or not _TASK_CARD_REF.fullmatch(card):
                raise Refused("relay_dispatch_path_forbidden")
        if "allow_open_dependency" in request:
            deps = request["allow_open_dependency"]
            if (not isinstance(deps, list) or len(deps) > 32
                    or not all(isinstance(item, str) and _TASK_CARD_REF.fullmatch(item) for item in deps)):
                raise Refused("relay_request_invalid")
        if "input_from_task" in request:
            sources = request["input_from_task"]
            if not isinstance(sources, list) or len(sources) > 8:
                raise Refused("relay_request_invalid")
            from lu_machinery.dispatcher import task_inputs

            for spec in sources:
                try:
                    task_inputs.parse_source_spec(spec)
                except ValueError:
                    raise Refused("relay_request_invalid") from None
        for key in ("subject_seat", "subject_family"):
            if key in request:
                items = request[key]
                if not isinstance(items, list) or len(items) > 32:
                    raise Refused("relay_request_invalid")
                for item in items:
                    _token(item)
        for reason in (request[key] for key in ("account_reason", "pace_override") if key in request):
            if (not isinstance(reason, str) or not reason.strip() or len(reason) > 200
                    or reason.startswith("-") or not reason.isprintable()
                    or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in reason)):
                raise Refused("relay_request_invalid")
        for key in (
            "effort", "job_kind", *_ACCOUNT_FLAGS, "provider", "research_role", "research_task_family", "research_track",
            "language_lane", "review_author_model", "review_mode", "advisory_task", "advisory_role",
            "advisory_binding", "trial_role", "trial_qualified_task",
        ):
            if key in request:
                _token(request[key])
    elif verb == "turn-wait":
        _token(request.get("child_task"), _TASK)
        if "child_nonce" in request:
            _token(request["child_nonce"], _NONCE)
        if "timeout" in request:
            timeout = request["timeout"]
            if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
                raise Refused("relay_request_invalid")
            if timeout > TURN_WAIT_MAX_TIMEOUT_S:
                raise Refused("relay_wait_timeout_exceeded")
        if "reply" in request:
            if type(request["reply"]) is not bool:
                raise Refused("relay_request_invalid")
            if request["reply"] and "child_nonce" not in request:
                raise Refused("relay_request_invalid")
    elif verb in {"turn-status", "turn-cancel"}:
        _token(request.get("child_task"), _TASK)
        if "child_nonce" in request:
            _token(request["child_nonce"], _NONCE)
    elif verb == "stage-result":
        child_task = _token(request.get("child_task"), _TASK)
        _token(request.get("child_nonce"), _NONCE)
        target_task = _token(request.get("target_task"), _TASK)
        if child_task == target_task:
            raise Refused("relay_request_invalid")
    elif verb == "turn-context":
        has_tokens = "context_tokens" in request
        has_unknown = "unknown" in request
        if not has_tokens and not has_unknown:
            raise Refused("relay_request_invalid")
        if has_unknown and type(request["unknown"]) is not bool:
            raise Refused("relay_request_invalid")
        tokens = request.get("context_tokens")
        unknown = request.get("unknown", tokens is None)
        if unknown is True and tokens is not None:
            raise Refused("relay_request_invalid")
        if unknown is False and tokens is None:
            raise Refused("relay_request_invalid")
        if tokens is not None and (type(tokens) is not int or not 0 < tokens <= 100_000_000):
            raise Refused("relay_request_invalid")
        if "reason" in request:
            reason = request["reason"]
            if not isinstance(reason, str) or not _SAFE_LOWER_REASON.fullmatch(reason):
                raise Refused("relay_request_invalid")
            if tokens is not None:
                raise Refused("relay_request_invalid")
        if "observed_at" in request:
            obs = request["observed_at"]
            if type(obs) not in (int, float) or not math.isfinite(obs) or obs <= 0:
                raise Refused("relay_request_invalid")
        if "window_tokens" in request:
            win = request["window_tokens"]
            if type(win) is not int or not 0 < win <= 100_000_000:
                raise Refused("relay_request_invalid")
    elif verb == "handoff-receipt":
        _token(request.get("stream"), _STREAM)
        _token(request.get("handoff_ref"), _HANDOFF_REF)
        if "outcome" in request and request["outcome"] not in ("done", "blocked", "handoff"):
            raise Refused("relay_request_invalid")
    elif verb in {"driver-state-show", "driver-state-note"}:
        _token(request.get("item_id"), _DRIVER_STATE_ID)
    elif verb == "driver-state-render":
        if "lane" in request:
            _token(request["lane"], _DRIVER_STATE_ID)
        for key in ("all", "verbose"):
            if key in request and type(request[key]) is not bool:
                raise Refused("relay_request_invalid")
        if request.get("all") and request.get("verbose"):
            raise Refused("relay_request_invalid")
    elif verb == "driver-state-handoff":
        if "lane" in request:
            _token(request["lane"], _DRIVER_STATE_ID)
        if "done_when" in request:
            done_when = request["done_when"]
            if (not isinstance(done_when, str) or not done_when.strip() or len(done_when) > 256
                    or done_when.startswith("-") or not done_when.isprintable()
                    or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in done_when)):
                raise Refused("relay_request_invalid")
        if "alias" in request:
            _token(request["alias"], _DRIVER_STATE_ID)
        if "source" in request:
            _token(request["source"], _HANDOFF_REF)
    elif verb in {"turn-review-resolve", "turn-review-budget", "turn-review-record", "turn-review-finding"}:
        _validate_coordinator_review_fields(request)
    elif verb == "seat-receive":
        if "recipient" in request:
            _token(request["recipient"])
    elif verb == "seat-ack":
        _token(request.get("delivery_id"))
        fence = request.get("fence_token")
        if type(fence) is not int or not 0 < fence < 2**53:
            raise Refused("relay_request_invalid")
        if "recipient" in request:
            _token(request["recipient"])


def _validate_coordinator_review_fields(request: Mapping[str, Any]) -> None:
    from lu_machinery.review.model_catalog import REVIEW_SELECTION_PROFILES, VALID_REVIEW_PROFILES, VALID_RISKS

    verb = request["verb"]
    if type(request.get("pr")) is not int or not 0 < request["pr"] < 2**31:
        raise Refused("relay_request_invalid")
    if verb in {"turn-review-resolve", "turn-review-budget"}:
        repo = request.get("repo")
        if (not isinstance(repo, str) or ".." in repo
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}", repo)):
            raise Refused("relay_request_invalid")
    if verb == "turn-review-resolve":
        _token(request.get("head"), _HEAD)
        _token(request.get("author_model"))
        for key in ("profile", "domain", "risk"):
            if key not in request:
                raise Refused("relay_request_invalid")
        for key, values in (
            ("profile", REVIEW_SELECTION_PROFILES),
            ("domain", REVIEW_SELECTION_PROFILES if request.get("profile") == "ukrainian" else VALID_REVIEW_PROFILES),
            ("risk", VALID_RISKS),
        ):
            if not isinstance(request[key], str) or request[key] not in values:
                raise Refused("relay_review_policy_unsupported")
        for key in ("claude_account", "first_seat_model"):
            if key in request:
                _token(request[key])
        for key in ("owned_path", "subject_seat", "subject_family"):
            if key in request:
                items = request[key]
                if (not isinstance(items, list) or len(items) > 64
                        or not all(isinstance(item, str) and item.isprintable()
                                   and 0 < len(item) <= 256 for item in items)):
                    raise Refused("relay_request_invalid")
        if "required_capability" in request:
            capabilities = request["required_capability"]
            if not isinstance(capabilities, list) or len(capabilities) > 16:
                raise Refused("relay_request_invalid")
            for item in capabilities:
                _token(item)
    elif verb == "turn-review-budget":
        if "profile" in request and (not isinstance(request["profile"], str)
                                     or request["profile"] not in VALID_REVIEW_PROFILES):
            raise Refused("relay_review_policy_unsupported")
    elif verb == "turn-review-record":
        _token(request.get("review_task"), _TASK)
    elif verb == "turn-review-finding":
        _token(request.get("review_task"), _TASK)
        _token(request.get("label"))
        if "finding" in request:
            _token(request["finding"])


def _validate_review_fields(request: Mapping[str, Any]) -> None:
    from lu_machinery.review.model_catalog import REVIEW_SELECTION_PROFILES, VALID_REVIEW_PROFILES, VALID_RISKS

    verb = request["verb"]
    _token(request.get("nonce"), _NONCE)
    if "head" in _REVIEW_FIELDS[verb]:
        _token(request.get("head"), _HEAD)
    if "pr" in request and (type(request["pr"]) is not int or not 0 < request["pr"] < 2**31):
        raise Refused("relay_request_invalid")
    if verb == "pr-accept" and not {"repo", "pr"} <= request.keys():
        raise Refused("relay_request_invalid")
    if "reply" in request and type(request["reply"]) is not bool:
        raise Refused("relay_request_invalid")
    if verb == "review-dispatch":
        for key in ("repo", "branch", "pr", "agent", "model", "effort", "profile", "risk"):
            if key not in request:
                raise Refused("relay_request_invalid")
    if verb in {"review-wait", "review-record", "review-finding", "helper-status", "helper-cancel"}:
        _token(request.get("review_task"), _TASK)
    if "review_nonce" in request:  # without one, a wait answers for the task ID's current run (#3320)
        _token(request["review_nonce"], _NONCE)
    if verb == "review-finding":
        _token(request.get("label"))
        if "finding_class" in request:
            from lu_machinery.api.model_stats_rows import valid_finding_class

            if not valid_finding_class(request["finding_class"]):
                raise Refused("relay_request_invalid")
    for key in ("agent", "model", "effort", "job_kind", "review_task", "finding", "label", "author_model",
                "first_seat_model", *_ACCOUNT_FLAGS, "provider"):
        if key in request:
            _token(request[key])
    for key in ("repo", "branch"):
        if key in request:
            value = request[key]
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}", value):
                raise Refused("relay_request_invalid")
    for key, values in (
        ("profile", REVIEW_SELECTION_PROFILES),
        ("domain", REVIEW_SELECTION_PROFILES if request.get("profile") == "ukrainian" else VALID_REVIEW_PROFILES),
        ("risk", VALID_RISKS),
    ):
        if key in request and (not isinstance(request[key], str) or request[key] not in values):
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
    for key in ("dry_run", "no_queue"):
        if key in request and type(request[key]) is not bool:
            raise Refused("relay_request_invalid")
    if request.get("app_shows", "state") != "state":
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


def _mail_turn_stream(name: str, *, ended: bool = False) -> str | None:
    """Verify a turn address in the dispatcher store. A task name alone never proves a turn."""
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

    try:
        turn = store.read(name, missing_ok=True)
        if (not turn or turn.get("schema_version") != 2 or turn.get("task_id") != name
                or turn.get("mode") != "workspace-write"):
            return None
        nonce = turn.get("run_nonce")
        if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            return None
        if not ended and (turn.get("status") != "running" or turn.get("settling_at")):
            return None
        return orchestrator_stream(turn)
    except (OSError, ValueError):
        return None


def _worker_mail(request: Mapping[str, Any], record: Mapping[str, Any], recipients: set[str]) -> None:
    """Only direct worker mail can use the additional route. A registered inbox wins any task-id collision."""
    from lu_machinery.agent_identity import STATIC_VALID_AGENTS
    from lu_machinery.fleet_comms import authority

    if ("orchestrator" in record or record.get("mode") != "workspace-write"
            or any(not _TASK.fullmatch(name) or name in STATIC_VALID_AGENTS for name in recipients)):
        raise Refused("relay_recipient_refused")
    if "nonce" not in request:
        raise Refused("relay_worker_publish_upgrade_required")
    _configure_authority_host_context("relay_recipient_unavailable")
    roster = authority._load_recipient_roster()
    if not roster.complete:
        raise Refused("relay_recipient_unavailable")
    channel = request["channel"]
    if channel in roster.registered or channel in STATIC_VALID_AGENTS or _owner_address(channel):
        raise Refused("relay_recipient_refused")
    # A worker id must not double as a privileged sender, either.
    for name in recipients | {record["task_id"]}:
        standing = authority._recipient_standing(name, roster, worker_only=True)
        if standing == "registered" or name in STATIC_VALID_AGENTS or _owner_address(name):
            raise Refused("relay_recipient_refused")
        if standing == _LIVE_TASK:
            continue
        # worker_only excludes turns. Require positive roster and task evidence before admitting one.
        if (name != record["task_id"] and standing == "unknown" and _mail_turn_stream(name)
                and authority._recipient_standing(name, roster) == _LIVE_TASK):
            continue
        if standing == "settled_task" and (stream := _mail_turn_stream(name, ended=True)):
            successor = authority._reporting_turn(name)
            if (successor != name and _TASK.fullmatch(successor) and successor not in STATIC_VALID_AGENTS
                    and not _owner_address(successor) and _mail_turn_stream(successor) == stream
                    and authority._recipient_standing(successor, roster) == _LIVE_TASK):
                raise Refused("relay_recipient_unknown_or_ended", recipient=name, successor=successor)
            raise Refused("relay_recipient_unknown_or_ended", recipient=name)
        raise Refused("relay_recipient_unknown_or_ended")


def _owner_address(name: str) -> bool:
    return re.match(r"(?:owner|operator)(?:[._-]|$)", name, re.IGNORECASE) is not None


def _authorize(request: dict[str, Any], record: Mapping[str, Any]) -> None:
    """Authorize every recipient before publishing, and only acknowledge the task's own delivery."""
    task = request["task"]
    # A turn has no writer scope. An empty scope would enable unrestricted commits and
    # disclose the turn nonce to callers that only know its task id.
    if "orchestrator" in record and (request["verb"] in ("scope", "request-paths") or request["verb"] in _REVIEW_FIELDS):
        raise Refused("relay_turn_writer_refused")
    if (record.get("mode") == "read-only" and record.get("parent_run_nonce")
            and request["verb"] in {"publish", "receive", "ack"}):
        if request.get("nonce") != record.get("run_nonce") or task != record.get("task_id"):
            raise Refused("relay_task_run_mismatch")
        if request["verb"] == "publish" and request["recipients"] != [_dispatcher(record)]:
            raise Refused("relay_recipient_refused")
    if request["verb"] == "publish":
        if record.get("task_id") != task:
            raise Refused("relay_task_not_placed_here")
        if request.get("kind", "message") == "status" and "orchestrator" not in record:
            raise Refused("relay_request_invalid")
        if "nonce" in request and request["nonce"] != record.get("run_nonce"):
            raise Refused("relay_task_run_mismatch")
        allowed = {CTO_RECIPIENT, *filter(None, (_dispatcher(record),))}
        if peers := set(request["recipients"]) - allowed:
            _worker_mail(request, record, peers)
            request["source"] = record["task_id"]
        request["task"] = record["task_id"]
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
    scope["owned_path_grants"] = ([{field: grant.get(field) for field in _GRANT_FIELDS}
                                   | ({"pull_request": grant["pull_request"]} if grant.get("pull_request") else {})
                                   if isinstance(grant, dict) else grant for grant in grants]
                                  if isinstance(grants, list) else grants)
    return scope


def _scope_reply(record: Mapping[str, Any], unread_stop: Any) -> dict[str, Any]:
    """Main's ``scope`` reply; priority sits beside ``status`` so ``SCOPE_FIELDS`` stays unchanged across releases."""
    payload: dict[str, Any] = {
        "scope": _scope(record), "status": record["status"], "worker_mail": True,
        "unread_stop": unread_stop, "content_included": False,
    }
    if "priority" not in record:
        return payload
    from lu_machinery.dispatcher import queue

    if record.get("priority") == queue.OWNER_PRIORITY:
        payload["priority"] = queue.OWNER_PRIORITY
        if isinstance(reason := record.get("priority_reason"), str) and reason.strip():
            payload["priority_reason"] = reason.strip()
    return payload


def _request_paths(request: Mapping[str, Any], record: Mapping[str, Any]) -> int:
    """Apply the automatic path-grant rule to the placed task's own request.

    Diagnostics stay on main: a warning of the task scan names main's paths and other tasks.
    """
    from lu_machinery.dispatcher import path_grants, store

    if request["nonce"] != record.get("run_nonce"):
        raise Refused("relay_task_run_mismatch")
    _configure_authority_host_context("relay_path_host_context_unavailable")
    try:
        with redirect_stderr(io.StringIO()):
            receipt = store.auto_grant_paths(request["task"], request["nonce"], request["paths"], request["reason"])
    except path_grants.Refused as exc:
        raise Refused("path_grant_needs_coordinator", reason=exc.reason, next=exc.next_step) from None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused("relay_path_request_refused") from None
    print(json.dumps({**receipt, "content_included": False}))
    return 0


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


def _ledger_owner(repository: str, number: int) -> str | None:
    """The task main's ownership ledger names for the PR; empty for custody without a task, None without a record."""
    from lu_machinery.orchestration import pr_ownership

    try:
        handoff = pr_ownership.load(pr_ownership.state_path())["handoffs"].get(pr_ownership.pr_key(repository, number))
        if handoff and (pr_ownership.decision_custody(handoff) or pr_ownership.keeper_custody(handoff)):
            return ""
        return (handoff.get("successor") or "") if handoff else None
    except (OSError, ValueError, KeyError, TypeError, pr_ownership.OwnershipError):
        raise Refused("relay_review_pr_unavailable") from None


def _owns_branch(record: Mapping[str, Any], repository: str, number: int, head: str, branch: str) -> bool:
    """Whether a PR outside the writer's recorded branch is its own: ``<agent>/<task ID>`` plus any suffix.

    Whoever pushes writes both the branch name and the ``X-Agent`` lines, so neither proves ownership. Main's own
    records do, and no push can change them. The PR is another owner's when main handed it over, recorded its
    branch for another writer, or holds a writer whose longer ID also starts the name. The commit lines then keep
    another author's commits out of this writer's review.
    """
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration.fleet_repos import same_repository
    from lu_machinery.review import record_cf_verdict as recorder

    task, author = record["task_id"], f"{record.get('agent')}/{record['task_id']}"
    name = branch.partition("/")[2]
    if not branch.startswith(author) or not _TASK.fullmatch(name):
        return False

    def rival(other: dict[str, Any]) -> bool:
        return (other["task_id"] != task and other.get("mode") != "read-only"
                and (branch in (other.get("publish_branch"), other.get("worktree_branch"))
                     or (len(other["task_id"]) > len(task) and name.startswith(other["task_id"])))
                and (other.get("repository") is None or same_repository(other["repository"], repository)))

    try:
        if (_ledger_owner(repository, number) not in (None, task)
                or store.list_tasks(include_archive=True, strict=True, match_record=rival)):
            return False
        listing: Any = recorder.Request("read-commits", repo=repository, number=number)
        commits = recorder._pages(listing)
        # An unsigned merge is how GitHub updates a PR branch; the commits it brings in are listed and checked too.
        return head in {commit["sha"] for commit in commits} and all(
            set(lines) == {author} if (lines := re.findall(r"(?m)^X-Agent:[ \t]*(.*?)[ \t\r]*$", commit["commit"]["message"]))
            else len(commit["parents"]) > 1
            for commit in commits
        )
    except (OSError, ValueError, KeyError, TypeError, recorder.RecordError):
        raise Refused("relay_review_pr_unavailable") from None


def _review_child(request: Mapping[str, Any], parent: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """A review in the parent's repository, and whether this run dispatched it.

    ``review-dispatch`` checked the branch before naming this parent and run nonce. The caller must check who owns
    the PR of a review that another session dispatched. Only the PR's owner in main's ledger may wait for that review.
    """
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration.fleet_repos import same_repository

    try:
        child = store.read(request["review_task"], request.get("review_nonce"))
    except (OSError, ValueError):
        child = None
    own = (child is not None and child.get("parent_task_id") == parent["task_id"]
           and child.get("parent_run_nonce") == parent["run_nonce"])
    if (child is None or child.get("schema_version") != 2 or child.get("mode") != "read-only"
            or child.get("require_review_verdict") is not True
            or child.get("review_mode", "cross_family") != "cross_family"
            or child.get("task_id") != request["review_task"]
            or not same_repository(child.get("repository"), parent.get("repository"))
            or not child.get("review_branch")
            or (request["verb"] == "review-wait" and not own
                and _ledger_owner(str(child["repository"]), child.get("pr") or 0) != parent["task_id"])):
        raise Refused("relay_review_child_not_owned")
    return child, own


# What a refusal's text starts with: its bucket, the program, then the code itself. The rest is free text.
_REFUSAL_LEAD = re.compile(r"(?:[a-z_]+: )?(?:dispatcher: )?([a-z]+_[a-z0-9_]+): ")


def _owns_helper_ticket(parent: Mapping[str, Any], ticket: Mapping[str, Any]) -> bool:
    parent_server = (parent.get("placement") or {}).get("server")
    same_server = ticket.get("server") == parent_server if parent_server and parent_server != "main" else True
    return (ticket.get("review") is False and ticket.get("mode") == "read-only"
            and ticket.get("submitter") == parent["task_id"] and ticket.get("writer_run") == parent["run_nonce"]
            and same_server
            and ticket.get("repo") == parent.get("repo"))


def _queued_review(request: Mapping[str, Any], parent: Mapping[str, Any]) -> dict[str, Any] | None:
    """This writer's own review or helper while it waits for capacity, or once it ended without a worker. None after it started.

    The queue keeps the writer's run, and so does the hold of a start that failed before its worker. The reply holds
    only the start's own state. ``_review_child`` checks everything else once the review runs.
    """
    from lu_machinery.dispatcher import queue, store
    from lu_machinery.orchestration.dispatch_admission import is_unspawned_terminal_record

    task, nonce = request["review_task"], request.get("review_nonce")
    try:
        ticket = queue.waiting(task, nonce)
        if ticket is not None:
            if not ticket.get("review") and not _owns_helper_ticket(parent, ticket):
                return None
            found = queue.view(ticket)
        else:
            found = store.read_for_wait(task, nonce) or {}  # also after the same ID was used again
            found = {**found, **(found.get("admission_queue") or {})}
    except (OSError, ValueError):
        return None
    # Older, already settled review tickets kept only the writer nonce. Helpers always have both fields.
    legacy_review = "admission_queue" in found and "submitter" not in found and bool(found.get("pr"))
    own = (found.get("writer_run") == parent["run_nonce"]
           and (found.get("submitter") == parent["task_id"] or legacy_review)) or (
        is_unspawned_terminal_record(found) and found.get("parent_task_id") == parent["task_id"]
        and found.get("parent_run_nonce") == parent["run_nonce"])
    if not own:
        return None
    if display_status(found) in {"failed", "crashed", NEVER_STARTED}:
        found["refusal_reason"] = _never_ran_because(found)
    found["limits"] = [code for code in found.get("limits") or () if isinstance(code, str) and _SAFE_DEFER_CODE.fullmatch(code)]
    return found


def _never_ran_because(record: Mapping[str, Any]) -> str:
    """The code of what ended a start before its provider ran. The free text beside it stays on main."""
    bucket, lead = record.get("never_started_reason"), _REFUSAL_LEAD.match(str(record.get("error") or ""))
    # ``refusal_reason`` is the last try's: what ended the wait, such as ``queue_waiter_lost``, comes before it.
    codes = (lead[1] if lead and lead[1] != bucket else None, record.get("refusal_reason"), record.get("returncode_reason"), bucket)
    # A supervisor that died, or stopped on an error without a code, leaves none of them.
    ended = "worker_process_dead" if record["status"] == "crashed" else "provider_start_not_recorded"
    return next((code for code in codes if isinstance(code, str) and _SAFE_REFUSAL_CODE.fullmatch(code)), ended)


def _await_review(request: dict[str, Any], authorized: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Spend a ``review-wait``'s time limit, and return the request that is then to be answered at once.

    The writer's record lock is held only to see who asks: a queued review takes it to start (``Submission.writer_held``)
    and the writer's settlement needs it. The answer checks everything again under the lock.
    """
    timeout = min(request.get("timeout") or 0, TURN_WAIT_MAX_TIMEOUT_S)
    if request["verb"] != "review-wait" or timeout <= 0:  # 0 would wait without a limit
        return request

    from lu_machinery.dispatcher import store, verdict_record, worker

    with suppress(Refused, OSError, ValueError, subprocess.SubprocessError):  # the answer meets the same error and names it
        with store.task_state_lock(store.record_path(request["task"])):
            record = authorized()
            if request["nonce"] != record.get("run_nonce"):
                return request
            review = _queued_review(request, record) or _own_helper(request, record) or _review_child(request, record)[0]
        if review["status"] == "queued" or review["status"] in store.ACTIVE or verdict_record.unfinished(review):
            worker.wait(review["task_id"], review["run_nonce"], timeout)  # follows it from the queue to its recorded verdict
    return {key: value for key, value in request.items() if key != "timeout"}


def queued_writer(ticket: Mapping[str, Any]) -> dict[str, Any]:
    """The record of the run that asked for this start. Refuses once that run has ended."""
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration.dead_worker_state import worker_liveness

    try:
        record = store.read(ticket["submitter"], ticket["writer_run"])
    except (OSError, ValueError):
        raise ValueError("queued_review_writer_ended: the run that asked for this review is not the current one") from None
    if (record is None or record["status"] not in store.ACTIVE or record.get("settling_at")
            or worker_liveness(record) is False):
        raise ValueError("queued_review_writer_ended: the run that asked for this review has ended")
    return record


def check_queued_writer(ticket: Mapping[str, Any]) -> None:
    """Main checked the writer at submission. Refuse the start if a new request would now be refused.

    The dispatch checks the PR's state and head again itself.
    """
    from lu_machinery.orchestration.fleet_repos import ascii_repo_slug

    record = queued_writer(ticket)
    if ticket.get("review") is False:
        if record.get("mode") != "workspace-write" or "orchestrator" in record or not _owns_helper_ticket(record, ticket):
            raise ValueError("queued_helper_not_owned: the writer no longer owns this start")
        return
    repository = ascii_repo_slug(record.get("repository"), strip=False)
    branch, number, head = ticket["branch"], ticket["pr"], ticket["pinned_head"]
    try:
        owner = _ledger_owner(repository, number) if repository is not None else None
        own = (owner == record["task_id"] if owner
               else record.get("pr") in (None, number)
               if branch == (record.get("publish_branch") or record.get("worktree_branch"))
               else repository is not None and _owns_branch(record, repository, number, head, branch))
    except Refused as exc:
        raise ValueError(f"queued_review_writer_unverified: {exc.code}") from None
    if not own:
        raise ValueError("queued_review_not_owned: the pull request is no longer this writer's")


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


@contextmanager
def _login_bin_path() -> Iterator[None]:
    """Augment ``PATH`` with login install dirs so SSH forced commands find provider CLIs as a local dispatch does."""
    from lu_machinery.agent_runtime.binary_resolve import augment_path_for_login_bins

    previous = os.environ.get("PATH")
    os.environ["PATH"] = augment_path_for_login_bins(os.defpath if previous is None else previous)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = previous


def _reply_pipe_closed(caller: TextIO | None) -> bool:
    """Linux reports POLLERR on a pipe writer with no readers, even when the pipe is full.

    Only trust sshd's anonymous pipe. A named FIFO can acquire another reader.
    Request EOF is normal (ssh -n), and an unknown transport must still get its reply.
    """
    if sys.platform != "linux" or type(caller) is not io.TextIOWrapper:
        return False
    try:
        fd = caller.fileno()
        if os.readlink(f"/proc/self/fd/{fd}") != f"pipe:[{os.fstat(fd).st_ino}]":
            return False
        poll = select.poll()
        poll.register(fd, 0)
        return poll.poll(0) == [(fd, select.POLLERR)]
    except (OSError, ValueError):
        return False


def _review_operation(request: dict[str, Any], record: dict[str, Any], body: str, *,
                      local_brief: tuple[str, str] | None = None, caller: TextIO | None = None) -> int:
    from lu_machinery.dispatcher import store
    from lu_machinery.dispatcher.ownership import in_pr_scope
    from lu_machinery.orchestration import pr_ownership
    from lu_machinery.orchestration.fleet_repos import (
        FleetRepoError,
        ascii_repo_slug,
        resolve_active_fleet_repo,
        same_repository,
    )

    verb = request["verb"]
    repo = record.get("repo")
    repository = ascii_repo_slug(record.get("repository"), strip=False)
    recorded = record.get("publish_branch") or record.get("worktree_branch")
    if (record.get("mode") != "workspace-write" or request["nonce"] != record.get("run_nonce")
            or request["task"] != record.get("task_id")):
        raise Refused("relay_review_parent_mismatch")
    if not repository or not isinstance(repo, str) or not repo or not isinstance(recorded, str) or not recorded:
        raise Refused("relay_review_parent_unbound")
    child, own = None, False
    if verb == "review-wait" and (queued := _queued_review(request, record)) is not None:
        reply = {key: queued.get(key) for key in (
            "task_id", "run_nonce", "status", "agent", "model", "limits", "position", "refusal_reason")}
        if display_status(queued) == NEVER_STARTED:
            reply["display_status"] = NEVER_STARTED
        print(json.dumps(reply))
        return 124 if queued["status"] == "queued" else 1
    if verb == "review-wait" and (helper := _own_helper(request, record)) is not None:
        from lu_machinery.dispatcher import worker

        # The wait was outside the lock. Read the result only after rechecking both runs.
        summary = _child_summary(helper)
        summary.pop("result", None)
        if request.get("reply", True) and helper["status"] == "done":
            summary.update(worker._own_child_reply(helper, request.get("review_nonce")))
        code = 124 if helper["status"] in store.ACTIVE else int(helper["status"] != "done")
        return _emit_json_bounded(summary, code=code)
    if verb in {"review-wait", "review-record", "review-finding"}:
        child, own = _review_child(request, record)
    number, head = (child.get("pr"), child.get("pinned_head")) if child else (request.get("pr"), request["head"])
    if number is None and child is None and verb == "review-resolve":
        from lu_machinery.review import record_cf_verdict as recorder

        try:
            number = recorder._pr(repository, request.get("branch", recorded), None)["number"]
        except (OSError, ValueError, KeyError, recorder.RecordError):
            raise Refused("relay_review_pr_unavailable") from None
    if type(number) is not int or number <= 0 or request.get("pr", number) != number:
        raise Refused("relay_review_pr_mismatch")
    if not isinstance(head, str) or not _HEAD.fullmatch(head):
        raise Refused("relay_review_head_unavailable")
    _review_receipt(record, verb, number, head)
    if "repo" in request and request["repo"] != repo and not same_repository(request["repo"], repository):
        raise Refused("relay_review_cross_repository")
    try:
        active = resolve_active_fleet_repo(repo).active_github
    except (OSError, FleetRepoError):
        raise Refused("relay_review_repository_unavailable") from None
    if not same_repository(active, repository):
        raise Refused("relay_review_cross_repository")
    # A reply is authorized against the forge head after the wait (``_await_review``), so a
    # worker finishing during a push cannot expose a stale result.
    try:
        fields = "number,state,headRefOid,headRefName,isCrossRepository"
        if verb == "pr-accept":
            fields += ",commits"
        pr = pr_ownership._gh_pr(repository, number, fields=fields)
    except (OSError, subprocess.SubprocessError, pr_ownership.OwnershipError):
        raise Refused("relay_review_pr_unavailable") from None
    if pr.get("number") != number:
        raise Refused("relay_review_pr_mismatch")
    if pr.get("isCrossRepository") is not False:
        raise Refused("relay_review_cross_repository")
    if pr.get("state") != "OPEN":
        raise Refused("relay_review_pr_not_open")
    branch = pr.get("headRefName")
    if not isinstance(branch, str) or branch != (child["review_branch"] if child else request.get("branch", branch)):
        raise Refused("relay_review_branch_mismatch")
    # A finding labels the child's published rejection on its reviewed head.
    # The recorder verifies that prior publication when the PR advances. A record at a moved head is the
    # recorder's decision too: it carries an approval over one clean update from the default branch (#3319).
    if verb not in {"review-finding", "review-record"} and pr.get("headRefOid") != head:
        raise Refused("relay_review_head_moved")
    # Main's ownership ledger decides who acts on the PR, whatever its branch is called. A PR it gives to no task
    # belongs to the writer of its branch, and a review to the run that ordered it.
    owner = _ledger_owner(repository, number)
    held = owner == record["task_id"]
    if branch == recorded and not held and record.get("pr") not in (None, number):
        raise Refused("relay_review_pr_mismatch")
    if verb == "pr-accept":
        allowed = held or branch == recorded or in_pr_scope(record, number)
    elif owner:
        allowed = held or (own and verb == "review-wait")  # a run may always read the review it ordered
    elif own:
        allowed = True
    elif branch == recorded:
        # Dispatch records a takeover's publish branch before the task accepts the PR, so only its own worktree
        # branch or the ledger lets it act on a review that another session ordered.
        allowed = child is None or (owner is None and branch == record.get("worktree_branch"))
    else:
        allowed = _owns_branch(record, repository, number, pr["headRefOid"], branch)
    if not allowed:
        raise Refused("relay_review_branch_mismatch")
    # The other labels dispute the reviewer's finding: they stay with the session that ordered the review, or move with the PR.
    if verb == "review-finding" and not (own or held) and request["label"] != "fixed":
        raise Refused("relay_review_label_not_owned")

    if local_brief is None and verb != "review-wait":
        # SSH can read task state without a shell's product and sibling checkout settings.
        # Only the authority's binding supplies those roots, after verifying the task and PR.
        _configure_authority_host_context("relay_review_host_context_unavailable")

    if verb == "review-wait":
        if child is None:
            raise Refused("relay_review_child_not_owned")
        return _review_reply(child, include_result=request.get("reply", True))

    from lu_machinery.dispatcher import git

    root, _ = git.resolve_repo(repo)
    with chdir(root), _login_bin_path():
        if verb == "pr-accept":
            try:
                receipt = pr_ownership.accept_task_pr(repository, number, pr, record["task_id"])
            except pr_ownership.OwnershipError as exc:
                raise Refused(exc.code or "relay_pr_ownership_refused") from None
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                raise Refused("relay_pr_ownership_unavailable") from None
            print(json.dumps(receipt))
            return 0
        if verb == "review-resolve":
            from lu_machinery.review import closeout_cli

            model = _review_author(request, record)
            # Only the standalone preview, after authorization and the durable request receipt.
            # Dispatch's own route check must always run, even if its announcements cannot be delivered.
            if _reply_pipe_closed(caller):
                return EXIT_REFUSED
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
                _require_resolved_route(request, record, repo, repository, number, head, digest)
            elif "provider" in request:  # it names the account that pays: only the resolver chooses one (#3162)
                _require_resolved_route(
                    request, record, repo, repository, number, head, hashlib.sha256(body.encode()).hexdigest())
            return _dispatch_review(request, record, body, repo, number, head, branch)
        from lu_machinery.review import record_cf_verdict as recorder

        if verb == "review-budget":
            args = ["--repository", repository, "--pr", str(number)]
            if "profile" in request:
                args.append(f"--review-profile={request['profile']}")
            return recorder.budget_check_main(args, head=head)
        if child is None:
            raise Refused("relay_review_child_not_owned")
        args = [f"--task-id={child['task_id']}", f"--pr={number}"]
        if verb == "review-finding":
            args = ["finding-outcome", *args, f"--label={request['label']}"]
            if "finding" in request:
                args.append(f"--finding={request['finding']}")
            if "finding_class" in request:
                args.append(f"--finding-class={request['finding_class']}")
            if body:
                args.append(f"--evidence={body}")
            return int(recorder.main(args))
        if child.get("status") != "done" or not _has_sealed_digest(child):
            raise Refused("relay_review_reply_unsealed")
        if not own:
            verdict = None
            with suppress(recorder.RecordError):  # the recorder below refuses such a reply with its own reason
                verdict = recorder._item_judgments_or_review_verdict(*recorder._task(child["task_id"], store.tasks_dir()))
            # It may be a capability failure, which the CTO can classify only while the reply is unpublished.
            if verdict == ("BLOCKED", 0):
                raise Refused("relay_review_blocked_without_findings")
        return int(recorder.main([*args, "--review-mode=cross_family"]))


def _review_author(request: Mapping[str, Any], record: Mapping[str, Any]) -> str:
    """The author the request names, else the task's own model.

    It only adds an author: the resolver, admission and the verdict recorder read every author family from the
    PR's commits. A seat of a two-family change needs an author outside its own family, often not this task.
    """
    model = request.get("author_model", record.get("model"))
    if not isinstance(model, str) or not model:
        raise Refused("relay_review_author_unknown")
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


def _require_resolved_route(request: Mapping[str, Any], record: Mapping[str, Any], repo: str, repository: str,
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
    seats = [selected] if isinstance(selected := receipt.get("selected"), dict) else receipt.get("quorum") or []
    if code or not seats:
        raise Refused("relay_review_resolution_unavailable")

    def picks(seat: Mapping[str, Any]) -> bool:
        words = shlex.split(seat["invocation"]) if isinstance(seat.get("invocation"), str) else []
        if "dispatch" not in words:
            raise Refused("relay_review_resolution_unavailable")
        picked = vars(cli.build_parser().parse_args(words[words.index("dispatch"):]))
        # Claude's resolver judges the account in the request, even when the catalog invocation omits that flag.
        return (all(picked[key] == request.get(key) for key in (
                    "agent", "model", "effort", "codex_account", "agy_account", "provider"))
                and picked["claude_account"] in (None, request.get("claude_account")))

    if not any(picks(seat) for seat in seats):
        raise Refused("relay_review_route_changed")
    _review_receipt(record, "review-resolved", pr, head, brief_sha256=brief_sha256, resolver=receipt)


def turn_wait(args: argparse.Namespace) -> int:
    """Preserve dispatcher wait semantics over bounded relay calls. Only a child timeout resumes the wait."""
    deadline = time.monotonic() + args.timeout if args.timeout else None
    while True:
        seconds = float(TURN_WAIT_MAX_TIMEOUT_S)
        if deadline is not None:
            seconds = min(seconds, max(0.0, deadline - time.monotonic()))
        with redirect_stdout(io.StringIO()) as out:
            code = coordinator_forward("turn-wait", {
                "child_task": args.task_id, "child_nonce": args.run_nonce, "reply": bool(args.reply), "timeout": seconds,
            })
        if code != 124 or (deadline is not None and time.monotonic() >= deadline):
            sys.stdout.write(out.getvalue())
            return code


def turn_dispatch(args: argparse.Namespace, broker: str | None) -> int:
    """Translate a projected turn's CLI request to the same bounded fields as a peer turn."""
    import uuid

    from lu_machinery.dispatcher import write_boundary

    fields = {}
    for key, value in vars(args).items():
        if key in {"command", "worktree", "prompt", "prompt_file"} or value is None or value is False or value == []:
            continue
        if key not in _COORDINATOR_DISPATCH_FIELDS:
            raise ValueError(f"relay_turn_option_unsupported: --{key.replace('_', '-')}")
        fields[key] = value
    if args.worktree not in (None, "") or (args.prompt is None) == (args.prompt_file is None):
        raise ValueError("relay_turn_options_unsupported: provide one prompt and no explicit worktree path")
    fields["idempotency_key"] = args.task_id or uuid.uuid4().hex
    body = _caller_brief(args)
    if broker:
        result = write_boundary.broker_call("turn-dispatch", {"fields": fields, "body": body}, path=broker)
        sys.stderr.write(result["stderr"])
        code, output = int(result["returncode"]), result["stdout"]
    else:
        with redirect_stdout(io.StringIO()) as out:
            code = coordinator_forward("turn-dispatch", fields, body)
        output = out.getvalue()
    return _print_started(args, code, output)


def _caller_brief(args: argparse.Namespace) -> str:
    """The brief as text, read with the caller's own rights. The host never opens a path that a caller names."""
    if args.prompt == "-" or args.prompt_file == "-":
        raw = sys.stdin.buffer.read(BODY_MAX_BYTES + 1)
    elif args.prompt is not None:
        raw = args.prompt.encode()
    else:
        with Path(args.prompt_file).open("rb") as stream:
            raw = stream.read(BODY_MAX_BYTES + 1)
    if len(raw) > BODY_MAX_BYTES:
        raise ValueError("relay_body_too_large")
    return raw.decode()


def _print_started(args: argparse.Namespace, code: int, output: str) -> int:
    """Print the started child as a direct dispatch does, or the host's refusal or dry-run answer as it came."""
    if code or args.dry_run:
        sys.stdout.write(output)
        return code
    reply = json_depth.loads(output, max_depth=8)
    if (not isinstance(reply, dict) or not isinstance(task_id := reply.get("task_id"), str)
            or not _TASK.fullmatch(task_id)
            or (args.task_id and task_id != args.task_id and not reply.get("joined"))
            or not isinstance(nonce := reply.get("run_nonce"), str) or not _NONCE.fullmatch(nonce)):
        raise ValueError("relay_turn_dispatch_invalid_reply")
    print(task_id, nonce, sep="\n")
    return 0


def helper_dispatch(args: argparse.Namespace, defaults: Mapping[str, Any], broker: str | None) -> int:
    """Ask the authority to start a read-only helper of this writer. The host decides on every option (#3170).

    ``defaults`` are the parser's own values, so only what the caller set is sent and nothing is dropped silently.
    """
    from lu_machinery.dispatcher import write_boundary

    if (args.prompt is None) == (args.prompt_file is None):
        raise ValueError("provide exactly one of --prompt or --prompt-file")
    given = {key: value for key, value in vars(args).items()
             if key not in {"command", "prompt", "prompt_file", "no_queue"}
             and (key in {"agent", "model", "mode"} or value != defaults.get(key))
             and not (key == "worktree" and value == "")}
    if getattr(args, "no_queue", False):
        given["no_queue"] = True
    if broker is None:
        code, output = review_call("helper-dispatch", {"fields": given}, _caller_brief(args))
        return _print_started(args, code, output)
    result = write_boundary.broker_call("helper-dispatch", {"fields": given, "body": _caller_brief(args)}, path=broker)
    sys.stderr.write(result["stderr"])
    return _print_started(args, int(result["returncode"]), result["stdout"])


def local_review_main(argv: Sequence[str]) -> int:
    """Run one request from the launch-bound local AGY broker in its own host process."""
    from lu_machinery.dispatcher import ownership, placement, store
    from lu_machinery.telemetry import emit

    task, nonce, verb = argv
    try:
        if (verb not in {"review-dispatch", "review-wait", "helper-dispatch", "turn-dispatch", "turn-cancel"}
                or os.environ.get(ownership.TASK_ID_ENV) != task):
            raise Refused("relay_review_parent_mismatch")
        if verb in {"turn-dispatch", "helper-dispatch"}:
            # Only the prompt crosses as text. Never resolve a sandbox caller's prompt path on the host.
            from lu_machinery.dispatcher.write_boundary import _MAX_REQUEST

            data = sys.stdin.buffer.read(_MAX_REQUEST + 1)
            if len(data) > _MAX_REQUEST:
                raise Refused("relay_request_invalid")
            payload = json_depth.loads(data, max_depth=8)
            if not isinstance(payload, dict) or set(payload) != {"fields", "body"}:
                raise Refused("relay_request_invalid")
            fields, body = payload["fields"], payload["body"]
            if not isinstance(body, str) or len(body.encode()) > BODY_MAX_BYTES:
                raise Refused("relay_body_invalid")
            if verb == "helper-dispatch":
                return _helper_dispatch(task, nonce, fields, body)
            if not isinstance(fields, dict) or not fields.keys() <= _COORDINATOR_DISPATCH_FIELDS:
                raise Refused("relay_request_invalid")
            request = parse_request(json.dumps({**fields, "task": task, "nonce": nonce, "verb": verb}))
            return _coordinator_turn_dispatch(None, request, body)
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
        if verb == "turn-cancel":
            return _coordinator_turn_cancel(None, _local_agy_turn(task, nonce), request)
        if verb == "review-wait" and _own_helper(request, parent := _helper_parent(task, nonce)) is not None:
            return _coordinator_turn_wait(parent, {
                "child_task": request["review_task"], "child_nonce": request.get("review_nonce"),
                "timeout": min(request.get("timeout") or 0, TURN_WAIT_MAX_TIMEOUT_S), "reply": request.get("reply", True),
            })
        request = _await_review(request, lambda: store.read(task, nonce) or {})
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
        return _refusal("relay_helper_operation_unavailable" if verb == "helper-dispatch"
                        else "relay_review_operation_unavailable")


class _Relayed(io.StringIO):
    """Collected output, except that a flush sends what is there to the caller at once.

    Only the dispatcher's announcement flushes, so a peer has its review's nonce before the slow launch steps (#3320).
    """

    def __init__(self, caller: TextIO) -> None:
        super().__init__()
        self._caller = caller

    def flush(self) -> None:
        text = self.getvalue()
        self.seek(0)
        self.truncate()
        self._caller.write(text)
        self._caller.flush()

    def fileno(self) -> int:
        return self._caller.fileno()  # what the announcement points at the null device when the caller is gone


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
    for key in ("agent", "model", "effort", "job_kind", "risk", "hard_timeout", "silence_timeout", *_ACCOUNT_FLAGS,
                "provider", "app_shows"):
        if key in request:
            argv.append(f"--{key.replace('_', '-')}={request[key]}")
    for key in ("owned_path", "subject_seat", "subject_family"):
        argv.extend(f"--{key.replace('_', '-')}={item}" for item in request.get(key, ()))
    if "review_task" in request:
        argv.append(f"--task-id={request['review_task']}")
    for key in ("dry_run", "no_queue"):
        if request.get(key):
            argv.append(f"--{key.replace('_', '-')}")
    out, err = _Relayed(sys.stdout), io.StringIO()
    refusals: list[cli.DispatchRefusal] = []
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, initialize_process=True, refusal_out=refusals, writer_run=record["run_nonce"])
    if code != 0:
        reason, details = _dispatch_refusal_payload(refusals[0] if refusals else None)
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
_SAFE_REFUSAL_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,63}")
_SAFE_DEFER_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _dispatch_refusal_payload(
    refusal: object, *, default_code: str = "relay_review_dispatch_refused",
) -> tuple[str, dict[str, Any]]:
    """Validate the dispatcher's typed refusal before sending it across the relay boundary.

    Never reads stderr or forwards host paths, account labels, or free error text.
    """
    code = getattr(refusal, "code", None)
    if not isinstance(code, str) or not _SAFE_REFUSAL_CODE.fullmatch(code):
        return default_code, {}
    details: dict[str, Any] = {}
    defer = getattr(refusal, "defer", None)
    if isinstance(defer, str) and _SAFE_DEFER_CODE.fullmatch(defer):
        details["defer"] = defer
    retry_after_s = getattr(refusal, "retry_after_s", None)
    if type(retry_after_s) is int and 1 <= retry_after_s <= _MAX_RETRY_AFTER_S:
        details["retry_after_s"] = retry_after_s
    return code, details


_CHILD_SUMMARY_FIELDS = (
    "task_id", "run_nonce", "status", "agent", "provider", "model",
    "resolved_model", "resolved_model_known", "effort", "mode",
    "repo", "repository", "parent_task_id", "parent_run_nonce", "parent_stream",
    "started_at", "finished_at", "duration_s", "returncode",
    "head_sha", "remote_head_sha", "commits_ahead", "push_state",
    "publish_branch", "worktree_branch", "review_branch", "pinned_head", "pr",
    "delivery_pr", "delivery_merge_sha",
    "worktree_disposition", "result_sha256", "usage", "result",
)
_CHILD_REASON_CODE_FIELDS = (
    "error", "never_started_reason", "refusal_reason",
    "worktree_disposition_reason", "closeout_missing_reason", "result_unavailable",
)
_STAGE_RECEIPT_FIELDS = (
    "schema", "status", "source_task_id", "source_run_nonce",
    "target_task_id", "target_run_nonce", "relative_path", "bytes", "sha256",
)
_COORD_ENV_STRIP = (
    RELAY_ENV, "LU_PLACED_LAUNCH", "LU_PLACED_WORKTREE",
    "LU_WRITE_BOUNDARY_BROKER", "LU_AGY_REVIEW_BROKER",
    "SESSION_SEAT", "SESSION_HANDOFF_AGENT",
)
_HANDOFF_ERROR_CODES = frozenset({
    "handoff_receipt_conflict",
    "handoff_receipt_refused",
    "orchestrator_handoff_note_missing",
    "orchestrator_handoff_note_reused",
    "orchestrator_handoff_note_wrong_lane",
    "orchestrator_handoff_note_wrong_kind",
    "orchestrator_handoff_note_invalid",
    "orchestrator_handoff_note_unverified",
    "orchestrator_handoff_note_future",
})


def _placed_coordinator_record(task: str, nonce: str, server: str) -> tuple[dict[str, Any], str]:
    """Return ``(record, stream)`` only when ``task``/``nonce`` is an active placed coordinator turn on ``server``."""
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

    record = _placed_record(task, server)
    if record.get("schema_version") != 2 or record.get("task_id") != task:
        raise Refused("relay_coordinator_not_authorized")
    if record.get("run_nonce") != nonce:
        raise Refused("relay_coordinator_nonce_mismatch")
    try:
        stream = orchestrator_stream(record)
    except ValueError:
        stream = None
    if stream is None:
        raise Refused("relay_coordinator_not_authorized")
    return record, stream


def _coordinator_child(
    child_task: str, child_nonce: str | None, parent: Mapping[str, Any], *, allow_history: bool,
) -> dict[str, Any]:
    """Return ``child_task`` only when it belongs to ``parent``'s exact ``(task_id, run_nonce)``."""
    from lu_machinery.dispatcher import store

    try:
        child = (
            store.read_for_wait(child_task, child_nonce)
            if allow_history
            else store.read(child_task, child_nonce)
        )
    except (OSError, ValueError):
        child = None
    if (not isinstance(child, dict) or child.get("schema_version") != 2
            or child.get("task_id") != child_task
            or (child_nonce is not None and child.get("run_nonce") != child_nonce)):
        raise Refused("relay_child_not_owned")
    owned_direct = (
        child.get("parent_task_id") == parent["task_id"]
        and child.get("parent_run_nonce") == parent["run_nonce"]
    )
    aq = child.get("admission_queue") if isinstance(child.get("admission_queue"), dict) else None
    owned_unstarted = (
        allow_history
        and aq is not None
        and child.get("pid") is None
        and aq.get("submitter") == parent["task_id"]
        and aq.get("turn") == parent["run_nonce"]
    )
    if not (owned_direct or owned_unstarted):
        raise Refused("relay_child_not_owned")
    return child


def _safe_reason_code(value: object) -> str | None:
    """Return only a leading validated refusal/error code (before ':'), never free text or host paths."""
    if not isinstance(value, str) or not value:
        return None
    lead = value.split(":", 1)[0].strip()
    return lead if _SAFE_REFUSAL_CODE.fullmatch(lead) else None


def _child_summary(child: Mapping[str, Any]) -> dict[str, Any]:
    """Path-free projection of an owned child record across the peer relay boundary."""
    summary: dict[str, Any] = {key: child[key] for key in _CHILD_SUMMARY_FIELDS if key in child}
    for key in _CHILD_REASON_CODE_FIELDS:
        if key in child:
            summary[key] = _safe_reason_code(child[key])
    closeout = child.get("closeout")
    if isinstance(closeout, dict):
        summary["closeout"] = {
            key: closeout[key]
            for key in ("returncode", "residue_free", "status")
            if key in closeout
        }
    return with_display_status(summary)


def _emit_json_bounded(payload: Mapping[str, Any], *, code: int = 0) -> int:
    output = json.dumps(payload) + "\n"
    if len(output.encode("utf-8")) > REPLY_MAX_BYTES:
        raise Refused("relay_reply_too_large")
    sys.stdout.write(output)
    return code


def _set_environment(values: Mapping[str, str | None]) -> None:
    """Set each variable of this process; ``None`` removes it."""
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@contextmanager
def _coordinator_env(record: Mapping[str, Any]) -> Iterator[None]:
    """Bind main's in-process environment to the verified coordinator run without peer/CTO markers."""
    from lu_machinery.dispatcher.ownership import TASK_ID_ENV
    from lu_machinery.telemetry import emit

    managed = (TASK_ID_ENV, "LU_INBOX_WORKER", emit.TRACEPARENT_ENV, *_COORD_ENV_STRIP)
    saved = {name: os.environ.get(name) for name in managed}
    for name in _COORD_ENV_STRIP:
        os.environ.pop(name, None)
    os.environ[TASK_ID_ENV] = str(record["task_id"])
    os.environ["LU_INBOX_WORKER"] = f"{record['task_id']}-{record['run_nonce']}"
    span = emit.trace_of(record)
    if span is not None:
        os.environ[emit.TRACEPARENT_ENV] = emit.traceparent(span)
    else:
        os.environ.pop(emit.TRACEPARENT_ENV, None)
    try:
        yield
    finally:
        _set_environment(saved)


def _coordinator_dispatch_fingerprint(request: Mapping[str, Any], body: str) -> str:
    payload = {
        "fields": {key: value for key, value in request.items() if key not in {"verb", "task", "nonce", "job_kind", "app_shows"}},
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _coordinator_dispatch_argv(request: Mapping[str, Any], body: str, *, child_task_id: str | None) -> list[str]:
    argv = [
        "dispatch",
        "--worktree",
        f"--agent={request['agent']}",
        f"--model={request['model']}",
        f"--mode={request['mode']}",
        f"--prompt={body}",
    ]
    if child_task_id is not None:
        argv.append(f"--task-id={child_task_id}")
    for key in (
        "effort", "job_kind", "repo", "base", "branch", "pinned_head", "expected_head", "pr",
        "hard_timeout", "silence_timeout", "initial_response_timeout",
        *_ACCOUNT_FLAGS, "account_reason", "pace_override", "provider", "data_class", "max_budget_usd", "max_tokens",
        "research_role", "research_task_family", "research_track", "language_lane",
        "review_profile", "risk", "review_author_model", "review_mode",
        "task_card", "advisory_task", "advisory_role", "advisory_binding",
        "trial_role", "trial_qualified_task", "advisor", "contributor_mode", "server", "rules", "app_shows",
    ):
        if key in request:
            argv.append(f"--{key.replace('_', '-')}={request[key]}")
    for key in (
        "owned_path", "research_owned_path", "sparse_include", "subject_seat",
        "subject_family", "allow_open_dependency", "input_from_task", "read_path",
    ):
        for item in request.get(key, ()):
            argv.append(f"--{key.replace('_', '-')}={item}")
    for key in ("full_checkout", "refuse_on_overlap", "require_review_verdict", "dry_run", "no_queue"):
        if request.get(key):
            argv.append(f"--{key.replace('_', '-')}")
    return argv


def _local_agy_turn(task: str, nonce: str) -> dict[str, Any]:
    """Revalidate the launcher's own turn on the host. A client cannot supply the broker binding."""
    from lu_machinery.dispatcher import placement, store
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream
    from lu_machinery.telemetry import emit

    record = store.read(task, nonce)
    if (not record or record.get("schema_version") != 2 or record.get("task_id") != task
            or record.get("run_nonce") != nonce or record.get("status") != "running" or record.get("settling_at")
            or record.get("agent") != "agy" or record.get("agy_account") != "b"
            or record.get("mode") != "workspace-write" or not placement.is_local_task(record)
            or orchestrator_stream(record) is None or os.environ.get("LU_INBOX_WORKER") != f"{task}-{nonce}"):
        raise Refused("relay_coordinator_not_authorized")
    emit.check_traceparent(os.environ, record)
    return record


def _coordinator_turn_dispatch(server: str | None, request: Mapping[str, Any], body: str) -> int:
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration import dispatch_admission

    if not body.strip() or body == "-":
        raise Refused("relay_dispatch_prompt_missing")
    if "\x00" in body:
        raise Refused("relay_body_invalid")
    task, nonce, key = request["task"], request["nonce"], request["idempotency_key"]
    fingerprint = _coordinator_dispatch_fingerprint(request, body)
    is_review = dispatch_admission.is_read_only_review(request)

    def owner() -> dict[str, Any]:
        if server is None:  # local AGY broker only, never the SSH entry point
            return _local_agy_turn(task, nonce)
        return _placed_coordinator_record(task, nonce, server)[0]

    requested_id = request.get("task_id")
    if "continue_task" in request:
        source = _coordinator_child(request["continue_task"], None, owner(), allow_history=False)
        requested_id = f"resume-{_token(source.get('run_nonce'), _NONCE)}"
        is_review = dispatch_admission.is_read_only_review(source)

    def _cap_and_count() -> tuple[int, int]:
        from lu_machinery.dispatcher import queue

        try:
            limits = dispatch_admission.load_thresholds()
            cap = limits.max_review_children_per_turn if is_review else limits.max_children_per_turn
            if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
                raise ValueError("invalid turn child cap")
            live = dispatch_admission.count_turn_children(store.tasks_dir(), task, nonce, review=is_review)
            queued = sum(
                1
                for ticket in queue.tickets()
                if ticket.get("submitter") == task
                and ticket.get("turn") == nonce
                and bool(ticket.get("review")) is is_review
                and not ticket.get("cancelling")
                and queue._own_record(ticket) is None
                and queue._alive(ticket)
            )
        except (AttributeError, OSError, ValueError):
            raise Refused("turn_child_cap_unknown") from None
        return cap, live + queued

    return _start_relayed_child(
        task, nonce, key, fingerprint, requested_id,
        owner=owner, cap_and_count=lambda _parent: _cap_and_count(),
        argv_for=lambda child: (["continue", request["continue_task"], f"--source-run={source['run_nonce']}",
                                  f"--message-text={body}", *(["--app-shows=state"] if "app_shows" in request else [])]
                                if "continue_task" in request else _coordinator_dispatch_argv(request, body, child_task_id=child)),
        dry_run=bool(request.get("dry_run")), is_review=is_review,
        cap_code="turn_review_child_cap" if is_review else "turn_child_cap", refused_code="relay_turn_dispatch_refused",
        asks_state="app_shows" in request,
    )


def _start_relayed_child(
    task: str, nonce: str, key: str, fingerprint: str, requested_task_id: str | None, *,
    owner: Callable[[], dict[str, Any]], cap_and_count: Callable[[dict[str, Any]], tuple[int, int]],
    writer_run: str | None = None,
    argv_for: Callable[[str | None], list[str]], dry_run: bool, is_review: bool, cap_code: str, refused_code: str,
    asks_state: bool = False,
) -> int:
    """Start one child of ``task``'s exact run, at most once for ``key`` and never beyond the cap.

    ``owner`` authorizes the parent and ``cap_and_count`` gives its cap and the children that already count. Both
    run again under the parent's lock, which also holds the reservation, so parallel requests cannot pass together.
    """
    from lu_machinery.dispatcher import cli as dispatcher_cli
    from lu_machinery.dispatcher import store

    parent_path = store.record_path(task)

    if dry_run:
        record = owner()
        cap, live = cap_and_count(record)
        try:
            pending = store.count_pending_relayed_dispatches(task, nonce, review_slot=is_review)
        except (OSError, ValueError):
            raise Refused("relay_dispatch_ledger_unavailable") from None
        if live + pending >= cap:
            raise Refused(cap_code)
        argv = argv_for(requested_task_id)
        out, err = io.StringIO(), io.StringIO()
        refusals: list[dispatcher_cli.DispatchRefusal] = []
        with _coordinator_env(record), _login_bin_path(), redirect_stdout(out), redirect_stderr(err):
            code = dispatcher_cli.main(argv, initialize_process=True, refusal_out=refusals)
        if code != 0:
            reason, details = _dispatch_refusal_payload(
                refusals[0] if refusals else None, default_code=refused_code,
            )
            raise Refused(reason, **details)
        return _emit_json_bounded({"admitted": True, "dry_run": True, "idempotency_key": key})

    def _reserve() -> tuple[dict[str, Any], dict[str, Any]]:
        with store.task_state_lock(parent_path):
            current = owner()
            cap, live = cap_and_count(current)
            try:
                reservation = store.reserve_relayed_dispatch(
                    task, nonce, key, fingerprint,
                    requested_child_task_id=requested_task_id,
                    cap=cap,
                    live_child_count=live,
                    review_slot=is_review,
                )
            except store.RefusalError:  # the reservation has one typed refusal: the cap is reached
                raise Refused(cap_code) from None
            except store.TaskRecordError:
                raise Refused("relay_dispatch_ledger_unavailable") from None
            except ValueError as exc:
                code_name = str(exc)
                if _SAFE_REFUSAL_CODE.fullmatch(code_name):
                    raise Refused(code_name) from None
                raise Refused("relay_request_invalid") from None
            except OSError:
                raise Refused("relay_dispatch_ledger_unavailable") from None
        return current, reservation

    record, reservation = _reserve()
    if reservation["outcome"] == "in_progress":
        raise Refused("relay_dispatch_in_progress", retry_after_s=2)
    if reservation["outcome"] == "replay":
        if asks_state:  # no part of the fingerprint, so the child may have been started without it
            from lu_machinery.dispatcher import queue

            queue.close_child_view(reservation["task_id"], reservation["run_nonce"])
        return _emit_json_bounded({
            "task_id": reservation["task_id"],
            "run_nonce": reservation["run_nonce"],
            "idempotency_key": key,
            "replayed": True,
        })

    child_task_id = reservation["task_id"]
    argv = argv_for(child_task_id)
    out, err = io.StringIO(), io.StringIO()
    refusals = []
    # Never hold the parent task-state lock across the child dispatch call.
    try:
        with (
            store.track_relayed_dispatch(task, nonce, key),
            _coordinator_env(record),
            _login_bin_path(),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            if writer_run:
                code = dispatcher_cli.main(argv, initialize_process=True, refusal_out=refusals, writer_run=writer_run)
            else:
                code = dispatcher_cli.main(argv, initialize_process=True, refusal_out=refusals)
    except BaseException:
        recovered = store.abort_relayed_dispatch(task, nonce, key, child_task_id)
        if recovered is not None:
            return _emit_json_bounded({**recovered, "replayed": False})
        raise
    if code != 0:
        recovered = store.abort_relayed_dispatch(task, nonce, key, child_task_id)
        if recovered is not None:
            return _emit_json_bounded({**recovered, "replayed": False})
        reason, details = _dispatch_refusal_payload(
            refusals[0] if refusals else None, default_code=refused_code,
        )
        raise Refused(reason, **details)
    lines = [line.strip() for line in out.getvalue().splitlines() if line.strip()]
    if len(lines) < 2 or not _NONCE.fullmatch(lines[1]):
        recovered = store.abort_relayed_dispatch(task, nonce, key, child_task_id)
        if recovered is not None:
            return _emit_json_bounded({**recovered, "replayed": False})
        raise Refused("relay_turn_dispatch_invalid_reply")
    actual_task_id, child_nonce = lines[0], lines[1]
    if actual_task_id != child_task_id:
        from lu_machinery.dispatcher import queue

        joined_ticket = queue.waiting(actual_task_id, child_nonce)
        owned_join = (
            joined_ticket is not None
            and joined_ticket.get("submitter") == task
            and (joined_ticket.get("writer_run") == nonce if writer_run else joined_ticket.get("turn") == nonce)
        )
        recovered = store.abort_relayed_dispatch(task, nonce, key, child_task_id)
        if owned_join:
            return _emit_json_bounded({
                "task_id": actual_task_id,
                "run_nonce": child_nonce,
                "idempotency_key": key,
                "replayed": True,
                "joined": True,
            })
        if recovered is not None:
            return _emit_json_bounded({**recovered, "replayed": False})
        raise Refused("relay_turn_dispatch_invalid_reply")
    committed = store.commit_relayed_dispatch(task, nonce, key, child_task_id, child_nonce)
    return _emit_json_bounded({**committed, "replayed": False})


def _helper_parent(task: str, nonce: str, server: str | None = None) -> dict[str, Any]:
    """The exact live writer on the authenticated peer, or the local AGY broker's writer."""
    from lu_machinery.dispatcher import placement, store
    from lu_machinery.telemetry import emit

    record = _placed_record(task, server) if server else store.read(task, missing_ok=True)
    if record is None or record.get("task_id") != task:
        raise Refused("relay_helper_parent_unknown")
    if record.get("run_nonce") != nonce:
        raise Refused("relay_helper_run_mismatch")
    status = record.get("status")
    if not isinstance(status, str) or status not in store.ACTIVE or record.get("settling_at"):
        raise Refused("relay_helper_parent_ended")
    if (record.get("mode") != "workspace-write" or "orchestrator" in record
            or (not server and (record.get("agent") != "agy" or not placement.is_local_task(record)))):
        raise Refused("relay_helper_parent_unsupported")
    if not server:
        emit.check_traceparent(os.environ, record)
    return record


def _helper_cap_and_count(parent: Mapping[str, Any]) -> tuple[int, int]:
    """The follow-up cap in the parent's order, and the helpers that this run has started, finished ones included.

    The count comes from the task records, not only from the reservations: those lie in the parent's artifacts
    directory, where the parent writes. A review the parent ordered is not a follow-up.
    """
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration import dispatch_admission
    from lu_machinery.review.verdict_parser import _without_code_fences

    task, nonce = parent["task_id"], parent["run_nonce"]
    try:
        order = store.record_path(task).with_suffix(".prompt").read_bytes()
        if store.digest(order) != parent.get("prompt_sha256"):
            raise ValueError("order digest mismatch")
        text = _without_code_fences(order.decode("utf-8").partition(_DELIVERED_DOCS)[0], keep_unclosed=False)
    except (OSError, ValueError):
        raise Refused("relay_helper_order_unreadable") from None
    stated, mentions = _FOLLOW_UP_CAP.findall(text), len(_CAP_MENTION.findall(text))
    if not mentions:
        raise Refused("relay_helper_cap_missing")
    caps = {int(number) for number in stated}
    if len(stated) != mentions or len(caps) != 1:
        raise Refused("relay_helper_cap_unclear")

    def counts(child: dict[str, Any]) -> bool:
        return (child.get("parent_task_id") == task and child.get("parent_run_nonce") == nonce
                and not dispatch_admission.is_read_only_review(child)
                and not dispatch_admission.is_unspawned_terminal_record(child))

    try:
        children = store.list_tasks(include_archive=True, strict=True, match_record=counts,
                                    not_before=store.run_cutoff(dict(parent)))
    except (OSError, ValueError):
        raise Refused("relay_helper_count_unknown") from None
    runs = {(child["task_id"], child.get("run_nonce")) for child in children}
    from lu_machinery.dispatcher import queue

    # A queued start uses a slot before it has a record. During admission the two can overlap.
    runs.update((ticket["task_id"], ticket["run_nonce"]) for ticket in queue.tickets()
                if ticket.get("writer_run") == nonce and ticket.get("submitter") == task and not ticket.get("review"))
    return caps.pop(), len(runs)


def _helper_request(task: str, fields: object) -> dict[str, Any]:
    """Check what the sandbox asked for against the allowlist. A refused option has the code of its class."""
    from lu_machinery.agent_runtime.model_pause import normalize_role
    from lu_machinery.review.language_lane import is_ukrainian_review

    if not isinstance(fields, dict) or len(json.dumps(fields).encode()) > REQUEST_MAX_BYTES:
        raise Refused("relay_request_invalid")
    if fields.get("mode") == "orchestrator":
        raise Refused("relay_helper_orchestrator_forbidden")
    if fields.get("mode") != "read-only":
        raise Refused("relay_helper_mode_forbidden")
    for key in sorted(fields.keys() - _HELPER_FIELDS):
        raise Refused(_HELPER_REFUSED.get(key, "relay_helper_option_unsupported"))
    # The dispatcher's own classifiers: it treats each alias and a Ukrainian task family as a review.
    if normalize_role(str(fields.get("research_role") or "")) == "review" or is_ukrainian_review(fields):
        raise Refused("relay_helper_review_forbidden")
    if (type(fields.get("dry_run", False)) is not bool or not {"agent", "model"} <= fields.keys()
            or fields.get("app_shows", "state") != "state"):
        raise Refused("relay_request_invalid")
    for key in fields.keys() - {"dry_run", "repo", "task_id"}:
        _token(fields[key])
    if "task_id" in fields and _token(fields["task_id"], _TASK) == task:
        raise Refused("relay_request_invalid")
    if "repo" in fields and (not isinstance(fields["repo"], str) or not _GIT_REF.fullmatch(fields["repo"])):
        raise Refused("relay_request_invalid")
    return dict(fields)


def _helper_dispatch(task: str, nonce: str, fields: object, body: str, *, server: str | None = None) -> int:
    """Start a read-only helper of this exact writer run, in the writer's own repository (#3170)."""
    from lu_machinery.dispatcher import git
    from lu_machinery.orchestration.fleet_repos import same_repository

    no_queue = False
    if isinstance(fields, dict) and "no_queue" in fields:
        fields = fields.copy()
        no_queue = fields.pop("no_queue")
        if type(no_queue) is not bool:
            raise Refused("relay_request_invalid")
    request = _helper_request(task, fields)
    if not body.strip() or body == "-":
        raise Refused("relay_dispatch_prompt_missing")
    if "\x00" in body:
        raise Refused("relay_body_invalid")
    parent = _helper_parent(task, nonce, server)
    if server:
        _configure_authority_host_context("relay_helper_host_context_unavailable")
    repo = parent.get("repo")
    if not isinstance(repo, str) or not repo:
        raise Refused("relay_helper_parent_unbound")
    if request.get("repo", repo) != repo and not same_repository(request["repo"], parent.get("repository")):
        raise Refused("relay_helper_cross_repository")
    fingerprint = _coordinator_dispatch_fingerprint(request, body)

    def argv_for(child: str | None) -> list[str]:
        named = {key: value for key, value in request.items() if key not in {"dry_run", "repo", "task_id"}}
        return ["dispatch", "--worktree", f"--repo={repo}", f"--prompt={body}",
                *([f"--server={server}"] if server else []), *(["--no-queue"] if no_queue else []),
                *(f"--{key.replace('_', '-')}={value}" for key, value in named.items()),
                *([f"--task-id={child}"] if child is not None else []), *(["--dry-run"] if request.get("dry_run") else [])]

    root, _ = git.resolve_repo(repo)
    with chdir(root):
        return _start_relayed_child(
            # Without a task ID the request itself is the key: sent again, it answers with the child it started.
            task, nonce, request.get("task_id") or f"helper-{fingerprint}", fingerprint, request.get("task_id"),
            owner=lambda: _helper_parent(task, nonce, server), writer_run=nonce,
            cap_and_count=_helper_cap_and_count, argv_for=argv_for,
            dry_run=bool(request.get("dry_run")), is_review=False,
            cap_code="relay_helper_cap_reached", refused_code="relay_helper_dispatch_refused",
            asks_state="app_shows" in request,
        )


def _own_helper(request: Mapping[str, Any], parent: Mapping[str, Any]) -> dict[str, Any] | None:
    """An ordinary read-only child of this run. Reviews always keep their separate authorization."""
    from lu_machinery.orchestration import dispatch_admission
    from lu_machinery.orchestration.fleet_repos import same_repository

    try:
        child = _coordinator_child(request["review_task"], request.get("review_nonce"), parent, allow_history=True)
    except Refused:
        return None
    server = (parent.get("placement") or {}).get("server")
    if (child.get("mode") != "read-only" or dispatch_admission.is_read_only_review(child)
            or (server and server != "main" and (child.get("placement") or {}).get("server") != server)
            or not same_repository(child.get("repository"), parent.get("repository"))):
        return None
    return child


def _helper_control(server: str, request: Mapping[str, Any]) -> int:
    """Check the ticket or record under the writer lock. Never follow a replacement during cancellation."""
    from lu_machinery.dispatcher import queue, store, worker

    task, nonce = request["review_task"], request.get("review_nonce")
    with store.task_state_lock(store.record_path(request["task"])):
        parent = _helper_parent(request["task"], request["nonce"], server)
        ticket = queue.waiting(task, nonce)
        if ticket is not None:
            if not _owns_helper_ticket(parent, ticket):
                raise Refused("relay_child_not_owned")
            child = queue.view(ticket)
        else:
            helper = _own_helper(request, parent)
            if helper is None:
                raise Refused("relay_child_not_owned")
            child = helper
        run = _token(child.get("run_nonce"), _NONCE)
    if request["verb"] == "helper-cancel":
        child = queue.cancel(task, run) or worker.cancel(task, run)
    elif ticket is None:
        child = worker._observe(child)
    reply: dict[str, Any] = {key: child[key] for key in ("task_id", "run_nonce", "status", "position", "cancelling") if key in child}
    if display_status(child) == NEVER_STARTED:
        reply.update(display_status=NEVER_STARTED, never_started_reason=child["never_started_reason"])
    return _emit_json_bounded(reply)


def _coordinator_queued_child(
    child_task: str, child_nonce: str | None, parent: Mapping[str, Any],
) -> dict[str, Any] | None:
    """An owned queued child of this exact coordinator turn, or None once answered or foreign."""
    from lu_machinery.dispatcher import queue

    try:
        ticket = queue.waiting(child_task, child_nonce)
    except (OSError, ValueError):
        return None
    if (ticket is None
            or ticket.get("task_id") != child_task
            or ticket.get("submitter") != parent["task_id"]
            or ticket.get("turn") != parent["run_nonce"]
            or (child_nonce is not None and ticket.get("run_nonce") != child_nonce)):
        return None
    return ticket


def _queued_child_summary(shown: Mapping[str, Any]) -> dict[str, Any]:
    fields = ("task_id", "run_nonce", "status", "agent", "model", "mode", "repo", "position", "cancelling", "priority")
    summary: dict[str, Any] = {key: shown[key] for key in fields if key in shown}
    summary["limits"] = [
        code for code in shown.get("limits") or ()
        if isinstance(code, str) and _SAFE_DEFER_CODE.fullmatch(code)
    ]
    return summary


def _coordinator_turn_wait(record: Mapping[str, Any], request: Mapping[str, Any]) -> int:
    from lu_machinery.dispatcher import queue, store, worker

    timeout = float(request.get("timeout", 0))
    reply = bool(request.get("reply", False))
    if (ticket := _coordinator_queued_child(request["child_task"], request.get("child_nonce"), record)) is not None:
        if timeout == 0.0:
            return _emit_json_bounded(_queued_child_summary(queue.view(ticket)), code=124)
        poll_interval = min(1.0, timeout)
        with _coordinator_env(record):
            observed, code = worker.wait(
                ticket["task_id"],
                ticket["run_nonce"],
                timeout=timeout,
                poll_interval=poll_interval,
                reply=reply,
            )
        if observed.get("status") == "queued":
            return _emit_json_bounded(_queued_child_summary(observed), code=124)
        return _emit_json_bounded(_child_summary(observed), code=code)
    child = _coordinator_child(request["child_task"], request.get("child_nonce"), record, allow_history=True)
    exact_nonce = request.get("child_nonce") or child.get("run_nonce")
    if timeout == 0.0:
        # worker.wait treats timeout=0 as unlimited; a 0s relayed wait is an immediate single probe.
        observed = worker._observe(child)
        if observed.get("status") in store.ACTIVE:
            return _emit_json_bounded(_child_summary(observed), code=124)
        with _coordinator_env(record):
            observed, code = worker.wait(
                child["task_id"], exact_nonce, timeout=0.01, poll_interval=0.01, reply=reply,
            )
        return _emit_json_bounded(_child_summary(observed), code=code)
    poll_interval = min(1.0, timeout)
    with _coordinator_env(record):
        observed, code = worker.wait(
            child["task_id"],
            exact_nonce,
            timeout=timeout,
            poll_interval=poll_interval,
            reply=reply,
        )
    return _emit_json_bounded(_child_summary(observed), code=code)


def _coordinator_turn_status(record: Mapping[str, Any], request: Mapping[str, Any]) -> int:
    from lu_machinery.dispatcher import queue, worker

    if (ticket := _coordinator_queued_child(request["child_task"], request.get("child_nonce"), record)) is not None:
        return _emit_json_bounded(_queued_child_summary(queue.view(ticket)))
    child = _coordinator_child(request["child_task"], request.get("child_nonce"), record, allow_history=True)
    observed = worker._observe(child)
    return _emit_json_bounded(_child_summary(observed))


def _coordinator_turn_cancel(server: str | None, record: Mapping[str, Any], request: Mapping[str, Any]) -> int:
    from lu_machinery.dispatcher import queue, store, worker

    if (ticket := _coordinator_queued_child(request["child_task"], request.get("child_nonce"), record)) is not None:
        with store.task_state_lock(store.record_path(record["task_id"])):
            if server is None:
                _local_agy_turn(record["task_id"], record["run_nonce"])
            else:
                _placed_coordinator_record(record["task_id"], record["run_nonce"], server)
        cancelled = queue.cancel(ticket["task_id"], ticket["run_nonce"]) or worker.cancel(
            ticket["task_id"], ticket["run_nonce"],
        )
        if cancelled.get("status") == "queued":
            return _emit_json_bounded(_queued_child_summary(cancelled))
        return _emit_json_bounded(_child_summary(cancelled))
    child = _coordinator_child(request["child_task"], request.get("child_nonce"), record, allow_history=False)
    child_nonce = child.get("run_nonce")
    if not isinstance(child_nonce, str) or not child_nonce:
        raise Refused("relay_child_not_owned")
    # Fence against parent settlement before signalling, then release parent lock before cancel waits.
    with store.task_state_lock(store.record_path(record["task_id"])):
        if server is None:
            _local_agy_turn(record["task_id"], record["run_nonce"])
        else:
            _placed_coordinator_record(record["task_id"], record["run_nonce"], server)
    cancelled = worker.cancel(child["task_id"], child_nonce)
    return _emit_json_bounded(_child_summary(cancelled))


def _coordinator_stage_result(server: str, record: Mapping[str, Any], request: Mapping[str, Any]) -> int:
    from lu_machinery.dispatcher import ownership, store, task_inputs
    from lu_machinery.telemetry import emit

    _coordinator_child(request["child_task"], request["child_nonce"], record, allow_history=True)
    target_task = request["target_task"]
    if target_task != record["task_id"]:
        _coordinator_child(target_task, None, record, allow_history=False)
    with store.task_state_lock(store.record_path(record["task_id"])):
        _placed_coordinator_record(record["task_id"], record["run_nonce"], server)
    caller_env = {
        ownership.TASK_ID_ENV: str(record["task_id"]),
        "LU_INBOX_WORKER": f"{record['task_id']}-{record['run_nonce']}",
    }
    if (span := emit.trace_of(record)) is not None:
        caller_env[emit.TRACEPARENT_ENV] = emit.traceparent(span)
    try:
        receipt = task_inputs.stage_result(
            request["child_task"],
            request["child_nonce"],
            target_task,
            env=caller_env,
        )
    except ValueError as exc:
        text = str(exc)
        prefix = f"{task_inputs.REFUSAL_PREFIX}:"
        if text.startswith(prefix):
            parts = text[len(prefix):].strip().split(":", 1)
            candidate = parts[0].strip()
            if _SAFE_REFUSAL_CODE.fullmatch(candidate):
                raise Refused(candidate) from None
        raise Refused("relay_stage_result_refused") from None
    receipt_map: Mapping[str, Any] = receipt
    sanitized = {key: receipt_map[key] for key in _STAGE_RECEIPT_FIELDS if key in receipt_map}
    return _emit_json_bounded(sanitized)


def _coordinator_turn_context(record: Mapping[str, Any], request: Mapping[str, Any]) -> int:
    from lu_machinery.orchestration import coordinator_handoff

    tokens = None if request.get("unknown") is True else request.get("context_tokens")
    try:
        occupancy = coordinator_handoff.reported_occupancy(
            tokens,
            reason=request.get("reason"),
            observed_at=request.get("observed_at"),
            window_tokens=request.get("window_tokens"),
        )
        decision = coordinator_handoff.check(record["task_id"], record["run_nonce"], occupancy=occupancy)
    except ValueError as exc:
        candidate = str(exc).split(":", 1)[0].strip()
        if _SAFE_REFUSAL_CODE.fullmatch(candidate):
            raise Refused(candidate) from None
        raise Refused("relay_turn_context_refused") from None
    return _emit_json_bounded(decision)


def _coordinator_handoff_receipt(server: str, record: Mapping[str, Any], stream: str, request: Mapping[str, Any]) -> int:
    from lu_machinery.dispatcher import store

    if request["stream"] != stream:
        raise Refused("relay_stream_mismatch")
    outcome = request.get("outcome", "done")
    with store.task_state_lock(store.record_path(record["task_id"])):
        current, current_stream = _placed_coordinator_record(record["task_id"], record["run_nonce"], server)
        if current_stream != request["stream"]:
            raise Refused("relay_stream_mismatch")
        with _coordinator_env(current), _login_bin_path():
            try:
                receipt = store.record_handoff_receipt(
                    current["task_id"], current["run_nonce"], current_stream,
                    request["handoff_ref"], outcome=outcome,
                )
            except ValueError as exc:
                text = str(exc)
                parts = [part.strip() for part in text.split(":")]
                code_name = next((part for part in reversed(parts) if part in _HANDOFF_ERROR_CODES), "handoff_receipt_refused")
                raise Refused(code_name) from None
    return _emit_json_bounded(receipt)


def _configure_authority_host_context(refusal_code: str) -> None:
    """Load validated host roots when invoked from an SSH forced command without shell env settings."""
    from lu_machinery import host_context
    from lu_machinery.common.repo_root import configure_native_hook_roots

    if host_context.CONTEXT_ENV in os.environ or os.path.lexists(host_context.DEFAULT_PATH):
        try:
            configure_native_hook_roots(Path.cwd())
        except (OSError, ValueError):
            raise Refused(refusal_code) from None


def _resolve_coordinator_public_repo(identifier: object, *, fallback_key: str | None = None) -> tuple[str, str]:
    """Resolve a coordinator review target to a registered, active, public fleet repository."""
    from lu_machinery.dispatcher import agy_sandbox
    from lu_machinery.orchestration.fleet_repos import FleetRepoError, resolve_active_fleet_repo

    if not isinstance(identifier, str) or not identifier:
        raise Refused("relay_review_repository_unavailable")
    try:
        active = resolve_active_fleet_repo(identifier)
    except (OSError, FleetRepoError):
        raise Refused("relay_review_repository_unavailable") from None
    repository = getattr(active, "active_github", None)
    if not isinstance(repository, str) or not repository:
        raise Refused("relay_review_repository_unavailable")
    repo_obj = getattr(active, "repo", None)
    if repo_obj is not None:
        if repo_obj.authorized_visibility != "public":
            raise Refused("relay_review_cross_repository")
        repo_key = repo_obj.key
    else:
        repo_key = fallback_key or identifier
    if not isinstance(repo_key, str) or not repo_key or not agy_sandbox.public_repository(repository):
        raise Refused("relay_review_cross_repository")
    return repo_key, repository


def _coordinator_review_operation(
    server: str, record: Mapping[str, Any], request: Mapping[str, Any], body: str, caller: TextIO,
) -> int:
    """Run one bounded review-loop operation on main for an active placed coordinator turn."""
    from lu_machinery.dispatcher import git, store
    from lu_machinery.orchestration import pr_ownership
    from lu_machinery.orchestration.fleet_repos import same_repository
    from lu_machinery.review import record_cf_verdict as recorder

    verb = request["verb"]
    number = request["pr"]
    child: dict[str, Any] | None = None
    if verb in {"turn-review-record", "turn-review-finding"}:
        child = _coordinator_child(request["review_task"], None, record, allow_history=True)
        if (child.get("mode") != "read-only" or child.get("require_review_verdict") is not True
                or child.get("review_mode", "cross_family") != "cross_family"
                or child.get("pr") != number):
            raise Refused("relay_review_child_not_owned")
        head = child.get("pinned_head")
        branch = child.get("review_branch")
        if not isinstance(head, str) or not _HEAD.fullmatch(head):
            raise Refused("relay_review_head_unavailable")
        if not isinstance(branch, str) or not branch:
            raise Refused("relay_review_branch_mismatch")
        repo_id = child.get("repo") or child.get("repository")
        repo_key, repository = _resolve_coordinator_public_repo(
            repo_id, fallback_key=child.get("repo") if isinstance(child.get("repo"), str) else None,
        )
        if not same_repository(repository, child.get("repository")):
            raise Refused("relay_review_cross_repository")
    else:
        repo_key, repository = _resolve_coordinator_public_repo(request["repo"])
        head = request.get("head")
        branch = None

    try:
        pr = pr_ownership._gh_pr(
            repository, number, fields="number,state,headRefOid,headRefName,isCrossRepository",
        )
    except (OSError, subprocess.SubprocessError, pr_ownership.OwnershipError):
        raise Refused("relay_review_pr_unavailable") from None
    if pr.get("number") != number:
        raise Refused("relay_review_pr_mismatch")
    if pr.get("isCrossRepository") is not False:
        raise Refused("relay_review_cross_repository")
    if pr.get("state") != "OPEN":
        raise Refused("relay_review_pr_not_open")
    pr_head = pr.get("headRefOid")
    if not isinstance(pr_head, str) or not _HEAD.fullmatch(pr_head):
        raise Refused("relay_review_head_unavailable")
    if branch is not None and pr.get("headRefName") != branch:
        raise Refused("relay_review_branch_mismatch")
    if verb in {"turn-review-resolve", "turn-review-record"} and pr_head != head:
        raise Refused("relay_review_head_moved")
    if verb == "turn-review-budget":
        head = pr_head
    assert isinstance(head, str)

    root, _ = git.resolve_repo(repo_key)
    mutating = verb in {"turn-review-record", "turn-review-finding"}

    def _run_review_tool() -> int:
        _review_receipt(
            record, verb, number, head,
            **({"review_task": child["task_id"]} if child is not None else {}),
        )
        with chdir(root), _login_bin_path(), _coordinator_env(record):
            if verb == "turn-review-resolve":
                from lu_machinery.review import closeout_cli

                if _reply_pipe_closed(caller):
                    return EXIT_REFUSED
                try:
                    code, result = closeout_cli.resolve_placed_pr(
                        repo_key, repository, number, head, request["author_model"], request,
                    )
                except closeout_cli.CloseoutStateError:
                    raise Refused("relay_review_resolution_unavailable") from None
                return _emit_json_bounded(result, code=code)
            if verb == "turn-review-budget":
                args = ["--repository", repository, "--pr", str(number)]
                if "profile" in request:
                    args.append(f"--review-profile={request['profile']}")
                return recorder.budget_check_main(args, head=head)
            assert child is not None
            args = [f"--task-id={child['task_id']}", f"--pr={number}"]
            if verb == "turn-review-finding":
                args = ["finding-outcome", *args, f"--label={request['label']}"]
                if "finding" in request:
                    args.append(f"--finding={request['finding']}")
                if body:
                    args.append(f"--evidence={body}")
                return int(recorder.main(args))
            if child.get("status") != "done" or not _has_sealed_digest(child):
                raise Refused("relay_review_reply_unsealed")
            return int(recorder.main([*args, "--review-mode=cross_family"]))

    if mutating:
        # Hold the parent task lock across mutating review writes so settlement cannot begin mid-write.
        with store.task_state_lock(store.record_path(record["task_id"])):
            _placed_coordinator_record(record["task_id"], record["run_nonce"], server)
            return _run_review_tool()
    with store.task_state_lock(store.record_path(record["task_id"])):
        _placed_coordinator_record(record["task_id"], record["run_nonce"], server)
    return _run_review_tool()


def _coordinator_driver_state(
    server: str, record: Mapping[str, Any], stream: str, request: Mapping[str, Any], body: str,
) -> int:
    from lu_machinery.dispatcher import environment, store

    verb = request["verb"]
    if verb in {"driver-state-render", "driver-state-handoff"}:
        try:
            own_lane = environment.stream_lane(stream)
        except (OSError, ValueError):
            raise Refused("relay_coordinator_identity_unavailable") from None
        if "lane" in request and request["lane"] != own_lane:
            raise Refused("relay_driver_state_lane_mismatch")
    if verb == "driver-state-note":
        if not body.strip():
            raise Refused("relay_driver_state_note_empty")
        if "\x00" in body:
            raise Refused("relay_body_invalid")
    elif verb == "driver-state-handoff":
        if not body.strip():
            raise Refused("relay_driver_state_statement_empty")
        if "\x00" in body:
            raise Refused("relay_body_invalid")
    actor = f"{record['task_id']}-{record['run_nonce']}"

    def _run_tracker() -> subprocess.CompletedProcess[bytes]:
        with _login_bin_path():
            cli_path = store._driver_state_cli()
            if not cli_path:
                raise Refused("relay_driver_state_unavailable")
            if verb == "driver-state-show":
                argv = [cli_path, "show", f"--actor={actor}", "--", request["item_id"]]
            elif verb == "driver-state-note":
                argv = [cli_path, "note", f"--actor={actor}", "--", request["item_id"], body]
            elif verb == "driver-state-render":
                # Restrict recent owner answers to own_lane so other lanes' answers never cross the peer boundary.
                argv = [cli_path, "render", f"--actor={actor}", f"--lane={own_lane}", "--lane-only"]
                if request.get("all"):
                    argv.append("--all")
                elif request.get("verbose"):
                    argv.append("--verbose")
            else:
                done_when = request.get("done_when") or "Next turn reconciles this handoff note"
                argv = [
                    cli_path, "add", f"--actor={actor}", f"--lane={own_lane}", "--kind=handoff_note",
                    f"--owner={own_lane}", f"--done-when={done_when}", f"--statement={body}",
                ]
                if "alias" in request:
                    argv.append(f"--alias={request['alias']}")
                if "source" in request:
                    argv.append(f"--source={request['source']}")
            try:
                return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                    argv,
                    capture_output=True,
                    timeout=store._DRIVER_STATE_TIMEOUT_S,
                    check=False,
                )
            except (OSError, ValueError, subprocess.TimeoutExpired):
                raise Refused("relay_driver_state_unavailable") from None

    if verb in {"driver-state-note", "driver-state-handoff"}:
        # Hold the parent task lock across mutating tracker writes so settlement cannot begin mid-write.
        with store.task_state_lock(store.record_path(record["task_id"])):
            _placed_coordinator_record(record["task_id"], record["run_nonce"], server)
            completed = _run_tracker()
    else:
        completed = _run_tracker()
    if completed.returncode != 0:
        raise Refused("relay_driver_state_failed", returncode=completed.returncode)
    if len(completed.stdout) > REPLY_MAX_BYTES:
        raise Refused("relay_reply_too_large")
    sys.stdout.write(completed.stdout.decode("utf-8", "replace"))
    return 0


def _coordinator_seat_inbox(server: str, record: Mapping[str, Any], stream: str, request: Mapping[str, Any]) -> int:
    from lu_machinery.dispatcher import environment, store
    from lu_machinery.fleet_comms import cli
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    agent = record.get("agent")
    if not isinstance(agent, str) or not agent:
        raise Refused("relay_coordinator_identity_unavailable")
    try:
        identity = environment.orchestrator_identity(
            stream, agent=agent, model=record.get("model"), already_admitted=True,
        )
    except (OSError, ValueError):
        raise Refused("relay_coordinator_identity_unavailable") from None
    slot = identity.slot
    if "recipient" in request and request["recipient"] != slot:
        raise Refused("relay_recipient_refused")
    if request["verb"] == "seat-ack":
        try:
            with AuthorityService() as service:
                recipient = service.get_delivery(request["delivery_id"]).recipient
        except AuthorityServiceError:
            recipient = None
        if recipient != slot:
            raise Refused("relay_delivery_not_owned")
    worker_id = f"{record['task_id']}-{record['run_nonce']}"
    argv = (
        ["deliveries", "receive", f"--recipient={slot}", f"--worker-id={worker_id}"]
        if request["verb"] == "seat-receive"
        else [
            "deliveries", "ack", request["delivery_id"],
            f"--worker-id={worker_id}", f"--fence-token={request['fence_token']}",
        ]
    )
    with store.task_state_lock(store.record_path(record["task_id"])), _coordinator_env(record):
        _placed_coordinator_record(record["task_id"], record["run_nonce"], server)
        try:
            return cli.main(argv)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else EXIT_REFUSED


def _serve_coordinator(server: str, request: Mapping[str, Any], body: str, caller: TextIO) -> int:
    """Execute one bounded coordinator relay verb without holding the parent lock across slow calls."""
    record, stream = _placed_coordinator_record(request["task"], request["nonce"], server)
    verb = request["verb"]
    if verb in {
        "turn-dispatch", "handoff-receipt", "driver-state-show", "driver-state-note",
        "driver-state-render", "driver-state-handoff", "turn-review-resolve",
        "turn-review-budget", "turn-review-record", "turn-review-finding",
    }:
        _configure_authority_host_context("relay_coordinator_host_context_unavailable")
    if verb == "turn-dispatch":
        return _coordinator_turn_dispatch(server, request, body)
    if verb == "turn-wait":
        return _coordinator_turn_wait(record, request)
    if verb == "turn-status":
        return _coordinator_turn_status(record, request)
    if verb == "turn-cancel":
        return _coordinator_turn_cancel(server, record, request)
    if verb == "stage-result":
        return _coordinator_stage_result(server, record, request)
    if verb == "turn-context":
        return _coordinator_turn_context(record, request)
    if verb == "handoff-receipt":
        return _coordinator_handoff_receipt(server, record, stream, request)
    if verb in {"driver-state-show", "driver-state-note", "driver-state-render", "driver-state-handoff"}:
        return _coordinator_driver_state(server, record, stream, request, body)
    if verb in {"turn-review-resolve", "turn-review-budget", "turn-review-record", "turn-review-finding"}:
        return _coordinator_review_operation(server, record, request, body, caller)
    if verb in {"seat-receive", "seat-ack"}:
        return _coordinator_seat_inbox(server, record, stream, request)
    raise Refused("relay_request_invalid")


def _review_reply(child: dict[str, Any], *, include_result: bool = True) -> int:
    from lu_machinery.dispatcher import store

    task, nonce = child["task_id"], child["run_nonce"]
    fields = ("task_id", "run_nonce", "status", "agent", "model", "resolved_model", "resolved_model_known",
              "pinned_head", "pr", "result_sha256")
    reply = {key: child.get(key) for key in fields}
    code = 124 if child["status"] in store.ACTIVE else 1
    if display_status(child) == NEVER_STARTED:
        reply["display_status"] = NEVER_STARTED
        reply["refusal_reason"] = _never_ran_because(child)
    elif child["status"] in {"failed", "crashed"} and child.get("provider_started_at") is None:
        reply["refusal_reason"] = _never_ran_because(child)
    if child["status"] == "done":
        from lu_machinery.review import record_cf_verdict as recorder

        try:
            sealed, result = recorder._task(task, store.tasks_dir())
        except (OSError, ValueError, recorder.RecordError):
            raise Refused("relay_review_reply_unavailable") from None
        if (sealed.get("run_nonce") != nonce or sealed.get("result_sha256") != child.get("result_sha256")
                or not _has_sealed_digest(sealed)):
            raise Refused("relay_review_reply_unsealed")
        if include_result:
            reply["result"] = result
        code = 0
    if len((output := json.dumps(reply)).encode()) > REPLY_MAX_BYTES:
        raise Refused("relay_review_reply_too_large")
    print(output)
    return code


def _has_sealed_digest(record: Mapping[str, Any]) -> bool:
    digest = record.get("result_sha256")
    return isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) is not None


def _check_coordinator_inbox_auth(request: Mapping[str, Any], record: Mapping[str, Any], server: str) -> dict[str, Any]:
    """Require the coordinator's run nonce for task-inbox receive/ack; keep legacy inbox for ordinary writers."""
    if "orchestrator" in record:
        nonce = request.get("nonce")
        if not isinstance(nonce, str):
            raise Refused("relay_coordinator_not_authorized")
        coord_record, _ = _placed_coordinator_record(request["task"], nonce, server)
        return coord_record
    if "nonce" in request and request["nonce"] != record.get("run_nonce"):
        raise Refused("relay_task_run_mismatch")
    return dict(record)


def serve(server: str, raw: str | None, stdin: BinaryIO) -> int:
    """Main's half: check one request and run it for the placed task, fenced against the task's settlement."""
    from lu_machinery.dispatcher import store

    try:
        request = parse_request(raw)
        body = _read_body(stdin) if request["verb"] in _BODY_VERBS else ""
        if request["verb"] in _COORDINATOR_FIELDS or (
            request["verb"] == "publish" and request.get("kind") == "status"
        ):
            _placed_coordinator_record(request["task"], request["nonce"], server)
        else:
            pre_record = _placed_record(request["task"], server)  # an unknown task never creates a lock file
            if request["verb"] in {"receive", "ack"}:
                _check_coordinator_inbox_auth(request, pre_record, server)
    except Refused as exc:
        return _refusal(exc.code, **exc.details)
    os.environ.pop(RELAY_ENV, None)  # this process is the authority's side: it never forwards again
    caller = sys.stdout  # the response channel before the operation's output is captured
    if request["verb"] in _COORDINATOR_FIELDS or request["verb"].startswith("helper-"):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                if request["verb"] == "helper-dispatch":
                    code = _helper_dispatch(request["task"], request["nonce"], request["fields"], body, server=server)
                elif request["verb"] in {"helper-status", "helper-cancel"}:
                    code = _helper_control(server, request)
                else:
                    code = _serve_coordinator(server, request, body, caller)
            except Refused as exc:
                code = _refusal(exc.code, **exc.details)
            except (OSError, ValueError, subprocess.SubprocessError, SystemExit):
                code = _refusal("relay_helper_operation_unavailable" if request["verb"].startswith("helper-")
                                else "relay_coordinator_operation_unavailable")
        sys.stdout.write(out.getvalue())
        sys.stderr.write(err.getvalue())
        return code
    # The reply is collected under the lock and sent after it is released: a peer that stops reading must not
    # hold the lock settlement waits on. A review's two announcement lines go out before that: they fit any pipe.
    out = _Relayed(sys.stdout) if request["verb"] == "review-dispatch" else io.StringIO()
    err = io.StringIO()

    def writer() -> dict[str, Any]:
        record = _placed_record(request["task"], server)
        _authorize(request, record)
        return record

    request = _await_review(request, writer)
    if request["verb"] in {"publish", "receive", "ack"}:
        from lu_machinery.fleet_comms import cli

    with store.task_state_lock(store.record_path(request["task"])), redirect_stdout(out), redirect_stderr(err):
        try:
            if request["verb"] == "publish" and request.get("kind") == "status":
                record, _ = _placed_coordinator_record(request["task"], request["nonce"], server)
            else:
                record = _placed_record(request["task"], server)
                if request["verb"] in {"receive", "ack"}:
                    record = _check_coordinator_inbox_auth(request, record, server)
            _authorize(request, record)
        except Refused as exc:
            code = _refusal(exc.code, **exc.details)
        else:
            if request["verb"] == "scope":
                from lu_machinery.fleet_comms.authority import unread_stop

                print(json.dumps(_scope_reply(record, unread_stop(request["task"]))))
                code = 0
            elif request["verb"] == "usage":
                from lu_machinery.dispatcher import worker

                if request["nonce"] != record.get("run_nonce") or record.get("task_id") != request["task"]:
                    code = _refusal("relay_task_run_mismatch")
                else:
                    reading = worker._allowance(record, "finish")["finish"]
                    if isinstance(reading, dict):
                        code = _emit_json_bounded({"remaining_pct": reading["remaining_pct"]})
                    else:
                        code = _refusal("relay_usage_unavailable")
            elif request["verb"] == "request-paths":
                try:
                    code = _request_paths(request, record)
                except Refused as exc:
                    code = _refusal(exc.code, **exc.details)
            elif request["verb"] in _REVIEW_FIELDS:
                from lu_machinery.dispatcher.ownership import TASK_ID_ENV
                from lu_machinery.telemetry import emit

                # The writer's trace goes with its ID: without it the review cannot name the run that wrote the change.
                caller_env = {TASK_ID_ENV: request["task"], emit.TRACEPARENT_ENV: (
                    None if (span := emit.trace_of(record)) is None else emit.traceparent(span))}
                saved = {name: os.environ.get(name) for name in caller_env}
                _set_environment(caller_env)
                try:
                    code = _review_operation(request, record, body, caller=caller)
                except Refused as exc:
                    code = _refusal(exc.code, **exc.details)
                except (OSError, ValueError, subprocess.SubprocessError, SystemExit):
                    code = _refusal("relay_review_operation_unavailable")
                finally:
                    _set_environment(saved)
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


def _launch_identity(task: str) -> tuple[Path, str] | None:
    """The peer's private launch directory and nonce. Only main can attest liveness or grants."""
    from lu_machinery.common.safe_open import safe_open_below
    from lu_machinery.dispatcher.ownership import TASK_ID_ENV
    from lu_machinery.dispatcher.placement_base import run_hash

    launch = os.environ.get("LU_PLACED_LAUNCH")
    if not launch or task != os.environ.get(TASK_ID_ENV):
        return None
    # The read-only broker restores the host task store. Its runtime base remains
    # the launcher's private .task, masked from the sandbox by write_boundary.
    view = Path(os.environ.get("LU_TASKS_DIR" if placed_review() else "LU_RUNTIME_TMP_BASE_ROOT", ""))
    if not view.is_absolute() or view.name != ".task":
        return None
    try:
        directory = os.open(view, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != stat.S_IRWXU:
                return None
            fd = safe_open_below(directory, "task.json", os.O_RDONLY)
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(REPLY_MAX_BYTES + 1)
        if len(data) > REPLY_MAX_BYTES:
            return None
        record = json_depth.loads(data, max_depth=64)  # not-a-parameter: placement document depth
    except (OSError, ValueError, RecursionError):
        return None
    if (not isinstance(record, dict) or record.get("task_id") != task or record.get("schema_version") != 2
            or "orchestrator" in record or not isinstance(nonce := record.get("run_nonce"), str)
            or not _NONCE.fullmatch(nonce) or not launch.startswith(f"{task}:{run_hash(task, nonce)}:")):
        return None
    return view, nonce


def _worker_nonce(alias: str, task: str) -> str:
    """Only skip scope for an immutable nonce the requested verb checks on main."""
    identity = _launch_identity(task)
    return identity[1] if identity else task_scope(alias, task)["run_nonce"]


def _connection_options(alias: str, config: Path | None, task: str) -> tuple[Path | None, list[str]]:
    """One bounded login per launch. Each channel still runs the original forced command."""
    if config is None or not (identity := _launch_identity(task)):
        return None, []
    try:
        source = config.stat()
    except OSError:
        return None, []
    # A relative socket fits even in a deeply nested launch. Separate aliases for the
    # same host/user, and stop using a master if the top-level configuration changes.
    key = (identity[1], alias, str(config), source.st_dev, source.st_ino, source.st_ctime_ns)
    path = ".relay-" + hashlib.sha256(repr(key).encode()).hexdigest()
    return identity[0], ["-S", path, "-o", "ControlMaster=auto", "-o", f"ControlPersist={int(SSH_TIMEOUT_S)}",
                         "-o", f"ServerAliveInterval={int(SSH_TIMEOUT_S // 3)}", "-o", "ServerAliveCountMax=2"]


def _ssh(alias: str, request: Mapping[str, Any], body: str | None) -> subprocess.CompletedProcess[bytes]:
    """One request to main's relay over ``ssh [-F <config>] <alias>``; raises ``OSError`` or ``TimeoutExpired``."""
    if not _ALIAS.fullmatch(alias):
        raise ValueError(f"{RELAY_ENV} must name an ssh host alias")
    config = _ssh_config_path()
    cwd, options = _connection_options(alias, config, request["task"])
    text = json.dumps(dict(request), separators=(",", ":"), sort_keys=True)
    # When the per-user config exists, "-F <config>" skips /etc/ssh/ssh_config (ssh(1)), which fails permission
    # checks inside user namespaces where root-owned files appear as nobody. One argument after "--": ssh sends
    # it as SSH_ORIGINAL_COMMAND; "-n" keeps a reply-only verb from reading the caller's stdin.
    argv = [
        "ssh", *(() if config is None else ("-F", str(config))), "-T", "-o", "BatchMode=yes",
        *options,
        *(() if body is not None else ("-n",)), "--", alias, text,
    ]
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        argv, cwd=cwd, input=body.encode("utf-8") if body is not None else None,
        # A started review's ID and nonce reach the caller as main sends them, not when ssh ends (#3320).
        stdout=None if request["verb"] == "review-dispatch" else subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=SSH_TIMEOUT_S, check=False)


def forward(alias: str, request: Mapping[str, Any], body: str | None = None) -> int:
    """The peer's half: send one request to main's relay and pass its reply and exit status through."""
    from lu_machinery.dispatcher.ownership import TASK_ID_ENV

    legacy_mail = False
    try:
        # The read-only broker inherits the launch marker, never the writer worktree marker.
        if (os.environ.get("LU_PLACED_LAUNCH") and not placed_coordinator()
                and (request["verb"] in {"receive", "ack"} or (request["verb"] == "publish" and not placed_review()))):
            task = os.environ.get(TASK_ID_ENV, "")
            if not task or request["task"] != task:
                return _refusal("relay_sender_mismatch")
            nonce = task_scope(alias, task)["run_nonce"] if request["verb"] == "publish" else _worker_nonce(alias, task)
            request = {**request, "nonce": nonce}
        # Status already carries a coordinator nonce and uses the authority's turn check.
        if (request["verb"] == "publish" and request.get("kind") != "status"
                and placed_review() and not placed_coordinator()):
            task = os.environ.get(TASK_ID_ENV, "")
            if not task or request["task"] != task:
                return _refusal("relay_sender_mismatch")
            if set(request["recipients"] or ()) - {CTO_RECIPIENT}:
                # An older authority rejects a nonce even for the worker's own dispatcher.
                # Preserve that route on the original wire. Never retry a publish.
                scope = task_scope(alias, task, include_worker_mail=True)
                legacy_mail = not scope["worker_mail"]
                if not legacy_mail:
                    request = {**request, "nonce": scope["run_nonce"]}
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
    if legacy_mail and done.returncode == EXIT_REFUSED and b"relay_recipient_refused" in done.stdout:
        sys.stderr.write("relay_worker_publish_upgrade_required: upgrade the authority for worker mail.\n")
    if done.returncode == 255:  # ssh's own failure: connection, authentication or host key
        if not done.stdout:
            sys.stdout.write(json.dumps({"error": "relay_unreachable", "content_included": False}) + "\n")
        return EXIT_REFUSED
    return done.returncode


def task_scope(alias: str, task: str, *, include_status: bool = False, include_stop: bool = False,
               include_worker_mail: bool = False) -> dict[str, Any]:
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
    if launch := os.environ.get("LU_PLACED_LAUNCH"):
        from lu_machinery.dispatcher.placement_base import run_hash

        nonce = scope.get("run_nonce")
        if not isinstance(nonce, str) or not launch.startswith(f"{task}:{run_hash(task, nonce)}:"):
            raise ValueError("relay_scope_run_mismatch")
    if include_worker_mail:
        scope = {**scope, "worker_mail": reply.get("worker_mail") is True}
    if include_stop:
        scope = {**scope, "unread_stop": reply.get("unread_stop")}
    if include_status:
        from lu_machinery.dispatcher import queue, store

        if reply.get("status") not in store.ACTIVE:
            raise ValueError("relay_scope_invalid")
        out: dict[str, Any] = {**scope, "status": reply["status"]}
        if reply.get("priority") == queue.OWNER_PRIORITY:
            out["priority"] = queue.OWNER_PRIORITY
            if isinstance(reason := reply.get("priority_reason"), str) and reason.strip():
                out["priority_reason"] = reason.strip()
        elif "priority" in reply and reply["priority"] is not None:
            raise ValueError("relay_scope_invalid")
        return out
    return dict(scope)


def placed_review() -> bool:
    from lu_machinery.dispatcher.ownership import PLACED_WORKTREE_ENV

    return bool(os.environ.get(PLACED_WORKTREE_ENV))


def placed_coordinator() -> bool:
    """True only inside a placed coordinator turn (both worktree and turn-bound LU_INBOX_WORKER are present)."""
    from lu_machinery.dispatcher.ownership import TASK_ID_ENV

    if not placed_review():
        return False
    task = os.environ.get(TASK_ID_ENV, "").strip()
    if not task:
        return False
    return extract_coordinator_worker_nonce(task, os.environ.get("LU_INBOX_WORKER", "").strip()) is not None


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
        if verb == "usage" and placed_coordinator():
            nonce = extract_coordinator_worker_nonce(task, os.environ.get("LU_INBOX_WORKER", ""))
        elif verb == "review-wait":
            nonce = _worker_nonce(alias, task)
        else:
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
            code, output = response.returncode, response.stdout or b""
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


def extract_coordinator_worker_nonce(task_id: str, worker_id: str) -> str | None:
    """Extract the 32-hex run nonce from an orchestrator ``<task_id>-<run_nonce>`` worker ID, else None."""
    prefix = f"{task_id}-"
    if not _TASK.fullmatch(task_id) or not worker_id.startswith(prefix):
        return None
    candidate = worker_id[len(prefix):]
    return candidate if _NONCE.fullmatch(candidate) else None


def coordinator_identity(alias: str, *, task: str | None = None, nonce: str | None = None) -> tuple[str, str]:
    """Resolve the calling placed coordinator's ``(task_id, run_nonce)`` on the peer side."""
    from lu_machinery.dispatcher.ownership import TASK_ID_ENV

    resolved_task = (task if task is not None else os.environ.get(TASK_ID_ENV, "")).strip()
    if not _TASK.fullmatch(resolved_task):
        raise ValueError("relay_coordinator_identity_unavailable")
    resolved_nonce = nonce.strip() if isinstance(nonce, str) and nonce.strip() else None
    if resolved_nonce is None:
        inbox_worker = os.environ.get("LU_INBOX_WORKER", "").strip()
        resolved_nonce = extract_coordinator_worker_nonce(resolved_task, inbox_worker)
    if resolved_nonce is None:
        scope_nonce = task_scope(alias, resolved_task).get("run_nonce")
        resolved_nonce = scope_nonce if isinstance(scope_nonce, str) else None
    if not isinstance(resolved_nonce, str) or not _NONCE.fullmatch(resolved_nonce):
        raise ValueError("relay_coordinator_identity_unavailable")
    return resolved_task, resolved_nonce


def coordinator_call(
    verb: str,
    fields: Mapping[str, Any],
    body: str | None = None,
    *,
    task: str | None = None,
    nonce: str | None = None,
) -> tuple[int, str]:
    """Send one bounded coordinator relay request and return ``(returncode, stdout)`` or raise ``ValueError``."""
    alias = os.environ.get(RELAY_ENV, "").strip()
    if not _ALIAS.fullmatch(alias):
        raise ValueError("relay_coordinator_identity_unavailable")
    resolved_task, resolved_nonce = coordinator_identity(alias, task=task, nonce=nonce)
    request = {key: value for key, value in fields.items() if value is not None}
    request.update(verb=verb, task=resolved_task, nonce=resolved_nonce)
    try:
        parse_request(json.dumps(request, separators=(",", ":"), sort_keys=True))
    except Refused as exc:
        raise ValueError(exc.code) from None
    try:
        response = _ssh(alias, request, body)
    except _ConfigRefused as exc:
        raise ValueError(exc.code) from None
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("relay_unreachable") from None
    if response.returncode == 255:
        detail = _ssh_stderr_summary(response.stderr)
        raise ValueError(f"relay_unreachable: {detail}" if detail else "relay_unreachable")
    if len(response.stdout) > REPLY_MAX_BYTES:
        raise ValueError("relay_reply_too_large")
    return response.returncode, response.stdout.decode("utf-8", "replace")


def coordinator_forward(
    verb: str,
    fields: Mapping[str, Any],
    body: str | None = None,
    *,
    task: str | None = None,
    nonce: str | None = None,
) -> int:
    """Peer's half for bounded coordinator verbs: resolve identity, validate locally, and forward via SSH."""
    alias = os.environ.get(RELAY_ENV, "").strip()
    if not _ALIAS.fullmatch(alias):
        sys.stdout.write(json.dumps({"error": "relay_unreachable", "content_included": False}) + "\n")
        sys.stderr.write(f"{RELAY_ENV} must name an ssh host alias\n")
        return EXIT_REFUSED
    try:
        resolved_task, resolved_nonce = coordinator_identity(alias, task=task, nonce=nonce)
    except ValueError as exc:
        code = str(exc) if _SAFE_REFUSAL_CODE.fullmatch(str(exc)) else "relay_coordinator_identity_unavailable"
        sys.stdout.write(json.dumps({"error": code, "content_included": False}) + "\n")
        sys.stderr.write(f"{exc}\n")
        return EXIT_REFUSED
    request = {key: value for key, value in fields.items() if value is not None}
    request.update(verb=verb, task=resolved_task, nonce=resolved_nonce)
    try:
        parse_request(json.dumps(request, separators=(",", ":"), sort_keys=True))
    except Refused as exc:
        return _refusal(exc.code, **exc.details)
    return forward(alias, request, body)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="peer_relay", formatter_class=argparse.RawDescriptionHelpFormatter,
        description=f"{__doc__.splitlines()[0]}\nFor the forced command only. Workers use the Fleet Comms CLI.",
        epilog="""Example: .venv/bin/python -I -m lu_machinery.fleet_comms.peer_relay --server review-peer
Outputs: One command reply. A publish creates deliveries for the named recipients.
Both sides must support worker mail. On an upgrade refusal, retry with the same key after upgrading.
Exit codes: 0 on success, 3 on relay refusal, otherwise the command's status.
Related: docs/runbooks/placement.md""",
    )
    parser.add_argument("--server", required=True, help="The peer's placement name, e.g. review-peer")
    args = parser.parse_args(argv)
    if not _SERVER.fullmatch(args.server) or args.server == "main":
        parser.error("--server must name a peer placement server")
    return serve(args.server, os.environ.get("SSH_ORIGINAL_COMMAND"), sys.stdin.buffer)


if __name__ == "__main__":
    raise SystemExit(main())

"""Sign-in health of the subscription accounts, for the machinery home page.

Each Claude subscription label is asked ``claude auth status --json`` with its
own ``CLAUDE_CONFIG_DIR`` (the probe dispatcher admission runs before every
labelled launch). A Codex subscription label is signed in only when the
provider accepted its login (``codex_accounts.login_report``): ``codex login
status`` says "Logged in" for any login file, an ended one too. An ended, rejected
or missing login is signed out; one that could not be checked is unknown.
After the probes, each refresh asks every placement server for its own logins. The server runs
the same probes (``placed_logins``) and answers with labels, dates and codes. These answers and
main's own feed the page (``servers``), the Monitor's first line (``needed_sign_ins``) and the
alarms (``_raise_alarms``, ``_warn_of_ends``), so nobody asks a provider a second time.
Each AGY account reads the account quota response from ``agy usage --json`` on its own home.
Grok, on main only, reads the login message from ``grok models``. Both use the CLI's explicit signed-out
response. A row carries the account label, provider and sign-in state, with
the sign-in end date where available. An account that a server never had has no row. The response omits
email, organization, account id, directory and credentials. A probe that
fails, misses its deadline, exits without a recognized answer, or prints more than ``_MAX_OUTPUT_BYTES`` is
unknown (``None``), never signed in or out; output beyond the cap is never
buffered, and the probe's process group is killed on every path (``_run``).

The probes run in one background thread, never on the request path. The
serving function returns the last snapshot and starts a refresh when the
snapshot is missing or older than ``TTL_S``. Until the first snapshot exists,
``state`` is ``pending``. In a snapshot that no refresh replaced for ``_OLD_S``
every login is unknown (``cached_snapshot``, and ``expire`` for the copy that the snapshot store serves).

``plan_facts`` reads the plan facts no tool can read (plan name, monthly
renewal, banked resets, the end date of a cancelled plan) from
``subscription_ends.json`` in the machinery user config directory
(``LU_SUBSCRIPTION_ENDS_FILE`` overrides; empty means none). Each top-level key
is a pool (``claude_a``, ``claude_b``, ``codex_a``, ``codex_b``, ``agy``,
``grok``). Its value is either the old form, an end date or
``null`` (cancelled, end date not yet known), or an object. The values below
are placeholders:

    {"claude_a": {"plan": "Example plan", "renews_on": "2000-01-15",
                  "banked_resets": [{"kind": "weekly reset", "count": 1, "expires_on": "2000-02-01"}]},
     "grok": {"plan": "Example plan", "ends_on": "2000-01-31"},
     "codex_b": "2000-01-31"}

``renews_on`` is any past or future renewal date; the next monthly renewal is
derived from it. ``ends_on`` marks a cancelled plan (``null``: end date not yet
known), which has no renewal. ``banked_resets`` lists what is banked (an empty
list is a known zero); ``expires_on`` may be ``null``. Every field is
optional; an unknown field, a bad value or a file over 4 KiB makes the whole
file invalid, so nothing is half-read. The facts stay on the host; a missing
or invalid file yields no facts and a reason. ``subscription_ends`` keeps the
older view: the cancelled pools and their end dates.
"""

from __future__ import annotations

import calendar
import contextlib
import hashlib
import os
import selectors
import shutil
import signal
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from lu_machinery import state_paths
from lu_machinery.agent_runtime.adapters.grok_build import GROK_APP_NAME, parse_grok_build_version
from lu_machinery.agent_runtime.agy_accounts import (
    AGY_ACCOUNT_LABELS,
    AGY_NOT_HERE_CODES,
    AGY_SIGNED_OUT_CODES,
    DEFAULT_AGY_ACCOUNT,
    AgyAccountRefused,
    agy_login_home,
)
from lu_machinery.agent_runtime.attempt_boundary import (
    CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS,
    DEFAULT_CLAUDE_ACCOUNT,
    ClaudeAccountRefused,
    _claude_config_account_uuid,
    _open_claude_directory,
    _refuse_claude_launch,
    load_claude_account_binding,
)
from lu_machinery.agent_runtime.codex_accounts import (
    _TRY_AGAIN_CODES,
    CODEX_SUBSCRIPTION_ACCOUNTS,
    DEFAULT_CODEX_ACCOUNT,
    NOT_HERE_CODES,
    SIGN_IN_CODES,
    SIGNED_OUT_CODES,
    claude_login_report,
    login_report,
    resolve_codex_account_label,
)
from lu_machinery.common import json_depth, user_config
from lu_machinery.common.repo_root import MachineryConfigError, project_interpreter
from lu_machinery.common.scratch import ensure_scratch_root
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher import placement
from lu_machinery.host_context import SandboxStateContext
from lu_machinery.review.model_catalog import grok_is_open

from .claude_account_usage import _CREDENTIALS, Facts, _await_exit, _facts, _ProbeFailed, child_env

if TYPE_CHECKING:
    from lu_machinery.dispatcher.hands_ssh import SshHands

TTL_S = 600.0
GROK_TTL_S = 3600.0  # not-a-parameter: owner hard cap of one grok models call per hour
GROK_NOT_CHECKED = "not_checked"
_PROBE_TIMEOUT_S = 30
_MAX_OUTPUT_BYTES = 64 * 1024
_SUBSCRIPTION_ENDS_FILE = "subscription_ends.json"
_SUBSCRIPTION_ENDS_MAX_BYTES = 4096
_PLAN_FIELDS = frozenset({"plan", "renews_on", "ends_on", "banked_resets"})
_MAX_BANKED_ENTRIES = 10
_MAX_BANKED_COUNT = 999
# Display names: account a/b, the names the usage rows use.
_CLAUDE_NAMES = {DEFAULT_CLAUDE_ACCOUNT: "Claude a", "b": "Claude b"}
_CODEX_NAMES = {DEFAULT_CODEX_ACCOUNT: "Codex a", "b-sub": "Codex b"}
_AGY_NAMES = {f"agy:{label}": "AGY" if label == DEFAULT_AGY_ACCOUNT else f"AGY {label}" for label in AGY_ACCOUNT_LABELS}
# What a placed run can sign in with. Grok runs on main alone, so only main asks for it.
_PLACED_NAMES = {**_CODEX_NAMES, **_CLAUDE_NAMES, **_AGY_NAMES}
_LOGIN_NAMES = {**_PLACED_NAMES, "grok": "Grok"}
_CLAUDE_SIGNED_OUT = {"claude_account_credentials_expired", "claude_account_credentials_missing",
                      "claude_account_login_rejected", "claude_account_config_dir_missing"}
_CLAUDE_SIGN_IN = _CLAUDE_SIGNED_OUT | {"claude_account_renewal_unknown", "claude_account_renewal_refused"}
# What only a person repairs. Grok's sign-in joins once work can wait for it (:func:`_sign_in_codes`).
_SIGN_IN = SIGN_IN_CODES | _CLAUDE_SIGN_IN | AGY_SIGNED_OUT_CODES
OWNER_EMAIL_ERRORS = frozenset({"unconfigured", "refused", "unconfirmed", "unavailable"})
_NATIVE_SIGNED_OUT = AGY_SIGNED_OUT_CODES | {"grok_not_logged_in"}


def _sign_in_codes() -> set[str]:
    """What the first line names: Grok's sign-in only while the catalog lets a Grok model run (#3980)."""
    return set(_SIGN_IN) | ({"grok_not_logged_in"} if grok_is_open() else set())


_ABSENT = NOT_HERE_CODES | AGY_NOT_HERE_CODES | {"claude_account_binding_missing", "grok_unbound"}
_CLAUDE_TEXT_FIELDS = ("authMethod", "subscriptionType")
_SERVER_TIMEOUT_S = 60.0  # not-a-parameter: a server's probes run side by side and end within 35 seconds
_PUBLISH_TIMEOUT_S = 60.0  # not-a-parameter: one local command
_SERVICE = "lu_machinery.api.snapshot_collector"  # the Monitor's process that collects, by the name it is started with
_SERVER_SILENT = "codex_account_server_silent"
_NOT_CHECKED = "codex_account_login_unverified"
_SILENT_LOGIN = "silent"
_OLD_READING = "reading_too_old"
_OLD_S = 2 * TTL_S  # one refresh was missed; the Monitor's first line uses the same bound
# Nobody answered: that says nothing about the login.
_SILENT = {_NOT_CHECKED, _SERVER_SILENT, "claude_account_identity_unavailable", "probe_failed", "probe_timeout",
           "unreadable_status", "claude_cli_not_found", "agy_cli_not_found", "grok_cli_not_found"}
# One unanswered question can be a short outage: this is how long it must last before it is an alarm.
_SILENCE_S = 1800.0  # not-a-parameter: three refreshes in a row
_EARLY_HOURS = (2, 24)  # not-a-parameter: the two times before a known end that #2942 asks for

_lock = threading.Lock()
_snapshot: dict[str, Any] | None = None
_snapshot_at = 0.0
_refreshing = False
_grok_checked_at = 0.0
_grok_cached: list[dict[str, Any]] | None = None


@dataclass
class _Problem:
    """One problem of one login from the first refresh that finds it to the first that does not."""

    since: int | None  # as its server tells it
    started: int  # what the message says; main's own time when the server cannot tell
    told: bool = False


# Only the refresh thread uses these, and only one runs at a time.
_problems: dict[tuple[str, str | None, str], _Problem] = {}  # by server, account and code, any silence as _SILENT_LOGIN
_had: set[tuple[str, str]] = set()  # each server's accounts, since this process started
_told_ends: set[tuple[str, str, str, int]] = set()  # by server, account, end and hours before it
_unsent: list[str] = []  # messages that Fleet Comms did not take yet, also when all is well again


def _cli(name: str) -> str | None:
    """The provider CLI on PATH, else in ``~/.local/bin`` (the service PATH lacks it)."""
    found = shutil.which(name)
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / name
    return str(fallback) if fallback.is_file() and os.access(fallback, os.X_OK) else None


def _child_env(extra: Mapping[str, str]) -> dict[str, str]:
    """PATH, HOME and locale only, plus the account's own directory variable."""
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL") if os.environ.get(name)}
    env["HOME"] = str(Path.home())
    env.update(extra)
    return env


def _run(argv: list[str], env: dict[str, str], cwd: Path, *, with_stderr: bool) -> tuple[int, bytes] | None:
    """Exit status and output (stdout, plus stderr when asked) of one complete probe, or ``None``.

    The pattern of ``claude_account_usage._run_codexbar``: the child leads its
    own process group, and one deadline covers reading and exit. A probe is
    complete only when, before the deadline, the leader has exited and every
    holder of the pipe has closed it with at most ``_MAX_OUTPUT_BYTES``
    written. Anything else (timeout, overflow, a read error, a descendant still
    holding the pipe) is ``None``. On every path the whole group is killed
    before the leader is reaped, and the pipe is closed; no thread is left.
    """
    deadline = time.monotonic() + _PROBE_TIMEOUT_S
    try:
        # Fixed argv from a resolved CLI path, no shell, minimal environment.
        proc = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if with_stderr else subprocess.DEVNULL,
            close_fds=True, start_new_session=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    output = bytearray()
    try:
        complete = _collect(proc, output, deadline)
    except (AttributeError, OSError, _ProbeFailed):
        complete = False
    finally:
        # The leader is running or an unreaped zombie here, so its group id
        # cannot have been reused yet.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        returncode = proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
    return (returncode, bytes(output)) if complete else None


def _collect(proc: subprocess.Popen[bytes], output: bytearray, deadline: float) -> bool:
    """Read the probe's pipe until end of file and its leader's exit, without reaping it."""
    stdout = proc.stdout
    if stdout is None:
        return False
    with selectors.DefaultSelector() as selector:
        selector.register(stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                return False
            chunk = os.read(stdout.fileno(), _MAX_OUTPUT_BYTES + 1 - len(output))
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > _MAX_OUTPUT_BYTES:
                return False
    # The existing portable wait reserves the leader's PID until group cleanup.
    # No pidfd API is required, and pipe EOF alone never proves leader completion.
    _await_exit(proc.pid, deadline)
    return True


def _iso_or_none(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short_text(value: Any) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= 40 and value.isprintable():
        return value
    return None


def _claude_fields(label: str) -> dict[str, Any]:
    return {"account": _CLAUDE_NAMES.get(label, f"Claude {label}"), "provider": "claude"}


def _selected_claude(label: str) -> tuple[Path, str, Facts | None]:
    """Where ``label``'s login is, the account it is bound to, and stat facts that change when the login does."""
    if label == DEFAULT_CLAUDE_ACCOUNT:
        directory = Path.home() / ".claude"
        account = _claude_config_account_uuid(Path.home() / ".claude.json") or ""
    else:
        binding = load_claude_account_binding(label)
        directory, account = binding.config_dir, binding.account_uuid
    return directory, account, _facts(directory / _CREDENTIALS)


def _claude_row(label: str) -> dict[str, Any]:
    """What the CLI says about ``label``'s login. It asks nobody whose login that is: ``claude_login_report`` just did."""
    row = _claude_fields(label)
    claude = _cli("claude")
    if claude is None:
        return {**row, "logged_in": None, "error": "claude_cli_not_found"}
    try:
        expected_directory, expected_account, _ = _selected_claude(label)
        with contextlib.ExitStack() as checked:
            # The default login is bound to the host's sibling .claude.json;
            # only a separately bound label has an in-directory global config to admit.
            if label != DEFAULT_CLAUDE_ACCOUNT:
                directory = checked.enter_context(_open_claude_directory(expected_directory))
                _refuse_claude_launch(directory, expected_account, os.environ)
            with tempfile.TemporaryDirectory(prefix="lu-login-", dir=ensure_scratch_root()) as home:
                sandbox = Path(home)
                result = _run(
                    [claude, "--setting-sources", "project,local", "auth", "status", "--json"],
                    child_env(expected_directory, sandbox=sandbox), sandbox, with_stderr=False,
                )
    except ClaudeAccountRefused as exc:
        return {**row, "logged_in": None, "error": exc.code}
    except OSError:
        return {**row, "logged_in": None, "error": "probe_failed"}
    if result is None:
        return {**row, "logged_in": None, "error": "probe_failed"}
    try:
        data = json_depth.loads(result[1], max_depth=512)
    except ValueError:
        data = None
    # Claude exits 1 for its normal signed-out answer. No other failed probe is a reading.
    if result[0] != 0 and not (result[0] == 1 and isinstance(data, dict) and data.get("loggedIn") is False):
        return {**row, "logged_in": None, "error": "probe_failed"}
    if not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
        return {**row, "logged_in": None, "error": "unreadable_status"}
    if data["loggedIn"] and (
        data.get("authMethod") != "claude.ai" or data.get("apiProvider") != "firstParty"
        or data.get("configDirectory") != str(expected_directory)
        or data.get("accountUuid", expected_account) != expected_account
    ):
        return {**row, "logged_in": None, "error": "claude_account_auth_method_conflict"}
    row["logged_in"] = data["loggedIn"]
    for name in _CLAUDE_TEXT_FIELDS:
        row[name] = _short_text(data.get(name))
    row["expires_at"] = _iso_or_none(data.get("loginExpiresAt"))
    return row


def _login_row(login: Mapping[str, Any]) -> dict[str, Any]:
    """A login's answer, of main or of another server, as the page shows it."""
    label, code = login["account"], login["code"]
    if label in _CODEX_NAMES:
        return _codex_row(login)
    if label not in _CLAUDE_NAMES:  # neither AGY nor Grok tells an end
        row: dict[str, Any] = {
            "account": _LOGIN_NAMES[label], "provider": label.partition(":")[0],
            "logged_in": True if code is None else False if code in _NATIVE_SIGNED_OUT else None, "error": code,
        }
        if label == "grok":
            row["app"] = login.get("app") or GROK_APP_NAME
            row["version"] = login.get("version") or "unknown"
            row["auth_provider"] = login.get("auth_provider") or "cursor"  # not-a-parameter: fixed auth provider label
        return row
    works = code is None or (code.startswith("claude_account_renewal_") and login["ends_at"] is not None)
    return {**_claude_fields(label),
            "logged_in": True if works else False if code in _CLAUDE_SIGNED_OUT else None,
            "error": code, "expires_at": login["ends_at"], "expiry_reported": login["ends_at"] is not None}


def _codex_row(login: Mapping[str, Any]) -> dict[str, Any]:
    """A ``login_report`` row as the page shows it. A login whose renewal has a problem still works."""
    code = login["code"]
    works = code is None or code.startswith("codex_account_renewal_")
    return {"account": _CODEX_NAMES.get(login["account"], f"Codex {login['account']}"), "provider": "codex",
            "logged_in": True if works else False if code in SIGNED_OUT_CODES else None, "error": code,
            "expires_at": login["ends_at"], "expiry_reported": login["ends_at"] is not None}


def _agy_login(returncode: int, output: bytes) -> bool | None:
    if returncode == 1 and any(
        line.startswith(b"Error: Please sign in to view account usage.")
        or line == b"Please sign in to view account usage"
        for line in output.splitlines()
    ):
        return False
    if returncode != 0:
        return None
    try:
        payload = json_depth.loads(output, max_depth=64)  # not-a-parameter: JSON parse safety bound
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS" or payload.get("error"):
        return None
    command = payload.get("command")
    if not isinstance(command, dict) or command.get("error") or command.get("status", "SUCCESS") != "SUCCESS":
        return None
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if isinstance(groups, list) and any(
        isinstance(group, dict) and bool(group.get("name"))
        and isinstance(group["name"], str) and isinstance(group.get("buckets"), list)
        for group in groups
    ):
        return True
    return None


def _grok_login(returncode: int, output: bytes) -> bool | None:
    """Parse Grok Build 2.x Cursor sign-in from ``grok status --format json`` or ``grok models``.

    Extracts only the boolean sign-in state and discards every other field
    (userInfo, email, name, userId, tokens) immediately.
    """
    try:
        payload = json_depth.loads(output, max_depth=64)  # not-a-parameter: JSON parse safety bound
    except (ValueError, RecursionError):
        payload = None
    if isinstance(payload, dict):
        is_auth = payload.get("isAuthenticated")
        if isinstance(is_auth, bool):
            if returncode == 0:
                return is_auth
            return False if is_auth is False else None
    lines = output.splitlines()
    signed_in = b"You are logged in with cursor.com." in lines
    signed_out = b"You are not authenticated." in lines
    if returncode == 0 and signed_in != signed_out:
        return signed_in
    return None


def _grok_app_version(home: str) -> tuple[str, str]:
    """Read Grok Build 2.x app name and version locally via ``grok --version``."""
    cli = _cli("grok")
    if cli is None:
        return GROK_APP_NAME, "unknown"
    try:
        env = _child_env({"GROK_HOME": home, "LC_ALL": "C"})
        with tempfile.TemporaryDirectory(prefix="lu-login-", dir=ensure_scratch_root()) as cwd:
            result = _run([cli, "--version"], env, Path(cwd), with_stderr=False)
    except (OSError, AttributeError):
        result = None
    if result is None or result[0] != 0:
        return GROK_APP_NAME, "unknown"
    version = parse_grok_build_version(result[1].decode("utf-8", "replace"))
    return GROK_APP_NAME, version or "unknown"


def _native_row(
    name: str, command: tuple[str, ...], settings: Mapping[str, str], read_login: Callable[[int, bytes], bool | None],
) -> dict[str, Any]:
    provider = command[0]
    row: dict[str, Any] = {"account": name, "provider": provider, "logged_in": None}
    cli = _cli(provider)
    if cli is None:
        return {**row, "error": f"{provider}_cli_not_found"}
    try:
        env = _child_env({**settings, "LC_ALL": "C"})
        with tempfile.TemporaryDirectory(prefix="lu-login-", dir=ensure_scratch_root()) as cwd:
            result = _run([cli, *command[1:]], env, Path(cwd), with_stderr=True)
    except OSError:
        result = None
    if result is None:
        return {**row, "error": "probe_failed"}
    logged_in = read_login(*result)
    if logged_in is None:
        return {**row, "error": "unreadable_status" if result[0] == 0 else "probe_failed"}
    return {**row, "logged_in": logged_in}


def _claude_logins(label: str) -> list[dict[str, Any]]:
    try:
        asked = _selected_claude(label)
    except (ClaudeAccountRefused, OSError):
        asked = None  # the report names what is wrong
    # A working CLI can mask a lost exchange until expiry, so the renewal's own evidence comes first.
    report = claude_login_report(label)
    if label == DEFAULT_CLAUDE_ACCOUNT and report[0]["code"] == "claude_account_config_dir_missing":
        return [_login_problem(label, "claude_account_binding_missing")]  # Claude was never used here
    if report[0]["code"]:
        return report
    row = _claude_row(label)
    try:
        same = _selected_claude(label) == asked
    except (ClaudeAccountRefused, OSError):
        same = False
    if not same:  # the login was replaced meanwhile, so the provider's answer is about another one
        return [_login_problem(label, "claude_account_identity_unavailable")]
    code = row.get("error") or ("claude_account_credentials_missing" if row.get("logged_in") is False else None)
    # The end of the sign-in. The report names that of the access, which a timer renews every few hours.
    return [{**_login_problem(label, code), "ends_at": row.get("expires_at")}]


def _agy_logins(label: str) -> list[dict[str, Any]]:
    try:
        home = agy_login_home(label.removeprefix("agy:"))
    except AgyAccountRefused as exc:
        return [_login_problem(label, exc.code)]
    row = _native_row(_LOGIN_NAMES[label], ("agy", "usage", "--json"), {"HOME": str(home)}, _agy_login)
    return [_login_problem(label, row.get("error") or ("agy_account_login_rejected" if row.get("logged_in") is False else None))]


def _grok_login_from_usage(label: str) -> list[dict[str, Any]]:
    """While no Grok model is open, infer sign-in only from the usage reading the Monitor already has."""
    from . import subscription_usage, subscriptions  # noqa: PLC0415  # lazy-ok: avoid import cycle

    now = datetime.now(UTC)
    grok = subscriptions.GROK_POOL
    cache, _ = subscriptions._read_cache()
    cached = subscriptions._cache_account(cache.get("Grok+Cursor"), now, provider=grok)
    if cached["reading"]["status"] == "fresh" and cached["weekly"]["status"] == "ok":
        return [_login_problem(label, None)]
    try:
        record = subscription_usage.get_provider_usage_data(grok, kick_refresh=False)
    except (OSError, ValueError, RuntimeError):
        record = None
    if isinstance(record, Mapping) and record.get("freshness") == "fresh":
        if (record.get("login_state") == "NEED_LOGIN" or record.get("probe_state") == "NEED_LOGIN"
                or record.get("error_kind") == "auth"):
            return [_login_problem(label, "grok_not_logged_in")]
        usage = subscriptions._monitor_account(record, now, provider=grok)
        if usage["reading"]["status"] == "fresh" and usage["weekly"]["status"] == "ok":
            return [_login_problem(label, None)]
    return [_login_problem(label, GROK_NOT_CHECKED)]


def _grok_logins(label: str) -> list[dict[str, Any]]:
    global _grok_checked_at, _grok_cached
    home = os.path.abspath(os.environ.get("GROK_HOME") or Path.home() / ".grok")
    if user_config.absent(Path(home)):
        return [_login_problem(label, "grok_unbound")]
    if not grok_is_open():
        return _grok_login_from_usage(label)
    now_mono = time.monotonic()
    with _lock:
        if _grok_cached is not None and now_mono - _grok_checked_at < GROK_TTL_S:
            return [dict(item) for item in _grok_cached]
    app, version = _grok_app_version(home)
    row = _native_row(_LOGIN_NAMES[label], ("grok", "status", "--format", "json"), {"GROK_HOME": home}, _grok_login)
    answer = [{
        **_login_problem(label, row.get("error") or ("grok_not_logged_in" if row.get("logged_in") is False else None)),
        "app": app,
        "version": version,
        "auth_provider": "cursor",  # not-a-parameter: fixed auth provider label
    }]
    with _lock:
        _grok_checked_at = now_mono
        _grok_cached = answer
    return [dict(item) for item in answer]


def _probe_all(labels: Collection[str]) -> list[dict[str, Any]]:
    """What ``login_report`` says about each of ``labels`` on this server: every provider is asked once, all side by side."""
    ask: dict[str, Callable[[str], list[dict[str, Any]]]] = {
        **dict.fromkeys(CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS, _claude_logins),
        **dict.fromkeys(CODEX_SUBSCRIPTION_ACCOUNTS, login_report),
        **dict.fromkeys(_AGY_NAMES, _agy_logins), "grok": _grok_logins}
    answers: dict[str, list[dict[str, Any]]] = {}
    deadline = time.monotonic() + _PROBE_TIMEOUT_S + 5

    def run(label: str) -> None:
        try:
            answer = ask[label](label)
        except Exception:  # one broken probe must not blank the others
            return  # its login has no answer
        if time.monotonic() <= deadline:  # a late answer counts for nothing, also while others are still waited for
            answers[label] = answer

    threads = [threading.Thread(target=run, args=(label,), daemon=True) for label in ask if label in labels]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    return [row for label in ask if label in labels for row in answers.get(label) or [
        _login_problem(label, _NOT_CHECKED if label in _CODEX_NAMES else "probe_timeout")]]


def placed_logins() -> list[dict[str, Any]]:
    """This server's answer to main's question about every sign-in that a placed run can use."""
    return _probe_all(_PLACED_NAMES)


def _login_problem(account: str | None, code: str | None) -> dict[str, Any]:
    return {"account": account, "ends_at": None, "code": code, "since": None}


def _server_answers() -> dict[str, list[dict[str, Any]]]:
    """Each placement server's ``placed_logins`` rows, or one row that it gave no answer. Main asks, because a server has
    no way to send a message outside a running task."""
    try:
        config = placement.PlacementConfiguration.load()
    except placement.PlacementError:
        return {}  # no placement server is configured
    answers = {}
    for server in config.servers:
        try:
            answers[server] = cast("SshHands", config.hands(server)).logins(timeout=_SERVER_TIMEOUT_S)
        except (placement.PlacementError, placement.HandsUnreachable, placement.HandsReplyLost, placement.HandsRefused,
                OSError, ValueError):  # one broken server must not silence the others
            answers[server] = [_login_problem(None, _SERVER_SILENT)]
    return answers


def _expected(server: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``rows`` without the accounts that ``server`` never had. One that it had and no longer has is a problem."""
    _had.update((server, row["account"]) for row in rows if row["account"] and row["code"] not in _ABSENT)
    return [row for row in rows if row["code"] not in _ABSENT or (server, row["account"]) in _had]


def _server_rows(server: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the page shows for ``server``: each account with the gravest thing about it."""
    if rows and rows[0]["account"] is None:  # the server is silent
        rows = [{**rows[0], "account": label} for label in _LOGIN_NAMES
                if label in _CODEX_NAMES or (server, label) in _had]
    return [{"server": server, **row} for row in _account_rows(rows)]


def _gravest(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The first and so the gravest row of each account."""
    gravest: dict[str, dict[str, Any]] = {}
    for row in rows:
        gravest.setdefault(row["account"], row)
    return [*gravest.values()]


def _account_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_login_row(row) for row in _gravest(rows)]


def _is_service() -> bool:
    """Whether this process is the collector of the installed Monitor. A test, a check of the routes or a Monitor that
    somebody starts from a checkout reads logins that nobody works with."""
    started_as = getattr(getattr(sys.modules.get("__main__"), "__spec__", None), "name", None)
    return started_as == _SERVICE and Path(__file__).resolve().is_relative_to(Path(sysconfig.get_path("purelib")).resolve())


def _publish(message: str) -> bool:
    """Send ``message`` to the owner of health findings; whether nothing is left to send. Fleet Comms takes the same text
    only once. Only the service tells anybody anything, and it needs the configured interpreter for that: the Monitor runs
    in the product's environment, from which Fleet Comms takes no message."""
    if not _is_service():
        return True
    key = hashlib.sha256(message.encode()).hexdigest()
    try:
        return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [str(project_interpreter()), "-I", "-m", "lu_machinery.fleet_comms", "channel", "publish", "cto", "-",
             "--sender", "codex-logins", "--source", "codex-logins",
             "--recipient", load_config_data("health_round.yaml")["default_owner"], "--idempotency-key", f"codex-login:{key}"],
            input=message, capture_output=True, text=True, timeout=_PUBLISH_TIMEOUT_S, check=False).returncode == 0
    except (OSError, MachineryConfigError, subprocess.SubprocessError):
        return False


def _raise_alarms(answers: Mapping[str, list[dict[str, Any]]]) -> None:
    """One message for each problem that ``answers`` name, per server, account and time it began.

    Silence repairs nothing: a login's problem lasts until an answer about that login does not name it any more.
    """
    now = int(time.time())
    for server, rows in answers.items():
        named = {(server, row["account"], _SILENT_LOGIN if row["code"] in _SILENT else row["code"]): row
                 for row in rows if row["code"] is not None and row["code"] != GROK_NOT_CHECKED}
        silent = {account for _, account, code in named if code == _SILENT_LOGIN}  # None is the whole server
        for over in [key for key in _problems if key[0] == server and key not in named and silent.isdisjoint({None, key[1]})]:
            del _problems[over]
        for key, row in named.items():
            problem, since = _problems.get(key), row["since"]
            # Older peers date a failed check by the login file, not by the first missed response.
            if row["code"] == "claude_account_identity_unavailable":
                since = None
            if problem is None or (None not in (since, problem.since) and since != problem.since):
                problem = _problems[key] = _Problem(since, since or now)  # another time is another incident
            problem.since = since or problem.since
            if problem.told or (row["code"] in _SILENT and now - problem.started < _SILENCE_S):
                continue
            problem.told = True
            name = _LOGIN_NAMES.get(row["account"], "Every subscription login")
            began = datetime.fromtimestamp(problem.started, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            ends = f" The login ends at {row['ends_at']}." if row["ends_at"] else ""
            section = ("Claude" if row["account"] in _CLAUDE_NAMES else "Codex" if row["account"] in {None, *_CODEX_NAMES}
                       else "AGY and Grok")
            _unsent.append(f"{name} on server {server}: the sign-in needs attention ({row['code']}, since {began}).{ends} "
                           f"See docs/runbooks/account-watch.md, section {section} sign-ins.\n")
    _unsent[:] = [message for message in _unsent if not _publish(message)]


def _due_end(row: dict[str, Any], asked_at: float) -> int | None:
    if row["ends_at"] is None:
        return None
    works, claude = _login_row(row)["logged_in"], row["account"] in _CLAUDE_NAMES
    if works is False or (claude and works is None):
        return None
    end = datetime.fromisoformat(row["ends_at"]).timestamp()
    if end <= time.time():
        return None
    for hours in _EARLY_HOURS:
        if end - asked_at <= hours * 3600:
            # Claude's eight-hour access gets only the later reminder.
            return None if hours == _EARLY_HOURS[-1] and claude and row["code"] is not None else hours
    return None


def _warn_of_ends(answers: Mapping[str, list[dict[str, Any]]], asked_at: float) -> None:
    """One message when a known end was 24 hours away at ``asked_at`` and one at 2 hours, per server, account and end.

    A renewed login names another end, so nothing more comes about the old one. That is why a message that Fleet Comms
    did not take is not kept for later but made again while it is still true. Its text is the same after a restart of
    the Monitor, and Fleet Comms takes the same text once. A login that a timer renews gets here only when that failed:
    Codex starts seven days before the end. For Claude a row with a code names the end of the eight-hour access, which
    is always less than 24 hours away, so only the later message is due.
    """
    _told_ends.intersection_update({key for key in _told_ends if datetime.fromisoformat(key[2]).timestamp() > asked_at})
    for server, rows in answers.items():
        for row in _gravest(rows):
            hours = _due_end(row, asked_at)
            if hours is None:
                continue
            claude = row["account"] in _CLAUDE_NAMES
            access = claude and row["code"] is not None
            key = (server, row["account"], row["ends_at"], hours)
            section, what = "Claude" if claude else "Codex", "eight-hour access" if access else "sign-in"
            if key not in _told_ends and _publish(
                    f"{_LOGIN_NAMES[row['account']]} on server {server}: the {what} ends at {row['ends_at']}, in less than "
                    f"{hours} hours, and was not renewed. See docs/runbooks/account-watch.md, section {section} sign-ins.\n"):
                _told_ends.add(key)


def _owner_accounts() -> set[tuple[str, str]]:
    """The service's saved choice survives a stopped seat. Use the same reader as the launcher."""
    if not _is_service():
        return set()
    from lu_machinery.ops import cto_service  # noqa: PLC0415  # lazy-ok: only the installed collector reads the seat

    seats = load_config_data("health_round.yaml").get("owner_sign_in_seats", {})
    if not seats:
        return set()
    try:
        ctx = cto_service.load_host_context(role="state")
        if isinstance(ctx, SandboxStateContext):
            raise ValueError("no seat selection in a state-only binding")
        provider, account = cto_service.selection(ctx)
        if provider == "codex":  # not-a-parameter: provider tag returned by cto_service.selection
            account = resolve_codex_account_label(account)
        labels = {account} if account in _PLACED_NAMES else set()
    except (OSError, ValueError, cto_service.Refused):
        labels = set(_CLAUDE_NAMES)
    return {(server, label) for server in seats for label in labels}


def _mail_for_login(server: str, label: str, rows: list[dict[str, Any]], asked_at: float) -> str | None:
    """Keep only the current problems and the two stages of the current end, per account.

    Reserve before SMTP. A crash with an unknown outcome is visible and never replays a possibly accepted message.
    A definite refusal can be retried while the problem is current.
    """
    from lu_machinery.fleet_comms.notify import StandaloneEmailNotifier  # noqa: PLC0415  # lazy-ok: collector only
    from lu_machinery.orchestration.task_family.storage import (  # noqa: PLC0415  # lazy-ok: collector only
        advisory_lock,
        atomic_write_json,
    )

    path = state_paths.batch_state_path("monitor-snapshots", "sign-in-mail", f"{server}-{label}.json")
    with advisory_lock(path.with_suffix(".lock")):
        try:
            previous = json_depth.loads(path.read_bytes(), max_depth=4)  # not-a-parameter: bounded receipt shape
        except FileNotFoundError:
            previous = {}
        if not isinstance(previous, dict) or any(
            not isinstance(item, dict) or type(item.get("since")) is not int
            or item.get("status") not in OWNER_EMAIL_ERRORS | {"sent"} for item in previous.values()
        ):
            return "unavailable"
        if not rows:
            return next((item["status"] for item in previous.values() if item["status"] != "sent"), None)
        # A silent check can coexist with a definite fault or a locally known end.
        # Only an answer that the login works clears earlier loss receipts.
        row = rows[0]
        silent = any(item["code"] in _SILENT for item in rows)
        works = _login_row(row)["logged_in"] is True
        current = previous.copy() if silent else {}
        if not silent and not works:
            current.update({code: item for code, item in previous.items()
                            if code.startswith(("codex_account_", "claude_account_"))
                            and item["status"] in {"sent", "unconfirmed"}})
        due: dict[str, tuple[int, int | None, bool]] = {}
        for item in rows:
            code = item["code"]
            if code is not None and code not in _SILENT and code not in _TRY_AGAIN_CODES:
                since = item["since"] or previous.get(code, {}).get("since") or int(asked_at)
                # Keep the inbox idempotency key stable too when the provider gives no date.
                if item["since"] is None:
                    _problems.setdefault((server, label, code), _Problem(None, since))
                due[code] = (since, None, "_renewal_" in code)
        hours = _due_end(row, asked_at)
        # A Claude renewal report names the access end, not the sign-in end. Keep the
        # sign-in receipts until an actual sign-in end replaces them or they expire.
        access = label in _CLAUDE_NAMES and row["code"] is not None
        end = int(datetime.fromisoformat(row["ends_at"]).timestamp()) if row["ends_at"] else None
        for threshold in _EARLY_HOURS:
            stage_key = str(threshold)
            if stage_key in previous:
                saved_end = previous[stage_key]["since"] + threshold * 3600
                if saved_end > asked_at and (access or end is None or end == saved_end):
                    current[stage_key] = previous[stage_key]
                else:
                    current.pop(stage_key, None)
        if hours is not None and end is not None:
            due["access" if access else str(hours)] = (end - hours * 3600, hours, row["code"] is not None)
        for stage, (since, hours, renewal) in due.items():
            saved = previous.get(stage, {})
            if saved.get("since") == since and saved["status"] in {"sent", "unconfirmed"}:
                current[stage] = saved
                continue
            current[stage] = {"since": since, "status": "unconfirmed"}
            atomic_write_json(path, {**previous, **current})
            receipt = StandaloneEmailNotifier().send_sign_in(
                account=_LOGIN_NAMES[label], server=server, since=datetime.fromtimestamp(since, UTC),
                hours=hours, renewal=renewal, key=f"{server}:{label}:{stage}:{since}")
            status = "sent" if receipt.ok else {
                "owner_email_unconfigured": "unconfigured",
                "smtp_unconfirmed": "unconfirmed",
            }.get(receipt.error or "", "refused")
            current[stage]["status"] = status
            atomic_write_json(path, {**previous, **current})
        if current != previous:
            atomic_write_json(path, current)
        return next((item["status"] for item in current.values() if item["status"] != "sent"), None)


def _mail_owners(
    owners: set[tuple[str, str]], answers: Mapping[str, list[dict[str, Any]]], asked_at: float,
) -> dict[tuple[str, str], str]:
    errors = {}
    for server, label in sorted(owners):
        rows = [row for row in answers.get(server, []) if row["account"] == label]
        try:
            error = _mail_for_login(server, label, rows, asked_at)
        except (OSError, ValueError, OverflowError, TypeError):
            error = "unavailable"
        if error:
            errors[server, _LOGIN_NAMES[label]] = error
    return errors


def needed_sign_ins() -> tuple[datetime, list[dict[str, Any]]] | None:
    """From the last refresh that asked every server: its time, and each login that only a person repairs."""
    with _lock:
        snapshot = _snapshot
    if snapshot is None or snapshot.get("servers_read_at") is None:
        return None
    rows = [row for row in snapshot["sign_ins"] if row.get("account") != "Grok" or grok_is_open()]
    return datetime.fromisoformat(snapshot["servers_read_at"]), rows


def _refresh() -> None:
    global _snapshot, _snapshot_at, _refreshing
    try:
        read_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        started = time.monotonic()
        owners = _owner_accounts()
        _had.update(owners)  # a configured seat needs its login even on the first observation
        own = {placement.MAIN: _expected(placement.MAIN, _probe_all(_LOGIN_NAMES))}
        rows = _account_rows(own[placement.MAIN])
        with _lock:  # a server that is slow to answer does not hold up main's own rows
            before = _snapshot or {"servers": [], "servers_read_at": None}
            _snapshot = {**before, "accounts": rows, "read_at": read_at}
            _snapshot_at = started
        others = {server: _expected(server, found) for server, found in _server_answers().items()}
        asked_at = time.time()  # what is sent below can take minutes, in which a login is renewed
        servers = [row for server, found in others.items() for row in _server_rows(server, found)]
        # From every problem, like the alarms: the page shows only the gravest one of a login.
        sign_in = _sign_in_codes()
        sign_ins = [{"server": server, "expires_at": None, **_login_row(row)}
                    for server, found in {**own, **others}.items() for row in found if row["code"] in sign_in]
        with _lock:
            _snapshot = {**_snapshot, "servers": servers, "sign_ins": sign_ins, "servers_read_at": read_at}
        answers = {**own, **others}
        errors = _mail_owners(owners, answers, asked_at)
        if errors:
            with _lock:
                for kind in ("accounts", "servers"):
                    _snapshot[kind] = [
                        {**row, "owner_email_error": error} if (error := errors.get(
                            (row.get("server", placement.MAIN), row["account"]))) else row
                        for row in _snapshot[kind]
                    ]
        _raise_alarms(answers)
        _warn_of_ends(answers, asked_at)
    finally:
        with _lock:
            _refreshing = False


def _aged(rows: list[dict[str, Any]], read_at: str | None, now: datetime) -> list[dict[str, Any]]:
    """``rows``, or that nothing is known any more when they were read too long ago."""
    if read_at is None or (now - datetime.fromisoformat(read_at)).total_seconds() <= _OLD_S:
        return rows
    return [{**row, "logged_in": None, "error": _OLD_READING, "expires_at": None} for row in rows]


def expire(answer: dict[str, Any], now: datetime) -> bool:
    """Age a stored answer of ``/api/runtime/logins`` in place, as ``cached_snapshot`` does; whether that changed it."""
    before = [answer.get("accounts") or [], answer.get("servers") or []]
    # A copy of an older Monitor does not say when the servers were asked: at that time or before.
    for kind, read_at in (("accounts", answer.get("read_at")), ("servers", answer.get("servers_read_at") or answer.get("read_at"))):
        answer[kind] = [{("reason_code" if name == "error" else name): value for name, value in row.items()}
                        for row in _aged(answer.get(kind) or [], read_at, now)]
    return before != [answer["accounts"], answer["servers"]]


def cached_snapshot(now: datetime) -> dict[str, Any] | None:
    """The last sign-in snapshot as it may be shown at ``now``; asks nobody and starts nothing."""
    with _lock:
        snapshot = _snapshot
    if snapshot is None:
        return None
    return {**snapshot, "accounts": _aged(snapshot["accounts"], snapshot.get("read_at"), now),
            "servers": _aged(snapshot.get("servers", []), snapshot.get("servers_read_at"), now)}


_refresh_thread: threading.Thread | None = None


def drain_refresh_for_tests(timeout_s: float = 10.0) -> None:  # not-a-parameter: test-only thread join bound
    """Wait for an in-flight sign-in refresh before test teardown finishes."""
    with _lock:
        thread = _refresh_thread
    if thread is not None and thread is not threading.current_thread() and thread.is_alive():
        thread.join(timeout=timeout_s)
        if thread.is_alive():
            raise RuntimeError(f"account-logins refresh worker still alive after drain: {thread.name}")


def logins_snapshot() -> dict[str, Any]:
    """The last sign-in snapshot; starts one background refresh when it is missing or older than TTL_S."""
    global _refreshing, _refresh_thread
    thread: threading.Thread | None = None
    with _lock:
        snapshot = _snapshot
        due = snapshot is None or time.monotonic() - _snapshot_at > TTL_S
        start = due and not _refreshing
        if start:
            _refreshing = True
            thread = threading.Thread(target=_refresh, name="account-logins-refresh", daemon=True)
            _refresh_thread = thread
    if thread is not None:
        try:
            thread.start()
        except BaseException:
            with _lock:
                _refreshing = False
                if _refresh_thread is thread:
                    _refresh_thread = None
            raise
    shown = cached_snapshot(datetime.now(UTC))
    return {"state": "pending", "accounts": [], "servers": [], "read_at": None} if shown is None else {"state": "ok", **shown}


class _InvalidFacts(ValueError):
    """A plan-facts value outside the documented schema."""


def _fact_day(value: Any) -> date:
    if not isinstance(value, str) or len(value) != 10:
        raise _InvalidFacts
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _InvalidFacts from None


def _fact_date(value: Any) -> date | None:
    """A date, or ``None`` for an explicit ``null``."""
    return None if value is None else _fact_day(value)


def _fact_text(value: Any) -> str:
    text = _short_text(value)
    if text is None:
        raise _InvalidFacts
    return text


def _next_monthly(anchor: date, today: date) -> date:
    """The first monthly recurrence of ``anchor`` on or after ``today`` (day clamped to the month's end)."""
    months = max(0, (today.year - anchor.year) * 12 + today.month - anchor.month)
    while True:
        year, month = divmod(anchor.month - 1 + months, 12)
        year, month = anchor.year + year, month + 1
        candidate = date(year, month, min(anchor.day, calendar.monthrange(year, month)[1]))
        if candidate >= today:
            return candidate
        months += 1


def _banked(value: Any, today: date) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > _MAX_BANKED_ENTRIES:
        raise _InvalidFacts
    items = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) - {"kind", "count", "expires_on"} or "count" not in entry:
            raise _InvalidFacts
        count = entry["count"]
        if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= _MAX_BANKED_COUNT:
            raise _InvalidFacts
        expires = _fact_date(entry.get("expires_on"))
        items.append({
            "kind": _fact_text(entry["kind"]) if "kind" in entry else None,
            "count": count,
            "expires_on": expires.isoformat() if expires else None,
            "expired": bool(expires and expires < today),
        })
    return items


def _pool_facts(value: Any, today: date) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "plan": None, "renews_on": None, "next_renewal_on": None, "days_to_renewal": None,
        "cancelled": False, "ends_on": None, "days_to_end": None, "ended": False, "banked_resets": None,
    }
    if value is None or isinstance(value, str):  # the older form: a cancelled plan's end date
        value = {"ends_on": value}
    if not isinstance(value, dict) or set(value) - _PLAN_FIELDS:
        raise _InvalidFacts
    if "plan" in value:
        facts["plan"] = _fact_text(value["plan"])
    if "ends_on" in value:
        end = _fact_date(value["ends_on"])
        facts["cancelled"] = True
        if end is not None:
            facts.update(ends_on=end.isoformat(), days_to_end=(end - today).days, ended=end < today)
    if "renews_on" in value:
        anchor = _fact_day(value["renews_on"])
        facts["renews_on"] = anchor.isoformat()
        if not facts["cancelled"]:  # a cancelled plan does not renew
            try:
                renewal = _next_monthly(anchor, today)
            except (OverflowError, ValueError):  # no representable renewal date after today
                raise _InvalidFacts from None
            facts.update(next_renewal_on=renewal.isoformat(), days_to_renewal=(renewal - today).days)
    if "banked_resets" in value:
        facts["banked_resets"] = _banked(value["banked_resets"], today)
    return facts


def plan_facts(today: date | None = None) -> dict[str, Any]:
    """The operator's per-pool plan facts; a missing or invalid file yields none and a reason, never a guess."""
    path = user_config.config_file(None, "LU_SUBSCRIPTION_ENDS_FILE", _SUBSCRIPTION_ENDS_FILE)
    if path is None:
        return {"pools": {}, "reason": "not_configured"}
    try:
        with path.open("rb") as handle:
            raw = handle.read(_SUBSCRIPTION_ENDS_MAX_BYTES + 1)
    except FileNotFoundError:
        return {"pools": {}, "reason": "not_configured"}
    except OSError:
        return {"pools": {}, "reason": "unreadable"}
    try:
        data = json_depth.loads(raw, max_depth=512) if len(raw) <= _SUBSCRIPTION_ENDS_MAX_BYTES else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"pools": {}, "reason": "invalid"}
    current = today or datetime.now(UTC).date()
    pools: dict[str, dict[str, Any]] = {}
    for pool, value in data.items():
        if not isinstance(pool, str) or not pool.isidentifier() or len(pool) > 32:
            return {"pools": {}, "reason": "invalid"}
        try:
            pools[pool] = _pool_facts(value, current)
        except _InvalidFacts:
            return {"pools": {}, "reason": "invalid"}
    return {"pools": pools, "reason": None}


def subscription_ends(today: date | None = None) -> dict[str, Any]:
    """Operator-supplied end dates of cancelled subscriptions; ended ones are flagged, never invented."""
    facts = plan_facts(today)
    ends = {
        pool: {"ends_on": row["ends_on"], "ended": row["ended"]}
        for pool, row in facts["pools"].items() if row["cancelled"]
    }
    return {"ends": ends, "reason": facts["reason"]}

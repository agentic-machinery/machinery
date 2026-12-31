"""Review access: full matching checkout or isolated copied manifest evidence.

Both modes use the isolated launcher, private network and attempt-scoped sources
ledger. Full mode widens only the read set to the verified checkout, Git objects
and corpus. Sources runs outside the sandbox, connected by a byte-stream socket;
the receipt store, host services and real home remain unmounted.
This is separate from code-review isolation (#9251).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from lu_machinery import state_paths
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import configured_primary_root, machinery_path, machinery_root, main_checkout_root
from lu_machinery.common.user_config import config_file as _user_config_file
from lu_machinery.config_layer.agent_defaults import load_agent_defaults
from lu_machinery.config_layer.loader import load_packaged_config

from .attempt_safe_read import (
    MAX_ATTEMPT_READ_BYTES as MAX_ATTEMPT_READ_BYTES,
)
from .attempt_safe_read import (
    AttemptReadError as AttemptReadError,
)
from .attempt_safe_read import (
    safe_attempt_file_size as safe_attempt_file_size,
)
from .attempt_safe_read import (
    safe_read_attempt_file as safe_read_attempt_file,
)
from .env_sanitize import (
    CLAUDE_LEGACY_GLOBAL_CONFIG,
    CLAUDE_POLICY_CACHE_NAMES,
    CLAUDE_PROFILE_STORE_ENTRIES,
    build_agent_env,
    claude_credential_fingerprint,
    claude_machine_policy_state,
    claude_profile_store_dirs,
)

if TYPE_CHECKING:
    from lu_machinery.dispatcher.agy_sandbox import SourcesRelay

# Claude account labels. A run carries one label; the default account is the
# one this host has always used. Which account a non-default label means lives
# only in private local configuration (see ``load_claude_account_binding``).
CLAUDE_ACCOUNT_KEY = "claude_account"
# The Codex account label of a bound attempt (``codex_accounts``); omitted means the default account.
CODEX_ACCOUNT_KEY = "codex_account"
# The AGY account label of a bound attempt (``agy_accounts``); omitted means account a.
AGY_ACCOUNT_KEY = "agy_account"
DEFAULT_CLAUDE_ACCOUNT = "a"  # not-a-parameter: an absent stored label means the original home
SECOND_CLAUDE_ACCOUNT = "b"  # not-a-parameter: historical replay identity and preflight directory
# Fixed readers (meters, peers and renewal) still use the packaged identities.
_PACKAGED_CLAUDE = load_packaged_config("agent_defaults.yaml").data["accounts"]["claude"]
CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS = tuple(_PACKAGED_CLAUDE["subscription_labels"])
CLAUDE_API_KEY_ACCOUNT_LABELS = tuple(_PACKAGED_CLAUDE["api_key_labels"])
CLAUDE_ACCOUNT_LABELS = (*CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS, *CLAUDE_API_KEY_ACCOUNT_LABELS)
# Legacy API-key bindings without a per-label override keep their original cap.
_DEFAULT_CLAUDE_API_KEY_BUDGET_USD = 20.0
ENV_CLAUDE_ACCOUNTS_FILE = "LU_CLAUDE_ACCOUNTS_FILE"
CLAUDE_ACCOUNTS_FILE_NAME = "claude_accounts.json"
CLAUDE_ACCOUNTS_SCHEMA_VERSION = 1
# The fleet-wide default label for a claude dispatch without --claude-account
# (#10619): one token in a per-user file, read once at dispatch, never by a worker.
ENV_CLAUDE_DEFAULT_ACCOUNT_FILE = "LU_CLAUDE_DEFAULT_ACCOUNT_FILE"
CLAUDE_DEFAULT_ACCOUNT_FILE_NAME = "claude-default-account"
_CLAUDE_DEFAULT_ACCOUNT_MAX_BYTES = 64
# Task-record fields: where the dispatch label came from, and the worker's
# value-free authentication receipt.
CLAUDE_ACCOUNT_SOURCE_KEY = "claude_account_source"
# ``record``: a re-dispatch of the same task id keeps its earlier record's label.
# ``pace``: the dispatcher chose the label furthest behind pace (lu_machinery.dispatcher.pool_pace).
CLAUDE_ACCOUNT_SOURCES = ("explicit", "config-override", "default-file", "builtin", "record", "pace")
# Authentication method classes a receipt may name. The default label runs on
# the host's own login and is not probed; a non-default label is verified by
# the Claude adapter's auth-status check (ordinary run) or by the sealed
# attempt boundary's identity check of the bound credential.
CLAUDE_AUTH_HOST_LOGIN = "host_login"
CLAUDE_AUTH_SUBSCRIPTION_LOGIN = "subscription_login"
CLAUDE_AUTH_BOUND_ACCOUNT_TOKEN = "bound_account_token"
CLAUDE_AUTH_API_KEY_HELPER = "api_key_helper"
CLAUDE_AUTH_UNVERIFIED = "unverified"
_CLAUDE_VERIFIED_AUTH_METHODS = frozenset(
    {CLAUDE_AUTH_SUBSCRIPTION_LOGIN, CLAUDE_AUTH_BOUND_ACCOUNT_TOKEN, CLAUDE_AUTH_API_KEY_HELPER}
)
_CLAUDE_AMBIENT_AUTH_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
)
# Only the timer starts a renewal, in a fresh private home with no project settings.
_CLAUDE_RENEWAL_TIMEOUT_S = 60.0
_CLAUDE_RENEWAL_ENV_NAMES = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
_CLAUDE_RENEWAL_HOME_ENV = ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
# Claude Code (2.1.300) takes a Linux host for WSL when either variable is set
# or the kernel string names it, and then also reads the Windows machine policy
# chain (registry included), which no check here can enumerate (#10619).
_CLAUDE_WSL_ENV = ("WSL_DISTRO_NAME", "WSL_INTEROP")
_CLAUDE_PROC_VERSION = Path("/proc/version")
_CLAUDE_BINDING_KEYS = frozenset({"config_dir", "account_uuid"})
# An API key has no login account to bind; Claude Code's own status attests the helper.
_CLAUDE_API_KEY_BUDGET_KEY = "max_budget_usd"
_CLAUDE_API_KEY_SETTINGS_KEYS = frozenset({"apiKeyHelper"})
_CLAUDE_ACCOUNT_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_CLAUDE_PRIVATE_RECORD_MAX_BYTES = 65536
_CLAUDE_GLOBAL_CONFIG_MAX_BYTES = 16 * 1024 * 1024
_CLAUDE_SETTINGS_MAX_BYTES = 1024 * 1024
# What a labelled account's login directory may carry (#10619): an allowlist,
# not a list of known-bad names. Each environment name below only tunes local
# behaviour; none selects a credential, endpoint, proxy, certificate or
# provider. Any other name refuses, whatever its value (``null`` included).
# Names match exactly, as Claude Code applies them.
CLAUDE_LABELLED_ENV_ALLOWLIST = frozenset(
    {
        "BASH_DEFAULT_TIMEOUT_MS",
        "BASH_MAX_OUTPUT_LENGTH",
        "BASH_MAX_TIMEOUT_MS",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_DISABLE_TERMINAL_TITLE",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
        "DISABLE_AUTOUPDATER",
        "DISABLE_AUTO_COMPACT",
        "DISABLE_BUG_COMMAND",
        "DISABLE_COST_WARNINGS",
        "DISABLE_ERROR_REPORTING",
        "DISABLE_TELEMETRY",
        "MAX_MCP_OUTPUT_TOKENS",
        "MAX_THINKING_TOKENS",
        "MCP_TIMEOUT",
        "MCP_TOOL_TIMEOUT",
    }
)
# Top-level user settings keys the login directory may carry. A labelled run
# turns that scope off, but Claude Code 2.1.300 read some names from it
# directly: ``autoMode`` (auto mode classifier rules) is one, so it is not
# here. Each key's reason is in docs/runbooks/claude-account-labels.md.
_CLAUDE_LABELLED_USER_SETTINGS_KEYS = frozenset(
    {
        "$schema",
        "alwaysThinkingEnabled",
        "autoUpdatesChannel",
        "cleanupPeriodDays",
        "disabledMcpjsonServers",
        "effortLevel",
        "enableAllProjectMcpServers",
        "enabledMcpjsonServers",
        "enabledPlugins",
        "env",
        "extraKnownMarketplaces",
        "hooks",
        "includeCoAuthoredBy",
        "language",
        "model",
        "modelSettings",
        "outputStyle",
        "permissions",
        "skipDangerousModePermissionPrompt",
        "spinnerTipsEnabled",
        "statusLine",
        "theme",
        "tui",
        "verbose",
    }
)
# The only plans a labelled account may run on (#10619): the organisation type
# the provider reports for the login's own token, and the subscription type
# Claude Code stores with that credential (which decides whether it fetches
# organisational policy). Team, Enterprise, unknown or missing refuses;
# organisational policy is a non-goal (see the Claude adapter's docstring).
CLAUDE_CONSUMER_PLANS = {"claude_max": "max", "claude_pro": "pro"}
_PRIVATE_FILE_FAILURES = ("unavailable", "not_private", "oversized", "invalid")
# Every code a Claude account refusal may carry. Codes name no value or location.
CLAUDE_ACCOUNT_REFUSAL_CODES = frozenset(
    {
        "claude_account_unknown",
        "claude_account_seat_unsupported",
        "claude_account_route_unsealed",
        "claude_account_default_has_no_binding",
        "claude_account_binding_missing",
        "claude_account_ambient_conflict",
        "claude_account_config_dir_missing",
        "claude_account_config_dir_unavailable",
        "claude_account_config_dir_not_private",
        "claude_account_binding_is_default",
        "claude_account_unverified",
        "claude_account_platform_unsupported",
        "claude_account_credentials_missing",
        "claude_account_credentials_expired",
        "claude_account_login_rejected",
        "claude_account_renewal_failed",
        "claude_account_renewal_unknown",
        "claude_account_renewal_refused",
        "claude_account_renewal_late",
        "claude_account_identity_unavailable",
        "claude_account_settings_credential_source",
        "claude_account_config_credential_source",
        "claude_account_config_ambiguous",
        "claude_account_auth_method_conflict",
        "claude_account_auth_status_unavailable",
        "claude_account_status_override",
        "claude_account_settings_changed",
        "claude_account_plan_unsupported",
        "claude_account_plan_unverified",
        "claude_account_policy_cache_present",
        "claude_account_policy_cache_unavailable",
        "claude_account_profile_store_present",
        "claude_account_machine_policy_present",
        "claude_account_machine_policy_unavailable",
        "claude_account_record_conflict",
        "claude_account_forward_unsupported",
        "claude_account_api_key_route_unsupported",
        "claude_account_budget_cap_unresolved",
        "claude_account_budget_cap_invalid",
        *(f"claude_account_credentials_{failure}" for failure in _PRIVATE_FILE_FAILURES),
        *(
            f"claude_account_{kind}_{failure}"
            for kind in ("binding", "config", "settings", "default_file")
            for failure in _PRIVATE_FILE_FAILURES
        ),
    }
)


class ClaudeAccountRefused(ValueError):
    """A Claude account label or binding was refused; the code names no value or location."""

    def __init__(self, code: str):
        if code not in CLAUDE_ACCOUNT_REFUSAL_CODES:
            raise AssertionError(f"unregistered Claude account refusal code: {code}")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ClaudeAccountBinding:
    """A label's private binding: Claude's config directory and the account it must hold.

    After verification ``credential`` is the ``claude_credential_fingerprint``
    of the credential record whose plan was classified. An API-key label has
    no login account (``account_uuid`` and ``credential`` are empty): its key
    helper is bound through the launch digest of its ``settings.json``.
    """

    label: str
    config_dir: Path = field(repr=False)
    account_uuid: str = field(repr=False)
    credential: str = field(default="", repr=False, compare=False)
    max_budget_usd: float | None = field(default=None, repr=False)

    @property
    def api_key(self) -> bool:
        return self.label in CLAUDE_API_KEY_ACCOUNT_LABELS


def claude_subscription_labels(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    return tuple(load_agent_defaults(env=environ)["accounts"]["claude"]["subscription_labels"])


def _claude_labels(environ: Mapping[str, str] | None = None) -> set[str]:
    row = load_agent_defaults(env=environ)["accounts"]["claude"]
    # Only packaged key routes have credit checks. Never promote a subscription to a paid route.
    return set(row["subscription_labels"]) | set(CLAUDE_API_KEY_ACCOUNT_LABELS).intersection(row["api_key_labels"])


def resolve_claude_account_label(raw: object, environ: Mapping[str, str] | None = None) -> str:
    """The run's account label: omitted means the default; anything unknown is refused."""
    if raw is None:
        return DEFAULT_CLAUDE_ACCOUNT
    if isinstance(raw, str) and raw in _claude_labels(environ):
        return raw
    raise ClaudeAccountRefused("claude_account_unknown")


def resolve_claude_budget_usd(label: str | None, requested: object = None) -> float | None:
    """The ``--max-budget-usd`` amount for a run on ``label``; ``None`` for a subscription label.

    An API-key label is billed per token, so its run always has a cap: the label's configured
    amount, or the lower ``requested`` one. A label with no configured amount, or a request that is
    not a positive finite number of whole cents or exceeds the configured amount, refuses.
    """
    if label is None or label not in CLAUDE_API_KEY_ACCOUNT_LABELS:
        return None
    cap = load_claude_account_binding(label).max_budget_usd
    if cap is None:
        raise ClaudeAccountRefused("claude_account_budget_cap_unresolved")
    if requested is None:
        return cap
    try:
        amount = float(requested)  # type: ignore[arg-type]  # a CLI string or a number
    except (TypeError, ValueError, OverflowError):
        raise ClaudeAccountRefused("claude_account_budget_cap_invalid") from None
    # The flag is passed in whole cents, so a finer amount would round, possibly to a zero cap.
    if isinstance(requested, bool) or not 0 < amount <= cap or round(amount, 2) != amount:
        raise ClaudeAccountRefused("claude_account_budget_cap_invalid")
    return amount


def claude_accounts_file(environ: Mapping[str, str] | None = None) -> Path | None:
    """``LU_CLAUDE_ACCOUNTS_FILE`` if set (empty means none), else the user config file."""
    return _user_config_file(environ, ENV_CLAUDE_ACCOUNTS_FILE, CLAUDE_ACCOUNTS_FILE_NAME)


def claude_default_account_file(environ: Mapping[str, str] | None = None) -> Path | None:
    """``LU_CLAUDE_DEFAULT_ACCOUNT_FILE`` if set (empty means none), else the user config file."""
    return _user_config_file(environ, ENV_CLAUDE_DEFAULT_ACCOUNT_FILE, CLAUDE_DEFAULT_ACCOUNT_FILE_NAME)


def _unique_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _read_private_bytes(
    path: Path, *, limit: int, code: str, dir_fd: int | None = None, forbidden_mode: int = 0o077
) -> bytes | None:
    """Owner-only regular file, read without following links; ``None`` when absent.

    ``forbidden_mode`` names the permission bits the file must not carry
    (default: any group or other access). Every failure is
    ``ClaudeAccountRefused`` with ``code`` and a fixed suffix.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise ClaudeAccountRefused(f"{code}_unavailable") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & forbidden_mode:
            raise ClaudeAccountRefused(f"{code}_not_private")
        raw = os.read(fd, limit + 1)
    except OSError:
        raise ClaudeAccountRefused(f"{code}_unavailable") from None
    finally:
        os.close(fd)
    if len(raw) > limit:
        raise ClaudeAccountRefused(f"{code}_oversized")
    return raw


def _read_private_json(
    path: Path, *, limit: int, code: str, dir_fd: int | None = None, forbidden_mode: int = 0o077
) -> Any:
    """``_read_private_bytes`` parsed as JSON with unique keys; ``None`` when absent.

    A file holding JSON ``null`` is invalid, never taken for an absent one.
    """
    raw = _read_private_bytes(path, limit=limit, code=code, dir_fd=dir_fd, forbidden_mode=forbidden_mode)
    if raw is None:
        return None
    try:
        # A decode or duplicate-key error is a ValueError; its text is never kept.
        data = json_depth.loads(raw, object_pairs_hook=_unique_json_keys, max_depth=512)
    except ValueError:
        raise ClaudeAccountRefused(f"{code}_invalid") from None
    if data is None:
        raise ClaudeAccountRefused(f"{code}_invalid")
    return data


def read_claude_default_account(environ: Mapping[str, str] | None = None) -> str | None:
    """The fleet-wide default label, or ``None`` when its file is absent, disabled or empty.

    The file holds one label, ``a`` or ``b``, optionally surrounded by spaces,
    tabs or line breaks. It must be a regular file of at most 64 bytes, owned
    by this user and not writable by group or others (readable is fine).
    Anything else is refused, value-free: neither content nor location is
    reported. Only dispatch reads it; a worker uses its task record's label.
    """
    path = claude_default_account_file(environ)
    raw = (
        None
        if path is None
        else _read_private_bytes(
            path, limit=_CLAUDE_DEFAULT_ACCOUNT_MAX_BYTES, code="claude_account_default_file", forbidden_mode=0o022
        )
    )
    token = (raw or b"").strip(b" \t\r\n")
    if not token:
        return None
    # An API-key label is never a fleet-wide default: each paid run names it explicitly.
    if token not in {label.encode() for label in claude_subscription_labels(environ)}:
        raise ClaudeAccountRefused("claude_account_default_file_invalid")
    return token.decode()


def resolve_dispatch_claude_account(explicit: object, *, environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    """A claude dispatch's label and source: the flag, runtime config override, default file, else built-in default.

    An explicit label skips the default file. A runtime
    ``agent_defaults.yaml`` override wins over the legacy per-user default file;
    when packaged defaults apply, the legacy default file still takes precedence
    over the built-in default. Every source goes through the same admission
    (``verify_claude_account``) next.
    """
    if explicit is not None:
        return resolve_claude_account_label(explicit, environ), "explicit"
    from lu_machinery.config_layer.agent_defaults import default_account_setting

    cfg_label, overridden = default_account_setting("claude", env=environ)
    if overridden:
        if cfg_label not in claude_subscription_labels(environ):
            raise ClaudeAccountRefused("claude_account_default_file_invalid")
        return cfg_label, "config-override"
    label = read_claude_default_account(environ)
    return (cfg_label, "builtin") if label is None else (label, "default-file")


# Labels whose authentication this process verified since its last reset
# (label -> method class): the source of a worker's receipt (#10619).
_verified_claude_auth: dict[str, str] = {}
_verified_claude_auth_lock = threading.Lock()
# ``auth status`` JSON key names outside the reviewed set, seen since the last
# reset (names only): a Claude Code update's new field is admitted and reported.
_unrecognised_claude_status_keys: set[str] = set()
_CLAUDE_STATUS_KEY_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")


def _claude_auth_receipts() -> tuple[dict[str, str], threading.Lock]:
    """The one registry, also when this file is loaded under the ``agent_runtime`` name.

    The delegate worker imports ``scripts.agent_runtime``; the runner it calls
    loads the same files as ``agent_runtime``, a second module object.
    """
    from lu_machinery.agent_runtime import attempt_boundary as canonical

    return canonical._verified_claude_auth, canonical._verified_claude_auth_lock


def note_claude_account_verified(label: str, method: str) -> None:
    """Record that this process verified ``label``'s authentication by ``method``."""
    if label not in CLAUDE_ACCOUNT_LABELS or label == DEFAULT_CLAUDE_ACCOUNT:
        raise AssertionError("receipt for an unverifiable Claude account label")
    if method not in _CLAUDE_VERIFIED_AUTH_METHODS:
        raise AssertionError("unregistered Claude authentication method")
    receipts, lock = _claude_auth_receipts()
    with lock:
        receipts[label] = method


def note_claude_auth_status_keys(names: Iterable[object]) -> None:
    """Note ``auth status`` JSON key names no check has reviewed; each is reported once, never its value."""
    from lu_machinery.agent_runtime import attempt_boundary as canonical

    _, lock = _claude_auth_receipts()
    with lock:
        canonical._unrecognised_claude_status_keys.update(
            name if isinstance(name, str) and _CLAUDE_STATUS_KEY_NAME.fullmatch(name) else "<unprintable>"
            for name in names
        )


def reset_claude_account_receipts() -> None:
    """Forget every verification; a worker resets before its run."""
    from lu_machinery.agent_runtime import attempt_boundary as canonical

    receipts, lock = _claude_auth_receipts()
    with lock:
        receipts.clear()
        canonical._unrecognised_claude_status_keys.clear()


def claude_account_auth_receipt(label: str, *, source: object) -> dict[str, object]:
    """A run's value-free authentication receipt for its task record.

    It names the label, the label's source, the method class and whether this
    process verified it since the last reset; never a token, identity or path.
    The default label runs on the host's own login, which is not probed. When
    ``auth status`` carried JSON keys outside the reviewed set, their sorted
    names (never values) are listed under ``unrecognised_status_keys``.
    """
    from lu_machinery.agent_runtime import attempt_boundary as canonical

    label = resolve_claude_account_label(label)
    method, verified, unrecognised = CLAUDE_AUTH_HOST_LOGIN, False, []
    if label != DEFAULT_CLAUDE_ACCOUNT:
        receipts, lock = _claude_auth_receipts()
        with lock:
            seen = receipts.get(label)
            unrecognised = sorted(canonical._unrecognised_claude_status_keys)
        method, verified = (seen, True) if seen else (CLAUDE_AUTH_UNVERIFIED, False)
    receipt: dict[str, object] = {
        "label": label,
        "source": source if isinstance(source, str) and source in CLAUDE_ACCOUNT_SOURCES else None,
        "method": method,
        "verified": verified,
    }
    if unrecognised:
        receipt["unrecognised_status_keys"] = unrecognised
    return receipt


def load_claude_account_binding(label: str, *, environ: Mapping[str, str] | None = None) -> ClaudeAccountBinding:
    """The private binding for a non-default label, from local configuration only.

    The file is a JSON object ``{"schema_version": 1, "accounts": {"<label>":
    {"config_dir": "<absolute directory>", "account_uuid": "<account UUID>"}}}``;
    an API-key label's entry holds ``config_dir`` and may set ``max_budget_usd``
    to a positive JSON number in whole cents. Omitting that key keeps the
    $20 cap. The default subscription label has no binding.
    """
    if resolve_claude_account_label(label, environ) == DEFAULT_CLAUDE_ACCOUNT:
        raise ClaudeAccountRefused("claude_account_default_has_no_binding")
    path = claude_accounts_file(environ)
    data = (
        None
        if path is None
        else _read_private_json(path, limit=_CLAUDE_PRIVATE_RECORD_MAX_BYTES, code="claude_account_binding")
    )
    if data is None:
        raise ClaudeAccountRefused("claude_account_binding_missing")
    if not isinstance(data, dict) or set(data) != {"schema_version", "accounts"}:
        raise ClaudeAccountRefused("claude_account_binding_invalid")
    version, accounts = data["schema_version"], data["accounts"]
    if type(version) is not int or version != CLAUDE_ACCOUNTS_SCHEMA_VERSION or not isinstance(accounts, dict):
        raise ClaudeAccountRefused("claude_account_binding_invalid")
    non_default = _claude_labels(environ) - {DEFAULT_CLAUDE_ACCOUNT}
    if not set(accounts) <= non_default:
        raise ClaudeAccountRefused("claude_account_binding_invalid")
    entry = accounts.get(label)
    if entry is None:
        raise ClaudeAccountRefused("claude_account_binding_missing")
    api_key = label in CLAUDE_API_KEY_ACCOUNT_LABELS
    if not isinstance(entry, dict):
        raise ClaudeAccountRefused("claude_account_binding_invalid")
    keys = set(entry) - ({_CLAUDE_API_KEY_BUDGET_KEY} if api_key else set())
    required_keys = {"config_dir"} if api_key else _CLAUDE_BINDING_KEYS
    if keys != required_keys:
        raise ClaudeAccountRefused("claude_account_binding_invalid")
    config_dir, account_uuid = entry["config_dir"], entry.get("account_uuid", "")
    if (
        not isinstance(config_dir, str)
        or not config_dir
        or not Path(config_dir).is_absolute()
        or any(ord(c) < 32 or ord(c) == 127 for c in config_dir)
        or not isinstance(account_uuid, str)
        or not (api_key or _CLAUDE_ACCOUNT_UUID_RE.fullmatch(account_uuid))
    ):
        raise ClaudeAccountRefused("claude_account_binding_invalid")
    cap = None
    if api_key:
        raw_cap = entry.get(_CLAUDE_API_KEY_BUDGET_KEY, _DEFAULT_CLAUDE_API_KEY_BUDGET_USD)
        if (
            not isinstance(raw_cap, (int, float))
            or isinstance(raw_cap, bool)
            or not 0 < raw_cap <= sys.float_info.max
            or round(float(raw_cap), 2) != raw_cap
        ):
            raise ClaudeAccountRefused("claude_account_budget_cap_unresolved")
        cap = float(raw_cap)
    return ClaudeAccountBinding(label=label, config_dir=Path(config_dir), account_uuid=account_uuid, max_budget_usd=cap)


def _claude_config_account_uuid(global_config: Path, *, dir_fd: int | None = None) -> str | None:
    """The account Claude Code recorded at login in its global config, if any."""
    data = _read_private_json(
        global_config, limit=_CLAUDE_GLOBAL_CONFIG_MAX_BYTES, code="claude_account_config", dir_fd=dir_fd
    )
    if data is None:
        return None
    account = data.get("oauthAccount") if isinstance(data, dict) else None
    value = account.get("accountUuid") if isinstance(account, dict) else None
    return value if isinstance(value, str) else None


def _refuse_unlisted_env(data: dict, code: str) -> None:
    """Refuse an ``env`` map naming anything outside the labelled allowlist (#10619)."""
    env = data.get("env", {})
    if not isinstance(env, dict):
        raise ClaudeAccountRefused(f"{code}_invalid")
    if not set(env) <= CLAUDE_LABELLED_ENV_ALLOWLIST:
        raise ClaudeAccountRefused(f"{code}_credential_source")


def _refuse_claude_settings_credential_source(directory: int) -> None:
    """Refuse a login directory whose user settings carry anything off the allowlist (#10619).

    A labelled run turns this scope off, yet Claude Code 2.1.300 read some
    names from it regardless (``autoMode``), so any key, helper, provider switch,
    endpoint, classifier rule or unknown setting refuses. Only
    names are inspected; no value is kept or reported. The file may be
    readable by others, not writable by them.
    """
    data = _read_private_json(
        Path("settings.json"),
        limit=_CLAUDE_SETTINGS_MAX_BYTES,
        code="claude_account_settings",
        dir_fd=directory,
        forbidden_mode=0o022,
    )
    if data is None:
        return
    if not isinstance(data, dict):
        raise ClaudeAccountRefused("claude_account_settings_invalid")
    _refuse_unlisted_env(data, "claude_account_settings")
    if not set(data) <= _CLAUDE_LABELLED_USER_SETTINGS_KEYS:
        raise ClaudeAccountRefused("claude_account_settings_credential_source")


def _checked_login_global_config(directory: int, account_uuid: str) -> dict:
    """Verify the global config a labelled run loads from its login directory; return its login account (#10619).

    Claude Code reads it only from the login directory, beside the credential
    file, and applies its ``env`` map over the process environment even when
    the user settings scope is off; so that map must stay on the allowlist. A
    legacy ``.config.json`` there would replace ``.claude.json`` and is
    refused outright.
    """
    try:
        os.stat(CLAUDE_LEGACY_GLOBAL_CONFIG, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise ClaudeAccountRefused("claude_account_config_ambiguous")
    data = _read_private_json(
        Path(".claude.json"), limit=_CLAUDE_GLOBAL_CONFIG_MAX_BYTES, code="claude_account_config", dir_fd=directory
    )
    account = data.get("oauthAccount") if isinstance(data, dict) else None
    if not isinstance(account, dict) or account.get("accountUuid") != account_uuid:
        raise ClaudeAccountRefused("claude_account_unverified")
    _refuse_unlisted_env(data, "claude_account_config")
    return account


def _refuse_policy_caches(directory: int) -> None:
    """Refuse server-delivered policy state in the login directory (#10619).

    Claude Code fetches and caches remote managed settings and policy limits
    only for a Team, Enterprise, unknown-plan or profile login, so a consumer
    login has none. Any entry at those names (file, link or directory)
    refuses, and so does one whose state cannot be read.
    """
    for name in CLAUDE_POLICY_CACHE_NAMES:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            raise ClaudeAccountRefused("claude_account_policy_cache_unavailable") from None
        raise ClaudeAccountRefused("claude_account_policy_cache_present")


def _refuse_profile_store(env: Mapping[str, str]) -> None:
    """Refuse a profile store Claude Code could take the run's login from instead (#10619).

    An active profile or profile configs there would replace the login
    directory's credential, so the classified credential could not be bound to
    the launch. Every store the environment can point at is checked; an entry
    whose state cannot be read refuses too.
    """
    for store in claude_profile_store_dirs({**env, "HOME": env.get("HOME") or str(Path.home())}):
        for name in CLAUDE_PROFILE_STORE_ENTRIES:
            try:
                os.lstat(store / name)
            except FileNotFoundError:
                continue
            except OSError:
                pass
            raise ClaudeAccountRefused("claude_account_profile_store_present")


def refuse_claude_machine_policy() -> None:
    """Refuse a labelled account on a host with any machine-level Claude Code policy (#10619).

    A machine policy helper's output becomes policy at every CLI start and
    cannot be bound to a launch, so presence refuses, whatever the policy
    holds (``claude_machine_policy_state``); a root whose state cannot be read
    refuses too.
    """
    state = claude_machine_policy_state()
    if state != "absent":
        raise ClaudeAccountRefused(f"claude_account_machine_policy_{state}")


def _refuse_claude_launch(directory: int, account_uuid: str, env: Mapping[str, str]) -> dict:
    """Every gate a Claude Code start against this login directory must pass (#10619); return its login account.

    The preflight and the renewal both start Claude Code there, and that start
    applies the directory's ``.claude.json`` env map and runs machine policy
    before any request, so both pass the same gates first.
    """
    if platform.system() != "Linux" or _claude_host_is_wsl(env):
        raise ClaudeAccountRefused("claude_account_platform_unsupported")
    refuse_claude_machine_policy()
    account = _checked_login_global_config(directory, account_uuid)
    _refuse_claude_settings_credential_source(directory)
    _refuse_policy_caches(directory)
    _refuse_profile_store(env)
    return account


def _refuse_claude_api_key_launch(directory: int, env: Mapping[str, str]) -> None:
    """Every gate an API-key label's directory must pass before its key helper may run (C-2643).

    The run loads the directory's ``settings.json`` as its ``--settings``
    (flag scope, above project and local), so that file may name the key
    helper and nothing else; the helper's value is never read into a record
    or a refusal. The global config's ``env`` map, applied whatever the
    setting sources, stays on the labelled allowlist; machine policy, policy
    caches and profile stores refuse as for a subscription label. Claude Code
    does not use a helper's key to fetch organisational policy (``claude
    doctor``, 2.1.312), so no plan is classified: ``auth status`` attests the
    helper at launch.
    """
    if platform.system() != "Linux" or _claude_host_is_wsl(env):
        raise ClaudeAccountRefused("claude_account_platform_unsupported")
    refuse_claude_machine_policy()
    try:
        os.stat(CLAUDE_LEGACY_GLOBAL_CONFIG, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise ClaudeAccountRefused("claude_account_config_ambiguous")
    config = _read_private_json(
        Path(".claude.json"), limit=_CLAUDE_GLOBAL_CONFIG_MAX_BYTES, code="claude_account_config", dir_fd=directory
    )
    if config is not None:
        if not isinstance(config, dict):
            raise ClaudeAccountRefused("claude_account_config_invalid")
        _refuse_unlisted_env(config, "claude_account_config")
    settings = _read_private_json(
        Path("settings.json"),
        limit=_CLAUDE_SETTINGS_MAX_BYTES,
        code="claude_account_settings",
        dir_fd=directory,
        forbidden_mode=0o022,
    )
    if settings is None:
        raise ClaudeAccountRefused("claude_account_credentials_missing")
    if not isinstance(settings, dict):
        raise ClaudeAccountRefused("claude_account_settings_invalid")
    if set(settings) != _CLAUDE_API_KEY_SETTINGS_KEYS:
        raise ClaudeAccountRefused("claude_account_settings_credential_source")
    helper = settings["apiKeyHelper"]
    if not isinstance(helper, str) or not helper.strip():
        raise ClaudeAccountRefused("claude_account_settings_invalid")
    _refuse_policy_caches(directory)
    _refuse_profile_store(env)


def _claude_host_is_wsl(env: Mapping[str, str]) -> bool:
    """Whether Claude Code would take this Linux host for WSL, as it decides it (2.1.300)."""
    if any(env.get(name) for name in _CLAUDE_WSL_ENV):
        return True
    try:
        kernel = _CLAUDE_PROC_VERSION.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False
    return "microsoft" in kernel or "wsl" in kernel


def _refuse_non_consumer_plan(organization: object, record: dict, account: dict) -> None:
    """Admit only a consumer plan, bound to the exact credential and organisation (#10619).

    ``organization`` is what the provider reports for the credential's own
    token. ``record`` (the credential's stored subscription type, which decides
    whether Claude Code fetches organisational policy) and ``account`` (the
    global config's organisation) are what Claude Code cached at login; they
    must agree with that answer, so stale or edited metadata never stands in
    for it.
    """
    organization_type = organization.get("organization_type") if isinstance(organization, dict) else None
    plan = CLAUDE_CONSUMER_PLANS.get(organization_type) if isinstance(organization_type, str) else None
    if plan is None:
        raise ClaudeAccountRefused("claude_account_plan_unsupported")
    organization_uuid = organization.get("uuid")
    if (
        not isinstance(organization_uuid, str)
        or not _CLAUDE_ACCOUNT_UUID_RE.fullmatch(organization_uuid)
        or record.get("subscriptionType") != plan
        or account.get("organizationUuid") != organization_uuid
    ):
        raise ClaudeAccountRefused("claude_account_plan_unverified")


@contextlib.contextmanager
def _open_claude_directory(path: Path) -> Iterator[int]:
    """Walk from root using checked no-follow descriptors; keep the selected handle."""
    if not path.is_absolute() or ".." in path.parts:
        raise ClaudeAccountRefused("claude_account_config_dir_not_private")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = None
    try:
        fd = os.open(path.anchor, flags)
        parts = path.parts[1:]
        for index in range(len(parts) + 1):
            info = os.fstat(fd)
            selected = index == len(parts)
            owners = {os.getuid()} if selected else {0, os.getuid()}
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners or info.st_mode & 0o022:
                raise ClaudeAccountRefused("claude_account_config_dir_not_private")
            if selected:
                break
            child = os.open(parts[index], flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    except FileNotFoundError:
        raise ClaudeAccountRefused("claude_account_config_dir_missing") from None
    except OSError as exc:
        code = "not_private" if exc.errno in {errno.ELOOP, errno.ENOTDIR} else "unavailable"
        raise ClaudeAccountRefused(f"claude_account_config_dir_{code}") from None
    finally:
        if fd is not None:
            os.close(fd)


def _claude_selected_identity(token: str, *, distinguish_rejection: bool = False) -> tuple[str, object]:
    """Ask the provider about the exact material selected for use, with no redirects.

    Returns the account it belongs to and the organisation the provider
    reports for it (unvalidated; ``None`` when absent).
    """
    connection = None
    try:
        connection = http.client.HTTPSConnection("api.anthropic.com", timeout=10)
        connection.request(
            "GET",
            "/api/oauth/profile",
            headers={
                "Authorization": f"Bearer {token}",
                "Cache-Control": "no-cache",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        raw = response.read(65537)
        if distinguish_rejection and response.status in (401, 403):
            raise ClaudeAccountRefused("claude_account_login_rejected")
        if response.status != 200 or len(raw) > 65536:
            raise ClaudeAccountRefused("claude_account_identity_unavailable")
        profile = json_depth.loads(raw, object_pairs_hook=_unique_json_keys, max_depth=512)
        identity = profile["account"]["uuid"]
        if not isinstance(identity, str) or not _CLAUDE_ACCOUNT_UUID_RE.fullmatch(identity):
            raise ClaudeAccountRefused("claude_account_identity_unavailable")
        return identity, profile.get("organization")
    except ClaudeAccountRefused:
        raise
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        raise ClaudeAccountRefused("claude_account_identity_unavailable") from None
    finally:
        if connection is not None:
            with contextlib.suppress(OSError, http.client.HTTPException):
                connection.close()


def _validated_claude_selection(
    label: str, *, environ: Mapping[str, str] | None = None
) -> tuple[ClaudeAccountBinding, str]:
    """Validate and select once, reading both files through the same checked directory."""
    from lu_machinery.agent_runtime.env_sanitize import without_parent_claude_login
    from lu_machinery.review.isolation import ReviewIsolationError

    env = without_parent_claude_login(os.environ if environ is None else environ)
    if any(env.get(key) for key in _CLAUDE_AMBIENT_AUTH_ENV):
        raise ClaudeAccountRefused("claude_account_ambient_conflict")
    try:
        binding = load_claude_account_binding(label, environ=env)
        with _open_claude_directory(binding.config_dir) as directory:
            selected = os.fstat(directory)
            ambient = env.get("CLAUDE_CONFIG_DIR")
            if ambient:
                with _open_claude_directory(Path(ambient).expanduser()) as ambient_fd:
                    other = os.fstat(ambient_fd)
                    if (selected.st_dev, selected.st_ino) != (other.st_dev, other.st_ino):
                        raise ClaudeAccountRefused("claude_account_ambient_conflict")
            home = Path.home()
            for default in (home, home / ".claude"):
                try:
                    info = default.stat()
                except FileNotFoundError:
                    continue
                if (selected.st_dev, selected.st_ino) == (info.st_dev, info.st_ino):
                    raise ClaudeAccountRefused("claude_account_binding_is_default")
            if binding.api_key:
                _refuse_claude_api_key_launch(directory, env)
                return binding, ""
            if _claude_config_account_uuid(home / ".claude.json") == binding.account_uuid:
                raise ClaudeAccountRefused("claude_account_binding_is_default")
            account = _refuse_claude_launch(directory, binding.account_uuid, env)
            try:
                selected = _claude_oauth_record(Path(".credentials.json"), dir_fd=directory)
            except ReviewIsolationError as exc:
                suffix = str(exc).removeprefix("attempt_claude_auth_")
                raise ClaudeAccountRefused(f"claude_account_credentials_{suffix}") from None
            if selected is None:
                raise ClaudeAccountRefused("claude_account_credentials_missing")
            token, record = selected
            identity, organization = _claude_selected_identity(token)
            if identity != binding.account_uuid:
                raise ClaudeAccountRefused("claude_account_unverified")
            _refuse_non_consumer_plan(organization, record, account)
            return replace(binding, credential=claude_credential_fingerprint(record)), token
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, ClaudeAccountRefused):
            raise
        raise ClaudeAccountRefused("claude_account_config_dir_unavailable") from None


def verify_claude_account(label: str, *, environ: Mapping[str, str] | None = None) -> ClaudeAccountBinding | None:
    """Complete preflight, including the selected state; repeat validation at use.

    The default label returns ``None`` and keeps legacy selection unchanged.
    """
    if resolve_claude_account_label(label, environ) == DEFAULT_CLAUDE_ACCOUNT:
        return None
    binding, _ = _validated_claude_selection(label, environ=environ)
    return binding


def _claude_access_token(path: Path, *, dir_fd: int | None = None) -> str | None:
    """A fresh access token from a Claude credentials file; ``None`` when absent."""
    selected = _claude_oauth_record(path, dir_fd=dir_fd)
    return None if selected is None else selected[0]


def _claude_oauth_record(path: Path, *, dir_fd: int | None = None) -> tuple[str, dict] | None:
    """A fresh access token and its whole ``claudeAiOauth`` record; ``None`` when absent.

    A renewable record is still expired here: its access token is refused, so
    only the sign-in timer acts on it, never a provider or a sandbox.
    """
    from lu_machinery.review.isolation import ReviewIsolationError

    selected = _claude_oauth_state(path, dir_fd=dir_fd)
    if selected is None:
        return None
    state, token, oauth = selected
    if state != "ok":
        raise ReviewIsolationError("attempt_claude_auth_expired")
    return token, oauth


def _claude_oauth_state(path: Path, *, dir_fd: int | None = None) -> tuple[str, str, dict] | None:
    """Classify a credentials file from structure alone: ``ok`` or ``renewable``, with its token and record.

    ``renewable``: the access token is past ``expiresAt`` but the record holds a
    refresh credential, which Claude Code can use to renew the login. Expired
    without one, invalid, oversized or not private raises; ``None`` when absent.
    """
    from lu_machinery.review.isolation import ReviewIsolationError

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ReviewIsolationError("attempt_claude_auth_unavailable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ReviewIsolationError("attempt_claude_auth_not_private")
        raw = os.read(fd, _CLAUDE_PRIVATE_RECORD_MAX_BYTES + 1)
        if len(raw) > _CLAUDE_PRIVATE_RECORD_MAX_BYTES:
            raise ReviewIsolationError("attempt_claude_auth_oversized")
        oauth = json_depth.loads(raw, object_pairs_hook=_unique_json_keys, max_depth=512)["claudeAiOauth"]
        token, expires = oauth["accessToken"], oauth["expiresAt"]
        if not isinstance(expires, int) or isinstance(expires, bool):
            raise ReviewIsolationError("attempt_claude_auth_invalid")
        if not isinstance(token, str) or not 20 <= len(token) <= 8192 or any(c in token for c in "\n\r\0"):
            raise ReviewIsolationError("attempt_claude_auth_invalid")
        refresh = oauth.get("refreshToken")
        refreshable = (
            isinstance(refresh, str)
            and 0 < len(refresh) <= 8192
            and bool(refresh.strip())
            and not any(c in refresh for c in "\n\r\0")
        )
        if expires > (time.time() + 60) * 1000:
            return "ok", token, oauth
        if not refreshable:
            raise ReviewIsolationError("attempt_claude_auth_expired")
        return "renewable", token, oauth
    except (ValueError, KeyError, TypeError) as exc:
        raise ReviewIsolationError("attempt_claude_auth_invalid") from exc
    finally:
        os.close(fd)


def _run_claude_renewal(claude: str, home: Path, key: str, scopes: str, lock: int) -> bool:
    """Claude Code's noninteractive login exchange. No model request, user settings or output.

    The caller journals the private directory first. Inherit the lock so a killed
    supervisor cannot race a child still saving its answer.
    """
    env = {name: os.environ[name] for name in _CLAUDE_RENEWAL_ENV_NAMES if os.environ.get(name)}
    env.update(dict.fromkeys(_CLAUDE_RENEWAL_HOME_ENV, str(home)))
    env.update(CLAUDE_CONFIG_DIR=str(home), CLAUDE_CODE_OAUTH_REFRESH_TOKEN=key, CLAUDE_CODE_OAUTH_SCOPES=scopes)
    # Resolve before changing cwd. A relative PATH entry must never select a binary in the recovery folder.
    if not os.path.isabs(claude):
        return False
    try:
        proc = subprocess.Popen(
            ["claude", "--setting-sources", "project,local", "auth", "login"], executable=claude,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env, cwd=home, pass_fds=(lock,), start_new_session=True,
        )
    except OSError:
        return False  # only a proven spawn failure releases the reservation
    with proc:
        try:
            proc.wait(timeout=_CLAUDE_RENEWAL_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    return True


def _agy_attempt_login(label: object) -> bytes:
    """The AGY login a bound attempt copies into its private home; never another account's.

    Account a (no label) is the user's own token, refused inside account b's write projection (``_real_agy_token``).
    A bound label is read through the read-only sandbox's own reader, which refuses an unknown label, an unbound
    or shared home and a login that is not a private regular file.
    """
    from lu_machinery.review.isolation import ReviewIsolationError

    from .agy_accounts import DEFAULT_AGY_ACCOUNT, AgyAccountRefused, read_agy_account_login, resolve_agy_account_label
    from .review_mcp import _real_agy_token

    try:
        label = resolve_agy_account_label(DEFAULT_AGY_ACCOUNT if label is None else label)
        if label != DEFAULT_AGY_ACCOUNT:
            return read_agy_account_login(label)
    except AgyAccountRefused as exc:
        raise ReviewIsolationError(f"attempt_{exc.code}") from None
    return _real_agy_token().read_bytes()


def codex_review_subscriptions() -> frozenset[str]:
    """Configuration can narrow the existing review and Monitor grants, never expand them."""
    from .codex_accounts import CODEX_SUBSCRIPTION_ACCOUNTS

    configured = load_agent_defaults()["accounts"]["codex"]["subscription_accounts"]
    return frozenset(CODEX_SUBSCRIPTION_ACCOUNTS).intersection(configured)


def stage_codex_account_auth(label: object, write_home: Path) -> dict[str, str]:
    """Stage exactly ``label``'s Codex login into ``write_home``; never another account's.

    The default account keeps its existing source. Any other label is read from its own bound home
    through the binder an ordinary launch uses (``codex_account_env``), which refuses an unknown label,
    an unbound, shared or default home, an ambient credential or home that conflicts with it, and a home
    without a login. A bound home that staging would read under another name, or whose login is not a
    file, refuses rather than copying another directory's login or launching unauthenticated.
    """
    from lu_machinery.review.isolation import ReviewIsolationError, stage_engine_auth

    from .codex_accounts import (
        DEFAULT_CODEX_ACCOUNT,
        CodexAccountRefused,
        codex_account_env,
        resolve_codex_account_label,
    )

    try:
        label = resolve_codex_account_label(label)
        if label not in codex_review_subscriptions():
            raise ReviewIsolationError("attempt_codex_account_unsupported")
        source = codex_account_env(label, os.environ)
    except CodexAccountRefused as exc:
        raise ReviewIsolationError(f"attempt_{exc.code}") from None
    if label != DEFAULT_CODEX_ACCOUNT and source["CODEX_HOME"] != source["CODEX_HOME"].strip():
        # stage_engine_auth strips CODEX_HOME, so it would copy from another directory than the one bound
        # (a home bound as "$HOME/.codex " would yield account a's login). Refuse before copying anything.
        raise ReviewIsolationError("attempt_codex_account_home_not_canonical")
    env = stage_engine_auth("codex", write_home=write_home, source_env=source)
    if label != DEFAULT_CODEX_ACCOUNT and not (write_home / ".codex" / "auth.json").is_file():
        raise ReviewIsolationError("attempt_codex_account_login_missing")
    return env


def linux_claude_auth(account: str | None = None) -> dict[str, str]:
    """Select only a fresh access token; --bare ignores file-backed login.

    The existing auth staging supports keychain selection on Darwin. Linux
    needs equivalent selection from its credential file, never a home grant,
    refresh token, login mutation or copied credential store. A renewable
    default credential refuses as expired before any sandbox is built; only the
    sign-in timer renews it.

    ``account`` is the run's label. The default label (or none) keeps the
    legacy selection: an ambient credential, else the default credential file.
    A non-default label reads only its verified bound account's credential
    file and refuses every conflicting source before anything is returned.
    An API-key label refuses: a sealed attempt would need the key itself.
    """
    from lu_machinery.review.isolation import ReviewIsolationError

    try:
        label = resolve_claude_account_label(account)
        if label in CLAUDE_API_KEY_ACCOUNT_LABELS:
            raise ClaudeAccountRefused("claude_account_api_key_route_unsupported")
        if label != DEFAULT_CLAUDE_ACCOUNT:
            _, token = _validated_claude_selection(label)
            note_claude_account_verified(label, CLAUDE_AUTH_BOUND_ACCOUNT_TOKEN)
            return {"CLAUDE_CODE_OAUTH_TOKEN": token}
    except ClaudeAccountRefused as exc:
        raise ReviewIsolationError(exc.code) from None
    from lu_machinery.agent_runtime.env_sanitize import without_parent_claude_login

    env = without_parent_claude_login(os.environ)
    for key in _CLAUDE_AMBIENT_AUTH_ENV:
        if value := env.get(key):
            return {key: value}
    if platform.system() != "Linux":
        return {}
    token = _claude_access_token(Path.home() / ".claude" / ".credentials.json")
    return {} if token is None else {"CLAUDE_CODE_OAUTH_TOKEN": token}


def authorized_closure(manifest: dict[str, Any], root: Path) -> dict[str, bytes]:
    """All eligible manifest pins, and only those pins, verified before copying.

    `module_digest` and `upstream_lessons` are lesson inputs under the existing
    schema. A re-review additionally admits exactly previous review, previous
    ledger and diff. No file referred to by an input's contents is opened.
    """
    from lu_machinery.review.isolation import ReviewIsolationError
    from lu_machinery.review.product_hooks import attempt_hooks

    hooks = attempt_hooks()
    if manifest.get("kind") not in {"plan", "lesson", "lexical"}:
        raise ReviewIsolationError("attempt_manifest_kind")
    if hooks.pin_refusals(manifest, root):
        raise ReviewIsolationError("attempt_manifest_ineligible")
    copied: dict[str, bytes] = {}
    for location, entry in hooks.pinned_entries(manifest):
        path = root / entry["path"]
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ReviewIsolationError("attempt_input_hash_mismatch")
        # Previous receipts are projected, never exposed as a browsable store.
        destination = "authorized/previous-ledger.jsonl" if location == "previous_attempt.ledger" else entry["path"]
        if destination.startswith("batch_state/"):
            raise ReviewIsolationError("attempt_shared_state_input")
        copied[destination] = data
    return copied


class SourcesConnection:
    """Parent-only stdio backend. The seat can speak MCP but cannot browse it."""

    def __init__(self, endpoint: Path, server: dict[str, Any]):
        self.server = server
        self.endpoint = endpoint
        self.listener = socket.socket(socket.AF_UNIX)
        if platform.system() == "Linux":
            directory = os.open(endpoint.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                self.listener.bind(f"/proc/self/fd/{directory}/{endpoint.name}")
            finally:
                os.close(directory)
        else:
            self.listener.bind(str(endpoint))
        self.listener.listen()
        self.listener.settimeout(0.1)
        self.stopped = threading.Event()
        self.processes: list[subprocess.Popen] = []
        self.connections: list[socket.socket] = []
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while not self.stopped.is_set():
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self.lock:
                self.connections.append(connection)
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        proc = None
        try:
            with self.lock:
                if self.stopped.is_set():
                    return
                proc = subprocess.Popen(
                    [self.server["command"], *self.server["args"]],
                    env={**os.environ, **self.server["env"]},
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self.processes.append(proc)

            def send() -> None:
                try:
                    while data := connection.recv(65536):
                        proc.stdin.write(data)
                        proc.stdin.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    with contextlib.suppress(OSError, ValueError):
                        proc.stdin.close()

            threading.Thread(target=send, daemon=True).start()
            while data := os.read(proc.stdout.fileno(), 65536):
                connection.sendall(data)
        except OSError:
            pass
        finally:
            connection.close()
            if proc is not None:
                with contextlib.suppress(OSError):
                    proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=5)

    def cleanup(self) -> None:
        self.stopped.set()
        self.listener.close()
        self.thread.join(timeout=1)
        with self.lock:
            for connection in self.connections:
                with contextlib.suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)
                connection.close()
            processes = list(self.processes)
        for proc in processes:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


def runtime_files(binary: Path) -> list[Path]:
    """Exact native binary, or its installed Node package and dependencies.

    Never grant a native executable's parent (which may be the user's bin).
    Python's dedicated installation is needed by the byte-only MCP proxy.
    """
    from lu_machinery.review.isolation import ReviewIsolationError

    executable = binary.resolve(strict=True)
    roots = [executable]
    with executable.open("rb") as handle:
        first = handle.readline(256)
    if first.startswith(b"#!"):
        if b"node" not in first:
            raise ReviewIsolationError("attempt_unsupported_script_runtime")
        node = shutil.which("node")
        if not node:
            raise ReviewIsolationError("attempt_node_unavailable")
        roots.append(Path(node).resolve(strict=True))
        package = next((p for p in executable.parents if (p / "package.json").is_file()), None)
        if package is None:
            raise ReviewIsolationError("attempt_node_package_unknown")
        roots.append(package)
        # Codex resolves an architecture-specific sibling package.
        if package.name == "codex" and package.parent.name == "@openai":
            roots.extend(p for p in package.parent.glob("codex-*") if (p / "package.json").is_file())
    interpreter = Path(sys.executable).resolve(strict=True)
    roots.extend([interpreter, interpreter.parent.parent / "lib"])
    return roots


class AttemptBoundary:
    created_interpreter = False
    review_venv: Path | None = None
    _session_task_id: str | None = None
    _session_run_nonce: str | None = None
    _session_account: str | None = None
    _session_home: Path | None = None
    _session_trusted_root: Path | None = None

    def __init__(
        self, *, agent: str, tool_config: dict[str, Any], consumer_workspace: Path | None = None,
    ):
        from lu_machinery.review.isolation import ReviewIsolationError, stage_engine_auth

        from .attempt_network import AttemptEgress
        from .review_mcp import SUPPORTED_HARNESSES, verify_review_attempt_paths

        # Claude's adapter must land with its own eligible cross-family review
        # before formal attempts can stage credentials or launch any process.
        self.consumer = consumer_workspace is not None
        self.full = tool_config.get("review_access") == "full"
        if agent == "claude" and not self.full:
            raise ReviewIsolationError("attempt_boundary_claude_adapter_pending")
        if agent not in SUPPORTED_HARNESSES:
            raise ReviewIsolationError("attempt_harness_unsupported")
        access = "full" if self.full else "isolated"
        self.sources_enabled = True
        if consumer_workspace is not None:
            from lu_machinery.orchestration.fleet_repos import fleet_repo_for_checkout

            if agent != "agy" or tool_config:
                raise ReviewIsolationError("agy_consumer_boundary_requires_default_config")
            root = _agy_consumer_checkout(consumer_workspace)
            # Use the same fleet declaration as sources_server_path. The
            # sandboxed checkout owns this choice even when the host has a
            # different default product root.
            repo = fleet_repo_for_checkout(root)
            self.sources_enabled = repo is None or repo.sources_server is not None
            closure: dict[str, bytes] = {}
        else:
            config = Path(tool_config["mcp_config_path"])
            verify_review_attempt_paths(config)
            self.config_path = config
            server = json_depth.loads(config.read_bytes(), max_depth=512)["mcpServers"]["sources"]
            if server["env"].get("LU_REVIEW_ACCESS") != access:
                raise ReviewIsolationError("attempt_review_access_mismatch")
            data = Path(tool_config["review_manifest"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != server["env"]["LU_REVIEW_MANIFEST_SHA256"]:
                raise ReviewIsolationError("attempt_manifest_hash_mismatch")
            if server["env"]["LU_REVIEW_ATTEMPT_ID"] != tool_config["attempt_id"]:
                raise ReviewIsolationError("attempt_identity_mismatch")
            root = Path(tool_config["review_input_root"]).resolve(strict=True)
            closure = {} if self.full else authorized_closure(yaml.safe_load(data), root)
        self.reject_root = root
        temporary_parent = tool_config.get("read_only_tmp_root")
        if self.consumer and Path(tempfile.gettempdir()).resolve().is_relative_to(root):
            raise ReviewIsolationError("agy_consumer_scratch_inside_checkout")
        self.temp = tempfile.TemporaryDirectory(prefix="attempt-", dir=temporary_parent)
        self.connection: SourcesConnection | SourcesRelay | None = None
        self.egress = None
        self.egress_evidence: dict = {}
        self.agent = agent
        self._session_task_id = (
            tool_config.get("session_task_id") if isinstance(tool_config.get("session_task_id"), str) else None
        )
        self._session_run_nonce = (
            tool_config.get("run_nonce") if isinstance(tool_config.get("run_nonce"), str) else None
        )
        self._session_account = next(
            (
                tool_config[key]
                for key in (AGY_ACCOUNT_KEY, CODEX_ACCOUNT_KEY, CLAUDE_ACCOUNT_KEY)
                if isinstance(tool_config.get(key), str) and tool_config[key]
            ),
            None,
        )
        self._session_home: Path | None = None
        self._session_trusted_root: Path | None = None
        try:
            if platform.system() != "Linux":
                raise ReviewIsolationError(
                    "full_review_bwrap_unavailable" if self.full or self.consumer else "attempt_network_namespace_unavailable"
                )
            base = Path(self.temp.name).resolve()
            if self.consumer:
                self.workspace = root
            elif self.full:
                self.workspace = Path(tool_config["review_cwd"]).resolve(strict=True)
            else:
                self.workspace = base / "inputs"
                self.workspace.mkdir(mode=0o700)
            self.write_root = base / "runtime"
            self.write_root.mkdir(mode=0o700)
            self._session_trusted_root = self.write_root
            for name, content in closure.items():
                destination = self.workspace / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            home = self.write_root / "home"
            (self.write_root / "tmp").mkdir()
            self.env = {"LANG": "C.UTF-8"} if self.consumer else build_agent_env(provider=agent)
            home.mkdir()
            self._session_home = home
            if agent == "codex":
                self.env.update(stage_codex_account_auth(tool_config.get(CODEX_ACCOUNT_KEY), home))
            elif agent != "agy":
                self.env.update(stage_engine_auth(agent, write_home=home))
            if agent == "claude":
                self.env.update(linux_claude_auth(tool_config.get(CLAUDE_ACCOUNT_KEY)))
            self.env.update(HOME=str(home), TMPDIR=str(self.write_root / "tmp"))
            # Native CLI shell discovery calls getpwuid. Supply only this
            # namespace's account, never the host's passwd/group databases.
            self.passwd = self.write_root / "passwd"
            self.group = self.write_root / "group"
            self.passwd.write_text(f"review:x:{os.getuid()}:{os.getgid()}:Review seat:{home}:/bin/bash\n")
            self.group.write_text(f"review:x:{os.getgid()}:\n")
            self.env.update(USER="review", LOGNAME="review", SHELL="/bin/bash")
            self.env.pop("GIT_DIR", None)
            self.env.pop("GIT_WORK_TREE", None)
            self.egress_endpoint = self.write_root / "egress.sock"
            self.egress = AttemptEgress(self.egress_endpoint)
            self.forwarder = self.write_root / "forwarder.py"
            self.forwarder.write_bytes(Path(__file__).with_name("attempt_forwarder.py").read_bytes())
            proxy_servers = {}
            proxy_python = Path(sys.executable).resolve(strict=True)
            if self.sources_enabled:
                proxy = self.write_root / "stdio.py"
                proxy.write_bytes(Path(__file__).with_name("attempt_proxy.py").read_bytes())
                self.endpoint = self.write_root / "sources.sock"
                if self.consumer:
                    from lu_machinery.dispatcher.agy_sandbox import SourcesRelay

                    from .review_mcp import REVIEWER_SOURCES_ENV, review_tools

                    self.connection = SourcesRelay(self.endpoint, review_tools(access), dict(REVIEWER_SOURCES_ENV))
                else:
                    self.connection = SourcesConnection(self.endpoint, server)
                # -I keeps the proxy directory and PYTHONPATH from supplying code.
                proxy_servers["sources"] = {
                    "command": str(proxy_python),
                    "args": ["-I", str(proxy), str(self.endpoint)],
                }
            proxy_config = self.write_root / ("consumer.mcp.json" if self.consumer else "mcp.json")
            proxy_config.write_text(json.dumps({"mcpServers": proxy_servers}))
            if self.consumer:
                self.config_path = proxy_config
            self.tool_config = {
                **tool_config,
                "mcp_config_path": str(proxy_config),
                "review_write_root": str(self.write_root),
                "review_attempt_boundary": self,
            }
            self.tool_config.pop("read_only_tmp_root", None)
            if agent == "codex":
                from .review_mcp import _render_codex_review_config, _toml_string

                # The renderer JSON-escapes the path. A raw replace misses quotes, backslashes and non-ASCII.
                rendered = _render_codex_review_config(proxy_python, proxy, {})
                needle = f"args = [{_toml_string('-I')}, {_toml_string(str(proxy))}]"
                isolated = "args = [" + ", ".join(
                    _toml_string(part) for part in ("-I", str(proxy), str(self.endpoint))
                ) + "]"
                if rendered.count(needle) != 1:
                    raise ReviewIsolationError("attempt_codex_proxy_args_unisolated")
                codex_home = home / ".codex"
                (codex_home / "config.toml").write_text(rendered.replace(needle, isolated, 1))
                self.tool_config["codex_home_override"] = str(codex_home)
                self.tool_config["attempt_os_sandbox"] = True
            elif agent == "agy":
                from .agy_hook_config import GUARD_NAME, guard_registration
                from .review_mcp import (
                    _create_file,
                    _open_owned_dir,
                    agy_review_mcp_config_path,
                    agy_review_settings,
                )

                target = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
                target.parent.mkdir(parents=True, exist_ok=True)
                login = _agy_attempt_login(tool_config.get(AGY_ACCOUNT_KEY))
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(login)
                mcp = agy_review_mcp_config_path(home)
                mcp.parent.mkdir(parents=True, exist_ok=True)
                mcp.write_bytes(proxy_config.read_bytes())
                home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                gemini_fd = config_fd = None
                try:
                    gemini_fd = _open_owned_dir(".gemini", dir_fd=home_fd)
                    config_fd = _open_owned_dir("config", dir_fd=gemini_fd)
                    _create_file("hooks.json", config_fd, json.dumps({GUARD_NAME: guard_registration()}).encode())
                finally:
                    for descriptor in (config_fd, gemini_fd, home_fd):
                        if descriptor is not None:
                            os.close(descriptor)
                settings = target.parent / "settings.json"
                fd = os.open(settings, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as handle:
                    handle.write(json.dumps(agy_review_settings(
                        access,
                        checkout_root=consumer_workspace or self.workspace,
                        sources_enabled=self.sources_enabled,
                    )))
                self.tool_config["agy_home_override"] = str(home)
                self.env["AGY_APP_DATA_DIR"] = str(target.parent)
            else:
                if not self.full:
                    self.tool_config["allowed_tools"] = "Read,Glob,Grep," + str(tool_config.get("allowed_tools", ""))
        except BaseException:
            self.cleanup()
            raise

    def wrap(self, cmd: list[str], env_overrides: dict[str, str]) -> tuple[list[str], dict[str, str]]:
        from lu_machinery.review.isolation import ReviewIsolationError, prepare_host_sandbox, wrap_argv_with_sandbox

        binary = Path(shutil.which(cmd[0]) or cmd[0]).resolve(strict=True)
        runtime = runtime_files(binary)
        reject = self.reject_root
        if not self.full and any(p.is_relative_to(reject) or reject.is_relative_to(p) for p in runtime):
            raise ReviewIsolationError("attempt_runtime_overlaps_repository")
        full_reads: list[Path]
        if self.consumer:
            full_reads, hidden = [], _agy_consumer_hidden_roots(self.workspace)
        else:
            full_reads, hidden = full_review_reads(self.workspace) if self.full else ([], [])
        shell_mounts: list[str] = []
        aliases: dict[Path, Path] = {}
        # Full Claude and Codex seats have a shell, and the review prompt asks
        # them to run `.venv/bin/python -m scripts.review.validate` from the
        # checkout. Claude's Bash hooks also name this interpreter and the
        # installed guards. Supply both read-only, as write workers and AGY do.
        shell_review = self.full and self.agent in {"claude", "codex"}
        hooked = shell_review and self.agent == "claude"
        if shell_review:
            from lu_machinery.dispatcher.agy_sandbox import _link_interpreter, _review_reads, _review_venv, _venv

            try:
                venv = _venv()
                # Directory links in the interpreter chain (such as a managed
                # Python's minor-version link) are recreated as aliases.
                product = main_checkout_root(self.workspace)
                if self.review_venv is None:
                    self.review_venv = _review_venv(product, self.workspace, self.write_root.parent)
                runtime.extend(_review_reads(self.review_venv, aliases=aliases))
                if hooked:
                    # Hook commands spell this process's interpreter lexically.
                    lexical_venv = Path(sys.executable).parent.parent
                    if lexical_venv != venv:
                        aliases[lexical_venv] = venv
                    runtime.extend([machinery_root(), machinery_path("agents_extensions/shared/hooks")])
                    # The primary-write guard still validates both Git roots. Expose
                    # the branch identity without mounting a second object store.
                    runtime.append(product / ".git/HEAD")
                    primary = configured_primary_root(self.env)
                    if primary is not None and primary != product:
                        git_dir = primary / ".git"
                        runtime.append(git_dir / "HEAD")
                        shell_mounts.extend(["--dir", str(git_dir / "objects"), "--dir", str(git_dir / "refs")])
                if _link_interpreter(self.workspace, self.review_venv):
                    self.created_interpreter = True
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                raise ReviewIsolationError("full_review_interpreter_unavailable") from None
        self.sandbox = prepare_host_sandbox(
            engine=self.agent,
            snapshot_root=self.workspace,
            write_root=self.write_root,
            reject_root=reject,
            runtime_reads=[*runtime, *full_reads, *([self.endpoint] if self.sources_enabled else [])],
            network_allowed=False,
        )
        if self.egress is None or not self.egress.thread.is_alive():
            raise ReviewIsolationError("attempt_egress_unavailable")
        # -I: the projected forwarder is stdlib-only. Its directory and PYTHONPATH must not supply code.
        argv = [
            str(Path(sys.executable).resolve(strict=True)),
            "-I",
            str(self.forwarder),
            str(self.egress_endpoint),
            str(binary),
            *cmd[1:],
        ]
        env = {**self.env, **env_overrides}
        env["HOME"] = self.env["HOME"]
        env["TMPDIR"] = self.env["TMPDIR"]
        env["PATH"] = "/usr/bin:/bin:" + str(binary.parent)
        for name in list(env):
            if name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
                env.pop(name)
        bwrap_mounts: list[str] = []
        if self.sandbox.mechanism == "linux-bwrap":
            # A private procfs supports native executable discovery without
            # exposing host processes, descriptors, cwd or environment.
            masks = [argument for path in hidden for argument in ("--tmpfs", str(path), "--remount-ro", str(path))]
            for alias, target in aliases.items():
                if not any(alias.is_relative_to(root) for root in self.sandbox.read_roots):
                    shell_mounts.extend(["--dir", str(alias.parent), "--symlink", str(target), str(alias)])
            bwrap_mounts = [
                *masks,
                *shell_mounts,
                "--ro-bind",
                str(self.passwd),
                "/etc/passwd",
                "--ro-bind",
                str(self.group),
                "/etc/group",
                "--cap-drop",
                "ALL",
                "--proc",
                "/proc",
                "--chdir",
                str(self.workspace),
                # A writable root would let the seat replace the interpreter
                # aliases or the Git skeleton its own hooks read.
                *(("--remount-ro", "/") if self.consumer or shell_review else ()),
            ]
        # The wrapper applies these before it seals a state-root stub read-only:
        # an interpreter alias may live under the state root ($LU_PYTHON).
        return wrap_argv_with_sandbox(argv, self.sandbox, bwrap_mounts=bwrap_mounts), env

    def verify_seat(self, cmd: list[str], env_overrides: dict[str, str]) -> None:
        """Probe CLI compatibility and effective MCP inside the full OS boundary."""
        if not (self.full or self.consumer):
            return
        from lu_machinery.review.isolation import CLAUDE_MIN_SUPPORTED_CLI_VERSION, ReviewIsolationError

        from .review_mcp import _config_flags, verify_agy_review_effective_mcp, verify_codex_review_effective_mcp

        if self.agent == "codex":
            verify_codex_review_effective_mcp(
                config_path=self.config_path,
                cwd=self.workspace,
                codex_bin=cmd[0],
                config_flags=_config_flags(cmd),
                boundary=self,
            )
            return
        version_cmd, env = self.wrap([cmd[0], "--version"], env_overrides)
        version = subprocess.run(version_cmd, env=env, capture_output=True, text=True, timeout=5, check=False)
        if self.agent == "claude":
            from lu_machinery.utils.claude_version import _parse_claude_semver

            parsed = _parse_claude_semver(version.stdout + version.stderr)
            if version.returncode != 0 or parsed is None or parsed < CLAUDE_MIN_SUPPORTED_CLI_VERSION:
                raise ReviewIsolationError("full_review_claude_version_unverified")
        else:
            from .adapters.agy import _AGY_MIN_BACKGROUND_WAIT_VERSION, _AGY_VERSION_RE

            match = _AGY_VERSION_RE.search(version.stdout)
            parsed = tuple(int(match.group(name)) for name in ("major", "minor", "patch")) if match else None
            if version.returncode != 0 or parsed is None or parsed < _AGY_MIN_BACKGROUND_WAIT_VERSION:
                raise ReviewIsolationError("full_review_agy_version_unverified")
            verify_agy_review_effective_mcp(
                config_path=self.config_path,
                cwd=self.workspace,
                env=env,
                agy_bin=cmd[0],
                boundary=self,
            )

    def _export_session(self) -> dict | None:
        """Export only allowlisted session files from the attempt's private home before temp removal (#3975)."""
        if not self._session_task_id or self._session_home is None or self._session_trusted_root is None:
            return None
        from lu_machinery.dispatcher import session_retention

        if self.agent not in session_retention.SUPPORTED_PROVIDERS:
            return None
        max_export_s = 5.0  # not-a-parameter: bounded best-effort session export before temporary home removal
        try:
            return session_retention.export_attempt_home_session(
                self.agent,
                self._session_home,
                trusted_root=self._session_trusted_root,
                task_id=self._session_task_id,
                run_nonce=self._session_run_nonce,
                account=self._session_account,
                server="main",
                max_duration_s=max_export_s,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            return session_retention.missing_session(
                self.agent,
                server="main",
                account=self._session_account,
                reason=f"export_error:{type(exc).__name__}",
            )

    def cleanup(self) -> dict:
        try:
            if self.egress is not None:
                try:
                    self.egress.cleanup()
                finally:
                    self.egress_evidence = {
                        "records": [dict(record) for record in self.egress.records],
                        "overflow_count": self.egress.overflow_count,
                    }
        finally:
            try:
                if self.connection is not None:
                    self.connection.cleanup()
            finally:
                try:
                    if self.created_interpreter:
                        (self.workspace / ".venv").unlink(missing_ok=True)
                finally:
                    try:
                        exported = self._export_session()
                        if exported is not None:
                            self.egress_evidence["session"] = exported
                    finally:
                        self.temp.cleanup()
        return self.egress_evidence


def verify_full_review_tree(manifest_path: Path, cwd: Path) -> None:
    """Verify the actual full checkout against every manifest pin before launch.

    A separate review tree is allowed only when its pinned bytes match. Other
    repository files are context, never evidence without a sources receipt.
    """
    from lu_machinery.review.isolation import ReviewIsolationError
    from lu_machinery.review.product_hooks import attempt_hooks

    hooks = attempt_hooks()
    try:
        manifest = yaml.safe_load(manifest_path.read_bytes())
        for _, entry in hooks.pinned_entries(manifest):
            data = safe_read_attempt_file(cwd / entry["path"], trusted_root=cwd)
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise ReviewIsolationError("full_review_tree_mismatch")
        if hooks.pin_refusals(manifest, cwd):
            raise ReviewIsolationError("full_review_manifest_ineligible")
        checkout = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=30, check=False
        )
        if checkout.returncode or Path(checkout.stdout.strip()).resolve() != cwd.resolve():
            raise ReviewIsolationError("full_review_checkout_missing")
        sparse = subprocess.run(
            ["git", "config", "--bool", "core.sparseCheckout"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if sparse.returncode not in (0, 1) or sparse.stdout.strip() == "true":
            raise ReviewIsolationError("full_review_requires_full_checkout")
    except (OSError, ValueError, AttemptReadError, subprocess.SubprocessError) as exc:
        raise ReviewIsolationError("full_review_tree_mismatch") from exc


def full_review_reads(workspace: Path) -> tuple[list[Path], list[Path]]:
    """Exact linked-worktree Git context and corpus, never the owning checkout.

    Git follows the checkout's .git file to its own metadata and the shared
    objects/refs. Do not grant the shared metadata's other worktrees or its
    checkout. Host task/receipt stores and nested checkouts are masked even
    when present in the reviewed tree. External object alternates are refused.
    """
    from lu_machinery.review.isolation import ReviewIsolationError

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode:
            raise ReviewIsolationError("full_review_git_context_unavailable")
        git_dir, common = (Path(p).resolve(strict=True) for p in result.stdout.splitlines())
        alternates = common / "objects/info/alternates"
        if alternates.exists() and alternates.read_bytes().strip():
            raise ReviewIsolationError("full_review_git_alternates_unsupported")
        reads = []
        if not git_dir.is_relative_to(workspace):
            reads.append(git_dir)
        if not common.is_relative_to(workspace):
            reads.extend(
                path
                for name in ("objects", "refs", "packed-refs", "config", "shallow")
                if (path := common / name).exists()
            )
        # Corpus can be absent in a fixture; linked checkouts normally share it.
        corpus = common.parent / "data"
        if common.name == ".git" and corpus.is_dir() and not corpus.is_relative_to(workspace):
            reads.append(corpus.resolve(strict=True))
        hidden = [
            p for p in (state_paths.batch_state_dir(workspace), workspace / ".worktrees", workspace / ".git/worktrees") if p.is_dir()
        ]
        _refuse_special_files((workspace, *reads), hidden)
        return reads, hidden
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ReviewIsolationError("full_review_git_context_unavailable") from exc


def _refuse_special_files(roots: Iterable[Path], hidden: list[Path]) -> None:
    from lu_machinery.review.isolation import ReviewIsolationError

    for root in roots:
        if root.is_dir():
            for directory, subdirs, files in os.walk(root, followlinks=False):
                parent = Path(directory)
                subdirs[:] = [name for name in subdirs if parent / name not in hidden]
                for name in (*subdirs, *files):
                    mode = (parent / name).lstat().st_mode
                    if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
                        raise ReviewIsolationError("full_review_special_file_refused")


def _agy_consumer_checkout(workspace: Path) -> Path:
    from lu_machinery.orchestration.execution_safe_git import run_git
    from lu_machinery.review.isolation import ReviewIsolationError

    try:
        root = workspace.resolve(strict=True)
        git = run_git(["rev-parse", "--show-toplevel"], cwd=root, env={}, capture_output=True, text=True)
        if git.returncode or Path(git.stdout.removesuffix("\n")) != root or Path.home().resolve().is_relative_to(root):
            raise ReviewIsolationError("agy_consumer_checkout_required")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReviewIsolationError("agy_consumer_checkout_required") from exc
    return root


def _agy_consumer_hidden_roots(workspace: Path) -> list[Path]:
    from lu_machinery.review.isolation import ReviewIsolationError

    from .agy_hook_config import AGY_WORKSPACE_CONFIG_DIRS

    # Do not load consumer-owned MCP, plugin or hook definitions. Do not
    # expose another worktree, the dispatch store or primary Git config.
    hidden = []
    for name in (*AGY_WORKSPACE_CONFIG_DIRS, ".git", ".worktrees", "batch_state"):
        path = workspace / name
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(mode):
            hidden.append(path)
        elif name in AGY_WORKSPACE_CONFIG_DIRS or stat.S_ISLNK(mode):
            raise ReviewIsolationError("agy_consumer_unsafe_checkout_entry")
    _refuse_special_files((workspace,), hidden)
    return hidden


def prepare_attempt_boundary(agent: str, mode: str, session_id: str | None, tool_config: dict | None):
    """Use the isolated boundary with only a wider read set for full attempts."""
    tc = tool_config or {}
    if not (tc.get("review_id") or tc.get("attempt_id")):
        return None
    from lu_machinery.review.isolation import ReviewIsolationError

    required = ("review_id", "attempt_id", "review_manifest", "review_input_root", "mcp_config_path")
    if mode != "read-only" or session_id is not None or not tc.get("strict_mcp_config"):
        raise ReviewIsolationError("attempt_requires_fresh_read_only_sources")
    if any(not tc.get(key) for key in required):
        raise ReviewIsolationError("attempt_boundary_inputs_missing")
    access = tc.get("review_access", "isolated")  # legacy runtime callers remain isolated
    if access == "isolated":
        return AttemptBoundary(agent=agent, tool_config=tc)
    if access != "full":
        raise ReviewIsolationError("review_access_invalid")
    from .review_mcp import SUPPORTED_HARNESSES, verify_review_attempt_paths

    if agent not in SUPPORTED_HARNESSES:
        raise ReviewIsolationError("full_review_harness_unsupported")
    if any(tc.get(key) for key in ("review_isolation", "attempt_os_sandbox", "review_attempt_boundary")):
        raise ReviewIsolationError("full_review_write_denial_conflict")
    config = Path(tc["mcp_config_path"])
    verify_review_attempt_paths(config)
    server = json_depth.loads(config.read_bytes(), max_depth=512)["mcpServers"]["sources"]
    if (
        hashlib.sha256(Path(tc["review_manifest"]).read_bytes()).hexdigest()
        != server["env"]["LU_REVIEW_MANIFEST_SHA256"]
    ):
        raise ReviewIsolationError("attempt_manifest_hash_mismatch")
    if server["env"]["LU_REVIEW_ATTEMPT_ID"] != tc["attempt_id"]:
        raise ReviewIsolationError("attempt_identity_mismatch")
    if not tc.get("review_cwd"):
        raise ReviewIsolationError("full_review_cwd_missing")
    if agent == "claude" and (not tc.get("reviewer_tools") or tc.get("allowed_tools")):
        raise ReviewIsolationError("full_review_write_denial_missing")
    verify_full_review_tree(Path(tc["review_manifest"]), Path(tc["review_cwd"]))
    return AttemptBoundary(agent=agent, tool_config=tc)

"""Labelled Codex homes, and the one owner that renews and proves their sign-ins.

Bindings contain locations and budget, never credentials. ``python -m lu_machinery.agent_runtime.codex_accounts renew``
is the only process that renews a login: Codex's renewal key works once, so a renewal in a disposable copy, in a
sandbox that cannot save, or in a killed run signs the account out. Dispatched workers get ``NO_RENEWAL_ENV``.
No function here prints, logs or raises any part of a login.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import glob
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from lu_machinery.agent_runtime.attempt_boundary import (
    ClaudeAccountRefused,
    _read_private_json,
)
from lu_machinery.common import json_depth, user_config

if TYPE_CHECKING:
    from lu_machinery.dispatcher.hands_ssh import SshHands

DEFAULT_CODEX_ACCOUNT = "sub"
# Routes are account {a, b} x kind {sub, api}. Account a keeps its original labels, "sub"
# (the default home) and "api"; every other route is bound by its own entry, under its
# recorded label, in the private codex_accounts.json.
CODEX_BOUND_ACCOUNTS = ("api", "b-sub", "b-api")
CODEX_ACCOUNT_LABELS = (DEFAULT_CODEX_ACCOUNT, *CODEX_BOUND_ACCOUNTS)
# Routes logged in with a ChatGPT subscription, so each has its own plan usage window.
# The "api" routes are billed per token and have none.
CODEX_SUBSCRIPTION_ACCOUNTS = (DEFAULT_CODEX_ACCOUNT, "b-sub")
# Accepted spellings, resolved to the recorded label before anything else reads them.
CODEX_ACCOUNT_ALIASES = {"a-sub": "sub", "a-api": "api", "b": "b-sub"}
# Account a's routes keep their original behaviour; account b's must show a login at admission.
_LOGIN_PROBED_ACCOUNTS = ("b-sub", "b-api")
_LOGIN_STATUS_TIMEOUT_S = 30
_AUTH_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
# The address Codex sends a renewal to. This one is no web address: Codex refuses it before it opens a connection, so
# neither the provider nor an HTTP proxy ever gets the login's single-use renewal key. A run that holds this setting
# keeps using the access token it has.
NO_RENEWAL_ENV = {"CODEX_REFRESH_TOKEN_URL_OVERRIDE": "disabled:no-renewal"}
# An access token lives ten days, and Codex itself renews only in its last minutes. Seven days leave time to repair a
# failed renewal, and the sign-in page calls a login with less than seven days left "expiring soon".
RENEW_BEFORE_S = 7 * 86400.0  # not-a-parameter: follows the token's ten days and the page's "expiring soon"
LOGIN_PROOF_MAX_AGE_S = 300.0  # not-a-parameter: half the ten minutes between two runs of the timer
# One failed renewal or check can be a short outage: these say how long it must last before it is an alert.
_RENEWAL_ALERT_AFTER_S = 86400.0  # not-a-parameter: one of the seven days in which a renewal is tried
_UNVERIFIED_ALERT_AFTER_S = 1800.0  # not-a-parameter: three runs of the timer in a row
_PROOF_TIMEOUT_S = 15.0  # not-a-parameter: the check takes about one second
_ALERT_TIMEOUT_S = 60.0  # not-a-parameter: one local command
_LOGIN_DEPTH = 64  # not-a-parameter: far above the three levels of a login or of an answer
_RENEWAL_TIMEOUT_S = 120.0  # not-a-parameter: a renewal that is cut off can lose the login, so far longer than needed
_RENEWAL_DIR = ".login-renewal"
_ATTEMPT_FILE = "attempt"
_PROOF_FILE = ".login-proof.json"
# A key whose renewal has an unknown outcome is sent again only when this little of the login is left to lose.
_LAST_TRIES_S = 86400.0  # not-a-parameter: one of the login's ten days
# The provider or the login itself says that nobody can work with it; any other code means "not proven".
SIGNED_OUT_CODES = frozenset({
    "codex_account_not_logged_in", "codex_account_login_expired", "codex_account_login_rejected"})
_alerted: set[tuple[str, str | None, int, str]] = set()  # saves the process a message that Fleet Comms already has
# When a server stopped answering (account ``None``) or an account's login went missing, until that is over.
_broken_since: dict[tuple[str, str | None], float] = {}
_seen: set[tuple[str, str | None]] = set()  # accounts that a server had since this process started


class CodexAccountRefused(ValueError):
    """Value-free refusal safe for task records and diagnostics."""

    def __init__(self, code: str, *, ends_at: datetime | None = None):
        self.code = code
        self.ends_at = ends_at  # when the refused login ends, if it names that
        super().__init__(f"CODEX_ACCOUNT_REFUSED: {code}")


@dataclass(frozen=True)
class CodexAccountBinding:
    codex_home: Path = field(repr=False)
    budget_usd: Decimal


def resolve_codex_account_label(raw: object) -> str:
    if raw is None:
        return DEFAULT_CODEX_ACCOUNT
    if isinstance(raw, str) and raw in CODEX_ACCOUNT_LABELS:
        return raw
    if isinstance(raw, str) and raw in CODEX_ACCOUNT_ALIASES:
        return CODEX_ACCOUNT_ALIASES[raw]
    raise CodexAccountRefused("codex_account_unknown")


def resolve_dispatch_codex_account(
    explicit: object = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """A codex dispatch's label and source: explicit flag, runtime config override, else built-in default."""
    if explicit is not None:
        return resolve_codex_account_label(explicit), "explicit"
    from lu_machinery.config_layer.agent_defaults import default_account_setting

    cfg_label, overridden = default_account_setting("codex", env=environ)
    resolved = resolve_codex_account_label(cfg_label)
    if resolved not in CODEX_SUBSCRIPTION_ACCOUNTS:
        raise CodexAccountRefused("codex_account_default_not_subscription")
    return resolved, ("config-override" if overridden else "builtin")


def _load_bindings(environ: Mapping[str, str] | None) -> dict[str, CodexAccountBinding]:
    """Read private codex_accounts.json, with the same file protections as Claude bindings.

    Format: {"schema_version": 1, "accounts": {"<label>":
    {"codex_home": "<absolute private directory>", "budget_usd": 200}, ...}}, with one entry
    per bound route label (CODEX_BOUND_ACCOUNTS); a route without one refuses as unbound.
    budget_usd is the meter's reference budget.
    LU_CODEX_ACCOUNTS_FILE overrides the machinery user config location.
    """
    path = user_config.config_file(environ, "LU_CODEX_ACCOUNTS_FILE", "codex_accounts.json")
    try:
        data = None if path is None else _read_private_json(path, limit=16384, code="claude_account_binding")
    except ClaudeAccountRefused as exc:
        raise CodexAccountRefused(exc.code.replace("claude_account", "codex_account")) from None
    if data is None:
        raise CodexAccountRefused("codex_account_binding_missing")
    bindings = {}
    try:
        if (not isinstance(data, dict) or set(data) != {"schema_version", "accounts"}
                or type(data["schema_version"]) is not int or data["schema_version"] != 1
                or not isinstance(data["accounts"], dict) or not data["accounts"]
                or not set(data["accounts"]) <= set(CODEX_BOUND_ACCOUNTS)):
            raise ValueError
        for label, entry in data["accounts"].items():
            if not isinstance(entry, dict) or set(entry) != {"codex_home", "budget_usd"}:
                raise ValueError
            home = entry["codex_home"]
            if (not isinstance(home, str) or not Path(home).is_absolute()
                    or any(ord(c) < 32 or ord(c) == 127 for c in home)):
                raise ValueError
            budget = Decimal(str(entry["budget_usd"]))
            if not budget.is_finite() or budget <= 0:
                raise ValueError
            bindings[label] = CodexAccountBinding(Path(home), budget)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise CodexAccountRefused("codex_account_binding_invalid") from None
    return bindings


def load_codex_account_binding(environ: Mapping[str, str] | None = None, label: str = "api") -> CodexAccountBinding:
    """The binding of one route; a route the file does not bind refuses, never substitutes."""
    binding = _load_bindings(environ).get(resolve_codex_account_label(label))
    if binding is None:
        raise CodexAccountRefused("codex_account_unbound")
    return binding


def _require_login(env: Mapping[str, str], directory: Path) -> None:
    """Ask Codex whether the bound home holds a login; only the exit status is read."""
    codex = shutil.which("codex", path=env.get("PATH"))
    if codex is None:
        raise CodexAccountRefused("codex_account_login_unverified")
    try:
        result = subprocess.run(
            [codex, "login", "status"], env=dict(env), cwd=directory, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_LOGIN_STATUS_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise CodexAccountRefused("codex_account_login_unverified") from None
    if result.returncode != 0:
        raise CodexAccountRefused("codex_account_not_logged_in")


def default_codex_home(environ: Mapping[str, str] | None = None) -> Path:
    """Account a's home (label ``sub``): ``$HOME/.codex``, whatever ``CODEX_HOME`` says."""
    env = os.environ if environ is None else environ
    return Path(env.get("HOME") or Path.home()) / ".codex"


def _validated_bound_home(label: str, bindings: Mapping[str, CodexAccountBinding],
                          environ: Mapping[str, str]) -> Path:
    """The bound home of ``label``: a private directory of this user, not account a's, not shared."""
    if label not in bindings:
        raise CodexAccountRefused("codex_account_unbound")
    try:
        directory = bindings[label].codex_home
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise CodexAccountRefused("codex_account_home_not_private")
        if directory.resolve() == default_codex_home(environ).resolve():
            raise CodexAccountRefused("codex_account_binding_is_default")
        if any(other != label and os.path.realpath(binding.codex_home) == os.path.realpath(directory)
               for other, binding in bindings.items()):
            raise CodexAccountRefused("codex_account_binding_shared")
    except OSError:
        raise CodexAccountRefused("codex_account_home_unavailable") from None
    return directory


def codex_account_home(label: object, environ: Mapping[str, str] | None = None) -> Path:
    """The home a reader of ``label``'s own state (usage window, login) must use; refuses, never substitutes.

    ``sub`` is ``$HOME/.codex``; ambient ``CODEX_HOME`` is ignored, so a process
    started on another account's home cannot report that account as ``sub``.
    Every other label is its validated binding. Runs no subprocess.
    """
    env = os.environ if environ is None else environ
    label = resolve_codex_account_label(label)
    if label == DEFAULT_CODEX_ACCOUNT:
        return default_codex_home(env)
    return _validated_bound_home(label, _load_bindings(env), env)


def codex_account_of_environment(environ: Mapping[str, str] | None = None) -> str | None:
    """The label whose home ``CODEX_HOME`` selects, or ``None`` when it cannot be attributed.

    Unset, or account a's home, is ``sub``; a bound home is its label. A scoped
    or unknown home, or an unreadable binding file, is ``None``: callers must
    treat it as unattributed, never as a guessed account.
    """
    env = os.environ if environ is None else environ
    home = env.get("CODEX_HOME")
    if not home:
        return DEFAULT_CODEX_ACCOUNT
    try:
        target = os.path.realpath(home)
        if target == os.path.realpath(default_codex_home(env)):
            return DEFAULT_CODEX_ACCOUNT
        bindings = _load_bindings(env)
    except (CodexAccountRefused, OSError, ValueError):
        return None
    matches = [label for label, binding in bindings.items() if os.path.realpath(binding.codex_home) == target]
    return matches[0] if len(matches) == 1 else None


def codex_account_env(label: object, environ: Mapping[str, str]) -> dict[str, str]:
    """Preserve the default route; bind a labelled run to its own home or refuse.

    Called at admission with the ambient environment and again at launch. No auth
    file is opened: Codex itself uses the login already stored in the selected home.
    An account-b route must also report a login there (`codex login status`).
    """
    label = resolve_codex_account_label(label)
    if label == DEFAULT_CODEX_ACCOUNT:
        return dict(environ)
    if any(environ.get(name) for name in _AUTH_ENV):
        raise CodexAccountRefused("codex_account_ambient_conflict")
    directory = _validated_bound_home(label, _load_bindings(environ), environ)
    try:
        if environ.get("CODEX_HOME") and not directory.samefile(Path(environ["CODEX_HOME"])):
            raise CodexAccountRefused("codex_account_ambient_conflict")
    except OSError:
        raise CodexAccountRefused("codex_account_home_unavailable") from None
    env = {name: value for name, value in environ.items() if name not in _AUTH_ENV}
    env["CODEX_HOME"] = str(directory)
    if label in _LOGIN_PROBED_ACCOUNTS:
        _require_login(env, directory)
    return env


def _codex_program() -> tuple[str | None, str]:
    """The Codex CLI and the PATH it runs with: a service's or an ssh command's own names neither it nor its Node."""
    from lu_machinery.dispatcher import site_deps

    search = [os.environ.get("PATH") or os.defpath, str(Path.home() / ".local" / "bin")]
    if shutil.which("node") is None:
        for template in site_deps._configured_toolchain_templates():
            search += sorted(glob.glob(template.replace("{major}", "[0-9]*")), reverse=True)
    path = os.pathsep.join(search)
    return shutil.which("codex", path=path), path


def _codex_answer(home: Path, method: str, params: dict[str, Any], *,
                  before_renewal: Callable[[int], None] | None = None) -> dict[str, Any] | None:
    """The reply of Codex's own app server on ``home`` to one request, or ``None`` when it gave none in time.

    Codex reaches the provider's renewal address only with ``before_renewal``, which gets its process group before the
    request goes out; an ``OSError`` there stops the request. The reply of a refused request quotes the provider, so
    callers never pass its text on.
    """
    renew = before_renewal is not None
    codex, path = _codex_program()
    if codex is None:
        return None
    env = {name: os.environ[name] for name in ("LANG", "LC_ALL") if os.environ.get(name)}
    env.update(PATH=path, HOME=str(Path.home()), CODEX_HOME=str(home), **({} if renew else NO_RENEWAL_ENV))
    requests = ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "machinery", "version": "1"}}},
                {"method": "initialized"}, {"id": 2, "method": method, "params": params})
    try:
        # Fixed argv from a resolved CLI path, no shell, minimal environment.
        proc = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [codex, "app-server"], env=env, cwd=home, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return None

    def stop() -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)

    timer = threading.Timer(_RENEWAL_TIMEOUT_S if renew else _PROOF_TIMEOUT_S, stop)
    timer.start()
    try:
        if proc.stdin is None or proc.stdout is None:  # never with PIPE; tells the type checker
            return None
        if before_renewal is not None:
            before_renewal(proc.pid)
        proc.stdin.write(b"".join(json.dumps(request).encode() + b"\n" for request in requests))
        proc.stdin.flush()
        while line := proc.stdout.readline(1024 * 1024):
            message = json_depth.loads(line, max_depth=_LOGIN_DEPTH)
            if isinstance(message, dict) and message.get("id") == 2:
                proc.stdin.close()  # Codex finishes what it is writing and exits
                proc.wait()
                return message
    except (OSError, ValueError, RecursionError):
        pass
    finally:
        if proc.poll() is None:
            stop()
        timer.cancel()
        proc.wait()
        for pipe in (proc.stdin, proc.stdout):
            with contextlib.suppress(OSError):
                pipe.close()  # type: ignore[union-attr]
    return None


def _login_end(login: bytes) -> float:
    """When the access token of ``login`` ends, as the token itself says."""
    try:
        claims = json_depth.loads(login, max_depth=_LOGIN_DEPTH)["tokens"]["access_token"].split(".")[1]
        end = json_depth.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)), max_depth=_LOGIN_DEPTH)["exp"]
        datetime.fromtimestamp(end, UTC)
        return float(end)
    except (AttributeError, IndexError, KeyError, OverflowError, OSError, RecursionError, TypeError, ValueError):
        raise CodexAccountRefused("codex_account_login_unreadable") from None


def _login(home: Path) -> bytes:
    from lu_machinery.dispatcher.write_boundary import _read_login

    if not os.path.lexists(home / "auth.json"):
        raise CodexAccountRefused("codex_account_not_logged_in")
    try:
        return _read_login(home)
    except ValueError:
        raise CodexAccountRefused("codex_account_login_unreadable") from None


def _is_renewal(before: bytes, after: bytes) -> bool:
    """Whether ``after`` is ``before`` with newer tokens: the same account and structure, and a later end."""
    from lu_machinery.dispatcher.write_boundary import _refresh_shaped

    if not _refresh_shaped(before, after):
        return False
    old, new = (json_depth.loads(login, max_depth=_LOGIN_DEPTH)["tokens"].get("account_id") for login in (before, after))
    try:
        return old == new and _login_end(after) > _login_end(before)
    except CodexAccountRefused:
        return False  # it names no end


@contextlib.contextmanager
def _renewal_directory(home: Path) -> Iterator[tuple[Path, int]]:
    """The private directory a renewal runs in and its lock: one renewal per account and server."""
    staging = home / _RENEWAL_DIR
    try:
        staging.mkdir(mode=0o700, exist_ok=True)
        descriptor = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise CodexAccountRefused("codex_account_renewal_failed") from None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise CodexAccountRefused("codex_account_renewal_busy") from None
        yield staging, descriptor
    finally:
        os.close(descriptor)


def _empty(staging: Path) -> None:
    """Remove what a renewal left, never the directory: it carries the lock. What stays is overwritten by the next."""
    with contextlib.suppress(OSError):
        for entry in list(staging.iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)


def _key_digest(login: bytes) -> str:
    """Names a login's renewal key without showing it. Everything else in the file can change while the key stays."""
    try:
        key = json_depth.loads(login, max_depth=_LOGIN_DEPTH)["tokens"]["refresh_token"]
    except (KeyError, TypeError, ValueError, RecursionError):
        raise CodexAccountRefused("codex_account_login_unreadable") from None
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def _attempt_record(digest: str, group: int) -> str:
    """The key that is sent, by its digest, the process group of the Codex that gets it, and a checksum of both."""
    record = f"{digest} {group}"
    return f"{record} {hashlib.sha256(record.encode()).hexdigest()}"


def _left_renewal(staging: Path, current: bytes) -> tuple[bool, bytes | None]:
    """Whether ``current``'s key was sent from here before, and the other login that this try left, if any.

    Refuses while the Codex of that try still runs: it outlives a killed owner and does not inherit the lock. Refuses
    also when a record is there and cannot be read, because the only valid login may lie beside it.
    """
    from lu_machinery.dispatcher.write_boundary import _read_login

    try:
        text = (staging / _ATTEMPT_FILE).read_text(encoding="ascii")
        digest, group, _ = text.split(" ")
        if text != _attempt_record(digest, int(group)):
            raise ValueError("damaged")
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError):
        raise CodexAccountRefused("codex_account_renewal_failed") from None
    try:
        os.killpg(int(group), 0)
    except (ProcessLookupError, PermissionError):
        pass  # it ended; another user may have its number now (one of our own only delays the next try)
    else:
        raise CodexAccountRefused("codex_account_renewal_busy")
    if digest != _key_digest(current):
        return False, None
    try:
        left = _read_login(staging)
    except ValueError as exc:
        reason = str(exc)
        if reason.startswith("unreadable_") and reason != "unreadable_FileNotFoundError":
            raise CodexAccountRefused("codex_account_renewal_failed") from None
        return True, None  # none, or one that Codex did not finish writing
    with contextlib.suppress(CodexAccountRefused):  # then it is not a login, and the caller refuses it
        if _key_digest(left) == digest:
            return True, None
    return True, left


def _renewal_problem(home: Path, version: list[int]) -> str | None:
    """What the last renewal of the login ``version`` left that needs a person: no new login after its key was sent, or
    an unfit one."""
    if not (home / _RENEWAL_DIR).is_dir():
        return None
    try:
        with _renewal_directory(home) as (staging, _):
            current = _login(home)
            sent, left = _left_renewal(staging, current)
            if not sent or _login_version(home) != version:
                return None
            if left is None:
                return "codex_account_renewal_unknown"
            return None if _is_renewal(current, left) else "codex_account_renewal_refused"
    except CodexAccountRefused:
        return None  # a renewal runs now, or the login itself is the problem


def renew_codex_login(label: object, environ: Mapping[str, str] | None = None) -> bool:
    """Renew ``label``'s login when it ends within ``RENEW_BEFORE_S``; whether a new login was saved.

    Codex renews a copy in ``_RENEWAL_DIR``. The result replaces ``auth.json`` by rename, and only when it is the same
    login with newer tokens and nobody changed ``auth.json`` meanwhile. Before the key is sent, ``_ATTEMPT_FILE`` names
    the login it belongs to and the Codex that gets it. So the next run saves what an interrupted one left for that
    login, and drops what was left for another. A key that was sent without a new login coming back may be spent, and a
    second use could end the login that still works: it is sent again only in the last day. The provider must have
    answered a check just before, so an outage does not put the key at risk.
    """
    from lu_machinery.dispatcher.write_boundary import _replace_below

    home = codex_account_home(label, environ).resolve()
    with _renewal_directory(home) as (staging, lock):
        current = _login(home)  # under the lock: a run that has just ended may have replaced it
        sent, renewed = _left_renewal(staging, current)
        if not sent:
            _empty(staging)  # nothing, or what was left for a login that is no longer in use
        try:
            if renewed is None:
                left = _login_end(current) - time.time()
                if left > RENEW_BEFORE_S:
                    return False
                if sent and left > _LAST_TRIES_S:
                    raise CodexAccountRefused("codex_account_renewal_unknown")
                # An ended login cannot be checked, and only its key can bring it back.
                if left > 0 and _provider_refusal(
                        _codex_answer(home, "account/rateLimits/read", {})) == "codex_account_login_unverified":
                    raise CodexAccountRefused("codex_account_login_unverified")
                _empty(staging)
                _replace_below(lock, "auth.json", current)

                def record(group: int) -> None:
                    try:
                        _replace_below(lock, _ATTEMPT_FILE, _attempt_record(_key_digest(current), group).encode())
                        os.fsync(lock)
                    except OSError:  # nothing is sent now, so nothing may say that it was
                        (staging / _ATTEMPT_FILE).unlink(missing_ok=True)
                        raise

                # Codex saves the renewal before it answers, and can still answer with an unrelated error.
                _codex_answer(staging, "account/read", {"refreshToken": True}, before_renewal=record)
                sent, renewed = _left_renewal(staging, current)
                if not sent:
                    raise CodexAccountRefused("codex_account_renewal_failed")
                if renewed is None:
                    raise CodexAccountRefused("codex_account_renewal_unknown")
            if not _is_renewal(current, renewed):
                raise CodexAccountRefused("codex_account_renewal_refused")
            with (staging / "auth.json").open("rb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                os.fsync(handle.fileno())
            parent = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                fcntl.flock(parent, fcntl.LOCK_EX)  # a check of the old login ends first
                if _login(home) != current:  # all else is done, so nothing slow lies between this and the rename
                    raise CodexAccountRefused("codex_account_login_changed")
                os.rename("auth.json", "auth.json", src_dir_fd=lock, dst_dir_fd=parent)
                os.fsync(parent)
                # The provider issued it just now, so it stays usable even if the next check gets no answer.
                _keep_answer(parent, _login_version(home), None, None, checked_at=0.0)
            finally:
                os.close(parent)
        except OSError:
            raise CodexAccountRefused("codex_account_renewal_failed") from None
        _empty(staging)
    return True


@dataclass(frozen=True)
class _LoginState:
    """One login file at one moment: everything here is about that file, whoever replaces it afterwards."""

    version: list[int]
    end: float | None  # as the login itself names it
    problems: dict[str, float | None]  # each code, the graver first, and since when if that is known
    accepted: bool | None = None  # the provider's last clear answer


def _login_state(home: Path, max_age_s: float) -> _LoginState:
    """The login in use and what is wrong with it, with an answer of the provider that is at most ``max_age_s`` old."""
    started, version = time.time(), [0, 0, 0]
    for _ in range(3):  # a login that is replaced meanwhile is looked at again
        try:
            version = _login_version(home)
        except CodexAccountRefused as exc:
            return _LoginState([0, 0, 0], None, {exc.code: None})
        try:
            end = _login_end(_login(home))
        except CodexAccountRefused as exc:
            state = _LoginState(version, None, {exc.code: None})
        else:
            if end <= time.time():
                state = _LoginState(version, end, {"codex_account_login_expired": None})
            else:
                answer, kept = _checked_answer(home, version, started - max_age_s)
                state = _LoginState(version, end, {
                    code: since if kept else None for code, since in _answer_problems(answer).items()}, answer["accepted"])
        with contextlib.suppress(CodexAccountRefused):
            if _login_version(home) == version:
                return state
    return _LoginState(version, None, {"codex_account_login_unverified": None})


def codex_login_end(label: object, environ: Mapping[str, str] | None = None, *,
                    max_age_s: float = LOGIN_PROOF_MAX_AGE_S) -> datetime:
    """When ``label``'s login ends, once the provider has accepted it; otherwise a typed refusal, which has the end too.

    The proof is Codex's own usage request with the login's access token: no model call and no renewal. Its outcome is
    kept beside the login for ``max_age_s`` and counts only for that exact login file, so a new sign-in is checked at
    once.
    """
    state = _login_state(codex_account_home(label, environ).resolve(), max_age_s)
    end = None if state.end is None else datetime.fromtimestamp(state.end, UTC)
    for code in state.problems:
        raise CodexAccountRefused(code, ends_at=end)
    return cast("datetime", end)


def require_usable_codex_login(label: object, environ: Mapping[str, str] | None = None) -> None:
    """Refuse unless work may be placed on ``label``'s login.

    A login that cannot be checked now stays usable when the provider accepted it at its last answer: an outage of the
    check says nothing about the login. An ended or rejected login, and one never yet accepted, refuses.
    """
    state = _login_state(codex_account_home(label, environ).resolve(), LOGIN_PROOF_MAX_AGE_S)
    for code in state.problems:
        if code != "codex_account_login_unverified" or not state.accepted:
            raise CodexAccountRefused(code)


def _provider_refusal(answer: dict[str, Any] | None) -> str | None:
    """``None`` when the provider accepted the login. An error text is only searched for the HTTP status, never kept.

    Codex writes ``<request> failed: <status>; content-type=...; body=...``, and a body can quote another status.
    """
    if answer is not None and isinstance(answer.get("result"), dict):
        return None
    error = answer.get("error") if answer is not None else None
    text = error.get("message") if isinstance(error, dict) else None
    rejected = isinstance(text, str) and re.match(r"[^;]* failed: 40[13] ", text.partition(";")[0])
    return "codex_account_login_rejected" if rejected else "codex_account_login_unverified"


def _login_version(home: Path) -> list[int]:
    """What identifies the login file as it is now, without its content."""
    try:
        info = (home / "auth.json").lstat()
    except OSError:
        raise CodexAccountRefused("codex_account_not_logged_in") from None
    return [info.st_ino, info.st_mtime_ns, info.st_size]


def _checked_answer(home: Path, version: list[int], not_before: float) -> tuple[dict[str, Any], bool]:
    """What the provider says about the login ``version``, asked after ``not_before``, and whether that is on disk.

    One check of a login runs at a time, under the lock of its home. So answers never overtake each other, and who had
    to wait takes the answer that came meanwhile.
    """
    lock = None
    try:
        try:
            lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:  # nobody can ask, which changes nothing about what the provider last said
            return {"accepted": None, "since": 0.0, **(_kept_proof(home, version) or {}), "silent_since": time.time()}, False
        last, now = _kept_proof(home, version), time.time()
        if last is not None and not_before < last["checked_at"] <= now:
            return last, True
        refusal = _provider_refusal(_codex_answer(home, "account/rateLimits/read", {}))
        return _keep_answer(lock, version, refusal, last, checked_at=now)
    finally:
        if lock is not None:
            os.close(lock)


def _keep_answer(lock: int, version: list[int], code: str | None, last: Mapping[str, Any] | None, *,
                 checked_at: float) -> tuple[dict[str, Any], bool]:
    """Join an answer to the ``last`` one under the home's ``lock``: what counts now, and whether it could be kept.

    What the provider last said (``accepted``, ``since``) and how long it has said nothing (``silent_since``) are two
    facts: a check without an answer changes only the second. A contradicting answer removes the old one before it is
    written, so a full disk cannot leave the old one in force.
    """
    from lu_machinery.dispatcher.write_boundary import _replace_below

    now, silent = time.time(), code == "codex_account_login_unverified"
    proof = {"login": version, "checked_at": checked_at, "accepted": None if silent else code is None, "since": now,
             "silent_since": now if silent else None}
    if last is not None and silent:
        proof.update(accepted=last["accepted"], since=last["since"], silent_since=last["silent_since"] or now)
    elif last is not None and proof["accepted"] == last["accepted"]:
        proof.update(since=last["since"])
    try:
        if last is not None and proof["accepted"] != last["accepted"]:
            os.unlink(_PROOF_FILE, dir_fd=lock)
        _replace_below(lock, _PROOF_FILE, json.dumps(proof).encode())
    except OSError:
        return proof, False
    return proof, True


def _answer_problems(answer: Mapping[str, Any]) -> dict[str, float]:
    """What is wrong according to an answer, the graver first, and since when."""
    problems = {}
    if answer["accepted"] is False:
        problems["codex_account_login_rejected"] = answer["since"]
    if answer["silent_since"] is not None:
        problems["codex_account_login_unverified"] = answer["silent_since"]
    return problems


def _kept_proof(home: Path, version: list[int]) -> dict[str, Any] | None:
    """The last proof of exactly this login file, or ``None``."""
    try:
        data = _read_private_json(home / _PROOF_FILE, limit=1024,  # not-a-parameter: five short fields
                                  code="claude_account_binding")  # one of the reader's codes; none leaves here
    except (ClaudeAccountRefused, RecursionError, ValueError):
        return None
    if (not isinstance(data, dict) or data.get("login") != version
            or not {"accepted", "silent_since"} <= set(data)
            or not all(isinstance(at, float) and math.isfinite(at) for at in (
                data.get("checked_at"), data.get("since"), 0.0 if data["silent_since"] is None else data["silent_since"]))
            or not (isinstance(data["accepted"], bool) or (data["accepted"] is None and data["silent_since"] is not None))):
        return None
    return data


def _alert(server: str, row: Mapping[str, Any]) -> bool:
    """One message per account, server, login and reason to the owner of health findings: the key makes it single."""
    from lu_machinery.config_layer import load_config_data

    name, code = {"sub": "Codex a", "b-sub": "Codex b"}.get(row["account"], "Every Codex login"), row["code"]
    ends = f" The login ends at {row['ends_at']}." if row["ends_at"] else ""
    body = (f"{name} on server {server}: the sign-in needs attention ({code}).{ends} Work goes there only while the "
            "login has not ended and the provider's last answer accepted it. "
            "See docs/runbooks/account-watch.md, section Codex sign-ins.\n")
    try:
        return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [sys.executable, "-I", "-m", "lu_machinery.fleet_comms", "channel", "publish", "cto", "-",
             "--sender", "codex-logins", "--source", "codex-logins",
             "--recipient", load_config_data("health_round.yaml")["default_owner"],
             "--idempotency-key", f"codex-login:{server}:{row['account']}:{row['version']}:{code}"],
            input=body, capture_output=True, text=True, timeout=_ALERT_TIMEOUT_S, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _login_report(label: str, *, renew: bool) -> list[dict[str, Any]]:
    """One account's state here: a row for each thing that is wrong and whether it is due for an alert, or one row
    without a code. ``ends_at`` is the end that the login itself names.

    A renewal that is a day late is reported even while the login works, whoever should have made it.
    """
    row: dict[str, Any] = {"account": label, "ends_at": None, "code": None, "alert": False, "version": 0}
    try:
        home = codex_account_home(label).resolve()
        if not home.is_dir() and _codex_program()[0] is None:
            raise CodexAccountRefused("codex_account_unbound")  # no Codex here, so no login is missing
    except CodexAccountRefused as exc:
        # A server that binds no account but its default one needs no binding file.
        code = "codex_account_unbound" if exc.code == "codex_account_binding_missing" else exc.code
        return [{**row, "code": code, "alert": code != "codex_account_unbound"}]
    problems: dict[str, float | None] = {}
    if renew:
        try:
            renew_codex_login(label)
        except CodexAccountRefused as exc:
            # Another run renews this login now and reports on it; the check below asks the provider again.
            if exc.code not in ("codex_account_renewal_busy", "codex_account_login_unverified"):
                problems[exc.code] = None
    state = _login_state(home, 0.0 if renew else LOGIN_PROOF_MAX_AGE_S)
    problems.update(state.problems)
    if not renew and (problem := _renewal_problem(home, state.version)) is not None:
        problems[problem] = None
    left = 0.0
    if state.end is not None:
        row["ends_at"], left = datetime.fromtimestamp(state.end, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), state.end - time.time()
    late = 0 < left < RENEW_BEFORE_S - _RENEWAL_ALERT_AFTER_S
    if late and not {"codex_account_renewal_unknown", "codex_account_renewal_refused"} & set(problems):
        problems["codex_account_renewal_failed"] = None
    row["version"] = state.version[1]
    rows = []
    for code, since in sorted(problems.items()):
        report = {**row, "code": code, "alert": code != "codex_account_renewal_failed" or late}
        if since is not None:  # one alert for each time it breaks, not one for each login
            report["version"] = int(since)
            if code == "codex_account_login_unverified":
                report["alert"] = time.time() - since >= _UNVERIFIED_ALERT_AFTER_S
        rows.append(report)
    return rows or [row]


def login_reports(*, renew: bool = False) -> list[dict[str, Any]]:
    """The state of this server's Codex subscription logins: labels, dates and codes, never a credential or a path."""
    return [row for label in CODEX_SUBSCRIPTION_ACCOUNTS for row in _login_report(label, renew=renew)]


def alert_broken_logins() -> None:
    """On main: raise one alert for each broken login here and on every placement server.

    Main asks, because a peer has no way to send a message outside a running task. The Monitor calls this, so an
    alert needs no timer on any server. A peer that gives no answer for a while is an alert of its own.
    """
    from lu_machinery.dispatcher import placement

    reports = {placement.MAIN: login_reports()}
    try:
        config = placement.PlacementConfiguration.load()
        servers = list(config.servers)
    except placement.PlacementError:
        servers = []  # no placement server is configured
    for server in servers:
        try:
            reports[server] = cast("SshHands", config.hands(server)).codex_logins(timeout=_ALERT_TIMEOUT_S)
            _broken_since.pop((server, None), None)
        except (placement.PlacementError, placement.HandsUnreachable, placement.HandsReplyLost, placement.HandsRefused):
            since = _broken_since.setdefault((server, None), time.time())
            reports[server] = [{"account": None, "ends_at": None, "code": "codex_account_server_silent",
                                "alert": time.time() - since >= _UNVERIFIED_ALERT_AFTER_S, "version": int(since)}]
    for server, rows in reports.items():
        for row in rows:
            account = (server, row["account"])
            if row["code"] != "codex_account_unbound":
                _seen.add(account)
            due = row["alert"] or (row["code"] == "codex_account_unbound" and account in _seen)  # its binding is gone
            if row["account"] is not None and (row["version"] or row["code"] is None):
                _broken_since.pop(account, None)  # its login file is there again
            elif due and not row["version"]:  # there is no file that could tell this time from the last one
                row["version"] = int(_broken_since.setdefault(account, time.time()))
            key = (*account, row["version"], row["code"])
            if due and key not in _alerted and _alert(server, row):
                _alerted.add(key)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.agent_runtime.codex_accounts",
        description="Renew this server's Codex subscription logins ahead of time and prove that the provider accepts them.",
        epilog="Example: renew. Output: one JSON object, never a credential. Side effects: may replace a login by its "
               "renewal. Exit codes: 0 every account here is proven; 1 at least one is not. "
               "Related: docs/runbooks/account-watch.md.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("renew", help="run from a timer every ten minutes, on every server that has a login")
    parser.parse_args(argv)
    rows = login_reports(renew=True)
    print(json.dumps({"accounts": rows}))
    return int(any(row["code"] not in (None, "codex_account_unbound") for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())

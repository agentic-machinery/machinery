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
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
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
_PROOF_FILE = ".login-proof.json"
# The provider or the login itself says that nobody can work with it; any other code means "not proven".
SIGNED_OUT_CODES = frozenset({
    "codex_account_not_logged_in", "codex_account_login_expired", "codex_account_login_rejected"})
_alerted: set[tuple[str, str | None, int, str]] = set()  # saves the process a message that Fleet Comms already has
_silent_since: dict[str, float] = {}  # placement servers that did not answer the last question for their logins


class CodexAccountRefused(ValueError):
    """Value-free refusal safe for task records and diagnostics."""

    def __init__(self, code: str):
        self.code = code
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


def _codex_answer(home: Path, method: str, params: dict[str, Any], *, renew: bool) -> dict[str, Any] | None:
    """The reply of Codex's own app server on ``home`` to one request, or ``None`` when it gave none in time.

    Only ``renew`` may reach the provider's renewal address. The reply of a refused request quotes the provider, so
    callers never pass its text on.
    """
    from lu_machinery.dispatcher import site_deps

    # The PATH of a service or an ssh command names neither the CLI's directory nor the Node its entry point needs.
    search = [os.environ.get("PATH") or os.defpath, str(Path.home() / ".local" / "bin")]
    if shutil.which("node") is None:
        for template in site_deps._configured_toolchain_templates():
            search += sorted(glob.glob(template.replace("{major}", "[0-9]*")), reverse=True)
    env = {name: os.environ[name] for name in ("LANG", "LC_ALL") if os.environ.get(name)}
    env.update(PATH=os.pathsep.join(search), HOME=str(Path.home()),
               CODEX_HOME=str(home), **({} if renew else NO_RENEWAL_ENV))
    codex = shutil.which("codex", path=env["PATH"])
    if codex is None:
        return None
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
    return old == new and _login_end(after) > _login_end(before)


@contextlib.contextmanager
def _renewal_directory(home: Path) -> Iterator[Path]:
    """The private directory a renewal runs in, locked: one renewal per account and server."""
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
        yield staging
    finally:
        os.close(descriptor)


def _empty(staging: Path) -> None:
    """Remove what a renewal left, never the directory: it carries the lock."""
    for entry in staging.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                entry.unlink()


def renew_codex_login(label: object, environ: Mapping[str, str] | None = None, *, now: float | None = None) -> bool:
    """Renew ``label``'s login when it ends within ``RENEW_BEFORE_S``; whether a new login was saved.

    Codex renews a copy in ``_RENEWAL_DIR``. The result replaces ``auth.json`` by rename, and only when it is the same
    login with newer tokens and nobody changed ``auth.json`` meanwhile. A renewal that an interrupted run left there
    is saved first: the provider has already ended the login it replaces. One that may not be saved stays there for a
    person, and is never overwritten while it is newer than the login in use.
    """
    from lu_machinery.dispatcher.write_boundary import _read_login, _replace_below

    home = codex_account_home(label, environ).resolve()
    with _renewal_directory(home) as staging:
        current = _login(home)  # under the lock: a run that has just ended may have replaced it
        renewed = None
        if os.path.lexists(staging / "auth.json"):
            with contextlib.suppress(ValueError):  # a login without an end is not a renewal
                left = _read_login(staging)
                renewed = left if _login_end(left) > _login_end(current) else None
        try:
            if renewed is None:
                if _login_end(current) - (time.time() if now is None else now) > RENEW_BEFORE_S:
                    return False
                parent = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    _replace_below(parent, "auth.json", current)
                finally:
                    os.close(parent)
                # Codex saves the renewal before it answers, and can still answer with an unrelated error.
                _codex_answer(staging, "account/read", {"refreshToken": True}, renew=True)
                renewed = _login(staging)
                if renewed == current:
                    _empty(staging)  # a copy left here would pass for a renewal later
                    raise CodexAccountRefused("codex_account_renewal_failed")
            if not _is_renewal(current, renewed):
                raise CodexAccountRefused("codex_account_renewal_refused")
            if _login(home) != current:
                raise CodexAccountRefused("codex_account_login_changed")
            parent = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                _replace_below(parent, "auth.json", renewed)
                os.fsync(parent)
            finally:
                os.close(parent)
            # The provider issued this login just now, so it stays usable even if the next check gets no answer.
            _keep_proof(home, {"login": _login_version(home), "checked_at": 0.0, "since": time.time(),
                               "code": "codex_account_login_unverified", "accepted": True})
        except OSError:
            raise CodexAccountRefused("codex_account_renewal_failed") from None
        _empty(staging)
    return True


def codex_login_end(label: object, environ: Mapping[str, str] | None = None, *,
                    max_age_s: float = LOGIN_PROOF_MAX_AGE_S) -> datetime:
    """When ``label``'s login ends, once the provider has accepted it; otherwise a typed refusal.

    The proof is Codex's own usage request with the login's access token: no model call and no renewal. Its outcome is
    kept beside the login for ``max_age_s`` and counts only for that exact login file, so a new sign-in is checked at
    once.
    """
    home = codex_account_home(label, environ).resolve()
    login = _login(home)
    end = _login_end(login)
    if end <= time.time():
        raise CodexAccountRefused("codex_account_login_expired")
    version = _login_version(home)
    kept = _kept_proof(home, version)
    if kept is None or not 0 <= time.time() - kept["checked_at"] < max_age_s:
        code = _provider_refusal(_codex_answer(home, "account/rateLimits/read", {}, renew=False))
        now = time.time()
        since = kept["since"] if kept is not None and kept["code"] == code else now
        # No answer changes nothing: ``accepted`` stays what the provider last said about this login.
        accepted = kept is not None and kept["accepted"] if code == "codex_account_login_unverified" else code is None
        kept = {"login": version, "checked_at": now, "since": since, "code": code, "accepted": accepted}
        with contextlib.suppress(OSError):
            _keep_proof(home, kept)
    if kept["code"] is not None:
        raise CodexAccountRefused(kept["code"])
    return datetime.fromtimestamp(end, UTC)


def require_usable_codex_login(label: object, environ: Mapping[str, str] | None = None) -> None:
    """Refuse unless work may be placed on ``label``'s login.

    A login that cannot be checked now stays usable when the provider accepted it at its last answer: an outage of the
    check says nothing about the login. An ended or rejected login, and one never yet accepted, refuses.
    """
    try:
        codex_login_end(label, environ)
    except CodexAccountRefused as exc:
        home = codex_account_home(label, environ).resolve()
        kept = _kept_proof(home, _login_version(home)) if exc.code == "codex_account_login_unverified" else None
        if kept is None or not kept["accepted"]:
            raise


def _provider_refusal(answer: dict[str, Any] | None) -> str | None:
    """``None`` when the provider accepted the login; its text is only searched for the HTTP status, never kept."""
    if answer is not None and isinstance(answer.get("result"), dict):
        return None
    error = answer.get("error") if answer is not None else None
    text = error.get("message") if isinstance(error, dict) else None
    rejected = isinstance(text, str) and re.search(r"failed: 40[13] ", text)
    return "codex_account_login_rejected" if rejected else "codex_account_login_unverified"


def _login_version(home: Path) -> list[int]:
    """What identifies the login file as it is now, without its content."""
    try:
        info = (home / "auth.json").lstat()
    except OSError:
        raise CodexAccountRefused("codex_account_not_logged_in") from None
    return [info.st_ino, info.st_mtime_ns, info.st_size]


def _keep_proof(home: Path, proof: dict[str, Any]) -> None:
    from lu_machinery.dispatcher.write_boundary import _replace_below

    parent = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _replace_below(parent, _PROOF_FILE, json.dumps(proof).encode())
    finally:
        os.close(parent)


def _kept_proof(home: Path, version: list[int]) -> dict[str, Any] | None:
    """The last proof of exactly this login file, or ``None``."""
    try:
        data = _read_private_json(home / _PROOF_FILE, limit=1024,  # not-a-parameter: five short fields
                                  code="claude_account_proof")
    except ClaudeAccountRefused:
        return None
    if (not isinstance(data, dict) or data.get("login") != version
            or not all(isinstance(data.get(name), float) for name in ("checked_at", "since"))
            or not isinstance(data.get("accepted"), bool)
            or data.get("code") not in (None, "codex_account_login_rejected", "codex_account_login_unverified")):
        return None
    return data


def _alert(server: str, row: Mapping[str, Any]) -> bool:
    """One message per account, server, login and reason to the owner of health findings: the key makes it single."""
    from lu_machinery.config_layer import load_config_data

    name, code = {"sub": "Codex a", "b-sub": "Codex b"}.get(row["account"], "Every Codex login"), row["code"]
    body = (f"{name} on server {server}: the sign-in needs attention ({code}). Work goes there only while the "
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


def _login_report(label: str, *, renew: bool) -> dict[str, Any]:
    """One account's state here: its end once proven, else the reason, and whether that reason is due for an alert.

    A renewal that is a day late is reported even while the login works, whoever should have made it.
    """
    row: dict[str, Any] = {"account": label, "ends_at": None, "code": None, "alert": False, "version": 0}
    try:
        home = codex_account_home(label).resolve()
        if not home.is_dir():
            raise CodexAccountRefused("codex_account_unbound")  # this server does not have the account
    except CodexAccountRefused as exc:
        return {**row, "code": exc.code, "alert": exc.code != "codex_account_unbound"}
    codes = []
    if renew:
        try:
            renew_codex_login(label)
        except CodexAccountRefused as exc:
            if exc.code != "codex_account_renewal_busy":
                codes.append(exc.code)
    left = 0.0
    try:
        end = codex_login_end(label, max_age_s=0.0 if renew else LOGIN_PROOF_MAX_AGE_S)
        row["ends_at"], left = end.strftime("%Y-%m-%dT%H:%M:%SZ"), end.timestamp() - time.time()
        if left < RENEW_BEFORE_S - _RENEWAL_ALERT_AFTER_S:
            codes.append("codex_account_renewal_failed")
    except CodexAccountRefused as exc:
        codes.insert(0, exc.code)
    if not codes:
        return row
    row.update(code=codes[0], alert=True)
    with contextlib.suppress(CodexAccountRefused):  # without a login file there is no version
        found = _login_version(home)
        row["version"] = found[1]
        kept = _kept_proof(home, found)
        if row["code"] == "codex_account_login_unverified" and kept is not None:
            row["alert"] = time.time() - kept["since"] >= _UNVERIFIED_ALERT_AFTER_S
        elif row["code"] == "codex_account_renewal_failed":
            row["alert"] = left < RENEW_BEFORE_S - _RENEWAL_ALERT_AFTER_S
    return row


def login_reports(*, renew: bool = False) -> list[dict[str, Any]]:
    """The state of this server's Codex subscription logins: labels, dates and codes, never a credential or a path."""
    return [_login_report(label, renew=renew) for label in CODEX_SUBSCRIPTION_ACCOUNTS]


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
            _silent_since.pop(server, None)
        except (placement.PlacementError, placement.HandsUnreachable, placement.HandsReplyLost, placement.HandsRefused):
            since = _silent_since.setdefault(server, time.time())
            reports[server] = [{"account": None, "ends_at": None, "code": "codex_account_server_silent",
                                "alert": time.time() - since >= _UNVERIFIED_ALERT_AFTER_S, "version": int(since)}]
    for server, rows in reports.items():
        for row in rows:
            key = (server, row["account"], row["version"], row["code"])
            if row["alert"] and key not in _alerted and _alert(server, row):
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

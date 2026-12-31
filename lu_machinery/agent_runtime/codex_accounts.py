"""Labelled Codex and Claude homes, the proof that their sign-ins work, and the one owner that renews them.

Bindings contain locations and budget, never credentials. ``python -m lu_machinery.agent_runtime.codex_accounts renew``
is the only process that renews a login: a Codex renewal key works once, so a renewal in a disposable copy, in a sandbox
that cannot save, or in a killed run signs the account out. Dispatched workers get ``NO_RENEWAL_ENV``. No function here
prints, logs or raises any part of a login.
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
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from lu_machinery.agent_runtime import attempt_boundary as claude
from lu_machinery.agent_runtime.attempt_boundary import (
    ClaudeAccountRefused,
    _read_private_bytes,
    _read_private_json,
)
from lu_machinery.common import json_depth, user_config
from lu_machinery.config_layer.agent_defaults import load_agent_defaults
from lu_machinery.config_layer.loader import load_packaged_config

DEFAULT_CODEX_ACCOUNT = "sub"  # not-a-parameter: stored identity of the user's own home
# Compatibility snapshots for readers with fixed pool keys. Selection reads the live configuration.
_PACKAGED = load_packaged_config("agent_defaults.yaml").data["accounts"]["codex"]
CODEX_BOUND_ACCOUNTS = tuple(_PACKAGED["bound_accounts"])
CODEX_ACCOUNT_LABELS = (DEFAULT_CODEX_ACCOUNT, *CODEX_BOUND_ACCOUNTS)
CODEX_SUBSCRIPTION_ACCOUNTS = tuple(_PACKAGED["subscription_accounts"])
CODEX_ACCOUNT_ALIASES = dict(_PACKAGED["aliases"])
_LOGIN_STATUS_TIMEOUT_S = 30
_AUTH_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
# The address Codex sends a renewal to. This one is no web address: Codex refuses it before it opens a connection, so
# neither the provider nor an HTTP proxy ever gets the login's single-use renewal key. A run that holds this setting
# keeps using the access token it has.
NO_RENEWAL_ENV = {"CODEX_REFRESH_TOKEN_URL_OVERRIDE": "disabled:no-renewal"}
# An access token lives ten days, and Codex itself renews only in its last minutes. Seven days leave time to repair a
# failed renewal, and the sign-in page calls a login with less than seven days left "expiring soon".
RENEW_BEFORE_S = 7 * 86400.0  # not-a-parameter: follows the token's ten days and the page's "expiring soon"
_RENEWAL_LATE_S = 86400.0  # not-a-parameter: one of the seven days in which a renewal is tried
# A key whose renewal has an unknown outcome is sent again only when this little of the login is left to lose.
_LAST_TRIES_S = 86400.0  # not-a-parameter: one of the login's ten days
_RENEWAL_TIMEOUT_S = 120.0  # not-a-parameter: a renewal that is cut off can lose the login, so far longer than needed
LOGIN_PROOF_MAX_AGE_S = 300.0  # not-a-parameter: half the ten minutes between two rounds of the Monitor
_PROOF_TIMEOUT_S = 15.0  # not-a-parameter: the check takes about one second
_LOGIN_DEPTH = 64  # not-a-parameter: far above the three levels of a login or of an answer
_PROOF_FILE = ".login-proof.json"
_CHECK_DIR = ".login-check-"  # begins the name of a check's own Codex home
_RENEWAL_DIR = ".login-renewal-"  # begins the name of a renewal's own Codex home
_ATTEMPT_FILE = ".login-renewal.json"  # the last key that was sent, and where its renewal is
# The provider or the login itself says that nobody can work with it; any other code means "not proven".
SIGNED_OUT_CODES = frozenset({
    "codex_account_not_logged_in", "codex_account_login_expired", "codex_account_login_rejected"})
# What only a new sign-in repairs.
SIGN_IN_CODES = SIGNED_OUT_CODES | {"codex_account_renewal_unknown", "codex_account_renewal_refused"}
NOT_HERE_CODES = frozenset({"codex_account_unbound", "codex_account_binding_missing"})  # this server has no such account
_TRY_AGAIN_CODES = frozenset({"codex_account_login_unverified", "codex_account_login_changed", "codex_account_renewal_busy"})


class CodexAccountRefused(ValueError):
    """Value-free refusal safe for task records and diagnostics."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(f"CODEX_ACCOUNT_REFUSED: {code}")


@dataclass(frozen=True)
class CodexAccountBinding:
    codex_home: Path = field(repr=False)
    budget_usd: Decimal


def _accounts(environ: Mapping[str, str] | None) -> dict[str, Any]:
    row: dict[str, Any] = load_agent_defaults(env=environ)["accounts"]["codex"]
    return row


def resolve_codex_account_label(raw: object, environ: Mapping[str, str] | None = None) -> str:
    if raw is None:
        return DEFAULT_CODEX_ACCOUNT
    if isinstance(raw, str):
        row = _accounts(environ)
        label = row["aliases"].get(raw, raw)
        if label == DEFAULT_CODEX_ACCOUNT or label in row["bound_accounts"]:
            return str(label)
    raise CodexAccountRefused("codex_account_unknown")


def resolve_dispatch_codex_account(
    explicit: object = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """A codex dispatch's label and source: explicit flag, runtime config override, else built-in default."""
    if explicit is not None:
        return resolve_codex_account_label(explicit, environ), "explicit"
    from lu_machinery.config_layer.agent_defaults import default_account_setting

    cfg_label, overridden = default_account_setting("codex", env=environ)
    resolved = resolve_codex_account_label(cfg_label, environ)
    if resolved not in _accounts(environ)["subscription_accounts"]:
        raise CodexAccountRefused("codex_account_default_not_subscription")
    return resolved, ("config-override" if overridden else "builtin")


def _load_bindings(environ: Mapping[str, str] | None) -> dict[str, CodexAccountBinding]:
    """Read private codex_accounts.json, with the same file protections as Claude bindings.

    Format: {"schema_version": 1, "accounts": {"<label>":
    {"codex_home": "<absolute private directory>", "budget_usd": 200}, ...}}, with one entry
    per configured bound route label; a route without one refuses as unbound.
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
                or not set(data["accounts"]) <= set(_accounts(environ)["bound_accounts"])):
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
    binding = _load_bindings(environ).get(resolve_codex_account_label(label, environ))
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
    label = resolve_codex_account_label(label, environ)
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
    All bound routes except the original API route must report a login there.
    """
    label = resolve_codex_account_label(label, environ)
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
    if label != "api":  # The original API binding predates the login probe.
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

    Codex reads the settings in ``home``, so that is never the account's own (see ``_ask_provider``).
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


def _copy_login(own: Path, login: bytes) -> None:
    with os.fdopen(os.open(own / "auth.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as copy:
        copy.write(login)


def _ask_provider(home: Path, login: bytes) -> str | None:
    """What the provider says about exactly ``login``: a refusal code, or ``None`` when it accepts it.

    Codex runs on a new private home that holds a copy of the login and nothing else. So a sign-in during the check
    cannot change what is asked about, no setting of the account's home can send the login to another address, and what
    Codex writes down, which can name the account, goes with that home. A killed check leaves its own behind: nothing is
    removed that this check did not make, because a name proves no owner.
    """
    try:
        with tempfile.TemporaryDirectory(prefix=_CHECK_DIR, dir=home, ignore_cleanup_errors=True) as own:
            _copy_login(Path(own), login)
            return _provider_refusal(_codex_answer(Path(own), "account/rateLimits/read", {}))
    except OSError:
        return _provider_refusal(None)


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
    from lu_machinery.dispatcher.write_boundary import _MAX_LOGIN_BYTES

    try:
        login = _read_private_bytes(home / "auth.json", limit=_MAX_LOGIN_BYTES, code="claude_account_binding")
    except ClaudeAccountRefused:  # also when anybody else may read or change it
        raise CodexAccountRefused("codex_account_login_unreadable") from None
    if login is None:
        raise CodexAccountRefused("codex_account_not_logged_in")
    return login


def _login_state(home: Path) -> tuple[float | None, dict[str, float | None]]:
    """When the login in use ends, as it names that itself, and what is wrong with it, the graver first, since when.

    All of it is about one login file: a login that is replaced meanwhile is looked at again.
    """
    started, version = time.time(), _login_version(home)
    for _ in range(3):
        end: float | None = None
        problems: dict[str, float | None] = {"codex_account_login_unverified": None}
        try:
            login = _login(home)
            end = _login_end(login)
            answer = _checked_answer(home, version, started - LOGIN_PROOF_MAX_AGE_S) if end > time.time() else None
            if end <= time.time():  # also when it ended while the provider was asked
                raise CodexAccountRefused("codex_account_login_expired")
            if answer is not None:
                problems = _answer_problems(answer)
                if answer["accepted"] is not False:  # else a new sign-in replaces login and renewal
                    problems |= _renewal_problems(home, login, end)
        except CodexAccountRefused as exc:
            problems = {exc.code: end or _changed_at(home / "auth.json")}
        found = _login_version(home)
        if found == version:
            return end, problems
        version = found
    return None, {"codex_account_login_unverified": None}


def require_usable_codex_login(label: object, environ: Mapping[str, str] | None = None) -> None:
    """Refuse unless work may be placed on ``label``'s login: it has not ended, and the provider accepted it when it last
    answered.

    A placement waits for this, so it reads what the last check kept and asks nobody. An outage of the check says nothing
    about a login, but one that the provider never accepted is not offered.
    """
    home = codex_account_home(label, environ).resolve()
    if _login_end(_login(home)) <= time.time():
        raise CodexAccountRefused("codex_account_login_expired")
    answer = _kept_proof(home, _login_version(home))  # read after the login, so it is about that one or a newer one
    if answer is None or not answer["accepted"]:
        raise CodexAccountRefused("codex_account_login_unverified" if answer is None or answer["accepted"] is None
                                  else "codex_account_login_rejected")


def _changed_at(path: Path) -> float | None:
    """When ``path`` or its rights last changed, or ``None`` when that cannot be told."""
    try:
        return path.lstat().st_ctime
    except OSError:
        return None


def _provider_refusal(answer: dict[str, Any] | None) -> str | None:
    """``None`` when the provider accepted the login. An error text is only searched for the HTTP status, never kept.

    Codex writes ``<request> failed: <status>; content-type=...; body=...``, and a body can quote another status.
    """
    if answer is not None and isinstance(answer.get("result"), dict):
        return None
    error = answer.get("error") if answer is not None else None
    text = error.get("message") if isinstance(error, dict) else None
    rejected = isinstance(text, str) and re.match(r"[^;]* failed: 40[13] ", text)
    return "codex_account_login_rejected" if rejected else "codex_account_login_unverified"


def _login_version(home: Path) -> list[int]:
    """What identifies the login file as it is now, without its content; zeros when there is none."""
    try:
        info = (home / "auth.json").lstat()
    except OSError:
        return [0, 0, 0]
    return [info.st_ino, info.st_mtime_ns, info.st_size]


@contextlib.contextmanager
def _login_lock(home: Path) -> Iterator[int]:
    """The home's own lock and descriptor: one check or renewal of a login runs at a time."""
    lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock
    finally:
        os.close(lock)


def _checked_answer(home: Path, version: list[int], not_before: float) -> dict[str, Any] | None:
    """``_locked_answer``, once it is this check's turn."""
    try:
        with _login_lock(home) as lock:
            return _locked_answer(lock, home, version, not_before)
    except OSError:  # nobody can ask, which changes nothing about what the provider last said
        return {"accepted": None, "since": 0.0, **(_kept_proof(home, version) or {}), "silent_since": time.time(), "kept": False}


def _locked_answer(lock: int, home: Path, version: list[int], not_before: float) -> dict[str, Any] | None:
    """What the provider says about the login ``version``, asked after ``not_before``.

    Under the home's ``lock`` answers never overtake each other, and who had to wait takes the answer that came
    meanwhile. ``None`` when another login is in use by then: nothing is asked or written, because the kept answer is
    about that one.
    """
    login = _login(home)
    if _login_version(home) != version:  # so ``login`` is the content of ``version``
        return None
    last, now = _kept_proof(home, version), time.time()
    if last is not None and not_before < last["checked_at"] <= now:
        return last
    return _keep_answer(lock, version, _ask_provider(home, login), last, checked_at=now)


def _keep_answer(lock: int, version: list[int], code: str | None, last: Mapping[str, Any] | None, *,
                 checked_at: float) -> dict[str, Any]:
    """Join an answer to the ``last`` one under the home's ``lock``: what counts now, also when it cannot be kept.

    What the provider last said (``accepted``, ``since``) and how long it has said nothing (``silent_since``) are two
    facts: a check without an answer changes only the second. A contradicting answer removes the old one before it is
    written, so a full disk cannot leave the old one in force. A check that is killed before this counts as no answer
    too, even if a rejection had just come: nothing can tell, and taking a good login out in an outage does more harm.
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
        # Without a kept acceptance no work goes to this login, so it must not look healthy either.
        unproven = proof["accepted"] and not (last is not None and last["accepted"])
        return {**proof, "silent_since": now if unproven else proof["silent_since"], "kept": False}
    return proof


def _answer_problems(answer: Mapping[str, Any]) -> dict[str, float | None]:
    """What is wrong according to an answer, the graver first, and since when. An answer that could not be kept has no
    such time: the next one would name another."""
    kept, problems = answer.get("kept", True), {}
    if answer["accepted"] is False:
        problems["codex_account_login_rejected"] = answer["since"] if kept else None
    if answer["silent_since"] is not None:
        problems["codex_account_login_unverified"] = answer["silent_since"] if kept else None
    return problems


def _renewal_problems(home: Path, login: bytes, end: float) -> dict[str, float | None]:
    """What is wrong with the renewal of ``login``, as its record and its end show it, and since when. It still works.

    A renewal is tried again and again, and each try writes a new record. So its outcome counts from when the renewal was
    due, which stays the same as long as the login does. Only a damaged record, which stops the tries, has its own time.
    No lock is needed: a renewal that is saved meanwhile replaces the login, and ``_login_state`` looks again.
    """
    left, due = end - time.time(), end - RENEW_BEFORE_S
    if left > RENEW_BEFORE_S:
        return {}
    try:
        last = _last_attempt(home)
        if last is not None and last["key"] == _key_digest(login):
            renewed = _left_login(home, last)
            if renewed is None:
                return {"codex_account_renewal_unknown": due}
            if not _is_renewal(login, renewed):
                return {"codex_account_renewal_refused": due}
    except CodexAccountRefused as exc:
        if exc.code != "codex_account_renewal_busy":
            return {exc.code: _changed_at(home / _ATTEMPT_FILE)}
    return {"codex_account_renewal_late": due + _RENEWAL_LATE_S} if time.time() > due + _RENEWAL_LATE_S else {}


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


def login_report(label: str) -> list[dict[str, Any]]:
    """One account's login on this server, never a credential or a path: a row for each thing that is wrong, the graver
    first, or one row without a code. ``ends_at`` is the end that the login itself names. ``since`` tells one incident of a
    problem from the next; it is ``None`` when nothing on this server can tell that.

    The proof is Codex's own usage request with the login's access token: no model call and no renewal. Its outcome is
    kept beside the login for ``LOGIN_PROOF_MAX_AGE_S`` and counts only for that exact login file, so a new sign-in is
    checked at once.
    """
    end = None
    try:
        home = codex_account_home(label).resolve()
        if not home.is_dir() and _codex_program()[0] is None:
            raise CodexAccountRefused("codex_account_unbound")  # no Codex here, so no login is missing
        end, problems = _login_state(home)
    except CodexAccountRefused as exc:
        problems = {exc.code: None}
    ends_at = None if end is None else datetime.fromtimestamp(end, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    found: list[tuple[str | None, float | None]] = [*problems.items()] or [(None, None)]
    return [{"account": label, "ends_at": ends_at, "code": code, "since": None if since is None else int(since)}
            for code, since in found]


def _key_digest(login: bytes) -> str:
    """Names a login's renewal key without showing it. Everything else in the file can change while the key stays."""
    try:
        key = json_depth.loads(login, max_depth=_LOGIN_DEPTH)["tokens"]["refresh_token"]
    except (KeyError, TypeError, ValueError, RecursionError):
        raise CodexAccountRefused("codex_account_login_unreadable") from None
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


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


def _attempt(key: str, group: int, directory: str) -> dict[str, Any]:
    """Journal a key digest, owner (Codex process group or Claude lock holder) and private recovery folder."""
    return {"key": key, "group": group, "directory": directory,
            "sum": hashlib.sha256(f"{key} {group} {directory}".encode()).hexdigest()}


def _record_attempt(lock: int, attempt: dict[str, Any]) -> None:
    from lu_machinery.dispatcher.write_boundary import _replace_below

    _replace_below(lock, _ATTEMPT_FILE, json.dumps(attempt).encode())
    os.fsync(lock)


def _last_attempt(home: Path) -> dict[str, Any] | None:
    """The record of the last key that was sent. Refuses one that cannot be read or was damaged: the only valid login may
    lie in the directory it names."""
    try:
        data = _read_private_json(home / _ATTEMPT_FILE, limit=1024,  # not-a-parameter: four short fields
                                  code="claude_account_binding")  # one of the reader's codes; none leaves here
        if data is None:
            return None
        if (data == _attempt(data["key"], data["group"], data["directory"]) and type(data["group"]) is int
                and data["group"] > 1 and re.fullmatch(re.escape(_RENEWAL_DIR) + r"\w+", data["directory"])):
            return cast("dict[str, Any]", data)
    except (ClaudeAccountRefused, KeyError, TypeError, ValueError, RecursionError):
        pass
    raise CodexAccountRefused("codex_account_renewal_failed")


def _left_login(home: Path, attempt: Mapping[str, Any]) -> bytes | None:
    """The new login that Codex saved for ``attempt``, if there is one.

    Refuses while that Codex still runs: it outlives a killed owner and does not inherit the lock. Refuses also when a
    login is there and cannot be read.
    """
    from lu_machinery.dispatcher.write_boundary import _read_login

    if not os.path.lexists(home / attempt["directory"]):
        return None  # that Codex could not save anything any more
    try:
        os.killpg(attempt["group"], 0)
    except (ProcessLookupError, PermissionError):
        pass  # it ended; another user may have its number now (one of our own only delays the next try)
    else:
        raise CodexAccountRefused("codex_account_renewal_busy")
    try:
        left = _read_login(home / attempt["directory"])
    except ValueError as exc:
        reason = str(exc)
        if reason.startswith("unreadable_") and reason != "unreadable_FileNotFoundError":
            raise CodexAccountRefused("codex_account_renewal_failed") from None
        return None  # none, or one that Codex did not finish writing
    with contextlib.suppress(CodexAccountRefused):  # then it is not a login, and ``_save_renewal`` refuses it
        if _key_digest(left) == attempt["key"]:
            return None
    return left


def _save_renewal(lock: int, home: Path, directory: Path, current: bytes, renewed: bytes) -> None:
    """Put the login ``renewed`` from ``directory`` in the place of ``current``, unless somebody signed in meanwhile."""
    if not _is_renewal(current, renewed):
        raise CodexAccountRefused("codex_account_renewal_refused")
    source = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        with (directory / "auth.json").open("rb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        version = _login_version(directory)  # a rename keeps it, whoever signs in right after
        if _login(home) != current:  # all else is done, so nothing slow lies between this and the rename
            raise CodexAccountRefused("codex_account_login_changed")
        os.rename("auth.json", "auth.json", src_dir_fd=source, dst_dir_fd=lock)
        os.fsync(lock)
    finally:
        os.close(source)
    # The provider issued it just now, so it counts as accepted even if the next check gets no answer.
    _keep_answer(lock, version, None, None, checked_at=0.0)
    shutil.rmtree(directory, ignore_errors=True)


def renew_codex_login(label: object, environ: Mapping[str, str] | None = None) -> bool:
    """Renew ``label``'s login when it ends within ``RENEW_BEFORE_S``; whether a new login was saved.

    Codex renews a copy in a new private directory, and the result replaces ``auth.json`` by rename. Before the key is
    sent, ``_ATTEMPT_FILE`` names the key, that directory and the Codex that gets it, so the next run saves what a killed
    one left. A key that was sent without a new login coming back may be spent, and a second use could end the login that
    still works: it is sent again only in the last day. The provider must have answered a check just before, so an outage
    does not put the key at risk.
    """
    home = codex_account_home(label, environ).resolve()
    try:
        with _login_lock(home) as lock:
            return _renew_locked(lock, home)
    except OSError:
        raise CodexAccountRefused("codex_account_renewal_failed") from None


def _renew_locked(lock: int, home: Path) -> bool:
    version, current = _login_version(home), _login(home)
    left = _login_end(current) - time.time()
    if left > RENEW_BEFORE_S:
        return False
    key, last = _key_digest(current), _last_attempt(home)
    sent = last is not None and last["key"] == key
    if last is not None and sent and (renewed := _left_login(home, last)) is not None:
        _save_renewal(lock, home, home / last["directory"], current, renewed)
        return True
    if sent and left > _LAST_TRIES_S:
        raise CodexAccountRefused("codex_account_renewal_unknown")
    if left > 0:  # an ended login cannot be checked, and only its key can bring it back
        answer = _locked_answer(lock, home, version, time.time())
        if answer is None:
            raise CodexAccountRefused("codex_account_login_changed")
        if answer["silent_since"] is not None:
            raise CodexAccountRefused("codex_account_login_unverified")
    if last is not None:  # its record is replaced now, and nothing in there is wanted any more
        shutil.rmtree(home / last["directory"], ignore_errors=True)
    own, attempt = Path(tempfile.mkdtemp(prefix=_RENEWAL_DIR, dir=home)), None

    def record(group: int) -> None:
        nonlocal attempt
        attempt = _attempt(key, group, own.name)
        try:
            _record_attempt(lock, attempt)
        except OSError:  # nothing is sent now, so nothing may say that it was
            attempt = None
            (home / _ATTEMPT_FILE).unlink(missing_ok=True)
            raise

    try:
        _copy_login(own, current)
        # Codex saves the renewal before it answers, and can still answer with an unrelated error.
        _codex_answer(own, "account/read", {"refreshToken": True}, before_renewal=record)
    finally:
        if attempt is None:  # otherwise the only valid login may lie there, whatever happened
            shutil.rmtree(own, ignore_errors=True)
    if attempt is None:
        raise CodexAccountRefused("codex_account_renewal_failed")
    renewed = _left_login(home, attempt)
    if renewed is None:
        shutil.rmtree(own, ignore_errors=True)
        raise CodexAccountRefused("codex_account_renewal_unknown")
    _save_renewal(lock, home, own, current, renewed)
    return True


def _renewal_round(label: str) -> tuple[dict[str, Any], bool]:
    """Renew ``label``'s login if it is due: what is known about it afterwards, and whether the renewal had a fault that
    ``login_report`` does not name. What that names, main's Monitor finds and tells within minutes.
    """
    renewed, problem = False, None
    try:
        renewed = renew_codex_login(label)
    except CodexAccountRefused as exc:
        problem = exc.code
    report = login_report(label)
    named = {None, *_TRY_AGAIN_CODES, *(row["code"] for row in report)}
    return {**report[0], "renewed": renewed, "renewal": problem}, problem not in named


# Active tasks read the new access record without needing admission again.
_CLAUDE_RENEW_BEFORE_S = 3600  # not-a-parameter: six ten-minute ticks, including three for late renewal
_CLAUDE_FILE = ".credentials.json"


def _access_name(owner: str) -> str:
    from lu_machinery.agent_runtime.env_sanitize import claude_credential_fingerprint

    if not isinstance(owner, str) or not claude._CLAUDE_ACCOUNT_UUID_RE.fullmatch(owner):
        raise ClaudeAccountRefused("claude_account_unverified")
    # A new owner of the same label must never update a previous owner's running tasks.
    return ".worker-access-" + claude_credential_fingerprint(owner)


@contextlib.contextmanager
def _access_directory(lock: int, owner: str, *, create: bool = True) -> Iterator[int]:
    """Only this directory, mounted read-only, may be shared with a confined reader."""
    name = _access_name(owner)
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, stat.S_IRWXU, dir_fd=lock)
    directory = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=lock)
    try:
        info = os.fstat(directory)
        if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != stat.S_IRWXU
                or set(os.listdir(directory)) - {_CLAUDE_FILE}):
            raise ClaudeAccountRefused("claude_account_config_dir_not_private")
        yield directory
    finally:
        os.close(directory)


def _access_bytes(record: dict) -> bytes:
    from lu_machinery.agent_runtime.env_sanitize import claude_access_record

    return json.dumps({"claudeAiOauth": claude_access_record(record)}, allow_nan=False).encode()


def _publish_access(lock: int, directory: int, data: bytes) -> None:
    """Stage outside the mounted directory. A crash must never expose an extra file."""
    from lu_machinery.dispatcher.write_boundary import _replace_below

    name = f".access-ready-{os.urandom(16).hex()}"
    _replace_below(lock, name, data)
    try:
        os.replace(name, _CLAUDE_FILE, src_dir_fd=lock, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=lock)


def claude_worker_access(home: Path, lock: int, owner: str, record: dict) -> Path:
    """Seed or repair the shared access-only view under the same lock as renewal."""
    with _access_directory(lock, owner) as directory:
        _publish_access(lock, directory, _access_bytes(record))
    return home / _access_name(owner)


def checked_claude_access(login: Path, home: Path) -> Path:
    """Only mount a private directory containing exactly the selected access-only record."""
    with _login_lock(login) as lock:
        config = home if login == home / ".claude" else login
        owner = claude._claude_config_account_uuid(config / ".claude.json")
        selected = claude._claude_oauth_record(Path(_CLAUDE_FILE), dir_fd=lock)
        if not owner or not selected:
            raise ClaudeAccountRefused("claude_account_credentials_missing")
        with _access_directory(lock, owner, create=False) as directory:
            projected = claude._read_private_bytes(
                Path(_CLAUDE_FILE), dir_fd=directory, limit=claude._CLAUDE_PRIVATE_RECORD_MAX_BYTES,
                code="claude_account_credentials",
            )
            path = login / _access_name(owner)
            if (not os.path.samestat(path.stat(follow_symlinks=False), os.fstat(directory))
                    or projected != _access_bytes(selected[1])):
                raise ClaudeAccountRefused("claude_account_settings_changed")
            return path


@contextlib.contextmanager
def _renewing_access(lock: int, owner: str) -> Iterator[Callable[[dict], None]]:
    """A CLI retry can arrive after revocation but before the replacement is verified.

    Publish a leased, empty inode before the exchange. Opens wait in the kernel.
    On success, atomic rename serves new opens, and the leased inode serves those
    already waiting. Failure or process death releases waiters without a credential.
    """
    with _access_directory(lock, owner) as directory:
        # Stage outside the directory exposed to readers, on the same filesystem.
        name = f".access-pending-{os.urandom(16).hex()}"
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=lock)
        try:
            if signal.getsignal(signal.SIGURG) not in (signal.SIG_DFL, signal.SIG_IGN):
                raise ClaudeAccountRefused("claude_account_renewal_failed")
            # Like storage.generations, avoid the default terminating SIGIO notification.
            fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
            os.replace(name, _CLAUDE_FILE, src_dir_fd=lock, dst_dir_fd=directory)

            def publish(record: dict) -> None:
                data = _access_bytes(record)
                _publish_access(lock, directory, data)
                with os.fdopen(fd, "wb", closefd=False) as waiting:
                    waiting.write(data)

            try:
                yield publish
            finally:
                # A failed exchange leaves neither a stale nor a partial record.
                if os.path.samestat(os.fstat(fd), os.stat(_CLAUDE_FILE, dir_fd=directory, follow_symlinks=False)):
                    os.unlink(_CLAUDE_FILE, dir_fd=directory)
        finally:
            os.close(fd)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=lock)


def _claude_record(directory: int) -> dict:
    from lu_machinery.review.isolation import ReviewIsolationError

    try:
        selected = claude._claude_oauth_state(Path(_CLAUDE_FILE), dir_fd=directory)
    except ReviewIsolationError as exc:
        suffix = str(exc).removeprefix("attempt_claude_auth_")
        raise ClaudeAccountRefused(f"claude_account_credentials_{suffix}") from None
    if selected is None:
        raise ClaudeAccountRefused("claude_account_credentials_missing")
    return selected[2]


def _claude_owner(label: str, directory: int) -> dict:
    """The default account is recorded beside its home. A labelled one must pass the launch gates."""
    if label == claude.DEFAULT_CLAUDE_ACCOUNT:
        claude.refuse_claude_machine_policy()
        claude._refuse_profile_store(os.environ)
        data = _read_private_json(Path.home() / ".claude.json", limit=claude._CLAUDE_GLOBAL_CONFIG_MAX_BYTES,
                                  code="claude_account_config")
        account = data.get("oauthAccount") if isinstance(data, dict) else None
        if not isinstance(account, dict) or not claude._CLAUDE_ACCOUNT_UUID_RE.fullmatch(str(account.get("accountUuid"))):
            raise ClaudeAccountRefused("claude_account_unverified")
        return account
    binding = claude.load_claude_account_binding(label)
    if (not os.path.samestat(os.fstat(directory), binding.config_dir.stat())
            or claude._claude_config_account_uuid(Path.home() / ".claude.json") == binding.account_uuid):
        raise ClaudeAccountRefused("claude_account_unverified")
    return claude._refuse_claude_launch(directory, binding.account_uuid, os.environ)


def _prove_claude_login(record: dict, account: dict) -> None:
    owner, organization = claude._claude_selected_identity(record["accessToken"], distinguish_rejection=True)
    if owner != account["accountUuid"]:
        raise ClaudeAccountRefused("claude_account_unverified")
    claude._refuse_non_consumer_plan(organization, record, account)


def _exchange_claude_login(
    home: Path, lock: int, label: str, account: dict, current: dict, *, renewal: contextlib.ExitStack | None,
) -> dict:
    """Use the same lock, journal and private recovery folder as Codex. Never send an uncertain key again."""
    from lu_machinery.agent_runtime.adapters.claude import _default_claude_bin
    from lu_machinery.dispatcher.write_boundary import _replace_below

    key, scopes = current.get("refreshToken"), current.get("scopes")
    if (not isinstance(key, str) or not 0 < len(key) <= 8192 or not key.isprintable() or not key.strip()
            or not isinstance(scopes, list) or not scopes
            or not all(isinstance(s, str) and re.fullmatch(r"[a-zA-Z0-9_:.-]+", s) for s in scopes)):
        raise ClaudeAccountRefused("claude_account_renewal_failed")
    from lu_machinery.agent_runtime.env_sanitize import claude_credential_fingerprint

    # Only the single-use key identifies a spent exchange, even when other fields change.
    digest = claude_credential_fingerprint(key)
    publish = None
    last = _last_attempt(home)
    if last and last["key"] == digest:
        own = home / last["directory"]
    else:
        if renewal is None:
            if current["expiresAt"] / 1000 - time.time() < _CLAUDE_RENEW_BEFORE_S - 1800:
                raise ClaudeAccountRefused("claude_account_renewal_late")
            return current
        if current["expiresAt"] / 1000 > time.time():
            _prove_claude_login(current, account)
        program = _default_claude_bin()
        if not program:
            raise ClaudeAccountRefused("claude_account_renewal_failed")
        own = Path(tempfile.mkdtemp(prefix=_RENEWAL_DIR, dir=home))
        # No reader should lose access on a failed preflight or a recovery-only tick.
        # Hold reads only when this tick can actually revoke the current login.
        publish = renewal.enter_context(_renewing_access(lock, account["accountUuid"]))
        try:
            _record_attempt(lock, _attempt(digest, os.getpid(), own.name))
        except OSError:
            if current["expiresAt"] > time.time() * 1000:
                publish(current)
            raise
        if not claude._run_claude_renewal(program, own, key, " ".join(scopes), lock):
            # Popen could not start the program. There is no exchange to recover.
            if current["expiresAt"] > time.time() * 1000:
                publish(current)
            os.unlink(_ATTEMPT_FILE, dir_fd=lock)
            shutil.rmtree(own, ignore_errors=True)
            raise ClaudeAccountRefused("claude_account_renewal_failed")
    try:
        with claude._open_claude_directory(own) as source:
            replacement = _claude_record(source)
    except ClaudeAccountRefused:
        raise ClaudeAccountRefused("claude_account_renewal_unknown") from None
    if (replacement["expiresAt"] <= max(current["expiresAt"], time.time() * 1000)
            or replacement["accessToken"] == current["accessToken"]
            or not isinstance(replacement.get("refreshToken"), str) or not replacement["refreshToken"].strip()
            or len(replacement["refreshToken"]) > 8192 or not replacement["refreshToken"].isprintable()
            or replacement["refreshToken"] == key or replacement.get("subscriptionType") != current.get("subscriptionType")
            or not isinstance(replacement.get("scopes"), list) or not all(isinstance(s, str) for s in replacement["scopes"])
            or set(replacement["scopes"]) != set(scopes)):
        raise ClaudeAccountRefused("claude_account_renewal_refused")
    try:
        _prove_claude_login(replacement, account)
    except ClaudeAccountRefused as exc:
        if exc.code == "claude_account_identity_unavailable":
            raise
        raise ClaudeAccountRefused("claude_account_renewal_refused") from None
    if renewal is None:
        # A valid pending result can be recovered only by the next timer tick.
        raise ClaudeAccountRefused("claude_account_renewal_unknown")
    if _claude_owner(label, lock) != account:
        raise ClaudeAccountRefused("claude_account_renewal_refused")
    data = _read_private_json(Path(_CLAUDE_FILE), dir_fd=lock, limit=claude._CLAUDE_PRIVATE_RECORD_MAX_BYTES,
                              code="claude_account_credentials")
    if not isinstance(data, dict) or data.get("claudeAiOauth") != current:
        raise ClaudeAccountRefused("claude_account_renewal_refused")
    data["claudeAiOauth"] = replacement
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > claude._CLAUDE_PRIVATE_RECORD_MAX_BYTES:
        raise ClaudeAccountRefused("claude_account_renewal_refused")
    _replace_below(lock, _CLAUDE_FILE, encoded)
    os.fsync(lock)
    if publish is None:
        claude_worker_access(home, lock, account["accountUuid"], replacement)
    else:
        publish(replacement)
    shutil.rmtree(own, ignore_errors=True)
    return replacement


def _claude_round(label: str, *, renew: bool) -> tuple[dict[str, Any], bool]:
    """One checked Claude login. The peer sends only a label, dates and a closed refusal code."""
    code, end, renewed, since = None, None, False, None
    try:
        home = (Path.home() / ".claude" if label == claude.DEFAULT_CLAUDE_ACCOUNT
                else claude.load_claude_account_binding(label).config_dir)
        with claude._open_claude_directory(home) as directory, _login_lock(home) as lock:
            if not os.path.samestat(os.fstat(directory), os.fstat(lock)):
                raise ClaudeAccountRefused("claude_account_config_dir_unavailable")
            since = _changed_at(home / _CLAUDE_FILE)
            current = _claude_record(lock)
            end = current["expiresAt"] / 1000
            account = _claude_owner(label, lock)
            if not renew and end <= time.time():
                raise ClaudeAccountRefused("claude_account_credentials_expired")
            # A recovered exchange can have invalidated the old access token. Prove the
            # replacement directly, before asking anything of the account it supersedes.
            if not renew or end - time.time() > _CLAUDE_RENEW_BEFORE_S:
                _prove_claude_login(current, account)
            if end - time.time() <= _CLAUDE_RENEW_BEFORE_S:
                with contextlib.ExitStack() as stack:
                    new = _exchange_claude_login(home, lock, label, account, current, renewal=stack if renew else None)
                renewed = new is not current
                end = new["expiresAt"] / 1000
            elif renew:
                # Repair an interruption between durable login and access publication.
                claude_worker_access(home, lock, account["accountUuid"], current)
    except ClaudeAccountRefused as exc:
        code = exc.code
    except (CodexAccountRefused, OSError, ValueError, OverflowError, RecursionError):
        code = "claude_account_renewal_failed"
    if end is not None and end <= time.time():
        code = "claude_account_credentials_expired"
    ends_at = None
    if end is not None:
        try:
            ends_at = datetime.fromtimestamp(end, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OSError, OverflowError):
            code = "claude_account_credentials_invalid"
    return {"account": label, "ends_at": ends_at, "code": code,
            "since": int(since) if since and code and code != "claude_account_identity_unavailable" else None}, renewed


def claude_login_report(label: str) -> list[dict[str, Any]]:
    return [_claude_round(label, renew=False)[0]]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.agent_runtime.codex_accounts", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Renew this server's Claude and Codex subscription logins ahead of time and check that the provider accepts them.\n"
                    "For a timer, as the user who owns the logins. Never try it on a login whose owner did not agree.",
        epilog="Example: .venv/bin/python -m lu_machinery.agent_runtime.codex_accounts renew\n"
               "Outputs: one JSON object with a row per account, never a credential. It may replace a login by its renewal.\n"
               "Exit codes: 0 all is well, or main's Monitor finds and tells what is wrong; 1 a renewal could not start.\n"
               "Related: docs/runbooks/account-watch.md, section Codex sign-ins.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("renew", help="renew due Claude and Codex logins; run it every ten minutes")
    parser.parse_args(argv)
    rounds = [_renewal_round(label) for label in CODEX_SUBSCRIPTION_ACCOUNTS]
    for label in claude.CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
        row, renewed = _claude_round(label, renew=True)
        rounds.append(({**row, "renewed": renewed, "renewal": row["code"]}, row["code"] == "claude_account_renewal_failed"))
    print(json.dumps({"accounts": [row for row, _ in rounds]}))
    return int(any(failed for _, failed in rounds))


if __name__ == "__main__":
    raise SystemExit(main())

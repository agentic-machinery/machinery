"""Labelled Codex homes and the proof that their sign-ins work.

Bindings contain locations and budget, never credentials. A Codex renewal key works once, so a renewal in a disposable
copy, in a sandbox that cannot save, or in a killed run signs the account out. Dispatched workers get
``NO_RENEWAL_ENV``, and nothing here renews or changes a login. No function here prints, logs or raises any part of one.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import glob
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
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from lu_machinery.agent_runtime.attempt_boundary import (
    ClaudeAccountRefused,
    _read_private_bytes,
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
LOGIN_PROOF_MAX_AGE_S = 300.0  # not-a-parameter: half the ten minutes between two rounds of the Monitor
# One failed check can be a short outage: this is how long it must last before it is an alert.
_UNVERIFIED_ALERT_AFTER_S = 1800.0  # not-a-parameter: three rounds of the Monitor in a row
_PROOF_TIMEOUT_S = 15.0  # not-a-parameter: the check takes about one second
_ALERT_TIMEOUT_S = 60.0  # not-a-parameter: one local command
_LOGIN_DEPTH = 64  # not-a-parameter: far above the three levels of a login or of an answer
_PROOF_FILE = ".login-proof.json"
_CHECK_DIR = ".login-check"  # a check's own Codex home, with a copy of the login and what Codex writes down there
_SERVER_SILENT = "codex_account_server_silent"
# The provider or the login itself says that nobody can work with it; any other code means "not proven".
SIGNED_OUT_CODES = frozenset({
    "codex_account_not_logged_in", "codex_account_login_expired", "codex_account_login_rejected"})
_seen: set[tuple[str, str | None]] = set()  # accounts that a server had since this process started


class CodexAccountRefused(ValueError):
    """Value-free refusal safe for task records and diagnostics."""

    def __init__(self, code: str, *, ends_at: datetime | None = None):
        self.code = code
        self.ends_at = ends_at  # when the refused login ends, if it names that
        super().__init__(f"CODEX_ACCOUNT_REFUSED: {code}")


@dataclass
class _Incident:
    """One problem of one login from its first report to its end, so that it is told once."""

    ends_at: str | None  # tells a login that replaced the first one
    since: int  # as its server reports it; 0 while that cannot say
    version: int  # what the message is sent under
    told: bool = False  # its message is sent, or waits in ``_unsent``


_incidents: dict[tuple[str, str | None, str], _Incident] = {}  # by server, account and code
_unsent: list[tuple[str, dict[str, Any]]] = []  # messages that Fleet Comms did not take yet, also when all is well again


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


def _codex_answer(home: Path, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """The reply of Codex's own app server on ``home`` to one request, or ``None`` when it gave none in time.

    Codex reads the settings in ``home``, so that is never the account's own (see ``_ask_provider``).
    Codex gets no way to renew the login. The reply of a refused request quotes the provider, so callers never pass its
    text on.
    """
    codex, path = _codex_program()
    if codex is None:
        return None
    env = {name: os.environ[name] for name in ("LANG", "LC_ALL") if os.environ.get(name)}
    env.update(PATH=path, HOME=str(Path.home()), CODEX_HOME=str(home), **NO_RENEWAL_ENV)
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

    timer = threading.Timer(_PROOF_TIMEOUT_S, stop)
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


def _ask_provider(home: Path, login: bytes) -> str | None:
    """What the provider says about exactly ``login``: a refusal code, or ``None`` when it accepts it.

    Codex runs on a private home of its own that holds a copy of the login and nothing else. So a sign-in during the
    check cannot change what is asked about, no setting of the account's home can send the login to another address, and
    what Codex writes down, which can name the account, goes with that home.
    """
    own = home / _CHECK_DIR
    shutil.rmtree(own, ignore_errors=True)  # a killed check left it
    try:
        own.mkdir(mode=0o700)
        with os.fdopen(os.open(own / "auth.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as copy:
            copy.write(login)
        return _provider_refusal(_codex_answer(own, "account/rateLimits/read", {}))
    except OSError:
        return _provider_refusal(None)
    finally:
        shutil.rmtree(own, ignore_errors=True)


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


@dataclass(frozen=True)
class _LoginState:
    """One login file at one moment: everything here is about that file, whoever replaces it afterwards."""

    version: list[int]
    end: float | None  # as the login itself names it
    problems: dict[str, float | None]  # each code, the graver first, and since when if that is known
    accepted: bool | None = None  # the provider's last clear answer


def _login_state(home: Path, max_age_s: float | None) -> _LoginState:
    """The login in use and what is wrong with it, with an answer of the provider that is at most ``max_age_s`` old.

    With ``None`` nobody is asked: the last answer kept for this login counts, however old it is.
    """
    started, version = time.time(), _login_version(home)
    for _ in range(3):  # a login that is replaced meanwhile is looked at again
        state = _LoginState(version, None, {"codex_account_login_unverified": None})
        end, checked = None, cast("tuple[dict[str, Any], bool] | None", None)
        try:
            end = _login_end(_login(home))
            if max_age_s is None:
                checked = _kept_proof(home, version) or {"accepted": None, "since": 0.0, "silent_since": started}, True
            else:
                checked = _checked_answer(home, version, started - max_age_s) if end > time.time() else None
            if end <= time.time():  # also when it ended while the provider was asked
                raise CodexAccountRefused("codex_account_login_expired")
        except CodexAccountRefused as exc:
            state = _LoginState(version, end, {exc.code: None})
        else:
            if checked is not None:
                answer, kept = checked
                problems = {code: since if kept else None for code, since in _answer_problems(answer).items()}
                if not kept and answer["accepted"] and not (_kept_proof(home, version) or {}).get("accepted"):
                    problems["codex_account_proof_unkept"] = None  # placement reads the disk, and finds no proof there
                state = _LoginState(version, end, problems, answer["accepted"])
        found = _login_version(home)
        if found == version:
            return state
        version = found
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
    """Refuse unless work may be placed on ``label``'s login, from what is on disk.

    A placement waits for this answer, so nobody is asked here: ``login_reports`` does that, for main's Monitor. A login
    that could not be checked stays usable when the provider accepted it at its last answer: an outage of the check says
    nothing about the login. An ended or rejected login, and one never yet accepted, refuses.
    """
    state = _login_state(codex_account_home(label, environ).resolve(), None)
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
    rejected = isinstance(text, str) and re.match(r"[^;]* failed: 40[13] ", text)
    return "codex_account_login_rejected" if rejected else "codex_account_login_unverified"


def _login_version(home: Path) -> list[int]:
    """What identifies the login file as it is now, without its content; zeros when there is none."""
    try:
        info = (home / "auth.json").lstat()
    except OSError:
        return [0, 0, 0]
    return [info.st_ino, info.st_mtime_ns, info.st_size]


def _checked_answer(home: Path, version: list[int], not_before: float) -> tuple[dict[str, Any], bool] | None:
    """What the provider says about the login ``version``, asked after ``not_before``, and whether that is on disk.

    One check of a login runs at a time, under the lock of its home. So answers never overtake each other, and who had
    to wait takes the answer that came meanwhile. ``None`` when another login is in use by then: nothing is asked or
    written, because the kept answer is about that one.
    """
    lock = None
    try:
        try:
            lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:  # nobody can ask, which changes nothing about what the provider last said
            return {"accepted": None, "since": 0.0, **(_kept_proof(home, version) or {}), "silent_since": time.time()}, False
        login = _login(home)
        if _login_version(home) != version:  # so ``login`` is the content of ``version``
            return None
        last, now = _kept_proof(home, version), time.time()
        if last is not None and not_before < last["checked_at"] <= now:
            return last, True
        return _keep_answer(lock, version, _ask_provider(home, login), last, checked_at=now)
    finally:
        if lock is not None:
            os.close(lock)


def _keep_answer(lock: int, version: list[int], code: str | None, last: Mapping[str, Any] | None, *,
                 checked_at: float) -> tuple[dict[str, Any], bool]:
    """Join an answer to the ``last`` one under the home's ``lock``: what counts now, and whether it could be kept.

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


def _login_report(label: str) -> list[dict[str, Any]]:
    """One account's state here: a row for each thing that is wrong and whether it is due for an alert, or one row
    without a code. ``ends_at`` is the end that the login itself names."""
    row: dict[str, Any] = {"account": label, "ends_at": None, "code": None, "alert": False, "version": 0}
    try:
        home = codex_account_home(label).resolve()
        if not home.is_dir() and _codex_program()[0] is None:
            raise CodexAccountRefused("codex_account_unbound")  # no Codex here, so no login is missing
    except CodexAccountRefused as exc:
        # A server that binds no account but its default one needs no binding file.
        code = "codex_account_unbound" if exc.code == "codex_account_binding_missing" else exc.code
        return [{**row, "code": code, "alert": code != "codex_account_unbound"}]
    state = _login_state(home, LOGIN_PROOF_MAX_AGE_S)
    if state.end is not None:
        row["ends_at"] = datetime.fromtimestamp(state.end, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = []
    for code, since in sorted(state.problems.items()):
        # The provider's word has a time, so that each time it breaks is told, and 0 when it could not be kept.
        by_provider = code in ("codex_account_login_rejected", "codex_account_login_unverified", "codex_account_proof_unkept")
        report = {**row, "code": code, "alert": True, "version": int(since or 0) if by_provider else state.version[1]}
        if since is not None and code == "codex_account_login_unverified":
            report["alert"] = time.time() - since >= _UNVERIFIED_ALERT_AFTER_S
        rows.append(report)
    return rows or [row]


def login_reports() -> list[dict[str, Any]]:
    """The state of this server's Codex subscription logins: labels, dates and codes, never a credential or a path."""
    return [row for label in CODEX_SUBSCRIPTION_ACCOUNTS for row in _login_report(label)]


def _forget_what_is_over(server: str, rows: list[dict[str, Any]]) -> None:
    """Drop ``server``'s incidents that ``rows`` no longer name, so that the next one of its kind is told again.

    A silent server says nothing about its logins, and an unanswered check nothing about an earlier rejection.
    """
    codes = {(row["account"], row["code"]) for row in rows}
    if (None, _SERVER_SILENT) in codes:
        return
    for key in [key for key in _incidents if key[0] == server and key[1:] not in codes]:
        if key[2] != "codex_account_login_rejected" or (key[1], "codex_account_login_unverified") not in codes:
            del _incidents[key]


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
        except (placement.PlacementError, placement.HandsUnreachable, placement.HandsReplyLost, placement.HandsRefused):
            reports[server] = [{"account": None, "ends_at": None, "code": _SERVER_SILENT, "alert": False, "version": 0}]
    for server, rows in reports.items():
        _forget_what_is_over(server, rows)
        for row in rows:
            account, code = (server, row["account"]), row["code"]
            if code != "codex_account_unbound":
                _seen.add(account)
            elif account not in _seen:
                continue  # this server never had the account; otherwise its binding is gone
            if code is None:
                continue
            incident, since = _incidents.get((*account, code)), row["version"]
            if incident is None or incident.ends_at != row["ends_at"] or (since and incident.since not in (0, since)):
                # When its server cannot say since when, only the time tells this incident from the last one.
                incident = _incidents[(*account, code)] = _Incident(row["ends_at"], since, since or int(time.time()))
            incident.since = since
            due = row["alert"] or code == "codex_account_unbound" or (
                code == _SERVER_SILENT and time.time() - incident.version >= _UNVERIFIED_ALERT_AFTER_S)
            if due and not incident.told:
                incident.told = True
                _unsent.append((server, {**row, "version": incident.version}))
    _unsent[:] = [(server, row) for server, row in _unsent if not _alert(server, row)]

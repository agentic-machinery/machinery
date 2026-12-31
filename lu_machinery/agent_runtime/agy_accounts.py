"""Labelled AGY (Antigravity CLI) homes. Bindings hold one directory location, never a credential.

AGY finds its login only through ``HOME``: ``$HOME/.gemini/antigravity-cli/antigravity-oauth-token``
(agy 1.5.27 reads neither ``AGY_APP_DATA_DIR`` nor ``ANTIGRAVITY_APP_DATA_DIR`` for it). A second
Gemini subscription is therefore a second home directory, logged in once by the operator
(docs/runbooks/agy-accounts.md). Account ``a`` is the user's own home and keeps today's behaviour;
account ``b`` is bound by the private ``agy_accounts.json``:
``{"schema_version": 1, "accounts": {"b": {"agy_home": "<absolute private directory>"}}}``.
``LU_AGY_ACCOUNTS_FILE`` overrides the machinery user config location (empty means none). The
dispatcher makes a relative override absolute at its entry (:func:`pin_accounts_override`); every reader
refuses one still relative, which each process would resolve from its own working directory.

While that file does not exist the fleet has one AGY account and nothing reads or records a label:
:func:`agy_accounts_configured` is the single switch every reader consults. Account b runs read-only and
workspace-write dispatches. The dispatcher's read-only AGY sandbox gives AGY a private home and copies b's
login into it instead of a's. A native AGY write on b keeps the user's ``HOME`` and runs AGY in a mount
namespace that shows b's AGY state directory in place of a's (``agy_sandbox.account_write_launcher``,
:func:`open_agy_account_state`). b's home lies inside ``HOME``, so every boundary that hides ``HOME`` hides
b's login as it hides a's. Its quota pools are :func:`agy_pool`: Gemini and Claude/GPT, one pair per account.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping, MutableMapping
from pathlib import Path

from lu_machinery.agent_runtime.attempt_boundary import (
    ClaudeAccountRefused,
    _read_private_json,
)
from lu_machinery.common import user_config
from lu_machinery.config_layer.agent_defaults import load_agent_defaults
from lu_machinery.config_layer.loader import load_packaged_config

DEFAULT_AGY_ACCOUNT = "a"  # not-a-parameter: stored identity of the user's own home
# Compatibility snapshots for readers with fixed pool keys. Selection reads the live configuration.
AGY_BOUND_ACCOUNTS = tuple(load_packaged_config("agent_defaults.yaml").data["accounts"]["agy"]["bound_accounts"])
AGY_ACCOUNT_LABELS = (DEFAULT_AGY_ACCOUNT, *AGY_BOUND_ACCOUNTS)


def _pool_key(key: str, label: str) -> str:
    return key if label == DEFAULT_AGY_ACCOUNT else f"{key}:{label}"


_GEMINI_POOL = "agy:gemini"  # not-a-parameter: stored Gemini pool key
_SHARED_POOL = "agy:claude_gpt"  # not-a-parameter: stored Claude/GPT pool key
AGY_ACCOUNT_POOLS = {label: _pool_key(_GEMINI_POOL, label) for label in AGY_ACCOUNT_LABELS}
AGY_ACCOUNT_USAGE_KEYS = {label: _pool_key("gemini", label) for label in AGY_ACCOUNT_LABELS}
AGY_CLAUDE_GPT_POOLS = {label: _pool_key(_SHARED_POOL, label) for label in AGY_ACCOUNT_LABELS}
AGY_CLAUDE_GPT_LANES = {label: _pool_key("agy_claude", label) for label in AGY_ACCOUNT_LABELS}
ACCOUNTS_FILE_ENV = "LU_AGY_ACCOUNTS_FILE"
ACCOUNTS_FILE_NAME = "agy_accounts.json"
# The login AGY keeps below a home, as path components (no component may be a symbolic link).
LOGIN_PARTS = (".gemini", "antigravity-cli", "antigravity-oauth-token")
_MAX_LOGIN_BYTES = 64 * 1024
# What a check of a login can answer (:func:`agy_login_home`, and AGY itself: ``agy_account_login_rejected``).
AGY_NOT_HERE_CODES = frozenset({"agy_account_unbound", "agy_account_binding_missing"})  # no such account on this server
AGY_SIGNED_OUT_CODES = frozenset({"agy_account_not_logged_in", "agy_account_login_rejected"})
AGY_LOGIN_CODES = AGY_NOT_HERE_CODES | AGY_SIGNED_OUT_CODES | {
    "agy_account_binding_relative", "agy_account_binding_invalid", "agy_account_binding_unavailable",
    "agy_account_binding_not_private", "agy_account_binding_oversized", "agy_account_home_not_private",
    "agy_account_binding_is_default", "agy_account_home_outside_home", "agy_account_home_unavailable",
    "agy_account_login_not_private", "agy_account_projected_state"}
# Credentials AGY could take from the environment instead of the bound home's login.
AMBIENT_AUTH_ENV = ("AGY_API_KEY", "AGY_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY")
# App-data overrides that must not point a bound run back at another home's state.
_APP_DATA_ENV = ("AGY_APP_DATA_DIR", "ANTIGRAVITY_APP_DATA_DIR")


class AgyAccountRefused(ValueError):
    """Value-free refusal safe for task records and diagnostics."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(f"AGY_ACCOUNT_REFUSED: {code}")


def _bound_accounts(environ: Mapping[str, str] | None) -> tuple[str, ...]:
    return tuple(load_agent_defaults(env=environ)["accounts"]["agy"]["bound_accounts"])


def resolve_agy_account_label(raw: object, environ: Mapping[str, str] | None = None) -> str:
    """An absent stored label means the user's own home, independent of the dispatch default."""
    if raw is None:
        return DEFAULT_AGY_ACCOUNT
    if isinstance(raw, str):
        row = load_agent_defaults(env=environ)["accounts"]["agy"]
        label = row.get("aliases", {}).get(raw, raw)
        if label == DEFAULT_AGY_ACCOUNT or label in row["bound_accounts"]:
            return str(label)
    raise AgyAccountRefused("agy_account_unknown")


def resolve_dispatch_agy_account(
    explicit: object = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """An AGY dispatch's label and source: explicit flag, runtime config override, else built-in default."""
    if explicit is not None:
        return resolve_agy_account_label(explicit, environ), "explicit"
    from lu_machinery.config_layer.agent_defaults import default_account_setting

    cfg_label, overridden = default_account_setting("agy", env=environ)
    return resolve_agy_account_label(cfg_label, environ), ("config-override" if overridden else "builtin")


def accounts_file(environ: Mapping[str, str] | None = None) -> Path | None:
    return user_config.config_file(environ, ACCOUNTS_FILE_ENV, ACCOUNTS_FILE_NAME)


def pin_accounts_override(environ: MutableMapping[str, str]) -> None:
    """Make a relative ``LU_AGY_ACCOUNTS_FILE`` absolute in this process's working directory.

    The dispatcher calls it once, before admission, so admission, the AGY sandbox and the write boundary's
    canary all read the one file admission checked, whatever directory each later runs in.
    """
    value = environ.get(ACCOUNTS_FILE_ENV)
    if value and not os.path.isabs(value):
        # Joined, never normalized: ``abspath`` would fold ``link/..`` lexically and name another file than the
        # one the relative path resolves to. The binding reader resolves and validates the joined path.
        environ[ACCOUNTS_FILE_ENV] = os.path.join(os.getcwd(), value)


def agy_accounts_configured(environ: Mapping[str, str] | None = None) -> bool:
    """Whether a binding file exists (valid or not). Without one the fleet has exactly one AGY account.

    An invalid file still counts: account b then shows and refuses with its typed reason instead of
    silently vanishing.
    """
    path = accounts_file(environ)
    # A relative override counts as configured, so account b shows and refuses instead of vanishing. So does
    # an entry whose lookup fails other than "no such file" (user_config's rule): the binding reader refuses it.
    return path is not None and (not path.is_absolute() or not user_config.absent(path))


def configured_agy_accounts(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    return (DEFAULT_AGY_ACCOUNT, *_bound_accounts(environ)) if agy_accounts_configured(environ) else (DEFAULT_AGY_ACCOUNT,)


def _load_bindings(environ: Mapping[str, str] | None) -> dict[str, Path]:
    path = accounts_file(environ)
    if path is not None and not path.is_absolute():
        raise AgyAccountRefused("agy_account_binding_relative")
    try:
        data = None if path is None else _read_private_json(path, limit=16384, code="claude_account_binding")
    except ClaudeAccountRefused as exc:
        raise AgyAccountRefused(exc.code.replace("claude_account", "agy_account")) from None
    if data is None:
        raise AgyAccountRefused("agy_account_binding_missing")
    bindings: dict[str, Path] = {}
    try:
        if (not isinstance(data, dict) or set(data) != {"schema_version", "accounts"}
                or type(data["schema_version"]) is not int or data["schema_version"] != 1
                or not isinstance(data["accounts"], dict) or not data["accounts"]
                or not set(data["accounts"]) <= set(_bound_accounts(environ))):
            raise ValueError
        for label, entry in data["accounts"].items():
            if not isinstance(entry, dict) or set(entry) != {"agy_home"}:
                raise ValueError
            home = entry["agy_home"]
            if (not isinstance(home, str) or not Path(home).is_absolute()
                    or any(ord(c) < 32 or ord(c) == 127 for c in home)):
                raise ValueError
            bindings[label] = Path(home)
    except (KeyError, TypeError, ValueError):
        raise AgyAccountRefused("agy_account_binding_invalid") from None
    return bindings


def default_agy_home(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get("HOME") or Path.home())


def agy_account_home(label: object, environ: Mapping[str, str] | None = None) -> Path:
    """The home whose login ``label`` runs on; refuses, never substitutes.

    ``a`` is ``$HOME``. ``b`` is its binding: a real directory of this user, closed to group and
    others, strictly inside ``$HOME`` (so a boundary that hides ``HOME`` hides its login too) and not
    ``$HOME`` itself. Runs no subprocess.
    """
    env = os.environ if environ is None else environ
    label = resolve_agy_account_label(label, environ)
    if label == DEFAULT_AGY_ACCOUNT:
        return default_agy_home(env)
    bindings = _load_bindings(env)
    if label not in bindings:
        raise AgyAccountRefused("agy_account_unbound")
    directory = bindings[label]
    try:
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise AgyAccountRefused("agy_account_home_not_private")
        resolved, home = Path(os.path.realpath(directory)), Path(os.path.realpath(default_agy_home(env)))
        if resolved == home:
            raise AgyAccountRefused("agy_account_binding_is_default")
        if not resolved.is_relative_to(home):
            raise AgyAccountRefused("agy_account_home_outside_home")
        if any(other != label and Path(os.path.realpath(path)) == resolved for other, path in bindings.items()):
            raise AgyAccountRefused("agy_account_binding_invalid")
    except OSError:
        raise AgyAccountRefused("agy_account_home_unavailable") from None
    return directory


def is_claude_gpt_model(model: object) -> bool:
    """Whether AGY runs ``model`` on an account's Claude/GPT quota group rather than its Gemini group."""
    return isinstance(model, str) and model.startswith(("claude-", "gpt-"))


def agy_pool(label: object, model: object) -> str:
    """The routing pool an AGY run of ``model`` on ``label`` draws."""
    return _pool_key(_SHARED_POOL if is_claude_gpt_model(model) else _GEMINI_POOL, resolve_agy_account_label(label))


_MOUNT_ESCAPE = re.compile(rb"\\([0-7]{3})")


def default_state_projected(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this process may see another account's AGY state at the user's own (account a's) AGY path.

    A native write on a bound account runs AGY, and everything AGY starts, in a mount namespace with that
    account's state mounted at ``$HOME/.gemini/antigravity-cli`` (``agy_sandbox.account_write_launcher``). Inside
    it, a's login cannot be read: the path holds the other account's. True when this process's mount table has a
    mount there, or cannot be read (a's login is then unverifiable). Every reader of a's login refuses on True.
    """
    target = os.fsencode(os.path.realpath(default_agy_home(environ).joinpath(*LOGIN_PARTS[:-1])))
    try:
        with open("/proc/self/mountinfo", "rb") as handle:
            table = handle.read()
    except OSError:
        return True
    for line in table.splitlines():
        fields = line.split(b" ")
        # Field 5 is the mount point, with space, tab, newline and backslash written as octal escapes.
        if len(fields) > 4 and _MOUNT_ESCAPE.sub(lambda match: bytes([int(match.group(1), 8)]), fields[4]) == target:
            return True
    return False


def _state_descriptor(home: Path) -> int:
    """An ``O_PATH`` descriptor of ``home``'s AGY state directory, reached without following any link."""
    directory = os.open(home, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for part in LOGIN_PARTS[:-1]:
            child = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def _login_descriptor(home: Path, state: int | None = None) -> int:
    """An open descriptor of ``home``'s login file (below ``state`` when given), reached without following any link."""
    directory = _state_descriptor(home) if state is None else state
    try:
        login = os.open(LOGIN_PARTS[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    finally:
        if state is None:
            os.close(directory)
    info = os.fstat(login)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > _MAX_LOGIN_BYTES):
        os.close(login)
        raise AgyAccountRefused("agy_account_login_not_private")
    return login


def open_agy_account_login(label: object, environ: Mapping[str, str] | None = None) -> int:
    """An open descriptor of a bound label's private login, checked as it was opened; its content is not read.

    The write boundary binds this descriptor (``--bind-fd``), so the file it checked is the file it binds.
    """
    label = resolve_agy_account_label(label, environ)
    if label == DEFAULT_AGY_ACCOUNT:
        raise AgyAccountRefused("agy_account_unbound")
    home = agy_account_home(label, environ)
    try:
        return _login_descriptor(home)
    except FileNotFoundError:
        raise AgyAccountRefused("agy_account_not_logged_in") from None
    except OSError:
        raise AgyAccountRefused("agy_account_login_not_private") from None


def open_agy_account_state(label: object, environ: Mapping[str, str] | None = None) -> int:
    """An ``O_PATH`` descriptor of a bound label's AGY state directory (``<home>/.gemini/antigravity-cli``).

    The directory is reached without following a link, belongs to this user and holds a private login, checked as
    :func:`open_agy_account_login` checks it; the login's content is not read. The native write projection binds
    this descriptor (``bwrap --bind-fd``), so the directory it checked is the directory AGY sees.
    """
    label = resolve_agy_account_label(label, environ)
    if label == DEFAULT_AGY_ACCOUNT:
        raise AgyAccountRefused("agy_account_unbound")
    home = agy_account_home(label, environ)
    try:
        state = _state_descriptor(home)
    except FileNotFoundError:
        raise AgyAccountRefused("agy_account_not_logged_in") from None
    except OSError:
        raise AgyAccountRefused("agy_account_login_not_private") from None
    try:
        info = os.fstat(state)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise AgyAccountRefused("agy_account_login_not_private")
        try:
            os.close(_login_descriptor(home, state))
        except FileNotFoundError:
            raise AgyAccountRefused("agy_account_not_logged_in") from None
        except OSError:
            raise AgyAccountRefused("agy_account_login_not_private") from None
    except BaseException:
        os.close(state)
        raise
    return state


def require_agy_account_login(label: object, environ: Mapping[str, str] | None = None) -> None:
    """Refuse a bound label whose home holds no private login; the login's content is never read."""
    if resolve_agy_account_label(label, environ) != DEFAULT_AGY_ACCOUNT:
        os.close(open_agy_account_login(label, environ))


def agy_login_home(label: object, environ: Mapping[str, str] | None = None) -> Path:
    """The home on which AGY can be asked about ``label``'s login; the login's content is never read.

    Refuses with the reason when there is nothing to ask about. ``agy_account_unbound`` and
    ``agy_account_binding_missing`` say that this server has no such account, ``agy_account_not_logged_in`` that it
    has one without a login: for ``a``, that AGY has kept its state in ``$HOME`` and no login is there.
    """
    label = resolve_agy_account_label(label, environ)
    if label != DEFAULT_AGY_ACCOUNT:
        home = agy_account_home(label, environ)
        require_agy_account_login(label, environ)
        return home
    if default_state_projected(environ):
        raise AgyAccountRefused("agy_account_projected_state")
    home = default_agy_home(environ)
    login = home.joinpath(*LOGIN_PARTS)
    if user_config.absent(login):
        raise AgyAccountRefused("agy_account_unbound" if user_config.absent(login.parent) else "agy_account_not_logged_in")
    return home


def bound_login_files(environ: Mapping[str, str] | None = None) -> list[Path]:
    """Where each bound label's login lives, as bound (neither opened nor validated): paths a boundary's canary
    proves absent from its worker's view, also when the binding itself would be refused."""
    if not agy_accounts_configured(environ):
        return []
    try:
        bindings = _load_bindings(environ)
    except AgyAccountRefused:  # no readable path to check; the binding refuses every b dispatch
        return []
    return [home.joinpath(*LOGIN_PARTS) for home in bindings.values()]


def read_agy_account_login(label: object, environ: Mapping[str, str] | None = None) -> bytes:
    """The login of a bound label, for the read-only sandbox's private copy (as account a's is copied)."""
    descriptor = open_agy_account_login(label, environ)
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(_MAX_LOGIN_BYTES + 1)
    if not data or len(data) > _MAX_LOGIN_BYTES:
        raise AgyAccountRefused("agy_account_login_not_private")
    return data


def agy_account_env(label: object, environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` for an AGY process on ``label``: unchanged for ``a``; ``b`` gets its own ``HOME``.

    An ambient AGY credential or app-data override would silently run on another account, so a bound
    label refuses it instead of choosing.
    """
    label = resolve_agy_account_label(label, environ)
    if label == DEFAULT_AGY_ACCOUNT:
        return dict(environ)
    if any(environ.get(name) for name in AMBIENT_AUTH_ENV):
        raise AgyAccountRefused("agy_account_ambient_conflict")
    home = agy_account_home(label, environ)
    require_agy_account_login(label, environ)
    env = {name: value for name, value in environ.items() if name not in _APP_DATA_ENV}
    env["HOME"] = str(home)
    return env


def agy_account_of_record(record: Mapping[str, object]) -> str | None:
    """A task or usage record's AGY label; ``None`` when it carries none or an unknown one."""
    raw = record.get("agy_account")
    if raw is None:
        return None
    try:
        return resolve_agy_account_label(raw)
    except AgyAccountRefused:
        return None

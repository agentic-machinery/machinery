"""The machinery user config directory and its one-release learn-ukrainian read fallback (#2405)."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from lu_machinery import config, cto_safe_mode
from lu_machinery.agent_runtime import (
    agent_github_identity,
    agy_accounts,
    attempt_boundary,
    codex_accounts,
    model_pause,
)
from lu_machinery.api import account_logins
from lu_machinery.common import user_config
from lu_machinery.dispatcher import pool_selector
from lu_machinery.hygiene import disk_census
from lu_machinery.lib import claude_weekly_used
from lu_machinery.ops import driver_lanes
from lu_machinery.opsec import needles
from lu_machinery.orchestration import dispatch_admission

_OVERRIDES = (
    "LU_CLAUDE_ACCOUNTS_FILE", "LU_CLAUDE_DEFAULT_ACCOUNT_FILE", "LU_AGY_ACCOUNTS_FILE", "LU_CODEX_ACCOUNTS_FILE",
    "LU_OPSEC_NEEDLES_FILE", "LU_DRIVER_LANES_LOCAL", "DISPATCH_ADMISSION_ENV_FILE", "LU_DISK_CENSUS_SETTINGS",
    "LU_MODEL_PAUSE_FILE", "LU_MODEL_ROLES_FILE", "LU_SUBSCRIPTION_ENDS_FILE", "LU_AGENT_GITHUB_APP_ID",
    "LU_AGENT_GITHUB_APP_INSTALLATION_ID", "LU_AGENT_GITHUB_APP_PRIVATE_KEY", "LU_AGENT_GITHUB_APP_PRIVATE_KEY_FILE",
)


def _first_path(method: str, call: Callable[[], object]) -> Path:
    """The first path the reader hands to ``Path.<method>``: where it looks for its file."""
    seen: list[Path] = []
    original = getattr(Path, method)

    def spy(self: Path, *args: object, **kwargs: object) -> object:
        seen.append(self)
        return original(self, *args, **kwargs)

    setattr(Path, method, spy)
    try:
        call()
    except agent_github_identity.RescueIdentityError:  # the fixture's file is not a valid app directory
        pass
    finally:
        setattr(Path, method, original)
    return seen[0]


def _codex_bindings_path() -> Path:
    seen: list[Path] = []

    def capture(path: Path, **_kwargs: object) -> None:
        seen.append(path)

    original = codex_accounts._read_private_json
    codex_accounts._read_private_json = capture  # type: ignore[assignment]
    try:
        with pytest.raises(codex_accounts.CodexAccountRefused):  # the capture returns no bindings
            codex_accounts._load_bindings(None)
    finally:
        codex_accounts._read_private_json = original
    (path,) = seen
    return path


def _safe_mode_path() -> Path:
    return cto_safe_mode.safe_mode_file()


# (reader, file name, root): "xdg" readers follow $XDG_CONFIG_HOME, "home" ones always $HOME/.config.
_READERS: list[tuple[str, Callable[[], Path | None], str, str]] = [
    ("claude-accounts", lambda: attempt_boundary.claude_accounts_file(), "claude_accounts.json", "xdg"),
    ("claude-default-account", lambda: attempt_boundary.claude_default_account_file(), "claude-default-account", "xdg"),
    ("claude-weekly-used", lambda: claude_weekly_used._bindings_file(), "claude_accounts.json", "xdg"),
    ("agy-accounts", lambda: agy_accounts.accounts_file(), "agy_accounts.json", "xdg"),
    ("codex-accounts", _codex_bindings_path, "codex_accounts.json", "xdg"),
    ("opsec-needles", lambda: needles.needles_file(), "opsec-needles.json", "xdg"),
    ("driver-lanes", lambda: driver_lanes.default_local_config_path(), "driver-lanes.local.json", "xdg"),
    ("dispatch-admission", lambda: dispatch_admission.admission_env_file(os.environ, live=True),
     "dispatch-admission.env", "xdg"),
    ("disk-census", lambda: disk_census.default_settings_path(), "disk-census.json", "xdg"),
    ("budget-pools", lambda: pool_selector.config_path(), "budget_pools.json", "xdg"),
    ("plan-facts", lambda: _first_path("open", account_logins.plan_facts), "subscription_ends.json", "xdg"),
    ("agent-github-app", lambda: _first_path("lstat", lambda: agent_github_identity._rescue_app_fields(os.environ)),
     "agent-github-app", "xdg"),
    ("model-pause", lambda: model_pause.policy_path(), "model-pause.json", "home"),
    ("model-roles", lambda: model_pause.role_policy_path(), "model-roles.json", "home"),
    ("cto-safe-mode", _safe_mode_path, "cto-seat/safe-mode.json", "home"),
]


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home, xdg = tmp_path / "home", tmp_path / "xdg"
    home.mkdir()
    xdg.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    for name in _OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "CTO_SAFE_MODE_FILE", "cto-seat/safe-mode.json")
    return {"home": home / ".config", "xdg": xdg}


def _place(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(("reader", "name", "root"), [case[1:] for case in _READERS], ids=[c[0] for c in _READERS])
def test_reader_without_fallback_misses_a_file_only_in_the_old_directory(roots, reader, name, root) -> None:
    """Defect class (i): a reader that drops the one-release fallback and loses a host's existing file."""
    legacy = _place(roots[root] / "learn-ukrainian" / name)
    assert reader() == legacy


@pytest.mark.parametrize(("reader", "name", "root"), [case[1:] for case in _READERS], ids=[c[0] for c in _READERS])
def test_old_directory_wins_over_the_machinery_directory(roots, reader, name, root) -> None:
    """Defect class (ii): with the file in both directories, the old copy is read instead of the new one."""
    _place(roots[root] / "learn-ukrainian" / name)
    current = _place(roots[root] / "machinery" / name)
    assert reader() == current


@pytest.mark.parametrize(("reader", "name", "root"), [case[1:] for case in _READERS], ids=[c[0] for c in _READERS])
def test_a_missing_file_resolves_to_the_old_directory_so_creation_lands_there(roots, reader, name, root) -> None:
    """Defect class (iii): with the file nowhere, the location to create it is still the old directory."""
    assert reader() == roots[root] / "machinery" / name
    assert user_config.config_dir() == roots["xdg"] / "machinery"


@pytest.mark.parametrize("entry", ["dangling-link", "unsearchable-directory"])
def test_an_unreadable_new_entry_never_falls_back_to_the_old_file(roots, entry) -> None:
    """Defect class (iv): fail-open fallback, where any error checking the new entry quietly selects the old copy."""
    _place(roots["xdg"] / "learn-ukrainian" / "claude_accounts.json")
    current_dir = roots["xdg"] / "machinery"
    current_dir.mkdir()
    current = current_dir / "claude_accounts.json"
    if entry == "dangling-link":
        current.symlink_to(current_dir / "absent.json")
    else:
        if os.geteuid() == 0:
            pytest.skip("root searches any directory")
        current_dir.chmod(0)
    try:
        assert user_config.config_file(None, "LU_CLAUDE_ACCOUNTS_FILE", "claude_accounts.json") == current
    finally:
        current_dir.chmod(0o700)


@pytest.mark.parametrize(("value", "expected"), [("set", "set"), ("", None)], ids=["path", "empty-means-none"])
def test_an_override_variable_is_never_replaced_by_the_fallback(roots, monkeypatch, tmp_path, value, expected) -> None:
    """Defect class (v): the fallback bypasses an explicit override (a path, or empty meaning no file)."""
    _place(roots["xdg"] / "learn-ukrainian" / "claude_accounts.json")
    _place(roots["xdg"] / "machinery" / "claude_accounts.json")
    override = str(tmp_path / "elsewhere.json") if value else ""
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", override)
    result = user_config.config_file(None, "LU_CLAUDE_ACCOUNTS_FILE", "claude_accounts.json")
    assert result == (Path(override) if expected else None)


_SAFE_MODE = '{"set_at": "2026-12-10T00:00:00Z", "reason": "outage", "generation": 1, "outage_id": "o-1"}'
_MOVE_READERS = {
    "opsec-needles": ("xdg", needles.NEEDLES_FILE_NAME, '{"schema_version": 1, "run_users": ["builder"]}',
                      lambda: needles.load_needles().run_users == ("builder",)),
    "cto-safe-mode": ("home", "cto-seat/safe-mode.json", _SAFE_MODE,
                      lambda: (cto_safe_mode.read_state() or {}).get("outage_id") == "o-1"),
    "model-pause": ("home", model_pause.POLICY_FILE_NAME, '{"pauses": [{"pattern": "claude-*"}]}',
                    lambda: model_pause.load_policy() == {"pauses": [{"pattern": "claude-*"}]}),
}


def _role_policy_read() -> bool:
    # The moved copy does not validate: only a reader that found it refuses; one that saw nothing allows.
    with pytest.raises(model_pause.ModelRoleRefused, match="cannot be validated"):
        model_pause.load_role_policy()
    return True


_MOVE_READERS["model-roles"] = ("home", model_pause.ROLE_POLICY_FILE_NAME, '{"bans": "unchecked"}', _role_policy_read)
# The same needles read with the move landing later: after the absence check, before is_file() or read_text().
_MOVE_READERS["opsec-needles-at-is-file"] = _MOVE_READERS["opsec-needles"]
_MOVE_READERS["opsec-needles-at-read"] = _MOVE_READERS["opsec-needles"]
_MOVE_AT = {"opsec-needles-at-is-file": "is_file", "opsec-needles-at-read": "read_text"}


@pytest.mark.parametrize("reader", sorted(_MOVE_READERS))
def test_a_host_move_between_resolution_and_read_switches_the_policy_off(roots, monkeypatch, reader) -> None:
    """Defect class: a reader whose missing file means "off" resolves the old entry, the host move renames the
    old directory to machinery before the read, and the reader treats its scanner needles, CTO safe mode,
    model pauses or role bans as absent (#2405). ``opsec-needles-at-is-file`` and ``opsec-needles-at-read``,
    defect class: the move lands after the needles reader's absence check, and it refuses although the
    new copy is present."""
    root, name, content, sees_content = _MOVE_READERS[reader]
    legacy_dir = roots[root] / "learn-ukrainian"
    (legacy_dir / name).parent.mkdir(parents=True)
    (legacy_dir / name).write_text(content, encoding="utf-8")
    resolve = user_config.config_path

    def resolve_then_move(*args: object, **kwargs: object) -> Path:
        path = resolve(*args, **kwargs)  # type: ignore[arg-type]
        if legacy_dir.exists():
            legacy_dir.rename(roots[root] / "machinery")
        return path

    if reader in _MOVE_AT:
        method = _MOVE_AT[reader]
        original = getattr(Path, method)

        def move_then_call(self: Path, *args: object, **kwargs: object) -> object:
            if self == legacy_dir / name and legacy_dir.exists():
                legacy_dir.rename(roots[root] / "machinery")
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, method, move_then_call)
    else:
        monkeypatch.setattr(user_config, "config_path", resolve_then_move)
    assert sees_content()
    assert not legacy_dir.exists()


@pytest.mark.parametrize("reader", ["opsec-needles", "model-pause"])
def test_a_host_move_redirects_an_explicit_override(roots, monkeypatch, reader) -> None:
    """Defect class: the host-move retry follows the default location even when an override variable chose
    the file, so a reader configured for one file reads another (#2405)."""
    root, name, content, _sees_content = _MOVE_READERS[reader]
    legacy = roots[root] / "learn-ukrainian" / name
    current = roots[root] / "machinery" / name
    current.parent.mkdir(parents=True)
    current.write_text(content, encoding="utf-8")  # the moved copy; the overridden old path is already gone
    if reader == "opsec-needles":
        # The overridden file is there at the absence check and gone by is_file(), as in a move.
        legacy.parent.mkdir(parents=True)
        legacy.write_text(content, encoding="utf-8")
        monkeypatch.setenv(needles.ENV_NEEDLES_FILE, str(legacy))
        original = Path.is_file

        def gone_then_check(self: Path) -> bool:
            if self == legacy and legacy.exists():
                legacy.unlink()
            return original(self)

        monkeypatch.setattr(Path, "is_file", gone_then_check)
        with pytest.raises(needles.NeedlesError, match="not a readable regular file"):
            needles.load_needles()
    else:
        monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(legacy))
        assert model_pause.load_policy() == {}

"""Cursor login-probe honesty tests (routing-budget stale-lane fix, #7646).

Root cause: ``probe_cursor_login`` only trusted the CLI's own ``status
--format json`` (``isAuthenticated``), which reflects a different credential
path (``~/.config/cursor/auth.json``) than ``CURSOR_API_KEY`` (env or
``~/.config/cursor-agent/api.key.env``). A driver env with a live
``CURSOR_API_KEY`` — dispatch already resolves and uses this key
independently (see ``CursorAdapter.build_invocation``) — was still reported
NEED_LOGIN whenever the CLI's own session state lagged or errored.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.agent_runtime.adapters import cursor as cursor_mod


def _fake_run(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(stdout=json.dumps(payload), stderr="", returncode=0)


def test_cli_authenticated_true_is_authenticated(monkeypatch):
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)
    monkeypatch.setattr(cursor_mod.subprocess, "run", lambda *a, **k: _fake_run({"isAuthenticated": True}))

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is True
    assert result["login_state"] == "authenticated"


def test_cli_need_login_with_env_api_key_is_authenticated(monkeypatch):
    """Root-cause regression: cursor-agent status can lag a live CURSOR_API_KEY."""
    monkeypatch.setenv("CURSOR_API_KEY", "fixture-cursor-key")
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)
    monkeypatch.setattr(cursor_mod.subprocess, "run", lambda *a, **k: _fake_run({"isAuthenticated": False}))

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is True
    assert result["login_state"] == "authenticated"


def test_cli_need_login_with_key_file_is_authenticated(monkeypatch):
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: "file-fixture-key")
    monkeypatch.setattr(cursor_mod.subprocess, "run", lambda *a, **k: _fake_run({"isAuthenticated": False}))

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is True
    assert result["login_state"] == "authenticated"


def test_cli_need_login_no_key_anywhere_is_need_login(monkeypatch):
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)
    monkeypatch.setattr(cursor_mod.subprocess, "run", lambda *a, **k: _fake_run({"isAuthenticated": False}))

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is False
    assert result["login_state"] == "NEED_LOGIN"


def test_missing_binary_with_env_api_key_is_authenticated(monkeypatch):
    """CLI absent entirely (e.g. a PATH race) must not shadow a live API key."""
    monkeypatch.setenv("CURSOR_API_KEY", "fixture-cursor-key")
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)

    def _raise(*_a, **_k):
        raise FileNotFoundError("cursor-agent not found")

    monkeypatch.setattr(cursor_mod.subprocess, "run", _raise)

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is True
    assert result["login_state"] == "authenticated"
    assert result["error_kind"] == "missing_binary"


def test_missing_binary_no_key_is_need_login(monkeypatch):
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)

    def _raise(*_a, **_k):
        raise FileNotFoundError("cursor-agent not found")

    monkeypatch.setattr(cursor_mod.subprocess, "run", _raise)

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is False
    assert result["login_state"] == "NEED_LOGIN"
    assert result["error_kind"] == "missing_binary"


def test_cursor_cli_binary_resolves_home_local_when_path_empty(tmp_path, monkeypatch):
    """systemd PATH often omits ~/.local/bin; still find cursor-agent there."""
    fake_home = tmp_path / "home"
    fake_bin = fake_home / ".local" / "bin" / "cursor-agent"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PATH", "")

    assert Path(cursor_mod._cursor_cli_binary()) == fake_bin.resolve()


def test_cursor_cli_binary_skips_non_executable_home_bin(tmp_path, monkeypatch):
    """A non-executable ~/.local/bin/cursor-agent must not be selected."""
    fake_home = tmp_path / "home"
    fake_bin = fake_home / ".local" / "bin" / "cursor-agent"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o644)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PATH", "")

    with pytest.raises(cursor_mod.CursorAgentMissingError, match="cursor-agent"):
        cursor_mod._cursor_cli_binary()


def test_permission_error_with_env_api_key_is_authenticated(monkeypatch):
    """PermissionError on the CLI must not crash; env key still authenticates."""
    monkeypatch.setenv("CURSOR_API_KEY", "fixture-cursor-key")
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)

    def _raise(*_a, **_k):
        raise PermissionError("permission denied")

    monkeypatch.setattr(cursor_mod.subprocess, "run", _raise)

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is True
    assert result["login_state"] == "authenticated"
    assert result["error_kind"] is None


def test_permission_error_no_key_is_need_login_permission(monkeypatch):
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)

    def _raise(*_a, **_k):
        raise PermissionError("permission denied")

    monkeypatch.setattr(cursor_mod.subprocess, "run", _raise)

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is False
    assert result["login_state"] == "NEED_LOGIN"
    assert result["error_kind"] == "permission"


def test_path_missing_binary_and_no_key_is_need_login_missing_binary(tmp_path, monkeypatch):
    """Empty PATH, no ~/.local/bin/cursor-agent, no API key → NEED_LOGIN/missing_binary."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)

    result = cursor_mod.probe_cursor_login()
    assert result["is_authenticated"] is False
    assert result["login_state"] == "NEED_LOGIN"
    assert result["error_kind"] == "missing_binary"


def test_probe_cursor_login_reports_grok_build_app_version_and_hides_address(tmp_path, monkeypatch):
    """Defect class (AC-03): Cursor login probe omits Grok Build app/version, spawns extra CLI calls, or leaks email."""
    fixture = Path(__file__).resolve().parent / "fixtures" / "grok" / "status_authenticated_2_0_31.json"
    status_stdout = fixture.read_text(encoding="utf-8")
    host_bin = tmp_path / "downloads" / "agent-host-2.0.31-linux-x86_64"
    host_bin.parent.mkdir(parents=True)
    host_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    host_bin.chmod(0o755)
    alias = tmp_path / "bin" / "cursor-agent"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(host_bin)

    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        assert argv[1:] == ["status", "--format", "json"]
        return SimpleNamespace(stdout=status_stdout, stderr="", returncode=0)

    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr(cursor_mod, "_load_cursor_api_key_from_env_file", lambda: None)
    monkeypatch.setattr(cursor_mod, "_cursor_cli_binary", lambda: str(alias))
    monkeypatch.setattr(cursor_mod.subprocess, "run", fake_run)

    result = cursor_mod.probe_cursor_login()
    rendered = json.dumps(result)
    assert len(calls) == 1
    assert result["app"] == "Grok Build"
    assert result["version"] == "2.0.31"
    assert result["auth_provider"] == "cursor"
    assert result["is_authenticated"] is True
    assert "redacted@example.invalid" not in rendered
    assert "Redacted" not in rendered


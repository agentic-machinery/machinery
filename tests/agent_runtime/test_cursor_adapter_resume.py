from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from lu_machinery.agent_runtime.adapters.cursor import (
    CursorAdapter,
    CursorAgentMissingError,
)


@pytest.fixture
def adapter():
    return CursorAdapter()


def _executable(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)


def test_cursor_adapter_prefers_cursor_agent_over_generic_agent(adapter, tmp_path, monkeypatch):
    """A generic ``agent`` earlier on PATH must not shadow ``cursor-agent``."""
    decoy_dir = tmp_path / "decoy"
    later_dir = tmp_path / "later"
    home = tmp_path / "home"
    _executable(decoy_dir / "agent")
    cursor = later_dir / "cursor-agent"
    _executable(cursor)
    home.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join((str(decoy_dir), str(later_dir))))
    monkeypatch.setenv("HOME", str(home))

    plan = adapter.build_invocation(
        prompt="hello",
        mode="workspace-write",
        cwd=tmp_path,
        model=None,
        task_id="bin-resolve-1",
        session_id=None,
        tool_config=None,
    )

    assert Path(plan.cmd[0]) == cursor.resolve()


def test_cursor_adapter_refuses_generic_agent_when_cursor_agent_is_absent(adapter, tmp_path, monkeypatch):
    """No ``cursor-agent`` means a typed refusal, not a generic ``agent``."""
    decoy_dir = tmp_path / "decoy"
    home = tmp_path / "home"
    _executable(decoy_dir / "agent")
    home.mkdir()
    monkeypatch.setenv("PATH", str(decoy_dir))
    monkeypatch.setenv("HOME", str(home))

    with pytest.raises(CursorAgentMissingError, match="cursor-agent"):
        adapter.build_invocation(
            prompt="hi",
            mode="workspace-write",
            cwd=tmp_path,
            model=None,
            task_id="bin-resolve-2",
            session_id=None,
            tool_config=None,
        )


def test_cursor_adapter_resume_explicit_session(adapter, tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "/usr/local/bin/cursor-agent")

    plan = adapter.build_invocation(
        prompt="hello",
        mode="workspace-write",
        cwd=tmp_path,
        model=None,
        task_id="new-task-1",
        session_id="session-explicit-123",
        tool_config=None,
    )

    # Verify `--resume` and `session-explicit-123` are passed in argv
    idx = plan.cmd.index("--resume")
    assert plan.cmd[idx + 1] == "session-explicit-123"


def test_cursor_adapter_does_not_resume_from_disk(adapter, tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "/usr/local/bin/cursor-agent")

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    session_dir = fake_home / ".grok" / "agent-host" / "sessions" / "session-disk-789"
    session_dir.mkdir(parents=True, exist_ok=True)

    plan = adapter.build_invocation(
        prompt="hello",
        mode="workspace-write",
        cwd=tmp_path,
        model=None,
        task_id="task-disk",
        session_id=None,
        tool_config=None,
    )

    assert "--resume" not in plan.cmd


def test_cursor_adapter_does_not_resume_from_api_usage(adapter, tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "/usr/local/bin/cursor-agent")

    repo_root = Path(__file__).resolve().parents[2]
    usage_dir = repo_root / "batch_state" / "api_usage"
    usage_dir.mkdir(parents=True, exist_ok=True)

    log_file = usage_dir / "usage_cursor-delegate_test.jsonl"
    record = {
        "ts": "2026-05-26T00:00:00Z",
        "agent": "cursor",
        "entrypoint": "delegate",
        "task_id": "task-api-usage",
        "session_id": "session-api-usage-456",
    }

    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")

    try:
        plan = adapter.build_invocation(
            prompt="hello",
            mode="workspace-write",
            cwd=tmp_path,
            model=None,
            task_id="task-api-usage",
            session_id=None,
            tool_config=None,
        )

        assert "--resume" not in plan.cmd
    finally:
        if log_file.exists():
            log_file.unlink()


def test_cursor_adapter_parse_response_session_id_stdout(adapter):
    stdout = '{"type": "message", "role": "assistant", "sessionId": "session-stdout-111", "content": "Done"}'
    res = adapter.parse_response(
        stdout=stdout,
        stderr="",
        returncode=0,
        output_file=None,
    )

    assert res.ok is True
    assert res.session_id == "session-stdout-111"

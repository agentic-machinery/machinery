"""Offline contract tests for ``lu_machinery.ops.clean_start`` (no live model calls)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.ops import clean_start

_ENGLISH_30_WORDS = (
    "one two three four five six seven eight nine ten "
    "eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty "
    "twentyone twentytwo twentythree twentyfour twentyfive twentysix twentyseven twentyeight twentynine thirty"
)


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
        encoding="utf-8",
    )
    return path


def _codex_fixture(
    out_dir: Path,
    *,
    base_instructions: str = "Ви — український автор. Відповідайте лише українською мовою.",
    extra_developer: str | None = None,
    user_prompt: str = "Привітайся одним реченням.",
    tool_description: str | None = None,
    tool_answer: str | None = None,
    assistant_reply: str = "Вітаю!",
) -> Path:
    records: list[dict[str, Any]] = [
        {
            "timestamp": "2026-12-30T14:26:40Z",
            "type": "session_meta",
            "payload": {
                "id": "01a2c758-test-0000-0000-000000000001",
                "cli_version": "0.180.0",
                "base_instructions": {"text": base_instructions},
            },
        }
    ]
    if tool_description is not None:
        records.append(
            {
                "timestamp": "2026-12-30T14:26:40Z",
                "type": "response_item",
                "payload": {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "sources",
                            "description": "",
                            "tools": [
                                {
                                    "type": "function",
                                    "name": "verify_word",
                                    "description": tool_description,
                                }
                            ],
                        }
                    ],
                },
            }
        )
    if extra_developer is not None:
        records.append(
            {
                "timestamp": "2026-12-30T14:26:40Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": extra_developer}],
                },
            }
        )
    records.append(
        {
            "timestamp": "2026-12-30T14:26:41Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": user_prompt}],
            },
        }
    )
    if tool_answer is not None:
        records.append(
            {
                "timestamp": "2026-12-30T14:26:42Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "mcp__sources__verify_word",
                    "arguments": '{"word": "привіт"}',
                },
            }
        )
        records.append(
            {
                "timestamp": "2026-12-30T14:26:43Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": tool_answer,
                },
            }
        )
    records.append(
        {
            "timestamp": "2026-12-30T14:26:44Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": assistant_reply}],
            },
        }
    )
    records.append(
        {
            "timestamp": "2026-12-30T14:26:45Z",
            "type": "token_usage_record",
            "payload": {"usage": {"input_tokens": 2753, "output_tokens": 14}},
        }
    )
    rollout = _write_jsonl(
        out_dir / "codex-home" / "sessions" / "2026" / "12" / "30" / "rollout-test.jsonl",
        records,
    )
    (out_dir / "clean_start_meta.json").write_text(
        json.dumps({"role": "writer", "cli": "codex", "session_record": str(rollout.relative_to(out_dir))}),
        encoding="utf-8",
    )
    return rollout


def _agy_fixture(
    out_dir: Path,
    *,
    user_content: str = "Привітайся одним реченням.",
    system_message: str | None = None,
    tool_answer: str | None = None,
    assistant_reply: str = "Вітаю!",
) -> Path:
    records: list[dict[str, Any]] = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": user_content,
        }
    ]
    if system_message is not None:
        records.append(
            {
                "step_index": 1,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": system_message,
            }
        )
    if tool_answer is not None:
        records.append(
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-neon-high",
                "input_tokens": 2647,
                "output_tokens": 40,
                "tool_calls": [
                    {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "sources", "ToolName": "verify_word", "Arguments": {"word": "привіт"}},
                    }
                ],
            }
        )
        records.append(
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "content": tool_answer,
            }
        )
    records.append(
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "model": "gemini-4-neon-high",
            "input_tokens": 2607,
            "output_tokens": 25,
            "content": assistant_reply,
        }
    )
    transcript = _write_jsonl(
        out_dir
        / "agy-home"
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / "conv-test"
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl",
        records,
    )
    (out_dir / "clean_start_meta.json").write_text(
        json.dumps({"role": "reviewer", "cli": "agy", "session_record": str(transcript.relative_to(out_dir))}),
        encoding="utf-8",
    )
    return transcript


def test_codex_ukrainian_with_only_english_tool_text_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A Ukrainian Codex session passes when English > 20 words appears only in tool descriptions and tool answers."""
    _codex_fixture(
        tmp_path,
        tool_description=_ENGLISH_30_WORDS,
        tool_answer=f"VESUM dictionary entry: {_ENGLISH_30_WORDS}",
        assistant_reply=_ENGLISH_30_WORDS,  # model output is not received input
    )

    rc = clean_start.main(["count", "--out", str(tmp_path), "--language", "uk"])
    out = capsys.readouterr().out

    assert rc == 0
    report = clean_start.count_session(tmp_path)
    blocks = [row.block for row in report.rows]
    assert "basic instructions" in blocks
    assert "user message" in blocks
    assert "tool description" in blocks
    assert "tool answer" in blocks
    # Tool descriptions and tool answers are separate rows, and top-level/MCP schemas stay "not visible".
    hidden_mcp = [r for r in report.rows if r.block == "tool descriptions (MCP / top-level)"]
    assert len(hidden_mcp) == 1
    assert hidden_mcp[0].visible is False
    assert hidden_mcp[0].uk_words is None and hidden_mcp[0].en_words is None
    assert "not visible" in out


def test_codex_ukrainian_with_30_english_words_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A Ukrainian Codex session fails with non-zero exit when a non-tool block has 30 English words."""
    _codex_fixture(tmp_path, extra_developer=_ENGLISH_30_WORDS)

    rc_uk = clean_start.main(["count", "--out", str(tmp_path), "--language", "uk"])
    out_uk = capsys.readouterr().out
    rc_en = clean_start.main(["count", "--out", str(tmp_path), "--language", "en"])
    capsys.readouterr()

    assert rc_uk == 1
    assert rc_en == 0
    assert "| developer message" in out_uk
    assert "| 30" in out_uk


def test_agy_ukrainian_with_only_english_tool_answer_passes_and_marks_unrecorded_not_visible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An AGY Ukrainian session passes when only tool answers are English, and marks omitted blocks 'not visible'."""
    _agy_fixture(
        tmp_path,
        tool_answer=f"Dictionary lookup result: {_ENGLISH_30_WORDS}",
        assistant_reply=_ENGLISH_30_WORDS,
    )

    rc = clean_start.main(["count", "--out", str(tmp_path), "--language", "uk"])
    out = capsys.readouterr().out

    assert rc == 0
    report = clean_start.count_session(tmp_path)
    by_block = {row.block: row for row in report.rows}
    assert by_block["basic instructions"].visible is False
    assert by_block["basic instructions"].uk_words is None
    assert by_block["basic instructions"].en_words is None
    assert by_block["tool descriptions"].visible is False
    assert by_block["tool descriptions"].uk_words is None
    assert by_block["tool descriptions"].en_words is None
    assert by_block["tool answer"].is_tool is True
    assert (by_block["tool answer"].en_words or 0) >= 30
    assert by_block["user message"].is_tool is False
    assert report.input_tokens == 2647
    # Ensure omitted AGY blocks print "not visible", never 0.
    for line in out.splitlines():
        if line.startswith("| basic instructions ") or line.startswith("| tool descriptions "):
            cells = [c.strip() for c in line.strip("|").split("|")]
            assert cells[2] == "not visible"
            assert cells[3] == "not visible"


def test_agy_ukrainian_with_30_english_words_in_user_block_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An AGY Ukrainian session fails when a non-tool message carries 30 English words."""
    _agy_fixture(
        tmp_path,
        user_content=f"<USER_REQUEST>\nПривіт.\n</USER_REQUEST>\n<USER_SETTINGS_CHANGE>\n{_ENGLISH_30_WORDS}\n</USER_SETTINGS_CHANGE>",
    )

    rc = clean_start.main(["count", "--out", str(tmp_path), "--language", "uk"])
    out = capsys.readouterr().out

    assert rc == 1
    assert "user message" in out


def test_session_with_one_english_word_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Zero English words pass under --language uk; even a single English word in a non-tool block is refused."""
    out_ok = tmp_path / "ok0"
    out_one = tmp_path / "bad1"
    _codex_fixture(out_ok)
    _codex_fixture(out_one, extra_developer="Примітка: hello")

    assert clean_start.main(["count", "--out", str(out_ok), "--language", "uk"]) == 0
    capsys.readouterr()

    rc = clean_start.main(["count", "--out", str(out_one), "--language", "uk"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "developer message" in captured.err
    assert "hello" in captured.err


def test_allow_rest_requires_verbatim_match(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """--allow-rest permits an exact verbatim English block and refuses any single unallowed word."""
    unremovable = "Fixed wrapper text from CLI."
    _codex_fixture(tmp_path, extra_developer=unremovable)

    allow_exact = tmp_path / "allow_exact.txt"
    allow_exact.write_text(unremovable + "\n", encoding="utf-8")
    assert clean_start.main(["count", "--out", str(tmp_path), "--language", "uk", "--allow-rest", str(allow_exact)]) == 0
    capsys.readouterr()

    allow_mismatch = tmp_path / "allow_mismatch.txt"
    allow_mismatch.write_text("Fixed wrapper text from other CLI.\n", encoding="utf-8")
    rc = clean_start.main(["count", "--out", str(tmp_path), "--language", "uk", "--allow-rest", str(allow_mismatch)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "developer message" in err


def test_run_language_uk_preflight_refuses_one_english_word_before_real_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """run --language uk runs a canary Ukrainian sentence first and aborts before the real prompt if any English leaks."""
    set_dir = tmp_path / "set"
    set_dir.mkdir()
    (set_dir / "instructions.md").write_text("Інструкція.\n", encoding="utf-8")
    (set_dir / "prompt.md").write_text("Справжнє завдання.\n", encoding="utf-8")

    real_codex_home = tmp_path / "real-codex"
    real_codex_home.mkdir()
    (real_codex_home / "auth.json").write_text('{"token":"placeholder"}\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(real_codex_home))

    fake_server = tmp_path / "server.py"
    fake_server.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(clean_start, "_sources_launch", lambda: (Path("/usr/bin/python3"), fake_server))
    monkeypatch.setattr(clean_start, "sources_tool_sets", lambda _srv: (("verify_word",), ()))
    monkeypatch.setattr(clean_start, "probe_mcp_tools", lambda _srv: [{"name": "verify_word", "description": "Check word", "inputSchema": {}}])
    monkeypatch.setattr(clean_start.shutil, "which", lambda name: f"/usr/bin/{name}")

    seen_prompts: list[str] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["mcp", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='[{"name":"sources"}]', stderr="")
        seen_prompts.append(kwargs["input"])
        codex_home = Path(kwargs["env"]["CODEX_HOME"])
        _write_jsonl(
            codex_home / "sessions" / "2026" / "12" / "30" / "rollout-sim.jsonl",
            [
                {"type": "session_meta", "payload": {"base_instructions": {"text": "Інструкція."}}},
                {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"text": "leaked"}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": kwargs["input"]}]}},
            ],
        )
        Path(cmd[cmd.index("-o") + 1]).write_text("Привіт!\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(clean_start.subprocess, "run", fake_run)

    out_dir = tmp_path / "out-refused"
    rc = clean_start.main(["run", "--role", "writer", "--set", str(set_dir), "--out", str(out_dir), "--language", "uk"])
    err = capsys.readouterr().err

    assert rc == 1
    assert len(seen_prompts) == 1  # only the canary ran; real prompt never started
    assert "Справжнє завдання." not in seen_prompts[0]
    assert "leaked" in err
    assert "developer message" in err
    assert not (out_dir / "clean_start_meta.json").exists()


def test_preview_is_capped_at_80_chars_and_single_line(tmp_path: Path) -> None:
    """Table previews flatten whitespace and never exceed 80 characters."""
    long_text = "Слово " * 30 + "\nдругий рядок"
    _codex_fixture(tmp_path, user_prompt=long_text)

    report = clean_start.count_session(tmp_path)
    user_row = next(r for r in report.rows if r.block == "user message")
    assert "\n" not in user_row.preview
    assert len(user_row.preview) == 80


def test_run_writer_builds_isolated_home_symlinks_auth_and_uses_message_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_writer isolates CODEX_HOME, strips skills/multi-agent/hooks, symlinks auth with NO_RENEWAL_ENV, and unlinks auth."""
    set_dir = tmp_path / "set"
    set_dir.mkdir()
    (set_dir / "instructions.md").write_text("Інструкція тесту.\n", encoding="utf-8")
    (set_dir / "prompt.md").write_text("Оригінальний промпт.\n", encoding="utf-8")
    msg_file = tmp_path / "override.txt"
    msg_file.write_text("Тестове повідомлення.\n", encoding="utf-8")

    real_codex_home = tmp_path / "real-codex"
    real_codex_home.mkdir()
    real_auth = real_codex_home / "auth.json"
    real_auth.write_text('{"token":"placeholder"}\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(real_codex_home))

    fake_server = tmp_path / "server.py"
    fake_server.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(clean_start, "_sources_launch", lambda: (Path("/usr/bin/python3"), fake_server))
    monkeypatch.setattr(clean_start, "sources_tool_sets", lambda _srv: (("verify_word",), ("query_wikipedia",)))
    monkeypatch.setattr(clean_start, "probe_mcp_tools", lambda _srv: [{"name": "verify_word", "description": "Check word", "inputSchema": {}}])
    monkeypatch.setattr(clean_start.shutil, "which", lambda name: f"/usr/bin/{name}")

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["mcp", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='[{"name":"sources"}]', stderr="")
        codex_home = Path(kwargs["env"]["CODEX_HOME"])
        auth_link = codex_home / "auth.json"
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kwargs["env"])
        captured["input"] = kwargs["input"]
        captured["cwd"] = Path(kwargs["cwd"])
        captured["auth_is_symlink"] = auth_link.is_symlink()
        captured["auth_target"] = auth_link.resolve()
        captured["work_entries"] = list(captured["cwd"].iterdir())
        # Simulate rollout + response written by codex exec.
        rollout = _write_jsonl(
            codex_home / "sessions" / "2026" / "12" / "30" / "rollout-sim.jsonl",
            [
                {"type": "session_meta", "payload": {"base_instructions": {"text": "Інструкція тесту."}}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": kwargs["input"]}]}},
            ],
        )
        captured["rollout"] = rollout
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text("Привіт!\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"turn.completed"}\n', stderr="")

    monkeypatch.setattr(clean_start.subprocess, "run", fake_run)

    out_dir = tmp_path / "out"
    rc = clean_start.main(
        ["run", "--role", "writer", "--set", str(set_dir), "--out", str(out_dir), "--message", str(msg_file)]
    )

    assert rc == 0
    assert captured["input"] == "Тестове повідомлення.\n"
    assert captured["auth_is_symlink"] is True
    assert captured["auth_target"] == real_auth.resolve()
    assert not (out_dir / "codex-home" / "auth.json").exists()
    assert not (out_dir / "codex-home" / "auth.json").is_symlink()
    assert captured["env"]["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] == "disabled:no-renewal"
    assert captured["work_entries"] == []
    assert "--no-subagents" in captured["cmd"]
    assert "--no-read-memories" in captured["cmd"]
    assert "skip_host_skill_discovery" in captured["cmd"]
    assert "multi_agent_v2" in captured["cmd"]
    config_toml = (out_dir / "codex-home" / "config.toml").read_text(encoding="utf-8")
    assert "[skills.bundled]\nenabled = false" in config_toml
    assert 'approval_policy = "never"' in config_toml
    assert "project_doc_max_bytes = 0" in config_toml
    assert "include_permissions_instructions = false" in config_toml
    assert "include_environment_context = false" in config_toml
    assert "include_environment_context_time = false" in config_toml
    assert "include_collaboration_mode_instructions = false" in config_toml
    assert "include_apps_instructions = false" in config_toml
    assert "[mcp_servers.sources]" in config_toml
    assert "query_wikipedia" not in config_toml


def test_run_reviewer_builds_isolated_agy_home_without_hooks_and_symlinks_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_reviewer isolates AGY HOME/AGY_APP_DATA_DIR, disables skills/tools via clean.md, omits hooks, and symlinks token."""
    set_dir = tmp_path / "set"
    set_dir.mkdir()
    (set_dir / "instructions.md").write_text("Ви — український рецензент.\n", encoding="utf-8")
    (set_dir / "prompt.md").write_text("Привітайся одним реченням.\n", encoding="utf-8")

    real_app_data = tmp_path / "real-agy-app-data"
    real_app_data.mkdir()
    real_token = real_app_data / "antigravity-oauth-token"
    real_token.write_text("token-placeholder\n", encoding="utf-8")
    monkeypatch.setenv("AGY_APP_DATA_DIR", str(real_app_data))

    fake_server = tmp_path / "server.py"
    fake_server.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(clean_start, "_sources_launch", lambda: (Path("/usr/bin/python3"), fake_server))
    monkeypatch.setattr(clean_start, "sources_tool_sets", lambda _srv: (("verify_word",), ("query_wikipedia",)))
    monkeypatch.setattr(clean_start, "probe_mcp_tools", lambda _srv: [{"name": "verify_word", "description": "Check word", "inputSchema": {}}])
    monkeypatch.setattr(clean_start.shutil, "which", lambda name: f"/usr/bin/{name}")

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["mcp", "list"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="NAME     TYPE   STATUS   COMMAND/URL\nsources  stdio  enabled  /usr/bin/env\n", stderr=""
            )
        app_data = Path(kwargs["env"]["AGY_APP_DATA_DIR"])
        tok_link = app_data / "antigravity-oauth-token"
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kwargs["env"])
        captured["token_is_symlink"] = tok_link.is_symlink()
        captured["token_target"] = tok_link.resolve()
        _write_jsonl(
            app_data / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript_full.jsonl",
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Привітайся одним реченням."},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "input_tokens": 2600, "content": "Привіт!"},
            ],
        )
        return subprocess.CompletedProcess(
            cmd, 0, stdout='{"event":"result","result":{"status":"SUCCESS","response":"Привіт!"}}\n', stderr=""
        )

    monkeypatch.setattr(clean_start.subprocess, "run", fake_run)

    out_dir = tmp_path / "out-agy"
    rc = clean_start.main(["run", "--role", "reviewer", "--set", str(set_dir), "--out", str(out_dir)])

    assert rc == 0
    assert captured["token_is_symlink"] is True
    assert captured["token_target"] == real_token.resolve()
    scoped_app_data = out_dir / "agy-home" / ".gemini" / "antigravity-cli"
    assert not (scoped_app_data / "antigravity-oauth-token").exists()
    assert not (scoped_app_data / "antigravity-oauth-token").is_symlink()
    assert not (out_dir / "agy-home" / ".gemini" / "config" / "hooks.json").exists()
    assert "--no-server" in captured["cmd"]
    assert "--disable-slash-commands" in captured["cmd"]
    assert "--sandbox" in captured["cmd"]
    assert "--agent" in captured["cmd"]
    agent_md = (out_dir / "agy-home" / ".gemini" / "config" / "agents" / "clean.md").read_text(encoding="utf-8")
    assert "tools: []" in agent_md
    assert "skills: []" in agent_md
    assert "Ви — український рецензент." in agent_md
    settings = json.loads((scoped_app_data / "settings.json").read_text(encoding="utf-8"))
    assert "mcp(sources/verify_word)" in settings["permissions"]["allow"]
    assert "command(*)" in settings["permissions"]["deny"]
    assert "write_file(*)" in settings["permissions"]["deny"]
    assert "mcp(sources/query_wikipedia)" in settings["permissions"]["deny"]


def test_run_writer_files_timeout_and_tools_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--files stages files read-only and enables file reading; --tools uses sources_layer under the declared server name; --timeout defaults to 3000."""
    set_dir = tmp_path / "set"
    set_dir.mkdir()
    (set_dir / "instructions.md").write_text("Інструкція.\n", encoding="utf-8")
    (set_dir / "prompt.md").write_text("Прочитай файл.\n", encoding="utf-8")

    files_dir = tmp_path / "inputs"
    files_dir.mkdir()
    (files_dir / "draft.md").write_text("Текст уроку.\n", encoding="utf-8")

    tools_file = tmp_path / "uk_tools.yaml"
    tools_file.write_text("server_name: slovnyk\ntools:\n  - perevir_slovo\n", encoding="utf-8")

    real_codex_home = tmp_path / "real-codex"
    real_codex_home.mkdir()
    (real_codex_home / "auth.json").write_text('{"token":"placeholder"}\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(real_codex_home))
    monkeypatch.setattr(clean_start, "probe_mcp_tools", lambda _srv: [{"name": "perevir_slovo", "description": "Перевірка слова.", "inputSchema": {"type": "object", "properties": {"slovo": {"type": "string", "description": "Слово"}}}}])
    monkeypatch.setattr(clean_start.shutil, "which", lambda name: f"/usr/bin/{name}")

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["mcp", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='[{"name":"slovnyk"}]', stderr="")
        captured["cmd"] = list(cmd)
        captured["timeout"] = kwargs["timeout"]
        captured["cwd"] = Path(kwargs["cwd"])
        codex_home = Path(kwargs["env"]["CODEX_HOME"])
        _write_jsonl(
            codex_home / "sessions" / "2026" / "12" / "30" / "rollout-sim.jsonl",
            [
                {"type": "session_meta", "payload": {"base_instructions": {"text": "Інструкція."}}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": kwargs["input"]}]}},
                {"type": "response_item", "payload": {"type": "function_call", "call_id": "c1", "name": "exec_command"}},
                {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "Текст уроку."}},
            ],
        )
        Path(cmd[cmd.index("-o") + 1]).write_text("Готово.\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(clean_start.subprocess, "run", fake_run)

    out_dir = tmp_path / "out-files-tools"
    rc = clean_start.main(
        [
            "run",
            "--role",
            "writer",
            "--set",
            str(set_dir),
            "--out",
            str(out_dir),
            "--files",
            str(files_dir),
            "--tools",
            str(tools_file),
        ]
    )

    assert rc == 0
    assert captured["timeout"] == 3000
    assert (out_dir / "work" / "draft.md").read_text(encoding="utf-8") == "Текст уроку.\n"
    # With --files, shell_tool/unified_exec/code_mode_host stay enabled under read-only sandbox so the agent can read files.
    assert "shell_tool" not in captured["cmd"]
    assert "unified_exec" not in captured["cmd"]
    assert "code_mode_host" not in captured["cmd"]
    config_toml = (out_dir / "codex-home" / "config.toml").read_text(encoding="utf-8")
    assert "[mcp_servers.slovnyk]" in config_toml
    assert "lu_machinery.ops.sources_layer" in config_toml
    assert "--names" in config_toml and "cyrillic" in config_toml
    assert str(tools_file.resolve()) in config_toml
    assert "[mcp_servers.sources]" not in config_toml
    report = clean_start.count_session(out_dir)
    assert any(r.block == "file read" and r.uk_words == 2 for r in report.rows)


def test_run_reviewer_files_and_tools_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reviewer with --files grants read_file on work dir and --add-dir; --tools replaces sources with sources_layer."""
    set_dir = tmp_path / "set"
    set_dir.mkdir()
    (set_dir / "instructions.md").write_text("Рецензент.\n", encoding="utf-8")
    (set_dir / "prompt.md").write_text("Перевір файл.\n", encoding="utf-8")

    files_dir = tmp_path / "inputs"
    files_dir.mkdir()
    (files_dir / "lesson.md").write_text("Зміст уроку.\n", encoding="utf-8")

    tools_file = tmp_path / "tools.json"
    tools_file.write_text('{"server": "dovidnyk", "tools": ["slovo"]}\n', encoding="utf-8")

    real_app_data = tmp_path / "real-agy"
    real_app_data.mkdir()
    (real_app_data / "antigravity-oauth-token").write_text("tok\n", encoding="utf-8")
    monkeypatch.setenv("AGY_APP_DATA_DIR", str(real_app_data))
    monkeypatch.setattr(clean_start, "probe_mcp_tools", lambda _srv: [{"name": "slovo", "description": "Пошук слова.", "inputSchema": {}}])
    monkeypatch.setattr(clean_start.shutil, "which", lambda name: f"/usr/bin/{name}")

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["mcp", "list"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="NAME      TYPE   STATUS   COMMAND/URL\ndovidnyk  stdio  enabled  /usr/bin/env\n", stderr=""
            )
        captured["cmd"] = list(cmd)
        captured["timeout"] = kwargs["timeout"]
        app_data = Path(kwargs["env"]["AGY_APP_DATA_DIR"])
        _write_jsonl(
            app_data / "brain" / "conv-2" / ".system_generated" / "logs" / "transcript_full.jsonl",
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Перевір файл."},
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "input_tokens": 2600,
                    "tool_calls": [{"name": "read_file", "args": {"Path": "lesson.md"}}],
                },
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": "Зміст уроку."},
                {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Добре."},
            ],
        )
        return subprocess.CompletedProcess(
            cmd, 0, stdout='{"event":"result","result":{"status":"SUCCESS","response":"Добре."}}\n', stderr=""
        )

    monkeypatch.setattr(clean_start.subprocess, "run", fake_run)

    out_dir = tmp_path / "out-agy-files"
    rc = clean_start.main(
        [
            "run",
            "--role",
            "reviewer",
            "--set",
            str(set_dir),
            "--out",
            str(out_dir),
            "--files",
            str(files_dir),
            "--tools",
            str(tools_file),
            "--timeout",
            "600",
        ]
    )

    assert rc == 0
    assert "--add-dir" in captured["cmd"]
    assert "600s" in captured["cmd"]
    assert (out_dir / "work" / "lesson.md").read_text(encoding="utf-8") == "Зміст уроку.\n"
    mcp_cfg = json.loads((out_dir / "agy-home" / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert list(mcp_cfg["mcpServers"]) == ["dovidnyk"]
    assert "lu_machinery.ops.sources_layer" in mcp_cfg["mcpServers"]["dovidnyk"]["args"]
    assert "--names" in mcp_cfg["mcpServers"]["dovidnyk"]["args"]
    assert "latin" in mcp_cfg["mcpServers"]["dovidnyk"]["args"]
    agent_md = (out_dir / "agy-home" / ".gemini" / "config" / "agents" / "clean.md").read_text(encoding="utf-8")
    assert "- read_file" in agent_md
    settings = json.loads(
        (out_dir / "agy-home" / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8")
    )
    assert f"read_file({(out_dir / 'work').resolve()})" in settings["permissions"]["allow"]
    assert "mcp(dovidnyk/slovo)" in settings["permissions"]["allow"]
    report = clean_start.count_session(out_dir)
    assert any(r.block == "file read" and r.uk_words == 2 for r in report.rows)


def test_probe_mcp_tools_records_sent_as_tool_description_with_parameters(tmp_path: Path) -> None:
    """probe_mcp_tools queries the stdio MCP server via tools/list and count reports 'sent as tool description' with parameter words."""
    stub = tmp_path / "stub_mcp.py"
    stub.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'protocolVersion': '2024-11-05', 'capabilities': {}}}), flush=True)\n"
        "    elif req.get('method') == 'tools/list':\n"
        "        tools = [\n"
        "            {'name': 'slovo', 'description': 'Перевірити слово у словнику.', 'inputSchema': {'type': 'object', 'required': ['word'], 'properties': {'word': {'type': 'string', 'description': 'Ukrainian word to verify'}}}},\n"
        "            {'name': 'blocked_writer', 'description': 'Should be filtered out', 'inputSchema': {}},\n"
        "        ]\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'tools': tools}}), flush=True)\n",
        encoding="utf-8",
    )
    import sys as _sys

    spec = clean_start._McpServerSpec(
        name="slovnyk",
        command=_sys.executable,
        args=(str(stub),),
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
        allowed_tools=("slovo",),
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _codex_fixture(out_dir)
    clean_start._write_tool_descriptions(out_dir, spec)

    report = clean_start.count_session(out_dir)
    sent = [r for r in report.rows if r.block == "sent as tool description"]
    assert len(sent) == 1
    assert sent[0].origin == "slovnyk/slovo"
    assert sent[0].is_tool is True
    assert sent[0].visible is True
    assert (sent[0].uk_words or 0) == 4  # Перевірити слово у словнику
    assert (sent[0].en_words or 0) >= 6  # slovnyk, slovo, parameters, word, string, required, Ukrainian, word, to, verify
    assert report.tool_descriptions_source is not None
    assert "tools/list" in report.tool_descriptions_source
    # Because tool descriptions came from the server, no opaque MCP placeholder remains.
    assert not any(r.block == "tool descriptions (MCP / top-level)" for r in report.rows)
    # Tool descriptions do not fail --language uk.
    assert clean_start.main(["count", "--out", str(out_dir), "--language", "uk"]) == 0


def test_page_renders_complete_session_hidden_disclosure_and_every_english_word(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """page --out builds one phone-readable HTML file with hidden-limits banner, session timeline, and every English word marked by kind."""
    rollout = _write_jsonl(
        tmp_path / "codex-home" / "sessions" / "2026" / "12" / "30" / "rollout-page.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {"base_instructions": {"text": "Ви — український автор. <script>alert(1)</script>"}},
            },
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"text": "Прочитай чернетку."}]},
            },
            {
                "type": "response_item",
                "payload": {"type": "reasoning", "summary": [{"text": "Перевіряю файл."}], "encrypted_content": "abc"},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "exec_command",
                    "arguments": '{"cmd": "cat lesson_draft.md"}',
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "c1", "output": "Текст із файлу."},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "call_id": "c2",
                    "name": "mcp__sources__verify_word",
                    "arguments": '{"word": "привіт"}',
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "c2", "output": "VESUM match: привіт"},
            },
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "assistant", "content": [{"text": "Готово, перевірено!"}]},
            },
            {"type": "token_usage_record", "payload": {"usage": {"input_tokens": 2580}}},
        ],
    )
    (tmp_path / "clean_start_meta.json").write_text(
        json.dumps(
            {
                "role": "writer",
                "cli": "codex",
                "model": "gpt-6.3-astra",
                "effort": "high",
                "files_staged": ["lesson_draft.md"],
                "session_record": str(rollout.relative_to(tmp_path)),
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "tool_descriptions.json").write_text(
        json.dumps(
            {
                "source": "Queried directly from the stdio MCP server 'sources' via JSON-RPC tools/list.",
                "server_name": "sources",
                "tools": [
                    {
                        "name": "verify_word",
                        "description": "Verify word in VESUM.",
                        "inputSchema": {"type": "object", "properties": {"word": {"type": "string"}}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    rc = clean_start.main(["page", "--out", str(tmp_path)])
    printed = capsys.readouterr().out.strip()

    assert rc == 0
    page_path = Path(printed)
    assert page_path == (tmp_path / "session_proof.html").resolve()
    html_text = page_path.read_text(encoding="utf-8")

    # Mobile-friendly, script-free, XSS-escaped single HTML document.
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in html_text
    assert "<script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    # Open disclosure at top + tool-descriptions provenance.
    assert "What this page cannot see" in html_text
    assert "model maker" in html_text
    assert "Encrypted reasoning present" in html_text
    assert "JSON-RPC tools/list" in html_text
    # Complete session sections: received, looked up, thoughts, answer.
    assert "1. What the agent received" in html_text
    assert "2. What it looked up" in html_text
    assert "3. What it wrote to itself" in html_text
    assert "4. Its answer" in html_text
    assert "Перевіряю файл." in html_text
    assert "Готово, перевірено!" in html_text
    # Every English word listed with explicit category badges (file name, command, tool name, tool answer).
    assert "file name" in html_text
    assert "lesson_draft" in html_text
    assert "command" in html_text
    assert "<code>cat</code>" in html_text
    assert "tool name" in html_text
    assert "<code>verify</code>" in html_text
    assert "<code>word</code>" in html_text
    assert "sources/verify_word" in html_text
    assert "<code>VESUM</code>" in html_text




"""Tests for lu_machinery.ops.clean_start (isolated Codex writer, AGY reviewer, count, page, Roman numerals)."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.ops import clean_start


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")


def _write_set(base: Path, *, instructions: str = "Ти — український автор.", prompt: str = "Напиши речення.") -> Path:
    set_dir = base / "set"
    set_dir.mkdir(parents=True, exist_ok=True)
    (set_dir / "instructions.md").write_text(instructions + "\n", encoding="utf-8")
    (set_dir / "prompt.md").write_text(prompt + "\n", encoding="utf-8")
    return set_dir


def _write_tools_table(
    path: Path,
    *,
    server: str = "словник",
    old_name: str = "verify_word",
    new_name: str = "перевірити_слово",
    desc: str = "Перевіряє українську словоформу.",
    param_old: str = "word",
    param_new: str = "слово",
    param_desc: str = "Українська словоформа.",
) -> Path:
    path.write_text(
        json.dumps(
            {
                "server": server,
                "tools": [
                    {
                        "old_name": old_name,
                        "new_name": new_name,
                        "description": desc,
                        "parameters": {param_old: {"new_name": param_new, "description": param_desc}},
                        "labels": {"status": "стан", "ok": "добре"},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _post_fake_codex_request(codex_home: Path, body: dict[str, Any], env: Mapping[str, str]) -> bytes | None:
    cfg = (codex_home / "config.toml").read_text(encoding="utf-8")
    for line in cfg.splitlines():
        if line.strip().startswith("base_url = "):
            url = json.loads(line.split("=", 1)[1].strip())
            parts = urlsplit(url)
            with contextlib.closing(http.client.HTTPConnection(parts.netloc, timeout=5)) as conn:
                conn.request(
                    "POST",
                    f"{parts.path}/responses",
                    body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {env.get(clean_start._RECORDER_ENV_KEY, '')}",
                    },
                )
                resp = conn.getresponse()
                assert resp.status == 200
                return resp.read()
    return None


class _FakeUpstreamClient:
    def __init__(self, tools: list[dict[str, Any]] | None = None) -> None:
        self.tools = tools or [
            {
                "name": "verify_word",
                "description": "Verify word in VESUM.",
                "inputSchema": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]},
            },
            {
                "name": "verify_stress",
                "description": "Verify stress in dictionary.",
                "inputSchema": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]},
            },
        ]
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self.tools)

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append((name, dict(arguments)))
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps({"status": "ok", "word": arguments.get("word", "")}, ensure_ascii=False)}], "isError": False},
        }

    def close(self) -> None:
        return None


def _patch_dynamic_bridge(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tools: list[dict[str, Any]] | None = None,
    readers: tuple[str, ...] = ("verify_word", "verify_stress"),
) -> _FakeUpstreamClient:
    fake = _FakeUpstreamClient(tools=tools)
    orig_init = clean_start._DynamicToolBridge.__init__

    def _patched_init(self: clean_start._DynamicToolBridge, **kwargs: Any) -> None:
        kwargs.setdefault("upstream", fake)
        orig_init(self, **kwargs)

    monkeypatch.setattr(clean_start._DynamicToolBridge, "__init__", _patched_init)
    monkeypatch.setattr(clean_start, "_sources_launch", lambda: (Path("/fake/python"), Path("/fake/sources.py")))
    monkeypatch.setattr(clean_start, "sources_tool_sets", lambda _p: (readers, ("write_entry",)))
    return fake


def _fake_app_result(answer: str = "Готово.", events: tuple[dict[str, Any], ...] = ()) -> clean_start._AppServerRunResult:
    return clean_start._AppServerRunResult(
        events=events, final_answer=answer, turn_status="completed", turn_error=None, stderr="", returncode=0, thread_id="thr_1", turn_id="turn_1"
    )


def _agy_fixture(
    out_dir: Path,
    *,
    user_text: str,
    tool_answer: str = "Valid lemma found in VESUM database.",
    thought: str = "Перевіряю слово у словнику.",
    answer: str = "Перевірка завершена.",
) -> Path:
    transcript = out_dir / "agy-home" / ".gemini" / "antigravity-cli" / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript_full.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "USER_INPUT", "source": "USER", "content": user_text},
            {
                "type": "PLANNER_RESPONSE",
                "input_tokens": 120,
                "thought": thought,
                "content": "",
                "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": "sources", "ToolName": "verify_word", "Arguments": {"word": "хата"}}}],
            },
            {"type": "MCP_TOOL", "tool_name": "sources/verify_word", "content": tool_answer},
            {"type": "PLANNER_RESPONSE", "content": answer, "tool_calls": []},
        ],
    )
    (out_dir / "clean_start_meta.json").write_text(
        json.dumps({"role": "reviewer", "cli": "agy", "model": "gemini-test", "session_record": str(transcript.relative_to(out_dir))}),
        encoding="utf-8",
    )
    return out_dir


def test_roman_numerals_count_as_numbers_not_english_while_mix_and_civil_stay_english(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Valid uppercase Roman numerals (XIX, II, I, V) are not English in count, refusal, or page; MIX, CIVIL, lowercase, and homoglyphs stay English."""
    assert clean_start.word_counts("У XIX столітті Петро I видав том II, главу V і XIX-го видання.")[1] == 0
    assert clean_start.word_counts("MIX і CIVIL та xix і ii та I'm та Iсторія.")[1] == 6

    ok_dir = tmp_path / "req-roman-ok"
    ok_dir.mkdir()
    (ok_dir / "request_body.json").write_text(
        json.dumps(
            {
                "input": [
                    {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Пиши про XIX століття."}]},
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Петро I і том II та глава V."}]},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert clean_start.find_english_violations(clean_start.count_session(ok_dir)) == []
    assert clean_start.main(["count", "--out", str(ok_dir), "--language", "uk"]) == 0
    capsys.readouterr()

    page_html = clean_start.render_session_page(ok_dir)
    assert "Zero English words" in page_html
    assert "Roman numerals counted as numbers: 4" in page_html

    bad_dir = tmp_path / "req-roman-bad"
    bad_dir.mkdir()
    (bad_dir / "request_body.json").write_text(
        json.dumps({"input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Перевір MIX і CIVIL."}]}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    violations = clean_start.find_english_violations(clean_start.count_session(bad_dir))
    assert len(violations) == 1 and violations[0].words == ("MIX", "CIVIL")
    assert clean_start.main(["count", "--out", str(bad_dir), "--language", "uk"]) == 1
    capsys.readouterr()


def test_zero_english_gate_allow_rest_and_agy_not_visible_blocks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """One English word in non-tool text fails --language uk; --allow-rest requires verbatim match; AGY marks omitted blocks not visible and ignores English in tool answers."""
    ok_agy = _agy_fixture(tmp_path / "agy-ok", user_text="Перевір український урок.")
    assert clean_start.main(["count", "--out", str(ok_agy), "--language", "uk"]) == 0
    out = capsys.readouterr().out
    assert "not visible" in out and "Remaining Latin words in tool answers" in out

    one_en = tmp_path / "req-one-en"
    one_en.mkdir()
    (one_en / "request_body.json").write_text(
        json.dumps({"input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Перевір блок: Allowed header\nExtra word."}]}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert clean_start.main(["count", "--out", str(one_en), "--language", "uk"]) == 1
    capsys.readouterr()

    allow_file = tmp_path / "allow.txt"
    allow_file.write_text("Allowed header\n---\nExtra word.\n", encoding="utf-8")
    assert clean_start.main(["count", "--out", str(one_en), "--language", "uk", "--allow-rest", str(allow_file)]) == 0
    capsys.readouterr()

    allow_partial = tmp_path / "allow-partial.txt"
    allow_partial.write_text("Allowed header\n", encoding="utf-8")
    assert clean_start.main(["count", "--out", str(one_en), "--language", "uk", "--allow-rest", str(allow_partial)]) == 1
    assert "Extra" in capsys.readouterr().err


def test_kmu_2010_latin_tool_name_with_cyrillic_prefix_passes_while_english_schema_fails(tmp_path: Path) -> None:
    """KMU-2010 Latin wire names paired with '<cyrillic>: ' count EN=0; arbitrary Latin names or English params fail."""
    req = tmp_path / "request_body.json"
    req.write_text(
        json.dumps(
            {
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Перевір слово."}]}],
                "tools": [
                    {
                        "type": "function",
                        "name": "pereviryty_slovo",
                        "description": "перевірити_слово: Перевіряє словоформу.",
                        "parameters": {"type": "object", "properties": {"слово": {"type": "string", "description": "Словоформа."}}},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = clean_start.parse_codex_request(req)
    assert clean_start.find_english_violations(report, check_tool_descriptions=True) == []

    req_bad = tmp_path / "request_body_bad.json"
    req_bad.write_text(
        json.dumps(
            {
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Перевір слово."}]}],
                "tools": [
                    {
                        "type": "function",
                        "name": "verify_word",
                        "description": "перевірити_слово: Verify word form.",
                        "parameters": {"type": "object", "properties": {"word": {"type": "string", "description": "Word form."}}},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    violations = clean_start.find_english_violations(clean_start.parse_codex_request(req_bad), check_tool_descriptions=True)
    assert len(violations) == 1
    assert "verify" in violations[0].words and "Verify" in violations[0].words


def test_local_responses_recorder_captures_request_1_and_2_without_headers(tmp_path: Path) -> None:
    """Loopback recorder saves request #1 without auth headers, triggers a function_call, and saves request #2."""
    req1, req2 = tmp_path / "request_body.json", tmp_path / "request_body_2.json"
    with clean_start._LocalResponsesRecorder(req1, second_request_path=req2, simulated_tool_call=("pereviryty_slovo", {"слово": "хата"})) as rec:
        for body in (
            {"model": "gpt-test", "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Привіт"}]}]},
            {
                "model": "gpt-test",
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Привіт"}]},
                    {"type": "function_call", "call_id": "call_recorded_1", "name": "pereviryty_slovo", "arguments": '{"слово": "хата"}'},
                    {"type": "function_call_output", "call_id": "call_recorded_1", "output": '{"стан": "добре"}'},
                ],
            },
        ):
            parts = urlsplit(rec.base_url)
            with contextlib.closing(http.client.HTTPConnection(parts.netloc, timeout=5)) as conn:
                conn.request(
                    "POST",
                    f"{parts.path}/responses",
                    body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer secret-do-not-save"},
                )
                resp = conn.getresponse()
                assert resp.status == 200
                assert "response.completed" in resp.read().decode("utf-8")

    saved1 = req1.read_text(encoding="utf-8")
    assert "secret-do-not-save" not in saved1 and "Authorization" not in saved1
    report2 = clean_start.parse_codex_request(req2)
    ans_row = next(r for r in report2.rows if r.block == "tool answer")
    assert ans_row.origin == "pereviryty_slovo" and "добре" in ans_row.full_text


def test_request_command_uses_dummy_key_no_auth_and_builds_count_and_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """clean_start request captures request #1 and #2 with a dummy key, no real sign-in, and drives count and page."""
    set_dir = _write_set(tmp_path, instructions="Ти — український автор XIX століття.", prompt="Напиши про Петра I.")
    tools_file = _write_tools_table(tmp_path / "tools.json")
    _patch_dynamic_bridge(monkeypatch)
    monkeypatch.setattr(clean_start.shutil, "which", lambda n: "/fake/codex" if n == "codex" else None)
    monkeypatch.setattr(clean_start, "_real_codex_auth_path", lambda: (_ for _ in ()).throw(AssertionError("must not touch real auth")))

    def fake_app_server(**kwargs: Any) -> clean_start._AppServerRunResult:
        codex_home = Path(kwargs["env"]["CODEX_HOME"])
        assert kwargs["env"][clean_start._RECORDER_ENV_KEY] == clean_start._RECORDER_DUMMY_KEY
        assert not (codex_home / "auth.json").exists()
        body1 = {
            "model": kwargs["model"],
            "input": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": kwargs["instructions_text"]}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": kwargs["prompt_text"]}]},
            ],
            "tools": [
                {"type": "function", "name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}
                for t in kwargs["dynamic_tools"]
            ],
        }
        sse1 = _post_fake_codex_request(codex_home, body1, kwargs["env"])
        assert sse1 and b"function_call" in sse1
        tool_ans = kwargs["tool_caller"]("pereviryty_slovo", {"слово": "хата"})
        ans_text = tool_ans["contentItems"][0]["text"]
        body2 = {
            **body1,
            "input": [
                *body1["input"],
                {"type": "function_call", "call_id": "call_recorded_1", "name": "pereviryty_slovo", "arguments": '{"слово": "хата"}'},
                {"type": "function_call_output", "call_id": "call_recorded_1", "output": ans_text},
            ],
        }
        _post_fake_codex_request(codex_home, body2, kwargs["env"])
        return _fake_app_result(
            events=(
                {"method": "item/completed", "params": {"item": {"type": "dynamicToolCall", "id": "call_recorded_1", "tool": "pereviryty_slovo", "contentItems": tool_ans["contentItems"]}}},
            )
        )

    monkeypatch.setattr(clean_start, "_run_codex_app_server", fake_app_server)
    out_dir = tmp_path / "req-out"
    rc = clean_start.main(["request", "--set", str(set_dir), "--out", str(out_dir), "--tools", str(tools_file), "--language", "uk"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Second request (after tool answer)" in out
    assert (out_dir / "request_body.json").is_file() and (out_dir / "request_body_2.json").is_file()
    assert (out_dir / "sources_layer_record.jsonl").is_file()

    assert clean_start.main(["page", "--out", str(out_dir)]) == 0
    html_text = (out_dir / "session_proof.html").read_text(encoding="utf-8")
    assert "Zero English words" in html_text and "Roman numerals counted as numbers: 2" in html_text


@pytest.mark.parametrize("leak_kind", ["prompt", "tool_desc", "request2_wrapper"])
def test_run_writer_uk_preflight_refuses_english_before_live_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], leak_kind: str
) -> None:
    """run --role writer --language uk refuses before any live model call on English in prompt, tool schema, or request #2 wrapper."""
    prompt = "Напиши про Hello." if leak_kind == "prompt" else "Напиши про XIX століття."
    set_dir = _write_set(tmp_path, prompt=prompt)
    tools_file = _write_tools_table(
        tmp_path / "tools.json",
        desc="Check word in VESUM." if leak_kind == "tool_desc" else "Перевіряє словоформу.",
    )
    _patch_dynamic_bridge(monkeypatch)
    monkeypatch.setattr(clean_start.shutil, "which", lambda n: "/fake/codex" if n == "codex" else None)
    monkeypatch.setattr(clean_start, "_real_codex_auth_path", lambda: (_ for _ in ()).throw(AssertionError("live run must not start")))

    def fake_app_server(**kwargs: Any) -> clean_start._AppServerRunResult:
        codex_home = Path(kwargs["env"]["CODEX_HOME"])
        body1 = {
            "input": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": kwargs["instructions_text"]}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": kwargs["prompt_text"]}]},
            ],
            "tools": [{"type": "function", "name": t["name"], "description": t["description"], "parameters": t["inputSchema"]} for t in kwargs["dynamic_tools"]],
        }
        _post_fake_codex_request(codex_home, body1, kwargs["env"])
        if leak_kind == "request2_wrapper":
            body2 = {
                **body1,
                "input": [
                    *body1["input"],
                    {"type": "function_call", "call_id": "call_1", "name": "pereviryty_slovo", "arguments": "{}"},
                    {"type": "function_call_output", "call_id": "call_1", "output": "Wall time: 0.1 seconds\nOutput:\nдобре"},
                ],
            }
            _post_fake_codex_request(codex_home, body2, kwargs["env"])
            return _fake_app_result(
                events=({"method": "item/completed", "params": {"item": {"type": "dynamicToolCall", "id": "call_1", "tool": "pereviryty_slovo", "contentItems": [{"type": "inputText", "text": "добре"}]}}},)
            )
        return _fake_app_result()

    monkeypatch.setattr(clean_start, "_run_codex_app_server", fake_app_server)
    out_dir = tmp_path / f"out-{leak_kind}"
    rc = clean_start.main(["run", "--role", "writer", "--language", "uk", "--set", str(set_dir), "--out", str(out_dir), "--tools", str(tools_file)])
    err = capsys.readouterr().err
    assert rc == 1
    assert not (out_dir / "clean_start_meta.json").exists()
    expected_word = {"prompt": "Hello", "tool_desc": "Check", "request2_wrapper": "Wall"}[leak_kind]
    assert expected_word in err


def test_app_server_stdio_client_sends_isolated_dynamic_tools_and_answers_tool_call(tmp_path: Path) -> None:
    """_run_codex_app_server drives initialize -> thread/start (isolatedDynamicTools=True) -> turn/start and answers item/tool/call."""
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"""#!{sys.executable}
import json, sys
for raw in sys.stdin:
    msg = json.loads(raw)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
    elif method == "thread/start":
        assert msg["params"]["ephemeral"] is True
        assert msg["params"]["isolatedDynamicTools"] is True
        assert msg["params"]["dynamicTools"][0]["name"] == "pereviryty_slovo"
        print(json.dumps({{"id": mid, "result": {{"thread": {{"id": "thr_1"}}}}}}), flush=True)
    elif method == "turn/start":
        print(json.dumps({{"id": mid, "result": {{"turn": {{"id": "turn_1"}}}}}}), flush=True)
        print(json.dumps({{"id": 99, "method": "item/tool/call", "params": {{"callId": "c1", "tool": "pereviryty_slovo", "arguments": {{"слово": "хата"}}}}}}), flush=True)
    elif mid == 99:
        assert msg["result"]["success"] is True
        print(json.dumps({{"method": "item/completed", "params": {{"item": {{"type": "agentMessage", "id": "m1", "text": "Відповідь: хата"}}}}}}), flush=True)
        print(json.dumps({{"method": "turn/completed", "params": {{"turn": {{"id": "turn_1", "status": "completed"}}}}}}), flush=True)
        break
""",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    calls: list[tuple[str, Mapping[str, Any]]] = []

    def caller(name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        calls.append((name, args))
        return {"contentItems": [{"type": "inputText", "text": "добре"}], "success": True}

    res = clean_start._run_codex_app_server(
        codex_bin=str(fake_codex),
        work_dir=tmp_path,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        model="gpt-test",
        effort="high",
        instructions_text="Ти — автор.",
        prompt_text="Перевір хата.",
        dynamic_tools=[{"type": "function", "name": "pereviryty_slovo", "description": "Опис", "inputSchema": {"type": "object", "properties": {}}}],
        tool_caller=caller,
        timeout=15,
    )
    assert res.turn_status == "completed" and res.turn_error is None
    assert res.final_answer == "Відповідь: хата"
    assert calls == [("pereviryty_slovo", {"слово": "хата"})]


def test_run_writer_isolates_home_symlinks_auth_stages_files_and_supports_tools_and_only_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_writer symlinks auth with NO_RENEWAL_ENV and unlinks it, stages --files read-only, rejects symlinks, and wires --tools and --only-tools."""
    set_dir = _write_set(tmp_path)
    msg_file = tmp_path / "override.md"
    msg_file.write_text("Інше повідомлення.\n", encoding="utf-8")
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    (files_dir / "note.txt").write_text("читати\n", encoding="utf-8")
    tools_file = _write_tools_table(tmp_path / "tools.json")
    real_auth = tmp_path / "real-auth.json"
    real_auth.write_text('{"token":"x"}', encoding="utf-8")

    _patch_dynamic_bridge(monkeypatch)
    monkeypatch.setattr(clean_start.shutil, "which", lambda n: "/fake/codex" if n == "codex" else None)
    monkeypatch.setattr(clean_start, "_real_codex_auth_path", lambda: real_auth)

    captured: list[dict[str, Any]] = []

    def fake_app_server(**kwargs: Any) -> clean_start._AppServerRunResult:
        codex_home = Path(kwargs["env"]["CODEX_HOME"])
        assert (codex_home / "auth.json").is_symlink()
        assert "[mcp_servers" not in (codex_home / "config.toml").read_text(encoding="utf-8")
        assert kwargs["env"].get("CODEX_DISABLE_AUTH_REFRESH") is not None or all(kwargs["env"].get(k) == v for k, v in clean_start.NO_RENEWAL_ENV.items())
        captured.append({"prompt": kwargs["prompt_text"], "tools": [t["name"] for t in kwargs["dynamic_tools"]], "timeout": kwargs["timeout"]})
        kwargs["tool_caller"](kwargs["dynamic_tools"][0]["name"], {"слово": "хата"} if kwargs["dynamic_tools"][0]["name"] == "pereviryty_slovo" else {"word": "хата"})
        return _fake_app_result("Відповідь")

    monkeypatch.setattr(clean_start, "_run_codex_app_server", fake_app_server)

    out1 = tmp_path / "writer-tools"
    meta1 = clean_start.run_writer(set_dir=set_dir, out_dir=out1, message_file=msg_file, files_dir=files_dir, tools_file=tools_file, timeout=123)
    assert meta1.is_file()
    assert not (out1 / "codex-home" / "auth.json").exists()
    staged = out1 / "work" / "note.txt"
    assert staged.is_file() and (stat.S_IMODE(staged.stat().st_mode) & 0o222) == 0
    assert (out1 / "sources_layer_record.jsonl").is_file()
    assert captured[-1] == {"prompt": "Інше повідомлення.\n", "tools": ["pereviryty_slovo"], "timeout": 123}

    out2 = tmp_path / "writer-only"
    clean_start.run_writer(set_dir=set_dir, out_dir=out2, only_tools_file=tools_file)
    assert captured[-1]["tools"] == ["verify_word"]

    sym_dir = tmp_path / "sym-files"
    sym_dir.mkdir()
    os.symlink(real_auth, sym_dir / "leak.json")
    with pytest.raises(ValueError, match="symlink"):
        clean_start.run_writer(set_dir=set_dir, out_dir=tmp_path / "writer-sym", files_dir=sym_dir, tools_file=tools_file)


def test_run_reviewer_isolates_agy_symlinks_token_and_wires_files_tools_and_only_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_reviewer isolates AGY HOME, symlinks and unlinks token, verifies mcp list, probes tools, and supports --files/--tools/--only-tools."""
    set_dir = _write_set(tmp_path)
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    (files_dir / "draft.md").write_text("Урок.\n", encoding="utf-8")
    tools_file = _write_tools_table(tmp_path / "tools.json")
    real_token = tmp_path / "antigravity-oauth-token"
    real_token.write_text("tok", encoding="utf-8")

    monkeypatch.setattr(clean_start.shutil, "which", lambda n: "/fake/agy" if n == "agy" else None)
    monkeypatch.setattr(clean_start, "_active_agy_token_path", lambda: real_token)
    monkeypatch.setattr(clean_start, "_sources_launch", lambda: (Path("/fake/python"), Path("/fake/sources.py")))
    monkeypatch.setattr(clean_start, "sources_tool_sets", lambda _p: (("verify_word", "verify_stress"), ("write_entry",)))
    monkeypatch.setattr(
        clean_start,
        "probe_mcp_tools",
        lambda srv, **_: [{"name": (srv.allowed_tools or ("pereviryty_slovo",))[0], "description": "перевірити_слово: Опис.", "inputSchema": {"type": "object", "properties": {}}}],
    )

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs["env"]
        if cmd[1:3] == ["mcp", "list"]:
            cfg = json.loads((Path(env["HOME"]) / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            srv_name = next(iter(cfg["mcpServers"]))
            return subprocess.CompletedProcess(cmd, 0, stdout=f"NAME TRANSPORT\n{srv_name} stdio\n", stderr="")
        seen_cmds.append(list(cmd))
        app_data = Path(env["AGY_APP_DATA_DIR"])
        assert (app_data / "antigravity-oauth-token").is_symlink()
        tr = app_data / "brain" / "c1" / "transcript_full.jsonl"
        _write_jsonl(tr, [{"type": "USER_INPUT", "source": "USER", "content": "Напиши речення."}])
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"event": "result", "result": {"response": "Ок"}}) + "\n", stderr="")

    monkeypatch.setattr(clean_start.subprocess, "run", fake_run)

    out1 = tmp_path / "rev-tools"
    meta1 = clean_start.run_reviewer(set_dir=set_dir, out_dir=out1, files_dir=files_dir, tools_file=tools_file)
    assert meta1.is_file()
    assert not (out1 / "agy-home" / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").exists()
    assert "--add-dir" in seen_cmds[-1]
    settings1 = json.loads((out1 / "agy-home" / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert any(r.startswith("mcp(slovnyk/pereviryty_slovo)") for r in settings1["permissions"]["allow"])

    out2 = tmp_path / "rev-only"
    clean_start.run_reviewer(set_dir=set_dir, out_dir=out2, only_tools_file=tools_file)
    settings2 = json.loads((out2 / "agy-home" / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert "mcp(sources/verify_word)" in settings2["permissions"]["allow"]
    assert "mcp(sources/verify_stress)" in settings2["permissions"]["deny"]


def test_probe_mcp_tools_queries_stdio_server_and_filters_allowed_tools(tmp_path: Path) -> None:
    """probe_mcp_tools performs initialize + tools/list via stdio and filters to allowed_tools."""
    fake_srv = tmp_path / "fake_mcp.py"
    fake_srv.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    m = json.loads(raw)\n"
        "    if m.get('method') == 'initialize': print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{}}), flush=True)\n"
        "    elif m.get('method') == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'tools':[{'name':'keep','description':'Опис','inputSchema':{'type':'object','properties':{}}},{'name':'drop','description':'x','inputSchema':{}}]}}), flush=True)\n",
        encoding="utf-8",
    )
    spec = clean_start._McpServerSpec("slovnyk", sys.executable, (str(fake_srv),), {}, ("keep",))
    tools = clean_start.probe_mcp_tools(spec, timeout=10)
    assert [t["name"] for t in tools] == ["keep"]


def test_ephemeral_app_server_count_and_page_extract_tools_thoughts_answer_tokens_and_escape_html(tmp_path: Path) -> None:
    """count and page parse app_server_events.jsonl for tool calls, thoughts, answer, tokens, HTML escaping, and Roman numeral count."""
    out_dir = tmp_path / "app-run"
    out_dir.mkdir()
    (out_dir / "instructions.md").write_text("Ти — автор про XIX століття.", encoding="utf-8")
    (out_dir / "tool_descriptions.json").write_text(
        json.dumps(
            {
                "server_name": "slovnyk",
                "tools": [{"name": "pereviryty_slovo", "description": "перевірити_слово: Перевіряє слово.", "inputSchema": {"type": "object", "properties": {"слово": {"type": "string", "description": "Слово."}}}}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        out_dir / "app_server_events.jsonl",
        [
            {"method": "item/completed", "params": {"item": {"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "Петро I та <script>alert(1)</script>."}]}}},
            {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r1", "summaryIndex": 0, "delta": "Перевіряю наголос у словнику."}},
            {"method": "item/completed", "params": {"item": {"type": "reasoning", "id": "r1", "summary": []}}},
            {"method": "item/completed", "params": {"item": {"type": "dynamicToolCall", "id": "c1", "tool": "pereviryty_slovo", "arguments": {"слово": "хата"}, "contentItems": [{"type": "inputText", "text": "добре"}]}}},
            {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": {"inputTokens": 321}, "total": {"inputTokens": 500, "cachedInputTokens": 100, "outputTokens": 40, "reasoningOutputTokens": 15, "totalTokens": 540}}}},
            {"method": "item/completed", "params": {"item": {"type": "agentMessage", "id": "a1", "text": "Готовий текст про том II."}}},
        ],
    )
    (out_dir / "clean_start_meta.json").write_text(
        json.dumps({"role": "writer", "cli": "codex", "model": "gpt-test", "effort": "high", "events_record": "app_server_events.jsonl"}),
        encoding="utf-8",
    )

    report = clean_start.count_session(out_dir)
    assert report.input_tokens == 321
    assert report.token_usage and report.token_usage["totalTokens"] == 540
    table = clean_start.format_table(report)
    assert "tokens(in=500, cached=100, out=40, reasoning=15, total=540)" in table

    html_text = clean_start.render_session_page(out_dir)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "<script>alert(1)</script>" not in html_text
    assert "Перевіряю наголос у словнику." in html_text
    assert "pereviryty_slovo" in html_text and "Готовий текст про том II." in html_text
    assert "Roman numerals counted as numbers: 3" in html_text


def test_only_tools_routes_writer_and_reviewer_through_sources_layer_for_cut_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """clean_start --only-tools routes writer (_DynamicToolBridge) and reviewer (_resolve_mcp_server) through sources_layer so cut_from applies in English."""
    tools_file = tmp_path / "tools-cut.json"
    tools_file.write_text(
        json.dumps(
            {
                "server": "словник",
                "tools": [
                    {
                        "old_name": "query_slovnyk_me",
                        "new_name": "словник_мережевий",
                        "description": "Пошук.",
                        "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                        "cut_from": ["Значення в інших словниках"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _SlovnykUpstream(_FakeUpstreamClient):
        def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
            self.calls.append((name, dict(arguments)))
            txt = (
                "**ВТС — entry for 'реально'**\n\nреально — прислівник."
                " Значення в інших словниках Словник української мови в 11 томах"
            )
            return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": txt}], "isError": False}}

    fake = _SlovnykUpstream(
        tools=[
            {
                "name": "query_slovnyk_me",
                "description": "Lookup on slovnyk.me",
                "inputSchema": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]},
            }
        ]
    )
    monkeypatch.setattr(clean_start, "_sources_launch", lambda: (Path("/fake/python"), Path("/fake/sources.py")))
    monkeypatch.setattr(clean_start, "sources_tool_sets", lambda _p: (("query_slovnyk_me", "verify_word"), ("write_entry",)))

    rec_path = tmp_path / "en_bridge_rec.jsonl"
    with clean_start._DynamicToolBridge(only_tools_file=tools_file, record_path=rec_path, upstream=fake) as bridge:
        listed = bridge.list_dynamic_tools()
        assert [t["name"] for t in listed] == ["query_slovnyk_me"]
        resp = bridge.call_tool("query_slovnyk_me", {"word": "реально"})
    ans = resp["contentItems"][0]["text"]
    assert "entry for 'реально'" in ans
    assert "реально — прислівник." in ans
    assert "11 томах" not in ans
    assert "Значення в інших словниках" not in ans
    rec = json.loads(rec_path.read_text(encoding="utf-8").splitlines()[0])
    assert rec["cut_chars"] > 0 and "11 томах" not in rec_path.read_text(encoding="utf-8")

    srv = clean_start._resolve_mcp_server(None, only_tools_file=tools_file, record_path=rec_path)
    assert srv.name == "sources"
    assert "lu_machinery.ops.sources_layer" in srv.args
    assert "--only-tools" in srv.args
    assert srv.allowed_tools == ("query_slovnyk_me",)
    assert "verify_word" in srv.denied_tools


@pytest.mark.parametrize("leak", ["instructions", "message", "tools", "none"])
def test_uk_reviewer_start_is_refused_before_agy_gets_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], leak: str
) -> None:
    """English in the instructions, the message or the tool texts is named; without any, the start is refused because AGY shows no real request."""
    set_dir = _write_set(tmp_path, instructions="Check слово." if leak == "instructions" else "Ти — рецензент.")
    message = tmp_path / "message.md"
    message.write_text("Перевір слово Hello." if leak == "message" else "Перевір слово.", encoding="utf-8")
    token = tmp_path / "token"
    token.write_text("tok", encoding="utf-8")
    _patch_dynamic_bridge(monkeypatch)
    monkeypatch.setattr(clean_start.shutil, "which", lambda n: f"/fake/{n}")
    monkeypatch.setattr(clean_start, "_active_agy_token_path", lambda: token)
    tool = {"name": "pereviryty_slovo", "description": "перевірити_слово: Опис.", "inputSchema": {"type": "object", "properties": {}}}
    if leak == "tools":
        tool = {"name": "verify_word", "description": "Verify word in VESUM.", "inputSchema": {}}
    monkeypatch.setattr(clean_start, "probe_mcp_tools", lambda _srv, **_: [tool])
    agy_calls: list[list[str]] = []

    def fake_agy(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        agy_calls.append(cmd)
        if cmd[1:3] == ["mcp", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"NAME TRANSPORT\n{'sources' if leak == 'tools' else 'slovnyk'} stdio\n", stderr="")
        _write_jsonl(Path(kwargs["env"]["AGY_APP_DATA_DIR"]) / "brain" / "transcript_full.jsonl", [{"type": "USER_INPUT", "content": "Привіт."}])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(clean_start.subprocess, "run", fake_agy)
    flag = "--only-tools" if leak == "tools" else "--tools"
    table = _write_tools_table(tmp_path / "tools.json")
    argv = ["run", "--role", "reviewer", "--language", "uk", "--set", str(set_dir), "--message", str(message), "--out", str(tmp_path / "out"), flag, str(table)]
    assert clean_start.main(argv) == 1
    assert agy_calls == []
    expected = {"instructions": "Check", "message": "Hello", "tools": "Verify", "none": "cannot show its real request"}[leak]
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--tools", "--only-tools"])
@pytest.mark.parametrize("start", [["request"], ["run", "--role", "writer"], ["run", "--role", "reviewer"]], ids=["request", "writer", "reviewer"])
def test_table_with_a_persisting_tool_is_refused_before_any_tool_is_listed_or_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], start: list[str], flag: str
) -> None:
    """The server's own declaration decides: a lookup that writes a cache is refused in both table modes and on every launch path."""
    fake = _patch_dynamic_bridge(monkeypatch)
    server = Path(__file__).parent / "fixtures" / "product_tree" / ".mcp" / "servers" / "sources" / "server.py"
    monkeypatch.setattr(clean_start, "_sources_launch", lambda: (Path("/fake/python"), server))
    monkeypatch.setattr(clean_start, "sources_tool_sets", sources_tool_sets)
    monkeypatch.setattr(clean_start.shutil, "which", lambda n: f"/fake/{n}")
    for name in ("_real_codex_auth_path", "_active_agy_token_path"):
        monkeypatch.setattr(clean_start, name, lambda: tmp_path / "sign-in")

    def must_not_run(*_: Any, **__: Any) -> Any:
        raise AssertionError("a tool was listed or a program was started")

    monkeypatch.setattr(fake, "list_tools", must_not_run)
    monkeypatch.setattr(clean_start, "probe_mcp_tools", must_not_run)
    monkeypatch.setattr(clean_start.subprocess, "run", must_not_run)
    table = _write_tools_table(tmp_path / "tools.json", old_name="query_wikipedia")
    assert clean_start.main([*start, "--set", str(_write_set(tmp_path)), "--out", str(tmp_path / "out"), flag, str(table)]) == 1
    assert "query_wikipedia" in capsys.readouterr().err
    assert fake.calls == []


@pytest.mark.parametrize("folder", ["capture", "run"])
def test_count_and_page_check_the_second_request_and_its_wrapper(tmp_path: Path, capsys: pytest.CaptureFixture[str], folder: str) -> None:
    """Text that Codex puts around a tool answer fails count and shows on the page, for a capture folder and for a run that holds its copies."""

    def write(out: Path, sent: str) -> None:
        message = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Перевір слово."}]}
        answer = {"type": "function_call_output", "call_id": "c1", "output": sent}
        event = {"method": "item/completed", "params": {"item": {"type": "dynamicToolCall", "id": "c1", "tool": "t", "contentItems": [{"type": "inputText", "text": "добре ok"}]}}}
        live_event = {"method": "item/completed", "params": {"item": {"type": "agentMessage", "id": "a1", "text": "Готово."}}}
        events_dir = out / "preflight" if folder == "run" else out
        _write_jsonl(events_dir / "app_server_events.jsonl", [event])
        if folder == "run":
            _write_jsonl(out / "app_server_events.jsonl", [live_event])
        (out / "request_body.json").write_text(json.dumps({"input": [message]}), encoding="utf-8")
        (out / "request_body_2.json").write_text(json.dumps({"input": [message, answer]}), encoding="utf-8")

    clean, wrapped = tmp_path / "clean", tmp_path / "wrapped"
    write(clean, "добре ok")
    write(wrapped, "Wall time: 1\nдобре ok")
    assert clean_start.main(["count", "--out", str(clean), "--language", "uk", "--check-tools"]) == 0
    assert "Zero English words" in clean_start.render_session_page(clean)
    capsys.readouterr()
    assert clean_start.main(["count", "--out", str(wrapped), "--language", "uk", "--check-tools"]) == 1
    assert "Wall" in capsys.readouterr().err
    assert "Zero English words" not in clean_start.render_session_page(wrapped)


@pytest.mark.parametrize("allow_rest", [False, True], ids=["", "allow-rest"])
@pytest.mark.parametrize("flag", [None, "--tools", "--only-tools"], ids=["no-table", "tools", "only-tools"])
@pytest.mark.parametrize("language", [None, "uk", "en"], ids=["undeclared", "uk", "en"])
def test_writer_gets_unfiltered_dictionary_answers_only_after_an_explicit_choice_of_english(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], language: str | None, flag: str | None, allow_rest: bool
) -> None:
    """Every combination of the options: without a table only --language en starts Codex, and with one the forbidden passage never reaches the writer."""
    passage = "ЗДАЧА, і, жін. Дія за значенням здати."
    fake = _patch_dynamic_bridge(monkeypatch)
    monkeypatch.setattr(fake, "call_tool", lambda _name, _args: {"result": {"content": [{"type": "text", "text": f"СУМ-11\n{passage}"}], "isError": False}})
    monkeypatch.setattr(clean_start.shutil, "which", lambda n: f"/fake/{n}")
    sign_in = tmp_path / "auth.json"
    sign_in.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(clean_start, "_real_codex_auth_path", lambda: sign_in)
    starts: list[str] = []
    writer_got: list[str] = []

    def fake_app_server(**kwargs: Any) -> clean_start._AppServerRunResult:
        starts.append("codex")
        tool = kwargs["dynamic_tools"][0]
        items = kwargs["tool_caller"](tool["name"], {next(iter(tool["inputSchema"]["properties"])): "здача"})["contentItems"]
        message = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": kwargs["prompt_text"]}]}
        body: dict[str, Any] = {"input": [message], "tools": [{**t, "parameters": t["inputSchema"]} for t in kwargs["dynamic_tools"]]}
        codex_home = Path(kwargs["env"]["CODEX_HOME"])
        if _post_fake_codex_request(codex_home, body, kwargs["env"]) is None:  # no recorder: this is the live writer
            writer_got.append(items[0]["text"])
            return _fake_app_result()
        call = {"type": "function_call", "call_id": "c1", "name": tool["name"], "arguments": "{}"}
        answer = {"type": "function_call_output", "call_id": "c1", "output": items[0]["text"]}
        _post_fake_codex_request(codex_home, {**body, "input": [message, call, answer]}, kwargs["env"])
        return _fake_app_result(events=({"method": "item/completed", "params": {"item": {"type": "dynamicToolCall", "id": "c1", "contentItems": items}}},))

    monkeypatch.setattr(clean_start, "_run_codex_app_server", fake_app_server)
    argv = ["run", "--role", "writer", "--set", str(_write_set(tmp_path)), "--out", str(tmp_path / "out")]
    if language is not None:
        argv += ["--language", language]
    if flag is not None:
        argv += [flag, str(_write_tools_table(tmp_path / "tools.json"))]
    if allow_rest:  # permits every English tool description word for word
        allowed = tmp_path / "allow.txt"
        allowed.write_text("\n---\n".join(clean_start._format_tool_schema_text(t) for t in fake.tools), encoding="utf-8")
        argv += ["--allow-rest", str(allowed)]

    english_schemas_refused = language == "uk" and flag == "--only-tools" and not allow_rest
    refused = (flag is None and language != "en") or english_schemas_refused
    assert clean_start.main(argv) == int(refused), capsys.readouterr().err
    assert len(writer_got) == int(not refused)
    if flag is None and refused:
        assert starts == [] and "--only-tools" in capsys.readouterr().err
    assert any(passage in text for text in writer_got) is (flag is None and language == "en")


@pytest.mark.parametrize("start", ["run_writer", "run_reviewer", "request", "reviewer"])
def test_no_other_way_in_starts_without_a_table_unless_english_is_chosen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], start: str
) -> None:
    """The two start functions, the capture that announces a start and the reviewer command refuse before they look for a program."""
    looked_for: list[str] = []
    monkeypatch.setattr(clean_start.shutil, "which", looked_for.append)
    set_dir, out = _write_set(tmp_path), tmp_path / "out"
    if start.startswith("run_"):
        with pytest.raises(ValueError, match="unfiltered"):
            getattr(clean_start, start)(set_dir=set_dir, out_dir=out)
        with pytest.raises(RuntimeError, match="not found on PATH"):
            getattr(clean_start, start)(set_dir=set_dir, out_dir=out, language="en")
    else:
        argv = [*(["request"] if start == "request" else ["run", "--role", "reviewer"]), "--set", str(set_dir), "--out", str(out)]
        for language in ([], ["--language", "uk"]):
            assert clean_start.main([*argv, *language]) == 1
            assert "unfiltered" in capsys.readouterr().err
        assert clean_start.main([*argv, "--language", "en"]) == 1
        assert "not found on PATH" in capsys.readouterr().err
    assert len(looked_for) == 1


@pytest.mark.parametrize("folder", ["capture", "run"])
def test_count_and_page_show_what_the_second_request_adds(tmp_path: Path, capsys: pytest.CaptureFixture[str], folder: str) -> None:
    """The test call, its answer, the text around it and a late message each appear once; the repeated message and tool do not appear again."""

    def message(role: str, text: str) -> dict[str, Any]:
        return {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}

    tool = {"type": "function", "name": "pereviryty_slovo", "description": "перевірити_слово: Опис.", "parameters": {}}
    first = [message("developer", "Ти — автор."), message("user", "Перевір слово.")]
    call = {"type": "function_call", "call_id": "c1", "name": "pereviryty_slovo", "arguments": '{"слово": "хата"}'}
    answer = {"type": "function_call_output", "call_id": "c1", "output": "Час: 1\nстан: добре noun"}
    (tmp_path / "request_body.json").write_text(json.dumps({"input": first, "tools": [tool]}), encoding="utf-8")
    second = [*first, call, answer, message("developer", "Пиши Hello.")]
    (tmp_path / "request_body_2.json").write_text(json.dumps({"input": second, "tools": [tool]}), encoding="utf-8")
    item = {"type": "dynamicToolCall", "id": "c1", "contentItems": [{"type": "inputText", "text": "стан: добре noun"}]}
    events_dir = tmp_path / "preflight" if folder == "run" else tmp_path
    _write_jsonl(events_dir / "app_server_events.jsonl", [{"method": "item/completed", "params": {"item": item}}])
    if folder == "run":
        live = {"type": "agentMessage", "id": "a1", "text": "Готово."}
        _write_jsonl(tmp_path / "app_server_events.jsonl", [{"method": "item/completed", "params": {"item": live}}])
    else:
        (tmp_path / "clean_start_meta.json").write_text('{"mode": "request", "cli": "codex"}', encoding="utf-8")

    rows = [(r.block.split(" (")[0], r.full_text.strip(), r.from_tool) for r in clean_start.count_session(tmp_path).rows]
    assert sorted(rows) == sorted(
        [
            ("developer message", "Ти — автор.", False),
            ("user message", "Перевір слово.", False),
            ("sent as tool description", "перевірити_слово: Опис.", True),
            ("developer message", "Пиши Hello.", False),
            ("tool answer", "стан: добре noun", True),
            ("tool answer wrapper", "Час: 1", False),
        ]
    )
    proof = clean_start.build_session_proof(tmp_path)
    assert [(lk.name, lk.arguments, lk.answer) for lk in proof.lookups] == [("pereviryty_slovo", '{"слово": "хата"}', "стан: добре noun")]
    assert {"Hello", "noun"} <= {w.word for w in proof.english_words}
    page = clean_start.render_session_page(tmp_path)
    assert "No tool calls" not in page and "Zero English words" not in page
    assert clean_start.main(["count", "--out", str(tmp_path), "--language", "uk"]) == 1
    shown = capsys.readouterr()
    assert "Hello" in shown.err and "noun" not in shown.err
    assert "стан: добре noun" in shown.out


@pytest.mark.parametrize("call_ids", [("c1",), ("c1", "c2")])
def test_interrupted_capture_counts_each_lookup_once_even_with_identical_answers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], call_ids: tuple[str, ...]
) -> None:
    """The recorder saved both requests and their events but never wrote the final metadata."""
    events, second = [], []
    for cid in call_ids:
        item = {"type": "dynamicToolCall", "id": cid, "tool": "lookup", "contentItems": [{"type": "inputText", "text": "хата noun"}]}
        events.append({"method": "item/completed", "params": {"item": item}})
        second.append({"type": "function_call", "call_id": cid, "name": "lookup", "arguments": "{}"})
        second.append({"type": "function_call_output", "call_id": cid, "output": "Час: 1\nхата noun"})
    _write_jsonl(tmp_path / "app_server_events.jsonl", events)
    (tmp_path / "request_body.json").write_text('{"input": []}', encoding="utf-8")
    (tmp_path / "request_body_2.json").write_text(json.dumps({"input": second}), encoding="utf-8")

    count = len(call_ids)
    assert clean_start.main(["count", "--out", str(tmp_path)]) == 0
    table = capsys.readouterr().out
    assert f"visible tool words: UK={count} EN={count}" in table
    assert table.count("Час: 1") == count
    proof = clean_start.build_session_proof(tmp_path)
    assert [(entry.name, entry.answer) for entry in proof.lookups] == [("lookup", "хата noun")] * count
    assert sum(word.count for word in proof.english_words if word.word == "noun") == count
    assert f"Tool text: {count} UK / {count} EN" in clean_start.render_session_page(tmp_path)

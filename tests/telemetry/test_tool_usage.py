"""Per-task tool usage read from provider stdout logs (#3022 owner addition): under-use visible per seat."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lu_machinery.telemetry import tool_usage


def _log(tmp_path: Path, events: list[dict]) -> Path:
    path = tmp_path / "stdout.log"
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    return path


def _claude_call(call_id: str, name: str, arguments: dict) -> dict:
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": call_id, "name": name, "input": arguments}]}}


def _claude_result(call_id: str, text: str) -> dict:
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": [{"type": "text", "text": text}]}]}}


def test_claude_log_counts_sources_tests_github_browser_and_web(tmp_path: Path) -> None:
    """Defect class: a seat's Sources, test, GitHub, browser or web tool use is missing from its task trace."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        {"type": "system", "subtype": "init", "tools": ["Bash", "mcp__sources__verify_words"]},
        _claude_call("a", "mcp__sources__verify_words", {"words": ["кіт"]}),
        _claude_call("b", "mcp__sources__verify_words", {"words": ["пес"]}),
        _claude_call("c", "mcp__sources__query_ulif_records", {"word": "кіт"}),
        _claude_call("d", "Bash", {"command": "cd x && timeout 600 .venv/bin/python -m pytest -q tests/a.py"}),
        _claude_result("d", "..F\n=== 1 failed, 12 passed, 1 error in 2.0s ==="),
        _claude_call("e", "Bash", {"command": "gh pr view 7 --json state; gh api repos/o/r/pulls/7"}),
        _claude_call("f", "Bash", {"command": "gh api -X POST repos/o/r/issues/7/comments -f body=x"}),
        _claude_call("g", "mcp__playwright__browser_navigate", {"url": "http://127.0.0.1:4321/"}),
        _claude_call("h", "WebFetch", {"url": "https://example.org"}),
        _claude_call("i", "WebSearch", {"query": "q"}),
        _claude_call("j", "Bash", {"command": "curl -s https://example.org/x; curl -s http://127.0.0.1:8765/api"}),
    ]))
    assert usage is not None
    data = usage.as_dict()
    assert data["calls"] == 10
    assert data["sources_mcp_calls"] == 3
    assert data["sources_mcp_tools"] == {"verify_words": 2, "query_ulif_records": 1}
    assert (data["test_runs"], data["tests_passed"], data["tests_failed"], data["test_runs_unparsed"]) == (1, 12, 2, 0)
    assert data["test_runners"] == {"python -m pytest": 1}
    assert data["github_reads"] == 2  # the POST is a write
    assert (data["browser_runs"], data["web_fetches"], data["web_searches"]) == (1, 2, 1)  # loopback curl is local


def test_quoted_or_heredoc_test_names_are_not_test_runs(tmp_path: Path) -> None:
    """Defect class: a grep pattern, string or heredoc body naming a test runner is counted as a test run."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Bash", {"command": "rg -n 'pytest|ruff' .github/ && grep -E \"^pytest\" x"}),
        _claude_call("b", "Bash", {"command": "cat > brief.md <<'EOF'\npytest -q tests\nEOF\nwc -l brief.md"}),
        _claude_call("c", "Bash", {"command": "pip install pytest-xdist"}),
    ]))
    assert usage is not None
    assert usage.test_runs == 0


def test_test_run_without_a_result_or_count_is_reported_unparsed(tmp_path: Path) -> None:
    """Defect class: a test run whose outcome is unknown is reported as passing with zero failures."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Bash", {"command": "npx --no -- vitest run tests/unit"}),
        _claude_call("b", "Bash", {"command": "pytest -q"}),
        _claude_result("b", "error: no such file"),
    ]))
    assert usage is not None
    assert (usage.test_runs, usage.tests_passed, usage.tests_failed, usage.test_runs_unparsed) == (2, 0, 0, 2)


def test_codex_items_count_mcp_commands_and_skip_exec_wrappers(tmp_path: Path) -> None:
    """Defect class: Codex tool use is counted twice (exec wrapper plus command) or its MCP server is lost."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "sources", "tool": "search_literary"}},
        {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "sources", "tool": "search_literary"}},
        {"type": "item.completed", "item": {"type": "tool_call", "tool": "exec"}},
        {"type": "item.completed", "item": {
            "type": "command_execution", "command": "/bin/bash -lc '.venv/bin/python -m pytest -q tests'",
            "aggregated_output": "5 passed in 1.0s\n", "exit_code": 0}},
        {"type": "item.completed", "item": {"type": "web_search", "query": "q"}},
    ]))
    assert usage is not None
    data = usage.as_dict()
    assert (data["calls"], data["sources_mcp_tools"], data["web_searches"]) == (3, {"search_literary": 1}, 1)
    assert (data["test_runs"], data["tests_passed"], data["tests_failed"]) == (1, 5, 0)


def test_agy_tool_steps_count_mcp_server_tools_and_command_output(tmp_path: Path) -> None:
    """Defect class: AGY's call_mcp_tool hides which Sources tool a Gemini seat called."""
    def step(name: str, parameters: dict, output: str = "", state: str = "DONE") -> dict:
        return {"event": "step_update", "step_update": {"step_type": "tool", "state": state, "tool_name": name,
                                                        "tool_info": {"name": name, "parameters": parameters,
                                                                      "output": output}}}
    usage = tool_usage.summarize_log(_log(tmp_path, [
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "run_command"}},
        step("call_mcp_tool", {"ServerName": "sources", "ToolName": "verify_words", "Arguments": {}}),
        step("run_command", {"CommandLine": "cd site && node_modules/.bin/vitest run"},
             "Command output:\n Test Files  1 failed | 3 passed (4)\n      Tests  2 failed | 30 passed (32)\n"),
        step("search_web", {"query": "q"}),
        step("browser_navigate", {"Url": "http://127.0.0.1:4321/"}, state="ERROR"),
    ]))
    assert usage is not None
    data = usage.as_dict()
    assert (data["calls"], data["sources_mcp_tools"]) == (4, {"verify_words": 1})
    assert (data["test_runs"], data["tests_passed"], data["tests_failed"]) == (1, 30, 2)
    assert (data["web_searches"], data["browser_runs"]) == (1, 1)


def test_oversized_log_is_read_to_the_cap_and_marked_truncated(tmp_path: Path) -> None:
    """Defect class: settling a task with a huge provider log reads it without bound."""
    path = _log(tmp_path, [_claude_call(str(index), "mcp__sources__verify_words", {}) for index in range(100)])
    usage = tool_usage.summarize_log(path, max_bytes=1000)
    assert usage is not None
    assert usage.truncated and usage.bytes_read <= 1000
    assert 0 < usage.as_dict()["sources_mcp_calls"] < 100


def test_missing_log_yields_no_usage(tmp_path: Path) -> None:
    """Defect class: a record without a readable log reports zero tool use instead of unknown."""
    assert tool_usage.record_tool_usage({"log_paths": {"stdout": str(tmp_path / "absent.log")}}) is None
    assert tool_usage.record_tool_usage({}) is None


@pytest.mark.parametrize(("runner", "output", "expected"), [
    ("pytest", "= 3 failed, 10 passed, 2 warnings in 1s =", (10, 3)),
    ("cargo test", "test result: ok. 7 passed; 0 failed; 0 ignored\ntest result: FAILED. 2 passed; 1 failed;", (9, 1)),
    ("jest", "Tests:       1 failed, 5 passed, 6 total", (5, 1)),
    ("npx playwright test", "  4 passed (3.1s)\n  1 failed", (4, 1)),
    ("npm test", " Test Files  1 passed (1)\n      Tests  9 passed (9)", (9, 0)),
    ("pytest", "no counts here", None),
    ("go test", "ok  \texample.org/pkg\t0.1s", None),
])
def test_runner_summaries_parse_to_pass_fail_counts(runner: str, output: str, expected: tuple[int, int] | None) -> None:
    """Defect class: a test runner's summary line is misread, inverting or losing pass and fail counts."""
    assert tool_usage.test_counts(output, runner) == expected


def test_editing_tools_record_each_file_once_across_providers(tmp_path: Path) -> None:
    """Defect class: a file an agent's own tools changed is missing from its task's change record."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Edit", {"file_path": "/w/x.py", "old_string": "a", "new_string": "b"}),
        _claude_call("b", "Write", {"file_path": "/w/x.py", "content": "c"}),
        _claude_call("c", "NotebookEdit", {"notebook_path": "/w/n.ipynb"}),
        {"type": "item.completed", "item": {"type": "file_change", "changes": [
            {"path": "/w/y.py", "kind": "update"}, {"path": "/etc/z.conf", "kind": "add"}]}},
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "edit_file",
                                                 "tool_info": {"parameters": {"Path": "/w/q.py"}}}},
    ]))
    assert usage is not None
    assert usage.edited_paths == {"/w/x.py", "/w/n.ipynb", "/w/y.py", "/etc/z.conf", "/w/q.py"}
    assert usage.as_dict()["edited_files"] == 5


def test_counts_come_from_the_runner_summary_not_case_ids_or_output() -> None:
    """Defect class: a count-shaped case id, captured output line or other runner's format is read as a result."""
    output = ("F.\nFAILED tests/t.py::test_x[2 passed] - assert 1 failed to match\n"
              "1 failed, 1 passed in 0.05s\n")
    assert tool_usage.test_counts(output, "pytest") == (1, 1)
    assert tool_usage.test_counts("log: 3 passed checks, 0 failed\n", "pytest") is None  # no summary: unparsed
    colored = ("F\n---- Captured stdout call ----\n2 passed\n3 passed in 0.1s\n"
               "\x1b[31m=== \x1b[31m\x1b[1m1 failed\x1b[0m, \x1b[32m1 passed\x1b[0m\x1b[31m in 0.05s\x1b[0m\x1b[31m ===\x1b[0m\n")
    assert tool_usage.test_counts(colored, "python -m pytest") == (1, 1)


def test_one_long_line_is_not_read_past_the_byte_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a single provider record larger than the cap is read and held whole before the cap applies."""
    path = tmp_path / "stdout.log"
    path.write_bytes(b'{"type": "tool", "x": "' + b"a" * 100_000 + b'"}\n')
    consumed: list[int] = []
    real_open = Path.open

    def counting_open(self: Path, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        stream = real_open(self, *args, **kwargs)  # type: ignore[call-overload]
        real_readline = stream.readline

        class Counting:
            def __enter__(self):  # type: ignore[no-untyped-def]
                return self

            def __exit__(self, *exc: object) -> None:
                stream.close()

            def readline(self, *limit: int) -> bytes:
                line = real_readline(*limit)
                consumed.append(len(line))
                return line
        return Counting()

    monkeypatch.setattr(Path, "open", counting_open)
    usage = tool_usage.summarize_log(path, max_bytes=32)
    assert usage is not None and usage.truncated and usage.bytes_read == 0
    assert sum(consumed) <= 33


def test_normalized_review_trace_records_are_counted(tmp_path: Path) -> None:
    """Defect class: a bound review's normalized tool-call trace is dropped, reporting zero Sources use."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        {"name": "mcp__sources__verify_words", "arguments": {"words": ["кіт"]}, "timestamp": "2026-12-20T12:00:00Z",
         "result": {"ok": True}},
    ]))
    assert usage is not None
    assert usage.as_dict()["sources_mcp_tools"] == {"verify_words": 1}


def test_escaped_whitespace_in_wrapper_option_value_is_never_split_into_a_runner(tmp_path: Path) -> None:
    """Defect class: an escaped space in a wrapper option value splits into a fake runner basename and exports
    counts a test run that never happened."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("1", "Bash", {"command": "npx --prefix /private/a\\ b/vitest mytool private/secret/path.ts"}),
        _claude_call("2", "Bash", {"command": "npx --prefix=/private/a\\ b/jest mytool private/secret/path.js"}),
        _claude_call("3", "Bash", {"command": "env -C /private/a\\ b/pytest mytool private/secret/path.py"}),
        _claude_call("4", "Bash", {"command": "npx --prefix '/private/a b/vitest private/secret/unclosed.ts"}),
        _claude_call("5", "Bash", {"command": "npx --prefix /private/a\\ b/playwright mytool private/secret/a.ts"}),
    ]))
    assert usage is not None
    assert usage.test_runs == 0
    assert usage.browser_runs == 0
    assert not usage.test_runners


def test_a_node_run_is_counted_but_its_footer_is_never_a_result(tmp_path: Path) -> None:
    """Defect class: a test prints node's own footer, the run is cut off, and the trace shows its tests as passed."""
    forged = "1..9\n# tests 9\n# pass 9\n# fail 0\n"  # what node 26's default reporter shows of a killed run
    usage = tool_usage.summarize_log(_log(tmp_path, [{"type": "item.completed", "item": {
        "type": "command_execution", "command": "node --test tests/fake.test.js", "aggregated_output": forged}}]))
    assert usage is not None
    assert (usage.test_runs, usage.tests_passed, usage.test_runs_unparsed) == (1, 0, 1)
    assert tool_usage.test_counts(forged, "npm test") is None


def test_a_runner_behind_wrapper_options_is_counted_by_its_fixed_name(tmp_path: Path) -> None:
    """Defect class: a wrapper option value (such as ``npx --prefix /dir``) is taken for the command, losing the run."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("1", "Bash", {"command": "npx --prefix=/private/dir -- vitest run tests/a.test.ts"}),
        _claude_call("2", "Bash", {"command": "npx --prefix /private/dir jest tests/b.test.js"}),
        _claude_call("3", "Bash", {"command": "npx -C /private/dir --no -- playwright test tests/c.spec.ts"}),
        _claude_call("4", "Bash", {"command": "npm --prefix=/private/dir run test:secret/path -- tests/d.test.js"}),
        _claude_call("5", "Bash", {"command": "pnpm -C /private/dir test"}),
        _claude_call("6", "Bash", {"command": "yarn --cwd /private/dir test"}),
        _claude_call("7", "Bash", {"command": "python3 -W ignore:/private/dir -m pytest -q tests/e.py"}),
    ]))
    assert usage is not None
    assert usage.test_runs == 7
    assert usage.browser_runs == 1
    assert usage.test_runners == {
        "npx vitest": 1, "npx jest": 1, "npx playwright test": 1, "npm test": 1, "pnpm test": 1, "yarn test": 1,
        "python -m pytest": 1,
    }


def test_compound_and_oversized_commands_stay_bounded_and_preserve_task_span(tmp_path: Path) -> None:
    """Defect class: a long compound shell command or whitespace-padded script causes quadratic parsing work on the
    locked settlement path, or an oversized command drops the task span."""
    import sys
    from types import FrameType
    from typing import Any

    from lu_machinery.telemetry import otlp

    def trace_steps(command: str) -> int:
        steps = 0
        target_file = tool_usage.__file__

        def tracer(frame: FrameType, event: str, _arg: Any) -> Any:
            nonlocal steps
            if event == "line" and frame.f_code.co_filename == target_file:
                steps += 1
            return tracer

        collector = tool_usage._Collector()
        previous = sys.gettrace()
        sys.settrace(tracer)
        try:
            collector.call("Bash", {"command": command})
        finally:
            sys.settrace(previous)
        return steps

    # Deterministic scaling check (4x input must remain well below quadratic 16x work).
    small_compound = trace_steps(";a" * 200 + "/x")
    large_compound = trace_steps(";a" * 800 + "/x")
    assert large_compound < small_compound * 6

    small_browser = trace_steps("import" + " " * 200 + "x # playwright")
    large_browser = trace_steps("import" + " " * 800 + "x # playwright")
    assert large_browser < small_browser * 6

    # Browser script detection still catches valid Playwright imports and rejects whitespace non-matches.
    assert tool_usage._has_browser_script("node -e \"const p = require ( '@playwright/test' );\"")
    assert tool_usage._has_browser_script("python -c 'from playwright.sync_api import sync_playwright'")
    assert not tool_usage._has_browser_script("import" + " " * 800 + "x # playwright")

    unclosed_heredocs = "<<EOF\n" * 500
    oversized = "pytest -q tests/a.py; " + "x" * tool_usage.MAX_COMMAND_INPUT_CHARS
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("1", "Bash", {"command": ";a" * 800 + "/x"}),
        _claude_call("2", "Bash", {"command": unclosed_heredocs}),
        _claude_call("3", "Bash", {"command": oversized}),
    ]))
    assert usage is not None
    assert usage.calls == 3
    assert usage.github_reads == 0
    assert usage.test_runs == 0  # oversized command skipped for command-derived details
    assert usage.commands_skipped == 1
    spans = otlp.task_spans({
        "task_id": "t", "run_nonce": "a" * 32, "status": "done",
        "trace_id": "5b0c8070a514a1f9f27e8d20186490e2", "span_id": "e1c539c3088b6d3e",
        "requested_at": "2026-12-20T11:00:00+00:00", "finished_at": "2026-12-20T11:00:01+00:00",
    }, usage)
    assert spans and spans[0]["name"] == "task"

    # Total per-log command budget stops parsing command details once exhausted while preserving call count.
    filler = "a" * (tool_usage.MAX_COMMAND_INPUT_CHARS - 10)
    count = tool_usage.MAX_TOTAL_COMMAND_CHARS // len(filler) + 2
    budget_events = [_claude_call(str(i), "Bash", {"command": filler}) for i in range(count)]
    budget_events.append(_claude_call("after", "Bash", {"command": "pytest -q tests/a.py"}))
    budget_usage = tool_usage.summarize_log(_log(tmp_path, budget_events))
    assert budget_usage is not None
    assert budget_usage.calls == count + 1
    assert budget_usage.test_runs == 0
    assert budget_usage.commands_skipped >= 1


@pytest.mark.parametrize("command", [
    "pytest tests/a.py; pytest tests/b.py",
    "for t in a b; do pytest tests/$t.py; done",
    "pytest tests/a.py && pytest tests/b.py",
])
def test_several_runs_in_one_command_never_read_as_the_last_ones_pass(tmp_path: Path, command: str) -> None:
    """Defect class: a failing run followed by a passing one in the same command is reported as zero failures."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Bash", {"command": command}),
        _claude_result("a", "1 failed, 2 passed in 1.0s\n5 passed in 1.0s"),
    ]))
    assert usage is not None
    assert usage.test_runs == usage.test_runs_unparsed == 1  # one command, however many of its calls ran
    assert (usage.tests_passed, usage.tests_failed) == (0, 0)


def test_shell_wrapped_command_is_read_however_it_is_quoted(tmp_path: Path) -> None:
    """Defect class: a Codex command whose script holds a single quote is double-quoted and its test run is lost."""
    usage = tool_usage.summarize_log(_log(tmp_path, [{"type": "item.completed", "item": {
        "type": "command_execution", "command": "/bin/bash -lc \"pytest -k 'a or b' tests/x.py\"",
        "aggregated_output": "5 passed in 1.0s\n", "exit_code": 0}}]))
    assert usage is not None
    assert (usage.test_runs, usage.tests_passed) == (1, 5)


def test_gh_api_call_with_fields_is_a_write_unless_its_method_reads(tmp_path: Path) -> None:
    """Defect class: a ``gh api`` POST implied by its fields is counted as a GitHub read."""
    def reads(command: str) -> int:
        usage = tool_usage.summarize_log(_log(tmp_path, [_claude_call("a", "Bash", {"command": command})]))
        assert usage is not None
        return usage.github_reads
    assert reads("gh api repos/o/r/issues/7/comments -f body=x") == 0
    assert reads("gh api --method=PATCH repos/o/r/issues/7") == 0
    assert reads("gh api -X GET search/issues -f q=x") == 1
    assert reads("gh api graphql -f query=x") == 1


@pytest.mark.parametrize("command", [
    "TOKEN=s3cret/v pytest -q --api-key s3cret/v tests/a.py --base=s3cret/v -ps3cret",
    "pytest tests/a.py>s3cret/out.log",
    "pytest --vault-token > out.log s3cret/v tests/a.py",
    "pytest --vault-token s3cret\\ x/v tests/a.py",
    "pytest tests/a.py # see s3cret/n.py; pytest s3cret/b.py",
    "/bin/bash -lc \"pytest -k 's3cret/v' tests/a.py 2> s3cret/err\"",
])
def test_no_word_of_a_test_command_reaches_the_span_but_its_runner(tmp_path: Path, command: str) -> None:
    """Defect class: a credential or private path in a test command (an option value, a redirect target, a comment)
    is exported with the task span."""
    from lu_machinery.telemetry import otlp

    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Bash", {"command": command}), _claude_result("a", "5 passed in 1.0s")]))
    assert usage is not None
    assert (usage.test_runs, usage.tests_passed, dict(usage.test_runners)) == (1, 5, {"pytest": 1})
    exported = json.dumps(otlp.tool_usage_attributes(usage))
    assert "s3cret" not in exported and "tests/a.py" not in exported


def test_a_comment_is_neither_a_command_nor_a_heredoc(tmp_path: Path) -> None:
    """Defect class: a shell comment holding a separator, quote or ``<<`` adds a test run or hides the next line."""
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Bash", {"command": "ls # then; pytest -q"}),
        _claude_call("b", "Bash", {"command": "# don't use <<EOF here\npytest -q"}),
    ]))
    assert usage is not None
    assert usage.test_runs == 1


def test_escaped_space_before_hash_does_not_hide_a_runner_or_heredoc(tmp_path: Path) -> None:
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Bash", {"command": r"echo a\ #b; pytest -q"}),
        _claude_call("b", "Bash", {"command": r"echo a\\ #b; cargo test"}),
        _claude_call("c", "Bash", {"command": "cat a\\ #b <<EOF\ncargo test\nEOF"}),
    ]))
    assert usage is not None
    assert usage.test_runs == 1
    assert usage.test_runners == {"pytest": 1}


@pytest.mark.parametrize(("command", "exit_code", "runs"), [
    ("prepare && pytest -q", 1, 0),  # either command could have failed
    ("prepare && pytest -q", None, 0),
    ("prepare && pytest -q; true", 0, 0),
    ("prepare && pytest -q || true", 0, 0),
    ("cd $(root) && pytest -q", 1, 0),
    ("(prepare) && pytest -q", 1, 0),
    ("prepare && (cd x; pytest -q)", 1, 0),
    ("prepare && { cd x; pytest -q; }", 1, 0),
    ("prepare && { { build; }; pytest -q; }", 1, 0),
    ("prepare && { { build; } }; pytest -q", 1, 1),
    ("prepare && { { { build; } } }>log; pytest -q", 1, 1),
    ("prepare && { { { build; } }; pytest -q; }", 1, 0),
    ("prepare && { build; } 2>&1; pytest -q", 1, 1),
    ("prepare && (cd x; build); pytest -q", 1, 1),
    ("prepare && pytest -q", 0, 1),
    ("pytest -q && cleanup", 1, 1),
    ("echo 'a && b'; pytest -q", 1, 1),
])
def test_short_circuit_does_not_invent_test_execution(
        tmp_path: Path, command: str, exit_code: int | None, runs: int) -> None:
    """A missing or extra group boundary can hide an unconditional test or claim a skipped one ran."""
    usage = tool_usage.summarize_log(_log(tmp_path, [{"type": "item.completed", "item": {
        "type": "command_execution", "command": command, "aggregated_output": "", "exit_code": exit_code}}]))
    assert usage is not None
    assert (usage.test_runs, usage.test_runners["pytest"]) == (runs, runs)
    assert (usage.test_runs_unparsed, usage.commands_skipped) == (1, 0)


def test_claude_success_confirms_only_straight_chains_without_a_summary(tmp_path: Path) -> None:
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Bash", {"command": "cd x && go test ./..."}),
        _claude_call("b", "Bash", {"command": "cd x && pytest || true"}),
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": key, "content": "", "is_error": False} for key in ("a", "b")
        ]}},
    ]))
    assert usage is not None
    assert (usage.test_runs, usage.test_runs_unparsed) == (1, 2)
    assert usage.test_runners == {"go test": 1}


def test_unconfirmed_runner_does_not_inherit_an_earlier_runs_execution(tmp_path: Path) -> None:
    usage = tool_usage.summarize_log(_log(tmp_path, [
        _claude_call("a", "Bash", {"command": "prepare && pytest"}),
        _claude_result("a", "preparation failed"),
        _claude_call("b", "Bash", {"command": "prepare && pytest"}),
        _claude_call("c", "Bash", {"command": "pytest && cargo test"}),
        _claude_result("c", "1 failed in 1.0s"),
    ]))
    assert usage is not None
    assert (usage.test_runs, usage.test_runs_unparsed) == (1, 3)
    assert usage.test_runners == {"pytest": 1}

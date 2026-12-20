"""Per-task tool usage read from a provider's stdout log, for the task's trace span.

One bounded pass over the log the dispatcher kept (``record["log_paths"]["stdout"]``) counts what a seat did with its
tools: Sources MCP calls by tool name, test runs with their pass and fail counts, GitHub reads, browser runs, web
fetches and web searches, and the files the agent's own editing tools changed. Only counts, tool names, edited file
paths and test commands reduced to their runner, flags and test paths leave this module, never tool output. Known shapes: Claude ``stream-json`` (``tool_use`` paired with its ``tool_result``), Codex ``exec --json``
items, AGY ``step_update`` tool steps; any other provider's lines go through the runtime's generic tool-call parser.
"""
from __future__ import annotations

import logging
import re
import shlex
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.tool_calls import normalize_tool_calls
from lu_machinery.common import json_depth
from lu_machinery.secret_redactor import redact_text

MAX_LOG_BYTES = 32 * 1024 * 1024
MAX_TEST_COMMANDS = 10
MAX_COMMAND_CHARS = 160
MAX_SOURCES_TOOLS = 40
_MAX_DEPTH = 512
_logger = logging.getLogger(__name__)
# A line that names none of these carries no tool call (Claude ``tool_use``/``tool_result``, Codex items, AGY steps,
# and the normalized ``{name, arguments, ...}`` records a bound review attempt's trace writes in place of its stream).
_TOOL_MARKERS = (b"tool", b"command_execution", b"web_search", b"file_change", b'"arguments"')

# A command word: the start of the command or of a shell list element, after env assignments and wrappers. Quoted
# text is blanked first (``_shell_words``), so a quoted ``pytest`` (a grep pattern, a list item) is no command.
_CMD_START = r"(?:^|[;&|(\n]|\$\()\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:(?:timeout|nice|env|time|uv\s+run|xvfb-run)(?:\s+-\S+)*(?:\s+\d+\S*)?\s+)*"
_TEST_RUNNER = re.compile(
    _CMD_START + r"(?:\S*/)?(?P<runner>"
    r"python3?(?:\.\d+)?(?:\s+-[A-Za-z]+)*\s+-m\s+pytest|pytest|py\.test|vitest|jest"
    r"|npx(?:\s+-\S+)*\s+(?:vitest|jest|playwright\s+test)|playwright\s+test"
    r"|(?:npm|pnpm|yarn)\s+(?:run\s+)?test(?::\S+)?|go\s+test|cargo\s+test|node\s+--test)(?![\w.-])"
)
_GH_READ = re.compile(
    _CMD_START + r"(?:\S*/)?gh\s+(?:(?:pr|issue|run|repo|release|workflow|label|search|cache)\s+"
    r"(?:view|list|diff|checks|status|search|download|watch)\b|search\s+\w+|api\b(?![^;&|\n]*(?:-X|--method)\s*(?:POST|PATCH|PUT|DELETE)))"
)
_PUBLISH_READ = re.compile(r"lu_machinery\.publish\s+read\b")
_BROWSER_COMMAND = re.compile(_CMD_START + r"(?:\S*/)?(?:npx(?:\s+-\S+)*\s+)?playwright\b|lu_machinery\.ops\.verify_pages\b")
# A script handed to an interpreter (a heredoc, ``node -e``) that drives Playwright, read from the raw command.
_BROWSER_SCRIPT = re.compile(r"""(?:require|import)\s*\(?\s*['"](?:playwright|@playwright/test)['"]|from\s+playwright\b""")
# ``bash -lc '<script>'`` (how Codex runs every command); the script's own quotes are escaped as '"'"'.
_SHELL_WRAPPER = re.compile(r"\A\s*(?:\S*/)?(?:bash|sh|zsh)\s+-[A-Za-z]*c\s+'(.*)'\s*\Z", re.S)
# A heredoc body is data for the command that reads it, never a command of its own.
_HEREDOC = re.compile(r"""<<-?\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n.*?^\s*\2\s*$""", re.S | re.M)
_QUOTED = re.compile(r"'[^']*'" + r'|"(?:[^"\\]|\\.)*"')
_FETCH_COMMAND = re.compile(
    _CMD_START + r"(?:\S*/)?(?:curl|wget)\b[^;&|\n]*?https?://(?!(?:127\.\d+\.\d+\.\d+|localhost|\[::1\])[:/\s'\"])"
)
_COUNT = re.compile(r"\b(\d+) (passed|failed|errors?)\b")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# Each runner's own summary lines, the only lines whose counts are read: a count elsewhere (a parametrized case id,
# an assertion message, captured test stdout, another runner's format) is no result. Group 1 holds the counts.
# ``last`` reads the final summary line (pytest, Jest and Vitest print one, after any captured output); ``all`` adds
# every one (Cargo prints one per test binary, Playwright one per outcome). Vitest's ``Test Files`` line counts
# files and does not match. ``node --test`` is read from its TAP footer (``_node_counts``).
_SUMMARIES: dict[str, tuple[re.Pattern[str], str]] = {
    "pytest": (re.compile(r"=*\s*((?:\d+ [a-z]+, )*\d+ [a-z]+) in [\d.]+s(?: \([^)]*\))?\s*=*"), "last"),
    "cargo": (re.compile(r"test result: \w+\. (\d+ passed; \d+ failed)\b.*"), "all"),
    "jest": (re.compile(r"Tests:\s+(.*), \d+ total"), "last"),
    "vitest": (re.compile(r"Tests\s+(.*?)\s+\(\d+\)"), "last"),
    "playwright": (re.compile(r"(\d+ (?:passed|failed))(?: \([^)]*\))?"), "all"),
}
# ``node --test`` TAP: the top-level plan (``1..N`` at column 0) and the ``# <name> <number>`` footer lines after it.
_NODE_PLAN = re.compile(r"1\.\.\d+")
_NODE_FOOTER = re.compile(r"# ([a-z_]+) (\d+(?:\.\d+)?)")
_JS_RUNNERS = ("vitest", "jest", "playwright", "node")  # what ``npm test`` and its kin may run
# What a test command shows: the runner, its flag names and the test paths it selects. A flag's value, and any word
# right after a flag that may take one, is left out: a path-shaped value can be a credential, which the redactor
# cannot always recognize. So are the command's other shell segments.
_TEST_PATH = re.compile(r"[\w.-]+(?:/[\w.-]*)+(?:::[\w.:\[\]-]*)?|[\w.-]+\.(?:py|[cm]?[jt]sx?)(?:::[\w.:\[\]-]*)?")
_FLAG = re.compile(r"--?[A-Za-z][\w-]*")
_VALUELESS_FLAGS = frozenset({
    "--", "-q", "-qq", "-v", "-vv", "-vvv", "-x", "-s", "-l", "--quiet", "--verbose", "--exitfirst", "--lf",
    "--last-failed", "--ff", "--failed-first", "--sw", "--stepwise", "--co", "--collect-only", "--no-header",
    "--no-summary", "--showlocals", "--runxfail", "--strict-markers", "--release", "--headed", "--ui", "--run",
    "--watch", "--coverage", "--ci", "--silent", "--test",
})
_SEGMENT_END = re.compile(r"[;&|\n)]")
_SOURCES_TOOL = re.compile(r"mcp__sources__([A-Za-z0-9_]+)\Z")
_GITHUB_MCP_READ = re.compile(r"mcp__github__(?:get|list|search)_")
_BROWSER_TOOL = re.compile(r"(?:mcp__(?:playwright|puppeteer|chrome-devtools|claude-in-chrome|Claude_Browser)\w*__|browser_)")
_FETCH_TOOLS = frozenset({"WebFetch", "web_fetch", "webfetch", "read_url_content", "fetch"})
_SEARCH_TOOLS = frozenset({"WebSearch", "web_search", "websearch", "search_web"})
_COMMAND_KEYS = ("command", "cmd", "CommandLine")
# File-editing tools (Claude, Codex ``apply_patch``/``file_change``, AGY, OpenCode) and the argument naming the file.
_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit", "apply_patch", "edit_file", "write_file",
                         "edit", "write", "replace", "write_to_file"})
_PATH_KEYS = ("file_path", "notebook_path", "Path", "path", "filePath", "TargetFile")
MAX_EDITED_PATHS = 500


@dataclass
class ToolUsage:
    """What one task's tools did; ``truncated`` when the log was longer than the bytes read."""

    calls: int = 0
    sources_mcp: Counter[str] = field(default_factory=Counter)
    test_runs: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    test_runs_unparsed: int = 0
    test_commands: list[str] = field(default_factory=list)
    github_reads: int = 0
    browser_runs: int = 0
    web_fetches: int = 0
    web_searches: int = 0
    edited_paths: set[str] = field(default_factory=set)
    edited_paths_overflow: bool = False
    bytes_read: int = 0
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "sources_mcp_calls": sum(self.sources_mcp.values()),
            "sources_mcp_tools": dict(self.sources_mcp.most_common(MAX_SOURCES_TOOLS)),
            "test_runs": self.test_runs,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "test_runs_unparsed": self.test_runs_unparsed,
            "test_commands": list(self.test_commands),
            "github_reads": self.github_reads,
            "browser_runs": self.browser_runs,
            "web_fetches": self.web_fetches,
            "web_searches": self.web_searches,
            "edited_files": len(self.edited_paths),
            "edited_paths_overflow": self.edited_paths_overflow,
            "bytes_read": self.bytes_read,
            "truncated": self.truncated,
        }


def runner_kinds(runner: str) -> tuple[str, ...]:
    """The summary formats a matched test runner command (``_TEST_RUNNER``'s ``runner`` group) can print."""
    words = " ".join(runner.split())
    for kind, marker in (("pytest", "pytest"), ("pytest", "py.test"), ("vitest", "vitest"), ("jest", "jest"),
                         ("playwright", "playwright"), ("cargo", "cargo test"), ("node", "node --test")):
        if marker in words:
            return (kind,)
    if words.split(" ", 1)[0] in {"npm", "pnpm", "yarn"}:
        return _JS_RUNNERS
    return ()  # ``go test`` prints no counts


def test_counts(output: str, runner: str) -> tuple[int, int] | None:
    """``(passed, failed)`` from ``runner``'s output, failures including errors; None when it shows no summary.

    Reads only that runner's own summary lines, with terminal colors removed: pytest (``3 failed, 10 passed in
    1.2s``), Cargo (``test result: ...``), Playwright (``10 passed (5s)``), the Vitest/Jest ``Tests`` line and
    ``node --test`` (``# pass 5``).
    """
    raw = [_ANSI.sub("", line).rstrip() for line in output.splitlines()]
    lines = [line.strip() for line in raw]
    for kind in runner_kinds(runner):
        if kind == "node":
            if (counts := _node_counts(raw)) is not None:
                return counts
            continue
        pattern, which = _SUMMARIES[kind]
        summaries = [match.group(1) for line in lines if (match := pattern.fullmatch(line))]
        if not summaries:
            continue
        passed = failed = 0
        for summary in summaries[-1:] if which == "last" else summaries:
            for count, outcome in _COUNT.findall(summary):
                if outcome == "passed":
                    passed += int(count)
                else:
                    failed += int(count)
        return passed, failed
    return None


def _node_counts(lines: list[str]) -> tuple[int, int] | None:
    """``(passed, failed)`` from node's TAP footer; None when the output has none.

    The footer is the run of ``# <name> <number>`` lines right after the top-level plan (``1..N`` at column 0).
    Test output reaches the TAP stream only as ``# ``-prefixed diagnostics with newlines escaped, so it can imitate
    footer lines but never the unprefixed plan: a run cut off before node writes its plan stays unparsed.
    """
    plan = max((index for index, line in enumerate(lines) if _NODE_PLAN.fullmatch(line)), default=None)
    if plan is None:
        return None
    found: dict[str, str] = {}
    for line in lines[plan + 1:]:
        if (match := _NODE_FOOTER.fullmatch(line)) is None:
            break
        found.setdefault(match.group(1), match.group(2))
    if not {"tests", "pass", "fail"} <= found.keys() or not (found["pass"] + found["fail"]).isdigit():
        return None
    return int(found["pass"]), int(found["fail"])


def _shown_arguments(segment: str) -> list[str]:
    """The flag names and positional test paths of a test runner's own arguments (``segment``), nothing else.

    Words are split as the shell splits them, so an escaped space never splits one value into a path-shaped
    fragment; a segment the shell syntax cannot split shows no argument at all.
    """
    try:
        words = shlex.split(segment)
    except ValueError:
        return []
    kept: list[str] = []
    after_option = False  # the previous word was a flag that may take this word as its value
    for word in words:
        if word.startswith("-"):
            name = word.split("=", 1)[0]
            if _FLAG.fullmatch(name):
                kept.append(name)
            after_option = "=" not in word and name not in _VALUELESS_FLAGS
            continue
        if not after_option and _TEST_PATH.fullmatch(word):
            kept.append(word)
        after_option = False
    return kept


def _shell_words(command: str) -> str:
    """``command`` unwrapped from ``bash -c '...'``, heredoc bodies and quoted strings blanked, for command words."""
    if wrapped := _SHELL_WRAPPER.match(command):
        command = wrapped.group(1).replace("'\"'\"'", "'")
    return _QUOTED.sub("''", _HEREDOC.sub("<<''", command))


def _command(arguments: object) -> str | None:
    if not isinstance(arguments, Mapping):
        return None
    for key in _COMMAND_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
            return " ".join(value)
    return None


def _text(output: object) -> str:
    """The text of a tool output: a string, or the ``text`` parts of a content list."""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return "\n".join(part.get("text", "") for part in output
                         if isinstance(part, Mapping) and isinstance(part.get("text"), str))
    if isinstance(output, Mapping):
        for key in ("aggregated_output", "output", "stdout", "content", "text"):
            if key in output:
                return _text(output[key])
    return ""


class _Collector:
    def __init__(self) -> None:
        self.usage = ToolUsage()
        self._pending_tests: dict[str, str] = {}  # Claude tool_use ids of test runs awaiting their tool_result

    def call(self, name: str, arguments: object, *, output: object = None, has_output: bool = False,
             call_id: str | None = None) -> None:
        usage = self.usage
        usage.calls += 1
        if sources := _SOURCES_TOOL.match(name):
            usage.sources_mcp[sources.group(1)] += 1
            return
        if _GITHUB_MCP_READ.match(name):
            usage.github_reads += 1
            return
        if _BROWSER_TOOL.match(name):
            usage.browser_runs += 1
            return
        if name in _FETCH_TOOLS or name.startswith("mcp__fetch__"):
            usage.web_fetches += 1
            return
        if name in _SEARCH_TOOLS:
            usage.web_searches += 1
            return
        if name in _EDIT_TOOLS:
            self.edited(arguments)
            return
        command = _command(arguments)
        if command is None:
            return
        words = _shell_words(command)
        usage.github_reads += len(_GH_READ.findall(words)) + len(_PUBLISH_READ.findall(words))
        usage.browser_runs += 1 if _BROWSER_COMMAND.search(words) or _BROWSER_SCRIPT.search(command) else 0
        usage.web_fetches += len(_FETCH_COMMAND.findall(command))
        if not (runner := _TEST_RUNNER.search(words)):
            return
        usage.test_runs += 1
        name = " ".join(runner.group("runner").split())
        segment = _SEGMENT_END.split(words[runner.end():], maxsplit=1)[0]
        shown = (redact_text(" ".join([name, *_shown_arguments(segment)])) or "")[:MAX_COMMAND_CHARS]
        if shown and shown not in usage.test_commands and len(usage.test_commands) < MAX_TEST_COMMANDS:
            usage.test_commands.append(shown)
        if has_output:
            self.result(output, runner=name)
        elif call_id is not None:
            self._pending_tests[call_id] = name
        else:
            usage.test_runs_unparsed += 1

    def edited(self, arguments: object) -> None:
        """Record the files an editing tool call names (``changes`` lists them for a Codex ``file_change``)."""
        if not isinstance(arguments, Mapping):
            return
        changes = arguments.get("changes")
        items = changes if isinstance(changes, list) else [arguments]
        for item in items:
            path = next((item[key] for key in _PATH_KEYS if isinstance(item, Mapping)
                         and isinstance(item.get(key), str) and item[key]), None)
            if path is None:
                continue
            if len(self.usage.edited_paths) >= MAX_EDITED_PATHS and path not in self.usage.edited_paths:
                self.usage.edited_paths_overflow = True
                continue
            self.usage.edited_paths.add(path)

    def result(self, output: object, call_id: str | None = None, *, runner: str = "") -> None:
        if call_id is not None:
            if call_id not in self._pending_tests:
                return
            runner = self._pending_tests.pop(call_id)
        counts = test_counts(_text(output), runner)
        if counts is None:
            self.usage.test_runs_unparsed += 1
            return
        self.usage.tests_passed += counts[0]
        self.usage.tests_failed += counts[1]

    def finish(self) -> ToolUsage:
        self.usage.test_runs_unparsed += len(self._pending_tests)  # a test run whose result the log never showed
        self._pending_tests.clear()
        return self.usage


def _claude(event: Mapping[str, Any], collector: _Collector) -> bool:
    message = event.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if event.get("type") not in {"assistant", "user"} or not isinstance(content, list):
        return False
    for item in content:
        if not isinstance(item, Mapping):
            continue
        if item.get("type") == "tool_use" and isinstance(item.get("name"), str):
            call_id = item.get("id")
            collector.call(item["name"], item.get("input"), call_id=call_id if isinstance(call_id, str) else None)
        elif item.get("type") == "tool_result" and isinstance(item.get("tool_use_id"), str):
            collector.result(item.get("content"), item["tool_use_id"])
    return True


def _codex(event: Mapping[str, Any], collector: _Collector) -> bool:
    item = event.get("item")
    if not isinstance(item, Mapping) or not isinstance(event.get("type"), str) or not event["type"].startswith("item."):
        return False
    if event["type"] != "item.completed":
        return True  # a started item is counted once, when it completes
    kind = item.get("type")
    if kind == "mcp_tool_call" and isinstance(item.get("server"), str) and isinstance(item.get("tool"), str):
        collector.call(f"mcp__{item['server']}__{item['tool']}", item.get("arguments"))
    elif kind == "command_execution":
        collector.call("exec_command", {"cmd": item.get("command")}, output=item.get("aggregated_output"),
                       has_output=True)
    elif kind == "web_search":
        collector.call("web_search", {"query": item.get("query")})
    elif kind == "file_change":
        collector.call("apply_patch", {"changes": item.get("changes")})
    elif kind in {"collab_tool_call", "todo_list"} or (kind == "tool_call" and item.get("tool") != "exec"):
        # A ``tool_call`` named ``exec`` wraps the ``command_execution`` item counted above.
        collector.call(str(item.get("tool") or kind), None)
    return True


def _agy(event: Mapping[str, Any], collector: _Collector) -> bool:
    step = event.get("step_update")
    if event.get("event") != "step_update" or not isinstance(step, Mapping):
        return False
    if step.get("step_type") != "tool" or step.get("state") not in {"DONE", "ERROR"}:
        return True
    raw_info = step.get("tool_info")
    info: Mapping[str, Any] = raw_info if isinstance(raw_info, Mapping) else {}
    name, parameters = step.get("tool_name"), info.get("parameters")
    if not isinstance(name, str):
        return True
    if name == "call_mcp_tool" and isinstance(parameters, Mapping):
        server, tool = parameters.get("ServerName"), parameters.get("ToolName")
        if isinstance(server, str) and isinstance(tool, str):
            name = f"mcp__{server}__{tool}"
    collector.call(name, parameters, output=info.get("output"), has_output=True)
    return True


def _events(path: Path, max_bytes: int, usage: ToolUsage) -> Iterator[Mapping[str, Any]]:
    with path.open("rb") as stream:
        # Each read is bounded by the budget left, so one long line is never read or held past the cap.
        while line := stream.readline(max_bytes - usage.bytes_read + 1):
            if usage.bytes_read + len(line) > max_bytes:
                usage.truncated = True
                return
            usage.bytes_read += len(line)
            if not any(marker in line for marker in _TOOL_MARKERS):
                continue
            try:
                event = json_depth.loads(line, max_depth=_MAX_DEPTH)
            except (ValueError, RecursionError):
                continue
            if isinstance(event, Mapping):
                yield event


def summarize_log(path: Path, *, max_bytes: int = MAX_LOG_BYTES) -> ToolUsage | None:
    """The tool usage in one provider stdout log, reading at most ``max_bytes``; None when it cannot be read."""
    collector = _Collector()
    try:
        for event in _events(path, max_bytes, collector.usage):
            if _claude(event, collector) or _codex(event, collector) or _agy(event, collector):
                continue
            for call in normalize_tool_calls([event]):
                collector.call(call["name"], call.get("arguments"), output=call.get("result"),
                               has_output="result" in call)
    except OSError as exc:
        _logger.debug("tool usage not read: %s", type(exc).__name__)
        return None
    return collector.finish()


def record_tool_usage(record: Mapping[str, Any], *, max_bytes: int = MAX_LOG_BYTES) -> ToolUsage | None:
    """The tool usage of a task record's own stdout log, or None when the record names no readable log."""
    paths = record.get("log_paths")
    stdout = paths.get("stdout") if isinstance(paths, Mapping) else None
    if not isinstance(stdout, str) or not stdout:
        return None
    return summarize_log(Path(stdout), max_bytes=max_bytes)

"""Per-task tool usage read from a provider's stdout log, for the task's trace span.

One bounded pass over the log the dispatcher kept (``record["log_paths"]["stdout"]``) counts what a seat did with its
tools: Sources MCP calls by tool name, test runs with their pass and fail counts, GitHub reads, browser runs, web
fetches and web searches, and the files the agent's own editing tools changed. Only counts, tool names, edited file
paths and test runner names from a fixed set leave this module, never a command's arguments or tool output. Known
shapes: Claude ``stream-json`` (``tool_use`` paired with its ``tool_result``), Codex ``exec --json`` items, AGY
``step_update`` tool steps; any other provider's lines go through the runtime's generic tool-call parser.
"""
from __future__ import annotations

import logging
import re
import shlex
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.tool_calls import normalize_tool_calls
from lu_machinery.common import json_depth, task_log_io

MAX_LOG_BYTES = 32 * 1024 * 1024
MAX_COMMAND_INPUT_CHARS = 8_192
MAX_TOTAL_COMMAND_CHARS = 256 * 1024
MAX_TEST_OUTPUT_CHARS = 512 * 1024
MAX_SUMMARY_LINE_CHARS = 1024
MAX_SOURCES_TOOLS = 40
_MAX_DEPTH = 512
_logger = logging.getLogger(__name__)
# A line that names none of these carries no tool call (Claude ``tool_use``/``tool_result``, Codex items, AGY steps,
# and the normalized ``{name, arguments, ...}`` records a bound review attempt's trace writes in place of its stream).
_TOOL_MARKERS = (b"tool", b"command_execution", b"web_search", b"file_change", b'"arguments"')

# Single-pass, per-segment command recognizers: each segment is isolated once and parsed through a single
# shell-aware token stream (``shlex.split``), avoiding cross-separator backtracking and tokenizer mismatches.
_ENV_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_DURATION = re.compile(r"\d+(?:\.\d+)?[smhd]?\Z")
_PYTHON_EXE = re.compile(r"python3?(?:\.\d+)?\Z")
_HEREDOC_OP = re.compile(r"""<<-?\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\1""")
_BROWSER_KEYWORD = re.compile(r"\b(?:require|import|from)\b")
_WRAPPER_VALUE_FLAGS = frozenset({
    "-s", "--signal", "-k", "--kill-after", "-n", "--adjustment", "-u", "--unset", "-C", "--chdir",
    "-f", "--format", "-o", "--output", "--with", "--python", "--directory", "--project",
})
_NPX_VALUE_FLAGS = frozenset({
    "--prefix", "-C", "-p", "--package", "-c", "--call", "--cache", "--registry", "--userconfig",
    "--workspace", "-w", "--shell", "--cwd", "--dir",
})
_PYTHON_VALUE_FLAGS = frozenset({"-W", "-X", "--check-hash-based-pycs"})
_GH_READ_GROUPS = frozenset({"pr", "issue", "run", "repo", "release", "workflow", "label", "search", "cache"})
_GH_READ_VERBS = frozenset({"view", "list", "diff", "checks", "status", "search", "download", "watch"})
_GH_WRITE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
_EXTERNAL_URL = re.compile(r"https?://(?!(?:127\.\d+\.\d+\.\d+|localhost|\[::1\])(?:[:/\s'\"]|\Z))")
_COUNT = re.compile(r"\b(\d+) (passed|failed|errors?)\b")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# Each runner's own summary lines, the only lines whose counts are read: a count elsewhere (a parametrized case id,
# an assertion message, captured test stdout, another runner's format) is no result. Group 1 holds the counts.
# ``last`` reads the final summary line (pytest, Jest and Vitest print one, after any captured output); ``all`` adds
# every one (Cargo prints one per test binary, Playwright one per outcome). Vitest's ``Test Files`` line counts
# files and does not match. ``node --test`` has no entry: its default reporter passes a test's own output through
# unmarked, so a run that was cut off can show any footer a test printed. Its runs are counted, their results are not.
_SUMMARIES: dict[str, tuple[re.Pattern[str], str]] = {
    "pytest": (re.compile(r"((?:\d+ [a-z]+, )*\d+ [a-z]+) in [\d.]+s(?: \([^)]*\))?"), "last"),
    "cargo": (re.compile(r"test result: \w+\. (\d+ passed; \d+ failed)\b.*"), "all"),
    "jest": (re.compile(r"Tests:\s+(.*), \d+ total"), "last"),
    "vitest": (re.compile(r"Tests\s+([^(]+?)\s+\(\d+\)"), "last"),
    "playwright": (re.compile(r"(\d+ (?:passed|failed))(?: \([^)]*\))?"), "all"),
}
_JS_RUNNERS = ("vitest", "jest", "playwright")  # what ``npm test`` and its kin may run
_LOOP_KEYWORDS = frozenset({"do"})
_SHELL_KEYWORDS = _LOOP_KEYWORDS | {"if", "then", "elif", "else", "while", "until", "!", "{"}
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
    """What one task's tools did; ``truncated`` when the log was longer than the bytes read.

    ``commands_skipped`` counts the shell commands left unparsed by the size caps, whose tests and reads are not here.
    ``test_runs`` counts commands that call a test runner, once each: which of several calls ran is not in the log.
    Unconfirmed conditional calls count only towards ``test_runs_unparsed``.
    """

    calls: int = 0
    commands_skipped: int = 0
    sources_mcp: Counter[str] = field(default_factory=Counter)
    test_runs: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    test_runs_unparsed: int = 0
    test_runners: Counter[str] = field(default_factory=Counter)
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
            "commands_skipped": self.commands_skipped,
            "sources_mcp_calls": sum(self.sources_mcp.values()),
            "sources_mcp_tools": dict(self.sources_mcp.most_common(MAX_SOURCES_TOOLS)),
            "test_runs": self.test_runs,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "test_runs_unparsed": self.test_runs_unparsed,
            "test_runners": dict(self.test_runners),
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
                         ("playwright", "playwright"), ("cargo", "cargo test")):
        if marker in words:
            return (kind,)
    if words.split(" ", 1)[0] in {"npm", "pnpm", "yarn"}:
        return _JS_RUNNERS
    return ()  # ``go test`` prints no counts, ``node --test`` none that can be trusted


def test_counts(output: str, runner: str) -> tuple[int, int] | None:
    """``(passed, failed)`` from ``runner``'s output, failures including errors; None when it shows no summary.

    Reads only that runner's own summary lines, with terminal colors removed: pytest (``3 failed, 10 passed in
    1.2s``), Cargo (``test result: ...``), Playwright (``10 passed (5s)``) and the Vitest/Jest ``Tests`` line.
    """
    if len(output) > MAX_TEST_OUTPUT_CHARS:
        output = output[-MAX_TEST_OUTPUT_CHARS:]
    lines = [
        _ANSI.sub("", line).strip()
        for line in output.splitlines()
        if len(line) <= MAX_SUMMARY_LINE_CHARS
    ]
    for kind in runner_kinds(runner):
        pattern, which = _SUMMARIES[kind]
        summaries = [
            match.group(1)
            for line in lines
            if (match := pattern.fullmatch(line.strip("= \t") if kind == "pytest" else line))
        ]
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


def _has_browser_script(command: str) -> bool:
    """Detect a Playwright import/require in ``command`` with strictly linear forward scanning."""
    if "playwright" not in command:
        return False
    n = len(command)
    for match in _BROWSER_KEYWORD.finditer(command):
        keyword = match.group(0)
        pos = match.end()
        if keyword == "from":
            if pos < n and command[pos].isspace():
                while pos < n and command[pos].isspace():
                    pos += 1
                if command.startswith("playwright", pos):
                    end = pos + len("playwright")
                    if end == n or not (command[end].isalnum() or command[end] == "_"):
                        return True
            continue
        while pos < n and command[pos].isspace():
            pos += 1
        if pos < n and command[pos] == "(":
            pos += 1
            while pos < n and command[pos].isspace():
                pos += 1
        if pos < n and command[pos] in {"'", '"'}:
            for pkg in ("playwright", "@playwright/test"):
                end = pos + 1 + len(pkg)
                if command.startswith(pkg, pos + 1) and end < n and command[end] in {"'", '"'}:
                    return True
    return False


def _unwrap_shell(command: str) -> str:
    """The script of a ``bash|sh|zsh -<flags>c <script>`` command, however it is quoted; else ``command``."""
    first = command.split(None, 1)[:1]
    if not first or first[0].rsplit("/", 1)[-1] not in {"bash", "sh", "zsh"}:
        return command
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    if len(words) == 3 and re.fullmatch(r"-[a-z]*c", words[1]):
        return words[2]
    return command


def _starts_comment(script: str, i: int) -> bool:
    """An unquoted # starts a comment only after an unescaped word boundary."""
    if i == 0:
        return True
    if script[i - 1] not in " \t\n;|&()":
        return False
    start = i - 1
    while start and script[start - 1] == "\\":
        start -= 1
    return (i - 1 - start) % 2 == 0


def _heredoc_opener(line: str) -> re.Match[str] | None:
    """First unquoted ``<<`` heredoc opener on ``line``, or None."""
    quote: str | None = None
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if quote is None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "#" and _starts_comment(line, i):
                return None  # a comment
            if ch in {"'", '"'}:
                quote = ch
            elif ch == "<" and i + 1 < n and line[i + 1] == "<" and (match := _HEREDOC_OP.match(line, i)):
                return match
        elif quote == "'":
            if ch == "'":
                quote = None
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
        i += 1
    return None


def _strip_heredocs(script: str) -> str:
    """Remove heredoc bodies in a single linear pass over lines."""
    if "<<" not in script:
        return script
    out: list[str] = []
    terminator: str | None = None
    for line in script.splitlines():
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        if match := _heredoc_opener(line):
            terminator = match.group(2)
            out.append(line[:match.start()] + "<<''" + line[match.end():])
        else:
            out.append(line)
    return "\n".join(out)


def _split_segments(command: str) -> list[tuple[str, str, str]]:
    """Split into raw segment, blanked segment and following operator in one linear pass.

    Quoted text is replaced with ``''`` in ``blanked_segment`` so quoted strings (grep patterns, arguments) are never
    treated as shell operators or executables, while ``raw_segment`` retains URLs for loopback/external checks.
    """
    script = _strip_heredocs(command)
    segments: list[tuple[str, str, str]] = []
    raw_buf: list[str] = []
    blank_buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(script)

    def flush(operator: str = "") -> None:
        raw = "".join(raw_buf).strip()
        blank = "".join(blank_buf).strip()
        raw_buf.clear()
        blank_buf.clear()
        # A group boundary and the operator after it can be adjacent, e.g. (prepare) && pytest.
        if raw or blank or (operator and (operator != "\n" or (segments and segments[-1][2] == ")"))):
            segments.append((raw, blank, operator))

    while i < n:
        ch = script[i]
        if quote is None:
            if ch == "\\" and i + 1 < n:
                pair = script[i:i + 2]
                raw_buf.append(pair)
                blank_buf.append(pair)
                i += 2
                continue
            if ch == "#" and _starts_comment(script, i):
                while i < n and script[i] != "\n":  # a comment
                    i += 1
                continue
            if ch in {"'", '"'}:
                quote = ch
                raw_buf.append(ch)
                blank_buf.append("''")
                i += 1
                continue
            if ch == "$" and i + 1 < n and script[i + 1] == "(":
                flush("$(")
                i += 2
                continue
            if ch in ";|\n()" or (ch == "&" and not (i > 0 and script[i - 1] in {">", "<"})):
                operator = script[i:i + 2] if script.startswith(("&&", "||"), i) else ch
                flush(operator)
                i += len(operator)
                continue
            raw_buf.append(ch)
            blank_buf.append(ch)
            i += 1
        elif quote == "'":
            raw_buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
        else:
            if ch == "\\" and i + 1 < n:
                raw_buf.append(script[i:i + 2])
                i += 2
                continue
            raw_buf.append(ch)
            if ch == '"':
                quote = None
            i += 1
    if quote is None:
        flush()
    return segments


def _skip_wrappers(tokens: list[str]) -> int:
    """Index of the segment's executable after env assignments and command wrappers."""
    idx = 0
    n = len(tokens)
    while idx < n:
        token = tokens[idx]
        if _ENV_ASSIGN.match(token) or token in _SHELL_KEYWORDS:
            idx += 1
            continue
        exe = token.rsplit("/", 1)[-1]
        if exe in {"timeout", "nice", "env", "time", "xvfb-run"}:
            idx += 1
            while idx < n:
                arg = tokens[idx]
                if arg == "--":
                    idx += 1
                    break
                if arg.startswith("-"):
                    idx += 1
                    if "=" not in arg and arg in _WRAPPER_VALUE_FLAGS and idx < n:
                        idx += 1
                    continue
                if exe == "timeout" and _DURATION.fullmatch(arg):
                    idx += 1
                    continue
                if exe == "nice" and arg.isdigit():
                    idx += 1
                    continue
                if exe == "env" and _ENV_ASSIGN.match(arg):
                    idx += 1
                    continue
                break
            continue
        if exe == "uv" and idx + 1 < n and tokens[idx + 1] == "run":
            idx += 2
            while idx < n and tokens[idx].startswith("-"):
                arg = tokens[idx]
                idx += 1
                if arg == "--":
                    break
                if "=" not in arg and arg in _WRAPPER_VALUE_FLAGS and idx < n:
                    idx += 1
            continue
        break
    return idx


def _wrapper_target(tokens: list[str], start: int) -> int:
    """Index of the target command after ``npx``/``npm``/``pnpm``/``yarn`` wrapper options."""
    idx = start
    n = len(tokens)
    while idx < n:
        arg = tokens[idx]
        if arg == "--":
            return idx + 1
        if arg.startswith("-"):
            idx += 1
            if "=" not in arg and arg in _NPX_VALUE_FLAGS and idx < n:
                idx += 1
            continue
        return idx
    return n


def _is_gh_api_write(tokens: list[str], start: int) -> bool:
    """Whether a ``gh api`` call writes: its method, else a field or body (which makes it a POST) off ``graphql``."""
    method: str | None = None
    has_body = False
    for idx in range(start, len(tokens)):
        arg = tokens[idx]
        if arg in {"-X", "--method"} and idx + 1 < len(tokens):
            method = tokens[idx + 1]
        elif arg.startswith("--method="):
            method = arg.partition("=")[2]
        elif arg.startswith("-X"):
            method = arg[2:].removeprefix("=")
        elif arg.startswith(("-f", "-F", "--field", "--raw-field", "--input")):
            has_body = True
    if method is not None:
        return method.upper() in _GH_WRITE_METHODS
    return has_body and "graphql" not in tokens[start:]


def _match_test_runner(tokens: list[str], idx: int) -> str | None:
    """The test runner a segment calls, named only from fixed executable and subcommand names, else None."""
    n = len(tokens)
    exe = tokens[idx].rsplit("/", 1)[-1]
    if _PYTHON_EXE.fullmatch(exe):
        j = idx + 1
        while j < n:
            arg = tokens[j]
            if arg == "-m":
                if j + 1 < n and tokens[j + 1] == "pytest":
                    return "python -m pytest"
                return None
            if arg == "-c" or not arg.startswith("-") or arg == "--":
                return None
            if "=" not in arg and arg in _PYTHON_VALUE_FLAGS:
                j += 2
                continue
            j += 1
        return None
    if exe in {"pytest", "py.test", "vitest", "jest"}:
        return exe
    if exe == "playwright" and idx + 1 < n and tokens[idx + 1] == "test":
        return "playwright test"
    if exe == "npx":
        j = _wrapper_target(tokens, idx + 1)
        if j < n:
            cmd = tokens[j].rsplit("/", 1)[-1]
            if cmd in {"vitest", "jest"}:
                return f"npx {cmd}"
            if cmd == "playwright" and j + 1 < n and tokens[j + 1] == "test":
                return "npx playwright test"
        return None
    if exe in {"npm", "pnpm", "yarn"}:
        j = _wrapper_target(tokens, idx + 1)
        if j < n and tokens[j] == "run":
            j += 1
        if j < n and (tokens[j] == "test" or tokens[j].startswith("test:")):
            return f"{exe} test"
        return None
    if exe == "go" and idx + 1 < n and tokens[idx + 1] == "test":
        return "go test"
    if exe == "cargo":
        j = idx + 1
        if j < n and tokens[j].startswith("+"):
            j += 1
        if j < n and tokens[j] == "test":
            return "cargo test"
        return None
    if exe == "node" and idx + 1 < n and tokens[idx + 1] == "--test":
        return "node --test"
    return None


def _command(arguments: object) -> str | None:
    if not isinstance(arguments, Mapping):
        return None
    for key in _COMMAND_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
            return shlex.join(value)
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
        self._pending_tests: dict[str, tuple[str, bool, bool]] = {}  # Claude id -> runner, needs evidence, straight chain
        self._command_chars = 0

    def call(self, name: str, arguments: object, *, output: object = None, has_output: bool = False,
             call_id: str | None = None, exit_code: object = None) -> None:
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
        if len(command) > MAX_COMMAND_INPUT_CHARS:
            usage.commands_skipped += 1
            return
        if self._command_chars + len(command) > MAX_TOTAL_COMMAND_CHARS:
            self._command_chars = MAX_TOTAL_COMMAND_CHARS
            usage.commands_skipped += 1
            return
        self._command_chars += len(command)
        command = _unwrap_shell(command)
        saw_browser = _has_browser_script(command)
        runners: list[str] = []
        confirmed: set[str] = set()
        looped = False
        segments = _split_segments(command)
        # A zero exit proves an entire straight && chain ran. A later command can mask a failed guard.
        straight_chain = all(op in {"&&", ""} for _, _, op in segments)
        chain_passed = type(exit_code) is int and exit_code == 0 and straight_chain
        guarded = False
        outer_guards: list[bool] = []
        for raw_seg, blank_seg, operator in segments:
            conditional = guarded and not chain_passed
            # One segment can open or close several nested groups before its separator.
            for word in blank_seg.split():
                if word == "{":
                    outer_guards.append(guarded)
                elif outer_guards and word == "}":
                    guarded = outer_guards.pop()
                else:
                    if outer_guards and word.startswith(("}>", "}<")):
                        guarded = outer_guards.pop()
                    break
            if operator in {"(", "$("}:
                outer_guards.append(guarded)
            elif operator == ")" and outer_guards:
                guarded = outer_guards.pop()
            elif operator in {"&&", "||"}:
                guarded = True
            elif operator in {";", "\n", "&"}:
                guarded = outer_guards[-1] if outer_guards else False
            try:
                tokens = shlex.split(blank_seg)
            except ValueError:
                continue  # unestablished shell word boundaries: omit command details for this segment
            if not tokens:
                continue
            looped = looped or tokens[0] in _LOOP_KEYWORDS
            idx = _skip_wrappers(tokens)
            if idx >= len(tokens):
                continue
            exe = tokens[idx].rsplit("/", 1)[-1]
            if exe == "gh" and idx + 1 < len(tokens):
                sub = tokens[idx + 1]
                sub2 = tokens[idx + 2] if idx + 2 < len(tokens) else ""
                if (sub in _GH_READ_GROUPS and sub2 in _GH_READ_VERBS) or (
                        sub == "search" and bool(sub2) and sub2[0].isalnum()) or (
                        sub == "api" and not _is_gh_api_write(tokens, idx + 2)):
                    usage.github_reads += 1
            for pos in range(idx, len(tokens) - 1):
                if tokens[pos] == "lu_machinery.publish" and tokens[pos + 1] == "read":
                    usage.github_reads += 1
            if not saw_browser:
                if exe == "playwright" or "lu_machinery.ops.verify_pages" in tokens[idx:]:
                    saw_browser = True
                elif exe == "npx":
                    target_idx = _wrapper_target(tokens, idx + 1)
                    if target_idx < len(tokens) and tokens[target_idx].rsplit("/", 1)[-1] == "playwright":
                        saw_browser = True
            if exe in {"curl", "wget"} and _EXTERNAL_URL.search(raw_seg):
                usage.web_fetches += 1
            if (runner := _match_test_runner(tokens, idx)) is not None:
                runners.append(runner)
                if not conditional:
                    confirmed.add(runner)
        if saw_browser:
            usage.browser_runs += 1
        if not runners:
            return
        if confirmed:
            usage.test_runs += 1
            usage.test_runners.update(confirmed)
        if len(runners) > 1 or looped:
            # Which calls ran, and whose summary the output holds, is unknown: the last one could hide a failure.
            usage.test_runs_unparsed += 1
        elif has_output:
            self.result(output, runner=runners[0], needs_evidence=not confirmed)
        elif call_id is not None:
            self._pending_tests[call_id] = runners[0], not confirmed, straight_chain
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

    def result(self, output: object, call_id: str | None = None, *, runner: str = "",
               needs_evidence: bool = False, succeeded: bool = False) -> None:
        straight_chain = False
        if call_id is not None:
            if call_id not in self._pending_tests:
                return
            runner, needs_evidence, straight_chain = self._pending_tests.pop(call_id)
        counts = test_counts(_text(output), runner)
        if needs_evidence and (counts is not None or (succeeded and straight_chain)):
            self.usage.test_runs += 1
            self.usage.test_runners[runner] += 1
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
            collector.result(item.get("content"), item["tool_use_id"], succeeded=item.get("is_error") is False)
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
                       has_output=True, exit_code=item.get("exit_code"))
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


def _events(
    path: Path,
    max_bytes: int,
    usage: ToolUsage,
    *,
    not_before: float | datetime | None = None,
) -> Iterator[Mapping[str, Any]]:
    with task_log_io.open_task_log(path, max_bytes=max_bytes + 1, allow_truncate=True, not_before=not_before) as stream:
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


def summarize_log(
    path: Path,
    *,
    max_bytes: int = MAX_LOG_BYTES,
    not_before: float | datetime | None = None,
) -> ToolUsage | None:
    """The tool usage in one provider stdout log, reading at most ``max_bytes``; None when it cannot be read."""
    collector = _Collector()
    try:
        for event in _events(path, max_bytes, collector.usage, not_before=not_before):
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
    return summarize_log(Path(stdout), max_bytes=max_bytes, not_before=task_log_io.run_not_before(record))

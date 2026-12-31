"""Run an isolated clean-start writer (Codex) or reviewer (Gemini via AGY) and audit received language.

Subcommands:
- ``request``: capture exact Codex Responses API request #1 and #2 on loopback without calling a model.
- ``run``: launch a read-only writer (isolated ``codex app-server`` dynamic tools) or reviewer (AGY).
- ``count``: print a language word-count table for a run or captured request directory.
- ``page``: render a standalone phone-readable HTML proof page with every lookup and English word.

Credentials are symlinked only for the duration of a live run (with ``NO_RENEWAL_ENV`` for Codex)
and unlinked on exit.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import html
import http.server
import json
import os
import re
import selectors
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.codex_accounts import NO_RENEWAL_ENV, default_codex_home
from lu_machinery.agent_runtime.review_mcp import (
    isolated_sources_mcp_config,
    review_server_checkout,
    sources_server_args,
    sources_server_launch,
)
from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.common import json_depth
from lu_machinery.config_layer.agent_defaults import load_agent_defaults
from lu_machinery.ops import sources_layer

# Letters are escaped because the Semgrep regex-dos rule cannot read a literal Cyrillic letter in a class.
UK_WORD_RE = re.compile(r"[\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490][\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490'\u2019\u02bc\u0301-]*")
EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']+|(?<![A-Za-z0-9_])[AIa](?![A-Za-z0-9_])")
_WORD_JOIN_RE = re.compile(r"[A-Za-z0-9_'\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490]")
ROMAN_NUMERAL_RE = re.compile(
    r"(?<![A-Za-z0-9_'\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490])"
    r"(?=[IVXLCDM]+(?![A-Za-z0-9_'\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490]))"
    r"M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
    r"(?![A-Za-z0-9_'\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490])"
)
_ROMAN_ENGLISH_WORDS: frozenset[str] = frozenset({"MIX"})

ENGLISH_BLOCK_WORD_LIMIT = 0  # not-a-parameter: zero-English policy for Ukrainian runs
PREVIEW_CHARS = 80  # not-a-parameter: table preview column width
NOT_VISIBLE = "not visible"

_META_FILE = "clean_start_meta.json"
_PREFLIGHT_DIR = "preflight"
_TOOL_DESC_FILE = "tool_descriptions.json"
_REQUEST_BODY_FILE = "request_body.json"
_REQUEST_BODY_2_FILE = "request_body_2.json"
_APP_SERVER_EVENTS_FILE = "app_server_events.jsonl"
_PAGE_FILE = "session_proof.html"
_RECORDER_PROVIDER_NAME = "local_recorder"
_RECORDER_ENV_KEY = "CLEAN_START_RECORDER_KEY"
_RECORDER_DUMMY_KEY = "clean-start-recorder-dummy-key"
_MAX_RECORDER_BODY_BYTES = 32 * 1024 * 1024  # not-a-parameter: loopback request capture bound
_AGY_TOKEN_NAME = "antigravity-oauth-token"
_AGY_CLEAN_AGENT_NAME = "clean"
_DEFAULT_RUN_TIMEOUT_S = 3000  # not-a-parameter: default run timeout
_PREFLIGHT_TIMEOUT_S = 180  # not-a-parameter: short pre-flight bound
_PROBE_TIMEOUT_S = 60  # not-a-parameter: local probe bound
_AGY_TIMEOUT_GRACE_S = 30  # not-a-parameter: grace window beyond agy --print-timeout
_JSON_MAX_DEPTH = 512  # not-a-parameter: bounded JSON parser depth
_COMMAND_ERRORS = (OSError, RuntimeError, ValueError, LookupError, subprocess.SubprocessError)

_FILE_READ_TOOLS: frozenset[str] = frozenset(
    {"read_file", "view_file", "shell", "exec_command", "shell_command", "local_shell_call"}
)
_CODEX_TOOL_OUTPUT_TYPES: frozenset[str] = frozenset(
    {"function_call_output", "custom_tool_call_output", "mcp_tool_call_output", "local_shell_call_output"}
)
_TOOL_DESC_BLOCKS: frozenset[str] = frozenset({"sent as tool description", "tool description", "tool namespace"})


@dataclass(frozen=True)
class CountRow:
    """One received block/message row in a clean-start language audit."""

    block: str
    origin: str
    uk_words: int | None
    en_words: int | None
    preview: str
    from_tool: bool
    visible: bool = True
    full_text: str = ""


@dataclass(frozen=True)
class EnglishViolation:
    """One unallowed English leak found in a checked received block."""

    block: str
    origin: str
    words: tuple[str, ...]
    text: str


class EnglishLeakError(RuntimeError):
    """Raised when a Ukrainian pre-flight start receives unallowed English text."""


@dataclass(frozen=True)
class CountReport:
    """Parsed audit report for one clean-start session."""

    cli: str
    session_path: Path
    rows: tuple[CountRow, ...]
    input_tokens: int | None = None
    tool_descriptions_source: str | None = None
    token_usage: Mapping[str, int] | None = None


@dataclass(frozen=True)
class _LookupRecord:
    kind: str
    name: str
    arguments: str
    answer: str
    reads_file: bool = False


@dataclass(frozen=True)
class _ThoughtRecord:
    visible_text: str
    hidden_note: str = ""


@dataclass(frozen=True)
class _EnglishWordRow:
    word: str
    category: str
    place: str
    count: int


@dataclass(frozen=True)
class SessionProofData:
    report: CountReport
    meta: dict[str, Any]
    lookups: tuple[_LookupRecord, ...]
    thoughts: tuple[_ThoughtRecord, ...]
    answers: tuple[str, ...]
    english_words: tuple[_EnglishWordRow, ...]
    hidden_thought_note: str | None
    recorded_requests: tuple[tuple[str, str], ...] = ()
    roman_numeral_count: int = 0


def is_roman_numeral(word: str) -> bool:
    """Return True if ``word`` is a valid uppercase Roman numeral (excluding English words like MIX)."""
    return bool(word) and word not in _ROMAN_ENGLISH_WORDS and bool(ROMAN_NUMERAL_RE.fullmatch(word))


def find_roman_numerals(text: str) -> list[str]:
    """Return valid standalone uppercase Roman numerals in ``text``."""
    return [m.group(0) for m in ROMAN_NUMERAL_RE.finditer(text) if m.group(0) not in _ROMAN_ENGLISH_WORDS]


def find_english_words(text: str) -> list[str]:
    """Return English words in ``text``, treating valid standalone uppercase Roman numerals as numbers."""
    found: list[str] = []
    n = len(text)
    for m in EN_WORD_RE.finditer(text):
        word = m.group(0)
        if (
            is_roman_numeral(word)
            and (m.start() == 0 or not _WORD_JOIN_RE.match(text[m.start() - 1]))
            and (m.end() == n or not _WORD_JOIN_RE.match(text[m.end()]))
        ):
            continue
        found.append(word)
    return found


def word_counts(text: str) -> tuple[int, int]:
    """Return ``(ukrainian_words, english_words)``."""
    return len(UK_WORD_RE.findall(text)), len(find_english_words(text))


def preview_text(text: str, limit: int = PREVIEW_CHARS) -> str:
    return " ".join(text.split())[:limit]


def _make_row(block: str, origin: str, text: str, *, from_tool: bool) -> CountRow:
    uk, en = word_counts(text)
    return CountRow(block=block, origin=origin, uk_words=uk, en_words=en, preview=preview_text(text), from_tool=from_tool, full_text=text)


def _iter_jsonl(path: Path, *, strict_label: str | None = None) -> Iterator[Mapping[str, Any]]:
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except ValueError as exc:
            if strict_label is not None:
                raise ValueError(f"invalid JSON in {strict_label} at line {line_no}") from exc
            continue
        if isinstance(obj, Mapping):
            yield obj


def _load_meta(out_dir: Path) -> dict[str, Any]:
    meta_path = out_dir / _META_FILE
    if not meta_path.is_file():
        return {}
    loaded = json_depth.loads(meta_path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    return dict(loaded) if isinstance(loaded, Mapping) else {}


def load_allow_rest(path: Path | None) -> tuple[str, ...]:
    """Read verbatim allowed text blocks from ``--allow-rest FILE`` (separated by ``---`` lines)."""
    if path is None:
        return ()
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return ()
    return tuple(p.strip("\r\n") for p in re.split(r"\r?\n---\r?\n", raw) if p.strip("\r\n"))


def strip_allowed_text(text: str, allow_rest: Sequence[str]) -> str:
    residual = text
    for allowed in sorted(allow_rest, key=len, reverse=True):
        if allowed:
            residual = residual.replace(allowed, "")
    return residual


def find_english_violations(
    report: CountReport,
    *,
    allow_rest: Sequence[str] = (),
    max_english_words: int = ENGLISH_BLOCK_WORD_LIMIT,
    check_tool_descriptions: bool = False,
) -> list[EnglishViolation]:
    """Find every visible checked block with unallowed English words (tool answers never fail)."""
    violations: list[EnglishViolation] = []
    for row in report.rows:
        if not row.visible:
            continue
        if row.from_tool and not (check_tool_descriptions and row.block in _TOOL_DESC_BLOCKS):
            continue
        residual = strip_allowed_text(row.full_text or row.preview, allow_rest)
        words = tuple(find_english_words(residual))
        if len(words) > max_english_words:
            violations.append(EnglishViolation(block=row.block, origin=row.origin, words=words, text=residual.strip()))
    return violations


def find_tool_answer_latin_words(report: CountReport) -> dict[str, int]:
    """Return counts of Latin/English words remaining in tool answers (reported, never fatal)."""
    counts: Counter[str] = Counter()
    for row in report.rows:
        if row.visible and row.from_tool and row.block in {"tool answer", "file read"}:
            counts.update(find_english_words(row.full_text or row.preview))
    return dict(counts.most_common())


def format_violations(violations: Sequence[EnglishViolation]) -> str:
    lines = ["Refused: unallowed English words found in Ukrainian start:"]
    for v in violations:
        lines.append(f"  - place: {v.block} ({v.origin}) | words ({len(v.words)}): {', '.join(v.words)}")
        lines.append(f"    text: {' '.join(v.text.split())}")
    return "\n".join(lines)


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(parts)
    if isinstance(content, Mapping):
        for key in ("text", "output"):
            if isinstance(value := content.get(key), str):
                return value
        return json.dumps(content, ensure_ascii=False)
    return ""


def _extract_dynamic_tool_output(content_items: Any) -> str:
    if not isinstance(content_items, list):
        return ""
    return "\n".join(item["text"] for item in content_items if isinstance(item, Mapping) and isinstance(item.get("text"), str))


def _format_arguments(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    return "" if raw is None else json.dumps(raw, ensure_ascii=False, indent=2)


def _parse_agy_session(
    path: Path,
) -> tuple[CountReport, list[_LookupRecord], list[_ThoughtRecord], list[str], bool]:
    """Parse an AGY transcript JSONL once for both ``count`` and ``page``."""
    rows: list[CountRow] = [
        CountRow("basic instructions", "cli", None, None, f"{NOT_VISIBLE} (AGY transcript omits system instructions)", False, False),
        CountRow("tool descriptions", "cli", None, None, f"{NOT_VISIBLE} (AGY transcript omits tool schemas)", True, False),
    ]
    input_tokens: int | None = None
    pending_calls: list[tuple[str, str, bool]] = []
    lookups: list[_LookupRecord] = []
    thoughts: list[_ThoughtRecord] = []
    answers: list[str] = []
    has_hidden = False

    for event in _iter_jsonl(path, strict_label="AGY transcript"):
        etype = str(event.get("type") or "")
        source = str(event.get("source") or "unknown").lower()
        if etype == "USER_INPUT":
            rows.append(_make_row("user message", source, _extract_content_text(event.get("content")), from_tool=False))
        elif etype == "SYSTEM_MESSAGE":
            rows.append(_make_row("system message", source, _extract_content_text(event.get("content")), from_tool=False))
        elif etype == "PLANNER_RESPONSE":
            if input_tokens is None and isinstance(event.get("input_tokens"), int):
                input_tokens = event["input_tokens"]
            thought_txt = event.get("thought") or event.get("thinking")
            if isinstance(thought_txt, str) and thought_txt.strip():
                thoughts.append(_ThoughtRecord(visible_text=thought_txt.strip()))
            elif isinstance(event.get("thinking_tokens"), int) and event["thinking_tokens"] > 0:
                has_hidden = True
            if isinstance(event.get("content"), str) and event["content"].strip():
                answers.append(event["content"])
            for call in event.get("tool_calls") or ():
                if not isinstance(call, Mapping):
                    continue
                name, args = str(call.get("name") or "tool"), call.get("args")
                if name == "call_mcp_tool" and isinstance(args, Mapping):
                    srv, tool = args.get("ServerName"), args.get("ToolName")
                    if isinstance(srv, str) and isinstance(tool, str):
                        name, args = f"{srv}/{tool}", args.get("Arguments")
                pending_calls.append((name, _format_arguments(args), name in _FILE_READ_TOOLS))
        elif etype in {"GENERIC", "MCP_TOOL"}:
            if pending_calls:
                origin, args_str, is_read = pending_calls.pop(0)
                if isinstance(event.get("tool_name"), str) and event["tool_name"]:
                    origin = event["tool_name"]
            else:
                origin = str(event.get("tool_name") or etype.lower())
                args_str, is_read = "", origin in _FILE_READ_TOOLS
            payload = event.get("content")
            if payload is None:
                payload = event.get("output") if event.get("output") is not None else event.get("result")
            text = _extract_content_text(payload)
            rows.append(_make_row("file read" if origin in _FILE_READ_TOOLS else "tool answer", origin, text, from_tool=True))
            lookups.append(
                _LookupRecord(
                    kind="command" if origin in {"run_command", "shell", "exec_command"} else "tool call",
                    name=origin,
                    arguments=args_str,
                    answer=text,
                    reads_file=is_read,
                )
            )

    for name, args_str, is_read in pending_calls:
        lookups.append(
            _LookupRecord(
                kind="command" if name in {"run_command", "shell", "exec_command"} else "tool call",
                name=name,
                arguments=args_str,
                answer="(no output recorded)",
                reads_file=is_read,
            )
        )
    return CountReport(cli="agy", session_path=path, rows=tuple(rows), input_tokens=input_tokens), lookups, thoughts, answers, has_hidden


def parse_agy_transcript(path: Path) -> CountReport:
    """Parse an AGY transcript JSONL into received-input rows."""
    return _parse_agy_session(path)[0]


def _parse_codex_app_server_session(
    path: Path, *, out_dir: Path | None = None, captured_answers: set[tuple[Path, str, str]] | None = None
) -> tuple[CountReport, list[_LookupRecord], list[_ThoughtRecord], list[str], bool]:
    """Parse ``app_server_events.jsonl`` once for both ``count`` and ``page``."""
    rows: list[CountRow] = []
    base_dir = out_dir if out_dir is not None else path.parent
    instructions_file = base_dir / "instructions.md"
    if instructions_file.is_file():
        inst_text = instructions_file.read_text(encoding="utf-8")
        if inst_text.strip():
            rows.append(_make_row("developer message", "instructions.md", inst_text, from_tool=False))

    lookups: list[_LookupRecord] = []
    thoughts: list[_ThoughtRecord] = []
    answers: list[str] = []
    seen_users: set[str] = set()
    seen_tools: set[str] = set()
    seen_reasoning: set[str] = set()
    seen_answers: set[str] = set()
    pending_tools: dict[str, tuple[str, str]] = {}
    summary_deltas: dict[str, dict[int, list[str]]] = {}
    content_deltas: dict[str, dict[int, list[str]]] = {}
    agent_deltas: dict[str, list[str]] = {}
    first_input_tokens: int | None = None
    total_tokens: dict[str, int] | None = None
    reasoning_output_tokens = 0
    has_hidden = False

    token_keys = ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens", "outputTokens", "reasoningOutputTokens", "totalTokens")

    for event in _iter_jsonl(path, strict_label="app-server events"):
        method, params = event.get("method"), event.get("params")
        if not isinstance(method, str) or not isinstance(params, Mapping):
            continue
        if method == "item/tool/call":
            if cid := str(params.get("callId") or ""):
                pending_tools[cid] = (str(params.get("tool") or "tool"), _format_arguments(params.get("arguments")))
        elif method == "item/reasoning/summaryTextDelta":
            if (iid := str(params.get("itemId") or "")) and isinstance(params.get("delta"), str):
                summary_deltas.setdefault(iid, {}).setdefault(int(params.get("summaryIndex") or 0), []).append(params["delta"])
        elif method == "item/reasoning/textDelta":
            if (iid := str(params.get("itemId") or "")) and isinstance(params.get("delta"), str):
                content_deltas.setdefault(iid, {}).setdefault(int(params.get("contentIndex") or 0), []).append(params["delta"])
        elif method == "item/agentMessage/delta":
            if isinstance(params.get("delta"), str):
                agent_deltas.setdefault(str(params.get("itemId") or "_default"), []).append(params["delta"])
        elif method == "thread/tokenUsage/updated":
            tu = params.get("tokenUsage")
            if isinstance(tu, Mapping):
                last, total = tu.get("last"), tu.get("total")
                if first_input_tokens is None:
                    for src in (last, total):
                        if isinstance(src, Mapping) and isinstance(src.get("inputTokens"), int):
                            first_input_tokens = src["inputTokens"]
                            break
                if isinstance(total, Mapping):
                    parsed = {k: total[k] for k in token_keys if isinstance(total.get(k), int)}
                    if parsed:
                        total_tokens = parsed
                    if isinstance(total.get("reasoningOutputTokens"), int):
                        reasoning_output_tokens = max(reasoning_output_tokens, total["reasoningOutputTokens"])
        elif method == "item/completed":
            item = params.get("item")
            if not isinstance(item, Mapping):
                continue
            itype, iid = item.get("type"), str(item.get("id") or "")
            if itype == "userMessage":
                if iid and iid in seen_users:
                    continue
                if iid:
                    seen_users.add(iid)
                rows.append(_make_row("user message", "user", _extract_content_text(item.get("content")), from_tool=False))
            elif itype == "dynamicToolCall":
                if iid and iid in seen_tools:
                    continue
                if iid:
                    seen_tools.add(iid)
                    pending_tools.pop(iid, None)
                tname = str(item.get("tool") or "tool")
                ans = _extract_dynamic_tool_output(item.get("contentItems"))
                if captured_answers and (path, iid, ans) in captured_answers:
                    continue
                rows.append(_make_row("tool answer", tname, ans, from_tool=True))
                lookups.append(_LookupRecord("tool call", tname, _format_arguments(item.get("arguments")), ans))
            elif itype == "reasoning":
                if iid and iid in seen_reasoning:
                    continue
                if iid:
                    seen_reasoning.add(iid)
                parts = [s.strip() for s in (item.get("summary") or ()) if isinstance(s, str) and s.strip()]
                if not parts and iid in summary_deltas:
                    parts = [j for i in sorted(summary_deltas[iid]) if (j := "".join(summary_deltas[iid][i]).strip())]
                cparts = [c.strip() for c in (item.get("content") or ()) if isinstance(c, str) and c.strip()]
                if not cparts and iid in content_deltas:
                    cparts = [j for i in sorted(content_deltas[iid]) if (j := "".join(content_deltas[iid][i]).strip())]
                parts.extend(cparts)
                if parts:
                    thoughts.append(_ThoughtRecord(visible_text="\n\n".join(parts)))
                else:
                    has_hidden = True
                    thoughts.append(_ThoughtRecord("", "Reasoning item completed with no summary text exposed by the provider."))
            elif itype == "agentMessage":
                if iid and iid in seen_answers:
                    continue
                if iid:
                    seen_answers.add(iid)
                if isinstance(item.get("text"), str) and item["text"].strip():
                    answers.append(item["text"])
        elif method == "turn/completed":
            turn = params.get("turn")
            for item in (turn.get("items") or ()) if isinstance(turn, Mapping) else ():
                if isinstance(item, Mapping) and item.get("type") == "agentMessage":
                    iid = str(item.get("id") or "")
                    if iid and iid in seen_answers:
                        continue
                    if iid:
                        seen_answers.add(iid)
                    if isinstance(item.get("text"), str) and item["text"].strip() and item["text"] not in answers:
                        answers.append(item["text"])

    for iid, idx_map in summary_deltas.items():
        if iid not in seen_reasoning:
            parts = [j for i in sorted(idx_map) if (j := "".join(idx_map[i]).strip())]
            if parts:
                thoughts.append(_ThoughtRecord(visible_text="\n\n".join(parts)))
    if not answers:
        for iid, chunks in agent_deltas.items():
            if iid not in seen_answers and (joined := "".join(chunks).strip()):
                answers.append(joined)
    for tname, args_str in pending_tools.values():
        lookups.append(_LookupRecord("tool call", tname, args_str, "(no output recorded)"))
    if reasoning_output_tokens > 0 and not any(t.visible_text for t in thoughts):
        has_hidden = True

    report = CountReport("codex", path, tuple(rows), first_input_tokens, token_usage=total_tokens)
    return report, lookups, thoughts, answers, has_hidden


def parse_codex_app_server_events(path: Path, *, out_dir: Path | None = None) -> CountReport:
    """Parse ``app_server_events.jsonl`` from an isolated ``codex app-server`` run."""
    return _parse_codex_app_server_session(path, out_dir=out_dir)[0]


def _detect_session_record(out_dir: Path) -> tuple[str, Path]:
    """Locate ``(cli, session_file)`` inside ``out_dir``."""
    meta = _load_meta(out_dir)
    cli = meta.get("cli")
    rel = meta.get("session_record")
    if cli == "agy" and isinstance(rel, str) and rel and (cand := (out_dir / rel).resolve()).is_file():
        return "agy", cand
    is_request_only = meta.get("mode") == "request"
    ev_rel = meta.get("events_record")
    if not is_request_only and cli == "codex" and isinstance(ev_rel, str) and ev_rel and (ev := (out_dir / ev_rel).resolve()).is_file():
        return "codex", ev
    if not is_request_only and (ev_direct := (out_dir / _APP_SERVER_EVENTS_FILE).resolve()).is_file():
        return "codex", ev_direct
    for pattern in ("transcript_full.jsonl", "transcript.jsonl"):
        if hits := sorted(out_dir.rglob(pattern)):
            return "agy", hits[-1]
    for cand in sorted(out_dir.rglob("*.jsonl")):
        if cand.name in {"stdout.jsonl", _APP_SERVER_EVENTS_FILE, "sources_layer_record.jsonl"}:
            continue
        first = next(_iter_jsonl(cand), None)
        if first and str(first.get("type") or "") in {"USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE", "GENERIC", "MCP_TOOL"}:
            return "agy", cand
    raise FileNotFoundError(f"no Codex app-server event log or AGY transcript found under {out_dir}")


def _format_schema_properties(schema: Mapping[str, Any], prefix: str = "") -> list[str]:
    props = schema.get("properties")
    if not isinstance(props, Mapping) or not props:
        return []
    lines: list[str] = []
    for pname, pspec in props.items():
        qualified = f"{prefix}.{pname}" if prefix else str(pname)
        if not isinstance(pspec, Mapping):
            lines.append(qualified)
            continue
        vals: list[str] = []
        if isinstance(pspec.get("enum"), list):
            vals.extend(v for v in pspec["enum"] if isinstance(v, str))
        items_s = pspec.get("items")
        if isinstance(items_s, Mapping) and isinstance(items_s.get("enum"), list):
            vals.extend(v for v in items_s["enum"] if isinstance(v, str))
        raw_def = pspec.get("default")
        if isinstance(raw_def, str):
            vals.append(raw_def)
        elif isinstance(raw_def, list):
            vals.extend(v for v in raw_def if isinstance(v, str))
        line = f"{qualified}: {pdesc}" if (pdesc := str(pspec.get("description") or "").strip()) else qualified
        if vals:
            line += " [" + ", ".join(dict.fromkeys(vals)) + "]"
        lines.append(line)
        if isinstance(pspec.get("properties"), Mapping):
            lines.extend(_format_schema_properties(pspec, prefix=qualified))
        if isinstance(items_s, Mapping) and isinstance(items_s.get("properties"), Mapping):
            lines.extend(_format_schema_properties(items_s, prefix=f"{qualified}[]"))
    return lines


def _is_kmu_2010_ukrainian_tool_name(wire_tool_name: str, description: str) -> bool:
    """Return True iff ``wire_tool_name`` is the KMU-2010 transliteration of the Cyrillic ``<name>: `` prefix."""
    if not wire_tool_name or ":" not in description:
        return False
    prefix = description.split(":", 1)[0].strip()
    if not prefix or not UK_WORD_RE.search(prefix) or find_english_words(prefix):
        return False
    try:
        return sources_layer.wire_name(prefix) == wire_tool_name
    except ValueError:
        return False


def _format_tool_schema_text(tool: Mapping[str, Any]) -> str:
    name = str(tool.get("name") or "")
    desc = str(tool.get("description") or "").strip()
    schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), Mapping) else tool.get("parameters")
    parts: list[str] = []
    if name and not _is_kmu_2010_ukrainian_tool_name(name, desc):
        parts.append(name)
    if desc:
        parts.append(desc)
    if isinstance(schema, Mapping) and (plines := _format_schema_properties(schema)):
        parts.append("; ".join(plines))
    return "\n".join(parts)


def _extract_request_tool_rows(tools: Sequence[Any], prefix: str = "") -> list[CountRow]:
    rows: list[CountRow] = []
    for entry in tools:
        if not isinstance(entry, Mapping):
            continue
        etype, raw_name, nested = str(entry.get("type") or ""), str(entry.get("name") or "").strip(), entry.get("tools")
        if etype == "namespace" or (isinstance(nested, list) and nested):
            ns_name = f"{prefix}/{raw_name}" if prefix and raw_name else (raw_name or prefix or "namespace")
            if ns_desc := str(entry.get("description") or "").strip():
                rows.append(_make_row("tool namespace", ns_name, ns_desc, from_tool=True))
            if isinstance(nested, list):
                rows.extend(_extract_request_tool_rows(nested, prefix=ns_name))
            continue
        tname = raw_name or etype or "tool"
        origin = f"{prefix}/{tname}" if prefix else tname
        rows.append(_make_row("sent as tool description", origin, _format_tool_schema_text(entry), from_tool=True))
    return rows


def parse_codex_request(path: Path) -> CountReport:
    """Parse a captured Codex Responses API request body JSON into exact received-input rows."""
    body = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(body, Mapping):
        raise ValueError(f"captured request body must be a JSON object: {path}")
    rows: list[CountRow] = []
    if isinstance(inst := body.get("instructions"), str) and inst.strip():
        rows.append(_make_row("basic instructions", "request.instructions", inst, from_tool=False))

    raw_input = body.get("input")
    call_names: dict[str, str] = {}
    if isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, Mapping):
                continue
            itype = str(item.get("type") or "")
            if itype == "message":
                role = str(item.get("role") or "unknown").lower()
                if role != "assistant":
                    rows.append(_make_row(f"{role} message", role, _extract_content_text(item.get("content")), from_tool=False))
            elif itype == "additional_tools" and isinstance(item.get("tools"), list):
                rows.extend(_extract_request_tool_rows(item["tools"]))
            elif itype in {"function_call", "custom_tool_call", "mcp_tool_call"}:
                if isinstance(item.get("call_id"), str) and isinstance(item.get("name"), str) and item["name"]:
                    call_names[item["call_id"]] = item["name"]
            elif itype in _CODEX_TOOL_OUTPUT_TYPES:
                cid = str(item.get("call_id") or "")
                origin = str(item.get("name") or call_names.get(cid) or "tool")
                rows.append(_make_row("tool answer", origin, _extract_content_text(item.get("output")), from_tool=True))
    elif isinstance(raw_input, str) and raw_input.strip():
        rows.append(_make_row("user message", "user", raw_input, from_tool=False))

    if isinstance(body.get("tools"), list) and body["tools"]:
        rows.extend(_extract_request_tool_rows(body["tools"]))

    return CountReport(
        cli="codex",
        session_path=path,
        rows=tuple(rows),
        tool_descriptions_source=f"Captured directly from the exact Codex Responses API request body ({path.name}).",
    )


def _detect_request_record(out_dir: Path) -> Path | None:
    rel = _load_meta(out_dir).get("request_record")
    if isinstance(rel, str) and rel and (cand := (out_dir / rel).resolve()).is_file():
        return cand
    direct = (out_dir / _REQUEST_BODY_FILE).resolve()
    return direct if direct.is_file() else None


def _load_tool_description_rows(out_dir: Path) -> tuple[list[CountRow], str | None]:
    path = out_dir / _TOOL_DESC_FILE
    if not path.is_file():
        return [], None
    data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(data, Mapping):
        return [], None
    server_name = str(data.get("server_name") or "sources")
    source_note = str(data.get("source") or f"Queried directly from '{server_name}' via tools/list.")
    raw_tools = data.get("tools")
    if not isinstance(raw_tools, list):
        return [], source_note
    rows = [
        _make_row("sent as tool description", f"{server_name}/{entry.get('name') or 'tool'}", _format_tool_schema_text(entry), from_tool=True)
        for entry in raw_tools
        if isinstance(entry, Mapping)
    ]
    return rows, source_note


def _merge_tool_rows(base: CountReport, out_dir: Path, request_path: Path | None) -> CountReport:
    if base.cli == "codex" and request_path is not None:
        req_report = parse_codex_request(request_path)
        answer_rows = [r for r in base.rows if r.from_tool and r.block in {"tool answer", "file read"}]
        return CountReport(base.cli, base.session_path, tuple([*req_report.rows, *answer_rows]), base.input_tokens, req_report.tool_descriptions_source, base.token_usage)
    tool_rows, tool_source = _load_tool_description_rows(out_dir)
    if not tool_rows and tool_source is None:
        return base
    if base.cli == "codex":
        return CountReport(base.cli, base.session_path, tuple([*tool_rows, *base.rows]), base.input_tokens, tool_source, base.token_usage)
    merged: list[CountRow] = []
    for row in base.rows:
        merged.append(row)
        if not row.visible and row.block == "tool descriptions":
            merged.extend(tool_rows)
    return CountReport(base.cli, base.session_path, tuple(merged), base.input_tokens, tool_source, base.token_usage)


def count_session(out_dir: Path) -> CountReport:
    """Detect and parse the captured requests or session record inside ``out_dir``."""
    return _read_session(out_dir)[0]


def _read_session(out_dir: Path) -> tuple[CountReport, list[_LookupRecord], list[_ThoughtRecord], list[str], bool]:
    """Read one output folder for both ``count`` and ``page``, with what a captured request #2 adds."""
    request_path = _detect_request_record(out_dir)
    rows, test_calls, captured_answers = _read_second_request(request_path) if request_path is not None else ([], [], set())
    lookups: list[_LookupRecord] = []
    thoughts: list[_ThoughtRecord] = []
    answers: list[str] = []
    has_hidden = False
    try:
        cli, session_path = _detect_session_record(out_dir)
    except FileNotFoundError:
        if request_path is None:
            raise
        report = parse_codex_request(request_path)
    else:
        if cli == "codex":
            base, lookups, thoughts, answers, has_hidden = _parse_codex_app_server_session(
                session_path, out_dir=out_dir, captured_answers=captured_answers
            )
        else:
            base, lookups, thoughts, answers, has_hidden = _parse_agy_session(session_path)
        report = _merge_tool_rows(base, out_dir, request_path)
    if request_path is not None:
        report, lookups = replace(report, rows=(*report.rows, *rows)), [*test_calls, *lookups]
    return report, lookups, thoughts, answers, has_hidden


def _format_token_bits(tu: Mapping[str, int], *, sep: str) -> list[str]:
    labels = (("inputTokens", "in"), ("cachedInputTokens", "cached"), ("outputTokens", "out"), ("reasoningOutputTokens", "reasoning"), ("totalTokens", "total"))
    return [f"{lbl}{sep}{tu[k]}" for k, lbl in labels if k in tu]


def format_table(report: CountReport) -> str:
    """Format a :class:`CountReport` as a fixed-width Markdown table plus summary."""
    headers = ("Block", "Sender", "UK", "EN", "First 80 chars")
    body = [
        (
            r.block,
            r.origin,
            str(r.uk_words) if r.visible and r.uk_words is not None else NOT_VISIBLE,
            str(r.en_words) if r.visible and r.en_words is not None else NOT_VISIBLE,
            r.preview.replace("|", "\\|"),
        )
        for r in report.rows
    ]
    widths = [max(len(headers[i]), *(len(r[i]) for r in body)) for i in range(5)] if body else [len(h) for h in headers]

    def _fmt(cells: Sequence[str]) -> str:
        return "| " + " | ".join(cells[i].ljust(widths[i]) for i in range(5)) + " |"

    lines = [_fmt(headers), "| " + " | ".join("-" * w for w in widths) + " |", *(_fmt(r) for r in body), ""]
    non_tool_uk = sum(r.uk_words or 0 for r in report.rows if not r.from_tool and r.visible)
    non_tool_en = sum(r.en_words or 0 for r in report.rows if not r.from_tool and r.visible)
    tool_uk = sum(r.uk_words or 0 for r in report.rows if r.from_tool and r.visible)
    tool_en = sum(r.en_words or 0 for r in report.rows if r.from_tool and r.visible)
    summary = f"CLI: {report.cli} | visible non-tool words: UK={non_tool_uk} EN={non_tool_en} | visible tool words: UK={tool_uk} EN={tool_en}"
    if report.input_tokens is not None:
        summary += f" | turn-1 input_tokens={report.input_tokens}"
    if report.token_usage and (tbits := _format_token_bits(report.token_usage, sep="=")):
        summary += " | tokens(" + ", ".join(tbits) + ")"
    lines.append(summary)
    if report.tool_descriptions_source:
        lines.append(f"Tool descriptions source: {report.tool_descriptions_source}")
    if answer_latin := find_tool_answer_latin_words(report):
        lines.append("Remaining Latin words in tool answers (do not stop work): " + ", ".join(f"{w} ({c})" for w, c in answer_latin.items()))
    if hidden := [r.block for r in report.rows if not r.visible]:
        lines.append(f"Not visible in CLI record: {', '.join(hidden)}")
    if report.session_path.name in {_REQUEST_BODY_FILE, _REQUEST_BODY_2_FILE} and (
        english_rows := [r for r in report.rows if r.visible and (r.en_words or 0) > 0]
    ):
            lines.extend(["", "Full text of request blocks containing English:"])
            for r in english_rows:
                lines.extend([f"- {r.block} ({r.origin}) [EN={r.en_words}]:", f"  {r.full_text}"])
    return "\n".join(lines)


def _role_model_and_effort(role: str) -> tuple[str, str | None]:
    defaults = load_agent_defaults()
    if role == "writer":
        profile = defaults["codex_home"]["profiles"]["astra_advisor_high"]
        return str(profile["model"]), str(profile["effort"])
    if role == "reviewer":
        return str(defaults["acpx"]["acpx-agy-shadow"]["default_model"]), None
    raise ValueError(f"unsupported role: {role!r}")


def _sources_launch() -> tuple[Path, Path]:
    py_bin, server = sources_server_launch()
    venv_py = review_server_checkout() / ".venv" / "bin" / "python"
    return (venv_py if venv_py.is_file() else py_bin), server


@dataclass(frozen=True)
class _McpServerSpec:
    name: str
    command: str
    args: tuple[str, ...]
    env: dict[str, str]
    allowed_tools: tuple[str, ...] | None
    denied_tools: tuple[str, ...] = ()

    def to_meta(self) -> dict[str, Any]:
        return {"name": self.name, "command": self.command, "args": list(self.args), "env": dict(self.env)}


def _sources_layer_env() -> dict[str, str]:
    pkg_root = str(Path(__file__).resolve().parents[2])
    pp = [pkg_root]
    for item in (os.environ.get("PYTHONPATH") or "").split(os.pathsep):
        if item and (abs_item := os.path.abspath(item)) not in pp:
            pp.append(abs_item)
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "PYTHONPATH": os.pathsep.join(pp)}
    for key in ("LU_PRODUCT_ROOT", "LU_STATE_ROOT", "LU_HOST_CONTEXT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def _resolve_mcp_server(
    tools_file: Path | None,
    *,
    only_tools_file: Path | None = None,
    names_mode: str = "latin",
    record_path: Path | None = None,
) -> _McpServerSpec:
    """Resolve the stdio MCP server for AGY reviewer runs (``sources`` or ``sources_layer``)."""
    if tools_file is not None and only_tools_file is not None:
        raise ValueError("cannot combine --tools and --only-tools")
    python_bin, sources_server = _sources_launch()
    readers, writers = sources_tool_sets(sources_server)
    if tools_file is not None:
        resolved = tools_file.resolve()
        table = sources_layer.load_tools_table(resolved, readers=readers)
        declared = None if names_mode == "cyrillic" else tuple(t.exposed_name(names_mode) for t in table.tools)
        args = ["-m", "lu_machinery.ops.sources_layer", "--tools", str(resolved), "--names", names_mode]
        if record_path is not None:
            args.extend(["--record", str(record_path)])
        return _McpServerSpec(table.server_wire_name, str(Path(sys.executable)), tuple(args), _sources_layer_env(), declared)

    base_env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
    if only_tools_file is not None:
        resolved = only_tools_file.resolve()
        selected = tuple(t.old_name for t in sources_layer.load_tools_table(resolved, readers=readers).tools)
        denied = tuple(sorted((set(readers) | set(writers)) - set(selected)))
        args = ["-m", "lu_machinery.ops.sources_layer", "--only-tools", str(resolved)]
        if record_path is not None:
            args.extend(["--record", str(record_path)])
        return _McpServerSpec("sources", str(Path(sys.executable)), tuple(args), _sources_layer_env(), selected, denied)
    return _McpServerSpec("sources", str(python_bin), tuple(sources_server_args(sources_server)), base_env, readers, writers)


def _stage_files(files_dir: Path, work_dir: Path) -> list[str]:
    root = files_dir.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"files folder not found: {files_dir}")
    staged: list[str] = []
    for entry in sorted(root.rglob("*")):
        rel = entry.relative_to(root)
        if entry.is_symlink():
            raise ValueError(f"refusing symlink in --files folder: {rel}")
        dest = work_dir / rel
        if entry.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
        elif entry.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(entry, dest)
            os.chmod(dest, 0o400)
            staged.append(rel.as_posix())
    return staged


def _render_app_server_codex_config(*, recorder_base_url: str | None = None) -> str:
    """Render minimal Codex ``config.toml`` for isolated ``app-server`` dynamic-tool runs."""
    lines = [
        "# Auto-generated by lu_machinery.ops.clean_start (isolated dynamic tools).",
        'approval_policy = "never"',
        'sandbox_mode = "read-only"',
        "project_doc_max_bytes = 0",
    ]
    if recorder_base_url is not None:
        lines.append(f"model_provider = {json.dumps(_RECORDER_PROVIDER_NAME)}")
    lines.extend(["", "[skills.bundled]", "enabled = false"])
    if recorder_base_url is not None:
        lines.extend(
            [
                "",
                f"[model_providers.{_RECORDER_PROVIDER_NAME}]",
                'name = "Local Recorder"',
                f"base_url = {json.dumps(recorder_base_url)}",
                'wire_api = "responses"',
                f"env_key = {json.dumps(_RECORDER_ENV_KEY)}",
                "supports_websockets = false",
            ]
        )
    return "\n".join(lines) + "\n"


def _to_dynamic_tool_spec(tool: Mapping[str, Any]) -> dict[str, Any]:
    raw_schema = tool.get("inputSchema")
    return {
        "type": "function",
        "name": str(tool.get("name") or ""),
        "description": str(tool.get("description") or ""),
        "inputSchema": dict(raw_schema) if isinstance(raw_schema, Mapping) else {"type": "object", "properties": {}},
    }


class _DynamicToolBridge:
    """In-process dynamic-tool provider backed by ``sources_layer`` (Ukrainian) or upstream ``sources`` (English)."""

    def __init__(
        self,
        *,
        tools_file: Path | None = None,
        only_tools_file: Path | None = None,
        record_path: Path | None = None,
        upstream: sources_layer.UpstreamClient | None = None,
    ) -> None:
        if tools_file is not None and only_tools_file is not None:
            raise ValueError("cannot combine --tools and --only-tools")
        self.tools_file = tools_file.resolve() if tools_file is not None else None
        self.only_tools_file = only_tools_file.resolve() if only_tools_file is not None else None
        self.record_path = record_path
        self._injected_upstream = upstream
        self._upstream: sources_layer.UpstreamClient | None = None
        self._layer: sources_layer.SourcesLayerServer | None = None
        self._allowed_english: tuple[str, ...] | None = None
        self._allowed_english_set: frozenset[str] = frozenset()
        self.server_name = "sources"

    def __enter__(self) -> _DynamicToolBridge:
        if self._injected_upstream is not None:
            self._upstream = self._injected_upstream
        else:
            cmd, env = sources_layer.default_sources_command()
            self._upstream = sources_layer.StdioUpstreamClient(cmd, env=env)
        readers, _ = sources_tool_sets(_sources_launch()[1])
        if self.tools_file is not None:
            table = sources_layer.load_tools_table(self.tools_file, readers=readers)
            self.server_name = table.server_wire_name
            self._layer = sources_layer.SourcesLayerServer(table, self._upstream, record_path=self.record_path, names="latin")
            return self
        if self.only_tools_file is not None:
            table = sources_layer.load_tools_table(self.only_tools_file, readers=readers)
            self._layer = sources_layer.SourcesLayerServer(table, self._upstream, record_path=self.record_path, only_tools=True)
            self.server_name = "sources"
            return self
        self._allowed_english = tuple(readers)
        self._allowed_english_set = frozenset(self._allowed_english)
        self.server_name = "sources"
        return self

    def __exit__(self, *_: Any) -> None:
        if self._upstream is not None:
            self._upstream.close()
            self._upstream = None

    def list_dynamic_tools(self) -> list[dict[str, Any]]:
        if self._layer is not None:
            return [_to_dynamic_tool_spec(t) for t in self._layer.list_exposed_tools()]
        if self._upstream is None or self._allowed_english is None:
            raise RuntimeError("the dictionary tools are not started")
        by_name = {str(t["name"]): t for t in self._upstream.list_tools() if isinstance(t, Mapping) and isinstance(t.get("name"), str)}
        if missing := [n for n in self._allowed_english if n not in by_name]:
            raise RuntimeError(f"configured English tools missing from upstream sources server: {missing!r}")
        return [_to_dynamic_tool_spec(by_name[n]) for n in self._allowed_english]

    def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if self._layer is not None:
            return sources_layer.mcp_reply_to_dynamic_tool_response(self._layer.call_exposed_tool(tool_name, arguments))
        if self._upstream is None:
            raise RuntimeError("the dictionary tools are not started")
        if tool_name not in self._allowed_english_set:
            return {"contentItems": [{"type": "inputText", "text": f"Unknown or disallowed tool: {tool_name}"}], "success": False}
        try:
            reply = self._upstream.call_tool(tool_name, arguments)
        except sources_layer.UpstreamError as exc:
            return {"contentItems": [{"type": "inputText", "text": str(exc)}], "success": False}
        return sources_layer.mcp_reply_to_dynamic_tool_response(reply)


@dataclass(frozen=True)
class _AppServerRunResult:
    events: tuple[dict[str, Any], ...]
    final_answer: str
    turn_status: str
    turn_error: str | None
    stderr: str
    returncode: int
    thread_id: str | None
    turn_id: str | None


def _format_app_server_error(error: Any) -> str:
    if isinstance(error, Mapping):
        parts = [str(error["message"])] if isinstance(error.get("message"), str) and error["message"] else []
        if error.get("codexErrorInfo"):
            parts.append(f"info={error['codexErrorInfo']}")
        if error.get("additionalDetails"):
            parts.append(str(error["additionalDetails"]))
        if parts:
            return " | ".join(parts)
    return str(error)


def _run_codex_app_server(
    *,
    codex_bin: str,
    work_dir: Path,
    env: Mapping[str, str],
    model: str,
    effort: str,
    instructions_text: str,
    prompt_text: str,
    dynamic_tools: Sequence[Mapping[str, Any]],
    tool_caller: Callable[[str, Mapping[str, Any]], dict[str, Any]],
    timeout: float,
    disable_compression: bool = False,
    summary: str = "auto",
) -> _AppServerRunResult:
    """Drive one isolated ephemeral turn over ``codex app-server --stdio``."""
    cmd = [codex_bin, "app-server", "--stdio"]
    if disable_compression:
        cmd.extend(["--disable", "enable_request_compression"])

    events: list[dict[str, Any]] = []
    thread_id: str | None = None
    turn_id: str | None = None
    turn_status, turn_error, fatal_error = "incomplete", None, None
    agent_messages: list[str] = []
    delta_chunks: list[str] = []

    # No shell: the program comes from PATH, and the prompt goes over stdin.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    with subprocess.Popen(cmd, cwd=work_dir, env=dict(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
        if stdin is None or stdout is None or stderr is None:
            raise RuntimeError("codex app-server has no stdio pipes")
        stderr_chunks: list[bytes] = []

        def _drain_stderr() -> None:
            while data := stderr.read(65536):
                stderr_chunks.append(data)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        def _send(payload: Mapping[str, Any]) -> None:
            stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            stdin.flush()

        deadline = time.monotonic() + timeout
        pending = b""

        def _read_next() -> dict[str, Any] | None:
            nonlocal pending
            with selectors.DefaultSelector() as sel:
                sel.register(stdout, selectors.EVENT_READ)
                while True:
                    while b"\n" in pending:
                        raw_line, pending = pending.split(b"\n", 1)
                        if text := raw_line.decode("utf-8", errors="replace").strip():
                            obj = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
                            if isinstance(obj, dict):
                                return obj
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"codex app-server timed out after {timeout}s")
                    if not sel.select(min(remaining, 1.0)):
                        continue
                    chunk = os.read(stdout.fileno(), 65536)
                    if not chunk:
                        if text := pending.decode("utf-8", errors="replace").strip():
                            pending = b""
                            obj = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
                            if isinstance(obj, dict):
                                return obj
                        return None
                    pending += chunk

        try:
            _send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "clean-start", "version": "1"}, "capabilities": {"experimentalApi": True}}})
            init_done = thread_started = False
            while (msg := _read_next()) is not None:
                events.append(msg)
                msg_id, method, raw_params = msg.get("id"), msg.get("method"), msg.get("params")
                params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}

                if not init_done and msg_id == 1 and method is None:
                    if "error" in msg:
                        fatal_error = f"initialize failed: {_format_app_server_error(msg['error'])}"
                        break
                    init_done = True
                    _send({"jsonrpc": "2.0", "method": "initialized"})
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "thread/start",
                            "params": {
                                "model": model,
                                "ephemeral": True,
                                "environments": [],
                                "baseInstructions": instructions_text,
                                "developerInstructions": "",
                                "isolatedDynamicTools": True,
                                "dynamicTools": list(dynamic_tools),
                            },
                        }
                    )
                elif init_done and not thread_started and msg_id == 2 and method is None:
                    if "error" in msg:
                        fatal_error = f"thread/start failed: {_format_app_server_error(msg['error'])}"
                        break
                    thread_obj = (msg.get("result") or {}).get("thread") if isinstance(msg.get("result"), Mapping) else None
                    if not isinstance(thread_obj, Mapping) or not isinstance(thread_obj.get("id"), str):
                        fatal_error = "thread/start response missing thread.id"
                        break
                    thread_id, thread_started = thread_obj["id"], True
                    _send({"jsonrpc": "2.0", "id": 3, "method": "turn/start", "params": {"threadId": thread_id, "input": [{"type": "text", "text": prompt_text}], "effort": effort, "summary": summary}})
                elif msg_id == 3 and method is None:
                    if "error" in msg:
                        fatal_error = f"turn/start failed: {_format_app_server_error(msg['error'])}"
                        break
                    turn_obj = (msg.get("result") or {}).get("turn") if isinstance(msg.get("result"), Mapping) else None
                    if isinstance(turn_obj, Mapping) and isinstance(turn_obj.get("id"), str):
                        turn_id = turn_obj["id"]
                elif isinstance(method, str) and "id" in msg:
                    if method == "item/tool/call":
                        raw_args = params.get("arguments")
                        if isinstance(raw_args, Mapping):
                            args_map: Mapping[str, Any] = raw_args
                        elif isinstance(raw_args, str) and raw_args.strip():
                            parsed = json_depth.loads(raw_args, max_depth=_JSON_MAX_DEPTH)
                            args_map = parsed if isinstance(parsed, Mapping) else {}
                        else:
                            args_map = {}
                        _send({"jsonrpc": "2.0", "id": msg_id, "result": tool_caller(str(params.get("tool") or ""), args_map)})
                    else:
                        _send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"unsupported server request in isolated mode: {method}"}})
                else:
                    if method == "item/agentMessage/delta" and isinstance(params.get("delta"), str):
                        delta_chunks.append(params["delta"])
                    elif method == "item/completed":
                        item = params.get("item")
                        if isinstance(item, Mapping) and item.get("type") == "agentMessage" and isinstance(item.get("text"), str) and item["text"]:
                            agent_messages.append(item["text"])
                    elif method == "error" and params.get("willRetry") is False:
                        turn_error = _format_app_server_error(params.get("error") if params.get("error") is not None else params)
                    elif method == "turn/completed":
                        raw_turn = params.get("turn")
                        turn_obj = raw_turn if isinstance(raw_turn, Mapping) else {}
                        turn_status = str(turn_obj.get("status") or "completed")
                        if isinstance(turn_obj.get("id"), str):
                            turn_id = turn_obj["id"]
                        if turn_obj.get("error") is not None:
                            turn_error = _format_app_server_error(turn_obj["error"])
                        for item in turn_obj.get("items") or ():
                            if isinstance(item, Mapping) and item.get("type") == "agentMessage" and isinstance(item.get("text"), str) and item["text"] and item["text"] not in agent_messages:
                                agent_messages.append(item["text"])
                        break
        finally:
            with contextlib.suppress(OSError):
                stdin.close()
            try:
                proc.wait(timeout=3)  # not-a-parameter: child clean-exit grace
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3)  # not-a-parameter: child SIGTERM grace
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            stderr_thread.join(timeout=2)  # not-a-parameter: stderr drain join

    final_answer = "\n\n".join(agent_messages) if agent_messages else "".join(delta_chunks)
    return _AppServerRunResult(
        events=tuple(events),
        final_answer=final_answer,
        turn_status="failed" if fatal_error else turn_status,
        turn_error=fatal_error or turn_error,
        stderr=b"".join(stderr_chunks).decode("utf-8", errors="replace"),
        returncode=proc.returncode if proc.returncode is not None else -1,
        thread_id=thread_id,
        turn_id=turn_id,
    )


def _agy_mcp_config(server: _McpServerSpec) -> dict[str, Any]:
    if server.name == "sources" and len(server.args) == 2 and server.args[0] == "-I":
        return isolated_sources_mcp_config(Path(server.command), Path(server.args[1]))
    assignments = [f"{k}={v}" for k, v in server.env.items()]
    return {"mcpServers": {server.name: {"command": "/usr/bin/env", "args": ["-i", *assignments, server.command, *server.args]}}}


def probe_mcp_tools(server: _McpServerSpec, *, timeout: float = _PROBE_TIMEOUT_S) -> list[dict[str, Any]]:
    """Query the stdio MCP server via JSON-RPC ``tools/list`` and filter to enabled tools."""
    client = sources_layer.StdioUpstreamClient([server.command, *server.args], env=server.env, timeout=timeout)
    try:
        raw_tools = client.list_tools()
    except sources_layer.UpstreamError as exc:
        raise RuntimeError(str(exc)) from exc
    finally:
        client.close()
    allowed = set(server.allowed_tools) if server.allowed_tools is not None else None
    return [
        {
            "name": name,
            "description": str(item.get("description") or ""),
            "inputSchema": item["inputSchema"] if isinstance(item.get("inputSchema"), Mapping) else {},
        }
        for item in raw_tools
        if (name := str(item.get("name") or "")) and (allowed is None or name in allowed)
    ]


def _write_tool_descriptions(out: Path, server: _McpServerSpec) -> str:
    tools = probe_mcp_tools(server)
    payload = {
        "source": f"Queried directly from the stdio MCP server {server.name!r} via JSON-RPC tools/list.",
        "server_name": server.name,
        "command": server.command,
        "args": list(server.args),
        "tools": tools,
    }
    target = out / _TOOL_DESC_FILE
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target.name


def _real_codex_auth_path() -> Path:
    auth = Path(os.environ.get("CODEX_HOME") or default_codex_home()) / "auth.json"
    if not auth.is_file():
        raise RuntimeError("Codex auth.json not found in active CODEX_HOME; sign in first")
    return auth


def _active_agy_token_path() -> Path:
    token = Path(os.environ.get("AGY_APP_DATA_DIR") or (Path.home() / ".gemini" / "antigravity-cli")) / _AGY_TOKEN_NAME
    if not token.is_file():
        raise RuntimeError(f"AGY {_AGY_TOKEN_NAME} not found in active AGY_APP_DATA_DIR; sign in first")
    return token


def _verify_agy_sources_only(agy_bin: str, work_dir: Path, env: Mapping[str, str], *, expected_server: str = "sources") -> None:
    # No shell: a fixed command of the program found on PATH.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    proc = subprocess.run([agy_bin, "mcp", "list"], cwd=work_dir, env=dict(env), capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"agy mcp list failed with exit {proc.returncode}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) != 2 or not lines[0].startswith("NAME") or not lines[1].startswith(f"{expected_server} "):
        raise RuntimeError(f"expected agy mcp list to report exclusively the {expected_server!r} server")


def _require_filter(language: str | None, tools_file: Path | None, only_tools_file: Path | None) -> None:
    """Refuse a start whose dictionary answers nothing filters, unless English was chosen explicitly."""
    if language != "en" and tools_file is None and only_tools_file is None:
        raise ValueError(
            "Refused: without --tools or --only-tools the dictionary answers reach the agent unfiltered. "
            "Give a table, or choose --language en for an English start."
        )


def _load_set_inputs(set_dir: Path, message_file: Path | None) -> tuple[Path, str, str]:
    if not set_dir.is_dir():
        raise FileNotFoundError(f"set folder not found: {set_dir}")
    instructions_path = (set_dir / "instructions.md").resolve()
    if not instructions_path.is_file():
        raise FileNotFoundError(f"instructions.md not found in {set_dir}")
    prompt_path = message_file.resolve() if message_file is not None else (set_dir / "prompt.md").resolve()
    if not prompt_path.is_file():
        raise FileNotFoundError(f"prompt file not found: {prompt_path}")
    return instructions_path, instructions_path.read_text(encoding="utf-8"), prompt_path.read_text(encoding="utf-8")


def _prepare_out_dir(out_dir: Path) -> Path:
    resolved = out_dir.resolve()
    if (resolved / _META_FILE).exists():
        raise FileExistsError(f"output directory already holds a clean_start run: {resolved}")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def _prepare_codex_dirs(out_dir: Path, instructions_text: str, files_dir: Path | None) -> tuple[Path, Path, Path, Path, list[str]]:
    out = _prepare_out_dir(out_dir)
    work_dir, codex_home, fake_home = out / "work", out / "codex-home", out / "home"
    for d in (work_dir, codex_home, fake_home):
        d.mkdir(mode=0o700)
    files_staged = _stage_files(files_dir, work_dir) if files_dir is not None else []
    (out / "instructions.md").write_text(instructions_text, encoding="utf-8")
    return out, work_dir, codex_home, fake_home, files_staged


def _read_http_body(handler: http.server.BaseHTTPRequestHandler) -> bytes:
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        chunks: list[bytes] = []
        total = 0
        while size_line := handler.rfile.readline(65536).strip():
            chunk_size = int(size_line.split(b";", 1)[0], 16)  # not-a-parameter: HTTP chunked hex radix
            if chunk_size == 0:
                handler.rfile.readline(65536)
                break
            total += chunk_size
            if total > _MAX_RECORDER_BODY_BYTES:
                raise ValueError("recorded request body exceeded size limit")
            chunks.append(handler.rfile.read(chunk_size))
            handler.rfile.read(2)
        raw = b"".join(chunks)
    else:
        length = int(handler.headers.get("Content-Length") or "0")
        if length < 0 or length > _MAX_RECORDER_BODY_BYTES:
            raise ValueError("recorded request body length out of bounds")
        raw = handler.rfile.read(length) if length else b""
    return gzip.decompress(raw) if (handler.headers.get("Content-Encoding") or "").lower().strip() == "gzip" else raw


def _responses_sse_payload(item: Mapping[str, Any]) -> bytes:
    events = (
        ("response.created", {"type": "response.created", "response": {"id": "resp_recorded_1", "status": "in_progress"}}),
        ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": dict(item)}),
        ("response.completed", {"type": "response.completed", "response": {"id": "resp_recorded_1", "status": "completed", "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}),  # not-a-parameter: synthetic SSE fixture usage
    )
    return "".join(f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for ev, data in events).encode()


def _minimal_responses_sse_payload() -> bytes:
    return _responses_sse_payload({"id": "msg_recorded_1", "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "OK"}]})


def _tool_call_responses_sse_payload(tool_name: str, arguments: Mapping[str, Any]) -> bytes:
    return _responses_sse_payload({"id": "fc_recorded_1", "type": "function_call", "call_id": "call_recorded_1", "name": tool_name, "arguments": json.dumps(dict(arguments), ensure_ascii=False)})


def _default_simulated_tool_call(dynamic_tools: Sequence[Mapping[str, Any]]) -> tuple[str, dict[str, Any]] | None:
    by_name = {str(t["name"]): t for t in dynamic_tools if isinstance(t, Mapping) and isinstance(t.get("name"), str) and t["name"]}
    preferred = (
        ("pereviryty_naholos", {"слово": "замок"}),
        ("verify_stress", {"word": "замок"}),
        ("pereviryty_formy", {"словоформи": ["хата"]}),
        ("verify_words", {"words": ["хата"]}),
        ("pereviryty_slovo", {"слово": "хата"}),
        ("verify_word", {"word": "хата"}),
    )
    for name, args in preferred:
        if name in by_name:
            props = (by_name[name].get("inputSchema") or {}).get("properties") if isinstance(by_name[name].get("inputSchema"), Mapping) else None
            if isinstance(props, Mapping) and all(k in props for k in args):
                return name, dict(args)
    for tool in dynamic_tools:
        if not isinstance(tool, Mapping) or not (name := str(tool.get("name") or "")):
            continue
        raw_schema = tool.get("inputSchema")
        schema: Mapping[str, Any] = raw_schema if isinstance(raw_schema, Mapping) else {}
        raw_props, raw_required = schema.get("properties"), schema.get("required")
        props = raw_props if isinstance(raw_props, Mapping) else {}
        req = [k for k in raw_required if isinstance(k, str) and k in props] if isinstance(raw_required, list) else []
        defaults: dict[Any, Any] = {"array": ["хата"], "integer": 1, "boolean": False}
        args = {str(k): defaults.get(props[k].get("type") if isinstance(props[k], Mapping) else "string", "хата") for k in (req or list(props)[:1])}
        return name, args
    return None


class _LocalResponsesRecorder:
    """Loopback-only HTTP server saving request bodies (never headers) and optionally triggering request #2."""

    def __init__(
        self,
        save_path: Path,
        *,
        second_request_path: Path | None = None,
        simulated_tool_call: tuple[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.save_path = save_path
        self.second_request_path = second_request_path
        self.simulated_tool_call = simulated_tool_call
        self.captured_count = 0
        self.last_error: str | None = None
        self._lock = threading.Lock()
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("the request recorder is not started")
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}/v1"

    def __enter__(self) -> _LocalResponsesRecorder:
        recorder = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                try:
                    parsed = json_depth.loads(_read_http_body(self).decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
                    formatted = json.dumps(parsed, indent=2, ensure_ascii=False) + "\n"
                    with recorder._lock:
                        idx = recorder.captured_count
                        target = recorder.save_path if idx == 0 else (recorder.second_request_path if idx == 1 else None)
                        if target is not None:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_text(formatted, encoding="utf-8")
                        recorder.captured_count += 1
                except (OSError, EOFError, RuntimeError, ValueError, zlib.error) as exc:
                    with recorder._lock:
                        recorder.last_error = str(exc)
                    self.send_response(400)
                    self.end_headers()
                    return
                payload = (
                    _tool_call_responses_sse_payload(*recorder.simulated_tool_call)
                    if idx == 0 and recorder.simulated_tool_call is not None
                    else _minimal_responses_sse_payload()
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                _ = format, args

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)  # not-a-parameter: ephemeral loopback socket
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)  # not-a-parameter: recorder thread shutdown join


def record_codex_request(
    *,
    set_dir: Path,
    out_dir: Path,
    message_file: Path | None = None,
    files_dir: Path | None = None,
    tools_file: Path | None = None,
    only_tools_file: Path | None = None,
    timeout: float = _PROBE_TIMEOUT_S,
    record_second: bool = True,
    simulated_tool_call: tuple[str, Mapping[str, Any]] | None = None,
) -> Path:
    """Capture Codex Responses API request #1 (and request #2 after a tool answer) on loopback."""
    _, instructions_text, prompt_text = _load_set_inputs(set_dir, message_file)
    model, effort = _role_model_and_effort("writer")
    if effort is None:
        raise RuntimeError("the writer profile has no effort")
    if not (codex_bin := shutil.which("codex")):
        raise RuntimeError("codex binary not found on PATH")
    out, work_dir, codex_home, fake_home, files_staged = _prepare_codex_dirs(out_dir, instructions_text, files_dir)
    request_path, request_2_path = out / _REQUEST_BODY_FILE, out / _REQUEST_BODY_2_FILE
    events_path, response_path = out / _APP_SERVER_EVENTS_FILE, out / "response.txt"
    layer_record = out / "sources_layer_record.jsonl" if (tools_file is not None or only_tools_file is not None) else None

    with _DynamicToolBridge(tools_file=tools_file, only_tools_file=only_tools_file, record_path=layer_record) as bridge:
        dynamic_tools = bridge.list_dynamic_tools()
        server_name = bridge.server_name
        chosen_call = simulated_tool_call if simulated_tool_call is not None else (_default_simulated_tool_call(dynamic_tools) if record_second else None)
        with _LocalResponsesRecorder(request_path, second_request_path=request_2_path if chosen_call else None, simulated_tool_call=chosen_call) as rec:
            (codex_home / "config.toml").write_text(_render_app_server_codex_config(recorder_base_url=rec.base_url), encoding="utf-8")
            env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "HOME": str(fake_home), "CODEX_HOME": str(codex_home), "LC_ALL": "C.UTF-8", _RECORDER_ENV_KEY: _RECORDER_DUMMY_KEY}
            run_result = _run_codex_app_server(
                codex_bin=codex_bin, work_dir=work_dir, env=env, model=model, effort=effort,
                instructions_text=instructions_text, prompt_text=prompt_text, dynamic_tools=dynamic_tools,
                tool_caller=bridge.call_tool, timeout=timeout, disable_compression=True,
            )

    events_path.write_text("".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in run_result.events), encoding="utf-8")
    (out / "stderr.txt").write_text(run_result.stderr, encoding="utf-8")
    if run_result.final_answer:
        response_path.write_text(run_result.final_answer + "\n", encoding="utf-8")
    meta = {
        "role": "writer", "cli": "codex", "transport": "app-server", "isolated_dynamic_tools": True, "mode": "request",
        "model": model, "effort": effort, "returncode": run_result.returncode, "turn_status": run_result.turn_status,
        "turn_error": run_result.turn_error, "timeout_s": timeout, "server_name": server_name,
        "uses_tools_layer": tools_file is not None, "dynamic_tool_count": len(dynamic_tools),
        "simulated_tool_call": {"tool": chosen_call[0], "arguments": dict(chosen_call[1])} if chosen_call else None,
        "files_staged": files_staged,
        "request_record": request_path.name if request_path.is_file() else None,
        "request_record_2": request_2_path.name if request_2_path.is_file() else None,
        "events_record": events_path.name, "session_record": None,
        "response_file": response_path.name if response_path.is_file() else None,
    }
    (out / _META_FILE).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if run_result.turn_error:
        raise RuntimeError(f"codex app-server request capture failed: {run_result.turn_error}")
    if not request_path.is_file():
        raise RuntimeError(f"local recorder captured no request body{f': {rec.last_error}' if rec.last_error else ''}")
    return request_path


def run_writer(
    *,
    set_dir: Path,
    out_dir: Path,
    message_file: Path | None = None,
    files_dir: Path | None = None,
    tools_file: Path | None = None,
    only_tools_file: Path | None = None,
    timeout: float = _DEFAULT_RUN_TIMEOUT_S,
    language: str | None = None,
) -> Path:
    """Run the clean-start Codex writer via isolated ``codex app-server`` and return ``clean_start_meta.json``."""
    _require_filter(language, tools_file, only_tools_file)
    _, instructions_text, prompt_text = _load_set_inputs(set_dir, message_file)
    model, effort = _role_model_and_effort("writer")
    if effort is None:
        raise RuntimeError("the writer profile has no effort")
    if not (codex_bin := shutil.which("codex")):
        raise RuntimeError("codex binary not found on PATH")
    real_auth = _real_codex_auth_path()
    out, work_dir, codex_home, fake_home, files_staged = _prepare_codex_dirs(out_dir, instructions_text, files_dir)
    (out / "prompt.md").write_text(prompt_text, encoding="utf-8")
    (codex_home / "config.toml").write_text(_render_app_server_codex_config(), encoding="utf-8")

    env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "HOME": str(fake_home), "CODEX_HOME": str(codex_home), "LC_ALL": "C.UTF-8", **NO_RENEWAL_ENV}
    layer_record = out / "sources_layer_record.jsonl" if (tools_file is not None or only_tools_file is not None) else None
    auth_link = codex_home / "auth.json"
    os.symlink(real_auth, auth_link)
    try:
        with _DynamicToolBridge(tools_file=tools_file, only_tools_file=only_tools_file, record_path=layer_record) as bridge:
            dynamic_tools = bridge.list_dynamic_tools()
            server_name = bridge.server_name
            (out / _TOOL_DESC_FILE).write_text(
                json.dumps(
                    {
                        "source": f"Dynamic tools passed directly to codex app-server thread/start ({len(dynamic_tools)} tools, isolatedDynamicTools=true).",
                        "server_name": server_name,
                        "tools": [{"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]} for t in dynamic_tools],
                    },
                    indent=2,
                    ensure_ascii=False,
                ) + "\n",
                encoding="utf-8",
            )
            run_result = _run_codex_app_server(
                codex_bin=codex_bin, work_dir=work_dir, env=env, model=model, effort=effort,
                instructions_text=instructions_text, prompt_text=prompt_text, dynamic_tools=dynamic_tools,
                tool_caller=bridge.call_tool, timeout=timeout,
            )
    finally:
        if auth_link.is_symlink():
            auth_link.unlink()

    events_path, response_path = out / _APP_SERVER_EVENTS_FILE, out / "response.txt"
    events_path.write_text("".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in run_result.events), encoding="utf-8")
    (out / "stderr.txt").write_text(run_result.stderr, encoding="utf-8")
    response_path.write_text(run_result.final_answer + ("\n" if run_result.final_answer else ""), encoding="utf-8")
    meta = {
        "role": "writer", "cli": "codex", "transport": "app-server", "isolated_dynamic_tools": True,
        "model": model, "effort": effort, "returncode": run_result.returncode, "turn_status": run_result.turn_status,
        "turn_error": run_result.turn_error, "thread_id": run_result.thread_id, "turn_id": run_result.turn_id,
        "timeout_s": timeout, "server_name": server_name, "uses_tools_layer": tools_file is not None,
        "dynamic_tool_count": len(dynamic_tools), "tool_descriptions_file": _TOOL_DESC_FILE,
        "files_staged": files_staged, "events_record": events_path.name, "session_record": None,
        "response_file": response_path.name,
    }
    meta_path = out / _META_FILE
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if run_result.turn_error:
        raise RuntimeError(f"codex app-server failed: {run_result.turn_error}; see {out / 'stderr.txt'}")
    if run_result.turn_status != "completed":
        raise RuntimeError(f"codex app-server ended with status {run_result.turn_status!r}; see {out / 'stderr.txt'}")
    return meta_path


def _extract_agy_stream_response(stdout: str) -> str:
    for raw_line in reversed(stdout.splitlines()):
        if not (line := raw_line.strip()):
            continue
        try:
            event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except ValueError:
            continue
        if (
            isinstance(event, Mapping)
            and event.get("event") == "result"
            and isinstance(event.get("result"), Mapping)
            and isinstance(response := event["result"].get("response"), str)
        ):
            return response
    return ""


def run_reviewer(
    *,
    set_dir: Path,
    out_dir: Path,
    message_file: Path | None = None,
    files_dir: Path | None = None,
    tools_file: Path | None = None,
    only_tools_file: Path | None = None,
    timeout: float = _DEFAULT_RUN_TIMEOUT_S,
    language: str | None = None,
) -> Path:
    """Run the clean-start AGY reviewer and return ``clean_start_meta.json``."""
    _require_filter(language, tools_file, only_tools_file)
    _, instructions_text, prompt_text = _load_set_inputs(set_dir, message_file)
    model, _ = _role_model_and_effort("reviewer")
    if not (agy_bin := shutil.which("agy")):
        raise RuntimeError("agy binary not found on PATH")
    real_token = _active_agy_token_path()
    out = _prepare_out_dir(out_dir)
    layer_record = out / "sources_layer_record.jsonl" if (tools_file is not None or only_tools_file is not None) else None
    server = _resolve_mcp_server(tools_file, only_tools_file=only_tools_file, names_mode="latin", record_path=layer_record)
    work_dir, agy_home = out / "work", out / "agy-home"
    cfg_dir, app_data = agy_home / ".gemini" / "config", agy_home / ".gemini" / "antigravity-cli"
    agents_dir = cfg_dir / "agents"
    work_dir.mkdir(mode=0o700)
    agents_dir.mkdir(parents=True, mode=0o700)
    app_data.mkdir(parents=True, mode=0o700)

    files_staged = _stage_files(files_dir, work_dir) if files_dir is not None else []
    (cfg_dir / "mcp_config.json").write_text(json.dumps(_agy_mcp_config(server), indent=2) + "\n", encoding="utf-8")

    allow_rules = ([f"read_file({work_dir.resolve()})"] if files_dir is not None else []) + (
        [f"mcp({server.name}/{n})" for n in server.allowed_tools] if server.allowed_tools is not None else [f"mcp({server.name}/*)"]
    )
    deny_rules = ["command(*)", "write_file(*)", *(f"mcp({server.name}/{n})" for n in server.denied_tools)]
    (app_data / "settings.json").write_text(json.dumps({"permissions": {"allow": allow_rules, "deny": deny_rules}}, indent=2) + "\n", encoding="utf-8")

    agent_tools_yaml = "tools:\n  - read_file\n  - list_dir" if files_dir is not None else "tools: []"
    (agents_dir / f"{_AGY_CLEAN_AGENT_NAME}.md").write_text(
        f"---\nname: {_AGY_CLEAN_AGENT_NAME}\ndescription: Clean start reviewer\nmainAgent: true\n{agent_tools_yaml}\nskills: []\n---\n\n{instructions_text.rstrip()}\n",
        encoding="utf-8",
    )

    env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "HOME": str(agy_home), "AGY_APP_DATA_DIR": str(app_data), "LC_ALL": "C.UTF-8"}
    stdin_payload = json.dumps({"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt_text}]}}, ensure_ascii=False) + "\n"
    cmd = [
        agy_bin, "--no-server", "--disable-slash-commands", "--sandbox", "--agent", _AGY_CLEAN_AGENT_NAME,
        "--model", model, "--input-format", "stream-json", "--output-format", "stream-json",
        "--print-timeout", f"{max(1, int(timeout))}s", "--log-file", str(out / "agy.log"),
        *(["--add-dir", str(work_dir)] if files_dir is not None else []),
    ]

    token_link = app_data / _AGY_TOKEN_NAME
    os.symlink(real_token, token_link)
    try:
        _verify_agy_sources_only(agy_bin, work_dir, env, expected_server=server.name)
        tool_desc_file = _write_tool_descriptions(out, server)
        # No shell: the program comes from PATH, and the prompt goes over stdin.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        proc = subprocess.run(cmd, input=stdin_payload, cwd=work_dir, env=env, capture_output=True, text=True, timeout=timeout + _AGY_TIMEOUT_GRACE_S, check=False)
    finally:
        if token_link.is_symlink():
            token_link.unlink()

    (out / "stdout.jsonl").write_text(proc.stdout, encoding="utf-8")
    (out / "stderr.txt").write_text(proc.stderr, encoding="utf-8")
    (out / "response.txt").write_text(_extract_agy_stream_response(proc.stdout), encoding="utf-8")

    brain_dir = app_data / "brain"
    hits = (sorted(brain_dir.rglob("transcript_full.jsonl")) or sorted(brain_dir.rglob("transcript.jsonl"))) if brain_dir.exists() else []
    session_rel = str(hits[-1].relative_to(out)) if hits else None
    meta = {
        "role": "reviewer", "cli": "agy", "model": model, "effort": None, "returncode": proc.returncode,
        "timeout_s": timeout, "server_name": server.name, "uses_tools_layer": tools_file is not None,
        "mcp_server": server.to_meta(), "tool_descriptions_file": tool_desc_file,
        "files_staged": files_staged, "session_record": session_rel, "response_file": "response.txt",
    }
    meta_path = out / _META_FILE
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if proc.returncode != 0:
        raise RuntimeError(f"agy failed with exit {proc.returncode}; see {out / 'stderr.txt'}")
    if session_rel is None:
        raise RuntimeError(f"agy produced no transcript under {brain_dir}")
    return meta_path


def _read_second_request(request_path: Path) -> tuple[list[CountRow], list[_LookupRecord], set[tuple[Path, str, str]]]:
    """Return what request #2 adds to request #1: new rows, the test call, and Codex's text around its answer as a row of its own."""
    request_2_path = request_path.parent / _REQUEST_BODY_2_FILE
    if not request_2_path.is_file():
        return [], [], set()
    # A run folder holds copies of the requests; the events that belong to them stay in its preflight folder.
    preflight = request_path.parent / _PREFLIGHT_DIR
    events_path = (preflight if preflight.is_dir() else request_path.parent) / _APP_SERVER_EVENTS_FILE
    returned_by_id: dict[str, str] = {}
    for ev in _iter_jsonl(events_path) if events_path.is_file() else ():
        if ev.get("method") == "item/completed" and isinstance(ev.get("params"), Mapping):
            item = ev["params"].get("item")
            if isinstance(item, Mapping) and item.get("type") == "dynamicToolCall" and (cid := str(item.get("id") or "")):
                returned_by_id[cid] = _extract_dynamic_tool_output(item.get("contentItems"))

    rows: list[CountRow] = []
    repeated = Counter(parse_codex_request(request_path).rows)
    for row in parse_codex_request(request_2_path).rows:
        if repeated[row]:
            repeated[row] -= 1
        elif row.block in _TOOL_DESC_BLOCKS:
            rows.append(row)
        elif not row.from_tool:  # the answers follow below, split from the text around them
            rows.append(replace(row, origin=f"{row.origin} (request 2)"))

    calls: dict[str, _LookupRecord] = {}
    captured_answers: set[tuple[Path, str, str]] = set()
    raw_input = json_depth.loads(request_2_path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH).get("input")
    for item in raw_input if isinstance(raw_input, list) else ():
        if not isinstance(item, Mapping):
            continue
        itype, cid = str(item.get("type") or ""), str(item.get("call_id") or "")
        if itype in {"function_call", "custom_tool_call", "mcp_tool_call"}:
            arguments = item.get("arguments") if item.get("arguments") is not None else item.get("input")
            calls[cid] = _LookupRecord("test call (request 2)", str(item.get("name") or "tool"), _format_arguments(arguments), "(no output recorded)")
        elif itype in _CODEX_TOOL_OUTPUT_TYPES:
            call = calls.get(cid) or _LookupRecord("test call (request 2)", str(item.get("name") or "tool"), "", "")
            sent, returned = _extract_content_text(item.get("output")), returned_by_id.get(cid, "")
            answer = returned if returned in sent else ""  # without its event, all of the answer counts as wrapper text
            calls[cid] = replace(call, answer=answer or sent)
            if answer:
                # Without the final metadata the session reader can select this same log again.
                # A live run has its own log and may repeat the preflight call verbatim.
                captured_answers.add((events_path, cid, answer))
                rows.append(_make_row("tool answer", f"{call.name} (request 2)", answer, from_tool=True))
            if (wrapper := sent.replace(answer, "", 1) if answer else sent).strip():
                rows.append(_make_row("tool answer wrapper (request 2)", cid or itype, wrapper, from_tool=False))
    return rows, list(calls.values()), captured_answers


def _check_captured_requests(
    request_path: Path, *, allow_rest: Sequence[str], check_tools: bool = True
) -> tuple[CountReport, CountReport | None, list[EnglishViolation]]:
    """Check both captured requests: the one list for ``request``, the writer's start and ``count``."""
    report_1 = parse_codex_request(request_path)
    violations = find_english_violations(report_1, allow_rest=allow_rest, check_tool_descriptions=check_tools)
    request_2_path = request_path.parent / _REQUEST_BODY_2_FILE
    report_2: CountReport | None = None
    if request_2_path.is_file():
        report_2 = parse_codex_request(request_2_path)
        added = replace(report_2, rows=tuple(_read_second_request(request_path)[0]))
        violations.extend(find_english_violations(added, allow_rest=allow_rest, check_tool_descriptions=check_tools))
    return report_1, report_2, violations


def _check_reviewer_texts(
    *, set_dir: Path, message_file: Path | None, tools_file: Path | None, only_tools_file: Path | None, allow_rest: Sequence[str]
) -> list[EnglishViolation]:
    """Check a reviewer's instructions, message and tool texts as the writer's captured request is checked, without AGY."""
    _, instructions_text, prompt_text = _load_set_inputs(set_dir, message_file)
    server = _resolve_mcp_server(tools_file, only_tools_file=only_tools_file)
    rows = [
        _make_row("basic instructions", "instructions.md", instructions_text, from_tool=False),
        _make_row("user message", "user", prompt_text, from_tool=False),
        *_extract_request_tool_rows(probe_mcp_tools(server), prefix=server.name),
    ]
    return find_english_violations(CountReport("agy", set_dir, tuple(rows)), allow_rest=allow_rest, check_tool_descriptions=True)


def run_clean_start(
    *,
    role: str,
    set_dir: Path,
    out_dir: Path,
    message_file: Path | None = None,
    language: str | None = None,
    allow_rest_file: Path | None = None,
    files_dir: Path | None = None,
    tools_file: Path | None = None,
    only_tools_file: Path | None = None,
    timeout: float = _DEFAULT_RUN_TIMEOUT_S,
) -> Path:
    """Run ``role`` with optional Ukrainian zero-English pre-flight gate before any live model call."""
    _require_filter(language, tools_file, only_tools_file)
    allow_rest = load_allow_rest(allow_rest_file)
    captured_request_path: Path | None = None

    if language == "uk" and role == "reviewer":
        if violations := _check_reviewer_texts(
            set_dir=set_dir, message_file=message_file, tools_file=tools_file, only_tools_file=only_tools_file, allow_rest=allow_rest
        ):
            raise EnglishLeakError(format_violations(violations))
        raise RuntimeError(
            "Refused: AGY cannot show its real request before the model gets it, so a Ukrainian reviewer start cannot be checked. "
            "The instructions, the message and the tool texts hold no English."
        )
    if language == "uk":
        captured_request_path = record_codex_request(
            set_dir=set_dir, out_dir=_prepare_out_dir(out_dir) / _PREFLIGHT_DIR, message_file=message_file, files_dir=files_dir,
            tools_file=tools_file, only_tools_file=only_tools_file, timeout=min(timeout, _PREFLIGHT_TIMEOUT_S),
        )
        _, _, violations = _check_captured_requests(captured_request_path, allow_rest=allow_rest)
        if violations:
            raise EnglishLeakError(format_violations(violations))

    runner = run_writer if role == "writer" else run_reviewer
    meta_path = runner(
        set_dir=set_dir, out_dir=out_dir, message_file=message_file, files_dir=files_dir,
        tools_file=tools_file, only_tools_file=only_tools_file, timeout=timeout, language=language,
    )
    if captured_request_path is not None and captured_request_path.is_file():
        shutil.copyfile(captured_request_path, out_dir.resolve() / _REQUEST_BODY_FILE)
        meta = _load_meta(out_dir.resolve())
        meta["request_record"] = _REQUEST_BODY_FILE
        req2 = captured_request_path.parent / _REQUEST_BODY_2_FILE
        if req2.is_file():
            shutil.copyfile(req2, out_dir.resolve() / _REQUEST_BODY_2_FILE)
            meta["request_record_2"] = _REQUEST_BODY_2_FILE
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta_path


def _extract_command_text(name: str, arguments: str) -> str | None:
    if name == "exec":
        return arguments if "exec_command" in arguments else None
    if name not in {"shell", "exec_command", "shell_command", "local_shell_call", "run_command"}:
        return None
    try:
        parsed = json_depth.loads(arguments, max_depth=_JSON_MAX_DEPTH)
    except ValueError:
        return arguments
    if isinstance(parsed, Mapping):
        for key in ("cmd", "command", "CommandLine"):
            value = parsed.get(key)
            if isinstance(value, str):
                return value
            if isinstance(value, list):
                return " ".join(str(x) for x in value)
    return arguments


def _extract_path_values(raw_args: str) -> list[str]:
    try:
        parsed = json_depth.loads(raw_args, max_depth=_JSON_MAX_DEPTH)
    except ValueError:
        return []
    if not isinstance(parsed, Mapping):
        return []
    return [v for k, v in parsed.items() if isinstance(v, str) and k.lower() in {"path", "file", "filepath", "filename", "directory", "dir"}]


def _collect_english_words(
    report: CountReport,
    meta: Mapping[str, Any],
    lookups: Sequence[_LookupRecord],
    thoughts: Sequence[_ThoughtRecord],
    answers: Sequence[str],
) -> tuple[_EnglishWordRow, ...]:
    counts: Counter[tuple[str, str, str]] = Counter()

    def _add(text: str, category: str, place: str) -> None:
        for word in find_english_words(text):
            counts[(word, category, place)] += 1

    if isinstance(meta.get("files_staged"), list):
        for rel in meta["files_staged"]:
            if isinstance(rel, str):
                _add(rel, "file name", f"staged file ({rel})")

    for idx, row in enumerate(report.rows, start=1):
        if not row.visible:
            continue
        text = row.full_text or row.preview
        if not row.from_tool:
            _add(text, "received text", f"#{idx} {row.block} ({row.origin})")
        elif row.block in _TOOL_DESC_BLOCKS:
            if row.block == "tool namespace":
                _add(text, "tool description", f"tool namespace ({row.origin})")
            else:
                if not _is_kmu_2010_ukrainian_tool_name(row.origin.rsplit("/", 1)[-1], text):
                    _add(row.origin, "tool name", f"tool description ({row.origin})")
                _add(text.removeprefix(row.origin), "tool description", f"tool description ({row.origin})")
        elif row.block == "file read":
            _add(text, "file read", f"#{idx} file read ({row.origin})")
        else:
            _add(text, "tool answer", f"#{idx} tool answer ({row.origin})")

    for idx, lk in enumerate(lookups, start=1):
        _add(lk.name, "tool name", f"lookup #{idx} ({lk.name})")
        if (cmd_text := _extract_command_text(lk.name, lk.arguments)) is not None:
            _add(cmd_text, "command", f"lookup #{idx} command ({lk.name})")
        for pval in _extract_path_values(lk.arguments):
            _add(pval, "file name", f"lookup #{idx} path ({lk.name})")
        if cmd_text is None and lk.arguments:
            _add(lk.arguments, "tool call args", f"lookup #{idx} args ({lk.name})")

    for idx, tr in enumerate(thoughts, start=1):
        if tr.visible_text:
            _add(tr.visible_text, "thought", f"thought #{idx}")
    for idx, ans in enumerate(answers, start=1):
        _add(ans, "answer", f"answer #{idx}")

    order = {"received text": 0, "file name": 1, "command": 2, "tool name": 3, "tool call args": 4, "file read": 5, "tool answer": 6, "tool description": 7, "thought": 8, "answer": 9}
    ordered = sorted(counts.items(), key=lambda it: (order.get(it[0][1], 99), it[0][2], it[0][0].lower(), it[0][0]))
    return tuple(_EnglishWordRow(word=w, category=cat, place=place, count=cnt) for (w, cat, place), cnt in ordered)


def _count_roman_numerals(
    report: CountReport, lookups: Sequence[_LookupRecord], thoughts: Sequence[_ThoughtRecord], answers: Sequence[str]
) -> int:
    total = 0
    for row in report.rows:
        if not row.visible:
            continue
        text = row.full_text or row.preview
        if row.from_tool and row.block in {"sent as tool description", "tool description"}:
            text = text.removeprefix(row.origin)
        total += len(find_roman_numerals(text))
    total += sum(len(find_roman_numerals(lk.arguments)) for lk in lookups if lk.arguments)
    total += sum(len(find_roman_numerals(tr.visible_text)) for tr in thoughts if tr.visible_text)
    total += sum(len(find_roman_numerals(ans)) for ans in answers)
    return total


def build_session_proof(out_dir: Path) -> SessionProofData:
    """Assemble full session timeline, thoughts, lookups, answer, English words, and Roman numeral count."""
    meta = _load_meta(out_dir)
    report, lookups, thoughts, answers, has_hidden = _read_session(out_dir)

    recorded_requests = tuple(
        (f"{label} ({fname})", (out_dir / fname).read_text(encoding="utf-8"))
        for label, fname in (("Request 1", _REQUEST_BODY_FILE), ("Request 2 (after tool answer)", _REQUEST_BODY_2_FILE))
        if (out_dir / fname).is_file()
    )
    is_req_only = report.session_path.name in {_REQUEST_BODY_FILE, _REQUEST_BODY_2_FILE}
    if (
        not answers
        and not is_req_only
        and (rf := out_dir / str(meta.get("response_file") or "response.txt")).is_file()
        and (txt := rf.read_text(encoding="utf-8").strip())
    ):
        answers = [txt]

    if is_req_only:
        hidden_note: str | None = "Captured from the HTTP request body only (no live model call was made)."
    elif has_hidden:
        hidden_note = "The session record includes encrypted/unlogged reasoning tokens. Internal model thoughts that the CLI hides cannot be shown here."
    elif not thoughts:
        hidden_note = "The session record contains no visible internal reasoning text."
    else:
        hidden_note = None

    return SessionProofData(
        report=report,
        meta=meta,
        lookups=tuple(lookups),
        thoughts=tuple(thoughts),
        answers=tuple(answers),
        english_words=_collect_english_words(report, meta, lookups, thoughts, answers),
        hidden_thought_note=hidden_note,
        recorded_requests=recorded_requests,
        roman_numeral_count=_count_roman_numerals(report, lookups, thoughts, answers),
    )


_PAGE_CSS = (
    ":root{--bg:#f7f8fa;--card:#fff;--ink:#141923;--muted:#526071;--line:#dce2ea;--ok:#146c43;--okbg:#e8f6ee;--bad:#a61e22;--badbg:#fdecec;--warn:#7a4f01;--warnbg:#fff6df;--tag:#eef2f7}"
    "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}"
    "main{max-width:1280px;margin:0 auto;padding:16px}h1{font-size:1.35rem;margin:0 0 8px}h2{font-size:1.1rem;margin:0 0 10px}h3{font-size:.98rem;margin:12px 0 6px}"
    ".banner{background:var(--warnbg);border:1px solid #ecd38c;border-radius:10px;padding:14px 16px;margin-bottom:14px;color:var(--warn)}.banner ul{margin:6px 0 0;padding-left:20px}"
    ".verdict{border-radius:10px;padding:12px 16px;margin-bottom:14px;font-weight:600}.verdict.ok{background:var(--okbg);color:var(--ok);border:1px solid #b8e2cb}.verdict.bad{background:var(--badbg);color:var(--bad);border:1px solid #f2b8b8}"
    ".meta{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}.pill{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:4px 10px;font-size:.86rem;color:var(--muted)}"
    ".grid{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1.15fr);gap:16px;align-items:start}@media(max-width:860px){.grid{grid-template-columns:1fr}}"
    ".card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px}"
    ".block{border-top:1px solid var(--line);padding:10px 0}.block:first-of-type{border-top:0;padding-top:0}"
    ".block-head{display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:.86rem;color:var(--muted);margin-bottom:6px}"
    ".badge{display:inline-block;padding:2px 8px;border-radius:6px;background:var(--tag);color:var(--ink);font-size:.78rem;font-weight:600}"
    ".badge.leak{background:var(--badbg);color:var(--bad)}.badge.file{background:#e7f1ff;color:#144a96}.badge.cmd{background:#f3e8ff;color:#5b21b6}.badge.tool{background:#e6f7f5;color:#0f5c54}"
    "pre{margin:6px 0 0;padding:10px;background:#f3f5f8;border-radius:8px;white-space:pre-wrap;overflow-wrap:anywhere;font:13.5px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace}"
    "details summary{cursor:pointer;font-weight:600;padding:4px 0}table{width:100%;border-collapse:collapse;font-size:.86rem}"
    "th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}th{color:var(--muted);font-weight:600}"
)


def render_session_page(out_dir: Path) -> str:
    """Render one standalone, phone-readable HTML proof page for ``out_dir``."""
    data = build_session_proof(out_dir)
    report, meta, esc = data.report, data.meta, html.escape
    received_non_tool = [r for r in report.rows if not r.from_tool]
    tool_desc_rows = [r for r in report.rows if r.from_tool and r.block in _TOOL_DESC_BLOCKS]
    hidden_blocks = [r.block for r in report.rows if not r.visible]
    non_tool_uk = sum(r.uk_words or 0 for r in received_non_tool if r.visible)
    non_tool_en = sum(r.en_words or 0 for r in received_non_tool if r.visible)
    tool_uk = sum(r.uk_words or 0 for r in report.rows if r.from_tool and r.visible)
    tool_en = sum(r.en_words or 0 for r in report.rows if r.from_tool and r.visible)
    received_leaks = [w for w in data.english_words if w.category == "received text"]
    staged_files = meta.get("files_staged") if isinstance(meta.get("files_staged"), list) else []
    role_label, model_label, effort_label = str(meta.get("role") or report.cli), str(meta.get("model") or "unknown"), str(meta.get("effort") or "default")

    cannot_see = [
        "Anything built into the model weights or provider-side hidden safety/system prompts by the model maker.",
        data.hidden_thought_note or "Internal reasoning that the provider encrypts or omits from the local record.",
    ]
    if hidden_blocks:
        cannot_see.append(f"Blocks omitted by the {report.cli} CLI session record (never counted as zero): {', '.join(hidden_blocks)}.")
    cannot_see.append(
        f"How tool descriptions are known: {report.tool_descriptions_source}"
        if report.tool_descriptions_source
        else "Tool descriptions were not queried separately for this folder; any tool schema not logged by the CLI is marked 'not visible'."
    )

    if non_tool_en == 0 and not hidden_blocks:
        v_cls, v_txt = "ok", "Zero English words in everything the agent received outside tools."
    elif non_tool_en == 0:
        v_cls, v_txt = "ok", f"Zero visible English words outside tools ({len(hidden_blocks)} CLI block(s) marked not visible above)."
    else:
        v_cls, v_txt = "bad", f"Found {non_tool_en} English word(s) in non-tool text received by the agent ({len(received_leaks)} distinct place(s))."

    pills = [f"CLI: {report.cli}", f"Model: {model_label}", f"Effort: {effort_label}", f"Received non-tool: {non_tool_uk} UK / {non_tool_en} EN", f"Tool text: {tool_uk} UK / {tool_en} EN"]
    if report.input_tokens is not None:
        pills.append(f"Turn-1 input tokens: {report.input_tokens}")
    if report.token_usage and (tbits := _format_token_bits(report.token_usage, sep=" ")):
        pills.append("Tokens: " + " · ".join(tbits))
    if staged_files:
        pills.append(f"Staged files: {len(staged_files)}")

    cat_totals: Counter[str] = Counter()
    for entry in data.english_words:
        cat_totals[entry.category] += entry.count

    parts = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        + f"<title>Clean-Start Proof ({esc(role_label)} / {esc(model_label)})</title><style>{_PAGE_CSS}</style></head><body><main>",
        f"<h1>Clean-Start Session Proof — {esc(role_label)} ({esc(model_label)})</h1>",
        '<section class="banner"><strong>What this page cannot see (read first)</strong><ul>' + "".join(f"<li>{esc(i)}</li>" for i in cannot_see) + "</ul></section>",
        f'<div class="verdict {v_cls}">{esc(v_txt)}</div>',
        '<div class="meta">' + "".join(f'<span class="pill">{esc(p)}</span>' for p in pills) + "</div>",
        '<div class="grid"><div class="col-session"><section class="card"><h2>1. What the agent received</h2>',
    ]
    if staged_files:
        parts.append(f'<div class="block"><div class="block-head"><span class="badge file">file name</span><span>Files staged read-only in working folder ({len(staged_files)})</span></div><pre>{esc(chr(10).join(str(f) for f in staged_files))}</pre></div>')
    for row in received_non_tool:
        uk_s = str(row.uk_words) if row.visible and row.uk_words is not None else NOT_VISIBLE
        en_s = str(row.en_words) if row.visible and row.en_words is not None else NOT_VISIBLE
        bcls = "badge leak" if (row.visible and (row.en_words or 0) > 0) else "badge"
        parts.append(f'<div class="block"><div class="block-head"><span class="{bcls}">{esc(row.block)}</span><span>from {esc(row.origin)}</span><span>UK: {esc(uk_s)} · EN: {esc(en_s)}</span></div><pre>{esc(row.full_text if row.visible else row.preview)}</pre></div>')
    if tool_desc_rows:
        td_uk, td_en = sum(r.uk_words or 0 for r in tool_desc_rows), sum(r.en_words or 0 for r in tool_desc_rows)
        parts.append(f'<div class="block"><details><summary>Sent as tool description ({len(tool_desc_rows)} tools · {td_uk} UK / {td_en} EN words)</summary>')
        if report.tool_descriptions_source:
            parts.append(f'<p style="font-size:.86rem;color:var(--muted)">{esc(report.tool_descriptions_source)}</p>')
        for row in tool_desc_rows:
            parts.append(f'<div class="block"><div class="block-head"><span class="badge tool">tool name</span><strong>{esc(row.origin)}</strong><span>UK: {row.uk_words} · EN: {row.en_words}</span></div><pre>{esc(row.full_text)}</pre></div>')
        parts.append("</details></div>")
    for req_label, req_json in data.recorded_requests:
        parts.append(f'<div class="block"><details><summary>Recorded exact request: {esc(req_label)}</summary><pre>{esc(req_json)}</pre></details></div>')
    parts.append("</section>")

    parts.append('<section class="card"><h2>2. What it looked up (tools &amp; file reads)</h2>')
    if not data.lookups:
        parts.append('<p style="color:var(--muted)">No tool calls or file reads were recorded in this session.</p>')
    for idx, lk in enumerate(data.lookups, start=1):
        read_tag = ' <span class="badge file">file read</span>' if lk.reads_file else ""
        arg_html = f"<h3>Request / command</h3><pre>{esc(lk.arguments)}</pre>" if lk.arguments else ""
        parts.append(f'<div class="block"><div class="block-head"><span class="badge {"cmd" if lk.kind == "command" else "tool"}">{esc(lk.kind)}</span>{read_tag}<strong>#{idx} {esc(lk.name)}</strong></div>{arg_html}<h3>Answer received</h3><pre>{esc(lk.answer)}</pre></div>')
    parts.append("</section>")

    parts.append('<section class="card"><h2>3. What it wrote to itself (as far as the record shows)</h2>')
    if not data.thoughts:
        parts.append(f'<p style="color:var(--muted)">{esc(data.hidden_thought_note or "No reasoning recorded.")}</p>')
    for idx, tr in enumerate(data.thoughts, start=1):
        vis = f"<pre>{esc(tr.visible_text)}</pre>" if tr.visible_text else ""
        hid = f'<p style="color:var(--warn);font-size:.88rem">{esc(tr.hidden_note)}</p>' if tr.hidden_note else ""
        parts.append(f'<div class="block"><div class="block-head"><span class="badge">thought #{idx}</span></div>{vis}{hid}</div>')
    parts.append("</section>")

    parts.append('<section class="card"><h2>4. Its answer</h2>')
    parts.extend(f'<div class="block"><pre>{esc(ans)}</pre></div>' for ans in data.answers) if data.answers else parts.append('<p style="color:var(--muted)">No final answer recorded.</p>')
    parts.append("</section></div>")

    parts.append(
        f'<aside class="col-words"><section class="card"><h2>Every English word ({sum(w.count for w in data.english_words)} total)</h2>'
        '<p style="font-size:.86rem;color:var(--muted);margin-top:0">File names, commands, and tool names are marked with their category and never omitted.</p>'
        f'<p style="font-size:.86rem;color:var(--muted);margin-top:0">Roman numerals counted as numbers: {data.roman_numeral_count}</p>'
    )
    if cat_totals:
        parts.append('<div class="meta">' + "".join(f'<span class="pill">{esc(c)}: {n}</span>' for c, n in cat_totals.items()) + "</div>")
    if not data.english_words:
        parts.append('<p style="color:var(--ok);font-weight:600">No English words anywhere in the visible record.</p>')
    else:
        badge_map = {"received text": "badge leak", "file name": "badge file", "command": "badge cmd", "tool name": "badge tool"}
        rows_html = "".join(
            f'<tr><td><code>{esc(e.word)}</code></td><td><span class="{badge_map.get(e.category, "badge")}">{esc(e.category)}</span></td><td>{e.count}</td><td>{esc(e.place)}</td></tr>'
            for e in data.english_words
        )
        parts.append(f"<table><thead><tr><th>Word</th><th>Kind</th><th>×</th><th>Where it came from</th></tr></thead><tbody>{rows_html}</tbody></table>")
    parts.append("</section></aside></div></main></body></html>\n")
    return "\n".join(parts)


def write_session_page(out_dir: Path, html_path: Path | None = None) -> Path:
    target = html_path.resolve() if html_path is not None else (out_dir.resolve() / _PAGE_FILE)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_session_page(out_dir), encoding="utf-8")
    return target


def _add_common_run_args(p: argparse.ArgumentParser, *, out_required: bool, default_timeout: float) -> None:
    p.add_argument("--set", dest="set_dir", required=True, type=Path, help="Folder with instructions.md and prompt.md")
    p.add_argument("--out", dest="out_dir", required=out_required, type=Path, default=None, help="Output folder for logs, requests, meta, and proof page")
    p.add_argument("--message", dest="message_file", type=Path, default=None, help="File replacing prompt.md")
    p.add_argument("--files", dest="files_dir", type=Path, default=None, help="Folder of files copied read-only into the working folder")
    p.add_argument("--tools", dest="tools_file", type=Path, default=None, help="JSON tools table served via sources_layer")
    p.add_argument("--only-tools", dest="only_tools_file", type=Path, default=None, help="Expose only the English sources tools listed in FILE")
    p.add_argument("--language", choices=("uk", "en"), default=None, help="Declared prompt language (uk enforces zero-English gate; a start without a tools table needs en)")
    p.add_argument("--allow-rest", dest="allow_rest_file", type=Path, default=None, help="File of verbatim allowed English blocks (never replaces a tools table)")
    p.add_argument("--timeout", type=float, default=default_timeout, help=f"Subprocess timeout in seconds (default: {int(default_timeout)})")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.clean_start",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Run an isolated clean-start writer or reviewer, check for English leaks, and build a proof page.\n\n"
            "  set (--set DIR)         Folder with instructions.md and prompt.md.\n"
            "  table (--tools / --only-tools FILE)  JSON dictionary-tool table.\n"
            "  output folder (--out DIR)            Holds requests, logs, meta, and session_proof.html.\n"
            "Workflow: request -> run -> count -> page."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_common_run_args(sub.add_parser("request", help="Capture exact Codex request #1 and #2 on loopback without calling a model."), out_required=False, default_timeout=_PROBE_TIMEOUT_S)
    run_p = sub.add_parser("run", help="Start a clean writer or reviewer in an empty read-only directory.")
    run_p.add_argument("--role", required=True, choices=("writer", "reviewer"))
    _add_common_run_args(run_p, out_required=True, default_timeout=_DEFAULT_RUN_TIMEOUT_S)
    count_p = sub.add_parser("count", help="Print language word-count table for a run directory.")
    count_p.add_argument("--out", dest="out_dir", required=True, type=Path, help="Output folder from a run")
    count_p.add_argument("--language", choices=("uk", "en"), default=None, help="Declared prompt language")
    count_p.add_argument("--allow-rest", dest="allow_rest_file", type=Path, default=None, help="File of verbatim allowed English blocks")
    count_p.add_argument("--check-tools", action="store_true", help="Also fail --language uk on English in tool schemas")
    page_p = sub.add_parser("page", help="Build a standalone mobile-readable HTML proof page for a run.")
    page_p.add_argument("--out", dest="out_dir", required=True, type=Path, help="Output folder from a run")
    page_p.add_argument("--html", dest="html_path", type=Path, default=None, help="Optional HTML output path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "run":
        try:
            print(
                run_clean_start(
                    role=args.role, set_dir=args.set_dir, out_dir=args.out_dir, message_file=args.message_file,
                    language=args.language, allow_rest_file=args.allow_rest_file, files_dir=args.files_dir,
                    tools_file=args.tools_file, only_tools_file=args.only_tools_file, timeout=args.timeout,
                )
            )
            return 0
        except _COMMAND_ERRORS as exc:
            print(f"clean_start run failed: {exc}", file=sys.stderr)
            return 1

    if args.command == "request":
        temp_ctx = tempfile.TemporaryDirectory(prefix="clean-start-req-") if args.out_dir is None else None
        try:
            _require_filter(args.language, args.tools_file, args.only_tools_file)
            request_path = record_codex_request(
                set_dir=args.set_dir, out_dir=Path(temp_ctx.name) if temp_ctx else args.out_dir,
                message_file=args.message_file, files_dir=args.files_dir, tools_file=args.tools_file,
                only_tools_file=args.only_tools_file, timeout=args.timeout,
            )
            report_1, report_2, violations = _check_captured_requests(request_path, allow_rest=load_allow_rest(args.allow_rest_file))
            print(format_table(report_1))
            if report_2 is not None:
                print("\n=== Second request (after tool answer) ===")
                print(format_table(report_2))
            if args.language == "uk" and violations:
                print(format_violations(violations), file=sys.stderr)
                return 1
            return 0
        except _COMMAND_ERRORS as exc:
            print(f"clean_start request failed: {exc}", file=sys.stderr)
            return 1
        finally:
            if temp_ctx is not None:
                temp_ctx.cleanup()

    if args.command == "page":
        try:
            print(write_session_page(args.out_dir, args.html_path))
            return 0
        except _COMMAND_ERRORS as exc:
            print(f"clean_start page failed: {exc}", file=sys.stderr)
            return 2

    try:
        report = count_session(args.out_dir)
        allow_rest = load_allow_rest(args.allow_rest_file)
        check_tools = bool(args.check_tools or _load_meta(args.out_dir).get("uses_tools_layer"))
        if (captured := _detect_request_record(args.out_dir)) is not None:
            _, _, violations = _check_captured_requests(captured, allow_rest=allow_rest, check_tools=check_tools)
        else:
            violations = find_english_violations(report, allow_rest=allow_rest, check_tool_descriptions=check_tools)
    except _COMMAND_ERRORS as exc:
        print(f"clean_start count failed: {exc}", file=sys.stderr)
        return 2
    print(format_table(report))
    if args.language == "uk" and violations:
        print(format_violations(violations), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

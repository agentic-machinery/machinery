"""Run a clean-start writer (Codex) or reviewer (AGY) and count received words by language.

Provides two subcommands:
- ``run``: launch a read-only agent in an empty working directory with only our
  ``instructions.md`` and ``prompt.md`` (or ``--message FILE``) and only the
  ``sources`` stdio MCP dictionary server, stripping CLI/host rules, skills,
  hooks, memory, plugins, and multi-agent scaffolding as far as each CLI allows.
- ``count``: inspect a recorded run directory and print a table of every block
  the agent received (basic instructions, developer/system/user messages, tool
  names and descriptions, and tool answers), reporting blocks omitted by a CLI's
  session record as ``not visible`` rather than zero. With ``--language uk``,
  exits non-zero if any non-tool block contains more than 20 English words.

Credentials are never copied, printed, or refreshed twice: Codex symlinks
``auth.json`` with ``NO_RENEWAL_ENV`` and unlinks the symlink on exit; AGY
symlinks the active ``antigravity-oauth-token`` and unlinks it on exit.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import selectors
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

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

UK_WORD_RE = re.compile(r"[А-Яа-яіїєґІЇЄҐ][А-Яа-яіїєґІЇЄҐ'’ʼ\u0301-]*")
EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']+|(?<![A-Za-z0-9_])[AIa](?![A-Za-z0-9_])")

ENGLISH_BLOCK_WORD_LIMIT = 0  # not-a-parameter: zero-English policy for Ukrainian runs
PREVIEW_CHARS = 80  # not-a-parameter: AC-03 display column width
NOT_VISIBLE = "not visible"
_PREFLIGHT_UK_SENTENCE = "Привітайся одним реченням."

_META_FILE = "clean_start_meta.json"
_TOOL_DESC_FILE = "tool_descriptions.json"
_PAGE_FILE = "session_proof.html"
_AGY_TOKEN_NAME = "antigravity-oauth-token"
_AGY_CLEAN_AGENT_NAME = "clean"
_DEFAULT_RUN_TIMEOUT_S = 3000  # not-a-parameter: specification default for run --timeout
_PREFLIGHT_TIMEOUT_S = 180  # not-a-parameter: short canary pre-flight bound
_PROBE_TIMEOUT_S = 60  # not-a-parameter: local MCP list pre-check bound
_AGY_TIMEOUT_GRACE_S = 30  # not-a-parameter: grace window beyond agy --print-timeout
_JSON_MAX_DEPTH = 512  # not-a-parameter: bounded JSON parser depth
_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FILE_READ_TOOLS: frozenset[str] = frozenset(
    {"read_file", "view_file", "shell", "exec_command", "shell_command", "local_shell_call", "exec"}
)
_CODEX_FILE_READ_FEATURES: frozenset[str] = frozenset({"shell_tool", "unified_exec", "code_mode_host"})

_CODEX_DISABLE_FEATURES: tuple[str, ...] = (
    "hooks",
    "multi_agent",
    "multi_agent_v2",
    "plugins",
    "remote_plugin",
    "apps",
    "memories",
    "external_agent_memory_import",
    "shell_tool",
    "goals",
    "browser_use",
    "in_app_browser",
    "image_generation",
    "pets",
    "sleep_tool",
    "view_image",
    "code_mode_host",
    "computer_use",
    "model_catalog_in_context",
    "model_catalog_lookup",
    "unified_exec",
    "shell_snapshot",
    "skill_mcp_dependency_install",
    "defer_async_user_messaging",
    "defer_goal_tools",
    "incremental_tools",
    "incremental_tools_legacy",
    "incremental_exec_tools",
    "deferred_tool_world_state",
)

_CODEX_TOOL_OUTPUT_TYPES: frozenset[str] = frozenset(
    {
        "function_call_output",
        "custom_tool_call_output",
        "mcp_tool_call_output",
        "local_shell_call_output",
    }
)


@dataclass(frozen=True)
class CountRow:
    """One received block/message row in a clean-start language audit."""

    block: str
    origin: str
    uk_words: int | None
    en_words: int | None
    preview: str
    is_tool: bool
    visible: bool = True
    full_text: str = ""


@dataclass(frozen=True)
class EnglishViolation:
    """One unallowed English leak found in a non-tool received block."""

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


def word_counts(text: str) -> tuple[int, int]:
    """Return ``(ukrainian_words, english_words)`` using the session-words rules."""
    return len(UK_WORD_RE.findall(text)), len(EN_WORD_RE.findall(text))


def preview_text(text: str, limit: int = PREVIEW_CHARS) -> str:
    """Flatten whitespace and return up to ``limit`` characters for table display."""
    flat = " ".join(text.split())
    return flat[:limit]


def load_allow_rest(path: Path | None) -> tuple[str, ...]:
    """Read verbatim allowed text blocks from ``--allow-rest FILE`` (separated by ``---`` lines)."""
    if path is None:
        return ()
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return ()
    parts = re.split(r"\r?\n---\r?\n", raw)
    return tuple(part.strip("\r\n") for part in parts if part.strip("\r\n"))


def strip_allowed_text(text: str, allow_rest: Sequence[str]) -> str:
    """Remove exact verbatim occurrences of each ``allow_rest`` block from ``text``."""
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
) -> list[EnglishViolation]:
    """Find every visible non-tool block with unallowed English words."""
    violations: list[EnglishViolation] = []
    for row in report.rows:
        if row.is_tool or not row.visible:
            continue
        source_text = row.full_text if row.full_text else row.preview
        residual = strip_allowed_text(source_text, allow_rest)
        words = tuple(EN_WORD_RE.findall(residual))
        if len(words) > max_english_words:
            violations.append(
                EnglishViolation(
                    block=row.block,
                    origin=row.origin,
                    words=words,
                    text=residual.strip(),
                )
            )
    return violations


def format_violations(violations: Sequence[EnglishViolation]) -> str:
    """Format unallowed English leaks with exact place, words, and text."""
    lines = ["Refused: unallowed English words found in Ukrainian start:"]
    for v in violations:
        excerpt = " ".join(v.text.split())
        lines.append(f"  - place: {v.block} ({v.origin}) | words ({len(v.words)}): {', '.join(v.words)}")
        lines.append(f"    text: {excerpt}")
    return "\n".join(lines)


def has_english_violation(
    report: CountReport,
    *,
    allow_rest: Sequence[str] = (),
    max_english_words: int = ENGLISH_BLOCK_WORD_LIMIT,
) -> bool:
    """Whether any visible non-tool block contains unallowed English words."""
    return bool(find_english_violations(report, allow_rest=allow_rest, max_english_words=max_english_words))


def _extract_content_text(content: Any) -> str:
    """Extract plain text from Codex/AGY message content or tool output payloads."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(item.get("content"), str):
                    parts.append(str(item["content"]))
        return "\n".join(parts)
    if isinstance(content, Mapping):
        text = content.get("text")
        if isinstance(text, str):
            return text
        if isinstance(content.get("output"), str):
            return str(content["output"])
        return json.dumps(content, ensure_ascii=False)
    return ""


def _iter_codex_additional_tools(tools: Sequence[Any], prefix: str = "") -> list[tuple[str, str]]:
    """Flatten Codex ``additional_tools`` namespaces into ``(qualified_name, description)``."""
    found: list[tuple[str, str]] = []
    for entry in tools:
        if not isinstance(entry, Mapping):
            continue
        raw_name = str(entry.get("name") or "").strip()
        qualified = f"{prefix}.{raw_name}" if prefix and raw_name else (raw_name or prefix or "tool")
        nested = entry.get("tools")
        if isinstance(nested, list) and nested:
            ns_desc = str(entry.get("description") or "").strip()
            if ns_desc:
                found.append((qualified, ns_desc))
            found.extend(_iter_codex_additional_tools(nested, prefix=qualified))
        else:
            desc = str(entry.get("description") or "")
            found.append((qualified, desc))
    return found


def parse_codex_rollout(path: Path) -> CountReport:
    """Parse a Codex session rollout JSONL into received-input rows."""
    rows: list[CountRow] = []
    saw_base_instructions = False
    input_tokens: int | None = None
    call_names: dict[str, str] = {}

    raw_text = path.read_text(encoding="utf-8")
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except ValueError as exc:
            raise ValueError(f"invalid JSON in Codex rollout at line {line_no}") from exc
        if not isinstance(event, Mapping):
            continue
        event_type = event.get("type")
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue

        if event_type == "session_meta":
            base = payload.get("base_instructions")
            if base is None:
                base = payload.get("instructions")
            base_text = base.get("text") if isinstance(base, Mapping) else (base if isinstance(base, str) else None)
            saw_base_instructions = True
            if isinstance(base_text, str):
                uk, en = word_counts(base_text)
                rows.append(
                    CountRow(
                        block="basic instructions",
                        origin="session_meta",
                        uk_words=uk,
                        en_words=en,
                        preview=preview_text(base_text),
                        is_tool=False,
                        full_text=base_text,
                    )
                )
            else:
                rows.append(
                    CountRow(
                        block="basic instructions",
                        origin="session_meta",
                        uk_words=None,
                        en_words=None,
                        preview=NOT_VISIBLE,
                        is_tool=False,
                        visible=False,
                    )
                )
        elif event_type == "response_item":
            ptype = payload.get("type")
            if ptype == "message":
                role = str(payload.get("role") or "unknown").lower()
                if role == "assistant":
                    continue
                text = _extract_content_text(payload.get("content"))
                uk, en = word_counts(text)
                rows.append(
                    CountRow(
                        block=f"{role} message",
                        origin=role,
                        uk_words=uk,
                        en_words=en,
                        preview=preview_text(text),
                        is_tool=False,
                        full_text=text,
                    )
                )
            elif ptype == "additional_tools":
                raw_tools = payload.get("tools")
                if isinstance(raw_tools, list):
                    for tool_name, desc in _iter_codex_additional_tools(raw_tools):
                        combined = f"{tool_name}\n{desc}" if desc else tool_name
                        uk, en = word_counts(combined)
                        rows.append(
                            CountRow(
                                block="tool description",
                                origin=tool_name,
                                uk_words=uk,
                                en_words=en,
                                preview=preview_text(f"{tool_name}: {desc}" if desc else tool_name),
                                is_tool=True,
                                full_text=combined,
                            )
                        )
            elif ptype in {"function_call", "custom_tool_call", "mcp_tool_call"}:
                call_id = payload.get("call_id")
                call_tool_name = payload.get("name")
                if isinstance(call_id, str) and isinstance(call_tool_name, str) and call_tool_name:
                    call_names[call_id] = call_tool_name
            elif ptype in _CODEX_TOOL_OUTPUT_TYPES:
                call_id = str(payload.get("call_id") or "")
                origin = str(payload.get("name") or call_names.get(call_id) or "tool")
                text = _extract_content_text(payload.get("output"))
                uk, en = word_counts(text)
                block = "file read" if origin in _FILE_READ_TOOLS or ptype == "local_shell_call_output" else "tool answer"
                rows.append(
                    CountRow(
                        block=block,
                        origin=origin,
                        uk_words=uk,
                        en_words=en,
                        preview=preview_text(text),
                        is_tool=True,
                        full_text=text,
                    )
                )
        elif event_type == "token_usage_record" and input_tokens is None:
            usage = payload.get("usage")
            if isinstance(usage, Mapping) and isinstance(usage.get("input_tokens"), int):
                input_tokens = usage["input_tokens"]

    if not saw_base_instructions:
        rows.insert(
            0,
            CountRow(
                block="basic instructions",
                origin="cli",
                uk_words=None,
                en_words=None,
                preview=NOT_VISIBLE,
                is_tool=False,
                visible=False,
            ),
        )

    # Codex rollout JSONL never logs top-level / MCP tool schemas sent in the API tools list.
    rows.append(
        CountRow(
            block="tool descriptions (MCP / top-level)",
            origin="cli",
            uk_words=None,
            en_words=None,
            preview=f"{NOT_VISIBLE} (Codex rollout omits top-level/MCP tool schemas)",
            is_tool=True,
            visible=False,
        )
    )
    return CountReport(cli="codex", session_path=path, rows=tuple(rows), input_tokens=input_tokens)


def parse_agy_transcript(path: Path) -> CountReport:
    """Parse an AGY transcript JSONL into received-input rows.

    AGY transcripts omit both the compiled system instructions and tool
    declarations, so those blocks are always emitted as ``not visible``.
    """
    rows: list[CountRow] = [
        CountRow(
            block="basic instructions",
            origin="cli",
            uk_words=None,
            en_words=None,
            preview=f"{NOT_VISIBLE} (AGY transcript omits system instructions)",
            is_tool=False,
            visible=False,
        ),
        CountRow(
            block="tool descriptions",
            origin="cli",
            uk_words=None,
            en_words=None,
            preview=f"{NOT_VISIBLE} (AGY transcript omits tool schemas)",
            is_tool=True,
            visible=False,
        ),
    ]
    input_tokens: int | None = None
    pending_tools: list[str] = []

    raw_text = path.read_text(encoding="utf-8")
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except ValueError as exc:
            raise ValueError(f"invalid JSON in AGY transcript at line {line_no}") from exc
        if not isinstance(event, Mapping):
            continue

        etype = str(event.get("type") or "")
        source = str(event.get("source") or "unknown").lower()

        if etype == "USER_INPUT":
            text = _extract_content_text(event.get("content"))
            uk, en = word_counts(text)
            rows.append(
                CountRow(
                    block="user message",
                    origin=source,
                    uk_words=uk,
                    en_words=en,
                    preview=preview_text(text),
                    is_tool=False,
                    full_text=text,
                )
            )
        elif etype == "SYSTEM_MESSAGE":
            text = _extract_content_text(event.get("content"))
            uk, en = word_counts(text)
            rows.append(
                CountRow(
                    block="system message",
                    origin=source,
                    uk_words=uk,
                    en_words=en,
                    preview=preview_text(text),
                    is_tool=False,
                    full_text=text,
                )
            )
        elif etype == "PLANNER_RESPONSE":
            if input_tokens is None and isinstance(event.get("input_tokens"), int):
                input_tokens = event["input_tokens"]
            raw_calls = event.get("tool_calls")
            if isinstance(raw_calls, list):
                for call in raw_calls:
                    if not isinstance(call, Mapping):
                        continue
                    name = str(call.get("name") or "tool")
                    args = call.get("args")
                    if name == "call_mcp_tool" and isinstance(args, Mapping):
                        srv = args.get("ServerName")
                        tool = args.get("ToolName")
                        if isinstance(srv, str) and isinstance(tool, str):
                            name = f"{srv}/{tool}"
                    pending_tools.append(name)
        elif etype in {"GENERIC", "MCP_TOOL"}:
            origin = (
                str(event.get("tool_name"))
                if isinstance(event.get("tool_name"), str) and event.get("tool_name")
                else (pending_tools.pop(0) if pending_tools else etype.lower())
            )
            payload = event.get("content")
            if payload is None:
                payload = event.get("output") if event.get("output") is not None else event.get("result")
            text = _extract_content_text(payload)
            uk, en = word_counts(text)
            block = "file read" if origin in _FILE_READ_TOOLS else "tool answer"
            rows.append(
                CountRow(
                    block=block,
                    origin=origin,
                    uk_words=uk,
                    en_words=en,
                    preview=preview_text(text),
                    is_tool=True,
                    full_text=text,
                )
            )

    return CountReport(cli="agy", session_path=path, rows=tuple(rows), input_tokens=input_tokens)


def _detect_session_record(out_dir: Path) -> tuple[str, Path]:
    """Locate ``(cli, session_file)`` inside ``out_dir``."""
    meta_path = out_dir / _META_FILE
    if meta_path.is_file():
        meta = json_depth.loads(meta_path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
        if isinstance(meta, Mapping):
            cli = meta.get("cli")
            rel = meta.get("session_record")
            if cli in {"codex", "agy"} and isinstance(rel, str) and rel:
                candidate = (out_dir / rel).resolve()
                if candidate.is_file():
                    return cli, candidate

    codex_hits = sorted(out_dir.rglob("rollout-*.jsonl"))
    if codex_hits:
        return "codex", codex_hits[-1]

    agy_full = sorted(out_dir.rglob("transcript_full.jsonl"))
    if agy_full:
        return "agy", agy_full[-1]

    agy_compact = sorted(out_dir.rglob("transcript.jsonl"))
    if agy_compact:
        return "agy", agy_compact[-1]

    for candidate in sorted(out_dir.rglob("*.jsonl")):
        if candidate.name == "stdout.jsonl":
            continue
        first_line = next((ln.strip() for ln in candidate.read_text(encoding="utf-8").splitlines() if ln.strip()), "")
        if not first_line:
            continue
        try:
            obj = json_depth.loads(first_line, max_depth=_JSON_MAX_DEPTH)
        except ValueError:
            continue
        if isinstance(obj, Mapping):
            if obj.get("type") == "session_meta":
                return "codex", candidate
            if obj.get("type") in {"USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE", "GENERIC", "MCP_TOOL"}:
                return "agy", candidate

    raise FileNotFoundError(f"no Codex rollout or AGY transcript found under {out_dir}")


def _format_tool_schema_text(server_name: str, tool: Mapping[str, Any]) -> str:
    """Format one MCP tool's name, description, and parameter schema for word counting and proof."""
    name = str(tool.get("name") or "tool")
    desc = str(tool.get("description") or "").strip()
    schema = tool.get("inputSchema")
    parts = [f"{server_name}/{name}"]
    if desc:
        parts.append(desc)
    if isinstance(schema, Mapping):
        props = schema.get("properties")
        required = set(schema.get("required") or ()) if isinstance(schema.get("required"), list) else set()
        if isinstance(props, Mapping) and props:
            param_lines: list[str] = []
            for pname, pspec in props.items():
                if isinstance(pspec, Mapping):
                    ptype = pspec.get("type")
                    pdesc = str(pspec.get("description") or "").strip()
                    req_mark = " (required)" if pname in required else ""
                    type_part = f": {ptype}" if ptype else ""
                    desc_part = f" - {pdesc}" if pdesc else ""
                    param_lines.append(f"{pname}{type_part}{req_mark}{desc_part}")
                else:
                    param_lines.append(str(pname))
            parts.append("parameters: " + "; ".join(param_lines))
        elif schema:
            parts.append(json.dumps(schema, ensure_ascii=False))
    return "\n".join(parts)


def _load_tool_description_rows(out_dir: Path) -> tuple[list[CountRow], str | None]:
    """Read queried MCP tool descriptions from ``out_dir / tool_descriptions.json`` if present."""
    path = out_dir / _TOOL_DESC_FILE
    if not path.is_file():
        return [], None
    data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(data, Mapping):
        return [], None
    server_name = str(data.get("server_name") or "sources")
    source_note = str(
        data.get("source")
        or f"Queried directly from the stdio MCP server '{server_name}' via tools/list with the same start command."
    )
    raw_tools = data.get("tools")
    if not isinstance(raw_tools, list):
        return [], source_note
    rows: list[CountRow] = []
    for entry in raw_tools:
        if not isinstance(entry, Mapping):
            continue
        tname = str(entry.get("name") or "tool")
        full_text = _format_tool_schema_text(server_name, entry)
        uk, en = word_counts(full_text)
        rows.append(
            CountRow(
                block="sent as tool description",
                origin=f"{server_name}/{tname}",
                uk_words=uk,
                en_words=en,
                preview=preview_text(full_text),
                is_tool=True,
                visible=True,
                full_text=full_text,
            )
        )
    return rows, source_note


def count_session(out_dir: Path) -> CountReport:
    """Detect and parse the session record inside ``out_dir``, merging queried MCP tool descriptions."""
    cli, session_path = _detect_session_record(out_dir)
    base = parse_codex_rollout(session_path) if cli == "codex" else parse_agy_transcript(session_path)

    tool_rows, tool_source = _load_tool_description_rows(out_dir)
    if not tool_rows and tool_source is None:
        return base

    meta: Mapping[str, Any] = {}
    meta_path = out_dir / _META_FILE
    if meta_path.is_file():
        loaded = json_depth.loads(meta_path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
        if isinstance(loaded, Mapping):
            meta = loaded
    has_staged_files = bool(meta.get("files_staged"))

    merged: list[CountRow] = []
    for row in base.rows:
        if cli == "codex" and not row.visible and row.block == "tool descriptions (MCP / top-level)":
            merged.extend(tool_rows)
            if has_staged_files:
                merged.append(
                    CountRow(
                        block="built-in file-read tool description",
                        origin="cli",
                        uk_words=None,
                        en_words=None,
                        preview=f"{NOT_VISIBLE} (Codex rollout omits built-in shell_tool schema)",
                        is_tool=True,
                        visible=False,
                    )
                )
            continue
        merged.append(row)
        if cli == "agy" and not row.visible and row.block == "tool descriptions":
            merged.extend(tool_rows)

    return CountReport(
        cli=base.cli,
        session_path=base.session_path,
        rows=tuple(merged),
        input_tokens=base.input_tokens,
        tool_descriptions_source=tool_source,
    )


def format_table(report: CountReport) -> str:
    """Format a :class:`CountReport` as a fixed-width Markdown table plus summary."""
    headers = ("Block", "Sender", "UK", "EN", "First 80 chars")
    body: list[tuple[str, str, str, str, str]] = []
    for row in report.rows:
        uk_s = str(row.uk_words) if row.visible and row.uk_words is not None else NOT_VISIBLE
        en_s = str(row.en_words) if row.visible and row.en_words is not None else NOT_VISIBLE
        prev_s = row.preview.replace("|", "\\|")
        body.append((row.block, row.origin, uk_s, en_s, prev_s))

    widths = [max(len(headers[idx]), *(len(r[idx]) for r in body)) for idx in range(len(headers))] if body else [
        len(h) for h in headers
    ]

    def _fmt(cells: Sequence[str]) -> str:
        return "| " + " | ".join(cells[i].ljust(widths[i]) for i in range(len(cells))) + " |"

    sep = "| " + " | ".join("-" * w for w in widths) + " |"
    lines = [_fmt(headers), sep, *(_fmt(r) for r in body)]

    non_tool_uk = sum(r.uk_words or 0 for r in report.rows if not r.is_tool and r.visible)
    non_tool_en = sum(r.en_words or 0 for r in report.rows if not r.is_tool and r.visible)
    tool_uk = sum(r.uk_words or 0 for r in report.rows if r.is_tool and r.visible)
    tool_en = sum(r.en_words or 0 for r in report.rows if r.is_tool and r.visible)
    hidden = [r.block for r in report.rows if not r.visible]

    summary = (
        f"CLI: {report.cli} | visible non-tool words: UK={non_tool_uk} EN={non_tool_en}"
        f" | visible tool words: UK={tool_uk} EN={tool_en}"
    )
    if report.input_tokens is not None:
        summary += f" | turn-1 input_tokens={report.input_tokens}"
    lines.append("")
    lines.append(summary)
    if report.tool_descriptions_source:
        lines.append(f"Tool descriptions source: {report.tool_descriptions_source}")
    if hidden:
        lines.append(f"Not visible in CLI record: {', '.join(hidden)}")
    return "\n".join(lines)


def _role_model_and_effort(role: str) -> tuple[str, str | None]:
    """Resolve writer/reviewer model and effort from ``agent_defaults.yaml``."""
    defaults = load_agent_defaults()
    if role == "writer":
        profile = defaults["codex_home"]["profiles"]["astra_advisor_high"]
        return str(profile["model"]), str(profile["effort"])
    if role == "reviewer":
        model = str(defaults["acpx"]["acpx-agy-shadow"]["default_model"])
        return model, None
    raise ValueError(f"unsupported role: {role!r}")


def _sources_launch() -> tuple[Path, Path]:
    """Resolve ``(python_bin, sources_server)`` preferring the product venv interpreter."""
    py_bin, server = sources_server_launch()
    venv_py = review_server_checkout() / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return venv_py, server
    return py_bin, server


@dataclass(frozen=True)
class _McpServerSpec:
    """Resolved stdio MCP server configuration for one clean-start run."""

    name: str
    command: str
    args: tuple[str, ...]
    env: dict[str, str]
    allowed_tools: tuple[str, ...] | None
    denied_tools: tuple[str, ...] = ()

    def to_meta(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": self.command,
            "args": list(self.args),
            "env": dict(self.env),
        }


def _parse_tools_file(tools_file: Path) -> tuple[str, tuple[str, ...] | None]:
    """Read server name and optional tool list from a JSON or YAML ``--tools FILE``."""
    resolved = tools_file.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"tools file not found: {resolved}")
    raw = resolved.read_text(encoding="utf-8")
    if resolved.suffix.lower() == ".json":
        data = json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
    else:
        data = yaml.safe_load(raw)
    if not isinstance(data, Mapping):
        raise ValueError(f"tools file must parse to a mapping: {resolved}")

    server_raw = data.get("server_name")
    if server_raw is None:
        server_val = data.get("server")
        if isinstance(server_val, str):
            server_raw = server_val
        elif isinstance(server_val, Mapping):
            server_raw = server_val.get("name")
    if server_raw is None:
        server_raw = data.get("name")
    if not isinstance(server_raw, str) or not _SERVER_NAME_RE.fullmatch(server_raw):
        raise ValueError(f"tools file must declare a valid server name (server_name, server, or name): {resolved}")

    declared_tools: tuple[str, ...] | None = None
    raw_tools = data.get("tools")
    if isinstance(raw_tools, list):
        names: list[str] = []
        for entry in raw_tools:
            if isinstance(entry, str) and entry.strip():
                names.append(entry.strip())
            elif isinstance(entry, Mapping) and isinstance(entry.get("name"), str) and entry["name"].strip():
                names.append(entry["name"].strip())
        if names:
            declared_tools = tuple(names)
    elif isinstance(raw_tools, Mapping):
        keys = [str(k).strip() for k in raw_tools if str(k).strip()]
        if keys:
            declared_tools = tuple(keys)
    return server_raw, declared_tools


def _resolve_mcp_server(
    tools_file: Path | None,
    *,
    names_mode: str = "latin",
    record_path: Path | None = None,
) -> _McpServerSpec:
    """Resolve either the default ``sources`` server or ``sources_layer --tools FILE``."""
    if tools_file is not None:
        resolved = tools_file.resolve()
        try:
            table = sources_layer.load_tools_table(resolved)
        except (ValueError, KeyError, TypeError):
            server_name, declared_tools = _parse_tools_file(resolved)
        else:
            # Codex rejects Cyrillic in the MCP server name (^[a-zA-Z0-9_:@/.-]+$), and Gemini
            # rejects it too, so both CLIs use the KMU-2010 wire server name while tool names
            # follow names_mode (cyrillic for Codex, latin for Gemini).
            server_name = table.server_wire_name
            declared_tools = (
                None
                if names_mode == "cyrillic"
                else tuple(tool.exposed_name(names_mode) for tool in table.tools)
            )
        env: dict[str, str] = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
        for key in ("PYTHONPATH", "LU_PRODUCT_ROOT", "LU_STATE_ROOT", "LU_HOST_CONTEXT"):
            if os.environ.get(key):
                env[key] = os.environ[key]
        args: list[str] = [
            "-m",
            "lu_machinery.ops.sources_layer",
            "--tools",
            str(resolved),
            "--names",
            names_mode,
        ]
        if record_path is not None:
            args.extend(["--record", str(record_path)])
        return _McpServerSpec(
            name=server_name,
            command=str(Path(sys.executable)),
            args=tuple(args),
            env=env,
            allowed_tools=declared_tools,
            denied_tools=(),
        )

    python_bin, sources_server = _sources_launch()
    readers, writers = sources_tool_sets(sources_server)
    return _McpServerSpec(
        name="sources",
        command=str(python_bin),
        args=tuple(sources_server_args(sources_server)),
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
        allowed_tools=readers,
        denied_tools=writers,
    )


def _stage_files(files_dir: Path, work_dir: Path) -> list[str]:
    """Copy regular files from ``files_dir`` into ``work_dir`` read-only; refuse symlinks."""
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
            os.chmod(dest, 0o444)
            staged.append(rel.as_posix())
    return staged


def _render_clean_codex_config(
    *,
    instructions_file: Path,
    server: _McpServerSpec,
) -> str:
    """Render minimal Codex ``config.toml`` with custom instructions, no bundled skills, and one MCP server."""
    lines = [
        "# Auto-generated by lu_machinery.ops.clean_start.",
        'approval_policy = "never"',
        'sandbox_mode = "read-only"',
        "project_doc_max_bytes = 0",
        "include_permissions_instructions = false",
        "include_environment_context = false",
        "include_environment_context_time = false",
        "include_collaboration_mode_instructions = false",
        "include_apps_instructions = false",
        f"model_instructions_file = {json.dumps(str(instructions_file))}",
        "",
        "[skills.bundled]",
        "enabled = false",
        "",
        f"[mcp_servers.{server.name}]",
        f"command = {json.dumps(server.command)}",
        "args = [" + ", ".join(json.dumps(arg) for arg in server.args) + "]",
        "required = true",
    ]
    if server.allowed_tools is not None:
        lines.append(f"enabled_tools = {json.dumps(list(server.allowed_tools))}")
        lines.append('default_tools_approval_mode = "prompt"')
    else:
        lines.append('default_tools_approval_mode = "approve"')
    lines.extend(["", f"[mcp_servers.{server.name}.env]"])
    for key, val in server.env.items():
        lines.append(f"{key} = {json.dumps(val)}")
    if server.allowed_tools is not None:
        for name in server.allowed_tools:
            lines.extend(["", f"[mcp_servers.{server.name}.tools.{name}]", 'approval_mode = "approve"'])
    return "\n".join(lines) + "\n"


def _agy_mcp_config(server: _McpServerSpec) -> dict[str, Any]:
    """Build AGY ``mcp_config.json`` defining only ``server`` started via ``env -i``."""
    if server.name == "sources" and len(server.args) == 2 and server.args[0] == "-I":
        return isolated_sources_mcp_config(Path(server.command), Path(server.args[1]))
    assignments = [f"{k}={v}" for k, v in server.env.items()]
    return {
        "mcpServers": {
            server.name: {
                "command": "/usr/bin/env",
                "args": ["-i", *assignments, server.command, *server.args],
            }
        }
    }


def probe_mcp_tools(server: _McpServerSpec, *, timeout: float = _PROBE_TIMEOUT_S) -> list[dict[str, Any]]:
    """Query the exact stdio MCP server via JSON-RPC ``tools/list`` and filter to enabled tools."""
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "clean-start-tool-probe", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    payload = ("\n".join(json.dumps(req, ensure_ascii=False) for req in requests) + "\n").encode("utf-8")
    with subprocess.Popen(
        [server.command, *server.args],
        env=dict(server.env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(payload)
            proc.stdin.flush()
            deadline = time.monotonic() + timeout
            pending = b""
            max_bytes = 8 * 1024 * 1024  # not-a-parameter: memory bound for MCP tools/list response
            total_read = 0
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline:
                    remaining = max(0.0, deadline - time.monotonic())
                    if not sel.select(remaining):
                        break
                    chunk = os.read(proc.stdout.fileno(), 65536)  # not-a-parameter: single pipe read size
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        raise RuntimeError("MCP tools/list response exceeded 8 MiB")
                    pending += chunk
                    while b"\n" in pending:
                        raw_line, pending = pending.split(b"\n", 1)
                        text = raw_line.decode("utf-8", errors="replace").strip()
                        if not text:
                            continue
                        try:
                            msg = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
                        except ValueError:
                            continue
                        if isinstance(msg, Mapping) and msg.get("id") == 2:
                            result = msg.get("result")
                            raw_tools = result.get("tools") if isinstance(result, Mapping) else None
                            if not isinstance(raw_tools, list):
                                raise RuntimeError("MCP tools/list returned no tools list")
                            allowed = set(server.allowed_tools) if server.allowed_tools is not None else None
                            filtered: list[dict[str, Any]] = []
                            for item in raw_tools:
                                if not isinstance(item, Mapping):
                                    continue
                                name = str(item.get("name") or "")
                                if not name:
                                    continue
                                if allowed is not None and name not in allowed:
                                    continue
                                filtered.append(
                                    {
                                        "name": name,
                                        "description": str(item.get("description") or ""),
                                        "inputSchema": item.get("inputSchema") if isinstance(item.get("inputSchema"), Mapping) else {},
                                    }
                                )
                            return filtered
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)  # not-a-parameter: graceful stdio child shutdown
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    raise RuntimeError(f"timed out waiting for MCP tools/list from {server.name!r}")


def _write_tool_descriptions(out: Path, server: _McpServerSpec) -> str | None:
    """Query ``server`` via ``tools/list`` and persist ``tool_descriptions.json`` in ``out``."""
    tools = probe_mcp_tools(server)
    payload = {
        "source": (
            f"Queried directly from the stdio MCP server {server.name!r} via JSON-RPC tools/list "
            f"using the same command as the run ({Path(server.command).name} {' '.join(server.args)})."
        ),
        "server_name": server.name,
        "command": server.command,
        "args": list(server.args),
        "tools": tools,
    }
    target = out / _TOOL_DESC_FILE
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target.name


def _real_codex_auth_path() -> Path:
    """Locate the existing Codex ``auth.json`` without copying or reading its contents."""
    base = Path(os.environ.get("CODEX_HOME") or default_codex_home())
    auth = base / "auth.json"
    if not auth.is_file():
        raise RuntimeError("Codex auth.json not found in active CODEX_HOME; sign in first")
    return auth


def _active_agy_token_path() -> Path:
    """Locate the active AGY OAuth token file without copying or reading its contents."""
    app_data = Path(os.environ.get("AGY_APP_DATA_DIR") or (Path.home() / ".gemini" / "antigravity-cli"))
    token = app_data / _AGY_TOKEN_NAME
    if not token.is_file():
        raise RuntimeError(f"AGY {_AGY_TOKEN_NAME} not found in active AGY_APP_DATA_DIR; sign in first")
    return token


def _verify_codex_sources_only(
    codex_bin: str,
    work_dir: Path,
    env: Mapping[str, str],
    *,
    expected_server: str = "sources",
) -> None:
    """Fail closed unless ``codex mcp list --json`` reports exactly ``[expected_server]``."""
    proc = subprocess.run(
        [codex_bin, "mcp", "list", "--json"],
        cwd=work_dir,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=_PROBE_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"codex mcp list failed with exit {proc.returncode}")
    servers = json_depth.loads(proc.stdout, max_depth=_JSON_MAX_DEPTH)
    if not isinstance(servers, list):
        raise RuntimeError("codex mcp list --json did not return a list")
    names = sorted(str(item.get("name")) for item in servers if isinstance(item, Mapping))
    if names != [expected_server]:
        raise RuntimeError(f"expected only [{expected_server!r}] MCP server, got {names!r}")


def _verify_agy_sources_only(
    agy_bin: str,
    work_dir: Path,
    env: Mapping[str, str],
    *,
    expected_server: str = "sources",
) -> None:
    """Fail closed unless ``agy mcp list`` reports only the enabled stdio ``expected_server``."""
    proc = subprocess.run(
        [agy_bin, "mcp", "list"],
        cwd=work_dir,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=_PROBE_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"agy mcp list failed with exit {proc.returncode}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) != 2 or not lines[0].startswith("NAME") or not lines[1].startswith(f"{expected_server} "):
        raise RuntimeError(f"expected agy mcp list to report exclusively the {expected_server!r} server")


def _load_set_inputs(set_dir: Path, message_file: Path | None) -> tuple[Path, str, str]:
    """Read ``instructions.md`` and ``prompt.md`` (or ``message_file``) from ``set_dir``."""
    if not set_dir.is_dir():
        raise FileNotFoundError(f"set folder not found: {set_dir}")
    instructions_path = (set_dir / "instructions.md").resolve()
    if not instructions_path.is_file():
        raise FileNotFoundError(f"instructions.md not found in {set_dir}")
    instructions_text = instructions_path.read_text(encoding="utf-8")

    prompt_path = message_file.resolve() if message_file is not None else (set_dir / "prompt.md").resolve()
    if not prompt_path.is_file():
        raise FileNotFoundError(f"prompt file not found: {prompt_path}")
    prompt_text = prompt_path.read_text(encoding="utf-8")
    return instructions_path, instructions_text, prompt_text


def _prepare_out_dir(out_dir: Path) -> Path:
    """Create ``out_dir`` and refuse to overwrite an existing clean-start run."""
    resolved = out_dir.resolve()
    if (resolved / _META_FILE).exists():
        raise FileExistsError(f"output directory already holds a clean_start run: {resolved}")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def run_writer(
    *,
    set_dir: Path,
    out_dir: Path,
    message_file: Path | None = None,
    files_dir: Path | None = None,
    tools_file: Path | None = None,
    timeout: float = _DEFAULT_RUN_TIMEOUT_S,
) -> Path:
    """Run the clean-start Codex writer and return the path to ``clean_start_meta.json``."""
    instructions_path, _, prompt_text = _load_set_inputs(set_dir, message_file)
    model, effort = _role_model_and_effort("writer")
    assert effort is not None
    codex_bin = shutil.which("codex")
    if not codex_bin:
        raise RuntimeError("codex binary not found on PATH")
    real_auth = _real_codex_auth_path()
    out = _prepare_out_dir(out_dir)
    layer_record = out / "sources_layer_record.jsonl" if tools_file is not None else None
    server = _resolve_mcp_server(tools_file, names_mode="cyrillic", record_path=layer_record)
    work_dir = out / "work"
    codex_home = out / "codex-home"
    fake_home = out / "home"
    work_dir.mkdir(mode=0o700)
    codex_home.mkdir(mode=0o700)
    fake_home.mkdir(mode=0o700)

    files_staged = _stage_files(files_dir, work_dir) if files_dir is not None else []

    # Copy instructions into out/ so the config references a stable self-contained path.
    staged_instructions = out / "instructions.md"
    staged_instructions.write_text(instructions_path.read_text(encoding="utf-8"), encoding="utf-8")

    (codex_home / "config.toml").write_text(
        _render_clean_codex_config(
            instructions_file=staged_instructions,
            server=server,
        ),
        encoding="utf-8",
    )

    env: dict[str, str] = {
        "PATH": os.environ.get("PATH") or "/usr/bin:/bin",
        "HOME": str(fake_home),
        "CODEX_HOME": str(codex_home),
        "LC_ALL": "C.UTF-8",
        **NO_RENEWAL_ENV,
    }
    response_path = out / "response.txt"
    disabled_features = tuple(
        f for f in _CODEX_DISABLE_FEATURES if not (files_dir is not None and f in _CODEX_FILE_READ_FEATURES)
    )
    cmd = [
        codex_bin,
        "exec",
        "--ignore-rules",
        "--skip-git-repo-check",
        "-s",
        "read-only",
        "-m",
        model,
        "--effort",
        effort,
        "--web-search",
        "disabled",
        "--no-subagents",
        "--no-read-memories",
        "--enable",
        "skip_host_skill_discovery",
        *[arg for feature in disabled_features for arg in ("--disable", feature)],
        "--json",
        "-C",
        str(work_dir),
        "-o",
        str(response_path),
        "-",
    ]

    auth_link = codex_home / "auth.json"
    os.symlink(real_auth, auth_link)
    try:
        _verify_codex_sources_only(codex_bin, work_dir, env, expected_server=server.name)
        tool_desc_file = _write_tool_descriptions(out, server)
        proc = subprocess.run(
            cmd,
            input=prompt_text,
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    finally:
        if auth_link.is_symlink():
            auth_link.unlink()

    (out / "stdout.jsonl").write_text(proc.stdout, encoding="utf-8")
    (out / "stderr.txt").write_text(proc.stderr, encoding="utf-8")

    rollouts = sorted((codex_home / "sessions").rglob("rollout-*.jsonl")) if (codex_home / "sessions").exists() else []
    session_rel = str(rollouts[-1].relative_to(out)) if rollouts else None
    meta = {
        "role": "writer",
        "cli": "codex",
        "model": model,
        "effort": effort,
        "returncode": proc.returncode,
        "timeout_s": timeout,
        "server_name": server.name,
        "mcp_server": server.to_meta(),
        "tool_descriptions_file": tool_desc_file,
        "files_staged": files_staged,
        "session_record": session_rel,
        "response_file": response_path.name if response_path.is_file() else None,
    }
    meta_path = out / _META_FILE
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if proc.returncode != 0:
        raise RuntimeError(f"codex exec failed with exit {proc.returncode}; see {out / 'stderr.txt'}")
    if session_rel is None:
        raise RuntimeError(f"codex exec produced no session rollout under {codex_home / 'sessions'}")
    return meta_path


def _extract_agy_stream_response(stdout: str) -> str:
    """Extract the final response string from AGY ``stream-json`` stdout."""
    for raw_line in reversed(stdout.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except ValueError:
            continue
        if isinstance(event, Mapping) and event.get("event") == "result":
            result = event.get("result")
            if isinstance(result, Mapping):
                response = result.get("response")
                if isinstance(response, str):
                    return response
    return ""


def run_reviewer(
    *,
    set_dir: Path,
    out_dir: Path,
    message_file: Path | None = None,
    files_dir: Path | None = None,
    tools_file: Path | None = None,
    timeout: float = _DEFAULT_RUN_TIMEOUT_S,
) -> Path:
    """Run the clean-start AGY reviewer and return the path to ``clean_start_meta.json``."""
    _, instructions_text, prompt_text = _load_set_inputs(set_dir, message_file)
    model, _ = _role_model_and_effort("reviewer")
    agy_bin = shutil.which("agy")
    if not agy_bin:
        raise RuntimeError("agy binary not found on PATH")
    real_token = _active_agy_token_path()
    out = _prepare_out_dir(out_dir)
    layer_record = out / "sources_layer_record.jsonl" if tools_file is not None else None
    server = _resolve_mcp_server(tools_file, names_mode="latin", record_path=layer_record)
    work_dir = out / "work"
    agy_home = out / "agy-home"
    cfg_dir = agy_home / ".gemini" / "config"
    agents_dir = cfg_dir / "agents"
    app_data = agy_home / ".gemini" / "antigravity-cli"
    work_dir.mkdir(mode=0o700)
    agents_dir.mkdir(parents=True, mode=0o700)
    app_data.mkdir(parents=True, mode=0o700)

    files_staged = _stage_files(files_dir, work_dir) if files_dir is not None else []

    mcp_cfg = _agy_mcp_config(server)
    (cfg_dir / "mcp_config.json").write_text(json.dumps(mcp_cfg, indent=2) + "\n", encoding="utf-8")

    allow_rules: list[str] = []
    if files_dir is not None:
        allow_rules.append(f"read_file({work_dir.resolve()})")
    if server.allowed_tools is not None:
        allow_rules.extend(f"mcp({server.name}/{name})" for name in server.allowed_tools)
    else:
        allow_rules.append(f"mcp({server.name}/*)")
    deny_rules = ["command(*)", "write_file(*)", *(f"mcp({server.name}/{name})" for name in server.denied_tools)]
    settings = {"permissions": {"allow": allow_rules, "deny": deny_rules}}
    (app_data / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

    agent_tools_yaml = "tools:\n  - read_file\n  - list_dir" if files_dir is not None else "tools: []"
    agent_md = (
        "---\n"
        f"name: {_AGY_CLEAN_AGENT_NAME}\n"
        "description: Clean start reviewer\n"
        "mainAgent: true\n"
        f"{agent_tools_yaml}\n"
        "skills: []\n"
        "---\n\n"
        f"{instructions_text.rstrip()}\n"
    )
    (agents_dir / f"{_AGY_CLEAN_AGENT_NAME}.md").write_text(agent_md, encoding="utf-8")

    log_file = out / "agy.log"
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH") or "/usr/bin:/bin",
        "HOME": str(agy_home),
        "AGY_APP_DATA_DIR": str(app_data),
        "LC_ALL": "C.UTF-8",
    }
    stdin_payload = (
        json.dumps(
            {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt_text}]}},
            ensure_ascii=False,
        )
        + "\n"
    )
    print_timeout = f"{max(1, int(timeout))}s"
    cmd = [
        agy_bin,
        "--no-server",
        "--disable-slash-commands",
        "--sandbox",
        "--agent",
        _AGY_CLEAN_AGENT_NAME,
        "--model",
        model,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--print-timeout",
        print_timeout,
        "--log-file",
        str(log_file),
    ]
    if files_dir is not None:
        cmd.extend(["--add-dir", str(work_dir)])

    token_link = app_data / _AGY_TOKEN_NAME
    os.symlink(real_token, token_link)
    try:
        _verify_agy_sources_only(agy_bin, work_dir, env, expected_server=server.name)
        tool_desc_file = _write_tool_descriptions(out, server)
        proc = subprocess.run(
            cmd,
            input=stdin_payload,
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout + _AGY_TIMEOUT_GRACE_S,
            check=False,
        )
    finally:
        if token_link.is_symlink():
            token_link.unlink()

    (out / "stdout.jsonl").write_text(proc.stdout, encoding="utf-8")
    (out / "stderr.txt").write_text(proc.stderr, encoding="utf-8")
    response_text = _extract_agy_stream_response(proc.stdout)
    response_path = out / "response.txt"
    response_path.write_text(response_text, encoding="utf-8")

    brain_dir = app_data / "brain"
    full_hits = sorted(brain_dir.rglob("transcript_full.jsonl")) if brain_dir.exists() else []
    compact_hits = sorted(brain_dir.rglob("transcript.jsonl")) if brain_dir.exists() else []
    session_file = full_hits[-1] if full_hits else (compact_hits[-1] if compact_hits else None)
    session_rel = str(session_file.relative_to(out)) if session_file is not None else None
    meta = {
        "role": "reviewer",
        "cli": "agy",
        "model": model,
        "effort": None,
        "returncode": proc.returncode,
        "timeout_s": timeout,
        "server_name": server.name,
        "mcp_server": server.to_meta(),
        "tool_descriptions_file": tool_desc_file,
        "files_staged": files_staged,
        "session_record": session_rel,
        "response_file": response_path.name,
    }
    meta_path = out / _META_FILE
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if proc.returncode != 0:
        raise RuntimeError(f"agy failed with exit {proc.returncode}; see {out / 'stderr.txt'}")
    if session_rel is None:
        raise RuntimeError(f"agy produced no transcript under {brain_dir}")
    return meta_path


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
    timeout: float = _DEFAULT_RUN_TIMEOUT_S,
) -> Path:
    """Run ``role`` with optional Ukrainian zero-English pre-flight check before the real work."""
    allow_rest = load_allow_rest(allow_rest_file)
    runner = run_writer if role == "writer" else run_reviewer

    if language == "uk":
        out = _prepare_out_dir(out_dir)
        preflight_dir = out / "preflight"
        canary_file = out / "_preflight_message.txt"
        canary_file.write_text(_PREFLIGHT_UK_SENTENCE + "\n", encoding="utf-8")
        preflight_timeout = min(timeout, _PREFLIGHT_TIMEOUT_S)
        try:
            runner(
                set_dir=set_dir,
                out_dir=preflight_dir,
                message_file=canary_file,
                files_dir=files_dir,
                tools_file=tools_file,
                timeout=preflight_timeout,
            )
        finally:
            canary_file.unlink(missing_ok=True)
        preflight_report = count_session(preflight_dir)
        violations = find_english_violations(preflight_report, allow_rest=allow_rest)
        if violations:
            raise EnglishLeakError(format_violations(violations))

    return runner(
        set_dir=set_dir,
        out_dir=out_dir,
        message_file=message_file,
        files_dir=files_dir,
        tools_file=tools_file,
        timeout=timeout,
    )


@dataclass(frozen=True)
class _LookupRecord:
    """One tool call or shell command made by the agent, paired with its answer."""

    kind: str  # "tool call" or "command"
    name: str
    arguments: str
    answer: str
    is_file_read: bool = False


@dataclass(frozen=True)
class _ThoughtRecord:
    """One reasoning/thought record visible (or noted as hidden) in the session."""

    visible_text: str
    hidden_note: str = ""


@dataclass(frozen=True)
class _EnglishWordRow:
    """One distinct (word, category, place) occurrence for the proof sidebar."""

    word: str
    category: str
    place: str
    count: int


@dataclass(frozen=True)
class SessionProofData:
    """Complete parsed session data used to render the single-file proof HTML page."""

    report: CountReport
    meta: dict[str, Any]
    lookups: tuple[_LookupRecord, ...]
    thoughts: tuple[_ThoughtRecord, ...]
    answers: tuple[str, ...]
    english_words: tuple[_EnglishWordRow, ...]
    hidden_thought_note: str | None


def _extract_codex_reasoning_summary(payload: Mapping[str, Any]) -> _ThoughtRecord:
    """Extract visible summary text from a Codex reasoning item, noting encrypted content."""
    summary = payload.get("summary")
    parts: list[str] = []
    if isinstance(summary, list):
        for item in summary:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, Mapping):
                txt = item.get("text") or item.get("summary_text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
    elif isinstance(summary, str) and summary.strip():
        parts.append(summary.strip())
    encrypted = bool(payload.get("encrypted_content"))
    note = "Encrypted reasoning present; raw chain of thought is hidden by the provider." if encrypted else ""
    return _ThoughtRecord(visible_text="\n".join(parts), hidden_note=note)


def _format_arguments(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if raw is None:
        return ""
    return json.dumps(raw, ensure_ascii=False, indent=2)


def _extract_command_text(name: str, arguments: str) -> str | None:
    """Extract shell command text when a tool call runs a shell command."""
    if name not in {"shell", "exec_command", "shell_command", "local_shell_call", "run_command", "exec"}:
        return None
    try:
        parsed = json_depth.loads(arguments, max_depth=_JSON_MAX_DEPTH)
    except ValueError:
        return arguments
    if isinstance(parsed, Mapping):
        for key in ("cmd", "command", "CommandLine"):
            val = parsed.get(key)
            if isinstance(val, str):
                return val
            if isinstance(val, list):
                return " ".join(str(x) for x in val)
    return arguments


def _extract_path_values(raw_args: str) -> list[str]:
    """Extract file path values from JSON tool call arguments if present."""
    try:
        parsed = json_depth.loads(raw_args, max_depth=_JSON_MAX_DEPTH)
    except ValueError:
        return []
    found: list[str] = []
    if isinstance(parsed, Mapping):
        for key, val in parsed.items():
            if isinstance(val, str) and key.lower() in {"path", "file", "filepath", "filename", "directory", "dir"}:
                found.append(val)
    return found


def _collect_codex_details(
    session_path: Path,
) -> tuple[list[_LookupRecord], list[_ThoughtRecord], list[str], bool]:
    lookups: list[_LookupRecord] = []
    thoughts: list[_ThoughtRecord] = []
    answers: list[str] = []
    has_hidden_thoughts = False
    pending_calls: dict[str, tuple[str, str, bool]] = {}

    for raw_line in session_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        if not isinstance(event, Mapping):
            continue
        etype = event.get("type")
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue

        if etype == "response_item":
            ptype = payload.get("type")
            if ptype == "message" and str(payload.get("role") or "").lower() == "assistant":
                txt = _extract_content_text(payload.get("content"))
                if txt.strip():
                    answers.append(txt)
            elif ptype == "reasoning":
                tr = _extract_codex_reasoning_summary(payload)
                if tr.hidden_note:
                    has_hidden_thoughts = True
                thoughts.append(tr)
            elif ptype in {"function_call", "custom_tool_call", "mcp_tool_call", "local_shell_call"}:
                call_id = str(payload.get("call_id") or f"call_{len(pending_calls) + 1}")
                name = str(payload.get("name") or ("local_shell_call" if ptype == "local_shell_call" else "tool"))
                raw_args = payload.get("arguments")
                if raw_args is None:
                    raw_args = payload.get("input") if payload.get("input") is not None else payload.get("action")
                args_str = _format_arguments(raw_args)
                is_cmd = name in _FILE_READ_TOOLS or ptype == "local_shell_call"
                pending_calls[call_id] = (name, args_str, is_cmd)
            elif ptype in _CODEX_TOOL_OUTPUT_TYPES:
                call_id = str(payload.get("call_id") or "")
                name, args_str, is_cmd = pending_calls.pop(
                    call_id,
                    (str(payload.get("name") or "tool"), "", ptype == "local_shell_call_output"),
                )
                ans = _extract_content_text(payload.get("output"))
                lookups.append(
                    _LookupRecord(
                        kind="command" if is_cmd else "tool call",
                        name=name,
                        arguments=args_str,
                        answer=ans,
                        is_file_read=is_cmd,
                    )
                )

    for name, args_str, is_cmd in pending_calls.values():
        lookups.append(
            _LookupRecord(
                kind="command" if is_cmd else "tool call",
                name=name,
                arguments=args_str,
                answer="(no output recorded)",
                is_file_read=is_cmd,
            )
        )
    return lookups, thoughts, answers, has_hidden_thoughts


def _collect_agy_details(
    session_path: Path,
) -> tuple[list[_LookupRecord], list[_ThoughtRecord], list[str], bool]:
    lookups: list[_LookupRecord] = []
    thoughts: list[_ThoughtRecord] = []
    answers: list[str] = []
    has_hidden_thoughts = False
    pending_calls: list[tuple[str, str, bool]] = []

    for raw_line in session_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        if not isinstance(event, Mapping):
            continue
        etype = str(event.get("type") or "")
        if etype == "PLANNER_RESPONSE":
            thought_txt = event.get("thought") or event.get("thinking")
            if isinstance(thought_txt, str) and thought_txt.strip():
                thoughts.append(_ThoughtRecord(visible_text=thought_txt.strip()))
            elif isinstance(event.get("thinking_tokens"), int) and event["thinking_tokens"] > 0:
                has_hidden_thoughts = True
            content = event.get("content")
            if isinstance(content, str) and content.strip():
                answers.append(content)
            raw_calls = event.get("tool_calls")
            if isinstance(raw_calls, list):
                for call in raw_calls:
                    if not isinstance(call, Mapping):
                        continue
                    name = str(call.get("name") or "tool")
                    args = call.get("args")
                    if name == "call_mcp_tool" and isinstance(args, Mapping):
                        srv = args.get("ServerName")
                        tool = args.get("ToolName")
                        if isinstance(srv, str) and isinstance(tool, str):
                            name = f"{srv}/{tool}"
                            args = args.get("Arguments")
                    is_read = name in _FILE_READ_TOOLS
                    pending_calls.append((name, _format_arguments(args), is_read))
        elif etype in {"GENERIC", "MCP_TOOL"}:
            name, args_str, is_read = (
                pending_calls.pop(0) if pending_calls else (str(event.get("tool_name") or etype.lower()), "", False)
            )
            payload = event.get("content")
            if payload is None:
                payload = event.get("output") if event.get("output") is not None else event.get("result")
            ans = _extract_content_text(payload)
            lookups.append(
                _LookupRecord(
                    kind="command" if name in {"run_command", "shell", "exec_command"} else "tool call",
                    name=name,
                    arguments=args_str,
                    answer=ans,
                    is_file_read=is_read,
                )
            )

    for name, args_str, is_read in pending_calls:
        lookups.append(
            _LookupRecord(
                kind="command" if name in {"run_command", "shell", "exec_command"} else "tool call",
                name=name,
                arguments=args_str,
                answer="(no output recorded)",
                is_file_read=is_read,
            )
        )
    return lookups, thoughts, answers, has_hidden_thoughts


def _collect_english_words(
    report: CountReport,
    meta: Mapping[str, Any],
    lookups: Sequence[_LookupRecord],
    thoughts: Sequence[_ThoughtRecord],
    answers: Sequence[str],
) -> tuple[_EnglishWordRow, ...]:
    """Collect EVERY English word across the session with explicit category and place."""
    counts: Counter[tuple[str, str, str]] = Counter()

    def _add(text: str, category: str, place: str) -> None:
        for word in EN_WORD_RE.findall(text):
            counts[(word, category, place)] += 1

    staged_files = meta.get("files_staged")
    if isinstance(staged_files, list):
        for rel in staged_files:
            if isinstance(rel, str):
                _add(rel, "file name", f"staged file ({rel})")

    for idx, row in enumerate(report.rows, start=1):
        if not row.visible:
            continue
        text = row.full_text if row.full_text else row.preview
        if not row.is_tool:
            _add(text, "received text", f"#{idx} {row.block} ({row.origin})")
        elif row.block in {"sent as tool description", "tool description"}:
            _add(row.origin, "tool name", f"tool description ({row.origin})")
            body = text.removeprefix(row.origin)
            _add(body, "tool description", f"tool description ({row.origin})")
        elif row.block == "file read":
            _add(text, "file read", f"#{idx} file read ({row.origin})")
        else:
            _add(text, "tool answer", f"#{idx} tool answer ({row.origin})")

    for idx, lk in enumerate(lookups, start=1):
        _add(lk.name, "tool name", f"lookup #{idx} ({lk.name})")
        cmd_text = _extract_command_text(lk.name, lk.arguments)
        if cmd_text is not None:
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

    category_order = {
        "received text": 0,
        "file name": 1,
        "command": 2,
        "tool name": 3,
        "tool call args": 4,
        "file read": 5,
        "tool answer": 6,
        "tool description": 7,
        "thought": 8,
        "answer": 9,
    }
    ordered = sorted(
        counts.items(),
        key=lambda item: (category_order.get(item[0][1], 99), item[0][2], item[0][0].lower(), item[0][0]),
    )
    return tuple(
        _EnglishWordRow(word=word, category=cat, place=place, count=cnt)
        for (word, cat, place), cnt in ordered
    )


def build_session_proof(out_dir: Path) -> SessionProofData:
    """Assemble full session timeline, thoughts, lookups, answer, and every English word."""
    report = count_session(out_dir)
    meta: dict[str, Any] = {}
    meta_path = out_dir / _META_FILE
    if meta_path.is_file():
        loaded = json_depth.loads(meta_path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
        if isinstance(loaded, Mapping):
            meta = dict(loaded)

    if report.cli == "codex":
        lookups, thoughts, answers, has_hidden = _collect_codex_details(report.session_path)
    else:
        lookups, thoughts, answers, has_hidden = _collect_agy_details(report.session_path)

    if not answers:
        resp_file = out_dir / str(meta.get("response_file") or "response.txt")
        if resp_file.is_file():
            txt = resp_file.read_text(encoding="utf-8").strip()
            if txt:
                answers = [txt]

    hidden_thought_note: str | None = None
    if has_hidden:
        hidden_thought_note = (
            "The session record includes encrypted/unlogged reasoning tokens. "
            "Internal model thoughts that the CLI hides cannot be shown here."
        )
    elif not thoughts:
        hidden_thought_note = "The session record contains no visible internal reasoning text."

    english_words = _collect_english_words(report, meta, lookups, thoughts, answers)
    return SessionProofData(
        report=report,
        meta=meta,
        lookups=tuple(lookups),
        thoughts=tuple(thoughts),
        answers=tuple(answers),
        english_words=english_words,
        hidden_thought_note=hidden_thought_note,
    )


def render_session_page(out_dir: Path) -> str:
    """Render one standalone, phone-readable HTML proof page for ``out_dir``."""
    data = build_session_proof(out_dir)
    report = data.report
    meta = data.meta
    esc = html.escape

    received_non_tool = [r for r in report.rows if not r.is_tool]
    tool_desc_rows = [r for r in report.rows if r.is_tool and r.block in {"sent as tool description", "tool description"}]
    hidden_blocks = [r.block for r in report.rows if not r.visible]
    non_tool_uk = sum(r.uk_words or 0 for r in received_non_tool if r.visible)
    non_tool_en = sum(r.en_words or 0 for r in received_non_tool if r.visible)
    tool_uk = sum(r.uk_words or 0 for r in report.rows if r.is_tool and r.visible)
    tool_en = sum(r.en_words or 0 for r in report.rows if r.is_tool and r.visible)
    received_leaks = [w for w in data.english_words if w.category == "received text"]

    staged_files = meta.get("files_staged") if isinstance(meta.get("files_staged"), list) else []
    role_label = str(meta.get("role") or report.cli)
    model_label = str(meta.get("model") or "unknown")
    effort_label = str(meta.get("effort") or "default")

    cannot_see_items = [
        "Anything built into the model weights or provider-side hidden safety/system prompts by the model maker.",
        data.hidden_thought_note or "Internal reasoning that the provider encrypts or omits from the local record.",
    ]
    if hidden_blocks:
        cannot_see_items.append(
            f"Blocks omitted by the {report.cli} CLI session record (never counted as zero): {', '.join(hidden_blocks)}."
        )
    if report.tool_descriptions_source:
        cannot_see_items.append(f"How tool descriptions are known: {report.tool_descriptions_source}")
    else:
        cannot_see_items.append(
            "Tool descriptions were not queried separately for this folder; any tool schema not logged by the CLI is marked 'not visible'."
        )

    cat_totals: Counter[str] = Counter()
    for entry in data.english_words:
        cat_totals[entry.category] += entry.count

    parts: list[str] = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>Clean-Start Proof ({esc(role_label)} / {esc(model_label)})</title>",
        "<style>",
        ":root{--bg:#f7f8fa;--card:#fff;--ink:#141923;--muted:#526071;--line:#dce2ea;--ok:#146c43;--okbg:#e8f6ee;--bad:#a61e22;--badbg:#fdecec;--warn:#7a4f01;--warnbg:#fff6df;--tag:#eef2f7}",
        "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}",
        "main{max-width:1280px;margin:0 auto;padding:16px}",
        "h1{font-size:1.35rem;margin:0 0 8px}h2{font-size:1.1rem;margin:0 0 10px}h3{font-size:.98rem;margin:12px 0 6px}",
        ".banner{background:var(--warnbg);border:1px solid #ecd38c;border-radius:10px;padding:14px 16px;margin-bottom:14px;color:var(--warn)}",
        ".banner ul{margin:6px 0 0;padding-left:20px}",
        ".verdict{border-radius:10px;padding:12px 16px;margin-bottom:14px;font-weight:600}",
        ".verdict.ok{background:var(--okbg);color:var(--ok);border:1px solid #b8e2cb}",
        ".verdict.bad{background:var(--badbg);color:var(--bad);border:1px solid #f2b8b8}",
        ".meta{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}",
        ".pill{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:4px 10px;font-size:.86rem;color:var(--muted)}",
        ".grid{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1.15fr);gap:16px;align-items:start}",
        "@media(max-width:860px){.grid{grid-template-columns:1fr}}",
        ".card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px}",
        ".block{border-top:1px solid var(--line);padding:10px 0}.block:first-of-type{border-top:0;padding-top:0}",
        ".block-head{display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:.86rem;color:var(--muted);margin-bottom:6px}",
        ".badge{display:inline-block;padding:2px 8px;border-radius:6px;background:var(--tag);color:var(--ink);font-size:.78rem;font-weight:600}",
        ".badge.leak{background:var(--badbg);color:var(--bad)}.badge.file{background:#e7f1ff;color:#144a96}.badge.cmd{background:#f3e8ff;color:#5b21b6}.badge.tool{background:#e6f7f5;color:#0f5c54}",
        "pre{margin:6px 0 0;padding:10px;background:#f3f5f8;border-radius:8px;white-space:pre-wrap;overflow-wrap:anywhere;font:13.5px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace}",
        "details summary{cursor:pointer;font-weight:600;padding:4px 0}",
        "table{width:100%;border-collapse:collapse;font-size:.86rem}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}",
        "th{color:var(--muted);font-weight:600}",
        "</style></head><body><main>",
        f"<h1>Clean-Start Session Proof — {esc(role_label)} ({esc(model_label)})</h1>",
        '<section class="banner"><strong>What this page cannot see (read first)</strong><ul>',
        *(f"<li>{esc(item)}</li>" for item in cannot_see_items),
        "</ul></section>",
    ]

    if non_tool_en == 0 and not hidden_blocks:
        verdict_cls, verdict_txt = "ok", "Zero English words in everything the agent received outside tools."
    elif non_tool_en == 0:
        verdict_cls, verdict_txt = (
            "ok",
            f"Zero visible English words outside tools ({len(hidden_blocks)} CLI block(s) marked not visible above).",
        )
    else:
        verdict_cls, verdict_txt = (
            "bad",
            f"Found {non_tool_en} English word(s) in non-tool text received by the agent ({len(received_leaks)} distinct place(s)).",
        )
    parts.append(f'<div class="verdict {verdict_cls}">{esc(verdict_txt)}</div>')

    pills = [
        f"CLI: {report.cli}",
        f"Model: {model_label}",
        f"Effort: {effort_label}",
        f"Received non-tool: {non_tool_uk} UK / {non_tool_en} EN",
        f"Tool text: {tool_uk} UK / {tool_en} EN",
    ]
    if report.input_tokens is not None:
        pills.append(f"Turn-1 input tokens: {report.input_tokens}")
    if staged_files:
        pills.append(f"Staged files: {len(staged_files)}")
    parts.append('<div class="meta">' + "".join(f'<span class="pill">{esc(p)}</span>' for p in pills) + "</div>")

    parts.append('<div class="grid"><div class="col-session">')

    # Section 1: What the agent received
    parts.append('<section class="card"><h2>1. What the agent received</h2>')
    if staged_files:
        parts.append(
            '<div class="block"><div class="block-head"><span class="badge file">file name</span>'
            f"<span>Files staged read-only in working folder ({len(staged_files)})</span></div>"
            f"<pre>{esc(chr(10).join(str(f) for f in staged_files))}</pre></div>"
        )
    for row in received_non_tool:
        uk_s = str(row.uk_words) if row.visible and row.uk_words is not None else NOT_VISIBLE
        en_s = str(row.en_words) if row.visible and row.en_words is not None else NOT_VISIBLE
        badge_cls = "badge leak" if (row.visible and (row.en_words or 0) > 0) else "badge"
        body = row.full_text if row.visible else row.preview
        parts.append(
            f'<div class="block"><div class="block-head"><span class="{badge_cls}">{esc(row.block)}</span>'
            f"<span>from {esc(row.origin)}</span><span>UK: {esc(uk_s)} · EN: {esc(en_s)}</span></div>"
            f"<pre>{esc(body)}</pre></div>"
        )
    if tool_desc_rows:
        td_uk = sum(r.uk_words or 0 for r in tool_desc_rows)
        td_en = sum(r.en_words or 0 for r in tool_desc_rows)
        parts.append(
            f'<div class="block"><details><summary>Sent as tool description ({len(tool_desc_rows)} tools · {td_uk} UK / {td_en} EN words)</summary>'
        )
        if report.tool_descriptions_source:
            parts.append(f"<p style=\"font-size:.86rem;color:var(--muted)\">{esc(report.tool_descriptions_source)}</p>")
        for row in tool_desc_rows:
            parts.append(
                f'<div class="block"><div class="block-head"><span class="badge tool">tool name</span>'
                f"<strong>{esc(row.origin)}</strong><span>UK: {row.uk_words} · EN: {row.en_words}</span></div>"
                f"<pre>{esc(row.full_text)}</pre></div>"
            )
        parts.append("</details></div>")
    parts.append("</section>")

    # Section 2: What it looked up
    parts.append('<section class="card"><h2>2. What it looked up (tools &amp; file reads)</h2>')
    if not data.lookups:
        parts.append('<p style="color:var(--muted)">No tool calls or file reads were recorded in this session.</p>')
    for idx, lk in enumerate(data.lookups, start=1):
        kind_cls = "badge cmd" if lk.kind == "command" else "badge tool"
        read_tag = ' <span class="badge file">file read</span>' if lk.is_file_read else ""
        parts.append(
            f'<div class="block"><div class="block-head"><span class="{kind_cls}">{esc(lk.kind)}</span>'
            f"{read_tag}<strong>#{idx} {esc(lk.name)}</strong></div>"
        )
        if lk.arguments:
            parts.append(f"<h3>Request / command</h3><pre>{esc(lk.arguments)}</pre>")
        parts.append(f"<h3>Answer received</h3><pre>{esc(lk.answer)}</pre></div>")
    parts.append("</section>")

    # Section 3: What it wrote to itself
    parts.append('<section class="card"><h2>3. What it wrote to itself (as far as the record shows)</h2>')
    if not data.thoughts:
        parts.append(f'<p style="color:var(--muted)">{esc(data.hidden_thought_note or "No reasoning recorded.")}</p>')
    for idx, tr in enumerate(data.thoughts, start=1):
        parts.append(f'<div class="block"><div class="block-head"><span class="badge">thought #{idx}</span></div>')
        if tr.visible_text:
            parts.append(f"<pre>{esc(tr.visible_text)}</pre>")
        if tr.hidden_note:
            parts.append(f'<p style="color:var(--warn);font-size:.88rem">{esc(tr.hidden_note)}</p>')
        parts.append("</div>")
    parts.append("</section>")

    # Section 4: Its answer
    parts.append('<section class="card"><h2>4. Its answer</h2>')
    if not data.answers:
        parts.append('<p style="color:var(--muted)">No final answer recorded.</p>')
    for ans in data.answers:
        parts.append(f'<div class="block"><pre>{esc(ans)}</pre></div>')
    parts.append("</section></div>")  # end left column

    # Right column: EVERY English word with where it came from
    parts.append('<aside class="col-words"><section class="card">')
    parts.append(f"<h2>Every English word ({sum(w.count for w in data.english_words)} total)</h2>")
    parts.append(
        '<p style="font-size:.86rem;color:var(--muted);margin-top:0">'
        "File names, commands, and tool names are marked with their category and never omitted."
        "</p>"
    )
    if cat_totals:
        parts.append(
            '<div class="meta">'
            + "".join(f'<span class="pill">{esc(cat)}: {cnt}</span>' for cat, cnt in cat_totals.items())
            + "</div>"
        )
    if not data.english_words:
        parts.append('<p style="color:var(--ok);font-weight:600">No English words anywhere in the visible record.</p>')
    else:
        parts.append(
            "<table><thead><tr><th>Word</th><th>Kind</th><th>×</th><th>Where it came from</th></tr></thead><tbody>"
        )
        badge_map = {
            "received text": "badge leak",
            "file name": "badge file",
            "command": "badge cmd",
            "tool name": "badge tool",
        }
        for entry in data.english_words:
            bcls = badge_map.get(entry.category, "badge")
            parts.append(
                f"<tr><td><code>{esc(entry.word)}</code></td>"
                f'<td><span class="{bcls}">{esc(entry.category)}</span></td>'
                f"<td>{entry.count}</td>"
                f"<td>{esc(entry.place)}</td></tr>"
            )
        parts.append("</tbody></table>")
    parts.append("</section></aside></div></main></body></html>\n")
    return "\n".join(parts)


def write_session_page(out_dir: Path, html_path: Path | None = None) -> Path:
    """Render and write the single-file HTML session proof page; return its path."""
    target = html_path.resolve() if html_path is not None else (out_dir.resolve() / _PAGE_FILE)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_session_page(out_dir), encoding="utf-8")
    return target


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.clean_start",
        description="Run a clean-start agent, count received words by language, or build a proof page.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Start a clean writer or reviewer in an empty read-only directory.")
    run_p.add_argument("--role", required=True, choices=("writer", "reviewer"))
    run_p.add_argument("--set", dest="set_dir", required=True, type=Path, help="Folder with instructions.md and prompt.md")
    run_p.add_argument("--out", dest="out_dir", required=True, type=Path, help="Output folder for session record and logs")
    run_p.add_argument("--message", dest="message_file", type=Path, default=None, help="File replacing prompt.md")
    run_p.add_argument("--language", choices=("uk", "en"), default=None, help="Declared language (uk runs a pre-flight zero-English gate)")
    run_p.add_argument("--allow-rest", dest="allow_rest_file", type=Path, default=None, help="File of verbatim English blocks allowed if unremovable")
    run_p.add_argument("--files", dest="files_dir", type=Path, default=None, help="Folder of files copied read-only into the agent working folder")
    run_p.add_argument("--tools", dest="tools_file", type=Path, default=None, help="Tools spec file served via lu_machinery.ops.sources_layer")
    run_p.add_argument("--timeout", type=float, default=_DEFAULT_RUN_TIMEOUT_S, help="Subprocess timeout in seconds (default: 3000)")

    count_p = sub.add_parser("count", help="Print language word-count table for a clean-start run directory.")
    count_p.add_argument("--out", dest="out_dir", required=True, type=Path, help="Output folder from a run")
    count_p.add_argument("--language", choices=("uk", "en"), default=None, help="Declared prompt language")
    count_p.add_argument("--allow-rest", dest="allow_rest_file", type=Path, default=None, help="File of verbatim English blocks allowed if unremovable")

    page_p = sub.add_parser("page", help="Build a standalone mobile-readable HTML proof page for a run.")
    page_p.add_argument("--out", dest="out_dir", required=True, type=Path, help="Output folder from a run")
    page_p.add_argument("--html", dest="html_path", type=Path, default=None, help="Optional HTML file path (default: <out>/session_proof.html)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "run":
        try:
            meta_path = run_clean_start(
                role=args.role,
                set_dir=args.set_dir,
                out_dir=args.out_dir,
                message_file=args.message_file,
                language=args.language,
                allow_rest_file=args.allow_rest_file,
                files_dir=args.files_dir,
                tools_file=args.tools_file,
                timeout=args.timeout,
            )
        except Exception as exc:
            print(f"clean_start run failed: {exc}", file=sys.stderr)
            return 1
        print(meta_path)
        return 0

    if args.command == "page":
        try:
            page_path = write_session_page(args.out_dir, args.html_path)
        except Exception as exc:
            print(f"clean_start page failed: {exc}", file=sys.stderr)
            return 2
        print(page_path)
        return 0

    try:
        report = count_session(args.out_dir)
        allow_rest = load_allow_rest(args.allow_rest_file)
    except Exception as exc:
        print(f"clean_start count failed: {exc}", file=sys.stderr)
        return 2
    print(format_table(report))
    if args.language == "uk":
        violations = find_english_violations(report, allow_rest=allow_rest)
        if violations:
            print(format_violations(violations), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

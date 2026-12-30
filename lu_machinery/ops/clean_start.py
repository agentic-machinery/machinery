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
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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

UK_WORD_RE = re.compile(r"[А-Яа-яіїєґІЇЄҐ][А-Яа-яіїєґІЇЄҐ'’ʼ\u0301-]*")
EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']+|(?<![A-Za-z0-9_])[AIa](?![A-Za-z0-9_])")

ENGLISH_BLOCK_WORD_LIMIT = 0  # not-a-parameter: zero-English policy for Ukrainian runs
PREVIEW_CHARS = 80  # not-a-parameter: AC-03 display column width
NOT_VISIBLE = "not visible"
_PREFLIGHT_UK_SENTENCE = "Привітайся одним реченням."

_META_FILE = "clean_start_meta.json"
_AGY_TOKEN_NAME = "antigravity-oauth-token"
_AGY_CLEAN_AGENT_NAME = "clean"
_SUBPROCESS_TIMEOUT_S = 180  # not-a-parameter: clean-start CLI call safety bound
_PREFLIGHT_TIMEOUT_S = 180  # not-a-parameter: short canary pre-flight bound
_PROBE_TIMEOUT_S = 60  # not-a-parameter: local MCP list pre-check bound
_AGY_PRINT_TIMEOUT = "150s"  # not-a-parameter: clean-start AGY print bound
_JSON_MAX_DEPTH = 512  # not-a-parameter: bounded JSON parser depth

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
                rows.append(
                    CountRow(
                        block="tool answer",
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
            rows.append(
                CountRow(
                    block="tool answer",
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


def count_session(out_dir: Path) -> CountReport:
    """Detect and parse the session record inside ``out_dir``."""
    cli, session_path = _detect_session_record(out_dir)
    if cli == "codex":
        return parse_codex_rollout(session_path)
    return parse_agy_transcript(session_path)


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


def _render_clean_codex_config(
    *,
    instructions_file: Path,
    python_bin: Path,
    sources_server: Path,
    tools: Sequence[str],
) -> str:
    """Render minimal Codex ``config.toml`` with custom instructions, no bundled skills, and only ``sources``."""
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
        "[mcp_servers.sources]",
        f"command = {json.dumps(str(python_bin))}",
        "args = [" + ", ".join(json.dumps(arg) for arg in sources_server_args(sources_server)) + "]",
        "required = true",
        f"enabled_tools = {json.dumps(list(tools))}",
        'default_tools_approval_mode = "prompt"',
        "",
        "[mcp_servers.sources.env]",
        'PATH = "/usr/bin:/bin"',
        'LC_ALL = "C.UTF-8"',
    ]
    for name in tools:
        lines.extend(["", f"[mcp_servers.sources.tools.{name}]", 'approval_mode = "approve"'])
    return "\n".join(lines) + "\n"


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


def _verify_codex_sources_only(codex_bin: str, work_dir: Path, env: Mapping[str, str]) -> None:
    """Fail closed unless ``codex mcp list --json`` reports exactly ``['sources']``."""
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
    if names != ["sources"]:
        raise RuntimeError(f"expected only ['sources'] MCP server, got {names!r}")


def _verify_agy_sources_only(agy_bin: str, work_dir: Path, env: Mapping[str, str]) -> None:
    """Fail closed unless ``agy mcp list`` reports only the enabled stdio ``sources`` server."""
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
    if len(lines) != 2 or not lines[0].startswith("NAME") or not lines[1].startswith("sources "):
        raise RuntimeError("expected agy mcp list to report exclusively the sources server")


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
) -> Path:
    """Run the clean-start Codex writer and return the path to ``clean_start_meta.json``."""
    instructions_path, _, prompt_text = _load_set_inputs(set_dir, message_file)
    model, effort = _role_model_and_effort("writer")
    assert effort is not None
    codex_bin = shutil.which("codex")
    if not codex_bin:
        raise RuntimeError("codex binary not found on PATH")
    real_auth = _real_codex_auth_path()
    python_bin, sources_server = _sources_launch()
    read_only_tools = sources_tool_sets(sources_server)[0]

    out = _prepare_out_dir(out_dir)
    work_dir = out / "work"
    codex_home = out / "codex-home"
    fake_home = out / "home"
    work_dir.mkdir(mode=0o700)
    codex_home.mkdir(mode=0o700)
    fake_home.mkdir(mode=0o700)

    # Copy instructions into out/ so the config references a stable self-contained path.
    staged_instructions = out / "instructions.md"
    staged_instructions.write_text(instructions_path.read_text(encoding="utf-8"), encoding="utf-8")

    (codex_home / "config.toml").write_text(
        _render_clean_codex_config(
            instructions_file=staged_instructions,
            python_bin=python_bin,
            sources_server=sources_server,
            tools=read_only_tools,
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
        *[arg for feature in _CODEX_DISABLE_FEATURES for arg in ("--disable", feature)],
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
        _verify_codex_sources_only(codex_bin, work_dir, env)
        proc = subprocess.run(
            cmd,
            input=prompt_text,
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_S,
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
) -> Path:
    """Run the clean-start AGY reviewer and return the path to ``clean_start_meta.json``."""
    _, instructions_text, prompt_text = _load_set_inputs(set_dir, message_file)
    model, _ = _role_model_and_effort("reviewer")
    agy_bin = shutil.which("agy")
    if not agy_bin:
        raise RuntimeError("agy binary not found on PATH")
    real_token = _active_agy_token_path()
    python_bin, sources_server = _sources_launch()
    readers, writers = sources_tool_sets(sources_server)

    out = _prepare_out_dir(out_dir)
    work_dir = out / "work"
    agy_home = out / "agy-home"
    cfg_dir = agy_home / ".gemini" / "config"
    agents_dir = cfg_dir / "agents"
    app_data = agy_home / ".gemini" / "antigravity-cli"
    work_dir.mkdir(mode=0o700)
    agents_dir.mkdir(parents=True, mode=0o700)
    app_data.mkdir(parents=True, mode=0o700)

    mcp_cfg = isolated_sources_mcp_config(python_bin, sources_server)
    (cfg_dir / "mcp_config.json").write_text(json.dumps(mcp_cfg, indent=2) + "\n", encoding="utf-8")

    settings = {
        "permissions": {
            "allow": [f"mcp(sources/{name})" for name in readers],
            "deny": ["command(*)", "write_file(*)", *(f"mcp(sources/{name})" for name in writers)],
        }
    }
    (app_data / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

    agent_md = (
        "---\n"
        f"name: {_AGY_CLEAN_AGENT_NAME}\n"
        "description: Clean start reviewer\n"
        "mainAgent: true\n"
        "tools: []\n"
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
        _AGY_PRINT_TIMEOUT,
        "--log-file",
        str(log_file),
    ]

    token_link = app_data / _AGY_TOKEN_NAME
    os.symlink(real_token, token_link)
    try:
        _verify_agy_sources_only(agy_bin, work_dir, env)
        proc = subprocess.run(
            cmd,
            input=stdin_payload,
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_S,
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
) -> Path:
    """Run ``role`` with optional Ukrainian zero-English pre-flight check before the real work."""
    allow_rest = load_allow_rest(allow_rest_file)
    runner = run_writer if role == "writer" else run_reviewer

    if language == "uk":
        out = _prepare_out_dir(out_dir)
        preflight_dir = out / "preflight"
        canary_file = out / "_preflight_message.txt"
        canary_file.write_text(_PREFLIGHT_UK_SENTENCE + "\n", encoding="utf-8")
        try:
            runner(set_dir=set_dir, out_dir=preflight_dir, message_file=canary_file)
        finally:
            canary_file.unlink(missing_ok=True)
        preflight_report = count_session(preflight_dir)
        violations = find_english_violations(preflight_report, allow_rest=allow_rest)
        if violations:
            raise EnglishLeakError(format_violations(violations))

    return runner(set_dir=set_dir, out_dir=out_dir, message_file=message_file)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.clean_start",
        description="Run a clean-start agent and count received words by language.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Start a clean writer or reviewer in an empty read-only directory.")
    run_p.add_argument("--role", required=True, choices=("writer", "reviewer"))
    run_p.add_argument("--set", dest="set_dir", required=True, type=Path, help="Folder with instructions.md and prompt.md")
    run_p.add_argument("--out", dest="out_dir", required=True, type=Path, help="Output folder for session record and logs")
    run_p.add_argument("--message", dest="message_file", type=Path, default=None, help="File replacing prompt.md")
    run_p.add_argument("--language", choices=("uk", "en"), default=None, help="Declared language (uk runs a pre-flight zero-English gate)")
    run_p.add_argument("--allow-rest", dest="allow_rest_file", type=Path, default=None, help="File of verbatim English blocks allowed if unremovable")

    count_p = sub.add_parser("count", help="Print language word-count table for a clean-start run directory.")
    count_p.add_argument("--out", dest="out_dir", required=True, type=Path, help="Output folder from a run")
    count_p.add_argument("--language", choices=("uk", "en"), default=None, help="Declared prompt language")
    count_p.add_argument("--allow-rest", dest="allow_rest_file", type=Path, default=None, help="File of verbatim English blocks allowed if unremovable")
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
            )
        except Exception as exc:
            print(f"clean_start run failed: {exc}", file=sys.stderr)
            return 1
        print(meta_path)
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

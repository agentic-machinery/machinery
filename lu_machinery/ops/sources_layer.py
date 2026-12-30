"""Ukrainian stdio MCP layer over the existing ``sources`` dictionary server.

Presents only the tools declared in a specialist-authored ``--tools FILE`` JSON
table, with Ukrainian descriptions, Ukrainian parameter descriptions, and
table-driven Ukrainian label replacement in answers. Dictionary texts,
quotations, source addresses, and numbers are never modified, and the layer
never translates on its own.

Empirical Cyrillic support check (AC-02, 2026-12-30)
----------------------------------------------------
- Codex (``codex-cli 0.180.0``): accepts Cyrillic in both tool names and
  parameter names.
- Gemini via AGY (``agy 1.6.6``, ``gemini-4-carbon-low``): rejects Cyrillic in
  tool/server names because ``mcp_<server>_<tool>`` must match
  ``^[a-zA-Z0-9_-]{1,64}$``; accepts Cyrillic in parameter names.

Accordingly, tool names and the wire server name are converted from Ukrainian
to Latin letters programmatically using the official Ukrainian transliteration
of 2010 (KMU Resolution No. 55 of 27.01.2010), while parameter names keep their
Ukrainian Cyrillic names from the table.

``--tools FILE`` JSON format
----------------------------
Top-level JSON object:

- ``server`` (str, required): Name of this MCP server (Ukrainian or ASCII).
  Converted to a wire-safe Latin name via KMU-2010 when it contains Cyrillic so
  ``mcp_<server>_<tool>`` satisfies Gemini's identifier pattern.
- ``labels`` (dict[str, str], optional): Shared ``old_label -> uk_label`` pairs
  applied across all tools; per-tool ``labels`` override shared entries.
- ``tools`` (list[dict], required, non-empty): Tools exposed by the layer:
  - ``old_name`` (str, required): Exact tool name on the underlying ``sources``
    server. Must be unique.
  - ``new_name`` (str, required): Ukrainian tool name. Exposed on the wire as
    its KMU-2010 transliteration; must be unique and fit Gemini's 64-character
    ``mcp_<server>_<tool>`` limit.
  - ``description`` (str, required): Ukrainian tool description.
  - ``parameters`` (dict[str, dict], required): Maps each exposed upstream
    parameter name to ``{"new_name": "<Ukrainian name>", "description":
    "<Ukrainian description>"}`` (``new_name`` defaults to the upstream name
    when omitted). Parameters omitted here are not exposed.
  - ``labels`` (dict[str, str], optional): Per-tool ``old_label -> uk_label``
    pairs for field names, headings, ВЕСУМ grammar tags, and status messages.
- ``_comment`` (str, optional): Ignored comment/marker.

Short example (TEST ONLY — not specialist vocabulary)::

    {
      "_comment": "TEST EXAMPLE — not for production use",
      "server": "словник",
      "labels": {
        "No results found.": "Нічого не знайдено."
      },
      "tools": [
        {
          "old_name": "verify_word",
          "new_name": "перевірити_слово",
          "description": "Тестовий опис перевірки слова.",
          "parameters": {
            "word": {
              "new_name": "слово",
              "description": "Тестовий опис слова."
            }
          },
          "labels": {
            "lemma": "лема",
            "pos": "частина_мови",
            "tags": "позначки",
            "adj": "прикм",
            "m": "чол",
            "v_naz": "наз",
            "compb": "звич"
          }
        }
      ]
    }

CLI usage
---------
Run the stdio MCP server in front of the existing ``sources`` server::

    python -m lu_machinery.ops.sources_layer --tools FILE [--record RECORD.jsonl]

Run the 10-question residual-Latin audit so a specialist can complete the table::

    python -m lu_machinery.ops.sources_layer --tools FILE --audit-samples [--samples FILE]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TextIO

from lu_machinery.agent_runtime.review_mcp import (
    REVIEWER_SOURCES_ENV,
    review_server_checkout,
    sources_server_args,
    sources_server_launch,
)
from lu_machinery.common import json_depth

_JSON_MAX_DEPTH = 512  # not-a-parameter: bounded JSON parser depth
_WIRE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MAX_GEMINI_QUALIFIED_TOOL_LEN = 64  # not-a-parameter: Gemini ^[a-zA-Z0-9_-]{1,64}$ limit
_UPSTREAM_HTTP_TIMEOUT_S = 60.0  # not-a-parameter: local loopback MCP call safety bound
_UPSTREAM_CLOSE_TIMEOUT_S = 2.0  # not-a-parameter: child stdio server shutdown bound
_DEFAULT_PROTOCOL_VERSION = "2024-11-05"
_SERVER_VERSION = "1.0"
_RECORD_ENV = "LU_SOURCES_LAYER_RECORD"
_SAMPLE_TARGET_COUNT = 10  # not-a-parameter: AC-04 fixed sample-question audit count

# Official Ukrainian transliteration of 2010 (KMU Resolution No. 55 of 27.01.2010).
_UK_WORD_INTERNAL_CHARS = frozenset(
    "абвгґдеєжзиіїйклмнопрстуфхцчшщьюя"
    "АБВГҐДЕЄЖЗИІЇЙКЛМНОПРСТУФХЦЧШЩЬЮЯ"
    "'’ʼ"
)
_UK_WORD_START_MAP: dict[str, str] = {
    "є": "ye",
    "ї": "yi",
    "й": "y",
    "ю": "yu",
    "я": "ya",
}
_UK_NON_START_MAP: dict[str, str] = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "h",
    "ґ": "g",
    "д": "d",
    "е": "e",
    "є": "ie",
    "ж": "zh",
    "з": "z",
    "и": "y",
    "і": "i",
    "ї": "i",
    "й": "i",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "kh",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "shch",
    "ь": "",
    "ю": "iu",
    "я": "ia",
}
_APOSTROPHES = frozenset("'’ʼ")

# Whitelist of JSON fields whose values are labels/tags/statuses/messages rather than
# dictionary text, quotations, source addresses, or numbers. Any field outside these
# sets has its value preserved verbatim.
_TAG_COLON_FIELDS: frozenset[str] = frozenset({"tags"})
_TAG_SEMICOLON_FIELDS: frozenset[str] = frozenset({"tag_gloss"})
_TAG_LIST_FIELDS: frozenset[str] = frozenset({"required_tags", "grammatical_tags"})
_LABEL_EXACT_FIELDS: frozenset[str] = frozenset(
    {
        "pos",
        "status",
        "disposition",
        "state",
        "error_code",
        "reason",
        "ranking",
        "source_role",
        "explanation_language",
    }
)
_LABEL_EXACT_IF_STR_FIELDS: frozenset[str] = frozenset({"result"})
_LABEL_MESSAGE_FIELDS: frozenset[str] = frozenset({"message", "note", "warning", "hint"})
_PROSE_MIRROR_FIELDS: frozenset[str] = frozenset({"summary_prose"})
_TOOL_NAME_FIELDS: frozenset[str] = frozenset({"tool"})

# Markdown field headers (casefolded) whose value and subsequent plain lines are
# dictionary/source body text and must never be modified.
_PROSE_BODY_FIELDS: frozenset[str] = frozenset(
    {
        "text",
        "full_text",
        "definition",
        "etymology",
        "explanation",
        "russian explanation",
        "russian explanation (do not quote as meaning)",
        "quote",
        "quotation",
        "article",
        "passage",
        "content",
        "context",
        "example",
        "examples",
        "gloss",
        "meaning",
    }
)
# Metadata headers that precede a dictionary article body (either directly or after a blank line).
_PROSE_PRE_BODY_HEADERS: frozenset[str] = frozenset(
    {"record", "url", "source", "locator", "other matches", "section"}
)
_PROSE_IMMEDIATE_BODY_HEADERS: frozenset[str] = frozenset({"record"})
# Inline pipe-segment fields whose values are grammar tags or boolean/status labels.
_PROSE_INLINE_LABEL_FIELDS: frozenset[str] = frozenset(
    {"pos", "tags", "tag_gloss", "is_archaic", "status", "disposition", "has_archaic_forms"}
)

_HEADING_RE = re.compile(r"^(#{1,6}\s+)(.+)$")
_FIELD_LINE_RE = re.compile(r"^((?:-\s+)?)\*\*([^*]+)\*\*:(.*)$")
_BOLD_HEADING_RE = re.compile(r"^(\*\*)([^*]+)(\*\*)(.*)$")
_PIPE_SEP = "  |  "
_VESUM_BACKTICK_RE = re.compile(r"^`([a-z0-9_]+(?::[a-z0-9_]+)*)`$")
_PROTECTED_SPAN_RE = re.compile(
    r"https?://\S+"
    r"|`[^`\n]+`"
    r"|«[^»\n]+»"
    r"|\"[^\"\n]+\""
    r"|(?<![А-Яа-яіїєґІЇЄҐA-Za-z])'[^'\n]+'(?![А-Яа-яіїєґІЇЄҐA-Za-z])"
)
_HEX_DIGEST_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_PCT_ESCAPE_RE = re.compile(r"%[0-9a-fA-F]{2}")
_LATIN_WORD_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]+(?:[_'-][A-Za-z]+)*(?:[0-9]+)?(?![A-Za-z0-9])")

_SCHEMA_STRUCTURAL_KEYS: tuple[str, ...] = (
    "type",
    "default",
    "enum",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "uniqueItems",
    "pattern",
)

# Built-in 10 Ukrainian sample questions for AC-04 residual-Latin audit (no lesson text).
DEFAULT_AUDIT_SAMPLES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("verify_word", {"word": "синій"}),
    ("verify_word", {"word": "абвгґ"}),
    ("verify_lemma", {"lemma": "хата"}),
    ("verify_stress", {"word": "замок"}),
    ("check_modern_form", {"word": "хата"}),
    ("query_ulif", {"word": "хата"}),
    ("query_ulif_records", {"words": ["хата"]}),
    ("query_sum20", {"word": "хата"}),
    ("query_pravopys", {"topic": "апостроф"}),
    ("search_style_guide", {"query": "приймати", "limit": 1}),  # not-a-parameter: single-hit AC-04 audit sample
)
_FALLBACK_SAMPLE_WORDS: tuple[str, ...] = (
    "хата",
    "вода",
    "книжка",
    "земля",
    "сонце",
    "дорога",
    "мова",
    "слово",
    "вітер",
    "абвгґ",
)


def _apply_case(latin: str, *, upper: bool, all_caps_next: bool) -> str:
    if not upper or not latin:
        return latin
    if all_caps_next:
        return latin.upper()
    return latin[0].upper() + latin[1:]


def transliterate_uk_2010(text: str) -> str:
    """Transliterate Ukrainian Cyrillic to Latin per KMU Resolution No. 55 (2010).

    ASCII letters, digits, underscores, and hyphens pass through unchanged.
    """
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        lower = ch.lower()
        if ch in _APOSTROPHES:
            # Drop apostrophe only when adjacent to Cyrillic (part of Ukrainian spelling).
            prev_cyr = i > 0 and text[i - 1].lower() in _UK_NON_START_MAP
            next_cyr = i + 1 < n and text[i + 1].lower() in _UK_NON_START_MAP
            if prev_cyr or next_cyr:
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        if lower not in _UK_NON_START_MAP:
            out.append(ch)
            i += 1
            continue

        # Special rule: зг -> zgh (KMU 2010).
        if lower == "з" and i + 1 < n and text[i + 1].lower() == "г":
            upper_first = ch.isupper()
            upper_second = text[i + 1].isupper()
            if upper_first and upper_second:
                out.append("ZGH")
            elif upper_first:
                out.append("Zgh")
            else:
                out.append("zgh")
            i += 2
            continue

        at_word_start = i == 0 or text[i - 1] not in _UK_WORD_INTERNAL_CHARS
        mapped = _UK_WORD_START_MAP[lower] if (at_word_start and lower in _UK_WORD_START_MAP) else _UK_NON_START_MAP[lower]
        upper = ch.isupper()
        next_upper = i + 1 < n and text[i + 1].isalpha() and text[i + 1].isupper()
        prev_upper = i > 0 and text[i - 1].isalpha() and text[i - 1].isupper()
        out.append(_apply_case(mapped, upper=upper, all_caps_next=upper and (next_upper or prev_upper)))
        i += 1
    return "".join(out)


def wire_name(name: str) -> str:
    """Convert a Ukrainian or ASCII identifier to a wire-safe MCP tool/server name."""
    raw = name.strip()
    if not raw:
        raise ValueError("tool or server name must be non-empty")
    translit = transliterate_uk_2010(raw)
    normalized = re.sub(r"\s+", "_", translit)
    if not _WIRE_NAME_RE.fullmatch(normalized):
        raise ValueError(
            f"name {name!r} transliterates to {normalized!r}, which violates ^[A-Za-z0-9_-]+$"
        )
    return normalized


_NAME_MODES: frozenset[str] = frozenset({"cyrillic", "latin"})


@dataclass(frozen=True)
class ParameterSpec:
    """Mapping for one exposed tool parameter."""

    old_name: str
    new_name: str
    description: str
    values: Mapping[str, str] = field(default_factory=dict)
    old_to_new_values: Mapping[str, str] = field(init=False)

    def __post_init__(self) -> None:
        reverse: dict[str, str] = {}
        for uk_val, old_val in self.values.items():
            reverse.setdefault(old_val, uk_val)
        object.__setattr__(self, "old_to_new_values", reverse)

    def translate_inbound(self, value: Any) -> Any:
        """Map Ukrainian parameter values to upstream values; unmapped values pass unchanged."""
        if not self.values:
            return value
        if isinstance(value, str):
            return self.values.get(value, value)
        if isinstance(value, list):
            return [self.values.get(item, item) if isinstance(item, str) else item for item in value]
        return value

    def translate_outbound(self, value: Any) -> Any:
        """Map upstream parameter values back to Ukrainian when echoed in responses."""
        if not self.old_to_new_values:
            return value
        if isinstance(value, str):
            return self.old_to_new_values.get(value, value)
        if isinstance(value, list):
            return [self.old_to_new_values.get(item, item) if isinstance(item, str) else item for item in value]
        return value


@dataclass(frozen=True)
class ToolSpec:
    """Mapping for one exposed tool."""

    old_name: str
    display_name: str
    wire_name: str
    description: str
    parameters: tuple[ParameterSpec, ...]
    labels: Mapping[str, str]
    param_old_to_new: Mapping[str, str] = field(init=False)
    param_new_to_old: Mapping[str, str] = field(init=False)
    param_by_old: Mapping[str, ParameterSpec] = field(init=False)
    param_by_new: Mapping[str, ParameterSpec] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "param_old_to_new", {p.old_name: p.new_name for p in self.parameters})
        object.__setattr__(self, "param_new_to_old", {p.new_name: p.old_name for p in self.parameters})
        object.__setattr__(self, "param_by_old", {p.old_name: p for p in self.parameters})
        object.__setattr__(self, "param_by_new", {p.new_name: p for p in self.parameters})

    def exposed_name(self, names: str = "latin") -> str:
        """Return the tool name exposed on the wire for ``names`` (``cyrillic`` or ``latin``)."""
        if names == "cyrillic":
            return self.display_name
        if names == "latin":
            return self.wire_name
        raise ValueError(f"unsupported names mode: {names!r}")


@dataclass(frozen=True)
class ToolsTable:
    """Validated ``--tools FILE`` configuration."""

    server_display_name: str
    server_wire_name: str
    shared_labels: Mapping[str, str]
    tools: tuple[ToolSpec, ...]
    by_wire_name: Mapping[str, ToolSpec] = field(init=False)
    by_display_name: Mapping[str, ToolSpec] = field(init=False)
    by_old_name: Mapping[str, ToolSpec] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "by_wire_name", {t.wire_name: t for t in self.tools})
        object.__setattr__(self, "by_display_name", {t.display_name: t for t in self.tools})
        object.__setattr__(self, "by_old_name", {t.old_name: t for t in self.tools})

    def tool_by_exposed_name(self, name: str, names: str = "latin") -> ToolSpec | None:
        """Resolve an exposed tool name for ``names`` (``cyrillic`` or ``latin``)."""
        if names == "cyrillic":
            return self.by_display_name.get(name)
        if names == "latin":
            return self.by_wire_name.get(name)
        raise ValueError(f"unsupported names mode: {names!r}")


def _validate_labels(raw: object, context: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{context} must be a JSON object of old_label -> uk_label pairs")
    result: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k or not isinstance(v, str):
            raise ValueError(f"{context} entries must map non-empty string keys to string values")
        if k.strip().isdigit():
            raise ValueError(f"{context} must not map bare numbers ({k!r})")
        result[k] = v
    return result


def parse_tools_table(data: object) -> ToolsTable:
    """Validate and compile a parsed JSON object into a :class:`ToolsTable`."""
    if not isinstance(data, dict):
        raise ValueError("tools file must contain a JSON object")
    raw_server = data.get("server")
    if not isinstance(raw_server, str) or not raw_server.strip():
        raise ValueError("tools file must define a non-empty string 'server'")
    server_wire = wire_name(raw_server)
    shared_labels = _validate_labels(data.get("labels"), "top-level 'labels'")
    raw_tools = data.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools:
        raise ValueError("tools file must define a non-empty list 'tools'")

    seen_old: set[str] = set()
    seen_wire: set[str] = set()
    specs: list[ToolSpec] = []
    for idx, entry in enumerate(raw_tools):
        ctx = f"tools[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{ctx} must be an object")
        old_name = entry.get("old_name")
        new_name = entry.get("new_name")
        description = entry.get("description")
        if not isinstance(old_name, str) or not old_name.strip():
            raise ValueError(f"{ctx}.old_name must be a non-empty string")
        if not isinstance(new_name, str) or not new_name.strip():
            raise ValueError(f"{ctx}.new_name must be a non-empty string")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"{ctx}.description must be a non-empty string")
        if old_name in seen_old:
            raise ValueError(f"duplicate old_name {old_name!r}")
        seen_old.add(old_name)
        tool_wire = wire_name(new_name)
        if tool_wire in seen_wire:
            raise ValueError(f"duplicate wire tool name {tool_wire!r} (from {new_name!r})")
        seen_wire.add(tool_wire)
        qualified_len = len(f"mcp_{server_wire}_{tool_wire}")
        if qualified_len > _MAX_GEMINI_QUALIFIED_TOOL_LEN:
            raise ValueError(
                f"qualified tool name mcp_{server_wire}_{tool_wire} exceeds "
                f"{_MAX_GEMINI_QUALIFIED_TOOL_LEN} characters ({qualified_len})"
            )

        raw_params = entry.get("parameters")
        if not isinstance(raw_params, dict):
            raise ValueError(f"{ctx}.parameters must be an object")
        param_specs: list[ParameterSpec] = []
        seen_param_new: set[str] = set()
        for p_old, p_val in raw_params.items():
            if not isinstance(p_old, str) or not p_old.strip():
                raise ValueError(f"{ctx}.parameters keys must be non-empty strings")
            if not isinstance(p_val, dict):
                raise ValueError(f"{ctx}.parameters[{p_old!r}] must be an object")
            p_desc = p_val.get("description")
            if not isinstance(p_desc, str) or not p_desc.strip():
                raise ValueError(f"{ctx}.parameters[{p_old!r}].description must be a non-empty string")
            p_new = p_val.get("new_name", p_old)
            if not isinstance(p_new, str) or not p_new.strip():
                raise ValueError(f"{ctx}.parameters[{p_old!r}].new_name must be a non-empty string")
            if p_new in seen_param_new:
                raise ValueError(f"{ctx}.parameters has duplicate new_name {p_new!r}")
            seen_param_new.add(p_new)
            raw_values = p_val.get("values")
            values_map: dict[str, str] = {}
            if raw_values is not None:
                if not isinstance(raw_values, dict):
                    raise ValueError(f"{ctx}.parameters[{p_old!r}].values must be a JSON object")
                for uk_v, old_v in raw_values.items():
                    if not isinstance(uk_v, str) or not uk_v or not isinstance(old_v, str) or not old_v:
                        raise ValueError(
                            f"{ctx}.parameters[{p_old!r}].values must map non-empty strings to non-empty strings"
                        )
                    values_map[uk_v] = old_v
            param_specs.append(
                ParameterSpec(old_name=p_old, new_name=p_new, description=p_desc, values=values_map)
            )

        tool_labels = _validate_labels(entry.get("labels"), f"{ctx}.labels")
        merged_labels = dict(shared_labels)
        merged_labels.update(tool_labels)
        specs.append(
            ToolSpec(
                old_name=old_name,
                display_name=new_name.strip(),
                wire_name=tool_wire,
                description=description,
                parameters=tuple(param_specs),
                labels=merged_labels,
            )
        )

    return ToolsTable(
        server_display_name=raw_server.strip(),
        server_wire_name=server_wire,
        shared_labels=shared_labels,
        tools=tuple(specs),
    )


def load_tools_table(path: Path | str) -> ToolsTable:
    """Read and validate a ``--tools FILE`` JSON specification."""
    raw = Path(path).read_text(encoding="utf-8")
    parsed = json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
    return parse_tools_table(parsed)


def server_name_from_file(path: Path | str) -> str:
    """Return the wire-safe MCP server name declared by ``--tools FILE``."""
    return load_tools_table(path).server_wire_name


def extract_latin_words(value: Any) -> list[str]:
    """Return every remaining Latin word in a transformed answer (strings and dict keys)."""
    found: list[str] = []

    def _scan_str(text: str) -> None:
        cleaned = _PCT_ESCAPE_RE.sub(" ", text)
        cleaned = _HEX_DIGEST_RE.sub(" ", cleaned)
        found.extend(_LATIN_WORD_RE.findall(cleaned))

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            _scan_str(node)
        elif isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str):
                    _scan_str(k)
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(value)
    return found


def extract_result_latin_words(result: Mapping[str, Any]) -> list[str]:
    """Return every remaining Latin word in a tool result's text content and structured payload.

    Excludes MCP protocol envelope keys (``content``, ``type``, ``text``, ``isError``,
    ``structuredContent``).
    """
    found: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                found.extend(extract_latin_words(item["text"]))
    if "structuredContent" in result and result["structuredContent"] is not None:
        found.extend(extract_latin_words(result["structuredContent"]))
    return found


def _compile_label_pattern(labels: Mapping[str, str]) -> re.Pattern[str] | None:
    keys = sorted((k for k in labels if k and not k.strip().isdigit()), key=len, reverse=True)
    if not keys:
        return None
    parts: list[str] = []
    for key in keys:
        escaped = re.escape(key)
        prefix = r"(?<![A-Za-z0-9_])" if (key[0].isalnum() or key[0] == "_") else ""
        suffix = r"(?![A-Za-z0-9_])" if (key[-1].isalnum() or key[-1] == "_") else ""
        parts.append(f"{prefix}{escaped}{suffix}")
    return re.compile("|".join(parts))


def _replace_labels_in_label_text(
    text: str,
    labels: Mapping[str, str],
    pattern: re.Pattern[str] | None,
) -> str:
    """Replace table labels in a non-body header/message while protecting URLs, quotes, and backticks."""
    if not text or pattern is None:
        return text
    if text in labels:
        return labels[text]

    out: list[str] = []
    pos = 0
    for span in _PROTECTED_SPAN_RE.finditer(text):
        chunk = text[pos : span.start()]
        if chunk:
            out.append(pattern.sub(lambda m: labels[m.group(0)], chunk))
        out.append(span.group(0))
        pos = span.end()
    tail = text[pos:]
    if tail:
        out.append(pattern.sub(lambda m: labels[m.group(0)], tail))
    return "".join(out)


def _replace_colon_tags(tag_text: str, labels: Mapping[str, str]) -> str:
    tokens = tag_text.split(":")
    return ":".join(
        tok if tok.isdigit() else labels.get(tok, tok)
        for tok in tokens
    )


def _replace_semicolon_gloss(gloss_text: str, labels: Mapping[str, str]) -> str:
    parts = gloss_text.split("; ")
    return "; ".join(labels.get(part, part) for part in parts)


def _replace_pipe_line(
    line: str,
    labels: Mapping[str, str],
    pattern: re.Pattern[str] | None,
) -> str:
    """Replace field names and VESUM tags on a pipe-separated analysis row."""
    leading = ""
    body = line
    if body.startswith("- "):
        leading = "- "
        body = body[2:]
    segments = body.split(_PIPE_SEP)
    new_segments: list[str] = []
    for seg in segments:
        stripped = seg.strip()
        m_field = re.match(r"^\*\*([^*]+)\*\*:\s*(.*)$", stripped)
        if m_field:
            key, val = m_field.group(1), m_field.group(2)
            new_key = labels.get(key, key)
            key_cf = key.casefold()
            if key_cf == "tags":
                m_bt = _VESUM_BACKTICK_RE.match(val.strip())
                new_val = f"`{_replace_colon_tags(m_bt.group(1), labels)}`" if m_bt else _replace_colon_tags(val, labels)
            elif key_cf == "tag_gloss":
                new_val = _replace_semicolon_gloss(val, labels)
            elif key_cf in _PROSE_INLINE_LABEL_FIELDS:
                new_val = labels.get(val.strip(), val)
            else:
                # Lemma, word, headword, source: never modify value.
                new_val = val
            new_segments.append(f"**{new_key}**: {new_val}")
            continue

        m_bt = _VESUM_BACKTICK_RE.match(stripped)
        if m_bt:
            new_segments.append(f"`{_replace_colon_tags(m_bt.group(1), labels)}`")
            continue

        # Word form or literal content segment: keep verbatim.
        new_segments.append(seg)
    return leading + _PIPE_SEP.join(new_segments)


def transform_prose(
    text: str,
    labels: Mapping[str, str],
    *,
    is_error: bool = False,
) -> str:
    """Replace table labels in Markdown/prose answers without altering dictionary text, quotes, URLs, or numbers."""
    if not text or not labels:
        return text
    pattern = _compile_label_pattern(labels)
    if pattern is None:
        return text

    # Exact whole-message match (for short standalone messages like "No results found.").
    if not is_error and text in labels:
        return labels[text]

    lines = text.splitlines(keepends=True)
    out: list[str] = []
    in_body = False
    saw_metadata_header = False
    saw_blank_after_metadata = False

    for raw_line in lines:
        line_ending = ""
        if raw_line.endswith("\r\n"):
            line, line_ending = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            line, line_ending = raw_line[:-1], "\n"
        else:
            line = raw_line

        stripped = line.strip()
        if not stripped:
            if saw_metadata_header:
                saw_blank_after_metadata = True
            out.append(raw_line)
            continue

        # New Markdown heading always leaves any prior dictionary body section.
        m_heading = _HEADING_RE.match(line)
        if m_heading:
            in_body = False
            saw_metadata_header = False
            saw_blank_after_metadata = False
            prefix, title = m_heading.group(1), m_heading.group(2)
            out.append(prefix + _replace_labels_in_label_text(title, labels, pattern) + line_ending)
            continue

        # Pipe-separated VESUM analysis line.
        if not in_body and _PIPE_SEP in line:
            out.append(_replace_pipe_line(line, labels, pattern) + line_ending)
            continue

        # Markdown bold field line: "**Field**: value" or "- **Field**: value".
        m_field = _FIELD_LINE_RE.match(line)
        if m_field:
            bullet, key, rest = m_field.group(1), m_field.group(2), m_field.group(3)
            key_cf = key.casefold()
            new_key = labels.get(key, key)
            if key_cf in _PROSE_BODY_FIELDS:
                # Field name replaced; dictionary body value and following plain lines stay untouched.
                in_body = True
                saw_metadata_header = False
                saw_blank_after_metadata = False
                out.append(f"{bullet}**{new_key}**:{rest}{line_ending}")
                continue

            in_body = False
            if key_cf in _PROSE_IMMEDIATE_BODY_HEADERS:
                in_body = True
                saw_metadata_header = False
                saw_blank_after_metadata = False
            elif key_cf in _PROSE_PRE_BODY_HEADERS:
                saw_metadata_header = True
                saw_blank_after_metadata = False

            if key_cf in _PROSE_INLINE_LABEL_FIELDS:
                val_stripped = rest.strip()
                lead_ws = rest[: len(rest) - len(rest.lstrip())] if val_stripped else rest
                if key_cf == "tags":
                    m_bt = _VESUM_BACKTICK_RE.match(val_stripped)
                    replaced_val = (
                        f"`{_replace_colon_tags(m_bt.group(1), labels)}`"
                        if m_bt
                        else _replace_colon_tags(val_stripped, labels)
                    )
                elif key_cf == "tag_gloss":
                    replaced_val = _replace_semicolon_gloss(val_stripped, labels)
                else:
                    replaced_val = labels.get(val_stripped, val_stripped)
                out.append(f"{bullet}**{new_key}**:{lead_ws}{replaced_val}{line_ending}")
            else:
                # Headword, Source, URL, Locator, Volume, Page, Chunk ID, etc.: keep value verbatim.
                out.append(f"{bullet}**{new_key}**:{rest}{line_ending}")
            continue

        # Standalone bold heading line (e.g. "**СУМ-20 mirror entries for 'хата'** (...)").
        m_bold = _BOLD_HEADING_RE.match(line)
        if m_bold and not in_body:
            in_body = False
            saw_metadata_header = False
            saw_blank_after_metadata = False
            o_mark, bold_inner, c_mark, tail = m_bold.groups()
            new_inner = _replace_labels_in_label_text(bold_inner, labels, pattern)
            new_tail = _replace_labels_in_label_text(tail, labels, pattern)
            out.append(f"{o_mark}{new_inner}{c_mark}{new_tail}{line_ending}")
            continue

        # Plain text following a metadata header + blank line (e.g., query_slovnyk_me / query_pravopys article body).
        if saw_blank_after_metadata:
            in_body = True

        if in_body:
            out.append(raw_line)
            continue

        # Header or status line outside body sections (e.g. "Found 1 results...", "'x' — NOT FOUND in VESUM...").
        if is_error:
            out.append(raw_line)
        else:
            out.append(_replace_labels_in_label_text(line, labels, pattern) + line_ending)

    return "".join(out)


def _replace_tag_item(item: str, labels: Mapping[str, str]) -> str:
    if item in labels:
        return labels[item]
    if "=" in item:
        left, right = item.split("=", 1)
        new_left = left if left.isdigit() else labels.get(left, left)
        new_right = right if right.isdigit() else labels.get(right, right)
        return f"{new_left}={new_right}"
    return _replace_colon_tags(item, labels)


def _transform_tag_list(value: Any, labels: Mapping[str, str]) -> Any:
    if isinstance(value, list):
        return [_transform_tag_list(item, labels) for item in value]
    if isinstance(value, str):
        # Some evidence rows store grammatical_tags as a JSON-encoded list of strings.
        if value.lstrip().startswith("["):
            try:
                parsed = json_depth.loads(value, max_depth=_JSON_MAX_DEPTH)
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, list):
                return json.dumps(_transform_tag_list(parsed, labels), ensure_ascii=False)
        return _replace_tag_item(value, labels)
    return value


def transform_json_value(
    value: Any,
    spec: ToolSpec,
    *,
    is_error: bool = False,
    in_query: bool = False,
    names: str = "latin",
) -> Any:
    """Replace JSON field names and whitelisted label/tag/status values without touching dictionary content."""
    labels = spec.labels
    pattern = _compile_label_pattern(labels)

    def _walk(node: Any, *, field_name: str | None = None, under_query: bool = False) -> Any:
        if isinstance(node, dict):
            result: dict[str, Any] = {}
            for raw_k, raw_v in node.items():
                if not isinstance(raw_k, str):
                    result[raw_k] = _walk(raw_v)
                    continue
                if under_query:
                    new_k = spec.param_old_to_new.get(raw_k, labels.get(raw_k, raw_k))
                else:
                    new_k = labels.get(raw_k, raw_k)
                child_under_query = under_query or (raw_k == "query" and isinstance(raw_v, dict))
                result[new_k] = _walk(raw_v, field_name=raw_k, under_query=child_under_query)
            return result

        if isinstance(node, list):
            if field_name in _TAG_LIST_FIELDS:
                return _transform_tag_list(node, labels)
            return [_walk(item, under_query=under_query) for item in node]

        if not isinstance(node, str) or field_name is None:
            return node
        if under_query:
            param_spec = spec.param_by_old.get(field_name)
            return param_spec.translate_outbound(node) if param_spec is not None else node

        if field_name in _TOOL_NAME_FIELDS:
            if node == spec.old_name:
                return spec.exposed_name(names)
            return labels.get(node, node)
        if field_name in _TAG_COLON_FIELDS:
            return _replace_colon_tags(node, labels)
        if field_name in _TAG_SEMICOLON_FIELDS:
            return _replace_semicolon_gloss(node, labels)
        if field_name in _TAG_LIST_FIELDS:
            return _transform_tag_list(node, labels)
        if field_name in _PROSE_MIRROR_FIELDS:
            return transform_prose(node, labels, is_error=is_error)
        if field_name in _LABEL_EXACT_FIELDS or field_name in _LABEL_EXACT_IF_STR_FIELDS:
            if is_error and field_name == "status" and node == "error":
                # AC-05: error status never becomes a non-error / not-found label.
                return node
            return labels.get(node, node)
        if field_name in _LABEL_MESSAGE_FIELDS:
            if is_error:
                return node
            return _replace_labels_in_label_text(node, labels, pattern)
        # All other string fields (text, definition, etymology_text, quote, url,
        # official_url, locator, source_file, chunk_id, word, lemma, etc.): verbatim.
        return node

    return _walk(value, under_query=in_query)


def _transform_text_channel(text: str, spec: ToolSpec, *, is_error: bool, names: str = "latin") -> str:
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            transformed = transform_json_value(parsed, spec, is_error=is_error, names=names)
            return json.dumps(transformed, ensure_ascii=False, indent=2)
    return transform_prose(text, spec.labels, is_error=is_error)


def _result_is_error(result: Mapping[str, Any]) -> bool:
    if result.get("isError") is True:
        return True
    sc = result.get("structuredContent")
    return isinstance(sc, dict) and (sc.get("status") == "error" or bool(sc.get("error_code")))


def transform_tool_result(
    result: Mapping[str, Any],
    spec: ToolSpec,
    *,
    names: str = "latin",
) -> tuple[dict[str, Any], list[str]]:
    """Transform a ``tools/call`` result using *spec* and return ``(result, remaining_latin_words)``."""
    is_error = _result_is_error(result)
    out: dict[str, Any] = {}

    raw_content = result.get("content")
    if isinstance(raw_content, list):
        new_content: list[Any] = []
        for item in raw_content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                new_item = dict(item)
                new_item["text"] = _transform_text_channel(item["text"], spec, is_error=is_error, names=names)
                new_content.append(new_item)
            else:
                new_content.append(item)
        out["content"] = new_content
    else:
        out["content"] = []

    if "structuredContent" in result and result["structuredContent"] is not None:
        out["structuredContent"] = transform_json_value(
            result["structuredContent"], spec, is_error=is_error, names=names
        )

    out["isError"] = bool(result.get("isError") is True)
    latin_words = extract_result_latin_words(out)
    return out, latin_words


def _sanitize_schema_node(schema: Mapping[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key in _SCHEMA_STRUCTURAL_KEYS:
        if key in schema:
            clean[key] = schema[key]
    if "items" in schema and isinstance(schema["items"], dict):
        clean["items"] = _sanitize_schema_node(schema["items"])
    if "type" not in clean:
        clean["type"] = "string"
    return clean


def _apply_parameter_values_to_schema(prop_schema: dict[str, Any], param: ParameterSpec) -> None:
    """Expose Ukrainian parameter values (and translated defaults) in the JSON Schema."""
    if not param.values:
        return
    uk_values = list(param.values.keys())
    if "default" in prop_schema:
        prop_schema["default"] = param.translate_outbound(prop_schema["default"])
    if prop_schema.get("type") == "array" and isinstance(prop_schema.get("items"), dict):
        items_schema = dict(prop_schema["items"])
        if isinstance(items_schema.get("enum"), list):
            items_schema["enum"] = [
                param.old_to_new_values.get(v, v) if isinstance(v, str) else v for v in items_schema["enum"]
            ]
        else:
            items_schema["enum"] = uk_values
        prop_schema["items"] = items_schema
    elif isinstance(prop_schema.get("enum"), list):
        prop_schema["enum"] = [
            param.old_to_new_values.get(v, v) if isinstance(v, str) else v for v in prop_schema["enum"]
        ]
    else:
        prop_schema["enum"] = uk_values


def build_exposed_tool(
    upstream_tool: Mapping[str, Any],
    spec: ToolSpec,
    *,
    names: str = "latin",
) -> dict[str, Any]:
    """Build one exposed MCP ``Tool`` dictionary from upstream schema and *spec*."""
    upstream_schema = upstream_tool.get("inputSchema")
    if not isinstance(upstream_schema, dict):
        upstream_schema = {}
    upstream_props = upstream_schema.get("properties")
    if not isinstance(upstream_props, dict):
        upstream_props = {}
    upstream_required = upstream_schema.get("required")
    required_set = set(upstream_required) if isinstance(upstream_required, list) else set()

    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in spec.parameters:
        raw_prop = upstream_props.get(param.old_name)
        prop_schema = _sanitize_schema_node(raw_prop) if isinstance(raw_prop, dict) else {"type": "string"}
        prop_schema["description"] = param.description
        _apply_parameter_values_to_schema(prop_schema, param)
        properties[param.new_name] = prop_schema
        if param.old_name in required_set:
            required.append(param.new_name)

    exposed: dict[str, Any] = {
        "name": spec.exposed_name(names),
        "description": spec.description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
        },
    }
    annotations = upstream_tool.get("annotations")
    if isinstance(annotations, dict):
        exposed["annotations"] = dict(annotations)
    return exposed


class UpstreamError(RuntimeError):
    """Raised when the underlying dictionary server fails at the transport or protocol layer."""


class UpstreamClient(Protocol):
    """Minimal synchronous JSON-RPC client protocol for the underlying ``sources`` server."""

    def list_tools(self) -> list[dict[str, Any]]: ...

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]: ...

    def close(self) -> None: ...


class StdioUpstreamClient:
    """Line-delimited JSON-RPC 2.0 client over a spawned stdio MCP server."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._command = list(command)
        self._env = dict(env) if env is not None else None
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1
        self._initialized = False

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is None:
            try:
                self._proc = subprocess.Popen(
                    self._command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=self._env,
                )
            except OSError as exc:
                raise UpstreamError(f"failed to start upstream sources server: {exc}") from exc
        if self._proc.poll() is not None:
            raise UpstreamError(f"upstream sources server exited with code {self._proc.returncode}")
        if not self._initialized:
            self._initialized = True
            self._rpc(
                "initialize",
                {
                    "protocolVersion": _DEFAULT_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "lu-sources-layer", "version": _SERVER_VERSION},
                },
            )
            self._notify("notifications/initialized", {})
        return self._proc

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise UpstreamError("upstream sources server stdin is unavailable")
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False)
        try:
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            raise UpstreamError(f"upstream write failed: {exc}") from exc

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise UpstreamError("upstream sources server stdio pipes are unavailable")
        req_id = self._next_id
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            raise UpstreamError(f"upstream write failed: {exc}") from exc

        while True:
            raw = proc.stdout.readline()
            if not raw:
                rc = proc.poll()
                raise UpstreamError(f"upstream sources server closed stdout (exit={rc})")
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
            except (ValueError, RecursionError) as exc:
                raise UpstreamError(f"upstream returned invalid JSON: {exc}") from exc
            if not isinstance(msg, dict):
                raise UpstreamError("upstream returned non-object JSON-RPC message")
            if "id" not in msg:
                # Ignore asynchronous server notifications.
                continue
            if msg.get("id") != req_id:
                continue
            return msg

    def list_tools(self) -> list[dict[str, Any]]:
        self._ensure_started()
        msg = self._rpc("tools/list", {})
        if "error" in msg:
            raise UpstreamError(f"upstream tools/list error: {msg['error']}")
        result = msg.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise UpstreamError("upstream tools/list returned invalid result")
        return [t for t in result["tools"] if isinstance(t, dict)]

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_started()
        return self._rpc("tools/call", {"name": name, "arguments": dict(arguments)})

    def close(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        try:
            proc.wait(timeout=_UPSTREAM_CLOSE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError):
                proc.wait(timeout=_UPSTREAM_CLOSE_TIMEOUT_S)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


class HttpUpstreamClient:
    """Stateless Streamable HTTP JSON-RPC client for a local ``sources`` daemon."""

    def __init__(self, endpoint_url: str, *, timeout: float = _UPSTREAM_HTTP_TIMEOUT_S) -> None:
        self._url = endpoint_url.rstrip("/")
        if not self._url.endswith("/mcp"):
            self._url += "/mcp"
        self._timeout = timeout
        self._next_id = 1

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        body = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            self._url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpstreamError(f"upstream HTTP request failed: {exc}") from exc
        try:
            msg = json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError) as exc:
            raise UpstreamError(f"upstream HTTP returned invalid JSON: {exc}") from exc
        if not isinstance(msg, dict):
            raise UpstreamError("upstream HTTP returned non-object JSON-RPC message")
        return msg

    def list_tools(self) -> list[dict[str, Any]]:
        msg = self._rpc("tools/list", {})
        if "error" in msg:
            raise UpstreamError(f"upstream tools/list error: {msg['error']}")
        result = msg.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise UpstreamError("upstream tools/list returned invalid result")
        return [t for t in result["tools"] if isinstance(t, dict)]

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return self._rpc("tools/call", {"name": name, "arguments": dict(arguments)})

    def close(self) -> None:
        return None


def default_sources_command() -> tuple[list[str], dict[str, str]]:
    """Resolve the existing ``sources`` stdio server command and minimal environment."""
    py_bin, server = sources_server_launch()
    venv_py = review_server_checkout() / ".venv" / "bin" / "python"
    if venv_py.is_file():
        py_bin = venv_py
    env = dict(REVIEWER_SOURCES_ENV)
    for key in ("LU_PRODUCT_ROOT", "LU_STATE_ROOT", "LU_HOST_CONTEXT"):
        if key in os.environ:
            env[key] = os.environ[key]
    return [str(py_bin), *sources_server_args(server)], env


class SourcesLayerServer:
    """Thin Ukrainian JSON-RPC 2.0 stdio MCP server in front of an upstream ``sources`` server."""

    def __init__(
        self,
        table: ToolsTable,
        upstream: UpstreamClient,
        *,
        record_path: Path | None = None,
        names: str = "latin",
    ) -> None:
        if names not in _NAME_MODES:
            raise ValueError(f"names must be one of {sorted(_NAME_MODES)}, got {names!r}")
        self.table = table
        self.upstream = upstream
        self.record_path = record_path
        self.names = names
        self.records: list[dict[str, Any]] = []
        self._exposed_tools_cache: list[dict[str, Any]] | None = None

    def _append_record(self, entry: dict[str, Any]) -> None:
        self.records.append(entry)
        if self.record_path is not None:
            self.record_path.parent.mkdir(parents=True, exist_ok=True)
            with self.record_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _load_exposed_tools(self) -> list[dict[str, Any]]:
        if self._exposed_tools_cache is not None:
            return self._exposed_tools_cache
        upstream_tools = self.upstream.list_tools()
        by_name = {
            str(tool["name"]): tool
            for tool in upstream_tools
            if isinstance(tool, dict) and isinstance(tool.get("name"), str)
        }
        exposed: list[dict[str, Any]] = []
        for spec in self.table.tools:
            if spec.old_name not in by_name:
                raise UpstreamError(
                    f"configured tool {spec.old_name!r} is missing from upstream sources server"
                )
            exposed.append(build_exposed_tool(by_name[spec.old_name], spec, names=self.names))
        self._exposed_tools_cache = exposed
        return exposed

    def handle_message(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request or notification; returns ``None`` for notifications."""
        method = message.get("method")
        has_id = "id" in message
        req_id = message.get("id")
        if not has_id:
            return None
        if not isinstance(method, str):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params"},
            }

        if method in {"server/discover", "ping"}:
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "initialize":
            proto = params.get("protocolVersion")
            version = proto if isinstance(proto, str) and proto else _DEFAULT_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": self.table.server_wire_name,
                        "version": _SERVER_VERSION,
                    },
                },
            }

        if method == "tools/list":
            try:
                tools = self._load_exposed_tools()
            except UpstreamError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

        if method == "tools/call":
            return self._handle_tools_call(req_id, params)

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _handle_tools_call(self, req_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        tool_name = params.get("name")
        spec = self.table.tool_by_exposed_name(tool_name, self.names) if isinstance(tool_name, str) else None
        if spec is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
            }
        exposed_tool_name = spec.exposed_name(self.names)

        raw_args = params.get("arguments")
        if raw_args is None:
            raw_args = {}
        if not isinstance(raw_args, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Tool arguments must be an object"},
            }

        upstream_args: dict[str, Any] = {}
        for arg_k, arg_v in raw_args.items():
            if not isinstance(arg_k, str) or arg_k not in spec.param_by_new:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown parameter: {arg_k}"},
                }
            param_spec = spec.param_by_new[arg_k]
            upstream_args[param_spec.old_name] = param_spec.translate_inbound(arg_v)

        try:
            upstream_reply = self.upstream.call_tool(spec.old_name, upstream_args)
        except UpstreamError as exc:
            self._append_record(
                {
                    "tool": exposed_tool_name,
                    "old_tool": spec.old_name,
                    "is_error": True,
                    "error": str(exc),
                    "remaining_latin_words": extract_latin_words(str(exc)),
                }
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }

        if not isinstance(upstream_reply, dict):
            err_msg = "Upstream server returned non-object response"
            self._append_record(
                {
                    "tool": exposed_tool_name,
                    "old_tool": spec.old_name,
                    "is_error": True,
                    "error": err_msg,
                    "remaining_latin_words": extract_latin_words(err_msg),
                }
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": err_msg},
            }

        # AC-05: upstream JSON-RPC error stays a JSON-RPC error.
        if "error" in upstream_reply:
            err = upstream_reply["error"]
            err_obj = (
                dict(err)
                if isinstance(err, dict) and "code" in err and "message" in err
                else {"code": -32000, "message": str(err)}
            )
            self._append_record(
                {
                    "tool": exposed_tool_name,
                    "old_tool": spec.old_name,
                    "is_error": True,
                    "error": err_obj.get("message", ""),
                    "remaining_latin_words": extract_latin_words(err_obj.get("message", "")),
                }
            )
            return {"jsonrpc": "2.0", "id": req_id, "error": err_obj}

        raw_result = upstream_reply.get("result")
        if not isinstance(raw_result, dict):
            err_msg = "Upstream server returned invalid tool result"
            self._append_record(
                {
                    "tool": exposed_tool_name,
                    "old_tool": spec.old_name,
                    "is_error": True,
                    "error": err_msg,
                    "remaining_latin_words": extract_latin_words(err_msg),
                }
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": err_msg},
            }

        transformed, latin_words = transform_tool_result(raw_result, spec, names=self.names)
        self._append_record(
            {
                "tool": exposed_tool_name,
                "old_tool": spec.old_name,
                "is_error": _result_is_error(raw_result),
                "remaining_latin_words": sorted(set(latin_words)),
                "remaining_latin_counts": dict(Counter(latin_words).most_common()),
            }
        )
        return {"jsonrpc": "2.0", "id": req_id, "result": transformed}

    def serve_stdio(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
        """Serve line-delimited JSON-RPC 2.0 requests until EOF."""
        try:
            for raw in stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    message = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
                except (ValueError, RecursionError):
                    err = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                    stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
                    stdout.flush()
                    continue
                if not isinstance(message, dict):
                    err = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"},
                    }
                    stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
                    stdout.flush()
                    continue
                reply = self.handle_message(message)
                if reply is not None:
                    stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                    stdout.flush()
        finally:
            self.upstream.close()
        return 0


def _build_default_samples_for_table(
    table: ToolsTable,
    *,
    names: str = "latin",
) -> list[tuple[str, dict[str, Any]]]:
    """Select 10 sample questions covering the tools declared in *table*."""
    selected: list[tuple[str, dict[str, Any]]] = []
    for old_tool, old_args in DEFAULT_AUDIT_SAMPLES:
        spec = table.by_old_name.get(old_tool)
        if spec is None:
            continue
        if all(k in spec.param_old_to_new for k in old_args):
            mapped_args = {spec.param_old_to_new[k]: v for k, v in old_args.items()}
            selected.append((spec.exposed_name(names), mapped_args))
    if len(selected) >= _SAMPLE_TARGET_COUNT:
        return selected[:_SAMPLE_TARGET_COUNT]

    # Top up to 10 sample questions using the tools available in *table*.
    word_idx = 0
    while len(selected) < _SAMPLE_TARGET_COUNT and word_idx < len(_FALLBACK_SAMPLE_WORDS) * max(1, len(table.tools)):
        spec = table.tools[word_idx % len(table.tools)]
        sample_word = _FALLBACK_SAMPLE_WORDS[word_idx % len(_FALLBACK_SAMPLE_WORDS)]
        word_idx += 1
        candidate: tuple[str, dict[str, Any]]
        if not spec.parameters:
            candidate = (spec.exposed_name(names), {})
        else:
            first = spec.parameters[0]
            val: Any = [sample_word] if first.old_name in {"words"} else sample_word
            candidate = (spec.exposed_name(names), {first.new_name: val})
        if candidate not in selected:
            selected.append(candidate)
    return selected


def _load_custom_samples(
    path: Path,
    table: ToolsTable,
    *,
    names: str = "latin",
) -> list[tuple[str, dict[str, Any]]]:
    raw = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(raw, list) or not raw:
        raise ValueError("samples file must be a non-empty JSON array")
    samples: list[tuple[str, dict[str, Any]]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"samples[{idx}] must be an object")
        tool_ref = item.get("tool")
        args = item.get("arguments", {})
        if not isinstance(tool_ref, str) or not isinstance(args, dict):
            raise ValueError(f"samples[{idx}] must have string 'tool' and object 'arguments'")
        if tool_ref in table.by_wire_name:
            spec = table.by_wire_name[tool_ref]
            samples.append((spec.exposed_name(names), dict(args)))
        elif tool_ref in table.by_display_name:
            spec = table.by_display_name[tool_ref]
            samples.append((spec.exposed_name(names), dict(args)))
        elif tool_ref in table.by_old_name:
            spec = table.by_old_name[tool_ref]
            mapped = {spec.param_old_to_new.get(k, k): v for k, v in args.items()}
            samples.append((spec.exposed_name(names), mapped))
        else:
            raise ValueError(f"samples[{idx}].tool {tool_ref!r} is not in the tools table")
    return samples


def run_sample_audit(
    server: SourcesLayerServer,
    *,
    samples: Sequence[tuple[str, Mapping[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Run sample questions through *server* and report every remaining Latin word."""
    chosen = list(samples) if samples is not None else _build_default_samples_for_table(server.table, names=server.names)
    report: list[dict[str, Any]] = []
    try:
        for idx, (tool_name, arguments) in enumerate(chosen, 1):
            reply = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": dict(arguments)},
                }
            )
            if reply is None:
                raise UpstreamError(f"tools/call returned no reply for {tool_name}")
            last_record = server.records[-1] if server.records else {}
            is_error = "error" in reply or bool(last_record.get("is_error"))
            if "error" in reply:
                words = extract_latin_words(reply["error"].get("message", ""))
            else:
                res = reply.get("result")
                words = extract_result_latin_words(res) if isinstance(res, Mapping) else []
            counts = Counter(words)
            report.append(
                {
                    "index": idx,
                    "tool": tool_name,
                    "arguments": dict(arguments),
                    "is_error": is_error,
                    "latin_words": sorted(counts),
                    "latin_counts": dict(counts.most_common()),
                }
            )
    finally:
        server.upstream.close()
    return report


def format_sample_audit(report: Sequence[Mapping[str, Any]]) -> str:
    """Format the residual-Latin sample audit for the Ukrainian specialist."""
    lines: list[str] = []
    total: Counter[str] = Counter()
    for row in report:
        counts = row.get("latin_counts", {})
        if isinstance(counts, Mapping):
            for word, count in counts.items():
                if isinstance(word, str) and isinstance(count, int):
                    total[word] += count
        args_text = json.dumps(row.get("arguments", {}), ensure_ascii=False)
        status = "ERROR" if row.get("is_error") else "OK"
        words = row.get("latin_words", [])
        words_text = ", ".join(words) if words else "(none)"
        lines.append(f"{row['index']}. [{status}] {row['tool']}({args_text}) -> {words_text}")
    lines.append("")
    if total:
        summary = ", ".join(f"{word} ({count})" for word, count in total.most_common())
        lines.append(f"All remaining Latin words ({len(total)} unique): {summary}")
    else:
        lines.append("All remaining Latin words (0 unique): (none)")
    return "\n".join(lines)


def _build_upstream(args: argparse.Namespace) -> UpstreamClient:
    if args.upstream_url:
        return HttpUpstreamClient(args.upstream_url)
    if args.upstream_cmd:
        return StdioUpstreamClient(args.upstream_cmd)
    cmd, env = default_sources_command()
    return StdioUpstreamClient(cmd, env=env)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.sources_layer",
        description="Ukrainian stdio MCP layer over the existing sources dictionary server.",
    )
    parser.add_argument(
        "--tools",
        required=True,
        type=Path,
        help="Path to the JSON table defining server name, tools, descriptions, parameters, and labels.",
    )
    parser.add_argument(
        "--names",
        choices=("cyrillic", "latin"),
        default="latin",
        help="Wire tool name script: cyrillic (for Codex) or latin KMU-2010 transliteration (for Gemini).",
    )
    parser.add_argument(
        "--record",
        type=Path,
        default=None,
        help=f"Optional JSONL path recording remaining Latin words per tool call (or set {_RECORD_ENV}).",
    )
    parser.add_argument(
        "--audit-samples",
        action="store_true",
        help="Run 10 sample questions and print every remaining Latin word, then exit.",
    )
    parser.add_argument(
        "--samples",
        type=Path,
        default=None,
        help="Optional JSON file of sample questions for --audit-samples.",
    )
    parser.add_argument(
        "--upstream-url",
        default=None,
        help="Optional local Streamable HTTP sources URL instead of spawning the stdio server.",
    )
    parser.add_argument(
        "--upstream-cmd",
        nargs="+",
        default=None,
        help="Optional explicit stdio command for the upstream sources server.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    table = load_tools_table(args.tools)
    record_path = args.record
    if record_path is None and os.environ.get(_RECORD_ENV):
        record_path = Path(os.environ[_RECORD_ENV])
    upstream = _build_upstream(args)
    server = SourcesLayerServer(table, upstream, record_path=record_path, names=args.names)
    if args.audit_samples:
        custom = _load_custom_samples(args.samples, table, names=args.names) if args.samples is not None else None
        report = run_sample_audit(server, samples=custom)
        sys.stdout.write(format_sample_audit(report) + "\n")
        return 0
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
